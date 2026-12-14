"""Async-safe TenantContext propagation using contextvars for RLS and service scoping."""

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional
import uuid

from src.models.tenant import DEFAULT_TENANT_ID


@dataclass(frozen=True)
class TenantContext:
    """Resolved authenticated workspace & security attributes for the current execution scope."""

    tenant_id: uuid.UUID
    user_id: Optional[str] = None
    email: Optional[str] = None
    role: str = "viewer"
    is_platform_admin: bool = False
    token_version: int = 1

    @property
    def tenant_id_str(self) -> str:
        return str(self.tenant_id)


_TENANT_CTX: ContextVar[Optional[TenantContext]] = ContextVar("bergag_tenant_context", default=None)


def parse_tenant_uuid(value: Optional[object], default: uuid.UUID = DEFAULT_TENANT_ID) -> uuid.UUID:
    """Safely coerces a UUID/string into a canonical tenant UUID, defaulting cleanly."""
    if isinstance(value, uuid.UUID):
        return value
    if value is None:
        return default
    raw = str(value).strip()
    if not raw or raw in ("00000000-0000-0000-0000-000000000000", "default", "all"):
        return default
    try:
        return uuid.UUID(raw)
    except ValueError:
        return default


def get_current_tenant_context() -> Optional[TenantContext]:
    """Returns the currently active TenantContext if set on this asyncio Task/request."""
    return _TENANT_CTX.get()


def get_current_tenant_id(default: uuid.UUID = DEFAULT_TENANT_ID) -> uuid.UUID:
    """Returns active tenant UUID or DEFAULT_TENANT_ID when running without an explicit request scope."""
    ctx = _TENANT_CTX.get()
    return ctx.tenant_id if ctx is not None else default


def set_tenant_context(ctx: Optional[TenantContext]) -> Token[Optional[TenantContext]]:
    """Sets the current TenantContext and returns its reset token."""
    return _TENANT_CTX.set(ctx)


def reset_tenant_context(token: Token[Optional[TenantContext]]) -> None:
    """Restores the previous TenantContext using its ContextVar token."""
    _TENANT_CTX.reset(token)


def tenant_scoped_path(
    base_path: Path,
    tenant_id: Optional[object] = None,
    *,
    preserve_default: bool = True,
) -> Path:
    """
    Maps a legacy global file path to an isolated per-tenant path under `<parent>/tenants/<tid>/<name>`.
    When `preserve_default=True` and tenant_id is DEFAULT_TENANT_ID, keeps `base_path` intact for
    backward compatibility with legacy single-tenant data and test monkeypatches.
    """
    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    if preserve_default and tid == DEFAULT_TENANT_ID:
        return base_path
    return base_path.parent / "tenants" / str(tid) / base_path.name


def tenant_scoped_dir(
    base_dir: Path,
    tenant_id: Optional[object] = None,
    *,
    preserve_default: bool = True,
) -> Path:
    """Maps a legacy global directory to `<parent>/tenants/<tid>/<dir_name>`."""
    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    if preserve_default and tid == DEFAULT_TENANT_ID:
        return base_dir
    return base_dir.parent / "tenants" / str(tid) / base_dir.name


@contextmanager
def use_tenant_context(
    tenant_id: object,
    *,
    user_id: Optional[str] = None,
    email: Optional[str] = None,
    role: str = "system",
    is_platform_admin: bool = False,
    token_version: int = 1,
) -> Iterator[TenantContext]:
    """Synchronously/async-friendly context manager scoping a block to a specific tenant."""
    ctx = TenantContext(
        tenant_id=parse_tenant_uuid(tenant_id),
        user_id=user_id,
        email=email,
        role=role,
        is_platform_admin=is_platform_admin,
        token_version=token_version,
    )
    tok = _TENANT_CTX.set(ctx)
    try:
        yield ctx
    finally:
        _TENANT_CTX.reset(tok)
