"""Provisional daily USD spend-cap guard for the Mostachar AO/BDC Expert Agent.

Reuses `casablanca_day_bounds()` from `src/engine/ai_quota.py` so reset boundaries
match Analysis Engine v2/v3 (00:00 Africa/Casablanca).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.ai_quota import casablanca_day_bounds
from src.models.agent import AgentMessage


async def get_agent_daily_spend_usd(
    session: AsyncSession,
    tenant_id: Any,
    now_utc: Optional[datetime] = None,
) -> float:
    _, start_utc, _, _ = casablanca_day_bounds(now_utc)
    stmt = select(func.coalesce(func.sum(AgentMessage.cost_usd), 0.0)).where(
        AgentMessage.tenant_id == tenant_id,
        AgentMessage.created_at >= start_utc,
    )
    res = await session.execute(stmt)
    return float(res.scalar() or 0.0)


async def check_agent_daily_budget(
    session: AsyncSession,
    *,
    tenant_id: Any,
    daily_usd_cap: float,
    is_platform_admin: bool = False,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Return `{allowed, level, spend_usd, cap_usd, pct_used}`."""
    day_key, _, reset_utc, _ = casablanca_day_bounds(now_utc)
    spend = await get_agent_daily_spend_usd(session, tenant_id, now_utc=now_utc)
    cap = max(0.0, float(daily_usd_cap or 0.0))
    if is_platform_admin or cap <= 0.0:
        return {
            "allowed": True,
            "level": "ok",
            "day_key": day_key,
            "spend_usd": round(spend, 6),
            "cap_usd": cap,
            "pct_used": 0.0,
            "reset_at_utc": reset_utc.isoformat(),
        }

    pct = (spend / cap) * 100.0
    if spend >= cap:
        return {
            "allowed": False,
            "level": "hard_cap",
            "day_key": day_key,
            "spend_usd": round(spend, 6),
            "cap_usd": cap,
            "pct_used": round(pct, 1),
            "reset_at_utc": reset_utc.isoformat(),
        }
    level = "soft_warn" if pct >= 80.0 else "ok"
    return {
        "allowed": True,
        "level": level,
        "day_key": day_key,
        "spend_usd": round(spend, 6),
        "cap_usd": cap,
        "pct_used": round(pct, 1),
        "reset_at_utc": reset_utc.isoformat(),
    }
