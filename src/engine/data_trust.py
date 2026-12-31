"""Pure, deterministic Data Trust helpers for Mostachar Radar.

Zero database queries, zero global mutable state, and strict separation between:
- Published awarded amounts (`amount_ttc > 0`)
- Reference MO estimates (`AoDetail.estimation_mad`)
- Unpublished amounts (`Award.amount_ttc <= 0` under the Award table convention)
- Unknown / invalid amounts (`None`, unparseable, negative)
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Sequence

from src.ingestion.utils import company_group_key, is_non_company_winner

AO_PLACEHOLDER_WINNER = "Attribué (Voir Avis AO)"
AO_PORTAL_ID_THRESHOLD = 10_000_000_000
LEGAL_BDC_CEILING_MAD = 500_000.0

_PORTAL_TEST_BUYER_RE = re.compile(r"\btestpdcp\d*\b", re.IGNORECASE)
_PORTAL_TEST_WINNER_RE = re.compile(r"^testae\d*$", re.IGNORECASE)
_PORTAL_TEST_REF_RE = re.compile(r"^test(?:/test\d*|\d*)$", re.IGNORECASE)
_PORTAL_TEST_TITLE_RE = re.compile(
    r"ne\s+pas\s+r[ée]pondr?s?\b|^test(?:\s+\d+)?$",
    re.IGNORECASE,
)


def is_portal_test_record(
    *,
    reference: Optional[str] = None,
    title: Optional[str] = None,
    buyer_name: Optional[str] = None,
    winner_name: Optional[str] = None,
) -> bool:
    """Returns True for TGR portal sandbox/test notices (e.g. TESTPDCP, TESTAE, TEST/TEST2, TEST NE PAS REPONDRE).

    Carefully avoids false positives on real procurement notices containing the French word
    'test' (e.g. 'Tests et essais de laboratoire', 'Achat de tests rapides').
    """
    if buyer_name and _PORTAL_TEST_BUYER_RE.search(buyer_name.strip()):
        return True
    if winner_name and _PORTAL_TEST_WINNER_RE.match(winner_name.strip()):
        return True
    if reference and _PORTAL_TEST_REF_RE.match(reference.strip()):
        return True
    if title and _PORTAL_TEST_TITLE_RE.search(title.strip()):
        return True
    return False


def non_test_tender_sql_clause(alias: str = "t") -> str:
    """SQL predicate excluding TGR portal test notices from tender analytics queries."""
    return (
        f"UPPER(TRIM(COALESCE({alias}.reference, ''))) NOT LIKE 'TEST/TEST%' "
        f"AND UPPER(TRIM(COALESCE({alias}.reference, ''))) <> 'TEST' "
        f"AND UPPER(COALESCE({alias}.title, '')) NOT LIKE '%NE PAS REPOND%' "
        f"AND UPPER(TRIM(COALESCE({alias}.title, ''))) <> 'TEST'"
    )


def non_test_award_sql_clause(alias: str = "a") -> str:
    """SQL predicate excluding TGR portal test notices from award analytics queries."""
    return (
        f"UPPER(COALESCE({alias}.buyer_name_raw, '')) NOT LIKE '%TESTPDCP%' "
        f"AND UPPER(TRIM(COALESCE({alias}.winner_name, ''))) NOT LIKE 'TESTAE%' "
        f"AND UPPER(TRIM(COALESCE({alias}.reference, ''))) NOT LIKE 'TEST/TEST%' "
        f"AND UPPER(COALESCE({alias}.title_raw, '')) NOT LIKE '%NE PAS REPOND%'"
    )


def normalize_optional_float(value: Any) -> Optional[float]:
    """Converts Decimal/int/float/numeric string to float without turning missing values into 0.0."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return float(value)
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        cleaned = value.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
        if not cleaned:
            return None
        try:
            dec = Decimal(cleaned)
        except InvalidOperation:
            return None
        return float(dec) if dec.is_finite() else None
    return None


