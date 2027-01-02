import asyncio
import hashlib
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Tuple
from fastapi import APIRouter, Depends, Query, HTTPException, Response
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


def _analytics_cache_enabled() -> bool:
    return (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))


def _norm_key_token(val: Optional[str]) -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    if len(raw) > 40 or ":" in raw:
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return re.sub(r"\s+", "_", raw)


def _attach_data_trust(
    payload: Dict[str, Any],
    *,
    endpoint: str,
    source_type: str = "all",
    date_basis: str = "award",
    filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Attaches a non-breaking additive `data_trust` block to dictionary analytics responses."""
    if not isinstance(payload, dict):
        return payload

    summary_kpis = payload.get("summary_kpis") if isinstance(payload.get("summary_kpis"), dict) else {}
    total_records = (
        payload.get("total_awards")
        or payload.get("total_contracts")
        or payload.get("total_recorded_wins")
        or summary_kpis.get("total_contracts")
        or payload.get("count")
        or 0
    )
    priced_count = (
        payload.get("published_amount_count")
        if payload.get("published_amount_count") is not None
        else payload.get("priced_count")
        if payload.get("priced_count") is not None
        else payload.get("priced_wins_count")
        if payload.get("priced_wins_count") is not None
        else payload.get("priced_awards")
        if payload.get("priced_awards") is not None
        else summary_kpis.get("priced_count")
    )
    estimated_count = (
        payload.get("estimated_amount_count")
        if payload.get("estimated_amount_count") is not None
        else summary_kpis.get("estimated_amount_count")
    )
    unpublished_count = (
        payload.get("unpublished_amount_count")
        if payload.get("unpublished_amount_count") is not None
        else payload.get("unpriced_count")
        if payload.get("unpriced_count") is not None
        else payload.get("unpriced_wins_count")
        if payload.get("unpriced_wins_count") is not None
        else summary_kpis.get("unpriced_count")
    )
    unknown_count = (
        payload.get("unknown_amount_count")
        if payload.get("unknown_amount_count") is not None
        else summary_kpis.get("unknown_amount_count")
    )

    priced_pct = payload.get("priced_ratio_pct")
    if priced_pct is None:
        priced_pct = payload.get("priced_pct")
    if priced_pct is None and isinstance(total_records, (int, float)) and total_records > 0 and isinstance(priced_count, (int, float)):
        priced_pct = round((float(priced_count) / float(total_records)) * 100.0, 1)

    last_ing = payload.get("last_ingested_at") or payload.get("data_as_of")
    payload["data_trust"] = {
        "schema_version": "1.0",
        "endpoint": endpoint,
        "source_type": (source_type or "all").strip().lower(),
        "date_basis": date_basis,
        "filters": {k: v for k, v in (filters or {}).items() if v not in (None, "", "all")},
        "data_as_of": last_ing,
        "last_ingested_at": last_ing,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "coverage": {
            "total_records": int(total_records or 0),
            "published_amount_count": int(priced_count) if isinstance(priced_count, (int, float)) else None,
            "estimated_amount_count": int(estimated_count) if isinstance(estimated_count, (int, float)) else None,
            "unpublished_amount_count": int(unpublished_count) if isinstance(unpublished_count, (int, float)) else None,
            "unknown_amount_count": int(unknown_count) if isinstance(unknown_count, (int, float)) else None,
            "priced_ratio_pct": float(priced_pct) if isinstance(priced_pct, (int, float)) else None,
            "estimated_total_mad": payload.get("estimated_total_mad") or summary_kpis.get("estimated_total_mad"),
        },
        "freshness": {
            "status": "unknown" if not last_ing else "fresh",
            "last_ingested_at": last_ing,
        },
        "quality": {
            "trust_score": payload.get("trust_score"),
            "findings_summary": payload.get("findings_summary"),
            "issues_count": len(payload.get("issues") or []) if isinstance(payload.get("issues"), list) else None,
            "default_metric": payload.get("default_metric"),
        },
        "methodology": {
            "priced_average_rule": "Moyennes calculées exclusivement sur les attributions à montant publié (> 0 MAD).",
            "estimation_separation_rule": "Les estimations MO (AoDetail.estimation_mad) ne sont jamais additionnées aux montants attribués.",
            "date_basis_rule": (
                "Date de publication de l'avis d'appel d'offres (Tender.published_at)."
                if date_basis == "publication"
                else "Date de publication de l'avis d'attribution (Award.published_at)."
            ),
        },
    }
    return payload

@router.get("/market-pulse")
async def get_market_pulse(
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Lightweight live market telemetry for the top navigation bar:
    active BDCs, active AOs, urgent (<24h) tenders, historical awards, and shared cache epochs.
    """
    global _MARKET_PULSE_CACHE
    from src.core.redis_bus import get_cache_epochs_snapshot, get_cached_json, set_cached_json

    use_cache = _analytics_cache_enabled()
    cur_epochs = await get_cache_epochs_snapshot() if use_cache else {"radar_epoch": "test", "feed_epoch": "test"}
    response.headers["X-Bergag-Radar-Epoch"] = cur_epochs["radar_epoch"]
    response.headers["X-Bergag-Feed-Epoch"] = cur_epochs["feed_epoch"]

    if (
        use_cache
        and _MARKET_PULSE_CACHE
        and (time.monotonic() - _MARKET_PULSE_CACHE[0]) < _MARKET_PULSE_TTL_SECONDS
        and _MARKET_PULSE_CACHE[1].get("radar_epoch") == cur_epochs["radar_epoch"]
        and _MARKET_PULSE_CACHE[1].get("feed_epoch") == cur_epochs["feed_epoch"]
    ):
        return _MARKET_PULSE_CACHE[1]

    async with _MARKET_PULSE_LOCK:
        if (
            use_cache
            and _MARKET_PULSE_CACHE
            and (time.monotonic() - _MARKET_PULSE_CACHE[0]) < _MARKET_PULSE_TTL_SECONDS
            and _MARKET_PULSE_CACHE[1].get("radar_epoch") == cur_epochs["radar_epoch"]
            and _MARKET_PULSE_CACHE[1].get("feed_epoch") == cur_epochs["feed_epoch"]
        ):
            return _MARKET_PULSE_CACHE[1]

        from datetime import datetime, timedelta, timezone
        from sqlalchemy import case, func, select
        from src.models.raw import RawIngestionLog
        from src.models.tender import Award, Tender

        if use_cache:
            redis_pulse = await get_cached_json("bergag:market_pulse")
            if isinstance(redis_pulse, dict) and "active_bdc" in redis_pulse:
                redis_pulse = {
                    **redis_pulse,
                    "radar_epoch": cur_epochs["radar_epoch"],
                    "feed_epoch": cur_epochs["feed_epoch"],
                }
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

            total_awards = 0
            try:
                bind = session.get_bind() if hasattr(session, "get_bind") else None
                if bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql":
                    from sqlalchemy import text
                    mv_total = (
                        await session.execute(text("SELECT total_awards FROM mv_awards_global_stats LIMIT 1"))
                    ).scalar()
                    if mv_total is not None:
                        total_awards = int(mv_total)
            except Exception:
                total_awards = 0
            if not total_awards:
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
            "radar_epoch": cur_epochs["radar_epoch"],
            "feed_epoch": cur_epochs["feed_epoch"],
        }
        if use_cache:
            _MARKET_PULSE_CACHE = (time.monotonic(), payload)
            await set_cached_json("bergag:market_pulse", payload, ttl_seconds=300)
        return payload


