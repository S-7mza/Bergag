import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.models.profile import ProfileAlertSubscription

router = APIRouter(prefix="/api/profiles", tags=["Profile Alert Subscriptions"])


class SubscriptionUpsertRequest(BaseModel):
    user_email: str = Field(..., min_length=3, max_length=255)
    min_score: float = Field(default=70.0, ge=0.0, le=100.0)
    digest_enabled: bool = True
    instant_enabled: bool = True
    webhook_url: Optional[str] = None
    is_active: bool = True

    @field_validator("user_email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@")[-1]:
            raise ValueError("Adresse email invalide")
        return cleaned


@router.get("/{profile_id}/subscriptions")
async def list_profile_subscriptions(
    profile_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Lists per-profile alert recipients and score thresholds within caller tenant."""
    if not user_can_access_profile(user, profile_id):
        raise HTTPException(status_code=403, detail="Accès refusé à ce profil.")
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    stmt = select(ProfileAlertSubscription).where(
        ProfileAlertSubscription.tenant_id == tid,
        ProfileAlertSubscription.profile_id == profile_id,
    )
    if user.role != "admin":
        stmt = stmt.where(ProfileAlertSubscription.user_email == user.email.lower())
    rows = (await session.execute(stmt)).scalars().all()
    if user.role != "admin":
        rows = [r for r in rows if (r.user_email or "").lower() == user.email.lower()]
    return [
        {
            "id": str(r.id),
            "profile_id": r.profile_id,
            "user_email": r.user_email,
            "min_score": float(r.min_score),
            "digest_enabled": r.digest_enabled,
            "instant_enabled": r.instant_enabled,
            "webhook_url": r.webhook_url,
            "is_active": r.is_active,
        }
        for r in rows
    ]


@router.post("/{profile_id}/subscriptions")
async def upsert_profile_subscription(
    profile_id: str,
    req: SubscriptionUpsertRequest,
    user: User = Depends(require_role(["admin"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Creates or updates an alert subscription for a specific sector profile inside caller tenant."""
    if not user_can_access_profile(user, profile_id):
        raise HTTPException(status_code=403, detail="Accès refusé à ce profil.")
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    stmt = select(ProfileAlertSubscription).where(
        ProfileAlertSubscription.tenant_id == tid,
        ProfileAlertSubscription.profile_id == profile_id,
        ProfileAlertSubscription.user_email == str(req.user_email).lower(),
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        row = ProfileAlertSubscription(
            id=uuid.uuid4(),
            tenant_id=tid,
            profile_id=profile_id,
            user_email=str(req.user_email).lower(),
        )
        session.add(row)

    row.min_score = Decimal(f"{req.min_score:.2f}")
    row.digest_enabled = req.digest_enabled
    row.instant_enabled = req.instant_enabled
    row.webhook_url = req.webhook_url
    row.is_active = req.is_active
    await session.commit()
    return {
        "status": "ok",
        "id": str(row.id),
        "profile_id": row.profile_id,
        "user_email": row.user_email,
        "min_score": float(row.min_score),
    }
