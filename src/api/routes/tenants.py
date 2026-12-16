"""Tenant workspace self-info and Platform Admin multi-tenant provisioning endpoints."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import (
    User,
    get_current_user,
    hash_password,
    invalidate_auth_user_cache,
    require_platform_admin,
    require_role,
)
from src.core.entitlements import PLAN_CATALOG, get_tenant_entitlements, resolve_tenant_entitlements
from src.core.tenant_context import parse_tenant_uuid
from src.database.session import get_db_session, system_db_session
from src.models.preparation import TenderPreparation
from src.models.profile import CompanyProfile, UserTenderAction
from src.models.tenant import (
    B2BContactRequest,
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_SLUG,
    Tenant,
    TenantBillingRequest,
)
from src.models.user import User as DBUser

router = APIRouter(tags=["Tenants & Workspaces"])


class CreateTenantRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64)
    company_name: str = Field(..., min_length=2, max_length=255)
    plan: str = Field(default="pro", max_length=32)
    admin_email: Optional[str] = None
    admin_password: Optional[str] = None
    admin_full_name: str = "Administrateur Entreprise"


class BillingRequestPayload(BaseModel):
    requested_plan: str = Field(default="pro_pme", pattern="^(pro_pme|enterprise)$")
    billing_cycle: str = Field(default="annual", pattern="^(monthly|annual)$")
    company_name: str = Field(..., min_length=2, max_length=255)
    ice: str = Field(default="", max_length=64)
    contact_phone: str = Field(default="", max_length=40)
    payment_method: str = Field(default="rencontre", pattern="^(rencontre|email|virement|cheque|bon_commande|carte)$")
    notes: str = Field(default="", max_length=1000)


class PlatformPlanUpdateRequest(BaseModel):
    plan: str = Field(..., pattern="^(starter_free|launch_free|pro_pme|enterprise)$")
    plan_status: Optional[str] = Field(default=None, pattern="^(launch_free|trialing|active|free_tier|suspended)$")
    extend_trial_days: Optional[int] = Field(default=None, ge=1, le=365)
    billing_request_id: Optional[str] = None
    invoice_ref: Optional[str] = Field(default=None, max_length=64)


@router.get("/api/tenant")
async def get_current_tenant(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Returns metadata and active entitlements for the authenticated user's tenant workspace."""
    tid = parse_tenant_uuid(user.tenant_id)
    entitlements = await get_tenant_entitlements(session, tid)
    try:
        tenant = (
            await session.execute(select(Tenant).where(Tenant.id == tid))
        ).scalar_one_or_none()
        if isinstance(tenant, Tenant):
            return {
                "id": str(tenant.id),
                "slug": tenant.slug,
                "company_name": tenant.company_name,
                "plan": tenant.plan,
                "plan_status": tenant.plan_status,
                "trial_ends_at": tenant.trial_ends_at.isoformat() if tenant.trial_ends_at else None,
                "cohort": tenant.cohort,
                "billing_cycle": tenant.billing_cycle,
                "is_active": tenant.is_active,
                "entitlements": entitlements.model_dump(),
            }
    except Exception:
        pass
    return {
        "id": str(tid),
        "slug": DEFAULT_TENANT_SLUG if tid == DEFAULT_TENANT_ID else f"tenant-{str(tid)[:8]}",
        "company_name": "Bergag Workspace",
        "plan": entitlements.effective_plan,
        "plan_status": entitlements.plan_status,
        "trial_ends_at": entitlements.trial_ends_at,
        "cohort": entitlements.cohort,
        "billing_cycle": "annual",
        "is_active": True,
        "entitlements": entitlements.model_dump(),
    }


