"""
Line-by-line Moroccan public procurement CostEstimator engine.

Replaces naive fallback multiplication with category-, spec-, unit-, and
pricing-basis-aware Moroccan market cost ranges.
P0 guarantees:
- Unknown lines return ``None`` with ``price_status="NEEDS_SOURCE"`` (never a
  fabricated 5,000 DH or misleading 0.00 DH unit cost).
- Missing or non-positive quantities return ``price_status="INVALID_INPUT"``
  (never silently coerced to 1.0).
- Classification runs designation-first, strips PMMP submission boilerplate
  from ``technical_specs``, uses word-boundary matching, and records an
  auditable ``match_trace``.
- Lump-sum forfait rules (dev/consulting/maintenance) are never blindly
  multiplied across non-forfait units (e.g. ``HA``, ``REPAS``, ``COPIE``) or
  ``quantity > 1``.
- Standalone simulated BDC totals > 500,000 DH TTC raise a commercial
  ``PRICING_SANITY_WARNING`` reminding operators to verify cumulative Art. 91
  constraints (budget year × authorising officer × same nature + Annex 4).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple


def _norm(text: str) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", raw.lower()).strip()


_BOILERPLATE_PATTERNS = [
    re.compile(r"portail marocain des marches publics", re.IGNORECASE),
    re.compile(r"portail des marches publics", re.IGNORECASE),
    re.compile(r"(?:https?://)?(?:www\.)?marchespublics\.gov\.ma\S*", re.IGNORECASE),
    re.compile(r"depot electronique des offres", re.IGNORECASE),
    re.compile(r"en complement du depot de leurs offres[^.;\n]*", re.IGNORECASE),
    re.compile(r"tout devis non accompagne des pieces justificatives[^.\n]*", re.IGNORECASE),
]


def _strip_specs_boilerplate(specs: str) -> str:
    cleaned = _norm(specs)
    for pat in _BOILERPLATE_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _match_any(keywords: Tuple[str, ...], text: str) -> Optional[str]:
    if not text:
        return None
    for kw in keywords:
        kw_n = _norm(kw)
        if not kw_n:
            continue
        if kw_n == "pc":
            pat = r"(?<![a-z0-9])pc(?![a-z0-9-])"
        else:
            pat = r"(?<![a-z0-9])" + re.escape(kw_n) + r"(?![a-z0-9])"
        if re.search(pat, text):
            return kw
    return None


_METRIC_UNITS = {
    "m", "ml", "metre", "metres", "m2", "m3", "km", "cm", "mm",
    "kg", "g", "t", "tonne", "l", "litre", "litres",
}
_AREA_UNITS = {"ha", "hectare", "hectares", "km2", "are", "ares"}
_LENGTH_UNITS = {"m", "ml", "metre", "metres", "km", "cm", "mm"}
_WEIGHT_UNITS = {"kg", "g", "t", "tonne", "tonnes"}
_VOLUME_UNITS = {"l", "litre", "litres", "m3"}
_PACK_UNITS = {"boite", "paquet", "ramette", "rouleau", "sac", "tube", "cartouche", "bidon", "flacon"}
_HOUR_UNITS = {"h", "heure", "heures"}
_DAY_UNITS = {"j", "jr", "j/h", "jh", "jour", "jours", "jour-homme", "homme/jour", "h/j"}
_MONTH_UNITS = {"mois", "mensualite", "m/h"}
_YEAR_UNITS = {"an", "ans", "annee", "annees"}
_PRINT_UNITS = {
    "copie", "copies", "page", "pages", "feuille", "feuilles",
    "exemplaire", "exemplaires", "livret", "livrets", "impression", "tirage",
}
_PERSON_UNITS = {
    "repas", "nuit", "nuitee", "nuitees", "personne", "personnes",
    "participant", "participants", "stagiaire", "stagiaires", "agent", "agents",
    "journee-personne", "journee/personne", "jour-personne", "jour/personne", "j/p", "nuit-personne",
}
_PHARMA_UNITS = {
    "amp", "ampoule", "ampoules", "comprime", "comprimes", "gelule", "gelules",
    "dose", "doses", "seringue", "seringues", "poche", "poches",
}
_FORFAIT_UNITS = {"forfait", "ens", "ensemble", "global", "f"}
_LOT_UNITS = {"lot", "lots"}


def _classify_unit(unit_raw: Optional[str]) -> str:
    u = _norm(unit_raw or "")
    u_clean = re.sub(r"[().]", "", u).strip()
    if u_clean in _AREA_UNITS:
        return "area"
    if u_clean in _METRIC_UNITS or u_clean.startswith(("m/", "ml/")):
        return "metric"
    if u_clean in _PACK_UNITS:
        return "pack"
    if u_clean in _HOUR_UNITS:
        return "hour"
    if u_clean in _DAY_UNITS:
        return "day"
    if u_clean in _MONTH_UNITS:
        return "month"
    if u_clean in _YEAR_UNITS:
        return "year"
    if u_clean in _PRINT_UNITS:
        return "print_unit"
    if u_clean in _PERSON_UNITS:
        return "person_meal"
    if u_clean in _PHARMA_UNITS or u_clean.startswith(("amp ", "ampoule ")):
        return "pharma_unit"
    if u_clean in _FORFAIT_UNITS:
        return "forfait"
    if u_clean in _LOT_UNITS:
        return "lot"
    return "unit"


def _unit_kind_to_pricing_basis(unit_kind: str, unit_raw: Optional[str] = None) -> str:
    u_clean = re.sub(r"[().]", "", _norm(unit_raw or "")).strip()
    if unit_kind == "area" or u_clean == "m2":
        return "PER_AREA"
    if unit_kind == "metric":
        if u_clean in _LENGTH_UNITS or u_clean.startswith(("m/", "ml/")):
            return "PER_LENGTH"
        if u_clean in _WEIGHT_UNITS:
            return "PER_WEIGHT"
        if u_clean in _VOLUME_UNITS:
            return "PER_VOLUME"
        return "PER_UNIT"
    if unit_kind == "hour":
        return "PER_HOUR"
    if unit_kind == "day":
        return "PER_DAY"
    if unit_kind == "month":
        return "PER_MONTH"
    if unit_kind == "year":
        return "PER_YEAR"
    if unit_kind == "person_meal":
        return "PER_PERSON"
    if unit_kind == "lot":
        return "PER_LOT"
    if unit_kind == "forfait":
        return "FIXED_PRICE"
    if unit_kind in ("pack", "print_unit", "pharma_unit", "unit"):
        return "PER_UNIT"
    return "UNKNOWN"


def _needs_source_result(
    *,
    category: str,
    rationale: str,
    pricing_basis: str = "UNKNOWN",
    match_trace: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    return {
        "unit_min_ht": None,
        "unit_base_ht": None,
        "unit_max_ht": None,
        "category": category,
        "confidence": "low",
        "rationale": rationale,
        "pricing_basis": pricing_basis,
        "price_status": "NEEDS_SOURCE",
        "match_trace": match_trace or {"field": "none", "rule": "unclassified", "keyword": None},
    }


def _estimated_result(
    u_min: float,
    u_base: float,
    u_max: float,
    category: str,
    confidence: str,
    rationale: str,
    *,
    pricing_basis: str,
    match_trace: Dict[str, Optional[str]],
) -> Dict[str, Any]:
    return {
        "unit_min_ht": u_min,
        "unit_base_ht": u_base,
        "unit_max_ht": u_max,
        "category": category,
        "confidence": confidence,
        "rationale": rationale,
        "pricing_basis": pricing_basis,
        "price_status": "ESTIMATED",
        "match_trace": match_trace,
    }


def _find_in_fields(
    keywords: Tuple[str, ...],
    desig_norm: str,
    specs_clean: str,
    title_norm: str,
    *,
    allow_specs: bool = True,
    allow_title: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    """Designation-first keyword search, optional cleaned specs fallback, then optional title fallback."""
    hit = _match_any(keywords, desig_norm)
    if hit:
        return hit, "designation"
    if allow_specs:
        hit = _match_any(keywords, specs_clean)
        if hit:
            return hit, "specs"
    if allow_title and not desig_norm:
        hit = _match_any(keywords, title_norm)
        if hit:
            return hit, "tender_title"
    return None, None


def _estimate_line_with_trace(
    designation: str,
    specs: str,
    unit_raw: str,
    quantity: float,
    tender_title: str = "",
) -> Dict[str, Any]:
    """
    Spec-, unit-, and pricing-basis-aware cost estimation with auditable match trace.
    Returns ``unit_*_ht = None`` and ``price_status = "NEEDS_SOURCE"`` whenever no
    defensible catalog prior applies.
    """
    desig_norm = _norm(designation)
    specs_clean = _strip_specs_boilerplate(specs)
    title_norm = _norm(tender_title)
    unit_kind = _classify_unit(unit_raw)
    basis = _unit_kind_to_pricing_basis(unit_kind, unit_raw)
    # Only fall back to specs when designation is blank/very short or a generic header ("Art 2", "Lot 1").
    # This stops specs boilerplate/context from turning diplomas into scanners or desks into PCs.
    is_generic_desig = (
        not desig_norm
        or len(desig_norm) < 16
        or bool(re.match(r"^(?:art|article|lot|poste|item|n)\s*\.?\s*\d+\b", desig_norm))
    )
    allow_title_for_products = not desig_norm or len(desig_norm) < 12

    # 1. Metric / linear items (never apply per-equipment cost to meters!)
    if unit_kind == "metric":
        hit, field = _find_in_fields(("fibre optique", "foc", "monomode", "multimode"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
        if hit:
            return _estimated_result(25.0, 45.0, 85.0, "Câblage Fibre Optique", "medium", "Base ml fibre optique + tirage/raccordement", pricing_basis=basis, match_trace={"field": field, "rule": "1_metric_fibre", "keyword": hit})
        hit, field = _find_in_fields(("cable", "rj45", "cat6", "cat7", "ethernet", "goulotte", "chemin de cable", "fourreau", "tube"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
        if hit:
            return _estimated_result(18.0, 35.0, 75.0, "Câblage & Pose (ml)", "medium", "Base métrique câble/goulotte + pose", pricing_basis=basis, match_trace={"field": field, "rule": "1_metric_cable", "keyword": hit})
        hit, field = _find_in_fields(("peinture", "enduit", "carrelage", "etancheite", "revetement", "piste", "enrobe"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
        if hit:
            return _estimated_result(90.0, 180.0, 380.0, "Travaux / Surface", "low", "Base unitaire travaux au m²/ml (à métrer)", pricing_basis=basis, match_trace={"field": field, "rule": "1_metric_travaux", "keyword": hit})
        return _needs_source_result(
            category="Fourniture métrique / poids (À sourcer)",
            rationale="Unité métrique/poids sans catégorie tarifée — saisir un prix unitaire fournisseur (ex. bois, granulats, matières)",
            pricing_basis=basis,
            match_trace={"field": "unit_only", "rule": "1_metric_default_needs_source", "keyword": unit_raw},
        )

    # 2. Consumables / office packs
    if unit_kind == "pack":
        hit, field = _find_in_fields(("toner", "cartouche", "encre", "ruban"), desig_norm, specs_clean, title_norm, allow_title=allow_title_for_products)
        if hit:
            return _estimated_result(350.0, 650.0, 1400.0, "Consommables Impression", "medium", "Cartouche / toner OEM estimé", pricing_basis=basis, match_trace={"field": field, "rule": "2_pack_toner", "keyword": hit})
        hit, field = _find_in_fields(("cable", "connecteur", "rj45"), desig_norm, specs_clean, title_norm, allow_title=allow_title_for_products)
        if hit:
            return _estimated_result(750.0, 1400.0, 2600.0, "Rouleau / Boîte Câblage", "medium", "Bobine / boîte câblage réseau", pricing_basis=basis, match_trace={"field": field, "rule": "2_pack_cable", "keyword": hit})
        # Never price medical, radiology, surgical, or laboratory packs as generic 110 DH office boxes!
        med_hit, med_field = _find_in_fields(
            ("medical", "medico", "radio", "film", "fujifilm", "carestream", "agfa", "laboratoire", "reactif", "chirurg", "dentaire", "sterilis", "seringue", "gant", "diagnostic", "biolog", "echograph", "hospitalier", "pharmaceut"),
            desig_norm, specs_clean, title_norm, allow_title=True,
        )
        if med_hit:
            return _needs_source_result(
                category="Consommable médical / labo (À sourcer)",
                rationale="Boîte médicale / radiologie / laboratoire — prix variable selon marque et format, devis ou recherche web requis",
                pricing_basis=basis,
                match_trace={"field": med_field, "rule": "2_pack_medical_needs_source", "keyword": med_hit},
            )
        # Never price bulk industrial/chemical containers or technical spare parts as 110 DH office boxes!
        ind_hit, ind_field = _find_in_fields(
            ("bidon", "fut", "peinture", "vernis", "resine", "solvant", "huile moteur", "lubrifiant", "extincteur", "recharge", "filtre", "courroie", "batterie", "detecteur", "capteur", "soupape", "vanne", "pompe", "acide", "desinfectant", "chlore", "gaz"),
            desig_norm, specs_clean, title_norm, allow_title=True,
        )
        if not ind_hit and unit_raw in ("bidon", "fut", "fût"):
            ind_hit, ind_field = unit_raw, "unit_only"
        if ind_hit:
            return _needs_source_result(
                category="Consommable industriel / pièce technique (À sourcer)",
                rationale="Conditionnement industriel / bidon / pièce technique — prix variable selon volume et marque, devis requis",
                pricing_basis=basis,
                match_trace={"field": ind_field, "rule": "2_pack_industrial_needs_source", "keyword": ind_hit},
            )
        return _estimated_result(45.0, 110.0, 280.0, "Fournitures / Boîtes", "low", "Conditionnement consommable (boîte/ramette)", pricing_basis=basis, match_trace={"field": "unit_only", "rule": "2_pack_default", "keyword": unit_raw})

    # 3. Time-based services (J/H, mois, an)
    if unit_kind == "day":
        return _estimated_result(1200.0, 1550.0, 2200.0, "Ingénierie (J/H)", "medium", "TJM ingénierie / intégration Maroc", pricing_basis=basis, match_trace={"field": "unit_only", "rule": "3_day", "keyword": unit_raw})
    if unit_kind == "month":
        hit, field = _find_in_fields(("gardiennage", "securite", "nettoyage", "jardinage", "agent"), desig_norm, specs_clean, title_norm, allow_title=allow_title_for_products)
        if hit:
            return _estimated_result(3500.0, 5500.0, 12000.0, "Prestation Mensuelle", "medium", "Forfait mensuel équipe / site", pricing_basis=basis, match_trace={"field": field, "rule": "3_month_site", "keyword": hit})
        return _estimated_result(4000.0, 7500.0, 16000.0, "Maintenance / Infogérance (Mois)", "medium", "Redevance mensuelle support/SLA", pricing_basis=basis, match_trace={"field": "unit_only", "rule": "3_month_default", "keyword": unit_raw})
    if unit_kind == "year":
        return _estimated_result(18000.0, 36000.0, 80000.0, "Contrat Annuel / Licence", "low", "Abonnement / maintenance annuelle", pricing_basis=basis, match_trace={"field": "unit_only", "rule": "3_year", "keyword": unit_raw})

    # 3b. Non-IT units without verified catalog priors (explicitly NEEDS_SOURCE — never IT forfait!)
    if unit_kind in ("area", "print_unit", "person_meal", "pharma_unit", "hour"):
        labels = {
            "area": ("Surface / Topographie (À sourcer)", "Unité surfacique (HA/km²) — saisir tarif unitaire ou devis prestataire"),
            "print_unit": ("Impression / Reprographie (À sourcer)", "Unité copie/page/livret — saisir tarif imprimeur"),
            "person_meal": ("Restauration / Hébergement / Personne (À sourcer)", "Unité repas/nuitée/personne — saisir tarif fournisseur"),
            "pharma_unit": ("Produit pharmaceutique / médical (À sourcer)", "Unité médicale/ampoule — saisir tarif laboratoire/grossiste"),
            "hour": ("Prestation horaire (À sourcer)", "Unité horaire — saisir taux horaire HT"),
        }
        cat, rat = labels[unit_kind]
        return _needs_source_result(
            category=cat,
            rationale=rat,
            pricing_basis=basis,
            match_trace={"field": "unit_only", "rule": f"3b_{unit_kind}", "keyword": unit_raw},
        )

    # 3c. Consumables & Accessories BEFORE parent hardware devices!
    # Prevents "Toner pour photocopieur" -> 24k, "Câble imprimante USB" -> 4.4k,
    # "Piles CMOS serveur" -> 42k, "Souris pour ordinateur" -> 9.5k.
    hit, field = _find_in_fields(
        ("toner", "cartouche", "encre", "ink", "ruban", "tambour", "drum", "priport master"),
        desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=False,
    )
    if hit:
        return _estimated_result(350.0, 650.0, 1400.0, "Consommables Impression", "medium", "Consommable impression / toner / encre / master", pricing_basis=basis, match_trace={"field": field, "rule": "3c_print_consumable", "keyword": hit})
    # Guard parent hardware devices (e.g. "Tablette numérique iPad Air... avec chargeur/clavier"
    # or "Article 1" whose technical_specs describe an iPad/laptop/workstation plus its charger/cable)
    # without breaking accessories like "Souris Sans Fil pour ordinateur".
    _parent_src = f"{desig_norm} {specs_clean}" if is_generic_desig else desig_norm
    _parent_hw_re = re.compile(
        r"(?<!pour\s)(?<!pour\sun\s)(?<!pour\sune\s)(?<!compatible\s)(?<!compatible\savec\s)"
        r"\b(?:tablettes?|ipad|macbook|pc\s+portables?|ordinateurs?|laptops?|station\s+de\s+travail|workstation|serveurs?|imprimantes?|photocopieurs?|videoprojecteurs?)\b",
        re.IGNORECASE,
    )
    # Also ensure "pour <device>" right before the match doesn't falsely match as a parent device
    _is_parent_hw = False
    for _pm in _parent_hw_re.finditer(_parent_src):
        _prefix = _parent_src[max(0, _pm.start() - 28):_pm.start()]
        if not re.search(r"\b(?:pour|compatible|compatibles|destin[ée]e?s?\s+[àa])\b[^,.;]{0,18}$", _prefix, re.IGNORECASE):
            _is_parent_hw = True
            break

    if not _is_parent_hw:
        hit, field = _find_in_fields(
            ("pile", "piles", "batterie", "chargeur", "cordon", "adaptateur", "cable hdmi", "cable vga", "cable usb", "cable imprimante", "cable reseau", "clavier", "souris", "casque", "webcam", "cle usb"),
            desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=False,
        )
        if hit:
            return _estimated_result(45.0, 150.0, 480.0, "Accessoire / Consommable IT", "low", "Accessoire / câble / périphérique / pile — confirmer référence", pricing_basis=basis, match_trace={"field": field, "rule": "3c_it_accessory", "keyword": hit})

    # 4. High-Performance GPU / AI Workstation (e.g. ENSA #425550)
    gpu_hit, gpu_field = _find_in_fields(("station de calcul", "workstation", "station graphique", "station ia"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if not gpu_hit:
        gpu_tok, g_field = _find_in_fields(("cuda", "tensor", "tops", "gddr7", "gddr6x", "rtx", "quadro", "h100", "a100"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
        ctx_tok, _ = _find_in_fields(("carte graphique", "processeur", "ram", "ddr5", "ordinateur", "station"), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=allow_title_for_products)
        if gpu_tok and ctx_tok:
            gpu_hit, gpu_field = gpu_tok, g_field
    if gpu_hit:
        hi_hit, _ = _find_in_fields(("16 go gddr7", "16go gddr7", "gddr6x", "1 300 tops", "1300 tops", "8 900", "8900", "rtx 5090", "rtx 5080", "rtx 4090", "650 w"), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=allow_title_for_products)
        if hi_hit:
            return _estimated_result(
                48000.0, 65000.0, 95000.0,
                "Station Calcul GPU / IA Haute Perf.", "medium",
                "GPU ≥16 Go GDDR7 / ≥1300 TOPS + CPU 20T + 32 Go DDR5 + Écran + Win11 Pro (tarif distrib. Maroc)",
                pricing_basis=basis, match_trace={"field": gpu_field, "rule": "4_gpu_hi", "keyword": gpu_hit},
            )
        return _estimated_result(
            28000.0, 40000.0, 58000.0,
            "Station Calcul / Portable GPU", "medium",
            "Workstation / Laptop GPU CUDA (≥12 Go VRAM) + périphériques",
            pricing_basis=basis, match_trace={"field": gpu_field, "rule": "4_gpu_std", "keyword": gpu_hit},
        )

    # 5. Enterprise Servers / Storage Bays
    hit, field = _find_in_fields(("serveur", "server", "xeon", "epyc", "baie de stockage", "san", "nas"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        srv_present, _ = _find_in_fields(("serveur", "server"), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=allow_title_for_products)
        if hit == "nas" and not srv_present:
            return _estimated_result(5500.0, 11000.0, 22000.0, "Stockage NAS", "medium", "Boîtier NAS + disques entreprise", pricing_basis=basis, match_trace={"field": field, "rule": "5_nas", "keyword": hit})
        return _estimated_result(24000.0, 42000.0, 85000.0, "Serveur / Baie Entreprise", "medium", "Serveur rack/tour + RAM ECC + disques SAS/NVMe", pricing_basis=basis, match_trace={"field": field, "rule": "5_server", "keyword": hit})

    # 6. Network & Cybersecurity Appliances
    hit, field = _find_in_fields(("pare-feu", "firewall", "fortigate", "fortinet", "sophos", "palo alto", "utm"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(12000.0, 24000.0, 48000.0, "Sécurité / Pare-feu", "medium", "Appliance Firewall + licences sécurité", pricing_basis=basis, match_trace={"field": field, "rule": "6_firewall", "keyword": hit})
    hit, field = _find_in_fields(("switch", "commutateur", "coeur de reseau", "routeur", "cisco", "aruba"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        desktop_sw, _ = _find_in_fields(("5 port", "05 port", "5 ports", "05 ports", "8 port", "8 ports", "non manage"), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=False)
        if desktop_sw:
            return _estimated_result(180.0, 350.0, 750.0, "Switch Bureau Non Managé", "medium", "Switch bureau 5/8 ports non managé", pricing_basis=basis, match_trace={"field": field, "rule": "6_switch_desktop", "keyword": hit})
        poe_hit, _ = _find_in_fields(("poe", "48 port", "48p", "sfp+", "10g", "layer 3", "l3"), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=allow_title_for_products)
        if poe_hit:
            return _estimated_result(6500.0, 12500.0, 24000.0, "Switch PoE / L3 Managé", "medium", "Switch entreprise managé / PoE", pricing_basis=basis, match_trace={"field": field, "rule": "6_switch_poe", "keyword": hit})
        return _estimated_result(2800.0, 5800.0, 12000.0, "Équipement Réseau", "medium", "Switch / Routeur professionnel", pricing_basis=basis, match_trace={"field": field, "rule": "6_network", "keyword": hit})
    hit, field = _find_in_fields(("borne wifi", "point d'acces", "access point", "controle d'acces", "pointeuse", "biometrie"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(1800.0, 3400.0, 6500.0, "Wi-Fi / Contrôle d'Accès", "medium", "Borne Pro ou terminal contrôle d'accès", pricing_basis=basis, match_trace={"field": field, "rule": "6_wifi_access", "keyword": hit})

    # 6b. Tablets / iPad BEFORE CCTV so "caméra avant/arrière intégrées" in specs never triggers Caméra IP
    hit, field = _find_in_fields(
        ("ipad", "tablette numerique", "tablette tactile", "tablette professionnelle", "tablette"),
        desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products,
    )
    if hit:
        return _estimated_result(4200.0, 6800.0, 11500.0, "Tablette Pro / iPad", "medium", "Tablette professionnelle (confirmer puce / capacité)", pricing_basis=basis, match_trace={"field": field, "rule": "6b_tablet", "keyword": hit})

    # 7. CCTV / Video Surveillance
    hit, field = _find_in_fields(("nvr", "enregistreur video", "dvr", "vms"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(5500.0, 10500.0, 20000.0, "Enregistreur NVR / VMS", "medium", "NVR multi-canaux + disques surveillance", pricing_basis=basis, match_trace={"field": field, "rule": "7_nvr", "keyword": hit})
    hit, field = _find_in_fields(("camera", "videosurveillance", "telesurveillance", "ptz", "dome", "bullet"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        ptz_hit, _ = _find_in_fields(("ptz",), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=allow_title_for_products)
        if ptz_hit:
            return _estimated_result(4500.0, 8500.0, 16000.0, "Caméra PTZ", "medium", "Caméra motorisée PTZ professionnelle", pricing_basis=basis, match_trace={"field": field, "rule": "7_cam_ptz", "keyword": hit})
        return _estimated_result(1200.0, 2400.0, 4600.0, "Caméra IP", "medium", "Caméra IP surveillance + support/accessoires", pricing_basis=basis, match_trace={"field": field, "rule": "7_cam_ip", "keyword": hit})

    # 8. Office IT, Screens, Copiers, Projectors, UPS
    hit, field = _find_in_fields(("tableau interactif", "ecran interactif", "tbi", "affichage dynamique"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(14000.0, 22000.0, 36000.0, "Écran Interactif / TBI", "medium", "Dalle interactive grand format + support", pricing_basis=basis, match_trace={"field": field, "rule": "8_tbi", "keyword": hit})
    hit, field = _find_in_fields(("photocopieur", "copieur", "traceur", "plotter", "multifonction a3"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(14000.0, 24000.0, 45000.0, "Copieur / Traceur Pro", "medium", "Équipement impression A3/traceur", pricing_basis=basis, match_trace={"field": field, "rule": "8_copier", "keyword": hit})
    hit, field = _find_in_fields(("imprimante", "scanner", "videoprojecteur", "projecteur"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(2200.0, 4400.0, 9000.0, "Impression / Projection", "medium", "Imprimante laser / scanner / projecteur", pricing_basis=basis, match_trace={"field": field, "rule": "8_printer", "keyword": hit})
    hit, field = _find_in_fields(("onduleur", "ups"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        hi_ups, _ = _find_in_fields(("5 kva", "6 kva", "10 kva", "15 kva", "20 kva", "5kva", "10kva"), desig_norm, specs_clean, title_norm, allow_specs=True, allow_title=allow_title_for_products)
        if hi_ups:
            return _estimated_result(12000.0, 22000.0, 45000.0, "Onduleur Haute Capacité", "medium", "Onduleur On-Line ≥ 5 kVA", pricing_basis=basis, match_trace={"field": field, "rule": "8_ups_hi", "keyword": hit})
        return _estimated_result(1400.0, 3000.0, 6500.0, "Onduleur", "medium", "Onduleur Line-Interactive / Online standard", pricing_basis=basis, match_trace={"field": field, "rule": "8_ups_std", "keyword": hit})
    hit, field = _find_in_fields(("ordinateur", "pc", "laptop", "portable", "unite centrale", "poste de travail", "poste informatique"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(6500.0, 9500.0, 14500.0, "PC / Portable Pro", "medium", "Poste informatique bureautique pro + OS", pricing_basis=basis, match_trace={"field": field, "rule": "8_pc", "keyword": hit})
    hit, field = _find_in_fields(("tablette", "ipad", "smartphone", "pda"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(1800.0, 3400.0, 6500.0, "Tablette / Mobile Pro", "medium", "Terminal mobile / tablette professionnelle", pricing_basis=basis, match_trace={"field": field, "rule": "8_tablet", "keyword": hit})
    hit, field = _find_in_fields(("ecran", "moniteur", "televiseur", "tv"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(1500.0, 2600.0, 4800.0, "Écran / Moniteur", "medium", "Moniteur professionnel", pricing_basis=basis, match_trace={"field": field, "rule": "8_screen", "keyword": hit})
    hit, field = _find_in_fields(("disque dur", "ssd"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        return _estimated_result(220.0, 480.0, 1200.0, "Accessoire IT", "medium", "Périphérique / stockage unitaire", pricing_basis=basis, match_trace={"field": field, "rule": "8_accessory", "keyword": hit})

    # 9a. Software Licenses / SaaS
    hit, field = _find_in_fields(("licence", "abonnement", "saas", "antivirus", "office 365", "microsoft 365", "autocad", "adobe"), desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=allow_title_for_products)
    if hit:
        if quantity > 5:
            return _estimated_result(450.0, 950.0, 2400.0, "Licence par Poste", "medium", "Souscription unitaire par utilisateur/poste", pricing_basis=basis, match_trace={"field": field, "rule": "9a_lic_unit", "keyword": hit})
        return _estimated_result(8000.0, 18000.0, 45000.0, "Suite Logicielle / Licence", "low", "Pack licences / serveur logiciel", pricing_basis=basis, match_trace={"field": field, "rule": "9a_lic_pack", "keyword": hit})

    # 9b/9c/9d. Lump-sum forfait services — NEVER multiply across quantity > 1 or bleed from specs/title!
    forfait_rules = (
        ("9b_dev", ("developpement", "plateforme", "application", "site web", "refonte", "portail", "intelligence artificielle", "chatbot", "agent ia", "erp", "crm", "logiciel", "systeme d'information"), 22000.0, 45000.0, 95000.0, "Développement / Intégration IA-IT", "Estimation forfait étude + dev + recette (~30 J/H)"),
        ("9c_consulting", ("formation", "assistance", "audit", "etude", "conseil", "accompagnement"), 10000.0, 22000.0, 48000.0, "Prestation Conseil / Formation", "Forfait prestation intellectuelle / accompagnement"),
        ("9d_maintenance", ("maintenance", "entretien", "reparation", "nettoyage", "gardiennage", "jardinage"), 12000.0, 28000.0, 65000.0, "Maintenance / Service", "Forfait prestation service / entretien"),
    )
    for rcode, kws, umin, ubase, umax, cat, rat in forfait_rules:
        hit, field = _find_in_fields(kws, desig_norm, specs_clean, title_norm, allow_specs=is_generic_desig, allow_title=False)
        if hit:
            if quantity > 1.0:
                return _needs_source_result(
                    category=f"{cat} (Qté > 1 — À sourcer)",
                    rationale=f"Forfait détecté mais quantité = {quantity:g} — saisir un tarif unitaire réel pour éviter de multiplier un forfait",
                    pricing_basis=basis,
                    match_trace={"field": field, "rule": f"{rcode}_guarded_qty", "keyword": hit},
                )
            return _estimated_result(
                umin, ubase, umax, cat, "low", rat,
                pricing_basis="FIXED_PRICE",
                match_trace={"field": field, "rule": rcode, "keyword": hit},
            )

    # 10. Honest unclassified fallback (NEVER invent 5,000 DH or pretend 0.00 DH is a real price!)
    return _needs_source_result(
        category="Poste non classifié (À sourcer)",
        rationale="Aucun tarif catalogue fiable — saisir un prix fournisseur (non inclus dans le sous-total)",
        pricing_basis="UNKNOWN" if unit_kind == "unit" else basis,
        match_trace={"field": "none", "rule": "10_needs_source", "keyword": None},
    )


def _estimate_line_unit_cost(
    designation: str,
    specs: str,
    unit_raw: str,
    quantity: float,
    tender_title: str = "",
) -> Tuple[Optional[float], Optional[float], Optional[float], str, str, str]:
    """
    Backward-compatible tuple wrapper around ``_estimate_line_with_trace``.
    Returns (unit_min_ht, unit_base_ht, unit_max_ht, category_label, confidence, rationale).
    """
    res = _estimate_line_with_trace(designation, specs, unit_raw, quantity, tender_title)
    return (
        res["unit_min_ht"],
        res["unit_base_ht"],
        res["unit_max_ht"],
        res["category"],
        res["confidence"],
        res["rationale"],
    )


# Configurable Decree n° 2-22-431 (Art. 43–44) rejection thresholds relative to MO estimation (EMO).
DECREE_2_22_431_PRICE_THRESHOLDS: Dict[str, Dict[str, Optional[float]]] = {
    "travaux": {"oab_pct": -20.0, "excessive_pct": 20.0},
    "etudes": {"oab_pct": None, "excessive_pct": 20.0},
    "default": {"oab_pct": -25.0, "excessive_pct": 20.0},  # fournitures et services hors études
}


def compute_ao_price_zones(
    ao_estimation_mad: Optional[float],
    category_hint: str = "",
) -> Optional[Dict[str, Any]]:
    """Computes Decree 2-22-431 Art. 43–44 abnormally low (OAB) and excessive thresholds from MO estimation.

    Per Art. 44:
    - Travaux: OAB < -20%, excessive > +20%.
    - Fournitures et services (autres que les études): OAB < -25%, excessive > +20%.
    - Études: automatic -25% OAB threshold does NOT apply (distinct technical/financial evaluation).
    """
    if ao_estimation_mad is None or float(ao_estimation_mad) <= 0:
        return None
    emo = float(ao_estimation_mad)
    low = _norm(category_hint or "")
    is_travaux = any(k in low for k in ("travaux", "construction", "amenagement", "genie civil", "route", "voirie", "batiment"))
    is_etudes = (not is_travaux) and any(
        re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", low)
        for k in ("etude", "etudes", "maitrise d'oeuvre", "schema directeur", "assistance technique", "expertise", "audit")
    )
    if is_travaux:
        rule_key = "travaux"
        rule_label = "Travaux"
        note = "Art. 44 : offres > +20% (excessives) écartées d'office ; offres < -20% (OAB) soumises à demande de justifications écrites."
    elif is_etudes:
        rule_key = "etudes"
        rule_label = "Études"
        note = "Art. 44 : le seuil automatique OAB (-25%) vise les fournitures et services autres que les études (évaluation technique/financière spécifique)."
    else:
        rule_key = "default"
        rule_label = "Fournitures / Services (hors études)"
        note = "Offres > +20% (excessives) ou < -25% (OAB) écartées d'office par rapport à l'EMO."
    cfg = DECREE_2_22_431_PRICE_THRESHOLDS[rule_key]
    oab_pct = cfg["oab_pct"]
    exc_pct = cfg["excessive_pct"] or 20.0
    return {
        "rule_key": rule_key,
        "rule_label": rule_label,
        "estimation_mad": round(emo, 2),
        "oab_pct": oab_pct,
        "auto_oab_applicable": oab_pct is not None,
        "excessive_pct": exc_pct,
        "oab_threshold_mad": round(emo * (1.0 + oab_pct / 100.0), 2) if oab_pct is not None else None,
        "excessive_threshold_mad": round(emo * (1.0 + exc_pct / 100.0), 2),
        "legal_basis": "Décret 2-22-431 (Art. 43–44)",
        "note": note,
        "cps_principal_unit_prices_check": "Vérifier si le CPS prévoit l'examen des prix unitaires principaux (Art. 44).",
    }


def compute_selling_price_ht(
    cost_ht: float,
    margin_pct: float,
    margin_basis: str = "markup",
) -> Tuple[float, float, float]:
    """Single canonical pricing math helper shared by CostEstimator, v3/economics, and AI runner.

    Delegates all arithmetic to ``src.engine.pricing_math.compute_sell_from_cost`` (exact Decimal).
    Returns ``(selling_price_ht, gross_margin_mad, equivalent_other_pct)``.
    """
    from src.engine.pricing_math import compute_sell_from_cost

    res = compute_sell_from_cost(cost_ht, margin_pct, basis=margin_basis)
    other_pct = res["markup_pct"] if res["basis"] == "margin" else res["margin_on_price_pct"]
    return float(res["sell_ht"]), float(res["margin_mad"]), float(other_pct)


COST_COMPONENT_KEYS: Tuple[str, ...] = (
    "transport_ht",
    "customs_ht",
    "installation_ht",
    "labour_ht",
    "subcontracting_ht",
    "warranty_ht",
    "guarantee_fees_ht",
    "financing_ht",
    "overheads_ht",
    "contingency_ht",
)


def _build_line_evidence(
    *,
    price_status: str,
    override_evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ov = override_evidence if isinstance(override_evidence, dict) else {}
    if price_status == "INVALID_INPUT":
        return {
            "price_type": "unknown",
            "source_type": "unverified",
            "source_reference": None,
            "observed_at": None,
            "valid_until": None,
            "verification_status": "INVALID_INPUT",
        }
    if price_status == "NEEDS_SOURCE":
        return {
            "price_type": "unknown",
            "source_type": "unverified",
            "source_reference": None,
            "observed_at": None,
            "valid_until": None,
            "verification_status": "NEEDS_SOURCE",
        }
    if price_status == "BUDGET_ALLOCATION_SCENARIO":
        return {
            "price_type": "buyer_estimated_amount",
            "source_type": "ao_estimation",
            "source_reference": ov.get("source_reference") or "EMO officielle AO (allocation proportionnelle)",
            "observed_at": ov.get("observed_at"),
            "valid_until": ov.get("valid_until"),
            "verification_status": "UNVERIFIED",
        }
    if price_status == "MANUAL_UNVERIFIED":
        has_ref = bool(str(ov.get("source_reference") or "").strip())
        ev_type = str(ov.get("source_type") or ("supplier_quote" if has_ref else "manual_estimate")).strip()
        verified = has_ref and ev_type in ("supplier_quote", "purchase_invoice", "contracted_price")
        return {
            "price_type": "supplier_acquisition_cost",
            "source_type": ev_type,
            "source_reference": ov.get("source_reference") or None,
            "observed_at": ov.get("observed_at"),
            "valid_until": ov.get("valid_until"),
            "verification_status": "VERIFIED" if verified else "UNVERIFIED",
        }
    return {
        "price_type": "heuristic_estimate",
        "source_type": "rule_heuristic",
        "source_reference": None,
        "observed_at": None,
        "valid_until": None,
        "verification_status": "UNVERIFIED",
    }


def _build_line_confidence_4d(
    *,
    match_trace: Optional[Dict[str, Optional[str]]],
    qty_invalid: bool,
    unit_raw: Optional[str],
    price_status: str,
    evidence: Dict[str, Any],
) -> Dict[str, str]:
    field = (match_trace or {}).get("field") or "none"
    if field == "designation":
        class_conf = "high"
    elif field in ("specs", "unit_only"):
        class_conf = "medium"
    else:
        class_conf = "low"

    u_clean = _norm(unit_raw or "")
    if qty_invalid:
        qty_conf = "low"
    elif u_clean and u_clean not in ("u", "un", "unite", ""):
        qty_conf = "high"
    else:
        qty_conf = "medium"

    if evidence.get("verification_status") == "VERIFIED":
        ev_conf = "high"
    elif price_status in ("BUDGET_ALLOCATION_SCENARIO", "ESTIMATED"):
        ev_conf = "medium" if price_status == "BUDGET_ALLOCATION_SCENARIO" else "low"
    else:
        ev_conf = "low"

    return {
        "classification": class_conf,
        "quantity_unit": qty_conf,
        "price_evidence": ev_conf,
        "comparable_market": "none",
    }


def build_market_price_scenarios(
    *,
    price_stats: Optional[Dict[str, Any]],
    total_cost_ht: Optional[float] = None,
    tva_rate: float = 20.0,
) -> Dict[str, Any]:
    """Build market selling-price scenarios from Annexe B historical awards.

    IMPORTANT: Historical awarded prices are *market selling prices*, NEVER
    supplier acquisition costs. Always include a scope-normalization warning.
    """
    stats = price_stats if isinstance(price_stats, dict) else {}
    n = int(stats.get("count") or 0)
    median_ttc = float(stats.get("median_mad") or 0.0)
    p25_ttc = float(stats.get("p25_mad") or 0.0)
    p75_ttc = float(stats.get("p75_mad") or 0.0)
    avg_sim = float(stats.get("avg_similarity_pct") or 0.0)

    if n <= 0 or median_ttc <= 0:
        return {
            "reference_type": "MARKET_SELL_PRICE_REFERENCE",
            "available": False,
            "comparable_count": 0,
            "confidence": "none",
            "scenarios": [],
            "normalization_warning": None,
        }

    if n >= 5 and avg_sim >= 55.0:
        mkt_conf = "high"
    elif n >= 3:
        mkt_conf = "medium"
    else:
        mkt_conf = "low"

    tva_factor = 1.0 + (float(tva_rate) / 100.0)
    scenarios: List[Dict[str, Any]] = []
    if total_cost_ht is not None and float(total_cost_ht) > 0:
        be_ht = round(float(total_cost_ht), 2)
        be_ttc = round(be_ht * tva_factor, 2)
        scenarios.append({
            "key": "break_even",
            "label": "Plancher (0% marge)",
            "price_ttc": be_ttc,
            "implied_ht": be_ht,
            "note": "Coût complet HT + TVA (seuil de rentabilité interne).",
        })
    if p25_ttc > 0:
        scenarios.append({
            "key": "competitive_p25",
            "label": "Compétitif (P25 marché)",
            "price_ttc": round(p25_ttc, 2),
            "implied_ht": round(p25_ttc / tva_factor, 2),
            "note": "Quartile bas des marchés attribués similaires.",
        })
    scenarios.append({
        "key": "target_median",
        "label": "Cible (Médiane marché)",
        "price_ttc": round(median_ttc, 2),
        "implied_ht": round(median_ttc / tva_factor, 2),
        "note": "Médiane des prix attribués — ne représente pas le coût fournisseur.",
    })
    if p75_ttc > 0:
        scenarios.append({
            "key": "upper_p75",
            "label": "Haut (P75 marché)",
            "price_ttc": round(p75_ttc, 2),
            "implied_ht": round(p75_ttc / tva_factor, 2),
            "note": "Quartile haut des marchés attribués similaires.",
        })

    return {
        "reference_type": "MARKET_SELL_PRICE_REFERENCE",
        "available": True,
        "comparable_count": n,
        "confidence": mkt_conf,
        "median_ttc": round(median_ttc, 2),
        "p25_ttc": round(p25_ttc, 2) if p25_ttc > 0 else None,
        "p75_ttc": round(p75_ttc, 2) if p75_ttc > 0 else None,
        "scenarios": scenarios,
        "normalization_warning": (
            "Montants attribués globaux non normalisés par surface/quantité/livrables/date — "
            "à utiliser comme référence de prix de vente marché uniquement, jamais comme coût d'achat."
        ),
    }


class CostEstimator:
    """Computes realistic, spec-aware cost ranges and interactive margin projections."""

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
        buyer_cumulative_year_mad: Optional[float] = None,
        annex4_eligible: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Computes line-by-line cost estimates, HT cost range [min, base, max],
        floor price TTC, recommended quote TTC, status counts, and match traces.
        """
        items = list(line_items or [])
        saved_line_map: Dict[str, float] = {}
        saved_breakdowns: Dict[str, List[Dict[str, Any]]] = {}
        saved_evidence: Dict[str, Dict[str, Any]] = {}
        cost_components: Dict[str, float] = {k: 0.0 for k in COST_COMPONENT_KEYS}
        has_cost_components = False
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
                            saved_line_map[str(k)] = round(val, 2)
                    except (TypeError, ValueError):
                        pass
            raw_bds = saved_override.get("line_breakdowns") or {}
            if isinstance(raw_bds, dict):
                for k, v in raw_bds.items():
                    if isinstance(v, list) and v:
                        saved_breakdowns[str(k)] = [b for b in v if isinstance(b, dict)]
            raw_ev = saved_override.get("line_evidence") or {}
            if isinstance(raw_ev, dict):
                for k, v in raw_ev.items():
                    if isinstance(v, dict):
                        saved_evidence[str(k)] = v
            raw_comps = saved_override.get("cost_components_ht") or {}
            if isinstance(raw_comps, dict):
                for ck in COST_COMPONENT_KEYS:
                    if raw_comps.get(ck) is not None:
                        try:
                            cv = max(0.0, float(raw_comps[ck]))
                            cost_components[ck] = round(cv, 2)
                            if cv > 0:
                                has_cost_components = True
                        except (TypeError, ValueError):
                            pass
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
        basis_override = str((saved_override or {}).get("margin_basis") or margin_basis or "markup").strip().lower()
        is_price_basis = basis_override in ("price", "selling_price", "marge", "margin", "gross_margin")

        has_ao_est = ao_estimation_mad is not None and float(ao_estimation_mad) > 0
        line_estimates: List[Dict[str, Any]] = []
        total_min_ht = 0.0
        total_base_ht = 0.0
        total_max_ht = 0.0
        conf_ranks = {"high": 3, "medium": 2, "low": 1}
        min_conf_rank = 3
        any_user_override = len(saved_line_map) > 0
        unquantified_ao_lots_count = 0
        priced_lines_count = 0
        unresolved_lines_count = 0
        invalid_lines_count = 0

        if not items:
            est = _estimate_line_with_trace(
                designation=title or "",
                specs="",
                unit_raw="U",
                quantity=1.0,
                tender_title=title or "",
            )
            key = "0"
            u_min = est["unit_min_ht"]
            u_base = est["unit_base_ht"]
            u_max = est["unit_max_ht"]
            cat = est["category"]
            conf = est["confidence"]
            rat = est["rationale"]
            p_status = est["price_status"]
            p_basis = est["pricing_basis"]
            m_trace = est["match_trace"]

            if key in saved_line_map:
                u_base = saved_line_map[key]
                u_min = u_base
                u_max = u_base
                conf = "high"
                p_status = "MANUAL_UNVERIFIED"
                rat = "Coût unitaire saisi manuellement"
            elif has_ao_est:
                from src.engine.pricing_math import reverse_from_budget_ttc

                rev = reverse_from_budget_ttc(
                    budget_ttc=ao_estimation_mad,
                    target_pct=margin_pct,
                    basis="margin" if is_price_basis else "markup",
                    tva_rate=tva_rate,
                )
                implied = float(rev["max_total_cost_ht"])
                u_base = implied
                u_min = round(implied * 0.85, 2)
                u_max = round(implied * 1.15, 2)
                conf = "medium"
                p_status = "BUDGET_ALLOCATION_SCENARIO"
                rat = "Rétro-calculé depuis l'Estimation Officielle MO"

            if u_base is not None:
                total_min_ht = u_min if u_min is not None else u_base
                total_base_ht = u_base
                total_max_ht = u_max if u_max is not None else u_base
                priced_lines_count = 1
                min_conf_rank = conf_ranks.get(conf, 1)
            else:
                unresolved_lines_count = 1
                min_conf_rank = 1

            ev_obj = _build_line_evidence(price_status=p_status, override_evidence=saved_evidence.get(key))
            if ev_obj["verification_status"] == "VERIFIED" and p_status == "MANUAL_UNVERIFIED":
                p_status = "VERIFIED"
            conf_4d = _build_line_confidence_4d(
                match_trace=m_trace,
                qty_invalid=False,
                unit_raw="U",
                price_status=p_status,
                evidence=ev_obj,
            )
            line_estimates.append({
                "key": key,
                "item_order": 1,
                "designation": title or "Prestation globale",
                "unit": "U",
                "quantity": 1.0,
                "quantity_invalid": False,
                "unit_min_ht": round(u_min, 2) if u_min is not None else None,
                "unit_cost_ht": round(u_base, 2) if u_base is not None else None,
                "unit_max_ht": round(u_max, 2) if u_max is not None else None,
                "line_total_ht": round(u_base, 2) if u_base is not None else None,
                "category": cat,
                "confidence": conf,
                "confidence_dimensions": conf_4d,
                "evidence": ev_obj,
                "rationale": rat,
                "pricing_basis": p_basis,
                "price_status": p_status,
                "match_trace": m_trace,
                "is_overridden": key in saved_line_map,
                "breakdown": saved_breakdowns.get(key) or [],
            })
        else:
            raw_heuristics: List[Tuple[str, Any, Optional[float], bool, Dict[str, Any]]] = []
            heuristic_sum_ht = 0.0
            for idx, item in enumerate(items):
                raw_qty = getattr(item, "quantity", None)
                qty_invalid = False
                qty: Optional[float]
                try:
                    qty = float(raw_qty) if raw_qty is not None else None
                except (TypeError, ValueError):
                    qty = None
                if qty is None or qty <= 0:
                    qty_invalid = True
                    qty = None

                desig = str(getattr(item, "designation", None) or getattr(item, "title", None) or "").strip()
                specs = str(getattr(item, "technical_specs", None) or "").strip()
                unit_lbl = str(getattr(item, "unit", None) or "U").strip()
                order_num = getattr(item, "item_order", None) or (idx + 1)
                key = str(order_num)
                est = _estimate_line_with_trace(
                    designation=desig,
                    specs=specs,
                    unit_raw=unit_lbl,
                    quantity=qty if qty is not None else 0.0,
                    tender_title=title or "",
                )

                # Never fabricate a cost for un-quantified AO lot headers!
                is_lot_placeholder = (
                    str(source_type or "").lower() == "ao"
                    and unit_lbl.strip().lower() in ("lot", "lots")
                    and (qty is None or qty <= 1.0)
                    and est["confidence"] == "low"
                )
                if is_lot_placeholder and not has_ao_est and key not in saved_line_map:
                    est = _needs_source_result(
                        category="Lot AO non chiffré (DCE requis)",
                        rationale="Quantités unitaires absentes — charger le DCE ou saisir un coût",
                        pricing_basis="PER_LOT",
                        match_trace={"field": "unit_only", "rule": "ao_unquantified_lot", "keyword": unit_lbl},
                    )
                    unquantified_ao_lots_count += 1

                raw_heuristics.append((key, item, qty, qty_invalid, est))
                # For AO budget allocation, count base weight safely even when heuristic is NEEDS_SOURCE
                if qty is not None and qty > 0:
                    weight = est["unit_base_ht"] if est["unit_base_ht"] is not None else 1.0
                    heuristic_sum_ht += weight * qty

            # If anchored to AO official estimation without user override, allocate budget proportionally (honoring margin_basis!)
            if has_ao_est:
                from src.engine.pricing_math import reverse_from_budget_ttc

                ao_implied_ht: Optional[float] = float(
                    reverse_from_budget_ttc(
                        budget_ttc=ao_estimation_mad,
                        target_pct=margin_pct,
                        basis="margin" if is_price_basis else "markup",
                        tva_rate=tva_rate,
                    )["max_total_cost_ht"]
                )
            else:
                ao_implied_ht = None
            scale = (ao_implied_ht / heuristic_sum_ht) if (ao_implied_ht and heuristic_sum_ht > 0) else 1.0

            for idx, (key, item, qty, qty_invalid, est) in enumerate(raw_heuristics):
                order_num = getattr(item, "item_order", None) or (idx + 1)
                desig = str(getattr(item, "designation", None) or getattr(item, "title", None) or "").strip()
                unit_lbl = str(getattr(item, "unit", None) or "U").strip()
                u_min = est["unit_min_ht"]
                u_base = est["unit_base_ht"]
                u_max = est["unit_max_ht"]
                cat = est["category"]
                conf = est["confidence"]
                rat = est["rationale"]
                p_status = est["price_status"]
                p_basis = est["pricing_basis"]
                m_trace = est["match_trace"]

                if key in saved_line_map:
                    eff_base: Optional[float] = saved_line_map[key]
                    eff_min: Optional[float] = eff_base
                    eff_max: Optional[float] = eff_base
                    eff_conf = "high"
                    eff_status = "INVALID_INPUT" if qty_invalid else "MANUAL_UNVERIFIED"
                    eff_rat = "Coût unitaire saisi manuellement"
                elif has_ao_est and not any_user_override and not qty_invalid:
                    base_weight = u_base if u_base is not None else 1.0
                    eff_base = round(base_weight * scale, 2)
                    eff_min = round(eff_base * 0.85, 2)
                    eff_max = round(eff_base * 1.15, 2)
                    eff_conf = "high"
                    eff_status = "BUDGET_ALLOCATION_SCENARIO"
                    eff_rat = "Ventilé depuis l'Estimation Officielle MO"
                elif qty_invalid:
                    eff_base = None
                    eff_min = None
                    eff_max = None
                    eff_conf = "low"
                    eff_status = "INVALID_INPUT"
                    eff_rat = "Quantité absente ou invalide (≤ 0) — vérifier le BPU/bordereau"
                else:
                    eff_base = u_base
                    eff_min = u_min
                    eff_max = u_max
                    eff_conf = conf
                    eff_status = p_status
                    eff_rat = rat

                eff_line_total: Optional[float] = None
                if qty_invalid:
                    invalid_lines_count += 1
                    min_conf_rank = 1
                elif eff_base is None or qty is None:
                    unresolved_lines_count += 1
                    min_conf_rank = 1
                else:
                    priced_lines_count += 1
                    min_conf_rank = min(min_conf_rank, conf_ranks.get(eff_conf, 1))
                    total_min_ht += (eff_min if eff_min is not None else eff_base) * qty
                    total_base_ht += eff_base * qty
                    total_max_ht += (eff_max if eff_max is not None else eff_base) * qty
                    eff_line_total = round(eff_base * qty, 2)

                ev_obj = _build_line_evidence(price_status=eff_status, override_evidence=saved_evidence.get(key))
                if ev_obj["verification_status"] == "VERIFIED" and eff_status == "MANUAL_UNVERIFIED":
                    eff_status = "VERIFIED"
                conf_4d = _build_line_confidence_4d(
                    match_trace=m_trace,
                    qty_invalid=qty_invalid,
                    unit_raw=unit_lbl,
                    price_status=eff_status,
                    evidence=ev_obj,
                )
                line_estimates.append({
                    "key": key,
                    "item_order": order_num,
                    "designation": desig or f"Poste {order_num}",
                    "unit": unit_lbl,
                    "quantity": round(qty, 3) if qty is not None else None,
                    "quantity_invalid": qty_invalid,
                    "unit_min_ht": round(eff_min, 2) if eff_min is not None else None,
                    "unit_cost_ht": round(eff_base, 2) if eff_base is not None else None,
                    "unit_max_ht": round(eff_max, 2) if eff_max is not None else None,
                    "line_total_ht": eff_line_total,
                    "category": cat,
                    "confidence": eff_conf,
                    "confidence_dimensions": conf_4d,
                    "evidence": ev_obj,
                    "rationale": eff_rat,
                    "pricing_basis": p_basis,
                    "price_status": eff_status,
                    "match_trace": m_trace,
                    "is_overridden": key in saved_line_map,
                    "breakdown": saved_breakdowns.get(key) or [],
                })

        has_unquantified_ao_lots = unquantified_ao_lots_count > 0 and not has_ao_est and not any_user_override
        is_complete_estimate = unresolved_lines_count == 0 and invalid_lines_count == 0
        is_priceable = priced_lines_count > 0 and not (has_unquantified_ao_lots and total_base_ht <= 0.0)

        if has_cost_components:
            logistics_cost = round(sum(cost_components.values()), 2)
            cost_breakdown_mode = "structured_components"
        elif custom_logistics is not None:
            logistics_cost = custom_logistics
            cost_components["transport_ht"] = round(custom_logistics, 2)
            cost_breakdown_mode = "flat_legacy"
        elif not is_priceable or ((has_ao_est or has_unquantified_ao_lots) and not any_user_override):
            logistics_cost = 0.0
            cost_breakdown_mode = "flat_legacy"
        else:
            logistics_cost = float(default_logistics_mad)
            cost_components["transport_ht"] = round(float(default_logistics_mad), 2)
            cost_breakdown_mode = "flat_legacy"

        subtotal_ht = total_base_ht + logistics_cost
        selling_price_ht, gross_margin_mad, other_pct = compute_selling_price_ht(
            subtotal_ht, margin_pct, margin_basis="price" if is_price_basis else "markup"
        )
        # Support mixed per-line TVA rates when items declare distinct tva_rate values (0/7/10/14/20%)
        from src.engine.pricing_math import compute_per_line_tva, ht_to_ttc as _pm_ht_to_ttc

        item_tva_rates = []
        for it_obj, le_obj in zip(items, line_estimates):
            raw_it_tva = getattr(it_obj, "tva_rate", None)
            if raw_it_tva is not None and le_obj.get("line_total_ht") is not None:
                try:
                    item_tva_rates.append({"line_cost_ht": le_obj["line_total_ht"], "tva_rate": float(raw_it_tva)})
                except (TypeError, ValueError):
                    pass
        distinct_tvas = {r["tva_rate"] for r in item_tva_rates}
        if len(distinct_tvas) > 1 and total_base_ht > 0 and custom_tva is None:
            sell_ratio = (selling_price_ht / total_base_ht) if total_base_ht > 0 else 1.0
            sell_tva_lines = [{"line_sell_ht": round(r["line_cost_ht"] * sell_ratio, 2), "tva_rate": r["tva_rate"]} for r in item_tva_rates]
            tva_sell_res = compute_per_line_tva(sell_tva_lines, default_tva_rate=tva_rate, amount_key="line_sell_ht")
            tva_floor_res = compute_per_line_tva(item_tva_rates, default_tva_rate=tva_rate, amount_key="line_cost_ht")
            floor_price_ttc = float(tva_floor_res["total_ttc"]) + float(_pm_ht_to_ttc(logistics_cost, tva_rate=tva_rate)["ttc"])
            recommended_bid_ttc = float(tva_sell_res["total_ttc"])
            eff_tva_display = float(tva_sell_res["effective_tva_rate"])
        else:
            eff_tva_display = round(tva_rate, 2)
            floor_price_ttc = float(_pm_ht_to_ttc(subtotal_ht, tva_rate=tva_rate)["ttc"])
            recommended_bid_ttc = float(_pm_ht_to_ttc(selling_price_ht, tva_rate=tva_rate)["ttc"])
        markup_on_cost_pct = other_pct if is_price_basis else round(margin_pct, 2)
        gross_margin_on_price_pct = round(margin_pct, 2) if is_price_basis else other_pct

        if any_user_override:
            estimation_source = "user_override"
            overall_confidence = "high" if is_complete_estimate else "medium"
            is_sourced = True
        elif has_ao_est:
            estimation_source = "ao_estimation"
            overall_confidence = "high"
            is_sourced = True
        else:
            estimation_source = "auto_specs_heuristic"
            overall_confidence = {3: "high", 2: "medium", 1: "low"}.get(min_conf_rank, "low")
            is_sourced = False

        from src.engine.procurement_compliance import ProcurementComplianceEngine

        compliance = ProcurementComplianceEngine.evaluate(
            source_type=source_type,
            recommended_bid_ttc=recommended_bid_ttc,
            ao_estimation_mad=ao_estimation_mad,
            category_hint=title or "",
            buyer_cumulative_year_mad=buyer_cumulative_year_mad,
            annex4_eligible=annex4_eligible,
            ao_zone_builder=compute_ao_price_zones,
        )
        statutory_cap = compliance["statutory_cap_mad"]
        pricing_warning_type: Optional[str] = compliance["pricing_warning_type"]
        warnings: List[str] = []
        unreliable_reason: Optional[str] = None
        if has_unquantified_ao_lots and total_base_ht <= 0.0:
            unreliable_reason = (
                "Données insuffisantes pour chiffrer : lots AO sans quantités unitaires (DCE/BPU requis) "
                "ni estimation officielle."
            )
            warnings.append(unreliable_reason)
        elif not is_priceable:
            unreliable_reason = (
                f"Chiffrage à sourcer : {unresolved_lines_count} poste(s) sans tarif catalogue "
                f"et {invalid_lines_count} poste(s) à quantité invalide."
            )
            warnings.append(unreliable_reason)
        elif not is_complete_estimate:
            warnings.append(
                f"Sous-total partiel : {unresolved_lines_count} poste(s) à sourcer"
                + (f" et {invalid_lines_count} quantité(s) invalide(s)" if invalid_lines_count else "")
                + " non inclus dans le total."
            )
        elif not is_sourced:
            warnings.append("Coût estimé par heuristique catalogue — vérifiez auprès d'un fournisseur avant soumission.")

        warnings.extend(compliance["warnings"])

        verified_lines_count = sum(1 for ln in line_estimates if (ln.get("evidence") or {}).get("verification_status") == "VERIFIED")
        if any_user_override:
            amount_semantics = "VERIFIED_LANDED_COST" if (is_complete_estimate and verified_lines_count == len(line_estimates) and len(line_estimates) > 0) else "MANUAL_LANDED_COST"
        elif has_ao_est:
            amount_semantics = "BUDGET_ALLOCATION_SCENARIO"
        elif not is_priceable:
            amount_semantics = "NEEDS_SOURCE"
        elif not is_complete_estimate:
            amount_semantics = "PARTIAL_HEURISTIC_COST"
        else:
            amount_semantics = "HEURISTIC_COST"

        if is_complete_estimate and verified_lines_count == len(line_estimates) and len(line_estimates) > 0:
            ev_dim = "high"
        elif has_ao_est:
            ev_dim = "medium"
        else:
            ev_dim = "low"
        confidence_dimensions = {
            "classification": "high" if line_estimates and all((ln.get("confidence_dimensions") or {}).get("classification") == "high" for ln in line_estimates) else ("medium" if line_estimates and any((ln.get("confidence_dimensions") or {}).get("classification") in ("high", "medium") for ln in line_estimates) else "low"),
            "quantity_unit": "low" if invalid_lines_count > 0 else ("high" if line_estimates and all((ln.get("confidence_dimensions") or {}).get("quantity_unit") == "high" for ln in line_estimates) else "medium"),
            "price_evidence": ev_dim,
            "comparable_market": "none",
        }

        return {
            "portal_id": portal_id,
            "source_type": source_type,
            "amount_semantics": amount_semantics,
            "line_item_count": len(line_estimates),
            "priced_lines_count": priced_lines_count,
            "verified_lines_count": verified_lines_count,
            "unresolved_lines_count": unresolved_lines_count,
            "invalid_lines_count": invalid_lines_count,
            "is_complete_estimate": is_complete_estimate,
            "estimation_mad": float(ao_estimation_mad) if has_ao_est else None,
            "cost_min_ht": round(total_min_ht, 2),
            "base_cost_ht": round(total_base_ht, 2),
            "cost_max_ht": round(total_max_ht, 2),
            "logistics_cost_mad": round(logistics_cost, 2),
            "cost_breakdown_mode": cost_breakdown_mode,
            "cost_components_ht": cost_components,
            "selling_price_ht": selling_price_ht,
            "tva_rate": eff_tva_display,
            "floor_price_ttc": floor_price_ttc,
            "recommended_bid_ttc": recommended_bid_ttc,
            "gross_margin_mad": gross_margin_mad,
            "target_margin_pct": round(margin_pct, 2),
            "margin_basis": "selling_price" if is_price_basis else "markup_on_cost",
            "markup_on_cost_pct": markup_on_cost_pct,
            "gross_margin_on_price_pct": gross_margin_on_price_pct,
            "statutory_cap_mad": statutory_cap,
            "is_within_statutory_cap": compliance["is_within_statutory_cap"],
            "pricing_warning_type": pricing_warning_type,
            "compliance_engine_version": compliance["engine_version"],
            "article_91_compliance": compliance["article_91_compliance"],
            "estimation_source": estimation_source,
            "confidence": overall_confidence,
            "confidence_dimensions": confidence_dimensions,
            "is_sourced": is_sourced,
            "is_priceable": is_priceable,
            "has_unquantified_ao_lots": has_unquantified_ao_lots,
            "unreliable_reason": unreliable_reason,
            "price_zone_rules": compliance["price_zone_rules"],
            "line_estimates": line_estimates,
            "warnings": warnings,
        }
