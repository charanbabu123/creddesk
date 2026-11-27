"""The smoke runner against a fake stack (httpx MockTransport): no network, no real secrets."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable

import httpx
import pytest

from app import smoke
from app.smoke import Smoke, SmokeConfig, parse_sse, render

ADMIN = "a" * 24
SECRET = "webhook-secret-for-tests"
DOMAIN = "tunnel.example.test"

SSE_OK = (
    'event: progress\ndata: {"stage": "searching"}\n\n'
    'event: progress\ndata: {"stage": "checking"}\n\n'
    'event: answer\ndata: {"message_id": 1, "text": "Use Forgot password.", '
    '"citations": [{"title": "Portal access", "url": "kb_authored/portal_access.md"}], '
    '"kind": "answer"}\n\n'
    "event: done\ndata: {}\n\n"
)


def fake_stack(
    *, leak_internal: bool = False, tunnel_open: bool = False, sse: str = SSE_OK
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        on_tunnel = request.headers.get("host", "").split(":")[0] == DOMAIN
        if (
            on_tunnel
            and not tunnel_open
            and (method, path)
            not in {
                ("GET", "/health"),
                ("POST", "/webhooks/jsm"),
            }
        ):
            return httpx.Response(404)
        admin_ok = request.headers.get("x-admin-key") == ADMIN
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "db": "ok"})
        if path.startswith(("/reports", "/metrics", "/admin")) and not admin_ok:
            return httpx.Response(401, json={"detail": "admin key required"})
        if path == "/reports/kb-gaps":
            return httpx.Response(200, json={"counts": {}})
        if path == "/admin/kb/search":
            audience = "internal" if leak_internal else "external"
            hit = {"ref": "kb_authored/portal_access.md", "title": "Portal", "audience": audience}
            return httpx.Response(200, json={"hits": [hit], "mode": "hybrid", "degraded": None})
        if path.startswith("/metrics/pages/"):
            panel = {"id": "p", "title": "P", "kind": "text", "data_label": "simulated"}
            return httpx.Response(200, json={"page": path.rsplit("/", 1)[1], "panels": [panel]})
        if path == "/dashboard/":
            return httpx.Response(200, text='<html><div id="root"></div></html>')
        if path == "/webhooks/jsm":
            sig = request.headers.get("x-hub-signature", "")
            expected = (
                "sha256=" + hmac.new(SECRET.encode(), request.content, hashlib.sha256).hexdigest()
            )
            if sig != expected:
                return httpx.Response(401, json={"outcome": "invalid_signature"})
            return httpx.Response(202, json={"outcome": "ignored"})
        if path == "/assist/identities":
            return httpx.Response(
                200,
                json={
                    "identities": [
                        {"id": "demo-1", "display_name": "Dr. A", "persona": "practitioner"}
                    ]
                },
            )
        if path == "/assist/sessions":
            return httpx.Response(
                201,
                json={
                    "session_id": "s1",
                    "csrf_token": "tok",
                    "display_name": "Dr. A",
                    "persona": "practitioner",
                },
            )
        if path.startswith("/assist/sessions/s1/"):
            if request.headers.get("x-csrf-token") != "tok":
                return httpx.Response(403)
            if path.endswith("/messages"):
                return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
            if path.endswith("/escalate"):
                return httpx.Response(200, json={"ticket_key": "CRED-42"})
        return httpx.Response(404)

    return handler


def run(
    handler: Callable[[httpx.Request], httpx.Response], **cfg: object
) -> dict[str, bool | None]:
    config = SmokeConfig(
        base_url="http://localhost:8000",
        admin_key=ADMIN,
        webhook_secret=SECRET,
        tunnel_domain=DOMAIN,
        webhook=True,
    )
    for key, value in cfg.items():
        setattr(config, key, value)
    with httpx.Client(base_url=config.base_url, transport=httpx.MockTransport(handler)) as client:
        results = Smoke(config, client).run()
    return {r.name: r.ok for r in results}


def test_all_checks_pass_on_a_healthy_stack() -> None:
    results = run(fake_stack())
    assert results.pop("public https endpoint") is None  # opt-in (--public)
    assert all(results.values()), results


def public_edge(
    *, hsts: bool = True, redirect: bool = True, open_paths: bool = False
) -> Callable[[httpx.Request], httpx.Response]:
    """The deployed HTTPS edge: TLS at the tunnel, the API's guard behind it."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == DOMAIN and request.url.scheme == "http":
            if redirect:
                return httpx.Response(307, headers={"location": f"https://{DOMAIN}/health"})
            return httpx.Response(200, json={"status": "ok", "db": "ok"})
        headers = {"strict-transport-security": "max-age=31536000"} if hsts else {}
        path, method = request.url.path, request.method
        if (method, path) in {("GET", "/health"), ("HEAD", "/health")}:
            return httpx.Response(200, json={"status": "ok", "db": "ok"}, headers=headers)
        if (method, path) == ("POST", "/webhooks/jsm"):
            return httpx.Response(401, json={"status": "invalid_signature"}, headers=headers)
        if open_paths:
            return httpx.Response(200, text="<html></html>", headers=headers)
        return httpx.Response(404, headers=headers)

    return handler


