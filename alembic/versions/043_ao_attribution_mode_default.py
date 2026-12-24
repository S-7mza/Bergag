"""Switch ao_details.attribution_mode default from legacy Moins-disant to Decree 2-22-431.

Revision ID: 043_ao_attribution_mode_default
Revises: 042_entity_search_non_company
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op

revision: str = "043_ao_attribution_mode_default"
down_revision: Union[str, None] = "042_entity_search_non_company"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ao_details ALTER COLUMN attribution_mode SET DEFAULT 'Mieux-disante (Art. 43–44)'"
    )
    # Only backfill legacy 'Moins-disant' rows (leave verified 'Mieux-disant' / 'Mieux-disante (Art. 43–44)' untouched).
    op.execute(
        """
        UPDATE ao_details
        SET attribution_mode = 'Mieux-disante (Art. 43–44)'
        WHERE attribution_mode = 'Moins-disant'
          AND COALESCE(procedure_type, 'AOO') IN ('AOO', 'AOOS')
        """
    )
    op.execute(
        """
        UPDATE ao_details
        SET attribution_mode = 'À vérifier (RC)'
        WHERE attribution_mode = 'Moins-disant'
          AND COALESCE(procedure_type, 'AOO') NOT IN ('AOO', 'AOOS')
        """
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE ao_details ALTER COLUMN attribution_mode SET DEFAULT 'Moins-disant'"
    )
