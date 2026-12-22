"""Add dce_chunks and dossier_requirements tables with FORCE RLS and hybrid search indexes.

Revision ID: 036_dce_chunks_and_requirements
Revises: 035_agent_actions_and_modality
Create Date: 2026-12-22
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import TSVECTOR, UUID

revision: str = "036_dce_chunks_and_requirements"
down_revision: Union[str, None] = "035_agent_actions_and_modality"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _apply_tenant_rls(table_name: str) -> None:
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
            OR tenant_id::text = current_setting('app.tenant_id', true)
        )
        WITH CHECK (
            current_setting('app.is_platform_admin', true) = 'true'
            OR tenant_id::text = current_setting('app.tenant_id', true)
        );
        """
    )


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    tsv_type = TSVECTOR() if is_pg else sa.Text()

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "dce_chunks" not in tables:
        op.create_table(
            "dce_chunks",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("page", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("chunk_idx", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("language", sa.String(length=16), nullable=False, server_default="fr"),
            sa.Column("ocr_confidence", sa.Float(), nullable=False, server_default="1.0"),
            sa.Column("needs_vision_fallback", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("source_trust", sa.String(length=32), nullable=False, server_default="tenant_browser_upload"),
            sa.Column("tsv", tsv_type, nullable=True),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("tenant_id", "portal_id", "sha256", name="uq_dce_chunks_tenant_portal_sha"),
        )
        op.create_index("ix_dce_chunks_tenant_id", "dce_chunks", ["tenant_id"])
        op.create_index("ix_dce_chunks_portal_id", "dce_chunks", ["portal_id"])
        op.create_index("ix_dce_chunks_sha256", "dce_chunks", ["sha256"])
        op.create_index("idx_dce_chunks_tenant_portal", "dce_chunks", ["tenant_id", "portal_id"])
        op.create_index("idx_dce_chunks_portal_file_page", "dce_chunks", ["portal_id", "file_name", "page"])

        if is_pg:
            op.execute("CREATE INDEX IF NOT EXISTS idx_dce_chunks_tsv_gin ON dce_chunks USING gin (tsv);")
            op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            op.execute("ALTER TABLE dce_chunks ADD COLUMN IF NOT EXISTS embedding vector(768);")
            op.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_dce_chunks_embedding_hnsw
                ON dce_chunks USING hnsw (embedding vector_cosine_ops)
                WHERE embedding IS NOT NULL;
                """
            )
            _apply_tenant_rls("dce_chunks")
        else:
            op.add_column("dce_chunks", sa.Column("embedding", sa.JSON(), nullable=True))

    if "dossier_requirements" not in tables:
        op.create_table(
            "dossier_requirements",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("req_id", sa.String(length=64), nullable=False),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("class", sa.String(length=24), nullable=False, server_default="mandatory"),
            sa.Column("source_file", sa.String(length=255), nullable=False),
            sa.Column("source_page", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="unknown"),
            sa.Column("evidence_ref", sa.String(length=512), nullable=True),
            sa.Column("created_run", sa.String(length=128), nullable=True),
            sa.Column("dce_sha256", sa.String(length=64), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("tenant_id", "portal_id", "req_id", name="uq_dossier_req_tenant_portal_req"),
        )
        op.create_index("ix_dossier_requirements_tenant_id", "dossier_requirements", ["tenant_id"])
        op.create_index("ix_dossier_requirements_portal_id", "dossier_requirements", ["portal_id"])
        op.create_index("idx_dossier_req_tenant_portal", "dossier_requirements", ["tenant_id", "portal_id"])
        op.create_index("idx_dossier_req_dce_sha", "dossier_requirements", ["tenant_id", "portal_id", "dce_sha256"])
        if is_pg:
            _apply_tenant_rls("dossier_requirements")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "dossier_requirements" in tables:
        op.drop_table("dossier_requirements")
    if "dce_chunks" in tables:
        op.drop_table("dce_chunks")
