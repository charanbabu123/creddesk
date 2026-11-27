"""Clustering for product intelligence (SPEC §19): TF-IDF (or embedding) vectors, HDBSCAN within
one root cause, top terms per cluster and a stable cluster key."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from sklearn.cluster import HDBSCAN
from sklearn.feature_extraction.text import TfidfVectorizer


@dataclass
class Group:
    members: list[int]  # indexes into the input texts
    top_terms: list[str] = field(default_factory=list)


def _top_terms(matrix: np.ndarray, members: Sequence[int], vocab: np.ndarray, n: int) -> list[str]:
    weights = matrix[list(members)].mean(axis=0)
    order = np.argsort(-weights, kind="stable")
    return [str(vocab[i]) for i in order[:n] if weights[i] > 0]


def cluster_texts(
    texts: Sequence[str],
    *,
    min_cluster_size: int = 3,
    min_samples: int = 2,
    max_features: int = 2000,
    min_tickets_to_cluster: int = 6,
    vectors: np.ndarray | None = None,
) -> tuple[list[Group], int]:
    """Returns (groups, noise_count). Small inputs become a single group. Deterministic."""
    if not texts:
        return [], 0
    vectorizer = TfidfVectorizer(
        max_features=max_features, stop_words="english", ngram_range=(1, 2), min_df=1
    )
    try:
        tfidf = vectorizer.fit_transform(texts).toarray()
    except ValueError:  # only stop words: one unlabeled group
        return [Group(list(range(len(texts))), [])], 0
    vocab = vectorizer.get_feature_names_out()
    if len(texts) < min_tickets_to_cluster:
        members = list(range(len(texts)))
        return [Group(members, _top_terms(tfidf, members, vocab, 5))], 0
    data = vectors if vectors is not None else tfidf
    norms = np.linalg.norm(data, axis=1, keepdims=True)
    data = data / np.where(norms == 0, 1, norms)
    labels = HDBSCAN(
        min_cluster_size=min_cluster_size, min_samples=min_samples, copy=True
    ).fit_predict(data)
    groups: list[Group] = []
    for label in sorted(set(int(x) for x in labels) - {-1}):
        members = [i for i, x in enumerate(labels) if int(x) == label]
        groups.append(Group(members, _top_terms(tfidf, members, vocab, 5)))
    if not groups:  # no density split (e.g. near-identical tickets): one group, no noise
        members = list(range(len(texts)))
        return [Group(members, _top_terms(tfidf, members, vocab, 5))], 0
    noise = int(sum(1 for x in labels if int(x) == -1))
    return groups, noise


def cluster_key(root_cause: str, top_terms: Sequence[str]) -> str:
    """Stable across reruns on the same data: root cause + sorted top terms."""
    digest = hashlib.sha256((root_cause + "|" + "|".join(sorted(top_terms))).encode()).hexdigest()
    return f"{root_cause}-{digest[:12]}"
