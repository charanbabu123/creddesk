"""URL normalization and the crawler's SSRF policy (CLAUDE.md rule 1; plan D3).

Every URL the crawler touches (sitemap entries, redirects, canonical links) passes `UrlPolicy.check`
and then `check_resolved` on the addresses DNS returns, before any request is sent:
- https only, port 443, no userinfo, no IP-literal hosts (including decimal, octal and hex forms);
- the host must be on the source's allowlist (exact match, case-insensitive, IDNA-normalized);
- the path must match the source's include patterns and none of its exclude patterns;
- every resolved address must be globally routable: no loopback, private (RFC 1918, ULA),
  link-local (including the cloud metadata address), multicast, reserved or unspecified.

Residual risk (docs/SECURITY.md): DNS can change between the check and the connection (rebinding).
With a single allowlisted public host this is low; it is documented rather than solved.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Query parameters that never change page content (HubSpot and marketing trackers).
_DROP_PARAMS = re.compile(r"^(utm_.*|_hs.*|hs.*|__hs.*|gclid|fbclid|mc_[ce]id)$", re.IGNORECASE)
_NUMERIC_HOST = re.compile(r"^(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}$", re.IGNORECASE)

Resolver = Callable[[str], list[str]]


class UrlRejected(ValueError):
    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"{reason}: {url[:200]}")
        self.reason = reason


def normalize_url(url: str) -> str:
    """Lower-case scheme and host, drop fragment, default port, tracking params and trailing
    slash (except the root); sort the remaining query parameters."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port
    netloc = host if port in (None, 443 if scheme == "https" else 80) else f"{host}:{port}"
    if parts.username or parts.password:
        # Keep userinfo visible so the policy can reject it; never silently strip it.
        netloc = f"{parts.username or ''}@{netloc}"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not _DROP_PARAMS.match(k)
        )
    )
    return urlunsplit((scheme, netloc, path, query, ""))


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return bool(_NUMERIC_HOST.match(host))


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def system_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    return sorted({str(info[4][0]) for info in infos})


@dataclass
class UrlPolicy:
    allowed_hosts: Sequence[str]
    include: Sequence[str] = ("^/",)
    exclude: Sequence[str] = ()
    _include: list[re.Pattern[str]] = field(init=False, repr=False)
    _exclude: list[re.Pattern[str]] = field(init=False, repr=False)
    _hosts: frozenset[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._hosts = frozenset(
            h.lower().encode("idna").decode("ascii") for h in self.allowed_hosts
        )
        self._include = [re.compile(p) for p in self.include]
        self._exclude = [re.compile(p) for p in self.exclude]

    def check(self, url: str) -> str:
        """Return the normalized URL, or raise `UrlRejected`."""
        parts = urlsplit(url.strip())
        if parts.scheme.lower() != "https":
            raise UrlRejected(url, "not_https")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise UrlRejected(url, "userinfo")
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            raise UrlRejected(url, "no_host")
        if _is_ip_literal(host):
            raise UrlRejected(url, "ip_literal")
        try:
            port = parts.port
        except ValueError:
            raise UrlRejected(url, "bad_port") from None
        if port not in (None, 443):
            raise UrlRejected(url, "port")
        try:
            idna_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise UrlRejected(url, "bad_host") from None
        if idna_host not in self._hosts:
            raise UrlRejected(url, "host_not_allowed")
        normalized = normalize_url(url)
        path = urlsplit(normalized).path
        if not any(p.search(path) for p in self._include):
            raise UrlRejected(url, "path_not_included")
        if any(p.search(path) for p in self._exclude):
            raise UrlRejected(url, "path_excluded")
        return normalized

    def check_resolved(self, url: str, resolver: Resolver = system_resolver) -> None:
        host = (urlsplit(url).hostname or "").lower()
        try:
            addresses = resolver(host)
        except OSError:
            raise UrlRejected(url, "dns_failed") from None
        if not addresses:
            raise UrlRejected(url, "dns_empty")
        for address in addresses:
            try:
                public = is_public_address(address)
            except ValueError:
                raise UrlRejected(url, "dns_bad_address") from None
            if not public:
                raise UrlRejected(url, "non_public_address")


def filter_urls(policy: UrlPolicy, urls: Iterable[str]) -> tuple[list[str], dict[str, str]]:
    """Split URLs into allowed (normalized, deduplicated, in order) and rejected (url -> reason)."""
    allowed: list[str] = []
    seen: set[str] = set()
    rejected: dict[str, str] = {}
    for url in urls:
        try:
            normalized = policy.check(url)
        except UrlRejected as exc:
            rejected[url] = exc.reason
            continue
        if normalized not in seen:
            seen.add(normalized)
            allowed.append(normalized)
    return allowed, rejected
