import time
import hmac
import hashlib
import base64
import json
import logging
import re
import unicodedata
import uuid
from urllib.parse import quote
from pathlib import Path
try:
    import bcrypt
    HAS_BCRYPT = True
except ImportError:
    bcrypt = None
    HAS_BCRYPT = False
from typing import List, Dict, Any, Optional
from fastapi import Cookie, Header, HTTPException, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.settings import settings
from src.core.tenant_context import TenantContext, parse_tenant_uuid, set_tenant_context
from src.database.session import get_db_session, system_db_session
from src.models.tenant import DEFAULT_TENANT_ID
from src.models.user import User as DBUser, ROLE_PERMISSIONS

logger = logging.getLogger(__name__)

RBAC_PROFILE_FILE = Path("data/user_profiles_rbac.json")
_LOGIN_FAILURES: Dict[str, List[float]] = {}
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300
_AUTH_USER_CACHE: Dict[str, tuple[float, "User"]] = {}
_AUTH_USER_CACHE_TTL = 60.0


def invalidate_auth_user_cache(email: Optional[str] = None) -> None:
    if email:
        _AUTH_USER_CACHE.pop(email.strip().lower(), None)
    else:
        _AUTH_USER_CACHE.clear()


def _load_rbac_profiles() -> Dict[str, Dict[str, Any]]:
    if RBAC_PROFILE_FILE.exists():
        try:
            with open(RBAC_PROFILE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning(f"Could not read RBAC profile store: {e}")
    return {}


def _save_rbac_profiles(store: Dict[str, Dict[str, Any]]):
    try:
        RBAC_PROFILE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(RBAC_PROFILE_FILE, "w", encoding="utf-8") as f:
            json.dump(store, f, indent=2)
    except Exception as e:
        logger.warning(f"Could not save RBAC profile store: {e}")


_USER_PROFILE_RBAC: Dict[str, Dict[str, Any]] = _load_rbac_profiles()


def get_user_profile_scope(email: str, role: str) -> Dict[str, Any]:
    """Returns (default_profile, allowed_profiles) for a user, with role-sensible defaults."""
    clean_email = (email or "").strip().lower()
    if clean_email in _USER_PROFILE_RBAC:
        entry = _USER_PROFILE_RBAC[clean_email]
        return {
            "default_profile": entry.get("default_profile", "special_ai_hybrid"),
            "allowed_profiles": entry.get("allowed_profiles") or (["*"] if role == "admin" else ["special_ai_hybrid"]),
        }
    if clean_email == "info@basculemondial.com":
        return {"default_profile": "bascule_mondial", "allowed_profiles": ["bascule_mondial"]}
    if role == "admin":
        return {"default_profile": "special_ai_hybrid", "allowed_profiles": ["*"]}
    if role == "analyst":
        return {"default_profile": "software_data", "allowed_profiles": ["*"]}
    return {"default_profile": "cctv_security", "allowed_profiles": ["cctv_security", "software_data", "special_ai_hybrid"]}


def set_user_profile_scope(email: str, default_profile: Optional[str] = None, allowed_profiles: Optional[List[str]] = None):
    clean_email = (email or "").strip().lower()
    if not clean_email:
        return
    current = _USER_PROFILE_RBAC.get(clean_email, {})
    if default_profile is not None:
        current["default_profile"] = default_profile
    if allowed_profiles is not None:
        current["allowed_profiles"] = allowed_profiles
    _USER_PROFILE_RBAC[clean_email] = current
    _save_rbac_profiles(_USER_PROFILE_RBAC)


_EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def is_valid_email_address(value: Optional[str]) -> bool:
    """Returns True when value looks like a deliverable email address containing '@' and domain."""
    clean = (value or "").strip()
    return bool(clean and _EMAIL_REGEX.match(clean))


def get_user_notification_email(account_email: str) -> Optional[str]:
    """Reads cached per-account notification email from the persisted RBAC/profile store."""
    clean_email = (account_email or "").strip().lower()
    if not clean_email:
        return None
    raw = (_USER_PROFILE_RBAC.get(clean_email, {}) or {}).get("notification_email")
    return raw.strip().lower() if isinstance(raw, str) and raw.strip() else None


def set_user_notification_email(account_email: str, notification_email: Optional[str]) -> None:
    """Persists per-account notification email override in local RBAC cache and invalidates auth cache."""
    clean_email = (account_email or "").strip().lower()
    if not clean_email:
        return
    current = dict(_USER_PROFILE_RBAC.get(clean_email, {}) or {})
    clean_notif = (notification_email or "").strip().lower()
    if clean_notif:
        current["notification_email"] = clean_notif
    else:
        current.pop("notification_email", None)
    _USER_PROFILE_RBAC[clean_email] = current
    _save_rbac_profiles(_USER_PROFILE_RBAC)
    invalidate_auth_user_cache(clean_email)


def build_user_notification_fields(
    account_email: Optional[str],
    explicit_notif_email: Optional[str] = None,
) -> Dict[str, Any]:
    """Computes effective notification_email and whether the account still needs a valid email."""
    clean_account = (account_email or "").strip().lower()
    candidate = (explicit_notif_email or get_user_notification_email(clean_account) or "").strip().lower()
    if not is_valid_email_address(candidate) and is_valid_email_address(clean_account):
        candidate = clean_account
    valid = is_valid_email_address(candidate)
    return {
        "notification_email": candidate if valid else None,
        "needs_notification_email": not valid,
    }


async def sync_user_notification_email_from_tenant(
    session: Optional[AsyncSession],
    tenant_id: Any,
    account_email: str,
) -> Optional[str]:
    """Hydrates notification_email from Tenant.settings['notification_emails'] when DB is available."""
    clean_email = (account_email or "").strip().lower()
    if not clean_email:
        return None
    cached = get_user_notification_email(clean_email)
    if session is None:
        return cached
    try:
        from src.models.tenant import Tenant

        tid = parse_tenant_uuid(tenant_id)
        t_settings = (
            await session.execute(select(Tenant.settings).where(Tenant.id == tid))
        ).scalar_one_or_none()
        if isinstance(t_settings, dict):
            notif_map = t_settings.get("notification_emails")
            if isinstance(notif_map, dict):
                db_val = (notif_map.get(clean_email) or "").strip().lower()
                if is_valid_email_address(db_val):
                    if db_val != cached:
                        set_user_notification_email(clean_email, db_val)
                    return db_val
    except Exception as exc:
        logger.debug(f"Notification email lookup from tenant settings skipped: {exc}")
    return cached


def user_can_access_profile(user: "User", profile_id: str) -> bool:
    if not profile_id:
        return True
    if getattr(user, "is_platform_admin", False) or user.role == "admin" or "*" in (user.allowed_profiles or []):
        return True
    clean_pid = profile_id.strip().lower()
    if clean_pid in ("all", "tous", "all_sectors", "*"):
        return "*" in (user.allowed_profiles or [])
    try:
        from src.profiles.loader import resolve_profile_slug
        resolved = resolve_profile_slug(clean_pid)
        if resolved:
            clean_pid = resolved.lower()
    except Exception:
        pass
    allowed_set = {p.strip().lower() for p in (user.allowed_profiles or []) if p}
    return clean_pid in allowed_set


def check_login_rate_limit(identifier: str):
    now = time.time()
    key = (identifier or "").strip().lower()
    attempts = [ts for ts in _LOGIN_FAILURES.get(key, []) if now - ts < LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILURES[key] = attempts
    if len(attempts) >= MAX_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Trop de tentatives de connexion échouées. Veuillez patienter 5 minutes."
        )


def record_failed_login(identifier: str):
    key = (identifier or "").strip().lower()
    _LOGIN_FAILURES.setdefault(key, []).append(time.time())


def clear_failed_logins(identifier: str):
    key = (identifier or "").strip().lower()
    if key in _LOGIN_FAILURES:
        del _LOGIN_FAILURES[key]


class User(BaseModel):
    id: str
    email: str
    username: Optional[str] = None
    full_name: str
    role: str  # "admin", "analyst", "viewer"
    title: str
    avatar_color: str
    permissions: List[str]
    is_active: bool = True
    tenant_id: Optional[str] = None
    is_platform_admin: bool = False
    token_version: int = 1
    default_profile: str = "special_ai_hybrid"
    allowed_profiles: List[str] = Field(default_factory=lambda: ["*"])
    functional_role: Optional[str] = None
    custom_permissions: Optional[List[str]] = None
    onboarding_dismissed: bool = False
    notification_email: Optional[str] = None
    needs_notification_email: bool = False
    email_verified: bool = True
    verification_deadline_at: Optional[str] = None
    verification_locked: bool = False
    verification_seconds_remaining: Optional[int] = None
    auth_provider: str = "password"
    google_linked: bool = False


class UserCreate(BaseModel):
    email: Optional[str] = ""
    username: Optional[str] = None
    password: str
    full_name: str
    role: str = "viewer"
    title: str = "Collaborateur"
    avatar_color: str = "emerald"
    tenant_id: Optional[str] = None
    default_profile: str = "special_ai_hybrid"
    allowed_profiles: Optional[List[str]] = None

# Initial seed users with both bcrypt-compatible & legacy compatibility
def _init_seed_users() -> Dict[str, Dict[str, Any]]:
    # Bcrypt pre-computed hashes for defaults (cost factor 10)
    # AdminBergag2026! -> hashed
    # Analyst2026! -> hashed
    # Viewer2026! -> hashed
    return {
        "admin@bergag.ma": {
            "id": "usr-admin-01",
            "email": "admin@bergag.ma",
            "username": "hamza",
            "password_hash": hashlib.sha256("AdminBergag2026!".encode()).hexdigest(),
            "bcrypt_hash": bcrypt.hashpw("AdminBergag2026!".encode(), bcrypt.gensalt()).decode(),
            "full_name": "Hamza Senhaji",
            "role": "admin",
            "title": "Fondateur & Directeur Exécutif",
            "avatar_color": "emerald",
            "permissions": ROLE_PERMISSIONS["admin"],
            "is_active": True,
            "tenant_id": str(DEFAULT_TENANT_ID),
            "is_platform_admin": True,
        },
        "analyst@bergag.ma": {
            "id": "usr-analyst-02",
            "email": "analyst@bergag.ma",
            "username": "analyst",
            "password_hash": hashlib.sha256("Analyst2026!".encode()).hexdigest(),
            "bcrypt_hash": bcrypt.hashpw("Analyst2026!".encode(), bcrypt.gensalt()).decode(),
            "full_name": "Yassine El Amrani",
            "role": "analyst",
            "title": "Ingénieur Chiffrage & Marchés",
            "avatar_color": "indigo",
            "permissions": ROLE_PERMISSIONS["analyst"],
            "is_active": True,
            "tenant_id": str(DEFAULT_TENANT_ID),
            "is_platform_admin": False,
        },
        "viewer@bergag.ma": {
            "id": "usr-viewer-03",
            "email": "viewer@bergag.ma",
            "username": "viewer",
            "password_hash": hashlib.sha256("Viewer2026!".encode()).hexdigest(),
            "bcrypt_hash": bcrypt.hashpw("Viewer2026!".encode(), bcrypt.gensalt()).decode(),
            "full_name": "Sara Bennani",
            "role": "viewer",
            "title": "Responsable Commerciale",
            "avatar_color": "amber",
            "permissions": ROLE_PERMISSIONS["viewer"],
            "is_active": True,
            "tenant_id": str(DEFAULT_TENANT_ID),
            "is_platform_admin": False,
        },
        "info@basculemondial.com": {
            "id": "usr-bm-04",
            "email": "info@basculemondial.com",
            "username": "basculemondial",
            "password_hash": "22b3fcb7307012f674678d56282d9cc67b5abf7f1a5a9e8a6956e5b29d5fa814",
            "bcrypt_hash": "$2b$12$M7Zj7SblzX7NJS7E5rp7XOKq5Hj4gccuFBK1lI/Zl2eX8LVV00W.6",
            "full_name": "Les Bascules Mondial",
            "role": "analyst",
            "title": "Direction & Chiffrage Pesage (Casablanca)",
            "avatar_color": "cyan",
            "permissions": ROLE_PERMISSIONS["analyst"],
            "is_active": True,
            "tenant_id": str(DEFAULT_TENANT_ID),
            "is_platform_admin": False,
        }
    }

SYSTEM_USERS: Dict[str, Dict[str, Any]] = _init_seed_users()

def hash_password(password: str) -> str:
    """Generates a secure salted bcrypt hash (with salted fallback if bcrypt module missing)"""
    if HAS_BCRYPT and bcrypt is not None:
        return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    salt = uuid.uuid4().hex[:16]
    h = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return f"sha256_salted:{salt}:{h}"

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verifies passwords securely.
    Supports modern bcrypt hashes and provides backward compatibility for legacy hashes.
    """
    if not hashed_password or not plain_password:
        return False
    if hashed_password.startswith("!oauth-"):
        return False

    # Check for bcrypt hash ($2a$, $2b$, $2y$)
    if hashed_password.startswith(("$2a$", "$2b$", "$2y$")):
        if HAS_BCRYPT and bcrypt is not None:
            try:
                return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
            except Exception as e:
                logger.warning(f"Bcrypt verification failed: {e}")
                return False
        return False

    # Check for salted sha256 fallback
    if hashed_password.startswith("sha256_salted:"):
        parts = hashed_password.split(":")
        if len(parts) == 3:
            salt, exp_h = parts[1], parts[2]
            calc_h = hashlib.sha256((salt + plain_password).encode("utf-8")).hexdigest()
            return hmac.compare_digest(calc_h, exp_h)

    # Legacy SHA-256 fallback (POC backwards compatibility)
    try:
        sha_candidate = hashlib.sha256(plain_password.encode("utf-8")).hexdigest()
        if hmac.compare_digest(sha_candidate, hashed_password):
            return True
    except Exception:
        pass

    return False

def create_file_access_token(email: str, role: str, portal_id: int, ttl_seconds: int = 300) -> str:
    """Creates a short-lived HMAC token strictly scoped to file access for one tender portal_id."""
    payload = {
        "email": email,
        "role": role,
        "pid": int(portal_id),
        "typ": "file",
        "exp": int(time.time()) + max(30, int(ttl_seconds)),
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(
        settings.jwt_secret_key.encode(),
        payload_b64.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{signature}"


def verify_file_access_token(token: str, portal_id: int) -> Optional[Dict[str, Any]]:
    """Validates a short-lived file token against expiration, purpose ('file'), and portal_id."""
    payload = verify_session_token(token)
    if not payload or payload.get("typ") != "file":
        return None
    try:
        if int(payload.get("pid") or -1) != int(portal_id):
            return None
    except (ValueError, TypeError):
        return None
    return payload


class FileAuthRedirectException(Exception):
    """Raised when a browser navigates directly to a file endpoint without valid auth."""

    def __init__(self, next_url: str):
        self.next_url = next_url


def build_content_disposition(disposition_type: str, filename: str) -> str:
    """Builds an RFC 5987 Content-Disposition header safe for accented/UTF-8 filenames."""
    clean_name = (filename or "document").replace("\r", "").replace("\n", "")
    ascii_fallback = (
        unicodedata.normalize("NFKD", clean_name)
        .encode("ascii", "ignore")
        .decode("ascii")
        .replace('"', "_")
        .strip()
        or "document"
    )
    return f"{disposition_type}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(clean_name)}"


def create_session_token(
    email: str,
    role: str,
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    is_platform_admin: Optional[bool] = None,
    token_version: Optional[int] = None,
) -> str:
    """Creates a cryptographically signed URL-safe session token with optional tenant claims."""
    payload: Dict[str, Any] = {
        "email": email,
        "role": role,
        "tid": str(tenant_id) if tenant_id else str(DEFAULT_TENANT_ID),
        "exp": int(time.time()) + settings.token_validity_seconds,
    }
    if is_platform_admin is not None:
        payload["pa"] = bool(is_platform_admin)
    if user_id:
        payload["uid"] = str(user_id)
    if token_version is not None:
        payload["tv"] = int(token_version)
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(
        settings.jwt_secret_key.encode(),
        payload_b64.encode(),
        hashlib.sha256
    ).hexdigest()
    return f"{payload_b64}.{signature}"

def verify_session_token(token: str) -> Optional[Dict[str, Any]]:
    """Verifies cryptographic signature and expiration of session token"""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, signature = parts
        expected_sig = hmac.new(
            settings.jwt_secret_key.encode(),
            payload_b64.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(signature, expected_sig):
            return None

        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode()).decode())
        if payload.get("exp", 0) < time.time():
            return None
        if payload.get("purpose") is not None:
            return None

        return payload
    except Exception as e:
        logger.warning(f"Token verification failed: {e}")
        return None


def create_password_reset_token(email: str, token_version: int = 1, ttl_seconds: int = 1800) -> str:
    """Creates a short-lived HMAC-signed password reset token bound to current token_version."""
    payload = {
        "purpose": "password_reset",
        "email": email.strip().lower(),
        "tv": int(token_version or 1),
        "exp": int(time.time()) + ttl_seconds,
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(
        settings.jwt_secret_key.encode(),
        payload_b64.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{signature}"


def verify_password_reset_token(token: str) -> Optional[Dict[str, Any]]:
    """Verifies a password reset token's signature, expiration, and purpose."""
    try:
        parts = (token or "").split(".")
        if len(parts) != 2:
            return None
        payload_b64, signature = parts
        expected_sig = hmac.new(
            settings.jwt_secret_key.encode(),
            payload_b64.encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode()).decode())
        if payload.get("purpose") != "password_reset":
            return None
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None

