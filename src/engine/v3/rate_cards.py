"""3D Moroccan Specialist Rate Cards, Scale-Tier Classifier, Wholesale Waterfall & CPS Staffing Preload.

Replaces the flat 4-tier IT salary grid (`junior/confirmed/senior/lead`) with a structured,
auditable 3D costing model:
  1. `role_specialty` × `seniority` × `sourcing_mode` (`INTERNAL_LOADED` | `EXTERNAL_FREELANCE` | `PARTNER_SUBCONTRACT`)
  2. `scale_tier` (`BDC_LEAN` | `AO_STANDARD` | `AO_ENTERPRISE`)
  3. Wholesale & Import Channel Waterfall (`b2c_retail` -> wholesale bridge; `international_fallback` -> CIF+DI+TPI+transit)
  4. Dedicated CPS `Moyens Humains / Profils exigés` excerpt extractor.

All monetary outputs use exact `Decimal` (`ROUND_HALF_UP`) via `src.engine.pricing_math`.
"""

from __future__ import annotations

from decimal import Decimal
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine.pricing_math import q2, to_dec


VALID_SENIORITIES = ("junior", "confirmed", "senior", "principal_expert")
SENIORITY_ALIASES = {
    "lead": "principal_expert",
    "expert": "principal_expert",
    "principal": "principal_expert",
    "architect": "principal_expert",
    "mid": "confirmed",
    "intermediaire": "confirmed",
    "confirmé": "confirmed",
}
VALID_SOURCING_MODES = ("INTERNAL_LOADED", "EXTERNAL_FREELANCE", "PARTNER_SUBCONTRACT")
VALID_WBS_PHASES = (
    "cadrage",
    "build",
    "security_compliance",
    "qa_recette",
    "deploy_training",
    "governance_pmo",
    "warranty_reversibility",
)

# Statutory / niche certifications that typically require PARTNER_SUBCONTRACT if absent from tenant profile
_NICHE_CERT_RE = re.compile(
    r"\b(passi|dgssi|iso\s*27001\s*la|oscp|cissp|agr[ée]ment\s+bet|onssa|semac|architecte\s+dplg|igt)\b",
    re.IGNORECASE,
)

