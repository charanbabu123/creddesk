"""Smoke test against a running local stack (SPEC §26):

    uv run python -m app.smoke --base-url http://localhost:8000 [--webhook] [--no-widget] [--public]

Checks health, admin-key enforcement, KB retrieval with citations, every dashboard metrics page,
webhook signature enforcement, one widget conversation ending in an escalation, and the tunnel
path allowlist. `--public` also checks the deployed HTTPS endpoint over the internet
(https://NGROK_DOMAIN): health with HSTS, HEAD for uptime probes, HTTP redirected to HTTPS, every
other path a bare 404, and unsigned webhooks refused. Prints a PASS/FAIL table and exits 1 on any
failure. It never prints secrets: the admin key, webhook secret and tunnel domain are read from
the environment or `.env` and only used in request headers.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

METRIC_PAGES = ("overview", "quality", "support", "deflection", "intel", "cost", "methodology")
WIDGET_QUESTION = "How do I reset my portal password?"


@dataclass
class Result:
    name: str
    ok: bool | None  # None = skipped
    detail: str = ""


@dataclass
class SmokeConfig:
    base_url: str
    admin_key: str = ""
    webhook_secret: str = ""
    tunnel_domain: str = ""
    project_key: str = "CRED"
    webhook: bool = False
    widget: bool = True
    escalate: bool = True
    timeout_s: float = 60.0
    public: bool = False


def parse_sse(lines: Iterator[str]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield (event, data) pairs from server-sent-event lines; data must be JSON."""
    event: str = "message"
    data: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data:
                try:
                    yield event, json.loads("\n".join(data))
                except json.JSONDecodeError:
                    yield event, {"_raw": "\n".join(data)}
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data:
        try:
            yield event, json.loads("\n".join(data))
        except json.JSONDecodeError:
            yield event, {"_raw": "\n".join(data)}


