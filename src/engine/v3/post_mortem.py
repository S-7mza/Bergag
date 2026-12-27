"""Dedicated Post-Mortem Forensics & Costing Engine (Mostachar v3.0).

Replaces pre-bid Go/No-Go analysis on closed/awarded/cancelled/withdrawn tenders
with a deterministic economics & signal waterfall + structured forensics report:
  1. Audit our initial cost baseline reliability before drawing any conclusion.
  2. Compute deterministic 3-point margin sensitivity (-20%, base, +20% cost),
     strictly separating gross margin on selling price vs markup on cost (HT/TTC).
  3. Assemble winner profile, Annexe B comparable corridor, AO Art. 44 thresholds,
     and DCE/CPS deterministic signals.
  4. Never allege fraud, collusion, or partial delivery as fact without primary
     execution proof (PV de réception); frame strategic plays as hypotheses.
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Terminal outcome statuses that default directly to Post-Mortem Forensics.
# Note: "closed" / "cloture" WITHOUT an outcome or award is treated as `closed_pending_award`
# (defaulting to Pre-Bid simulation with explicit Art. 44 estimation corridor).
POST_MORTEM_STATUSES = frozenset({
    "attribue",
    "awarded",
    "infructueux",
    "annule",
    "cancelled",
    "canceled",
    "withdrawn",
    "retire",
})

CLOSED_PENDING_STATUSES = frozenset({
    "closed",
    "cloture",
})

NON_AWARD_STATUSES = frozenset({
    "infructueux",
    "annule",
    "cancelled",
    "canceled",
    "withdrawn",
    "retire",
})

POST_MORTEM_DISCLAIMER = (
    "Analyse post-mortem indicative basée sur les données publiques d'attribution. "
    "Les hypothèses de stratégie de prix ou de risque d'exécution ne constituent pas "
    "des faits prouvés sans preuve d'exécution (ex. PV de réception)."
)

_EQUIV_RE = re.compile(
    r"\b(?:ou\s+[ée]quivalent|similaire|[ée]quivalent\s+ou\s+sup[ée]rieur|type\s+[a-z0-9\-]+\s+ou)\b",
    re.IGNORECASE,
)
_STRICT_BRAND_RE = re.compile(
    r"\b(?:exclusivement\s+de\s+marque|sans\s+[ée]quivalent|marque\s+impos[ée]e|uniquement\s+d['’]origine)\b",
    re.IGNORECASE,
)

# Plain-French sanitizer: never leak internal debug codes, snake_case field names, or raw `key = value` to users
_PM_CODE_REPLACEMENTS: List[Tuple[str, str]] = [
    ("POSSIBLE_OUR_COST_INFLATED", "notre coût estimé dépasse le prix du marché"),
    ("COST_BASELINE_UNRELIABLE", "notre estimation initiale n'est pas encore fiable"),
    ("AGGRESSIVE_BELOW_P25", "un prix nettement sous les prix bas du marché"),
    ("NEW_ENTRANT_REFERENCE_PLAY", "une possible stratégie de prise de référence"),
    ("BUYER_INCUMBENT_ADVANTAGE", "un avantage lié à l'expérience avec cet acheteur"),
    ("HIGH_COMPETITION_CROWDING", "une forte concurrence"),
    ("SPEC_EQUIVALENT_LEVERAGE", "la possibilité de proposer un équivalent"),
    ("EXECUTION_RISK_HYPOTHESIS", "un risque de tension sur la marge"),
    ("TRIANGULATION_MISMATCH", "un écart important avec les prix habituels du marché"),
    ("CPS_WBS_ESTIMATE", "estimation par tâches du cahier des charges"),
    ("WEB_GROUNDED", "prix vérifiés sur le web"),
    ("USER_QUOTE", "vos devis"),
    ("REGEX_HEURISTIC", "estimation rapide"),
    ("EFFORT_WBS", "prestation sur mesure"),
    ("SAAS_LICENSE", "licences logicielles"),
    ("SKU_HARDWARE", "fourniture de matériel"),
    ("WORKS_SDP", "travaux"),
    ("freelance_local", "freelance / sous-traitance locale"),
    ("cms_reuse", "modèle ou kit réutilisé"),
    ("pme_internal", "équipe interne PME"),
    ("reference_play", "offre d'attaque (prise de référence)"),
    ("esn_custom", "sur-mesure complet"),
    ("tier1_csp", "distributeur officiel / partenaire"),
    ("local_stock_wholesale", "grossiste local"),
    ("public_retail", "prix public"),
]

_KEY_EQ_VAL_RE = re.compile(
    r"\b(?:Winner profile:\s*)?(?:is_new_entrant|is_incumbent|total_wins|buyer_wins|devis_received_count|awarded_amount_ht|awarded_amount_ttc|cost_reliability|evidence_tier)\s*=\s*[^\s,;)]+",
    re.IGNORECASE,
)
_DEVIS_COUNT_EQ_RE = re.compile(r"\bdevis_received_count\s*=\s*(\d+)", re.IGNORECASE)
_TOTAL_WINS_EQ_RE = re.compile(r"\btotal_wins\s*=\s*(\d+)", re.IGNORECASE)
_BUYER_WINS_EQ_RE = re.compile(r"\bbuyer_wins\s*=\s*(\d+)", re.IGNORECASE)
_IS_NEW_ENTRANT_RE = re.compile(r"\b(?:Winner profile:\s*)?is_new_entrant\s*=\s*true\b", re.IGNORECASE)
_STRAY_UPPER_CODE_RE = re.compile(r"\b[A-Z]{2,}(?:_[A-Z0-9]{2,})+\b")


def _humanize_pm_text(text: Any) -> str:
    """Strip internal enum/field codes so Post-Mortem narrative always reads in plain French."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _DEVIS_COUNT_EQ_RE.sub(r"\1 entreprises ont répondu", s)
    s = _TOTAL_WINS_EQ_RE.sub(r"\1 marché(s) remporté(s)", s)
    s = _BUYER_WINS_EQ_RE.sub(r"\1 marché(s) chez cet acheteur", s)
    s = _IS_NEW_ENTRANT_RE.sub("nouvel acteur sur le portail", s)
    for raw_tok, human_fr in _PM_CODE_REPLACEMENTS:
        s = re.sub(re.escape(raw_tok), human_fr, s, flags=re.IGNORECASE)
    s = _KEY_EQ_VAL_RE.sub("", s)
    s = re.sub(r"\b(?:le\s+signal|le\s+preset|preset)\s+(?=[a-zà-ü])", "", s, flags=re.IGNORECASE)
    # Remove any leftover SCREAMING_SNAKE codes except safe acronyms
    s = _STRAY_UPPER_CODE_RE.sub(lambda m: "" if m.group(0) not in ("HT_TTC",) else m.group(0), s)
    s = re.sub(r"\(\s*[,;·\-]?\s*\)", "", s)
    s = re.sub(r"\s*,\s*,\s*", ", ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ,;·")
    return s


def _norm_status(val: Optional[str]) -> str:
    if not val:
        return ""
    s = unicodedata.normalize("NFKD", str(val).strip().lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9_]+", "_", s).strip("_")


def is_closed_pending_award(
    tender: Any,
    outcome: Optional[Any] = None,
    awards_count: int = 0,
) -> bool:
    """Return True when deadline passed (`closed`/`cloture`) with no published outcome or award yet."""
    if awards_count > 0:
        return False
    t_status = _norm_status(getattr(tender, "status", None))
    if t_status not in CLOSED_PENDING_STATUSES:
        return False
    if outcome is not None:
        o_status = _norm_status(
            outcome.get("outcome_status") if isinstance(outcome, dict) else getattr(outcome, "outcome_status", None)
        )
        if o_status in POST_MORTEM_STATUSES:
            return False
        amt = (
            outcome.get("awarded_amount_ttc")
            if isinstance(outcome, dict)
            else getattr(outcome, "awarded_amount_ttc", None)
        )
        if amt is not None and float(amt) > 0:
            return False
    return True