# Indicative Moroccan baseline rate cards (HT/day, MAD).
# `internal_base`: unloaded employer cost/day (loaded via utilization_rate & overhead_pct).
# `external_freelance`: Moroccan freelance/consultant market day rate HT.
# `partner_subcontract`: certified partner / PASSI / BET / OEM specialist day rate HT.
MOROCCAN_ROLE_RATE_CARDS_HT: Dict[str, Dict[str, Dict[str, float]]] = {
    # --- IT & Digital ---
    "dev_web_mobile": {
        "internal_base": {"junior": 600.0, "confirmed": 950.0, "senior": 1400.0, "principal_expert": 1850.0},
        "external_freelance": {"junior": 1200.0, "confirmed": 2000.0, "senior": 3000.0, "principal_expert": 4000.0},
        "partner_subcontract": {"junior": 1600.0, "confirmed": 2600.0, "senior": 3800.0, "principal_expert": 5000.0},
    },
    "data_bi_ai": {
        "internal_base": {"junior": 750.0, "confirmed": 1250.0, "senior": 1950.0, "principal_expert": 2700.0},
        "external_freelance": {"junior": 1600.0, "confirmed": 2800.0, "senior": 4500.0, "principal_expert": 6200.0},
        "partner_subcontract": {"junior": 2200.0, "confirmed": 3600.0, "senior": 5500.0, "principal_expert": 7500.0},
    },
    "erp_sap_oracle": {
        "internal_base": {"junior": 900.0, "confirmed": 1500.0, "senior": 2300.0, "principal_expert": 3200.0},
        "external_freelance": {"junior": 2000.0, "confirmed": 3500.0, "senior": 5500.0, "principal_expert": 7800.0},
        "partner_subcontract": {"junior": 2600.0, "confirmed": 4500.0, "senior": 6800.0, "principal_expert": 9200.0},
    },
    "cloud_devops": {
        "internal_base": {"junior": 750.0, "confirmed": 1250.0, "senior": 1950.0, "principal_expert": 2700.0},
        "external_freelance": {"junior": 1600.0, "confirmed": 2800.0, "senior": 4400.0, "principal_expert": 6000.0},
        "partner_subcontract": {"junior": 2200.0, "confirmed": 3600.0, "senior": 5400.0, "principal_expert": 7200.0},
    },
    "cybersecurity_passi": {
        "internal_base": {"junior": 950.0, "confirmed": 1550.0, "senior": 2450.0, "principal_expert": 3500.0},
        "external_freelance": {"junior": 2200.0, "confirmed": 3800.0, "senior": 5800.0, "principal_expert": 8000.0},
        "partner_subcontract": {"junior": 2800.0, "confirmed": 4800.0, "senior": 7000.0, "principal_expert": 9500.0},
    },
    "pmo_chef_projet": {
        "internal_base": {"junior": 700.0, "confirmed": 1150.0, "senior": 1750.0, "principal_expert": 2400.0},
        "external_freelance": {"junior": 1500.0, "confirmed": 2500.0, "senior": 3800.0, "principal_expert": 5200.0},
        "partner_subcontract": {"junior": 2000.0, "confirmed": 3200.0, "senior": 4800.0, "principal_expert": 6500.0},
    },
    "ux_ui_qa": {
        "internal_base": {"junior": 550.0, "confirmed": 850.0, "senior": 1250.0, "principal_expert": 1650.0},
        "external_freelance": {"junior": 1100.0, "confirmed": 1800.0, "senior": 2600.0, "principal_expert": 3500.0},
        "partner_subcontract": {"junior": 1500.0, "confirmed": 2300.0, "senior": 3300.0, "principal_expert": 4400.0},
    },
    "trainer_change": {
        "internal_base": {"junior": 600.0, "confirmed": 950.0, "senior": 1450.0, "principal_expert": 2000.0},
        "external_freelance": {"junior": 1300.0, "confirmed": 2200.0, "senior": 3200.0, "principal_expert": 4500.0},
        "partner_subcontract": {"junior": 1800.0, "confirmed": 2800.0, "senior": 4200.0, "principal_expert": 5800.0},
    },
    # --- Studies & Advisory ---
    "amoa_fonctionnel": {
        "internal_base": {"junior": 700.0, "confirmed": 1150.0, "senior": 1750.0, "principal_expert": 2450.0},
        "external_freelance": {"junior": 1500.0, "confirmed": 2600.0, "senior": 4000.0, "principal_expert": 5500.0},
        "partner_subcontract": {"junior": 2000.0, "confirmed": 3400.0, "senior": 5000.0, "principal_expert": 6800.0},
    },
    "expert_metier_niche": {
        "internal_base": {"junior": 850.0, "confirmed": 1350.0, "senior": 2100.0, "principal_expert": 3200.0},
        "external_freelance": {"junior": 2000.0, "confirmed": 3500.0, "senior": 5500.0, "principal_expert": 8500.0},
        "partner_subcontract": {"junior": 2600.0, "confirmed": 4500.0, "senior": 7000.0, "principal_expert": 10500.0},
    },
    "auditor_financier_juridique": {
        "internal_base": {"junior": 800.0, "confirmed": 1300.0, "senior": 2000.0, "principal_expert": 3000.0},
        "external_freelance": {"junior": 1800.0, "confirmed": 3200.0, "senior": 5000.0, "principal_expert": 7500.0},
        "partner_subcontract": {"junior": 2500.0, "confirmed": 4200.0, "senior": 6500.0, "principal_expert": 9500.0},
    },
    "bet_ingenieur_etude": {
        "internal_base": {"junior": 650.0, "confirmed": 1050.0, "senior": 1650.0, "principal_expert": 2400.0},
        "external_freelance": {"junior": 1400.0, "confirmed": 2400.0, "senior": 3800.0, "principal_expert": 5500.0},
        "partner_subcontract": {"junior": 1900.0, "confirmed": 3200.0, "senior": 4800.0, "principal_expert": 7000.0},
    },
    # --- BTP / Works / Technical Field ---
    "btp_ingenieur_etat": {
        "internal_base": {"junior": 600.0, "confirmed": 950.0, "senior": 1500.0, "principal_expert": 2200.0},
        "external_freelance": {"junior": 1200.0, "confirmed": 2000.0, "senior": 3200.0, "principal_expert": 4600.0},
        "partner_subcontract": {"junior": 1600.0, "confirmed": 2600.0, "senior": 4000.0, "principal_expert": 5800.0},
    },
    "conducteur_travaux": {
        "internal_base": {"junior": 450.0, "confirmed": 700.0, "senior": 1050.0, "principal_expert": 1450.0},
        "external_freelance": {"junior": 900.0, "confirmed": 1400.0, "senior": 2100.0, "principal_expert": 2900.0},
        "partner_subcontract": {"junior": 1200.0, "confirmed": 1800.0, "senior": 2700.0, "principal_expert": 3600.0},
    },
    "technicien_terrain_cctv_elec": {
        "internal_base": {"junior": 320.0, "confirmed": 450.0, "senior": 650.0, "principal_expert": 900.0},
        "external_freelance": {"junior": 600.0, "confirmed": 900.0, "senior": 1300.0, "principal_expert": 1800.0},
        "partner_subcontract": {"junior": 800.0, "confirmed": 1150.0, "senior": 1650.0, "principal_expert": 2200.0},
    },
    "ouvrier_qualifie": {
        "internal_base": {"junior": 220.0, "confirmed": 300.0, "senior": 420.0, "principal_expert": 550.0},
        "external_freelance": {"junior": 350.0, "confirmed": 480.0, "senior": 650.0, "principal_expert": 850.0},
        "partner_subcontract": {"junior": 450.0, "confirmed": 600.0, "senior": 800.0, "principal_expert": 1050.0},
    },
    # --- Medical / Industrial ---
    "ingenieur_biomedical": {
        "internal_base": {"junior": 650.0, "confirmed": 1050.0, "senior": 1600.0, "principal_expert": 2300.0},
        "external_freelance": {"junior": 1400.0, "confirmed": 2400.0, "senior": 3600.0, "principal_expert": 5200.0},
        "partner_subcontract": {"junior": 1900.0, "confirmed": 3200.0, "senior": 4800.0, "principal_expert": 6800.0},
    },
    "technicien_metrologie_sav": {
        "internal_base": {"junior": 400.0, "confirmed": 620.0, "senior": 900.0, "principal_expert": 1250.0},
        "external_freelance": {"junior": 850.0, "confirmed": 1300.0, "senior": 1900.0, "principal_expert": 2600.0},
        "partner_subcontract": {"junior": 1100.0, "confirmed": 1700.0, "senior": 2500.0, "principal_expert": 3400.0},
    },
}