@dataclass
class Smoke:
    config: SmokeConfig
    client: httpx.Client
    results: list[Result] = field(default_factory=list)
    public_transport: httpx.BaseTransport | None = None

    def check(self, name: str, fn: Callable[[], str]) -> None:
        try:
            detail = fn()
            self.results.append(Result(name, True, detail))
        except Skip as skip:
            self.results.append(Result(name, None, str(skip)))
        except AssertionError as exc:
            self.results.append(Result(name, False, str(exc) or "assertion failed"))
        except httpx.HTTPError as exc:
            self.results.append(Result(name, False, f"{type(exc).__name__}"))

    @property
    def admin(self) -> dict[str, str]:
        return {"X-Admin-Key": self.config.admin_key}

    # ------------------------------------------------------------------ checks

    def health(self) -> str:
        r = self.client.get("/health")
        _expect(r.status_code == 200, f"/health returned {r.status_code}")
        body = r.json()
        _expect(body.get("db") == "ok", f"database {body.get('db')}")
        return "api and database up"

    def admin_auth(self) -> str:
        r = self.client.get("/reports/kb-gaps")
        _expect(r.status_code in (401, 403), f"no key gave {r.status_code}, expected 401/403")
        wrong = self.client.get("/reports/kb-gaps", headers={"X-Admin-Key": "wrong-" + "x" * 20})
        _expect(wrong.status_code in (401, 403), f"wrong key gave {wrong.status_code}")
        if not self.config.admin_key:
            raise Skip("ADMIN_API_KEY not available; only the refusal was checked")
        ok = self.client.get("/reports/kb-gaps", headers=self.admin)
        _expect(ok.status_code == 200, f"valid key gave {ok.status_code}")
        return "refuses without/with a wrong key, accepts the admin key"

    def kb_search(self) -> str:
        if not self.config.admin_key:
            raise Skip("needs the admin key")
        r = self.client.post(
            "/admin/kb/search",
            headers=self.admin,
            json={"query": "How do I reset my password?", "role": "practitioner", "k": 5},
        )
        _expect(r.status_code == 200, f"/admin/kb/search returned {r.status_code}")
        body = r.json()
        hits = body.get("hits") or []
        _expect(len(hits) > 0, "no hits")
        _expect(all(h.get("ref") and h.get("title") for h in hits), "hit without a citation ref")
        _expect(
            all(h.get("audience") == "external" for h in hits), "internal chunk for a practitioner"
        )
        return f"{len(hits)} hits, mode={body.get('mode')}, degraded={body.get('degraded')}"

    def metrics_pages(self) -> str:
        if not self.config.admin_key:
            raise Skip("needs the admin key")
        counts = []
        for page in METRIC_PAGES:
            r = self.client.get(f"/metrics/pages/{page}", headers=self.admin)
            _expect(r.status_code == 200, f"/metrics/pages/{page} returned {r.status_code}")
            body = r.json()
            panels = body.get("panels")
            _expect(isinstance(panels, list) and len(panels) > 0, f"{page}: no panels")
            _expect(all(p.get("data_label") for p in panels), f"{page}: a panel has no data label")
            counts.append(f"{page}={len(panels)}")
        return " ".join(counts)

    def dashboard(self) -> str:
        r = self.client.get("/dashboard/")
        _expect(r.status_code == 200 and '<div id="root">' in r.text, "dashboard not served")
        return "SPA served at /dashboard"

    def webhook_signature(self) -> str:
        body = json.dumps({"webhookEvent": "jira:issue_updated", "issue": {"key": "CRED-1"}})
        r = self.client.post(
            "/webhooks/jsm",
            content=body.encode(),
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature": "sha256=" + "0" * 64,
                "X-Atlassian-Webhook-Identifier": f"smoke-bad-{uuid.uuid4().hex[:12]}",
            },
        )
        _expect(r.status_code == 401, f"bad signature gave {r.status_code}, expected 401")
        if not self.config.webhook:
            return "bad signature refused (signed delivery not tested; use --webhook)"
        if not self.config.webhook_secret:
            raise Skip("--webhook given but JSM_WEBHOOK_SECRET is not available")
        # A correctly signed event of a type CredDesk ignores: proves signature acceptance with no
        # job, no JSM call and no side effect.
        signed = json.dumps(
            {
                "webhookEvent": "jira:worklog_updated",
                "timestamp": int(time.time() * 1000),
                "issue": {"key": f"{self.config.project_key}-1"},
            }
        ).encode()
        digest = hmac.new(self.config.webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
        ok = self.client.post(
            "/webhooks/jsm",
            content=signed,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature": f"sha256={digest}",
                "X-Atlassian-Webhook-Identifier": f"smoke-{uuid.uuid4().hex[:12]}",
            },
        )
        _expect(ok.status_code == 202, f"signed event gave {ok.status_code}, expected 202")
        return "bad signature refused; signed delivery accepted (ignored event type)"

    def widget(self) -> str:
        if not self.config.widget:
            raise Skip("--no-widget")
        r = self.client.get("/assist/identities")
        _expect(r.status_code == 200, f"/assist/identities returned {r.status_code}")
        identities = r.json().get("identities") or []
        _expect(len(identities) > 0, "no demo identities")
        s = self.client.post("/assist/sessions", json={"identity_id": identities[0]["id"]})
        _expect(s.status_code in (200, 201), f"session create returned {s.status_code}")
        session = s.json()
        sid, csrf = session["session_id"], session["csrf_token"]

        no_csrf = self.client.post(f"/assist/sessions/{sid}/messages", json={"text": "hi"})
        _expect(no_csrf.status_code in (401, 403), f"missing CSRF gave {no_csrf.status_code}")

        events: list[str] = []
        final: dict[str, Any] = {}
        with self.client.stream(
            "POST",
            f"/assist/sessions/{sid}/messages",
            json={"text": WIDGET_QUESTION},
            headers={"X-CSRF-Token": csrf, "Accept": "text/event-stream"},
        ) as stream:
            _expect(stream.status_code == 200, f"message returned {stream.status_code}")
            for event, data in parse_sse(stream.iter_lines()):
                events.append(event)
                if event in ("answer", "escalated", "error"):
                    final = {"event": event, **data}
                if event == "done":
                    break
        _expect("progress" in events, f"no progress event (got {events})")
        _expect(final.get("event") in ("answer", "escalated"), f"no answer (got {events})")
        if final["event"] == "answer":
            _expect(
                events.index("progress") < events.index("answer"),
                "answer streamed before progress",
            )
        detail = f"events={','.join(dict.fromkeys(events))} kind={final.get('kind', '-')}"
        if final["event"] == "escalated":
            # The widget escalated by itself (e.g. a guardrail failed closed): the ticket exists
            # already, and a second escalation must be refused (409), not duplicated.
            ticket = final.get("ticket_key")
            _expect(bool(ticket), "escalated event carried no ticket key")
            again = self.client.post(
                f"/assist/sessions/{sid}/escalate", json={}, headers={"X-CSRF-Token": csrf}
            )
            _expect(again.status_code == 409, f"second escalation gave {again.status_code}")
            return f"{detail} auto-escalated={ticket} (no duplicate)"
        if not self.config.escalate:
            return detail + " (escalation skipped)"
        e = self.client.post(
            f"/assist/sessions/{sid}/escalate", json={}, headers={"X-CSRF-Token": csrf}
        )
        _expect(e.status_code in (200, 201), f"escalate returned {e.status_code}")
        ticket = e.json().get("ticket_key")
        _expect(bool(ticket), "escalation returned no ticket key")
        return f"{detail} escalated={ticket}"

    def tunnel(self) -> str:
        domain = self.config.tunnel_domain
        if not domain:
            raise Skip("NGROK_DOMAIN not set")
        host = {"Host": domain}
        h = self.client.get("/health", headers=host)
        _expect(h.status_code in (200, 503), f"/health on tunnel host gave {h.status_code}")
        for path in (
            "/dashboard/",
            "/reports/kb-gaps",
            "/metrics/pages/overview",
            "/assist/identities",
        ):
            r = self.client.get(path, headers=host)
            _expect(r.status_code == 404, f"{path} on tunnel host gave {r.status_code}")
        admin = self.client.post("/admin/kb/search", headers=host, json={"query": "x"})
        _expect(admin.status_code == 404, f"/admin on tunnel host gave {admin.status_code}")
        return "only /health and POST /webhooks/jsm reachable on the tunnel host"

    def public(self) -> str:
        if not self.config.public:
            raise Skip("not requested (--public)")
        domain = self.config.tunnel_domain
        if not domain:
            raise Skip("NGROK_DOMAIN not set")
        with httpx.Client(
            base_url=f"https://{domain}",
            timeout=self.config.timeout_s,
            transport=self.public_transport,
        ) as pub:
            h = pub.get("/health")
            _expect(h.status_code == 200, f"public /health gave {h.status_code}")
            _expect(h.json().get("db") == "ok", "public /health reports the database down")
            _expect("strict-transport-security" in h.headers, "public /health has no HSTS header")
            head = pub.head("/health")
            _expect(head.status_code == 200, f"public HEAD /health gave {head.status_code}")
            for path in ("/dashboard/", "/portal", "/docs", "/admin/ops/status"):
                r = pub.get(path)
                _expect(r.status_code == 404, f"public {path} gave {r.status_code}")
            unsigned = pub.post("/webhooks/jsm", content=b"{}")
            _expect(
                unsigned.status_code == 401, f"public unsigned webhook gave {unsigned.status_code}"
            )
            plain = pub.get(f"http://{domain}/health", follow_redirects=False)
            location = plain.headers.get("location", "")
            _expect(
                plain.status_code in (301, 302, 307, 308) and location.startswith("https://"),
                f"plain HTTP gave {plain.status_code} without an https redirect",
            )
        return "HTTPS + HSTS, HEAD ok, HTTP->HTTPS, other paths 404, unsigned webhook 401"

    def run(self) -> list[Result]:
        self.check("health", self.health)
        self.check("admin key enforced", self.admin_auth)
        self.check("kb hybrid search + citations", self.kb_search)
        self.check("metrics pages", self.metrics_pages)
        self.check("dashboard served", self.dashboard)
        self.check("webhook signature", self.webhook_signature)
        self.check("widget answer + escalation", self.widget)
        self.check("tunnel path allowlist", self.tunnel)
        self.check("public https endpoint", self.public)
        return self.results


