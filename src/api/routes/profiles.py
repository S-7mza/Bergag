import logging
import re
from datetime import datetime
from typing import Any, Dict, List
from fastapi import APIRouter, Depends, HTTPException

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.engine.scoring_cascade import ScoringCascadeEngine
from src.profiles.loader import DEFAULT_SECTOR_ICONS, delete_profile, load_all_profiles, load_profile, save_profile
from src.profiles.schema import CatalogItem, CompanyProfileSchema, MacroFilters, NegativeConstraints, ScoringWeights

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["Sector Profiles"])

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
        from src.api.routes.feed import invalidate_feed_cache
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

