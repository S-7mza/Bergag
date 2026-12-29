import uuid
import io
import csv
import json
import re
import zlib
import base64
import zipfile
import mimetypes
from urllib.parse import quote
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

MOROCCO_TZ = ZoneInfo("Africa/Casablanca")
from typing import Optional, List, Dict, Any, Sequence, Tuple
from fastapi import APIRouter, Depends, Query, HTTPException, Request, Response, UploadFile, File, Header
from pydantic import BaseModel, Field
from fastapi.responses import RedirectResponse
from sqlalchemy import select, desc, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from src.database.session import get_db_session
from src.models.tender import Tender, Buyer, LineItem, AoDetail
from src.models.profile import CompanyProfile, ProfileMatch, UserTenderAction
from src.profiles.loader import load_profile, load_all_profiles, save_profile, delete_profile, DEFAULT_SECTOR_ICONS
from src.profiles.schema import CompanyProfileSchema, CatalogItem, MacroFilters, NegativeConstraints, ScoringWeights
from src.engine.scoring_cascade import ScoringCascadeEngine, invalidate_tender_cache, CascadeEvaluationResult
from src.engine.pricing_helper import PricingHelper
from src.engine.award_similarity import AwardSimilarityEngine
from src.engine.pipeline_manager import pipeline_manager
from src.engine.feedback_manager import feedback_manager
from src.scraper.client import PortalHttpClient
from src.scraper.detail_spider import DetailSpider
from src.scraper.attachment_worker import AttachmentWorker
from src.engine.ai_matching_agent import ai_matching_agent
from src.engine.dedicated_risk import (
    attach_dedicated_risk_to_items,
    evaluate_dedicated_risk,
    fetch_buyer_single_devis_stats,
    fetch_same_day_burst_counts,
)
from src.api.schemas import AIMatchingDiagnosis
from src.api.auth import (
    User,
    build_content_disposition,
    get_current_user,
    get_file_download_user,
    require_role,
    user_can_access_profile,
)
from src.engine.cancellation_tracker import (
    is_cancellation_notice,
    extract_target_cancelled_reference,
    reconcile_database_cancellations
)
from src.api.schemas import (
    TenderFeedItem, 
    TenderDetailResponse, 
    LineItemSchema, 
    UserActionRequest, 
    UserActionResponse,
    AlignmentFeedbackRequest,
    AlignmentFeedbackResponse
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["Procurement Feed"])

from src.api.routes.profiles import ALL_SECTORS_PROFILE  # noqa: F401
from src.api.routes.attachments import (  # noqa: F401
    _archive_pdfs_already_cached,
    _build_attachment_files_payload,
    _normalize_ao_dce_url,
    await_background_attachment_extraction,
    download_tender_attachment,
    schedule_background_attachment_extraction,
)

def extract_profile_candidate_keywords(profile: CompanyProfileSchema) -> List[str]:
    """
    Extracts high-signal root keywords from profile catalog and prestation types,
    prioritized by catalog item weight (High priority first) to optimize candidate selection.
    """
    from src.engine.feedback_manager import STOPWORDS as EXTENDED_STOPWORDS
    stopwords = set(EXTENDED_STOPWORDS)

    # Collect candidate keywords with their priority weights
    weighted_candidates: Dict[str, float] = {}

    for cat in getattr(profile, "catalog", []):
        cat_weight = float(getattr(cat, "weight", 1.0))
        for phrase in getattr(cat, "synonyms_fr", []):
            cleaned = phrase.strip().lower()
            if len(cleaned) >= 3 and cleaned not in stopwords:
                weighted_candidates[cleaned] = max(weighted_candidates.get(cleaned, 0.0), cat_weight)
                for w in cleaned.split():
                    w_clean = w.strip(" ,.'-")
                    if len(w_clean) >= 3 and w_clean not in stopwords:
                        weighted_candidates[w_clean] = max(weighted_candidates.get(w_clean, 0.0), cat_weight)
        for kw in getattr(cat, "technical_keywords", []):
            kw_clean = kw.strip().lower()
            if len(kw_clean) >= 3 and kw_clean not in stopwords:
                weighted_candidates[kw_clean] = max(weighted_candidates.get(kw_clean, 0.0), cat_weight)

    # Prestation types (high baseline weight 2.5)
    macro_filters = getattr(profile, "macro_filters", None)
    if macro_filters:
        for pt in getattr(macro_filters, "prestation_types", []):
            for w in pt.lower().split():
                w_clean = w.strip(" ,.'-")
                if len(w_clean) >= 4 and w_clean not in stopwords:
                    weighted_candidates[w_clean] = max(weighted_candidates.get(w_clean, 0.0), 2.5)

    # Active Learning: Incorporate top human-confirmed domain keywords
    profile_name = getattr(profile, "profile_name", "")
    if profile_name:
        learned_words = feedback_manager.get_learned_terms(profile_name)
        for lw in learned_words[:25]:
            if lw not in stopwords and len(lw) >= 4:
                weighted_candidates[lw] = max(weighted_candidates.get(lw, 0.0), 3.0)

    # Sort descending by priority weight, then length
    sorted_keywords = sorted(
        weighted_candidates.keys(),
        key=lambda k: (weighted_candidates[k], len(k)),
        reverse=True
    )
    return [k for k in sorted_keywords if len(k) >= 3]


# Discrete interval buckets for tender deadlines (more than / between specific days, not cumulative)
# e.g. "between 1 day and 2 days", "between 2 days and 3 days", etc.
URGENCY_RANGE_MAP: Dict[str, Tuple[int, Optional[int]]] = {
    # < 1 day (closing within next 24 hours: 0 to 1 day)
    "1d": (0, 1),
    "24h": (0, 1),
    "urgent_24h": (0, 1),
    "under_1d": (0, 1),

    # Between 1 day and 2 days (24h to 48h)
    "2d": (1, 2),
    "48h": (1, 2),
    "urgent_48h": (1, 2),
    "1_2d": (1, 2),

    # Between 2 days and 3 days (48h to 72h)
    "3d": (2, 3),
    "72h": (2, 3),
    "2_3d": (2, 3),

    # Between 3 days and 4 days (72h to 96h)
    "4d": (3, 4),
    "96h": (3, 4),
    "3_4d": (3, 4),

    # Between 4 days and 7 days (4 days to 1 week)
    "1w": (4, 7),
    "5d": (4, 7),
    "7d": (4, 7),
    "4_7d": (4, 7),

    # Between 1 week and 2 weeks (7 days to 14 days)
    "2w": (7, 14),
    "14d": (7, 14),
    "1_2w": (7, 14),

    # Between 2 weeks and 1 month (14 days to 30 days)
    "1m": (14, 30),
    "30d": (14, 30),
    "2w_1m": (14, 30),

    # More than 1 month (> 30 days)
    "gt_1m": (30, None),
    "over_1m": (30, None),
    "plus_1m": (30, None)
}

import os
import time as _time

urgency_range_map = URGENCY_RANGE_MAP

# 24-hour TTL cache for pre-computed scored feed pools (key -> (timestamp, scored_items))
# Invalidated automatically on: daily expiry (24h), ingestion completion, or profile/tuner/alignment updates.
_FEED_SCORED_CACHE: Dict[tuple, Tuple[float, List[Any]]] = {}
_FEED_DISK_MTIMES: Dict[tuple, float] = {}
_FEED_EPOCH_MEM: Dict[tuple, str] = {}
_FEED_COMPUTE_LOCKS: Dict[tuple, Any] = {}
FEED_CACHE_TTL_SECONDS = 86400.0
FEED_DISK_CACHE_DIR = Path("data/feed_score_cache")


def _active_feed_tid_str(tenant_id: Optional[object] = None) -> str:
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    return str(tid)


def _safe_cache_filename(profile_name: str, source_type: str, tenant_id: Optional[object] = None) -> Path:
    from src.core.tenant_context import tenant_scoped_dir

    safe_prof = re.sub(r"[^a-zA-Z0-9_-]", "_", profile_name or "default")
    safe_src = re.sub(r"[^a-zA-Z0-9_-]", "_", source_type or "bdc")
    target_dir = tenant_scoped_dir(FEED_DISK_CACHE_DIR, tenant_id)
    return target_dir / f"{safe_prof}__{safe_src}__v2.json"


def _load_disk_feed_cache(
    profile_name: str,
    source_type: str,
    tenant_id: Optional[object] = None,
) -> Optional[List[TenderFeedItem]]:
    path = _safe_cache_filename(profile_name, source_type, tenant_id=tenant_id)
    if not path.exists():
        return None
    try:
        age = _time.time() - path.stat().st_mtime
        if age > FEED_CACHE_TTL_SECONDS:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return None
        return [TenderFeedItem.model_validate(item) for item in raw]
    except Exception as e:
        logger.debug(f"Disk feed cache read skipped ({path.name}): {e}")
        return None