class Skip(Exception):
    pass


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def render(results: list[Result]) -> str:
    width = max(len(r.name) for r in results)
    lines = [f"{'check'.ljust(width)}  result  detail", "-" * (width + 40)]
    for r in results:
        status = "SKIP" if r.ok is None else "PASS" if r.ok else "FAIL"
        lines.append(f"{r.name.ljust(width)}  {status:<6}  {r.detail}")
    failed = sum(1 for r in results if r.ok is False)
    passed = sum(1 for r in results if r.ok)
    skipped = sum(1 for r in results if r.ok is None)
    lines.append(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    return "\n".join(lines)


def config_from_env(args: argparse.Namespace) -> SmokeConfig:
    """Secrets come from the environment first, then `.env` through Settings; never printed."""
    admin_key = os.environ.get(args.admin_key_env, "")
    webhook_secret = os.environ.get("JSM_WEBHOOK_SECRET", "")
    tunnel = os.environ.get("NGROK_DOMAIN", "")
    project = os.environ.get("JSM_PROJECT_KEY", "")
    try:
        from app.core.settings import Settings
        from app.core.tunnel import tunnel_domain

        settings = Settings()
        admin_key = admin_key or settings.admin_api_key.get_secret_value()
        webhook_secret = webhook_secret or settings.jsm_webhook_secret.get_secret_value()
        tunnel = tunnel or tunnel_domain(settings)
        project = project or settings.jsm_project_key
    except Exception as exc:  # settings unavailable: run the checks that need no secrets
        print(f"note: settings not loaded ({type(exc).__name__}); secret-based checks skip")
    if admin_key == "change-me":
        admin_key = ""
    return SmokeConfig(
        base_url=args.base_url.rstrip("/"),
        admin_key=admin_key,
        webhook_secret=webhook_secret,
        tunnel_domain=tunnel,
        project_key=project or "CRED",
        webhook=args.webhook,
        widget=not args.no_widget,
        escalate=not args.no_escalate,
        timeout_s=args.timeout,
        public=args.public,
    )


def main(argv: list[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk local smoke test")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--admin-key-env", default="ADMIN_API_KEY")
    parser.add_argument("--webhook", action="store_true", help="also send a signed (ignored) event")
    parser.add_argument("--no-widget", action="store_true")
    parser.add_argument("--no-escalate", action="store_true", help="skip the widget escalation")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--public", action="store_true", help="also check https://NGROK_DOMAIN over the internet"
    )
    args = parser.parse_args(argv)
    config = config_from_env(args)
    with httpx.Client(
        base_url=config.base_url, timeout=config.timeout_s, transport=transport
    ) as client:
        results = Smoke(config, client, public_transport=transport).run()
    print(render(results))
    return 1 if any(r.ok is False for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
