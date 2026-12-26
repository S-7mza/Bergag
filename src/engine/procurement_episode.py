"""
Deterministic Procurement Episode Builder (zero LLM calls).

Reconstructs the full same-buyer chronological lifecycle for a consultation:
  - Recurring same-scope awards (up to 3 years, including unlinked tender_id=NULL awards)
  - Recent withdrawal / relaunch rounds (±45 days, matching core subject even on generic titles)
  - Explicit cancellation notices (is_cancellation_notice + extract_target_cancelled_reference)
  - Field-by-field diffs between consecutive rounds (qty, unit, line count, designation text)
  - Internal qty-vs-text consistency checks (e.g. "minimum 6 agents ... cinq mois" = 30 vs qty=24)
  - Unit-rate price normalization (e.g. 69 120 / 24 = 2 880 DH/agent-mois -> 86 400 DH for 30)
  - Strict epistemic tagging: verified_pdf | verified_db | hypothesis | missing_pdf

Strictly scoped to the same public buyer (no cross-buyer reference collisions, no peer bleed).
"""
from __future__ import annotations

import difflib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.engine.award_similarity import (
    _GENERIC_SINGLE_MATCH_WORDS,
    _stem_fr,
    extract_meaningful_tokens,
    normalize_text,
    strip_address_boilerplate,
)
from src.engine.cancellation_tracker import (
    extract_target_cancelled_reference,
    is_cancellation_notice,
)
from src.ingestion.awards.matcher import clean_procurement_reference
from src.ingestion.utils import is_non_company_winner
from src.models.tender import Award, Tender, TenderOutcome

logger = logging.getLogger(__name__)

_PORTAL_BASE = "https://www.marchespublics.gov.ma"

_FR_NUM_WORDS: Dict[str, int] = {
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5,
    "six": 6, "sept": 7, "huit": 8, "neuf": 9, "dix": 10, "onze": 11, "douze": 12,
}

_AGENTS_COUNT_RE = re.compile(
    r"\b(?:minimum\s+|au\s+moins\s+|effectif\s+(?:de\s+)?)?"
    r"(\d{1,3}|un|une|deux|trois|quatre|cinq|six|sept|huit|neuf|dix|onze|douze)\s+"
    r"(?:agents?|personnes?|techniciens?|employ[ée]s?|ressources?)\b",
    re.IGNORECASE,
)

_DURATION_MONTHS_RE = re.compile(
    r"\b(?:dur[ée]e\s+(?:de\s+)?|p[ée]riode\s+(?:de\s+)?|pendant\s+)?"
    r"(\d{1,2}|un|une|deux|trois|quatre|cinq|six|sept|huit|neuf|dix|onze|douze)\s+mois\b",
    re.IGNORECASE,
)


def _to_int_token(raw: str) -> Optional[int]:
    val = (raw or "").strip().lower()
    if val.isdigit():
        return int(val)
    return _FR_NUM_WORDS.get(val)


def _coerce_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _norm_unit(unit: Optional[str]) -> str:
    u = normalize_text(unit or "")
    u = u.replace("×", "x").replace("*", "x")
    u = re.sub(r"\s+", " ", u).strip()
    if "agent" in u and "mois" in u:
        return "agent x mois"
    return u


def _abs_portal_url(raw_url: Optional[str]) -> Optional[str]:
    u = (raw_url or "").strip()
    if not u:
        return None
    if u.startswith(("http://", "https://")):
        return u
    return f"{_PORTAL_BASE}{u if u.startswith('/') else '/' + u}"


_EPISODE_BOILERPLATE_STEMS: Set[str] = {
    "besoin", "besoins", "profit", "compte", "avenue", "boulevard", "ibn", "battouta",
    "petit", "petits", "petite", "petites",
}


def _subject_stems(title: str, buyer_tokens: Set[str]) -> Set[str]:
    cleaned = strip_address_boilerplate(title or "")
    toks = [
        _stem_fr(t)
        for t in extract_meaningful_tokens(cleaned)
        if _stem_fr(t) not in buyer_tokens and _stem_fr(t) not in _EPISODE_BOILERPLATE_STEMS
    ]
    return set(toks)


