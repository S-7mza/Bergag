"""Read-only AO loss-funnel & cross-surface count parity audit script.

Usage:
    python scripts/audit_ao_loss_funnel.py
    python scripts/audit_ao_loss_funnel.py --year 2026 --json-out data/ao_audit_2026.json

Zero mutations: runs strictly SELECT queries against PostgreSQL and compares
direct SQL totals with the uncached Radar analytics engines.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from src.database.session import async_session_factory
from src.engine.buyer_radar import BuyerRadar
from src.engine.competitor_radar import CompetitorRadar
from src.engine.radar_segmentation import RadarSegmentationEngine


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    try:
        return float(obj)
    except Exception:
        return str(obj)


async def _run_query(session: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    res = await session.execute(text(sql), params or {})
    return [dict(r) for r in res.mappings().all()]


async def run_audit(*, year: Optional[int] = None, json_out: Optional[Path] = None) -> Dict[str, Any]:
    year_filter_award = ""
    year_params: Dict[str, Any] = {}
    if year:
        year_filter_award = "AND EXTRACT(YEAR FROM COALESCE(a.published_at, t.published_at)) = :yr"
        year_params["yr"] = int(year)

    report: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "year_filter": year,
        "sql_sections": {},
        "engine_parity": {},
        "deltas": [],
    }

    async with async_session_factory() as s:
        queries = {
            "ao_id_branches": f"""
                SELECT
                    COALESCE(t.source_type = 'ao', false) AS t_is_ao,
                    COALESCE(a.compound_ref_key LIKE 'AO:%', false) AS ref_is_ao,
                    COALESCE(a.tender_id >= 10000000000, false) AS id_is_ao,
                    (ad.tender_id IS NOT NULL) AS has_ao_detail_by_award_tid,
                    (ad_t.tender_id IS NOT NULL) AS has_ao_detail_by_tender_pid,
                    COUNT(*) AS cnt
                FROM awards a
                LEFT JOIN tenders t ON t.portal_id = a.tender_id
                LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                LEFT JOIN ao_details ad_t ON ad_t.tender_id = t.portal_id
                WHERE (
                    t.source_type = 'ao'
                    OR a.compound_ref_key LIKE 'AO:%'
                    OR a.tender_id >= 10000000000
                )
                {year_filter_award}
                GROUP BY 1, 2, 3, 4, 5
                ORDER BY cnt DESC
            """,
            "ao_loss_funnel": f"""
                SELECT
                    COALESCE(a.extraction_method, '<NULL>') AS extraction_method,
                    COALESCE(a.amount_status, '<NULL>') AS amount_status,
                    COALESCE(a.tax_basis, '<NULL>') AS tax_basis,
                    COALESCE(a.status, '<NULL>') AS status,
                    CASE
                        WHEN a.winner_name IS NULL OR TRIM(a.winner_name) IN ('', '-', '—') THEN 'empty'
                        WHEN LOWER(a.winner_name) LIKE '%voir avis ao%' THEN 'placeholder'
                        WHEN POSITION(' / ' IN a.winner_name) > 0 THEN 'multi_joined'
                        WHEN LOWER(a.winner_name) ~ '(plus avantageuse|moins[- ]disant|mieux[- ]disant|crit[eè]re d.?attribution|mode d.?attribution|offre retenue)' THEN 'non_company_criterion'
                        ELSE 'named'
                    END AS winner_state,
                    CASE WHEN a.amount_ttc > 0 THEN 'gt0' ELSE 'le0' END AS amount_pos,
                    CASE WHEN ad.estimation_mad > 0 THEN 'has_est' ELSE 'no_est' END AS est_state,
                    COUNT(*) AS cnt
                FROM awards a
                LEFT JOIN tenders t ON t.portal_id = a.tender_id
                LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE (
                    t.source_type = 'ao'
                    OR a.compound_ref_key LIKE 'AO:%'
                    OR a.tender_id >= 10000000000
                )
                {year_filter_award}
                GROUP BY 1, 2, 3, 4, 5, 6, 7
                ORDER BY cnt DESC
                LIMIT 60
            """,
            "ao_by_year": """
                SELECT
                    EXTRACT(YEAR FROM COALESCE(a.published_at, t.published_at))::int AS yr,
                    COUNT(*) AS total_rows,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué') AS attribue_rows,
                    COUNT(*) FILTER (WHERE a.status <> 'Attribué' OR a.status IS NULL) AS non_attribue_rows,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND LOWER(COALESCE(a.winner_name, '')) LIKE '%voir avis ao%') AS placeholder_winners,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND POSITION(' / ' IN COALESCE(a.winner_name, '')) > 0) AS multi_joined_winners,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.winner_name IS NOT NULL AND TRIM(a.winner_name) NOT IN ('', '-', '—') AND LOWER(a.winner_name) NOT LIKE '%voir avis ao%') AS named_winners,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.amount_ttc > 0) AS priced_rows,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.tax_basis = 'ht') AS ht_rows,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND ad.estimation_mad > 0) AS with_estimation_mad,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND ad.lots_count > 1) AS multi_lot_ao
                FROM awards a
                LEFT JOIN tenders t ON t.portal_id = a.tender_id
                LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE t.source_type = 'ao' OR a.compound_ref_key LIKE 'AO:%' OR a.tender_id >= 10000000000
                GROUP BY 1
                ORDER BY 1 DESC NULLS LAST
            """,
            "ao_canonical_totals": f"""
                SELECT
                    COUNT(*) FILTER (WHERE a.status = 'Attribué') AS sql_attribue_total,
                    COUNT(DISTINCT a.tender_id) FILTER (WHERE a.status = 'Attribué') AS sql_attribue_distinct_tenders,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.amount_ttc > 0) AS sql_priced_total,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.amount_ttc <= 0 AND ad.estimation_mad > 0) AS sql_est_only_total,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.amount_ttc <= 0 AND (ad.estimation_mad IS NULL OR ad.estimation_mad <= 0)) AS sql_unpriced_no_est_total,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.extraction_method = 'jal_no_pdf') AS sql_jal_no_pdf,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.extraction_method = 'jal_unparsed') AS sql_jal_unparsed,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.extraction_method = 'jal_ocr') AS sql_jal_ocr,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND ad.tender_id IS NULL) AS sql_missing_ao_detail,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND POSITION(' / ' IN COALESCE(a.winner_name, '')) > 0) AS sql_multi_joined,
                    COUNT(*) FILTER (WHERE a.status = 'Attribué' AND a.tax_basis = 'ht') AS sql_ht_only,
                    COUNT(*) FILTER (WHERE LOWER(COALESCE(a.status, '')) LIKE '%infruct%') AS sql_infructueux,
                    COUNT(*) FILTER (WHERE LOWER(COALESCE(a.status, '')) LIKE '%annul%') AS sql_annule
                FROM awards a
                LEFT JOIN tenders t ON t.portal_id = a.tender_id
                LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE (
                    t.source_type = 'ao'
                    OR a.compound_ref_key LIKE 'AO:%'
                    OR a.tender_id >= 10000000000
                )
                {year_filter_award}
            """,
            "ao_stratified_sample": """
                (
                    SELECT 'jal_no_pdf' AS bucket, a.tender_id, a.reference, a.winner_name, a.amount_ttc, a.extraction_method, ad.lots_count, ad.portal_detail_url
                    FROM awards a LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                    WHERE (a.compound_ref_key LIKE 'AO:%' OR a.tender_id >= 10000000000) AND a.extraction_method = 'jal_no_pdf'
                    ORDER BY a.published_at DESC NULLS LAST LIMIT 10
                )
                UNION ALL
                (
                    SELECT 'jal_unparsed' AS bucket, a.tender_id, a.reference, a.winner_name, a.amount_ttc, a.extraction_method, ad.lots_count, ad.portal_detail_url
                    FROM awards a LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                    WHERE (a.compound_ref_key LIKE 'AO:%' OR a.tender_id >= 10000000000) AND a.extraction_method = 'jal_unparsed'
                    ORDER BY a.published_at DESC NULLS LAST LIMIT 10
                )
                UNION ALL
                (
                    SELECT 'multi_joined' AS bucket, a.tender_id, a.reference, a.winner_name, a.amount_ttc, a.extraction_method, ad.lots_count, ad.portal_detail_url
                    FROM awards a LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                    WHERE (a.compound_ref_key LIKE 'AO:%' OR a.tender_id >= 10000000000) AND POSITION(' / ' IN COALESCE(a.winner_name, '')) > 0
                    ORDER BY a.published_at DESC NULLS LAST LIMIT 10
                )
                UNION ALL
                (
                    SELECT 'placeholder_missing_ao_detail' AS bucket, a.tender_id, a.reference, a.winner_name, a.amount_ttc, a.extraction_method, ad.lots_count, ad.portal_detail_url
                    FROM awards a LEFT JOIN ao_details ad ON ad.tender_id = a.tender_id
                    WHERE (a.compound_ref_key LIKE 'AO:%' OR a.tender_id >= 10000000000) AND ad.tender_id IS NULL
                    ORDER BY a.published_at DESC NULLS LAST LIMIT 10
                )
            """,
            "ao_award_lots_parity": """
                WITH per_award AS (
                    SELECT
                        l.award_id,
                        COUNT(*)::int AS lots_cnt,
                        COUNT(*) FILTER (WHERE l.lot_status = 'attribue' AND l.winner_name IS NOT NULL)::int AS attrib_winners_cnt,
                        COALESCE(SUM(CASE WHEN l.lot_status = 'attribue' AND l.tax_basis <> 'ht' THEN l.amount_mad ELSE 0 END), 0)::numeric(15,2) AS sum_lots_mad,
                        a.amount_ttc
                    FROM ao_award_lots l
                    JOIN awards a ON a.id = l.award_id
                    GROUP BY l.award_id, a.amount_ttc
                )
                SELECT
                    COALESCE(SUM(lots_cnt), 0)::int AS lot_rows_total,
                    COUNT(*)::int AS aos_with_lots,
                    COUNT(*) FILTER (WHERE attrib_winners_cnt > 1)::int AS lot_multi_winner_aos,
                    COUNT(*) FILTER (WHERE sum_lots_mad > 0 AND ABS(sum_lots_mad - COALESCE(amount_ttc, 0)) > 1.0)::int AS lot_sum_mismatches
                FROM per_award
            """,
        }

        for name, sql in queries.items():
            report["sql_sections"][name] = await _run_query(s, sql, year_params)

        # Cross-surface uncached engine parity checks
        comp = CompetitorRadar(s)
        buyers = BuyerRadar(s)
        seg = RadarSegmentationEngine(s)

        ao_awards = await comp.get_ao_awards(year=year, limit=50)
        dq = await comp.get_data_quality(source_type="ao")
        buyer_meta: Dict[str, Any] = {}
        ao_buyers = await buyers._get_ao_buyers_ranking(
            year=year,
            buyer_keyword=None,
            title_keyword=None,
            winner_keyword=None,
            nature=None,
            alert_filter="all",
            limit=30,
            meta_out=buyer_meta,
        )
        seas_award = await buyers.get_seasonality_radar(year=year, source_type="ao", date_basis="award")
        seg_res = await seg.get_segmentation_dashboard(year=year, source_type="ao", limit_per_list=500)

        sql_tot = (report["sql_sections"]["ao_canonical_totals"] or [{}])[0]
        sql_total = int(sql_tot.get("sql_attribue_total") or 0)
        sql_priced = int(sql_tot.get("sql_priced_total") or 0)

        report["engine_parity"] = {
            "sql_attribue_total": sql_total,
            "sql_priced_total": sql_priced,
            "ao_awards_total_count": int(ao_awards.get("total_count") or 0),
            "ao_awards_returned_count": len(ao_awards.get("items") or []),
            "ao_awards_priced_count": int(ao_awards.get("priced_count") or 0),
            "data_quality_total_awards": int(dq.get("total_awards") or 0),
            "data_quality_priced_count": int(dq.get("priced_count") or 0),
            "buyers_ranking_total_buyers": int(buyer_meta.get("total_count") or len(ao_buyers)),
            "seasonality_award_total": int(seas_award.get("total_awards") or 0),
            "segmentation_companies_count": int((seg_res.get("totals") or {}).get("companies_count") or 0),
            "segmentation_buyers_count": int((seg_res.get("totals") or {}).get("buyers_count") or 0),
        }

        ep = report["engine_parity"]
        for key in ("ao_awards_total_count", "seasonality_award_total"):
            if ep[key] != sql_total:
                report["deltas"].append({
                    "metric": key,
                    "expected_sql": sql_total,
                    "actual": ep[key],
                    "delta": ep[key] - sql_total,
                })
        if year is None and ep["data_quality_total_awards"] != sql_total:
            report["deltas"].append({
                "metric": "data_quality_total_awards",
                "expected_sql": sql_total,
                "actual": ep["data_quality_total_awards"],
                "delta": ep["data_quality_total_awards"] - sql_total,
            })
        lot_rows = report["sql_sections"].get("ao_award_lots_parity") or []
        if lot_rows and isinstance(lot_rows[0], dict):
            mm = int(lot_rows[0].get("lot_sum_mismatches") or 0)
            if mm > 0:
                report["deltas"].append({
                    "metric": "ao_award_lots_sum_mismatches",
                    "expected_sql": 0,
                    "actual": mm,
                    "delta": mm,
                })

    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(report, indent=2, default=_json_default, ensure_ascii=False), encoding="utf-8")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only AO loss-funnel & Radar parity audit")
    parser.add_argument("--year", type=int, default=None, help="Optional award publication year filter")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to save JSON report")
    args = parser.parse_args()

    report = asyncio.run(run_audit(year=args.year, json_out=args.json_out))
    print("=== AO CANONICAL TOTALS ===")
    for r in report["sql_sections"].get("ao_canonical_totals", []):
        print(json.dumps(r, default=_json_default, ensure_ascii=False))
    print("\n=== ENGINE PARITY ===")
    print(json.dumps(report["engine_parity"], indent=2, ensure_ascii=False))
    print(f"\n=== DELTAS ({len(report['deltas'])}) ===")
    for d in report["deltas"]:
        print(d)
    if args.json_out:
        print(f"\nSaved full report to {args.json_out}")


if __name__ == "__main__":
    main()
