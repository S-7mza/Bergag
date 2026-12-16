import logging
import uuid
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from src.config.settings import settings
from pydantic import BaseModel, EmailStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.tenant_context import parse_tenant_uuid
from src.database.session import get_db_session, system_db_session
from src.models.tenant import DEFAULT_TENANT_ID
from src.models.user import User as DBUser, ROLE_PERMISSIONS
from src.api.auth import (
    User,
    UserCreate,
    authenticate_user_async,
    create_session_token,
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
