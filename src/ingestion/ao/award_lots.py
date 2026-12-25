"""Normalized per-lot attribution builder & sync helper for `ao_award_lots`.

Keeps `awards` strictly 1 row per AO while preserving exact per-lot winners,
amounts, tax basis, partial infructueux status, Groupements, and audit notes.
"""
from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from src.ingestion.utils import company_group_key, is_non_company_winner
from src.models.tender import AoAwardLot

_GROUPEMENT_RE = re.compile(r"\b(groupement|gme)\b", re.IGNORECASE)
_TOTAL_ROW_RE = re.compile(r"^total\b", re.IGNORECASE)


def _detect_groupement(winner_name: str) -> Tuple[bool, Optional[List[str]]]:
    clean = (winner_name or "").strip()
    if not clean or not _GROUPEMENT_RE.search(clean):
        return False, None
    body = re.sub(r"^\s*(?:groupement(?:\s+d['’]entreprises)?|gme)\s*[:\-]?\s*", "", clean, flags=re.IGNORECASE).strip()
    parts = [p.strip() for p in re.split(r"\s*(?:/|;|,\s*(?:et\s+)?|\bet\b)\s*", body) if p.strip() and len(p.strip()) >= 2]
    members = parts if len(parts) >= 2 else None
    return True, members


