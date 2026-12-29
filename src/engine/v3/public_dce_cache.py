"""Phase 4 helpers: verified public DCE reuse guard & RFC 5545 deadline .ics export.

Important privacy invariant:
  - Only PUBLIC tender notice text (Avis/RC/CPS/BPDE) may be deduplicated across users,
    and ONLY after verifying that both the tender reference and buyer name match the notice.
  - Company analyses, quotes, overrides, and `ai_analysis_runs` stay strictly private under tenant RLS.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional


_STOPWORDS = {
    "pour", "dans", "avec", "sans", "maroc", "royaume", "ministere", "direction",
    "office", "agence", "national", "nationale", "regional", "regionale",
    "provincial", "provinciale", "commune", "ville", "service", "services",
    "general", "generale", "public", "publique", "centre", "institut",
    "etablissement", "administration", "division", "delegation", "prefecture",
}


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    s = re.sub(r"[^a-z0-9/]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def verify_public_dce_matches_notice(
    dce_text: str,
    *,
    expected_reference: Optional[str],
    expected_buyer: Optional[str],
) -> Dict[str, Any]:
    """Verify extracted public DCE text actually matches the tender's reference and buyer."""
    haystack = _norm(dce_text)
    if len(haystack) < 40:
        return {
            "verified": False,
            "reference_matched": False,
            "buyer_matched": False,
            "reason": "insufficient_text",
        }

    ref_raw = str(expected_reference or "").strip()
    ref_norm = _norm(ref_raw)
    ref_matched = False
    if ref_norm:
        # Accept exact reference or numeric core (e.g. "1/2027" matching "N°1/2027" or "01/2027")
        ref_compact = ref_norm.replace(" ", "")
        hay_compact = haystack.replace(" ", "")
        ref_matched = ref_compact in hay_compact
        if not ref_matched:
            m = re.search(r"0*(\d+)\s*/\s*(\d{4})", ref_norm)
            if m:
                num, yr = m.group(1), m.group(2)
                ref_matched = bool(re.search(rf"(?<!\d)0*{num}\s*/\s*{yr}(?!\d)", haystack))

    buyer_tokens: List[str] = [
        tok for tok in _norm(expected_buyer or "").split()
        if len(tok) >= 4 and tok not in _STOPWORDS
    ]
    unique_tokens = list(dict.fromkeys(buyer_tokens))
    matched_tokens = [tok for tok in unique_tokens if tok in haystack]
    needed = 1 if len(unique_tokens) == 1 else (2 if len(unique_tokens) >= 2 else 0)
    buyer_matched = bool(unique_tokens) and len(matched_tokens) >= needed

    verified = bool(ref_matched and buyer_matched)
    if verified:
        reason = "matched_reference_and_buyer"
    elif not ref_matched and not buyer_matched:
        reason = "reference_and_buyer_mismatch"
    elif not ref_matched:
        reason = "reference_mismatch"
    else:
        reason = "buyer_mismatch"

    return {
        "verified": verified,
        "reference_matched": ref_matched,
        "buyer_matched": buyer_matched,
        "matched_buyer_tokens": matched_tokens,
        "reason": reason,
    }


def _ics_escape(val: str) -> str:
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def build_tender_deadline_ics(
    *,
    portal_id: int,
    title: str,
    deadline_at: datetime,
    buyer_name: str = "",
    source_type: str = "ao",
    detail_url: Optional[str] = None,
) -> str:
    """Build an RFC 5545 `.ics` calendar invite for a tender submission deadline."""
    dt = deadline_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    dt_end = dt_utc + timedelta(hours=1)
    now_utc = datetime.now(timezone.utc)
    fmt = "%Y%m%dT%H%M%SZ"

    prefix = "AO" if (source_type or "").lower() == "ao" else "BDC"
    summary = f"Clôture {prefix} #{portal_id} — {str(title or '')[:80]}"
    desc_parts = [p for p in [f"Acheteur : {buyer_name}" if buyer_name else "", title, detail_url or ""] if p]
    description = "\n".join(desc_parts)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Al Moustachar//Bergag Procurement//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:bergag-deadline-{portal_id}@nexenflow.com",
        f"DTSTAMP:{now_utc.strftime(fmt)}",
        f"DTSTART:{dt_utc.strftime(fmt)}",
        f"DTEND:{dt_end.strftime(fmt)}",
        f"SUMMARY:{_ics_escape(summary)}",
        f"DESCRIPTION:{_ics_escape(description)}",
        "BEGIN:VALARM",
        "TRIGGER:-P1D",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_ics_escape(summary)}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
    return "\r\n".join(lines)
