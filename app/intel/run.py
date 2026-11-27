"""Product intelligence (SPEC §19): clusters of resolved tickets whose root cause is a product
defect, a process gap or a KB gap, scored and trended, with Jira issue payloads.

Dry run by default: writes data/intel/report-<source>.json|md, the payloads and draft KB article
outlines (never published), and upserts `intel_clusters`. Real Jira writes need `--apply` AND
INTEL_DRY_RUN=false AND configured project keys (ask the owner first, CLAUDE.md rule 14). A rerun
finds the cluster's issue by its label and updates it instead of creating a duplicate.

Sources are reported separately and never mixed:
- `simulated`: the synthetic seed labels + the §7.3 simulated histories (labeled simulated);
- `live`: tickets CredDesk processed, with the root cause from `ticket_fields`.
Cluster naming is deterministic (top terms) unless an LLM namer is injected; the report says which.

CLI: `uv run python -m app.intel.run [--dry-run | --apply] [--source simulated|live|all]`
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.analytics.metrics import canonical_field
from app.db.models import IntelCluster, JiraChangelog, JiraIssueSnapshot, Ticket, TicketField
from app.guardrails.redaction import redact_text
from app.integrations.jira.base import JiraClient, NewIssue
from app.intel.cluster import cluster_key, cluster_texts

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = REPO_ROOT / "config" / "intel.yaml"
SEEDS_PATH = REPO_ROOT / "data" / "tickets" / "seeds.jsonl"
TAXONOMY_PATH = REPO_ROOT / "seeds" / "taxonomy.yaml"
ROOT_CAUSES = ("product_defect", "process_gap", "kb_gap")
Source = Literal["simulated", "live"]


@dataclass
class IntelItem:
    key: str
    root_cause: str
    intent: str | None
    tier: str
    resolved_at: datetime
    text: str
    example: str
    simulated: bool


@dataclass
class ClusterResult:
    cluster_key: str
    root_cause: str
    title: str
    problem_statement: str
    naming: str
    ticket_keys: list[str]
    size: int
    previous_size: int
    handle_minutes: float
    tier_mix: dict[str, int]
    score: float
    trend: str
    severity: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    jira_issue_key: str | None = None


Namer = Callable[[str, list[str], list[str]], tuple[str, str]]


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


# ----------------------------------------------------------------------------- data sources


def _situations(path: Path = TAXONOMY_PATH) -> dict[str, str]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {
        str(s["id"]): str(s.get("situation", ""))
        for spec in (data.get("intents") or {}).values()
        for s in spec.get("scenarios", [])
    }


def load_simulated(engine: Engine, seeds_path: Path = SEEDS_PATH) -> list[IntelItem]:
    """Synthetic seeds + SIMULATED histories (final root cause from the simulated changelog)."""
    if not seeds_path.exists():
        return []
    situations = _situations()
    with engine.connect() as conn:
        resolved = dict(
            conn.execute(
                select(JiraIssueSnapshot.ticket_key, JiraIssueSnapshot.resolved_at).where(
                    JiraIssueSnapshot.simulated.is_(True),
                    JiraIssueSnapshot.resolved_at.is_not(None),
                )
            ).all()
        )
        final_rc: dict[str, str] = {}
        for key, fld, value, _at in conn.execute(
            select(
                JiraChangelog.ticket_key,
                JiraChangelog.field,
                JiraChangelog.to_value,
                JiraChangelog.at,
            )
            .where(JiraChangelog.simulated.is_(True))
            .order_by(JiraChangelog.at)
        ).all():
            if canonical_field(fld) == "root_cause" and value:
                final_rc[key] = value
    items: list[IntelItem] = []
    with seeds_path.open(encoding="utf-8") as fh:
        for line in fh:
            seed = json.loads(line)
            key = seed["key"]
            labels = seed["labels"]
            rc = final_rc.get(key, labels.get("root_cause"))
            when = resolved.get(key)
            if rc not in ROOT_CAUSES or when is None:
                continue
            situation = situations.get(seed.get("scenario_id", ""), "")
            component = str(labels.get("component", "")).replace("_", " ")
            area = str(labels.get("product_area", "")).replace("_", " ")
            items.append(
                IntelItem(
                    key=key,
                    root_cause=rc,
                    intent=labels.get("intent"),
                    tier=labels.get("customer_tier") or "provider_self_serve",
                    resolved_at=when,
                    text=f"{situation} {component} {area}",
                    example=redact_text(situation)[:300],
                    simulated=True,
                )
            )
    return items


def load_live(engine: Engine) -> list[IntelItem]:
    """Resolved tickets CredDesk processed; root cause = final value, else the AI suggestion."""
    with engine.connect() as conn:
        rc_rows = conn.execute(
            select(
                TicketField.ticket_key,
                func.coalesce(TicketField.final_value, TicketField.ai_value),
            ).where(TicketField.field == "root_cause")
        ).all()
        root_causes = {k: v for k, v in rc_rows if v in ROOT_CAUSES}
        if not root_causes:
            return []
        tickets = conn.execute(
            select(
                Ticket.key,
                Ticket.subject_redacted,
                Ticket.body_redacted,
                Ticket.triage,
                JiraIssueSnapshot.resolved_at,
            )
            .join(JiraIssueSnapshot, JiraIssueSnapshot.ticket_key == Ticket.key)
            .where(Ticket.key.in_(list(root_causes)), JiraIssueSnapshot.resolved_at.is_not(None))
        ).all()
    items = []
    for key, subject, body, triage, resolved_at in tickets:
        triage = triage or {}
        items.append(
            IntelItem(
                key=key,
                root_cause=root_causes[key],
                intent=triage.get("intent"),
                tier=triage.get("customer_tier") or "provider_self_serve",
                resolved_at=resolved_at,
                text=f"{subject} {body}",
                example=redact_text(subject or body or "")[:300],
                simulated=False,
            )
        )
    return items


# ------------------------------------------------------------------------------ analysis


def deterministic_namer(root_cause: str, terms: list[str], examples: list[str]) -> tuple[str, str]:
    lead = ", ".join(terms[:3]) or "unlabeled tickets"
    names = {"product_defect": "Product defect", "process_gap": "Process gap", "kb_gap": "KB gap"}
    title = f"{names.get(root_cause, root_cause)}: {lead}"[:80]
    statement = (
        f"Resolved tickets attributed to a {root_cause.replace('_', ' ')} about {lead}. "
        "Named from top terms (no LLM); review before acting."
    )
    return title, statement


def _trend(current: int, previous: int, threshold: float) -> str:
    if previous == 0:
        return "new" if current else "flat"
    change = (current - previous) / previous
    if change > threshold:
        return "rising"
    if change < -threshold:
        return "falling"
    return "flat"


def analyze(
    items: Sequence[IntelItem],
    config: dict[str, Any],
    *,
    as_of: datetime | None = None,
    namer: Namer = deterministic_namer,
    naming_label: str = "deterministic_top_terms",
) -> tuple[list[ClusterResult], dict[str, Any]]:
    period = timedelta(days=int(config["period_days"]))
    as_of = as_of or max((i.resolved_at for i in items), default=datetime.now(UTC))
    start, prev_start = as_of - period, as_of - 2 * period
    window = [i for i in items if prev_start < i.resolved_at <= as_of]
    ccfg, scfg = config["clustering"], config["score"]
    weights: dict[str, float] = scfg["tier_weights"]
    minutes: dict[str, float] = scfg["handle_minutes_by_intent"]
    results: list[ClusterResult] = []
    noise_total = 0
    for rc in config["root_causes"]:
        pool = [i for i in window if i.root_cause == rc]
        groups, noise = cluster_texts(
            [i.text for i in pool],
            min_cluster_size=int(ccfg["min_cluster_size"]),
            min_samples=int(ccfg["min_samples"]),
            max_features=int(ccfg["max_features"]),
            min_tickets_to_cluster=int(ccfg["min_tickets_to_cluster"]),
        )
        noise_total += noise
        for g in groups:
            members = [pool[m] for m in g.members]
            current = [m for m in members if m.resolved_at > start]
            previous = [m for m in members if m.resolved_at <= start]
            if not current:
                continue
            handle = statistics.median(
                [
                    float(minutes.get(m.intent or "", scfg["default_handle_minutes"]))
                    for m in current
                ]
            )
            tier_weight = statistics.fmean([float(weights.get(m.tier, 1.0)) for m in current])
            title, statement = namer(rc, g.top_terms, [m.example for m in current[:3]])
            results.append(
                ClusterResult(
                    cluster_key=cluster_key(rc, g.top_terms),
                    root_cause=rc,
                    title=title,
                    problem_statement=statement,
                    naming=naming_label,
                    ticket_keys=sorted(m.key for m in current),
                    size=len(current),
                    previous_size=len(previous),
                    handle_minutes=handle,
                    tier_mix=dict(Counter(m.tier for m in current)),
                    score=round(len(current) * handle * tier_weight, 2),
                    trend=_trend(len(current), len(previous), float(scfg["trend_threshold"])),
                )
            )
    results.sort(key=lambda r: (-r.score, r.cluster_key))
    _severity(results, config)
    meta = {
        "as_of": as_of.isoformat(),
        "period": f"{start.date().isoformat()}..{as_of.date().isoformat()}",
        "tickets_in_window": len(window),
        "noise_tickets": noise_total,
        "naming": naming_label,
    }
    return results, meta


def _severity(results: list[ClusterResult], config: dict[str, Any]) -> None:
    defects = sorted(
        (r for r in results if r.root_cause == "product_defect"), key=lambda r: r.score
    )
    if not defects:
        return
    hi, mid = (
        float(config["severity"]["high_percentile"]),
        float(config["severity"]["medium_percentile"]),
    )
    for rank, r in enumerate(defects):
        pct = (rank + 1) / len(defects)
        r.severity = "high" if pct > hi else "medium" if pct > mid else "low"


# ------------------------------------------------------------------------------- payloads


def build_payloads(
    results: Sequence[ClusterResult],
    items: Sequence[IntelItem],
    config: dict[str, Any],
    *,
    eng_project: str,
    ops_project: str,
    simulated: bool,
) -> None:
    by_key = {i.key: i for i in items}
    jcfg = config["jira"]
    tag = "SIMULATED data. " if simulated else ""
    for r in results:
        label = f"{jcfg['label_prefix']}-{r.cluster_key}"
        examples = [by_key[k].example for k in r.ticket_keys[: int(jcfg["examples_per_issue"])]]
        lines = [
            f"{tag}Generated by CredDesk product intelligence ({r.naming}).",
            r.problem_statement,
            f"Volume this period: {r.size} tickets (previous period: {r.previous_size}; trend "
            f"{r.trend}).",
            f"Median handle minutes (assumption): {r.handle_minutes}. Score: {r.score}.",
            "Tier mix: " + ", ".join(f"{t}={n}" for t, n in sorted(r.tier_mix.items())),
            "Linked tickets: " + ", ".join(r.ticket_keys[:25]),
            *[f"Example (redacted): {e}" for e in examples],
        ]
        if r.root_cause == "product_defect":
            lines.append(f"Suggested severity: {r.severity}")
            issue = NewIssue(
                project_key=eng_project or "<JIRA_ENG_PROJECT_KEY>",
                summary=r.title,
                description="\n".join(lines),
                issue_type=str(jcfg["eng_issue_type"]),
                labels=[label, "creddesk-intel"],
            )
            r.payload = {"kind": "jira_issue", "label": label, "issue": issue.model_dump()}
        elif r.root_cause == "process_gap":
            issue = NewIssue(
                project_key=ops_project or "<JIRA_OPS_PROJECT_KEY>",
                summary=f"Ops improvement: {r.title}"[:250],
                description="\n".join(lines),
                issue_type=str(jcfg["ops_issue_type"]),
                labels=[label, "creddesk-intel"],
            )
            r.payload = {"kind": "jira_issue", "label": label, "issue": issue.model_dump()}
        else:
            outline = "\n".join(
                [
                    f"# Draft KB article outline: {r.title}",
                    "",
                    f"_{tag}Draft for review, never published automatically._",
                    "",
                    "## Who this is for",
                    "## The question customers ask",
                    *[f"- {e}" for e in examples],
                    "## Answer (to be written by the KB owner)",
                    "## Related articles",
                    "",
                    f"Evidence: {r.size} tickets this period; top terms from the cluster title.",
                ]
            )
            r.payload = {"kind": "kb_outline", "label": label, "outline_md": outline}


def upsert_jira(results: Sequence[ClusterResult], client: JiraClient) -> list[dict[str, str]]:
    """Find each cluster's issue by its label; update it, or create it once."""
    done: list[dict[str, str]] = []
    for r in results:
        if r.payload.get("kind") != "jira_issue":
            continue
        issue = NewIssue.model_validate(r.payload["issue"])
        if issue.project_key.startswith("<"):
            raise RuntimeError("Jira project keys are not configured")
        existing = client.find_by_label(issue.project_key, r.payload["label"])
        if existing:
            ref = client.update_issue(existing[0].key, issue)
            action = "updated"
        else:
            ref = client.create_issue(issue)
            action = "created"
        r.jira_issue_key = ref.key
        done.append({"cluster_key": r.cluster_key, "issue": ref.key, "action": action})
    return done


