"""Backfill / refresh Award sector provenance & winner_key with Tender + LineItem context.

Preserves `Award.sector_source == 'manual'` rows permanently so human corrections
from Radar/Admin are never overwritten when YAML versions bump or `--all` is run.

Usage (from repo root):
    python scripts/backfill_award_enrichment.py            # un-enriched or stale rows
    python scripts/backfill_award_enrichment.py --all      # force all non-manual rows
    python scripts/backfill_award_enrichment.py --dry-run  # count only, no writes
"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import and_, func, or_, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.art91_mapping import build_art91_text_bundle  # noqa: E402
from src.engine.award_enrichment import compute_award_enrichment  # noqa: E402
from src.engine.competitor_radar import UNCLASSIFIED_SECTOR_SLUG, sector_catalog_version  # noqa: E402
from src.models.tender import Award, LineItem, Tender  # noqa: E402

BATCH = 1500


async def backfill_sector_awards(
    session: AsyncSession,
    *,
    dry_run: bool = False,
    force: bool = False,
    batch_size: int = BATCH,
    progress_cb: Any = None,
) -> Dict[str, Any]:
    """
    Re-enriches eligible non-manual `Award` rows using `title_raw`, linked `Tender.main_category`,
    linked `LineItem` bordereaux, and `legal_nature_code`.
    """
    async def _emit(pct: int, stage: str, processed: int = 0, total_rows: int = 0) -> None:
        if progress_cb is not None:
            await progress_cb({
                "type": "progress",
                "pct": pct,
                "stage": stage,
                "scanned": processed,
                "total": total_rows,
            })

    version = sector_catalog_version()
    not_manual = func.coalesce(Award.sector_source, "") != "manual"
    stale = and_(
        not_manual,
        or_(
            Award.sector_slug.is_(None),
            Award.sector_version.is_(None),
            Award.sector_version != version,
            Award.sector_source.is_(None),
            Award.sector_match_status.is_(None),
            and_(Award.winner_key.is_(None), Award.winner_name != ""),
        ),
    )
    where = not_manual if force else stale

    await _emit(4, f"Comptage des attributions à synchroniser (catalogue {version})...")
    total = int((await session.execute(select(func.count(Award.id)).where(where))).scalar() or 0)
    stats: Dict[str, Any] = {
        "sector_version": version,
        "total_candidates": total,
        "processed": 0,
        "accepted": 0,
        "review_flagged": 0,
        "unresolved": 0,
        "annexe4_assisted": 0,
    }
    if dry_run or total == 0:
        return stats

    await _emit(
        8,
        f"{total:,} attribution(s) à mettre à jour vers {version}...".replace(",", " "),
        processed=0,
        total_rows=total,
    )

    last_id = None
    while True:
        stmt = (
            select(
                Award.id,
                Award.tender_id,
                Award.title_raw,
                Award.winner_name,
                Award.legal_nature_code,
                Tender.main_category,
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(where)
            .order_by(Award.id)
            .limit(batch_size)
        )
        if last_id is not None:
            stmt = stmt.where(Award.id > last_id)

        rows = (await session.execute(stmt)).all()
        if not rows:
            break

        batch_tids = sorted({int(r.tender_id) for r in rows if isinstance(getattr(r, "tender_id", None), int)})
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
                    ds = str(des or "").strip()
                    ss = str(spec or "").strip()
                    if ds or ss:
                        line_items_by_tid.setdefault(int(tid), []).append((ds, ss))

        for row in rows:
            tid_int = int(row.tender_id) if isinstance(getattr(row, "tender_id", None), int) else None
            bundle = build_art91_text_bundle(
                row.title_raw,
                line_items_by_tid.get(tid_int) if tid_int is not None else None,
            )
            vals = compute_award_enrichment(
                bundle["title_text"] or row.title_raw,
                row.winner_name,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
                main_category=getattr(row, "main_category", None),
                legal_nature_code=getattr(row, "legal_nature_code", None),
            )
            await session.execute(update(Award).where(Award.id == row.id).values(**vals))
            stats["processed"] += 1
            if vals["sector_slug"] == UNCLASSIFIED_SECTOR_SLUG or vals["sector_match_status"] == "unresolved":
                stats["unresolved"] += 1
            elif vals["sector_match_status"] == "review":
                stats["review_flagged"] += 1
            else:
                stats["accepted"] += 1
            if str(vals.get("sector_source") or "").startswith(("hybrid_a4", "annexe4_fallback")):
                stats["annexe4_assisted"] += 1

        await session.commit()
        last_id = rows[-1].id
        pct = min(96, 8 + round((stats["processed"] / max(1, total)) * 88))
        await _emit(
            pct,
            f"Secteurs DB : {stats['processed']:,} / {total:,} ({stats['accepted']:,} classées)...".replace(",", " "),
            processed=stats["processed"],
            total_rows=total,
        )
        await asyncio.sleep(0)

    return stats


async def main(force_all: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    async with async_session_factory() as session:
        stats = await backfill_sector_awards(session, dry_run=dry_run, force=force_all)
    print(f"Sector catalog version: {stats['sector_version']}")
    print(f"Candidates: {stats['total_candidates']} | Processed: {stats['processed']}")
    if not dry_run and stats["processed"] > 0:
        print(
            f"Summary: accepted={stats['accepted']}, review={stats['review_flagged']}, "
            f"unresolved={stats['unresolved']}, annexe4_assisted={stats['annexe4_assisted']}"
        )
        try:
            from src.core.redis_bus import invalidate_radar_caches

            cleared = await invalidate_radar_caches()
            print(f"Invalidated {cleared} Radar cache key(s).")
        except Exception:
            pass
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="re-enrich all non-manual awards")
    ap.add_argument("--dry-run", action="store_true", help="only count rows to process")
    args = ap.parse_args()
    asyncio.run(main(force_all=args.all, dry_run=args.dry_run))
