"""Add radar_opp_award_facts pre-classified fact table for fast SQL-backed Radar Opportunities.

Revision ID: 039_radar_opp_award_facts
Revises: 038_dossier_decisions
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "039_radar_opp_award_facts"
down_revision: Union[str, None] = "038_dossier_decisions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "radar_opp_award_facts",
        sa.Column("award_id", UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source_type", sa.String(length=8), nullable=False),
        sa.Column("published_ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("year", sa.SmallInteger(), nullable=False),
        sa.Column("month", sa.SmallInteger(), nullable=False),
        sa.Column("amount_ttc", sa.Float(), nullable=False),
        sa.Column("devis_received_count", sa.Integer(), nullable=True),
        sa.Column("buyer_key", sa.String(length=180), nullable=False, server_default=""),
        sa.Column("buyer_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("winner_key", sa.String(length=180), nullable=False, server_default=""),
        sa.Column("winner_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("region", sa.String(length=96), nullable=False, server_default=""),
        sa.Column("category_id", sa.String(length=96), nullable=True),
        sa.Column("sector_slug", sa.String(length=96), nullable=True),
        sa.Column("legal_nature_code", sa.String(length=96), nullable=True),
        sa.Column("sector_id", sa.String(length=96), nullable=False),
        sa.Column("sector_label", sa.String(length=180), nullable=False),
        sa.Column("sector_unclassified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("segment_id", sa.String(length=128), nullable=False),
        sa.Column("segment_label", sa.String(length=255), nullable=False),
        sa.Column("segment_unclassified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("unclassified_title", sa.String(length=180), nullable=True),
        sa.Column("matched_profiles", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("catalog_version", sa.String(length=32), nullable=False),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_radar_opp_facts_src_ts", "radar_opp_award_facts", ["source_type", "published_ts"])
    op.create_index("idx_radar_opp_facts_src_yr_mo", "radar_opp_award_facts", ["source_type", "year", "month"])
    op.create_index("idx_radar_opp_facts_src_seg", "radar_opp_award_facts", ["source_type", "segment_id"])
    op.create_index("idx_radar_opp_facts_src_sec", "radar_opp_award_facts", ["source_type", "sector_id"])
    op.create_index("idx_radar_opp_facts_cat_ver", "radar_opp_award_facts", ["source_type", "catalog_version"])


def downgrade() -> None:
    op.drop_index("idx_radar_opp_facts_cat_ver", table_name="radar_opp_award_facts")
    op.drop_index("idx_radar_opp_facts_src_sec", table_name="radar_opp_award_facts")
    op.drop_index("idx_radar_opp_facts_src_seg", table_name="radar_opp_award_facts")
    op.drop_index("idx_radar_opp_facts_src_yr_mo", table_name="radar_opp_award_facts")
    op.drop_index("idx_radar_opp_facts_src_ts", table_name="radar_opp_award_facts")
    op.drop_table("radar_opp_award_facts")