# ------------------------------------------------------------------------------ persistence


def store(
    engine: Engine, results: Sequence[ClusterResult], period: str, *, simulated: bool
) -> None:
    for r in results:
        values = {
            "cluster_key": r.cluster_key,
            "period": period,
            "root_cause": r.root_cause,
            "title": r.title,
            "problem_statement": r.problem_statement,
            "size": r.size,
            "ticket_keys": r.ticket_keys,
            "handle_minutes": r.handle_minutes,
            "tier_mix": r.tier_mix,
            "score": r.score,
            "trend": r.trend,
            "jira_issue_key": r.jira_issue_key,
            "payload": {
                **r.payload,
                "naming": r.naming,
                "severity": r.severity,
                "previous_size": r.previous_size,
            },
            "simulated": simulated,
        }
        stmt = pg_insert(IntelCluster).values(values)
        update = {
            k: getattr(stmt.excluded, k) for k in values if k not in ("cluster_key", "period")
        }
        update["jira_issue_key"] = func.coalesce(
            stmt.excluded.jira_issue_key, IntelCluster.jira_issue_key
        )
        update["updated_at"] = func.now()
        with engine.begin() as conn:
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=[IntelCluster.cluster_key, IntelCluster.period], set_=update
                )
            )


def write_report(
    out_dir: Path, source: str, results: Sequence[ClusterResult], meta: dict[str, Any]
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "source": source,
        "data_label": "simulated" if source == "simulated" else "measured",
        "dry_run": meta.get("dry_run", True),
        **meta,
        "clusters": [{k: v for k, v in r.__dict__.items()} for r in results],
    }
    path = out_dir / f"report-{source}.json"
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    md = [
        f"# Product intelligence ({source.upper()})",
        "",
        f"Period {meta['period']}; {meta['tickets_in_window']} tickets in the two-period window; "
        f"naming: {meta['naming']}. Scores use assumed handle minutes and tier weights.",
        "",
        "| # | root cause | title | size | prev | trend | score | severity |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for n, r in enumerate(results, 1):
        md.append(
            f"| {n} | {r.root_cause} | {r.title} | {r.size} | {r.previous_size} | {r.trend} | "
            f"{r.score} | {r.severity or ''} |"
        )
    (out_dir / f"report-{source}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    for r in results:
        if r.payload.get("kind") == "kb_outline":
            (out_dir / f"kb-outline-{r.cluster_key}.md").write_text(
                str(r.payload["outline_md"]), encoding="utf-8"
            )
    return path


def run(
    engine: Engine,
    source: Source,
    *,
    config: dict[str, Any] | None = None,
    eng_project: str = "",
    ops_project: str = "",
    jira: JiraClient | None = None,
    out_dir: Path | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    config = config or load_config()
    items = load_simulated(engine) if source == "simulated" else load_live(engine)
    results, meta = analyze(items, config, as_of=as_of)
    simulated = source == "simulated"
    build_payloads(results, items, config, eng_project=eng_project, ops_project=ops_project,
                   simulated=simulated)  # fmt: skip
    meta["dry_run"] = jira is None
    actions = upsert_jira(results, jira) if jira is not None else []
    store(engine, results, meta["period"], simulated=simulated)
    path = write_report(out_dir or REPO_ROOT / str(config["output_dir"]), source, results, meta)
    return {
        "source": source,
        "clusters": len(results),
        "jira": actions,
        "report": str(path),
        **meta,
    }


def latest_report(engine: Engine, limit: int = 20) -> dict[str, Any]:
    """The newest period's clusters per source (for /reports/product-intel and the dashboard)."""
    out: dict[str, Any] = {}
    with engine.connect() as conn:
        for label, flag in (("live", False), ("simulated", True)):
            period = conn.execute(
                select(IntelCluster.period)
                .where(IntelCluster.simulated.is_(flag))
                .order_by(IntelCluster.updated_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            rows: Sequence[Any] = []
            if period is not None:
                rows = conn.execute(
                    select(
                        IntelCluster.cluster_key,
                        IntelCluster.root_cause,
                        IntelCluster.title,
                        IntelCluster.problem_statement,
                        IntelCluster.size,
                        IntelCluster.score,
                        IntelCluster.trend,
                        IntelCluster.jira_issue_key,
                        IntelCluster.tier_mix,
                        IntelCluster.handle_minutes,
                        IntelCluster.payload,
                    )
                    .where(IntelCluster.simulated.is_(flag), IntelCluster.period == period)
                    .order_by(IntelCluster.score.desc())
                    .limit(limit)
                ).all()
            out[label] = {
                "data_label": "simulated" if flag else "measured",
                "period": period,
                "clusters": [
                    {
                        "cluster_key": r[0],
                        "root_cause": r[1],
                        "title": r[2],
                        "problem_statement": r[3],
                        "size": r[4],
                        "score": r[5],
                        "trend": r[6],
                        "jira_issue_key": r[7],
                        "tier_mix": r[8],
                        "handle_minutes": r[9],
                        "severity": (r[10] or {}).get("severity"),
                        "naming": (r[10] or {}).get("naming"),
                        "payload_kind": (r[10] or {}).get("kind"),
                    }
                    for r in rows
                ],
            }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Product intelligence (SPEC §19)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="the default: no Jira writes")
    mode.add_argument("--apply", action="store_true", help="write Jira issues (needs approval)")
    parser.add_argument("--source", choices=["simulated", "live", "all"], default="all")
    args = parser.parse_args(argv)

    from app.core.logging import configure_logging
    from app.core.settings import get_settings
    from app.db.session import get_engine

    configure_logging()
    settings = get_settings()
    engine = get_engine(settings.database_url)
    jira: JiraClient | None = None
    client_to_close: Any = None
    if args.apply:
        if settings.intel_dry_run:
            print("refused: INTEL_DRY_RUN=true (set it to false after the owner's approval)")
            return 2
        if not (settings.jira_eng_project_key and settings.jira_ops_project_key):
            print("refused: JIRA_ENG_PROJECT_KEY and JIRA_OPS_PROJECT_KEY must be set")
            return 2
        from app.integrations.jira.client import HttpJiraClient

        client_to_close = HttpJiraClient(
            settings.jsm_base_url,
            settings.jsm_email,
            settings.jsm_api_token.get_secret_value(),
            allowed_projects=frozenset(
                {settings.jira_eng_project_key, settings.jira_ops_project_key}
            ),
            bot_account_id=settings.jsm_bot_account_id,
        )
        jira = client_to_close
    sources: list[Source] = ["simulated", "live"] if args.source == "all" else [args.source]
    try:
        for source in sources:
            # Simulated clusters never go to Jira, even with --apply.
            summary = run(
                engine,
                source,
                eng_project=settings.jira_eng_project_key,
                ops_project=settings.jira_ops_project_key,
                jira=jira if source == "live" else None,
            )
            print(json.dumps({k: v for k, v in summary.items() if k != "jira"} |
                             {"jira_actions": len(summary["jira"])}))  # fmt: skip
    finally:
        if client_to_close is not None:
            client_to_close.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
