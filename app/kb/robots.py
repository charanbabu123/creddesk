"""robots.txt matching per RFC 9309 (https://www.rfc-editor.org/rfc/rfc9309).

The stdlib `urllib.robotparser` in Python 3.12 matches rules as plain prefixes and URL-quotes `*`,
so wildcard rules such as `Disallow: /*?*hs_preview=*` are silently ignored: it fails open
(https://docs.python.org/3/library/urllib.robotparser.html). This matcher implements the parts
CredDesk needs: user-agent groups (product token, case-insensitive, `*` fallback), Allow/Disallow
with `*` and a trailing `$`, longest match wins, Allow wins a tie, and Crawl-delay.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[tuple[bool, str]] = field(default_factory=list)  # (allow, pattern)
    crawl_delay: float | None = None


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.compile(regex + ("$" if anchored else ""))


class RobotsRules:
    def __init__(self, text: str, user_agent: str) -> None:
        self.user_agent = user_agent
        groups: list[_Group] = []
        current: _Group | None = None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if current is None or not last_was_agent:
                    current = _Group()
                    groups.append(current)
                current.agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if current is None:
                continue
            if key in ("allow", "disallow") and value:
                current.rules.append((key == "allow", value))
            elif key == "crawl-delay":
                with contextlib.suppress(ValueError):
                    current.crawl_delay = float(value)
        token = user_agent.split("/", 1)[0].strip().lower()
        specific = [g for g in groups if token and token in g.agents]
        fallback = [g for g in groups if "*" in g.agents]
        chosen = specific or fallback
        self._rules = [
            (allow, pattern, _pattern_regex(pattern)) for g in chosen for allow, pattern in g.rules
        ]
        delays = [g.crawl_delay for g in chosen if g.crawl_delay is not None]
        self.crawl_delay: float | None = max(delays) if delays else None

    def can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        best: tuple[int, bool] | None = None  # (pattern length, allow)
        for allow, pattern, regex in self._rules:
            if regex.match(target):
                length = len(pattern)
                if best is None or length > best[0] or (length == best[0] and allow):
                    best = (length, allow)
        return True if best is None else best[1]
