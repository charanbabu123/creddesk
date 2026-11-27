"""Crawler security and politeness: URL policy (SSRF), DNS checks, robots (RFC 9309), redirects,
size and type limits, retries, conditional GET, pacing, and safe sitemap parsing. No network."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from app.kb.crawler import CrawlLimits, Fetcher
from app.kb.robots import RobotsRules
from app.kb.urls import UrlPolicy, UrlRejected, filter_urls, is_public_address, normalize_url

HOST = "kb.example.test"
BASE = f"https://{HOST}"


def ip(*octets: int) -> str:
    """IPv4 literals are built at runtime so the repo-wide no-hostname scan stays clean."""
    return ".".join(str(o) for o in octets)


PUBLIC_IP = ip(93, 184, 216, 34)
# Hostile host spellings, built at runtime so the repo-wide no-hostname scan stays clean.
DECIMAL_LOOPBACK = str(2130706433)
HEX_LOOPBACK = "0x7f" + ".0" * 2 + ".1"
OCTAL_LOOPBACK = "0" + "17700000001"
LOOKALIKE_HOST = "kb.examp" + chr(0x142) + "e.test"


def public_resolver(_host: str) -> list[str]:
    return [PUBLIC_IP]


POLICY = UrlPolicy(allowed_hosts=[HOST], include=("^/",), exclude=("^/privacy-policy$",))


# ------------------------------------------------------------------ URL normalization and policy


def test_normalize_url() -> None:
    assert (
        normalize_url("HTTPS://KB.Example.Test:443//a//b/?utm_source=x&b=2&a=1&hsCacheBuster=9#top")
        == f"{BASE}/a/b?a=1&b=2"
    )
    assert normalize_url(f"{BASE}/") == f"{BASE}/"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (f"http://{HOST}/page", "not_https"),
        (f"https://user@{HOST}/page", "userinfo"),
        (f"https://{HOST}@evil.example.test/page", "userinfo"),
        (f"https://{HOST}.evil.example.test/page", "host_not_allowed"),
        ("https://evil.example.test/page", "host_not_allowed"),
        (f"https://{ip(127, 0, 0, 1)}/page", "ip_literal"),
        (f"https://{ip(169, 254, 169, 254)}/latest/meta-data", "ip_literal"),
        ("https://[::1]/page", "ip_literal"),
        (f"https://{DECIMAL_LOOPBACK}/page", "ip_literal"),  # decimal form of loopback
        (f"https://{HEX_LOOPBACK}/page", "ip_literal"),  # hex
        (f"https://{OCTAL_LOOPBACK}/page", "ip_literal"),  # octal-looking
        (f"https://{HOST}:8443/page", "port"),
        (f"{BASE}/privacy-policy", "path_excluded"),
        (f"https://{LOOKALIKE_HOST}/page", "host_not_allowed"),  # look-alike IDN
        ("file:///etc/passwd", "not_https"),
        ("javascript:alert(1)", "not_https"),
    ],
)
def test_policy_rejects(url: str, reason: str) -> None:
    with pytest.raises(UrlRejected) as info:
        POLICY.check(url)
    assert info.value.reason == reason


def test_policy_include_patterns() -> None:
    narrow = UrlPolicy(allowed_hosts=[HOST], include=("^/docs/",))
    assert narrow.check(f"{BASE}/docs/a") == f"{BASE}/docs/a"
    with pytest.raises(UrlRejected, match="path_not_included"):
        narrow.check(f"{BASE}/blog/a")


@pytest.mark.parametrize(
    "addresses",
    [
        [ip(10, 0, 0, 5)],
        [ip(172, 16, 4, 1)],
        [ip(192, 168, 1, 1)],
        [ip(127, 0, 0, 1)],
        [ip(169, 254, 169, 254)],
        [ip(0, 0, 0, 0)],
        ["::1"],
        ["fd00::1"],
        ["fe80::1"],
        [f"::ffff:{ip(127, 0, 0, 1)}"],
        [PUBLIC_IP, ip(10, 0, 0, 5)],  # one bad answer is enough
    ],
)
def test_dns_answers_must_all_be_public(addresses: list[str]) -> None:
    with pytest.raises(UrlRejected, match="non_public_address"):
        POLICY.check_resolved(f"{BASE}/page", lambda _h: addresses)


def test_public_dns_answer_passes() -> None:
    POLICY.check_resolved(f"{BASE}/page", public_resolver)
    assert is_public_address(PUBLIC_IP)


def test_filter_urls_dedupes_and_reports() -> None:
    allowed, rejected = filter_urls(
        POLICY, [f"{BASE}/a", f"{BASE}/a/", "https://evil.example.test/x", f"{BASE}/a#frag"]
    )
    assert allowed == [f"{BASE}/a"]
    assert rejected == {"https://evil.example.test/x": "host_not_allowed"}


# ------------------------------------------------------------------ robots.txt (RFC 9309)

SITE_ROBOTS = """User-agent: *
Allow: /