def build_ao_award_lot_dicts(
    raw_json: Dict[str, Any],
    *,
    award_id: uuid.UUID,
    tender_id: int,
    jal_extraction_id: Optional[uuid.UUID] = None,
    source_url: Optional[str] = None,
    award_date: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """Builds normalized `ao_award_lots` dicts from `ao_jal_extractions.raw_json`.

    Rules:
    - Skips synthetic `Total` / `Total général` rows.
    - Keeps a `Groupement` winning ONE lot as ONE row (`is_groupement=True`), never splitting revenue.
    - Preserves `infructueux` / `annule` lots explicitly for auditability.
    - Never fabricates per-lot amounts by splitting a combined total.
    """
    if not isinstance(raw_json, dict):
        return []
    raw_lots = raw_json.get("lots")
    outcome = str(raw_json.get("outcome") or "").strip().lower()
    top_tax = str(raw_json.get("tax_basis") or "unknown").strip().lower()
    if top_tax not in ("ttc", "ht", "unknown"):
        top_tax = "unknown"
    obs = str(raw_json.get("observations") or "").strip() or None
    cancel_reason = str(raw_json.get("cancellation_reason") or "").strip() or None
    price_adj = str(raw_json.get("price_adjustment") or "").strip() or None

    default_note_parts = [p for p in (price_adj, cancel_reason, obs) if p]
    default_notes = " | ".join(default_note_parts) if default_note_parts else None

    out: List[Dict[str, Any]] = []
    if isinstance(raw_lots, list) and raw_lots:
        for idx, lot in enumerate(raw_lots, 1):
            if not isinstance(lot, dict):
                continue
            title = str(lot.get("title") or "").strip() or None
            if title and _TOTAL_ROW_RE.match(title):
                continue
            raw_status = str(lot.get("status") or "").strip().lower()
            if raw_status in ("attribue", "infructueux", "annule"):
                lot_status = raw_status
            elif outcome in ("infructueux", "annule"):
                lot_status = outcome
            else:
                lot_status = "attribue"

            lot_no_raw = lot.get("lot_no")
            try:
                lot_no = int(lot_no_raw) if lot_no_raw not in (None, "") else idx
            except (TypeError, ValueError):
                lot_no = idx

            w_raw = str(lot.get("winner_name") or "").strip() or None
            if w_raw and is_non_company_winner(w_raw):
                w_raw = None
            if lot_status != "attribue":
                w_raw = None

            w_key = company_group_key(w_raw) if w_raw else None
            is_grp, grp_members = _detect_groupement(w_raw or "") if w_raw else (False, None)

            amt_dec: Optional[Decimal] = None
            if lot_status == "attribue":
                a_raw = lot.get("amount_mad")
                try:
                    a_val = float(a_raw) if a_raw not in (None, "", 0) else None
                except (TypeError, ValueError):
                    a_val = None
                if a_val is not None and 1000.0 <= a_val <= 500_000_000.0:
                    amt_dec = Decimal(str(round(a_val, 2)))

            l_tax = str(lot.get("tax_basis") or "").strip().lower()
            tax_basis = l_tax if l_tax in ("ttc", "ht", "unknown") else top_tax

            lot_note = str(lot.get("notes") or "").strip() or default_notes
            out.append(
                {
                    "award_id": award_id,
                    "tender_id": int(tender_id),
                    "jal_extraction_id": jal_extraction_id,
                    "lot_no": lot_no,
                    "lot_title": title,
                    "lot_status": lot_status,
                    "winner_name": w_raw,
                    "winner_key": (w_key or None),
                    "is_groupement": is_grp,
                    "groupement_members": grp_members,
                    "amount_mad": amt_dec,
                    "tax_basis": tax_basis,
                    "award_date": award_date,
                    "source_url": source_url,
                    "notes": lot_note,
                }
            )
    elif outcome == "attribue":
        # Fallback for multi-winner avis where the PDF omits per-lot amounts (so `lots[]` is empty)
        # while still listing individual winning companies cleanly in `winner_names[]`.
        # Keeps `amount_mad=None` (never fabricates/splits a combined total) and refuses to split
        # 2-company Groupement / non-multi-lot entries.
        raw_winners = raw_json.get("winner_names")
        is_multi_lot = bool(raw_json.get("is_multi_lot"))
        if isinstance(raw_winners, list) and len(raw_winners) >= 2:
            seen_keys: set[str] = set()
            clean_winners: List[Tuple[str, str]] = []
            for rw in raw_winners:
                w_str = str(rw or "").strip()
                if not w_str or is_non_company_winner(w_str):
                    continue
                if _GROUPEMENT_RE.search(w_str):
                    continue
                wk = company_group_key(w_str)
                if not wk or wk in seen_keys:
                    continue
                seen_keys.add(wk)
                clean_winners.append((w_str, wk))
            if len(clean_winners) >= 2 and (is_multi_lot or len(clean_winners) >= 3):
                note_prefix = "Multi-attributaires (sans détail de montant par société dans l'avis)"
                merged_note = f"{note_prefix} | {default_notes}" if default_notes else note_prefix
                for w_str, wk in clean_winners:
                    out.append(
                        {
                            "award_id": award_id,
                            "tender_id": int(tender_id),
                            "jal_extraction_id": jal_extraction_id,
                            "lot_no": None,
                            "lot_title": "Attributaire (détail lots/montants non publié dans l'avis)",
                            "lot_status": "attribue",
                            "winner_name": w_str,
                            "winner_key": wk,
                            "is_groupement": False,
                            "groupement_members": None,
                            "amount_mad": None,
                            "tax_basis": "unknown",
                            "award_date": award_date,
                            "source_url": source_url,
                            "notes": merged_note,
                        }
                    )
    return out


async def sync_ao_award_lots(
    session: AsyncSession,
    *,
    award_id: uuid.UUID,
    tender_id: int,
    jal_extraction_id: Optional[uuid.UUID],
    raw_json: Dict[str, Any],
    source_url: Optional[str],
    award_date: Optional[date],
) -> int:
    """Idempotently replaces `ao_award_lots` rows for one AO award from `raw_json`."""
    lot_dicts = build_ao_award_lot_dicts(
        raw_json,
        award_id=award_id,
        tender_id=tender_id,
        jal_extraction_id=jal_extraction_id,
        source_url=source_url,
        award_date=award_date,
    )
    if not lot_dicts:
        return 0
    await session.execute(delete(AoAwardLot).where(AoAwardLot.award_id == award_id))
    for ld in lot_dicts:
        session.add(AoAwardLot(**ld))
    return len(lot_dicts)
