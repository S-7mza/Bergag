"""Add award_participants table for zero-double-counting consortium KPIs.

Stores individual members of consortium (`GROUPEMENT` / `GPT` / `GROUP` / `GR`)
awards and lots while preserving full contract value separately from estimated
equal-share value (`split_share_mad = full_contract_mad / member_count`).
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "048_award_participants"
down_revision = "047_company_aliases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "award_participants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("award_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("awards.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ao_award_lot_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("ao_award_lots.id", ondelete="CASCADE"), nullable=True),
        sa.Column("canonical_key", sa.String(length=255), nullable=False),
        sa.Column("raw_member_name", sa.Text(), nullable=False),
        sa.Column("consortium_key", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=24), nullable=False, server_default="membre"),
        sa.Column("member_count", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("full_contract_mad", sa.Numeric(15, 2), nullable=True),
        sa.Column("split_share_mad", sa.Numeric(15, 2), nullable=True),
        sa.Column("tax_basis", sa.String(length=16), nullable=False, server_default="unknown"),
        sa.Column("sector_slug", sa.String(length=64), nullable=True),
        sa.Column("source_type", sa.String(length=8), nullable=False, server_default="ao"),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_award_participants_canonical_key", "award_participants", ["canonical_key"])
    op.create_index("ix_award_participants_award_id", "award_participants", ["award_id"])
    op.create_index("ix_award_participants_lot_id", "award_participants", ["ao_award_lot_id"])
    op.create_index("ix_award_participants_consortium_key", "award_participants", ["consortium_key"])


def downgrade() -> None:
    op.drop_index("ix_award_participants_consortium_key", table_name="award_participants")
    op.drop_index("ix_award_participants_lot_id", table_name="award_participants")
    op.drop_index("ix_award_participants_award_id", table_name="award_participants")
    op.drop_index("ix_award_participants_canonical_key", table_name="award_participants")
    op.drop_table("award_participants")