def compute_ao_prebid_corridor(
    tender: Any,
    ao_detail: Optional[Any],
    *,
    outcome: Optional[Any] = None,
    awards_count: int = 0,
    dce_text: str = "",
) -> Optional[Dict[str, Any]]:
    """Deterministic Decree 2-22-431 Art. 44 estimation corridor & DB-vs-DCE conflict check for AO Pre-Bid.

    Never fabricates awarded price or winner fields when no award exists.
    """
    if ao_detail is None:
        return None
    est_raw = getattr(ao_detail, "estimation_mad", None)
    if est_raw is None:
        return None
    try:
        est_ttc = float(est_raw)
    except (TypeError, ValueError):
        return None
    if est_ttc <= 0:
        return None

    cat_blob = " ".join([
        str(getattr(tender, "main_category", None) or ""),
        str(getattr(tender, "prestation_type", None) or ""),
        str(getattr(tender, "title", None) or ""),
    ]).lower()
    is_travaux = bool(re.search(r"\btravaux\b", cat_blob))
    nature_label = "Travaux" if is_travaux else "Fournitures / Services"
    low_pct = -20.0 if is_travaux else -25.0
    high_pct = 20.0
    floor_ttc = round(est_ttc * (1.0 + low_pct / 100.0), 2)
    ceiling_ttc = round(est_ttc * (1.0 + high_pct / 100.0), 2)

    caution_raw = getattr(ao_detail, "caution_provisoire_mad", None)
    caution_mad: Optional[float] = None
    caution_pct: Optional[float] = None
    if caution_raw is not None:
        try:
            c_val = float(caution_raw)
            if c_val > 0:
                caution_mad = round(c_val, 2)
                caution_pct = round((c_val / est_ttc) * 100.0, 2)
        except (TypeError, ValueError):
            pass

    contract_form = str(getattr(ao_detail, "contract_form", None) or "").strip().lower()
    contract_note: Optional[str] = None
    if contract_form == "reconductible":
        contract_note = (
            "Marché reconductible : vérifier si l'estimation MO et les prix couvrent "
            "l'exercice initial annuel ou la durée totale reconductions comprises."
        )
    elif contract_form == "marche_cadre":
        contract_note = "Marché-cadre : vérifier les quantités minimales / maximales au BPDE avant de calibrer la marge."

    conflicts: List[str] = []
    regulation_regime = "decree_2_22_431"
    regulation_note: Optional[str] = None
    vis_db = bool(getattr(ao_detail, "visite_obligatoire", False))
    vis_date = getattr(ao_detail, "visite_date", None)
    if dce_text:
        m_sdl = re.search(
            r"r[èe]glement\s+des\s+march[ée]s\s+(?:de\s+(?:la\s+soci[ée]t[ée]\s+)?)?([^\n.;,]{4,60})",
            dce_text,
            re.IGNORECASE,
        )
        if m_sdl and not re.search(r"2[\-\s]?22[\-\s]?431|march[ée]s\s+publics\s*$", m_sdl.group(1), re.IGNORECASE):
            buyer_reg = " ".join(m_sdl.group(1).split()).strip()
            regulation_regime = "internal_sdl"
            regulation_note = (
                f"Règlement interne détecté ({buyer_reg}) : les seuils Décret 2-22-431 Art. 44 "
                f"({low_pct:.0f}% / +{high_pct:.0f}%) sont affichés à titre indicatif — vérifier le règlement interne."
            )
        if not vis_db and re.search(r"visite\s+des\s+lieux\s+obligatoire", dce_text, re.IGNORECASE):
            d_hint = f" (date portail : {vis_date})" if vis_date else ""
            conflicts.append(
                f"Contradiction fiche/DCE : visite_obligatoire=Non en base, mais le DCE mentionne "
                f"une « visite des lieux obligatoire »{d_hint} — risque d'élimination si attestation manquante."
            )
        if re.search(r"[ée]talonnage.{0,90}organisme\s+agr[ée][ée]", dce_text, re.IGNORECASE | re.DOTALL):
            conflicts.append("Étalonnage par organisme agréé exigé — prévoir certificat/coût de sous-traitance métrologique.")
        if re.search(r"tous\s+les\s+(?:six|6)\s+mois", dce_text, re.IGNORECASE):
            conflicts.append("Facturation semestrielle (tous les 6 mois) — impact BFR / trésorerie important à intégrer au prix.")
        if re.search(r"p[ée]nalit[ée].{0,160}\b\d[\d\s.,]*\s*(?:dhs?|mad|dirhams?)", dce_text, re.IGNORECASE | re.DOTALL):
            m_pen = re.search(r"p[ée]nalit[ée].{0,160}?(\d[\d\s.,]*\s*(?:dhs?|mad|dirhams?))", dce_text, re.IGNORECASE | re.DOTALL)
            if m_pen:
                conflicts.append(f"Pénalité forfaitaire de retard détectée : {' '.join(m_pen.group(1).split())}/jour (plafond usuel 10%).")
        if re.search(r"\b(\d+)\s*\(\s*[a-zà-ÿ]+\s*\)\s*ans?\s+d['’]exp[ée]rience|\b\d+\s*ans?\s+d['’]exp[ée]rience\s+minimum", dce_text, re.IGNORECASE):
            conflicts.append("Profils / années d'expérience minimale exigés dans le DCE — vérifier l'équipe avant chiffrage.")

    pending_award = is_closed_pending_award(tender, outcome, awards_count=awards_count)
    return {
        "estimation_mad_ttc": round(est_ttc, 2),
        "nature_label": nature_label,
        "low_threshold_pct": low_pct,
        "high_threshold_pct": high_pct,
        "art44_floor_ttc": floor_ttc,
        "art44_ceiling_ttc": ceiling_ttc,
        "caution_provisoire_mad": caution_mad,
        "caution_pct_of_estimation": caution_pct,
        "contract_form": contract_form or None,
        "contract_note": contract_note,
        "regulation_regime": regulation_regime,
        "regulation_note": regulation_note,
        "attribution_mode": getattr(ao_detail, "attribution_mode", None) or "Mieux-disante (Art. 43–44)",
        "is_closed_pending_award": pending_award,
        "awarded_amount_ttc": None,
        "ao_art44_status": None,
        "conflicts": conflicts,
    }


def is_post_mortem_eligible(
    tender: Any,
    outcome: Optional[Any] = None,
    explicit_mode: Optional[str] = None,
    awards_count: int = 0,
) -> bool:
    """Return True when a tender should run Post-Mortem Forensics instead of Pre-Bid."""
    if explicit_mode:
        m = _norm_status(explicit_mode)
        if m == "post_mortem":
            return True
        if m in ("pre_bid", "prebid", "avant_vente"):
            return False

    if awards_count > 0:
        return True

    t_status = _norm_status(getattr(tender, "status", None))
    if t_status in POST_MORTEM_STATUSES:
        return True

    if outcome is not None:
        o_status = _norm_status(
            outcome.get("outcome_status") if isinstance(outcome, dict) else getattr(outcome, "outcome_status", None)
        )
        if o_status in POST_MORTEM_STATUSES:
            return True
        amt = (
            outcome.get("awarded_amount_ttc")
            if isinstance(outcome, dict)
            else getattr(outcome, "awarded_amount_ttc", None)
        )
        if amt is not None and float(amt) > 0:
            return True

    return False


def compute_post_mortem_content_hash(
    portal_id: int,
    outcome_status: str,
    winner_name: Optional[str],
    awarded_amount_ttc: Optional[float],
    our_total_cost_ht: Optional[float],
    dce_digest: str = "",
) -> str:
    """Isolated cache key for post-mortem runs so they never collide with pre-bid runs."""
    raw = "|".join([
        "post_mortem:v1",
        str(int(portal_id)),
        _norm_status(outcome_status),
        (winner_name or "").strip().upper()[:80],
        f"{float(awarded_amount_ttc):.2f}" if awarded_amount_ttc is not None else "none",
        f"{float(our_total_cost_ht):.2f}" if our_total_cost_ht is not None else "none",
        (dce_digest or "")[:32],
    ])
    return f"pm_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:28]}"


class MarginScenario(BaseModel):
    label: str
    cost_multiplier: float
    assumed_cost_ht: float
    implied_margin_dh: float
    implied_gross_margin_pct: Optional[float] = None  # (awarded_ht - cost_ht) / awarded_ht * 100
    implied_markup_pct: Optional[float] = None        # (awarded_ht - cost_ht) / cost_ht * 100
    band: str = "NORMAL"  # LOSS | THIN | NORMAL | COMFORTABLE


class DeterministicSignal(BaseModel):
    code: str
    severity: str = "info"  # high | medium | info
    label: str
    detail: str


