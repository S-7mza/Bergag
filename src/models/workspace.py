"""Workspace activity & resume trail model for BDC/AO tenders.

Tracks chronological user/system actions per `(tenant_id, portal_id)` so users never
lose an active consultation across Desktop, Mobile, or PWA navigation.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, JSON, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base
from src.models.tenant import DEFAULT_TENANT_ID

JSONType = JSON().with_variant(JSONB(astext_type=None), "postgresql")


class WorkspaceTenderEvent(Base):
    """Append-only (with smart dedupe) timeline of actions performed on a BDC or AO."""

    __tablename__ = "workspace_tender_events"
    __table_args__ = (
        Index("idx_ws_events_tenant_created", "tenant_id", "created_at"),
        Index("idx_ws_events_tenant_portal_created", "tenant_id", "portal_id", "created_at"),
        Index("idx_ws_events_tenant_type", "tenant_id", "event_type"),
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
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    portal_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tenders.portal_id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    label: Mapped[str] = mapped_column(String(240), nullable=False)
    step_url: Mapped[Optional[str]] = mapped_column(String(320), nullable=True)
    meta: Mapped[Any] = mapped_column(JSONType, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
