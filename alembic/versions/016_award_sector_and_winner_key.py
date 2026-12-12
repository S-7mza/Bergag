"""Add derived Radar columns on awards (sector_slug, sector_confidence, sector_version, winner_key)

Revision ID: 016_award_sector_winner_key
Revises: 015_notification_center
Create Date: 2026-12-12 15:10:00

Backfill existing rows with: python scripts/backfill_award_enrichment.py
Until backfilled, Radar queries fall back to the legacy keyword filter for NULL rows.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "016_award_sector_winner_key"
down_revision: Union[str, None] = "015_notification_center"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}

    if "sector_slug" not in cols:
        op.add_column("awards", sa.Column("sector_slug", sa.String(64), nullable=True))
    if "sector_confidence" not in cols:
        op.add_column("awards", sa.Column("sector_confidence", sa.Float(), nullable=True))
    if "sector_version" not in cols:
        op.add_column("awards", sa.Column("sector_version", sa.String(16), nullable=True))
    if "winner_key" not in cols:
        op.add_column("awards", sa.Column("winner_key", sa.String(255), nullable=True))

    if "ix_awards_sector_slug" not in idx:
        op.create_index("ix_awards_sector_slug", "awards", ["sector_slug"])
    if "ix_awards_winner_key" not in idx:
        op.create_index("ix_awards_winner_key", "awards", ["winner_key"])


def downgrade() -> None:
    op.drop_index("ix_awards_winner_key", table_name="awards")
    op.drop_index("ix_awards_sector_slug", table_name="awards")
    op.drop_column("awards", "winner_key")
    op.drop_column("awards", "sector_version")
    op.drop_column("awards", "sector_confidence")
    op.drop_column("awards", "sector_slug")
