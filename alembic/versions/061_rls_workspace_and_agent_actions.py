"""Enable FORCE RLS on workspace_tender_events and standardize agent_actions RLS policy.

Revision ID: 061_rls_workspace_and_agent_actions
Revises: 060_user_auth_google_otp
Create Date: 2027-01-02
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "061_rls_workspace_and_agent_actions"
down_revision: Union[str, None] = "060_user_auth_google_otp"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Enable + FORCE RLS on workspace_tender_events
    op.execute("ALTER TABLE workspace_tender_events ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE workspace_tender_events FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS tenant_isolation_workspace_tender_events ON workspace_tender_events;")
    op.execute(
        """
        CREATE POLICY tenant_isolation_workspace_tender_events ON workspace_tender_events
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

    # 2. Align agent_actions RLS policy with canonical app.current_tenant_id GUC
    op.execute("DROP POLICY IF EXISTS tenant_isolation_agent_actions ON agent_actions;")
    op.execute(
        """
        CREATE POLICY tenant_isolation_agent_actions ON agent_actions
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
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP POLICY IF EXISTS tenant_isolation_workspace_tender_events ON workspace_tender_events;")
    op.execute("ALTER TABLE workspace_tender_events NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE workspace_tender_events DISABLE ROW LEVEL SECURITY;")

    op.execute("DROP POLICY IF EXISTS tenant_isolation_agent_actions ON agent_actions;")
    op.execute(
        """
        CREATE POLICY tenant_isolation_agent_actions ON agent_actions
        FOR ALL
        USING (
            current_setting('app.is_platform_admin', true) = 'true'
            OR (tenant_id)::text = current_setting('app.tenant_id', true)
        );
        """
    )
