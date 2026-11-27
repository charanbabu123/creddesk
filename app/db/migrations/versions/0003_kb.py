"""Knowledge base (SPEC §6 Knowledge, §9; ADR-007, ADR-008): kb_sources, kb_documents,
kb_index_generations, kb_chunks (vector(1024) + generated tsvector, HNSW + GIN), kb_embedding_cache,
kb_index_runs, kb_query_log. Creates the pgvector extension.

The 1024 dimension was verified against the gateway on 2026-11-26
(`python -m app.integrations.embeddings.probe`, config/embeddings.yaml).

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
DIM = 1024
NOW = sa.text("now()")
EMPTY_JSON = sa.text("'{}'::jsonb")

AUDIENCES = "('external', 'internal')"
SENSITIVITIES = "('public', 'internal', 'restricted')"
TSV = (
    "setweight(to_tsvector('english'::regconfig, coalesce(context_header, '')), 'A') || "
    "setweight(to_tsvector('english'::regconfig, text), 'B') || "
    "setweight(to_tsvector('simple'::regconfig, coalesce(context_header, '') || ' ' || text), 'D')"
)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "kb_sources",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("location", sa.Text(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("sensitivity", sa.Text(), nullable=False),
        sa.Column("approval_status", sa.Text(), nullable=False),
        sa.Column("trust_level", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("config", postgresql.JSONB(), server_default=EMPTY_JSON, nullable=False),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("last_crawled_at", TZ, nullable=True),
        sa.Column("last_success_at", TZ, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("indexing_status", sa.Text(), nullable=True),
        sa.Column("created_at", TZ, server_default=NOW, nullable=False),
        sa.Column("updated_at", TZ, server_default=NOW, nullable=False),
        sa.CheckConstraint(
            "source_type IN ('public_web', 'internal_markdown', 'authored_markdown', "
            "'eval_fixture')",
            name="ck_kb_sources_source_type_valid",
        ),
        sa.CheckConstraint(f"audience IN {AUDIENCES}", name="ck_kb_sources_audience_valid"),
        sa.CheckConstraint(
            f"sensitivity IN {SENSITIVITIES}", name="ck_kb_sources_sensitivity_valid"
        ),
        sa.CheckConstraint(
            "approval_status IN ('approved', 'pending', 'rejected', 'retired')",
            name="ck_kb_sources_approval_valid",
        ),
        sa.CheckConstraint(
            "trust_level IN ('official_public', 'internal_authored', 'synthetic')",
            name="ck_kb_sources_trust_valid",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_kb_sources"),
    )

    op.create_table(
        "kb_documents",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("canonical_ref", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("breadcrumb", sa.Text(), nullable=True),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("sensitivity", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=True),
        sa.Column("raw_hash", sa.Text(), nullable=True),
        sa.Column("raw_path", sa.Text(), nullable=True),
        sa.Column("normalized_md", sa.Text(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("expires_at", TZ, nullable=True),
        sa.Column("superseded_by", sa.UUID(), nullable=True),
        sa.Column("source_updated_at", TZ, nullable=True),
        sa.Column("crawled_at", TZ, nullable=True),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_modified", sa.Text(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("quality", postgresql.JSONB(), server_default=EMPTY_JSON, nullable=False),
        sa.Column("created_at", TZ, server_default=NOW, nullable=False),
        sa.Column("updated_at", TZ, server_default=NOW, nullable=False),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'removed', 'quarantined', 'failed')",
            name="ck_kb_documents_status_valid",
        ),
        sa.CheckConstraint(f"audience IN {AUDIENCES}", name="ck_kb_documents_audience_valid"),
        sa.CheckConstraint(
            f"sensitivity IN {SENSITIVITIES}", name="ck_kb_documents_sensitivity_valid"
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["kb_sources.id"],
            name="fk_kb_documents_source_id_kb_sources",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["superseded_by"],
            ["kb_documents.id"],
            name="fk_kb_documents_superseded_by_kb_documents",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_kb_documents"),
        sa.UniqueConstraint(
            "source_id", "canonical_ref", name="uq_kb_documents_source_id_canonical_ref"
        ),
    )
    op.create_index("ix_kb_documents_status", "kb_documents", ["status"])

    op.create_table(
        "kb_index_generations",
        sa.Column("id", sa.Integer(), sa.Identity(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("embedding_provider", sa.Text(), nullable=False),
        sa.Column("embedding_model", sa.Text(), nullable=False),
        sa.Column("embedding_revision", sa.Text(), nullable=False),
        sa.Column("embedding_dim", sa.Integer(), nullable=False),
        sa.Column("chunking_version", sa.Text(), nullable=False),
        sa.Column("chunk_params", postgresql.JSONB(), nullable=False),
        sa.Column("kb_version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", TZ, server_default=NOW, nullable=False),
        sa.Column("activated_at", TZ, nullable=True),
        sa.Column("retired_at", TZ, nullable=True),
        sa.CheckConstraint(
            "purpose IN ('serving', 'experiment', 'eval_fixtures')",
            name="ck_kb_index_generations_purpose_valid",
        ),
        sa.CheckConstraint(
            "status IN ('building', 'active', 'retired')",
            name="ck_kb_index_generations_status_valid",
        ),
        sa.CheckConstraint(
            f"embedding_dim = {DIM}", name="ck_kb_index_generations_dim_matches_column"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_kb_index_generations"),
        sa.UniqueConstraint("name", name="uq_kb_index_generations_name"),
    )
    op.create_index(
        "uq_kb_index_generations_one_active",
        "kb_index_generations",
        ["purpose"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "kb_chunks",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("generation_id", sa.Integer(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("heading_path", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("section_title", sa.Text(), nullable=True),
        sa.Column("context_header", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("text_hash", sa.Text(), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("sensitivity", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("embedding", VECTOR(DIM), nullable=True),
        sa.Column("embedded_at", TZ, nullable=True),
        sa.Column("tsv", postgresql.TSVECTOR(), sa.Computed(TSV, persisted=True), nullable=False),
        sa.Column("created_at", TZ, server_default=NOW, nullable=False),
        sa.CheckConstraint(f"audience IN {AUDIENCES}", name="ck_kb_chunks_audience_valid"),
        sa.CheckConstraint(
            f"sensitivity IN {SENSITIVITIES}", name="ck_kb_chunks_sensitivity_valid"
        ),
        sa.CheckConstraint("tokens > 0", name="ck_kb_chunks_tokens_positive"),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["kb_index_generations.id"],
            name="fk_kb_chunks_generation_id_kb_index_generations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["kb_documents.id"],
            name="fk_kb_chunks_document_id_kb_documents",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_kb_chunks"),
        sa.UniqueConstraint(
            "generation_id",
            "document_id",
            "chunk_index",
            name="uq_kb_chunks_generation_id_document_id_chunk_index",
        ),
    )
    op.create_index("ix_kb_chunks_document_id", "kb_chunks", ["document_id"])
    op.create_index("ix_kb_chunks_filter", "kb_chunks", ["generation_id", "active", "audience"])
    # pgvector HNSW, cosine distance (`<=>`); defaults m=16, ef_construction=64.
    # https://github.com/pgvector/pgvector/blob/master/README.md#hnsw
    op.create_index(
        "ix_kb_chunks_embedding_hnsw",
        "kb_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index("ix_kb_chunks_tsv", "kb_chunks", ["tsv"], postgresql_using="gin")

    op.create_table(
        "kb_embedding_cache",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("embedding_model", sa.Text(), nullable=False),
        sa.Column("embedding_revision", sa.Text(), nullable=False),
        sa.Column("embedding", VECTOR(DIM), nullable=False),
        sa.Column("created_at", TZ, server_default=NOW, nullable=False),
        sa.PrimaryKeyConstraint("key", name="pk_kb_embedding_cache"),
    )

    op.create_table(
        "kb_index_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("generation_id", sa.Integer(), nullable=True),
        sa.Column("source_id", sa.Text(), nullable=True),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("budget_key", sa.Text(), nullable=True),
        sa.Column("counts", postgresql.JSONB(), server_default=EMPTY_JSON, nullable=False),
        sa.Column("tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", TZ, server_default=NOW, nullable=False),
        sa.Column("finished_at", TZ, nullable=True),
        sa.CheckConstraint(
            "mode IN ('dry_run', 'incremental', 'full', 'retry_failed')",
            name="ck_kb_index_runs_mode_valid",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'ok', 'failed', 'cancelled')",
            name="ck_kb_index_runs_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["kb_index_generations.id"],
            name="fk_kb_index_runs_generation_id_kb_index_generations",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_kb_index_runs"),
    )

    op.create_table(
        "kb_query_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("at", TZ, server_default=NOW, nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("audience", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("query_redacted", sa.Text(), nullable=False),
        sa.Column("query_hash", sa.Text(), nullable=False),
        sa.Column("generation_id", sa.Integer(), nullable=True),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("gate_outcome", sa.Text(), nullable=True),
        sa.Column(
            "top_chunk_ids",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("top_similarity", sa.Double(), nullable=True),
        sa.Column("degraded", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "source IN ('widget', 'ticket', 'eval', 'replay', 'mcp', 'admin', 'cli')",
            name="ck_kb_query_log_source_valid",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_kb_query_log"),
    )
    op.create_index("ix_kb_query_log_at", "kb_query_log", ["at"])


def downgrade() -> None:
    op.drop_table("kb_query_log")
    op.drop_table("kb_index_runs")
    op.drop_table("kb_embedding_cache")
    op.drop_table("kb_chunks")
    op.drop_table("kb_index_generations")
    op.drop_table("kb_documents")
    op.drop_table("kb_sources")
    op.execute("DROP EXTENSION IF EXISTS vector")
