#!/usr/bin/env python3
"""Idempotent backfill for `tenders.canonical_tender_id` & `tenders.record_role` (AO Phase 2).

Safe to run while LLM Wave 4 is active: reads AO rows in one query, computes canonical links
in Python, and updates ONLY changed rows in small committed batches (zero deletes, zero locks
on `awards` / `ao_jal_extractions`).

Usage:
  python scripts/backfill_ao_canonical_links.py            # dry-run report only
  python scripts/backfill_ao_canonical_links.py --apply    # commit updates in batches
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple

from sqlalchemy import text

from src.database.session import async_session_factory
from src.ingestion.ao.canonical_linker import AoGroupRow, plan_ao_group_links


async def run(apply: bool = False, batch_size: int = 500) -> Dict[str, object]:
    async with async_session_factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT t.portal_id,
                           t.compound_natural_key,
                           t.title,
                           t.status,
                           t.published_at,
                           t.deadline_at,
                           t.canonical_tender_id,
                           t.record_role,
                           a.winner_name,
                           a.amount_ttc,
                           (a.id IS NOT NULL) AS has_award,
                           EXISTS (SELECT 1 FROM ao_jal_extractions j WHERE j.tender_id = t.portal_id) AS has_jal,
                           EXISTS (SELECT 1 FROM ao_details ad WHERE ad.tender_id = t.portal_id AND ad.dce_status IN ('downloaded', 'parsed')) AS dce_read
                    FROM tenders t
                    LEFT JOIN LATERAL (
                        SELECT id, winner_name, amount_ttc
                        FROM awards aw
                        WHERE aw.tender_id = t.portal_id
                        ORDER BY aw.amount_ttc DESC NULLS LAST
                        LIMIT 1
                    ) a ON TRUE
                    WHERE t.source_type = 'ao'
                    ORDER BY t.compound_natural_key, t.portal_id
                    """
                )
            )
        ).mappings().all()

    groups: Dict[str, List[AoGroupRow]] = defaultdict(list)
    existing: Dict[int, Tuple[Optional[int], Optional[str]]] = {}
    for r in rows:
        pid = int(r["portal_id"])
        ck = str(r["compound_natural_key"] or f"__solo__:{pid}")
        existing[pid] = (
            int(r["canonical_tender_id"]) if r["canonical_tender_id"] is not None else None,
            r["record_role"],
        )
        groups[ck].append(
            AoGroupRow(
                portal_id=pid,
                compound_natural_key=ck,
                title=str(r["title"] or ""),
                status=str(r["status"] or ""),
                published_at=r["published_at"],
                deadline_at=r["deadline_at"],
                winner_name=r["winner_name"],
                amount_ttc=r["amount_ttc"],
                has_award=bool(r["has_award"]),
                has_jal=bool(r["has_jal"]),
                dce_read=bool(r["dce_read"]),
            )
        )

    role_counts: Counter[str] = Counter()
    linked_counts: Counter[str] = Counter()
    updates: List[Dict[str, object]] = []

    for ck, grp in groups.items():
        plan = plan_ao_group_links(grp)
        for pid, (canon_id, role) in plan.items():
            role_counts[role] += 1
            if canon_id is not None:
                linked_counts[role] += 1
            if existing.get(pid) != (canon_id, role):
                updates.append({"pid": pid, "canon_id": canon_id, "role": role})

    print(f"Total AO rows scanned : {len(rows)}")
    print(f"Total groups          : {len(groups)} (multi-row: {sum(1 for g in groups.values() if len(g) > 1)})")
    print(f"Role counts           : {dict(role_counts)}")
    print(f"Linked (deduped) rows : {sum(linked_counts.values())} -> {dict(linked_counts)}")
    print(f"Rows needing update   : {len(updates)}")

    # Print sample check for key reference cases
    sample_pids = (
        10001064209, 10001074421,  # Al Hoceima 50/2026/DSAH pair
        10001024734, 10001024744, 10001024739,  # Es-Semara distinct lots vs infructueux
        10001019955, 10001020329, 10001020337,  # Al Hoceima Audit exact dup + placeholder
        10001063360, 10001075663,  # Tilougguite relaunch rounds
    )
    by_pid = {int(u["pid"]): (u["canon_id"], u["role"]) for u in updates}
    print("\nSample planned links:")
    for pid in sample_pids:
        if pid in existing:
            after = by_pid.get(pid, existing[pid])
            print(f"  {pid}: {existing[pid]} -> {after}")

    stats: Dict[str, object] = {
        "apply": apply,
        "scanned": len(rows),
        "groups": len(groups),
        "roles": dict(role_counts),
        "linked": sum(linked_counts.values()),
        "linked_by_role": dict(linked_counts),
        "needing_update": len(updates),
        "updated": 0,
    }

    if not apply:
        print("\n[DRY RUN] No changes written. Re-run with --apply to persist.")
        return stats

    written = 0
    for i in range(0, len(updates), batch_size):
        chunk = updates[i : i + batch_size]
        async with async_session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE tenders
                    SET canonical_tender_id = :canon_id,
                        record_role = :role
                    WHERE portal_id = :pid
                    """
                ),
                chunk,
            )
            await session.commit()
        written += len(chunk)
        if written % 2500 == 0 or written == len(updates):
            print(f"[APPLY] updated {written}/{len(updates)}")

    stats["updated"] = written
    print(f"\n[DONE] Applied {written} updates.")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill AO canonical_tender_id and record_role")
    parser.add_argument("--apply", action="store_true", help="Write updates to PostgreSQL (default: dry-run)")
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()
    asyncio.run(run(apply=args.apply, batch_size=max(50, args.batch_size)))


if __name__ == "__main__":
    main()