def run_public(edge: Callable[[httpx.Request], httpx.Response]) -> bool | None:
    config = SmokeConfig(base_url="http://localhost:8000", tunnel_domain=DOMAIN, public=True)
    transport = httpx.MockTransport(edge)
    with httpx.Client(base_url=config.base_url, transport=transport) as client:
        smoke_run = Smoke(config, client, public_transport=transport)
        smoke_run.check("public", smoke_run.public)
    return smoke_run.results[0].ok


def test_public_endpoint_passes_on_a_hardened_edge() -> None:
    assert run_public(public_edge()) is True


@pytest.mark.parametrize(
    "edge", [{"hsts": False}, {"redirect": False}, {"open_paths": True}], ids=str
)
def test_public_endpoint_fails_when_hardening_is_missing(edge: dict[str, bool]) -> None:
    assert run_public(public_edge(**edge)) is False


def test_internal_chunk_for_practitioner_fails() -> None:
    assert run(fake_stack(leak_internal=True))["kb hybrid search + citations"] is False


def test_open_tunnel_fails() -> None:
    assert run(fake_stack(tunnel_open=True))["tunnel path allowlist"] is False


def test_answer_before_progress_fails() -> None:
    sse = (
        'event: answer\ndata: {"message_id": 1, "text": "x", "citations": [], "kind": "answer"}'
        "\n\nevent: done\ndata: {}\n\n"
    )
    assert run(fake_stack(sse=sse))["widget answer + escalation"] is False


def test_missing_secrets_skip_instead_of_fail() -> None:
    results = run(fake_stack(), admin_key="", webhook_secret="", tunnel_domain="")
    assert results["admin key enforced"] is None
    assert results["metrics pages"] is None
    assert results["webhook signature"] is None
    assert results["tunnel path allowlist"] is None
    assert results["health"] is True


def test_parse_sse_handles_comments_and_crlf() -> None:
    lines = [
        ": keep-alive",
        "event: progress\r",
        'data: {"stage": "x"}',
        "",
        "event: done",
        "data: {}",
        "",
    ]
    assert list(parse_sse(iter(lines))) == [("progress", {"stage": "x"}), ("done", {})]


def test_main_exit_code_and_no_secret_in_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def cfg(args: object) -> SmokeConfig:
        return SmokeConfig(
            base_url="http://localhost:8000",
            admin_key=ADMIN,
            webhook_secret=SECRET,
            tunnel_domain=DOMAIN,
            webhook=True,
        )

    monkeypatch.setattr(smoke, "config_from_env", cfg)
    assert smoke.main([], transport=httpx.MockTransport(fake_stack())) == 0
    out = capsys.readouterr().out
    assert ADMIN not in out
    assert SECRET not in out
    assert smoke.main([], transport=httpx.MockTransport(fake_stack(tunnel_open=True))) == 1


def test_render_counts() -> None:
    text = render([smoke.Result("a", True), smoke.Result("b", False, "x"), smoke.Result("c", None)])
    assert "1 passed, 1 failed, 1 skipped" in text
    assert json.dumps("x")  # keep json import meaningful for fixtures
