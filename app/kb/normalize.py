"""Document normalization (plan D3): HTML or Markdown in, clean Markdown plus metadata out.

HTML is parsed statically with BeautifulSoup's stdlib `html.parser` backend: no scripts run and no
external resources load. Only the source's article container is kept; navigation, footers, forms,
scripts, cookie banners and similar page chrome are dropped. The Markdown keeps what retrieval
and citations need: the H2/H3 hierarchy, numbered steps (with their numbers), bullet lists, tables
(as Markdown tables, or "column: value" rows when wide), link targets, and callouts as quoted
"Note:" blocks. A leading publication date line is lifted into metadata.

Quality flags never silently drop content: the ingest step decides what a flag means (quarantine,
failure, or a warning shown in the crawl report).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import urljoin

import yaml
from bs4 import BeautifulSoup
from bs4.element import Comment, NavigableString, Tag

from app.guardrails.injection import KB_QUARANTINE_CATEGORIES
from app.guardrails.injection import scan as scan_injection
from app.guardrails.redaction import find_pii

MIN_WORDS = 25
_DROP_TAGS = (
    "script", "style", "noscript", "svg", "form", "button", "input", "select", "textarea",
    "nav", "footer", "template", "object", "embed",
)  # fmt: skip
_INLINE_TAGS = frozenset(
    {"a", "span", "strong", "b", "em", "i", "u", "small", "code", "sup", "sub", "mark", "label",
     "abbr", "time", "font", "s"}
)  # fmt: skip
_CALLOUT = re.compile(r"(callout|alert|warning|caution|important|note|tip|notice)", re.IGNORECASE)
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_SPACES = re.compile(r"[ \t\u00a0]+")
_DATE_LINE = re.compile(
    r"^(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}$"
)
_EN_STOPWORDS = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "in",
        "for",
        "on",
        "with",
        "is",
        "are",
        "be",
        "your",
        "you",
        "can",
        "this",
        "that",
        "it",
        "as",
        "by",
        "from",
        "at",
        "if",
        "not",
        "will",
        "have",
        "has",
    ]
)
_WIDE_TABLE_COLUMNS = 4
_WIDE_CELL_CHARS = 80


@dataclass
class NormalizedDoc:
    title: str
    markdown: str
    breadcrumb: str | None = None
    published: date | None = None
    canonical_url: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    flags: dict[str, Any] = field(default_factory=dict)

    @property
    def word_count(self) -> int:
        return len(self.markdown.split())

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(f"{self.title}\n\n{self.markdown}".encode()).hexdigest()


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _ZERO_WIDTH.sub("", text)
    return _SPACES.sub(" ", text)


def _collapse(text: str) -> str:
    return " ".join(clean_text(text).split())


# ---------------------------------------------------------------------- HTML -> Markdown


class _Renderer:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.blocks: list[str] = []
        self._pending: list[str] = []

    def flush(self) -> None:
        text = _collapse("".join(self._pending))
        self._pending = []
        if text:
            self.blocks.append(text)

    def inline(self, node: Tag | NavigableString) -> str:
        if isinstance(node, Comment):
            return ""
        if isinstance(node, NavigableString):
            return str(node)
        name = node.name
        if name == "br":
            return " "
        if name == "img":
            alt = _collapse(str(node.get("alt") or ""))
            return f" [image: {alt}] " if alt else ""
        inner = "".join(
            self.inline(child)
            for child in node.children
            if isinstance(child, Tag | NavigableString)
        )
        if name == "a":
            href = str(node.get("href") or "").strip()
            label = _collapse(inner)
            if label and href.startswith(("http://", "https://", "/")):
                return f"[{label}]({urljoin(self.base_url, href)})"
            return inner
        if name == "code":
            return f"`{_collapse(inner)}`" if inner.strip() else ""
        return inner

    def render(self, root: Tag) -> list[str]:
        self._walk(root)
        self.flush()
        return self.blocks

    def _walk(self, node: Tag) -> None:
        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                self._pending.append(str(child))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name
            if name in _INLINE_TAGS or name in ("img", "br"):  # inline content
                self._pending.append(self.inline(child))
            elif name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.flush()
                text = _collapse(self.inline(child))
                if text:
                    level = min(int(name[1]), 4)
                    self.blocks.append(f"{'#' * level} {text}")
            elif name == "p":
                self.flush()
                self._pending.append(self.inline(child))
                self.flush()
            elif name in ("ul", "ol"):
                self.flush()
                lines = self._list(child, indent=0)
                if lines:
                    self.blocks.append("\n".join(lines))
            elif name == "table":
                self.flush()
                table = self._table(child)
                if table:
                    self.blocks.append(table)
            elif name == "pre":
                self.flush()
                code = child.get_text().strip("\n")
                if code.strip():
                    self.blocks.append(f"```\n{clean_text(code)}\n```")
            elif name == "iframe":
                self.flush()
                title = _collapse(str(child.get("title") or ""))
                self.blocks.append(f"[Video: {title}]" if title else "[Embedded video]")
            elif name == "blockquote" or (
                name in ("div", "aside", "section", "p")
                and _CALLOUT.search(" ".join(child.get("class") or []))
            ):
                self.flush()
                inner = _Renderer(self.base_url).render(child)
                if inner:
                    body = " ".join(b.lstrip("#> ").strip() for b in inner)
                    self.blocks.append(f"> **Note:** {body}")
            elif name == "hr":
                self.flush()
            else:  # div, section, article, span-like containers: recurse in place
                self.flush()
                self._walk(child)
                self.flush()

    def _list(self, node: Tag, *, indent: int) -> list[str]:
        ordered = node.name == "ol"
        try:
            number = int(str(node.get("start") or 1))
        except ValueError:
            number = 1
        lines: list[str] = []
        for item in node.find_all("li", recursive=False):
            nested: list[Tag] = []
            parts: list[str] = []
            for child in item.children:
                if isinstance(child, Tag) and child.name in ("ul", "ol"):
                    nested.append(child)
                elif isinstance(child, Tag) and child.name == "p":
                    parts.append(" " + self.inline(child) + " ")
                elif isinstance(child, Tag | NavigableString):
                    parts.append(self.inline(child))
            text = _collapse("".join(parts))
            marker = f"{number}." if ordered else "-"
            if text:
                lines.append(f"{'  ' * indent}{marker} {text}")
                number += 1
            for sub in nested:
                lines.extend(self._list(sub, indent=indent + 1))
        return lines

    def _table(self, node: Tag) -> str:
        rows: list[list[str]] = []
        for tr in node.find_all("tr"):
            cells = [
                _collapse(self.inline(cell)).replace("|", "\\|")
                for cell in tr.find_all(["th", "td"], recursive=False)
            ]
            if any(cells):
                rows.append(cells)
        if not rows:
            return ""
        header, *body = rows
        width = max(len(r) for r in rows)
        header = header + [""] * (width - len(header))
        wide = width > _WIDE_TABLE_COLUMNS or any(
            len(cell) > _WIDE_CELL_CHARS for row in rows for cell in row
        )
        if wide or not body:
            if not body:
                return " \u00b7 ".join(c for c in header if c)
            lines = []
            for row in body:
                pairs = [
                    f"{h or f'column {i + 1}'}: {v}"
                    for i, (h, v) in enumerate(
                        zip(header, row + [""] * (width - len(row)), strict=True)
                    )
                    if v
                ]
                lines.append("- " + "; ".join(pairs))
            return "\n".join(lines)
        out = ["| " + " | ".join(header) + " |", "|" + "---|" * width]
        for row in body:
            out.append("| " + " | ".join(row + [""] * (width - len(row))) + " |")
        return "\n".join(out)


def _parse_date(text: str) -> date | None:
    try:
        return datetime.strptime(text, "%B %d, %Y").date()
    except ValueError:
        return None


def normalize_html(
    html: str,
    *,
    base_url: str,
    content_selector: str,
    breadcrumb_selector: str | None = None,
    drop_selectors: Sequence[str] = (),
) -> NormalizedDoc:
    soup = BeautifulSoup(html, "html.parser")
    canonical = None
    link = soup.find("link", rel="canonical")
    if isinstance(link, Tag) and link.get("href"):
        canonical = str(link.get("href")).strip()
    breadcrumb = None
    if breadcrumb_selector:
        crumb = soup.select_one(breadcrumb_selector)
        if crumb is not None:
            parts = [_collapse(t) for t in crumb.stripped_strings if _collapse(t) not in (">", "/")]
            breadcrumb = " \u203a ".join(p for p in parts if p) or None
    page_title = _collapse(soup.title.get_text()) if soup.title else ""
    root = soup.select_one(content_selector)
    if root is None:
        return NormalizedDoc(
            title=page_title,
            markdown="",
            canonical_url=canonical,
            breadcrumb=breadcrumb,
            flags={"no_content": True},
        )
    for tag in root.find_all(_DROP_TAGS):
        tag.decompose()
    for selector in drop_selectors:
        for tag in root.select(selector):
            tag.decompose()
    blocks = _Renderer(base_url).render(root)
    title = ""
    published: date | None = None
    body: list[str] = []
    for block in blocks:
        if not title and block.startswith("# "):
            title = block[2:].strip()
            continue
        if published is None and not body and _DATE_LINE.match(block):
            published = _parse_date(block)
            continue
        if block.startswith("#") and not block.lstrip("#").strip():
            continue
        body.append(block)
    doc = NormalizedDoc(
        title=title or page_title,
        markdown="\n\n".join(body).strip(),
        breadcrumb=breadcrumb,
        published=published,
        canonical_url=canonical,
    )
    return assess(doc)


# ---------------------------------------------------------------------- Markdown sources

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def normalize_markdown(text: str, *, fallback_title: str) -> NormalizedDoc:
    meta: dict[str, Any] = {}
    body = text
    match = _FRONTMATTER.match(text)
    if match:
        loaded = yaml.safe_load(match.group(1)) or {}
        if isinstance(loaded, dict):
            meta = loaded
        body = text[match.end() :]
    lines = [clean_text(line).rstrip() for line in body.strip().splitlines()]
    title = str(meta.get("title") or "")
    if lines and lines[0].startswith("# "):
        title = title or lines[0][2:].strip()
        lines = lines[1:]
    markdown = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    doc = NormalizedDoc(title=title or fallback_title, markdown=markdown, meta=meta)
    return assess(doc)


# ---------------------------------------------------------------------- quality


def assess(doc: NormalizedDoc) -> NormalizedDoc:
    flags = doc.flags
    words = doc.word_count
    flags["words"] = words
    if not doc.title:
        flags["no_title"] = True
    if words == 0:
        flags["no_content"] = True
    elif words < MIN_WORDS:
        flags["thin"] = True
    tokens = re.findall(r"[a-z']+", doc.markdown.lower())
    if len(tokens) >= 20:
        ratio = sum(t in _EN_STOPWORDS for t in tokens) / len(tokens)
        if ratio < 0.08:
            flags["non_english"] = True
    full = f"{doc.title}\n{doc.markdown}"
    injection = scan_injection(full)
    if injection.has_any(KB_QUARANTINE_CATEGORIES):
        flags["injection"] = sorted(injection.categories)
    pii = sorted({f.kind for f in find_pii(full)})
    if pii:
        flags["pii"] = pii
    return doc


def quarantine_reason(doc: NormalizedDoc) -> str | None:
    """Why a document must not be served, or None. Injection and PII mean quarantine."""
    if doc.flags.get("injection"):
        return "injection:" + ",".join(doc.flags["injection"])
    if doc.flags.get("pii"):
        return "pii:" + ",".join(doc.flags["pii"])
    return None


def failure_reason(doc: NormalizedDoc) -> str | None:
    if doc.flags.get("no_content"):
        return "no_content"
    if doc.flags.get("no_title"):
        return "no_title"
    return None


def strip_boilerplate(
    docs: Iterable[NormalizedDoc], *, threshold: float = 0.5, min_docs: int = 5
) -> list[str]:
    """Remove paragraphs that repeat across more than `threshold` of a source's documents
    (page chrome that slipped past the content selector). Returns the removed paragraphs."""
    items = list(docs)
    if len(items) < min_docs:
        return []
    counts: Counter[str] = Counter()
    for doc in items:
        counts.update({b for b in doc.markdown.split("\n\n") if len(b) >= 20})
    repeated = {b for b, n in counts.items() if n / len(items) > threshold}
    if not repeated:
        return []
    for doc in items:
        doc.markdown = "\n\n".join(b for b in doc.markdown.split("\n\n") if b not in repeated)
        assess(doc)
    return sorted(repeated)
