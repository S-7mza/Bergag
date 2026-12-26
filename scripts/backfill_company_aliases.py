"""Seed `company_aliases` from BDC gold `awards` names and remap `winner_key` safely.

- Preserves raw `winner_name` verbatim on `awards` and `ao_award_lots` (audit provenance intact).
- Only updates `winner_key` on `awards` and `ao_award_lots` so Competitor Radar rankings,
  YoY deltas, search, and Competitor 360° dossiers unify duplicate cards cleanly.

Usage:
    python scripts/backfill_company_aliases.py            # dry-run (default)
    python scripts/backfill_company_aliases.py --apply    # persist aliases & remap winner_key
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from typing import Dict, List, Set, Tuple

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.database.session import async_session_factory
from src.engine.company_aliases import (
    VERIFIED_SEED_ALIASES,
    clean_display_name,
    is_safe_typo_match,
    strip_maroc_tail,
)
from src.ingestion.utils import company_group_key, is_non_company_winner
from src.models.tender import AoAwardLot, Award, CompanyAlias


async def run(*, apply: bool = False) -> None:
    async with async_session_factory() as s:
        # 1. Load BDC master dictionary
        bdc_rows = (await s.execute(text("""
            SELECT winner_name, sector_slug, count(*) AS cnt
            FROM awards
            WHERE compound_ref_key NOT LIKE 'AO:%'
              AND winner_name IS NOT NULL AND winner_name <> ''
            GROUP BY winner_name, sector_slug
        """))).all()

        key_best: Dict[str, List] = {}  # k -> [best_display_name, best_cnt, total_cnt, set(sectors)]

        for wn, sec, cnt in bdc_rows:
            if is_non_company_winner(wn) or " / " in wn:
                continue
            k = company_group_key(wn)
            if not k or len(k) < 4:
                continue
            sc = sec or "unknown"
            disp = clean_display_name(wn)
            cur = key_best.get(k)
            if cur is None:
                key_best[k] = [disp, cnt, cnt, {sc}]
            else:
                cur[2] += cnt
                cur[3].add(sc)
                if cnt > cur[1]:
                    cur[0] = disp
                    cur[1] = cnt

        no_maroc_idx: Dict[str, Set[str]] = defaultdict(set)
        sector_prefix_keys: Dict[Tuple[str, str], List[Tuple[str, str, int]]] = defaultdict(list)
        for k, (best_name, _, tot_cnt, secs) in key_best.items():
            nm = strip_maroc_tail(k)
            if nm != k and len(nm) >= 6:
                no_maroc_idx[nm].add(k)
            if len(k) >= 2:
                pref = k[:2]
                for sc in secs:
                    sector_prefix_keys[(sc, pref)].append((k, best_name, tot_cnt))

        # alias_key -> (canonical_key, canonical_name, match_source, confidence, sector_slug)
        aliases: Dict[str, Tuple[str, str, str, float, str]] = {}

        # Seed verified explicit aliases first
        for ak, ck, cn, sc in VERIFIED_SEED_ALIASES:
            if ck in key_best:
                aliases[ak] = (ck, key_best[ck][0], "verified_alias", 1.0, sc)
            else:
                aliases[ak] = (ck, cn, "verified_alias", 1.0, sc)

        # 2. Match AO lot names -> BDC gold master
        ao_rows = (await s.execute(text("""
            SELECT l.winner_name, a.sector_slug, count(*) AS cnt
            FROM ao_award_lots l
            JOIN awards a ON a.id = l.award_id
            WHERE l.winner_name IS NOT NULL AND l.winner_name <> ''
            GROUP BY l.winner_name, a.sector_slug
        """))).all()

        counts: Dict[str, int] = defaultdict(int)
        samples: Dict[str, List[Tuple[str, str, str, float]]] = defaultdict(list)

        for wn, sec, _cnt in ao_rows:
            raw = (wn or "").strip()
            if is_non_company_winner(raw) or " / " in raw:
                continue
            k = company_group_key(raw)
            if not k or len(k) < 4 or k in aliases:
                continue
            if k in key_best:
                continue  # already exact canonical match
            sc = sec or "unknown"

            # Rule A: missing trailing MAROC (unique)
            nm_cands = no_maroc_idx.get(k) or set()
            if len(nm_cands) == 1:
                tk = next(iter(nm_cands))
                aliases[k] = (tk, key_best[tk][0], "missing_maroc", 0.99, sc)
                counts["missing_maroc"] += 1
                samples["missing_maroc"].append((raw, key_best[tk][0], k, 0.99))
                continue

            # Rule B: high-precision same-sector typo match (generic-token stripped, prefix-bucketed!)
            best_sim = 0.0
            best_tk = None
            k_len = len(k)
            for bk, bname, _bcnt in sector_prefix_keys.get((sc, k[:2]), []):
                if abs(len(bk) - k_len) > 3:
                    continue
                ok, sim = is_safe_typo_match(raw, bname)
                if ok and sim > best_sim:
                    best_sim = sim
                    best_tk = bk
            if best_tk is not None:
                aliases[k] = (best_tk, key_best[best_tk][0], "safe_typo", best_sim, sc)
                counts["safe_typo"] += 1
                samples["safe_typo"].append((raw, key_best[best_tk][0], k, best_sim))

        print(f"TOTAL_ALIASES={len(aliases)} | VERIFIED={len(VERIFIED_SEED_ALIASES)} | MISSING_MAROC={counts['missing_maroc']} | SAFE_TYPO={counts['safe_typo']}")
        for cat in ("missing_maroc", "safe_typo"):
            print(f"\n=== {cat.upper()} ({len(samples[cat])} shown) ===")
            for item in samples[cat]:
                print(" ", item)

        if not apply:
            print("\n[DRY-RUN] No changes written. Re-run with --apply to persist.")
            return

        # Persist company_aliases (idempotent upsert)
        for ak, (ck, cn, src, conf, sc) in aliases.items():
            stmt = pg_insert(CompanyAlias).values(
                alias_key=ak,
                canonical_key=ck,
                canonical_name=cn,
                match_source=src,
                confidence=conf,
                sector_slug=sc,
            ).on_conflict_do_update(
                index_elements=["alias_key"],
                set_={
                    "canonical_key": ck,
                    "canonical_name": cn,
                    "match_source": src,
                    "confidence": conf,
                    "sector_slug": sc,
                },
            )
            await s.execute(stmt)

        # Remap winner_key on ao_award_lots and awards (raw winner_name untouched!)
        remapped_lots = 0
        remapped_awards = 0
        for ak, (ck, _cn, _src, _conf, _sc) in aliases.items():
            r_lot = await s.execute(
                update(AoAwardLot)
                .where(AoAwardLot.winner_key == ak)
                .values(winner_key=ck)
            )
            remapped_lots += r_lot.rowcount or 0
            r_aw = await s.execute(
                update(Award)
                .where(Award.winner_key == ak)
                .values(winner_key=ck)
            )
            remapped_awards += r_aw.rowcount or 0

        await s.commit()
        print(f"\n[APPLIED] aliases_upserted={len(aliases)} remapped_lots={remapped_lots} remapped_awards={remapped_awards}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    asyncio.run(run(apply=args.apply))
