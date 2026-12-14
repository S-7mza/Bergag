"""Add source_coverage_ledger table and Award tax_basis / record_lifecycle_status columns.

Revision ID: 022_art91_coverage_and_tax_basis
Revises: 021_award_provenance
Create Date: 2026-12-14 15:45:00

Rollback note:
  Run `alembic downgrade 021_award_provenance` to drop `source_coverage_ledger`
  and the two additive nullable columns/indexes on `awards`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "022_art91_coverage_and_tax_basis"
down_revision: Union[str, None] = "021_award_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS tax_basis VARCHAR(16)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS record_lifecycle_status VARCHAR(24)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_tax_basis ON awards (tax_basis)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_record_lifecycle_status ON awards (record_lifecycle_status)")
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS source_coverage_ledger (
                id UUID PRIMARY KEY,
                source_family VARCHAR(40) NOT NULL,
                fiscal_year INTEGER NOT NULL DEFAULT 0,
                pages_fetched INTEGER NOT NULL DEFAULT 0,
                pages_failed INTEGER NOT NULL DEFAULT 0,
                records_collected INTEGER NOT NULL DEFAULT 0,
                date_min TIMESTAMPTZ,
                date_max TIMESTAMPTZ,
                last_success_at TIMESTAMPTZ,
                coverage_status VARCHAR(24) NOT NULL DEFAULT 'unknown',
                notes TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT uq_source_coverage_family_year UNIQUE (source_family, fiscal_year)
            )
            """
        )
        op.execute("CREATE INDEX IF NOT EXISTS ix_source_coverage_family ON source_coverage_ledger (source_family)")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    if "tax_basis" not in cols:
        op.add_column("awards", sa.Column("tax_basis", sa.String(16), nullable=True))
    if "record_lifecycle_status" not in cols:
        op.add_column("awards", sa.Column("record_lifecycle_status", sa.String(24), nullable=True))
    if "ix_awards_tax_basis" not in idx:
        op.create_index("ix_awards_tax_basis", "awards", ["tax_basis"])
    if "ix_awards_record_lifecycle_status" not in idx:
        op.create_index("ix_awards_record_lifecycle_status", "awards", ["record_lifecycle_status"])

    tables = set(inspector.get_table_names())
    if "source_coverage_ledger" not in tables:
        op.create_table(
            "source_coverage_ledger",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("source_family", sa.String(40), nullable=False),
            sa.Column("fiscal_year", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("pages_fetched", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("pages_failed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("records_collected", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("date_min", sa.DateTime(timezone=True), nullable=True),
            sa.Column("date_max", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("coverage_status", sa.String(24), nullable=False, server_default="unknown"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("source_family", "fiscal_year", name="uq_source_coverage_family_year"),
        )
        op.create_index("ix_source_coverage_family", "source_coverage_ledger", ["source_family"])


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_source_coverage_family")
        op.execute("DROP TABLE IF EXISTS source_coverage_ledger")
        op.execute("DROP INDEX IF EXISTS ix_awards_record_lifecycle_status")
        op.execute("DROP INDEX IF EXISTS ix_awards_tax_basis")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS record_lifecycle_status")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS tax_basis")
        return

    inspector = sa.inspect(conn)
    if "source_coverage_ledger" in set(inspector.get_table_names()):
        op.drop_table("source_coverage_ledger")
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    cols = {c["name"] for c in inspector.get_columns("awards")}
    for index_name in ("ix_awards_record_lifecycle_status", "ix_awards_tax_basis"):
        if index_name in idx:
            op.drop_index(index_name, table_name="awards")
    for col_name in ("record_lifecycle_status", "tax_basis"):
        if col_name in cols:
            op.drop_column("awards", col_name)
