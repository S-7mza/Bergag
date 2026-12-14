"""Multi-tenant foundation: tenants table, tenant-scoped workspaces, and tenant_id FKs.

Revision ID: 019_multi_tenant_foundation
Revises: 018_ao_contract_types
Create Date: 2026-12-14 13:00:00
"""

from typing import Sequence, Union
import uuid

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "019_multi_tenant_foundation"
down_revision: Union[str, None] = "018_ao_contract_types"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_TENANT_UUID = "00000000-0000-0000-0000-000000000001"
DEFAULT_TENANT_SLUG = "bergag-default"


def _add_tenant_fk_column(
    table_name: str,
    *,
    nullable: bool = False,
    fk_name: str | None = None,
    index_name: str | None = None,
) -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if table_name not in inspector.get_table_names():
        return

    cols = {c["name"] for c in inspector.get_columns(table_name)}
    if "tenant_id" not in cols:
        op.add_column(
            table_name,
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True),
        )
        op.execute(
            sa.text(f"UPDATE {table_name} SET tenant_id = :tid WHERE tenant_id IS NULL").bindparams(
                tid=uuid.UUID(DEFAULT_TENANT_UUID)
            )
        )
        if not nullable:
            op.alter_column(table_name, "tenant_id", nullable=False)

    fks = {fk.get("name") for fk in inspector.get_foreign_keys(table_name)}
    target_fk = fk_name or f"fk_{table_name}_tenant_id"
    if target_fk not in fks:
        op.create_foreign_key(
            target_fk,
            table_name,
            "tenants",
            ["tenant_id"],
            ["id"],
            ondelete="CASCADE",
        )

    indexes = {idx.get("name") for idx in inspector.get_indexes(table_name)}
    target_idx = index_name or f"idx_{table_name}_tenant_id"
    if target_idx not in indexes:
        op.create_index(target_idx, table_name, ["tenant_id"])


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names())

    # 1. Create tenants table and seed deterministic default workspace
    if "tenants" not in tables:
        op.create_table(
            "tenants",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("slug", sa.String(length=64), nullable=False, unique=True),
            sa.Column("company_name", sa.String(length=255), nullable=False),
            sa.Column("plan", sa.String(length=32), server_default="pro", nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("company_details", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("settings", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )
        op.create_index("idx_tenants_slug", "tenants", ["slug"], unique=True)

    op.execute(
        sa.text(
            "INSERT INTO tenants (id, slug, company_name, plan, is_active, company_details, settings) "
            "VALUES (:id, :slug, :cname, 'enterprise', true, '{}'::jsonb, '{}'::jsonb) "
            "ON CONFLICT (id) DO NOTHING"
        ).bindparams(
            id=uuid.UUID(DEFAULT_TENANT_UUID),
            slug=DEFAULT_TENANT_SLUG,
            cname="Bergag Workspace",
        )
    )

    # 2. New tenant-scoped tables replacing JSON/filesystem singletons
    if "tender_studies" not in tables:
        op.create_table(
            "tender_studies",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="CASCADE"), nullable=False),
            sa.Column("source_type", sa.String(length=16), server_default="bdc", nullable=False),
            sa.Column("study_status", sa.String(length=32), server_default="pending", nullable=False),
            sa.Column("study_data", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("ai_diagnosis", postgresql.JSONB(), nullable=True),
            sa.Column("study_markdown", sa.Text(), nullable=True),
            sa.Column("created_by_email", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("tenant_id", "portal_id", name="uq_tender_study_tenant_portal"),
        )
        op.create_index("idx_tender_studies_tenant", "tender_studies", ["tenant_id"])
        op.create_index("idx_tender_studies_portal", "tender_studies", ["portal_id"])
        op.create_index("idx_tender_studies_tenant_status", "tender_studies", ["tenant_id", "study_status"])

    if "profile_feedbacks" not in tables:
        op.create_table(
            "profile_feedbacks",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("profile_slug", sa.String(length=128), nullable=False),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("decision", sa.String(length=32), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("keywords", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("buyer_name", sa.Text(), nullable=True),
            sa.Column("category", sa.String(length=64), nullable=True),
            sa.Column("metadata_json", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("created_by_email", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("tenant_id", "profile_slug", "portal_id", name="uq_profile_feedback_tenant_profile_portal"),
        )
        op.create_index("idx_profile_feedbacks_tenant_profile", "profile_feedbacks", ["tenant_id", "profile_slug"])

    if "tuner_states" not in tables:
        op.create_table(
            "tuner_states",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("profile_slug", sa.String(length=128), nullable=False),
            sa.Column("state_data", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("updated_by_email", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.UniqueConstraint("tenant_id", "profile_slug", name="uq_tuner_state_tenant_profile"),
        )
        op.create_index("idx_tuner_states_tenant", "tuner_states", ["tenant_id"])

    if "radar_share_links" not in tables:
        op.create_table(
            "radar_share_links",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("token", sa.String(length=64), nullable=False, unique=True),
            sa.Column("radar_type", sa.String(length=32), nullable=False),
            sa.Column("target_key", sa.String(length=255), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=True),
            sa.Column("created_by_email", sa.String(length=255), nullable=False),
            sa.Column("snapshot_data", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("pin_hash", sa.String(length=128), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("view_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
            sa.Column("last_viewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        )
        op.create_index("idx_radar_share_links_token", "radar_share_links", ["token"], unique=True)
        op.create_index("idx_radar_share_links_tenant_created", "radar_share_links", ["tenant_id", "created_by_email"])

    # 3. Extend users table for tenant membership, platform admin split & DB-backed sector scopes
    if "users" in tables:
        _add_tenant_fk_column("users", nullable=False)
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "is_platform_admin" not in user_cols:
            op.add_column("users", sa.Column("is_platform_admin", sa.Boolean(), server_default=sa.text("false"), nullable=False))
            op.execute(sa.text("UPDATE users SET is_platform_admin = true WHERE lower(email) = 'admin@bergag.ma'"))
        if "token_version" not in user_cols:
            op.add_column("users", sa.Column("token_version", sa.Integer(), server_default=sa.text("1"), nullable=False))
        if "default_profile" not in user_cols:
            op.add_column("users", sa.Column("default_profile", sa.String(length=128), server_default="special_ai_hybrid", nullable=False))
        if "allowed_profiles" not in user_cols:
            op.add_column("users", sa.Column("allowed_profiles", postgresql.JSONB(), server_default=sa.text("'[\"*\"]'::jsonb"), nullable=False))

    # 4. Convert company_profiles.tenant_id from VARCHAR(64) to UUID FK & add profile_slug / cloning metadata
    if "company_profiles" in tables:
        cp_cols = {c["name"]: c for c in inspector.get_columns("company_profiles")}
        if "profile_slug" not in cp_cols:
            op.add_column("company_profiles", sa.Column("profile_slug", sa.String(length=128), nullable=True))
            if conn.dialect.name == "postgresql":
                op.execute(
                    "UPDATE company_profiles SET profile_slug = tenant_id "
                    "WHERE profile_slug IS NULL AND tenant_id IS NOT NULL "
                    "AND tenant_id !~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
                )
        if "tenant_id" in cp_cols and conn.dialect.name == "postgresql":
            col_type_str = str(cp_cols["tenant_id"]["type"]).upper()
            if "UUID" not in col_type_str:
                op.execute(
                    f"ALTER TABLE company_profiles ALTER COLUMN tenant_id TYPE uuid "
                    f"USING (CASE "
                    f"WHEN tenant_id ~* '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$' "
                    f"AND tenant_id <> '00000000-0000-0000-0000-000000000000' "
                    f"THEN tenant_id::uuid ELSE '{DEFAULT_TENANT_UUID}'::uuid END)"
                )
        _add_tenant_fk_column("company_profiles", nullable=False)
        if "parent_slug" not in cp_cols:
            op.add_column("company_profiles", sa.Column("parent_slug", sa.String(length=128), nullable=True))
        cp_uqs = {uq.get("name") for uq in inspector.get_unique_constraints("company_profiles")}
        if "uq_company_profile_tenant_name" not in cp_uqs:
            if conn.dialect.name == "postgresql":
                op.execute(
                    """
                    WITH ranked AS (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY tenant_id, profile_name
                                   ORDER BY
                                       CASE WHEN COALESCE(profile_slug, '') NOT LIKE '%-morocco'
                                             AND COALESCE(profile_slug, '') <> 'hamza-solutions'
                                            THEN 0 ELSE 1 END,
                                       created_at DESC
                               ) AS rn
                        FROM company_profiles
                    )
                    UPDATE company_profiles cp
                    SET profile_name = LEFT(cp.profile_name, 100) || ' [' || LEFT(COALESCE(cp.profile_slug, cp.id::text), 20) || ']'
                    FROM ranked r
                    WHERE cp.id = r.id AND r.rn > 1;
                    """
                )
            op.create_unique_constraint("uq_company_profile_tenant_name", "company_profiles", ["tenant_id", "profile_name"])

    # 5. Tenant FK + tenant-scoped unique constraints on existing multi-tenant tables
    for tbl in (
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
    ):
        _add_tenant_fk_column(tbl, nullable=False)

    _add_tenant_fk_column("email_dispatch_logs", nullable=True)

    # Backfill profile_matches / user_tender_actions tenant_id from company_profiles when present
    if conn.dialect.name == "postgresql":
        op.execute(
            "UPDATE profile_matches pm SET tenant_id = cp.tenant_id "
            "FROM company_profiles cp WHERE pm.profile_id = cp.id AND pm.tenant_id <> cp.tenant_id"
        )
        op.execute(
            "UPDATE user_tender_actions uta SET tenant_id = cp.tenant_id "
            "FROM company_profiles cp WHERE uta.profile_id = cp.id AND uta.tenant_id <> cp.tenant_id"
        )

    # 6. Replace global unique constraints / PKs with tenant-scoped constraints
    if "tender_preparations" in tables:
        uqs = {uq.get("name") for uq in inspector.get_unique_constraints("tender_preparations")}
        if "uq_tender_preparations_portal_id" in uqs:
            op.drop_constraint("uq_tender_preparations_portal_id", "tender_preparations", type_="unique")
        if "uq_tender_preparations_tenant_portal" not in uqs:
            op.create_unique_constraint(
                "uq_tender_preparations_tenant_portal",
                "tender_preparations",
                ["tenant_id", "portal_id"],
            )

    if "profile_alert_subscriptions" in tables:
        uqs = {uq.get("name") for uq in inspector.get_unique_constraints("profile_alert_subscriptions")}
        if "uq_profile_alert_subscription" in uqs:
            op.drop_constraint("uq_profile_alert_subscription", "profile_alert_subscriptions", type_="unique")
        if "uq_tenant_profile_alert_subscription" not in uqs:
            op.create_unique_constraint(
                "uq_tenant_profile_alert_subscription",
                "profile_alert_subscriptions",
                ["tenant_id", "profile_id", "user_email"],
            )

    if "notification_preferences" in tables:
        for uq in inspector.get_unique_constraints("notification_preferences"):
            if uq.get("column_names") == ["user_email"] and uq.get("name"):
                op.drop_constraint(uq["name"], "notification_preferences", type_="unique")
        uqs = {uq.get("name") for uq in inspector.get_unique_constraints("notification_preferences")}
        if "uq_notif_pref_tenant_email" not in uqs:
            op.create_unique_constraint("uq_notif_pref_tenant_email", "notification_preferences", ["tenant_id", "user_email"])

    if "entity_watches" in tables:
        uqs = {uq.get("name") for uq in inspector.get_unique_constraints("entity_watches")}
        if "uq_entity_watch_user_entity" in uqs:
            op.drop_constraint("uq_entity_watch_user_entity", "entity_watches", type_="unique")
        if "uq_entity_watch_tenant_user_entity" not in uqs:
            op.create_unique_constraint(
                "uq_entity_watch_tenant_user_entity",
                "entity_watches",
                ["tenant_id", "user_email", "entity_type", "entity_key"],
            )

    if "notifications" in tables:
        uqs = {uq.get("name") for uq in inspector.get_unique_constraints("notifications")}
        if "uq_notification_user_dedupe" in uqs:
            op.drop_constraint("uq_notification_user_dedupe", "notifications", type_="unique")
        if "uq_notification_tenant_user_dedupe" not in uqs:
            op.create_unique_constraint(
                "uq_notification_tenant_user_dedupe",
                "notifications",
                ["tenant_id", "user_email", "dedupe_key"],
            )

    if "daily_alert_logs" in tables:
        pk = inspector.get_pk_constraint("daily_alert_logs") or {}
        if pk.get("constrained_columns") == ["portal_id"] and pk.get("name"):
            op.drop_constraint(pk["name"], "daily_alert_logs", type_="primary")
            op.create_primary_key("pk_daily_alert_logs_tenant_portal", "daily_alert_logs", ["tenant_id", "portal_id"])

    if "user_tender_actions" in tables:
        uta_cols = {c["name"] for c in inspector.get_columns("user_tender_actions")}
        if "user_email" not in uta_cols:
            op.add_column("user_tender_actions", sa.Column("user_email", sa.String(length=255), nullable=True))
        if "extra_data" not in uta_cols:
            op.add_column("user_tender_actions", sa.Column("extra_data", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False))


def downgrade() -> None:
    for tbl in ("radar_share_links", "tuner_states", "profile_feedbacks", "tender_studies"):
        op.drop_table(tbl)
