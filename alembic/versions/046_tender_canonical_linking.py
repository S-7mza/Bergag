"""Add canonical_tender_id and record_role to tenders for AO deduplication and Avis linking.

Zero-destruction, additive metadata columns (nullable, instant ADD COLUMN on Postgres 16):
- canonical_tender_id: points duplicate AO notices, placeholder result copies, or superseded
  relaunch rounds to their canonical market row (`tenders.portal_id`). Primary/canonical rows
  keep NULL so existing feeds/search/embeddings show each market once without breaking URLs.
- record_role: 'consultation' | 'result_notice' | 'relaunch'.
"""

from alembic import op
import sqlalchemy as sa


revision = "046_tender_canonical_linking"
down_revision = "045_dossier_reminders_doc_offset"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenders", sa.Column("canonical_tender_id", sa.BigInteger(), nullable=True))
    op.add_column("tenders", sa.Column("record_role", sa.String(length=24), nullable=True))
    op.create_index(
        "ix_tenders_canonical_tender_id",
        "tenders",
        ["canonical_tender_id"],
        postgresql_where=sa.text("canonical_tender_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_tenders_canonical_tender_id", table_name="tenders")
    op.drop_column("tenders", "record_role")
    op.drop_column("tenders", "canonical_tender_id")
