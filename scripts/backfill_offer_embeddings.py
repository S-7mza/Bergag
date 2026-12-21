"""Idempotent backfill CLI for pgvector Vector(768) embeddings on public tenders & awards.

Usage (on production / PostgreSQL after `alembic upgrade head`):
    python scripts/backfill_offer_embeddings.py --table both --batch-size 64
    python scripts/backfill_offer_embeddings.py --table awards --limit 500 --dry-run
    python scripts/backfill_offer_embeddings.py --table tenders --force

Only embeds PUBLIC procurement metadata (title, category, prestation_type, public line items).
Never reads or embeds tenant-private pricing, margins, CVs, or user uploads.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text

from src.database.session import async_session_factory
from src.engine.embeddings import (
    EMBEDDING_MODEL,
    build_award_embed_text,
    build_tender_embed_text,
    embed_texts_async,
    upsert_award_embedding,
    upsert_tender_embedding,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_embeddings")


async def _backfill_tenders(batch_size: int, limit: int, force: bool, dry_run: bool) -> int:
    where_clause = "TRUE" if force else "t.embedding IS NULL"
    processed = 0
    last_pid = 0
    while True:
        remaining = limit - processed if limit > 0 else batch_size
        if remaining <= 0:
            break
        cur_batch = min(batch_size, remaining)
        async with async_session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        f"""
                        SELECT t.portal_id, t.title, t.main_category, t.prestation_type
                        FROM tenders t
                        WHERE {where_clause} AND t.portal_id > :last_pid
                        ORDER BY t.portal_id ASC
                        LIMIT :lim
                        """
                    ),
                    {"last_pid": last_pid, "lim": cur_batch},
                )
            ).all()
            if not rows:
                break

            pids = [int(r[0]) for r in rows]
            li_rows = (
                await session.execute(
                    text(
                        """
                        SELECT tender_id, designation
                        FROM line_items
                        WHERE tender_id = ANY(:pids)
                        ORDER BY tender_id ASC, item_order ASC
                        """
                    ),
                    {"pids": pids},
                )
            ).all()
            items_by_pid: dict[int, List[str]] = {}
            for tid, desig in li_rows:
                lst = items_by_pid.setdefault(int(tid), [])
                if len(lst) < 6 and desig:
                    lst.append(str(desig))

            payload: List[Tuple[int, str]] = [
                (
                    int(r[0]),
                    build_tender_embed_text(
                        title=str(r[1] or ""),
                        category=r[2],
                        prestation_type=r[3],
                        line_item_titles=items_by_pid.get(int(r[0])),
                    ),
                )
                for r in rows
            ]
            last_pid = pids[-1]

            if dry_run:
                logger.info("[DRY-RUN] tenders batch=%d last_pid=%d sample=%r", len(payload), last_pid, payload[0][1][:90])
                processed += len(payload)
                continue

            vecs = await embed_texts_async([p[1] for p in payload], task_type="RETRIEVAL_DOCUMENT")
            for (pid, _), vec in zip(payload, vecs):
                await upsert_tender_embedding(session, pid, vec, model=EMBEDDING_MODEL)
            await session.commit()
            processed += len(payload)
            logger.info("Embedded %d tenders (total=%d, last_pid=%d)", len(payload), processed, last_pid)
    return processed


async def _backfill_awards(batch_size: int, limit: int, force: bool, dry_run: bool) -> int:
    where_clause = "TRUE" if force else "embedding IS NULL"
    processed = 0
    offset = 0
    while True:
        remaining = limit - processed if limit > 0 else batch_size
        if remaining <= 0:
            break
        cur_batch = min(batch_size, remaining)
        async with async_session_factory() as session:
            # When not forcing, updated rows leave `embedding IS NULL`, so always read from offset 0.
            cur_offset = offset if force else 0
            rows = (
                await session.execute(
                    text(
                        f"""
                        SELECT id::text, title_raw, sector_slug, legal_nature_code
                        FROM awards
                        WHERE {where_clause} AND status = 'Attribué'
                        ORDER BY published_at DESC, id ASC
                        OFFSET :off LIMIT :lim
                        """
                    ),
                    {"off": cur_offset, "lim": cur_batch},
                )
            ).all()
            if not rows:
                break

            payload: List[Tuple[str, str]] = [
                (
                    str(r[0]),
                    build_award_embed_text(
                        title_raw=str(r[1] or ""),
                        sector_slug=r[2],
                        legal_nature_code=r[3],
                    ),
                )
                for r in rows
            ]
            if force:
                offset += len(payload)

            if dry_run:
                logger.info("[DRY-RUN] awards batch=%d sample=%r", len(payload), payload[0][1][:90])
                processed += len(payload)
                offset += len(payload) if not force else 0
                continue

            vecs = await embed_texts_async([p[1] for p in payload], task_type="RETRIEVAL_DOCUMENT")
            for (aid, _), vec in zip(payload, vecs):
                await upsert_award_embedding(session, aid, vec, model=EMBEDDING_MODEL)
            await session.commit()
            processed += len(payload)
            logger.info("Embedded %d awards (total=%d)", len(payload), processed)
    return processed


async def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill pgvector Vector(768) embeddings for tenders & awards.")
    parser.add_argument("--table", choices=("tenders", "awards", "both"), default="both")
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--limit", type=int, default=0, help="0 = no cap")
    parser.add_argument("--force", action="store_true", help="Recompute existing embeddings")
    parser.add_argument("--dry-run", action="store_true", help="Inspect counts and samples without calling API")
    args = parser.parse_args()

    total_t = total_a = 0
    if args.table in ("tenders", "both"):
        total_t = await _backfill_tenders(args.batch_size, args.limit, args.force, args.dry_run)
    if args.table in ("awards", "both"):
        total_a = await _backfill_awards(args.batch_size, args.limit, args.force, args.dry_run)
    logger.info("Done: tenders=%d awards=%d dry_run=%s", total_t, total_a, args.dry_run)


if __name__ == "__main__":
    asyncio.run(main())
