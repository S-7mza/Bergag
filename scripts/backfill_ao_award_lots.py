"""Zero-LLM backfill: populate `ao_award_lots` from existing `ao_jal_extractions`.

Usage (inside mp_web):
  python -u scripts/backfill_ao_award_lots.py --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
from typing import Dict

from sqlalchemy import desc, select, text

from src.database.session import async_session_factory
from src.ingestion.ao.award_lots import sync_ao_award_lots
from src.models.tender import AoJalExtraction, Award


async def backfill_lots(*, apply_db: bool = False) -> Dict[str, int]:
    stats = {
        "extractions_scanned": 0,
        "aos_with_lots": 0,
        "lot_rows_synced": 0,
        "missing_awards": 0,
    }
    async with async_session_factory() as s:
        # Take the latest archive row per tender_id
        rows = (
            await s.execute(
                select(AoJalExtraction).order_by(AoJalExtraction.tender_id.asc(), desc(AoJalExtraction.created_at))
            )
        ).scalars().all()
        seen_tids = set()
        latest_exts = []
        for er in rows:
            if er.tender_id in seen_tids:
                continue
            seen_tids.add(er.tender_id)
            latest_exts.append(er)

        for er in latest_exts:
            stats["extractions_scanned"] += 1
            raw_lots = (er.raw_json or {}).get("lots") if isinstance(er.raw_json, dict) else None
            if not isinstance(raw_lots, list) or not raw_lots:
                continue
            aw = (
                await s.execute(
                    select(Award).where(
                        Award.tender_id == er.tender_id,
                        Award.compound_ref_key.like("AO:%"),
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if aw is None:
                stats["missing_awards"] += 1
                continue
            if apply_db:
                n = await sync_ao_award_lots(
                    s,
                    award_id=aw.id,
                    tender_id=er.tender_id,
                    jal_extraction_id=er.id,
                    raw_json=er.raw_json,
                    source_url=er.source_url,
                    award_date=er.award_date,
                )
                if n:
                    stats["aos_with_lots"] += 1
                    stats["lot_rows_synced"] += n
            else:
                stats["aos_with_lots"] += 1
                stats["lot_rows_synced"] += len(raw_lots)

        if apply_db:
            await s.commit()
            try:
                await s.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_entity_search_index"))
                await s.commit()
            except Exception as exc:
                print(f"[warn] matview refresh fallback: {exc}")
                await s.rollback()
                await s.execute(text("REFRESH MATERIALIZED VIEW mv_entity_search_index"))
                await s.commit()

    if apply_db:
        from src.core.redis_bus import invalidate_radar_caches
        await invalidate_radar_caches()
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill ao_award_lots from ao_jal_extractions (0 LLM calls)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    res = asyncio.run(backfill_lots(apply_db=args.apply))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
