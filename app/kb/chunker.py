"""Heading-aware chunking (plan D4).

1. The normalized Markdown is split into sections by H2/H3 (H4 stays inside its section as a
   bold line). Each chunk carries its heading path: [document title, H2, H3].
2. A section is split into blocks at blank lines: paragraphs, lists, tables, callouts, code.
   A callout ("> **Note:** ...") is glued to the block it qualifies, so a warning never travels
   without its instruction.
3. Blocks larger than the target are split only at safe points: lists between items (numbered
   steps keep their numbers, and a continuation says "continued"), tables between rows with the
   header repeated, paragraphs between sentences.
4. Units are packed greedily up to the target size, never across sections. Overlap reuses whole
   trailing units (or trailing sentences of a paragraph) up to `overlap x target` tokens.

Token counts use the conservative SPEC §30 estimate (characters / 3.5), so sizes are deterministic
and the same input always gives the same chunks. `ChunkParams.version` names the configuration and
the code revision; it is stored on the index generation.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field

from app.integrations.llm.budget import CHARS_PER_TOKEN

CHUNKER_REVISION = "1"
_HEADING = re.compile(r"^(#{2,4})\s+(.*)$")
_ORDERED = re.compile(r"^(\d+)\.\s")
_ITEM = re.compile(r"^(-|\d+\.)\s")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\[(\"'])")
HEADER_SEPARATOR = " \u203a "


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / CHARS_PER_TOKEN))


@dataclass(frozen=True)
class ChunkParams:
    target_tokens: int = 350
    overlap: float = 0.15

    def __post_init__(self) -> None:
        if not 50 <= self.target_tokens <= 2000:
            raise ValueError("target_tokens must be between 50 and 2000")
        if not 0.0 <= self.overlap <= 0.5:
            raise ValueError("overlap must be between 0 and 0.5")

    @property
    def version(self) -> str:
        return f"hc{CHUNKER_REVISION}-t{self.target_tokens}-o{round(self.overlap * 100)}"

    def as_dict(self) -> dict[str, object]:
        return {
            "target_tokens": self.target_tokens,
            "overlap": self.overlap,
            "revision": CHUNKER_REVISION,
            "token_estimate": f"chars/{CHARS_PER_TOKEN}",
        }


@dataclass(frozen=True)
class Chunk:
    index: int
    heading_path: list[str]
    text: str

    @property
    def context_header(self) -> str:
        return HEADER_SEPARATOR.join(p for p in self.heading_path if p)

    @property
    def section_title(self) -> str | None:
        return self.heading_path[-1] if len(self.heading_path) > 1 else None

    @property
    def embed_text(self) -> str:
        """What is embedded and keyword-indexed: the heading context, then the body."""
        return f"{self.context_header}\n\n{self.text}"

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.embed_text)

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.embed_text.encode()).hexdigest()


@dataclass
class _Section:
    path: list[str]
    blocks: list[str] = field(default_factory=list)


def _sections(title: str, markdown: str) -> list[_Section]:
    sections = [_Section(path=[title])]
    h2: str | None = None
    lines: list[str] = []
    in_fence = False

    def flush() -> None:
        text = "\n".join(lines).strip()
        lines.clear()
        if text:
            sections[-1].blocks.extend(_blocks(text))

    for line in markdown.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
        match = None if in_fence else _HEADING.match(line)
        if match and len(match.group(1)) in (2, 3):
            flush()
            text = match.group(2).strip()
            if len(match.group(1)) == 2:
                h2 = text
                sections.append(_Section(path=[title, text]))
            else:
                sections.append(_Section(path=[title, h2, text] if h2 else [title, text]))
            continue
        if match:  # H4: keep it inside the section as a bold line
            lines.append(f"**{match.group(2).strip()}**")
            continue
        lines.append(line)
    flush()
    return [s for s in sections if s.blocks]


def _blocks(text: str) -> list[str]:
    raw = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    blocks: list[str] = []
    pending_note: str | None = None
    for block in raw:
        if block.startswith(">"):
            if blocks:
                blocks[-1] = f"{blocks[-1]}\n\n{block}"  # the note qualifies what came before
            else:
                pending_note = block if pending_note is None else f"{pending_note}\n\n{block}"
            continue
        if pending_note is not None:
            block = f"{pending_note}\n\n{block}"
            pending_note = None
        blocks.append(block)
    if pending_note is not None:
        blocks.append(pending_note)
    return blocks


def _split_item(item: str, target: int) -> list[str]:
    """An oversized item with nested lines is split between its nested lines; each piece repeats
    the item's own line (marked "continued") so it keeps its context. The item line itself is
    never cut."""
    if estimate_tokens(item) <= target or "\n" not in item:
        return [item]
    parent, *children = item.splitlines()
    pieces: list[str] = []
    group: list[str] = []
    for child in children:
        head = parent if not pieces else f"{parent} (continued)"
        if group and estimate_tokens("\n".join([head, *group, child])) > target:
            pieces.append("\n".join([head, *group]))
            group = [child]
        else:
            group.append(child)
    if group:
        head = parent if not pieces else f"{parent} (continued)"
        pieces.append("\n".join([head, *group]))
    return pieces


def _split_list(block: str, target: int) -> list[str]:
    items: list[str] = []
    for line in block.splitlines():
        if _ITEM.match(line) or not items:
            items.append(line)
        else:
            items[-1] = f"{items[-1]}\n{line}"  # nested lines stay with their item
    items = [piece for item in items for piece in _split_item(item, target)]
    ordered = bool(_ORDERED.match(items[0]))
    total = sum(1 for i in items if _ORDERED.match(i)) if ordered else len(items)
    parts: list[str] = []
    current: list[str] = []
    for item in items:
        candidate = "\n".join([*current, item])
        if current and estimate_tokens(candidate) > target:
            parts.append("\n".join(current))
            current = [item]
        else:
            current.append(item)
    if current:
        parts.append("\n".join(current))
    if not ordered or len(parts) == 1:
        return parts
    labeled = []
    for part in parts:
        numbers = [
            int(m.group(1)) for m in (_ORDERED.match(line) for line in part.splitlines()) if m
        ]
        if numbers:
            label = f"(steps {numbers[0]}\u2013{numbers[-1]} of {total})"
            labeled.append(f"{label}\n{part}")
        else:
            labeled.append(part)
    return labeled


def _split_table(block: str, target: int) -> list[str]:
    lines = block.splitlines()
    header = lines[:2] if len(lines) > 2 and set(lines[1].replace("|", "")) <= {"-", " "} else []
    rows = lines[len(header) :]
    parts: list[str] = []
    current: list[str] = []
    for row in rows:
        candidate = "\n".join([*header, *current, row])
        if current and estimate_tokens(candidate) > target:
            parts.append("\n".join([*header, *current]))
            current = [row]
        else:
            current.append(row)
    if current:
        parts.append("\n".join([*header, *current]))
    return parts


def _split_paragraph(block: str, target: int) -> list[str]:
    sentences = _SENTENCE.split(block)
    parts: list[str] = []
    current = ""
    for sentence in sentences:
        candidate = f"{current} {sentence}".strip()
        if current and estimate_tokens(candidate) > target:
            parts.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def _units(block: str, target: int) -> list[str]:
    if estimate_tokens(block) <= target:
        return [block]
    first = block.splitlines()[0]
    if first.startswith("|"):
        return _split_table(block, target)
    if _ITEM.match(first):
        return _split_list(block, target)
    if block.startswith("```"):
        return [block]  # code is kept whole
    return _split_paragraph(block, target)


def _overlap_units(previous: list[str], budget: int) -> list[str]:
    if budget <= 0 or not previous:
        return []
    carried: list[str] = []
    used = 0
    for unit in reversed(previous):
        cost = estimate_tokens(unit)
        if used + cost <= budget:
            carried.insert(0, unit)
            used += cost
            continue
        if not carried and not _ITEM.match(unit) and not unit.startswith(("|", ">", "```")):
            tail = ""
            for sentence in reversed(_SENTENCE.split(unit)):
                candidate = f"{sentence} {tail}".strip()
                if estimate_tokens(candidate) > budget:
                    break
                tail = candidate
            if tail:
                carried.insert(0, tail)
        break
    return carried


def chunk_document(title: str, markdown: str, params: ChunkParams = ChunkParams()) -> list[Chunk]:
    target = params.target_tokens
    budget = math.floor(target * params.overlap)
    chunks: list[Chunk] = []
    for section in _sections(title, markdown):
        # Oversized blocks are split to leave room for the overlap carried into the next chunk.
        units = [u for block in section.blocks for u in _units(block, target - budget)]
        current: list[str] = []
        for unit in units:
            candidate = "\n\n".join([*current, unit])
            if current and estimate_tokens(candidate) > target:
                chunks.append(Chunk(len(chunks), section.path, "\n\n".join(current)))
                carried = _overlap_units(current, budget)
                if estimate_tokens("\n\n".join([*carried, unit])) > target:
                    carried = []
                current = [*carried, unit]
            else:
                current.append(unit)
        if current:
            chunks.append(Chunk(len(chunks), section.path, "\n\n".join(current)))
    if not chunks and title:
        chunks.append(Chunk(0, [title], title))
    return chunks
