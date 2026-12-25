"""Radar Tab 1 (« Où jouer ? ») — Deterministic niche hygiene, KPIs (K1–K17), Opportunity Score, and Brief.

Strict architectural invariants:
- Never mixes BDC and AO in any statistic, percentile, score, or brief.
- Reuses `LexicalMatcher.evaluate` from the Offres cascade matcher (never duplicates keyword logic).
- Returns `None` (`null` in JSON) for unknown metrics (never fakes 0), logging explicit entries in `data_gaps`.
- Excludes `"Autre / Divers"` / unclassified notices from ranked niches while surfacing quality metrics and n-gram clusters.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import time
import uuid
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from statistics import median, pstdev
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.art91_mapping import load_art91_mappings, match_annexe4_signals
from src.engine.competitor_radar import (
    AO_PLACEHOLDER_WINNER,
    _is_ao_award_expr,
    _is_bdc_award_expr,
    sector_catalog_version,
    sector_label_for_slug,
)
from src.engine.url_slugs import build_clean_offers_url
from src.engine.lexical_matcher import (
    LexicalMatcher,
    _get_lexical_pattern,
    _get_neg_pattern,
    strip_accents,
)
from src.engine.sector_matcher import UNCLASSIFIED_SECTOR_SLUG
from src.ingestion.utils import company_group_key, is_non_company_winner
from src.models.radar import RadarNicheStat, RadarOppAwardFact
from src.models.tender import Award, Buyer, Tender
from src.profiles.schema import CompanyProfileSchema

logger = logging.getLogger(__name__)

MOROCCO_TZ = ZoneInfo("Africa/Casablanca")

# ---------------------------------------------------------------------------
# Configurable Scoring & Verdict Weights (Section 6 + Section 5 K14)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RadarScoringConfig:
    """Centralized, configurable weights and decision thresholds for « Où jouer ? »."""

    min_sample_size: int = 30
    confidence_full_n: int = 100
    confidence_high_addr_n: int = 50
    confidence_medium_threshold: float = 0.50

    fit_saturation_ratio: float = 0.50  # S_fit = min(1, F_s / 0.5)
    captive_min_awards: int = 5
    captive_top_share: float = 0.60
    repeat_buyer_min_awards: int = 3
    outlier_cap_percentile: float = 0.995

    w_size: float = 0.30
    w_access: float = 0.25
    w_fit: float = 0.20
    w_growth: float = 0.15
    w_recur: float = 0.10

    access_w_quotes: float = 0.40
    access_w_hhi: float = 0.30
    access_w_captive: float = 0.30

    attract_w_size: float = 0.50
    attract_w_growth: float = 0.30
    attract_w_recur: float = 0.20

    avoid_min_fit: float = 0.15
    avoid_min_viability: float = 0.45
    avoid_min_os: float = 32.0
    avoid_max_captive: float = 0.45
    avoid_max_cr3: float = 0.70
    avoid_high_hhi: float = 2500.0
    prioritize_min_os: float = 65.0
    prioritize_min_viability: float = 1.0
    prioritize_min_fit: float = 0.30
    explore_min_os: float = 45.0
    explore_min_market_os: float = 52.0
    explore_min_growth: float = 0.15

    default_margin_pct: float = 15.0
    default_hours_per_bid: float = 2.0
    default_hourly_cost_mad: float = 250.0
    default_fit_uplift: float = 1.0


DEFAULT_RADAR_CONFIG = RadarScoringConfig()

# Canonical 12 Moroccan Administrative Regions -> City/Token Mapping (for Buyer.city / Buyer name fallback)
MOROCCO_CITY_TO_REGION: Dict[str, str] = {
    "casablanca": "Casablanca-Settat",
    "mohammedia": "Casablanca-Settat",
    "el jadida": "Casablanca-Settat",
    "settat": "Casablanca-Settat",
    "berrechid": "Casablanca-Settat",
    "benslimane": "Casablanca-Settat",
    "nouaceur": "Casablanca-Settat",
    "mediouna": "Casablanca-Settat",
    "sidi bennour": "Casablanca-Settat",
    "rabat": "Rabat-Salé-Kénitra",
    "sale": "Rabat-Salé-Kénitra",
    "kenitra": "Rabat-Salé-Kénitra",
    "temara": "Rabat-Salé-Kénitra",
    "skhirat": "Rabat-Salé-Kénitra",
    "khemisset": "Rabat-Salé-Kénitra",
    "sidi kacem": "Rabat-Salé-Kénitra",
    "sidi slimane": "Rabat-Salé-Kénitra",
    "tanger": "Tanger-Tétouan-Al Hoceïma",
    "tetouan": "Tanger-Tétouan-Al Hoceïma",
    "al hoceima": "Tanger-Tétouan-Al Hoceïma",
    "larache": "Tanger-Tétouan-Al Hoceïma",
    "chefchaouen": "Tanger-Tétouan-Al Hoceïma",
    "fnideq": "Tanger-Tétouan-Al Hoceïma",
    "mdiq": "Tanger-Tétouan-Al Hoceïma",
    "ouazzane": "Tanger-Tétouan-Al Hoceïma",
    "fahs": "Tanger-Tétouan-Al Hoceïma",
    "fes": "Fès-Meknès",
    "meknes": "Fès-Meknès",
    "taza": "Fès-Meknès",
    "ifrane": "Fès-Meknès",
    "sefrou": "Fès-Meknès",
    "el hajeb": "Fès-Meknès",
    "boulemane": "Fès-Meknès",
    "taounate": "Fès-Meknès",
    "moulay yacoub": "Fès-Meknès",
    "marrakech": "Marrakech-Safi",
    "safi": "Marrakech-Safi",
    "essaouira": "Marrakech-Safi",
    "el kelaa": "Marrakech-Safi",
    "chichaoua": "Marrakech-Safi",
    "al haouz": "Marrakech-Safi",
    "rehamna": "Marrakech-Safi",
    "youssoufia": "Marrakech-Safi",
    "agadir": "Souss-Massa",
    "inezgane": "Souss-Massa",
    "ait melloul": "Souss-Massa",
    "taroudant": "Souss-Massa",
    "tiznit": "Souss-Massa",
    "chtouka": "Souss-Massa",
    "tata": "Souss-Massa",
    "oujda": "Oriental",
    "nador": "Oriental",
    "berkane": "Oriental",
    "taourirt": "Oriental",
    "jerada": "Oriental",
    "driouch": "Oriental",
    "figuig": "Oriental",
    "guercif": "Oriental",
    "beni mellal": "Béni Mellal-Khénifra",
    "khouribga": "Béni Mellal-Khénifra",
    "azilal": "Béni Mellal-Khénifra",
    "khenifra": "Béni Mellal-Khénifra",
    "fqih ben salah": "Béni Mellal-Khénifra",
    "errachidia": "Drâa-Tafilalet",
    "ouarzazate": "Drâa-Tafilalet",
    "zagora": "Drâa-Tafilalet",
    "midelt": "Drâa-Tafilalet",
    "tinghir": "Drâa-Tafilalet",
    "guelmim": "Guelmim-Oued Noun",
    "tan-tan": "Guelmim-Oued Noun",
    "tan tan": "Guelmim-Oued Noun",
    "sidi ifni": "Guelmim-Oued Noun",
    "assa-zag": "Guelmim-Oued Noun",
    "laayoune": "Laâyoune-Sakia El Hamra",
    "boujdour": "Laâyoune-Sakia El Hamra",
    "tarfaya": "Laâyoune-Sakia El Hamra",
    "es-semara": "Laâyoune-Sakia El Hamra",
    "smara": "Laâyoune-Sakia El Hamra",
    "dakhla": "Dakhla-Oued Ed-Dahab",
    "aousserd": "Dakhla-Oued Ed-Dahab",
}

_NGRAM_STOPWORDS = frozenset({
    "achat", "achats", "fourniture", "fournitures", "acquisition", "prestation", "prestations",
    "service", "services", "travaux", "materiel", "equipement", "equipements", "divers",
    "diverses", "pour", "avec", "sans", "dans", "par", "sur", "des", "les", "aux", "une",
    "profit", "centre", "direction", "regionale", "provinciale", "commune", "province",
    "region", "ministere", "etablissement", "relatif", "relative", "relatives", "annee",
    "marche", "commande", "bons", "lot", "lots", "unique", "mise", "place",
})


_CITY_TOKENS_SORTED = sorted(MOROCCO_CITY_TO_REGION.keys(), key=len, reverse=True)
_CITY_REGION_RE = re.compile(
    r"\b(" + "|".join(re.escape(tok) for tok in _CITY_TOKENS_SORTED) + r")\b"
)


@lru_cache(maxsize=16384)
def _normalize_buyer_region_cached(reg_raw: str, city_raw: str, buyer_raw: str) -> Optional[str]:
    if reg_raw:
        return reg_raw
    for raw in (city_raw, buyer_raw):
        norm = strip_accents(raw)
        if not norm:
            continue
        m = _CITY_REGION_RE.search(norm)
        if m:
            return MOROCCO_CITY_TO_REGION.get(m.group(1))
    return None


def normalize_buyer_region(
    region: Optional[str],
    city: Optional[str],
    buyer_name: Optional[str] = None,
) -> Optional[str]:
    """Resolves Moroccan administrative region from buyer.region or city/buyer name tokens."""
    return _normalize_buyer_region_cached(
        region.strip() if region else "",
        city.strip() if city else "",
        buyer_name.strip() if buyer_name else "",
    )


def _subtract_months(dt: datetime, months: int) -> datetime:
    """Subtracts `months` calendar months cleanly while keeping timezone."""
    year = dt.year
    month = dt.month - months
    while month <= 0:
        month += 12
        year -= 1
    # Clamp day to end of target month (e.g. Mar 31 -> Feb 28)
    import calendar
    max_day = calendar.monthrange(year, month)[1]
    return dt.replace(year=year, month=month, day=min(dt.day, max_day))


def _percentile(sorted_vals: Sequence[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 2)
    pos = max(0.0, min(1.0, pct)) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return round(float(sorted_vals[lo]) + (float(sorted_vals[hi]) - float(sorted_vals[lo])) * frac, 2)


def _pct_ranks(values: Sequence[Optional[float]]) -> List[Optional[float]]:
    """Computes average-tie percentile ranks in [0.0, 1.0] across non-None entries."""
    indexed = [(idx, float(v)) for idx, v in enumerate(values) if v is not None]
    out: List[Optional[float]] = [None] * len(values)
    m = len(indexed)
    if m == 0:
        return out
    if m == 1:
        out[indexed[0][0]] = 0.5
        return out
    indexed.sort(key=lambda pair: pair[1])
    i = 0
    while i < m:
        j = i
        while j + 1 < m and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0
        pct = avg_rank / float(m - 1)
        for k in range(i, j + 1):
            out[indexed[k][0]] = round(pct, 6)
        i = j + 1
    return out


def compute_viability(
    *,
    q50: Optional[float],
    p50_addr: Optional[float],
    margin: float = 0.15,
    hours_per_bid: float = 2.0,
    hourly_cost: float = 250.0,
    fit_uplift: float = 1.0,
) -> Dict[str, Any]:
    """
    Computes K14 Rentabilité par offre (viability):
      p_win = clamp((1 / max(Q50, 1)) * fit_uplift, 0, 0.5)
      profit_per_win = P50_addr * margin
      cost_per_bid = hours_per_bid * hourly_cost
      EV_bid = p_win * profit_per_win - cost_per_bid
      viability_ratio = (p_win * profit_per_win) / cost_per_bid
      bids_per_win = 1 / p_win
      break_even_ticket = cost_per_bid / (p_win * margin)
    """
    cost_per_bid = round(max(0.0, float(hours_per_bid)) * max(0.0, float(hourly_cost)), 2)
    if q50 is None or q50 <= 0:
        return {
            "p0": None,
            "p_win": None,
            "profit_per_win": None,
            "cost_per_bid": cost_per_bid,
            "ev_bid": None,
            "ratio": None,
            "bids_per_win": None,
            "break_even_ticket": None,
            "label": None,
        }

    p0 = 1.0 / max(float(q50), 1.0)
    p_win = min(0.5, max(0.0, p0 * float(fit_uplift)))
    bids_per_win = round(1.0 / p_win, 1) if p_win > 0 else None
    break_even_ticket = round(cost_per_bid / (p_win * margin), 2) if (p_win > 0 and margin > 0 and cost_per_bid > 0) else None

    if p50_addr is None or p50_addr <= 0:
        return {
            "p0": round(p0, 6),
            "p_win": round(p_win, 6),
            "profit_per_win": None,
            "cost_per_bid": cost_per_bid,
            "ev_bid": None,
            "ratio": None,
            "bids_per_win": bids_per_win,
            "break_even_ticket": break_even_ticket,
            "label": None,
        }

    profit_per_win = float(p50_addr) * float(margin)
    ev_bid = (p_win * profit_per_win) - cost_per_bid
    ratio = (p_win * profit_per_win) / cost_per_bid if cost_per_bid > 0 else None

    if ratio is None:
        label = None
    elif ratio >= 1.5:
        label = "Rentable"
    elif ratio >= 1.0:
        label = "Limite"
    else:
        label = "Non rentable à ce rythme"

    return {
        "p0": round(p0, 6),
        "p_win": round(p_win, 6),
        "profit_per_win": round(profit_per_win, 2),
        "cost_per_bid": cost_per_bid,
        "ev_bid": round(ev_bid, 2),
        "ratio": round(ratio, 3) if ratio is not None else None,
        "bids_per_win": bids_per_win,
        "break_even_ticket": break_even_ticket,
        "label": label,
    }


def extract_unclassified_clusters(titles: Iterable[str], limit: int = 8) -> List[Dict[str, Any]]:
    """Clusters « Autre / Divers » award objects via normalized bigrams/trigrams (Phase 4 discovery)."""
    phrase_counts: Counter[str] = Counter()
    for raw in titles:
        norm = strip_accents(raw or "")
        tokens = [
            tok for tok in re.findall(r"\b[a-z0-9]{3,}\b", norm)
            if tok not in _NGRAM_STOPWORDS and not tok.isdigit()
        ]
        if len(tokens) < 2:
            continue
        seen_in_doc: set[str] = set()
        for i in range(len(tokens) - 1):
            bg = f"{tokens[i]} {tokens[i + 1]}"
            if bg not in seen_in_doc:
                seen_in_doc.add(bg)
                phrase_counts[bg] += 1
    return [
        {"phrase": phrase, "count": cnt}
        for phrase, cnt in phrase_counts.most_common(limit)
        if cnt >= 2
    ]


_TOKEN_RE = re.compile(r"\b[a-zA-Z0-9_\u0600-\u06FF]{3,}\b")
_RESTAURATION_RE = re.compile(
    r"\b(?:sauvegarde\s+et\s+restauration|restauration\s+(?:de\s+la\s+base|des\s+donn[eé]es|de\s+donn[eé]es|du\s+site|du\s+syst[eè]me|syst[eè]me)|plan\s+de\s+restauration)\b",
    re.IGNORECASE,
)


def _compile_profile_matcher(
    profile: Optional[CompanyProfileSchema],
) -> Callable[[Dict[str, Any]], Tuple[bool, bool, bool]]:
    """
    Precompiles Stage 2 `LexicalMatcher.evaluate` + financial band + region predicates once
    so evaluating 50k+ historical awards runs in ~1s instead of recompiling triggers per row.
    """
    if profile is None:
        return lambda award: (True, True, True)

    neg_specs: List[Tuple[str, re.Pattern[str]]] = []
    has_restauration_neg = False
    for neg_word in getattr(getattr(profile, "negative_constraints", None), "keywords", None) or []:
        neg_norm = strip_accents(neg_word).strip()
        if not neg_norm:
            continue
        if neg_norm == "restauration":
            has_restauration_neg = True
        neg_specs.append((neg_norm, _get_neg_pattern(neg_norm)))

    single_trigs: List[Tuple[str, re.Pattern[str]]] = []
    single_exact_set: set[str] = set()
    multi_trigs: List[Tuple[re.Pattern[str], List[Tuple[str, re.Pattern[str]]], str]] = []
    seen_trigs: set[str] = set()

    for item in getattr(profile, "catalog", None) or []:
        if float(getattr(item, "weight", 0.0) or 0.0) <= 0.0:
            continue
        raw_trigs = (
            list(getattr(item, "synonyms_fr", None) or [])
            + list(getattr(item, "synonyms_ar", None) or [])
            + list(getattr(item, "technical_keywords", None) or [])
        )
        for trig in raw_trigs:
            tnorm = strip_accents(trig).strip()
            if not tnorm or tnorm in seen_trigs:
                continue
            seen_trigs.add(tnorm)
            if " " in tnorm:
                wspecs = [(w, _get_lexical_pattern(w)) for w in tnorm.split() if len(w) > 2]
                multi_trigs.append((_get_lexical_pattern(tnorm), wspecs, tnorm))
            else:
                if len(tnorm) >= 3:
                    single_exact_set.add(tnorm)
                single_trigs.append((tnorm, _get_lexical_pattern(tnorm)))

    bands = getattr(getattr(profile, "macro_filters", None), "financial_bands", None) or {}
    min_amt = float(bands.get("min_amount_mad") or 0.0)
    max_amt = float(bands.get("max_amount_mad") or 0.0)
    geo = getattr(getattr(profile, "macro_filters", None), "geographic_coverage", None) or {}
    pref_regions = {strip_accents(str(r)).strip() for r in (geo.get("preferred_regions") or []) if r}

    single_any_re = (
        re.compile(
            r"\b(?:" + "|".join(re.escape(t) for t, _ in sorted(single_trigs, key=lambda x: len(x[0]), reverse=True)) + r")(?:s|x)?\b",
            re.IGNORECASE,
        )
        if single_trigs
        else None
    )
    multi_full_strs = [t for _, _, t in multi_trigs]
    multi_any_re = (
        re.compile(
            r"\b(?:" + "|".join(re.escape(t) for t in sorted(multi_full_strs, key=len, reverse=True)) + r")(?:s|x)?\b",
            re.IGNORECASE,
        )
        if multi_full_strs
        else None
    )

    text_cache: Dict[str, bool] = {}
    region_match_cache: Dict[str, bool] = {}

    def _matches_text(text: str) -> bool:
        cached = text_cache.get(text)
        if cached is not None:
            return cached
        if not text:
            text_cache[text] = False
            return False
        norm_tender = strip_accents(text)
        neg_corpus = _RESTAURATION_RE.sub(" ", norm_tender) if (has_restauration_neg and "restauration" in norm_tender) else norm_tender
        for neg_norm, neg_pat in neg_specs:
            target = neg_corpus if neg_norm == "restauration" else norm_tender
            if neg_norm in target and neg_pat.search(target):
                text_cache[text] = False
                return False

        if not single_trigs and not multi_trigs:
            text_cache[text] = False
            return False

        tokens = set(_TOKEN_RE.findall(norm_tender))
        matched = False
        if single_exact_set and (tokens & single_exact_set):
            matched = True
        elif single_any_re is not None and single_any_re.search(norm_tender):
            matched = True
        elif multi_any_re is not None and multi_any_re.search(norm_tender):
            matched = True
        if not matched and multi_trigs:
            for _, wspecs, _ in multi_trigs:
                if wspecs and all(w in norm_tender for w, _ in wspecs):
                    if all((w in tokens or wpat.search(norm_tender)) for w, wpat in wspecs):
                        matched = True
                        break
        text_cache[text] = matched
        return matched

    pid = str(getattr(profile, "profile_id", "") or "").strip()

    def _eval(award: Dict[str, Any]) -> Tuple[bool, bool, bool]:
        mp = award.get("_matched_profiles")
        if mp is not None and pid:
            kw_match = pid in mp
        else:
            title_s = award.get("title_raw") or ""
            prest_s = award.get("prestation_type") or ""
            text = f"{title_s} {prest_s}".strip() if prest_s else str(title_s).strip()
            kw_match = _matches_text(text)

        amt = award.get("amount_ttc")
        in_band = True
        if amt is not None:
            if min_amt > 0 and amt < min_amt:
                in_band = False
            elif max_amt > 0 and amt > max_amt:
                in_band = False

        buyer_reg = award.get("region")
        in_reg = True
        if pref_regions and buyer_reg:
            in_reg = region_match_cache.get(buyer_reg)
            if in_reg is None:
                in_reg = strip_accents(buyer_reg) in pref_regions
                region_match_cache[buyer_reg] = in_reg

        return kw_match, in_band, in_reg

    return _eval


def _profile_matches_award(
    award: Dict[str, Any],
    profile: Optional[CompanyProfileSchema],
) -> Tuple[bool, bool, bool]:
    """
    Applies the EXACT Stage 2 Offres matcher (`LexicalMatcher.evaluate`) plus profile ticket band & region check.
    Returns `(keyword_matched, in_ticket_band, in_region_or_unknown)`.
    """
    if profile is None:
        return True, True, True

    text = f"{award.get('title_raw') or ''} {award.get('prestation_type') or ''}".strip()
    passed, _, lex_score = LexicalMatcher.evaluate(text, profile)
    kw_match = bool(passed and lex_score > 0.0)

    amt = award.get("amount_ttc")
    bands = getattr(getattr(profile, "macro_filters", None), "financial_bands", None) or {}
    min_amt = float(bands.get("min_amount_mad") or 0.0)
    max_amt = float(bands.get("max_amount_mad") or 0.0)
    in_band = True
    if amt is not None:
        if min_amt > 0 and amt < min_amt:
            in_band = False
        if max_amt > 0 and amt > max_amt:
            in_band = False

    geo = getattr(getattr(profile, "macro_filters", None), "geographic_coverage", None) or {}
    pref_regions = [strip_accents(str(r)).strip() for r in (geo.get("preferred_regions") or []) if r]
    buyer_reg = award.get("region")
    in_reg = True
    if pref_regions and buyer_reg:
        in_reg = strip_accents(buyer_reg) in pref_regions

    return kw_match, in_band, in_reg


def _build_profile_domain_matcher(
    profile: Optional[CompanyProfileSchema],
) -> Tuple[set[str], List[str], List[str]]:
    """Extracts profile-level domain signals (categories, prestation_types, catalog labels) for segment/sector affinity."""
    if profile is None:
        return set(), [], []
    mf = getattr(profile, "macro_filters", None)
    cats = {strip_accents(str(c)).strip() for c in (getattr(mf, "categories", None) or []) if c}
    prests = [strip_accents(str(p)).strip() for p in (getattr(mf, "prestation_types", None) or []) if p and len(str(p).strip()) >= 4]
    terms: List[str] = list(prests)
    for item in getattr(profile, "catalog", None) or []:
        if float(getattr(item, "weight", 0.0) or 0.0) <= 0.0:
            continue
        lbl = strip_accents(str(getattr(item, "label", "") or "")).strip()
        if lbl:
            terms.append(lbl)
        for trig in list(getattr(item, "synonyms_fr", None) or []):
            t = strip_accents(str(trig or "")).strip()
            if t and len(t) >= 4:
                terms.append(t)
    return cats, prests, terms


def _is_niche_domain_aligned(
    niche_id: str,
    niche_label: str,
    level: str,
    profile: Optional[CompanyProfileSchema],
    profile_cats: set[str],
    profile_prests: List[str],
    profile_terms: List[str],
    segment_catalog: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """Checks structural alignment between a niche (sector/segment) and profile taxonomy/prestation_types."""
    if profile is None:
        return True
    pid = (getattr(profile, "profile_id", None) or "").strip().lower()
    if level == "sector":
        return bool(pid and niche_id.strip().lower() == pid)
    if level != "segment":
        return False
    entry = (segment_catalog or {}).get(niche_id) or {}
    macro_cat = strip_accents(str(entry.get("macro_category") or "")).strip()
    if profile_cats and macro_cat and macro_cat not in profile_cats:
        return False

    corpus_parts = [niche_label, str(entry.get("label") or "")]
    corpus_parts.extend(str(x) for x in (entry.get("annexe4_exact_strings") or []))
    corpus = " | ".join(strip_accents(x) for x in corpus_parts if x)
    if not corpus:
        return False

    for p in profile_prests:
        if p in corpus:
            return True
    # Match distinctive words (>= 5 chars) shared between profile prestation_types/labels & segment catalog text
    seg_tokens = {w for w in re.findall(r"[a-z0-9]{5,}", corpus) if w not in {"achat", "materiel", "fourniture", "fournitures", "travaux", "service", "services", "entretien", "reparation", "divers", "equipement", "equipements"}}
    if not seg_tokens:
        return False
    hits = 0
    for term in profile_terms:
        t_tokens = {w for w in re.findall(r"[a-z0-9]{5,}", term) if w not in {"achat", "materiel", "fourniture", "fournitures", "travaux", "service", "services", "entretien", "reparation", "divers", "equipement", "equipements"}}
        if seg_tokens & t_tokens:
            hits += 1
            if hits >= 2:
                return True
    return False


def get_annexe4_segment_catalog() -> Dict[str, Dict[str, Any]]:
    """Returns loaded Annexe 4 catalog (`annexe4_*` segments) excluding hors-champ items."""
    raw = load_art91_mappings().get("annexe4_catalog") or {}
    return {
        str(k): dict(v)
        for k, v in raw.items()
        if isinstance(v, dict) and not str(k).startswith("hors_champ_")
    }


def classify_tender_annexe4_segment(
    title: Optional[str],
    prestation_type: Optional[str] = None,
    main_category: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
    segment_catalog: Optional[Dict[str, Dict[str, Any]]] = None,
    cache: Optional[Dict[Tuple[str, str, str], Tuple[str, str, bool]]] = None,
) -> Tuple[str, str, bool]:
    """Resolves a tender/award into `(annexe4_code, label, is_unclassified)` consistently."""
    cat = segment_catalog if segment_catalog is not None else get_annexe4_segment_catalog()
    lnc = (legal_nature_code or "").strip()
    if lnc and lnc != "unresolved" and lnc in cat:
        return lnc, str(cat[lnc].get("label") or lnc), False

    t_str = (title or "").strip()
    p_str = (prestation_type or "").strip()
    mc_str = (main_category or "").strip()
    c_key = (" ".join(t_str.lower().split()), " ".join(p_str.lower().split()), mc_str.lower())
    if cache is not None and c_key in cache:
        return cache[c_key]

    combined = f"{t_str} {p_str}".strip()
    matched = None
    if combined and cat:
        matched = match_annexe4_signals(
            combined,
            annexe4_catalog=cat,
            macro_category_hint=mc_str or None,
            title_text=t_str or None,
            designations_text=p_str or None,
            return_review_as_unresolved=False,
        )
    if matched and matched.get("code") in cat:
        code = str(matched["code"])
        lbl = str(cat[code].get("label") or matched.get("label") or code)
        res = (code, lbl, False)
    else:
        res = ("__unclassified_segment__", "Segment non classé", True)
    if cache is not None:
        cache[c_key] = res
    return res


def _resolve_niche_identity(
    row: Dict[str, Any],
    level: str,
    sector_labels_map: Optional[Dict[str, str]] = None,
    segment_catalog: Optional[Dict[str, Dict[str, Any]]] = None,
    segment_cache: Optional[Dict[Tuple[str, str, str], Tuple[str, str, bool]]] = None,
) -> Tuple[str, str, bool]:
    """Returns `(niche_id, niche_label, is_unclassified)` for `sector` | `segment` | `category` | `region`."""
    if level == "segment":
        return classify_tender_annexe4_segment(
            row.get("title_raw") or row.get("title"),
            prestation_type=row.get("prestation_type"),
            main_category=row.get("main_category") or row.get("category"),
            legal_nature_code=row.get("legal_nature_code"),
            segment_catalog=segment_catalog,
            cache=segment_cache,
        )

    if level == "region":
        reg = (row.get("region") or "").strip()
        if not reg:
            return "__unclassified_region__", "Région non renseignée", True
        return reg.lower().replace(" ", "-"), reg, False

    if level == "category":
        cat = (row.get("category") or row.get("legal_nature_code") or "").strip()
        if not cat or cat.lower() in ("unresolved", "autre", "autr"):
            return "__unclassified_category__", "Catégorie non classée", True
        return cat.lower().replace(" ", "_"), cat, False

    # Default: sector
    slug = (row.get("sector_slug") or "").strip().lower()
    if not slug or slug == UNCLASSIFIED_SECTOR_SLUG:
        return UNCLASSIFIED_SECTOR_SLUG, "Autre / Divers", True
    if sector_labels_map is not None:
        lbl = sector_labels_map.get(slug)
        if lbl is None:
            lbl = sector_label_for_slug(slug)
            sector_labels_map[slug] = lbl
        return slug, lbl, False
    return slug, sector_label_for_slug(slug), False


def _compute_timing_state(
    all_window_dates: Sequence[datetime],
    anchor_dt: datetime,
) -> Optional[str]:
    """K16 light Timing: requires >= 2 full years (~700d span); compares next 60d vs avg 60d across history."""
    if not all_window_dates:
        return None
    min_dt = min(all_window_dates)
    max_dt = max(all_window_dates)
    if (max_dt - min_dt).days < 700:
        return None

    by_month_year: Dict[Tuple[int, int], int] = Counter()
    for dt in all_window_dates:
        by_month_year[(dt.year, dt.month)] += 1

    years = sorted({yr for yr, _ in by_month_year})
    if len(years) < 2:
        return None

    m1 = anchor_dt.month
    m2 = (m1 % 12) + 1
    m3 = (m2 % 12) + 1

    # Average monthly rate per calendar month across completed years
    month_avgs: Dict[int, float] = {}
    for m in range(1, 13):
        vals = [by_month_year[(yr, m)] for yr in years if (yr, m) in by_month_year]
        month_avgs[m] = (sum(vals) / len(vals)) if vals else 0.0

    overall_60d = 2.0 * (sum(month_avgs.values()) / 12.0)
    if overall_60d <= 0:
        return None

    next_60d = month_avgs[m1] + month_avgs[m2]
    si_next = next_60d / overall_60d

    mean_m = overall_60d / 2.0
    curr_idx = month_avgs[m1] / mean_m if mean_m > 0 else 1.0
    next_idx = month_avgs[m2] / mean_m if mean_m > 0 else 1.0

    if curr_idx >= 1.2 and next_idx < 0.9:
        return "Fenêtre en fermeture"
    if si_next >= 1.2:
        return "Fenêtre ouverte"
    if si_next < 0.8:
        return "Creux"
    return "Normal"


def _build_ticket_histogram(amounts: Sequence[float], *, is_ao: bool) -> List[Dict[str, Any]]:
    edges = (
        [(0, 200_000, "< 200 k"), (200_000, 500_000, "200–500 k"), (500_000, 1_500_000, "500 k–1,5 M"), (1_500_000, 5_000_000, "1,5–5 M"), (5_000_000, float("inf"), "> 5 M")]
        if is_ao
        else [(0, 20_000, "< 20 k"), (20_000, 50_000, "20–50 k"), (50_000, 150_000, "50–150 k"), (150_000, 300_000, "150–300 k"), (300_000, 500_001, "300–500 k"), (500_001, float("inf"), "> 500 k")]
    )
    bins = [{"label": lbl, "min": lo, "max": (None if hi == float("inf") else hi), "count": 0} for lo, hi, lbl in edges]
    for a in amounts:
        for b, (lo, hi, _) in zip(bins, edges):
            if lo <= a < hi:
                b["count"] += 1
                break
    return bins


def evaluate_opportunities_from_records(
    records: Sequence[Dict[str, Any]],
    *,
    profile: Optional[CompanyProfileSchema] = None,
    source_type: str = "bdc",
    window_months: int = 12,
    mode: str = "rolling",
    year: Optional[int] = None,
    level: str = "sector",
    scope: str = "profile",
    search_query: Optional[str] = None,
    margin_pct: Optional[float] = None,
    hours_per_bid: Optional[float] = None,
    hourly_cost_mad: Optional[float] = None,
    fit_uplift: Optional[float] = None,
    active_offers_by_niche: Optional[Dict[str, int]] = None,
    active_offers_summary_by_niche: Optional[Dict[str, Dict[str, Any]]] = None,
    now_utc: Optional[datetime] = None,
    config: RadarScoringConfig = DEFAULT_RADAR_CONFIG,
) -> Dict[str, Any]:
    """
    Pure, deterministic calculation engine from raw award dicts -> complete `/api/radar/opportunities` payload.
    Supports `mode`: `"rolling"` (6/12/24m), `"overall"` (all history), `"year"` (Jan-Dec `year`), and `"active"` (live open Avis/AO).
    """
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    eff_mode = (mode or "rolling").strip().lower()
    if eff_mode not in ("rolling", "overall", "year", "active"):
        eff_mode = "rolling"
    win_m = int(window_months) if int(window_months) in (6, 12, 24) else 12
    lvl = level if level in ("sector", "segment", "category", "region") else "sector"
    scp = "all" if (scope or "profile").strip().lower() == "all" else "profile"

    anchor_utc = now_utc or datetime.now(timezone.utc)
    anchor_local = anchor_utc.astimezone(MOROCCO_TZ)
    target_year: Optional[int] = None
    if eff_mode == "year":
        target_year = int(year) if year is not None else anchor_local.year
        w_start = datetime(target_year, 1, 1, 0, 0, 0, tzinfo=MOROCCO_TZ)
        w_end = min(anchor_local, datetime(target_year, 12, 31, 23, 59, 59, tzinfo=MOROCCO_TZ))
        w_prev_start = datetime(target_year - 1, 1, 1, 0, 0, 0, tzinfo=MOROCCO_TZ)
    elif eff_mode == "overall":
        w_start = datetime(1970, 1, 1, 0, 0, 0, tzinfo=MOROCCO_TZ)
        w_end = anchor_local
        w_prev_start = w_start
    else:
        w_start = _subtract_months(anchor_local, win_m)
        w_end = anchor_local
        w_prev_start = _subtract_months(w_start, win_m)

    w_3m_start = _subtract_months(anchor_local, 3)
    w_prev_3m_start = _subtract_months(w_3m_start, 12)
    w_prev_3m_end = _subtract_months(anchor_local, 12)

    p_defaults = getattr(profile, "pricing_defaults", None) if profile else None
    eff_margin = (
        float(margin_pct)
        if margin_pct is not None
        else float(getattr(p_defaults, "viability_margin_pct", config.default_margin_pct))
    ) / 100.0
    eff_hours = float(hours_per_bid) if hours_per_bid is not None else float(getattr(p_defaults, "hours_per_bid", config.default_hours_per_bid))
    eff_hourly_cost = float(hourly_cost_mad) if hourly_cost_mad is not None else float(getattr(p_defaults, "hourly_cost_mad", config.default_hourly_cost_mad))
    eff_uplift = float(fit_uplift) if fit_uplift is not None else config.default_fit_uplift

    # 1. Hygiene Pass: strict type filter + deduplication (notice-lot-winner) + Casablanca tz + amount filter
    dedup_seen: set[str] = set()
    buyer_key_cache: Dict[str, str] = {}
    winner_key_cache: Dict[str, str] = {}
    w_rows: List[Dict[str, Any]] = []
    w_prev_rows: List[Dict[str, Any]] = []
    excluded_amount_count = 0
    total_valid_status = 0
    all_dates: List[datetime] = []

    for raw in records:
        if raw.get("_prepared"):
            if raw.get("_excluded_only"):
                dt_exc = raw.get("dt_local")
                if dt_exc is not None:
                    all_dates.append(dt_exc)
                excluded_amount_count += 1
                continue
            dt_local = raw["dt_local"]
            all_dates.append(dt_local)
            total_valid_status += 1
            if w_start <= dt_local <= w_end:
                w_rows.append(raw)
            elif eff_mode != "overall" and w_prev_start <= dt_local < w_start:
                w_prev_rows.append(raw)
            continue

        row_type = str(raw.get("source_type") or "bdc").strip().lower()
        if row_type != st_clean:
            continue
        status = str(raw.get("status") or "Attribué").strip()
        if status != "Attribué":
            continue
        if str(raw.get("tax_basis") or "").strip().lower() == "ht":
            excluded_amount_count += 1
            continue

        # Dedup rule 1: (compound_ref_key, winner_name)
        ck = str(raw.get("compound_ref_key") or "").strip().lower()
        wn = str(raw.get("winner_name") or "").strip().lower()
        dedup_key = f"{ck}|{wn}" if ck else str(raw.get("id") or len(dedup_seen))
        if dedup_key in dedup_seen:
            continue
        dedup_seen.add(dedup_key)

        if st_clean == "bdc" and is_non_company_winner(raw.get("winner_name") or ""):
            continue

        pub_dt = raw.get("published_at")
        if not isinstance(pub_dt, datetime):
            continue
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        dt_local = pub_dt.astimezone(MOROCCO_TZ)
        all_dates.append(dt_local)

        raw_amt = raw.get("amount_ttc")
        amt = float(raw_amt) if isinstance(raw_amt, (int, float, Decimal)) and not isinstance(raw_amt, bool) else 0.0
        if amt <= 0:
            excluded_amount_count += 1
            continue

        total_valid_status += 1
        b_raw = raw.get("buyer_name_raw") or ""
        b_key = raw.get("buyer_key")
        if not b_key:
            b_key = buyer_key_cache.get(b_raw)
            if b_key is None:
                b_key = strip_accents(b_raw).strip()
                buyer_key_cache[b_raw] = b_key
        region_norm = normalize_buyer_region(raw.get("buyer_region"), raw.get("buyer_city"), b_raw)
        w_key = raw.get("winner_key")
        if not w_key:
            w_raw = raw.get("winner_name") or ""
            w_key = winner_key_cache.get(w_raw)
            if w_key is None:
                w_key = str(company_group_key(w_raw) or wn).strip()
                winner_key_cache[w_raw] = w_key
        enriched = {
            **raw,
            "amount_ttc": amt,
            "dt_local": dt_local,
            "region": region_norm,
            "buyer_key": str(b_key),
            "winner_canon": str(w_key),
        }
        if w_start <= dt_local <= w_end:
            w_rows.append(enriched)
        elif eff_mode != "overall" and w_prev_start <= dt_local < w_start:
            w_prev_rows.append(enriched)

    # Coverage comparability check (Rule 6) & P99.5 outlier cap (Rule 3)
    w_amounts_sorted = sorted(r["amount_ttc"] for r in w_rows)
    p995_cap = _percentile(w_amounts_sorted, config.outlier_cap_percentile) if w_amounts_sorted else None

    min_db_dt = min(all_dates) if all_dates else None
    available_years = sorted({dt.year for dt in all_dates}, reverse=True) or [anchor_local.year]
    w_prev_coverage_ok = bool(
        eff_mode != "overall"
        and min_db_dt is not None
        and min_db_dt <= (w_prev_start + timedelta(days=45))
        and len(w_prev_rows) >= config.min_sample_size
    )
    history_2y_ok = bool(all_dates and (max(all_dates) - min(all_dates)).days >= 700)

    data_gaps: List[str] = []
    if excluded_amount_count > 0:
        data_gaps.append(f"{excluded_amount_count} attribution(s) sans montant positif ou HT exclue(s) des statistiques financières.")
    if eff_mode != "overall" and not w_prev_coverage_ok:
        data_gaps.append("Historique N-1 incomplet : la croissance annuelle et le momentum sont masqués (n/d) jusqu'au rattrapage complet.")
    if not history_2y_ok:
        data_gaps.append("Moins de 2 années complètes en base : l'indicateur de timing saisonnier est masqué.")

    quotes_known_w = sum(1 for r in w_rows if isinstance(r.get("devis_received_count"), int) and r["devis_received_count"] > 0)
    if w_rows and (quotes_known_w / len(w_rows)) < 0.50:
        q_pct_str = f"{(quotes_known_w / len(w_rows)) * 100.0:.1f}".replace(".", ",")
        data_gaps.append(f"Nombre de devis renseigné sur seulement {q_pct_str} % des marchés {st_clean.upper()} (probabilité/rentabilité masquée si absent).")

    regions_known_w = sum(1 for r in w_rows if r.get("region"))
    if w_rows and (regions_known_w / len(w_rows)) < 0.90:
        r_pct_str = f"{(regions_known_w / len(w_rows)) * 100.0:.1f}".replace(".", ",")
        data_gaps.append(f"Région acheteur connue pour {r_pct_str} % des attributions (déduite via ville acheteur).")

    # Bucket records by niche identity
    niche_w: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    niche_prev: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    niche_all_hist_dates: Dict[str, List[datetime]] = defaultdict(list)
    niche_labels: Dict[str, str] = {}
    unclassified_titles: List[str] = []
    unclassified_count = 0
    unclassified_v = 0.0

    sector_labels_cache: Dict[str, str] = {}
    segment_catalog = get_annexe4_segment_catalog() if lvl == "segment" else None
    segment_cache: Optional[Dict[Tuple[str, str, str], Tuple[str, str, bool]]] = {} if lvl == "segment" else None
    for r in w_rows:
        if lvl == "segment" and "_seg_identity" in r:
            nid, nlabel, is_unc = r["_seg_identity"]
        elif lvl == "sector" and "_sec_identity" in r:
            nid, nlabel, is_unc = r["_sec_identity"]
        else:
            nid, nlabel, is_unc = _resolve_niche_identity(r, lvl, sector_labels_cache, segment_catalog, segment_cache)
        niche_all_hist_dates[nid].append(r["dt_local"])
        if is_unc:
            unclassified_count += 1
            unclassified_v += r["amount_ttc"]
            unclassified_titles.append(str(r.get("title_raw") or ""))
            continue
        niche_labels[nid] = nlabel
        niche_w[nid].append(r)

    for r in w_prev_rows:
        if lvl == "segment" and "_seg_identity" in r:
            nid, nlabel, is_unc = r["_seg_identity"]
        elif lvl == "sector" and "_sec_identity" in r:
            nid, nlabel, is_unc = r["_sec_identity"]
        else:
            nid, nlabel, is_unc = _resolve_niche_identity(r, lvl, sector_labels_cache, segment_catalog, segment_cache)
        niche_all_hist_dates[nid].append(r["dt_local"])
        if is_unc:
            continue
        niche_labels.setdefault(nid, nlabel)
        niche_prev[nid].append(r)

    classified_v_total = sum(sum(r["amount_ttc"] for r in rows) for rows in niche_w.values())
    classified_count = sum(len(rows) for rows in niche_w.values())
    total_w_count = classified_count + unclassified_count
    classified_share = round(classified_count / total_w_count, 4) if total_w_count > 0 else 0.0
    unclassified_share = round(unclassified_count / total_w_count, 4) if total_w_count > 0 else 0.0

    # Ensure niches with live active offers appear in active mode even if historical window had 0 awards
    if eff_mode == "active" and active_offers_summary_by_niche:
        for a_nid, a_sum in active_offers_summary_by_niche.items():
            if int(a_sum.get("count") or 0) > 0 and a_nid not in niche_w:
                niche_w[a_nid] = []
                niche_labels.setdefault(a_nid, str(a_sum.get("niche_label") or a_nid))

    # Chronological month axis for W (bounded cleanly for overall / year modes)
    month_slots: List[Tuple[int, int]] = []
    if eff_mode == "overall":
        slot_start_dt = max(w_start, min_db_dt or anchor_local)
        max_slots = 24
    elif eff_mode == "year":
        slot_start_dt = w_start
        max_slots = 12
    else:
        slot_start_dt = w_start
        max_slots = win_m
    cur = slot_start_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end_m = w_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while cur <= end_m:
        month_slots.append((cur.year, cur.month))
        cur = cur.replace(year=cur.year + 1, month=1) if cur.month == 12 else cur.replace(month=cur.month + 1)
    if len(month_slots) > max_slots:
        month_slots = month_slots[-max_slots:]

    # 2. Compute per-niche K1..K17 base + profile stats
    raw_niches: List[Dict[str, Any]] = []
    match_award_fn = _compile_profile_matcher(profile)
    p_geo = getattr(getattr(profile, "macro_filters", None), "geographic_coverage", None) or {}
    pref_regions_norm = {strip_accents(str(x)).strip() for x in (p_geo.get("preferred_regions") or []) if x}

    for nid, rows_w in niche_w.items():
        n_s = len(rows_w)
        v_s = sum(r["amount_ttc"] for r in rows_w)
        v_capped = sum(min(r["amount_ttc"], p995_cap) if p995_cap else r["amount_ttc"] for r in rows_w)
        share_s = (v_s / classified_v_total) if classified_v_total > 0 else 0.0

        amts_sorted = sorted(r["amount_ttc"] for r in rows_w)
        p25 = _percentile(amts_sorted, 0.25)
        p50 = _percentile(amts_sorted, 0.50)
        p75 = _percentile(amts_sorted, 0.75)

        # K5 + K6: Addressable volume & profile fit (Offres matcher + ticket band + region)
        kw_match_count = 0
        addr_amounts: List[float] = []
        addr_capped_sum = 0.0
        for r in rows_w:
            kw_ok, band_ok, reg_ok = match_award_fn(r)
            if kw_ok:
                kw_match_count += 1
                if band_ok and reg_ok:
                    addr_amounts.append(r["amount_ttc"])
                    addr_capped_sum += min(r["amount_ttc"], p995_cap) if p995_cap else r["amount_ttc"]
        addr_sorted = sorted(addr_amounts)
        v_addr = round(sum(addr_amounts), 2)
        n_addr = len(addr_amounts)
        p50_addr = _percentile(addr_sorted, 0.50)
        fit_score = round(kw_match_count / n_s, 4) if n_s > 0 else 0.0
        addr_share = round(v_addr / v_s, 4) if v_s > 0 else 0.0

        # K7: Growth & Momentum
        rows_prev = niche_prev.get(nid, [])
        n_prev = len(rows_prev)
        v_prev = sum(r["amount_ttc"] for r in rows_prev)
        growth_v: Optional[float] = None
        growth_n: Optional[float] = None
        growth_label: Optional[str] = "n/d"
        momentum: Optional[float] = None
        if w_prev_coverage_ok:
            if v_prev == 0 and n_prev == 0:
                growth_label = "nouveau"
            elif n_prev < config.min_sample_size:
                growth_label = "n/d"
            else:
                growth_v = round((v_s - v_prev) / v_prev, 4) if v_prev > 0 else None
                growth_n = round((n_s - n_prev) / n_prev, 4) if n_prev > 0 else None
                growth_label = None
                n_3m = sum(1 for r in rows_w if r["dt_local"] >= w_3m_start)
                n_prev_3m = sum(1 for r in rows_prev if w_prev_3m_start <= r["dt_local"] <= w_prev_3m_end)
                if n_prev_3m >= 10:
                    momentum = round((n_3m / n_prev_3m) - 1.0, 4)

        # K8 & K9: Quotes count (Q50, mean) & baseline probability p0
        devis_vals = sorted(int(r["devis_received_count"]) for r in rows_w if isinstance(r.get("devis_received_count"), int) and r["devis_received_count"] > 0)
        q50 = round(float(median(devis_vals)), 1) if len(devis_vals) >= 5 else None
        q_mean = round(sum(devis_vals) / len(devis_vals), 1) if len(devis_vals) >= 5 else None
        p0 = round(1.0 / max(q50, 1.0), 6) if q50 is not None else None

        # K10: Winner concentration (HHI, CR3, CR10)
        winner_vols: Dict[str, float] = defaultdict(float)
        winner_cnts: Counter[str] = Counter()
        winner_display: Dict[str, str] = {}
        for r in rows_w:
            wk = r["winner_canon"]
            if not wk or is_non_company_winner(r.get("winner_name") or ""):
                continue
            winner_vols[wk] += r["amount_ttc"]
            winner_cnts[wk] += 1
            winner_display.setdefault(wk, str(r.get("winner_name") or wk).strip())

        n_winners = len(winner_vols)
        v_named = sum(winner_vols.values())
        hhi: Optional[float] = None
        cr3: Optional[float] = None
        cr10: Optional[float] = None
        conc_label: Optional[str] = None
        if v_named > 0 and n_winners > 0:
            ranked_w = sorted(winner_vols.items(), key=lambda kv: -kv[1])
            hhi_val = sum(((100.0 * (vol / v_named)) ** 2) for _, vol in ranked_w)
            hhi = round(hhi_val, 1)
            cr3 = round(sum(vol for _, vol in ranked_w[:3]) / v_named, 4)
            cr10 = round(sum(vol for _, vol in ranked_w[:10]) / v_named, 4)
            conc_label = "Fragmenté" if hhi_val < 1500 else ("Modéré" if hhi_val <= 2500 else "Concentré")
            top_winners = [
                {"id": wk, "name": winner_display[wk], "v": round(vol, 2), "n": int(winner_cnts[wk])}
                for wk, vol in ranked_w[:5]
            ]
        else:
            top_winners = []

        # K11: Captive share (buyer-niche pairs over W union W_prev: >= 5 awards & top winner >= 60% volume)
        buyer_all_pairs: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"cnt": 0, "vol": 0.0, "winners": defaultdict(float)})
        buyer_w_vols: Dict[str, float] = defaultdict(float)
        buyer_w_cnts: Counter[str] = Counter()
        buyer_display: Dict[str, str] = {}
        for r in list(rows_w) + list(rows_prev):
            bk = r["buyer_key"]
            if not bk:
                continue
            ent = buyer_all_pairs[bk]
            ent["cnt"] += 1
            ent["vol"] += r["amount_ttc"]
            wk = r["winner_canon"]
            if wk:
                ent["winners"][wk] += r["amount_ttc"]
        for r in rows_w:
            bk = r["buyer_key"]
            if not bk:
                continue
            buyer_w_vols[bk] += r["amount_ttc"]
            buyer_w_cnts[bk] += 1
            buyer_display.setdefault(bk, str(r.get("buyer_name_raw") or bk).strip())

        captive_vol_w = 0.0
        for bk, pair in buyer_all_pairs.items():
            if pair["cnt"] >= config.captive_min_awards and pair["vol"] > 0 and pair["winners"]:
                top_w_vol = max(pair["winners"].values())
                if (top_w_vol / pair["vol"]) >= config.captive_top_share:
                    captive_vol_w += buyer_w_vols.get(bk, 0.0)
        captive_share = round(min(1.0, captive_vol_w / v_s), 4) if v_s > 0 else None
        captive_label = (
            None
            if captive_share is None
            else ("faible" if captive_share < 0.15 else ("moyenne" if captive_share <= 0.35 else "élevée"))
        )

        # K12: Recurring demand
        active_buyers = len(buyer_w_cnts)
        repeat_buyers = sum(1 for cnt in buyer_w_cnts.values() if cnt >= config.repeat_buyer_min_awards)
        repeat_buyer_rate = round(repeat_buyers / active_buyers, 4) if active_buyers > 0 else None
        ranked_buyers = sorted(buyer_w_vols.items(), key=lambda kv: -kv[1])
        top10_buyer_share = round(sum(v for _, v in ranked_buyers[:10]) / v_s, 4) if v_s > 0 and ranked_buyers else None
        top_buyers = [
            {"id": bk, "name": buyer_display[bk], "v": round(vol, 2), "n": int(buyer_w_cnts[bk])}
            for bk, vol in ranked_buyers[:5]
        ]

        # K13: Monthly distribution + Regularity R = clip(1 - CV, 0, 1)
        m_counts_w: Dict[Tuple[int, int], int] = Counter()
        m_vols_w: Dict[Tuple[int, int], float] = defaultdict(float)
        m_counts_prev: Dict[Tuple[int, int], int] = Counter()
        for r in rows_w:
            ym = (r["dt_local"].year, r["dt_local"].month)
            m_counts_w[ym] += 1
            m_vols_w[ym] += r["amount_ttc"]
        for r in rows_prev:
            m_counts_prev[(r["dt_local"].year, r["dt_local"].month)] += 1

        monthly_series: List[Dict[str, Any]] = []
        month_ns: List[int] = []
        month_short = ["Jan", "Fév", "Mar", "Avr", "Mai", "Juin", "Juil", "Août", "Sep", "Oct", "Nov", "Déc"]
        for yr, mo in month_slots:
            cnt_m = int(m_counts_w.get((yr, mo), 0))
            vol_m = round(float(m_vols_w.get((yr, mo), 0.0)), 2)
            cnt_p = int(m_counts_prev.get((yr - 1, mo), 0)) if w_prev_coverage_ok else None
            monthly_series.append({
                "month": f"{yr}-{mo:02d}",
                "label": month_short[mo - 1],
                "n": cnt_m,
                "v": vol_m,
                "n_prev": cnt_p,
            })
            month_ns.append(cnt_m)

        regularity: Optional[float] = None
        if month_ns:
            mean_n = sum(month_ns) / len(month_ns)
            if mean_n > 0:
                cv = pstdev(month_ns) / mean_n
                regularity = round(max(0.0, min(1.0, 1.0 - cv)), 4)

        # K14: Viability per bid (profile addressable median + market fallback median for intrinsic health checks)
        viability = compute_viability(
            q50=q50,
            p50_addr=p50_addr,
            margin=eff_margin,
            hours_per_bid=eff_hours,
            hourly_cost=eff_hourly_cost,
            fit_uplift=eff_uplift,
        )
        market_viability = (
            viability
            if p50_addr is not None
            else compute_viability(
                q50=q50,
                p50_addr=p50,
                margin=eff_margin,
                hours_per_bid=eff_hours,
                hourly_cost=eff_hourly_cost,
                fit_uplift=eff_uplift,
            )
        )

        # K15: Confidence
        conf_val = round(min(1.0, n_s / float(config.confidence_full_n)), 4)
        if conf_val >= 1.0 and n_addr >= config.confidence_high_addr_n:
            conf_label = "Haute"
        elif conf_val >= config.confidence_medium_threshold:
            conf_label = "Moyenne"
        else:
            conf_label = "Faible"

        # K16: Timing (light, hidden if < 2y)
        timing = _compute_timing_state(niche_all_hist_dates[nid], anchor_local) if history_2y_ok else None

        # K17: Regions breakdown
        reg_vols: Dict[str, float] = defaultdict(float)
        my_reg_v = 0.0
        for r in rows_w:
            reg = r.get("region")
            if reg:
                reg_vols[reg] += r["amount_ttc"]
                if pref_regions_norm and strip_accents(reg) in pref_regions_norm:
                    my_reg_v += r["amount_ttc"]
        regions_out = [
            {"region": reg, "share": round(vol / v_s, 4) if v_s > 0 else 0.0}
            for reg, vol in sorted(reg_vols.items(), key=lambda kv: -kv[1])[:3]
        ]
        my_regions_share = round(my_reg_v / v_s, 4) if (v_s > 0 and pref_regions_norm and reg_vols) else None

        act_sum = (active_offers_summary_by_niche or {}).get(nid) or {}
        act_count = int(act_sum.get("count") if "count" in act_sum else ((active_offers_by_niche or {}).get(nid, 0)))
        act_urgent = int(act_sum.get("urgent_72h_count") or 0)
        act_go = int(act_sum.get("go_count") or 0)
        act_consider = int(act_sum.get("consider_count") or 0)
        act_avg_score = act_sum.get("avg_score")
        act_buyers = int(act_sum.get("active_buyers_count") or 0)
        raw_est_vol = act_sum.get("estimated_volume_mad")
        if raw_est_vol is not None and float(raw_est_vol) > 0:
            est_vol_mad: Optional[float] = round(float(raw_est_vol), 2)
            est_source = str(act_sum.get("estimation_source") or ("ao_estimation" if st_clean == "ao" else "published_estimation"))
        else:
            p50_ref = p50_addr or p50
            if p50_ref and p50_ref > 0 and act_count > 0:
                est_vol_mad = round(float(p50_ref) * act_count, 2)
                est_source = "bdc_p50_estimate" if st_clean == "bdc" else "p50_estimate"
            else:
                est_vol_mad = None
                est_source = "none"

        raw_niches.append({
            "id": nid,
            "label": niche_labels.get(nid, nid),
            "ranked": n_s >= config.min_sample_size,
            "confidence": conf_label,
            "confidence_score": conf_val,
            "timing": timing,
            "kpis": {
                "v": round(v_s, 2),
                "v_capped": round(v_capped, 2),
                "n": n_s,
                "share": round(share_s, 4),
                "p25": p25,
                "p50": p50,
                "p75": p75,
                "v_addr": v_addr,
                "v_addr_capped": round(addr_capped_sum, 2),
                "n_addr": n_addr,
                "p50_addr": p50_addr,
                "addressable_share": addr_share,
                "fit": fit_score,
                "growth_v": growth_v,
                "growth_n": growth_n,
                "growth_label": growth_label,
                "momentum": momentum,
                "q50": q50,
                "q_mean": q_mean,
                "p0": p0,
                "hhi": hhi,
                "cr3": cr3,
                "cr10": cr10,
                "n_winners": n_winners,
                "concentration_label": conc_label,
                "captive_share": captive_share,
                "captive_label": captive_label,
                "active_buyers": active_buyers,
                "repeat_buyer_rate": repeat_buyer_rate,
                "top10_buyer_share": top10_buyer_share,
                "dependency_risk": bool(top10_buyer_share is not None and top10_buyer_share > 0.60),
                "regularity": regularity,
                "my_regions_share": my_regions_share,
                "viability": viability,
            },
            "monthly": monthly_series,
            "histogram": _build_ticket_histogram(amts_sorted, is_ao=(st_clean == "ao")),
            "top_buyers": top_buyers,
            "top_winners": top_winners,
            "regions": regions_out,
            "_g_adj": (growth_v * min(1.0, n_prev / 100.0)) if (growth_v is not None and n_prev > 0) else None,
            "_market_v_ratio": market_viability.get("ratio"),
            "active_offers_count": act_count,
            "active_summary": {
                "count": act_count,
                "urgent_72h_count": act_urgent,
                "go_count": act_go,
                "consider_count": act_consider,
                "avg_score": round(float(act_avg_score), 1) if act_avg_score is not None else None,
                "estimated_volume_mad": est_vol_mad,
                "estimation_source": est_source,
                "active_buyers_count": act_buyers,
            },
        })

    # 3. Cross-niche percentile ranking & Opportunity Score across ALL ranked niches (N >= 30)
    ranked_pool = [n for n in raw_niches if n["ranked"]]
    pct_v_addr = _pct_ranks([n["kpis"]["v_addr_capped"] for n in ranked_pool])
    pct_v_total = _pct_ranks([n["kpis"]["v_capped"] for n in ranked_pool])
    pct_q50 = _pct_ranks([n["kpis"]["q50"] for n in ranked_pool])
    pct_hhi = _pct_ranks([n["kpis"]["hhi"] for n in ranked_pool])
    pct_captive = _pct_ranks([n["kpis"]["captive_share"] for n in ranked_pool])
    pct_g_adj = _pct_ranks([n["_g_adj"] for n in ranked_pool])

    profile_cats, profile_prests, profile_terms = _build_profile_domain_matcher(profile)
    os_raw_list: List[float] = []
    os_mkt_raw_list: List[float] = []
    for idx, niche in enumerate(ranked_pool):
        k = niche["kpis"]
        s_size = float(pct_v_addr[idx] if pct_v_addr[idx] is not None else 0.5)
        s_size_mkt = float(pct_v_total[idx] if pct_v_total[idx] is not None else 0.5)

        q_comp = (1.0 - float(pct_q50[idx])) if pct_q50[idx] is not None else 0.5
        hhi_comp = (1.0 - float(pct_hhi[idx])) if pct_hhi[idx] is not None else 0.5
        cap_comp = (1.0 - float(pct_captive[idx])) if pct_captive[idx] is not None else 0.5
        s_access = (
            config.access_w_quotes * q_comp
            + config.access_w_hhi * hhi_comp
            + config.access_w_captive * cap_comp
        )

        aligned = _is_niche_domain_aligned(
            niche["id"],
            niche["label"],
            lvl,
            profile,
            profile_cats,
            profile_prests,
            profile_terms,
            segment_catalog=segment_catalog,
        )
        eff_fit = max(float(k["fit"]), 0.30) if (profile is not None and aligned) else float(k["fit"])
        s_fit = min(1.0, eff_fit / config.fit_saturation_ratio)
        s_growth = float(pct_g_adj[idx] if pct_g_adj[idx] is not None else 0.5)
        rep = float(k["repeat_buyer_rate"] if k["repeat_buyer_rate"] is not None else 0.5)
        reg = float(k["regularity"] if k["regularity"] is not None else 0.5)
        s_recur = 0.5 * rep + 0.5 * reg

        # Personalized score (with fit & addressable size) vs intrinsic market health (fit-agnostic)
        os_raw = 100.0 * (
            config.w_size * s_size
            + config.w_access * s_access
            + config.w_fit * s_fit
            + config.w_growth * s_growth
            + config.w_recur * s_recur
        )
        os_mkt_raw = 100.0 * (
            0.375 * s_size_mkt
            + 0.3125 * s_access
            + 0.1875 * s_growth
            + 0.125 * s_recur
        )
        attract = (
            config.attract_w_size * s_size
            + config.attract_w_growth * s_growth
            + config.attract_w_recur * s_recur
        )
        niche["subscores"] = {
            "size": round(s_size, 4),
            "access": round(s_access, 4),
            "fit": round(s_fit, 4),
            "growth": round(s_growth, 4),
            "recur": round(s_recur, 4),
        }
        niche["_os_raw"] = os_raw
        niche["_os_mkt_raw"] = os_mkt_raw
        niche["_eff_fit"] = eff_fit
        niche["_domain_aligned"] = aligned
        niche["matrix"] = {
            "x_accessibility": round(s_access * 100.0, 1),
            "y_attractiveness": round(attract * 100.0, 1),
            "bubble_v_addr": k["v_addr"],
        }
        os_raw_list.append(os_raw)
        os_mkt_raw_list.append(os_mkt_raw)

    median_os_raw = float(median(os_raw_list)) if os_raw_list else 50.0
    median_os_mkt_raw = float(median(os_mkt_raw_list)) if os_mkt_raw_list else 50.0
    for niche in raw_niches:
        if not niche["ranked"]:
            niche["score"] = None
            niche["verdict"] = "Données insuffisantes"
            niche["verdict_reason"] = "Échantillon < 30 attributions sur la période"
            niche["verdict_alignment"] = "unknown"
            niche["subscores"] = None
            niche["matrix"] = None
        else:
            conf_w = float(niche["confidence_score"])
            os_val = round(conf_w * niche["_os_raw"] + (1.0 - conf_w) * median_os_raw, 1)
            os_market = round(conf_w * niche["_os_mkt_raw"] + (1.0 - conf_w) * median_os_mkt_raw, 1)
            niche["score"] = os_val
            k = niche["kpis"]
            s_fit = niche["subscores"]["fit"]
            eff_fit = float(niche.get("_eff_fit") or k["fit"])
            aligned = bool(niche.get("_domain_aligned"))
            v_ratio = k["viability"]["ratio"]
            mkt_v_ratio = niche.get("_market_v_ratio")
            eff_v_ratio = v_ratio if (v_ratio is not None and k["n_addr"] >= 5) else mkt_v_ratio
            conf_lvl = niche["confidence"]
            g_v = k["growth_v"]
            cap_val = k.get("captive_share")
            cr3_val = k.get("cr3")
            hhi_val = k.get("hhi")
            q50_val = k.get("q50")

            is_toxic_roi = bool(eff_v_ratio is not None and eff_v_ratio < config.avoid_min_viability)
            is_toxic_captive = bool(cap_val is not None and cap_val >= config.avoid_max_captive)
            is_toxic_oligo = bool(cr3_val is not None and cr3_val >= config.avoid_max_cr3 and hhi_val is not None and hhi_val >= config.avoid_high_hhi)
            is_toxic_qwar = bool(q50_val is not None and q50_val >= 20 and (eff_v_ratio is None or eff_v_ratio < 0.85))
            is_toxic = is_toxic_roi or is_toxic_captive or is_toxic_oligo or is_toxic_qwar

            is_pref_region = bool(
                lvl == "region"
                and pref_regions_norm
                and strip_accents(niche.get("label") or "") in pref_regions_norm
            )
            has_profile_traction = bool(
                profile is None
                or aligned
                or eff_fit >= 0.15
                or (lvl == "region" and (k["n_addr"] >= 5 or is_pref_region))
            )
            fit_too_low_for_sector = bool(
                profile is not None
                and lvl != "region"
                and s_fit < config.avoid_min_fit
                and not aligned
            )

            # Balanced Verdict Decision Matrix:
            # 1) "À éviter" = genuine economic/competitive toxicity OR weak market (never merely healthy out-of-profile!)
            if is_toxic or os_market < config.avoid_min_os or (fit_too_low_for_sector and os_market < config.explore_min_market_os):
                niche["verdict"] = "À éviter"
                if is_toxic_roi:
                    niche["verdict_reason"] = "Rentabilité attendue négative vs coût d’offre"
                elif is_toxic_captive:
                    niche["verdict_reason"] = "Marché fortement captif (acheteurs verrouillés)"
                elif is_toxic_oligo:
                    niche["verdict_reason"] = "Concurrence concentrée (oligopole)"
                elif is_toxic_qwar:
                    niche["verdict_reason"] = "Guerre de devis (≥ 20 offres/avis)"
                elif fit_too_low_for_sector:
                    niche["verdict_reason"] = "Hors profil & attractivité marché limitée"
                else:
                    niche["verdict_reason"] = "Faible volume et accès difficile"
            # 2) "Prioriser" = strong overall score + profitable + core alignment + sufficient confidence
            elif (
                (os_val >= config.prioritize_min_os or (aligned and os_market >= 62.0))
                and (eff_v_ratio is None or eff_v_ratio >= config.prioritize_min_viability)
                and (eff_fit >= config.prioritize_min_fit or (lvl == "region" and (k["n_addr"] >= 10 or is_pref_region)))
                and conf_lvl in ("Moyenne", "Haute")
            ):
                niche["verdict"] = "Prioriser"
                niche["verdict_reason"] = "Cœur de métier · Rentable & accessible"
            # 3) "Explorer" = emerging growth, accessible core segment, OR healthy open diversification market
            elif (
                os_val >= config.explore_min_os
                or (g_v is not None and g_v >= config.explore_min_growth and conf_lvl in ("Moyenne", "Haute"))
                or (aligned and (eff_v_ratio is None or eff_v_ratio >= 0.70))
                or (lvl == "region" and (k["n_addr"] >= 5 or is_pref_region) and os_market >= 45.0)
                or (not is_toxic and os_market >= 60.0)
            ):
                niche["verdict"] = "Explorer"
                if fit_too_low_for_sector:
                    niche["verdict_reason"] = "Diversification · Marché sain hors profil actuel"
                elif g_v is not None and g_v >= config.explore_min_growth:
                    niche["verdict_reason"] = "Forte dynamique de croissance (+15 %+)"
                elif aligned:
                    niche["verdict_reason"] = "Segment cœur de métier à tester"
                else:
                    niche["verdict_reason"] = "Opportunité ouverte à qualifier"
            else:
                niche["verdict"] = "Surveiller"
                niche["verdict_reason"] = (
                    "Marché hors profil tiède à suivre"
                    if fit_too_low_for_sector
                    else "Concurrence ou marge modérée · À suivre"
                )

            niche["verdict_alignment"] = "core" if has_profile_traction else "diversification"

        niche.pop("_os_raw", None)
        niche.pop("_os_mkt_raw", None)
        niche.pop("_eff_fit", None)
        niche.pop("_domain_aligned", None)
        niche.pop("_market_v_ratio", None)
        niche.pop("_g_adj", None)
        niche["kpis"].pop("v_capped", None)
        niche["kpis"].pop("v_addr_capped", None)

    # In `active` mode: filter to open niches, score by immediate active potential, and sort
    if eff_mode == "active":
        active_pool = [n for n in raw_niches if int(n.get("active_offers_count") or 0) > 0]
        if active_pool:
            pct_act_cnt = _pct_ranks([float(n["active_summary"]["count"]) for n in active_pool])
            pct_act_vol = _pct_ranks([float(n["active_summary"].get("estimated_volume_mad") or 0.0) for n in active_pool])
            for a_idx, n in enumerate(active_pool):
                asum = n["active_summary"]
                cnt = int(asum["count"] or 0)
                go_cnt = int(asum["go_count"] or 0)
                con_cnt = int(asum["consider_count"] or 0)
                urg_cnt = int(asum["urgent_72h_count"] or 0)
                avg_sc = asum.get("avg_score")

                aligned_act = _is_niche_domain_aligned(
                    n["id"],
                    n["label"],
                    lvl,
                    profile,
                    profile_cats,
                    profile_prests,
                    profile_terms,
                    segment_catalog=segment_catalog,
                )
                s_cnt = float(pct_act_cnt[a_idx] if pct_act_cnt[a_idx] is not None else 0.5)
                s_vol = float(pct_act_vol[a_idx] if pct_act_vol[a_idx] is not None else 0.35)
                if avg_sc is not None:
                    go_ratio = min(1.0, (go_cnt + 0.4 * con_cnt) / max(1.0, float(cnt)))
                    s_fit_live = min(1.0, 0.65 * (float(avg_sc) / 100.0) + 0.35 * go_ratio + (0.12 if aligned_act else 0.0))
                else:
                    hist_fit = float((n.get("kpis") or {}).get("fit") or 0.0)
                    s_fit_live = max(hist_fit, 0.72 if aligned_act else hist_fit)
                s_urg = min(1.0, urg_cnt / 4.0)

                act_score = round(100.0 * (0.35 * s_cnt + 0.35 * s_fit_live + 0.15 * s_urg + 0.15 * s_vol), 1)
                n["historical_score"] = n.get("score")
                n["ranked"] = True
                n["score"] = act_score
                if go_cnt >= 1 or (avg_sc is not None and avg_sc >= 70) or (aligned_act and (urg_cnt >= 1 or cnt >= 3)):
                    n["verdict"] = "Prioriser"
                    n["verdict_reason"] = (
                        f"{go_cnt} offre(s) pertinente(s) · {urg_cnt} urgente(s) <72h"
                        if (go_cnt > 0 or urg_cnt > 0)
                        else f"{cnt} avis/AO ouverts alignés sur votre secteur"
                    )
                elif cnt >= 3 or (avg_sc is not None and avg_sc >= 50) or aligned_act:
                    n["verdict"] = "Explorer"
                    n["verdict_reason"] = (
                        f"{cnt} offre(s) ouverte(s) · {urg_cnt} urgente(s) <72h"
                        if urg_cnt > 0
                        else f"{cnt} offre(s) ouverte(s) à qualifier"
                    )
                else:
                    n["verdict"] = "Surveiller"
                    n["verdict_reason"] = f"{cnt} offre(s) ouverte(s)"
                n["verdict_alignment"] = "core" if (aligned_act or go_cnt > 0 or (avg_sc is not None and avg_sc >= 60)) else "diversification"
                n["subscores"] = {
                    "size": round(s_cnt, 4),
                    "access": round(s_urg, 4),
                    "fit": round(s_fit_live, 4),
                    "growth": round(s_vol, 4),
                    "recur": round(min(1.0, float(asum.get("active_buyers_count") or 0) / 10.0), 4),
                }
        raw_niches = active_pool
        raw_niches.sort(
            key=lambda x: (
                float(x["score"] or 0.0),
                int(x["active_summary"].get("go_count") or 0),
                int(x["active_summary"].get("urgent_72h_count") or 0),
                int(x.get("active_offers_count") or 0),
            ),
            reverse=True,
        )
    else:
        # Sort ranked first (by score desc, then v_addr desc), insufficient data at bottom
        raw_niches.sort(
            key=lambda x: (
                1 if x["ranked"] else 0,
                float(x["score"] or -1.0),
                float(x["kpis"]["v_addr"] or 0.0),
                x["kpis"]["n"],
            ),
            reverse=True,
        )

    # Apply scope / search filter without losing full market score context
    filtered_niches = raw_niches
    if scp == "profile" and profile is not None:
        prof_id = getattr(profile, "profile_id", None)
        scoped = [
            n for n in raw_niches
            if (prof_id and n["id"] == prof_id)
            or n.get("verdict_alignment") == "core"
            or (n["kpis"]["fit"] >= 0.05)
            or (n["kpis"]["n_addr"] >= 3)
            or (eff_mode == "active" and int((n.get("active_summary") or {}).get("go_count") or 0) > 0)
        ]
        if scoped:
            filtered_niches = scoped

    if search_query and search_query.strip():
        q_norm = strip_accents(search_query.strip())
        filtered_niches = [
            n for n in filtered_niches
            if q_norm in strip_accents(n["label"])
            or any(q_norm in strip_accents(b["name"]) for b in n["top_buyers"])
            or any(q_norm in strip_accents(w["name"]) for w in n["top_winners"])
        ]

    # Assign 1-based ranks & attach deep-link CTAs for ranked/filtered niches
    resolved_pid = getattr(profile, "profile_id", None) or "all"
    r_idx = 0
    for n in filtered_niches:
        if n["ranked"]:
            r_idx += 1
            n["rank"] = r_idx
        else:
            n["rank"] = None
        nav_n = _build_niche_offer_url(
            n["id"],
            st_clean,
            resolved_pid,
            level=lvl,
            niche_label=n.get("label"),
        )
        cnt_n = int(n.get("active_offers_count") or 0)
        n["cta"] = {
            "label": f"Voir les {cnt_n} offres actives" if cnt_n > 0 else "Voir les offres actives",
            "target": nav_n["target"],
            "filters": nav_n["filters"],
        }

    # 4. Decision Brief (Deterministic, up to 3 cards: priority | rising | trap)
    brief = _build_decision_brief(
        filtered_niches,
        source_type=st_clean,
        window_months=win_m,
        mode=eff_mode,
        year=target_year,
        profile_id=resolved_pid,
        level=lvl,
    )

    return {
        "meta": {
            "type": st_clean,
            "mode": eff_mode,
            "year": target_year,
            "available_years": available_years,
            "window": win_m,
            "level": lvl,
            "scope": scp,
            "generated_at": anchor_utc.isoformat(),
            "classified_share": classified_share,
            "unclassified_share": unclassified_share,
            "unclassified_count": unclassified_count,
            "excluded_amount_count": excluded_amount_count,
            "total_awards_window": total_w_count,
            "reliability": round(classified_share * 100.0, 1) if total_w_count > 0 else 0.0,
            "profile_id": resolved_pid,
            "profile_name": getattr(profile, "profile_name", None) or "Tous les secteurs",
            "margin_pct": round(eff_margin * 100.0, 1),
            "hours_per_bid": eff_hours,
            "hourly_cost_mad": eff_hourly_cost,
            "p995_cap": p995_cap,
            "has_prev_window": w_prev_coverage_ok,
            "has_2y_history": history_2y_ok,
        },
        "brief": brief,
        "niches": filtered_niches,
        "unclassified_clusters": extract_unclassified_clusters(unclassified_titles, limit=8),
        "data_gaps": data_gaps,
    }


def _fmt_mad_fr(val: Optional[float]) -> str:
    if val is None or val <= 0:
        return "—"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f}".replace(".", ",") + " M DH"
    if val >= 1_000:
        return f"{round(val / 1_000):,} k DH".replace(",", " ")
    return f"{round(val):,} DH".replace(",", " ")


def _build_niche_offer_url(
    niche_id: str,
    source_type: str,
    profile_id: str,
    level: str = "sector",
    niche_label: Optional[str] = None,
) -> Dict[str, Any]:
    if level == "segment" and niche_id:
        return {
            "target": build_clean_offers_url(source_type=source_type, segment_code=niche_id),
            "filters": {"profile": "all", "source_type": source_type, "segment": niche_id, "status_filter": "open"},
        }
    if level == "region" and (niche_label or niche_id):
        reg_val = niche_label or niche_id
        return {
            "target": build_clean_offers_url(source_type=source_type, region=reg_val),
            "filters": {"profile": "all", "source_type": source_type, "region": reg_val, "status_filter": "open"},
        }
    if level == "category" and (niche_label or niche_id):
        cat_val = niche_label or niche_id
        return {
            "target": build_clean_offers_url(source_type=source_type, category=cat_val),
            "filters": {"profile": "all", "source_type": source_type, "category": cat_val, "status_filter": "open"},
        }
    target_profile = niche_id if (level == "sector" and niche_id and niche_id != "autre") else (profile_id or "all")
    return {
        "target": build_clean_offers_url(source_type=source_type, profile_id=target_profile),
        "filters": {"profile": target_profile, "source_type": source_type, "sector": niche_id, "status_filter": "open"},
    }


def _build_decision_brief(
    niches: Sequence[Dict[str, Any]],
    *,
    source_type: str,
    window_months: int,
    mode: str = "rolling",
    year: Optional[int] = None,
    profile_id: str,
    level: str = "sector",
) -> List[Dict[str, Any]]:
    """Generates up to 3 deterministic brief cards (`priority`, `rising`, `trap`) without duplicates."""
    ranked = [n for n in niches if n.get("ranked")]
    if not ranked:
        return []

    brief: List[Dict[str, Any]] = []
    used_ids: set[str] = set()
    period_txt = (
        "sur tout l'historique"
        if mode == "overall"
        else (f"en {year}" if mode == "year" and year else f"sur {window_months} mois")
    )

    def _make_text(n: Dict[str, Any], prefix: str = "", extra_driver: str = "") -> str:
        k = n["kpis"]
        if mode == "active":
            asum = n.get("active_summary") or {}
            cnt = int(asum.get("count") or n.get("active_offers_count") or 0)
            urg = int(asum.get("urgent_72h_count") or 0)
            go_c = int(asum.get("go_count") or 0)
            est_str = _fmt_mad_fr(asum.get("estimated_volume_mad"))
            parts = [f"{cnt} {source_type.upper()} ouvert(s)"]
            if go_c > 0:
                parts.append(f"{go_c} pertinent(s)")
            if urg > 0:
                parts.append(f"{urg} urgent(s) <72h")
            if est_str != "—":
                parts.append(f"volume estimé {est_str}")
            base = f"{prefix}{n['label']} : {', '.join(parts)}."
            return f"{base} {extra_driver}" if extra_driver else f"{base} Priorité : {n['verdict']}."

        v_str = _fmt_mad_fr(k["v"])
        p50_str = _fmt_mad_fr(k["p50"])
        q50_part = f", {int(round(k['q50']))} devis typiques" if k.get("q50") is not None else ""
        if k.get("growth_v") is not None:
            g_pct = round(k["growth_v"] * 100.0, 1)
            sign = "+" if g_pct >= 0 else ""
            g_part = f", {sign}{str(g_pct).replace('.', ',')} % vs N-1"
        elif k.get("growth_label"):
            g_part = f", tendance {k['growth_label']}"
        else:
            g_part = ""
        head = f"{prefix}{n['label']}"
        base = (
            f"{head} : {k['n']} attributions {period_txt}, "
            f"{v_str}, montant médian {p50_str}{q50_part}{g_part}."
        )
        if extra_driver:
            return f"{base} {extra_driver}"
        return f"{base} Verdict : {n['verdict']}."

    def _make_chips(n: Dict[str, Any]) -> List[Dict[str, str]]:
        k = n["kpis"]
        chips: List[Dict[str, str]] = []
        if mode == "active":
            asum = n.get("active_summary") or {}
            cnt = int(asum.get("count") or n.get("active_offers_count") or 0)
            urg = int(asum.get("urgent_72h_count") or 0)
            est_str = _fmt_mad_fr(asum.get("estimated_volume_mad"))
            if cnt > 0:
                chips.append({"label": f"{cnt} {source_type.upper()} ouvert(s)", "tone": "neutral"})
            if urg > 0:
                chips.append({"label": f"{urg} urgent(s) <72h", "tone": "amber"})
            if est_str != "—":
                chips.append({"label": f"Vol. est. {est_str}", "tone": "slate"})
            return chips
        if k.get("n"):
            chips.append({"label": f"{int(k['n'])} attrib. {period_txt}", "tone": "neutral"})
        if k.get("growth_v") is not None:
            g_pct = round(float(k["growth_v"]) * 100.0, 1)
            sign = "+" if g_pct >= 0 else ""
            chips.append({"label": f"{sign}{str(g_pct).replace('.', ',')} % vs N-1", "tone": "emerald" if g_pct >= 0 else "rose"})
        if k.get("q50") is not None:
            q_val = int(round(float(k["q50"])))
            chips.append({"label": f"{q_val} devis typ.", "tone": "rose" if q_val >= 10 else ("amber" if q_val >= 6 else "slate")})
        return chips

    def _cta(n: Dict[str, Any]) -> Dict[str, Any]:
        nav = _build_niche_offer_url(
            n["id"],
            source_type,
            profile_id,
            level=level,
            niche_label=n.get("label"),
        )
        cnt = int(n.get("active_offers_count") or 0)
        lbl = f"Voir les {cnt} offres actives" if cnt > 0 else "Voir les offres actives"
        return {"label": lbl, "target": nav["target"], "filters": nav["filters"]}

    # 1. Priorité: highest OS among Prioriser (fallback Explorer)
    pri = next((n for n in ranked if n["verdict"] == "Prioriser"), None)
    if pri is None:
        pri = next((n for n in ranked if n["verdict"] == "Explorer"), ranked[0] if ranked else None)
    if pri is not None:
        used_ids.add(pri["id"])
        k = pri["kpis"]
        pri_drivers: List[str] = []
        if k.get("captive_share") is not None:
            open_pct = max(0, round((1.0 - float(k["captive_share"])) * 100))
            pri_drivers.append(f"{open_pct} % acheteurs ouverts")
        if pri.get("top_buyers"):
            buyer_short = str(pri["top_buyers"][0]["name"] or "").strip()
            if buyer_short == buyer_short.upper() and len(buyer_short) > 6:
                buyer_short = buyer_short.title()
            pri_drivers.append(f"Clé : {buyer_short}")
        # Only append open-offers count in rolling/overall modes (active mode already shows it in chip/lead)
        if mode != "active" and int(pri.get("active_offers_count") or 0) > 0:
            pri_drivers.append(f"{int(pri['active_offers_count'])} offre(s) ouverte(s)")
        extra_pri = ("Atouts : " + " · ".join(pri_drivers) + ".") if pri_drivers else ""
        pri_score = int(round(pri["score"] or 0))
        pri_n_addr = int(k.get("n_addr") or 0)
        pri_addr_hint = f"Éch. faible (n={pri_n_addr})" if 0 < pri_n_addr < 5 else (f"n={pri_n_addr}" if pri_n_addr >= 5 else "")
        brief.append({
            "kind": "priority",
            "title": "Segment prioritaire" if level == "segment" else "Priorité",
            "niche_id": pri["id"],
            "niche_label": pri["label"],
            "verdict": pri["verdict"],
            "chips": _make_chips(pri),
            "insight": " · ".join(pri_drivers),
            "insight_tone": "emerald",
            "text": _make_text(pri, extra_driver=extra_pri),
            "metrics": [
                {"label": "Adressable", "value": _fmt_mad_fr(k["v_addr"]), "tone": "default", "hint": pri_addr_hint},
                {"label": "Ticket typ.", "value": _fmt_mad_fr(k["p50_addr"] or k["p50"]), "tone": "default"},
                {"label": "Score", "value": f"{pri_score}/100", "tone": "emerald" if pri_score >= 65 else ("amber" if pri_score >= 45 else "muted")},
            ],
            "cta": _cta(pri),
        })

    # 2. En hausse: highest growth_v among confidence >= Moyenne and sufficient N_addr, not already shown
    min_rising_n = 15 if level == "segment" else 50
    rising_cands = [
        n for n in ranked
        if n["id"] not in used_ids
        and n["confidence"] in ("Moyenne", "Haute")
        and n["kpis"]["n_addr"] >= min_rising_n
        and n["kpis"].get("growth_v") is not None
    ]
    rising_cands.sort(key=lambda x: -float(x["kpis"]["growth_v"]))
    if rising_cands:
        ris = rising_cands[0]
        used_ids.add(ris["id"])
        k = ris["kpis"]
        g_pct = round(float(k["growth_v"]) * 100.0, 1)
        fit_pct = round(k["fit"] * 100)
        ris_n_addr = int(k.get("n_addr") or 0)
        ris_addr_hint = f"Éch. faible (n={ris_n_addr})" if 0 < ris_n_addr < 5 else (f"n={ris_n_addr}" if ris_n_addr >= 5 else "")
        ris_insight = f"Dynamique {period_txt} : {'+' if g_pct >= 0 else ''}{str(g_pct).replace('.', ',')} % vs N-1"
        brief.append({
            "kind": "rising",
            "title": "Segment en hausse" if level == "segment" else "En hausse",
            "niche_id": ris["id"],
            "niche_label": ris["label"],
            "verdict": ris["verdict"],
            "chips": _make_chips(ris),
            "insight": ris_insight,
            "insight_tone": "cyan",
            "text": _make_text(ris),
            "metrics": [
                {"label": "Croissance", "value": f"{'+' if g_pct >= 0 else ''}{str(g_pct).replace('.', ',')} %", "tone": "emerald" if g_pct >= 0 else "rose"},
                {"label": "Adressable", "value": _fmt_mad_fr(k["v_addr"]), "tone": "default", "hint": ris_addr_hint},
                {"label": "Compatibilité", "value": f"{fit_pct} %", "tone": "emerald" if fit_pct >= 70 else ("amber" if fit_pct >= 35 else "muted")},
            ],
            "cta": _cta(ris),
        })

    # 3. Piège: prefer in-scope high-volume segments with real friction (quotes, captivity, CR3, negative ROI),
    # avoiding trivial out-of-domain "low fit" warnings when profile-relevant traps exist.
    def _has_real_trap(n: Dict[str, Any]) -> bool:
        kk = n["kpis"]
        v_rat = (kk.get("viability") or {}).get("ratio")
        return bool(
            n["verdict"] in ("À éviter", "Surveiller")
            or (v_rat is not None and v_rat < 1.0)
            or (kk.get("captive_share") is not None and kk["captive_share"] >= 0.35)
            or (kk.get("q50") is not None and kk["q50"] >= 6.0)
            or (kk.get("cr3") is not None and kk["cr3"] >= 0.55)
        )

    in_scope_traps = sorted(
        [
            n for n in ranked
            if n["id"] not in used_ids
            and (n["kpis"]["fit"] >= 0.15 or n["kpis"]["n_addr"] >= 10)
            and _has_real_trap(n)
        ],
        key=lambda x: -float(x["kpis"]["v"]),
    )
    trap_cands = in_scope_traps
    if not trap_cands:
        top5_by_v = sorted(ranked, key=lambda x: -float(x["kpis"]["v"]))[:5]
        trap_cands = [
            n for n in top5_by_v
            if n["id"] not in used_ids
            and (
                n["verdict"] in ("À éviter", "Surveiller")
                or (n["kpis"].get("captive_share") is not None and n["kpis"]["captive_share"] >= 0.35)
            )
        ]

    if trap_cands:
        trp = trap_cands[0]
        used_ids.add(trp["id"])
        k = trp["kpis"]
        reasons: List[str] = []
        if k.get("viability", {}).get("ratio") is not None and k["viability"]["ratio"] < 1.0:
            reasons.append("rentabilité par offre négative")
        if k.get("q50") is not None and k["q50"] >= 6.0:
            reasons.append(f"forte pression ({int(round(k['q50']))} devis typiques)")
        if k.get("captive_share") is not None and k["captive_share"] >= 0.35:
            reasons.append(f"part captive élevée ({round(k['captive_share'] * 100)} %)")
        if k.get("cr3") is not None and k["cr3"] >= 0.55:
            reasons.append(f"Top 3 capte {round(k['cr3'] * 100)} % du volume")
        if not reasons and k["fit"] < 0.25:
            reasons.append("faible compatibilité profil")
        why_note = ", ".join(reasons) if reasons else "volume trompeur au vu de la concurrence"
        q_val = int(round(k["q50"])) if k.get("q50") else 0
        cap_pct = round(k["captive_share"] * 100) if k.get("captive_share") is not None else round(k["fit"] * 100)
        brief.append({
            "kind": "trap",
            "title": "Segment saturé (Piège)" if level == "segment" else "Piège",
            "niche_id": trp["id"],
            "niche_label": trp["label"],
            "verdict": trp["verdict"],
            "chips": _make_chips(trp),
            "insight": f"Risque : {why_note}",
            "insight_tone": "rose",
            "text": _make_text(trp, extra_driver=f"Risque : {why_note}."),
            "metrics": [
                {"label": "Volume brut", "value": _fmt_mad_fr(k["v"]), "tone": "default"},
                {"label": "Devis", "value": f"{q_val} devis" if q_val else "—", "tone": "rose" if q_val >= 10 else ("amber" if q_val >= 6 else "muted")},
                {"label": "Captivité" if k.get("captive_share") is not None else "Compatibilité", "value": f"{cap_pct} %", "tone": "rose" if (k.get("captive_share") is not None and cap_pct >= 35) else ("amber" if (k.get("captive_share") is not None and cap_pct >= 20) else "muted")},
            ],
            "cta": _cta(trp),
        })

    return brief


# ---------------------------------------------------------------------------
# PostgreSQL Query + Precomputed Cache Layer (Section 8.1)
# ---------------------------------------------------------------------------


async def _fetch_award_rows_for_opportunities(
    session: AsyncSession,
    *,
    source_type: str,
    since_dt: Optional[datetime],
) -> List[Dict[str, Any]]:
    """Fetches minimal projected award + buyer + tender columns needed for fast opportunities calculation."""
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    filters = [
        Award.status == "Attribué",
        Award.amount_ttc > 0,
    ]
    if since_dt is not None:
        filters.append(Award.published_at >= since_dt)
    if st_clean == "ao":
        filters.append(_is_ao_award_expr())
    else:
        # Index-friendly BDC predicate; `is_non_company_winner()` filters phrase noise in Python
        # instead of forcing 10x leading-wildcard NOT ILIKE scans inside PostgreSQL.
        filters.append(_is_bdc_award_expr())
        filters.append(Award.winner_name.notin_(["", "-", "—", AO_PLACEHOLDER_WINNER]))

    stmt = (
        select(
            Award.id,
            Award.compound_ref_key,
            Award.buyer_name_raw,
            Award.title_raw,
            Award.winner_name,
            Award.winner_key,
            Award.amount_ttc,
            Award.devis_received_count,
            Award.status,
            Award.published_at,
            Award.sector_slug,
            Award.tax_basis,
            Award.legal_nature_code,
            Tender.prestation_type,
            Tender.main_category,
            Buyer.region.label("buyer_region"),
            Buyer.city.label("buyer_city"),
        )
        .outerjoin(Tender, Award.tender_id == Tender.portal_id)
        .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
        .where(*filters)
    )
    rows = (await session.execute(stmt)).all()
    out: List[Dict[str, Any]] = []
    for r in rows:
        out.append({
            "id": str(r.id),
            "source_type": st_clean,
            "compound_ref_key": r.compound_ref_key,
            "buyer_name_raw": r.buyer_name_raw,
            "title_raw": r.title_raw,
            "winner_name": r.winner_name,
            "winner_key": r.winner_key,
            "amount_ttc": r.amount_ttc,
            "devis_received_count": r.devis_received_count,
            "status": r.status,
            "published_at": r.published_at,
            "sector_slug": r.sector_slug,
            "tax_basis": r.tax_basis,
            "legal_nature_code": r.legal_nature_code,
            "prestation_type": r.prestation_type,
            "category": r.main_category or r.legal_nature_code,
            "buyer_region": r.buyer_region,
            "buyer_city": r.buyer_city,
        })
    return out


_OPP_DATASET_TTL_SECONDS = 900.0
_OPP_DATASET_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_OPP_DATASET_LOCKS: Dict[str, asyncio.Lock] = {}


_FACTS_STATUS_CACHE: Dict[str, Tuple[float, bool]] = {}
_FACTS_STATUS_TTL_SECONDS = 60.0


def clear_radar_opportunities_process_cache() -> None:
    """Clears in-process normalized award dataset cache (called on ingestion/mapping invalidation)."""
    _OPP_DATASET_CACHE.clear()
    _FACTS_STATUS_CACHE.clear()


async def _facts_table_ready(session: AsyncSession, source_type: str, cat_ver: str) -> bool:
    """Checks (with 60s in-process cache) if `radar_opp_award_facts` is populated for the current catalog."""
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    ck = f"{st_clean}:{cat_ver}"
    ent = _FACTS_STATUS_CACHE.get(ck)
    if ent and (time.monotonic() - ent[0]) < _FACTS_STATUS_TTL_SECONDS:
        return ent[1]
    try:
        cnt = (
            await session.execute(
                select(func.count(RadarOppAwardFact.award_id)).where(
                    RadarOppAwardFact.source_type == st_clean,
                    RadarOppAwardFact.catalog_version == cat_ver,
                ).limit(1)
            )
        ).scalar() or 0
        ready = int(cnt) > 0
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        ready = False
    _FACTS_STATUS_CACHE[ck] = (time.monotonic(), ready)
    return ready


async def _load_award_facts_from_db(
    session: AsyncSession,
    *,
    source_type: str,
    since_ts: Optional[datetime],
    level: str = "segment",
) -> Optional[List[Dict[str, Any]]]:
    """Loads compact pre-classified rows directly from `radar_opp_award_facts` (zero JOINs, zero regex, zero Redis blob)."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("BERGAG_ENABLE_AWARD_FACTS_TEST"):
        return None
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    cat_ver = sector_catalog_version()
    if not await _facts_table_ready(session, st_clean, cat_ver):
        return None

    import sys

    def _intern(val: Any) -> str:
        if not val:
            return ""
        s = str(val)
        return sys.intern(s) if len(s) <= 160 else s

    def _intern_opt(val: Any) -> Optional[str]:
        if val is None or val == "":
            return None
        s = str(val)
        return sys.intern(s) if len(s) <= 160 else s

    stmt = select(
        RadarOppAwardFact.published_ts,
        RadarOppAwardFact.amount_ttc,
        RadarOppAwardFact.devis_received_count,
        RadarOppAwardFact.buyer_key,
        RadarOppAwardFact.buyer_name,
        RadarOppAwardFact.winner_key,
        RadarOppAwardFact.winner_name,
        RadarOppAwardFact.region,
        RadarOppAwardFact.category_id,
        RadarOppAwardFact.sector_slug,
        RadarOppAwardFact.legal_nature_code,
        RadarOppAwardFact.sector_id,
        RadarOppAwardFact.sector_label,
        RadarOppAwardFact.sector_unclassified,
        RadarOppAwardFact.segment_id,
        RadarOppAwardFact.segment_label,
        RadarOppAwardFact.segment_unclassified,
        RadarOppAwardFact.unclassified_title,
        RadarOppAwardFact.matched_profiles,
    ).where(
        RadarOppAwardFact.source_type == st_clean,
        RadarOppAwardFact.catalog_version == cat_ver,
    )
    if since_ts is not None:
        stmt = stmt.where(RadarOppAwardFact.published_ts >= since_ts)

    rows = (await session.execute(stmt)).all()
    if not rows:
        return None

    def _convert() -> List[Dict[str, Any]]:
        st_intern = sys.intern(st_clean)
        out: List[Dict[str, Any]] = []
        mp_cache: Dict[tuple[str, ...], frozenset[str]] = {}
        for r in rows:
            pub_dt = r.published_ts
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            dt_local = pub_dt.astimezone(MOROCCO_TZ)
            mp_raw = r.matched_profiles or ()
            mp_key = tuple(sorted(str(x) for x in mp_raw)) if mp_raw else ()
            mp_fs = mp_cache.get(mp_key)
            if mp_fs is None:
                mp_fs = frozenset(_intern(x) for x in mp_key)
                mp_cache[mp_key] = mp_fs
            out.append({
                "_prepared": True,
                "_from_facts": True,
                "source_type": st_intern,
                "dt_local": dt_local,
                "amount_ttc": float(r.amount_ttc or 0.0),
                "devis_received_count": r.devis_received_count,
                "buyer_key": _intern(r.buyer_key),
                "buyer_name_raw": _intern(r.buyer_name),
                "winner_canon": _intern(r.winner_key),
                "winner_name": _intern(r.winner_name),
                "region": _intern(r.region),
                "category": _intern_opt(r.category_id),
                "sector_slug": _intern_opt(r.sector_slug),
                "legal_nature_code": _intern_opt(r.legal_nature_code),
                "title_raw": r.unclassified_title or "",
                "prestation_type": None,
                "_sec_identity": (_intern(r.sector_id), _intern(r.sector_label), bool(r.sector_unclassified)),
                "_seg_identity": (_intern(r.segment_id), _intern(r.segment_label), bool(r.segment_unclassified)),
                "_matched_profiles": mp_fs,
            })
        return out

    return await asyncio.to_thread(_convert)