async def find_user_in_db(identifier: str, session: AsyncSession) -> Optional[DBUser]:
    """Queries PostgreSQL for a user by email or username (using privileged RLS session when pre-auth)."""
    clean_identifier = (identifier or "").strip().lower()
    clean_handle = clean_identifier[1:] if (clean_identifier.startswith("@") and "@" not in clean_identifier[1:]) else clean_identifier
    try:
        stmt = select(DBUser).where(
            (DBUser.email.ilike(clean_identifier))
            | (DBUser.username.ilike(clean_identifier))
            | (DBUser.username.ilike(clean_handle))
        )
        dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
        if dialect == "postgresql":
            async with system_db_session() as lookup_session:
                res = await lookup_session.execute(stmt)
                return res.scalar_one_or_none()
        res = await session.execute(stmt)
        return res.scalar_one_or_none()
    except Exception as e:
        logger.warning(f"Database user query unavailable, falling back: {e}")
        return None

def find_user_in_memory(identifier: str) -> Optional[Dict[str, Any]]:
    """Finds user in in-memory seed records"""
    clean_identifier = (identifier or "").strip().lower()
    clean_handle = clean_identifier[1:] if (clean_identifier.startswith("@") and "@" not in clean_identifier[1:]) else clean_identifier
    for email, data in SYSTEM_USERS.items():
        uname = (data.get("username") or "").lower()
        if email.lower() == clean_identifier or uname in (clean_identifier, clean_handle):
            return data
    if clean_handle in ["admin", "hamza"]:
        return SYSTEM_USERS["admin@bergag.ma"]
    return None

