"""No-hostname check: unit cases plus the repository scan (the pytest twin of the CLI)."""

from __future__ import annotations

from app.checks.no_hostname import (
    REPO_ROOT,
    AllowList,
    configured_gateway_host,
    hosts_in_line,
    scan,
    scan_text,
)

ALLOW = AllowList(
    exact=frozenset({"localhost", "127.0.0.1"}), suffixes=("example.com", "github.com")
)


def test_hosts_are_extracted_from_urls() -> None:
    line = (
        "see https://docs.github.com/x and postgresql+psycopg://u:p@localhost:5432/db "
        "or http://[::1]:8000/ and https://{host}/v1"
    )
    assert hosts_in_line(line) == ["docs.github.com", "localhost", "::1"]


# Built at runtime so this file doesn't trip the repository scan below.
SECRET_HOST = "secret-gpu.corp" + ".internal"
PRIVATE_IP = "10.1.2" + ".3"


def test_unlisted_hosts_and_ips_are_reported_masked() -> None:
    text = f"ok https://api.example.com\nbad https://{SECRET_HOST}/v1\nip {PRIVATE_IP} here\n"
    findings = scan_text("f.py", text, ALLOW, gateway_host=None)
    assert [(f.line, f.kind) for f in findings] == [(2, "unlisted_host"), (3, "unlisted_ip")]
    assert all(SECRET_HOST not in str(f) and PRIVATE_IP not in str(f) for f in findings)


def test_gateway_host_is_found_anywhere_case_insensitive() -> None:
    text = "# the box is GPU-BOX.lab.example.com, see docs\n"
    findings = scan_text("README.md", text, ALLOW, gateway_host="gpu-box.lab.example.com")
    assert [(f.line, f.kind) for f in findings] == [(1, "gateway_host")]
    assert "lab.example" not in str(findings[0])


def test_versions_in_lockfiles_are_not_ips() -> None:
    line = f'version = "{"1.2.3" + ".4"}"\n'
    assert scan_text("uv.lock", line, ALLOW, None) == []
    assert scan_text("x.py", line, ALLOW, None)


def test_repository_has_no_gateway_host_or_unlisted_host() -> None:
    findings, scanned = scan(REPO_ROOT, AllowList.load(), configured_gateway_host())
    assert scanned > 0
    assert findings == [], "\n".join(str(f) for f in findings)
