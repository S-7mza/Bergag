import uuid
import io
import csv
import json
import re
import zipfile
import mimetypes
from urllib.parse import quote
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple
from fastapi import APIRouter, Depends, Query, HTTPException, Response, UploadFile, File, Header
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
from src.api.schemas import AIMatchingDiagnosis
from src.api.auth import User, get_current_user, require_role, user_can_access_profile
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

ALL_SECTORS_PROFILE = CompanyProfileSchema(
    version="1.0",
    tenant_id="all",
    profile_id="all",
    profile_name="Tous les Secteurs",
    icon="🌐",
    description="Mode Global : Recherche transversale multi-secteurs sans restrictions ni contraintes de profil",
    macro_filters=MacroFilters(
        categories=["Fournitures", "Services", "Travaux"],
        prestation_types=[],
        geographic_coverage={"mode": "national"},
        financial_bands={"min_amount_mad": 0.0, "max_amount_mad": 500000.0},
        minimum_deadline_hours=0
    ),
    catalog=[],
    negative_constraints=NegativeConstraints(keywords=[], disallowed_buyer_types=[]),
    scoring_weights=ScoringWeights(line_item_coverage=0.25, semantic_similarity=0.25, feasibility_proximity=0.25, commercial_attractiveness=0.25)
)

@router.get("/profiles")
async def get_available_profiles(user: User = Depends(get_current_user)):
    """Lists all authorized company profiles with rich metadata, catalog item counts, keywords, and AI scoring weights"""
    profiles = load_all_profiles()
    res = []
    if user_can_access_profile(user, "all"):
        res.append({
            "id": "all",
            "tenant_id": "all",
            "profile_name": "Tous les Secteurs",
            "icon": "🌐",
            "description": "Mode Global : Recherche transversale multi-secteurs sans restrictions de profil",
            "categories": ["Fournitures", "Services", "Travaux"],
            "catalog_count": 0,
            "keywords_count": 0,
            "negative_keywords_count": 0,
            "scoring_mode": "cascade",
            "scoring_weights": {},
            "positive_keywords_sample": [],
            "negative_keywords_sample": [],
            "file_name": "global",
        })
    for p in profiles:
        pid = p.profile_id or p.tenant_id
        if not user_can_access_profile(user, pid):
            continue
        pos_kws = []
        for c in p.catalog:
            pos_kws.extend(getattr(c, "synonyms_fr", []))
            pos_kws.extend(getattr(c, "technical_keywords", []))
        kw_count = sum(
            len(getattr(c, "synonyms_fr", [])) + len(getattr(c, "synonyms_ar", [])) + len(getattr(c, "technical_keywords", []))
            for c in p.catalog
        )
        res.append({
            "id": pid,
            "tenant_id": p.tenant_id,
            "profile_name": p.profile_name,
            "icon": p.icon or DEFAULT_SECTOR_ICONS.get(p.profile_id or "", "🏷️"),
            "description": p.description or f"Secteur {p.profile_name}",
            "categories": p.macro_filters.categories,
            "catalog_count": len(p.catalog),
            "keywords_count": kw_count,
            "negative_keywords_count": len(p.negative_constraints.keywords),
            "scoring_mode": getattr(p, "scoring_mode", "cascade"),
            "scoring_weights": p.scoring_weights.model_dump() if p.scoring_weights else {},
            "positive_keywords_sample": list(dict.fromkeys(pos_kws))[:8],
            "negative_keywords_sample": list(p.negative_constraints.keywords)[:8],
            "file_name": f"{pid}.yaml",
        })
    return res

@router.get("/profiles/{profile_id}")
async def get_profile_detail(profile_id: str, user: User = Depends(get_current_user)):
    """Returns full details of an authorized sector profile including catalog items and weights"""
    if not user_can_access_profile(user, profile_id):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_id}' pour votre compte.")
    if profile_id.lower().strip() in ("all", "tous", "all_sectors", "*"):
        data = ALL_SECTORS_PROFILE.model_dump()
        data["id"] = "all"
        data["icon"] = "🌐"
        data["is_system_global"] = True
        return data
    try:
        profile = load_profile(profile_id)
        data = profile.model_dump()
        data["id"] = profile.profile_id or profile_id
        data["icon"] = profile.icon or DEFAULT_SECTOR_ICONS.get(profile_id, "🏷️")
        return data
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Secteur '{profile_id}' non trouvé")