def _is_same_scope_title(
    target_title: str,
    candidate_title: str,
    buyer_tokens: Set[str],
) -> bool:
    """
    Determine whether a same-buyer title represents the same procurement scope.
    Strips postal/street address boilerplate so '4 Avenue Ibn Battouta, Rabat' never
    merges unrelated purchases, while keeping exact repeats (e.g. 'Assistance technique',
    'Achat d'outillages') intact.
    """
    t_clean = strip_address_boilerplate(target_title or "")
    c_clean = strip_address_boilerplate(candidate_title or "")
    t_norm = normalize_text(t_clean)
    c_norm = normalize_text(c_clean)
    if not t_norm or not c_norm:
        return False
    if t_norm == c_norm:
        return True

    t_stems = _subject_stems(t_clean, buyer_tokens)
    c_stems = _subject_stems(c_clean, buyer_tokens)
    if not t_stems or not c_stems:
        return False

    shared = t_stems & c_stems
    if not shared:
        return False

    # Single specific stem (e.g. {'outillage'} after stripping buyer + address boilerplate):
    # match only narrow titles sharing that exact stem (e.g. 'Achat de petits outillages').
    if len(t_stems) == 1 and len(shared) == 1:
        only_stem = next(iter(shared))
        return only_stem not in _GENERIC_SINGLE_MATCH_WORDS and len(c_stems) <= 2

    if len(shared) < 2:
        return False

    # Require either full containment of the shorter subject (e.g. 'assistance technique'
    # inside 'assistance technique multiservice a l administration') OR high overlap.
    shorter = min(len(t_stems), len(c_stems))
    jaccard = len(shared) / max(len(t_stems | c_stems), 1)
    if len(shared) == shorter and shorter >= 2:
        return True
    if jaccard >= 0.65:
        return True

    specific_shared = [
        s for s in shared
        if s not in _GENERIC_SINGLE_MATCH_WORDS
    ]
    return bool(specific_shared) and jaccard >= 0.50


def detect_internal_qty_mismatch(
    quantity: Optional[float],
    unit: Optional[str],
    text_body: str,
) -> List[str]:
    """Flag explicit internal contradictions such as 'minimum 6 agents ... cinq mois' vs qty=24."""
    if not quantity or quantity <= 0 or not text_body:
        return []
    nu = _norm_unit(unit)
    if nu != "agent x mois":
        return []

    agents_m = _AGENTS_COUNT_RE.findall(text_body)
    months_m = _DURATION_MONTHS_RE.findall(text_body)
    agents_vals = [v for v in (_to_int_token(x) for x in agents_m) if v and 1 <= v <= 100]
    months_vals = [v for v in (_to_int_token(x) for x in months_m) if v and 1 <= v <= 36]
    if not agents_vals or not months_vals:
        return []

    # Use the last explicit count/duration pair (typically the staffing clause)
    n_agents = agents_vals[-1]
    n_months = months_vals[-1]
    implied = n_agents * n_months
    if abs(implied - float(quantity)) >= 1.0:
        return [
            f"Écart interne détecté : texte indique {n_agents} agents × {n_months} mois = {implied} "
            f"vs qté bordereau = {quantity:g} ({unit or nu})."
        ]
    return []


def _summarize_line_items(tender: Any) -> Tuple[Optional[float], Optional[str], str, int]:
    items = list(getattr(tender, "line_items", None) or [])
    if not items:
        return None, None, "", int(getattr(tender, "line_item_count", 0) or 0)
    first = items[0]
    raw_qty = getattr(first, "quantity", None)
    qty = float(raw_qty) if raw_qty is not None else None
    unit = (getattr(first, "unit", None) or "").strip() or None
    text_parts = [
        " ".join(
            p for p in (
                str(getattr(it, "designation", None) or "").strip(),
                str(getattr(it, "technical_specs", None) or "").strip(),
            ) if p
        )
        for it in items[:10]
    ]
    full_text = " | ".join(p for p in text_parts if p)
    return qty, unit, full_text, len(items)


