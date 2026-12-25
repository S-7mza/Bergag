"""Add Company Documents Hub & Procurement Readiness Engine tables with FORCE RLS.

Revision ID: 044_company_documents_hub
Revises: 043_ao_attribution_mode_default
Create Date: 2026-12-25
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "044_company_documents_hub"
down_revision: Union[str, None] = "043_ao_attribution_mode_default"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TENANT_RLS_TABLES = (
    "company_entities",
    "company_sites",
    "company_personnel",
    "company_assets",
    "company_products",
    "doc_folders",
    "company_documents",
    "company_document_versions",
    "doc_folder_links",
    "tender_doc_matches",
    "doc_acquisition_requests",
    "doc_audit_logs",
)


def _apply_tenant_rls_policy(table_name: str) -> None:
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
            OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
        )
        WITH CHECK (
            current_setting('app.is_platform_admin', true) = 'true'
            OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
        );
        """
    )


def _apply_shared_admin_write_policy(table_name: str) -> None:
    read_policy = f"shared_read_{table_name}"
    write_policy = f"platform_admin_write_{table_name}"
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY;")
    op.execute(f"DROP POLICY IF EXISTS {read_policy} ON {table_name};")
    op.execute(f"DROP POLICY IF EXISTS {write_policy} ON {table_name};")
    op.execute(f"CREATE POLICY {read_policy} ON {table_name} FOR SELECT USING (true);")
    op.execute(
        f"""
        CREATE POLICY {write_policy} ON {table_name}
        FOR ALL
        USING (current_setting('app.is_platform_admin', true) = 'true')
        WITH CHECK (current_setting('app.is_platform_admin', true) = 'true');
        """
    )


