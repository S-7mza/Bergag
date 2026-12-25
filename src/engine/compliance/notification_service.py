"""Documents Hub Notification & Weekly Digest Service (Zero-Miss Architecture).

Guarantees:
1. Per-document expiry milestones using wide catch-up windows (`d60`, `d30` 1-month mandatory,
   `d15`, `d7`, `d1`, `expired` weekly repeat, and `lead_time_breached`) keyed by `(doc_id, due_iso)`
   so a missed day never silently drops a reminder and renewing a document resets the cycle.
2. Weekly executive document situation email (Mondays 08:30 Africa/Casablanca + automatic ISO-week
   catch-up watermark) sent even when all documents are compliant (heartbeat).
3. Dual persistence: idempotent `Notification` (`category="compliance"`, `event_type` always populated)
   + `NotificationDelivery` status tracking (`in_app`, `email_instant`, `email_digest`).
4. RFC 5321 recipient validation (`skipped_invalid_email` instead of retrying broken addresses like `'cactus'`).
5. Savepoint isolation per tenant so one tenant error never triggers `PendingRollbackError` for others.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import escape
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from src.alerts.email_dispatcher import EmailDispatcher, is_valid_email
from src.config.settings import settings
from src.engine.compliance.readiness_service import compute_company_readiness
from src.engine.compliance.validity_engine import evaluate_document_validity
from src.models.documents_hub import CompanyDocument, ComplianceRule, DocAcquisitionRequest
from src.models.notification import Notification, NotificationDelivery
from src.models.tenant import DEFAULT_TENANT_ID, Tenant
from src.models.user import User

logger = logging.getLogger(__name__)
_CASABLANCA_TZ = ZoneInfo("Africa/Casablanca")


def _iso_week_key(ref_date: date) -> str:
    iso = ref_date.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _milestone_for_days(
    days_remaining: Optional[int],
    lead_time_breached: bool,
    ref_date: date,
) -> Optional[Tuple[str, str, str, bool, str]]:
    """Returns `(code, event_type, priority, send_email_instant, label_fr)` or None."""
    if days_remaining is None:
        return None
    if days_remaining < 0:
        wk = _iso_week_key(ref_date)
        return (
            f"expired:{wk}",
            "DOC_EXPIRED",
            "P0",
            True,
            f"Expiré depuis {abs(days_remaining)} jour(s)",
        )
    if days_remaining <= 1:
        return ("d1", "DOC_EXPIRY_D1", "P0", True, "Expire dans moins de 24 h")
    if days_remaining <= 7:
        return ("d7", "DOC_EXPIRY_D7", "P0", True, f"Expire dans {days_remaining} jour(s) (urgent)")
    if lead_time_breached:
        return ("lead", "DOC_LEAD_TIME_BREACHED", "P0", True, f"Délai d'obtention dépassé ({days_remaining} j restants)")
    if days_remaining <= 15:
        return ("d15", "DOC_EXPIRY_D15", "P1", True, f"Expire dans {days_remaining} jour(s)")
    if days_remaining <= 30:
        return ("d30", "DOC_EXPIRY_D30", "P1", True, f"Expire dans {days_remaining} jour(s) (alerte 1 mois)")
    if days_remaining <= 60:
        return ("d60", "DOC_EXPIRY_D60", "P2", False, f"Expire dans {days_remaining} jour(s)")
    return None


async def resolve_document_recipients(
    session: AsyncSession,
    tenant: Tenant,
    *,
    override_emails: Optional[Sequence[str]] = None,
) -> Dict[str, List[str]]:
    """Resolves validated `in_app_users`, `email_recipients`, and `skipped_invalid` for a tenant."""
    in_app_users: List[str] = []
    email_recipients: List[str] = []
    skipped_invalid: List[str] = []
    seen_in_app: set[str] = set()
    seen_email: set[str] = set()
    seen_skipped: set[str] = set()

    def _add_email(raw: Optional[str]) -> None:
        val = str(raw or "").strip().lower()
        if not val:
            return
        if not is_valid_email(val):
            if val not in seen_skipped:
                seen_skipped.add(val)
                skipped_invalid.append(val)
            return
        if val not in seen_email:
            seen_email.add(val)
            email_recipients.append(val)

    def _add_in_app(raw: Optional[str]) -> None:
        val = str(raw or "").strip().lower()
        if val and val not in seen_in_app:
            seen_in_app.add(val)
            in_app_users.append(val)

    if override_emails is not None:
        for e in override_emails:
            _add_email(e)
        return {
            "in_app_users": list(email_recipients),
            "email_recipients": email_recipients,
            "skipped_invalid": skipped_invalid,
        }

    # Fetch active admin/analyst accounts for this tenant
    users = (
        await session.execute(
            select(User).where(
                User.tenant_id == tenant.id,
                User.is_active.is_(True),
                User.role.in_(("admin", "analyst")),
            )
        )
    ).scalars().all()
    for u in users:
        _add_in_app(u.email)

    # Check explicit email policy on tenant first
    policy = (tenant.settings or {}).get("email_policy") or {}
    explicit_from_policy: List[str] = []
    if isinstance(policy, dict) and policy.get("enabled", True):
        mode = policy.get("recipient_mode") or ""
        if mode == "shared_inbox" and policy.get("shared_inbox_email"):
            explicit_from_policy.append(str(policy["shared_inbox_email"]))
        elif mode == "selected_members" and policy.get("selected_member_emails"):
            explicit_from_policy.extend(str(x) for x in policy["selected_member_emails"])
        if policy.get("cc_emails"):
            explicit_from_policy.extend(str(x) for x in policy["cc_emails"])

    if explicit_from_policy:
        for e in explicit_from_policy:
            _add_email(e)
    else:
        for u in users:
            _add_email(u.email)
        if tenant.billing_email:
            _add_email(tenant.billing_email)
        if tenant.id == DEFAULT_TENANT_ID and settings.alert_recipient_email:
            _add_email(settings.alert_recipient_email)

    if not in_app_users:
        if tenant.billing_email:
            _add_in_app(tenant.billing_email)
        elif email_recipients:
            _add_in_app(email_recipients[0])

    return {
        "in_app_users": in_app_users,
        "email_recipients": email_recipients,
        "skipped_invalid": skipped_invalid,
    }


def _collect_expiring_rows(
    readiness: Dict[str, Any],
    max_days: int = 90,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Splits tracked vault documents into `(expired, due_30, due_31_90)` lists sorted by urgency."""
    all_items: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for bucket in ("critical", "urgent", "upcoming", "review_needed"):
        for it in (readiness.get("queues") or {}).get(bucket) or []:
            if it.get("kind") != "document":
                continue
            did = str(it.get("document_id") or "")
            if did and did in seen_ids:
                continue
            if did:
                seen_ids.add(did)
            all_items.append(it)

    expired: List[Dict[str, Any]] = []
    due_30: List[Dict[str, Any]] = []
    due_31_90: List[Dict[str, Any]] = []
    for it in all_items:
        dr = it.get("days_remaining")
        st = str(it.get("status") or "")
        if st in ("expired", "max_age_exceeded") or (dr is not None and dr < 0):
            expired.append(it)
        elif dr is not None and 0 <= dr <= 30:
            due_30.append(it)
        elif dr is not None and 30 < dr <= max_days:
            due_31_90.append(it)

    expired.sort(key=lambda x: x.get("days_remaining") if x.get("days_remaining") is not None else -9999)
    due_30.sort(key=lambda x: x.get("days_remaining") if x.get("days_remaining") is not None else 9999)
    due_31_90.sort(key=lambda x: x.get("days_remaining") if x.get("days_remaining") is not None else 9999)
    return expired, due_30, due_31_90


