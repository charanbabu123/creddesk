"""Context assembler (plan D6): the smallest sufficient, clearly delimited evidence set.

- Ordered by retrieval rank; duplicates dropped; stops at `context.max_chunks` or the token
  budget (`context.max_tokens`, estimated with the SPEC §30 rule), never cutting a chunk in half.
- Each chunk is wrapped in a `<kb_document>` element with its citation id, title, section, source
  type, reference and version. Retrieved text is untrusted data: any `<kb_document` or
  `</kb_document` inside it is neutralized so content can't close the wrapper and pose as
  instructions (CLAUDE.md rule 1).
- Only the evidence the gate passed is included; nothing filtered by access control ever reaches
  this step.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from app.kb.chunker import estimate_tokens
from app.kb.retriever import Hit

_WRAPPER = re.compile(r"</?\s*kb_document", re.IGNORECASE)


@dataclass(frozen=True)
class Citation:
    id: str  # "kb:<chunk_id>"
    title: str
    ref: str
    section: str | None
    version: int
    updated: date | datetime | None
    audience: str
    source_id: str
    trust_level: str

    @property
    def is_url(self) -> bool:
        return self.ref.startswith(("http://", "https://"))

    def label(self) -> str:
        section = f" \u203a {self.section}" if self.section else ""
        return f"{self.title}{section}"


@dataclass
class AssembledContext:
    text: str
    citations: dict[str, Citation] = field(default_factory=dict)
    chunk_texts: dict[str, str] = field(default_factory=dict)
    tokens: int = 0
    dropped: int = 0

    @property
    def ids(self) -> list[str]:
        return list(self.citations)


def citation_id(chunk_id: str) -> str:
    return f"kb:{chunk_id[:12]}"


def _neutralize(text: str) -> str:
    return _WRAPPER.sub(lambda m: m.group(0).replace("<", "&lt;"), text)


def assemble(hits: list[Hit], *, max_tokens: int, max_chunks: int) -> AssembledContext:
    blocks: list[str] = []
    ctx = AssembledContext(text="")
    seen: set[str] = set()
    for hit in hits:
        if hit.chunk_id in seen:
            continue
        seen.add(hit.chunk_id)
        if len(ctx.citations) >= max_chunks:
            ctx.dropped += 1
            continue
        cid = citation_id(hit.chunk_id)
        attrs = {
            "id": cid,
            "title": hit.title,
            "section": hit.section_title or "",
            "source": "internal policy" if hit.audience == "internal" else "help article",
            "ref": hit.ref,
            "version": str(hit.doc_version),
        }
        rendered = " ".join(f'{k}="{html.escape(v, quote=True)}"' for k, v in attrs.items())
        block = f"<kb_document {rendered}>\n{_neutralize(hit.text)}\n</kb_document>"
        cost = estimate_tokens(block)
        if ctx.tokens + cost > max_tokens:
            ctx.dropped += 1
            continue
        blocks.append(block)
        ctx.tokens += cost
        ctx.citations[cid] = Citation(
            id=cid,
            title=hit.title,
            ref=hit.ref,
            section=hit.section_title,
            version=hit.doc_version,
            updated=hit.updated_at,
            audience=hit.audience,
            source_id=hit.source_id,
            trust_level=hit.trust_level,
        )
        ctx.chunk_texts[cid] = f"{hit.context_header}\n{hit.text}"
    ctx.text = "\n\n".join(blocks)
    return ctx
