"""Add pgvector Vector(768) embedding columns and HNSW cosine indexes on tenders and awards.

Revision ID: 034_pgvector_offer_embeddings
Revises: 033_supplier_price_evidence
Create Date: 2026-12-21
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "034_pgvector_offer_embeddings"
down_revision: Union[str, None] = "033_supplier_price_evidence"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # Offline SQLite environments skip pgvector DDL gracefully.
        return

    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    for table in ("tenders", "awards"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedding vector(768);")
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedding_model varchar(64);")
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedded_at timestamptz;")

    # Avoid Docker default 64MB /dev/shm exhaustion during parallel HNSW index builds.
    op.execute("SET LOCAL max_parallel_maintenance_workers = 0;")
    op.execute("SET LOCAL maintenance_work_mem = '32MB';")

    # HNSW cosine indexes for sub-15ms hybrid RAG retrieval across full archive
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_tenders_embedding_hnsw
        ON tenders USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_awards_embedding_hnsw
        ON awards USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64);
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP INDEX IF EXISTS ix_awards_embedding_hnsw;")
    op.execute("DROP INDEX IF EXISTS ix_tenders_embedding_hnsw;")

    for table in ("awards", "tenders"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS embedded_at;")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS embedding_model;")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS embedding;")
