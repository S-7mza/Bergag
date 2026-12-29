"""One-shot batched backfill for precomputed BDC caution columns on `tenders`.

Usage:
    python scripts/backfill_bdc_caution_cols.py          # dry-run count
    python scripts/backfill_bdc_caution_cols.py --apply  # batched update
"""

from __future__ import annotations

import argparse
import asyncio
import time
from typing import List, Tuple

from sqlalchemy import text

from src.database.session import async_session_factory
from src.engine.bdc_timing_analytics import extract_bdc_caution_fields


async def backfill(*, apply: bool = False, batch_size: int = 1000) -> dict:
    t0 = time.perf_counter()
    updated = 0
    cautions = 0
    async with async_session_factory() as session:
        todo_rows = (
            await session.execute(
                text(
                    "SELECT portal_id FROM tenders "
                    "WHERE lower(COALESCE(source_type, 'bdc')) = 'bdc' "
                    "  AND bdc_deposit_status IS NULL "
                    "ORDER BY portal_id ASC"
                )
            )
        ).scalars().all()
        total = len(todo_rows)
        if not apply or total == 0:
            return {"total_pending": total, "updated": 0, "cautions": 0, "elapsed_s": round(time.perf_counter() - t0, 2)}

        conn = await session.connection()
        for start in range(0, total, batch_size):
            chunk = [int(p) for p in todo_rows[start : start + batch_size]]
            raw_res = await conn.exec_driver_sql(
                """
                SELECT DISTINCT ON (portal_id) portal_id,
                       CASE WHEN POSITION('Garanties exig' IN html_content) > 0
                            THEN SUBSTR(html_content, POSITION('Garanties exig' IN html_content), 1100)
                            ELSE '' END AS g_raw
                FROM raw_ingestion_log
                WHERE page_type = 'detail' AND portal_id = ANY($1)
                ORDER BY portal_id, fetched_at DESC
                """,
                (chunk,),
            )
            snippet_by_pid = {int(pid): (g or "") for pid, g in raw_res.fetchall()}
            updates: List[Tuple] = []
            for pid in chunk:
                if pid not in snippet_by_pid:
                    continue
                cf = extract_bdc_caution_fields(snippet_by_pid[pid])
                if cf["bdc_deposit_status"] == "bank_deposit":
                    cautions += 1
                updates.append((
                    pid,
                    cf["bdc_deposit_status"],
                    cf["bdc_deposit_amount"],
                    cf["bdc_delivery_channel"],
                    cf["bdc_basis_hint"],
                    cf["bdc_enforcement_type"],
                    cf["bdc_garantie_excerpt"],
                ))
            if updates:
                await conn.exec_driver_sql(
                    """
                    UPDATE tenders AS t SET
                        bdc_deposit_status = v.d_stat,
                        bdc_deposit_amount = v.d_amt,
                        bdc_delivery_channel = v.d_ch,
                        bdc_basis_hint = v.d_basis,
                        bdc_enforcement_type = v.d_enf,
                        bdc_garantie_excerpt = v.d_exc
                    FROM (
                        SELECT * FROM unnest(
                            $1::bigint[], $2::varchar[], $3::varchar[], $4::varchar[],
                            $5::varchar[], $6::varchar[], $7::varchar[]
                        ) AS u(portal_id, d_stat, d_amt, d_ch, d_basis, d_enf, d_exc)
                    ) AS v
                    WHERE t.portal_id = v.portal_id
                    """,
                    (
                        [u[0] for u in updates],
                        [u[1] for u in updates],
                        [u[2] for u in updates],
                        [u[3] for u in updates],
                        [u[4] for u in updates],
                        [u[5] for u in updates],
                        [u[6] for u in updates],
                    ),
                )
                updated += len(updates)
                await session.commit()
                conn = await session.connection()

    return {
        "total_pending": total,
        "updated": updated,
        "cautions": cautions,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="Write backfilled caution columns to tenders")
    ap.add_argument("--batch-size", type=int, default=1000)
    args = ap.parse_args()
    res = asyncio.run(backfill(apply=args.apply, batch_size=max(100, args.batch_size)))
    print(res)


if __name__ == "__main__":
    main()