def _compute_text_delta(prev_text: str, curr_text: str) -> Optional[str]:
    p_clean = re.sub(r"\s+", " ", (prev_text or "").strip())
    c_clean = re.sub(r"\s+", " ", (curr_text or "").strip())
    if not p_clean or not c_clean or p_clean == c_clean:
        return None
    ratio = difflib.SequenceMatcher(None, p_clean.lower(), c_clean.lower()).ratio()
    if ratio >= 0.995:
        return None
    if ratio < 0.72:
        return f"Descriptif fortement réécrit ({round((1.0 - ratio) * 100)}% modifié)."
    # Extract a short compact phrase diff
    p_words = p_clean.split()
    c_words = c_clean.split()
    sm = difflib.SequenceMatcher(None, p_words, c_words)
    removed: List[str] = []
    added: List[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "delete") and (i2 - i1) <= 8:
            seg = " ".join(p_words[i1:i2])
            if seg:
                removed.append(seg)
        if tag in ("replace", "insert") and (j2 - j1) <= 8:
            seg = " ".join(c_words[j1:j2])
            if seg:
                added.append(seg)
    parts: List[str] = []
    if removed:
        parts.append("retiré : « " + ", ".join(removed[:2])[:70] + " »")
    if added:
        parts.append("ajouté : « " + ", ".join(added[:2])[:70] + " »")
    return "Texte ajusté (" + " ; ".join(parts) + ")." if parts else "Texte légèrement modifié."


def _format_mad(val: Optional[float]) -> Optional[str]:
    if val is None or val <= 0:
        return None
    return f"{round(val):,}".replace(",", "\u202f") + " DH"


def _role_label_fr(role: str) -> str:
    return {
        "current_round": "Tour actuel",
        "active_round": "En cours",
        "recurring_award": "Marché attribué (préc.)",
        "cancelled_award": "Attribué puis annulé",
        "cancellation_notice": "Décision d'annulation",
        "withdrawn_round": "Retiré / Sans suite",
        "infructueux_round": "Infructueux",
    }.get(role, role)


