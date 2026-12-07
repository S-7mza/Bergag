"""Ingestion v2 reliability columns, page/partition retry units, DCE state, and tender_change_log

Revision ID: 013_ingestion_v2_reliability
Revises: 012_dossier_followup_outcomes
Create Date: 2026-12-07 19:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "013_ingestion_v2_reliability"
down_revision: Union[str, None] = "012_dossier_followup_outcomes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_names(inspector, table_name: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table_name)}


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names())

    if "ingestion_batches" in tables:
        cols = _col_names(inspector, "ingestion_batches")
        if "domain" not in cols:
            op.add_column("ingestion_batches", sa.Column("domain", sa.String(16), server_default="bdc", nullable=False))
            op.create_index("ix_ingestion_batches_domain", "ingestion_batches", ["domain"])
        if "crawl_stop_reason" not in cols:
            op.add_column("ingestion_batches", sa.Column("crawl_stop_reason", sa.String(64), nullable=True))
        if "completeness_ratio" not in cols:
            op.add_column("ingestion_batches", sa.Column("completeness_ratio", sa.Float(), nullable=True))
        if "reconciliation_summary" not in cols:
            op.add_column("ingestion_batches", sa.Column("reconciliation_summary", postgresql.JSONB(), nullable=True))
        if "fencing_token" not in cols:
            op.add_column("ingestion_batches", sa.Column("fencing_token", sa.BigInteger(), nullable=True))

    if "ingestion_retry_queue" in tables:
        cols = _col_names(inspector, "ingestion_retry_queue")
        if "unit_type" not in cols:
            op.add_column("ingestion_retry_queue", sa.Column("unit_type", sa.String(16), server_default="item", nullable=False))
            op.create_index("ix_ingestion_retry_queue_unit_type", "ingestion_retry_queue", ["unit_type"])
        if "unit_key" not in cols:
            op.add_column("ingestion_retry_queue", sa.Column("unit_key", sa.String(128), server_default="", nullable=False))
            op.execute("UPDATE ingestion_retry_queue SET unit_key = CAST(portal_id AS VARCHAR) WHERE unit_key = '' AND portal_id IS NOT NULL")
            op.create_index("ix_ingestion_retry_queue_unit_key", "ingestion_retry_queue", ["unit_key"])
        if "params" not in cols:
            op.add_column("ingestion_retry_queue", sa.Column("params", postgresql.JSONB(), nullable=True))
        op.alter_column("ingestion_retry_queue", "portal_id", existing_type=sa.BigInteger(), nullable=True)

        uqs = {u["name"] for u in inspector.get_unique_constraints("ingestion_retry_queue")}
        if "uq_ingestion_retry_source_portal" in uqs:
            op.drop_constraint("uq_ingestion_retry_source_portal", "ingestion_retry_queue", type_="unique")
        if "uq_ingestion_retry_unit" not in uqs:
            op.create_unique_constraint("uq_ingestion_retry_unit", "ingestion_retry_queue", ["source_type", "unit_type", "unit_key"])

    if "tenders" in tables:
        cols = _col_names(inspector, "tenders")
        if "last_seen_on_portal_at" not in cols:
            op.add_column("tenders", sa.Column("last_seen_on_portal_at", sa.DateTime(timezone=True), nullable=True))
        if "missing_scan_strikes" not in cols:
            op.add_column("tenders", sa.Column("missing_scan_strikes", sa.Integer(), server_default="0", nullable=False))
        if "published_at_verified" not in cols:
            op.add_column("tenders", sa.Column("published_at_verified", sa.Boolean(), server_default=sa.text("false"), nullable=False))
        if "content_fingerprint" not in cols:
            op.add_column("tenders", sa.Column("content_fingerprint", sa.String(64), nullable=True))

        # Safe E7 backfill: expire past-deadline active rows (1h grace), never touching awarded/cancelled
        op.execute(
            "UPDATE tenders SET status = 'closed' "
            "WHERE status = 'active' AND deadline_at < (NOW() - INTERVAL '1 hour')"
        )

    if "ao_details" in tables:
        cols = _col_names(inspector, "ao_details")
        if "dce_status" not in cols:
            op.add_column("ao_details", sa.Column("dce_status", sa.String(32), server_default="none", nullable=False))
        if "dce_sha256" not in cols:
            op.add_column("ao_details", sa.Column("dce_sha256", sa.String(64), nullable=True))
        if "dce_file_size" not in cols:
            op.add_column("ao_details", sa.Column("dce_file_size", sa.BigInteger(), nullable=True))
        if "dce_last_error" not in cols:
            op.add_column("ao_details", sa.Column("dce_last_error", sa.Text(), nullable=True))
        if "dce_updated_at" not in cols:
            op.add_column("ao_details", sa.Column("dce_updated_at", sa.DateTime(timezone=True), nullable=True))

    if "daily_alert_logs" in tables:
        cols = _col_names(inspector, "daily_alert_logs")
        if "last_alerted_deadline_at" not in cols:
            op.add_column("daily_alert_logs", sa.Column("last_alerted_deadline_at", sa.DateTime(timezone=True), nullable=True))
        if "last_alert_reason" not in cols:
            op.add_column("daily_alert_logs", sa.Column("last_alert_reason", sa.String(32), server_default="new", nullable=False))

    if "tender_change_log" not in tables:
        op.create_table(
            "tender_change_log",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("portal_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="CASCADE"), nullable=False),
            sa.Column("batch_id", sa.String(64), nullable=True),
            sa.Column("field_name", sa.String(64), nullable=False),
            sa.Column("old_value", sa.Text(), nullable=True),
            sa.Column("new_value", sa.Text(), nullable=True),
            sa.Column("detected_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_tender_change_log_portal_id", "tender_change_log", ["portal_id"])
        op.create_index("ix_tender_change_log_detected_at", "tender_change_log", ["detected_at"])


def downgrade() -> None:
    op.drop_index("ix_tender_change_log_detected_at", table_name="tender_change_log")
    op.drop_index("ix_tender_change_log_portal_id", table_name="tender_change_log")
    op.drop_table("tender_change_log")
