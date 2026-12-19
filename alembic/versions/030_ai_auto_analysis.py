"""Add ai_runtime_config and ai_analysis_runs tables for hybrid auto-analysis.

Revision ID: 030_ai_auto_analysis
Revises: 029_awards_radar_partial_idx
Create Date: 2026-12-19
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "030_ai_auto_analysis"
down_revision: Union[str, None] = "029_awards_radar_partial_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    json_type = JSONB() if is_pg else sa.JSON()
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "ai_runtime_config" not in tables:
        op.create_table(
            "ai_runtime_config",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column("config_json", json_type, nullable=False),
            sa.Column("updated_by_email", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )

    if "ai_analysis_runs" not in tables:
        op.create_table(
            "ai_analysis_runs",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column(
                "tenant_id",
                uuid_type,
                sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("user_email", sa.String(length=255), nullable=True),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("source_type", sa.String(length=16), nullable=False, server_default="bdc"),
            sa.Column("mode", sa.String(length=16), nullable=False, server_default="auto"),
            sa.Column("model", sa.String(length=128), nullable=True),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("thinking_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
            sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="ok"),
            sa.Column("counted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("content_hash", sa.String(length=64), nullable=True),
            sa.Column("error_code", sa.String(length=64), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("result_summary", sa.Text(), nullable=True),
            sa.Column("result_json", json_type, nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_ai_analysis_runs_tenant_id", "ai_analysis_runs", ["tenant_id"])
        op.create_index("ix_ai_analysis_runs_portal_id", "ai_analysis_runs", ["portal_id"])
        op.create_index(
            "idx_ai_analysis_runs_tenant_created",
            "ai_analysis_runs",
            ["tenant_id", "created_at"],
        )
        op.create_index(
            "idx_ai_analysis_runs_content_hash",
            "ai_analysis_runs",
            ["content_hash"],
        )
        op.create_index(
            "idx_ai_analysis_runs_tenant_counted",
            "ai_analysis_runs",
            ["tenant_id", "counted", "created_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "ai_analysis_runs" in tables:
        op.drop_table("ai_analysis_runs")
    if "ai_runtime_config" in tables:
        op.drop_table("ai_runtime_config")
