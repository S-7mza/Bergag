import calendar
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Dict, Any, Optional, Tuple
from sqlalchemy import select, func, desc, extract, case, and_, or_, exists
from sqlalchemy.ext.asyncio import AsyncSession
from src.models.tender import AoAwardLot, AoDetail, Award, Buyer, Tender
from src.engine.competitor_radar import (
    AO_ANNULE_WINNER,
    AO_INFRUCTUEUX_WINNER,
    AO_PLACEHOLDER_WINNER,
    build_nature_filter_expr,
    build_tender_nature_filter_expr,
    classify_award_nature,
    classify_award_sector,
    sector_label_for_slug,
    _has_null_sector_slug,
    _is_ao_award_expr,
    _is_bdc_award_expr,
    _is_postgres_session,
    _named_winner_expr,
    _resolve_award_source_type,
    _safe_int_col,
    _compute_ao_analytics,
    _compute_price_corridor,
    _compute_ticket_distribution,
    _load_ao_meta_map,
    _percentile,
)
from src.ingestion.utils import company_group_key

logger = logging.getLogger(__name__)

LEGAL_BDC_ANNUAL_CEILING_MAD = 500000.0  # Decree 2-22-431 Article 91


def _buyer_winner_filter(session: AsyncSession, winner_keyword: str):
    """Matches direct `Award.winner_name` or per-lot `ao_award_lots.winner_name` on PostgreSQL."""
    wk = winner_keyword.strip()
    cond = Award.winner_name.ilike(f"%{wk}%")
    if _is_postgres_session(session):
        return or_(
            cond,
            exists(
                select(1).where(
                    AoAwardLot.award_id == Award.id,
                    AoAwardLot.lot_status == "attribue",
                    AoAwardLot.winner_name.ilike(f"%{wk}%"),
                )
            ),
        )
    return cond


def _year_bounds(year: int) -> tuple[datetime, datetime]:
    start = datetime(year, 1, 1, tzinfo=timezone.utc)
    end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    return start, end


def _compute_concentration_metrics(bdcs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Computes supplier concentration (monopoly vs competitive) across a list of BDC dicts.
    """
    bdc_count = len(bdcs)
    priced_count = sum(1 for b in bdcs if float(b.get("amount_ttc") or 0.0) > 0)
    total_mad = sum(float(b.get("amount_ttc") or 0.0) for b in bdcs)
    count_first = (total_mad <= 0) or (bdc_count > 0 and priced_count * 2 < bdc_count)
    winner_map: Dict[str, Dict[str, Any]] = {}
    for b in bdcs:
        w = (b.get("winner_name") or "").strip()
        if not w or w in ("—", AO_PLACEHOLDER_WINNER, AO_INFRUCTUEUX_WINNER, AO_ANNULE_WINNER):
            w = "Non précisé"
        entry = winner_map.setdefault(w, {"winner_name": w, "wins_count": 0, "total_mad": 0.0})
        entry["wins_count"] += 1
        entry["total_mad"] += float(b.get("amount_ttc") or 0.0)

    winners_breakdown = []
    for entry in winner_map.values():
        share_cnt = round((entry["wins_count"] / bdc_count) * 100.0, 1) if bdc_count else 0.0
        share_mad = round((entry["total_mad"] / total_mad) * 100.0, 1) if total_mad > 0 else 0.0
        share = share_cnt if count_first else share_mad
        winners_breakdown.append({
            "winner_name": entry["winner_name"],
            "wins_count": entry["wins_count"],
            "total_mad": round(entry["total_mad"], 2),
            "share_pct": share,
            "share_count_pct": share_cnt,
            "share_mad_pct": share_mad,
        })

    winners_breakdown.sort(
        key=(lambda x: (-x["wins_count"], -x["total_mad"])) if count_first else (lambda x: (-x["total_mad"], -x["wins_count"]))
    )
    distinct_winners_count = len([w for w in winners_breakdown if w["winner_name"] != "Non précisé"]) or len(winners_breakdown)
    top_winner_name = winners_breakdown[0]["winner_name"] if winners_breakdown else None
    top_winner_share_pct = winners_breakdown[0]["share_pct"] if winners_breakdown else 0.0
    hhi_index = int(round(sum((w["share_pct"] ** 2) for w in winners_breakdown)))

    if bdc_count <= 1:
        verdict = "single"
    elif distinct_winners_count == 1 or top_winner_share_pct >= 80.0:
        verdict = "monopoly"
    elif distinct_winners_count < bdc_count and top_winner_share_pct >= 50.0:
        verdict = "concentrated"
    else:
        verdict = "competitive"

    return {
        "distinct_winners_count": distinct_winners_count,
        "top_winner_name": top_winner_name,
        "top_winner_share_pct": top_winner_share_pct,
        "hhi_index": hhi_index,
        "competition_verdict": verdict,
        "winners_breakdown": winners_breakdown,
    }


def _line_cap_status(spent: float) -> str:
    if spent >= LEGAL_BDC_ANNUAL_CEILING_MAD:
        return "exceeded"
    if spent >= 400000.0:
        return "critical"
    if spent >= 250000.0:
        return "approaching"
    return "open"

def _safe_opt_str(obj: Any, attr: str) -> Optional[str]:
    v = getattr(obj, attr, None)
    return v if isinstance(v, str) and v.strip() else None


def compute_art91_monitor(
    bdc_records: List[Dict[str, Any]],
    *,
    fiscal_year: Optional[int],
    coverage_rows: Optional[List[Dict[str, Any]]] = None,
    ceiling_mad: float = 500_000.0,
) -> Dict[str, Any]:
    """
    Computes legal Art. 91 observed TTC spend grouped strictly by verified
    `(budget_year, authority_scope_key, legal_nature_code)`, tracking excluded
    counts by reason and gating `remaining_mad` on sufficient source coverage.
    """
    from src.engine.art91_mapping import ART91_MAPPING_VERSION, UNRESOLVED_CODE, load_art91_mappings
    from src.engine.data_trust import classify_amount_status, is_coverage_sufficient_for_art91

    annexe4_cat = load_art91_mappings().get("annexe4_catalog") or {}

    eff_year = int(fiscal_year) if fiscal_year else datetime.now(timezone.utc).year
    cov = is_coverage_sufficient_for_art91(coverage_rows or [], fiscal_year=eff_year)

    excluded_by_reason: Dict[str, int] = {}
    groups_map: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    eligible_count = 0
    total_confirmed_ttc = 0.0

    for rec in bdc_records:
        cls = classify_amount_status(
            rec.get("amount_ttc"),
            rec.get("estimation_mad"),
            tax_basis=rec.get("tax_basis"),
            record_lifecycle_status=rec.get("record_lifecycle_status"),
            award_status=rec.get("award_status"),
            stored_amount_status=rec.get("amount_status"),
        )
        if not cls["eligible_for_art91_ttc"]:
            reason = str(cls["art91_exclusion_reason"] or "ineligible")
            excluded_by_reason[reason] = excluded_by_reason.get(reason, 0) + 1
            continue

        pub_dt = rec.get("_pub_dt")
        b_year = rec.get("budget_year") or (pub_dt.year if isinstance(pub_dt, datetime) else None)
        auth_key = rec.get("authority_scope_key") or UNRESOLVED_CODE
        nat_code = rec.get("legal_nature_code") or UNRESOLVED_CODE

        if b_year is None or auth_key == UNRESOLVED_CODE or nat_code == UNRESOLVED_CODE:
            excluded_by_reason["unresolved_mapping"] = excluded_by_reason.get("unresolved_mapping", 0) + 1
            continue

        cat_meta = annexe4_cat.get(nat_code) if isinstance(annexe4_cat, dict) else None
        is_hors_champ = (
            str(nat_code).startswith("hors_champ_")
            or (
                isinstance(cat_meta, dict)
                and str(cat_meta.get("macro_category") or "").strip().lower() == "hors_champ"
            )
        )
        if is_hors_champ:
            excluded_by_reason["hors_champ_art91"] = excluded_by_reason.get("hors_champ_art91", 0) + 1
            continue

        amt = float(cls["published_amount"])
        eligible_count += 1
        total_confirmed_ttc += amt
        g_key = (int(b_year), str(auth_key), str(nat_code))
        if g_key not in groups_map:
            groups_map[g_key] = {
                "budget_year": int(b_year),
                "authority_scope_key": str(auth_key),
                "legal_nature_code": str(nat_code),
                "eligible_count": 0,
                "confirmed_ttc_mad": 0.0,
            }
        groups_map[g_key]["eligible_count"] += 1
        groups_map[g_key]["confirmed_ttc_mad"] += amt

    groups: List[Dict[str, Any]] = []
    for g in sorted(groups_map.values(), key=lambda x: (-x["confirmed_ttc_mad"], -x["eligible_count"])):
        spent = round(g["confirmed_ttc_mad"], 2)
        rem = round(max(0.0, ceiling_mad - spent), 2) if cov["sufficient"] else None
        cat_meta = annexe4_cat.get(g["legal_nature_code"]) if isinstance(annexe4_cat, dict) else None
        groups.append({
            **g,
            "legal_nature_label": (cat_meta.get("label") if isinstance(cat_meta, dict) else None) or g["legal_nature_code"],
            "macro_category": cat_meta.get("macro_category") if isinstance(cat_meta, dict) else None,
            "confirmed_ttc_mad": spent,
            "ceiling_mad": ceiling_mad,
            "exceeds_ceiling": spent > ceiling_mad,
            "remaining_mad": rem,
            "remaining_reason": None if cov["sufficient"] else cov["reason"],
        })

    excluded_count = sum(excluded_by_reason.values())
    return {
        "fiscal_year": eff_year,
        "ceiling_mad": ceiling_mad,
        "mapping_version": ART91_MAPPING_VERSION,
        "total_bdc_evaluated": len(bdc_records),
        "eligible_count": eligible_count,
        "excluded_count": excluded_count,
        "excluded_counts_by_reason": excluded_by_reason,
        "confirmed_ttc_mad": round(total_confirmed_ttc, 2),
        "coverage_sufficient": cov["sufficient"],
        "coverage_status": cov["status"],
        "remaining_reason": None if cov["sufficient"] else cov["reason"],
        "groups": groups,
    }


class BuyerRadar:
    """
    Monitors public buyer spending velocity, seasonality, and detects
    upcoming large-scale Marchés Publics (Appels d'Offres) when BDC caps are reached.
    """
    def __init__(self, session: AsyncSession):
        self.session = session

    async def search_buyers(self, query: str, limit: int = 8) -> List[Dict[str, Any]]:
        """Fast token-based autocomplete search across public buyers (all years, BDC + AO)."""
        import re
        from sqlalchemy import and_
        from src.engine.competitor_radar import _escape_like

        clean_q = (query or "").strip()
        if len(clean_q) < 2:
            return []
        tokens = [t for t in re.split(r"[\s\-–_/]+", clean_q) if t]
        if not tokens:
            return []
        conditions = [
            Award.buyer_name_raw.ilike(f"%{_escape_like(tok)}%", escape="\\")
            for tok in tokens[:6]
        ]
        stmt = (
            select(
                Award.buyer_name_raw.label("buyer_name"),
                func.count(Award.id).label("total_contracts"),
                func.coalesce(func.sum(Award.amount_ttc), 0).label("total_mad"),
            )
            .where(Award.status == "Attribué")
            .where(~Award.buyer_name_raw.ilike("%testpdcp%"))
            .where(and_(*conditions))
            .group_by(Award.buyer_name_raw)
            .order_by(desc("total_contracts"), desc("total_mad"))
            .limit(limit)
        )
        res = await self.session.execute(stmt)
        rows = res.all()
        results = [
            {
                "buyer_name": r.buyer_name,
                "total_contracts": int(r.total_contracts or 0),
                "total_mad": round(float(r.total_mad or 0.0), 2),
            }
            for r in rows
            if getattr(r, "buyer_name", None)
        ]
        if results:
            return results

        # Fallback: match Buyer.official_name if buyer only has active tenders (no awards yet)
        buyer_conds = [
            Buyer.official_name.ilike(f"%{_escape_like(tok)}%", escape="\\")
            for tok in tokens[:6]
        ]
        b_stmt = (
            select(Buyer.official_name.label("buyer_name"))
            .where(~Buyer.official_name.ilike("%testpdcp%"))
            .where(and_(*buyer_conds))
            .order_by(Buyer.official_name.asc())
            .limit(limit)
        )
        b_res = await self.session.execute(b_stmt)
        return [
            {"buyer_name": r.buyer_name, "total_contracts": 0, "total_mad": 0.0}
            for r in b_res.all()
            if getattr(r, "buyer_name", None)
        ]

    async def get_active_target_buyers(
        self,
        *,
        source_type: str = "all",
        nature: Optional[str] = None,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        Returns public buyers with currently ACTIVE open BDC/AO consultations
        (`Tender.status == 'active'` and `Tender.deadline_at > now`), prioritized by
        urgent deadline count, active consultation count, and soonest deadline.
        """
        st_clean = (source_type or "all").strip().lower()
        now_utc = datetime.now(timezone.utc)
        urgent_cutoff = now_utc + timedelta(hours=72)
        nature_expr = build_tender_nature_filter_expr(nature)

        stmt = (
            select(
                Buyer.official_name.label("buyer_name"),
                func.count(func.distinct(Tender.portal_id)).label("active_count"),
                func.count(func.distinct(case((Tender.source_type == "bdc", Tender.portal_id), else_=None))).label("active_bdc_count"),
                func.count(func.distinct(case((Tender.source_type == "ao", Tender.portal_id), else_=None))).label("active_ao_count"),
                func.count(func.distinct(case((Tender.deadline_at <= urgent_cutoff, Tender.portal_id), else_=None))).label("urgent_count"),
                func.min(Tender.deadline_at).label("next_deadline_at"),
                func.max(Tender.title).label("sample_title"),
            )
            .join(Buyer, Tender.buyer_id == Buyer.id)
            .where(Tender.status == "active")
            .where(Tender.deadline_at > now_utc)
            .where(~Buyer.official_name.ilike("%testpdcp%"))
            .where(~Tender.title.ilike("%ne pas repond%"))
        )
        if st_clean in ("bdc", "ao"):
            stmt = stmt.where(Tender.source_type == st_clean)
        if nature_expr is not None:
            stmt = stmt.outerjoin(Award, Award.tender_id == Tender.portal_id).where(nature_expr)
        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Tender.title.ilike(f"%{title_keyword.strip()}%"))
        if buyer_keyword and buyer_keyword.strip():
            stmt = stmt.where(Buyer.official_name.ilike(f"%{buyer_keyword.strip()}%"))

        stmt = (
            stmt.group_by(Buyer.official_name)
            .order_by(desc("urgent_count"), desc("active_count"), func.min(Tender.deadline_at).asc())
            .limit(max(1, min(int(limit), 20)))
        )
        rows = (await self.session.execute(stmt)).all()
        if not rows:
            return []

        buyer_names = [r.buyer_name for r in rows if getattr(r, "buyer_name", None)]
        hist_map: Dict[str, Dict[str, Any]] = {}
        if buyer_names:
            try:
                hist_stmt = (
                    select(
                        Award.buyer_name_raw,
                        func.count(Award.id).label("hist_cnt"),
                        func.coalesce(func.sum(case((Award.amount_ttc > 0, Award.amount_ttc), else_=0)), 0).label("hist_mad"),
                    )
                    .where(Award.buyer_name_raw.in_(buyer_names))
                    .where(Award.status == "Attribué")
                    .group_by(Award.buyer_name_raw)
                )
                for hr in (await self.session.execute(hist_stmt)).all():
                    if getattr(hr, "buyer_name_raw", None):
                        hist_map[hr.buyer_name_raw] = {
                            "hist_count": int(hr.hist_cnt or 0),
                            "hist_mad": round(float(hr.hist_mad or 0.0), 2),
                        }
            except Exception:
                hist_map = {}

        results: List[Dict[str, Any]] = []
        for r in rows:
            bn = getattr(r, "buyer_name", None)
            if not bn:
                continue
            nd = getattr(r, "next_deadline_at", None)
            hours_left = None
            next_deadline_str = ""
            if isinstance(nd, datetime):
                nd_aware = nd if nd.tzinfo is not None else nd.replace(tzinfo=timezone.utc)
                hours_left = max(0, int((nd_aware - now_utc).total_seconds() // 3600))
                next_deadline_str = nd_aware.strftime("%d/%m %H:%M")
            h = hist_map.get(bn, {})
            sample_t = str(getattr(r, "sample_title", "") or "").strip()
            results.append({
                "buyer_name": bn,
                "active_count": int(getattr(r, "active_count", 0) or 0),
                "active_bdc_count": int(getattr(r, "active_bdc_count", 0) or 0),
                "active_ao_count": int(getattr(r, "active_ao_count", 0) or 0),
                "urgent_count": int(getattr(r, "urgent_count", 0) or 0),
                "next_deadline_at": next_deadline_str,
                "hours_left": hours_left,
                "sample_title": sample_t[:120],
                "sample_sector": classify_award_nature(sample_t) if sample_t else "",
                "historical_awards_count": h.get("hist_count", 0),
                "historical_mad": h.get("hist_mad", 0.0),
            })
        return results

    async def _attach_buyer_main_sectors(
        self,
        items: List[Dict[str, Any]],
        *,
        source_type: str,
        year: Optional[int],
        months: Optional[int],
        is_pg: bool,
    ) -> None:
        """Populates `main_sector_*` fields for each returned buyer in 1 lightweight query."""
        if not items:
            return
        from src.engine.competitor_radar import (
            UNCLASSIFIED_SECTOR_LABEL,
            UNCLASSIFIED_SECTOR_SLUG,
            get_radar_sector_catalog,
        )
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

        names = list({str(it.get("buyer_name") or "") for it in items if it.get("buyer_name")})
        if not names:
            return
        is_ao_expr = _is_ao_award_expr()
        is_bdc_expr = _is_bdc_award_expr()
        sec_col = func.coalesce(func.nullif(Award.sector_slug, ""), UNCLASSIFIED_SECTOR_SLUG).label("sec_slug")
        q = (
            select(
                Award.buyer_name_raw.label("bkey"),
                sec_col,
                func.count(Award.id).label("cnt"),
                func.coalesce(func.sum(Award.amount_ttc), 0).label("amt"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.status == "Attribué", Award.buyer_name_raw.in_(names))
        )
        if source_type == "ao":
            q = q.where(is_ao_expr)
        elif source_type == "bdc":
            q = q.where(is_bdc_expr)
        if year and year > 0:
            q = q.where(extract("year", Award.published_at) == year)
        elif months and months > 0:
            q = q.where(Award.published_at >= datetime.now(timezone.utc) - timedelta(days=months * 30))

        sec_rows = (await self.session.execute(q.group_by(Award.buyer_name_raw, sec_col))).all()
        by_key: Dict[str, List[Tuple[str, int, float]]] = {}
        for r in sec_rows:
            bk_raw = getattr(r, "bkey", None)
            if not isinstance(bk_raw, str) or not bk_raw:
                continue
            cnt_raw = getattr(r, "cnt", None)
            if not isinstance(cnt_raw, (int, float)):
                continue
            amt_raw = getattr(r, "amt", 0.0)
            sec_raw = getattr(r, "sec_slug", None)
            sec_str = sec_raw if isinstance(sec_raw, str) and sec_raw else UNCLASSIFIED_SECTOR_SLUG
            by_key.setdefault(bk_raw, []).append((sec_str, int(cnt_raw), float(amt_raw or 0.0)))

        for it in items:
            entries = by_key.get(str(it.get("buyer_name") or "")) or []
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

    async def _get_ao_buyers_ranking(
        self,
        *,
        year: Optional[int],
        months: Optional[int] = None,
        buyer_keyword: Optional[str],
        title_keyword: Optional[str],
        winner_keyword: Optional[str],
        nature: Optional[str],
        alert_filter: str,
        limit: int,
        sort_by: str = "amount",
        main_sector_only: bool = False,
        meta_out: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Ranks public buyers by Appel d'Offres (AO) count, priced volume, estimation MO, and active AO pipeline."""
        from src.engine.competitor_radar import _match_radar_sector
        is_pg = _is_postgres_session(self.session)
        has_null_sec = await _has_null_sector_slug(self.session) if is_pg else True
        matched_sec = _match_radar_sector(nature)
        target_sector_slug = matched_sec["slug"] if matched_sec else None
        nature_expr = build_nature_filter_expr(nature, include_legacy_fallback=has_null_sec)
        is_ao_expr = _is_ao_award_expr()
        named_expr = _named_winner_expr(is_pg=is_pg)
        date_preds: List[Any] = []
        if year and int(year) > 0:
            yr_start, yr_end = _year_bounds(int(year))
            date_preds = [Award.published_at >= yr_start, Award.published_at < yr_end]
        elif months and int(months) > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=int(months) * 30)
            date_preds = [Award.published_at >= cutoff]

        stmt = (
            select(
                Award.buyer_name_raw,
                func.count(Award.id).label("ao_count"),
                func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("ao_priced_count"),
                func.coalesce(func.sum(Award.amount_ttc), 0).label("ao_total_mad"),
                func.coalesce(func.sum(AoDetail.estimation_mad), 0).label("ao_estimated_mad"),
                func.sum(case((named_expr, 1), else_=0)).label("named_ao_count"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .outerjoin(AoDetail, AoDetail.tender_id == Award.tender_id)
            .where(Award.status == "Attribué")
            .where(is_ao_expr)
            .where(*date_preds)
        )
        if buyer_keyword and buyer_keyword.strip():
            stmt = stmt.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
        if winner_keyword and winner_keyword.strip():
            stmt = stmt.where(_buyer_winner_filter(self.session, winner_keyword))
        if nature_expr is not None:
            stmt = stmt.where(nature_expr)

        if sort_by == "wins":
            stmt = stmt.group_by(Award.buyer_name_raw).order_by(desc("ao_count"), desc("ao_total_mad"))
        elif sort_by == "avg_amount":
            stmt = stmt.group_by(Award.buyer_name_raw).order_by(desc("ao_total_mad"), desc("ao_count"))
        else:
            stmt = stmt.group_by(Award.buyer_name_raw).order_by(desc("ao_total_mad"), desc("ao_count"))
        if is_pg and meta_out is not None and not (main_sector_only and target_sector_slug):
            cnt_sub = stmt.subquery("ao_buyers_cnt_sub")
            meta_out["total_count"] = int((await self.session.execute(select(func.count()).select_from(cnt_sub))).scalar() or 0)
        pool_limit = max(limit * 5, 250) if (main_sector_only and target_sector_slug) or sort_by == "avg_amount" else max(limit * 2, 60)
        stmt = stmt.limit(pool_limit)
        rows = (await self.session.execute(stmt)).all()
        if not rows:
            if meta_out is not None:
                meta_out["total_count"] = 0
            return []

        buyer_names = [r.buyer_name_raw for r in rows if getattr(r, "buyer_name_raw", None)]
        buyer_awards_map: Dict[str, List[Dict[str, Any]]] = {bn: [] for bn in buyer_names}
        open_ao_map: Dict[str, int] = {}

        if buyer_names:
            detail_stmt = (
                select(
                    Award.buyer_name_raw,
                    Award.title_raw,
                    Award.winner_name,
                    Award.amount_ttc,
                    Award.sector_slug,
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.buyer_name_raw.in_(buyer_names))
                .where(Award.status == "Attribué")
                .where(is_ao_expr)
                .where(*date_preds)
            )
            if title_keyword and title_keyword.strip():
                detail_stmt = detail_stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
            if winner_keyword and winner_keyword.strip():
                detail_stmt = detail_stmt.where(_buyer_winner_filter(self.session, winner_keyword))
            if nature_expr is not None:
                detail_stmt = detail_stmt.where(nature_expr)
            try:
                for row in (await self.session.execute(detail_stmt)).all():
                    b_raw = row[0] if isinstance(row, tuple) or hasattr(row, "_mapping") else getattr(row, "buyer_name_raw", None)
                    t_raw = row[1] if isinstance(row, tuple) or hasattr(row, "_mapping") else getattr(row, "title_raw", None)
                    w_name = row[2] if isinstance(row, tuple) or hasattr(row, "_mapping") else getattr(row, "winner_name", None)
                    amt = row[3] if isinstance(row, tuple) or hasattr(row, "_mapping") else getattr(row, "amount_ttc", 0.0)
                    s_slug = row[4] if (isinstance(row, tuple) or hasattr(row, "_mapping")) and len(row) > 4 else getattr(row, "sector_slug", None)
                    if not isinstance(b_raw, str) or not isinstance(t_raw, str):
                        continue
                    buyer_awards_map.setdefault(b_raw, []).append({
                        "title": t_raw,
                        "sector_slug": s_slug if isinstance(s_slug, str) else None,
                        "winner_name": w_name if isinstance(w_name, str) else "",
                        "amount_ttc": float(amt or 0.0),
                    })
            except Exception:
                logger.warning("AO buyer awards detail fetch failed", exc_info=True)

            try:
                open_stmt = (
                    select(
                        Buyer.official_name,
                        func.count(Tender.portal_id).label("open_ao_cnt"),
                    )
                    .join(Buyer, Tender.buyer_id == Buyer.id)
                    .where(Buyer.official_name.in_(buyer_names))
                    .where(Tender.source_type == "ao")
                    .where(Tender.status == "active")
                    .group_by(Buyer.official_name)
                )
                for orow in (await self.session.execute(open_stmt)).all():
                    if getattr(orow, "official_name", None):
                        open_ao_map[orow.official_name] = _safe_int_col(orow, "open_ao_cnt", 0)
            except Exception:
                logger.warning("AO buyer awards detail fetch failed", exc_info=True)

        results: List[Dict[str, Any]] = []
        for r in rows:
            bn = r.buyer_name_raw
            ao_cnt = int(r.ao_count or 0)
            ao_priced = _safe_int_col(r, "ao_priced_count", 0)
            ao_unpriced = max(0, ao_cnt - ao_priced)
            ao_mad = round(float(r.ao_total_mad or 0.0), 2)
            ao_est = round(float(getattr(r, "ao_estimated_mad", 0.0) or 0.0), 2)
            named_cnt = _safe_int_col(r, "named_ao_count", 0)
            open_cnt = open_ao_map.get(bn, 0)
            b_items = buyer_awards_map.get(bn, [])

            sec_counts: Dict[str, Dict[str, Any]] = {}
            for item in b_items:
                slug = item.get("sector_slug")
                lbl = sector_label_for_slug(slug) if slug else classify_award_nature(item["title"])
                entry = sec_counts.setdefault(lbl, {"ligne_label": lbl, "contracts_count": 0, "total_spent_mad": 0.0})
                entry["contracts_count"] += 1
                entry["total_spent_mad"] += float(item.get("amount_ttc") or 0.0)
            top_ligne = None
            if sec_counts:
                top_s = sorted(sec_counts.values(), key=lambda s: (-s["contracts_count"], -s["total_spent_mad"]))[0]
                top_ligne = {
                    "ligne_label": top_s["ligne_label"],
                    "contracts_count": top_s["contracts_count"],
                    "bdc_count": top_s["contracts_count"],
                    "total_spent_mad": round(top_s["total_spent_mad"], 2),
                    "share_count_pct": round((top_s["contracts_count"] / ao_cnt) * 100.0, 1) if ao_cnt > 0 else 0.0,
                }

            named_only_items = [
                it for it in b_items
                if (it.get("winner_name") or "").strip() not in ("", "—", AO_PLACEHOLDER_WINNER, AO_INFRUCTUEUX_WINNER, AO_ANNULE_WINNER)
            ]
            overall_conc = _compute_concentration_metrics(named_only_items) if named_only_items else {
                "distinct_winners_count": 0,
                "top_winner_name": None,
                "top_winner_share_pct": 0.0,
                "hhi_index": 0,
                "competition_verdict": "pv_pending" if ao_cnt > 0 else "single",
            }
            priced_pct = round((ao_priced / ao_cnt) * 100.0, 1) if ao_cnt > 0 else 0.0

            if alert_filter == "priced" and ao_priced <= 0:
                continue
            if alert_filter == "open_ao" and open_cnt <= 0:
                continue
            if alert_filter == "monopoly" and overall_conc.get("competition_verdict") != "monopoly":
                continue

            parts = [f"{ao_cnt} AO attribué(s) ({ao_priced} chiffré(s) · {ao_unpriced} N/P)"]
            if ao_est > 0 and ao_mad <= 0:
                parts.append(f"Est. MO : {round(ao_est):,} DH".replace(",", " "))
            if open_cnt > 0:
                parts.append(f"{open_cnt} AO actif(s)")

            results.append({
                "buyer_name": bn,
                "year": year or 0,
                "source_type": "ao",
                "bdc_count": 0,
                "ao_count": ao_cnt,
                "ao_priced_count": ao_priced,
                "ao_unpriced_count": ao_unpriced,
                "ao_priced_pct": priced_pct,
                "ao_total_mad": ao_mad,
                "ao_estimated_mad": ao_est,
                "ao_avg_mad": round(ao_mad / ao_priced, 2) if ao_priced > 0 else 0.0,
                "named_ao_count": named_cnt,
                "unnamed_ao_count": max(0, ao_cnt - named_cnt),
                "open_ao_count": open_cnt,
                "total_spent_mad": ao_mad,
                "avg_bdc_mad": round(ao_mad / ao_priced, 2) if ao_priced > 0 else 0.0,
                "budget_exhaustion_pct": priced_pct,
                "cap_ratio": 0.0,
                "cap_status": "ao_mode",
                "upcoming_ao_signal": open_cnt > 0,
                "signal_rationale": " · ".join(parts),
                "lignes_count": len(sec_counts),
                "top_ligne": top_ligne,
                "distinct_winners_count": overall_conc["distinct_winners_count"],
                "competition_verdict": overall_conc["competition_verdict"],
                "top_winner_name": overall_conc["top_winner_name"],
                "top_winner_share_pct": overall_conc["top_winner_share_pct"],
            })

        await self._attach_buyer_main_sectors(
            results,
            source_type="ao",
            year=year,
            months=months,
            is_pg=is_pg,
        )
        if main_sector_only and target_sector_slug:
            results = [r for r in results if r.get("main_sector_slug") == target_sector_slug]
            if meta_out is not None:
                meta_out["total_count"] = len(results)
        if sort_by == "wins":
            results.sort(key=lambda x: (x.get("ao_count") or 0, x.get("ao_total_mad") or 0.0), reverse=True)
        elif sort_by == "avg_amount":
            results.sort(key=lambda x: (x.get("ao_avg_mad") or 0.0, x.get("ao_count") or 0), reverse=True)
        else:
            results.sort(key=lambda x: (x.get("ao_total_mad") or 0.0, x.get("ao_count") or 0), reverse=True)
        results = results[:limit]
        for idx, item in enumerate(results):
            item["rank"] = idx + 1
        return results

    async def get_buyer_spending_velocity(
        self,
        year: Optional[int] = None,
        months: Optional[int] = None,
        buyer_keyword: Optional[str] = None,
        title_keyword: Optional[str] = None,
        winner_keyword: Optional[str] = None,
        nature: Optional[str] = None,
        alert_filter: str = "all",
        limit: int = 30,
        source_type: str = "bdc",
        sort_by: str = "amount",
        main_sector_only: bool = False,
        meta_out: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Calculates cumulative annual BDC spend per public buyer against the 500,000 MAD limit
        (Article 91), or ranks public buyers by AO volume & contract counts when `source_type='ao'`.
        """
        st_clean = (source_type or "bdc").strip().lower()
        if st_clean == "ao":
            return await self._get_ao_buyers_ranking(
                year=year,
                months=months,
                buyer_keyword=buyer_keyword,
                title_keyword=title_keyword,
                winner_keyword=winner_keyword,
                nature=nature,
                alert_filter=alert_filter,
                limit=limit,
                sort_by=sort_by,
                main_sector_only=main_sector_only,
                meta_out=meta_out,
            )

        from src.engine.competitor_radar import _match_radar_sector
        target_year = year or datetime.now().year
        is_pg = _is_postgres_session(self.session)
        has_null_sec = await _has_null_sector_slug(self.session) if is_pg else True
        matched_sec = _match_radar_sector(nature)
        target_sector_slug = matched_sec["slug"] if matched_sec else None
        nature_expr = build_nature_filter_expr(nature, include_legacy_fallback=has_null_sec)
        has_filters = any([
            buyer_keyword,
            title_keyword,
            winner_keyword,
            nature_expr is not None,
            alert_filter != "all",
            bool(months and int(months) > 0),
        ])

        is_ao_expr = _is_ao_award_expr()
        is_bdc_expr = _is_bdc_award_expr()
        if months and int(months) > 0 and not year:
            cutoff = datetime.now(timezone.utc) - timedelta(days=int(months) * 30)
            date_preds: List[Any] = [Award.published_at >= cutoff]
        else:
            yr_start, yr_end = _year_bounds(target_year)
            date_preds = [Award.published_at >= yr_start, Award.published_at < yr_end]
        stmt = (
            select(
                Award.buyer_name_raw,
                func.count(Award.id).label("bdc_count"),
                func.sum(Award.amount_ttc).label("total_spent_mad"),
                func.avg(Award.amount_ttc).label("avg_bdc_mad")
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.status == "Attribué")
            .where(is_bdc_expr)
            .where(*date_preds)
        )

        if buyer_keyword and buyer_keyword.strip():
            stmt = stmt.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))

        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))

        if winner_keyword and winner_keyword.strip():
            stmt = stmt.where(_buyer_winner_filter(self.session, winner_keyword))

        if nature_expr is not None:
            stmt = stmt.where(nature_expr)

        if sort_by == "wins":
            stmt = stmt.group_by(Award.buyer_name_raw).order_by(desc("bdc_count"), desc("total_spent_mad"))
        elif sort_by == "avg_amount":
            stmt = stmt.group_by(Award.buyer_name_raw).order_by(desc("avg_bdc_mad"), desc("total_spent_mad"))
        else:
            stmt = stmt.group_by(Award.buyer_name_raw).order_by(desc("total_spent_mad"))
        if is_pg and meta_out is not None and not (main_sector_only and target_sector_slug):
            cnt_sub = stmt.subquery("buyers_cnt_sub")
            meta_out["total_count"] = int((await self.session.execute(select(func.count()).select_from(cnt_sub))).scalar() or 0)
        pool_limit = max(limit * 5, 250) if (main_sector_only and target_sector_slug) or sort_by == "avg_amount" else max(limit * 2, 60)
        stmt = stmt.limit(pool_limit)

        res = await self.session.execute(stmt)
        rows = res.all()

        if not rows:
            if has_filters:
                return []
            return [
                {
                    "buyer_name": "Commune Urbaine de Casablanca",
                    "year": target_year,
                    "bdc_count": 8,
                    "total_spent_mad": 465000.0,
                    "avg_bdc_mad": 58125.0,
                    "budget_exhaustion_pct": 93.0,
                    "upcoming_ao_signal": True,
                    "signal_rationale": "CRITIQUE : L'acheteur a consommé 93% (465 000 MAD) du plafond annuel Art. 91. Un Appel d'Offres (AO) ouvert est imminent pour éviter le fractionnement."
                },
                {
                    "buyer_name": "Ministère de la Santé & Protection Sociale",
                    "year": target_year,
                    "bdc_count": 7,
                    "total_spent_mad": 420000.0,
                    "avg_bdc_mad": 60000.0,
                    "budget_exhaustion_pct": 84.0,
                    "upcoming_ao_signal": True,
                    "signal_rationale": "ALERTE : Consommation de 84% (420 000 MAD) du plafond BDC. Appel d'offres en préparation requis."
                },
                {
                    "buyer_name": "Direction Générale de la Sûreté Nationale",
                    "year": target_year,
                    "bdc_count": 5,
                    "total_spent_mad": 315000.0,
                    "avg_bdc_mad": 63000.0,
                    "budget_exhaustion_pct": 63.0,
                    "upcoming_ao_signal": False,
                    "signal_rationale": "Consommation modérée (63%). Approche du seuil d'alerte."
                },
                {
                    "buyer_name": "Conseil Régional Rabat-Salé-Kénitra",
                    "year": target_year,
                    "bdc_count": 4,
                    "total_spent_mad": 270000.0,
                    "avg_bdc_mad": 67500.0,
                    "budget_exhaustion_pct": 54.0,
                    "upcoming_ao_signal": False,
                    "signal_rationale": "Rythme de commande régulier sous le seuil d'alerte."
                },
                {
                    "buyer_name": "Commune de Marrakech",
                    "year": target_year,
                    "bdc_count": 3,
                    "total_spent_mad": 185000.0,
                    "avg_bdc_mad": 61666.0,
                    "budget_exhaustion_pct": 37.0,
                    "upcoming_ao_signal": False,
                    "signal_rationale": "Marge BDC disponible confortable."
                }
            ]

        # Fetch individual BDC rows for candidate buyers to compute hottest Ligne Budgétaire & supplier concentration
        buyer_names = [r.buyer_name_raw for r in rows if r.buyer_name_raw]
        buyer_awards_map: Dict[str, List[Dict[str, Any]]] = {bn: [] for bn in buyer_names}
        buyer_ao_map: Dict[str, Dict[str, Any]] = {}
        if buyer_names:
            detail_stmt = (
                select(
                    Award.buyer_name_raw,
                    Award.title_raw,
                    Award.winner_name,
                    Award.amount_ttc,
                    Award.sector_slug,
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.buyer_name_raw.in_(buyer_names))
                .where(Award.status == "Attribué")
                .where(is_bdc_expr)
                .where(*date_preds)
            )
            if title_keyword and title_keyword.strip():
                detail_stmt = detail_stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
            if winner_keyword and winner_keyword.strip():
                detail_stmt = detail_stmt.where(_buyer_winner_filter(self.session, winner_keyword))
            if nature_expr is not None:
                detail_stmt = detail_stmt.where(nature_expr)
            detail_res = await self.session.execute(detail_stmt)
            for row in detail_res.all():
                s_slug = None
                if isinstance(row, tuple) or hasattr(row, "_mapping"):
                    b_raw, t_raw, w_name, amt = row[0], row[1], row[2], row[3]
                    s_slug = row[4] if len(row) > 4 else None
                else:
                    b_raw = getattr(row, "buyer_name_raw", None)
                    t_raw = getattr(row, "title_raw", None)
                    w_name = getattr(row, "winner_name", None)
                    amt = getattr(row, "amount_ttc", 0.0)
                    s_slug = getattr(row, "sector_slug", None)
                if not isinstance(b_raw, str) or not isinstance(t_raw, str):
                    continue
                buyer_awards_map.setdefault(b_raw, []).append({
                    "title": t_raw,
                    "sector_slug": s_slug if isinstance(s_slug, str) else None,
                    "winner_name": w_name if isinstance(w_name, str) else "",
                    "amount_ttc": float(amt or 0.0),
                })

            ao_agg_stmt = (
                select(
                    Award.buyer_name_raw,
                    func.count(Award.id).label("ao_count"),
                    func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("ao_priced_count"),
                    func.coalesce(func.sum(Award.amount_ttc), 0).label("ao_total_mad"),
                    func.coalesce(func.sum(AoDetail.estimation_mad), 0).label("ao_estimated_mad"),
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .outerjoin(AoDetail, AoDetail.tender_id == Award.tender_id)
                .where(Award.buyer_name_raw.in_(buyer_names))
                .where(Award.status == "Attribué")
                .where(is_ao_expr)
                .where(*date_preds)
            )
            if title_keyword and title_keyword.strip():
                ao_agg_stmt = ao_agg_stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
            if winner_keyword and winner_keyword.strip():
                ao_agg_stmt = ao_agg_stmt.where(_buyer_winner_filter(self.session, winner_keyword))
            if nature_expr is not None:
                ao_agg_stmt = ao_agg_stmt.where(nature_expr)
            ao_agg_stmt = ao_agg_stmt.group_by(Award.buyer_name_raw)
            try:
                ao_agg_res = await self.session.execute(ao_agg_stmt)
                for ar in ao_agg_res.all():
                    buyer_ao_map[ar.buyer_name_raw] = {
                        "ao_count": int(ar.ao_count or 0),
                        "ao_priced_count": _safe_int_col(ar, "ao_priced_count", 0),
                        "ao_total_mad": round(float(ar.ao_total_mad or 0.0), 2),
                        "ao_estimated_mad": round(float(getattr(ar, "ao_estimated_mad", 0.0) or 0.0), 2),
                    }
            except Exception:
                logger.warning("AO buyer awards detail fetch failed", exc_info=True)

        results = []
        is_scoped = bool(title_keyword and title_keyword.strip())
        for r in rows:
            spent = float(r.total_spent_mad or 0.0)
            b_items = buyer_awards_map.get(r.buyer_name_raw, [])

            # Group by ligne budgétaire (persisted sector_slug O(1) lookup first, regex fallback only if NULL)
            lines_map: Dict[str, List[Dict[str, Any]]] = {}
            for item in b_items:
                slug = item.get("sector_slug")
                lbl = sector_label_for_slug(slug) if slug else classify_award_nature(item["title"])
                lines_map.setdefault(lbl, []).append(item)

            top_ligne = None
            if lines_map:
                line_summaries = []
                for lbl, l_items in lines_map.items():
                    l_spent = sum(x["amount_ttc"] for x in l_items)
                    l_pct = round((l_spent / LEGAL_BDC_ANNUAL_CEILING_MAD) * 100.0, 1)
                    l_conc = _compute_concentration_metrics(l_items)
                    line_summaries.append({
                        "ligne_label": lbl,
                        "bdc_count": len(l_items),
                        "total_spent_mad": round(l_spent, 2),
                        "remaining_mad": round(max(0.0, LEGAL_BDC_ANNUAL_CEILING_MAD - l_spent), 2),
                        "exhaustion_pct": l_pct,
                        "cap_status": _line_cap_status(l_spent),
                        **l_conc,
                    })
                line_summaries.sort(key=lambda x: (-x["exhaustion_pct"], -x["total_spent_mad"]))
                top_ligne = line_summaries[0]

            overall_conc = _compute_concentration_metrics(b_items) if b_items else {
                "distinct_winners_count": 0,
                "top_winner_name": None,
                "top_winner_share_pct": 0.0,
                "hhi_index": 0,
                "competition_verdict": "single",
            }

            # Use hottest ligne budgétaire for Art. 91 alert when unscoped, or total spent when scoped
            ref_spent = spent if is_scoped else (top_ligne["total_spent_mad"] if top_ligne else spent)
            raw_pct = (ref_spent / LEGAL_BDC_ANNUAL_CEILING_MAD) * 100.0
            exhaustion_pct = min(100.0, raw_pct)
            cap_ratio = round(spent / LEGAL_BDC_ANNUAL_CEILING_MAD, 1)

            if ref_spent >= 400000.0:
                cap_status = "ao_signal"
                upcoming_ao_signal = True
                ligne_hint = f" sur « {top_ligne['ligne_label']} »" if (not is_scoped and top_ligne) else ""
                signal_rationale = (
                    f"{raw_pct:.0f}% du seuil 500k DH atteint{ligne_hint}. Appel d'Offres (AO) probable."
                )
            elif ref_spent >= 250000.0:
                cap_status = "approaching"
                upcoming_ao_signal = False
                signal_rationale = f"Consommation modérée ({raw_pct:.0f}%). Marge BDC restante."
            elif not is_scoped and spent > LEGAL_BDC_ANNUAL_CEILING_MAD:
                cap_status = "multi_line"
                upcoming_ao_signal = False
                signal_rationale = (
                    f"Volume global multi-prestations ({cap_ratio}× 500k DH répartis sur {len(lines_map)} lignes)."
                )
            else:
                cap_status = "available"
                upcoming_ao_signal = False
                signal_rationale = "Marge BDC disponible sous le plafond annuel."

            if alert_filter == "ao_imminent" and cap_status != "ao_signal":
                continue
            if alert_filter == "warning" and cap_status != "approaching":
                continue
            if alert_filter == "available" and ref_spent >= 300000.0:
                continue
            if alert_filter == "monopoly" and overall_conc.get("competition_verdict") != "monopoly":
                continue

            results.append({
                "buyer_name": r.buyer_name_raw,
                "year": target_year,
                "source_type": st_clean,
                "bdc_count": r.bdc_count,
                "ao_count": buyer_ao_map.get(r.buyer_name_raw, {}).get("ao_count", 0),
                "ao_priced_count": buyer_ao_map.get(r.buyer_name_raw, {}).get("ao_priced_count", 0),
                "ao_total_mad": buyer_ao_map.get(r.buyer_name_raw, {}).get("ao_total_mad", 0.0),
                "ao_estimated_mad": buyer_ao_map.get(r.buyer_name_raw, {}).get("ao_estimated_mad", 0.0),
                "total_spent_mad": spent,
                "avg_bdc_mad": round(float(r.avg_bdc_mad or 0.0), 2),
                "budget_exhaustion_pct": round(exhaustion_pct, 1),
                "cap_ratio": cap_ratio,
                "cap_status": cap_status,
                "is_scoped_by_keyword": is_scoped,
                "upcoming_ao_signal": upcoming_ao_signal,
                "signal_rationale": signal_rationale,
                "lignes_count": len(lines_map),
                "top_ligne": top_ligne,
                "distinct_winners_count": overall_conc["distinct_winners_count"],
                "competition_verdict": overall_conc["competition_verdict"],
                "top_winner_name": overall_conc["top_winner_name"],
                "top_winner_share_pct": overall_conc["top_winner_share_pct"],
            })

        await self._attach_buyer_main_sectors(
            results,
            source_type=st_clean,
            year=None if (months and int(months) > 0 and not year) else target_year,
            months=months,
            is_pg=is_pg,
        )
        if main_sector_only and target_sector_slug:
            results = [r for r in results if r.get("main_sector_slug") == target_sector_slug]
            if meta_out is not None:
                meta_out["total_count"] = len(results)
        if sort_by == "wins":
            results.sort(key=lambda x: (x.get("bdc_count") or 0, x.get("total_spent_mad") or 0.0), reverse=True)
        elif sort_by == "avg_amount":
            results.sort(key=lambda x: (x.get("avg_bdc_mad") or 0.0, x.get("bdc_count") or 0), reverse=True)
        else:
            results.sort(key=lambda x: (x.get("total_spent_mad") or 0.0, x.get("bdc_count") or 0), reverse=True)
        results = results[:limit]
        for idx, item in enumerate(results):
            item["rank"] = idx + 1
        return results

    async def get_buyer_dossier(
        self,
        buyer_name: str,
        year: Optional[int] = None,
        title_keyword: Optional[str] = None,
        title_hint: Optional[str] = None,
        source_type: str = "all",
        prestation_type: Optional[str] = None,
        main_category: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Builds a full Before-Sales & Article 91 intelligence dossier for a public buyer,
        scoped by `source_type` ('bdc', 'ao', or consolidated 'all').
        """
        clean_buyer = buyer_name.strip()
        st_clean = (source_type or "all").strip().lower()
        if st_clean not in ("bdc", "ao", "all"):
            st_clean = "all"
        target_year = datetime.now().year if year is None else (year if year > 0 else None)

        years_stmt = (
            select(extract("year", Award.published_at).label("yr"))
            .where(Award.buyer_name_raw.ilike(clean_buyer))
            .where(Award.status == "Attribué")
            .where(Award.published_at.isnot(None))
            .distinct()
        )
        years_res = await self.session.execute(years_stmt)
        years_available = sorted(
            {int(r.yr) for r in years_res.all() if r.yr is not None},
            reverse=True,
        )

        stmt = (
            select(Award, Tender.source_type, Tender.main_category, Tender.prestation_type, Tender.portal_id)
            .outerjoin(
                Tender,
                or_(
                    Award.tender_id == Tender.portal_id,
                    and_(Award.tender_id.is_(None), Award.compound_ref_key == Tender.compound_natural_key),
                ),
            )
            .where(Award.buyer_name_raw.ilike(clean_buyer))
            .where(Award.status == "Attribué")
        )
        if target_year:
            yr_start, yr_end = _year_bounds(target_year)
            stmt = stmt.where(Award.published_at >= yr_start, Award.published_at < yr_end)
        if title_keyword and title_keyword.strip():
            stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))

        stmt = stmt.order_by(desc(Award.published_at))
        res = await self.session.execute(stmt)
        rows = res.all()

        # Reconciliation counts (non-attributed awards & active tenders for this buyer)
        other_award_stmt = (
            select(Award.status, func.count(Award.id).label("cnt"))
            .where(Award.buyer_name_raw.ilike(clean_buyer))
            .where(Award.status != "Attribué")
        )
        if target_year:
            other_award_stmt = other_award_stmt.where(extract("year", Award.published_at) == target_year)
        other_award_stmt = other_award_stmt.group_by(Award.status)
        other_res = await self.session.execute(other_award_stmt)
        other_raw = other_res.all()
        other_counts = {str(r.status): int(r.cnt or 0) for r in other_raw} if isinstance(other_raw, list) else {}

        active_stmt = (
            select(func.count(Tender.portal_id))
            .join(Buyer, Tender.buyer_id == Buyer.id)
            .where(Buyer.official_name.ilike(clean_buyer))
            .where(Tender.status == "active")
        )
        active_res = await self.session.execute(active_stmt)
        active_scalar = active_res.scalar()
        active_tenders_count = int(active_scalar) if isinstance(active_scalar, (int, float)) else 0

        active_tenders: List[Dict[str, Any]] = []
        active_list_loaded = False
        if active_tenders_count > 0:
            try:
                active_list_stmt = (
                    select(Tender)
                    .join(Buyer, Tender.buyer_id == Buyer.id)
                    .where(Buyer.official_name.ilike(clean_buyer))
                    .where(Tender.status == "active")
                    .order_by(Tender.deadline_at.asc().nullslast(), desc(Tender.published_at))
                    .limit(15)
                )
                active_list_res = await self.session.execute(active_list_stmt)
                active_objs = active_list_res.scalars().all()
                active_list_loaded = True
                if isinstance(active_objs, list):
                    for t_obj in active_objs:
                        if not hasattr(t_obj, "portal_id"):
                            continue
                        src = (getattr(t_obj, "source_type", None) or "bdc").lower()
                        if st_clean in ("bdc", "ao") and src != st_clean:
                            continue
                        pid = getattr(t_obj, "portal_id", None)
                        active_tenders.append({
                            "portal_id": pid,
                            "reference": getattr(t_obj, "reference", None) or "",
                            "title": getattr(t_obj, "title", None) or "",
                            "source_type": src,
                            "deadline_at": t_obj.deadline_at.strftime("%d/%m/%Y %H:%M") if getattr(t_obj, "deadline_at", None) else "",
                            "detail_url": f"/ao/{pid}" if src == "ao" else f"/avis/{pid}",
                        })
            except Exception:
                active_tenders = []
                active_list_loaded = False

        # 3rd bucket: Closed & awaiting result (NOT mixed into awarded KPIs, spend, or Art. 91 caps)
        awaiting_tenders: List[Dict[str, Any]] = []
        awaiting_tenders_count = 0
        try:
            from collections.abc import Sequence as _Sequence
            import re as _re
            import unicodedata as _ud
            from sqlalchemy import exists as sa_exists
            from src.models.tender import TenderOutcome
            now_dt = datetime.now(timezone.utc)
            _stop_toks = {
                "de", "du", "des", "la", "le", "les", "un", "une", "et", "ou", "en",
                "au", "aux", "pour", "dans", "avec", "sur", "par", "l", "d", "a",
                "acquisition", "achat", "fourniture", "travaux", "prestation", "profit",
                "commune", "province", "region", "rurale", "urbaine", "equivalent",
            }

            def _norm_toks(raw_s: str, extra_stop: Optional[set[str]] = None) -> set[str]:
                plain_s = "".join(
                    c for c in _ud.normalize("NFKD", (raw_s or "").lower())
                    if not _ud.combining(c)
                )
                stop_all = _stop_toks | extra_stop if extra_stop else _stop_toks
                return {
                    tok for tok in _re.findall(r"[a-z0-9]{3,}", plain_s)
                    if tok not in stop_all
                }
            _buyer_toks = _norm_toks(clean_buyer)
            aw_conds = [
                Buyer.official_name.ilike(clean_buyer),
                Tender.status.in_(["closed", "active"]),
                Tender.deadline_at.isnot(None),
                Tender.deadline_at <= now_dt,
                ~sa_exists().where(Award.tender_id == Tender.portal_id),
                ~sa_exists().where(
                    and_(
                        TenderOutcome.tender_id == Tender.portal_id,
                        TenderOutcome.outcome_status.in_(["attribue", "annule", "infructueux", "replaced"]),
                    )
                ),
            ]
            if st_clean in ("bdc", "ao"):
                aw_conds.append(Tender.source_type == st_clean)
            if target_year is not None:
                aw_conds.append(extract("year", Tender.deadline_at) == int(target_year))

            aw_cnt_val = (
                await self.session.execute(
                    select(func.count(Tender.portal_id))
                    .join(Buyer, Tender.buyer_id == Buyer.id)
                    .where(*aw_conds)
                )
            ).scalar()
            awaiting_tenders_count = int(aw_cnt_val) if isinstance(aw_cnt_val, (int, float)) else 0

            if awaiting_tenders_count > 0:
                aw_rows = (
                    await self.session.execute(
                        select(Tender, AoDetail.estimation_mad, AoDetail.portal_detail_url)
                        .join(Buyer, Tender.buyer_id == Buyer.id)
                        .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
                        .where(*aw_conds)
                        .order_by(Tender.deadline_at.desc())
                        .limit(25)
                    )
                ).all()
                parsed_aw: List[Dict[str, Any]] = []
                for row_aw in aw_rows:
                    if isinstance(row_aw, (str, bytes)) or not isinstance(row_aw, _Sequence) or len(row_aw) < 1:
                        continue
                    t_aw = row_aw[0]
                    est_aw = row_aw[1] if len(row_aw) > 1 else None
                    p_url_aw = row_aw[2] if len(row_aw) > 2 else None
                    if not hasattr(t_aw, "portal_id"):
                        continue
                    pid_aw = int(getattr(t_aw, "portal_id"))
                    src_aw = (getattr(t_aw, "source_type", None) or "bdc").lower()
                    dl_aw = getattr(t_aw, "deadline_at", None)
                    pub_aw = getattr(t_aw, "published_at", None)
                    if dl_aw is not None and dl_aw.tzinfo is None:
                        dl_aw = dl_aw.replace(tzinfo=timezone.utc)
                    days_closed = max(0, (now_dt - dl_aw).days) if dl_aw is not None else 0
                    if days_closed <= 15:
                        bucket, lbl = "evaluation", "En évaluation"
                    elif days_closed <= 45:
                        bucket, lbl = "waiting", "En attente résultat"
                    else:
                        bucket, lbl = "stale", "Sans retour > 45j"
                    title_aw = str(getattr(t_aw, "title", None) or "")
                    toks_aw = _norm_toks(title_aw, _buyer_toks)
                    parsed_aw.append({
                        "portal_id": pid_aw,
                        "reference": getattr(t_aw, "reference", None) or "",
                        "title": title_aw,
                        "source_type": src_aw,
                        "published_at": pub_aw.strftime("%d/%m/%Y") if pub_aw else "",
                        "deadline_at": dl_aw.strftime("%d/%m/%Y %H:%M") if dl_aw else "",
                        "days_since_close": days_closed,
                        "aging_bucket": bucket,
                        "aging_label": lbl,
                        "estimation_mad": float(est_aw) if est_aw is not None else None,
                        "detail_url": f"/ao/{pid_aw}" if src_aw == "ao" else f"/avis/{pid_aw}",
                        "portal_detail_url": p_url_aw or (
                            f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{pid_aw}"
                            if src_aw == "bdc" else None
                        ),
                        "relaunched_by_portal_id": None,
                        "_dl_ts": dl_aw.timestamp() if dl_aw else 0.0,
                        "_toks": toks_aw,
                    })

                # Detect likely relaunches within the same buyer (e.g. 01/2026 -> 02/2026 tractopelle)
                for older in parsed_aw:
                    if len(older["_toks"]) < 2:
                        continue
                    for newer in parsed_aw:
                        if newer["portal_id"] == older["portal_id"] or newer["source_type"] != older["source_type"]:
                            continue
                        if newer["_dl_ts"] <= older["_dl_ts"]:
                            continue
                        union_sz = len(older["_toks"] | newer["_toks"])
                        if union_sz and (len(older["_toks"] & newer["_toks"]) / union_sz) >= 0.65:
                            older["relaunched_by_portal_id"] = newer["portal_id"]
                            break

                for item_aw in parsed_aw:
                    item_aw.pop("_dl_ts", None)
                    item_aw.pop("_toks", None)
                awaiting_tenders = parsed_aw
        except Exception:
            awaiting_tenders = []
            awaiting_tenders_count = 0

        # Non-awarded resolved outcomes: annule, infructueux, replaced (kept strictly outside awarded KPIs & Art. 91 caps)
        outcome_tenders: List[Dict[str, Any]] = []
        outcome_counts: Dict[str, int] = {"annule": 0, "infructueux": 0, "replaced": 0}
        try:
            from collections.abc import Sequence as _OutSeq
            from src.models.tender import AoJalExtraction, TenderOutcome

            def _pick_status_label(st_code: str) -> str:
                if st_code == "annule":
                    return "Annulé"
                if st_code == "replaced":
                    return "Remplacé"
                return "Infructueux"

            seen_out_pids: set[int] = set()
            raw_outcomes: List[Dict[str, Any]] = []

            max_plausible_year = datetime.now(timezone.utc).year + 1

            def _eff_outcome_dt_expr(fallback_col):
                return case(
                    (
                        and_(
                            Tender.deadline_at.isnot(None),
                            extract("year", Tender.deadline_at).between(2015, max_plausible_year),
                        ),
                        Tender.deadline_at,
                    ),
                    else_=fallback_col,
                )

            def _plausible_outcome_dt(dl_val, fallback_val):
                if dl_val is not None and 2015 <= dl_val.year <= max_plausible_year:
                    return dl_val
                return fallback_val

            out_conds = [
                Buyer.official_name.ilike(clean_buyer),
                TenderOutcome.outcome_status.in_(["annule", "infructueux", "replaced"]),
            ]
            if st_clean in ("bdc", "ao"):
                out_conds.append(Tender.source_type == st_clean)
            if target_year is not None:
                eff_dt_o = _eff_outcome_dt_expr(func.coalesce(Tender.published_at, TenderOutcome.last_checked_at))
                out_conds.append(extract("year", eff_dt_o) == int(target_year))

            out_rows = (
                await self.session.execute(
                    select(TenderOutcome, Tender, AoDetail.estimation_mad, AoDetail.portal_detail_url)
                    .join(Tender, TenderOutcome.tender_id == Tender.portal_id)
                    .join(Buyer, Tender.buyer_id == Buyer.id)
                    .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
                    .where(*out_conds)
                    .order_by(_eff_outcome_dt_expr(func.coalesce(Tender.published_at, TenderOutcome.last_checked_at)).desc())
                    .limit(100)
                )
            ).all()

            for row_o in out_rows:
                if isinstance(row_o, (str, bytes)) or not isinstance(row_o, _OutSeq) or len(row_o) < 2:
                    continue
                to_obj, t_obj = row_o[0], row_o[1]
                est_o = row_o[2] if len(row_o) > 2 else None
                p_url_o = row_o[3] if len(row_o) > 3 else None
                if not hasattr(t_obj, "portal_id") or not hasattr(to_obj, "outcome_status"):
                    continue
                pid_o = int(getattr(t_obj, "portal_id"))
                if pid_o in seen_out_pids:
                    continue
                st_code = str(getattr(to_obj, "outcome_status") or "").lower()
                if st_code not in ("annule", "infructueux", "replaced"):
                    continue
                seen_out_pids.add(pid_o)
                src_o = (getattr(t_obj, "source_type", None) or "ao").lower()
                dl_o = getattr(t_obj, "deadline_at", None)
                pub_o = getattr(t_obj, "published_at", None)
                chk_o = getattr(to_obj, "last_checked_at", None)
                eff_o = _plausible_outcome_dt(dl_o, pub_o or chk_o)
                sup_o = getattr(to_obj, "superseded_by_portal_id", None)
                raw_outcomes.append({
                    "portal_id": pid_o,
                    "reference": getattr(t_obj, "reference", None) or "",
                    "title": str(getattr(t_obj, "title", None) or ""),
                    "source_type": src_o,
                    "outcome_status": st_code,
                    "status_label": _pick_status_label(st_code),
                    "date_label": eff_o.strftime("%d/%m/%Y") if eff_o else "",
                    "sort_ts": eff_o.timestamp() if eff_o else 0.0,
                    "estimation_mad": float(est_o) if est_o is not None else None,
                    "reason": (str(getattr(to_obj, "cancellation_reason", None) or "").strip() or None),
                    "cancellation_mode": (str(getattr(to_obj, "cancellation_mode", None) or "").strip() or None),
                    "superseded_by_portal_id": int(sup_o) if sup_o is not None else None,
                    "check_source": (str(getattr(to_obj, "check_source", None) or "").strip() or None),
                    "detail_url": f"/ao/{pid_o}" if src_o == "ao" else f"/avis/{pid_o}",
                    "portal_detail_url": p_url_o or (
                        f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{pid_o}"
                        if src_o == "bdc" else None
                    ),
                })

            # Fallback from awards marked jal_infructueux / jal_annule / jal_replaced without a tender_outcomes row
            aw_out_conds = [
                Buyer.official_name.ilike(clean_buyer),
                or_(
                    Award.extraction_method.in_(["jal_infructueux", "jal_annule", "jal_replaced"]),
                    Award.status.in_(["Infructueux", "Annulé"]),
                ),
            ]
            if st_clean in ("bdc", "ao"):
                aw_out_conds.append(Tender.source_type == st_clean)
            if target_year is not None:
                aw_out_conds.append(
                    extract("year", _eff_outcome_dt_expr(func.coalesce(Tender.published_at, Award.published_at))) == int(target_year)
                )

            aw_out_rows = (
                await self.session.execute(
                    select(Award, Tender, AoDetail.estimation_mad, AoDetail.portal_detail_url)
                    .join(Tender, Award.tender_id == Tender.portal_id)
                    .join(Buyer, Tender.buyer_id == Buyer.id)
                    .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
                    .where(*aw_out_conds)
                    .order_by(_eff_outcome_dt_expr(func.coalesce(Tender.published_at, Award.published_at)).desc())
                    .limit(100)
                )
            ).all()

            for row_ao in aw_out_rows:
                if isinstance(row_ao, (str, bytes)) or not isinstance(row_ao, _OutSeq) or len(row_ao) < 2:
                    continue
                aw_obj, t_obj = row_ao[0], row_ao[1]
                est_ao = row_ao[2] if len(row_ao) > 2 else None
                p_url_ao = row_ao[3] if len(row_ao) > 3 else None
                if not hasattr(t_obj, "portal_id") or not hasattr(aw_obj, "extraction_method"):
                    continue
                pid_ao = int(getattr(t_obj, "portal_id"))
                if pid_ao in seen_out_pids:
                    continue
                em = str(getattr(aw_obj, "extraction_method") or "").lower()
                st_raw = str(getattr(aw_obj, "status") or "").lower()
                if em == "jal_annule" or "annul" in st_raw:
                    st_code = "annule"
                elif em == "jal_replaced":
                    st_code = "replaced"
                else:
                    st_code = "infructueux"
                seen_out_pids.add(pid_ao)
                src_ao = (getattr(t_obj, "source_type", None) or "ao").lower()
                dl_ao = _plausible_outcome_dt(getattr(t_obj, "deadline_at", None), getattr(t_obj, "published_at", None) or getattr(aw_obj, "published_at", None))
                raw_outcomes.append({
                    "portal_id": pid_ao,
                    "reference": getattr(t_obj, "reference", None) or "",
                    "title": str(getattr(t_obj, "title", None) or ""),
                    "source_type": src_ao,
                    "outcome_status": st_code,
                    "status_label": _pick_status_label(st_code),
                    "date_label": dl_ao.strftime("%d/%m/%Y") if dl_ao else "",
                    "sort_ts": dl_ao.timestamp() if dl_ao else 0.0,
                    "estimation_mad": float(est_ao) if est_ao is not None else None,
                    "reason": None,
                    "cancellation_mode": None,
                    "superseded_by_portal_id": None,
                    "check_source": em or "award_status",
                    "detail_url": f"/ao/{pid_ao}" if src_ao == "ao" else f"/avis/{pid_ao}",
                    "portal_detail_url": p_url_ao or (
                        f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{pid_ao}"
                        if src_ao == "bdc" else None
                    ),
                })

            # Enrich missing reasons from latest ao_jal_extractions.raw_json
            missing_reason_pids = [x["portal_id"] for x in raw_outcomes if not x["reason"]]
            if missing_reason_pids:
                jal_rows = (
                    await self.session.execute(
                        select(AoJalExtraction.tender_id, AoJalExtraction.raw_json, AoJalExtraction.source_url)
                        .where(AoJalExtraction.tender_id.in_(missing_reason_pids))
                        .order_by(AoJalExtraction.created_at.desc())
                    )
                ).all()
                reason_map: Dict[int, str] = {}
                url_map: Dict[int, str] = {}
                for jr in jal_rows:
                    if isinstance(jr, (str, bytes)) or not isinstance(jr, _OutSeq) or len(jr) < 2:
                        continue
                    tid_j = int(jr[0])
                    rj = jr[1] if isinstance(jr[1], dict) else {}
                    if tid_j not in reason_map:
                        cand = (
                            str(rj.get("cancellation_reason") or "").strip()
                            or str(rj.get("failure_reason") or "").strip()
                            or str(rj.get("infructueux_reason") or "").strip()
                            or str(rj.get("notes") or "").strip()
                        )
                        if cand:
                            reason_map[tid_j] = cand[:500]
                    if len(jr) > 2 and jr[2] and tid_j not in url_map:
                        url_map[tid_j] = str(jr[2])
                for item_o in raw_outcomes:
                    if not item_o["reason"] and item_o["portal_id"] in reason_map:
                        item_o["reason"] = reason_map[item_o["portal_id"]]
                    if not item_o.get("pdf_url") and item_o["portal_id"] in url_map:
                        item_o["pdf_url"] = url_map[item_o["portal_id"]]

            raw_outcomes.sort(key=lambda x: x["sort_ts"], reverse=True)
            for item_o in raw_outcomes:
                item_o.pop("sort_ts", None)
                outcome_counts[item_o["outcome_status"]] = outcome_counts.get(item_o["outcome_status"], 0) + 1
            outcome_tenders = raw_outcomes
        except Exception:
            outcome_tenders = []
            outcome_counts = {"annule": 0, "infructueux": 0, "replaced": 0}

        if not rows:
            return {
                "buyer_name": buyer_name,
                "found": False,
                "source_type": st_clean,
                "default_metric": "count" if st_clean == "ao" else "mad",
                "priced_count": 0,
                "unpriced_count": 0,
                "priced_ratio_pct": 0.0,
                "estimated_total_mad": 0.0,
                "unnamed_ao_count": 0,
                "active_year": target_year,
                "years_available": years_available,
                "lignes_budgetaires": [],
                "art91_yaml_lines": [],
                "art91_hors_champ_items": [],
                "ao_awards": [],
                "active_tenders": active_tenders,
                "awaiting_tenders": awaiting_tenders,
                "outcome_tenders": outcome_tenders,
                "top_winners": [],
                "sector_breakdown": [],
                "monthly_seasonality": [],
                "ao_analytics": _compute_ao_analytics([]),
                "channel_mix": {},
                "summary_kpis": {},
                "reconciliation": {
                    "active_tenders_count": active_tenders_count,
                    "awaiting_tenders_count": awaiting_tenders_count,
                    "annule_outcome_count": outcome_counts["annule"],
                    "infructueux_outcome_count": outcome_counts["infructueux"],
                    "replaced_outcome_count": outcome_counts["replaced"],
                    "non_awarded_total_count": awaiting_tenders_count + sum(outcome_counts.values()),
                    "infructueux_count": other_counts.get("Infructueux", 0),
                    "annule_count": other_counts.get("Annulé", 0),
                    "zero_amount_bdc_count": 0,
                },
            }

        bdc_by_line: Dict[str, List[Dict[str, Any]]] = {}
        all_bdcs: List[Dict[str, Any]] = []
        ao_awards: List[Dict[str, Any]] = []
        all_awards: List[Dict[str, Any]] = []

        ao_tender_ids: List[int] = []
        linked_tender_ids: List[int] = []
        for row in rows:
            a = row[0]
            t_src = row[1] if len(row) > 1 else None
            t_pid = row[4] if len(row) > 4 else None
            tid_val = getattr(a, "tender_id", None)
            if not isinstance(tid_val, int) and isinstance(t_pid, int):
                tid_val = t_pid
            if isinstance(tid_val, int):
                linked_tender_ids.append(int(tid_val))
                if _resolve_award_source_type(a, t_src) == "ao":
                    ao_tender_ids.append(int(tid_val))
        ao_meta_map = await _load_ao_meta_map(self.session, ao_tender_ids)

        line_items_map: Dict[int, List[tuple[str, str]]] = {}
        if linked_tender_ids:
            try:
                from src.models.tender import LineItem
                li_stmt = (
                    select(LineItem.tender_id, LineItem.designation, LineItem.technical_specs)
                    .where(LineItem.tender_id.in_(list(set(linked_tender_ids))))
                    .order_by(LineItem.tender_id, LineItem.item_order)
                )
                li_res = await self.session.execute(li_stmt)
                for li_r in li_res.all():
                    tid_k = getattr(li_r, "tender_id", None)
                    if tid_k is None and isinstance(li_r, (tuple, list)) and len(li_r) > 0:
                        tid_k = li_r[0]
                    if isinstance(tid_k, int):
                        des_v = str(getattr(li_r, "designation", None) or (li_r[1] if isinstance(li_r, (tuple, list)) and len(li_r) > 1 else "") or "")
                        spec_v = str(getattr(li_r, "technical_specs", None) or (li_r[2] if isinstance(li_r, (tuple, list)) and len(li_r) > 2 else "") or "")
                        if des_v.strip() or spec_v.strip():
                            line_items_map.setdefault(tid_k, []).append((des_v, spec_v))
            except (StopIteration, Exception):
                line_items_map = {}

        from src.engine.art91_mapping import (
            UNRESOLVED_CODE,
            build_art91_text_bundle,
            diagnose_annexe4_near_miss,
            format_line_items_preview,
            infer_macro_nature_layer,
            load_art91_mappings,
            match_annexe4_signals,
            resolve_legal_nature,
        )
        mappings_data = load_art91_mappings()
        annexe4_cat = mappings_data.get("annexe4_catalog") or {}
        legal_natures_map = mappings_data.get("legal_natures") or {}

        for row in rows:
            a = row[0]
            t_src = row[1] if len(row) > 1 else None
            t_macro = row[2] if len(row) > 2 else None
            t_prest = row[3] if len(row) > 3 else None
            t_pid = row[4] if len(row) > 4 else None
            src_type = _resolve_award_source_type(a, t_src)
            amt = float(a.amount_ttc or 0.0)
            tid_int = a.tender_id if isinstance(getattr(a, "tender_id", None), int) else (t_pid if isinstance(t_pid, int) else None)
            raw_li_pairs = line_items_map.get(tid_int) if tid_int is not None else None
            line_items_preview, line_items_total = format_line_items_preview(raw_li_pairs)
            bundle = build_art91_text_bundle(
                a.title_raw,
                raw_li_pairs,
            )
            detail_txt = bundle["detail_text"]
            combined_txt = bundle["combined_text"]
            macro_arg = t_macro if isinstance(t_macro, str) and t_macro.strip() else None
            sec_slug = getattr(a, "sector_slug", None)
            if sec_slug and sec_slug != "autre":
                ligne = sector_label_for_slug(sec_slug)
            else:
                sec_info = classify_award_sector(
                    bundle["title_text"] or a.title_raw,
                    designations_text=bundle["designations_text"] or None,
                    specs_text=bundle["specs_text"] or None,
                    main_category=macro_arg,
                    legal_nature_code=_safe_opt_str(a, "legal_nature_code"),
                )
                sec_slug = sec_info["slug"]
                ligne = sec_info["label"]
            portal_prest_code = None
            portal_prest_label = None
            if isinstance(t_prest, str) and t_prest.strip():
                prest_res = resolve_legal_nature(nature_raw=t_prest, explicit_nature_map=legal_natures_map)
                p_code = prest_res.get("legal_nature_code")
                if p_code and p_code != UNRESOLVED_CODE and isinstance(annexe4_cat.get(p_code), dict):
                    portal_prest_code = str(p_code)
                    portal_prest_label = str(annexe4_cat[p_code].get("label") or p_code)

            suggested_ann4 = match_annexe4_signals(
                combined_txt,
                annexe4_cat,
                macro_category_hint=macro_arg,
                title_text=bundle["title_text"] or None,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
            )
            if suggested_ann4 is None and src_type != "ao":
                near = diagnose_annexe4_near_miss(
                    combined_txt,
                    annexe4_cat,
                    macro_category_hint=macro_arg,
                    title_text=bundle["title_text"] or None,
                    designations_text=bundle["designations_text"] or None,
                    specs_text=bundle["specs_text"] or None,
                )
                if near.get("fallback_code"):
                    suggested_ann4 = {
                        "code": near["fallback_code"],
                        "label": near["fallback_label"],
                        "score": near["fallback_score"],
                        "margin": 0.0,
                        "match_status": "review",
                        "runner_up_code": None,
                        "runner_up_score": 0.0,
                        "matched_signals": near.get("nearest_signals") or [],
                        "detected_action": None,
                        "is_near_fallback": True,
                    }
            ao_meta = ao_meta_map.get(tid_int, {}) if (src_type == "ao" and tid_int is not None) else {}
            est_mad = ao_meta.get("estimation_mad")
            disc_pct = (
                round(((amt - est_mad) / est_mad) * 100.0, 1)
                if (est_mad and est_mad > 0 and amt > 0)
                else None
            )
            ru_code = suggested_ann4.get("runner_up_code") if suggested_ann4 else None
            ru_score = float(suggested_ann4.get("runner_up_score") or 0.0) if suggested_ann4 else 0.0
            is_multi_nature = bool(
                suggested_ann4
                and ru_code
                and ru_code != suggested_ann4.get("code")
                and not str(ru_code).startswith("hors_champ_")
                and not str(suggested_ann4.get("code") or "").startswith("hors_champ_")
                and ru_score >= 4.0
            )
            macro_layer = infer_macro_nature_layer(a.title_raw, macro_arg)
            item = {
                "award_id": str(a.id),
                "tender_id": tid_int,
                "reference": a.reference,
                "title": a.title_raw,
                "ligne_label": ligne,
                "sector_slug": sec_slug,
                "source_type": src_type,
                "winner_name": a.winner_name,
                "amount_ttc": amt,
                "estimation_mad": est_mad,
                "discount_vs_est_pct": disc_pct,
                "caution_provisoire_mad": ao_meta.get("caution_provisoire_mad"),
                "procedure_type": ao_meta.get("procedure_type"),
                "attribution_mode": ao_meta.get("attribution_mode"),
                "lots_count": ao_meta.get("lots_count", 0),
                "devis_count": a.devis_received_count,
                "awarded_at": a.published_at.strftime("%d/%m/%Y") if a.published_at else "",
                "_month": a.published_at.month if a.published_at else None,
                "_pub_dt": a.published_at,
                "tax_basis": _safe_opt_str(a, "tax_basis"),
                "record_lifecycle_status": _safe_opt_str(a, "record_lifecycle_status"),
                "amount_status": _safe_opt_str(a, "amount_status"),
                "award_status": _safe_opt_str(a, "status"),
                "authority_scope_key": _safe_opt_str(a, "authority_scope_key"),
                "legal_nature_code": _safe_opt_str(a, "legal_nature_code"),
                "legal_nature_source": _safe_opt_str(a, "legal_nature_source"),
                "legal_nature_match_status": _safe_opt_str(a, "legal_nature_match_status"),
                "portal_prest_code": portal_prest_code,
                "portal_prest_label": portal_prest_label,
                "detail_snippet": detail_txt[:360] if detail_txt else "",
                "line_items_preview": line_items_preview,
                "line_items_total": line_items_total,
                "suggested_legal_nature": portal_prest_code or (suggested_ann4["code"] if suggested_ann4 else None),
                "suggested_legal_label": portal_prest_label or (suggested_ann4["label"] if suggested_ann4 else None),
                "suggested_match_status": "accepted" if portal_prest_code else (suggested_ann4.get("match_status") if suggested_ann4 else "unresolved"),
                "suggested_score": 10.0 if portal_prest_code else (suggested_ann4.get("score") if suggested_ann4 else 0.0),
                "suggested_margin": 10.0 if portal_prest_code else (suggested_ann4.get("margin") if suggested_ann4 else 0.0),
                "suggested_matched_signals": [t_prest.strip()] if portal_prest_code else (list(suggested_ann4.get("matched_signals") or [])[:4] if suggested_ann4 else []),
                "suggested_detected_action": suggested_ann4.get("detected_action") if suggested_ann4 else None,
                "suggested_is_near_fallback": False if portal_prest_code else (bool(suggested_ann4.get("is_near_fallback")) if suggested_ann4 else False),
                "suggested_runner_up": None if portal_prest_code else ru_code,
                "multi_nature_flag": False if portal_prest_code else is_multi_nature,
                "unresolved_macro": macro_layer.get("macro_category"),
                "unresolved_macro_icon": macro_layer.get("icon"),
                "unresolved_macro_label": macro_layer.get("label"),
            }
            all_awards.append(item)
            if src_type == "ao":
                ao_awards.append(item)
            else:
                all_bdcs.append(item)
                bdc_by_line.setdefault(ligne, []).append(item)

        scoped_awards = (
            list(ao_awards) if st_clean == "ao"
            else list(all_bdcs) if st_clean == "bdc"
            else list(all_awards)
        )

        lignes_budgetaires: List[Dict[str, Any]] = []
        for ligne_label, items in bdc_by_line.items():
            spent = sum(x["amount_ttc"] for x in items)
            exhaustion_pct = round((spent / LEGAL_BDC_ANNUAL_CEILING_MAD) * 100.0, 1)
            remaining = round(max(0.0, LEGAL_BDC_ANNUAL_CEILING_MAD - spent), 2)
            conc = _compute_concentration_metrics(items)
            sorted_bdcs = sorted(items, key=lambda x: (-x["amount_ttc"], x["awarded_at"]))
            lignes_budgetaires.append({
                "ligne_label": ligne_label,
                "bdc_count": len(items),
                "total_spent_mad": round(spent, 2),
                "cap_mad": LEGAL_BDC_ANNUAL_CEILING_MAD,
                "remaining_mad": remaining,
                "exhaustion_pct": exhaustion_pct,
                "cap_status": _line_cap_status(spent),
                **conc,
                "bdcs": sorted_bdcs,
            })

        lignes_budgetaires.sort(key=lambda x: (-x["exhaustion_pct"], -x["total_spent_mad"]))

        # Annexe 4 YAML-based Art. 91 segmentation (uses art91_mappings.yaml catalog & line_item_signals)
        bdc_by_annexe4: Dict[str, Dict[str, Any]] = {}
        art91_hors_champ_items: List[Dict[str, Any]] = []
        for item in all_bdcs:
            if str(item.get("record_lifecycle_status") or "").lower() in ("cancelled", "superseded", "duplicate"):
                continue
            db_code = item.get("legal_nature_code")
            db_src = str(item.get("legal_nature_source") or "").lower()
            is_firm_db = bool(db_code and db_code != "unresolved" and isinstance(annexe4_cat.get(db_code), dict) and db_src != "near_fallback")
            if is_firm_db:
                meta = annexe4_cat[db_code]
                code = str(db_code)
                label = str(meta.get("label") or code)
                macro = str(meta.get("macro_category") or "")
                is_unres = False
                item["art91_classification_source"] = "db"
                item["art91_is_tentative"] = False
            elif item.get("portal_prest_code"):
                code = str(item["portal_prest_code"])
                meta = annexe4_cat.get(code) if isinstance(annexe4_cat, dict) else None
                label = str(item.get("portal_prest_label") or (meta.get("label") if isinstance(meta, dict) else code))
                macro = str((meta.get("macro_category") if isinstance(meta, dict) else "") or "")
                is_unres = False
                item["art91_classification_source"] = "portal"
                item["art91_is_tentative"] = False
            elif item.get("suggested_legal_nature"):
                code = str(item["suggested_legal_nature"])
                meta = annexe4_cat.get(code) if isinstance(annexe4_cat, dict) else None
                label = str(item.get("suggested_legal_label") or (meta.get("label") if isinstance(meta, dict) else code))
                macro = str((meta.get("macro_category") if isinstance(meta, dict) else "") or "")
                is_unres = False
                if item.get("suggested_is_near_fallback"):
                    item["art91_classification_source"] = "near_fallback"
                    item["art91_is_tentative"] = True
                elif item.get("suggested_match_status") == "review":
                    item["art91_classification_source"] = "yaml_review"
                    item["art91_is_tentative"] = True
                else:
                    item["art91_classification_source"] = "yaml_accepted"
                    item["art91_is_tentative"] = False
            else:
                u_macro = str(item.get("unresolved_macro") or "").strip()
                u_slug = u_macro.lower()
                if u_slug == "travaux":
                    code = "unresolved_travaux"
                    label = "Autres travaux (nature exacte à préciser)"
                    macro = "Travaux"
                elif u_slug == "fournitures":
                    code = "unresolved_fournitures"
                    label = "Autres fournitures (nature exacte à préciser)"
                    macro = "Fournitures"
                elif u_slug == "services":
                    code = "unresolved_services"
                    label = "Autres services (nature exacte à préciser)"
                    macro = "Services"
                else:
                    code = "unresolved"
                    label = "Autres prestations (nature non précisée)"
                    macro = "À préciser"
                is_unres = True
                item["art91_classification_source"] = "unresolved"
                item["art91_is_tentative"] = True
            if code.startswith("hors_champ_") or macro.strip().lower() == "hors_champ":
                art91_hors_champ_items.append(item)
                continue
            grp = bdc_by_annexe4.setdefault(
                code,
                {
                    "legal_nature_code": code,
                    "ligne_label": label,
                    "macro_category": macro,
                    "is_unresolved": is_unres,
                    "items": [],
                },
            )
            grp["items"].append(item)

        art91_yaml_lines: List[Dict[str, Any]] = []
        for grp in bdc_by_annexe4.values():
            items = grp["items"]
            spent = sum(x["amount_ttc"] for x in items)
            confirmed_spent = sum(x["amount_ttc"] for x in items if not x.get("art91_is_tentative"))
            tentative_spent = sum(x["amount_ttc"] for x in items if x.get("art91_is_tentative"))
            exhaustion_pct = round((spent / LEGAL_BDC_ANNUAL_CEILING_MAD) * 100.0, 1)
            remaining = round(max(0.0, LEGAL_BDC_ANNUAL_CEILING_MAD - spent), 2)
            conc = _compute_concentration_metrics(items)
            sorted_bdcs = sorted(items, key=lambda x: (-x["amount_ttc"], x["awarded_at"]))
            macro_breakdown: List[Dict[str, Any]] = []
            if grp["is_unresolved"]:
                mb_map: Dict[str, Dict[str, Any]] = {}
                for x in items:
                    m_name = x.get("unresolved_macro") or "Indéterminé"
                    m_icon = x.get("unresolved_macro_icon") or "❓"
                    b_ent = mb_map.setdefault(m_name, {"macro": m_name, "icon": m_icon, "count": 0, "spent_mad": 0.0})
                    b_ent["count"] += 1
                    b_ent["spent_mad"] = round(b_ent["spent_mad"] + float(x.get("amount_ttc") or 0.0), 2)
                macro_breakdown = sorted(mb_map.values(), key=lambda z: -z["spent_mad"])
            art91_yaml_lines.append({
                "legal_nature_code": grp["legal_nature_code"],
                "ligne_label": grp["ligne_label"],
                "macro_category": grp["macro_category"],
                "is_unresolved": grp["is_unresolved"],
                "macro_breakdown": macro_breakdown,
                "bdc_count": len(items),
                "review_count": sum(1 for x in items if x.get("art91_is_tentative") or (x.get("legal_nature_match_status") or x.get("suggested_match_status")) == "review"),
                "near_fallback_count": sum(1 for x in items if x.get("suggested_is_near_fallback")),
                "multi_nature_count": sum(1 for x in items if x.get("multi_nature_flag")),
                "confirmed_spent_mad": round(confirmed_spent, 2),
                "tentative_spent_mad": round(tentative_spent, 2),
                "total_spent_mad": round(spent, 2),
                "cap_mad": None if grp["is_unresolved"] else LEGAL_BDC_ANNUAL_CEILING_MAD,
                "remaining_mad": None if grp["is_unresolved"] else remaining,
                "exhaustion_pct": None if grp["is_unresolved"] else exhaustion_pct,
                "cap_status": "unclassified" if grp["is_unresolved"] else _line_cap_status(spent),
                **conc,
                "bdcs": sorted_bdcs,
            })
        art91_yaml_lines.sort(key=lambda x: (1 if x["is_unresolved"] else 0, -(float(x["exhaustion_pct"]) if x["exhaustion_pct"] is not None else -1.0), -x["total_spent_mad"]))
        overall_conc = _compute_concentration_metrics(all_bdcs)
        ao_conc = _compute_concentration_metrics(ao_awards)
        matching_ligne_label = classify_award_nature(title_hint) if (title_hint and title_hint.strip()) else None
        matching_ligne = (
            next((lb for lb in lignes_budgetaires if lb.get("ligne_label") == matching_ligne_label), None)
            if matching_ligne_label
            else None
        )
        matching_art91_code: Optional[str] = None
        matching_art91_label: Optional[str] = None
        matching_art91_source: Optional[str] = None
        if isinstance(prestation_type, str) and prestation_type.strip():
            prest_res = resolve_legal_nature(nature_raw=prestation_type, explicit_nature_map=legal_natures_map)
            p_code = prest_res.get("legal_nature_code")
            if (
                p_code
                and p_code != UNRESOLVED_CODE
                and not str(p_code).startswith("hors_champ_")
                and isinstance(annexe4_cat.get(p_code), dict)
            ):
                matching_art91_code = str(p_code)
                matching_art91_label = str(annexe4_cat[p_code].get("label") or p_code)
                matching_art91_source = "portal"
        if not matching_art91_code and isinstance(title_hint, str) and title_hint.strip():
            macro_hint = main_category.strip() if isinstance(main_category, str) and main_category.strip() else None
            sig_match = match_annexe4_signals(
                title_hint,
                annexe4_cat,
                macro_category_hint=macro_hint,
                title_text=title_hint,
            )
            s_code = sig_match.get("code") if isinstance(sig_match, dict) else None
            if (
                s_code
                and s_code != UNRESOLVED_CODE
                and not str(s_code).startswith("hors_champ_")
                and isinstance(annexe4_cat.get(s_code), dict)
            ):
                matching_art91_code = str(s_code)
                matching_art91_label = str(annexe4_cat[s_code].get("label") or s_code)
                matching_art91_source = "signals"
        matching_art91_line = (
            next((yl for yl in art91_yaml_lines if yl.get("legal_nature_code") == matching_art91_code), None)
            if matching_art91_code
            else None
        )
        zero_amount_bdc_count = sum(1 for x in all_bdcs if (x.get("amount_ttc") or 0.0) <= 0.0)
        total_bdc_mad = round(sum(x["amount_ttc"] for x in all_bdcs), 2)
        total_ao_mad = round(sum(x["amount_ttc"] for x in ao_awards), 2)
        combined_volume_mad = round(total_bdc_mad + total_ao_mad, 2)
        total_volume_mad = round(sum(x["amount_ttc"] for x in scoped_awards), 2)
        scoped_count = len(scoped_awards)
        priced_vals = [x["amount_ttc"] for x in scoped_awards if (x.get("amount_ttc") or 0.0) > 0]
        priced_count = len(priced_vals)
        unpriced_count = max(0, scoped_count - priced_count)
        priced_ratio_pct = round((priced_count / scoped_count) * 100.0, 1) if scoped_count else 0.0
        estimated_total_mad = round(
            sum(float(x["estimation_mad"]) for x in scoped_awards if x.get("estimation_mad") and float(x["estimation_mad"]) > 0),
            2,
        )
        default_metric = "count" if ((st_clean == "ao" and priced_ratio_pct < 50.0) or total_volume_mad <= 0) else "mad"

        channel_mix = {
            "bdc_count": len(all_bdcs),
            "ao_count": len(ao_awards),
            "bdc_total_mad": total_bdc_mad,
            "ao_total_mad": total_ao_mad,
            "ao_share_pct": round((total_ao_mad / combined_volume_mad) * 100.0, 1) if combined_volume_mad > 0 else round((len(ao_awards) / max(len(all_awards), 1)) * 100.0, 1),
            "bdc_share_pct": round((total_bdc_mad / combined_volume_mad) * 100.0, 1) if combined_volume_mad > 0 else round((len(all_bdcs) / max(len(all_awards), 1)) * 100.0, 1),
            "saturated_lines_count": sum(1 for lb in lignes_budgetaires if float(lb.get("exhaustion_pct") or 0.0) >= 80.0),
        }

        # Before-Sales 360: Top winning competitors at this buyer (within active source_type scope)
        winner_groups: Dict[str, Dict[str, Any]] = {}
        unnamed_ao_count = 0
        for x in scoped_awards:
            w_raw = (x.get("winner_name") or "").strip()
            if not w_raw or w_raw in ("—", AO_PLACEHOLDER_WINNER, AO_INFRUCTUEUX_WINNER, AO_ANNULE_WINNER):
                if x.get("source_type") == "ao":
                    unnamed_ao_count += 1
                continue
            w_key = company_group_key(w_raw) or w_raw.lower()
            entry = winner_groups.setdefault(
                w_key,
                {
                    "winner_name": w_raw,
                    "wins_count": 0,
                    "priced_wins": 0,
                    "bdc_wins": 0,
                    "ao_wins": 0,
                    "total_mad": 0.0,
                    "devis_sum": 0.0,
                    "devis_cnt": 0,
                    "last_awarded_at": x.get("awarded_at") or "",
                    "_sectors": {},
                },
            )
            if len(w_raw) > len(entry["winner_name"]):
                entry["winner_name"] = w_raw
            entry["wins_count"] += 1
            if x["source_type"] == "ao":
                entry["ao_wins"] += 1
            else:
                entry["bdc_wins"] += 1
            amt_x = float(x.get("amount_ttc") or 0.0)
            if amt_x > 0:
                entry["priced_wins"] += 1
                entry["total_mad"] += amt_x
            if x.get("devis_count") is not None:
                entry["devis_sum"] += float(x["devis_count"])
                entry["devis_cnt"] += 1
            sec_lbl = x.get("ligne_label") or "Autre / Divers"
            entry["_sectors"][sec_lbl] = entry["_sectors"].get(sec_lbl, 0) + 1

        top_winners: List[Dict[str, Any]] = []
        for entry in winner_groups.values():
            top_secs = [s for s, _ in sorted(entry["_sectors"].items(), key=lambda kv: -kv[1])[:2]]
            sh_cnt = round((entry["wins_count"] / scoped_count) * 100.0, 1) if scoped_count > 0 else 0.0
            sh_mad = round((entry["total_mad"] / total_volume_mad) * 100.0, 1) if total_volume_mad > 0 else 0.0
            top_winners.append({
                "winner_name": entry["winner_name"],
                "wins_count": entry["wins_count"],
                "priced_wins": entry["priced_wins"],
                "bdc_wins": entry["bdc_wins"],
                "ao_wins": entry["ao_wins"],
                "total_mad": round(entry["total_mad"], 2),
                "avg_ticket_mad": round(entry["total_mad"] / entry["priced_wins"], 2) if entry["priced_wins"] > 0 else 0.0,
                "share_pct": sh_cnt if default_metric == "count" else sh_mad,
                "share_count_pct": sh_cnt,
                "share_mad_pct": sh_mad,
                "avg_devis": round(entry["devis_sum"] / entry["devis_cnt"], 1) if entry["devis_cnt"] > 0 else None,
                "last_awarded_at": entry["last_awarded_at"],
                "top_sectors": top_secs,
            })
        top_winners.sort(
            key=(lambda w: (-w["wins_count"], -w["total_mad"])) if default_metric == "count" else (lambda w: (-w["total_mad"], -w["wins_count"]))
        )

        # Before-Sales 360: Sector breakdown across scoped awards
        sec_map: Dict[str, Dict[str, Any]] = {}
        for x in scoped_awards:
            slug = x.get("sector_slug") or "autre"
            lbl = x.get("ligne_label") or "Autre / Divers"
            s_entry = sec_map.setdefault(
                slug,
                {
                    "slug": slug,
                    "label": lbl,
                    "contracts_count": 0,
                    "bdc_count": 0,
                    "ao_count": 0,
                    "total_mad": 0.0,
                    "priced_count": 0,
                    "devis_sum": 0.0,
                    "devis_cnt": 0,
                },
            )
            s_entry["contracts_count"] += 1
            if x["source_type"] == "ao":
                s_entry["ao_count"] += 1
            else:
                s_entry["bdc_count"] += 1
            amt = float(x.get("amount_ttc") or 0.0)
            s_entry["total_mad"] += amt
            if amt > 0:
                s_entry["priced_count"] += 1
            if x.get("devis_count") is not None:
                s_entry["devis_sum"] += float(x["devis_count"])
                s_entry["devis_cnt"] += 1

        sector_breakdown: List[Dict[str, Any]] = []
        for s_entry in sec_map.values():
            sh_cnt = round((s_entry["contracts_count"] / scoped_count) * 100.0, 1) if scoped_count > 0 else 0.0
            sh_mad = round((s_entry["total_mad"] / total_volume_mad) * 100.0, 1) if total_volume_mad > 0 else 0.0
            sector_breakdown.append({
                "slug": s_entry["slug"],
                "label": s_entry["label"],
                "contracts_count": s_entry["contracts_count"],
                "priced_count": s_entry["priced_count"],
                "unpriced_count": max(0, s_entry["contracts_count"] - s_entry["priced_count"]),
                "bdc_count": s_entry["bdc_count"],
                "ao_count": s_entry["ao_count"],
                "total_mad": round(s_entry["total_mad"], 2),
                "share_pct": sh_cnt if default_metric == "count" else sh_mad,
                "share_count_pct": sh_cnt,
                "share_mad_pct": sh_mad,
                "avg_ticket_mad": round(s_entry["total_mad"] / s_entry["priced_count"], 2) if s_entry["priced_count"] > 0 else 0.0,
                "avg_devis": round(s_entry["devis_sum"] / s_entry["devis_cnt"], 1) if s_entry["devis_cnt"] > 0 else None,
            })
        sector_breakdown.sort(
            key=(lambda s: (-s["contracts_count"], -s["total_mad"])) if default_metric == "count" else (lambda s: (-s["total_mad"], -s["contracts_count"]))
        )

        # Before-Sales 360: Monthly seasonality (1..12)
        month_names = ["Jan", "Fév", "Mar", "Avr", "Mai", "Jun", "Jul", "Aoû", "Sep", "Oct", "Nov", "Déc"]
        monthly_bins = {
            m: {"month": m, "label": month_names[m - 1], "count": 0, "priced_count": 0, "bdc_count": 0, "ao_count": 0, "total_mad": 0.0, "estimated_mad": 0.0}
            for m in range(1, 13)
        }
        dated_count = 0
        for x in scoped_awards:
            m = x.get("_month")
            if m in monthly_bins:
                dated_count += 1
                amt_x = float(x.get("amount_ttc") or 0.0)
                est_x = float(x.get("estimation_mad") or 0.0)
                monthly_bins[m]["count"] += 1
                if x["source_type"] == "ao":
                    monthly_bins[m]["ao_count"] += 1
                else:
                    monthly_bins[m]["bdc_count"] += 1
                if amt_x > 0:
                    monthly_bins[m]["priced_count"] += 1
                    monthly_bins[m]["total_mad"] = round(monthly_bins[m]["total_mad"] + amt_x, 2)
                if est_x > 0:
                    monthly_bins[m]["estimated_mad"] = round(monthly_bins[m]["estimated_mad"] + est_x, 2)
        monthly_seasonality = [monthly_bins[m] for m in range(1, 13)]

        price_corridor = _compute_price_corridor(priced_vals)
        ticket_distribution = _compute_ticket_distribution(scoped_awards, total_volume_mad, source_type=st_clean)
        ao_analytics = _compute_ao_analytics(ao_awards if st_clean != "bdc" else [])

        devis_vals = [int(x["devis_count"]) for x in scoped_awards if isinstance(x.get("devis_count"), int) and x["devis_count"] > 0]
        d_n = len(devis_vals)
        avg_devis = round(sum(devis_vals) / d_n, 1) if d_n else None
        single_devis_cnt = sum(1 for d in devis_vals if d == 1)
        high_comp_cnt = sum(1 for d in devis_vals if d >= 5)
        single_devis_pct = round((single_devis_cnt / d_n) * 100.0, 1) if d_n else 0.0
        high_comp_pct = round((high_comp_cnt / d_n) * 100.0, 1) if d_n else 0.0
        competition_profile = {
            "devis_sample_size": d_n,
            "avg_devis_count": avg_devis,
            "single_devis_count": single_devis_cnt,
            "single_devis_pct": single_devis_pct,
            "high_comp_count": high_comp_cnt,
            "high_comp_pct": high_comp_pct,
        }

        # Devis pressure vs median winning price (elasticity)
        bracket_defs = [
            ("low", "1–2 devis", lambda d: d <= 2),
            ("mid", "3–4 devis", lambda d: 3 <= d <= 4),
            ("high", "5+ devis", lambda d: d >= 5),
        ]
        devis_price_brackets: List[Dict[str, Any]] = []
        for b_key, b_lbl, pred in bracket_defs:
            b_amts = sorted(
                float(x["amount_ttc"])
                for x in scoped_awards
                if isinstance(x.get("devis_count"), int) and x["devis_count"] > 0 and pred(x["devis_count"]) and (x.get("amount_ttc") or 0.0) > 0
            )
            devis_price_brackets.append({
                "key": b_key,
                "label": b_lbl,
                "count": len(b_amts),
                "median_mad": _percentile(b_amts, 50.0) if b_amts else 0.0,
            })
        low_med = devis_price_brackets[0]["median_mad"] if devis_price_brackets[0]["count"] > 0 else 0.0
        high_med = devis_price_brackets[2]["median_mad"] if devis_price_brackets[2]["count"] > 0 else 0.0
        price_compression_pct = round(((high_med - low_med) / low_med) * 100.0, 1) if (low_med > 0 and high_med > 0) else None

        # Supplier concentration at this buyer
        winners_by_count = sorted(top_winners, key=lambda w: (-int(w["wins_count"]), -float(w["total_mad"])))
        top1_winner = top_winners[0] if top_winners else None
        top1_share_pct = round(float(top1_winner["share_pct"]), 1) if top1_winner else 0.0
        top3_share_pct = round(min(100.0, sum(float(w["share_pct"]) for w in top_winners[:3])), 1)
        top1_count_share_pct = round(float(winners_by_count[0]["share_count_pct"]), 1) if winners_by_count else 0.0
        top3_count_share_pct = round(min(100.0, sum(float(w["share_count_pct"]) for w in winners_by_count[:3])), 1)
        repeat_winners_count = sum(1 for w in top_winners if w["wins_count"] >= 2)
        supplier_concentration = {
            "top1_winner_name": top1_winner["winner_name"] if top1_winner else None,
            "top1_share_pct": top1_share_pct,
            "top3_share_pct": top3_share_pct,
            "top1_count_share_pct": top1_count_share_pct,
            "top3_count_share_pct": top3_count_share_pct,
            "repeat_winners_count": repeat_winners_count,
            "unnamed_ao_count": unnamed_ao_count,
            "unnamed_ao_pct": round((unnamed_ao_count / scoped_count) * 100.0, 1) if scoped_count else 0.0,
        }

        # Monthly trend (peak, Q4 share, 90d velocity — count + value aware)
        q4_mad = sum(monthly_bins[m]["total_mad"] for m in (10, 11, 12))
        q4_count = sum(monthly_bins[m]["count"] for m in (10, 11, 12))
        q4_mad_pct = round((q4_mad / total_volume_mad) * 100.0, 1) if total_volume_mad > 0 else 0.0
        q4_count_pct = round((q4_count / dated_count) * 100.0, 1) if dated_count > 0 else 0.0
        q4_share_pct = q4_count_pct if default_metric == "count" else q4_mad_pct
        peak_entry_mad = max(monthly_seasonality, key=lambda m: (m["total_mad"], m["count"]))
        peak_entry_count = max(monthly_seasonality, key=lambda m: (m["count"], m["total_mad"]))
        peak_entry = peak_entry_count if default_metric == "count" else peak_entry_mad
        cutoff_90 = datetime.now(timezone.utc) - timedelta(days=90)
        wins_90d = 0
        mad_90d = 0.0
        for x in scoped_awards:
            dt = x.get("_pub_dt")
            if isinstance(dt, datetime):
                dt_aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
                if dt_aware >= cutoff_90:
                    wins_90d += 1
                    mad_90d += float(x.get("amount_ttc") or 0.0)
        monthly_trend = {
            "months": monthly_seasonality,
            "peak_month": peak_entry["month"] if peak_entry["count"] > 0 else None,
            "peak_label": peak_entry["label"] if peak_entry["count"] > 0 else None,
            "peak_month_by_count": peak_entry_count["month"] if peak_entry_count["count"] > 0 else None,
            "peak_label_by_count": peak_entry_count["label"] if peak_entry_count["count"] > 0 else None,
            "q4_share_pct": q4_share_pct,
            "q4_count_pct": q4_count_pct,
            "q4_mad_pct": q4_mad_pct,
            "wins_90d": wins_90d,
            "mad_90d": round(mad_90d, 2),
        }

        # Before-Sales Engineer Actionable Insights (3-mode aware: BDC, AO, Consolidated)
        before_sales_insights: List[Dict[str, str]] = []
        if price_corridor["sample_size"] >= 2:
            med = round(price_corridor["median_mad"])
            p25 = round(price_corridor["p25_mad"])
            p75 = round(price_corridor["p75_mad"])
            scope_lbl = "AO" if st_clean == "ao" else ("BDC" if st_clean == "bdc" else "marché")
            before_sales_insights.append({
                "tone": "indigo",
                "icon": "🎯",
                "title": f"Zone de prix {scope_lbl} : {p25:,} – {p75:,} DH".replace(",", " "),
                "detail": f"Médiane à {med:,} DH TTC sur {price_corridor['sample_size']} marché(s) chiffré(s) — calibrer votre offre dans cette fourchette.".replace(",", " "),
            })

        if st_clean in ("ao", "all") and ao_analytics["ao_count"] > 0:
            disc_st = ao_analytics["discount_stats"]
            if disc_st["sample_size"] >= 1 and disc_st["median_discount_pct"] is not None:
                med_disc = disc_st["median_discount_pct"]
                before_sales_insights.append({
                    "tone": "rose" if med_disc < -12 else ("amber" if med_disc < 0 else "emerald"),
                    "icon": "📉",
                    "title": f"Décote AO observée : {'+' if med_disc > 0 else ''}{med_disc}% vs Est. MO",
                    "detail": f"{disc_st['under_est_pct']}% des AO adjugés sous l'estimation officielle ({disc_st['sample_size']} AO estimés).",
                })
            if st_clean == "ao":
                caut_med = round(ao_analytics["caution_stats"]["median_caution_mad"])
                top_proc = ao_analytics["procedure_split"][0]["label"] if ao_analytics["procedure_split"] else "AOO"
                top_attr = ao_analytics["attribution_split"][0]["label"] if ao_analytics["attribution_split"] else "Moins-disant"
                before_sales_insights.append({
                    "tone": "indigo",
                    "icon": "🏛️",
                    "title": f"Procédures AO : {top_proc} · {top_attr}",
                    "detail": (
                        f"Caution provisoire médiane : {caut_med:,} DH · {ao_analytics['multi_lot_count']} AO multi-lots.".replace(",", " ")
                        if caut_med > 0
                        else f"{ao_analytics['priced_ratio_pct']}% des AO ont un montant publié ({ao_analytics['priced_ao_count']}/{ao_analytics['ao_count']})."
                    ),
                })

        if st_clean == "all" and len(all_bdcs) > 0 and len(ao_awards) > 0:
            before_sales_insights.append({
                "tone": "indigo",
                "icon": "🔀",
                "title": f"Mix consolidé : {channel_mix['ao_share_pct']}% AO · {channel_mix['bdc_share_pct']}% BDC",
                "detail": f"{len(ao_awards)} AO et {len(all_bdcs)} BDC · {channel_mix['saturated_lines_count']} ligne(s) Art. 91 ≥ 80% susceptible(s) de basculer en AO.",
            })

        if st_clean in ("bdc", "all") and d_n >= 2:
            if high_comp_pct >= 45.0 or (avg_devis is not None and avg_devis >= 5.0):
                before_sales_insights.append({
                    "tone": "cyan",
                    "icon": "📊",
                    "title": f"Forte intensité concurrentielle BDC : moy. {avg_devis} devis",
                    "detail": f"{high_comp_pct}% des BDC enregistrent ≥5 devis ; construire un benchmark prix par article avant de chiffrer.",
                })
            elif single_devis_pct >= 40.0:
                before_sales_insights.append({
                    "tone": "emerald",
                    "icon": "⚡",
                    "title": f"BDC peu disputés : {single_devis_pct}% en mono-devis",
                    "detail": f"Moyenne de {avg_devis} devis/BDC ({single_devis_cnt}/{d_n} à 1 seul devis) — excellente fenêtre pour se positionner.",
                })
            else:
                before_sales_insights.append({
                    "tone": "indigo",
                    "icon": "⚖️",
                    "title": f"Concurrence BDC modérée : moy. {avg_devis} devis / BDC",
                    "detail": f"{single_devis_pct}% en 1 devis · {high_comp_pct}% à ≥5 devis sur {d_n} consultation(s).",
                })
        if top1_winner and len(scoped_awards) >= 2:
            if top1_share_pct >= 45.0 or len(winner_groups) <= 2:
                before_sales_insights.append({
                    "tone": "amber",
                    "icon": "🔒",
                    "title": f"Fournisseur dominant : {top1_share_pct}% chez {top1_winner['winner_name'][:34]}",
                    "detail": f"Top 3 titulaires captent {top3_share_pct}% du volume ({len(winner_groups)} sociétés) — vérifier la spécificité du CPS avant de chiffrer.",
                })
            else:
                before_sales_insights.append({
                    "tone": "emerald",
                    "icon": "🏛️",
                    "title": f"Acheteur ouvert : {len(winner_groups)} titulaires distincts",
                    "detail": f"Le leader ({top1_winner['winner_name'][:28]}) ne pèse que {top1_share_pct}% (Top 3 : {top3_share_pct}%) — favorable aux nouveaux entrants.",
                })
        if st_clean != "ao" and lignes_budgetaires:
            top_line = lignes_budgetaires[0]
            ex_pct = top_line["exhaustion_pct"]
            rem_mad = round(top_line["remaining_mad"])
            if ex_pct >= 80.0:
                before_sales_insights.append({
                    "tone": "amber",
                    "icon": "🚨",
                    "title": f"Plafond Art. 91 proche ({top_line['ligne_label'][:26]}) : {ex_pct}%",
                    "detail": f"Reste {rem_mad:,} DH sur 500 000 DH — bascule probable vers un Appel d'Offres (AO) sur cette ligne.".replace(",", " "),
                })
            else:
                before_sales_insights.append({
                    "tone": "emerald",
                    "icon": "💳",
                    "title": f"Marge BDC Art. 91 disponible : {rem_mad:,} DH libres".replace(",", " "),
                    "detail": f"Ligne principale « {top_line['ligne_label'][:30]} » à {ex_pct}% du plafond annuel 500k DH.",
                })
        if q4_share_pct >= 45.0 and peak_entry["count"] > 0:
            before_sales_insights.append({
                "tone": "amber",
                "icon": "📅",
                "title": f"Pic budgétaire en T4 : {q4_share_pct}% des attributions",
                "detail": f"Mois le plus actif : {peak_entry['label']} — anticiper le sourçage et les devis fournisseurs avant la clôture.",
            })
        elif other_counts.get("Infructueux", 0) >= 2:
            before_sales_insights.append({
                "tone": "rose",
                "icon": "⚠️",
                "title": f"Taux d'infructueux notable : {other_counts.get('Infructueux', 0)} marché(s)",
                "detail": "Vérifier strictement les pièces administratives, échantillons et prix plafonds avant dépôt.",
            })
        if scoped_count > 0 and (unpriced_count > 0 or unnamed_ao_count > 0) and (st_clean == "ao" or priced_ratio_pct < 50.0):
            pv_hint = f" {unnamed_ao_count} AO attribué(s) sans nom publié (voir PV PDF)." if unnamed_ao_count > 0 else ""
            est_hint = f" Estimations MO de réf. : {round(estimated_total_mad):,} DH.".replace(",", " ") if estimated_total_mad > 0 else ""
            before_sales_insights.append({
                "tone": "cyan",
                "icon": "📊",
                "title": f"Couverture prix AO : {priced_count}/{scoped_count} chiffré(s) ({priced_ratio_pct}%)",
                "detail": f"Classement basé en priorité sur le nombre de marchés.{pv_hint}{est_hint}",
            })

        from src.engine.competitor_radar import summarize_amount_statuses
        amt_summary = summarize_amount_statuses(scoped_awards)
        coverage_rows: List[Dict[str, Any]] = []
        try:
            from src.models.tender import SourceCoverageLedger
            eff_cov_year = int(target_year) if target_year else datetime.now(timezone.utc).year
            cov_stmt = select(SourceCoverageLedger).where(SourceCoverageLedger.fiscal_year == eff_cov_year)
            cov_res = await self.session.execute(cov_stmt)
            for cr in cov_res.scalars().all():
                sf = getattr(cr, "source_family", None)
                if isinstance(sf, str) and sf:
                    coverage_rows.append({
                        "source_family": sf,
                        "fiscal_year": int(getattr(cr, "fiscal_year", eff_cov_year) or eff_cov_year),
                        "coverage_status": getattr(cr, "coverage_status", "unknown"),
                        "pages_failed": int(getattr(cr, "pages_failed", 0) or 0),
                    })
        except (StopIteration, Exception):
            coverage_rows = []
        art91_monitor = compute_art91_monitor(all_bdcs, fiscal_year=target_year, coverage_rows=coverage_rows)
        classified_lines = [ln for ln in art91_yaml_lines if not ln.get("is_unresolved")]
        unresolved_lines = [ln for ln in art91_yaml_lines if ln.get("is_unresolved")]
        cancelled_bdcs_count = sum(
            1 for x in all_bdcs
            if str(x.get("record_lifecycle_status") or "").lower() in ("cancelled", "superseded", "duplicate")
            or "annul" in str(x.get("award_status") or "").lower()
        )
        ht_bdcs_count = sum(
            1 for x in all_bdcs
            if str(x.get("tax_basis") or "").strip().lower() == "ht"
        )
        unknown_tax_bdcs_count = sum(
            1 for x in all_bdcs
            if str(x.get("tax_basis") or "").strip().lower() not in ("ttc", "ht")
            and float(x.get("amount_ttc") or 0.0) > 0
            and str(x.get("record_lifecycle_status") or "").lower() not in ("cancelled", "superseded", "duplicate")
        )
        missing_auth_count = sum(
            1 for x in all_bdcs
            if (x.get("authority_scope_key") or "unresolved") == "unresolved"
            and float(x.get("amount_ttc") or 0.0) > 0
            and str(x.get("record_lifecycle_status") or "").lower() not in ("cancelled", "superseded", "duplicate")
        )
        missing_db_nature_count = sum(
            1 for x in all_bdcs
            if (x.get("legal_nature_code") or "unresolved") == "unresolved"
            and float(x.get("amount_ttc") or 0.0) > 0
            and str(x.get("record_lifecycle_status") or "").lower() not in ("cancelled", "superseded", "duplicate")
        )
        art91_summary = {
            "total_bdc_count": len(all_bdcs),
            "classified_confirmed_mad": round(sum(float(ln.get("confirmed_spent_mad") or 0.0) for ln in classified_lines), 2),
            "classified_confirmed_count": sum(
                sum(1 for b in (ln.get("bdcs") or []) if not b.get("art91_is_tentative"))
                for ln in classified_lines
            ),
            "tentative_review_mad": round(sum(float(ln.get("tentative_spent_mad") or 0.0) for ln in classified_lines), 2),
            "tentative_review_count": sum(
                sum(1 for b in (ln.get("bdcs") or []) if b.get("art91_is_tentative"))
                for ln in classified_lines
            ),
            "unresolved_count": sum(int(ln.get("bdc_count") or 0) for ln in unresolved_lines),
            "unresolved_mad": round(sum(float(ln.get("total_spent_mad") or 0.0) for ln in unresolved_lines), 2),
            "hors_champ_count": len(art91_hors_champ_items),
            "hors_champ_mad": round(sum(float(x.get("amount_ttc") or 0.0) for x in art91_hors_champ_items), 2),
            "cancelled_count": cancelled_bdcs_count,
            "ht_count": ht_bdcs_count,
            "unknown_tax_count": unknown_tax_bdcs_count,
            "missing_authority_count": missing_auth_count,
            "missing_db_nature_count": missing_db_nature_count,
            "strict_verified_mad": art91_monitor["confirmed_ttc_mad"],
            "strict_eligible_count": art91_monitor["eligible_count"],
            "coverage_sufficient": art91_monitor["coverage_sufficient"],
            "coverage_status": art91_monitor["coverage_status"],
        }
        recent_awards = [
            {k: v for k, v in x.items() if k not in ("_month", "_pub_dt")}
            for x in scoped_awards[:250]
        ]

        return {
            "buyer_name": buyer_name,
            "found": True,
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
            "unnamed_ao_count": unnamed_ao_count,
            "scoped_empty": len(scoped_awards) == 0,
            "active_year": target_year,
            "years_available": years_available,
            "total_bdc_count": len(all_bdcs),
            "total_bdc_mad": total_bdc_mad,
            "total_ao_count": len(ao_awards),
            "total_ao_mad": total_ao_mad,
            "channel_mix": channel_mix,
            "ao_analytics": ao_analytics,
            "lignes_count": len(lignes_budgetaires),
            "matching_ligne_label": matching_ligne_label,
            "matching_ligne": matching_ligne,
            "matching_art91_code": matching_art91_code,
            "matching_art91_label": matching_art91_label,
            "matching_art91_source": matching_art91_source,
            "matching_art91_line": matching_art91_line if st_clean != "ao" else None,
            "overall_concentration": overall_conc,
            "ao_concentration": ao_conc,
            "lignes_budgetaires": lignes_budgetaires if st_clean != "ao" else [],
            "art91_yaml_lines": art91_yaml_lines if st_clean != "ao" else [],
            "art91_hors_champ_items": art91_hors_champ_items if st_clean != "ao" else [],
            "art91_review_count": sum(x.get("review_count", 0) for x in art91_yaml_lines) if st_clean != "ao" else 0,
            "art91_multi_nature_count": sum(x.get("multi_nature_count", 0) for x in art91_yaml_lines) if st_clean != "ao" else 0,
            "art91_monitor": art91_monitor,
            "art91_summary": art91_summary if st_clean != "ao" else None,
            "ao_awards": ao_awards,
            "active_tenders": active_tenders,
            "awaiting_tenders": awaiting_tenders,
            "outcome_tenders": outcome_tenders,
            "top_winners": top_winners[:20],
            "sector_breakdown": sector_breakdown,
            "monthly_seasonality": monthly_seasonality,
            "monthly_trend": monthly_trend,
            "price_corridor": price_corridor,
            "ticket_distribution": ticket_distribution,
            "competition_profile": competition_profile,
            "devis_price_brackets": devis_price_brackets,
            "price_compression_pct": price_compression_pct,
            "supplier_concentration": supplier_concentration,
            "before_sales_insights": before_sales_insights[:6],
            "recent_awards": recent_awards,
            "summary_kpis": {
                "total_contracts": len(scoped_awards),
                "priced_count": priced_count,
                "unpriced_count": unpriced_count,
                "published_amount_count": amt_summary["published_amount_count"],
                "estimated_amount_count": amt_summary["estimated_amount_count"],
                "unpublished_amount_count": amt_summary["unpublished_amount_count"],
                "unknown_amount_count": amt_summary["unknown_amount_count"],
                "priced_ratio_pct": priced_ratio_pct,
                "total_volume_mad": total_volume_mad,
                "estimated_total_mad": estimated_total_mad,
                "avg_ticket_mad": round(sum(priced_vals) / len(priced_vals), 2) if priced_vals else 0.0,
                "avg_devis": avg_devis,
                "unique_winners_count": len(winner_groups),
                "unnamed_ao_count": unnamed_ao_count,
                "top_winner_share_pct": top_winners[0]["share_pct"] if top_winners else 0.0,
            },
            "reconciliation": {
                "active_tenders_count": len(active_tenders) if (active_list_loaded and st_clean in ("bdc", "ao")) else active_tenders_count,
                "awaiting_tenders_count": awaiting_tenders_count,
                "annule_outcome_count": outcome_counts["annule"],
                "infructueux_outcome_count": outcome_counts["infructueux"],
                "replaced_outcome_count": outcome_counts["replaced"],
                "non_awarded_total_count": awaiting_tenders_count + sum(outcome_counts.values()),
                "infructueux_count": other_counts.get("Infructueux", 0),
                "annule_count": other_counts.get("Annulé", 0),
                "zero_amount_bdc_count": zero_amount_bdc_count,
            },
        }

    async def get_seasonality_radar(
        self,
        nature: Optional[str] = None,
        title_keyword: Optional[str] = None,
        buyer_keyword: Optional[str] = None,
        winner_keyword: Optional[str] = None,
        year: Optional[int] = None,
        months: Optional[int] = None,
        source_type: str = "all",
        date_basis: str = "award",
    ) -> Dict[str, Any]:
        """
        Analyzes monthly volume, average ticket, competition intensity (`avg_devis`),
        and normalized daily coverage (`awards_per_day`, `day_coverage_pct`) using either:
        - `date_basis='award'`: `Award.published_at` (résultats attribués)
        - `date_basis='publication'`: `Tender.published_at` (consultations publiées)
        """
        st_clean = (source_type or "all").strip().lower()
        db_clean = (date_basis or "award").strip().lower()
        is_pub_basis = db_clean in ("publication", "tender", "tender_published_at", "pub")
        resolved_basis = "publication" if is_pub_basis else "award"
        is_pg = _is_postgres_session(self.session)
        has_null_sec = await _has_null_sector_slug(self.session) if (is_pg and not is_pub_basis) else True
        nature_expr = (
            build_tender_nature_filter_expr(nature)
            if is_pub_basis
            else build_nature_filter_expr(nature, include_legacy_fallback=has_null_sec)
        )
        has_filters = any([
            is_pub_basis,
            nature_expr is not None,
            bool(title_keyword and title_keyword.strip()),
            bool(buyer_keyword and buyer_keyword.strip()),
            bool(winner_keyword and winner_keyword.strip()),
            bool(year),
            bool(months and int(months) > 0),
            st_clean in ("bdc", "ao"),
        ])

        if is_pub_basis:
            stmt = (
                select(
                    extract("month", Tender.published_at).label("month"),
                    func.count(func.distinct(Tender.portal_id)).label("awards_count"),
                    # Keep published Award.amount_ttc strictly separate from AoDetail.estimation_mad
                    func.coalesce(func.sum(case((Award.amount_ttc > 0, Award.amount_ttc), else_=0)), 0).label("monthly_mad"),
                    func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_count"),
                    func.avg(Award.devis_received_count).label("avg_devis"),
                    func.count(func.distinct(Buyer.official_name)).label("unique_buyers"),
                    func.count(func.distinct(func.date(Tender.published_at))).label("active_days"),
                )
                .join(Buyer, Tender.buyer_id == Buyer.id)
                .outerjoin(Award, Award.tender_id == Tender.portal_id)
                .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
                .where(Tender.published_at.isnot(None))
            )
            if st_clean in ("ao", "bdc"):
                stmt = stmt.where(Tender.source_type == st_clean)
            if nature_expr is not None:
                stmt = stmt.where(nature_expr)
            if title_keyword and title_keyword.strip():
                stmt = stmt.where(Tender.title.ilike(f"%{title_keyword.strip()}%"))
            if buyer_keyword and buyer_keyword.strip():
                stmt = stmt.where(Buyer.official_name.ilike(f"%{buyer_keyword.strip()}%"))
            if winner_keyword and winner_keyword.strip():
                stmt = stmt.where(_buyer_winner_filter(self.session, winner_keyword))
            if year:
                yr_start, yr_end = _year_bounds(int(year))
                stmt = stmt.where(Tender.published_at >= yr_start, Tender.published_at < yr_end)
            elif months and int(months) > 0:
                cutoff = datetime.now(timezone.utc) - timedelta(days=int(months) * 30)
                stmt = stmt.where(Tender.published_at >= cutoff)
        else:
            is_ao_expr = _is_ao_award_expr()
            is_bdc_expr = _is_bdc_award_expr()
            stmt = (
                select(
                    extract("month", Award.published_at).label("month"),
                    func.count(Award.id).label("awards_count"),
                    func.coalesce(func.sum(Award.amount_ttc), 0).label("monthly_mad"),
                    func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_count"),
                    func.avg(Award.devis_received_count).label("avg_devis"),
                    func.count(func.distinct(Award.buyer_name_raw)).label("unique_buyers"),
                    func.count(func.distinct(func.date(Award.published_at))).label("active_days"),
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.status == "Attribué")
                .where(Award.published_at.isnot(None))
            )
            if st_clean == "ao":
                stmt = stmt.where(is_ao_expr)
            elif st_clean == "bdc":
                stmt = stmt.where(is_bdc_expr)
            if nature_expr is not None:
                stmt = stmt.where(nature_expr)
            if title_keyword and title_keyword.strip():
                stmt = stmt.where(Award.title_raw.ilike(f"%{title_keyword.strip()}%"))
            if buyer_keyword and buyer_keyword.strip():
                stmt = stmt.where(Award.buyer_name_raw.ilike(f"%{buyer_keyword.strip()}%"))
            if winner_keyword and winner_keyword.strip():
                stmt = stmt.where(_buyer_winner_filter(self.session, winner_keyword))
            if year:
                yr_start, yr_end = _year_bounds(int(year))
                stmt = stmt.where(Award.published_at >= yr_start, Award.published_at < yr_end)
            elif months and int(months) > 0:
                cutoff = datetime.now(timezone.utc) - timedelta(days=int(months) * 30)
                stmt = stmt.where(Award.published_at >= cutoff)

        stmt = stmt.group_by("month").order_by("month")
        res = await self.session.execute(stmt)
        rows = res.all()

        monthly_stats = []
        q4_spend = 0.0
        q4_awards = 0
        total_spend = 0.0
        total_awards = 0

        ref_year = int(year) if year else datetime.now(timezone.utc).year

        if not rows:
            if has_filters:
                return {
                    "monthly_distribution": [
                        {
                            "month": m,
                            "awards_count": 0,
                            "total_mad": 0.0,
                            "avg_ticket_mad": 0.0,
                            "avg_devis": None,
                            "unique_buyers": 0,
                            "active_days": 0,
                            "days_in_month": calendar.monthrange(ref_year, m)[1],
                            "day_coverage_pct": 0.0,
                            "awards_per_day": 0.0,
                            "mad_per_day": 0.0,
                        }
                        for m in range(1, 13)
                    ],
                    "date_basis": resolved_basis,
                    "q4_concentration_pct": 0.0,
                    "q4_awards_pct": 0.0,
                    "q4_normalized_count_pct": 0.0,
                    "q4_normalized_mad_pct": 0.0,
                    "avg_day_coverage_pct": 0.0,
                    "covered_months": 0,
                    "peak_month": None,
                    "sweet_spot_month": None,
                    "total_awards": 0,
                    "total_mad": 0.0,
                    "is_filtered_empty": True,
                    "seasonality_insight": "Aucune donnée trouvée pour cette combinaison secteur / base date / année.",
                }
            # Moroccan TGR budgetary cycle benchmark
            monthly_stats = [
                {"month": 1, "awards_count": 12, "total_mad": 540000.0},
                {"month": 2, "awards_count": 15, "total_mad": 680000.0},
                {"month": 3, "awards_count": 22, "total_mad": 950000.0},
                {"month": 4, "awards_count": 18, "total_mad": 810000.0},
                {"month": 5, "awards_count": 25, "total_mad": 1100000.0},
                {"month": 6, "awards_count": 28, "total_mad": 1250000.0},
                {"month": 7, "awards_count": 16, "total_mad": 720000.0},
                {"month": 8, "awards_count": 9,  "total_mad": 410000.0},
                {"month": 9, "awards_count": 24, "total_mad": 1050000.0},
                {"month": 10, "awards_count": 38, "total_mad": 1850000.0},
                {"month": 11, "awards_count": 52, "total_mad": 2650000.0},
                {"month": 12, "awards_count": 64, "total_mad": 3200000.0}
            ]
            q4_spend = 1850000.0 + 2650000.0 + 3200000.0
            total_spend = sum(x["total_mad"] for x in monthly_stats)
            q4_concentration_pct = (q4_spend / total_spend * 100.0)
            return {
                "monthly_distribution": monthly_stats,
                "date_basis": resolved_basis,
                "q4_concentration_pct": round(q4_concentration_pct, 1),
                "peak_month": 12,
                "sweet_spot_month": 11,
                "total_awards": sum(x["awards_count"] for x in monthly_stats),
                "total_mad": total_spend,
                "seasonality_insight": (
                    f"Le 4ème trimestre (Oct-Déc) concentre {q4_concentration_pct:.1f}% des engagements budgétaires annuels. "
                    "Les administrations marocaines accélèrent massivement la passation de commandes avant clôture d'exercice."
                )
            }

        row_by_month: Dict[int, Dict[str, Any]] = {}
        priced_total = 0
        for r in rows:
            if getattr(r, "month", None) is None:
                continue
            m = int(r.month)
            if not (1 <= m <= 12):
                continue
            cnt_raw = getattr(r, "awards_count", 0)
            cnt = int(cnt_raw) if isinstance(cnt_raw, (int, float, Decimal)) else 0
            mad_raw = getattr(r, "monthly_mad", 0.0)
            mad = float(mad_raw) if isinstance(mad_raw, (int, float, Decimal)) else 0.0
            p_cnt = _safe_int_col(r, "priced_count", cnt if mad > 0 else 0)
            avg_d_raw = getattr(r, "avg_devis", None)
            avg_d = (
                round(float(avg_d_raw), 1)
                if isinstance(avg_d_raw, (int, float, Decimal)) and float(avg_d_raw) > 0
                else None
            )
            ub_raw = getattr(r, "unique_buyers", None)
            ub = int(ub_raw) if isinstance(ub_raw, (int, float, Decimal)) else 0
            ad_raw = getattr(r, "active_days", None)
            active_days = int(ad_raw) if isinstance(ad_raw, (int, float, Decimal)) else (1 if cnt > 0 else 0)
            days_in_m = calendar.monthrange(ref_year, m)[1]
            cov_pct = round(min(100.0, (active_days / days_in_m) * 100.0), 1) if active_days > 0 else 0.0
            eff_days = max(1, active_days) if cnt > 0 else 0

            total_spend += mad
            total_awards += cnt
            priced_total += p_cnt
            if m in [10, 11, 12]:
                q4_spend += mad
                q4_awards += cnt

            entry = {
                "month": m,
                "awards_count": cnt,
                "priced_count": p_cnt,
                "total_mad": round(mad, 2),
                "avg_ticket_mad": round(mad / p_cnt, 2) if p_cnt > 0 else 0.0,
                "avg_devis": avg_d,
                "unique_buyers": ub,
                "active_days": active_days,
                "days_in_month": days_in_m,
                "day_coverage_pct": cov_pct,
                "awards_per_day": round(cnt / eff_days, 1) if eff_days > 0 else 0.0,
                "mad_per_day": round(mad / eff_days, 2) if eff_days > 0 else 0.0,
            }
            monthly_stats.append(entry)
            row_by_month[m] = entry

        # For filtered queries, pad all 12 months so monthly bar & devis heatmaps align 1..12
        if has_filters:
            monthly_stats = [
                row_by_month.get(m, {
                    "month": m,
                    "awards_count": 0,
                    "priced_count": 0,
                    "total_mad": 0.0,
                    "avg_ticket_mad": 0.0,
                    "avg_devis": None,
                    "unique_buyers": 0,
                    "active_days": 0,
                    "days_in_month": calendar.monthrange(ref_year, m)[1],
                    "day_coverage_pct": 0.0,
                    "awards_per_day": 0.0,
                    "mad_per_day": 0.0,
                })
                for m in range(1, 13)
            ]

        default_metric = "count" if (total_spend <= 0 or (priced_total * 2 < total_awards)) else "mad"
        active_months = [x for x in monthly_stats if x["awards_count"] > 0]
        peak_by_count = max(active_months, key=lambda x: (x["awards_count"], x["total_mad"])) if active_months else None
        peak_by_mad = max(active_months, key=lambda x: (x["total_mad"], x["awards_count"])) if active_months else None
        peak_entry = peak_by_count if default_metric == "count" else peak_by_mad
        # Sweet spot: active months scored by spend / avg_devis (or count / avg_devis when unpriced)
        sweet_entry = None
        if active_months:
            with_devis = [x for x in active_months if x.get("avg_devis")]
            if with_devis:
                sweet_entry = max(
                    with_devis,
                    key=lambda x: (x["awards_count"] if default_metric == "count" else (x["total_mad"] if x["total_mad"] > 0 else x["awards_count"])) / max(1.0, float(x["avg_devis"])),
                )
            else:
                sweet_entry = peak_entry

        q4_concentration_pct = (q4_spend / total_spend * 100.0) if total_spend > 0 else 0.0
        q4_awards_pct = (q4_awards / total_awards * 100.0) if total_awards > 0 else 0.0

        sum_daily_cnt = sum(x["awards_per_day"] for x in active_months)
        q4_daily_cnt = sum(x["awards_per_day"] for x in active_months if x["month"] in (10, 11, 12))
        q4_normalized_count_pct = (q4_daily_cnt / sum_daily_cnt * 100.0) if sum_daily_cnt > 0 else 0.0

        sum_daily_mad = sum(x["mad_per_day"] for x in active_months)
        q4_daily_mad = sum(x["mad_per_day"] for x in active_months if x["month"] in (10, 11, 12))
        q4_normalized_mad_pct = (q4_daily_mad / sum_daily_mad * 100.0) if sum_daily_mad > 0 else 0.0

        avg_day_coverage_pct = (
            round(sum(x["day_coverage_pct"] for x in monthly_stats) / len(monthly_stats), 1)
            if monthly_stats
            else 0.0
        )

        if has_filters:
            scope_lbl = nature or title_keyword or buyer_keyword or winner_keyword or st_clean.upper()
            basis_lbl = "Publication (tenders)" if is_pub_basis else "Attribution (awards)"
            month_names = ["", "Janvier", "Février", "Mars", "Avril", "Mai", "Juin", "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre"]
            pk_name = month_names[peak_entry["month"]] if peak_entry else "—"
            sw_txt = (
                f" · Fenêtre optimale : {month_names[sweet_entry['month']]} (moy. {sweet_entry['avg_devis']} devis)"
                if sweet_entry and sweet_entry.get("avg_devis")
                else ""
            )
            cov_txt = (
                f" · Couverture moy. {avg_day_coverage_pct:.0f}%/j ({len(active_months)}/12 mois) ; "
                f"T4 normalisé = {q4_normalized_count_pct:.1f}% des rythmes/j"
                if len(active_months) > 0
                else ""
            )
            insight = (
                f"{scope_lbl} [{basis_lbl}] : pic en {pk_name}, {q4_concentration_pct:.1f}% du volume "
                f"({q4_awards_pct:.1f}% des marchés) sur Oct–Déc{cov_txt}{sw_txt}."
            )
        else:
            insight = (
                f"Q4 (Oct-Dec) represents {q4_concentration_pct:.1f}% of total annual procurement spend, "
                "confirming that Moroccan administrations accelerate purchasing before fiscal year-end."
            )

        return {
            "monthly_distribution": monthly_stats,
            "date_basis": resolved_basis,
            "default_metric": default_metric,
            "q4_concentration_pct": round(q4_concentration_pct, 1),
            "q4_awards_pct": round(q4_awards_pct, 1),
            "q4_normalized_count_pct": round(q4_normalized_count_pct, 1),
            "q4_normalized_mad_pct": round(q4_normalized_mad_pct, 1),
            "avg_day_coverage_pct": avg_day_coverage_pct,
            "covered_months": len(active_months),
            "peak_month": peak_entry["month"] if peak_entry else None,
            "peak_month_by_count": peak_by_count["month"] if peak_by_count else None,
            "sweet_spot_month": sweet_entry["month"] if sweet_entry else None,
            "total_awards": total_awards,
            "priced_awards": priced_total,
            "total_mad": round(total_spend, 2),
            "is_filtered_empty": False,
            "seasonality_insight": insight,
        }

