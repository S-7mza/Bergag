"""Add functional_role and custom_permissions to users for multi-profile document RBAC.

Revision ID: 058_user_functional_role_and_permissions
Revises: 057_price_evidence_tier_moq
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "058_user_functional_role_and_permissions"
down_revision = "057_price_evidence_tier_moq"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    op.add_column("users", sa.Column("functional_role", sa.String(length=32), nullable=True))
    op.add_column("users", sa.Column("custom_permissions", json_type, nullable=True))


def downgrade() -> None:
    op.drop_column("users", "custom_permissions")
    op.drop_column("users", "functional_role")
