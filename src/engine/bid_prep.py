"""Interactive Tender Preparation Engine (BDC & AO) under Moroccan Decree 2-22-431."""

import hashlib
import json
import logging
import re
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from src.config.settings import settings

GENERATOR_VERSION = "2026.12.1"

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


def _tenant_prep_dir(tenant_id: Optional[object] = None) -> Path:
    from src.core.tenant_context import tenant_scoped_dir
    return tenant_scoped_dir(PREPARATIONS_FALLBACK_DIR, tenant_id)


def load_prep_fallback(portal_id: int, tenant_id: Optional[object] = None) -> Optional[Dict[str, Any]]:
    path = _tenant_prep_dir(tenant_id) / f"prep_{portal_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"Failed to load fallback prep for #{portal_id}: {exc}")
        return None


def save_prep_fallback(portal_id: int, payload: Dict[str, Any], tenant_id: Optional[object] = None) -> None:
    try:
        base_dir = _tenant_prep_dir(tenant_id)
        base_dir.mkdir(parents=True, exist_ok=True)
        path = base_dir / f"prep_{portal_id}.json"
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
                "stage": "remise",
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
                "stage": "remise",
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
                "stage": "remise",
                "title": "Dossier Administratif : Déclaration sur l'Honneur (Art. 29) + Pouvoirs",
                "description": "Déclaration sur l'honneur conforme Art. 29 Décret 2-22-431 (modèle 9-1), pouvoirs du signataire si requis.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "stage": "caution_art24",
                "title": f"Caution Provisoire Art. 24 ({int(caution_mad):,} DH)" if caution_mad else "Caution Provisoire Art. 24 (vérifier montant RC)",
                "description": "Demander l'attestation de caution bancaire ou versement CDG par lot avant la date limite.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "technique",
                "stage": "remise",
                "title": "Dossier Technique : Note méthodologique, CVs, Matériel & Références",
                "description": "Aligner CVs, fiches matériel et attestations de bonne exécution uniquement si exigés par le RC.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "technique",
                "stage": "remise",
                "title": "Dossier Additif / Échantillons / Catalogues (si exigé par RC)",
                "description": "Fiches techniques constructeurs, certificats ou dépôt d'échantillons avant séance.",
                "blocking": False,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "stage": "remise",
                "title": "Offre Financière : BPDE chiffré + Acte d'Engagement concordant",
                "description": "Vérifier calcul HT/TVA/TTC, montants en chiffres et en lettres par lot.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "stage": "remise",
                "title": "Dépôt électronique sur marchespublics.gov.ma (signature électronique conforme)",
                "description": "Vérifier validité du certificat de signature électronique (tout prestataire conforme — Avis CNCP n° 56/2025) & signer chaque pièce requise avant clôture.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "stage": "attributaire_art43",
                "title": "Pièces Art. 43 (attributaire pressenti) : Attestation Fiscale, CNSS (< 1 an à la remise) & RC Modèle 9",
                "description": "Exigées du concurrent envisagé attributaire (Art. 28 & 43 Décret 2-22-431, min. 7 jours). Auto-entrepreneurs : immatriculation RNAE (< 1 an au dépôt) & attestation fiscale (pas CNSS standard).",
                "blocking": False,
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
                "stage": "remise",
                "title": "Analyser spécifications articles & pièces jointes (Avis BDC)",
                "description": "Valider tolérances techniques, marques/équivalences, délais de livraison et garantie exigée.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "financier",
                "stage": "remise",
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
                "stage": "remise",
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
                "stage": "remise",
                "title": "Générer Devis Chiffré & Déclaration sur l'Honneur (Art. 29 / Art. 91)",
                "description": "Exporter le devis conforme au bordereau avec cachet, signature, ICE, RC, CNSS et délais.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "stage": "remise",
                "title": "Dépôt du devis sur marchespublics.gov.ma avant clôture",
                "description": "Saisir prix unitaires HT + joindre devis PDF si autorisé avant date & heure limite.",
                "blocking": True,
                "status": "todo",
                "owner": "",
                "notes": "",
            },
            {
                "id": _new_id("chk"),
                "category": "admin",
                "stage": "attributaire_art43",
                "title": "Pièces administratives Art. 43 (en cas d'attribution BDC) : Attestation Fiscale, CNSS & RC",
                "description": "À tenir prêtes avec dates de validité à jour en cas de sélection (Art. 91 / Art. 43).",
                "blocking": False,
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
                "lot_num": lot.get("lot_num", idx),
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
            "consultation_mode": source_type,
            "allotted": source_type == "ao" and len(lots) > 1,
            "lots": lots,
            "caution_provisoire_mad": caution_mad,
            "visite_obligatoire": visite_oblig,
            "visite_date": visite_date,
            "references_requises": getattr(ao_detail, "references_requises", None) if ao_detail else None,
            "dce_extracted": bool(dce_text_blob and len(dce_text_blob.strip()) > 50),
            "rc_language_hint": (
                "Contenu ou mention arabe/bilingue détecté dans le DCE"
                if (
                    re.search(r"[\u0600-\u06FF]", combined_text or "")
                    or re.search(r"\b(langue\s+arabe|bilingue|en\s+arabe|ar\s*/\s*fr)\b", combined_text or "", re.I)
                )
                else ""
            ),
        },
        "notes": "",
    }


