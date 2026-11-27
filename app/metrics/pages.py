"""Dashboard page payloads (SPEC §24) for `GET /metrics/pages/{page}`.

Each page is {"page", "title", "generated_at", "panels": [Panel]}; every panel and KPI carries a
data label: measured (live CredDesk data), synthetic (measured on the synthetic eval/replay sets),
simulated (§7.3 histories, simulated widget sessions), assumption (config values), or not_run
(the source doesn't exist yet; the note says what produces it). Sources are never mixed in one
number. Nothing here shows the gateway hostname or any secret.
"""

from __future__ import annotations

import json
import statistics
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from sqlalchemy import Engine, func, select, text

from app.analytics.metrics import support_report
from app.db.models import AgentRun, AssistSession, LLMCall, MetricEvent, Ticket
from app.feedback.agreement import feedback_summary, field_agreement
from app.intel.run import latest_report as intel_latest
from app.metrics.assumptions import current_values, value_map
from evals.stats import wilson

REPO_ROOT = Path(__file__).resolve().parents[2]
REPORTS_DIR = REPO_ROOT / "evals" / "reports"
REPLAY_DIR = REPO_ROOT / "data" / "replay"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"
DataLabel = Literal["measured", "simulated", "synthetic", "assumption", "not_run"]
PAGES = ("overview", "quality", "support", "deflection", "intel", "cost", "methodology")
TITLES = {
    "overview": "Overview",
    "quality": "Quality",
    "support": "Support analytics",
    "deflection": "Deflection & discovery",
    "intel": "Product intelligence",
    "cost": "Cost, latency & TCO",
    "methodology": "Methodology & assumptions",
}
_CAUTION = ("not_run", "simulated", "assumption", "synthetic", "measured")
DEFLECTION_SIMILARITY = 0.85
DEFLECTION_WINDOW = timedelta(days=7)


# ----------------------------------------------------------------------------- builders


def kpi(
    label: str,
    value: float | None,
    data_label: DataLabel,
    *,
    unit: str | None = None,
    n: int | None = None,
    ci: list[float] | None = None,
) -> dict[str, Any]:
    return {
        "label": label,
        "value": None if value is None else round(float(value), 4),
        "unit": unit,
        "n": n,
        "ci": ci,
        "data_label": data_label if value is not None else "not_run",
    }


def panel(
    pid: str,
    title: str,
    kind: str,
    data_label: DataLabel,
    *,
    note: str | None = None,
    kpis: list[dict[str, Any]] | None = None,
    columns: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    x: list[str] | None = None,
    series: list[dict[str, Any]] | None = None,
    markdown: str = "",
) -> dict[str, Any]:
    return {
        "id": pid,
        "title": title,
        "kind": kind,
        "data_label": data_label,
        "note": note,
        "kpis": kpis or [],
        "columns": columns or [],
        "rows": rows or [],
        "x": x or [],
        "series": series or [],
        "markdown": markdown,
    }


def not_run(pid: str, title: str, note: str) -> dict[str, Any]:
    return panel(pid, title, "text", "not_run", note=note, markdown=f"**Not run yet.** {note}")


def panel_label(kpis: list[dict[str, Any]]) -> DataLabel:
    labels = {k["data_label"] for k in kpis}
    if labels == {"not_run"} or not labels:
        return "not_run"
    for label in _CAUTION[1:]:
        if label in labels:
            return label  # type: ignore[return-value]
    return "measured"


def _rate_kpi(label: str, data: dict[str, Any] | None, data_label: DataLabel) -> dict[str, Any]:
    if not data or data.get("value") is None:
        return kpi(label, None, "not_run")
    return kpi(label, data["value"], data_label, unit="ratio", n=data.get("n"), ci=data.get("ci"))


def _pct(value: Any) -> Any:
    return None if value is None else round(float(value), 4)


# ------------------------------------------------------------------------------- sources


