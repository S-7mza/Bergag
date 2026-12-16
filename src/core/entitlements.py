"""Central B2B workspace plan entitlements, launch-period resolution, and usage metering."""

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, Optional
import uuid

from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.settings import settings
from src.core.tenant_context import parse_tenant_uuid
from src.models.tenant import DEFAULT_TENANT_ID, Tenant, TenantUsageMonthly
from src.models.user import User as DBUser

logger = logging.getLogger(__name__)

VALID_USAGE_METRICS = {
    "ai_diagnoses_count": "monthly_ai_diagnoses",
    "bid_packs_count": "monthly_bid_packs",
    "dce_extractions_count": None,
}

PLAN_CATALOG: Dict[str, Dict[str, Any]] = {
    "starter_free": {
        "label": "Starter Gratuit",
        "max_users": 1,
        "max_sectors": 1,
        "monthly_ai_diagnoses": 3,
        "monthly_bid_packs": 2,
        "full_radar_access": False,
        "instant_alerts": False,
        "custom_yaml_tuner": False,
        "pricing_mode": "free",
    },
    "pro_pme": {
        "label": "Pro PME",
        "max_users": 5,
        "max_sectors": 3,
        "monthly_ai_diagnoses": 100,
        "monthly_bid_packs": 9999,
        "full_radar_access": True,
        "instant_alerts": True,
        "custom_yaml_tuner": True,
        "pricing_mode": "custom_b2b",
    },
    "enterprise": {
        "label": "Entreprise",
        "max_users": 50,
        "max_sectors": 99,
        "monthly_ai_diagnoses": 9999,
        "monthly_bid_packs": 9999,
        "full_radar_access": True,
        "instant_alerts": True,
        "custom_yaml_tuner": True,
        "pricing_mode": "custom_b2b",
    },
}


class TenantEntitlements(BaseModel):
    effective_plan: str
    plan_label: str
    plan_status: str
    is_launch_free: bool = False
    days_remaining: Optional[int] = None
    trial_ends_at: Optional[str] = None
    cohort: Optional[str] = None
    max_users: int
    max_sectors: int
    monthly_ai_diagnoses: int
    monthly_bid_packs: int
    full_radar_access: bool
    instant_alerts: bool
    custom_yaml_tuner: bool
    quotas_enforced: bool = False
    usage: Dict[str, int] = Field(default_factory=dict)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def current_period_ym(now: Optional[datetime] = None) -> str:
    ref = _as_utc(now) or datetime.now(timezone.utc)
    return ref.strftime("%Y-%m")


def compute_launch_trial_end(now: Optional[datetime] = None) -> datetime:
    """Computes launch free end timestamp from LAUNCH_FREE_UNTIL or DEFAULT_TRIAL_DAYS."""
    ref = _as_utc(now) or datetime.now(timezone.utc)
    raw_until = (settings.launch_free_until or "").strip()
    if raw_until:
        try:
            parsed = datetime.fromisoformat(raw_until.replace("Z", "+00:00"))
            parsed_utc = _as_utc(parsed)
            if parsed_utc is not None:
                return parsed_utc
        except Exception:
            logger.warning(f"Invalid LAUNCH_FREE_UNTIL '{raw_until}', falling back to DEFAULT_TRIAL_DAYS.")
    days = max(1, int(settings.default_trial_days or 30))
    return ref + timedelta(days=days)


def _normalize_plan_key(raw_plan: Optional[str]) -> str:
    p = (raw_plan or "").strip().lower()
    if p in ("enterprise", "entreprise"):
        return "enterprise"
    if p in ("pro_pme", "pro"):
        return "pro_pme"
    if p in ("starter_free", "free", "starter"):
        return "starter_free"
    return "launch_free"


