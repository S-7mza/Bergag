"""Backfill consortium (`GROUPEMENT` / `GPT` / `GROUP` / `GR`) flags, members, keys & `award_participants`.

1. Cleans JSON literal `'null'` -> SQL `NULL` on `ao_award_lots.groupement_members`.
2. Re-parses attributed AO lots + flat AO/BDC consortium awards (raw `winner_name` untouched!).
3. Rebuilds `award_participants` strictly for multi-member consortia (resolving members
   through `company_aliases`) so Competitor Radar shows exact Solo vs Groupement KPIs
   and frequent partners with ZERO double-counting in market totals.

Usage:
    python scripts/backfill_groupements.py            # dry-run (default)
    python scripts/backfill_groupements.py --apply    # persist changes
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List

from sqlalchemy import delete, text, update

from src.database.session import async_session_factory
from src.engine.company_aliases import load_company_alias_map
from src.engine.groupement_parser import parse_consortium
from src.ingestion.utils import company_group_key
from src.models.tender import AoAwardLot, Award, AwardParticipant


def _resolve_member_key(member_name: str, alias_map: Dict[str, Any]) -> str:
    k = company_group_key(member_name) or ""
    if not k:
        return ""
    hit = alias_map.get(k)
    return hit[0] if hit else k


async def run(*, apply: bool = False) -> None:
    async with async_session_factory() as s:
        alias_map = await load_company_alias_map(s)

        # 1. Inspect JSONB literal 'null' rows
        null_lit_cnt = (
            await s.execute(text("SELECT count(*) FROM ao_award_lots WHERE jsonb_typeof(groupement_members) = 'null'"))
        ).scalar() or 0

        # 2. Load attributed AO lots that are flagged or match consortium prefix
        lot_rows = (
            await s.execute(text("""
                SELECT l.id, l.award_id, l.winner_name, l.winner_key, l.is_groupement,
                       l.groupement_members, l.amount_mad, l.tax_basis,
                       a.sector_slug, a.published_at
                FROM ao_award_lots l
                JOIN awards a ON a.id = l.award_id
                WHERE l.lot_status = 'attribue'
                  AND l.winner_name IS NOT NULL AND l.winner_name <> ''
                  AND (
                    l.is_groupement = TRUE
                    OR l.winner_name ~* '(groupement|g\\.?m\\.?e\\.?|g\\.?m\\.?n\\.?t\\.?|g\\.?p\\.?t\\.?|grp|group|gr\\s*[:\\-])'
                    OR l.winner_name ~* '^\\s*(?:st[eé]\\.?\\s+)?gr\\s+(?:st[eé]|soci[eé]t[eé])'
                  )
            """))
        ).all()

        lot_updates: List[Dict[str, Any]] = []
        participant_rows: List[Dict[str, Any]] = []
        lot_newly_flagged = 0
        lot_members_filled = 0
        lot_key_rekeyed = 0

        for row in lot_rows:
            raw = str(row.winner_name or "").strip()
            parsed = parse_consortium(raw, force_flag=bool(row.is_groupement))
            if not parsed.is_consortium:
                continue
            new_key = company_group_key(raw) or (row.winner_key or "")
            new_members = parsed.members if len(parsed.members) >= 2 else None
            changed = False
            if not row.is_groupement:
                lot_newly_flagged += 1
                changed = True
            if new_members and not isinstance(row.groupement_members, list):
                lot_members_filled += 1
                changed = True
            elif new_members and row.groupement_members != new_members:
                changed = True
            if new_key and new_key != (row.winner_key or ""):
                lot_key_rekeyed += 1
                changed = True
            if changed:
                lot_updates.append({
                    "id": row.id,
                    "is_groupement": True,
                    "groupement_members": new_members,
                    "winner_key": new_key,
                })

            if len(parsed.members) >= 2:
                n = len(parsed.members)
                amt = Decimal(str(row.amount_mad)) if row.amount_mad is not None and row.amount_mad > 0 else None
                share = (amt / Decimal(n)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if amt is not None else None
                mand_key = _resolve_member_key(parsed.mandataire, alias_map) if parsed.mandataire else None
                seen_mk = set()
                for m_name in parsed.members:
                    mk = _resolve_member_key(m_name, alias_map)
                    if not mk or mk in seen_mk:
                        continue
                    seen_mk.add(mk)
                    participant_rows.append({
                        "id": uuid.uuid4(),
                        "award_id": row.award_id,
                        "ao_award_lot_id": row.id,
                        "canonical_key": mk,
                        "raw_member_name": m_name,
                        "consortium_key": new_key,
                        "role": "mandataire" if mand_key and mk == mand_key else "membre",
                        "member_count": n,
                        "full_contract_mad": amt,
                        "split_share_mad": share,
                        "tax_basis": row.tax_basis or "unknown",
                        "sector_slug": row.sector_slug,
                        "source_type": "ao",
                        "published_at": row.published_at,
                    })

        # 3. Flat awards WITHOUT attributed lots (both AO and BDC)
        flat_rows = (
            await s.execute(text("""
                SELECT a.id, a.compound_ref_key, a.winner_name, a.winner_key,
                       a.amount_ttc, a.sector_slug, a.published_at
                FROM awards a
                WHERE a.status = 'Attribué'
                  AND a.winner_name IS NOT NULL AND a.winner_name <> ''
                  AND a.winner_name NOT LIKE '% / %'
                  AND (
                    a.winner_name ~* '(groupement|g\\.?m\\.?e\\.?|g\\.?m\\.?n\\.?t\\.?|g\\.?p\\.?t\\.?|grp|group|gr\\s*[:\\-])'
                    OR a.winner_name ~* '^\\s*(?:st[eé]\\.?\\s+)?gr\\s+(?:st[eé]|soci[eé]t[eé])'
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM ao_award_lots l
                    WHERE l.award_id = a.id AND l.lot_status = 'attribue'
                  )
            """))
        ).all()

        # Also catch flat AO rows with " / " that ARE prefixed with a consortium marker!
        flat_slash_cons = (
            await s.execute(text("""
                SELECT a.id, a.compound_ref_key, a.winner_name, a.winner_key,
                       a.amount_ttc, a.sector_slug, a.published_at
                FROM awards a
                WHERE a.status = 'Attribué'
                  AND a.winner_name IS NOT NULL AND a.winner_name <> ''
                  AND a.winner_name LIKE '% / %'
                  AND a.winner_name ~* '^\\s*(?:(?:la\\s+)?st[eé]\\.?\\s+)?(?:groupement|g\\.?m\\.?e\\.?|g\\.?m\\.?n\\.?t\\.?|g\\.?p\\.?t\\.?|grp|group|gr\\s*[:\\-])'
                  AND NOT EXISTS (
                    SELECT 1 FROM ao_award_lots l
                    WHERE l.award_id = a.id AND l.lot_status = 'attribue'
                  )
            """))
        ).all()

        flat_award_updates: List[Dict[str, Any]] = []
        flat_consortium_cnt = 0
        for row in list(flat_rows) + list(flat_slash_cons):
            raw = str(row.winner_name or "").strip()
            parsed = parse_consortium(raw)
            if not parsed.is_consortium or len(parsed.members) < 2:
                continue
            flat_consortium_cnt += 1
            new_key = company_group_key(raw) or (row.winner_key or "")
            if new_key and new_key != (row.winner_key or ""):
                flat_award_updates.append({"id": row.id, "winner_key": new_key})
            n = len(parsed.members)
            amt = Decimal(str(row.amount_ttc)) if row.amount_ttc is not None and row.amount_ttc > 0 else None
            share = (amt / Decimal(n)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if amt is not None else None
            mand_key = _resolve_member_key(parsed.mandataire, alias_map) if parsed.mandataire else None
            src_t = "ao" if str(row.compound_ref_key or "").startswith("AO:") else "bdc"
            seen_mk = set()
            for m_name in parsed.members:
                mk = _resolve_member_key(m_name, alias_map)
                if not mk or mk in seen_mk:
                    continue
                seen_mk.add(mk)
                participant_rows.append({
                    "id": uuid.uuid4(),
                    "award_id": row.id,
                    "ao_award_lot_id": None,
                    "canonical_key": mk,
                    "raw_member_name": m_name,
                    "consortium_key": new_key,
                    "role": "mandataire" if mand_key and mk == mand_key else "membre",
                    "member_count": n,
                    "full_contract_mad": amt,
                    "split_share_mad": share,
                    "tax_basis": "ttc" if amt is not None else "unknown",
                    "sector_slug": row.sector_slug,
                    "source_type": src_t,
                    "published_at": row.published_at,
                })

        print(f"JSONB_NULL_LITERAL_ROWS={null_lit_cnt}")
        print(f"LOT_UPDATES={len(lot_updates)} (newly_flagged={lot_newly_flagged}, members_filled={lot_members_filled}, rekeyed={lot_key_rekeyed})")
        print(f"FLAT_CONSORTIUM_AWARDS={flat_consortium_cnt} (rekeyed={len(flat_award_updates)})")
        print(f"PARTICIPANT_ROWS_TO_INSERT={len(participant_rows)}")

        # Print sample ETAFAT participant rows
        etafat_p = [p for p in participant_rows if "etafat" in p["canonical_key"]]
        print(f"ETAFAT_PARTICIPANTS={len(etafat_p)} | sample={[(p['canonical_key'], p['raw_member_name'], str(p['full_contract_mad']), str(p['split_share_mad'])) for p in etafat_p[:5]]}")

        if not apply:
            print("\n[DRY-RUN] No changes written. Re-run with --apply to persist.")
            return

        # Apply 1: Fix JSONB 'null' -> SQL NULL
        r_null = await s.execute(
            text("UPDATE ao_award_lots SET groupement_members = NULL WHERE jsonb_typeof(groupement_members) = 'null'")
        )

        # Apply 2: Update ao_award_lots
        for u in lot_updates:
            await s.execute(
                update(AoAwardLot)
                .where(AoAwardLot.id == u["id"])
                .values(
                    is_groupement=u["is_groupement"],
                    groupement_members=u["groupement_members"],
                    winner_key=u["winner_key"],
                )
            )

        # Apply 3: Rekey flat consortium awards (raw winner_name untouched!)
        for u in flat_award_updates:
            await s.execute(
                update(Award)
                .where(Award.id == u["id"])
                .values(winner_key=u["winner_key"])
            )

        # Apply 4: Idempotently rebuild award_participants
        await s.execute(delete(AwardParticipant))
        if participant_rows:
            await s.execute(AwardParticipant.__table__.insert(), participant_rows)

        await s.commit()
        print(f"\n[APPLIED] jsonb_null_cleaned={r_null.rowcount} lot_updates={len(lot_updates)} flat_rekeyed={len(flat_award_updates)} participants_inserted={len(participant_rows)}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    asyncio.run(run(apply=args.apply))
