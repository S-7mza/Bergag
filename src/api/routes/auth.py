from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import math
import os
import random
import re
import time
import uuid
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from src.config.settings import settings
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.core.tenant_context import parse_tenant_uuid
from src.database.session import get_db_session, system_db_session
from src.models.notification import NotificationPreference
from src.models.profile import CompanyProfile, ProfileAlertSubscription
from src.models.tenant import DEFAULT_TENANT_ID, Tenant
from src.models.user import User as DBUser, ROLE_PERMISSIONS
from src.api.auth import (
    User,
    UserCreate,
    authenticate_user_async,
    build_user_notification_fields,
    build_user_verification_fields,
    create_password_reset_token,
    create_session_token,
    find_user_in_db,
    get_current_user,
    require_role,
    hash_password,
    SYSTEM_USERS,
    check_login_rate_limit,
    record_failed_login,
    clear_failed_logins,
    get_user_profile_scope,
    invalidate_auth_user_cache,
    is_valid_email_address,
    set_user_notification_email,
    set_user_profile_scope,
    sync_user_notification_email_from_tenant,
    user_can_access_profile,
    verify_password_reset_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["Authentication & RBAC"])

class LoginRequest(BaseModel):
    username_or_email: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    password: str

    def resolve_identifier(self) -> str:
        return (self.username_or_email or self.email or self.username or "").strip()

class LoginResponse(BaseModel):
    token: str
    user: User

class SwitchRoleRequest(BaseModel):
    role: str

class UpdateUserRoleRequest(BaseModel):
    role: str
    is_active: Optional[bool] = None
    default_profile: Optional[str] = None
    allowed_profiles: Optional[List[str]] = None
    functional_role: Optional[str] = None
    custom_permissions: Optional[List[str]] = None


class UpdateDefaultProfileRequest(BaseModel):
    default_profile: str

def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").lower()
    origin = (request.headers.get("origin") or request.headers.get("referer") or "").lower()
    is_https = (
        request.url.scheme == "https"
        or "https" in fwd_proto
        or origin.startswith("https://")
    )
    response.set_cookie(
        key="bergag_session",
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=settings.token_validity_seconds,
        path="/",
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    req: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
):
    """Authenticates user against DB or memory store and sets HttpOnly session cookie + Bearer token"""
    identifier = req.resolve_identifier()
    if not identifier:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Veuillez saisir votre nom d'utilisateur ou adresse e-mail.",
        )
    check_login_rate_limit(identifier)
    user = await authenticate_user_async(identifier, req.password, session=session)
    if not user:
        record_failed_login(identifier)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identifiants incorrects. Vérifiez votre identifiant (nom d'utilisateur ou e-mail) et mot de passe."
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ce compte utilisateur est désactivé. Veuillez contacter un administrateur."
        )

    clear_failed_logins(identifier)
    token = create_session_token(
        user.email,
        user.role,
        tenant_id=user.tenant_id,
        user_id=user.id,
        is_platform_admin=user.is_platform_admin,
        token_version=user.token_version,
    )
    _set_session_cookie(response, request, token)
    logger.info(f"User '{user.email}' logged in successfully with role '{user.role}' (profile: {user.default_profile})")
    return LoginResponse(token=token, user=user)


@router.post("/logout")
async def logout(response: Response):
    """Clears HttpOnly session cookie cleanly."""
    response.delete_cookie(key="bergag_session", path="/", samesite="lax")
    return {"status": "ok"}

@router.get("/me", response_model=User)
async def get_me(
    request: Request,
    response: Response,
    authorization: Optional[str] = Header(None),
    bergag_session: Optional[str] = Cookie(default=None),
    user: User = Depends(get_current_user),
):
    """Returns currently authenticated user profile and reconciles missing HttpOnly session cookie."""
    if not bergag_session and authorization:
        raw_token = authorization.replace("Bearer ", "").strip()
        if raw_token:
            _set_session_cookie(response, request, raw_token)
    return user

@router.post("/switch-demo-role", response_model=LoginResponse)
async def switch_demo_role(req: SwitchRoleRequest, request: Request, response: Response):
    """Allows instant previewing of role-based views ONLY when ALLOW_ANONYMOUS_DEV_ADMIN=true."""
    from src.config.settings import settings
    if not settings.allow_anonymous_dev_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Le changement de rôle démo est désactivé en production. Veuillez utiliser /api/auth/login."
        )
    role_map = {
        "admin": "admin@bergag.ma",
        "analyst": "analyst@bergag.ma",
        "viewer": "viewer@bergag.ma"
    }
    email = role_map.get(req.role.lower())
    if not email or email not in SYSTEM_USERS:
        raise HTTPException(status_code=400, detail=f"Rôle '{req.role}' invalide")

    user_data = SYSTEM_USERS[email]
    scope = get_user_profile_scope(user_data["email"], user_data["role"])
    user = User(
        id=user_data["id"],
        email=user_data["email"],
        username=user_data.get("username"),
        full_name=user_data["full_name"],
        role=user_data["role"],
        title=user_data["title"],
        avatar_color=user_data["avatar_color"],
        permissions=user_data.get("permissions") or ROLE_PERMISSIONS.get(user_data["role"], ROLE_PERMISSIONS["viewer"]),
        is_active=user_data.get("is_active", True),
        default_profile=scope["default_profile"],
        allowed_profiles=scope["allowed_profiles"],
        tenant_id=user_data.get("tenant_id") or str(DEFAULT_TENANT_ID),
        is_platform_admin=bool(user_data.get("is_platform_admin", False)),
    )
    token = create_session_token(
        user.email,
        user.role,
        tenant_id=user.tenant_id,
        user_id=user.id,
        is_platform_admin=user.is_platform_admin,
        token_version=user.token_version,
    )
    _set_session_cookie(response, request, token)
    return LoginResponse(token=token, user=user)

@router.get("/users", response_model=List[User])
async def list_team_users(
    all_tenants: bool = Query(False, description="Platform admins only: list across all tenants"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin"]))
):
    """Lists configured team users strictly within the caller's tenant workspace."""
    caller_tid = parse_tenant_uuid(user.tenant_id)
    try:
        stmt = select(DBUser).order_by(DBUser.created_at.desc())
        if not (all_tenants and user.is_platform_admin):
            stmt = stmt.where(DBUser.tenant_id == caller_tid)
        if all_tenants and user.is_platform_admin:
            async with system_db_session() as sys_sess:
                db_users = (await sys_sess.execute(stmt)).scalars().all()
        else:
            db_users = (await session.execute(stmt)).scalars().all()
        if db_users:
            result_users = []
            for u in db_users:
                scope = get_user_profile_scope(u.email, u.role)
                result_users.append(
                    User(
                        id=str(u.id),
                        email=u.email,
                        username=u.username,
                        full_name=u.full_name,
                        role=u.role,
                        title=u.title,
                        avatar_color=u.avatar_color,
                        permissions=u.permissions,
                        is_active=u.is_active,
                        tenant_id=str(getattr(u, "tenant_id", caller_tid)),
                        is_platform_admin=bool(getattr(u, "is_platform_admin", False)),
                        token_version=int(getattr(u, "token_version", 1) or 1),
                        default_profile=getattr(u, "default_profile", None) or scope["default_profile"],
                        allowed_profiles=getattr(u, "allowed_profiles", None) or scope["allowed_profiles"],
                        functional_role=getattr(u, "functional_role", None),
                        custom_permissions=getattr(u, "custom_permissions", None),
                    )
                )
            return result_users
    except Exception as e:
        logger.debug(f"DB user query fallback: {e}")

    # Fallback to seed accounts scoped by caller tenant
    fallback = []
    for d in SYSTEM_USERS.values():
        d_tid = parse_tenant_uuid(d.get("tenant_id"))
        if not (all_tenants and user.is_platform_admin) and d_tid != caller_tid:
            continue
        scope = get_user_profile_scope(d["email"], d["role"])
        fallback.append(
            User(
                id=d["id"],
                email=d["email"],
                username=d.get("username"),
                full_name=d["full_name"],
                role=d["role"],
                title=d["title"],
                avatar_color=d["avatar_color"],
                permissions=d.get("permissions") or ROLE_PERMISSIONS.get(d["role"], ROLE_PERMISSIONS["viewer"]),
                is_active=d.get("is_active", True),
                tenant_id=str(d_tid),
                is_platform_admin=bool(d.get("is_platform_admin", False)),
                default_profile=scope["default_profile"],
                allowed_profiles=scope["allowed_profiles"],
            )
        )
    return fallback

@router.post("/users", response_model=User, status_code=status.HTTP_201_CREATED)
async def create_user(
    req: UserCreate,
    session: AsyncSession = Depends(get_db_session),
    admin: User = Depends(require_role(["admin"]))
):
    """Creates a new team user with bcrypt password and assigned role (Admin only)"""
    clean_email = (req.email or "").strip().lower()
    raw_username = (req.username or "").strip().lower()
    if not clean_email and not raw_username:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Veuillez saisir un nom d'utilisateur ou une adresse e-mail.",
        )
    if not raw_username:
        import re as _re
        raw_username = _re.sub(r"[^a-z0-9._-]", "", clean_email.split("@")[0]) or f"usr_{uuid.uuid4().hex[:6]}"
    clean_username = raw_username
    if not clean_email:
        clean_email = clean_username

    clean_default_prof = (req.default_profile or "special_ai_hybrid").strip() or "special_ai_hybrid"
    if req.allowed_profiles is None:
        clean_allowed = ["*"] if req.role == "admin" else [clean_default_prof]
    else:
        clean_allowed = [p.strip() for p in req.allowed_profiles if p and p.strip()]
        if not clean_allowed:
            clean_allowed = ["*"] if req.role == "admin" else [clean_default_prof]
        elif "*" not in clean_allowed and clean_default_prof not in clean_allowed:
            clean_allowed.append(clean_default_prof)

    if req.role not in ROLE_PERMISSIONS:
        raise HTTPException(
            status_code=400, 
            detail=f"Rôle invalide '{req.role}'. Choix autorisés: {list(ROLE_PERMISSIONS.keys())}"
        )

    admin_tenant_uuid = parse_tenant_uuid(admin.tenant_id)
    if req.tenant_id:
        requested_tid = parse_tenant_uuid(req.tenant_id)
        if requested_tid != admin_tenant_uuid and not admin.is_platform_admin:
            raise HTTPException(status_code=403, detail="Création d'utilisateur dans un autre workspace refusée.")
        target_tenant_uuid = requested_tid
    else:
        target_tenant_uuid = admin_tenant_uuid

    # 1. Attempt PostgreSQL user creation
    try:
        from src.core.entitlements import check_seat_limit

        await check_seat_limit(session, target_tenant_uuid)
        # Check uniqueness
        stmt = select(DBUser).where((DBUser.email == clean_email) | (DBUser.username == clean_username))
        res = await session.execute(stmt)
        if res.scalar_one_or_none() is not None:
            raise HTTPException(status_code=409, detail="Cet email ou nom d'utilisateur existe déjà.")

        new_db_user = DBUser(
            id=uuid.uuid4(),
            tenant_id=target_tenant_uuid,
            email=clean_email,
            username=clean_username,
            password_hash=hash_password(req.password),
            full_name=req.full_name.strip(),
            role=req.role,
            title=req.title.strip(),
            avatar_color=req.avatar_color,
            is_active=True,
            is_platform_admin=False,
            default_profile=clean_default_prof,
            allowed_profiles=clean_allowed,
        )
        session.add(new_db_user)
        await session.commit()
        await session.refresh(new_db_user)

        set_user_profile_scope(new_db_user.email, clean_default_prof, clean_allowed)
        invalidate_auth_user_cache(new_db_user.email)
        logger.info(f"Admin {admin.email} created user {new_db_user.email} in tenant {target_tenant_uuid} with role {new_db_user.role}")
        return User(
            id=str(new_db_user.id),
            email=new_db_user.email,
            username=new_db_user.username,
            full_name=new_db_user.full_name,
            role=new_db_user.role,
            title=new_db_user.title,
            avatar_color=new_db_user.avatar_color,
            permissions=new_db_user.permissions,
            is_active=new_db_user.is_active,
            tenant_id=str(target_tenant_uuid),
            is_platform_admin=False,
            default_profile=clean_default_prof,
            allowed_profiles=clean_allowed,
            **build_user_notification_fields(new_db_user.email),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"DB write unavailable, falling back to memory: {e}")

    # 2. In-memory store fallback
    if clean_email in SYSTEM_USERS:
        raise HTTPException(status_code=409, detail="Cet email existe déjà.")

    user_id = f"usr-{uuid.uuid4().hex[:8]}"
    hashed = hash_password(req.password)
    user_dict = {
        "id": user_id,
        "email": clean_email,
        "username": clean_username,
        "password_hash": hashed,
        "bcrypt_hash": hashed,
        "full_name": req.full_name.strip(),
        "role": req.role,
        "title": req.title.strip(),
        "avatar_color": req.avatar_color,
        "permissions": ROLE_PERMISSIONS[req.role],
        "is_active": True,
        "tenant_id": str(target_tenant_uuid),
        "is_platform_admin": False,
    }
    SYSTEM_USERS[clean_email] = user_dict
    set_user_profile_scope(clean_email, clean_default_prof, clean_allowed)
    invalidate_auth_user_cache(clean_email)

    return User(
        id=user_id,
        email=clean_email,
        username=clean_username,
        full_name=req.full_name.strip(),
        role=req.role,
        title=req.title.strip(),
        avatar_color=req.avatar_color,
        permissions=ROLE_PERMISSIONS[req.role],
        is_active=True,
        tenant_id=str(target_tenant_uuid),
        is_platform_admin=False,
        default_profile=clean_default_prof,
        allowed_profiles=clean_allowed,
    )