@router.put("/profiles/{profile_id}")
async def update_profile_configuration(
    profile_id: str,
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin"]))
):
    """Updates an existing sector profile, modifying its keywords, weights, categories, or negative constraints (Admin only)"""
    if profile_id.lower().strip() in ("all", "tous", "all_sectors", "*"):
        raise HTTPException(status_code=400, detail="Le profil global 'Tous les Secteurs' est un profil système non modifiable.")
    try:
        # Preserve or assign tenant_id & profile_id
        if "tenant_id" not in payload:
            payload["tenant_id"] = f"{profile_id}-tenant"
        if "profile_name" not in payload:
            payload["profile_name"] = profile_id.replace("_", " ").title()

        saved = save_profile(payload, profile_id)
        # Invalidate evaluation caches & 24h scored feed cache for this profile
        _STAGE23_CACHE = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", {})
        if isinstance(_STAGE23_CACHE, dict):
            _STAGE23_CACHE.clear()
        invalidate_feed_cache(profile_id)

        return {
            "success": True,
            "message": f"Secteur '{saved.profile_name}' mis à jour avec succès",
            "profile": saved.model_dump()
        }
    except Exception as e:
        logger.error(f"Error updating profile {profile_id}: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail=f"Erreur mise à jour secteur: {str(e)}")

@router.post("/profiles")
async def create_new_sector_profile(
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin"])),
):
    """Creates a new sector profile with optional template cloning, keywords, weights, and categories (Admin only)."""
    name = (payload.get("profile_name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Le nom du secteur est obligatoire")

    slug = (payload.get("id") or "").strip().lower() or re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_")
    if not slug or slug in ("all", "tous", "all_sectors"):
        slug = f"sector_{int(datetime.now().timestamp())}"

    def _split_kws(val: Any) -> List[str]:
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        if isinstance(val, str):
            return [x.strip() for x in re.split(r"[,;\n]+", val) if x.strip()]
        return []

    template_id = (payload.get("template_profile_id") or "").strip()
    base_data: Dict[str, Any] = {}
    if template_id and template_id not in ("none", "blank", "all"):
        try:
            tmpl = load_profile(template_id)
            base_data = tmpl.model_dump(exclude={"profile_id"})
        except FileNotFoundError:
            base_data = {}

    profile_payload: Dict[str, Any] = {
        "version": base_data.get("version", "1.0"),
        "tenant_id": payload.get("tenant_id") or f"{slug}-tenant",
        "profile_name": name,
        "icon": payload.get("icon") or base_data.get("icon") or "🏷️",
        "description": payload.get("description") or base_data.get("description") or f"Profil dédié : {name}",
        "contact_email": payload.get("contact_email") or base_data.get("contact_email"),
        "scoring_mode": payload.get("scoring_mode") or base_data.get("scoring_mode") or "hybrid",
        "macro_filters": payload.get("macro_filters") or base_data.get("macro_filters") or {
            "categories": ["Fournitures", "Services", "Travaux"],
            "prestation_types": [],
            "geographic_coverage": {"mode": "national"},
            "financial_bands": {"min_amount_mad": 5000.0, "max_amount_mad": 500000.0},
            "minimum_deadline_hours": 24,
        },
        "catalog": payload.get("catalog") if "catalog" in payload else list(base_data.get("catalog") or []),
        "negative_constraints": payload.get("negative_constraints") or base_data.get("negative_constraints") or {
            "keywords": [],
            "disallowed_buyer_types": [],
        },
        "scoring_weights": payload.get("scoring_weights") or base_data.get("scoring_weights") or {
            "line_item_coverage": 0.45,
            "semantic_similarity": 0.30,
            "feasibility_proximity": 0.15,
            "commercial_attractiveness": 0.10,
            "ai_engine_weight": 0.35,
            "cascade_weight": 0.65,
        },
    }

    if "categories" in payload and isinstance(payload["categories"], list) and payload["categories"]:
        profile_payload["macro_filters"]["categories"] = payload["categories"]

    pos_kws = _split_kws(payload.get("positive_keywords"))
    if pos_kws:
        custom_item = {
            "id": "user_priority_focus",
            "label": "Mots-clés prioritaires",
            "weight": 1.3,
            "synonyms_fr": pos_kws,
            "synonyms_ar": [],
            "technical_keywords": pos_kws,
        }
        profile_payload["catalog"] = [custom_item] + [
            c for c in profile_payload["catalog"] if isinstance(c, dict) and c.get("id") != "user_priority_focus"
        ]

    neg_kws = _split_kws(payload.get("negative_keywords"))
    if neg_kws:
        existing_neg = list(profile_payload["negative_constraints"].get("keywords") or [])
        for kw in neg_kws:
            if kw not in existing_neg:
                existing_neg.append(kw)
        profile_payload["negative_constraints"]["keywords"] = existing_neg

    try:
        saved = save_profile(profile_payload, slug)
        return {
            "success": True,
            "message": f"Nouveau secteur '{saved.profile_name}' créé avec succès",
            "profile_id": slug,
            "profile": saved.model_dump(),
        }
    except Exception as e:
        logger.error(f"Error creating profile: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail=f"Erreur création secteur: {str(e)}")

@router.delete("/profiles/{profile_id}")
async def remove_sector_profile(profile_id: str):
    """Deletes a custom sector profile (standard profiles cannot be deleted)"""
    protected = {"all", "it_hardware", "software_data", "cctv_security"}
    if profile_id in protected:
        raise HTTPException(status_code=403, detail="Les secteurs standards du système ne peuvent pas être supprimés")

    success = delete_profile(profile_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Secteur '{profile_id}' introuvable")

    return {"success": True, "message": f"Secteur '{profile_id}' supprimé avec succès"}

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
_FEED_COMPUTE_LOCKS: Dict[tuple, Any] = {}
FEED_CACHE_TTL_SECONDS = 86400.0
FEED_DISK_CACHE_DIR = Path("data/feed_score_cache")


def _safe_cache_filename(profile_name: str, source_type: str) -> Path:
    safe_prof = re.sub(r"[^a-zA-Z0-9_-]", "_", profile_name or "default")
    safe_src = re.sub(r"[^a-zA-Z0-9_-]", "_", source_type or "bdc")
    return FEED_DISK_CACHE_DIR / f"{safe_prof}__{safe_src}__v2.json"


def _load_disk_feed_cache(profile_name: str, source_type: str) -> Optional[List[TenderFeedItem]]:
    path = _safe_cache_filename(profile_name, source_type)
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


def _save_disk_feed_cache(profile_name: str, source_type: str, items: List[TenderFeedItem]) -> None:
    try:
        FEED_DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _safe_cache_filename(profile_name, source_type)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([item.model_dump(mode="json") for item in items], ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
        _FEED_DISK_MTIMES[(profile_name, source_type)] = path.stat().st_mtime
    except Exception as e:
        logger.debug(f"Disk feed cache write skipped: {e}")


def invalidate_feed_cache(profile_name: Optional[str] = None, prewarm: bool = True):
    if profile_name is None:
        _FEED_SCORED_CACHE.clear()
        _FEED_DISK_MTIMES.clear()
        if FEED_DISK_CACHE_DIR.exists():
            for p in FEED_DISK_CACHE_DIR.glob("*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
    else:
        keys_to_drop = [k for k in _FEED_SCORED_CACHE if len(k) > 1 and k[0] == profile_name or (len(k) > 2 and k[0] == "search" and k[1] == profile_name)]
        for k in keys_to_drop:
            _FEED_SCORED_CACHE.pop(k, None)
        for k in [k for k in _FEED_DISK_MTIMES if k[0] == profile_name]:
            _FEED_DISK_MTIMES.pop(k, None)
        if FEED_DISK_CACHE_DIR.exists():
            safe_prof = re.sub(r"[^a-zA-Z0-9_-]", "_", profile_name)
            for p in FEED_DISK_CACHE_DIR.glob(f"{safe_prof}__*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
    if prewarm and not os.environ.get("PYTEST_CURRENT_TEST"):
        schedule_feed_prewarm(profile_name)


def _all_prewarm_targets(profile_name: Optional[str] = None) -> List[Tuple[str, str]]:
    if profile_name:
        return [(profile_name, "bdc"), (profile_name, "ao")]
    try:
        profiles = [p["id"] for p in ProfileManager().list_profiles() if p.get("id")]
    except Exception:
        profiles = ["special_ai_hybrid", "it_hardware"]
    if "all" not in profiles:
        profiles.append("all")
    targets: List[Tuple[str, str]] = []
    for pid in profiles:
        targets.append((pid, "bdc"))
        targets.append((pid, "ao"))
    return targets


def schedule_feed_prewarm(profile_name: Optional[str] = None) -> None:
    """Schedules non-blocking background pre-warming of 24h scored feed pools."""
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    targets = _all_prewarm_targets(profile_name)
    loop.create_task(prewarm_feed_caches(targets))


async def prewarm_feed_caches(targets: Optional[List[Tuple[str, str]]] = None) -> None:
    """Pre-computes 24h scored feed pools in the background so user requests are instant."""
    from src.database.session import async_session_factory
    from src.api.auth import User

    if targets is None:
        targets = _all_prewarm_targets()

    dummy_admin = User(
        id="system-prewarm",
        email="system@bergag.ma",
        full_name="System Prewarm",
        title="System",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    dummy_resp = Response()

    for prof_id, src_type in targets:
        base_key = (prof_id, src_type)
        cached = _FEED_SCORED_CACHE.get(base_key)
        if cached and (_time.monotonic() - cached[0]) < FEED_CACHE_TTL_SECONDS:
            continue
        if _load_disk_feed_cache(prof_id, src_type) is not None:
            continue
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
                    source_type=src_type,
                    role="admin",
                    limit=1,
                    offset=0,
                    session=session,
                    user=dummy_admin,
                )
        except Exception as e:
            logger.debug(f"[FeedPrewarm] Skipped {prof_id}/{src_type}: {e}")


def _parse_display_deadline(dl_str: str) -> Optional[datetime]:
    if not dl_str:
        return None
    try:
        return datetime.strptime(dl_str, "%d/%m/%Y %H:%M").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _filter_scored_pool(
    pool: List[TenderFeedItem],
    region: Optional[str],
    category: Optional[str],
    urgency: Optional[str],
    status_filter: Optional[str],
    exclude_closed: bool,
    published_within: Optional[str] = "all",
) -> List[TenderFeedItem]:
    """Applies region, category, urgency, publication recency, and status filters in-memory (<2ms) on a pre-scored pool."""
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
        region_terms = [r.strip().lower() for r in region.split(",") if r.strip() and r.strip().lower() != "all"]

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
            loc = (item.execution_location or "").lower()
            if not any(rt in loc for rt in region_terms):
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

    from src.core.redis_bus import QUEUE_FAST, bump_feed_cache_epoch, enqueue_job

    _STAGE23_CACHE = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", {})
    if isinstance(_STAGE23_CACHE, dict):
        _STAGE23_CACHE.clear()

    if not profile_name or profile_name in ("all", "special_ai_hybrid", "software_data"):
        ai_matching_agent.invalidate_diagnosis(profile_id=profile_name)
    invalidate_feed_cache(profile_name, prewarm=False)
    await bump_feed_cache_epoch(profile_name)

    targets = _all_prewarm_targets(profile_name)
    if source_type in ("bdc", "ao"):
        targets = [(p, s) for p, s in targets if s == source_type]

    async def _local_fallback(job_id: str):
        from src.workers.tasks import task_recalculate_scores
        return await task_recalculate_scores({"job_id": job_id}, profile_name=profile_name, source_type=source_type)

    job_meta = await enqueue_job(
        "task_recalculate_scores",
        profile_name=profile_name,
        source_type=source_type,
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


@router.get("/feed", response_model=List[TenderFeedItem])
async def get_tender_feed(
    response: Response,
    profile_name: str = Query("it_hardware", description="Profile configuration to score against"),
    min_score: float = Query(0.0, description="Minimum overall alignment score (0-100)"),
    search: Optional[str] = Query(None, description="Search keyword in title, reference, or line items"),
    region: Optional[str] = Query(None, description="Filter by location/region"),
    category: Optional[str] = Query(None, description="Filter by category (Fournitures, Services, etc.)"),
    urgency: Optional[str] = Query(None, description="Urgency / Deadline filter ('1d', '2d', '3d', '4d', '1w', '2w', '1m', 'urgent_24h', 'urgent_48h')"),
    published_within: Optional[str] = Query("all", description="Launch recency filter ('all', '24h', '48h', '7d')"),
    status_filter: Optional[str] = Query("all", description="Status filter: 'all', 'open' (eliminate closed), 'closed'"),
    alignment_filter: Optional[str] = Query("all", description="Filter by expert alignment: 'all', 'aligned' (confirmés alignés), 'misaligned', 'unreviewed')"),
    studio_filter: Optional[str] = Query("all", description="Filter by Antigravity Studio diagnosis: 'all', 'studied', 'pending', 'p1', 'p2', 'go', 'consider', 'nogo'"),
    exclude_closed: bool = Query(False, description="Whether to eliminate closed/expired offers"),
    sort_by: Optional[str] = Query("score_desc", description="Sort criteria (score_desc, score_asc, ai_score_desc, ai_score_asc, deadline_asc, deadline_desc, items_desc, items_asc, id_desc, id_asc)"),
    source_type: str = Query("bdc", pattern="^(bdc|ao|all)$", description="Filter by tender type: 'bdc' (default), 'ao', or 'all'"),
    role: Optional[str] = Query("admin", description="Current user role for RBAC scoping"),
    limit: int = Query(2500, ge=1, le=5000),
    offset: int = Query(0, ge=0, description="Pagination offset into the sorted feed"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
):
    """
    Returns dynamically filtered, ranked active procurement opportunities
    scored against the selected profile and scoped by user role & profile RBAC.
    """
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
            profile = load_profile(profile_name)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"Profile '{profile_name}' not found")

    scoring_engine = ScoringCascadeEngine()

    # RBAC Enforcement: Viewers only see curated high-confidence opportunities (>=75% GO),
    # unless an explicit search query is provided (user direct keyword search is mandatory)
    effective_min_score = min_score if (search and search.strip()) else (max(min_score, 75.0) if effective_role == "viewer" else min_score)

    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    search_clean = (search or "").strip().lower()
    has_search = bool(search_clean)

    base_key = (profile_name, source_type)
    cache_key = (
        ("search", profile_name, source_type, search_clean, region or "all", category or "all", urgency or "all", published_within or "all", status_filter or "all", bool(exclude_closed))
        if has_search
        else base_key
    )

    scored_items: Optional[List[TenderFeedItem]] = None
    if use_cache:
        if has_search:
            if cache_key in _FEED_SCORED_CACHE:
                ts, cached_list = _FEED_SCORED_CACHE[cache_key]
                if (_time.monotonic() - ts) < FEED_CACHE_TTL_SECONDS:
                    scored_items = list(cached_list)
        else:
            base_pool: Optional[List[TenderFeedItem]] = None
            disk_path = _safe_cache_filename(profile_name, source_type)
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
                disk_pool = _load_disk_feed_cache(profile_name, source_type)
                if disk_pool is not None:
                    _FEED_SCORED_CACHE[base_key] = (_time.monotonic(), disk_pool)
                    if disk_mtime is not None:
                        _FEED_DISK_MTIMES[base_key] = disk_mtime
                    base_pool = disk_pool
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
                )

    pw_req = (published_within or "all").strip().lower()
    fast_scoped_recency = (not has_search) and (pw_req in ("24h", "48h", "7d", "1w"))

    if scored_items is None:
        import asyncio
        # When user requests <24h/<48h/<7d and the 24h pool isn't cached yet, don't block on a full-DB prewarm lock;
        # instead run a fast SQL-scoped query on recent tenders and warm the full pool in the background.
        lock = _FEED_COMPUTE_LOCKS.setdefault(cache_key, asyncio.Lock()) if (use_cache and not fast_scoped_recency) else None
        if lock is not None:
            await lock.acquire()
        try:
            # Re-check cache after acquiring single-flight lock
            if use_cache and not has_search and base_key in _FEED_SCORED_CACHE:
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
                    )

            if scored_items is None:
                t_start_sql = _time.monotonic()
                # Build candidate selection query
                stmt = (
                    select(Tender)
                    .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                    .where(Tender.status == "active")
                )
                if source_type != "all":
                    stmt = stmt.where(Tender.source_type == source_type)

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
                            word_clauses = []
                            for w in search_words:
                                variant_ors = []
                                for variant in _expand_search_word_variants(w):
                                    w_pattern = f"%{variant}%"
                                    variant_ors.extend([
                                        Tender.title.ilike(w_pattern),
                                        Tender.reference.ilike(w_pattern),
                                        Tender.execution_location.ilike(w_pattern),
                                        Tender.buyer.has(Buyer.official_name.ilike(w_pattern)),
                                        Tender.line_items.any(
                                            or_(
                                                LineItem.designation.ilike(w_pattern),
                                                LineItem.technical_specs.ilike(w_pattern)
                                            )
                                        )
                                    ])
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
                        match_conditions = [
                            *title_conditions,
                            *prestation_conditions,
                            Tender.line_items.any(or_(*line_item_conditions)),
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

                if has_search or not use_cache:
                    if region and region != "all":
                        region_list = [r.strip() for r in region.split(",") if r.strip() and r.strip().lower() != "all"]
                        if region_list:
                            stmt = stmt.where(or_(*[Tender.execution_location.ilike(f"%{r}%") for r in region_list]))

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

                if has_search or not use_cache:
                    if is_open_only:
                        stmt = stmt.where(
                            Tender.deadline_at > now,
                            Tender.status != "annule",
                            Tender.status != "cancelled",
                            ~Tender.title.ilike("%annulation%"),
                            ~Tender.title.ilike("%annule et remplace%"),
                            ~Tender.reference.ilike("DA%")
                        )
                    elif status_filter == "closed":
                        stmt = stmt.where(Tender.deadline_at <= now)
                    elif status_filter == "cancelled":
                        stmt = stmt.where(
                            or_(
                                Tender.status.in_(["annule", "cancelled"]),
                                Tender.title.ilike("%annulation%"),
                                Tender.title.ilike("%annule et remplace%"),
                                Tender.reference.ilike("DA%")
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

                pool_limit = 5000
                stmt = stmt.order_by(Tender.deadline_at.asc()).limit(pool_limit)

                res = await session.execute(stmt)
                tenders = res.scalars().all()

                ao_ids = [t.portal_id for t in tenders if getattr(t, "source_type", "bdc") == "ao"]
                ao_details_map: Dict[int, Dict[str, Any]] = {}
                if ao_ids:
                    from src.ingestion.ao.dce_inbox import load_ao_extra_cache

                    ao_res = await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(ao_ids)))
                    for aod in ao_res.scalars().all():
                        extra = load_ao_extra_cache(int(aod.tender_id))
                        ao_details_map[int(aod.tender_id)] = {
                            "ref_consultation": aod.ref_consultation,
                            "org_acronyme": aod.org_acronyme,
                            "procedure_type": aod.procedure_type,
                            "attribution_mode": aod.attribution_mode,
                            "estimation_mad": float(aod.estimation_mad) if aod.estimation_mad is not None else None,
                            "caution_provisoire_mad": float(aod.caution_provisoire_mad) if aod.caution_provisoire_mad is not None else None,
                            "lots": aod.lots or [],
                            "visite_obligatoire": bool(aod.visite_obligatoire),
                            "visite_date": aod.visite_date,
                            "references_requises": aod.references_requises or [],
                            "dce_url": aod.dce_url,
                            "portal_detail_url": aod.portal_detail_url,
                            **extra,
                        }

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
                                    AttentionDriver(axis="X", impact="ANTIGRAVITY", label="Analyse Experte", detail=r)
                                    for r in ag_rec.why_reasons[:5]
                                ],
                                cps_findings=CPSDeterministicExtractor.extract(tender_dict),
                                source="antigravity",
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
                        if t.status in ("annule", "annulé", "cancelled") or is_cancellation_notice(t.title, t.reference):
                            decision_verdict = "ANNULÉ"
                            overall_score = 0.0
                        else:
                            overall_score = cascade_res.overall_score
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
                    scored_items.append(
                        TenderFeedItem(
                            portal_id=t.portal_id,
                            source_type=t_source,
                            reference=t.reference,
                            title=t.title,
                            buyer_name=t.buyer.official_name if t.buyer else "Acheteur Inconnu",
                            execution_location=t.execution_location or "Maroc (National)",
                            main_category=t.main_category,
                            published_at=t.published_at.strftime("%d/%m/%Y %H:%M"),
                            deadline_at=t.deadline_at.strftime("%d/%m/%Y %H:%M"),
                            status=t.status,
                            match_score=overall_score,
                            decision_verdict=decision_verdict,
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
                    ai_matching_agent._persist_ledger()

                if use_cache and not has_search and not fast_scoped_recency:
                    _FEED_SCORED_CACHE[base_key] = (_time.monotonic(), list(scored_items))
                    _save_disk_feed_cache(profile_name, source_type, scored_items)
                    scored_items = _filter_scored_pool(
                        scored_items,
                        region=region,
                        category=category,
                        urgency=urgency,
                        status_filter=status_filter,
                        exclude_closed=exclude_closed,
                        published_within=published_within,
                    )
                elif fast_scoped_recency:
                    if use_cache:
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
                    if is_open_only:
                        scored_items = [
                            item for item in scored_items
                            if item.decision_verdict not in ("CLÔTURÉ", "ANNULÉ")
                            and not is_cancellation_notice(item.title, item.reference)
                        ]
                    elif status_filter == "closed":
                        scored_items = [
                            item for item in scored_items
                            if item.decision_verdict == "CLÔTURÉ"
                        ]
                    elif status_filter == "cancelled":
                        scored_items = [
                            item for item in scored_items
                            if item.decision_verdict == "ANNULÉ" or is_cancellation_notice(item.title, item.reference)
                        ]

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

    # Sorting
    if sort_by == "ai_score_desc":
        # Top AI score first, with tie-break on rule match_score and portal_id
        feed_items.sort(key=lambda x: (get_ai_score(x), x.match_score, x.portal_id), reverse=True)
    elif sort_by == "ai_score_asc":
        feed_items.sort(key=lambda x: (get_ai_score(x), x.match_score, x.portal_id))
    elif sort_by == "score_asc":
        feed_items.sort(key=lambda x: (x.match_score, get_ai_score(x), x.portal_id))
    elif sort_by == "deadline_asc":
        feed_items.sort(key=parse_deadline_dt)
    elif sort_by == "deadline_desc":
        feed_items.sort(key=parse_deadline_dt, reverse=True)
    elif sort_by == "items_desc":
        feed_items.sort(key=lambda x: (x.line_item_count, x.match_score), reverse=True)
    elif sort_by == "items_asc":
        feed_items.sort(key=lambda x: (x.line_item_count, x.match_score))
    elif sort_by == "id_desc":
        feed_items.sort(key=lambda x: x.portal_id, reverse=True)
    elif sort_by == "id_asc":
        feed_items.sort(key=lambda x: x.portal_id)
    else:  # default "score_desc"
        feed_items.sort(key=lambda x: (x.match_score, get_ai_score(x), x.portal_id), reverse=True)

    return feed_items[offset : offset + limit]

@router.post("/reconcile-cancellations")
async def trigger_cancellation_reconciliation(
    session: AsyncSession = Depends(get_db_session)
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

@router.get("/tenders/{portal_id}", response_model=TenderDetailResponse)
async def get_tender_detail(
    portal_id: int,
    profile_name: str = Query("it_hardware", description="Profile configuration to score against"),
    authorization: Optional[str] = Header(None),
    session: AsyncSession = Depends(get_db_session)
):
    """Returns full details, specifications, line items, and real-time decision scoring for a tender"""
    if authorization:
        try:
            current_user = await get_current_user(authorization=authorization, session=session)
            if not user_can_access_profile(current_user, profile_name):
                profile_name = current_user.default_profile or profile_name
        except HTTPException:
            pass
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
            ao_info_detail = {
                "ref_consultation": ao_row.ref_consultation,
                "org_acronyme": ao_row.org_acronyme,
                "procedure_type": ao_row.procedure_type,
                "attribution_mode": ao_row.attribution_mode,
                "estimation_mad": float(ao_row.estimation_mad) if ao_row.estimation_mad is not None else None,
                "caution_provisoire_mad": float(ao_row.caution_provisoire_mad) if ao_row.caution_provisoire_mad is not None else None,
                "lots": ao_row.lots or [],
                "visite_obligatoire": bool(ao_row.visite_obligatoire),
                "visite_date": ao_row.visite_date,
                "references_requises": ao_row.references_requises or [],
                "dce_url": _normalize_ao_dce_url(ao_row.dce_url or t.attachment_url, ao_row, t.portal_id),
                "portal_detail_url": ao_row.portal_detail_url,
                **ao_extra,
            }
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

    is_all_sectors = bool(profile_name and profile_name.lower().strip() in ("all", "tous", "all_sectors", "*"))
    if is_all_sectors:
        profile = ALL_SECTORS_PROFILE
    else:
        try:
            profile = load_profile(profile_name)
        except FileNotFoundError:
            try:
                profile = load_profile("it_hardware")
            except FileNotFoundError:
                profile = load_all_profiles()[0]

    scoring_engine = ScoringCascadeEngine()
    if is_all_sectors:
        aligned_ids = set()
        misaligned_ids = set()
        all_profs = [p.profile_id for p in load_all_profiles()] + ["all"]
        for p_id in all_profs:
            aligned_ids.update(feedback_manager.get_aligned_portal_ids(p_id))
            misaligned_ids.update(feedback_manager.get_misaligned_portal_ids(p_id))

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
    else:
        cascade_res = await scoring_engine.evaluate_tender(tender_dict, profile)

    # Deep AI Diagnosis calibrated per active sector profile + feedback
    ai_diag = ai_matching_agent.get_cached_diagnosis(t.portal_id, profile_id=profile_name)
    if ai_diag is None:
        ai_diag = ai_matching_agent.diagnose_tender_dict(
            tender_dict,
            profile=None if is_all_sectors else profile,
            profile_id=profile_name,
        )

    # Enrich X/Y/Z with live Buyer Art.91 & AwardSimilarity market context when DB is available
    from src.engine.antigravity_study import antigravity_study_manager
    from src.engine.cps_extractor import CPSDeterministicExtractor
    from src.engine.opportunity_xyz import OpportunityXYZEngine, OpportunityXYZResult, AttentionDriver, fetch_market_context_for_tender

    market_ctx = await fetch_market_context_for_tender(session, t)
    ag_rec = antigravity_study_manager.get_study(t.portal_id)
    cps_findings = CPSDeterministicExtractor.extract(tender_dict)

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

    return TenderDetailResponse(
        portal_id=t.portal_id,
        source_type=t_source,
        reference=t.reference,
        title=t.title,
        buyer_name=t.buyer.official_name if t.buyer else "Acheteur Inconnu",
        execution_location=t.execution_location or "Maroc (National)",
        main_category=t.main_category,
        prestation_type=resolved_prestation,
        published_at=t.published_at.strftime("%d/%m/%Y %H:%M"),
        deadline_at=t.deadline_at.strftime("%d/%m/%Y %H:%M"),
        status=t.status,
        attachment_available=bool(t.attachment_available or has_cached_zip or (t_source == "ao" and ao_info_detail and ao_info_detail.get("dce_url"))),
        cached_zip_available=has_cached_zip,
        attachment_url=t.attachment_url,
        match_score=cascade_res.overall_score,
        decision_verdict=cascade_res.decision_recommendation,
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

@router.get("/tenders/{portal_id}/pricing")
async def get_tender_pricing_intelligence(
    portal_id: int,
    target_margin_pct: float = Query(30.0, ge=10.0, le=60.0),
    session: AsyncSession = Depends(get_db_session)
) -> Dict[str, Any]:
    """
    Returns real dual-sided pricing corridor:
    Calculates estimated hardware/labor base cost, floor price (P_floor),
    recommended bid quote, and queries real historical comparables.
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
    ao_estimation_mad = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == t.portal_id))).scalar_one_or_none()
        if ao_row and ao_row.estimation_mad is not None and float(ao_row.estimation_mad) > 0:
            ao_estimation_mad = float(ao_row.estimation_mad)

    # Estimate hardware/services base cost
    item_count = len(t.line_items) if t.line_items else 1
    if ao_estimation_mad is not None:
        # Anchor base cost to official AO estimation (assuming ~30% target margin & 20% TVA)
        base_cost_ht = round((ao_estimation_mad / 1.20) / 1.30, 2)
        logistics_cost = 0.0
    else:
        # Average base cost estimation based on designation keywords
        title_lower = t.title.lower()
        if any(k in title_lower for k in ["camera", "video", "surveillance", "nvr"]):
            unit_cost = 4500.0
        elif any(k in title_lower for k in ["logiciel", "application", "site", "donnee"]):
            unit_cost = 8000.0
        else:
            unit_cost = 3500.0

        total_qty = sum(float(i.quantity) for i in t.line_items) if t.line_items else 1.0
        base_cost_ht = max(15000.0, min(350000.0, total_qty * unit_cost))
        logistics_cost = 2500.0

    # Dual-sided pricing calculation
    floor_price_ttc = PricingHelper.calculate_floor_price(
        estimated_hardware_cost_ht=base_cost_ht,
        target_margin_percent=0.0, # Break-even floor
        logistics_cost_mad=logistics_cost,
        tva_rate=20.0
    )

    recommended_bid_ttc = PricingHelper.calculate_floor_price(
        estimated_hardware_cost_ht=base_cost_ht,
        target_margin_percent=target_margin_pct,
        logistics_cost_mad=logistics_cost,
        tva_rate=20.0
    )

    gross_margin_mad = recommended_bid_ttc - floor_price_ttc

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

    statutory_cap = None if t_source == "ao" else 500000.0
    return {
        "portal_id": t.portal_id,
        "source_type": t_source,
        "reference": t.reference,
        "line_item_count": item_count,
        "estimation_mad": ao_estimation_mad,
        "base_cost_ht": round(base_cost_ht, 2),
        "floor_price_ttc": round(floor_price_ttc, 2),
        "recommended_bid_ttc": round(recommended_bid_ttc, 2),
        "gross_margin_mad": round(gross_margin_mad, 2),
        "target_margin_pct": target_margin_pct,
        "statutory_cap_mad": statutory_cap, # Decree 2-22-431 Art. 91 (BDC only)
        "is_within_statutory_cap": True if t_source == "ao" else (recommended_bid_ttc <= 500000.0),
        "historical_comparables": comparables
    }

_SIMILAR_AWARDS_CACHE: Dict[tuple, Tuple[float, Dict[str, Any]]] = {}


@router.get("/tenders/{portal_id}/similar-awards")
async def get_tender_similar_awards(
    portal_id: int,
    min_similarity: float = Query(20.0, ge=5.0, le=90.0),
    limit: int = Query(12, ge=1, le=30),
    session: AsyncSession = Depends(get_db_session)
) -> Dict[str, Any]:
    """
    Measures similarity against historical closed & awarded notices (`awards`)
    to provide empirical price estimation corridors (P25, Median, Weighted Avg, P75)
    and recurring winning competitors for this type of consultation.
    """
    use_cache = not os.environ.get("PYTEST_CURRENT_TEST")
    cache_key = (portal_id, round(min_similarity, 1), limit)
    if use_cache and cache_key in _SIMILAR_AWARDS_CACHE:
        ts, cached_val = _SIMILAR_AWARDS_CACHE[cache_key]
        if (_time.monotonic() - ts) < 300.0:
            return cached_val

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
    return sim_res

@router.get("/tenders/{portal_id}/export-bordereau")
async def export_bordereau_csv(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Exports official Moroccan public procurement Bordereau des Prix (BOM)
    as an Excel-compatible CSV file (utf-8-sig).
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

    output = io.StringIO()
    writer = csv.writer(output, delimiter=';', quoting=csv.QUOTE_MINIMAL)

    # Header metadata matching Moroccan TGR administrative standards
    t_source = getattr(t, "source_type", "bdc") or "bdc"
    doc_prefix = "APPEL D'OFFRES N°" if t_source == "ao" else "CONSULTATION BDC N°"
    buyer_name = t.buyer.official_name if t.buyer else "Organisme Public"
    writer.writerow(["ROYAUME DU MAROC"])
    writer.writerow([f"ACHETEUR PUBLIC : {buyer_name}"])
    writer.writerow([f"{doc_prefix} : {t.reference} (ID Portail : #{t.portal_id})"])
    writer.writerow([f"OBJET : {t.title}"])
    writer.writerow([f"DATE LIMITE DE DÉPÔT : {t.deadline_at.strftime('%d/%m/%Y %H:%M')}"])
    writer.writerow([])
    writer.writerow(["BORDEREAU DES PRIX - DÉTAIL ESTIMATIF"])
    writer.writerow([
        "N° Article", 
        "Désignation des Prestations", 
        "Spécifications Techniques", 
        "Unité", 
        "Quantité", 
        "Prix Unitaire HT (DH)", 
        "Taux TVA (%)", 
        "Total HT (DH)", 
        "Total TTC (DH)"
    ])

    for item in t.line_items:
        qty = float(item.quantity)
        tva = float(item.tva_rate or 20.0)
        writer.writerow([
            f"#{item.item_order}",
            item.designation,
            item.technical_specs or "Conforme aux prescriptions techniques",
            item.unit,
            f"{qty:.2f}".replace('.', ','),
            "", # To be filled by estimator
            f"{tva:.0f}%",
            "",
            ""
        ])

    csv_content = "\ufeff" + output.getvalue() # Add UTF-8 BOM for Microsoft Excel
    file_tag = "AO" if t_source == "ao" else "BDC"
    filename = f"Bordereau_{file_tag}_{t.portal_id}_{t.reference.replace('/', '-')}.csv"

    return Response(
        content=csv_content.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )

def _normalize_ao_dce_url(raw_url: Optional[str], ao_obj: Optional[AoDetail], pid: int) -> Optional[str]:
    """Normalizes Atexo DCE URLs (which often omit the leading slash) or constructs one from refConsultation."""
    if raw_url and str(raw_url).strip():
        u = str(raw_url).strip()
        if u.startswith("http"):
            return u
        if u.startswith("/"):
            return f"https://www.marchespublics.gov.ma{u}"
        return f"https://www.marchespublics.gov.ma/{u.lstrip('./')}"
    if ao_obj:
        ref_c = ao_obj.ref_consultation or (pid - 10_000_000_000 if pid > 10_000_000_000 else pid)
        org_a = ao_obj.org_acronyme or ""
        return (
            f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce"
            f"&refConsultation={ref_c}&orgAcronyme={org_a}"
        )
    return None


def _build_attachment_files_payload(cache_file: Path, portal_id: int, portal_direct_url: Optional[str]) -> Dict[str, Any]:
    """Inspects a cached consultation ZIP archive and returns Folder Discovery metadata for browser/Office viewing."""
    BROWSER_RENDERABLE_EXTS = {".pdf", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".html", ".htm"}
    files_list = []
    folder_names = set()
    try:
        with zipfile.ZipFile(cache_file, 'r') as zf:
            for member in zf.namelist():
                info = zf.getinfo(member)
                if info.is_dir() or member.startswith("__MACOSX") or member.endswith(".DS_Store"):
                    continue
                base_name = member.split('/')[-1]
                folder = '/'.join(member.split('/')[:-1]) if '/' in member else ""
                if folder:
                    folder_names.add(folder)
                ext = base_name.split('.')[-1].lower() if '.' in base_name else ""
                dot_ext = f".{ext}"
                is_cps = any(k in base_name.lower() for k in ["cps", "cahier", "prescriptions", "specifications", "reglement", "rc", "bpde"])
                is_browser = dot_ext in BROWSER_RENDERABLE_EXTS

                if dot_ext == ".pdf":
                    target_app, action_label, action_type, icon = "Navigateur (PDF)", "Ouvrir directement le PDF", "browser", "📄"
                elif dot_ext in (".docx", ".doc"):
                    target_app, action_label, action_type, icon = "Microsoft Word", "Ouvrir dans Microsoft Word", "word", "📝"
                elif dot_ext in (".xlsx", ".xls"):
                    target_app, action_label, action_type, icon = "Microsoft Excel", "Ouvrir dans Microsoft Excel", "excel", "📊"
                elif dot_ext in (".png", ".jpg", ".jpeg", ".svg", ".webp"):
                    target_app, action_label, action_type, icon = "Navigateur (Image)", "Afficher l'image", "browser", "🖼️"
                elif dot_ext == ".txt":
                    target_app, action_label, action_type, icon = "Navigateur (Texte)", "Lire directement", "browser", "📋"
                else:
                    target_app, action_label, action_type, icon = "Application associée", "Télécharger / Ouvrir", "generic", "📎"

                click_url = f"/api/tenders/{portal_id}/attachment/file?path={quote(member)}&inline={'true' if is_browser else 'false'}"
                files_list.append({
                    "filename": base_name,
                    "raw_path": member,
                    "folder": folder,
                    "extension": ext,
                    "size_bytes": info.file_size,
                    "size_formatted": f"{round(info.file_size / 1024, 1)} Ko" if info.file_size < 1048576 else f"{round(info.file_size / (1024 * 1024), 2)} Mo",
                    "is_cps": is_cps,
                    "is_browser_renderable": is_browser,
                    "target_app": target_app,
                    "action_label": action_label,
                    "action_type": action_type,
                    "icon": icon,
                    "click_url": click_url,
                    "direct_url": f"/api/tenders/{portal_id}/attachment/file?path={quote(member)}&inline=true",
                    "download_url": f"/api/tenders/{portal_id}/attachment/file?path={quote(member)}&inline=false",
                    "preview_url": f"/api/tenders/{portal_id}/attachment/text-preview?path={quote(member)}"
                })
    except Exception as e:
        logger.error(f"Error reading archive {cache_file}: {e}")

    return {
        "portal_id": portal_id,
        "available": True,
        "archive_size": cache_file.stat().st_size,
        "archive_size_formatted": f"{round(cache_file.stat().st_size / 1024, 1)} Ko" if cache_file.stat().st_size < 1048576 else f"{round(cache_file.stat().st_size / (1024 * 1024), 2)} Mo",
        "archive_download_url": f"/api/tenders/{portal_id}/attachment/download",
        "portal_direct_url": portal_direct_url,
        "folders": sorted(list(folder_names)),
        "file_count": len(files_list),
        "files": files_list
    }


@router.get("/tenders/{portal_id}/attachment/download")
async def download_tender_attachment(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Direct 1-click download of the complete consultation archive (.ZIP containing CPS, Bordereau, etc.).
    For BDC, proxies and caches from TGR. For AO, streams the cached/imported DCE ZIP if present,
    or redirects directly to the official Atexo DCE download page.
    """
    stmt = select(Tender).where(Tender.portal_id == portal_id)
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    # 1. Return from disk cache (or auto-matched DCE inbox) if present
    if t_source == "ao" and (not cache_file.exists() or cache_file.stat().st_size == 0):
        from src.ingestion.ao.dce_inbox import scan_and_match_dce_for_tender

        ao_row_dl = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        matched_zip = scan_and_match_dce_for_tender(
            portal_id=portal_id,
            ref_consultation=ao_row_dl.ref_consultation if ao_row_dl else None,
            reference=t.reference,
        )
        if matched_zip and not t.attachment_available:
            t.attachment_available = True
            await session.commit()

    if cache_file.exists() and cache_file.stat().st_size > 0:
        zip_bytes = cache_file.read_bytes()
    elif t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        dce_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
        if dce_url:
            return RedirectResponse(url=dce_url)
        raise HTTPException(
            status_code=404,
            detail="Aucun lien DCE n'a été publié pour cet Appel d'Offres sur le portail Atexo."
        )
    else:
        # 2. BDC: Check if attachment_url is known; if not, discover it live via DetailSpider
        attachment_url = t.attachment_url
        if not attachment_url:
            client = PortalHttpClient()
            try:
                spider = DetailSpider(client)
                _, detail_data = await spider.fetch_detail(portal_id)
                attachment_url = detail_data.get("attachment_url")
                if attachment_url:
                    t.attachment_available = True
                    t.attachment_url = attachment_url
                    await session.commit()
            except Exception as e:
                logger.warning(f"Failed to auto-discover attachment URL for tender #{portal_id}: {e}")
            finally:
                await client.close()

        if not attachment_url:
            raise HTTPException(
                status_code=404,
                detail="Aucune pièce jointe (CPS / Avis) n'a été déposée par l'acheteur public pour cette consultation."
            )

        # 3. Stream binary directly through PortalHttpClient with active WAF session
        client = PortalHttpClient()
        try:
            zip_bytes = await client.download_binary(attachment_url)
            cache_file.write_bytes(zip_bytes)
        except Exception as e:
            logger.error(f"Error downloading attachment for tender #{portal_id} from portal: {e}")
            raise HTTPException(
                status_code=502,
                detail=f"Échec de téléchargement du dossier depuis le portail TGR: {e}"
            )
        finally:
            await client.close()

    clean_ref = t.reference.replace('/', '-').replace(' ', '_')
    prefix = "Dossier_DCE_AO" if t_source == "ao" else "Dossier_CPS_BDC"
    filename = f"{prefix}_{portal_id}_{clean_ref}.zip"

    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


_OCR_PREWARM_TASKS: Dict[int, Any] = {}


def _archive_pdfs_already_cached(cache_file: Path) -> bool:
    """Returns True if every PDF inside cache_file already has a disk text/OCR cache entry."""
    from src.scraper.attachment_worker import AttachmentWorker

    worker = AttachmentWorker()
    try:
        has_pdf = False
        with zipfile.ZipFile(cache_file, "r") as zf:
            for member in zf.namelist():
                if member.startswith("__MACOSX") or member.endswith(".DS_Store") or member.endswith("/"):
                    continue
                if member.lower().endswith(".pdf"):
                    has_pdf = True
                    if worker._read_pdf_cache(zf.read(member), member) is None:
                        return False
        return has_pdf
    except Exception:
        return False


def schedule_background_attachment_extraction(portal_id: int, cache_file: Path) -> None:
    """Kicks off single-flight background PDF/OCR extraction only if any PDF is not yet cached."""
    import asyncio

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if not cache_file.exists() or cache_file.stat().st_size == 0:
        return

    existing = _OCR_PREWARM_TASKS.get(portal_id)
    if existing is not None and not existing.done():
        return
    if _archive_pdfs_already_cached(cache_file):
        return

    async def _run_prewarm():
        try:
            def _extract_sync():
                worker = AttachmentWorker()
                worker.extract_from_zip_bytes(cache_file.read_bytes(), archive_name=cache_file.name)

            await asyncio.to_thread(_extract_sync)
        except Exception as err:
            logger.debug(f"Background OCR pre-warm skipped for #{portal_id}: {err}")
        finally:
            if _OCR_PREWARM_TASKS.get(portal_id) is task:
                _OCR_PREWARM_TASKS.pop(portal_id, None)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_run_prewarm())
        _OCR_PREWARM_TASKS[portal_id] = task
    except RuntimeError:
        pass


async def await_background_attachment_extraction(portal_id: int, timeout: float = 45.0) -> None:
    """Waits for any active background OCR pre-warm task on portal_id before reading/generating prompts."""
    import asyncio

    in_flight = _OCR_PREWARM_TASKS.get(portal_id)
    if in_flight is not None and not in_flight.done():
        try:
            await asyncio.wait_for(asyncio.shield(in_flight), timeout=timeout)
        except Exception as err:
            logger.debug(f"Waiting for background OCR on #{portal_id} ended early: {err}")


@router.get("/tenders/{portal_id}/attachment/ocr-status")
async def get_tender_ocr_status(portal_id: int) -> Dict[str, Any]:
    """Reports live background OCR/text-extraction readiness for a tender's cached .zip archive."""
    from src.scraper.attachment_worker import HAS_TESSERACT, AttachmentWorker

    cache_file = Path("data/attachments") / f"tender_{portal_id}.zip"
    if not cache_file.exists() or cache_file.stat().st_size == 0:
        return {
            "portal_id": portal_id,
            "status": "no_archive",
            "has_zip": False,
            "files_total": 0,
            "files_ready": 0,
            "chars_extracted": 0,
            "ocr_applied": False,
            "ocr_available": HAS_TESSERACT,
        }

    in_flight = _OCR_PREWARM_TASKS.get(portal_id)
    running = in_flight is not None and not in_flight.done()

    files_total = 0
    files_ready = 0
    chars_extracted = 0
    ocr_applied = False
    is_scanned = False

    worker = AttachmentWorker()
    try:
        with zipfile.ZipFile(cache_file, "r") as zf:
            for member in zf.namelist():
                if member.startswith("__MACOSX") or member.endswith(".DS_Store") or member.endswith("/"):
                    continue
                lower = member.lower()
                if not lower.endswith((".pdf", ".docx", ".doc", ".txt", ".csv", ".json")):
                    continue
                files_total += 1
                if lower.endswith(".pdf"):
                    cached = worker._read_pdf_cache(zf.read(member), member)
                    if cached is not None and (cached.text or "").strip():
                        files_ready += 1
                        chars_extracted += len(cached.text.strip())
                        ocr_applied = ocr_applied or cached.ocr_applied
                        is_scanned = is_scanned or cached.is_scanned
                else:
                    files_ready += 1
    except Exception as err:
        logger.debug(f"OCR status inspection error for #{portal_id}: {err}")

    if running:
        status = "running"
    elif files_total == 0:
        status = "empty"
    elif files_ready >= files_total:
        status = "ready"
    elif not HAS_TESSERACT:
        status = "needs_ocr_unavailable"
    else:
        schedule_background_attachment_extraction(portal_id, cache_file)
        status = "running"

    return {
        "portal_id": portal_id,
        "status": status,
        "has_zip": True,
        "files_total": files_total,
        "files_ready": files_ready,
        "chars_extracted": chars_extracted,
        "ocr_applied": ocr_applied,
        "is_scanned": is_scanned,
        "ocr_available": HAS_TESSERACT,
    }


@router.post("/tenders/{portal_id}/attachment/upload")
async def upload_tender_attachment_archive(
    portal_id: int,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Imports a consultation archive (.ZIP, e.g. AO DCE downloaded from Atexo) into local cache,
    enabling full Folder Discovery, inline PDF/image visualization, and OCR text preview just like Avis.
    """
    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    raw_bytes = await file.read()
    if not raw_bytes or not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        raise HTTPException(status_code=400, detail="Le fichier importé doit être une archive .ZIP valide (DCE).")

    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"
    cache_file.write_bytes(raw_bytes)

    t.attachment_available = True
    await session.commit()

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    portal_direct_url = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
    elif t.attachment_url:
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}"

    schedule_background_attachment_extraction(portal_id, cache_file)
    return _build_attachment_files_payload(cache_file, portal_id, portal_direct_url)


@router.get("/tenders/{portal_id}/attachment/download-status")
async def get_ao_dce_download_status(
    portal_id: int,
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
) -> Dict[str, Any]:
    """Returns live step-by-step progress of an active or recent Playwright AO DCE download."""
    from src.ingestion.ao.dce_downloader import get_download_progress

    return get_download_progress(portal_id)


@router.post("/tenders/{portal_id}/attachment/auto-download")
async def auto_download_ao_dce(
    portal_id: int,
    interactive: bool = Query(False, description="Open visible Playwright browser for manual verification fallback"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    One-click Playwright persistent-context DCE downloader for Appels d'Offres.
    Uses saved real company profile (no hardcoded PII, no anti-bot evasion).
    """
    from src.ingestion.ao.dce_downloader import download_ao_dce_with_playwright

    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
    dce_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
    if not dce_url:
        return {
            "portal_id": portal_id,
            "available": False,
            "download_status": "error",
            "message": "Aucun lien DCE Atexo trouvé pour cet Appel d'Offres.",
            "files": [],
        }

    result = await download_ao_dce_with_playwright(
        portal_id=portal_id,
        dce_url=dce_url,
        interactive_fallback=interactive,
    )
    if result.status in ("downloaded", "already_cached") and result.file_path:
        cache_file = Path(result.file_path)
        if not t.attachment_available:
            t.attachment_available = True
            await session.commit()
        payload = _build_attachment_files_payload(cache_file, portal_id, dce_url)
        payload["download_status"] = result.status
        payload["sha256"] = result.sha256
        payload["size_bytes"] = result.size_bytes
        return payload

    return {
        "portal_id": portal_id,
        "available": False,
        "is_ao_dce": True,
        "dce_url": dce_url,
        "download_status": result.status,
        "message": result.error_message or "Téléchargement DCE impossible automatiquement.",
        "files": [],
    }


@router.post("/tenders/{portal_id}/attachment/fetch-server")
async def fetch_single_tender_attachment_on_server(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Loads a specific consultation's .ZIP archive onto the server:
    - For BDC: downloads directly from TGR into data/attachments/tender_{portal_id}.zip.
    - For AO: checks data/dce_inbox/ (and DCE_INBOX_DIR) to bind a matching DCE .zip if present.
    Returns the Folder Discovery payload so the UI displays PDFs/Word/Excel immediately.
    """
    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    portal_direct_url = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
        if not cache_file.exists() or cache_file.stat().st_size == 0:
            from src.ingestion.ao.dce_inbox import scan_and_match_dce_for_tender
            from src.ingestion.ao.spider import AO_PORTAL_ID_OFFSET
            ref_c = (
                ao_row.ref_consultation
                if ao_row and ao_row.ref_consultation
                else (portal_id - AO_PORTAL_ID_OFFSET if portal_id > AO_PORTAL_ID_OFFSET else portal_id)
            )
            matched = scan_and_match_dce_for_tender(portal_id=portal_id, ref_consultation=ref_c, reference=t.reference)
            if not matched:
                return {
                    "portal_id": portal_id,
                    "available": False,
                    "is_ao_dce": True,
                    "dce_url": portal_direct_url,
                    "message": "Aucun .zip correspondant trouvé dans data/dce_inbox/ (Atexo bloque le téléchargement robotisé via HTTP 433). Téléchargez le DCE via Atexo ou déposez le .zip ici.",
                    "files": [],
                }
        t.attachment_available = True
        await session.commit()
    else:
        if not cache_file.exists() or cache_file.stat().st_size == 0:
            attachment_url = t.attachment_url
            client = PortalHttpClient()
            try:
                if not attachment_url:
                    spider = DetailSpider(client)
                    _, detail_data = await spider.fetch_detail(portal_id)
                    attachment_url = detail_data.get("attachment_url")
                    if attachment_url:
                        t.attachment_url = attachment_url
                if not attachment_url:
                    raise HTTPException(status_code=404, detail="Aucune pièce jointe disponible sur TGR pour cet avis.")
                zip_bytes = await client.download_binary(attachment_url)
                if not zip_bytes or not zipfile.is_zipfile(io.BytesIO(zip_bytes)):
                    raise HTTPException(status_code=502, detail="Le fichier reçu depuis TGR n'est pas une archive ZIP valide.")
                cache_file.write_bytes(zip_bytes)
                t.attachment_available = True
                await session.commit()
            finally:
                await client.close()
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}" if t.attachment_url else None

    schedule_background_attachment_extraction(portal_id, cache_file)
    return _build_attachment_files_payload(cache_file, portal_id, portal_direct_url)


@router.get("/tenders/{portal_id}/attachment/files")
async def get_tender_attachment_files(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session)
) -> Dict[str, Any]:
    """
    Inspects the consultation archive and lists all documents (CPS PDF, Bordereau, RC, Avis).
    Works identically for BDC and cached/imported AO DCE archives.
    """
    stmt = select(Tender).where(Tender.portal_id == portal_id)
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    portal_direct_url = None
    ao_row = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
        if not cache_file.exists() or cache_file.stat().st_size == 0:
            from src.ingestion.ao.dce_inbox import scan_and_match_dce_for_tender

            matched_zip = scan_and_match_dce_for_tender(
                portal_id=portal_id,
                ref_consultation=ao_row.ref_consultation if ao_row else None,
                reference=t.reference,
            )
            if matched_zip and not t.attachment_available:
                t.attachment_available = True
                await session.commit()
    elif t.attachment_url:
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}"

    if not cache_file.exists() or cache_file.stat().st_size == 0:
        if t_source == "ao":
            return {
                "portal_id": portal_id,
                "available": False,
                "is_ao_dce": True,
                "dce_url": portal_direct_url,
                "message": "Atexo protège le téléchargement automatisé du DCE (HTTP 433). Téléchargez le DCE .ZIP depuis Atexo ou déposez-le dans data/dce_inbox/ (ou glissez-le ici) pour activer la visualisation directe.",
                "files": []
            }
        if not t.attachment_url and not t.attachment_available:
            return {
                "portal_id": portal_id,
                "available": False,
                "message": "Aucune pièce jointe disponible pour cette consultation.",
                "files": []
            }
        # Pre-fetch and cache BDC archive (bounded to 12s so portal WAF never causes 524)
        import asyncio
        client = PortalHttpClient()
        try:
            async def _fetch_bdc_archive():
                attachment_url = t.attachment_url
                if not attachment_url:
                    spider = DetailSpider(client)
                    _, detail_data = await spider.fetch_detail(portal_id)
                    attachment_url = detail_data.get("attachment_url")
                    if attachment_url:
                        t.attachment_available = True
                        t.attachment_url = attachment_url
                        await session.commit()
                if attachment_url:
                    zip_bytes = await client.download_binary(attachment_url)
                    cache_file.write_bytes(zip_bytes)

            await asyncio.wait_for(_fetch_bdc_archive(), timeout=12.0)
        except Exception as e:
            logger.warning(f"Could not fetch attachment archive for #{portal_id}: {e}")
            return {
                "portal_id": portal_id,
                "available": False,
                "message": f"Dossier non téléchargeable: {e}",
                "files": []
            }
        finally:
            await client.close()

    if not cache_file.exists() or cache_file.stat().st_size == 0:
        return {
            "portal_id": portal_id,
            "available": False,
            "message": "Archive vide ou introuvable.",
            "files": []
        }

    schedule_background_attachment_extraction(portal_id, cache_file)
    return _build_attachment_files_payload(cache_file, portal_id, portal_direct_url)

@router.get("/tenders/{portal_id}/attachment/file")
async def stream_tender_attachment_single_file(
    portal_id: int,
    path: str = Query(..., description="Internal path of the document inside the ZIP archive"),
    inline: bool = Query(True, description="Whether to view file in browser (inline) or download as attachment"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Extracts and streams a single file (e.g. CPS PDF, Word docx) directly from the archive.
    - PDF / TXT / Images: served inline for instant 1-click opening in browser tabs.
    - Word / Excel / Office: served with native application MIME types so clicking triggers Microsoft Word/Excel desktop application.
    """
    cache_dir = Path("data/attachments")
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    # If not cached, trigger archive download first
    if not cache_file.exists():
        await download_tender_attachment(portal_id=portal_id, session=session)

    if not cache_file.exists():
        raise HTTPException(status_code=404, detail="Archive de consultation introuvable.")

    try:
        with zipfile.ZipFile(cache_file, 'r') as zf:
            matching_names = [n for n in zf.namelist() if n == path or n.endswith(path) or path.endswith(n)]
            if not matching_names:
                raise HTTPException(status_code=404, detail=f"Fichier '{path}' introuvable dans l'archive.")
            target_name = matching_names[0]
            file_bytes = zf.read(target_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Fichier '{path}' introuvable.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur d'extraction du document: {e}")

    filename = path.split('/')[-1]
    ext = ('.' + filename.split('.')[-1].lower()) if '.' in filename else ""
    
    OFFICE_MIMES = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc": "application/msword",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".ppt": "application/vnd.ms-powerpoint",
        ".txt": "text/plain; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".svg": "image/svg+xml",
    }
    BROWSER_RENDERABLE_EXTS = {".pdf", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".html", ".htm"}

    mime_type = OFFICE_MIMES.get(ext)
    if not mime_type:
        mime_type, _ = mimetypes.guess_type(filename)
        mime_type = mime_type or "application/octet-stream"

    # For browser-renderable files, respect inline parameter.
    # For Word/Excel, force attachment so browser hands off to Microsoft Word/Excel!
    if inline and ext in BROWSER_RENDERABLE_EXTS:
        disposition_type = "inline"
    else:
        disposition_type = "attachment"

    return Response(
        content=file_bytes,
        media_type=mime_type,
        headers={"Content-Disposition": f'{disposition_type}; filename="{filename}"'}
    )

@router.get("/tenders/{portal_id}/attachment/text-preview")
async def get_attachment_document_text_preview(
    portal_id: int,
    path: str = Query(..., description="Document path inside the ZIP archive"),
    session: AsyncSession = Depends(get_db_session)
) -> Dict[str, Any]:
    """
    Extracts text and tabular specifications from documents (.docx, .doc, .pdf, .txt)
    allowing instant browser preview without requiring Microsoft Word or desktop applications.
    """
    cache_dir = Path("data/attachments")
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    if not cache_file.exists():
        await download_tender_attachment(portal_id=portal_id, session=session)

    if not cache_file.exists():
        raise HTTPException(status_code=404, detail="Archive introuvable.")

    try:
        with zipfile.ZipFile(cache_file, 'r') as zf:
            matching_names = [n for n in zf.namelist() if n == path or n.endswith(path) or path.endswith(n)]
            if not matching_names:
                raise HTTPException(status_code=404, detail=f"Fichier '{path}' introuvable dans l'archive.")
            target_name = matching_names[0]
            file_bytes = zf.read(target_name)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur d'extraction: {e}")

    filename = path.split('/')[-1]
    ext = filename.split('.')[-1].lower() if '.' in filename else ""

    import asyncio
    in_flight = _OCR_PREWARM_TASKS.get(portal_id)
    if in_flight is not None and not in_flight.done():
        try:
            await asyncio.wait_for(asyncio.shield(in_flight), timeout=45.0)
        except Exception:
            pass

    def _extract_single():
        worker = AttachmentWorker()
        if ext == "pdf":
            return worker._extract_pdf(file_bytes, filename)
        if ext == "docx":
            return worker._extract_docx(file_bytes, filename)
        if ext == "doc":
            return worker._extract_doc(file_bytes, filename)
        if ext in ("txt", "json", "csv"):
            text = file_bytes.decode('utf-8', errors='ignore')
            from src.scraper.attachment_worker import ExtractedFile
            return ExtractedFile(filename=filename, extension=ext, text=text)
        return None

    ef = await asyncio.to_thread(_extract_single)
    if ef is None:
        raise HTTPException(status_code=400, detail=f"Format .{ext} non prévisualisable en mode texte.")

    return {
        "portal_id": portal_id,
        "filename": filename,
        "extension": ext,
        "is_scanned": ef.is_scanned,
        "ocr_applied": ef.ocr_applied,
        "text": ef.text[:35000], # Up to 35k chars for instant reading
        "text_length": len(ef.text),
        "tables": ef.tables[:15] if ef.tables else []
    }

@router.get("/pipeline")
async def get_team_pipeline(
    action: Optional[str] = Query(None, description="Filter by stage: shortlisted, in_preparation, bidded, won, lost, rejected"),
    session: AsyncSession = Depends(get_db_session)
) -> List[Dict[str, Any]]:
    """
    Returns all opportunities tracked by the team in the procurement pipeline
    (Mes Dossiers: Retenus, En cours de chiffrage, Soumis, Gagnés).
    """
    return await pipeline_manager.get_pipeline_items(session=session, action_filter=action)

@router.post("/actions", response_model=UserActionResponse)
async def record_user_action(
    req: UserActionRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Records or updates a tender's stage in the team pipeline
    (shortlist, in_preparation, bidded, won, lost, rejected).
    """
    entry = await pipeline_manager.record_action(
        portal_id=req.tender_id,
        action=req.action,
        user_notes=req.user_notes,
        bid_amount_mad=req.bid_amount_mad,
        profile_id=req.profile_id,
        session=session,
        tender_metadata=req.tender_metadata
    )
    return UserActionResponse(
        success=True,
        action_id=entry["action_id"],
        action=entry["action"],
        tender_id=entry["portal_id"],
        message=f"Dossier #{req.tender_id} mis à jour : {req.action}"
    )

@router.delete("/pipeline/{portal_id}")
async def remove_from_pipeline(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Removes a tender from the pipeline tracking"""
    await pipeline_manager.remove_item(portal_id, session=session)
    return {"success": True, "message": f"Dossier #{portal_id} retiré du suivi."}

@router.post("/feed/feedback", response_model=AlignmentFeedbackResponse)
async def submit_alignment_feedback(
    req: AlignmentFeedbackRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Records domain expert alignment feedback on whether an avis fits a business sector/profile.
    - Boosts verified tenders (+15% score, floor 88% GO)
    - Demotes false positive misalignments (caps at 20%, NO-GO)
    - Automatically mines vocabulary to train the active learning model for future searches
    """
    stmt = (
        select(Tender)
        .options(selectinload(Tender.line_items), selectinload(Tender.buyer))
        .where(Tender.portal_id == req.portal_id)
    )
    res = await session.execute(stmt)
    tender = res.scalar_one_or_none()

    title = tender.title if tender else ""
    line_items_text = " ".join(item.designation for item in tender.line_items) if tender else ""

    feedback_entry = feedback_manager.record_feedback(
        portal_id=req.portal_id,
        profile_name=req.profile_name,
        is_aligned=req.is_aligned,
        user_notes=req.user_notes,
        tender_title=title,
        line_items_text=line_items_text
    )

    # Invalidate scoring & AI caches so the new score recalculates with the feedback
    ai_matching_agent.invalidate_diagnosis(portal_id=req.portal_id, profile_id=req.profile_name)
    ai_matching_agent._persist_ledger()
    invalidate_tender_cache(req.portal_id, req.profile_name)
    invalidate_feed_cache(req.profile_name)

    is_all_sectors = bool(req.profile_name and req.profile_name.lower().strip() in ("all", "tous", "all_sectors", "*"))
    if is_all_sectors:
        profile = ALL_SECTORS_PROFILE
    else:
        try:
            profile = load_profile(req.profile_name)
        except FileNotFoundError:
            profile = load_all_profiles()[0]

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

    stats = feedback_manager.get_profile_stats(req.profile_name)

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
    profile_name: str = Query(..., description="Profile name to reset feedback for")
):
    """Resets human feedback for a tender back to neutral AI evaluation"""
    success = feedback_manager.delete_feedback(portal_id, profile_name)
    ai_matching_agent.invalidate_diagnosis(portal_id=portal_id, profile_id=profile_name)
    ai_matching_agent._persist_ledger()
    invalidate_tender_cache(portal_id, profile_name)
    invalidate_feed_cache(profile_name)
    return {"success": success, "portal_id": portal_id, "profile_name": profile_name}

@router.get("/feed/feedback/stats")
async def get_feedback_learning_stats(
    profile_name: str = Query("it_hardware", description="Profile name")
):
    """Returns RLHF alignment statistics and learned vocabulary for the profile"""
    return feedback_manager.get_profile_stats(profile_name)