def normalize_financials(
    sourcing_items: List[Dict[str, Any]],
    analysis_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Computes live Decimal cost, selling HT/TTC, per-rate VAT, margin MAD & % via src.engine.money."""
    from src.engine.money import compute_financials

    return compute_financials(sourcing_items, analysis_meta=analysis_meta)


def resolve_authoritative_bpde_items(prep: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return authoritative buyer BPDE rows for official financial & execution exports.

    Many AO portals publish only 1 generic lot summary row in `sourcing_items`, while the real
    multi-line CPS bordereau lives in `analysis_meta["bpde_overrides"]`. When `sourcing_items`
    is empty or just 1 unpriced summary row and `bpde_overrides` contains verified buyer lines,
    prefer the exact CPS/Vision `bpde_overrides` rows (never collapsing or adding WBS sub-tasks).
    """
    if not isinstance(prep, dict):
        return []
    s_items = list(prep.get("sourcing_items") or [])
    meta = prep.get("analysis_meta") if isinstance(prep.get("analysis_meta"), dict) else {}
    bpde_ovr = [b for b in (meta.get("bpde_overrides") or []) if isinstance(b, dict) and (b.get("designation") or b.get("ref"))]

    has_priced_sourcing = any(
        float(it.get("buy_price_ht") or 0.0) > 0 or float(it.get("sell_price_ht") or 0.0) > 0
        for it in s_items
        if isinstance(it, dict)
    )
    has_verified_bpde = any(
        str(b.get("source") or "").lower() in ("manual_user", "vision_verified")
        or str(b.get("pu_source") or "").lower() == "manual_quote"
        for b in bpde_ovr
    )
    prefer_bpde = bool(
        bpde_ovr
        and (
            not s_items
            or (len(bpde_ovr) > len(s_items) and (has_verified_bpde or not has_priced_sourcing))
            or (len(s_items) == 1 and not has_priced_sourcing)
        )
    )
    if prefer_bpde:
        ov_meta = meta.get("pricing_override") if isinstance(meta.get("pricing_override"), dict) else {}
        explicit_apply_margin = bool(ov_meta.get("apply_margin_to_bpde") and ov_meta.get("target_margin_pct") is not None)
        default_m_pct = float(ov_meta.get("target_margin_pct") or 25.0)
        ov_m_basis = str(ov_meta.get("margin_basis") or "selling_price")
        out: List[Dict[str, Any]] = []
        any_margin_applied = False
        for idx, b in enumerate(bpde_ovr, start=1):
            qty = b.get("qty") if b.get("qty") is not None else b.get("quantity")
            try:
                qty_f = float(qty) if qty is not None else 1.0
            except (TypeError, ValueError):
                qty_f = 1.0
            pu = b.get("pu_ht")
            try:
                pu_f = float(pu) if pu is not None else 0.0
            except (TypeError, ValueError):
                pu_f = 0.0
            tva = b.get("tva_rate")
            try:
                tva_f = float(tva) if tva is not None else 20.0
            except (TypeError, ValueError):
                tva_f = 20.0
            p_kind = str(b.get("price_kind") or "").strip().lower()
            pu_src = str(b.get("pu_source") or "").strip().lower()
            # Apply margin when explicitly requested, when row is marked purchase_cost_ht, or when AI purchase estimate
            row_apply_margin = bool(
                explicit_apply_margin
                or p_kind == "purchase_cost_ht"
                or (pu_src == "ai_estimate" and p_kind != "selling_unit_ht")
            )
            if row_apply_margin:
                any_margin_applied = True
            row_d: Dict[str, Any] = {
                "id": str(b.get("ref") or f"bpde-{idx}"),
                "ref": str(b.get("ref") or f"P{idx}"),
                "item_order": idx,
                "designation": str(b.get("designation") or b.get("ref") or f"Prix {idx}"),
                "specs": str(b.get("specs") or ""),
                "unit": str(b.get("unit") or "U"),
                "quantity": qty_f if qty_f > 0 else 1.0,
                "buy_price_ht": round(pu_f, 2) if row_apply_margin else 0.0,
                "sell_price_ht": round(pu_f, 2),
                "margin_pct": default_m_pct if row_apply_margin else 0.0,
                "tva_rate": tva_f,
                "source_mode": "bpde_verified",
                "price_kind": "purchase_cost_ht" if row_apply_margin else (p_kind or "selling_unit_ht"),
                "lot_num": b.get("lot_num"),
                "proof_doc": "Conforme au CPS / BPDE",
            }
            if row_apply_margin and ov_m_basis:
                row_d["margin_basis"] = ov_m_basis
            out.append(row_d)
        if any_margin_applied:
            fin = normalize_financials(out, analysis_meta={"pricing_override": ov_meta})
            comp_lines = fin.get("computed_lines") or []
            for idx_c, row_d in enumerate(out):
                if idx_c < len(comp_lines) and row_d.get("price_kind") == "purchase_cost_ht":
                    row_d["sell_price_ht"] = float(comp_lines[idx_c].get("unit_sell_ht") or row_d["sell_price_ht"])
        return out
    return s_items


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
        if pricing_override.get("margin_basis"):
            si["margin_basis"] = str(pricing_override["margin_basis"])
        if tva_rate is not None:
            si["tva_rate"] = float(tva_rate)

    normalize_financials(s_items, analysis_meta={"pricing_override": pricing_override})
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

    fin = normalize_financials(sourcing, analysis_meta=prep.get("analysis_meta"))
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
    per_doc_missing: Dict[str, Dict[str, Any]] = {}
    company_warnings: List[str] = []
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
        for dtype in ("devis_xlsx", "devis_docx", "declaration_docx", "acte_docx", "technique_docx", "rfq_docx", "pack_zip"):
            per_doc_missing[dtype] = validate_document_fields(dtype, company_profile, prep)
        company_warnings = list(per_doc_missing["pack_zip"]["warning"])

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
        "per_doc_missing": per_doc_missing,
        "company_warnings": company_warnings,
        "language_warning": detect_rc_language_requirement(None, prep),
        "financials": fin,
    }