class PostMortemContext(BaseModel):
    portal_id: int
    reference: Optional[str] = None
    title: str = ""
    source_type: str = "bdc"  # bdc | ao
    buyer_name: str = "Administration publique"
    buyer_id: Optional[str] = None
    category: Optional[str] = None
    published_at: Optional[str] = None
    deadline_at: Optional[str] = None
    execution_location: Optional[str] = None
    tva_rate: float = 20.0

    # Outcome
    outcome_status: str = "closed"
    winner_name: Optional[str] = None
    awarded_amount_ttc: Optional[float] = None
    awarded_amount_ht: Optional[float] = None
    devis_received_count: Optional[int] = None
    award_date: Optional[str] = None
    cancellation_reason: Optional[str] = None
    award_lots: List[Dict[str, Any]] = Field(default_factory=list)
    my_bid_ttc: Optional[float] = None

    # Our cost baseline (Annexe A / CostEstimator)
    our_base_cost_ht: Optional[float] = None
    our_logistics_ht: float = 0.0
    our_total_cost_ht: Optional[float] = None
    our_floor_ttc: Optional[float] = None
    our_recommended_bid_ttc: Optional[float] = None
    our_target_margin_pct: float = 25.0
    estimation_source: str = "none"  # user_override | ai_baseline | auto_catalog | needs_source | none
    is_priceable: bool = True
    has_unquantified_lots: bool = False
    unreliable_reason: Optional[str] = None
    line_items: List[Dict[str, Any]] = Field(default_factory=list)

    # AO specific
    ao_estimation_mad: Optional[float] = None  # TTC
    ao_nature: Optional[str] = None            # fournitures | services | travaux

    # Market comparables (Annexe B)
    comparable_count: int = 0
    comparable_p25_ttc: Optional[float] = None
    comparable_p50_ttc: Optional[float] = None
    comparable_p75_ttc: Optional[float] = None
    comparable_samples: List[Dict[str, Any]] = Field(default_factory=list)

    # Winner profile
    winner_total_wins: int = 0
    winner_median_ticket_ttc: Optional[float] = None
    winner_buyer_wins: int = 0
    buyer_total_awards: int = 0
    winner_buyer_win_share_pct: Optional[float] = None
    winner_is_incumbent: bool = False
    winner_is_new_entrant: bool = False
    winner_recent_awards: List[Dict[str, Any]] = Field(default_factory=list)

    # DCE / CPS deterministic signals
    cps_alerts: List[Dict[str, Any]] = Field(default_factory=list)
    has_equivalent_clause: bool = False
    has_strict_brand_clause: bool = False
    has_certification_gate: bool = False
    has_sample_or_visit: bool = False
    dce_excerpts: List[str] = Field(default_factory=list)

    # Linked procurement episode (relances / cancellations)
    episode_summary: Optional[Dict[str, Any]] = None

    # Unified Grounded Costing & WBS Summary (v3.1)
    grounded_cost: Optional[Dict[str, Any]] = None


class PostMortemEconomics(BaseModel):
    cost_reliability: str  # HIGH | MEDIUM | LOW_HEURISTIC | UNRELIABLE
    cost_reliability_reason: str
    evidence_tier: str = "NONE"  # USER_QUOTE | WEB_GROUNDED | CPS_WBS_ESTIMATE | COMPARABLE_IMPLIED | REGEX_HEURISTIC | NONE
    awarded_amount_ttc: Optional[float] = None
    awarded_amount_ht: Optional[float] = None
    tva_rate: float = 20.0
    our_total_cost_ht: Optional[float] = None
    our_floor_ttc: Optional[float] = None
    our_recommended_bid_ttc: Optional[float] = None
    gap_vs_our_cost_ht_dh: Optional[float] = None
    gap_vs_our_rec_ttc_pct: Optional[float] = None
    gap_vs_my_bid_ttc_pct: Optional[float] = None
    comparable_percentile_band: str = "NO_CORRIDOR"  # BELOW_P25 | P25_P50 | P50_P75 | ABOVE_P75 | NO_CORRIDOR
    comparable_percentile_band_label: str = "Corridor comparable insuffisant"
    ao_art44_status: Optional[str] = None            # ABNORMALLY_LOW | EXCESSIVE | WITHIN_BAND | None
    ao_gap_vs_estimation_pct: Optional[float] = None
    margin_sensitivity: List[MarginScenario] = Field(default_factory=list)
    signals: List[DeterministicSignal] = Field(default_factory=list)
    grounded_cost: Optional[Dict[str, Any]] = None


def _classify_margin_band(gross_margin_pct: Optional[float]) -> str:
    if gross_margin_pct is None:
        return "NORMAL"
    if gross_margin_pct < 0:
        return "LOSS"
    if gross_margin_pct < 8.0:
        return "THIN"
    if gross_margin_pct <= 25.0:
        return "NORMAL"
    return "COMFORTABLE"