def build_procurement_episode(
    *,
    target_tender: Any,
    buyer_name: str,
    same_buyer_tenders: Sequence[Any],
    same_buyer_awards: Sequence[Any],
    outcomes_by_tender_id: Optional[Dict[int, Any]] = None,
    cached_pdf_motives: Optional[Dict[int, str]] = None,
    relaunch_days: int = 45,
    recurring_days: int = 1095,
) -> Dict[str, Any]:
    """
    Pure deterministic Procurement Episode builder (zero DB I/O, zero LLM calls).
    Returns a compact, JSON-serializable episode dict suitable for API, UI, and ai_runner.
    """
    outcomes = outcomes_by_tender_id or {}
    pdf_motives = cached_pdf_motives or {}

    target_pid = int(getattr(target_tender, "portal_id"))
    target_title = str(getattr(target_tender, "title", "") or "")
    target_pub = _coerce_utc(getattr(target_tender, "published_at", None))
    target_qty, target_unit, target_text, target_li_count = _summarize_line_items(target_tender)
    target_unit_norm = _norm_unit(target_unit)

    buyer_tokens = {
        _stem_fr(t)
        for t in normalize_text(buyer_name or "").split()
        if len(t) >= 3
    }

    # Index awards by tender_id and by cleaned reference
    awards_by_tid: Dict[int, Any] = {}
    unlinked_awards: List[Any] = []
    for aw in same_buyer_awards:
        tid = getattr(aw, "tender_id", None)
        if tid is not None:
            awards_by_tid[int(tid)] = aw
        else:
            unlinked_awards.append(aw)

    # 1. Select relevant same-buyer tenders (same scope within ±recurring_days)
    relevant_tenders: Dict[int, Any] = {target_pid: target_tender}
    cancel_notices_by_target_ref: Dict[str, List[Any]] = {}

    for cand in same_buyer_tenders:
        c_pid = int(getattr(cand, "portal_id"))
        c_title = str(getattr(cand, "title", "") or "")
        c_ref = str(getattr(cand, "reference", "") or "")
        c_pub = _coerce_utc(getattr(cand, "published_at", None))

        if c_pid == target_pid:
            continue

        # Capture cancellation notices strictly within the SAME buyer
        if is_cancellation_notice(c_title, c_ref):
            tgt_ref = extract_target_cancelled_reference(c_title, c_ref)
            if tgt_ref:
                clean_tgt, _ = clean_procurement_reference(tgt_ref)
                cancel_notices_by_target_ref.setdefault(clean_tgt, []).append(cand)
            continue

        if target_pub and c_pub and abs((c_pub - target_pub).days) > recurring_days:
            continue

        if _is_same_scope_title(target_title, c_title, buyer_tokens):
            relevant_tenders[c_pid] = cand

    # 2. Match explicit cancellation notices targeting any selected tender reference
    selected_cancel_notices: Dict[int, Any] = {}
    cancelled_target_pids: Set[int] = set()
    cancel_notice_for_pid: Dict[int, Any] = {}

    for pid, t_obj in list(relevant_tenders.items()):
        c_ref, _ = clean_procurement_reference(str(getattr(t_obj, "reference", "") or ""))
        if not c_ref:
            continue
        matched_notices = cancel_notices_by_target_ref.get(c_ref) or []
        if matched_notices:
            notice = sorted(
                matched_notices,
                key=lambda x: _coerce_utc(getattr(x, "published_at", None)) or datetime.min.replace(tzinfo=timezone.utc),
            )[-1]
            n_pid = int(getattr(notice, "portal_id"))
            selected_cancel_notices[n_pid] = notice
            cancelled_target_pids.add(pid)
            cancel_notice_for_pid[pid] = notice

    # 3. Also attach matching unlinked historical awards (tender_id IS NULL)
    matched_unlinked_awards: List[Any] = []
    seen_award_refs: Set[str] = set()
    for pid, t_obj in relevant_tenders.items():
        if pid in awards_by_tid:
            r_clean, _ = clean_procurement_reference(str(getattr(awards_by_tid[pid], "reference", "") or ""))
            if r_clean:
                seen_award_refs.add(r_clean)

    for aw in unlinked_awards:
        aw_title = str(getattr(aw, "title_raw", "") or "")
        aw_pub = _coerce_utc(getattr(aw, "published_at", None))
        if target_pub and aw_pub and abs((aw_pub - target_pub).days) > recurring_days:
            continue
        if not _is_same_scope_title(target_title, aw_title, buyer_tokens):
            continue
        aw_ref_clean, _ = clean_procurement_reference(str(getattr(aw, "reference", "") or ""))
        if aw_ref_clean and aw_ref_clean in seen_award_refs:
            continue
        if aw_ref_clean:
            seen_award_refs.add(aw_ref_clean)
        matched_unlinked_awards.append(aw)

    # 4. Assemble raw event dicts chronologically
    raw_events: List[Tuple[datetime, int, Dict[str, Any]]] = []

    def _event_dt_sort(dt: Optional[datetime]) -> datetime:
        return dt if dt is not None else datetime.min.replace(tzinfo=timezone.utc)

    for pid, t_obj in relevant_tenders.items():
        pub = _coerce_utc(getattr(t_obj, "published_at", None))
        dl = _coerce_utc(getattr(t_obj, "deadline_at", None))
        aw = awards_by_tid.get(pid)
        out = outcomes.get(pid)
        status_l = str(getattr(t_obj, "status", "") or "").lower().strip()
        aw_status = str(getattr(aw, "status", "") or "").strip() if aw is not None else ""
        out_status = str(getattr(out, "outcome_status", "") or "").lower().strip() if out is not None else ""
        is_cancelled = pid in cancelled_target_pids or status_l in ("annule", "annulé", "cancelled") or out_status == "annule"

        qty, unit, text_body, li_count = _summarize_line_items(t_obj)
        amt = float(getattr(aw, "amount_ttc", 0) or 0) if aw is not None else 0.0
        winner = str(getattr(aw, "winner_name", "") or "").strip() if aw is not None else ""
        if winner and is_non_company_winner(winner):
            winner = ""
        devis_cnt = getattr(aw, "devis_received_count", None) if aw is not None else None

        stale_conflict = bool(is_cancelled and aw is not None and aw_status == "Attribué")

        if pid == target_pid:
            role = "current_round"
        elif is_cancelled and aw is not None and amt > 0:
            role = "cancelled_award"
        elif is_cancelled:
            role = "cancelled_award"
        elif aw is not None and aw_status == "Attribué" and amt > 0:
            role = "recurring_award"
        elif status_l == "infructueux" or aw_status == "Infructueux" or out_status == "infructueux":
            role = "infructueux_round"
        elif status_l in ("withdrawn", "closed"):
            role = "withdrawn_round"
        else:
            role = "active_round"

        mismatches = detect_internal_qty_mismatch(qty, unit, text_body)
        notice_obj = cancel_notice_for_pid.get(pid)
        notice_pid = int(getattr(notice_obj, "portal_id")) if notice_obj is not None else None
        cached_motive = pdf_motives.get(notice_pid) if notice_pid is not None else None
        if is_cancelled:
            if cached_motive:
                motive_status = "verified_pdf"
                motive_text = cached_motive
            elif notice_obj is not None and getattr(notice_obj, "attachment_url", None):
                motive_status = "missing_pdf"
                motive_text = "Décision d'annulation publiée (PDF non encore lu — motif légal non confirmé)."
            elif out is not None and getattr(out, "cancellation_reason", None):
                motive_status = "verified_db"
                motive_text = str(out.cancellation_reason)
            else:
                motive_status = "missing_pdf"
                motive_text = "Annulé sans motif officiel archivé en base."
        else:
            motive_status = "verified_db"
            motive_text = None

        raw_events.append((
            _event_dt_sort(pub),
            0,
            {
                "event_id": f"tender:{pid}",
                "portal_id": pid,
                "award_id": str(getattr(aw, "id")) if aw is not None and getattr(aw, "id", None) is not None else None,
                "reference": str(getattr(t_obj, "reference", "") or ""),
                "date_iso": pub.isoformat() if pub else None,
                "date_label": pub.strftime("%d/%m/%Y") if pub else "—",
                "deadline_label": dl.strftime("%d/%m/%Y %H:%M") if dl else None,
                "title": str(getattr(t_obj, "title", "") or ""),
                "status": status_l,
                "role": role,
                "role_label": _role_label_fr(role),
                "is_current": pid == target_pid,
                "qty": qty,
                "unit": unit,
                "unit_norm": _norm_unit(unit),
                "line_item_count": li_count,
                "winner_name": winner or None,
                "amount_ttc": round(amt, 2) if amt > 0 else None,
                "amount_label": _format_mad(amt) if amt > 0 else None,
                "devis_count": int(devis_cnt) if devis_cnt else None,
                "attachment_url": _abs_portal_url(getattr(t_obj, "attachment_url", None)),
                "detail_url": f"/avis/{pid}",
                "evidence_level": "missing_pdf" if (is_cancelled and motive_status == "missing_pdf") else ("verified_pdf" if motive_status == "verified_pdf" else "verified_db"),
                "motive_status": motive_status,
                "motive_text": motive_text,
                "stale_status_conflict": stale_conflict,
                "internal_mismatches": mismatches,
                "deltas": [],
                "targets_ref": None,
                "_raw_text": text_body,
            },
        ))

    for n_pid, n_obj in selected_cancel_notices.items():
        pub = _coerce_utc(getattr(n_obj, "published_at", None))
        tgt_ref = extract_target_cancelled_reference(
            str(getattr(n_obj, "title", "") or ""),
            str(getattr(n_obj, "reference", "") or ""),
        )
        cached_motive = pdf_motives.get(n_pid)
        att_url = _abs_portal_url(getattr(n_obj, "attachment_url", None))
        raw_events.append((
            _event_dt_sort(pub),
            1,
            {
                "event_id": f"notice:{n_pid}",
                "portal_id": n_pid,
                "award_id": None,
                "reference": str(getattr(n_obj, "reference", "") or ""),
                "date_iso": pub.isoformat() if pub else None,
                "date_label": pub.strftime("%d/%m/%Y %H:%M") if pub else "—",
                "deadline_label": None,
                "title": str(getattr(n_obj, "title", "") or ""),
                "status": "annule",
                "role": "cancellation_notice",
                "role_label": _role_label_fr("cancellation_notice"),
                "is_current": False,
                "qty": None,
                "unit": None,
                "unit_norm": "",
                "line_item_count": 0,
                "winner_name": None,
                "amount_ttc": None,
                "amount_label": None,
                "devis_count": None,
                "attachment_url": att_url,
                "detail_url": f"/avis/{n_pid}",
                "evidence_level": "verified_pdf" if cached_motive else "missing_pdf",
                "motive_status": "verified_pdf" if cached_motive else "missing_pdf",
                "motive_text": cached_motive or (
                    "PDF officiel disponible sur le portail (non lu en base — motif légal non confirmé)."
                    if att_url else "Avis d'annulation sans PDF attaché."
                ),
                "stale_status_conflict": False,
                "internal_mismatches": [],
                "deltas": [],
                "targets_ref": tgt_ref,
                "_raw_text": "",
            },
        ))

    for aw in matched_unlinked_awards:
        pub = _coerce_utc(getattr(aw, "published_at", None))
        aw_status = str(getattr(aw, "status", "") or "").strip()
        amt = float(getattr(aw, "amount_ttc", 0) or 0)
        winner = str(getattr(aw, "winner_name", "") or "").strip()
        if winner and is_non_company_winner(winner):
            winner = ""
        devis_cnt = getattr(aw, "devis_received_count", None)
        role = "recurring_award" if (aw_status == "Attribué" and amt > 0) else "infructueux_round"
        aw_id = str(getattr(aw, "id", "")) or str(getattr(aw, "reference", ""))
        raw_events.append((
            _event_dt_sort(pub),
            0,
            {
                "event_id": f"award:{aw_id}",
                "portal_id": None,
                "award_id": str(getattr(aw, "id", "")) or None,
                "reference": str(getattr(aw, "reference", "") or ""),
                "date_iso": pub.isoformat() if pub else None,
                "date_label": pub.strftime("%d/%m/%Y") if pub else "—",
                "deadline_label": None,
                "title": str(getattr(aw, "title_raw", "") or ""),
                "status": aw_status.lower(),
                "role": role,
                "role_label": _role_label_fr(role),
                "is_current": False,
                "qty": None,
                "unit": None,
                "unit_norm": "",
                "line_item_count": 0,
                "winner_name": winner or None,
                "amount_ttc": round(amt, 2) if amt > 0 else None,
                "amount_label": _format_mad(amt) if amt > 0 else None,
                "devis_count": int(devis_cnt) if devis_cnt else None,
                "attachment_url": None,
                "detail_url": None,
                "evidence_level": "verified_db",
                "motive_status": "verified_db",
                "motive_text": None,
                "stale_status_conflict": False,
                "internal_mismatches": [],
                "deltas": [],
                "targets_ref": None,
                "_raw_text": "",
            },
        ))

    raw_events.sort(key=lambda item: (item[0], item[1]))
    all_events = [item[2] for item in raw_events]
    max_display_events = 15
    omitted_older_count = 0
    if len(all_events) > max_display_events:
        omitted_older_count = len(all_events) - max_display_events
        events = all_events[-max_display_events:]
    else:
        events = all_events

    # 5. Compute field-by-field diffs between consecutive substantive tender rounds
    prev_tender_ev: Optional[Dict[str, Any]] = None
    has_qty_change = False
    for ev in events:
        if ev["role"] == "cancellation_notice" or ev["portal_id"] is None:
            continue
        if prev_tender_ev is not None:
            deltas: List[str] = []
            p_qty = prev_tender_ev.get("qty")
            c_qty = ev.get("qty")
            if p_qty is not None and c_qty is not None and abs(p_qty - c_qty) >= 0.01:
                unit_lbl = ev.get("unit") or prev_tender_ev.get("unit") or ""
                deltas.append(f"Qté : {p_qty:g} → {c_qty:g}" + (f" {unit_lbl}" if unit_lbl else ""))
                has_qty_change = True
            p_li = prev_tender_ev.get("line_item_count") or 0
            c_li = ev.get("line_item_count") or 0
            if p_li and c_li and p_li != c_li:
                deltas.append(f"Lignes : {p_li} → {c_li}")
            txt_delta = _compute_text_delta(prev_tender_ev.get("_raw_text", ""), ev.get("_raw_text", ""))
            if txt_delta:
                deltas.append(txt_delta)
            ev["deltas"] = deltas
        prev_tender_ev = ev

    # Strip internal scratch field
    for ev in events:
        ev.pop("_raw_text", None)

    # 6. Compute unit-rate normalized price projection ONLY for single-line homogeneous tenders
    # (dividing a multi-line contract total by line_items[0].quantity is misleading).
    unit_price_reference: Optional[Dict[str, Any]] = None
    if target_li_count == 1 and target_qty and target_qty > 0 and target_unit_norm:
        priced_candidates = [
            ev for ev in events
            if not ev["is_current"]
            and ev.get("line_item_count") == 1
            and ev.get("amount_ttc") and ev["amount_ttc"] > 0
            and ev.get("qty") and ev["qty"] > 0
            and ev.get("unit_norm") == target_unit_norm
        ]
        if priced_candidates:
            ref_ev = priced_candidates[-1]
            unit_rate = round(ref_ev["amount_ttc"] / ref_ev["qty"], 2)
            projected = round(unit_rate * target_qty, 2)
            is_cancelled_ref = ref_ev["role"] == "cancelled_award"
            unit_price_reference = {
                "source_reference": ref_ev["reference"],
                "source_portal_id": ref_ev["portal_id"],
                "source_winner": ref_ev.get("winner_name"),
                "source_amount_ttc": ref_ev["amount_ttc"],
                "source_qty": ref_ev["qty"],
                "unit_label": target_unit or target_unit_norm,
                "unit_rate_ttc": unit_rate,
                "target_qty": target_qty,
                "projected_amount_ttc": projected,
                "projected_label": _format_mad(projected),
                "is_cancelled_reference": is_cancelled_ref,
                "note_fr": (
                    f"{_format_mad(ref_ev['amount_ttc'])} / {ref_ev['qty']:g} = "
                    f"{_format_mad(unit_rate)} par {target_unit or target_unit_norm} "
                    f"→ {_format_mad(projected)} projeté pour {target_qty:g}"
                    + (" (référence annulée — indicateur seulement)" if is_cancelled_ref else "")
                ),
            }

    # 7. Summary badges for compact uncluttered UX
    cancellation_count = sum(1 for e in events if e["role"] == "cancellation_notice")
    withdrawn_count = sum(1 for e in events if e["role"] == "withdrawn_round")
    infructueux_count = sum(1 for e in events if e["role"] == "infructueux_round")
    stale_conflicts = sum(1 for e in events if e.get("stale_status_conflict"))
    missing_pdf_count = sum(1 for e in events if e.get("evidence_level") == "missing_pdf")
    prior_events = [e for e in events if not e["is_current"]]
    prior_winners = [e["winner_name"] for e in prior_events if e.get("winner_name")]
    incumbent = prior_winners[-1] if prior_winners else None
    has_internal_mismatch = any(e.get("internal_mismatches") for e in events)

    badges: List[str] = []
    if prior_events:
        badges.append(f"{len(all_events)} étapes")
    if cancellation_count:
        badges.append(f"{cancellation_count} annulation(s)")
    if withdrawn_count:
        badges.append(f"{withdrawn_count} retrait(s)")
    if has_qty_change:
        badges.append("Qté modifiée")
    if unit_price_reference and unit_price_reference.get("projected_label"):
        badges.append(f"≈ {unit_price_reference['projected_label']} projeté")
    if stale_conflicts:
        badges.append("Statut contradictoire")

    headline = " · ".join(badges) if badges else ""

    return {
        "target_portal_id": target_pid,
        "buyer_name": buyer_name,
        "events": events,
        "unit_price_reference": unit_price_reference,
        "summary": {
            "show_panel": len(prior_events) > 0,
            "total_events": len(all_events),
            "displayed_events": len(events),
            "omitted_older_count": omitted_older_count,
            "prior_events_count": len(prior_events),
            "cancellation_count": cancellation_count,
            "withdrawn_count": withdrawn_count,
            "infructueux_count": infructueux_count,
            "has_qty_change": has_qty_change,
            "has_internal_mismatch": has_internal_mismatch,
            "stale_conflicts_count": stale_conflicts,
            "missing_pdf_count": missing_pdf_count,
            "incumbent_winner": incumbent,
            "headline_fr": headline,
            "badges": badges,
        },
    }


