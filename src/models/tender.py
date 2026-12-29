import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional
from sqlalchemy import (
    BigInteger, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer,
    Numeric, String, Text, UniqueConstraint, event, func
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from src.models.base import Base, TimestampMixin

class Buyer(Base, TimestampMixin):
    """Normalized public buyer (commune, ministère, etc.)"""
    __tablename__ = "buyers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), 
        primary_key=True, 
        default=uuid.uuid4
    )
    slug: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    official_name: Mapped[str] = mapped_column(Text, nullable=False)
    buyer_type: Mapped[str] = mapped_column(String(64), nullable=False, default="commune")
    region: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    tenders: Mapped[List["Tender"]] = relationship("Tender", back_populates="buyer")

class Tender(Base, TimestampMixin):
    """Canonical public procurement consultation (BDC or Marché Public)"""
    __tablename__ = "tenders"

    portal_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_type: Mapped[str] = mapped_column(String(32), default="bdc", nullable=False)
    reference: Mapped[str] = mapped_column(String(64), nullable=False)
    compound_natural_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True) # buyer_slug:ref:year
    
    buyer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), 
        ForeignKey("buyers.id", ondelete="RESTRICT"), 
        nullable=False
    )
    
    title: Mapped[str] = mapped_column(Text, nullable=False)
    main_category: Mapped[str] = mapped_column(String(32), nullable=False, default="Fournitures")
    prestation_type: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    execution_location: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    normalized_city: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    normalized_region: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    
    attachment_available: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attachment_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    line_item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_seen_on_portal_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    missing_scan_strikes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    published_at_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    content_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    canonical_tender_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    record_role: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)

    # Precomputed BDC-only caution & enforcement metadata (avoids scanning raw_ingestion_log TOAST)
    bdc_deposit_status: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    bdc_deposit_amount: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    bdc_delivery_channel: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    bdc_basis_hint: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    bdc_enforcement_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    bdc_garantie_excerpt: Mapped[Optional[str]] = mapped_column(String(240), nullable=True)

    buyer: Mapped["Buyer"] = relationship("Buyer", back_populates="tenders")
    line_items: Mapped[List["LineItem"]] = relationship(
        "LineItem", 
        back_populates="tender", 
        cascade="all, delete-orphan",
        order_by="LineItem.item_order"
    )
    award: Mapped[Optional["Award"]] = relationship("Award", back_populates="tender", uselist=False)

class LineItem(Base):
    """Individual line item from tender bill of quantities (Bordereau / Accordion)"""
    __tablename__ = "line_items"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), 
        primary_key=True, 
        default=uuid.uuid4
    )
    tender_id: Mapped[int] = mapped_column(
        BigInteger, 
        ForeignKey("tenders.portal_id", ondelete="CASCADE"), 
        nullable=False,
        index=True
    )
    item_order: Mapped[int] = mapped_column(Integer, nullable=False)
    designation: Mapped[str] = mapped_column(Text, nullable=False)
    technical_specs: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    unit: Mapped[str] = mapped_column(String(32), default="U", nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    tva_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("20.00"), nullable=True)
    warranty_required: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    extracted_brand: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), 
        server_default=func.now(), 
        nullable=False
    )

    tender: Mapped["Tender"] = relationship("Tender", back_populates="line_items")

class Award(Base):
    """Award notice from historical results archive (/bdc/entreprise/consultation/resultat)"""
    __tablename__ = "awards"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), 
        primary_key=True, 
        default=uuid.uuid4
    )
    tender_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, 
        ForeignKey("tenders.portal_id", ondelete="SET NULL"), 
        nullable=True,
        index=True
    )
    compound_ref_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    reference: Mapped[str] = mapped_column(String(64), nullable=False)
    buyer_name_raw: Mapped[str] = mapped_column(Text, nullable=False)
    title_raw: Mapped[str] = mapped_column(Text, nullable=False)
    winner_name: Mapped[str] = mapped_column(Text, nullable=False)
    winner_identifier: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    amount_ttc: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    devis_received_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False) # 'Attribué', 'Infructueux'
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Derived once at write time so every Radar query/aggregate shares ONE definition.
    sector_slug: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    sector_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sector_version: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    sector_source: Mapped[Optional[str]] = mapped_column(String(24), nullable=True, index=True)
    sector_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sector_margin: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sector_runner_up: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    sector_match_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    winner_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    # Source provenance & amount status (nullable for historical rows; never fabricated)
    raw_log_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("raw_ingestion_log.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_category: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    extraction_method: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    amount_status: Mapped[Optional[str]] = mapped_column(String(24), nullable=True, index=True)
    verification_status: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    tax_basis: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, index=True)
    record_lifecycle_status: Mapped[Optional[str]] = mapped_column(String(24), nullable=True, index=True)
    # Canonical Art. 91 legal dimensions (distinct from commercial sector_slug / buyer display name)
    authority_scope_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    legal_nature_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    art91_mapping_version: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    art91_mapping_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    legal_nature_source: Mapped[Optional[str]] = mapped_column(String(24), nullable=True, index=True)
    legal_nature_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    legal_nature_margin: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    legal_nature_runner_up: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    legal_nature_match_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    scraped_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), 
        server_default=func.now(), 
        nullable=False
    )

    tender: Mapped[Optional["Tender"]] = relationship("Tender", back_populates="award")


