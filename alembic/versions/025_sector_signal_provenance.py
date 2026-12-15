"""Add additive commercial sector classification provenance columns on awards.

Revision ID: 025_sector_signal_provenance
Revises: 024_art91_signal_provenance
Create Date: 2026-12-15 15:50:00

Rollback note:
  Run `alembic downgrade 024_art91_signal_provenance` to drop the additive
  nullable sector provenance columns and index from `awards`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "025_sector_signal_provenance"
down_revision: Union[str, None] = "024_art91_signal_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS sector_source VARCHAR(24)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS sector_score DOUBLE PRECISION")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS sector_margin DOUBLE PRECISION")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS sector_runner_up VARCHAR(64)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS sector_match_status VARCHAR(16)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_sector_source ON awards (sector_source)")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    if "sector_source" not in cols:
        op.add_column("awards", sa.Column("sector_source", sa.String(24), nullable=True))
    if "sector_score" not in cols:
        op.add_column("awards", sa.Column("sector_score", sa.Float(), nullable=True))
    if "sector_margin" not in cols:
        op.add_column("awards", sa.Column("sector_margin", sa.Float(), nullable=True))
    if "sector_runner_up" not in cols:
        op.add_column("awards", sa.Column("sector_runner_up", sa.String(64), nullable=True))
    if "sector_match_status" not in cols:
        op.add_column("awards", sa.Column("sector_match_status", sa.String(16), nullable=True))
    if "ix_awards_sector_source" not in idx:
        op.create_index("ix_awards_sector_source", "awards", ["sector_source"])


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_awards_sector_source")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS sector_match_status")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS sector_runner_up")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS sector_margin")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS sector_score")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS sector_source")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    if "ix_awards_sector_source" in idx:
        op.drop_index("ix_awards_sector_source", table_name="awards")
    for c in (
        "sector_match_status",
        "sector_runner_up",
        "sector_margin",
        "sector_score",
        "sector_source",
    ):
        if c in cols:
            op.drop_column("awards", c)