def compute_post_mortem_economics(ctx: PostMortemContext) -> PostMortemEconomics:
    """Pure deterministic post-mortem math & 8-signal diagnostic waterfall."""
    tva = max(0.0, float(ctx.tva_rate if ctx.tva_rate is not None else 20.0))
    tva_mult = 1.0 + (tva / 100.0)

    awarded_ttc = float(ctx.awarded_amount_ttc) if (ctx.awarded_amount_ttc and ctx.awarded_amount_ttc > 0) else None
    awarded_ht = (
        float(ctx.awarded_amount_ht)
        if (ctx.awarded_amount_ht and ctx.awarded_amount_ht > 0)
        else (round(awarded_ttc / tva_mult, 2) if awarded_ttc is not None else None)
    )

    # Use grounded driver-based costs when provided (v3.1)
    gc = ctx.grounded_cost if isinstance(ctx.grounded_cost, dict) else None
    gc_tier = str(gc.get("overall_evidence_tier") or "NONE").upper() if gc else "NONE"
    gc_low = float(gc["total_low_cost_ht"]) if (gc and gc.get("total_low_cost_ht") and float(gc["total_low_cost_ht"]) > 0) else None
    gc_base = float(gc["total_base_cost_ht"]) if (gc and gc.get("total_base_cost_ht") and float(gc["total_base_cost_ht"]) > 0) else None
    gc_high = float(gc["total_high_cost_ht"]) if (gc and gc.get("total_high_cost_ht") and float(gc["total_high_cost_ht"]) > 0) else None
    gc_labels = tuple(gc.get("regime_labels") or ()) if gc else ()
    has_web_snippet_override = bool(
        gc and gc_base is not None and gc_tier == "COMPARABLE_IMPLIED"
        and any(ln.get("web_sources") for ln in (gc.get("lines") or []))
    )
    has_grounded_override = bool(
        gc and gc_base is not None and gc_tier in ("USER_QUOTE", "WEB_GROUNDED", "CPS_WBS_ESTIMATE")
    ) or has_web_snippet_override

    our_cost_ht = (
        gc_base
        if has_grounded_override
        else (float(ctx.our_total_cost_ht) if (ctx.our_total_cost_ht and ctx.our_total_cost_ht > 0) else None)
    )
    our_floor_ttc = (
        round(our_cost_ht * tva_mult, 2)
        if (has_grounded_override and our_cost_ht is not None)
        else (
            float(ctx.our_floor_ttc)
            if (ctx.our_floor_ttc and ctx.our_floor_ttc > 0)
            else (round(our_cost_ht * tva_mult, 2) if our_cost_ht is not None else None)
        )
    )
    our_rec_ttc = (
        round(our_floor_ttc * (1.0 + float(ctx.our_target_margin_pct or 25.0) / 100.0), 2)
        if (has_grounded_override and our_floor_ttc is not None)
        else (
            float(ctx.our_recommended_bid_ttc)
            if (ctx.our_recommended_bid_ttc and ctx.our_recommended_bid_ttc > 0)
            else None
        )
    )

    signals: List[DeterministicSignal] = []

    # 1. Audit cost baseline reliability FIRST
    is_user_override = (ctx.estimation_source == "user_override") or (gc_tier == "USER_QUOTE")
    needs_source_lines = sum(1 for ln in ctx.line_items if ln.get("needs_source"))
    all_lines_needs_source = bool(ctx.line_items) and needs_source_lines == len(ctx.line_items)
    raw_markup_pct: Optional[float] = None
    if awarded_ht is not None and our_cost_ht is not None and our_cost_ht > 0:
        raw_markup_pct = ((awarded_ht - our_cost_ht) / our_cost_ht) * 100.0
    is_absurd_ratio = (
        raw_markup_pct is not None
        and not is_user_override
        and not has_grounded_override
        and (raw_markup_pct > 300.0 or raw_markup_pct < -90.0)
    )

    if has_grounded_override:
        evidence_tier = gc_tier
        if gc_tier == "USER_QUOTE":
            cost_reliability = "HIGH"
            cost_reason = "Coût basé sur devis fournisseur / saisie manuelle (base fiable)."
        elif gc_tier == "WEB_GROUNDED":
            cost_reliability = "MEDIUM"
            cost_reason = "Coût sourcé via recherche web vérifiée (normalisé MAD HT) + coûts indirects Maroc."
        elif gc_tier == "COMPARABLE_IMPLIED":
            cost_reliability = "LOW_HEURISTIC"
            cost_reason = "Coût basé sur des extraits web (sans lien direct vérifié) — à confirmer par un devis fournisseur."
        else:
            cost_reliability = "MEDIUM"
            cost_reason = "Coût estimé par décomposition des tâches du cahier des charges (grille PME Maroc) + frais indirects."
    elif (
        not ctx.is_priceable
        or ctx.has_unquantified_lots
        or our_cost_ht is None
        or ctx.estimation_source in ("needs_source", "none")
        or (all_lines_needs_source and not is_user_override)
        or is_absurd_ratio
    ):
        evidence_tier = "NONE"
        cost_reliability = "UNRELIABLE"
        if is_absurd_ratio and raw_markup_pct is not None:
            cost_reason = (
                f"Ratio prix attribué / coût estimé aberrant ({raw_markup_pct:+.1f}% sur coût) — "
                "notre coût automatique n'est pas fiable sans devis fournisseur."
            )
        elif ctx.unreliable_reason:
            cost_reason = ctx.unreliable_reason
        elif ctx.has_unquantified_lots:
            cost_reason = "Lots non quantifiés dans l'avis — BPDE / CPS requis pour chiffrer."
        else:
            cost_reason = "Coût de revient non sourcé (À sourcer) — aucun chiffrage fiable disponible."
        signals.append(DeterministicSignal(
            code="COST_BASELINE_UNRELIABLE",
            severity="high",
            label="Coût de référence non fiable",
            detail=cost_reason,
        ))
    elif is_user_override:
        evidence_tier = "USER_QUOTE"
        cost_reliability = "HIGH"
        cost_reason = "Coût de revient saisi / sourcé par votre équipe (base fiable)."
    elif needs_source_lines > 0:
        evidence_tier = "REGEX_HEURISTIC"
        cost_reliability = "LOW_HEURISTIC"
        cost_reason = (
            f"Estimation heuristique brute et mixte ({needs_source_lines}/{len(ctx.line_items)} poste(s) à sourcer) — "
            "non sourcée, ne permet pas de conclure sur la viabilité réelle du marché."
        )
    else:
        evidence_tier = "REGEX_HEURISTIC"
        cost_reliability = "LOW_HEURISTIC"
        cost_reason = (
            f"Estimation heuristique brute ({ctx.estimation_source}) — non sourcée via devis, web ou WBS CPS. "
            "Sensibilité -20% / +20% purement indicative."
        )

    # 2. Comparable corridor position (Annexe B) — plain business French
    comp_band = "NO_CORRIDOR"
    comp_band_label = "Pas assez de marchés comparables pour se situer"
    if awarded_ttc is not None and ctx.comparable_count >= 3 and ctx.comparable_p25_ttc and ctx.comparable_p75_ttc:
        if awarded_ttc < ctx.comparable_p25_ttc:
            comp_band = "BELOW_P25"
            comp_band_label = f"un prix bas (sous {ctx.comparable_p25_ttc:,.0f} DH TTC)"
        elif ctx.comparable_p50_ttc and awarded_ttc < ctx.comparable_p50_ttc:
            comp_band = "P25_P50"
            comp_band_label = f"dans la moitié basse du marché (entre {ctx.comparable_p25_ttc:,.0f} et {ctx.comparable_p50_ttc:,.0f} DH TTC)"
        elif awarded_ttc <= ctx.comparable_p75_ttc:
            comp_band = "P50_P75"
            p50_txt = f"{ctx.comparable_p50_ttc:,.0f}" if ctx.comparable_p50_ttc else "—"
            comp_band_label = f"dans la moitié haute des prix habituels (entre {p50_txt} et {ctx.comparable_p75_ttc:,.0f} DH TTC)"
        else:
            comp_band = "ABOVE_P75"
            comp_band_label = f"au-dessus des prix habituels (plus de {ctx.comparable_p75_ttc:,.0f} DH TTC)"

    # 3. AO Art. 44 check (Decree 2-22-431)
    ao_art44_status: Optional[str] = None
    ao_gap_vs_est: Optional[float] = None
    if (
        ctx.source_type.lower() == "ao"
        and awarded_ttc is not None
        and ctx.ao_estimation_mad is not None
        and ctx.ao_estimation_mad > 0
    ):
        est_mad = float(ctx.ao_estimation_mad)
        ao_gap_vs_est = round(((awarded_ttc - est_mad) / est_mad) * 100.0, 1)
        low_thresh = -20.0 if _norm_status(ctx.ao_nature) == "travaux" else -25.0
        if ao_gap_vs_est < low_thresh:
            ao_art44_status = "ABNORMALLY_LOW"
            signals.append(DeterministicSignal(
                code="AO_BELOW_ART44_THRESHOLD",
                severity="high",
                label=f"Sous seuil Art. 44 ({ao_gap_vs_est:+.1f}%)",
                detail=(
                    f"Prix attribué ({awarded_ttc:,.0f} DH TTC) inférieur de {abs(ao_gap_vs_est):.1f}% "
                    f"à l'estimation ({est_mad:,.0f} DH TTC), sous le seuil d'offre anormalement basse ({low_thresh:.0f}%)."
                ),
            ))
        elif ao_gap_vs_est > 20.0:
            ao_art44_status = "EXCESSIVE"
            signals.append(DeterministicSignal(
                code="AO_ABOVE_ART44_EXCESSIVE",
                severity="medium",
                label=f"Au-dessus +20% estimation ({ao_gap_vs_est:+.1f}%)",
                detail=(
                    f"Prix attribué ({awarded_ttc:,.0f} DH TTC) supérieur de {ao_gap_vs_est:.1f}% "
                    f"à l'estimation ({est_mad:,.0f} DH TTC)."
                ),
            ))
        else:
            ao_art44_status = "WITHIN_BAND"

    # 4. Deterministic 3-point margin sensitivity (-20%, base, +20% cost)
    sensitivity: List[MarginScenario] = []
    gap_vs_our_cost_ht_dh: Optional[float] = None
    gap_vs_our_rec_ttc_pct: Optional[float] = None
    gap_vs_my_bid_ttc_pct: Optional[float] = None

    if awarded_ttc is not None and our_rec_ttc is not None and our_rec_ttc > 0 and cost_reliability != "UNRELIABLE":
        gap_vs_our_rec_ttc_pct = round(((awarded_ttc - our_rec_ttc) / our_rec_ttc) * 100.0, 1)
    if awarded_ttc is not None and ctx.my_bid_ttc and ctx.my_bid_ttc > 0:
        gap_vs_my_bid_ttc_pct = round(((awarded_ttc - float(ctx.my_bid_ttc)) / float(ctx.my_bid_ttc)) * 100.0, 1)

    if cost_reliability != "UNRELIABLE" and awarded_ht is not None and our_cost_ht is not None and our_cost_ht > 0:
        gap_vs_our_cost_ht_dh = round(awarded_ht - our_cost_ht, 2)
        if has_grounded_override and gc_low is not None and gc_base is not None and gc_high is not None:
            l_low = gc_labels[0] if len(gc_labels) >= 3 else "Régime optimisé"
            l_base = gc_labels[1] if len(gc_labels) >= 3 else "Régime réaliste"
            l_high = gc_labels[2] if len(gc_labels) >= 3 else "Régime conservateur"
            triplets = (
                (l_low, round(gc_low / gc_base, 2), round(gc_low, 2)),
                (l_base, 1.0, round(gc_base, 2)),
                (l_high, round(gc_high / gc_base, 2), round(gc_high, 2)),
            )
        else:
            triplets = (
                ("Coût -20% (Tier-1 / Stock)", 0.8, round(our_cost_ht * 0.8, 2)),
                ("Coût Base (Notre chiffrage)", 1.0, round(our_cost_ht, 2)),
                ("Coût +20% (Conservateur)", 1.2, round(our_cost_ht * 1.2, 2)),
            )
        for label, mult, assumed_cost in triplets:
            margin_dh = round(awarded_ht - assumed_cost, 2)
            gross_margin_pct = round((margin_dh / awarded_ht) * 100.0, 1) if awarded_ht > 0 else None
            markup_pct = round((margin_dh / assumed_cost) * 100.0, 1) if assumed_cost > 0 else None
            sensitivity.append(MarginScenario(
                label=label,
                cost_multiplier=mult,
                assumed_cost_ht=assumed_cost,
                implied_margin_dh=margin_dh,
                implied_gross_margin_pct=gross_margin_pct,
                implied_markup_pct=markup_pct,
                band=_classify_margin_band(gross_margin_pct),
            ))

    base_gross_margin_pct = sensitivity[1].implied_gross_margin_pct if len(sensitivity) >= 2 else None
    low_cost_gross_margin_pct = sensitivity[0].implied_gross_margin_pct if len(sensitivity) >= 1 else None

    # 5. Waterfall signals (strictly grounded in observable data)
    # Signal 2: POSSIBLE_OUR_COST_INFLATED
    if (
        cost_reliability != "UNRELIABLE"
        and awarded_ttc is not None
        and our_floor_ttc is not None
        and (
            (base_gross_margin_pct is not None and base_gross_margin_pct < 0 and comp_band in ("P25_P50", "P50_P75", "ABOVE_P75"))
            or (ctx.comparable_p75_ttc and ctx.comparable_count >= 3 and our_floor_ttc > ctx.comparable_p75_ttc)
        )
    ):
        signals.append(DeterministicSignal(
            code="POSSIBLE_OUR_COST_INFLATED",
            severity="high",
            label="Notre coût probablement surévalué",
            detail=(
                f"Notre plancher ({our_floor_ttc:,.0f} DH TTC) dépasse le prix attribué ({awarded_ttc:,.0f} DH TTC) "
                "alors que ce dernier reste dans le corridor de marché (Annexe B) — vérifier nos coûts unitaires en priorité."
            ),
        ))

    # Signal 3: AGGRESSIVE_BELOW_P25
    is_below_p25 = comp_band == "BELOW_P25"
    if is_below_p25 and awarded_ttc is not None and ctx.comparable_p25_ttc:
        pct_below = round(((ctx.comparable_p25_ttc - awarded_ttc) / ctx.comparable_p25_ttc) * 100.0, 1)
        signals.append(DeterministicSignal(
            code="AGGRESSIVE_BELOW_P25",
            severity="high",
            label=f"Prix agressif (-{pct_below:.0f}% sous P25)",
            detail=(
                f"Prix attribué ({awarded_ttc:,.0f} DH TTC) inférieur au 25e percentile des {ctx.comparable_count} "
                f"marchés comparables (P25 = {ctx.comparable_p25_ttc:,.0f} DH TTC)."
            ),
        ))

    # Signal 4: NEW_ENTRANT_REFERENCE_PLAY
    if (
        ctx.winner_name
        and ctx.winner_total_wins <= 3
        and (is_below_p25 or (base_gross_margin_pct is not None and base_gross_margin_pct < 8.0))
    ):
        signals.append(DeterministicSignal(
            code="NEW_ENTRANT_REFERENCE_PLAY",
            severity="medium",
            label="Hypothèse : prise de référence (nouvel entrant)",
            detail=(
                f"{ctx.winner_name} compte seulement {ctx.winner_total_wins} attribution(s) recensée(s) et "
                "remporte ce marché à un niveau tarifaire agressif — stratégie possible d'acquisition d'attestation de référence."
            ),
        ))

    # Signal 5: BUYER_INCUMBENT_ADVANTAGE
    if ctx.winner_name and (
        ctx.winner_buyer_wins >= 2
        or (ctx.buyer_total_awards >= 3 and (ctx.winner_buyer_win_share_pct or 0.0) >= 25.0)
    ):
        share_txt = (
            f" ({ctx.winner_buyer_win_share_pct:.0f}% des attributions analysées)"
            if ctx.winner_buyer_win_share_pct is not None
            else ""
        )
        signals.append(DeterministicSignal(
            code="BUYER_INCUMBENT_ADVANTAGE",
            severity="medium",
            label="Titulaire récurrent chez l'acheteur",
            detail=(
                f"{ctx.winner_name} totalise {ctx.winner_buyer_wins} attribution(s) chez {ctx.buyer_name}{share_txt} — "
                "avantage possible de connaissance du site, de coûts d'approche amortis ou de stock dédié."
            ),
        ))

    # Signal 6: HIGH_COMPETITION_CROWDING
    if ctx.devis_received_count is not None and ctx.devis_received_count >= 8:
        signals.append(DeterministicSignal(
            code="HIGH_COMPETITION_CROWDING",
            severity="medium",
            label=f"Forte concurrence ({ctx.devis_received_count} devis)",
            detail=(
                f"{ctx.devis_received_count} devis reçus : pression concurrentielle élevée favorisant une compression des marges "
                "sur les critères prix (moins-disant BDC)."
            ),
        ))

    # Signal 7: SPEC_EQUIVALENT_LEVERAGE
    if ctx.has_equivalent_clause and not ctx.has_strict_brand_clause:
        signals.append(DeterministicSignal(
            code="SPEC_EQUIVALENT_LEVERAGE",
            severity="info",
            label="Levier « ou équivalent » détecté",
            detail=(
                "Le dossier autorise des produits/solutions équivalents : un soumissionnaire peut sourcer "
                "une gamme alternative conforme à coût inférieur."
            ),
        ))

    # Signal 8: EXECUTION_RISK_HYPOTHESIS
    if (
        (low_cost_gross_margin_pct is not None and low_cost_gross_margin_pct < 0)
        or ao_art44_status == "ABNORMALLY_LOW"
    ):
        signals.append(DeterministicSignal(
            code="EXECUTION_RISK_HYPOTHESIS",
            severity="high",
            label="Risque de marge / exécution (hypothèse)",
            detail=(
                "Même avec un coût inférieur de 20% à notre base, le prix attribué reste sous le seuil de rentabilité "
                "(ou sous le seuil Art. 44). Hypothèse de tension sur l'exécution ou le périmètre — non prouvée sans PV de réception."
            ),
        ))

    # Signal 9: TRIANGULATION_MISMATCH (bottom-up vs Annexe B P25-P75 > 35%)
    if gc and gc.get("triangulation_status") in ("DIVERGENT_LOW", "DIVERGENT_HIGH") and gc.get("triangulation_note"):
        signals.append(DeterministicSignal(
            code="TRIANGULATION_MISMATCH",
            severity="medium",
            label="Écart triangulation Annexe B",
            detail=str(gc["triangulation_note"]),
        ))

    # Populate deterministic preset_fits & break_even solver when grounded_cost + awarded_ht exist
    gc_enriched = dict(gc) if gc else None
    if gc_enriched and awarded_ht is not None and awarded_ht > 0 and gc_enriched.get("lines"):
        from src.engine.v3.cost_grounding import compute_scenario_fit_and_breakeven

        fit_res = compute_scenario_fit_and_breakeven(
            gc_enriched,
            awarded_amount_ht=awarded_ht,
            target_margin_pct=20.0,
            source_type=ctx.source_type,
        )
        gc_enriched["preset_fits"] = fit_res["preset_fits"]
        gc_enriched["break_even"] = fit_res["break_even"]

    return PostMortemEconomics(
        cost_reliability=cost_reliability,
        cost_reliability_reason=cost_reason,
        evidence_tier=evidence_tier,
        awarded_amount_ttc=awarded_ttc,
        awarded_amount_ht=awarded_ht,
        tva_rate=tva,
        our_total_cost_ht=our_cost_ht,
        our_floor_ttc=our_floor_ttc,
        our_recommended_bid_ttc=our_rec_ttc,
        gap_vs_our_cost_ht_dh=gap_vs_our_cost_ht_dh,
        gap_vs_our_rec_ttc_pct=gap_vs_our_rec_ttc_pct,
        gap_vs_my_bid_ttc_pct=gap_vs_my_bid_ttc_pct,
        comparable_percentile_band=comp_band,
        comparable_percentile_band_label=comp_band_label,
        ao_art44_status=ao_art44_status,
        ao_gap_vs_estimation_pct=ao_gap_vs_est,
        margin_sensitivity=sensitivity,
        signals=signals,
        grounded_cost=gc_enriched,
    )