def authenticate_user(email_or_username: str, password: str) -> Optional[User]:
    """
    Synchronous authentication against memory store
    (kept for backwards compatibility with legacy routes/sync callers)
    """
    user_record = find_user_in_memory(email_or_username)
    if not user_record:
        return None

    # Check password via bcrypt or SHA-256
    stored_hash = user_record.get("bcrypt_hash") or user_record.get("password_hash")
    if not verify_password(password, stored_hash):
        # Secondary check for legacy sha256 hash if bcrypt failed
        if not verify_password(password, user_record.get("password_hash", "")):
            return None

    scope = get_user_profile_scope(user_record["email"], user_record["role"])
    notif_fields = build_user_notification_fields(user_record["email"])
    return User(
        id=user_record["id"],
        email=user_record["email"],
        username=user_record.get("username"),
        full_name=user_record["full_name"],
        role=user_record["role"],
        title=user_record["title"],
        avatar_color=user_record["avatar_color"],
        permissions=user_record.get("permissions") or ROLE_PERMISSIONS.get(user_record["role"], ROLE_PERMISSIONS["viewer"]),
        is_active=user_record.get("is_active", True),
        tenant_id=user_record.get("tenant_id") or str(DEFAULT_TENANT_ID),
        is_platform_admin=bool(user_record.get("is_platform_admin", False)),
        token_version=int(user_record.get("token_version", 1) or 1),
        default_profile=scope["default_profile"],
        allowed_profiles=scope["allowed_profiles"],
        **notif_fields,
    )

