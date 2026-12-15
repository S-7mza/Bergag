"""Add radar_niche_stats table for precomputed Radar Tab 1 niche KPIs.

Revision ID: 026_radar_niche_stats
Revises: 025_sector_signal_provenance
Create Date: 2026-12-15
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "026_radar_niche_stats"
down_revision: Union[str, None] = "025_sector_signal_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = inspector.get_table_names()
    if "radar_niche_stats" in tables:
        return

    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    op.create_table(
        "radar_niche_stats",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("source_type", sa.String(length=16), nullable=False),
        sa.Column("window_months", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(length=24), nullable=False),
        sa.Column("niche_id", sa.String(length=128), nullable=False),
        sa.Column("niche_label", sa.String(length=255), nullable=False),
        sa.Column("n_awards", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("v_mad", sa.Float(), nullable=False, server_default="0"),
        sa.Column("excluded_amount_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("p25_mad", sa.Float(), nullable=True),
        sa.Column("p50_mad", sa.Float(), nullable=True),
        sa.Column("p75_mad", sa.Float(), nullable=True),
        sa.Column("p995_cap_mad", sa.Float(), nullable=True),
        sa.Column("q50", sa.Float(), nullable=True),
        sa.Column("q_mean", sa.Float(), nullable=True),
        sa.Column("quotes_known_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("v_prev", sa.Float(), nullable=True),
        sa.Column("n_prev", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("growth_v", sa.Float(), nullable=True),
        sa.Column("growth_n", sa.Float(), nullable=True),
        sa.Column("momentum", sa.Float(), nullable=True),
        sa.Column("hhi", sa.Float(), nullable=True),
        sa.Column("cr3", sa.Float(), nullable=True),
        sa.Column("cr10", sa.Float(), nullable=True),
        sa.Column("n_winners", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("captive_share", sa.Float(), nullable=True),
        sa.Column("active_buyers", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("repeat_buyer_rate", sa.Float(), nullable=True),
        sa.Column("top10_buyer_share", sa.Float(), nullable=True),
        sa.Column("regularity", sa.Float(), nullable=True),
        sa.Column("timing_state", sa.String(length=32), nullable=True),
        sa.Column("payload_json", json_type, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_type", "window_months", "level", "niche_id", name="uq_radar_niche_stats_key"),
    )
    op.create_index("idx_radar_niche_stats_lookup", "radar_niche_stats", ["source_type", "window_months", "level"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "radar_niche_stats" in inspector.get_table_names():
        op.drop_index("idx_radar_niche_stats_lookup", table_name="radar_niche_stats")
        op.drop_table("radar_niche_stats")