def _compute_percentiles(values: List[float]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    clean = sorted(v for v in values if v and v > 0)
    if len(clean) < 3:
        return (None, clean[len(clean) // 2] if clean else None, None)

    def _pct(p: float) -> float:
        idx = (len(clean) - 1) * p
        lo = int(idx)
        hi = min(lo + 1, len(clean) - 1)
        frac = idx - lo
        return round(clean[lo] + (clean[hi] - clean[lo]) * frac, 2)

    return (_pct(0.25), _pct(0.50), _pct(0.75))


async def build_post_mortem_context_from_db(
    session: AsyncSession,
    tender: Any,
    *,
    ao_detail: Optional[Any] = None,
    buyer_name: str = "Administration publique",
    dce_bundle: Optional[Dict[str, Any]] = None,
    similarity_data: Optional[Dict[str, Any]] = None,
    episode_data: Optional[Dict[str, Any]] = None,
    pricing_override: Optional[Dict[str, Any]] = None,
    target_margin_pct: float = 25.0,
) -> PostMortemContext:
    """Assemble PostMortemContext from PostgreSQL tables + CostEstimator + CPS signals."""
    from src.engine.cost_estimator import CostEstimator
    from src.engine.cps_extractor import CPSDeterministicExtractor
    from src.models.tender import Award, TenderOutcome

    portal_id = int(getattr(tender, "portal_id", 0))
    source_type = (getattr(tender, "source_type", None) or "bdc").lower()

    # 1. Load TenderOutcome
    outcome_row = (
        await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id == portal_id))
    ).scalar_one_or_none()

    outcome_status = _norm_status(
        (getattr(outcome_row, "outcome_status", None) if outcome_row else None)
        or getattr(tender, "status", None)
        or "closed"
    )
    winner_name = getattr(outcome_row, "winner_name", None) if outcome_row else None
    awarded_ttc = (
        float(outcome_row.awarded_amount_ttc)
        if outcome_row and outcome_row.awarded_amount_ttc is not None
        else None
    )
    devis_count = getattr(outcome_row, "devis_count", None) if outcome_row else None
    award_date = str(outcome_row.awarded_at)[:10] if outcome_row and outcome_row.awarded_at else None
    cancellation_reason = getattr(outcome_row, "cancellation_reason", None) if outcome_row else None
    my_bid_ttc = (
        float(outcome_row.bid_amount_mad)
        if outcome_row and getattr(outcome_row, "bid_amount_mad", None) is not None
        else None
    )

    # Fallback to Award table by compound_ref_key or tender_id if outcome fields missing
    if not winner_name or awarded_ttc is None or devis_count is None:
        aw = None
        if outcome_row and getattr(outcome_row, "award_id", None):
            aw = (
                await session.execute(select(Award).where(Award.id == outcome_row.award_id))
            ).scalar_one_or_none()
        if aw is None and getattr(tender, "compound_ref_key", None):
            aw = (
                await session.execute(
                    select(Award)
                    .where(Award.compound_ref_key == tender.compound_ref_key)
                    .order_by(desc(Award.published_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
        if aw is None:
            aw = (
                await session.execute(
                    select(Award)
                    .where(Award.tender_id == portal_id)
                    .order_by(desc(Award.published_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
        if aw is not None:
            winner_name = winner_name or getattr(aw, "winner_name", None)
            if awarded_ttc is None and getattr(aw, "amount_ttc", None) is not None:
                awarded_ttc = float(aw.amount_ttc)
            if devis_count is None and getattr(aw, "devis_received_count", None) is not None:
                devis_count = int(aw.devis_received_count)
            if not award_date and getattr(aw, "published_at", None):
                award_date = str(aw.published_at)[:10]
            if outcome_status in ("open", "active", "closed") and getattr(aw, "status", None):
                outcome_status = _norm_status(aw.status)

    # 2. CostEstimator baseline (Annexe A)
    line_items_orm = list(getattr(tender, "line_items", None) or [])
    est = CostEstimator.estimate_tender(
        portal_id=portal_id,
        source_type=source_type,
        title=str(getattr(tender, "title", None) or ""),
        line_items=line_items_orm,
        saved_override=pricing_override,
    )
    tva_rate = float(est.get("tva_rate") if est.get("tva_rate") is not None else 20.0)
    our_base_ht = est.get("base_cost_ht") or est.get("cost_mid_ht")
    our_logistics_ht = float(est.get("logistics_cost_mad") or 0.0)
    our_total_cost_ht = (
        round(float(our_base_ht) + our_logistics_ht, 2)
        if our_base_ht is not None and float(our_base_ht) > 0
        else None
    )
    our_floor_ttc = (
        round(our_total_cost_ht * (1.0 + tva_rate / 100.0), 2)
        if our_total_cost_ht is not None
        else None
    )
    our_rec_ttc = (
        float(est.get("recommended_bid_ttc"))
        if est.get("recommended_bid_ttc")
        else (
            round(our_floor_ttc * (1.0 + float(target_margin_pct) / 100.0), 2)
            if our_floor_ttc is not None
            else None
        )
    )
    raw_est_lines = est.get("line_estimates") or est.get("lines") or []
    orm_specs_by_order = {
        int(getattr(it, "item_order", None) or i): str(
            getattr(it, "technical_specs", None) or getattr(it, "description", None) or ""
        ).strip()[:240]
        for i, it in enumerate(line_items_orm, start=1)
    }
    compact_lines = [
        {
            "item_order": int(ln.get("item_order") or ln.get("key") or i),
            "designation": str(ln.get("designation") or "")[:240],
            "technical_specs": str(ln.get("technical_specs") or orm_specs_by_order.get(int(ln.get("item_order") or ln.get("key") or i), "")).strip()[:240] or None,
            "quantity": float(ln["quantity"]) if ln.get("quantity") is not None else 1.0,
            "unit": ln.get("unit"),
            "unit_cost_ht": float(ln["unit_cost_ht"]) if ln.get("unit_cost_ht") is not None else None,
            "needs_source": bool(ln.get("needs_source") or str(ln.get("price_status") or "").lower() == "needs_source"),
        }
        for i, ln in enumerate(raw_est_lines[:25], start=1)
        if isinstance(ln, dict)
    ]
    if not compact_lines and line_items_orm:
        compact_lines = [
            {
                "item_order": int(getattr(it, "item_order", None) or i),
                "designation": str(getattr(it, "designation", None) or "")[:240],
                "technical_specs": orm_specs_by_order.get(int(getattr(it, "item_order", None) or i)) or None,
                "quantity": float(getattr(it, "quantity", 1) or 1),
                "unit": getattr(it, "unit", None),
                "unit_cost_ht": None,
                "needs_source": True,
            }
            for i, it in enumerate(line_items_orm[:25], start=1)
        ]

    # 3. Comparable corridor from similarity_data (Annexe B)
    raw_sim = list((similarity_data or {}).get("similar_awards") or [])
    comp_amounts: List[float] = []
    comp_samples: List[Dict[str, Any]] = []
    for a in raw_sim:
        amt = a.get("amount_ttc") or a.get("amount") or a.get("award_amount_mad")
        try:
            amt_f = float(amt) if amt is not None else 0.0
        except (TypeError, ValueError):
            amt_f = 0.0
        if amt_f > 0:
            comp_amounts.append(amt_f)
            if len(comp_samples) < 5:
                comp_samples.append({
                    "reference": a.get("reference") or a.get("portal_id"),
                    "winner_name": a.get("winner_name") or a.get("winner") or a.get("awardee"),
                    "amount_ttc": round(amt_f, 2),
                    "devis_count": a.get("devis_received_count") or a.get("devis_count"),
                    "same_buyer": bool(a.get("same_buyer")),
                })
    p25, p50, p75 = _compute_percentiles(comp_amounts)

    # 4. Winner profile (lightweight indexed SQL on awards)
    winner_total_wins = 0
    winner_median_ticket: Optional[float] = None
    winner_buyer_wins = 0
    buyer_total_awards = 0
    winner_buyer_share: Optional[float] = None
    winner_recent: List[Dict[str, Any]] = []

    buyer_id = getattr(tender, "buyer_id", None)
    clean_buyer_upper = (buyer_name or "").strip().upper()
    if clean_buyer_upper and clean_buyer_upper != "ADMINISTRATION PUBLIQUE":
        try:
            buyer_total_awards = int(
                (
                    await session.execute(
                        select(func.count(Award.id)).where(
                            func.upper(Award.buyer_name_raw) == clean_buyer_upper,
                            func.lower(Award.status).like("attribu%"),
                        )
                    )
                ).scalar_one()
                or 0
            )
        except Exception:
            buyer_total_awards = 0

    if winner_name and winner_name.strip():
        clean_winner = winner_name.strip()
        try:
            w_rows = (
                await session.execute(
                    select(
                        Award.reference,
                        Award.amount_ttc,
                        Award.published_at,
                        Award.buyer_name_raw,
                        Award.title_raw,
                    )
                    .where(
                        func.upper(Award.winner_name) == clean_winner.upper(),
                        func.lower(Award.status).like("attribu%"),
                    )
                    .order_by(desc(Award.published_at))
                    .limit(100)
                )
            ).all()
            winner_total_wins = len(w_rows)
            w_amounts = [float(r.amount_ttc) for r in w_rows if r.amount_ttc is not None and float(r.amount_ttc) > 0]
            if w_amounts:
                _, winner_median_ticket, _ = _compute_percentiles(w_amounts)
            if clean_buyer_upper and clean_buyer_upper != "ADMINISTRATION PUBLIQUE":
                winner_buyer_wins = sum(
                    1 for r in w_rows if (r.buyer_name_raw or "").strip().upper() == clean_buyer_upper
                )
                if buyer_total_awards > 0:
                    winner_buyer_share = round((winner_buyer_wins / buyer_total_awards) * 100.0, 1)
            for r in w_rows[:5]:
                winner_recent.append({
                    "reference": r.reference,
                    "title": str(r.title_raw or "")[:120],
                    "amount_ttc": float(r.amount_ttc) if r.amount_ttc is not None else None,
                    "award_date": str(r.published_at)[:10] if r.published_at else None,
                    "same_buyer": bool(
                        clean_buyer_upper
                        and (r.buyer_name_raw or "").strip().upper() == clean_buyer_upper
                    ),
                })
        except Exception as exc:
            logger.debug("Winner profile query skipped for %s: %s", clean_winner, exc)

    # 5. DCE / CPS deterministic signals
    files_inc = list((dce_bundle or {}).get("files_included") or [])
    dce_text_all = "\n".join(str(f.get("text") or "") for f in files_inc)
    line_text_all = "\n".join(str(getattr(it, "designation", None) or "") for it in line_items_orm)
    combined_text = f"{getattr(tender, 'title', '')}\n{line_text_all}\n{dce_text_all}"

    cps_alerts: List[Dict[str, Any]] = []
    has_cert = False
    has_sample = False
    if combined_text.strip():
        try:
            cps_ext = CPSDeterministicExtractor.extract(combined_text)
            cps_alerts = list(cps_ext.get("blocking_alerts") or [])[:8]
            has_cert = bool(cps_ext.get("required_docs") or cps_ext.get("qualifications"))
            has_sample = bool(cps_ext.get("samples_required") or cps_ext.get("site_visit"))
        except Exception:
            cps_alerts = []

    from src.engine.v3.cost_grounding import select_high_signal_dce_excerpts

    dce_excerpts = select_high_signal_dce_excerpts(dce_bundle, max_excerpts=8, snippet_chars=900)

    ao_est = (
        float(ao_detail.estimation_mad)
        if ao_detail is not None and getattr(ao_detail, "estimation_mad", None) is not None
        else None
    )
    ao_nature = getattr(tender, "category", None) or (getattr(ao_detail, "nature", None) if ao_detail else None)

    return PostMortemContext(
        portal_id=portal_id,
        reference=getattr(tender, "reference", None),
        title=str(getattr(tender, "title", None) or ""),
        source_type=source_type,
        buyer_name=buyer_name,
        buyer_id=str(buyer_id) if buyer_id is not None else None,
        category=getattr(tender, "category", None),
        published_at=str(getattr(tender, "published_at", None) or "")[:10] or None,
        deadline_at=str(getattr(tender, "deadline_at", None) or "")[:16] or None,
        execution_location=getattr(tender, "execution_location", None),
        tva_rate=tva_rate,
        outcome_status=outcome_status,
        winner_name=winner_name,
        awarded_amount_ttc=awarded_ttc,
        awarded_amount_ht=round(awarded_ttc / (1.0 + tva_rate / 100.0), 2) if awarded_ttc else None,
        devis_received_count=devis_count,
        award_date=award_date,
        cancellation_reason=cancellation_reason,
        my_bid_ttc=my_bid_ttc,
        our_base_cost_ht=float(our_base_ht) if our_base_ht is not None else None,
        our_logistics_ht=our_logistics_ht,
        our_total_cost_ht=our_total_cost_ht,
        our_floor_ttc=our_floor_ttc,
        our_recommended_bid_ttc=our_rec_ttc,
        our_target_margin_pct=float(target_margin_pct),
        estimation_source=str(est.get("estimation_source") or "none"),
        is_priceable=bool(est.get("is_priceable", True)),
        has_unquantified_lots=bool(est.get("has_unquantified_ao_lots", False)),
        unreliable_reason=est.get("unreliable_reason"),
        line_items=compact_lines,
        ao_estimation_mad=ao_est,
        ao_nature=str(ao_nature) if ao_nature else None,
        comparable_count=len(comp_amounts),
        comparable_p25_ttc=p25,
        comparable_p50_ttc=p50,
        comparable_p75_ttc=p75,
        comparable_samples=comp_samples,
        winner_total_wins=winner_total_wins,
        winner_median_ticket_ttc=winner_median_ticket,
        winner_buyer_wins=winner_buyer_wins,
        buyer_total_awards=buyer_total_awards,
        winner_buyer_win_share_pct=winner_buyer_share,
        winner_is_incumbent=bool(winner_buyer_wins >= 2 or (buyer_total_awards >= 3 and (winner_buyer_share or 0.0) >= 25.0)),
        winner_is_new_entrant=bool(winner_name and winner_total_wins <= 3),
        winner_recent_awards=winner_recent,
        cps_alerts=cps_alerts,
        has_equivalent_clause=bool(_EQUIV_RE.search(combined_text)),
        has_strict_brand_clause=bool(_STRICT_BRAND_RE.search(combined_text)),
        has_certification_gate=has_cert,
        has_sample_or_visit=has_sample,
        dce_excerpts=dce_excerpts,
        episode_summary=(episode_data or {}).get("summary") if isinstance(episode_data, dict) else None,
    )


def assemble_post_mortem_report(
    *,
    ctx: PostMortemContext,
    econ: PostMortemEconomics,
    llm_parsed: Dict[str, Any],
    model: str,
) -> Dict[str, Any]:
    """Merge deterministic Python economics with LLM forensic narrative into a validated v3.0 Post-Mortem report."""
    headline = llm_parsed.get("headline_verdict") if isinstance(llm_parsed.get("headline_verdict"), dict) else {}
    cost_audit_llm = llm_parsed.get("cost_audit") if isinstance(llm_parsed.get("cost_audit"), dict) else {}
    raw_hyps = llm_parsed.get("ranked_hypotheses") if isinstance(llm_parsed.get("ranked_hypotheses"), list) else []
    raw_actions = llm_parsed.get("next_bid_actions") if isinstance(llm_parsed.get("next_bid_actions"), list) else []
    non_award_llm = llm_parsed.get("non_award_diagnosis") if isinstance(llm_parsed.get("non_award_diagnosis"), dict) else None

    # Enforce max 5 ranked hypotheses and non-accusatory defaults
    ranked_hypotheses: List[Dict[str, Any]] = []
    for idx, h in enumerate(raw_hyps[:5], start=1):
        if not isinstance(h, dict):
            continue
        ranked_hypotheses.append({
            "rank": int(h.get("rank") or idx),
            "code": str(h.get("code") or f"HYP_{idx}").upper(),
            "title": _humanize_pm_text(h.get("title") or "Explication possible du prix"),
            "likelihood": str(h.get("likelihood") or "MEDIUM").upper(),
            "status": str(h.get("status") or "HYPOTHESE_INDICATIVE").upper(),
            "explanation": _humanize_pm_text(h.get("explanation") or ""),
            "supporting_signals": [t for t in (_humanize_pm_text(s) for s in (h.get("supporting_signals") or [])[:5]) if t],
            "counter_signals": [t for t in (_humanize_pm_text(s) for s in (h.get("counter_signals") or [])[:4]) if t],
            "verification_needed": _humanize_pm_text(h.get("verification_needed") or "Vérifier sur devis fournisseurs / historique acheteur."),
        })

    # Enforce max 3 concrete next-bid calibration actions
    next_bid_actions: List[Dict[str, Any]] = []
    for idx, a in enumerate(raw_actions[:3], start=1):
        if not isinstance(a, dict):
            continue
        next_bid_actions.append({
            "priority": int(a.get("priority") or idx),
            "target_area": str(a.get("target_area") or "COSTING").upper(),
            "action": _humanize_pm_text(a.get("action") or ""),
            "expected_impact": _humanize_pm_text(a.get("expected_impact") or ""),
        })

    # Deterministic cost audit block (Python values always win)
    cost_audit = {
        "reliability": econ.cost_reliability,
        "evidence_tier": econ.evidence_tier,
        "reason": _humanize_pm_text(econ.cost_reliability_reason),
        "estimation_source": ctx.estimation_source,
        "our_total_cost_ht": econ.our_total_cost_ht,
        "our_floor_ttc": econ.our_floor_ttc,
        "our_recommended_bid_ttc": econ.our_recommended_bid_ttc,
        "audit_notes": [t for t in (_humanize_pm_text(n) for n in (cost_audit_llm.get("audit_notes") or [])[:5]) if t],
        "suspected_overestimated_lines": [t for t in (_humanize_pm_text(n) for n in (cost_audit_llm.get("suspected_overestimated_lines") or [])[:5]) if t],
        "grounded_cost": econ.grounded_cost,
    }

    headline_verdict = {
        "code": str(headline.get("code") or ("NON_ATTRIBUE" if ctx.outcome_status in NON_AWARD_STATUSES else "POST_MORTEM")).upper(),
        "label": _humanize_pm_text(headline.get("label") or (
            f"Marché {ctx.outcome_status}" if ctx.outcome_status in NON_AWARD_STATUSES else "Bilan après clôture"
        )),
        "summary": _humanize_pm_text(headline.get("summary") or econ.cost_reliability_reason),
        "confidence": str(headline.get("confidence") or ("LOW" if econ.cost_reliability == "UNRELIABLE" else "MEDIUM")).upper(),
    }

    winner_profile = {
        "winner_name": ctx.winner_name,
        "total_wins": ctx.winner_total_wins,
        "median_ticket_ttc": ctx.winner_median_ticket_ttc,
        "buyer_wins": ctx.winner_buyer_wins,
        "buyer_total_awards": ctx.buyer_total_awards,
        "buyer_win_share_pct": ctx.winner_buyer_win_share_pct,
        "is_incumbent": ctx.winner_is_incumbent,
        "is_new_entrant": ctx.winner_is_new_entrant,
        "recent_awards": ctx.winner_recent_awards,
    }

    raw_winner_inf = llm_parsed.get("winner_scenario_inference") if isinstance(llm_parsed.get("winner_scenario_inference"), dict) else None
    preset_fits = list(((econ.grounded_cost or {}).get("preset_fits")) or [])
    winner_scenario_inference: Optional[Dict[str, Any]] = None
    if raw_winner_inf or (preset_fits and ctx.winner_name):
        inf_code = str((raw_winner_inf or {}).get("likely_preset_code") or "").strip().lower()
        matched_fit = next((f for f in preset_fits if f.get("code") == inf_code), None)
        if matched_fit is None and preset_fits:
            # Pick best-fit deterministic preset closest to ~20% realistic gross margin
            matched_fit = min(
                preset_fits,
                key=lambda f: abs(float(f.get("gross_margin_pct") if f.get("gross_margin_pct") is not None else 999.0) - 20.0),
            )
        winner_scenario_inference = {
            "status": "HYPOTHESE_INDICATIVE",
            "likely_preset_code": (matched_fit or {}).get("code") or inf_code or "pme_internal",
            "likely_preset_label": (raw_winner_inf or {}).get("likely_preset_label") or (matched_fit or {}).get("label") or "Équipe interne PME",
            "confidence": str((raw_winner_inf or {}).get("confidence") or "MEDIUM").upper(),
            "implied_params": (matched_fit or {}).get("params") or (raw_winner_inf or {}).get("implied_params") or {},
            "estimated_cost_ht": (matched_fit or {}).get("total_ht"),
            "estimated_margin_dh": (matched_fit or {}).get("margin_dh"),
            "estimated_gross_margin_pct": (matched_fit or {}).get("gross_margin_pct"),
            "how_they_managed_it": _humanize_pm_text((raw_winner_inf or {}).get("how_they_managed_it") or (matched_fit or {}).get("description") or ""),
            "key_levers": [t for t in (_humanize_pm_text(x) for x in ((raw_winner_inf or {}).get("key_levers") or [])[:4]) if t],
            "alternative_presets": [
                t for t in (_humanize_pm_text(x) for x in ((raw_winner_inf or {}).get("alternative_presets") or [])[:3]) if t
            ],
            "verification_needed": _humanize_pm_text((raw_winner_inf or {}).get("verification_needed") or "Vérifier via devis fournisseurs et périmètre réel du livrable."),
        }

    market_benchmarks = {
        "comparable_count": ctx.comparable_count,
        "p25_ttc": ctx.comparable_p25_ttc,
        "p50_ttc": ctx.comparable_p50_ttc,
        "p75_ttc": ctx.comparable_p75_ttc,
        "percentile_band": econ.comparable_percentile_band,
        "percentile_band_label": econ.comparable_percentile_band_label,
        "ao_estimation_mad": ctx.ao_estimation_mad,
        "ao_art44_status": econ.ao_art44_status,
        "ao_gap_vs_estimation_pct": econ.ao_gap_vs_estimation_pct,
        "samples": ctx.comparable_samples,
    }

    econ_dict = econ.model_dump()

    # Build compatibility full_report.sections for Moustachar get_v3_section
    sections = [
        {
            "section_id": "cost_audit",
            "title": "Audit du coût de référence",
            "short_answer": f"Fiabilité {cost_audit['reliability']} — {cost_audit['reason']}",
            "data": cost_audit,
        },
        {
            "section_id": "margin_sensitivity",
            "title": "Sensibilité marge 3 points (-20% / Base / +20%)",
            "short_answer": (
                f"Attribué {econ.awarded_amount_ttc:,.0f} DH TTC ({econ.awarded_amount_ht:,.0f} DH HT)"
                if econ.awarded_amount_ttc and econ.awarded_amount_ht
                else "Montant attribué non disponible."
            ),
            "data": {
                "margin_sensitivity": econ_dict["margin_sensitivity"],
                "signals": econ_dict["signals"],
                "market_benchmarks": market_benchmarks,
            },
        },
        {
            "section_id": "ranked_hypotheses",
            "title": "Hypothèses classées (prix & stratégie gagnant)",
            "short_answer": ranked_hypotheses[0]["title"] if ranked_hypotheses else "Aucune hypothèse classée.",
            "data": ranked_hypotheses,
        },
        {
            "section_id": "winner_profile",
            "title": "Profil du titulaire",
            "short_answer": (
                f"{ctx.winner_name} ({ctx.winner_total_wins} marchés, {ctx.winner_buyer_wins} chez cet acheteur)"
                if ctx.winner_name
                else "Aucun attributaire."
            ),
            "data": winner_profile,
        },
        {
            "section_id": "next_bid_actions",
            "title": "Calibrage pour les prochaines offres",
            "short_answer": next_bid_actions[0]["action"] if next_bid_actions else "Aucune action générée.",
            "data": next_bid_actions,
        },
    ]
    if winner_scenario_inference:
        sections.append({
            "section_id": "winner_scenario",
            "title": "Scénario opérationnel probable du gagnant",
            "short_answer": f"{winner_scenario_inference['likely_preset_label']} (marge est. {winner_scenario_inference.get('estimated_gross_margin_pct')}%)",
            "data": winner_scenario_inference,
        })
    if non_award_llm:
        sections.append({
            "section_id": "non_award_diagnosis",
            "title": "Diagnostic de non-attribution",
            "short_answer": str(non_award_llm.get("summary") or ctx.cancellation_reason or ctx.outcome_status),
            "data": non_award_llm,
        })

    return {
        "schema_version": "3.0",
        "analysis_mode": "post_mortem",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "portal_id": ctx.portal_id,
        "reference": ctx.reference,
        "title": ctx.title,
        "source_type": ctx.source_type,
        "buyer_name": ctx.buyer_name,
        "outcome_status": ctx.outcome_status,
        "winner_name": ctx.winner_name,
        "awarded_amount_ttc": econ.awarded_amount_ttc,
        "awarded_amount_ht": econ.awarded_amount_ht,
        "devis_received_count": ctx.devis_received_count,
        "award_date": ctx.award_date,
        "cancellation_reason": ctx.cancellation_reason,
        "headline_verdict": headline_verdict,
        "cost_audit": cost_audit,
        "economics": econ_dict,
        "winner_profile": winner_profile,
        "market_benchmarks": market_benchmarks,
        "ranked_hypotheses": ranked_hypotheses,
        "winner_scenario_inference": winner_scenario_inference,
        "non_award_diagnosis": non_award_llm,
        "next_bid_actions": next_bid_actions,
        "disclaimer": POST_MORTEM_DISCLAIMER,
        # Compatibility shim for generic v3 widgets / history / brief storage
        "decision": {
            "verdict": "POST_MORTEM",
            "priority_tier": "PM",
            "confidence": headline_verdict["confidence"],
            "data_completeness": "COMPLETE" if econ.cost_reliability == "HIGH" else "PARTIAL",
            "headline_reason": headline_verdict["summary"],
        },
        "tender_metadata": {
            "portal_id": ctx.portal_id,
            "reference": ctx.reference,
            "title": ctx.title,
            "buyer_name": ctx.buyer_name,
            "source_type": ctx.source_type,
            "deadline": ctx.deadline_at,
            "delivery_location": ctx.execution_location,
        },
        "full_report": {
            "sections": sections,
        },
    }


def render_post_mortem_brief_markdown(report: Dict[str, Any]) -> str:
    """Render concise French markdown brief for storage in ao_brief & chat export."""
    hv = report.get("headline_verdict") or {}
    ca = report.get("cost_audit") or {}
    econ = report.get("economics") or {}
    hyps = report.get("ranked_hypotheses") or []
    actions = report.get("next_bid_actions") or []

    lines: List[str] = [
        f"# Diagnostic Post-Mortem — {report.get('source_type', 'bdc').upper()} {report.get('reference') or ('#' + str(report.get('portal_id')))}",
        f"**Verdict :** {hv.get('label', 'Post-Mortem')} · **Fiabilité coût :** {ca.get('reliability', '—')} · **Confiance :** {hv.get('confidence', 'MEDIUM')}",
        "",
        f"> {hv.get('summary', '')}",
        "",
    ]

    if report.get("winner_name") or report.get("awarded_amount_ttc"):
        amt_ttc = report.get("awarded_amount_ttc")
        amt_ht = report.get("awarded_amount_ht")
        amt_str = f"{amt_ttc:,.2f} DH TTC ({amt_ht:,.2f} DH HT)" if amt_ttc and amt_ht else "Non communiqué"
        lines.append(
            f"**Attributaire :** {report.get('winner_name') or '—'} · **Prix attribué :** {amt_str}"
            + (f" · **Devis reçus :** {report.get('devis_received_count')}" if report.get("devis_received_count") is not None else "")
        )
        lines.append("")

    sens = econ.get("margin_sensitivity") or []
    if sens:
        lines.append("## 1. Sensibilité de marge (calcul déterministe)")
        lines.append("| Scénario coût HT | Coût HT (DH) | Marge HT (DH) | Marge brute / PV | Majoration / Coût |")
        lines.append("|---|---:|---:|---:|---:|")
        for s in sens:
            gm = f"{s['implied_gross_margin_pct']:+.1f}%" if s.get("implied_gross_margin_pct") is not None else "—"
            mk = f"{s['implied_markup_pct']:+.1f}%" if s.get("implied_markup_pct") is not None else "—"
            lines.append(
                f"| {s['label']} | {s['assumed_cost_ht']:,.0f} | {s['implied_margin_dh']:+,.0f} | {gm} | {mk} |"
            )
        lines.append("")

    if hyps:
        lines.append("## 2. Hypothèses classées")
        for h in hyps:
            lines.append(f"- **#{h['rank']} [{h['likelihood']}] {h['title']}** : {h['explanation']}")
            if h.get("verification_needed"):
                lines.append(f"  - *À vérifier :* {h['verification_needed']}")
        lines.append("")

    if actions:
        lines.append("## 3. Actions de calibrage (prochaines offres)")
        for a in actions:
            lines.append(f"- **[{a['target_area']}]** {a['action']}" + (f" — *{a['expected_impact']}*" if a.get("expected_impact") else ""))
        lines.append("")

    lines.append(f"*{report.get('disclaimer') or POST_MORTEM_DISCLAIMER}*")
    return "\n".join(lines)
