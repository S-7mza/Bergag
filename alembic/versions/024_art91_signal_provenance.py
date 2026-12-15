"""Add additive Art. 91 classification provenance columns on awards.

Revision ID: 024_art91_signal_provenance
Revises: 023_art91_legal_dimensions
Create Date: 2026-12-15 13:45:00

Rollback note:
  Run `alembic downgrade 023_art91_legal_dimensions` to drop the additive
  nullable provenance columns and index from `awards`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "024_art91_signal_provenance"
down_revision: Union[str, None] = "023_art91_legal_dimensions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS legal_nature_source VARCHAR(24)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS legal_nature_score DOUBLE PRECISION")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS legal_nature_margin DOUBLE PRECISION")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS legal_nature_runner_up VARCHAR(64)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS legal_nature_match_status VARCHAR(16)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_legal_nature_source ON awards (legal_nature_source)")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    if "legal_nature_source" not in cols:
        op.add_column("awards", sa.Column("legal_nature_source", sa.String(24), nullable=True))
    if "legal_nature_score" not in cols:
        op.add_column("awards", sa.Column("legal_nature_score", sa.Float(), nullable=True))
    if "legal_nature_margin" not in cols:
        op.add_column("awards", sa.Column("legal_nature_margin", sa.Float(), nullable=True))
    if "legal_nature_runner_up" not in cols:
        op.add_column("awards", sa.Column("legal_nature_runner_up", sa.String(64), nullable=True))
    if "legal_nature_match_status" not in cols:
        op.add_column("awards", sa.Column("legal_nature_match_status", sa.String(16), nullable=True))
    if "ix_awards_legal_nature_source" not in idx:
        op.create_index("ix_awards_legal_nature_source", "awards", ["legal_nature_source"])


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_awards_legal_nature_source")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS legal_nature_match_status")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS legal_nature_runner_up")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS legal_nature_margin")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS legal_nature_score")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS legal_nature_source")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    if "ix_awards_legal_nature_source" in idx:
        op.drop_index("ix_awards_legal_nature_source", table_name="awards")
    for c in (
        "legal_nature_match_status",
        "legal_nature_runner_up",
        "legal_nature_margin",
        "legal_nature_score",
        "legal_nature_source",
    ):
        if c in cols:
            op.drop_column("awards", c)
