#!/usr/bin/env python3
"""Blueprint v3 Phase A containment script (A-1 & A-3).

Idempotently:
1. Marks legacy AO `ai_analysis_runs` rows as `verification_status='LEGACY_UNVERIFIED'`
   and `publication_status='REVIEW_REQUIRED'` without deleting historical records.
2. Optionally (`--fix-config`) clears the global `ao_award_regime='mieux_disant'` override
   and updates `gemini-3.5-flash-lite` pricing to the verified 2026-12-28 rates ($0.30/$2.50).

Usage:
  python scripts/backfill_legacy_ao_status.py --dry-run
  python scripts/backfill_legacy_ao_status.py --portal-ids 10000978150 10001047944 --fix-config
  python scripts/backfill_legacy_ao_status.py --all-ao --fix-config
"""

from __future__ import annotations

import argparse
import asyncio
from typing import List, Optional

from sqlalchemy import select, text, update

from src.database.session import async_session_factory
from src.engine.ai_runner import merge_runtime_config
from src.models.ai_auto import AiAnalysisRun, AiRuntimeConfig, DEFAULT_AI_RUNTIME_CONFIG


async def run_containment(
    *,
    portal_ids: Optional[List[int]],
    all_ao: bool,
    fix_config: bool,
    dry_run: bool,
) -> None:
    async with async_session_factory() as session:
        await session.execute(text("SET LOCAL app.is_platform_admin = 'true'"))

        stmt = select(AiAnalysisRun)
        if portal_ids:
            stmt = stmt.where(AiAnalysisRun.portal_id.in_(portal_ids))
        elif all_ao:
            stmt = stmt.where(AiAnalysisRun.source_type == "ao")
        else:
            stmt = stmt.where(AiAnalysisRun.portal_id.in_([10000978150, 10001047944, 10001058064, 10001068769]))

        rows = (await session.execute(stmt)).scalars().all()
        to_update = [
            r for r in rows
            if getattr(r, "verification_status", None) != "LEGACY_UNVERIFIED"
            or getattr(r, "publication_status", None) != "REVIEW_REQUIRED"
        ]
        print(f"Found {len(rows)} matching run(s); {len(to_update)} require LEGACY_UNVERIFIED / REVIEW_REQUIRED marking.")
        for r in to_update:
            print(
                f"  - run={r.id} portal_id={r.portal_id} source={r.source_type} "
                f"old=({getattr(r, 'publication_status', '?')}, {getattr(r, 'verification_status', '?')})"
            )

        if not dry_run and to_update:
            ids = [r.id for r in to_update]
            await session.execute(
                update(AiAnalysisRun)
                .where(AiAnalysisRun.id.in_(ids))
                .values(
                    verification_status="LEGACY_UNVERIFIED",
                    publication_status="REVIEW_REQUIRED",
                )
            )
            print(f"Updated {len(ids)} run(s).")

        if fix_config:
            cfg_row = (
                await session.execute(select(AiRuntimeConfig).where(AiRuntimeConfig.id == "default"))
            ).scalar_one_or_none()
            if cfg_row is not None:
                cur = dict(cfg_row.config_json or {})
                print(
                    f"Config before: ao_award_regime={cur.get('ao_award_regime')!r}, "
                    f"3.5-flash-lite in/out={(cur.get('price_in_per_1m') or {}).get('gemini-3.5-flash-lite')}/"
                    f"{(cur.get('price_out_per_1m') or {}).get('gemini-3.5-flash-lite')}, "
                    f"pricing_table_version={cur.get('pricing_table_version')!r}"
                )
                cur["ao_award_regime"] = "unknown"
                cur["pricing_table_version"] = DEFAULT_AI_RUNTIME_CONFIG["pricing_table_version"]
                p_in = dict(cur.get("price_in_per_1m") or {})
                p_out = dict(cur.get("price_out_per_1m") or {})
                p_in["gemini-3.5-flash-lite"] = 0.30
                p_out["gemini-3.5-flash-lite"] = 2.50
                cur["price_in_per_1m"] = p_in
                cur["price_out_per_1m"] = p_out
                merged = merge_runtime_config(cur)
                if not dry_run:
                    cfg_row.config_json = merged
                    cfg_row.updated_by_email = "blueprint-v3-containment"
                    print("Updated ai_runtime_config ('default').")
                else:
                    print("Dry-run: would set ao_award_regime='unknown' and gemini-3.5-flash-lite=0.30/2.50.")
            else:
                print("No ai_runtime_config 'default' row found (defaults already fixed in code).")

        if dry_run:
            await session.rollback()
            print("Dry-run complete — no changes committed.")
        else:
            await session.commit()
            print("Containment changes committed.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Blueprint v3 Phase A containment backfill.")
    parser.add_argument("--portal-ids", nargs="*", type=int, default=None)
    parser.add_argument("--all-ao", action="store_true")
    parser.add_argument("--fix-config", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    asyncio.run(
        run_containment(
            portal_ids=args.portal_ids,
            all_ao=args.all_ao,
            fix_config=args.fix_config,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    main()