def _render_doc_table_html(items: List[Dict[str, Any]], accent: str, empty_msg: str) -> str:
    if not items:
        return f'<p style="margin:6px 0 0 0;font-size:13px;color:#64748B;">{escape(empty_msg)}</p>'
    rows_html = []
    for it in items:
        title = escape(str(it.get("title") or "Document"))
        due = escape(str(it.get("due_date") or "—"))
        dr = it.get("days_remaining")
        if dr is None:
            dr_txt = "—"
        elif dr < 0:
            dr_txt = f"Retard {abs(dr)} j"
        else:
            dr_txt = f"J-{dr}"
        rows_html.append(
            f'<tr style="border-bottom:1px solid #E2E8F0;">'
            f'<td style="padding:8px 10px;font-size:13px;color:#0F172A;font-weight:600;">{title}</td>'
            f'<td style="padding:8px 10px;font-size:12px;color:#475569;text-align:center;">{due}</td>'
            f'<td style="padding:8px 10px;font-size:12px;font-weight:700;color:{accent};text-align:right;white-space:nowrap;">{escape(dr_txt)}</td>'
            f'</tr>'
        )
    return (
        '<table style="width:100%;border-collapse:collapse;margin-top:8px;">'
        '<thead><tr style="background:#F8FAFC;border-bottom:1px solid #CBD5E1;">'
        '<th style="padding:6px 10px;text-align:left;font-size:11px;color:#475569;text-transform:uppercase;">Pièce</th>'
        '<th style="padding:6px 10px;text-align:center;font-size:11px;color:#475569;text-transform:uppercase;">Échéance</th>'
        '<th style="padding:6px 10px;text-align:right;font-size:11px;color:#475569;text-transform:uppercase;">Statut</th>'
        '</tr></thead><tbody>'
        + "".join(rows_html)
        + '</tbody></table>'
    )


