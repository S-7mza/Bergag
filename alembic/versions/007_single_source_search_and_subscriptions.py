"""PostgreSQL single-source columns, GIN/pg_trgm search indexes, and per-profile alert subscriptions

Revision ID: 007_single_source_search_and_subscriptions
Revises: 006_add_ao_details
Create Date: 2026-12-02 21:50:00

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "007_single_source_search_and_subscriptions"
down_revision: Union[str, None] = "006_add_ao_details"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    # 1. Enrich profile_matches so AI diagnosis & XYZ drivers live in PostgreSQL
    if "profile_matches" in tables:
        pm_cols = {c["name"] for c in inspector.get_columns("profile_matches")}
        if "ai_matching_rate" not in pm_cols:
            op.add_column("profile_matches", sa.Column("ai_matching_rate", sa.Numeric(5, 2), nullable=True))
        if "ai_diagnosis" not in pm_cols:
            op.add_column("profile_matches", sa.Column("ai_diagnosis", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
        if "xyz_evaluation" not in pm_cols:
            op.add_column("profile_matches", sa.Column("xyz_evaluation", postgresql.JSONB(astext_type=sa.Text()), nullable=True))

    # 2. Per-profile alert subscription table
    if "profile_alert_subscriptions" not in tables:
        op.create_table(
            "profile_alert_subscriptions",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("profile_id", sa.String(128), nullable=False),
            sa.Column("user_email", sa.String(255), nullable=False),
            sa.Column("min_score", sa.Numeric(5, 2), server_default="70.00", nullable=False),
            sa.Column("digest_enabled", sa.Boolean(), server_default="true", nullable=False),
            sa.Column("instant_enabled", sa.Boolean(), server_default="true", nullable=False),
            sa.Column("webhook_url", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("profile_id", "user_email", name="uq_profile_alert_subscription"),
        )
        op.create_index("idx_pas_profile_id", "profile_alert_subscriptions", ["profile_id"])
        op.create_index("idx_pas_user_email", "profile_alert_subscriptions", ["user_email"])

    # 3. PostgreSQL trigram & French FTS GIN indexes (use SAVEPOINT so privilege errors never abort the migration tx)
    if conn.dialect.name == "postgresql":
        try:
            with conn.begin_nested():
                op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        except Exception:
            pass
        for sql in (
            "CREATE INDEX IF NOT EXISTS idx_tenders_title_fts ON tenders USING gin (to_tsvector('french', title))",
            "CREATE INDEX IF NOT EXISTS idx_tenders_title_trgm ON tenders USING gin (title gin_trgm_ops)",
            "CREATE INDEX IF NOT EXISTS idx_awards_title_trgm ON awards USING gin (title_raw gin_trgm_ops)",
            "CREATE INDEX IF NOT EXISTS idx_line_items_designation_trgm ON line_items USING gin (designation gin_trgm_ops)",
        ):
            try:
                with conn.begin_nested():
                    op.execute(sql)
            except Exception:
                pass


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if conn.dialect.name == "postgresql":
        for idx_name in (
            "idx_line_items_designation_trgm",
            "idx_awards_title_trgm",
            "idx_tenders_title_trgm",
            "idx_tenders_title_fts",
        ):
            op.execute(f"DROP INDEX IF EXISTS {idx_name}")

    if "profile_alert_subscriptions" in tables:
        op.drop_index("idx_pas_user_email", table_name="profile_alert_subscriptions")
        op.drop_index("idx_pas_profile_id", table_name="profile_alert_subscriptions")
        op.drop_table("profile_alert_subscriptions")

    if "profile_matches" in tables:
        pm_cols = {c["name"] for c in inspector.get_columns("profile_matches")}
        for col in ("xyz_evaluation", "ai_diagnosis", "ai_matching_rate"):
            if col in pm_cols:
                op.drop_column("profile_matches", col)
