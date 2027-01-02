import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_platform_admin, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.engine.scoring_cascade import ScoringCascadeEngine
from src.profiles.loader import (
    DEFAULT_SECTOR_ICONS,
    PROFILES_DIR,
    delete_profile,
    load_all_profiles,
    load_profile,
    save_profile,
    set_profile_active,
)
from src.profiles.schema import CompanyProfileSchema, MacroFilters, NegativeConstraints, ScoringWeights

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
        minimum_deadline_hours=0,
    ),
    catalog=[],
    negative_constraints=NegativeConstraints(keywords=[], disallowed_buyer_types=[]),
    scoring_weights=ScoringWeights(
        line_item_coverage=0.25,
        semantic_similarity=0.25,
        feasibility_proximity=0.25,
        commercial_attractiveness=0.25,
    ),
)

_DEFAULT_MACRO_FILTERS: Dict[str, Any] = {
    "categories": ["Fournitures", "Services", "Travaux"],
    "prestation_types": [],
    "geographic_coverage": {"mode": "national", "preferred_regions": ["Casablanca-Settat", "Rabat-Salé-Kénitra"], "max_travel_distance_km": 600},
    "financial_bands": {"min_amount_mad": 5000.0, "max_amount_mad": 500000.0},
    "minimum_deadline_hours": 24,
}
_DEFAULT_SCORING_WEIGHTS: Dict[str, Any] = {
    "line_item_coverage": 0.45,
    "semantic_similarity": 0.30,
    "feasibility_proximity": 0.15,
    "commercial_attractiveness": 0.10,
    "ai_engine_weight": 0.35,
    "cascade_weight": 0.65,
}
_DEFAULT_PRICING: Dict[str, Any] = {
    "default_margin_pct": 25.0,
    "min_margin_pct": 10.0,
    "max_margin_pct": 55.0,
    "default_logistics_mad": 1500.0,
    "default_tva_rate": 20.0,
    "default_base_cost_ht": 25000.0,
}


def _sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_]", "_", (raw or "").strip().lower()).strip("_")
    slug = re.sub(r"_+", "_", slug)
    return slug


def _invalidate_profile_runtime_caches(profile_id: str, tenant_id: Optional[object] = None) -> None:
    try:
        from src.api.routes.feed import invalidate_feed_cache

        _STAGE23_CACHE = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", {})
        if isinstance(_STAGE23_CACHE, dict):
            _STAGE23_CACHE.clear()
        invalidate_feed_cache(profile_id, prewarm=False, tenant_id=tenant_id)
    except Exception:
        pass


async def _invalidate_profile_and_trigger_prewarm(
    profile_id: Optional[str],
    tenant_id: Optional[object] = None,
    *,
    reason: str = "profile_update",
    sync_profiles_db: bool = True,
    recompute_niche_stats: bool = False,
) -> None:
    from src.core.redis_bus import invalidate_all_scoring_caches
    from src.workers.tasks import trigger_background_cache_refresh

    _invalidate_profile_runtime_caches(profile_id or "all", tenant_id=tenant_id)
    await invalidate_all_scoring_caches(profile_id, tenant_id=tenant_id)
    await trigger_background_cache_refresh(
        reason=reason,
        profile_id=profile_id,
        tenant_id=str(tenant_id) if tenant_id is not None else None,
        refresh_radar=True,
        refresh_feed=bool(profile_id),
        recompute_niche_stats=recompute_niche_stats,
        sync_profiles_db=sync_profiles_db,
    )


