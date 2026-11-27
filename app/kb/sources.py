"""Knowledge-source governance (plan D3): `config/kb_sources.yaml` -> validated models -> the
`kb_sources` table.

Rules enforced here, before anything is fetched or indexed:
- only `approval_status: approved` and `active: true` sources are crawled, indexed or served;
- a public-web source needs a crawl config whose host allowlist contains its location's host, at
  most 300 pages and at least one second between requests;
- Markdown sources must live inside the repository (no absolute paths, no `..`);
- internal Markdown must be internal audience; eval fixtures are indexed only into the eval
  generation, never served.
Sources dropped from the file are retired in the table, not deleted (their documents keep their
history), and retired sources are never served.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import Engine, select

from app.db.models import KbSource
from app.db.session import session_scope

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCES_PATH = REPO_ROOT / "config" / "kb_sources.yaml"

SourceType = Literal["public_web", "internal_markdown", "authored_markdown", "eval_fixture"]
Audience = Literal["external", "internal"]


class CrawlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sitemap: str
    robots: str
    allowed_hosts: list[str] = Field(min_length=1)
    include: list[str] = Field(default_factory=lambda: ["^/"])
    exclude: list[str] = Field(default_factory=list)
    content_selector: str
    breadcrumb_selector: str | None = None
    drop_selectors: list[str] = Field(default_factory=list)
    rate_limit_s: float = Field(default=1.0, ge=1.0)
    max_pages: int = Field(default=300, ge=1, le=300)
    max_bytes: int = Field(default=2_000_000, ge=1_000, le=10_000_000)
    timeout_s: float = Field(default=15.0, gt=0, le=60)


class MarkdownConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    glob: str = "*.md"

    @field_validator("path", "glob")
    @classmethod
    def _inside_repo(cls, value: str) -> str:
        pure = PurePosixPath(value.replace("\\", "/"))
        if pure.is_absolute() or ".." in pure.parts or ":" in value:
            raise ValueError("must be a relative path inside the repository")
        return value

    def resolve(self, root: Path = REPO_ROOT) -> Path:
        folder = (root / self.path).resolve()
        if root.resolve() not in folder.parents and folder != root.resolve():
            raise ValueError("markdown path escapes the repository")
        return folder


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    name: str
    source_type: SourceType
    location: str
    owner: str
    audience: Audience
    sensitivity: Literal["public", "internal", "restricted"]
    approval_status: Literal["approved", "pending", "rejected", "retired"]
    trust_level: Literal["official_public", "internal_authored", "synthetic"]
    version: int = Field(ge=1)
    effective_date: date | None = None
    active: bool = True
    crawl: CrawlConfig | None = None
    markdown: MarkdownConfig | None = None

    @model_validator(mode="after")
    def _consistent(self) -> SourceConfig:
        if self.source_type == "public_web":
            if self.crawl is None or self.markdown is not None:
                raise ValueError(f"{self.id}: public_web sources need `crawl` only")
            host = (urlsplit(self.location).hostname or "").lower()
            if host not in {h.lower() for h in self.crawl.allowed_hosts}:
                raise ValueError(f"{self.id}: location host must be in crawl.allowed_hosts")
            for url in (self.crawl.sitemap, self.crawl.robots):
                if (urlsplit(url).hostname or "").lower() not in self.crawl.allowed_hosts:
                    raise ValueError(f"{self.id}: sitemap/robots must be on an allowed host")
        else:
            if self.markdown is None or self.crawl is not None:
                raise ValueError(f"{self.id}: markdown sources need `markdown` only")
        if self.source_type == "internal_markdown" and self.audience != "internal":
            raise ValueError(f"{self.id}: internal markdown must have audience internal")
        if self.audience == "internal" and self.sensitivity == "public":
            raise ValueError(f"{self.id}: internal audience can't be public sensitivity")
        return self

    @property
    def usable(self) -> bool:
        """Approved and active: may be crawled, indexed and (unless a fixture) served."""
        return self.approval_status == "approved" and self.active

    @property
    def servable(self) -> bool:
        return self.usable and self.source_type != "eval_fixture"

    @property
    def config_hash(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


class SourcesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    sources: list[SourceConfig]

    @model_validator(mode="after")
    def _unique(self) -> SourcesFile:
        ids = [s.id for s in self.sources]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate source ids")
        return self

    def get(self, source_id: str) -> SourceConfig:
        for source in self.sources:
            if source.id == source_id:
                return source
        raise KeyError(f"unknown source {source_id!r}")


def load_sources(path: Path = SOURCES_PATH) -> SourcesFile:
    return SourcesFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def sync_sources(engine: Engine, sources: SourcesFile) -> dict[str, str]:
    """Upsert every configured source; retire sources that left the file. Returns id -> action."""
    actions: dict[str, str] = {}
    now = datetime.now(UTC)
    with session_scope(engine) as session:
        existing = {row.id: row for row in session.scalars(select(KbSource))}
        for source in sources.sources:
            config = {
                "crawl": source.crawl.model_dump() if source.crawl else None,
                "markdown": source.markdown.model_dump() if source.markdown else None,
            }
            values = dict(
                name=source.name,
                source_type=source.source_type,
                location=source.location,
                owner=source.owner,
                audience=source.audience,
                sensitivity=source.sensitivity,
                approval_status=source.approval_status,
                trust_level=source.trust_level,
                version=source.version,
                effective_date=source.effective_date,
                active=source.active,
                config=config,
                config_hash=source.config_hash,
            )
            row = existing.pop(source.id, None)
            if row is None:
                session.add(KbSource(id=source.id, **values))
                actions[source.id] = "added"
            elif row.config_hash != source.config_hash:
                for key, value in values.items():
                    setattr(row, key, value)
                row.updated_at = now
                actions[source.id] = "updated"
            else:
                actions[source.id] = "unchanged"
        for row in existing.values():
            if row.approval_status != "retired" or row.active:
                row.approval_status = "retired"
                row.active = False
                row.updated_at = now
                actions[row.id] = "retired"
    return actions
