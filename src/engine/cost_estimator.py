"""
Line-by-line Moroccan public procurement CostEstimator engine.

Replaces the naive single-keyword 3,500 MAD multiplier with category-, spec-,
and unit-aware Moroccan market cost ranges (Hardware, GPU/AI Workstations,
Networking/CCTV, Software/Licenses, Metric Cabling, and Engineering Services).
Supports AO official estimation anchoring and saved operator per-line overrides.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple


def _norm(text: str) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", raw.lower()).strip()


_METRIC_UNITS = {
    "m", "ml", "metre", "metres", "m2", "m3", "km", "cm", "mm",
    "kg", "g", "t", "tonne", "l", "litre", "litres",
}
_PACK_UNITS = {"boite", "paquet", "ramette", "rouleau", "sac", "tube", "cartouche", "bidon", "flacon"}
_DAY_UNITS = {"j", "jr", "j/h", "jh", "jour", "jours", "jour-homme", "homme/jour", "h/j"}
_MONTH_UNITS = {"mois", "mensualite", "m/h"}
_YEAR_UNITS = {"an", "ans", "annee", "annees"}


def _classify_unit(unit_raw: Optional[str]) -> str:
    u = _norm(unit_raw or "")
    u_clean = re.sub(r"[().]", "", u).strip()
    if u_clean in _METRIC_UNITS or u_clean.startswith(("m/", "ml/")):
        return "metric"
    if u_clean in _PACK_UNITS:
        return "pack"
    if u_clean in _DAY_UNITS:
        return "day"
    if u_clean in _MONTH_UNITS:
        return "month"
    if u_clean in _YEAR_UNITS:
        return "year"
    return "unit"


def _estimate_line_unit_cost(
    designation: str,
    specs: str,
    unit_raw: str,
    quantity: float,
    tender_title: str = "",
) -> Tuple[float, float, float, str, str, str]:
    """
    Returns (unit_min_ht, unit_base_ht, unit_max_ht, category_label, confidence, rationale).
    """
    text = _norm(f"{designation} {specs}")
    title_norm = _norm(tender_title)
    combined = f"{text} {title_norm}".strip()
    unit_kind = _classify_unit(unit_raw)

    # 1. Metric / linear items (never apply per-equipment cost to meters!)
    if unit_kind == "metric":
        if any(k in combined for k in ("fibre optique", "foc", "monomode", "multimode")):
            return 25.0, 45.0, 85.0, "Câblage Fibre Optique", "medium", "Base ml fibre optique + tirage/raccordement"
        if any(k in combined for k in ("cable", "rj45", "cat6", "cat7", "ethernet", "goulotte", "chemin de cable", "fourreau", "tube")):
            return 18.0, 35.0, 75.0, "Câblage & Pose (ml)", "medium", "Base métrique câble/goulotte + pose"
        if any(k in combined for k in ("peinture", "enduit", "carrelage", "etancheite", "revetement", "piste", "enrobe")):
            return 90.0, 180.0, 380.0, "Travaux / Surface", "low", "Base unitaire travaux au m²/ml (à métrer)"
        return 25.0, 60.0, 150.0, "Fourniture métrique", "low", "Unité métrique/poids — vérifier bordereau"

    # 2. Consumables / office packs
    if unit_kind == "pack":
        if any(k in combined for k in ("toner", "cartouche", "encre", "ruban")):
            return 350.0, 650.0, 1400.0, "Consommables Impression", "medium", "Cartouche / toner OEM estimé"
        if any(k in combined for k in ("cable", "connecteur", "rj45")):
            return 750.0, 1400.0, 2600.0, "Rouleau / Boîte Câblage", "medium", "Bobine / boîte câblage réseau"
        return 45.0, 110.0, 280.0, "Fournitures / Boîtes", "low", "Conditionnement consommable (boîte/ramette)"

    # 3. Time-based services (J/H, mois, an)
    if unit_kind == "day":
        return 1200.0, 1550.0, 2200.0, "Ingénierie (J/H)", "medium", "TJM ingénierie / intégration Maroc"
    if unit_kind == "month":
        if any(k in combined for k in ("gardiennage", "securite", "nettoyage", "jardinage", "agent")):
            return 3500.0, 5500.0, 12000.0, "Prestation Mensuelle", "medium", "Forfait mensuel équipe / site"
        return 4000.0, 7500.0, 16000.0, "Maintenance / Infogérance (Mois)", "medium", "Redevance mensuelle support/SLA"
    if unit_kind == "year":
        return 18000.0, 36000.0, 80000.0, "Contrat Annuel / Licence", "low", "Abonnement / maintenance annuelle"

    # 4. High-Performance GPU / AI Workstation (e.g. ENSA #425550)
    is_gpu_workstation = (
        any(k in combined for k in ("station de calcul", "workstation", "station graphique", "station ia"))
        or (
            any(k in combined for k in ("cuda", "tensor", "tops", "gddr7", "gddr6x", "rtx", "quadro", "h100", "a100"))
            and any(k in combined for k in ("carte graphique", "processeur", "ram", "ddr5", "ordinateur", "station"))
        )
    )
    if is_gpu_workstation:
        is_high_desktop = any(
            k in combined for k in ("16 go gddr7", "16go gddr7", "gddr6x", "1 300 tops", "1300 tops", "8 900", "8900", "rtx 5090", "rtx 5080", "rtx 4090", "650 w")
        )
        if is_high_desktop:
            return (
                48000.0,
                65000.0,
                95000.0,
                "Station Calcul GPU / IA Haute Perf.",
                "medium",
                "GPU ≥16 Go GDDR7 / ≥1300 TOPS + CPU 20T + 32 Go DDR5 + Écran + Win11 Pro (tarif distrib. Maroc)",
            )
        return (
            28000.0,
            40000.0,
            58000.0,
            "Station Calcul / Portable GPU",
            "medium",
            "Workstation / Laptop GPU CUDA (≥12 Go VRAM) + périphériques",
        )

    # 5. Enterprise Servers / Storage Bays
    if any(k in combined for k in ("serveur", "server", "xeon", "epyc", "baie de stockage", "san ", "nas ")):
        if "nas" in combined and "serveur" not in combined:
            return 5500.0, 11000.0, 22000.0, "Stockage NAS", "medium", "Boîtier NAS + disques entreprise"
        return 24000.0, 42000.0, 85000.0, "Serveur / Baie Entreprise", "medium", "Serveur rack/tour + RAM ECC + disques SAS/NVMe"

    # 6. Network & Cybersecurity Appliances
    if any(k in combined for k in ("pare-feu", "firewall", "fortigate", "fortinet", "sophos", "palo alto", "utm")):
        return 12000.0, 24000.0, 48000.0, "Sécurité / Pare-feu", "medium", "Appliance Firewall + licences sécurité"
    if any(k in combined for k in ("switch", "commutateur", "coeur de reseau", "routeur", "cisco", "aruba")):
        if any(k in combined for k in ("poe", "48 port", "48p", "sfp+", "10g", "layer 3", "l3")):
            return 6500.0, 12500.0, 24000.0, "Switch PoE / L3 Managé", "medium", "Switch entreprise managé / PoE"
        return 2800.0, 5800.0, 12000.0, "Équipement Réseau", "medium", "Switch / Routeur professionnel"
    if any(k in combined for k in ("borne wifi", "point d'acces", "access point", "controle d'acces", "pointeuse", "biometrie")):
        return 1800.0, 3400.0, 6500.0, "Wi-Fi / Contrôle d'Accès", "medium", "Borne Pro ou terminal contrôle d'accès"

    # 7. CCTV / Video Surveillance
    if any(k in combined for k in ("nvr", "enregistreur video", "dvr", "vms")):
        return 5500.0, 10500.0, 20000.0, "Enregistreur NVR / VMS", "medium", "NVR multi-canaux + disques surveillance"
    if any(k in combined for k in ("camera", "videosurveillance", "telesurveillance", "ptz", "dome", "bullet")):
        if "ptz" in combined:
            return 4500.0, 8500.0, 16000.0, "Caméra PTZ", "medium", "Caméra motorisée PTZ professionnelle"
        return 1200.0, 2400.0, 4600.0, "Caméra IP", "medium", "Caméra IP surveillance + support/accessoires"

    # 8. Office IT, Screens, Copiers, Projectors, UPS
    if any(k in combined for k in ("tableau interactif", "ecran interactif", "tbi ", "affichage dynamique")):
        return 14000.0, 22000.0, 36000.0, "Écran Interactif / TBI", "medium", "Dalle interactive grand format + support"
    if any(k in combined for k in ("photocopieur", "copieur", "traceur", "plotter", "multifonction a3")):
        return 14000.0, 24000.0, 45000.0, "Copieur / Traceur Pro", "medium", "Équipement impression A3/traceur"
    if any(k in combined for k in ("imprimante", "scanner", "videoprojecteur", "projecteur")):
        return 2200.0, 4400.0, 9000.0, "Impression / Projection", "medium", "Imprimante laser / scanner / projecteur"
    if any(k in combined for k in ("onduleur", "ups")):
        if any(k in combined for k in ("5 kva", "6 kva", "10 kva", "15 kva", "20 kva", "5kva", "10kva")):
            return 12000.0, 22000.0, 45000.0, "Onduleur Haute Capacité", "medium", "Onduleur On-Line ≥ 5 kVA"
        return 1400.0, 3000.0, 6500.0, "Onduleur", "medium", "Onduleur Line-Interactive / Online standard"
    if any(k in combined for k in ("ordinateur", "pc ", "laptop", "portable", "unite centrale", "poste de travail")):
        return 6500.0, 9500.0, 14500.0, "PC / Portable Pro", "medium", "Poste informatique bureautique pro + OS"
    if any(k in combined for k in ("tablette", "ipad", "smartphone", "pda")):
        return 1800.0, 3400.0, 6500.0, "Tablette / Mobile Pro", "medium", "Terminal mobile / tablette professionnelle"
    if any(k in combined for k in ("ecran", "moniteur", "televiseur", "tv ")):
        return 1500.0, 2600.0, 4800.0, "Écran / Moniteur", "medium", "Moniteur professionnel"
    if any(k in combined for k in ("clavier", "souris", "casque", "webcam", "disque dur", "ssd", "cle usb")):
        return 220.0, 480.0, 1200.0, "Accessoire IT", "medium", "Périphérique / stockage unitaire"

    # 9. Software Licenses / SaaS vs Custom Engineering / AI Services
    if any(k in combined for k in ("licence", "abonnement", "saas", "antivirus", "office 365", "microsoft 365", "autocad", "adobe")):
        if quantity > 5:
            return 450.0, 950.0, 2400.0, "Licence par Poste", "medium", "Souscription unitaire par utilisateur/poste"
        return 8000.0, 18000.0, 45000.0, "Suite Logicielle / Licence", "low", "Pack licences / serveur logiciel"

    if any(k in combined for k in ("developpement", "plateforme", "application", "site web", "refonte", "portail", "intelligence artificielle", "chatbot", "agent ia", "erp", "crm", "logiciel", "systeme d'information")):
        return 22000.0, 45000.0, 95000.0, "Développement / Intégration IA-IT", "low", "Estimation forfait étude + dev + recette (~30 J/H)"

    if any(k in combined for k in ("formation", "assistance", "audit", "etude", "conseil", "accompagnement")):
        return 10000.0, 22000.0, 48000.0, "Prestation Conseil / Formation", "low", "Prestation intellectuelle / accompagnement"

    if any(k in combined for k in ("maintenance", "entretien", "reparation", "nettoyage", "gardiennage", "jardinage")):
        return 12000.0, 28000.0, 65000.0, "Maintenance / Service", "low", "Forfait prestation service / entretien"

    # 10. Honest unclassified fallback (never inflate silently to 15k!)
    return 2500.0, 5000.0, 15000.0, "Poste non classifié (À sourcer)", "low", "Coût indicatif à confirmer — saisir un prix fournisseur"


# Configurable Decree n° 2-22-431 (Art. 43–44) rejection thresholds relative to MO estimation (EMO).
DECREE_2_22_431_PRICE_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "travaux": {"oab_pct": -20.0, "excessive_pct": 20.0},
    "default": {"oab_pct": -25.0, "excessive_pct": 20.0},  # fournitures, services, études
}


def compute_ao_price_zones(
    ao_estimation_mad: Optional[float],
    category_hint: str = "",
) -> Optional[Dict[str, Any]]:
    """Computes Decree 2-22-431 Art. 43–44 abnormally low (OAB) and excessive thresholds from MO estimation."""
    if ao_estimation_mad is None or float(ao_estimation_mad) <= 0:
        return None
    emo = float(ao_estimation_mad)
    low = (category_hint or "").lower()
    is_travaux = any(k in low for k in ("travaux", "construction", "aménagement", "amenagement", "génie civil", "genie civil", "route", "voirie", "bâtiment", "batiment"))
    rule_key = "travaux" if is_travaux else "default"
    cfg = DECREE_2_22_431_PRICE_THRESHOLDS[rule_key]
    return {
        "rule_key": rule_key,
        "rule_label": "Travaux" if is_travaux else "Fournitures / Services / Études",
        "estimation_mad": round(emo, 2),
        "oab_pct": cfg["oab_pct"],
        "excessive_pct": cfg["excessive_pct"],
        "oab_threshold_mad": round(emo * (1.0 + cfg["oab_pct"] / 100.0), 2),
        "excessive_threshold_mad": round(emo * (1.0 + cfg["excessive_pct"] / 100.0), 2),
        "legal_basis": "Décret 2-22-431 (Art. 43–44)",
    }


def compute_selling_price_ht(
    cost_ht: float,
    margin_pct: float,
    margin_basis: str = "markup",
) -> Tuple[float, float, float]:
    """Single canonical pricing math helper shared by CostEstimator, v3/economics, and AI runner.

    Delegates to `src/engine/pricing_math.py::compute_sell_from_cost` (exact Decimal).
    """
    from src.engine.pricing_math import compute_sell_from_cost

    res = compute_sell_from_cost(cost_ht, margin_pct, basis=margin_basis)
    other_pct = res["markup_pct"] if res["basis"] == "margin" else res["margin_on_price_pct"]
    return float(res["sell_ht"]), float(res["margin_mad"]), float(other_pct)


class CostEstimator:
    """
    Produces transparent line-by-line & corridor pricing estimates for BDC and AO consultations.
    """

    @staticmethod
    def estimate_tender(
        *,
        portal_id: int,
        source_type: str,
        title: str,
        line_items: List[Any],
        ao_estimation_mad: Optional[float] = None,
        target_margin_pct: float = 25.0,
        default_logistics_mad: float = 1500.0,
        default_tva_rate: float = 20.0,
        saved_override: Optional[Dict[str, Any]] = None,
        margin_basis: str = "markup",
    ) -> Dict[str, Any]:
        """
        Computes line-by-line cost estimates, HT cost range [min, base, max],
        floor price TTC, recommended quote TTC, and confidence metadata.
        """
        items = list(line_items or [])
        saved_line_map: Dict[str, float] = {}
        saved_breakdowns: Dict[str, List[Dict[str, Any]]] = {}
        custom_logistics: Optional[float] = None
        custom_margin: Optional[float] = None
        custom_tva: Optional[float] = None

        if isinstance(saved_override, dict):
            raw_lines = saved_override.get("line_costs_ht") or {}
            if isinstance(raw_lines, dict):
                for k, v in raw_lines.items():
                    try:
                        val = float(v)
                        if val >= 0:
                            saved_line_map[str(k)] = val
                    except (TypeError, ValueError):
                        pass
            raw_bds = saved_override.get("line_breakdowns") or {}
            if isinstance(raw_bds, dict):
                for k, v in raw_bds.items():
                    if isinstance(v, list) and v:
                        saved_breakdowns[str(k)] = [b for b in v if isinstance(b, dict)]
            if saved_override.get("logistics_cost_mad") is not None:
                try:
                    custom_logistics = max(0.0, float(saved_override["logistics_cost_mad"]))
                except (TypeError, ValueError):
                    pass
            if saved_override.get("target_margin_pct") is not None:
                try:
                    custom_margin = max(0.0, min(80.0, float(saved_override["target_margin_pct"])))
                except (TypeError, ValueError):
                    pass
            if saved_override.get("tva_rate") is not None:
                try:
                    custom_tva = max(0.0, min(30.0, float(saved_override["tva_rate"])))
                except (TypeError, ValueError):
                    pass

        margin_pct = custom_margin if custom_margin is not None else float(target_margin_pct)
        tva_rate = custom_tva if custom_tva is not None else float(default_tva_rate)

        has_ao_est = ao_estimation_mad is not None and float(ao_estimation_mad) > 0
        line_estimates: List[Dict[str, Any]] = []
        total_min_ht = 0.0
        total_base_ht = 0.0
        total_max_ht = 0.0
        conf_ranks = {"high": 3, "medium": 2, "low": 1}
        min_conf_rank = 3 if (has_ao_est or saved_line_map) else 3
        any_user_override = len(saved_line_map) > 0
        unquantified_ao_lots_count = 0

        if not items:
            # Synthesize single virtual item from tender title
            u_min, u_base, u_max, cat, conf, rat = _estimate_line_unit_cost(
                designation=title or "",
                specs="",
                unit_raw="U",
                quantity=1.0,
                tender_title=title or "",
            )
            key = "0"
            if key in saved_line_map:
                u_base = saved_line_map[key]
                u_min = u_base
                u_max = u_base
                conf = "high"
                rat = "Coût unitaire saisi manuellement"
            elif has_ao_est:
                implied = round((float(ao_estimation_mad) / (1.0 + tva_rate / 100.0)) / (1.0 + margin_pct / 100.0), 2)
                u_base = implied
                u_min = round(implied * 0.85, 2)
                u_max = round(implied * 1.15, 2)
                conf = "high"
                rat = "Rétro-calculé depuis l'Estimation Officielle MO"

            total_min_ht = u_min
            total_base_ht = u_base
            total_max_ht = u_max
            min_conf_rank = conf_ranks.get(conf, 1)
            line_estimates.append({
                "key": key,
                "item_order": 1,
                "designation": title or "Prestation globale",
                "unit": "U",
                "quantity": 1.0,
                "unit_min_ht": round(u_min, 2),
                "unit_cost_ht": round(u_base, 2),
                "unit_max_ht": round(u_max, 2),
                "line_total_ht": round(u_base, 2),
                "category": cat,
                "confidence": conf,
                "rationale": rat,
                "is_overridden": key in saved_line_map,
                "breakdown": saved_breakdowns.get(key) or [],
            })
        else:
            raw_heuristics: List[Tuple[str, Any, float, float, float, float, str, str, str]] = []
            heuristic_sum_ht = 0.0
            for idx, item in enumerate(items):
                qty = float(getattr(item, "quantity", None) or 1.0)
                if qty <= 0:
                    qty = 1.0
                desig = str(getattr(item, "designation", None) or getattr(item, "title", None) or "").strip()
                specs = str(getattr(item, "technical_specs", None) or "").strip()
                unit_lbl = str(getattr(item, "unit", None) or "U").strip()
                order_num = getattr(item, "item_order", None) or (idx + 1)
                key = str(order_num)
                u_min, u_base, u_max, cat, conf, rat = _estimate_line_unit_cost(
                    designation=desig,
                    specs=specs,
                    unit_raw=unit_lbl,
                    quantity=qty,
                    tender_title=title or "",
                )
                # Never apply the 5,000 DH BDC unit fallback to un-quantified AO lot headers!
                is_lot_placeholder = (
                    str(source_type or "").lower() == "ao"
                    and unit_lbl.strip().lower() in ("lot", "lots")
                    and qty <= 1.0
                    and conf == "low"
                )
                if is_lot_placeholder and not has_ao_est and key not in saved_line_map:
                    u_min, u_base, u_max = 0.0, 0.0, 0.0
                    cat = "Lot AO non chiffré (DCE requis)"
                    rat = "Quantités unitaires absentes — charger le DCE ou saisir un coût"
                    unquantified_ao_lots_count += 1
                raw_heuristics.append((key, item, qty, u_min, u_base, u_max, cat, conf, rat))
                heuristic_sum_ht += u_base * qty

            # If anchored to AO official estimation without user override, scale lines proportionally
            ao_implied_ht = (
                round((float(ao_estimation_mad) / (1.0 + tva_rate / 100.0)) / (1.0 + margin_pct / 100.0), 2)
                if has_ao_est
                else None
            )
            scale = (ao_implied_ht / heuristic_sum_ht) if (ao_implied_ht and heuristic_sum_ht > 0) else 1.0

            for idx, (key, item, qty, u_min, u_base, u_max, cat, conf, rat) in enumerate(raw_heuristics):
                order_num = getattr(item, "item_order", None) or (idx + 1)
                desig = str(getattr(item, "designation", None) or getattr(item, "title", None) or "").strip()
                unit_lbl = str(getattr(item, "unit", None) or "U").strip()

                if key in saved_line_map:
                    eff_base = saved_line_map[key]
                    eff_min = eff_base
                    eff_max = eff_base
                    eff_conf = "high"
                    eff_rat = "Coût unitaire saisi manuellement"
                elif has_ao_est and not any_user_override:
                    eff_base = round(u_base * scale, 2)
                    eff_min = round(eff_base * 0.85, 2)
                    eff_max = round(eff_base * 1.15, 2)
                    eff_conf = "high"
                    eff_rat = "Ventilé depuis l'Estimation Officielle MO"
                else:
                    eff_base = u_base
                    eff_min = u_min
                    eff_max = u_max
                    eff_conf = conf
                    eff_rat = rat

                min_conf_rank = min(min_conf_rank, conf_ranks.get(eff_conf, 1))
                total_min_ht += eff_min * qty
                total_base_ht += eff_base * qty
                total_max_ht += eff_max * qty
                line_estimates.append({
                    "key": key,
                    "item_order": order_num,
                    "designation": desig or f"Poste {order_num}",
                    "unit": unit_lbl,
                    "quantity": round(qty, 3),
                    "unit_min_ht": round(eff_min, 2),
                    "unit_cost_ht": round(eff_base, 2),
                    "unit_max_ht": round(eff_max, 2),
                    "line_total_ht": round(eff_base * qty, 2),
                    "category": cat,
                    "confidence": eff_conf,
                    "rationale": eff_rat,
                    "is_overridden": key in saved_line_map,
                    "breakdown": saved_breakdowns.get(key) or [],
                })

        has_unquantified_ao_lots = unquantified_ao_lots_count > 0 and not has_ao_est and not any_user_override
        if custom_logistics is not None:
            logistics_cost = custom_logistics
        elif (has_ao_est or has_unquantified_ao_lots) and not any_user_override:
            logistics_cost = 0.0
        else:
            logistics_cost = float(default_logistics_mad)

        subtotal_ht = total_base_ht + logistics_cost
        is_priceable = not (has_unquantified_ao_lots and total_base_ht <= 0.0)
        tva_factor = 1.0 + (tva_rate / 100.0)
        basis_override = str((saved_override or {}).get("margin_basis") or margin_basis or "markup").strip().lower()
        is_price_basis = basis_override in ("price", "selling_price", "marge")

        selling_price_ht, gross_margin_mad, other_pct = compute_selling_price_ht(
            subtotal_ht, margin_pct, margin_basis="price" if is_price_basis else "markup"
        )
        floor_price_ttc = round(subtotal_ht * tva_factor, 2)
        recommended_bid_ttc = round(selling_price_ht * tva_factor, 2)
        markup_on_cost_pct = other_pct if is_price_basis else round(margin_pct, 2)
        gross_margin_on_price_pct = round(margin_pct, 2) if is_price_basis else other_pct

        if any_user_override:
            estimation_source = "user_override"
            overall_confidence = "high"
            is_sourced = True
        elif has_ao_est:
            estimation_source = "ao_estimation"
            overall_confidence = "high"
            is_sourced = True
        else:
            estimation_source = "auto_specs_heuristic"
            overall_confidence = {3: "high", 2: "medium", 1: "low"}.get(min_conf_rank, "low")
            is_sourced = False

        statutory_cap = None if source_type == "ao" else 500000.0
        warnings: List[str] = []
        unreliable_reason: Optional[str] = None
        if has_unquantified_ao_lots and total_base_ht <= 0.0:
            unreliable_reason = (
                "Données insuffisantes pour chiffrer : lots AO sans quantités unitaires (DCE/BPU requis) "
                "ni estimation officielle."
            )
            warnings.append(unreliable_reason)
        elif not is_sourced:
            warnings.append("Coût estimé par heuristique catalogue — vérifiez auprès d'un fournisseur avant soumission.")
        if statutory_cap and recommended_bid_ttc > statutory_cap:
            warnings.append(f"Offre TTC ({recommended_bid_ttc:,.0f} DH) supérieure au plafond BDC Art. 91 (500 000 DH).")

        return {
            "portal_id": portal_id,
            "source_type": source_type,
            "line_item_count": len(line_estimates),
            "estimation_mad": float(ao_estimation_mad) if has_ao_est else None,
            "cost_min_ht": round(total_min_ht, 2),
            "base_cost_ht": round(total_base_ht, 2),
            "cost_max_ht": round(total_max_ht, 2),
            "logistics_cost_mad": round(logistics_cost, 2),
            "selling_price_ht": selling_price_ht,
            "tva_rate": round(tva_rate, 2),
            "floor_price_ttc": floor_price_ttc,
            "recommended_bid_ttc": recommended_bid_ttc,
            "gross_margin_mad": gross_margin_mad,
            "target_margin_pct": round(margin_pct, 2),
            "margin_basis": "selling_price" if is_price_basis else "markup_on_cost",
            "markup_on_cost_pct": markup_on_cost_pct,
            "gross_margin_on_price_pct": gross_margin_on_price_pct,
            "statutory_cap_mad": statutory_cap,
            "is_within_statutory_cap": True if source_type == "ao" else (recommended_bid_ttc <= 500000.0),
            "estimation_source": estimation_source,
            "confidence": overall_confidence,
            "is_sourced": is_sourced,
            "is_priceable": is_priceable,
            "has_unquantified_ao_lots": has_unquantified_ao_lots,
            "unreliable_reason": unreliable_reason,
            "price_zone_rules": compute_ao_price_zones(ao_estimation_mad, title or "") if source_type == "ao" else None,
            "line_estimates": line_estimates,
            "warnings": warnings,
        }