async def refresh_radar_opp_award_facts(
    session: AsyncSession,
    *,
    source_types: Tuple[str, ...] = ("bdc", "ao"),
    tenant_id: Optional[str] = None,
    batch_size: int = 1000,
) -> Dict[str, int]:
    """Rebuilds `radar_opp_award_facts` from `awards` (pre-classified + profile lexical matches)."""
    from src.profiles.loader import load_all_profiles
    from src.models.tenant import DEFAULT_TENANT_ID

    cat_ver = sector_catalog_version()
    now_utc = datetime.now(timezone.utc)
    eff_tid = str(tenant_id or DEFAULT_TENANT_ID)
    profiles = load_all_profiles(tenant_id=eff_tid)
    compiled_matchers: List[Tuple[str, Callable[[Dict[str, Any]], Tuple[bool, bool, bool]]]] = []
    for p in profiles:
        pid = str(getattr(p, "profile_id", "") or "").strip()
        if pid:
            compiled_matchers.append((pid, _compile_profile_matcher(p)))

    counts: Dict[str, int] = {}
    for st in source_types:
        st_clean = "ao" if (st or "bdc").strip().lower() == "ao" else "bdc"
        raw_rows = await _fetch_award_rows_for_opportunities(session, source_type=st_clean, since_dt=None)

        def _build_fact_dicts() -> List[Dict[str, Any]]:
            prepared = prepare_award_records_for_opportunities(
                raw_rows,
                source_type=st_clean,
                resolve_segments=True,
            )
            fact_rows: List[Dict[str, Any]] = []
            for r in prepared:
                if r.get("_excluded_only"):
                    continue
                aid_raw = r.get("id")
                if not aid_raw:
                    continue
                try:
                    aid_uuid = uuid.UUID(str(aid_raw))
                except Exception:
                    continue
                dt_local: datetime = r["dt_local"]
                sec_id, sec_label, sec_unc = r["_sec_identity"]
                seg_id, seg_label, seg_unc = r["_seg_identity"]
                matched = [pid for pid, fn in compiled_matchers if fn(r)[0]]
                unc_title = None
                if sec_unc or seg_unc:
                    unc_title = str(r.get("title_raw") or "")[:180] or None
                fact_rows.append({
                    "award_id": aid_uuid,
                    "source_type": st_clean,
                    "published_ts": dt_local.astimezone(timezone.utc),
                    "year": int(dt_local.year),
                    "month": int(dt_local.month),
                    "amount_ttc": float(r["amount_ttc"]),
                    "devis_received_count": (
                        int(r["devis_received_count"])
                        if isinstance(r.get("devis_received_count"), int) and r["devis_received_count"] > 0
                        else None
                    ),
                    "buyer_key": str(r.get("buyer_key") or "")[:180],
                    "buyer_name": str(r.get("buyer_name_raw") or "")[:255],
                    "winner_key": str(r.get("winner_canon") or "")[:180],
                    "winner_name": str(r.get("winner_name") or "")[:255],
                    "region": str(r.get("region") or "")[:96],
                    "category_id": (str(r.get("category"))[:96] if r.get("category") else None),
                    "sector_slug": (str(r.get("sector_slug"))[:96] if r.get("sector_slug") else None),
                    "legal_nature_code": (str(r.get("legal_nature_code"))[:96] if r.get("legal_nature_code") else None),
                    "sector_id": str(sec_id)[:96],
                    "sector_label": str(sec_label)[:180],
                    "sector_unclassified": bool(sec_unc),
                    "segment_id": str(seg_id)[:128],
                    "segment_label": str(seg_label)[:255],
                    "segment_unclassified": bool(seg_unc),
                    "unclassified_title": unc_title,
                    "matched_profiles": matched,
                    "catalog_version": cat_ver,
                    "refreshed_at": now_utc,
                })
            return fact_rows

        fact_rows = await asyncio.to_thread(_build_fact_dicts)

        await session.execute(delete(RadarOppAwardFact).where(RadarOppAwardFact.source_type == st_clean))
        for i in range(0, len(fact_rows), batch_size):
            await session.execute(insert(RadarOppAwardFact), fact_rows[i : i + batch_size])
        await session.commit()
        _FACTS_STATUS_CACHE[f"{st_clean}:{cat_ver}"] = (time.monotonic(), len(fact_rows) > 0)
        counts[st_clean] = len(fact_rows)
        logger.info("[RadarOppFacts] Refreshed source_type=%s rows=%d catalog=%s", st_clean, len(fact_rows), cat_ver)
    return counts