ROLE_SPECIALTIES = tuple(MOROCCAN_ROLE_RATE_CARDS_HT.keys())


def normalize_seniority(raw: Optional[str]) -> str:
    s = str(raw or "confirmed").strip().lower()
    if s in VALID_SENIORITIES:
        return s
    return SENIORITY_ALIASES.get(s, "confirmed")


def normalize_sourcing_mode(raw: Optional[str]) -> str:
    s = str(raw or "INTERNAL_LOADED").strip().upper()
    if s in VALID_SOURCING_MODES:
        return s
    if "SUBCONTRACT" in s or "PARTNER" in s or "SOUS" in s:
        return "PARTNER_SUBCONTRACT"
    if "EXTERNAL" in s or "FREELANCE" in s:
        return "EXTERNAL_FREELANCE"
    return "INTERNAL_LOADED"


def resolve_specialist_tjm_ht(
    role_specialty: Optional[str],
    seniority: Optional[str] = "confirmed",
    sourcing_mode: Optional[str] = "INTERNAL_LOADED",
    *,
    tenant_rate_card: Optional[Dict[str, Dict[str, float]]] = None,
    tenant_internal_roles: Optional[Sequence[str]] = None,
    tenant_certifications: Optional[Sequence[str]] = None,
    required_certifications: Optional[Sequence[str]] = None,
    utilization_rate: float = 0.78,
    overhead_pct: float = 0.12,
) -> Dict[str, Any]:
    """Resolve exact Decimal daily cost HT for `(role_specialty, seniority, sourcing_mode)`.

    Never silently collapses an unknown specialist role to generic `confirmed` without flagging
    `unmapped=True` and `needs_quote=True`. Auto-promotes to `PARTNER_SUBCONTRACT` when a
    statutory/niche certification is required by CPS and absent from tenant certifications.
    """
    role_key = str(role_specialty or "").strip().lower()
    sen = normalize_seniority(seniority)
    mode = normalize_sourcing_mode(sourcing_mode)
    warnings: List[str] = []
    needs_quote = False
    unmapped = False

    # Check statutory/niche certifications against tenant profile
    req_certs = [str(c).strip() for c in (required_certifications or []) if str(c).strip()]
    ten_certs_low = " ".join(str(c).lower() for c in (tenant_certifications or []))
    if req_certs:
        missing_niche = [
            c for c in req_certs
            if _NICHE_CERT_RE.search(c) and c.lower() not in ten_certs_low
        ]
        if missing_niche and mode == "INTERNAL_LOADED":
            mode = "PARTNER_SUBCONTRACT"
            needs_quote = True
            warnings.append(f"SUBCONTRACT_QUOTE_REQUIRED: certifications absentes du profil ({', '.join(missing_niche[:3])})")

    # If tenant explicitly declared internal roles and this role isn't in them -> external/subcontract
    if tenant_internal_roles:
        ten_roles = {str(r).strip().lower() for r in tenant_internal_roles if str(r).strip()}
        if role_key and role_key not in ten_roles and mode == "INTERNAL_LOADED":
            mode = "EXTERNAL_FREELANCE"
            needs_quote = True
            warnings.append(f"EXTERNAL_STAFFING_REQUIRED: '{role_key}' absent de l'équipe interne")

    if mode == "PARTNER_SUBCONTRACT":
        needs_quote = True

    # 1. Tenant custom rate card override first
    if isinstance(tenant_rate_card, dict) and role_key in tenant_rate_card:
        t_row = tenant_rate_card[role_key]
        if isinstance(t_row, dict) and t_row.get(sen) is not None:
            tjm_d = q2(to_dec(t_row[sen]))
            return {
                "role_specialty": role_key,
                "seniority": sen,
                "sourcing_mode": mode,
                "tjm_ht": float(tjm_d),
                "source": "TENANT_RATE_CARD",
                "unmapped": False,
                "needs_quote": needs_quote,
                "warnings": warnings,
            }

    # 2. Standard 3D Moroccan baseline rate card
    card = MOROCCAN_ROLE_RATE_CARDS_HT.get(role_key)
    if card is None:
        unmapped = True
        needs_quote = True
        warnings.append(f"UNMAPPED_SPECIALIST_ROLE: '{role_key or 'unknown'}' — devis/grille requis")
        # Fallback to expert_metier_niche if external/subcontract, else dev_web_mobile
        card = MOROCCAN_ROLE_RATE_CARDS_HT["expert_metier_niche" if mode != "INTERNAL_LOADED" else "dev_web_mobile"]

    if mode == "INTERNAL_LOADED":
        raw_base = to_dec(card["internal_base"][sen])
        util_d = max(Decimal("0.45"), min(Decimal("1.00"), to_dec(utilization_rate, "0.78")))
        ov_d = max(Decimal("0.00"), min(Decimal("0.60"), to_dec(overhead_pct, "0.12")))
        tjm_d = q2((raw_base / util_d) * (Decimal("1") + ov_d))
    elif mode == "EXTERNAL_FREELANCE":
        tjm_d = q2(to_dec(card["external_freelance"][sen]))
    else:
        tjm_d = q2(to_dec(card["partner_subcontract"][sen]))

    return {
        "role_specialty": role_key or "unmapped",
        "seniority": sen,
        "sourcing_mode": mode,
        "tjm_ht": float(tjm_d),
        "source": "MOROCCAN_BASELINE_3D" if not unmapped else "UNMAPPED_FALLBACK",
        "unmapped": unmapped,
        "needs_quote": needs_quote,
        "warnings": warnings,
    }


