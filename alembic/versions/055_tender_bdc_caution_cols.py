"""Add precomputed BDC-only caution & enforcement columns on `tenders`.

Eliminates live `POSITION('Garanties exig' IN html_content)` TOAST scans against the
1.94 GB `raw_ingestion_log` table on `/radar/timing` and `/avis/{portal_id}`.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "055_tender_bdc_caution_cols"
down_revision = "054_ai_run_server_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenders", sa.Column("bdc_deposit_status", sa.String(length=24), nullable=True))
    op.add_column("tenders", sa.Column("bdc_deposit_amount", sa.String(length=64), nullable=True))
    op.add_column("tenders", sa.Column("bdc_delivery_channel", sa.String(length=32), nullable=True))
    op.add_column("tenders", sa.Column("bdc_basis_hint", sa.String(length=32), nullable=True))
    op.add_column("tenders", sa.Column("bdc_enforcement_type", sa.String(length=32), nullable=True))
    op.add_column("tenders", sa.Column("bdc_garantie_excerpt", sa.String(length=240), nullable=True))
    op.create_index(
        "idx_tenders_bdc_deposit_status",
        "tenders",
        ["source_type", "bdc_deposit_status"],
        postgresql_where=sa.text("lower(source_type) = 'bdc'"),
    )


def downgrade() -> None:
    op.drop_index("idx_tenders_bdc_deposit_status", table_name="tenders")
    op.drop_column("tenders", "bdc_garantie_excerpt")
    op.drop_column("tenders", "bdc_enforcement_type")
    op.drop_column("tenders", "bdc_basis_hint")
    op.drop_column("tenders", "bdc_delivery_channel")
    op.drop_column("tenders", "bdc_deposit_amount")
    op.drop_column("tenders", "bdc_deposit_status")
