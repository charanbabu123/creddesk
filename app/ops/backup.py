"""Database backups with a verified restore (docs/OPERATIONS.md). Works on Windows and Linux.

    uv run python -m app.ops.backup create [--dir data/backups]   # consistent dump + manifest
    uv run python -m app.ops.backup restore-test [--file X.dump]  # restore into a scratch DB,
                                                                  # compare counts, boot the app
    uv run python -m app.ops.backup prune [--keep 14]             # retention
    uv run python -m app.ops.backup list

How a backup stays consistent while api and worker keep writing: the manifest's row counts are
read inside a REPEATABLE READ transaction whose snapshot is exported (`pg_export_snapshot()`), and
`pg_dump --snapshot` dumps exactly that snapshot. So the restore check compares like with like.

The dump runs inside the `postgres` compose service (`docker compose exec`), in custom format
(compressed), and is copied out with `docker compose cp`, never through a shell redirect
(PowerShell 5.1's `>` would corrupt it). Each dump gets a `.json` manifest: SHA-256, size, the
Alembic revision and per-table row counts. Backups hold synthetic data and redacted ticket text;
treat them as confidential anyway (they stay under the gitignored `data/`).

The restore test only ever creates and drops the database named `creddesk_restore_test`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import make_url

REPO = Path(__file__).resolve().parents[2]
DEFAULT_DIR = REPO / "data" / "backups"
RESTORE_DB = "creddesk_restore_test"
PG_USER = "creddesk"  # docker-compose.yml
SOURCE_DB = "creddesk"
DEFAULT_KEEP = 14


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class Manifest:
    file: str
    sha256: str
    size_bytes: int
    created_at: str
    alembic_revision: str | None
    row_counts: dict[str, int]

    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=2, sort_keys=True) + "\n"

    @classmethod
    def load(cls, path: Path) -> Manifest:
        return cls(**json.loads(path.read_text(encoding="utf-8")))


def _compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", *args]
    result = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=False)  # noqa: S603
    if check and result.returncode != 0:
        # stderr from pg tools carries no secrets (the compose DB password isn't echoed)
        raise BackupError(f"{' '.join(cmd[:5])} failed: {result.stderr.strip()[:400]}")
    return result


def _psql(db: str, sql: str) -> str:
    out = _compose("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", db, "-tAc", sql)
    return out.stdout.strip()


def table_counts(conn: Connection) -> dict[str, int]:
    names = conn.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    ).scalars()
    counts: dict[str, int] = {}
    for name in list(names):
        quoted = '"' + str(name).replace('"', '""') + '"'
        counts[str(name)] = int(conn.execute(text(f"SELECT count(*) FROM {quoted}")).scalar_one())  # noqa: S608
    return counts


def alembic_revision(conn: Connection) -> str | None:
    try:
        value = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except Exception:
        return None
    return str(value) if value is not None else None


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def compare_counts(expected: dict[str, int], actual: dict[str, int]) -> list[str]:
    """Human-readable differences; empty when the restore matches the manifest exactly."""
    problems = [f"missing table {t}" for t in sorted(set(expected) - set(actual))]
    problems += [f"unexpected table {t}" for t in sorted(set(actual) - set(expected))]
    problems += [
        f"{t}: expected {expected[t]} rows, restored {actual[t]}"
        for t in sorted(set(expected) & set(actual))
        if expected[t] != actual[t]
    ]
    return problems


def backups(directory: Path) -> list[Path]:
    return sorted(directory.glob("creddesk-*.dump"))


def prune(directory: Path, keep: int) -> list[Path]:
    """Delete all but the newest `keep` dumps (and their manifests). Returns what was removed."""
    if keep < 1:
        raise BackupError("--keep must be at least 1")
    removed: list[Path] = []
    for dump in backups(directory)[:-keep]:
        for path in (dump, dump.with_suffix(".json")):
            if path.exists():
                path.unlink()
                removed.append(path)
    return removed


def _db_url(name: str) -> str:
    from app.core.settings import get_settings

    url = make_url(get_settings().database_url)
    return url.set(database=name).render_as_string(hide_password=False)


def create(directory: Path) -> Manifest:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    name = f"creddesk-{stamp}.dump"
    inside = f"/tmp/{name}"  # noqa: S108 - the container's tmpfs, removed below
    engine = create_engine(_db_url(SOURCE_DB))
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = str(conn.execute(text("SELECT pg_export_snapshot()")).scalar_one())
            counts = table_counts(conn)
            revision = alembic_revision(conn)
            # the exporting transaction stays open until pg_dump has imported the snapshot
            _compose(
                "exec", "-T", "postgres", "pg_dump", "-U", PG_USER, "-d", SOURCE_DB,
                "-Fc", "--snapshot", snapshot, "-f", inside,
            )  # fmt: skip
            conn.exec_driver_sql("COMMIT")
    finally:
        engine.dispose()
    target = directory / name
    try:
        _compose("cp", f"postgres:{inside}", str(target))
    finally:
        _compose("exec", "-T", "postgres", "rm", "-f", inside, check=False)
    manifest = Manifest(
        file=name,
        sha256=sha256(target),
        size_bytes=target.stat().st_size,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        alembic_revision=revision,
        row_counts=counts,
    )
    target.with_suffix(".json").write_text(manifest.to_json(), encoding="utf-8")
    return manifest


def _app_boots(url: str) -> dict[str, Any]:
    """Build the real app against `url` and call /health in-process."""
    from fastapi.testclient import TestClient

    from app.core.settings import get_settings
    from app.main import create_app

    settings = get_settings().model_copy(update={"database_url": url})
    with TestClient(create_app(settings)) as client:
        response = client.get("/health")
    body: dict[str, Any] = response.json()
    return {"status_code": response.status_code, **body}


def restore_test(dump: Path, *, keep_db: bool = False) -> dict[str, Any]:
    manifest_path = dump.with_suffix(".json")
    if not manifest_path.exists():
        raise BackupError(f"no manifest next to {dump.name}")
    manifest = Manifest.load(manifest_path)
    digest = sha256(dump)
    if digest != manifest.sha256:
        raise BackupError(f"{dump.name}: checksum mismatch (file damaged or replaced)")
    inside = f"/tmp/{dump.name}"  # noqa: S108
    _compose("cp", str(dump), f"postgres:{inside}")
    report: dict[str, Any] = {"file": dump.name, "sha256_ok": True}
    try:
        _psql("postgres", f"DROP DATABASE IF EXISTS {RESTORE_DB} WITH (FORCE)")
        _psql("postgres", f"CREATE DATABASE {RESTORE_DB}")
        _compose(
            "exec", "-T", "postgres", "pg_restore", "-U", PG_USER, "-d", RESTORE_DB,
            "--no-owner", "--exit-on-error", inside,
        )  # fmt: skip
        url = _db_url(RESTORE_DB)
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                counts = table_counts(conn)
                revision = alembic_revision(conn)
                vector_ok = bool(
                    conn.execute(
                        text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'")
                    ).scalar()
                )
        finally:
            engine.dispose()
        report["count_problems"] = compare_counts(manifest.row_counts, counts)
        report["tables"] = len(counts)
        report["rows"] = sum(counts.values())
        report["alembic_revision"] = revision
        report["alembic_ok"] = revision == manifest.alembic_revision and revision is not None
        report["pgvector_ok"] = vector_ok
        report["app_health"] = _app_boots(url)
        report["ok"] = (
            not report["count_problems"]
            and report["alembic_ok"]
            and vector_ok
            and report["app_health"].get("status_code") == 200
        )
    finally:
        _compose("exec", "-T", "postgres", "rm", "-f", inside, check=False)
        if not keep_db:
            _psql("postgres", f"DROP DATABASE IF EXISTS {RESTORE_DB} WITH (FORCE)")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk database backups")
    parser.add_argument("command", choices=("create", "restore-test", "prune", "list"))
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--file", type=Path, default=None, help="dump for restore-test")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    parser.add_argument("--keep-db", action="store_true", help="leave the restored DB in place")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            m = create(args.dir)
            print(f"backup {m.file}: {m.size_bytes} bytes, {len(m.row_counts)} tables, "
                  f"{sum(m.row_counts.values())} rows, alembic {m.alembic_revision}")  # fmt: skip
            return 0
        if args.command == "list":
            for dump in backups(args.dir):
                print(dump.name, dump.stat().st_size)
            return 0
        if args.command == "prune":
            removed = prune(args.dir, args.keep)
            print(f"removed {len(removed)} files; kept the newest {args.keep} backups")
            return 0
        found = backups(args.dir)
        target: Path | None = args.file or (found[-1] if found else None)
        if target is None:
            print("no backups found", file=sys.stderr)
            return 2
        report = restore_test(target, keep_db=args.keep_db)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
