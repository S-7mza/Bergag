"""Add pg_trgm GIN indexes for fast active feed keyword search.

Revision ID: 056_feed_search_trgm_indexes
Revises: 055_tender_bdc_caution_cols
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op

revision = "056_feed_search_trgm_indexes"
down_revision = "055_tender_bdc_caution_cols"
branch_labels = None
depends_on = None

_TRGM_INDEXES = [
    ("ix_tenders_title_trgm", "tenders", "title"),
    ("ix_tenders_reference_trgm", "tenders", "reference"),
    ("ix_tenders_exec_loc_trgm", "tenders", "execution_location"),
    ("ix_buyers_official_name_trgm", "buyers", "official_name"),
    ("ix_line_items_designation_trgm", "line_items", "designation"),
    ("ix_line_items_tech_specs_trgm", "line_items", "technical_specs"),
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for idx_name, table_name, col_name in _TRGM_INDEXES:
        op.execute(
            f"CREATE INDEX IF NOT EXISTS {idx_name} "
            f"ON {table_name} USING gin ({col_name} gin_trgm_ops)"
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for idx_name, _table_name, _col_name in _TRGM_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {idx_name}")
