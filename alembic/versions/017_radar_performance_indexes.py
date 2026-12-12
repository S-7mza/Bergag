"""Add PostgreSQL covering and trigram indexes for Radar queries

Revision ID: 017_radar_performance_indexes
Revises: 016_award_sector_and_winner_key
Create Date: 2026-12-12 16:05:00
"""
from typing import Sequence, Union

from alembic import op

revision: str = "017_radar_performance_indexes"
down_revision: Union[str, None] = "016_award_sector_and_winner_key"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _exec_safe(conn, sql: str) -> None:
    try:
        with conn.begin_nested():
            op.execute(sql)
    except Exception:
        pass


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return

    index_sqls = (
        "CREATE EXTENSION IF NOT EXISTS pg_trgm",
        (
            "CREATE INDEX IF NOT EXISTS idx_awards_attrib_pub_cover "
            "ON awards (published_at DESC, sector_slug, winner_key) "
            "INCLUDE (buyer_name_raw, winner_name, amount_ttc, devis_received_count, compound_ref_key, tender_id) "
            "WHERE status = 'Attribué'"
        ),
        (
            "CREATE INDEX IF NOT EXISTS idx_awards_attrib_sector_pub "
            "ON awards (sector_slug, published_at DESC) "
            "INCLUDE (amount_ttc, devis_received_count, winner_key, buyer_name_raw, winner_name, compound_ref_key, tender_id) "
            "WHERE status = 'Attribué'"
        ),
        "CREATE INDEX IF NOT EXISTS idx_awards_title_trgm ON awards USING gin (title_raw gin_trgm_ops)",
        "CREATE INDEX IF NOT EXISTS idx_awards_winner_trgm ON awards USING gin (winner_name gin_trgm_ops)",
        (
            "CREATE INDEX IF NOT EXISTS idx_tenders_pub_src "
            "ON tenders (source_type, published_at DESC) "
            "INCLUDE (buyer_id, title)"
        ),
    )
    for sql in index_sqls:
        _exec_safe(conn, sql)


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    for idx in (
        "idx_tenders_pub_src",
        "idx_awards_winner_trgm",
        "idx_awards_title_trgm",
        "idx_awards_attrib_sector_pub",
        "idx_awards_attrib_pub_cover",
    ):
        _exec_safe(conn, f"DROP INDEX IF EXISTS {idx}")
