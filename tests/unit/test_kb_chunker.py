"""Chunking: heading paths, safe split points, overlap, determinism."""

from __future__ import annotations

import re
from itertools import pairwise

import pytest

from app.kb.chunker import ChunkParams, chunk_document, estimate_tokens

STEPS = "\n".join(f"{i}. Step number {i}: " + "do the thing carefully " * 6 for i in range(1, 21))
DOC = (
    f"""Intro paragraph about uploading documents to the portal.

## Uploading

{STEPS}

> **Note:** Files over 10 MB are rejected.

### Limits

| Type | Max size |
|---|---|
"""
    + "\n".join(f"| type{i} | {i} MB |" for i in range(60))
    + """

## Statuses

"""
    + " ".join(f"Sentence {i} explains a status in plain words." for i in range(120))
)

SMALL = ChunkParams(target_tokens=120, overlap=0.15)


def test_heading_paths_and_section_boundaries() -> None:
    chunks = chunk_document("Uploads", DOC, SMALL)
    paths = {tuple(c.heading_path) for c in chunks}
    assert ("Uploads",) in paths
    assert ("Uploads", "Uploading") in paths
    assert ("Uploads", "Uploading", "Limits") in paths
    assert ("Uploads", "Statuses") in paths
    for chunk in chunks:
        assert chunk.embed_text.startswith(chunk.context_header)


def test_steps_are_never_split_mid_step_and_keep_numbers() -> None:
    chunks = [c for c in chunk_document("Uploads", DOC, SMALL) if c.heading_path[-1] == "Uploading"]
    assert len(chunks) > 1
    seen: list[int] = []
    for chunk in chunks:
        for line in chunk.text.splitlines():
            match = re.match(r"^(\d+)\. Step number (\d+): ", line)
            if match:
                assert match.group(1) == match.group(2)  # numbering preserved
                assert line.rstrip().endswith("carefully")  # whole step
                seen.append(int(match.group(1)))
    assert set(seen) == set(range(1, 21))
    assert any(c.text.startswith("(steps ") for c in chunks)


def test_warning_stays_with_its_instruction() -> None:
    chunks = chunk_document("Uploads", DOC, SMALL)
    holder = next(c for c in chunks if "Files over 10 MB" in c.text)
    assert "20. Step number 20" in holder.text


def test_tables_split_by_rows_with_repeated_header() -> None:
    chunks = [c for c in chunk_document("Uploads", DOC, SMALL) if c.heading_path[-1] == "Limits"]
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.splitlines()[0] == "| Type | Max size |"
        assert all(line.startswith("|") for line in chunk.text.splitlines())


def test_chunks_respect_target_size() -> None:
    for params in (ChunkParams(200, 0.0), ChunkParams(350, 0.1), ChunkParams(500, 0.15)):
        for chunk in chunk_document("Uploads", DOC, params):
            assert estimate_tokens(chunk.text) <= params.target_tokens * 1.05


def test_overlap_repeats_trailing_text_only_when_enabled() -> None:
    def statuses(params: ChunkParams) -> list[str]:
        return [
            c.text for c in chunk_document("U", DOC, params) if c.heading_path[-1] == "Statuses"
        ]

    with_overlap = statuses(ChunkParams(120, 0.15))
    without = statuses(ChunkParams(120, 0.0))
    first_sentence = lambda text: text.split(".")[0]  # noqa: E731
    assert any(first_sentence(b) in a for a, b in pairwise(with_overlap))
    assert not any(first_sentence(b) in a for a, b in pairwise(without))


def test_deterministic() -> None:
    a = chunk_document("Uploads", DOC, SMALL)
    b = chunk_document("Uploads", DOC, SMALL)
    assert [c.text_hash for c in a] == [c.text_hash for c in b]
    assert [c.index for c in a] == list(range(len(a)))


def test_short_and_empty_documents() -> None:
    assert [c.text for c in chunk_document("T", "One line.")] == ["One line."]
    assert [c.text for c in chunk_document("Only title", "")] == ["Only title"]


@pytest.mark.parametrize(("target", "overlap"), [(10, 0.1), (350, 0.9)])
def test_bad_params_rejected(target: int, overlap: float) -> None:
    with pytest.raises(ValueError, match="must be between"):
        ChunkParams(target, overlap)


def test_version_names_the_configuration() -> None:
    assert ChunkParams(350, 0.15).version == "hc1-t350-o15"
    assert ChunkParams(200, 0.0).version == "hc1-t200-o0"