def prepare_award_records_for_opportunities(
    records: Iterable[Dict[str, Any]],
    *,
    source_type: str = "bdc",
    resolve_segments: bool = True,
) -> List[Dict[str, Any]]:
    """Normalizes, deduplicates, and pre-tags awards once so rapid level/window/scope switches avoid re-scanning DB/regexes."""
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    dedup_seen: set[str] = set()
    buyer_key_cache: Dict[str, str] = {}
    winner_key_cache: Dict[str, str] = {}
    sector_labels_cache: Dict[str, str] = {}
    segment_catalog = get_annexe4_segment_catalog() if resolve_segments else None
    segment_cache: Optional[Dict[Tuple[str, str, str], Tuple[str, str, bool]]] = {} if resolve_segments else None
    prepared: List[Dict[str, Any]] = []

    for raw in records:
        if raw.get("_prepared"):
            prepared.append(raw)
            continue
        row_type = str(raw.get("source_type") or "bdc").strip().lower()
        if row_type != st_clean:
            continue
        status = str(raw.get("status") or "Attribué").strip()
        if status != "Attribué":
            continue
        if str(raw.get("tax_basis") or "").strip().lower() == "ht":
            prepared.append({"_prepared": True, "_excluded_only": True, "dt_local": None})
            continue

        ck = str(raw.get("compound_ref_key") or "").strip().lower()
        wn = str(raw.get("winner_name") or "").strip().lower()
        dedup_key = f"{ck}|{wn}" if ck else str(raw.get("id") or len(dedup_seen))
        if dedup_key in dedup_seen:
            continue
        dedup_seen.add(dedup_key)

        if st_clean == "bdc" and is_non_company_winner(raw.get("winner_name") or ""):
            continue

        pub_dt = raw.get("published_at")
        if not isinstance(pub_dt, datetime):
            continue
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        dt_local = pub_dt.astimezone(MOROCCO_TZ)

        raw_amt = raw.get("amount_ttc")
        amt = float(raw_amt) if isinstance(raw_amt, (int, float, Decimal)) and not isinstance(raw_amt, bool) else 0.0
        if amt <= 0:
            prepared.append({"_prepared": True, "_excluded_only": True, "dt_local": dt_local})
            continue

        b_raw = raw.get("buyer_name_raw") or ""
        b_key = raw.get("buyer_key")
        if not b_key:
            b_key = buyer_key_cache.get(b_raw)
            if b_key is None:
                b_key = strip_accents(b_raw).strip()
                buyer_key_cache[b_raw] = b_key
        region_norm = normalize_buyer_region(raw.get("buyer_region"), raw.get("buyer_city"), b_raw)
        w_key = raw.get("winner_key")
        if not w_key:
            w_raw = raw.get("winner_name") or ""
            w_key = winner_key_cache.get(w_raw)
            if w_key is None:
                w_key = str(company_group_key(w_raw) or wn).strip()
                winner_key_cache[w_raw] = w_key

        enriched: Dict[str, Any] = {
            **raw,
            "_prepared": True,
            "amount_ttc": amt,
            "dt_local": dt_local,
            "region": region_norm,
            "buyer_key": str(b_key),
            "winner_canon": str(w_key),
        }
        enriched["_sec_identity"] = _resolve_niche_identity(enriched, "sector", sector_labels_cache, None, None)
        if resolve_segments:
            enriched["_seg_identity"] = _resolve_niche_identity(enriched, "segment", None, segment_catalog, segment_cache)
        prepared.append(enriched)

    return prepared


