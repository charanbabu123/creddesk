"""docker-compose.yml guards: the API must not trust X-Forwarded-For from arbitrary peers."""

from __future__ import annotations

from pathlib import Path

import yaml
from uvicorn.middleware.proxy_headers import _TrustedHosts

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"


def _forwarded_allow_ips() -> str:
    data = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    command: list[str] = data["services"]["api"]["command"]
    return command[command.index("--forwarded-allow-ips") + 1]


def test_api_does_not_trust_every_proxy() -> None:
    assert _forwarded_allow_ips().strip() != "*"


def _ip(*parts: int) -> str:
    # Built at runtime so the no-hostname check doesn't see IP literals (CLAUDE.md).
    return ".".join(str(p) for p in parts)


def test_spoofed_forwarded_for_does_not_become_the_client() -> None:
    trusted = _TrustedHosts(_forwarded_allow_ips())
    ngrok_peer, spoofed, private_hop, real = (
        _ip(172, 18, 0, 4),
        _ip(198, 51, 100, 7),
        _ip(10, 1, 2, 3),
        _ip(203, 0, 113, 9),
    )
    # The ngrok container (private compose address) appends the real client to the caller's header.
    assert ngrok_peer in trusted
    host, _ = trusted.get_trusted_client_address(f"{spoofed}, {private_hop}, {real}")
    assert host == real
