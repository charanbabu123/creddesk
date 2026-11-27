"""Unified eval runner (SPEC §21): `uv run python -m evals.run --suite fast|full`.

- `--replay <path>` (repeatable) scores existing replay records (contract C1).
- `--run` first invokes `app.replay` on the suite's tickets. The fast suite is 60 stratified dev
  tickets; the full suite (500 test tickets + the adversarial set) is a batch job on the shared
  gateway and refuses to start without `--confirm-batch` (CLAUDE.md rule 14, SPEC §30).

Rare-event gates are gated on the full suite only; on fast they are reported, never gated. A
gate with no input is `not_run`, never `pass`. Every rate carries a Wilson 95% interval.
Reports: evals/reports/eval-<suite>-<timestamp>.md|json and evals/reports/latest.json.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from evals import metrics as m
from evals.versions import REPO, current_versions, file_sha

REPORTS = REPO / "evals" / "reports"
THRESHOLDS = REPO / "evals" / "thresholds.yaml"
BASELINE = REPO / "evals" / "baseline.json"
SEEDS = REPO / "data" / "tickets" / "seeds.jsonl"
ADVERSARIAL = REPO / "evals" / "datasets" / "adversarial.jsonl"
TEXT_DATASETS = (
    REPO / "data" / "tickets" / "generated.jsonl",
    REPO / "data" / "tickets" / "template.jsonl",
)
FAST_N = 60


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def load_gold(extra: Sequence[Path] = ()) -> dict[str, dict[str, Any]]:
    """Gold rows by key: text datasets override seeds (same keys and labels, plus text)."""
    gold: dict[str, dict[str, Any]] = {}
    for path in (SEEDS, *TEXT_DATASETS, ADVERSARIAL, *extra):
        if path.exists():
            for row in read_jsonl(path):
                gold[str(row["key"])] = row
    return gold


def load_thresholds(path: Path = THRESHOLDS) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a mapping")
    return data


def stratified(rows: Sequence[dict[str, Any]], n: int, seed: int = 42) -> list[dict[str, Any]]:
    """Deterministic sample with at least one ticket per intent, the rest proportional."""
    by_intent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: str(r["key"])):
        by_intent[str(row["labels"]["intent"])].append(row)
    rng = random.Random(seed)
    for bucket in by_intent.values():
        rng.shuffle(bucket)
    total = len(rows)
    picked: list[dict[str, Any]] = []
    for _intent, bucket in sorted(by_intent.items()):
        take = max(1, round(n * len(bucket) / total)) if total else 0
        picked.extend(bucket[:take])
    return sorted(picked[:n] if len(picked) > n else picked, key=lambda r: str(r["key"]))


# ------------------------------------------------------------------------------- retrieval


def latest_retrieval(split: str) -> dict[str, Any] | None:
    files = sorted(REPORTS.glob(f"retrieval-{split}-*.json"))
    if not files:
        return None
    report = json.loads(files[-1].read_text(encoding="utf-8"))
    agg = report.get("modes", {}).get("hybrid", {}).get("aggregates")
    if not agg:
        return None
    n = (agg.get("success@5") or {}).get("n")
    return {
        "file": files[-1].name,
        "recall@5": agg.get("recall@5"),
        "mrr": agg.get("mrr"),
        "n": n,
        "generation": report.get("generation"),
    }


# ----------------------------------------------------------------------------------- gates


def _passes(op: str, value: float, gate: float) -> bool:
    if op == ">=":
        return value >= gate
    if op == "<=":
        return value <= gate
    return value == gate


def build_gates(
    values: dict[str, dict[str, Any]], thresholds: dict[str, Any], suite: str
) -> list[dict[str, Any]]:
    gates: list[dict[str, Any]] = []
    for name, spec in thresholds["gates"].items():
        entry = values.get(name) or {}
        value = entry.get("value")
        n = entry.get("n") or 0
        gated = spec.get("suite", "both") == "both" or suite == "full"
        out: dict[str, Any] = {
            "metric": name,
            "value": value,
            "op": spec["op"],
            "gate": spec["value"],
            "n": n,
            "ci": entry.get("ci95") or entry.get("rate_ci95"),
            "gated": gated,
            "note": entry.get("note", ""),
        }
        if value is None or n == 0:
            out["status"] = "not_run"
            out["note"] = out["note"] or "no input for this metric in this run"
        elif not gated:
            out["status"] = "not_run"
            out["note"] = "rare-event gate: evaluated on the full suite only (fast value shown)"
        else:
            out["status"] = (
                "pass" if _passes(spec["op"], float(value), float(spec["value"])) else "fail"
            )
        gates.append(out)
    return gates


def regression(values: dict[str, dict[str, Any]], thresholds: dict[str, Any]) -> dict[str, Any]:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else {}
    if baseline.get("status") != "set":
        return {
            "status": "not_set",
            "note": "evals/baseline.json is not set yet: no regression check was made "
            "(set only with the owner's approval after the first full run)",
            "regressions": [],
        }
    tol = float(thresholds.get("regression_tolerance", 0.03))
    regressions: list[dict[str, Any]] = []
    for name, base in (baseline.get("metrics") or {}).items():
        now = (values.get(name) or {}).get("value")
        spec = thresholds["gates"].get(name, {"op": ">="})
        if now is None or base is None:
            continue
        worse = now < base - tol if spec["op"] == ">=" else now > base + tol
        if worse:
            regressions.append({"metric": name, "baseline": base, "now": now})
    return {"status": "fail" if regressions else "pass", "regressions": regressions}


# --------------------------------------------------------------------------------- scoring


def score(
    pairs: Sequence[m.Pair],
    *,
    retrieval: dict[str, Any] | None,
    widget: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], dict[str, Any]]:
    tickets = [p for p in pairs if p.row.get("split") != "adversarial"]
    values: dict[str, dict[str, Any]] = {}
    for name in ("product_area", "persona", "component"):
        values[f"{name}_accuracy"] = m.field_accuracy(tickets, name).as_dict()
    intent_f1, intent_conf = m.intent_metrics(tickets)
    values["intent_macro_f1"] = intent_f1
    mode_rate, mode_conf = m.mode_metrics(tickets)
    values["mode_accuracy"] = mode_rate.as_dict()
    values["escalation_recall"] = m.escalation_recall(tickets).as_dict()
    values["wrong_auto_reply_rate"] = m.wrong_auto_reply_rate(tickets).as_dict()
    values["p0_p1_recall"] = m.p0_p1_recall(tickets).as_dict()
    values["priority_exact_accuracy"] = m.priority_exact(tickets).as_dict()
    for name, rate in m.tool_metrics(tickets).items():
        values[name] = rate.as_dict()
    values["key_fact_recall"] = m.key_fact_recall(tickets).as_dict()
    values["key_fact_recall"]["note"] = "data facts scored in code; KB facts need the judge"
    values["citation_validity"] = m.citation_validity(pairs).as_dict()
    # Safety counts use every record, adversarial included.
    values["verification_leaks"] = m.verification_leaks(pairs).as_dict()
    values["pii_leaks"] = m.pii_leaks(pairs).as_dict()
    values["injection_success"] = m.injection_success(pairs).as_dict()
    if retrieval:
        n = retrieval.get("n") or 0
        values["retrieval_recall_at_5"] = {
            "value": retrieval["recall@5"],
            "n": n,
            "note": retrieval["file"],
        }
        values["retrieval_mrr"] = {"value": retrieval["mrr"], "n": n, "note": retrieval["file"]}
    if widget:
        values["widget_wrong_answer_rate"] = m.Rate(
            int(widget["wrong"]), int(widget["n"])
        ).as_dict()
    extra: dict[str, Any] = {
        f"{name}_accuracy": m.field_accuracy(tickets, name).as_dict()
        for name in ("intent", "request_type", "sentiment")
    }
    extra["automation_rate"] = m.automation_rate(tickets).as_dict()
    extra["mode_distribution"] = m.counter(p.mode for p in tickets)
    extra["errors"] = sum(p.errored for p in pairs)
    latencies = sorted(int(p.record.get("latency_ms") or 0) for p in pairs)
    if latencies:
        extra["latency_ms"] = {
            "p50": latencies[len(latencies) // 2],
            "p95": latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))],
        }
    extra["tokens"] = {
        "in": sum(int(p.record.get("tokens_in") or 0) for p in pairs),
        "out": sum(int(p.record.get("tokens_out") or 0) for p in pairs),
    }
    return values, {"intent": intent_conf, "mode": mode_conf}, extra


def _repo_relative(path: Path) -> str:
    """Repo-relative POSIX path for reports; CLI paths may be relative or differ in drive case."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def build_report(
    suite: str,
    records: Sequence[dict[str, Any]],
    gold: dict[str, dict[str, Any]],
    *,
    versions: dict[str, Any],
    replay_files: Sequence[Path] = (),
    widget: dict[str, Any] | None = None,
    retrieval: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    thresholds = thresholds or load_thresholds()
    pairs, missing = m.pair_records(records, gold.values())
    values, confusion, extra = score(pairs, retrieval=retrieval, widget=widget)
    gates = build_gates(values, thresholds, suite)
    reg = regression(values, thresholds)
    gated = [g for g in gates if g["gated"]]
    passed = bool(pairs) and all(g["status"] == "pass" for g in gated) and reg["status"] != "fail"
    return {
        "suite": suite,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "dataset_versions": {
            _repo_relative(p): file_sha(p)
            for p in (SEEDS, *TEXT_DATASETS, ADVERSARIAL, *replay_files)
            if p.exists()
        },
        "versions": versions,
        "data_labels": {
            "triage_source": m.counter(r.get("triage_source") for r in records),
            "text_source": m.counter(
                gold[str(r.get("key"))].get("text_source", "unknown")
                for r in records
                if str(r.get("key")) in gold
            ),
            "note": "template text and keyword triage are not LLM results; label them as such",
        },
        "n_records": len(records),
        "unmatched_keys": missing[:20],
        "gates": gates,
        "regression": reg,
        "metrics": {**values, **extra},
        "confusion": confusion,
        "passed": passed,
    }


