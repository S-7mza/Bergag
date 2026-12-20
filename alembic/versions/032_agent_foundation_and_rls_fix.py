"""Add Slice 1 agent foundation tables and backfill FORCE RLS on ai_analysis_runs,
offer_evidence_documents, and ai_runtime_config.

Revision ID: 032_agent_foundation_and_rls_fix
Revises: 031_ai_v3_evidence
Create Date: 2026-12-20
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "032_agent_foundation_and_rls_fix"
down_revision: Union[str, None] = "031_ai_v3_evidence"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Existing tables from migrations 030/031 missing RLS + new Slice 1 tenant-owned tables
TENANT_RLS_TABLES = (
    "ai_analysis_runs",
    "offer_evidence_documents",
    "agent_threads",
    "agent_messages",
    "agent_citations",
    "agent_feedback",
    "agent_knowledge_gaps",
    "agent_injection_events",
)

# Shared tables readable by all authenticated tenants, writable only by platform admin
SHARED_ADMIN_WRITE_TABLES = (
    "ai_runtime_config",
    "legal_chunks",
)


def _apply_tenant_rls_policy(table_name: str) -> None:
    policy_name = f"tenant_isolation_{table_name}"
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY;")
    op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {table_name};")
    op.execute(
        f"""
        CREATE POLICY {policy_name} ON {table_name}
        FOR ALL
        USING (
            current_setting('app.is_platform_admin', true) = 'true'
            OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
        )
        WITH CHECK (
            current_setting('app.is_platform_admin', true) = 'true'
            OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
        );
        """
    )


def _apply_shared_admin_write_policy(table_name: str) -> None:
    read_policy = f"shared_read_{table_name}"
    write_policy = f"platform_admin_write_{table_name}"
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY;")
    op.execute(f"DROP POLICY IF EXISTS {read_policy} ON {table_name};")
    op.execute(f"DROP POLICY IF EXISTS {write_policy} ON {table_name};")
    op.execute(f"CREATE POLICY {read_policy} ON {table_name} FOR SELECT USING (true);")
    op.execute(
        f"""
        CREATE POLICY {write_policy} ON {table_name}
        FOR ALL
        USING (current_setting('app.is_platform_admin', true) = 'true')
        WITH CHECK (current_setting('app.is_platform_admin', true) = 'true');
        """
    )


def _create_index_safe(name: str, table_name: str, columns: list[str], is_pg: bool) -> None:
    if is_pg:
        cols = ", ".join(columns)
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table_name} ({cols});")
    else:
        op.create_index(name, table_name, columns, if_not_exists=True)


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    json_type = JSONB() if is_pg else sa.JSON()

    if is_pg:
        # Serialize concurrent migration/startup DDL races against mp_web's create_all()
        op.execute("SELECT pg_advisory_xact_lock(932032001);")

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "agent_threads" not in tables:
        op.create_table(
            "agent_threads",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=True),
            sa.Column("lot_num", sa.Integer(), nullable=True),
            sa.Column("active_profile_slug", sa.String(128), nullable=True),
            sa.Column("profile_snapshot_hash", sa.String(64), nullable=True),
            sa.Column("scope_mode", sa.String(24), nullable=False, server_default="offer"),
            sa.Column("title", sa.String(255), nullable=True),
            sa.Column("active_language", sa.String(16), nullable=False, server_default="fr"),
            sa.Column("rolling_summary", sa.Text(), nullable=True),
            sa.Column("summary_up_to_msg_id", uuid_type, nullable=True),
            sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    _create_index_safe("ix_agent_threads_tenant_id", "agent_threads", ["tenant_id"], is_pg)
    _create_index_safe("ix_agent_threads_user_id", "agent_threads", ["user_id"], is_pg)
    _create_index_safe("ix_agent_threads_portal_id", "agent_threads", ["portal_id"], is_pg)
    _create_index_safe(
        "idx_agent_threads_tenant_user_portal",
        "agent_threads",
        ["tenant_id", "user_id", "portal_id"],
        is_pg,
    )
    _create_index_safe("idx_agent_threads_tenant_updated", "agent_threads", ["tenant_id", "updated_at"], is_pg)

    if "agent_messages" not in tables:
        op.create_table(
            "agent_messages",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("thread_id", uuid_type, sa.ForeignKey("agent_threads.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("content", sa.Text(), nullable=False, server_default=""),
            sa.Column("language", sa.String(16), nullable=True),
            sa.Column("script", sa.String(16), nullable=True),
            sa.Column("viewport_hint", sa.String(16), nullable=True),
            sa.Column("gate_json", json_type, nullable=True),
            sa.Column("status", sa.String(24), nullable=False, server_default="done"),
            sa.Column("model", sa.String(128), nullable=True),
            sa.Column("prompt_version", sa.String(32), nullable=True),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("thinking_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cached_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
            sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error_code", sa.String(64), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("thread_id", "idempotency_key", name="uq_agent_messages_thread_idempotency"),
            if_not_exists=True,
        )
    _create_index_safe("ix_agent_messages_thread_id", "agent_messages", ["thread_id"], is_pg)
    _create_index_safe("ix_agent_messages_tenant_id", "agent_messages", ["tenant_id"], is_pg)
    _create_index_safe("idx_agent_messages_thread_created", "agent_messages", ["thread_id", "created_at"], is_pg)
    _create_index_safe("idx_agent_messages_tenant_created", "agent_messages", ["tenant_id", "created_at"], is_pg)

    if "agent_citations" not in tables:
        op.create_table(
            "agent_citations",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("message_id", uuid_type, sa.ForeignKey("agent_messages.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("source_type", sa.String(32), nullable=False),
            sa.Column("source_ref", sa.String(255), nullable=False),
            sa.Column("page_or_article", sa.String(128), nullable=True),
            sa.Column("excerpt_preview", sa.Text(), nullable=True),
            sa.Column("verification_status", sa.String(24), nullable=False, server_default="INDICATIF"),
            sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    _create_index_safe("ix_agent_citations_message_id", "agent_citations", ["message_id"], is_pg)
    _create_index_safe("ix_agent_citations_tenant_id", "agent_citations", ["tenant_id"], is_pg)
    _create_index_safe("idx_agent_citations_message", "agent_citations", ["message_id"], is_pg)

    if "agent_feedback" not in tables:
        op.create_table(
            "agent_feedback",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("message_id", uuid_type, sa.ForeignKey("agent_messages.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("rating", sa.String(16), nullable=False),
            sa.Column("reason", sa.String(255), nullable=True),
            sa.Column("comment", sa.Text(), nullable=True),
            sa.Column("flagged_for_review", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    _create_index_safe("ix_agent_feedback_message_id", "agent_feedback", ["message_id"], is_pg)
    _create_index_safe("ix_agent_feedback_tenant_id", "agent_feedback", ["tenant_id"], is_pg)
    _create_index_safe("idx_agent_feedback_tenant_flagged", "agent_feedback", ["tenant_id", "flagged_for_review"], is_pg)

    if "agent_knowledge_gaps" not in tables:
        op.create_table(
            "agent_knowledge_gaps",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=True),
            sa.Column("category", sa.String(48), nullable=False, server_default="general"),
            sa.Column("question", sa.Text(), nullable=False),
            sa.Column("missing_info", sa.Text(), nullable=True),
            sa.Column("status", sa.String(24), nullable=False, server_default="open"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    _create_index_safe("ix_agent_knowledge_gaps_tenant_id", "agent_knowledge_gaps", ["tenant_id"], is_pg)
    _create_index_safe("ix_agent_knowledge_gaps_portal_id", "agent_knowledge_gaps", ["portal_id"], is_pg)
    _create_index_safe("idx_agent_gaps_tenant_status", "agent_knowledge_gaps", ["tenant_id", "status"], is_pg)

    if "agent_injection_events" not in tables:
        op.create_table(
            "agent_injection_events",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("thread_id", uuid_type, sa.ForeignKey("agent_threads.id", ondelete="SET NULL"), nullable=True),
            sa.Column("message_id", uuid_type, sa.ForeignKey("agent_messages.id", ondelete="SET NULL"), nullable=True),
            sa.Column("kind", sa.String(48), nullable=False),
            sa.Column("details_json", json_type, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    _create_index_safe("ix_agent_injection_events_tenant_id", "agent_injection_events", ["tenant_id"], is_pg)
    _create_index_safe("idx_agent_injection_tenant_created", "agent_injection_events", ["tenant_id", "created_at"], is_pg)

    if "legal_chunks" not in tables:
        op.create_table(
            "legal_chunks",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("source_id", sa.String(128), nullable=False),
            sa.Column("source_name", sa.String(255), nullable=False),
            sa.Column("article", sa.String(128), nullable=True),
            sa.Column("section_title", sa.String(255), nullable=True),
            sa.Column("version", sa.String(32), nullable=False, server_default="1.0"),
            sa.Column("in_force_from", sa.Date(), nullable=True),
            sa.Column("in_force_to", sa.Date(), nullable=True),
            sa.Column("language", sa.String(16), nullable=False, server_default="fr"),
            sa.Column("authority_level", sa.String(32), nullable=False, server_default="SECONDARY"),
            sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("verification_status", sa.String(24), nullable=False, server_default="PENDING_REVIEW"),
            sa.Column("reviewed_by", sa.String(255), nullable=True),
            sa.Column("reviewed_at", sa.Date(), nullable=True),
            sa.Column(
                "topic_tags",
                json_type,
                nullable=False,
                server_default=sa.text("'[]'::jsonb") if is_pg else "[]",
            ),
            sa.Column("source_url", sa.String(512), nullable=True),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    _create_index_safe("ix_legal_chunks_source_id", "legal_chunks", ["source_id"], is_pg)
    _create_index_safe("ix_legal_chunks_in_force_from", "legal_chunks", ["in_force_from"], is_pg)
    _create_index_safe("ix_legal_chunks_in_force_to", "legal_chunks", ["in_force_to"], is_pg)
    _create_index_safe("ix_legal_chunks_content_hash", "legal_chunks", ["content_hash"], is_pg)
    _create_index_safe(
        "idx_legal_chunks_source_dates",
        "legal_chunks",
        ["source_id", "in_force_from", "in_force_to"],
        is_pg,
    )

    if not is_pg:
        return

    # PostgreSQL-only: FTS index for legal corpus + FORCE RLS backfill & enforcement
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_legal_chunks_fts ON legal_chunks "
        "USING gin (to_tsvector('simple', coalesce(article, '') || ' ' || coalesce(section_title, '') || ' ' || text));"
    )

    refreshed_tables = set(sa.inspect(bind).get_table_names())
    for tbl in TENANT_RLS_TABLES:
        if tbl in refreshed_tables:
            _apply_tenant_rls_policy(tbl)

    for tbl in SHARED_ADMIN_WRITE_TABLES:
        if tbl in refreshed_tables:
            _apply_shared_admin_write_policy(tbl)


def downgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    tables = set(sa.inspect(bind).get_table_names())

    if is_pg:
        for tbl in ("ai_analysis_runs", "offer_evidence_documents"):
            if tbl in tables:
                op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl};")
                op.execute(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY;")
                op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY;")
        if "ai_runtime_config" in tables:
            op.execute("DROP POLICY IF EXISTS shared_read_ai_runtime_config ON ai_runtime_config;")
            op.execute("DROP POLICY IF EXISTS platform_admin_write_ai_runtime_config ON ai_runtime_config;")
            op.execute("ALTER TABLE ai_runtime_config NO FORCE ROW LEVEL SECURITY;")
            op.execute("ALTER TABLE ai_runtime_config DISABLE ROW LEVEL SECURITY;")

    for tbl in (
        "agent_injection_events",
        "agent_knowledge_gaps",
        "agent_feedback",
        "agent_citations",
        "agent_messages",
        "agent_threads",
        "legal_chunks",
    ):
        if tbl in tables:
            op.drop_table(tbl)
