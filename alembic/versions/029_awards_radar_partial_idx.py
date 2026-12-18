"""Add partial covering index on awards for fast Radar opportunities & analytics scans.

Revision ID: 029_awards_radar_partial_idx
Revises: 028_contact_and_onboarding
Create Date: 2026-12-18
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "029_awards_radar_partial_idx"
down_revision: Union[str, None] = "028_contact_and_onboarding"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    try:
        bind.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_awards_attr_amt_pub "
                "ON awards (published_at DESC) "
                "INCLUDE (amount_ttc, tender_id, legal_nature_code, sector_slug, winner_key) "
                "WHERE status = 'Attribué' AND amount_ttc > 0"
            )
        )
    except Exception:
        # Fallback without INCLUDE if PostgreSQL version or extension constraint rejects it
        bind.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_awards_attr_amt_pub "
                "ON awards (published_at DESC) "
                "WHERE status = 'Attribué' AND amount_ttc > 0"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.execute(text("DROP INDEX IF EXISTS idx_awards_attr_amt_pub"))