def detect_rc_language_requirement(
    tender: Any = None,
    prep: Optional[Dict[str, Any]] = None,
    dce_text_blob: str = "",
) -> Optional[str]:
    """Detects Arabic or bilingual submission cues from RC/DCE/consultation metadata."""
    meta = (prep or {}).get("analysis_meta") or {}
    parts: List[str] = [
        str(dce_text_blob or ""),
        str(meta.get("rc_language_hint") or ""),
        str(meta.get("dce_text_blob") or ""),
        str(getattr(tender, "title", "") or "") if tender is not None else "",
    ]
    for chk in (prep or {}).get("checklist") or []:
        parts.append(f"{chk.get('title', '')} {chk.get('description', '')}")
    blob = "\n".join(parts)
    if re.search(r"[\u0600-\u06FF]", blob) or re.search(
        r"\b(langue\s+arabe|bilingue|en\s+arabe|r[ée]dig[ée]\s+en\s+arabe|ar\s*/\s*fr|arabe\s+et\s+fran[çc]ais)\b",
        blob,
        re.IGNORECASE,
    ):
        return (
            "Attention langue du RC : mention arabe ou bilingue détectée — "
            "vérifier la langue exigée par le Règlement de Consultation avant dépôt."
        )
    return None


COMPANY_FIELD_LABELS: Dict[str, str] = {
    "raison_social": "Raison sociale",
    "nom": "Nom représentant",
    "prenom": "Prénom représentant",
    "representant_qualite": "Qualité représentant",
    "representant_cin": "CIN représentant",
    "capital_mad": "Capital social",
    "identifiant_fiscal": "Identifiant Fiscal (IF)",
    "ice": "ICE",
    "rc": "Registre Commerce (RC)",
    "rc_ville": "Ville RC",
    "cnss": "CNSS",
    "patente": "Patente",
    "adresse": "Adresse",
    "ville": "Ville",
    "rib": "RIB",
    "banque_nom": "Nom de la banque",
    "banque_agence": "Agence bancaire",
    "forme_juridique": "Forme juridique",
    "email": "E-mail",
    "tel": "Téléphone",
}

