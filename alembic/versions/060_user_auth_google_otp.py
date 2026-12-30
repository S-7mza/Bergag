"""Add Google OAuth subject & 12h deferred email OTP verification columns to users.

Revision ID: 060_user_auth_google_otp
Revises: 059_workspace_activity
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "060_user_auth_google_otp"
down_revision = "059_workspace_activity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "users",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("verification_deadline_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("google_sub", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("auth_provider", sa.String(length=32), nullable=False, server_default="password"),
    )
    op.create_index("ix_users_google_sub", "users", ["google_sub"], unique=True)

    # Backfill all existing accounts as verified so zero existing users are disrupted
    op.execute(
        "UPDATE users SET email_verified = true, email_verified_at = COALESCE(created_at, NOW()) "
        "WHERE email_verified = false"
    )


def downgrade() -> None:
    op.drop_index("ix_users_google_sub", table_name="users")
    op.drop_column("users", "auth_provider")
    op.drop_column("users", "google_sub")
    op.drop_column("users", "verification_deadline_at")
    op.drop_column("users", "email_verified_at")
    op.drop_column("users", "email_verified")
