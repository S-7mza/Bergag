"""Create ao_jal_insights sidecar table with selective vector(768) HNSW index.

Additive, non-destructive migration (leaves ao_jal_extractions untouched).
Only high-signal rows (`extrait_pv`, `annulation`, rejection motifs) receive embeddings.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "049_ao_jal_insights"
down_revision = "048_award_participants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS ao_jal_insights (
                extraction_id UUID PRIMARY KEY REFERENCES ao_jal_extractions(id) ON DELETE CASCADE,
                tender_id BIGINT NOT NULL,
                buyer_slug TEXT,
                doc_type TEXT,
                bidder_count INTEGER,
                rejected_count INTEGER,
                rejection_motifs JSONB NOT NULL DEFAULT '[]'::jsonb,
                cancellation_reason TEXT,
                technical_scores_present BOOLEAN NOT NULL DEFAULT FALSE,
                has_rich_signal BOOLEAN NOT NULL DEFAULT FALSE,
                excerpt TEXT,
                extractor_version TEXT NOT NULL DEFAULT 'jal_intel_v1_regex',
                embedding vector(768),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_ao_jal_insights_tender ON ao_jal_insights (tender_id)"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_ao_jal_insights_buyer ON ao_jal_insights (buyer_slug)"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_ao_jal_insights_rich ON ao_jal_insights (has_rich_signal)"))
    op.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_ao_jal_insights_emb_hnsw
            ON ao_jal_insights USING hnsw (embedding vector_cosine_ops)
            WHERE embedding IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS ao_jal_insights"))
