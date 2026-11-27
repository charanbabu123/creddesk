"""`uv run python -m app.kb.index [--dry-run | --full [--activate] | --retry-failed]`.

Chunks and embeds active documents into an index generation (see `app/kb/indexer.py`).
- default: incremental update of the active serving generation (0 embeddings when nothing changed)
- `--dry-run`: the same plan with token estimate; no writes, no gateway calls
- `--full`: a new shadow generation; `--activate` makes it the served one in one transaction
- `--purpose experiment --target 200 --overlap 0.1`: an experiment generation (chunk grid)
- `--purpose eval_fixtures`: the eval-only fixture generation (never served)
- `--activate-name NAME`: activate an existing generation (after evaluating it)
Embeddings are charged to a batch budget `kb-index-<time>` (BATCH_TOKEN_BUDGET).
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from datetime import UTC, datetime
from types import FrameType

from app.core.logging import configure_logging
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import get_settings
from app.db.session import db_is_up, get_engine
from app.integrations.embeddings.factory import build_embedder
from app.integrations.llm.budget import BudgetScope
from app.kb.chunker import ChunkParams
from app.kb.config import retrieval_config
from app.kb.indexer import IndexConfigMismatch, Indexer, Mode, activate_generation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Index active KB documents")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--full", action="store_true")
    mode.add_argument("--retry-failed", action="store_true")
    mode.add_argument("--activate-name", default=None)
    parser.add_argument("--activate", action="store_true", help="with --full: serve it now")
    parser.add_argument(
        "--purpose", choices=("serving", "experiment", "eval_fixtures"), default="serving"
    )
    parser.add_argument("--name", default=None, help="generation name (experiments)")
    parser.add_argument("--target", type=int, default=None, help="chunk target tokens")
    parser.add_argument("--overlap", type=float, default=None, help="chunk overlap (0-0.5)")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_scrubber(build_scrubber_from_settings(settings))
    configure_logging("WARNING")
    engine = get_engine(settings.database_url)
    if not db_is_up(engine):
        print("Postgres is not reachable: run `docker compose up -d`", file=sys.stderr)
        return 2
    if args.activate_name:
        activate_generation(engine, args.activate_name)
        print(f"activated {args.activate_name}")
        return 0

    defaults = retrieval_config().chunking
    params = ChunkParams(
        args.target if args.target is not None else defaults.target_tokens,
        args.overlap if args.overlap is not None else defaults.overlap,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    scope = BudgetScope.batch(f"kb-index-{stamp}", settings.batch_token_budget)
    embedder = build_embedder(settings, scope=scope)
    cancel = threading.Event()

    def _stop(_signum: int, _frame: FrameType | None) -> None:
        print("\ncancelling after the current batch...", file=sys.stderr)
        cancel.set()

    signal.signal(signal.SIGINT, _stop)
    try:
        indexer = Indexer(engine, embedder, params, purpose=args.purpose, cancel=cancel)
    except IndexConfigMismatch as exc:
        print(f"refused: {exc} (check EMBEDDINGS_PROVIDER in .env)", file=sys.stderr)
        return 1
    run_mode: Mode = (
        "dry_run" if args.dry_run
        else "full" if args.full
        else "retry_failed" if args.retry_failed
        else "incremental"
    )  # fmt: skip
    try:
        report = indexer.run(run_mode, name=args.name, activate=args.activate)
    except IndexConfigMismatch as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(
        f"{report.mode} {report.purpose} generation={report.generation} "
        f"kb_version={report.kb_version} status={report.status}\n"
        f"  documents: seen={report.docs_seen} unchanged={report.docs_unchanged} "
        f"written={report.docs_written} deactivated={report.docs_deactivated}\n"
        f"  chunks: written={report.chunks_written} to_embed={report.chunks_to_embed} "
        f"embedded={report.chunks_embedded} cache_hits={report.cache_hits} "
        f"estimated_tokens={report.estimated_tokens}\n"
        f"  chunking={params.version} embedding={embedder.config.key} budget={scope.key}"
        + (f"\n  activated {report.generation}" if report.activated else "")
        + (f"\n  failed: {report.failed}" if report.failed else "")
        + (f"\n  error: {report.error}" if report.error else "")
    )
    return 0 if report.status in ("ok", "planned") else 1


if __name__ == "__main__":
    raise SystemExit(main())
