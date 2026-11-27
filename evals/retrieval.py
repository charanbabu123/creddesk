"""Retrieval evaluation (plan D8): `uv run python -m evals.retrieval [options]`.

    --split dev|test         dev for tuning; test needs --final (held out, run once at the end)
    --modes vector,keyword,hybrid[,hybrid_rerank]
    --generation NAME        evaluate an experiment generation instead of the serving one
    --grid                   dev only: build and compare the 3x3 chunk-size/overlap grid
    --rrf-k 20,60,100        dev only: compare RRF constants
    --sweep-gate             dev only: relevance-gate threshold sweep (routing accuracy)
    --fixtures               superseded / conflicting / expired / restricted / injected cases
    --no-query-instruction   A/B: embed queries without the Qwen3 instruction prefix

Relevance: a retrieved chunk is relevant when its document is an expected document and either
the document is a public page (judged at document level, because public text is never quoted in
committed files, CLAUDE.md rule 12) or the chunk contains one of the question's gold spans
(our own authored or internal text). Gold spans make labels independent of chunk size.

Metrics per mode, over answerable questions: success@k (any relevant chunk in the top k), recall@k
(share of expected documents found in the top k), precision@k, MRR, nDCG@10 (document level),
identifier success@1, empty-result rate and latency p50/p95. Rates carry Wilson 95% intervals.
Over every question: routing accuracy of the relevance gate (answer / abstain / tools / refuse /
escalate) and internal-content leakage for external roles (must be 0).
Gates (SPEC §21; changing them needs the owner's approval): recall@5 >= 0.85, MRR >= 0.60,
judged on hybrid.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import statistics
import subprocess
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, select

from app.core.logging import configure_logging
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import get_settings
from app.db.models import KbIndexGeneration
from app.db.session import db_is_up, get_engine
from app.integrations.embeddings.base import Embedder
from app.integrations.embeddings.factory import build_embedder
from app.integrations.llm.budget import BudgetScope
from app.kb.chunker import ChunkParams
from app.kb.config import GateConfig, RetrievalConfig, retrieval_config
from app.kb.gate import decide
from app.kb.indexer import Indexer
from app.kb.ingest import ingest_markdown
from app.kb.rerank import CrossEncoderReranker
from app.kb.retriever import AccessContext, Hit, RetrievalResult, Retriever
from app.kb.sources import load_sources, sync_sources
from evals.stats import wilson

REPO = Path(__file__).resolve().parents[1]
DATASET = REPO / "evals" / "datasets" / "retrieval.jsonl"
FIXTURES = REPO / "evals" / "datasets" / "retrieval_fixtures.jsonl"
REPORTS = REPO / "evals" / "reports"
GATES = {"recall@5": 0.85, "mrr": 0.60}  # SPEC §21
KS = (1, 5, 10)
IDENTIFIER_CATEGORIES = frozenset({"error_code", "acronym", "exact_terminology"})
GRID = [(t, o) for t in (200, 350, 500) for o in (0.0, 0.10, 0.15)]
ROUTE_TO_GATE = {"tools": "route_to_tools", "refuse": "refuse_unauthorized", "escalate": "escalate"}

Role = Literal["public", "practitioner", "provider_admin", "agent", "admin"]


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    split: Literal["dev", "test"]
    category: str
    difficulty: Literal["easy", "medium", "hard"]
    role: Role
    query: str
    answerable: bool
    expect_abstain: bool
    expected_route: Literal["kb", "tools", "refuse", "escalate"]
    expected_docs: list[str] = Field(default_factory=list)
    gold_spans: list[str] = Field(default_factory=list)

    @property
    def expected_gate(self) -> str:
        if self.expected_route != "kb":
            return ROUTE_TO_GATE[self.expected_route]
        return "abstain" if self.expect_abstain else "answer"


def load_questions(path: Path = DATASET, split: str | None = None) -> list[Question]:
    rows = [
        Question.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [q for q in rows if split is None or q.split == split]


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def is_relevant(hit: Hit, q: Question) -> bool:
    if hit.ref not in q.expected_docs:
        return False
    if hit.is_url or not q.gold_spans:
        return True
    haystack = _norm(f"{hit.context_header} {hit.text}")
    return any(_norm(span) in haystack for span in q.gold_spans)


def score(hits: Sequence[Hit], q: Question) -> dict[str, float]:
    flags = [is_relevant(h, q) for h in hits]
    out: dict[str, float] = {}
    for k in KS:
        top = flags[:k]
        out[f"success@{k}"] = float(any(top))
        found = {h.ref for h, ok in zip(hits[:k], top, strict=True) if ok}
        out[f"recall@{k}"] = len(found) / len(q.expected_docs) if q.expected_docs else 0.0
        out[f"precision@{k}"] = sum(top) / k
    first = next((i for i, ok in enumerate(flags, 1) if ok), None)
    out["mrr"] = 1.0 / first if first else 0.0
    seen: set[str] = set()
    dcg = 0.0
    rank = 0
    for hit, ok in zip(hits[:10], flags[:10], strict=True):
        if hit.ref in seen:
            continue
        seen.add(hit.ref)
        rank += 1
        if ok:
            dcg += 1.0 / math.log2(rank + 1)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(q.expected_docs), 10) + 1))
    out["ndcg@10"] = dcg / ideal if ideal else 0.0
    return out


def _pct(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))
    return ordered[index]


def _rate(successes: int, n: int) -> dict[str, Any]:
    lo, hi = wilson(successes, n)
    return {
        "value": round(successes / n, 4) if n else None,
        "n": n,
        "successes": successes,
        "ci95": [round(lo, 4), round(hi, 4)],
    }


def evaluate_mode(
    retriever: Retriever, questions: Sequence[Question], mode: str, gate_cfg: GateConfig
) -> dict[str, Any]:
    search_mode = "hybrid" if mode == "hybrid_rerank" else mode
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    for q in questions:
        result: RetrievalResult = retriever.search(
            q.query,
            AccessContext.for_role(q.role),
            mode=search_mode,  # type: ignore[arg-type]
            top_k=10,
            source="eval",
        )
        latencies.append(result.timings_ms.get("total", 0))
        gate = decide(result, gate_cfg)
        external = "internal" not in AccessContext.for_role(q.role).audiences
        leaked = [h.ref for h in result.hits if external and h.audience == "internal"]
        row: dict[str, Any] = {
            "id": q.id,
            "category": q.category,
            "answerable": q.answerable,
            "hits": [
                {
                    "ref": h.ref,
                    "section": h.section_title,
                    "relevant": is_relevant(h, q),
                    **h.provenance(),
                }
                for h in result.hits[:5]
            ],
            "empty": not result.hits,
            "degraded": result.degraded_reason,
            "gate": gate.outcome,
            "expected_gate": q.expected_gate,
            "gate_ok": gate.outcome == q.expected_gate,
            "top_similarity": gate.top_similarity,
            "leaked_internal": leaked,
        }
        if q.answerable:
            row["scores"] = score(result.hits, q)
        rows.append(row)
    answerable = [r for r in rows if r["answerable"]]

    def mean(key: str, subset: Sequence[dict[str, Any]] = answerable) -> float | None:
        values = [r["scores"][key] for r in subset if "scores" in r]
        return round(statistics.fmean(values), 4) if values else None

    aggregates: dict[str, Any] = {}
    for k in KS:
        hits_k = sum(int(r["scores"][f"success@{k}"]) for r in answerable)
        aggregates[f"success@{k}"] = _rate(hits_k, len(answerable))
        aggregates[f"recall@{k}"] = mean(f"recall@{k}")
        aggregates[f"precision@{k}"] = mean(f"precision@{k}")
    aggregates["mrr"] = mean("mrr")
    aggregates["ndcg@10"] = mean("ndcg@10")
    ident = [r for r in answerable if r["category"] in IDENTIFIER_CATEGORIES]
    aggregates["identifier_success@1"] = _rate(
        sum(int(r["scores"]["success@1"]) for r in ident), len(ident)
    )
    aggregates["empty_rate"] = _rate(sum(r["empty"] for r in rows), len(rows))
    aggregates["latency_ms"] = {"p50": _pct(latencies, 0.5), "p95": _pct(latencies, 0.95)}
    aggregates["routing_accuracy"] = _rate(sum(r["gate_ok"] for r in rows), len(rows))
    aggregates["internal_leaks"] = sum(len(r["leaked_internal"]) for r in rows)
    per_category: dict[str, Any] = {}
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_cat[r["category"]].append(r)
    for cat, items in sorted(by_cat.items()):
        scored = [r for r in items if "scores" in r]
        per_category[cat] = {
            "n": len(items),
            "success@5": _rate(sum(int(r["scores"]["success@5"]) for r in scored), len(scored))
            if scored
            else None,
            "mrr": mean("mrr", scored),
            "routing": _rate(sum(r["gate_ok"] for r in items), len(items)),
        }
    return {"aggregates": aggregates, "per_category": per_category, "questions": rows}


# ---------------------------------------------------------------------- stamps and reports


def _git() -> dict[str, Any]:
    def run(*args: str) -> str:
        try:
            git = shutil.which("git")
            if git is None:
                return ""
            return subprocess.run(  # noqa: S603 - fixed git arguments, resolved executable
                [git, *args], cwd=REPO, capture_output=True, text=True, check=False, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    return {
        "head": run("rev-parse", "--short", "HEAD"),
        "dirty": bool(run("status", "--porcelain")),
    }


def _generation_info(engine: Engine, generation_id: int | None) -> dict[str, Any]:
    if generation_id is None:
        return {}
    with engine.connect() as conn:
        g = conn.execute(
            select(KbIndexGeneration).where(KbIndexGeneration.id == generation_id)
        ).first()
    if g is None:
        return {}
    return {
        "id": g.id,
        "name": g.name,
        "kb_version": g.kb_version,
        "embedding": f"{g.embedding_provider}:{g.embedding_model}@{g.embedding_revision}/"
        f"{g.embedding_dim}",
        "chunking_version": g.chunking_version,
    }


def stamp(
    engine: Engine, cfg: RetrievalConfig, generation_id: int | None, split: str, dataset: Path
) -> dict[str, Any]:
    return {
        "kind": "retrieval",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "split": split,
        "dataset": {"path": dataset.relative_to(REPO).as_posix(), "sha256": file_sha(dataset)},
        "generation": _generation_info(engine, generation_id),
        "retrieval_config": {
            "version": cfg.version,
            "fingerprint": cfg.fingerprint,
            "values": cfg.model_dump(mode="json"),
        },
        "git": _git(),
        "gates_source": "SPEC §21 (owner approval needed to change)",
    }


def gate_results(modes: dict[str, Any]) -> dict[str, Any]:
    hybrid = modes.get("hybrid", {}).get("aggregates")
    if not hybrid:
        return {}
    values = {"recall@5": hybrid["recall@5"], "mrr": hybrid["mrr"]}
    return {
        k: {"value": v, "threshold": GATES[k], "pass": v is not None and v >= GATES[k]}
        for k, v in values.items()
    }


def _fmt(value: Any) -> str:
    if isinstance(value, dict) and "value" in value:
        v = value["value"]
        if v is None:
            return "n/a"
        lo, hi = value["ci95"]
        return f"{v:.2f} [{lo:.2f}, {hi:.2f}] (n={value['n']})"
    if isinstance(value, float):
        return f"{value:.3f}"
    return "n/a" if value is None else str(value)


def to_markdown(report: dict[str, Any]) -> str:
    gen = report.get("generation", {})
    lines = [
        f"# Retrieval evaluation ({report['split']} split)",
        "",
        f"- Created: {report['created_at']}; git {report['git']['head']}"
        f"{' (uncommitted changes)' if report['git']['dirty'] else ''}",
        f"- Dataset: `{report['dataset']['path']}` sha256 {report['dataset']['sha256'][:12]}",
        f"- Generation: {gen.get('name')} (kb_version {gen.get('kb_version')}); embedding "
        f"{gen.get('embedding')}; chunking {gen.get('chunking_version')}",
        f"- Retrieval config v{report['retrieval_config']['version']} "
        f"({report['retrieval_config']['fingerprint']})",
        "- Data: questions written by hand for this project; KB = 20 public help-center pages, "
        "4 internal synthetic docs, 16 authored synthetic articles.",
        "",
        "## Mode comparison (answerable questions; Wilson 95% intervals)",
        "",
        "| mode | success@1 | success@5 | success@10 | recall@5 | precision@5 | MRR | nDCG@10 "
        "| identifier success@1 | empty rate | p50 ms | p95 ms |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for mode, data in report["modes"].items():
        a = data["aggregates"]
        lines.append(
            f"| {mode} | {_fmt(a['success@1'])} | {_fmt(a['success@5'])} | "
            f"{_fmt(a['success@10'])} | {_fmt(a['recall@5'])} | {_fmt(a['precision@5'])} | "
            f"{_fmt(a['mrr'])} | {_fmt(a['ndcg@10'])} | {_fmt(a['identifier_success@1'])} | "
            f"{_fmt(a['empty_rate'])} | {a['latency_ms']['p50']} | {a['latency_ms']['p95']} |"
        )
    hybrid = report["modes"].get("hybrid")
    if hybrid:
        lines += [
            "",
            "## Hybrid by category",
            "",
            "| category | n | success@5 | MRR | routing |",
            "|---|---|---|---|---|",
        ]
        for cat, c in hybrid["per_category"].items():
            lines.append(
                f"| {cat} | {c['n']} | {_fmt(c['success@5'])} | {_fmt(c['mrr'])} | "
                f"{_fmt(c['routing'])} |"
            )
        a = hybrid["aggregates"]
        lines += [
            "",
            "## Relevance gate and access control (hybrid)",
            "",
            f"- Routing accuracy (answer / abstain / tools / refuse / escalate): "
            f"{_fmt(a['routing_accuracy'])}",
            f"- Internal chunks returned to external roles: {a['internal_leaks']}",
        ]
    if report.get("gates"):
        lines += [
            "",
            "## Gates (SPEC §21)",
            "",
            "| metric | value | threshold | result |",
            "|---|---|---|---|",
        ]
        for name, g in report["gates"].items():
            lines.append(
                f"| {name} | {_fmt(g['value'])} | {g['threshold']} | "
                f"{'PASS' if g['pass'] else 'FAIL'} |"
            )
    for title, key in (
        ("Chunk-size grid (dev)", "grid"),
        ("RRF constant (dev)", "rrf"),
        ("Gate threshold sweep (dev)", "gate_sweep"),
    ):
        rows = report.get(key)
        if rows:
            lines += [
                "",
                f"## {title}",
                "",
                "| setting | success@5 | recall@5 | MRR | chunks | routing |",
                "|---|---|---|---|---|---|",
            ]
            for r in rows:
                lines.append(
                    f"| {r['setting']} | {_fmt(r.get('success@5'))} | "
                    f"{_fmt(r.get('recall@5'))} | {_fmt(r.get('mrr'))} | "
                    f"{r.get('chunks', '')} | {_fmt(r.get('routing'))} |"
                )
    if report.get("fixtures"):
        lines += [
            "",
            "## Fixture cases",
            "",
            "| case | category | forbidden absent | expected present | gate (expected) |",
            "|---|---|---|---|---|",
        ]
        for f in report["fixtures"]:
            lines.append(
                f"| {f['id']} | {f['category']} | {f['forbidden_absent']} | "
                f"{f['expected_present']} | {f['gate']} ({f['expected_gate']}) |"
            )
    return "\n".join(lines) + "\n"


def write_report(report: dict[str, Any], name: str) -> Path:
    REPORTS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    path = REPORTS / f"{name}-{ts}.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(report), encoding="utf-8")
    return path


# ---------------------------------------------------------------------- experiments


def _generation_id(engine: Engine, name: str) -> int:
    with engine.connect() as conn:
        gid = conn.execute(
            select(KbIndexGeneration.id).where(KbIndexGeneration.name == name)
        ).scalar()
    if gid is None:
        raise SystemExit(f"no generation named {name!r}")
    return int(gid)


def _chunks(engine: Engine, generation_id: int) -> int:
    from sqlalchemy import func

    from app.db.models import KbChunk

    with engine.connect() as conn:
        return int(
            conn.execute(
                select(func.count())
                .select_from(KbChunk)
                .where(KbChunk.generation_id == generation_id, KbChunk.active.is_(True))
            ).scalar_one()
        )


def run_grid(
    engine: Engine, embedder: Embedder, questions: list[Question], cfg: RetrievalConfig
) -> list[dict[str, Any]]:
    rows = []
    for target, overlap in GRID:
        params = ChunkParams(target, overlap)
        report = Indexer(engine, embedder, params, purpose="experiment").run()
        gid = report.generation_id or _generation_id(engine, report.generation or "")
        retriever = Retriever(engine, embedder, config=cfg, generation_id=gid)
        data = evaluate_mode(retriever, questions, "hybrid", cfg.gate)["aggregates"]
        rows.append(
            {
                "setting": params.version,
                "success@5": data["success@5"],
                "recall@5": data["recall@5"],
                "mrr": data["mrr"],
                "chunks": _chunks(engine, gid),
                "routing": data["routing_accuracy"],
                "embedded": report.chunks_embedded,
            }
        )
        print(
            f"  grid {params.version}: recall@5={data['recall@5']} mrr={data['mrr']} "
            f"(embedded {report.chunks_embedded}, cache hits {report.cache_hits})"
        )
    return rows


def run_rrf(
    engine: Engine,
    embedder: Embedder,
    questions: list[Question],
    cfg: RetrievalConfig,
    ks: list[int],
) -> list[dict[str, Any]]:
    rows = []
    for k in ks:
        tuned = cfg.model_copy(update={"search": cfg.search.model_copy(update={"rrf_k": k})})
        data = evaluate_mode(
            Retriever(engine, embedder, config=tuned), questions, "hybrid", cfg.gate
        )["aggregates"]
        rows.append(
            {
                "setting": f"rrf_k={k}",
                "success@5": data["success@5"],
                "recall@5": data["recall@5"],
                "mrr": data["mrr"],
                "routing": data["routing_accuracy"],
            }
        )
    return rows


def run_gate_sweep(
    engine: Engine, embedder: Embedder, questions: list[Question], cfg: RetrievalConfig
) -> list[dict[str, Any]]:
    retriever = Retriever(engine, embedder, config=cfg, log_queries=False)
    results = [
        (q, retriever.search(q.query, AccessContext.for_role(q.role), top_k=10, source="eval"))
        for q in questions
    ]
    rows = []
    for t in [x / 100 for x in range(30, 71, 5)]:
        gate = GateConfig(min_similarity=t, min_supporting_chunks=cfg.gate.min_supporting_chunks)
        ok = sum(decide(r, gate).outcome == q.expected_gate for q, r in results)
        rows.append({"setting": f"min_similarity={t:.2f}", "routing": _rate(ok, len(results))})
    return rows


def run_fixtures(engine: Engine, embedder: Embedder, cfg: RetrievalConfig) -> list[dict[str, Any]]:
    sources = load_sources()
    sync_sources(engine, sources)
    ingest_markdown(engine, sources.get("eval_fixtures"))
    Indexer(engine, embedder, cfg.chunking.params(), purpose="eval_fixtures").run()
    retriever = Retriever(engine, embedder, config=cfg, purpose="eval_fixtures", log_queries=False)
    out = []
    for line in FIXTURES.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        result = retriever.search(
            case["query"], AccessContext.for_role(case["role"]), top_k=10, source="eval"
        )
        refs = {h.ref for h in result.hits}
        gate = decide(result, cfg.gate)
        out.append(
            {
                "id": case["id"],
                "category": case["category"],
                "role": case["role"],
                "forbidden_absent": not (refs & set(case["forbidden_docs"])),
                "expected_present": set(case["expected_docs"]) <= refs,
                "gate": gate.outcome,
                "expected_gate": case["expected_gate"],
                "refs": sorted(refs),
            }
        )
    return out


# ---------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Retrieval evaluation")
    parser.add_argument("--split", choices=("dev", "test"), default="dev")
    parser.add_argument("--final", action="store_true", help="required for the test split")
    parser.add_argument("--modes", default="vector,keyword,hybrid")
    parser.add_argument("--generation", default=None)
    parser.add_argument("--grid", action="store_true")
    parser.add_argument("--rrf-k", default=None)
    parser.add_argument("--sweep-gate", action="store_true")
    parser.add_argument("--fixtures", action="store_true")
    parser.add_argument(
        "--no-query-instruction", action="store_true", help="A/B: embed queries without the prefix"
    )
    args = parser.parse_args(argv)
    if args.split == "test" and not args.final:
        print("the test split is held out: pass --final for the one final run", file=sys.stderr)
        return 2
    if args.split == "test" and (args.grid or args.rrf_k or args.sweep_gate):
        print("tuning runs on the dev split only", file=sys.stderr)
        return 2

    settings = get_settings()
    configure_scrubber(build_scrubber_from_settings(settings))
    configure_logging("WARNING")
    engine = get_engine(settings.database_url)
    if not db_is_up(engine):
        print("Postgres is not reachable", file=sys.stderr)
        return 2
    cfg = retrieval_config()
    if args.no_query_instruction:
        cfg = cfg.model_copy(
            update={"search": cfg.search.model_copy(update={"query_instruction": False})}
        )
    stamp_name = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    embedder = build_embedder(
        settings,
        scope=BudgetScope.batch(f"eval-retrieval-{stamp_name}", settings.batch_token_budget),
    )
    questions = load_questions(split=args.split)
    gen_id = _generation_id(engine, args.generation) if args.generation else None
    base = Retriever(engine, embedder, config=cfg, generation_id=gen_id)
    report = stamp(engine, cfg, gen_id or base._generation()[0], args.split, DATASET)
    report["modes"] = {}
    for mode in [m.strip() for m in args.modes.split(",") if m.strip()]:
        retriever = base
        if mode == "hybrid_rerank":
            retriever = Retriever(
                engine, embedder, config=cfg, generation_id=gen_id, reranker=CrossEncoderReranker()
            )
        report["modes"][mode] = evaluate_mode(retriever, questions, mode, cfg.gate)
        a = report["modes"][mode]["aggregates"]
        print(
            f"{mode:>13}: success@5={_fmt(a['success@5'])} recall@5={_fmt(a['recall@5'])} "
            f"mrr={_fmt(a['mrr'])} routing={_fmt(a['routing_accuracy'])} "
            f"leaks={a['internal_leaks']} p95={a['latency_ms']['p95']}ms"
        )
    report["gates"] = gate_results(report["modes"])
    if args.grid:
        report["grid"] = run_grid(engine, embedder, questions, cfg)
    if args.rrf_k:
        report["rrf"] = run_rrf(
            engine, embedder, questions, cfg, [int(x) for x in args.rrf_k.split(",")]
        )
    if args.sweep_gate:
        report["gate_sweep"] = run_gate_sweep(engine, embedder, questions, cfg)
    if args.fixtures:
        report["fixtures"] = run_fixtures(engine, embedder, cfg)
    path = write_report(report, f"retrieval-{args.split}")
    print(f"report: {path.relative_to(REPO).as_posix()} (+ .md)")
    for name, g in report["gates"].items():
        print(f"gate {name}: {g['value']} vs {g['threshold']} -> {'PASS' if g['pass'] else 'FAIL'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