def classify_tender_scale_tier(
    *,
    source_type: str = "bdc",
    estimation_mad: Optional[float] = None,
    dce_text: str = "",
    line_count: int = 0,
) -> Dict[str, Any]:
    """Classify procedure scale (`BDC_LEAN` | `AO_STANDARD` | `AO_ENTERPRISE`) to calibrate WBS/governance."""
    st = str(source_type or "bdc").strip().lower()
    est = float(estimation_mad) if (estimation_mad is not None and float(estimation_mad) > 0) else None
    dce_low = str(dce_text or "").lower()

    enterprise_signals = sum(
        1 for pat in (
            r"\bpassi\b|\bdgssi\b|\biso\s*27001\b",
            r"\br[ée]versibilit[ée]\b",
            r"\bcopil\b|\bcomop\b|\bpqa\b|\bpas\b|\bpaq\b",
            r"\bvabf\b|\bvsr\b|\bpr[ée]production\b",
            r"\baooi\b|international",
        )
        if re.search(pat, dce_low)
    )

    if st != "ao" and (est is None or est <= 500_000.0):
        return {
            "scale_tier": "BDC_LEAN",
            "governance_overhead_band": (0.10, 0.15),
            "label": "BDC PME (Art. 91 ≤ 500k DH — gouvernance légère)",
        }
    if (est is not None and est >= 3_000_000.0) or enterprise_signals >= 2 or line_count >= 30:
        return {
            "scale_tier": "AO_ENTERPRISE",
            "governance_overhead_band": (0.40, 0.60),
            "label": "Grand AO Structurant (> 3M DH ou forte gouvernance/sécurité CPS)",
        }
    return {
        "scale_tier": "AO_STANDARD",
        "governance_overhead_band": (0.25, 0.35),
        "label": "AO Standard (500k–3M DH — gouvernance et recette formelles)",
    }


