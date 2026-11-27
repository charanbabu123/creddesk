"""Incremental Jira changelog + issue snapshot sync (SPEC §18).

Live mode pulls sandbox-project issues updated since the stored cursor (`sync_state`), stores every
changelog item in `jira_changelog` with an `author_type` (CredDesk's own account -> creddesk, the
reporter or a portal customer -> customer, apps and blank authors -> automation, everyone else ->
agent), refreshes `jira_issue_snapshot` (including JSM's own SLA state) and records the final value
of every AI-set field in `ticket_fields` (field agreement, SPEC §16). Only field names and values
are stored, never comment bodies.

`--load-simulated` loads the §7.3 synthetic histories (data/histories/*.jsonl) with
`simulated = true`; it is idempotent.

CLI: `uv run python -m app.analytics.sync [--load-simulated] [--full]`
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models import JiraChangelog, JiraIssueSnapshot, SyncState, Ticket, TicketField
from app.integrations.jsm.base import AuthorType, ChangelogItem, SLAState

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
HISTORIES_DIR = REPO_ROOT / "data" / "histories"
CURSOR_NAME = "jira_changelog_sync"
CURSOR_OVERLAP = timedelta(minutes=2)  # JQL `updated` has minute precision
JSM_PRIORITY_LEVEL = {"Highest": "P0", "High": "P1", "Medium": "P2", "Low": "P3"}
SNAPSHOT_FIELDS = ["created", "updated", "resolutiondate", "status", "priority", "assignee",
                   "reporter", "labels"]  # fmt: skip
FIRST_RESPONSE_METRICS = ("time to first response", "time_to_first_response")
RESOLUTION_METRICS = ("time to resolution", "time_to_resolution")


class SyncSource(Protocol):
    """What the sync needs from the JSM client (HttpJSMClient satisfies it)."""

    def myself_account_id(self) -> str: ...

    def search_updated(
        self, since: datetime | None, fields: list[str]
    ) -> Iterator[dict[str, Any]]: ...

    def changelog(self, key: str) -> list[ChangelogItem]: ...

    def sla_states(self, key: str) -> list[SLAState]: ...


def classify_author(
    item: ChangelogItem, *, self_account_id: str, reporter_account_id: str | None
) -> AuthorType:
    if item.author_account_id and item.author_account_id == self_account_id:
        return "creddesk"
    if not item.author_account_id or item.author_account_type == "app":
        return "automation"
    if item.author_account_type == "customer" or (
        reporter_account_id is not None and item.author_account_id == reporter_account_id
    ):
        return "customer"
    return "agent"


def field_name_map() -> dict[str, str]:
    """Jira changelog field name (lowercase) -> CredDesk field key, from the allow-list."""
    from app.integrations.jsm.writer import AllowList

    allow = AllowList.load()
    names = {allow.changelog_name(key).lower(): key for key in allow.fields}
    names["priority"] = "priority"
    return names


def _sla_payload(states: Iterable[SLAState], names: tuple[str, ...]) -> dict[str, Any] | None:
    for state in states:
        if state.metric.strip().lower() in names:
            return state.model_dump()
    return None


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value)
    if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
        text = text[:-2] + ":" + text[-2:]
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass
class SyncReport:
    issues: int = 0
    changelog_rows: int = 0
    final_values: int = 0
    cursor: str | None = None
    errors: list[str] = field(default_factory=list)


def _get_cursor(engine: Engine, name: str) -> datetime | None:
    with engine.connect() as conn:
        value = conn.execute(
            select(SyncState.cursor).where(SyncState.name == name)
        ).scalar_one_or_none()
    return datetime.fromisoformat(value) if value else None


def _set_cursor(engine: Engine, name: str, value: datetime) -> None:
    stmt = pg_insert(SyncState).values(name=name, cursor=value.isoformat())
    stmt = stmt.on_conflict_do_update(
        index_elements=[SyncState.name],
        set_={"cursor": stmt.excluded.cursor, "updated_at": datetime.now(UTC)},
    )
    with engine.begin() as conn:
        conn.execute(stmt)


def store_changelog(engine: Engine, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    inserted = 0
    for start in range(0, len(rows), 1000):
        chunk = rows[start : start + 1000]
        stmt = (
            pg_insert(JiraChangelog)
            .values(chunk)
            .on_conflict_do_nothing(
                index_elements=[
                    JiraChangelog.ticket_key,
                    JiraChangelog.history_id,
                    JiraChangelog.field,
                ]
            )
            .returning(JiraChangelog.ticket_key)
        )
        with engine.begin() as conn:
            inserted += len(conn.execute(stmt).all())
    return inserted


def upsert_snapshots(engine: Engine, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    for start in range(0, len(rows), 500):
        stmt = pg_insert(JiraIssueSnapshot).values(rows[start : start + 500])
        stmt = stmt.on_conflict_do_update(
            index_elements=[JiraIssueSnapshot.ticket_key],
            set_={
                c: getattr(stmt.excluded, c)
                for c in (
                    "created_at",
                    "resolved_at",
                    "status",
                    "priority",
                    "queue",
                    "assignee",
                    "sla_first_response",
                    "sla_resolution",
                    "simulated",
                )
            }
            | {"synced_at": datetime.now(UTC)},
        )
        with engine.begin() as conn:
            conn.execute(stmt)


def update_final_values(
    engine: Engine, ticket_key: str, rows: list[dict[str, Any]], names: Mapping[str, str]
) -> int:
    """Latest value per AI field -> ticket_fields.final_value/final_set_by (only for tickets
    CredDesk processed; other rows are left alone)."""
    latest: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: r["at"]):
        key = names.get(str(row["field"]).lower())
        if key is not None:
            latest[key] = row
    if not latest:
        return 0
    updated = 0
    with engine.begin() as conn:
        exists = conn.execute(select(Ticket.key).where(Ticket.key == ticket_key)).first()
        if exists is None:
            return 0
        for key, row in latest.items():
            value = row["to_value"]
            if key == "priority" and value in JSM_PRIORITY_LEVEL:
                value = JSM_PRIORITY_LEVEL[value]
            result = conn.execute(
                update(TicketField)
                .where(TicketField.ticket_key == ticket_key, TicketField.field == key)
                .values(final_value=value, final_set_by=row["author_type"], final_set_at=row["at"])
            )
            updated += result.rowcount or 0
    return updated


def sync_live(engine: Engine, source: SyncSource, *, full: bool = False) -> SyncReport:
    report = SyncReport()
    self_id = source.myself_account_id()
    names = field_name_map()
    since = None if full else _get_cursor(engine, CURSOR_NAME)
    if since is not None:
        since -= CURSOR_OVERLAP
    newest: datetime | None = None
    for issue in source.search_updated(since, SNAPSHOT_FIELDS):
        key = str(issue.get("key"))
        fields = issue.get("fields") or {}
        reporter = (fields.get("reporter") or {}).get("accountId")
        try:
            items = source.changelog(key)
            states = source.sla_states(key)
        except Exception as exc:  # one bad issue must not stop the sync
            report.errors.append(f"{key}: {type(exc).__name__}")
            log.warning("sync failed for issue", extra={"ticket_key": key})
            continue
        rows = [
            {
                "ticket_key": key,
                "history_id": item.history_id,
                "field": item.field,
                "from_value": item.from_value,
                "to_value": item.to_value,
                "author_type": classify_author(
                    item, self_account_id=self_id, reporter_account_id=reporter
                ),
                "at": item.at,
                "simulated": False,
            }
            for item in items
        ]
        report.changelog_rows += store_changelog(engine, rows)
        report.final_values += update_final_values(engine, key, rows, names)
        priority = (fields.get("priority") or {}).get("name")
        created = _parse_time(fields.get("created")) or datetime.now(UTC)
        upsert_snapshots(
            engine,
            [
                {
                    "ticket_key": key,
                    "created_at": created,
                    "resolved_at": _parse_time(fields.get("resolutiondate")),
                    "status": (fields.get("status") or {}).get("name"),
                    "priority": JSM_PRIORITY_LEVEL.get(str(priority), priority),
                    "queue": None,  # JQL queues are views, not issue fields
                    "assignee": (fields.get("assignee") or {}).get("displayName"),
                    "sla_first_response": _sla_payload(states, FIRST_RESPONSE_METRICS),
                    "sla_resolution": _sla_payload(states, RESOLUTION_METRICS),
                    "simulated": False,
                }
            ],
        )
        report.issues += 1
        updated = _parse_time(fields.get("updated"))
        if updated is not None and (newest is None or updated > newest):
            newest = updated
    if newest is not None:
        _set_cursor(engine, CURSOR_NAME, newest)
        report.cursor = newest.isoformat()
    log.info(
        "jira sync done",
        extra={
            "issues": report.issues,
            "rows": report.changelog_rows,
            "errors": len(report.errors),
        },
    )
    return report


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def load_simulated(engine: Engine, directory: Path = HISTORIES_DIR) -> SyncReport:
    """Load the SIMULATED §7.3 histories (idempotent: existing rows are kept)."""
    events = _read_jsonl(directory / "changelog.jsonl")
    snaps = _read_jsonl(directory / "snapshots.jsonl")
    rows = [
        {
            "ticket_key": e["ticket_key"],
            "history_id": e["history_id"],
            "field": e["field"],
            "from_value": e["from_value"],
            "to_value": e["to_value"],
            "author_type": e["author_type"],
            "at": datetime.fromisoformat(e["at"]),
            "simulated": True,
        }
        for e in events
    ]
    report = SyncReport()
    report.changelog_rows = store_changelog(engine, rows)
    upsert_snapshots(
        engine,
        [
            {
                "ticket_key": s["ticket_key"],
                "created_at": datetime.fromisoformat(s["created_at"]),
                "resolved_at": datetime.fromisoformat(s["resolved_at"])
                if s.get("resolved_at")
                else None,
                "status": s["status"],
                "priority": s["priority"],
                "queue": s["queue"],
                "assignee": s.get("assignee"),
                "sla_first_response": None,
                "sla_resolution": None,
                "simulated": True,
            }
            for s in snaps
        ],
    )
    report.issues = len(snaps)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync the Jira changelog (SPEC §18)")
    parser.add_argument("--load-simulated", action="store_true",
                        help="load the SIMULATED histories from data/histories")  # fmt: skip
    parser.add_argument("--full", action="store_true", help="ignore the cursor")
    args = parser.parse_args(argv)

    from app.core.logging import configure_logging
    from app.core.settings import get_settings
    from app.db.session import get_engine

    configure_logging()
    settings = get_settings()
    engine = get_engine(settings.database_url)
    if args.load_simulated:
        report = load_simulated(engine)
        print(
            f"SIMULATED histories: {report.issues} snapshots, "
            f"{report.changelog_rows} new changelog rows"
        )
        return 0
    from app.integrations.jsm.client import build_jsm_client

    with build_jsm_client(settings) as client:
        report = sync_live(engine, client, full=args.full)
    print(
        f"live sync: {report.issues} issues, {report.changelog_rows} new changelog rows, "
        f"{report.final_values} final values, {len(report.errors)} errors, cursor={report.cursor}"
    )
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