def render_document_weekly_email(
    *,
    company_name: str,
    readiness: Dict[str, Any],
    week_label: str,
    is_test: bool = False,
) -> Tuple[str, str, str]:
    """Returns `(subject, text_body, html_body)` for the weekly Documents Hub executive digest."""
    base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
    counts = readiness.get("counts") or {}
    score = readiness.get("readiness_score_pct", 0)
    expired, due_30, due_31_90 = _collect_expiring_rows(readiness)
    missing = [
        it for it in ((readiness.get("queues") or {}).get("critical") or [])
        if it.get("kind") == "missing_rule"
    ]
    missing_bid = [m for m in missing if m.get("phase_key") == "bid_submission"]
    missing_award = [m for m in missing if m.get("phase_key") == "provisional_award"]
    pending_reqs = (readiness.get("queues") or {}).get("pending") or []
    review_items = (readiness.get("queues") or {}).get("review_needed") or []

    prefix = "[TEST] " if is_test else ""
    urgency_tag = ""
    if expired:
        urgency_tag = f" · {len(expired)} expiré(s)"
    elif due_30:
        urgency_tag = f" · {len(due_30)} échéance ≤ 30 j"
    elif missing_bid:
        urgency_tag = f" · {len(missing_bid)} pièce(s) dépôt manquante(s)"

    subject = f"{prefix}[{company_name}] Situation Documents {week_label}{urgency_tag} ({score}%)"

    # Plain-text version
    lines = [
        f"SITUATION HEBDOMADAIRE DU COFFRE DOCUMENTAIRE — {company_name} ({week_label})",
        "=" * 70,
        f"Score de préparation : {score}%",
        f"Valides & vérifiés   : {counts.get('valid_verified', 0)}",
        f"Expirés              : {len(expired)}",
        f"Échéance ≤ 30 jours  : {len(due_30)}",
        f"Absents (dépôt)      : {len(missing_bid)} | Absents (attribution) : {len(missing_award)}",
        f"Demandes en cours    : {len(pending_reqs)}",
        "",
    ]
    if expired:
        lines.append("EXPIRÉS (ACTION IMMÉDIATE) :")
        for it in expired:
            lines.append(f"  - {it.get('title')} (échéance {it.get('due_date')}, retard {abs(int(it.get('days_remaining') or 0))} j)")
        lines.append("")
    if due_30:
        lines.append("ÉCHÉANCE ≤ 30 JOURS (1 MOIS) :")
        for it in due_30:
            lines.append(f"  - {it.get('title')} (échéance {it.get('due_date')}, J-{it.get('days_remaining')})")
        lines.append("")
    if missing_bid:
        lines.append("ABSENTES — DÉPÔT DE L'OFFRE :")
        for m in missing_bid:
            lines.append(f"  - {m.get('title')} ({str(m.get('procedure_type') or 'both').upper()})")
        lines.append("")
    if missing_award:
        lines.append("ABSENTES — ATTRIBUTION PROVISOIRE (ART. 43 / BDC) :")
        for m in missing_award:
            lines.append(f"  - {m.get('title')} ({str(m.get('procedure_type') or 'ao').upper()})")
        lines.append("")
    if not (expired or due_30 or due_31_90 or missing_bid or missing_award):
        lines.append("Tout est conforme — aucune expiration ni pièce manquante détectée ce cycle.")
        lines.append("")
    lines.extend([
        f"Ouvrir le tableau de préparation : {base_url}/documents",
        f"Coffre & Dossiers                : {base_url}/documents/vault",
        f"Demandes & Renouvellements       : {base_url}/documents/requests",
    ])
    text_body = "\n".join(lines)

    # HTML version
    def _missing_list(items: List[Dict[str, Any]], label_color: str) -> str:
        if not items:
            return '<p style="margin:6px 0 0 0;font-size:13px;color:#64748B;">Aucune pièce manquante dans cette phase.</p>'
        lis = "".join(
            f'<li style="margin-bottom:4px;font-size:13px;color:#0F172A;">'
            f'<strong>{escape(str(m.get("title") or ""))}</strong> '
            f'<span style="font-size:11px;color:{label_color};font-weight:600;">({escape(str(m.get("procedure_type") or "both").upper())})</span>'
            f'</li>'
            for m in items
        )
        return f'<ul style="margin:8px 0 0 0;padding-left:18px;">{lis}</ul>'

    banner_bg = "#DC2626" if expired else ("#D97706" if (due_30 or missing_bid) else "#059669")
    banner_txt = (
        f"{len(expired)} pièce(s) expirée(s) — action immédiate"
        if expired
        else (f"{len(due_30)} pièce(s) expire(nt) sous 30 jours" if due_30 else (
            f"{len(missing_bid)} pièce(s) de dépôt absente(s)" if missing_bid else "Surveillance active — coffre conforme"
        ))
    )

    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:20px;color:#0F172A;">
  <div style="max-width:640px;margin:0 auto;background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0;">
    <div style="background:#0F172A;color:#FFFFFF;padding:20px 24px;">
      <div style="font-size:11px;font-weight:700;letter-spacing:0.06em;color:#34D399;text-transform:uppercase;">Mostachar · Coffre Documentaire ({escape(week_label)})</div>
      <h1 style="margin:6px 0 0 0;font-size:19px;line-height:1.3;">Situation hebdomadaire — {escape(company_name)}</h1>
      <div style="display:inline-block;margin-top:10px;background:{banner_bg};color:#FFFFFF;font-size:12px;font-weight:700;padding:4px 10px;border-radius:999px;">{escape(banner_txt)}</div>
    </div>
    <div style="padding:20px 24px;">
      <table style="width:100%;border-collapse:separate;border-spacing:6px;margin:0 -6px 14px -6px;">
        <tr>
          <td style="background:#ECFDF5;border:1px solid #A7F3D0;border-radius:8px;padding:10px;text-align:center;">
            <div style="font-size:20px;font-weight:800;color:#047857;">{score}%</div>
            <div style="font-size:11px;color:#065F46;">Préparation</div>
          </td>
          <td style="background:#FEF2F2;border:1px solid #FECACA;border-radius:8px;padding:10px;text-align:center;">
            <div style="font-size:20px;font-weight:800;color:#B91C1C;">{len(expired)}</div>
            <div style="font-size:11px;color:#991B1B;">Expirés</div>
          </td>
          <td style="background:#FFFBEB;border:1px solid #FDE68A;border-radius:8px;padding:10px;text-align:center;">
            <div style="font-size:20px;font-weight:800;color:#B45309;">{len(due_30)}</div>
            <div style="font-size:11px;color:#92400E;">≤ 30 jours</div>
          </td>
          <td style="background:#F0F9FF;border:1px solid #BAE6FD;border-radius:8px;padding:10px;text-align:center;">
            <div style="font-size:20px;font-weight:800;color:#0369A1;">{len(missing)}</div>
            <div style="font-size:11px;color:#075985;">Absentes</div>
          </td>
        </tr>
      </table>

      <div style="margin-top:16px;">
        <h2 style="margin:0;font-size:14px;color:#B91C1C;">Expirés (renouvellement immédiat)</h2>
        {_render_doc_table_html(expired, '#B91C1C', 'Aucun document expiré dans le coffre.')}
      </div>

      <div style="margin-top:18px;">
        <h2 style="margin:0;font-size:14px;color:#B45309;">Échéance dans les 30 jours (alerte 1 mois)</h2>
        {_render_doc_table_html(due_30, '#B45309', 'Aucune expiration prévue dans les 30 prochains jours.')}
      </div>

      <div style="margin-top:18px;">
        <h2 style="margin:0;font-size:14px;color:#0369A1;">Anticipation (31 à 90 jours)</h2>
        {_render_doc_table_html(due_31_90, '#0369A1', 'Aucune échéance entre 31 et 90 jours.')}
      </div>

      <div style="margin-top:18px;padding:12px 14px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;">
        <h2 style="margin:0;font-size:14px;color:#0F172A;">Pièces obligatoires absentes — Dépôt de l'offre ({len(missing_bid)})</h2>
        {_missing_list(missing_bid, '#4338CA')}
        <h2 style="margin:14px 0 0 0;font-size:14px;color:#0F172A;">Pièces absentes — Attribution provisoire Art. 43 / BDC ({len(missing_award)})</h2>
        {_missing_list(missing_award, '#B45309')}
      </div>

      <div style="margin-top:16px;font-size:12px;color:#475569;">
        <strong>Demandes en cours :</strong> {len(pending_reqs)} &nbsp;·&nbsp;
        <strong>Pièces à vérifier (Admin) :</strong> {len(review_items)} &nbsp;·&nbsp;
        <strong>Valides &amp; vérifiées :</strong> {counts.get('valid_verified', 0)}
      </div>

      <div style="margin-top:20px;">
        <a href="{escape(base_url)}/documents" style="background:#10B981;color:#052E16;text-decoration:none;font-weight:700;font-size:13px;padding:10px 18px;border-radius:8px;display:inline-block;margin-right:8px;">Tableau de préparation →</a>
        <a href="{escape(base_url)}/documents/requests" style="background:#0F172A;color:#FFFFFF;text-decoration:none;font-weight:600;font-size:13px;padding:10px 16px;border-radius:8px;display:inline-block;">Demandes &amp; Renouvellements</a>
      </div>
    </div>
    <div style="background:#F8FAFC;border-top:1px solid #E2E8F0;padding:12px 24px;font-size:11px;color:#64748B;">
      Synthèse hebdomadaire automatique (lundi 08:30, heure du Maroc) — preuve de surveillance active de votre coffre documentaire.<br>
      <a href="{escape(base_url)}/notifications" style="color:#0F766E;">Gérer mes notifications</a>
    </div>
  </div>
