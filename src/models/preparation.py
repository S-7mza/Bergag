from typing import Any, Optional

from sqlalchemy import BigInteger, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, TimestampMixin


class TenderPreparation(Base, TimestampMixin):
    """Per-tender interactive preparation state (checklist, sourcing BOM, CV alignment & docs)."""

    __tablename__ = "tender_preparations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    portal_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    source_type: Mapped[str] = mapped_column(String(16), default="bdc", nullable=False)
    checklist: Mapped[Any] = mapped_column(JSONB, default=list, nullable=False)
    sourcing_items: Mapped[Any] = mapped_column(JSONB, default=list, nullable=False)
    profiles_needed: Mapped[Any] = mapped_column(JSONB, default=list, nullable=False)
    equipment_needed: Mapped[Any] = mapped_column(JSONB, default=list, nullable=False)
    analysis_meta: Mapped[Any] = mapped_column(JSONB, default=dict, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
