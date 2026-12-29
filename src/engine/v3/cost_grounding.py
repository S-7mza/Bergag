"""Unified Grounded Costing & WBS Engine (Mostachar v3.1).

Shared by both Pre-Bid Analysis and Post-Mortem Forensics.
Core invariant: *LLM decomposes & sources, Python calculates.*

5-Tier Cost Provenance Hierarchy:
  1. USER_QUOTE         (HIGH)         — Written quote / user pricing override
  2. WEB_GROUNDED       (HIGH/MEDIUM)  — Verified Google Search URL (FX-normalized to MAD HT)
  3. CPS_WBS_ESTIMATE   (MEDIUM)       — Explicit tasks × JH × Moroccan TJM from read DCE PDFs
  4. COMPARABLE_IMPLIED (LOW_MEDIUM)   — Back-calculated from Annexe B / prior award
  5. REGEX_HEURISTIC    (LOW_HEURISTIC)— Legacy auto_specs_heuristic (never definitive!)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import statistics
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.agent.price_research import (
    DEFAULT_FX_TO_MAD,
    list_price_evidence,
    run_and_store_price_research,
)

logger = logging.getLogger(__name__)

# Default Moroccan PME INTERNAL COST grid (HT/day, loaded salary ÷ 20 working days — NOT ESN billing rates!)
DEFAULT_MOROCCAN_TJM_GRID_HT: Dict[str, float] = {
    "junior": 600.0,
    "confirmed": 1000.0,
    "senior": 1500.0,
    "lead": 2000.0,
}

# Moroccan BDC/AO real-world operating-model presets (single source of truth shared with JS simulator)
MOROCCAN_OPERATING_PRESETS: List[Dict[str, Any]] = [
    {
        "code": "pme_internal",
        "label": "Équipe interne PME",
        "short_label": "Interne PME",
        "archetypes": ["EFFORT_WBS", "WORKS_SDP"],
        "description": "Salariés en interne (coût employeur CNSS/AMO ÷ 20 j, hors marge commerciale).",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 0.0,
    },
    {
        "code": "cms_reuse",
        "label": "Usine / CMS / Kit réutilisé",
        "short_label": "CMS / Kit",
        "archetypes": ["EFFORT_WBS"],
        "description": "Thème/briques déjà développés + adaptation rapide + hébergement mutualisé.",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 0.45,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 0.5,
        "discount_pct": 0.0,
    },
    {
        "code": "freelance_local",
        "label": "Freelance / Sous-traitance locale",
        "short_label": "Freelance",
        "archetypes": ["EFFORT_WBS", "WORKS_SDP"],
        "description": "Auto-entrepreneurs / freelances payés à la tâche (charges fixes réduites).",
        "tjm_grid_ht": {"junior": 550.0, "confirmed": 850.0, "senior": 1200.0, "lead": 1600.0},
        "jh_multiplier": 0.70,
        "overhead_multiplier": 0.90,
        "infra_multiplier": 0.80,
        "discount_pct": 0.0,
    },
    {
        "code": "reference_play",
        "label": "Prise de référence (Pénétration)",
        "short_label": "Référence",
        "archetypes": ["EFFORT_WBS", "SKU_HARDWARE", "SAAS_LICENSE", "WORKS_SDP"],
        "description": "Nouvel entrant acceptant une marge quasi nulle pour obtenir l'attestation de référence.",
        "tjm_grid_ht": {"junior": 500.0, "confirmed": 800.0, "senior": 1200.0, "lead": 1600.0},
        "jh_multiplier": 0.75,
        "overhead_multiplier": 0.90,
        "infra_multiplier": 0.80,
        "discount_pct": 15.0,
    },
    {
        "code": "esn_custom",
        "label": "ESN / Sur-mesure strict",
        "short_label": "ESN Strict",
        "archetypes": ["EFFORT_WBS"],
        "description": "Équipe dédiée senior, architecture from-scratch, QA et SLA formels (coût facturé).",
        "tjm_grid_ht": {"junior": 1800.0, "confirmed": 2600.0, "senior": 3500.0, "lead": 4500.0},
        "jh_multiplier": 1.15,
        "overhead_multiplier": 1.15,
        "infra_multiplier": 1.25,
        "discount_pct": 0.0,
    },
    {
        "code": "tier1_csp",
        "label": "Distributeur Tier-1 / Partenaire CSP",
        "short_label": "Tier-1 / CSP",
        "archetypes": ["SKU_HARDWARE", "SAAS_LICENSE"],
        "description": "Achat direct grossiste/éditeur avec remise volume/partenaire (-15%).",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 15.0,
    },
    {
        "code": "local_stock_wholesale",
        "label": "Grossiste / Stock local",
        "short_label": "Grossiste",
        "archetypes": ["SKU_HARDWARE", "SAAS_LICENSE"],
        "description": "Approvisionnement revendeur Maroc standard (-5% sur prix public).",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 5.0,
    },
    {
        "code": "public_retail",
        "label": "Prix public / Détail",
        "short_label": "Prix public",
        "archetypes": ["SKU_HARDWARE", "SAAS_LICENSE"],
        "description": "Achat au prix catalogue sans remise partenaire (+0%).",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 0.0,
    },
    {
        "code": "ad_agency_managed",
        "label": "Agence + achat média standard",
        "short_label": "Agence média",
        "archetypes": ["AD_MEDIA_SPEND"],
        "description": "Budget média réel (CPI/CPC) + frais de gestion d'agence et créatifs.",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 0.0,
    },
    {
        "code": "ad_performance_direct",
        "label": "Optimisation ciblage (-20% CPI)",
        "short_label": "Ciblage opti.",
        "archetypes": ["AD_MEDIA_SPEND"],
        "description": "Meilleur ciblage / ASO organique réduisant le coût média unitaire d'environ 20%.",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 20.0,
    },
    {
        "code": "labor_smig_strict",
        "label": "Conformité SMIG + charges",
        "short_label": "SMIG légal",
        "archetypes": ["LABOR_FTE_FLOOR"],
        "description": "Plancher légal Maroc 2026 (SMIG 3 423 DH brut + CNSS/AMO + remplacements).",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 0.0,
    },
    {
        "code": "labor_optimized_ops",
        "label": "Exploitation mutualisée (-8%)",
        "short_label": "Mutualisé",
        "archetypes": ["LABOR_FTE_FLOOR"],
        "description": "Mutualisation de la relève / supervision sur plusieurs sites voisins.",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 8.0,
    },
    {
        "code": "catering_standard",
        "label": "Tarif traiteur / hôtel standard",
        "short_label": "Standard",
        "archetypes": ["PER_DIEM_UNIT"],
        "description": "Tarif unitaire moyen par personne et par jour (hors TVA 10%).",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 0.0,
    },
    {
        "code": "catering_volume",
        "label": "Achat volume / convention (-15%)",
        "short_label": "Tarif volume",
        "archetypes": ["PER_DIEM_UNIT"],
        "description": "Tarif négocié groupe / convention hôtelière ou restauration collective.",
        "tjm_grid_ht": {"junior": 600.0, "confirmed": 1000.0, "senior": 1500.0, "lead": 2000.0},
        "jh_multiplier": 1.0,
        "overhead_multiplier": 1.0,
        "infra_multiplier": 1.0,
        "discount_pct": 15.0,
    },
]

# Official Morocco 2026 SMIG floor (Decree n° 2.25.983, effective 1 Jan 2026: 17.92 DH/h × 191 h)
MOROCCAN_SMIG_2026_GROSS_MAD: float = 3422.72
MOROCCAN_SMIG_2026_EMPLOYER_HT: float = 4144.56  # Gross + CNSS (581.17) + AMO (140.67)
MOROCCAN_SMIG_2026_LOADED_FTE_HT: float = 4560.0  # Incl. ~10% AT/TFP/congés payés provision

FTE_COVERAGE_FACTORS: Dict[str, Tuple[float, str]] = {
    "24_7": (3.8, "24h/24 · 7j/7 (relève + repos + congés)"),
    "day_6d": (1.15, "poste de jour 6j/7 (avec relève congés)"),
    "day_5d": (1.08, "poste de jour 5j/7 (avec relève congés)"),
}

AD_MEDIA_BENCHMARKS_HT: Dict[str, Tuple[float, float, float, str]] = {
    "app_install": (3.5, 5.5, 8.0, "installation mobile (CPI Maroc)"),
    "lead": (15.0, 35.0, 75.0, "contact qualifié (CPL Maroc)"),
    "click": (1.2, 2.8, 5.5, "clic publicitaire (CPC Maroc)"),
    "impression_1k": (18.0, 35.0, 65.0, "1 000 impressions (CPM Maroc)"),
}

PER_DIEM_BENCHMARKS_HT: Dict[str, Tuple[float, float, float, str]] = {
    "pause_cafe": (35.0, 60.0, 95.0, "pause-café / personne"),
    "meal": (90.0, 140.0, 220.0, "repas / personne"),
    "hotel_night": (450.0, 750.0, 1200.0, "nuitée hôtel / personne"),
    "pension_complete": (650.0, 1050.0, 1650.0, "pension complète / pers. / jour"),
    "internat_meal_day": (22.0, 35.0, 50.0, "ration quotidienne internat / élève"),
}

# Provenance priority ranking (higher = more trustworthy)
EVIDENCE_TIER_RANK: Dict[str, int] = {
    "USER_QUOTE": 5,
    "WEB_GROUNDED": 4,
    "CPS_WBS_ESTIMATE": 3,
    "COMPARABLE_IMPLIED": 2,
    "REGEX_HEURISTIC": 1,
    "NONE": 0,
}

ARCHETYPE_REGIME_LABELS: Dict[str, Tuple[str, str, str]] = {
    "SAAS_LICENSE": (
        "Remise CSP / Partenaire (-15%)",
        "Prix public / Base (-5%)",
        "Conservateur (+5% FX/marge)",
    ),
    "SKU_HARDWARE": (
        "Tier-1 / Remise volume (-15%)",
        "Prix marché Maroc (Base)",
        "Conservateur (+10% aléas)",
    ),
    "EFFORT_WBS": (
        "Optimisé / CMS réutilisé (JH min)",
        "Réaliste (JH probables)",
        "Sur-mesure / Strict (JH max)",
    ),
    "WORKS_SDP": (
        "Exécution optimisée (-10%)",
        "Sous-détail de prix (Base)",
        "Aléas chantier (+20%)",
    ),
    "AD_MEDIA_SPEND": (
        "Ciblage optimisé / ASO (-25%)",
        "Budget média Maroc (Base)",
        "Enchères élevées (+40%)",
    ),
    "LABOR_FTE_FLOOR": (
        "Plancher légal SMIG 2026",
        "Coût complet chargé (Base)",
        "Marge & aléas relève (+15%)",
    ),
    "PER_DIEM_UNIT": (
        "Tarif négocié volume (-20%)",
        "Tarif unitaire Maroc (Base)",
        "Haute saison / urgence (+25%)",
    ),
}

COST_ARCHETYPE_AND_WBS_SYSTEM_PROMPT = """Tu es un ingénieur chiffreur senior (Avant-vente & Post-Mortem) spécialisé en marchés publics marocains (BDC & AO).
MISSION : Décomposer le dossier à partir des LIGNES BPDE et des EXTRAITS PDF/CPS pour préparer un chiffrage déterministe en Python.
NE CALCULE AUCUN MONTANT TOTAL FINAL. Tu classifies, tu extrais les multiplicateurs cachés, tu décomposes l'effort en Jours-Hommes (JH) ou unités métier, et tu proposes au maximum 3 requêtes de recherche prix web.

ARCHÉTYPES AUTORISÉS (`archetype`) :
- `SKU_HARDWARE` : matériel, fournitures, écrans, PC, caméras, consommables.
- `SAAS_LICENSE` : licences logicielles, abonnements Cloud/IA (Microsoft 365, Copilot, Adobe, antivirus, SSL, hébergement SaaS).
- `EFFORT_WBS` : développement web/mobile, portail, intégration, audit, étude, conseil, formation, assistance technique, maintenance applicative.
- `WORKS_SDP` : travaux, câblage, installation climatisation/électricité, génie civil, aménagement.
- `AD_MEDIA_SPEND` : campagnes publicitaires payantes / acquisition (Google Ads, Apple Search Ads, Meta Ads, téléchargements d'application, référencement payant, achat d'espace média).
- `LABOR_FTE_FLOOR` : gardiennage, surveillance, nettoyage, entretien des locaux, jardinage, mise à disposition d'agents récurrents (soumis au SMIG Maroc).
- `PER_DIEM_UNIT` : restauration, traiteur, pause-café, hébergement hôtelier, séminaire, pension complète, internat.

RÈGLES STRICTES :
1. Lis TOUS les extraits DCE/CPS (notamment `ÉQUIPE/PROFILS`) pour repérer les coûts cachés : durée (12 vs 24 mois), SLA, délai d'intervention, visites préventives/an, formation, garantie, hébergement, pièces de rechange, livraison multi-sites, certifications exigées (PASSI/DGSSI, PMP, ISO 27001, BET, ONSSA).
2. ÉQUIPE & PROFILS EXIGÉS PAR LE CPS : extrais dans `required_cps_profiles` chaque profil, spécialité, années d'expérience et certification exigés. Pour `EFFORT_WBS`, décompose en tâches concrètes dans `wbs_tasks` en assignant `phase` (`cadrage|build|security_compliance|qa_recette|deploy_training|governance_pmo|warranty_reversibility`), `role_specialty` (choisi dans `allowed_role_specialties` — JAMAIS un profil générique si le CPS impose un spécialiste), `seniority` (`junior|confirmed|senior|principal_expert`), `sourcing_mode` (`INTERNAL_LOADED` si couvert par `tenant_internal_roles`, sinon `EXTERNAL_FREELANCE` ou `PARTNER_SUBCONTRACT`), `min_jh`, `likely_jh`, `max_jh`, `template_allowed`.
   CALIBRATION D'ÉCHELLE (`scale_tier`) : `BDC_LEAN` = périmètre PME resserré (gouvernance légère sauf clause explicite) ; `AO_STANDARD` / `AO_ENTERPRISE` = inclure les phases de gouvernance, SFD/DAT, sécurité/conformité, recette VA/VSR, COPIL, formation et réversibilité réellement exigées par le CPS (sans inventer d'exigence absente).
