"""Resumable batch checkpoints, pause/auto-resume flags, and live event timeline

Revision ID: 014_resumable_batch_checkpoints
Revises: 013_ingestion_v2_reliability
Create Date: 2026-12-07 19:25:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "014_resumable_batch_checkpoints"
down_revision: Union[str, None] = "013_ingestion_v2_reliability"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if "ingestion_batches" not in set(inspector.get_table_names()):
        return

    cols = {c["name"] for c in inspector.get_columns("ingestion_batches")}
    if "checkpoint_data" not in cols:
        op.add_column("ingestion_batches", sa.Column("checkpoint_data", postgresql.JSONB(), nullable=True))
    if "checkpoint_updated_at" not in cols:
        op.add_column("ingestion_batches", sa.Column("checkpoint_updated_at", sa.DateTime(timezone=True), nullable=True))
    if "resume_eligible" not in cols:
        op.add_column(
            "ingestion_batches",
            sa.Column("resume_eligible", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )
    if "auto_resume" not in cols:
        op.add_column(
            "ingestion_batches",
            sa.Column("auto_resume", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )
    if "pause_requested" not in cols:
        op.add_column(
            "ingestion_batches",
            sa.Column("pause_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )
    if "resumed_from_batch_id" not in cols:
        op.add_column("ingestion_batches", sa.Column("resumed_from_batch_id", sa.String(64), nullable=True))
    if "events_log" not in cols:
        op.add_column("ingestion_batches", sa.Column("events_log", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    for col in (
        "events_log",
        "resumed_from_batch_id",
        "pause_requested",
        "auto_resume",
        "resume_eligible",
        "checkpoint_updated_at",
        "checkpoint_data",
    ):
        op.drop_column("ingestion_batches", col)
