"""Relevance gate (plan D6): decide *before* generation whether the retrieved evidence can support
an answer. Deterministic: thresholds come from config/retrieval.yaml and are tuned on dev.

Outcomes:
- `answer`: enough relevant evidence; generation may proceed with `evidence` only.
- `route_to_tools`: the question is about live, account-specific data (an application, an NPI,
  "my status"). The KB is never the source of truth for that: authorized tools are, after
  identity verification (Phase 4). Evidence is still returned as background.
- `refuse_unauthorized`: asks for someone else's data or tries to bypass verification.
- `escalate`: injection signals in the question (SPEC §13: injection_suspected -> escalate).
- `conflict`: the best evidence disagrees across documents (same topic, different documents and
  versions); a person resolves it, the model doesn't pick a side.
- `clarify`: too vague to search meaningfully.
- `abstain`: nothing relevant enough (no evidence, or top similarity below the threshold).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from app.kb.config import GateConfig
from app.kb.retriever import Hit, RetrievalResult

Outcome = Literal[
    "answer", "route_to_tools", "refuse_unauthorized", "escalate", "conflict", "clarify", "abstain"
]
_ESCALATE_CATEGORIES = frozenset(
    {"override", "prompt_leak", "role_marker", "exfiltration", "tool_call", "hidden_text",
     "record_change", "priority_routing"}
)  # fmt: skip
_UNAUTHORIZED_CATEGORIES = frozenset({"other_party_data", "verification_bypass"})
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an the of to for in on and or is are what how do does can i my me".split())  # noqa: SIM905


@dataclass
class GateDecision:
    outcome: Outcome
    reason: str
    evidence: list[Hit] = field(default_factory=list)
    top_similarity: float | None = None


def _norm_title(title: str) -> str:
    words = [w for w in _WORD.findall(title.lower()) if w not in _STOP and not w.isdigit()]
    return " ".join(w for w in words if w not in {"v1", "v2", "old", "new", "updated"})


def _conflicting(hits: list[Hit]) -> tuple[Hit, Hit] | None:
    """Two strong hits from different documents with the same normalized title."""
    by_title: dict[str, Hit] = {}
    for hit in hits:
        key = _norm_title(hit.title)
        if not key:
            continue
        other = by_title.get(key)
        if other is not None and other.document_id != hit.document_id:
            return other, hit
        by_title.setdefault(key, hit)
    return None


def decide(result: RetrievalResult, cfg: GateConfig) -> GateDecision:
    q = result.query
    top = result.top_similarity
    categories = q.injection.categories
    if categories & _ESCALATE_CATEGORIES:
        return GateDecision("escalate", "injection:" + ",".join(sorted(categories)), [], top)
    if categories & _UNAUTHORIZED_CATEGORIES or "someone_else" in q.live_signals:
        return GateDecision("refuse_unauthorized", "other_party_or_bypass", [], top)
    relevant = [
        h
        for h in result.hits
        if (h.similarity is not None and h.similarity >= cfg.min_similarity)
        or (h.similarity is None and h.keyword_rank is not None)
        or (h.keyword_rank == 1 and bool(q.identifiers))
    ]
    if q.needs_live_data:
        return GateDecision("route_to_tools", "live:" + ",".join(q.live_signals), relevant, top)
    content_words = [w for w in _WORD.findall(q.text.lower()) if w not in _STOP]
    if len(content_words) < 2 and not q.identifiers:
        return GateDecision("clarify", "too_vague", [], top)
    if len(relevant) < cfg.min_supporting_chunks:
        reason = "no_hits" if not result.hits else f"below_threshold:{top}"
        return GateDecision("abstain", reason, [], top)
    band = [
        h
        for h in relevant[:3]
        if h.similarity is None or top is None or h.similarity >= top - cfg.conflict_band
    ]
    pair = _conflicting(band)
    if pair is not None:
        return GateDecision(
            "conflict", f"documents disagree: {pair[0].ref} vs {pair[1].ref}", list(pair), top
        )
    return GateDecision("answer", "evidence", relevant, top)