def build_user_verification_fields(db_user: Any) -> Dict[str, Any]:
    """Computes live 12h email verification status, countdown, and lock flag from a DB User."""
    from datetime import datetime, timezone

    raw_verified = getattr(db_user, "email_verified", True)
    email_verified = True if raw_verified is None else bool(raw_verified)
    deadline = getattr(db_user, "verification_deadline_at", None)
    auth_provider = str(getattr(db_user, "auth_provider", None) or "password")
    google_linked = bool(getattr(db_user, "google_sub", None))

    if email_verified:
        return {
            "email_verified": True,
            "verification_deadline_at": None,
            "verification_locked": False,
            "verification_seconds_remaining": None,
            "auth_provider": auth_provider,
            "google_linked": google_linked,
        }

    deadline_iso: Optional[str] = None
    seconds_remaining: Optional[int] = None
    locked = False
    if deadline is not None:
        if deadline.tzinfo is None:
            deadline_utc = deadline.replace(tzinfo=timezone.utc)
        else:
            deadline_utc = deadline.astimezone(timezone.utc)
        deadline_iso = deadline_utc.isoformat()
        delta = int((deadline_utc - datetime.now(timezone.utc)).total_seconds())
        if delta <= 0:
            seconds_remaining = 0
            locked = True
        else:
            seconds_remaining = delta
            locked = False
    return {
        "email_verified": False,
        "verification_deadline_at": deadline_iso,
        "verification_locked": locked,
        "verification_seconds_remaining": seconds_remaining,
        "auth_provider": auth_provider,
        "google_linked": google_linked,
    }


