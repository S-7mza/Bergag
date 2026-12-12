import asyncio
import logging
import os
import time
from typing import Optional, List, Dict, Any, Tuple
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from src.api.auth import User, get_current_user, require_role
from src.database.session import get_db_session
from src.engine.competitor_radar import CompetitorRadar
from src.engine.buyer_radar import BuyerRadar
from src.scraper.ao_spider import AoSpider
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/analytics", tags=["Market Intelligence Radar"])

_MARKET_PULSE_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None
_MARKET_PULSE_LOCK = asyncio.Lock()
_MARKET_PULSE_TTL_SECONDS = 60.0

@router.get("/market-pulse")
async def get_market_pulse(
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Lightweight live market telemetry for the top navigation bar:
    active BDCs, active AOs, urgent (<24h) tenders, historical awards, and last sync timestamp.
    """
    global _MARKET_PULSE_CACHE
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    if use_cache and _MARKET_PULSE_CACHE and (time.monotonic() - _MARKET_PULSE_CACHE[0]) < _MARKET_PULSE_TTL_SECONDS:
        return _MARKET_PULSE_CACHE[1]

    async with _MARKET_PULSE_LOCK:
        if use_cache and _MARKET_PULSE_CACHE and (time.monotonic() - _MARKET_PULSE_CACHE[0]) < _MARKET_PULSE_TTL_SECONDS:
            return _MARKET_PULSE_CACHE[1]

        from datetime import datetime, timedelta, timezone
        from sqlalchemy import case, func, select
        from src.core.redis_bus import get_cached_json, set_cached_json
        from src.models.raw import RawIngestionLog
        from src.models.tender import Award, Tender

        if use_cache:
            redis_pulse = await get_cached_json("bergag:market_pulse")
            if isinstance(redis_pulse, dict) and "active_bdc" in redis_pulse:
                _MARKET_PULSE_CACHE = (time.monotonic(), redis_pulse)
                return redis_pulse

        now = datetime.now(timezone.utc)
        urgent_cutoff = now + timedelta(hours=24)

        active_bdc = 0
        active_ao = 0
        closing_24h = 0
        total_awards = 0
        last_sync_display = None

        try:
            tender_agg = (
                await session.execute(
                    select(
                        func.count(case((Tender.source_type == "bdc", 1))).label("active_bdc"),
                        func.count(case((Tender.source_type == "ao", 1))).label("active_ao"),
                        func.count(case((Tender.deadline_at <= urgent_cutoff, 1))).label("closing_24h"),
                    ).where(
                        Tender.status == "active",
                        Tender.deadline_at > now,
                    )
                )
            ).first()
            if tender_agg is not None:
                active_bdc = int(tender_agg[0] or 0)
                active_ao = int(tender_agg[1] or 0)
                closing_24h = int(tender_agg[2] or 0)

            total_awards = (await session.execute(select(func.count(Award.id)))).scalar() or 0

            latest_fetch = (
                await session.execute(select(func.max(RawIngestionLog.fetched_at)))
            ).scalar()
            if latest_fetch:
                last_sync_display = latest_fetch.strftime("%d/%m %H:%M")
        except Exception as e:
            logger.debug(f"Market pulse query fallback: {e}")

        payload = {
            "active_bdc": int(active_bdc),
            "active_ao": int(active_ao),
            "closing_24h": int(closing_24h),
            "total_awards": int(total_awards),
            "last_sync_display": last_sync_display,
        }
        if use_cache:
            _MARKET_PULSE_CACHE = (time.monotonic(), payload)
            await set_cached_json("bergag:market_pulse", payload, ttl_seconds=60)
        return payload


@router.get("/competitors")
async def get_top_competitors(
    limit: int = Query(15, ge=1, le=100),
    offset: int = Query(0, ge=0),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    winner: Optional[str] = Query(None, description="Filter by winning supplier name"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    sort_by: str = Query("amount", description="Sort by: amount, wins, avg_amount, competition"),
    nature: Optional[str] = Query(None, description="Filter by procurement nature/section tag"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """
    Returns top-performing suppliers based on historical award volume,
    total value (MAD TTC), and average pricing density.
    """
    from src.core.redis_bus import get_cached_json, set_cached_json
    cache_key = f"bergag:radar:comp:{limit}:{offset}:{keyword or ''}:{buyer or ''}:{winner or ''}:{year or ''}:{months or ''}:{sort_by}:{nature or ''}:{source_type}"
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, list):
            return cached

    radar = CompetitorRadar(session)
    res = await radar.get_top_competitors(
        limit=limit,
        offset=offset,
        title_keyword=keyword,
        buyer_keyword=buyer,
        winner_keyword=winner,
        year=year,
        months=months,
        sort_by=sort_by,
        nature=nature,
        source_type=source_type,
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=120)
    return res


@router.get("/sectors")
async def get_radar_sectors() -> List[Dict[str, str]]:
    """Returns canonical procurement sector pills synced between Radar backend & UI."""
    from src.engine.competitor_radar import get_radar_sector_tags

    return get_radar_sector_tags()


@router.get("/sector-overview")
async def get_sector_market_overview(
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    winner: Optional[str] = Query(None, description="Filter by winning supplier name"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    source_type: str = Query("bdc", description="Filter by contract type: bdc, ao, all"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Returns per-sector volume, average ticket, and active buyers/competitors for BDC market analysis."""
    from src.core.redis_bus import get_cached_json, set_cached_json

    cache_key = f"bergag:radar:sectors:{keyword or ''}:{buyer or ''}:{winner or ''}:{year or ''}:{months or ''}:{source_type}"
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "sectors" in cached:
            return cached

    radar = CompetitorRadar(session)
    res = await radar.get_sector_market_overview(
        title_keyword=keyword,
        buyer_keyword=buyer,
        winner_keyword=winner,
        year=year,
        months=months,
        source_type=source_type,
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=120)
    return res


@router.get("/ao-awards")
async def get_ao_awards_radar(
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    winner: Optional[str] = Query(None, description="Filter by winning supplier name"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    nature: Optional[str] = Query(None, description="Filter by procurement nature/section tag"),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Lists Appels d'Offres (AO) award records for the Market Radar, including
    records whose winner is still 'Attribué (Voir Avis AO)'.
    """
    radar = CompetitorRadar(session)
    return await radar.get_ao_awards(
        title_keyword=keyword,
        buyer_keyword=buyer,
        winner_keyword=winner,
        year=year,
        months=months,
        nature=nature,
        limit=limit,
    )

@router.get("/supplier-awards")
async def get_supplier_awards(
    winner: str = Query(..., min_length=1, description="Prestataire attributaire name or partial match"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    limit: int = Query(200, ge=1, le=500),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Returns all awarded avis for a searched Prestataire Attributaire.
    """
    radar = CompetitorRadar(session)
    return await radar.get_supplier_awards(
        winner_keyword=winner,
        title_keyword=keyword,
        buyer_keyword=buyer,
        year=year,
        months=months,
        limit=limit,
    )

@router.get("/competitors/{winner_name:path}")
async def get_competitor_profile(
    winner_name: str,
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Retrieves full intelligence dossier for a specific winning contractor.
    """
    radar = CompetitorRadar(session)
    result = await radar.get_competitor_profile(
        winner_name,
        year=year,
        months=months,
        title_keyword=keyword,
        buyer_keyword=buyer,
        source_type=source_type,
    )
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"No award records found for '{winner_name}'")
    return result

@router.get("/awards/{award_id}")
async def get_closed_award_detail(
    award_id: str,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Retrieves full detail for a closed award (resolving to linked Tender portal_id
    when available, or returning a Fiche 60s-compatible closed-award dossier).
    """
    radar = CompetitorRadar(session)
    result = await radar.get_award_detail(award_id)
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"Award '{award_id}' not found")
    return result

@router.get("/buyers")
async def get_buyer_spending_velocity(
    year: Optional[int] = Query(None, description="Fiscal year (defaults to current year)"),
    buyer: Optional[str] = Query(None, description="Filter by buyer name or city"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    winner: Optional[str] = Query(None, description="Filter by winning supplier name"),
    nature: Optional[str] = Query(None, description="Filter by procurement nature/section tag"),
    alert: str = Query("all", description="Alert filter: all, ao_imminent, warning, available, monopoly"),
    limit: int = Query(30, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """
    Tracks annual BDC spending per public buyer against the 500,000 MAD Article 91
    statutory limit, flagging upcoming formal Marchés Publics (Appels d'Offres).
    """
    from src.core.redis_bus import get_cached_json, set_cached_json
    cache_key = f"bergag:radar:buyers:{year or ''}:{buyer or ''}:{keyword or ''}:{winner or ''}:{nature or ''}:{alert}:{limit}"
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, list):
            return cached

    radar = BuyerRadar(session)
    res = await radar.get_buyer_spending_velocity(
        year=year,
        buyer_keyword=buyer,
        title_keyword=keyword,
        winner_keyword=winner,
        nature=nature,
        alert_filter=alert,
        limit=limit,
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=120)
    return res

@router.get("/buyers/{buyer_name:path}")
async def get_buyer_dossier(
    buyer_name: str,
    year: Optional[int] = Query(None, description="Fiscal year (0 = all years, omit = current year)"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    title_hint: Optional[str] = Query(None, description="Tender title to resolve matching Art. 91 budget line"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Retrieves full Article 91 intelligence dossier for a public buyer:
    lignes budgétaires ranked by proximity to 500k MAD, supplier concentration,
    and every awarded BDC with exact price and winner.
    """
    radar = BuyerRadar(session)
    result = await radar.get_buyer_dossier(
        buyer_name=buyer_name,
        year=year,
        title_keyword=keyword,
        title_hint=title_hint,
    )
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"No award records found for buyer '{buyer_name}'")
    return result

@router.get("/seasonality")
async def get_seasonality_radar(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Returns monthly award volume distribution and Q4 budget acceleration metrics.
    """
    from src.core.redis_bus import get_cached_json, set_cached_json
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    if use_cache:
        cached = await get_cached_json("bergag:radar:seasonality")
        if isinstance(cached, dict) and "monthly_distribution" in cached:
            return cached

    radar = BuyerRadar(session)
    res = await radar.get_seasonality_radar()
    if use_cache:
        await set_cached_json("bergag:radar:seasonality", res, ttl_seconds=300)
    return res

