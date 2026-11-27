"""Container healthchecks without curl (SPEC §26).

python docker/healthcheck.py api     # GET http://127.0.0.1:8000/health must return 200
python docker/healthcheck.py worker  # the worker process is alive and Postgres answers
"""

from __future__ import annotations

import sys
import urllib.request
from pathlib import Path


def api() -> int:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=4) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


def _worker_running() -> bool:
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if b"app.queue.worker" in cmdline.read_bytes():
                return True
        except OSError:
            continue
    return False


def worker() -> int:
    if not _worker_running():
        return 1
    # `python docker/healthcheck.py` puts docker/ on sys.path, not the repo root: add it.
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from app.db.session import db_is_up, get_engine

        return 0 if db_is_up(get_engine()) else 1
    except Exception:
        return 1


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "api"
    sys.exit({"api": api, "worker": worker}.get(mode, api)())