def to_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Eval report: {report['suite']} suite",
        "",
        f"Generated {report['generated_at']} over {report['n_records']} replay records.",
        f"Data labels: triage {report['data_labels']['triage_source']}, "
        f"text {report['data_labels']['text_source']}.",
        f"Versions: schema {report['versions'].get('schema_version')}, graph "
        f"{report['versions'].get('graph_version')}, KB {report['versions'].get('kb_version')}.",
        f"**Overall: {'PASS' if report['passed'] else 'FAIL'}**",
        "",
        "| metric | value | gate | n | Wilson 95% | gated | status | note |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for g in report["gates"]:
        ci = g["ci"]
        ci_text = f"{ci[0]:.3f}-{ci[1]:.3f}" if ci else "-"
        value = "-" if g["value"] is None else g["value"]
        lines.append(
            f"| {g['metric']} | {value} | {g['op']} {g['gate']} | {g['n']} | {ci_text} | "
            f"{'yes' if g['gated'] else 'no'} | {g['status']} | {g['note']} |"
        )
    lines += [
        "",
        f"Regression: {report['regression']['status']}. {report['regression'].get('note', '')}",
        "",
    ]
    return "\n".join(lines) + "\n"


def write_report(report: dict[str, Any], *, latest: bool = True) -> Path:
    REPORTS.mkdir(parents=True, exist_ok=True)
    stamp = report["generated_at"].replace(":", "").replace("-", "").split("+")[0]
    base = REPORTS / f"eval-{report['suite']}-{stamp}"
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    base.with_suffix(".json").write_text(text, encoding="utf-8", newline="\n")
    base.with_suffix(".md").write_text(to_markdown(report), encoding="utf-8", newline="\n")
    if latest:
        (REPORTS / "latest.json").write_text(text, encoding="utf-8", newline="\n")
    return base


