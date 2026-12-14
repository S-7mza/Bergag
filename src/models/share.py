import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID


class TenderShareLink(Base, TimestampMixin):
    """Tokenized read-only external share link for an Avis (BDC) or Appel d'Offres (AO)."""

    __tablename__ = "tender_share_links"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    portal_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="bdc")
    profile_name: Mapped[str] = mapped_column(String(64), nullable=False, default="special_ai_hybrid")
    created_by_email: Mapped[str] = mapped_column(String(255), nullable=False)
    label: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    include_analysis: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    include_documents: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    include_zip_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pin_hash: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_viewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
