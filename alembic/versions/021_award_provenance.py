"""Add additive nullable source provenance and amount_status columns on awards.

Revision ID: 021_award_provenance
Revises: 020_enable_rls
Create Date: 2026-12-14 15:10:00

Rollback note:
  Run `alembic downgrade 020_enable_rls` to drop the additive indexes and columns
  from `awards`. Because all new columns are nullable, downgrade is non-destructive
  to pre-existing award records.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "021_award_provenance"
down_revision: Union[str, None] = "020_enable_rls"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS raw_log_id UUID REFERENCES raw_ingestion_log(id) ON DELETE SET NULL")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS source_category VARCHAR(32)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS source_url TEXT")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS extraction_method VARCHAR(32)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS amount_status VARCHAR(24)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS verification_status VARCHAR(24)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_raw_log_id ON awards (raw_log_id)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_source_category ON awards (source_category)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_amount_status ON awards (amount_status)")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}

    if "raw_log_id" not in cols:
        op.add_column(
            "awards",
            sa.Column(
                "raw_log_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("raw_ingestion_log.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
    if "source_category" not in cols:
        op.add_column("awards", sa.Column("source_category", sa.String(32), nullable=True))
    if "source_url" not in cols:
        op.add_column("awards", sa.Column("source_url", sa.Text(), nullable=True))
    if "extraction_method" not in cols:
        op.add_column("awards", sa.Column("extraction_method", sa.String(32), nullable=True))
    if "amount_status" not in cols:
        op.add_column("awards", sa.Column("amount_status", sa.String(24), nullable=True))
    if "verification_status" not in cols:
        op.add_column("awards", sa.Column("verification_status", sa.String(24), nullable=True))

    if "ix_awards_raw_log_id" not in idx:
        op.create_index("ix_awards_raw_log_id", "awards", ["raw_log_id"])
    if "ix_awards_source_category" not in idx:
        op.create_index("ix_awards_source_category", "awards", ["source_category"])
    if "ix_awards_amount_status" not in idx:
        op.create_index("ix_awards_amount_status", "awards", ["amount_status"])


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        for index_name in ("ix_awards_amount_status", "ix_awards_source_category", "ix_awards_raw_log_id"):
            op.execute(f"DROP INDEX IF EXISTS {index_name}")
        for col_name in (
            "verification_status",
            "amount_status",
            "extraction_method",
            "source_url",
            "source_category",
            "raw_log_id",
        ):
            op.execute(f"ALTER TABLE awards DROP COLUMN IF EXISTS {col_name}")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}

    for index_name in ("ix_awards_amount_status", "ix_awards_source_category", "ix_awards_raw_log_id"):
        if index_name in idx:
            op.drop_index(index_name, table_name="awards")

    for col_name in (
        "verification_status",
        "amount_status",
        "extraction_method",
        "source_url",
        "source_category",
        "raw_log_id",
    ):
        if col_name in cols:
            op.drop_column("awards", col_name)
