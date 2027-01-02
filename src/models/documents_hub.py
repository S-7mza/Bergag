"""ORM models for the Company Documents Hub & Procurement Readiness Engine.

All tenant-owned tables carry `tenant_id` (UUID FK -> tenants.id) and are enforced
by PostgreSQL FORCE ROW LEVEL SECURITY (`alembic/versions/044_company_documents_hub.py`).
All JSON columns use `JSON().with_variant(JSONB, "postgresql")` for SQLite test parity.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID

JSONType = JSON().with_variant(JSONB, "postgresql")


class CompanyEntity(Base, TimestampMixin):
    """Legal entity belonging to a tenant (primary company, subsidiary, consortium member, subcontractor)."""

    __tablename__ = "company_entities"
    __table_args__ = (
        Index("idx_company_entities_tenant_role", "tenant_id", "entity_role"),
        Index("idx_company_entities_tenant_primary", "tenant_id", "is_primary"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    # primary | subsidiary | consortium_member | subcontractor
    entity_role: Mapped[str] = mapped_column(String(32), default="primary", nullable=False)
    legal_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # sarl | sarl_au | sa | auto_entrepreneur | cooperative | public_establishment | foreign | other
    legal_form: Mapped[str] = mapped_column(String(48), default="sarl", nullable=False)
    # standard | auto_entrepreneur | cooperative | public_establishment | foreign | consortium
    bidder_type: Mapped[str] = mapped_column(String(48), default="standard", nullable=False)
    ice: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    rc: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    rc_ville: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    cnss: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    patente: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    identifiant_fiscal: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    rib: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    address: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    city: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    country: Mapped[str] = mapped_column(String(64), default="MA", nullable=False)
    representant_name: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    representant_qualite: Mapped[str] = mapped_column(String(120), default="Gérant", nullable=False)
    representant_cin: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    email: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    phone: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    capital_mad: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    banque_nom: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    banque_agence: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    sectors: Mapped[List[str]] = mapped_column(JSONType, default=list, nullable=False)
    activities: Mapped[List[str]] = mapped_column(JSONType, default=list, nullable=False)
    metadata_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class CompanySite(Base, TimestampMixin):
    """Physical establishment, branch, warehouse, kitchen, clinic, or lab tied to a legal entity."""

    __tablename__ = "company_sites"
    __table_args__ = (
        Index("idx_company_sites_tenant_entity", "tenant_id", "entity_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    site_name: Mapped[str] = mapped_column(String(200), nullable=False)
    site_type: Mapped[str] = mapped_column(String(64), default="branch", nullable=False)
    address: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    city: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    region: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    activities: Mapped[List[str]] = mapped_column(JSONType, default=list, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class CompanyPersonnel(Base, TimestampMixin):
    """Employee, signatory, security agent, food handler, or qualified technical expert."""

    __tablename__ = "company_personnel"
    __table_args__ = (
        Index("idx_company_personnel_tenant_entity", "tenant_id", "entity_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    role_title: Mapped[str] = mapped_column(String(140), default="", nullable=False)
    # signatory | technical_expert | security_agent | food_handler | driver | auditor | general
    person_category: Mapped[str] = mapped_column(String(48), default="general", nullable=False)
    cin_or_ref: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    cnss_number: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    qualifications: Mapped[List[str]] = mapped_column(JSONType, default=list, nullable=False)
    hire_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class CompanyAsset(Base, TimestampMixin):
    """Vehicle, lifting machine, calibration instrument, or regulated equipment."""

    __tablename__ = "company_assets"
    __table_args__ = (
        Index("idx_company_assets_tenant_entity", "tenant_id", "entity_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # vehicle | refrigerated_vehicle | non_insulated_food_vehicle | lifting_equipment | lab_instrument | machinery | other
    asset_type: Mapped[str] = mapped_column(String(64), default="equipment", nullable=False)
    identifier: Mapped[str] = mapped_column(String(120), default="", nullable=False)  # plate / serial number
    brand_model: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    sector_code: Mapped[str] = mapped_column(String(64), default="general", nullable=False)
    metadata_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class CompanyProduct(Base, TimestampMixin):
    """Specific product, medical device, telecom terminal, or OEM-supplied model."""

    __tablename__ = "company_products"
    __table_args__ = (
        Index("idx_company_products_tenant_entity", "tenant_id", "entity_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    manufacturer: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    model_ref: Mapped[str] = mapped_column(String(140), default="", nullable=False)
    # medical_device | pharmaceutical | telecom_terminal | it_hardware | food_product | other
    product_category: Mapped[str] = mapped_column(String(64), default="other", nullable=False)
    registration_number: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    sector_code: Mapped[str] = mapped_column(String(64), default="general", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class DocFolder(Base, TimestampMixin):
    """User-renamable folder decoupled from internal immutable `taxonomy_code`."""

    __tablename__ = "doc_folders"
    __table_args__ = (
        Index("idx_doc_folders_tenant_parent", "tenant_id", "parent_id"),
        Index("idx_doc_folders_tenant_tax", "tenant_id", "taxonomy_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    parent_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("doc_folders.id", ondelete="SET NULL"), nullable=True
    )
    taxonomy_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    display_name: Mapped[str] = mapped_column(String(180), nullable=False)
    description: Mapped[str] = mapped_column(String(400), default="", nullable=False)
    sector_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    dossier_meta: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class CompanyDocument(Base, TimestampMixin):
    """Logical structured evidence document (distinct from tender requirements and file versions)."""

    __tablename__ = "company_documents"
    __table_args__ = (
        Index("idx_company_docs_tenant_type", "tenant_id", "document_type_code"),
        Index("idx_company_docs_tenant_entity", "tenant_id", "entity_id"),
        Index("idx_company_docs_tenant_expiry", "tenant_id", "expiry_date"),
        Index("idx_company_docs_tenant_status", "tenant_id", "verification_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_type_code: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    issuing_authority: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    certificate_number: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    language: Mapped[str] = mapped_column(String(16), default="fr", nullable=False)
    # standard | financial_legal | sensitive_hr
    sensitivity_level: Mapped[str] = mapped_column(String(32), default="standard", nullable=False)

    # Scope binding
    # company | person | vehicle | product | site | activity | lot
    scope_type: Mapped[str] = mapped_column(String(32), default="company", nullable=False)
    site_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_sites.id", ondelete="SET NULL"), nullable=True
    )
    person_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_personnel.id", ondelete="SET NULL"), nullable=True
    )
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_assets.id", ondelete="SET NULL"), nullable=True
    )
    product_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_products.id", ondelete="SET NULL"), nullable=True
    )
    sector_code: Mapped[str] = mapped_column(String(64), default="general", nullable=False)
    activity_covered: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    geo_scope: Mapped[str] = mapped_column(String(160), default="", nullable=False)

    # Lifecycle dates & rules
    # fixed_expiry | max_age_from_event | periodic_review | recurring_compliance |
    # event_driven | tender_specific | contract_period | no_fixed_expiry_status_check |
    # issuer_dependent | scoped_entity
    validity_rule_type: Mapped[str] = mapped_column(String(48), default="no_fixed_expiry_status_check", nullable=False)
    applicable_rule_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    issue_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    effective_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    expiry_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    next_review_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    required_renewal_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    estimated_lead_time_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Governance & verification
    # confirmed | unconfirmed | expired | superseded | rejected | pending_review | not_applicable
    verification_status: Mapped[str] = mapped_column(String(32), default="pending_review", nullable=False)
    verification_method: Mapped[str] = mapped_column(String(48), default="manual", nullable=False)
    verified_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_reference: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    metadata_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    # Current immutable file version pointer (UUID string/FK kept soft to avoid circular FK on SQLite DDL)
    current_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Tender-specific files must NEVER silently leak as reusable company certificates
    is_tender_specific: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source_portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    needs_review_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class CompanyDocumentVersion(Base, TimestampMixin):
    """Immutable stored file version for a CompanyDocument (never overwritten on renewal)."""

    __tablename__ = "company_document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_number", name="uq_doc_versions_doc_num"),
        Index("idx_doc_versions_tenant_sha", "tenant_id", "sha256"),
        Index("idx_doc_versions_document", "document_id", "is_current"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    supersedes_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream", nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    storage_rel_path: Mapped[str] = mapped_column(String(512), nullable=False)
    extracted_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_extracted_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    ai_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    uploaded_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class DocFolderLink(Base, TimestampMixin):
    """Many-to-many link allowing one canonical document in multiple folder views without duplication."""

    __tablename__ = "doc_folder_links"
    __table_args__ = (
        UniqueConstraint("folder_id", "document_id", name="uq_doc_folder_links_pair"),
        Index("idx_doc_folder_links_tenant_doc", "tenant_id", "document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    folder_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("doc_folders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )


class ComplianceRule(Base, TimestampMixin):
    """Shared versioned Moroccan procurement compliance rulebook (readable by all tenants, admin-writable)."""

    __tablename__ = "compliance_rules"
    __table_args__ = (
        Index("idx_compliance_rules_proc_doc", "procedure_type", "document_type_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rule_code: Mapped[str] = mapped_column(String(96), unique=True, nullable=False, index=True)
    # ao | bdc | both
    procedure_type: Mapped[str] = mapped_column(String(16), default="ao", nullable=False)
    document_type_code: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    title_fr: Mapped[str] = mapped_column(String(255), nullable=False)
    description_fr: Mapped[str] = mapped_column(Text, default="", nullable=False)
    bidder_types: Mapped[List[str]] = mapped_column(JSONType, default=lambda: ["*"], nullable=False)
    sectors: Mapped[List[str]] = mapped_column(JSONType, default=lambda: ["*"], nullable=False)
    # bid_submission | provisional_award | pre_mobilisation | execution | renewal
    required_stage: Mapped[str] = mapped_column(String(32), default="bid_submission", nullable=False)
    mandatory_by_default: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    scope_type: Mapped[str] = mapped_column(String(32), default="company", nullable=False)
    validity_rule_type: Mapped[str] = mapped_column(String(48), default="no_fixed_expiry_status_check", nullable=False)
    max_age_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # submission_date | award_delivery_date | bdc_confirmation_date | contract_start | execution_cycle
    reference_event: Mapped[str] = mapped_column(String(48), default="submission_date", nullable=False)
    periodic_review_months: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    default_lead_time_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # legal_rule | authority_requirement | tender_specific | observed_practice | internal_policy
    source_category: Mapped[str] = mapped_column(String(32), default="legal_rule", nullable=False)
    source_reference: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    source_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    authority_procedure_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    effective_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_verified_at: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class TenderDocMatch(Base, TimestampMixin):
    """Persisted compliance matrix row joining a tender requirement to a matched vault document version."""

    __tablename__ = "tender_doc_matches"
    __table_args__ = (
        UniqueConstraint("tenant_id", "portal_id", "match_key", name="uq_tender_doc_match_tenant_portal_key"),
        Index("idx_tender_doc_matches_tenant_portal", "tenant_id", "portal_id"),
        Index("idx_tender_doc_matches_doc", "matched_document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    match_key: Mapped[str] = mapped_column(String(128), nullable=False)
    requirement_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("dossier_requirements.id", ondelete="SET NULL"), nullable=True
    )
    rule_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    document_type_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    requirement_label: Mapped[str] = mapped_column(Text, nullable=False)
    source_category: Mapped[str] = mapped_column(String(32), default="legal_rule", nullable=False)
    source_ref: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    source_page_clause: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    required_stage: Mapped[str] = mapped_column(String(32), default="bid_submission", nullable=False)
    is_mandatory: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    entity_scope_label: Mapped[str] = mapped_column(String(255), default="Entreprise principale", nullable=False)

    matched_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_documents.id", ondelete="SET NULL"), nullable=True
    )
    matched_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_document_versions.id", ondelete="SET NULL"), nullable=True
    )
    # 13 canonical statuses from specification
    compliance_status: Mapped[str] = mapped_column(String(48), default="missing_from_hub", nullable=False)
    # critical | high | medium | low
    risk_level: Mapped[str] = mapped_column(String(16), default="high", nullable=False)
    evaluated_against_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    evaluated_event: Mapped[str] = mapped_column(String(48), default="submission_date", nullable=False)
    # A_generate | B_authority | C_private_issuer | D_internal_prep | E_legal_review
    action_type: Mapped[str] = mapped_column(String(24), default="E_legal_review", nullable=False)
    required_action: Mapped[str] = mapped_column(Text, default="", nullable=False)
    action_deadline: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    evidence_snapshot_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)


class DocAcquisitionRequest(Base, TimestampMixin):
    """Guided issuance/renewal application tracker (never fabricates official certificates)."""

    __tablename__ = "doc_acquisition_requests"
    __table_args__ = (
        Index("idx_doc_acq_tenant_status", "tenant_id", "status"),
        Index("idx_doc_acq_tenant_portal", "tenant_id", "linked_portal_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_documents.id", ondelete="SET NULL"), nullable=True
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True
    )
    document_type_code: Mapped[str] = mapped_column(String(96), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    linked_portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    # A_generate | B_authority | C_private_issuer | D_internal_prep | E_legal_review
    workflow_path: Mapped[str] = mapped_column(String(24), default="B_authority", nullable=False)
    # to_prepare | ready_for_submission | submitted | awaiting_info | under_review | issued | rejected | cancelled
    status: Mapped[str] = mapped_column(String(32), default="to_prepare", nullable=False)
    authority_name: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    authority_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    reference_number: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expected_response_at: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    lead_time_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    estimated_lead_time_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assigned_to: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    checklist_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSONType, default=list, nullable=False)
    draft_file_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    history_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSONType, default=list, nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)


class DocAuditLog(Base, TimestampMixin):
    """Append-only audit trail for document uploads, edits, renewals, deletions, and compliance decisions."""

    __tablename__ = "doc_audit_logs"
    __table_args__ = (
        Index("idx_doc_audit_tenant_created", "tenant_id", "created_at"),
        Index("idx_doc_audit_target", "target_type", "target_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    actor_email: Mapped[str] = mapped_column(String(255), default="system", nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(48), nullable=False)
    target_id: Mapped[str] = mapped_column(String(96), nullable=False)
    before_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    after_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
