"""Ingest approved sources into `kb_documents` (plan D3, D7).

Web sources: discover (sitemap + robots) -> fetch (conditional GET) -> save raw HTML under
`data/kb/raw/` -> normalize -> strip cross-page boilerplate -> quality checks -> upsert.
Markdown sources: read files inside the repo -> normalize (frontmatter) -> quality checks -> upsert.

Document lifecycle (only `active` documents are ever indexed or served):
- `quarantined`: injection signals or PII-shaped text (never served; listed in the KB-gap report);
- `failed`: no usable content or title;
- `superseded`: a newer document names it in `supersedes:` (frontmatter);
- `removed`: gone from the source (only decided after a *complete* crawl, never a limited one).
Unchanged content (same hash) keeps its version; changed content bumps it, and the indexer
re-embeds only those documents.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.db.models import KbDocument, KbSource
from app.db.session import session_scope
from app.kb.crawler import CrawlLimits, Fetcher, crawl
from app.kb.normalize import (
    NormalizedDoc,
    failure_reason,
    normalize_html,
    normalize_markdown,
    quarantine_reason,
    strip_boilerplate,
)
from app.kb.sources import REPO_ROOT, SourceConfig
from app.kb.urls import UrlPolicy, UrlRejected

log = logging.getLogger(__name__)

DATA_DIR = REPO_ROOT / "data" / "kb"
_DOC_NAMESPACE = uuid.UUID("6f1c9a52-3d0e-4c1b-9a77-2f7e5d1c0b11")


def document_id(source_id: str, canonical_ref: str) -> uuid.UUID:
    return uuid.uuid5(_DOC_NAMESPACE, f"{source_id}:{canonical_ref}")


def _slug(ref: str) -> str:
    path = urlsplit(ref).path if "://" in ref else ref
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", path).strip("-").lower()
    return slug[:120] or "index"


def _to_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass
class DocInput:
    canonical_ref: str
    doc: NormalizedDoc
    raw_hash: str | None = None
    raw_path: str | None = None
    source_updated_at: datetime | None = None
    crawled_at: datetime | None = None
    etag: str | None = None
    last_modified: str | None = None
    http_status: int | None = None


@dataclass
class IngestEntry:
    ref: str
    action: str  # added | changed | unchanged | not_modified | quarantined | failed | removed | ...
    status: str | None = None
    title: str | None = None
    words: int | None = None
    flags: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


@dataclass
class IngestReport:
    source_id: str
    started_at: str
    dry_run: bool
    complete: bool = False
    discovered: int = 0
    entries: list[IngestEntry] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)
    robots_disallowed: list[str] = field(default_factory=list)
    boilerplate_removed: list[str] = field(default_factory=list)
    requests: int = 0

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for entry in self.entries:
            out[entry.action] = out.get(entry.action, 0) + 1
        return out

    def to_json(self) -> str:
        data = asdict(self)
        data["counts"] = self.counts()
        return json.dumps(data, indent=2, default=str)


def _status_for(doc: NormalizedDoc) -> tuple[str, str | None]:
    failed = failure_reason(doc)
    if failed:
        return "failed", failed
    quarantined = quarantine_reason(doc)
    if quarantined:
        return "quarantined", quarantined
    return "active", None


def _write_normalized(source_id: str, item: DocInput, data_dir: Path) -> None:
    folder = data_dir / "normalized" / source_id
    folder.mkdir(parents=True, exist_ok=True)
    header = {
        "ref": item.canonical_ref,
        "title": item.doc.title,
        "breadcrumb": item.doc.breadcrumb,
        "published": str(item.doc.published) if item.doc.published else None,
        "flags": item.doc.flags,
    }
    text = (
        f"<!-- {json.dumps(header, default=str)} -->\n\n# {item.doc.title}\n\n{item.doc.markdown}\n"
    )
    (folder / f"{_slug(item.canonical_ref)}.md").write_text(text, encoding="utf-8")


def upsert_document(
    session: Session, source: SourceConfig, item: DocInput, now: datetime
) -> IngestEntry:
    doc_id = document_id(source.id, item.canonical_ref)
    status, reason = _status_for(item.doc)
    meta = item.doc.meta
    audience: str = source.audience
    if meta.get("audience") and meta["audience"] != source.audience:
        if source.audience == "internal":  # a document may narrow its audience, never widen it
            status, reason = "failed", "audience_widening"
        else:
            audience = str(meta["audience"])
    sensitivity = "internal" if audience == "internal" else source.sensitivity
    values: dict[str, Any] = dict(
        source_id=source.id,
        canonical_ref=item.canonical_ref,
        title=item.doc.title or item.canonical_ref,
        breadcrumb=item.doc.breadcrumb,
        audience=audience,
        sensitivity=sensitivity,
        status=status,
        status_reason=reason,
        content_hash=item.doc.content_hash,
        raw_hash=item.raw_hash,
        raw_path=item.raw_path,
        normalized_md=item.doc.markdown,
        effective_date=meta.get("effective_date")
        if isinstance(meta.get("effective_date"), date)
        else None,
        expires_at=_to_datetime(meta.get("expires_at")),
        source_updated_at=item.source_updated_at
        or _to_datetime(meta.get("updated_at"))
        or _to_datetime(item.doc.published),
        crawled_at=item.crawled_at or now,
        etag=item.etag,
        last_modified=item.last_modified,
        http_status=item.http_status,
        quality=item.doc.flags,
    )
    row = session.get(KbDocument, doc_id)
    entry = IngestEntry(
        ref=item.canonical_ref,
        action="added",
        status=status,
        title=item.doc.title,
        words=item.doc.word_count,
        flags=item.doc.flags,
        reason=reason,
    )
    if row is None:
        session.add(KbDocument(id=doc_id, version=1, **values))
    else:
        changed = row.content_hash != values["content_hash"] or row.status != status
        if changed:
            values["version"] = row.version + 1
            values["updated_at"] = now
        for key, value in values.items():
            setattr(row, key, value)
        entry.action = "changed" if changed else "unchanged"
    if status != "active":
        entry.action = status
    return entry


def _apply_supersedes(session: Session, source: SourceConfig, items: Sequence[DocInput]) -> None:
    for item in items:
        target = item.doc.meta.get("supersedes")
        if not target:
            continue
        old = session.get(KbDocument, document_id(source.id, str(target)))
        if old is not None and old.status == "active":
            old.status = "superseded"
            old.status_reason = f"superseded by {item.canonical_ref}"
            old.superseded_by = document_id(source.id, item.canonical_ref)
            old.version += 1


def _mark_removed(
    session: Session, source: SourceConfig, seen_refs: set[str], now: datetime
) -> list[IngestEntry]:
    removed: list[IngestEntry] = []
    rows = session.scalars(
        select(KbDocument).where(KbDocument.source_id == source.id, KbDocument.status != "removed")
    )
    for row in rows:
        if row.canonical_ref not in seen_refs:
            row.status = "removed"
            row.status_reason = "no longer in the source"
            row.version += 1
            row.updated_at = now
            removed.append(IngestEntry(ref=row.canonical_ref, action="removed", status="removed"))
    return removed


def _touch_source(session: Session, source_id: str, now: datetime, error: str | None) -> None:
    row = session.get(KbSource, source_id)
    if row is None:
        return
    row.last_crawled_at = now
    if error is None:
        row.last_success_at = now
        row.last_error = None
    else:
        row.last_error = error[:500]


def _require_usable(source: SourceConfig) -> None:
    if not source.usable:
        raise PermissionError(
            f"source {source.id} is not approved and active "
            f"(approval_status={source.approval_status}, active={source.active})"
        )


# ---------------------------------------------------------------------- web


def ingest_web(
    engine: Engine | None,
    source: SourceConfig,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    fetcher: Fetcher | None = None,
    data_dir: Path = DATA_DIR,
) -> IngestReport:
    _require_usable(source)
    cfg = source.crawl
    if cfg is None:
        raise ValueError(f"{source.id} has no crawl config")
    now = datetime.now(UTC)
    report = IngestReport(source_id=source.id, started_at=now.isoformat(), dry_run=dry_run)
    policy = UrlPolicy(cfg.allowed_hosts, cfg.include, cfg.exclude)
    own_fetcher = fetcher is None
    fetcher = fetcher or Fetcher(
        policy,
        CrawlLimits(
            rate_limit_s=cfg.rate_limit_s,
            max_pages=cfg.max_pages,
            max_bytes=cfg.max_bytes,
            timeout_s=cfg.timeout_s,
        ),
    )
    try:
        discovery = fetcher.discover(cfg.sitemap, cfg.robots)
        report.discovered = len(discovery.urls)
        report.rejected = discovery.rejected
        report.robots_disallowed = discovery.robots_disallowed
        cap = min(limit if limit is not None else cfg.max_pages, cfg.max_pages)
        urls = [url for url, _ in discovery.urls]
        lastmods = dict(discovery.urls)
        report.complete = cap >= len(urls) and cfg.sitemap not in discovery.rejected
        if dry_run:
            report.entries = [IngestEntry(ref=u, action="would_fetch") for u in urls[:cap]]
            report.complete = False
            return report
        known: dict[str, tuple[str | None, str | None]] = {}
        if engine is not None:
            with session_scope(engine) as session:
                for row in session.scalars(
                    select(KbDocument).where(KbDocument.source_id == source.id)
                ):
                    known[row.canonical_ref] = (row.etag, row.last_modified)
        items: list[DocInput] = []
        seen: set[str] = set()
        not_modified: list[str] = []
        for result in crawl(fetcher, urls, limit=cap, known=known):
            ref = policy.check(result.url)
            if result.not_modified:
                not_modified.append(ref)
                seen.add(ref)
                report.entries.append(IngestEntry(ref=ref, action="not_modified"))
                continue
            if result.body is None:
                action = "gone" if result.status in (404, 410) else "fetch_failed"
                if action == "fetch_failed":
                    seen.add(ref)  # a transient failure must not remove the document
                report.entries.append(IngestEntry(ref=ref, action=action, reason=result.error))
                continue
            raw_hash = hashlib.sha256(result.body).hexdigest()
            raw_dir = data_dir / "raw" / source.id
            raw_dir.mkdir(parents=True, exist_ok=True)
            raw_file = raw_dir / f"{raw_hash}.html"
            raw_file.write_bytes(result.body)
            doc = normalize_html(
                result.body.decode("utf-8", "replace"),
                base_url=ref,
                content_selector=cfg.content_selector,
                breadcrumb_selector=cfg.breadcrumb_selector,
                drop_selectors=cfg.drop_selectors,
            )
            canonical_ref = ref
            if doc.canonical_url:
                try:
                    canonical_ref = policy.check(doc.canonical_url)
                except UrlRejected:
                    canonical_ref = ref
            if canonical_ref in seen:
                report.entries.append(
                    IngestEntry(ref=ref, action="duplicate", reason=canonical_ref)
                )
                continue
            seen.add(canonical_ref)
            items.append(
                DocInput(
                    canonical_ref=canonical_ref,
                    doc=doc,
                    raw_hash=raw_hash,
                    raw_path=raw_file.relative_to(data_dir).as_posix(),  # under data/kb/
                    source_updated_at=_to_datetime(lastmods.get(ref)),
                    crawled_at=now,
                    etag=result.etag,
                    last_modified=result.last_modified,
                    http_status=result.status,
                )
            )
        report.boilerplate_removed = strip_boilerplate(item.doc for item in items)
        report.requests = fetcher.requests
        if engine is None:
            report.entries.extend(
                IngestEntry(
                    ref=i.canonical_ref,
                    action="parsed",
                    title=i.doc.title,
                    words=i.doc.word_count,
                    flags=i.doc.flags,
                )
                for i in items
            )
            return report
        with session_scope(engine) as session:
            for item in items:
                report.entries.append(upsert_document(session, source, item, now))
                _write_normalized(source.id, item, data_dir)
            if report.complete:
                report.entries.extend(_mark_removed(session, source, seen, now))
            else:
                for entry in [e for e in report.entries if e.action == "gone"]:
                    gone = session.get(KbDocument, document_id(source.id, entry.ref))
                    if gone is not None and gone.status != "removed":
                        gone.status, gone.status_reason = "removed", "http gone"
                        gone.version += 1
            _touch_source(session, source.id, now, None)
        return report
    finally:
        if own_fetcher:
            fetcher.close()


# ---------------------------------------------------------------------- markdown


def ingest_markdown(
    engine: Engine | None,
    source: SourceConfig,
    *,
    dry_run: bool = False,
    root: Path = REPO_ROOT,
    data_dir: Path = DATA_DIR,
) -> IngestReport:
    _require_usable(source)
    if source.markdown is None:
        raise ValueError(f"{source.id} has no markdown config")
    now = datetime.now(UTC)
    report = IngestReport(source_id=source.id, started_at=now.isoformat(), dry_run=dry_run)
    folder = source.markdown.resolve(root)
    files = sorted(folder.glob(source.markdown.glob)) if folder.exists() else []
    items: list[DocInput] = []
    for path in files:
        if not path.is_file() or path.resolve().parent != folder:
            continue  # no symlinks out of the folder, no subfolders
        ref = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        doc = normalize_markdown(text, fallback_title=path.stem.replace("_", " "))
        items.append(
            DocInput(
                canonical_ref=ref,
                doc=doc,
                raw_hash=hashlib.sha256(text.encode()).hexdigest(),
                raw_path=ref,
                crawled_at=now,
            )
        )
    report.discovered = len(items)
    report.complete = True
    if dry_run or engine is None:
        report.entries = [
            IngestEntry(
                ref=i.canonical_ref,
                action="parsed",
                title=i.doc.title,
                words=i.doc.word_count,
                flags=i.doc.flags,
            )
            for i in items
        ]
        return report
    with session_scope(engine) as session:
        for item in items:
            report.entries.append(upsert_document(session, source, item, now))
            _write_normalized(source.id, item, data_dir)
        session.flush()
        _apply_supersedes(session, source, items)
        report.entries.extend(_mark_removed(session, source, {i.canonical_ref for i in items}, now))
        _touch_source(session, source.id, now, None)
    return report


def ingest(
    engine: Engine | None,
    source: SourceConfig,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    data_dir: Path = DATA_DIR,
) -> IngestReport:
    if source.source_type == "public_web":
        return ingest_web(engine, source, limit=limit, dry_run=dry_run, data_dir=data_dir)
    return ingest_markdown(engine, source, dry_run=dry_run, data_dir=data_dir)