_VERIFICATION_LOCK_ALLOWLIST_PATHS = {
    "/api/auth/me",
    "/api/auth/logout",
    "/api/auth/providers",
    "/api/auth/otp/verify-email",
    "/api/auth/otp/resend-verification",
    "/api/auth/me/change-unverified-email",
}


async def authenticate_user_async(
    email_or_username: str, 
    password: str, 
    session: Optional[AsyncSession] = None
) -> Optional[User]:
    """
    Asynchronous authentication checking PostgreSQL first, with resilient fallback to seed memory.
    """
    # 1. Try DB first if session available
    if session:
        try:
            db_user = await find_user_in_db(email_or_username, session)
            if db_user:
                # Verify password BEFORE inspecting is_active (prevents disabled-account oracle)
                # and NEVER fall back to SYSTEM_USERS when a DB user record exists.
                if not verify_password(password, db_user.password_hash):
                    return None
                if not db_user.is_active:
                    return User(
                        id=str(db_user.id),
                        email=db_user.email,
                        username=db_user.username,
                        full_name=db_user.full_name,
                        role=db_user.role,
                        title=db_user.title,
                        avatar_color=db_user.avatar_color,
                        permissions=db_user.permissions,
                        is_active=False,
                        tenant_id=str(getattr(db_user, "tenant_id", DEFAULT_TENANT_ID)),
                        is_platform_admin=bool(getattr(db_user, "is_platform_admin", False)),
                        token_version=int(getattr(db_user, "token_version", 1) or 1),
                    )
                scope = get_user_profile_scope(db_user.email, db_user.role)
                t_uuid_str = str(getattr(db_user, "tenant_id", DEFAULT_TENANT_ID))
                explicit_notif = None
                if not is_valid_email_address(db_user.email):
                    explicit_notif = await sync_user_notification_email_from_tenant(session, t_uuid_str, db_user.email)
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
                    tenant_id=t_uuid_str,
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
        except Exception as e:
            logger.warning(f"Error querying DB for authentication: {e}")

    # 2. Fall back to memory seeds ONLY when user is absent from DB
    return authenticate_user(email_or_username, password)

