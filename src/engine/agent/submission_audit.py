"""Pre-submission dossier audit, submission pack builder, decisions, reminders & recap (Prompt 5).

Invariants:
- All audit checks are deterministic and worded as "indicatif".
- Never claim an offer is compliant or will win; always list `not_checked` items.
- Spoken audit delivers blockers first, max 3 at a time, then asks "Je corrige la première ?".
- Reminders use `Africa/Casablanca` timezone and are idempotent (never duplicate on replay).
- Submitting to the portal and signing remain strictly human steps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid
import zipfile
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import DossierDecision, DossierReminder
from src.models.preparation import TenderPreparation

CASABLANCA_TZ = ZoneInfo("Africa/Casablanca")
MAX_PORTAL_FILE_BYTES = 25 * 1024 * 1024
ALLOWED_PORTAL_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".zip", ".doc", ".xls"}

DEFAULT_NOT_CHECKED = [
    "signatures manuscrites ou électroniques",
    "formatage et validation côté portail marchespublics.gov.ma",
    "recevabilité finale par la commission d'ouverture des plis",
]

PORTAL_SLOTS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("01_declaration_honneur", "Déclaration sur l'honneur", ("declaration", "honneur")),
    ("02_acte_engagement", "Acte d'engagement", ("acte", "engagement")),
    ("03_devis_bordereau", "Devis / BPDE", ("devis", "bpde", "bordereau")),
    ("04_dossier_technique", "Dossier technique", ("technique", "methodologie")),
    ("05_attestations", "Attestations fiscales / CNSS", ("attestation", "cnss", "fiscale")),
)


def _to_uuid(val: Any) -> uuid.UUID:
    return val if isinstance(val, uuid.UUID) else uuid.UUID(str(val))


def _to_casablanca(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CASABLANCA_TZ)


def _parse_iso_dt(val: Any) -> Optional[datetime]:
    if isinstance(val, datetime):
        return _to_casablanca(val)
    if not val:
        return None
    s = str(val).strip().replace("Z", "+00:00")
    try:
        return _to_casablanca(datetime.fromisoformat(s))
    except ValueError:
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=CASABLANCA_TZ)
            except ValueError:
                pass
    return None


def _dec(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"))
    except Exception:
        return None


def run_pre_submission_audit(
    *,
    portal_id: int,
    deadline_at: Any = None,
    now: Optional[datetime] = None,
    totals_by_doc: Optional[Dict[str, Any]] = None,
    identifiers_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
    bordereau_lines: Sequence[Dict[str, Any]] = (),
    evidence_items: Sequence[Dict[str, Any]] = (),
    required_docs: Sequence[Dict[str, Any]] = (),
    files: Sequence[Dict[str, Any]] = (),
    placeholders_found: Sequence[str] = (),
    only_check_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run deterministic pre-submission checks (indicatif only; never claims compliance)."""
    issues: List[Dict[str, Any]] = []
    ref_now = _to_casablanca(now or datetime.now(timezone.utc))
    dl = _parse_iso_dt(deadline_at)

    def _want(cid: str) -> bool:
        return only_check_id is None or only_check_id == cid

    # 1. Totals match across devis / acte / excel (incl. TVA)
    if _want("totals_mismatch") and totals_by_doc and len(totals_by_doc) >= 2:
        norm_totals = {k: _dec(v) for k, v in totals_by_doc.items() if _dec(v) is not None}
        if len(set(norm_totals.values())) > 1:
            detail = ", ".join(f"{k}: {v} DH TTC" for k, v in sorted(norm_totals.items()))
            issues.append({
                "check_id": "totals_mismatch",
                "severity": "blocker",
                "message": f"Écart de total TTC (TVA incluse) entre les documents ({detail}).",
                "fix_proposal": {
                    "kind": "update_pricing",
                    "risk_tier": 2,
                    "label": "Régénérer et aligner les totaux devis, acte d'engagement et Excel.",
                },
            })

    # 2. Company identifiers identical across documents
    if _want("identifiers_mismatch") and identifiers_by_doc and len(identifiers_by_doc) >= 2:
        keys = set().union(*(d.keys() for d in identifiers_by_doc.values() if isinstance(d, dict)))
        for k in sorted(keys):
            vals = {
                doc_name: str(d[k]).strip()
                for doc_name, d in identifiers_by_doc.items()
                if isinstance(d, dict) and d.get(k) not in (None, "")
            }
            if len(set(vals.values())) > 1:
                issues.append({
                    "check_id": "identifiers_mismatch",
                    "severity": "blocker",
                    "message": f"Identifiant « {k} » divergent entre les documents : {vals}.",
                    "fix_proposal": {
                        "kind": "update_company_field",
                        "risk_tier": 2,
                        "field": k,
                        "label": f"Uniformiser « {k} » depuis le profil entreprise.",
                    },
                })
                break

    # 3. Unpriced bordereau lines
    if _want("unpriced_line"):
        unpriced = []
        for ln in bordereau_lines or []:
            pu = _dec(ln.get("unit_cost_ht") if ln.get("unit_cost_ht") is not None else ln.get("unit_price_ht"))
            if pu is None or pu <= Decimal("0"):
                unpriced.append(ln.get("line_no") or ln.get("num") or "?")
        if unpriced:
            issues.append({
                "check_id": "unpriced_line",
                "severity": "blocker",
                "message": f"Ligne(s) du bordereau sans prix : {', '.join(str(x) for x in unpriced)}.",
                "fix_proposal": {
                    "kind": "update_pricing",
                    "risk_tier": 2,
                    "lines": unpriced,
                    "label": f"Saisir le prix unitaire HT pour la ligne {unpriced[0]}.",
                },
            })

    # 4. Attestations expiring before deadline
    if _want("expired_attestation"):
        for ev in evidence_items or []:
            exp = _parse_iso_dt(ev.get("expires_at"))
            if exp is None:
                continue
            cutoff = dl or ref_now
            if exp < cutoff:
                name = ev.get("name") or ev.get("label") or "Attestation"
                issues.append({
                    "check_id": "expired_attestation",
                    "severity": "blocker",
                    "message": f"{name} expire le {exp.strftime('%d/%m/%Y')}, avant la clôture ({cutoff.strftime('%d/%m/%Y')}).",
                    "fix_proposal": {
                        "kind": "update_checklist",
                        "risk_tier": 1,
                        "item": f"Renouveler {name}",
                        "label": f"Ajouter le renouvellement de « {name} » à la checklist.",
                    },
                })
                break

    # 5. Required pieces from dossier_requirements missing
    if _want("missing_required_doc"):
        missing_reqs = [
            r.get("text") or r.get("req_id")
            for r in (required_docs or [])
            if r.get("class") in ("eliminatory", "mandatory") and r.get("status") == "missing"
        ]
        if missing_reqs:
            issues.append({
                "check_id": "missing_required_doc",
                "severity": "blocker",
                "message": f"Pièce(s) obligatoire(s) manquante(s) : {', '.join(str(x) for x in missing_reqs[:3])}.",
                "fix_proposal": {
                    "kind": "update_checklist",
                    "risk_tier": 1,
                    "item": f"Ajouter {missing_reqs[0]}",
                    "label": f"Ajouter « {missing_reqs[0]} » à la checklist.",
                },
            })

    # 6. File type / size / name within portal limits
    if _want("file_limits"):
        for f in files or []:
            fname = str(f.get("file_name") or "")
            size = int(f.get("size_bytes") or 0)
            ext = ("." + fname.rsplit(".", 1)[-1].lower()) if "." in fname else ""
            if size > MAX_PORTAL_FILE_BYTES or (ext and ext not in ALLOWED_PORTAL_EXTENSIONS) or len(fname) > 180:
                issues.append({
                    "check_id": "file_limits",
                    "severity": "warning",
                    "message": f"Fichier hors limite portail : {fname} ({size} octets).",
                    "fix_proposal": {
                        "kind": "update_checklist",
                        "risk_tier": 1,
                        "item": f"Compresser ou renommer {fname}",
                        "label": f"Vérifier le format et la taille de {fname}.",
                    },
                })
                break

    # 7. Signature/date placeholders remaining
    if _want("placeholders"):
        if placeholders_found:
            issues.append({
                "check_id": "placeholders",
                "severity": "warning",
                "message": f"Champs à compléter détectés : {', '.join(str(p) for p in placeholders_found[:3])}.",
                "fix_proposal": {
                    "kind": "update_checklist",
                    "risk_tier": 1,
                    "item": "Compléter les champs [À COMPLÉTER] avant signature",
                    "label": "Compléter la date et les champs restants avant signature.",
                },
            })

    # 8. Deadline in Casablanca time
    deadline_info: Optional[Dict[str, Any]] = None
    if dl is not None:
        hours_left = round((dl - ref_now).total_seconds() / 3600.0, 1)
        deadline_info = {
            "timezone": "Africa/Casablanca",
            "deadline_iso": dl.isoformat(),
            "hours_remaining": hours_left,
        }
        if _want("deadline_urgent") and hours_left <= 24:
            issues.append({
                "check_id": "deadline_urgent",
                "severity": "blocker" if hours_left <= 0 else "warning",
                "message": (
                    f"Échéance dépassée ({dl.strftime('%d/%m/%Y %H:%M')} Casablanca)."
                    if hours_left <= 0
                    else f"Échéance proche : {hours_left:g}h restantes ({dl.strftime('%d/%m/%Y %H:%M')} Casablanca)."
                ),
                "fix_proposal": {
                    "kind": "set_reminder",
                    "risk_tier": 1,
                    "label": "Programmer un rappel immédiat.",
                },
            })

    # Blockers first
    sev_rank = {"blocker": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda x: sev_rank.get(x["severity"], 9))
    spoken_batch = issues[:3]

    if spoken_batch:
        lines = [f"{i+1}. {it['message']}" for i, it in enumerate(spoken_batch)]
        spoken_summary = (
            f"Audit indicatif ({len(issues)} point(s)) : "
            + " ".join(lines)
            + " Je corrige la première ?"
        )
    else:
        spoken_summary = (
            "Audit indicatif : aucun blocage détecté sur les contrôles effectués. "
            "N'oubliez pas la vérification finale humaine et les signatures avant dépôt."
        )

    return {
        "portal_id": int(portal_id),
        "status_label": "indicatif",
        "issue_count": len(issues),
        "blocker_count": sum(1 for i in issues if i["severity"] == "blocker"),
        "issues": issues,
        "spoken_batch": spoken_batch,
        "spoken_summary": spoken_summary,
        "deadline_casablanca": deadline_info,
        "not_checked": list(DEFAULT_NOT_CHECKED),
        "claims_compliance": False,
    }


