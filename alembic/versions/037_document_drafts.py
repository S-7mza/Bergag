"""Add document_drafts table with FORCE RLS for resumable conversational document sessions.

Revision ID: 037_document_drafts
Revises: 036_dce_chunks_and_requirements
Create Date: 2026-12-22
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "037_document_drafts"
down_revision: Union[str, None] = "036_dce_chunks_and_requirements"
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
    json_type = JSONB() if is_pg else sa.JSON()

    inspector = sa.inspect(bind)
    if "document_drafts" not in set(inspector.get_table_names()):
        op.create_table(
            "document_drafts",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("doc_type", sa.String(length=64), nullable=False),
            sa.Column("fields_json", json_type, nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="in_progress"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_document_drafts_tenant_id", "document_drafts", ["tenant_id"])
        op.create_index("ix_document_drafts_portal_id", "document_drafts", ["portal_id"])
        op.create_index("idx_doc_drafts_tenant_portal_type", "document_drafts", ["tenant_id", "portal_id", "doc_type"])
        op.create_index("idx_doc_drafts_status", "document_drafts", ["status"])
        if is_pg:
            _apply_tenant_rls("document_drafts")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "document_drafts" in set(inspector.get_table_names()):
        op.drop_table("document_drafts")
