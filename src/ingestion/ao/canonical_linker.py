"""Canonical AO linking & record-role classifier (Phase 2 deduplication).

Groups AO `tenders` rows sharing the same `compound_natural_key` and assigns:
- `canonical_tender_id`: NULL for primary visible market rows; points duplicate result
  notices, empty 0-DH placeholders, and superseded relaunch rounds to their canonical row.
- `record_role`: 'consultation' | 'result_notice' | 'relaunch'.

Critical safety invariant (validated on prod data):
- Distinct winning awards published as separate `refConsultation` lots (e.g. Es-Semara
  13/2026/C.S x10 with 5 different winners & amounts) are NEVER collapsed into each other.
  Only exact duplicate (winner_key, rounded_amount) copies and empty/Infructueux placeholders
  are linked as duplicates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.ingestion.utils import is_non_company_winner, normalize_company_key


@dataclass(frozen=True)
class AoGroupRow:
    portal_id: int
    compound_natural_key: str
    title: str
    status: str
    published_at: Optional[datetime]
    deadline_at: Optional[datetime]
    winner_name: Optional[str] = None
    amount_ttc: Optional[Decimal] = None
    has_award: bool = False
    has_jal: bool = False
    dce_read: bool = False


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_sentinel_deadline(published_at: Optional[datetime], deadline_at: Optional[datetime]) -> bool:
    """True when Atexo populated a bogus archive deadline (year >= 2028 or >= pub + 540 days)."""
    dl = _to_utc(deadline_at)
    pub = _to_utc(published_at)
    if dl is None:
        return False
    if dl.year >= 2028:
        return True
    if pub is not None and (dl - pub).days >= 540:
        return True
    return False


def _norm_title_key(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return re.sub(r"\s+", " ", s)


def _real_award_signature(row: AoGroupRow) -> Optional[Tuple[str, int]]:
    """Return canonical (winner_key, amount_mad_rounded) for real named awards with amount > 0."""
    amt = float(row.amount_ttc or 0.0)
    w = (row.winner_name or "").strip()
    if amt <= 0 or not w or is_non_company_winner(w):
        return None
    w_key = normalize_company_key(w) or w.lower()
    return (w_key, int(round(amt)))


def _is_empty_or_non_award(row: AoGroupRow) -> bool:
    amt = float(row.amount_ttc or 0.0)
    w = (row.winner_name or "").strip()
    return (not row.has_award) or (amt <= 0 and (not w or is_non_company_winner(w)))


def plan_ao_group_links(rows: Sequence[AoGroupRow]) -> Dict[int, Tuple[Optional[int], str]]:
    """Pure planner returning {portal_id: (canonical_tender_id, record_role)} for one compound_natural_key group."""
    if not rows:
        return {}

    result: Dict[int, Tuple[Optional[int], str]] = {}

    if len(rows) == 1:
        r = rows[0]
        role = "result_notice" if (is_sentinel_deadline(r.published_at, r.deadline_at) or (r.has_jal and not r.dce_read and r.status in ("awarded", "closed", "infructueux", "annule"))) else "consultation"
        result[r.portal_id] = (None, role)
        return result

    real_consults = sorted(
        [r for r in rows if not is_sentinel_deadline(r.published_at, r.deadline_at)],
        key=lambda x: (_to_utc(x.published_at) or datetime.min.replace(tzinfo=timezone.utc), x.portal_id),
    )
    sentinels = sorted(
        [r for r in rows if is_sentinel_deadline(r.published_at, r.deadline_at)],
        key=lambda x: (
            0 if _real_award_signature(x) is not None else (1 if x.has_jal else 2),
            x.portal_id,
        ),
    )

    # Case A: At least one real consultation AND at least one sentinel result notice
    if real_consults and sentinels:
        primary_consult = real_consults[0]
        # Distinct real awards among sentinels (e.g. multi-lot published as separate refConsultations)
        distinct_sigs: Dict[Tuple[str, int], AoGroupRow] = {}
        for s in sentinels:
            sig = _real_award_signature(s)
            if sig is not None and sig not in distinct_sigs:
                distinct_sigs[sig] = s

        # Keep latest real consultation if multiple real rounds with no awards exist
        if len(real_consults) > 1 and all(_is_empty_or_non_award(rc) for rc in real_consults):
            active_or_latest = sorted(
                real_consults,
                key=lambda x: (1 if x.status == "active" else 0, _to_utc(x.deadline_at) or datetime.min.replace(tzinfo=timezone.utc), x.portal_id),
            )[-1]
            primary_consult = active_or_latest
            for rc in real_consults:
                if rc.portal_id == primary_consult.portal_id:
                    result[rc.portal_id] = (None, "consultation")
                elif _norm_title_key(rc.title) == _norm_title_key(primary_consult.title):
                    result[rc.portal_id] = (primary_consult.portal_id, "relaunch")
                else:
                    result[rc.portal_id] = (None, "consultation")
        else:
            for rc in real_consults:
                if rc.portal_id == primary_consult.portal_id:
                    result[rc.portal_id] = (None, "consultation")
                elif _is_empty_or_non_award(rc) and _norm_title_key(rc.title) == _norm_title_key(primary_consult.title):
                    result[rc.portal_id] = (primary_consult.portal_id, "relaunch")
                else:
                    result[rc.portal_id] = (None, "consultation")

        if len(distinct_sigs) <= 1:
            # Classic consultation + result notice pair (e.g. Al Hoceima 50/2026/DSAH)
            for s in sentinels:
                result[s.portal_id] = (primary_consult.portal_id, "result_notice")
        else:
            # Multiple distinct winning lots published as separate sentinel refConsultations:
            # keep one row per distinct winning signature unlinked; collapse exact dups & empty placeholders.
            kept_pids = {r.portal_id for r in distinct_sigs.values()}
            for s in sentinels:
                sig = _real_award_signature(s)
                if s.portal_id in kept_pids:
                    result[s.portal_id] = (None, "result_notice")
                elif sig is not None:
                    result[s.portal_id] = (distinct_sigs[sig].portal_id, "result_notice")
                else:
                    result[s.portal_id] = (primary_consult.portal_id, "result_notice")
        return result

    # Case B: All rows are sentinel result notices (no real consultation row in DB)
    if sentinels and not real_consults:
        distinct_sigs: Dict[Tuple[str, int], AoGroupRow] = {}
        for s in sentinels:
            sig = _real_award_signature(s)
            if sig is not None and sig not in distinct_sigs:
                distinct_sigs[sig] = s

        if distinct_sigs:
            # Keep first row of each distinct real award (preserves Es-Semara 5 winning lots!).
            # Collapse exact duplicates & empty/Infructueux placeholders onto the primary award row.
            kept_pids = {r.portal_id for r in distinct_sigs.values()}
            primary_aw = sorted(distinct_sigs.values(), key=lambda x: x.portal_id)[0]
            for s in sentinels:
                sig = _real_award_signature(s)
                if s.portal_id in kept_pids:
                    result[s.portal_id] = (None, "result_notice")
                elif sig is not None:
                    result[s.portal_id] = (distinct_sigs[sig].portal_id, "result_notice")
                else:
                    result[s.portal_id] = (primary_aw.portal_id, "result_notice")
        else:
            # All rows are empty/Infructueux (e.g. SRM 270/26/EAU/S x5): keep latest/best unlinked
            primary = sorted(
                sentinels,
                key=lambda x: (1 if x.has_jal else 0, 1 if x.has_award else 0, x.portal_id),
            )[-1]
            for s in sentinels:
                if s.portal_id == primary.portal_id:
                    result[s.portal_id] = (None, "result_notice")
                else:
                    result[s.portal_id] = (primary.portal_id, "result_notice")
        return result

    # Case C: All rows have real deadlines (e.g. Tilougguite x4 relaunches)
    title_buckets: Dict[str, List[AoGroupRow]] = {}
    for rc in real_consults:
        title_buckets.setdefault(_norm_title_key(rc.title), []).append(rc)

    for bucket in title_buckets.values():
        if len(bucket) == 1:
            r = bucket[0]
            result[r.portal_id] = (None, "result_notice" if (r.has_jal and not r.dce_read and r.status in ("awarded", "closed", "infructueux", "annule")) else "consultation")
            continue
        # Keep any row with a real award unlinked; otherwise keep the latest/active round unlinked
        has_real_aw = [r for r in bucket if _real_award_signature(r) is not None]
        if has_real_aw:
            distinct_sigs: Dict[Tuple[str, int], AoGroupRow] = {}
            for r in has_real_aw:
                sig = _real_award_signature(r)
                if sig is not None and sig not in distinct_sigs:
                    distinct_sigs[sig] = r
            kept = {r.portal_id for r in distinct_sigs.values()}
            primary = sorted(distinct_sigs.values(), key=lambda x: x.portal_id)[0]
            for r in bucket:
                if r.portal_id in kept:
                    result[r.portal_id] = (None, "consultation")
                elif _real_award_signature(r) is not None:
                    result[r.portal_id] = (distinct_sigs[_real_award_signature(r)].portal_id, "result_notice")
                else:
                    result[r.portal_id] = (primary.portal_id, "relaunch")
        else:
            latest = sorted(
                bucket,
                key=lambda x: (1 if x.status == "active" else 0, _to_utc(x.deadline_at) or datetime.min.replace(tzinfo=timezone.utc), x.portal_id),
            )[-1]
            for r in bucket:
                if r.portal_id == latest.portal_id:
                    result[r.portal_id] = (None, "consultation")
                else:
                    result[r.portal_id] = (latest.portal_id, "relaunch")
    return result
