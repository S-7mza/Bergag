"""Zero-portal-traffic backfill: index & auto-embed cached `data/attachments/tender_*.zip` into `dce_chunks`.

Usage:
    python scripts/index_cached_attachments.py
    python scripts/index_cached_attachments.py --limit 50
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.agent.dce_store import index_cached_tender_into_dce_chunks  # noqa: E402
from src.models.tenant import DEFAULT_TENANT_ID  # noqa: E402

_ZIP_RE = re.compile(r"^tender_(\d+)\.zip$")


async def run(args: argparse.Namespace) -> None:
    t0 = time.monotonic()
    cache_dir = ROOT / "data" / "attachments"
    if not cache_dir.is_dir():
        print(f"[index-cached] directory not found: {cache_dir}", flush=True)
        return

    all_pids = sorted(
        int(m.group(1))
        for p in cache_dir.iterdir()
        if p.is_file() and (m := _ZIP_RE.match(p.name))
    )
    async with async_session_factory() as s:
        already = set(
            (await s.execute(text("SELECT DISTINCT portal_id FROM dce_chunks WHERE tenant_id = :tid"), {"tid": str(DEFAULT_TENANT_ID)})).scalars().all()
        )
    pending = [pid for pid in all_pids if pid not in already]
    if args.limit > 0:
        pending = pending[: args.limit]

    print(f"[index-cached] disk_zips={len(all_pids)} already_indexed={len(already)} pending={len(pending)}", flush=True)
    ok_tenders = 0
    total_chunks = 0
    for pid in pending:
        try:
            async with async_session_factory() as s:
                n = await index_cached_tender_into_dce_chunks(s, portal_id=pid, tenant_id=DEFAULT_TENANT_ID, auto_commit=True)
            if n > 0:
                ok_tenders += 1
                total_chunks += n
            print(f"[index-cached] #{pid}: +{n} chunks", flush=True)
        except Exception as exc:
            print(f"[index-cached] #{pid}: ERROR {type(exc).__name__}: {str(exc)[:140]}", flush=True)

    print(
        f"[index-cached] DONE tenders_indexed={ok_tenders} chunks_added={total_chunks} elapsed={time.monotonic() - t0:.1f}s",
        flush=True,
    )


def main() -> None:
    p = argparse.ArgumentParser(description="Index cached attachment ZIPs into dce_chunks")
    p.add_argument("--limit", type=int, default=0, help="Optional max tenders to index (0 = all)")
    run_args = p.parse_args()
    asyncio.run(run(run_args))


if __name__ == "__main__":
    main()