def _save_disk_feed_cache_sync(
    profile_name: str,
    source_type: str,
    items: List[TenderFeedItem],
    tid_str: Optional[str] = None,
) -> None:
    eff_tid = tid_str or _active_feed_tid_str()
    try:
        path = _safe_cache_filename(profile_name, source_type, tenant_id=eff_tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([item.model_dump(mode="json") for item in items], ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
        _FEED_DISK_MTIMES[(eff_tid, profile_name, source_type)] = path.stat().st_mtime
    except Exception as e:
        logger.debug(f"Disk feed cache write skipped: {e}")


def _save_disk_feed_cache(
    profile_name: str,
    source_type: str,
    items: List[TenderFeedItem],
    tenant_id: Optional[object] = None,
) -> None:
    import asyncio
    eff_tid = _active_feed_tid_str(tenant_id)
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(asyncio.to_thread(_save_disk_feed_cache_sync, profile_name, source_type, list(items), eff_tid))
    except RuntimeError:
        _save_disk_feed_cache_sync(profile_name, source_type, items, eff_tid)


def _feed_pool_redis_key(feed_epoch: str, tid_str: str, profile_name: str, source_type: str) -> str:
    safe_prof = re.sub(r"[^a-zA-Z0-9_-]", "_", profile_name or "default")
    safe_src = re.sub(r"[^a-zA-Z0-9_-]", "_", source_type or "bdc")
    return f"bergag:feed:e:{feed_epoch}:pool:v1:{tid_str}:{safe_prof}:{safe_src}"


def _encode_feed_pool_b64(items: Sequence[TenderFeedItem]) -> str:
    raw = json.dumps([it.model_dump(mode="json") for it in items], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(zlib.compress(raw, level=1)).decode("ascii")


def _decode_feed_pool_b64(blob: str) -> List[TenderFeedItem]:
    raw = zlib.decompress(base64.b64decode(blob.encode("ascii"))).decode("utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        return []
    return [TenderFeedItem.model_validate(item) for item in parsed]


async def _load_redis_feed_cache(
    feed_epoch: str,
    profile_name: str,
    source_type: str,
    *,
    tenant_id: str,
) -> Optional[List[TenderFeedItem]]:
    from src.core.redis_bus import get_redis_client
    import asyncio

    r = await get_redis_client()
    if r is None:
        return None
    key = _feed_pool_redis_key(feed_epoch, tenant_id, profile_name, source_type)
    try:
        blob = await r.get(key)
        if not blob or not isinstance(blob, str):
            return None
        return await asyncio.to_thread(_decode_feed_pool_b64, blob)
    except Exception as exc:
        logger.debug(f"Redis feed pool read skipped ({key}): {exc}")
        return None
    finally:
        await r.aclose()


async def _save_redis_feed_cache(
    feed_epoch: str,
    profile_name: str,
    source_type: str,
    items: Sequence[TenderFeedItem],
    *,
    tenant_id: str,
    ttl_seconds: int = 21600,
) -> bool:
    from src.core.redis_bus import get_redis_client
    import asyncio

    if not items:
        return False
    r = await get_redis_client()
    if r is None:
        return False
    key = _feed_pool_redis_key(feed_epoch, tenant_id, profile_name, source_type)
    try:
        blob = await asyncio.to_thread(_encode_feed_pool_b64, list(items))
        await r.set(key, blob, ex=ttl_seconds)
        return True
    except Exception as exc:
        logger.debug(f"Redis feed pool write skipped ({key}): {exc}")
        return False
    finally:
        await r.aclose()


def invalidate_feed_cache(
    profile_name: Optional[str] = None,
    prewarm: bool = True,
    tenant_id: Optional[object] = None,
):
    from src.core.tenant_context import get_current_tenant_context, tenant_scoped_dir

    ctx = get_current_tenant_context()
    eff_tid = str(tenant_id) if tenant_id is not None else (str(ctx.tenant_id) if (ctx and profile_name is not None) else None)

    if profile_name is None and eff_tid is None:
        _FEED_SCORED_CACHE.clear()
        _FEED_DISK_MTIMES.clear()
        if FEED_DISK_CACHE_DIR.exists():
            for p in FEED_DISK_CACHE_DIR.glob("*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
        tenants_cache_root = FEED_DISK_CACHE_DIR.parent / "tenants"
        if tenants_cache_root.exists():
            for p in tenants_cache_root.glob("*/feed_score_cache/*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
    elif eff_tid is not None:
        keys_to_drop = [
            k for k in _FEED_SCORED_CACHE
            if k[0] == eff_tid and (
                profile_name is None
                or (len(k) >= 2 and k[1] == profile_name)
                or (len(k) >= 3 and k[1] == "search" and k[2] == profile_name)
            )
        ]
        for k in keys_to_drop:
            _FEED_SCORED_CACHE.pop(k, None)
        for k in [k for k in _FEED_DISK_MTIMES if k[0] == eff_tid and (profile_name is None or k[1] == profile_name)]:
            _FEED_DISK_MTIMES.pop(k, None)
        t_dir = tenant_scoped_dir(FEED_DISK_CACHE_DIR, eff_tid)
        if t_dir.exists():
            glob_pat = f"{re.sub(r'[^a-zA-Z0-9_-]', '_', profile_name)}__*.json" if profile_name else "*.json"
            for p in t_dir.glob(glob_pat):
                try:
                    p.unlink()
                except OSError:
                    pass
    else:
        keys_to_drop = [
            k for k in _FEED_SCORED_CACHE
            if (len(k) >= 1 and k[0] == profile_name)
            or (len(k) >= 2 and k[1] == profile_name)
            or (len(k) >= 3 and k[1] == "search" and k[2] == profile_name)
        ]
        for k in keys_to_drop:
            _FEED_SCORED_CACHE.pop(k, None)
        for k in [k for k in _FEED_DISK_MTIMES if k[1] == profile_name]:
            _FEED_DISK_MTIMES.pop(k, None)
        safe_prof = re.sub(r"[^a-zA-Z0-9_-]", "_", profile_name or "")
        if FEED_DISK_CACHE_DIR.exists():
            for p in FEED_DISK_CACHE_DIR.glob(f"{safe_prof}__*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
        tenants_cache_root = FEED_DISK_CACHE_DIR.parent / "tenants"
        if tenants_cache_root.exists():
            for p in tenants_cache_root.glob(f"*/feed_score_cache/{safe_prof}__*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
    if prewarm and not os.environ.get("PYTEST_CURRENT_TEST"):
        schedule_feed_prewarm(profile_name, tenant_id=eff_tid)


def _all_prewarm_targets(profile_name: Optional[str] = None) -> List[Tuple[str, str]]:
    if profile_name:
        return [(profile_name, "bdc"), (profile_name, "ao")]
    try:
        profiles = [p.profile_id for p in load_all_profiles() if getattr(p, "profile_id", None)]
    except Exception:
        profiles = ["special_ai_hybrid", "it_hardware"]
    if "all" not in profiles:
        profiles.append("all")
    targets: List[Tuple[str, str]] = []
    for pid in profiles:
        targets.append((pid, "bdc"))
        targets.append((pid, "ao"))
    return targets


def schedule_feed_prewarm(profile_name: Optional[str] = None, tenant_id: Optional[object] = None) -> None:
    """Schedules non-blocking background pre-warming of 24h scored feed pools per tenant."""
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    targets = _all_prewarm_targets(profile_name)
    eff_tid = _active_feed_tid_str(tenant_id)
    loop.create_task(prewarm_feed_caches(targets, tenant_id=eff_tid))


async def prewarm_feed_caches(
    targets: Optional[List[Tuple[str, str]]] = None,
    tenant_id: Optional[object] = None,
) -> None:
    """Pre-computes 24h scored feed pools in the background so user requests are instant."""
    from src.core.tenant_context import use_tenant_context
    from src.database.session import async_session_factory
    from src.api.auth import User

    eff_tid = _active_feed_tid_str(tenant_id)
    if targets is None:
        with use_tenant_context(eff_tid):
            targets = _all_prewarm_targets()

    dummy_admin = User(
        id="system-prewarm",
        email="system@bergag.ma",
        full_name="System Prewarm",
        title="System",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        tenant_id=eff_tid,
        allowed_profiles=["*"],
    )
    dummy_resp = Response()

    with use_tenant_context(eff_tid, role="admin"):
        from src.core.redis_bus import get_feed_cache_epoch
        for prof_id, src_t in targets:
            base_key = (eff_tid, prof_id, src_t)
            cached = _FEED_SCORED_CACHE.get(base_key)
            if cached and (_time.monotonic() - cached[0]) < FEED_CACHE_TTL_SECONDS:
                continue
            if _load_disk_feed_cache(prof_id, src_t, tenant_id=eff_tid) is not None:
                continue
            try:
                f_ep = await get_feed_cache_epoch(prof_id, tenant_id=eff_tid)
                if await _load_redis_feed_cache(f_ep, prof_id, src_t, tenant_id=eff_tid) is not None:
                    continue
            except Exception:
                pass
            try:
                async with async_session_factory() as session:
                    await get_tender_feed(
                        response=dummy_resp,
                        profile_name=prof_id,
                        min_score=0.0,
                        search=None,
                        region="all",
                        category="all",
                        urgency="all",
                        published_within="all",
                        status_filter="all",
                        alignment_filter="all",
                        studio_filter="all",
                        exclude_closed=False,
                        sort_by="score_desc",
                        source_type=src_t,
                        role="admin",
                        limit=1,
                        offset=0,
                        session=session,
                        user=dummy_admin,
                    )
            except Exception as e:
                logger.debug(f"[FeedPrewarm] Skipped {prof_id}/{src_t}: {e}")


def _format_morocco_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MOROCCO_TZ).strftime("%d/%m/%Y %H:%M")


def _parse_display_deadline(dl_str: str) -> Optional[datetime]:
    if not dl_str:
        return None
    try:
        return datetime.strptime(dl_str, "%d/%m/%Y %H:%M").replace(tzinfo=MOROCCO_TZ)
    except Exception:
        return None


def _matches_ao_type(ao_info: Optional[Dict[str, Any]], ao_type: Optional[str]) -> bool:
    """Checks whether an AO item matches the selected Decree 2-22-431 contract type filter."""
    key = (ao_type or "all").strip().lower()
    if not key or key == "all":
        return True
    if not isinstance(ao_info, dict):
        return False

    cform = (ao_info.get("contract_form") or "").strip().lower()
    proc = (ao_info.get("procedure_type") or "").strip().lower()
    tags = {str(t).strip().lower() for t in (ao_info.get("ao_type_tags") or []) if t}
    is_alloti = ao_info.get("is_alloti")
    is_spont = bool(ao_info.get("is_offre_spontanee"))

    if key in ("cadre", "marche_cadre"):
        return cform == "cadre" or "marche_cadre" in tags
    if key in ("reconductible", "marche_reconductible"):
        return cform == "reconductible" or "marche_reconductible" in tags
    if key == "tranches_conditionnelles":
        return cform == "tranches_conditionnelles" or "tranches_conditionnelles" in tags
    if key == "conception_realisation":
        return cform == "conception_realisation" or "conception_realisation" in tags
    if key == "alloti":
        return is_alloti is True or "alloti" in tags
    if key == "lot_unique":
        return is_alloti is False or "lot_unique" in tags
    if key == "dialogue_competitif":
        return proc == "dialogue_competitif" or "dialogue_competitif" in tags
    if key == "offre_spontanee":
        return is_spont or "offre_spontanee" in tags
    if key == "ordinaire":
        return cform == "ordinaire"
    if key == "non_determine":
        return cform in ("", "non_determine")
    if key in ("concours", "aor", "aoos", "aoo", "negocie", "preselection"):
        return proc == key
    return key in tags or cform == key or proc == key


def _serialize_ao_detail_dict(
    aod: AoDetail,
    extra: Optional[Dict[str, Any]] = None,
    *,
    slim: bool = False,
    tender_title: str = "",
    dce_url_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Serializes AoDetail + extra cache consistently, preserving Decree 2-22-431 classification even in slim mode."""
    from src.engine.ao_classifier import classify_ao_contract

    ex = extra or {}
    proc_label = getattr(aod, "procedure_label", None) or ex.get("procedure_label")
    mode_raw = getattr(aod, "mode_passation_raw", None) or ex.get("mode_passation_raw")
    db_cform = getattr(aod, "contract_form", None)
    db_meta = getattr(aod, "ao_type_meta", None) or {}
    db_tags = getattr(aod, "ao_type_tags", None)
    db_is_alloti = getattr(aod, "is_alloti", None)
    db_lots_count = getattr(aod, "lots_count", None)
    db_spont = getattr(aod, "is_offre_spontanee", None)

    if db_cform and db_meta:
        cls_payload = {
            "procedure_type": aod.procedure_type,
            "procedure_label": proc_label,
            "mode_passation_raw": mode_raw,
            "contract_form": db_cform,
            "is_alloti": db_is_alloti,
            "lots_count": int(db_lots_count or 0),
            "is_offre_spontanee": bool(db_spont),
            "ao_type_tags": list(db_tags or []),
            "ao_type_meta": dict(db_meta),
        }
    else:
        cls_payload = classify_ao_contract(
            title=tender_title,
            procedure_raw=proc_label,
            mode_passation_raw=mode_raw,
            procedure_type_hint=aod.procedure_type,
            lots=aod.lots or [],
        )

    out: Dict[str, Any] = {
        "ref_consultation": aod.ref_consultation,
        "org_acronyme": aod.org_acronyme,
        "procedure_type": cls_payload["procedure_type"] or aod.procedure_type,
        "procedure_label": cls_payload.get("procedure_label"),
        "mode_passation_raw": cls_payload.get("mode_passation_raw"),
        "attribution_mode": aod.attribution_mode,
        "contract_form": cls_payload["contract_form"],
        "is_alloti": cls_payload["is_alloti"],
        "lots_count": cls_payload["lots_count"],
        "is_offre_spontanee": cls_payload["is_offre_spontanee"],
        "ao_type_tags": cls_payload["ao_type_tags"],
        "ao_type_meta": cls_payload["ao_type_meta"],
        "estimation_mad": float(aod.estimation_mad) if aod.estimation_mad is not None else None,
        "caution_provisoire_mad": float(aod.caution_provisoire_mad) if aod.caution_provisoire_mad is not None else None,
        "lots": [] if slim else (aod.lots or []),
        "visite_obligatoire": bool(aod.visite_obligatoire),
        "visite_date": aod.visite_date,
        "references_requises": [] if slim else (aod.references_requises or []),
        "dce_url": dce_url_override if dce_url_override is not None else aod.dce_url,
        "portal_detail_url": aod.portal_detail_url,
    }
    if not slim:
        for k, v in ex.items():
            if k not in out or out[k] is None:
                out[k] = v
    return out


_REGION_FILTER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "casablanca": ("casablanca", "settat", "mohammedia", "el jadida", "berrechid", "benslimane", "nouaceur", "mediouna", "médiouna", "sidi bennour"),
    "rabat": ("rabat", "sale", "salé", "kenitra", "kénitra", "temara", "témara", "skhirate", "khemisset", "khémisset", "sidi kacem", "sidi slimane"),
    "fes": ("fes", "fès", "meknes", "meknès", "taza", "ifrane", "sefrou", "el hajeb", "moulay yacoub", "boulemane", "taounate"),
    "fès": ("fes", "fès", "meknes", "meknès", "taza", "ifrane", "sefrou", "el hajeb", "moulay yacoub", "boulemane", "taounate"),
    "marrakech": ("marrakech", "safi", "essaouira", "el kelaa", "chichaoua", "al haouz", "rehamna", "youssoufia"),
    "tanger": ("tanger", "tetouan", "tétouan", "hoceima", "larache", "chefchaouen", "ouazzane", "m'diq", "mdiq", "fnideq"),
    "souss": ("souss", "agadir", "inezgane", "taroudant", "tiznit", "tata", "chtouka"),
    "oriental": ("oriental", "oujda", "nador", "berkane", "taourirt", "guercif", "jerada", "driouch", "figuig"),
    "beni mellal": ("beni mellal", "béni mellal", "khenifra", "khénifra", "khouribga", "azilal", "fqih ben salah"),
    "béni mellal": ("beni mellal", "béni mellal", "khenifra", "khénifra", "khouribga", "azilal", "fqih ben salah"),
    "draa": ("draa", "drâa", "tafilalet", "ouarzazate", "errachidia", "zagora", "tinghir", "midelt"),
    "drâa": ("draa", "drâa", "tafilalet", "ouarzazate", "errachidia", "zagora", "tinghir", "midelt"),
    "laayoune": ("laayoune", "laâyoune", "boujdour", "tarfaya", "es-semara", "semara"),
    "laâyoune": ("laayoune", "laâyoune", "boujdour", "tarfaya", "es-semara", "semara"),
    "guelmim": ("guelmim", "tan-tan", "tantan", "sidi ifni", "assa"),
    "dakhla": ("dakhla", "oued ed-dahab", "aousserd"),
}


def _expand_region_terms(raw_terms: Sequence[str]) -> List[str]:
    expanded: List[str] = []
    for rt in raw_terms:
        low = rt.strip().lower()
        if not low:
            continue
        expanded.append(low)
        for prefix, aliases in _REGION_FILTER_ALIASES.items():
            if prefix in low or low in prefix:
                expanded.extend(aliases)
    # Deduplicate preserving order
    return list(dict.fromkeys(expanded))


def _build_region_sql_clause(raw_terms: Sequence[str]):
    expanded = _expand_region_terms(raw_terms)
    clauses = []
    for term in expanded:
        pat = f"%{term}%"
        clauses.append(Tender.execution_location.ilike(pat))
        clauses.append(Tender.normalized_region.ilike(pat))
        clauses.append(Tender.normalized_city.ilike(pat))
    return or_(*clauses) if clauses else None


def _filter_scored_pool(
    pool: List[TenderFeedItem],
    region: Optional[str],
    category: Optional[str],
    urgency: Optional[str],
    status_filter: Optional[str],
    exclude_closed: bool,
    published_within: Optional[str] = "all",
    ao_type: Optional[str] = "all",
    segment: Optional[str] = None,
) -> List[TenderFeedItem]:
    """Applies region, category, segment, urgency, publication recency, and status filters in-memory (<2ms) on a pre-scored pool."""
    now = datetime.now(timezone.utc)
    is_open_only = (status_filter == "open" or exclude_closed)

    pub_cutoff: Optional[datetime] = None
    pw = (published_within or "all").strip().lower()
    if pw == "24h":
        pub_cutoff = now - timedelta(hours=24)
    elif pw == "48h":
        pub_cutoff = now - timedelta(hours=48)
    elif pw in ("7d", "1w"):
        pub_cutoff = now - timedelta(days=7)

    region_terms: List[str] = []
    if region and region != "all":
        raw_r = [r.strip().lower() for r in region.split(",") if r.strip() and r.strip().lower() != "all"]
        region_terms = _expand_region_terms(raw_r)

    seg_clean = (segment or "").strip()
    if seg_clean.lower() in ("", "all", "tous"):
        seg_clean = ""
    seg_cat_map = None
    seg_cache: Dict[Tuple[str, str, str], Tuple[str, str, bool]] = {}
    if seg_clean:
        from src.engine.radar_opportunities import classify_tender_annexe4_segment, get_annexe4_segment_catalog
        seg_cat_map = get_annexe4_segment_catalog()

    cat_clean = (category or "all").lower().strip()
    cat_terms: List[str] = []
    if cat_clean != "all":
        if cat_clean in ("both", "materiel_services", "fournitures_services", "materiel_service", "all_tech"):
            cat_terms = ["fournitures", "services"]
        elif "," in (category or ""):
            cat_terms = [c.strip().lower() for c in category.split(",") if c.strip()]
        elif cat_clean in ("fournitures", "materiel", "matériel"):
            cat_terms = ["fourniture", "materiel"]
        elif cat_clean in ("services", "service"):
            cat_terms = ["service"]
        elif cat_clean in ("travaux", "travail"):
            cat_terms = ["travaux"]
        else:
            cat_terms = [cat_clean]

    valid_intervals = []
    if urgency and urgency.strip() and urgency.strip().lower() != "all":
        raw_keys = [k.strip() for k in urgency.split(",") if k.strip()]
        valid_intervals = [URGENCY_RANGE_MAP[k] for k in raw_keys if k in URGENCY_RANGE_MAP]

    out: List[TenderFeedItem] = []
    for item in pool:
        dl = _parse_display_deadline(item.deadline_at)
        is_cancelled = item.decision_verdict == "ANNULÉ" or item.status in ("annule", "cancelled") or is_cancellation_notice(item.title, item.reference)
        is_closed = item.decision_verdict == "CLÔTURÉ" or (dl is not None and dl <= now)

        if is_open_only and (is_closed or is_cancelled):
            continue
        if status_filter == "closed" and not is_closed:
            continue
        if status_filter == "cancelled" and not is_cancelled:
            continue

        if region_terms:
            loc = f"{item.execution_location or ''} {item.normalized_region or ''}".lower()
            if not any(rt in loc for rt in region_terms):
                continue

        if seg_clean:
            item_seg = item.annexe4_segment
            if not item_seg:
                seg_code, _, _ = classify_tender_annexe4_segment(
                    item.title,
                    main_category=item.main_category,
                    segment_catalog=seg_cat_map,
                    cache=seg_cache,
                )
                item_seg = seg_code
            if item_seg != seg_clean:
                continue

        if cat_terms:
            mcat = (item.main_category or "").lower()
            if not any(ct in mcat for ct in cat_terms):
                continue

        if valid_intervals:
            if dl is None:
                continue
            matched_urg = False
            for min_days, max_days in valid_intervals:
                min_b = now + timedelta(days=min_days) if min_days > 0 else now
                if max_days is not None:
                    max_b = now + timedelta(days=max_days)
                    if min_b < dl <= max_b:
                        matched_urg = True
                        break
                elif dl > min_b:
                    matched_urg = True
                    break
            if not matched_urg:
                continue

        if pub_cutoff is not None:
            pub_dt = _parse_display_deadline(item.published_at)
            if pub_dt is None or pub_dt < pub_cutoff:
                continue

        if ao_type and ao_type.strip().lower() != "all":
            if not _matches_ao_type(item.ao_detail, ao_type):
                continue

        out.append(item)
    return out


_FRENCH_ACCENT_EQUIV = {
    "developpement": ["developpement", "développement"],
    "etude": ["etude", "étude", "etudes", "études"],
    "etudes": ["etudes", "études"],
    "systeme": ["systeme", "système"],
    "systemes": ["systemes", "systèmes"],
    "securite": ["securite", "sécurité"],
    "reseau": ["reseau", "réseau"],
    "reseaux": ["reseaux", "réseaux"],
    "materiel": ["materiel", "matériel"],
    "numerisation": ["numerisation", "numérisation"],
    "dematerialisation": ["dematerialisation", "dématérialisation"],
    "hebergement": ["hebergement", "hébergement"],
    "ingenierie": ["ingenierie", "ingénierie"],
    "geographique": ["geographique", "géographique"],
    "electronique": ["electronique", "électronique"],
    "decisionnel": ["decisionnel", "décisionnel"],
    "donnees": ["donnees", "données"],
    "interoperabilite": ["interoperabilite", "interopérabilité"],
    "etancheite": ["etancheite", "étanchéité"],
    "telecommunication": ["telecommunication", "télécommunication"],
}


def _expand_search_word_variants(word: str) -> List[str]:
    """Expands a search word to both accented and unaccented French variants."""
    import unicodedata
    w_low = word.strip().lower()
    plain = "".join(c for c in unicodedata.normalize("NFKD", w_low) if not unicodedata.combining(c))
    variants = {w_low, plain}
    if plain in _FRENCH_ACCENT_EQUIV:
        variants.update(_FRENCH_ACCENT_EQUIV[plain])
    return [v for v in variants if v]


@router.post("/recalculate-scores", status_code=202)
async def recalculate_scores_endpoint(
    profile_name: Optional[str] = Query(None, description="Specific profile ID or None for all profiles"),
    source_type: str = Query("all", description="bdc, ao, or all"),
    user: User = Depends(get_current_user),
):
    """
    Invalidates score caches immediately and offloads recalculation to the ARQ fast worker queue.
    Returns HTTP 202 with a trackable job_id so web workers never block or hit Cloudflare 524 timeouts.
    """
    if user.role == "viewer":
        raise HTTPException(status_code=403, detail="Permissions insuffisantes pour recalculer les scores.")
    if profile_name:
        if not user_can_access_profile(user, profile_name):
            raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_name}'.")
    elif not (getattr(user, "is_platform_admin", False) or user.role == "admin" or "*" in (user.allowed_profiles or [])):
        raise HTTPException(status_code=403, detail="Permissions insuffisantes pour recalculer tous les profils.")

    from src.core.redis_bus import QUEUE_FAST, bump_feed_cache_epoch, enqueue_job

    from src.core.tenant_context import use_tenant_context

    _STAGE23_CACHE = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", {})
    if isinstance(_STAGE23_CACHE, dict):
        _STAGE23_CACHE.clear()

    with use_tenant_context(user.tenant_id):
        if not profile_name or profile_name in ("all", "special_ai_hybrid", "software_data"):
            ai_matching_agent.invalidate_diagnosis(profile_id=profile_name)
        invalidate_feed_cache(profile_name, prewarm=False, tenant_id=user.tenant_id)
    await bump_feed_cache_epoch(profile_name, tenant_id=user.tenant_id)

    targets = _all_prewarm_targets(profile_name)
    if source_type in ("bdc", "ao"):
        targets = [(p, s) for p, s in targets if s == source_type]

    async def _local_fallback(job_id: str):
        from src.workers.tasks import task_recalculate_scores
        return await task_recalculate_scores(
            {"job_id": job_id},
            profile_name=profile_name,
            source_type=source_type,
            tenant_id=str(user.tenant_id),
        )

    job_meta = await enqueue_job(
        "task_recalculate_scores",
        profile_name=profile_name,
        source_type=source_type,
        tenant_id=str(user.tenant_id),
        queue_name=QUEUE_FAST,
        local_coro_factory=_local_fallback,
    )

    return {
        "status": "queued",
        "job_id": job_meta["job_id"],
        "queue": job_meta.get("queue_name", QUEUE_FAST),
        "backend": job_meta.get("backend", "arq"),
        "background": True,
        "recalculated": [f"{p}:{s}" for p, s in targets],
        "count": len(targets),
        "calculated_at": datetime.now(timezone.utc).isoformat(),
    }


async def _try_precomputed_profile_feed(
    *,
    session: AsyncSession,
    response: Response,
    profile_name: str,
    profile: CompanyProfileSchema,
    source_type: str,
    effective_min_score: float,
    region: Optional[str],
    category: Optional[str],
    urgency: Optional[str],
    published_within: Optional[str],
    status_filter: Optional[str],
    exclude_closed: bool,
    sort_by: str,
    limit: int,
    offset: int,
    slim: bool,
) -> Optional[List[TenderFeedItem]]:
    """
    DB-first fast path: queries precomputed `profile_matches` joined with `tenders` & `buyers`
    using SQL-level filtering, sorting, and LIMIT/OFFSET without loading `line_items` or
    re-scoring thousands of tenders in Python. Returns None if `profile_matches` is not yet populated.
    """
    from sqlalchemy import case, func
    try:
        prof_row = (
            await session.execute(
                select(CompanyProfile.id).where(
                    or_(
                        CompanyProfile.profile_name == profile.profile_name,
                        CompanyProfile.profile_name == profile_name,
                    )
                ).limit(1)
            )
        ).scalar_one_or_none()
        if not prof_row:
            return None

        now = datetime.now(timezone.utc)
        # Verify that profile_matches actually covers the active/open tenders for this source_type
        # (sync_avis_diagnoses_to_db may only have synced older/expired tenders).
        total_active_in_db = (
            await session.execute(
                select(func.count(Tender.portal_id)).where(
                    Tender.status == "active",
                    Tender.source_type == source_type,
                    Tender.deadline_at > now,
                )
            )
        ).scalar() or 0

        matched_active_count = (
            await session.execute(
                select(func.count(ProfileMatch.id))
                .join(Tender, ProfileMatch.tender_id == Tender.portal_id)
                .where(
                    ProfileMatch.profile_id == prof_row,
                    Tender.status == "active",
                    Tender.source_type == source_type,
                    Tender.deadline_at > now,
                )
            )
        ).scalar() or 0

        if matched_active_count == 0 or (total_active_in_db > 0 and matched_active_count < total_active_in_db):
            return None

        is_open_only = (status_filter == "open" or exclude_closed)
        if status_filter == "closed":
            status_cond = Tender.status.in_(["active", "closed", "awarded"])
        elif status_filter == "cancelled":
            status_cond = Tender.status.in_(["annule", "cancelled", "withdrawn", "infructueux"])
        else:
            status_cond = Tender.status == "active"

        base_filters = [
            ProfileMatch.profile_id == prof_row,
            status_cond,
            Tender.source_type == source_type,
        ]

        if is_open_only:
            base_filters.extend([
                Tender.deadline_at > now,
                ~Tender.title.ilike("%décision d'annulation%"),
                ~Tender.title.ilike("%decision d'annulation%"),
                ~Tender.title.ilike("%avis d'annulation%"),
            ])
        elif status_filter == "closed":
            base_filters.append(Tender.deadline_at <= now)

        if region and region != "all":
            region_list = [r.strip() for r in region.split(",") if r.strip() and r.strip().lower() != "all"]
            reg_clause = _build_region_sql_clause(region_list)
            if reg_clause is not None:
                base_filters.append(reg_clause)

        if category and category != "all":
            cat_clean = category.lower().strip()
            if cat_clean in ("both", "materiel_services", "fournitures_services", "materiel_service", "all_tech"):
                base_filters.append(Tender.main_category.in_(["Fournitures", "Services"]))
            elif "," in category:
                cats = [c.strip() for c in category.split(",") if c.strip()]
                base_filters.append(or_(*[Tender.main_category.ilike(f"%{c}%") for c in cats]))
            elif cat_clean in ("fournitures", "materiel", "matériel"):
                base_filters.append(or_(Tender.main_category.ilike("%Fourniture%"), Tender.main_category.ilike("%materiel%")))
            elif cat_clean in ("services", "service"):
                base_filters.append(Tender.main_category.ilike("%Service%"))
            elif cat_clean in ("travaux", "travail"):
                base_filters.append(Tender.main_category.ilike("%Travaux%"))
            else:
                base_filters.append(Tender.main_category.ilike(f"%{category}%"))

        if urgency and urgency.strip() and urgency.strip().lower() != "all":
            raw_keys = [k.strip() for k in urgency.split(",") if k.strip()]
            valid_intervals = [URGENCY_RANGE_MAP[k] for k in raw_keys if k in URGENCY_RANGE_MAP]
            if valid_intervals:
                iv_conds = []
                for min_days, max_days in valid_intervals:
                    min_b = now + timedelta(days=min_days) if min_days > 0 else now
                    if max_days is not None:
                        iv_conds.append(and_(Tender.deadline_at > min_b, Tender.deadline_at <= now + timedelta(days=max_days)))
                    else:
                        iv_conds.append(Tender.deadline_at > min_b)
                if iv_conds:
                    base_filters.append(or_(*iv_conds))

        pw_val = (published_within or "all").strip().lower()
        if pw_val in ("24h", "48h", "7d", "1w"):
            delta = timedelta(hours=24) if pw_val == "24h" else (timedelta(hours=48) if pw_val == "48h" else timedelta(days=7))
            base_filters.append(Tender.published_at >= (now - delta))

        # Single aggregate query for header badges
        stats_row = (
            await session.execute(
                select(
                    func.count(ProfileMatch.id),
                    func.count(case((ProfileMatch.overall_score >= 80, 1))),
                    func.count(case((ProfileMatch.overall_score >= 50, 1))),
                )
                .join(Tender, ProfileMatch.tender_id == Tender.portal_id)
                .where(*base_filters)
            )
        ).first()

        total_candidates = int(stats_row[0] or 0) if stats_row else 0
        count_ge_80 = int(stats_row[1] or 0) if stats_row else 0
        count_ge_50 = int(stats_row[2] or 0) if stats_row else 0

        if effective_min_score > 0:
            base_filters.append(ProfileMatch.overall_score >= effective_min_score)

        order_map = {
            "ai_score_desc": (desc(ProfileMatch.overall_score), desc(Tender.portal_id)),
            "ai_score_asc": (ProfileMatch.overall_score.asc(), desc(Tender.portal_id)),
            "priority_desc": (desc(func.coalesce(ProfileMatch.overall_score, 0)), desc(Tender.portal_id)),
            "ai_score_asc": (func.coalesce(ProfileMatch.ai_matching_rate, 0).asc(), ProfileMatch.overall_score.asc(), Tender.portal_id.asc()),
            "score_asc": (ProfileMatch.overall_score.asc(), func.coalesce(ProfileMatch.ai_matching_rate, 0).asc(), Tender.portal_id.asc()),
            "deadline_asc": (Tender.deadline_at.asc(), desc(ProfileMatch.overall_score)),
            "deadline_desc": (desc(Tender.deadline_at), desc(ProfileMatch.overall_score)),
            "items_desc": (desc(Tender.line_item_count), desc(ProfileMatch.overall_score)),
            "items_asc": (Tender.line_item_count.asc(), desc(ProfileMatch.overall_score)),
            "estimation_desc": (desc(func.coalesce(AoDetail.estimation_mad, -1)), desc(ProfileMatch.overall_score), desc(Tender.portal_id)),
            "estimation_asc": (func.coalesce(AoDetail.estimation_mad, 999999999999).asc(), desc(ProfileMatch.overall_score), desc(Tender.portal_id)),
            "id_desc": (desc(Tender.portal_id),),
            "id_asc": (Tender.portal_id.asc(),),
        }
        order_clauses = order_map.get(sort_by or "score_desc", (desc(ProfileMatch.overall_score), desc(func.coalesce(ProfileMatch.ai_matching_rate, 0)), desc(Tender.portal_id)))

        # Select ONLY scalar columns needed for feed cards (zero LineItem loading!)
        cols = [
            Tender.portal_id,
            Tender.source_type,
            Tender.reference,
            Tender.title,
            Buyer.official_name,
            Tender.execution_location,
            Tender.main_category,
            Tender.published_at,
            Tender.deadline_at,
            Tender.status,
            Tender.line_item_count,
            ProfileMatch.overall_score,
            ProfileMatch.decision_recommendation,
            ProfileMatch.ai_diagnosis,
            ProfileMatch.xyz_evaluation,
            Tender.normalized_region,
            Tender.normalized_city,
            Tender.attachment_available,
        ]
        page_stmt = (
            select(*cols)
            .join(Tender, ProfileMatch.tender_id == Tender.portal_id)
            .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
        )
        if sort_by in ("estimation_desc", "estimation_asc"):
            page_stmt = page_stmt.outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
        page_stmt = (
            page_stmt
            .where(*base_filters)
            .order_by(*order_clauses)
            .offset(offset)
            .limit(limit)
        )
        rows = (await session.execute(page_stmt)).all()

        ao_ids = [int(r[0]) for r in rows if (r[1] or "bdc") == "ao"]
        ao_titles_map = {int(r[0]): (r[3] or "") for r in rows if (r[1] or "bdc") == "ao"}
        ao_details_map: Dict[int, Dict[str, Any]] = {}
        if ao_ids:
            from src.ingestion.ao.dce_inbox import load_ao_extra_cache
            ao_res = await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(ao_ids)))
            for aod in ao_res.scalars().all():
                pid_int = int(aod.tender_id)
                extra = load_ao_extra_cache(pid_int)
                ao_details_map[pid_int] = _serialize_ao_detail_dict(
                    aod,
                    extra,
                    slim=slim,
                    tender_title=ao_titles_map.get(pid_int, ""),
                )

        aligned_ids = set(feedback_manager.get_aligned_portal_ids(profile_name))
        misaligned_ids = set(feedback_manager.get_misaligned_portal_ids(profile_name))

        items: List[TenderFeedItem] = []
        for r in rows:
            pid = int(r[0])
            t_src = r[1] or "bdc"
            ao_info = ao_details_map.get(pid)
            p_url = (
                ao_info["portal_detail_url"]
                if (t_src == "ao" and ao_info and ao_info.get("portal_detail_url"))
                else f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{pid}"
            )
            align_fb = "aligned" if pid in aligned_ids else ("misaligned" if pid in misaligned_ids else None)
            ai_diag_raw = r[13]
            xyz_raw = r[14]
            if slim and isinstance(xyz_raw, dict):
                xyz_raw = {k: v for k, v in xyz_raw.items() if k not in ("cps_findings", "attention_drivers")}
            prio_tier = (
                xyz_raw.get("priority_tier")
                if isinstance(xyz_raw, dict) and xyz_raw.get("priority_tier")
                else ("P1" if float(r[11] or 0.0) >= 70.0 else ("P2" if float(r[11] or 0.0) >= 45.0 else "P3"))
            )
            prio_score = (
                float(xyz_raw["opportunity_score"])
                if isinstance(xyz_raw, dict) and xyz_raw.get("opportunity_score") is not None
                else float(r[11] or 0.0)
            )
            if isinstance(ai_diag_raw, dict):
                ai_diag_raw = {**ai_diag_raw, "matching_rate": float(r[11] or 0.0)}
            est_amt = (
                float(ao_info["estimation_mad"])
                if (ao_info and ao_info.get("estimation_mad") is not None)
                else None
            )
            items.append(
                TenderFeedItem(
                    portal_id=pid,
                    source_type=t_src,
                    reference=r[2],
                    title=r[3],
                    buyer_name=r[4] or "Acheteur Inconnu",
                    execution_location=r[5] or "Maroc (National)",
                    normalized_city=r[16] or None,
                    normalized_region=r[15] or r[16] or None,
                    main_category=r[6],
                    published_at=_format_morocco_dt(r[7]),
                    deadline_at=_format_morocco_dt(r[8]),
                    status=r[9],
                    match_score=float(r[11] or 0.0),
                    decision_verdict=r[12] or "CONSIDER",
                    priority_tier=prio_tier,
                    priority_score=round(prio_score, 1),
                    attachment_available=bool(r[17]),
                    estimated_amount=est_amt,
                    line_item_count=int(r[10] or 0),
                    portal_url=p_url,
                    alignment_feedback=align_fb,
                    ai_matching=ai_diag_raw,
                    xyz_evaluation=xyz_raw,
                    ao_detail=ao_info,
                )
            )

        await attach_dedicated_risk_to_items(session, items)
        response.headers["X-Score-Cache"] = "DB-PRECOMPUTED"
        response.headers["X-Total-Count"] = str(total_candidates)
        response.headers["X-Count-Ge-80"] = str(count_ge_80)
        response.headers["X-Count-Ge-50"] = str(count_ge_50)
        response.headers["X-Count-Aligned"] = str(len(aligned_ids))
        response.headers["X-Count-Studio-Studied"] = "0"
        response.headers["X-Count-Studio-Go"] = "0"
        return items
    except Exception as e:
        logger.debug(f"Precomputed feed fast-path skipped ({profile_name}): {e}")
        return None


@router.get("/feed", response_model=List[TenderFeedItem])
async def get_tender_feed(
    response: Response,
    profile_name: str = Query("it_hardware", description="Profile configuration to score against"),
    min_score: float = Query(0.0, description="Minimum overall alignment score (0-100)"),
    search: Optional[str] = Query(None, description="Search keyword in title, reference, or line items"),
    buyer_id: Optional[str] = Query(None, description="Filter strictly by Buyer UUID"),
    region: Optional[str] = Query(None, description="Filter by location/region"),
    category: Optional[str] = Query(None, description="Filter by category (Fournitures, Services, etc.)"),
    segment: Optional[str] = Query(None, description="Filter by Annexe 4 segment code (e.g. annexe4_fourn_it_logiciels)"),
    urgency: Optional[str] = Query(None, description="Urgency / Deadline filter ('1d', '2d', '3d', '4d', '1w', '2w', '1m', 'urgent_24h', 'urgent_48h')"),
    published_within: Optional[str] = Query("all", description="Launch recency filter ('all', '24h', '48h', '7d')"),
    status_filter: Optional[str] = Query("all", description="Status filter: 'all', 'open' (eliminate closed), 'closed'"),
    status: Optional[str] = Query(None, description="Alias for status_filter ('active'/'open', 'closed', 'cancelled', 'all')"),
    alignment_filter: Optional[str] = Query("all", description="Filter by expert alignment: 'all', 'aligned' (confirmés alignés), 'misaligned', 'unreviewed')"),
    studio_filter: Optional[str] = Query("all", description="Filter by Antigravity Studio diagnosis: 'all', 'studied', 'pending', 'p1', 'p2', 'go', 'consider', 'nogo'"),
    integrity_filter: Optional[str] = Query("all", description="Forensic integrity filter: 'all', 'hide_arranged', 'suspects_only'"),
    ao_type: Optional[str] = Query("all", description="Filter by Decree 2-22-431 AO type (cadre, reconductible, tranches_conditionnelles, conception_realisation, alloti, lot_unique, dialogue_competitif, offre_spontanee, ordinaire, non_determine)"),
    fast_preview: bool = Query(False, description="Fast cold-start preview mode returning top nearest tenders immediately without full-pool lock"),
    slim: bool = Query(False, description="Omit heavy nested arrays for faster list rendering"),
    exclude_closed: bool = Query(False, description="Whether to eliminate closed/expired offers"),
    sort_by: Optional[str] = Query("score_desc", description="Sort criteria (score_desc, score_asc, ai_score_desc, ai_score_asc, deadline_asc, deadline_desc, items_desc, items_asc, id_desc, id_asc)"),
    source_type: str = Query("bdc", pattern="^(bdc|ao|all)$", description="Filter by tender type: 'bdc' (default), 'ao', or 'all'"),
    role: Optional[str] = Query("admin", description="Current user role for RBAC scoping"),
    limit: int = Query(2500, ge=1, le=5000),
    offset: int = Query(0, ge=0, description="Pagination offset into the sorted feed"),
    request: Request = None,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
):
    """
    Returns dynamically filtered, ranked active procurement opportunities
    scored against the selected profile and scoped by user role & profile RBAC.
    """
    from fastapi.params import Param as _FastAPIParam

    def _q(val: Any) -> Any:
        return val.default if isinstance(val, _FastAPIParam) else val

    profile_name = _q(profile_name)
    min_score = _q(min_score)
    search = _q(search)
    buyer_id = (_q(buyer_id) or "").strip() or None
    region = _q(region)
    category = _q(category)
    segment = _q(segment)
    urgency = _q(urgency)
    published_within = _q(published_within)
    status_filter = _q(status_filter)
    status_alias = (_q(status) or "").strip().lower()
    if status_alias and (not status_filter or str(status_filter).strip().lower() == "all"):
        if status_alias in ("active", "open", "en_cours", "ouvert"):
            status_filter = "open"
        elif status_alias in ("closed", "cloture", "expired", "expire"):
            status_filter = "closed"
        elif status_alias in ("cancelled", "annule", "withdrawn"):
            status_filter = "cancelled"
        elif status_alias == "all":
            status_filter = "all"
    alignment_filter = _q(alignment_filter)
    studio_filter = _q(studio_filter)
    integrity_filter = (_q(integrity_filter) or "all").lower()
    ao_type = (_q(ao_type) or "all").strip().lower()
    fast_preview = bool(_q(fast_preview))
    slim = bool(_q(slim))
    exclude_closed = _q(exclude_closed)
    sort_by = _q(sort_by)
    source_type = _q(source_type)
    role = _q(role)
    limit = _q(limit)
    offset = _q(offset)

    if not user_can_access_profile(user, profile_name):
        raise HTTPException(
            status_code=403,
            detail=f"Accès refusé : votre compte ({user.role}) n'est pas autorisé à consulter le profil '{profile_name}'."
        )

    effective_role = role if user.role == "admin" else user.role
    is_all_sectors = bool(profile_name and profile_name.lower().strip() in ("all", "tous", "all_sectors", "*"))
    if is_all_sectors:
        profile = ALL_SECTORS_PROFILE
    else:
        try:
            profile = load_profile(profile_name, tenant_id=user.tenant_id)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"Profile '{profile_name}' not found")

    scoring_engine = ScoringCascadeEngine()

    # RBAC Enforcement: Viewers only see curated high-confidence opportunities (>=75% GO),
    # unless an explicit search query is provided (user direct keyword search is mandatory)
    effective_min_score = min_score if (search and search.strip()) else (max(min_score, 75.0) if effective_role == "viewer" else min_score)

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    search_clean = (search or "").strip().lower()
    has_search = bool(search_clean) or bool(buyer_id)
    seg_clean = (segment or "").strip()
    if seg_clean.lower() in ("all", "tous"):
        seg_clean = ""
    has_segment = bool(seg_clean)
    use_active_pool_cache = (status_filter not in ("closed", "cancelled"))
    tid_str = _active_feed_tid_str(getattr(user, "tenant_id", None))

    base_key = (tid_str, profile_name, source_type)
    if use_cache:
        from src.core.redis_bus import get_feed_cache_epoch
        cur_feed_epoch = await get_feed_cache_epoch(profile_name, tenant_id=tid_str)
        response.headers["X-Bergag-Feed-Epoch"] = cur_feed_epoch
        epoch_key = (tid_str, profile_name)
        prev_epoch = _FEED_EPOCH_MEM.get(epoch_key)
        if prev_epoch is not None and prev_epoch != cur_feed_epoch:
            invalidate_feed_cache(profile_name, prewarm=False, tenant_id=tid_str)
        _FEED_EPOCH_MEM[epoch_key] = cur_feed_epoch
    else:
        response.headers["X-Bergag-Feed-Epoch"] = "test"
    cache_key = (
        (tid_str, "search", profile_name, source_type, search_clean, buyer_id or "", region or "all", category or "all", seg_clean or "all", urgency or "all", published_within or "all", status_filter or "all", ao_type or "all", bool(exclude_closed))
        if (has_search or has_segment or not use_active_pool_cache)
        else base_key
    )

    if use_cache and use_active_pool_cache and not has_search and not has_segment and not is_all_sectors and source_type in ("bdc", "ao") and (alignment_filter or "all") == "all" and (studio_filter or "all") == "all" and integrity_filter == "all" and ao_type == "all":
        precomputed_items = await _try_precomputed_profile_feed(
            session=session,
            response=response,
            profile_name=profile_name,
            profile=profile,
            source_type=source_type,
            effective_min_score=effective_min_score,
            region=region,
            category=category,
            urgency=urgency,
            published_within=published_within,
            status_filter=status_filter,
            exclude_closed=exclude_closed,
            sort_by=sort_by or "score_desc",
            limit=limit,
            offset=offset,
            slim=slim,
        )
        if precomputed_items is not None:
            if effective_role == "viewer":
                for it in precomputed_items:
                    it.dedicated_risk = None
            return precomputed_items

    scored_items: Optional[List[TenderFeedItem]] = None
    if use_cache and not has_search and source_type == "all":
        # Reuse the prewarmed/disk-cached ('profile', 'bdc') and ('profile', 'ao') pools
        # instead of computing a separate cold ('profile', 'all') full-DB query.
        sub_limit = max(offset + limit, 300) if (urgency or published_within != "all" or region or category or has_segment) else max(offset + limit, 500)
        merged_pool: List[TenderFeedItem] = []
        for sub_src in ("bdc", "ao"):
            sub_items = await get_tender_feed(
                response=response,
                profile_name=profile_name,
                min_score=0.0,
                search=None,
                region=region,
                category=category,
                segment=seg_clean or None,
                urgency=urgency,
                published_within=published_within,
                status_filter=status_filter,
                alignment_filter=alignment_filter,
                studio_filter=studio_filter,
                ao_type=ao_type,
                exclude_closed=exclude_closed,
                sort_by="score_desc",
                source_type=sub_src,
                role=effective_role,
                limit=sub_limit,
                offset=0,
                session=session,
                user=user,
            )
            merged_pool.extend(sub_items or [])
        scored_items = merged_pool

    if use_cache and scored_items is None:
        if has_search or not use_active_pool_cache:
            if cache_key in _FEED_SCORED_CACHE:
                ts, cached_list = _FEED_SCORED_CACHE[cache_key]
                if (_time.monotonic() - ts) < FEED_CACHE_TTL_SECONDS:
                    scored_items = list(cached_list)
        else:
            base_pool: Optional[List[TenderFeedItem]] = None
            disk_path = _safe_cache_filename(profile_name, source_type, tenant_id=tid_str)
            disk_exists = disk_path.exists()
            disk_mtime = disk_path.stat().st_mtime if disk_exists else None

            if base_key in _FEED_SCORED_CACHE:
                ts, cached_list = _FEED_SCORED_CACHE[base_key]
                mem_mtime = _FEED_DISK_MTIMES.get(base_key)
                # Cross-process coherence: if mp_worker updated or deleted the disk cache, reload/recompute
                if disk_exists and mem_mtime is not None and disk_mtime is not None and disk_mtime > mem_mtime:
                    _FEED_SCORED_CACHE.pop(base_key, None)
                elif not disk_exists and mem_mtime is not None:
                    _FEED_SCORED_CACHE.pop(base_key, None)
                    _FEED_DISK_MTIMES.pop(base_key, None)
                elif (_time.monotonic() - ts) < FEED_CACHE_TTL_SECONDS:
                    base_pool = cached_list

            if base_pool is None:
                disk_pool = _load_disk_feed_cache(profile_name, source_type, tenant_id=tid_str)
                if disk_pool is not None:
                    _FEED_SCORED_CACHE[base_key] = (_time.monotonic(), disk_pool)
                    if disk_mtime is not None:
                        _FEED_DISK_MTIMES[base_key] = disk_mtime
                    base_pool = disk_pool
            if base_pool is None:
                redis_pool = await _load_redis_feed_cache(
                    cur_feed_epoch if use_cache else "test",
                    profile_name,
                    source_type,
                    tenant_id=tid_str,
                )
                if redis_pool is not None:
                    _FEED_SCORED_CACHE[base_key] = (_time.monotonic(), redis_pool)
                    base_pool = redis_pool
            if base_pool is not None:
                response.headers["X-Score-Cache"] = "HIT"
                scored_items = _filter_scored_pool(
                    base_pool,
                    region=region,
                    category=category,
                    urgency=urgency,
                    status_filter=status_filter,
                    exclude_closed=exclude_closed,
                    published_within=published_within,
                    ao_type=ao_type,
                    segment=seg_clean or None,
                )

    pw_req = (published_within or "all").strip().lower()
    fast_scoped_recency = (not has_search) and use_active_pool_cache and (pw_req in ("24h", "48h", "7d", "1w"))
    fast_pw_key = (tid_str, profile_name, source_type, "pw", pw_req)

    if use_cache and scored_items is None and fast_scoped_recency and fast_pw_key in _FEED_SCORED_CACHE:
        ts_pw, cached_pw_pool = _FEED_SCORED_CACHE[fast_pw_key]
        if (_time.monotonic() - ts_pw) < 120.0:
            response.headers["X-Score-Cache"] = f"HIT-{pw_req.upper()}"
            scored_items = _filter_scored_pool(
                cached_pw_pool,
                region=region,
                category=category,
                urgency=urgency,
                status_filter=status_filter,
                exclude_closed=exclude_closed,
                published_within=published_within,
                ao_type=ao_type,
                segment=seg_clean or None,
            )

    if scored_items is None:
        import asyncio
        # When user requests <24h/<48h/<7d and the 24h pool isn't cached yet, don't block on a full-DB prewarm lock;
        # instead run a fast SQL-scoped query on recent tenders and warm the full pool in the background.
        lock = _FEED_COMPUTE_LOCKS.setdefault(cache_key, asyncio.Lock()) if (use_cache and not fast_scoped_recency and not fast_preview) else None
        if lock is not None:
            await lock.acquire()
        try:
            # Re-check cache after acquiring single-flight lock
            if use_cache and use_active_pool_cache and not has_search and base_key in _FEED_SCORED_CACHE:
                ts, cached_list = _FEED_SCORED_CACHE[base_key]
                if (_time.monotonic() - ts) < FEED_CACHE_TTL_SECONDS:
                    scored_items = _filter_scored_pool(
                        cached_list,
                        region=region,
                        category=category,
                        urgency=urgency,
                        status_filter=status_filter,
                        exclude_closed=exclude_closed,
                        published_within=published_within,
                        ao_type=ao_type,
                        segment=seg_clean or None,
                    )

            if scored_items is None:
                t_start_sql = _time.monotonic()
                # Build candidate selection query
                stmt = (
                    select(Tender)
                    .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                )
                is_open_only_q = (status_filter == "open" or exclude_closed)
                if status_filter == "closed":
                    stmt = stmt.where(Tender.status.in_(["active", "closed", "awarded"]))
                elif status_filter != "cancelled":
                    if has_search and not is_open_only_q:
                        stmt = stmt.where(Tender.status.in_(["active", "closed", "awarded"]))
                    else:
                        stmt = stmt.where(Tender.status == "active")
                if source_type != "all":
                    stmt = stmt.where(Tender.source_type == source_type)
                # Hide deduplicated child AO notices (result copies / superseded relaunches) from list views
                # while keeping direct lookup by exact portal_id working.
                if not (search and search.strip().lstrip("#").strip().isdigit()):
                    stmt = stmt.where(Tender.canonical_tender_id.is_(None))
                if buyer_id:
                    try:
                        import uuid as _uuid_mod
                        stmt = stmt.where(Tender.buyer_id == _uuid_mod.UUID(buyer_id))
                    except (ValueError, TypeError):
                        return []

                if fast_scoped_recency:
                    now_utc = datetime.now(timezone.utc)
                    pw_delta = timedelta(hours=24) if pw_req == "24h" else (timedelta(hours=48) if pw_req == "48h" else timedelta(days=7))
                    stmt = stmt.where(Tender.published_at >= (now_utc - pw_delta))

                if search and search.strip():
                    search_raw = search.strip()
                    clean_id_str = search_raw.lstrip('#').strip()

                    if clean_id_str.isdigit():
                        stmt = stmt.where(
                            or_(
                                Tender.portal_id == int(clean_id_str),
                                Tender.reference.ilike(f"%{clean_id_str}%")
                            )
                        )
                    else:
                        search_words = [w for w in search_raw.split() if w.strip()]
                        if search_words:
                            def _esc_like(s: str) -> str:
                                return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

                            word_clauses = []
                            for w in search_words:
                                expanded = set(_expand_search_word_variants(w))
                                # Unify straight and curly apostrophes
                                for v in list(expanded):
                                    if "'" in v:
                                        expanded.add(v.replace("'", "’"))
                                    if "’" in v:
                                        expanded.add(v.replace("’", "'"))
                                w_patterns = [f"%{_esc_like(variant)}%" for variant in expanded]
                                variant_ors = []
                                for w_pattern in w_patterns:
                                    variant_ors.extend([
                                        Tender.title.ilike(w_pattern, escape="\\"),
                                        Tender.reference.ilike(w_pattern, escape="\\"),
                                        Tender.execution_location.ilike(w_pattern, escape="\\"),
                                    ])
                                # Collapse all word variants into 1 Buyer subquery & 1 LineItem subquery
                                # instead of N correlated EXISTS scans (prevents >25s timeout on 'reseau').
                                buyer_match_subq = select(Buyer.id).where(
                                    or_(*[Buyer.official_name.ilike(p, escape="\\") for p in w_patterns])
                                )
                                line_match_subq = select(LineItem.tender_id).where(
                                    or_(*[
                                        or_(
                                            LineItem.designation.ilike(p, escape="\\"),
                                            LineItem.technical_specs.ilike(p, escape="\\"),
                                        )
                                        for p in w_patterns
                                    ])
                                )
                                variant_ors.append(Tender.buyer_id.in_(buyer_match_subq))
                                variant_ors.append(Tender.portal_id.in_(line_match_subq))
                                word_clauses.append(or_(*variant_ors))
                            stmt = stmt.where(and_(*word_clauses))
                elif not is_all_sectors:
                    # High-recall pre-filter across title, prestation_type, AND line_items
                    candidate_kws = extract_profile_candidate_keywords(profile)
                    aligned_ids = list(feedback_manager.get_aligned_portal_ids(profile_name))

                    if candidate_kws:
                        title_conditions = [Tender.title.ilike(f"%{kw}%") for kw in candidate_kws[:40]]
                        prestation_conditions = [Tender.prestation_type.ilike(f"%{kw}%") for kw in candidate_kws[:25]]
                        line_item_conditions = [LineItem.designation.ilike(f"%{kw}%") for kw in candidate_kws[:20]]
                        line_item_subq = select(LineItem.tender_id).where(or_(*line_item_conditions))
                        match_conditions = [
                            *title_conditions,
                            *prestation_conditions,
                            Tender.portal_id.in_(line_item_subq),
                        ]
                        if aligned_ids:
                            match_conditions.append(Tender.portal_id.in_(aligned_ids))

                        stmt = stmt.where(or_(*match_conditions))
                    elif aligned_ids:
                        stmt = stmt.where(Tender.portal_id.in_(aligned_ids))

                    profile_prestation_str = " ".join(getattr(profile.macro_filters, "prestation_types", [])).lower()
                    profile_cat_str = " ".join([getattr(c, "label", "") for c in getattr(profile, "catalog", [])]).lower()
                    combined_profile_terms = f"{profile_prestation_str} {profile_cat_str}"

                    disjoint_candidates = ["transport", "engin", "citerne", "gardiennage", "denree", "denrée", "terrassement", "gardien"]
                    for dp in disjoint_candidates:
                        if dp not in combined_profile_terms:
                            stmt = stmt.where(
                                or_(
                                    Tender.prestation_type.is_(None),
                                    ~Tender.prestation_type.ilike(f"%{dp}%"),
                                )
                            )

                    neg_kws = getattr(profile.negative_constraints, "keywords", [])
                    if neg_kws:
                        for nkw in neg_kws[:15]:
                            if len(nkw) >= 4:
                                stmt = stmt.where(~Tender.title.ilike(f"%{nkw}%"))

                if has_search or not use_cache or not use_active_pool_cache:
                    if region and region != "all":
                        region_list = [r.strip() for r in region.split(",") if r.strip() and r.strip().lower() != "all"]
                        reg_clause = _build_region_sql_clause(region_list)
                        if reg_clause is not None:
                            stmt = stmt.where(reg_clause)

                    if category and category != "all":
                        cat_clean = category.lower().strip()
                        if cat_clean in ("both", "materiel_services", "fournitures_services", "materiel_service", "all_tech"):
                            stmt = stmt.where(Tender.main_category.in_(["Fournitures", "Services"]))
                        elif "," in category:
                            cats = [c.strip() for c in category.split(",") if c.strip()]
                            stmt = stmt.where(or_(*[Tender.main_category.ilike(f"%{c}%") for c in cats]))
                        elif cat_clean in ("fournitures", "materiel", "matériel"):
                            stmt = stmt.where(or_(Tender.main_category.ilike("%Fourniture%"), Tender.main_category.ilike("%materiel%")))
                        elif cat_clean in ("services", "service"):
                            stmt = stmt.where(Tender.main_category.ilike("%Service%"))
                        elif cat_clean in ("travaux", "travail"):
                            stmt = stmt.where(Tender.main_category.ilike("%Travaux%"))
                        else:
                            stmt = stmt.where(Tender.main_category.ilike(f"%{category}%"))

                now = datetime.now(timezone.utc)
                is_open_only = (status_filter == "open" or exclude_closed)

                if has_search or not use_cache or not use_active_pool_cache:
                    if is_open_only:
                        stmt = stmt.where(
                            Tender.deadline_at > now,
                            Tender.status != "annule",
                            Tender.status != "cancelled",
                            ~Tender.title.ilike("%décision d'annulation%"),
                            ~Tender.title.ilike("%decision d'annulation%"),
                            ~Tender.title.ilike("%avis d'annulation%"),
                        )
                    elif status_filter == "closed":
                        stmt = stmt.where(Tender.deadline_at <= now)
                    elif status_filter == "cancelled":
                        stmt = stmt.where(
                            or_(
                                Tender.status.in_(["annule", "cancelled"]),
                                Tender.title.ilike("%décision d'annulation%"),
                                Tender.title.ilike("%decision d'annulation%"),
                                Tender.title.ilike("%avis d'annulation%"),
                            )
                        )

                    if urgency and urgency.strip() and urgency.strip().lower() != "all":
                        raw_keys = [k.strip() for k in urgency.split(",") if k.strip()]
                        valid_intervals = [URGENCY_RANGE_MAP[k] for k in raw_keys if k in URGENCY_RANGE_MAP]

                        if valid_intervals:
                            interval_conditions = []
                            for min_days, max_days in valid_intervals:
                                min_boundary = now + timedelta(days=min_days) if min_days > 0 else now
                                if max_days is not None:
                                    max_boundary = now + timedelta(days=max_days)
                                    interval_conditions.append(
                                        and_(Tender.deadline_at > min_boundary, Tender.deadline_at <= max_boundary)
                                    )
                                else:
                                    interval_conditions.append(Tender.deadline_at > min_boundary)

                            if interval_conditions:
                                stmt = stmt.where(or_(*interval_conditions))

                # Always exclude expired tenders when open-only is requested (even with search),
                # and exclude ancient expired tenders from the active prewarm pool so historical
                # BDCs (status='active' in DB) never crowd out the 3,500-row LIMIT.
                if is_open_only_q:
                    stmt = stmt.where(Tender.deadline_at > now)
                elif status_filter != "closed" and status_filter != "cancelled" and not has_search:
                    cutoff_dt = now if (fast_preview or is_open_only) else (now - timedelta(days=14))
                    stmt = stmt.where(Tender.deadline_at >= cutoff_dt)

                pool_limit = (
                    min(max(limit * 2, 24), 45)
                    if fast_preview
                    else (1200 if source_type == "ao" else 3500)
                )
                stmt = stmt.order_by(Tender.deadline_at.asc()).limit(pool_limit)

                res = await session.execute(stmt)
                tenders = res.scalars().all()

                if request is not None and await request.is_disconnected():
                    return []

                ao_ids = [t.portal_id for t in tenders if getattr(t, "source_type", "bdc") == "ao"]
                ao_titles_map = {t.portal_id: (t.title or "") for t in tenders if getattr(t, "source_type", "bdc") == "ao"}
                ao_details_map: Dict[int, Dict[str, Any]] = {}
                if ao_ids:
                    from src.ingestion.ao.dce_inbox import load_ao_extra_cache

                    ao_res = await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(ao_ids)))
                    for aod in ao_res.scalars().all():
                        pid_int = int(aod.tender_id)
                        extra = load_ao_extra_cache(pid_int)
                        ao_details_map[pid_int] = _serialize_ao_detail_dict(
                            aod,
                            extra,
                            slim=False,
                            tender_title=ao_titles_map.get(pid_int, ""),
                        )

                # Preload alignment feedback for all sectors or specific profile
                if is_all_sectors:
                    aligned_ids = set()
                    misaligned_ids = set()
                    all_profs = [p.profile_id for p in load_all_profiles()] + ["all"]
                    for p_id in all_profs:
                        aligned_ids.update(feedback_manager.get_aligned_portal_ids(p_id))
                        misaligned_ids.update(feedback_manager.get_misaligned_portal_ids(p_id))
                else:
                    aligned_ids = set(feedback_manager.get_aligned_portal_ids(profile_name))
                    misaligned_ids = set(feedback_manager.get_misaligned_portal_ids(profile_name))

                # Score all candidates against profile
                scored_items = []
                new_ai_computed = False
                for idx, t in enumerate(tenders):
                    if idx % 50 == 49:
                        if request is not None and await request.is_disconnected():
                            return []
                        await asyncio.sleep(0)
                    tender_dict = {
                        "portal_id": t.portal_id,
                        "reference": t.reference,
                        "title": t.title,
                        "buyer_name": t.buyer.official_name if t.buyer else "Inconnu",
                        "execution_location": t.execution_location,
                        "main_category": t.main_category,
                        "prestation_type": t.prestation_type,
                        "published_at": t.published_at.isoformat() if t.published_at else "",
                        "deadline_at": t.deadline_at.isoformat() if t.deadline_at else "",
                        "status": t.status,
                        "line_items": [
                            {
                                "item_order": item.item_order,
                                "designation": item.designation,
                                "technical_specs": item.technical_specs,
                                "unit": item.unit,
                                "quantity": float(item.quantity) if item.quantity is not None else 1.0,
                                "tva_rate": float(item.tva_rate or 20.0),
                                "warranty_required": item.warranty_required
                            }
                            for item in t.line_items
                        ],
                        "source_type": getattr(t, "source_type", "bdc") or "bdc",
                        "ao_detail": ao_details_map.get(t.portal_id),
                    }

                    # Deep AI diagnosis calibrated per active sector profile + feedback (defer disk write until loop ends)
                    ai_diag = ai_matching_agent.get_cached_diagnosis(t.portal_id, profile_id=profile_name)
                    if ai_diag is None:
                        ai_diag = ai_matching_agent.diagnose_tender_dict(
                            tender_dict,
                            persist=False,
                            profile=None if is_all_sectors else profile,
                            profile_id=profile_name,
                        )
                        new_ai_computed = True

                    if is_all_sectors:
                        hours_left = (t.deadline_at - now).total_seconds() / 3600.0 if t.deadline_at else 999.0
                        is_urgent = 0 < hours_left < 24.0

                        user_feedback = None
                        if t.portal_id in aligned_ids:
                            user_feedback = "aligned"
                        elif t.portal_id in misaligned_ids:
                            user_feedback = "misaligned"

                        if t.status in ("annule", "annulé", "cancelled") or is_cancellation_notice(t.title, t.reference):
                            decision_verdict = "ANNULÉ"
                            overall_score = 0.0
                        elif hours_left <= 0:
                            decision_verdict = "CLÔTURÉ"
                            overall_score = 0.0
                        elif user_feedback == "misaligned":
                            decision_verdict = "NO-GO"
                            overall_score = 20.0
                        elif user_feedback == "aligned":
                            decision_verdict = "GO"
                            overall_score = 100.0
                        elif is_urgent:
                            decision_verdict = "CONSIDER"
                            overall_score = 75.0
                        else:
                            decision_verdict = "GO"
                            overall_score = 100.0

                        alignment_feedback = user_feedback
                        from src.engine.antigravity_study import antigravity_study_manager
                        from src.engine.cps_extractor import CPSDeterministicExtractor
                        from src.engine.opportunity_xyz import OpportunityXYZEngine, OpportunityXYZResult, AttentionDriver

                        ag_rec = antigravity_study_manager.get_study(t.portal_id)
                        ag_study_dict = ag_rec.model_dump() if ag_rec else None
                        if ag_rec and decision_verdict not in ("CLÔTURÉ", "ANNULÉ"):
                            overall_score = round(ag_rec.opportunity_score, 1)
                            decision_verdict = ag_rec.verdict
                            xyz_eval = OpportunityXYZResult(
                                opportunity_score=ag_rec.opportunity_score,
                                technical_fit_x=ag_rec.technical_fit_x or overall_score,
                                commercial_value_y=ag_rec.commercial_value_y or 55.0,
                                win_probability_z=ag_rec.win_probability_z or 70.0,
                                priority_tier=ag_rec.priority_tier,
                                attention_drivers=[
                                    AttentionDriver(axis="X", impact="EXPERT", label="Analyse Experte", detail=r)
                                    for r in ag_rec.why_reasons[:5]
                                ],
                                cps_findings=CPSDeterministicExtractor.extract(tender_dict),
                                source="expert_study",
                            ).model_dump()
                        else:
                            xyz_eval = OpportunityXYZEngine.evaluate(
                                tender_data=tender_dict,
                                technical_fit_x=ai_diag.matching_rate if ai_diag else overall_score,
                                hardware_dependency=ai_diag.hardware_dependency if ai_diag else "NONE",
                                primary_domain=ai_diag.primary_domain if ai_diag else "",
                                cps_findings=CPSDeterministicExtractor.extract(tender_dict),
                            ).model_dump()
                    else:
                        cascade_res = await scoring_engine.evaluate_tender(tender_dict, profile)

                        decision_verdict = cascade_res.decision_recommendation
                        t_status_l = str(t.status or "").lower().strip()
                        if t_status_l in ("annule", "annulé", "cancelled") or is_cancellation_notice(t.title, t.reference):
                            decision_verdict = "ANNULÉ"
                            overall_score = 0.0
                        else:
                            overall_score = cascade_res.overall_score
                            is_closed_now = (
                                t_status_l in ("cloture", "clôturé", "closed", "attribue", "awarded", "infructueux")
                                or (t.deadline_at is not None and t.deadline_at <= now)
                            )
                            if is_closed_now and decision_verdict not in ("ANNULÉ", "CLÔTURÉ"):
                                decision_verdict = "CLÔTURÉ"
                        alignment_feedback = cascade_res.alignment_feedback
                        xyz_eval = cascade_res.xyz_evaluation
                        ag_study_dict = cascade_res.antigravity_study

                    t_source = getattr(t, "source_type", "bdc") or "bdc"
                    ao_info = ao_details_map.get(t.portal_id)
                    p_url = (
                        ao_info["portal_detail_url"]
                        if (t_source == "ao" and ao_info and ao_info.get("portal_detail_url"))
                        else f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{t.portal_id}"
                    )
                    prio_tier_s = (
                        ag_study_dict.get("priority_tier")
                        if isinstance(ag_study_dict, dict) and ag_study_dict.get("priority_tier")
                        else (
                            xyz_eval.get("priority_tier")
                            if isinstance(xyz_eval, dict) and xyz_eval.get("priority_tier")
                            else ("P1" if float(overall_score or 0.0) >= 70.0 else ("P2" if float(overall_score or 0.0) >= 45.0 else "P3"))
                        )
                    )
                    prio_score_s = (
                        float(xyz_eval["opportunity_score"])
                        if isinstance(xyz_eval, dict) and xyz_eval.get("opportunity_score") is not None
                        else float(overall_score or 0.0)
                    )
                    if isinstance(ai_diag, dict):
                        ai_diag = {**ai_diag, "matching_rate": float(overall_score or 0.0)}
                    est_amt_s = (
                        float(ao_info["estimation_mad"])
                        if (ao_info and ao_info.get("estimation_mad") is not None)
                        else None
                    )
                    scored_items.append(
                        TenderFeedItem(
                            portal_id=t.portal_id,
                            source_type=t_source,
                            reference=t.reference,
                            title=t.title,
                            buyer_name=t.buyer.official_name if t.buyer else "Acheteur Inconnu",
                            execution_location=t.execution_location or "Maroc (National)",
                            normalized_city=getattr(t, "normalized_city", None),
                            normalized_region=getattr(t, "normalized_region", None) or getattr(t, "normalized_city", None),
                            main_category=t.main_category,
                            published_at=_format_morocco_dt(t.published_at),
                            deadline_at=_format_morocco_dt(t.deadline_at),
                            status=t.status,
                            match_score=overall_score,
                            decision_verdict=decision_verdict,
                            priority_tier=prio_tier_s,
                            priority_score=round(prio_score_s, 1),
                            attachment_available=bool(getattr(t, "attachment_available", False)),
                            estimated_amount=est_amt_s,
                            line_item_count=len(t.line_items),
                            portal_url=p_url,
                            alignment_feedback=alignment_feedback,
                            ai_matching=ai_diag,
                            xyz_evaluation=xyz_eval,
                            antigravity_study=ag_study_dict,
                            ao_detail=ao_info,
                        )
                    )

                if new_ai_computed:
                    import asyncio as _asyncio_bg
                    _asyncio_bg.create_task(_asyncio_bg.to_thread(ai_matching_agent._persist_ledger))

                if use_cache and use_active_pool_cache and not has_search and not fast_scoped_recency and not fast_preview:
                    _FEED_SCORED_CACHE[base_key] = (_time.monotonic(), list(scored_items))
                    _save_disk_feed_cache(profile_name, source_type, scored_items, tenant_id=tid_str)
                    await _save_redis_feed_cache(
                        cur_feed_epoch,
                        profile_name,
                        source_type,
                        scored_items,
                        tenant_id=tid_str,
                    )
                    scored_items = _filter_scored_pool(
                        scored_items,
                        region=region,
                        category=category,
                        urgency=urgency,
                        status_filter=status_filter,
                        exclude_closed=exclude_closed,
                        published_within=published_within,
                        ao_type=ao_type,
                        segment=seg_clean or None,
                    )
                elif fast_preview:
                    response.headers["X-Score-Cache"] = "PREVIEW-MISS"
                    scored_items = _filter_scored_pool(
                        scored_items,
                        region=region,
                        category=category,
                        urgency=urgency,
                        status_filter=status_filter,
                        exclude_closed=exclude_closed,
                        published_within=published_within,
                        ao_type=ao_type,
                        segment=seg_clean or None,
                    )
                elif fast_scoped_recency:
                    if use_cache:
                        _FEED_SCORED_CACHE[fast_pw_key] = (_time.monotonic(), list(scored_items))
                        response.headers["X-Score-Cache"] = f"FAST-{pw_req.upper()}"
                        schedule_feed_prewarm(profile_name)
                    scored_items = _filter_scored_pool(
                        scored_items,
                        region=region,
                        category=category,
                        urgency=urgency,
                        status_filter=status_filter,
                        exclude_closed=exclude_closed,
                        published_within=published_within,
                        ao_type=ao_type,
                        segment=seg_clean or None,
                    )
                else:
                    pw_val = (published_within or "all").strip().lower()
                    if pw_val in ("24h", "48h", "7d", "1w"):
                        now_utc = datetime.now(timezone.utc)
                        delta = timedelta(hours=24) if pw_val == "24h" else (timedelta(hours=48) if pw_val == "48h" else timedelta(days=7))
                        cutoff = now_utc - delta
                        scored_items = [
                            item for item in scored_items
                            if (_parse_display_deadline(item.published_at) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff
                        ]
                    # Eliminate closed/expired or cancelled offers if requested
                    now_open_utc = datetime.now(timezone.utc)
                    if is_open_only:
                        def _is_still_open(it: TenderFeedItem) -> bool:
                            if it.decision_verdict in ("CLÔTURÉ", "ANNULÉ") or is_cancellation_notice(it.title, it.reference):
                                return False
                            dl = _parse_display_deadline(it.deadline_at)
                            return dl is None or dl > now_open_utc

                        scored_items = [item for item in scored_items if _is_still_open(item)]
                    elif status_filter == "closed":
                        def _is_closed_now(it: TenderFeedItem) -> bool:
                            if it.decision_verdict == "CLÔTURÉ":
                                return True
                            dl = _parse_display_deadline(it.deadline_at)
                            return dl is not None and dl <= now_open_utc

                        scored_items = [item for item in scored_items if _is_closed_now(item)]
                    elif status_filter == "cancelled":
                        scored_items = [
                            item for item in scored_items
                            if item.decision_verdict == "ANNULÉ" or is_cancellation_notice(item.title, item.reference)
                        ]

                    if ao_type and ao_type != "all":
                        scored_items = [
                            item for item in scored_items
                            if _matches_ao_type(item.ao_detail, ao_type)
                        ]

                    if has_segment:
                        scored_items = _filter_scored_pool(
                            scored_items,
                            region=None,
                            category=None,
                            urgency=None,
                            status_filter=status_filter,
                            exclude_closed=exclude_closed,
                            published_within="all",
                            ao_type="all",
                            segment=seg_clean,
                        )

                    if use_cache:
                        _FEED_SCORED_CACHE[cache_key] = (_time.monotonic(), list(scored_items))
        finally:
            if lock is not None:
                lock.release()

    # Compute comprehensive sector statistics across all scored candidate items
    total_candidates = len(scored_items)
    count_ge_80 = sum(1 for item in scored_items if item.match_score >= 80.0)
    count_ge_50 = sum(1 for item in scored_items if item.match_score >= 50.0)
    count_aligned = sum(1 for item in scored_items if item.alignment_feedback == "aligned")
    count_studio_studied = sum(1 for item in scored_items if item.antigravity_study is not None)
    count_studio_go = sum(
        1 for item in scored_items
        if item.antigravity_study and item.antigravity_study.get("verdict") == "GO"
    )

    # Set response metadata headers for frontend badges
    response.headers["X-Total-Count"] = str(total_candidates)
    response.headers["X-Count-Ge-80"] = str(count_ge_80)
    response.headers["X-Count-Ge-50"] = str(count_ge_50)
    response.headers["X-Count-Aligned"] = str(count_aligned)
    response.headers["X-Count-Studio-Studied"] = str(count_studio_studied)
    response.headers["X-Count-Studio-Go"] = str(count_studio_go)

    # Filter by expert alignment or minimum score
    if alignment_filter == "aligned":
        feed_items = [item for item in scored_items if item.alignment_feedback == "aligned"]
    elif alignment_filter == "misaligned":
        feed_items = [item for item in scored_items if item.alignment_feedback == "misaligned"]
    elif alignment_filter == "unreviewed":
        feed_items = [item for item in scored_items if not item.alignment_feedback and item.match_score >= effective_min_score]
    else:
        # Default 'all': filter by effective minimum score
        feed_items = [item for item in scored_items if item.match_score >= effective_min_score]

    # Filter by Antigravity Studio diagnosis
    sf = (studio_filter or "all").lower().strip()
    if sf == "studied":
        feed_items = [item for item in feed_items if item.antigravity_study is not None]
    elif sf == "pending":
        feed_items = [item for item in feed_items if item.antigravity_study is None]
    elif sf in ("p1", "p2", "p3", "archive"):
        feed_items = [
            item for item in feed_items
            if item.antigravity_study and (item.antigravity_study.get("priority_tier") or "").lower() == sf
        ]
    elif sf == "go":
        feed_items = [
            item for item in feed_items
            if item.antigravity_study and item.antigravity_study.get("verdict") == "GO"
        ]
    elif sf == "consider":
        feed_items = [
            item for item in feed_items
            if item.antigravity_study and item.antigravity_study.get("verdict") == "CONSIDER"
        ]
    elif sf in ("nogo", "no-go"):
        feed_items = [
            item for item in feed_items
            if item.antigravity_study and item.antigravity_study.get("verdict") == "NO-GO"
        ]

    # Helper extractors for multi-criteria sorting
    def get_ai_score(item) -> float:
        if item.ai_matching:
            if hasattr(item.ai_matching, "matching_rate"):
                return float(item.ai_matching.matching_rate or 0.0)
            elif isinstance(item.ai_matching, dict):
                return float(item.ai_matching.get("matching_rate", 0.0) or 0.0)
        return 0.0

    def parse_deadline_dt(item) -> datetime:
        try:
            return datetime.strptime(item.deadline_at, "%d/%m/%Y %H:%M")
        except Exception:
            return datetime.max

    # Unified single-score invariant across ALL paths (incl. warm Redis/disk caches):
    # guarantee priority_score/tier are populated and ai_matching.matching_rate == match_score.
    for _it in feed_items:
        _xyz = _it.xyz_evaluation if isinstance(_it.xyz_evaluation, dict) else {}
        if _it.priority_score is None:
            _ps = _xyz.get("opportunity_score")
            _it.priority_score = round(float(_ps if _ps is not None else _it.match_score), 1)
        if not _it.priority_tier:
            _it.priority_tier = (
                _xyz.get("priority_tier")
                or ("P1" if float(_it.match_score or 0.0) >= 70.0 else ("P2" if float(_it.match_score or 0.0) >= 45.0 else "P3"))
            )
        if _it.ai_matching is not None:
            if isinstance(_it.ai_matching, dict):
                _it.ai_matching["matching_rate"] = float(_it.match_score)
            else:
                try:
                    _it.ai_matching.matching_rate = float(_it.match_score)
                except Exception:
                    pass

    # Sorting (unified single score semantics: ai_score_* aliases canonical match_score)
    if sort_by == "priority_desc":
        feed_items.sort(key=lambda x: (float(x.priority_score if x.priority_score is not None else x.match_score), x.match_score, x.portal_id), reverse=True)
    elif sort_by in ("ai_score_desc", "score_desc"):
        feed_items.sort(key=lambda x: (x.match_score, float(x.priority_score or 0.0), x.portal_id), reverse=True)
    elif sort_by in ("ai_score_asc", "score_asc"):
        feed_items.sort(key=lambda x: (x.match_score, float(x.priority_score or 0.0), x.portal_id))
    elif sort_by == "deadline_asc":
        feed_items.sort(key=parse_deadline_dt)
    elif sort_by == "deadline_desc":
        feed_items.sort(key=parse_deadline_dt, reverse=True)
    elif sort_by == "items_desc":
        feed_items.sort(key=lambda x: (x.line_item_count, x.match_score), reverse=True)
    elif sort_by == "items_asc":
        feed_items.sort(key=lambda x: (x.line_item_count, x.match_score))
    elif sort_by == "estimation_desc":
        feed_items.sort(key=lambda x: (float((x.ao_detail or {}).get("estimation_mad") or -1), x.match_score), reverse=True)
    elif sort_by == "estimation_asc":
        feed_items.sort(key=lambda x: (float((x.ao_detail or {}).get("estimation_mad") or 1e12), -x.match_score))
    elif sort_by == "id_desc":
        feed_items.sort(key=lambda x: x.portal_id, reverse=True)
    elif sort_by == "id_asc":
        feed_items.sort(key=lambda x: x.portal_id)
    else:  # default "score_desc"
        feed_items.sort(key=lambda x: (x.match_score, get_ai_score(x), x.portal_id), reverse=True)

    if integrity_filter in ("hide_arranged", "suspects_only"):
        await attach_dedicated_risk_to_items(session, feed_items[:600])
        if integrity_filter == "hide_arranged":
            feed_items = [
                it for it in feed_items
                if not (it.dedicated_risk and it.dedicated_risk.get("score", 0) >= 60)
            ]
        elif integrity_filter == "suspects_only":
            feed_items = [
                it for it in feed_items
                if it.dedicated_risk and it.dedicated_risk.get("score", 0) >= 35
            ]
        return feed_items[offset : offset + limit]

    paged_items = feed_items[offset : offset + limit]
    if effective_role != "viewer":
        await attach_dedicated_risk_to_items(session, paged_items)
    return paged_items

@router.post("/reconcile-cancellations")
async def trigger_cancellation_reconciliation(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin"])),
):
    """
    Scans for cancellation notices and cross-links them to previous tenders published
    by the same public buyer, marking the previous tenders as cancelled ('annule').
    """
    result = await reconcile_database_cancellations(session)
    return {
        "success": True,
        "message": f"Réconciliation des annulations : {result['notices_tagged']} avis d'annulation marqués, {result['targets_cancelled']} offres cibles annulées.",
        "details": result
    }

async def _build_tender_detail(
    *,
    portal_id: int,
    profile_name: str,
    session: AsyncSession,
    current_user: User,
    fast: bool = False,
) -> TenderDetailResponse:
    if not user_can_access_profile(current_user, profile_name):
        raise HTTPException(
            status_code=403,
            detail=f"Accès refusé au profil '{profile_name}' pour votre compte.",
        )
    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()

    if not t:
        raise HTTPException(status_code=404, detail=f"Tender #{portal_id} not found")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    ao_info_detail = None
    if t_source == "ao":
        from src.ingestion.ao.dce_inbox import ensure_ao_enriched

        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == t.portal_id))).scalar_one_or_none()
        ao_extra = await ensure_ao_enriched(t, ao_row, session)
        if ao_row:
            ao_info_detail = _serialize_ao_detail_dict(
                ao_row,
                ao_extra,
                slim=False,
                tender_title=t.title,
                dce_url_override=_normalize_ao_dce_url(ao_row.dce_url or t.attachment_url, ao_row, t.portal_id),
            )
        elif ao_extra:
            ao_info_detail = ao_extra

    tender_dict = {
        "portal_id": t.portal_id,
        "source_type": t_source,
        "ao_detail": ao_info_detail,
        "reference": t.reference,
        "title": t.title,
        "buyer_name": t.buyer.official_name if t.buyer else "Inconnu",
        "execution_location": t.execution_location,
        "main_category": t.main_category,
        "prestation_type": t.prestation_type,
        "published_at": t.published_at.isoformat(),
        "deadline_at": t.deadline_at.isoformat(),
        "status": t.status,
        "line_items": [
            {
                "item_order": item.item_order,
                "designation": item.designation,
                "technical_specs": item.technical_specs,
                "unit": item.unit or "U",
                "quantity": float(item.quantity) if item.quantity is not None else 1.0,
                "tva_rate": float(item.tva_rate or 20.0),
                "warranty_required": item.warranty_required
            }
            for item in t.line_items
        ]
    }

    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(current_user.tenant_id):
        is_all_sectors = bool(profile_name and profile_name.lower().strip() in ("all", "tous", "all_sectors", "*"))
        if is_all_sectors:
            profile = ALL_SECTORS_PROFILE
        else:
            try:
                profile = load_profile(profile_name, tenant_id=current_user.tenant_id)
            except FileNotFoundError:
                try:
                    profile = load_profile("it_hardware", tenant_id=current_user.tenant_id)
                except FileNotFoundError:
                    profile = load_all_profiles(tenant_id=current_user.tenant_id)[0]

        scoring_engine = ScoringCascadeEngine()
        stored_pm = None
        if fast and not is_all_sectors:
            try:
                prof_slug_cand = (getattr(profile, "profile_id", None) or profile_name or "").strip()
                prof_name_cand = (getattr(profile, "profile_name", None) or profile_name or "").strip()
                pm_stmt = (
                    select(ProfileMatch)
                    .join(CompanyProfile, CompanyProfile.id == ProfileMatch.profile_id)
                    .where(
                        ProfileMatch.tender_id == t.portal_id,
                        CompanyProfile.tenant_id == current_user.tenant_id,
                        CompanyProfile.is_active == True,  # noqa: E712
                        or_(
                            CompanyProfile.profile_slug == prof_slug_cand,
                            CompanyProfile.profile_name == prof_name_cand,
                            CompanyProfile.profile_name == profile_name,
                        ),
                    )
                    .limit(1)
                )
                stored_pm = (await session.execute(pm_stmt)).scalar_one_or_none()
            except Exception:
                stored_pm = None

        if is_all_sectors:
            aligned_ids = set()
            misaligned_ids = set()
            all_profs = [p.profile_id for p in load_all_profiles(tenant_id=current_user.tenant_id)] + ["all"]
            for p_id in all_profs:
                aligned_ids.update(feedback_manager.get_aligned_portal_ids(p_id, tenant_id=current_user.tenant_id))
                misaligned_ids.update(feedback_manager.get_misaligned_portal_ids(p_id, tenant_id=current_user.tenant_id))

            user_feedback = None
            if t.portal_id in aligned_ids:
                user_feedback = "aligned"
            elif t.portal_id in misaligned_ids:
                user_feedback = "misaligned"

            now_utc = datetime.now(timezone.utc)
            hours_left = (t.deadline_at - now_utc).total_seconds() / 3600.0 if t.deadline_at else 999.0
            is_urgent = 0 < hours_left < 24.0

            if t.status in ("annule", "annulé", "cancelled") or is_cancellation_notice(t.title, t.reference):
                score = 0.0
                verdict = "ANNULÉ"
            elif hours_left <= 0:
                score = 0.0
                verdict = "CLÔTURÉ"
            elif user_feedback == "misaligned":
                score = 20.0
                verdict = "NO-GO"
            elif user_feedback == "aligned":
                score = 100.0
                verdict = "GO"
            elif is_urgent:
                score = 75.0
                verdict = "CONSIDER"
            else:
                score = 100.0
                verdict = "GO"

            cascade_res = CascadeEvaluationResult(
                overall_score=score,
                decision_recommendation=verdict,
                coverage_score=1.0,
                lexical_score=1.0,
                feasibility_score=1.0,
                line_item_matches=[],
                red_flags=["⚠️ Consultation sous délai court (< 24h restantes)"] if is_urgent else [],
                llm_reasoning="Mode Global (Tous les Secteurs) : Consultation affichée sans contraintes de profil sectoriel.",
                alignment_feedback=user_feedback,
                learned_exemplar_bonus=0.0
            )
        elif stored_pm is not None:
            cascade_res = CascadeEvaluationResult(
                overall_score=float(stored_pm.overall_score or 0.0),
                decision_recommendation=stored_pm.decision_recommendation or "CONSIDER",
                coverage_score=float(stored_pm.coverage_score or 0.0),
                lexical_score=float(stored_pm.semantic_score or 0.0),
                feasibility_score=float(stored_pm.feasibility_score or 0.0),
                line_item_matches=(stored_pm.line_item_matches if isinstance(stored_pm.line_item_matches, list) else []),
                red_flags=list(stored_pm.red_flags or []) if isinstance(stored_pm.red_flags, list) else [],
                llm_reasoning=stored_pm.llm_reasoning or "",
                xyz_evaluation=(stored_pm.xyz_evaluation if isinstance(stored_pm.xyz_evaluation, dict) else None),
            )
        else:
            cascade_res = await scoring_engine.evaluate_tender(tender_dict, profile)

        # Deep AI Diagnosis calibrated per active sector profile + feedback.
        # On fast=1, prefer DB ProfileMatch.ai_diagnosis and never block on the 107k JSON ledger load.
        ai_diag = None
        if stored_pm is not None and isinstance(stored_pm.ai_diagnosis, dict):
            try:
                ai_diag = AIMatchingDiagnosis(**stored_pm.ai_diagnosis)
            except Exception:
                ai_diag = None
        if ai_diag is None:
            ai_diag = ai_matching_agent.get_cached_diagnosis(
                t.portal_id,
                profile_id=profile_name,
                load_ledger=(not fast),
            )
        if ai_diag is None:
            ai_diag = ai_matching_agent.diagnose_tender_dict(
                tender_dict,
                persist=(not fast),
                profile=None if is_all_sectors else profile,
                profile_id=profile_name,
            )

        # Enrich X/Y/Z with live Buyer Art.91 & AwardSimilarity market context when DB is available
        from src.engine.antigravity_study import antigravity_study_manager
        from src.engine.cps_extractor import CPSDeterministicExtractor, CPSFindings
        from src.engine.opportunity_xyz import OpportunityXYZEngine, OpportunityXYZResult, AttentionDriver, fetch_market_context_for_tender

        market_ctx = (
            {}
            if fast
            else await fetch_market_context_for_tender(session, t)
        )
        ag_rec = antigravity_study_manager.get_study(t.portal_id)
        import asyncio as _asyncio
        from pathlib import Path as _Path

        if fast:
            cps_findings = CPSFindings()
        else:
            cps_findings = await _asyncio.to_thread(
                CPSDeterministicExtractor.extract_multi_file_findings,
                tender_dict,
                allow_ocr=False,
            )
            if cps_findings.unreadable_files:
                try:
                    from src.api.routes.attachments import schedule_background_attachment_extraction
                    z_p = _Path("data/attachments") / f"tender_{t.portal_id}.zip"
                    if z_p.exists() and z_p.stat().st_size > 0:
                        schedule_background_attachment_extraction(int(t.portal_id), z_p, is_ao=(t_source == "ao"))
                except Exception:
                    pass
        if (
            t_source == "ao"
            and isinstance(ao_info_detail, dict)
            and cps_findings.ao_classification
            and (cps_findings.ao_classification.get("ao_type_meta") or {}).get("dce_verified")
            and not (ao_info_detail.get("ao_type_meta") or {}).get("dce_verified")
        ):
            ao_info_detail = {**ao_info_detail, **cps_findings.ao_classification}

        if ag_rec is not None:
            ag_study_out = ag_rec.model_dump()
            xyz_out = OpportunityXYZResult(
                opportunity_score=ag_rec.opportunity_score,
                technical_fit_x=ag_rec.technical_fit_x or ag_rec.opportunity_score,
                commercial_value_y=ag_rec.commercial_value_y or 55.0,
                win_probability_z=ag_rec.win_probability_z or 70.0,
                priority_tier=ag_rec.priority_tier,
                attention_drivers=[
                    AttentionDriver(axis="X", impact="ANTIGRAVITY", label="Analyse Experte", detail=r)
                    for r in ag_rec.why_reasons[:5]
                ],
                cps_findings=cps_findings,
                source="antigravity",
            ).model_dump()
        else:
            ag_study_out = cascade_res.antigravity_study
            tech_x = (
                cascade_res.xyz_evaluation.get("technical_fit_x", cascade_res.overall_score)
                if cascade_res.xyz_evaluation
                else (ai_diag.matching_rate if ai_diag else cascade_res.overall_score)
            )
            xyz_out = OpportunityXYZEngine.evaluate(
                tender_data=tender_dict,
                technical_fit_x=tech_x,
                hardware_dependency=(ai_diag.hardware_dependency if ai_diag else "NONE"),
                primary_domain=(ai_diag.primary_domain if ai_diag else ""),
                cps_findings=cps_findings,
                buyer_spent_ytd_mad=market_ctx.get("buyer_spent_ytd_mad"),
                similar_awards_median_mad=market_ctx.get("similar_awards_median_mad"),
                similar_awards_count=market_ctx.get("similar_awards_count", 0),
                incumbent_share_pct=market_ctx.get("incumbent_share_pct"),
                profile_name=getattr(profile, "profile_name", None),
                show_hardware_dependency=bool(
                    getattr(profile, "show_hardware_dependency", None)
                    if getattr(profile, "show_hardware_dependency", None) is not None
                    else getattr(getattr(profile, "scoring_weights", None), "enable_hardware_damping", False)
                ),
            ).model_dump()

        detail_portal_url = (
            ao_info_detail["portal_detail_url"]
            if (t_source == "ao" and ao_info_detail and ao_info_detail.get("portal_detail_url"))
            else f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{t.portal_id}"
        )

        resolved_prestation = t.prestation_type
        if not resolved_prestation and t_source == "ao" and ao_info_detail:
            resolved_prestation = f"{ao_info_detail.get('procedure_type') or 'AOO'} · {ao_info_detail.get('attribution_mode') or 'Moins-disant'}"

        cache_zip_path = Path("data/attachments") / f"tender_{t.portal_id}.zip"
        has_cached_zip = cache_zip_path.exists() and cache_zip_path.stat().st_size > 0

        show_hw = getattr(profile, "show_hardware_dependency", None)
        if show_hw is None:
            show_hw = bool(getattr(getattr(profile, "scoring_weights", None), "enable_hardware_damping", False))
        p_defaults = getattr(profile, "pricing_defaults", None)
        profile_cfg_payload = {
            "profile_id": getattr(profile, "profile_id", None) or profile_name,
            "profile_name": getattr(profile, "profile_name", profile_name),
            "show_hardware_dependency": bool(show_hw),
            "expert_prompt": getattr(profile, "expert_prompt", None) or (
                f"Agis en expert marchés publics marocains ({getattr(profile, 'profile_name', profile_name)}). "
                "Analyse cet avis (objet, articles, acheteur, délai) et propose une stratégie Go/No-Go et de prix."
            ),
            "pricing_defaults": p_defaults.model_dump() if p_defaults is not None else {
                "default_margin_pct": 25.0,
                "min_margin_pct": 10.0,
                "max_margin_pct": 55.0,
                "default_logistics_mad": 1500.0,
                "default_tva_rate": 20.0,
                "default_base_cost_ht": 25000.0,
            },
        }

        buyer_name_str = t.buyer.official_name if t.buyer else "Acheteur Inconnu"
        buyer_stats_map = {} if fast else await fetch_buyer_single_devis_stats(session, [buyer_name_str])
        burst_map = {} if fast else await fetch_same_day_burst_counts(session, [t.portal_id])
        items_blob = " ".join(
            f"{li.designation or ''} {li.technical_specs or ''}"
            for li in (t.line_items or [])
        )
        dedicated_risk_out = evaluate_dedicated_risk(
            source_type=t_source,
            published_at=t.published_at,
            deadline_at=t.deadline_at,
            title=t.title,
            items_text=items_blob,
            line_item_count=len(t.line_items or []),
            attachment_available=bool(t.attachment_available),
            same_day_count=burst_map.get(t.portal_id, 0),
            buyer_stats=buyer_stats_map.get(buyer_name_str),
        )

        pipeline_action = await pipeline_manager.get_tender_action(t.portal_id, session=session)

        attribution_outcome: Optional[Dict[str, Any]] = None
        try:
            from src.engine.dossier_followup import DossierFollowupService, _serialize_outcome
            from src.models.tender import Award, TenderOutcome

            out_row = (
                await session.execute(
                    select(TenderOutcome).where(TenderOutcome.tender_id == t.portal_id).limit(1)
                )
            ).scalar_one_or_none()
            from src.ingestion.awards.matcher import is_award_compatible_with_tender
            aw_row = (
                await session.execute(
                    select(Award)
                    .where(Award.tender_id == t.portal_id)
                    .order_by(desc(Award.amount_ttc))
                    .limit(1)
                )
            ).scalar_one_or_none()
            # Defensive read-time guard: never surface a BDC / pre-publication / unrelated award on an AO detail page.
            if aw_row is not None and not is_award_compatible_with_tender(
                tender_source_type=t.source_type,
                tender_published_at=t.published_at,
                tender_title=t.title,
                award_source_type="",
                award_published_at=aw_row.published_at,
                award_title=aw_row.title_raw,
                award_devis_count=aw_row.devis_received_count,
                award_compound_ref_key=aw_row.compound_ref_key,
                tender_published_at_verified=bool(getattr(t, "published_at_verified", False)),
            ):
                aw_row = None
            if not fast and aw_row is None and not (ao_info_detail and ao_info_detail.get("winner_name")):
                aw_row = await DossierFollowupService._find_unlinked_award_for_tender(session, t)

            mem_entry = (
                pipeline_manager._memory_pipeline.get(t.portal_id)
                or pipeline_manager._memory_pipeline.get(str(t.portal_id))
                or {}
            )
            bid_amt = mem_entry.get("bid_amount_mad")
            serialized_out = _serialize_outcome(
                out_row,
                tender=t,
                award=aw_row,
                bid_amount_mad=bid_amt,
            )
            if serialized_out.get("status") != "attribue" and ao_info_detail and (
                ao_info_detail.get("winner_name") or ao_info_detail.get("awarded_amount_mad")
            ):
                w_name = ao_info_detail.get("winner_name")
                aw_amt = ao_info_detail.get("awarded_amount_mad")
                serialized_out["status"] = "attribue"
                serialized_out["winner_name"] = serialized_out.get("winner_name") or w_name
                from src.ingestion.utils import is_non_company_winner as _is_non_co_w
                eff_w = serialized_out.get("winner_name")
                serialized_out["is_named_winner"] = bool(eff_w and not _is_non_co_w(eff_w))
                if serialized_out.get("awarded_amount_ttc") is None and aw_amt is not None:
                    serialized_out["awarded_amount_ttc"] = float(aw_amt)
                if serialized_out.get("awarded_amount_ttc") is not None and bid_amt is not None and float(bid_amt) > 0:
                    serialized_out["bid_amount_mad"] = round(float(bid_amt), 2)
                    serialized_out["bid_delta_mad"] = round(float(bid_amt) - float(serialized_out["awarded_amount_ttc"]), 2)

            if serialized_out.get("status") in ("attribue", "infructueux", "annule", "replaced"):
                try:
                    from src.models.tender import AoAwardLot, AoJalExtraction
                    linked_aw_pid = (
                        int(aw_row.tender_id)
                        if aw_row is not None
                        and getattr(aw_row, "tender_id", None)
                        and int(aw_row.tender_id) != int(t.portal_id)
                        else None
                    )
                    if linked_aw_pid is not None:
                        serialized_out["linked_award_portal_id"] = linked_aw_pid
                        serialized_out["linked_award_source_type"] = (
                            "ao"
                            if str(getattr(aw_row, "compound_ref_key", "") or "").upper().startswith("AO:")
                            else "bdc"
                        )
                    lot_rows = (
                        await session.execute(
                            select(AoAwardLot)
                            .where(AoAwardLot.tender_id == t.portal_id)
                            .order_by(AoAwardLot.lot_no.asc().nulls_last(), AoAwardLot.created_at.asc())
                        )
                    ).scalars().all()
                    if not lot_rows and linked_aw_pid is not None:
                        lot_rows = (
                            await session.execute(
                                select(AoAwardLot)
                                .where(AoAwardLot.tender_id == linked_aw_pid)
                                .order_by(AoAwardLot.lot_no.asc().nulls_last(), AoAwardLot.created_at.asc())
                            )
                        ).scalars().all()
                    jal_source_url = None
                    if lot_rows:
                        from src.ingestion.utils import is_non_company_winner as _is_non_co_lot
                        serialized_out["award_lots"] = [
                            {
                                "lot_no": lr.lot_no,
                                "lot_title": lr.lot_title,
                                "lot_status": lr.lot_status,
                                "winner_name": lr.winner_name,
                                "is_named_winner": bool(lr.winner_name and not _is_non_co_lot(lr.winner_name)),
                                "is_groupement": bool(lr.is_groupement),
                                "groupement_members": lr.groupement_members,
                                "amount_mad": float(lr.amount_mad) if lr.amount_mad is not None else None,
                                "tax_basis": lr.tax_basis or "unknown",
                                "award_date": lr.award_date.strftime("%d/%m/%Y") if lr.award_date else None,
                                "source_url": lr.source_url,
                                "notes": lr.notes,
                            }
                            for lr in lot_rows
                        ]
                        jal_source_url = next((lr.source_url for lr in lot_rows if lr.source_url), None)
                        lot_bases = {(lr.tax_basis or "").lower() for lr in lot_rows if lr.amount_mad is not None and lr.lot_status == "attribue"}
                        if len(lot_bases) == 1:
                            eff_tb = next(iter(lot_bases))
                            if eff_tb in ("ttc", "ht", "unknown"):
                                serialized_out["amount_tax_basis"] = eff_tb
                    jal_full = None
                    jal_full_pid = None
                    for _cand_pid in ([t.portal_id] + ([linked_aw_pid] if linked_aw_pid is not None else [])):
                        jal_full = (
                            await session.execute(
                                select(
                                    AoJalExtraction.source_url,
                                    AoJalExtraction.tax_basis,
                                    AoJalExtraction.doc_type,
                                    AoJalExtraction.opening_date,
                                    AoJalExtraction.award_date,
                                    AoJalExtraction.anchor_verified,
                                    AoJalExtraction.raw_json,
                                )
                                .where(AoJalExtraction.tender_id == _cand_pid)
                                .order_by(AoJalExtraction.created_at.desc())
                                .limit(1)
                            )
                        ).first()
                        if jal_full is not None:
                            jal_full_pid = _cand_pid
                            break
                    if jal_full is not None:
                        if not jal_source_url and jal_full[0]:
                            jal_source_url = jal_full[0]
                        if not serialized_out.get("amount_tax_basis") and jal_full[1]:
                            serialized_out["amount_tax_basis"] = str(jal_full[1]).lower()
                    if jal_source_url:
                        serialized_out["jal_source_url"] = jal_source_url

                    if t_source == "ao":
                        _dl = t.deadline_at
                        _pub = t.published_at
                        _dl_utc = _dl if (_dl is None or _dl.tzinfo) else _dl.replace(tzinfo=timezone.utc)
                        _pub_utc = _pub if (_pub is None or _pub.tzinfo) else _pub.replace(tzinfo=timezone.utc)
                        _is_sentinel_dl = bool(
                            _dl_utc is not None
                            and (
                                _dl_utc.year >= 2028
                                or (_pub_utc is not None and (_dl_utc - _pub_utc).days >= 540)
                            )
                        )
                        _dce_read = bool((ao_info_detail or {}).get("dce_status") in ("downloaded", "parsed"))
                        _has_own_jal = bool(jal_full is not None and jal_full_pid == t.portal_id)
                        _is_result_notice = bool(
                            _is_sentinel_dl
                            or (
                                _has_own_jal
                                and not _dce_read
                                and str(t.status or "").lower() in ("awarded", "closed", "infructueux", "annule")
                            )
                        )
                        _parent_ao_pid = getattr(t, "canonical_tender_id", None)
                        if _parent_ao_pid is None and _is_result_notice and getattr(t, "compound_natural_key", None):
                            _parent_ao_pid = (
                                await session.execute(
                                    select(Tender.portal_id)
                                    .where(Tender.source_type == "ao")
                                    .where(Tender.compound_natural_key == t.compound_natural_key)
                                    .where(Tender.portal_id != t.portal_id)
                                    .where(Tender.deadline_at < datetime(2028, 1, 1, tzinfo=timezone.utc))
                                    .order_by(Tender.published_at.asc())
                                    .limit(1)
                                )
                            ).scalar_one_or_none()
                        _doc_type = str(jal_full[2] or "").lower().strip() if jal_full else ""
                        _raw_j = jal_full[6] if (jal_full and isinstance(jal_full[6], dict)) else {}
                        _declared_lots = int((ao_info_detail or {}).get("lots_count") or 0)
                        _ext_nums = sorted({int(lr.lot_no) for lr in lot_rows if lr.lot_no is not None})
                        _missing_lots = (
                            [n for n in range(1, _declared_lots + 1) if n not in _ext_nums]
                            if (_declared_lots > 1 and _ext_nums and len(_ext_nums) < _declared_lots)
                            else []
                        )
                        serialized_out["notice_meta"] = {
                            "is_result_notice": _is_result_notice,
                            "parent_ao_portal_id": int(_parent_ao_pid) if _parent_ao_pid is not None else None,
                            "doc_type": _doc_type or "resultat_definitif",
                            "doc_type_label": {
                                "resultat_definitif": "Avis de résultat définitif",
                                "extrait_pv": "Extrait de PV de jugement",
                                "annulation": "Avis d'annulation",
                            }.get(_doc_type, "Avis officiel"),
                            "opening_date": jal_full[3].strftime("%d/%m/%Y") if (jal_full and jal_full[3]) else None,
                            "award_date": jal_full[4].strftime("%d/%m/%Y") if (jal_full and jal_full[4]) else None,
                            "signatory": (str(_raw_j.get("signatory")).strip() if _raw_j.get("signatory") else None),
                            "observations": (str(_raw_j.get("observations")).strip() if _raw_j.get("observations") else None),
                            "cancellation_reason": (str(_raw_j.get("cancellation_reason")).strip() if _raw_j.get("cancellation_reason") else None),
                            "anchor_verified": bool(jal_full[5]) if jal_full else False,
                            "declared_lots_count": _declared_lots or None,
                            "extracted_lots_count": len(lot_rows) if lot_rows else 0,
                            "missing_lot_nums": _missing_lots,
                            "is_sentinel_deadline": _is_sentinel_dl,
                        }
                except Exception:
                    pass
                attribution_outcome = serialized_out

            if not fast and t_source == "bdc" and getattr(t, "buyer_id", None):
                try:
                    relaunch_chain = await DossierFollowupService.find_bdc_relaunch_chain(session, t)
                    if relaunch_chain.get("previous") or relaunch_chain.get("next"):
                        target_out = attribution_outcome if isinstance(attribution_outcome, dict) else serialized_out
                        target_out["relaunch_chain"] = relaunch_chain
                        attribution_outcome = target_out
                except Exception:
                    pass
                try:
                    from src.engine.procurement_episode import load_procurement_episode

                    ep = await load_procurement_episode(session, t)
                    if (ep.get("summary") or {}).get("show_panel"):
                        target_out = attribution_outcome if isinstance(attribution_outcome, dict) else serialized_out
                        target_out["procurement_episode"] = ep
                        attribution_outcome = target_out
                except Exception:
                    pass
        except Exception:
            attribution_outcome = None

    is_viewer = getattr(current_user, "role", "viewer") == "viewer"
    if is_viewer:
        pipeline_action = None
        dedicated_risk_out = None
        if isinstance(attribution_outcome, dict):
            attribution_outcome.pop("bid_amount_mad", None)
            attribution_outcome.pop("bid_delta_mad", None)
            attribution_outcome.pop("bid_delta_pct", None)

    detail_verdict = cascade_res.decision_recommendation
    detail_status_l = str(t.status or "").lower().strip()
    detail_out_status = str((attribution_outcome or {}).get("status") or "").lower().strip() if isinstance(attribution_outcome, dict) else ""
    if detail_status_l in ("annule", "annulé", "cancelled") or detail_out_status == "annule":
        detail_verdict = "ANNULÉ"
    elif (
        detail_out_status in ("attribue", "infructueux", "replaced")
        or detail_status_l in ("cloture", "clôturé", "closed", "attribue", "awarded", "infructueux")
        or (t.deadline_at is not None and t.deadline_at <= datetime.now(timezone.utc))
    ):
        if detail_verdict != "ANNULÉ":
            detail_verdict = "CLÔTURÉ"

    return TenderDetailResponse(
        portal_id=t.portal_id,
        source_type=t_source,
        reference=t.reference,
        title=t.title,
        buyer_name=buyer_name_str,
        execution_location=t.execution_location or "Maroc (National)",
        normalized_city=getattr(t, "normalized_city", None),
        main_category=t.main_category,
        prestation_type=resolved_prestation,
        published_at=_format_morocco_dt(t.published_at),
        deadline_at=_format_morocco_dt(t.deadline_at),
        status=t.status,
        attachment_available=bool(t.attachment_available or has_cached_zip or (t_source == "ao" and ao_info_detail and ao_info_detail.get("dce_url"))),
        cached_zip_available=has_cached_zip,
        attachment_url=t.attachment_url,
        match_score=cascade_res.overall_score,
        decision_verdict=detail_verdict,
        coverage_score=cascade_res.coverage_score,
        red_flags=cascade_res.red_flags,
        llm_reasoning=cascade_res.llm_reasoning,
        line_item_evaluations=cascade_res.line_item_matches,
        alignment_feedback=cascade_res.alignment_feedback,
        ai_matching=ai_diag,
        xyz_evaluation=xyz_out,
        antigravity_study=ag_study_out,
        ao_detail=ao_info_detail,
        profile_config=profile_cfg_payload,
        dedicated_risk=dedicated_risk_out,
        pipeline_action=pipeline_action,
        outcome=attribution_outcome,
        line_items=[
            LineItemSchema(
                item_order=i.item_order,
                designation=i.designation,
                technical_specs=i.technical_specs,
                unit=i.unit or "U",
                quantity=float(i.quantity) if i.quantity is not None else 1.0,
                tva_rate=float(i.tva_rate or 20.0),
                warranty_required=i.warranty_required
            )
            for i in t.line_items
        ],
        portal_url=detail_portal_url
    )


@router.get("/tenders/{portal_id}", response_model=TenderDetailResponse)
async def get_tender_detail(
    portal_id: int,
    profile_name: str = Query("it_hardware", description="Profile configuration to score against"),
    fast: bool = Query(False, description="Skip blocking market-context scan for instant first paint"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
):
    """Returns full details, specifications, line items, and real-time decision scoring for a tender"""
    return await _build_tender_detail(
        portal_id=portal_id,
        profile_name=profile_name,
        session=session,
        current_user=user,
        fast=fast,
    )

class PricingOverridePayload(BaseModel):
    line_costs_ht: Dict[str, float] = Field(default_factory=dict)
    logistics_cost_mad: Optional[float] = Field(default=None, ge=0.0, le=500000.0)
    cost_components_ht: Optional[Dict[str, float]] = Field(default=None)
    line_evidence: Optional[Dict[str, Dict[str, Any]]] = Field(default=None)
    target_margin_pct: Optional[float] = Field(default=None, ge=0.0, le=80.0)
    margin_basis: Optional[str] = Field(default=None)
    tva_rate: Optional[float] = Field(default=None, ge=0.0, le=30.0)
    reset: bool = False


async def _load_latest_v3_pricing_bridge(
    portal_id: int,
    session: AsyncSession,
    *,
    tenant_id: Any,
    line_items: List[Any],
    source_type: str = "bdc",
) -> Optional[Dict[str, Any]]:
    """Bridge latest v3 AiAnalysisRun & bpde_overrides into Annexe A pricing payload.

    Maps analyzed BPDE unit purchase costs (HT) onto `line_items` by ref/order/designation,
    extracts logistics/indirects & margin basis/pct, and returns `pricing_scenarios`.
    """
    import re as _re
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.ai_auto import AiAnalysisRun
    from src.models.preparation import TenderPreparation

    tid = parse_tenant_uuid(tenant_id)
    bpde_overrides: List[Dict[str, Any]] = []
    rj: Optional[Dict[str, Any]] = None

    try:
        prep = (
            await session.execute(
                select(TenderPreparation).where(
                    TenderPreparation.tenant_id == tid,
                    TenderPreparation.portal_id == int(portal_id),
                )
            )
        ).scalar_one_or_none()
        if prep and isinstance(prep.analysis_meta, dict):
            bpde_overrides = [x for x in (prep.analysis_meta.get("bpde_overrides") or []) if isinstance(x, dict)]
    except Exception:
        bpde_overrides = []

    try:
        run_row = (
            await session.execute(
                select(AiAnalysisRun)
                .where(
                    AiAnalysisRun.tenant_id == tid,
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.schema_version == "3.0",
                )
                .order_by(desc(AiAnalysisRun.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if run_row and isinstance(run_row.result_json, dict):
            rj = run_row.result_json
    except Exception:
        rj = None

    if not rj and not bpde_overrides:
        return None

    pl = (rj.get("pricing_limits") or {}) if isinstance(rj, dict) else {}
    ca = (rj.get("commercial_analysis") or {}) if isinstance(rj, dict) else {}
    gc = (rj.get("grounded_cost") or {}) if isinstance(rj, dict) else {}

    def _nref(v: Any) -> str:
        return _re.sub(r"[^A-Z0-9]", "", str(v or "").upper())

    def _ndes(v: Any) -> str:
        return _re.sub(r"[^a-z0-9]", "", str(v or "").lower())[:28]

    # Collect priced BPDE rows (bpde_overrides take priority over run bpde_lines)
    priced_rows: List[Dict[str, Any]] = []
    for src_rows in (bpde_overrides, pl.get("bpde_lines") or []):
        for row in src_rows:
            if not isinstance(row, dict):
                continue
            pu = row.get("pu_ht")
            try:
                pu_f = float(pu) if pu is not None else None
            except (TypeError, ValueError):
                pu_f = None
            if pu_f is None or pu_f <= 0:
                continue
            priced_rows.append({
                "ref": str(row.get("ref") or "").strip(),
                "nref": _nref(row.get("ref")),
                "des": str(row.get("designation") or "").strip(),
                "ndes": _ndes(row.get("designation")),
                "pu_ht": round(pu_f, 2),
                "pu_source": str(row.get("pu_source") or row.get("source") or "ai_estimate"),
            })

    # Fallback: commercial_analysis.line_costs / grounded_cost.lines
    gc_by_order: Dict[int, float] = {}
    for src_lines in (ca.get("line_costs") or [], gc.get("lines") or []):
        for ln in src_lines:
            if not isinstance(ln, dict):
                continue
            ord_v = ln.get("item_order")
            base_v = ln.get("base_cost_ht")
            qty_v = ln.get("quantity") or 1.0
            try:
                if ord_v is not None and base_v is not None and float(base_v) > 0:
                    q_f = float(qty_v) if float(qty_v) > 0 else 1.0
                    gc_by_order.setdefault(int(ord_v), round(float(base_v) / q_f, 2))
            except (TypeError, ValueError):
                continue

    from src.engine.v3.pricing_limits import is_synthetic_ao_placeholder_line_items

    is_ao_placeholder = is_synthetic_ao_placeholder_line_items(line_items, source_type=source_type)
    line_costs_ht: Dict[str, float] = {}
    if not (is_ao_placeholder and len(priced_rows) > 1):
        for idx, li in enumerate(line_items or []):
            item_order = int(getattr(li, "item_order", None) or (idx + 1))
            key = str(item_order)
            des = str(getattr(li, "designation", "") or "").strip()
            li_ndes = _ndes(des)
            li_nref = ""
            m_ref = _re.search(r"r[ée]f[ée]rence\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9\s/\-]{1,24})", des, _re.IGNORECASE)
            if m_ref:
                li_nref = _nref(m_ref.group(1))

            matched_pu: Optional[float] = None
            for pr in priced_rows:
                if li_nref and pr["nref"] == li_nref and li_ndes and pr["ndes"] and (pr["ndes"] in li_ndes or li_ndes in pr["ndes"]):
                    matched_pu = pr["pu_ht"]
                    break
            if matched_pu is None:
                for pr in priced_rows:
                    if pr["nref"] and ((li_nref and pr["nref"] == li_nref) or (len(pr["nref"]) >= 4 and pr["nref"] in _nref(des))):
                        matched_pu = pr["pu_ht"]
                        break
            if matched_pu is None and item_order in gc_by_order:
                matched_pu = gc_by_order[item_order]
            if matched_pu is None and len(line_items or []) == 1 and len(priced_rows) == 1:
                matched_pu = priced_rows[0]["pu_ht"]

            if matched_pu is not None and matched_pu > 0:
                line_costs_ht[key] = matched_pu

    rec_price = ca.get("recommended_price") if isinstance(ca.get("recommended_price"), dict) else {}
    margin_pct = rec_price.get("margin_pct")
    if margin_pct is None and isinstance(ca.get("pricing_scenarios"), list) and len(ca["pricing_scenarios"]) >= 2:
        margin_pct = ca["pricing_scenarios"][1].get("margin_pct")
    raw_basis = str(ca.get("margin_basis") or "SELLING_PRICE").upper()
    margin_basis = "selling_price" if "SELLING" in raw_basis or "PRICE" in raw_basis else "markup"

    rollup = ca.get("bpde_cost_rollup") if isinstance(ca.get("bpde_cost_rollup"), dict) else {}
    ext_ht = rollup.get("financing_overhead_ht")
    if ext_ht is None and isinstance(ca.get("indirect_costs"), dict):
        ext_ht = ca["indirect_costs"].get("total_ht")
    try:
        logistics_ht = round(max(0.0, float(ext_ht)), 2) if ext_ht is not None else None
    except (TypeError, ValueError):
        logistics_ht = None

    tva_val = gc.get("tva_rate_used") or pl.get("tva_rate")
    try:
        tva_rate = float(tva_val) if tva_val is not None and float(tva_val) >= 0 else None
    except (TypeError, ValueError):
        tva_rate = None

    scenarios_out: List[Dict[str, Any]] = []
    for s_idx, sc in enumerate(ca.get("pricing_scenarios") or []):
        if not isinstance(sc, dict):
            continue
        scenarios_out.append({
            "key": ["aggressive", "balanced", "comfort"][s_idx] if s_idx < 3 else f"s{s_idx}",
            "name": str(sc.get("name") or f"Scénario {s_idx + 1}"),
            "margin_pct": round(float(sc.get("margin_pct") or 0.0), 1),
            "margin_basis": margin_basis,
            "margin_amount": round(float(sc.get("margin_amount") or 0.0), 2),
            "full_cost_ht": round(float(sc.get("full_cost_ht") or 0.0), 2),
            "selling_price_ht": round(float(sc.get("selling_price_ht") or 0.0), 2),
            "selling_price_ttc": round(float(sc.get("selling_price_ttc") or 0.0), 2),
            "recommended": s_idx == 1,
            "basis": str(sc.get("basis") or "AI_V3"),
        })

    if not line_costs_ht and not scenarios_out:
        return None

    return {
        "line_costs_ht": line_costs_ht,
        "logistics_cost_mad": logistics_ht,
        "target_margin_pct": round(float(margin_pct), 2) if margin_pct is not None else 25.0,
        "margin_basis": margin_basis,
        "tva_rate": tva_rate,
        "pricing_scenarios": scenarios_out,
        "source_label": "Analyse IA v3 / BPDE",
        "has_verified_quotes": bool(rollup.get("all_user_quoted") or any(p["pu_source"] == "manual_quote" for p in priced_rows)),
    }


async def _load_pricing_meta(
    portal_id: int,
    session: AsyncSession,
    tenant_id: Optional[object] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    from src.core.tenant_context import parse_tenant_uuid
    from src.engine.bid_prep import load_prep_fallback
    from src.models.preparation import TenderPreparation

    tid = parse_tenant_uuid(tenant_id)
    saved_ov: Optional[Dict[str, Any]] = None
    ai_snapshot: Optional[Dict[str, Any]] = None
    try:
        prep = (
            await session.execute(
                select(TenderPreparation).where(
                    TenderPreparation.tenant_id == tid,
                    TenderPreparation.portal_id == portal_id,
                )
            )
        ).scalar_one_or_none()
        if prep and isinstance(prep.analysis_meta, dict):
            ov = prep.analysis_meta.get("pricing_override")
            snap = prep.analysis_meta.get("ai_pricing_snapshot")
            if isinstance(ov, dict):
                saved_ov = ov
            if isinstance(snap, dict):
                ai_snapshot = snap
    except Exception:
        pass
    if saved_ov is None or ai_snapshot is None:
        fb = load_prep_fallback(portal_id, tenant_id=tid)
        if isinstance(fb, dict) and isinstance(fb.get("analysis_meta"), dict):
            if saved_ov is None and isinstance(fb["analysis_meta"].get("pricing_override"), dict):
                saved_ov = fb["analysis_meta"].get("pricing_override")
            if ai_snapshot is None and isinstance(fb["analysis_meta"].get("ai_pricing_snapshot"), dict):
                ai_snapshot = fb["analysis_meta"].get("ai_pricing_snapshot")
    return saved_ov, ai_snapshot


async def _load_pricing_override(portal_id: int, session: AsyncSession) -> Optional[Dict[str, Any]]:
    saved_ov, _ = await _load_pricing_meta(portal_id, session)
    return saved_ov


def _build_baseline_summary(payload: Dict[str, Any], source_label: str) -> Dict[str, Any]:
    return {
        "available": True,
        "source_label": source_label,
        "base_cost_ht": payload.get("base_cost_ht"),
        "logistics_cost_mad": payload.get("logistics_cost_mad"),
        "floor_price_ttc": payload.get("floor_price_ttc"),
        "recommended_bid_ttc": payload.get("recommended_bid_ttc"),
        "target_margin_pct": payload.get("target_margin_pct"),
        "tva_rate": payload.get("tva_rate"),
        "estimation_source": payload.get("estimation_source"),
        "line_costs_ht": {
            str(ln.get("key")): ln.get("unit_cost_ht")
            for ln in (payload.get("line_estimates") or [])
        },
        "line_breakdowns": {
            str(ln.get("key")): ln.get("breakdown")
            for ln in (payload.get("line_estimates") or [])
            if ln.get("breakdown")
        },
    }


def _attach_pricing_baselines(
    payload: Dict[str, Any],
    *,
    t: Tender,
    ao_estimation_mad: Optional[float],
    eff_margin: float,
    default_logistics_mad: float,
    default_tva_rate: float,
    saved_override: Optional[Dict[str, Any]],
    ai_snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    auto_payload = (
        _compute_tender_pricing_payload(
            t=t,
            ao_estimation_mad=ao_estimation_mad,
            target_margin_pct=eff_margin,
            default_logistics_mad=default_logistics_mad,
            default_tva_rate=default_tva_rate,
            saved_override=None,
        )
        if saved_override is not None
        else payload
    )
    payload["auto_baseline"] = _build_baseline_summary(
        auto_payload,
        "Est. MO" if ao_estimation_mad else "Auto Mostachar",
    )

    if isinstance(ai_snapshot, dict) and (
        ai_snapshot.get("recommended_bid_ttc") is not None or ai_snapshot.get("base_cost_ht") is not None
    ):
        payload["ai_baseline"] = {
            "available": True,
            **ai_snapshot,
            "source_label": ai_snapshot.get("source_label") or "Reco IA (Étude)",
        }
        return payload

    if isinstance(saved_override, dict) and saved_override.get("source") == "ai_validation":
        payload["ai_baseline"] = _build_baseline_summary(payload, "Reco IA (Étude)")
        return payload

    # Fallback: derive AI baseline from saved Synthèse & Notes IA if proposals exist
    try:
        from src.engine.ai_proposals import extract_ai_proposals
        from src.engine.ao_brief import load_ao_brief

        brief = load_ao_brief(t.portal_id) or {}
        summary_txt = str(brief.get("summary") or "").strip()
        if summary_txt:
            props = extract_ai_proposals(
                summary=summary_txt,
                current_pricing=auto_payload,
                current_tender={"portal_id": t.portal_id, "reference": t.reference, "title": t.title},
            )
            line_rows = ((props.get("line_costs") or {}).get("rows") or []) if isinstance(props, dict) else []
            prop_log = (props.get("logistics") or {}).get("proposed_mad") if isinstance(props, dict) else None
            prop_margin = (props.get("margin") or {}).get("proposed_pct") if isinstance(props, dict) else None
            has_ai_nums = bool(line_rows) or (props.get("logistics") or {}).get("available") or (props.get("margin") or {}).get("available")
            if has_ai_nums:
                ai_ov = {
                    "line_costs_ht": {str(r["key"]): float(r["proposed_unit_ht"]) for r in line_rows if r.get("proposed_unit_ht") is not None},
                    "line_breakdowns": {str(r["key"]): r["breakdown"] for r in line_rows if r.get("breakdown")},
                    "logistics_cost_mad": float(prop_log) if prop_log is not None else default_logistics_mad,
                    "target_margin_pct": float(prop_margin) if prop_margin is not None else eff_margin,
                    "tva_rate": default_tva_rate,
                }
                ai_payload = _compute_tender_pricing_payload(
                    t=t,
                    ao_estimation_mad=ao_estimation_mad,
                    target_margin_pct=eff_margin,
                    default_logistics_mad=default_logistics_mad,
                    default_tva_rate=default_tva_rate,
                    saved_override=ai_ov,
                )
                payload["ai_baseline"] = _build_baseline_summary(ai_payload, "Reco IA (Synthèse)")
                return payload
    except Exception:
        pass

    payload["ai_baseline"] = None
    return payload


def _compute_tender_pricing_payload(
    t: Tender,
    ao_estimation_mad: Optional[float],
    target_margin_pct: float,
    default_logistics_mad: float,
    default_tva_rate: float,
    saved_override: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    from src.engine.cost_estimator import CostEstimator

    payload = CostEstimator.estimate_tender(
        portal_id=t.portal_id,
        source_type=getattr(t, "source_type", "bdc") or "bdc",
        title=t.title or "",
        line_items=list(t.line_items or []),
        ao_estimation_mad=ao_estimation_mad,
        target_margin_pct=target_margin_pct,
        default_logistics_mad=default_logistics_mad,
        default_tva_rate=default_tva_rate,
        saved_override=saved_override,
    )
    payload["reference"] = t.reference
    return payload


async def _build_tender_pricing_intelligence(
    *,
    portal_id: int,
    target_margin_pct: Optional[float] = None,
    profile_name: Optional[str] = None,
    session: AsyncSession,
    user: User,
) -> Dict[str, Any]:
    if profile_name and not user_can_access_profile(user, profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_name}'.")
    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Tender #{portal_id} not found")

    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        t_source = getattr(t, "source_type", "bdc") or "bdc"
        ao_estimation_mad = None
        if t_source == "ao":
            ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == t.portal_id))).scalar_one_or_none()
            if ao_row and ao_row.estimation_mad is not None and float(ao_row.estimation_mad) > 0:
                ao_estimation_mad = float(ao_row.estimation_mad)

        default_margin = 25.0
        default_logistics = 1500.0
        default_tva = 20.0
        if profile_name:
            try:
                prof = load_profile(profile_name, tenant_id=user.tenant_id)
                pd = getattr(prof, "pricing_defaults", None)
                if pd is not None:
                    default_margin = float(pd.default_margin_pct)
                    default_logistics = float(pd.default_logistics_mad)
                    default_tva = float(pd.default_tva_rate)
            except Exception:
                pass

        eff_margin = float(target_margin_pct) if target_margin_pct is not None else default_margin
        saved_override, ai_snapshot = await _load_pricing_meta(portal_id, session, tenant_id=user.tenant_id)
        v3_bridge = await _load_latest_v3_pricing_bridge(
            portal_id,
            session,
            tenant_id=user.tenant_id,
            line_items=list(t.line_items or []),
            source_type=t_source,
        )

        # Auto-hydrate Annexe A from analyzed v3 / BPDE prices when operator hasn't saved custom overrides yet
        effective_override = saved_override
        hydrated_from_v3 = False
        if effective_override is None and v3_bridge and v3_bridge.get("line_costs_ht"):
            effective_override = {
                "line_costs_ht": v3_bridge["line_costs_ht"],
                "logistics_cost_mad": v3_bridge["logistics_cost_mad"] if v3_bridge["logistics_cost_mad"] is not None else default_logistics,
                "target_margin_pct": float(target_margin_pct) if target_margin_pct is not None else float(v3_bridge["target_margin_pct"]),
                "margin_basis": v3_bridge["margin_basis"],
                "tva_rate": v3_bridge["tva_rate"] if v3_bridge["tva_rate"] is not None else default_tva,
                "source": "ai_v3_analysis",
            }
            hydrated_from_v3 = True

        # Expose v3 baseline snapshot if no explicit ai_pricing_snapshot was saved yet
        effective_ai_snapshot = ai_snapshot
        if effective_ai_snapshot is None and v3_bridge and v3_bridge.get("line_costs_ht"):
            v3_ov_for_snap = {
                "line_costs_ht": v3_bridge["line_costs_ht"],
                "logistics_cost_mad": v3_bridge["logistics_cost_mad"] if v3_bridge["logistics_cost_mad"] is not None else default_logistics,
                "target_margin_pct": float(v3_bridge["target_margin_pct"]),
                "margin_basis": v3_bridge["margin_basis"],
                "tva_rate": v3_bridge["tva_rate"] if v3_bridge["tva_rate"] is not None else default_tva,
            }
            v3_payload_snap = _compute_tender_pricing_payload(
                t=t,
                ao_estimation_mad=ao_estimation_mad,
                target_margin_pct=float(v3_bridge["target_margin_pct"]),
                default_logistics_mad=default_logistics,
                default_tva_rate=default_tva,
                saved_override=v3_ov_for_snap,
            )
            effective_ai_snapshot = _build_baseline_summary(
                v3_payload_snap,
                "BPDE vérifié" if v3_bridge.get("has_verified_quotes") else "Analyse IA v3",
            )
            effective_ai_snapshot["margin_basis"] = v3_bridge["margin_basis"]

        payload = _compute_tender_pricing_payload(
            t=t,
            ao_estimation_mad=ao_estimation_mad,
            target_margin_pct=eff_margin,
            default_logistics_mad=default_logistics,
            default_tva_rate=default_tva,
            saved_override=effective_override,
        )
        if hydrated_from_v3 and v3_bridge:
            payload["estimation_source"] = "ai_v3_analysis"
            payload["margin_basis"] = v3_bridge["margin_basis"]
            payload["target_margin_pct"] = float(effective_override["target_margin_pct"])
            payload["is_sourced"] = True
            payload["v3_hydrated"] = True

        # Attach 3 selling-price scenarios computed strictly with Decimal pricing_math on the SAME margin_basis
        from src.engine.pricing_math import compute_sell_from_cost, ht_to_ttc, normalize_margin_basis, q2, to_dec

        full_cost_d = q2(to_dec(payload.get("base_cost_ht") or 0) + to_dec(payload.get("logistics_cost_mad") or 0))
        eff_tva_d = to_dec(payload.get("tva_rate") if payload.get("tva_rate") is not None else default_tva)
        eff_basis_raw = str(payload.get("margin_basis") or "markup_on_cost")
        eff_basis_norm = normalize_margin_basis(eff_basis_raw)
        eff_target_m = float(payload.get("target_margin_pct") if payload.get("target_margin_pct") is not None else eff_margin)
        if full_cost_d > 0:
            scn_specs = [
                ("aggressive", "Agressif (Plancher)", 10.0),
                ("balanced", "Équilibré (Cible)", eff_target_m),
                ("comfort", "Confort", min(45.0, round(eff_target_m + 10.0, 1))),
            ]
            built_scenarios = []
            for sk, sn, sm in scn_specs:
                s_res = compute_sell_from_cost(full_cost_d, to_dec(sm), basis=eff_basis_norm)
                ttc_res = ht_to_ttc(s_res["sell_ht"], tva_rate=eff_tva_d)
                built_scenarios.append({
                    "key": sk,
                    "name": sn,
                    "margin_pct": round(sm, 1),
                    "margin_basis": "selling_price" if eff_basis_norm == "margin" else "markup_on_cost",
                    "markup_pct": float(s_res["markup_pct"]),
                    "gross_margin_pct": float(s_res["margin_on_price_pct"]),
                    "full_cost_ht": float(full_cost_d),
                    "selling_price_ht": float(s_res["sell_ht"]),
                    "selling_price_ttc": float(ttc_res["ttc"]),
                    "margin_amount": float(s_res["margin_mad"]),
                    "recommended": sk == "balanced",
                    "basis": "AI_V3" if hydrated_from_v3 else "COMPUTED",
                })
            payload["pricing_scenarios"] = built_scenarios
        elif v3_bridge and v3_bridge.get("pricing_scenarios"):
            payload["pricing_scenarios"] = v3_bridge["pricing_scenarios"]
        else:
            payload["pricing_scenarios"] = []

        _attach_pricing_baselines(
            payload,
            t=t,
            ao_estimation_mad=ao_estimation_mad,
            eff_margin=eff_margin,
            default_logistics_mad=default_logistics,
            default_tva_rate=default_tva,
            saved_override=effective_override,
            ai_snapshot=effective_ai_snapshot,
        )

        # Query historical comparables using a meaningful domain keyword (not boilerplate like 'Fourniture'/'Achat')
        from src.engine.award_similarity import extract_meaningful_tokens
        meaningful = extract_meaningful_tokens(t.title or "")
        best_kw = max(meaningful, key=len) if meaningful else ""
        comparables = (
            await PricingHelper.get_historical_comparables(
                session=session,
                buyer_name=t.buyer.official_name if t.buyer else "",
                title_keyword=best_kw,
                limit=3
            )
            if len(best_kw) >= 5
            else []
        )
        payload["historical_comparables"] = comparables
        return payload


_PRICING_EPOCH_MEM: Dict[int, str] = {}


async def _get_pricing_epoch(portal_id: int, use_cache: bool) -> str:
    if not use_cache:
        return "test"
    from src.core.redis_bus import get_cached_json
    val = await get_cached_json(f"bergag:pricing_epoch:{portal_id}")
    if isinstance(val, dict) and val.get("ep"):
        ep = str(val["ep"])
        _PRICING_EPOCH_MEM[portal_id] = ep
        return ep
    return _PRICING_EPOCH_MEM.get(portal_id, "0")


async def _bump_pricing_epoch(portal_id: int) -> str:
    from src.core.redis_bus import set_cached_json
    ep = f"{_time.time_ns()}"
    _PRICING_EPOCH_MEM[portal_id] = ep
    await set_cached_json(f"bergag:pricing_epoch:{portal_id}", {"ep": ep}, ttl_seconds=86400)
    return ep


@router.get("/tenders/{portal_id}/pricing")
async def get_tender_pricing_intelligence(
    portal_id: int,
    target_margin_pct: Optional[float] = Query(None, ge=0.0, le=80.0),
    profile_name: Optional[str] = Query(None),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Returns line-by-line & dual-sided pricing corridor:
    - Spec/unit/category-aware CostEstimator (with min/base/max HT range),
    - Official AO estimation anchoring when present,
    - Saved operator overrides from TenderPreparation,
    - Historical comparables from TGR awards.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        price_ep = await _get_pricing_epoch(portal_id, True)
        margin_tok = round(float(target_margin_pct), 2) if target_margin_pct is not None else "d"
        cache_key = (
            f"bergag:pricing:v2:e:{radar_ep}:p:{price_ep}:{user.tenant_id}:{portal_id}:"
            f"{(profile_name or 'default').strip()}:{margin_tok}"
        )
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "portal_id" in cached:
            return cached

    payload = await _build_tender_pricing_intelligence(
        portal_id=portal_id,
        target_margin_pct=target_margin_pct,
        profile_name=profile_name,
        session=session,
        user=user,
    )
    if use_cache and cache_key:
        await set_cached_json(cache_key, payload, ttl_seconds=300)
    return payload


@router.put("/tenders/{portal_id}/pricing")
async def save_tender_pricing_override(
    portal_id: int,
    body: PricingOverridePayload,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Persists custom operator unit costs & logistics into TenderPreparation and returns updated corridor."""
    from src.engine.bid_prep import build_initial_preparation, save_prep_fallback
    from src.models.preparation import TenderPreparation

    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    t = (await session.execute(stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Tender #{portal_id} not found")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    ao_row = None
    ao_estimation_mad = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == t.portal_id))).scalar_one_or_none()
        if ao_row and ao_row.estimation_mad is not None and float(ao_row.estimation_mad) > 0:
            ao_estimation_mad = float(ao_row.estimation_mad)

    override_obj: Optional[Dict[str, Any]] = None
    if not body.reset:
        from src.engine.cost_estimator import COST_COMPONENT_KEYS
        from src.engine.pricing_math import normalize_margin_basis
        clean_comps = None
        if isinstance(body.cost_components_ht, dict):
            clean_comps = {
                ck: round(max(0.0, float(body.cost_components_ht[ck])), 2)
                for ck in COST_COMPONENT_KEYS
                if body.cost_components_ht.get(ck) is not None
            }
        clean_ev = None
        if isinstance(body.line_evidence, dict):
            clean_ev = {
                str(k): {
                    "source_type": str(v.get("source_type") or "manual_estimate")[:40],
                    "source_reference": str(v.get("source_reference") or "").strip()[:160] or None,
                    "observed_at": str(v.get("observed_at") or "").strip()[:40] or None,
                    "valid_until": str(v.get("valid_until") or "").strip()[:40] or None,
                }
                for k, v in body.line_evidence.items()
                if isinstance(v, dict)
            }
        override_obj = {
            "line_costs_ht": {str(k): round(float(v), 2) for k, v in (body.line_costs_ht or {}).items() if v is not None and float(v) >= 0},
            "logistics_cost_mad": round(float(body.logistics_cost_mad), 2) if body.logistics_cost_mad is not None else None,
            "cost_components_ht": clean_comps,
            "line_evidence": clean_ev,
            "target_margin_pct": round(float(body.target_margin_pct), 2) if body.target_margin_pct is not None else None,
            "margin_basis": normalize_margin_basis(body.margin_basis) if body.margin_basis else None,
            "tva_rate": round(float(body.tva_rate), 2) if body.tva_rate is not None else None,
            "updated_by": user.email,
        }

    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    tid = parse_tenant_uuid(getattr(user, "tenant_id", None))
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == portal_id,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        init_payload = build_initial_preparation(
            tender=t,
            ao_detail=ao_row,
            dce_text_blob="",
        )
        prep = TenderPreparation(
            tenant_id=tid,
            portal_id=portal_id,
            source_type=t_source,
            checklist=init_payload.get("checklist") or [],
            sourcing_items=init_payload.get("sourcing_items") or [],
            profiles_needed=init_payload.get("profiles_needed") or [],
            equipment_needed=init_payload.get("equipment_needed") or [],
            analysis_meta=dict(init_payload.get("analysis_meta") or {}),
            notes=init_payload.get("notes") or "",
            updated_by=user.email,
        )
        session.add(prep)

    from src.engine.bid_prep import sync_pricing_override_to_sourcing

    meta = dict(prep.analysis_meta or {})
    if override_obj is None:
        meta.pop("pricing_override", None)
    else:
        meta["pricing_override"] = override_obj
        prep.sourcing_items = sync_pricing_override_to_sourcing(prep.sourcing_items or [], override_obj)
    prep.analysis_meta = meta
    prep.updated_by = user.email
    await session.commit()

    with use_tenant_context(tid):
        save_prep_fallback(portal_id, {
            "portal_id": portal_id,
            "source_type": t_source,
            "checklist": prep.checklist,
            "sourcing_items": prep.sourcing_items,
            "profiles_needed": prep.profiles_needed,
            "equipment_needed": prep.equipment_needed,
            "analysis_meta": meta,
            "notes": prep.notes or "",
        })

    eff_margin = float(body.target_margin_pct) if body.target_margin_pct is not None else 25.0
    payload = _compute_tender_pricing_payload(
        t=t,
        ao_estimation_mad=ao_estimation_mad,
        target_margin_pct=eff_margin,
        default_logistics_mad=1500.0,
        default_tva_rate=20.0,
        saved_override=override_obj,
    )
    _attach_pricing_baselines(
        payload,
        t=t,
        ao_estimation_mad=ao_estimation_mad,
        eff_margin=eff_margin,
        default_logistics_mad=1500.0,
        default_tva_rate=20.0,
        saved_override=override_obj,
        ai_snapshot=meta.get("ai_pricing_snapshot") if isinstance(meta.get("ai_pricing_snapshot"), dict) else None,
    )
    payload["saved"] = True
    payload["historical_comparables"] = []
    await _bump_pricing_epoch(portal_id)
    return payload

_SIMILAR_AWARDS_CACHE: Dict[tuple, Tuple[float, Dict[str, Any]]] = {}


@router.get("/tenders/{portal_id}/similar-awards")
async def get_tender_similar_awards(
    portal_id: int,
    min_similarity: float = Query(28.0, ge=5.0, le=90.0),
    limit: int = Query(12, ge=1, le=30),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Measures similarity against historical closed & awarded notices (`awards`)
    to provide empirical price estimation corridors (P25, Median, Weighted Avg, P75)
    and recurring winning competitors for this type of consultation.
    """
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    sim_round = round(min_similarity, 1)
    radar_ep = await get_radar_cache_epoch() if use_cache else "test"
    cache_key = (radar_ep, portal_id, sim_round, limit)
    redis_key = f"bergag:radar:e:{radar_ep}:similar:{portal_id}:{sim_round}:{limit}"

    if use_cache:
        if cache_key in _SIMILAR_AWARDS_CACHE:
            ts, cached_val = _SIMILAR_AWARDS_CACHE[cache_key]
            if (_time.monotonic() - ts) < 120.0:
                return cached_val
        redis_val = await get_cached_json(redis_key)
        if isinstance(redis_val, dict) and "matches" in redis_val:
            _SIMILAR_AWARDS_CACHE[cache_key] = (_time.monotonic(), redis_val)
            return redis_val

    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Tender #{portal_id} not found")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    sim_res = await AwardSimilarityEngine.find_similar_awards(
        session=session,
        tender=t,
        min_similarity=min_similarity,
        limit=limit,
    )
    sim_res["source_type"] = t_source
    if use_cache:
        _SIMILAR_AWARDS_CACHE[cache_key] = (_time.monotonic(), sim_res)
        if len(_SIMILAR_AWARDS_CACHE) > 250:
            oldest = next(iter(_SIMILAR_AWARDS_CACHE))
            _SIMILAR_AWARDS_CACHE.pop(oldest, None)
        await set_cached_json(redis_key, sim_res, ttl_seconds=600)
    return sim_res

@router.get("/tenders/{portal_id}/export-bordereau")
async def export_bordereau_csv(
    portal_id: int,
    format: str = Query("xlsx", pattern="^(xlsx|csv)$", description="Export format: xlsx (default) or csv"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_file_download_user),
):
    """
    Exports official Moroccan public procurement Bordereau des Prix - Détail Estimatif (BPDE)
    as a formatted Excel (.xlsx) workbook with live HT/TVA/TTC formulas and Moroccan attestation block.
    """
    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Tender #{portal_id} not found")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    doc_prefix = "APPEL D'OFFRES N°" if t_source == "ao" else "CONSULTATION BDC N°"
    buyer_name = t.buyer.official_name if t.buyer else "Organisme Public"
    deadline_str = t.deadline_at.strftime("%d/%m/%Y %H:%M") if t.deadline_at else "—"
    location_str = t.execution_location or "Maroc"
    file_tag = "AO" if t_source == "ao" else "BDC"
    safe_ref = (t.reference or str(t.portal_id)).replace("/", "-").replace("\\", "-")

    if format == "csv":
        output = io.StringIO()
        writer = csv.writer(output, delimiter=";", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["ROYAUME DU MAROC"])
        writer.writerow([f"ACHETEUR PUBLIC : {buyer_name}"])
        writer.writerow([f"{doc_prefix} : {t.reference} (ID Portail : #{t.portal_id})"])
        writer.writerow([f"OBJET : {t.title}"])
        writer.writerow([f"DATE LIMITE DE DÉPÔT : {deadline_str}"])
        writer.writerow([])
        writer.writerow(["BORDEREAU DES PRIX - DÉTAIL ESTIMATIF"])
        writer.writerow([
            "N° Prix",
            "Désignation des Prestations",
            "Spécifications Techniques",
            "Unité",
            "Quantité",
            "Prix Unitaire HT (DH)",
            "Taux TVA (%)",
            "Total HT (DH)",
            "Total TTC (DH)",
        ])
        for item in t.line_items:
            qty = float(item.quantity or 1.0)
            tva = float(item.tva_rate or 20.0)
            writer.writerow([
                f"{item.item_order}",
                item.designation,
                item.technical_specs or "Conforme aux prescriptions techniques",
                item.unit or "U",
                f"{qty:.2f}".replace(".", ","),
                "",
                f"{tva:.0f}%",
                "",
                "",
            ])
        csv_content = "sep=;\r\n" + output.getvalue()
        filename = f"Bordereau_{file_tag}_{t.portal_id}_{safe_ref}.csv"
        return Response(
            content=csv_content.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": build_content_disposition("attachment", filename)},
        )

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "BPDE"
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(border_style="thin", color="CBD5E1")
    med_side = Side(border_style="medium", color="0F172A")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    total_border = Border(left=thin_side, right=thin_side, top=med_side, bottom=med_side)

    header_fill = PatternFill("solid", fgColor="0F172A")
    banner_fill = PatternFill("solid", fgColor="065F46")
    meta_fill = PatternFill("solid", fgColor="F8FAFC")
    input_fill = PatternFill("solid", fgColor="FEF9C3")
    zebra_fill = PatternFill("solid", fgColor="F1F5F9")
    total_fill = PatternFill("solid", fgColor="ECFDF5")

    font_kingdom = Font(name="Calibri", size=13, bold=True, color="0F172A")
    font_meta_lbl = Font(name="Calibri", size=10, bold=True, color="334155")
    font_meta_val = Font(name="Calibri", size=10, bold=False, color="0F172A")
    font_banner = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    font_th = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    font_td = Font(name="Calibri", size=10, color="0F172A")
    font_td_bold = Font(name="Calibri", size=10, bold=True, color="0F172A")
    font_total = Font(name="Calibri", size=11, bold=True, color="065F46")

    # Administrative Header (Moroccan Decree 2-22-431 BPDE)
    ws.merge_cells("A1:I1")
    ws["A1"] = "ROYAUME DU MAROC — MARCHÉS PUBLICS (DÉCRET N° 2-22-431)"
    ws["A1"].font = font_kingdom
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 24

    meta_rows = [
        ("MAÎTRE D'OUVRAGE :", buyer_name),
        (f"{doc_prefix} :", f"{t.reference}   (ID Portail : #{t.portal_id})"),
        ("OBJET DU MARCHÉ :", t.title or ""),
        ("DATE LIMITE / LIEU :", f"{deadline_str}   •   Lieu d'exécution : {location_str}"),
    ]
    for idx_m, (lbl, val) in enumerate(meta_rows, start=2):
        ws.merge_cells(start_row=idx_m, start_column=1, end_row=idx_m, end_column=2)
        ws.merge_cells(start_row=idx_m, start_column=3, end_row=idx_m, end_column=9)
        c_lbl = ws.cell(row=idx_m, column=1, value=lbl)
        c_val = ws.cell(row=idx_m, column=3, value=val)
        c_lbl.font = font_meta_lbl
        c_val.font = font_meta_val
        c_lbl.fill = meta_fill
        c_val.fill = meta_fill
        c_lbl.alignment = Alignment(horizontal="left", vertical="center")
        c_val.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.row_dimensions[idx_m].height = 28 if idx_m == 4 else 20

    ws.row_dimensions[6].height = 8

    ws.merge_cells("A7:I7")
    ws["A7"] = "BORDEREAU DES PRIX - DÉTAIL ESTIMATIF (BPDE)"
    ws["A7"].font = font_banner
    ws["A7"].fill = banner_fill
    ws["A7"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[7].height = 24

    headers = [
        "N° Prix",
        "Désignation des Prestations",
        "Spécifications Techniques",
        "Unité",
        "Quantité",
        "Prix Unitaire HT (DH)",
        "Taux TVA (%)",
        "Total HT (DH)",
        "Total TTC (DH)",
    ]
    ws.row_dimensions[8].height = 28
    for col_idx, h_text in enumerate(headers, start=1):
        cell = ws.cell(row=8, column=col_idx, value=h_text)
        cell.font = font_th
        cell.fill = header_fill
        cell.border = cell_border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    sorted_items = sorted(t.line_items or [], key=lambda x: x.item_order or 0)
    first_data_row = 9
    cur_row = first_data_row
    for idx_i, item in enumerate(sorted_items):
        qty = float(item.quantity or 1.0)
        tva_dec = float(item.tva_rate or 20.0) / 100.0
        specs = item.technical_specs or "Conforme aux prescriptions techniques"
        row_fill = zebra_fill if idx_i % 2 == 1 else PatternFill(fill_type=None)

        vals = [
            int(item.item_order or (idx_i + 1)),
            item.designation or "",
            specs,
            item.unit or "U",
            qty,
            None,  # Editable PU HT
            tva_dec,
            f'=IF(F{cur_row}="","",E{cur_row}*F{cur_row})',
            f'=IF(H{cur_row}="","",H{cur_row}*(1+G{cur_row}))',
        ]
        for col_idx, val in enumerate(vals, start=1):
            c = ws.cell(row=cur_row, column=col_idx, value=val)
            c.font = font_td_bold if col_idx == 1 else font_td
            c.border = cell_border
            if col_idx == 6:
                c.fill = input_fill
            elif row_fill.fill_type:
                c.fill = row_fill

            if col_idx in (1, 4):
                c.alignment = Alignment(horizontal="center", vertical="top")
            elif col_idx in (2, 3):
                c.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            else:
                c.alignment = Alignment(horizontal="right", vertical="top")

            if col_idx in (5, 6, 8, 9):
                c.number_format = "#,##0.00"
            elif col_idx == 7:
                c.number_format = "0%"

        max_lines = max(len(str(item.designation or "")) // 38, len(str(specs)) // 34, 1)
        ws.row_dimensions[cur_row].height = min(140, max(22, (max_lines + 1) * 15))
        cur_row += 1

    last_data_row = max(first_data_row, cur_row - 1)
    if not sorted_items:
        ws.cell(row=first_data_row, column=1, value=1).border = cell_border
        ws.cell(row=first_data_row, column=2, value="Prestation globale (voir CPS / Avis)").border = cell_border
        ws.cell(row=first_data_row, column=4, value="Forfait").border = cell_border
        ws.cell(row=first_data_row, column=5, value=1).border = cell_border
        ws.cell(row=first_data_row, column=6, value=None).fill = input_fill
        ws.cell(row=first_data_row, column=7, value=0.20).number_format = "0%"
        ws.cell(row=first_data_row, column=8, value=f'=IF(F{first_data_row}="","",E{first_data_row}*F{first_data_row})').number_format = "#,##0.00"
        ws.cell(row=first_data_row, column=9, value=f'=IF(H{first_data_row}="","",H{first_data_row}*(1+G{first_data_row}))').number_format = "#,##0.00"
        cur_row = first_data_row + 1
        last_data_row = first_data_row

    # Moroccan Financial Summary (HT / TVA / TTC)
    summary_rows = [
        ("TOTAL HORS TAXES (HT)", f"=SUM(H{first_data_row}:H{last_data_row})", font_td_bold, meta_fill, cell_border),
        ("MONTANT TVA", f"=SUM(I{first_data_row}:I{last_data_row})-SUM(H{first_data_row}:H{last_data_row})", font_td_bold, meta_fill, cell_border),
        ("TOTAL TOUTES TAXES COMPRISES (TTC)", f"=SUM(I{first_data_row}:I{last_data_row})", font_total, total_fill, total_border),
    ]
    for s_lbl, s_formula, s_font, s_fill, s_border in summary_rows:
        ws.merge_cells(start_row=cur_row, start_column=1, end_row=cur_row, end_column=7)
        c_lbl = ws.cell(row=cur_row, column=1, value=s_lbl)
        c_lbl.font = s_font
        c_lbl.fill = s_fill
        c_lbl.alignment = Alignment(horizontal="right", vertical="center")
        for col_b in range(1, 8):
            ws.cell(row=cur_row, column=col_b).border = s_border
            ws.cell(row=cur_row, column=col_b).fill = s_fill
        ws.merge_cells(start_row=cur_row, start_column=8, end_row=cur_row, end_column=9)
        c_val = ws.cell(row=cur_row, column=8, value=s_formula)
        c_val.font = s_font
        c_val.fill = s_fill
        c_val.number_format = '#,##0.00 "DH"'
        c_val.alignment = Alignment(horizontal="right", vertical="center")
        ws.cell(row=cur_row, column=8).border = s_border
        ws.cell(row=cur_row, column=9).border = s_border
        ws.cell(row=cur_row, column=9).fill = s_fill
        ws.row_dimensions[cur_row].height = 22
        cur_row += 1

    # Moroccan Legal Attestation & Signature Block
    cur_row += 1
    ws.merge_cells(start_row=cur_row, start_column=1, end_row=cur_row, end_column=9)
    c_arr = ws.cell(
        row=cur_row,
        column=1,
        value="Arrêté le présent Bordereau des Prix - Détail Estimatif à la somme TTC de (en lettres) : ........................................................................................................ Dirhams.",
    )
    c_arr.font = font_meta_lbl
    c_arr.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[cur_row].height = 24

    cur_row += 2
    ws.merge_cells(start_row=cur_row, start_column=6, end_row=cur_row, end_column=9)
    c_sig = ws.cell(row=cur_row, column=6, value="Fait à .............................., le ....../....../2026\nCachet et signature du soumissionnaire :")
    c_sig.font = font_meta_lbl
    c_sig.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
    ws.row_dimensions[cur_row].height = 36

    col_widths = {"A": 9, "B": 42, "C": 38, "D": 11, "E": 12, "F": 19, "G": 12, "H": 18, "I": 18}
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width

    ws.freeze_panes = "A9"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    filename = f"Bordereau_{file_tag}_{t.portal_id}_{safe_ref}.xlsx"

    return Response(
        content=bio.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": build_content_disposition("attachment", filename)},
    )


@router.get("/tenders/{portal_id}/export-pdf")
async def export_tender_pdf(
    portal_id: int,
    mode: str = Query("full", pattern="^(exec|rfq|full)$", description="Mode PDF: exec, rfq ou full"),
    profile_name: Optional[str] = Query(None, description="Profil entreprise pour le scoring"),
    margin_pct: float = Query(25.0, ge=5.0, le=60.0, description="Marge cible pour la simulation prix"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_file_download_user),
):
    """
    Generates an executive-grade A4 PDF document for a BDC or AO tender:
    - ``exec``: 1-2 page Fiche Exécutive Décisionnelle
    - ``rfq``: External-safe Demande de Prix Fournisseur (zero internal scores/margins)
    - ``full``: Dossier Complet d'Analyse & Soumission
    """
    eff_profile = profile_name or getattr(user, "default_profile", None) or "special_ai_hybrid"
    if not user_can_access_profile(user, eff_profile):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{eff_profile}'.")
    detail = await _build_tender_detail(
        portal_id=portal_id,
        profile_name=eff_profile,
        session=session,
        current_user=user,
    )
    tender_dict = detail.model_dump()

    pricing_data: Optional[Dict[str, Any]] = None
    similar_data: Optional[Dict[str, Any]] = None
    buyer_hint: Optional[Dict[str, Any]] = None
    brief_data: Optional[Dict[str, Any]] = None
    files_list: List[Dict[str, Any]] = []

    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        if mode != "rfq":
            try:
                pricing_data = await _build_tender_pricing_intelligence(
                    portal_id=portal_id,
                    target_margin_pct=max(10.0, min(60.0, float(margin_pct))),
                    profile_name=eff_profile,
                    session=session,
                    user=user,
                )
            except Exception:
                pricing_data = None
            try:
                similar_data = await get_tender_similar_awards(
                    portal_id=portal_id,
                    min_similarity=20.0,
                    limit=12,
                    session=session,
                )
            except Exception:
                similar_data = None
            if detail.buyer_name:
                try:
                    from src.engine.buyer_radar import BuyerRadar
                    buyer_hint = await BuyerRadar(session).get_buyer_dossier(buyer_name=detail.buyer_name)
                except Exception:
                    buyer_hint = None
            try:
                from src.api.routes.ao_brief import load_ao_brief
                brief_data = load_ao_brief(portal_id, tenant_id=user.tenant_id)
            except Exception:
                brief_data = None
            try:
                from pathlib import Path as _Path
                from src.api.routes.attachments import list_cached_zip_files
                cache_zip = _Path("data/attachments") / f"tender_{portal_id}.zip"
                if cache_zip.exists() and cache_zip.stat().st_size > 0:
                    zf_info = list_cached_zip_files(cache_zip, portal_id=portal_id)
                    files_list = list(zf_info.get("files") or [])
            except Exception:
                files_list = []

        company: Dict[str, Any] = {}
        try:
            from src.api.routes.company_profile import load_company_profile
            company = load_company_profile(tenant_id=user.tenant_id)
        except Exception:
            company = {}

    from src.engine.pdf_dossier import build_tender_pdf_bytes
    pdf_bytes = build_tender_pdf_bytes(
        tender=tender_dict,
        mode=mode,
        pricing=pricing_data,
        similar_awards=similar_data,
        buyer_art91_hint=buyer_hint,
        attachment_files=files_list,
        ao_brief=brief_data,
        company_profile=company,
    )

    file_tag = "AO" if tender_dict.get("source_type") == "ao" else "BDC"
    mode_tag = {"exec": "Executive", "rfq": "RFQ_Fournisseur", "full": "Dossier_Complet"}.get(mode, mode)
    safe_ref = (tender_dict.get("reference") or str(portal_id)).replace("/", "-").replace("\\", "-").replace(" ", "_")
    filename = f"Bergag_{file_tag}_{portal_id}_{mode_tag}_{safe_ref[:40]}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": build_content_disposition("attachment", filename)},
    )

@router.post("/feed/feedback", response_model=AlignmentFeedbackResponse)
async def submit_alignment_feedback(
    req: AlignmentFeedbackRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Records domain expert alignment feedback on whether an avis fits a business sector/profile.
    - Boosts verified tenders (+15% score, floor 88% GO)
    - Demotes false positive misalignments (caps at 20%, NO-GO)
    - Automatically mines vocabulary to train the active learning model for future searches
    """
    if not user_can_access_profile(user, req.profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{req.profile_name}'.")
    stmt = (
        select(Tender)
        .options(selectinload(Tender.line_items), selectinload(Tender.buyer))
        .where(Tender.portal_id == req.portal_id)
    )
    res = await session.execute(stmt)
    tender = res.scalar_one_or_none()

    title = tender.title if tender else ""
    line_items_text = " ".join(item.designation for item in tender.line_items) if tender else ""

    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        feedback_manager.record_feedback(
            portal_id=req.portal_id,
            profile_name=req.profile_name,
            is_aligned=req.is_aligned,
            user_notes=req.user_notes,
            tender_title=title,
            line_items_text=line_items_text,
            tenant_id=user.tenant_id,
        )

        # Invalidate scoring & AI caches so the new score recalculates with the feedback
        ai_matching_agent.invalidate_diagnosis(portal_id=req.portal_id, profile_id=req.profile_name)
        ai_matching_agent._persist_ledger()
        invalidate_tender_cache(req.portal_id, req.profile_name)
        invalidate_feed_cache(req.profile_name, tenant_id=user.tenant_id)
        try:
            from src.core.redis_bus import bump_feed_cache_epoch
            await bump_feed_cache_epoch(req.profile_name, tenant_id=user.tenant_id)
        except Exception:
            pass

        is_all_sectors = bool(req.profile_name and req.profile_name.lower().strip() in ("all", "tous", "all_sectors", "*"))
        if is_all_sectors:
            profile = ALL_SECTORS_PROFILE
        else:
            try:
                profile = load_profile(req.profile_name, tenant_id=user.tenant_id)
            except FileNotFoundError:
                profile = load_all_profiles(tenant_id=user.tenant_id)[0]

        scoring_engine = ScoringCascadeEngine()

        tender_dict = {
            "portal_id": req.portal_id,
            "title": title,
            "reference": tender.reference if tender else f"#{req.portal_id}",
            "status": tender.status if tender else "active",
            "prestation_type": tender.prestation_type if tender else "",
            "execution_location": tender.execution_location if tender else "Maroc",
            "line_items": [
                {
                    "item_order": i.item_order,
                    "designation": i.designation,
                    "technical_specs": i.technical_specs,
                    "unit": i.unit,
                    "quantity": float(i.quantity) if i.quantity is not None else 1.0,
                    "tva_rate": float(i.tva_rate or 20.0),
                    "warranty_required": i.warranty_required
                }
                for i in (tender.line_items if tender else [])
            ]
        }
        if is_all_sectors:
            score = 100.0 if req.is_aligned else 20.0
            verdict = "GO" if req.is_aligned else "NO-GO"
        else:
            eval_res = await scoring_engine.evaluate_tender(tender_dict, profile)
            score = eval_res.overall_score
            verdict = eval_res.decision_recommendation

        stats = feedback_manager.get_profile_stats(req.profile_name, tenant_id=user.tenant_id)

    return AlignmentFeedbackResponse(
        success=True,
        portal_id=req.portal_id,
        profile_name=req.profile_name,
        alignment_feedback="aligned" if req.is_aligned else "misaligned",
        updated_score=score,
        updated_verdict=verdict,
        message="Alignement confirmé (+15% score bonifié). Modèle enrichi !" if req.is_aligned else "Avis marqué hors secteur (score neutralisé).",
        learned_terms_count=stats["learned_terms_count"]
    )

@router.delete("/feed/feedback/{portal_id}")
async def delete_alignment_feedback(
    portal_id: int,
    profile_name: str = Query(..., description="Profile name to reset feedback for"),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """Resets human feedback for a tender back to neutral AI evaluation"""
    if not user_can_access_profile(user, profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_name}'.")
    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        success = feedback_manager.delete_feedback(portal_id, profile_name, tenant_id=user.tenant_id)
        ai_matching_agent.invalidate_diagnosis(portal_id=portal_id, profile_id=profile_name)
        ai_matching_agent._persist_ledger()
        invalidate_tender_cache(portal_id, profile_name)
        invalidate_feed_cache(profile_name, tenant_id=user.tenant_id)
        try:
            from src.core.redis_bus import bump_feed_cache_epoch
            await bump_feed_cache_epoch(profile_name, tenant_id=user.tenant_id)
        except Exception:
            pass
    return {"success": success, "portal_id": portal_id, "profile_name": profile_name}

@router.get("/feed/feedback/stats")
async def get_feedback_learning_stats(
    profile_name: str = Query("it_hardware", description="Profile name"),
    user: User = Depends(get_current_user),
):
    """Returns RLHF alignment statistics and learned vocabulary for the profile"""
    if not user_can_access_profile(user, profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_name}'.")
    return feedback_manager.get_profile_stats(profile_name, tenant_id=user.tenant_id)


@router.get("/feed/high-score-alerts")
async def get_high_score_alerts(
    response: Response,
    profile_name: Optional[str] = Query(None, description="Preferred sector profile"),
    min_score: float = Query(70.0, ge=0.0, le=100.0),
    limit: int = Query(15, ge=1, le=50),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
):
    """
    Fast >= 70% alert endpoint for BDC & AO notifications (desktop/mobile PWA & Plus menu).
    Checks max(match_score, ai_matching_rate, xyz_score) >= min_score and safely resolves allowed profile.
    """
    from src.core.tenant_context import use_tenant_context

    chosen_profile = (profile_name or "").strip() or (user.default_profile or "it_hardware")
    if not user_can_access_profile(user, chosen_profile):
        allowed = [p for p in (user.allowed_profiles or []) if p and p != "*"]
        chosen_profile = allowed[0] if allowed else (user.default_profile or "it_hardware")

    # Query 'bdc' and 'ao' separately so we reuse the prewarmed per-source_type caches
    # instead of cold-recomputing an uncached ('profile', 'all') pool across 5,000+ tenders.
    all_open: List[TenderFeedItem] = []
    with use_tenant_context(user.tenant_id):
        for src_kind in ("bdc", "ao"):
            part = await get_tender_feed(
                response=response,
                profile_name=chosen_profile,
                min_score=0.0,
                search=None,
                region="all",
                category="all",
                urgency="all",
                published_within="all",
                status_filter="open",
                alignment_filter="all",
                studio_filter="all",
                exclude_closed=False,
                sort_by="score_desc",
                source_type=src_kind,
                role=user.role,
                limit=5000,
                offset=0,
                session=session,
                user=user,
            )
            all_open.extend(part or [])

    def _best_score(it: TenderFeedItem) -> float:
        s_rule = float(it.match_score or 0.0)
        s_ai = float(it.ai_matching.matching_rate or 0.0) if it.ai_matching and hasattr(it.ai_matching, "matching_rate") else (
            float(it.ai_matching.get("matching_rate", 0.0) or 0.0) if isinstance(it.ai_matching, dict) else 0.0
        )
        xyz = it.xyz_evaluation
        s_xyz = (
            float(xyz.get("opportunity_score", 0.0) or 0.0)
            if isinstance(xyz, dict)
            else float(getattr(xyz, "opportunity_score", 0.0) or 0.0)
        )
        return max(s_rule, s_ai, s_xyz)

    seen_keys = set()
    matched: List[Dict[str, Any]] = []
    for it in all_open:
        src = (it.source_type or "bdc").lower()
        key = (src, it.portal_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        best = _best_score(it)
        if best >= min_score:
            matched.append({
                "portal_id": it.portal_id,
                "source_type": src,
                "reference": it.reference,
                "title": it.title,
                "buyer_name": it.buyer_name,
                "deadline_at": it.deadline_at,
                "score": round(best, 1),
                "match_score": round(float(it.match_score or 0.0), 1),
                "url": f"/ao/{it.portal_id}" if src == "ao" else f"/avis/{it.portal_id}",
            })

    matched.sort(key=lambda x: (x["score"], x["portal_id"]), reverse=True)
    return {
        "success": True,
        "profile_used": chosen_profile,
        "min_score": min_score,
        "total_count": len(matched),
        "items": matched[:limit],
    }
