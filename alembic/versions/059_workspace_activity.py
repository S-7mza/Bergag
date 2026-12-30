"""Add workspace_tender_events table for cross-device BDC/AO activity & resume trail.

Revision ID: 059_workspace_activity
Revises: 058_user_func_role_perms
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "059_workspace_activity"
down_revision = "058_user_func_role_perms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    uuid_type = postgresql.UUID(as_uuid=True)

    op.create_table(
        "workspace_tender_events",
        sa.Column("id", uuid_type, primary_key=True, nullable=False),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", uuid_type, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_email", sa.String(length=255), nullable=True),
        sa.Column("portal_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_type", sa.String(length=48), nullable=False),
        sa.Column("label", sa.String(length=240), nullable=False),
        sa.Column("step_url", sa.String(length=320), nullable=True),
        sa.Column("meta", json_type, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_ws_events_tenant_created", "workspace_tender_events", ["tenant_id", "created_at"])
    op.create_index(
        "idx_ws_events_tenant_portal_created",
        "workspace_tender_events",
        ["tenant_id", "portal_id", "created_at"],
    )
    op.create_index("idx_ws_events_tenant_type", "workspace_tender_events", ["tenant_id", "event_type"])


def downgrade() -> None:
    op.drop_index("idx_ws_events_tenant_type", table_name="workspace_tender_events")
    op.drop_index("idx_ws_events_tenant_portal_created", table_name="workspace_tender_events")
    op.drop_index("idx_ws_events_tenant_created", table_name="workspace_tender_events")
    op.drop_table("workspace_tender_events")
