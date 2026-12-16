from datetime import datetime, timezone
from decimal import Decimal
import logging
import re
import time
import uuid
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from src.config.settings import settings
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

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
    set_user_profile_scope,
    user_can_access_profile,
    verify_password_reset_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["Authentication & RBAC"])

class LoginRequest(BaseModel):
    username_or_email: str
    password: str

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
    check_login_rate_limit(req.username_or_email)
    user = await authenticate_user_async(req.username_or_email, req.password, session=session)
    if not user:
        record_failed_login(req.username_or_email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identifiants incorrects. Vérifiez votre email et mot de passe."
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ce compte utilisateur est désactivé. Veuillez contacter un administrateur."
        )

    clear_failed_logins(req.username_or_email)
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
    clean_email = req.email.strip().lower()
    raw_username = (req.username or "").strip().lower()
    if not raw_username:
        import re as _re
        raw_username = _re.sub(r"[^a-z0-9._-]", "", clean_email.split("@")[0]) or f"usr_{uuid.uuid4().hex[:6]}"
    clean_username = raw_username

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


class ForgotPasswordRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)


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


@router.post("/forgot-password")
async def request_password_reset(
    req: ForgotPasswordRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Generates a short-lived password reset link and dispatches it via SMTP without disclosing account existence."""
    clean_email = (req.email or "").strip().lower()
    client_ip = _client_ip_from_request(request)
    _check_register_rate_limit(
        f"pwd_reset:{client_ip}",
        detail="Trop de demandes de réinitialisation depuis cette connexion. Veuillez patienter quelques minutes.",
    )
    _record_register_attempt(f"pwd_reset:{client_ip}")

    generic_msg = (
        "Si un compte est associé à cette adresse e-mail, un lien de réinitialisation vient d’être envoyé."
    )
    if "@" not in clean_email:
        return {"status": "ok", "message": generic_msg}

    db_user = await find_user_in_db(clean_email, session)
    if db_user is not None and db_user.is_active:
        tv = int(getattr(db_user, "token_version", 1) or 1)
        reset_token = create_password_reset_token(db_user.email, token_version=tv)
        reset_url = f"{settings.app_url.rstrip('/')}/mot-de-passe-oublie?token={reset_token}"
        try:
            from src.alerts.email_dispatcher import EmailDispatcher

            sent_ok = await EmailDispatcher().send_password_reset_email(
                to_email=db_user.email,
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


def _list_public_signup_sectors() -> List[Dict[str, str]]:
    from src.profiles.loader import DEFAULT_SECTOR_ICONS, load_all_profiles

    items: List[Dict[str, str]] = []
    for prof in load_all_profiles(include_inactive=False):
        slug = (prof.profile_id or "").strip()
        if not slug or slug in _PRIVATE_SIGNUP_SLUGS:
            continue
        items.append(
            {
                "id": slug,
                "name": prof.profile_name,
                "icon": prof.icon or DEFAULT_SECTOR_ICONS.get(slug, "🏷️"),
                "description": (prof.description or "")[:140],
            }
        )
    return items


@router.get("/signup-options")
async def get_signup_options() -> Dict[str, Any]:
    """Public metadata for the 3-step landing page subscription flow (no sensitive tenant data)."""
    return {
        "sectors": _list_public_signup_sectors(),
        "regions": MOROCCAN_REGIONS,
        "default_sector": "special_ai_hybrid",
        "default_region": "Tout le Maroc",
        "min_password_length": 8,
    }


async def _provision_self_serve_workspace(
    session: AsyncSession,
    *,
    clean_email: str,
    password: str,
    company_name: str,
    display_name: str,
    sector_slug: str,
    sector_name: str,
    sector_yaml: str,
    clean_region: str,
    alerts_enabled: bool,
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
        },
    )
    session.add(tenant)
    await session.flush()

    db_user = DBUser(
        id=user_id,
        tenant_id=tenant_id,
        email=clean_email,
        username=candidate_username,
        password_hash=hash_password(password),
        full_name=display_name,
        role="admin",
        title="Fondateur / Administrateur",
        avatar_color="emerald",
        is_active=True,
        is_platform_admin=False,
        default_profile=sector_slug,
        allowed_profiles=["*"],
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

    await session.commit()
    return tenant, db_user


@router.post("/register", response_model=SelfServeRegisterResponse, status_code=status.HTTP_201_CREATED)
async def self_serve_register(
    req: SelfServeRegisterRequest,
    request: Request,
    response: Response,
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
            "region": clean_region,
            "alerts_enabled": req.alerts_enabled,
            "next_profile_completion": "/admin/profil-entreprise",
        },
    )