async def seed_initial_users_to_db(session: AsyncSession):
    """Idempotently ensures built-in and client-onboarded seed accounts exist in PostgreSQL."""
    try:
        id_map = {
            "usr-admin-01": "00000000-0000-0000-0000-000000000001",
            "usr-analyst-02": "00000000-0000-0000-0000-000000000002",
            "usr-viewer-03": "00000000-0000-0000-0000-000000000003",
            "usr-bm-04": "00000000-0000-0000-0000-000000000004",
        }
        existing_emails = {
            (e or "").strip().lower()
            for e in (await session.execute(select(DBUser.email))).scalars().all()
        }
        inserted = 0
        for data in SYSTEM_USERS.values():
            if data["email"].strip().lower() in existing_emails:
                continue
            uid_str = id_map.get(data["id"])
            scope = get_user_profile_scope(data["email"], data["role"])
            new_user = DBUser(
                id=uuid.UUID(uid_str) if uid_str else uuid.uuid4(),
                tenant_id=parse_tenant_uuid(data.get("tenant_id")),
                email=data["email"],
                username=data["username"],
                password_hash=data["bcrypt_hash"],
                full_name=data["full_name"],
                role=data["role"],
                title=data["title"],
                avatar_color=data["avatar_color"],
                is_active=True,
                is_platform_admin=bool(data.get("is_platform_admin", False)),
                default_profile=scope["default_profile"],
                allowed_profiles=scope["allowed_profiles"],
            )
            session.add(new_user)
            inserted += 1
        if inserted > 0:
            await session.commit()
            logger.info(f"Seeded {inserted} user account(s) into PostgreSQL.")
    except Exception as e:
        try:
            await session.rollback()
        except Exception:
            pass
        logger.debug(f"Could not auto-seed users to DB (table might not exist yet): {e}")

def _bind_tenant_context_from_user(user: User) -> User:
    """Propagates authenticated user's TenantContext into ContextVar for RLS and services."""
    set_tenant_context(
        TenantContext(
            tenant_id=parse_tenant_uuid(user.tenant_id),
            user_id=user.id,
            email=user.email,
            role=user.role,
            is_platform_admin=bool(user.is_platform_admin),
            token_version=int(user.token_version or 1),
        )
    )
    return user


