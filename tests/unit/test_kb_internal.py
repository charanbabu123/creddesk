"""kb_internal/: front matter, full status coverage and no timeline promises."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from seeds.constants import APPLICATION_STATUSES, PLAN_STATUSES

KB_DIR = Path(__file__).resolve().parents[2] / "kb_internal"
DOCS = sorted(KB_DIR.glob("*.md"))
PROMISE = re.compile(
    r"\b(?:within|in)\s+\d+\s+(?:business\s+)?(?:days?|weeks?|hours?)\b|\bguarantee", re.I
)


def front_matter(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), path.name
    meta = yaml.safe_load(text[4 : text.index("\n---\n", 4)])
    assert isinstance(meta, dict)
    return meta


def test_expected_docs_exist() -> None:
    assert {p.name for p in DOCS} == {
        "status_glossary.md",
        "identity_verification_policy.md",
        "escalation_policy.md",
        "reply_macros.md",
    }


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_docs_are_internal_synthetic_and_promise_free(path: Path) -> None:
    meta = front_matter(path)
    assert meta["audience"] == "internal"
    assert meta["synthetic"] is True
    for key in ("title", "owner", "updated_at"):
        assert meta.get(key), key
    assert not PROMISE.search(path.read_text(encoding="utf-8"))


def test_glossary_covers_every_status() -> None:
    text = (KB_DIR / "status_glossary.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (\S+)$", text, flags=re.M)
    assert headings[: len(APPLICATION_STATUSES)] == list(APPLICATION_STATUSES)
    for status in PLAN_STATUSES:
        assert f"**{status}:**" in text