# Sector-aware Moroccan import landed-cost multipliers (freight + customs DI + 0.25% TPI + transit/dédouanement)
_IMPORT_LANDED_MULT_BY_SECTOR: Dict[str, Tuple[Decimal, str]] = {
    "it_hardware": (Decimal("1.14"), "import IT (~2.5% DI + fret + transit = +14%)"),
    "cctv_security": (Decimal("1.18"), "import sécurité/CCTV (+18% rendu Maroc)"),
    "medical_pharma": (Decimal("1.20"), "import médical/labo (+20% fret + dédouanement)"),
    "bureau_mobilier": (Decimal("1.35"), "import mobilier (~25-40% DI + fret = +35%)"),
    "textile_habillement_epi": (Decimal("1.32"), "import textile/EPI (+32% rendu Maroc)"),
    "default": (Decimal("1.22"), "import international (+22% fret + douane + transit estimés)"),
}


def compute_wholesale_channel_bridge(
    unit_ht_mad: Any,
    *,
    source_kind: str = "moroccan_retailer",
    price_tier: Optional[str] = None,
    market_scope: str = "morocco",
    volume_qty: float = 1.0,
    archetype: str = "SKU_HARDWARE",
    sector: str = "default",
) -> Dict[str, Any]:
    """Bridge observed web price HT to Moroccan B2B wholesale / landed purchase cost HT (exact Decimal).

    - B2C retail (`moroccan_retailer` / `marketplace` / `b2c_retail`): applies retail-to-wholesale discount
      by volume tier (`-15% / -22% / -30%` on base), tagged `ESTIMATED_WHOLESALE_FROM_RETAIL` + `needs_quote=True`.
    - Tier-1 distributor / local wholesale: applies volume/OEM deal-reg band (`0% / -5% / -8% / -15%`).
    - International fallback (`market_scope == "international_fallback"` or `price_tier == "import_exworks"`):
      applies sector Moroccan landed-import multiplier (`1.14×` to `1.35×`) instead of bare `1.00`.
    """
    u_d = q2(max(Decimal("0"), to_dec(unit_ht_mad)))
    vol = max(1.0, float(volume_qty or 1.0))
    sk = str(source_kind or "moroccan_retailer").strip().lower()
    pt = str(price_tier or "").strip().lower()
    ms = str(market_scope or "morocco").strip().lower()
    arch = str(archetype or "SKU_HARDWARE").strip().upper()

    if ms == "international_fallback" or pt == "import_exworks":
        imp_mult, imp_note = _IMPORT_LANDED_MULT_BY_SECTOR.get(
            str(sector or "default").strip().lower(),
            _IMPORT_LANDED_MULT_BY_SECTOR["default"],
        )
        low_d = q2(u_d * (imp_mult - Decimal("0.05")))
        base_d = q2(u_d * imp_mult)
        high_d = q2(u_d * (imp_mult + Decimal("0.10")))
        return {
            "unit_low_ht": float(low_d),
            "unit_base_ht": float(base_d),
            "unit_high_ht": float(high_d),
            "channel_tag": "IMPORT_LANDED_ESTIMATE",
            "channel_note": imp_note,
            "needs_quote": True,
        }

    if arch == "SAAS_LICENSE":
        if vol <= 5:
            lo_m, ba_m, hi_m, note = Decimal("0.95"), Decimal("1.00"), Decimal("1.05"), "petit volume ≤5 : -5% / public / +5%"
        elif vol >= 50:
            lo_m, ba_m, hi_m, note = Decimal("0.75"), Decimal("0.88"), Decimal("1.00"), "remise CSP/volume ≥50 : -25% / -12% / public"
        else:
            lo_m, ba_m, hi_m, note = Decimal("0.85"), Decimal("0.93"), Decimal("1.02"), "remise CSP 6–49 : -15% / -7% / +2%"
        return {
            "unit_low_ht": float(q2(u_d * lo_m)),
            "unit_base_ht": float(q2(u_d * ba_m)),
            "unit_high_ht": float(q2(u_d * hi_m)),
            "channel_tag": "SAAS_CSP_CHANNEL",
            "channel_note": note,
            "needs_quote": vol >= 20,
        }

    is_b2c = pt == "b2c_retail" or sk in ("moroccan_retailer", "marketplace", "google_search_snippet")
    if is_b2c:
        if vol <= 5:
            lo_m, ba_m, hi_m, note = Decimal("0.80"), Decimal("0.85"), Decimal("0.95"), "pont vitrine B2C→gros (1–5 u) : -15% base"
        elif vol >= 50:
            lo_m, ba_m, hi_m, note = Decimal("0.62"), Decimal("0.70"), Decimal("0.82"), "pont vitrine B2C→grossiste/OEM (≥50 u) : -30% base"
        else:
            lo_m, ba_m, hi_m, note = Decimal("0.70"), Decimal("0.78"), Decimal("0.90"), "pont vitrine B2C→gros (6–49 u) : -22% base"
        return {
            "unit_low_ht": float(q2(u_d * lo_m)),
            "unit_base_ht": float(q2(u_d * ba_m)),
            "unit_high_ht": float(q2(u_d * hi_m)),
            "channel_tag": "ESTIMATED_WHOLESALE_FROM_RETAIL",
            "channel_note": note,
            "needs_quote": True,
        }

    # Authorized Moroccan distributor / local wholesale
    if vol <= 5:
        lo_m, ba_m, hi_m, note = Decimal("0.95"), Decimal("1.00"), Decimal("1.05"), "distributeur agréé (1–5 u) : tarif gros"
    elif vol >= 50:
        lo_m, ba_m, hi_m, note = Decimal("0.78"), Decimal("0.85"), Decimal("0.95"), "distributeur agréé / deal-reg OEM (≥50 u) : -15% base"
    elif vol >= 20:
        lo_m, ba_m, hi_m, note = Decimal("0.85"), Decimal("0.92"), Decimal("1.00"), "distributeur agréé (20–49 u) : -8% base"
    else:
        lo_m, ba_m, hi_m, note = Decimal("0.90"), Decimal("0.95"), Decimal("1.02"), "distributeur agréé (6–19 u) : -5% base"
    return {
        "unit_low_ht": float(q2(u_d * lo_m)),
        "unit_base_ht": float(q2(u_d * ba_m)),
        "unit_high_ht": float(q2(u_d * hi_m)),
        "channel_tag": "TIER1_DISTRIBUTOR",
        "channel_note": note,
        "needs_quote": vol >= 20,
    }