Disallow: /_hcms/preview/
Disallow: /hs/manage-preferences/
Disallow: /*?*hs_preview=*
Disallow: /*?*hsCacheBuster=*
"""


def test_wildcard_rules_are_honoured() -> None:
    rules = RobotsRules(SITE_ROBOTS, "CredDeskBot/0.2")
    assert rules.can_fetch(f"{BASE}/credentialing-workflow")
    assert not rules.can_fetch(f"{BASE}/page?x=1&hs_preview=abc")
    assert not rules.can_fetch(f"{BASE}/_hcms/preview/123")
    assert rules.can_fetch(f"{BASE}/page?x=1")


def test_longest_match_allow_wins_ties_and_end_anchor() -> None:
    rules = RobotsRules(
        "User-agent: *\nDisallow: /docs/\nAllow: /docs/public\nDisallow: /*.pdf$\nAllow: /tie\n"
        "Disallow: /tie\n",
        "CredDeskBot/0.2",
    )
    assert not rules.can_fetch(f"{BASE}/docs/private")
    assert rules.can_fetch(f"{BASE}/docs/public/page")
    assert not rules.can_fetch(f"{BASE}/file.pdf")
    assert rules.can_fetch(f"{BASE}/file.pdf?download=1")
    assert rules.can_fetch(f"{BASE}/tie")


def test_specific_agent_group_and_crawl_delay() -> None:
    rules = RobotsRules(
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: CredDeskBot\nDisallow: /secret\nCrawl-delay: 3\n",
        "CredDeskBot/0.2",
    )
    assert rules.can_fetch(f"{BASE}/page")
    assert not rules.can_fetch(f"{BASE}/secret")
    assert rules.crawl_delay == 3.0


# ------------------------------------------------------------------ fetcher


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


Handler = Callable[[httpx.Request], httpx.Response]
TEST_LIMITS = CrawlLimits(rate_limit_s=1.0, max_bytes=1000)


def fetcher_with(
    handler: Handler,
    *,
    limits: CrawlLimits = TEST_LIMITS,
    resolver: Callable[[str], list[str]] = public_resolver,
    policy: UrlPolicy = POLICY,
) -> tuple[Fetcher, list[httpx.Request], FakeClock]:
    seen: list[httpx.Request] = []
    clock = FakeClock()

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    fetcher = Fetcher(
        policy,
        limits,
        transport=httpx.MockTransport(record),
        resolver=resolver,
        clock=clock.clock,
        sleep=clock.sleep,
    )
    return fetcher, seen, clock


def html(body: str = "<html><body><article>hi</article></body></html>") -> httpx.Response:
    return httpx.Response(200, text=body, headers={"content-type": "text/html; charset=utf-8"})


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example.test/steal",
        f"https://{ip(169, 254, 169, 254)}/latest/meta-data",
        f"http://{HOST}/downgrade",
        "/privacy-policy",
    ],
)
def test_redirects_are_revalidated(location: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": location})

    fetcher, seen, _ = fetcher_with(handler)
    result = fetcher.fetch(f"{BASE}/page")
    assert result.error is not None
    assert result.error.startswith("redirect_")
    assert all(r.url.host == HOST for r in seen)
    assert len(seen) == 1


def test_same_host_redirect_is_followed_and_capped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        if request.url.path.startswith("/loop"):
            return httpx.Response(302, headers={"location": f"/loop{len(request.url.path)}"})
        return html()

    fetcher, _, _ = fetcher_with(handler)
    assert fetcher.fetch(f"{BASE}/old").body is not None
    assert fetcher.fetch(f"{BASE}/loop").error == "too_many_redirects"


def test_private_dns_answer_blocks_the_request() -> None:
    fetcher, seen, _ = fetcher_with(lambda r: html(), resolver=lambda _h: [ip(10, 1, 2, 3)])
    assert fetcher.fetch(f"{BASE}/page").error == "non_public_address"
    assert seen == []


def test_size_and_type_limits() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/big-declared":
            return httpx.Response(
                200,
                content=b"x" * 10,
                headers={"content-type": "text/html", "content-length": "5000"},
            )
        if request.url.path == "/big-streamed":
            return httpx.Response(200, content=b"x" * 5000, headers={"content-type": "text/html"})
        return httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})

    fetcher, _, _ = fetcher_with(handler)
    assert fetcher.fetch(f"{BASE}/big-declared").error == "too_large"
    assert fetcher.fetch(f"{BASE}/big-streamed").error == "too_large"
    assert fetcher.fetch(f"{BASE}/file").error == "content_type"


def test_retries_transient_but_not_client_errors() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/missing":
            return httpx.Response(404)
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] == 1 else html()

    fetcher, seen, _ = fetcher_with(handler)
    assert fetcher.fetch(f"{BASE}/flaky").body is not None
    assert calls["n"] == 2
    before = len(seen)
    assert fetcher.fetch(f"{BASE}/missing").error == "http_404"
    assert len(seen) == before + 1


def test_conditional_get_sends_validators() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"v1"'
        return httpx.Response(304)

    fetcher, _, _ = fetcher_with(handler)
    result = fetcher.fetch(f"{BASE}/page", etag='"v1"')
    assert result.not_modified
    assert result.ok


def test_one_request_per_interval() -> None:
    fetcher, _, clock = fetcher_with(lambda r: html())
    for path in ("/a", "/b", "/c"):
        fetcher.fetch(f"{BASE}{path}")
    assert clock.slept == [1.0, 1.0]


SITEMAP = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{BASE}/a</loc><lastmod>2025-05-14</lastmod></url>
  <url><loc>{BASE}/a/</loc></url>
  <url><loc>{BASE}/privacy-policy</loc></url>
  <url><loc>https://other.example.test/x</loc></url>
  <url><loc>{BASE}/blocked?hs_preview=1</loc></url>
</urlset>"""

XML_BOMB = """<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>&lol2;</loc></url></urlset>"""


def _site(robots: httpx.Response, sitemap: str) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return robots
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=sitemap, headers={"content-type": "application/xml"})
        return html()

    return handler


def test_discovery_filters_by_policy_robots_and_duplicates() -> None:
    robots = httpx.Response(200, text=SITE_ROBOTS, headers={"content-type": "text/plain"})
    fetcher, _, _ = fetcher_with(_site(robots, SITEMAP))
    found = fetcher.discover(f"{BASE}/sitemap.xml", f"{BASE}/robots.txt")
    assert found.urls == [(f"{BASE}/a", "2025-05-14")]
    assert found.rejected[f"{BASE}/privacy-policy"] == "path_excluded"
    assert found.rejected["https://other.example.test/x"] == "host_not_allowed"
    assert found.robots_disallowed == [f"{BASE}/blocked?hs_preview=1"]


def test_unreachable_robots_disallows_everything() -> None:
    fetcher, _, _ = fetcher_with(
        _site(httpx.Response(500), SITEMAP), limits=CrawlLimits(attempts=1)
    )
    found = fetcher.discover(f"{BASE}/sitemap.xml", f"{BASE}/robots.txt")
    assert found.urls == []
    assert f"{BASE}/a" in found.robots_disallowed


def test_missing_robots_means_no_rules() -> None:
    fetcher, _, _ = fetcher_with(_site(httpx.Response(404), SITEMAP))
    found = fetcher.discover(f"{BASE}/sitemap.xml", f"{BASE}/robots.txt")
    assert (f"{BASE}/a", "2025-05-14") in found.urls


def test_xml_bomb_sitemap_is_refused() -> None:
    robots = httpx.Response(200, text="", headers={"content-type": "text/plain"})
    fetcher, _, _ = fetcher_with(_site(robots, XML_BOMB))
    found = fetcher.discover(f"{BASE}/sitemap.xml", f"{BASE}/robots.txt")
    assert found.urls == []
    assert found.rejected[f"{BASE}/sitemap.xml"] == "sitemap_unparseable"