class Sources:
    """Lazily loaded data sources for one page build (each read at most once)."""

    def __init__(
        self, engine: Engine, reports_dir: Path = REPORTS_DIR, replay_dir: Path = REPLAY_DIR
    ) -> None:
        self.engine = engine
        self.reports_dir = reports_dir
        self.replay_dir = replay_dir
        self._cache: dict[str, Any] = {}

    def _get(self, name: str, fn: Callable[[], Any]) -> Any:
        if name not in self._cache:
            self._cache[name] = fn()
        return self._cache[name]

    def _json(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def eval_report(self) -> dict[str, Any] | None:
        return self._get("eval", lambda: self._json(self.reports_dir / "latest.json"))  # type: ignore[no-any-return]

    def tco(self) -> dict[str, Any] | None:
        return self._get("tco", lambda: self._json(self.reports_dir / "tco_latest.json"))  # type: ignore[no-any-return]

    def retrieval(self) -> dict[str, dict[str, Any]]:
        def load() -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for path in sorted(self.reports_dir.glob("retrieval-*.json")):
                data = self._json(path)
                if data and data.get("kind") == "retrieval":
                    out[str(data.get("split"))] = data  # newest wins (sorted by timestamp)
            return out

        return self._get("retrieval", load)  # type: ignore[no-any-return]

    def replay(self) -> dict[str, Any] | None:
        def load() -> dict[str, Any] | None:
            files = sorted(self.replay_dir.glob("*.summary.json"), key=lambda p: p.stat().st_mtime)
            if not files:
                return None
            data = self._json(files[-1])
            if data is not None:
                data["_file"] = files[-1].name
            return data

        return self._get("replay", load)  # type: ignore[no-any-return]

    def support(self) -> dict[str, Any]:
        return self._get("support", lambda: support_report(self.engine))  # type: ignore[no-any-return]

    def agreement(self, simulated: bool) -> dict[str, Any]:
        return self._get(  # type: ignore[no-any-return]
            f"agreement:{simulated}", lambda: field_agreement(self.engine, simulated=simulated)
        )

    def assumptions(self) -> dict[str, float]:
        return self._get("assumptions", lambda: value_map(self.engine))  # type: ignore[no-any-return]

    def widget(self, simulated: bool) -> dict[str, Any]:
        return self._get(  # type: ignore[no-any-return]
            f"widget:{simulated}", lambda: widget_funnel(self.engine, simulated=simulated)
        )

    def latency(self) -> dict[str, Any]:
        return self._get("latency", lambda: run_latency(self.engine))  # type: ignore[no-any-return]


def _eval_value(report: dict[str, Any] | None, *names: str) -> dict[str, Any] | None:
    """A metric from the eval report: a gate row, or a value in `metrics`."""
    if not report:
        return None
    for gate in report.get("gates") or []:
        if gate.get("metric") in names and gate.get("status") != "not_run":
            return {"value": gate.get("value"), "n": gate.get("n"), "ci": gate.get("ci")}
    metrics = report.get("metrics") or {}
    for name in names:
        value = metrics.get(name)
        if isinstance(value, dict) and "value" in value:
            return {"value": value["value"], "n": value.get("n"), "ci": value.get("ci")}
        if isinstance(value, int | float):
            return {"value": value, "n": None, "ci": None}
    return None


# ------------------------------------------------------------------------- live metrics


def widget_funnel(engine: Engine, *, simulated: bool) -> dict[str, Any]:
    """Widget funnel and TRUE deflection (SPEC §17): a resolved_confirmed session counts as
    deflected only if the same user opened no escalated session on a similar topic (cosine >
    0.85 on topic embeddings, or the same topic text when embeddings are missing) and filed no
    ticket within 7 days. Abandoned sessions are their own bucket, never deflected."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                AssistSession.id,
                AssistSession.user_ref,
                AssistSession.outcome,
                AssistSession.started_at,
                AssistSession.first_answer_ms,
                AssistSession.topic,
            ).where(AssistSession.simulated.is_(simulated))
        ).all()
        outcomes = Counter(r.outcome for r in rows)
        resolved = [r for r in rows if r.outcome == "resolved_confirmed"]
        deflected = 0
        for r in resolved:
            later = conn.execute(
                text(
                    "SELECT count(*) FROM assist_sessions b, assist_sessions a "
                    "WHERE a.id = :id AND b.user_ref = a.user_ref AND b.id <> a.id "
                    "AND b.outcome = 'escalated' AND b.simulated = a.simulated "
                    "AND b.started_at BETWEEN a.started_at AND a.started_at + interval '7 days' "
                    "AND (CASE WHEN a.topic_embedding IS NOT NULL "
                    "AND b.topic_embedding IS NOT NULL "
                    "THEN 1 - (a.topic_embedding <=> b.topic_embedding) > :sim "
                    "ELSE coalesce(a.topic, '') = coalesce(b.topic, '') END)"
                ),
                {"id": r.id, "sim": DEFLECTION_SIMILARITY},
            ).scalar_one()
            tickets = 0
            if not simulated:
                tickets = conn.execute(
                    select(func.count())
                    .select_from(Ticket)
                    .where(
                        func.lower(Ticket.requester_email) == func.lower(r.user_ref),
                        Ticket.source != "widget",
                        Ticket.created_at.between(r.started_at, r.started_at + DEFLECTION_WINDOW),
                    )
                ).scalar_one()
            if not later and not tickets:
                deflected += 1
    n = len(rows)
    lo, hi = wilson(deflected, n)
    answer_ms = [r.first_answer_ms for r in rows if r.first_answer_ms is not None]
    return {
        "sessions": n,
        "outcomes": {
            k: outcomes.get(k, 0) for k in ("resolved_confirmed", "escalated", "abandoned", "open")
        },
        "true_deflection": {
            "value": round(deflected / n, 4) if n else None,
            "successes": deflected,
            "n": n,
            "ci": [round(lo, 4), round(hi, 4)] if n else None,
        },
        "time_to_answer_ms": {
            "median": statistics.median(answer_ms) if answer_ms else None,
            "n": len(answer_ms),
        },
    }


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return float(ordered[idx])


def run_latency(engine: Engine) -> dict[str, Any]:
    """Agent-run latency (live/demo runs) and LLM call latency per model (all recorded calls)."""
    with engine.connect() as conn:
        runs = conn.execute(
            select(
                AgentRun.source,
                AgentRun.started_at,
                AgentRun.finished_at,
                AgentRun.tokens_in,
                AgentRun.tokens_out,
            ).where(AgentRun.finished_at.is_not(None))
        ).all()
        calls = conn.execute(
            select(LLMCall.model, LLMCall.latency_ms, LLMCall.tokens_in, LLMCall.tokens_out)
        ).all()
    by_source: dict[str, list[float]] = {}
    tokens: dict[str, list[int]] = {}
    for source, start, end, tin, tout in runs:
        if end is None:
            continue
        by_source.setdefault(source, []).append((end - start).total_seconds() * 1000)
        tokens.setdefault(source, []).append(int(tin or 0) + int(tout or 0))
    by_model: dict[str, list[float]] = {}
    for model, latency, _tin, _tout in calls:
        if latency is not None:
            by_model.setdefault(model, []).append(float(latency))
    return {
        "runs": {
            s: {
                "n": len(v),
                "p50_ms": _quantile(v, 0.5),
                "p95_ms": _quantile(v, 0.95),
                "tokens_mean": round(statistics.fmean(tokens[s]), 1) if tokens[s] else None,
            }
            for s, v in sorted(by_source.items())
        },
        "llm_calls": {
            m: {"n": len(v), "p50_ms": _quantile(v, 0.5), "p95_ms": _quantile(v, 0.95)}
            for m, v in sorted(by_model.items())
        },
    }


def _support_section(src: Sources) -> tuple[dict[str, Any], DataLabel, str]:
    report = src.support()
    live = report["live"]
    if live["overall"]["tickets"] - live["overall"]["missing_history"] > 0:
        return live, "measured", "live"
    return report["simulated"], "simulated", "simulated"


def _agreement(src: Sources) -> tuple[dict[str, Any], DataLabel]:
    live = src.agreement(False)
    if live["overall"]["n"]:
        return live, "measured"
    return src.agreement(True), "simulated"


def _cost_per_ticket(src: Sources) -> tuple[float | None, str]:
    values = src.assumptions()
    hourly = values.get("agent_hourly_usd", 0.0)
    tco = src.tco() or {}
    llm: float | None = None
    if tco.get("status") == "measured":
        costs = [m.get("cost_per_1k_usd") for m in tco.get("models", [])]
        costs = [c for c in costs if c is not None]
        llm = min(costs) / 1000 if costs else None
    human = values.get("human_minutes_with_draft", 0.0) / 60 * hourly
    if llm is None:
        return round(human, 4), "human review of a draft only; LLM cost NOT RUN (needs evals.tco)"
    return round(human + llm, 4), "human review of a draft + LLM GPU share (cheapest model)"


# ----------------------------------------------------------------------------- pages


def page_overview(src: Sources) -> list[dict[str, Any]]:
    report = src.eval_report()
    support, support_label, support_source = _support_section(src)
    overall = support["overall"]
    agreement, agreement_label = _agreement(src)
    widget_live = src.widget(False)
    widget: dict[str, Any]
    widget_label: DataLabel
    widget, widget_label = widget_live, "measured"
    if not widget_live["sessions"]:
        widget, widget_label = src.widget(True), "simulated"
    latency = src.latency()["runs"]
    live_runs = {k: v for k, v in latency.items() if k in ("live", "demo")}
    p95 = max((v["p95_ms"] for v in live_runs.values() if v["p95_ms"] is not None), default=None)
    cost, cost_note = _cost_per_ticket(src)
    kpis = [
        _rate_kpi("Automation rate", _eval_value(report, "automation_rate"), "synthetic"),
        _rate_kpi(
            "Wrong-auto-reply rate", _eval_value(report, "wrong_auto_reply_rate"), "synthetic"
        ),
        _rate_kpi("True deflection", widget["true_deflection"], widget_label),
        kpi(
            "Field agreement",
            agreement["overall"]["agreement"],
            agreement_label,
            unit="ratio",
            n=agreement["overall"]["n"],
            ci=agreement["overall"]["ci"],
        ),
        _rate_kpi("Reopen rate", overall["reopen_rate"], support_label),
        _rate_kpi("SLA attainment (resolution)", overall["resolution_attainment"], support_label),
        _rate_kpi(
            "SLA attainment (first response)", overall["first_response_attainment"], support_label
        ),
        kpi(
            "Turnaround (median)",
            overall["turnaround_business_hours"]["median"],
            support_label,
            unit="business hours",
            n=overall["turnaround_business_hours"]["n"],
        ),
        kpi("Cost per ticket", cost, "assumption", unit="USD"),
        kpi(
            "p95 latency (live/demo runs)",
            p95,
            "measured",
            unit="ms",
            n=sum(v["n"] for v in live_runs.values()) or None,
        ),
    ]
    notes = [
        "Automation and wrong-auto-reply rates come from the eval suite on synthetic tickets "
        "(evals/reports/latest.json)" + ("" if report else ": NOT RUN yet"),
        f"Support metrics: {support_source} data",
        f"Cost per ticket: {cost_note}",
    ]
    panels = [panel("kpis", "Key metrics", "kpis", panel_label(kpis), note="; ".join(notes) + ".",
                    kpis=kpis)]  # fmt: skip
    panels.append(_model_table(src))
    return panels


def _model_table(src: Sources) -> dict[str, Any]:
    tco = src.tco()
    if not tco or tco.get("status") != "measured" or not tco.get("models"):
        return not_run(
            "models",
            "Model comparison",
            "Needs `uv run python -m evals.tco` (a batch job on >= 200 test tickets; ask first).",
        )
    rows = [
        [
            m.get("model"),
            m.get("n"),
            _pct(m.get("intent_macro_f1")),
            _pct(m.get("schema_valid_rate")),
            m.get("latency_p50_ms"),
            m.get("latency_p95_ms"),
            m.get("tickets_per_hour"),
            m.get("cost_per_1k_usd"),
        ]
        for m in tco["models"]
    ]
    return panel(
        "models",
        "Model comparison",
        "table",
        "synthetic",
        note="Measured on synthetic test tickets; cost per 1,000 uses the GPU-hour assumption.",
        columns=[
            "model",
            "n",
            "intent macro-F1",
            "schema-valid",
            "p50 ms",
            "p95 ms",
            "tickets/hour",
            "USD per 1k (assumption)",
        ],
        rows=rows,
    )


def page_quality(src: Sources) -> list[dict[str, Any]]:
    panels: list[dict[str, Any]] = []
    report = src.eval_report()
    if report:
        gates = report.get("gates") or []
        panels.append(
            panel(
                "gates",
                f"Eval gates ({report.get('suite', '?')} suite, {report.get('generated_at', '')})",
                "table",
                "synthetic",
                note="Wilson 95% intervals; gates from evals/thresholds.yaml.",
                columns=["metric", "value", "gate", "n", "95% CI", "status"],
                rows=[
                    [
                        g.get("metric"),
                        _pct(g.get("value")),
                        f"{g.get('op', '')} {g.get('gate', '')}".strip(),
                        g.get("n"),
                        None if not g.get("ci") else f"{g['ci'][0]:.3f}-{g['ci'][1]:.3f}",
                        g.get("status"),
                    ]
                    for g in gates
                ],
            )
        )
        for name, matrix in (report.get("confusion") or {}).items():
            labels = matrix.get("labels") or []
            panels.append(
                panel(
                    f"confusion-{name}",
                    f"Confusion matrix: {name} (rows gold, columns predicted)",
                    "table",
                    "synthetic",
                    columns=["gold \\ predicted", *labels],
                    rows=[
                        [g, *row]
                        for g, row in zip(labels, matrix.get("matrix") or [], strict=False)
                    ],
                )
            )
    else:
        panels.append(not_run("gates", "Eval gates", "Needs `uv run python -m evals.run`."))
    replay = src.replay()
    if replay:
        rows = [[k, _pct(v)] for k, v in sorted((replay.get("field_accuracy") or {}).items())]
        for key in ("mode_accuracy", "escalation_recall", "priority_exact_accuracy",
                    "p0_p1_recall", "verification_accuracy", "auto_rate"):  # fmt: skip
            if key in replay:
                rows.append([key, _pct(replay[key])])
        panels.append(
            panel(
                "replay",
                f"Latest replay ({replay.get('_file')}, n={replay.get('n')})",
                "table",
                "synthetic",
                note="Replay on synthetic tickets; triage source: "
                + ", ".join(f"{k}={v}" for k, v in (replay.get("triage_sources") or {}).items()),
                columns=["metric", "value"],
                rows=rows,
            )
        )
    retrieval = src.retrieval()
    if retrieval:
        rows = []
        for split, data in sorted(retrieval.items()):
            for mode, values in sorted((data.get("modes") or {}).items()):
                agg = values.get("aggregates") or {}
                success5 = agg.get("success@5") or {}
                rows.append(
                    [
                        split,
                        mode,
                        _pct(agg.get("recall@5")),
                        _pct(agg.get("mrr")),
                        _pct(agg.get("ndcg@10")),
                        _pct(success5.get("value")),
                        (agg.get("latency_ms") or {}).get("p95"),
                    ]
                )
        panels.append(
            panel(
                "retrieval",
                "Retrieval (vector vs keyword vs hybrid)",
                "table",
                "synthetic",
                note="Phase 2 retrieval evals on the 40-question set (20 dev / 20 test).",
                columns=["split", "mode", "recall@5", "MRR", "nDCG@10", "success@5", "p95 ms"],
                rows=rows,
            )
        )
    agreement, label = _agreement(src)
    panels.append(
        panel(
            "field-agreement",
            "Field agreement (AI value vs final value)",
            "table",
            label,
            note="From the Jira changelog: CredDesk's first value vs the field's final value.",
            columns=["field", "agreement", "n", "95% CI"],
            rows=[
                [
                    f,
                    v["agreement"],
                    v["n"],
                    None if not v["ci"] else f"{v['ci'][0]:.3f}-{v['ci'][1]:.3f}",
                ]
                for f, v in agreement["by_field"].items()
            ],
        )
    )
    fb = feedback_summary(src.engine)
    panels.append(
        panel(
            "feedback",
            "Draft feedback",
            "kpis",
            "measured" if fb["n"] else "not_run",
            note="Edit ratio buckets: accepted <= 0.1 < edited <= 0.5 < rewritten.",
            kpis=[
                kpi("Drafts with feedback", fb["n"] or None, "measured"),
                kpi("Mean edit ratio", fb["mean_edit_ratio"], "measured"),
                kpi("Accepted", fb["buckets"].get("accepted") if fb["n"] else None, "measured"),
                kpi("ai-draft-bad", fb["ai_draft_bad"] if fb["n"] else None, "measured"),
            ],
        )
    )
    return panels


def _split_table(section: dict[str, Any], split: str) -> tuple[list[str], list[list[Any]]]:
    columns = [split, "tickets", "reopen rate", "FR SLA", "resolution SLA", "median turnaround h",
               "p90 turnaround h", "escalation rate", "handoffs/ticket"]  # fmt: skip
    rows = [
        [
            name,
            agg["tickets"],
            agg["reopen_rate"]["value"],
            agg["first_response_attainment"]["value"],
            agg["resolution_attainment"]["value"],
            agg["turnaround_business_hours"]["median"],
            agg["turnaround_business_hours"]["p90"],
            agg["escalation_rate"]["value"],
            agg["handoffs_per_ticket"],
        ]
        for name, agg in section[f"by_{split}"].items()
    ]
    return columns, rows


def page_support(src: Sources) -> list[dict[str, Any]]:
    report = src.support()
    panels: list[dict[str, Any]] = []
    for source in ("live", "simulated"):
        section = report[source]
        label: DataLabel = "measured" if source == "live" else "simulated"
        overall = section["overall"]
        if overall["tickets"] == 0:
            panels.append(
                not_run(
                    f"{source}-kpis",
                    f"Support metrics ({source})",
                    "No live tickets synced yet: run `uv run python -m app.analytics.sync`."
                    if source == "live"
                    else "Load the histories: `uv run python -m app.analytics.sync "
                    "--load-simulated`.",
                )
            )
            continue
        kpis = [
            kpi("Tickets", overall["tickets"], label),
            _rate_kpi("Reopen rate", overall["reopen_rate"], label),
            _rate_kpi("First-response SLA", overall["first_response_attainment"], label),
            _rate_kpi("Resolution SLA", overall["resolution_attainment"], label),
            kpi(
                "Median turnaround",
                overall["turnaround_business_hours"]["median"],
                label,
                unit="business hours",
            ),
            kpi(
                "First response (median)",
                overall["first_response_minutes"]["median"],
                label,
                unit="minutes",
            ),
            _rate_kpi("Escalation rate", overall["escalation_rate"], label),
            kpi("Handoffs per ticket", overall["handoffs_per_ticket"], label),
        ]
        prefix = "SIMULATED histories (SPEC §7.3). " if source == "simulated" else ""
        panels.append(
            panel(
                f"{source}-kpis",
                f"Support metrics ({source})",
                "kpis",
                label,
                note=prefix + f"Reopen policy: {report['policy']['reopen_policy']} "
                "(assumption); SLA goals are illustrative assumptions.",
                kpis=kpis,
            )
        )
        for split, title in (("mode", "AI vs human (by AI mode)"), ("priority", "By priority"),
                             ("pod", "By pod"), ("intent", "By intent")):  # fmt: skip
            columns, rows = _split_table(section, split)
            panels.append(panel(f"{source}-{split}", f"{title} ({source})", "table", label,
                                columns=columns, rows=rows))  # fmt: skip
        dist = overall["reopen_distribution"]
        panels.append(
            panel(
                f"{source}-reopens",
                f"Reopen count distribution ({source})",
                "bar",
                label,
                x=list(dist),
                series=[{"name": "tickets", "values": list(dist.values())}],
            )
        )
        tis = overall["time_in_status_median_hours"]
        panels.append(
            panel(
                f"{source}-status",
                f"Median hours in status ({source})",
                "bar",
                label,
                x=list(tis),
                series=[{"name": "hours", "values": list(tis.values())}],
            )
        )
        if source == "live" and section.get("sla_reconciliation") is not None:
            diffs = section["sla_reconciliation"]
            panels.append(
                panel(
                    "live-reconcile",
                    "SLA reconciliation vs JSM (live)",
                    "table",
                    "measured",
                    note=f"{len(diffs)} differences between computed SLA and JSM's own state.",
                    columns=["ticket", "metric", "computed met", "JSM met"],
                    rows=[
                        [d["ticket_key"], d["metric"], d["computed_met"], d["jsm_met"]]
                        for d in diffs
                    ],
                )
            )
    return panels


def page_deflection(src: Sources) -> list[dict[str, Any]]:
    panels: list[dict[str, Any]] = []
    for simulated in (False, True):
        funnel = src.widget(simulated)
        label: DataLabel = "simulated" if simulated else "measured"
        name = "simulated" if simulated else "live"
        if not funnel["sessions"]:
            panels.append(
                not_run(
                    f"widget-{name}",
                    f"Widget funnel ({name})",
                    "No widget sessions yet."
                    if not simulated
                    else "Widget simulation on the §7.4 question set has not run.",
                )
            )
            continue
        o = funnel["outcomes"]
        panels.append(
            panel(
                f"widget-{name}",
                f"Widget funnel ({name})",
                "bar",
                label,
                note="Abandoned sessions are their own bucket, never counted as deflected.",
                x=["sessions", "resolved_confirmed", "escalated", "abandoned", "open"],
                series=[
                    {
                        "name": "sessions",
                        "values": [
                            funnel["sessions"],
                            o["resolved_confirmed"],
                            o["escalated"],
                            o["abandoned"],
                            o["open"],
                        ],
                    }
                ],
            )
        )
        panels.append(
            panel(
                f"deflection-{name}",
                f"True deflection ({name})",
                "kpis",
                label,
                note="resolved_confirmed with no escalation or ticket from the same user on the "
                "same topic (cosine > 0.85) within 7 days.",
                kpis=[
                    _rate_kpi("True deflection", funnel["true_deflection"], label),
                    kpi(
                        "Median time to answer",
                        funnel["time_to_answer_ms"]["median"],
                        label,
                        unit="ms",
                        n=funnel["time_to_answer_ms"]["n"],
                    ),
                ],
            )
        )
    with src.engine.connect() as conn:
        notices = conn.execute(
            select(func.coalesce(func.sum(MetricEvent.value), 0)).where(
                MetricEvent.name == "proactive_notice_sent"
            )
        ).scalar_one()
    panels.append(
        panel(
            "proactive",
            "Proactive missing-information notices",
            "kpis",
            "measured",
            note="Notices written to the outbox (SPEC §25); none are emailed.",
            kpis=[kpi("Notices queued", float(notices), "measured")],
        )
    )
    discovery = REPO_ROOT / "data" / "discovery" / "dashboard.json"
    data = src._json(discovery) if discovery.exists() else None
    if data:
        panels.append(
            panel(
                "discovery",
                "Discovery: automation opportunities",
                "text",
                "synthetic",
                note="Opportunity scores use assumptions from config/assumptions.yaml.",
                markdown="```json\n" + json.dumps(data, indent=1)[:4000] + "\n```",
            )
        )
    else:
        panels.append(
            not_run(
                "discovery",
                "Discovery: automation opportunities",
                "Needs generated ticket text and `uv run python -m discovery.run`.",
            )
        )
    return panels


def page_intel(src: Sources) -> list[dict[str, Any]]:
    report = intel_latest(src.engine)
    panels: list[dict[str, Any]] = []
    for source in ("live", "simulated"):
        section = report[source]
        label: DataLabel = "simulated" if source == "simulated" else "measured"
        if not section["clusters"]:
            panels.append(
                not_run(
                    f"intel-{source}",
                    f"Clusters ({source})",
                    "Run `uv run python -m app.intel.run --dry-run`.",
                )
            )
            continue
        panels.append(
            panel(
                f"intel-{source}",
                f"Top clusters ({source}, period {section['period']})",
                "table",
                label,
                note="Score = volume x median handle minutes x tier weight (assumptions). Naming: "
                + str(section["clusters"][0].get("naming")),
                columns=["root cause", "title", "size", "trend", "score", "severity", "Jira issue"],
                rows=[
                    [
                        c["root_cause"],
                        c["title"],
                        c["size"],
                        c["trend"],
                        c["score"],
                        c["severity"],
                        c["jira_issue_key"] or "dry run",
                    ]
                    for c in section["clusters"]
                ],
            )
        )
        by_rc: Counter[str] = Counter()
        for c in section["clusters"]:
            by_rc[c["root_cause"]] += c["size"]
        panels.append(
            panel(
                f"intel-{source}-rc",
                f"Tickets by root cause ({source})",
                "bar",
                label,
                x=list(by_rc),
                series=[{"name": "tickets", "values": list(by_rc.values())}],
            )
        )
    return panels


def page_cost(src: Sources) -> list[dict[str, Any]]:
    panels = [_model_table(src)]
    latency = src.latency()
    if latency["llm_calls"]:
        panels.append(
            panel(
                "llm-latency",
                "LLM call latency by model (all recorded calls)",
                "table",
                "measured",
                note="Includes probe, smoke and eval calls on a shared gateway; indicative only.",
                columns=["model", "calls", "p50 ms", "p95 ms"],
                rows=[
                    [m, v["n"], v["p50_ms"], v["p95_ms"]] for m, v in latency["llm_calls"].items()
                ],
            )
        )
    else:
        panels.append(not_run("llm-latency", "LLM call latency", "No LLM calls recorded yet."))
    if latency["runs"]:
        panels.append(
            panel(
                "run-latency",
                "Agent run latency and tokens by source",
                "table",
                "measured",
                columns=["source", "runs", "p50 ms", "p95 ms", "mean tokens"],
                rows=[
                    [s, v["n"], v["p50_ms"], v["p95_ms"], v["tokens_mean"]]
                    for s, v in latency["runs"].items()
                ],
            )
        )
    with src.engine.connect() as conn:
        cache_rows = conn.execute(
            select(MetricEvent.name, func.sum(MetricEvent.value))
            .where(MetricEvent.name.like("cache%"))
            .group_by(MetricEvent.name)
        ).all()
    if cache_rows:
        panels.append(
            panel(
                "cache",
                "Cache events",
                "table",
                "measured",
                columns=["metric", "total"],
                rows=[[name, float(total)] for name, total in cache_rows],
            )
        )
    cost, note = _cost_per_ticket(src)
    values = src.assumptions()
    hourly = values.get("agent_hourly_usd", 0.0)
    kpis = [
        kpi("Cost per ticket (AI draft + review)", cost, "assumption", unit="USD"),
        kpi(
            "Human-only ticket",
            values.get("human_minutes_per_ticket", 0) / 60 * hourly,
            "assumption",
            unit="USD",
        ),
        kpi(
            "After an auto-reply",
            values.get("human_minutes_after_auto_reply", 0) / 60 * hourly,
            "assumption",
            unit="USD",
        ),
    ]
    panels.append(panel("cost", "Cost per ticket", "kpis", "assumption", note=note, kpis=kpis))
    return panels


METHODOLOGY_MD = """
**Data labels.** *measured*: live CredDesk data; *synthetic*: measured on the synthetic eval and
replay sets; *simulated*: the §7.3 ticket histories and simulated widget sessions; *assumption*:
a configured value (editable below); *not run*: the source doesn't exist yet.

- **Automation rate** = correct auto-replies / tickets (replay on the test split).
- **Wrong-auto-reply rate** = incorrect or policy-violating auto-replies / auto-replies.
- **True deflection** = widget sessions confirmed solved with no escalation or ticket from the same
  user on the same topic (cosine > 0.85) within 7 days. Abandoned sessions are never deflected.
- **Field agreement** = CredDesk's first value of a field vs its final value in the Jira changelog.
- **SLA attainment** follows config/assumptions.yaml `sla`: business-hours calendars, paused in
  "Waiting for customer", the final priority's goal, and the configured reopen policy.
- **Cost per ticket** = LLM GPU share (GPU-hour assumption / measured tickets per hour) + human
  minutes x hourly cost (assumptions).
- Every rate shows its sample size and a Wilson 95% interval.
"""


def page_methodology(src: Sources) -> list[dict[str, Any]]:
    items = current_values(src.engine)
    try:
        pricing = yaml.safe_load(PRICING_PATH.read_text(encoding="utf-8")) or {}
    except OSError:
        pricing = {}
    policy = src.support()["policy"]
    return [
        panel("definitions", "Definitions", "text", "assumption", markdown=METHODOLOGY_MD.strip()),
        panel(
            "assumptions",
            "Editable assumptions",
            "table",
            "assumption",
            note="Edit with PUT /metrics/assumptions/{key}; every value is an assumption.",
            columns=["key", "value", "default", "unit", "description"],
            rows=[[i["key"], i["value"], i["default"], i["unit"], i["description"]] for i in items],
        ),
        panel(
            "pricing",
            "Pricing assumptions (config/pricing.yaml)",
            "text",
            "assumption",
            markdown="```yaml\n" + yaml.safe_dump(pricing, sort_keys=False) + "```",
            note=f"SLA reopen policy: {policy['reopen_policy']}.",
        ),
    ]


BUILDERS: dict[str, Callable[[Sources], list[dict[str, Any]]]] = {
    "overview": page_overview,
    "quality": page_quality,
    "support": page_support,
    "deflection": page_deflection,
    "intel": page_intel,
    "cost": page_cost,
    "methodology": page_methodology,
}

_PAGE_CACHE: dict[tuple[int, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL_S = 30.0


def build_page(
    engine: Engine, page: str, *, sources: Sources | None = None, use_cache: bool = True
) -> dict[str, Any]:
    if page not in BUILDERS:
        raise KeyError(page)
    key = (id(engine), page)
    now = time.monotonic()
    if use_cache and sources is None and key in _PAGE_CACHE:
        at, cached = _PAGE_CACHE[key]
        if now - at < CACHE_TTL_S:
            return cached
    src = sources or Sources(engine)
    result = {
        "page": page,
        "title": TITLES[page],
        "generated_at": datetime.now(UTC).isoformat(),
        "panels": BUILDERS[page](src),
    }
    if sources is None:
        _PAGE_CACHE[key] = (now, result)
    return result


def clear_cache() -> None:
    _PAGE_CACHE.clear()
