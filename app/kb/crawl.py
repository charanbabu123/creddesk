"""`uv run python -m app.kb.crawl --source <id> [--limit N] [--dry-run]` (or --all, --sync-only).

Syncs `config/kb_sources.yaml` into `kb_sources`, then ingests the chosen approved sources into
`kb_documents`. No embeddings are made here (that is `python -m app.kb.index`). Prints one line per
document and writes the full report to `data/kb/reports/crawl-<source>-<time>.json`.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from app.core.logging import configure_logging
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import get_settings
from app.db.session import db_is_up, get_engine
from app.kb.ingest import DATA_DIR, IngestReport, ingest
from app.kb.sources import load_sources, sync_sources


def _print(report: IngestReport) -> None:
    mode = "DRY RUN " if report.dry_run else ""
    print(
        f"\n{mode}{report.source_id}: discovered={report.discovered} complete={report.complete} "
        f"requests={report.requests} counts={report.counts()}"
    )
    for entry in report.entries:
        flags = {k: v for k, v in entry.flags.items() if k != "words"}
        words = "" if entry.words is None else f" words={entry.words}"
        reason = f" ({entry.reason})" if entry.reason else ""
        print(f"  {entry.action:<12} {entry.ref}{words}{reason} {flags or ''}".rstrip())
    if report.rejected:
        print(f"  rejected by policy: {len(report.rejected)}")
        for url, why in sorted(report.rejected.items()):
            print(f"    {why:<18} {url}")
    if report.robots_disallowed:
        print(f"  disallowed by robots.txt: {len(report.robots_disallowed)}")
    if report.boilerplate_removed:
        print(f"  boilerplate paragraphs removed: {len(report.boilerplate_removed)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest approved knowledge sources")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--source", help="source id from config/kb_sources.yaml")
    target.add_argument("--all", action="store_true", help="every approved, active source")
    target.add_argument("--sync-only", action="store_true", help="only sync the source table")
    parser.add_argument("--limit", type=int, default=None, help="max pages for web sources")
    parser.add_argument("--dry-run", action="store_true", help="discover only; write nothing")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_scrubber(build_scrubber_from_settings(settings))
    configure_logging("WARNING")
    engine = get_engine(settings.database_url)
    if not db_is_up(engine):
        print("Postgres is not reachable: run `docker compose up -d`", file=sys.stderr)
        return 2
    sources = load_sources()
    actions = sync_sources(engine, sources)
    print("sources: " + ", ".join(f"{k}={v}" for k, v in sorted(actions.items())))
    if args.sync_only:
        return 0

    chosen = [s for s in sources.sources if s.servable] if args.all else [sources.get(args.source)]
    status = 0
    for source in chosen:
        if not source.usable:
            print(
                f"{source.id}: skipped (approval_status={source.approval_status}, "
                f"active={source.active})"
            )
            status = 1
            continue
        report = ingest(
            None if args.dry_run else engine, source, limit=args.limit, dry_run=args.dry_run
        )
        _print(report)
        reports = DATA_DIR / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        path = reports / f"crawl-{source.id}-{stamp}.json"
        path.write_text(report.to_json(), encoding="utf-8")
        print(f"  report: {path.relative_to(DATA_DIR.parents[1]).as_posix()}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
