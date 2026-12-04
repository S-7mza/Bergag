"""Add tender_share_links table for secure read-only sharing

Revision ID: 010_tender_share_links
Revises: 009_tender_preparations
Create Date: 2026-12-04 18:22:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "010_tender_share_links"
down_revision: Union[str, None] = "009_tender_preparations"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "tender_share_links" not in tables:
        op.create_table(
            "tender_share_links",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("token", sa.String(length=64), nullable=False),
            sa.Column("portal_id", sa.Integer(), nullable=False),
            sa.Column("source_type", sa.String(length=16), nullable=False, server_default="bdc"),
            sa.Column("profile_name", sa.String(length=64), nullable=False, server_default="special_ai_hybrid"),
            sa.Column("created_by_email", sa.String(length=255), nullable=False),
            sa.Column("label", sa.String(length=120), nullable=True),
            sa.Column("include_analysis", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("include_documents", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("include_zip_download", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("pin_hash", sa.String(length=128), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("view_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_viewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_tender_share_links_token", "tender_share_links", ["token"], unique=True)
        op.create_index("ix_tender_share_links_portal_id", "tender_share_links", ["portal_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_tender_share_links_portal_id", table_name="tender_share_links")
    op.drop_index("ix_tender_share_links_token", table_name="tender_share_links")
    op.drop_table("tender_share_links")
