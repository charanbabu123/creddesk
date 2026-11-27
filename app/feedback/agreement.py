"""Field agreement (SPEC §16): for every field CredDesk set, compare its value with the field's
final value from the Jira changelog. This is triage's production accuracy, and it works because
CredDesk writes through its own Atlassian account (changelog author_type = creddesk).

Live and simulated changelogs are reported separately (never mixed)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, select

from app.analytics.metrics import canonical_field, level_of
from app.db.models import Feedback, JiraChangelog
from evals.stats import wilson

AI_FIELDS = ("intent", "product_area", "persona", "component", "priority", "root_cause",
             "resolution_code")  # fmt: skip


@dataclass(frozen=True)
class FieldOutcome:
    ticket_key: str
    field: str
    ai_value: str
    final_value: str | None
    final_set_by: str
    intent: str | None
    week: str

    @property
    def agrees(self) -> bool:
        return self.ai_value == self.final_value


def _value(field: str, value: str | None) -> str | None:
    return level_of(value) if field == "priority" else value


def outcomes_from_rows(
    rows: list[tuple[str, str, str | None, str, datetime]],
) -> list[FieldOutcome]:
    """rows: (ticket_key, field, to_value, author_type, at), in any order."""
    by_ticket: dict[str, list[tuple[str, str | None, str, datetime]]] = defaultdict(list)
    for key, field, to_value, author, at in rows:
        canonical = canonical_field(field)
        if canonical in AI_FIELDS:
            by_ticket[key].append((canonical, to_value, author, at))
    out: list[FieldOutcome] = []
    for key, events in by_ticket.items():
        events.sort(key=lambda e: e[3])
        final_intent = next((e[1] for e in reversed(events) if e[0] == "intent" and e[1]), None)
        for field in AI_FIELDS:
            mine = [e for e in events if e[0] == field]
            ai = next((e for e in mine if e[2] == "creddesk" and e[1]), None)
            if ai is None:
                continue
            last = mine[-1]
            ai_value = _value(field, ai[1])
            if ai_value is None:
                continue
            iso = ai[3].isocalendar()
            out.append(
                FieldOutcome(
                    ticket_key=key,
                    field=field,
                    ai_value=ai_value,
                    final_value=_value(field, last[1]),
                    final_set_by=last[2],
                    intent=final_intent,
                    week=f"{iso.year}-W{iso.week:02d}",
                )
            )
    return out


def _rate(items: list[FieldOutcome]) -> dict[str, Any]:
    n = len(items)
    k = sum(1 for i in items if i.agrees)
    lo, hi = wilson(k, n)
    return {"agreement": round(k / n, 4) if n else None, "agree": k, "n": n,
            "ci": [round(lo, 4), round(hi, 4)] if n else None}  # fmt: skip


def summarize(outcomes: list[FieldOutcome]) -> dict[str, Any]:
    by_field: dict[str, list[FieldOutcome]] = defaultdict(list)
    by_intent: dict[str, dict[str, list[FieldOutcome]]] = defaultdict(lambda: defaultdict(list))
    by_week: dict[str, dict[str, list[FieldOutcome]]] = defaultdict(lambda: defaultdict(list))
    for o in outcomes:
        by_field[o.field].append(o)
        by_intent[o.intent or "unknown"][o.field].append(o)
        by_week[o.week][o.field].append(o)
    return {
        "overall": _rate(outcomes),
        "by_field": {f: _rate(v) for f, v in sorted(by_field.items())},
        "by_intent": {
            i: {f: _rate(v) for f, v in sorted(fields.items())}
            for i, fields in sorted(by_intent.items())
        },
        "by_week": {
            w: {f: _rate(v) for f, v in sorted(fields.items())}
            for w, fields in sorted(by_week.items())
        },
        "disagreements": [
            {
                "ticket_key": o.ticket_key,
                "field": o.field,
                "ai_value": o.ai_value,
                "final_value": o.final_value,
                "final_set_by": o.final_set_by,
            }
            for o in outcomes
            if not o.agrees
        ][:50],
    }


def field_agreement(engine: Engine, *, simulated: bool) -> dict[str, Any]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                JiraChangelog.ticket_key,
                JiraChangelog.field,
                JiraChangelog.to_value,
                JiraChangelog.author_type,
                JiraChangelog.at,
            ).where(JiraChangelog.simulated.is_(simulated))
        ).all()
    result = summarize(outcomes_from_rows([tuple(r) for r in rows]))  # type: ignore[misc]
    result["data_label"] = "simulated" if simulated else "measured"
    return result


def feedback_summary(engine: Engine) -> dict[str, Any]:
    """Edit-ratio buckets, the ai-draft-bad label and the curation queue (live feedback only)."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                Feedback.bucket, Feedback.label, Feedback.curation_status, Feedback.edit_ratio
            ).where(Feedback.simulated.is_(False))
        ).all()
        bad_labels = conn.execute(
            select(JiraChangelog.ticket_key).where(
                JiraChangelog.field.in_(["labels", "Labels"]),
                JiraChangelog.to_value.like("%ai-draft-bad%"),
                JiraChangelog.simulated.is_(False),
            )
        ).all()
    buckets: dict[str, int] = defaultdict(int)
    curation: dict[str, int] = defaultdict(int)
    ratios = [float(r[3]) for r in rows if r[3] is not None]
    for bucket, _label, status, _ratio in rows:
        buckets[bucket or "no_draft"] += 1
        curation[status] += 1
    return {
        "data_label": "measured",
        "n": len(rows),
        "buckets": dict(buckets),
        "mean_edit_ratio": round(sum(ratios) / len(ratios), 4) if ratios else None,
        "ai_draft_bad": sum(1 for r in rows if r[1] == "ai-draft-bad")
        + len({r[0] for r in bad_labels}),
        "curation": dict(curation),
    }