def format_episode_for_ai_prompt(episode: Optional[Dict[str, Any]]) -> str:
    """Compact factual block injected into ai_runner prompt with strict epistemic guardrails."""
    if not episode or not (episode.get("summary") or {}).get("show_panel"):
        return ""
    lines = ["\nEPISODE_HISTORIQUE (même acheteur, vérifié en base) :"]
    for ev in (episode.get("events") or [])[-12:]:
        parts = [ev.get("date_label") or "—", ev.get("reference") or "?", ev.get("role_label") or ev.get("role") or ""]
        if ev.get("qty") is not None:
            parts.append(f"qté={ev['qty']:g} {ev.get('unit') or ''}".strip())
        if ev.get("amount_label"):
            w = f" ({ev['winner_name']})" if ev.get("winner_name") else ""
            parts.append(f"{ev['amount_label']}{w}")
        parts.append(f"[preuve={ev.get('evidence_level')}]")
        lines.append("- " + " | ".join(parts))
        for d in (ev.get("deltas") or [])[:3]:
            lines.append(f"    Δ {d}")
        for mm in (ev.get("internal_mismatches") or [])[:2]:
            lines.append(f"    ! {mm}")
        if ev.get("motive_status") == "missing_pdf":
            lines.append("    ! Motif officiel NON LU (PDF absent de la base — NE PAS inventer de motif)")
        elif ev.get("motive_status") == "verified_pdf" and ev.get("motive_text"):
            lines.append(f"    Motif PDF: {str(ev['motive_text'])[:160]}")
        if ev.get("stale_status_conflict"):
            lines.append("    ! Conflit de statut en base (attribué malgré décision d'annulation)")
    upr = episode.get("unit_price_reference")
    if upr and upr.get("note_fr"):
        lines.append(f"REPERE_PRIX_UNITAIRE: {upr['note_fr']}")
    return "\n".join(lines)


