"""Backup helpers that need no Docker: count comparison, retention, manifests, checksums."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.ops.backup import BackupError, Manifest, backups, compare_counts, prune, sha256


def test_compare_counts_reports_every_difference() -> None:
    assert compare_counts({"a": 1, "b": 2}, {"a": 1, "b": 2}) == []
    problems = compare_counts({"a": 1, "b": 2}, {"a": 0, "c": 5})
    assert problems == ["missing table b", "unexpected table c", "a: expected 1 rows, restored 0"]


def _touch(d: Path, stamp: str) -> Path:
    dump = d / f"creddesk-{stamp}.dump"
    dump.write_bytes(b"x")
    dump.with_suffix(".json").write_text("{}", encoding="utf-8")
    return dump


def test_prune_keeps_the_newest_and_their_manifests(tmp_path: Path) -> None:
    stamps = ["20261101T000000Z", "20261102T000000Z", "20261103T000000Z"]
    for s in stamps:
        _touch(tmp_path, s)
    (tmp_path / "unrelated.dump").write_bytes(b"keep me")
    removed = prune(tmp_path, keep=2)
    assert sorted(p.name for p in removed) == [
        "creddesk-20261101T000000Z.dump",
        "creddesk-20261101T000000Z.json",
    ]
    assert [p.name for p in backups(tmp_path)] == [f"creddesk-{s}.dump" for s in stamps[1:]]
    assert (tmp_path / "unrelated.dump").exists()
    with pytest.raises(BackupError):
        prune(tmp_path, keep=0)


def test_manifest_round_trip_and_checksum(tmp_path: Path) -> None:
    dump = tmp_path / "creddesk-x.dump"
    dump.write_bytes(b"abc")
    m = Manifest(
        file=dump.name,
        sha256=sha256(dump),
        size_bytes=3,
        created_at="2026-11-27T00:00:00+00:00",
        alembic_revision="0005",
        row_counts={"jobs": 3},
    )
    path = dump.with_suffix(".json")
    path.write_text(m.to_json(), encoding="utf-8")
    assert Manifest.load(path) == m
    assert m.sha256 == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
