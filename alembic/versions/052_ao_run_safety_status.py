"""Add separated publication/verification status & gate snapshot columns to `ai_analysis_runs`.

Blueprint v3 — Phase A (A-1):
- Separates `publication_status` (lifecycle) from `verification_status` (provenance).
- Marks existing `source_type = 'ao'` rows as `LEGACY_UNVERIFIED` / `REVIEW_REQUIRED`
  without deleting any historical data.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "052_ao_run_safety_status"
down_revision = "051_drop_tender_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ai_analysis_runs",
        sa.Column("publication_status", sa.String(length=32), nullable=False, server_default="DRAFT"),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("verification_status", sa.String(length=32), nullable=False, server_default="CURRENT"),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column(
            "gate_results_json",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("snapshot_sha256", sa.String(length=64), nullable=True),
    )
    # Mark all pre-v3-safety AO analyses as LEGACY_UNVERIFIED / REVIEW_REQUIRED (never delete).
    op.execute(
        sa.text(
            """
            UPDATE ai_analysis_runs
            SET verification_status = 'LEGACY_UNVERIFIED',
                publication_status = 'REVIEW_REQUIRED'
            WHERE lower(source_type) = 'ao'
            """
        )
    )


def downgrade() -> None:
    op.drop_column("ai_analysis_runs", "snapshot_sha256")
    op.drop_column("ai_analysis_runs", "gate_results_json")
    op.drop_column("ai_analysis_runs", "verification_status")
    op.drop_column("ai_analysis_runs", "publication_status")