def _ensure_opp_segment_identities(prepared: List[Dict[str, Any]]) -> bool:
    """Lazily populates `_seg_identity` on prepared records that skipped segment classification initially."""
    missing = any((not r.get("_excluded_only")) and ("_seg_identity" not in r) for r in prepared)
    if not missing:
        return False
    segment_catalog = get_annexe4_segment_catalog()
    segment_cache: Dict[Tuple[str, str, str], Tuple[str, str, bool]] = {}
    for r in prepared:
        if r.get("_excluded_only") or "_seg_identity" in r:
            continue
        r["_seg_identity"] = _resolve_niche_identity(r, "segment", None, segment_catalog, segment_cache)
    return True


def _serialize_opp_dataset_b64(prepared: Sequence[Dict[str, Any]]) -> str:
    """Compacts and zlib-compresses prepared opportunity records for cross-worker Redis sharing.

    Drops verbose `title_raw`/`prestation_type` whenever both sector & segment identities
    are already resolved and classified — shrinks the Redis blob ~6-8x (60 MB -> ~8 MB)
    and cuts worker RAM usage from ~2 GB down to ~350 MB.
    """
    compact: List[Dict[str, Any]] = []
    for r in prepared:
        dt_val = r.get("dt_local")
        dt_ts = int(dt_val.timestamp()) if isinstance(dt_val, datetime) else None
        if r.get("_excluded_only"):
            compact.append({"e": 1, "t": dt_ts})
            continue
        sc = r.get("_sec_identity")
        sg = r.get("_seg_identity")
        need_text = (
            sc is None
            or sg is None
            or bool(sc[2])
            or bool(sg[2])
        )
        item: Dict[str, Any] = {
            "t": dt_ts,
            "a": r.get("amount_ttc"),
            "q": r.get("devis_received_count"),
            "bk": r.get("buyer_key"),
            "bn": r.get("buyer_name_raw"),
            "wk": r.get("winner_canon"),
            "wn": r.get("winner_name"),
            "rg": r.get("region"),
            "ct": r.get("category"),
            "ln": r.get("legal_nature_code"),
            "ss": r.get("sector_slug"),
            "sc": list(sc) if sc is not None else None,
        }
        if sg is not None:
            item["sg"] = list(sg)
        if need_text:
            item["tl"] = r.get("title_raw")
            item["pr"] = r.get("prestation_type")
        compact.append(item)
    raw_bytes = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(zlib.compress(raw_bytes, level=3)).decode("ascii")


