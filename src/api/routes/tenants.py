"""Tenant workspace self-info and Platform Admin multi-tenant provisioning endpoints."""

from typing import Any, Dict, List, Optional
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.api.auth import (
    User,
    get_current_user,
    hash_password,
    invalidate_auth_user_cache,
    require_platform_admin,
)
from src.core.tenant_context import parse_tenant_uuid
from src.database.session import get_db_session, system_db_session
from src.models.profile import CompanyProfile
from src.models.tenant import DEFAULT_TENANT_ID, DEFAULT_TENANT_SLUG, Tenant
from src.models.user import User as DBUser
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Tenants & Workspaces"])


class CreateTenantRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64)
    company_name: str = Field(..., min_length=2, max_length=255)
    plan: str = Field(default="pro", max_length=32)
    admin_email: Optional[str] = None
    admin_password: Optional[str] = None
    admin_full_name: str = "Administrateur Entreprise"


@router.get("/api/tenant")
async def get_current_tenant(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Returns metadata for the authenticated user's active tenant workspace."""
    tid = parse_tenant_uuid(user.tenant_id)
    try:
        tenant = (
            await session.execute(select(Tenant).where(Tenant.id == tid))
        ).scalar_one_or_none()
        if tenant is not None:
            return {
                "id": str(tenant.id),
                "slug": tenant.slug,
                "company_name": tenant.company_name,
                "plan": tenant.plan,
                "is_active": tenant.is_active,
            }
    except Exception:
        pass
    return {
        "id": str(tid),
        "slug": DEFAULT_TENANT_SLUG if tid == DEFAULT_TENANT_ID else f"tenant-{str(tid)[:8]}",
        "company_name": "Bergag Workspace",
        "plan": "pro",
        "is_active": True,
    }


@router.get("/api/admin/platform/tenants")
async def list_all_tenants(
    admin: User = Depends(require_platform_admin),
) -> List[Dict[str, Any]]:
    """Lists all onboarded SaaS customer tenants (Platform Super-Admin only)."""
    async with system_db_session() as session:
        rows = (await session.execute(select(Tenant).order_by(Tenant.created_at.desc()))).scalars().all()
        return [
            {
                "id": str(t.id),
                "slug": t.slug,
                "company_name": t.company_name,
                "plan": t.plan,
                "is_active": t.is_active,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in rows
        ]


@router.post("/api/admin/platform/tenants", status_code=status.HTTP_201_CREATED)
async def provision_tenant(
    req: CreateTenantRequest,
    admin: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Provisions a new isolated SaaS tenant workspace and optional initial tenant admin."""
    clean_slug = re.sub(r"[^a-z0-9_-]", "-", req.slug.strip().lower()).strip("-_")
    if len(clean_slug) < 2:
        raise HTTPException(status_code=400, detail="Slug tenant invalide.")

    async with system_db_session() as session:
        existing = (
            await session.execute(select(Tenant).where(Tenant.slug == clean_slug))
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(status_code=409, detail=f"Le tenant '{clean_slug}' existe déjà.")

        tenant = Tenant(
            id=uuid.uuid4(),
            slug=clean_slug,
            company_name=req.company_name.strip(),
            plan=req.plan.strip() or "pro",
            is_active=True,
            company_details={"company_name": req.company_name.strip()},
            settings={},
        )
        session.add(tenant)
        await session.flush()

        # Provision default starter CompanyProfile row inside this tenant so pipeline actions have an anchor
        session.add(
            CompanyProfile(
                id=uuid.uuid4(),
                tenant_id=tenant.id,
                profile_slug="special_ai_hybrid",
                profile_name="Solutions Numériques & IA (Profil Hybride Maître)",
                config_yaml="",
                is_active=True,
            )
        )

        created_admin_email: Optional[str] = None
        if req.admin_email and req.admin_password:
            clean_email = req.admin_email.strip().lower()
            existing_usr = (
                await session.execute(select(DBUser).where(DBUser.email == clean_email))
            ).scalar_one_or_none()
            if existing_usr is not None:
                raise HTTPException(status_code=409, detail="L'email administrateur existe déjà.")
            username = re.sub(r"[^a-z0-9._-]", "", clean_email.split("@")[0]) or f"adm_{tenant.id.hex[:6]}"
            session.add(
                DBUser(
                    id=uuid.uuid4(),
                    tenant_id=tenant.id,
                    email=clean_email,
                    username=username,
                    password_hash=hash_password(req.admin_password),
                    full_name=req.admin_full_name.strip() or "Admin Entreprise",
                    role="admin",
                    title="Administrateur Entreprise",
                    avatar_color="emerald",
                    is_active=True,
                    is_platform_admin=False,
                    default_profile="special_ai_hybrid",
                    allowed_profiles=["*"],
                )
            )
            invalidate_auth_user_cache(clean_email)
            created_admin_email = clean_email

        await session.commit()
        return {
            "id": str(tenant.id),
            "slug": tenant.slug,
            "company_name": tenant.company_name,
            "plan": tenant.plan,
            "admin_email": created_admin_email,
        }