async def load_procurement_episode(
    session: AsyncSession,
    tender: Tender,
    *,
    recurring_days: int = 1095,
) -> Dict[str, Any]:
    """Thin async DB loader for Procurement Episode (read-only, strictly scoped to tender.buyer_id)."""
    buyer = getattr(tender, "buyer", None)
    buyer_id = getattr(tender, "buyer_id", None)
    buyer_name = buyer.official_name if buyer is not None else ""
    buyer_slug = getattr(buyer, "slug", None) or ""
    if not buyer_id:
        return build_procurement_episode(
            target_tender=tender,
            buyer_name=buyer_name,
            same_buyer_tenders=[],
            same_buyer_awards=[],
        )

    pub = _coerce_utc(getattr(tender, "published_at", None)) or datetime.now(timezone.utc)
    cutoff = pub - timedelta(days=recurring_days)
    hi_cutoff = pub + timedelta(days=90)

    t_rows = (
        await session.execute(
            select(Tender)
            .options(selectinload(Tender.line_items))
            .where(Tender.buyer_id == buyer_id)
            .where(Tender.portal_id != tender.portal_id)
            .where(Tender.published_at >= cutoff)
            .where(Tender.published_at <= hi_cutoff)
            .order_by(desc(Tender.published_at))
            .limit(120)
        )
    ).scalars().all()

    all_pids = [int(tender.portal_id)] + [int(r.portal_id) for r in t_rows]

    aw_filters = [Award.tender_id.in_(all_pids)]
    if buyer_slug:
        aw_filters.append(Award.compound_ref_key.ilike(f"{buyer_slug}:%"))
    elif len((buyer_name or "").strip()) >= 8:
        aw_filters.append(Award.buyer_name_raw.ilike(f"%{buyer_name.strip()}%"))

    aw_rows = (
        await session.execute(
            select(Award)
            .where(or_(*aw_filters))
            .order_by(desc(Award.published_at))
            .limit(150)
        )
    ).scalars().all()

    out_rows = (
        await session.execute(
            select(TenderOutcome).where(TenderOutcome.tender_id.in_(all_pids))
        )
    ).scalars().all()
    outcomes_by_tid = {int(o.tender_id): o for o in out_rows}

    return build_procurement_episode(
        target_tender=tender,
        buyer_name=buyer_name,
        same_buyer_tenders=t_rows,
        same_buyer_awards=aw_rows,
        outcomes_by_tender_id=outcomes_by_tid,
        recurring_days=recurring_days,
    )