@router.put("/users/{email}/access", response_model=User)
async def update_user_access(
    email: str,
    req: UpdateUserRoleRequest,
    session: AsyncSession = Depends(get_db_session),
    admin: User = Depends(require_role(["admin"]))
):
    """Updates a user's role, active state, and profile-based RBAC access (Admin only)."""
    clean_email = email.strip().lower()
    if req.role not in ROLE_PERMISSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Rôle invalide '{req.role}'. Choix autorisés: {list(ROLE_PERMISSIONS.keys())}"
        )

    set_user_profile_scope(clean_email, req.default_profile, req.allowed_profiles)
    invalidate_auth_user_cache(clean_email)
    scope = get_user_profile_scope(clean_email, req.role)

    if clean_email in SYSTEM_USERS:
        SYSTEM_USERS[clean_email]["role"] = req.role
        SYSTEM_USERS[clean_email]["permissions"] = ROLE_PERMISSIONS[req.role]
        if req.is_active is not None:
            SYSTEM_USERS[clean_email]["is_active"] = req.is_active

    # 1. Update in PostgreSQL if present (enforcing same-tenant scope unless platform admin)
    admin_tid = parse_tenant_uuid(admin.tenant_id)
    try:
        stmt = select(DBUser).where(DBUser.email.ilike(clean_email))
        res = await session.execute(stmt)
        db_user = res.scalar_one_or_none()
        if db_user:
            if not admin.is_platform_admin and getattr(db_user, "tenant_id", admin_tid) != admin_tid:
                raise HTTPException(status_code=403, detail="Modification d'un utilisateur d'un autre workspace refusée.")
            db_user.role = req.role
            if req.is_active is not None:
                db_user.is_active = req.is_active
            if hasattr(db_user, "default_profile"):
                db_user.default_profile = scope["default_profile"]
            if hasattr(db_user, "allowed_profiles"):
                db_user.allowed_profiles = scope["allowed_profiles"]
            if hasattr(db_user, "functional_role"):
                db_user.functional_role = (req.functional_role or None)
            if hasattr(db_user, "custom_permissions"):
                db_user.custom_permissions = req.custom_permissions
            if hasattr(db_user, "token_version"):
                db_user.token_version = int(getattr(db_user, "token_version", 1) or 1) + 1
            await session.commit()
            await session.refresh(db_user)
            invalidate_auth_user_cache(clean_email)
            return User(
                id=str(db_user.id),
                email=db_user.email,
                username=db_user.username,
                full_name=db_user.full_name,
                role=db_user.role,
                title=db_user.title,
                avatar_color=db_user.avatar_color,
                permissions=db_user.permissions,
                is_active=db_user.is_active,
                tenant_id=str(getattr(db_user, "tenant_id", admin_tid)),
                is_platform_admin=bool(getattr(db_user, "is_platform_admin", False)),
                token_version=int(getattr(db_user, "token_version", 1) or 1),
                default_profile=scope["default_profile"],
                allowed_profiles=scope["allowed_profiles"],
                functional_role=getattr(db_user, "functional_role", None),
                custom_permissions=getattr(db_user, "custom_permissions", None),
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.debug(f"DB update_user_access fallback: {e}")

    # 2. Fallback to memory store
    if clean_email not in SYSTEM_USERS:
        raise HTTPException(status_code=404, detail=f"Utilisateur '{clean_email}' introuvable.")

    u = SYSTEM_USERS[clean_email]
    u_tid = parse_tenant_uuid(u.get("tenant_id"))
    if not admin.is_platform_admin and u_tid != admin_tid:
        raise HTTPException(status_code=403, detail="Modification d'un utilisateur d'un autre workspace refusée.")
    u["role"] = req.role
    u["permissions"] = ROLE_PERMISSIONS[req.role]
    if req.is_active is not None:
        u["is_active"] = req.is_active
    u["token_version"] = int(u.get("token_version", 1) or 1) + 1

    return User(
        id=u["id"],
        email=u["email"],
        username=u.get("username"),
        full_name=u["full_name"],
        role=u["role"],
        title=u["title"],
        avatar_color=u["avatar_color"],
        permissions=u["permissions"],
        is_active=u["is_active"],
        tenant_id=str(u_tid),
        is_platform_admin=bool(u.get("is_platform_admin", False)),
        token_version=u["token_version"],
        default_profile=scope["default_profile"],
        allowed_profiles=scope["allowed_profiles"],
    )


@router.patch("/me/default-profile")
async def update_my_default_profile(
    req: UpdateDefaultProfileRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Allows the signed-in user to persist their primary business sector (`default_profile`)."""
    from src.profiles.loader import load_profile, resolve_profile_slug

    raw_pid = (req.default_profile or "").strip()
    if not raw_pid:
        raise HTTPException(status_code=422, detail="Le secteur principal ne peut pas être vide.")

    lowered = raw_pid.lower()
    if lowered in ("all", "tous", "all_sectors", "*"):
        clean_pid = "all"
        profile_name = "Tous les Secteurs"
        if not user_can_access_profile(user, "all"):
            raise HTTPException(status_code=403, detail="Accès refusé au mode transversal « Tous les Secteurs ».")
    else:
        clean_pid = resolve_profile_slug(raw_pid) or raw_pid
        try:
            loaded = load_profile(clean_pid, tenant_id=user.tenant_id)
            clean_pid = loaded.profile_id or clean_pid
            profile_name = loaded.profile_name or clean_pid
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"Profil secteur '{raw_pid}' introuvable.")
        if not user_can_access_profile(user, clean_pid):
            raise HTTPException(status_code=403, detail=f"Accès refusé au secteur '{clean_pid}'.")

    clean_email = (user.email or "").strip().lower()
    set_user_profile_scope(clean_email, default_profile=clean_pid)
    invalidate_auth_user_cache(clean_email)
    scope = get_user_profile_scope(clean_email, user.role)

    if clean_email in SYSTEM_USERS:
        SYSTEM_USERS[clean_email]["default_profile"] = clean_pid

    try:
        stmt = select(DBUser).where(DBUser.email.ilike(clean_email))
        db_user = (await session.execute(stmt)).scalar_one_or_none()
        if db_user and hasattr(db_user, "default_profile"):
            db_user.default_profile = clean_pid
            await session.commit()
            invalidate_auth_user_cache(clean_email)
    except Exception as e:
        logger.debug(f"DB update_my_default_profile fallback: {e}")

    updated_user = user.model_copy(
        update={
            "default_profile": clean_pid,
            "allowed_profiles": scope.get("allowed_profiles") or user.allowed_profiles,
        }
    )
    return {
        "success": True,
        "default_profile": clean_pid,
        "profile_name": profile_name,
        "user": updated_user,
    }


class OnboardingPreferenceRequest(BaseModel):
    dismissed: bool = True


class NotificationEmailRequest(BaseModel):
    notification_email: str = Field(..., min_length=3, max_length=255)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(..., min_length=2, max_length=255)


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=10, max_length=1024)
    new_password: str = Field(..., min_length=8, max_length=128)


@router.patch("/me/onboarding")
async def update_my_onboarding_state(
    req: OnboardingPreferenceRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Persists onboarding dismissal on the user account so guidance does not reappear across devices."""
    clean_email = (user.email or "").strip().lower()
    now_utc = datetime.now(timezone.utc)
    if clean_email in SYSTEM_USERS:
        SYSTEM_USERS[clean_email]["onboarding_dismissed"] = bool(req.dismissed)

    try:
        db_user = (
            await session.execute(select(DBUser).where(DBUser.email.ilike(clean_email)))
        ).scalar_one_or_none()
        if db_user is not None:
            db_user.onboarding_dismissed = bool(req.dismissed)
            db_user.onboarding_completed_at = now_utc if req.dismissed else None
            await session.commit()
            invalidate_auth_user_cache(clean_email)
    except Exception as exc:
        logger.debug(f"DB onboarding update fallback: {exc}")

    return {"success": True, "onboarding_dismissed": bool(req.dismissed)}


@router.patch("/me/notification-email")
@router.put("/me/notification-email")
async def update_my_notification_email(
    req: NotificationEmailRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Saves an email address for notifications/digests when authenticated by username without '@'."""
    clean_notif = (req.notification_email or "").strip().lower()
    if not is_valid_email_address(clean_notif):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Veuillez saisir une adresse e-mail valide (ex: contact@entreprise.ma).",
        )

    clean_account_email = (user.email or "").strip().lower()
    tid = parse_tenant_uuid(user.tenant_id)
    set_user_notification_email(clean_account_email, clean_notif)

    try:
        tenant = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is not None:
            t_settings = dict(tenant.settings or {})
            notif_map = dict(t_settings.get("notification_emails") or {})
            notif_map[clean_account_email] = clean_notif
            t_settings["notification_emails"] = notif_map
            tenant.settings = t_settings

            if user.role == "admin":
                if not is_valid_email_address(getattr(tenant, "billing_email", None)):
                    tenant.billing_email = clean_notif
                details = dict(tenant.company_details or {})
                if not is_valid_email_address(details.get("email")):
                    details["email"] = clean_notif
                    tenant.company_details = details
            await session.commit()
    except Exception as exc:
        logger.debug(f"DB notification_email update fallback: {exc}")

    invalidate_auth_user_cache(clean_account_email)
    updated_user = user.model_copy(
        update={
            "notification_email": clean_notif,
            "needs_notification_email": False,
        }
    )
    return {
        "success": True,
        "notification_email": clean_notif,
        "needs_notification_email": False,
        "user": updated_user,
    }


@router.post("/forgot-password")
async def request_password_reset(
    req: ForgotPasswordRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Generates a short-lived password reset link and dispatches it via SMTP without disclosing account existence."""
    clean_identifier = (req.email or "").strip().lower()
    client_ip = _client_ip_from_request(request)
    _check_register_rate_limit(
        f"pwd_reset:{client_ip}",
        detail="Trop de demandes de réinitialisation depuis cette connexion. Veuillez patienter quelques minutes.",
    )
    _record_register_attempt(f"pwd_reset:{client_ip}")

    generic_msg = (
        "Si un compte est associé à cette adresse e-mail, un lien de réinitialisation vient d’être envoyé."
    )
    if not clean_identifier:
        return {"status": "ok", "message": generic_msg}

    db_user = await find_user_in_db(clean_identifier, session)
    if db_user is not None and db_user.is_active:
        t_uuid_str = str(getattr(db_user, "tenant_id", DEFAULT_TENANT_ID))
        explicit_notif = None
        if not is_valid_email_address(db_user.email):
            explicit_notif = await sync_user_notification_email_from_tenant(session, t_uuid_str, db_user.email)
        notif_info = build_user_notification_fields(db_user.email, explicit_notif)
        target_delivery_email = notif_info.get("notification_email")
        if not is_valid_email_address(target_delivery_email):
            return {"status": "ok", "message": generic_msg}

        tv = int(getattr(db_user, "token_version", 1) or 1)
        reset_token = create_password_reset_token(db_user.email, token_version=tv)
        reset_url = f"{settings.app_url.rstrip('/')}/mot-de-passe-oublie?token={reset_token}"
        try:
            from src.alerts.email_dispatcher import EmailDispatcher

            sent_ok = await EmailDispatcher().send_password_reset_email(
                to_email=target_delivery_email,
                full_name=getattr(db_user, "full_name", "") or db_user.email,
                reset_url=reset_url,
            )
            if not sent_ok:
                logger.warning(f"Password reset email delivery failed for {db_user.email}")
        except Exception as exc:
            logger.warning(f"Password reset dispatch error for {db_user.email}: {exc}")

    return {"status": "ok", "message": generic_msg}


@router.post("/reset-password")
async def confirm_password_reset(
    req: ResetPasswordRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Resets user password from a valid signed reset token and revokes prior sessions."""
    payload = verify_password_reset_token(req.token)
    if not payload or not payload.get("email"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ce lien de réinitialisation est invalide ou expiré.",
        )

    target_email = str(payload["email"]).strip().lower()
    expected_tv = int(payload.get("tv", 1) or 1)

    async def _apply_reset(db: AsyncSession) -> None:
        db_user = (
            await db.execute(select(DBUser).where(DBUser.email.ilike(target_email)))
        ).scalar_one_or_none()
        if db_user is None or not db_user.is_active:
            raise HTTPException(status_code=400, detail="Compte introuvable ou désactivé.")
        cur_tv = int(getattr(db_user, "token_version", 1) or 1)
        if cur_tv != expected_tv:
            raise HTTPException(status_code=400, detail="Ce lien de réinitialisation a déjà été utilisé.")
        db_user.password_hash = hash_password(req.new_password)
        db_user.token_version = cur_tv + 1
        await db.commit()

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            await _apply_reset(sys_sess)
    else:
        await _apply_reset(session)

    invalidate_auth_user_cache(target_email)
    return {"status": "ok", "message": "Mot de passe mis à jour. Vous pouvez maintenant vous connecter."}


# ---------------------------------------------------------------------------
# Self-Serve Onboarding & 3-Step Subscription API
# ---------------------------------------------------------------------------

_REGISTER_ATTEMPTS: Dict[str, List[float]] = {}
MAX_REGISTER_ATTEMPTS = 5
REGISTER_WINDOW_SECONDS = 600
_PRIVATE_SIGNUP_SLUGS = {"bascule_mondial"}

MOROCCAN_REGIONS: List[str] = [
    "Tout le Maroc",
    "Casablanca-Settat",
    "Rabat-Salé-Kénitra",
    "Tanger-Tétouan-Al Hoceïma",
    "Marrakech-Safi",
    "Fès-Meknès",
    "Souss-Massa",
    "Oriental",
    "Béni Mellal-Khénifra",
    "Drâa-Tafilalet",
    "Laâyoune-Sakia El Hamra",
]


def _client_ip_from_request(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def _check_register_rate_limit(
    client_ip: str,
    detail: str = "Trop de créations de compte depuis cette connexion. Veuillez patienter quelques minutes.",
) -> None:
    now = time.time()
    recent = [ts for ts in _REGISTER_ATTEMPTS.get(client_ip, []) if now - ts < REGISTER_WINDOW_SECONDS]
    _REGISTER_ATTEMPTS[client_ip] = recent
    if len(recent) >= MAX_REGISTER_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
        )


def _record_register_attempt(client_ip: str) -> None:
    _REGISTER_ATTEMPTS.setdefault(client_ip, []).append(time.time())


def _slugify_company(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if len(base) < 2:
        base = "entreprise"
    return base[:48]


def _derive_display_name(full_name: Optional[str], email: str, company_name: str) -> str:
    cleaned = (full_name or "").strip()
    if len(cleaned) >= 2:
        return cleaned
    local = (email.split("@")[0] if "@" in email else "").replace(".", " ").replace("_", " ").replace("-", " ").strip()
    if len(local) >= 2:
        return " ".join(part.capitalize() for part in local.split()[:3])
    return company_name.strip()


class SelfServeRegisterRequest(BaseModel):
    """Minimal 3-step social-style signup payload (critical info only)."""

    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    company_name: str = Field(..., min_length=2, max_length=120)
    full_name: Optional[str] = Field(default=None, max_length=120)
    sector_slug: str = Field(default="special_ai_hybrid", min_length=2, max_length=128)
    secondary_sectors: List[str] = Field(default_factory=list, max_length=3)
    region: str = Field(default="Tout le Maroc", max_length=100)
    alerts_enabled: bool = True
    website: str = Field(default="", max_length=120)  # Bot honeypot field

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@")[-1] or " " in cleaned:
            raise ValueError("Veuillez saisir une adresse email professionnelle valide.")
        return cleaned

    @field_validator("company_name")
    @classmethod
    def _validate_company_name(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if len(cleaned) < 2:
            raise ValueError("Veuillez saisir le nom de votre entreprise (2 caractères minimum).")
        return cleaned


class SelfServeRegisterResponse(BaseModel):
    token: str
    user: User
    tenant: Dict[str, Any]
    onboarding: Dict[str, Any]


_PUBLIC_SIGNUP_COPY: Dict[str, Dict[str, Any]] = {
    "special_ai_hybrid": {
        "name": "IT, Digital & Services Multi-activités",
        "name_ar": "المعلوميات والرقمنة والخدمات المتعددة",
        "description": "Projets IT, logiciels, matériel, IA et prestations techniques combinées.",
        "description_ar": "مشاريع تكنولوجيا المعلومات والبرمجيات والعتاد والذكاء الاصطناعي.",
        "keywords": ["it", "digital", "numérique", "ia", "intelligence artificielle", "système", "multi", "informatique", "solution", "plateforme", "portail", "transformation"],
        "examples": ["Transformation digitale & portail web", "Fourniture & intégration IT"],
    },
    "software_data": {
        "name": "Logiciels, Web & Data",
        "name_ar": "البرمجيات والويب والبيانات",
        "description": "Développement applicatif, ERP, cloud, cybersécurité et BI.",
        "description_ar": "تطوير التطبيقات والمواقع والبيانات والأمن السيبراني.",
        "keywords": ["logiciel", "web", "application", "mobile", "erp", "crm", "data", "bi", "cloud", "cybersécurité", "développement", "site", "saas", "licence", "base de données"],
        "examples": ["Développement application métier", "Licence logiciel & hébergement"],
    },
    "it_hardware": {
        "name": "Matériel IT & Réseaux",
        "name_ar": "عتاد المعلوميات والشبكات",
        "description": "PC, serveurs, switches, imprimantes, onduleurs et câblage réseau.",
        "description_ar": "حواسيب، خوادم، طابعات، شبكات وكابلات.",
        "keywords": ["pc", "ordinateur", "portable", "serveur", "switch", "routeur", "wifi", "imprimante", "scanner", "onduleur", "câblage", "réseau", "toner", "bureautique", "hardware"],
        "examples": ["Acquisition ordinateurs & imprimantes", "Câblage réseau & switches"],
    },
    "cctv_security": {
        "name": "Vidéosurveillance & Contrôle d'accès",
        "name_ar": "كاميرات المراقبة والتحكم في الولوج",
        "description": "Caméras IP, NVR, alarmes, interphones, pointeuses et sécurité électronique.",
        "description_ar": "كاميرات المراقبة، أجهزة الإنذار، البصمة والتحكم في الدخول.",
        "keywords": ["caméra", "cctv", "vidéosurveillance", "surveillance", "nvr", "dvr", "alarme", "incendie", "contrôle accès", "pointeuse", "interphone", "visiophone", "sécurité électronique", "badge"],
        "examples": ["Installation caméras IP & NVR", "Système alarme & contrôle d'accès"],
    },
    "btp_construction": {
        "name": "BTP, Génie civil & Travaux",
        "name_ar": "البناء والأشغال العمومية",
        "description": "Construction, rénovation, voirie, assainissement et aménagement.",
        "description_ar": "البناء، الترميم، الطرق، التطهير والتهيئة.",
        "keywords": ["btp", "construction", "travaux", "génie civil", "voirie", "route", "goudron", "assainissement", "maçonnerie", "aménagement", "rénovation", "bâtiment", "étanchéité", "peinture", "menuiserie"],
        "examples": ["Travaux de réhabilitation bâtiment", "Aménagement voirie & trottoirs"],
    },
    "electricite_fluides": {
        "name": "Électricité, Clim & Solaire",
        "name_ar": "الكهرباء والتكييف والطاقة الشمسية",
        "description": "Éclairage public, câblage, climatisation, plomberie et groupes électrogènes.",
        "description_ar": "الإنارة العمومية، التكييف، الترصيص والطاقة الشمسية.",
        "keywords": ["électricité", "électrique", "éclairage", "led", "solaire", "photovoltaïque", "climatisation", "clim", "cvc", "plomberie", "groupe électrogène", "pompe", "fluides", "chauffage", "poste transformateur"],
        "examples": ["Acquisition & pose climatiseurs", "Éclairage public LED / solaire"],
    },
    "medical_pharma": {
        "name": "Médical, Labo & Pharma",
        "name_ar": "الطب والمختبرات والصيدلة",
        "description": "Dispositifs médicaux, réactifs, équipements hospitaliers et consommables.",
        "description_ar": "المعدات الطبية، الكواشف والمستلزمات الاستشفائية.",
        "keywords": ["médical", "biomédical", "hôpital", "chu", "santé", "pharma", "médicament", "réactif", "laboratoire", "consommable", "échographe", "dentaire", "chirurgie", "endoscopie", "dispositif"],
        "examples": ["Fourniture dispositifs médicaux", "Réactifs & consommables de laboratoire"],
    },
    "transport_vehicules": {
        "name": "Véhicules, Engins & Pièces",
        "name_ar": "المركبات والآليات وقطع الغيار",
        "description": "Voitures, utilitaires, pièces de rechange, pneus, carburant et location.",
        "description_ar": "السيارات، الشاحنات، قطع الغيار، الإطارات والوقود.",
        "keywords": ["véhicule", "voiture", "camion", "engin", "pièce", "rechange", "pneu", "pneumatique", "vidange", "entretien auto", "carburant", "gasoil", "location voiture", "transport", "ambulance", "bus"],
        "examples": ["Pièces de rechange & pneumatiques", "Entretien & location de véhicules"],
    },
    "nettoyage_gardiennage": {
        "name": "Nettoyage, Gardiennage & Hygiène",
        "name_ar": "النظافة والحراسة والحدائق",
        "description": "Gardiennage, propreté des locaux, désinfection et espaces verts.",
        "description_ar": "خدمات الحراسة، النظافة، التعقيم وصيانة المساحات الخضراء.",
        "keywords": ["nettoyage", "gardiennage", "sécurité privée", "propreté", "hygiène", "désinfection", "dératisation", "espace vert", "jardinage", "entretien locaux", "agent", "facility"],
        "examples": ["Prestation de nettoyage des locaux", "Gardiennage & sécurité des sites"],
    },
    "bureau_mobilier": {
        "name": "Fournitures & Mobilier de bureau",
        "name_ar": "اللوازم والمفروشات المكتبية",
        "description": "Papeterie, mobilier ergonomique, rayonnages et fournitures courantes.",
        "description_ar": "الوراقة، الأثاث المكتبي واللوازم الإدارية.",
        "keywords": ["fourniture", "bureau", "papeterie", "mobilier", "chaise", "fauteuil", "armoire", "rayonnage", "cartouche", "papier", "classeur", "table", "rideau"],
        "examples": ["Fournitures de bureau & papeterie", "Mobilier administratif & chaises"],
    },
    "etudes_conseil": {
        "name": "Études, Audit & Formation",
        "name_ar": "الدراسات والتدقيق والتكوين",
        "description": "Conseil, ingénierie, assistance technique, topographie et formation.",
        "description_ar": "الاستشارة، الدراسات التقنية، الطبوغرافيا والتكوين.",
        "keywords": ["étude", "conseil", "audit", "formation", "assistance technique", "ingénierie", "topographie", "architecture", "maîtrise", "bet", "laboratoire essai", "expertise", "accompagnement", "diagnostic"],
        "examples": ["Étude technique / assistance maîtrise", "Formation continue & audit"],
    },
    "communication_event": {
        "name": "Communication, Event & Impression",
        "name_ar": "التواصل والتظاهرات والطباعة",
        "description": "Événementiel, stands, signalétique, impression et audiovisuel.",
        "description_ar": "تنظيم التظاهرات، الطباعة، الإشهار والسمعي البصري.",
        "keywords": ["communication", "événement", "événementiel", "stand", "impression", "imprimerie", "flyer", "affiche", "signalétique", "banderole", "audiovisuel", "vidéo", "photo", "sonorisation", "traiteur", "publicité"],
        "examples": ["Travaux d'impression & signalétique", "Organisation séminaire & stands"],
    },
}

_SIGNUP_SECTOR_COUNTS_CACHE: Optional[tuple[float, Dict[str, Dict[str, Any]]]] = None
_SIGNUP_SECTOR_COUNTS_TTL_SEC = 300.0


def _norm_ascii(text: str) -> str:
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(ch for ch in raw if not unicodedata.combining(ch))


def _list_public_signup_sectors() -> List[Dict[str, Any]]:
    from src.profiles.loader import (
        DEFAULT_SECTOR_ICON_KEYS,
        DEFAULT_SECTOR_ICONS,
        DEFAULT_SECTOR_TONES,
        load_all_profiles,
    )

    items: List[Dict[str, Any]] = []
    for prof in load_all_profiles(include_inactive=False):
        slug = (prof.profile_id or "").strip()
        if not slug or slug in _PRIVATE_SIGNUP_SLUGS:
            continue
        copy = _PUBLIC_SIGNUP_COPY.get(slug) or {}
        items.append(
            {
                "id": slug,
                "name": copy.get("name") or prof.profile_name,
                "name_ar": copy.get("name_ar") or copy.get("name") or prof.profile_name,
                "icon": prof.icon or DEFAULT_SECTOR_ICONS.get(slug, "🏷️"),
                "icon_key": DEFAULT_SECTOR_ICON_KEYS.get(slug, "tag"),
                "tone": DEFAULT_SECTOR_TONES.get(slug, "emerald"),
                "description": copy.get("description") or (prof.description or "")[:140],
                "description_ar": copy.get("description_ar") or copy.get("description") or "",
                "keywords": list(copy.get("keywords") or []),
                "examples": list(copy.get("examples") or []),
            }
        )
    return items


async def _get_live_sector_counts(session: AsyncSession) -> Dict[str, Dict[str, Any]]:
    """Lightweight cached count of currently open BDC/AO tenders matched per public signup sector."""
    global _SIGNUP_SECTOR_COUNTS_CACHE
    now_mono = time.monotonic()
    if _SIGNUP_SECTOR_COUNTS_CACHE and (now_mono - _SIGNUP_SECTOR_COUNTS_CACHE[0]) < _SIGNUP_SECTOR_COUNTS_TTL_SEC:
        return _SIGNUP_SECTOR_COUNTS_CACHE[1]

    out: Dict[str, Dict[str, Any]] = {
        slug: {"active_bdc": 0, "active_ao": 0, "total": 0, "sample_titles": []}
        for slug in _PUBLIC_SIGNUP_COPY
    }
    try:
        from src.models.tender import Tender

        now_utc = datetime.now(timezone.utc)
        rows = (
            await session.execute(
                select(Tender.source_type, Tender.title)
                .where(Tender.status == "active", Tender.deadline_at > now_utc)
                .order_by(Tender.deadline_at.desc())
                .limit(3500)
            )
        ).all()
        if not rows:
            return {}
        compiled = [
            (slug, [_norm_ascii(tok) for tok in (meta.get("keywords") or []) if len(tok) >= 3])
            for slug, meta in _PUBLIC_SIGNUP_COPY.items()
        ]
        for s_type, title in rows:
            norm_t = _norm_ascii(title or "")
            if not norm_t:
                continue
            is_ao = str(s_type or "bdc").lower() == "ao"
            for slug, toks in compiled:
                if any(tok in norm_t for tok in toks):
                    bucket = out[slug]
                    if is_ao:
                        bucket["active_ao"] += 1
                    else:
                        bucket["active_bdc"] += 1
                    bucket["total"] += 1
                    if len(bucket["sample_titles"]) < 2:
                        clean_t = " ".join(str(title or "").split())[:68]
                        if clean_t and clean_t not in bucket["sample_titles"]:
                            bucket["sample_titles"].append(clean_t)
        _SIGNUP_SECTOR_COUNTS_CACHE = (now_mono, out)
        return out
    except Exception:
        return {}


def _load_secondary_profiles(raw_slugs: Optional[List[str]], primary_slug: str) -> List[tuple[str, str, str]]:
    """Resolve up to 2 valid unique public secondary profiles (ignores primary/private/invalid)."""
    from src.profiles.loader import load_profile, resolve_profile_slug
    import yaml as _yaml

    if not raw_slugs:
        return []
    out: List[tuple[str, str, str]] = []
    seen = {primary_slug}
    for raw in raw_slugs:
        if len(out) >= 2:
            break
        cleaned = str(raw or "").strip()
        if not cleaned:
            continue
        resolved = resolve_profile_slug(cleaned) or cleaned.lower()
        if resolved in _PRIVATE_SIGNUP_SLUGS or resolved in seen:
            continue
        try:
            prof = load_profile(resolved)
        except FileNotFoundError:
            continue
        final_slug = prof.profile_id or resolved
        if final_slug in seen or final_slug in _PRIVATE_SIGNUP_SLUGS:
            continue
        seen.add(final_slug)
        yaml_str = _yaml.safe_dump(
            prof.model_dump(exclude={"profile_id"}, exclude_none=True),
            allow_unicode=True,
            sort_keys=False,
        )
        out.append((final_slug, prof.profile_name, yaml_str))
    return out


@router.get("/signup-options")
async def get_signup_options(session: AsyncSession = Depends(get_db_session)) -> Dict[str, Any]:
    """Public metadata for the 3-step landing & Google onboarding sector picker."""
    sectors = _list_public_signup_sectors()
    live_counts = await _get_live_sector_counts(session)
    for sec in sectors:
        c = live_counts.get(sec["id"])
        sec["live_counts"] = c if (c and c.get("total", 0) > 0) else None
    return {
        "sectors": sectors,
        "regions": MOROCCAN_REGIONS,
        "default_sector": "special_ai_hybrid",
        "default_region": "Tout le Maroc",
        "max_secondary_sectors": 2,
        "min_password_length": 8,
    }


async def _provision_self_serve_workspace(
    session: AsyncSession,
    *,
    clean_email: str,
    password: Optional[str],
    company_name: str,
    display_name: str,
    sector_slug: str,
    sector_name: str,
    sector_yaml: str,
    secondary_profiles: Optional[List[tuple[str, str, str]]] = None,
    clean_region: str,
    alerts_enabled: bool,
    email_verified: bool = False,
    google_sub: Optional[str] = None,
    auth_provider: str = "password",
) -> tuple[Tenant, DBUser]:
    existing_email = (
        await session.execute(select(DBUser).where(DBUser.email.ilike(clean_email)))
    ).scalar_one_or_none()
    if existing_email is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Un compte existe déjà avec cette adresse email. Connectez-vous pour accéder à votre espace.",
        )

    base_slug = _slugify_company(company_name)
    candidate_slug = base_slug
    existing_tenant = (
        await session.execute(select(Tenant).where(Tenant.slug == candidate_slug))
    ).scalar_one_or_none()
    if existing_tenant is not None:
        candidate_slug = f"{base_slug[:40]}-{uuid.uuid4().hex[:6]}"

    raw_username = re.sub(r"[^a-z0-9._-]", "", clean_email.split("@")[0]) or "user"
    candidate_username = raw_username[:56]
    existing_username = (
        await session.execute(select(DBUser).where(DBUser.username.ilike(candidate_username)))
    ).scalar_one_or_none()
    if existing_username is not None:
        candidate_username = f"{candidate_username[:48]}_{uuid.uuid4().hex[:6]}"

    from src.core.entitlements import compute_launch_trial_end

    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    region_pref = clean_region or "Tout le Maroc"
    trial_ends_at = compute_launch_trial_end()

    tenant = Tenant(
        id=tenant_id,
        slug=candidate_slug,
        company_name=company_name,
        plan="launch_free",
        plan_status="launch_free",
        trial_ends_at=trial_ends_at,
        cohort=settings.launch_cohort_tag,
        billing_email=clean_email,
        billing_cycle="annual",
        is_active=True,
        company_details={
            "raison_social": company_name,
            "email": clean_email,
            "ville": "" if region_pref == "Tout le Maroc" else region_pref,
        },
        settings={
            "onboarding_completed": True,
            "onboarding_source": "self_serve_3step",
            "onboarding_region": region_pref,
            "primary_sector": sector_slug,
            "secondary_sectors": [s for s, _, _ in (secondary_profiles or [])],
        },
    )
    session.add(tenant)
    await session.flush()

    now_utc = datetime.now(timezone.utc)
    grace_hours = max(1, int(getattr(settings, "email_verification_grace_hours", 12) or 12))
    stored_password_hash = hash_password(password) if password else f"!oauth-{auth_provider}!:{uuid.uuid4().hex}"

    db_user = DBUser(
        id=user_id,
        tenant_id=tenant_id,
        email=clean_email,
        username=candidate_username,
        password_hash=stored_password_hash,
        full_name=display_name,
        role="admin",
        title="Fondateur / Administrateur",
        avatar_color="emerald",
        is_active=True,
        is_platform_admin=False,
        default_profile=sector_slug,
        allowed_profiles=["*"],
        email_verified=email_verified,
        email_verified_at=now_utc if email_verified else None,
        verification_deadline_at=None if email_verified else (now_utc + timedelta(hours=grace_hours)),
        google_sub=google_sub,
        auth_provider=auth_provider,
    )
    session.add(db_user)

    session.add(
        CompanyProfile(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            profile_slug=sector_slug,
            profile_name=sector_name,
            config_yaml=sector_yaml,
            is_active=True,
        )
    )

    session.add(
        NotificationPreference(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            user_email=clean_email,
            timezone="Africa/Casablanca",
            quiet_hours_enabled=True,
            quiet_start="20:00",
            quiet_end="07:30",
            p0_bypass_quiet_hours=True,
            digest_enabled=alerts_enabled,
            digest_hour=8,
            email_instant_enabled=alerts_enabled,
            pwa_push_enabled=True,
        )
    )

    session.add(
        ProfileAlertSubscription(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            profile_id=sector_slug,
            user_email=clean_email,
            min_score=Decimal("70.00"),
            digest_enabled=alerts_enabled,
            instant_enabled=alerts_enabled,
            is_active=alerts_enabled,
        )
    )
    for sec_slug, sec_name, sec_yaml in (secondary_profiles or []):
        session.add(
            CompanyProfile(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                profile_slug=sec_slug,
                profile_name=sec_name,
                config_yaml=sec_yaml,
                is_active=True,
            )
        )
        session.add(
            ProfileAlertSubscription(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                profile_id=sec_slug,
                user_email=clean_email,
                min_score=Decimal("70.00"),
                digest_enabled=alerts_enabled,
                instant_enabled=alerts_enabled,
                is_active=alerts_enabled,
            )
        )

    await session.commit()
    return tenant, db_user


def _enqueue_new_subscription_notice(
    background_tasks: Optional[BackgroundTasks],
    *,
    company_name: str,
    full_name: str,
    subscriber_email: str,
    sector_name: str,
    sector_slug: str,
    region: str,
    alerts_enabled: bool,
    auth_provider: str,
    email_verified: bool,
    plan_label: str,
    trial_ends_at: Any,
    tenant_slug: str,
) -> None:
    """Schedules the internal new-subscription email without adding latency to signup."""
    if background_tasks is None:
        return

    signed_up_at = datetime.now(timezone.utc)

    async def _send_notice() -> None:
        try:
            from src.alerts.email_dispatcher import EmailDispatcher

            await EmailDispatcher().send_new_subscription_notice(
                company_name=company_name,
                full_name=full_name,
                subscriber_email=subscriber_email,
                sector_name=sector_name,
                sector_slug=sector_slug,
                region=region,
                alerts_enabled=alerts_enabled,
                auth_provider=auth_provider,
                email_verified=email_verified,
                plan_label=plan_label,
                trial_ends_at=trial_ends_at,
                tenant_slug=tenant_slug,
                signed_up_at=signed_up_at,
            )
        except Exception as notice_exc:
            logger.warning(f"New subscription notice dispatch failed for {subscriber_email}: {notice_exc}")

    background_tasks.add_task(_send_notice)


@router.post("/register", response_model=SelfServeRegisterResponse, status_code=status.HTTP_201_CREATED)
async def self_serve_register(
    req: SelfServeRegisterRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db_session),
):
    """
    Frictionless 3-step self-serve workspace subscription:
    creates isolated Tenant + Admin User + Sector anchor + Alert preferences and logs in immediately.
    """
    if (req.website or "").strip():
        raise HTTPException(status_code=400, detail="Requête invalide.")

    client_ip = _client_ip_from_request(request)
    _check_register_rate_limit(client_ip)
    _record_register_attempt(client_ip)

    clean_email = req.email.strip().lower()
    if clean_email in SYSTEM_USERS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Un compte existe déjà avec cette adresse email. Connectez-vous pour accéder à votre espace.",
        )

    from src.profiles.loader import load_profile, resolve_profile_slug
    import yaml as _yaml

    resolved_slug = resolve_profile_slug(req.sector_slug) or req.sector_slug.strip().lower()
    if resolved_slug in _PRIVATE_SIGNUP_SLUGS:
        resolved_slug = "special_ai_hybrid"
    try:
        loaded_prof = load_profile(resolved_slug)
        sector_slug = loaded_prof.profile_id or resolved_slug
        sector_name = loaded_prof.profile_name
        sector_yaml = _yaml.safe_dump(
            loaded_prof.model_dump(exclude={"profile_id"}, exclude_none=True),
            allow_unicode=True,
            sort_keys=False,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=422, detail=f"Secteur '{req.sector_slug}' introuvable.")

    secondary_profiles = _load_secondary_profiles(req.secondary_sectors, sector_slug)
    secondary_slugs = [s for s, _, _ in secondary_profiles]
    notice_sector_name = sector_name
    if secondary_profiles:
        notice_sector_name = f"{sector_name} (+ {', '.join(n for _, n, _ in secondary_profiles)})"

    display_name = _derive_display_name(req.full_name, clean_email, req.company_name)
    clean_region = (req.region or "Tout le Maroc").strip() or "Tout le Maroc"

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    try:
        if dialect == "postgresql":
            async with system_db_session() as sys_session:
                tenant, db_user = await _provision_self_serve_workspace(
                    sys_session,
                    clean_email=clean_email,
                    password=req.password,
                    company_name=req.company_name,
                    display_name=display_name,
                    sector_slug=sector_slug,
                    sector_name=sector_name,
                    sector_yaml=sector_yaml,
                    secondary_profiles=secondary_profiles,
                    clean_region=clean_region,
                    alerts_enabled=req.alerts_enabled,
                )
        else:
            tenant, db_user = await _provision_self_serve_workspace(
                session,
                clean_email=clean_email,
                password=req.password,
                company_name=req.company_name,
                display_name=display_name,
                sector_slug=sector_slug,
                sector_name=sector_name,
                sector_yaml=sector_yaml,
                secondary_profiles=secondary_profiles,
                clean_region=clean_region,
                alerts_enabled=req.alerts_enabled,
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(f"Self-serve registration failed for {clean_email}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service d'inscription momentanément indisponible. Réessayez dans quelques instants.",
        )

    set_user_profile_scope(clean_email, sector_slug, ["*"])
    invalidate_auth_user_cache(clean_email)

    api_user = User(
        id=str(db_user.id),
        email=clean_email,
        username=db_user.username,
        full_name=db_user.full_name,
        role=db_user.role,
        title=db_user.title,
        avatar_color=db_user.avatar_color,
        permissions=ROLE_PERMISSIONS.get(db_user.role, ROLE_PERMISSIONS["admin"]),
        is_active=True,
        tenant_id=str(tenant.id),
        is_platform_admin=False,
        token_version=int(getattr(db_user, "token_version", 1) or 1),
        default_profile=sector_slug,
        allowed_profiles=["*"],
        **build_user_verification_fields(db_user),
    )
    token = create_session_token(
        api_user.email,
        api_user.role,
        tenant_id=api_user.tenant_id,
        user_id=api_user.id,
        is_platform_admin=False,
        token_version=api_user.token_version,
    )
    from src.core.entitlements import resolve_tenant_entitlements

    entitlements = resolve_tenant_entitlements(tenant, active_users_count=1)
    _set_session_cookie(response, request, token)

    # Dispatch initial 6-digit verification code asynchronously (zero signup latency)
    async def _send_initial_otp() -> None:
        try:
            from src.services.email_otp_service import email_otp_service
            from src.alerts.email_dispatcher import EmailDispatcher

            issued = await email_otp_service.issue_code(
                clean_email,
                purpose="verify_email",
                client_ip=client_ip,
                bypass_cooldown=True,
            )
            if issued.ok and issued.code:
                await EmailDispatcher().send_otp_code_email(
                    to_email=clean_email,
                    full_name=display_name,
                    code=issued.code,
                    purpose="verify_email",
                    expires_minutes=max(1, issued.expires_in // 60),
                )
        except Exception as otp_exc:
            logger.warning(f"Initial verification OTP dispatch failed for {clean_email}: {otp_exc}")

    background_tasks.add_task(_send_initial_otp)
    _enqueue_new_subscription_notice(
        background_tasks,
        company_name=tenant.company_name,
        full_name=display_name,
        subscriber_email=clean_email,
        sector_name=notice_sector_name,
        sector_slug=sector_slug,
        region=clean_region,
        alerts_enabled=req.alerts_enabled,
        auth_provider="password",
        email_verified=False,
        plan_label=entitlements.plan_label,
        trial_ends_at=tenant.trial_ends_at,
        tenant_slug=tenant.slug,
    )
    logger.info(f"Self-serve signup completed: tenant={tenant.slug} ({tenant.id}) user={clean_email} sector={sector_slug}")

    return SelfServeRegisterResponse(
        token=token,
        user=api_user,
        tenant={
            "id": str(tenant.id),
            "slug": tenant.slug,
            "company_name": tenant.company_name,
            "plan": tenant.plan,
            "plan_status": tenant.plan_status,
            "trial_ends_at": tenant.trial_ends_at.isoformat() if tenant.trial_ends_at else None,
            "cohort": tenant.cohort,
            "entitlements": entitlements.model_dump(),
        },
        onboarding={
            "sector_slug": sector_slug,
            "sector_name": sector_name,
            "secondary_sectors": secondary_slugs,
            "region": clean_region,
            "alerts_enabled": req.alerts_enabled,
            "next_profile_completion": "/admin/profil-entreprise",
        },
    )


# ---------------------------------------------------------------------------
# Phase 1 Auth: Public Providers + 6-Digit Email OTP + Google 1-Click Sign-In
# ---------------------------------------------------------------------------

class OtpVerifyCodeRequest(BaseModel):
    code: str = Field(..., min_length=4, max_length=12)


class ChangeUnverifiedEmailRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)


class OtpLoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)


class OtpLoginVerifyRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    code: str = Field(..., min_length=4, max_length=12)


class GoogleAuthRequest(BaseModel):
    credential: str = Field(..., min_length=20, max_length=4096)
    sector_slug: Optional[str] = None
    secondary_sectors: List[str] = Field(default_factory=list, max_length=3)
    company_name: Optional[str] = None
    region: Optional[str] = None
    alerts_enabled: bool = True


class GoogleCompleteOnboardingRequest(BaseModel):
    onboarding_token: str = Field(..., min_length=20, max_length=2048)
    company_name: str = Field(..., min_length=2, max_length=120)
    sector_slug: str = Field(..., min_length=2, max_length=80)
    secondary_sectors: List[str] = Field(default_factory=list, max_length=3)
    region: Optional[str] = None
    alerts_enabled: bool = True


def _build_api_user_from_db(db_user: DBUser, *, explicit_notif: Optional[str] = None) -> User:
    scope = get_user_profile_scope(db_user.email, db_user.role)
    notif_fields = build_user_notification_fields(db_user.email, explicit_notif)
    return User(
        id=str(db_user.id),
        email=db_user.email,
        username=db_user.username,
        full_name=db_user.full_name,
        role=db_user.role,
        title=db_user.title,
        avatar_color=db_user.avatar_color,
        permissions=db_user.permissions,
        is_active=db_user.is_active,
        tenant_id=str(getattr(db_user, "tenant_id", DEFAULT_TENANT_ID)),
        is_platform_admin=bool(getattr(db_user, "is_platform_admin", False)),
        token_version=int(getattr(db_user, "token_version", 1) or 1),
        default_profile=getattr(db_user, "default_profile", None) or scope["default_profile"],
        allowed_profiles=getattr(db_user, "allowed_profiles", None) or scope["allowed_profiles"],
        functional_role=getattr(db_user, "functional_role", None),
        custom_permissions=getattr(db_user, "custom_permissions", None),
        onboarding_dismissed=bool(getattr(db_user, "onboarding_dismissed", False)),
        **notif_fields,
        **build_user_verification_fields(db_user),
    )


@router.get("/providers")
async def get_auth_providers() -> Dict[str, Any]:
    """Returns public authentication capabilities (Google GIS Client ID + Email OTP)."""
    from src.services.google_auth_service import is_google_auth_configured

    client_id = (getattr(settings, "google_oauth_client_id", None) or "").strip() or None
    return {
        "google_enabled": is_google_auth_configured(),
        "google_client_id": client_id,
        "otp_enabled": True,
        "verification_grace_hours": max(1, int(getattr(settings, "email_verification_grace_hours", 12) or 12)),
    }


@router.post("/otp/verify-email")
async def verify_my_email_otp(
    req: OtpVerifyCodeRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Verifies the 6-digit OTP for the signed-in user and lifts the 12h verification deadline."""
    from src.services.email_otp_service import email_otp_service

    if user.email_verified:
        return {"status": "ok", "message": "Votre adresse e-mail est déjà vérifiée.", "user": user.model_dump()}

    clean_email = (user.email or "").strip().lower()
    res = await email_otp_service.verify_code(clean_email, req.code, purpose="verify_email")
    if not res.ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=res.message)

    now_utc = datetime.now(timezone.utc)
    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)

    async def _mark_verified(db: AsyncSession) -> Optional[DBUser]:
        stmt = select(DBUser).where(DBUser.email == clean_email)
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        row.email_verified = True
        row.email_verified_at = now_utc
        row.verification_deadline_at = None
        await db.commit()
        await db.refresh(row)
        return row

    if dialect == "postgresql":
        async with system_db_session() as sys_db:
            db_user = await _mark_verified(sys_db)
    else:
        db_user = await _mark_verified(session)

    invalidate_auth_user_cache(clean_email)
    updated_user = _build_api_user_from_db(db_user) if db_user is not None else user.model_copy(
        update={
            "email_verified": True,
            "verification_deadline_at": None,
            "verification_locked": False,
            "verification_seconds_remaining": None,
        }
    )
    return {
        "status": "ok",
        "message": "Adresse e-mail vérifiée ! Votre compte est désormais pleinement activé.",
        "user": updated_user.model_dump(),
    }


@router.post("/otp/resend-verification")
async def resend_verification_otp(
    request: Request,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Re-sends a fresh 6-digit verification code (60s cooldown) to the authenticated unverified user."""
    from src.services.email_otp_service import email_otp_service
    from src.alerts.email_dispatcher import EmailDispatcher

    if user.email_verified:
        return {"status": "ok", "message": "Votre adresse e-mail est déjà vérifiée.", "retry_after": 0}

    clean_email = (user.email or "").strip().lower()
    if not is_valid_email_address(clean_email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Adresse e-mail invalide. Cliquez sur « Corriger l'e-mail » pour la mettre à jour.",
        )

    client_ip = _client_ip_from_request(request)
    issued = await email_otp_service.issue_code(clean_email, purpose="verify_email", client_ip=client_ip)
    if not issued.ok:
        code_status = status.HTTP_429_TOO_MANY_REQUESTS if issued.error_code in ("COOLDOWN", "RATE_LIMITED") else status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code_status, detail=issued.message)

    sent_ok = await EmailDispatcher().send_otp_code_email(
        to_email=clean_email,
        full_name=user.full_name or clean_email,
        code=issued.code or "",
        purpose="verify_email",
        expires_minutes=max(1, issued.expires_in // 60),
    )
    if not sent_ok:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Impossible d'envoyer le code pour le moment. Réessayez dans quelques instants.",
        )
    return {
        "status": "ok",
        "message": f"Un nouveau code à 6 chiffres a été envoyé à {clean_email}.",
        "retry_after": 60,
    }


@router.patch("/me/change-unverified-email")
async def change_unverified_email(
    req: ChangeUnverifiedEmailRequest,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Allows an unverified user to fix a signup email typo and immediately receives a fresh OTP."""
    from src.services.email_otp_service import email_otp_service
    from src.alerts.email_dispatcher import EmailDispatcher

    if user.email_verified:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Votre adresse e-mail est déjà vérifiée.")

    new_email = (req.email or "").strip().lower()
    old_email = (user.email or "").strip().lower()
    if not is_valid_email_address(new_email):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Adresse e-mail invalide.")
    if new_email in SYSTEM_USERS:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cette adresse e-mail est déjà utilisée.")

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)

    async def _update_email(db: AsyncSession) -> DBUser:
        if new_email != old_email:
            clash = (await db.execute(select(DBUser).where(DBUser.email == new_email))).scalar_one_or_none()
            if clash is not None:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Un compte existe déjà avec cette adresse e-mail.")
        row = (await db.execute(select(DBUser).where(DBUser.email == old_email))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Compte introuvable.")
        row.email = new_email
        await db.execute(
            update(NotificationPreference)
            .where(NotificationPreference.tenant_id == row.tenant_id, NotificationPreference.user_email == old_email)
            .values(user_email=new_email)
        )
        await db.execute(
            update(ProfileAlertSubscription)
            .where(ProfileAlertSubscription.tenant_id == row.tenant_id, ProfileAlertSubscription.user_email == old_email)
            .values(user_email=new_email)
        )
        await db.commit()
        await db.refresh(row)
        return row

    if dialect == "postgresql":
        async with system_db_session() as sys_db:
            db_user = await _update_email(sys_db)
    else:
        db_user = await _update_email(session)

    invalidate_auth_user_cache(old_email)
    invalidate_auth_user_cache(new_email)
    set_user_profile_scope(new_email, db_user.default_profile, db_user.allowed_profiles)
    await email_otp_service.clear_for_email(old_email, purpose="verify_email")

    updated_user = _build_api_user_from_db(db_user)
    new_token = create_session_token(
        updated_user.email,
        updated_user.role,
        tenant_id=updated_user.tenant_id,
        user_id=updated_user.id,
        is_platform_admin=updated_user.is_platform_admin,
        token_version=updated_user.token_version,
    )
    _set_session_cookie(response, request, new_token)

    client_ip = _client_ip_from_request(request)
    issued = await email_otp_service.issue_code(new_email, purpose="verify_email", client_ip=client_ip, bypass_cooldown=True)
    if issued.ok and issued.code:
        try:
            await EmailDispatcher().send_otp_code_email(
                to_email=new_email,
                full_name=updated_user.full_name or new_email,
                code=issued.code,
                purpose="verify_email",
                expires_minutes=max(1, issued.expires_in // 60),
            )
        except Exception as exc:
            logger.warning(f"Failed to dispatch OTP after email correction for {new_email}: {exc}")

    return {
        "status": "ok",
        "message": f"E-mail mis à jour vers {new_email}. Un nouveau code à 6 chiffres vient d'être envoyé.",
        "token": new_token,
        "user": updated_user.model_dump(),
    }


@router.post("/otp/login-request")
async def request_login_otp(
    req: OtpLoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Requests a 6-digit passwordless login code without disclosing whether the account exists."""
    from src.services.email_otp_service import email_otp_service
    from src.alerts.email_dispatcher import EmailDispatcher

    clean_email = (req.email or "").strip().lower()
    generic_msg = "Si un compte actif existe pour cette adresse, un code de connexion à 6 chiffres vient d'être envoyé."
    if not is_valid_email_address(clean_email):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Veuillez saisir une adresse e-mail valide.")

    client_ip = _client_ip_from_request(request)
    db_user = await find_user_in_db(clean_email, session)
    if db_user is not None and db_user.is_active:
        issued = await email_otp_service.issue_code(clean_email, purpose="login_otp", client_ip=client_ip)
        if not issued.ok:
            if issued.error_code in ("COOLDOWN", "RATE_LIMITED"):
                raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=issued.message)
        elif issued.code:
            try:
                await EmailDispatcher().send_otp_code_email(
                    to_email=clean_email,
                    full_name=getattr(db_user, "full_name", "") or clean_email,
                    code=issued.code,
                    purpose="login_otp",
                    expires_minutes=max(1, issued.expires_in // 60),
                )
            except Exception as exc:
                logger.warning(f"Login OTP email dispatch failed for {clean_email}: {exc}")

    return {"status": "ok", "message": generic_msg, "retry_after": 60}


@router.post("/otp/login-verify", response_model=LoginResponse)
async def verify_login_otp(
    req: OtpLoginVerifyRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
):
    """Authenticates a user via a 6-digit email OTP and automatically marks the email as verified."""
    from src.services.email_otp_service import email_otp_service

    clean_email = (req.email or "").strip().lower()
    if not is_valid_email_address(clean_email):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Adresse e-mail invalide.")

    res = await email_otp_service.verify_code(clean_email, req.code, purpose="login_otp")
    if not res.ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=res.message)

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    now_utc = datetime.now(timezone.utc)

    async def _load_and_verify(db: AsyncSession) -> Optional[DBUser]:
        row = (await db.execute(select(DBUser).where(DBUser.email == clean_email))).scalar_one_or_none()
        if row is None:
            return None
        if not row.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ce compte utilisateur est désactivé.")
        if not getattr(row, "email_verified", True):
            row.email_verified = True
            row.email_verified_at = now_utc
            row.verification_deadline_at = None
            await db.commit()
            await db.refresh(row)
        return row

    if dialect == "postgresql":
        async with system_db_session() as sys_db:
            db_user = await _load_and_verify(sys_db)
    else:
        db_user = await _load_and_verify(session)

    if db_user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Compte introuvable ou code invalide.")

    invalidate_auth_user_cache(clean_email)
    api_user = _build_api_user_from_db(db_user)
    token = create_session_token(
        api_user.email,
        api_user.role,
        tenant_id=api_user.tenant_id,
        user_id=api_user.id,
        is_platform_admin=api_user.is_platform_admin,
        token_version=api_user.token_version,
    )
    _set_session_cookie(response, request, token)
    return LoginResponse(token=token, user=api_user)


@router.post("/google")
async def authenticate_with_google(
    req: GoogleAuthRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Google Identity Services 1-Click Sign-In & Sign-Up endpoint."""
    from src.services.google_auth_service import (
        create_google_onboarding_token,
        verify_google_id_token,
    )

    try:
        identity = await verify_google_id_token(req.credential)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    now_utc = datetime.now(timezone.utc)

    async def _find_and_link(db: AsyncSession) -> Optional[DBUser]:
        stmt = select(DBUser).where(or_(DBUser.google_sub == identity.sub, DBUser.email == identity.email))
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        if not row.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ce compte utilisateur est désactivé.")
        changed = False
        if not row.google_sub:
            row.google_sub = identity.sub
            changed = True
        if not getattr(row, "email_verified", True):
            row.email_verified = True
            row.email_verified_at = now_utc
            row.verification_deadline_at = None
            changed = True
        if changed:
            await db.commit()
            await db.refresh(row)
        return row

    if dialect == "postgresql":
        async with system_db_session() as sys_db:
            existing_user = await _find_and_link(sys_db)
    else:
        existing_user = await _find_and_link(session)

    if existing_user is not None:
        invalidate_auth_user_cache(existing_user.email)
        api_user = _build_api_user_from_db(existing_user)
        token = create_session_token(
            api_user.email,
            api_user.role,
            tenant_id=api_user.tenant_id,
            user_id=api_user.id,
            is_platform_admin=api_user.is_platform_admin,
            token_version=api_user.token_version,
        )
        _set_session_cookie(response, request, token)
        return {"status": "authenticated", "token": token, "user": api_user.model_dump()}

    # New user: if sector_slug was already chosen (e.g. on /inscription), provision immediately in 1 click!
    if (req.sector_slug or "").strip():
        return await _complete_google_signup_internal(
            identity=identity,
            company_name=(req.company_name or "").strip() or identity.full_name or identity.email.split("@", 1)[0],
            sector_slug=req.sector_slug.strip(),
            secondary_sectors=req.secondary_sectors,
            region=(req.region or "Tout le Maroc").strip() or "Tout le Maroc",
            alerts_enabled=req.alerts_enabled,
            request=request,
            response=response,
            session=session,
            background_tasks=background_tasks,
        )

    onboarding_token = create_google_onboarding_token(identity)
    return {
        "status": "needs_onboarding",
        "onboarding_token": onboarding_token,
        "email": identity.email,
        "full_name": identity.full_name,
    }


async def _complete_google_signup_internal(
    *,
    identity: Any,
    company_name: str,
    sector_slug: str,
    secondary_sectors: Optional[List[str]] = None,
    region: str,
    alerts_enabled: bool,
    request: Request,
    response: Response,
    session: AsyncSession,
    background_tasks: Optional[BackgroundTasks] = None,
) -> Dict[str, Any]:
    from src.profiles.loader import load_profile, resolve_profile_slug
    from src.core.entitlements import resolve_tenant_entitlements
    import yaml as _yaml

    resolved_slug = resolve_profile_slug(sector_slug) or sector_slug.strip().lower()
    if resolved_slug in _PRIVATE_SIGNUP_SLUGS:
        resolved_slug = "special_ai_hybrid"
    try:
        loaded_prof = load_profile(resolved_slug)
        final_slug = loaded_prof.profile_id or resolved_slug
        sector_name = loaded_prof.profile_name
        sector_yaml = _yaml.safe_dump(
            loaded_prof.model_dump(exclude={"profile_id"}, exclude_none=True),
            allow_unicode=True,
            sort_keys=False,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=422, detail=f"Secteur '{sector_slug}' introuvable.")

    secondary_profiles = _load_secondary_profiles(secondary_sectors, final_slug)
    secondary_slugs = [s for s, _, _ in secondary_profiles]
    notice_sector_name = sector_name
    if secondary_profiles:
        notice_sector_name = f"{sector_name} (+ {', '.join(n for _, n, _ in secondary_profiles)})"

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        async with system_db_session() as sys_session:
            tenant, db_user = await _provision_self_serve_workspace(
                sys_session,
                clean_email=identity.email,
                password=None,
                company_name=company_name,
                display_name=identity.full_name,
                sector_slug=final_slug,
                sector_name=sector_name,
                sector_yaml=sector_yaml,
                secondary_profiles=secondary_profiles,
                clean_region=region,
                alerts_enabled=alerts_enabled,
                email_verified=True,
                google_sub=identity.sub,
                auth_provider="google",
            )
    else:
        tenant, db_user = await _provision_self_serve_workspace(
            session,
            clean_email=identity.email,
            password=None,
            company_name=company_name,
            display_name=identity.full_name,
            sector_slug=final_slug,
            sector_name=sector_name,
            sector_yaml=sector_yaml,
            secondary_profiles=secondary_profiles,
            clean_region=region,
            alerts_enabled=alerts_enabled,
            email_verified=True,
            google_sub=identity.sub,
            auth_provider="google",
        )

    set_user_profile_scope(identity.email, final_slug, ["*"])
    invalidate_auth_user_cache(identity.email)
    api_user = _build_api_user_from_db(db_user)
    token = create_session_token(
        api_user.email,
        api_user.role,
        tenant_id=api_user.tenant_id,
        user_id=api_user.id,
        is_platform_admin=False,
        token_version=api_user.token_version,
    )
    entitlements = resolve_tenant_entitlements(tenant, active_users_count=1)
    _set_session_cookie(response, request, token)
    _enqueue_new_subscription_notice(
        background_tasks,
        company_name=tenant.company_name,
        full_name=identity.full_name,
        subscriber_email=identity.email,
        sector_name=notice_sector_name,
        sector_slug=final_slug,
        region=region,
        alerts_enabled=alerts_enabled,
        auth_provider="google",
        email_verified=True,
        plan_label=entitlements.plan_label,
        trial_ends_at=tenant.trial_ends_at,
        tenant_slug=tenant.slug,
    )
    return {
        "status": "authenticated",
        "token": token,
        "user": api_user.model_dump(),
        "tenant": {
            "id": str(tenant.id),
            "slug": tenant.slug,
            "company_name": tenant.company_name,
            "plan": tenant.plan,
            "entitlements": entitlements.model_dump(),
        },
        "onboarding": {
            "sector_slug": final_slug,
            "sector_name": sector_name,
            "secondary_sectors": secondary_slugs,
            "region": region,
            "alerts_enabled": alerts_enabled,
        },
    }


@router.post("/google/complete", status_code=status.HTTP_201_CREATED)
async def complete_google_onboarding(
    req: GoogleCompleteOnboardingRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Completes 1-step workspace creation (Company + Sector) for a new Google Sign-In user."""
    from src.services.google_auth_service import verify_google_onboarding_token

    identity = verify_google_onboarding_token(req.onboarding_token)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session d'inscription Google expirée. Cliquez à nouveau sur « Continuer avec Google ».",
        )

    return await _complete_google_signup_internal(
        identity=identity,
        company_name=req.company_name.strip(),
        sector_slug=req.sector_slug.strip(),
        secondary_sectors=req.secondary_sectors,
        region=(req.region or "Tout le Maroc").strip() or "Tout le Maroc",
        alerts_enabled=req.alerts_enabled,
        request=request,
        response=response,
        session=session,
        background_tasks=background_tasks,
    )


_PUBLIC_SHOWCASE_CACHE: Dict[str, tuple[float, List[Dict[str, Any]]]] = {}
_PUBLIC_SHOWCASE_TTL_SEC = 120.0
_SHOWCASE_RATE_LOG: Dict[str, List[float]] = {}
MAX_SHOWCASE_REQUESTS_PER_MIN = 25


def _check_showcase_rate_limit(client_ip: str) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    now = time.time()
    recent = [ts for ts in _SHOWCASE_RATE_LOG.get(client_ip, []) if now - ts < 60.0]
    _SHOWCASE_RATE_LOG[client_ip] = recent
    if len(recent) >= MAX_SHOWCASE_REQUESTS_PER_MIN:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Limite d'aperçus atteinte. Connectez-vous ou créez un compte gratuit pour analyser toutes les opportunités.",
        )
    _SHOWCASE_RATE_LOG[client_ip].append(now)


def _mask_company_name(name: Optional[str]) -> str:
    raw = re.sub(r"\s+", " ", (name or "").strip())
    if not raw:
        return "Entreprise ciblée"
    parts = raw.split(" ")
    masked_parts = []
    for part in parts[:2]:
        if len(part) <= 2:
            masked_parts.append(part[0] + "*")
        else:
            masked_parts.append(part[:2] + ("*" * min(4, len(part) - 2)))
    if len(parts) > 2:
        masked_parts.append("···")
    return " ".join(masked_parts)


def _opaque_preview_token(portal_id: Optional[int], sector_slug: str) -> Optional[str]:
    if not portal_id:
        return None
    import hashlib
    secret = settings.jwt_secret_key or "bergag-showcase"
    return hashlib.sha256(f"{secret}:{sector_slug}:{portal_id}".encode("utf-8")).hexdigest()[:12]


def _ensure_utc_dt(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _format_showcase_candidate(
    *,
    portal_id: Optional[int],
    source_type: str,
    title: str,
    buyer_name: str,
    location: str,
    main_category: str,
    line_item_count: int,
    match_score: float,
    deadline_at: Optional[datetime],
    matched_label: str,
    prestation_type: Optional[str] = None,
    published_at: Optional[datetime] = None,
    line_items: Optional[List[Dict[str, Any]]] = None,
    is_live: bool = True,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    dl = _ensure_utc_dt(deadline_at)
    pub = _ensure_utc_dt(published_at)
    days_left = 6
    if dl is not None:
        secs = max(0.0, (dl - now).total_seconds())
        days_left = max(0, int(math.ceil(secs / 86400.0)))

    if days_left <= 0:
        deadline_hint = "Clôture aujourd'hui"
    elif days_left == 1:
        deadline_hint = "Clôture demain"
    else:
        deadline_hint = f"Clôture dans {days_left} jours"

    src_clean = "ao" if str(source_type or "").lower() == "ao" else "bdc"
    score_int = max(0, min(100, int(round(match_score))))
    verdict_label = "Très fort alignement" if score_int >= 80 else "Opportunité ciblée"

    clean_title = (title or "").strip()
    clean_buyer = (buyer_name or "Acheteur public").strip()
    clean_loc = (location or "Maroc").strip()
    clean_cat = "Matériel" if (main_category or "") == "Fournitures" else (main_category or "Prestations")
    clean_prestation = (prestation_type or "").strip() or clean_cat
    effective_item_count = max(int(line_item_count or 0), len(line_items or []))
    count_txt = (
        f"Devis détaillé ({effective_item_count} article{'s' if effective_item_count > 1 else ''})"
        if effective_item_count > 0
        else "Devis & bordereau estimatif"
    )
    preview_items: List[Dict[str, Any]] = []
    for li in (line_items or [])[:3]:
        des = re.sub(r"\s+", " ", str(li.get("designation") or "").strip())
        if not des:
            continue
        qty_raw = li.get("quantity")
        try:
            qty_val = float(qty_raw) if qty_raw is not None else 1.0
            qty_fmt: Any = int(qty_val) if qty_val.is_integer() else round(qty_val, 2)
        except (TypeError, ValueError):
            qty_fmt = 1
        preview_items.append(
            {
                "designation": des[:120] + ("…" if len(des) > 120 else ""),
                "unit": str(li.get("unit") or "U")[:16],
                "quantity": qty_fmt,
            }
        )

    return {
        "_portal_id": portal_id,
        "preview_token": None,
        "source_type": src_clean,
        "source_label": "Appel d'offres" if src_clean == "ao" else "Bon de commande",
        "title": clean_title[:150] + ("…" if len(clean_title) > 150 else ""),
        "full_title": clean_title[:420] + ("…" if len(clean_title) > 420 else ""),
        "buyer_name": clean_buyer[:90] + ("…" if len(clean_buyer) > 90 else ""),
        "location": clean_loc[:60],
        "main_category": clean_cat,
        "prestation_type": clean_prestation[:100],
        "published_display": pub.strftime("%d/%m/%Y") if pub else "Récent",
        "deadline_display": dl.strftime("%d/%m/%Y") if dl else "En cours",
        "line_item_count": effective_item_count,
        "line_items_preview": preview_items,
        "remaining_items_count": max(0, effective_item_count - len(preview_items)),
        "match_score": score_int,
        "verdict_label": verdict_label,
        "deadline_hint": deadline_hint,
        "matched_label": matched_label,
        "is_live": is_live,
        "client_report": {
            "buyer_name": clean_buyer[:90] + ("…" if len(clean_buyer) > 90 else ""),
            "points": [
                {"kind": "ok", "text": f"Activité : {matched_label}"},
                {"kind": "ok", "text": f"Zone : {clean_loc[:42]}"},
                {"kind": "warn" if days_left <= 3 else "ok", "text": deadline_hint},
            ],
            "locked_hint": "Historique complet, montants & fréquence client sur votre compte",
        },
        "competitors_report": {
            "points": [
                {"kind": "ok", "text": count_txt},
                {"kind": "info", "text": "Concurrence & attributaires récurrents analysés"},
            ],
            "locked_hint": "Concurrents, prix attribués & marges réservés aux membres",
        },
    }


def _fallback_showcase_offer(selected_sector: Dict[str, str]) -> Dict[str, Any]:
    """Static fallback used only when the database has zero open active tenders."""
    slug = selected_sector.get("id", "special_ai_hybrid")
    name = selected_sector.get("name", "Solutions Numériques & IA")
    samples = {
        "cctv_security": (
            "bdc",
            "Fourniture et installation de caméras de surveillance IP et NVR",
            "Établissement public",
            "Rabat-Salé-Kénitra",
            "Matériel",
            6,
            94,
            "Vidéosurveillance & accès",
            [
                {"designation": "Caméra dôme IP 4MP PoE vision nocturne 30m", "quantity": 12, "unit": "U"},
                {"designation": "Enregistreur NVR 16 canaux 4K avec stockage 8 To", "quantity": 1, "unit": "U"},
                {"designation": "Switch PoE administrable 24 ports Gigabit", "quantity": 2, "unit": "U"},
            ],
        ),
        "it_hardware": (
            "bdc",
            "Acquisition de serveurs, postes informatiques et équipements réseau",
            "Administration publique",
            "Casablanca-Settat",
            "Matériel",
            8,
            92,
            "Infrastructure & matériel IT",
            [
                {"designation": "Ordinateur de bureau professionnel i7 / 16 Go / SSD 512 Go", "quantity": 15, "unit": "U"},
                {"designation": "Serveur rack 2U bi-processeur avec disques SAS RAID", "quantity": 1, "unit": "U"},
                {"designation": "Onduleur Online 3000 VA", "quantity": 2, "unit": "U"},
            ],
        ),
        "software_data": (
            "ao",
            "Développement d'une plateforme digitale et tableau de bord décisionnel",
            "Organisme public",
            "Rabat-Salé-Kénitra",
            "Services",
            4,
            91,
            "Logiciels & solutions web",
            [
                {"designation": "Conception architecture, portail web sécurisé et API REST", "quantity": 1, "unit": "Forfait"},
                {"designation": "Module BI & tableaux de bord de pilotage temps réel", "quantity": 1, "unit": "Forfait"},
                {"designation": "Formation des administrateurs et transfert de compétences", "quantity": 5, "unit": "J/H"},
            ],
        ),
        "btp_construction": (
            "ao",
            "Travaux d'aménagement et de réhabilitation de bâtiments administratifs",
            "Collectivité territoriale",
            "Marrakech-Safi",
            "Travaux",
            12,
            90,
            "BTP & aménagement",
            [
                {"designation": "Revêtement sol en carreaux grès cérame antidérapant", "quantity": 320, "unit": "m²"},
                {"designation": "Faux plafond acoustique démontable 60x60", "quantity": 280, "unit": "m²"},
                {"designation": "Peinture vinylique mate intérieure 2 couches", "quantity": 640, "unit": "m²"},
            ],
        ),
        "medical_pharma": (
            "bdc",
            "Fourniture de consommables de laboratoire et équipements médicaux",
            "Centre hospitalier",
            "Fès-Meknès",
            "Matériel",
            9,
            93,
            "Équipements & réactifs médicaux",
            [
                {"designation": "Réactifs d'analyse biochimique (coffret multiparamètres)", "quantity": 40, "unit": "Coffret"},
                {"designation": "Gants d'examen nitrile non poudrés (boîte de 100)", "quantity": 300, "unit": "Boîte"},
                {"designation": "Analyseur portable hématologie avec calibration", "quantity": 2, "unit": "U"},
            ],
        ),
        "electricite_fluides": (
            "bdc",
            "Fourniture et pose d'éclairage public LED et tableaux électriques",
            "Commune urbaine",
            "Tanger-Tétouan-Al Hoceïma",
            "Travaux",
            7,
            89,
            "Électricité & fluides",
            [
                {"designation": "Luminaire LED 120W IP66 haute efficacité avec parafoudre", "quantity": 45, "unit": "U"},
                {"designation": "Armoire de commande éclairage public équipée horloge astro", "quantity": 3, "unit": "U"},
                {"designation": "Câble armé U1000 R02V 4x16 mm²", "quantity": 600, "unit": "ml"},
            ],
        ),
    }
    sample = samples.get(
        slug,
        (
            "bdc",
            f"Consultation ciblée — {name}",
            "Acheteur public",
            "Tout le Maroc",
            "Matériel",
            5,
            90,
            name,
            [
                {"designation": f"Lot principal adapté au secteur {name}", "quantity": 1, "unit": "Lot"},
                {"designation": "Prestation d'installation, mise en service et garantie", "quantity": 1, "unit": "Forfait"},
            ],
        ),
    )
    src_type, title, buyer, loc, cat, items_cnt, score, sig, sample_items = sample
    res = _format_showcase_candidate(
        portal_id=None,
        source_type=src_type,
        title=title,
        buyer_name=buyer,
        location=loc,
        main_category=cat,
        line_item_count=items_cnt,
        match_score=score,
        deadline_at=None,
        matched_label=sig,
        line_items=sample_items,
        is_live=False,
    )
    res.pop("_portal_id", None)
    return res


def _extract_matched_catalog_label(line_item_matches: Any, fallback_name: str) -> str:
    if isinstance(line_item_matches, list):
        for entry in line_item_matches:
            if isinstance(entry, dict):
                cand = entry.get("matched_category") or entry.get("category") or entry.get("label")
                if cand:
                    return str(cand)[:48]
    return (fallback_name or "Secteur ciblé")[:48]


async def _fetch_showcase_candidates(session: AsyncSession, selected_sector: Dict[str, str]) -> List[Dict[str, Any]]:
    from src.engine.hard_filters import evaluate_hard_filters
    from src.engine.lexical_matcher import LexicalMatcher
    from src.engine.line_item_matcher import LineItemMatcher
    from src.models.profile import ProfileMatch
    from src.models.tender import Buyer, Tender
    from src.profiles.loader import load_profile

    sector_slug = selected_sector["id"]
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    now_mono = time.monotonic()
    if use_cache and sector_slug in _PUBLIC_SHOWCASE_CACHE:
        ts, cached_pool = _PUBLIC_SHOWCASE_CACHE[sector_slug]
        if (now_mono - ts) < _PUBLIC_SHOWCASE_TTL_SEC and cached_pool:
            return cached_pool

    profile = load_profile(sector_slug)
    now = datetime.now(timezone.utc)
    pool: List[Dict[str, Any]] = []
    seen_ids: set[int] = set()

    # 1. Fast path: precomputed ProfileMatch rows joined with active open tenders
    try:
        prof_ids = list(
            (
                await session.execute(
                    select(CompanyProfile.id).where(
                        or_(
                            CompanyProfile.profile_name == profile.profile_name,
                            CompanyProfile.profile_name == sector_slug,
                        )
                    )
                )
            ).scalars().all()
        )
        if prof_ids:
            rows = (
                await session.execute(
                    select(ProfileMatch, Tender, Buyer)
                    .join(Tender, ProfileMatch.tender_id == Tender.portal_id)
                    .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
                    .where(
                        ProfileMatch.profile_id.in_(prof_ids),
                        Tender.status == "active",
                        Tender.deadline_at > now,
                        ProfileMatch.overall_score >= 45,
                        ~Tender.title.ilike("%annulation%"),
                    )
                    .order_by(ProfileMatch.overall_score.desc(), Tender.published_at.desc())
                    .limit(30)
                )
            ).all()
            for pm, t, buyer in rows:
                if t.portal_id in seen_ids:
                    continue
                seen_ids.add(t.portal_id)
                label = _extract_matched_catalog_label(pm.line_item_matches, selected_sector["name"])
                loc = t.normalized_region or t.normalized_city or t.execution_location or (buyer.region if buyer else None) or (buyer.city if buyer else None) or "Maroc"
                pool.append(
                    _format_showcase_candidate(
                        portal_id=t.portal_id,
                        source_type=getattr(t, "source_type", "bdc") or "bdc",
                        title=t.title,
                        buyer_name=buyer.official_name if buyer else "Acheteur public",
                        location=loc,
                        main_category=t.main_category,
                        line_item_count=t.line_item_count or 0,
                        match_score=float(pm.overall_score or 0.0),
                        deadline_at=t.deadline_at,
                        matched_label=label,
                        prestation_type=t.prestation_type,
                        published_at=t.published_at,
                        is_live=True,
                    )
                )
    except Exception as exc:
        logger.debug(f"Public showcase precomputed query fallback ({sector_slug}): {exc}")

    # 2. Fallback deterministic scoring on recent active open tenders (cold DB / SQLite tests)
    if len(pool) < 4:
        try:
            tenders = list(
                (
                    await session.execute(
                        select(Tender)
                        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                        .where(
                            Tender.status == "active",
                            Tender.deadline_at > now,
                            ~Tender.title.ilike("%annulation%"),
                        )
                        .order_by(Tender.published_at.desc())
                        .limit(80)
                    )
                ).scalars().all()
            )
            scored_fallback: List[tuple[float, Dict[str, Any]]] = []
            for t in tenders:
                if t.portal_id in seen_ids:
                    continue
                li_dicts = [
                    {
                        "item_order": item.item_order,
                        "designation": item.designation,
                        "technical_specs": item.technical_specs,
                        "unit": item.unit,
                        "quantity": float(item.quantity) if item.quantity is not None else 1.0,
                    }
                    for item in (t.line_items or [])
                ]
                tender_dict = {
                    "portal_id": t.portal_id,
                    "reference": t.reference,
                    "title": t.title,
                    "main_category": t.main_category,
                    "prestation_type": t.prestation_type,
                    "execution_location": t.execution_location,
                    "status": t.status,
                    "deadline_at": (_ensure_utc_dt(t.deadline_at).isoformat() if t.deadline_at else ""),
                    "source_type": getattr(t, "source_type", "bdc") or "bdc",
                    "line_items": li_dicts,
                }
                _, hard_reasons = evaluate_hard_filters(tender_dict, profile)
                if any("annul" in r.lower() or "incompatible" in r.lower() for r in hard_reasons):
                    continue
                full_text = f"{t.title or ''} {t.prestation_type or ''} " + " ".join(
                    f"{x.get('designation', '')} {x.get('technical_specs', '')}" for x in li_dicts
                )
                passed_lex, _, lex_score = LexicalMatcher.evaluate(full_text, profile)
                if not passed_lex:
                    continue
                cov_score, item_evals, _ = LineItemMatcher.match_line_items(li_dicts, profile)
                w = profile.scoring_weights
                if li_dicts and tender_dict["source_type"] != "ao":
                    score = (cov_score * w.line_item_coverage) + (lex_score * w.semantic_similarity) + (100.0 * w.feasibility_proximity)
                else:
                    non_bom = max(0.01, w.semantic_similarity + w.feasibility_proximity)
                    score = (lex_score * (w.semantic_similarity / non_bom)) + (100.0 * (w.feasibility_proximity / non_bom))
                score = min(100.0, max(0.0, score))
                if score < 40.0:
                    continue
                buyer_name = t.buyer.official_name if t.buyer else "Acheteur public"
                loc = t.normalized_region or t.normalized_city or t.execution_location or (t.buyer.region if t.buyer else None) or (t.buyer.city if t.buyer else None) or "Maroc"
                label = _extract_matched_catalog_label(item_evals, selected_sector["name"])
                scored_fallback.append(
                    (
                        score,
                        _format_showcase_candidate(
                            portal_id=t.portal_id,
                            source_type=tender_dict["source_type"],
                            title=t.title,
                            buyer_name=buyer_name,
                            location=loc,
                            main_category=t.main_category,
                            line_item_count=t.line_item_count or len(li_dicts),
                            match_score=score,
                            deadline_at=t.deadline_at,
                            matched_label=label,
                            prestation_type=t.prestation_type,
                            published_at=t.published_at,
                            line_items=li_dicts,
                            is_live=True,
                        ),
                    )
                )
            scored_fallback.sort(key=lambda pair: pair[0], reverse=True)
            for _, item_payload in scored_fallback[:15]:
                pid = item_payload.get("_portal_id")
                if pid not in seen_ids:
                    seen_ids.add(pid)
                    pool.append(item_payload)
        except Exception as exc:
            logger.debug(f"Public showcase fallback scoring skipped ({sector_slug}): {exc}")

    # Keep highest-scoring band (>=70 if available, otherwise top 10 highest-scoring overall)
    pool.sort(key=lambda it: it.get("match_score", 0), reverse=True)
    high_band = [it for it in pool if it.get("match_score", 0) >= 70]
    top_pool = high_band[:12] if len(high_band) >= 3 else pool[:10]

    if use_cache and top_pool:
        _PUBLIC_SHOWCASE_CACHE[sector_slug] = (now_mono, top_pool)

    return top_pool


def _localize_showcase_offer_ar(sanitized: Dict[str, Any]) -> Dict[str, Any]:
    """Translate wrapper UI labels in a sanitized showcase payload to Arabic (keeps real tender data intact)."""
    st = str(sanitized.get("source_type") or "bdc").lower()
    out = dict(sanitized)
    out["source_label"] = "طلب عروض" if st == "ao" else "سند طلب"
    v_lbl = str(out.get("verdict_label") or "")
    v_low = v_lbl.lower()
    if "priorit" in v_low or "fort" in v_low or "go" in v_low:
        out["verdict_label"] = "أولوية عالية"
    elif "cibl" in v_low or "pertin" in v_low:
        out["verdict_label"] = "فرصة موجهة"
    else:
        out["verdict_label"] = "فرصة مطابقة"

    if str(out.get("published_display") or "").strip() == "Récent":
        out["published_display"] = "حديث"
    if str(out.get("deadline_display") or "").strip() == "En cours":
        out["deadline_display"] = "قيد الإجراء"
    if str(out.get("main_category") or "").strip() in ("Prestations", "Fournitures"):
        out["main_category"] = "خدمات" if out["main_category"] == "Prestations" else "توريدات"
    if str(out.get("location") or "").strip() == "Maroc":
        out["location"] = "المغرب"
    if str(out.get("buyer_name") or "").strip() == "Acheteur public":
        out["buyer_name"] = "مشتري عمومي"

    dl_h = str(out.get("deadline_hint") or "")
    m_days = re.search(r"(\d+)\s*jour", dl_h, re.I)
    if m_days:
        n_d = int(m_days.group(1))
        out["deadline_hint"] = f"ينتهي خلال {n_d} يوم" if n_d > 2 else ("ينتهي خلال يومين" if n_d == 2 else "ينتهي غداً")
    elif "aujourd" in dl_h.lower() or "24h" in dl_h.lower():
        out["deadline_hint"] = "ينتهي اليوم"
    elif "clôtur" in dl_h.lower() or "expir" in dl_h.lower():
        out["deadline_hint"] = "مغلق"
    elif "cours" in dl_h.lower():
        out["deadline_hint"] = "مفتوح حالياً"

    def _tr_pt(pt: Dict[str, Any]) -> Dict[str, Any]:
        tx = str(pt.get("text") or "")
        m_aw = re.match(r"^(\d+)\s+attributions?\s+observ[ée]es?\s*(?:\((\d+)\s+dans ce secteur\)|chez ce client)?$", tx, re.I)
        if m_aw:
            n1 = m_aw.group(1)
            n2 = m_aw.group(2)
            ntx = f"{n1} صفقة مسندة مرصودة" + (f" ({n2} في هذا القطاع)" if n2 else " لدى هذا المشتري")
            return {**pt, "text": ntx}
        if tx.startswith("Activité : "):
            return {**pt, "text": "النشاط: " + tx[len("Activité : "):]}
        if tx.startswith("Zone : "):
            return {**pt, "text": "الجهة: " + tx[len("Zone : "):]}
        if tx == dl_h and out.get("deadline_hint"):
            return {**pt, "text": out["deadline_hint"]}
        m_avg = re.search(r"~(\d+)\s*devis\s*/\s*avis", tx, re.I)
        if m_avg:
            return {**pt, "text": f"متوسط المنافسة: ~{m_avg.group(1)} عرض / إعلان"}
        if tx.startswith("Segment : "):
            return {**pt, "text": "القطاع: " + tx[len("Segment : "):]}
        m_act = re.match(r"^Acteur actif \(([^)]+)\)\s*·\s*(\d+)\s*attributaires?$", tx, re.I)
        if m_act:
            return {**pt, "text": f"فاعل نشيط ({m_act.group(1)}) · {m_act.group(2)} متنافساً فائزاً"}
        if "Concurrence & attributaires" in tx:
            return {**pt, "text": "تم تحليل المنافسة والشركات الفائزة في القطاع"}
        return pt

    cl = dict(out.get("client_report") or {})
    cl["points"] = [_tr_pt(p) for p in (cl.get("points") or [])]
    cl["locked_hint"] = "السجل الكامل، السقوف السنوية ووتيرة المشتري متاحة في الحساب"
    out["client_report"] = cl

    cp = dict(out.get("competitors_report") or {})
    cp["points"] = [_tr_pt(p) for p in (cp.get("points") or [])]
    cp["locked_hint"] = "المنافسون، الأثمان الممنوحة والهوامش مخصصة للأعضاء"
    out["competitors_report"] = cp
    return out


async def _enrich_client_and_competitors_teaser(
    session: AsyncSession,
    offer: Dict[str, Any],
    sector_slug: str,
    lang: str = "fr",
) -> Dict[str, Any]:
    """Builds sanitized aggregate partial Client and Competitors report snippets without exposing raw DB rows."""
    from sqlalchemy import func
    from src.models.tender import Award, LineItem

    buyer_name = offer.get("buyer_name") or ""
    clean_buyer_core = re.sub(r"^(commune|province|préfecture|ministère|direction)\s+(de|du|d'|des|la)?\s*", "", buyer_name.lower()).strip()
    buyer_awards_count = 0
    buyer_sector_awards_count = 0
    sector_avg_devis = None
    sector_winners_count = 0
    masked_leader = None
    line_items_preview = list(offer.get("line_items_preview") or [])
    line_item_count = int(offer.get("line_item_count") or 0)
    portal_id = offer.get("_portal_id")

    try:
        # Fetch up to 3 preview items for ONLY the single randomly chosen tender when not already attached
        if portal_id and not line_items_preview:
            li_rows = list(
                (
                    await session.execute(
                        select(LineItem)
                        .where(LineItem.tender_id == portal_id)
                        .order_by(LineItem.item_order.asc())
                        .limit(3)
                    )
                ).scalars().all()
            )
            for li in li_rows:
                des = re.sub(r"\s+", " ", str(li.designation or "").strip())
                if not des:
                    continue
                qty_val = float(li.quantity) if li.quantity is not None else 1.0
                qty_fmt: Any = int(qty_val) if qty_val.is_integer() else round(qty_val, 2)
                line_items_preview.append(
                    {
                        "designation": des[:120] + ("…" if len(des) > 120 else ""),
                        "unit": str(li.unit or "U")[:16],
                        "quantity": qty_fmt,
                    }
                )
            line_item_count = max(line_item_count, len(line_items_preview))

        if clean_buyer_core and len(clean_buyer_core) >= 4:
            buyer_awards_count = int(
                (
                    await session.execute(
                        select(func.count(Award.id)).where(
                            Award.buyer_name_raw.ilike(f"%{clean_buyer_core[:36]}%"),
                        )
                    )
                ).scalar() or 0
            )
            buyer_sector_awards_count = int(
                (
                    await session.execute(
                        select(func.count(Award.id)).where(
                            Award.buyer_name_raw.ilike(f"%{clean_buyer_core[:36]}%"),
                            Award.sector_slug == sector_slug,
                        )
                    )
                ).scalar() or 0
            )
        comp_stats = (
            await session.execute(
                select(
                    func.count(Award.id),
                    func.avg(Award.devis_received_count),
                    func.count(func.distinct(Award.winner_key)),
                ).where(Award.sector_slug == sector_slug)
            )
        ).first()
        if comp_stats:
            total_sec_awards = int(comp_stats[0] or 0)
            if total_sec_awards > 0:
                sector_avg_devis = float(comp_stats[1]) if comp_stats[1] is not None else None
                sector_winners_count = int(comp_stats[2] or 0)
                leader_row = (
                    await session.execute(
                        select(Award.winner_name, func.count(Award.id).label("cnt"))
                        .where(Award.sector_slug == sector_slug, Award.winner_name.isnot(None))
                        .group_by(Award.winner_name)
                        .order_by(func.count(Award.id).desc())
                        .limit(1)
                    )
                ).first()
                if leader_row and leader_row[0]:
                    masked_leader = _mask_company_name(leader_row[0])
    except Exception as exc:
        logger.debug(f"Public showcase teaser stats fallback ({sector_slug}): {exc}")

    client_pts = list((offer.get("client_report") or {}).get("points") or [])
    if buyer_awards_count > 0:
        buyer_activity_text = (
            f"{buyer_awards_count} attribution{'s' if buyer_awards_count > 1 else ''} observée{'s' if buyer_awards_count > 1 else ''}"
            + (f" ({buyer_sector_awards_count} dans ce secteur)" if buyer_sector_awards_count > 0 else " chez ce client")
        )
        client_pts.insert(0, {"kind": "ok", "text": buyer_activity_text})
        client_pts = client_pts[:3]

    comp_pts = []
    if sector_avg_devis is not None and sector_avg_devis >= 1:
        comp_pts.append({"kind": "ok", "text": f"Concurrence moyenne : ~{round(sector_avg_devis)} devis / avis"})
    else:
        comp_pts.append({"kind": "ok", "text": f"Segment : {offer.get('matched_label', 'Secteur ciblé')}"})

    if sector_winners_count > 0 and masked_leader:
        comp_pts.append({"kind": "info", "text": f"Acteur actif ({masked_leader}) · {sector_winners_count} attributaires"})
    else:
        comp_pts.append({"kind": "info", "text": "Concurrence & attributaires du secteur analysés"})

    sanitized = {
        "preview_token": _opaque_preview_token(portal_id, sector_slug),
        "source_type": offer.get("source_type", "bdc"),
        "source_label": offer.get("source_label", "Bon de commande"),
        "title": offer.get("title", ""),
        "full_title": offer.get("full_title", offer.get("title", "")),
        "buyer_name": offer.get("buyer_name", "Acheteur public"),
        "location": offer.get("location", "Maroc"),
        "main_category": offer.get("main_category", "Prestations"),
        "prestation_type": offer.get("prestation_type", offer.get("main_category", "Prestations")),
        "published_display": offer.get("published_display", "Récent"),
        "deadline_display": offer.get("deadline_display", "En cours"),
        "line_item_count": line_item_count,
        "line_items_preview": line_items_preview,
        "remaining_items_count": max(0, line_item_count - len(line_items_preview)),
        "match_score": offer.get("match_score", 90),
        "verdict_label": offer.get("verdict_label", "Opportunité ciblée"),
        "deadline_hint": offer.get("deadline_hint", ""),
        "matched_label": offer.get("matched_label", ""),
        "is_live": bool(offer.get("is_live", False)),
        "client_report": {
            "buyer_name": offer.get("buyer_name", "Acheteur public"),
            "awards_count": buyer_awards_count,
            "sector_awards_count": buyer_sector_awards_count,
            "points": client_pts,
            "locked_hint": "Historique complet, plafonds annuels & fréquence client sur compte",
        },
        "competitors_report": {
            "points": comp_pts,
            "locked_hint": "Concurrents, prix attribués & marges réservés aux membres",
        },
        "requires_auth_for_full_report": True,
    }
    if str(lang or "fr").lower() == "ar":
        return _localize_showcase_offer_ar(sanitized)
    return sanitized


_SHOWCASE_PAYLOAD_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
_SHOWCASE_CACHE_TTL_SEC = 180.0


async def get_public_showcase_payload(
    session: AsyncSession,
    sector: Optional[str] = None,
    last_token: Optional[str] = None,
    lang: str = "fr",
) -> Dict[str, Any]:
    """Selects 1 random high-scoring open BDC/AO preview with partial Client & Competitors reports (no bulk dump)."""
    eff_lang = "ar" if str(lang or "fr").lower() == "ar" else "fr"
    sectors = _list_public_signup_sectors()
    if not sectors:
        sectors = [
            {
                "id": "special_ai_hybrid",
                "name": "Solutions Numériques & IA",
                "icon": "⚡",
                "icon_key": "sparkles",
                "tone": "emerald",
                "description": "Digital, logiciels, matériel IT & services",
            }
        ]
    by_id = {s["id"]: s for s in sectors}
    selected = by_id.get((sector or "").strip()) or by_id.get("special_ai_hybrid") or sectors[0]

    clean_tok = (last_token or "").strip()
    cache_key = f"{selected['id']}:{eff_lang}"
    use_cache = not clean_tok and not os.environ.get("PYTEST_CURRENT_TEST")
    if use_cache:
        cached = _SHOWCASE_PAYLOAD_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < _SHOWCASE_CACHE_TTL_SEC:
            return cached[1]

    pool = await _fetch_showcase_candidates(session, selected)
    if pool:
        filtered = [
            it for it in pool
            if not clean_tok or _opaque_preview_token(it.get("_portal_id"), selected["id"]) != clean_tok
        ]
        chosen_raw = dict(random.choice(filtered or pool))
    else:
        chosen_raw = _fallback_showcase_offer(selected)

    sanitized_offer = await _enrich_client_and_competitors_teaser(session, chosen_raw, selected["id"], lang=eff_lang)
    payload = {
        "sector": selected,
        "offer": sanitized_offer,
    }
    if use_cache:
        _SHOWCASE_PAYLOAD_CACHE[cache_key] = (time.monotonic(), payload)
    return payload


@router.get("/public-showcase")
async def public_sector_showcase(
    request: Request,
    sector: Optional[str] = Query(default=None, description="Selected sector profile slug"),
    last_token: Optional[str] = Query(default=None, max_length=24, description="Opaque preview token to avoid immediate repeat"),
    lang: str = Query(default="fr", description="UI language code: fr or ar"),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Public single-item preview endpoint (rate-limited, no IDs or bulk list):
    returns 1 randomly drawn high-scoring BDC or AO for the selected sector with partial Client & Competitors teaser.
    """
    _check_showcase_rate_limit(_client_ip_from_request(request))
    return await get_public_showcase_payload(session, sector=sector, last_token=last_token, lang=lang)
