"""Drop unused legacy `tender_embeddings` table (0 rows, superseded by `tenders.embedding`)."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "051_drop_unused_tender_embeddings"
down_revision = "050_tender_attachment_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS tender_embeddings"))


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS tender_embeddings (
                portal_id BIGINT PRIMARY KEY REFERENCES tenders(portal_id) ON DELETE CASCADE,
                embedding vector(768),
                embedded_content_hash VARCHAR(64)
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_tender_embeddings_vector "
            "ON tender_embeddings USING hnsw (embedding vector_cosine_ops)"
        )
    )
