"""Zero-loss ingestion retry queue and persistent scheduler watermarks

Revision ID: 008_zero_loss_ingestion
Revises: 007_single_source_search
Create Date: 2026-12-03 13:30:00

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "008_zero_loss_ingestion"
down_revision: Union[str, None] = "007_single_source_search"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "ingestion_retry_queue" not in tables:
        op.create_table(
            "ingestion_retry_queue",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("source_type", sa.String(16), server_default="bdc", nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("reason", sa.String(64), server_default="audit_missing", nullable=False),
            sa.Column("status", sa.String(24), server_default="pending", nullable=False),
            sa.Column("retry_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("max_retries", sa.Integer(), server_default="5", nullable=False),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("source_type", "portal_id", name="uq_ingestion_retry_source_portal"),
        )
        op.create_index("idx_irq_status_next_retry", "ingestion_retry_queue", ["status", "next_retry_at"])
        op.create_index("idx_irq_portal_id", "ingestion_retry_queue", ["portal_id"])

    if "ingestion_watermarks" not in tables:
        op.create_table(
            "ingestion_watermarks",
            sa.Column("job_key", sa.String(64), primary_key=True),
            sa.Column("last_run_date", sa.String(16), nullable=True),
            sa.Column("last_status", sa.String(32), server_default="idle", nullable=False),
            sa.Column("last_batch_id", sa.String(64), nullable=True),
            sa.Column("extra", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "ingestion_watermarks" in tables:
        op.drop_table("ingestion_watermarks")
    if "ingestion_retry_queue" in tables:
        op.drop_index("idx_irq_portal_id", table_name="ingestion_retry_queue")
        op.drop_index("idx_irq_status_next_retry", table_name="ingestion_retry_queue")
        op.drop_table("ingestion_retry_queue")
