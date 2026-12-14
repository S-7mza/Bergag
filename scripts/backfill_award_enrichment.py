"""Backfill / refresh Award.sector_slug, sector_confidence, sector_version and winner_key.

Usage (from repo root):
    python scripts/backfill_award_enrichment.py            # only rows never enriched or with a stale catalog version
    python scripts/backfill_award_enrichment.py --all      # force every row
    python scripts/backfill_award_enrichment.py --dry-run  # report only, no writes

Run it after `alembic upgrade head` and again whenever the YAML sector keywords change.
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, or_, select, update  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.award_enrichment import compute_award_enrichment  # noqa: E402
from src.engine.competitor_radar import sector_catalog_version  # noqa: E402
from src.models.tender import Award  # noqa: E402

BATCH = 2000


async def main(force_all: bool, dry_run: bool) -> None:
    version = sector_catalog_version()
    print(f"Sector catalog version: {version}")
    async with async_session_factory() as session:
        stale = or_(Award.sector_slug.is_(None), Award.sector_version.is_(None), Award.sector_version != version, Award.winner_key.is_(None) & (Award.winner_name != ""))
        where = None if force_all else stale
        count_stmt = select(func.count(Award.id))
        if where is not None:
            count_stmt = count_stmt.where(where)
        total = (await session.execute(count_stmt)).scalar_one()
        print(f"Rows to process: {total}")
        if dry_run or total == 0:
            return

        processed = 0
        last_id = None
        while True:
            stmt = select(Award.id, Award.title_raw, Award.winner_name).order_by(Award.id).limit(BATCH)
            if where is not None:
                stmt = stmt.where(where)
            if last_id is not None:
                stmt = stmt.where(Award.id > last_id)
            rows = (await session.execute(stmt)).all()
            if not rows:
                break
            for row in rows:
                vals = compute_award_enrichment(row.title_raw, row.winner_name)
                await session.execute(update(Award).where(Award.id == row.id).values(**vals))
            await session.commit()
            processed += len(rows)
            last_id = rows[-1].id
            print(f"  {processed}/{total}")
    try:
        from src.core.redis_bus import invalidate_radar_caches
        cleared = await invalidate_radar_caches()
        print(f"Invalidated {cleared} Radar cache key(s).")
    except Exception:
        pass
    print("Backfill complete.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="re-enrich every award")
    ap.add_argument("--dry-run", action="store_true", help="only count rows to process")
    args = ap.parse_args()
    asyncio.run(main(args.all, args.dry_run))
