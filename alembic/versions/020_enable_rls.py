"""Enable PostgreSQL Row-Level Security (FORCE RLS) on all tenant-owned tables.

Revision ID: 020_enable_rls
Revises: 019_multi_tenant_foundation
Create Date: 2026-12-14 13:15:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "020_enable_rls"
down_revision: Union[str, None] = "019_multi_tenant_foundation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TENANT_RLS_TABLES = (
    "users",
    "company_profiles",
    "profile_matches",
    "user_tender_actions",
    "profile_alert_subscriptions",
    "tender_preparations",
    "tender_share_links",
    "notification_preferences",
    "notification_rules",
    "entity_watches",
    "notifications",
    "notification_deliveries",
    "daily_alert_logs",
    "email_dispatch_logs",
    "tender_studies",
    "profile_feedbacks",
    "tuner_states",
    "radar_share_links",
)


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return

    inspector = sa.inspect(conn)
    existing_tables = set(inspector.get_table_names())

    if "tenants" in existing_tables:
        op.execute("ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE tenants FORCE ROW LEVEL SECURITY;")
        op.execute("DROP POLICY IF EXISTS tenant_self_isolation ON tenants;")
        op.execute(
            """
            CREATE POLICY tenant_self_isolation ON tenants
            FOR ALL
            USING (
                current_setting('app.is_platform_admin', true) = 'true'
                OR id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            )
            WITH CHECK (
                current_setting('app.is_platform_admin', true) = 'true'
                OR id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            );
            """
        )

    for tbl in TENANT_RLS_TABLES:
        if tbl not in existing_tables:
            continue
        policy_name = f"tenant_isolation_{tbl}"
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {tbl};")
        op.execute(
            f"""
            CREATE POLICY {policy_name} ON {tbl}
            FOR ALL
            USING (
                current_setting('app.is_platform_admin', true) = 'true'
                OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            )
            WITH CHECK (
                current_setting('app.is_platform_admin', true) = 'true'
                OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            );
            """
        )


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return

    inspector = sa.inspect(conn)
    existing_tables = set(inspector.get_table_names())

    for tbl in TENANT_RLS_TABLES:
        if tbl in existing_tables:
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl};")
            op.execute(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY;")
            op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY;")

    if "tenants" in existing_tables:
        op.execute("DROP POLICY IF EXISTS tenant_self_isolation ON tenants;")
        op.execute("ALTER TABLE tenants NO FORCE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE tenants DISABLE ROW LEVEL SECURITY;")