_STAFFING_SIGNAL_RE = re.compile(
    r"\b([ée]quipe(?:\s+projet)?|moyens?\s+humains?|profils?\s+exig[ée]s?|chef\s+de\s+projet|"
    r"intervenants?|exp[ée]rience\s+minimale|dipl[ôo]me|curriculum\s+vitae|\bcv\b|"
    r"certification|passi|dgssi|pmp|iso\s*27001|itil|encadrement|expert|architecte|ing[ée]nieur)\b",
    re.IGNORECASE,
)


def extract_cps_staffing_excerpts(
    dce_bundle: Optional[Dict[str, Any]],
    *,
    max_excerpts: int = 4,
    snippet_chars: int = 1200,
) -> List[str]:
    """Extract dedicated RC/CPS `Moyens Humains / Équipe / Certifications` snippets so specialist profiles are never truncated."""
    files = list((dce_bundle or {}).get("files_included") or [])
    if not files:
        return []
    scored: List[Tuple[int, int, str]] = []
    seq = 0
    for f in files[:10]:
        fname = str(f.get("filename") or "piece")
        txt = str(f.get("text") or "").strip()
        if not txt:
            continue
        for start in range(0, min(len(txt), 60000), snippet_chars):
            win = txt[start : start + snippet_chars].strip()
            if len(win) < 40:
                continue
            hits = len({m.group(0).lower() for m in _STAFFING_SIGNAL_RE.finditer(win)})
            if hits >= 2:
                scored.append((hits, seq, f"[{fname} · ÉQUIPE/PROFILS] {win}"))
                seq += 1
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [s[2] for s in scored[:max_excerpts]]