def compliance_matrix_to_audit_inputs(matrix: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Converts a Documents Hub compliance matrix into `(evidence_items, required_docs)` for `run_pre_submission_audit`."""
    evidence_items: List[Dict[str, Any]] = []
    required_docs: List[Dict[str, Any]] = []
    for row in (matrix or {}).get("rows") or []:
        required_docs.append({
            "name": row.get("requirement") or row.get("document_type_code") or "Pièce",
            "stage": row.get("required_stage") or "bid_submission",
            "mandatory": bool(row.get("is_mandatory", True)),
            "status": row.get("compliance_status"),
        })
        if row.get("matched_document_id"):
            evidence_items.append({
                "id": row["matched_document_id"],
                "title": row.get("matched_document_title") or row.get("requirement"),
                "status": "ok" if row.get("compliance_status") == "compliant" else "invalid",
                "expiry_date": (row.get("evidence_snapshot") or {}).get("expiry_date"),
                "verification_status": row.get("verification_status"),
            })
    return evidence_items, required_docs


def build_submission_pack_zip(
    *,
    portal_id: int,
    files: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Order and name files by portal upload slot and produce a real ZIP in memory."""
    slot_status: List[Dict[str, Any]] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for slot_prefix, slot_label, keywords in PORTAL_SLOTS:
            matched_file: Optional[Dict[str, Any]] = None
            for f in files or []:
                fname = str(f.get("file_name") or "").lower()
                if any(kw in fname for kw in keywords):
                    matched_file = f
                    break
            if matched_file is not None:
                orig = str(matched_file.get("file_name") or "doc.pdf")
                ext = ("." + orig.rsplit(".", 1)[-1].lower()) if "." in orig else ".pdf"
                arc_name = f"{slot_prefix}{ext}"
                content = matched_file.get("content_bytes") or b""
                if isinstance(content, str):
                    content = content.encode("utf-8")
                zf.writestr(arc_name, content)
                slot_status.append({"slot": slot_prefix, "label": slot_label, "status": "ready", "file_name": arc_name})
            else:
                slot_status.append({"slot": slot_prefix, "label": slot_label, "status": "missing", "file_name": None})

    zip_bytes = buf.getvalue()
    ready_count = sum(1 for s in slot_status if s["status"] == "ready")
    return {
        "ok": True,
        "portal_id": int(portal_id),
        "file_name": f"dossier_soumission_{int(portal_id)}.zip",
        "bytes_size": len(zip_bytes),
        "ready_slots": ready_count,
        "total_slots": len(PORTAL_SLOTS),
        "slots": slot_status,
        "spoken_summary": f"Pack de soumission préparé : {ready_count} emplacement(s) sur {len(PORTAL_SLOTS)} prêt(s).",
    }


async def apply_set_decision(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    user_id: Any,
    decision: str,
    reason: str,
    suggested_decision: Optional[str] = None,
    suggested_confidence: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    uid = _to_uuid(user_id) if user_id is not None else None
    norm_dec = (decision or "").strip().lower()
    if norm_dec not in ("go", "à étudier", "a etudier", "study", "no-go", "no_go"):
        raise ValueError(f"Décision invalide : {decision}")
    if norm_dec in ("a etudier", "study"):
        norm_dec = "à étudier"
    elif norm_dec == "no_go":
        norm_dec = "no-go"

    row = DossierDecision(
        id=uuid.uuid4(),
        tenant_id=tid,
        portal_id=int(portal_id),
        user_id=uid,
        decision=norm_dec,
        reason=(reason or "").strip(),
        suggested_decision=suggested_decision,
        suggested_confidence=suggested_confidence,
    )
    session.add(row)
    await session.flush()
    before_snap = {"decision_id": str(row.id)}
    return before_snap, {
        "decision_id": str(row.id),
        "portal_id": int(portal_id),
        "decision": norm_dec,
        "reason": row.reason,
        "suggested_decision": suggested_decision,
        "suggested_confidence": suggested_confidence,
    }


async def undo_set_decision(session: AsyncSession, *, before_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    did = before_snapshot.get("decision_id")
    if not did:
        return {"restored": False}
    row = (
        await session.execute(select(DossierDecision).where(DossierDecision.id == _to_uuid(did)))
    ).scalar_one_or_none()
    if row is not None:
        await session.delete(row)
        await session.flush()
    return {"restored": True}


async def apply_update_checklist(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    item: str,
    done: bool,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    pid = int(portal_id)
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == pid,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        prep = TenderPreparation(tenant_id=tid, portal_id=pid, checklist=[], sourcing_items=[], analysis_meta={})
        session.add(prep)
        await session.flush()

    before_snap = {"portal_id": pid, "checklist": [dict(c) if isinstance(c, dict) else c for c in (prep.checklist or [])]}
    new_list = [dict(c) if isinstance(c, dict) else {"label": str(c), "done": False} for c in (prep.checklist or [])]
    clean_item = (item or "").strip()
    found = False
    for entry in new_list:
        label = str(entry.get("label") or entry.get("item") or entry.get("title") or "")
        if label.lower() == clean_item.lower():
            entry["done"] = bool(done)
            found = True
            break
    if not found:
        new_list.append({"label": clean_item, "done": bool(done)})

    prep.checklist = new_list
    prep.updated_by = "agent_checklist"
    await session.flush()
    return before_snap, {"portal_id": pid, "item": clean_item, "done": bool(done), "checklist_count": len(new_list)}


async def undo_update_checklist(
    session: AsyncSession,
    *,
    tenant_id: Any,
    before_snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    tid = _to_uuid(tenant_id)
    pid = int(before_snapshot.get("portal_id") or 0)
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == pid,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        return {"restored": False}
    prep.checklist = list(before_snapshot.get("checklist") or [])
    await session.flush()
    return {"restored": True}


def compute_default_reminder_time(deadline_at: Any = None, now: Optional[datetime] = None) -> datetime:
    """Default reminder: deadline minus 24h in `Africa/Casablanca`."""
    dl = _parse_iso_dt(deadline_at)
    if dl is not None:
        return dl - timedelta(hours=24)
    return _to_casablanca(now or datetime.now(timezone.utc)) + timedelta(hours=24)


def compute_reminder_time_from_offset(
    deadline_at: Any,
    offset_days: int,
    *,
    now: Optional[datetime] = None,
) -> Tuple[datetime, bool]:
    """Computes `deadline - offset_days` at 08:30 Africa/Casablanca.

    Returns `(remind_at_casa, clamped_to_now)` where `clamped_to_now` is True if the
    computed date had already passed (so the reminder fires on the next 15-min cycle).
    """
    ref_now = _to_casablanca(now or datetime.now(timezone.utc))
    dl = _parse_iso_dt(deadline_at)
    if dl is None:
        return ref_now + timedelta(hours=1), True
    dl_local = _to_casablanca(dl)
    target = (dl_local - timedelta(days=max(0, int(offset_days)))).replace(
        hour=8, minute=30, second=0, microsecond=0
    )
    if target <= ref_now:
        return ref_now + timedelta(minutes=2), True
    return target, False


async def apply_set_reminder(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    user_id: Any,
    when: Any,
    text: str,
    deadline_at: Any = None,
    offset_days: Optional[int] = None,
    offset_hours: Optional[int] = None,
    document_type_code: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    uid = _to_uuid(user_id) if user_id is not None else None
    dl_dt = _parse_iso_dt(deadline_at)
    clean_doc_type = (document_type_code or "").strip() or None
    clean_offset = int(offset_days) if offset_days is not None else None
    clean_offset_h = int(offset_hours) if offset_hours is not None else None
    if when:
        remind_dt = _parse_iso_dt(when) or compute_default_reminder_time(deadline_at)
    elif clean_offset_h is not None:
        from src.engine.agent.notification_tools import compute_reminder_time_from_hours
        remind_dt, _ = compute_reminder_time_from_hours(dl_dt, clean_offset_h)
    elif clean_offset is not None and dl_dt is not None:
        remind_dt, _ = compute_reminder_time_from_offset(dl_dt, clean_offset)
    else:
        remind_dt = compute_default_reminder_time(deadline_at)
    clean_text = (text or f"Rappel dossier #{portal_id}").strip()
    idem_key = hashlib.sha256(
        f"{tid}|{int(portal_id)}|{remind_dt.isoformat()}|{clean_doc_type or ''}|{clean_text.lower()}".encode("utf-8")
    ).hexdigest()

    existing = (
        await session.execute(
            select(DossierReminder).where(DossierReminder.idempotency_key == idem_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {"reminder_id": str(existing.id), "existed": True}, {
            "reminder_id": str(existing.id),
            "portal_id": int(portal_id),
            "remind_at": existing.remind_at.isoformat(),
            "timezone": "Africa/Casablanca",
            "text": existing.text,
            "document_type_code": existing.document_type_code,
            "offset_days": existing.offset_days,
            "replayed": True,
        }

    row = DossierReminder(
        id=uuid.uuid4(),
        tenant_id=tid,
        portal_id=int(portal_id),
        user_id=uid,
        remind_at=remind_dt,
        text=clean_text,
        document_type_code=clean_doc_type,
        offset_days=clean_offset,
        last_deadline_at=dl_dt,
        channel="in_app_and_email",
        status="scheduled",
        idempotency_key=idem_key,
    )
    session.add(row)
    await session.flush()
    return {"reminder_id": str(row.id), "existed": False}, {
        "reminder_id": str(row.id),
        "portal_id": int(portal_id),
        "remind_at": remind_dt.isoformat(),
        "timezone": "Africa/Casablanca",
        "text": clean_text,
        "document_type_code": clean_doc_type,
        "offset_days": clean_offset,
        "replayed": False,
    }


async def undo_set_reminder(session: AsyncSession, *, before_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    if before_snapshot.get("existed"):
        return {"restored": True}
    rid = before_snapshot.get("reminder_id")
    if not rid:
        return {"restored": False}
    row = (
        await session.execute(select(DossierReminder).where(DossierReminder.id == _to_uuid(rid)))
    ).scalar_one_or_none()
    if row is not None:
        row.status = "cancelled"
        await session.flush()
    return {"restored": True}


async def build_three_sentence_session_recap(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    decided: Optional[str] = None,
    changed: Optional[Sequence[str]] = None,
    remaining: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Produce a 3-sentence spoken recap and append it to the dossier journal (`TenderPreparation.notes`)."""
    s1 = f"Décision enregistrée : {decided}." if decided else "Aucune décision finale n'a encore été enregistrée."
    s2 = f"Modifications appliquées : {', '.join(changed)}." if changed else "Aucune modification de chiffrage ou de pièce n'a été appliquée."
    s3 = f"Il reste à faire : {', '.join(remaining)}." if remaining else "Il ne reste que la vérification humaine finale et les signatures."
    recap = f"{s1} {s2} {s3}"

    tid = _to_uuid(tenant_id)
    pid = int(portal_id)
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == pid,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        prep = TenderPreparation(tenant_id=tid, portal_id=pid, checklist=[], sourcing_items=[], analysis_meta={}, notes="")
        session.add(prep)
        await session.flush()

    stamp = datetime.now(CASABLANCA_TZ).strftime("%d/%m/%Y %H:%M")
    prev = (prep.notes or "").strip()
    prep.notes = f"{prev}\n[{stamp}] {recap}".strip()
    await session.flush()
    return {"portal_id": pid, "recap": recap, "saved_to_journal": True}
