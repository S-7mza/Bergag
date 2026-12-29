"""ORM models for automatic Gemini API offer analysis: runtime config and run ledger."""

from datetime import datetime
from typing import Any, Dict, Optional
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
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

# Portable JSON type (JSONB in PostgreSQL, JSON in SQLite test environments)
JSONType = JSON().with_variant(JSONB, "postgresql")

DEFAULT_AI_RUNTIME_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "default_model": "gemini-3.5-flash-lite",
    "ao_model": "gemini-3.5-flash-lite",
    "fallback_model": "gemini-3.5-flash-lite",
    "ao_routing_threshold_mad": 500000.0,
    "temperature": 0.2,
    "thinking_budget": 0,
    "max_output_tokens": 2500,
    "bdc_input_chars": 12000,
    "ao_input_chars": 24000,
    "daily_limit_default": 2,
    "timeout_s": 45,
    "max_concurrency": 3,
    "daily_spend_cap_usd": 2.0,
    "margin_basis": "price",
    "transport_min_mad": 250.0,
    "transport_pct": 0.03,
    "cost_of_money_annual": 0.08,
    "risk_weight": 0.5,
    "tjm_mad": 1500.0,
    "default_prep_days": 0.25,
    # Mostachar Analysis Engine v3.0 feature flags & routing (default stays v2 for safe rollout)
    "engine_version": "v2",
    "v3_enabled_tenants": [],
    "v3_stage1_model": "gemini-3.5-flash-lite",
    "v3_stage2_model": "gemini-3.5-flash-lite",
    "v3_max_output_tokens_stage1": 3500,
    "v3_max_output_tokens_stage2": 2200,
    "legal_verification_date": "2026-12-20",
    "ev_multiple": 1.0,
    # Mostachar AO/BDC Expert Agent feature flags (Slice 1A — default OFF until evals pass)
    "agent_enabled": False,
    "agent_enabled_tenants": [],
    "agent_gate_model": "gemini-3.5-flash-lite",
    "agent_answer_model": "gemini-3.5-flash-lite",
    "agent_deepen_model": "gemini-3.6-flash",
    "agent_fallback_model": "gemini-3.5-flash-lite",
    "agent_thinking_level": None,
    "agent_deepen_prev_answer_chars": 4000,
    "agent_prompt_version": "v1.1",
    "agent_provisional_daily_usd_cap": 1.0,
    # Moving-law regime switch: NEVER globally default to mieux_disant; resolve per tender/RC/regime.
    "ao_award_regime": "unknown",
    # Live Gemini google_search Moroccan supplier price research (off until enabled in admin config)
    "price_research_enabled": False,
    "price_research_model": "gemini-3.6-flash",
    # Unified Grounded Costing & WBS Engine (v3.2) — Moroccan PME internal cost grid (HT/day)
    "cost_grounding_enabled": True,
    "cost_grounding_max_web_queries": 6,
    "bpde_pdf_max_lines": 20,
    "apply_wholesale_channel_bridge": True,
    "fx_to_mad": {"MAD": 1.0, "USD": 10.0, "EUR": 10.8},
    "tjm_grid_ht": {
        "junior": 600.0,
        "confirmed": 1000.0,
        "senior": 1500.0,
        "lead": 2000.0,
    },
    # Gemini Live Audio voice beta (default OFF; must live here so merge_runtime_config preserves them)
    "live_voice_enabled": False,
    "live_voice_admin_enabled": False,
    "live_voice_enabled_tenants": [],
    "agent_live_model": "gemini-2.5-flash-native-audio-preview-12-2025",
    "live_voice_default_voice": "Kore",
    "live_voice_silence_ms": 1400,
    "live_voice_voices": [
        {"id": "Kore", "label": "Kore (F)", "gender": "female"},
        {"id": "Aoede", "label": "Aoede (F)", "gender": "female"},
        {"id": "Puck", "label": "Puck (H)", "gender": "male"},
        {"id": "Charon", "label": "Charon (H)", "gender": "male"},
        {"id": "Fenrir", "label": "Fenrir (H)", "gender": "male"},
    ],
    "similarity_confidence_thresholds": {
        "high_min_n": 6,
        "high_min_sim": 55.0,
        "medium_min_n": 3,
        "medium_min_sim": 40.0,
    },
    # Pricing table versioned per Google Developer API pricing page (checked 2026-12-28).
    # NOTE: gemini-3.6-flash paid tier is $0.75/$3.75 per 1M through 2026-12-31;
    # update to $1.50/$7.50 starting 2027-01-01 per ai.google.dev pricing page.
    "pricing_table_version": "2026-12-28",
    "price_in_per_1m": {
        "gemini-3.6-flash": 0.75,
        "gemini-3.5-flash": 0.75,
        "gemini-3.5-flash-lite": 0.30,
        "gemini-2.5-flash-lite": 0.10,
        "gemini-2.5-flash": 0.30,
        "gemini-2.0-flash-lite": 0.075,
        "gemini-2.0-flash": 0.10,
    },
    "price_out_per_1m": {
        "gemini-3.6-flash": 3.75,
        "gemini-3.5-flash": 3.75,
        "gemini-3.5-flash-lite": 2.50,
        "gemini-2.5-flash-lite": 0.40,
        "gemini-2.5-flash": 2.50,
        "gemini-2.0-flash-lite": 0.30,
        "gemini-2.0-flash": 0.40,
    },
}


