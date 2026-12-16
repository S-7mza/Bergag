"""API routes for Radar Tab 1 (« Où jouer ? »)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.engine.radar_opportunities import (
    _resolve_niche_identity,
    get_annexe4_segment_catalog,
    get_radar_opportunities,
    normalize_buyer_region,
)
from src.engine.competitor_radar import classify_award_sector, sector_catalog_version
from src.models.profile import ProfileAlertSubscription
from src.models.tender import Tender
from src.profiles.loader import load_profile

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/radar", tags=["Radar Opportunities"])


class FollowNicheRequest(BaseModel):
    niche_id: str = Field(..., min_length=1, max_length=128)
    niche_label: Optional[str] = None
    min_score: float = Field(default=65.0, ge=0.0, le=100.0)


class IgnoreNicheRequest(BaseModel):
    niche_id: str = Field(..., min_length=1, max_length=128)
    niche_label: Optional[str] = None
    ignored: bool = True
    profile_id: Optional[str] = None


async def _load_ignored_niches(tenant_id: str, profile_id: str) -> List[str]:
    from src.core.redis_bus import get_cached_json

    key = f"bergag:user_pref:radar_ignored:{tenant_id}:{profile_id}"
    data = await get_cached_json(key)
    if not isinstance(data, list):
        legacy = await get_cached_json(f"bergag:radar:ignored:{tenant_id}:{profile_id}")
        data = legacy if isinstance(legacy, list) else []
    if isinstance(data, list):
        return [str(x) for x in data if x]
    return []


async def _save_ignored_niches(tenant_id: str, profile_id: str, ignored_list: List[str]) -> None:
    from src.core.redis_bus import set_cached_json

    key = f"bergag:user_pref:radar_ignored:{tenant_id}:{profile_id}"
    await set_cached_json(key, sorted(set(ignored_list)), ttl_seconds=90 * 86400)


_ACTIVE_OFFERS_TTL_SECONDS = 300.0
_ACTIVE_OFFERS_CACHE: Dict[str, Tuple[float, int, Dict[str, int]]] = {}
_ACTIVE_OFFERS_LOCKS: Dict[str, asyncio.Lock] = {}
_OPP_ROUTE_LOCKS: Dict[str, asyncio.Lock] = {}


def clear_radar_opportunities_route_cache() -> None:
    """Clears in-process active-offers snapshot cache when ingestion or mappings update."""
    _ACTIVE_OFFERS_CACHE.clear()


async def _count_active_offers_snapshot(
    session: AsyncSession,
    source_type: str,
    level: str = "sector",
    *,
    use_cache: Optional[bool] = None,
) -> tuple[int, Dict[str, int]]:
    """Returns `(active_total, by_niche_id)` for currently open tenders cleanly without mixing BDC/AO."""
    try:
        from collections import Counter
        from datetime import datetime, timezone
        from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

        cache_enabled = (not os.environ.get("PYTEST_CURRENT_TEST")) if use_cache is None else bool(use_cache)
        cat_ver = sector_catalog_version()
        epoch = await get_radar_cache_epoch() if cache_enabled else "test"
        mem_key = f"{source_type}:{level}:{cat_ver}:{epoch}"
        redis_key = f"bergag:radar:e:{epoch}:active_offers:v1:{source_type}:{level}:{cat_ver}"

        if cache_enabled:
            mem = _ACTIVE_OFFERS_CACHE.get(mem_key)
            if mem and (time.monotonic() - mem[0]) < _ACTIVE_OFFERS_TTL_SECONDS:
                return mem[1], dict(mem[2])
            cached = await get_cached_json(redis_key)
            if isinstance(cached, dict) and isinstance(cached.get("by_niche"), dict):
                total_c = int(cached.get("total") or 0)
                by_niche_c = {str(k): int(v) for k, v in cached["by_niche"].items()}
                _ACTIVE_OFFERS_CACHE[mem_key] = (time.monotonic(), total_c, by_niche_c)
                return total_c, dict(by_niche_c)

        lock = _ACTIVE_OFFERS_LOCKS.setdefault(mem_key, asyncio.Lock())
        async with lock:
            if cache_enabled:
                mem = _ACTIVE_OFFERS_CACHE.get(mem_key)
                if mem and (time.monotonic() - mem[0]) < _ACTIVE_OFFERS_TTL_SECONDS:
                    return mem[1], dict(mem[2])
                cached = await get_cached_json(redis_key)
                if isinstance(cached, dict) and isinstance(cached.get("by_niche"), dict):
                    total_c = int(cached.get("total") or 0)
                    by_niche_c = {str(k): int(v) for k, v in cached["by_niche"].items()}
                    _ACTIVE_OFFERS_CACHE[mem_key] = (time.monotonic(), total_c, by_niche_c)
                    return total_c, dict(by_niche_c)

            now = datetime.now(timezone.utc)
            stmt = select(
                Tender.title,
                Tender.main_category,
                Tender.prestation_type,
                Tender.normalized_region,
                Tender.normalized_city,
                Tender.execution_location,
            ).where(
                Tender.status == "active",
                Tender.source_type == source_type,
                Tender.deadline_at >= now,
            )
            rows = (await session.execute(stmt)).all()
            counts: Counter[str] = Counter()
            total = 0
            seg_cat = get_annexe4_segment_catalog() if level == "segment" else None
            seg_cache = {} if level == "segment" else None
            sec_labels = {} if level == "sector" else None
            for row in rows:
                if not isinstance(row, tuple) and not hasattr(row, "_mapping"):
                    continue
                total += 1
                title = getattr(row, "title", None) or (row[0] if len(row) > 0 else "")
                main_cat = getattr(row, "main_category", None) or (row[1] if len(row) > 1 else None)
                prest = getattr(row, "prestation_type", None) or (row[2] if len(row) > 2 else None)
                n_reg = getattr(row, "normalized_region", None) or (row[3] if len(row) > 3 else None)
                n_city = getattr(row, "normalized_city", None) or (row[4] if len(row) > 4 else None)
                exec_loc = getattr(row, "execution_location", None) or (row[5] if len(row) > 5 else None)
                sec_res = classify_award_sector(str(title or ""), main_category=main_cat)
                nid, _, is_unc = _resolve_niche_identity(
                    {
                        "title": str(title or ""),
                        "prestation_type": prest,
                        "main_category": main_cat,
                        "sector_slug": sec_res.get("slug"),
                        "category": main_cat or prest,
                        "region": normalize_buyer_region(n_reg, n_city, exec_loc),
                    },
                    level,
                    sec_labels,
                    seg_cat,
                    seg_cache,
                )
                if not is_unc and nid:
                    counts[nid] += 1
            by_niche = dict(counts)
            if cache_enabled:
                _ACTIVE_OFFERS_CACHE[mem_key] = (time.monotonic(), total, by_niche)
                await set_cached_json(redis_key, {"total": total, "by_niche": by_niche}, ttl_seconds=900)
            return total, by_niche
    except Exception:
        return 0, {}


@router.get("/opportunities")
async def read_radar_opportunities(
    response: Response,
    type: Literal["bdc", "ao"] = Query("bdc", description="Type de marché strictement séparé: bdc ou ao"),
    window: int = Query(12, description="Fenêtre d'analyse en mois (6, 12, 24)"),
    level: Literal["sector", "segment", "category", "region"] = Query("segment", description="Niveau d'analyse: segment, sector, category, region"),
    scope: Literal["profile", "all"] = Query("profile", description="Périmètre: profile (Mes secteurs) ou all (Tous)"),
    profile_id: Optional[str] = Query(None, description="Profil cible (par défaut celui de la session)"),
    q: Optional[str] = Query(None, description="Filtre texte sur nom de niche, acheteur ou attributaire"),
    margin_pct: Optional[float] = Query(None, ge=1.0, le=90.0),
    hours_per_bid: Optional[float] = Query(None, ge=0.25, le=200.0),
    hourly_cost_mad: Optional[float] = Query(None, ge=10.0, le=10000.0),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Tab 1 (« Où jouer ? »): returns pre-sales niche ranking, KPIs K1–K17, viability metrics,
    Opportunity Score, 3-card deterministic Brief, and data gaps for the active profile.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    if window not in (6, 12, 24):
        raise HTTPException(status_code=422, detail="La fenêtre doit être 6, 12 ou 24 mois.")

    resolved_pid = (profile_id or getattr(user, "default_profile", None) or "all").strip()
    if resolved_pid not in ("all", "*") and not user_can_access_profile(user, resolved_pid):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{resolved_pid}'.")

    active_profile = None
    if resolved_pid not in ("all", "*"):
        try:
            active_profile = load_profile(resolved_pid, tenant_id=user.tenant_id)
        except FileNotFoundError:
            active_profile = None
            resolved_pid = "all"

    ignored_ids = await _load_ignored_niches(str(user.tenant_id), resolved_pid)
    cat_ver = sector_catalog_version()
    use_cache = (
        (not os.environ.get("PYTEST_CURRENT_TEST") or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST")))
        and not (q and q.strip())
    )
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:opp:v2:{user.tenant_id}:{resolved_pid}:{type}:{window}:{level}:{scope}:"
        f"{margin_pct or 'd'}:{hours_per_bid or 'd'}:{hourly_cost_mad or 'd'}:{cat_ver}:{len(ignored_ids)}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "niches" in cached:
            return cached

    lock = _OPP_ROUTE_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        if use_cache:
            cached = await get_cached_json(cache_key)
            if isinstance(cached, dict) and "niches" in cached:
                return cached

        active_total, active_by_niche = await _count_active_offers_snapshot(session, type, level)
        res = await get_radar_opportunities(
            session,
            profile=active_profile,
            source_type=type,
            window_months=int(window),
            level=level,
            scope=scope,
            search_query=q,
            margin_pct=margin_pct,
            hours_per_bid=hours_per_bid,
            hourly_cost_mad=hourly_cost_mad,
            active_offers_by_niche=active_by_niche or None,
        )

        # Filter out user-ignored niches cleanly from primary list while preserving ignored list in meta
        if ignored_ids:
            ignored_set = set(ignored_ids)
            res["niches"] = [n for n in res["niches"] if n["id"] not in ignored_set]
        res["meta"]["ignored_niches"] = ignored_ids
        res["meta"]["active_offers_total"] = active_total
        res["meta"]["radar_epoch"] = radar_epoch

        if use_cache:
            await set_cached_json(cache_key, res, ttl_seconds=3600)
        return res


async def _collect_prewarm_profile_ids(
    session: AsyncSession,
    tenant_id: str,
    explicit_profiles: Optional[List[str]] = None,
) -> List[Optional[str]]:
    """Collects `all` (None) plus active user default_profiles (e.g. `special_ai_hybrid`) for targeted Radar prewarm."""
    from src.models.user import User as UserModel

    ordered: List[Optional[str]] = [None]
    seen = {"all"}

    if explicit_profiles:
        for pid in explicit_profiles:
            p_clean = str(pid or "").strip()
            if p_clean and p_clean not in seen:
                seen.add(p_clean)
                ordered.append(p_clean)
        return ordered

    try:
        rows = (
            await session.execute(
                select(UserModel.default_profile)
                .where(UserModel.default_profile.is_not(None))
                .distinct()
            )
        ).scalars().all()
        for raw_pid in rows:
            p_clean = str(raw_pid or "").strip()
            if p_clean and p_clean not in seen:
                seen.add(p_clean)
                ordered.append(p_clean)
    except Exception:
        pass

    if "special_ai_hybrid" not in seen:
        ordered.append("special_ai_hybrid")
    return ordered[:8]


async def prewarm_radar_opportunities_cache(
    session: AsyncSession,
    *,
    source_types: Tuple[str, ...] = ("bdc", "ao"),
    levels: Tuple[str, ...] = ("segment", "sector", "region"),
    window: int = 12,
    profile_ids: Optional[List[str]] = None,
) -> int:
    """Pre-warms Redis & prepared dataset caches for `all` and active user profiles after ingestion/sync."""
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.models.tenant import DEFAULT_TENANT_ID

    warmed = 0
    cat_ver = sector_catalog_version()
    tid_str = str(DEFAULT_TENANT_ID)
    radar_epoch = await get_radar_cache_epoch()
    target_profiles = await _collect_prewarm_profile_ids(session, tid_str, explicit_profiles=profile_ids)

    for st in source_types:
        for lvl in levels:
            active_total, active_by_niche = await _count_active_offers_snapshot(session, st, lvl, use_cache=True)
            for target_pid in target_profiles:
                resolved_pid = target_pid or "all"
                scope_val = "all" if resolved_pid == "all" else "profile"
                active_profile = None
                if resolved_pid != "all":
                    try:
                        active_profile = load_profile(resolved_pid, tenant_id=tid_str)
                    except FileNotFoundError:
                        continue

                ignored_ids = await _load_ignored_niches(tid_str, resolved_pid)
                cache_key = (
                    f"bergag:radar:e:{radar_epoch}:opp:v2:{tid_str}:{resolved_pid}:{st}:{window}:{lvl}:"
                    f"{scope_val}:d:d:d:{cat_ver}:{len(ignored_ids)}"
                )
                try:
                    existing = await get_cached_json(cache_key)
                    if isinstance(existing, dict) and "niches" in existing:
                        continue
                    res = await get_radar_opportunities(
                        session,
                        profile=active_profile,
                        source_type=st,
                        window_months=window,
                        level=lvl,
                        scope=scope_val,
                        active_offers_by_niche=active_by_niche or None,
                        use_process_cache=True,
                    )
                    if ignored_ids:
                        ignored_set = set(ignored_ids)
                        res["niches"] = [n for n in res["niches"] if n["id"] not in ignored_set]
                    res["meta"]["ignored_niches"] = ignored_ids
                    res["meta"]["active_offers_total"] = active_total
                    res["meta"]["radar_epoch"] = radar_epoch
                    await set_cached_json(cache_key, res, ttl_seconds=3600)
                    warmed += 1
                except Exception as exc:
                    logger.debug(f"[RadarOppPrewarm] Skipped {resolved_pid}/{st}/{lvl}: {exc}")
    return warmed


@router.post("/opportunities/follow-niche")
async def follow_radar_niche(
    req: FollowNicheRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Subscribes the caller to alerts for a chosen niche/sector using ProfileAlertSubscription."""
    from src.core.tenant_context import parse_tenant_uuid

    niche_slug = req.niche_id.strip()
    if not user_can_access_profile(user, niche_slug):
        niche_slug = getattr(user, "default_profile", None) or niche_slug

    tid = parse_tenant_uuid(user.tenant_id)
    email = (user.email or "").strip().lower()
    stmt = select(ProfileAlertSubscription).where(
        ProfileAlertSubscription.tenant_id == tid,
        ProfileAlertSubscription.profile_id == niche_slug,
        ProfileAlertSubscription.user_email == email,
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        row = ProfileAlertSubscription(
            id=uuid.uuid4(),
            tenant_id=tid,
            profile_id=niche_slug,
            user_email=email,
            min_score=Decimal(f"{req.min_score:.2f}"),
            digest_enabled=True,
            instant_enabled=True,
            is_active=True,
        )
        session.add(row)
    else:
        row.is_active = True
        row.min_score = Decimal(f"{req.min_score:.2f}")
    await session.commit()
    return {
        "status": "followed",
        "niche_id": req.niche_id,
        "profile_id": niche_slug,
        "message": f"Suivi activé pour « {req.niche_label or niche_slug} ».",
    }


@router.post("/opportunities/ignore-niche")
async def ignore_radar_niche(
    req: IgnoreNicheRequest,
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Marks a niche as ignored/un-ignored for the user's active profile in « Où jouer ? »."""
    from src.core.redis_bus import invalidate_radar_caches

    pid = (req.profile_id or getattr(user, "default_profile", None) or "all").strip()
    tid = str(user.tenant_id)
    current = set(await _load_ignored_niches(tid, pid))
    if req.ignored:
        current.add(req.niche_id.strip())
    else:
        current.discard(req.niche_id.strip())
    await _save_ignored_niches(tid, pid, sorted(current))
    await invalidate_radar_caches()
    return {
        "status": "ok",
        "niche_id": req.niche_id,
        "ignored": req.ignored,
        "ignored_niches": sorted(current),
        "message": (
            f"Secteur « {req.niche_label or req.niche_id} » masqué des priorités."
            if req.ignored
            else f"Secteur « {req.niche_label or req.niche_id} » réactivé."
        ),
    }
