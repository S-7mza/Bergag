"""Fast DB + YAML Art. 91 sync (no portal re-ingestion required).

Populates from existing PostgreSQL `awards`/`tenders`/`line_items` and `src/profiles/art91_mappings.yaml`:
1. `source_coverage_ledger` per fiscal year from existing `awards` rows.
2. `Award.tax_basis`, `Award.record_lifecycle_status`, `Award.amount_status`,
   `legal_nature_code`, `legal_nature_source`, `legal_nature_score`,
   `legal_nature_margin`, `legal_nature_runner_up`, `legal_nature_match_status`,
   `art91_mapping_version`, and `art91_mapping_confidence`.

Preserves `Award.legal_nature_source == 'manual'` rows permanently so human corrections
from Radar/Admin are never overwritten when YAML versions bump.

Usage:
    python scripts/sync_art91_from_db.py --dry-run
    python scripts/sync_art91_from_db.py
    python scripts/sync_art91_from_db.py --force
"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import and_, extract, func, or_, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.art91_mapping import (  # noqa: E402
    ART91_MAPPING_VERSION,
    UNRESOLVED_CODE,
    build_art91_text_bundle,
    diagnose_annexe4_near_miss,
    load_art91_mappings,
    match_annexe4_signals,
    resolve_art91_dimensions,
)
from src.ingestion.coverage import record_source_coverage  # noqa: E402
from src.models.tender import Award, LineItem, Tender  # noqa: E402

BATCH = 1000


async def sync_art91_awards(
    session: AsyncSession,
    *,
    dry_run: bool = False,
    force: bool = False,
    mappings: Optional[Dict[str, Any]] = None,
    batch_size: int = BATCH,
) -> Dict[str, Any]:
    """
    Re-evaluates eligible non-manual `Award` rows against the active `art91_mappings.yaml`
    using both `legal_natures` exact nomenclature and unified `LineItem` signal scoring.
    """
    if mappings is None:
        load_art91_mappings.cache_clear()
        mappings = load_art91_mappings()

    target_version = str(mappings.get("version") or ART91_MAPPING_VERSION)
    annexe4_cat = mappings.get("annexe4_catalog") or {}
    auth_scopes = mappings.get("authority_scopes") or {}
    legal_natures_map = mappings.get("legal_natures") or {}

    not_manual = func.coalesce(Award.legal_nature_source, "") != "manual"
    needs_sync_filter = (
        not_manual
        if force
        else and_(
            not_manual,
            or_(
                Award.tax_basis.is_(None),
                Award.record_lifecycle_status.is_(None),
                Award.art91_mapping_version.is_(None),
                Award.art91_mapping_version != target_version,
                Award.legal_nature_match_status.is_(None),
            ),
        )
    )

    total = int((await session.execute(select(func.count(Award.id)).where(needs_sync_filter))).scalar() or 0)
    stats: Dict[str, Any] = {
        "mapping_version": target_version,
        "total_candidates": total,
        "processed": 0,
        "resolved_exact": 0,
        "resolved_signals": 0,
        "review_flagged": 0,
        "unresolved": 0,
    }
    if dry_run or total == 0:
        return stats

    last_id = None
    while True:
        stmt = (
            select(
                Award.id,
                Award.tender_id,
                Award.compound_ref_key,
                Award.buyer_name_raw,
                Award.title_raw,
                Award.amount_ttc,
                Award.status,
                Award.published_at,
                Award.amount_status,
                Award.tax_basis,
                Award.record_lifecycle_status,
                Tender.source_type,
                Tender.main_category,
                Tender.prestation_type,
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(needs_sync_filter)
            .order_by(Award.id)
            .limit(batch_size)
        )
        if last_id is not None:
            stmt = stmt.where(Award.id > last_id)

        rows = (await session.execute(stmt)).all()
        if not rows:
            break

        batch_tids = sorted({int(r.tender_id) for r in rows if isinstance(r.tender_id, int)})
        line_items_by_tid: Dict[int, List[tuple[str, str]]] = {}
        if batch_tids:
            for i in range(0, len(batch_tids), 800):
                chunk_tids = batch_tids[i : i + 800]
                li_rows = (
                    await session.execute(
                        select(LineItem.tender_id, LineItem.designation, LineItem.technical_specs)
                        .where(LineItem.tender_id.in_(chunk_tids))
                        .order_by(LineItem.tender_id, LineItem.item_order)
                    )
                ).all()
                for tid, des, spec in li_rows:
                    des_s = str(des or "").strip()
                    spec_s = str(spec or "").strip()
                    if des_s or spec_s:
                        line_items_by_tid.setdefault(int(tid), []).append((des_s, spec_s))

        for row in rows:
            is_ao = (
                (row.source_type or "").lower() == "ao"
                or str(row.compound_ref_key or "").startswith("AO:")
                or (isinstance(row.tender_id, int) and row.tender_id >= 10_000_000_000)
            )
            amt = float(row.amount_ttc or 0.0)
            tax_b = row.tax_basis or ("ttc" if (not is_ao and amt > 0) else "unknown")
            lc = row.record_lifecycle_status or (
                "cancelled" if "annul" in str(row.status or "").lower() else "active"
            )
            amt_st = row.amount_status or ("published" if amt > 0 else "unpublished")

            dims = resolve_art91_dimensions(
                published_at=row.published_at,
                buyer_name_raw=row.buyer_name_raw,
                nature_raw=getattr(row, "prestation_type", None),
                category_raw=None,
                explicit_authority_map=auth_scopes,
                explicit_nature_map=legal_natures_map,
                mapping_version=target_version,
            )
            nat_code = dims["legal_nature_code"]
            nat_source = "unresolved"
            nat_score = 0.0
            nat_margin = 0.0
            nat_runner_up = None
            nat_match_status = UNRESOLVED_CODE
            conf = float(dims["authority"]["confidence"]) if dims["authority_scope_key"] != UNRESOLVED_CODE else 0.0

            if nat_code != UNRESOLVED_CODE:
                nat_source = "legal_natures_exact"
                nat_score = 6.0
                nat_margin = 6.0
                nat_match_status = "accepted"
                conf = max(conf, float(dims["legal_nature"]["confidence"]))
                stats["resolved_exact"] += 1
            elif not is_ao:
                tid_int = int(row.tender_id) if isinstance(row.tender_id, int) else None
                bundle = build_art91_text_bundle(
                    row.title_raw,
                    line_items_by_tid.get(tid_int) if tid_int is not None else None,
                )
                sig = match_annexe4_signals(
                    bundle["combined_text"],
                    annexe4_cat,
                    macro_category_hint=getattr(row, "main_category", None),
                    title_text=bundle["title_text"] or None,
                    designations_text=bundle["designations_text"] or None,
                    specs_text=bundle["specs_text"] or None,
                )
                if sig is not None:
                    nat_code = sig["code"]
                    nat_source = "yaml_signals"
                    nat_score = float(sig["score"])
                    nat_margin = float(sig["margin"])
                    nat_runner_up = sig.get("runner_up_code")
                    nat_match_status = str(sig.get("match_status") or "accepted")
                    conf = max(conf, float(sig.get("confidence") or 0.7))
                    stats["resolved_signals"] += 1
                    if nat_match_status == "review":
                        stats["review_flagged"] += 1
                else:
                    near = diagnose_annexe4_near_miss(
                        bundle["combined_text"],
                        annexe4_cat,
                        macro_category_hint=getattr(row, "main_category", None),
                        title_text=bundle["title_text"] or None,
                        designations_text=bundle["designations_text"] or None,
                        specs_text=bundle["specs_text"] or None,
                    )
                    if near.get("fallback_code"):
                        nat_code = str(near["fallback_code"])
                        nat_source = "near_fallback"
                        nat_score = float(near.get("fallback_score") or 0.0)
                        nat_margin = 0.0
                        nat_runner_up = None
                        nat_match_status = "review"
                        conf = max(conf, 0.4)
                        stats["review_flagged"] += 1
                    else:
                        stats["unresolved"] += 1
            else:
                stats["unresolved"] += 1

            await session.execute(
                update(Award)
                .where(Award.id == row.id)
                .values(
                    tax_basis=tax_b,
                    record_lifecycle_status=lc,
                    amount_status=amt_st,
                    authority_scope_key=dims["authority_scope_key"],
                    legal_nature_code=nat_code,
                    art91_mapping_version=target_version,
                    art91_mapping_confidence=conf,
                    legal_nature_source=nat_source,
                    legal_nature_score=nat_score,
                    legal_nature_margin=nat_margin,
                    legal_nature_runner_up=nat_runner_up,
                    legal_nature_match_status=nat_match_status,
                )
            )
        await session.commit()
        stats["processed"] += len(rows)
        last_id = rows[-1].id
        print(f"  {stats['processed']}/{total}")

    return stats


async def main(dry_run: bool = False, force: bool = False) -> Dict[str, Any]:
    load_art91_mappings.cache_clear()
    mappings = load_art91_mappings()
    async with async_session_factory() as session:
        # 1) Seed source_coverage_ledger directly from existing BDC awards in DB
        is_ao_expr = or_(
            Tender.source_type == "ao",
            func.coalesce(Award.compound_ref_key, "").like("AO:%"),
            func.coalesce(Award.tender_id, 0) >= 10_000_000_000,
        )
        cov_stmt = (
            select(
                extract("year", Award.published_at).label("yr"),
                func.count(Award.id).label("cnt"),
                func.count(func.distinct(extract("month", Award.published_at))).label("months_cnt"),
                func.min(Award.published_at).label("dmin"),
                func.max(Award.published_at).label("dmax"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.published_at.isnot(None))
            .where(~is_ao_expr)
            .group_by(extract("year", Award.published_at))
        )
        cov_rows = (await session.execute(cov_stmt)).all()
        print(f"Found {len(cov_rows)} BDC fiscal year(s) in DB.")
        if not dry_run:
            for cr in cov_rows:
                yr = int(cr.yr)
                cnt = int(cr.cnt or 0)
                months_cnt = int(cr.months_cnt or 0)
                status = "complete" if (cnt > 0 and months_cnt >= 1) else "partial"
                await record_source_coverage(
                    session,
                    source_family="bdc_results",
                    fiscal_year=yr,
                    pages_fetched=max(1, cnt // 20),
                    pages_failed=0,
                    records_collected=cnt,
                    coverage_status=status,
                    date_min=cr.dmin,
                    date_max=cr.dmax,
                    notes="Synced directly from existing PostgreSQL awards table.",
                )
            await session.commit()

        # 2) Backfill / re-evaluate stale non-manual awards with LineItem provenance
        stats = await sync_art91_awards(session, dry_run=dry_run, force=force, mappings=mappings)
        print(f"Awards needing DB+YAML Art. 91 sync: {stats['total_candidates']} (processed={stats['processed']})")

    if not dry_run:
        try:
            from src.core.redis_bus import invalidate_radar_caches
            cleared = await invalidate_radar_caches()
            print(f"Invalidated {cleared} Radar cache key(s).")
        except Exception:
            pass
    print("Art. 91 DB+YAML sync complete.")
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="only inspect counts without writing")
    ap.add_argument("--force", action="store_true", help="re-evaluate all non-manual awards regardless of version")
    args = ap.parse_args()
    asyncio.run(main(dry_run=args.dry_run, force=args.force))