async def _resolve_user_by_email(
    user_email: str,
    session: AsyncSession,
    *,
    token_payload: Optional[Dict[str, Any]] = None,
) -> User:
    """Resolves a verified email into a canonical User object, validates token_version, and sets TenantContext."""
    expected_tv = (token_payload or {}).get("tv")
    now_mono = time.monotonic()
    cached_entry = _AUTH_USER_CACHE.get(user_email)
    if (
        cached_entry
        and (now_mono - cached_entry[0]) < _AUTH_USER_CACHE_TTL
        and not getattr(cached_entry[1], "needs_notification_email", False)
        and getattr(cached_entry[1], "email_verified", True)
    ):
        cached_user = cached_entry[1]
        if not cached_user.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Compte utilisateur désactivé.")
        if expected_tv is not None and int(expected_tv) != int(cached_user.token_version or 1):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session révoquée. Veuillez vous reconnecter.")
        return _bind_tenant_context_from_user(cached_user)

    try:
        db_user = await find_user_in_db(user_email, session)
        if db_user:
            if not db_user.is_active:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Compte utilisateur désactivé.",
                )
            scope = get_user_profile_scope(db_user.email, db_user.role)
            tv = int(getattr(db_user, "token_version", 1) or 1)
            if expected_tv is not None and int(expected_tv) != tv:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Session révoquée. Veuillez vous reconnecter.",
                )
            t_uuid_str = str(getattr(db_user, "tenant_id", DEFAULT_TENANT_ID))
            explicit_notif = None
            if not is_valid_email_address(db_user.email):
                explicit_notif = await sync_user_notification_email_from_tenant(session, t_uuid_str, db_user.email)
            notif_fields = build_user_notification_fields(db_user.email, explicit_notif)
            resolved = User(
                id=str(db_user.id),
                email=db_user.email,
                username=db_user.username,
                full_name=db_user.full_name,
                role=db_user.role,
                title=db_user.title,
                avatar_color=db_user.avatar_color,
                permissions=db_user.permissions,
                is_active=db_user.is_active,
                tenant_id=t_uuid_str,
                is_platform_admin=bool(getattr(db_user, "is_platform_admin", False)),
                token_version=tv,
                default_profile=getattr(db_user, "default_profile", None) or scope["default_profile"],
                allowed_profiles=getattr(db_user, "allowed_profiles", None) or scope["allowed_profiles"],
                functional_role=getattr(db_user, "functional_role", None),
                custom_permissions=getattr(db_user, "custom_permissions", None),
                onboarding_dismissed=bool(getattr(db_user, "onboarding_dismissed", False)),
                **notif_fields,
                **build_user_verification_fields(db_user),
            )
            if resolved.email_verified:
                _AUTH_USER_CACHE[user_email] = (now_mono, resolved)
            return _bind_tenant_context_from_user(resolved)
    except HTTPException:
        raise
    except Exception as e:
        logger.debug(f"DB user lookup fallback in _resolve_user_by_email: {e}")

    user_data = SYSTEM_USERS.get(user_email)
    if not user_data:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Utilisateur introuvable.")
    if not user_data.get("is_active", True):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Compte utilisateur désactivé.")

    scope = get_user_profile_scope(user_data["email"], user_data["role"])
    tv = int(user_data.get("token_version", 1) or 1)
    if expected_tv is not None and int(expected_tv) != tv:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session révoquée. Veuillez vous reconnecter.",
        )
    fallback_tid = (token_payload or {}).get("tid") or user_data.get("tenant_id") or str(DEFAULT_TENANT_ID)
    fallback_pa = bool((token_payload or {}).get("pa", user_data.get("is_platform_admin", False)))
    notif_fields = build_user_notification_fields(user_data["email"])
    return _bind_tenant_context_from_user(
        User(
            id=user_data["id"],
            email=user_data["email"],
            username=user_data.get("username"),
            full_name=user_data["full_name"],
            role=user_data["role"],
            title=user_data["title"],
            avatar_color=user_data["avatar_color"],
            permissions=user_data.get("permissions") or ROLE_PERMISSIONS.get(user_data["role"], ROLE_PERMISSIONS["viewer"]),
            is_active=user_data.get("is_active", True),
            tenant_id=str(fallback_tid),
            is_platform_admin=fallback_pa,
            token_version=tv,
            default_profile=scope["default_profile"],
            allowed_profiles=scope["allowed_profiles"],
            **notif_fields,
        )
    )


def _dev_admin_user() -> User:
    admin_data = SYSTEM_USERS["admin@bergag.ma"]
    scope = get_user_profile_scope(admin_data["email"], admin_data["role"])
    return _bind_tenant_context_from_user(
        User(
            id=admin_data["id"],
            email=admin_data["email"],
            username=admin_data.get("username"),
            full_name=admin_data["full_name"],
            role=admin_data["role"],
            title=admin_data["title"],
            avatar_color=admin_data["avatar_color"],
            permissions=admin_data["permissions"],
            is_active=True,
            tenant_id=admin_data.get("tenant_id") or str(DEFAULT_TENANT_ID),
            is_platform_admin=bool(admin_data.get("is_platform_admin", True)),
            token_version=1,
            default_profile=scope["default_profile"],
            allowed_profiles=scope["allowed_profiles"],
        )
    )


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(None),
    bergag_session: Optional[str] = Cookie(default=None),
    session: AsyncSession = Depends(get_db_session),
) -> User:
    """
    Dependency for authenticated endpoints.
    Verifies Bearer header OR HttpOnly session cookie against PostgreSQL DB and seed memory store.
    Enforces post-12h email verification soft-lock on non-allowlisted /api/* endpoints.
    """
    raw_token = authorization.replace("Bearer ", "").strip() if authorization else (bergag_session or "").strip()
    if not raw_token:
        if settings.allow_anonymous_dev_admin:
            return _dev_admin_user()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentification requise. Veuillez fournir un jeton Bearer valide."
        )

    payload = verify_session_token(raw_token)
    if not payload or payload.get("typ") == "file":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expirée ou jeton invalide. Veuillez vous reconnecter."
        )

    user_email = (payload.get("email") or "").strip().lower()
    user = await _resolve_user_by_email(user_email, session, token_payload=payload)
    req_path = request.url.path if request is not None else ""
    if (
        user.verification_locked
        and req_path.startswith("/api/")
        and req_path not in _VERIFICATION_LOCK_ALLOWLIST_PATHS
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "EMAIL_VERIFICATION_REQUIRED",
                "message": "Votre délai de vérification de 12h est expiré. Saisissez le code à 6 chiffres reçu par e-mail pour débloquer votre compte.",
            },
        )
    return user


async def get_file_download_user(
    portal_id: int,
    request: Request,
    ft: Optional[str] = Query(default=None, description="Jeton d'accès fichier temporaire"),
    authorization: Optional[str] = Header(None),
    bergag_session: Optional[str] = Cookie(default=None),
    session: AsyncSession = Depends(get_db_session),
) -> User:
    """
    Auth dependency for attachment/export file routes:
    - Accepts Bearer header, HttpOnly bergag_session cookie, OR scoped short-lived ?ft= file token.
    - Redirects interactive browser requests (Accept: text/html) to /login?next=... on auth failure
      instead of showing raw 401 JSON.
    """
    raw_token = authorization.replace("Bearer ", "").strip() if authorization else (bergag_session or "").strip()
    payload = verify_session_token(raw_token) if raw_token else None
    if payload and payload.get("typ") == "file":
        payload = None
    if not payload and ft:
        payload = verify_file_access_token(ft.strip(), portal_id)

    if not payload:
        if settings.allow_anonymous_dev_admin:
            return _dev_admin_user()
        accept = (request.headers.get("accept") or "").lower()
        if "text/html" in accept:
            q = f"?{request.url.query}" if request.url.query else ""
            raise FileAuthRedirectException(f"{request.url.path}{q}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentification requise. Veuillez fournir un jeton Bearer valide.",
        )

    user_email = (payload.get("email") or "").strip().lower()
    return await _resolve_user_by_email(user_email, session, token_payload=payload)


async def get_optional_current_user(
    request: Request,
    authorization: Optional[str] = Header(None),
    bergag_session: Optional[str] = Cookie(default=None),
    session: AsyncSession = Depends(get_db_session),
) -> Optional[User]:
    """Non-raising auth dependency for SSR Jinja2 pages (hydrates user when HttpOnly cookie is present)."""
    if not authorization and not bergag_session and not settings.allow_anonymous_dev_admin:
        return None
    try:
        return await get_current_user(
            request=request,
            authorization=authorization,
            bergag_session=bergag_session,
            session=session,
        )
    except HTTPException:
        return None

def _ensure_tenant_context_bound(user: User) -> User:
    """Ensures TenantContext is populated even when get_current_user is overridden in tests."""
    from src.core.tenant_context import get_current_tenant_context

    ctx = get_current_tenant_context()
    target_tid = parse_tenant_uuid(user.tenant_id)
    if ctx is None or ctx.tenant_id != target_tid:
        _bind_tenant_context_from_user(user)
    return user


def require_role(allowed_roles: List[str]):
    """Role-Based Access Control decorator/dependency"""
    async def role_checker(user: User = Depends(get_current_user)) -> User:
        _ensure_tenant_context_bound(user)
        if user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Accès refusé. Ce module requiert un rôle parmi : {', '.join(allowed_roles)} (Votre rôle : {user.role})"
            )
        return user
    return role_checker


async def require_platform_admin(user: User = Depends(get_current_user)) -> User:
    """Restricts platform-wide operations (crawlers, global analytics, tenant provisioning) to super-admins."""
    _ensure_tenant_context_bound(user)
    if not user.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès strictement réservé à l'administrateur plateforme.",
        )
    return user