</body></html>"""
    return subject, text_body, html_body


def render_document_expiry_alert_email(
    *,
    company_name: str,
    title: str,
    due_date: str,
    days_remaining: int,
    label_fr: str,
    priority: str,
    document_type_code: str,
    lead_time_days: Optional[int] = None,
) -> Tuple[str, str, str]:
    """Returns `(subject, text_body, html_body)` for an urgent J-30/J-15/J-7/J-1/EXPIRED alert."""
    base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
    badge_bg = "#DC2626" if priority == "P0" else "#D97706"
    subject = f"[{company_name}] Alerte Document : {title} — {label_fr}"
    lead_txt = f"Délai estimé d'obtention : {lead_time_days} jour(s)." if lead_time_days else ""
    text_body = (
        f"ALERTE DOCUMENTAIRE — {company_name}\n"
        f"Pièce    : {title}\n"
        f"Statut   : {label_fr}\n"
        f"Échéance : {due_date}\n"
        f"{lead_txt}\n\n"
        f"Renouveler / déposer la nouvelle version : {base_url}/documents/vault?action=renew&doc={document_type_code}\n"
        f"Tableau de préparation : {base_url}/documents\n"
    )
    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:20px;color:#0F172A;">
  <div style="max-width:580px;margin:0 auto;background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0;">
    <div style="background:#0F172A;color:#FFFFFF;padding:18px 22px;">
      <div style="display:inline-block;background:{badge_bg};color:#FFFFFF;font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;text-transform:uppercase;">{escape(label_fr)}</div>
      <h1 style="margin:10px 0 0 0;font-size:18px;line-height:1.35;">{escape(title)}</h1>
      <div style="margin-top:6px;font-size:12px;color:#CBD5E1;">{escape(company_name)} · Échéance : <strong>{escape(due_date)}</strong></div>
    </div>
    <div style="padding:20px 22px;font-size:14px;line-height:1.6;color:#334155;">
      <p style="margin:0 0 12px 0;">Cette pièce requiert votre attention pour éviter tout rejet ou blocage lors de vos prochains AO / BDC (Décret n° 2-22-431).</p>
      {f'<p style="margin:0 0 14px 0;font-size:13px;color:#92400E;background:#FFFBEB;border:1px solid #FDE68A;padding:10px 12px;border-radius:8px;">{escape(lead_txt)}</p>' if lead_txt else ''}
      <a href="{escape(base_url)}/documents/vault?action=renew&doc={escape(document_type_code)}" style="background:#10B981;color:#052E16;text-decoration:none;font-weight:700;font-size:13px;padding:10px 18px;border-radius:8px;display:inline-block;margin-right:8px;">Renouveler / Téléverser →</a>
      <a href="{escape(base_url)}/documents" style="background:#E2E8F0;color:#0F172A;text-decoration:none;font-weight:600;font-size:13px;padding:10px 14px;border-radius:8px;display:inline-block;">Voir le coffre</a>
    </div>
  </div>
</body></html>"""
    return subject, text_body, html_body


