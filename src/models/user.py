import uuid
from datetime import datetime
from typing import List, Optional
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from src.models.base import Base, TimestampMixin
from src.models.tenant import DEFAULT_TENANT_ID

JSONType = JSON().with_variant(JSONB, "postgresql")

# Default Permissions Matrix by Role
ROLE_PERMISSIONS = {
    "admin": [
        "feed:view", "feed:export", "tender:action", "tender:pricing_calculator",
        "radar:view_all", "radar:article91_alarms", "profiles:manage",
        "crawler:trigger", "crawler:telemetry", "users:manage",
        "batches:manage", "quality:view", "diagnostic:run",
        "documents:view", "documents:manage", "documents:verify",
        "documents:sensitive_hr", "documents:financial_legal",
    ],
    "analyst": [
        "feed:view", "feed:export", "tender:action", "tender:pricing_calculator",
        "radar:view_all", "radar:view_competitors", "profiles:view", "crawler:telemetry",
        "documents:view", "documents:manage", "documents:financial_legal",
    ],
    "viewer": [
        "feed:view_curated", "tender:view_summary",
        "documents:view",
    ]
}

class User(Base, TimestampMixin):
    """Normalized enterprise user account with RBAC"""
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), default="viewer", nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(128), default="Collaborateur", nullable=False)
    avatar_color: Mapped[str] = mapped_column(String(32), default="emerald", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        index=True,
    )
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    default_profile: Mapped[str] = mapped_column(String(128), default="special_ai_hybrid", nullable=False)
    allowed_profiles: Mapped[List[str]] = mapped_column(JSONType, default=lambda: ["*"], nullable=False)
    onboarding_dismissed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    onboarding_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def permissions(self) -> List[str]:
        return ROLE_PERMISSIONS.get(self.role, ROLE_PERMISSIONS["viewer"])
