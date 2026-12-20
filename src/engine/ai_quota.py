"""Daily per-tenant quota & concurrency guard for automatic AI offer analysis.

Source of truth: `ai_analysis_runs` (where `counted = True` and `created_at >= start_of_day_utc`).
Timezone boundary: calendar day in `Africa/Casablanca` (resets at 00:00 local time).
Fast path: Redis atomic counter + short per-tenant NX lock to prevent double-click races.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.ai_auto import AiAnalysisRun

logger = logging.getLogger(__name__)

MOROCCO_TZ = ZoneInfo("Africa/Casablanca")
_REDIS_COUNTER_PREFIX = "bergag:ai_auto:quota"
_REDIS_LOCK_PREFIX = "bergag:ai_auto:lock"


def casablanca_day_bounds(now_utc: Optional[datetime] = None) -> Tuple[str, datetime, datetime, int]:
    """Return `(day_key, start_utc, reset_utc, ttl_seconds)` for the Casablanca calendar day."""
    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    local_now = ref.astimezone(MOROCCO_TZ)
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_next = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(timezone.utc)
    reset_utc = local_next.astimezone(timezone.utc)
    ttl_seconds = max(60, int((reset_utc - ref).total_seconds()))
    return local_start.strftime("%Y-%m-%d"), start_utc, reset_utc, ttl_seconds


SUPER_ADMIN_DAILY_LIMIT = 50


def resolve_tenant_ai_auto_policy(
    tenant_settings: Optional[Dict[str, Any]],
    global_enabled: bool,
    global_daily_limit: int,
    is_platform_admin: bool = False,
) -> Dict[str, Any]:
    """Merge global defaults with optional `Tenant.settings['ai_auto']` overrides."""
    s = tenant_settings if isinstance(tenant_settings, dict) else {}
    override = s.get("ai_auto") if isinstance(s.get("ai_auto"), dict) else {}
    t_enabled = override.get("enabled")
    effective_enabled = bool(global_enabled) and (True if t_enabled is None else bool(t_enabled))

    raw_limit = override.get("daily_limit")
    if raw_limit is not None:
        try:
            daily_limit = max(0, min(200, int(raw_limit)))
        except (TypeError, ValueError):
            daily_limit = max(0, int(global_daily_limit))
    else:
        daily_limit = max(0, int(global_daily_limit))

    if is_platform_admin:
        daily_limit = max(daily_limit, SUPER_ADMIN_DAILY_LIMIT)

    return {
        "enabled": effective_enabled,
        "daily_limit": daily_limit,
        "unlimited_chat": bool(is_platform_admin),
        "tenant_override": override,
    }


async def count_used_today_db(
    session: AsyncSession,
    tenant_id: Any,
    start_utc: datetime,
) -> int:
    """Count counted automatic analyses for `tenant_id` since `start_utc` from DB."""
    stmt = (
        select(func.count(AiAnalysisRun.id))
        .where(
            AiAnalysisRun.tenant_id == tenant_id,
            AiAnalysisRun.counted.is_(True),
            AiAnalysisRun.created_at >= start_utc,
        )
    )
    res = await session.execute(stmt)
    return int(res.scalar() or 0)


async def get_daily_platform_spend_usd(
    session: AsyncSession,
    start_utc: Optional[datetime] = None,
) -> float:
    """Sum total `cost_usd` recorded across all tenants since Casablanca midnight."""
    if start_utc is None:
        _, start_utc, _, _ = casablanca_day_bounds()
    stmt = select(func.coalesce(func.sum(AiAnalysisRun.cost_usd), 0.0)).where(
        AiAnalysisRun.created_at >= start_utc
    )
    res = await session.execute(stmt)
    return float(res.scalar() or 0.0)


async def get_quota_status(
    session: AsyncSession,
    tenant_id: Any,
    daily_limit: int,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Return authoritative remaining daily quota for a tenant."""
    day_key, start_utc, reset_utc, ttl_seconds = casablanca_day_bounds(now_utc)
    used = await count_used_today_db(session, tenant_id, start_utc)
    remaining = max(0, int(daily_limit) - used)
    return {
        "day_key": day_key,
        "used": used,
        "limit": int(daily_limit),
        "remaining": remaining,
        "resets_at": reset_utc.isoformat(),
        "ttl_seconds": ttl_seconds,
        "start_utc": start_utc,
    }


async def sync_redis_quota_counter(tenant_id: Any, day_key: str, used: int, ttl_seconds: int) -> None:
    """Best-effort sync of Redis daily counter with DB truth."""
    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is None:
            return
        key = f"{_REDIS_COUNTER_PREFIX}:{tenant_id}:{day_key}"
        await r.set(key, str(max(0, int(used))), ex=max(60, int(ttl_seconds)))
    except Exception as exc:
        logger.debug(f"[AIQuota] Redis counter sync skipped: {exc}")


async def acquire_tenant_run_lock(tenant_id: Any, ttl_seconds: int = 55) -> bool:
    """Prevent concurrent double-clicks from exceeding the tenant's daily quota."""
    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is None:
            return True
        key = f"{_REDIS_LOCK_PREFIX}:{tenant_id}"
        acquired = await r.set(key, "1", nx=True, ex=max(10, int(ttl_seconds)))
        return bool(acquired)
    except Exception as exc:
        logger.debug(f"[AIQuota] Redis lock skipped (allowing fallback): {exc}")
        return True


async def release_tenant_run_lock(tenant_id: Any) -> None:
    """Release the per-tenant in-flight lock."""
    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is None:
            return
        await r.delete(f"{_REDIS_LOCK_PREFIX}:{tenant_id}")
    except Exception:
        pass
