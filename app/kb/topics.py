"""Ticket KB topics -> documents (`config/kb_topics.yaml`). Used for ticket gold labels
(`gold_kb_urls`), `missing_items.kb_url` and the KB-gap report."""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

import yaml

TOPICS_PATH = Path(__file__).resolve().parents[2] / "config" / "kb_topics.yaml"


@lru_cache(maxsize=1)
def load_topic_map(path: Path = TOPICS_PATH) -> dict[str, tuple[str, ...]]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(k): tuple(str(r) for r in v) for k, v in (data.get("topics") or {}).items()}


def refs_for(topics: Iterable[str]) -> list[str]:
    """Documents for the given topics, de-duplicated, in topic order."""
    mapping = load_topic_map()
    return list(dict.fromkeys(ref for topic in topics for ref in mapping.get(topic, ())))
