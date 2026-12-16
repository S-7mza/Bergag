"""Add public B2B contact requests table and user onboarding persistence fields.

Revision ID: 028_contact_and_onboarding
Revises: 027_tenant_entitlements
Create Date: 2026-12-16
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "028_contact_and_onboarding"
down_revision: Union[str, None] = "027_tenant_entitlements"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "onboarding_dismissed" not in user_cols:
            op.add_column(
                "users",
                sa.Column("onboarding_dismissed", sa.Boolean(), nullable=False, server_default=sa.false()),
            )
        if "onboarding_completed_at" not in user_cols:
            op.add_column(
                "users",
                sa.Column("onboarding_completed_at", sa.DateTime(timezone=True), nullable=True),
            )

    if "b2b_contact_requests" not in tables:
        op.create_table(
            "b2b_contact_requests",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("company_name", sa.String(length=255), nullable=False),
            sa.Column("contact_name", sa.String(length=255), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("phone", sa.String(length=40), nullable=True),
            sa.Column("preferred_channel", sa.String(length=32), nullable=False, server_default="demo_visio"),
            sa.Column("activity_summary", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="new"),
            sa.Column("source_page", sa.String(length=64), nullable=False, server_default="/contact"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("idx_b2b_contact_email", "b2b_contact_requests", ["email"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "b2b_contact_requests" in tables:
        op.drop_table("b2b_contact_requests")
    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "onboarding_completed_at" in user_cols:
            op.drop_column("users", "onboarding_completed_at")
        if "onboarding_dismissed" in user_cols:
            op.drop_column("users", "onboarding_dismissed")
