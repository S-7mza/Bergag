"""
Moroccan Public Procurement DB-Calibrated Competition & Market Priors.

Calibrated from 378,188 historical `awards` rows (2025–2026) in production PostgreSQL
(see `docs/audits/scoring_full_audit_2026-12-29.md`, Sections 6 & 7).

Replaces the legacy hardcoded `avg_bidders = 6.0` assumption with sector-specific
and amount-band priors (true global average: 16.5 bidders per BDC).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, Optional

GLOBAL_DEFAULT_AVG_DEVIS: float = 16.5
GLOBAL_DEFAULT_AVG_TTC: float = 220_000.0
GLOBAL_DEFAULT_INFRUCT_PCT: float = 16.1

BDC_SWEET_SPOT_MIN_MAD: float = 200_000.0
BDC_SWEET_SPOT_MAX_MAD: float = 500_000.0
BDC_SWEET_SPOT_AVG_DEVIS: float = 14.6
BDC_CROWDED_BAND_AVG_DEVIS: float = 18.0  # 50k–100k DH TTC band

# Exact 2025–2026 Moroccan award priors across all 20 canonical sectors
SECTOR_PRIORS: Dict[str, Dict[str, float]] = {
    "chimie_labo_traitement_eau": {
        "avg_devis": 7.2,
        "avg_ttc": 134_598.0,
        "infruct_pct": 22.5,
    },
    "bascule_mondial": {
        "avg_devis": 7.4,
        "avg_ttc": 96_918.0,
        "infruct_pct": 26.5,
    },
    "medical_pharma": {
        "avg_devis": 7.7,
        "avg_ttc": 538_613.0,
        "infruct_pct": 22.5,
    },
    "transport_vehicules": {
        "avg_devis": 12.3,
        "avg_ttc": 229_878.0,
        "infruct_pct": 17.0,
    },
    "outillage_quincaillerie_atelier": {
        "avg_devis": 12.5,
        "avg_ttc": 50_669.0,
        "infruct_pct": 17.8,
    },
    "software_data": {
        "avg_devis": 13.3,
        "avg_ttc": 696_079.0,
        "infruct_pct": 14.2,
    },
    "incendie_securite_industrielle": {
        "avg_devis": 13.4,
        "avg_ttc": 139_469.0,
        "infruct_pct": 9.3,
    },
    "restauration_alimentaire": {
        "avg_devis": 14.4,
        "avg_ttc": 109_636.0,
        "infruct_pct": 14.4,
    },
    "bureau_mobilier": {
        "avg_devis": 15.2,
        "avg_ttc": 111_630.0,
        "infruct_pct": 14.0,
    },
    "etudes_conseil": {
        "avg_devis": 15.4,
        "avg_ttc": 145_091.0,
        "infruct_pct": 12.3,
    },
    "textile_habillement_epi": {
        "avg_devis": 15.4,
        "avg_ttc": 188_485.0,
        "infruct_pct": 14.6,
    },
    "communication_event": {
        "avg_devis": 15.6,
        "avg_ttc": 87_003.0,
        "infruct_pct": 11.3,
    },
    "equipement_agriculture_irrig": {
        "avg_devis": 15.8,
        "avg_ttc": 524_634.0,
        "infruct_pct": 15.2,
    },
    "froid_cuisines_equipement_hotelier": {
        "avg_devis": 18.4,
        "avg_ttc": 122_754.0,
        "infruct_pct": 21.9,
    },
    "it_hardware": {
        "avg_devis": 18.9,
        "avg_ttc": 84_312.0,
        "infruct_pct": 17.1,
    },
    "cctv_security": {
        "avg_devis": 21.0,
        "avg_ttc": 183_237.0,
        "infruct_pct": 21.0,
    },
    "nettoyage_gardiennage": {
        "avg_devis": 23.1,
        "avg_ttc": 225_766.0,
        "infruct_pct": 22.3,
    },
    "btp_construction": {
        "avg_devis": 24.0,
        "avg_ttc": 1_413_080.0,
        "infruct_pct": 14.2,
    },
    "electricite_fluides": {
        "avg_devis": 24.5,
        "avg_ttc": 320_498.0,
        "infruct_pct": 17.3,
    },
    "autre": {
        "avg_devis": 15.4,
        "avg_ttc": 467_309.0,
        "infruct_pct": 16.1,
    },
}

# BDC competition curve by TTC amount band (2025–2026)
BDC_AMOUNT_BAND_PRIORS: Dict[str, float] = {
    "<20k": 16.4,
    "20k-50k": 17.9,
    "50k-100k": 18.0,
    "100k-200k": 17.7,
    "200k-500k": 14.6,  # Sweet spot (-19% fewer competitors than 50k–100k)
    ">=500k": 13.2,
}

# Normalized display-name / alias hints for mapping YAML `profile_name` or domain labels
_SECTOR_ALIAS_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("chimie_labo_traitement_eau", ("chimie", "laboratoire", "traitement des eaux", "traitement eau", "reactif")),
    ("bascule_mondial", ("bascule", "pesage", "balance", "metrologie")),
    ("medical_pharma", ("medical", "medicaux", "pharmacie", "pharma", "hospitalier")),
    ("transport_vehicules", ("vehicule", "engin", "pieces de rechange", "carburant", "transport", "automobile")),
    ("outillage_quincaillerie_atelier", ("outillage", "quincaillerie", "atelier")),
    ("software_data", ("logiciel", "developpement web", "data", "donnees", "solutions numeriques", "special_ai_hybrid", "portail web", "api")),
    ("incendie_securite_industrielle", ("incendie", "extincteur", "signalisation hse", "securite industrielle")),
    ("restauration_alimentaire", ("restauration", "traiteur", "denrees alimentaires", "alimentaire")),
    ("bureau_mobilier", ("fournitures de bureau", "papeterie", "mobilier")),
    ("etudes_conseil", ("etudes", "conseil", "audit", "formation professionnelle")),
    ("textile_habillement_epi", ("habillement", "textile", "uniforme", "epi")),
    ("communication_event", ("communication", "evenementiel", "impression", "audiovisuel")),
    ("equipement_agriculture_irrig", ("agriculture", "irrigation", "plants", "materiel rural")),
    ("froid_cuisines_equipement_hotelier", ("froid commercial", "cuisines collectives", "electromenager", "hotelier")),
    ("it_hardware", ("materiel informatique", "bureautique", "reseaux", "it hardware")),
    ("cctv_security", ("videosurveillance", "controle d'acces", "controle dacces", "securite electronique", "cctv")),
    ("nettoyage_gardiennage", ("nettoyage", "securite physique", "gardiennage", "hygiene")),
    ("btp_construction", ("btp", "construction", "genie civil", "amenagement")),
    ("electricite_fluides", ("electricite", "climatisation", "energie", "fluides")),
)


def _normalize_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = ascii_only.lower().strip()
    lowered = lowered.replace("’", "'")
    return re.sub(r"\s+", " ", lowered)


def resolve_sector_slug(profile_name_or_slug: Optional[str]) -> Optional[str]:
    """
    Resolve a canonical sector slug from a slug string, legacy bracketed slug
    (e.g. `[software_data]`), YAML `profile_name`, or `primary_domain` label.
    Returns `None` if no match can be determined.
    """
    if not profile_name_or_slug:
        return None
    raw = str(profile_name_or_slug).strip()
    if not raw:
        return None

    # Exact or bracket-stripped slug check
    slug_candidate = raw.strip("[]() ").lower()
    if slug_candidate in SECTOR_PRIORS:
        return slug_candidate
    if slug_candidate == "special_ai_hybrid":
        return "software_data"

    # Normalized exact match (handles hyphens / spaces)
    norm = _normalize_text(raw)
    underscored = re.sub(r"[^a-z0-9]+", "_", norm).strip("_")
    if underscored in SECTOR_PRIORS:
        return underscored
    if underscored == "special_ai_hybrid":
        return "software_data"

    # Check if a known slug appears verbatim in the string
    for slug in SECTOR_PRIORS:
        if slug != "autre" and slug in norm:
            return slug

    # Alias keyword matching for French YAML display names
    for slug, keywords in _SECTOR_ALIAS_PATTERNS:
        if any(kw in norm for kw in keywords):
            return slug

    return None


def get_sector_prior(sector_slug: Optional[str]) -> Dict[str, float]:
    """
    Return the calibrated prior dict (`avg_devis`, `avg_ttc`, `infruct_pct`)
    for a sector slug or profile name. Falls back to `SECTOR_PRIORS["autre"]`
    when explicitly `"autre"`, or global defaults otherwise.
    """
    resolved = resolve_sector_slug(sector_slug)
    if resolved and resolved in SECTOR_PRIORS:
        return dict(SECTOR_PRIORS[resolved])
    return {
        "avg_devis": GLOBAL_DEFAULT_AVG_DEVIS,
        "avg_ttc": GLOBAL_DEFAULT_AVG_TTC,
        "infruct_pct": GLOBAL_DEFAULT_INFRUCT_PCT,
    }


def _get_amount_band_avg_devis(amount_ttc: float) -> float:
    val = float(amount_ttc)
    if val < 20_000.0:
        return BDC_AMOUNT_BAND_PRIORS["<20k"]
    if val < 50_000.0:
        return BDC_AMOUNT_BAND_PRIORS["20k-50k"]
    if val < 100_000.0:
        return BDC_AMOUNT_BAND_PRIORS["50k-100k"]
    if val < 200_000.0:
        return BDC_AMOUNT_BAND_PRIORS["100k-200k"]
    if val <= 500_000.0:
        return BDC_AMOUNT_BAND_PRIORS["200k-500k"]
    return BDC_AMOUNT_BAND_PRIORS[">=500k"]


def is_bdc_sweet_spot(amount_ttc: Optional[float]) -> bool:
    """
    Return True when amount TTC lies in the empirical BDC competition sweet spot
    (200,000–500,000 DH TTC: 14.6 avg bidders vs 18.0 at 50k–100k DH).
    """
    if amount_ttc is None:
        return False
    try:
        val = float(amount_ttc)
    except (TypeError, ValueError):
        return False
    return BDC_SWEET_SPOT_MIN_MAD <= val <= BDC_SWEET_SPOT_MAX_MAD


def get_expected_bidders(
    sector_slug: Optional[str] = None,
    amount_ttc: Optional[float] = None,
    buyer_avg_devis: Optional[float] = None,
) -> float:
    """
    Estimate expected number of competing bidders (`avg_devis`) by combining:
      1. Sector prior (2025–2026 Moroccan awards, 7.2–24.5 bidders)
      2. Amount-band prior (13.2–18.0 bidders)
      3. Optional buyer-specific historical average (blended 50/50 with prior)
    Falls back to `GLOBAL_DEFAULT_AVG_DEVIS` (16.5) when no signals are provided.
    """
    resolved = resolve_sector_slug(sector_slug)
    has_specific_sector = resolved is not None and resolved != "autre"
    has_amount = False
    band_devis: Optional[float] = None
    if amount_ttc is not None:
        try:
            amt = float(amount_ttc)
            if amt > 0:
                has_amount = True
                band_devis = _get_amount_band_avg_devis(amt)
        except (TypeError, ValueError):
            pass

    if has_specific_sector and has_amount and band_devis is not None:
        base_prior = 0.65 * SECTOR_PRIORS[resolved]["avg_devis"] + 0.35 * band_devis
    elif has_specific_sector:
        base_prior = SECTOR_PRIORS[resolved]["avg_devis"]
    elif has_amount and band_devis is not None:
        base_prior = band_devis
    elif resolved == "autre":
        base_prior = SECTOR_PRIORS["autre"]["avg_devis"]
    else:
        base_prior = GLOBAL_DEFAULT_AVG_DEVIS

    if buyer_avg_devis is not None:
        try:
            b_val = float(buyer_avg_devis)
            if b_val > 0:
                base_prior = 0.50 * b_val + 0.50 * base_prior
        except (TypeError, ValueError):
            pass

    return round(max(1.0, base_prior), 1)


def get_competition_adjustment_z(avg_devis: float) -> float:
    """
    Smooth Axis-Z point adjustment anchored at `GLOBAL_DEFAULT_AVG_DEVIS` (16.5).
    - Niche markets (~7.2 bidders) earn up to +15.0 pts.
    - Sweet-spot/moderate (13.3–14.6 bidders) earn +2.9 to +4.8 pts.
    - Hyper-competitive markets (21–24.5 bidders) lose -6.8 to -12.0 pts (floor -18.0).
    """
    try:
        bidders = max(1.0, float(avg_devis))
    except (TypeError, ValueError):
        return 0.0
    raw = (GLOBAL_DEFAULT_AVG_DEVIS - bidders) * 1.5
    return round(max(-18.0, min(15.0, raw)), 1)
