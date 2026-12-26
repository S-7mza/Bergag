"""Resumable CLI script to backfill `awards.embedding` (768-dim L2-normalized vectors).

Examples:
    python scripts/backfill_award_embeddings.py --source-category ao_attribution --max-rows 500
    python scripts/backfill_award_embeddings.py --min-published-at 2026-01-01 --priced-only --max-rows 95000
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.database.session import async_session_factory  # noqa: E402
from src.engine.embeddings import embed_missing_offers_incremental  # noqa: E402


async def run(args: argparse.Namespace) -> None:
    t0 = time.monotonic()
    total = 0
    empty_retries = 0
    while total < args.max_rows:
        step = min(args.chunk_size, args.max_rows - total)
        res = await embed_missing_offers_incremental(
            async_session_factory,
            max_tenders=0,
            max_awards=step,
            batch_size=args.batch_size,
            award_source_category=args.source_category or None,
            award_min_published_at=args.min_published_at or None,
            award_priced_only=bool(args.priced_only),
        )
        n = int(res.get("awards") or 0)
        total += n
        elapsed = time.monotonic() - t0
        rate = total / elapsed if elapsed > 0 else 0.0
        print(
            f"[awards-backfill] batch={n} total={total} elapsed={elapsed:.1f}s rate={rate:.1f}/s skipped={res.get('skipped')}",
            flush=True,
        )
        if res.get("skipped"):
            break
        if n == 0:
            empty_retries += 1
            if empty_retries >= 3:
                break
            await asyncio.sleep(3)
        else:
            empty_retries = 0
    print(f"[awards-backfill] DONE total_embedded={total} elapsed={time.monotonic() - t0:.1f}s", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="Resumable awards.embedding backfill")
    p.add_argument("--source-category", default="", help="Optional filter e.g. ao_attribution")
    p.add_argument("--min-published-at", default="", help="Optional ISO date filter e.g. 2026-01-01")
    p.add_argument("--priced-only", action="store_true", help="Only embed awards with amount_ttc > 0")
    p.add_argument("--batch-size", type=int, default=64)
    p.add_argument("--chunk-size", type=int, default=320)
    p.add_argument("--max-rows", type=int, default=100000)
    args = p.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
