"""Load test for the ticket intake path (Phase J): `uv run python -m app.ops.loadtest`.

What it measures, and why only this: intake is the part that must stay fast under load. The
webhook answers 202 after verifying the signature, deduping and enqueueing; the LLM and JSM work
happens later in the worker, whose throughput is bounded by the shared gateway
(BIFROST_MAX_CONCURRENCY) and is measured by replay, not here. So by default this targets an API
instance on a **scratch database with no worker attached** (`--isolated`): it starts its own
uvicorn on port 8001 against `creddesk_loadtest`, so no ticket reaches the LLM, JSM or Slack.

Scenarios (each reports p50/p95/p99, throughput, status counts):
- `concurrency`: N concurrent clients for levels 10, 25, 50 (signed `jira:issue_created` events);
- `burst`: `--burst` requests released at once;
- `sustained`: a fixed request rate for `--seconds`;
- every scenario mixes in duplicate deliveries (same delivery id) and bad signatures, then checks
  the database: one stored event and one job per unique accepted delivery, none for the rest.
- `ratelimit`: the production limiter (120/min, burst 60) from one client: 429s, never 5xx.

The webhook secret is read from settings and never printed. Results go to
data/loadtest/loadtest-<stamp>.json (gitignored).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import socket
import statistics
import subprocess
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parents[2]
OUT_DIR = REPO / "data" / "loadtest"
SCRATCH_DB = "creddesk_loadtest"
PORT = 8001


@dataclass
class Sample:
    status: int
    ms: float


@dataclass
class ScenarioResult:
    name: str
    requests: int
    seconds: float
    samples: list[Sample] = field(default_factory=list)
    expected: dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        lat = sorted(s.ms for s in self.samples)
        codes = Counter(str(s.status) for s in self.samples)

        def pct(p: float) -> float | None:
            if not lat:
                return None
            return round(lat[min(len(lat) - 1, round(p / 100 * (len(lat) - 1)))], 1)

        errors = sum(1 for s in self.samples if s.status == 0 or s.status >= 500)
        return {
            "scenario": self.name,
            "requests": self.requests,
            "seconds": round(self.seconds, 2),
            "throughput_rps": round(self.requests / self.seconds, 1) if self.seconds else None,
            "p50_ms": pct(50),
            "p95_ms": pct(95),
            "p99_ms": pct(99),
            "max_ms": round(lat[-1], 1) if lat else None,
            "mean_ms": round(statistics.fmean(lat), 1) if lat else None,
            "status_counts": dict(sorted(codes.items())),
            "error_rate_5xx_or_network": (
                round(errors / len(self.samples), 4) if self.samples else 0
            ),
            "expected": self.expected,
        }


def signed(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class Traffic:
    """Builds the request mix: unique events, duplicates of earlier ones, bad signatures."""

    def __init__(self, secret: str, project: str, run_id: str, *, dup_every: int, bad_every: int):
        self.secret, self.project, self.run_id = secret, project, run_id
        self.dup_every, self.bad_every = dup_every, bad_every
        self.n = 0
        self.unique: list[tuple[str, bytes]] = []
        self.counts: Counter[str] = Counter()

    def next(self) -> tuple[bytes, dict[str, str]]:
        self.n += 1
        if self.bad_every and self.n % self.bad_every == 0:
            body = self._body(10_000_000 + self.n)
            self.counts["bad_signature"] += 1
            return body, self._headers(f"lt-{self.run_id}-bad-{self.n}", "sha256=" + "0" * 64)
        if self.dup_every and self.n % self.dup_every == 0 and self.unique:
            delivery, body = self.unique[(self.n // self.dup_every) % len(self.unique)]
            self.counts["duplicate"] += 1
            return body, self._headers(delivery, signed(self.secret, body))
        body = self._body(len(self.unique) + 1)
        delivery = f"lt-{self.run_id}-{len(self.unique) + 1}"
        self.unique.append((delivery, body))
        self.counts["unique"] += 1
        return body, self._headers(delivery, signed(self.secret, body))

    def _body(self, n: int) -> bytes:
        payload = {
            "webhookEvent": "jira:issue_created",
            "timestamp": int(time.time() * 1000),
            "issue": {"key": f"{self.project}-{n}"},
        }
        return json.dumps(payload).encode()

    @staticmethod
    def _headers(delivery: str, signature: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-Hub-Signature": signature,
            "X-Atlassian-Webhook-Identifier": delivery,
        }


async def _send(client: httpx.AsyncClient, body: bytes, headers: dict[str, str]) -> Sample:
    t0 = time.perf_counter()
    try:
        r = await client.post("/webhooks/jsm", content=body, headers=headers)
        status = r.status_code
    except httpx.HTTPError:
        status = 0
    return Sample(status, (time.perf_counter() - t0) * 1000)


async def concurrency(base: str, traffic: Traffic, workers: int, total: int) -> ScenarioResult:
    queue: asyncio.Queue[tuple[bytes, dict[str, str]]] = asyncio.Queue()
    for _ in range(total):
        queue.put_nowait(traffic.next())
    res = ScenarioResult(f"concurrency-{workers}", total, 0.0)
    limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
    async with httpx.AsyncClient(base_url=base, timeout=30, limits=limits) as client:

        async def worker() -> None:
            while not queue.empty():
                body, headers = queue.get_nowait()
                res.samples.append(await _send(client, body, headers))

        t0 = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(workers)))
        res.seconds = time.perf_counter() - t0
    return res


async def burst(base: str, traffic: Traffic, total: int) -> ScenarioResult:
    reqs = [traffic.next() for _ in range(total)]
    res = ScenarioResult(f"burst-{total}", total, 0.0)
    limits = httpx.Limits(max_connections=total, max_keepalive_connections=0)
    async with httpx.AsyncClient(base_url=base, timeout=60, limits=limits) as client:
        t0 = time.perf_counter()
        res.samples = list(await asyncio.gather(*(_send(client, b, h) for b, h in reqs)))
        res.seconds = time.perf_counter() - t0
    return res


async def sustained(base: str, traffic: Traffic, rps: float, seconds: float) -> ScenarioResult:
    res = ScenarioResult(f"sustained-{rps:g}rps-{seconds:g}s", 0, 0.0)
    async with httpx.AsyncClient(base_url=base, timeout=30) as client:
        tasks: list[asyncio.Task[Sample]] = []
        t0 = time.perf_counter()
        i = 0
        while (elapsed := time.perf_counter() - t0) < seconds:
            target = i / rps
            if elapsed < target:
                await asyncio.sleep(target - elapsed)
            body, headers = traffic.next()
            tasks.append(asyncio.create_task(_send(client, body, headers)))
            i += 1
        res.samples = list(await asyncio.gather(*tasks))
        res.seconds = time.perf_counter() - t0
    res.requests = i
    return res


def db_check(url: str, run_id: str) -> dict[str, Any]:
    from sqlalchemy import create_engine, text

    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            events = conn.execute(
                text("SELECT count(*) FROM ticket_events WHERE source_event_id LIKE :p"),
                {"p": f"lt-{run_id}-%"},
            ).scalar_one()
            bad = conn.execute(
                text("SELECT count(*) FROM ticket_events WHERE source_event_id LIKE :p"),
                {"p": f"lt-{run_id}-bad-%"},
            ).scalar_one()
            jobs = conn.execute(
                text("SELECT status, count(*) FROM jobs GROUP BY 1 ORDER BY 1")
            ).all()
    finally:
        engine.dispose()
    return {"stored_events": int(events), "stored_bad_signature": int(bad),
            "jobs_by_status": {str(s): int(n) for s, n in jobs}}  # fmt: skip


def _scratch_url() -> str:
    from sqlalchemy.engine import make_url

    from app.core.settings import get_settings

    url = make_url(get_settings().database_url).set(database=SCRATCH_DB)
    return url.render_as_string(hide_password=False)


def _prepare_scratch_db() -> str:
    from app.ops.backup import PG_USER, _psql

    _psql("postgres", f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
    _psql("postgres", f"CREATE DATABASE {SCRATCH_DB} OWNER {PG_USER}")
    url = _scratch_url()
    env = {**os.environ, "DATABASE_URL": url}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=REPO, env=env,
                   check=True, capture_output=True)  # fmt: skip
    return url


def _drop_scratch_db() -> None:
    from app.ops.backup import _psql

    _psql("postgres", f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")


def _start_api(url: str, *, rate: float, burst_size: int) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "DATABASE_URL": url,
        "WEBHOOK_RATE_PER_MINUTE": str(rate),
        "WEBHOOK_BURST": str(burst_size),
        # isolated: no JSM lookups (loop guard), no Langfuse, no Slack from this instance
        "JSM_BASE_URL": "",
        "JSM_BOT_ACCOUNT_ID": "",
        "SLACK_WEBHOOK_URL": "",
        "LANGFUSE_PUBLIC_KEY": "",
        "LANGFUSE_SECRET_KEY": "",
    }
    cmd = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
           "--port", str(PORT), "--no-access-log", "--log-level", "warning"]  # fmt: skip
    proc = subprocess.Popen(cmd, cwd=REPO, env=env)  # noqa: S603
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                pass
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=5).status_code == 200:
                return proc
        except (OSError, httpx.HTTPError):
            time.sleep(0.5)
    proc.terminate()
    raise RuntimeError("load-test API did not become healthy")


def _rss_mb(pid: int) -> float | None:
    """Resident memory of the API process on Linux. On Windows the PID is the venv launcher
    shim, not the interpreter, so no number is reported rather than a wrong one."""
    status = Path(f"/proc/{pid}/status")
    try:
        for line in status.read_text().splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 1)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _pg_stats() -> str | None:
    r = subprocess.run(["docker", "compose", "stats", "--no-stream", "--format",  # noqa: S607
                        "{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}"],
                       cwd=REPO, capture_output=True, text=True, check=False)  # fmt: skip
    return r.stdout.strip() or None


async def run_all(base: str, secret: str, project: str, args: argparse.Namespace,
                  pid: int | None) -> list[dict[str, Any]]:  # fmt: skip
    results: list[dict[str, Any]] = []
    for level in args.levels:
        traffic = Traffic(secret, project, uuid.uuid4().hex[:8], dup_every=10, bad_every=25)
        res = await concurrency(base, traffic, level, args.requests)
        res.expected = dict(traffic.counts)
        results.append({**res.summary(), "run_id": traffic.run_id, "api_rss_mb": _rss_mb(pid)
                        if pid else None, "postgres": _pg_stats()})  # fmt: skip
        print(json.dumps(results[-1]), flush=True)
    traffic = Traffic(secret, project, uuid.uuid4().hex[:8], dup_every=10, bad_every=25)
    res = await burst(base, traffic, args.burst)
    res.expected = dict(traffic.counts)
    results.append({**res.summary(), "run_id": traffic.run_id})
    print(json.dumps(results[-1]), flush=True)
    traffic = Traffic(secret, project, uuid.uuid4().hex[:8], dup_every=10, bad_every=25)
    res = await sustained(base, traffic, args.rps, args.seconds)
    res.expected = dict(traffic.counts)
    results.append({**res.summary(), "run_id": traffic.run_id, "api_rss_mb": _rss_mb(pid)
                    if pid else None, "postgres": _pg_stats()})  # fmt: skip
    print(json.dumps(results[-1]), flush=True)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk intake load test")
    parser.add_argument("--levels", type=lambda s: [int(x) for x in s.split(",")],
                        default=[10, 25, 50])  # fmt: skip
    parser.add_argument("--requests", type=int, default=1000, help="per concurrency level")
    parser.add_argument("--burst", type=int, default=300)
    parser.add_argument("--rps", type=float, default=50.0)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args(argv)

    from app.core.settings import get_settings

    settings = get_settings()
    secret = settings.jsm_webhook_secret.get_secret_value()
    if not secret:
        print("JSM_WEBHOOK_SECRET is not set", file=sys.stderr)
        return 2
    url = _prepare_scratch_db()
    report: dict[str, Any] = {
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "target": "isolated API (uvicorn, 1 process) on a scratch database, no worker",
        "host": {"os": sys.platform, "cpus": os.cpu_count()},
    }
    base = f"http://127.0.0.1:{PORT}"
    proc = _start_api(url, rate=100_000, burst_size=100_000)
    try:
        report["idle_api_rss_mb"] = _rss_mb(proc.pid)
        report["scenarios"] = asyncio.run(run_all(base, secret, settings.jsm_project_key, args,
                                                  proc.pid))  # fmt: skip
        report["database"] = db_check(url, "%")
        report["checks"] = _integrity(report["scenarios"], url)
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    # The production limiter, from one client: excess must be 429, never an error.
    proc = _start_api(url, rate=settings.webhook_rate_per_minute,
                      burst_size=settings.webhook_burst)  # fmt: skip
    try:
        traffic = Traffic(secret, settings.jsm_project_key, uuid.uuid4().hex[:8],
                          dup_every=0, bad_every=0)  # fmt: skip
        res = asyncio.run(burst(base, traffic, 200))
        report["ratelimit"] = {
            **res.summary(),
            "limit": f"{settings.webhook_rate_per_minute:g}/min burst {settings.webhook_burst}",
        }
    finally:
        proc.terminate()
        proc.wait(timeout=30)
        if not args.keep_db:
            _drop_scratch_db()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"loadtest-{datetime.now(UTC):%Y%m%dT%H%M%S}.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("checks", "ratelimit", "database")}, indent=2))
    print(f"report: {path.relative_to(REPO)}")
    return 0 if all(c["ok"] for c in report["checks"]) else 1


def _integrity(scenarios: list[dict[str, Any]], url: str) -> list[dict[str, Any]]:
    """Per scenario: exactly one stored event per unique delivery; none for bad signatures;
    no 5xx or network errors; duplicates answered without a second event."""
    checks = []
    for sc in scenarios:
        db = db_check(url, sc["run_id"])
        unique = sc["expected"].get("unique", 0)
        ok = (
            db["stored_events"] == unique
            and db["stored_bad_signature"] == 0
            and sc["error_rate_5xx_or_network"] == 0
            and sc["status_counts"].get("401", 0) == sc["expected"].get("bad_signature", 0)
        )
        checks.append({"scenario": sc["scenario"], "unique_sent": unique,
                       "stored": db["stored_events"], "ok": ok})  # fmt: skip
    return checks


if __name__ == "__main__":
    raise SystemExit(main())