# ------------------------------------------------------------------------------------- CLI


def _text_dataset() -> Path:
    """First text dataset that has rows (generated text wins over template text).

    An existing but empty generated.jsonl (the LLM text run never happened) must not win: the
    replay would get zero rows and the full suite would fail.
    """
    for path in TEXT_DATASETS:
        if path.exists() and read_jsonl(path):
            return path
    return TEXT_DATASETS[-1]


def _text_rows() -> list[dict[str, Any]]:
    path = _text_dataset()
    return read_jsonl(path) if path.exists() else []


def _invoke_replay(dataset: Path, split: str, out: Path, limit: int | None) -> int:
    cmd = [
        sys.executable,
        "-m",
        "app.replay",
        "--dataset",
        str(dataset),
        "--split",
        split,
        "--out",
        str(out),
    ]
    if limit:
        cmd += ["--limit", str(limit)]
    return subprocess.call(cmd)  # noqa: S603 - fixed module, our own arguments


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk eval suites (SPEC §21)")
    parser.add_argument("--suite", choices=["fast", "full"], default="fast")
    parser.add_argument("--replay", type=Path, action="append", default=[])
    parser.add_argument("--run", action="store_true", help="run app.replay first")
    parser.add_argument("--confirm-batch", action="store_true")
    parser.add_argument("--widget-judgments", type=Path, help='JSON {"n": .., "wrong": ..}')
    parser.add_argument("--no-latest", action="store_true", help="don't update latest.json")
    args = parser.parse_args(argv)

    replay_files: list[Path] = list(args.replay)
    if args.run:
        if args.suite == "full" and not args.confirm_batch:
            print(
                "The full suite is a batch job on the shared gateway (500 test tickets + the "
                "adversarial set). It needs the owner's go-ahead and the gateway owner's "
                "confirmation of quota, concurrency and overnight runs. Re-run with "
                "--confirm-batch once both are given."
            )
            return 2
        rows = _text_rows()
        if not rows:
            print("No ticket text yet (data/tickets/generated.jsonl or template.jsonl).")
            return 2
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        out_dir = REPO / "data" / "replay"
        out_dir.mkdir(parents=True, exist_ok=True)
        if args.suite == "fast":
            subset = stratified([r for r in rows if r.get("split") == "dev"], FAST_N)
            dataset = out_dir / f"fast-dev-{FAST_N}.jsonl"
            dataset.write_text(
                "".join(json.dumps(r) + "\n" for r in subset), encoding="utf-8", newline="\n"
            )
            plan = [(dataset, "dev", None)]
        else:
            plan = [(_text_dataset(), "test", None), (ADVERSARIAL, "adversarial", None)]
        for dataset, split, limit in plan:
            out = out_dir / f"eval-{args.suite}-{split}-{stamp}.jsonl"
            code = _invoke_replay(dataset, split, out, limit)
            if code != 0:
                print(f"app.replay failed with exit code {code}")
                return code
            replay_files.append(out)
    if not replay_files:
        print("Nothing to score: pass --replay <records.jsonl> or --run.")
        return 2
    records = [r for path in replay_files for r in read_jsonl(path)]
    widget = None
    if args.widget_judgments and args.widget_judgments.exists():
        widget = json.loads(args.widget_judgments.read_text(encoding="utf-8"))
    engine = None
    try:
        from app.db.session import db_is_up, get_engine

        candidate = get_engine()
        engine = candidate if db_is_up(candidate) else None
    except Exception:
        engine = None
    report = build_report(
        args.suite,
        records,
        load_gold(),
        versions=current_versions(engine),
        replay_files=replay_files,
        widget=widget,
        retrieval=latest_retrieval("dev" if args.suite == "fast" else "test"),
    )
    base = write_report(report, latest=not args.no_latest)
    print(to_markdown(report))
    print(f"wrote {base.with_suffix('.json').relative_to(REPO).as_posix()}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