def _deserialize_opp_dataset_b64(blob: str, *, source_type: str) -> List[Dict[str, Any]]:
    """Restores compacted prepared opportunity records from Redis with string interning."""
    import sys

    def _intern(val: Any) -> str:
        if not val:
            return ""
        s = str(val)
        return sys.intern(s) if len(s) <= 160 else s

    def _intern_opt(val: Any) -> Optional[str]:
        if val is None or val == "":
            return None
        s = str(val)
        return sys.intern(s) if len(s) <= 160 else s

    raw_bytes = zlib.decompress(base64.b64decode(blob.encode("ascii")))
    compact = json.loads(raw_bytes.decode("utf-8"))
    out: List[Dict[str, Any]] = []
    for item in compact:
        dt_ts = item.get("t")
        dt_local = datetime.fromtimestamp(int(dt_ts), tz=timezone.utc).astimezone(MOROCCO_TZ) if dt_ts is not None else None
        if item.get("e"):
            out.append({"_prepared": True, "_excluded_only": True, "dt_local": dt_local})
            continue
        rec: Dict[str, Any] = {
            "_prepared": True,
            "source_type": sys.intern(source_type),
            "dt_local": dt_local,
            "amount_ttc": float(item.get("a") or 0.0),
            "devis_received_count": item.get("q"),
            "buyer_key": _intern(item.get("bk")),
            "buyer_name_raw": _intern(item.get("bn")),
            "winner_canon": _intern(item.get("wk")),
            "winner_name": _intern(item.get("wn")),
            "region": _intern(item.get("rg")),
            "category": _intern_opt(item.get("ct")),
            "legal_nature_code": _intern_opt(item.get("ln")),
            "sector_slug": _intern_opt(item.get("ss")),
            "title_raw": item.get("tl") or "",
            "prestation_type": _intern_opt(item.get("pr")),
        }
        sc = item.get("sc")
        if isinstance(sc, list) and len(sc) == 3:
            rec["_sec_identity"] = (_intern(sc[0]), _intern(sc[1]), bool(sc[2]))
        sg = item.get("sg")
        if isinstance(sg, list) and len(sg) == 3:
            rec["_seg_identity"] = (_intern(sg[0]), _intern(sg[1]), bool(sg[2]))
        out.append(rec)
    return out


