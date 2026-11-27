"""`uv run python -m app.kb.search "question" [--role practitioner] [--mode hybrid] [--explain]`.

Runs one retrieval against the active serving generation and prints the ranked chunks with their
provenance (vector rank and similarity, keyword rank and score, RRF score). Roles are the
server-side access contexts (public, practitioner, provider_admin, agent, admin); external roles
never see internal content. The query is logged redacted in kb_query_log (source "cli").
"""

from __future__ import annotations

import argparse
import sys
import textwrap

from app.core.logging import configure_logging
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import get_settings
from app.db.session import db_is_up, get_engine
from app.integrations.embeddings.factory import build_embedder
from app.kb.health import check_kb_health
from app.kb.retriever import AccessContext, Retriever


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Search the knowledge base")
    parser.add_argument("query")
    parser.add_argument(
        "--role",
        choices=("public", "practitioner", "provider_admin", "agent", "admin"),
        default="practitioner",
    )
    parser.add_argument("--mode", choices=("hybrid", "vector", "keyword"), default=None)
    parser.add_argument("-k", type=int, default=None)
    parser.add_argument("--explain", action="store_true", help="show provenance and full text")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_scrubber(build_scrubber_from_settings(settings))
    configure_logging("WARNING")
    engine = get_engine(settings.database_url)
    if not db_is_up(engine):
        print("Postgres is not reachable: run `docker compose up -d`", file=sys.stderr)
        return 2
    health = check_kb_health(engine, settings)
    for problem in health.problems:
        print(f"warning: {problem}", file=sys.stderr)
    embedder = build_embedder(settings) if health.vector_enabled else None
    retriever = Retriever(engine, embedder, vector_enabled=health.vector_enabled)
    result = retriever.search(
        args.query, AccessContext.for_role(args.role), mode=args.mode, top_k=args.k, source="cli"
    )
    q = result.query
    print(
        f"mode={result.mode} role={args.role} generation={result.generation_id} "
        f"kb_version={result.kb_version} degraded={result.degraded_reason or False} "
        f"timings_ms={result.timings_ms}"
    )
    print(
        f"query (redacted)={q.text!r} identifiers={q.identifiers} "
        f"live_data={q.live_signals or False} injection={sorted(q.injection.categories) or False}"
    )
    for i, hit in enumerate(result.hits, 1):
        sim = "-" if hit.similarity is None else f"{hit.similarity:.3f}"
        print(
            f"\n{i}. {hit.title}  [{hit.audience}, {hit.source_id}]  sim={sim} "
            f"v#{hit.vector_rank or '-'} k#{hit.keyword_rank or '-'} rrf={hit.rrf_score:.4f}"
        )
        print(f"   {hit.ref}  \u203a {' \u203a '.join(hit.heading_path[1:]) or '(intro)'}")
        body = hit.text if args.explain else hit.text[:240]
        print(textwrap.indent(textwrap.fill(body, 96), "   "))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