class AiRuntimeConfig(Base, TimestampMixin):
    """Singleton platform-level configuration for automatic API analysis."""

    __tablename__ = "ai_runtime_config"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    config_json: Mapped[Dict[str, Any]] = mapped_column(
        JSONType, default=lambda: dict(DEFAULT_AI_RUNTIME_CONFIG), nullable=False
    )
    updated_by_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class AiAnalysisRun(Base, TimestampMixin):
    """Audit & quota ledger for every automatic API offer analysis attempt."""

    __tablename__ = "ai_analysis_runs"
    __table_args__ = (
        Index("idx_ai_analysis_runs_tenant_created", "tenant_id", "created_at"),
        Index("idx_ai_analysis_runs_content_hash", "content_hash"),
        Index("idx_ai_analysis_runs_tenant_counted", "tenant_id", "counted", "created_at"),
        Index("idx_ai_analysis_runs_status_lease", "status", "lease_expires_at"),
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
    user_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    source_type: Mapped[str] = mapped_column(String(16), default="bdc", nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default="auto", nullable=False)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    thinking_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # status: queued | running | stopped | incomplete | ok | error | cancelled | cache_hit | quota_blocked | spend_cap_blocked
    status: Mapped[str] = mapped_column(String(32), default="ok", nullable=False)
    counted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Phase 2 server-owned run state, heartbeat, lease & resumable checkpoints
    run_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_id: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    progress_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    checkpoint_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    file_hashes_json: Mapped[Optional[Dict[str, str]]] = mapped_column(JSONType, nullable=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    schema_version: Mapped[str] = mapped_column(String(8), default="v2", nullable=False)
    # Separated lifecycle vs provenance status (Blueprint v3 A-1)
    # publication_status: DRAFT | REVIEW_REQUIRED | READY_FOR_HUMAN_APPROVAL | APPROVED | SUPERSEDED
    publication_status: Mapped[str] = mapped_column(String(32), default="DRAFT", nullable=False)
    # verification_status: LEGACY_UNVERIFIED | CURRENT | REVALIDATED
    verification_status: Mapped[str] = mapped_column(String(32), default="CURRENT", nullable=False)
    gate_results_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    snapshot_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stage_metrics: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class OfferEvidenceDocument(Base, TimestampMixin):
    """Per-tenant dynamic document evidence register for Mostachar Analysis Engine v3.0."""

    __tablename__ = "offer_evidence_documents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "portal_id", "document_id", name="uq_offer_evidence_tenant_portal_doc"),
        Index("idx_offer_evidence_tenant_portal", "tenant_id", "portal_id"),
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
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    document_id: Mapped[str] = mapped_column(String(64), nullable=False)
    document_name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(48), nullable=False, default="submission")
    requirement_status: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    evidence_status: Mapped[str] = mapped_column(String(32), nullable=False, default="NOT_PROVIDED")
    issuer: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    ref_number: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    issued_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    expires_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    file_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    verified_by_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
