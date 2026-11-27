"""Model comparison and cost per 1,000 tickets (SPEC §20): `uv run python -m evals.tco`.

A batch job on the shared gateway: it refuses to start without `--confirm-batch` (owner go-ahead
and the gateway owner's confirmation of quota, concurrency and overnight runs, CLAUDE.md rule 14).

For each model in TCO_MODELS, triage runs on the same >= 200 test tickets through `app.replay`
(contract C1) with MODEL_TRIAGE overridden for that subprocess, in chunks of `--chunk` tickets.
Finished chunks are checkpoints: a rerun skips them (resumable), and progress + ETA print after
each chunk. Accuracy comes from evals.metrics; cost per 1,000 tickets is

    1000 x gpu.hourly_usd / measured tickets per hour
      + 1000 x ops monthly cost / tickets per month

with every input from config/pricing.yaml labeled as an assumption. The GPU is shared, so
throughput is indicative. The TF-IDF baseline is the zero-GPU reference row.

Without a run, `--write-empty` records `evals/reports/tco_latest.json` with status not_run.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from evals import metrics as m
from evals.versions import REPO

PRICING = REPO / "config" / "pricing.yaml"
REPORTS = REPO / "evals" / "reports"
LATEST = REPORTS / "tco_latest.json"
WORK = REPO / "data" / "tco"
TEXT_DATASETS = (
    REPO / "data" / "tickets" / "generated.jsonl",
    REPO / "data" / "tickets" / "template.jsonl",
)
MIN_TICKETS = 200


def load_pricing(path: Path = PRICING) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a mapping")
    return data


def assumptions(pricing: dict[str, Any]) -> dict[str, Any]:
    return {
        "label": "assumption",
        "gpu_hourly_usd": pricing["gpu"]["hourly_usd"],
        "gpu_shared": pricing["gpu"].get("shared", True),
        "ops_hours_per_month": pricing["ops"]["hours_per_month"],
        "ops_hourly_usd": pricing["ops"]["hourly_usd"],
        "tickets_per_month": pricing["ops"]["tickets_per_month"],
        "source": "config/pricing.yaml",
    }


def cost_per_1k(tickets_per_hour: float | None, a: dict[str, Any]) -> float | None:
    if not tickets_per_hour:
        return None
    gpu = 1000 * float(a["gpu_hourly_usd"]) / tickets_per_hour
    ops = (
        1000
        * float(a["ops_hours_per_month"])
        * float(a["ops_hourly_usd"])
        / float(a["tickets_per_month"])
    )
    return round(gpu + ops, 4)


# A ticket can't legitimately take this long (60 s gateway timeout per call; the slowest real
# ticket measured on 2026-11-27 took 257 s). Longer per-ticket latencies are host suspends (the
# laptop slept mid-ticket: 3,835 s and 4,193 s were seen), so they are left out of throughput.
SUSPEND_CUTOFF_S = 600.0


def sequential_seconds(records: list[dict[str, Any]]) -> tuple[float, int]:
    """Sequential-equivalent processing time: the sum of per-ticket latencies, the same measure
    for fresh and reused records. Suspend-inflated tickets count as the mean of the others.
    Returns (seconds, number of tickets whose latency was replaced)."""
    latencies = [float(r.get("latency_ms") or 0) / 1000 for r in records]
    normal = [x for x in latencies if x <= SUSPEND_CUTOFF_S]
    replaced = len(latencies) - len(normal)
    if not normal:
        return 0.0, replaced
    return sum(normal) + replaced * (sum(normal) / len(normal)), replaced


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def model_metrics(
    records: list[dict[str, Any]], gold: dict[str, dict[str, Any]], wall_seconds: float
) -> dict[str, Any]:
    pairs, _ = m.pair_records(records, gold.values())
    ok = [p for p in pairs if not p.errored]
    per_field = {
        name: m.field_accuracy(ok, name).as_dict()
        for name in ("intent", "product_area", "persona", "component", "request_type", "sentiment")
    }
    f1, _ = m.intent_metrics(ok)
    latencies = [
        float((p.pred.get("triage") or {}).get("latency_ms") or p.record.get("latency_ms") or 0)
        for p in ok
    ]
    tph = round(3600 * len(pairs) / wall_seconds, 1) if wall_seconds > 0 and pairs else None
    repairs = [p.record.get("repairs") for p in pairs if p.record.get("repairs") is not None]
    return {
        "n": len(pairs),
        "per_field_accuracy": per_field,
        "intent_macro_f1": f1["value"],
        "p0_p1_fact_recall": m.p0_p1_recall(ok).as_dict(),
        "schema_valid_rate": m.Rate(len(ok), len(pairs)).as_dict(),
        "repair_rate": (
            m.Rate(sum(1 for r in repairs if int(str(r)) > 0), len(repairs)).as_dict()
            if repairs
            else None
        ),
        "latency_p50_ms": _pct(latencies, 0.5),
        "latency_p95_ms": _pct(latencies, 0.95),
        "tickets_per_hour": tph,
        "throughput_note": (
            "sequential-equivalent: sum of per-ticket latencies at concurrency 1, tickets over "
            f"{SUSPEND_CUTOFF_S:.0f} s (host suspends) counted at the mean; the shared gateway's "
            "load varies, so throughput is indicative"
        ),
    }


def _chunks(rows: list[dict[str, Any]], size: int) -> list[list[dict[str, Any]]]:
    return [rows[i : i + size] for i in range(0, len(rows), size)]


def run_model(
    model: str, rows: list[dict[str, Any]], run_dir: Path, chunk: int
) -> tuple[list[dict[str, Any]], float]:
    """Resumable: chunk outputs that already exist are reused."""
    mdir = run_dir / model.replace(":", "_").replace("/", "_")
    mdir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    wall = 0.0
    parts = _chunks(rows, chunk)
    started = time.monotonic()
    for i, part in enumerate(parts):
        out = mdir / f"chunk-{i:03d}.jsonl"
        timing = mdir / f"chunk-{i:03d}.seconds"
        if not out.exists():
            src = mdir / f"input-{i:03d}.jsonl"
            src.write_text("".join(json.dumps(r) + "\n" for r in part), encoding="utf-8")
            env = {**os.environ, "MODEL_TRIAGE": model}
            t0 = time.monotonic()
            code = subprocess.call(  # noqa: S603 - our own module and arguments
                [
                    sys.executable,
                    "-m",
                    "app.replay",
                    "--dataset",
                    str(src),
                    "--split",
                    "test",
                    "--triage",
                    "llm",
                    "--out",
                    str(out),
                ],
                env=env,
            )
            if code != 0:
                out.unlink(missing_ok=True)
                raise RuntimeError(f"app.replay failed for {model} chunk {i} (exit {code})")
            timing.write_text(str(time.monotonic() - t0), encoding="utf-8")
        wall += float(timing.read_text(encoding="utf-8")) if timing.exists() else 0.0
        records.extend(json.loads(x) for x in out.read_text(encoding="utf-8").splitlines() if x)
        done = i + 1
        elapsed = time.monotonic() - started
        eta = elapsed / done * (len(parts) - done)
        print(f"{model}: chunk {done}/{len(parts)} done, ETA {eta / 60:.1f} min", flush=True)
    return records, wall


def reused_records(paths: list[Path], keys: set[str]) -> tuple[list[dict[str, Any]], float]:
    """Records for `keys` from earlier replays of the *same* configuration (e.g. the full suite,
    which runs the production MODEL_TRIAGE), so that model's row isn't paid for twice. Wall time
    is the sum of per-ticket latencies: the sequential equivalent, as `run_model` measures."""
    by_key: dict[str, dict[str, Any]] = {}
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                if rec["key"] in keys:
                    by_key[rec["key"]] = rec
    missing = keys - set(by_key)
    if missing:
        raise RuntimeError(f"--reuse lacks {len(missing)} of the selected tickets")
    records = [by_key[k] for k in sorted(keys)]
    if any(r.get("triage_source") not in ("llm", None) for r in records if r.get("prediction")):
        fallbacks = sum(1 for r in records if r.get("triage_source") != "llm")
        print(f"note: {fallbacks} reused records used a triage fallback", flush=True)
    return records, sum(float(r.get("latency_ms") or 0) for r in records) / 1000


def tfidf_row() -> dict[str, Any] | None:
    """The zero-GPU reference, trained on dev and scored on test text (labeled by text source)."""
    from evals.tfidf_baseline import run_baseline

    for path in TEXT_DATASETS:
        if path.exists():
            rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]
            if rows:
                report = run_baseline(rows)
                fields = report["fields"]
                return {
                    "model": "tfidf-logreg (zero GPU)",
                    "text_source": sorted({str(r.get("text_source", "generated")) for r in rows}),
                    "n": report["test"]["n"],
                    "per_field_accuracy": {
                        k: v.get("accuracy") for k, v in fields.items() if "accuracy" in v
                    },
                    "intent_macro_f1": fields.get("intent", {}).get("macro_f1"),
                    "cost_per_1k_usd": 0.0,
                    "note": "measured on this machine; CPU only",
                }
    return None


def write_latest(report: dict[str, Any]) -> None:
    REPORTS.mkdir(parents=True, exist_ok=True)
    LATEST.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")


def empty_report(note: str, *, include_tfidf: bool = True) -> dict[str, Any]:
    pricing = load_pricing()
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "status": "not_run",
        "note": note,
        "models": [],
        "baseline": tfidf_row() if include_tfidf else None,
        "assumptions": assumptions(pricing),
        "formula": "1000 x gpu_hourly_usd / tickets_per_hour + 1000 x ops_hours_per_month x "
        "ops_hourly_usd / tickets_per_month",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Model comparison and cost (SPEC §20)")
    parser.add_argument("--confirm-batch", action="store_true")
    parser.add_argument("--n", type=int, default=MIN_TICKETS)
    parser.add_argument("--chunk", type=int, default=25)
    parser.add_argument("--run-name", default=None, help="resume an earlier run by name")
    parser.add_argument(
        "--reuse",
        action="append",
        default=[],
        metavar="MODEL=RECORDS.jsonl[,MORE.jsonl]",
        help="reuse replay records of an identical configuration for MODEL instead of re-running",
    )
    parser.add_argument(
        "--write-empty",
        action="store_true",
        help="record a not_run report (with the TF-IDF baseline) without the LLM",
    )
    args = parser.parse_args(argv)

    if args.write_empty:
        write_latest(
            empty_report(
                "model comparison not run: the gateway's chat models are "
                "unavailable and the batch needs owner approval"
            )
        )
        print(f"wrote {LATEST.name} (status not_run)")
        return 0
    if not args.confirm_batch:
        print(
            "evals.tco is a batch job on the shared gateway. It needs the owner's go-ahead and "
            "the gateway owner's confirmation (quota, concurrency, overnight). Re-run with "
            "--confirm-batch once both are given, or use --write-empty."
        )
        return 2
    if args.n < MIN_TICKETS:
        print(f"--n must be at least {MIN_TICKETS} (SPEC §20)")
        return 2
    from evals.run import load_gold

    rows: list[dict[str, Any]] = []
    for path in TEXT_DATASETS:
        if path.exists():
            rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]
            if rows:
                break
    test = sorted((r for r in rows if r.get("split") == "test"), key=lambda r: str(r["key"]))
    test = test[: args.n]
    if len(test) < MIN_TICKETS:
        print(f"only {len(test)} test tickets with text; need {MIN_TICKETS}")
        return 2
    from app.core.settings import get_settings

    models = get_settings().tco_models
    run_name = args.run_name or datetime.now(UTC).strftime("tco-%Y%m%dT%H%M%S")
    run_dir = WORK / run_name
    gold = load_gold()
    pricing = load_pricing()
    a = assumptions(pricing)
    reuse: dict[str, list[Path]] = {}
    for item in args.reuse:
        name, _, paths = item.partition("=")
        reuse[name.strip()] = [Path(x) for x in paths.split(",") if x.strip()]
    results = []
    for model in models:
        if model in reuse:
            records, _ = reused_records(reuse[model], {str(r["key"]) for r in test})
        else:
            records, _ = run_model(model, test, run_dir, args.chunk)
        seconds, replaced = sequential_seconds(records)
        metrics = model_metrics(records, gold, seconds)
        metrics["suspend_latencies_replaced"] = replaced
        metrics["model"] = model
        metrics["source"] = "reused replay records" if model in reuse else "fresh replay"
        metrics["cost_per_1k_usd"] = cost_per_1k(metrics["tickets_per_hour"], a)
        metrics["text_source"] = sorted({str(r.get("text_source", "generated")) for r in test})
        results.append(metrics)
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "status": "measured",
        "run_name": run_name,
        "models": results,
        "baseline": tfidf_row(),
        "assumptions": a,
    }
    write_latest(report)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
