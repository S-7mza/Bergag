"""Add tender_preparations workspace table

Revision ID: 009_tender_preparations
Revises: 008_zero_loss_ingestion
Create Date: 2026-12-03 14:20:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "009_tender_preparations"
down_revision: Union[str, None] = "008_zero_loss_ingestion"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "tender_preparations" not in tables:
        op.create_table(
            "tender_preparations",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("source_type", sa.String(16), server_default="bdc", nullable=False),
            sa.Column("checklist", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
            sa.Column("sourcing_items", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
            sa.Column("profiles_needed", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
            sa.Column("equipment_needed", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
            sa.Column("analysis_meta", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("updated_by", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("portal_id", name="uq_tender_preparations_portal_id"),
        )
        op.create_index("idx_tp_portal_id", "tender_preparations", ["portal_id"])


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "tender_preparations" in tables:
        op.drop_index("idx_tp_portal_id", table_name="tender_preparations")
        op.drop_table("tender_preparations")