DOCUMENT_REQUIRED_FIELDS: Dict[str, Dict[str, Any]] = {
    "devis_xlsx": {
        "blocking": ["raison_social", "ice", "rc"],
        "warning": ["forme_juridique"],
        "requires_pricing": True,
    },
    "devis_docx": {
        "blocking": [
            "raison_social", "ice", "rc", "rc_ville", "cnss", "patente",
            "identifiant_fiscal", "adresse", "ville", "nom", "prenom", "representant_qualite",
        ],
        "warning": ["forme_juridique", "tel", "email"],
        "requires_pricing": True,
    },
    "declaration_docx": {
        "blocking": [
            "raison_social", "ice", "rc", "rc_ville", "cnss", "patente",
            "identifiant_fiscal", "adresse", "ville", "nom", "prenom",
            "representant_qualite", "representant_cin", "capital_mad",
        ],
        "warning": ["forme_juridique", "tel", "email"],
        "requires_pricing": False,
    },
    "acte_docx": {
        "blocking": [
            "raison_social", "ice", "rc", "rc_ville", "cnss", "patente",
            "identifiant_fiscal", "adresse", "ville", "nom", "prenom",
            "representant_qualite", "rib",
        ],
        "warning": ["forme_juridique", "banque_nom", "banque_agence"],
        "requires_pricing": True,
    },
    "technique_docx": {
        "blocking": [
            "raison_social", "ice", "rc", "rc_ville", "cnss", "patente",
            "identifiant_fiscal", "adresse", "ville",
        ],
        "warning": ["tel", "email"],
        "requires_pricing": False,
    },
    "rfq_docx": {
        "blocking": ["raison_social", "email", "tel"],
        "warning": ["adresse", "ville"],
        "requires_pricing": False,
    },
    "internal_xlsx": {
        "blocking": ["raison_social"],
        "warning": [],
        "requires_pricing": False,
    },
    "pack_zip": {
        "blocking": [
            "raison_social", "ice", "rc", "rc_ville", "cnss", "patente",
            "identifiant_fiscal", "adresse", "ville", "nom", "prenom",
            "representant_qualite", "representant_cin", "capital_mad", "rib",
        ],
        "warning": ["forme_juridique", "banque_nom", "banque_agence", "tel", "email"],
        "requires_pricing": True,
    },
}