def resolve_tenant_entitlements(
    tenant: Optional[Tenant],
    *,
    active_users_count: int = 1,
    usage_row: Optional[TenantUsageMonthly] = None,
    now: Optional[datetime] = None,
) -> TenantEntitlements:
    """Pure resolver computing active plan limits and graceful Freemium downgrade."""
    ref = _as_utc(now) or datetime.now(timezone.utc)

    usage_dict = {
        "active_users_count": int(active_users_count or 0),
        "ai_diagnoses_count": int(getattr(usage_row, "ai_diagnoses_count", 0) or 0),
        "bid_packs_count": int(getattr(usage_row, "bid_packs_count", 0) or 0),
        "dce_extractions_count": int(getattr(usage_row, "dce_extractions_count", 0) or 0),
    }

    if tenant is None or not isinstance(tenant, Tenant):
        cfg = PLAN_CATALOG["pro_pme"]
        return TenantEntitlements(
            effective_plan="pro_pme",
            plan_label="Accès Lancement (Pro PME)",
            plan_status="launch_free",
            is_launch_free=True,
            days_remaining=int(settings.default_trial_days or 30),
            max_users=cfg["max_users"],
            max_sectors=cfg["max_sectors"],
            monthly_ai_diagnoses=cfg["monthly_ai_diagnoses"],
            monthly_bid_packs=cfg["monthly_bid_packs"],
            full_radar_access=cfg["full_radar_access"],
            instant_alerts=cfg["instant_alerts"],
            custom_yaml_tuner=cfg["custom_yaml_tuner"],
            quotas_enforced=bool(settings.enforce_plan_quotas),
            usage=usage_dict,
        )

    plan_key = _normalize_plan_key(getattr(tenant, "plan", "pro_pme"))
    raw_status = (getattr(tenant, "plan_status", "launch_free") or "launch_free").strip().lower()
    trial_end = _as_utc(getattr(tenant, "trial_ends_at", None))
    cohort = getattr(tenant, "cohort", None)

    is_launch_free = False
    days_remaining: Optional[int] = None
    effective_plan = plan_key
    effective_status = raw_status

    if raw_status == "active" and plan_key in ("pro_pme", "enterprise"):
        effective_plan = plan_key
        effective_status = "active"
    elif plan_key == "starter_free" or raw_status == "free_tier":
        effective_plan = "starter_free"
        effective_status = "free_tier"
    elif plan_key in ("launch_free", "trial") or raw_status in ("launch_free", "trialing"):
        if trial_end is None or trial_end > ref:
            effective_plan = "pro_pme"
            effective_status = raw_status if raw_status in ("launch_free", "trialing") else "launch_free"
            is_launch_free = True
            if trial_end is not None:
                delta_secs = max(0.0, (trial_end - ref).total_seconds())
                days_remaining = max(1, int((delta_secs + 86399) // 86400))
        else:
            # Soft downgrade to Freemium without deleting any workspace data
            effective_plan = "starter_free"
            effective_status = "free_tier"
            is_launch_free = False
            days_remaining = 0
    elif plan_key in ("pro_pme", "enterprise"):
        effective_plan = plan_key
        effective_status = raw_status or "active"
    else:
        effective_plan = "starter_free"
        effective_status = "free_tier"

    cfg = PLAN_CATALOG.get(effective_plan, PLAN_CATALOG["starter_free"])
    label = f"{cfg['label']} (Lancement Offert)" if is_launch_free else cfg["label"]

    return TenantEntitlements(
        effective_plan=effective_plan,
        plan_label=label,
        plan_status=effective_status,
        is_launch_free=is_launch_free,
        days_remaining=days_remaining,
        trial_ends_at=trial_end.isoformat() if trial_end else None,
        cohort=cohort,
        max_users=cfg["max_users"],
        max_sectors=cfg["max_sectors"],
        monthly_ai_diagnoses=cfg["monthly_ai_diagnoses"],
        monthly_bid_packs=cfg["monthly_bid_packs"],
        full_radar_access=cfg["full_radar_access"],
        instant_alerts=cfg["instant_alerts"],
        custom_yaml_tuner=cfg["custom_yaml_tuner"],
        quotas_enforced=bool(settings.enforce_plan_quotas),
        usage=usage_dict,
    )


async def get_tenant_entitlements(
    session: AsyncSession,
    tenant_id: Optional[object],
) -> TenantEntitlements:
    """Loads Tenant, active seat count, and current month usage into TenantEntitlements."""
    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else DEFAULT_TENANT_ID
    period = current_period_ym()
    tenant: Optional[Tenant] = None
    active_users_count = 1
    usage_row: Optional[TenantUsageMonthly] = None

    try:
        t_res = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if isinstance(t_res, Tenant):
            tenant = t_res
        cnt_res = (
            await session.execute(
                select(func.count(DBUser.id)).where(DBUser.tenant_id == tid, DBUser.is_active.is_(True))
            )
        ).scalar_one_or_none()
        if isinstance(cnt_res, int):
            active_users_count = max(0, cnt_res)
        u_res = (
            await session.execute(
                select(TenantUsageMonthly).where(
                    TenantUsageMonthly.tenant_id == tid,
                    TenantUsageMonthly.period_ym == period,
                )
            )
        ).scalar_one_or_none()
        if isinstance(u_res, TenantUsageMonthly):
            usage_row = u_res
    except Exception as exc:
        logger.debug(f"Entitlement lookup fallback for tenant {tid}: {exc}")

    return resolve_tenant_entitlements(
        tenant,
        active_users_count=active_users_count,
        usage_row=usage_row,
    )


async def check_seat_limit(
    session: AsyncSession,
    tenant_id: Optional[object],
    *,
    enforce: Optional[bool] = None,
) -> TenantEntitlements:
    """Enforces workspace team seat quota when adding a new user."""
    ent = await get_tenant_entitlements(session, tenant_id)
    should_enforce = settings.enforce_plan_quotas if enforce is None else bool(enforce)
    used_seats = ent.usage.get("active_users_count", 0)
    if should_enforce and used_seats >= ent.max_users:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "PLAN_LIMIT_REACHED",
                "metric": "max_users",
                "current_plan": ent.effective_plan,
                "limit": ent.max_users,
                "used": used_seats,
                "upgrade_url": "/abonnement",
                "message": (
                    f"Votre plan {ent.plan_label} inclut {ent.max_users} utilisateur(s) actif(s). "
                    "Passez au plan Pro PME ou Entreprise pour inviter davantage de collaborateurs."
                ),
            },
        )
    return ent


