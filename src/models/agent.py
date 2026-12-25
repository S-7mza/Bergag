"""ORM models for the Mostachar AO/BDC Expert Agent (Slice 1 foundation).

All tenant-owned tables carry `tenant_id` and are enforced by PostgreSQL
FORCE ROW LEVEL SECURITY (see `alembic/versions/032_agent_foundation_and_rls_fix.py`).
All JSON columns use `JSON().with_variant(JSONB, "postgresql")` for SQLite test parity.
"""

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
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID

# Portable JSON type (JSONB in PostgreSQL, JSON in SQLite test environments)
JSONType = JSON().with_variant(JSONB, "postgresql")
TSVType = Text().with_variant(TSVECTOR(), "postgresql")
try:
    from pgvector.sqlalchemy import Vector as _PgVector
    EmbeddingType = JSON().with_variant(_PgVector(768), "postgresql")
except Exception:
    EmbeddingType = JSONType


class AgentThread(Base, TimestampMixin):
    """Per-user, per-tenant conversation thread (offer-scoped or general dashboard)."""

    __tablename__ = "agent_threads"
    __table_args__ = (
        Index("idx_agent_threads_tenant_user_portal", "tenant_id", "user_id", "portal_id"),
        Index("idx_agent_threads_tenant_updated", "tenant_id", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    lot_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Persistent 3-layer profile pinning (prevents forgetting who is speaking across threads)
    active_profile_slug: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    profile_snapshot_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    scope_mode: Mapped[str] = mapped_column(String(24), default="offer", nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    active_language: Mapped[str] = mapped_column(String(16), default="fr", nullable=False)
    rolling_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    summary_up_to_msg_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentMessage(Base, TimestampMixin):
    """Append-only message, resumable streaming state, and token/cost ledger per turn."""

    __tablename__ = "agent_messages"
    __table_args__ = (
        UniqueConstraint("thread_id", "idempotency_key", name="uq_agent_messages_thread_idempotency"),
        Index("idx_agent_messages_thread_created", "thread_id", "created_at"),
        Index("idx_agent_messages_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user | assistant | system
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    language: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    script: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Pure formatting/brevity hint ("mobile" | "desktop"); never used as a trust signal
    viewport_hint: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # text | voice
    modality: Mapped[str] = mapped_column(String(16), default="text", nullable=False)
    gate_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    # streaming | done | error | cancelled | refused
    status: Mapped[str] = mapped_column(String(24), default="done", nullable=False)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    thinking_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentCitation(Base, TimestampMixin):
    """Grounded citation record attached to an assistant message."""

    __tablename__ = "agent_citations"
    __table_args__ = (
        Index("idx_agent_citations_message", "message_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    # v3_section | law | dce | radar | evidence | calc
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    page_or_article: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    excerpt_preview: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # VERIFIED | PENDING_REVIEW | INDICATIF | UNVERIFIED
    verification_status: Mapped[str] = mapped_column(String(24), default="INDICATIF", nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class AgentFeedback(Base, TimestampMixin):
    """User thumbs up/down feedback and expert-review flags."""

    __tablename__ = "agent_feedback"
    __table_args__ = (
        Index("idx_agent_feedback_tenant_flagged", "tenant_id", "flagged_for_review"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    rating: Mapped[str] = mapped_column(String(16), nullable=False)  # up | down
    reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    flagged_for_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class AgentKnowledgeGap(Base, TimestampMixin):
    """Questions the agent could not answer with grounded sources."""

    __tablename__ = "agent_knowledge_gaps"
    __table_args__ = (
        Index("idx_agent_gaps_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(48), default="general", nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    missing_info: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="open", nullable=False)


class AgentInjectionEvent(Base, TimestampMixin):
    """Security telemetry log for suspected prompt injections, scope blocks, and path probes."""

    __tablename__ = "agent_injection_events"
    __table_args__ = (
        Index("idx_agent_injection_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    thread_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_threads.id", ondelete="SET NULL"),
        nullable=True,
    )
    message_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    details_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)


class LegalChunk(Base, TimestampMixin):
    """Shared public Moroccan procurement legal corpus (dated, source-linked, review-flagged)."""

    __tablename__ = "legal_chunks"
    __table_args__ = (
        Index("idx_legal_chunks_source_dates", "source_id", "in_force_from", "in_force_to"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    article: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    section_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    version: Mapped[str] = mapped_column(String(32), default="1.0", nullable=False)
    in_force_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    in_force_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    language: Mapped[str] = mapped_column(String(16), default="fr", nullable=False)
    authority_level: Mapped[str] = mapped_column(String(32), default="SECONDARY", nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    verification_status: Mapped[str] = mapped_column(String(24), default="PENDING_REVIEW", nullable=False)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    topic_tags: Mapped[List[str]] = mapped_column(JSONType, default=list, nullable=False)
    source_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)


class AgentAction(Base, TimestampMixin):
    """Server-side action proposal confirmed by user speech (or explicit fallback button).

    The LLM can create proposals; it has NO tool to confirm/apply them.
    """

    __tablename__ = "agent_actions"
    __table_args__ = (
        Index("idx_agent_actions_thread_status", "thread_id", "status", "created_at"),
        Index("idx_agent_actions_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    message_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    # 0=read, 1=reversible draft, 2=dossier/price commit, 3=external/irreversible
    risk_tier: Mapped[int] = mapped_column(SmallInteger, default=2, nullable=False)
    payload_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    diff_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    spoken_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    readback_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    before_snapshot_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    # proposed | spoken | applied | rejected | undone | expired | failed
    status: Mapped[str] = mapped_column(String(24), default="proposed", nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    spoken_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True)


class DceChunk(Base, TimestampMixin):
    """Persistent, tenant-isolated chunk index for cached/OCR'd DCE documents.

    Populated once per `(tenant_id, portal_id, sha256)` so subsequent searches
    and conflict/matrix checks query SQL full-text + optional pgvector instead
    of re-reading and re-chunking the ZIP archive on every turn.
    """

    __tablename__ = "dce_chunks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "portal_id", "sha256", name="uq_dce_chunks_tenant_portal_sha"),
        Index("idx_dce_chunks_tenant_portal", "tenant_id", "portal_id"),
        Index("idx_dce_chunks_portal_file_page", "portal_id", "file_name", "page"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    page: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    chunk_idx: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str] = mapped_column(String(16), default="fr", nullable=False)
    ocr_confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    needs_vision_fallback: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source_trust: Mapped[str] = mapped_column(String(32), default="tenant_browser_upload", nullable=False)
    tsv: Mapped[Optional[str]] = mapped_column(TSVType, nullable=True)
    embedding: Mapped[Optional[Any]] = mapped_column(EmbeddingType, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)


class DossierRequirement(Base, TimestampMixin):
    """Structured requirements matrix row extracted from DCE documents with mandatory citation."""

    __tablename__ = "dossier_requirements"
    __table_args__ = (
        UniqueConstraint("tenant_id", "portal_id", "req_id", name="uq_dossier_req_tenant_portal_req"),
        Index("idx_dossier_req_tenant_portal", "tenant_id", "portal_id"),
        Index("idx_dossier_req_dce_sha", "tenant_id", "portal_id", "dce_sha256"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    req_id: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # eliminatory | mandatory | optional | info
    req_class: Mapped[str] = mapped_column("class", String(24), default="mandatory", nullable=False)
    source_file: Mapped[str] = mapped_column(String(255), nullable=False)
    source_page: Mapped[int] = mapped_column(Integer, nullable=False)
    # ok | to_prove | missing | unknown
    status: Mapped[str] = mapped_column(String(24), default="unknown", nullable=False)
    evidence_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    created_run: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    dce_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Documents Hub integration extensions (all nullable for backward compatibility)
    procedure_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    required_stage: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    source_category: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    source_clause: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    document_type_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    entity_scope: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    rule_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    is_conflict: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    conflict_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class DocumentDraft(Base, TimestampMixin):
    """Persistent conversational document drafting session (resumable across drops/sessions)."""

    __tablename__ = "document_drafts"
    __table_args__ = (
        Index("idx_doc_drafts_tenant_portal_type", "tenant_id", "portal_id", "doc_type"),
        Index("idx_doc_drafts_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    doc_type: Mapped[str] = mapped_column(String(64), nullable=False)
    fields_json: Mapped[Dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    # in_progress | ready | generated | draft_clarification
    status: Mapped[str] = mapped_column(String(32), default="in_progress", nullable=False)


class DossierDecision(Base, TimestampMixin):
    """User-recorded GO/À étudier/NO-GO decision alongside the agent's last suggestion."""

    __tablename__ = "dossier_decisions"
    __table_args__ = (
        Index("idx_dossier_decisions_tenant_portal", "tenant_id", "portal_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    suggested_decision: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    suggested_confidence: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)


class DossierReminder(Base, TimestampMixin):
    """Idempotent Casablanca-time dossier reminder delivered via in-app notification / email digest."""

    __tablename__ = "dossier_reminders"
    __table_args__ = (
        Index("idx_dossier_reminders_tenant_portal", "tenant_id", "portal_id"),
        Index("idx_dossier_reminders_due", "status", "remind_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    document_type_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    offset_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    channel: Mapped[str] = mapped_column(String(32), default="in_app_and_digest", nullable=False)
    # scheduled | delivered | cancelled
    status: Mapped[str] = mapped_column(String(24), default="scheduled", nullable=False)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
