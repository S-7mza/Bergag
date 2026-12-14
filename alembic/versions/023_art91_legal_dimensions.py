"""Add nullable Art. 91 legal dimension columns on awards.

Revision ID: 023_art91_legal_dimensions
Revises: 022_art91_coverage_and_tax_basis
Create Date: 2026-12-14 15:55:00

Rollback note:
  Run `alembic downgrade 022_art91_coverage_and_tax_basis` to drop the additive
  nullable Art. 91 legal dimension columns and indexes from `awards`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "023_art91_legal_dimensions"
down_revision: Union[str, None] = "022_art91_coverage_and_tax_basis"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS authority_scope_key VARCHAR(64)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS legal_nature_code VARCHAR(64)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS art91_mapping_version VARCHAR(24)")
        op.execute("ALTER TABLE awards ADD COLUMN IF NOT EXISTS art91_mapping_confidence DOUBLE PRECISION")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_authority_scope_key ON awards (authority_scope_key)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_awards_legal_nature_code ON awards (legal_nature_code)")
        return

    inspector = sa.inspect(conn)
    cols = {c["name"] for c in inspector.get_columns("awards")}
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    if "authority_scope_key" not in cols:
        op.add_column("awards", sa.Column("authority_scope_key", sa.String(64), nullable=True))
    if "legal_nature_code" not in cols:
        op.add_column("awards", sa.Column("legal_nature_code", sa.String(64), nullable=True))
    if "art91_mapping_version" not in cols:
        op.add_column("awards", sa.Column("art91_mapping_version", sa.String(24), nullable=True))
    if "art91_mapping_confidence" not in cols:
        op.add_column("awards", sa.Column("art91_mapping_confidence", sa.Float(), nullable=True))
    if "ix_awards_authority_scope_key" not in idx:
        op.create_index("ix_awards_authority_scope_key", "awards", ["authority_scope_key"])
    if "ix_awards_legal_nature_code" not in idx:
        op.create_index("ix_awards_legal_nature_code", "awards", ["legal_nature_code"])


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_awards_legal_nature_code")
        op.execute("DROP INDEX IF EXISTS ix_awards_authority_scope_key")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS art91_mapping_confidence")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS art91_mapping_version")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS legal_nature_code")
        op.execute("ALTER TABLE awards DROP COLUMN IF EXISTS authority_scope_key")
        return

    inspector = sa.inspect(conn)
    idx = {i["name"] for i in inspector.get_indexes("awards")}
    cols = {c["name"] for c in inspector.get_columns("awards")}
    for index_name in ("ix_awards_legal_nature_code", "ix_awards_authority_scope_key"):
        if index_name in idx:
            op.drop_index(index_name, table_name="awards")
    for col_name in ("art91_mapping_confidence", "art91_mapping_version", "legal_nature_code", "authority_scope_key"):
        if col_name in cols:
            op.drop_column("awards", col_name)
