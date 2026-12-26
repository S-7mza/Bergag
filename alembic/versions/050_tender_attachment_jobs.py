"""Create tender_attachment_jobs single-flight queue table for linked-doc warming.

Durable Postgres state machine (`FOR UPDATE SKIP LOCKED` + lease timeout):
URL_ONLY | QUEUED | FETCHING | DOWNLOADED | EXTRACTING | INDEXED_EMBEDDED |
DEAD_LINK | WAF_PAUSED | NEEDS_VISION_OCR | FAILED
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "050_tender_attachment_jobs"
down_revision = "049_ao_jal_insights"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS tender_attachment_jobs (
                portal_id BIGINT PRIMARY KEY REFERENCES tenders(portal_id) ON DELETE CASCADE,
                state TEXT NOT NULL DEFAULT 'URL_ONLY',
                source_type TEXT,
                attachment_url TEXT,
                pdf_sha256 TEXT,
                priority INTEGER NOT NULL DEFAULT 100,
                requested_by_portal_id BIGINT,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                next_retry_at TIMESTAMPTZ,
                lease_until TIMESTAMPTZ,
                worker_id TEXT,
                chunks_indexed INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_taj_state_prio_retry ON tender_attachment_jobs (state, priority, next_retry_at)"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_taj_requested_by ON tender_attachment_jobs (requested_by_portal_id)"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_taj_sha256 ON tender_attachment_jobs (pdf_sha256) WHERE pdf_sha256 IS NOT NULL"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS tender_attachment_jobs"))
