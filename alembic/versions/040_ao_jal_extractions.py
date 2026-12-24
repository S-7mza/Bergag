"""Add ao_jal_extractions append-only archive table for JAL OCR + full LLM JSON outputs.

Revision ID: 040_ao_jal_extractions
Revises: 039_radar_opp_award_facts
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "040_ao_jal_extractions"
down_revision: Union[str, None] = "039_radar_opp_award_facts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ao_jal_extractions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("tender_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="CASCADE"), nullable=False),
        sa.Column("ref_consultation", sa.BigInteger(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("pdf_sha256", sa.String(length=64), nullable=False),
        sa.Column("pdf_local_path", sa.Text(), nullable=True),
        sa.Column("doc_type", sa.String(length=32), nullable=True),
        sa.Column("ocr_text", sa.Text(), nullable=True),
        sa.Column("ocr_applied", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("extractor_kind", sa.String(length=24), nullable=False),
        sa.Column("model_name", sa.String(length=64), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=False, server_default="jal_extract_v1"),
        sa.Column("raw_json", JSONB(), nullable=False),
        sa.Column("outcome", sa.String(length=24), nullable=True),
        sa.Column("winner_names", JSONB(), nullable=True),
        sa.Column("amount_mad", sa.Numeric(15, 2), nullable=True),
        sa.Column("tax_basis", sa.String(length=16), nullable=True),
        sa.Column("opening_date", sa.Date(), nullable=True),
        sa.Column("award_date", sa.Date(), nullable=True),
        sa.Column("anchor_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("tokens_in", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Numeric(10, 6), nullable=False, server_default="0.000000"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_ao_jal_ext_tender_created", "ao_jal_extractions", ["tender_id", "created_at"])
    op.create_index("idx_ao_jal_ext_sha_prompt", "ao_jal_extractions", ["pdf_sha256", "prompt_version"])
    op.create_index("idx_ao_jal_ext_outcome_award_dt", "ao_jal_extractions", ["outcome", "award_date"])
    op.create_index("idx_ao_jal_ext_ref_consultation", "ao_jal_extractions", ["ref_consultation"])
    op.create_index("idx_ao_jal_ext_pdf_sha256", "ao_jal_extractions", ["pdf_sha256"])
    op.create_index("idx_ao_jal_ext_raw_json_gin", "ao_jal_extractions", ["raw_json"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("idx_ao_jal_ext_raw_json_gin", table_name="ao_jal_extractions")
    op.drop_index("idx_ao_jal_ext_pdf_sha256", table_name="ao_jal_extractions")
    op.drop_index("idx_ao_jal_ext_ref_consultation", table_name="ao_jal_extractions")
    op.drop_index("idx_ao_jal_ext_outcome_award_dt", table_name="ao_jal_extractions")
    op.drop_index("idx_ao_jal_ext_sha_prompt", table_name="ao_jal_extractions")
    op.drop_index("idx_ao_jal_ext_tender_created", table_name="ao_jal_extractions")
    op.drop_table("ao_jal_extractions")
