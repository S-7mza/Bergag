"""Add company_aliases table for zero-LLM canonical competitor entity resolution.

Maps noisy AO/OCR winner_key variants (missing trailing 'MAROC', high-confidence
typos, verified short brand aliases, and manual admin merges) to a single gold
BDC canonical_key + canonical_name while keeping raw winner_name untouched.
"""

from alembic import op
import sqlalchemy as sa


revision = "047_company_aliases"
down_revision = "046_tender_canonical_linking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "company_aliases",
        sa.Column("alias_key", sa.String(length=255), primary_key=True),
        sa.Column("canonical_key", sa.String(length=255), nullable=False),
        sa.Column("canonical_name", sa.String(length=255), nullable=False),
        sa.Column("match_source", sa.String(length=32), nullable=False, server_default="manual_admin"),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("sector_slug", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_company_aliases_canonical_key", "company_aliases", ["canonical_key"])


def downgrade() -> None:
    op.drop_index("ix_company_aliases_canonical_key", table_name="company_aliases")
    op.drop_table("company_aliases")
