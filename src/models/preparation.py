import uuid
from typing import Any, Optional

from sqlalchemy import BigInteger, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID

JSONType = JSON().with_variant(JSONB, "postgresql")


class TenderPreparation(Base, TimestampMixin):
    """Per-tender interactive preparation state (checklist, sourcing BOM, CV alignment & docs)."""

    __tablename__ = "tender_preparations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "portal_id", name="uq_tender_preparations_tenant_portal"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    portal_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    source_type: Mapped[str] = mapped_column(String(16), default="bdc", nullable=False)
    checklist: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    sourcing_items: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    profiles_needed: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    equipment_needed: Mapped[Any] = mapped_column(JSONType, default=list, nullable=False)
    analysis_meta: Mapped[Any] = mapped_column(JSONType, default=dict, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
