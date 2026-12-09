"""Interactive Tender Preparation Engine (BDC & AO) under Moroccan Decree 2-22-431."""

import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from src.config.settings import settings

logger = logging.getLogger(__name__)

PREPARATIONS_FALLBACK_DIR = Path("data/preparations")


def _new_id(prefix: str = "it") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def build_linkedin_search_url(
    role: str,
    diploma: str = "",
    location: str = "Maroc",
    extra_keywords: str = "",
) -> str:
    """Builds a targeted LinkedIn People search URL to source permanent or freelance profiles."""
    terms = [t.strip() for t in [role, diploma, extra_keywords, location] if t and t.strip()]
    query = " ".join(terms[:6]) or "Ingénieur Maroc"
    return f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(query)}"


def build_supplier_search_links(designation: str, specs: str = "") -> Dict[str, str]:
    """Builds one-click supplier sourcing search URLs (Morocco + International B2B)."""
    clean_name = re.sub(r"\s+", " ", (designation or "").strip())[:90]
    short_spec = re.sub(r"\s+", " ", (specs or "").strip())[:50]
    q_ma = f"{clean_name} fournisseur grossiste Maroc".strip()
    q_tech = f"{clean_name} {short_spec} fiche technique prix".strip()
    return {
        "google_morocco": f"https://www.google.com/search?q={quote_plus(q_ma)}",
        "google_datasheet": f"https://www.google.com/search?q={quote_plus(q_tech)}",
        "alibaba": f"https://www.alibaba.com/trade/search?SearchText={quote_plus(clean_name)}",
    }


def load_prep_fallback(portal_id: int) -> Optional[Dict[str, Any]]:
    path = PREPARATIONS_FALLBACK_DIR / f"prep_{portal_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"Failed to load fallback prep for #{portal_id}: {exc}")
        return None


def save_prep_fallback(portal_id: int, payload: Dict[str, Any]) -> None:
    try:
        PREPARATIONS_FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
        path = PREPARATIONS_FALLBACK_DIR / f"prep_{portal_id}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    except Exception as exc:
        logger.warning(f"Failed to save fallback prep for #{portal_id}: {exc}")


def _extract_heuristic_profiles(text_blob: str, location: str) -> List[Dict[str, Any]]:
    """Extracts likely required human roles / CVs from tender/DCE text."""
    patterns = [
        (r"chef\s+de\s+projet", "Chef de Projet", "Bac+5 / Ingénieur", 5),
        (r"ing[ée]nieur\s+(?:en\s+)?(?:r[ée]seau|syst[èe]me|cloud|data|ia|g[ée]nie\s+civil|[ée]lectricit[ée]|informatique)?", "Ingénieur Spécialisé", "Diplôme d'Ingénieur (Bac+5)", 3),
        (r"d[ée]veloppeur|full[\s-]?stack|devops", "Développeur / DevOps", "Bac+3 / Bac+5 Informatique", 3),
        (r"technicien\s+(?:sup[ée]rieur|sp[ée]cialis[ée]|installation|maintenance)?", "Technicien Spécialisé", "Bac+2 / DTS / ISTA", 2),
        (r"expert\s+(?:cybers[ée]curit[ée]|m[ée]trologie|qualit[ée]|audit|[ée]nergie)?", "Expert Consultant", "Master / Ingénieur + Certifications", 5),
        (r"conducteur\s+(?:de\s+)?travaux", "Conducteur de Travaux", "Technicien Supérieur / Ingénieur", 4),
    ]
    found: List[Dict[str, Any]] = []
    seen_roles = set()
    low = (text_blob or "").lower()
    for pat, label, diploma, years in patterns:
        m = re.search(pat, low)
        if m:
            matched_phrase = m.group(0).strip().title()
            role_title = matched_phrase if len(matched_phrase) > 5 else label
            if role_title.lower() in seen_roles:
                continue
            seen_roles.add(role_title.lower())
            found.append({
                "id": _new_id("cv"),
                "role": role_title,
                "requirement": f"Profil identifié dans l'avis/CPS ({matched_phrase})",
                "min_years": years,
                "diploma": diploma,
                "source_mode": "freelance_to_find",
                "candidate_name": "",
                "candidate_rate_mad": 0.0,
                "linkedin_query": build_linkedin_search_url(role_title, diploma, location or "Maroc"),
                "cv_ready": False,
                "notes": "",
            })
    return found[:8]


