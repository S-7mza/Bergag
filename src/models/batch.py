from datetime import datetime, timezone
from typing import Any, Optional
from sqlalchemy import Boolean, String, Integer, Float, BigInteger, Text, DateTime, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from src.models.base import Base

class IngestionBatch(Base):
    """
    Persistent ledger record for each ingestion batch run.
    Ensures complete traceability of crawl sessions, ingested volume, quality, and errors.
    """
    __tablename__ = "ingestion_batches"

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    domain: Mapped[str] = mapped_column(String(16), default="bdc", nullable=False, index=True)  # 'bdc' | 'ao' | 'awards' | 'dce'
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False) # 'scheduled', 'manual', 'diagnostic_remediation'
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True) # 'completed', 'completed_with_retries', 'incomplete', 'in_progress', 'missed', 'failed', 'pending'
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    pages_requested: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    pages_completed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cards_scraped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tenders_ingested: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    line_items_extracted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    alerts_dispatched: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quality_score: Mapped[float] = mapped_column(Float, default=95.0, nullable=False)
    errors_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), default="Système (Daemon)", nullable=False)
    first_bdc_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_bdc_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    current_step: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    current_phase: Mapped[str] = mapped_column(String(32), default="completed", nullable=False)
    progress_pct: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    crawl_stop_reason: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    completeness_ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    reconciliation_summary: Mapped[Optional[Any]] = mapped_column(JSONB, nullable=True)
    fencing_token: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    checkpoint_data: Mapped[Optional[Any]] = mapped_column(JSONB, nullable=True)
    checkpoint_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resume_eligible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_resume: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pause_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    resumed_from_batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    events_log: Mapped[Optional[Any]] = mapped_column(JSONB, nullable=True)


class IngestionRetryItem(Base):
    """Persistent PostgreSQL Zero-Loss retry & dead-letter queue for BDC/AO/Awards items, pages, and partitions."""
    __tablename__ = "ingestion_retry_queue"
    __table_args__ = (
        UniqueConstraint("source_type", "unit_type", "unit_key", name="uq_ingestion_retry_unit"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_type: Mapped[str] = mapped_column(String(16), default="bdc", nullable=False, index=True)
    unit_type: Mapped[str] = mapped_column(String(16), default="item", nullable=False, index=True)  # 'item' | 'page' | 'partition'
    unit_key: Mapped[str] = mapped_column(String(128), default="", nullable=False, index=True)
    portal_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    params: Mapped[Optional[Any]] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str] = mapped_column(String(64), default="audit_missing", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False, index=True)  # pending, in_progress, resolved, dead_letter
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    next_retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class IngestionWatermark(Base):
    """Persistent DB scheduler watermarks so daily syncs and digests survive container restarts."""
    __tablename__ = "ingestion_watermarks"

    job_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_run_date: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    last_status: Mapped[str] = mapped_column(String(32), default="idle", nullable=False)
    last_batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    extra: Mapped[Optional[Any]] = mapped_column(JSONB, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
