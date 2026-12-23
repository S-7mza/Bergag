"""API routes for Radar Tab 1 (« Où jouer ? »)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.engine.radar_opportunities import (
    _build_profile_domain_matcher,
    _is_niche_domain_aligned,
    _resolve_niche_identity,
    get_annexe4_segment_catalog,
    get_radar_opportunities,
    normalize_buyer_region,
)
from src.engine.competitor_radar import classify_award_sector, sector_catalog_version
from src.models.profile import CompanyProfile, ProfileAlertSubscription, ProfileMatch, UserTenderAction
from src.models.radar import RadarNicheStat
from src.models.tender import AoDetail, Buyer, Tender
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
_ACTIVE_OFFERS_DETAIL_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_ACTIVE_OFFERS_LOCKS: Dict[str, asyncio.Lock] = {}
_OPP_ROUTE_LOCKS: Dict[str, asyncio.Lock] = {}
_OPP_BG_REBUILD_TASKS: Dict[str, asyncio.Task] = {}
_OPP_BG_SEMAPHORE = asyncio.Semaphore(1)


def _build_opp_cache_keys(
    *,
    radar_epoch: str,
    tenant_id: Any,
    resolved_pid: str,
    source_type: str,
    mode: str,
    year: Optional[int],
    window: int,
    level: str,
    scope: str,
    cat_ver: str,
    ignored_count: int,
    margin_pct: Optional[float] = None,
    hours_per_bid: Optional[float] = None,
    hourly_cost_mad: Optional[float] = None,
) -> Tuple[str, str]:
    """Single source of truth for epoch-keyed and durable last_good Radar Opportunities Redis keys."""
    m = margin_pct if margin_pct is not None else "d"
    h = hours_per_bid if hours_per_bid is not None else "d"
    hc = hourly_cost_mad if hourly_cost_mad is not None else "d"
    y = year or "d"
    cache_key = (
        f"bergag:radar:e:{radar_epoch}:opp:v3:{tenant_id}:{resolved_pid}:{source_type}:{mode}:{y}:{window}:{level}:{scope}:"
        f"{m}:{h}:{hc}:{cat_ver}:{ignored_count}"
    )
    last_good_key = (
        f"bergag:radar:last_good:opp:v1:{tenant_id}:{resolved_pid}:{source_type}:{mode}:{y}:{window}:{level}:{scope}:"
        f"{m}:{h}:{hc}:{cat_ver}"
    )
    return cache_key, last_good_key


def clear_radar_opportunities_route_cache() -> None:
    """Clears in-process active-offers snapshot cache when ingestion or mappings update."""
    _ACTIVE_OFFERS_CACHE.clear()
    _ACTIVE_OFFERS_DETAIL_CACHE.clear()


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


async def _fetch_active_offers_detail_for_radar(
    session: AsyncSession,
    *,
    source_type: str,
    level: str,
    tenant_id: Any,
    profile_id: str,
    use_cache: Optional[bool] = None,
) -> Dict[str, Any]:
    """Loads currently open BDC or AO tenders with profile relevance & pipeline flags, grouped by niche."""
    from collections import defaultdict
    from datetime import datetime, timezone
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.core.tenant_context import parse_tenant_uuid

    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    lvl = level if level in ("sector", "segment", "category", "region") else "segment"
    pid_clean = (profile_id or "all").strip() or "all"
    cache_enabled = (not os.environ.get("PYTEST_CURRENT_TEST") or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))) if use_cache is None else bool(use_cache)
    cat_ver = sector_catalog_version()
    epoch = await get_radar_cache_epoch() if cache_enabled else "test"
    tid_uuid = parse_tenant_uuid(tenant_id)
    mem_key = f"actdet:{st_clean}:{lvl}:{tid_uuid}:{pid_clean}:{cat_ver}:{epoch}"
    redis_key = f"bergag:radar:e:{epoch}:active_detail:v1:{st_clean}:{lvl}:{tid_uuid}:{pid_clean}:{cat_ver}"

    if cache_enabled:
        cached = _ACTIVE_OFFERS_DETAIL_CACHE.get(mem_key)
        if cached and (time.monotonic() - cached[0]) < 120.0:
            return cached[1]
        r_cached = await get_cached_json(redis_key)
        if isinstance(r_cached, dict) and isinstance(r_cached.get("summary_by_niche"), dict):
            _ACTIVE_OFFERS_DETAIL_CACHE[mem_key] = (time.monotonic(), r_cached)
            return r_cached

    lock = _ACTIVE_OFFERS_LOCKS.setdefault(mem_key, asyncio.Lock())
    async with lock:
        if cache_enabled:
            cached = _ACTIVE_OFFERS_DETAIL_CACHE.get(mem_key)
            if cached and (time.monotonic() - cached[0]) < 120.0:
                return cached[1]
            r_cached = await get_cached_json(redis_key)
            if isinstance(r_cached, dict) and isinstance(r_cached.get("summary_by_niche"), dict):
                _ACTIVE_OFFERS_DETAIL_CACHE[mem_key] = (time.monotonic(), r_cached)
                return r_cached

    now = datetime.now(timezone.utc)
    stmt = (
        select(
            Tender.portal_id,
            Tender.source_type,
            Tender.reference,
            Tender.title,
            Tender.main_category,
            Tender.prestation_type,
            Tender.normalized_region,
            Tender.normalized_city,
            Tender.execution_location,
            Tender.published_at,
            Tender.deadline_at,
            Tender.line_item_count,
            Tender.attachment_available,
            Buyer.official_name.label("buyer_name"),
            AoDetail.estimation_mad,
            AoDetail.caution_provisoire_mad,
            AoDetail.procedure_type,
            AoDetail.visite_obligatoire,
            AoDetail.portal_detail_url,
        )
        .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
        .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
        .where(
            Tender.status == "active",
            Tender.source_type == st_clean,
            Tender.deadline_at >= now,
        )
        .order_by(Tender.deadline_at.asc())
    )
    rows = (await session.execute(stmt)).all()

    portal_ids: List[int] = []
    for r in rows:
        pid_val = getattr(r, "portal_id", None)
        if pid_val is not None:
            portal_ids.append(int(pid_val))

    scores_map: Dict[int, Tuple[float, str]] = {}
    if portal_ids and pid_clean not in ("all", "*"):
        try:
            cp_id = (
                await session.execute(
                    select(CompanyProfile.id).where(
                        CompanyProfile.tenant_id == tid_uuid,
                        or_(
                            CompanyProfile.profile_slug == pid_clean,
                            CompanyProfile.profile_name == pid_clean,
                        ),
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if cp_id is not None:
                pm_rows = (
                    await session.execute(
                        select(
                            ProfileMatch.tender_id,
                            ProfileMatch.overall_score,
                            ProfileMatch.decision_recommendation,
                        ).where(
                            ProfileMatch.tenant_id == tid_uuid,
                            ProfileMatch.profile_id == cp_id,
                            ProfileMatch.tender_id.in_(portal_ids),
                        )
                    )
                ).all()
                for tid_val, sc_val, dec_val in pm_rows:
                    scores_map[int(tid_val)] = (float(sc_val or 0.0), str(dec_val or "CONSIDER"))
        except Exception:
            pass

    pipeline_map: Dict[int, str] = {}
    if portal_ids:
        try:
            act_rows = (
                await session.execute(
                    select(UserTenderAction.tender_id, UserTenderAction.action)
                    .where(
                        UserTenderAction.tenant_id == tid_uuid,
                        UserTenderAction.tender_id.in_(portal_ids),
                    )
                    .order_by(UserTenderAction.actioned_at.asc())
                )
            ).all()
            for tid_val, act_val in act_rows:
                pipeline_map[int(tid_val)] = str(act_val)
        except Exception:
            pass

    seg_cat = get_annexe4_segment_catalog() if lvl == "segment" else None
    seg_cache: Optional[Dict[Any, Any]] = {} if lvl == "segment" else None
    sec_labels: Optional[Dict[str, str]] = {} if lvl == "sector" else None

    offers_by_niche: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    niche_labels_map: Dict[str, str] = {}
    buyers_by_niche: Dict[str, set[str]] = defaultdict(set)
    counts_by_niche: Dict[str, int] = defaultdict(int)
    urgent_by_niche: Dict[str, int] = defaultdict(int)
    go_by_niche: Dict[str, int] = defaultdict(int)
    consider_by_niche: Dict[str, int] = defaultdict(int)
    score_sum_by_niche: Dict[str, float] = defaultdict(float)
    score_cnt_by_niche: Dict[str, int] = defaultdict(int)
    est_sum_by_niche: Dict[str, float] = defaultdict(float)
    est_cnt_by_niche: Dict[str, int] = defaultdict(int)

    for r in rows:
        pid_raw = getattr(r, "portal_id", None)
        if pid_raw is None:
            continue
        portal_id = int(pid_raw)
        title = str(getattr(r, "title", None) or "")
        main_cat = getattr(r, "main_category", None)
        prest = getattr(r, "prestation_type", None)
        n_reg = getattr(r, "normalized_region", None)
        n_city = getattr(r, "normalized_city", None)
        exec_loc = getattr(r, "execution_location", None)
        region_norm = normalize_buyer_region(n_reg, n_city, exec_loc)

        sec_res = classify_award_sector(title, main_category=main_cat)
        nid, nlabel, is_unc = _resolve_niche_identity(
            {
                "title": title,
                "prestation_type": prest,
                "main_category": main_cat,
                "sector_slug": sec_res.get("slug"),
                "category": main_cat or prest,
                "region": region_norm,
            },
            lvl,
            sec_labels,
            seg_cat,
            seg_cache,
        )
        if is_unc or not nid:
            continue

        niche_labels_map[nid] = nlabel
        dl = getattr(r, "deadline_at", None)
        if isinstance(dl, datetime):
            dl_utc = dl if dl.tzinfo is not None else dl.replace(tzinfo=timezone.utc)
            hours_left = round(max(0.0, (dl_utc - now).total_seconds() / 3600.0), 1)
            dl_iso = dl_utc.isoformat()
        else:
            hours_left = None
            dl_iso = None
        pub = getattr(r, "published_at", None)
        pub_iso = (pub if pub.tzinfo is not None else pub.replace(tzinfo=timezone.utc)).isoformat() if isinstance(pub, datetime) else None

        is_urgent = bool(hours_left is not None and hours_left <= 72.0)
        sc_pair = scores_map.get(portal_id)
        m_score = round(sc_pair[0], 1) if sc_pair is not None else None
        verdict = sc_pair[1] if sc_pair is not None else None

        raw_est = getattr(r, "estimation_mad", None)
        est_mad = float(raw_est) if raw_est is not None and float(raw_est) > 0 else None
        raw_caution = getattr(r, "caution_provisoire_mad", None)
        caution_mad = float(raw_caution) if raw_caution is not None and float(raw_caution) > 0 else None
        buyer_name = str(getattr(r, "buyer_name", None) or "Organisme Public")
        p_url = str(getattr(r, "portal_detail_url", None) or "").strip()
        if not p_url:
            p_url = (
                f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailsConsultation&refConsultation={portal_id}"
                if st_clean == "ao"
                else f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{portal_id}"
            )

        offer_item = {
            "portal_id": portal_id,
            "source_type": st_clean,
            "reference": str(getattr(r, "reference", None) or ""),
            "title": title,
            "buyer_name": buyer_name,
            "region": region_norm or n_reg or "",
            "city": str(n_city or exec_loc or ""),
            "category": str(main_cat or ""),
            "prestation_type": str(prest or ""),
            "published_at": pub_iso,
            "deadline_at": dl_iso,
            "hours_left": hours_left,
            "is_urgent_72h": is_urgent,
            "line_item_count": int(getattr(r, "line_item_count", 0) or 0),
            "attachment_available": bool(getattr(r, "attachment_available", False)),
            "match_score": m_score,
            "decision_verdict": verdict,
            "estimation_mad": est_mad,
            "caution_provisoire_mad": caution_mad,
            "procedure_type": str(getattr(r, "procedure_type", None) or ("AOO" if st_clean == "ao" else "BDC")),
            "visite_obligatoire": bool(getattr(r, "visite_obligatoire", False)),
            "portal_url": p_url,
            "detail_url": f"/{'ao' if st_clean == 'ao' else 'avis'}/{portal_id}",
            "prep_url": f"/dossier/{portal_id}/preparer",
            "pipeline_action": pipeline_map.get(portal_id),
        }
        offers_by_niche[nid].append(offer_item)
        counts_by_niche[nid] += 1
        if is_urgent:
            urgent_by_niche[nid] += 1
        if verdict == "GO" or (m_score is not None and m_score >= 80):
            go_by_niche[nid] += 1
        elif verdict == "CONSIDER" or (m_score is not None and m_score >= 50):
            consider_by_niche[nid] += 1
        if m_score is not None:
            score_sum_by_niche[nid] += m_score
            score_cnt_by_niche[nid] += 1
        if est_mad is not None and est_mad > 0:
            est_sum_by_niche[nid] += est_mad
            est_cnt_by_niche[nid] += 1
        if buyer_name:
            buyers_by_niche[nid].add(buyer_name)

    summary_by_niche: Dict[str, Dict[str, Any]] = {}
    for nid, cnt in counts_by_niche.items():
        sc_cnt = score_cnt_by_niche.get(nid, 0)
        summary_by_niche[nid] = {
            "count": cnt,
            "niche_label": niche_labels_map.get(nid, nid),
            "urgent_72h_count": urgent_by_niche.get(nid, 0),
            "go_count": go_by_niche.get(nid, 0),
            "consider_count": consider_by_niche.get(nid, 0),
            "avg_score": round(score_sum_by_niche[nid] / sc_cnt, 1) if sc_cnt > 0 else None,
            "estimated_volume_mad": round(est_sum_by_niche[nid], 2) if est_cnt_by_niche.get(nid, 0) > 0 else None,
            "estimation_source": "ao_estimation" if st_clean == "ao" and est_cnt_by_niche.get(nid, 0) > 0 else "none",
            "active_buyers_count": len(buyers_by_niche.get(nid, set())),
        }

    payload = {
        "total": sum(counts_by_niche.values()),
        "counts_by_niche": dict(counts_by_niche),
        "summary_by_niche": summary_by_niche,
        "offers_by_niche": dict(offers_by_niche),
    }
    if cache_enabled:
        _ACTIVE_OFFERS_DETAIL_CACHE[mem_key] = (time.monotonic(), payload)
        await set_cached_json(redis_key, payload, ttl_seconds=300)
    return payload


@router.get("/opportunities/active-offers")
async def read_radar_niche_active_offers(
    type: Literal["bdc", "ao"] = Query("bdc", description="Type de marché strictement séparé: bdc ou ao"),
    level: Literal["sector", "segment", "category", "region"] = Query("segment", description="Niveau d'analyse"),
    niche_id: str = Query(..., min_length=1, max_length=160, description="Identifiant du segment/secteur/région"),
    profile_id: Optional[str] = Query(None, description="Profil pour calcul de pertinence"),
    q: Optional[str] = Query(None, description="Filtre texte sur objet, référence ou acheteur"),
    filter: Literal["all", "go", "urgent"] = Query("all", description="Sous-filtre rapide"),
    sort: Literal["deadline_asc", "score_desc", "amount_desc"] = Query("deadline_asc", description="Ordre de tri"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Returns currently open Avis (BDC) or AO inside a given Radar niche for immediate pre-sales triage."""
    from src.engine.radar_opportunities import strip_accents

    resolved_pid = (profile_id or getattr(user, "default_profile", None) or "all").strip()
    if resolved_pid not in ("all", "*") and not user_can_access_profile(user, resolved_pid):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{resolved_pid}'.")

    detail = await _fetch_active_offers_detail_for_radar(
        session,
        source_type=type,
        level=level,
        tenant_id=user.tenant_id,
        profile_id=resolved_pid,
    )
    nid_clean = niche_id.strip()
    offers = list((detail.get("offers_by_niche") or {}).get(nid_clean) or [])
    summary = (detail.get("summary_by_niche") or {}).get(nid_clean) or {
        "count": len(offers),
        "niche_label": nid_clean,
        "urgent_72h_count": sum(1 for o in offers if o.get("is_urgent_72h")),
        "go_count": sum(1 for o in offers if o.get("decision_verdict") == "GO" or (o.get("match_score") or 0) >= 80),
        "consider_count": 0,
        "avg_score": None,
        "estimated_volume_mad": None,
        "estimation_source": "none",
        "active_buyers_count": len({o.get("buyer_name") for o in offers if o.get("buyer_name")}),
    }

    if filter == "go":
        offers = [o for o in offers if o.get("decision_verdict") == "GO" or (o.get("match_score") or 0) >= 75]
    elif filter == "urgent":
        offers = [o for o in offers if o.get("is_urgent_72h")]

    if q and q.strip():
        q_norm = strip_accents(q.strip())
        offers = [
            o for o in offers
            if q_norm in strip_accents(o.get("title") or "")
            or q_norm in strip_accents(o.get("buyer_name") or "")
            or q_norm in strip_accents(o.get("reference") or "")
            or q_norm in strip_accents(o.get("city") or "")
        ]

    if sort == "score_desc":
        offers.sort(key=lambda o: (float(o.get("match_score") if o.get("match_score") is not None else -1.0), -(o.get("hours_left") or 99999)), reverse=True)
    elif sort == "amount_desc":
        offers.sort(key=lambda o: (float(o.get("estimation_mad") or 0.0), int(o.get("line_item_count") or 0)), reverse=True)
    else:
        offers.sort(key=lambda o: (o.get("hours_left") if o.get("hours_left") is not None else 999999.0))

    return {
        "meta": {
            "type": type,
            "level": level,
            "niche_id": nid_clean,
            "niche_label": summary.get("niche_label") or nid_clean,
            "profile_id": resolved_pid,
            "total": int(summary.get("count") or len(offers)),
            "filtered_count": len(offers),
            "urgent_72h_count": int(summary.get("urgent_72h_count") or 0),
            "go_count": int(summary.get("go_count") or 0),
            "avg_score": summary.get("avg_score"),
            "estimated_volume_mad": summary.get("estimated_volume_mad"),
            "estimation_source": summary.get("estimation_source") or "none",
            "active_buyers_count": int(summary.get("active_buyers_count") or 0),
        },
        "offers": offers,
    }