def _extract_heuristic_equipment(text_blob: str) -> List[Dict[str, Any]]:
    """Extracts likely equipment / hardware / vehicle / tool requirements mentioned in CPS/title."""
    patterns = [
        (r"camion|fourgon|v[ée]hicule\s+utilitaire", "Véhicule utilitaire / Transport livraison"),
        (r"nacelle|[ée]chafaudage", "Échafaudage / Nacelle élévatrice"),
        (r"valise\s+de\s+test|analyseur\s+r[ée]seau|certificateur\s+fluke|multim[èe]tre\s+calibr[ée]", "Appareil de test & mesure calibré"),
        (r"poste\s+[àa]\s+souder|groupe\s+[ée]lectrog[èe]ne", "Outillage de chantier / Groupe électrogène"),
        (r"serveur\s+de\s+sauvegarde|licence\s+logicielle|environnement\s+staging", "Infrastructure / Licences de test & déploiement"),
    ]
    found: List[Dict[str, Any]] = []
    low = (text_blob or "").lower()
    for pat, label in patterns:
        if re.search(pat, low):
            found.append({
                "id": _new_id("eq"),
                "name": label,
                "specs": "Mentionné dans l'objet / descriptif technique",
                "quantity": 1,
                "source_mode": "rent_or_buy",
                "supplier_name": "",
                "unit_cost_ht": 0.0,
                "notes": "",
            })
    return found[:6]


