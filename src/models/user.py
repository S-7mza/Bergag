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
        "documents:bid_technical_hr", "documents:financial_legal",
        "documents:strict_hr_payroll", "documents:sensitive_hr",
        "documents:verify_finance", "documents:verify_hr", "documents:verify_tech",
    ],
    "analyst": [
        "feed:view", "feed:export", "tender:action", "tender:pricing_calculator",
        "radar:view_all", "radar:view_competitors", "profiles:view", "crawler:telemetry",
        "documents:view", "documents:manage",
        "documents:bid_technical_hr", "documents:financial_legal",
    ],
    "viewer": [
        "feed:view_curated", "tender:view_summary",
        "documents:view",
    ],
}

# Granular Document Permissions managed per functional profile or custom toggle
GRANULAR_DOC_PERMISSIONS = (
    "documents:bid_technical_hr",
    "documents:financial_legal",
    "documents:strict_hr_payroll",
    "documents:verify",
    "documents:verify_finance",
    "documents:verify_hr",
    "documents:verify_tech",
)

# Functional Profile Presets (override document-tier permissions on top of base role)
FUNCTIONAL_ROLE_PRESETS = {
    "dg_admin": [
        "documents:view", "documents:manage", "documents:verify",
        "documents:bid_technical_hr", "documents:financial_legal",
        "documents:strict_hr_payroll", "documents:sensitive_hr",
        "documents:verify_finance", "documents:verify_hr", "documents:verify_tech",
    ],
    "cfo_finance": [
        "documents:view", "documents:manage",
        "documents:financial_legal", "documents:verify_finance",
    ],
    "bid_manager": [
        "documents:view", "documents:manage",
        "documents:bid_technical_hr", "documents:financial_legal",
    ],
    "hr_compliance": [
        "documents:view", "documents:manage",
        "documents:bid_technical_hr", "documents:strict_hr_payroll", "documents:sensitive_hr",
        "documents:verify_hr",
    ],
    "tech_lead": [
        "documents:view", "documents:manage",
        "documents:bid_technical_hr", "documents:verify_tech",
    ],
    "viewer": [
        "documents:view",
    ],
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
    functional_role: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    custom_permissions: Mapped[Optional[List[str]]] = mapped_column(JSONType, nullable=True)
    onboarding_dismissed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    onboarding_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    email_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    verification_deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    google_sub: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True, index=True)
    auth_provider: Mapped[str] = mapped_column(String(32), default="password", nullable=False)

    @property
    def permissions(self) -> List[str]:
        base = list(ROLE_PERMISSIONS.get(self.role, ROLE_PERMISSIONS["viewer"]))
        if self.role == "admin":
            return base
        non_doc = [p for p in base if not p.startswith("documents:")]
        if self.functional_role and self.functional_role in FUNCTIONAL_ROLE_PRESETS:
            doc_perms = list(FUNCTIONAL_ROLE_PRESETS[self.functional_role])
        else:
            doc_perms = [p for p in base if p.startswith("documents:")]
        if isinstance(self.custom_permissions, list):
            # Preserve view/manage from role/preset, apply explicit granular doc toggles
            keep_base_doc = [p for p in doc_perms if p in ("documents:view", "documents:manage")]
            custom_doc = [str(p) for p in self.custom_permissions if str(p).startswith("documents:")]
            if "documents:strict_hr_payroll" in custom_doc and "documents:sensitive_hr" not in custom_doc:
                custom_doc.append("documents:sensitive_hr")
            doc_perms = list(dict.fromkeys(keep_base_doc + custom_doc))
        return list(dict.fromkeys(non_doc + doc_perms))
