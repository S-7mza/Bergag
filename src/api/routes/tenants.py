"""Tenant workspace self-info and Platform Admin multi-tenant provisioning endpoints."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import (
    SYSTEM_USERS,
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


class PlatformTenantStatusRequest(BaseModel):
    is_active: bool
    reason: str = Field(default="", max_length=400)


class PlatformTenantProfileRequest(BaseModel):
    company_name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    billing_email: Optional[str] = Field(default=None, max_length=255)
    primary_sector: Optional[str] = Field(default=None, max_length=128)
    allowed_profiles: Optional[List[str]] = None
    apply_sector_to_users: bool = True
    ice: Optional[str] = Field(default=None, max_length=64)
    rc: Optional[str] = Field(default=None, max_length=64)
    ville: Optional[str] = Field(default=None, max_length=128)
    telephone: Optional[str] = Field(default=None, max_length=64)


class PlatformContactStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(new|contacted|qualified|closed)$")


class PlatformBillingStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(pending|invoiced|paid|rejected)$")
    invoice_ref: Optional[str] = Field(default=None, max_length=64)


async def _run_platform_db(session: AsyncSession, fn):
    """Runs a platform-admin DB callback via system_db_session on PostgreSQL or directly in SQLite tests."""
    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            return await fn(sys_sess)
    return await fn(session)


def _serialize_platform_tenant(
    t: Tenant,
    *,
    users: Optional[List[DBUser]] = None,
    profiles: Optional[List[CompanyProfile]] = None,
) -> Dict[str, Any]:
    users = users or []
    profiles = profiles or []
    settings_dict = dict(t.settings or {})
    details = dict(t.company_details or {})
    primary_admin = next((u.email for u in users if u.role == "admin"), None) or (users[0].email if users else t.billing_email)
    return {
        "id": str(t.id),
        "slug": t.slug,
        "company_name": t.company_name,
        "plan": t.plan,
        "plan_status": t.plan_status,
        "trial_ends_at": t.trial_ends_at.isoformat() if t.trial_ends_at else None,
        "cohort": t.cohort,
        "billing_email": t.billing_email,
        "billing_cycle": t.billing_cycle,
        "is_active": t.is_active,
        "is_default": t.id == DEFAULT_TENANT_ID,
        "primary_sector": settings_dict.get("primary_sector") or (profiles[0].profile_slug if profiles else "special_ai_hybrid"),
        "allowed_profiles": settings_dict.get("allowed_profiles") or ["*"],
        "suspension_reason": settings_dict.get("suspension_reason") or "",
        "active_profiles": [
            {"slug": p.profile_slug, "name": p.profile_name, "is_active": bool(p.is_active)}
            for p in profiles
        ],
        "company_details": {
            "ice": details.get("ice") or "",
            "rc": details.get("rc") or "",
            "ville": details.get("ville") or "",
            "telephone": details.get("telephone") or "",
        },
        "users_count": len(users),
        "active_users_count": sum(1 for u in users if u.is_active),
        "primary_admin_email": primary_admin,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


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
    session: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Lists all onboarded SaaS customer tenants with users & sector profiles (Platform Super-Admin only)."""

    async def _load(db: AsyncSession) -> List[Dict[str, Any]]:
        tenants = (await db.execute(select(Tenant).order_by(Tenant.created_at.desc()))).scalars().all()
        users = (await db.execute(select(DBUser).order_by(DBUser.created_at.asc()))).scalars().all()
        profiles = (await db.execute(select(CompanyProfile).order_by(CompanyProfile.profile_slug.asc()))).scalars().all()

        users_by_tid: Dict[uuid.UUID, List[DBUser]] = {}
        for u in users:
            users_by_tid.setdefault(u.tenant_id, []).append(u)

        profiles_by_tid: Dict[uuid.UUID, List[CompanyProfile]] = {}
        for p in profiles:
            profiles_by_tid.setdefault(p.tenant_id, []).append(p)

        return [
            _serialize_platform_tenant(
                t,
                users=users_by_tid.get(t.id, []),
                profiles=profiles_by_tid.get(t.id, []),
            )
            for t in tenants
        ]

    return await _run_platform_db(session, _load)


