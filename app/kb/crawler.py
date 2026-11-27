"""Polite, allowlisted crawler (SPEC §9; plan D3).

- Sitemap first; robots.txt honoured with an RFC 9309 matcher (`robots.py`). An unreachable
  robots.txt (5xx or network error) means "disallow everything", as RFC 9309 says for an
  unreachable file; a 4xx means "no rules".
- One request per `rate_limit_s` (or the robots Crawl-delay, whichever is larger).
- Redirects are followed by hand; every hop is re-checked against the URL policy, robots and DNS.
- Bodies are streamed with a size cap; only the expected content types are accepted.
- Retries with jitter on 429, 5xx and network errors; 4xx is final. Conditional GET when an
  ETag or Last-Modified is known.
- No JavaScript is executed: pages are parsed as static HTML downstream.

Sitemap XML is parsed with defusedxml (https://pypi.org/project/defusedxml/), which refuses entity
expansion and external references.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from urllib.parse import urljoin

import defusedxml.ElementTree as SafeET
import httpx
from defusedxml import DefusedXmlException

from app.core.backoff import full_jitter
from app.kb.robots import RobotsRules
from app.kb.urls import Resolver, UrlPolicy, UrlRejected, system_resolver

log = logging.getLogger(__name__)

USER_AGENT = "CredDeskBot/0.2 (local portfolio crawler; synthetic-data project)"
_SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_RETRYABLE = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class CrawlLimits:
    rate_limit_s: float = 1.0
    max_pages: int = 300
    max_bytes: int = 2_000_000
    timeout_s: float = 15.0
    max_redirects: int = 5
    attempts: int = 3
    max_retry_after_s: float = 60.0


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int | None = None
    content_type: str | None = None
    body: bytes | None = None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and (self.not_modified or self.body is not None)


@dataclass
class Discovery:
    urls: list[tuple[str, str | None]] = field(default_factory=list)  # (url, sitemap lastmod)
    rejected: dict[str, str] = field(default_factory=dict)
    robots_disallowed: list[str] = field(default_factory=list)


class Fetcher:
    def __init__(
        self,
        policy: UrlPolicy,
        limits: CrawlLimits = CrawlLimits(),
        *,
        user_agent: str = USER_AGENT,
        transport: httpx.BaseTransport | None = None,
        resolver: Resolver = system_resolver,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.policy = policy
        self.limits = limits
        self.user_agent = user_agent
        self.robots: RobotsRules | None = None
        self._resolver = resolver
        self._clock = clock
        self._sleep = sleep
        self._next_at = 0.0
        self.requests = 0
        self._client = httpx.Client(
            headers={"User-Agent": user_agent},
            timeout=limits.timeout_s,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ pacing

    def _interval(self) -> float:
        delay = self.robots.crawl_delay if self.robots and self.robots.crawl_delay else 0.0
        return max(self.limits.rate_limit_s, delay)

    def _pace(self) -> None:
        now = self._clock()
        if now < self._next_at:
            self._sleep(self._next_at - now)
        self._next_at = max(now, self._next_at) + self._interval()

    # ------------------------------------------------------------------ fetching

    def _admit(self, url: str, *, check_robots: bool) -> str:
        normalized = self.policy.check(url)
        if check_robots and self.robots is not None and not self.robots.can_fetch(normalized):
            raise UrlRejected(url, "robots_disallowed")
        self.policy.check_resolved(normalized, self._resolver)
        return normalized

    def fetch(
        self,
        url: str,
        *,
        accept: Sequence[str] = ("text/html",),
        etag: str | None = None,
        last_modified: str | None = None,
        check_robots: bool = True,
    ) -> FetchResult:
        try:
            current = self._admit(url, check_robots=check_robots)
        except UrlRejected as exc:
            return FetchResult(url=url, final_url=url, error=exc.reason)
        result = FetchResult(url=current, final_url=current)
        for _hop in range(self.limits.max_redirects + 1):
            result = self._fetch_once(current, accept, etag, last_modified)
            result.url = url
            if result.status in _REDIRECTS and result.error == "redirect":
                location = result.final_url
                try:
                    current = self._admit(urljoin(current, location), check_robots=check_robots)
                except UrlRejected as exc:
                    return FetchResult(url=url, final_url=location, error=f"redirect_{exc.reason}")
                continue
            return result
        return FetchResult(url=url, final_url=current, error="too_many_redirects")

    def _fetch_once(
        self, url: str, accept: Sequence[str], etag: str | None, last_modified: str | None
    ) -> FetchResult:
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        attempt = 0
        while True:
            attempt += 1
            self._pace()
            self.requests += 1
            try:
                with self._client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if status in _REDIRECTS:
                        return FetchResult(
                            url=url,
                            final_url=response.headers.get("location", ""),
                            status=status,
                            error="redirect",
                        )
                    if status in _RETRYABLE and attempt < self.limits.attempts:
                        self._sleep(self._retry_delay(attempt, response.headers.get("retry-after")))
                        continue
                    if status == 304:
                        return FetchResult(url=url, final_url=url, status=304, not_modified=True)
                    if status >= 400:
                        return FetchResult(
                            url=url, final_url=url, status=status, error=f"http_{status}"
                        )
                    media = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if media not in accept:
                        return FetchResult(
                            url=url,
                            final_url=url,
                            status=status,
                            content_type=media,
                            error="content_type",
                        )
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > self.limits.max_bytes:
                        return FetchResult(url=url, final_url=url, status=status, error="too_large")
                    body = bytearray()
                    for piece in response.iter_bytes():
                        body.extend(piece)
                        if len(body) > self.limits.max_bytes:
                            return FetchResult(
                                url=url, final_url=url, status=status, error="too_large"
                            )
                    return FetchResult(
                        url=url,
                        final_url=url,
                        status=status,
                        content_type=media,
                        body=bytes(body),
                        etag=response.headers.get("etag"),
                        last_modified=response.headers.get("last-modified"),
                    )
            except httpx.HTTPError as exc:
                if attempt < self.limits.attempts:
                    self._sleep(self._retry_delay(attempt, None))
                    continue
                return FetchResult(url=url, final_url=url, error=f"network_{type(exc).__name__}")

    def _retry_delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), self.limits.max_retry_after_s)
            except ValueError:
                pass
        return full_jitter(attempt, base_s=1.0, cap_s=30.0)

    # ------------------------------------------------------------------ discovery

    def load_robots(self, robots_url: str) -> RobotsRules:
        result = self.fetch(robots_url, accept=("text/plain",), check_robots=False)
        if result.body is not None:
            rules = RobotsRules(result.body.decode("utf-8", "replace"), self.user_agent)
        elif result.status is not None and 400 <= result.status < 500:
            rules = RobotsRules("", self.user_agent)  # 4xx: no rules (RFC 9309, unavailable file)
        else:
            rules = RobotsRules("User-agent: *\nDisallow: /", self.user_agent)  # unreachable
            log.warning(
                "robots.txt unreachable; treating the site as disallowed",
                extra={"error": result.error},
            )
        self.robots = rules
        return rules

    def discover(self, sitemap_url: str, robots_url: str) -> Discovery:
        self.load_robots(robots_url)
        discovery = Discovery()
        entries = self._sitemap_entries(sitemap_url, depth=0, discovery=discovery)
        seen: set[str] = set()
        for loc, lastmod in entries:
            try:
                url = self.policy.check(loc)
            except UrlRejected as exc:
                discovery.rejected[loc] = exc.reason
                continue
            # Check robots on the URL as listed *and* as normalized: normalization drops tracking
            # parameters, which must not turn a disallowed URL into an allowed one.
            if self.robots is not None and not (
                self.robots.can_fetch(loc) and self.robots.can_fetch(url)
            ):
                discovery.robots_disallowed.append(loc)
                continue
            if url in seen:
                continue
            seen.add(url)
            discovery.urls.append((url, lastmod))
        return discovery

    def _sitemap_entries(
        self, sitemap_url: str, *, depth: int, discovery: Discovery
    ) -> list[tuple[str, str | None]]:
        result = self.fetch(sitemap_url, accept=("application/xml", "text/xml"), check_robots=False)
        if result.body is None:
            discovery.rejected[sitemap_url] = result.error or "sitemap_unavailable"
            return []
        try:
            root = SafeET.fromstring(result.body)
        except (DefusedXmlException, SafeET.ParseError):
            discovery.rejected[sitemap_url] = "sitemap_unparseable"
            return []
        entries: list[tuple[str, str | None]] = []
        if root.tag == f"{_SITEMAP_NS}sitemapindex" and depth == 0:
            for node in root.findall(f"{_SITEMAP_NS}sitemap"):
                loc = (node.findtext(f"{_SITEMAP_NS}loc") or "").strip()
                if loc:
                    entries.extend(self._sitemap_entries(loc, depth=1, discovery=discovery))
            return entries
        for node in root.findall(f"{_SITEMAP_NS}url"):
            loc = (node.findtext(f"{_SITEMAP_NS}loc") or "").strip()
            lastmod = (node.findtext(f"{_SITEMAP_NS}lastmod") or "").strip() or None
            if loc:
                entries.append((loc, lastmod))
        return entries


def crawl(
    fetcher: Fetcher,
    urls: Sequence[str],
    *,
    limit: int,
    known: dict[str, tuple[str | None, str | None]] | None = None,
) -> Iterator[FetchResult]:
    """Fetch up to `limit` URLs (conditional GET when `known` has an ETag or Last-Modified)."""
    known = known or {}
    for url in list(urls)[: max(0, min(limit, fetcher.limits.max_pages))]:
        etag, last_modified = known.get(url, (None, None))
        yield fetcher.fetch(url, etag=etag, last_modified=last_modified)