async def _load_opp_dataset_from_redis(redis_key: str, *, source_type: str) -> Optional[List[Dict[str, Any]]]:
    from src.core.redis_bus import get_redis_client

    r = await get_redis_client()
    if r is None:
        return None
    try:
        blob = await r.get(redis_key)
        if not blob or not isinstance(blob, str):
            return None
        return await asyncio.to_thread(_deserialize_opp_dataset_b64, blob, source_type=source_type)
    except Exception as exc:
        logger.debug(f"[RadarOppDataset] Redis read skipped ({redis_key}): {exc}")
        return None
    finally:
        await r.aclose()


async def _save_opp_dataset_to_redis(redis_key: str, prepared: Sequence[Dict[str, Any]], *, ttl_seconds: int = 7200) -> bool:
    from src.core.redis_bus import get_redis_client

    if not prepared:
        return False
    r = await get_redis_client()
    if r is None:
        return False
    try:
        blob = await asyncio.to_thread(_serialize_opp_dataset_b64, prepared)
        await r.set(redis_key, blob, ex=ttl_seconds)
        return True
    except Exception as exc:
        logger.debug(f"[RadarOppDataset] Redis write skipped ({redis_key}): {exc}")
        return False
    finally:
        await r.aclose()


async def _get_prepared_dataset_for_opportunities(
    session: AsyncSession,
    *,
    source_type: str,
    window_months: int,
    level: str = "segment",
    include_full_history: bool = False,
    use_process_cache: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Returns shared prepared award rows (48m rolling or full multi-year) across workers with Redis + RAM caching."""
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    need_segments = (level or "segment").strip().lower() == "segment"
    cache_enabled = (not os.environ.get("PYTEST_CURRENT_TEST")) if use_process_cache is None else bool(use_process_cache)
    redis_enabled = not os.environ.get("PYTEST_CURRENT_TEST") or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))

    now_local = datetime.now(timezone.utc).astimezone(MOROCCO_TZ)
    if not cache_enabled:
        since_dt = None if include_full_history else _subtract_months(now_local, int(window_months) * 2)
        rows = await _fetch_award_rows_for_opportunities(session, source_type=st_clean, since_dt=since_dt)
        return await asyncio.to_thread(
            prepare_award_records_for_opportunities,
            rows,
            source_type=st_clean,
            resolve_segments=need_segments,
        )

    from src.core.redis_bus import get_radar_cache_epoch

    epoch = await get_radar_cache_epoch()
    cat_ver = sector_catalog_version()
    # Always build/share a single canonical `full` dataset per (source_type, catalog_version, epoch)
    # so workers never rebuild AND cache duplicate `:48m` + `:full` blobs simultaneously.
    scope_tag = "full"
    cache_key = f"{st_clean}:{cat_ver}:{epoch}:{scope_tag}"
    full_cache_key = cache_key
    redis_key = f"bergag:radar:e:{epoch}:opp_ds:v2:{st_clean}:{cat_ver}:{scope_tag}"
    full_redis_key = redis_key

    def _fresh_mem(key: str) -> Optional[List[Dict[str, Any]]]:
        ent = _OPP_DATASET_CACHE.get(key)
        if ent and (time.monotonic() - ent[0]) < _OPP_DATASET_TTL_SECONDS:
            return ent[1]
        return None

    async def _finalize_mem(rows_list: List[Dict[str, Any]], save_redis_key: Optional[str] = None) -> List[Dict[str, Any]]:
        updated = False
        if need_segments:
            updated = await asyncio.to_thread(_ensure_opp_segment_identities, rows_list)
        if redis_enabled and (save_redis_key or updated):
            target_rk = save_redis_key or (full_redis_key if (not include_full_history and _fresh_mem(full_cache_key) is rows_list) else redis_key)
            await _save_opp_dataset_to_redis(target_rk, rows_list)
        return rows_list

    mem_hit = _fresh_mem(cache_key) or (None if include_full_history else _fresh_mem(full_cache_key))
    if mem_hit is not None:
        return await _finalize_mem(mem_hit)

    lock = _OPP_DATASET_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        mem_hit = _fresh_mem(cache_key) or (None if include_full_history else _fresh_mem(full_cache_key))
        if mem_hit is not None:
            return await _finalize_mem(mem_hit)

        if redis_enabled:
            r_hit = await _load_opp_dataset_from_redis(redis_key, source_type=st_clean)
            target_mem_key = cache_key
            target_r_key = redis_key
            if r_hit is None and not include_full_history:
                r_hit = await _load_opp_dataset_from_redis(full_redis_key, source_type=st_clean)
                if r_hit is not None:
                    target_mem_key = full_cache_key
                    target_r_key = full_redis_key
            if r_hit is not None:
                _OPP_DATASET_CACHE[target_mem_key] = (time.monotonic(), r_hit)
                return await _finalize_mem(r_hit)

        for old_k in [k for k in list(_OPP_DATASET_CACHE.keys()) if k.startswith(f"{st_clean}:") and not k.endswith(f":{epoch}:48m") and not k.endswith(f":{epoch}:full")]:
            _OPP_DATASET_CACHE.pop(old_k, None)

        # Cross-worker Redis single-flight lock prevents all 4 Gunicorn workers from rebuilding
        # the full awards dataset simultaneously on cold cache (CPU/GIL storm -> worker timeout).
        redis_lock_key = f"{redis_key}:build_lock"
        redis_lock_token: Optional[str] = None
        if redis_enabled:
            try:
                from src.core.redis_bus import get_redis_client
                r_lock = await get_redis_client()
                if r_lock is not None:
                    try:
                        cand_tok = uuid.uuid4().hex
                        acquired = await r_lock.set(redis_lock_key, cand_tok, nx=True, ex=120)
                        if acquired:
                            redis_lock_token = cand_tok
                        else:
                            # Another worker is already building — poll Redis briefly instead of duplicating CPU work.
                            for _ in range(12):
                                await asyncio.sleep(1.0)
                                r_hit = await _load_opp_dataset_from_redis(redis_key, source_type=st_clean)
                                if r_hit is not None:
                                    _OPP_DATASET_CACHE[cache_key] = (time.monotonic(), r_hit)
                                    return await _finalize_mem(r_hit)
                                still_locked = await r_lock.get(redis_lock_key)
                                if not still_locked:
                                    break
                    finally:
                        await r_lock.aclose()
            except Exception as exc:
                logger.debug(f"[RadarOppDataset] single-flight lock skipped: {exc}")

        try:
            raw_rows = await _fetch_award_rows_for_opportunities(session, source_type=st_clean, since_dt=None)
            prepared = await asyncio.to_thread(
                prepare_award_records_for_opportunities,
                raw_rows,
                source_type=st_clean,
                resolve_segments=True,
            )
            _OPP_DATASET_CACHE[cache_key] = (time.monotonic(), prepared)
            if redis_enabled:
                await _save_opp_dataset_to_redis(redis_key, prepared)
            return prepared
        finally:
            if redis_lock_token:
                try:
                    from src.core.redis_bus import get_redis_client
                    r_rel = await get_redis_client()
                    if r_rel is not None:
                        try:
                            cur = await r_rel.get(redis_lock_key)
                            if cur == redis_lock_token:
                                await r_rel.delete(redis_lock_key)
                        finally:
                            await r_rel.aclose()
                except Exception:
                    pass


async def refresh_radar_niche_stats(
    session: AsyncSession,
    *,
    source_types: Tuple[str, ...] = ("bdc", "ao"),
    windows: Tuple[int, ...] = (12,),
    levels: Tuple[str, ...] = ("sector",),
) -> int:
    """Precomputes base profile-independent niche metrics into `radar_niche_stats`."""
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(MOROCCO_TZ)
    total_written = 0

    for st in source_types:
        max_w = max(windows)
        since_dt = _subtract_months(now_local, max_w * 2)
        raw_rows = await _fetch_award_rows_for_opportunities(session, source_type=st, since_dt=since_dt)
        rows = await asyncio.to_thread(prepare_award_records_for_opportunities, raw_rows, source_type=st)
        for win_m in windows:
            for lvl in levels:
                res = await asyncio.to_thread(
                    evaluate_opportunities_from_records,
                    rows,
                    profile=None,
                    source_type=st,
                    window_months=win_m,
                    level=lvl,
                    scope="all",
                    now_utc=now_utc,
                )
                await session.execute(
                    delete(RadarNicheStat).where(
                        RadarNicheStat.source_type == st,
                        RadarNicheStat.window_months == win_m,
                        RadarNicheStat.level == lvl,
                    )
                )
                for n in res["niches"]:
                    k = n["kpis"]
                    session.add(
                        RadarNicheStat(
                            id=uuid.uuid4(),
                            source_type=st,
                            window_months=win_m,
                            level=lvl,
                            niche_id=n["id"],
                            niche_label=n["label"],
                            n_awards=int(k["n"]),
                            v_mad=float(k["v"]),
                            excluded_amount_count=int(res["meta"]["excluded_amount_count"]),
                            p25_mad=k["p25"],
                            p50_mad=k["p50"],
                            p75_mad=k["p75"],
                            p995_cap_mad=res["meta"]["p995_cap"],
                            q50=k["q50"],
                            q_mean=k["q_mean"],
                            quotes_known_count=int(k["n"]) if k["q50"] is not None else 0,
                            growth_v=k["growth_v"],
                            growth_n=k["growth_n"],
                            momentum=k["momentum"],
                            hhi=k["hhi"],
                            cr3=k["cr3"],
                            cr10=k["cr10"],
                            n_winners=int(k["n_winners"]),
                            captive_share=k["captive_share"],
                            active_buyers=int(k["active_buyers"]),
                            repeat_buyer_rate=k["repeat_buyer_rate"],
                            top10_buyer_share=k["top10_buyer_share"],
                            regularity=k["regularity"],
                            timing_state=n["timing"],
                            payload_json={
                                "monthly": n["monthly"],
                                "histogram": n["histogram"],
                                "top_buyers": n["top_buyers"],
                                "top_winners": n["top_winners"],
                                "regions": n["regions"],
                            },
                            computed_at=now_utc,
                        )
                    )
                    total_written += 1
        await session.commit()
    return total_written


async def get_radar_opportunities(
    session: AsyncSession,
    *,
    profile: Optional[CompanyProfileSchema],
    source_type: str = "bdc",
    window_months: int = 12,
    mode: str = "rolling",
    year: Optional[int] = None,
    level: str = "sector",
    scope: str = "profile",
    search_query: Optional[str] = None,
    margin_pct: Optional[float] = None,
    hours_per_bid: Optional[float] = None,
    hourly_cost_mad: Optional[float] = None,
    active_offers_by_niche: Optional[Dict[str, int]] = None,
    active_offers_summary_by_niche: Optional[Dict[str, Dict[str, Any]]] = None,
    use_process_cache: Optional[bool] = None,
) -> Dict[str, Any]:
    """Computes live or cached Tab 1 « Où jouer ? » opportunities payload for the given user profile & filters."""
    st_clean = "ao" if (source_type or "bdc").strip().lower() == "ao" else "bdc"
    eff_mode = (mode or "rolling").strip().lower()
    if eff_mode not in ("rolling", "overall", "year", "active"):
        eff_mode = "rolling"
    win_m = int(window_months) if int(window_months) in (6, 12, 24) else 12
    now_utc = datetime.now(timezone.utc)

    now_local = now_utc.astimezone(MOROCCO_TZ)
    facts_since: Optional[datetime] = None
    if eff_mode in ("rolling", "active"):
        facts_since = _subtract_months(now_local, win_m * 2 + 1).astimezone(timezone.utc)
    elif eff_mode == "year":
        target_y = int(year) if year else now_local.year
        facts_since = datetime(target_y - 1, 1, 1, tzinfo=timezone.utc) - timedelta(days=2)

    rows = await _load_award_facts_from_db(
        session,
        source_type=st_clean,
        since_ts=facts_since,
        level=level,
    )
    if rows is None:
        rows = await _get_prepared_dataset_for_opportunities(
            session,
            source_type=st_clean,
            window_months=win_m,
            level=level,
            include_full_history=(eff_mode in ("overall", "year")),
            use_process_cache=use_process_cache,
        )
    return await asyncio.to_thread(
        evaluate_opportunities_from_records,
        rows,
        profile=profile,
        source_type=st_clean,
        window_months=win_m,
        mode=eff_mode,
        year=year,
        level=level,
        scope=scope,
        search_query=search_query,
        margin_pct=margin_pct,
        hours_per_bid=hours_per_bid,
        hourly_cost_mad=hourly_cost_mad,
        active_offers_by_niche=active_offers_by_niche,
        active_offers_summary_by_niche=active_offers_summary_by_niche,
        now_utc=now_utc,
    )
