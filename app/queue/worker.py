"""Queue worker: `python -m app.queue.worker [--once]`. Stops gracefully on SIGINT/SIGTERM."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import timedelta
from types import FrameType

from sqlalchemy import Engine

from app.core.logging import configure_logging, log_context
from app.queue.queue import Job, claim, complete, default_backoff, fail, reap_stale
from app.queue.registry import HANDLERS, Handler

log = logging.getLogger("app.queue.worker")  # stable name even when run with -m


class Worker:
    def __init__(
        self,
        engine: Engine,
        handlers: Mapping[str, Handler] | None = None,
        *,
        worker_id: str | None = None,
        poll_interval_s: float = 1.0,
        visibility_timeout: timedelta = timedelta(minutes=10),
        reap_every_s: float = 30.0,
        backoff: Callable[[int], float] = default_backoff,
    ) -> None:
        self.engine = engine
        self.handlers = handlers if handlers is not None else HANDLERS
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.poll_interval_s = poll_interval_s
        self.visibility_timeout = visibility_timeout
        self.reap_every_s = reap_every_s
        self.backoff = backoff
        self.stop_event = threading.Event()
        self._last_reap = 0.0

    def run_once(self) -> bool:
        """Claim and process at most one job. Returns True if a job was processed."""
        self._maybe_reap()
        job = claim(self.engine, self.worker_id)
        if job is None:
            return False
        self._process(job)
        return True

    def run(self) -> None:
        log.info("worker started", extra={"worker_id": self.worker_id})
        while not self.stop_event.is_set():
            try:
                processed = self.run_once()
            except Exception:
                log.exception("worker loop error")
                processed = False
            if not processed:
                self.stop_event.wait(self.poll_interval_s)
        log.info("worker stopped", extra={"worker_id": self.worker_id})

    def drain(self) -> int:
        """Process jobs until none is due; returns the count (used by tests and --once)."""
        count = 0
        while not self.stop_event.is_set() and self.run_once():
            count += 1
        return count

    def stop(self) -> None:
        self.stop_event.set()

    def _process(self, job: Job) -> None:
        with log_context(job_id=job.id, job_kind=job.kind):
            handler = self.handlers.get(job.kind)
            started = time.monotonic()
            try:
                if handler is None:
                    raise LookupError(f"no handler registered for job kind {job.kind!r}")
                handler(job)
            except Exception as exc:
                status = fail(
                    self.engine,
                    job,
                    self.worker_id,
                    f"{type(exc).__name__}: {exc}",
                    backoff=self.backoff,
                )
                log.warning(
                    "job failed",
                    extra={"attempt": job.attempts, "next_status": status},
                    exc_info=status == "dead",
                )
                return
            complete(self.engine, job, self.worker_id)
            log.info(
                "job done",
                extra={"attempt": job.attempts, "ms": int((time.monotonic() - started) * 1000)},
            )

    def _maybe_reap(self) -> None:
        now = time.monotonic()
        if now - self._last_reap >= self.reap_every_s:
            self._last_reap = now
            reap_stale(self.engine, self.visibility_timeout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk job worker")
    parser.add_argument("--once", action="store_true", help="process due jobs, then exit")
    parser.add_argument("--poll-interval", type=float, default=1.0)
    args = parser.parse_args(argv)

    configure_logging()
    # Job handlers register themselves on import (app/queue/registry.py).
    import app.analytics.sla_monitor
    import app.ops.monitor
    import app.queue.handlers  # noqa: F401  (jsm_event, resolution_suggest)
    from app.db.session import get_engine

    worker = Worker(get_engine(), poll_interval_s=args.poll_interval)

    def _stop(signum: int, _frame: FrameType | None) -> None:
        log.info("stop signal received", extra={"signal": signum})
        worker.stop()

    signal.signal(signal.SIGINT, _stop)
    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, _stop)

    if args.once:
        processed = worker.drain()
        log.info("worker --once finished", extra={"processed": processed})
    else:
        worker.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
