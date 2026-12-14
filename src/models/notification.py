import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID

JSONType = JSON().with_variant(JSONB, "postgresql")


class NotificationPreference(Base, TimestampMixin):
    """Per-user notification channels, quiet hours (Africa/Casablanca), and visit cursor."""

    __tablename__ = "notification_preferences"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_email", name="uq_notif_pref_tenant_email"),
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
    user_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    timezone: Mapped[str] = mapped_column(String(64), default="Africa/Casablanca", nullable=False)
    quiet_hours_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    quiet_start: Mapped[str] = mapped_column(String(5), default="20:00", nullable=False)
    quiet_end: Mapped[str] = mapped_column(String(5), default="07:30", nullable=False)
    p0_bypass_quiet_hours: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    digest_hour: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    email_instant_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    pwa_push_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    webhook_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class NotificationRule(Base, TimestampMixin):
    """Self-service multi-sector alert rule (LinkedIn Job Alerts inspired)."""

    __tablename__ = "notification_rules"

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
    user_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    tier: Mapped[str] = mapped_column(String(24), default="core", nullable=False)  # core | adjacent | radar
    profile_ids: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    source_types: Mapped[Any] = mapped_column(JSONType, default=lambda: ["bdc", "ao"], nullable=False)
    min_score_bdc: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("75.00"), nullable=False)
    min_score_ao: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("65.00"), nullable=False)
    regions: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    min_estimation_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    max_estimation_mad: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    min_hours_to_deadline: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    include_keywords: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    exclude_keywords: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    channels: Mapped[Any] = mapped_column(
        JSONType,
        default=lambda: ["in_app", "pwa_push", "email_digest"],
        nullable=False,
    )
    grouping_mode: Mapped[str] = mapped_column(String(24), default="rollup", nullable=False)  # instant | rollup | digest
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class EntityWatch(Base, TimestampMixin):
    """Follow graph for tenders (auto-followed from pipeline), buyers, and competitors."""

    __tablename__ = "entity_watches"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_email", "entity_type", "entity_key", name="uq_entity_watch_tenant_user_entity"),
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
    user_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(24), nullable=False, index=True)  # tender | buyer | competitor
    entity_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    entity_label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    watch_reason: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)  # auto_pipeline | manual
    muted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Notification(Base, TimestampMixin):
    """Persistent cross-device notification inbox item with Facebook-style rollup & idempotent dedupe."""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_email", "dedupe_key", name="uq_notification_tenant_user_dedupe"),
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
    user_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(8), default="P1", nullable=False, index=True)  # P0 | P1 | P2
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # dossier_outcome | new_match | deadline | radar
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    group_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    grouped_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    portal_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    sector: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[Any] = mapped_column(JSONType, default=dict, nullable=False)
    action_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    deliveries: Mapped[list["NotificationDelivery"]] = relationship(
        "NotificationDelivery",
        back_populates="notification",
        cascade="all, delete-orphan",
    )


class NotificationDelivery(Base):
    """Audit log of multi-channel dispatches per notification."""

    __tablename__ = "notification_deliveries"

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
    notification_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)  # in_app | email_instant | email_digest | pwa_push | webhook
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    notification: Mapped["Notification"] = relationship("Notification", back_populates="deliveries")
