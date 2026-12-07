"""Add tender_outcomes table for Dossier Follow-up & Cancellation Provenance

Revision ID: 012_dossier_followup_outcomes
Revises: 011_perf_indexes_matviews
Create Date: 2026-12-07 13:06:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "012_dossier_followup_outcomes"
down_revision: Union[str, None] = "011_perf_indexes_matviews"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "tender_outcomes" not in tables:
        op.create_table(
            "tender_outcomes",
            sa.Column("tender_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="CASCADE"), primary_key=True),
            sa.Column("outcome_status", sa.String(length=32), server_default="open", nullable=False),
            sa.Column("award_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("awards.id", ondelete="SET NULL"), nullable=True),
            sa.Column("winner_name", sa.Text(), nullable=True),
            sa.Column("awarded_amount_ttc", sa.Numeric(15, 2), nullable=True),
            sa.Column("devis_count", sa.Integer(), nullable=True),
            sa.Column("awarded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancellation_mode", sa.String(length=32), nullable=True),
            sa.Column("cancellation_source_portal_id", sa.BigInteger(), nullable=True),
            sa.Column("cancellation_source_ref", sa.String(length=64), nullable=True),
            sa.Column("cancellation_reason", sa.Text(), nullable=True),
            sa.Column("superseded_by_portal_id", sa.BigInteger(), nullable=True),
            sa.Column("check_source", sa.String(length=32), server_default="db", nullable=False),
            sa.Column("last_checked_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )
        op.create_index("idx_tender_outcomes_status", "tender_outcomes", ["outcome_status"])


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if "tender_outcomes" in inspector.get_table_names():
        op.drop_index("idx_tender_outcomes_status", table_name="tender_outcomes")
        op.drop_table("tender_outcomes")