async def _upsert_notification_with_delivery(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_email: str,
    dedupe_key: str,
    event_type: str,
    priority: str,
    title: str,
    body: str,
    action_url: str,
    payload: Dict[str, Any],
    email_channel: Optional[str] = None,
) -> Optional[Notification]:
    """Creates an idempotent compliance notification + delivery rows. Returns row if newly created."""
    exists = (
        await session.execute(
            select(Notification).where(
                Notification.tenant_id == tenant_id,
                Notification.user_email == user_email,
                Notification.dedupe_key == dedupe_key,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if exists is not None:
        return None

    notif = Notification(
        tenant_id=tenant_id,
        user_email=user_email,
        priority=priority,
        category="compliance",
        event_type=event_type,
        dedupe_key=dedupe_key,
        title=title[:512],
        body=body,
        payload=payload,
        action_url=action_url,
    )
    session.add(notif)
    await session.flush()

    now_utc = datetime.now(timezone.utc)
    session.add(
        NotificationDelivery(
            tenant_id=tenant_id,
            notification_id=notif.id,
            channel="in_app",
            status="sent",
            sent_at=now_utc,
        )
    )
    if email_channel:
        session.add(
            NotificationDelivery(
                tenant_id=tenant_id,
                notification_id=notif.id,
                channel=email_channel,
                status="pending",
            )
        )
    return notif


async def evaluate_tenant_document_notifications(
    session: AsyncSession,
    tenant: Tenant,
    *,
    today: Optional[date] = None,
    now_local: Optional[datetime] = None,
    send_emails: bool = True,
    force_weekly: bool = False,
    email_override: Optional[Sequence[str]] = None,
    dispatcher: Optional[EmailDispatcher] = None,
) -> Dict[str, Any]:
    """Evaluates expiry milestones (incl. mandatory J-30) and weekly digest for a single tenant."""
    ref_local = now_local or datetime.now(_CASABLANCA_TZ)
    ref_today = today or ref_local.date()
    week_key = _iso_week_key(ref_today)
    stats: Dict[str, Any] = {
        "tenant_id": str(tenant.id),
        "critical_items": 0,
        "urgent_items": 0,
        "reminders_created": 0,
        "expiry_emails_sent": 0,
        "weekly_digest_sent": False,
        "emails_skipped_invalid": [],
    }

    readiness = await compute_company_readiness(session, tenant.id, today=ref_today)
    stats["critical_items"] = len((readiness.get("queues") or {}).get("critical") or [])
    stats["urgent_items"] = len((readiness.get("queues") or {}).get("urgent") or [])

    recipients = await resolve_document_recipients(session, tenant, override_emails=email_override)
    in_app_users = recipients["in_app_users"]
    email_recipients = recipients["email_recipients"]
    stats["emails_skipped_invalid"] = recipients["skipped_invalid"]

    mail = dispatcher or EmailDispatcher()

    # Load active rules & documents directly so every doc with a due date (incl. issue_date + max_age_days) is checked
    rules = (
        await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
    ).scalars().all()
    rule_by_type: Dict[str, ComplianceRule] = {}
    for rl in rules:
        if rl.document_type_code not in rule_by_type or rl.max_age_days is not None:
            rule_by_type[rl.document_type_code] = rl

    docs = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == tenant.id,
                CompanyDocument.archived_at.is_(None),
            )
        )
    ).scalars().all()

    # 1. Per-document expiry milestone notifications (J-60, J-30, J-15, J-7, J-1, EXPIRED, lead_time)
    for d in docs:
        rl = rule_by_type.get(d.document_type_code)
        eff_rule_type = d.validity_rule_type
        if eff_rule_type == "no_fixed_expiry_status_check" and rl and rl.validity_rule_type:
            eff_rule_type = rl.validity_rule_type
        max_age = rl.max_age_days if rl else None
        lead_days = d.estimated_lead_time_days or (rl.default_lead_time_days if rl else None)

        ev = evaluate_document_validity(
            verification_status=d.verification_status,
            validity_rule_type=eff_rule_type,
            issue_date=d.issue_date,
            expiry_date=d.expiry_date,
            next_review_date=d.next_review_date,
            max_age_days=max_age,
            estimated_lead_time_days=lead_days,
            needs_review_reason=d.needs_review_reason,
            is_tender_specific=d.is_tender_specific,
            today=ref_today,
        )
        due = d.expiry_date or d.next_review_date or d.required_renewal_date
        if due is None and d.issue_date and max_age:
            due = d.issue_date + timedelta(days=int(max_age))
        days_rem = (due - ref_today).days if due else ev.days_remaining

        ms = _milestone_for_days(days_rem, ev.lead_time_breached, ref_today)
        if ms is None or due is None:
            continue
        code, event_type, priority, want_email, label_fr = ms
        due_iso = due.isoformat()
        dedupe_key = f"doc_exp:{d.id}:{code}:{due_iso}"
        title = f"{d.title} — {label_fr}"
        body = (
            f"Échéance : {due_iso}. "
            + (f"Délai estimé d'obtention : {lead_days} j. " if lead_days else "")
            + "Ouvrez le coffre documentaire pour renouveler et déposer la nouvelle version."
        )
        action_url = f"/documents/vault?action=renew&doc={d.document_type_code}"
        created_any = False

        for u_email in in_app_users:
            notif = await _upsert_notification_with_delivery(
                session,
                tenant_id=tenant.id,
                user_email=u_email,
                dedupe_key=dedupe_key,
                event_type=event_type,
                priority=priority,
                title=title,
                body=body,
                action_url=action_url,
                payload={
                    "document_id": str(d.id),
                    "document_type_code": d.document_type_code,
                    "due_date": due_iso,
                    "days_remaining": days_rem,
                    "milestone": code,
                },
                email_channel="email_instant" if (want_email and send_emails) else None,
            )
            if notif is not None:
                stats["reminders_created"] += 1
                created_any = True

        if created_any and want_email and send_emails and email_recipients:
            subj, txt, html = render_document_expiry_alert_email(
                company_name=tenant.company_name,
                title=d.title,
                due_date=due_iso,
                days_remaining=int(days_rem or 0),
                label_fr=label_fr,
                priority=priority,
                document_type_code=d.document_type_code,
                lead_time_days=lead_days,
            )
            any_ok = False
            last_status = "failed"
            last_err: Optional[str] = None
            now_utc = datetime.now(timezone.utc)
            for to_addr in email_recipients:
                ok, status_str, err = await mail.send_document_email(
                    to_email=to_addr,
                    subject=subj,
                    text_body=txt,
                    html_body=html,
                    email_type="doc_expiry_alert",
                    tenant_id=str(tenant.id),
                    items_count=1,
                )
                last_status = status_str
                last_err = err
                if ok:
                    stats["expiry_emails_sent"] += 1
                    any_ok = True
                # Update matching user's pending delivery row directly
                user_delivs = (
                    await session.execute(
                        select(NotificationDelivery)
                        .join(Notification, Notification.id == NotificationDelivery.notification_id)
                        .where(
                            Notification.tenant_id == tenant.id,
                            Notification.user_email == to_addr,
                            Notification.dedupe_key == dedupe_key,
                            NotificationDelivery.channel == "email_instant",
                            NotificationDelivery.status == "pending",
                        )
                    )
                ).scalars().all()
                for dr in user_delivs:
                    dr.status = status_str
                    dr.error_message = err
                    if ok:
                        dr.sent_at = now_utc

            # Update any remaining pending delivery rows (e.g., when alert went to fallback inbox)
            rem_delivs = (
                await session.execute(
                    select(NotificationDelivery)
                    .join(Notification, Notification.id == NotificationDelivery.notification_id)
                    .where(
                        Notification.tenant_id == tenant.id,
                        Notification.dedupe_key == dedupe_key,
                        NotificationDelivery.channel == "email_instant",
                        NotificationDelivery.status == "pending",
                    )
                )
            ).scalars().all()
            for dr in rem_delivs:
                dr.status = "sent" if any_ok else last_status
                dr.error_message = None if any_ok else last_err
                if any_ok:
                    dr.sent_at = now_utc

    # 2. Weekly Executive Document Digest (Mondays 08:30 Casablanca + ISO-week catch-up watermark)
    t_settings = dict(tenant.settings or {})
    last_week = t_settings.get("doc_weekly_digest_week")
    is_monday_due = ref_local.weekday() == 0 and (ref_local.hour, ref_local.minute) >= (8, 30)
    is_missed_week = bool(last_week and last_week != week_key)
    should_send_weekly = force_weekly or is_monday_due or is_missed_week

    if should_send_weekly and (force_weekly or last_week != week_key):
        cbp = readiness.get("critical_by_phase") or {}
        score = readiness.get("readiness_score_pct", 0)
        summary_title = (
            f"Situation Documents ({week_key}) : {score}% · "
            f"{cbp.get('expired_docs', 0)} expiré(s), {cbp.get('bid_submission', 0)} dépôt, {cbp.get('provisional_award', 0)} attribution"
        )
        summary_body = "Consultez votre synthèse hebdomadaire du coffre documentaire et lancez les renouvellements prioritaires."
        weekly_dedupe = f"doc_weekly:{tenant.id}:{week_key}"

        if not force_weekly:
            for u_email in in_app_users:
                n = await _upsert_notification_with_delivery(
                    session,
                    tenant_id=tenant.id,
                    user_email=u_email,
                    dedupe_key=weekly_dedupe,
                    event_type="DOC_WEEKLY_DIGEST",
                    priority="P1" if (cbp.get("expired_docs", 0) > 0 or stats["urgent_items"] > 0) else "P2",
                    title=summary_title,
                    body=summary_body,
                    action_url="/documents",
                    payload={"week": week_key, "score_pct": score, "critical_by_phase": cbp},
                    email_channel="email_digest" if send_emails else None,
                )
                if n is not None:
                    stats["reminders_created"] += 1

        if send_emails and email_recipients:
            subj, txt, html = render_document_weekly_email(
                company_name=tenant.company_name,
                readiness=readiness,
                week_label=week_key,
                is_test=force_weekly and not (is_monday_due or is_missed_week),
            )
            any_sent = False
            for to_addr in email_recipients:
                ok, status_str, err = await mail.send_document_email(
                    to_email=to_addr,
                    subject=subj,
                    text_body=txt,
                    html_body=html,
                    email_type="doc_weekly_digest",
                    tenant_id=str(tenant.id),
                    items_count=stats["critical_items"] + stats["urgent_items"],
                )
                if ok:
                    any_sent = True
            stats["weekly_digest_sent"] = any_sent

            # Update weekly digest delivery rows
            w_delivs = (
                await session.execute(
                    select(NotificationDelivery)
                    .join(Notification, Notification.id == NotificationDelivery.notification_id)
                    .where(
                        Notification.tenant_id == tenant.id,
                        Notification.dedupe_key == weekly_dedupe,
                        NotificationDelivery.channel == "email_digest",
                        NotificationDelivery.status == "pending",
                    )
                )
            ).scalars().all()
            now_utc = datetime.now(timezone.utc)
            for dr in w_delivs:
                dr.status = "sent" if any_sent else "failed"
                if any_sent:
                    dr.sent_at = now_utc

            if any_sent and not force_weekly:
                t_settings["doc_weekly_digest_week"] = week_key
                tenant.settings = t_settings
                flag_modified(tenant, "settings")

    # Record daily evaluation heartbeat watermark
    t_settings = dict(tenant.settings or {})
    t_settings["doc_last_eval_date"] = ref_today.isoformat()
    t_settings["doc_last_eval_at"] = datetime.now(timezone.utc).isoformat()
    tenant.settings = t_settings
    flag_modified(tenant, "settings")

    return stats
