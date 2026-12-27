"""Dispatcher for Agent-scheduled `dossier_reminders` (in-app + email, prorogation-aware).

Runs every 15 minutes via ARQ (`task_dispatch_due_reminders`). Guarantees:
1. Prorogation sync: any scheduled reminder with `offset_days` automatically shifts `remind_at`
   when the linked AO/BDC `deadline_at` is extended.
2. Atomic claim (`FOR UPDATE SKIP LOCKED` on PostgreSQL) preventing duplicate sends.
3. Optional Documents Hub check: if `document_type_code` is linked, verifies whether a valid
   confirmed document is already uploaded before sending.
4. Dual delivery: idempotent `Notification` (`event_type='AGENT_DOSSIER_REMINDER'`) +
   `NotificationDelivery` + HTML/text email via `EmailDispatcher.send_document_email()`
   (inheriting strict RFC 5321 validation and retry/permanent-fail classification).
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from html import escape
import logging
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.alerts.email_dispatcher import EmailDispatcher, is_valid_email
from src.config.settings import settings
from src.engine.agent.submission_audit import compute_reminder_time_from_offset
from src.engine.compliance.notification_service import resolve_document_recipients
from src.engine.compliance.validity_engine import evaluate_document_validity
from src.models.agent import DossierReminder
from src.models.documents_hub import CompanyDocument, ComplianceRule
from src.models.notification import Notification, NotificationDelivery
from src.models.tenant import DEFAULT_TENANT_ID, Tenant
from src.models.tender import Tender
from src.models.user import User

logger = logging.getLogger(__name__)
_CASA = ZoneInfo("Africa/Casablanca")


def _render_reminder_email(
    *,
    company_name: str,
    portal_id: int,
    tender_title: str,
    source_type: str,
    deadline_str: str,
    reminder_text: str,
    document_type_code: Optional[str],
    doc_already_ready: bool,
) -> Tuple[str, str, str]:
    base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
    kind_label = "AO" if (source_type or "").lower() == "ao" else "BDC"
    tender_url = f"{base_url}/dossier/{portal_id}/preparer"
    doc_url = f"{base_url}/documents/vault?action=upload&doc={document_type_code}&return_to=/dossier/{portal_id}/preparer" if document_type_code else f"{base_url}/documents?return_to=/dossier/{portal_id}/preparer"
    badge_bg = "#059669" if doc_already_ready else "#D97706"
    badge_txt = "Pièce déjà conforme dans le coffre" if doc_already_ready else "Rappel programmé — action requise"
    subject = f"[{company_name}] Rappel {kind_label} #{portal_id} : {reminder_text[:72]}"
    text_body = (
        f"RAPPEL PROGRAMMÉ — {company_name}\n"
        f"Dossier  : {kind_label} #{portal_id} — {tender_title}\n"
        f"Clôture  : {deadline_str}\n"
        f"Action   : {reminder_text}\n"
        f"Statut   : {badge_txt}\n\n"
        f"Voir le dossier : {tender_url}\n"
        + (f"Coffre Documents : {doc_url}\n" if document_type_code else "")
    )
    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:20px;color:#0F172A;">
  <div style="max-width:580px;margin:0 auto;background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0;">
    <div style="background:#0F172A;color:#FFFFFF;padding:18px 22px;">
      <div style="display:inline-block;background:{badge_bg};color:#FFFFFF;font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;text-transform:uppercase;">{escape(badge_txt)}</div>
      <h1 style="margin:10px 0 0 0;font-size:18px;line-height:1.35;">{escape(reminder_text)}</h1>
      <div style="margin-top:6px;font-size:12px;color:#CBD5E1;">{escape(kind_label)} #{portal_id} · Clôture : <strong>{escape(deadline_str)}</strong></div>
    </div>
    <div style="padding:20px 22px;font-size:14px;line-height:1.6;color:#334155;">
      <p style="margin:0 0 14px 0;"><strong>Objet :</strong> {escape(tender_title or f'{kind_label} #{portal_id}')}</p>
      <a href="{escape(tender_url)}" style="background:#0F172A;color:#FFFFFF;text-decoration:none;font-weight:600;font-size:13px;padding:10px 16px;border-radius:8px;display:inline-block;margin-right:8px;">Ouvrir le dossier →</a>
      {f'<a href="{escape(doc_url)}" style="background:#10B981;color:#052E16;text-decoration:none;font-weight:700;font-size:13px;padding:10px 16px;border-radius:8px;display:inline-block;">{"Vérifier la pièce" if doc_already_ready else "Déposer / préparer la pièce"}</a>' if document_type_code else ''}
    </div>
    <div style="background:#F8FAFC;border-top:1px solid #E2E8F0;padding:10px 22px;font-size:11px;color:#64748B;">
      Rappel programmé via Mostachar AI ({escape(company_name)}). <a href="{escape(base_url)}/notifications" style="color:#0F766E;">Voir toutes mes notifications</a>
    </div>
  </div>
</body></html>"""
    return subject, text_body, html_body


