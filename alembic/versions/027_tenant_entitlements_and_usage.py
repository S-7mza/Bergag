"""Add B2B tenant entitlements, monthly usage metering, and billing request tables.

Revision ID: 027_tenant_entitlements_and_usage
Revises: 026_radar_niche_stats
Create Date: 2026-12-16
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "027_tenant_entitlements_and_usage"
down_revision: Union[str, None] = "026_radar_niche_stats"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _enable_tenant_rls(table_name: str) -> None:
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


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "tenants" in tables:
        existing_cols = {c["name"] for c in inspector.get_columns("tenants")}
        new_cols = [
            ("plan_status", sa.Column("plan_status", sa.String(length=32), nullable=False, server_default="launch_free")),
            ("trial_ends_at", sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=True)),
            ("cohort", sa.Column("cohort", sa.String(length=64), nullable=True)),
            ("billing_email", sa.Column("billing_email", sa.String(length=255), nullable=True)),
            ("billing_cycle", sa.Column("billing_cycle", sa.String(length=16), nullable=False, server_default="annual")),
        ]
        for col_name, col_def in new_cols:
            if col_name not in existing_cols:
                op.add_column("tenants", col_def)

    if "tenant_usage_monthly" not in tables:
        op.create_table(
            "tenant_usage_monthly",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("period_ym", sa.String(length=7), nullable=False),
            sa.Column("ai_diagnoses_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("bid_packs_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("dce_extractions_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "period_ym", name="uq_tenant_usage_period"),
        )
        op.create_index("idx_tenant_usage_tenant_period", "tenant_usage_monthly", ["tenant_id", "period_ym"])
        if is_pg:
            _enable_tenant_rls("tenant_usage_monthly")

    if "tenant_billing_requests" not in tables:
        op.create_table(
            "tenant_billing_requests",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("requested_by_email", sa.String(length=255), nullable=False),
            sa.Column("requested_plan", sa.String(length=32), nullable=False, server_default="pro_pme"),
            sa.Column("billing_cycle", sa.String(length=16), nullable=False, server_default="annual"),
            sa.Column("company_name", sa.String(length=255), nullable=False),
            sa.Column("ice", sa.String(length=64), nullable=True),
            sa.Column("contact_phone", sa.String(length=40), nullable=True),
            sa.Column("payment_method", sa.String(length=32), nullable=False, server_default="virement"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("invoice_ref", sa.String(length=64), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("idx_tenant_billing_req_tenant_status", "tenant_billing_requests", ["tenant_id", "status"])
        if is_pg:
            _enable_tenant_rls("tenant_billing_requests")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "tenant_billing_requests" in tables:
        op.drop_table("tenant_billing_requests")
    if "tenant_usage_monthly" in tables:
        op.drop_table("tenant_usage_monthly")
    if "tenants" in tables:
        existing_cols = {c["name"] for c in inspector.get_columns("tenants")}
        for col_name in ("billing_cycle", "billing_email", "cohort", "trial_ends_at", "plan_status"):
            if col_name in existing_cols:
                op.drop_column("tenants", col_name)