def _ts_cols() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    json_type = JSONB() if is_pg else sa.JSON()

    op.create_table(
        "company_entities",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_role", sa.String(32), server_default="primary", nullable=False),
        sa.Column("legal_name", sa.String(255), nullable=False),
        sa.Column("legal_form", sa.String(48), server_default="sarl", nullable=False),
        sa.Column("bidder_type", sa.String(48), server_default="standard", nullable=False),
        sa.Column("ice", sa.String(64), server_default="", nullable=False),
        sa.Column("rc", sa.String(64), server_default="", nullable=False),
        sa.Column("rc_ville", sa.String(120), server_default="", nullable=False),
        sa.Column("cnss", sa.String(64), server_default="", nullable=False),
        sa.Column("patente", sa.String(64), server_default="", nullable=False),
        sa.Column("identifiant_fiscal", sa.String(64), server_default="", nullable=False),
        sa.Column("rib", sa.String(80), server_default="", nullable=False),
        sa.Column("address", sa.String(255), server_default="", nullable=False),
        sa.Column("city", sa.String(120), server_default="", nullable=False),
        sa.Column("country", sa.String(64), server_default="MA", nullable=False),
        sa.Column("representant_name", sa.String(180), server_default="", nullable=False),
        sa.Column("representant_qualite", sa.String(120), server_default="Gérant", nullable=False),
        sa.Column("representant_cin", sa.String(40), server_default="", nullable=False),
        sa.Column("email", sa.String(180), server_default="", nullable=False),
        sa.Column("phone", sa.String(64), server_default="", nullable=False),
        sa.Column("capital_mad", sa.String(64), server_default="", nullable=False),
        sa.Column("banque_nom", sa.String(120), server_default="", nullable=False),
        sa.Column("banque_agence", sa.String(120), server_default="", nullable=False),
        sa.Column("sectors", json_type, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("activities", json_type, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("metadata_json", json_type, server_default=sa.text("'{}'"), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_company_entities_tenant_role", "company_entities", ["tenant_id", "entity_role"])
    op.create_index("idx_company_entities_tenant_primary", "company_entities", ["tenant_id", "is_primary"])

    op.create_table(
        "company_sites",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", uuid_type, sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("site_name", sa.String(200), nullable=False),
        sa.Column("site_type", sa.String(64), server_default="branch", nullable=False),
        sa.Column("address", sa.String(255), server_default="", nullable=False),
        sa.Column("city", sa.String(120), server_default="", nullable=False),
        sa.Column("region", sa.String(120), server_default="", nullable=False),
        sa.Column("activities", json_type, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_company_sites_tenant_entity", "company_sites", ["tenant_id", "entity_id"])

    op.create_table(
        "company_personnel",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", uuid_type, sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("full_name", sa.String(200), nullable=False),
        sa.Column("role_title", sa.String(140), server_default="", nullable=False),
        sa.Column("person_category", sa.String(48), server_default="general", nullable=False),
        sa.Column("cin_or_ref", sa.String(64), server_default="", nullable=False),
        sa.Column("cnss_number", sa.String(64), server_default="", nullable=False),
        sa.Column("qualifications", json_type, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("hire_date", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_company_personnel_tenant_entity", "company_personnel", ["tenant_id", "entity_id"])

    op.create_table(
        "company_assets",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", uuid_type, sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("asset_type", sa.String(64), server_default="equipment", nullable=False),
        sa.Column("identifier", sa.String(120), server_default="", nullable=False),
        sa.Column("brand_model", sa.String(160), server_default="", nullable=False),
        sa.Column("sector_code", sa.String(64), server_default="general", nullable=False),
        sa.Column("metadata_json", json_type, server_default=sa.text("'{}'"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_company_assets_tenant_entity", "company_assets", ["tenant_id", "entity_id"])

    op.create_table(
        "company_products",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", uuid_type, sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_name", sa.String(255), nullable=False),
        sa.Column("manufacturer", sa.String(180), server_default="", nullable=False),
        sa.Column("model_ref", sa.String(140), server_default="", nullable=False),
        sa.Column("product_category", sa.String(64), server_default="other", nullable=False),
        sa.Column("registration_number", sa.String(120), server_default="", nullable=False),
        sa.Column("sector_code", sa.String(64), server_default="general", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_company_products_tenant_entity", "company_products", ["tenant_id", "entity_id"])

    op.create_table(
        "doc_folders",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("parent_id", uuid_type, sa.ForeignKey("doc_folders.id", ondelete="SET NULL"), nullable=True),
        sa.Column("taxonomy_code", sa.String(96), nullable=True),
        sa.Column("display_name", sa.String(180), nullable=False),
        sa.Column("description", sa.String(400), server_default="", nullable=False),
        sa.Column("sector_code", sa.String(64), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_system", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        *_ts_cols(),
    )
    op.create_index("idx_doc_folders_tenant_parent", "doc_folders", ["tenant_id", "parent_id"])
    op.create_index("idx_doc_folders_tenant_tax", "doc_folders", ["tenant_id", "taxonomy_code"])

    op.create_table(
        "company_documents",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", uuid_type, sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_type_code", sa.String(96), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("issuing_authority", sa.String(200), server_default="", nullable=False),
        sa.Column("certificate_number", sa.String(128), server_default="", nullable=False),
        sa.Column("language", sa.String(16), server_default="fr", nullable=False),
        sa.Column("sensitivity_level", sa.String(32), server_default="standard", nullable=False),
        sa.Column("scope_type", sa.String(32), server_default="company", nullable=False),
        sa.Column("site_id", uuid_type, sa.ForeignKey("company_sites.id", ondelete="SET NULL"), nullable=True),
        sa.Column("person_id", uuid_type, sa.ForeignKey("company_personnel.id", ondelete="SET NULL"), nullable=True),
        sa.Column("asset_id", uuid_type, sa.ForeignKey("company_assets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("product_id", uuid_type, sa.ForeignKey("company_products.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sector_code", sa.String(64), server_default="general", nullable=False),
        sa.Column("activity_covered", sa.String(255), server_default="", nullable=False),
        sa.Column("geo_scope", sa.String(160), server_default="", nullable=False),
        sa.Column("validity_rule_type", sa.String(48), server_default="no_fixed_expiry_status_check", nullable=False),
        sa.Column("applicable_rule_code", sa.String(96), nullable=True),
        sa.Column("issue_date", sa.Date(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("next_review_date", sa.Date(), nullable=True),
        sa.Column("required_renewal_date", sa.Date(), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("estimated_lead_time_days", sa.Integer(), nullable=True),
        sa.Column("verification_status", sa.String(32), server_default="pending_review", nullable=False),
        sa.Column("verification_method", sa.String(48), server_default="manual", nullable=False),
        sa.Column("verified_by", sa.String(255), nullable=True),
        sa.Column("source_reference", sa.String(255), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("notes", sa.Text(), server_default="", nullable=False),
        sa.Column("metadata_json", json_type, server_default=sa.text("'{}'"), nullable=False),
        sa.Column("current_version_id", uuid_type, nullable=True),
        sa.Column("is_tender_specific", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("source_portal_id", sa.BigInteger(), nullable=True),
        sa.Column("needs_review_reason", sa.Text(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        *_ts_cols(),
    )
    op.create_index("idx_company_docs_tenant_type", "company_documents", ["tenant_id", "document_type_code"])
    op.create_index("idx_company_docs_tenant_entity", "company_documents", ["tenant_id", "entity_id"])
    op.create_index("idx_company_docs_tenant_expiry", "company_documents", ["tenant_id", "expiry_date"])
    op.create_index("idx_company_docs_tenant_status", "company_documents", ["tenant_id", "verification_status"])
    op.create_index("idx_company_docs_source_portal", "company_documents", ["source_portal_id"])

    op.create_table(
        "company_document_versions",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", uuid_type, sa.ForeignKey("company_documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_number", sa.Integer(), server_default="1", nullable=False),
        sa.Column("supersedes_version_id", uuid_type, nullable=True),
        sa.Column("file_name", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(120), server_default="application/octet-stream", nullable=False),
        sa.Column("byte_size", sa.Integer(), server_default="0", nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_rel_path", sa.String(512), nullable=False),
        sa.Column("extracted_text", sa.Text(), nullable=True),
        sa.Column("ai_extracted_json", json_type, server_default=sa.text("'{}'"), nullable=False),
        sa.Column("ai_confidence", sa.Float(), nullable=True),
        sa.Column("uploaded_by", sa.String(255), nullable=True),
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
        sa.UniqueConstraint("document_id", "version_number", name="uq_doc_versions_doc_num"),
    )
    op.create_index("idx_doc_versions_tenant_sha", "company_document_versions", ["tenant_id", "sha256"])
    op.create_index("idx_doc_versions_document", "company_document_versions", ["document_id", "is_current"])

    op.create_table(
        "doc_folder_links",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("folder_id", uuid_type, sa.ForeignKey("doc_folders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", uuid_type, sa.ForeignKey("company_documents.id", ondelete="CASCADE"), nullable=False),
        *_ts_cols(),
        sa.UniqueConstraint("folder_id", "document_id", name="uq_doc_folder_links_pair"),
    )
    op.create_index("idx_doc_folder_links_tenant_doc", "doc_folder_links", ["tenant_id", "document_id"])

    op.create_table(
        "compliance_rules",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("rule_code", sa.String(96), unique=True, nullable=False),
        sa.Column("procedure_type", sa.String(16), server_default="ao", nullable=False),
        sa.Column("document_type_code", sa.String(96), nullable=False),
        sa.Column("title_fr", sa.String(255), nullable=False),
        sa.Column("description_fr", sa.Text(), server_default="", nullable=False),
        sa.Column("bidder_types", json_type, server_default=sa.text("'[\"*\"]'"), nullable=False),
        sa.Column("sectors", json_type, server_default=sa.text("'[\"*\"]'"), nullable=False),
        sa.Column("required_stage", sa.String(32), server_default="bid_submission", nullable=False),
        sa.Column("mandatory_by_default", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("scope_type", sa.String(32), server_default="company", nullable=False),
        sa.Column("validity_rule_type", sa.String(48), server_default="no_fixed_expiry_status_check", nullable=False),
        sa.Column("max_age_days", sa.Integer(), nullable=True),
        sa.Column("reference_event", sa.String(48), server_default="submission_date", nullable=False),
        sa.Column("periodic_review_months", sa.Integer(), nullable=True),
        sa.Column("default_lead_time_days", sa.Integer(), nullable=True),
        sa.Column("source_category", sa.String(32), server_default="legal_rule", nullable=False),
        sa.Column("source_reference", sa.String(255), server_default="", nullable=False),
        sa.Column("source_url", sa.String(512), nullable=True),
        sa.Column("authority_procedure_json", json_type, server_default=sa.text("'{}'"), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=True),
        sa.Column("last_verified_at", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_compliance_rules_proc_doc", "compliance_rules", ["procedure_type", "document_type_code"])

    # Extend existing dossier_requirements (backward-compatible nullable columns)
    with op.batch_alter_table("dossier_requirements") as batch_op:
        batch_op.add_column(sa.Column("procedure_type", sa.String(16), nullable=True))
        batch_op.add_column(sa.Column("required_stage", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("source_category", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("source_clause", sa.String(160), nullable=True))
        batch_op.add_column(sa.Column("document_type_code", sa.String(96), nullable=True))
        batch_op.add_column(sa.Column("entity_scope", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("rule_code", sa.String(96), nullable=True))
        batch_op.add_column(sa.Column("is_conflict", sa.Boolean(), server_default=sa.text("false"), nullable=False))
        batch_op.add_column(sa.Column("conflict_note", sa.Text(), nullable=True))

    op.create_table(
        "tender_doc_matches",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("portal_id", sa.BigInteger(), nullable=False),
        sa.Column("match_key", sa.String(128), nullable=False),
        sa.Column("requirement_id", uuid_type, sa.ForeignKey("dossier_requirements.id", ondelete="SET NULL"), nullable=True),
        sa.Column("rule_code", sa.String(96), nullable=True),
        sa.Column("document_type_code", sa.String(96), nullable=True),
        sa.Column("requirement_label", sa.Text(), nullable=False),
        sa.Column("source_category", sa.String(32), server_default="legal_rule", nullable=False),
        sa.Column("source_ref", sa.String(255), server_default="", nullable=False),
        sa.Column("source_page_clause", sa.String(160), server_default="", nullable=False),
        sa.Column("required_stage", sa.String(32), server_default="bid_submission", nullable=False),
        sa.Column("is_mandatory", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("entity_scope_label", sa.String(255), server_default="Entreprise principale", nullable=False),
        sa.Column("matched_document_id", uuid_type, sa.ForeignKey("company_documents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("matched_version_id", uuid_type, sa.ForeignKey("company_document_versions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("compliance_status", sa.String(48), server_default="missing_from_hub", nullable=False),
        sa.Column("risk_level", sa.String(16), server_default="high", nullable=False),
        sa.Column("evaluated_against_date", sa.Date(), nullable=True),
        sa.Column("evaluated_event", sa.String(48), server_default="submission_date", nullable=False),
        sa.Column("action_type", sa.String(24), server_default="E_legal_review", nullable=False),
        sa.Column("required_action", sa.Text(), server_default="", nullable=False),
        sa.Column("action_deadline", sa.Date(), nullable=True),
        sa.Column("evidence_snapshot_json", json_type, server_default=sa.text("'{}'"), nullable=False),
        *_ts_cols(),
        sa.UniqueConstraint("tenant_id", "portal_id", "match_key", name="uq_tender_doc_match_tenant_portal_key"),
    )
    op.create_index("idx_tender_doc_matches_tenant_portal", "tender_doc_matches", ["tenant_id", "portal_id"])
    op.create_index("idx_tender_doc_matches_doc", "tender_doc_matches", ["matched_document_id"])

    op.create_table(
        "doc_acquisition_requests",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", uuid_type, sa.ForeignKey("company_documents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("entity_id", uuid_type, sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("document_type_code", sa.String(96), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("linked_portal_id", sa.BigInteger(), nullable=True),
        sa.Column("workflow_path", sa.String(24), server_default="B_authority", nullable=False),
        sa.Column("status", sa.String(32), server_default="to_prepare", nullable=False),
        sa.Column("authority_name", sa.String(200), server_default="", nullable=False),
        sa.Column("authority_url", sa.String(512), nullable=True),
        sa.Column("reference_number", sa.String(120), server_default="", nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expected_response_at", sa.Date(), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("lead_time_verified", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("estimated_lead_time_days", sa.Integer(), nullable=True),
        sa.Column("assigned_to", sa.String(255), server_default="", nullable=False),
        sa.Column("checklist_json", json_type, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("draft_file_path", sa.String(512), nullable=True),
        sa.Column("history_json", json_type, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("notes", sa.Text(), server_default="", nullable=False),
        *_ts_cols(),
    )
    op.create_index("idx_doc_acq_tenant_status", "doc_acquisition_requests", ["tenant_id", "status"])
    op.create_index("idx_doc_acq_tenant_portal", "doc_acquisition_requests", ["tenant_id", "linked_portal_id"])

    op.create_table(
        "doc_audit_logs",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_email", sa.String(255), server_default="system", nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(48), nullable=False),
        sa.Column("target_id", sa.String(96), nullable=False),
        sa.Column("before_json", json_type, nullable=True),
        sa.Column("after_json", json_type, nullable=True),
        *_ts_cols(),
    )
    op.create_index("idx_doc_audit_tenant_created", "doc_audit_logs", ["tenant_id", "created_at"])
    op.create_index("idx_doc_audit_target", "doc_audit_logs", ["target_type", "target_id"])

    if is_pg:
        for tbl in TENANT_RLS_TABLES:
            _apply_tenant_rls_policy(tbl)
        _apply_shared_admin_write_policy("compliance_rules")


def downgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    for tbl in (
        "doc_audit_logs",
        "doc_acquisition_requests",
        "tender_doc_matches",
        "compliance_rules",
        "doc_folder_links",
        "company_document_versions",
        "company_documents",
        "doc_folders",
        "company_products",
        "company_assets",
        "company_personnel",
        "company_sites",
        "company_entities",
    ):
        op.drop_table(tbl)

    with op.batch_alter_table("dossier_requirements") as batch_op:
        for col in (
            "conflict_note",
            "is_conflict",
            "rule_code",
            "entity_scope",
            "document_type_code",
            "source_clause",
            "source_category",
            "required_stage",
            "procedure_type",
        ):
            batch_op.drop_column(col)
    if is_pg:
        pass
