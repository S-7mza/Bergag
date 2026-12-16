"""Multi-tenant domain models (tenants and tenant-scoped workspaces/ledgers)."""

from datetime import datetime
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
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

# Portable JSON type (JSONB in PostgreSQL, JSON in SQLite test environments)
JSONType = JSON().with_variant(JSONB, "postgresql")

# Deterministic UUID for the initial/default single-tenant workspace backfill
DEFAULT_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_TENANT_SLUG = "bergag-default"


class Tenant(Base, TimestampMixin):
    """SaaS customer workspace / organization."""

    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    plan: Mapped[str] = mapped_column(String(32), default="pro", nullable=False)
    plan_status: Mapped[str] = mapped_column(String(32), default="launch_free", nullable=False)
    trial_ends_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cohort: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    billing_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    billing_cycle: Mapped[str] = mapped_column(String(16), default="annual", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Legal/tax/banking profile replacing singleton data/company_profile.json
    company_details: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    settings: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)


class TenderStudy(Base, TimestampMixin):
    """Per-tenant AI diagnosis, expert study status, and enriched brief metadata for a tender."""

    __tablename__ = "tender_studies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "portal_id", name="uq_tender_study_tenant_portal"),
        Index("idx_tender_studies_tenant_status", "tenant_id", "study_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_type: Mapped[str] = mapped_column(String(16), default="bdc", nullable=False)
    study_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    study_data: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    ai_diagnosis: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    study_markdown: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class ProfileFeedback(Base, TimestampMixin):
    """Per-tenant sector/tender user feedback replacing data/sector_feedback.json & user_feedback.json."""

    __tablename__ = "profile_feedbacks"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "profile_slug",
            "portal_id",
            name="uq_profile_feedback_tenant_profile_portal",
        ),
        Index("idx_profile_feedbacks_tenant_profile", "tenant_id", "profile_slug"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    profile_slug: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    keywords: Mapped[List[str]] = mapped_column(JSONType, default=list, nullable=False)
    buyer_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    created_by_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class TunerState(Base, TimestampMixin):
    """Per-tenant active learning swipe & weight state replacing data/tuner_ledger.json."""

    __tablename__ = "tuner_states"
    __table_args__ = (
        UniqueConstraint("tenant_id", "profile_slug", name="uq_tuner_state_tenant_profile"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    profile_slug: Mapped[str] = mapped_column(String(128), nullable=False)
    state_data: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    updated_by_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class RadarShareLink(Base, TimestampMixin):
    """Per-tenant Radar 360 share snapshot replacing data/radar_shares.json."""

    __tablename__ = "radar_share_links"
    __table_args__ = (
        Index("idx_radar_share_links_tenant_created", "tenant_id", "created_by_email"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    token: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    radar_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_key: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by_email: Mapped[str] = mapped_column(String(255), nullable=False)
    snapshot_data: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    pin_hash: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_viewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class TenantUsageMonthly(Base, TimestampMixin):
    """Per-tenant monthly usage counters for B2B SaaS quota & ROI telemetry."""

    __tablename__ = "tenant_usage_monthly"
    __table_args__ = (
        UniqueConstraint("tenant_id", "period_ym", name="uq_tenant_usage_period"),
        Index("idx_tenant_usage_tenant_period", "tenant_id", "period_ym"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    period_ym: Mapped[str] = mapped_column(String(7), nullable=False)
    ai_diagnoses_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    bid_packs_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    dce_extractions_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class TenantBillingRequest(Base, TimestampMixin):
    """B2B invoice / bank transfer / purchase order subscription upgrade requests."""

    __tablename__ = "tenant_billing_requests"
    __table_args__ = (
        Index("idx_tenant_billing_req_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    requested_by_email: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_plan: Mapped[str] = mapped_column(String(32), default="pro_pme", nullable=False)
    billing_cycle: Mapped[str] = mapped_column(String(16), default="annual", nullable=False)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ice: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    contact_phone: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    payment_method: Mapped[str] = mapped_column(String(32), default="virement", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    invoice_ref: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class B2BContactRequest(Base, TimestampMixin):
    """Public commercial demonstration & B2B inquiry submissions (/contact)."""

    __tablename__ = "b2b_contact_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    contact_name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    phone: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    preferred_channel: Mapped[str] = mapped_column(String(32), default="demo_visio", nullable=False)
    activity_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="new", nullable=False)
    source_page: Mapped[str] = mapped_column(String(64), default="/contact", nullable=False)