def _split_kws(val: Any) -> List[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [x.strip() for x in re.split(r"[,;\n]+", val) if x.strip()]
    return []


@router.get("/profiles")
async def get_available_profiles(
    include_inactive: bool = Query(False, description="Include inactive draft YAML profiles (admin only)"),
    user: User = Depends(get_current_user),
):
    """Lists all authorized company profiles scoped to the caller's tenant."""
    allow_inactive = bool(include_inactive and getattr(user, "role", "") == "admin")
    profiles = load_all_profiles(include_inactive=allow_inactive, tenant_id=user.tenant_id)
    res = []
    if user_can_access_profile(user, "all"):
        res.append({
            "id": "all",
            "tenant_id": "all",
            "profile_name": "Tous les Secteurs",
            "is_active": True,
            "icon": "🌐",
            "description": "Mode Global : Recherche transversale multi-secteurs sans restrictions ni contraintes de profil",
            "categories": ["Fournitures", "Services", "Travaux"],
            "catalog_count": 0,
            "keywords_count": 0,
            "negative_keywords_count": 0,
            "scoring_mode": "cascade",
            "scoring_weights": {},
            "pricing_defaults": {},
            "radar": {"enabled": False},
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
            "is_active": bool(getattr(p, "is_active", True)),
            "icon": p.icon or DEFAULT_SECTOR_ICONS.get(p.profile_id or "", "🏷️"),
            "description": p.description or f"Secteur {p.profile_name}",
            "categories": p.macro_filters.categories,
            "catalog_count": len(p.catalog),
            "keywords_count": kw_count,
            "negative_keywords_count": len(p.negative_constraints.keywords),
            "scoring_mode": getattr(p, "scoring_mode", "cascade"),
            "scoring_weights": p.scoring_weights.model_dump() if p.scoring_weights else {},
            "pricing_defaults": p.pricing_defaults.model_dump() if getattr(p, "pricing_defaults", None) else {},
            "radar": p.radar.model_dump() if getattr(p, "radar", None) else {},
            "positive_keywords_sample": list(dict.fromkeys(pos_kws))[:8],
            "negative_keywords_sample": list(p.negative_constraints.keywords)[:8],
            "file_name": f"{pid}.yaml",
        })
    return res


@router.get("/profiles/art91-mappings")
async def get_art91_mappings_admin(
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Returns official Annexe 4 catalog, authority_scopes, legal_natures, and raw art91_mappings.yaml."""
    from src.engine.art91_mapping import DEFAULT_MAPPINGS_PATH, RUNTIME_MAPPINGS_PATH, load_art91_mappings

    load_art91_mappings.cache_clear()
    data = load_art91_mappings()
    src_path = RUNTIME_MAPPINGS_PATH if RUNTIME_MAPPINGS_PATH.exists() else DEFAULT_MAPPINGS_PATH
    yaml_text = src_path.read_text(encoding="utf-8") if src_path.exists() else ""
    return {
        "file_name": "art91_mappings.yaml",
        "version": data["version"],
        "annexe4_catalog": data["annexe4_catalog"],
        "legal_natures": data["legal_natures"],
        "authority_scopes": data["authority_scopes"],
        "yaml_content": yaml_text,
    }


@router.put("/profiles/art91-mappings")
async def update_art91_mappings_admin(
    payload: Dict[str, Any],
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Validates and saves art91_mappings.yaml (structured maps or raw YAML) and clears caches."""
    from src.core.redis_bus import invalidate_radar_caches
    from src.engine.art91_mapping import (
        ART91_MAPPING_VERSION,
        DEFAULT_MAPPINGS_PATH,
        RUNTIME_MAPPINGS_PATH,
        load_art91_mappings,
    )

    try:
        current = load_art91_mappings()
        catalog = dict(current.get("annexe4_catalog") or {})

        if isinstance(payload.get("yaml_content"), str) and payload["yaml_content"].strip():
            parsed = yaml.safe_load(payload["yaml_content"])
            if not isinstance(parsed, dict):
                raise ValueError("Le document YAML doit être un objet clé/valeur.")
            new_doc = parsed
            if isinstance(new_doc.get("categories"), dict):
                merged_cat = dict(catalog)
                for k, v in new_doc.pop("categories").items():
                    if isinstance(merged_cat.get(k), dict) and isinstance(v, dict):
                        merged_cat[k] = {**merged_cat[k], **v}
                    else:
                        merged_cat[k] = v
                existing_ann4 = new_doc.get("annexe4_catalog")
                new_doc["annexe4_catalog"] = {
                    **merged_cat,
                    **(existing_ann4 if isinstance(existing_ann4, dict) else {}),
                }
            raw_cat = new_doc.get("annexe4_catalog")
            if raw_cat is not None and not isinstance(raw_cat, dict):
                raise ValueError("annexe4_catalog doit être un dictionnaire.")
            catalog = dict(raw_cat) if isinstance(raw_cat, dict) else catalog
            if "annexe4_catalog" not in new_doc:
                new_doc["annexe4_catalog"] = catalog
            if "version" not in new_doc:
                new_doc["version"] = current.get("version") or ART91_MAPPING_VERSION
            if "authority_scopes" not in new_doc:
                new_doc["authority_scopes"] = current.get("authority_scopes") or {}
        else:
            auth_scopes = payload.get("authority_scopes")
            legal_nats = payload.get("legal_natures")
            if auth_scopes is not None and not isinstance(auth_scopes, dict):
                raise ValueError("authority_scopes doit être un dictionnaire.")
            if legal_nats is not None and not isinstance(legal_nats, dict):
                raise ValueError("legal_natures doit être un dictionnaire.")
            new_doc = {
                "version": str(payload.get("version") or current.get("version") or ART91_MAPPING_VERSION),
                "annexe4_catalog": catalog,
                "legal_natures": {
                    str(k).strip(): str(v).strip()
                    for k, v in (legal_nats if legal_nats is not None else current.get("legal_natures", {})).items()
                    if str(k).strip() and str(v).strip()
                },
                "authority_scopes": {
                    str(k).strip(): str(v).strip()
                    for k, v in (auth_scopes if auth_scopes is not None else current.get("authority_scopes", {})).items()
                    if str(k).strip() and str(v).strip()
                },
            }

        legal_nats_map = new_doc.get("legal_natures")
        if legal_nats_map is None:
            legal_nats_map = {}
        elif not isinstance(legal_nats_map, dict):
            raise ValueError("legal_natures doit être un dictionnaire.")

        for raw_label, code in legal_nats_map.items():
            if code not in catalog:
                raise ValueError(
                    f"Code légal invalide '{code}' pour '{raw_label}' : doit appartenir à annexe4_catalog."
                )

        from scripts.lint_art91 import lint_art91_dict

        lint_errors, lint_warnings = lint_art91_dict(new_doc, require_exact_strings=False)
        if lint_errors:
            raise ValueError(" ; ".join(lint_errors[:5]))

        rendered = yaml.safe_dump(new_doc, allow_unicode=True, sort_keys=False, width=120)
        try:
            DEFAULT_MAPPINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            DEFAULT_MAPPINGS_PATH.write_text(rendered, encoding="utf-8")
        except OSError:
            pass
        RUNTIME_MAPPINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        RUNTIME_MAPPINGS_PATH.write_text(rendered, encoding="utf-8")

        load_art91_mappings.cache_clear()
        await invalidate_radar_caches()
        try:
            from src.workers.tasks import trigger_background_cache_refresh

            await trigger_background_cache_refresh(
                reason="art91_yaml_save",
                refresh_radar=True,
                refresh_feed=False,
                recompute_niche_stats=True,
            )
        except Exception:
            pass

        return {
            "success": True,
            "message": "art91_mappings.yaml enregistré et validé (Annexe 4).",
            "version": new_doc.get("version"),
            "legal_natures_count": len(legal_nats_map),
            "authority_scopes_count": len(new_doc.get("authority_scopes") or {}) if isinstance(new_doc.get("authority_scopes"), dict) else 0,
            "lint_warnings": lint_warnings[:10],
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(f"art91_mappings update rejected: {exc}")
        raise HTTPException(status_code=400, detail=f"YAML Art. 91 invalide : {exc}")


@router.post("/profiles/art91-mappings/sync")
async def sync_art91_mappings_db_admin(
    force: bool = False,
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Re-applies art91_mappings.yaml + coverage ledger sync on existing DB records without portal scraping."""
    from scripts.sync_art91_from_db import main as sync_art91_main
    from src.engine.art91_mapping import load_art91_mappings

    load_art91_mappings.cache_clear()
    stats = await sync_art91_main(dry_run=False, force=force)
    try:
        from src.core.redis_bus import invalidate_radar_caches
        from src.workers.tasks import trigger_background_cache_refresh

        await invalidate_radar_caches()
        await trigger_background_cache_refresh(
            reason="art91_sync_db",
            refresh_radar=True,
            refresh_feed=False,
            recompute_niche_stats=True,
        )
    except Exception:
        pass
    return {
        "success": True,
        "message": "Synchronisation Art. 91 DB + YAML terminée.",
        "stats": stats if isinstance(stats, dict) else {},
    }


def _art91_requests_file() -> Path:
    return Path("data/art91_category_requests.json")


def _load_art91_requests() -> List[Dict[str, Any]]:
    p = _art91_requests_file()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_art91_requests(items: List[Dict[str, Any]]) -> None:
    p = _art91_requests_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_art91_ai_prompt(requests_list: List[Dict[str, Any]], mappings: Dict[str, Any]) -> str:
    cat_keys = sorted((mappings.get("annexe4_catalog") or {}).keys())
    req_lines = []
    for idx, r in enumerate(requests_list, 1):
        req_lines.append(
            f"{idx}. Ref={r.get('reference') or 'N/A'} | Acheteur={r.get('buyer_name') or 'N/A'}\n"
            f"   Objet={r.get('title') or ''}\n"
            f"   Detail={r.get('detail_snippet') or 'N/A'}\n"
            f"   Catégorie actuelle={r.get('current_category') or 'unresolved'} -> Demandée={r.get('requested_category') or 'À définir'}\n"
            f"   Note={r.get('note') or ''}"
        )
    req_block = "\n".join(req_lines) if req_lines else "(Aucune demande en attente.)"
    return (
        "Tu es un expert en marchés publics marocains (Décret n° 2-22-431, Art. 91 & Annexe 4).\n"
        "Analyse les demandes de correction ci-dessous et propose UNIQUEMENT un patch YAML valide pour `src/profiles/art91_mappings.yaml`.\n\n"
        "RÈGLES DE SÉCURITÉ OBLIGATOIRES :\n"
        "1. Utilise la clé racine `annexe4_catalog` (jamais `categories`) et `legal_natures`.\n"
        "2. Chaque code de `legal_natures` DOIT exister dans `annexe4_catalog`.\n"
        "3. Ne supprime aucune catégorie existante ; enrichis `line_item_signals.strong`, `line_item_signals.contextual`, `line_item_exclusions` et `legal_natures`.\n"
        "4. Chaque entrée doit indiquer `macro_category` parmi Travaux | Fournitures | Services | Hors_Champ.\n"
        "5. Ne devine jamais un `authority_scopes` (ordonnateur) sans preuve explicite.\n\n"
        f"CODES EXISTANTS ({len(cat_keys)}) : {', '.join(cat_keys)}\n\n"
        f"DEMANDES CONSOLIDÉES ({len(requests_list)}) :\n{req_block}\n\n"
        "FORMAT DE SORTIE ATTENDU : uniquement un bloc YAML valide prêt à coller dans l'éditeur YAML brut de `/admin/profils`."
    )


@router.get("/profiles/art91-mappings/requests")
async def list_art91_category_requests(
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Lists consolidated category correction requests and returns a ready-to-copy secured AI review prompt."""
    from src.engine.art91_mapping import load_art91_mappings

    items = _load_art91_requests()
    mappings = load_art91_mappings()
    return {
        "count": len(items),
        "requests": items,
        "ai_review_prompt": _build_art91_ai_prompt(items, mappings),
    }


@router.post("/profiles/art91-mappings/requests")
async def create_art91_category_request(
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Records a missing or incorrect category request from /radar Contracts History.

    When `apply_to_db=True` is sent by an admin with a valid `award_id` and `requested_category`,
    also persists `Award.legal_nature_code` with `legal_nature_source='manual'` so future
    YAML re-syncs preserve the human decision.
    """
    import uuid as _uuid
    from datetime import datetime, timezone

    title = str(payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Titre du contrat requis.")
    items = _load_art91_requests()
    award_id = str(payload.get("award_id") or "").strip()
    requested_category = str(payload.get("requested_category") or "").strip()
    req_id = str(_uuid.uuid4())[:12]
    entry = {
        "id": req_id,
        "award_id": award_id,
        "reference": str(payload.get("reference") or "").strip(),
        "buyer_name": str(payload.get("buyer_name") or "").strip(),
        "title": title,
        "detail_snippet": str(payload.get("detail_snippet") or "").strip()[:300],
        "current_category": str(payload.get("current_category") or "").strip(),
        "requested_category": requested_category,
        "note": str(payload.get("note") or "").strip()[:400],
        "requested_by": user.email,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    # Deduplicate by award_id if re-submitted
    if award_id:
        items = [x for x in items if x.get("award_id") != award_id]
    items.insert(0, entry)
    _save_art91_requests(items[:500])

    applied_to_db = False
    if bool(payload.get("apply_to_db")) and bool(getattr(user, "is_platform_admin", False)) and award_id and requested_category:
        from sqlalchemy import update
        from src.database.session import async_session_factory
        from src.engine.art91_mapping import ART91_MAPPING_VERSION, load_art91_mappings
        from src.models.tender import Award

        cat = load_art91_mappings().get("annexe4_catalog") or {}
        if requested_category == "unresolved" or requested_category in cat:
            try:
                aw_uuid = _uuid.UUID(award_id)
                async with async_session_factory() as db_sess:
                    await db_sess.execute(
                        update(Award)
                        .where(Award.id == aw_uuid)
                        .values(
                            legal_nature_code=requested_category,
                            legal_nature_source="manual",
                            legal_nature_match_status="accepted" if requested_category != "unresolved" else "unresolved",
                            art91_mapping_version=ART91_MAPPING_VERSION,
                            art91_mapping_confidence=1.0 if requested_category != "unresolved" else 0.0,
                        )
                    )
                    await db_sess.commit()
                await invalidate_radar_caches()
                applied_to_db = True
            except Exception as exc:
                logger.warning(f"Manual Art. 91 override DB save skipped for {award_id}: {exc}")

    return {"success": True, "request": entry, "count": len(items[:500]), "applied_to_db": applied_to_db}


@router.post("/profiles/art91-mappings/candidates")
async def rank_art91_contract_candidates(
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Ranks all Annexe 4 segments by relevance & compatibility score for a contract."""
    import uuid as _uuid
    from sqlalchemy import and_, or_, select
    from src.database.session import async_session_factory
    from src.engine.art91_mapping import (
        build_art91_text_bundle,
        format_line_items_preview,
        load_art91_mappings,
        rank_annexe4_candidates,
    )
    from src.models.tender import Award, LineItem, Tender

    award_id = str(payload.get("award_id") or "").strip()
    title = str(payload.get("title") or "").strip()
    detail_snippet = str(payload.get("detail_snippet") or "").strip()
    current_code = str(payload.get("current_code") or "").strip()
    macro_hint = ""
    line_pairs: List[tuple[str, str]] = []

    if award_id:
        try:
            aw_uuid = _uuid.UUID(award_id)
            async with async_session_factory() as db_sess:
                row = (
                    await db_sess.execute(
                        select(Award.title_raw, Award.tender_id, Award.legal_nature_code, Tender.main_category, Tender.portal_id)
                        .outerjoin(
                            Tender,
                            or_(
                                Award.tender_id == Tender.portal_id,
                                and_(Award.tender_id.is_(None), Award.compound_ref_key == Tender.compound_natural_key),
                            ),
                        )
                        .where(Award.id == aw_uuid)
                    )
                ).first()
                if row is not None:
                    title = str(row.title_raw or title or "").strip()
                    macro_hint = str(row.main_category or "").strip()
                    if row.legal_nature_code and str(row.legal_nature_code) != "unresolved":
                        current_code = str(row.legal_nature_code)
                    eff_tid = row.tender_id if isinstance(row.tender_id, int) else (row.portal_id if isinstance(row.portal_id, int) else None)
                    if eff_tid is not None:
                        li_rows = (
                            await db_sess.execute(
                                select(LineItem.designation, LineItem.technical_specs)
                                .where(LineItem.tender_id == eff_tid)
                                .order_by(LineItem.item_order)
                            )
                        ).all()
                        for des, spec in li_rows:
                            d_s = str(des or "").strip()
                            sp_s = str(spec or "").strip()
                            if d_s or sp_s:
                                line_pairs.append((d_s, sp_s))
        except Exception as exc:
            logger.debug(f"Candidate ranking DB enrichment skipped for {award_id}: {exc}")

    line_items_preview, line_items_total = format_line_items_preview(line_pairs)
    if not line_pairs and detail_snippet:
        line_pairs = [("", detail_snippet)]

    mappings = load_art91_mappings()
    annexe4_cat = mappings.get("annexe4_catalog") or {}
    bundle = build_art91_text_bundle(title, line_pairs or None)
    ranked_res = rank_annexe4_candidates(
        bundle["combined_text"],
        annexe4_cat,
        macro_category_hint=macro_hint or None,
        title_text=bundle["title_text"] or None,
        designations_text=bundle["designations_text"] or None,
        specs_text=bundle["specs_text"] or None,
    )
    for item in ranked_res["candidates"]:
        item["is_current"] = bool(current_code and item["code"] == current_code)

    return {
        "detected_action": ranked_res.get("detected_action"),
        "macro_hint": macro_hint or None,
        "current_code": current_code or None,
        "detail_preview": bundle["detail_snippet"][:360],
        "line_items_preview": line_items_preview,
        "line_items_total": line_items_total,
        "candidates": ranked_res["candidates"],
    }


@router.delete("/profiles/art91-mappings/requests/{request_id}")
async def delete_art91_category_request(
    request_id: str,
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    items = _load_art91_requests()
    filtered = [x for x in items if x.get("id") != request_id]
    _save_art91_requests(filtered)
    return {"success": True, "count": len(filtered)}


def _build_art91_missing_prompt(
    missing_items: List[Dict[str, Any]],
    mappings: Dict[str, Any],
    *,
    offset: int = 0,
    total_distinct: int | None = None,
) -> str:
    cat_keys = sorted((mappings.get("annexe4_catalog") or {}).keys())
    total_count = total_distinct if total_distinct is not None else len(missing_items)
    compact_detail = len(missing_items) > 80
    lines = []
    for idx, item in enumerate(missing_items, offset + 1):
        detail_txt = item.get("detail_snippet") or "N/A"
        if compact_detail and len(detail_txt) > 180:
            detail_txt = detail_txt[:177] + "..."
        diag_part = ""
        if item.get("nearest_code") or item.get("miss_reason"):
            near_c = item.get("nearest_code") or "aucune"
            raw_s = item.get("nearest_raw_score") or 0
            sigs = ", ".join(item.get("nearest_signals") or [])
            reason_s = item.get("miss_reason") or ""
            incompat_note = (
                " [⚠️ PISTE INCOMPATIBLE : ne pas mapper aveuglément vers ce code]"
                if item.get("nearest_confirmable") is False and item.get("nearest_code")
                else ""
            )
            diag_part = f"\n   Diagnostic=Plus proche : {near_c} (brut={raw_s}) | {reason_s}{incompat_note}"
            if sigs:
                diag_part += f" | Signaux : {sigs}"
        lines.append(
            f"{idx}. Occurrences={item.get('occurrences', 1)} | Volume={round(float(item.get('total_mad') or 0)):,} DH | Acheteur={item.get('sample_buyer') or 'N/A'}\n"
            f"   Objet={item.get('sample_title') or ''}\n"
            f"   Détail Avis / Bordereau={detail_txt}{diag_part}".replace(",", " ")
        )
    block = "\n".join(lines) if lines else "(Aucun avis BDC non classé détecté.)"
    if missing_items:
        range_label = f"{offset + 1}-{offset + len(missing_items)} sur {total_count}"
    else:
        range_label = f"0 sur {total_count}"
    return (
        "Tu es un expert en marchés publics marocains (Décret n° 2-22-431, Art. 91 & Annexe n° 4).\n"
        "Voici le rapport consolidé des catégories d'Avis BDC actuellement NON CLASSÉES par `src/profiles/art91_mappings.yaml` "
        "(en incluant l'objet ET le détail des lignes du bordereau).\n"
        "Propose un patch YAML valide pour améliorer `src/profiles/art91_mappings.yaml` :\n"
        "1. Enrichis en priorité `line_item_signals.strong` et `line_item_signals.contextual` des codes existants quand la nature correspond.\n"
        "2. Règle du moteur (`match_annexe4_signals`) : correspondance par sous-chaîne normalisée (sans accents, minuscules, >= 5 caractères recommandés). "
        "Inclus les variantes utiles (singulier/pluriel, fautes fréquentes ex: `tonner`, `pecticides`).\n"
        "3. Crée de nouveaux codes `annexe4_*` UNIQUEMENT si une nature légale distincte manque réellement.\n"
        "4. Utilise strictement `annexe4_catalog` (avec `macro_category` parmi Travaux | Fournitures | Services | Hors_Champ, `label`, `line_item_signals: {strong: [...], contextual: [...]}`) et `legal_natures`.\n"
        "5. Ajoute `line_item_exclusions` si un signal risque de créer des faux positifs.\n\n"
        f"CODES EXISTANTS ({len(cat_keys)}) : {', '.join(cat_keys)}\n\n"
        f"MOTIFS NON CLASSÉS À COUVRIR (Lot {range_label}) :\n{block}\n\n"
        "FORMAT DE SORTIE : uniquement un bloc YAML propre prêt à fusionner dans `src/profiles/art91_mappings.yaml`."
    )


async def _compute_art91_unclassified_report(
    session: AsyncSession,
    limit: int,
    offset: int,
    scan_limit: int,
    scope: str = "attributed",
    progress_cb: Optional[Any] = None,
) -> Dict[str, Any]:
    """Scans awarded BDCs (`attributed`) or closed/expired Avis (`closed_avis`) against art91_mappings.yaml."""
    import asyncio
    import os
    from datetime import datetime, timezone
    from sqlalchemy import desc, func, or_, select
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.art91_mapping import (
        UNRESOLVED_CODE,
        build_art91_text_bundle,
        diagnose_annexe4_near_miss,
        infer_macro_nature_layer,
        load_art91_mappings,
        match_annexe4_signals,
        resolve_legal_nature,
    )
    from src.models.tender import Award, Buyer, LineItem, Tender

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    admin_cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        admin_cache_key = f"bergag:radar:e:{radar_ep}:admin:art91_unclassified:{scope}:{scan_limit}:{limit}:{offset}"
        cached = await get_cached_json(admin_cache_key)
        if isinstance(cached, dict) and "items" in cached:
            if progress_cb is not None:
                await progress_cb({"type": "progress", "pct": 98, "stage": "Rapport chargé depuis cache Redis...", "scanned": int(cached.get("total_bdc_awards") or 0), "total": int(cached.get("total_bdc_awards") or 0)})
            return cached

    async def _emit(pct: int, stage: str, scanned: int = 0, total: int = 0) -> None:
        if progress_cb is not None:
            await progress_cb({"type": "progress", "pct": pct, "stage": stage, "scanned": scanned, "total": total})

    eff_scope = "closed_avis" if str(scope or "").strip().lower() == "closed_avis" else "attributed"
    await _emit(5, "Chargement du référentiel art91_mappings.yaml...")
    load_art91_mappings.cache_clear()
    mappings = load_art91_mappings()
    annexe4_cat = mappings.get("annexe4_catalog") or {}
    legal_natures_map = mappings.get("legal_natures") or {}

    if eff_scope == "closed_avis":
        await _emit(12, f"Lecture des {scan_limit:,} derniers Avis BDC clôturés (non-actifs)...".replace(",", " "))
        now_utc = datetime.now(timezone.utc)
        stmt = (
            select(
                Tender.portal_id.label("tender_id"),
                Tender.reference,
                Buyer.official_name.label("buyer_name_raw"),
                Tender.title.label("title_raw"),
                Tender.main_category,
                Tender.prestation_type,
                Award.id.label("award_id"),
                Award.amount_ttc,
                Award.legal_nature_code,
                Award.legal_nature_source,
            )
            .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
            .outerjoin(Award, Award.tender_id == Tender.portal_id)
            .where(Tender.source_type == "bdc")
            .where(or_(Tender.status != "active", Tender.deadline_at <= now_utc))
            .order_by(desc(Tender.published_at))
            .limit(scan_limit)
        )
    else:
        await _emit(12, f"Lecture des {scan_limit:,} derniers BDC attribués en base...".replace(",", " "))
        is_ao_expr = or_(
            Tender.source_type == "ao",
            func.coalesce(Award.compound_ref_key, "").like("AO:%"),
            func.coalesce(Award.tender_id, 0) >= 10_000_000_000,
        )
        stmt = (
            select(
                Award.id,
                Award.tender_id,
                Award.reference,
                Award.buyer_name_raw,
                Award.title_raw,
                Award.amount_ttc,
                Award.legal_nature_code,
                Award.legal_nature_source,
                Tender.main_category,
                Tender.prestation_type,
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.status == "Attribué")
            .where(~is_ao_expr)
            .order_by(desc(Award.published_at))
            .limit(scan_limit)
        )
    rows = (await session.execute(stmt)).all()
    total_bdc = len(rows)

    # Skip LineItem queries only for awards firmly resolved (keep near_fallback/unresolved in Non Classés)
    candidate_tids: set[int] = set()
    for r in rows:
        nat_code = getattr(r, "legal_nature_code", None)
        nat_src = getattr(r, "legal_nature_source", None)
        if nat_code and nat_code != "unresolved" and nat_code in annexe4_cat and nat_src not in ("near_fallback", "unresolved"):
            continue
        tid_val = getattr(r, "tender_id", None)
        if isinstance(tid_val, int):
            candidate_tids.add(tid_val)
    tender_ids = list(candidate_tids)

    await _emit(
        22,
        f"{total_bdc:,} BDC chargés · récupération des bordereaux ({len(tender_ids):,} à inspecter)...".replace(",", " "),
        scanned=0,
        total=total_bdc,
    )

    line_items_map: Dict[int, List[tuple[str, str]]] = {}
    if tender_ids:
        total_tids = len(tender_ids)
        for i in range(0, total_tids, 800):
            chunk = tender_ids[i : i + 800]
            li_rows = (
                await session.execute(
                    select(LineItem.tender_id, LineItem.designation, LineItem.technical_specs)
                    .where(LineItem.tender_id.in_(chunk))
                    .order_by(LineItem.tender_id, LineItem.item_order)
                )
            ).all()
            for tid, des, spec in li_rows:
                des_s = str(des or "").strip()
                spec_s = str(spec or "").strip()
                if des_s or spec_s:
                    line_items_map.setdefault(int(tid), []).append((des_s, spec_s))
            done_tids = min(total_tids, i + len(chunk))
            li_pct = 22 + round((done_tids / max(1, total_tids)) * 23)
            await _emit(
                li_pct,
                f"Bordereaux chargés : {done_tids:,} / {total_tids:,} avis...".replace(",", " "),
                scanned=0,
                total=total_bdc,
            )

    classified_cnt = 0
    unclassified_cnt = 0
    grouped: Dict[str, Dict[str, Any]] = {}
    sig_cache: Dict[tuple[str, str, str, str], Optional[Dict[str, Any]]] = {}

    await _emit(46, f"Classification Annexe 4 en cours (0 / {total_bdc:,})...".replace(",", " "), scanned=0, total=total_bdc)
    step_emit = max(200, total_bdc // 10) if total_bdc > 0 else 200
    for idx, r in enumerate(rows):
        if idx > 0 and idx % step_emit == 0:
            cls_pct = 46 + round((idx / max(1, total_bdc)) * 48)
            await _emit(
                min(94, cls_pct),
                f"Analyse Annexe 4 : {idx:,} / {total_bdc:,} BDC ({len(grouped):,} motifs non classés)...".replace(",", " "),
                scanned=idx,
                total=total_bdc,
            )
            await asyncio.sleep(0)
        nat_code = getattr(r, "legal_nature_code", None)
        nat_src = getattr(r, "legal_nature_source", None)
        if nat_code and nat_code != "unresolved" and nat_code in annexe4_cat and nat_src not in ("near_fallback", "unresolved"):
            classified_cnt += 1
            continue
        prest_raw = getattr(r, "prestation_type", None)
        if isinstance(prest_raw, str) and prest_raw.strip():
            exact_res = resolve_legal_nature(nature_raw=prest_raw, explicit_nature_map=legal_natures_map)
            if exact_res["legal_nature_code"] != UNRESOLVED_CODE and exact_res["legal_nature_code"] in annexe4_cat:
                classified_cnt += 1
                continue
        title = str(r.title_raw or "").strip()
        buyer_s = str(getattr(r, "buyer_name_raw", None) or "").strip()
        title_norm_cmp = re.sub(r"\s+", " ", title).strip().lower()
        if (
            buyer_s.upper() == "TESTPDCP"
            or title_norm_cmp in ("test", "test ne pas repondre", "test ne pas reponds")
            or title_norm_cmp.startswith(("test ne pas r", "décision d'annulation", "decision d'annulation", "decision d annulation"))
        ):
            continue
        tid_int = int(r.tender_id) if isinstance(getattr(r, "tender_id", None), int) else None
        bundle = build_art91_text_bundle(title, line_items_map.get(tid_int) if tid_int is not None else None)
        detail_txt = bundle["detail_snippet"]
        macro_hint = str(getattr(r, "main_category", None) or "").strip()
        cache_k = (bundle["title_text"], bundle["designations_text"], bundle["specs_text"], macro_hint)
        if cache_k not in sig_cache:
            sig_cache[cache_k] = match_annexe4_signals(
                bundle["combined_text"],
                annexe4_cat,
                macro_category_hint=macro_hint or None,
                title_text=bundle["title_text"] or None,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
            )
        if sig_cache[cache_k] is not None:
            classified_cnt += 1
            continue

        unclassified_cnt += 1
        aw_uuid_val = getattr(r, "award_id", None) or getattr(r, "id", None)
        norm_key = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9àâçéèêëîïôûùüÿñæœ]+", " ", title.lower())).strip()[:85]
        if not norm_key:
            norm_key = f"avis_{tid_int or aw_uuid_val or idx}"
        amt = float(getattr(r, "amount_ttc", None) or 0.0)
        buyer_s = str(getattr(r, "buyer_name_raw", None) or "").strip()
        entry = grouped.get(norm_key)
        if entry is None:
            near = diagnose_annexe4_near_miss(
                bundle["combined_text"],
                annexe4_cat,
                macro_category_hint=macro_hint or None,
                title_text=bundle["title_text"] or None,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
            )
            macro_info = infer_macro_nature_layer(title, macro_hint or None)
            grouped[norm_key] = {
                "key": norm_key,
                "sample_title": title,
                "sample_reference": str(getattr(r, "reference", None) or ""),
                "sample_buyer": buyer_s,
                "buyers": [buyer_s] if buyer_s else [],
                "portal_id": tid_int,
                "award_id": str(aw_uuid_val) if aw_uuid_val else None,
                "detail_snippet": detail_txt[:320],
                "occurrences": 1,
                "total_mad": round(amt, 2),
                "macro_layer": macro_info.get("macro_category"),
                "macro_layer_icon": macro_info.get("icon"),
                "macro_layer_label": macro_info.get("label"),
                **near,
            }
        else:
            entry["occurrences"] += 1
            entry["total_mad"] = round(entry["total_mad"] + amt, 2)
            if not entry["detail_snippet"] and detail_txt:
                entry["detail_snippet"] = detail_txt[:320]
            if not entry["portal_id"] and tid_int:
                entry["portal_id"] = tid_int
            if buyer_s and buyer_s not in entry["buyers"] and len(entry["buyers"]) < 4:
                entry["buyers"].append(buyer_s)

    await _emit(96, "Génération du rapport & du prompt YAML...", scanned=total_bdc, total=total_bdc)
    sorted_all = sorted(grouped.values(), key=lambda x: (-x["occurrences"], -x["total_mad"]))
    distinct_list = sorted_all[offset : offset + limit]
    cov_pct = round((classified_cnt / total_bdc) * 100.0, 1) if total_bdc > 0 else 100.0
    out_report = {
        "scope": eff_scope,
        "total_bdc_awards": total_bdc,
        "classified_count": classified_cnt,
        "unclassified_count": unclassified_cnt,
        "distinct_patterns_count": len(grouped),
        "returned_count": len(distinct_list),
        "offset": offset,
        "limit": limit,
        "scan_limit": scan_limit,
        "coverage_pct": cov_pct,
        "items": distinct_list,
        "ai_missing_prompt": _build_art91_missing_prompt(
            distinct_list,
            mappings,
            offset=offset,
            total_distinct=len(grouped),
        ),
    }
    if use_cache and admin_cache_key:
        await set_cached_json(admin_cache_key, out_report, ttl_seconds=600)
    return out_report


@router.get("/profiles/art91-mappings/unclassified")
async def get_art91_unclassified_report(
    limit: int = Query(200, ge=10, le=2000),
    offset: int = Query(0, ge=0),
    scan_limit: int = Query(5000, ge=500, le=20000),
    scope: str = Query("attributed", pattern="^(attributed|closed_avis)$"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Scans awarded BDCs (`attributed`) or closed/non-active Avis (`closed_avis`) against art91_mappings.yaml."""
    return await _compute_art91_unclassified_report(
        session, limit=limit, offset=offset, scan_limit=scan_limit, scope=scope
    )


def _stream_ndjson_job(runner: Any, error_context: str):
    """Shared StreamingResponse wrapper for NDJSON progress + complete + error streams."""
    import asyncio
    import time
    from fastapi.responses import StreamingResponse

    queue: asyncio.Queue[Optional[str]] = asyncio.Queue()

    async def _push(evt: Dict[str, Any]) -> None:
        await queue.put(json.dumps(evt, ensure_ascii=False) + "\n")

    async def _worker() -> None:
        t0 = time.monotonic()
        try:
            result = await runner(_push)
            dur = round(time.monotonic() - t0, 2)
            await _push({"type": "complete", "pct": 100, "duration_s": dur, "data": result})
        except Exception as exc:
            logger.exception("%s failed", error_context)
            await _push({"type": "error", "detail": str(exc) or f"Erreur interne ({error_context})."})
        finally:
            await queue.put(None)

    async def _gen():
        task = asyncio.create_task(_worker())
        try:
            while True:
                line = await queue.get()
                if line is None:
                    break
                yield line
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        _gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/profiles/art91-mappings/unclassified/stream")
async def stream_art91_unclassified_report(
    limit: int = Query(200, ge=10, le=2000),
    offset: int = Query(0, ge=0),
    scan_limit: int = Query(5000, ge=500, le=20000),
    scope: str = Query("attributed", pattern="^(attributed|closed_avis)$"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
):
    """Streams real-time NDJSON progress updates while scanning awarded BDCs or closed Avis."""
    return _stream_ndjson_job(
        lambda push: _compute_art91_unclassified_report(
            session,
            limit=limit,
            offset=offset,
            scan_limit=scan_limit,
            scope=scope,
            progress_cb=push,
        ),
        error_context="Art. 91 unclassified stream",
    )


async def _compute_art91_review_queue(
    session: AsyncSession,
    limit: int,
    scan_limit: int,
    progress_cb: Optional[Any] = None,
) -> Dict[str, Any]:
    """Surfaces ambiguous (`review`) or multi-nature BDC awards with optional progress callbacks."""
    import asyncio
    import os
    from sqlalchemy import desc, func, or_, select
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.art91_mapping import (
        build_art91_text_bundle,
        load_art91_mappings,
        match_annexe4_signals,
    )
    from src.models.tender import Award, LineItem, Tender

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    admin_cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        admin_cache_key = f"bergag:radar:e:{radar_ep}:admin:art91_review:{scan_limit}:{limit}"
        cached = await get_cached_json(admin_cache_key)
        if isinstance(cached, dict) and "items" in cached:
            if progress_cb is not None:
                await progress_cb({"type": "progress", "pct": 98, "stage": "File de révision chargée depuis cache Redis...", "scanned": int(cached.get("scanned") or 0), "total": int(cached.get("scanned") or 0)})
            return cached

    async def _emit(pct: int, stage: str, scanned: int = 0, total: int = 0) -> None:
        if progress_cb is not None:
            await progress_cb({"type": "progress", "pct": pct, "stage": stage, "scanned": scanned, "total": total})

    await _emit(5, "Chargement du référentiel art91_mappings.yaml...")
    load_art91_mappings.cache_clear()
    mappings = load_art91_mappings()
    annexe4_cat = mappings.get("annexe4_catalog") or {}

    await _emit(14, f"Lecture des {scan_limit:,} derniers BDC à contrôler...".replace(",", " "))
    is_ao_expr = or_(
        Tender.source_type == "ao",
        func.coalesce(Award.compound_ref_key, "").like("AO:%"),
        func.coalesce(Award.tender_id, 0) >= 10_000_000_000,
    )
    stmt = (
        select(
            Award.id,
            Award.tender_id,
            Award.reference,
            Award.buyer_name_raw,
            Award.title_raw,
            Award.amount_ttc,
            Award.legal_nature_code,
            Award.legal_nature_source,
            Award.legal_nature_score,
            Award.legal_nature_margin,
            Award.legal_nature_runner_up,
            Award.legal_nature_match_status,
            Tender.main_category,
        )
        .outerjoin(Tender, Award.tender_id == Tender.portal_id)
        .where(Award.status == "Attribué")
        .where(~is_ao_expr)
        .where(func.coalesce(Award.legal_nature_source, "") != "manual")
        .order_by(desc(Award.published_at))
        .limit(scan_limit)
    )
    rows = (await session.execute(stmt)).all()
    total_rows = len(rows)

    # Skip LineItem queries for clearly matched rows with no runner-up already persisted
    candidate_rows = []
    for r in rows:
        ms = getattr(r, "legal_nature_match_status", None)
        ru = getattr(r, "legal_nature_runner_up", None)
        code = getattr(r, "legal_nature_code", None)
        if ms == "matched" and not ru and code and code != "unresolved":
            continue
        candidate_rows.append(r)

    tids = sorted({int(r.tender_id) for r in candidate_rows if isinstance(getattr(r, "tender_id", None), int)})
    await _emit(
        24,
        f"{total_rows:,} BDC lus · chargement des bordereaux ({len(tids):,} avis à vérifier)...".replace(",", " "),
        scanned=0,
        total=total_rows,
    )
    li_map: Dict[int, List[tuple[str, str]]] = {}
    if tids:
        total_tids = len(tids)
        for i in range(0, total_tids, 800):
            chunk = tids[i : i + 800]
            li_rows = (
                await session.execute(
                    select(LineItem.tender_id, LineItem.designation, LineItem.technical_specs)
                    .where(LineItem.tender_id.in_(chunk))
                    .order_by(LineItem.tender_id, LineItem.item_order)
                )
            ).all()
            for tid, des, spec in li_rows:
                ds, ss = str(des or "").strip(), str(spec or "").strip()
                if ds or ss:
                    li_map.setdefault(int(tid), []).append((ds, ss))
            done_tids = min(total_tids, i + len(chunk))
            li_pct = 24 + round((done_tids / max(1, total_tids)) * 22)
            await _emit(
                li_pct,
                f"Bordereaux chargés : {done_tids:,} / {total_tids:,} avis...".replace(",", " "),
                scanned=0,
                total=total_rows,
            )

    review_items: List[Dict[str, Any]] = []
    review_cnt = 0
    multi_cnt = 0
    total_cand = len(candidate_rows)
    await _emit(48, f"Analyse des marges & multi-natures (0 / {total_cand:,})...".replace(",", " "), scanned=0, total=total_rows)
    step_emit = max(150, total_cand // 10) if total_cand > 0 else 150

    for idx, r in enumerate(candidate_rows):
        if idx > 0 and idx % step_emit == 0:
            pct = 48 + round((idx / max(1, total_cand)) * 46)
            await _emit(
                min(94, pct),
                f"Analyse marges & multi-natures : {idx:,} / {total_cand:,} ({len(review_items):,} cas)...".replace(",", " "),
                scanned=idx,
                total=total_cand,
            )
            await asyncio.sleep(0)
        title = str(getattr(r, "title_raw", None) or "").strip()
        tid_int = int(r.tender_id) if isinstance(getattr(r, "tender_id", None), int) else None
        bundle = build_art91_text_bundle(title, li_map.get(tid_int) if tid_int is not None else None)
        macro_hint = str(getattr(r, "main_category", None) or "").strip()
        sig = match_annexe4_signals(
            bundle["combined_text"],
            annexe4_cat,
            macro_category_hint=macro_hint or None,
            title_text=bundle["title_text"] or None,
            designations_text=bundle["designations_text"] or None,
            specs_text=bundle["specs_text"] or None,
        )
        if sig is None:
            continue
        ru_code = sig.get("runner_up_code")
        ru_score = float(sig.get("runner_up_score") or 0.0)
        is_multi = bool(
            ru_code
            and ru_code != sig.get("code")
            and not str(ru_code).startswith("hors_champ_")
            and not str(sig.get("code") or "").startswith("hors_champ_")
            and ru_score >= 4.0
        )
        is_review = sig.get("match_status") == "review"
        if not (is_review or is_multi):
            continue
        if is_review:
            review_cnt += 1
        if is_multi:
            multi_cnt += 1
        review_items.append({
            "award_id": str(r.id),
            "portal_id": tid_int,
            "reference": str(getattr(r, "reference", None) or ""),
            "buyer_name": str(getattr(r, "buyer_name_raw", None) or ""),
            "title": title,
            "detail_snippet": bundle["detail_snippet"][:260],
            "amount_ttc": float(getattr(r, "amount_ttc", None) or 0.0),
            "code": sig["code"],
            "label": sig["label"],
            "score": sig["score"],
            "margin": sig["margin"],
            "runner_up_code": ru_code,
            "runner_up_label": sig.get("runner_up_label"),
            "runner_up_score": ru_score,
            "match_status": sig.get("match_status"),
            "multi_nature_flag": is_multi,
        })

    await _emit(96, "Tri et consolidation de la file de révision...", scanned=total_rows, total=total_rows)
    review_items.sort(key=lambda x: (-x["amount_ttc"], x["margin"]))
    out_review = {
        "scanned": total_rows,
        "review_count": review_cnt,
        "multi_nature_count": multi_cnt,
        "returned_count": min(len(review_items), limit),
        "items": review_items[:limit],
    }
    if use_cache and admin_cache_key:
        await set_cached_json(admin_cache_key, out_review, ttl_seconds=600)
    return out_review


@router.get("/profiles/art91-mappings/review")
async def get_art91_review_queue(
    limit: int = Query(100, ge=10, le=500),
    scan_limit: int = Query(3000, ge=200, le=10000),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Surfaces ambiguous (`review`) or multi-nature BDC awards for 1-click manual confirmation."""
    return await _compute_art91_review_queue(session, limit=limit, scan_limit=scan_limit)


@router.get("/profiles/art91-mappings/review/stream")
async def stream_art91_review_queue(
    limit: int = Query(100, ge=10, le=500),
    scan_limit: int = Query(3000, ge=200, le=10000),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
):
    """Streams real-time NDJSON progress updates while scanning ambiguous / multi-nature BDC awards."""
    return _stream_ndjson_job(
        lambda push: _compute_art91_review_queue(
            session,
            limit=limit,
            scan_limit=scan_limit,
            progress_cb=push,
        ),
        error_context="Art. 91 review stream",
    )


def _is_synthetic_noise_contract(title: str, buyer_name: str) -> bool:
    buyer_up = buyer_name.strip().upper()
    title_cmp = re.sub(r"\s+", " ", title).strip().lower()
    return (
        buyer_up == "TESTPDCP"
        or title_cmp in ("test", "test ne pas repondre", "test ne pas reponds")
        or title_cmp.startswith(("test ne pas r", "décision d'annulation", "decision d'annulation", "decision d annulation"))
    )


async def _fetch_line_items_by_tender(
    session: AsyncSession, tender_ids: List[int]
) -> Dict[int, List[tuple[str, str]]]:
    from sqlalchemy import select
    from src.models.tender import LineItem

    li_map: Dict[int, List[tuple[str, str]]] = {}
    if not tender_ids:
        return li_map
    for i in range(0, len(tender_ids), 800):
        chunk = tender_ids[i : i + 800]
        li_rows = (
            await session.execute(
                select(LineItem.tender_id, LineItem.designation, LineItem.technical_specs)
                .where(LineItem.tender_id.in_(chunk))
                .order_by(LineItem.tender_id, LineItem.item_order)
            )
        ).all()
        for tid, des, spec in li_rows:
            ds = str(des or "").strip()
            ss = str(spec or "").strip()
            if ds or ss:
                li_map.setdefault(int(tid), []).append((ds, ss))
    return li_map


def _build_sector_missing_prompt(
    missing_items: List[Dict[str, Any]],
    catalog: List[Dict[str, Any]],
    *,
    offset: int = 0,
    total_distinct: Optional[int] = None,
) -> str:
    slugs = sorted(str(sec.get("slug") or "") for sec in catalog if sec.get("slug"))
    total_count = total_distinct if total_distinct is not None else len(missing_items)
    lines = []
    for idx, item in enumerate(missing_items, offset + 1):
        detail_txt = item.get("detail_snippet") or "N/A"
        if len(detail_txt) > 180:
            detail_txt = detail_txt[:177] + "..."
        diag_part = ""
        if item.get("nearest_slug") or item.get("miss_reason"):
            near_s = item.get("nearest_slug") or "aucun"
            raw_sc = item.get("nearest_raw_score") or 0
            sigs = ", ".join(item.get("nearest_signals") or [])
            reason_s = item.get("miss_reason") or ""
            incompat_note = (
                " [⚠️ PISTE INCOMPATIBLE]"
                if item.get("nearest_confirmable") is False and item.get("nearest_slug")
                else ""
            )
            diag_part = f"\n   Diagnostic=Plus proche : {near_s} (brut={raw_sc}) | {reason_s}{incompat_note}"
            if sigs:
                diag_part += f" | Signaux : {sigs}"
        lines.append(
            f"{idx}. Occurrences={item.get('occurrences', 1)} | Volume={round(float(item.get('total_mad') or 0)):,} DH | Acheteur={item.get('sample_buyer') or 'N/A'}\n"
            f"   Objet={item.get('sample_title') or ''}\n"
            f"   Détail / Bordereau={detail_txt}{diag_part}".replace(",", " ")
        )
    block = "\n".join(lines) if lines else "(Aucun marché non classé dans `autre`.)"
    range_lbl = f"{offset + 1}-{offset + len(missing_items)} sur {total_count}" if missing_items else f"0 sur {total_count}"
    return (
        "Tu es un expert en classification sectorielle des marchés publics marocains.\n"
        f"SECTEURS CANONIQUES ({len(slugs)}) : {', '.join(slugs)}\n\n"
        f"MOTIFS ACTUELLEMENT NON CLASSÉS (`autre`) (Lot {range_lbl}) :\n{block}\n\n"
        "Propose des ajouts ciblés sous `radar.signals.strong` / `radar.signals.contextual` "
        "(et `radar.title_exclusions` si besoin) dans `src/profiles/configs/<slug>.yaml`."
    )


@router.get("/profiles/sectors/unclassified")
async def get_sectors_unclassified_report(
    limit: int = Query(200, ge=10, le=2000),
    offset: int = Query(0, ge=0),
    scan_limit: int = Query(5000, ge=200, le=20000),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Scans recent Awards and aggregates those falling into `autre` with near-miss diagnostics."""
    import os
    from sqlalchemy import desc, select
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.art91_mapping import build_art91_text_bundle, load_art91_mappings
    from src.engine.competitor_radar import (
        UNCLASSIFIED_SECTOR_SLUG,
        classify_award_sector,
        get_radar_sector_catalog,
    )
    from src.engine.sector_matcher import diagnose_sector_near_miss
    from src.models.tender import Award, Tender

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    admin_cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        admin_cache_key = f"bergag:radar:e:{radar_ep}:admin:sectors_unclassified:{scan_limit}:{limit}:{offset}"
        cached = await get_cached_json(admin_cache_key)
        if isinstance(cached, dict) and "items" in cached:
            return cached

    catalog = get_radar_sector_catalog()
    annexe4_cat = dict(load_art91_mappings().get("annexe4_catalog") or {})

    stmt = (
        select(
            Award.id,
            Award.tender_id,
            Award.reference,
            Award.buyer_name_raw,
            Award.title_raw,
            Award.amount_ttc,
            Award.sector_slug,
            Award.sector_source,
            Award.legal_nature_code,
            Tender.main_category,
        )
        .outerjoin(Tender, Award.tender_id == Tender.portal_id)
        .order_by(desc(Award.published_at))
        .limit(scan_limit)
    )
    rows = (await session.execute(stmt)).all()
    total_awards = len(rows)

    cand_tids = sorted({
        int(r.tender_id)
        for r in rows
        if isinstance(getattr(r, "tender_id", None), int)
        and not (
            getattr(r, "sector_source", None) == "manual"
            and getattr(r, "sector_slug", None)
            and getattr(r, "sector_slug", None) != UNCLASSIFIED_SECTOR_SLUG
        )
    })
    li_map = await _fetch_line_items_by_tender(session, cand_tids)

    classified_cnt = 0
    unclassified_cnt = 0
    grouped: Dict[str, Dict[str, Any]] = {}
    sig_cache: Dict[tuple[str, str, str, str, str], str] = {}

    for idx, r in enumerate(rows):
        title = str(getattr(r, "title_raw", None) or "").strip()
        buyer_s = str(getattr(r, "buyer_name_raw", None) or "").strip()
        if _is_synthetic_noise_contract(title, buyer_s):
            continue

        if getattr(r, "sector_source", None) == "manual" and getattr(r, "sector_slug", None):
            if r.sector_slug != UNCLASSIFIED_SECTOR_SLUG:
                classified_cnt += 1
                continue

        tid_int = int(r.tender_id) if isinstance(getattr(r, "tender_id", None), int) else None
        bundle = build_art91_text_bundle(title, li_map.get(tid_int) if tid_int is not None else None)
        macro_hint = str(getattr(r, "main_category", None) or "").strip()
        nat_code = str(getattr(r, "legal_nature_code", None) or "").strip()
        ck = (bundle["title_text"], bundle["designations_text"], bundle["specs_text"], macro_hint, nat_code)

        if ck not in sig_cache:
            res_sec = classify_award_sector(
                bundle["title_text"] or title,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
                main_category=macro_hint or None,
                legal_nature_code=nat_code or None,
            )
            sig_cache[ck] = str(res_sec["slug"])

        if sig_cache[ck] != UNCLASSIFIED_SECTOR_SLUG:
            classified_cnt += 1
            continue

        unclassified_cnt += 1
        norm_key = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9àâçéèêëîïôûùüÿñæœ]+", " ", title.lower())).strip()[:85]
        if not norm_key:
            norm_key = f"award_{tid_int or getattr(r, 'id', idx)}"
        amt = float(getattr(r, "amount_ttc", None) or 0.0)
        detail_txt = bundle["detail_snippet"]

        entry = grouped.get(norm_key)
        if entry is None:
            near = diagnose_sector_near_miss(
                bundle["title_text"] or title,
                catalog,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
                main_category=macro_hint or None,
                legal_nature_code=nat_code or None,
                annexe4_catalog=annexe4_cat,
            )
            grouped[norm_key] = {
                "key": norm_key,
                "sample_title": title,
                "sample_reference": str(getattr(r, "reference", None) or ""),
                "sample_buyer": buyer_s,
                "buyers": [buyer_s] if buyer_s else [],
                "portal_id": tid_int,
                "award_id": str(r.id) if getattr(r, "id", None) else None,
                "detail_snippet": detail_txt[:320],
                "occurrences": 1,
                "total_mad": round(amt, 2),
                **near,
            }
        else:
            entry["occurrences"] += 1
            entry["total_mad"] = round(entry["total_mad"] + amt, 2)
            if not entry["detail_snippet"] and detail_txt:
                entry["detail_snippet"] = detail_txt[:320]
            if buyer_s and buyer_s not in entry["buyers"] and len(entry["buyers"]) < 4:
                entry["buyers"].append(buyer_s)

    sorted_all = sorted(grouped.values(), key=lambda x: (-x["occurrences"], -x["total_mad"]))
    distinct_list = sorted_all[offset : offset + limit]
    checked_total = classified_cnt + unclassified_cnt
    cov_pct = round((classified_cnt / checked_total) * 100.0, 1) if checked_total > 0 else 100.0
    out_sec_report = {
        "total_awards": total_awards,
        "classified_count": classified_cnt,
        "unclassified_count": unclassified_cnt,
        "distinct_patterns_count": len(grouped),
        "returned_count": len(distinct_list),
        "offset": offset,
        "limit": limit,
        "scan_limit": scan_limit,
        "coverage_pct": cov_pct,
        "items": distinct_list,
        "ai_missing_prompt": _build_sector_missing_prompt(
            distinct_list, catalog, offset=offset, total_distinct=len(grouped)
        ),
    }
    if use_cache and admin_cache_key:
        await set_cached_json(admin_cache_key, out_sec_report, ttl_seconds=600)
    return out_sec_report


@router.get("/profiles/sectors/review")
async def get_sectors_review_queue(
    limit: int = Query(100, ge=10, le=500),
    scan_limit: int = Query(3000, ge=200, le=10000),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Surfaces non-manual Awards with `review` status or narrow top-2 sector margin for admin confirmation."""
    import os
    from sqlalchemy import desc, func, or_, select
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.engine.art91_mapping import build_art91_text_bundle, load_art91_mappings
    from src.engine.competitor_radar import UNCLASSIFIED_SECTOR_SLUG, get_radar_sector_catalog
    from src.engine.sector_matcher import classify_sector_signals
    from src.models.tender import Award, Tender

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    admin_cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        admin_cache_key = f"bergag:radar:e:{radar_ep}:admin:sectors_review:{scan_limit}:{limit}"
        cached = await get_cached_json(admin_cache_key)
        if isinstance(cached, dict) and "items" in cached:
            return cached

    catalog = get_radar_sector_catalog()
    label_by_slug = {sec["slug"]: sec["label"] for sec in catalog}
    annexe4_cat = dict(load_art91_mappings().get("annexe4_catalog") or {})

    stmt = (
        select(
            Award.id,
            Award.tender_id,
            Award.reference,
            Award.buyer_name_raw,
            Award.title_raw,
            Award.amount_ttc,
            Award.sector_slug,
            Award.sector_match_status,
            Award.sector_margin,
            Award.legal_nature_code,
            Tender.main_category,
        )
        .outerjoin(Tender, Award.tender_id == Tender.portal_id)
        .where(func.coalesce(Award.sector_source, "") != "manual")
        .where(
            or_(
                Award.sector_match_status.is_(None),
                Award.sector_match_status == "review",
                Award.sector_margin < 1.2,
            )
        )
        .order_by(desc(Award.published_at))
        .limit(scan_limit)
    )
    rows = (await session.execute(stmt)).all()
    cand_tids = sorted({int(r.tender_id) for r in rows if isinstance(getattr(r, "tender_id", None), int)})
    li_map = await _fetch_line_items_by_tender(session, cand_tids)

    review_items: List[Dict[str, Any]] = []
    for r in rows:
        title = str(getattr(r, "title_raw", None) or "").strip()
        buyer_s = str(getattr(r, "buyer_name_raw", None) or "").strip()
        if _is_synthetic_noise_contract(title, buyer_s):
            continue
        tid_int = int(r.tender_id) if isinstance(getattr(r, "tender_id", None), int) else None
        bundle = build_art91_text_bundle(title, li_map.get(tid_int) if tid_int is not None else None)
        res = classify_sector_signals(
            bundle["title_text"] or title,
            catalog,
            designations_text=bundle["designations_text"] or None,
            specs_text=bundle["specs_text"] or None,
            main_category=str(getattr(r, "main_category", None) or "").strip() or None,
            legal_nature_code=str(getattr(r, "legal_nature_code", None) or "").strip() or None,
            annexe4_catalog=annexe4_cat,
        )
        if res["slug"] == UNCLASSIFIED_SECTOR_SLUG or res["match_status"] != "review":
            continue
        ru_slug = res.get("runner_up")
        review_items.append({
            "award_id": str(r.id),
            "portal_id": tid_int,
            "reference": str(getattr(r, "reference", None) or ""),
            "buyer_name": buyer_s,
            "title": title,
            "detail_snippet": bundle["detail_snippet"][:260],
            "amount_ttc": float(getattr(r, "amount_ttc", None) or 0.0),
            "sector_slug": res["slug"],
            "sector_label": res["label"],
            "score": res["score"],
            "confidence": res["confidence"],
            "margin": res["margin"],
            "runner_up": ru_slug,
            "runner_up_label": label_by_slug.get(ru_slug) if ru_slug else None,
            "match_status": res["match_status"],
            "matched_signals": res["matched_signals"],
        })

    review_items.sort(key=lambda x: (-x["amount_ttc"], x["margin"]))
    out_sec_review = {
        "scanned": len(rows),
        "review_count": len(review_items),
        "returned_count": min(len(review_items), limit),
        "items": review_items[:limit],
    }
    if use_cache and admin_cache_key:
        await set_cached_json(admin_cache_key, out_sec_review, ttl_seconds=600)
    return out_sec_review


@router.post("/profiles/sectors/candidates")
async def rank_sector_contract_candidates(
    payload: Dict[str, Any],
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Ranks all Radar commercial sectors by relevance and compatibility score for a contract."""
    import uuid as _uuid
    from sqlalchemy import and_, or_, select
    from src.engine.art91_mapping import build_art91_text_bundle, format_line_items_preview, load_art91_mappings
    from src.engine.competitor_radar import UNCLASSIFIED_SECTOR_SLUG, get_radar_sector_catalog
    from src.engine.sector_matcher import rank_sector_candidates
    from src.models.tender import Award, LineItem, Tender

    award_id = str(payload.get("award_id") or "").strip()
    title = str(payload.get("title") or "").strip()
    detail_snippet = str(payload.get("detail_snippet") or "").strip()
    current_sector = str(payload.get("current_sector") or "").strip()
    macro_hint = str(payload.get("main_category") or "").strip()
    nat_code = str(payload.get("legal_nature_code") or "").strip()
    line_pairs: List[tuple[str, str]] = []

    if award_id:
        try:
            aw_uuid = _uuid.UUID(award_id)
            row = (
                await session.execute(
                    select(
                        Award.title_raw,
                        Award.tender_id,
                        Award.sector_slug,
                        Award.legal_nature_code,
                        Tender.main_category,
                        Tender.portal_id,
                    )
                    .outerjoin(
                        Tender,
                        or_(
                            Award.tender_id == Tender.portal_id,
                            and_(Award.tender_id.is_(None), Award.compound_ref_key == Tender.compound_natural_key),
                        ),
                    )
                    .where(Award.id == aw_uuid)
                )
            ).first()
            if row is not None:
                title = str(row.title_raw or title or "").strip()
                macro_hint = str(row.main_category or macro_hint or "").strip()
                nat_code = str(row.legal_nature_code or nat_code or "").strip()
                if row.sector_slug and str(row.sector_slug) != UNCLASSIFIED_SECTOR_SLUG:
                    current_sector = str(row.sector_slug)
                eff_tid = (
                    row.tender_id
                    if isinstance(row.tender_id, int)
                    else (row.portal_id if isinstance(row.portal_id, int) else None)
                )
                if eff_tid is not None:
                    li_rows = (
                        await session.execute(
                            select(LineItem.designation, LineItem.technical_specs)
                            .where(LineItem.tender_id == eff_tid)
                            .order_by(LineItem.item_order)
                        )
                    ).all()
                    for des, spec in li_rows:
                        d_s = str(des or "").strip()
                        sp_s = str(spec or "").strip()
                        if d_s or sp_s:
                            line_pairs.append((d_s, sp_s))
        except Exception as exc:
            logger.debug(f"Sector candidate ranking DB enrichment skipped for {award_id}: {exc}")

    line_items_preview, line_items_total = format_line_items_preview(line_pairs)
    if not line_pairs and detail_snippet:
        line_pairs = [("", detail_snippet)]

    catalog = get_radar_sector_catalog()
    annexe4_cat = dict(load_art91_mappings().get("annexe4_catalog") or {})
    bundle = build_art91_text_bundle(title, line_pairs or None)
    ranked_res = rank_sector_candidates(
        bundle["title_text"] or title,
        catalog,
        designations_text=bundle["designations_text"] or None,
        specs_text=bundle["specs_text"] or None,
        main_category=macro_hint or None,
        legal_nature_code=nat_code or None,
        annexe4_catalog=annexe4_cat,
    )
    for item in ranked_res["candidates"]:
        item["is_current"] = bool(current_sector and item["slug"] == current_sector)

    return {
        "detected_action": ranked_res.get("detected_action"),
        "macro_hint": macro_hint or None,
        "legal_nature_code": nat_code or None,
        "current_sector": current_sector or None,
        "detail_preview": bundle["detail_snippet"][:360],
        "line_items_preview": line_items_preview,
        "line_items_total": line_items_total,
        "candidates": ranked_res["candidates"],
    }


@router.post("/profiles/sectors/override")
async def override_award_sector(
    payload: Dict[str, Any],
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Manually assigns `Award.sector_slug` with `sector_source='manual'` (protected from re-backfill)."""
    import uuid as _uuid
    from sqlalchemy import update
    from src.core.redis_bus import invalidate_radar_caches
    from src.engine.competitor_radar import (
        UNCLASSIFIED_SECTOR_LABEL,
        UNCLASSIFIED_SECTOR_SLUG,
        get_radar_sector_catalog,
        sector_catalog_version,
    )
    from src.models.tender import Award

    award_id = str(payload.get("award_id") or "").strip()
    if not award_id:
        raise HTTPException(status_code=400, detail="Identifiant `award_id` requis.")
    try:
        aw_uuid = _uuid.UUID(award_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Format UUID invalide pour `award_id`.")

    requested_slug = str(payload.get("sector_slug") or "").strip().lower()
    if not requested_slug:
        raise HTTPException(status_code=400, detail="Champ `sector_slug` requis.")

    catalog = get_radar_sector_catalog()
    valid_map = {sec["slug"]: sec["label"] for sec in catalog}
    valid_map[UNCLASSIFIED_SECTOR_SLUG] = UNCLASSIFIED_SECTOR_LABEL
    if requested_slug not in valid_map:
        raise HTTPException(status_code=400, detail=f"Secteur inconnu : '{requested_slug}'.")

    target_label = valid_map[requested_slug]
    version = sector_catalog_version()
    is_autre = requested_slug == UNCLASSIFIED_SECTOR_SLUG

    res = await session.execute(
        update(Award)
        .where(Award.id == aw_uuid)
        .values(
            sector_slug=requested_slug,
            sector_source="manual",
            sector_match_status="unresolved" if is_autre else "accepted",
            sector_confidence=0.0 if is_autre else 1.0,
            sector_score=0.0 if is_autre else None,
            sector_margin=None,
            sector_runner_up=None,
            sector_version=version,
        )
    )
    if getattr(res, "rowcount", 1) == 0:
        raise HTTPException(status_code=404, detail=f"Attribution '{award_id}' introuvable.")
    await session.commit()
    await invalidate_radar_caches()
    try:
        from src.workers.tasks import trigger_background_cache_refresh

        await trigger_background_cache_refresh(
            reason="sector_override",
            refresh_radar=True,
            refresh_feed=False,
            recompute_niche_stats=True,
        )
    except Exception:
        pass

    return {
        "success": True,
        "award_id": str(aw_uuid),
        "sector_slug": requested_slug,
        "sector_label": target_label,
        "sector_source": "manual",
        "sector_version": version,
        "overridden_by": user.email,
    }


@router.post("/profiles/sectors/sync")
async def sync_sectors_db_admin(
    force: bool = Query(False),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
) -> Dict[str, Any]:
    """Re-applies YAML sector signal scoring across non-manual DB Awards without overwriting manual edits."""
    from scripts.backfill_award_enrichment import backfill_sector_awards
    from src.core.redis_bus import invalidate_radar_caches

    stats = await backfill_sector_awards(session, dry_run=False, force=force)
    await invalidate_radar_caches()
    try:
        from src.workers.tasks import trigger_background_cache_refresh

        await trigger_background_cache_refresh(
            reason="sector_sync_db",
            refresh_radar=True,
            refresh_feed=False,
            recompute_niche_stats=True,
        )
    except Exception:
        pass
    return {
        "success": True,
        "message": "Synchronisation sectorielle DB terminée.",
        "stats": stats if isinstance(stats, dict) else {},
    }


@router.get("/profiles/sectors/sync/stream")
async def stream_sync_sectors_db_admin(
    force: bool = Query(False),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_platform_admin),
):
    """NDJSON stream running `backfill_sector_awards` with real-time progress and Redis cache invalidation."""
    from scripts.backfill_award_enrichment import backfill_sector_awards
    from src.core.redis_bus import invalidate_radar_caches

    async def _run(emit):
        stats = await backfill_sector_awards(session, dry_run=False, force=force, progress_cb=emit)
        await emit({
            "type": "progress",
            "pct": 98,
            "stage": "Invalidation & préchauffe des caches Radar...",
            "scanned": int(stats.get("processed") or 0),
            "total": int(stats.get("total_candidates") or 0),
        })
        await invalidate_radar_caches()
        try:
            from src.workers.tasks import trigger_background_cache_refresh

            await trigger_background_cache_refresh(
                reason="sector_sync_stream",
                refresh_radar=True,
                refresh_feed=False,
                recompute_niche_stats=True,
            )
        except Exception:
            pass
        return {
            "success": True,
            "message": "Synchronisation sectorielle DB terminée.",
            "stats": stats if isinstance(stats, dict) else {},
        }

    return _stream_ndjson_job(_run, "sync_sectors_db_admin")


@router.get("/profiles/{profile_id}")
async def get_profile_detail(profile_id: str, user: User = Depends(get_current_user)):
    """Returns full details of an authorized sector profile including catalog items and weights."""
    if not user_can_access_profile(user, profile_id):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_id}' pour votre compte.")
    if profile_id.lower().strip() in ("all", "tous", "all_sectors", "*"):
        data = ALL_SECTORS_PROFILE.model_dump()
        data["id"] = "all"
        data["icon"] = "🌐"
        data["is_system_global"] = True
        return data
    try:
        profile = load_profile(profile_id, tenant_id=user.tenant_id)
        data = profile.model_dump()
        data["id"] = profile.profile_id or profile_id
        data["icon"] = profile.icon or DEFAULT_SECTOR_ICONS.get(profile_id, "🏷️")
        return data
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Secteur '{profile_id}' non trouvé")


@router.get("/profiles/{profile_id}/yaml")
async def get_profile_yaml(
    profile_id: str,
    user: User = Depends(require_role(["admin"])),
):
    """Returns the raw YAML file content (tenant override or base template) for the YAML editor."""
    from src.profiles.loader import _tenant_profiles_dir

    clean_slug = _sanitize_slug(profile_id)
    if not clean_slug or clean_slug in ("all", "tous", "all_sectors"):
        raise HTTPException(status_code=400, detail="Profil système sans fichier YAML.")
    tdir = _tenant_profiles_dir(user.tenant_id)
    tenant_yaml = (tdir / f"{clean_slug}.yaml") if tdir else None
    yaml_path = tenant_yaml if (tenant_yaml is not None and tenant_yaml.exists()) else (PROFILES_DIR / f"{clean_slug}.yaml")
    if not yaml_path.exists():
        raise HTTPException(status_code=404, detail=f"Fichier '{clean_slug}.yaml' introuvable")
    prof = load_profile(clean_slug, tenant_id=user.tenant_id)
    return {
        "id": clean_slug,
        "file_name": f"{clean_slug}.yaml",
        "yaml_content": yaml_path.read_text(encoding="utf-8"),
        "profile": prof.model_dump(),
    }


@router.put("/profiles/{profile_id}/yaml")
async def update_profile_raw_yaml(
    profile_id: str,
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin"])),
):
    """Validates and writes raw YAML content into tenant workspace (or template for platform admin)."""
    from scripts.lint_sectors import lint_sector_profile_dict
    from src.core.redis_bus import invalidate_radar_caches
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID

    clean_slug = _sanitize_slug(profile_id)
    if not clean_slug or clean_slug in ("all", "tous", "all_sectors"):
        raise HTTPException(status_code=400, detail="Profil système non modifiable.")
    raw_yaml = payload.get("yaml_content")
    if not isinstance(raw_yaml, str) or not raw_yaml.strip():
        raise HTTPException(status_code=400, detail="Contenu YAML requis.")
    try:
        parsed = yaml.safe_load(raw_yaml)
        if not isinstance(parsed, dict):
            raise ValueError("Le document YAML doit être un objet clé/valeur.")
        if "tenant_id" not in parsed:
            parsed["tenant_id"] = f"{clean_slug}-morocco"
        if "profile_name" not in parsed:
            parsed["profile_name"] = clean_slug.replace("_", " ").title()
        lint_errors, lint_warnings = lint_sector_profile_dict(
            parsed,
            clean_slug,
            other_profiles_dir=PROFILES_DIR,
        )
        if lint_errors:
            raise ValueError(" ; ".join(lint_errors[:5]))
        is_global = bool(user.is_platform_admin and parse_tenant_uuid(user.tenant_id) == DEFAULT_TENANT_ID)
        saved = save_profile(parsed, clean_slug, tenant_id=user.tenant_id, global_template=is_global)
        await _invalidate_profile_and_trigger_prewarm(
            clean_slug,
            tenant_id=user.tenant_id,
            reason="profile_yaml_edit",
            sync_profiles_db=True,
            recompute_niche_stats=False,
        )
        return {
            "success": True,
            "message": f"Fichier {clean_slug}.yaml validé et sauvegardé",
            "lint_warnings": lint_warnings[:10],
            "profile": saved.model_dump(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving raw YAML for {clean_slug}: {e}")
        raise HTTPException(status_code=400, detail=f"YAML invalide : {str(e)}")


@router.patch("/profiles/{profile_id}/status")
async def toggle_profile_status(
    profile_id: str,
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin"])),
):
    """Activates or deactivates a YAML sector profile (`is_active: true/false`) for this tenant."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID

    clean_slug = _sanitize_slug(profile_id)
    if not clean_slug or clean_slug in ("all", "tous", "all_sectors"):
        raise HTTPException(status_code=400, detail="Profil système non modifiable.")
    if "is_active" not in payload:
        raise HTTPException(status_code=400, detail="Le champ 'is_active' est obligatoire.")
    try:
        is_global = bool(user.is_platform_admin and parse_tenant_uuid(user.tenant_id) == DEFAULT_TENANT_ID)
        saved = set_profile_active(clean_slug, bool(payload["is_active"]), tenant_id=user.tenant_id, global_template=is_global)
        await _invalidate_profile_and_trigger_prewarm(
            clean_slug,
            tenant_id=user.tenant_id,
            reason="profile_status_toggle",
            sync_profiles_db=bool(saved.is_active),
            recompute_niche_stats=False,
        )
        state_lbl = "activé" if saved.is_active else "désactivé"
        return {
            "success": True,
            "id": clean_slug,
            "is_active": saved.is_active,
            "message": f"Secteur '{saved.profile_name}' {state_lbl}",
            "profile": saved.model_dump(),
        }
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Secteur '{clean_slug}' introuvable")


@router.put("/profiles/{profile_id}")
async def update_profile_configuration(
    profile_id: str,
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin"])),
):
    """Updates an existing sector profile YAML within tenant scope, preserving existing sections when omitted."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID

    if profile_id.lower().strip() in ("all", "tous", "all_sectors", "*"):
        raise HTTPException(status_code=400, detail="Le profil global 'Tous les Secteurs' est un profil système non modifiable.")
    clean_slug = _sanitize_slug(profile_id)
    try:
        existing_data: Dict[str, Any] = {}
        try:
            existing_data = load_profile(clean_slug, tenant_id=user.tenant_id).model_dump(exclude={"profile_id"})
        except FileNotFoundError:
            existing_data = {}

        merged = dict(existing_data)
        for k, v in payload.items():
            if k not in ("id", "profile_id", "positive_keywords", "negative_keywords"):
                merged[k] = v

        if "tenant_id" not in merged:
            merged["tenant_id"] = f"{clean_slug}-tenant"
        if "profile_name" not in merged:
            merged["profile_name"] = clean_slug.replace("_", " ").title()
        if "macro_filters" not in merged:
            merged["macro_filters"] = dict(_DEFAULT_MACRO_FILTERS)
        if "catalog" not in merged:
            merged["catalog"] = []
        if "negative_constraints" not in merged:
            merged["negative_constraints"] = {"keywords": [], "disallowed_buyer_types": []}
        if "scoring_weights" not in merged:
            merged["scoring_weights"] = dict(_DEFAULT_SCORING_WEIGHTS)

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
            merged["catalog"] = [custom_item] + [
                c for c in merged.get("catalog", []) if isinstance(c, dict) and c.get("id") != "user_priority_focus"
            ]

        if "negative_keywords" in payload:
            merged["negative_constraints"]["keywords"] = _split_kws(payload.get("negative_keywords"))

        from src.profiles.validator import deduplicate_profile_dictionary, validate_profile_dictionary

        merged = deduplicate_profile_dictionary(merged)
        dict_errors = validate_profile_dictionary(merged)
        if dict_errors:
            raise HTTPException(status_code=422, detail=dict_errors[0])

        is_global = bool(user.is_platform_admin and parse_tenant_uuid(user.tenant_id) == DEFAULT_TENANT_ID)
        saved = save_profile(merged, clean_slug, tenant_id=user.tenant_id, global_template=is_global)
        await _invalidate_profile_and_trigger_prewarm(
            clean_slug,
            tenant_id=user.tenant_id,
            reason="profile_config_edit",
            sync_profiles_db=True,
            recompute_niche_stats=False,
        )

        return {
            "success": True,
            "message": f"Secteur '{saved.profile_name}' mis à jour avec succès",
            "profile": saved.model_dump(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating profile {profile_id}: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail=f"Erreur mise à jour secteur: {str(e)}")


@router.post("/profiles")
async def create_new_sector_profile(
    payload: Dict[str, Any],
    user: User = Depends(require_role(["admin"])),
):
    """Creates a new sector YAML profile scoped to the caller's tenant (or global if platform admin on default)."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID
    from src.profiles.loader import _tenant_profiles_dir

    name = (payload.get("profile_name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Le nom du secteur est obligatoire")

    slug = _sanitize_slug(payload.get("id") or "") or _sanitize_slug(name)
    if not slug or slug in ("all", "tous", "all_sectors"):
        slug = f"sector_{int(datetime.now().timestamp())}"

    is_global = bool(user.is_platform_admin and parse_tenant_uuid(user.tenant_id) == DEFAULT_TENANT_ID)
    tdir = _tenant_profiles_dir(user.tenant_id)
    target_path = (PROFILES_DIR / f"{slug}.yaml") if (is_global or tdir is None) else (tdir / f"{slug}.yaml")
    if target_path.exists() and not payload.get("overwrite"):
        raise HTTPException(status_code=409, detail=f"Le fichier '{slug}.yaml' existe déjà. Choisissez un autre identifiant.")

    template_id = (payload.get("template_profile_id") or "").strip()
    base_data: Dict[str, Any] = {}
    if template_id and template_id not in ("none", "blank", "all"):
        try:
            tmpl = load_profile(template_id, tenant_id=user.tenant_id)
            base_data = tmpl.model_dump(exclude={"profile_id"})
        except FileNotFoundError:
            base_data = {}

    is_active = bool(payload["is_active"]) if "is_active" in payload else True

    default_radar = dict(base_data.get("radar") or {})
    incoming_radar = payload.get("radar") if isinstance(payload.get("radar"), dict) else {}
    radar_kws = _split_kws(incoming_radar.get("keywords")) or _split_kws(payload.get("positive_keywords")) or list(default_radar.get("keywords") or [])
    radar_payload = {
        "enabled": incoming_radar.get("enabled", default_radar.get("enabled", True)),
        "display_label": incoming_radar.get("display_label") or name,
        "short_label": incoming_radar.get("short_label") or (name[:22].strip()),
        "order": int(incoming_radar.get("order", default_radar.get("order", 150))),
        "legacy_aliases": list(incoming_radar.get("legacy_aliases") or []),
        "keywords": radar_kws,
    }

    profile_payload: Dict[str, Any] = {
        "version": base_data.get("version", "1.0"),
        "tenant_id": payload.get("tenant_id") or f"{slug}-morocco",
        "profile_name": name,
        "is_active": is_active,
        "icon": payload.get("icon") or base_data.get("icon") or "🏷️",
        "description": payload.get("description") or base_data.get("description") or f"Profil sectoriel : {name}",
        "contact_email": payload.get("contact_email") or base_data.get("contact_email") or "contact@morocco-procure.ma",
        "scoring_mode": payload.get("scoring_mode") or base_data.get("scoring_mode") or "cascade_only",
        "macro_filters": payload.get("macro_filters") or base_data.get("macro_filters") or dict(_DEFAULT_MACRO_FILTERS),
        "catalog": payload.get("catalog") if "catalog" in payload else list(base_data.get("catalog") or []),
        "negative_constraints": payload.get("negative_constraints") or base_data.get("negative_constraints") or {
            "keywords": [],
            "disallowed_buyer_types": [],
        },
        "scoring_weights": payload.get("scoring_weights") or base_data.get("scoring_weights") or dict(_DEFAULT_SCORING_WEIGHTS),
        "pricing_defaults": payload.get("pricing_defaults") or base_data.get("pricing_defaults") or dict(_DEFAULT_PRICING),
        "radar": radar_payload,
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
    elif not profile_payload["catalog"]:
        starter_kws = [w for w in re.split(r"[\s,;&/]+", name.lower()) if len(w) >= 3]
        profile_payload["catalog"] = [{
            "id": "core_scope",
            "label": name,
            "weight": 1.0,
            "synonyms_fr": starter_kws or [name.lower()],
            "synonyms_ar": [],
            "technical_keywords": [],
        }]

    neg_kws = _split_kws(payload.get("negative_keywords"))
    if neg_kws:
        existing_neg = list(profile_payload["negative_constraints"].get("keywords") or [])
        for kw in neg_kws:
            if kw not in existing_neg:
                existing_neg.append(kw)
        profile_payload["negative_constraints"]["keywords"] = existing_neg

    try:
        saved = save_profile(profile_payload, slug, tenant_id=user.tenant_id, global_template=is_global)
        await _invalidate_profile_and_trigger_prewarm(
            slug,
            tenant_id=user.tenant_id,
            reason="profile_create",
            sync_profiles_db=True,
            recompute_niche_stats=False,
        )
        return {
            "success": True,
            "message": f"Nouveau secteur '{saved.profile_name}' créé ({slug}.yaml)",
            "profile_id": slug,
            "file_name": f"{slug}.yaml",
            "is_active": saved.is_active,
            "profile": saved.model_dump(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating profile: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail=f"Erreur création secteur: {str(e)}")


@router.delete("/profiles/{profile_id}")
async def remove_sector_profile(
    profile_id: str,
    user: User = Depends(require_role(["admin"])),
):
    """Deletes a custom sector profile inside tenant workspace (or global custom YAML for platform admin)."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID

    protected = {"all", "it_hardware", "software_data", "cctv_security"}
    if profile_id in protected:
        raise HTTPException(status_code=403, detail="Les secteurs standards du système ne peuvent pas être supprimés")

    is_global = bool(user.is_platform_admin and parse_tenant_uuid(user.tenant_id) == DEFAULT_TENANT_ID)
    success = delete_profile(profile_id, tenant_id=user.tenant_id, global_template=is_global)
    if not success:
        raise HTTPException(status_code=404, detail=f"Secteur '{profile_id}' introuvable")
    await _invalidate_profile_and_trigger_prewarm(
        profile_id,
        tenant_id=user.tenant_id,
        reason="profile_delete",
        sync_profiles_db=False,
        recompute_niche_stats=False,
    )

    return {"success": True, "message": f"Secteur '{profile_id}' supprimé avec succès"}