def validate_document_fields(
    doc_type: str,
    company: Optional[Dict[str, Any]],
    prep: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Checks per-document required fields (blocking vs warning) and pricing readiness."""
    spec = DOCUMENT_REQUIRED_FIELDS.get(doc_type, {"blocking": [], "warning": [], "requires_pricing": False})
    comp = company or {}
    blocking: List[str] = []
    warning: List[str] = []

    for key in spec["blocking"]:
        if not str(comp.get(key) or "").strip():
            blocking.append(COMPANY_FIELD_LABELS.get(key, key))
    for key in spec["warning"]:
        if not str(comp.get(key) or "").strip():
            warning.append(COMPANY_FIELD_LABELS.get(key, key))

    if spec.get("requires_pricing") and prep is not None:
        items = list(prep.get("sourcing_items") or [])
        unpriced = [
            it.get("designation") or f"Article {i}"
            for i, it in enumerate(items, start=1)
            if float(it.get("sell_price_ht") or 0) <= 0
        ]
        if unpriced:
            blocking.append(f"Chiffrage manquant sur {len(unpriced)} article(s) (ex: {str(unpriced[0])[:40]})")

    return {
        "ok": len(blocking) == 0,
        "blocking": blocking,
        "warning": warning,
    }


def get_consultation_mode(
    tender: Any,
    prep: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolves explicit consultation mode (ao | bdc) and allotment metadata (lots, allotted)."""
    meta = (prep or {}).get("analysis_meta") or {}
    mode = (
        getattr(tender, "source_type", None)
        or (prep or {}).get("source_type")
        or meta.get("consultation_mode")
        or "bdc"
    ).lower()
    ao_detail = getattr(tender, "ao_detail", None)
    lots = list(meta.get("lots") or (getattr(ao_detail, "lots", None) if ao_detail else None) or [])
    allotted = (mode == "ao") and (len(lots) > 1 or bool(meta.get("allotted")))
    return {
        "mode": mode,
        "allotted": allotted,
        "lots": lots,
    }


def resolve_cached_dce_zip(portal_id: int) -> Optional[Path]:
    """Finds cached DCE zip in data/attachments without hitting the portal."""
    cache_dir = Path("data/attachments")
    if not cache_dir.exists():
        return None
    for cand in (cache_dir / f"dce_{portal_id}.zip", cache_dir / f"{portal_id}.zip"):
        if cand.exists():
            return cand
    matches = sorted(cache_dir.glob(f"*{portal_id}*.zip"))
    return matches[0] if matches else None


def detect_dce_models_in_zip(zip_path: Any) -> Dict[str, str]:
    """Detects buyer-supplied models (Acte d'engagement, Déclaration 9-1, BPDE/DPGF) inside a DCE ZIP."""
    if not zip_path:
        return {}
    p = Path(zip_path)
    if not p.exists() or not p.is_file():
        return {}
    found: Dict[str, str] = {}
    scores: Dict[str, int] = {}
    patterns = {
        "acte": re.compile(r"acte.*engagement|engagement", re.IGNORECASE),
        "declaration": re.compile(r"d[ée]claration.*honneur|mod[èe]le[\s._-]*9[\s._-]*1", re.IGNORECASE),
        "bpde": re.compile(r"bpde|bordereau.*prix|dpgf|d[ée]tail.*estimatif", re.IGNORECASE),
    }
    try:
        with zipfile.ZipFile(p, "r") as zf:
            for name in zf.namelist():
                if name.endswith("/") or "__MACOSX" in name:
                    continue
                low = name.lower()
                if not low.endswith((".docx", ".doc", ".xlsx", ".xls", ".pdf")):
                    continue
                ext_priority = 3 if low.endswith(".docx") else (2 if low.endswith((".xlsx", ".doc")) else 1)
                for key, pat in patterns.items():
                    if pat.search(name):
                        if ext_priority > scores.get(key, 0):
                            found[key] = name
                            scores[key] = ext_priority
    except Exception as exc:
        logger.warning(f"Failed to scan DCE ZIP {p}: {exc}")
    return found


def record_generation_snapshot(
    prep: Dict[str, Any],
    doc_type: str,
    tender: Any,
    company: Dict[str, Any],
    output_bytes: bytes,
    final: bool = False,
    lot_num: Optional[int] = None,
) -> Dict[str, Any]:
    """Records an immutable traceability snapshot (input hash + output SHA-256 + version) in prep."""
    meta = prep.setdefault("analysis_meta", {})
    clean_meta = {k: v for k, v in meta.items() if k != "generation_history"}
    canonical_input = {
        "portal_id": getattr(tender, "portal_id", prep.get("portal_id")),
        "reference": getattr(tender, "reference", None),
        "doc_type": doc_type,
        "final": bool(final),
        "lot_num": lot_num,
        "sourcing_items": prep.get("sourcing_items") or [],
        "analysis_meta": clean_meta,
        "company_ids": {
            k: company.get(k, "")
            for k in (
                "raison_social", "ice", "rc", "cnss", "patente",
                "identifiant_fiscal", "rib", "representant_cin",
            )
        },
    }
    input_hash = hashlib.sha256(
        json.dumps(canonical_input, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    output_sha256 = hashlib.sha256(output_bytes).hexdigest()
    fin = normalize_financials([dict(it) for it in (prep.get("sourcing_items") or [])], analysis_meta=clean_meta)

    snap = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "doc_type": doc_type,
        "final": bool(final),
        "lot_num": lot_num,
        "generator_version": GENERATOR_VERSION,
        "input_hash": input_hash,
        "output_sha256": output_sha256,
        "size_bytes": len(output_bytes),
        "total_sell_ht": fin.get("total_sell_ht", 0.0),
        "total_sell_ttc": fin.get("total_sell_ttc", 0.0),
    }
    history = list(meta.get("generation_history") or [])
    history.append(snap)
    meta["generation_history"] = history[-50:]
    return snap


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
