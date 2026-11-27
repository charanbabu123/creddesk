"""Ticket discovery (SPEC §8): redact -> embed -> cluster -> name -> score opportunities.

    uv run python -m discovery.run                   # our JSONL, LLM naming (a batch job)
    uv run python -m discovery.run --no-llm          # top-term names, no gateway calls
    uv run python -m discovery.run --csv export.csv  # any ticket CSV (column map in config.yaml)

- Text is redacted (SPEC §14) before it is embedded or sent anywhere; the namer only sees redacted,
  truncated samples, and every request passes the PII guard.
- Clustering: `sklearn.cluster.HDBSCAN` on normalized embeddings; KMeans when HDBSCAN finds too
  few clusters or too much noise.
- Opportunity = volume x assumed handle minutes x automatability (KB coverage x data-lookup
  feasibility x low risk), all assumptions from `config/assumptions.yaml`.
- Outputs `discovery/report.md`, `discovery/opportunity.csv` and `discovery/dashboard.json`. The
  report states that the synthetic distribution and the factors are assumptions.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from pydantic import BaseModel, Field
from sklearn.cluster import HDBSCAN, KMeans
from sklearn.feature_extraction.text import TfidfVectorizer

from app.core.prompts import load_prompt
from app.guardrails.redaction import ensure_no_pii, redact_text
from app.integrations.embeddings.base import Embedder
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient

REPO_ROOT = Path(__file__).resolve().parents[1]
DISCOVERY_DIR = REPO_ROOT / "discovery"
CONFIG_PATH = DISCOVERY_DIR / "config.yaml"
ASSUMPTIONS_PATH = REPO_ROOT / "config" / "assumptions.yaml"
DEFAULT_JSONL = REPO_ROOT / "data" / "tickets" / "tickets.jsonl"
NOISE = -1


class ClusterName(BaseModel):
    title: str = Field(min_length=3, max_length=80)
    description: str = Field(min_length=3, max_length=300)
    category: str


@dataclass
class Item:
    id: str
    text: str  # redacted
    intent: str | None = None  # gold label when the input has one (our synthetic JSONL)


@dataclass
class Cluster:
    id: int
    members: list[int]
    top_terms: list[str]
    samples: list[int]
    title: str = ""
    description: str = ""
    category: str = "other"
    named_by: str = "top_terms"
    metrics: dict[str, Any] = field(default_factory=dict)


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def load_assumptions(path: Path = ASSUMPTIONS_PATH) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))["discovery"]
    return data


# ---------------------------------------------------------------------- input


def items_from_jsonl(path: Path, config: dict[str, Any]) -> list[Item]:
    spec = config["input"]["jsonl"]
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        text = "\n".join(str(row.get(f) or "") for f in spec["text"])
        intent = (row.get("labels") or {}).get("intent")
        items.append(Item(id=str(row[spec["id"]]), text=redact_text(text), intent=intent))
    return items


def items_from_csv(path: Path, config: dict[str, Any]) -> list[Item]:
    spec = config["input"]["csv"]
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = {spec["id"], *spec["text"]} - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"CSV is missing columns {sorted(missing)}; edit discovery/config.yaml"
            )
        return [
            Item(
                id=str(row[spec["id"]]),
                text=redact_text("\n".join(row[c] or "" for c in spec["text"])),
            )
            for row in reader
        ]


# ---------------------------------------------------------------------- clustering


def cluster_vectors(vectors: np.ndarray, config: dict[str, Any]) -> tuple[np.ndarray, str]:
    c = config["clustering"]
    n = len(vectors)
    labels: np.ndarray = HDBSCAN(
        min_cluster_size=min(c["min_cluster_size"], max(2, n // 3)),
        min_samples=c["min_samples"],
        copy=True,
    ).fit_predict(vectors)
    clusters = len(set(labels.tolist()) - {NOISE})
    noise_share = float(np.mean(labels == NOISE))
    if clusters >= c["min_clusters"] and noise_share <= c["max_noise_share"]:
        return labels, "hdbscan"
    k = int(min(c["kmeans_max_k"], max(c["kmeans_min_k"], round(math.sqrt(n / 2)))))
    k = max(1, min(k, n))
    kmeans = KMeans(n_clusters=k, n_init=10, random_state=c["random_state"])
    return kmeans.fit_predict(vectors), "kmeans"


def build_clusters(
    items: Sequence[Item], vectors: np.ndarray, labels: np.ndarray, config: dict[str, Any]
) -> list[Cluster]:
    naming = config["naming"]
    ids = sorted(set(labels.tolist()) - {NOISE})
    docs = [" ".join(items[int(i)].text for i in np.flatnonzero(labels == cid)) for cid in ids]
    terms: list[list[str]] = [[] for _ in ids]
    if docs:
        words = r"(?u)\b[a-zA-Z][a-zA-Z]{2,}\b"  # letters only: no ids, no redaction tokens
        vectorizer = TfidfVectorizer(
            stop_words="english", max_features=5000, sublinear_tf=True, token_pattern=words
        )
        try:
            matrix = vectorizer.fit_transform(docs).toarray()
            vocab = np.array(vectorizer.get_feature_names_out())
            for row, weights in enumerate(matrix):
                top = np.argsort(weights)[::-1][: naming["top_terms"]]
                terms[row] = [str(vocab[j]) for j in top if weights[j] > 0]
        except ValueError:  # empty vocabulary
            pass
    clusters = []
    for row, cid in enumerate(ids):
        members = np.flatnonzero(labels == cid).tolist()
        centroid = vectors[members].mean(axis=0)
        order = np.argsort(np.linalg.norm(vectors[members] - centroid, axis=1))
        samples = [members[j] for j in order[: naming["samples_per_cluster"]]]
        clusters.append(
            Cluster(id=int(cid), members=members, top_terms=terms[row], samples=samples)
        )
    return clusters


# ---------------------------------------------------------------------- naming


def name_by_terms(cluster: Cluster, config: dict[str, Any]) -> None:
    cluster.title = " / ".join(cluster.top_terms[:3]) or f"cluster {cluster.id}"
    cluster.description = "Named from top terms (no LLM)."
    terms = set(cluster.top_terms)
    for category, keywords in config["category_keywords"].items():
        if terms & set(keywords):
            cluster.category = category
            break
    cluster.named_by = "top_terms"


def name_by_llm(
    cluster: Cluster,
    items: Sequence[Item],
    client: LLMClient,
    budget: BudgetScope,
    config: dict[str, Any],
) -> None:
    naming = config["naming"]
    limit = naming["max_chars_per_sample"]
    samples = "\n".join(
        f"{n}. {items[i].text[:limit].replace(chr(10), ' ')}"
        for n, i in enumerate(cluster.samples, start=1)
    )
    categories = config["categories"]
    user = (
        f"Top terms: {', '.join(cluster.top_terms)}\n"
        f"Allowed categories: {', '.join(categories)}\n"
        f"Samples ({len(cluster.members)} tickets in the cluster):\n{samples}"
    )
    ensure_no_pii(user)
    result = client.structured(
        naming["role"],
        load_prompt("discovery.name_cluster"),
        user,
        ClusterName,
        budget,
        max_tokens=300,
    )
    name = result.value
    cluster.title = name.title.strip()
    cluster.description = name.description.strip()
    cluster.category = name.category if name.category in categories else "other"
    cluster.named_by = f"llm:{result.meta.model}"


# ---------------------------------------------------------------------- scoring and reports


def score(clusters: list[Cluster], items: Sequence[Item], assumptions: dict[str, Any]) -> None:
    total = len(items)
    for c in clusters:
        cat = c.category
        automatability = (
            assumptions["kb_coverage"][cat]
            * assumptions["lookup_feasibility"][cat]
            * assumptions["low_risk"][cat]
        )
        handle = assumptions["handle_minutes"][cat]
        volume = len(c.members)
        intents = Counter(items[i].intent for i in c.members if items[i].intent)
        dominant = intents.most_common(1)[0] if intents else None
        c.metrics = {
            "volume": volume,
            "share": volume / total if total else 0.0,
            "handle_minutes_assumption": handle,
            "automatability_assumption": round(automatability, 3),
            "opportunity_minutes": round(volume * handle * automatability, 1),
            "dominant_intent": dominant[0] if dominant else None,
            "intent_purity": round(dominant[1] / volume, 3) if dominant else None,
        }
    clusters.sort(key=lambda c: c.metrics["opportunity_minutes"], reverse=True)


@dataclass
class DiscoveryResult:
    items: list[Item]
    clusters: list[Cluster]
    method: str
    noise: int
    synthetic: bool
    source: str
    named_with_llm: bool
    generated_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds")
    )


def run_discovery(
    items: list[Item],
    embedder: Embedder,
    config: dict[str, Any],
    assumptions: dict[str, Any],
    *,
    synthetic: bool,
    source: str,
    client: LLMClient | None = None,
    budget: BudgetScope | None = None,
) -> DiscoveryResult:
    if len(items) < 4:
        raise ValueError("discovery needs at least 4 tickets")
    for item in items:  # redaction happened at load time; never embed PII
        ensure_no_pii(item.text)
    vectors = np.array(embedder.embed_documents([i.text for i in items]), dtype=float)
    vectors /= np.where(
        np.linalg.norm(vectors, axis=1, keepdims=True) == 0,
        1,
        np.linalg.norm(vectors, axis=1, keepdims=True),
    )
    labels, method = cluster_vectors(vectors, config)
    clusters = build_clusters(items, vectors, labels, config)
    for cluster in clusters:
        if client is not None and budget is not None:
            name_by_llm(cluster, items, client, budget, config)
        else:
            name_by_terms(cluster, config)
    score(clusters, items, assumptions)
    return DiscoveryResult(
        items=items,
        clusters=clusters,
        method=method,
        noise=int(np.sum(labels == NOISE)),
        synthetic=synthetic,
        source=source,
        named_with_llm=client is not None,
    )


def write_outputs(result: DiscoveryResult, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    total_minutes = sum(c.metrics["opportunity_minutes"] for c in result.clusters)
    with (out_dir / "opportunity.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "rank",
                "cluster_id",
                "title",
                "category",
                "volume",
                "share",
                "handle_minutes_assumption",
                "automatability_assumption",
                "opportunity_minutes",
                "dominant_intent",
                "intent_purity",
                "top_terms",
                "named_by",
            ]
        )
        for rank, c in enumerate(result.clusters, start=1):
            m = c.metrics
            writer.writerow(
                [
                    rank,
                    c.id,
                    c.title,
                    c.category,
                    m["volume"],
                    round(m["share"], 4),
                    m["handle_minutes_assumption"],
                    m["automatability_assumption"],
                    m["opportunity_minutes"],
                    m["dominant_intent"] or "",
                    m["intent_purity"] or "",
                    " ".join(c.top_terms),
                    c.named_by,
                ]
            )
    dashboard = {
        "generated_at": result.generated_at,
        "source": result.source,
        "synthetic": result.synthetic,
        "assumptions": "handle minutes and automatability factors are assumptions "
        "(config/assumptions.yaml)",
        "method": result.method,
        "tickets": len(result.items),
        "unclustered": result.noise,
        "total_opportunity_minutes": round(total_minutes, 1),
        "clusters": [
            {
                "id": c.id,
                "title": c.title,
                "description": c.description,
                "category": c.category,
                "top_terms": c.top_terms,
                "named_by": c.named_by,
                **c.metrics,
            }
            for c in result.clusters
        ],
    }
    (out_dir / "dashboard.json").write_text(
        json.dumps(dashboard, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    (out_dir / "report.md").write_text(report_markdown(result), encoding="utf-8", newline="\n")


def report_markdown(result: DiscoveryResult) -> str:
    n = len(result.items)
    total = sum(c.metrics["opportunity_minutes"] for c in result.clusters)
    has_intents = any(c.metrics["dominant_intent"] for c in result.clusters)
    distribution = (
        "**Synthetic data.** The tickets are synthetic and their distribution (intent mix, "
        "priority mix, messiness) is an assumption (SPEC §7.2), so cluster sizes describe the "
        "generator's settings, not real demand."
        if result.synthetic
        else "The input is a ticket export; cluster sizes reflect that export."
    )
    lines = [
        "# Ticket discovery report",
        "",
        distribution,
        "",
        "**Assumptions.** Handle minutes and the automatability factors (KB coverage, data-lookup "
        "feasibility, low risk) come from `config/assumptions.yaml` and are assumptions, not "
        "measurements. Opportunity = volume x handle minutes x automatability (agent minutes "
        "over the input period).",
        "",
        f"- Source: {result.source} ({n} tickets, redacted before embedding and naming)",
        f"- Generated: {result.generated_at}",
        f"- Clustering: {result.method} on normalized embeddings; {len(result.clusters)} clusters, "
        f"{result.noise} unclustered ({result.noise / n:.0%})",
        "- Names: "
        + ("LLM from redacted samples" if result.named_with_llm else "top terms (no LLM)"),
        f"- Total opportunity (assumption-based): {total:,.0f} agent minutes "
        f"({total / 60:,.1f} hours)",
        "",
        "## Opportunities, highest first",
        "",
    ]
    header = "| # | cluster | category | volume | share | handle min (assumed) | automatability "
    header += "(assumed) | opportunity min |"
    divider = "|---|---|---|---|---|---|---|---|"
    if has_intents:
        header += " dominant intent (purity) |"
        divider += "---|"
    lines += [header, divider]
    for rank, c in enumerate(result.clusters, start=1):
        m = c.metrics
        row = (
            f"| {rank} | {c.title} | {c.category} | {m['volume']} | {m['share']:.1%} | "
            f"{m['handle_minutes_assumption']} | {m['automatability_assumption']:.2f} | "
            f"{m['opportunity_minutes']:,.0f} |"
        )
        if has_intents:
            row += f" {m['dominant_intent']} ({m['intent_purity']:.0%}) |"
        lines.append(row)
    lines += ["", "## Clusters", ""]
    for c in result.clusters:
        lines.append(
            f"- **{c.title}** ({c.category}, {c.metrics['volume']} tickets): "
            f"{c.description} Top terms: {', '.join(c.top_terms)}."
        )
    if has_intents:
        lines += [
            "",
            "Dominant intent and purity compare clusters with the synthetic labels; they check the "
            "clustering and aren't available for real exports.",
        ]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    from app.core.settings import get_settings
    from app.guardrails.llm_guard import PIIGuardProvider
    from app.integrations.embeddings.factory import build_embedder
    from app.integrations.llm.factory import build_llm_stack

    parser = argparse.ArgumentParser(description="Ticket discovery (SPEC §8)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--jsonl", type=Path, default=None)
    source.add_argument("--csv", type=Path, default=None)
    parser.add_argument("--no-llm", action="store_true", help="name clusters from top terms")
    parser.add_argument("--job-id", default=None, help="batch budget key for LLM naming")
    parser.add_argument("--out", type=Path, default=DISCOVERY_DIR)
    parser.add_argument("--real-data", action="store_true", help="input is not synthetic")
    args = parser.parse_args(argv)

    config = load_config()
    assumptions = load_assumptions()
    if args.csv:
        items = items_from_csv(args.csv, config)
        source_name = args.csv.name
    else:
        path = args.jsonl or DEFAULT_JSONL
        items = items_from_jsonl(path, config)
        source_name = path.name
    settings = get_settings()
    client = budget = None
    job = args.job_id or f"discovery-{datetime.now(UTC):%Y%m%dT%H%M%S}"
    if not args.no_llm:
        stack = build_llm_stack(settings)
        stack.transport.provider = PIIGuardProvider(stack.transport.provider)
        client = stack.client
        budget = BudgetScope.batch(job, settings.batch_token_budget)
    result = run_discovery(
        items,
        build_embedder(settings, scope=BudgetScope.batch(job, settings.batch_token_budget)),
        config,
        assumptions,
        synthetic=not args.real_data and args.csv is None,
        source=source_name,
        client=client,
        budget=budget,
    )
    write_outputs(result, args.out)
    print(report_markdown(result).split("## Clusters")[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