@router.get("/competitors")
async def get_top_competitors(
    response: Response,
    limit: int = Query(15, ge=1, le=100),
    offset: int = Query(0, ge=0),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    winner: Optional[str] = Query(None, description="Filter by winning supplier name"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    sort_by: str = Query("amount", description="Sort by: amount, wins, avg_amount, competition"),
    nature: Optional[str] = Query(None, description="Filter by procurement nature/section tag"),
    main_sector_only: bool = Query(False, description="Keep only suppliers whose overall dominant sector matches nature"),
    entity_mode: str = Query("all", description="Filter entities: companies (hide multi-member consortia), all, consortia"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """
    Returns top-performing suppliers based on historical award volume,
    total value (MAD TTC), and average pricing density.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    response.headers["X-Data-Trust-Scope"] = (source_type or "all").strip().lower()
    response.headers["X-Data-Trust-Date-Basis"] = "award"
    em_norm = (entity_mode or "all").strip().lower()
    if em_norm not in ("companies", "all", "consortia"):
        em_norm = "all"
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:comp:v7:{limit}:{offset}:{_norm_key_token(keyword)}:"
        f"{_norm_key_token(buyer)}:{_norm_key_token(winner)}:{year or ''}:{months or ''}:{sort_by}:{nature or ''}:{1 if main_sector_only else 0}:{em_norm}:{source_type}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("items"), list):
            response.headers["X-Total-Count"] = str(int(cached.get("total_count", len(cached["items"]))))
            return cached["items"]
        if isinstance(cached, list):
            response.headers["X-Total-Count"] = str(len(cached))
            return cached

    radar = CompetitorRadar(session)
    meta: Dict[str, Any] = {}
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
        main_sector_only=main_sector_only,
        entity_mode=em_norm,
        meta_out=meta,
    )
    total_cnt = int(meta.get("total_count", len(res)))
    response.headers["X-Total-Count"] = str(total_cnt)
    response.headers["X-Competitors-Period"] = str(year or (f"{months}m" if months else "all"))
    if year:
        response.headers["X-Competitors-Partial-Year"] = "1" if meta.get("is_partial_year") else "0"
    if use_cache:
        await set_cached_json(cache_key, {"items": res, "total_count": total_cnt}, ttl_seconds=21600)
    return res


@router.get("/sectors")
async def get_radar_sectors() -> List[Dict[str, str]]:
    """Returns canonical procurement sector pills synced between Radar backend & UI."""
    from src.engine.competitor_radar import get_radar_sector_tags

    return get_radar_sector_tags()


@router.get("/sector-overview")
async def get_sector_market_overview(
    response: Response,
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
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:sectors:v3:{_norm_key_token(keyword)}:"
        f"{_norm_key_token(buyer)}:{_norm_key_token(winner)}:{year or ''}:{months or ''}:{source_type}"
    )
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
    res = _attach_data_trust(
        res,
        endpoint="/api/analytics/sector-overview",
        source_type=source_type,
        date_basis="award",
        filters={"keyword": keyword, "buyer": buyer, "winner": winner, "year": year, "months": months},
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=21600)
    return res


@router.get("/ao-awards")
async def get_ao_awards_radar(
    response: Response,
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
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:ao-awards:v1:{_norm_key_token(keyword)}:"
        f"{_norm_key_token(buyer)}:{_norm_key_token(winner)}:{year or ''}:{months or ''}:{nature or ''}:{limit}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "items" in cached:
            return cached

    radar = CompetitorRadar(session)
    res = await radar.get_ao_awards(
        title_keyword=keyword,
        buyer_keyword=buyer,
        winner_keyword=winner,
        year=year,
        months=months,
        nature=nature,
        limit=limit,
    )
    res = _attach_data_trust(
        res,
        endpoint="/api/analytics/ao-awards",
        source_type="ao",
        date_basis="award",
        filters={"keyword": keyword, "buyer": buyer, "winner": winner, "year": year, "months": months, "nature": nature},
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=21600)
    return res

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

@router.get("/data-quality")
async def get_radar_data_quality(
    response: Response,
    source_type: str = Query("bdc", description="Scope: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Trust indicators behind every Radar number: classification coverage, priced share,
    named-winner share, merged company name variants, and the top unclassified titles to tune YAML keywords.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = f"bergag:radar:e:{radar_epoch}:data-quality:v3:{source_type}"
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "trust_score" in cached:
            return cached
    res = await CompetitorRadar(session).get_data_quality(source_type=source_type)
    res = _attach_data_trust(
        res,
        endpoint="/api/analytics/data-quality",
        source_type=source_type,
        date_basis="award",
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=21600)
    return res


@router.get("/competitors-compare")
async def compare_competitors(
    winner_a: str = Query(..., min_length=2, description="Primary competitor name"),
    winner_b: str = Query(..., min_length=2, description="Rival competitor name"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    nature: Optional[str] = Query(None, description="Filter by business sector / nature"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Head-to-head comparison between two winning contractors for Before-Sales analysis.
    """
    radar = CompetitorRadar(session)
    norm_nature = None if (not nature or nature.strip().lower() == "all") else nature.strip()
    prof_a = await radar.get_competitor_profile(
        winner_a,
        year=year,
        months=months,
        nature=norm_nature,
        source_type=source_type,
    )
    prof_b = await radar.get_competitor_profile(
        winner_b,
        year=year,
        months=months,
        nature=norm_nature,
        source_type=source_type,
    )
    if not prof_a.get("found"):
        raise HTTPException(status_code=404, detail=f"No award records found for '{winner_a}'")
    if not prof_b.get("found"):
        raise HTTPException(status_code=404, detail=f"No award records found for '{winner_b}'")

    def _compact_profile(p: Dict[str, Any]) -> Dict[str, Any]:
        corridor = p.get("price_corridor") or {}
        comp_prof = p.get("competition_profile") or {}
        trend = p.get("yearly_trend") or {}
        natures = p.get("nature_breakdown") or []
        dom_nature = p.get("dominant_nature") or (natures[0].get("nature", "") if natures else "")
        return {
            "winner_name": p.get("winner_name"),
            "total_wins": p.get("total_recorded_wins", 0),
            "priced_wins": p.get("priced_count", 0),
            "total_volume_mad": p.get("total_awarded_mad", 0.0),
            "avg_ticket_mad": p.get("avg_amount_mad", 0.0),
            "median_mad": corridor.get("median_mad", 0.0),
            "avg_devis": comp_prof.get("avg_devis_count", 0.0),
            "bdc_count": (p.get("bdc_summary") or {}).get("count", 0),
            "ao_count": (p.get("ao_summary") or {}).get("count", 0),
            "unique_buyers": p.get("unique_buyers_count", 0),
            "dominant_nature": dom_nature,
            "nature_tags": natures,
            "momentum": trend.get("momentum", "stable"),
            "yoy_delta_pct": trend.get("yoy_delta_pct"),
            "price_compression_pct": p.get("price_compression_pct"),
            "top_buyers": (p.get("top_client_buyers_detail") or [])[:5],
        }

    comp_a = _compact_profile(prof_a)
    comp_b = _compact_profile(prof_b)

    buyers_a = {
        str(b.get("buyer_name", "")).strip(): b
        for b in (prof_a.get("top_client_buyers_detail") or [])
        if b.get("buyer_name")
    }
    buyers_b = {
        str(b.get("buyer_name", "")).strip(): b
        for b in (prof_b.get("top_client_buyers_detail") or [])
        if b.get("buyer_name")
    }
    shared_buyer_names = sorted(set(buyers_a.keys()) & set(buyers_b.keys()))
    shared_buyers = [
        {
            "buyer": b_name,
            "a_wins": buyers_a[b_name].get("wins_count", 0),
            "a_volume_mad": buyers_a[b_name].get("total_mad", 0.0),
            "b_wins": buyers_b[b_name].get("wins_count", 0),
            "b_volume_mad": buyers_b[b_name].get("total_mad", 0.0),
        }
        for b_name in shared_buyer_names
    ]

    tags_a = {str(t.get("nature", "")).strip() for t in (prof_a.get("nature_breakdown") or []) if t.get("nature")}
    tags_b = {str(t.get("nature", "")).strip() for t in (prof_b.get("nature_breakdown") or []) if t.get("nature")}
    shared_sectors = sorted(tags_a & tags_b)

    med_a = comp_a["median_mad"] or comp_a["avg_ticket_mad"] or 0.0
    med_b = comp_b["median_mad"] or comp_b["avg_ticket_mad"] or 0.0
    median_gap_pct = round(((med_b - med_a) / med_a) * 100, 1) if med_a > 0 and med_b > 0 else None

    return {
        "winner_a": comp_a,
        "winner_b": comp_b,
        "shared_buyers": shared_buyers,
        "shared_sectors": shared_sectors,
        "median_gap_pct": median_gap_pct,
        "scope_nature": norm_nature or "all",
        "source_type": source_type,
    }


@router.get("/competitors/{winner_name:path}")
async def get_competitor_profile(
    winner_name: str,
    response: Response,
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    nature: Optional[str] = Query(None, description="Filter by business sector / nature"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Retrieves full intelligence dossier for a specific winning contractor.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    norm_nature = None if (not nature or nature.strip().lower() == "all") else nature.strip()
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:comp360:{_norm_key_token(winner_name.lower())}:"
        f"{year or ''}:{months or ''}:{_norm_key_token(keyword)}:{_norm_key_token(buyer)}:{norm_nature or ''}:{source_type}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and cached.get("found"):
            return cached

    radar = CompetitorRadar(session)
    result = await radar.get_competitor_profile(
        winner_name,
        year=year,
        months=months,
        title_keyword=keyword,
        buyer_keyword=buyer,
        nature=norm_nature,
        source_type=source_type,
    )
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"No award records found for '{winner_name}'")

    # Enrich price benchmark against the competitor's dominant (or filtered) sector without failing mocked tests
    natures_list = result.get("nature_breakdown") or []
    dominant_nat = result.get("dominant_nature") or (natures_list[0].get("nature") if natures_list else None)
    target_sector = norm_nature or dominant_nat
    if target_sector and target_sector != "Autre":
        try:
            overview = None
            if use_cache:
                ov_key = f"bergag:radar:e:{radar_epoch}:sectors:v3::::::{source_type}"
                overview = await get_cached_json(ov_key)
                if not isinstance(overview, dict):
                    overview = await get_cached_json(f"bergag:radar:e:{radar_epoch}:sectors:v3::::::all")
            if not isinstance(overview, dict) and use_cache:
                overview = await radar.get_sector_market_overview(source_type=source_type)
            if isinstance(overview, dict):
                sectors_list = overview.get("sectors") or []
                match_sec = next((s for s in sectors_list if s.get("nature") == target_sector), None)
                if match_sec and (match_sec.get("avg_ticket_mad") or 0) > 0:
                    sec_avg = float(match_sec["avg_ticket_mad"])
                    comp_med = float((result.get("price_corridor") or {}).get("median_mad") or result.get("avg_amount_mad") or 0.0)
                    delta_pct = round(((comp_med - sec_avg) / sec_avg) * 100, 1) if comp_med > 0 else None
                    result["sector_benchmark"] = {
                        "sector": target_sector,
                        "sector_avg_ticket_mad": round(sec_avg, 2),
                        "sector_avg_devis": match_sec.get("avg_devis", 0.0),
                        "competitor_median_mad": round(comp_med, 2),
                        "delta_vs_market_pct": delta_pct,
                        "positioning": (
                            "agressif" if delta_pct is not None and delta_pct <= -10
                            else "premium" if delta_pct is not None and delta_pct >= 10
                            else "marche"
                        ),
                    }
        except Exception:
            pass

    payload = _attach_data_trust(
        result,
        endpoint="/api/analytics/competitors/{winner_name}",
        source_type=source_type,
        date_basis="award",
        filters={"year": year, "months": months, "keyword": keyword, "buyer": buyer, "nature": norm_nature},
    )
    if use_cache:
        await set_cached_json(cache_key, payload, ttl_seconds=21600)
    return payload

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
    response: Response,
    year: Optional[int] = Query(None, description="Fiscal year (defaults to current year for BDC Art. 91; all years for AO)"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    buyer: Optional[str] = Query(None, description="Filter by buyer name or city"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    winner: Optional[str] = Query(None, description="Filter by winning supplier name"),
    nature: Optional[str] = Query(None, description="Filter by procurement nature/section tag"),
    main_sector_only: bool = Query(False, description="Keep only buyers whose overall dominant sector matches nature"),
    sort_by: str = Query("amount", description="Sort by: amount, wins, avg_amount"),
    alert: str = Query("all", description="Alert filter: all, ao_imminent, warning, available, monopoly, priced, open_ao"),
    source_type: str = Query("bdc", description="Contract scope: bdc, ao, all"),
    limit: int = Query(30, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """
    Tracks annual BDC spending per public buyer against the 500,000 MAD Article 91
    statutory limit, or ranks AO public buyers by contract count & volume when `source_type='ao'`.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    response.headers["X-Data-Trust-Scope"] = (source_type or "bdc").strip().lower()
    response.headers["X-Data-Trust-Date-Basis"] = "award"
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:buyers:v6:{year or ''}:{months or ''}:{_norm_key_token(buyer)}:"
        f"{_norm_key_token(keyword)}:{_norm_key_token(winner)}:{nature or ''}:{1 if main_sector_only else 0}:{sort_by}:{alert}:{limit}:{source_type}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("items"), list):
            response.headers["X-Total-Count"] = str(int(cached.get("total_count", len(cached["items"]))))
            return cached["items"]
        if isinstance(cached, list):
            response.headers["X-Total-Count"] = str(len(cached))
            return cached

    radar = BuyerRadar(session)
    meta_b: Dict[str, Any] = {}
    res = await radar.get_buyer_spending_velocity(
        year=year,
        months=months,
        buyer_keyword=buyer,
        title_keyword=keyword,
        winner_keyword=winner,
        nature=nature,
        alert_filter=alert,
        limit=limit,
        source_type=source_type,
        sort_by=sort_by,
        main_sector_only=main_sector_only,
        meta_out=meta_b,
    )
    total_b = int(meta_b.get("total_count", len(res)))
    response.headers["X-Total-Count"] = str(total_b)
    if use_cache:
        await set_cached_json(cache_key, {"items": res, "total_count": total_b}, ttl_seconds=21600)
    return res


@router.get("/buyers/search")
async def search_public_buyers(
    q: str = Query(..., min_length=2, description="Search query for public buyer name"),
    limit: int = Query(8, ge=1, le=20),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """Fast autocomplete search across public buyers (BDC + AO, all years)."""
    return await BuyerRadar(session).search_buyers(query=q, limit=limit)


@router.get("/active-buyers")
async def get_active_target_buyers(
    response: Response,
    source_type: str = Query("all", description="Active consultation scope: all, bdc, ao"),
    nature: Optional[str] = Query(None, description="Filter by procurement sector / nature"),
    keyword: Optional[str] = Query(None, description="Filter active consultation title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer name"),
    limit: int = Query(5, ge=1, le=20),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """Returns Top public buyers with active open BDC/AO consultations right now."""
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:active-buyers:v1:{source_type}:"
        f"{nature or ''}:{_norm_key_token(keyword)}:{_norm_key_token(buyer)}:{limit}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, list):
            return cached

    res = await BuyerRadar(session).get_active_target_buyers(
        source_type=source_type,
        nature=nature,
        title_keyword=keyword,
        buyer_keyword=buyer,
        limit=limit,
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=900)
    return res


@router.get("/buyers/{buyer_name:path}")
async def get_buyer_dossier(
    buyer_name: str,
    response: Response,
    year: Optional[int] = Query(None, description="Fiscal year (0 = all years, omit = current year)"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    title_hint: Optional[str] = Query(None, description="Tender title to resolve matching Art. 91 budget line"),
    prestation_type: Optional[str] = Query(None, description="Official portal prestation_type to resolve exact Annexe 4 Art. 91 line"),
    main_category: Optional[str] = Query(None, description="Tender macro category (Fournitures/Services/Travaux) to aid Annexe 4 matching"),
    source_type: str = Query("all", description="Contract scope: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Retrieves full Before-Sales & Article 91 intelligence dossier for a public buyer,
    optionally scoped to BDC only ('bdc'), AO only ('ao'), or consolidated ('all').
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:buyer360:{_norm_key_token(buyer_name.lower())}:"
        f"{year if year is not None else ''}:{_norm_key_token(keyword)}:{_norm_key_token(title_hint)}:"
        f"{_norm_key_token(prestation_type)}:{_norm_key_token(main_category)}:{source_type}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and cached.get("found"):
            return cached

    radar = BuyerRadar(session)
    result = await radar.get_buyer_dossier(
        buyer_name=buyer_name,
        year=year,
        title_keyword=keyword,
        title_hint=title_hint,
        source_type=source_type,
        prestation_type=prestation_type,
        main_category=main_category,
    )
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"No award records found for buyer '{buyer_name}'")
    payload = _attach_data_trust(
        result,
        endpoint="/api/analytics/buyers/{buyer_name}",
        source_type=source_type,
        date_basis="award",
        filters={"year": year, "keyword": keyword},
    )
    if use_cache:
        await set_cached_json(cache_key, payload, ttl_seconds=21600)
    return payload


@router.get("/seasonality")
async def get_seasonality_radar(
    response: Response,
    nature: Optional[str] = Query(None, description="Filter seasonality by business sector / nature"),
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    winner: Optional[str] = Query(None, description="Filter by winning company"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    date_basis: str = Query("award", description="Date basis: award (Award.published_at) or publication (Tender.published_at)"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Returns monthly award/tender volume distribution, competition intensity (avg devis),
    normalized daily coverage, and Q4 acceleration metrics.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    norm_nature = None if (not nature or nature.strip().lower() == "all") else nature.strip()
    norm_basis = "publication" if (date_basis or "").strip().lower() in ("publication", "tender", "tender_published_at", "pub") else "award"
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:seasonality:v4:{norm_nature or ''}:{_norm_key_token(keyword)}:"
        f"{_norm_key_token(buyer)}:{_norm_key_token(winner)}:{year or ''}:{months or ''}:{source_type}:{norm_basis}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "monthly_distribution" in cached:
            return cached

    radar = BuyerRadar(session)
    res = await radar.get_seasonality_radar(
        nature=norm_nature,
        title_keyword=keyword,
        buyer_keyword=buyer,
        winner_keyword=winner,
        year=year,
        months=months,
        source_type=source_type,
        date_basis=norm_basis,
    )
    res = _attach_data_trust(
        res,
        endpoint="/api/analytics/seasonality",
        source_type=source_type,
        date_basis=norm_basis,
        filters={"nature": norm_nature, "keyword": keyword, "buyer": buyer, "winner": winner, "year": year, "months": months},
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=21600)
    return res


@router.get("/bdc-timing")
async def get_bdc_timing_analytics(
    response: Response,
    profile_slug: Optional[str] = Query(None, description="Canonical sector profile_slug or 'all'"),
    verified_only: bool = Query(True, description="Filter to published_at_verified=true (recommended)"),
    wom: Optional[int] = Query(None, ge=1, le=5, description="Week of month (1..5)"),
    category: Optional[str] = Query(None, description="Fournitures | Services | Travaux | all"),
    size_bucket: Optional[str] = Query(None, description="1-2 | 3-5 | 6-15 | 16+ | all"),
    date_from: Optional[str] = Query(None, description="Start date YYYY-MM-DD (Africa/Casablanca)"),
    date_to: Optional[str] = Query(None, description="End date YYYY-MM-DD (Africa/Casablanca)"),
    deposit_filter: str = Query("all", description="all | deposit | no_deposit | trap_4h"),
    bank_open: str = Query("08:30", description="Bank opening HH:MM (Africa/Casablanca)"),
    bank_close: str = Query("16:30", description="Bank closing HH:MM (Africa/Casablanca)"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """BDC-only publication timing, Caution Legal Review & Banking Accessibility Intelligence."""
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.bdc_timing_analytics import compute_bdc_timing_analytics

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    tid = str(user.tenant_id)
    suffix = (
        f"v6:{tid}:"
        f"{_norm_key_token(profile_slug)}:{int(bool(verified_only))}:{wom or ''}:"
        f"{_norm_key_token(category)}:{_norm_key_token(size_bucket)}:"
        f"{_norm_key_token(date_from)}:{_norm_key_token(date_to)}:{_norm_key_token(deposit_filter)}:"
        f"{_norm_key_token(bank_open)}:{_norm_key_token(bank_close)}"
    )
    cache_key = f"bergag:radar:e:{radar_epoch}:bdc-timing:{suffix}"
    swr_key = f"bergag:radar:bdc-timing-swr:{suffix}"
    if use_cache:
        cached = await get_cached_json(cache_key)
        fta = cached.get("friday_trap_audit") if isinstance(cached, dict) else None
        if isinstance(fta, dict) and fta.get("scope") == "BDC_ONLY" and "enforcement_breakdown" in fta:
            response.headers["X-Bergag-Cache"] = "hit"
            return cached
        # Stale-While-Revalidate: serve last snapshot instantly on epoch bump & refresh asynchronously
        stale = await get_cached_json(swr_key)
        sfta = stale.get("friday_trap_audit") if isinstance(stale, dict) else None
        if isinstance(sfta, dict) and sfta.get("scope") == "BDC_ONLY" and "enforcement_breakdown" in sfta:
            import asyncio
            from src.core.redis_bus import get_redis_client
            from src.database.session import async_session_factory

            should_refresh = True
            r_swr = await get_redis_client()
            if r_swr is not None:
                try:
                    should_refresh = bool(await r_swr.set(f"{swr_key}:lock", "1", nx=True, ex=60))
                except Exception:
                    should_refresh = True
                finally:
                    await r_swr.aclose()

            if should_refresh:
                async def _bg_refresh() -> None:
                    try:
                        async with async_session_factory() as bg_sess:
                            fresh = await compute_bdc_timing_analytics(
                                bg_sess,
                                tenant_id=tid,
                                profile_slug=profile_slug,
                                verified_only=verified_only,
                                wom=wom,
                                category=category,
                                size_bucket=size_bucket,
                                date_from=date_from,
                                date_to=date_to,
                                deposit_filter=deposit_filter,
                                bank_open=bank_open,
                                bank_close=bank_close,
                            )
                        await set_cached_json(cache_key, fresh, ttl_seconds=900)
                        await set_cached_json(swr_key, fresh, ttl_seconds=86400)
                    except Exception:
                        pass

                asyncio.create_task(_bg_refresh())
            response.headers["X-Bergag-Cache"] = "stale-revalidate"
            return stale

    res = await compute_bdc_timing_analytics(
        session,
        tenant_id=tid,
        profile_slug=profile_slug,
        verified_only=verified_only,
        wom=wom,
        category=category,
        size_bucket=size_bucket,
        date_from=date_from,
        date_to=date_to,
        deposit_filter=deposit_filter,
        bank_open=bank_open,
        bank_close=bank_close,
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=900)
        await set_cached_json(swr_key, res, ttl_seconds=86400)
    response.headers["X-Bergag-Cache"] = "miss"
    return res


@router.get("/seasonality-by-sector")
async def get_seasonality_by_sector(
    response: Response,
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    buyer: Optional[str] = Query(None, description="Filter by public buyer or city"),
    winner: Optional[str] = Query(None, description="Filter by winning company"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    source_type: str = Query("bdc", description="Filter by contract type: all, ao, bdc"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Cross-sector seasonality matrix comparing monthly spend shares, peak months,
    sweet-spot windows (high volume / low devis), and Q4 acceleration across business types.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:seasonality-matrix:v3:{_norm_key_token(keyword)}:{_norm_key_token(buyer)}:"
        f"{_norm_key_token(winner)}:{year or ''}:{months or ''}:{source_type}"
    )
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
    res = _attach_data_trust(
        res,
        endpoint="/api/analytics/seasonality-by-sector",
        source_type=source_type,
        date_basis="award",
        filters={"keyword": keyword, "buyer": buyer, "winner": winner, "year": year, "months": months},
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=21600)
    return res


@router.get("/segmentation")
async def get_radar_segmentation(
    response: Response,
    keyword: Optional[str] = Query(None, description="Filter by title keyword"),
    nature: Optional[str] = Query(None, description="Filter by procurement nature/sector"),
    year: Optional[int] = Query(None, description="Filter by award year"),
    months: Optional[int] = Query(None, ge=1, le=60, description="Filter by last N months"),
    source_type: str = Query("all", description="Filter by contract type: all, ao, bdc"),
    limit: int = Query(500, ge=50, le=5000, description="Max entity rows returned per list"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Before-Sales Segmentation & Procurement Integrity Dashboard:
    - Company behavioral segments (aggressiveness, captivity, AO specialization) & core price zones
    - Public Buyer segments (captive, Art. 91 imminent, open competitive, high-volume AO) & price zones
    - Objective integrity & anomaly signals (Art. 91 splitting, near-ceiling clusters, 1-devis locks, extreme AO discounts, high infructueux)
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.radar_segmentation import RadarSegmentationEngine

    use_cache = _analytics_cache_enabled()
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:segmentation:v3:{_norm_key_token(keyword)}:{nature or ''}:"
        f"{year or ''}:{months or ''}:{source_type}:{limit}"
    )
    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "company_segments" in cached:
            return cached

    res = await RadarSegmentationEngine(session).get_segmentation_dashboard(
        source_type=source_type,
        nature=nature,
        year=year,
        months=months,
        keyword=keyword,
        limit_per_list=limit,
    )
    res = _attach_data_trust(
        res,
        endpoint="/api/analytics/segmentation",
        source_type=source_type,
        date_basis="award",
        filters={"keyword": keyword, "nature": nature, "year": year, "months": months},
    )
    if use_cache:
        await set_cached_json(cache_key, res, ttl_seconds=21600)
    return res


async def prewarm_radar_analytics_caches(
    session: AsyncSession,
    *,
    source_types: Tuple[str, ...] = ("bdc", "ao"),
    prewarm_dossiers: bool = True,
    prewarm_segmentation: bool = True,
) -> int:
    """Pre-warms default Radar analytics Redis keys on startup/post-ingestion for instant entry."""
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.radar_segmentation import RadarSegmentationEngine

    warmed = 0
    radar_epoch = await get_radar_cache_epoch()
    comp_radar = CompetitorRadar(session)
    buyer_radar = BuyerRadar(session)

    async def _warm_slot(cache_key: str, expected_type: type, ttl: int, loader) -> Optional[Any]:
        nonlocal warmed
        try:
            existing = await get_cached_json(cache_key)
            if isinstance(existing, expected_type):
                return existing
            payload = await loader()
            await set_cached_json(cache_key, payload, ttl_seconds=ttl)
            warmed += 1
            return payload
        except Exception:
            return None

    from datetime import datetime, timezone
    raw_year = datetime.now(timezone.utc).year
    cur_year = 2026 if raw_year == 2027 else raw_year
    for raw_st in source_types:
        st = "ao" if str(raw_st).lower() == "ao" else "bdc"
        comp_key = f"bergag:radar:e:{radar_epoch}:comp:v6:30:0::::{cur_year}::amount::0:{st}"
        buyers_key = f"bergag:radar:e:{radar_epoch}:buyers:v6:{cur_year}::::::0:amount:all:30:{st}"
        slots = [
            (
                comp_key,
                list,
                21600,
                lambda s=st, cy=cur_year: comp_radar.get_top_competitors(limit=30, offset=0, year=cy, sort_by="amount", source_type=s),
                None,
            ),
            (
                buyers_key,
                list,
                21600,
                lambda s=st, cy=cur_year: buyer_radar.get_buyer_spending_velocity(year=cy, alert_filter="all", limit=30, source_type=s),
                None,
            ),
            (
                f"bergag:radar:e:{radar_epoch}:sectors:v3::::::{st}",
                dict,
                21600,
                lambda s=st: comp_radar.get_sector_market_overview(source_type=s),
                "/api/analytics/sector-overview",
            ),
            (
                f"bergag:radar:e:{radar_epoch}:seasonality:v4::::::{st}:award",
                dict,
                21600,
                lambda s=st: buyer_radar.get_seasonality_radar(source_type=s, date_basis="award"),
                "/api/analytics/seasonality",
            ),
            (
                f"bergag:radar:e:{radar_epoch}:active-buyers:v1:{st}::::5",
                list,
                900,
                lambda s=st: buyer_radar.get_active_target_buyers(source_type=s, limit=5),
                None,
            ),
            (
                f"bergag:radar:e:{radar_epoch}:data-quality:v3:{st}",
                dict,
                21600,
                lambda s=st: comp_radar.get_data_quality(source_type=s),
                "/api/analytics/data-quality",
            ),
        ]
        if st == "ao":
            slots.append((
                f"bergag:radar:e:{radar_epoch}:ao-awards:v1:::::::50",
                dict,
                21600,
                lambda: comp_radar.get_ao_awards(limit=50),
                "/api/analytics/ao-awards",
            ))

        results_by_key: Dict[str, Any] = {}
        for ck, exp_type, ttl, loader, trust_ep in slots:
            async def _wrapped(ld=loader, ep=trust_ep, s=st):
                res = await ld()
                if ep and isinstance(res, dict):
                    filters_arg = {"keyword": None, "buyer": None, "winner": None, "year": None, "months": None}
                    if ep == "/api/analytics/seasonality":
                        filters_arg = {"nature": None, **filters_arg}
                        return _attach_data_trust(res, endpoint=ep, source_type=s, date_basis="award", filters=filters_arg)
                    if ep in ("/api/analytics/data-quality", "/api/analytics/ao-awards"):
                        return _attach_data_trust(res, endpoint=ep, source_type=s, date_basis="award")
                    return _attach_data_trust(res, endpoint=ep, source_type=s, date_basis="award", filters=filters_arg)
                return res

            results_by_key[ck] = await _warm_slot(ck, exp_type, ttl, _wrapped)

        # Warm Top 2 competitors & Top 2 buyers 360° dossiers for instant drilldown
        if prewarm_dossiers:
            top_comps = results_by_key.get(comp_key)
            if isinstance(top_comps, list):
                for row in top_comps[:2]:
                    wname = str((row or {}).get("winner_name") or "").strip()
                    if not wname:
                        continue
                    dk = f"bergag:radar:e:{radar_epoch}:comp360:{_norm_key_token(wname.lower())}::::::{st}"
                    async def _load_comp(w=wname, s=st):
                        prof = await comp_radar.get_competitor_profile(w, source_type=s)
                        if isinstance(prof, dict) and prof.get("found"):
                            return _attach_data_trust(
                                prof,
                                endpoint="/api/analytics/competitors/{winner_name}",
                                source_type=s,
                                date_basis="award",
                            )
                        return {}
                    await _warm_slot(dk, dict, 21600, _load_comp)

            top_buyers = results_by_key.get(buyers_key)
            if isinstance(top_buyers, list):
                for row in top_buyers[:2]:
                    bname = str((row or {}).get("buyer_name") or "").strip()
                    if not bname:
                        continue
                    bk = f"bergag:radar:e:{radar_epoch}:buyer360:{_norm_key_token(bname.lower())}::::{st}"
                    async def _load_buyer(b=bname, s=st):
                        dos = await buyer_radar.get_buyer_dossier(buyer_name=b, source_type=s)
                        if isinstance(dos, dict) and dos.get("found"):
                            return _attach_data_trust(
                                dos,
                                endpoint="/api/analytics/buyers/{buyer_name}",
                                source_type=s,
                                date_basis="award",
                            )
                        return {}
                    await _warm_slot(bk, dict, 21600, _load_buyer)

    if prewarm_segmentation:
        for seg_st in source_types:
            s_norm = "ao" if str(seg_st).lower() == "ao" else "bdc"
            seg_key = f"bergag:radar:e:{radar_epoch}:segmentation:v3:::::{s_norm}:500"
            async def _load_seg(s=s_norm):
                seg = await RadarSegmentationEngine(session).get_segmentation_dashboard(source_type=s, limit_per_list=500)
                return _attach_data_trust(seg, endpoint="/api/analytics/segmentation", source_type=s, date_basis="award")
            await _warm_slot(seg_key, dict, 21600, _load_seg)

    return warmed


