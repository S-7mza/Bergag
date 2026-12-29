"""Add price_tier, moq, and tenant verification index to supplier_price_evidence.

Revision ID: 057_price_evidence_tier_moq
Revises: 056_feed_search_trgm_indexes
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "057_price_evidence_tier_moq"
down_revision = "056_feed_search_trgm_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("supplier_price_evidence", sa.Column("price_tier", sa.String(length=32), nullable=True))
    op.add_column("supplier_price_evidence", sa.Column("moq", sa.Integer(), nullable=True))
    op.create_index(
        "idx_price_ev_tenant_verif",
        "supplier_price_evidence",
        ["tenant_id", "verification_status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_price_ev_tenant_verif", table_name="supplier_price_evidence")
    op.drop_column("supplier_price_evidence", "moq")
    op.drop_column("supplier_price_evidence", "price_tier")