@router.get("/api/tenant/onboarding-status")
async def get_tenant_onboarding_status(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Returns progressive B2B company setup checklist, ROI counters, and workspace entitlements."""
    tid = parse_tenant_uuid(user.tenant_id)
    entitlements = await get_tenant_entitlements(session, tid)

    details: Dict[str, Any] = {}
    company_name = "Mon Entreprise"
    try:
        tenant = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if isinstance(tenant, Tenant):
            company_name = tenant.company_name
            details = tenant.company_details if isinstance(tenant.company_details, dict) else {}
    except Exception:
        pass

    has_ice = bool(str(details.get("ice") or "").strip())
    has_rc = bool(str(details.get("rc") or "").strip())
    legal_ready = has_ice and has_rc

    prep_count = 0
    pipeline_count = 0
    active_users = entitlements.usage.get("active_users_count", 1)
    try:
        prep_res = (
            await session.execute(
                select(func.count(TenderPreparation.id)).where(TenderPreparation.tenant_id == tid)
            )
        ).scalar_one_or_none()
        if isinstance(prep_res, int):
            prep_count = prep_res
        pipe_res = (
            await session.execute(
                select(func.count(UserTenderAction.id)).where(UserTenderAction.tenant_id == tid)
            )
        ).scalar_one_or_none()
        if isinstance(pipe_res, int):
            pipeline_count = pipe_res
    except Exception:
        pass

    first_bid_or_team = prep_count > 0 or pipeline_count > 0 or active_users > 1
    steps = [
        {
            "key": "sector_configured",
            "title": "Secteur métier activé",
            "done": True,
            "href": "/profil",
        },
        {
            "key": "legal_profile_ready",
            "title": "Fiche légale ICE & RC (auto-remplissage DCE)",
            "done": legal_ready,
            "href": "/admin/profil-entreprise",
        },
        {
            "key": "first_bid_or_team",
            "title": "1er dossier suivi ou collaborateur invité",
            "done": first_bid_or_team,
            "href": "/admin/equipe" if user.role == "admin" else "/pipeline",
        },
    ]
    done_count = sum(1 for s in steps if s["done"])
    return {
        "company_name": company_name,
        "completed_steps": done_count,
        "total_steps": len(steps),
        "all_completed": done_count == len(steps),
        "legal_profile_ready": legal_ready,
        "steps": steps,
        "roi": {
            "preparations_count": prep_count,
            "pipeline_actions_count": pipeline_count,
            "active_users": active_users,
        },
        "entitlements": entitlements.model_dump(),
        "plans": PLAN_CATALOG,
    }


@router.get("/api/tenant/billing-requests")
async def list_tenant_billing_requests(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Lists invoice / bank transfer upgrade requests for the caller's tenant workspace."""
    tid = parse_tenant_uuid(user.tenant_id)
    rows = (
        await session.execute(
            select(TenantBillingRequest)
            .where(TenantBillingRequest.tenant_id == tid)
            .order_by(TenantBillingRequest.created_at.desc())
        )
    ).scalars().all()
    return [
        {
            "id": str(r.id),
            "requested_by_email": r.requested_by_email,
            "requested_plan": r.requested_plan,
            "billing_cycle": r.billing_cycle,
            "company_name": r.company_name,
            "ice": r.ice,
            "payment_method": r.payment_method,
            "status": r.status,
            "invoice_ref": r.invoice_ref,
            "notes": r.notes,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.post("/api/tenant/billing-requests", status_code=status.HTTP_201_CREATED)
async def create_tenant_billing_request(
    req: BillingRequestPayload,
    user: User = Depends(require_role(["admin"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Records a B2B Devis / Facture / Virement subscription request for the caller's tenant."""
    tid = parse_tenant_uuid(user.tenant_id)
    req_id = uuid.uuid4()
    row = TenantBillingRequest(
        id=req_id,
        tenant_id=tid,
        requested_by_email=user.email,
        requested_plan=req.requested_plan,
        billing_cycle=req.billing_cycle,
        company_name=req.company_name.strip(),
        ice=req.ice.strip() or None,
        contact_phone=req.contact_phone.strip() or None,
        payment_method=req.payment_method,
        status="pending",
        notes=req.notes.strip() or None,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return {
        "id": str(row.id),
        "status": row.status,
        "requested_plan": row.requested_plan,
        "billing_cycle": row.billing_cycle,
        "payment_method": row.payment_method,
        "company_name": row.company_name,
        "ice": row.ice,
        "reference": f"DEV-{str(row.id)[:8].upper()}",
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


@router.get("/api/admin/platform/billing-requests")
async def list_platform_billing_requests(
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Lists all tenant Devis/Facture/Virement requests (Platform Super-Admin only)."""
    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    stmt = select(TenantBillingRequest).order_by(TenantBillingRequest.created_at.desc())
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            rows = (await sys_sess.execute(stmt)).scalars().all()
    else:
        rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(r.id),
            "tenant_id": str(r.tenant_id),
            "requested_by_email": r.requested_by_email,
            "requested_plan": r.requested_plan,
            "billing_cycle": r.billing_cycle,
            "company_name": r.company_name,
            "ice": r.ice,
            "payment_method": r.payment_method,
            "status": r.status,
            "invoice_ref": r.invoice_ref,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.patch("/api/admin/platform/tenants/{tenant_id}/plan")
async def update_tenant_plan_platform_admin(
    tenant_id: str,
    req: PlatformPlanUpdateRequest,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Activates a paid B2B plan, extends a launch trial, or switches a tenant to Freemium."""
    tid = parse_tenant_uuid(tenant_id)

    async def _apply(db: AsyncSession) -> Dict[str, Any]:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant introuvable.")

        tenant.plan = req.plan
        if req.plan_status:
            tenant.plan_status = req.plan_status
        elif req.plan in ("pro_pme", "enterprise"):
            tenant.plan_status = "active"
        elif req.plan == "launch_free":
            tenant.plan_status = "launch_free"
        else:
            tenant.plan_status = "free_tier"

        if req.extend_trial_days is not None:
            now_utc = datetime.now(timezone.utc)
            base = tenant.trial_ends_at
            if base is not None:
                if base.tzinfo is None:
                    base = base.replace(tzinfo=timezone.utc)
                start_from = max(base, now_utc)
            else:
                start_from = now_utc
            tenant.trial_ends_at = start_from + timedelta(days=req.extend_trial_days)

        if req.billing_request_id:
            try:
                br_uuid = uuid.UUID(req.billing_request_id)
                br = (
                    await db.execute(select(TenantBillingRequest).where(TenantBillingRequest.id == br_uuid))
                ).scalar_one_or_none()
                if br is not None:
                    br.status = "paid" if tenant.plan_status == "active" else "invoiced"
                    if req.invoice_ref:
                        br.invoice_ref = req.invoice_ref.strip()
            except ValueError:
                pass

        await db.commit()
        ent = resolve_tenant_entitlements(tenant)
        return {
            "id": str(tenant.id),
            "slug": tenant.slug,
            "plan": tenant.plan,
            "plan_status": tenant.plan_status,
            "trial_ends_at": tenant.trial_ends_at.isoformat() if tenant.trial_ends_at else None,
            "entitlements": ent.model_dump(),
        }

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            return await _apply(sys_sess)
    return await _apply(session)


class PublicContactDemoRequest(BaseModel):
    company_name: str = Field(..., min_length=2, max_length=200)
    contact_name: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=5, max_length=255)
    phone: str = Field(default="", max_length=40)
    preferred_channel: str = Field(default="demo_visio", pattern="^(demo_visio|rencontre|email|whatsapp)$")
    activity_summary: str = Field(default="", max_length=1500)
    website: str = Field(default="", max_length=120)  # bot honeypot


@router.post("/api/public/contact-demo", status_code=status.HTTP_201_CREATED)
async def submit_public_contact_demo(
    req: PublicContactDemoRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Public B2B contact & demonstration request endpoint (/contact)."""
    if (req.website or "").strip():
        raise HTTPException(status_code=400, detail="Requête invalide.")
    clean_email = (req.email or "").strip().lower()
    if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
        raise HTTPException(status_code=422, detail="Veuillez saisir une adresse e-mail professionnelle valide.")

    row = B2BContactRequest(
        id=uuid.uuid4(),
        company_name=req.company_name.strip(),
        contact_name=req.contact_name.strip(),
        email=clean_email,
        phone=req.phone.strip() or None,
        preferred_channel=req.preferred_channel,
        activity_summary=req.activity_summary.strip() or None,
        status="new",
        source_page="/contact",
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)

    return {
        "status": "ok",
        "id": str(row.id),
        "reference": f"B2B-{str(row.id)[:8].upper()}",
        "message": (
            "Votre demande a bien été transmise à l'équipe Bergag (bergag@nexenflow.com). "
            "Un interlocuteur vous contactera sous 24h ouvrées."
        ),
    }


@router.get("/api/admin/platform/contact-requests")
async def list_platform_contact_requests(
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Lists public B2B demo/contact requests (Platform Super-Admin only)."""
    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    stmt = select(B2BContactRequest).order_by(B2BContactRequest.created_at.desc())
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            rows = (await sys_sess.execute(stmt)).scalars().all()
    else:
        rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(r.id),
            "company_name": r.company_name,
            "contact_name": r.contact_name,
            "email": r.email,
            "phone": r.phone,
            "preferred_channel": r.preferred_channel,
            "activity_summary": r.activity_summary,
            "status": r.status,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
