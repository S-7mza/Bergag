"""Add dossier_decisions and dossier_reminders tables with FORCE RLS.

Revision ID: 038_dossier_decisions_and_reminders
Revises: 037_document_drafts
Create Date: 2026-12-22
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "038_dossier_decisions_and_reminders"
down_revision: Union[str, None] = "037_document_drafts"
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

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "dossier_decisions" not in tables:
        op.create_table(
            "dossier_decisions",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("decision", sa.String(length=32), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("suggested_decision", sa.String(length=32), nullable=True),
            sa.Column("suggested_confidence", sa.String(length=16), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_dossier_decisions_tenant_id", "dossier_decisions", ["tenant_id"])
        op.create_index("ix_dossier_decisions_portal_id", "dossier_decisions", ["portal_id"])
        op.create_index("idx_dossier_decisions_tenant_portal", "dossier_decisions", ["tenant_id", "portal_id"])
        if is_pg:
            _apply_tenant_rls("dossier_decisions")

    if "dossier_reminders" not in tables:
        op.create_table(
            "dossier_reminders",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("remind_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("channel", sa.String(length=32), nullable=False, server_default="in_app_and_digest"),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="scheduled"),
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_dossier_reminders_tenant_id", "dossier_reminders", ["tenant_id"])
        op.create_index("ix_dossier_reminders_portal_id", "dossier_reminders", ["portal_id"])
        op.create_index("idx_dossier_reminders_tenant_portal", "dossier_reminders", ["tenant_id", "portal_id"])
        op.create_index("idx_dossier_reminders_due", "dossier_reminders", ["status", "remind_at"])
        if is_pg:
            _apply_tenant_rls("dossier_reminders")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "dossier_reminders" in tables:
        op.drop_table("dossier_reminders")
    if "dossier_decisions" in tables:
        op.drop_table("dossier_decisions")
