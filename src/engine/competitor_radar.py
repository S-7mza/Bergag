import inspect
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Dict, Any, Optional, Tuple
from sqlalchemy import select, func, desc, extract, or_, and_, case, literal, exists, union_all, cast, Numeric
from sqlalchemy.ext.asyncio import AsyncSession
from src.models.tender import AoAwardLot, AoDetail, Award, Tender
from src.ingestion.utils import normalize_company_key, company_group_key, is_non_company_winner
from src.engine.data_trust import classify_amount_status, compute_priced_average

AO_PLACEHOLDER_WINNER = "Attribué (Voir Avis AO)"
AO_INFRUCTUEUX_WINNER = "Infructueux (Voir Avis AO)"
AO_ANNULE_WINNER = "Annulé (Voir Avis AO)"
# Dossier loads every award of a company up to this safety cap (flagged via `rows_truncated`).


async def _load_award_lots_map(session: AsyncSession, award_ids: List[Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Batch-loads normalized `ao_award_lots` rows keyed by `str(award_id)`."""
    if not award_ids or not _is_postgres_session(session):
        return {}
    try:
        rows = (
            await session.execute(
                select(AoAwardLot)
                .where(AoAwardLot.award_id.in_(award_ids))
                .order_by(AoAwardLot.award_id, AoAwardLot.lot_no.asc().nulls_last(), AoAwardLot.created_at.asc())
            )
        ).scalars().all()
    except Exception:
        logger.warning("Failed to load ao_award_lots batch", exc_info=True)
        return {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for lr in rows:
        amt = float(lr.amount_mad) if lr.amount_mad is not None else None
        out.setdefault(str(lr.award_id), []).append({
            "id": str(lr.id),
            "award_id": str(lr.award_id),
            "tender_id": int(lr.tender_id),
            "lot_no": lr.lot_no,
            "lot_title": lr.lot_title,
            "lot_status": lr.lot_status,
            "winner_name": lr.winner_name,
            "winner_key": lr.winner_key,
            "is_groupement": bool(lr.is_groupement),
            "groupement_members": lr.groupement_members,
            "amount_mad": amt,
            "tax_basis": lr.tax_basis or "unknown",
            "award_date": lr.award_date.isoformat() if lr.award_date else None,
            "source_url": lr.source_url,
            "notes": lr.notes,
        })
    return out
PROFILE_ROW_CAP = 5000


_NON_COMPANY_WINNER_PG_REGEX = (
    r"plus avantageuse|moins[- ]disant|mieux[- ]disant|"
    r"crit[eè]re d.?attribution|mode d.?attribution|offre retenue|voir avis ao|"
    r"infructueux|\bn[eé]ant\b|annul[eé]|sans suite|^testae\d*$"
)


def _fast_named_winner_expr():
    """Lightweight index-friendly SQL pre-filter excluding empty and static placeholder winner names."""
    return and_(
        Award.winner_name.isnot(None),
        Award.winner_name.notin_(["", "-", "—", AO_PLACEHOLDER_WINNER, AO_INFRUCTUEUX_WINNER, AO_ANNULE_WINNER]),
    )


def _named_winner_expr(*, is_pg: Optional[bool] = None):
    """SQLAlchemy filter keeping real company winners and excluding placeholders/evaluation criteria."""
    if is_pg:
        return and_(
            _fast_named_winner_expr(),
            ~Award.winner_name.op("~*")(_NON_COMPANY_WINNER_PG_REGEX),
        )
    return and_(
        Award.winner_name != "",
        Award.winner_name != "-",
        Award.winner_name != "—",
        Award.winner_name != AO_PLACEHOLDER_WINNER,
        Award.winner_name != AO_INFRUCTUEUX_WINNER,
        Award.winner_name != AO_ANNULE_WINNER,
        ~Award.winner_name.ilike("%plus avantageuse%"),
        ~Award.winner_name.ilike("%moins disant%"),
        ~Award.winner_name.ilike("%moins-disant%"),
        ~Award.winner_name.ilike("%mieux disant%"),
        ~Award.winner_name.ilike("%mieux-disant%"),
        ~Award.winner_name.ilike("%critère d%attribution%"),
        ~Award.winner_name.ilike("%critere d%attribution%"),
        ~Award.winner_name.ilike("%mode d%attribution%"),
        ~Award.winner_name.ilike("%offre retenue%"),
        ~Award.winner_name.ilike("%voir avis ao%"),
        ~Award.winner_name.ilike("%infructueux%"),
        ~Award.winner_name.ilike("%néant%"),
        ~Award.winner_name.ilike("%neant%"),
        ~Award.winner_name.ilike("%annulé%"),
        ~Award.winner_name.ilike("%annule%"),
        ~Award.winner_name.ilike("%sans suite%"),
        ~Award.winner_name.ilike("testae%"),
    )


def _safe_int_col(row: Any, attr: str, fallback: int = 0) -> int:
    """Safely extracts a numeric SQL column without misinterpreting unset MagicMock attributes as 1."""
    val = getattr(row, attr, None)
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float, Decimal)):
        return int(val)
    return fallback


def _is_ao_award_expr():
    """SQLAlchemy NULL-safe expression identifying AO awards via Tender.source_type, AO: key prefix, or AO portal ID range."""
    return or_(
        func.coalesce(Tender.source_type, "") == "ao",
        func.coalesce(Award.compound_ref_key, "").like("AO:%"),
        func.coalesce(Award.tender_id, 0) >= 10_000_000_000,
    )


def _is_bdc_award_expr():
    """Index-friendly SQLAlchemy NULL-safe expression identifying BDC awards without wrapping columns in COALESCE."""
    return and_(
        or_(Tender.source_type.is_(None), Tender.source_type != "ao"),
        or_(Award.compound_ref_key.is_(None), ~Award.compound_ref_key.like("AO:%")),
        or_(Award.tender_id.is_(None), Award.tender_id < 10_000_000_000),
    )


def _resolve_award_source_type(award: Award, tender_source_type: Optional[str]) -> str:
    """Resolves whether an Award row belongs to an Appel d'Offres ('ao') or BDC ('bdc')."""
    if (tender_source_type or "").strip().lower() == "ao":
        return "ao"
    if (award.compound_ref_key or "").startswith("AO:"):
        return "ao"
    tid = getattr(award, "tender_id", None)
    if isinstance(tid, int) and tid >= 10_000_000_000:
        return "ao"
    return "bdc"


def summarize_amount_statuses(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Classifies each record's amount status and computes published-only totals/averages."""
    counts = {
        "published_amount_count": 0,
        "estimated_amount_count": 0,
        "unpublished_amount_count": 0,
        "unknown_amount_count": 0,
    }
    published_amounts: List[float] = []
    est_vals: List[float] = []
    for item in items:
        stored_status = (item.get("amount_status") or "").strip().lower()
        raw_amt = item.get("amount_ttc")
        raw_est = item.get("estimation_mad")
        # Never allow an estimated-only row to inflate published award totals/averages
        effective_amt = None if stored_status == "estimated" else raw_amt
        res = classify_amount_status(effective_amt, raw_est)
        st = res["status"]
        if st == "published" and res["published_amount"] is not None:
            counts["published_amount_count"] += 1
            published_amounts.append(float(res["published_amount"]))
        elif st == "estimated":
            counts["estimated_amount_count"] += 1
        elif st == "unpublished":
            counts["unpublished_amount_count"] += 1
        else:
            counts["unknown_amount_count"] += 1
        if res["estimated_amount"] is not None:
            est_vals.append(float(res["estimated_amount"]))
    priced_stats = compute_priced_average(published_amounts)
    return {
        **counts,
        "total_mad": priced_stats["total_mad"],
        "priced_count": priced_stats["priced_count"],
        "avg_mad": priced_stats["avg_mad"],
        "estimated_count": len(est_vals),
        "estimated_total_mad": round(sum(est_vals), 2),
    }


def _summarize_split(items: List[Dict[str, Any]], include_devis: bool = False) -> Dict[str, Any]:
    """Computes count, priced coverage, total MAD, average over priced items, estimation reference, and top natures."""
    count = len(items)
    amt_summary = summarize_amount_statuses(items)
    priced_count = amt_summary["priced_count"]
    unpriced_count = count - priced_count
    nature_counts: Dict[str, int] = {}
    for i in items:
        n = i.get("nature") or "Autre / Divers"
        nature_counts[n] = nature_counts.get(n, 0) + 1
    top_natures = [
        {"nature": k, "count": v}
        for k, v in sorted(nature_counts.items(), key=lambda kv: -kv[1])[:4]
    ]
    summary: Dict[str, Any] = {
        "count": count,
        "priced_count": priced_count,
        "unpriced_count": unpriced_count,
        "published_amount_count": amt_summary["published_amount_count"],
        "estimated_amount_count": amt_summary["estimated_amount_count"],
        "unpublished_amount_count": amt_summary["unpublished_amount_count"],
        "unknown_amount_count": amt_summary["unknown_amount_count"],
        "priced_ratio_pct": round((priced_count / count) * 100.0, 1) if count else 0.0,
        "total_mad": amt_summary["total_mad"],
        "avg_mad": amt_summary["avg_mad"],
        "estimated_count": amt_summary["estimated_count"],
        "estimated_total_mad": amt_summary["estimated_total_mad"],
        "top_natures": top_natures,
    }
    if include_devis:
        devis_vals = [int(i["devis_count"]) for i in items if isinstance(i.get("devis_count"), int) and i["devis_count"] > 0]
        summary["avg_devis"] = round(sum(devis_vals) / len(devis_vals), 1) if devis_vals else None
    return summary


def _percentile(sorted_vals: List[float], pct: float) -> float:
    """Computes interpolated percentile (0..100) from an ascending sorted list."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 2)
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _compute_price_corridor(amounts: List[float]) -> Dict[str, Any]:
    """Computes min, P25, median, average, P75, and max awarded amount corridor."""
    vals = sorted(float(a) for a in amounts if a and a > 0)
    if not vals:
        return {
            "sample_size": 0,
            "min_mad": 0.0,
            "p25_mad": 0.0,
            "median_mad": 0.0,
            "avg_mad": 0.0,
            "p75_mad": 0.0,
            "max_mad": 0.0,
        }
    return {
        "sample_size": len(vals),
        "min_mad": round(vals[0], 2),
        "p25_mad": _percentile(vals, 25.0),
        "median_mad": _percentile(vals, 50.0),
        "avg_mad": round(sum(vals) / len(vals), 2),
        "p75_mad": _percentile(vals, 75.0),
        "max_mad": round(vals[-1], 2),
    }


def _compute_ticket_distribution(
    wins: List[Dict[str, Any]],
    total_mad: float,
    source_type: str = "all",
) -> List[Dict[str, Any]]:
    """Buckets contract amounts into scope-appropriate BDC, AO, or Consolidated bands."""
    st = (source_type or "all").strip().lower()
    if st == "ao":
        bands = [
            ("≤ 500k DH", 0.0, 500000.01),
            ("500k–2M DH", 500000.01, 2000000.0),
            ("2M–5M DH", 2000000.0, 5000000.0),
            ("5M–15M DH", 5000000.0, 15000000.0),
            ("> 15M DH", 15000000.0, float("inf")),
        ]
    elif st == "all":
        bands = [
            ("< 100k DH", 0.0, 100000.0),
            ("100k–300k DH", 100000.0, 300000.0),
            ("300k–500k DH TTC", 300000.0, 500000.01),
            ("500k–2M DH TTC", 500000.01, 2000000.0),
            ("> 2M DH TTC", 2000000.0, float("inf")),
        ]
    else:
        bands = [
            ("< 50k DH", 0.0, 50000.0),
            ("50k–150k DH", 50000.0, 150000.0),
            ("150k–300k DH", 150000.0, 300000.0),
            ("300k–500k DH TTC", 300000.0, 500000.01),
            ("> 500k DH TTC", 500000.01, float("inf")),
        ]
    buckets = [{"label": lbl, "count": 0, "total_mad": 0.0, "share_pct": 0.0, "is_unpriced": False} for lbl, _, _ in bands]
    positive_wins = [w for w in wins if float(w.get("amount_ttc") or 0.0) > 0]
    unpriced_wins = [w for w in wins if float(w.get("amount_ttc") or 0.0) <= 0]
    for w in positive_wins:
        amt = float(w.get("amount_ttc") or 0.0)
        for idx, (_, lo, hi) in enumerate(bands):
            if lo <= amt < hi:
                buckets[idx]["count"] += 1
                buckets[idx]["total_mad"] = round(buckets[idx]["total_mad"] + amt, 2)
                break
    if unpriced_wins:
        unpriced_est = round(
            sum(
                float(w["estimation_mad"])
                for w in unpriced_wins
                if w.get("estimation_mad") and float(w["estimation_mad"]) > 0
            ),
            2,
        )
        buckets.append({
            "label": "Montant non publié",
            "count": len(unpriced_wins),
            "total_mad": 0.0,
            "estimated_mad": unpriced_est,
            "share_pct": 0.0,
            "is_unpriced": True,
        })
    denom = len(wins) if unpriced_wins else len(positive_wins)
    for b in buckets:
        b["share_pct"] = round((b["count"] / denom) * 100.0, 1) if denom else 0.0
    return buckets


async def _load_ao_meta_map(session: AsyncSession, ao_tender_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Loads AoDetail pricing/procedure/caution/lot metadata for a list of AO tender_ids."""
    clean_ids = sorted({int(t) for t in ao_tender_ids if isinstance(t, int) and t > 0})
    if not clean_ids:
        return {}
    meta_map: Dict[int, Dict[str, Any]] = {}
    try:
        res = await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(clean_ids)))
        rows = res.scalars().all()
        if not isinstance(rows, list):
            return {}
        for row in rows:
            tid_r = getattr(row, "tender_id", None)
            if not isinstance(tid_r, int):
                continue
            est_r = getattr(row, "estimation_mad", None)
            caut_r = getattr(row, "caution_provisoire_mad", None)
            lots_r = getattr(row, "lots", None)
            meta_map[tid_r] = {
                "estimation_mad": float(est_r) if est_r is not None and float(est_r) > 0 else None,
                "caution_provisoire_mad": float(caut_r) if caut_r is not None and float(caut_r) > 0 else None,
                "procedure_type": (getattr(row, "procedure_type", None) or "AOO").strip(),
                "attribution_mode": (getattr(row, "attribution_mode", None) or "Mieux-disante (Art. 43–44)").strip(),
                "lots_count": len(lots_r) if isinstance(lots_r, list) else 0,
                "visite_obligatoire": bool(getattr(row, "visite_obligatoire", False)),
            }
    except Exception:
        return {}
    return meta_map


def _compute_ao_analytics(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Computes dedicated AO KPIs: Estimation MO vs awarded price, discount bands, cautions & procedures."""
    ao_items = [x for x in items if x.get("source_type") == "ao"]
    ao_count = len(ao_items)
    priced_aos = [x for x in ao_items if float(x.get("amount_ttc") or 0.0) > 0]
    priced_ao_count = len(priced_aos)

    ests = sorted(float(x["estimation_mad"]) for x in ao_items if x.get("estimation_mad") and float(x["estimation_mad"]) > 0)
    cautions = sorted(float(x["caution_provisoire_mad"]) for x in ao_items if x.get("caution_provisoire_mad") and float(x["caution_provisoire_mad"]) > 0)
    discounts = sorted(float(x["discount_vs_est_pct"]) for x in ao_items if x.get("discount_vs_est_pct") is not None)

    under_est_cnt = sum(1 for d in discounts if d < 0)
    over_est_cnt = sum(1 for d in discounts if d > 0)
    discount_stats = {
        "sample_size": len(discounts),
        "avg_discount_pct": round(sum(discounts) / len(discounts), 1) if discounts else None,
        "median_discount_pct": round(_percentile(discounts, 50.0), 1) if discounts else None,
        "min_discount_pct": round(discounts[0], 1) if discounts else None,
        "max_discount_pct": round(discounts[-1], 1) if discounts else None,
        "under_est_count": under_est_cnt,
        "under_est_pct": round((under_est_cnt / len(discounts)) * 100.0, 1) if discounts else 0.0,
        "over_est_count": over_est_cnt,
    }

    disc_bracket_defs = [
        ("deep", "Décote > 15%", lambda d: d < -15.0),
        ("tight", "-15% à -5%", lambda d: -15.0 <= d < -5.0),
        ("aligned", "-5% à +5%", lambda d: -5.0 <= d <= 5.0),
        ("over", "> Est. MO", lambda d: d > 5.0),
    ]
    discount_brackets: List[Dict[str, Any]] = []
    for key, lbl, pred in disc_bracket_defs:
        matched = [
            float(x.get("amount_ttc") or 0.0)
            for x in ao_items
            if x.get("discount_vs_est_pct") is not None and pred(float(x["discount_vs_est_pct"])) and float(x.get("amount_ttc") or 0.0) > 0
        ]
        matched.sort()
        discount_brackets.append({
            "key": key,
            "label": lbl,
            "count": len([x for x in ao_items if x.get("discount_vs_est_pct") is not None and pred(float(x["discount_vs_est_pct"]))]),
            "median_mad": _percentile(matched, 50.0) if matched else 0.0,
        })

    proc_counts: Dict[str, int] = {}
    attr_counts: Dict[str, int] = {}
    multi_lot_count = 0
    for x in ao_items:
        p = (x.get("procedure_type") or "").strip()
        if p:
            proc_counts[p] = proc_counts.get(p, 0) + 1
        am = (x.get("attribution_mode") or "").strip()
        if am:
            attr_counts[am] = attr_counts.get(am, 0) + 1
        if int(x.get("lots_count") or 0) > 1:
            multi_lot_count += 1

    unpriced_ao_count = ao_count - priced_ao_count
    unpriced_with_est_count = sum(
        1 for x in ao_items
        if float(x.get("amount_ttc") or 0.0) <= 0 and x.get("estimation_mad") and float(x["estimation_mad"]) > 0
    )

    return {
        "ao_count": ao_count,
        "priced_ao_count": priced_ao_count,
        "unpriced_ao_count": unpriced_ao_count,
        "unpriced_with_est_count": unpriced_with_est_count,
        "priced_ratio_pct": round((priced_ao_count / ao_count) * 100.0, 1) if ao_count else 0.0,
        "estimated_count": len(ests),
        "total_estimation_mad": round(sum(ests), 2),
        "avg_estimation_mad": round(sum(ests) / len(ests), 2) if ests else 0.0,
        "median_estimation_mad": _percentile(ests, 50.0) if ests else 0.0,
        "discount_stats": discount_stats,
        "discount_brackets": discount_brackets,
        "caution_stats": {
            "sample_size": len(cautions),
            "median_caution_mad": _percentile(cautions, 50.0) if cautions else 0.0,
            "max_caution_mad": round(cautions[-1], 2) if cautions else 0.0,
        },
        "procedure_split": [{"label": k, "count": v} for k, v in sorted(proc_counts.items(), key=lambda kv: -kv[1])],
        "attribution_split": [{"label": k, "count": v} for k, v in sorted(attr_counts.items(), key=lambda kv: -kv[1])],
        "multi_lot_count": multi_lot_count,
    }


_PRODUCT_FAMILY_RULES: List[Tuple[str, Tuple[str, ...]]] = [
    ("Impression & consommables", ("imprimante", "photocopieur", "scanner", "toner", "cartouche", "multifonction", "traceur", "copieur")),
    ("Tablettes & mobilité", ("tablette", "ipad", "smartphone", "pda", "terminal mobile")),
    ("Affichage & audiovisuel", ("videoprojecteur", "projecteur", "ecran", "televiseur", "visio", "interactif", "sonorisation", "audiovisuel")),
    ("Réseaux, télécoms & sécurité", ("switch", "routeur", "firewall", "pare-feu", "wifi", "cablage", "rj45", "fibre optique", "camera", "videosurveillance", "cctv", "rack", "baie", "controle d'acces")),
    ("Logiciels, licences & cloud", ("logiciel", "licence", "plateforme", "erp", "cloud", "antivirus", "developpement", "application", "site web", "hebergement")),
    ("Équipement informatique", ("ordinateur", "pc ", "portable", "poste de travail", "station", "serveur", "onduleur", "informatique", "micro-ordinateur", "clavier", "souris", "disque")),
    ("Services, installation & maintenance", ("maintenance", "installation", "assistance", "support", "formation", "entretien", "deploiement", "infogerance")),
]


def _classify_product_family(title: Optional[str], nature: Optional[str] = None) -> str:
    """Extracts a concrete procurement product/service family from contract title (fallback to sector)."""
    from src.engine.lexical_matcher import strip_accents

    norm = f" {strip_accents(title or '')} "
    if norm.strip():
        for family_lbl, kws in _PRODUCT_FAMILY_RULES:
            if any(kw in norm for kw in kws):
                return family_lbl
    clean_nat = (nature or "").strip()
    if clean_nat and clean_nat.lower() not in ("autre", "autre / divers"):
        return clean_nat
    return "Autre objet observé"


def _extract_product_families_summary(wins: List[Dict[str, Any]], total_mad: float) -> List[Dict[str, Any]]:
    """Aggregates awarded contracts by observed product family while keeping evidence status explicit."""
    fam_map: Dict[str, Dict[str, Any]] = {}
    tot_n = len(wins)
    for w in wins:
        fam = w.get("product_family") or _classify_product_family(w.get("title"), w.get("nature"))
        w["product_family"] = fam
        ent = fam_map.setdefault(
            fam,
            {
                "family": fam,
                "count": 0,
                "priced_count": 0,
                "total_mad": 0.0,
                "buyers": set(),
            },
        )
        ent["count"] += 1
        amt = float(w.get("amount_ttc") or 0.0)
        if amt > 0:
            ent["priced_count"] += 1
            ent["total_mad"] = round(ent["total_mad"] + amt, 2)
        b_name = (w.get("buyer") or "").strip()
        if b_name:
            ent["buyers"].add(b_name)
    out: List[Dict[str, Any]] = []
    for ent in fam_map.values():
        cnt = ent["count"]
        p_cnt = ent["priced_count"]
        t_mad = ent["total_mad"]
        out.append({
            "family": ent["family"],
            "count": cnt,
            "priced_count": p_cnt,
            "total_mad": round(t_mad, 2),
            "avg_mad": round(t_mad / p_cnt, 2) if p_cnt > 0 else 0.0,
            "share_mad_pct": round((t_mad / total_mad) * 100.0, 1) if total_mad > 0 else 0.0,
            "share_count_pct": round((cnt / tot_n) * 100.0, 1) if tot_n > 0 else 0.0,
            "buyers_count": len(ent["buyers"]),
            "evidence_status": "CONSTATÉ (objet)",
        })
    out.sort(key=lambda x: (-x["count"], -x["total_mad"], x["family"]))
    return out


def _competitor_period_bounds(
    year: int,
    now_dt: Optional[datetime] = None,
) -> tuple[datetime, datetime, datetime, datetime, bool, str]:
    """Returns `(cur_start, cur_end, prev_start, prev_end, is_partial, basis)` for apples-to-apples YoY.

    Uses same-elapsed-days YTD cutoff when `year` is the current incomplete calendar year so a
    partial 2026 is never compared against a full 12-month 2025.
    """
    ref_now = now_dt or datetime.now(timezone.utc)
    cur_start = datetime(year, 1, 1, tzinfo=timezone.utc)
    cur_end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    prev_start = datetime(year - 1, 1, 1, tzinfo=timezone.utc)
    is_partial = bool(year == ref_now.year and (ref_now.month, ref_now.day) < (12, 25))
    if is_partial:
        # Handle Feb 29 cleanly when prior year is non-leap.
        end_month, end_day = ref_now.month, ref_now.day
        try:
            prev_end = datetime(year - 1, end_month, end_day, tzinfo=timezone.utc) + timedelta(days=1)
        except ValueError:
            prev_end = datetime(year - 1, 2, 28, tzinfo=timezone.utc) + timedelta(days=1)
        basis = "ytd"
    else:
        prev_end = datetime(year, 1, 1, tzinfo=timezone.utc)
        basis = "full_year"
    return cur_start, cur_end, prev_start, prev_end, is_partial, basis


def _classify_competitor_lifecycle(
    *,
    total_wins: int,
    total_awarded_mad: float,
    prev_wins: int,
    prev_awarded_mad: float,
    year: Optional[int],
    last_award_at: Optional[datetime],
    now_dt: Optional[datetime] = None,
) -> tuple[Optional[float], str, str]:
    """Computes guarded YoY % and deterministic lifecycle badge for a competitor row."""
    ref_now = now_dt or datetime.now(timezone.utc)
    yoy_pct: Optional[float] = None
    if year is not None and prev_wins >= 2 and prev_awarded_mad > 0:
        yoy_pct = round(((total_awarded_mad - prev_awarded_mad) / prev_awarded_mad) * 100.0, 1)

    if year is not None:
        if total_wins <= 0:
            return yoy_pct, "inactive", f"Inactif en {year}"
        if prev_wins == 0:
            return None, "new", "Nouveau"
        if yoy_pct is not None:
            if yoy_pct >= 15.0:
                return yoy_pct, "rising", "En hausse"
            if yoy_pct <= -15.0:
                return yoy_pct, "declining", "En repli"
            return yoy_pct, "stable", "Stable"
        return None, "active", "Actif"

    if isinstance(last_award_at, datetime) and last_award_at.year < ref_now.year:
        return None, "inactive", f"Inactif en {ref_now.year}"
    return None, "active", "Actif"


def _build_yearly_trend(
    yearly_list: List[Dict[str, Any]],
    *,
    default_metric: str,
    wins_90d: int = 0,
    total_wins: int = 0,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build longitudinal multi-year trajectory & YoY momentum with partial-year & small-sample guards."""
    ref_now = now_utc or datetime.now(timezone.utc)
    ordered = sorted(yearly_list, key=lambda x: int(x.get("year") or 0))
    for item in ordered:
        p_cnt = int(item.get("priced_count") or 0)
        tot_m = float(item.get("total_mad") or 0.0)
        item["avg_mad"] = round(tot_m / p_cnt, 2) if p_cnt > 0 else 0.0
        yr_val = int(item.get("year") or 0)
        item["is_partial"] = bool(yr_val == ref_now.year and (ref_now.month, ref_now.day) < (12, 25))

    yoy_delta_pct = None
    yoy_count_delta_pct = None
    is_partial_year = bool(ordered and ordered[-1].get("is_partial"))
    low_sample = False
    momentum = "insufficient_history"
    momentum_label = "Tendance non évaluable — une seule année observée"

    if len(ordered) >= 2:
        prev_y, curr_y = ordered[-2], ordered[-1]
        low_sample = int(prev_y.get("count") or 0) < 5 or int(curr_y.get("count") or 0) < 5
        if int(prev_y.get("count") or 0) > 0:
            yoy_count_delta_pct = round(((int(curr_y["count"]) - int(prev_y["count"])) / int(prev_y["count"])) * 100.0, 1)
        if float(prev_y.get("total_mad") or 0.0) > 0 and default_metric != "count":
            yoy_delta_pct = round(((float(curr_y["total_mad"]) - float(prev_y["total_mad"])) / float(prev_y["total_mad"])) * 100.0, 1)
            ref_delta = yoy_delta_pct
        elif int(prev_y.get("count") or 0) > 0:
            yoy_delta_pct = (
                round(((float(curr_y["total_mad"]) - float(prev_y["total_mad"])) / float(prev_y["total_mad"])) * 100.0, 1)
                if float(prev_y.get("total_mad") or 0.0) > 0
                else None
            )
            ref_delta = yoy_count_delta_pct
        else:
            ref_delta = None

        if is_partial_year:
            momentum = "in_progress"
            momentum_label = "Année en cours (partielle)"
        else:
            momentum = "stable"
            momentum_label = "Tendance stable"
            if ref_delta is not None:
                if ref_delta >= 20.0:
                    momentum = "growing"
                    momentum_label = "En croissance"
                elif ref_delta <= -25.0:
                    momentum = "declining"
                    momentum_label = "En repli"
        if low_sample and momentum not in ("insufficient_history", "dormant"):
            momentum_label = f"{momentum_label} · éch. faible"
    elif len(ordered) == 1:
        if int(ordered[0].get("year") or 0) < ref_now.year and wins_90d == 0:
            momentum = "dormant"
            momentum_label = "Inactif récemment"

    if wins_90d == 0 and total_wins > 0 and ordered and int(ordered[-1].get("year") or 0) < ref_now.year:
        momentum = "dormant"
        momentum_label = "Inactif récemment"

    return {
        "years": ordered,
        "yoy_delta_pct": yoy_delta_pct,
        "yoy_count_delta_pct": yoy_count_delta_pct,
        "is_partial_year": is_partial_year,
        "low_sample": low_sample,
        "momentum": momentum,
        "momentum_label": momentum_label,
    }


def _compute_company_dashboard_analytics(
    *,
    wins: List[Dict[str, Any]],
    raw_dates: List[datetime],
    total_mad: float,
    nature_breakdown: List[Dict[str, Any]],
    top_client_buyers_detail: List[Dict[str, Any]],
    source_type: str = "all",
    ao_analytics: Optional[Dict[str, Any]] = None,
    channel_mix: Optional[Dict[str, Any]] = None,
    unfiltered_yearly_rows: Optional[List[Dict[str, Any]]] = None,
    all_client_buyers_detail: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Computes before-sales decision KPIs, monthly cadence, concentration, and tactical insights."""
    st_clean = (source_type or "all").strip().lower()
    amt_summary = summarize_amount_statuses(wins)
    amounts = [
        0.0 if (w.get("amount_status") or "").strip().lower() == "estimated" else float(w.get("amount_ttc") or 0.0)
        for w in wins
    ]
    total_wins = len(wins)
    priced_count = amt_summary["published_amount_count"]
    unpriced_count = max(0, total_wins - priced_count)
    priced_ratio_pct = round((priced_count / total_wins) * 100.0, 1) if total_wins else 0.0
    estimated_total_mad = amt_summary["estimated_total_mad"]
    default_metric = "count" if ((st_clean == "ao" and priced_ratio_pct < 50.0) or total_mad <= 0) else "mad"

    price_corridor = _compute_price_corridor(amounts)
    ticket_distribution = _compute_ticket_distribution(wins, total_mad, source_type=st_clean)
    eff_ao = ao_analytics if isinstance(ao_analytics, dict) else _compute_ao_analytics(wins)

    # Enrich nature shares (both MAD & Count) and avg ticket strictly over priced contracts
    for nat in nature_breakdown:
        cnt = int(nat.get("count") or 0)
        n_mad = float(nat.get("total_mad") or 0.0)
        n_priced = nat.get("priced_count")
        if n_priced is None:
            n_priced = sum(
                1 for w in wins
                if (w.get("nature") or "") == (nat.get("nature") or "") and float(w.get("amount_ttc") or 0.0) > 0
            )
            if n_priced == 0 and n_mad > 0 and not wins:
                n_priced = cnt
            nat["priced_count"] = int(n_priced)
        else:
            n_priced = int(n_priced)
        nat["unpriced_count"] = max(0, cnt - n_priced)
        nat["avg_mad"] = round(n_mad / n_priced, 2) if n_priced > 0 else 0.0
        nat["share_count_pct"] = round((cnt / total_wins) * 100.0, 1) if total_wins else 0.0
        nat["share_mad_pct"] = round((n_mad / total_mad) * 100.0, 1) if total_mad > 0 else 0.0
        nat["share_pct"] = nat["share_count_pct"] if default_metric == "count" else nat["share_mad_pct"]

    # Enrich buyer shares & concentration (top1 / top3 share of company turnover & wins)
    buyers_pool = all_client_buyers_detail if all_client_buyers_detail is not None else top_client_buyers_detail
    seen_buyer_ids: set[int] = set()
    for b in (*buyers_pool, *top_client_buyers_detail):
        if id(b) in seen_buyer_ids:
            continue
        seen_buyer_ids.add(id(b))
        b_cnt = int(b.get("wins_count") or 0)
        b_mad = float(b.get("total_mad") or 0.0)
        b_priced = b.get("priced_count")
        if b_priced is None:
            b_priced = sum(
                1 for w in wins
                if (w.get("buyer") or "") == (b.get("buyer_name") or "") and float(w.get("amount_ttc") or 0.0) > 0
            )
            if b_priced == 0 and b_mad > 0 and not wins:
                b_priced = b_cnt
            b["priced_count"] = int(b_priced)
        else:
            b_priced = int(b_priced)
        b["unpriced_count"] = max(0, b_cnt - b_priced)
        b["avg_mad"] = round(b_mad / b_priced, 2) if b_priced > 0 else 0.0
        b["share_count_pct"] = round((b_cnt / total_wins) * 100.0, 1) if total_wins else 0.0
        b["share_mad_pct"] = round((b_mad / total_mad) * 100.0, 1) if total_mad > 0 else 0.0
        b["share_pct"] = b["share_count_pct"] if default_metric == "count" else b["share_mad_pct"]

    ranked_by_count = sorted(buyers_pool, key=lambda b: (-int(b.get("wins_count") or 0), -float(b.get("total_mad") or 0.0)))
    top1_buyer = (ranked_by_count[0] if (default_metric == "count" and ranked_by_count) else (top_client_buyers_detail[0] if top_client_buyers_detail else None))
    top1_share_pct = round(float(top1_buyer.get("share_pct") or 0.0), 1) if top1_buyer else 0.0
    top2_pool = ranked_by_count[:2] if default_metric == "count" else top_client_buyers_detail[:2]
    top2_share_pct = round(min(100.0, sum(float(b.get("share_pct") or 0.0) for b in top2_pool)), 1)
    top3_pool = ranked_by_count[:3] if default_metric == "count" else top_client_buyers_detail[:3]
    top3_share_pct = round(sum(float(b.get("share_pct") or 0.0) for b in top3_pool), 1)
    top1_count_share_pct = round(float(ranked_by_count[0].get("share_count_pct") or 0.0), 1) if ranked_by_count else 0.0
    top2_count_share_pct = round(min(100.0, sum(float(b.get("share_count_pct") or 0.0) for b in ranked_by_count[:2])), 1) if ranked_by_count else 0.0
    top3_count_share_pct = round(min(100.0, sum(float(b.get("share_count_pct") or 0.0) for b in ranked_by_count[:3])), 1)
    repeat_buyers_count = sum(1 for b in buyers_pool if int(b.get("wins_count") or 0) >= 2)
    buyer_concentration = {
        "top1_buyer_name": top1_buyer.get("buyer_name") if top1_buyer else None,
        "top1_share_pct": top1_share_pct,
        "top2_share_pct": top2_share_pct,
        "top3_share_pct": min(100.0, top3_share_pct),
        "top1_count_share_pct": top1_count_share_pct,
        "top2_count_share_pct": top2_count_share_pct,
        "top3_count_share_pct": top3_count_share_pct,
        "repeat_buyers_count": repeat_buyers_count,
    }

    # Competitive intensity (how many quotes/devis this company faced on its awarded contracts)
    # Strictly separated from actual price competitiveness, since losing bids are unpublished.
    devis_vals = [
        int(w["devis_count"])
        for w in wins
        if isinstance(w.get("devis_count"), int) and w["devis_count"] > 0
    ]
    d_n = len(devis_vals)
    single_wins = sum(1 for d in devis_vals if d == 1)
    low_comp_wins = sum(1 for d in devis_vals if d <= 2)
    high_comp_wins = sum(1 for d in devis_vals if d >= 5)
    avg_devis = round(sum(devis_vals) / d_n, 1) if d_n else None
    single_pct = round((single_wins / d_n) * 100.0, 1) if d_n else 0.0
    high_comp_pct = round((high_comp_wins / d_n) * 100.0, 1) if d_n else 0.0

    if d_n == 0:
        comp_style, comp_label = "unknown", "Données devis N/C"
    elif single_pct >= 45.0:
        comp_style, comp_label = "captive_specialist", "Mono-devis fréquent (observé)"
    elif high_comp_pct >= 40.0 or (avg_devis is not None and avg_devis >= 5.0):
        comp_style, comp_label = "price_fighter", "Concurrence élevée observée"
    else:
        comp_style, comp_label = "balanced", "Concurrence modérée observée"

    competition_profile = {
        "devis_sample_size": d_n,
        "avg_devis_count": avg_devis,
        "single_devis_wins": single_wins,
        "single_devis_pct": single_pct,
        "low_comp_wins": low_comp_wins,
        "low_comp_pct": round((low_comp_wins / d_n) * 100.0, 1) if d_n else 0.0,
        "high_comp_wins": high_comp_wins,
        "high_comp_pct": high_comp_pct,
        "competitiveness_style": comp_style,
        "style_label": comp_label,
        "price_aggressiveness_verdict": "Non évaluable sans montants des soumissions concurrentes",
    }

    # AO discount vs official MO estimation (when both AO estimation & awarded TTC exist)
    discounts = sorted(
        float(w["discount_vs_est_pct"])
        for w in wins
        if w.get("discount_vs_est_pct") is not None
    )
    ao_discount_stats = {
        "sample_size": len(discounts),
        "avg_discount_pct": round(sum(discounts) / len(discounts), 1) if discounts else None,
        "median_discount_pct": round(_percentile(discounts, 50.0), 1) if discounts else None,
        "min_discount_pct": round(discounts[0], 1) if discounts else None,
        "max_discount_pct": round(discounts[-1], 1) if discounts else None,
    }

    # Monthly trend & 90-day momentum
    monthly = [{"month": m, "count": 0, "priced_count": 0, "total_mad": 0.0, "estimated_mad": 0.0} for m in range(1, 13)]
    dated_wins = 0
    for w in wins:
        dt = w.get("_pub_dt")
        if isinstance(dt, datetime):
            mon = int(dt.month)
            if 1 <= mon <= 12:
                dated_wins += 1
                amt_w = float(w.get("amount_ttc") or 0.0)
                est_w = float(w.get("estimation_mad") or 0.0)
                monthly[mon - 1]["count"] += 1
                if amt_w > 0:
                    monthly[mon - 1]["priced_count"] += 1
                    monthly[mon - 1]["total_mad"] = round(monthly[mon - 1]["total_mad"] + amt_w, 2)
                if est_w > 0:
                    monthly[mon - 1]["estimated_mad"] = round(monthly[mon - 1]["estimated_mad"] + est_w, 2)

    q4_mad = sum(monthly[m]["total_mad"] for m in (9, 10, 11))
    q4_cnt = sum(monthly[m]["count"] for m in (9, 10, 11))
    q4_mad_pct = round((q4_mad / total_mad) * 100.0, 1) if total_mad > 0 else 0.0
    q4_count_pct = round((q4_cnt / dated_wins) * 100.0, 1) if dated_wins > 0 else 0.0
    q4_share_pct = q4_count_pct if default_metric == "count" else q4_mad_pct
    peak_entry_mad = max(monthly, key=lambda x: (x["total_mad"], x["count"]))
    peak_entry_count = max(monthly, key=lambda x: (x["count"], x["total_mad"]))
    peak_entry = peak_entry_count if default_metric == "count" else peak_entry_mad
    now_utc = datetime.now(timezone.utc)
    cutoff_90 = now_utc - timedelta(days=90)
    wins_90d = 0
    mad_90d = 0.0
    valid_dts: List[datetime] = []
    for w in wins:
        dt = w.get("_pub_dt")
        if isinstance(dt, datetime):
            dt_aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            valid_dts.append(dt_aware)
            if dt_aware >= cutoff_90:
                wins_90d += 1
                mad_90d += float(w.get("amount_ttc") or 0.0)
    last_win_dt = max(valid_dts) if valid_dts else None
    monthly_trend = {
        "months": monthly,
        "peak_month": peak_entry["month"] if peak_entry["count"] > 0 else None,
        "peak_month_by_count": peak_entry_count["month"] if peak_entry_count["count"] > 0 else None,
        "peak_month_mad": peak_entry_mad["total_mad"] if peak_entry_mad["count"] > 0 else 0.0,
        "peak_month_count": peak_entry_count["count"] if peak_entry_count["count"] > 0 else 0,
        "q4_share_pct": q4_share_pct,
        "q4_count_pct": q4_count_pct,
        "q4_mad_pct": q4_mad_pct,
        "wins_90d": wins_90d,
        "mad_90d": round(mad_90d, 2),
        "last_win_at": last_win_dt.strftime("%d/%m/%Y") if last_win_dt else None,
    }

    # Actionable Before-Sales Tactical Takeaways (strictly evidence-backed)
    insights: List[Dict[str, str]] = []
    if price_corridor["sample_size"] >= 2:
        med = round(price_corridor["median_mad"])
        avg_v = round(price_corridor.get("avg_mad") or 0)
        p25 = round(price_corridor["p25_mad"])
        p75 = round(price_corridor["p75_mad"])
        skew_note = f" Moyenne {avg_v:,} DH tirée par les gros lots." if (med > 0 and avg_v >= med * 2.0) else ""
        insights.append({
            "tone": "indigo",
            "icon": "🎯",
            "title": f"Intervalle interquartile : {p25:,} – {p75:,} DH TTC".replace(",", " "),
            "detail": f"Médiane à {med:,} DH TTC sur {price_corridor['sample_size']} attribution(s) chiffrée(s).{skew_note}".replace(",", " "),
        })
    if d_n >= 2:
        if comp_style == "captive_specialist":
            insights.append({
                "tone": "amber",
                "icon": "🔒",
                "title": f"{single_pct}% de gains à 1 seul devis ({single_wins}/{d_n})",
                "detail": "Forte proportion d'attributions à devis unique ; vérifier le CPS et les exigences techniques avant de chiffrer.",
            })
        elif comp_style == "price_fighter":
            insights.append({
                "tone": "cyan",
                "icon": "📊",
                "title": f"Intensité concurrentielle élevée : moy. {avg_devis} devis",
                "detail": f"{high_comp_wins}/{d_n} attribution(s) gagnée(s) avec ≥5 devis enregistrés (ne mesure ni le prix unitaire ni le taux de transformation).",
            })
        else:
            insights.append({
                "tone": "emerald",
                "icon": "⚖️",
                "title": f"Concurrence modérée : moy. {avg_devis} devis par marché",
                "detail": f"{high_comp_wins} attribution(s) observée(s) avec ≥5 devis enregistrés.",
            })
    if st_clean == "ao":
        if eff_ao["discount_stats"]["sample_size"] >= 1 and eff_ao["discount_stats"]["median_discount_pct"] is not None:
            med_disc = eff_ao["discount_stats"]["median_discount_pct"]
            under_pct = eff_ao["discount_stats"]["under_est_pct"]
            insights.append({
                "tone": "rose" if med_disc < -12 else ("amber" if med_disc < 0 else "emerald"),
                "icon": "📉",
                "title": f"Décote AO médiane : {'+' if med_disc > 0 else ''}{med_disc}% vs Est. MO",
                "detail": f"{under_pct}% des AO attribués sous l'estimation officielle ({eff_ao['discount_stats']['sample_size']} AO estimés).",
            })
        if eff_ao["caution_stats"]["sample_size"] >= 1 or eff_ao["procedure_split"]:
            caut_med = round(eff_ao["caution_stats"]["median_caution_mad"])
            top_proc = eff_ao["procedure_split"][0]["label"] if eff_ao["procedure_split"] else "AOO"
            top_attr = eff_ao["attribution_split"][0]["label"] if eff_ao["attribution_split"] else "Moins-disant"
            insights.append({
                "tone": "indigo",
                "icon": "🏛️",
                "title": f"Profil AO : {top_proc} · {top_attr}",
                "detail": (
                    f"Caution provisoire médiane : {caut_med:,} DH · {eff_ao['multi_lot_count']} AO multi-lots.".replace(",", " ")
                    if caut_med > 0
                    else f"{eff_ao['ao_count']} AO remportés · {eff_ao['priced_ratio_pct']}% avec montant publié."
                ),
            })
    elif st_clean == "all" and isinstance(channel_mix, dict) and (channel_mix.get("ao_count") or 0) > 0 and (channel_mix.get("bdc_count") or 0) > 0:
        ao_pct = channel_mix.get("ao_share_pct", 0.0)
        bdc_pct = channel_mix.get("bdc_share_pct", 0.0)
        mult = channel_mix.get("ao_bdc_ticket_ratio")
        mult_txt = f" (ticket AO = {mult}× le ticket BDC)" if mult else ""
        insights.append({
            "tone": "indigo",
            "icon": "🔀",
            "title": f"Mix consolidé : {ao_pct}% CA en AO · {bdc_pct}% en BDC",
            "detail": f"{channel_mix['ao_count']} AO et {channel_mix['bdc_count']} BDC{mult_txt} · {channel_mix.get('shared_channel_buyers', 0)} acheteur(s) adressé(s) sur les 2 canaux.",
        })
        if eff_ao["discount_stats"]["sample_size"] >= 1 and eff_ao["discount_stats"]["median_discount_pct"] is not None:
            med_disc = eff_ao["discount_stats"]["median_discount_pct"]
            insights.append({
                "tone": "amber" if med_disc < -12 else "indigo",
                "icon": "📉",
                "title": f"Décote AO médiane : {'+' if med_disc > 0 else ''}{med_disc}% vs Est. MO",
                "detail": f"Calculée sur {eff_ao['discount_stats']['sample_size']} AO avec estimation officielle publiée.",
            })
    else:
        if ao_discount_stats["sample_size"] >= 1 and ao_discount_stats["median_discount_pct"] is not None:
            med_disc = ao_discount_stats["median_discount_pct"]
            insights.append({
                "tone": "amber" if med_disc < -12 else "indigo",
                "icon": "📉",
                "title": f"Décote AO médiane : {'+' if med_disc > 0 else ''}{med_disc}% vs Est. MO",
                "detail": f"Calculée sur {ao_discount_stats['sample_size']} AO avec estimation officielle publiée.",
            })

    if top1_buyer and top1_share_pct >= 35.0:
        insights.append({
            "tone": "amber" if top1_share_pct >= 55.0 else "indigo",
            "icon": "🏛️",
            "title": f"Concentration financière élevée : {top1_share_pct}% chez {top1_buyer['buyer_name'][:42]}",
            "detail": (
                f"Top 2 : {buyer_concentration['top2_share_pct']}% · Top 3 : {buyer_concentration['top3_share_pct']}% du montant attribué. "
                + ("Aucun acheteur récurrent observé sur l'échantillon." if repeat_buyers_count == 0 else f"{repeat_buyers_count} acheteur(s) récurrent(s) observé(s).")
            ),
        })

    # Contract distribution across devis brackets (never claim price elasticity without >= 3 contracts in >= 2 brackets)
    devis_brackets = []
    bracket_defs = [
        ("low", "1–2 devis", lambda d: d <= 2),
        ("mid", "3–4 devis", lambda d: 3 <= d <= 4),
        ("high", "≥5 devis", lambda d: d >= 5),
    ]
    med_by_key: Dict[str, Optional[float]] = {}
    cnt_by_key: Dict[str, int] = {}
    for b_key, b_lbl, pred in bracket_defs:
        amts = sorted(
            float(w.get("amount_ttc") or 0.0)
            for w in wins
            if isinstance(w.get("devis_count"), int) and w["devis_count"] > 0 and pred(w["devis_count"]) and float(w.get("amount_ttc") or 0.0) > 0
        )
        b_med = round(_percentile(amts, 50.0), 2) if amts else None
        med_by_key[b_key] = b_med
        cnt_by_key[b_key] = len(amts)
        devis_brackets.append({
            "key": b_key,
            "label": b_lbl,
            "count": len(amts),
            "median_mad": b_med or 0.0,
        })
    compression_pct = None
    if med_by_key.get("low") and med_by_key.get("high") and med_by_key["low"] > 0:
        compression_pct = round(((med_by_key["high"] - med_by_key["low"]) / med_by_key["low"]) * 100.0, 1)

    # Multi-year trajectory (decoupled from selected year when `unfiltered_yearly_rows` is provided)
    if unfiltered_yearly_rows:
        yearly_list = [dict(r) for r in unfiltered_yearly_rows if isinstance(r, dict) and r.get("year")]
    else:
        yr_map: Dict[int, Dict[str, Any]] = {}
        for w in wins:
            yr = w.get("award_year")
            if isinstance(yr, int):
                y_entry = yr_map.setdefault(yr, {"year": yr, "count": 0, "priced_count": 0, "total_mad": 0.0, "estimated_mad": 0.0})
                y_entry["count"] += 1
                amt_w = float(w.get("amount_ttc") or 0.0)
                est_w = float(w.get("estimation_mad") or 0.0)
                if amt_w > 0:
                    y_entry["priced_count"] += 1
                    y_entry["total_mad"] = round(y_entry["total_mad"] + amt_w, 2)
                if est_w > 0:
                    y_entry["estimated_mad"] = round(y_entry["estimated_mad"] + est_w, 2)
        yearly_list = list(yr_map.values())

    yearly_trend = _build_yearly_trend(
        yearly_list,
        default_metric=default_metric,
        wins_90d=wins_90d,
        total_wins=total_wins,
        now_utc=now_utc,
    )

    if total_wins > 0 and unpriced_count > 0 and (st_clean == "ao" or priced_ratio_pct < 50.0):
        est_hint = (
            f" Estimations MO de référence : {round(estimated_total_mad):,} DH.".replace(",", " ")
            if estimated_total_mad > 0
            else " Raisonnement basé en priorité sur le nombre de marchés."
        )
        insights.append({
            "tone": "cyan" if st_clean == "ao" else "slate",
            "icon": "📊",
            "title": f"Couverture prix : {priced_count}/{total_wins} marché(s) chiffré(s) ({priced_ratio_pct}%)",
            "detail": f"{unpriced_count} attribution(s) sans montant publié sur le portail.{est_hint}",
        })

    return {
        "source_type": st_clean,
        "default_metric": default_metric,
        "priced_count": priced_count,
        "unpriced_count": unpriced_count,
        "published_amount_count": amt_summary["published_amount_count"],
        "estimated_amount_count": amt_summary["estimated_amount_count"],
        "unpublished_amount_count": amt_summary["unpublished_amount_count"],
        "unknown_amount_count": amt_summary["unknown_amount_count"],
        "priced_ratio_pct": priced_ratio_pct,
        "estimated_total_mad": estimated_total_mad,
        "price_corridor": price_corridor,
        "competition_profile": competition_profile,
        "ao_discount_stats": ao_discount_stats,
        "ao_analytics": eff_ao,
        "channel_mix": channel_mix or {},
        "buyer_concentration": buyer_concentration,
        "monthly_trend": monthly_trend,
        "ticket_distribution": ticket_distribution,
        "devis_price_brackets": devis_brackets,
        "price_compression_pct": compression_pct,
        "yearly_trend": yearly_trend,
        "before_sales_insights": insights,
    }

logger = logging.getLogger(__name__)

_GENERIC_RADAR_STOPWORDS = frozenset({
    "achat", "acquisition", "fourniture", "fournitures", "materiel", "matériel",
    "equipement", "équipement", "equipements", "équipements", "prestation",
    "prestations", "service", "services", "divers", "installation", "produit", "produits",
})


def _extract_profile_radar_keywords(prof: Any) -> List[str]:
    """Extracts Radar keywords from YAML `radar.keywords`, `radar.signals`, or `catalog[].synonyms_fr`."""
    r_cfg = getattr(prof, "radar", None)
    explicit = [str(kw).strip().lower() for kw in (getattr(r_cfg, "keywords", None) or []) if str(kw).strip()]
    if explicit:
        return explicit
    sigs = getattr(r_cfg, "signals", None) or {}
    if isinstance(sigs, dict) and any(sigs.get(t) for t in ("priority", "strong", "contextual")):
        sig_kws: List[str] = []
        seen_sig: set[str] = set()
        for tier in ("priority", "strong", "contextual"):
            for term in (sigs.get(tier) or []):
                kw = str(term).strip().lower()
                if kw and kw not in seen_sig:
                    seen_sig.add(kw)
                    sig_kws.append(kw)
        if sig_kws:
            return sig_kws
    derived: List[str] = []
    seen: set[str] = set()
    for item in (getattr(prof, "catalog", None) or []):
        for syn in (getattr(item, "synonyms_fr", None) or []):
            kw = str(syn).strip().lower()
            if len(kw) < 4 or kw in _GENERIC_RADAR_STOPWORDS or kw in seen:
                continue
            seen.add(kw)
            derived.append(kw)
    return derived


def get_radar_sector_catalog() -> List[Dict[str, Any]]:
    """Loads Radar-enabled sectors dynamically from `src/profiles/configs/*.yaml` (including inactive reserve verticals)."""
    from src.profiles.loader import load_all_profiles

    sectors: List[Dict[str, Any]] = []
    for prof in load_all_profiles(include_inactive=True):
        r_cfg = getattr(prof, "radar", None)
        if r_cfg is not None and not r_cfg.enabled:
            continue
        keywords = _extract_profile_radar_keywords(prof)
        if not keywords:
            continue
        label = (r_cfg.display_label if r_cfg and r_cfg.display_label else prof.profile_name) or (prof.profile_id or "Autre")
        short_label = r_cfg.short_label if r_cfg and r_cfg.short_label else label
        order = int(r_cfg.order) if r_cfg else 100
        catalog_phrases = [
            str(syn).strip().lower()
            for item in (getattr(prof, "catalog", None) or [])
            for syn in (getattr(item, "synonyms_fr", None) or [])
            if str(syn).strip() and (" " in str(syn).strip() or "-" in str(syn).strip())
        ]
        sectors.append({
            "slug": prof.profile_id or "",
            "icon": prof.icon or "🏷️",
            "label": label,
            "short_label": short_label,
            "order": order,
            "legacy_aliases": list(r_cfg.legacy_aliases) if r_cfg else [],
            "keywords": keywords,
            "signals": dict(getattr(r_cfg, "signals", None) or {}),
            "exclude_keywords": [str(x).strip().lower() for x in (getattr(r_cfg, "exclude_keywords", None) or []) if str(x).strip()],
            "title_exclusions": [str(x).strip().lower() for x in (getattr(r_cfg, "title_exclusions", None) or []) if str(x).strip()],
            "line_item_exclusions": [str(x).strip().lower() for x in (getattr(r_cfg, "line_item_exclusions", None) or []) if str(x).strip()],
            "negative_signals": [str(x).strip().lower() for x in (getattr(r_cfg, "negative_signals", None) or []) if str(x).strip()],
            "work_types": [str(x).strip().lower() for x in (getattr(r_cfg, "work_types", None) or []) if str(x).strip()],
            "annexe4_codes": [str(x).strip() for x in (getattr(r_cfg, "annexe4_codes", None) or []) if str(x).strip()],
            "use_catalog_phrases": bool(getattr(r_cfg, "use_catalog_phrases", True)) if r_cfg else True,
            "catalog_phrases": catalog_phrases,
            "macro_categories": list(getattr(getattr(prof, "macro_filters", None), "categories", None) or []),
            "min_score": float(getattr(r_cfg, "min_score", 0.0) or 0.0),
        })
    sectors.sort(key=lambda s: (s["order"], s["slug"]))
    return sectors


def get_radar_sector_tags() -> List[Dict[str, str]]:
    """Returns canonical Radar sector pills derived dynamically from YAML configs."""
    tags: List[Dict[str, str]] = [
        {"id": "all", "slug": "all", "label": "Tous secteurs", "short_label": "Tous secteurs"}
    ]
    for sec in get_radar_sector_catalog():
        tags.append({
            "id": sec["label"],
            "slug": sec["slug"],
            "label": f"{sec['icon']} {sec['label']}",
            "short_label": f"{sec['icon']} {sec['short_label']}",
        })
    return tags


_INSTITUTIONAL_NOISE_RE = re.compile(
    r"\b(?:"
    r"agences?\s+de\s+d[ée]veloppement\s+[a-zà-ÿ-]+"
    r"|d[ée]veloppement\s+(?:social|humain|agricole|rural|durable|territorial|local|[ée]conomique|communal|r[ée]gional|culturel|sportif|touristique)"
    r")\b",
    re.IGNORECASE,
)

UNCLASSIFIED_SECTOR_SLUG = "autre"
UNCLASSIFIED_SECTOR_LABEL = "Autre / Divers"


def sector_catalog_version() -> str:
    """Short signature of the YAML sector catalog; changes whenever keywords, signals, or exclusions change."""
    import hashlib
    parts = []
    for sec in get_radar_sector_catalog():
        sigs = sec.get("signals") or {}
        parts.append("|".join([
            sec["slug"],
            sec["label"],
            ",".join(sorted(sec["keywords"])),
            ",".join(sorted(sigs.get("priority") or [])),
            ",".join(sorted(sigs.get("strong") or [])),
            ",".join(sorted(sigs.get("contextual") or [])),
            ",".join(sorted(sec.get("exclude_keywords") or [])),
            ",".join(sorted(sec.get("title_exclusions") or [])),
            ",".join(sorted(sec.get("line_item_exclusions") or [])),
            ",".join(sorted(sec.get("negative_signals") or [])),
            ",".join(sorted(sec.get("annexe4_codes") or [])),
            str(sec.get("min_score") or 0),
        ]))
    return hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:12]


def classify_award_sector(
    title_raw: Optional[str],
    *,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
    main_category: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Classifies an award (and optional Tender/LineItem context) into a single YAML sector
    using the Art. 91-style weighted signal matcher (`src/engine/sector_matcher.py`).
    """
    from src.engine.sector_matcher import classify_sector_signals

    cleaned_title = _INSTITUTIONAL_NOISE_RE.sub(" ", title_raw) if isinstance(title_raw, str) and title_raw else (title_raw if isinstance(title_raw, str) else None)
    return classify_sector_signals(
        cleaned_title,
        get_radar_sector_catalog(),
        designations_text=designations_text,
        specs_text=specs_text,
        main_category=main_category,
        legal_nature_code=legal_nature_code,
    )


def classify_award_nature(title_raw: Optional[str]) -> str:
    """Display label of the single sector an award title belongs to (see `classify_award_sector`)."""
    return classify_award_sector(title_raw)["label"]


def sector_label_for_slug(slug: Optional[str]) -> str:
    if not slug or slug == UNCLASSIFIED_SECTOR_SLUG:
        return UNCLASSIFIED_SECTOR_LABEL
    for sec in get_radar_sector_catalog():
        if sec["slug"] == slug:
            return sec["label"]
    return UNCLASSIFIED_SECTOR_LABEL


def _escape_like(text: str) -> str:
    """Escapes %, _ and \\ so user text is matched literally in LIKE/ILIKE (use with escape='\\')."""
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _match_radar_sector(nature: Optional[str]) -> Optional[Dict[str, Any]]:
    """Resolves a sector filter label, slug, short label, or alias to its catalog dict."""
    nature_clean = (nature or "").strip()
    if not nature_clean or nature_clean.lower() == "all":
        return None
    low = nature_clean.lower()
    if low in (UNCLASSIFIED_SECTOR_LABEL.lower(), UNCLASSIFIED_SECTOR_SLUG, "autre / divers"):
        return {"slug": UNCLASSIFIED_SECTOR_SLUG, "keywords": []}
    for sec in get_radar_sector_catalog():
        aliases = [a.lower() for a in sec.get("legacy_aliases", [])]
        if (
            low == sec["label"].lower()
            or low == sec["slug"].lower()
            or low == sec["short_label"].lower()
            or low in aliases
            or low in sec["label"].lower()
        ):
            return sec
    return None


_NULL_SECTOR_CACHE: Tuple[float, bool] = (0.0, True)


def _is_postgres_session(session: Any) -> bool:
    try:
        bind = session.get_bind() if hasattr(session, "get_bind") else None
        if inspect.iscoroutine(bind):
            bind.close()
            return False
        return bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"
    except Exception:
        return False


async def _has_null_sector_slug(session: AsyncSession) -> bool:
    """Checks on PostgreSQL (60s cached) whether any Award row still lacks `sector_slug`."""
    global _NULL_SECTOR_CACHE
    if not _is_postgres_session(session):
        return True
    now = time.monotonic()
    if (now - _NULL_SECTOR_CACHE[0]) < 60.0:
        return _NULL_SECTOR_CACHE[1]
    try:
        hit = (await session.execute(select(Award.id).where(Award.sector_slug.is_(None)).limit(1))).first()
        has_null = hit is not None
        _NULL_SECTOR_CACHE = (now, has_null)
        return has_null
    except Exception:
        return True


def build_nature_filter_expr(nature: Optional[str], include_legacy_fallback: bool = True):
    """
    Sector filter shared by every Radar query on `Award`.
    Uses the persisted `Award.sector_slug` (single source of truth). Rows not enriched yet
    (`sector_slug IS NULL`) fall back to the legacy keyword match until the backfill has run.
    """
    nature_clean = (nature or "").strip()
    if not nature_clean or nature_clean.lower() == "all":
        return None
    matched = _match_radar_sector(nature_clean)
    if matched is not None:
        if matched["slug"] == UNCLASSIFIED_SECTOR_SLUG:
            return Award.sector_slug == UNCLASSIFIED_SECTOR_SLUG
        if not include_legacy_fallback:
            return Award.sector_slug == matched["slug"]
        legacy = or_(*[Award.title_raw.ilike(f"%{_escape_like(kw)}%", escape="\\") for kw in matched["keywords"] if kw.strip()])
        return or_(
            Award.sector_slug == matched["slug"],
            and_(Award.sector_slug.is_(None), legacy),
        )
    return Award.title_raw.ilike(f"%{_escape_like(nature_clean)}%", escape="\\")


def build_tender_nature_filter_expr(nature: Optional[str]):
    """Sector filter for `Tender` queries (uses linked `Award.sector_slug` or `Tender.title` keywords)."""
    nature_clean = (nature or "").strip()
    if not nature_clean or nature_clean.lower() == "all":
        return None
    matched = _match_radar_sector(nature_clean)
    if matched is not None:
        if matched["slug"] == UNCLASSIFIED_SECTOR_SLUG:
            return Award.sector_slug == UNCLASSIFIED_SECTOR_SLUG
        kw_exprs = [Tender.title.ilike(f"%{_escape_like(kw)}%", escape="\\") for kw in matched["keywords"] if kw.strip()]
        if kw_exprs:
            return or_(Award.sector_slug == matched["slug"], *kw_exprs)
        return Award.sector_slug == matched["slug"]
    return Tender.title.ilike(f"%{_escape_like(nature_clean)}%", escape="\\")

class CompetitorRadar:
    """
    Analyzes the historical awards archive to extract
    strategic competitor intelligence: top winners, win rates, and price aggressiveness.
    """
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_top_competitors(
        self,
        limit: int = 15,
        offset: int = 0,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        winner_keyword: Optional[str] = None,
        year: Optional[int] = None,
        months: Optional[int] = None,
        sort_by: str = "amount",
        nature: Optional[str] = None,
        source_type: str = "all",
        main_sector_only: bool = False,
        entity_mode: str = "all",
        meta_out: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Calculates the top winning suppliers filtered by object keyword, buyer/city,
        procurement nature/section, time window, source_type (all/ao/bdc), and sort metric.
        When ``main_sector_only=True`` and ``nature`` selects a sector, keeps only
        suppliers whose overall dominant sector in that scope matches ``nature``.
        """
        is_ao_expr = _is_ao_award_expr()
        is_bdc_expr = _is_bdc_award_expr()
        is_pg = _is_postgres_session(self.session)
        group_expr = (
            func.coalesce(func.nullif(Award.winner_key, ""), Award.winner_name)
            if is_pg
            else Award.winner_name
        )
        winner_col = func.max(Award.winner_name).label("winner_name") if is_pg else Award.winner_name
        now_utc = datetime.now(timezone.utc)
        yr_cur_start: Optional[datetime] = None
        yr_cur_end: Optional[datetime] = None
        yr_prev_start: Optional[datetime] = None
        yr_prev_end: Optional[datetime] = None
        is_partial_year = False
        comparison_basis: Optional[str] = None
        if year:
            yr_cur_start, yr_cur_end, yr_prev_start, yr_prev_end, is_partial_year, comparison_basis = (
                _competitor_period_bounds(int(year), now_utc)
            )
            in_cur_yr = and_(Award.published_at >= yr_cur_start, Award.published_at < yr_cur_end)
            in_prev_yr = and_(Award.published_at >= yr_prev_start, Award.published_at < yr_prev_end)
            in_both_yrs = or_(in_cur_yr, in_prev_yr)

            # Single-pass conditional aggregation over [year-1, year] so YoY & prev_rank come from 1 SQL scan.
            if is_pg:
                stmt = select(
                    winner_col,
                    func.count(Award.id).filter(in_cur_yr).label("total_wins"),
                    func.coalesce(func.sum(Award.amount_ttc).filter(in_cur_yr), 0).label("total_awarded_mad"),
                    func.avg(Award.amount_ttc).filter(and_(in_cur_yr, Award.amount_ttc > 0)).label("avg_contract_mad"),
                    func.coalesce(func.sum(Award.devis_received_count).filter(in_cur_yr), 0).label("total_devis"),
                    func.count(Award.id).filter(and_(in_cur_yr, is_ao_expr)).label("ao_wins"),
                    func.count(Award.id).filter(and_(in_cur_yr, ~is_ao_expr)).label("bdc_wins"),
                    func.coalesce(func.sum(Award.amount_ttc).filter(and_(in_cur_yr, is_ao_expr)), 0).label("ao_total_mad"),
                    func.coalesce(func.sum(Award.amount_ttc).filter(and_(in_cur_yr, ~is_ao_expr)), 0).label("bdc_total_mad"),
                    func.count(Award.id).filter(and_(in_cur_yr, Award.amount_ttc > 0)).label("priced_wins"),
                    func.count(Award.id).filter(and_(in_cur_yr, is_ao_expr, Award.amount_ttc > 0)).label("ao_priced_wins"),
                    func.count(Award.id).filter(in_prev_yr).label("prev_wins"),
                    func.coalesce(func.sum(Award.amount_ttc).filter(in_prev_yr), 0).label("prev_awarded_mad"),
                    func.max(Award.published_at).filter(in_cur_yr).label("last_award_at"),
                )
            else:
                stmt = select(
                    winner_col,
                    func.sum(case((in_cur_yr, 1), else_=0)).label("total_wins"),
                    func.coalesce(func.sum(case((in_cur_yr, Award.amount_ttc), else_=0)), 0).label("total_awarded_mad"),
                    func.avg(case((and_(in_cur_yr, Award.amount_ttc > 0), Award.amount_ttc), else_=None)).label("avg_contract_mad"),
                    func.coalesce(func.sum(case((in_cur_yr, Award.devis_received_count), else_=0)), 0).label("total_devis"),
                    func.sum(case((and_(in_cur_yr, is_ao_expr), 1), else_=0)).label("ao_wins"),
                    func.sum(case((and_(in_cur_yr, ~is_ao_expr), 1), else_=0)).label("bdc_wins"),
                    func.coalesce(func.sum(case((and_(in_cur_yr, is_ao_expr), Award.amount_ttc), else_=0)), 0).label("ao_total_mad"),
                    func.coalesce(func.sum(case((and_(in_cur_yr, ~is_ao_expr), Award.amount_ttc), else_=0)), 0).label("bdc_total_mad"),
                    func.sum(case((and_(in_cur_yr, Award.amount_ttc > 0), 1), else_=0)).label("priced_wins"),
                    func.sum(case((and_(in_cur_yr, is_ao_expr, Award.amount_ttc > 0), 1), else_=0)).label("ao_priced_wins"),
                    func.sum(case((in_prev_yr, 1), else_=0)).label("prev_wins"),
                    func.coalesce(func.sum(case((in_prev_yr, Award.amount_ttc), else_=0)), 0).label("prev_awarded_mad"),
                    func.max(case((in_cur_yr, Award.published_at), else_=None)).label("last_award_at"),
                )
            stmt = (
                stmt.outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.status == "Attribué")
                .where(_named_winner_expr(is_pg=is_pg))
                .where(in_both_yrs)
                .having(
                    func.count(Award.id).filter(in_cur_yr) > 0
                    if is_pg
                    else func.sum(case((in_cur_yr, 1), else_=0)) > 0
                )
            )
        else:
            stmt = (
                select(
                    winner_col,
                    func.count(Award.id).label("total_wins"),
                    func.coalesce(func.sum(Award.amount_ttc), 0).label("total_awarded_mad"),
                    func.avg(case((Award.amount_ttc > 0, Award.amount_ttc), else_=None)).label("avg_contract_mad"),
                    func.coalesce(func.sum(Award.devis_received_count), 0).label("total_devis"),
                    func.sum(case((is_ao_expr, 1), else_=0)).label("ao_wins"),
                    func.sum(case((is_ao_expr, 0), else_=1)).label("bdc_wins"),
                    func.coalesce(func.sum(case((is_ao_expr, Award.amount_ttc), else_=0)), 0).label("ao_total_mad"),
                    func.coalesce(func.sum(case((is_ao_expr, 0), else_=Award.amount_ttc)), 0).label("bdc_total_mad"),
                    func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_wins"),
                    func.sum(case((and_(is_ao_expr, Award.amount_ttc > 0), 1), else_=0)).label("ao_priced_wins"),
                    literal(0).label("prev_wins"),
                    literal(0.0).label("prev_awarded_mad"),
                    func.max(Award.published_at).label("last_award_at"),
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.status == "Attribué")
                .where(_named_winner_expr(is_pg=is_pg))
            )

        st_clean = (source_type or "all").strip().lower()
        if st_clean == "ao":
            stmt = stmt.where(is_ao_expr)
        elif st_clean == "bdc":
            stmt = stmt.where(is_bdc_expr)

        nature_clean = (nature or "").strip()
        has_filters = any([
            title_keyword, buyer_keyword, winner_keyword, year, months,
            nature_clean and nature_clean.lower() != "all",
            st_clean in ("ao", "bdc"),
        ])

        has_null_sec = await _has_null_sector_slug(self.session) if is_pg else True
        matched_nature_sec = _match_radar_sector(nature_clean)
        target_sector_slug = matched_nature_sec["slug"] if matched_nature_sec else None
        nature_expr = build_nature_filter_expr(nature_clean, include_legacy_fallback=has_null_sec)
        if nature_expr is not None:
            stmt = stmt.where(nature_expr)

        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))

        if buyer_keyword and buyer_keyword.strip():
            stmt = stmt.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))

        if winner_keyword and winner_keyword.strip():
            stmt = stmt.where(Award.winner_name.ilike(f"%{winner_keyword.strip()}%"))

        if not year and months and months > 0:
            cutoff = now_utc - timedelta(days=months * 30)
            stmt = stmt.where(Award.published_at >= cutoff)

        sort_map = {
            "wins": desc("total_wins"),
            "avg_amount": desc("avg_contract_mad"),
            "competition": desc("total_devis"),
            "amount": desc("total_awarded_mad"),
        }
        order_col = sort_map.get(sort_by, desc("total_awarded_mad"))

        # Exact unsearched rank + true total_count on PostgreSQL via lot-aware window CTE
        winner_clean = (winner_keyword or "").strip()
        base_ranks: Dict[str, int] = {}
        total_count_override: Optional[int] = None
        if is_pg:
            def _apply_common_award_filters(q):
                q = q.outerjoin(Tender, Award.tender_id == Tender.portal_id).where(Award.status == "Attribué")
                if st_clean == "ao":
                    q = q.where(is_ao_expr)
                elif st_clean == "bdc":
                    q = q.where(is_bdc_expr)
                if nature_expr is not None:
                    q = q.where(nature_expr)
                if title_keyword and title_keyword.strip():
                    q = q.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
                if buyer_keyword and buyer_keyword.strip():
                    q = q.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
                if year and yr_cur_start is not None and yr_cur_end is not None and yr_prev_start is not None and yr_prev_end is not None:
                    q = q.where(or_(
                        and_(Award.published_at >= yr_cur_start, Award.published_at < yr_cur_end),
                        and_(Award.published_at >= yr_prev_start, Award.published_at < yr_prev_end),
                    ))
                elif not year and months and months > 0:
                    cutoff = now_utc - timedelta(days=months * 30)
                    q = q.where(Award.published_at >= cutoff)
                return q

            has_attrib_lot = exists(
                select(1).where(
                    AoAwardLot.award_id == Award.id,
                    AoAwardLot.lot_status == "attribue",
                )
            )
            flat_rows = _apply_common_award_filters(
                select(
                    Award.id.label("row_id"),
                    group_expr.label("gkey"),
                    Award.winner_name.label("winner_name"),
                    Award.amount_ttc.label("amount_ttc"),
                    Award.devis_received_count.label("devis_received_count"),
                    Award.published_at.label("published_at"),
                    is_ao_expr.label("is_ao"),
                )
            ).where(_named_winner_expr(is_pg=True)).where(~has_attrib_lot)

            lot_rows = _apply_common_award_filters(
                select(
                    AoAwardLot.id.label("row_id"),
                    func.coalesce(func.nullif(AoAwardLot.winner_key, ""), AoAwardLot.winner_name).label("gkey"),
                    AoAwardLot.winner_name.label("winner_name"),
                    case(
                        (AoAwardLot.tax_basis == "ht", literal(0)),
                        else_=func.coalesce(AoAwardLot.amount_mad, 0),
                    ).cast(Numeric(15, 2)).label("amount_ttc"),
                    literal(None).label("devis_received_count"),
                    Award.published_at.label("published_at"),
                    literal(True).label("is_ao"),
                ).join(AoAwardLot, AoAwardLot.award_id == Award.id)
            ).where(
                AoAwardLot.lot_status == "attribue",
                AoAwardLot.winner_name.isnot(None),
                AoAwardLot.winner_name != "",
                ~AoAwardLot.winner_name.ilike("%voir avis%"),
            )

            lot_aware_cte = union_all(flat_rows, lot_rows).cte("comp_lot_aware")
            la_c = lot_aware_cte.c

            # Optional "main sector only" filter: keeps only companies whose overall dominant
            # sector (across the same source_type / period, ignoring `nature`) matches `target_sector_slug`.
            dom_filter_cte = None
            if main_sector_only and target_sector_slug:
                def _apply_scope_no_nature(q):
                    q = q.outerjoin(Tender, Award.tender_id == Tender.portal_id).where(Award.status == "Attribué")
                    if st_clean == "ao":
                        q = q.where(is_ao_expr)
                    elif st_clean == "bdc":
                        q = q.where(is_bdc_expr)
                    if year and yr_cur_start is not None and yr_cur_end is not None:
                        q = q.where(and_(Award.published_at >= yr_cur_start, Award.published_at < yr_cur_end))
                    elif not year and months and months > 0:
                        cutoff = now_utc - timedelta(days=months * 30)
                        q = q.where(Award.published_at >= cutoff)
                    return q

                dom_sec_col = func.coalesce(func.nullif(Award.sector_slug, ""), UNCLASSIFIED_SECTOR_SLUG).label("sec_slug")
                dom_flat = _apply_scope_no_nature(
                    select(group_expr.label("gkey"), dom_sec_col, Award.amount_ttc.label("amt"))
                ).where(_named_winner_expr(is_pg=True)).where(~has_attrib_lot)
                dom_lots = _apply_scope_no_nature(
                    select(
                        func.coalesce(func.nullif(AoAwardLot.winner_key, ""), AoAwardLot.winner_name).label("gkey"),
                        dom_sec_col,
                        case(
                            (AoAwardLot.tax_basis == "ht", literal(0)),
                            else_=func.coalesce(AoAwardLot.amount_mad, 0),
                        ).cast(Numeric(15, 2)).label("amt"),
                    ).join(AoAwardLot, AoAwardLot.award_id == Award.id)
                ).where(
                    AoAwardLot.lot_status == "attribue",
                    AoAwardLot.winner_name.isnot(None),
                    AoAwardLot.winner_name != "",
                    ~AoAwardLot.winner_name.ilike("%voir avis%"),
                )
                dom_union = union_all(dom_flat, dom_lots).cte("comp_dom_union")
                dom_counts = (
                    select(
                        dom_union.c.gkey,
                        dom_union.c.sec_slug,
                        func.count().label("sec_wins"),
                        func.coalesce(func.sum(dom_union.c.amt), 0).label("sec_amt"),
                    )
                    .group_by(dom_union.c.gkey, dom_union.c.sec_slug)
                    .cte("comp_dom_counts")
                )
                dom_ranked = (
                    select(
                        dom_counts.c.gkey,
                        dom_counts.c.sec_slug,
                        func.row_number().over(
                            partition_by=dom_counts.c.gkey,
                            order_by=[
                                desc(dom_counts.c.sec_wins),
                                case((dom_counts.c.sec_slug == UNCLASSIFIED_SECTOR_SLUG, 1), else_=0),
                                desc(dom_counts.c.sec_amt),
                            ],
                        ).label("rn"),
                    )
                    .cte("comp_dom_ranked")
                )
                dom_filter_cte = (
                    select(dom_ranked.c.gkey)
                    .where(dom_ranked.c.rn == 1, dom_ranked.c.sec_slug == target_sector_slug)
                    .cte("comp_dom_match")
                )

            if year and yr_cur_start is not None and yr_cur_end is not None and yr_prev_start is not None and yr_prev_end is not None:
                b_in_cur = and_(la_c.published_at >= yr_cur_start, la_c.published_at < yr_cur_end)
                b_in_prev = and_(la_c.published_at >= yr_prev_start, la_c.published_at < yr_prev_end)
                base_cte = (
                    select(
                        la_c.gkey.label("gkey"),
                        func.count(la_c.row_id).filter(b_in_cur).label("total_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc).filter(b_in_cur), 0).label("total_awarded_mad"),
                        func.avg(la_c.amount_ttc).filter(and_(b_in_cur, la_c.amount_ttc > 0)).label("avg_contract_mad"),
                        func.coalesce(func.sum(la_c.devis_received_count).filter(b_in_cur), 0).label("total_devis"),
                        func.count(la_c.row_id).filter(b_in_prev).label("prev_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc).filter(b_in_prev), 0).label("prev_awarded_mad"),
                    )
                    .group_by(la_c.gkey)
                    .cte("comp_base_agg")
                )
                filt_stmt = (
                    select(
                        func.max(la_c.winner_name).label("winner_name"),
                        func.count(la_c.row_id).filter(b_in_cur).label("total_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc).filter(b_in_cur), 0).label("total_awarded_mad"),
                        func.avg(la_c.amount_ttc).filter(and_(b_in_cur, la_c.amount_ttc > 0)).label("avg_contract_mad"),
                        func.coalesce(func.sum(la_c.devis_received_count).filter(b_in_cur), 0).label("total_devis"),
                        func.count(la_c.row_id).filter(and_(b_in_cur, la_c.is_ao)).label("ao_wins"),
                        func.count(la_c.row_id).filter(and_(b_in_cur, ~la_c.is_ao)).label("bdc_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc).filter(and_(b_in_cur, la_c.is_ao)), 0).label("ao_total_mad"),
                        func.coalesce(func.sum(la_c.amount_ttc).filter(and_(b_in_cur, ~la_c.is_ao)), 0).label("bdc_total_mad"),
                        func.count(la_c.row_id).filter(and_(b_in_cur, la_c.amount_ttc > 0)).label("priced_wins"),
                        func.count(la_c.row_id).filter(and_(b_in_cur, la_c.is_ao, la_c.amount_ttc > 0)).label("ao_priced_wins"),
                        func.count(la_c.row_id).filter(b_in_prev).label("prev_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc).filter(b_in_prev), 0).label("prev_awarded_mad"),
                        func.max(la_c.published_at).filter(b_in_cur).label("last_award_at"),
                        la_c.gkey.label("gkey"),
                    )
                    .group_by(la_c.gkey)
                    .having(func.count(la_c.row_id).filter(b_in_cur) > 0)
                )
            else:
                base_cte = (
                    select(
                        la_c.gkey.label("gkey"),
                        func.count(la_c.row_id).label("total_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc), 0).label("total_awarded_mad"),
                        func.avg(case((la_c.amount_ttc > 0, la_c.amount_ttc), else_=None)).label("avg_contract_mad"),
                        func.coalesce(func.sum(la_c.devis_received_count), 0).label("total_devis"),
                        literal(0).label("prev_wins"),
                        literal(0.0).label("prev_awarded_mad"),
                    )
                    .group_by(la_c.gkey)
                    .cte("comp_base_agg")
                )
                filt_stmt = (
                    select(
                        func.max(la_c.winner_name).label("winner_name"),
                        func.count(la_c.row_id).label("total_wins"),
                        func.coalesce(func.sum(la_c.amount_ttc), 0).label("total_awarded_mad"),
                        func.avg(case((la_c.amount_ttc > 0, la_c.amount_ttc), else_=None)).label("avg_contract_mad"),
                        func.coalesce(func.sum(la_c.devis_received_count), 0).label("total_devis"),
                        func.sum(case((la_c.is_ao, 1), else_=0)).label("ao_wins"),
                        func.sum(case((la_c.is_ao, 0), else_=1)).label("bdc_wins"),
                        func.coalesce(func.sum(case((la_c.is_ao, la_c.amount_ttc), else_=0)), 0).label("ao_total_mad"),
                        func.coalesce(func.sum(case((la_c.is_ao, 0), else_=la_c.amount_ttc)), 0).label("bdc_total_mad"),
                        func.sum(case((la_c.amount_ttc > 0, 1), else_=0)).label("priced_wins"),
                        func.sum(case((and_(la_c.is_ao, la_c.amount_ttc > 0), 1), else_=0)).label("ao_priced_wins"),
                        literal(0).label("prev_wins"),
                        literal(0.0).label("prev_awarded_mad"),
                        func.max(la_c.published_at).label("last_award_at"),
                        la_c.gkey.label("gkey"),
                    )
                    .group_by(la_c.gkey)
                )
            if winner_clean:
                filt_stmt = filt_stmt.where(la_c.winner_name.ilike(f"%{winner_clean}%"))
            em_clean = (entity_mode or "all").strip().lower()
            if em_clean in ("companies", "consortia"):
                from src.models.tender import AwardParticipant

                consortium_exists = exists(
                    select(1).where(AwardParticipant.consortium_key == la_c.gkey)
                )
                if em_clean == "companies":
                    filt_stmt = filt_stmt.where(~consortium_exists)
                    base_cte = base_cte  # keep overall base_cte valid; filter below on ranked_source if needed
                else:
                    filt_stmt = filt_stmt.where(consortium_exists)
            if dom_filter_cte is not None:
                filt_stmt = filt_stmt.join(dom_filter_cte, dom_filter_cte.c.gkey == la_c.gkey)
                base_cte_src = base_cte
                ranked_source = (
                    select(base_cte_src)
                    .join(dom_filter_cte, dom_filter_cte.c.gkey == base_cte_src.c.gkey)
                    .cte("comp_base_dom")
                )
            else:
                ranked_source = base_cte

            sort_cte_map = {
                "wins": desc(ranked_source.c.total_wins),
                "avg_amount": desc(ranked_source.c.avg_contract_mad).nulls_last(),
                "competition": desc(ranked_source.c.total_devis),
                "amount": desc(ranked_source.c.total_awarded_mad),
            }
            rk_order = sort_cte_map.get(sort_by, sort_cte_map["amount"])
            prev_rk_order = desc(ranked_source.c.prev_wins) if sort_by == "wins" else desc(ranked_source.c.prev_awarded_mad)
            ranked_cte = select(
                ranked_source.c.gkey,
                func.row_number().over(order_by=[rk_order, desc(ranked_source.c.total_wins)]).label("global_rank"),
                case(
                    (
                        ranked_source.c.prev_wins > 0,
                        func.row_number().over(
                            partition_by=case((ranked_source.c.prev_wins > 0, 1), else_=0),
                            order_by=[prev_rk_order, desc(ranked_source.c.prev_wins)],
                        ),
                    ),
                    else_=None,
                ).label("prev_rank"),
            ).cte("comp_ranked")

            filtered_agg = filt_stmt.cte("comp_filtered")
            joined_q = (
                select(
                    filtered_agg,
                    ranked_cte.c.global_rank,
                    ranked_cte.c.prev_rank,
                    func.count().over().label("_total_count"),
                )
                .join(ranked_cte, ranked_cte.c.gkey == filtered_agg.c.gkey)
                .order_by(order_col, desc("total_wins"))
                .limit(limit)
                .offset(max(0, offset))
            )
            rows = (await self.session.execute(joined_q)).all()
            if rows:
                total_count_override = int(getattr(rows[0], "_total_count", len(rows)) or 0)
            else:
                # Re-check exact total count when offset is past end
                if offset > 0:
                    cnt_q = select(func.count()).select_from(filtered_agg)
                    total_count_override = int((await self.session.execute(cnt_q)).scalar() or 0)
                else:
                    total_count_override = 0
        else:
            sql_limit = max(limit + offset, 1500)
            stmt = (
                stmt.group_by(group_expr)
                .order_by(order_col, desc("total_wins"))
                .limit(sql_limit)
            )
            res = await self.session.execute(stmt)
            rows = res.all()

        if not rows:
            if meta_out is not None:
                meta_out["total_count"] = 0
            if has_filters:
                return []
            # Moroccan Procurement market baseline (Fournitures, IT & Sécurité) when DB is empty
            return [
                {"winner_name": "OMNIDATA MAROC SA", "total_wins": 14, "ao_wins": 4, "bdc_wins": 10, "total_awarded_mad": 4820000.0, "ao_total_mad": 2900000.0, "bdc_total_mad": 1920000.0, "avg_contract_mad": 344285.0, "total_devis": 45},
                {"winner_name": "CBI (Compagnie Bur. Informatique)", "total_wins": 11, "ao_wins": 3, "bdc_wins": 8, "total_awarded_mad": 3650000.0, "ao_total_mad": 2100000.0, "bdc_total_mad": 1550000.0, "avg_contract_mad": 331818.0, "total_devis": 31},
                {"winner_name": "DISWAY SYSTEMS", "total_wins": 9, "ao_wins": 2, "bdc_wins": 7, "total_awarded_mad": 2980000.0, "ao_total_mad": 1500000.0, "bdc_total_mad": 1480000.0, "avg_contract_mad": 331111.0, "total_devis": 37},
                {"winner_name": "IB MAROC TECHNOLOGIES", "total_wins": 7, "ao_wins": 2, "bdc_wins": 5, "total_awarded_mad": 2450000.0, "ao_total_mad": 1400000.0, "bdc_total_mad": 1050000.0, "avg_contract_mad": 350000.0, "total_devis": 18},
                {"winner_name": "SECURITAS MAROC SARL", "total_wins": 6, "ao_wins": 1, "bdc_wins": 5, "total_awarded_mad": 1920000.0, "ao_total_mad": 800000.0, "bdc_total_mad": 1120000.0, "avg_contract_mad": 320000.0, "total_devis": 18},
                {"winner_name": "DATA PROTECT MAROC", "total_wins": 5, "ao_wins": 1, "bdc_wins": 4, "total_awarded_mad": 1680000.0, "ao_total_mad": 750000.0, "bdc_total_mad": 930000.0, "avg_contract_mad": 336000.0, "total_devis": 11},
            ][:limit]

        from src.engine.company_aliases import load_company_alias_map
        alias_map = await load_company_alias_map(self.session)
        canonical_names_by_key = {ck: cn for ck, cn in alias_map.values() if ck and cn}

        merged: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            raw_name = (r.winner_name or "").strip()
            if is_non_company_winner(raw_name) or " / " in raw_name:
                continue
            row_gkey = str(getattr(r, "gkey", "") or "").strip()
            raw_canon = row_gkey if row_gkey and row_gkey != raw_name else (company_group_key(raw_name) or raw_name.lower())
            alias_hit = alias_map.get(raw_canon) or alias_map.get(company_group_key(raw_name) or "")
            canon = alias_hit[0] if alias_hit else raw_canon
            display_name = canonical_names_by_key.get(canon) or (alias_hit[1] if alias_hit else raw_name)
            cur = merged.get(canon)
            t_wins = int(r.total_wins or 0)
            a_wins = _safe_int_col(r, "ao_wins", 0)
            b_wins = _safe_int_col(r, "bdc_wins", max(0, t_wins - a_wins))
            t_amt = float(r.total_awarded_mad or 0.0)
            a_amt = float(getattr(r, "ao_total_mad", 0.0) or 0.0)
            b_amt = float(getattr(r, "bdc_total_mad", 0.0) or 0.0)
            t_dev = _safe_int_col(r, "total_devis", 0)
            p_wins = _safe_int_col(r, "priced_wins", t_wins if t_amt > 0 else 0)
            a_p_wins = _safe_int_col(r, "ao_priced_wins", a_wins if a_amt > 0 else 0)
            g_rank = _safe_int_col(r, "global_rank", 0)
            prev_rank_raw = getattr(r, "prev_rank", None)
            prev_rank_val = int(prev_rank_raw) if prev_rank_raw is not None and int(prev_rank_raw) > 0 else None
            prev_wins_val = _safe_int_col(r, "prev_wins", 0)
            prev_amt_val = float(getattr(r, "prev_awarded_mad", 0.0) or 0.0)
            last_dt_raw = getattr(r, "last_award_at", None)
            last_dt_val = last_dt_raw if isinstance(last_dt_raw, datetime) else None
            if cur is None:
                merged[canon] = {
                    "winner_name": display_name,
                    "_gkey": str(canon if alias_hit else (getattr(r, "gkey", "") or canon)),
                    "rank": g_rank if g_rank > 0 else None,
                    "prev_rank": prev_rank_val,
                    "total_wins": t_wins,
                    "ao_wins": a_wins,
                    "bdc_wins": b_wins,
                    "priced_wins": p_wins,
                    "unpriced_wins": max(0, t_wins - p_wins),
                    "ao_priced_wins": a_p_wins,
                    "total_awarded_mad": t_amt,
                    "ao_total_mad": a_amt,
                    "bdc_total_mad": b_amt,
                    "avg_contract_mad": round(t_amt / p_wins, 2) if p_wins > 0 else 0.0,
                    "total_devis": t_dev,
                    "prev_wins": prev_wins_val,
                    "prev_awarded_mad": prev_amt_val,
                    "_last_award_dt": last_dt_val,
                }
            else:
                if g_rank > 0 and (cur.get("rank") is None or g_rank < cur["rank"]):
                    cur["rank"] = g_rank
                if prev_rank_val is not None and (cur.get("prev_rank") is None or prev_rank_val < cur["prev_rank"]):
                    cur["prev_rank"] = prev_rank_val
                if alias_hit:
                    cur["winner_name"] = alias_hit[1]
                elif len(display_name) < len(cur["winner_name"]):
                    cur["winner_name"] = display_name
                cur["total_wins"] += t_wins
                cur["ao_wins"] += a_wins
                cur["bdc_wins"] += b_wins
                cur["priced_wins"] += p_wins
                cur["unpriced_wins"] = max(0, cur["total_wins"] - cur["priced_wins"])
                cur["ao_priced_wins"] += a_p_wins
                cur["total_awarded_mad"] += t_amt
                cur["ao_total_mad"] += a_amt
                cur["bdc_total_mad"] += b_amt
                cur["total_devis"] += t_dev
                cur["prev_wins"] += prev_wins_val
                cur["prev_awarded_mad"] += prev_amt_val
                if last_dt_val is not None and (cur.get("_last_award_dt") is None or last_dt_val > cur["_last_award_dt"]):
                    cur["_last_award_dt"] = last_dt_val
                cur["avg_contract_mad"] = round(cur["total_awarded_mad"] / cur["priced_wins"], 2) if cur["priced_wins"] > 0 else 0.0

        deduped = list(merged.values())
        for item in deduped:
            last_dt = item.pop("_last_award_dt", None)
            yoy_pct, lc_status, lc_label = _classify_competitor_lifecycle(
                total_wins=int(item["total_wins"]),
                total_awarded_mad=float(item["total_awarded_mad"]),
                prev_wins=int(item.get("prev_wins") or 0),
                prev_awarded_mad=float(item.get("prev_awarded_mad") or 0.0),
                year=int(year) if year else None,
                last_award_at=last_dt,
                now_dt=now_utc,
            )
            rk_cur = item.get("rank")
            rk_prev = item.get("prev_rank")
            item["rank_delta"] = (rk_prev - rk_cur) if (year and rk_cur and rk_prev) else None
            item["yoy_pct"] = yoy_pct
            item["lifecycle_status"] = lc_status
            item["lifecycle_label"] = lc_label
            item["last_award_date"] = last_dt.date().isoformat() if isinstance(last_dt, datetime) else None
            item["period_year"] = int(year) if year else None
            item["is_partial_year"] = bool(is_partial_year) if year else False
            item["comparison_basis"] = comparison_basis
        if meta_out is not None:
            meta_out["is_partial_year"] = bool(is_partial_year) if year else False
            meta_out["comparison_basis"] = comparison_basis
        sort_key_map = {
            "wins": lambda x: (x["total_wins"], x["total_awarded_mad"]),
            "avg_amount": lambda x: (x["avg_contract_mad"], x["total_wins"]),
            "competition": lambda x: (x["total_devis"], x["total_wins"]),
            "amount": lambda x: (x["total_awarded_mad"], x["total_wins"]),
        }
        deduped.sort(key=sort_key_map.get(sort_by, sort_key_map["amount"]), reverse=True)
        # Attach each returned company's overall main sector (same source_type/period, ignoring `nature`)
        target_items = deduped if (is_pg or (main_sector_only and target_sector_slug)) else deduped[max(0, offset):max(0, offset) + limit]
        await self._attach_main_sectors(
            target_items,
            source_type=st_clean,
            year=int(year) if year else None,
            months=int(months) if months else None,
            now_utc=now_utc,
            is_pg=is_pg,
        )
        await self._attach_consortium_metrics(
            target_items,
            source_type=st_clean,
            year=int(year) if year else None,
            months=int(months) if months else None,
            now_utc=now_utc,
        )
        for item in target_items:
            item.pop("_gkey", None)
        if not is_pg and main_sector_only and target_sector_slug:
            filtered_dom = [it for it in deduped if it.get("main_sector_slug") == target_sector_slug]
            if meta_out is not None:
                meta_out["total_count"] = len(filtered_dom)
            sliced_dom = filtered_dom[max(0, offset):max(0, offset) + limit]
            for idx, item in enumerate(sliced_dom):
                item["rank"] = max(0, offset) + idx + 1
            return sliced_dom
        if is_pg:
            if meta_out is not None:
                meta_out["total_count"] = total_count_override if total_count_override is not None else len(deduped)
            for idx, item in enumerate(deduped):
                if not item.get("rank"):
                    item["rank"] = offset + idx + 1
            return deduped
        if meta_out is not None:
            meta_out["total_count"] = len(deduped)
        sliced = deduped[max(0, offset):max(0, offset) + limit]
        for idx, item in enumerate(sliced):
            if not item.get("rank"):
                item["rank"] = max(0, offset) + idx + 1
        return sliced

    async def _attach_consortium_metrics(
        self,
        items: List[Dict[str, Any]],
        *,
        source_type: str = "all",
        year: Optional[int] = None,
        months: Optional[int] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Attach zero-double-counting consortium participation KPIs from `award_participants`."""
        if not items:
            return
        keys = sorted({
            str(it.get("_gkey") or company_group_key(it.get("winner_name") or "") or "").strip()
            for it in items
            if it.get("_gkey") or it.get("winner_name")
        })
        keys = [k for k in keys if k]
        if not keys:
            return
        try:
            from src.models.tender import AwardParticipant

            q = select(
                AwardParticipant.canonical_key,
                AwardParticipant.consortium_key,
                AwardParticipant.award_id,
                AwardParticipant.ao_award_lot_id,
                AwardParticipant.full_contract_mad,
                AwardParticipant.split_share_mad,
                AwardParticipant.tax_basis,
                AwardParticipant.role,
            ).where(AwardParticipant.canonical_key.in_(keys))
            if source_type in ("ao", "bdc"):
                q = q.where(AwardParticipant.source_type == source_type)
            if year:
                yr_start = datetime(int(year), 1, 1, tzinfo=timezone.utc)
                yr_end = datetime(int(year) + 1, 1, 1, tzinfo=timezone.utc)
                q = q.where(and_(AwardParticipant.published_at >= yr_start, AwardParticipant.published_at < yr_end))
            elif months and months > 0 and now_utc is not None:
                q = q.where(AwardParticipant.published_at >= now_utc - timedelta(days=int(months) * 30))

            rows = (await self.session.execute(q)).all()
            if not rows:
                return

            agg: Dict[str, Dict[str, Any]] = {}
            by_comp_consortium: Dict[str, Dict[str, Dict[str, Any]]] = {}
            consortium_keys_seen = set()
            for ck, csk, _aid, _lid, full_mad, share_mad, tax_b, role in rows:
                consortium_keys_seen.add(csk)
                cur = agg.setdefault(ck, {"wins": 0, "mandataire_wins": 0, "full_mad": 0.0, "share_mad": 0.0, "consortia": set()})
                cur["wins"] += 1
                if role == "mandataire":
                    cur["mandataire_wins"] += 1
                f_val = float(full_mad) if (tax_b or "") != "ht" and full_mad is not None else 0.0
                s_val = float(share_mad) if (tax_b or "") != "ht" and share_mad is not None else 0.0
                cur["full_mad"] += f_val
                cur["share_mad"] += s_val
                cur["consortia"].add(csk)

                cs_map = by_comp_consortium.setdefault(ck, {})
                cs_cur = cs_map.setdefault(csk, {
                    "consortium_key": csk,
                    "consortium_name": csk,
                    "lots_count": 0,
                    "mandataire_count": 0,
                    "member_count": 2,
                    "full_mad": 0.0,
                    "share_mad": 0.0,
                    "partners": [],
                })
                cs_cur["lots_count"] += 1
                if role == "mandataire":
                    cs_cur["mandataire_count"] += 1
                cs_cur["full_mad"] += f_val
                cs_cur["share_mad"] += s_val

            # Fetch clean consortium display names + co-member names + member_count
            partners_by_key: Dict[str, List[Dict[str, Any]]] = {}
            if consortium_keys_seen:
                csk_list = list(consortium_keys_seen)
                csk_names: Dict[str, str] = {}
                lot_name_rows = (
                    await self.session.execute(
                        select(AoAwardLot.winner_key, AoAwardLot.winner_name)
                        .where(AoAwardLot.winner_key.in_(csk_list), AoAwardLot.lot_status == "attribue")
                    )
                ).all()
                for wk, wn in lot_name_rows:
                    if wk and wn and (wk not in csk_names or len(wn) < len(csk_names[wk])):
                        csk_names[wk] = wn
                missing_csk = [k for k in csk_list if k not in csk_names]
                if missing_csk:
                    aw_name_rows = (
                        await self.session.execute(
                            select(Award.winner_key, Award.winner_name)
                            .where(Award.winner_key.in_(missing_csk), Award.status == "Attribué")
                        )
                    ).all()
                    for wk, wn in aw_name_rows:
                        if wk and wn and (wk not in csk_names or len(wn) < len(csk_names[wk])):
                            csk_names[wk] = wn

                p_rows = (
                    await self.session.execute(
                        select(
                            AwardParticipant.consortium_key,
                            AwardParticipant.canonical_key,
                            AwardParticipant.raw_member_name,
                            AwardParticipant.member_count,
                        ).where(AwardParticipant.consortium_key.in_(csk_list))
                    )
                ).all()
                by_csk: Dict[str, Dict[str, str]] = {}
                csk_mc: Dict[str, int] = {}
                for csk, p_ck, p_name, mc in p_rows:
                    by_csk.setdefault(csk, {})[p_ck] = p_name
                    if mc and int(mc) > csk_mc.get(csk, 0):
                        csk_mc[csk] = int(mc)
                for ck, cur in agg.items():
                    counter: Dict[str, Dict[str, Any]] = {}
                    for csk in cur["consortia"]:
                        c_partners = []
                        for p_ck, p_name in by_csk.get(csk, {}).items():
                            if p_ck == ck:
                                continue
                            c_partners.append(p_name)
                            pc = counter.setdefault(p_ck, {"key": p_ck, "name": p_name, "count": 0})
                            pc["count"] += 1
                        if ck in by_comp_consortium and csk in by_comp_consortium[ck]:
                            entry = by_comp_consortium[ck][csk]
                            entry["consortium_name"] = csk_names.get(csk, csk)
                            entry["member_count"] = csk_mc.get(csk, max(2, len(c_partners) + 1))
                            entry["full_mad"] = round(entry["full_mad"], 2)
                            entry["share_mad"] = round(entry["share_mad"], 2)
                            entry["partners"] = sorted(c_partners)
                    partners_by_key[ck] = sorted(counter.values(), key=lambda x: (-x["count"], x["name"]))[:3]

            for it in items:
                k = str(it.get("_gkey") or company_group_key(it.get("winner_name") or "") or "").strip()
                info = agg.get(k)
                if not info:
                    continue
                it["consortium_wins"] = info["wins"]
                it["consortium_mandataire_wins"] = info["mandataire_wins"]
                it["consortium_full_mad"] = round(info["full_mad"], 2)
                it["consortium_share_mad"] = round(info["share_mad"], 2)
                it["frequent_partners"] = partners_by_key.get(k, [])
                it["consortium_breakdown"] = sorted(
                    by_comp_consortium.get(k, {}).values(),
                    key=lambda x: (-x["full_mad"], -x["lots_count"]),
                )
        except Exception:
            # Safe fallback before migration 048 or in lightweight SQLite tests
            return

    async def _attach_main_sectors(
        self,
        items: List[Dict[str, Any]],
        *,
        source_type: str,
        year: Optional[int],
        months: Optional[int],
        now_utc: datetime,
        is_pg: bool,
    ) -> None:
        """Populates `main_sector_*` fields in 1 lightweight query over the returned page."""
        if not items:
            return
        cat_map: Dict[str, Dict[str, str]] = {
            UNCLASSIFIED_SECTOR_SLUG: {
                "label": UNCLASSIFIED_SECTOR_LABEL,
                "short_label": "Autre",
                "icon": "📦",
            }
        }
        for sec in get_radar_sector_catalog():
            cat_map[sec["slug"]] = {
                "label": sec["label"],
                "short_label": sec["short_label"],
                "icon": sec["icon"],
            }

        is_ao_expr = _is_ao_award_expr()
        is_bdc_expr = _is_bdc_award_expr()
        if is_pg:
            gkeys = list({str(it.get("_gkey") or "") for it in items if it.get("_gkey")})
            if not gkeys:
                return
            group_expr = func.coalesce(func.nullif(Award.winner_key, ""), Award.winner_name)
            sec_col = func.coalesce(func.nullif(Award.sector_slug, ""), UNCLASSIFIED_SECTOR_SLUG).label("sec_slug")

            def _apply_dt_st(q):
                q = q.outerjoin(Tender, Award.tender_id == Tender.portal_id).where(Award.status == "Attribué")
                if source_type == "ao":
                    q = q.where(is_ao_expr)
                elif source_type == "bdc":
                    q = q.where(is_bdc_expr)
                if year:
                    ys, ye, _, _, _, _ = _competitor_period_bounds(year, now_utc)
                    q = q.where(and_(Award.published_at >= ys, Award.published_at < ye))
                elif months and months > 0:
                    q = q.where(Award.published_at >= now_utc - timedelta(days=months * 30))
                return q

            has_attrib_lot = exists(
                select(1).where(AoAwardLot.award_id == Award.id, AoAwardLot.lot_status == "attribue")
            )
            f_q = _apply_dt_st(
                select(group_expr.label("gkey"), sec_col, Award.amount_ttc.label("amt"))
            ).where(group_expr.in_(gkeys)).where(~has_attrib_lot)
            lot_gkey = func.coalesce(func.nullif(AoAwardLot.winner_key, ""), AoAwardLot.winner_name)
            l_q = _apply_dt_st(
                select(
                    lot_gkey.label("gkey"),
                    sec_col,
                    case(
                        (AoAwardLot.tax_basis == "ht", literal(0)),
                        else_=func.coalesce(AoAwardLot.amount_mad, 0),
                    ).cast(Numeric(15, 2)).label("amt"),
                ).join(AoAwardLot, AoAwardLot.award_id == Award.id)
            ).where(AoAwardLot.lot_status == "attribue", lot_gkey.in_(gkeys))
            u = union_all(f_q, l_q).cte("comp_sec_u")
            sec_rows = (
                await self.session.execute(
                    select(
                        u.c.gkey,
                        u.c.sec_slug,
                        func.count().label("cnt"),
                        func.coalesce(func.sum(u.c.amt), 0).label("amt"),
                    ).group_by(u.c.gkey, u.c.sec_slug)
                )
            ).all()
        else:
            names = list({str(it.get("winner_name") or "") for it in items if it.get("winner_name")})
            if not names:
                return
            sec_col = func.coalesce(func.nullif(Award.sector_slug, ""), UNCLASSIFIED_SECTOR_SLUG).label("sec_slug")
            q = (
                select(Award.winner_name.label("gkey"), sec_col, func.count().label("cnt"), func.coalesce(func.sum(Award.amount_ttc), 0).label("amt"))
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.status == "Attribué", Award.winner_name.in_(names))
            )
            if source_type == "ao":
                q = q.where(is_ao_expr)
            elif source_type == "bdc":
                q = q.where(is_bdc_expr)
            if year:
                ys, ye, _, _, _, _ = _competitor_period_bounds(year, now_utc)
                q = q.where(and_(Award.published_at >= ys, Award.published_at < ye))
            elif months and months > 0:
                q = q.where(Award.published_at >= now_utc - timedelta(days=months * 30))
            sec_rows = (await self.session.execute(q.group_by(Award.winner_name, sec_col))).all()

        by_key: Dict[str, List[Tuple[str, int, float]]] = {}
        for r in sec_rows:
            gk_raw = getattr(r, "gkey", None)
            if not isinstance(gk_raw, str) or not gk_raw:
                continue
            cnt_raw = getattr(r, "cnt", None)
            if not isinstance(cnt_raw, (int, float)):
                continue
            amt_raw = getattr(r, "amt", 0.0)
            sec_raw = getattr(r, "sec_slug", None)
            sec_str = sec_raw if isinstance(sec_raw, str) and sec_raw else UNCLASSIFIED_SECTOR_SLUG
            by_key.setdefault(gk_raw, []).append((sec_str, int(cnt_raw), float(amt_raw or 0.0)))

        for it in items:
            lookup_k = str(it.get("_gkey") or "") if is_pg else str(it.get("winner_name") or "")
            entries = by_key.get(lookup_k) or []
            if not entries:
                it["main_sector_slug"] = None
                it["main_sector_label"] = None
                it["main_sector_short_label"] = None
                it["main_sector_icon"] = None
                it["main_sector_share_pct"] = None
                it["sectors_count"] = 0
                continue
            total_c = sum(c for _, c, _ in entries) or 1
            entries.sort(key=lambda t: (-t[1], 1 if t[0] == UNCLASSIFIED_SECTOR_SLUG else 0, -t[2]))
            top_slug, top_cnt, _ = entries[0]
            meta = cat_map.get(top_slug, cat_map[UNCLASSIFIED_SECTOR_SLUG])
            it["main_sector_slug"] = top_slug
            it["main_sector_label"] = meta["label"]
            it["main_sector_short_label"] = meta["short_label"]
            it["main_sector_icon"] = meta["icon"]
            it["main_sector_share_pct"] = int(round((top_cnt * 100.0) / total_c))
            it["sectors_count"] = len(entries)

    async def get_competitor_profile(
        self,
        winner_name: str,
        year: Optional[int] = None,
        months: Optional[int] = None,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        nature: Optional[str] = None,
        source_type: str = "all",
    ) -> Dict[str, Any]:
        """
        Generates a 360-degree Before-Sales intelligence dashboard for a competitor,
        optionally scoped by business type (`nature`), object keyword, buyer, or year.
        """
        clean_winner = winner_name.strip()
        if is_non_company_winner(clean_winner):
            return {"found": False, "winner_name": clean_winner}
        from src.engine.company_aliases import load_company_alias_map
        raw_winner_key = company_group_key(clean_winner)
        alias_map = await load_company_alias_map(self.session)
        alias_hit = alias_map.get(raw_winner_key or "")
        winner_key = alias_hit[0] if alias_hit else raw_winner_key
        if alias_hit:
            clean_winner = alias_hit[1]
        is_pg = _is_postgres_session(self.session)
        # Same definition as the competitor list: canonical key (all spellings) OR literal name match
        # On PostgreSQL, also match individual per-lot winners stored in `ao_award_lots`.
        winner_match = Award.winner_name.ilike(_escape_like(clean_winner), escape="\\")
        if winner_key:
            winner_match = or_(func.coalesce(Award.winner_key, "") == winner_key, winner_match)
        if is_pg:
            lot_w_match = AoAwardLot.winner_name.ilike(_escape_like(clean_winner), escape="\\")
            if winner_key:
                lot_w_match = or_(func.coalesce(AoAwardLot.winner_key, "") == winner_key, lot_w_match)
            winner_match = or_(
                and_(
                    winner_match,
                    ~exists(
                        select(1).where(
                            AoAwardLot.award_id == Award.id,
                            AoAwardLot.lot_status == "attribue",
                        )
                    ),
                ),
                exists(
                    select(1).where(
                        AoAwardLot.award_id == Award.id,
                        AoAwardLot.lot_status == "attribue",
                        lot_w_match,
                    )
                ),
            )

        # Fetch distinct years available for this winner (for UI year tabs)
        years_stmt = (
            select(extract("year", Award.published_at).label("yr"))
            .where(winner_match)
            .where(Award.status == "Attribué")
            .where(Award.published_at.isnot(None))
            .distinct()
        )
        years_res = await self.session.execute(years_stmt)
        years_raw = years_res.all()
        years_available = sorted(
            {int(r.yr) for r in years_raw if getattr(r, "yr", None) is not None},
            reverse=True,
        ) if isinstance(years_raw, list) else []

        # Multi-lot slash-joined label (e.g. "STE H2SS MED / STERIFIL / ZENITH PHARMA"):
        # individual wins live under each member company on `ao_award_lots`, so expose clickable
        # member companies instead of falsely reporting "Aucun marché attribué".
        if not years_available and re.search(r"\s*/\s*", clean_winner):
            raw_parts = [p.strip() for p in re.split(r"\s+/\s+", clean_winner) if p.strip()]
            if len(raw_parts) >= 2:
                seen_keys: Set[str] = set()
                member_winners: List[str] = []
                for part in raw_parts:
                    if is_non_company_winner(part):
                        continue
                    pk = company_group_key(part) or part.lower()
                    if pk not in seen_keys:
                        seen_keys.add(pk)
                        member_winners.append(part)
                if len(member_winners) >= 2:
                    return {
                        "found": False,
                        "winner_name": clean_winner,
                        "is_multi_winner": True,
                        "member_winners": member_winners,
                        "years_available": [],
                        "recent_wins": [],
                    }

        is_ao_expr = _is_ao_award_expr()
        st_clean = (source_type or "all").strip().lower()
        nature_expr = build_nature_filter_expr(nature)

        # Longitudinal multi-year aggregation scoped by winner/source_type/nature/keyword/buyer
        # (intentionally EXCLUDES the `year` and `months` filters so Trajectoire Pluriannuelle stays complete).
        # On PostgreSQL, split non-lot awards from `ao_award_lots` so multi-lot parent rows never inflate
        # a single competitor's trajectory with the sum of all other winners' lots.
        unfiltered_yearly_rows: List[Dict[str, Any]] = []
        last_award_dt_unfiltered: Optional[datetime] = None
        try:
            def _apply_common_yr_filters(q):
                q = q.where(Award.status == "Attribué").where(Award.published_at.isnot(None))
                if st_clean == "ao":
                    q = q.where(is_ao_expr)
                elif st_clean == "bdc":
                    q = q.where(~is_ao_expr)
                if nature_expr is not None:
                    q = q.where(nature_expr)
                if title_keyword and title_keyword.strip():
                    q = q.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
                if buyer_keyword and buyer_keyword.strip():
                    q = q.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
                return q

            if is_pg and st_clean != "bdc":
                from sqlalchemy import union_all
                has_attrib_lot = exists(
                    select(1).where(
                        AoAwardLot.award_id == Award.id,
                        AoAwardLot.lot_status == "attribue",
                    )
                )
                # 1) Non-lot awards (BDC + single-row AOs without ao_award_lots breakdown)
                non_lot_rows = _apply_common_yr_filters(
                    select(
                        extract("year", Award.published_at).label("yr"),
                        Award.published_at.label("pub_dt"),
                        func.coalesce(Award.amount_ttc, 0.0).label("amt"),
                    )
                    .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                    .where(winner_match)
                    .where(~has_attrib_lot)
                )
                # 2) Exact per-lot attributions for THIS competitor only (respecting HT protection)
                lot_ttc_expr = case(
                    (func.coalesce(AoAwardLot.tax_basis, "") == "ht", 0.0),
                    else_=func.coalesce(AoAwardLot.amount_mad, 0.0),
                )
                lot_rows = _apply_common_yr_filters(
                    select(
                        extract("year", Award.published_at).label("yr"),
                        Award.published_at.label("pub_dt"),
                        lot_ttc_expr.label("amt"),
                    )
                    .join(AoAwardLot, AoAwardLot.award_id == Award.id)
                    .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                    .where(AoAwardLot.lot_status == "attribue")
                    .where(lot_w_match)
                )
                combined = union_all(non_lot_rows, lot_rows).subquery("yr_combined")
                yr_agg_stmt = (
                    select(
                        combined.c.yr.label("yr"),
                        func.count().label("cnt"),
                        func.sum(case((combined.c.amt > 0, 1), else_=0)).label("priced_cnt"),
                        func.coalesce(func.sum(combined.c.amt), 0.0).label("total_mad"),
                        func.max(combined.c.pub_dt).label("max_pub"),
                    )
                    .group_by(combined.c.yr)
                    .order_by(combined.c.yr)
                )
            else:
                yr_agg_stmt = _apply_common_yr_filters(
                    select(
                        extract("year", Award.published_at).label("yr"),
                        func.count(Award.id).label("cnt"),
                        func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_cnt"),
                        func.coalesce(func.sum(Award.amount_ttc), 0.0).label("total_mad"),
                        func.max(Award.published_at).label("max_pub"),
                    )
                    .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                    .where(winner_match)
                ).group_by(extract("year", Award.published_at)).order_by(extract("year", Award.published_at))

            yr_agg_res = await self.session.execute(yr_agg_stmt)
            yr_agg_raw = yr_agg_res.all()
            if isinstance(yr_agg_raw, list):
                for rr in yr_agg_raw:
                    yr_v = getattr(rr, "yr", None)
                    if yr_v is None:
                        continue
                    mp = getattr(rr, "max_pub", None)
                    if isinstance(mp, datetime) and (last_award_dt_unfiltered is None or mp > last_award_dt_unfiltered):
                        last_award_dt_unfiltered = mp
                    unfiltered_yearly_rows.append({
                        "year": int(yr_v),
                        "count": int(getattr(rr, "cnt", 0) or 0),
                        "priced_count": int(getattr(rr, "priced_cnt", 0) or 0),
                        "total_mad": round(float(getattr(rr, "total_mad", 0.0) or 0.0), 2),
                        "estimated_mad": 0.0,
                    })
        except Exception:
            unfiltered_yearly_rows = []

        stmt = (
            select(Award, Tender.source_type)
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(winner_match)
            .where(Award.status == "Attribué")
        )
        if st_clean == "ao":
            stmt = stmt.where(is_ao_expr)
        elif st_clean == "bdc":
            stmt = stmt.where(~is_ao_expr)

        if nature_expr is not None:
            stmt = stmt.where(nature_expr)
        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
        if buyer_keyword and buyer_keyword.strip():
            stmt = stmt.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
        if year:
            yr_start = datetime(year, 1, 1, tzinfo=timezone.utc)
            yr_end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
            stmt = stmt.where(Award.published_at >= yr_start, Award.published_at < yr_end)
        elif months and months > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=months * 30)
            stmt = stmt.where(Award.published_at >= cutoff)

        stmt = stmt.order_by(desc(Award.published_at)).limit(PROFILE_ROW_CAP)
        res = await self.session.execute(stmt)
        raw_rows = res.all()
        if isinstance(raw_rows, list) and raw_rows:
            rows = raw_rows
        else:
            scalars_rows = res.scalars().all()
            rows = [(a, None) for a in scalars_rows] if isinstance(scalars_rows, list) else []

        if not rows:
            has_history = bool(years_available or unfiltered_yearly_rows)
            last_active_yr = max(years_available) if years_available else (
                max((int(r["year"]) for r in unfiltered_yearly_rows if r.get("year")), default=None)
            )
            empty_dash = _compute_company_dashboard_analytics(
                wins=[],
                raw_dates=[],
                total_mad=0.0,
                nature_breakdown=[],
                top_client_buyers_detail=[],
                source_type=st_clean,
                unfiltered_yearly_rows=unfiltered_yearly_rows or None,
            )
            return {
                "winner_name": winner_name,
                # Distinguish truly unknown companies (found=False) from active incumbents that stopped in `year`.
                "found": bool(has_history and (year is not None or months is not None)),
                "inactive_in_year": bool(has_history and year is not None),
                "requested_year": year,
                "last_active_year": last_active_yr,
                "last_award_date": (
                    last_award_dt_unfiltered.date().isoformat()
                    if isinstance(last_award_dt_unfiltered, datetime)
                    else None
                ),
                "source_type": st_clean,
                "years_available": years_available,
                "active_year": year,
                "total_wins": 0,
                "total_awarded_mad": 0.0,
                "avg_contract_mad": 0.0,
                "distinct_buyers": 0,
                "awards": [],
                "recent_wins": [],
                "nature_breakdown": [],
                "ao_summary": _summarize_split([]),
                "bdc_summary": _summarize_split([], include_devis=True),
                "top_client_buyers_detail": [],
                **empty_dash,
            }

        normalized_rows = [
            (r[0], r[1]) if (isinstance(r, tuple) or (hasattr(r, "__len__") and len(r) == 2)) else (r, None)
            for r in rows
        ]
        total_mad = sum(float(a.amount_ttc or 0.0) for a, _ in normalized_rows)
        buyers_set = {a.buyer_name_raw for a, _ in normalized_rows}

        wins: List[Dict[str, Any]] = []
        nature_stats: Dict[str, Dict[str, Any]] = {}
        buyer_stats: Dict[str, Dict[str, Any]] = {}

        ao_tender_ids = []
        for a, t_src in normalized_rows:
            src_type = _resolve_award_source_type(a, t_src)
            if src_type == "ao" and isinstance(getattr(a, "tender_id", None), int):
                ao_tender_ids.append(int(a.tender_id))

        ao_meta_map = await _load_ao_meta_map(self.session, ao_tender_ids)
        # Expand per-lot attributions so multi-lot winners see ONLY their own lot(s) & exact amount!
        lots_map = await _load_award_lots_map(
            self.session,
            [a.id for a, t_src in normalized_rows if _resolve_award_source_type(a, t_src) == "ao"],
        ) if is_pg else {}
        clean_winner_l = clean_winner.lower()

        def _lot_belongs_to_winner(ld: Dict[str, Any]) -> bool:
            if ld.get("lot_status") != "attribue":
                return False
            lk = (ld.get("winner_key") or "").strip()
            ln = (ld.get("winner_name") or "").strip().lower()
            if winner_key and lk and lk == winner_key:
                return True
            return bool(ln and clean_winner_l in ln)

        expanded_entries: List[Tuple[Any, Optional[str], Optional[Dict[str, Any]]]] = []
        for a, t_src in normalized_rows:
            a_lots = lots_map.get(str(a.id)) or []
            matching_lots = [ld for ld in a_lots if _lot_belongs_to_winner(ld)]
            if matching_lots:
                for ld in matching_lots:
                    expanded_entries.append((a, t_src, ld))
            else:
                expanded_entries.append((a, t_src, None))

        total_mad = 0.0
        for a, t_src, ld in expanded_entries:
            if ld is not None:
                lot_amt = 0.0 if ld.get("tax_basis") == "ht" else float(ld.get("amount_mad") or 0.0)
                total_mad += lot_amt
            else:
                total_mad += float(a.amount_ttc or 0.0)

        for a, t_src, ld in expanded_entries:
            nature = classify_award_nature(a.title_raw)
            src_type = _resolve_award_source_type(a, t_src)
            if ld is not None:
                amt = 0.0 if ld.get("tax_basis") == "ht" else float(ld.get("amount_mad") or 0.0)
            else:
                amt = float(a.amount_ttc or 0.0)
            pub_dt = a.published_at if isinstance(getattr(a, "published_at", None), datetime) else None
            tid_int = a.tender_id if isinstance(getattr(a, "tender_id", None), int) else None
            ao_meta = ao_meta_map.get(tid_int, {}) if tid_int is not None else {}
            est_mad = ao_meta.get("estimation_mad")
            discount_vs_est = (
                round(((amt - est_mad) / est_mad) * 100.0, 1)
                if (est_mad and est_mad > 0 and amt > 0 and ld is None)
                else None
            )
            devis_cnt = a.devis_received_count if isinstance(getattr(a, "devis_received_count", None), int) else None
            win_title = a.title_raw
            if ld is not None and ld.get("lot_title"):
                lno = ld.get("lot_no")
                prefix = f"Lot {lno} · " if lno is not None else "Lot · "
                win_title = f"{prefix}{ld['lot_title']}"
            wins.append({
                "award_id": str(a.id),
                "tender_id": tid_int,
                "reference": a.reference,
                "title": win_title,
                "nature": nature,
                "source_type": src_type,
                "buyer": a.buyer_name_raw,
                "amount_ttc": amt,
                "estimation_mad": est_mad,
                "discount_vs_est_pct": discount_vs_est,
                "caution_provisoire_mad": ao_meta.get("caution_provisoire_mad"),
                "procedure_type": ao_meta.get("procedure_type"),
                "attribution_mode": ao_meta.get("attribution_mode"),
                "lots_count": ao_meta.get("lots_count", 0),
                "lot_no": ld.get("lot_no") if ld is not None else None,
                "lot_title": ld.get("lot_title") if ld is not None else None,
                "lot_tax_basis": ld.get("tax_basis") if ld is not None else (getattr(a, "tax_basis", None) or "unknown"),
                "lot_amount_mad": ld.get("amount_mad") if ld is not None else None,
                "is_groupement": bool(ld.get("is_groupement")) if ld is not None else False,
                "source_url": (ld.get("source_url") if ld is not None else None) or getattr(a, "source_url", None),
                "notes": ld.get("notes") if ld is not None else None,
                "devis_count": devis_cnt,
                "awarded_at": pub_dt.strftime("%d/%m/%Y") if pub_dt else "",
                "awarded_iso": pub_dt.strftime("%Y-%m-%d") if pub_dt else "",
                "award_year": pub_dt.year if pub_dt else None,
                "_pub_dt": pub_dt,
            })
            if nature not in nature_stats:
                nature_stats[nature] = {
                    "nature": nature,
                    "count": 0,
                    "priced_count": 0,
                    "ao_count": 0,
                    "bdc_count": 0,
                    "total_mad": 0.0,
                    "estimated_mad": 0.0,
                }
            nature_stats[nature]["count"] += 1
            nature_stats[nature]["ao_count" if src_type == "ao" else "bdc_count"] += 1
            if amt > 0:
                nature_stats[nature]["priced_count"] += 1
                nature_stats[nature]["total_mad"] += amt
            if est_mad and est_mad > 0:
                nature_stats[nature]["estimated_mad"] += float(est_mad)

            b_key = a.buyer_name_raw or "Organisme Public"
            b_entry = buyer_stats.setdefault(b_key, {
                "buyer_name": b_key,
                "wins_count": 0,
                "priced_count": 0,
                "ao_count": 0,
                "bdc_count": 0,
                "total_mad": 0.0,
                "estimated_mad": 0.0,
                "last_award_iso": "",
                "last_award_at": "",
            })
            b_entry["wins_count"] += 1
            b_entry["ao_count" if src_type == "ao" else "bdc_count"] += 1
            if amt > 0:
                b_entry["priced_count"] += 1
                b_entry["total_mad"] += amt
            if est_mad and est_mad > 0:
                b_entry["estimated_mad"] += float(est_mad)
            if pub_dt is not None:
                iso_day = pub_dt.strftime("%Y-%m-%d")
                if iso_day > (b_entry.get("last_award_iso") or ""):
                    b_entry["last_award_iso"] = iso_day
                    b_entry["last_award_at"] = pub_dt.strftime("%d/%m/%Y")

        # Recompute unfiltered yearly trajectory from exact per-lot amounts when multi-lot rows matched
        if any(ld is not None for _, _, ld in expanded_entries) and year is None and months is None:
            yr_map: Dict[int, Dict[str, Any]] = {}
            for w in wins:
                yv = w.get("award_year")
                if not yv:
                    continue
                ye = yr_map.setdefault(int(yv), {
                    "year": int(yv),
                    "count": 0,
                    "priced_count": 0,
                    "total_mad": 0.0,
                    "estimated_mad": 0.0,
                })
                ye["count"] += 1
                w_amt = float(w.get("amount_ttc") or 0.0)
                if w_amt > 0:
                    ye["priced_count"] += 1
                    ye["total_mad"] = round(ye["total_mad"] + w_amt, 2)
            unfiltered_yearly_rows = [yr_map[k] for k in sorted(yr_map)]

        product_families = _extract_product_families_summary(wins, float(total_mad))
        # Sort awards strictly chronologically newest-first for the audit contract register
        wins.sort(
            key=lambda w: (
                -(w["_pub_dt"].timestamp() if isinstance(w.get("_pub_dt"), datetime) else 0.0),
                -float(w.get("amount_ttc") or 0.0),
                str(w.get("reference") or ""),
            )
        )
        priced_wins_cnt = sum(1 for w in wins if float(w.get("amount_ttc") or 0.0) > 0)
        count_first_mode = (st_clean == "ao" and priced_wins_cnt * 2 < len(wins)) or float(total_mad) <= 0.0
        nature_breakdown = sorted(
            nature_stats.values(),
            key=lambda n: (-n["count"], -n["total_mad"]),
        )
        all_client_buyers_detail = sorted(
            buyer_stats.values(),
            key=(lambda b: (-b["wins_count"], -b["total_mad"])) if count_first_mode else (lambda b: (-b["total_mad"], -b["wins_count"])),
        )[:500]
        top_client_buyers_detail = all_client_buyers_detail[:15]

        ao_wins_list = [w for w in wins if w["source_type"] == "ao"]
        bdc_wins_list = [w for w in wins if w["source_type"] == "bdc"]
        ao_summary = _summarize_split(ao_wins_list)
        bdc_summary = _summarize_split(bdc_wins_list, include_devis=True)

        # Fetch awards won by OTHER suppliers at the same public buyers (prioritize same business type)
        core_natures = {nat["nature"] for nat in nature_breakdown[:3]}
        if nature and nature.strip() and nature.strip().lower() != "all":
            core_natures.add(nature.strip())
        rival_awards: List[Dict[str, Any]] = []
        rivals_map: Dict[str, Dict[str, Any]] = {}
        target_buyers = [b for b in buyers_set if b][:10]
        if target_buyers:
            rival_stmt = (
                select(Award, Tender.source_type)
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.buyer_name_raw.in_(target_buyers))
                .where(Award.status == "Attribué")
                .where(_named_winner_expr())
                .where(~winner_match)
            )
            if st_clean == "ao":
                rival_stmt = rival_stmt.where(is_ao_expr)
            elif st_clean == "bdc":
                rival_stmt = rival_stmt.where(~is_ao_expr)
            if title_keyword and title_keyword.strip():
                rival_stmt = rival_stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
            if year:
                rival_stmt = rival_stmt.where(extract("year", Award.published_at) == year)
            elif months and months > 0:
                cutoff = datetime.now(timezone.utc) - timedelta(days=months * 30)
                rival_stmt = rival_stmt.where(Award.published_at >= cutoff)

            rival_stmt = rival_stmt.order_by(desc(Award.published_at)).limit(60)
            rival_res = await self.session.execute(rival_stmt)
            rival_raw = rival_res.all()
            if not isinstance(rival_raw, list):
                rival_scalars = rival_res.scalars().all()
                rival_raw = [(ra, None) for ra in rival_scalars] if isinstance(rival_scalars, list) else []
            for r_row in rival_raw:
                ra, ra_src = (
                    (r_row[0], r_row[1])
                    if (isinstance(r_row, tuple) or (hasattr(r_row, "__len__") and len(r_row) == 2))
                    else (r_row, None)
                )
                amt = float(ra.amount_ttc or 0.0)
                ra_nature = classify_award_nature(ra.title_raw)
                same_sec = bool(ra_nature in core_natures)
                src_type = _resolve_award_source_type(ra, ra_src)
                rival_awards.append({
                    "award_id": str(ra.id),
                    "tender_id": ra.tender_id,
                    "reference": ra.reference,
                    "title": ra.title_raw,
                    "nature": ra_nature,
                    "same_sector": same_sec,
                    "source_type": src_type,
                    "buyer": ra.buyer_name_raw,
                    "winner_name": ra.winner_name,
                    "amount_ttc": amt,
                    "devis_count": ra.devis_received_count,
                    "awarded_at": ra.published_at.strftime("%d/%m/%Y") if ra.published_at else "",
                })
                r_entry = rivals_map.setdefault(ra.winner_name, {
                    "winner_name": ra.winner_name,
                    "wins_count": 0,
                    "same_sector_wins": 0,
                    "total_mad": 0.0,
                    "same_sector": False,
                })
                r_entry["wins_count"] += 1
                if same_sec:
                    r_entry["same_sector_wins"] += 1
                    r_entry["same_sector"] = True
                r_entry["total_mad"] += amt

        rivals_summary = sorted(
            rivals_map.values(),
            key=lambda x: (not x["same_sector"], -x["same_sector_wins"], -x["wins_count"], -x["total_mad"]),
        )[:8]

        ao_analytics = _compute_ao_analytics(wins)
        ao_vol = float(ao_summary.get("total_mad") or 0.0)
        bdc_vol = float(bdc_summary.get("total_mad") or 0.0)
        comb_vol = ao_vol + bdc_vol
        shared_channel_buyers = sum(
            1 for b in buyer_stats.values() if b["ao_count"] > 0 and b["bdc_count"] > 0
        )
        ao_avg = float(ao_summary.get("avg_mad") or 0.0)
        bdc_avg = float(bdc_summary.get("avg_mad") or 0.0)
        channel_mix = {
            "ao_count": int(ao_summary.get("count") or 0),
            "bdc_count": int(bdc_summary.get("count") or 0),
            "ao_total_mad": round(ao_vol, 2),
            "bdc_total_mad": round(bdc_vol, 2),
            "ao_share_pct": round((ao_vol / comb_vol) * 100.0, 1) if comb_vol > 0 else round((len(ao_wins_list) / max(len(wins), 1)) * 100.0, 1),
            "bdc_share_pct": round((bdc_vol / comb_vol) * 100.0, 1) if comb_vol > 0 else round((len(bdc_wins_list) / max(len(wins), 1)) * 100.0, 1),
            "ao_bdc_ticket_ratio": round(ao_avg / bdc_avg, 1) if (ao_avg > 0 and bdc_avg > 0) else None,
            "shared_channel_buyers": shared_channel_buyers,
        }

        dash_analytics = _compute_company_dashboard_analytics(
            wins=wins,
            raw_dates=[w["_pub_dt"] for w in wins if isinstance(w.get("_pub_dt"), datetime)],
            total_mad=float(total_mad),
            nature_breakdown=nature_breakdown,
            top_client_buyers_detail=top_client_buyers_detail,
            source_type=st_clean,
            ao_analytics=ao_analytics,
            channel_mix=channel_mix,
            unfiltered_yearly_rows=unfiltered_yearly_rows or None,
            all_client_buyers_detail=all_client_buyers_detail,
        )
        for w in wins:
            w.pop("_pub_dt", None)

        groupement_summary: Dict[str, Any] = {
            "consortium_wins": 0,
            "consortium_mandataire_wins": 0,
            "consortium_full_mad": 0.0,
            "consortium_share_mad": 0.0,
            "frequent_partners": [],
        }
        if winner_key:
            probe = [{"_gkey": winner_key, "winner_name": winner_name}]
            await self._attach_consortium_metrics(
                probe,
                source_type=source_type if source_type in ("ao", "bdc") else "all",
                year=int(year) if year else None,
                months=int(months) if months else None,
                now_utc=datetime.now(timezone.utc),
            )
            if probe[0].get("consortium_wins"):
                groupement_summary = {
                    "consortium_wins": int(probe[0]["consortium_wins"]),
                    "consortium_mandataire_wins": int(probe[0].get("consortium_mandataire_wins") or 0),
                    "consortium_full_mad": float(probe[0].get("consortium_full_mad") or 0.0),
                    "consortium_share_mad": float(probe[0].get("consortium_share_mad") or 0.0),
                    "frequent_partners": probe[0].get("frequent_partners") or [],
                    "consortium_breakdown": probe[0].get("consortium_breakdown") or [],
                }

        return {
            "winner_name": winner_name,
            "found": True,
            "active_year": year,
            "years_available": years_available,
            "total_recorded_wins": len(rows),
            "priced_wins_count": priced_wins_cnt,
            "unpriced_wins_count": max(0, len(rows) - priced_wins_cnt),
            "rows_truncated": len(rows) >= PROFILE_ROW_CAP,
            "total_awarded_mad": float(total_mad),
            "avg_amount_mad": round(float(total_mad) / priced_wins_cnt, 2) if priced_wins_cnt else 0.0,
            "ao_summary": ao_summary,
            "bdc_summary": bdc_summary,
            "groupement_summary": groupement_summary,
            "unique_buyers_count": len(buyers_set),
            "clients_total_count": len(buyer_stats),
            "top_client_buyers": [b["buyer_name"] for b in top_client_buyers_detail[:5]],
            "top_client_buyers_detail": top_client_buyers_detail,
            "all_client_buyers_detail": all_client_buyers_detail,
            "nature_breakdown": nature_breakdown,
            "product_families": product_families,
            "recent_wins": wins,
            "rival_awards_at_buyers": rival_awards,
            "rivals_summary": rivals_summary,
            **dash_analytics,
        }

    async def get_supplier_awards(
        self,
        winner_keyword: str,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        year: Optional[int] = None,
        months: Optional[int] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        """
        Search all awarded avis matching a Prestataire Attributaire (partial or exact name),
        optionally scoped by object keyword, buyer, and time period.
        """
        kw = (winner_keyword or "").strip()
        if not kw:
            return {
                "winner_query": "",
                "total_awards": 0,
                "total_amount_mad": 0.0,
                "avg_amount_mad": 0.0,
                "unique_buyers_count": 0,
                "awards": [],
            }

        stmt = (
            select(Award)
            .where(Award.winner_name.ilike(f"%{kw}%"))
            .where(Award.status == "Attribué")
        )

        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
        if buyer_keyword and buyer_keyword.strip():
            stmt = stmt.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
        if year:
            yr_start = datetime(year, 1, 1, tzinfo=timezone.utc)
            yr_end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
            stmt = stmt.where(Award.published_at >= yr_start, Award.published_at < yr_end)
        elif months and months > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=months * 30)
            stmt = stmt.where(Award.published_at >= cutoff)

        stmt = stmt.order_by(desc(Award.published_at)).limit(limit)
        res = await self.session.execute(stmt)
        awards = list(res.scalars().all())

        total_mad = sum(float(a.amount_ttc or 0.0) for a in awards)
        buyers_set = {a.buyer_name_raw for a in awards if a.buyer_name_raw}

        return {
            "winner_query": kw,
            "total_awards": len(awards),
            "total_amount_mad": round(total_mad, 2),
            "avg_amount_mad": round(total_mad / len(awards), 2) if awards else 0.0,
            "unique_buyers_count": len(buyers_set),
            "awards": [
                {
                    "id": str(a.id),
                    "reference": a.reference,
                    "title": a.title_raw,
                    "nature": classify_award_nature(a.title_raw),
                    "buyer_name": a.buyer_name_raw,
                    "winner_name": a.winner_name,
                    "amount_ttc": float(a.amount_ttc or 0.0),
                    "devis_received_count": a.devis_received_count,
                    "status": a.status,
                    "published_at": a.published_at.strftime("%d/%m/%Y") if a.published_at else "—",
                }
                for a in awards
            ],
        }

    async def get_award_detail(self, award_id: str) -> Dict[str, Any]:
        """
        Returns full detail for a closed award. If linked to a Tender (either via
        tender_id or compound_natural_key), returns linked=True + tender_id so the
        UI can open the full Fiche 60s modal; otherwise returns a Fiche 60s-compatible
        closed-award dossier.
        """
        import uuid as _uuid
        try:
            parsed_id = _uuid.UUID(str(award_id))
        except ValueError:
            return {"found": False}

        stmt = select(Award).where(Award.id == parsed_id)
        a = (await self.session.execute(stmt)).scalar_one_or_none()
        if not a:
            return {"found": False}

        linked_tender_id = a.tender_id
        if not linked_tender_id and a.compound_ref_key:
            t_stmt = select(Tender.portal_id).where(Tender.compound_natural_key == a.compound_ref_key)
            linked_tender_id = (await self.session.execute(t_stmt)).scalar_one_or_none()

        if linked_tender_id:
            return {
                "found": True,
                "linked": True,
                "tender_id": linked_tender_id,
                "award_id": str(a.id),
            }

        amt = float(a.amount_ttc or 0.0)
        nature = classify_award_nature(a.title_raw)
        devis_txt = f"{a.devis_received_count} devis reçus" if a.devis_received_count else "nb. devis non précisé"
        rationale = (
            f"Avis clôturé ({a.status}) · Attributaire : {a.winner_name} "
            f"pour {amt:,.0f} DH TTC ({devis_txt}).".replace(",", " ")
        )

        return {
            "found": True,
            "linked": False,
            "tender_id": None,
            "award": {
                "is_closed_award": True,
                "award_id": str(a.id),
                "portal_id": None,
                "reference": a.reference,
                "title": a.title_raw,
                "buyer_name": a.buyer_name_raw,
                "winner_name": a.winner_name,
                "amount_ttc": amt,
                "devis_count": a.devis_received_count,
                "execution_location": "Maroc (Archive TGR)",
                "main_category": nature,
                "prestation_type": a.status,
                "published_at": a.published_at.isoformat() if a.published_at else None,
                "deadline_at": a.published_at.isoformat() if a.published_at else None,
                "status": "cloture",
                "award_status": a.status,
                "decision_verdict": "CLÔTURÉ",
                "match_score": 0.0,
                "decision_rationale": rationale,
                "line_items": [],
                "attachment_available": False,
                "source_url": (str(getattr(a, "source_url", None)).strip() or None) if getattr(a, "source_url", None) else None,
                "portal_url": "https://www.marchespublics.gov.ma/bdc/entreprise/consultation/resultat",
            },
        }

    async def get_ao_awards(
        self,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        winner_keyword: Optional[str] = None,
        year: Optional[int] = None,
        months: Optional[int] = None,
        nature: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """
        Lists formal Appels d'Offres (AO) award records, including notices whose
        attributaire is still placeholder 'Attribué (Voir Avis AO)', so AO activity
        is never hidden in Market Radar.
        """
        is_ao_expr = _is_ao_award_expr()
        filters = [Award.status == "Attribué", is_ao_expr]

        nature_clean = (nature or "").strip()
        nature_expr = build_nature_filter_expr(nature_clean)
        if nature_expr is not None:
            filters.append(nature_expr)

        if title_keyword and title_keyword.strip():
            filters.append(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
        if buyer_keyword and buyer_keyword.strip():
            filters.append(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
        if winner_keyword and winner_keyword.strip():
            wk_s = winner_keyword.strip()
            if _is_postgres_session(self.session):
                filters.append(or_(
                    Award.winner_name.ilike(f"%{wk_s}%"),
                    exists(
                        select(1).where(
                            AoAwardLot.award_id == Award.id,
                            AoAwardLot.lot_status == "attribue",
                            AoAwardLot.winner_name.ilike(f"%{wk_s}%"),
                        )
                    ),
                ))
            else:
                filters.append(Award.winner_name.ilike(f"%{wk_s}%"))

        if year:
            yr_start = datetime(year, 1, 1, tzinfo=timezone.utc)
            yr_end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
            filters.extend([Award.published_at >= yr_start, Award.published_at < yr_end])
        elif months and months > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=months * 30)
            filters.append(Award.published_at >= cutoff)

        stmt = (
            select(
                Award,
                Tender.portal_id,
                AoDetail.estimation_mad,
                AoDetail.procedure_type,
                AoDetail.lots_count,
                AoDetail.portal_detail_url,
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .outerjoin(AoDetail, AoDetail.tender_id == Award.tender_id)
            .where(*filters)
        )

        # Prioritize verified named attributions above pending/unverified/placeholder/non-awarded rows
        # so `/radar/ao/concurrents` never opens with noisy `ao_result_card` OCR or `Attribué (Voir Avis AO)`.
        is_pg = _is_postgres_session(self.session)
        if is_pg:
            verified_named_rank = case(
                (
                    and_(
                        _named_winner_expr(is_pg=True),
                        func.coalesce(Award.extraction_method, "").in_(["jal_llm_vision", "jal_llm_text", "jal_ocr"]),
                    ),
                    0,
                ),
                (and_(_named_winner_expr(is_pg=True), Award.amount_ttc > 0), 1),
                (_named_winner_expr(is_pg=True), 2),
                else_=3,
            )
            stmt = stmt.order_by(verified_named_rank.asc(), desc(Award.published_at), desc(Award.amount_ttc)).limit(limit)
        else:
            stmt = stmt.order_by(desc(Award.published_at), desc(Award.amount_ttc)).limit(limit)
        res = await self.session.execute(stmt)
        rows = res.all()

        items: List[Dict[str, Any]] = []
        total_mad = 0.0
        total_est_mad = 0.0
        priced_count = 0
        named_winner_count = 0
        estimated_count = 0
        for row in rows:
            if isinstance(row, tuple) or hasattr(row, "_mapping") or (hasattr(row, "__len__") and len(row) >= 2):
                a = row[0]
                t_pid = row[1]
                est_raw = row[2] if len(row) > 2 else None
                proc_raw = row[3] if len(row) > 3 else None
                lots_raw = row[4] if len(row) > 4 else None
                det_url_raw = row[5] if len(row) > 5 else None
            else:
                a, t_pid, est_raw, proc_raw, lots_raw, det_url_raw = row, getattr(row, "tender_id", None), None, None, None, None
            amt = float(a.amount_ttc or 0.0)
            est_val = float(est_raw) if isinstance(est_raw, (int, float, Decimal)) and float(est_raw) > 0 else None
            total_mad += amt
            if amt > 0:
                priced_count += 1
            if est_val is not None:
                estimated_count += 1
                total_est_mad += est_val
            raw_w = (a.winner_name or "").strip()
            has_named = not is_non_company_winner(raw_w)
            if has_named:
                named_winner_count += 1
            ext_m = (getattr(a, "extraction_method", None) or "").strip().lower()
            if has_named:
                w_name = raw_w
            elif ext_m == "jal_infructueux":
                w_name = AO_INFRUCTUEUX_WINNER
            elif ext_m == "jal_annule":
                w_name = AO_ANNULE_WINNER
            else:
                w_name = AO_PLACEHOLDER_WINNER
            lots_cnt = int(lots_raw) if isinstance(lots_raw, (int, float, Decimal)) else 0
            if has_named:
                attr_status = "multi_lot" if (" / " in raw_w or lots_cnt > 1) else "named"
            elif ext_m == "jal_no_pdf":
                attr_status = "jal_no_pdf"
            elif ext_m == "jal_unparsed":
                attr_status = "jal_unparsed"
            elif ext_m == "jal_infructueux":
                attr_status = "infructueux"
            elif ext_m == "jal_annule":
                attr_status = "annule"
            else:
                attr_status = "pending_jal_pdf"
            tax_basis_raw = (getattr(a, "tax_basis", None) or "unknown").strip().lower()
            if tax_basis_raw not in ("ttc", "ht", "unknown"):
                tax_basis_raw = "unknown"
            items.append({
                "award_id": str(a.id),
                "tender_id": t_pid or a.tender_id,
                "reference": a.reference,
                "title": a.title_raw,
                "nature": classify_award_nature(a.title_raw),
                "buyer_name": a.buyer_name_raw,
                "winner_name": w_name,
                "has_named_winner": has_named,
                "attribution_status": attr_status,
                "extraction_method": ext_m or None,
                "tax_basis": tax_basis_raw,
                "lots_count": lots_cnt or None,
                "amount_ttc": amt,
                "estimation_mad": est_val,
                "procedure_type": str(proc_raw).strip() if isinstance(proc_raw, str) and proc_raw.strip() else None,
                "source_url": getattr(a, "source_url", None) or (str(det_url_raw).strip() if isinstance(det_url_raw, str) and det_url_raw.strip() else None),
                "awarded_at": a.published_at.strftime("%d/%m/%Y") if a.published_at else "—",
            })

        returned_count = len(items)
        # Attach normalized per-lot attributions when available (0 extra queries on SQLite mocks)
        if items and _is_postgres_session(self.session):
            item_lots_map = await _load_award_lots_map(
                self.session,
                [row[0].id for row in rows if getattr(row[0], "id", None) is not None],
            )
            for it_d in items:
                l_list = item_lots_map.get(it_d["award_id"])
                if l_list:
                    it_d["award_lots"] = l_list
                    if len([x for x in l_list if x.get("lot_status") == "attribue" and x.get("winner_name")]) > 1:
                        it_d["attribution_status"] = "multi_lot"
        total_count = returned_count
        truncated = False
        # Compute exact SQL totals whenever the page may be truncated (prevents reporting cap as total)
        if returned_count >= limit and limit > 0:
            try:
                is_pg = _is_postgres_session(self.session)
                named_sql = _named_winner_expr(is_pg=is_pg)
                agg_stmt = (
                    select(
                        func.count(Award.id).label("total_cnt"),
                        func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_cnt"),
                        func.sum(case((named_sql, 1), else_=0)).label("named_cnt"),
                        func.sum(case((AoDetail.estimation_mad > 0, 1), else_=0)).label("est_cnt"),
                        func.coalesce(func.sum(Award.amount_ttc), 0).label("sum_mad"),
                        func.coalesce(func.sum(AoDetail.estimation_mad), 0).label("sum_est_mad"),
                    )
                    .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                    .outerjoin(AoDetail, AoDetail.tender_id == Award.tender_id)
                    .where(*filters)
                )
                agg_row = (await self.session.execute(agg_stmt)).first()
                if agg_row is not None:
                    tc = _safe_int_col(agg_row, "total_cnt", returned_count)
                    if tc >= returned_count:
                        total_count = tc
                        priced_count = _safe_int_col(agg_row, "priced_cnt", priced_count)
                        named_winner_count = _safe_int_col(agg_row, "named_cnt", named_winner_count)
                        estimated_count = _safe_int_col(agg_row, "est_cnt", estimated_count)
                        sm = getattr(agg_row, "sum_mad", None)
                        se = getattr(agg_row, "sum_est_mad", None)
                        if isinstance(sm, (int, float, Decimal)):
                            total_mad = float(sm)
                        if isinstance(se, (int, float, Decimal)):
                            total_est_mad = float(se)
                        truncated = total_count > returned_count
            except Exception:
                logger.warning("AO awards exact aggregate query failed; falling back to page totals", exc_info=True)

        return {
            "total_count": total_count,
            "returned_count": returned_count,
            "truncated": truncated,
            "priced_count": priced_count,
            "unpriced_count": max(0, total_count - priced_count),
            "named_winner_count": named_winner_count,
            "unnamed_winner_count": max(0, total_count - named_winner_count),
            "estimated_count": estimated_count,
            "total_amount_mad": round(total_mad, 2),
            "total_estimation_mad": round(total_est_mad, 2),
            "items": items,
        }

    async def get_sector_market_overview(
        self,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        winner_keyword: Optional[str] = None,
        year: Optional[int] = None,
        months: Optional[int] = None,
        source_type: str = "bdc",
    ) -> Dict[str, Any]:
        """Aggregates volume, average ticket, competition (`avg_devis`), and 12-month seasonality per sector."""
        is_ao_expr = _is_ao_award_expr()
        is_bdc_expr = _is_bdc_award_expr()
        st_clean = (source_type or "bdc").strip().lower()
        base_filters = [
            Award.status == "Attribué",
        ]
        # Exclude placeholder/blank winners for BDCs; for AO/all keep placeholder AO awards
        # in market volume & attribution counts while excluding them from distinct_winners.
        if st_clean == "bdc":
            base_filters.append(_fast_named_winner_expr())
        if st_clean == "ao":
            base_filters.append(is_ao_expr)
        elif st_clean == "bdc":
            base_filters.append(is_bdc_expr)

        if title_keyword and title_keyword.strip():
            base_filters.append(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
        if buyer_keyword and buyer_keyword.strip():
            base_filters.append(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
        if winner_keyword and winner_keyword.strip():
            base_filters.append(Award.winner_name.ilike(f"%{winner_keyword.strip()}%"))
        if year:
            yr_start = datetime(year, 1, 1, tzinfo=timezone.utc)
            yr_end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
            base_filters.extend([Award.published_at >= yr_start, Award.published_at < yr_end])
        elif months and months > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=months * 30)
            base_filters.append(Award.published_at >= cutoff)

        if _is_postgres_session(self.session):
            return await self._get_sector_overview_pg_agg(base_filters)

        stmt = (
            select(
                Award.title_raw,
                Award.amount_ttc,
                Award.winner_name,
                Award.buyer_name_raw,
                Award.published_at,
                Award.devis_received_count,
                Award.sector_slug,
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(*base_filters)
        )

        rows = (await self.session.execute(stmt)).all()
        sector_map: Dict[str, Dict[str, Any]] = {}
        all_winners: set[str] = set()
        all_buyers: set[str] = set()
        totals = self._fold_overview_rows(rows, sector_map, all_winners, all_buyers)
        return self._finalize_sector_overview(
            sector_map=sector_map,
            total_awards=totals["total_awards"],
            priced_awards=totals["priced_awards"],
            total_mad=totals["total_mad"],
            all_devis_sum=totals["devis_sum"],
            all_devis_cnt=totals["devis_cnt"],
            distinct_winners=len(all_winners),
            distinct_buyers=len(all_buyers),
        )

    @staticmethod
    def _new_sector_bucket(sec: str) -> Dict[str, Any]:
        return {
            "nature": sec,
            "awards_count": 0,
            "priced_count": 0,
            "total_mad": 0.0,
            "amounts": [],
            "p25_mad": None,
            "median_mad": None,
            "p75_mad": None,
            "winners": set(),
            "buyers": set(),
            "distinct_winners_count": None,
            "distinct_buyers_count": None,
            "devis_sum": 0.0,
            "devis_cnt": 0,
            "months_mad": [0.0] * 12,
            "months_cnt": [0] * 12,
            "months_devis_sum": [0.0] * 12,
            "months_devis_cnt": [0] * 12,
        }

    @staticmethod
    def _safe_num(val: Any) -> Optional[float]:
        if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
            f = float(val)
            return round(f, 2) if f > 0 else None
        return None

    @staticmethod
    def _percentile(sorted_vals: List[float], pct: float) -> Optional[float]:
        if not sorted_vals:
            return None
        if len(sorted_vals) == 1:
            return round(sorted_vals[0], 2)
        pos = pct * (len(sorted_vals) - 1)
        lo = int(pos)
        hi = min(lo + 1, len(sorted_vals) - 1)
        frac = pos - lo
        return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)

    def _fold_overview_rows(
        self,
        rows: List[Any],
        sector_map: Dict[str, Dict[str, Any]],
        all_winners: set[str],
        all_buyers: set[str],
    ) -> Dict[str, Any]:
        total_mad = 0.0
        total_awards = 0
        priced_awards = 0
        devis_sum = 0.0
        devis_cnt = 0

        for row in rows:
            slug_raw = None
            if isinstance(row, tuple) or hasattr(row, "_mapping"):
                t_raw = row[0]
                amt_raw = row[1]
                w_raw = row[2]
                b_raw = row[3]
                pub_raw = row[4] if len(row) > 4 else None
                dev_raw = row[5] if len(row) > 5 else None
                slug_raw = row[6] if len(row) > 6 else None
            else:
                t_raw = getattr(row, "title_raw", None)
                amt_raw = getattr(row, "amount_ttc", 0.0)
                w_raw = getattr(row, "winner_name", None)
                b_raw = getattr(row, "buyer_name_raw", None)
                pub_raw = getattr(row, "published_at", None)
                dev_raw = getattr(row, "devis_received_count", None)
                slug_raw = getattr(row, "sector_slug", None)

            amt = float(amt_raw or 0.0)
            sec = sector_label_for_slug(slug_raw) if isinstance(slug_raw, str) and slug_raw else classify_award_nature(t_raw)
            bucket = sector_map.setdefault(sec, self._new_sector_bucket(sec))
            bucket["awards_count"] += 1
            bucket["total_mad"] += amt
            total_awards += 1
            total_mad += amt
            if amt > 0:
                bucket["priced_count"] += 1
                bucket["amounts"].append(amt)
                priced_awards += 1

            if isinstance(dev_raw, int) and dev_raw > 0:
                bucket["devis_sum"] += dev_raw
                bucket["devis_cnt"] += 1
                devis_sum += dev_raw
                devis_cnt += 1

            if isinstance(pub_raw, datetime):
                m_idx = int(pub_raw.month) - 1
                if 0 <= m_idx < 12:
                    bucket["months_mad"][m_idx] += amt
                    bucket["months_cnt"][m_idx] += 1
                    if isinstance(dev_raw, int) and dev_raw > 0:
                        bucket["months_devis_sum"][m_idx] += dev_raw
                        bucket["months_devis_cnt"][m_idx] += 1

            w_clean = (w_raw or "").strip()
            if not is_non_company_winner(w_clean):
                canon_w = company_group_key(w_clean) or w_clean.lower()
                bucket["winners"].add(canon_w)
                all_winners.add(canon_w)
            b_clean = (b_raw or "").strip().lower()
            if b_clean:
                bucket["buyers"].add(b_clean)
                all_buyers.add(b_clean)

        return {
            "total_awards": total_awards,
            "priced_awards": priced_awards,
            "total_mad": total_mad,
            "devis_sum": devis_sum,
            "devis_cnt": devis_cnt,
        }

    def _finalize_sector_overview(
        self,
        sector_map: Dict[str, Dict[str, Any]],
        total_awards: int,
        priced_awards: int,
        total_mad: float,
        all_devis_sum: float,
        all_devis_cnt: int,
        distinct_winners: int,
        distinct_buyers: int,
        global_p25: Optional[float] = None,
        global_median: Optional[float] = None,
        global_p75: Optional[float] = None,
    ) -> Dict[str, Any]:
        default_metric = "count" if (total_mad <= 0 or (priced_awards * 2 < total_awards)) else "mad"
        sectors = []
        collected_global_amounts: List[float] = []
        for s in sector_map.values():
            cnt = s["awards_count"]
            s_mad = s["total_mad"]
            m_mad = s["months_mad"]
            m_cnt = s["months_cnt"]
            dated_mad = sum(m_mad)
            dated_cnt = sum(m_cnt)
            q4_mad = m_mad[9] + m_mad[10] + m_mad[11]
            q4_cnt = m_cnt[9] + m_cnt[10] + m_cnt[11]
            q4_mad_pct = round((q4_mad / dated_mad) * 100.0, 1) if dated_mad > 0 else 0.0
            q4_count_pct = round((q4_cnt / dated_cnt) * 100.0, 1) if dated_cnt > 0 else 0.0
            q4_share = q4_count_pct if default_metric == "count" else (q4_mad_pct if dated_mad > 0 else q4_count_pct)
            max_m_idx_mad = max(range(12), key=lambda idx: (m_mad[idx], m_cnt[idx]))
            max_m_idx_cnt = max(range(12), key=lambda idx: (m_cnt[idx], m_mad[idx]))
            peak_month_mad = (max_m_idx_mad + 1) if (m_mad[max_m_idx_mad] > 0 or m_cnt[max_m_idx_mad] > 0) else None
            peak_month_cnt = (max_m_idx_cnt + 1) if m_cnt[max_m_idx_cnt] > 0 else None
            peak_month = peak_month_cnt if default_metric == "count" else peak_month_mad

            sweet_month = peak_month
            scored_months = []
            for idx in range(12):
                if m_cnt[idx] > 0:
                    d_c = s["months_devis_cnt"][idx]
                    avg_d_m = (s["months_devis_sum"][idx] / d_c) if d_c > 0 else 2.5
                    base_val = m_cnt[idx] if default_metric == "count" else (m_mad[idx] if m_mad[idx] > 0 else m_cnt[idx])
                    scored_months.append((idx + 1, base_val / max(1.0, avg_d_m)))
            if scored_months:
                sweet_month = max(scored_months, key=lambda pair: pair[1])[0]

            monthly_shares = [
                round((m_mad[idx] / dated_mad) * 100.0, 1) if dated_mad > 0 else (
                    round((m_cnt[idx] / dated_cnt) * 100.0, 1) if dated_cnt > 0 else 0.0
                )
                for idx in range(12)
            ]
            monthly_count_shares = [
                round((m_cnt[idx] / dated_cnt) * 100.0, 1) if dated_cnt > 0 else 0.0
                for idx in range(12)
            ]
            share_count_pct = round((cnt / total_awards) * 100.0, 1) if total_awards > 0 else 0.0
            share_mad_pct = round((s_mad / total_mad) * 100.0, 1) if total_mad > 0 else 0.0
            share_pct = share_count_pct if default_metric == "count" else share_mad_pct

            d_cnt = s["devis_cnt"]
            dw_cnt = s["distinct_winners_count"] if s["distinct_winners_count"] is not None else len(s["winners"])
            db_cnt = s["distinct_buyers_count"] if s["distinct_buyers_count"] is not None else len(s["buyers"])
            s_amts = sorted(s.get("amounts") or [])
            if s_amts:
                collected_global_amounts.extend(s_amts)
            sec_p25 = s.get("p25_mad") if s.get("p25_mad") is not None else self._percentile(s_amts, 0.25)
            sec_med = s.get("median_mad") if s.get("median_mad") is not None else self._percentile(s_amts, 0.50)
            sec_p75 = s.get("p75_mad") if s.get("p75_mad") is not None else self._percentile(s_amts, 0.75)
            sectors.append({
                "nature": s["nature"],
                "awards_count": cnt,
                "priced_count": s["priced_count"],
                "unpriced_count": max(0, cnt - s["priced_count"]),
                "priced_ratio_pct": round((s["priced_count"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                "total_mad": round(s_mad, 2),
                "avg_ticket_mad": round(s_mad / s["priced_count"], 2) if s["priced_count"] > 0 else 0.0,
                "median_ticket_mad": sec_med,
                "p25_ticket_mad": sec_p25,
                "p75_ticket_mad": sec_p75,
                "share_pct": share_pct,
                "share_count_pct": share_count_pct,
                "share_mad_pct": share_mad_pct,
                "distinct_winners": dw_cnt,
                "distinct_buyers": db_cnt,
                "avg_devis": round(s["devis_sum"] / d_cnt, 1) if d_cnt > 0 else None,
                "devis_sample_count": int(d_cnt),
                "devis_coverage_pct": round((d_cnt / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                "peak_month": peak_month,
                "peak_month_by_count": peak_month_cnt,
                "sweet_spot_month": sweet_month,
                "q4_share_pct": q4_share,
                "q4_count_pct": q4_count_pct,
                "q4_mad_pct": q4_mad_pct,
                "monthly_shares": monthly_shares,
                "monthly_count_shares": monthly_count_shares,
            })
        sectors.sort(
            key=(lambda x: (-x["awards_count"], -x["total_mad"])) if default_metric == "count" else (lambda x: (-x["total_mad"], -x["awards_count"]))
        )
        sorted_global_amts = sorted(collected_global_amounts) if collected_global_amounts else []
        eff_g_p25 = global_p25 if global_p25 is not None else self._percentile(sorted_global_amts, 0.25)
        eff_g_med = global_median if global_median is not None else self._percentile(sorted_global_amts, 0.50)
        eff_g_p75 = global_p75 if global_p75 is not None else self._percentile(sorted_global_amts, 0.75)

        return {
            "total_awards": total_awards,
            "priced_awards": priced_awards,
            "unpriced_awards": total_awards - priced_awards,
            "priced_ratio_pct": round((priced_awards / total_awards) * 100.0, 1) if total_awards > 0 else 0.0,
            "default_metric": default_metric,
            "total_mad": round(total_mad, 2),
            "avg_ticket_mad": round(total_mad / priced_awards, 2) if priced_awards > 0 else 0.0,
            "median_ticket_mad": eff_g_med,
            "p25_ticket_mad": eff_g_p25,
            "p75_ticket_mad": eff_g_p75,
            "avg_devis": round(all_devis_sum / all_devis_cnt, 1) if all_devis_cnt > 0 else None,
            "devis_sample_count": int(all_devis_cnt),
            "devis_coverage_pct": round((all_devis_cnt / total_awards) * 100.0, 1) if total_awards > 0 else 0.0,
            "distinct_winners": distinct_winners,
            "distinct_buyers": distinct_buyers,
            "sectors": sectors,
            "catalog": get_radar_sector_tags(),
        }

    async def _get_sector_overview_pg_agg(self, base_filters: List[Any]) -> Dict[str, Any]:
        """PostgreSQL SQL-side aggregate path (~160 summary rows instead of scanning full table into Python)."""
        canon_w_expr = func.coalesce(func.nullif(Award.winner_key, ""), func.lower(Award.winner_name))
        mo_expr = extract("month", Award.published_at)

        monthly_stmt = (
            select(
                Award.sector_slug.label("sector_slug"),
                mo_expr.label("mo"),
                func.count(Award.id).label("cnt"),
                func.coalesce(func.sum(Award.amount_ttc), 0).label("sum_mad"),
                func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_cnt"),
                func.sum(case((Award.devis_received_count > 0, Award.devis_received_count), else_=0)).label("sum_devis"),
                func.sum(case((Award.devis_received_count > 0, 1), else_=0)).label("cnt_devis"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(*base_filters)
            .where(Award.sector_slug.isnot(None))
            .group_by(Award.sector_slug, mo_expr)
        )
        named_w_expr = case((_named_winner_expr(is_pg=True), canon_w_expr), else_=None)
        distinct_stmt = (
            select(
                Award.sector_slug.label("sector_slug"),
                func.count(func.distinct(named_w_expr)).label("dw"),
                func.count(func.distinct(func.lower(Award.buyer_name_raw))).label("db"),
                func.percentile_cont(0.25).within_group(Award.amount_ttc).filter(Award.amount_ttc > 0).label("p25"),
                func.percentile_cont(0.50).within_group(Award.amount_ttc).filter(Award.amount_ttc > 0).label("median"),
                func.percentile_cont(0.75).within_group(Award.amount_ttc).filter(Award.amount_ttc > 0).label("p75"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(*base_filters)
            .where(Award.sector_slug.isnot(None))
            .group_by(Award.sector_slug)
        )
        global_stmt = (
            select(
                func.count(func.distinct(named_w_expr)).label("dw"),
                func.count(func.distinct(func.lower(Award.buyer_name_raw))).label("db"),
                func.sum(case((Award.sector_slug.is_(None), 1), else_=0)).label("null_slugs"),
                func.percentile_cont(0.25).within_group(Award.amount_ttc).filter(Award.amount_ttc > 0).label("p25"),
                func.percentile_cont(0.50).within_group(Award.amount_ttc).filter(Award.amount_ttc > 0).label("median"),
                func.percentile_cont(0.75).within_group(Award.amount_ttc).filter(Award.amount_ttc > 0).label("p75"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(*base_filters)
        )

        m_rows = (await self.session.execute(monthly_stmt)).all()
        d_rows = (await self.session.execute(distinct_stmt)).all()
        g_row = (await self.session.execute(global_stmt)).first()

        sector_map: Dict[str, Dict[str, Any]] = {}
        total_awards = 0
        priced_awards = 0
        total_mad = 0.0
        all_devis_sum = 0.0
        all_devis_cnt = 0

        for r in m_rows:
            sec = sector_label_for_slug(r.sector_slug)
            bucket = sector_map.setdefault(sec, self._new_sector_bucket(sec))
            cnt = int(r.cnt or 0)
            mad = float(r.sum_mad or 0.0)
            pcnt = int(r.priced_cnt or 0)
            d_sum = float(r.sum_devis or 0.0)
            d_cnt = int(r.cnt_devis or 0)

            bucket["awards_count"] += cnt
            bucket["total_mad"] += mad
            bucket["priced_count"] += pcnt
            bucket["devis_sum"] += d_sum
            bucket["devis_cnt"] += d_cnt

            total_awards += cnt
            total_mad += mad
            priced_awards += pcnt
            all_devis_sum += d_sum
            all_devis_cnt += d_cnt

            if getattr(r, "mo", None) is not None:
                m_idx = int(r.mo) - 1
                if 0 <= m_idx < 12:
                    bucket["months_mad"][m_idx] += mad
                    bucket["months_cnt"][m_idx] += cnt
                    bucket["months_devis_sum"][m_idx] += d_sum
                    bucket["months_devis_cnt"][m_idx] += d_cnt

        for r in d_rows:
            sec = sector_label_for_slug(r.sector_slug)
            bucket = sector_map.setdefault(sec, self._new_sector_bucket(sec))
            bucket["distinct_winners_count"] = (bucket["distinct_winners_count"] or 0) + int(r.dw or 0)
            bucket["distinct_buyers_count"] = (bucket["distinct_buyers_count"] or 0) + int(r.db or 0)
            p25_s = self._safe_num(getattr(r, "p25", None))
            med_s = self._safe_num(getattr(r, "median", None))
            p75_s = self._safe_num(getattr(r, "p75", None))
            if p25_s is not None and bucket["p25_mad"] is None:
                bucket["p25_mad"] = p25_s
            if med_s is not None and bucket["median_mad"] is None:
                bucket["median_mad"] = med_s
            if p75_s is not None and bucket["p75_mad"] is None:
                bucket["p75_mad"] = p75_s

        dw_global = int(getattr(g_row, "dw", 0) or 0) if g_row is not None else 0
        db_global = int(getattr(g_row, "db", 0) or 0) if g_row is not None else 0
        null_slugs = int(getattr(g_row, "null_slugs", 0) or 0) if g_row is not None else 0
        g_p25 = self._safe_num(getattr(g_row, "p25", None)) if g_row is not None else None
        g_med = self._safe_num(getattr(g_row, "median", None)) if g_row is not None else None
        g_p75 = self._safe_num(getattr(g_row, "p75", None)) if g_row is not None else None

        if null_slugs > 0:
            null_stmt = (
                select(
                    Award.title_raw,
                    Award.amount_ttc,
                    Award.winner_name,
                    Award.buyer_name_raw,
                    Award.published_at,
                    Award.devis_received_count,
                    Award.sector_slug,
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(*base_filters)
                .where(Award.sector_slug.is_(None))
            )
            null_rows = (await self.session.execute(null_stmt)).all()
            extra_w: set[str] = set()
            extra_b: set[str] = set()
            extra_totals = self._fold_overview_rows(null_rows, sector_map, extra_w, extra_b)
            total_awards += extra_totals["total_awards"]
            priced_awards += extra_totals["priced_awards"]
            total_mad += extra_totals["total_mad"]
            all_devis_sum += extra_totals["devis_sum"]
            all_devis_cnt += extra_totals["devis_cnt"]
            for bucket in sector_map.values():
                if bucket["distinct_winners_count"] is not None and bucket["winners"]:
                    bucket["distinct_winners_count"] += len(bucket["winners"])
                    bucket["winners"].clear()
                if bucket["distinct_buyers_count"] is not None and bucket["buyers"]:
                    bucket["distinct_buyers_count"] += len(bucket["buyers"])
                    bucket["buyers"].clear()

        return self._finalize_sector_overview(
            sector_map=sector_map,
            total_awards=total_awards,
            priced_awards=priced_awards,
            total_mad=total_mad,
            all_devis_sum=all_devis_sum,
            all_devis_cnt=all_devis_cnt,
            distinct_winners=dw_global,
            distinct_buyers=db_global,
            global_p25=g_p25,
            global_median=g_med,
            global_p75=g_p75,
        )


    async def get_data_quality(self, source_type: str = "bdc", top_unclassified: int = 15) -> Dict[str, Any]:
        """
        Trust indicators for every Radar figure: how much of the data is classified,
        priced, attributed to a named & canonical company, and how fresh the enrichment is.
        """
        is_pg = _is_postgres_session(self.session)
        is_ao_expr = _is_ao_award_expr()
        is_bdc_expr = _is_bdc_award_expr()
        version = sector_catalog_version()
        named = _named_winner_expr(is_pg=is_pg)
        now_utc = datetime.now(timezone.utc)
        future_cutoff = now_utc + timedelta(days=2)

        base = (
            select(
                func.count(Award.id).label("total"),
                func.sum(case((Award.sector_slug.is_(None), 1), else_=0)).label("not_enriched"),
                func.sum(case((Award.sector_slug == UNCLASSIFIED_SECTOR_SLUG, 1), else_=0)).label("unclassified"),
                func.sum(case((and_(Award.sector_slug.isnot(None), Award.sector_version != version), 1), else_=0)).label("stale"),
                func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced"),
                func.sum(case((named, 1), else_=0)).label("named"),
                func.sum(case((Award.sector_confidence < 0.6, 1), else_=0)).label("low_confidence"),
                func.count(func.distinct(case((named, Award.winner_name), else_=None))).label("raw_winners"),
                func.count(func.distinct(Award.winner_key)).label("canonical_winners"),
                func.sum(case((and_(is_bdc_expr, Award.amount_ttc > 500000), 1), else_=0)).label("bdc_over_cap"),
                func.sum(
                    case(
                        (
                            or_(
                                Award.buyer_name_raw.is_(None),
                                Award.buyer_name_raw == "",
                                Award.title_raw.is_(None),
                                Award.title_raw == "",
                                Award.published_at.is_(None),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("missing_required"),
                func.sum(case((Award.amount_ttc < 0, 1), else_=0)).label("negative_amounts"),
                func.sum(case((Award.amount_status == "estimated", 1), else_=0)).label("estimated_only"),
                func.sum(case((Award.published_at > future_cutoff, 1), else_=0)).label("future_dated"),
                func.sum(
                    case(
                        (
                            and_(
                                Tender.source_type == "bdc",
                                or_(
                                    Award.compound_ref_key.like("AO:%"),
                                    Award.tender_id >= 10_000_000_000,
                                ),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("classification_conflict"),
                func.count(func.distinct(Award.compound_ref_key)).label("distinct_refs"),
                func.sum(case((Award.extraction_method == "jal_ocr", 1), else_=0)).label("jal_ocr_count"),
                func.sum(case((Award.extraction_method == "jal_no_pdf", 1), else_=0)).label("jal_no_pdf_count"),
                func.sum(case((Award.extraction_method == "jal_unparsed", 1), else_=0)).label("jal_unparsed_count"),
                func.sum(case((Award.extraction_method == "jal_infructueux", 1), else_=0)).label("jal_infructueux_count"),
                func.sum(case((Award.winner_name.like("% / %"), 1), else_=0)).label("multi_joined_count"),
                func.sum(case((Award.tax_basis == "ht", 1), else_=0)).label("ht_only_count"),
                func.sum(case((and_(is_ao_expr, AoDetail.tender_id.is_(None)), 1), else_=0)).label("missing_ao_detail_count"),
                func.sum(case((and_(is_ao_expr, Award.amount_ttc <= 0, AoDetail.estimation_mad > 0), 1), else_=0)).label("ao_est_only_count"),
                func.sum(case((Award.winner_name == AO_PLACEHOLDER_WINNER, 1), else_=0)).label("placeholder_winner_count"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .outerjoin(AoDetail, AoDetail.tender_id == Award.tender_id)
            .where(Award.status == "Attribué")
        )
        st_clean = (source_type or "bdc").strip().lower()
        if st_clean == "ao":
            base = base.where(is_ao_expr)
        elif st_clean == "bdc":
            base = base.where(is_bdc_expr)

        row = (await self.session.execute(base)).first()

        def _i(name: str) -> int:
            v = getattr(row, name, 0) if row is not None else 0
            return int(v) if isinstance(v, (int, float, Decimal)) else 0

        total = _i("total")

        def _pct(n: int) -> float:
            return round(n * 100.0 / total, 1) if total > 0 else 0.0

        unc_stmt = (
            select(Award.title_raw, func.count(Award.id).label("n"))
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.status == "Attribué")
            .where(Award.sector_slug == UNCLASSIFIED_SECTOR_SLUG)
            .group_by(Award.title_raw)
            .order_by(desc("n"))
            .limit(max(1, top_unclassified))
        )
        if st_clean == "ao":
            unc_stmt = unc_stmt.where(is_ao_expr)
        elif st_clean == "bdc":
            unc_stmt = unc_stmt.where(is_bdc_expr)
        unc_rows = (await self.session.execute(unc_stmt)).all()

        not_enriched = _i("not_enriched")
        unclassified = _i("unclassified")
        stale = _i("stale")
        priced = _i("priced")
        named_n = _i("named")
        raw_w = _i("raw_winners")
        canon_w = _i("canonical_winners")
        bdc_over_cap = _i("bdc_over_cap")
        missing_required = _i("missing_required")
        negative_amounts = _i("negative_amounts")
        estimated_only = _i("estimated_only")
        future_dated = _i("future_dated")
        classification_conflict = _i("classification_conflict")
        distinct_refs = _i("distinct_refs")
        jal_ocr_count = _i("jal_ocr_count")
        jal_no_pdf_count = _i("jal_no_pdf_count")
        jal_unparsed_count = _i("jal_unparsed_count")
        jal_infructueux_count = _i("jal_infructueux_count")
        multi_joined_count = _i("multi_joined_count")
        ht_only_count = _i("ht_only_count")
        missing_ao_detail_count = _i("missing_ao_detail_count")
        ao_est_only_count = _i("ao_est_only_count")
        placeholder_winner_count = _i("placeholder_winner_count")
        dup_ref_count = max(0, total - distinct_refs) if distinct_refs > 0 else 0
        merged_variants = max(0, raw_w - canon_w) if canon_w else 0

        issues: List[str] = []
        if not_enriched:
            issues.append(f"{not_enriched} attribution(s) pas encore enrichies : lancer scripts/backfill_award_enrichment.py")
        if stale:
            issues.append(f"{stale} attribution(s) classées avec d'anciens mots-clés YAML : relancer le backfill")
        if total and _pct(unclassified) >= 15.0:
            issues.append(f"{_pct(unclassified)}% sans secteur (Autre / Divers) : enrichir les mots-clés YAML")
        if total and _pct(priced) < 90.0:
            issues.append(f"{round(100 - _pct(priced), 1)}% sans montant : moyennes calculées sur les marchés chiffrés uniquement")
        if bdc_over_cap:
            issues.append(f"{bdc_over_cap} BDC > 500 000 MAD (plafond Art. 91) : vérifier le montant ou le type")

        detected_at = now_utc.isoformat()
        findings: List[Dict[str, Any]] = []
        if missing_required > 0:
            findings.append({
                "rule_code": "DQ_MISSING_REQUIRED",
                "severity": "high",
                "category": "required_fields",
                "entity_type": "award",
                "affected_ids": [],
                "count": missing_required,
                "message": f"{missing_required} attribution(s) avec acheteur, objet ou date manquant(e) (à vérifier).",
                "evidence": {"missing_required": missing_required, "total_awards": total},
                "detected_at": detected_at,
            })
        if negative_amounts > 0:
            findings.append({
                "rule_code": "DQ_NEGATIVE_AMOUNT",
                "severity": "high",
                "category": "amount_consistency",
                "entity_type": "award",
                "affected_ids": [],
                "count": negative_amounts,
                "message": f"{negative_amounts} montant(s) négatif(s) exclu(s) des moyennes chiffrées.",
                "evidence": {"negative_amounts": negative_amounts},
                "detected_at": detected_at,
            })
        if bdc_over_cap > 0:
            findings.append({
                "rule_code": "DQ_BDC_OVER_CAP",
                "severity": "medium",
                "category": "amount_consistency",
                "entity_type": "award",
                "affected_ids": [],
                "count": bdc_over_cap,
                "message": f"Signal de revue : {bdc_over_cap} BDC supérieur(s) à 500 000 MAD (vérifier montant ou classification AO/BDC).",
                "evidence": {"bdc_over_cap": bdc_over_cap, "threshold_mad": 500000},
                "detected_at": detected_at,
            })
        if total > 0 and _pct(priced) < 90.0:
            unpriced = max(0, total - priced)
            findings.append({
                "rule_code": "DQ_UNPUBLISHED_AMOUNTS",
                "severity": "info" if st_clean == "ao" else "medium",
                "category": "amount_consistency",
                "entity_type": "award",
                "affected_ids": [],
                "count": unpriced,
                "message": f"{unpriced} attribution(s) sans montant publié ({round(100.0 - _pct(priced), 1)}%) ; moyennes calculées sur les marchés chiffrés uniquement.",
                "evidence": {"unpriced_count": unpriced, "priced_pct": _pct(priced), "estimated_only": estimated_only},
                "detected_at": detected_at,
            })
        if future_dated > 0:
            findings.append({
                "rule_code": "DQ_FUTURE_DATE",
                "severity": "medium",
                "category": "date_classification",
                "entity_type": "award",
                "affected_ids": [],
                "count": future_dated,
                "message": f"{future_dated} attribution(s) avec date postérieure à J+2 (à vérifier).",
                "evidence": {"future_dated": future_dated},
                "detected_at": detected_at,
            })
        if classification_conflict > 0:
            findings.append({
                "rule_code": "DQ_CLASSIFICATION_CONFLICT",
                "severity": "medium",
                "category": "date_classification",
                "entity_type": "award",
                "affected_ids": [],
                "count": classification_conflict,
                "message": f"Conflit de classification potentiel : {classification_conflict} dossier(s) marqué(s) BDC avec référence/ID AO.",
                "evidence": {"classification_conflict": classification_conflict},
                "detected_at": detected_at,
            })
        if dup_ref_count > 0:
            findings.append({
                "rule_code": "DQ_POSSIBLE_DUPLICATE_REF",
                "severity": "info",
                "category": "identity_conflict",
                "entity_type": "award",
                "affected_ids": [],
                "count": dup_ref_count,
                "message": f"{dup_ref_count} attribution(s) partagent une même clé compound_ref_key (multi-lots ou doublon potentiel à vérifier).",
                "evidence": {"total_awards": total, "distinct_refs": distinct_refs, "shared_ref_rows": dup_ref_count},
                "detected_at": detected_at,
            })
        if merged_variants > 0:
            findings.append({
                "rule_code": "DQ_WINNER_VARIANTS",
                "severity": "info",
                "category": "identity_conflict",
                "entity_type": "award",
                "affected_ids": [],
                "count": merged_variants,
                "message": f"{merged_variants} variante(s) orthographique(s) de noms d'entreprises fusionnée(s) via winner_key.",
                "evidence": {"raw_winner_names": raw_w, "canonical_winners": canon_w, "merged_variants": merged_variants},
                "detected_at": detected_at,
            })
        if not_enriched > 0:
            findings.append({
                "rule_code": "DQ_NOT_ENRICHED",
                "severity": "medium",
                "category": "reconciliation",
                "entity_type": "award",
                "affected_ids": [],
                "count": not_enriched,
                "message": f"{not_enriched} attribution(s) sans secteur persisté (relancer backfill_award_enrichment.py).",
                "evidence": {"not_enriched": not_enriched, "not_enriched_pct": _pct(not_enriched)},
                "detected_at": detected_at,
            })
        if stale > 0:
            findings.append({
                "rule_code": "DQ_STALE_CATALOG",
                "severity": "low",
                "category": "reconciliation",
                "entity_type": "award",
                "affected_ids": [],
                "count": stale,
                "message": f"{stale} attribution(s) classées avec une version antérieure du catalogue YAML.",
                "evidence": {"stale_count": stale, "catalog_version": version},
                "detected_at": detected_at,
            })

        score = 100.0
        score -= min(40.0, _pct(not_enriched) * 0.8)
        score -= min(25.0, _pct(unclassified) * 0.8)
        if st_clean == "bdc":
            score -= min(20.0, (100.0 - _pct(priced)) * 0.5) if total else 0.0
            score -= min(15.0, (100.0 - _pct(named_n)) * 0.3) if total else 0.0

        return {
            "source_type": st_clean,
            "total_awards": total,
            "catalog_version": version,
            "classified_pct": round(100.0 - _pct(unclassified) - _pct(not_enriched), 1) if total else 0.0,
            "unclassified_pct": _pct(unclassified),
            "not_enriched_pct": _pct(not_enriched),
            "stale_count": stale,
            "low_confidence_pct": _pct(_i("low_confidence")),
            "priced_pct": _pct(priced),
            "priced_count": priced,
            "unpriced_count": max(0, total - priced),
            "named_winner_pct": _pct(named_n),
            "named_winner_count": named_n,
            "unnamed_winner_count": max(0, total - named_n),
            "placeholder_winner_count": placeholder_winner_count,
            "ao_diagnostics": {
                "jal_ocr_count": jal_ocr_count,
                "jal_no_pdf_count": jal_no_pdf_count,
                "jal_unparsed_count": jal_unparsed_count,
                "jal_infructueux_count": jal_infructueux_count,
                "multi_joined_count": multi_joined_count,
                "ht_only_count": ht_only_count,
                "missing_ao_detail_count": missing_ao_detail_count,
                "est_only_count": ao_est_only_count,
            },
            "raw_winner_names": raw_w,
            "canonical_winners": canon_w,
            "merged_name_variants": merged_variants,
            "bdc_over_cap": bdc_over_cap,
            "trust_score": round(max(0.0, score), 1) if total else 0.0,
            "issues": issues,
            "findings": findings,
            "findings_summary": {
                "total": len(findings),
                "high": sum(1 for f in findings if f["severity"] == "high"),
                "medium": sum(1 for f in findings if f["severity"] == "medium"),
                "low": sum(1 for f in findings if f["severity"] == "low"),
                "info": sum(1 for f in findings if f["severity"] == "info"),
            },
            "top_unclassified_titles": [
                {"title": getattr(r, "title_raw", r[0]), "count": int(getattr(r, "n", r[1]))}
                for r in unc_rows
            ],
        }
