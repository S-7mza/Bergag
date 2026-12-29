"""Add server-owned run state, heartbeat, lease, and checkpoint columns to `ai_analysis_runs`.

Phase 2 (DO NOT run on production without explicit approval):
- `run_seq`: monotonic event counter for SSE/polling snapshots.
- `heartbeat_at` / `lease_expires_at` / `worker_id`: detect stopped runs after restarts.
- `progress_json`: structured `stages`, `findings`, `eta_s`, `started_at`.
- `checkpoint_json`: completed stage payloads for resuming from the last finished stage.
- `file_hashes_json`: canonical per-file SHA-256 map for deduplication.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "054_ai_run_server_state"
down_revision = "053_tender_docs_and_overrides"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column(
        "ai_analysis_runs",
        sa.Column("run_seq", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("worker_id", sa.String(length=96), nullable=True),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("progress_json", _JSON, nullable=True),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("checkpoint_json", _JSON, nullable=True),
    )
    op.add_column(
        "ai_analysis_runs",
        sa.Column("file_hashes_json", _JSON, nullable=True),
    )
    op.create_index(
        "idx_ai_analysis_runs_status_lease",
        "ai_analysis_runs",
        ["status", "lease_expires_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_ai_analysis_runs_status_lease", table_name="ai_analysis_runs")
    op.drop_column("ai_analysis_runs", "file_hashes_json")
    op.drop_column("ai_analysis_runs", "checkpoint_json")
    op.drop_column("ai_analysis_runs", "progress_json")
    op.drop_column("ai_analysis_runs", "worker_id")
    op.drop_column("ai_analysis_runs", "lease_expires_at")
    op.drop_column("ai_analysis_runs", "heartbeat_at")
    op.drop_column("ai_analysis_runs", "run_seq")