def classify_amount_status(
    amount_ttc: Any,
    estimation_mad: Any = None,
    *,
    zero_means_unpublished: bool = True,
    tax_basis: Optional[str] = None,
    record_lifecycle_status: Optional[str] = None,
    award_status: Optional[str] = None,
    stored_amount_status: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Classifies an award amount without conflating published values, estimates, and missing data.

    Returns:
        status: 'published' | 'estimated' | 'unpublished' | 'unknown' | 'invalid'
        published_amount: float (> 0) if eligible for published-value totals/averages, else None
        estimated_amount: float (> 0) if positive MO reference estimate exists, else None
        eligible_for_published_stats: bool
        tax_basis: normalized tax basis ('ttc' | 'ht' | 'unknown')
        record_lifecycle_status: normalized lifecycle ('active' | 'cancelled' | 'superseded' | 'duplicate')
        eligible_for_art91_ttc: bool (strictly requires published TTC + active status)
        art91_exclusion_reason: Optional[str]
    """
    norm_tax = (tax_basis or "unknown").strip().lower()
    if norm_tax not in ("ttc", "ht", "unknown"):
        norm_tax = "unknown"

    raw_lc = (record_lifecycle_status or "").strip().lower()
    raw_aw = (award_status or "").strip().lower()
    if raw_lc in ("cancelled", "superseded", "duplicate"):
        norm_lc = raw_lc
    elif "annul" in raw_aw:
        norm_lc = "cancelled"
    else:
        norm_lc = "active"

    stored_st = (stored_amount_status or "").strip().lower()
    amt = None if stored_st == "estimated" else normalize_optional_float(amount_ttc)
    est_raw = normalize_optional_float(estimation_mad)
    est = round(est_raw, 2) if (est_raw is not None and est_raw > 0) else None

    if amt is not None:
        if amt < 0:
            status, pub_amt, elig_pub = "invalid", None, False
        elif amt > 0:
            status, pub_amt, elig_pub = "published", round(amt, 2), True
        elif est is not None:
            status, pub_amt, elig_pub = "estimated", None, False
        else:
            status = "unpublished" if zero_means_unpublished else "unknown"
            pub_amt, elig_pub = None, False
    elif est is not None:
        status, pub_amt, elig_pub = "estimated", None, False
    else:
        status, pub_amt, elig_pub = "unknown", None, False

    if norm_lc != "active":
        elig_pub = False
        art91_ok, art91_reason = False, norm_lc
    elif status != "published" or pub_amt is None:
        art91_ok, art91_reason = False, status
    elif norm_tax != "ttc":
        art91_ok, art91_reason = False, f"tax_basis_{norm_tax}"
    else:
        art91_ok, art91_reason = True, None

    return {
        "status": status,
        "published_amount": pub_amt if elig_pub else None,
        "estimated_amount": est,
        "eligible_for_published_stats": elig_pub,
        "tax_basis": norm_tax,
        "record_lifecycle_status": norm_lc,
        "eligible_for_art91_ttc": art91_ok,
        "art91_exclusion_reason": art91_reason,
    }


def evaluate_art91_individual_bdc(
    amount_ttc: Any,
    *,
    tax_basis: Optional[str] = None,
    record_lifecycle_status: Optional[str] = None,
    award_status: Optional[str] = None,
    amount_status: Optional[str] = None,
    ceiling_mad: float = LEGAL_BDC_CEILING_MAD,
) -> Dict[str, Any]:
    """
    Assesses a single BDC against the Moroccan Art. 91 ceiling (500,000.00 MAD TTC).
    Only active, published, explicitly TTC amounts are assessable; 500,000.00 is compliant.
    """
    classified = classify_amount_status(
        amount_ttc,
        tax_basis=tax_basis,
        record_lifecycle_status=record_lifecycle_status,
        award_status=award_status,
        stored_amount_status=amount_status,
    )
    if not classified["eligible_for_art91_ttc"]:
        return {
            "assessment": "not_assessable",
            "exceeds_ceiling": None,
            "amount_ttc": None,
            "ceiling_mad": ceiling_mad,
            "exclusion_reason": classified["art91_exclusion_reason"],
        }
    val = float(classified["published_amount"])
    exceeds = val > float(ceiling_mad)
    return {
        "assessment": "exceeds_ceiling" if exceeds else "compliant",
        "exceeds_ceiling": exceeds,
        "amount_ttc": val,
        "ceiling_mad": ceiling_mad,
        "exclusion_reason": None,
    }


def is_coverage_sufficient_for_art91(
    coverage_rows: Iterable[Dict[str, Any]],
    *,
    fiscal_year: int,
    required_families: Sequence[str] = ("bdc_results",),
) -> Dict[str, Any]:
    """
    Determines whether collected portal coverage justifies computing an Art. 91 remaining budget.
    Missing or partial coverage never implies 'not published on portal'.
    """
    by_fam: Dict[str, Dict[str, Any]] = {}
    for row in coverage_rows:
        if int(row.get("fiscal_year") or 0) == int(fiscal_year):
            fam = str(row.get("source_family") or "").strip()
            if fam:
                by_fam[fam] = dict(row)

    missing_or_partial: List[str] = []
    for fam in required_families:
        rec = by_fam.get(fam)
        if not rec:
            missing_or_partial.append(f"{fam}:non_collecte")
        elif str(rec.get("coverage_status") or "").lower() != "complete" or int(rec.get("pages_failed") or 0) > 0:
            missing_or_partial.append(f"{fam}:{rec.get('coverage_status', 'partial')}")

    if not by_fam:
        return {
            "sufficient": False,
            "status": "unknown",
            "reason": "Non trouvé dans les sources collectées (aucun journal de couverture pour cet exercice).",
            "families_checked": list(required_families),
            "gaps": missing_or_partial,
        }
    if missing_or_partial:
        return {
            "sufficient": False,
            "status": "partial",
            "reason": "Couverture partielle ou pages en échec ; reliquat Art. 91 non calculable avec certitude.",
            "families_checked": list(required_families),
            "gaps": missing_or_partial,
        }
    return {
        "sufficient": True,
        "status": "complete",
        "reason": None,
        "families_checked": list(required_families),
        "gaps": [],
    }


def published_award_amount(amount_ttc: Any) -> Optional[float]:
    """Returns the rounded positive MAD amount eligible for published-value math, or None."""
    amt = normalize_optional_float(amount_ttc)
    if amt is None or amt <= 0:
        return None
    return round(amt, 2)


def classify_source_evidence(
    *,
    tender_source_type: Optional[str] = None,
    compound_ref_key: Optional[str] = None,
    tender_id: Optional[int] = None,
    amount_ttc: Any = None,
) -> Dict[str, Any]:
    """
    Classifies AO vs BDC using the documented project rules and surfaces matched rules + conflicts.
    """
    t_src = (tender_source_type or "").strip().lower()
    ck = (compound_ref_key or "").strip()
    tid = tender_id if isinstance(tender_id, int) and not isinstance(tender_id, bool) else None

    matched_rules: List[str] = []
    if t_src == "ao":
        matched_rules.append("tender_source_type_ao")
    if ck.startswith("AO:"):
        matched_rules.append("compound_ref_key_ao_prefix")
    if tid is not None and tid >= AO_PORTAL_ID_THRESHOLD:
        matched_rules.append("synthetic_ao_portal_id")

    resolved_type = "ao" if matched_rules else "bdc"
    conflict = False
    conflict_reason: Optional[str] = None

    if t_src == "bdc" and matched_rules:
        conflict = True
        conflict_reason = "tender_bdc_conflicts_with_ao_signal"
    elif resolved_type == "bdc":
        pub_amt = published_award_amount(amount_ttc)
        if pub_amt is not None and pub_amt > LEGAL_BDC_CEILING_MAD:
            conflict = True
            conflict_reason = "bdc_above_art91_ceiling"

    reason = matched_rules[0] if matched_rules else "default_bdc_no_ao_signal"
    return {
        "source_type": resolved_type,
        "matched_rules": matched_rules,
        "classification_reason": reason,
        "conflict": conflict,
        "conflict_reason": conflict_reason,
        "verification_status": "needs_review" if conflict else "observed",
    }


def classify_winner_identity(winner_name: Optional[str]) -> Dict[str, Any]:
    """Classifies whether a winner string identifies a real company or placeholder/criterion."""
    raw = (winner_name or "").strip()
    if not raw:
        return {
            "winner_status": "missing",
            "canonical_key": None,
            "eligible_for_leaderboard": False,
        }
    if raw == AO_PLACEHOLDER_WINNER or "voir avis ao" in raw.lower():
        return {
            "winner_status": "placeholder",
            "canonical_key": None,
            "eligible_for_leaderboard": False,
        }
    if is_non_company_winner(raw):
        return {
            "winner_status": "criterion_or_invalid",
            "canonical_key": None,
            "eligible_for_leaderboard": False,
        }
    canon = company_group_key(raw) or raw.lower()
    return {
        "winner_status": "identified",
        "canonical_key": canon,
        "eligible_for_leaderboard": True,
    }


def compute_priced_average(amounts: Iterable[Any]) -> Dict[str, Any]:
    """Computes total MAD and average ticket strictly over valid published positive amounts."""
    priced_vals: List[float] = []
    for raw in amounts:
        val = published_award_amount(raw)
        if val is not None:
            priced_vals.append(val)
    priced_count = len(priced_vals)
    total_mad = round(sum(priced_vals), 2)
    avg_mad = round(total_mad / priced_count, 2) if priced_count > 0 else None
    return {
        "total_mad": total_mad,
        "priced_count": priced_count,
        "avg_mad": avg_mad,
    }


def compute_count_and_value_shares(
    *,
    part_count: int,
    total_count: int,
    part_mad: Any,
    total_mad: Any,
) -> Dict[str, float]:
    """Computes count share and published value share independently with divide-by-zero guards."""
    share_count_pct = round((part_count / total_count) * 100.0, 1) if total_count > 0 else 0.0
    p_mad = normalize_optional_float(part_mad) or 0.0
    t_mad = normalize_optional_float(total_mad) or 0.0
    share_mad_pct = round((p_mad / t_mad) * 100.0, 1) if t_mad > 0 and p_mad > 0 else 0.0
    return {
        "share_count_pct": share_count_pct,
        "share_mad_pct": share_mad_pct,
    }


def build_data_trust_summary(
    records: Sequence[Dict[str, Any]],
    *,
    source_type: str = "all",
    date_basis: str = "award",
    filters: Optional[Dict[str, Any]] = None,
    last_ingested_at: Optional[datetime] = None,
    latest_publication_at: Optional[datetime] = None,
    now_utc: Optional[datetime] = None,
    freshness_window_hours: int = 48,
) -> Dict[str, Any]:
    """Builds an additive `data_trust` metadata summary from already-loaded record dicts."""
    total_count = len(records)
    published_count = 0
    estimated_count = 0
    unpublished_count = 0
    unknown_count = 0
    invalid_count = 0
    identified_winners = 0
    unidentified_winners = 0
    warning_count = 0

    for rec in records:
        amt_info = classify_amount_status(
            rec.get("amount_ttc"),
            rec.get("estimation_mad"),
        )
        st = amt_info["status"]
        if st == "published":
            published_count += 1
        elif st == "estimated":
            estimated_count += 1
        elif st == "unpublished":
            unpublished_count += 1
        elif st == "invalid":
            invalid_count += 1
            warning_count += 1
        else:
            unknown_count += 1

        w_info = classify_winner_identity(rec.get("winner_name"))
        if w_info["eligible_for_leaderboard"]:
            identified_winners += 1
        else:
            unidentified_winners += 1

        ev = classify_source_evidence(
            tender_source_type=rec.get("tender_source_type"),
            compound_ref_key=rec.get("compound_ref_key"),
            tender_id=rec.get("tender_id"),
            amount_ttc=rec.get("amount_ttc"),
        )
        if ev["conflict"]:
            warning_count += 1

    priced_ratio_pct = round((published_count / total_count) * 100.0, 1) if total_count > 0 else 0.0

    ref_now = now_utc or datetime.now(timezone.utc)
    if last_ingested_at is not None:
        ing_aware = last_ingested_at if last_ingested_at.tzinfo else last_ingested_at.replace(tzinfo=timezone.utc)
        age_hours = (ref_now - ing_aware).total_seconds() / 3600.0
        freshness_status = "current" if age_hours <= freshness_window_hours else "stale"
    else:
        ing_aware = None
        freshness_status = "unknown"

    if total_count == 0:
        quality_status = "empty"
    elif priced_ratio_pct >= 90.0 and warning_count == 0:
        quality_status = "complete"
    else:
        quality_status = "partial"

    return {
        "contract_version": 1,
        "filters": {
            "source_type": (source_type or "all").strip().lower(),
            "date_basis": (date_basis or "award").strip().lower(),
            **(filters or {}),
        },
        "coverage": {
            "total_count": total_count,
            "published_amount_count": published_count,
            "estimated_amount_count": estimated_count,
            "unpublished_amount_count": unpublished_count,
            "unknown_amount_count": unknown_count,
            "invalid_amount_count": invalid_count,
            "priced_ratio_pct": priced_ratio_pct,
            "identified_winner_count": identified_winners,
            "unidentified_winner_count": unidentified_winners,
        },
        "freshness": {
            "last_ingested_at": ing_aware.isoformat() if ing_aware else None,
            "latest_source_publication_date": (
                latest_publication_at.date().isoformat() if isinstance(latest_publication_at, datetime) else None
            ),
            "status": freshness_status,
        },
        "quality": {
            "status": quality_status,
            "warning_count": warning_count,
        },
        "methodology": {
            "amount_basis": "published_awarded_amount_only",
            "average_denominator": "published_amount_count",
        },
    }