3. Pour `SKU_HARDWARE` ou `SAAS_LICENSE`, propose UNE `web_query` courte ciblée canal B2B/grossiste Maroc (`"Maroc"`, référence constructeur exacte, `inch` + `cm` si applicable). Renseigne `billing_months`, `unit_multiplier` et `volume_tier` (`unit_1_5|batch_6_49|project_50_plus`).
4. Pour `AD_MEDIA_SPEND`, remplis `ad_media_plan` : `metric` (`app_install|lead|click|impression_1k`), `target_volume`, `agency_fee_ht`, `creative_ht`, `months`. Ne laisse JAMAIS une campagne d'acquisition en `EFFORT_WBS` !
5. Pour `LABOR_FTE_FLOOR`, remplis `labor_plan` : `postes` (nombre d'agents/postes EXACTEMENT lu dans le CPS/BPDE, sinon `null` — N'INVENTE JAMAIS le nombre de postes), `coverage` (`24_7|day_6d|day_5d`), `months`, `night_holiday_premium_pct`, `consumables_monthly_ht`.
6. Pour `PER_DIEM_UNIT`, remplis `per_diem_plan` : `service_kind` (`pause_cafe|meal|hotel_night|pension_complete|internat_meal_day`), `headcount` (lu dans le CPS/BPDE, sinon `null`), `days` (sinon `null`), `fixed_logistics_ht`.
7. Pour `EFFORT_WBS` nécessitant hébergement/cloud tiers, indique `infra_pass_through_ht` UNIQUEMENT s'il est standard — sinon `null`.
8. Retourne UNIQUEMENT un JSON valide (aucun markdown autour, aucune valeur inventée — mets `null` si absent du CPS) :
{
  "required_cps_profiles": [
    {"title_verbatim": "string", "role_specialty": "string", "seniority": "junior|confirmed|senior|principal_expert", "min_years": "int|null", "certifications": ["string"], "mandatory_cv": "bool", "sourcing_mode": "INTERNAL_LOADED|EXTERNAL_FREELANCE|PARTNER_SUBCONTRACT", "pdf_article": "string|null"}
  ],
  "hidden_cost_drivers": [
    {"driver": "string", "impact": "LOW|MEDIUM|HIGH", "source": "Avis/CPS/BPDE"}
  ],
  "lines": [
    {
      "item_order": "int",
      "archetype": "SKU_HARDWARE|SAAS_LICENSE|EFFORT_WBS|WORKS_SDP|AD_MEDIA_SPEND|LABOR_FTE_FLOOR|PER_DIEM_UNIT",
      "unit_multiplier": "number|null",
      "volume_tier": "unit_1_5|batch_6_49|project_50_plus|null",
      "billing_months": "int|null",
      "web_price_period": "unit|monthly|annual|null",
      "web_query": "string|null",
      "template_allowed": "bool",
      "wbs_tasks": [
        {"task": "string", "phase": "cadrage|build|security_compliance|qa_recette|deploy_training|governance_pmo|warranty_reversibility", "role_specialty": "string", "seniority": "junior|confirmed|senior|principal_expert", "profile": "junior|confirmed|senior|lead", "sourcing_mode": "INTERNAL_LOADED|EXTERNAL_FREELANCE|PARTNER_SUBCONTRACT", "min_jh": "number", "likely_jh": "number", "max_jh": "number", "template_allowed": "bool"}
      ],
      "infra_pass_through_ht": {"low": "number|null", "base": "number|null", "high": "number|null"},
      "works_breakdown_ht": {"material_ht": "number|null", "labor_ht": "number|null", "equipment_ht": "number|null"},
      "ad_media_plan": {"metric": "app_install|lead|click|impression_1k", "target_volume": "number|null", "agency_fee_ht": "number|null", "creative_ht": "number|null", "months": "int|null"},
      "labor_plan": {"postes": "number|null", "coverage": "24_7|day_6d|day_5d", "months": "int|null", "night_holiday_premium_pct": "number|null", "consumables_monthly_ht": "number|null"},
      "per_diem_plan": {"service_kind": "pause_cafe|meal|hotel_night|pension_complete|internat_meal_day", "headcount": "int|null", "days": "int|null", "fixed_logistics_ht": "number|null"},
      "notes": "string"
    }
  ],
  "cps_terms": {
    "warranty_months": "int|null",
    "payment_days": "int|null",
    "retenue_garantie_pct": "number|null",
    "caution_pct": "number|null",
    "requires_site_delivery": "bool|null"
  }
}"""


class WbsTask(BaseModel):
    task: str
    profile: str = "confirmed"  # junior | confirmed | senior | lead | principal_expert
    role_specialty: Optional[str] = None
    sourcing_mode: str = "INTERNAL_LOADED"  # INTERNAL_LOADED | EXTERNAL_FREELANCE | PARTNER_SUBCONTRACT
    phase: Optional[str] = None
    min_jh: float = 0.0
    likely_jh: float = 0.0
    max_jh: float = 0.0
    tjm_ht: float = 3200.0
    low_ht: float = 0.0
    base_ht: float = 0.0
    high_ht: float = 0.0
    template_allowed: bool = False
    rate_source: Optional[str] = None
    rate_warnings: List[str] = Field(default_factory=list)


class WebSourceRef(BaseModel):
    supplier_name: str
    product_title: Optional[str] = None
    price_raw: Optional[float] = None
    currency: str = "MAD"
    tax_basis: str = "UNKNOWN"
    unit_ht_mad: Optional[float] = None
    availability: str = "unknown"  # in_stock | on_order | out_of_stock | unknown
    source_kind: str = "google_search_snippet"
    source_url: Optional[str] = None
    source_domain: Optional[str] = None
    verification_status: str = "SNIPPET_ONLY"
    match_type: str = "unknown"
    is_international_fallback: bool = False
    source_country: Optional[str] = None
    checked_at: Optional[str] = None


class GroundedLineCost(BaseModel):
    item_order: int
    designation: str = ""
    quantity: float = 1.0
    archetype: str = "SKU_HARDWARE"  # SKU_HARDWARE | SAAS_LICENSE | EFFORT_WBS | WORKS_SDP
    evidence_tier: str = "REGEX_HEURISTIC"  # USER_QUOTE | WEB_GROUNDED | CPS_WBS_ESTIMATE | COMPARABLE_IMPLIED | REGEX_HEURISTIC | NONE
    low_cost_ht: Optional[float] = None
    base_cost_ht: Optional[float] = None
    high_cost_ht: Optional[float] = None
    formula_note: str = ""
    wbs_tasks: List[WbsTask] = Field(default_factory=list)
    web_sources: List[WebSourceRef] = Field(default_factory=list)
    web_query_used: Optional[str] = None
    is_international_fallback: bool = False
    source_country_note: Optional[str] = None
    price_confidence_score: int = 0
    price_confidence_level: str = "LOW"  # HIGH | MEDIUM | LOW
    price_confidence_label_fr: str = "Confiance faible — devis requis"
    price_confidence_reason: str = ""
    archetype_inputs: Optional[Dict[str, Any]] = None


class IndirectCostsBreakdown(BaseModel):
    logistics_ht: float = 0.0
    caution_bank_fee_ht: float = 0.0
    bfr_financing_ht: float = 0.0
    sav_warranty_reserve_ht: float = 0.0
    total_indirects_ht: float = 0.0
    notes: List[str] = Field(default_factory=list)


class GroundedCostSummary(BaseModel):
    overall_evidence_tier: str = "REGEX_HEURISTIC"
    cost_reliability: str = "LOW_HEURISTIC"  # HIGH | MEDIUM | LOW_HEURISTIC | UNRELIABLE
    price_confidence_score: int = 0
    price_confidence_level: str = "LOW"  # HIGH | MEDIUM | LOW
    price_confidence_label_fr: str = "Confiance faible — devis requis"
    price_confidence_reason: str = ""
    regime_labels: Tuple[str, str, str] = (
        "Coût optimisé (-20%)",
        "Coût Base",
        "Coût conservateur (+20%)",
    )
    direct_low_cost_ht: Optional[float] = None
    direct_base_cost_ht: Optional[float] = None
    direct_high_cost_ht: Optional[float] = None
    indirects: IndirectCostsBreakdown = Field(default_factory=IndirectCostsBreakdown)
    total_low_cost_ht: Optional[float] = None
    total_base_cost_ht: Optional[float] = None
    total_high_cost_ht: Optional[float] = None
    lines: List[GroundedLineCost] = Field(default_factory=list)
    hidden_cost_drivers: List[Dict[str, Any]] = Field(default_factory=list)
    triangulation_status: str = "NO_CORRIDOR"  # ALIGNED | DIVERGENT_LOW | DIVERGENT_HIGH | NO_CORRIDOR
    triangulation_divergence_pct: Optional[float] = None
    triangulation_note: Optional[str] = None
    web_queries_executed: int = 0
    web_queries_cached: int = 0
    # Check presets & break-even analytics (populated when awarded_amount_ht is known)
    tjm_grid_used: Dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_MOROCCAN_TJM_GRID_HT))
    dominant_archetype: str = "SKU_HARDWARE"
    presets: List[Dict[str, Any]] = Field(default_factory=list)
    preset_fits: List[Dict[str, Any]] = Field(default_factory=list)
    break_even: Optional[Dict[str, Any]] = None
    cps_terms: Dict[str, Any] = Field(default_factory=dict)
    fx_rates_used: Dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_FX_TO_MAD))
    tva_rate_used: float = 20.0
    tva_rate_reason: str = "Taux normal Maroc (20%)"


_TVA_EXPLICIT_RE = re.compile(r"\btva\s*(?:à|a|:)?\s*(\d{1,2})\s*%", re.IGNORECASE)
_PACK_TAG_RE = re.compile(r"\[PACK\s*:\s*(\d+(?:[.,]\d+)?)\s+([a-zà-ÿ]+)\s*\]", re.IGNORECASE)
_PACK_TEXT_RE = re.compile(
    r"\b(?:carton|bo[iî]te|pack|lot|paquet|coffret|caisse)\s+(?:de|d')\s*(\d{1,4})\s*"
    r"(ramettes?|films?|feuilles?|pi[eè]ces?|unit[eé]s?|bo[iî]tes?|flacons?|cartouches?|stylos?|rouleaux?|bouteilles?)\b",
    re.IGNORECASE,
)


def _norm_pack_unit(u: Optional[str]) -> str:
    txt = str(u or "").strip().lower()
    for a, b in (("é", "e"), ("è", "e"), ("ê", "e"), ("î", "i"), ("ï", "i"), ("û", "u")):
        txt = txt.replace(a, b)
    if txt.startswith("ramet"):
        return "ramette"
    if txt.startswith("film") or txt.startswith("feuill"):
        return "film"
    if txt.startswith("piec") or txt.startswith("unit") or txt in ("u", "pcs"):
        return "piece"
    if txt.startswith("boit"):
        return "boite"
    if txt.startswith("flacon"):
        return "flacon"
    if txt.startswith("cartouch"):
        return "cartouche"
    if txt.startswith("stylo"):
        return "stylo"
    if txt.startswith("roul"):
        return "rouleau"
    return txt


def _extract_pack_info(notes: Optional[str], product_title: Optional[str]) -> Tuple[Optional[float], Optional[str]]:
    m_tag = _PACK_TAG_RE.search(notes or "")
    if m_tag:
        qty = _safe_float(m_tag.group(1).replace(",", "."), None)
        if qty and qty > 1:
            return qty, _norm_pack_unit(m_tag.group(2))
    m_txt = _PACK_TEXT_RE.search(f"{product_title or ''} {notes or ''}")
    if m_txt:
        qty = _safe_float(m_txt.group(1), None)
        if qty and qty > 1:
            return qty, _norm_pack_unit(m_txt.group(2))
    return None, None


def _reconcile_pack_unit_price(
    unit_price_ht: float,
    *,
    bpde_unit: Optional[str],
    bpde_desig: str,
    ev_notes: Optional[str],
    ev_product_title: Optional[str],
) -> Tuple[float, Optional[str], bool]:
    """Adjust web unit price when web listing is a multi-pack vs. single BPDE unit, or flag pack-size mismatch.

    Returns `(adjusted_unit_ht, adjustment_note, has_pack_mismatch)`.
    """
    web_pq, web_pu = _extract_pack_info(ev_notes, ev_product_title)
    if not web_pq or not web_pu:
        return unit_price_ht, None, False
    bpde_u_norm = _norm_pack_unit(bpde_unit)
    bpde_pq, bpde_pu = _extract_pack_info(None, bpde_desig)

    # Case 1: BPDE asks for single unit (e.g. RAMETTE), web price is a multi-pack (e.g. carton de 5 ramettes)
    if bpde_u_norm and bpde_u_norm == web_pu and not bpde_pq:
        adj = round(unit_price_ht / web_pq, 2)
        pq_lbl = f"{int(web_pq)}" if web_pq.is_integer() else f"{web_pq:g}"
        return adj, f"ajusté pack ÷ {pq_lbl} ({pq_lbl} {web_pu}s)", False

    # Case 2: Both specify pack counts of the same unit (e.g. boîte de 150 films vs. boîte de 100 films)
    if bpde_pq and bpde_pu and bpde_pu == web_pu and abs(bpde_pq - web_pq) >= 1:
        ratio = bpde_pq / web_pq
        if 0.5 <= ratio <= 2.0:
            adj = round(unit_price_ht * ratio, 2)
            return adj, f"ajusté conditionnement ({int(web_pq)}→{int(bpde_pq)} {web_pu}s)", False
        return unit_price_ht, f"conditionnement différent ({int(web_pq)} vs {int(bpde_pq)} {web_pu}s) — à vérifier", True

    return unit_price_ht, None, False


def resolve_moroccan_tva_rate(
    *,
    title: str = "",
    line_items: Optional[List[Dict[str, Any]]] = None,
    cps_terms: Optional[Dict[str, Any]] = None,
    fallback_tva_rate: Optional[float] = None,
) -> Tuple[float, str]:
    """Deterministic Moroccan TVA rate resolver (0 / 7 / 10 / 14 / 20%) with plain-French justification."""
    cps = cps_terms if isinstance(cps_terms, dict) else {}
    # 1. Explicit numeric override in cps_terms
    cps_tva = _safe_float(cps.get("tva_rate"), None)
    if cps_tva is not None and cps_tva in (0.0, 7.0, 10.0, 14.0, 20.0):
        return float(cps_tva), f"Taux précisé dans le CPS ({int(cps_tva)}%)"

    blob = " ".join(
        [title or ""]
        + [str((it or {}).get("designation") or "") + " " + str((it or {}).get("technical_specs") or "") for it in (line_items or [])[:12]]
    ).lower()

    # 2. Explicit mention in tender text
    if any(k in blob for k in ("exonéré de tva", "exonere de tva", "hors tva", "tva 0%", "sans tva")):
        return 0.0, "Exonéré de TVA (mentionné dans l'avis)"
    m_exp = _TVA_EXPLICIT_RE.search(blob)
    if m_exp:
        val = int(m_exp.group(1))
        if val in (0, 7, 10, 14, 20):
            return float(val), f"Taux mentionné dans l'avis ({val}%)"

    # 3. Domain priors (clearly labeled indicative — buyer verifies on CPS)
    if any(k in blob for k in ("médicament", "medicament", "pharmaceutique", "vaccin", "manuel scolaire", "livre scolaire")):
        return 0.0, "Taux indicatif 0% (médicaments / livres exonérés — vérifier sur CPS)"
    if any(k in blob for k in ("restauration", "traiteur", "hébergement hôtel", "hebergement hotel", "hôtellerie", "hotellerie", "pause café", "pause-café", "repas", "buffet", "pension complète")):
        return 10.0, "Taux indicatif 10% (restauration / hôtellerie — vérifier sur CPS)"
    if any(k in blob for k in ("transport de voyageur", "billet d'avion", "énergie électrique")):
        return 14.0, "Taux indicatif 14% (transport / énergie — vérifier sur CPS)"

    eff = float(fallback_tva_rate) if fallback_tva_rate is not None and fallback_tva_rate >= 0 else 20.0
    return eff, f"Taux normal Maroc ({int(round(eff))}%)"


def _resolve_tjm_grid(config: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    grid = dict(DEFAULT_MOROCCAN_TJM_GRID_HT)
    raw = (config or {}).get("tjm_grid_ht")
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                fv = float(v)
                if fv > 0:
                    grid[str(k).strip().lower()] = fv
            except (TypeError, ValueError):
                continue
    return grid


def _resolve_fx_rates(config: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    rates = dict(DEFAULT_FX_TO_MAD)
    raw = (config or {}).get("fx_to_mad")
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                fv = float(v)
                if fv > 0:
                    rates[str(k).strip().upper()] = fv
            except (TypeError, ValueError):
                continue
    return rates


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or val == "":
        return default
    try:
        out = float(val)
        return out if out == out else default  # reject NaN
    except (TypeError, ValueError):
        return default


def _parse_json_dict(raw_text: str) -> Dict[str, Any]:
    txt = (raw_text or "").strip()
    if not txt:
        return {}
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", txt, re.IGNORECASE)
    if m:
        txt = m.group(1)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        m2 = re.search(r"(\{[\s\S]*\})", txt)
        if m2:
            try:
                obj = json.loads(m2.group(1))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                pass
    return {}


FREIGHT_ZONES: Dict[str, Tuple[float, float, float, str]] = {
    # zone: (rate_pct, min_ht, max_ht, plain_label_fr)
    "hub": (0.02, 500.0, 6000.0, "axe Casablanca–Rabat–Kénitra"),
    "regional": (0.025, 750.0, 9000.0, "livraison régionale"),
    "remote": (0.04, 1800.0, 14000.0, "longue distance / Sud-Est & Rif"),
    "south": (0.055, 3000.0, 20000.0, "Grand Sud (Sahara)"),
}

_HUB_CITIES = ("casablanca", "rabat", "salé", "sale", "témara", "temara", "kénitra", "kenitra", "mohammedia", "mohammédia", "settat", "el jadida", "berrechid", "bouznika", "skhirat")
_REMOTE_CITIES = ("zagora", "ouarzazate", "errachidia", "tinghir", "midelt", "guelmim", "tan-tan", "tan tan", "tata", "al hoceima", "al hoceïma", "figuig", "chefchaouen", "azilal", "boulemane", "taounate")
_SOUTH_CITIES = ("laayoune", "laâyoune", "dakhla", "boujdour", "smara", "tarfaya", "assa-zag", "assa zag")
_COLD_CHAIN_KEYWORDS = (
    "film", "fujifilm", "carestream", "agfa", "radio-standard", "radiologie",
    "réactif", "reactif", "vaccin", "médicament", "medicament", "biologi",
    "thermosensible", "chaîne du froid", "chaine du froid", "isotherme", "réfrigér", "refriger",
)


def classify_moroccan_freight_profile(
    *,
    delivery_location: str = "",
    title: str = "",
    designations: str = "",
) -> Tuple[str, bool, str]:
    """Classify Moroccan freight zone (`hub|regional|remote|south`) and cold-chain/heat sensitivity."""
    loc_blob = f"{delivery_location or ''} {title or ''}".lower()
    goods_blob = f"{title or ''} {designations or ''}".lower()

    if any(c in loc_blob for c in _SOUTH_CITIES):
        zone = "south"
    elif any(c in loc_blob for c in _REMOTE_CITIES):
        zone = "remote"
    elif any(c in loc_blob for c in _HUB_CITIES):
        zone = "hub"
    else:
        # Backward-compatible default when no city is specified
        zone = "hub" if not (delivery_location or "").strip() and not (title or "").strip() else "regional"

    # Match exact remote city label for clear plain-French note
    matched_city = ""
    for c in (*_SOUTH_CITIES, *_REMOTE_CITIES, *_HUB_CITIES):
        if c in loc_blob:
            matched_city = c.title()
            break

    cold_chain = any(k in goods_blob for k in _COLD_CHAIN_KEYWORDS)
    parts: List[str] = []
    if matched_city:
        parts.append(matched_city)
    parts.append(FREIGHT_ZONES[zone][3])
    if cold_chain:
        parts.append("sensible à la chaleur / isotherme")
    return zone, cold_chain, " · ".join(parts)


def compute_moroccan_indirects_ht(
    *,
    direct_base_cost_ht: float,
    source_type: str = "bdc",
    warranty_months: int = 12,
    payment_days: int = 90,
    retenue_garantie_pct: float = 0.0,
    caution_pct: float = 0.0,
    has_effort_wbs: bool = False,
    requires_site_delivery: bool = True,
    annual_financing_rate: float = 0.075,
    freight_zone: str = "hub",
    cold_chain: bool = False,
    freight_note_detail: str = "",
) -> IndirectCostsBreakdown:
    """Deterministic Moroccan indirects & BFR financing calculator (HT) with tiered freight & cold-chain."""
    if direct_base_cost_ht <= 0:
        return IndirectCostsBreakdown()

    notes: List[str] = []
    # Tiered logistics / site delivery (hub / regional / remote / south + cold-chain surcharge)
    if requires_site_delivery:
        z_key = freight_zone if freight_zone in FREIGHT_ZONES else "hub"
        rate_pct, min_ht, max_ht, z_lbl = FREIGHT_ZONES[z_key]
        if cold_chain:
            logistics = round(min(max(direct_base_cost_ht * rate_pct * 1.25 + 1200.0, min_ht + 1200.0), max_ht + 4000.0), 2)
        else:
            logistics = round(min(max(direct_base_cost_ht * rate_pct, min_ht), max_ht), 2)
        detail = freight_note_detail or (f"{z_lbl} · isotherme" if cold_chain else z_lbl)
        notes.append(f"Logistique / livraison ({detail}) : {logistics:,.0f} DH HT")
    else:
        logistics = 0.0

    # Caution bank fees (typically only AO unless CPS demands caution on BDC)
    is_ao = (source_type or "bdc").lower() == "ao"
    eff_caution_pct = caution_pct if caution_pct > 0 else (1.5 if is_ao else 0.0)
    if eff_caution_pct > 0:
        caution_fee = round(max(direct_base_cost_ht * (eff_caution_pct / 100.0) * 0.025, 250.0), 2)
        notes.append(f"Frais bancaires caution ({eff_caution_pct:.1f}%) : {caution_fee:,.0f} DH HT")
    else:
        caution_fee = 0.0

    # BFR financing over payment delay + retenue de garantie lockup
    days = max(0, min(int(payment_days or 90), 240))
    bfr_base = round(direct_base_cost_ht * annual_financing_rate * (days / 365.0), 2)
    rg_pct = retenue_garantie_pct if (is_ao and retenue_garantie_pct == 0) else retenue_garantie_pct
    if is_ao and retenue_garantie_pct <= 0:
        rg_pct = 7.0
    rg_months = max(12, int(warranty_months or 12))
    bfr_rg = round(direct_base_cost_ht * (rg_pct / 100.0) * annual_financing_rate * (rg_months / 12.0), 2) if rg_pct > 0 else 0.0
    bfr_total = round(bfr_base + bfr_rg, 2)
    if bfr_total > 0:
        notes.append(f"BFR ({days}j + RG {rg_pct:.0f}% sur {rg_months} mois @ {annual_financing_rate*100:.1f}%) : {bfr_total:,.0f} DH HT")

    # SAV / warranty reserve
    w_months = max(0, min(int(warranty_months or 12), 60))
    sav_rate = 0.02 if has_effort_wbs else 0.015
    sav_reserve = round(direct_base_cost_ht * sav_rate * (w_months / 12.0), 2) if w_months > 0 else 0.0
    if sav_reserve > 0:
        notes.append(f"Réserve garantie / SAV ({w_months} mois) : {sav_reserve:,.0f} DH HT")

    total = round(logistics + caution_fee + bfr_total + sav_reserve, 2)
    return IndirectCostsBreakdown(
        logistics_ht=logistics,
        caution_bank_fee_ht=caution_fee,
        bfr_financing_ht=bfr_total,
        sav_warranty_reserve_ht=sav_reserve,
        total_indirects_ht=total,
        notes=notes,
    )


def _infer_line_archetype_heuristic(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in (
        "publicité", "publicite", "téléchargement", "telechargement", "app install",
        "google ads", "apple search ads", "meta ads", "facebook ads", "campagne digitale",
        "campagne publicitaire", "référencement", "referencement", "achat d'espace", "achat espace",
    )):
        return "AD_MEDIA_SPEND"
    if any(k in low for k in (
        "gardiennage", "surveillance", "nettoyage", "entretien des locaux",
        "jardinage", "agent de sécurité", "agent de securite", "agents d'entretien",
    )):
        return "LABOR_FTE_FLOOR"
    if any(k in low for k in (
        "restauration", "traiteur", "pause café", "pause-café", "pause cafe",
        "hébergement et de restauration", "hebergement et de restauration", "hôtellerie",
        "hotellerie", "nuitée", "nuitee", "pension complète", "pension complete", "repas", "internat",
    )):
        return "PER_DIEM_UNIT"
    if any(k in low for k in ("licence", "license", "microsoft 365", "copilot", "office 365", "adobe", "antivirus", "abonnement", "saas", "cloud", "subscription", "renouvellement licence")):
        return "SAAS_LICENSE"
    if any(k in low for k in ("portail web", "site web", "application", "développement", "developpement", "maintenance", "hébergement", "hebergement", "audit", "étude", "etude", "conseil", "assistance technique", "formation", "conception", "réalisation", "realisation", "intégration", "integration")):
        return "EFFORT_WBS"
    if any(k in low for k in ("travaux", "câblage", "cablage", "climatisation", "électricité", "electricite", "plomberie", "peinture", "aménagement", "amenagement", "installation", "génie civil", "genie civil")):
        return "WORKS_SDP"
    return "SKU_HARDWARE"


_DCE_SIGNAL_TERMS = (
    "bpde", "bordereau", "detail estimatif", "détail estimatif", "prix unitaire",
    "quantité", "quantite", "nombre de", "nombre d'", "effectif", "poste", "agent",
    "gardien", "technicien", "personne", "participant", "élève", "eleve", "repas",
    "nuitée", "nuitee", "pause café", "pause-café", "durée", "duree", "mois",
    "24h", "24/24", "7j/7", "garantie", "tva", "exonér", "retenue", "caution",
    "pénalité", "penalite", "livraison", "délai", "delai", "téléchargement",
)


def select_high_signal_dce_excerpts(
    dce_bundle: Optional[Dict[str, Any]],
    *,
    max_excerpts: int = 8,
    snippet_chars: int = 900,
) -> List[str]:
    """Extract highest-signal pricing/sizing snippets across ALL PDF & Excel DCE files (fixes `1 F` AOs)."""
    files = list((dce_bundle or {}).get("files_included") or [])
    if not files:
        return []

    scored_chunks: List[Tuple[int, int, str]] = []
    seq = 0
    for f in files[:10]:
        fname = str(f.get("filename") or "piece")
        txt = str(f.get("text") or "").strip()
        if not txt:
            continue
        fn_low = fname.lower()
        file_bonus = 6 if any(k in fn_low for k in ("bpde", "bpu", "détail", "detail", "bordereau", "xlsx", "xls", "csv", "prix")) else (3 if "cps" in fn_low else 0)
        # Slide overlapping-free windows across up to 36k chars per file
        capped = txt[:36000]
        for start in range(0, len(capped), snippet_chars):
            win = capped[start : start + snippet_chars].strip()
            if len(win) < 40:
                continue
            w_low = win.lower()
            kw_hits = sum(1 for kw in _DCE_SIGNAL_TERMS if kw in w_low)
            num_hits = min(6, len(re.findall(r"\b\d{1,6}\b", win)))
            # Always keep opening slice slightly boosted for context
            pos_bonus = 2 if start == 0 else 0
            score = file_bonus + kw_hits * 3 + num_hits + pos_bonus
            scored_chunks.append((score, seq, f"[{fname}] {win}"))
            seq += 1

    if not scored_chunks:
        return []
    top = sorted(scored_chunks, key=lambda x: (-x[0], x[1]))[:max_excerpts]
    # Restore original document order for coherent reading by the planner LLM
    top.sort(key=lambda x: x[1])
    return [c[2] for c in top]


def _compute_ad_media_line(
    *,
    order: int,
    desig: str,
    bpde_qty: float,
    bpde_unit: Optional[str],
    title: str,
    ad_plan: Optional[Dict[str, Any]],
) -> Optional[GroundedLineCost]:
    """Deterministic paid-media spend calculator: volume × CPI/CPC/CPM + agency fee + creative."""
    ap = ad_plan if isinstance(ad_plan, dict) else {}
    blob = f"{title} {desig} {bpde_unit or ''}".lower()

    metric = str(ap.get("metric") or "").strip().lower()
    if metric not in AD_MEDIA_BENCHMARKS_HT:
        if any(k in blob for k in ("télécharg", "telecharg", "install", "app store", "google play")):
            metric = "app_install"
        elif any(k in blob for k in ("lead", "inscription", "formulaire", "contact")):
            metric = "lead"
        elif any(k in blob for k in ("impression", "affichage", "cpm", "vue")):
            metric = "impression_1k"
        else:
            metric = "click"

    low_r, base_r, high_r, m_lbl = AD_MEDIA_BENCHMARKS_HT[metric]
    # Trust real BPDE qty > 1 (e.g. #436726 qty=50,000 Téléchargements)!
    plan_vol = _safe_float(ap.get("target_volume"), None)
    eff_vol = bpde_qty if bpde_qty > 1.0 else (plan_vol if (plan_vol and plan_vol > 0) else None)
    if not eff_vol:
        return GroundedLineCost(
            item_order=order,
            designation=desig[:220],
            quantity=bpde_qty,
            archetype="AD_MEDIA_SPEND",
            evidence_tier="NONE",
            formula_note=(
                f"Volume cible non précisé dans l'avis — CPS / termes de référence requis. "
                f"Repère Maroc : {low_r:g}–{high_r:g} DH HT / {m_lbl} + frais d'agence."
            ),
            archetype_inputs={
                "kind": "ad_media",
                "metric": metric,
                "target_volume": 0,
                "unit_rate_ht": base_r,
                "agency_fee_ht": 10000.0,
                "creative_ht": 0.0,
            },
        )

    bill_units = (eff_vol / 1000.0) if metric == "impression_1k" else eff_vol
    media_low = bill_units * low_r
    media_base = bill_units * base_r
    media_high = bill_units * high_r

    raw_fee = _safe_float(ap.get("agency_fee_ht"), None)
    agency_fee = raw_fee if (raw_fee is not None and raw_fee >= 0) else min(max(media_base * 0.12, 5000.0), 35000.0)
    raw_crea = _safe_float(ap.get("creative_ht"), None)
    creative = raw_crea if (raw_crea is not None and raw_crea >= 0) else 0.0

    tot_low = round(media_low + agency_fee + creative, 2)
    tot_base = round(media_base + agency_fee + creative, 2)
    tot_high = round(media_high + agency_fee + creative, 2)
    crea_txt = f" + créatifs {creative:,.0f} DH" if creative > 0 else ""
    return GroundedLineCost(
        item_order=order,
        designation=desig[:220],
        quantity=eff_vol,
        archetype="AD_MEDIA_SPEND",
        evidence_tier="CPS_WBS_ESTIMATE",
        low_cost_ht=tot_low,
        base_cost_ht=tot_base,
        high_cost_ht=tot_high,
        formula_note=(
            f"Budget média : {eff_vol:,.0f} × {base_r:g} DH HT ({low_r:g}–{high_r:g} DH / {m_lbl}) "
            f"+ gestion agence {agency_fee:,.0f} DH{crea_txt}"
        ),
        archetype_inputs={
            "kind": "ad_media",
            "metric": metric,
            "target_volume": float(eff_vol),
            "unit_rate_ht": base_r,
            "agency_fee_ht": round(float(agency_fee), 2),
            "creative_ht": round(float(creative), 2),
        },
    )


def _compute_labor_fte_line(
    *,
    order: int,
    desig: str,
    bpde_qty: float,
    title: str,
    labor_plan: Optional[Dict[str, Any]],
) -> Optional[GroundedLineCost]:
    """Deterministic Moroccan SMIG 2026 labor floor calculator (never drops below legal employer floor)."""
    lp = labor_plan if isinstance(labor_plan, dict) else {}
    blob = f"{title} {desig}".lower()

    cov = str(lp.get("coverage") or "").strip().lower()
    if cov not in FTE_COVERAGE_FACTORS:
        if any(k in blob for k in ("24/24", "24h", "7/7", "7j/7", "gardiennage", "surveillance")):
            cov = "24_7"
        else:
            cov = "day_6d"
    fte_factor, cov_lbl = FTE_COVERAGE_FACTORS[cov]

    postes = _safe_float(lp.get("postes"), None)
    months = _safe_float(lp.get("months"), None) or _extract_months_from_text(blob) or 12.0
    months = max(1.0, min(months, 60.0))

    floor_per_poste_mo = round(MOROCCAN_SMIG_2026_EMPLOYER_HT * fte_factor, 2)
    if not postes or postes <= 0:
        return GroundedLineCost(
            item_order=order,
            designation=desig[:220],
            quantity=bpde_qty,
            archetype="LABOR_FTE_FLOOR",
            evidence_tier="NONE",
            formula_note=(
                f"Nombre d'agents / postes non précisé dans l'avis — CPS requis. "
                f"Plancher légal SMIG 2026 : {MOROCCAN_SMIG_2026_EMPLOYER_HT:,.0f} DH HT/agent/mois "
                f"(≈ {floor_per_poste_mo:,.0f} DH/mois par poste en {cov_lbl})."
            ),
            archetype_inputs={
                "kind": "labor_fte",
                "postes": 0,
                "coverage": cov,
                "months": float(months),
                "night_pct": 10.0 if cov == "24_7" else 0.0,
                "consumables_monthly_ht": 0.0,
                "uniforms_per_fte_ht": 600.0,
                "smig_floor_monthly": MOROCCAN_SMIG_2026_EMPLOYER_HT,
                "loaded_monthly": MOROCCAN_SMIG_2026_LOADED_FTE_HT,
            },
        )

    fte_total = postes * fte_factor
    raw_night = _safe_float(lp.get("night_holiday_premium_pct"), 0.0) or 0.0
    night_pct = max(0.0, min(raw_night, 40.0))
    if cov == "24_7" and night_pct == 0.0:
        night_pct = 10.0  # Moroccan night/holiday shift allowance buffer on 24/7 guarding
    cons_mo = max(0.0, _safe_float(lp.get("consumables_monthly_ht"), 0.0) or 0.0)
    uniforms_unit = max(0.0, _safe_float(lp.get("uniforms_per_fte_ht"), 600.0) or 600.0)
    uniforms = uniforms_unit * fte_total

    # Legal floor NEVER drops below SMIG 2026 + CNSS + AMO employer cost
    floor_total = round((fte_total * MOROCCAN_SMIG_2026_EMPLOYER_HT * months) + (cons_mo * months) + uniforms, 2)
    base_total = round(
        (fte_total * MOROCCAN_SMIG_2026_LOADED_FTE_HT * (1.0 + night_pct / 100.0) * months)
        + (cons_mo * months)
        + uniforms,
        2,
    )
    high_total = round(base_total * 1.15, 2)
    return GroundedLineCost(
        item_order=order,
        designation=desig[:220],
        quantity=postes,
        archetype="LABOR_FTE_FLOOR",
        evidence_tier="CPS_WBS_ESTIMATE",
        low_cost_ht=floor_total,
        base_cost_ht=base_total,
        high_cost_ht=high_total,
        formula_note=(
            f"Plancher légal SMIG 2026 : {postes:g} poste(s) × {fte_factor:g} ETP ({cov_lbl}) = {fte_total:.1f} agents "
            f"× {months:g} mois (plancher employeur {MOROCCAN_SMIG_2026_EMPLOYER_HT:,.0f} DH/mois, base chargée {MOROCCAN_SMIG_2026_LOADED_FTE_HT:,.0f} DH +{night_pct:g}% primes)"
        ),
        archetype_inputs={
            "kind": "labor_fte",
            "postes": float(postes),
            "coverage": cov,
            "months": float(months),
            "night_pct": float(night_pct),
            "consumables_monthly_ht": float(cons_mo),
            "uniforms_per_fte_ht": float(uniforms_unit),
            "smig_floor_monthly": MOROCCAN_SMIG_2026_EMPLOYER_HT,
            "loaded_monthly": MOROCCAN_SMIG_2026_LOADED_FTE_HT,
        },
    )


def _compute_per_diem_line(
    *,
    order: int,
    desig: str,
    bpde_qty: float,
    title: str,
    per_diem_plan: Optional[Dict[str, Any]],
) -> Optional[GroundedLineCost]:
    """Deterministic catering / hotel / seminar calculator: headcount × days × unit rate (before 10% TVA)."""
    pp = per_diem_plan if isinstance(per_diem_plan, dict) else {}
    blob = f"{title} {desig}".lower()

    kind = str(pp.get("service_kind") or "").strip().lower()
    if kind not in PER_DIEM_BENCHMARKS_HT:
        if "internat" in blob:
            kind = "internat_meal_day"
        elif any(k in blob for k in ("pension complète", "pension complete")) or ("héberg" in blob and "restaur" in blob) or ("heberg" in blob and "restaur" in blob):
            kind = "pension_complete"
        elif any(k in blob for k in ("nuitée", "nuitee", "hôtel", "hotel", "héberg", "heberg")):
            kind = "hotel_night"
        elif any(k in blob for k in ("pause café", "pause-café", "pause cafe")):
            kind = "pause_cafe"
        else:
            kind = "meal"

    low_r, base_r, high_r, k_lbl = PER_DIEM_BENCHMARKS_HT[kind]
    headcount = _safe_float(pp.get("headcount"), None)
    days = _safe_float(pp.get("days"), None)
    if not headcount or headcount <= 0:
        return GroundedLineCost(
            item_order=order,
            designation=desig[:220],
            quantity=bpde_qty,
            archetype="PER_DIEM_UNIT",
            evidence_tier="NONE",
            formula_note=(
                f"Effectif / nombre de jours non précisés dans l'avis — CPS requis. "
                f"Repère Maroc : {low_r:g}–{high_r:g} DH HT / {k_lbl} (TVA 10% indicative)."
            ),
            archetype_inputs={
                "kind": "per_diem",
                "service_kind": kind,
                "headcount": 0,
                "days": float(days or 1.0),
                "unit_rate_ht": base_r,
                "fixed_logistics_ht": 0.0,
            },
        )
    eff_days = max(1.0, days or 1.0)
    fixed_log = max(0.0, _safe_float(pp.get("fixed_logistics_ht"), 0.0) or 0.0)
    vol = headcount * eff_days
    return GroundedLineCost(
        item_order=order,
        designation=desig[:220],
        quantity=vol,
        archetype="PER_DIEM_UNIT",
        evidence_tier="CPS_WBS_ESTIMATE",
        low_cost_ht=round(vol * low_r + fixed_log, 2),
        base_cost_ht=round(vol * base_r + fixed_log, 2),
        high_cost_ht=round(vol * high_r + fixed_log, 2),
        formula_note=(
            f"Unitaire : {headcount:g} pers. × {eff_days:g} j × {base_r:g} DH HT "
            f"({low_r:g}–{high_r:g} DH / {k_lbl})"
            + (f" + logistique/AV {fixed_log:,.0f} DH" if fixed_log > 0 else "")
        ),
        archetype_inputs={
            "kind": "per_diem",
            "service_kind": kind,
            "headcount": float(headcount),
            "days": float(eff_days),
            "unit_rate_ht": base_r,
            "fixed_logistics_ht": float(fixed_log),
        },
    )


_DURATION_MONTHS_RE = re.compile(r"\b(\d{1,2})\s*mois\b", re.IGNORECASE)


def _extract_months_from_text(text: str) -> Optional[float]:
    m = _DURATION_MONTHS_RE.search(text or "")
    if m:
        val = int(m.group(1))
        if 1 <= val <= 60:
            return float(val)
    return None


def _detect_billing_period_multiplier(
    *,
    notes: Optional[str],
    product_title: Optional[str],
    web_price_period: Optional[str],
    billing_months: Optional[float],
    fallback_text: str = "",
) -> Tuple[float, str]:
    """Scale monthly SaaS unit price to annual/multi-month contract when clearly indicated."""
    months = _safe_float(billing_months, None)
    if not months or months <= 0:
        months = _extract_months_from_text(fallback_text)
    if not months or months <= 0:
        return 1.0, ""
    blob = f"{notes or ''} {product_title or ''}".lower()
    explicit_monthly_note = any(
        tok in blob for tok in ("/mois", "par mois", "per month", "/month", "/mo", "mensuel", "user/month", "utilisateur/mois")
    )
    is_monthly_quote = explicit_monthly_note or (web_price_period or "").lower() == "monthly"
    # Only treat as annual when the source text is NOT explicitly quoted per month
    is_annual_quote = (not explicit_monthly_note) and (
        (web_price_period or "").lower() == "annual"
        or any(tok in blob for tok in ("/an", "par an", "per year", "/year", "/yr", "annuel", "annual"))
    )
    if is_monthly_quote and not is_annual_quote:
        return months, f" × {months:g} mois"
    return 1.0, ""


def compute_grounded_cost_scenarios(
    *,
    line_items: List[Dict[str, Any]],
    plan: Optional[Dict[str, Any]] = None,
    evidence_rows: Optional[List[Dict[str, Any]]] = None,
    config: Optional[Dict[str, Any]] = None,
    source_type: str = "bdc",
    title: str = "",
    delivery_location: str = "",
    tva_rate: float = 20.0,
    comparable_p25_ttc: Optional[float] = None,
    comparable_p50_ttc: Optional[float] = None,
    comparable_p75_ttc: Optional[float] = None,
    comparable_count: int = 0,
    legacy_base_cost_ht: Optional[float] = None,
    legacy_estimation_source: str = "none",
    web_queries_executed: int = 0,
    web_queries_cached: int = 0,
    payment_days_override: Optional[int] = None,
    ao_estimation_mad: Optional[float] = None,
    ao_caution_provisoire_mad: Optional[float] = None,
    dce_text: str = "",
) -> GroundedCostSummary:
    """Pure deterministic aggregator producing 3-point driver-based costs + provenance tiers."""
    tjm_grid = _resolve_tjm_grid(config)
    fx_rates = _resolve_fx_rates(config)
    plan_dict = plan if isinstance(plan, dict) else {}
    cps_terms_in = plan_dict.get("cps_terms") if isinstance(plan_dict.get("cps_terms"), dict) else {}
    eff_tva_rate, tva_rate_reason = resolve_moroccan_tva_rate(
        title=title,
        line_items=line_items,
        cps_terms=cps_terms_in,
        fallback_tva_rate=tva_rate,
    )
    tva_rate = eff_tva_rate
    plan_lines_by_order: Dict[int, Dict[str, Any]] = {}
    for pl in (plan_dict.get("lines") or []):
        if isinstance(pl, dict) and pl.get("item_order") is not None:
            try:
                plan_lines_by_order[int(pl["item_order"])] = pl
            except (TypeError, ValueError):
                continue

    ev_by_line: Dict[int, List[Dict[str, Any]]] = {}
    ev_unassigned: List[Dict[str, Any]] = []
    for ev in (evidence_rows or []):
        if not isinstance(ev, dict) or ev.get("verification_status") == "REJECTED":
            continue
        lo = ev.get("line_order")
        if lo is not None:
            try:
                ev_by_line.setdefault(int(lo), []).append(ev)
                continue
            except (TypeError, ValueError):
                pass
        ev_unassigned.append(ev)

    # Fallback line list if tender has no BPDE rows parsed yet
    eff_items = list(line_items or [])
    if not eff_items:
        eff_items = [{"item_order": 1, "designation": "Prestation globale", "quantity": 1.0, "unit_cost_ht": legacy_base_cost_ht}]

    grounded_lines: List[GroundedLineCost] = []
    total_low_dir = 0.0
    total_base_dir = 0.0
    total_high_dir = 0.0
    has_any_priced_line = False
    has_effort_wbs = False
    archetype_counts: Dict[str, int] = {}
    # Pre-compute total SKU/SaaS units across the tender for volume-aware B2B discount bands
    total_sku_units = sum(
        max(1.0, float(_safe_float(it.get("quantity"), 1.0) or 1.0))
        for it in eff_items
        if str((plan_lines_by_order.get(int(it.get("item_order") or 0)) or {}).get("archetype") or _infer_line_archetype_heuristic(str(it.get("designation") or ""))).upper() == "SKU_HARDWARE"
    )
    total_saas_units = sum(
        max(1.0, float(_safe_float(it.get("quantity"), 1.0) or 1.0))
        for it in eff_items
        if str((plan_lines_by_order.get(int(it.get("item_order") or 0)) or {}).get("archetype") or _infer_line_archetype_heuristic(str(it.get("designation") or ""))).upper() == "SAAS_LICENSE"
    )

    for idx, li in enumerate(eff_items, start=1):
        order = int(li.get("item_order") or idx)
        desig = str(li.get("designation") or "").strip()
        qty = _safe_float(li.get("quantity"), 1.0) or 1.0
        if qty <= 0:
            qty = 1.0
        pl = plan_lines_by_order.get(order) or (plan_lines_by_order.get(idx) if len(eff_items) == 1 else {}) or {}

        archetype = str(pl.get("archetype") or _infer_line_archetype_heuristic(desig)).upper()
        if archetype not in ARCHETYPE_REGIME_LABELS:
            archetype = "SKU_HARDWARE"
        archetype_counts[archetype] = archetype_counts.get(archetype, 0) + 1

        unit_mult = _safe_float(pl.get("unit_multiplier"), None)
        # Trust real BPDE quantity > 1 strictly! Only let LLM unit_multiplier supply counts when BPDE qty <= 1 (e.g. forfait/unparsed).
        if qty <= 1.0 and unit_mult is not None and unit_mult > 1.0:
            eff_qty = unit_mult
        else:
            eff_qty = qty

        line_ev = list(ev_by_line.get(order) or [])
        if not line_ev and len(eff_items) == 1 and ev_unassigned:
            line_ev = list(ev_unassigned)

        # Tier 1: USER_QUOTE (manual override on line or VERIFIED_QUOTE evidence)
        user_quotes = [
            ev for ev in line_ev
            if ev.get("verification_status") in ("VERIFIED_QUOTE", "USER_ENTERED")
            and _safe_float(ev.get("price_ht_normalized")) is not None
        ]
        user_override_unit = _safe_float(li.get("unit_cost_ht")) if legacy_estimation_source == "user_override" else None

        # Tier 2: WEB_GROUNDED (verified grounding URL with MAD HT or FX-normalized price)
        web_exact = [
            ev for ev in line_ev
            if ev.get("verification_status") in ("GROUNDED_WEB", "SNIPPET_ONLY")
            and ev.get("match_type") in ("exact", "equivalent")
            and (_safe_float(ev.get("price_ht_normalized")) is not None or _safe_float(ev.get("price_raw")) is not None)
        ]

        # Build line cost according to 5-tier hierarchy
        gline: Optional[GroundedLineCost] = None

        if user_quotes or (user_override_unit is not None and user_override_unit > 0):
            if user_quotes:
                chosen = next((q for q in user_quotes if q.get("is_selected")), user_quotes[0])
                u_ht = float(chosen["price_ht_normalized"])
                base_l = round(u_ht * eff_qty, 2)
                note = f"Devis vérifié ({chosen.get('supplier_name')}) : {u_ht:,.2f} DH HT × {eff_qty:g}"
                sources = [_to_web_source_ref(chosen, u_ht)]
            else:
                u_ht = float(user_override_unit)
                base_l = round(u_ht * eff_qty, 2)
                note = f"Coût saisi par votre équipe : {u_ht:,.2f} DH HT × {eff_qty:g}"
                sources = []
            gline = GroundedLineCost(
                item_order=order,
                designation=desig[:220],
                quantity=eff_qty,
                archetype=archetype,
                evidence_tier="USER_QUOTE",
                low_cost_ht=round(base_l * 0.92, 2),
                base_cost_ht=base_l,
                high_cost_ht=round(base_l * 1.08, 2),
                formula_note=note,
                web_sources=sources,
            )

        elif web_exact and archetype in ("SKU_HARDWARE", "SAAS_LICENSE"):
            def _is_intl_ev(ev: Dict[str, Any]) -> bool:
                cur_e = str(ev.get("currency") or "MAD").upper()
                notes_e = str(ev.get("notes") or "")
                return cur_e != "MAD" or bool(_INTL_NOTE_RE.search(notes_e))

            # Strictly prefer Moroccan MAD distributor rows over international fallback rows
            # (NEVER discard Moroccan MAD rows whose tax_basis is UNKNOWN, and NEVER average USD/EUR into a MAD median!)
            ma_candidates = [ev for ev in web_exact if not _is_intl_ev(ev)]
            intl_candidates = [ev for ev in web_exact if _is_intl_ev(ev)]

            def _select_best(pool: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                return (
                    [ev for ev in pool if ev.get("verification_status") == "GROUNDED_WEB" and ev.get("match_type") == "exact"]
                    or [ev for ev in pool if ev.get("verification_status") == "GROUNDED_WEB"]
                    or pool
                )

            def _extract_priced_refs(pool: List[Dict[str, Any]], *, allow_unknown_mad_ttc: bool) -> Tuple[List[float], List[WebSourceRef], str, bool, List[str], bool]:
                units_out: List[float] = []
                refs_out: List[WebSourceRef] = []
                p_suffix = ""
                used_assumed_ttc = False
                pack_notes: List[str] = []
                has_pack_mismatch = False
                for ev in pool[:6]:
                    u_ht = _safe_float(ev.get("price_ht_normalized"))
                    raw_p = _safe_float(ev.get("price_raw"))
                    cur = str(ev.get("currency") or "MAD").upper()
                    tb = str(ev.get("tax_basis") or "UNKNOWN").upper()
                    if u_ht is None and raw_p and raw_p > 0:
                        rate = fx_rates.get(cur)
                        if rate:
                            conv = raw_p * rate
                            if tb == "HT":
                                u_ht = round(conv, 2)
                            elif tb == "TTC":
                                u_ht = round(conv / (1.0 + max(0.0, tva_rate) / 100.0), 2)
                            elif allow_unknown_mad_ttc and cur == "MAD" and tb == "UNKNOWN":
                                # Moroccan online distributor prices without explicit HT/TTC tag are conventionally TTC
                                u_ht = round(conv / (1.0 + max(0.0, tva_rate) / 100.0), 2)
                                used_assumed_ttc = True
                    # Reconcile HT when tva_rate != 20% and raw TTC price is available
                    elif u_ht is not None and tb == "TTC" and abs(tva_rate - 20.0) > 0.01 and raw_p and raw_p > 0:
                        rate = fx_rates.get(cur)
                        if rate:
                            u_ht = round((raw_p * rate) / (1.0 + max(0.0, tva_rate) / 100.0), 2)
                    if u_ht is not None and u_ht > 0:
                        u_ht, pk_note, pk_mismatch = _reconcile_pack_unit_price(
                            u_ht,
                            bpde_unit=li.get("unit"),
                            bpde_desig=f"{desig} {li.get('technical_specs') or ''}",
                            ev_notes=ev.get("notes"),
                            ev_product_title=ev.get("product_title"),
                        )
                        if pk_note and pk_note not in pack_notes:
                            pack_notes.append(pk_note)
                        if pk_mismatch:
                            has_pack_mismatch = True
                        p_mult, p_txt = _detect_billing_period_multiplier(
                            notes=ev.get("notes"),
                            product_title=ev.get("product_title"),
                            web_price_period=pl.get("web_price_period"),
                            billing_months=pl.get("billing_months"),
                            fallback_text=f"{title} {desig}",
                        )
                        if p_txt and not p_suffix:
                            p_suffix = p_txt
                        scaled = round(u_ht * p_mult, 2)
                        units_out.append(scaled)
                        refs_out.append(_to_web_source_ref(ev, scaled))
                return units_out, refs_out, p_suffix, used_assumed_ttc, pack_notes, has_pack_mismatch

            ma_units, ma_refs, ma_suffix, ma_tax_assumed, ma_pack_notes, ma_pack_mismatch = _extract_priced_refs(
                _select_best(ma_candidates),
                allow_unknown_mad_ttc=True,
            )
            if ma_units:
                norm_units, refs, period_suffix, tax_assumed_used, pack_notes_used, pack_mismatch_used = (
                    ma_units, ma_refs, ma_suffix, ma_tax_assumed, ma_pack_notes, ma_pack_mismatch
                )
            else:
                norm_units, refs, period_suffix, tax_assumed_used, pack_notes_used, pack_mismatch_used = _extract_priced_refs(
                    _select_best(intl_candidates),
                    allow_unknown_mad_ttc=False,
                )

            if norm_units:
                med_unit = float(statistics.median(norm_units))
                # Use 3D Wholesale/Import Channel Bridge when evidence tags `price_tier` or config enables it
                explicit_tier = next(
                    (
                        str(ev.get("price_tier")).strip().lower()
                        for ev in (line_ev or [])
                        if isinstance(ev, dict) and ev.get("price_tier")
                    ),
                    None,
                )
                use_channel_bridge = bool(explicit_tier or (config or {}).get("apply_wholesale_channel_bridge"))
                if use_channel_bridge:
                    from src.engine.v3.rate_cards import compute_wholesale_channel_bridge

                    dom_sk = str(refs[0].source_kind or "moroccan_retailer") if refs else "moroccan_retailer"
                    dom_ms = "international_fallback" if (refs and all(r.is_international_fallback for r in refs)) else "morocco"
                    vol_ref = max(eff_qty, total_saas_units if archetype == "SAAS_LICENSE" else total_sku_units)
                    br = compute_wholesale_channel_bridge(
                        med_unit,
                        source_kind=dom_sk,
                        price_tier=explicit_tier,
                        market_scope=dom_ms,
                        volume_qty=vol_ref,
                        archetype=archetype,
                        sector=str((config or {}).get("sector") or "default"),
                    )
                    low_l = round(br["unit_low_ht"] * eff_qty, 2)
                    base_l = round(br["unit_base_ht"] * eff_qty, 2)
                    high_l = round(br["unit_high_ht"] * eff_qty, 2)
                    disc_txt = f"{br['channel_tag']} · {br['channel_note']}"
                else:
                    # Legacy volume-aware B2B discount bands (preserves retail base=1.00 on SKU when price_tier absent)
                    if archetype == "SAAS_LICENSE":
                        vol_ref = max(eff_qty, total_saas_units)
                        if vol_ref <= 5:
                            low_mult, base_mult, high_mult = 0.95, 1.00, 1.05
                            disc_txt = "petit volume ≤5 : -5% / public / +5%"
                        elif vol_ref >= 50:
                            low_mult, base_mult, high_mult = 0.78, 0.92, 1.05
                            disc_txt = "remise volume ≥50 : -22% / -8% / +5%"
                        else:
                            low_mult, base_mult, high_mult = 0.85, 0.95, 1.05
                            disc_txt = "remise CSP -15% / -5% / +5%"
                    else:
                        vol_ref = max(eff_qty, total_sku_units)
                        if vol_ref <= 5:
                            low_mult, base_mult, high_mult = 0.95, 1.00, 1.10
                            disc_txt = "petit volume ≤5 : -5% / base / +10%"
                        elif vol_ref >= 50:
                            low_mult, base_mult, high_mult = 0.78, 1.00, 1.08
                            disc_txt = "grossiste volume ≥50 : -22% / base / +8%"
                        else:
                            low_mult, base_mult, high_mult = 0.85, 1.00, 1.10
                            disc_txt = "canal Tier-1 -15% / base / +10%"
                    low_l = round(med_unit * eff_qty * low_mult, 2)
                    base_l = round(med_unit * eff_qty * base_mult, 2)
                    high_l = round(med_unit * eff_qty * high_mult, 2)
                tier = "WEB_GROUNDED" if any(r.verification_status == "GROUNDED_WEB" for r in refs) else "COMPARABLE_IMPLIED"
                intl_refs = [r for r in refs if r.is_international_fallback]
                is_intl_line = len(intl_refs) == len(refs) and len(refs) > 0
                intl_note: Optional[str] = None
                if is_intl_line:
                    countries = sorted({r.source_country for r in intl_refs if r.source_country})
                    c_lbl = ", ".join(countries) if countries else "l'étranger"
                    intl_note = (
                        f"Aucun prix public trouvé au Maroc — référence issue de : {c_lbl} "
                        "(hors transport international, douane et frais d'importation)."
                    )
                f_note = f"Prix web médian {med_unit:,.2f} DH HT{period_suffix} × {eff_qty:g} ({disc_txt})"
                if pack_notes_used:
                    f_note = f"{f_note} · {' ; '.join(pack_notes_used[:2])}"
                if tax_assumed_used and tva_rate > 0:
                    f_note = f"{f_note} · TVA non précisée sur certains sites (hypothèse TTC ÷ {1.0 + tva_rate / 100.0:.2f})"
                if intl_note:
                    f_note = f"{f_note} — {intl_note}"
                gline = GroundedLineCost(
                    item_order=order,
                    designation=desig[:220],
                    quantity=eff_qty,
                    archetype=archetype,
                    evidence_tier=tier,
                    low_cost_ht=low_l,
                    base_cost_ht=base_l,
                    high_cost_ht=high_l,
                    formula_note=f_note,
                    web_sources=refs,
                    web_query_used=str(pl.get("web_query") or "") or None,
                    is_international_fallback=is_intl_line,
                    source_country_note=intl_note,
                )
                if pack_mismatch_used:
                    gline.price_confidence_reason = "PACK_MISMATCH"

        if gline is None and archetype == "EFFORT_WBS" and isinstance(pl.get("wbs_tasks"), list) and pl.get("wbs_tasks"):
            has_effort_wbs = True
            tasks_out: List[WbsTask] = []
            sum_low = sum_base = sum_high = 0.0
            total_jh_base = 0.0
            from src.engine.v3.rate_cards import resolve_specialist_tjm_ht

            cfg_d = config or {}
            for t_raw in pl["wbs_tasks"][:10]:
                if not isinstance(t_raw, dict):
                    continue
                role_spec = str(t_raw.get("role_specialty") or "").strip().lower() or None
                src_mode = str(t_raw.get("sourcing_mode") or "INTERNAL_LOADED").strip().upper()
                phase_val = str(t_raw.get("phase") or "").strip().lower() or None
                rate_src = "LEGACY_4TIER_GRID"
                rate_warns: List[str] = []
                if role_spec:
                    raw_sen = str(t_raw.get("seniority") or t_raw.get("profile") or "confirmed").strip().lower()
                    spec_res = resolve_specialist_tjm_ht(
                        role_spec,
                        raw_sen,
                        src_mode,
                        tenant_rate_card=cfg_d.get("role_rate_card_ht"),
                        tenant_internal_roles=cfg_d.get("internal_roles"),
                        tenant_certifications=cfg_d.get("certifications"),
                        required_certifications=t_raw.get("certifications"),
                        utilization_rate=float(cfg_d.get("tjm_utilization_rate") or 0.78),
                        overhead_pct=float(cfg_d.get("tjm_overhead_pct") or 0.12),
                    )
                    prof = spec_res["seniority"]
                    src_mode = spec_res["sourcing_mode"]
                    tjm = float(spec_res["tjm_ht"])
                    rate_src = spec_res["source"]
                    rate_warns = list(spec_res["warnings"])
                else:
                    prof = str(t_raw.get("profile") or "confirmed").strip().lower()
                    if prof not in tjm_grid:
                        prof = "confirmed"
                    tjm = float(tjm_grid[prof])
                min_jh = max(0.0, _safe_float(t_raw.get("min_jh"), 0.0) or 0.0)
                lik_jh = max(min_jh, _safe_float(t_raw.get("likely_jh"), min_jh) or min_jh)
                max_jh = max(lik_jh, _safe_float(t_raw.get("max_jh"), lik_jh) or lik_jh)
                t_low = round(min_jh * tjm, 2)
                t_base = round(lik_jh * tjm, 2)
                t_high = round(max_jh * tjm, 2)
                sum_low += t_low
                sum_base += t_base
                sum_high += t_high
                total_jh_base += lik_jh
                tasks_out.append(WbsTask(
                    task=str(t_raw.get("task") or "Tâche")[:160],
                    profile=prof,
                    role_specialty=role_spec,
                    sourcing_mode=src_mode,
                    phase=phase_val,
                    min_jh=round(min_jh, 2),
                    likely_jh=round(lik_jh, 2),
                    max_jh=round(max_jh, 2),
                    tjm_ht=tjm,
                    low_ht=t_low,
                    base_ht=t_base,
                    high_ht=t_high,
                    template_allowed=bool(t_raw.get("template_allowed", False)),
                    rate_source=rate_src,
                    rate_warnings=rate_warns,
                ))
            infra = pl.get("infra_pass_through_ht") if isinstance(pl.get("infra_pass_through_ht"), dict) else {}
            inf_low = max(0.0, _safe_float(infra.get("low"), 0.0) or 0.0)
            inf_base = max(inf_low, _safe_float(infra.get("base"), inf_low) or inf_low)
            inf_high = max(inf_base, _safe_float(infra.get("high"), inf_base) or inf_base)
            sum_low = round(sum_low + inf_low, 2)
            sum_base = round(sum_base + inf_base, 2)
            sum_high = round(sum_high + inf_high, 2)
            if sum_base > 0:
                infra_note = f" + infra {inf_base:,.0f} DH" if inf_base > 0 else ""
                gline = GroundedLineCost(
                    item_order=order,
                    designation=desig[:220],
                    quantity=eff_qty,
                    archetype=archetype,
                    evidence_tier="CPS_WBS_ESTIMATE",
                    low_cost_ht=sum_low,
                    base_cost_ht=sum_base,
                    high_cost_ht=sum_high,
                    formula_note=f"WBS CPS : {len(tasks_out)} tâches, {total_jh_base:.1f} JH (base) × grille TJM Maroc{infra_note}",
                    wbs_tasks=tasks_out,
                )

        if gline is None and archetype == "AD_MEDIA_SPEND":
            gline = _compute_ad_media_line(
                order=order,
                desig=desig,
                bpde_qty=eff_qty,
                bpde_unit=li.get("unit"),
                title=title,
                ad_plan=pl.get("ad_media_plan"),
            )

        if gline is None and archetype == "LABOR_FTE_FLOOR":
            gline = _compute_labor_fte_line(
                order=order,
                desig=desig,
                bpde_qty=eff_qty,
                title=title,
                labor_plan=pl.get("labor_plan"),
            )

        if gline is None and archetype == "PER_DIEM_UNIT":
            gline = _compute_per_diem_line(
                order=order,
                desig=desig,
                bpde_qty=eff_qty,
                title=title,
                per_diem_plan=pl.get("per_diem_plan"),
            )

        if gline is None and archetype == "WORKS_SDP" and isinstance(pl.get("works_breakdown_ht"), dict):
            wb = pl["works_breakdown_ht"]
            mat = max(0.0, _safe_float(wb.get("material_ht"), 0.0) or 0.0)
            lab = max(0.0, _safe_float(wb.get("labor_ht"), 0.0) or 0.0)
            eqp = max(0.0, _safe_float(wb.get("equipment_ht"), 0.0) or 0.0)
            raw_sum = mat + lab + eqp
            if raw_sum > 0:
                overhead = round(raw_sum * 0.10, 2)
                base_l = round(raw_sum + overhead, 2)
                gline = GroundedLineCost(
                    item_order=order,
                    designation=desig[:220],
                    quantity=eff_qty,
                    archetype=archetype,
                    evidence_tier="CPS_WBS_ESTIMATE",
                    low_cost_ht=round(base_l * 0.90, 2),
                    base_cost_ht=base_l,
                    high_cost_ht=round(base_l * 1.20, 2),
                    formula_note=f"SDP : mat. {mat:,.0f} + MO {lab:,.0f} + engins {eqp:,.0f} + frais chantier 10%",
                )

        if gline is None:
            # Fallback to legacy CostEstimator line estimate (marked honestly as REGEX_HEURISTIC)
            li_unit = _safe_float(li.get("unit_cost_ht"), 0.0) or 0.0
            needs_src = bool(li.get("needs_source"))
            if li_unit > 0 and not needs_src:
                base_l = round(li_unit * qty, 2)
                gline = GroundedLineCost(
                    item_order=order,
                    designation=desig[:220],
                    quantity=qty,
                    archetype=archetype,
                    evidence_tier="REGEX_HEURISTIC",
                    low_cost_ht=round(base_l * 0.80, 2),
                    base_cost_ht=base_l,
                    high_cost_ht=round(base_l * 1.20, 2),
                    formula_note=f"Heuristique brute ({legacy_estimation_source}) : {li_unit:,.2f} DH HT × {qty:g} (±20%)",
                    web_query_used=str(pl.get("web_query") or "") or None,
                )
            else:
                gline = GroundedLineCost(
                    item_order=order,
                    designation=desig[:220],
                    quantity=qty,
                    archetype=archetype,
                    evidence_tier="NONE",
                    formula_note="Non sourcé — devis fournisseur ou recherche web requis",
                    web_query_used=str(pl.get("web_query") or "") or None,
                )

        # Compute deterministic 0..100 Price Confidence Score per line
        has_pack_mismatch_flag = gline.price_confidence_reason == "PACK_MISMATCH"
        c_score, c_lvl, c_lbl, c_rsn = compute_price_confidence(
            evidence_tier=gline.evidence_tier,
            sources=gline.web_sources,
            is_international_fallback=gline.is_international_fallback,
        )
        if has_pack_mismatch_flag:
            c_score = max(0, c_score - 10)
            c_lvl = "HIGH" if c_score >= 75 else ("MEDIUM" if c_score >= 45 else "LOW")
            c_lbl = "Confiance élevée" if c_lvl == "HIGH" else ("Confiance moyenne" if c_lvl == "MEDIUM" else "Confiance faible — devis requis")
            c_rsn = (c_rsn.rstrip(".") + " · Conditionnement différent (à vérifier).").lstrip(" ·")
        gline.price_confidence_score = c_score
        gline.price_confidence_level = c_lvl
        gline.price_confidence_label_fr = c_lbl
        gline.price_confidence_reason = c_rsn

        if gline.base_cost_ht is not None and gline.base_cost_ht > 0:
            has_any_priced_line = True
            total_low_dir += float(gline.low_cost_ht or gline.base_cost_ht)
            total_base_dir += float(gline.base_cost_ht)
            total_high_dir += float(gline.high_cost_ht or gline.base_cost_ht)
        grounded_lines.append(gline)

    # Determine dominant archetype for regime labels
    dominant_arch = max(archetype_counts.items(), key=lambda kv: kv[1])[0] if archetype_counts else "SKU_HARDWARE"
    regime_labels = ARCHETYPE_REGIME_LABELS.get(dominant_arch, ("Coût -20%", "Coût Base", "Coût +20%"))

    # Aggregate overall provenance tier (weakest priced line dominates if mixed)
    priced_tiers = [ln.evidence_tier for ln in grounded_lines if ln.base_cost_ht and ln.base_cost_ht > 0]
    if not has_any_priced_line:
        if legacy_base_cost_ht and legacy_base_cost_ht > 0 and legacy_estimation_source != "needs_source":
            total_base_dir = float(legacy_base_cost_ht)
            total_low_dir = round(total_base_dir * 0.80, 2)
            total_high_dir = round(total_base_dir * 1.20, 2)
            overall_tier = "USER_QUOTE" if legacy_estimation_source == "user_override" else "REGEX_HEURISTIC"
            has_any_priced_line = True
        else:
            overall_tier = "NONE"
    else:
        min_rank = min(EVIDENCE_TIER_RANK.get(t, 0) for t in priced_tiers)
        inv_rank = {v: k for k, v in EVIDENCE_TIER_RANK.items()}
        overall_tier = inv_rank.get(min_rank, "REGEX_HEURISTIC")

    if overall_tier == "USER_QUOTE":
        cost_rel = "HIGH"
    elif overall_tier in ("WEB_GROUNDED", "CPS_WBS_ESTIMATE"):
        cost_rel = "MEDIUM"
    elif overall_tier in ("COMPARABLE_IMPLIED", "REGEX_HEURISTIC"):
        cost_rel = "LOW_HEURISTIC"
    else:
        cost_rel = "UNRELIABLE"

    # Compute Moroccan indirects & BFR ONLY when we have grounded/WBS lines
    cps_terms = dict(plan_dict.get("cps_terms")) if isinstance(plan_dict.get("cps_terms"), dict) else {}
    # Override generic defaults with deterministic clauses parsed straight from the real DCE / AO metadata
    _dce_low = str(dce_text or "")
    if _dce_low:
        if re.search(r"tous\s+les\s+(?:six|6)\s+mois", _dce_low, re.IGNORECASE):
            cps_terms["payment_days"] = max(int(_safe_float(cps_terms.get("payment_days"), 0) or 0), 180)
        elif re.search(r"tous\s+les\s+(?:trois|3)\s+mois", _dce_low, re.IGNORECASE):
            cps_terms["payment_days"] = max(int(_safe_float(cps_terms.get("payment_days"), 0) or 0), 90)
        if re.search(r"garantie\s+minimale.{0,140}(?:trois|3)\s*\(?3?\)?\s*ans?", _dce_low, re.IGNORECASE | re.DOTALL):
            cps_terms["warranty_months"] = max(int(_safe_float(cps_terms.get("warranty_months"), 0) or 0), 36)
        elif re.search(r"garantie\s+minimale.{0,140}(?:deux|2)\s*\(?2?\)?\s*ans?", _dce_low, re.IGNORECASE | re.DOTALL):
            cps_terms["warranty_months"] = max(int(_safe_float(cps_terms.get("warranty_months"), 0) or 0), 24)
    if ao_caution_provisoire_mad and ao_estimation_mad and ao_estimation_mad > 0:
        real_c_pct = round((float(ao_caution_provisoire_mad) / float(ao_estimation_mad)) * 100.0, 2)
        if 0.1 <= real_c_pct <= 10.0:
            cps_terms["caution_pct"] = real_c_pct
    indirects = IndirectCostsBreakdown()
    total_low_ht: Optional[float] = None
    total_base_ht: Optional[float] = None
    total_high_ht: Optional[float] = None

    all_desigs = " ".join(str(ln.designation or "") for ln in grounded_lines[:10])
    freight_zone, is_cold_chain, freight_detail = classify_moroccan_freight_profile(
        delivery_location=delivery_location,
        title=title,
        designations=all_desigs,
    )
    eff_req_delivery = (
        False
        if dominant_arch in ("SAAS_LICENSE", "AD_MEDIA_SPEND", "LABOR_FTE_FLOOR")
        else bool(cps_terms.get("requires_site_delivery", True))
    )
    # Only apply cold-chain surcharge to physical goods (SKU_HARDWARE), never pure consulting/catering
    eff_cold_chain = bool(is_cold_chain and dominant_arch == "SKU_HARDWARE" and eff_req_delivery)

    if has_any_priced_line and total_base_dir > 0:
        if overall_tier in ("WEB_GROUNDED", "CPS_WBS_ESTIMATE", "USER_QUOTE"):
            indirects = compute_moroccan_indirects_ht(
                direct_base_cost_ht=total_base_dir,
                source_type=source_type,
                warranty_months=int(_safe_float(cps_terms.get("warranty_months"), 12) or 12),
                payment_days=int(payment_days_override or _safe_float(cps_terms.get("payment_days"), 90) or 90),
                retenue_garantie_pct=float(_safe_float(cps_terms.get("retenue_garantie_pct"), 0.0) or 0.0),
                caution_pct=float(_safe_float(cps_terms.get("caution_pct"), 0.0) or 0.0),
                has_effort_wbs=has_effort_wbs,
                requires_site_delivery=eff_req_delivery,
                freight_zone=freight_zone,
                cold_chain=eff_cold_chain,
                freight_note_detail=freight_detail,
            )
        if re.search(r"p[ée]nalit[ée].{0,160}(\d[\d\s.,]*\s*(?:dhs?|mad|dirhams?))", _dce_low, re.IGNORECASE | re.DOTALL):
            _m_pen = re.search(r"p[ée]nalit[ée].{0,160}?(\d[\d\s.,]*\s*(?:dhs?|mad|dirhams?))", _dce_low, re.IGNORECASE | re.DOTALL)
            if _m_pen:
                indirects.notes.append(f"Risque pénalité retard CPS : {' '.join(_m_pen.group(1).split())}/jour (plafond 10%)")
        ind_tot = indirects.total_indirects_ht
        total_low_ht = round(total_low_dir + ind_tot * 0.85, 2)
        total_base_ht = round(total_base_dir + ind_tot, 2)
        total_high_ht = round(total_high_dir + ind_tot * 1.15, 2)

    # Top-down Annexe B Triangulation & AO Estimation MO sanity gate
    tri_status = "NO_CORRIDOR"
    tri_div_pct: Optional[float] = None
    tri_note: Optional[str] = None
    est_base_ttc_check = (
        total_base_ht * (1.0 + max(0.0, tva_rate) / 100.0)
        if (total_base_ht and total_base_ht > 0)
        else None
    )
    if est_base_ttc_check is not None and ao_estimation_mad and ao_estimation_mad > 0:
        est_mo = float(ao_estimation_mad)
        mo_gap_pct = round(((est_base_ttc_check - est_mo) / est_mo) * 100.0, 1)
        if est_base_ttc_check < est_mo * 0.50:
            tri_status = "DIVERGENT_LOW"
            tri_div_pct = mo_gap_pct
            tri_note = (
                f"Écart critique vs estimation MO : notre coût de base ({est_base_ttc_check:,.0f} DH TTC) "
                f"est inférieur de {abs(mo_gap_pct):.1f}% à l'estimation ({est_mo:,.0f} DH TTC) — "
                "le modèle WBS ne couvre probablement pas les fournitures matérielles, BPDE ou sous-traitance agréée du CPS."
            )
            cost_rel = "LOW_HEURISTIC"
        elif est_base_ttc_check > est_mo * 1.20:
            tri_status = "DIVERGENT_HIGH"
            tri_div_pct = mo_gap_pct
            tri_note = (
                f"Écart critique vs estimation MO : notre coût de base ({est_base_ttc_check:,.0f} DH TTC) "
                f"dépasse de {mo_gap_pct:.1f}% l'estimation ({est_mo:,.0f} DH TTC, au-dessus du plafond +20%) — vérifier la durée (annuelle vs pluriannuelle) et les prix unitaires."
            )
            cost_rel = "LOW_HEURISTIC"

    if (
        tri_status == "NO_CORRIDOR"
        and est_base_ttc_check is not None
        and comparable_count >= 3
        and comparable_p25_ttc
        and comparable_p75_ttc
    ):
        est_base_ttc = est_base_ttc_check
        if est_base_ttc < comparable_p25_ttc * 0.65:
            tri_status = "DIVERGENT_LOW"
            tri_div_pct = round(((est_base_ttc - comparable_p25_ttc) / comparable_p25_ttc) * 100.0, 1)
            tri_note = (
                f"Alerte triangulation : notre coût de base ({est_base_ttc:,.0f} DH TTC) est inférieur "
                f"de {abs(tri_div_pct):.1f}% au P25 des {comparable_count} comparables ({comparable_p25_ttc:,.0f} DH TTC) — "
                "vérifier les quantités, la durée ou les postes cachés du CPS."
            )
        elif est_base_ttc > comparable_p75_ttc * 1.35:
            tri_status = "DIVERGENT_HIGH"
            tri_div_pct = round(((est_base_ttc - comparable_p75_ttc) / comparable_p75_ttc) * 100.0, 1)
            tri_note = (
                f"Alerte triangulation : notre coût de base ({est_base_ttc:,.0f} DH TTC) dépasse "
                f"de {tri_div_pct:.1f}% le P75 des {comparable_count} comparables ({comparable_p75_ttc:,.0f} DH TTC) — "
                "vérifier le régime (ex: sur-mesure vs CMS réutilisé) ou des prix unitaires surestimés."
            )
        else:
            tri_status = "ALIGNED"
            ref_p50 = comparable_p50_ttc or ((comparable_p25_ttc + comparable_p75_ttc) / 2.0)
            tri_div_pct = round(((est_base_ttc - ref_p50) / ref_p50) * 100.0, 1)
            tri_note = f"Cohérent avec le corridor Annexe B (n={comparable_count}, P25={comparable_p25_ttc:,.0f} – P75={comparable_p75_ttc:,.0f} DH TTC)."

    # Weighted overall price confidence across priced lines
    priced_glines = [gl for gl in grounded_lines if gl.base_cost_ht and gl.base_cost_ht > 0]
    if priced_glines:
        w_sum = sum(float(gl.base_cost_ht or 0.0) for gl in priced_glines)
        ov_score = int(round(sum(gl.price_confidence_score * float(gl.base_cost_ht or 0.0) for gl in priced_glines) / w_sum)) if w_sum > 0 else 0
        if ov_score >= 75:
            ov_lvl, ov_lbl = "HIGH", "Confiance élevée"
        elif ov_score >= 45:
            ov_lvl, ov_lbl = "MEDIUM", "Confiance moyenne"
        else:
            ov_lvl, ov_lbl = "LOW", "Confiance faible — devis requis"
        weakest = min(priced_glines, key=lambda g: g.price_confidence_score)
        ov_reason = weakest.price_confidence_reason
        # Hard confidence downgrade when cost estimate diverges > 35-50% from estimation MO or comparables
        if tri_status in ("DIVERGENT_LOW", "DIVERGENT_HIGH"):
            ov_score = min(ov_score, 32)
            ov_lvl = "LOW"
            ov_lbl = "Confiance faible — devis & BPDE requis"
            ov_reason = tri_note or ov_reason
    else:
        ov_score, ov_lvl, ov_lbl = 0, "LOW", "Aucun prix trouvé — devis requis"
        ov_reason = "Aucune source tarifaire exploitable n'a été trouvée."

    # Hide web/IT presets (CMS / ESN) on physical/industrial equipment maintenance tenders
    _is_industrial_maint = bool(
        re.search(
            r"\b(?:ponts?\s+bascules?|p[èe]ses?\s*palettes?|pesage|m[ée]trolog|[ée]talonnage|"
            r"ascenseurs?|groupes?\s+[ée]lectrog[èe]nes?|climatisation|chaudi[èe]res?|compresseurs?|"
            r"chambres?\s+froides?|plomberie|flotte|v[ée]hicules?|engins?|transformateurs?)\b",
            f"{title} {all_desigs}".lower(),
        )
    )
    filtered_presets = [
        p for p in MOROCCAN_OPERATING_PRESETS
        if dominant_arch in (p.get("archetypes") or [])
        and not (_is_industrial_maint and p.get("code") in ("cms_reuse", "esn_custom"))
    ]

    return GroundedCostSummary(
        overall_evidence_tier=overall_tier,
        cost_reliability=cost_rel,
        price_confidence_score=ov_score,
        price_confidence_level=ov_lvl,
        price_confidence_label_fr=ov_lbl,
        price_confidence_reason=ov_reason,
        regime_labels=regime_labels,
        direct_low_cost_ht=round(total_low_dir, 2) if has_any_priced_line else None,
        direct_base_cost_ht=round(total_base_dir, 2) if has_any_priced_line else None,
        direct_high_cost_ht=round(total_high_dir, 2) if has_any_priced_line else None,
        indirects=indirects,
        total_low_cost_ht=total_low_ht,
        total_base_cost_ht=total_base_ht,
        total_high_cost_ht=total_high_ht,
        lines=grounded_lines,
        hidden_cost_drivers=[
            d for d in (plan_dict.get("hidden_cost_drivers") or [])[:8] if isinstance(d, dict)
        ],
        triangulation_status=tri_status,
        triangulation_divergence_pct=tri_div_pct,
        triangulation_note=tri_note,
        web_queries_executed=web_queries_executed,
        web_queries_cached=web_queries_cached,
        fx_rates_used=fx_rates,
        tva_rate_used=eff_tva_rate,
        tva_rate_reason=tva_rate_reason,
        tjm_grid_used=tjm_grid,
        dominant_archetype=dominant_arch,
        presets=filtered_presets,
        cps_terms={
            "warranty_months": int(_safe_float(cps_terms.get("warranty_months"), 12) or 12),
            "payment_days": int(payment_days_override or _safe_float(cps_terms.get("payment_days"), 90) or 90),
            "retenue_garantie_pct": float(_safe_float(cps_terms.get("retenue_garantie_pct"), 0.0) or 0.0),
            "caution_pct": float(_safe_float(cps_terms.get("caution_pct"), 0.0) or 0.0),
            "requires_site_delivery": eff_req_delivery,
            "freight_zone": freight_zone,
            "cold_chain": eff_cold_chain,
            "freight_note_detail": freight_detail,
        },
    )


def compute_scenario_fit_and_breakeven(
    grounded_cost: Dict[str, Any],
    *,
    awarded_amount_ht: Optional[float],
    target_margin_pct: float = 20.0,
    source_type: str = "bdc",
) -> Dict[str, Any]:
    """Deterministically evaluate every Moroccan operating-model preset & solve break-even levers.

    Exact math parity target for `cost_simulator.js`:
      - Labor = sum(likely_jh * jh_mult * preset_tjm[profile] * overhead_mult)
      - Infra = infra_base * infra_mult
      - SKU/SaaS = base_list * (1 - discount_pct / 100)
      - Total HT = direct_ht + indirects(direct_ht, cps_terms)
    """
    if not awarded_amount_ht or awarded_amount_ht <= 0:
        return {"preset_fits": [], "break_even": None}

    lines = list(grounded_cost.get("lines") or [])
    dom_arch = str(grounded_cost.get("dominant_archetype") or "SKU_HARDWARE")
    cps_terms = dict(grounded_cost.get("cps_terms") or {})
    presets = [p for p in MOROCCAN_OPERATING_PRESETS if dom_arch in (p.get("archetypes") or [])]

    def _eval_params(
        tjm_grid: Dict[str, float],
        jh_mult: float = 1.0,
        overhead_mult: float = 1.0,
        infra_mult: float = 1.0,
        discount_pct: float = 0.0,
    ) -> Dict[str, Any]:
        labor_ht = 0.0
        infra_ht = 0.0
        catalog_ht = 0.0
        total_jh = 0.0
        for ln in lines:
            arch = str(ln.get("archetype") or "SKU_HARDWARE")
            tasks = list(ln.get("wbs_tasks") or [])
            if arch == "EFFORT_WBS" and tasks:
                task_base_sum = 0.0
                for wt in tasks:
                    prof = str(wt.get("profile") or "confirmed").lower()
                    tjm = float(tjm_grid.get(prof, tjm_grid.get("confirmed", 1000.0)))
                    jh = float(wt.get("likely_jh") or 0.0) * jh_mult
                    total_jh += jh
                    labor_ht += jh * tjm * overhead_mult
                    task_base_sum += float(wt.get("base_ht") or 0.0)
                line_base = float(ln.get("base_cost_ht") or 0.0)
                infra_base = max(0.0, line_base - task_base_sum)
                infra_ht += infra_base * infra_mult
            else:
                b = float(ln.get("base_cost_ht") or 0.0)
                if b > 0:
                    # For SaaS/SKU, normalize back out default discount if formula indicates it
                    catalog_ht += b * (1.0 - max(-30.0, min(60.0, discount_pct)) / 100.0)
        direct_ht = round(labor_ht + infra_ht + catalog_ht, 2)
        ind = compute_moroccan_indirects_ht(
            direct_base_cost_ht=direct_ht,
            source_type=source_type,
            warranty_months=int(cps_terms.get("warranty_months") or 12),
            payment_days=int(cps_terms.get("payment_days") or 90),
            retenue_garantie_pct=float(cps_terms.get("retenue_garantie_pct") or 0.0),
            caution_pct=float(cps_terms.get("caution_pct") or 0.0),
            has_effort_wbs=(dom_arch == "EFFORT_WBS"),
            requires_site_delivery=(
                False
                if dom_arch in ("SAAS_LICENSE", "AD_MEDIA_SPEND", "LABOR_FTE_FLOOR")
                else bool(cps_terms.get("requires_site_delivery", True))
            ),
            freight_zone=str(cps_terms.get("freight_zone") or "hub"),
            cold_chain=bool(cps_terms.get("cold_chain", False)),
            freight_note_detail=str(cps_terms.get("freight_note_detail") or ""),
        )
        total_ht = round(direct_ht + ind.total_indirects_ht, 2)
        margin_dh = round(awarded_amount_ht - total_ht, 2)
        gm_pct = round((margin_dh / awarded_amount_ht) * 100.0, 1)
        avg_tjm = round((labor_ht / total_jh), 0) if total_jh > 0 else None
        return {
            "labor_ht": round(labor_ht, 2),
            "infra_ht": round(infra_ht, 2),
            "catalog_ht": round(catalog_ht, 2),
            "direct_ht": direct_ht,
            "indirects_ht": round(ind.total_indirects_ht, 2),
            "total_ht": total_ht,
            "margin_dh": margin_dh,
            "gross_margin_pct": gm_pct,
            "total_jh": round(total_jh, 1),
            "avg_effective_tjm": avg_tjm,
        }

    # Evaluate each preset against the awarded price
    fits: List[Dict[str, Any]] = []
    for p in presets:
        ev = _eval_params(
            tjm_grid=p["tjm_grid_ht"],
            jh_mult=float(p["jh_multiplier"]),
            overhead_mult=float(p["overhead_multiplier"]),
            infra_mult=float(p["infra_multiplier"]),
            discount_pct=float(p["discount_pct"]),
        )
        # Score fit: realistic winning margin on Moroccan BDC/AO is 10%..35% gross margin
        gm = ev["gross_margin_pct"]
        if 10.0 <= gm <= 35.0:
            fit_label = "TRES_PLAUSIBLE"
        elif 0.0 <= gm < 10.0 or 35.0 < gm <= 55.0:
            fit_label = "PLAUSIBLE"
        elif gm > 55.0:
            fit_label = "MARGE_ELEVEE"
        else:
            fit_label = "DEFICITAIRE"
        fits.append({
            "code": p["code"],
            "label": p["label"],
            "short_label": p["short_label"],
            "description": p["description"],
            "params": {
                "tjm_grid_ht": p["tjm_grid_ht"],
                "jh_multiplier": p["jh_multiplier"],
                "overhead_multiplier": p["overhead_multiplier"],
                "infra_multiplier": p["infra_multiplier"],
                "discount_pct": p["discount_pct"],
            },
            "fit_status": fit_label,
            **ev,
        })

    # Analytic break-even solver on the baseline grid (fixed infra + indirect ratio)
    base_grid = dict(grounded_cost.get("tjm_grid_used") or DEFAULT_MOROCCAN_TJM_GRID_HT)
    base_ev = _eval_params(tjm_grid=base_grid)
    indirect_ratio = (base_ev["indirects_ht"] / base_ev["direct_ht"]) if base_ev["direct_ht"] > 0 else 0.0
    fixed_infra = base_ev["infra_ht"]

    def _solve_for_target_gm(t_gm_pct: float) -> Dict[str, Any]:
        target_total_ht = awarded_amount_ht * (1.0 - t_gm_pct / 100.0)
        max_direct_ht = max(0.0, target_total_ht / (1.0 + indirect_ratio))
        max_variable_ht = max(0.0, max_direct_ht - fixed_infra)
        out: Dict[str, Any] = {
            "target_gross_margin_pct": t_gm_pct,
            "max_total_cost_ht": round(target_total_ht, 2),
            "max_direct_cost_ht": round(max_direct_ht, 2),
        }
        if base_ev["labor_ht"] > 0 and base_ev["total_jh"] > 0:
            mult = max_variable_ht / base_ev["labor_ht"]
            out["required_tjm_ht_avg"] = round(float(base_ev["avg_effective_tjm"] or 0.0) * mult, 0)
            out["required_jh_total"] = round(base_ev["total_jh"] * mult, 1)
            out["required_multiplier"] = round(mult, 3)
        elif base_ev["catalog_ht"] > 0:
            req_disc = (1.0 - (max_variable_ht / base_ev["catalog_ht"])) * 100.0
            out["required_discount_pct"] = round(req_disc, 1)
        return out

    return {
        "preset_fits": fits,
        "break_even": {
            "awarded_amount_ht": round(awarded_amount_ht, 2),
            "base_total_ht": base_ev["total_ht"],
            "base_indirect_ratio": round(indirect_ratio, 4),
            "fixed_infra_ht": round(fixed_infra, 2),
            "at_0_pct": _solve_for_target_gm(0.0),
            "at_target_pct": _solve_for_target_gm(target_margin_pct),
        },
    }


_INTL_NOTE_RE = re.compile(r"\[Source internationale\s*:\s*([^—\]]+?)(?:\s*—|\])", re.IGNORECASE)


def compute_price_confidence(
    *,
    evidence_tier: str,
    sources: List[WebSourceRef],
    is_international_fallback: bool = False,
) -> Tuple[int, str, str, str]:
    """Deterministic 0..100 Price Confidence Score per line (never guessed by LLM).

    Rubric:
      - Source type (max 35): USER_QUOTE=+35, GROUNDED_WEB=+25, SNIPPET_ONLY=+10
      - Product match (max 25): exact=+25, equivalent=+12, WBS=+18, heuristic=+5
      - Market & origin (max 20): Morocco MAD=+20, WBS local TJM=+18, international=+8
      - Multi-source agreement (max 15): >=2 sources within ±20%=+15, >=2 wider=+8, 1=+4
      - Stock & freshness (max 5): in_stock=+5
    """
    reasons: List[str] = []
    score = 0

    if evidence_tier == "USER_QUOTE":
        score = 95 if sources else 90
        return score, "HIGH", "Confiance élevée (devis vérifié)", "Basé sur un devis fournisseur ou un coût saisi par votre équipe."

    if evidence_tier == "CPS_WBS_ESTIMATE":
        return 68, "MEDIUM", "Confiance moyenne (modèle métier Maroc)", "Estimé de manière déterministe selon le modèle métier applicable (tâches, média, SMIG ou tarif unitaire Maroc)."

    if evidence_tier in ("REGEX_HEURISTIC", "NONE"):
        if evidence_tier == "NONE":
            return 0, "LOW", "Aucun prix trouvé — devis requis", "Aucune source fiable trouvée pour ce poste."
        return 25, "LOW", "Confiance faible (estimation rapide)", "Estimation générique sans devis ni prix web vérifié."

    # Web-backed line (WEB_GROUNDED or COMPARABLE_IMPLIED)
    has_grounded_url = any(r.verification_status == "GROUNDED_WEB" and r.source_url for r in sources)
    if has_grounded_url:
        score += 25
        reasons.append("lien web vérifié")
    else:
        score += 10
        reasons.append("extrait web sans lien direct")

    has_exact = any(r.match_type == "exact" for r in sources)
    has_equiv = any(r.match_type == "equivalent" for r in sources)
    if has_exact:
        score += 25
        reasons.append("référence exacte")
    elif has_equiv:
        score += 12
        reasons.append("équivalent")

    if is_international_fallback:
        score += 8
        reasons.append("prix international (hors transport/douane)")
    else:
        score += 20
        reasons.append("source Maroc")

    units = [float(r.unit_ht_mad) for r in sources if r.unit_ht_mad and float(r.unit_ht_mad) > 0]
    if len(units) >= 2:
        med = float(statistics.median(units))
        spread = (max(units) - min(units)) / med if med > 0 else 1.0
        if spread <= 0.40:
            score += 15
            reasons.append(f"{len(units)} sources cohérentes")
        else:
            score += 8
            reasons.append(f"{len(units)} sources (écart large)")
    elif len(units) == 1:
        score += 4
        reasons.append("1 seule source")

    if any(r.availability == "in_stock" for r in sources):
        score += 5
        reasons.append("en stock")

    if any(r.tax_basis == "UNKNOWN" and r.currency == "MAD" and r.unit_ht_mad for r in sources):
        score -= 6
        reasons.append("TVA à confirmer (hypothèse TTC)")

    score = max(0, min(100, score))
    if score >= 75:
        lvl, lbl = "HIGH", "Confiance élevée"
    elif score >= 45:
        lvl, lbl = "MEDIUM", "Confiance moyenne"
    else:
        lvl, lbl = "LOW", "Confiance faible — devis requis"
    return score, lvl, lbl, " · ".join(reasons).capitalize() + "."


def _to_web_source_ref(ev: Dict[str, Any], scaled_unit_ht: Optional[float]) -> WebSourceRef:
    notes_txt = str(ev.get("notes") or "")
    m_intl = _INTL_NOTE_RE.search(notes_txt)
    cur = str(ev.get("currency") or "MAD").upper()
    is_intl = bool(m_intl) or (cur != "MAD")
    src_country = m_intl.group(1).strip() if m_intl else (cur if cur != "MAD" else "Maroc")
    return WebSourceRef(
        supplier_name=str(ev.get("supplier_name") or "Source web"),
        product_title=ev.get("product_title"),
        price_raw=_safe_float(ev.get("price_raw")),
        currency=cur,
        tax_basis=str(ev.get("tax_basis") or "UNKNOWN"),
        unit_ht_mad=round(scaled_unit_ht, 2) if scaled_unit_ht is not None else None,
        availability=str(ev.get("availability") or "unknown").lower(),
        source_kind=str(ev.get("source_kind") or "google_search_snippet").lower(),
        source_url=ev.get("source_url"),
        source_domain=ev.get("source_domain"),
        verification_status=str(ev.get("verification_status") or "SNIPPET_ONLY"),
        match_type=str(ev.get("match_type") or "unknown"),
        is_international_fallback=is_intl,
        source_country=src_country,
        checked_at=str(ev.get("checked_at") or "")[:10] or None,
    )


async def extract_cost_grounding_plan(
    *,
    title: str,
    source_type: str,
    line_items: List[Dict[str, Any]],
    dce_excerpts: Optional[List[str]] = None,
    config: Optional[Dict[str, Any]] = None,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Single lightweight Gemini call to classify lines, extract CPS drivers & build WBS / web queries."""
    from src.engine.v3.pipeline import _call_gemini_stage
    from src.engine.v3.rate_cards import ROLE_SPECIALTIES, classify_tender_scale_tier

    cfg = config or {}
    model = str(cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-3.5-flash-lite")
    scale_info = classify_tender_scale_tier(
        source_type=source_type,
        estimation_mad=cfg.get("ao_estimation_mad"),
        dce_text="\n".join(str(ex) for ex in (dce_excerpts or [])),
        line_count=len(line_items or []),
    )
    all_items = list(line_items or [])
    if len(all_items) <= 15:
        chunks = [all_items]
    else:
        chunks = [all_items[i : i + 15] for i in range(0, len(all_items), 15)]

    caller = stage_caller or _call_gemini_stage
    merged_lines: List[Dict[str, Any]] = []
    base_plan: Dict[str, Any] = {}
    tot_in = tot_out = tot_lat = 0
    tot_cost = 0.0
    used_model = model

    for chunk in chunks:
        payload = {
            "source_type": source_type,
            "scale_tier": scale_info["scale_tier"],
            "sector": str(cfg.get("sector") or "unknown"),
            "title": title,
            "tenant_internal_roles": list(cfg.get("internal_roles") or []),
            "allowed_role_specialties": list(ROLE_SPECIALTIES),
            "line_items": [
                {
                    "item_order": li.get("item_order") or (i + 1),
                    "designation": str(li.get("designation") or "")[:350],
                    "technical_specs": str(li.get("technical_specs") or "")[:240] or None,
                    "quantity": li.get("quantity"),
                    "unit": li.get("unit"),
                }
                for i, li in enumerate(chunk)
            ],
            "dce_excerpts": [str(ex)[:1800] for ex in (dce_excerpts or [])[:8]],
        }
        res = await caller(
            system_instruction=COST_ARCHETYPE_AND_WBS_SYSTEM_PROMPT,
            user_payload="DOSSIER_A_DECOMPOSER:\n" + json.dumps(payload, ensure_ascii=False, indent=2),
            model=model,
            max_output_tokens=3500,
            temperature=0.1,
            timeout_s=int(cfg.get("timeout_s") or 35),
            config=cfg,
        )
        used_model = res.get("model") or used_model
        tot_in += int(res.get("input_tokens") or 0)
        tot_out += int(res.get("output_tokens") or 0)
        tot_cost += float(res.get("cost_usd") or 0.0)
        tot_lat += int(res.get("latency_ms") or 0)
        parsed = res.get("parsed")
        if isinstance(parsed, dict):
            if not base_plan:
                base_plan = dict(parsed)
            merged_lines.extend(list(parsed.get("lines") or []))

    if base_plan:
        base_plan["lines"] = merged_lines
        return {
            "plan": base_plan,
            "model": used_model,
            "input_tokens": tot_in,
            "output_tokens": tot_out,
            "cost_usd": round(tot_cost, 6),
            "latency_ms": tot_lat,
        }
    return {"plan": {}, "model": model, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "latency_ms": 0}


async def ground_top_lines_via_web(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    plan: Dict[str, Any],
    line_items: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
    created_by_email: Optional[str] = None,
    search_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Reuse fresh verified/grounded SupplierPriceEvidence (this tender + cross-tender catalog), then run capped spend-ranked google_search."""
    from datetime import datetime, timedelta, timezone
    from src.engine.agent.price_research import lookup_tenant_historical_evidence

    cfg = config or {}
    fx_rates = _resolve_fx_rates(cfg)
    max_queries = max(0, min(int(cfg.get("cost_grounding_max_web_queries") or 6), 12))
    ttl_days = max(1, min(int(cfg.get("price_evidence_ttl_days") or 30), 365))
    catalog_ttl_days = max(ttl_days, int(cfg.get("catalog_price_ttl_days") or 180))
    allow_web = bool(cfg.get("price_research_enabled", False)) or (search_caller is not None)
    search_model = str(cfg.get("price_research_model") or "gemini-3.6-flash")
    fallback_model = str(cfg.get("fallback_model") or "gemini-3.5-flash-lite")

    existing_resp = await list_price_evidence(session, tenant_id=tenant_id, portal_id=portal_id)
    all_rows: List[Dict[str, Any]] = list(existing_resp.get("items") or [])
    cutoff = datetime.now(timezone.utc) - timedelta(days=ttl_days)

    def _is_fresh_cache_row(row: Dict[str, Any]) -> bool:
        st = str(row.get("verification_status") or "").upper()
        if st in ("VERIFIED_QUOTE", "USER_QUOTE"):
            return True
        if st != "GROUNDED_WEB":
            # SNIPPET_ONLY stays as fallback data in all_rows, but does NOT block a fresh grounded retry!
            return False
        raw_ts = row.get("checked_at")
        if not raw_ts:
            return False
        try:
            dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt >= cutoff
        except Exception:
            return False

    cached_lines = {
        int(r["line_order"])
        for r in all_rows
        if r.get("line_order") is not None and _is_fresh_cache_row(r)
    }

    # Tier-2 Cross-Tender Tenant Quote Memory: reuse verified/grounded prices from past tenders before hitting web!
    for idx_i, li in enumerate(line_items or [], start=1):
        lo = int(li.get("item_order") or idx_i)
        if lo in cached_lines:
            continue
        q_txt = " ".join(filter(None, [str(li.get("designation") or ""), str(li.get("technical_specs") or "")])).strip()
        if not q_txt:
            continue
        try:
            hist_hits = await lookup_tenant_historical_evidence(
                session,
                tenant_id=tenant_id,
                query_text=q_txt,
                exclude_portal_id=portal_id,
                ttl_days=catalog_ttl_days,
                limit=3,
            )
            if hist_hits:
                for hh in hist_hits:
                    row_copy = dict(hh)
                    row_copy["line_order"] = lo
                    src_pid = hh.get("catalog_source_portal_id")
                    prev_note = str(row_copy.get("notes") or "")
                    if f"[CATALOG_REUSE: #{src_pid}]" not in prev_note:
                        row_copy["notes"] = (f"[CATALOG_REUSE: #{src_pid}] " + prev_note).strip()
                    all_rows.append(row_copy)
                cached_lines.add(lo)
        except Exception as _hist_exc:
            logger.debug("[cost_grounding] cross-tender catalog lookup skipped: %s", _hist_exc)

    web_cached = len(cached_lines)
    web_executed = 0

    if not allow_web or max_queries <= 0:
        return all_rows, web_executed, web_cached

    # Spend-rank candidate lines so big-ticket lines get the capped web-query slots before small accessories!
    li_by_order: Dict[int, Dict[str, Any]] = {}
    for idx_i, li in enumerate(line_items or [], start=1):
        try:
            li_by_order[int(li.get("item_order") or idx_i)] = li
        except (TypeError, ValueError):
            continue

    def _spend_score(pl: Dict[str, Any]) -> float:
        if not isinstance(pl, dict):
            return -1.0
        try:
            lo_s = int(pl.get("item_order") or 1)
        except (TypeError, ValueError):
            lo_s = 1
        li_s = li_by_order.get(lo_s) or {}
        qty_s = max(1.0, float(_safe_float(li_s.get("quantity"), 1.0) or 1.0))
        unit_prior = _safe_float(li_s.get("unit_cost_ht"), None)
        if unit_prior is None or unit_prior <= 0:
            # Unpriced specialized items outrank cheap known accessories (e.g. 50 DH pens)
            unit_prior = 1000.0
        return qty_s * float(unit_prior)

    # Deduplicate identical queries within a run so multi-line tenders never burn slots on repeats
    executed_by_query: Dict[str, List[Dict[str, Any]]] = {}
    plan_lines = sorted(
        (pl for pl in (plan.get("lines") or []) if isinstance(pl, dict)),
        key=_spend_score,
        reverse=True,
    )
    for pl in plan_lines:
        if not isinstance(pl, dict):
            continue
        arch = str(pl.get("archetype") or "").upper()
        if arch not in ("SKU_HARDWARE", "SAAS_LICENSE"):
            continue
        query = str(pl.get("web_query") or "").strip()
        if len(query) < 4:
            continue
        try:
            lo = int(pl.get("item_order") or 1)
        except (TypeError, ValueError):
            lo = 1
        if lo in cached_lines:
            continue
        q_key = query.lower()
        if q_key in executed_by_query:
            # Reuse cloned evidence rows mapped to this line_order (0 extra web calls!)
            for ev in executed_by_query[q_key]:
                cloned = {**ev, "line_order": lo}
                all_rows.append(cloned)
            cached_lines.add(lo)
            web_cached += 1
            continue
        if web_executed >= max_queries:
            break

        try:
            res = await asyncio.wait_for(
                run_and_store_price_research(
                    session,
                    tenant_id=tenant_id,
                    portal_id=portal_id,
                    query_ref=query[:250],
                    line_order=lo,
                    model=search_model,
                    fallback_model=fallback_model,
                    created_by_email=created_by_email,
                    search_caller=search_caller,
                    fx_to_mad=fx_rates,
                    mode="saas" if arch == "SAAS_LICENSE" else "sku",
                ),
                timeout=30,
            )
            new_items = list(res.get("items") or [])
            executed_by_query[q_key] = new_items
            all_rows.extend(new_items)
            cached_lines.add(lo)
            web_executed += 1
        except Exception as exc:
            logger.warning("[CostGrounding] Web grounding skipped for #%s line %s (%s): %s", portal_id, lo, query, exc)

    return all_rows, web_executed, web_cached