async def check_and_increment_usage(
    session: AsyncSession,
    tenant_id: Optional[object],
    metric: str,
    *,
    enforce: Optional[bool] = None,
) -> TenantEntitlements:
    """
    Meters monthly workspace consumption and enforces soft quota limits when enabled.
    Never blocks if `enforce_plan_quotas` is False (observation mode during launch).
    """
    if metric not in VALID_USAGE_METRICS:
        raise ValueError(f"Unsupported usage metric: {metric}")

    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else DEFAULT_TENANT_ID
    ent = await get_tenant_entitlements(session, tid)
    should_enforce = settings.enforce_plan_quotas if enforce is None else bool(enforce)

    limit_attr = VALID_USAGE_METRICS[metric]
    used_val = ent.usage.get(metric, 0)
    limit_val = getattr(ent, limit_attr, None) if limit_attr else None

    if should_enforce and limit_val is not None and used_val >= limit_val:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "PLAN_LIMIT_REACHED",
                "metric": metric,
                "current_plan": ent.effective_plan,
                "limit": limit_val,
                "used": used_val,
                "upgrade_url": "/abonnement",
                "message": (
                    f"Quota mensuel atteint ({used_val}/{limit_val}) pour votre plan {ent.plan_label}. "
                    "Passez au plan Pro PME pour débloquer un usage étendu."
                ),
            },
        )

    period = current_period_ym()
    try:
        dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
        if dialect == "postgresql":
            stmt = (
                pg_insert(TenantUsageMonthly)
                .values(
                    id=uuid.uuid4(),
                    tenant_id=tid,
                    period_ym=period,
                    **{metric: 1},
                )
                .on_conflict_do_update(
                    constraint="uq_tenant_usage_period",
                    set_={metric: getattr(TenantUsageMonthly, metric) + 1},
                )
            )
            await session.execute(stmt)
            await session.flush()
        else:
            row = (
                await session.execute(
                    select(TenantUsageMonthly).where(
                        TenantUsageMonthly.tenant_id == tid,
                        TenantUsageMonthly.period_ym == period,
                    )
                )
            ).scalar_one_or_none()
            if isinstance(row, TenantUsageMonthly):
                setattr(row, metric, int(getattr(row, metric, 0) or 0) + 1)
                await session.flush()
            elif row is None:
                row = TenantUsageMonthly(
                    id=uuid.uuid4(),
                    tenant_id=tid,
                    period_ym=period,
                    **{metric: 1},
                )
                session.add(row)
                await session.flush()
        ent.usage[metric] = used_val + 1
    except Exception as exc:
        logger.debug(f"Usage metering skipped for tenant {tid} ({metric}): {exc}")

    return ent
