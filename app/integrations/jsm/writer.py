"""The validated action layer for every JSM write (CLAUDE.md rules 4, 5, 6 and 10; SPEC §10).

Nothing else may write to JSM. Before any call, a write must pass all of these checks:
- **allow-list:** the field is in `config/jsm_fields.yaml`, and the value is one the schema
  allows (select fields), a number in [0, 1] (AI confidence), or a P1 to P3 priority. P0 is never
  set (rule 6): it becomes P1 plus the `p0-suggested` label and an alert. Labels must be on the
  native label list.
- **sandbox project only:** enforced again by the client on every issue key.
- **human wins:** the issue's changelog is read first. If anyone other than CredDesk's own account
  ever set that field, CredDesk skips it and records the skip (rule 5).
- **idempotency:** each write runs once per (ticket, action, source event) through the `actions`
  table (rule 10), so webhook retries and job retries can't double-write.
Every outcome is recorded in `ticket_fields` (AI value, confidence, write status) for field
agreement (SPEC §16). Model output never reaches this layer unvalidated, and project ids, URLs,
field ids and transitions never come from model text.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.agent.schemas import SupportSchema, load_schema
from app.db.models import TicketField
from app.integrations.jsm.base import JSMClient
from app.queue.actions import action_key, run_once

log = logging.getLogger(__name__)

FIELDS_PATH = Path(__file__).resolve().parents[3] / "config" / "jsm_fields.yaml"
AUTO_PRIORITIES = frozenset({"P1", "P2", "P3"})


class WriteRefused(ValueError):
    """The write is not allowed (field, value, label or priority outside the allow-list)."""


@dataclass
class AllowList:
    fields: dict[str, dict[str, Any]]  # key -> spec (name, type, allowed values)
    labels: frozenset[str]
    priorities: dict[str, str]

    @classmethod
    def load(cls, path: Path = FIELDS_PATH, schema: SupportSchema | None = None) -> AllowList:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        schema = schema or load_schema()
        fields: dict[str, dict[str, Any]] = {}
        for spec in data.get("custom_fields", []):
            values: list[str] | None = None
            if "values_from" in spec:
                values = schema.values(str(spec["values_from"]).removeprefix("schema:"))
            elif "values" in spec:
                values = [str(v) for v in spec["values"]]
            fields[spec["key"]] = {"name": spec["name"], "type": spec["type"], "values": values}
        native = data.get("native", {})
        return cls(fields, frozenset(native.get("labels", [])), dict(native.get("priority", {})))

    def check(self, name: str, value: Any) -> None:
        if name == "priority":
            if value == "P0":
                raise WriteRefused("P0 is never set automatically; suggest it with a label")
            if value not in AUTO_PRIORITIES or value not in self.priorities:
                raise WriteRefused(f"priority {value!r} is not allowed")
            return
        spec = self.fields.get(name)
        if spec is None:
            raise WriteRefused(f"field {name!r} is not on the allow-list")
        if spec["type"] == "number":
            if not isinstance(value, int | float) or not 0.0 <= float(value) <= 1.0:
                raise WriteRefused(f"{name!r} must be a number between 0 and 1")
            return
        if spec["values"] is not None and value not in spec["values"]:
            raise WriteRefused(f"{value!r} is not an allowed value for {name!r}")

    def changelog_name(self, name: str) -> str:
        return "priority" if name == "priority" else str(self.fields[name]["name"])


@dataclass
class WriteReport:
    written: dict[str, Any] = field(default_factory=dict)
    skipped_human: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    already_done: bool = False


class JSMWriter:
    def __init__(
        self,
        engine: Engine,
        client: JSMClient,
        allow: AllowList | None = None,
        *,
        dry_run: bool = False,
    ) -> None:
        self.engine = engine
        self.client = client
        self.allow = allow or AllowList.load()
        self.dry_run = dry_run

    def _human_set(self, key: str) -> set[str]:
        """Changelog field names that someone other than CredDesk has ever changed."""
        own = self.client.myself_account_id()
        return {
            item.field.lower()
            for item in self.client.changelog(key)
            if item.author_account_id and item.author_account_id != own
        }

    def write_fields(
        self,
        ticket_key: str,
        values: Mapping[str, Any],
        source_event_id: str,
        *,
        confidences: Mapping[str, float] | None = None,
    ) -> WriteReport:
        report = WriteReport()
        allowed: dict[str, Any] = {}
        for name, value in values.items():
            try:
                self.allow.check(name, value)
            except WriteRefused as exc:
                report.refused[name] = str(exc)
                continue
            allowed[name] = value
        human = self._human_set(ticket_key) if allowed else set()
        for name in list(allowed):
            if self.allow.changelog_name(name).lower() in human:
                report.skipped_human.append(name)
                del allowed[name]
        if allowed:
            result = run_once(
                self.engine,
                action_key(ticket_key, "set_fields", source_event_id),
                "set_fields",
                ticket_key,
                lambda: None if self.dry_run else self.client.set_fields(ticket_key, allowed),
                dry_run=self.dry_run,
                reconcile=lambda: None,  # a PUT of the same values is safe to repeat
            )
            report.already_done = not result.executed
            report.written = allowed
        self._record(ticket_key, values, report, confidences or {})
        log.info(
            "jsm field write",
            extra={
                "ticket_key": ticket_key,
                "written": sorted(report.written),
                "skipped_human": report.skipped_human,
                "refused": sorted(report.refused),
            },
        )
        return report

    def add_labels(self, ticket_key: str, labels: list[str], source_event_id: str) -> list[str]:
        ok = [label for label in labels if label in self.allow.labels]
        refused = sorted(set(labels) - set(ok))
        if refused:
            log.warning("labels refused", extra={"ticket_key": ticket_key, "labels": refused})
        if ok:
            run_once(
                self.engine,
                action_key(ticket_key, "add_labels:" + ",".join(sorted(ok)), source_event_id),
                "add_labels",
                ticket_key,
                lambda: None if self.dry_run else self.client.add_labels(ticket_key, ok),
                dry_run=self.dry_run,
                reconcile=lambda: None,  # adding labels again is harmless
            )
        return ok

    def comment(
        self, ticket_key: str, body: str, *, internal: bool, action: str, source_event_id: str
    ) -> str | None:
        result = run_once(
            self.engine,
            action_key(ticket_key, f"comment:{action}", source_event_id),
            "comment_internal" if internal else "comment_public",
            ticket_key,
            lambda: (
                None
                if self.dry_run
                else self.client.add_comment(ticket_key, body, internal=internal)
            ),
            dry_run=self.dry_run,
            # a comment isn't idempotent: after an unknown outcome, look for it before re-posting
            reconcile=lambda: self.client.find_comment(ticket_key, body, internal=internal),
        )
        return result.response_ref

    def _record(
        self,
        ticket_key: str,
        values: Mapping[str, Any],
        report: WriteReport,
        confidences: Mapping[str, float],
    ) -> None:
        rows = []
        for name, value in values.items():
            status = ("written" if name in report.written
                      else "skipped_human" if name in report.skipped_human
                      else "refused")  # fmt: skip
            rows.append(
                {
                    "ticket_key": ticket_key,
                    "field": name,
                    "ai_value": str(value),
                    "ai_confidence": confidences.get(name),
                    "write_status": status,
                }
            )
        if not rows:
            return
        stmt = pg_insert(TicketField).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[TicketField.ticket_key, TicketField.field],
            set_={
                "ai_value": stmt.excluded.ai_value,
                "ai_confidence": stmt.excluded.ai_confidence,
                "write_status": stmt.excluded.write_status,
            },
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)
