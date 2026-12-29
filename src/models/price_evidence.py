"""ORM model for reusable, tenant-scoped supplier price evidence.

Shared across Mostachar AI, Prix & Sourcing, Analysis v3, and Excel exports.
Enforced by PostgreSQL FORCE ROW LEVEL SECURITY (migration 033).
"""

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID


class SupplierPriceEvidence(Base, TimestampMixin):
    """Traceable supplier price evidence (manual quotes or grounded Google Search results)."""

    __tablename__ = "supplier_price_evidence"
    __table_args__ = (
        Index("idx_price_ev_tenant_portal", "tenant_id", "portal_id"),
        Index("idx_price_ev_tenant_portal_line", "tenant_id", "portal_id", "line_order"),
        Index("idx_price_ev_tenant_verif", "tenant_id", "verification_status"),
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
    line_order: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    query_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    supplier_name: Mapped[str] = mapped_column(String(255), nullable=False)
    product_title: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    model_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # exact | equivalent | unknown
    match_type: Mapped[str] = mapped_column(String(24), default="unknown", nullable=False)
    price_raw: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(16), default="MAD", nullable=False)
    # HT | TTC | UNKNOWN
    tax_basis: Mapped[str] = mapped_column(String(16), default="UNKNOWN", nullable=False)
    # Deterministically computed in Python only (never by LLM)
    price_ht_normalized: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # in_stock | on_order | out_of_stock | unknown
    availability: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    delivery_included: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    source_domain: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # supplier_quote | authorized_distributor | moroccan_retailer | manufacturer_datasheet | marketplace | google_search_snippet
    source_kind: Mapped[str] = mapped_column(String(32), default="google_search_snippet", nullable=False)
    # b2c_retail | local_wholesale | tier1_distributor | oem_msrp | import_exworks
    price_tier: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Minimum Order Quantity (MOQ) if specified by distributor/wholesaler
    moq: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # VERIFIED_QUOTE | GROUNDED_WEB | SNIPPET_ONLY | USER_ENTERED | REJECTED
    verification_status: Mapped[str] = mapped_column(String(24), default="SNIPPET_ONLY", nullable=False)
    is_selected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    created_by_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
