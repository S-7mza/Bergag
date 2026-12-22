"""Add agent_actions table (with FORCE RLS) and agent_messages.modality column.

Revision ID: 035_agent_actions_and_modality
Revises: 034_pgvector_offer_embeddings
Create Date: 2026-12-22
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "035_agent_actions_and_modality"
down_revision: Union[str, None] = "034_pgvector_offer_embeddings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _apply_tenant_rls(table_name: str) -> None:
    policy_name = f"tenant_isolation_{table_name}"
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY;")
    op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {table_name};")
    op.execute(
        f"""
        CREATE POLICY {policy_name} ON {table_name}
        FOR ALL
        USING (
            current_setting('app.is_platform_admin', true) = 'true'
            OR tenant_id::text = current_setting('app.tenant_id', true)
        )
        WITH CHECK (
            current_setting('app.is_platform_admin', true) = 'true'
            OR tenant_id::text = current_setting('app.tenant_id', true)
        );
        """
    )


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    json_type = JSONB() if is_pg else sa.JSON()

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "agent_messages" in tables:
        cols = {c["name"] for c in inspector.get_columns("agent_messages")}
        if "modality" not in cols:
            op.add_column(
                "agent_messages",
                sa.Column("modality", sa.String(length=16), nullable=False, server_default="text"),
            )

    if "agent_actions" not in tables:
        op.create_table(
            "agent_actions",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("thread_id", uuid_type, sa.ForeignKey("agent_threads.id", ondelete="CASCADE"), nullable=False),
            sa.Column("message_id", uuid_type, sa.ForeignKey("agent_messages.id", ondelete="SET NULL"), nullable=True),
            sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("kind", sa.String(length=64), nullable=False),
            sa.Column("risk_tier", sa.SmallInteger(), nullable=False, server_default="2"),
            sa.Column("payload_json", json_type, nullable=False),
            sa.Column("diff_json", json_type, nullable=False),
            sa.Column("spoken_summary", sa.Text(), nullable=False, server_default=""),
            sa.Column("readback_hash", sa.String(length=64), nullable=False),
            sa.Column("before_snapshot_json", json_type, nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="proposed"),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("spoken_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=True, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_agent_actions_tenant_id", "agent_actions", ["tenant_id"])
        op.create_index("ix_agent_actions_thread_id", "agent_actions", ["thread_id"])
        op.create_index("ix_agent_actions_status", "agent_actions", ["status"])
        op.create_index("idx_agent_actions_thread_status", "agent_actions", ["thread_id", "status", "created_at"])
        op.create_index("idx_agent_actions_tenant_created", "agent_actions", ["tenant_id", "created_at"])
        if is_pg:
            _apply_tenant_rls("agent_actions")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "agent_actions" in tables:
        op.drop_table("agent_actions")
    if "agent_messages" in tables:
        cols = {c["name"] for c in inspector.get_columns("agent_messages")}
        if "modality" in cols:
            op.drop_column("agent_messages", "modality")
