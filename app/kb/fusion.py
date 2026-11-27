"""Reciprocal rank fusion (plan D5): score(d) = sum over lists of 1 / (k + rank(d)), rank from 1.

Ranks, not raw scores, are fused: cosine similarity and `ts_rank_cd` live on different scales, so
adding them would need a normalization that hasn't been validated. Provenance (each list's rank
and score) is kept for the trace, the eval and the relevance gate.
Cormack, Clarke and Buettcher (2009), "Reciprocal rank fusion outperforms Condorcet and
individual rank learning methods".
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field


@dataclass
class Fused:
    chunk_id: str
    rrf_score: float
    ranks: dict[str, int] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)


def rrf(lists: Mapping[str, Sequence[tuple[str, float]]], *, k: int = 60) -> list[Fused]:
    """Fuse ranked lists of (chunk_id, score). Ties break by best single rank, then id, so the
    order is deterministic."""
    if k < 1:
        raise ValueError("k must be >= 1")
    fused: dict[str, Fused] = {}
    for name, ranked in lists.items():
        seen: set[str] = set()
        rank = 0
        for chunk_id, score in ranked:
            if chunk_id in seen:  # a list should not vote twice for the same chunk
                continue
            seen.add(chunk_id)
            rank += 1
            entry = fused.setdefault(chunk_id, Fused(chunk_id, 0.0))
            entry.rrf_score += 1.0 / (k + rank)
            entry.ranks[name] = rank
            entry.scores[name] = score
    return sorted(
        fused.values(),
        key=lambda f: (-f.rrf_score, min(f.ranks.values()), f.chunk_id),
    )