@router.get("/opportunities/glance")
async def read_radar_opportunities_glance(
    response: Response,
    type: Literal["bdc", "ao"] = Query("bdc", description="Type de marché strictement séparé: bdc ou ao"),
    mode: Literal["rolling", "overall", "year", "active"] = Query("rolling", description="Mode temporel"),
    window: int = Query(12, description="Fenêtre d'analyse en mois (6, 12, 24)"),
    level: Literal["sector", "segment", "category", "region"] = Query("segment", description="Niveau d'analyse"),
    scope: Literal["profile", "all"] = Query("all", description="Périmètre profil ou marché complet"),
    profile_id: Optional[str] = Query(None, description="Identifiant du profil actif"),
    limit: int = Query(15, ge=5, le=50),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Ultra-fast (< 30ms) 1st-glance Radar payload served directly from precomputed `radar_niche_stats`
    (or cached active offers snapshot in `active` mode) while full profile scoring & Redis fill finish in parallel.
    """
    from src.core.redis_bus import get_radar_cache_epoch
    from src.engine.radar_opportunities import _fmt_mad_fr

    radar_epoch = await get_radar_cache_epoch()
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch

    win_m = window if window in (6, 12, 24) else 12
    st_clean = "ao" if type == "ao" else "bdc"
    resolved_pid = (profile_id or getattr(user, "default_profile", None) or "all").strip()
    eff_scope = "all" if resolved_pid in ("all", "*", "") else scope
    if eff_scope == "profile" and not user_can_access_profile(user, resolved_pid):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{resolved_pid}'.")

    prof_obj = None
    if eff_scope == "profile":
        try:
            prof_obj = load_profile(resolved_pid)
        except Exception:
            prof_obj = None

    if mode == "active":
        act_det = await _fetch_active_offers_detail_for_radar(
            session,
            source_type=st_clean,
            level=level,
            tenant_id=user.tenant_id,
            profile_id=resolved_pid if eff_scope == "profile" else "all",
        )
        sum_map = act_det.get("summary_by_niche") or {}
        if prof_obj is not None and level in ("sector", "segment"):
            p_cats, p_prests, p_terms = _build_profile_domain_matcher(prof_obj)
            seg_cat = get_annexe4_segment_catalog() if level == "segment" else {}
            scoped_items = [
                (nid, s) for nid, s in sum_map.items()
                if _is_niche_domain_aligned(
                    str(nid),
                    str((s or {}).get("niche_label") or nid),
                    level,
                    prof_obj,
                    p_cats,
                    p_prests,
                    p_terms,
                    seg_cat,
                )
                or int((s or {}).get("go_count") or 0) > 0
            ]
            if scoped_items:
                sum_map = dict(scoped_items)
        ranked_active = sorted(sum_map.items(), key=lambda kv: (-int((kv[1] or {}).get("count") or 0), -float((kv[1] or {}).get("estimated_volume_mad") or 0.0)))[:limit]
        niches_act: List[Dict[str, Any]] = []
        for nid, s in ranked_active:
            cnt = int((s or {}).get("count") or 0)
            est_v = float((s or {}).get("estimated_volume_mad") or 0.0)
            niches_act.append({
                "id": nid,
                "label": str((s or {}).get("niche_label") or nid),
                "level": level,
                "ranked": cnt > 0,
                "verdict": "Explorer",
                "verdict_alignment": "core" if eff_scope == "profile" else "diversification",
                "verdict_reason": "Aperçu offres actives instantané (historique & score complet en cours)",
                "confidence": "Moyenne" if cnt >= 3 else "Faible",
                "score": min(95.0, 50.0 + cnt * 3.0),
                "subscores": {"size": 0.5, "access": 0.6, "fit": None, "growth": None, "recur": None},
                "matrix": {"x_accessibility": 60.0, "y_attractiveness": min(90.0, 35.0 + cnt * 4.0), "bubble_v_addr": est_v or float(cnt * 25000)},
                "timing": None,
                "active_offers_count": cnt,
                "active_summary": s,
                "kpis": {"n": cnt, "v": est_v, "p25": None, "p50": None, "p75": None, "n_addr": None, "v_addr": None, "p50_addr": None, "fit": None, "addr_share": None, "q50": None, "q_mean": None, "p0": None, "growth_v": None, "growth_n": None, "growth_label": "n/d", "momentum": None, "hhi": None, "cr3": None, "cr10": None, "n_winners": 0, "captive_share": None, "active_buyers": int((s or {}).get("active_buyers_count") or 0), "repeat_buyer_rate": None, "top10_buyer_share": None, "regularity": None, "viability": {}},
                "monthly": [],
                "histogram": [],
                "top_buyers": [],
                "top_winners": [],
                "regions": [],
                "cta": {"label": f"Voir les {cnt} offres actives" if cnt > 0 else "Voir les offres actives", "target": f"/offres/{st_clean}", "filters": {}},
            })
        return {
            "meta": {"glance": True, "type": st_clean, "mode": "active", "window": win_m, "level": level, "scope": eff_scope, "profile_id": resolved_pid, "radar_epoch": radar_epoch, "active_offers_total": int(act_det.get("total") or 0), "source_rows": len(niches_act)},
            "brief": [],
            "niches": niches_act,
            "unclassified_clusters": [],
            "data_gaps": [],
        }

    fetch_limit = max(limit, 80) if (prof_obj is not None and level in ("sector", "segment")) else limit
    stmt = (
        select(RadarNicheStat)
        .where(
            RadarNicheStat.source_type == st_clean,
            RadarNicheStat.window_months == win_m,
            RadarNicheStat.level == level,
        )
        .order_by(RadarNicheStat.v_mad.desc())
        .limit(fetch_limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    if not rows and win_m != 12:
        stmt_fb = (
            select(RadarNicheStat)
            .where(
                RadarNicheStat.source_type == st_clean,
                RadarNicheStat.window_months == 12,
                RadarNicheStat.level == level,
            )
            .order_by(RadarNicheStat.v_mad.desc())
            .limit(fetch_limit)
        )
        rows = (await session.execute(stmt_fb)).scalars().all()
    active_total, active_by_niche = await _count_active_offers_snapshot(session, st_clean, level)

    aligned_ids: set[str] = set()
    if prof_obj is not None and rows and level in ("sector", "segment"):
        p_cats, p_prests, p_terms = _build_profile_domain_matcher(prof_obj)
        seg_cat = get_annexe4_segment_catalog() if level == "segment" else {}
        for r in rows:
            nid = str(r.niche_id)
            if _is_niche_domain_aligned(
                nid,
                str(r.niche_label or nid),
                level,
                prof_obj,
                p_cats,
                p_prests,
                p_terms,
                seg_cat,
            ):
                aligned_ids.add(nid)
        if aligned_ids:
            rows = [r for r in rows if str(r.niche_id) in aligned_ids][:limit]
        else:
            rows = rows[:limit]
    else:
        rows = rows[:limit]

    max_v = max((float(r.v_mad or 0.0) for r in rows), default=1.0) or 1.0
    niches: List[Dict[str, Any]] = []
    for r in rows:
        pjson = r.payload_json if isinstance(r.payload_json, dict) else {}
        nid = str(r.niche_id)
        is_core = nid in aligned_ids
        v_val = float(r.v_mad or 0.0)
        n_val = int(r.n_awards or 0)
        s_size = min(1.0, v_val / max_v) if max_v > 0 else 0.0
        capt = float(r.captive_share) if r.captive_share is not None else 0.0
        s_acc = max(0.1, min(1.0, 1.0 - capt))
        p0 = round(1.0 / max(float(r.q50), 1.0), 6) if r.q50 else None
        act_cnt = int((active_by_niche or {}).get(nid) or 0)
        niches.append({
            "id": nid,
            "label": str(r.niche_label or nid),
            "level": level,
            "ranked": n_val >= 5,
            "verdict": "Explorer",
            "verdict_alignment": "core" if is_core else "diversification",
            "verdict_reason": "Aperçu marché instantané (score profil & Redis en cours de calcul)",
            "confidence": "Haute" if n_val >= 100 else ("Moyenne" if n_val >= 30 else "Faible"),
            "score": round((0.55 * s_size + 0.45 * s_acc) * 100.0, 1),
            "subscores": {"size": round(s_size, 3), "access": round(s_acc, 3), "fit": (1.0 if is_core else None), "growth": None, "recur": r.regularity},
            "matrix": {
                "x_accessibility": round(s_acc * 100.0, 1),
                "y_attractiveness": round(s_size * 100.0, 1),
                "bubble_v_addr": v_val,
            },
            "timing": r.timing_state,
            "active_offers_count": act_cnt,
            "kpis": {
                "n": n_val,
                "v": round(v_val, 2),
                "p25": r.p25_mad,
                "p50": r.p50_mad,
                "p75": r.p75_mad,
                "n_addr": None,
                "v_addr": None,
                "p50_addr": None,
                "fit": None,
                "addr_share": None,
                "q50": r.q50,
                "q_mean": r.q_mean,
                "p0": p0,
                "growth_v": r.growth_v,
                "growth_n": r.growth_n,
                "growth_label": None if r.growth_v is not None else "n/d",
                "momentum": r.momentum,
                "hhi": r.hhi,
                "cr3": r.cr3,
                "cr10": r.cr10,
                "n_winners": int(r.n_winners or 0),
                "captive_share": r.captive_share,
                "active_buyers": int(r.active_buyers or 0),
                "repeat_buyer_rate": r.repeat_buyer_rate,
                "top10_buyer_share": r.top10_buyer_share,
                "regularity": r.regularity,
                "viability": {},
            },
            "monthly": list(pjson.get("monthly") or []),
            "histogram": list(pjson.get("histogram") or []),
            "top_buyers": list(pjson.get("top_buyers") or []),
            "top_winners": list(pjson.get("top_winners") or []),
            "regions": list(pjson.get("regions") or []),
            "cta": {
                "label": f"Voir les {act_cnt} offres actives" if act_cnt > 0 else "Voir les offres actives",
                "target": f"/offres/{st_clean}",
                "filters": {},
            },
        })

    brief: List[Dict[str, Any]] = []
    if niches:
        top_n = niches[0]
        brief.append({
            "kind": "priority",
            "title": "Aperçu · Volume leader",
            "niche_id": top_n["id"],
            "niche_label": top_n["label"],
            "verdict": "Explorer",
            "text": f"{top_n['label']} : {top_n['kpis']['n']} attributions sur {win_m} mois ({_fmt_mad_fr(top_n['kpis']['v'])}). Score complet en cours…",
            "metrics": [
                {"label": "Volume brut", "value": _fmt_mad_fr(top_n["kpis"]["v"])},
                {"label": "Ticket médian", "value": _fmt_mad_fr(top_n["kpis"]["p50"])},
            ],
            "cta": top_n["cta"],
        })

    return {
        "meta": {
            "glance": True,
            "type": st_clean,
            "window": win_m,
            "level": level,
            "scope": eff_scope,
            "profile_id": resolved_pid,
            "radar_epoch": radar_epoch,
            "active_offers_total": active_total,
            "source_rows": len(niches),
        },
        "brief": brief,
        "niches": niches,
        "unclassified_clusters": [],
        "data_gaps": [],
    }


async def compute_and_store_radar_opportunities_snapshot(
    target_session: AsyncSession,
    *,
    tenant_id: str,
    resolved_pid: str,
    source_type: str,
    mode: str,
    year: Optional[int],
    window: int,
    level: str,
    scope: str,
    margin_pct: Optional[float],
    hours_per_bid: Optional[float],
    hourly_cost_mad: Optional[float],
    cache_key: str,
    last_good_key: str,
    radar_epoch: str,
    ignored_ids: List[str],
    search_query: Optional[str] = None,
    use_cache: bool = True,
    timeout_s: float = 65.0,
) -> Dict[str, Any]:
    """Computes one `/api/radar/opportunities` snapshot and stores it in Redis (used by route fallback & worker-fast)."""
    from datetime import datetime, timezone
    from src.core.redis_bus import set_cached_json

    active_profile = None
    if resolved_pid not in ("all", "*"):
        try:
            active_profile = load_profile(resolved_pid, tenant_id=tenant_id)
        except FileNotFoundError:
            active_profile = None

    active_summary_by_niche = None
    if mode == "active":
        act_det = await _fetch_active_offers_detail_for_radar(
            target_session,
            source_type=source_type,
            level=level,
            tenant_id=tenant_id,
            profile_id=resolved_pid,
        )
        active_total = int(act_det.get("total") or 0)
        active_by_niche = act_det.get("counts_by_niche") or {}
        active_summary_by_niche = act_det.get("summary_by_niche") or {}
    else:
        active_total, active_by_niche = await _count_active_offers_snapshot(target_session, source_type, level)
    res_local = await asyncio.wait_for(
        get_radar_opportunities(
            target_session,
            profile=active_profile,
            source_type=source_type,
            window_months=int(window),
            mode=mode,
            year=year,
            level=level,
            scope=scope,
            search_query=search_query,
            margin_pct=margin_pct,
            hours_per_bid=hours_per_bid,
            hourly_cost_mad=hourly_cost_mad,
            active_offers_by_niche=active_by_niche or None,
            active_offers_summary_by_niche=active_summary_by_niche,
        ),
        timeout=timeout_s,
    )
    if ignored_ids:
        ignored_set = set(ignored_ids)
        res_local["niches"] = [n for n in res_local["niches"] if n["id"] not in ignored_set]
    res_local["meta"]["ignored_niches"] = ignored_ids
    res_local["meta"]["active_offers_total"] = active_total
    res_local["meta"]["radar_epoch"] = radar_epoch
    res_local["meta"]["computed_at"] = datetime.now(timezone.utc).isoformat()
    res_local["meta"]["stale"] = False
    res_local["meta"]["refreshing"] = False
    if use_cache:
        await set_cached_json(last_good_key, res_local, ttl_seconds=7 * 86400)
        await set_cached_json(cache_key, res_local, ttl_seconds=10800)
    return res_local


async def _dispatch_opp_rebuild_to_worker(
    *,
    tenant_id: str,
    is_platform_admin: bool,
    resolved_pid: str,
    source_type: str,
    mode: str,
    year: Optional[int],
    window: int,
    level: str,
    scope: str,
    margin_pct: Optional[float],
    hours_per_bid: Optional[float],
    hourly_cost_mad: Optional[float],
    cache_key: str,
    last_good_key: str,
    radar_epoch: str,
    ignored_ids: List[str],
) -> bool:
    """Enqueues a deduplicated cold-cache rebuild onto ARQ `worker-fast` so `mp_web` stays free of heavy CPU/RAM spikes."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        from arq import create_pool
        from arq.connections import RedisSettings
        from src.config.settings import settings
        from src.core.redis_bus import QUEUE_FAST, get_redis_client

        r = await get_redis_client()
        if r is None:
            return False
        lock_key = f"{cache_key}:arq_rebuild_lock"
        try:
            # Never bury an interactive Radar snapshot rebuild behind a jammed batch queue
            # (e.g. multiple duplicate task_sync_all_profiles jobs). Fall back to the
            # semaphore-guarded local rebuild so the UI finishes in seconds.
            q_len = await r.zcard(QUEUE_FAST)
            if int(q_len or 0) > 3:
                logger.info("[radar_opp_swr] %s backlogged (len=%s); using guarded local rebuild", QUEUE_FAST, q_len)
                return False
            acquired = await r.set(lock_key, "1", nx=True, ex=90)
        finally:
            await r.aclose()
        if not acquired:
            # Another worker already dispatched this exact rebuild key to `worker-fast`.
            return True

        import hashlib
        dedup_job_id = f"opp_rebuild:{hashlib.sha1(cache_key.encode('utf-8')).hexdigest()[:20]}"
        pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        try:
            await pool.enqueue_job(
                "task_build_radar_opportunities_snapshot",
                tenant_id=str(tenant_id),
                is_platform_admin=bool(is_platform_admin),
                resolved_pid=resolved_pid,
                source_type=source_type,
                mode=mode,
                year=year,
                window=int(window),
                level=level,
                scope=scope,
                margin_pct=margin_pct,
                hours_per_bid=hours_per_bid,
                hourly_cost_mad=hourly_cost_mad,
                cache_key=cache_key,
                last_good_key=last_good_key,
                radar_epoch=radar_epoch,
                ignored_ids=list(ignored_ids),
                _job_id=dedup_job_id,
                _queue_name=QUEUE_FAST,
            )
        finally:
            await pool.aclose()
        return True
    except Exception as exc:
        logger.debug("[radar_opp_swr] ARQ dispatch skipped (%s); falling back to local guarded rebuild", exc)
        return False


@router.get("/opportunities")
async def read_radar_opportunities(
    request: Request,
    response: Response,
    type: Literal["bdc", "ao"] = Query("bdc", description="Type de marché strictement séparé: bdc ou ao"),
    mode: Literal["rolling", "overall", "year", "active"] = Query("rolling", description="Mode temporel: rolling (6/12/24m), overall (tout l'historique), year (année complète), active (offres ouvertes)"),
    year: Optional[int] = Query(None, ge=2020, le=2035, description="Année civile (quand mode=year)"),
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

    eff_scope = "all" if resolved_pid in ("all", "*") else scope
    ignored_ids = await _load_ignored_niches(str(user.tenant_id), resolved_pid)
    cat_ver = sector_catalog_version()
    use_cache = (
        (not os.environ.get("PYTEST_CURRENT_TEST") or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST")))
        and not (q and q.strip())
    )
    radar_epoch = await get_radar_cache_epoch() if use_cache else "test"
    response.headers["X-Bergag-Radar-Epoch"] = radar_epoch
    cache_key, last_good_key = _build_opp_cache_keys(
        radar_epoch=radar_epoch,
        tenant_id=user.tenant_id,
        resolved_pid=resolved_pid,
        source_type=type,
        mode=mode,
        year=year,
        window=int(window),
        level=level,
        scope=eff_scope,
        cat_ver=cat_ver,
        ignored_count=len(ignored_ids),
        margin_pct=margin_pct,
        hours_per_bid=hours_per_bid,
        hourly_cost_mad=hourly_cost_mad,
    )

    async def _compute_and_store(target_session: AsyncSession, *, timeout_s: float = 75.0) -> Dict[str, Any]:
        return await compute_and_store_radar_opportunities_snapshot(
            target_session,
            tenant_id=str(user.tenant_id),
            resolved_pid=resolved_pid,
            source_type=type,
            mode=mode,
            year=year,
            window=int(window),
            level=level,
            scope=eff_scope,
            margin_pct=margin_pct,
            hours_per_bid=hours_per_bid,
            hourly_cost_mad=hourly_cost_mad,
            cache_key=cache_key,
            last_good_key=last_good_key,
            radar_epoch=radar_epoch,
            ignored_ids=ignored_ids,
            search_query=q,
            use_cache=use_cache,
            timeout_s=timeout_s,
        )

    def _schedule_bg_rebuild() -> None:
        existing = _OPP_BG_REBUILD_TASKS.get(cache_key)
        if existing is not None and not existing.done():
            return

        async def _runner() -> Optional[Dict[str, Any]]:
            try:
                async with _OPP_BG_SEMAPHORE:
                    from src.database.session import tenant_db_session
                    async with tenant_db_session(user.tenant_id, is_platform_admin=bool(getattr(user, "is_platform_admin", False))) as bg_sess:
                        # Keep strictly under Gunicorn's 90s worker timeout when running locally as fallback.
                        return await _compute_and_store(bg_sess, timeout_s=65.0)
            except Exception as bg_exc:
                logger.warning("[radar_opp_swr] bg rebuild failed key=%s err=%s:%s", cache_key[:60], bg_exc.__class__.__name__, str(bg_exc)[:200])
                return None
            finally:
                _OPP_BG_REBUILD_TASKS.pop(cache_key, None)

        _OPP_BG_REBUILD_TASKS[cache_key] = asyncio.create_task(_runner())

    def _warming_payload() -> Dict[str, Any]:
        return {
            "niches": [],
            "brief": [],
            "unclassified_clusters": [],
            "data_gaps": [],
            "meta": {
                "type": type,
                "mode": mode,
                "level": level,
                "scope": scope,
                "radar_epoch": radar_epoch,
                "stale": True,
                "refreshing": True,
                "warming": True,
                "active_offers_total": 0,
            },
        }

    if use_cache:
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "niches" in cached:
            response.headers["X-Bergag-Cache"] = "HIT"
            return cached
        # Durable SWR: return last_good immediately (<30ms) & rebuild off `mp_web`
        last_good = await get_cached_json(last_good_key)
        if isinstance(last_good, dict) and "niches" in last_good:
            meta = dict(last_good.get("meta") or {})
            meta["stale"] = True
            meta["refreshing"] = True
            if ignored_ids:
                ignored_set = set(ignored_ids)
                last_good = {**last_good, "niches": [n for n in last_good["niches"] if n["id"] not in ignored_set], "meta": meta}
            else:
                last_good = {**last_good, "meta": meta}
            dispatched = await _dispatch_opp_rebuild_to_worker(
                tenant_id=str(user.tenant_id),
                is_platform_admin=bool(getattr(user, "is_platform_admin", False)),
                resolved_pid=resolved_pid,
                source_type=type,
                mode=mode,
                year=year,
                window=int(window),
                level=level,
                scope=eff_scope,
                margin_pct=margin_pct,
                hours_per_bid=hours_per_bid,
                hourly_cost_mad=hourly_cost_mad,
                cache_key=cache_key,
                last_good_key=last_good_key,
                radar_epoch=radar_epoch,
                ignored_ids=ignored_ids,
            )
            if not dispatched:
                _schedule_bg_rebuild()
            response.headers["X-Bergag-Cache"] = "STALE"
            return last_good

        # True cold miss: offload to ARQ `worker-fast` immediately so `mp_web` never OOMs/times out.
        dispatched = await _dispatch_opp_rebuild_to_worker(
            tenant_id=str(user.tenant_id),
            is_platform_admin=bool(getattr(user, "is_platform_admin", False)),
            resolved_pid=resolved_pid,
            source_type=type,
            mode=mode,
            year=year,
            window=int(window),
            level=level,
            scope=eff_scope,
            margin_pct=margin_pct,
            hours_per_bid=hours_per_bid,
            hourly_cost_mad=hourly_cost_mad,
            cache_key=cache_key,
            last_good_key=last_good_key,
            radar_epoch=radar_epoch,
            ignored_ids=ignored_ids,
        )
        if dispatched:
            response.headers["X-Bergag-Cache"] = "WARMING"
            return _warming_payload()

        # Never block `mp_web` workers or run local rebuilds for background browser prewarm probes.
        if request.headers.get("X-Bergag-Prewarm") == "1":
            response.headers["X-Bergag-Cache"] = "WARMING"
            return _warming_payload()

    if not use_cache:
        # Non-cached requests (search queries or mocked pytest sessions) run directly on the request session.
        res = await _compute_and_store(session)
        response.headers["X-Bergag-Cache"] = "MISS"
        return res

    # Local fallback (ARQ unavailable): single-flight guarded rebuild inside current process.
    _schedule_bg_rebuild()
    bg_task = _OPP_BG_REBUILD_TASKS.get(cache_key)
    if bg_task is not None:
        try:
            res = await asyncio.wait_for(asyncio.shield(bg_task), timeout=8.0)
            if isinstance(res, dict) and "niches" in res:
                response.headers["X-Bergag-Cache"] = "MISS"
                return res
            cached_after = await get_cached_json(cache_key) if use_cache else None
            if isinstance(cached_after, dict) and "niches" in cached_after:
                response.headers["X-Bergag-Cache"] = "HIT"
                return cached_after
            raise HTTPException(
                status_code=503,
                detail="Calcul Radar temporairement indisponible. Réessayez dans quelques secondes.",
                headers={"Retry-After": "5"},
            )
        except asyncio.TimeoutError:
            response.headers["X-Bergag-Cache"] = "WARMING"
            return _warming_payload()
    response.headers["X-Bergag-Cache"] = "WARMING"
    return _warming_payload()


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
    return ordered[:5]


async def prewarm_radar_opportunities_cache(
    session: AsyncSession,
    *,
    source_types: Tuple[str, ...] = ("bdc", "ao"),
    levels: Tuple[str, ...] = ("segment", "sector", "region"),
    window: int = 12,
    modes: Tuple[str, ...] = ("overall", "rolling", "year", "active"),
    profile_ids: Optional[List[str]] = None,
) -> int:
    """Pre-warms Redis & shared dataset caches for `all` and active user profiles across rolling/overall/year/active modes."""
    from datetime import datetime, timezone
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.radar_opportunities import MOROCCO_TZ
    from src.models.tenant import DEFAULT_TENANT_ID

    warmed = 0
    cat_ver = sector_catalog_version()
    tid_str = str(DEFAULT_TENANT_ID)
    radar_epoch = await get_radar_cache_epoch()
    target_profiles = await _collect_prewarm_profile_ids(session, tid_str, explicit_profiles=profile_ids)
    cur_year = datetime.now(timezone.utc).astimezone(MOROCCO_TZ).year

    # Order `overall` before `rolling`/`year`/`active` when included so full dataset warms once,
    # and always put `segment` before `sector`/`region` so `_seg_identity` is computed and uploaded once.
    ordered_modes = [m for m in ("overall", "rolling", "year", "active") if m in modes] or ["rolling"]
    ordered_levels = tuple(l for l in ("segment", "sector", "region") if l in levels) or ("segment",)

    for st in source_types:
        for mode_val in ordered_modes:
            mode_levels = ordered_levels if mode_val == "rolling" else tuple(l for l in ordered_levels if l in ("segment", "sector"))
            year_val = cur_year if mode_val == "year" else None
            for lvl in mode_levels:
                if mode_val != "active":
                    active_total, active_by_niche = await _count_active_offers_snapshot(session, st, lvl, use_cache=True)
                else:
                    active_total, active_by_niche = 0, {}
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
                    cache_key, last_good_key = _build_opp_cache_keys(
                        radar_epoch=radar_epoch,
                        tenant_id=tid_str,
                        resolved_pid=resolved_pid,
                        source_type=st,
                        mode=mode_val,
                        year=year_val,
                        window=window,
                        level=lvl,
                        scope=scope_val,
                        cat_ver=cat_ver,
                        ignored_count=len(ignored_ids),
                    )
                    try:
                        from datetime import datetime, timezone
                        existing = await get_cached_json(cache_key)
                        if isinstance(existing, dict) and "niches" in existing:
                            # Backfill durable last_good_key or computed_at if missing on an older warm hit
                            existing_lg = await get_cached_json(last_good_key)
                            if not (isinstance(existing_lg, dict) and "niches" in existing_lg):
                                meta_bf = dict(existing.get("meta") or {})
                                if not meta_bf.get("computed_at"):
                                    meta_bf["computed_at"] = datetime.now(timezone.utc).isoformat()
                                await set_cached_json(last_good_key, {**existing, "meta": meta_bf}, ttl_seconds=7 * 86400)
                            continue
                        active_summary_by_niche = None
                        eff_active_by_niche = active_by_niche
                        eff_active_total = active_total
                        if mode_val == "active":
                            act_det = await _fetch_active_offers_detail_for_radar(
                                session,
                                source_type=st,
                                level=lvl,
                                tenant_id=tid_str,
                                profile_id=resolved_pid,
                                use_cache=True,
                            )
                            eff_active_total = int(act_det.get("total") or 0)
                            eff_active_by_niche = act_det.get("counts_by_niche") or {}
                            active_summary_by_niche = act_det.get("summary_by_niche") or {}
                        res = await get_radar_opportunities(
                            session,
                            profile=active_profile,
                            source_type=st,
                            window_months=window,
                            mode=mode_val,
                            year=year_val,
                            level=lvl,
                            scope=scope_val,
                            active_offers_by_niche=eff_active_by_niche or None,
                            active_offers_summary_by_niche=active_summary_by_niche,
                            use_process_cache=True,
                        )
                        if ignored_ids:
                            ignored_set = set(ignored_ids)
                            res["niches"] = [n for n in res["niches"] if n["id"] not in ignored_set]
                        res["meta"]["ignored_niches"] = ignored_ids
                        res["meta"]["active_offers_total"] = eff_active_total
                        res["meta"]["radar_epoch"] = radar_epoch
                        res["meta"]["computed_at"] = datetime.now(timezone.utc).isoformat()
                        res["meta"]["stale"] = False
                        res["meta"]["refreshing"] = False
                        await set_cached_json(last_good_key, res, ttl_seconds=7 * 86400)
                        await set_cached_json(cache_key, res, ttl_seconds=10800)
                        warmed += 1
                    except Exception as exc:
                        logger.debug(f"[RadarOppPrewarm] Skipped {resolved_pid}/{st}/{mode_val}/{lvl}: {exc}")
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