async def _is_document_already_ready(
    session: AsyncSession,
    *,
    tenant_id: Any,
    document_type_code: str,
    ref_today: date,
    deadline_date: Optional[date],
) -> bool:
    docs = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == tenant_id,
                CompanyDocument.document_type_code == document_type_code,
                CompanyDocument.archived_at.is_(None),
            )
        )
    ).scalars().all()
    if not docs:
        return False
    rule = (
        await session.execute(
            select(ComplianceRule).where(
                ComplianceRule.document_type_code == document_type_code,
                ComplianceRule.is_active.is_(True),
            ).limit(1)
        )
    ).scalar_one_or_none()
    for d in docs:
        ev = evaluate_document_validity(
            verification_status=d.verification_status,
            validity_rule_type=d.validity_rule_type,
            issue_date=d.issue_date,
            expiry_date=d.expiry_date,
            next_review_date=d.next_review_date,
            max_age_days=rule.max_age_days if rule else None,
            estimated_lead_time_days=d.estimated_lead_time_days,
            needs_review_reason=d.needs_review_reason,
            is_tender_specific=d.is_tender_specific,
            target_date=deadline_date,
            today=ref_today,
        )
        if ev.status == "compliant":
            return True
    return False


async def dispatch_due_dossier_reminders(
    session: AsyncSession,
    *,
    now_utc: Optional[datetime] = None,
    send_emails: bool = True,
    dispatcher: Optional[EmailDispatcher] = None,
) -> Dict[str, Any]:
    """Reschedules prorogated relative reminders and dispatches all due `dossier_reminders`."""
    ref_now = now_utc or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    ref_today = ref_now.astimezone(_CASA).date()

    stats: Dict[str, Any] = {
        "rescheduled_prorogation": 0,
        "due_found": 0,
        "cancelled_terminal": 0,
        "delivered": 0,
        "emails_sent": 0,
        "emails_skipped_invalid": 0,
        "failed": 0,
    }

    # 1. Prorogation sync: adjust scheduled reminders anchored via `offset_days`
    rel_rows = (
        await session.execute(
            select(DossierReminder).where(
                DossierReminder.status == "scheduled",
                DossierReminder.offset_days.is_not(None),
            )
        )
    ).scalars().all()
    for rem in rel_rows:
        tender = (
            await session.execute(select(Tender).where(Tender.portal_id == rem.portal_id))
        ).scalar_one_or_none()
        if not tender or not tender.deadline_at:
            continue
        new_dl = tender.deadline_at if tender.deadline_at.tzinfo else tender.deadline_at.replace(tzinfo=timezone.utc)
        old_dl = rem.last_deadline_at
        if old_dl is not None:
            old_cmp = old_dl if old_dl.tzinfo else old_dl.replace(tzinfo=timezone.utc)
            if abs((new_dl - old_cmp).total_seconds()) < 300:
                continue
        new_remind_at, _ = compute_reminder_time_from_offset(new_dl, int(rem.offset_days or 0), now=ref_now)
        rem.remind_at = new_remind_at
        rem.last_deadline_at = new_dl
        stats["rescheduled_prorogation"] += 1

    await session.flush()

    # 2. Claim due reminders (PostgreSQL row locking prevents double-send across workers)
    stmt = select(DossierReminder).where(
        DossierReminder.status == "scheduled",
        DossierReminder.remind_at <= ref_now,
    )
    get_bind = getattr(session, "get_bind", None)
    bind = get_bind() if callable(get_bind) else None
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    due_rows = (await session.execute(stmt.order_by(DossierReminder.remind_at.asc()).limit(100))).scalars().all()
    stats["due_found"] = len(due_rows)
    if not due_rows:
        return stats

    mail = dispatcher or EmailDispatcher()

    for rem in due_rows:
        try:
            nested_fn = getattr(session, "begin_nested", None)
            async with (nested_fn() if callable(nested_fn) else nullcontext()):
                tenant = (
                    await session.execute(select(Tenant).where(Tenant.id == rem.tenant_id))
                ).scalar_one_or_none()
                if not tenant:
                    rem.status = "cancelled"
                    continue
                tender = (
                    await session.execute(select(Tender).where(Tender.portal_id == rem.portal_id))
                ).scalar_one_or_none()
                # Skip & cancel reminder if tender is already cancelled, infructueux, awarded, or replaced
                _terminal_statuses = {"annule", "annulé", "cancelled", "infructueux", "attribue", "attribué", "replaced"}
                t_status = (getattr(tender, "status", None) or "").strip().lower() if tender else ""
                is_terminal = t_status in _terminal_statuses
                if not is_terminal and tender is not None:
                    try:
                        from src.models.tender import TenderOutcome
                        out_row = (
                            await session.execute(
                                select(TenderOutcome.outcome_status).where(TenderOutcome.tender_id == rem.portal_id).limit(1)
                            )
                        ).scalar_one_or_none()
                        if (out_row or "").strip().lower() in _terminal_statuses:
                            is_terminal = True
                    except Exception:
                        pass
                if is_terminal:
                    rem.status = "cancelled"
                    stats["cancelled_terminal"] += 1
                    continue
                tender_title = (tender.title or "") if tender else ""
                source_type = (tender.source_type or "ao") if tender else "ao"
                dl_dt = tender.deadline_at if (tender and tender.deadline_at) else rem.last_deadline_at
                deadline_date = dl_dt.astimezone(_CASA).date() if (dl_dt and dl_dt.tzinfo) else (dl_dt.date() if dl_dt else None)
                deadline_str = (
                    dl_dt.astimezone(_CASA).strftime("%d/%m/%Y à %H:%M")
                    if (dl_dt and dl_dt.tzinfo)
                    else (dl_dt.strftime("%d/%m/%Y") if dl_dt else "Non publiée")
                )

                doc_ready = False
                if rem.document_type_code:
                    doc_ready = await _is_document_already_ready(
                        session,
                        tenant_id=rem.tenant_id,
                        document_type_code=rem.document_type_code,
                        ref_today=ref_today,
                        deadline_date=deadline_date,
                    )

                # Resolve target recipients (creator user if known, else tenant admin/analyst)
                rec = await resolve_document_recipients(session, tenant)
                target_in_app: List[str] = []
                target_emails: List[str] = []
                if rem.user_id is not None:
                    creator = (
                        await session.execute(select(User).where(User.id == rem.user_id))
                    ).scalar_one_or_none()
                    if creator and creator.email:
                        clean_u = creator.email.strip().lower()
                        target_in_app = [clean_u]
                        if is_valid_email(clean_u):
                            target_emails = [clean_u]
                        elif tenant.id == DEFAULT_TENANT_ID and settings.alert_recipient_email and is_valid_email(settings.alert_recipient_email):
                            target_emails = [settings.alert_recipient_email.strip().lower()]
                        else:
                            stats["emails_skipped_invalid"] += 1
                if not target_in_app:
                    target_in_app = rec["in_app_users"]
                if not target_emails:
                    target_emails = rec["email_recipients"]
                    stats["emails_skipped_invalid"] += len(rec["skipped_invalid"])

                kind_label = "AO" if source_type.lower() == "ao" else "BDC"
                action_url = (
                    f"/documents/vault?action=upload&doc={rem.document_type_code}"
                    if rem.document_type_code
                    else (f"/ao/{rem.portal_id}" if kind_label == "AO" else f"/#tender={rem.portal_id}")
                )
                prefix = "✅ Pièce déjà conforme — " if doc_ready else "⏰ Rappel — "
                title = f"{prefix}{kind_label} #{rem.portal_id} : {rem.text}"[:512]
                body = (
                    f"Clôture : {deadline_str}. "
                    + (
                        "La pièce liée est déjà valide et vérifiée dans votre coffre."
                        if doc_ready
                        else "Ouvrez le dossier ou le coffre documentaire pour préparer la pièce à temps."
                    )
                )
                dedupe_key = f"dossier_rem:{rem.id}"

                created_notifs: List[Notification] = []
                for u_email in target_in_app:
                    exists = (
                        await session.execute(
                            select(Notification).where(
                                Notification.tenant_id == rem.tenant_id,
                                Notification.user_email == u_email,
                                Notification.dedupe_key == dedupe_key,
                            ).limit(1)
                        )
                    ).scalar_one_or_none()
                    if exists is not None:
                        continue
                    notif = Notification(
                        tenant_id=rem.tenant_id,
                        user_email=u_email,
                        priority="P2" if doc_ready else "P1",
                        category="compliance" if rem.document_type_code else "deadline",
                        event_type="AGENT_DOSSIER_REMINDER",
                        dedupe_key=dedupe_key,
                        portal_id=rem.portal_id if tender else None,
                        source_type=source_type,
                        title=title,
                        body=body,
                        payload={
                            "reminder_id": str(rem.id),
                            "portal_id": rem.portal_id,
                            "document_type_code": rem.document_type_code,
                            "doc_already_ready": doc_ready,
                            "offset_days": rem.offset_days,
                        },
                        action_url=action_url,
                    )
                    session.add(notif)
                    await session.flush()
                    session.add(
                        NotificationDelivery(
                            tenant_id=rem.tenant_id,
                            notification_id=notif.id,
                            channel="in_app",
                            status="sent",
                            sent_at=ref_now,
                        )
                    )
                    if send_emails:
                        session.add(
                            NotificationDelivery(
                                tenant_id=rem.tenant_id,
                                notification_id=notif.id,
                                channel="email_instant",
                                status="pending",
                            )
                        )
                    created_notifs.append(notif)

                if send_emails and target_emails:
                    subj, txt, html = _render_reminder_email(
                        company_name=tenant.company_name,
                        portal_id=rem.portal_id,
                        tender_title=tender_title,
                        source_type=source_type,
                        deadline_str=deadline_str,
                        reminder_text=rem.text,
                        document_type_code=rem.document_type_code,
                        doc_already_ready=doc_ready,
                    )
                    any_ok = False
                    last_status = "failed"
                    last_err: Optional[str] = None
                    for to_addr in target_emails:
                        ok, status_str, err = await mail.send_document_email(
                            to_email=to_addr,
                            subject=subj,
                            text_body=txt,
                            html_body=html,
                            email_type="agent_reminder",
                            tenant_id=str(rem.tenant_id),
                            items_count=1,
                        )
                        last_status = status_str
                        last_err = err
                        if ok:
                            stats["emails_sent"] += 1
                            any_ok = True
                    p_delivs = (
                        await session.execute(
                            select(NotificationDelivery)
                            .join(Notification, Notification.id == NotificationDelivery.notification_id)
                            .where(
                                Notification.tenant_id == rem.tenant_id,
                                Notification.dedupe_key == dedupe_key,
                                NotificationDelivery.channel == "email_instant",
                                NotificationDelivery.status == "pending",
                            )
                        )
                    ).scalars().all()
                    for dr in p_delivs:
                        dr.status = "sent" if any_ok else last_status
                        dr.error_message = None if any_ok else last_err
                        if any_ok:
                            dr.sent_at = ref_now

                rem.status = "delivered"
                rem.delivered_at = ref_now
                stats["delivered"] += 1
        except Exception as exc:
            stats["failed"] += 1
            logger.warning(f"dispatch_due_dossier_reminders failed for {rem.id}: {exc}")

    return stats
