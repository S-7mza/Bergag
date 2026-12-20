"""Add tenant-scoped supplier_price_evidence table with FORCE RLS.

Revision ID: 033_supplier_price_evidence
Revises: 032_agent_foundation_and_rls_fix
Create Date: 2026-12-20
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "033_supplier_price_evidence"
down_revision: Union[str, None] = "032_agent_foundation_and_rls_fix"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    tables = set(sa.inspect(bind).get_table_names())

    if "supplier_price_evidence" not in tables:
        op.create_table(
            "supplier_price_evidence",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("line_order", sa.Integer(), nullable=True),
            sa.Column("query_ref", sa.String(255), nullable=False),
            sa.Column("supplier_name", sa.String(255), nullable=False),
            sa.Column("product_title", sa.String(512), nullable=True),
            sa.Column("model_ref", sa.String(128), nullable=True),
            sa.Column("match_type", sa.String(24), nullable=False, server_default="unknown"),
            sa.Column("price_raw", sa.Float(), nullable=True),
            sa.Column("currency", sa.String(16), nullable=False, server_default="MAD"),
            sa.Column("tax_basis", sa.String(16), nullable=False, server_default="UNKNOWN"),
            sa.Column("price_ht_normalized", sa.Float(), nullable=True),
            sa.Column("availability", sa.String(32), nullable=False, server_default="unknown"),
            sa.Column("delivery_included", sa.Boolean(), nullable=True),
            sa.Column("source_url", sa.String(1024), nullable=True),
            sa.Column("source_domain", sa.String(255), nullable=True),
            sa.Column("source_kind", sa.String(32), nullable=False, server_default="google_search_snippet"),
            sa.Column("verification_status", sa.String(24), nullable=False, server_default="SNIPPET_ONLY"),
            sa.Column("is_selected", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("checked_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("created_by_email", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_supplier_price_evidence_tenant_id", "supplier_price_evidence", ["tenant_id"])
        op.create_index("ix_supplier_price_evidence_portal_id", "supplier_price_evidence", ["portal_id"])
        op.create_index("idx_price_ev_tenant_portal", "supplier_price_evidence", ["tenant_id", "portal_id"])
        op.create_index(
            "idx_price_ev_tenant_portal_line",
            "supplier_price_evidence",
            ["tenant_id", "portal_id", "line_order"],
        )

    if is_pg:
        op.execute("ALTER TABLE supplier_price_evidence ENABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE supplier_price_evidence FORCE ROW LEVEL SECURITY;")
        op.execute("DROP POLICY IF EXISTS tenant_isolation_supplier_price_evidence ON supplier_price_evidence;")
        op.execute(
            """
            CREATE POLICY tenant_isolation_supplier_price_evidence ON supplier_price_evidence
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


def downgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    tables = set(sa.inspect(bind).get_table_names())
    if is_pg and "supplier_price_evidence" in tables:
        op.execute("DROP POLICY IF EXISTS tenant_isolation_supplier_price_evidence ON supplier_price_evidence;")
        op.execute("ALTER TABLE supplier_price_evidence NO FORCE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE supplier_price_evidence DISABLE ROW LEVEL SECURITY;")
    if "supplier_price_evidence" in tables:
        op.drop_table("supplier_price_evidence")
