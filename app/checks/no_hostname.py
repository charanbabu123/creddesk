"""No-hostname check (CLAUDE.md rule 18): `python -m app.checks.no_hostname`.

Scans tracked and untracked-but-not-ignored files:
(a) always (works in CI without secrets): every URL host and IPv4 literal must be on the
    allowlist in `config/allowed_hosts.yaml`;
(b) locally, when BIFROST_BASE_URL is set: the gateway host must not appear anywhere (exact,
    case-insensitive substring match).
Findings are reported as file:line with the host masked. Exit code 1 if anything is found.
"""

from __future__ import annotations

import argparse
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST_PATH = REPO_ROOT / "config" / "allowed_hosts.yaml"
MAX_FILE_BYTES = 5_000_000

_URL_HOST = re.compile(
    r"\b[a-zA-Z][a-zA-Z0-9+.-]*://"  # scheme
    r"(?:[^\s/@'\"<>`]*@)?"  # optional userinfo
    r"(\[[0-9a-fA-F:.]+\]|[^\s/:'\"<>\[\](){}?#,`|\\]+)"  # host
)
_IPV4 = re.compile(
    r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\w.])"
)
_VALID_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*[a-z0-9-]+$")
# Lockfiles are full of package versions that look like IPv4 literals; their URLs are still checked.
_SKIP_IPV4_FILES = frozenset({"uv.lock", "package-lock.json"})


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: Literal["unlisted_host", "unlisted_ip", "gateway_host"]
    masked: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.kind} {self.masked}"


@dataclass(frozen=True)
class AllowList:
    exact: frozenset[str]
    suffixes: tuple[str, ...]

    @classmethod
    def load(cls, path: Path = ALLOWLIST_PATH) -> AllowList:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(
            exact=frozenset(str(h).lower() for h in data.get("exact") or []),
            suffixes=tuple(str(s).lower().lstrip(".") for s in data.get("suffixes") or []),
        )

    def allows(self, host: str) -> bool:
        host = host.lower().rstrip(".")
        if host in self.exact:
            return True
        return any(host == s or host.endswith("." + s) for s in self.suffixes)


def mask(host: str) -> str:
    return f"{host[:2]}***({len(host)} chars)"


def repo_files(root: Path) -> list[Path]:
    """Tracked + untracked files that aren't gitignored."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],  # noqa: S607
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout
    names = sorted({n for n in out.decode("utf-8").split("\0") if n})
    return [root / name for name in names if (root / name).is_file()]


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None  # binary
    return data.decode("utf-8", errors="replace")


def hosts_in_line(line: str) -> list[str]:
    hosts = []
    for match in _URL_HOST.finditer(line):
        host = match.group(1).lower().rstrip(".")
        if host.startswith("["):
            hosts.append(host.strip("[]"))
        elif _VALID_HOST.match(host):
            hosts.append(host)
    return hosts


def scan_text(
    rel_path: str, text: str, allow: AllowList, gateway_host: str | None
) -> list[Finding]:
    findings: list[Finding] = []
    check_ipv4 = Path(rel_path).name not in _SKIP_IPV4_FILES
    gateway = gateway_host.lower() if gateway_host else None
    for number, line in enumerate(text.splitlines(), start=1):
        lowered = line.lower()
        if gateway and gateway in lowered:
            findings.append(Finding(rel_path, number, "gateway_host", mask(gateway)))
            continue
        for host in hosts_in_line(line):
            if not allow.allows(host):
                findings.append(Finding(rel_path, number, "unlisted_host", mask(host)))
        if check_ipv4:
            for match in _IPV4.finditer(line):
                if not allow.allows(match.group(0)):
                    findings.append(Finding(rel_path, number, "unlisted_ip", mask(match.group(0))))
    return findings


def scan(root: Path, allow: AllowList, gateway_host: str | None) -> tuple[list[Finding], int]:
    findings: list[Finding] = []
    files = repo_files(root)
    for path in files:
        text = _read_text(path)
        if text is None:
            continue
        findings.extend(scan_text(path.relative_to(root).as_posix(), text, allow, gateway_host))
    return findings, len(files)


def configured_gateway_host() -> str | None:
    from app.core.settings import Settings

    host = Settings().gateway_host
    return host or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail if a non-allowlisted host is committed")
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    gateway = configured_gateway_host()
    findings, count = scan(args.root, AllowList.load(), gateway)
    for finding in findings:
        print(finding)
    mode = "on" if gateway else "off (BIFROST_BASE_URL not set)"
    if findings:
        print(f"no-hostname check FAILED: {len(findings)} finding(s) in {count} files")
        return 1
    print(f"no-hostname check passed: {count} files scanned; gateway exact match {mode}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