@router.post("/api/admin/platform/tenants", status_code=status.HTTP_201_CREATED)
async def provision_tenant(
    req: CreateTenantRequest,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Provisions a new isolated SaaS tenant workspace and optional initial tenant admin."""
    clean_slug = re.sub(r"[^a-z0-9_-]", "-", req.slug.strip().lower()).strip("-_")
    if len(clean_slug) < 2:
        raise HTTPException(status_code=400, detail="Slug tenant invalide.")

    async def _create(db: AsyncSession) -> Dict[str, Any]:
        existing = (
            await db.execute(select(Tenant).where(Tenant.slug == clean_slug))
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(status_code=409, detail=f"Le tenant '{clean_slug}' existe déjà.")

        plan_val = req.plan.strip() or "pro_pme"
        plan_status_val = "active" if plan_val in ("pro_pme", "pro", "enterprise") else ("launch_free" if plan_val == "launch_free" else "free_tier")
        tenant = Tenant(
            id=uuid.uuid4(),
            slug=clean_slug,
            company_name=req.company_name.strip(),
            plan=plan_val,
            plan_status=plan_status_val,
            is_active=True,
            company_details={"raison_social": req.company_name.strip()},
            settings={"primary_sector": "special_ai_hybrid"},
        )
        db.add(tenant)
        await db.flush()

        db.add(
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
                await db.execute(select(DBUser).where(DBUser.email == clean_email))
            ).scalar_one_or_none()
            if existing_usr is not None:
                raise HTTPException(status_code=409, detail="L'email administrateur existe déjà.")
            username = re.sub(r"[^a-z0-9._-]", "", clean_email.split("@")[0]) or f"adm_{tenant.id.hex[:6]}"
            db.add(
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

        await db.commit()
        return {
            "id": str(tenant.id),
            "slug": tenant.slug,
            "company_name": tenant.company_name,
            "plan": tenant.plan,
            "admin_email": created_admin_email,
        }

    return await _run_platform_db(session, _create)


@router.get("/api/admin/platform/billing-requests")
async def list_platform_billing_requests(
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Lists all tenant Devis/Facture/Virement requests (Platform Super-Admin only)."""

    async def _load(db: AsyncSession) -> List[Dict[str, Any]]:
        rows = (await db.execute(select(TenantBillingRequest).order_by(TenantBillingRequest.created_at.desc()))).scalars().all()
        return [
            {
                "id": str(r.id),
                "tenant_id": str(r.tenant_id),
                "requested_by_email": r.requested_by_email,
                "requested_plan": r.requested_plan,
                "billing_cycle": r.billing_cycle,
                "company_name": r.company_name,
                "ice": r.ice,
                "contact_phone": r.contact_phone,
                "payment_method": r.payment_method,
                "notes": r.notes,
                "status": r.status,
                "invoice_ref": r.invoice_ref,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]

    return await _run_platform_db(session, _load)


@router.patch("/api/admin/platform/billing-requests/{request_id}")
async def update_platform_billing_request(
    request_id: str,
    req: PlatformBillingStatusRequest,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Updates status or invoice reference on a tenant B2B billing request."""
    try:
        rid = uuid.UUID(request_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant demande invalide.")

    async def _apply(db: AsyncSession) -> Dict[str, Any]:
        row = (await db.execute(select(TenantBillingRequest).where(TenantBillingRequest.id == rid))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Demande de facturation introuvable.")
        row.status = req.status
        if req.invoice_ref is not None:
            row.invoice_ref = req.invoice_ref.strip() or None
        await db.commit()
        return {"id": str(row.id), "status": row.status, "invoice_ref": row.invoice_ref}

    return await _run_platform_db(session, _apply)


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

    return await _run_platform_db(session, _apply)


@router.patch("/api/admin/platform/tenants/{tenant_id}/status")
async def update_tenant_status_platform_admin(
    tenant_id: str,
    req: PlatformTenantStatusRequest,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Suspends (fraudulent/abusive) or reactivates a tenant workspace and revokes user sessions."""
    tid = parse_tenant_uuid(tenant_id)
    if tid == DEFAULT_TENANT_ID and not req.is_active:
        raise HTTPException(status_code=400, detail="Impossible de suspendre l'espace plateforme principal.")

    async def _apply(db: AsyncSession) -> Dict[str, Any]:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant introuvable.")

        tenant.is_active = bool(req.is_active)
        next_settings = dict(tenant.settings or {})
        if not req.is_active:
            tenant.plan_status = "suspended"
            if req.reason.strip():
                next_settings["suspension_reason"] = req.reason.strip()
        else:
            next_settings.pop("suspension_reason", None)
            if tenant.plan in ("pro_pme", "enterprise"):
                tenant.plan_status = "active"
            elif tenant.plan == "launch_free":
                tenant.plan_status = "launch_free"
            else:
                tenant.plan_status = "free_tier"
        tenant.settings = next_settings

        tenant_users = (await db.execute(select(DBUser).where(DBUser.tenant_id == tid))).scalars().all()
        affected_emails: List[str] = []
        for u in tenant_users:
            if u.is_platform_admin:
                continue
            u.is_active = bool(req.is_active)
            u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
            clean_em = (u.email or "").strip().lower()
            affected_emails.append(clean_em)
            if clean_em in SYSTEM_USERS:
                SYSTEM_USERS[clean_em]["is_active"] = bool(req.is_active)

        await db.commit()
        for em in affected_emails:
            invalidate_auth_user_cache(em)

        profiles = (await db.execute(select(CompanyProfile).where(CompanyProfile.tenant_id == tid))).scalars().all()
        return _serialize_platform_tenant(tenant, users=tenant_users, profiles=profiles)

    return await _run_platform_db(session, _apply)


@router.patch("/api/admin/platform/tenants/{tenant_id}/profile")
async def update_tenant_profile_platform_admin(
    tenant_id: str,
    req: PlatformTenantProfileRequest,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Updates another company's profile details, primary sector YAML anchor, and user sector access."""
    tid = parse_tenant_uuid(tenant_id)

    sector_slug: Optional[str] = None
    sector_name: Optional[str] = None
    sector_yaml: Optional[str] = None
    if req.primary_sector is not None and req.primary_sector.strip():
        from src.profiles.loader import load_profile, resolve_profile_slug
        import yaml as _yaml

        resolved = resolve_profile_slug(req.primary_sector) or req.primary_sector.strip().lower()
        try:
            loaded_prof = load_profile(resolved)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"Secteur '{req.primary_sector}' introuvable.")
        sector_slug = loaded_prof.profile_id or resolved
        sector_name = loaded_prof.profile_name
        sector_yaml = _yaml.safe_dump(
            loaded_prof.model_dump(exclude={"profile_id"}, exclude_none=True),
            allow_unicode=True,
            sort_keys=False,
        )

    async def _apply(db: AsyncSession) -> Dict[str, Any]:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant introuvable.")

        details = dict(tenant.company_details or {})
        next_settings = dict(tenant.settings or {})

        if req.company_name is not None and req.company_name.strip():
            tenant.company_name = req.company_name.strip()
            details["raison_social"] = tenant.company_name
        if req.billing_email is not None:
            tenant.billing_email = req.billing_email.strip().lower() or None
            if tenant.billing_email:
                details["email"] = tenant.billing_email
        for key in ("ice", "rc", "ville", "telephone"):
            val = getattr(req, key)
            if val is not None:
                details[key] = val.strip()

        if sector_slug:
            next_settings["primary_sector"] = sector_slug
            existing_cp = (
                await db.execute(
                    select(CompanyProfile).where(
                        CompanyProfile.tenant_id == tid,
                        CompanyProfile.profile_slug == sector_slug,
                    )
                )
            ).scalar_one_or_none()
            if existing_cp is not None:
                existing_cp.is_active = True
                if sector_name:
                    existing_cp.profile_name = sector_name
            else:
                db.add(
                    CompanyProfile(
                        id=uuid.uuid4(),
                        tenant_id=tid,
                        profile_slug=sector_slug,
                        profile_name=sector_name or sector_slug,
                        config_yaml=sector_yaml or "",
                        is_active=True,
                    )
                )

        if req.allowed_profiles is not None:
            clean_allowed = [p.strip() for p in req.allowed_profiles if p and p.strip()] or ["*"]
            next_settings["allowed_profiles"] = clean_allowed
        else:
            clean_allowed = None

        tenant.company_details = details
        tenant.settings = next_settings

        tenant_users = (await db.execute(select(DBUser).where(DBUser.tenant_id == tid))).scalars().all()
        touched_emails: List[str] = []
        if req.apply_sector_to_users and (sector_slug or clean_allowed is not None):
            for u in tenant_users:
                if u.is_platform_admin:
                    continue
                if sector_slug:
                    u.default_profile = sector_slug
                if clean_allowed is not None:
                    u.allowed_profiles = clean_allowed
                touched_emails.append((u.email or "").strip().lower())

        await db.commit()
        for em in touched_emails:
            invalidate_auth_user_cache(em)

        profiles = (await db.execute(select(CompanyProfile).where(CompanyProfile.tenant_id == tid))).scalars().all()
        return _serialize_platform_tenant(tenant, users=tenant_users, profiles=profiles)

    return await _run_platform_db(session, _apply)


@router.delete("/api/admin/platform/tenants/{tenant_id}")
async def delete_tenant_platform_admin(
    tenant_id: str,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Permanently removes a fraudulent or spam tenant workspace and all its users."""
    tid = parse_tenant_uuid(tenant_id)
    if tid == DEFAULT_TENANT_ID:
        raise HTTPException(status_code=400, detail="Impossible de supprimer l'espace plateforme principal.")

    async def _apply(db: AsyncSession) -> Dict[str, Any]:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant introuvable.")

        tenant_users = (await db.execute(select(DBUser).where(DBUser.tenant_id == tid))).scalars().all()
        if any(u.is_platform_admin for u in tenant_users):
            raise HTTPException(status_code=400, detail="Ce workspace contient un administrateur plateforme.")

        emails = [(u.email or "").strip().lower() for u in tenant_users]
        slug = tenant.slug

        await db.execute(delete(CompanyProfile).where(CompanyProfile.tenant_id == tid))
        await db.execute(delete(DBUser).where(DBUser.tenant_id == tid))
        await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()

        for em in emails:
            invalidate_auth_user_cache(em)
        return {"deleted": True, "id": str(tid), "slug": slug, "removed_users": len(emails)}

    return await _run_platform_db(session, _apply)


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

    async def _load(db: AsyncSession) -> List[Dict[str, Any]]:
        rows = (await db.execute(select(B2BContactRequest).order_by(B2BContactRequest.created_at.desc()))).scalars().all()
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

    return await _run_platform_db(session, _load)


@router.patch("/api/admin/platform/contact-requests/{request_id}")
async def update_platform_contact_request(
    request_id: str,
    req: PlatformContactStatusRequest,
    admin: User = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Updates status of a public B2B contact/demo lead."""
    try:
        rid = uuid.UUID(request_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant demande invalide.")

    async def _apply(db: AsyncSession) -> Dict[str, Any]:
        row = (await db.execute(select(B2BContactRequest).where(B2BContactRequest.id == rid))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Demande B2B introuvable.")
        row.status = req.status
        await db.commit()
        return {"id": str(row.id), "status": row.status}

    return await _run_platform_db(session, _apply)