@event.listens_for(Award, "before_insert")
@event.listens_for(Award, "before_update")
def _enrich_award_before_write(mapper, connection, target) -> None:  # pragma: no cover - thin hook
    """Keeps `sector_slug` / `winner_key` in sync whenever title or winner changes."""
    try:
        from src.engine.award_enrichment import enrich_award
        enrich_award(target)
    except Exception:  # never block ingestion because of enrichment
        pass


class DailyAlertLog(Base):
    """Tracks tenders already included in a 08:00 AM daily digest email per tenant (prevents duplicate alerts)."""
    __tablename__ = "daily_alert_logs"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
        default=uuid.UUID("00000000-0000-0000-0000-000000000001"),
    )
    portal_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ai_score: Mapped[float] = mapped_column(Numeric(5, 2), default=0.0, nullable=False)
    cascade_score: Mapped[float] = mapped_column(Numeric(5, 2), default=0.0, nullable=False)
    digest_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)  # YYYY-MM-DD (Africa/Casablanca)
    recipient_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    last_alerted_deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_alert_reason: Mapped[str] = mapped_column(String(32), default="new", nullable=False)


class EmailDispatchLog(Base):
    """Stores full history and rendered HTML/text content of every email sent by the system."""
    __tablename__ = "email_dispatch_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True,
        default=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        index=True,
    )
    email_type: Mapped[str] = mapped_column(String(32), default="daily_digest", nullable=False, index=True)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="sent", nullable=False, index=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    offers_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    portal_ids: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    html_content: Mapped[str] = mapped_column(Text, nullable=False)
    text_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )


class AoDetail(Base):
    """Extended metadata for formal Appels d'Offres (source_type='ao'), isolated from BDC tables."""
    __tablename__ = "ao_details"

    tender_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ref_consultation: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    org_acronyme: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    procedure_type: Mapped[str] = mapped_column(String(32), default="AOO", nullable=False, index=True)
    procedure_label: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mode_passation_raw: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attribution_mode: Mapped[str] = mapped_column(String(32), default="Mieux-disante (Art. 43–44)", nullable=False)
    contract_form: Mapped[str] = mapped_column(String(32), default="non_determine", nullable=False, index=True)
    is_alloti: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True, index=True)
    lots_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_offre_spontanee: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    ao_type_tags: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    ao_type_meta: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    estimation_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    caution_provisoire_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    lots: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    visite_obligatoire: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    visite_date: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    references_requises: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    dce_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    portal_detail_url: Mapped[str] = mapped_column(Text, nullable=False)
    dce_status: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    dce_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    dce_file_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    dce_last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    dce_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    tender: Mapped["Tender"] = relationship("Tender")


class TenderChangeLog(Base):
    """Immutable field-level audit trail for tender updates (extensions, lot/caution/DCE changes, withdrawals)."""
    __tablename__ = "tender_change_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    portal_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    field_name: Mapped[str] = mapped_column(String(64), nullable=False)
    old_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    new_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )


class TenderOutcome(Base):
    """
    Unified lifecycle & follow-up outcome for a Tender (completed/awarded price,
    infructueux, or cancellation provenance: in_place vs dedicated_notice vs annule_et_remplace).
    """
    __tablename__ = "tender_outcomes"

    tender_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        primary_key=True,
    )
    outcome_status: Mapped[str] = mapped_column(String(32), default="open", nullable=False, index=True)
    award_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("awards.id", ondelete="SET NULL"),
        nullable=True,
    )
    winner_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    awarded_amount_ttc: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    devis_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    awarded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_mode: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)  # in_place | dedicated_notice | annule_et_remplace
    cancellation_source_portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    cancellation_source_ref: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cancellation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    superseded_by_portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    check_source: Mapped[str] = mapped_column(String(32), default="db", nullable=False)
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SourceCoverageLedger(Base):
    """Tracks portal collection coverage by (source_family, fiscal_year) so missing data is never conflated with unpublished notices."""
    __tablename__ = "source_coverage_ledger"
    __table_args__ = (
        UniqueConstraint("source_family", "fiscal_year", name="uq_source_coverage_family_year"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_family: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    records_collected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    date_min: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    date_max: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    coverage_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class AoJalExtraction(Base):
    """Append-only archive of raw AO JAL PDF OCR text & full untouched LLM JSON outputs.

    Enables zero-re-fetch local self-learning, prompt-version A/B comparisons,
    resumable wave runs, and direct AI-agent follow-up Q&A with verbatim provenance.
    """
    __tablename__ = "ao_jal_extractions"
    __table_args__ = (
        Index("idx_ao_jal_ext_tender_created", "tender_id", "created_at"),
        Index("idx_ao_jal_ext_sha_prompt", "pdf_sha256", "prompt_version"),
        Index("idx_ao_jal_ext_outcome_award_dt", "outcome", "award_date"),
        Index("idx_ao_jal_ext_ref_consultation", "ref_consultation"),
        Index("idx_ao_jal_ext_pdf_sha256", "pdf_sha256"),
        Index("idx_ao_jal_ext_raw_json_gin", "raw_json", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tender_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        nullable=False,
    )
    ref_consultation: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pdf_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    pdf_local_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    doc_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    ocr_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ocr_applied: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    extractor_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    model_name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="jal_extract_v1")
    raw_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    outcome: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    winner_names: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    amount_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    tax_basis: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    opening_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    award_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    anchor_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), default=Decimal("0.000000"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class AoAwardLot(Base):
    """Normalized per-lot attribution child table for AO awards.

    Keeps `awards` strictly 1 row per AO (preserving all AO counts, seasonality,
    and buyer/radar parity invariants) while modeling multi-lot / multi-winner
    attributions, partial infructueux lots, Groupements, and audit provenance.
    """
    __tablename__ = "ao_award_lots"
    __table_args__ = (
        Index("idx_ao_award_lots_award_id", "award_id"),
        Index("idx_ao_award_lots_tender_lot", "tender_id", "lot_no"),
        Index("idx_ao_award_lots_winner_key", "winner_key"),
        Index("idx_ao_award_lots_status_tax", "lot_status", "tax_basis"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    award_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("awards.id", ondelete="CASCADE"),
        nullable=False,
    )
    tender_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        nullable=False,
    )
    jal_extraction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ao_jal_extractions.id", ondelete="SET NULL"),
        nullable=True,
    )
    lot_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    lot_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lot_status: Mapped[str] = mapped_column(String(24), nullable=False, default="attribue")
    winner_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    winner_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    is_groupement: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    groupement_members: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    amount_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    tax_basis: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    award_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class CompanyAlias(Base):
    """Canonical company alias registry mapping noisy AO/OCR keys to gold BDC keys.

    Preserves raw `winner_name` provenance on `awards` and `ao_award_lots` while
    unifying duplicate cards across Competitor Radar rankings and 360° dossiers.
    """
    __tablename__ = "company_aliases"

    alias_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    canonical_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    canonical_name: Mapped[str] = mapped_column(String(255), nullable=False)
    match_source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual_admin")
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sector_slug: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class AwardParticipant(Base):
    """Consortium member participation index for zero-double-counting Solo vs Groupement KPIs.

    Stores only consortium (`GROUPEMENT` / `GPT` / `GROUP` / `GR`) members, preserving
    both full face value (`full_contract_mad`) and equal-share estimate (`split_share_mad`).
    """
    __tablename__ = "award_participants"
    __table_args__ = (
        Index("ix_award_participants_canonical_key", "canonical_key"),
        Index("ix_award_participants_award_id", "award_id"),
        Index("ix_award_participants_lot_id", "ao_award_lot_id"),
        Index("ix_award_participants_consortium_key", "consortium_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    award_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("awards.id", ondelete="CASCADE"),
        nullable=False,
    )
    ao_award_lot_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ao_award_lots.id", ondelete="CASCADE"),
        nullable=True,
    )
    canonical_key: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_member_name: Mapped[str] = mapped_column(Text, nullable=False)
    consortium_key: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(24), nullable=False, default="membre")
    member_count: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    full_contract_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    split_share_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    tax_basis: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    sector_slug: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_type: Mapped[str] = mapped_column(String(8), nullable=False, default="ao")
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )



