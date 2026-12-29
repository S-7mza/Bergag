import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from src.config.settings import settings
from src.core.tenant_context import get_current_tenant_context, use_tenant_context
from src.models.tenant import DEFAULT_TENANT_ID

# Default 4+8=12 per process keeps 7 processes (4 web + 3 workers) safely below PG max_connections=100.
_DB_POOL_SIZE = max(1, int(os.getenv("DB_POOL_SIZE", "4")))
_DB_MAX_OVERFLOW = max(0, int(os.getenv("DB_MAX_OVERFLOW", "8")))

engine = create_async_engine(
    settings.database_url,
    echo=False,
    future=True,
    pool_size=_DB_POOL_SIZE,
    max_overflow=_DB_MAX_OVERFLOW,
    pool_pre_ping=True,
    pool_recycle=1800,
    connect_args={"timeout": 3, "command_timeout": 30},
)

async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


@event.listens_for(Session, "after_begin")
def _apply_pg_rls_after_begin(session, transaction, connection) -> None:
    """Propagates active TenantContext into transaction-local PostgreSQL RLS GUCs."""
    if connection.dialect.name != "postgresql":
        return
    ctx = get_current_tenant_context()
    if ctx is None:
        connection.execute(
            text(
                "SELECT set_config('app.is_platform_admin', 'false', true), "
                "set_config('app.current_tenant_id', '', true)"
            )
        )
        return

    connection.execute(
        text(
            "SELECT set_config('app.is_platform_admin', :flag, true), "
            "set_config('app.current_tenant_id', :tid, true)"
        ),
        {"flag": "true" if ctx.is_platform_admin else "false", "tid": str(ctx.tenant_id)},
    )


async def apply_rls_context(
    session: AsyncSession,
    tenant_id: Optional[object] = None,
    *,
    is_platform_admin: Optional[bool] = None,
) -> None:
    """Explicitly applies PostgreSQL session-local RLS settings when not using ContextVar."""
    if session.bind is None or session.bind.dialect.name != "postgresql":
        return
    ctx = get_current_tenant_context()
    eff_pa = bool(is_platform_admin) if is_platform_admin is not None else bool(ctx.is_platform_admin if ctx else False)
    eff_tid = str(tenant_id) if tenant_id is not None else (str(ctx.tenant_id) if ctx else "")
    await session.execute(
        text(
            "SELECT set_config('app.is_platform_admin', :flag, true), "
            "set_config('app.current_tenant_id', :tid, true)"
        ),
        {"flag": "true" if eff_pa else "false", "tid": eff_tid},
    )


@asynccontextmanager
async def tenant_db_session(
    tenant_id: object,
    *,
    is_platform_admin: bool = False,
) -> AsyncGenerator[AsyncSession, None]:
    """Opens an AsyncSession explicitly bound to a tenant workspace context (for workers & routes)."""
    with use_tenant_context(tenant_id, is_platform_admin=is_platform_admin):
        async with async_session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise


@asynccontextmanager
async def system_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Opens a privileged RLS session strictly for auth lookup, public share tokens, or cross-tenant schedulers."""
    with use_tenant_context(DEFAULT_TENANT_ID, role="system", is_platform_admin=True):
        async with async_session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise

