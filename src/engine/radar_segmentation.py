"""Before-Sales Segmentation & Procurement Integrity Intelligence Engine.

Segments winning suppliers (Concurrents) and public buyers (Acheteurs) across:
1. Competitive posture (agressif / prix, captif / mono-devis, équilibré, spécialiste AO)
2. Core price-zone bands (< 50k, 50k-200k, 200k-500k, > 500k AO, Non publié)
3. Objective integrity & anomaly signals (Art. 91 splitting, near-ceiling clustering,
   repeated 1-devis locks, extreme AO discounts vs Est. MO, high infructueux rates).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.competitor_radar import (
    _has_null_sector_slug,
    _is_ao_award_expr,
    _is_postgres_session,
    _named_winner_expr,
    _safe_int_col,
    build_nature_filter_expr,
    sector_label_for_slug,
)
from src.ingestion.utils import company_group_key, is_non_company_winner
from src.models.tender import AoDetail, Award, Tender

LEGAL_BDC_CEILING_MAD = 500_000.0

PRICE_ZONE_DEFS = [
    ("micro", "< 50k DH", "Micro-marchés & fournitures courantes (< 50k DH)"),
    ("core_bdc", "50k – 200k DH", "Cœur de marché BDC PME (50k – 200k DH)"),
    ("high_bdc", "200k – 500k DH", "BDC à fort enjeu proches Art. 91 (200k – 500k DH)"),
    ("ao_large", "> 500k DH (AO)", "Grands marchés & Appels d'Offres (> 500k DH)"),
    ("unpriced", "Montant N/P", "Actifs principalement sur marchés sans montant publié"),
]

COMPANY_PROFILE_DEFS = [
    ("price_fighter", "⚔️ Combatifs Prix", "≥ 5 devis moy., ≥ 40% forte concurrence, ou décote AO ≤ -12%"),
    ("captive_specialist", "🔒 Captifs / Mono-devis", "≥ 45% de gains à 1 devis ou ≥ 65% sur 1 seul acheteur"),
    ("balanced", "⚖️ Équilibrés", "Portefeuille multi-acheteurs et concurrence modérée"),
    ("ao_specialist", "🏛️ Spécialistes AO", "Majorité d'attributions en Appels d'Offres formels"),
    ("unknown", "📊 Données partielles", "Moins de 2 consultations avec décompte devis / estimation"),
]

BUYER_PROFILE_DEFS = [
    ("locked_captive", "🔒 Acheteurs Captifs", "≥ 50% mono-devis ou ≥ 65% du volume capté par 1 titulaire"),
    ("ao_imminent", "⚠️ Proches Plafond Art. 91", "Au moins 1 ligne budgétaire ≥ 400k DH (≥ 80% du seuil 500k)"),
    ("open_competitive", "🟢 Acheteurs Ouverts", "≥ 4 devis moy., ≥ 3 titulaires distincts et leader < 45%"),
    ("high_volume_ao", "🏛️ Grands Donneurs AO", "≥ 3 Appels d'Offres attribués sur la période"),
    ("standard", "📋 Profil Standard", "Activité régulière sans signal extrême"),
]

ANOMALY_DEFS = [
    ("bdc_splitting", "🔪 Fractionnement Art. 91", "Dépassement du seuil 500k DH/an en ≥ 3 BDC sur une même ligne budgétaire"),
    ("near_ceiling_cluster", "📏 Clustering Seuil 450k–500k", "≥ 2 BDC concentrés entre 450k et 500k DH ou BDC > 500k DH"),
    ("single_devis_lock", "🕵️ Verrouillage Mono-Devis", "≥ 3 marchés à 1 seul devis sur un même duo Acheteur × Titulaire"),
    ("extreme_ao_discount", "📉 Écart Prix AO Atypique", "Décote < -30% ou dépassement > +20% vs Estimation officielle MO"),
    ("high_infructueux", "🔄 Infructueux / Annulés Élevés", "≥ 3 procédures déclarées Infructueuses ou Annulées"),
]


def _classify_price_zone(avg_mad: float, priced_count: int) -> str:
    if priced_count <= 0 or avg_mad <= 0:
        return "unpriced"
    if avg_mad < 50_000.0:
        return "micro"
    if avg_mad < 200_000.0:
        return "core_bdc"
    if avg_mad <= LEGAL_BDC_CEILING_MAD:
        return "high_bdc"
    return "ao_large"


def _to_float(val: Any) -> float:
    if isinstance(val, (int, float, Decimal)):
        return float(val)
    return 0.0


def _pct(part: int, total: int) -> float:
    return round((part / total) * 100.0, 1) if total > 0 else 0.0


class RadarSegmentationEngine:
    """Computes before-sales segmentation & integrity anomaly dashboards across Companies & Buyers."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_segmentation_dashboard(
        self,
        *,
        source_type: str = "all",
        nature: Optional[str] = None,
        year: Optional[int] = None,
        months: Optional[int] = None,
        keyword: Optional[str] = None,
        limit_per_list: int = 500,
    ) -> Dict[str, Any]:
        st_clean = (source_type or "all").strip().lower()
        if st_clean not in ("all", "ao", "bdc"):
            st_clean = "all"

        is_pg = _is_postgres_session(self.session)
        has_null_sec = await _has_null_sector_slug(self.session) if is_pg else True
        nature_expr = build_nature_filter_expr(nature, include_legacy_fallback=has_null_sec)
        is_ao_expr = _is_ao_award_expr()
        named_expr = _named_winner_expr()

        base_filters: List[Any] = [Award.status == "Attribué"]
        if st_clean == "ao":
            base_filters.append(is_ao_expr)
        elif st_clean == "bdc":
            base_filters.append(~is_ao_expr)
        if nature_expr is not None:
            base_filters.append(nature_expr)
        if keyword and keyword.strip():
            base_filters.append(Award.title_raw.ilike(f"%{keyword.strip()}%"))
        if year and int(year) > 0:
            yr_start = datetime(int(year), 1, 1, tzinfo=timezone.utc)
            yr_end = datetime(int(year) + 1, 1, 1, tzinfo=timezone.utc)
            base_filters.extend([Award.published_at >= yr_start, Award.published_at < yr_end])
        elif months and int(months) > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=int(months) * 30)
            base_filters.append(Award.published_at >= cutoff)

        canon_w_expr = (
            func.coalesce(func.nullif(Award.winner_key, ""), Award.winner_name)
            if is_pg
            else Award.winner_name
        )
        winner_label_expr = func.max(Award.winner_name).label("winner_name") if is_pg else Award.winner_name
        is_published_amt = and_(
            Award.amount_ttc > 0,
            or_(Award.amount_status.is_(None), Award.amount_status != "estimated"),
        )
        priced_amt_expr = case((is_published_amt, Award.amount_ttc), else_=None)
        published_amt_sum_expr = func.coalesce(func.sum(case((is_published_amt, Award.amount_ttc), else_=0)), 0)
        devis_pos_expr = case((Award.devis_received_count > 0, Award.devis_received_count), else_=None)
        disc_expr = case(
            (and_(is_published_amt, AoDetail.estimation_mad > 0), ((Award.amount_ttc - AoDetail.estimation_mad) / AoDetail.estimation_mad) * 100.0),
            else_=None,
        )
        near_ceil_expr = case(
            (and_(~is_ao_expr, is_published_amt, Award.amount_ttc >= 450_000.0, Award.amount_ttc <= LEGAL_BDC_CEILING_MAD), 1),
            else_=0,
        )
        over_cap_expr = case(
            (and_(~is_ao_expr, is_published_amt, Award.amount_ttc > LEGAL_BDC_CEILING_MAD), 1),
            else_=0,
        )
        extreme_disc_expr = case(
            (and_(is_published_amt, AoDetail.estimation_mad > 0, or_(disc_expr < -30.0, disc_expr > 20.0)), 1),
            else_=0,
        )

        # 1) Company Aggregate Query
        comp_stmt = (
            select(
                winner_label_expr,
                func.count(Award.id).label("total_wins"),
                func.sum(case((is_published_amt, 1), else_=0)).label("priced_wins"),
                published_amt_sum_expr.label("total_mad"),
                func.avg(priced_amt_expr).label("avg_mad"),
                func.sum(case((is_ao_expr, 1), else_=0)).label("ao_wins"),
                func.sum(case((is_ao_expr, 0), else_=1)).label("bdc_wins"),
                func.count(devis_pos_expr).label("devis_sample"),
                func.avg(devis_pos_expr).label("avg_devis"),
                func.sum(case((Award.devis_received_count == 1, 1), else_=0)).label("single_devis_wins"),
                func.sum(case((Award.devis_received_count >= 5, 1), else_=0)).label("high_comp_wins"),
                func.count(func.distinct(Award.buyer_name_raw)).label("distinct_buyers"),
                func.sum(near_ceil_expr).label("near_ceiling_bdc"),
                func.sum(over_cap_expr).label("over_cap_bdc"),
                func.avg(disc_expr).label("avg_discount_pct"),
                func.sum(extreme_disc_expr).label("extreme_discount_cnt"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
            .where(*base_filters)
            .where(named_expr)
            .group_by(canon_w_expr)
            .order_by(desc("total_wins"), desc("total_mad"))
        )
        comp_rows = (await self.session.execute(comp_stmt)).all()

        # 2) Buyer Aggregate Query
        buyer_stmt = (
            select(
                Award.buyer_name_raw.label("buyer_name"),
                func.count(Award.id).label("total_contracts"),
                func.sum(case((Award.amount_ttc > 0, 1), else_=0)).label("priced_contracts"),
                func.coalesce(func.sum(Award.amount_ttc), 0).label("total_mad"),
                func.avg(priced_amt_expr).label("avg_mad"),
                func.sum(case((is_ao_expr, 1), else_=0)).label("ao_count"),
                func.sum(case((is_ao_expr, 0), else_=1)).label("bdc_count"),
                func.count(devis_pos_expr).label("devis_sample"),
                func.avg(devis_pos_expr).label("avg_devis"),
                func.sum(case((Award.devis_received_count == 1, 1), else_=0)).label("single_devis_cnt"),
                func.sum(case((Award.devis_received_count >= 5, 1), else_=0)).label("high_comp_cnt"),
                func.count(func.distinct(case((named_expr, canon_w_expr), else_=None))).label("distinct_winners"),
                func.sum(near_ceil_expr).label("near_ceiling_bdc"),
                func.sum(over_cap_expr).label("over_cap_bdc"),
                func.sum(extreme_disc_expr).label("extreme_discount_cnt"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
            .where(*base_filters)
            .group_by(Award.buyer_name_raw)
            .order_by(desc("total_contracts"), desc("total_mad"))
        )
        buyer_rows = (await self.session.execute(buyer_stmt)).all()

        # 3) Pair & Sector Anomaly Queries (Buyer × Winner locks + Buyer × Sector Art. 91 splitting)
        pair_stmt = (
            select(
                Award.buyer_name_raw.label("buyer_name"),
                winner_label_expr,
                func.count(Award.id).label("pair_wins"),
                func.coalesce(func.sum(Award.amount_ttc), 0).label("pair_mad"),
                func.sum(case((Award.devis_received_count == 1, 1), else_=0)).label("pair_single_devis"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(*base_filters)
            .where(named_expr)
            .group_by(Award.buyer_name_raw, canon_w_expr)
            .order_by(desc("pair_wins"), desc("pair_mad"))
        )
        pair_rows = (await self.session.execute(pair_stmt)).all()

        split_rows: List[Any] = []
        infruct_rows: List[Any] = []
        try:
            split_stmt = (
                select(
                    Award.buyer_name_raw.label("buyer_name"),
                    Award.sector_slug.label("sector_slug"),
                    func.count(Award.id).label("bdc_cnt"),
                    func.coalesce(func.sum(Award.amount_ttc), 0).label("bdc_mad"),
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(Award.status == "Attribué")
                .where(~is_ao_expr)
                .where(Award.sector_slug.isnot(None))
                .group_by(Award.buyer_name_raw, Award.sector_slug)
                .having(and_(func.count(Award.id) >= 3, func.sum(Award.amount_ttc) > LEGAL_BDC_CEILING_MAD))
                .order_by(desc("bdc_mad"))
            )
            split_rows = (await self.session.execute(split_stmt)).all()
        except Exception:
            split_rows = []

        try:
            infruct_stmt = (
                select(
                    Award.buyer_name_raw.label("buyer_name"),
                    func.count(Award.id).label("infruct_cnt"),
                )
                .where(Award.status.in_(["Infructueux", "Annulé"]))
                .group_by(Award.buyer_name_raw)
                .having(func.count(Award.id) >= 3)
                .order_by(desc("infruct_cnt"))
            )
            infruct_rows = (await self.session.execute(infruct_stmt)).all()
        except Exception:
            infruct_rows = []

        # Index pair signals by company & by buyer
        comp_top_buyer_wins: Dict[str, int] = {}
        buyer_top_winner_wins: Dict[str, int] = {}
        buyer_top_winner_mad: Dict[str, float] = {}
        single_devis_locks_by_comp: Dict[str, List[Dict[str, Any]]] = {}
        single_devis_locks_by_buyer: Dict[str, List[Dict[str, Any]]] = {}

        for pr in pair_rows:
            b_name = (getattr(pr, "buyer_name", None) or "").strip()
            w_raw = (getattr(pr, "winner_name", None) or "").strip()
            if not b_name or not w_raw or is_non_company_winner(w_raw):
                continue
            w_key = company_group_key(w_raw) or w_raw.lower()
            p_wins = _safe_int_col(pr, "pair_wins", 0)
            p_mad = _to_float(getattr(pr, "pair_mad", 0))
            p_single = _safe_int_col(pr, "pair_single_devis", 0)

            if p_wins > comp_top_buyer_wins.get(w_key, 0):
                comp_top_buyer_wins[w_key] = p_wins
            if p_wins > buyer_top_winner_wins.get(b_name, 0):
                buyer_top_winner_wins[b_name] = p_wins
            if p_mad > buyer_top_winner_mad.get(b_name, 0.0):
                buyer_top_winner_mad[b_name] = p_mad

            if p_single >= 3:
                lock_ev = {
                    "buyer_name": b_name,
                    "winner_name": w_raw,
                    "single_devis_wins": p_single,
                    "pair_wins": p_wins,
                    "pair_mad": round(p_mad, 2),
                }
                single_devis_locks_by_comp.setdefault(w_key, []).append(lock_ev)
                single_devis_locks_by_buyer.setdefault(b_name, []).append(lock_ev)

        buyer_splits: Dict[str, List[Dict[str, Any]]] = {}
        for sr in split_rows:
            bn = (getattr(sr, "buyer_name", None) or "").strip()
            slug = getattr(sr, "sector_slug", None)
            if not bn:
                continue
            buyer_splits.setdefault(bn, []).append({
                "sector": sector_label_for_slug(slug) if slug else "Autre",
                "bdc_count": _safe_int_col(sr, "bdc_cnt", 0),
                "total_mad": round(_to_float(getattr(sr, "bdc_mad", 0)), 2),
            })

        buyer_infruct: Dict[str, int] = {}
        for ir in infruct_rows:
            bn = (getattr(ir, "buyer_name", None) or "").strip()
            if bn:
                buyer_infruct[bn] = _safe_int_col(ir, "infruct_cnt", 0)

        # Merge canonical company variants & classify every company
        merged_comps: Dict[str, Dict[str, Any]] = {}
        for cr in comp_rows:
            raw_w = (getattr(cr, "winner_name", None) or "").strip()
            if not raw_w or is_non_company_winner(raw_w):
                continue
            w_key = company_group_key(raw_w) or raw_w.lower()
            t_wins = _safe_int_col(cr, "total_wins", 0)
            p_wins = _safe_int_col(cr, "priced_wins", 0)
            t_mad = _to_float(getattr(cr, "total_mad", 0))
            ao_w = _safe_int_col(cr, "ao_wins", 0)
            bdc_w = _safe_int_col(cr, "bdc_wins", max(0, t_wins - ao_w))
            d_samp = _safe_int_col(cr, "devis_sample", 0)
            avg_d = _to_float(getattr(cr, "avg_devis", None))
            s_devis = _safe_int_col(cr, "single_devis_wins", 0)
            h_comp = _safe_int_col(cr, "high_comp_wins", 0)
            d_buyers = _safe_int_col(cr, "distinct_buyers", 0)
            near_c = _safe_int_col(cr, "near_ceiling_bdc", 0)
            over_c = _safe_int_col(cr, "over_cap_bdc", 0)
            ext_d = _safe_int_col(cr, "extreme_discount_cnt", 0)
            avg_disc_raw = getattr(cr, "avg_discount_pct", None)
            avg_disc = round(float(avg_disc_raw), 1) if isinstance(avg_disc_raw, (int, float, Decimal)) else None

            cur = merged_comps.get(w_key)
            if cur is None:
                merged_comps[w_key] = {
                    "winner_name": raw_w,
                    "winner_key": w_key,
                    "total_wins": t_wins,
                    "priced_wins": p_wins,
                    "total_mad": t_mad,
                    "ao_wins": ao_w,
                    "bdc_wins": bdc_w,
                    "devis_sample": d_samp,
                    "devis_sum": avg_d * d_samp if d_samp > 0 else 0.0,
                    "single_devis_wins": s_devis,
                    "high_comp_wins": h_comp,
                    "distinct_buyers": d_buyers,
                    "near_ceiling_bdc": near_c,
                    "over_cap_bdc": over_c,
                    "extreme_discount_cnt": ext_d,
                    "avg_discount_pct": avg_disc,
                }
            else:
                if len(raw_w) < len(cur["winner_name"]):
                    cur["winner_name"] = raw_w
                cur["total_wins"] += t_wins
                cur["priced_wins"] += p_wins
                cur["total_mad"] += t_mad
                cur["ao_wins"] += ao_w
                cur["bdc_wins"] += bdc_w
                cur["devis_sample"] += d_samp
                cur["devis_sum"] += (avg_d * d_samp if d_samp > 0 else 0.0)
                cur["single_devis_wins"] += s_devis
                cur["high_comp_wins"] += h_comp
                cur["distinct_buyers"] = max(cur["distinct_buyers"], d_buyers)
                cur["near_ceiling_bdc"] += near_c
                cur["over_cap_bdc"] += over_c
                cur["extreme_discount_cnt"] += ext_d

        companies: List[Dict[str, Any]] = []
        for c in merged_comps.values():
            w_key = c["winner_key"]
            t_wins = c["total_wins"]
            p_wins = c["priced_wins"]
            avg_mad = round(c["total_mad"] / p_wins, 2) if p_wins > 0 else 0.0
            d_samp = c["devis_sample"]
            avg_devis = round(c["devis_sum"] / d_samp, 1) if d_samp > 0 else None
            single_pct = _pct(c["single_devis_wins"], d_samp)
            high_pct = _pct(c["high_comp_wins"], d_samp)
            top1_b_share = _pct(comp_top_buyer_wins.get(w_key, 0), t_wins)
            avg_disc = c["avg_discount_pct"]

            if (avg_devis is not None and avg_devis >= 5.0) or high_pct >= 40.0 or (avg_disc is not None and avg_disc <= -12.0):
                prof = "price_fighter"
            elif (d_samp >= 2 and single_pct >= 45.0) or (t_wins >= 3 and top1_b_share >= 65.0):
                prof = "captive_specialist"
            elif c["ao_wins"] >= 2 and c["ao_wins"] > c["bdc_wins"]:
                prof = "ao_specialist"
            elif d_samp >= 2 or (t_wins >= 3 and c["distinct_buyers"] >= 2):
                prof = "balanced"
            else:
                prof = "unknown"

            pzone = _classify_price_zone(avg_mad, p_wins)

            anomalies: List[Dict[str, Any]] = []
            risk_score = 0
            locks = single_devis_locks_by_comp.get(w_key, [])
            if locks:
                top_lock = max(locks, key=lambda x: x["single_devis_wins"])
                anomalies.append({
                    "code": "single_devis_lock",
                    "severity": "high" if top_lock["single_devis_wins"] >= 4 else "medium",
                    "detail": f"{top_lock['single_devis_wins']} marchés à 1 seul devis chez {top_lock['buyer_name'][:34]}",
                })
                risk_score += 35 if top_lock["single_devis_wins"] >= 4 else 25
            if c["near_ceiling_bdc"] >= 2 or c["over_cap_bdc"] >= 1:
                anomalies.append({
                    "code": "near_ceiling_cluster",
                    "severity": "high" if c["over_cap_bdc"] >= 1 else "medium",
                    "detail": f"{c['near_ceiling_bdc']} BDC 450k–500k DH · {c['over_cap_bdc']} BDC > 500k DH",
                })
                risk_score += 30 if c["over_cap_bdc"] >= 1 else 20
            if c["extreme_discount_cnt"] >= 1:
                anomalies.append({
                    "code": "extreme_ao_discount",
                    "severity": "medium",
                    "detail": f"{c['extreme_discount_cnt']} AO avec écart prix atypique (< -30% ou > +20% vs Est.)",
                })
                risk_score += 20

            companies.append({
                "winner_name": c["winner_name"],
                "total_wins": t_wins,
                "priced_wins": p_wins,
                "ao_wins": c["ao_wins"],
                "bdc_wins": c["bdc_wins"],
                "total_mad": round(c["total_mad"], 2),
                "avg_mad": avg_mad,
                "avg_devis": avg_devis,
                "single_devis_pct": single_pct,
                "high_comp_pct": high_pct,
                "top1_buyer_share_pct": top1_b_share,
                "distinct_buyers": c["distinct_buyers"],
                "avg_discount_pct": avg_disc,
                "profile_segment": prof,
                "price_zone": pzone,
                "anomaly_codes": [a["code"] for a in anomalies],
                "anomalies": anomalies,
                "risk_score": min(100, risk_score),
            })

        # Classify every public buyer
        buyers: List[Dict[str, Any]] = []
        for br in buyer_rows:
            bn = (getattr(br, "buyer_name", None) or "").strip()
            if not bn:
                continue
            t_cnt = _safe_int_col(br, "total_contracts", 0)
            p_cnt = _safe_int_col(br, "priced_contracts", 0)
            t_mad = _to_float(getattr(br, "total_mad", 0))
            avg_mad = round(t_mad / p_cnt, 2) if p_cnt > 0 else 0.0
            ao_c = _safe_int_col(br, "ao_count", 0)
            bdc_c = _safe_int_col(br, "bdc_count", max(0, t_cnt - ao_c))
            d_samp = _safe_int_col(br, "devis_sample", 0)
            avg_d = _to_float(getattr(br, "avg_devis", None))
            avg_devis = round(avg_d, 1) if d_samp > 0 else None
            s_devis = _safe_int_col(br, "single_devis_cnt", 0)
            single_pct = _pct(s_devis, d_samp)
            d_winners = _safe_int_col(br, "distinct_winners", 0)
            near_c = _safe_int_col(br, "near_ceiling_bdc", 0)
            over_c = _safe_int_col(br, "over_cap_bdc", 0)
            ext_d = _safe_int_col(br, "extreme_discount_cnt", 0)

            top_w_share_cnt = _pct(buyer_top_winner_wins.get(bn, 0), t_cnt)
            top_w_share_mad = round((buyer_top_winner_mad.get(bn, 0.0) / t_mad) * 100.0, 1) if t_mad > 0 else top_w_share_cnt
            splits = buyer_splits.get(bn, [])
            inf_cnt = buyer_infruct.get(bn, 0)

            if (d_samp >= 2 and single_pct >= 50.0) or (t_cnt >= 3 and top_w_share_mad >= 65.0):
                b_prof = "locked_captive"
            elif splits:
                b_prof = "ao_imminent"
            elif ao_c >= 3 and ao_c >= bdc_c:
                b_prof = "high_volume_ao"
            elif avg_devis is not None and avg_devis >= 4.0 and d_winners >= 3 and top_w_share_mad < 45.0:
                b_prof = "open_competitive"
            else:
                b_prof = "standard"

            pzone = _classify_price_zone(avg_mad, p_cnt)

            anomalies = []
            risk_score = 0
            if splits:
                top_sp = splits[0]
                anomalies.append({
                    "code": "bdc_splitting",
                    "severity": "high",
                    "detail": f"{top_sp['bdc_count']} BDC sur « {top_sp['sector']} » = {round(top_sp['total_mad']):,} DH (> 500k Art. 91)".replace(",", " "),
                })
                risk_score += 35
            b_locks = single_devis_locks_by_buyer.get(bn, [])
            if b_locks:
                top_lock = max(b_locks, key=lambda x: x["single_devis_wins"])
                anomalies.append({
                    "code": "single_devis_lock",
                    "severity": "high" if top_lock["single_devis_wins"] >= 4 else "medium",
                    "detail": f"{top_lock['single_devis_wins']} BDC mono-devis attribués à {top_lock['winner_name'][:30]}",
                })
                risk_score += 30
            if near_c >= 2 or over_c >= 1:
                anomalies.append({
                    "code": "near_ceiling_cluster",
                    "severity": "high" if over_c >= 1 else "medium",
                    "detail": f"{near_c} BDC 450k–500k DH · {over_c} BDC > 500k DH",
                })
                risk_score += 25 if over_c >= 1 else 15
            if ext_d >= 1:
                anomalies.append({
                    "code": "extreme_ao_discount",
                    "severity": "medium",
                    "detail": f"{ext_d} AO avec écart prix atypique vs Est. MO",
                })
                risk_score += 15
            if inf_cnt >= 3:
                anomalies.append({
                    "code": "high_infructueux",
                    "severity": "medium",
                    "detail": f"{inf_cnt} marchés Infructueux ou Annulés",
                })
                risk_score += 15

            buyers.append({
                "buyer_name": bn,
                "total_contracts": t_cnt,
                "priced_contracts": p_cnt,
                "ao_count": ao_c,
                "bdc_count": bdc_c,
                "total_mad": round(t_mad, 2),
                "avg_mad": avg_mad,
                "avg_devis": avg_devis,
                "single_devis_pct": single_pct,
                "distinct_winners": d_winners,
                "top1_winner_share_pct": top_w_share_mad,
                "infructueux_count": inf_cnt,
                "profile_segment": b_prof,
                "price_zone": pzone,
                "anomaly_codes": [a["code"] for a in anomalies],
                "anomalies": anomalies,
                "risk_score": min(100, risk_score),
            })

        total_c = len(companies)
        total_b = len(buyers)

        def _build_buckets(defs: List[tuple], rows_list: List[Dict[str, Any]], key_field: str, total_n: int, is_list_field: bool = False) -> List[Dict[str, Any]]:
            out = []
            for code, label, desc_txt in defs:
                matched = [
                    r for r in rows_list
                    if (code in r[key_field] if is_list_field else r[key_field] == code)
                ]
                cnt = len(matched)
                vol = round(sum(float(r.get("total_mad") or 0.0) for r in matched), 2)
                out.append({
                    "code": code,
                    "label": label,
                    "description": desc_txt,
                    "count": cnt,
                    "rate_pct": _pct(cnt, total_n),
                    "total_mad": vol,
                })
            return out

        company_profiles_summary = _build_buckets(COMPANY_PROFILE_DEFS, companies, "profile_segment", total_c)
        company_price_summary = _build_buckets(PRICE_ZONE_DEFS, companies, "price_zone", total_c)
        buyer_profiles_summary = _build_buckets(BUYER_PROFILE_DEFS, buyers, "profile_segment", total_b)
        buyer_price_summary = _build_buckets(PRICE_ZONE_DEFS, buyers, "price_zone", total_b)

        anomaly_entities = [
            {**b, "entity_type": "buyer", "entity_name": b["buyer_name"], "contracts": b["total_contracts"]}
            for b in buyers if b["anomalies"]
        ] + [
            {**c, "entity_type": "company", "entity_name": c["winner_name"], "contracts": c["total_wins"]}
            for c in companies if c["anomalies"]
        ]
        anomaly_entities.sort(key=lambda x: (-x["risk_score"], -x["contracts"], -x["total_mad"]))
        anomaly_summary = _build_buckets(ANOMALY_DEFS, anomaly_entities, "anomaly_codes", max(1, len(anomaly_entities)), is_list_field=True)

        companies.sort(key=lambda c: (-c["total_wins"], -c["total_mad"]))
        buyers.sort(key=lambda b: (-b["total_contracts"], -b["total_mad"]))

        return {
            "source_type": st_clean,
            "totals": {
                "companies_count": total_c,
                "buyers_count": total_b,
                "flagged_companies_count": sum(1 for c in companies if c["anomalies"]),
                "flagged_buyers_count": sum(1 for b in buyers if b["anomalies"]),
                "total_anomalies_count": len(anomaly_entities),
            },
            "company_segments": {
                "profiles": company_profiles_summary,
                "price_zones": company_price_summary,
                "items": companies[:limit_per_list],
            },
            "buyer_segments": {
                "profiles": buyer_profiles_summary,
                "price_zones": buyer_price_summary,
                "items": buyers[:limit_per_list],
            },
            "integrity_anomalies": {
                "signals": anomaly_summary,
                "items": anomaly_entities[:limit_per_list],
            },
        }