def build_initial_preparation(
    tender: Any,
    ao_detail: Optional[Any] = None,
    dce_text_blob: str = "",
) -> Dict[str, Any]:
    """Builds a domain-complete initial Moroccan procurement checklist & sourcing plan."""
    source_type = (getattr(tender, "source_type", None) or "bdc").lower()
    location = getattr(tender, "execution_location", None) or "Maroc"
    title = getattr(tender, "title", None) or ""
    line_items = list(getattr(tender, "line_items", None) or [])

    caution_mad = float(getattr(ao_detail, "caution_provisoire_mad", 0) or 0) if ao_detail else 0.0
    visite_oblig = bool(getattr(ao_detail, "visite_obligatoire", False)) if ao_detail else False
    visite_date = getattr(ao_detail, "visite_date", None) if ao_detail else None
    lots = list(getattr(ao_detail, "lots", None) or []) if ao_detail else []

    checklist: List[Dict[str, Any]] = []
    if source_type == "ao":
        checklist = [
            {
                "id": _new_id("chk"),
                "category": "technique",
                "title": "Télécharger & lire intégralement RC, CPS et BPDE",
                "description": "Vérifier critères d'évaluation, variantes autorisées, délais d'exécution et clauses de pénalité.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "terrain",
                "title": f"Visite des lieux {'OBLIGATOIRE' if visite_oblig else '(vérifier si obligatoire dans RC)'}",
                "description": f"Date connue : {visite_date or 'Vérifier Art. RC'}. Conserver l'attestation de visite signée.",
                "blocking": bool(visite_oblig),
                "status": "todo" if visite_oblig else "in_progress",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "title": "Dossier Administratif : Déclaration sur l'Honneur + Pouvoirs",
                "description": "Déclaration sur l'honneur conforme Décret 2-22-431, statuts / pouvoir du signataire si nécessaire.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "title": "Attestation Fiscale, CNSS (< 1 an) & Extrait RC modèle J",
                "description": "Contrôler la date de validité (attestation fiscale & CNSS datant de moins d'un an).",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "title": f"Caution Provisoire ({int(caution_mad):,} DH)" if caution_mad else "Caution Provisoire (vérifier montant RC)",
                "description": "Demander l'attestation de caution bancaire ou versement CDG par lot avant la date limite.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "technique",
                "title": "Dossier Technique : Note méthodologique, CVs, Matériel & Références",
                "description": "Aligner CVs (diplômes légalisés/CNSS si requis), fiches matériel et attestations de bonne exécution.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "technique",
                "title": "Dossier Additif / Échantillons / Catalogues (si exigé par RC)",
                "description": "Fiches techniques constructeurs, certificats ISO/agréments ou dépôt d'échantillons avant séance.",
                "blocking": False,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "title": "Offre Financière : BPDE chiffré + Acte d'Engagement concordant",
                "description": "Vérifier calcul HT/TVA/TTC, montants en chiffres et en lettres, et positionnement vs seuils Décret 2-22-431.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "title": "Dépôt électronique sur marchespublics.gov.ma (Barid eSign)",
                "description": "Vérifier validité clé de signature électronique & téléverser plis au moins 4h avant l'ouverture.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
        ]
    else:
        checklist = [
            {
                "id": _new_id("chk"),
                "category": "technique",
                "title": "Analyser spécifications articles & pièces jointes (CPS / Fiche technique)",
                "description": "Valider tolérances techniques, marques/équivalences, délais de livraison et garantie exigée.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "title": "Sourcer prix fournisseurs / grossistes & vérifier stock disponible",
                "description": "Obtenir au moins 1 à 2 devis fournisseurs fermes incluant transport & installation sur site.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "title": "Vérifier plafond BDC Art. 91 (≤ 500 000 DH TTC) & capacité acheteur",
                "description": "S'assurer que votre devis TTC ne dépasse pas 500 000 DH TTC et que l'acheteur a de la marge Art. 91.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "title": "Générer Devis Chiffré & Déclaration sur l'Honneur",
                "description": "Exporter le devis conforme au bordereau avec cachet, signature, ICE, RC, CNSS et délais.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "title": "Pièces administratives à jour (Attestation Fiscale, CNSS, RC)",
                "description": "Garder copies PDF valides prêtes en cas d'attribution (Art. 91 TGR).",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "title": "Dépôt du devis sur marchespublics.gov.ma avant clôture",
                "description": "Saisir prix unitaires HT + joindre devis PDF si autorisé avant date & heure limite.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
        ]

    sourcing_items: List[Dict[str, Any]] = []
    if line_items:
        for idx, li in enumerate(line_items, start=1):
            des = getattr(li, "designation", None) or getattr(li, "title", None) or f"Article #{idx}"
            specs = getattr(li, "technical_specs", None) or ""
            qty = float(getattr(li, "quantity", None) or 1.0)
            unit = getattr(li, "unit", None) or "U"
            tva = float(getattr(li, "tva_rate", None) or 20.0)
            sourcing_items.append({
                "id": _new_id("src"),
                "item_order": getattr(li, "item_order", idx) or idx,
                "designation": des,
                "specs": specs,
                "unit": unit,
                "quantity": qty,
                "tva_rate": tva,
                "source_mode": "to_source",
                "supplier_name": "",
                "supplier_url": "",
                "buy_price_ht": 0.0,
                "margin_pct": 25.0,
                "sell_price_ht": 0.0,
                "search_links": build_supplier_search_links(des, specs),
                "notes": "",
            })
    elif lots:
        for idx, lot in enumerate(lots, start=1):
            l_title = lot.get("title") or f"Lot {lot.get('lot_num', idx)}"
            est = float(lot.get("estimation_mad") or 0)
            sourcing_items.append({
                "id": _new_id("src"),
                "item_order": idx,
                "designation": l_title,
                "specs": f"Lot {lot.get('lot_num', idx)}",
                "unit": "Forfait",
                "quantity": 1.0,
                "tva_rate": 20.0,
                "source_mode": "to_source",
                "supplier_name": "",
                "supplier_url": "",
                "buy_price_ht": round(est / 1.5, 2) if est > 0 else 0.0,
                "margin_pct": 20.0,
                "sell_price_ht": round((est / 1.5) * 1.2, 2) if est > 0 else 0.0,
                "search_links": build_supplier_search_links(l_title, ""),
                "notes": f"Estimation administration : {round(est):,} DH" if est > 0 else "",
            })
    else:
        sourcing_items.append({
            "id": _new_id("src"),
            "item_order": 1,
            "designation": title[:160] or "Prestation principale du marché",
            "specs": "À détailler selon CPS / BPDE",
            "unit": "Forfait",
            "quantity": 1.0,
            "tva_rate": 20.0,
            "source_mode": "to_source",
            "supplier_name": "",
            "supplier_url": "",
            "buy_price_ht": 0.0,
            "margin_pct": 25.0,
            "sell_price_ht": 0.0,
            "search_links": build_supplier_search_links(title, ""),
            "notes": "",
        })

    combined_text = "\n".join([
        title,
        " ".join((getattr(li, "designation", "") or "") + " " + (getattr(li, "technical_specs", "") or "") for li in line_items),
        dce_text_blob or "",
    ])
    profiles_needed = _extract_heuristic_profiles(combined_text, location)
    equipment_needed = _extract_heuristic_equipment(combined_text)

    return {
        "portal_id": getattr(tender, "portal_id", 0),
        "source_type": source_type,
        "checklist": checklist,
        "sourcing_items": sourcing_items,
        "profiles_needed": profiles_needed,
        "equipment_needed": equipment_needed,
        "analysis_meta": {
            "mode": "deterministic",
            "caution_provisoire_mad": caution_mad,
            "visite_obligatoire": visite_oblig,
            "visite_date": visite_date,
            "references_requises": getattr(ao_detail, "references_requises", None) if ao_detail else None,
            "dce_extracted": bool(dce_text_blob and len(dce_text_blob.strip()) > 50),
        },
        "notes": "",
    }


def normalize_financials(sourcing_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Computes live cost, selling HT/TTC, margin MAD & % across all sourcing lines."""
    total_cost_ht = 0.0
    total_sell_ht = 0.0
    total_sell_ttc = 0.0
    ready_count = 0

    for item in sourcing_items or []:
        qty = float(item.get("quantity") or 0)
        buy = float(item.get("buy_price_ht") or 0)
        margin_pct = float(item.get("margin_pct") if item.get("margin_pct") is not None else 25.0)
        tva = float(item.get("tva_rate") if item.get("tva_rate") is not None else 20.0)

        # Prefer explicit sell_price_ht when user sets custom price > 0 and buy == 0
        explicit_sell = float(item.get("sell_price_ht") or 0)
        if buy > 0:
            unit_sell_ht = round(buy * (1.0 + margin_pct / 100.0), 2)
            item["sell_price_ht"] = unit_sell_ht
        else:
            unit_sell_ht = explicit_sell

        line_cost = qty * buy
        line_sell_ht = qty * unit_sell_ht
        line_sell_ttc = line_sell_ht * (1.0 + tva / 100.0)

        total_cost_ht += line_cost
        total_sell_ht += line_sell_ht
        total_sell_ttc += line_sell_ttc

        if item.get("source_mode") in ("stock", "quoted", "ordered") or unit_sell_ht > 0:
            ready_count += 1

    margin_mad = total_sell_ht - total_cost_ht
    margin_pct_weighted = (margin_mad / total_cost_ht * 100.0) if total_cost_ht > 0 else 0.0
    return {
        "total_cost_ht": round(total_cost_ht, 2),
        "total_sell_ht": round(total_sell_ht, 2),
        "total_sell_ttc": round(total_sell_ttc, 2),
        "margin_mad": round(margin_mad, 2),
        "margin_pct": round(margin_pct_weighted, 1),
        "sourcing_ready_count": ready_count,
        "sourcing_total_count": len(sourcing_items or []),
    }


def sync_pricing_override_to_sourcing(
    sourcing_items: List[Dict[str, Any]],
    pricing_override: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Applies Annexe A pricing_override onto sourcing_items and recomputes sell prices."""
    s_items = [dict(si) for si in (sourcing_items or [])]
    if not pricing_override or not isinstance(pricing_override, dict):
        return s_items

    raw_costs = pricing_override.get("line_costs_ht") or {}
    line_costs = {str(k): v for k, v in raw_costs.items()}
    target_margin = pricing_override.get("target_margin_pct")
    tva_rate = pricing_override.get("tva_rate")
    use_zero_fallback = len(s_items) == 1 and "0" in line_costs

    for idx, si in enumerate(s_items):
        key = str(si.get("item_order") or (idx + 1))
        buy_val = line_costs.get(key)
        if buy_val is None and use_zero_fallback:
            buy_val = line_costs.get("0")

        if buy_val is not None:
            si["buy_price_ht"] = round(float(buy_val), 2)
            if si["buy_price_ht"] > 0 and si.get("source_mode") in (None, "", "to_source"):
                si["source_mode"] = "quoted"
        if target_margin is not None:
            si["margin_pct"] = float(target_margin)
        if tva_rate is not None:
            si["tva_rate"] = float(tva_rate)

    normalize_financials(s_items)
    return s_items


def sync_sourcing_to_pricing_override(
    sourcing_items: List[Dict[str, Any]],
    analysis_meta: Optional[Dict[str, Any]],
    has_line_items: bool = True,
) -> Dict[str, Any]:
    """Syncs edited sourcing_items buy prices/margins back into analysis_meta['pricing_override']."""
    meta = dict(analysis_meta or {})
    s_items = list(sourcing_items or [])
    if not s_items:
        return meta

    existing_ov = dict(meta.get("pricing_override") or {})
    existing_costs = dict(existing_ov.get("line_costs_ht") or {})
    use_zero_key = len(s_items) == 1 and ("0" in existing_costs or not has_line_items)

    new_costs: Dict[str, float] = {}
    for idx, si in enumerate(s_items):
        buy = float(si.get("buy_price_ht") or 0)
        key = "0" if use_zero_key else str(si.get("item_order") or (idx + 1))
        if buy > 0:
            new_costs[key] = round(buy, 2)

    if not existing_ov and not new_costs:
        return meta

    existing_ov["line_costs_ht"] = new_costs
    if "logistics_cost_mad" not in existing_ov:
        existing_ov["logistics_cost_mad"] = 0.0
    if s_items[0].get("margin_pct") is not None:
        existing_ov["target_margin_pct"] = float(s_items[0]["margin_pct"])
    if s_items[0].get("tva_rate") is not None:
        existing_ov["tva_rate"] = float(s_items[0]["tva_rate"])

    meta["pricing_override"] = existing_ov
    return meta


def compute_readiness(
    prep: Dict[str, Any],
    company_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calculates 0-100% preparation confidence and lists remaining blockers."""
    checklist = [c for c in (prep.get("checklist") or []) if c.get("status") != "na"]
    sourcing = prep.get("sourcing_items") or []
    profiles = prep.get("profiles_needed") or []
    equipment = prep.get("equipment_needed") or []
    source_type = (prep.get("source_type") or "bdc").lower()

    chk_done = sum(1 for c in checklist if c.get("status") == "done")
    chk_total = len(checklist) or 1
    chk_blocking_open = [c for c in checklist if c.get("blocking") and c.get("status") != "done"]

    fin = normalize_financials(sourcing)
    src_total = max(1, len(sourcing))
    src_done = fin["sourcing_ready_count"]

    cv_total = len(profiles)
    cv_done = sum(1 for p in profiles if p.get("cv_ready") or p.get("source_mode") in ("internal", "sourced"))

    eq_total = len(equipment)
    eq_done = sum(1 for e in equipment if e.get("source_mode") in ("owned", "sourced"))

    # Weighted readiness across active workstreams
    weights: List[tuple[float, float]] = [
        (0.45, chk_done / chk_total),
        (0.35, src_done / src_total if sourcing else 1.0),
        (0.12, cv_done / cv_total if cv_total > 0 else 1.0),
        (0.08, eq_done / eq_total if eq_total > 0 else 1.0),
    ]
    confidence_pct = round(sum(w * r for w, r in weights) * 100.0)

    blockers: List[str] = []
    for c in chk_blocking_open:
        blockers.append(f"Checklist : {c.get('title')}")
    unpriced = [s.get("designation") for s in sourcing if float(s.get("sell_price_ht") or 0) <= 0]
    if unpriced:
        blockers.append(f"Chiffrage manquant sur {len(unpriced)} article(s) (ex: {(unpriced[0] or '')[:45]})")
    missing_cvs = [p.get("role") for p in profiles if not (p.get("cv_ready") or p.get("source_mode") in ("internal", "sourced"))]
    if missing_cvs:
        blockers.append(f"{len(missing_cvs)} profil(s) / CV à sourcer ({missing_cvs[0]})")

    exceeds_art91 = source_type == "bdc" and fin["total_sell_ttc"] > 500000.0
    if exceeds_art91:
        blockers.append("Alerte Art. 91 : Total Devis TTC dépasse 500 000 DH")

    missing_company_fields: List[str] = []
    if company_profile is not None:
        required_legal = [
            ("raison_social", "Raison sociale"),
            ("ice", "ICE"),
            ("rc", "Registre Commerce (RC)"),
            ("cnss", "CNSS"),
            ("patente", "Patente"),
        ]
        for key, label in required_legal:
            if not str(company_profile.get(key) or "").strip():
                missing_company_fields.append(label)

    return {
        "confidence_pct": min(100, max(0, confidence_pct)),
        "is_ready_to_submit": len(blockers) == 0,
        "blocking_count": len(blockers),
        "blockers": blockers,
        "checklist_done": chk_done,
        "checklist_total": len(checklist),
        "cv_done": cv_done,
        "cv_total": cv_total,
        "eq_done": eq_done,
        "eq_total": eq_total,
        "exceeds_art91": exceeds_art91,
        "missing_company_fields": missing_company_fields,
        "financials": fin,
    }


def build_preparation_extraction_prompt(
    tender: Any,
    ao_detail: Optional[Any] = None,
    dce_text_block: str = "",
) -> str:
    """Builds a structured JSON extraction prompt for either in-app LLM or external AI paste-back."""
    line_items = list(getattr(tender, "line_items", None) or [])
    items_txt = "\n".join(
        f"- #{getattr(li, 'item_order', i)}: {getattr(li, 'designation', '')} | Specs: {getattr(li, 'technical_specs', '')} | Qté: {getattr(li, 'quantity', 1)} {getattr(li, 'unit', 'U')}"
        for i, li in enumerate(line_items, start=1)
    ) or "Aucun article structuré."

    return f"""Tu es un Expert Senior des Marchés Publics Marocains (Décret n° 2-22-431).
Analyse cette consultation et extrais un JSON STRICTEMENT VALIDE (sans texte hors JSON) pour aider le soumissionnaire à tout préparer à 100% (produits à acheter/sourcer, profils/CVs à trouver même en freelance, matériel requis, et checklist pièces exactes).

MÉTADONNÉES:
- Portail ID: {getattr(tender, 'portal_id', '')}
- Type: {(getattr(tender, 'source_type', 'bdc') or 'bdc').upper()}
- Référence: {getattr(tender, 'reference', '')}
- Objet: {getattr(tender, 'title', '')}
- Lieu: {getattr(tender, 'execution_location', 'Maroc')}
- Estimation: {getattr(ao_detail, 'estimation_mad', None) if ao_detail else 'Non précisée'}
- Caution provisoire: {getattr(ao_detail, 'caution_provisoire_mad', None) if ao_detail else 'Non précisée'}

ARTICLES CONNUS:
{items_txt}

EXTRAITS DCE / CPS / RC:
{(dce_text_block or 'Aucun texte DCE extrait — base-toi sur l objet, les articles et le Décret 2-22-431.')[:28000]}

SCHEMA JSON ATTENDU:
{{
  "checklist": [
    {{"category": "admin|technique|financier|terrain", "title": "...", "description": "...", "blocking": true}}
  ],
  "sourcing_items": [
    {{"designation": "...", "specs": "...", "unit": "U", "quantity": 1, "estimated_buy_price_ht": 0, "sourcing_tip": "où chercher au Maroc / mots-clés"}}
  ],
  "profiles_needed": [
    {{"role": "...", "diploma": "...", "min_years": 3, "requirement": "...", "linkedin_keywords": "ex: Ingénieur Réseau Cisco Maroc"}}
  ],
  "equipment_needed": [
    {{"name": "...", "specs": "...", "quantity": 1}}
  ]
}}"""


def merge_extracted_requirements(
    current_prep: Dict[str, Any],
    extracted_json: Dict[str, Any],
    location: str = "Maroc",
    mode: str = "ai",
) -> Dict[str, Any]:
    """Merges structured AI/JSON extraction into an existing preparation without wiping user progress."""
    updated = dict(current_prep)

    # Checklist: keep existing items & append newly discovered requirements not already titled similarly
    existing_chk = list(updated.get("checklist") or [])
    seen_chk = {re.sub(r"\W+", "", (c.get("title") or "").lower())[:36] for c in existing_chk}
    for row in extracted_json.get("checklist") or []:
        t = (row.get("title") or "").strip()
        key = re.sub(r"\W+", "", t.lower())[:36]
        if t and key not in seen_chk:
            seen_chk.add(key)
            cat = row.get("category") if row.get("category") in ("admin", "technique", "financier", "terrain") else "technique"
            existing_chk.append({
                "id": _new_id("chk"),
                "category": cat,
                "title": t,
                "description": (row.get("description") or "").strip(),
                "blocking": bool(row.get("blocking", True)),
                "status": "todo",
                "owner": "",
                "notes": "",
            })
    updated["checklist"] = existing_chk

    # Sourcing items: enrich prices/notes on existing or add new items if list had only generic placeholder
    existing_src = list(updated.get("sourcing_items") or [])
    for idx, row in enumerate(extracted_json.get("sourcing_items") or []):
        des = (row.get("designation") or "").strip()
        if not des:
            continue
        specs = (row.get("specs") or "").strip()
        est_buy = float(row.get("estimated_buy_price_ht") or 0)
        tip = (row.get("sourcing_tip") or "").strip()
        matched = False
        for ex in existing_src:
            if des.lower()[:25] in (ex.get("designation") or "").lower() or (ex.get("designation") or "").lower()[:25] in des.lower():
                if tip and not ex.get("notes"):
                    ex["notes"] = tip
                if est_buy > 0 and float(ex.get("buy_price_ht") or 0) <= 0:
                    ex["buy_price_ht"] = est_buy
                matched = True
                break
        if not matched:
            existing_src.append({
                "id": _new_id("src"),
                "item_order": len(existing_src) + 1,
                "designation": des,
                "specs": specs,
                "unit": row.get("unit") or "U",
                "quantity": float(row.get("quantity") or 1),
                "tva_rate": 20.0,
                "source_mode": "to_source",
                "supplier_name": "",
                "supplier_url": "",
                "buy_price_ht": est_buy,
                "margin_pct": 25.0,
                "sell_price_ht": round(est_buy * 1.25, 2) if est_buy > 0 else 0.0,
                "search_links": build_supplier_search_links(des, specs),
                "notes": tip,
            })
    updated["sourcing_items"] = existing_src

    # Profiles / CVs needed
    existing_cvs = list(updated.get("profiles_needed") or [])
    seen_cvs = {(c.get("role") or "").strip().lower() for c in existing_cvs}
    for row in extracted_json.get("profiles_needed") or []:
        role = (row.get("role") or "").strip()
        if not role or role.lower() in seen_cvs:
            continue
        seen_cvs.add(role.lower())
        diploma = (row.get("diploma") or "").strip()
        kw = (row.get("linkedin_keywords") or role).strip()
        existing_cvs.append({
            "id": _new_id("cv"),
            "role": role,
            "requirement": (row.get("requirement") or "").strip(),
            "min_years": int(row.get("min_years") or 3),
            "diploma": diploma,
            "source_mode": "freelance_to_find",
            "candidate_name": "",
            "candidate_rate_mad": 0.0,
            "linkedin_query": build_linkedin_search_url(kw, diploma, location),
            "cv_ready": False,
            "notes": "",
        })
    updated["profiles_needed"] = existing_cvs

    # Equipment needed
    existing_eq = list(updated.get("equipment_needed") or [])
    seen_eq = {(e.get("name") or "").strip().lower() for e in existing_eq}
    for row in extracted_json.get("equipment_needed") or []:
        name = (row.get("name") or "").strip()
        if not name or name.lower() in seen_eq:
            continue
        seen_eq.add(name.lower())
        existing_eq.append({
            "id": _new_id("eq"),
            "name": name,
            "specs": (row.get("specs") or "").strip(),
            "quantity": int(row.get("quantity") or 1),
            "source_mode": "rent_or_buy",
            "supplier_name": "",
            "unit_cost_ht": 0.0,
            "notes": "",
        })
    updated["equipment_needed"] = existing_eq

    meta = dict(updated.get("analysis_meta") or {})
    meta["mode"] = mode
    updated["analysis_meta"] = meta
    return updated


def parse_json_payload(raw_text: str) -> Dict[str, Any]:
    """Parses raw JSON or fenced ```json ... ``` LLM output cleanly."""
    text = (raw_text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start:end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Extracted JSON must be an object.")
    return data


async def extract_preparation_with_ai(
    tender: Any,
    ao_detail: Optional[Any] = None,
    dce_text_block: str = "",
) -> tuple[Optional[Dict[str, Any]], str]:
    """
    Runs server-side AI extraction if GEMINI_API_KEY or OPENAI_API_KEY is configured.
    Returns (parsed_json_or_none, provider_label).
    """
    prompt = build_preparation_extraction_prompt(tender, ao_detail, dce_text_block)

    if settings.gemini_api_key:
        try:
            from google import genai
            client = genai.Client(api_key=settings.gemini_api_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
            )
            return parse_json_payload(getattr(resp, "text", "") or ""), "gemini"
        except Exception as exc:
            logger.warning(f"Gemini preparation extraction failed: {exc}")

    if settings.openai_api_key:
        try:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(api_key=settings.openai_api_key)
            resp = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
                temperature=0.2,
            )
            content = resp.choices[0].message.content or "{}"
            return parse_json_payload(content), "openai"
        except Exception as exc:
            logger.warning(f"OpenAI preparation extraction failed: {exc}")

    return None, "no_api_key"
