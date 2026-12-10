"""Add notification center tables (preferences, rules, entity watches, notifications, deliveries)

Revision ID: 015_notification_center
Revises: 014_resumable_batch_checkpoints
Create Date: 2026-12-10 20:50:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "015_notification_center"
down_revision: Union[str, None] = "014_resumable_batch_checkpoints"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names())

    if "notification_preferences" not in tables:
        op.create_table(
            "notification_preferences",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("user_email", sa.String(255), nullable=False, unique=True),
            sa.Column("timezone", sa.String(64), server_default="Africa/Casablanca", nullable=False),
            sa.Column("quiet_hours_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("quiet_start", sa.String(5), server_default="20:00", nullable=False),
            sa.Column("quiet_end", sa.String(5), server_default="07:30", nullable=False),
            sa.Column("p0_bypass_quiet_hours", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("digest_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("digest_hour", sa.Integer(), server_default=sa.text("8"), nullable=False),
            sa.Column("email_instant_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("pwa_push_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("webhook_url", sa.Text(), nullable=True),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )
        op.create_index("idx_notif_prefs_email", "notification_preferences", ["user_email"])

    if "notification_rules" not in tables:
        op.create_table(
            "notification_rules",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("user_email", sa.String(255), nullable=False),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("tier", sa.String(24), server_default="core", nullable=False),
            sa.Column("profile_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("source_types", postgresql.JSONB(), server_default=sa.text("'[\"bdc\",\"ao\"]'::jsonb"), nullable=False),
            sa.Column("min_score_bdc", sa.Numeric(5, 2), server_default=sa.text("75.00"), nullable=False),
            sa.Column("min_score_ao", sa.Numeric(5, 2), server_default=sa.text("65.00"), nullable=False),
            sa.Column("regions", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("min_estimation_mad", sa.Numeric(15, 2), nullable=True),
            sa.Column("max_estimation_mad", sa.Numeric(15, 2), nullable=True),
            sa.Column("min_hours_to_deadline", sa.Integer(), server_default=sa.text("24"), nullable=False),
            sa.Column("include_keywords", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("exclude_keywords", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("channels", postgresql.JSONB(), server_default=sa.text("'[\"in_app\",\"pwa_push\",\"email_digest\"]'::jsonb"), nullable=False),
            sa.Column("grouping_mode", sa.String(24), server_default="rollup", nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )
        op.create_index("idx_notif_rules_email", "notification_rules", ["user_email"])

    if "entity_watches" not in tables:
        op.create_table(
            "entity_watches",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("user_email", sa.String(255), nullable=False),
            sa.Column("entity_type", sa.String(24), nullable=False),
            sa.Column("entity_key", sa.String(255), nullable=False),
            sa.Column("entity_label", sa.String(255), nullable=True),
            sa.Column("watch_reason", sa.String(32), server_default="manual", nullable=False),
            sa.Column("muted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("user_email", "entity_type", "entity_key", name="uq_entity_watch_user_entity"),
        )
        op.create_index("idx_entity_watches_email", "entity_watches", ["user_email"])
        op.create_index("idx_entity_watches_type_key", "entity_watches", ["entity_type", "entity_key"])

    if "notifications" not in tables:
        op.create_table(
            "notifications",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("user_email", sa.String(255), nullable=False),
            sa.Column("priority", sa.String(8), server_default="P1", nullable=False),
            sa.Column("category", sa.String(32), nullable=False),
            sa.Column("event_type", sa.String(64), nullable=False),
            sa.Column("dedupe_key", sa.String(255), nullable=False),
            sa.Column("group_key", sa.String(255), nullable=True),
            sa.Column("grouped_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="SET NULL"), nullable=True),
            sa.Column("source_type", sa.String(16), nullable=True),
            sa.Column("sector", sa.String(128), nullable=True),
            sa.Column("title", sa.String(512), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("payload", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("action_url", sa.String(512), nullable=True),
            sa.Column("is_read", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("user_email", "dedupe_key", name="uq_notification_user_dedupe"),
        )
        op.create_index("idx_notifications_user_unread", "notifications", ["user_email", "is_read", "created_at"])
        op.create_index("idx_notifications_group_key", "notifications", ["group_key"])
        op.create_index("idx_notifications_portal_id", "notifications", ["portal_id"])

    if "notification_deliveries" not in tables:
        op.create_table(
            "notification_deliveries",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("notification_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("notifications.id", ondelete="CASCADE"), nullable=False),
            sa.Column("channel", sa.String(32), nullable=False),
            sa.Column("status", sa.String(32), server_default="pending", nullable=False),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )
        op.create_index("idx_notif_deliveries_notif_id", "notification_deliveries", ["notification_id"])


def downgrade() -> None:
    for tbl in (
        "notification_deliveries",
        "notifications",
        "entity_watches",
        "notification_rules",
        "notification_preferences",
    ):
        op.drop_table(tbl)
