import asyncio
import json
import logging
import smtplib
import uuid
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Dict, Any, List, Optional
from src.config.settings import settings
from src.profiles.schema import CompanyProfileSchema
from src.engine.scoring_cascade import CascadeEvaluationResult

logger = logging.getLogger(__name__)

def render_decision_card_html(
    tender_data: Dict[str, Any], 
    result: CascadeEvaluationResult, 
    profile: CompanyProfileSchema
) -> str:
    """Generates a responsive executive HTML Decision Card for Gmail"""
    portal_id = tender_data.get("portal_id", "N/A")
    ref = tender_data.get("reference", "N/A")
    buyer = tender_data.get("buyer_name", "Acheteur Inconnu")
    title = tender_data.get("title", "")
    deadline = tender_data.get("deadline_at", "N/A")
    location = tender_data.get("execution_location", "Maroc")
    portal_url = f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{portal_id}"
    app_base_url = (settings.app_url or "http://localhost:8000").rstrip("/")
    fiche_url = f"{app_base_url}/#tender={portal_id}"

    # Badge styling
    if result.overall_score >= 80.0:
        badge_color = "#059669" # Emerald green
        badge_text = f"🎯 {result.overall_score:.0f}% - RECOMMENDED GO"
    elif result.overall_score >= 50.0:
        badge_color = "#D97706" # Amber
        badge_text = f"⚠️ {result.overall_score:.0f}% - CONSIDER"
    else:
        badge_color = "#DC2626" # Red
        badge_text = f"❌ {result.overall_score:.0f}% - NO-GO"

    # Line items table rows
    item_rows = ""
    for item in result.line_item_matches:
        status_icon = "✅" if item["is_matched"] else "⚠️"
        sku = item.get("matched_catalog_sku") or "Hors catalogue"
        item_rows += f"""
        <tr style="border-bottom: 1px solid #E5E7EB;">
            <td style="padding: 8px 12px; font-weight: bold; color: #374151;">#{item['item_order']:02d}</td>
            <td style="padding: 8px 12px; color: #111827;">{item['designation']}</td>
            <td style="padding: 8px 12px; text-align: center; color: #4B5563;">{item['quantity']} {item['unit']}</td>
            <td style="padding: 8px 12px; text-align: right; color: {'#059669' if item['is_matched'] else '#DC2626'}; font-weight: 500;">
                {status_icon} {sku}
            </td>
        </tr>
        """

    # Red flags
    red_flag_html = ""
    if result.red_flags:
        flags = "".join(f"<li style='margin-bottom: 4px;'>{f}</li>" for f in result.red_flags)
        red_flag_html = f"""
        <div style="background-color: #FEF3C7; border-left: 4px solid #F59E0B; padding: 12px 16px; margin: 16px 0; border-radius: 4px;">
            <strong style="color: #92400E;">Points de vigilance & contraintes :</strong>
            <ul style="margin: 8px 0 0 0; padding-left: 20px; color: #78350F; font-size: 14px;">
                {flags}
            </ul>
        </div>
        """

    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #F3F4F6; margin: 0; padding: 20px; color: #1F2937;">
    <div style="max-width: 640px; margin: 0 auto; background-color: #FFFFFF; border-radius: 8px; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);">
        
        <!-- Header -->
        <div style="background-color: #1E293B; color: #FFFFFF; padding: 20px 24px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                <span style="font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: #94A3B8;">Avis d'Achat BDC #{portal_id} &bull; Réf: {ref}</span>
                <span style="background-color: {badge_color}; color: #FFFFFF; font-size: 12px; font-weight: bold; padding: 4px 8px; border-radius: 4px;">
                    {badge_text}
                </span>
            </div>
            <h2 style="margin: 0; font-size: 18px; font-weight: 600; line-height: 1.4;">{title}</h2>
        </div>

        <div style="padding: 24px;">
            <!-- Metadata Grid -->
            <table style="width: 100%; border-collapse: collapse; margin-bottom: 20px; font-size: 14px;">
                <tr>
                    <td style="padding: 6px 0; color: #6B7280; width: 140px;">🏛️ Acheteur :</td>
                    <td style="padding: 6px 0; font-weight: 600; color: #111827;">{buyer}</td>
                </tr>
                <tr>
                    <td style="padding: 6px 0; color: #6B7280;">📍 Lieu d'exécution :</td>
                    <td style="padding: 6px 0; color: #111827;">{location}</td>
                </tr>
                <tr>
                    <td style="padding: 6px 0; color: #6B7280;">⏳ Date limite remise :</td>
                    <td style="padding: 6px 0; font-weight: bold; color: #DC2626;">{deadline}</td>
                </tr>
                <tr>
                    <td style="padding: 6px 0; color: #6B7280;">🎯 Couverture devis :</td>
                    <td style="padding: 6px 0; font-weight: bold; color: #059669;">{result.coverage_score:.0f}% des articles couverts</td>
                </tr>
            </table>

            <!-- Executive Summary -->
            <div style="background-color: #F8FAFC; border: 1px solid #E2E8F0; padding: 12px 16px; border-radius: 6px; margin-bottom: 20px;">
                <div style="font-weight: 600; font-size: 13px; color: #475569; text-transform: uppercase; margin-bottom: 4px;">Synthèse de décision :</div>
                <div style="font-size: 14px; color: #1E293B; line-height: 1.5;">{result.llm_reasoning}</div>
            </div>

            {red_flag_html}

            <!-- Line Items Table -->
            <div style="margin-top: 24px;">
                <h4 style="margin: 0 0 12px 0; font-size: 15px; color: #111827;">Détail des articles demandés ({len(result.line_item_matches)} articles) :</h4>
                <div style="overflow-x: auto;">
                    <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
                        <thead>
                            <tr style="background-color: #F9FAFB; border-bottom: 2px solid #E5E7EB;">
                                <th style="padding: 8px 12px; text-align: left; color: #6B7280;">N°</th>
                                <th style="padding: 8px 12px; text-align: left; color: #6B7280;">Désignation</th>
                                <th style="padding: 8px 12px; text-align: center; color: #6B7280;">Quantité</th>
                                <th style="padding: 8px 12px; text-align: right; color: #6B7280;">Statut</th>
                            </tr>
                        </thead>
                        <tbody>
                            {item_rows}
                        </tbody>
                    </table>
                </div>
            </div>

            <!-- Dual CTA Action Buttons (Internal Fiche 60s vs External Official TGR) -->
            <div style="margin-top: 32px; padding: 20px; background-color: #F8FAFC; border-radius: 8px; border: 1px solid #E2E8F0; text-align: center;">
                <div style="display: inline-block; vertical-align: middle; margin: 4px 6px;">
                    <a href="{fiche_url}" style="background-color: #059669; color: #FFFFFF; text-decoration: none; font-size: 14px; font-weight: 700; padding: 12px 22px; border-radius: 6px; display: inline-block; box-shadow: 0 2px 4px rgba(5, 150, 105, 0.25);">
                        ⚡ Ouvrir la Fiche 60s Interactive &rarr;
                    </a>
                </div>
                <div style="display: inline-block; vertical-align: middle; margin: 4px 6px;">
                    <a href="{portal_url}" target="_blank" rel="noopener noreferrer" style="background-color: #1E293B; color: #E2E8F0; border: 1px solid #475569; text-decoration: none; font-size: 13px; font-weight: 600; padding: 11px 18px; border-radius: 6px; display: inline-block;">
                        🏛️ Consulter l'Avis Portail TGR &#8599;
                    </a>
                </div>
                <div style="font-size: 11px; color: #64748B; margin-top: 12px; line-height: 1.5; text-align: center;">
                    <strong>Fiche 60s :</strong> Calculateur de marge interne, conformité catalogue & export du bordereau Excel.<br>
                    <strong>Portail TGR :</strong> Consultation de l'avis officiel & dépôt réglementaire de l'offre.
                </div>
            </div>

            <p style="font-size: 12px; color: #9CA3AF; text-align: center; margin-top: 24px;">
                Alerte générée automatiquement par Bergag Alertes Marchés &bull; Profil : {profile.profile_name}
            </p>
        </div>
    </div>
</body>
</html>
"""
    return html

def render_decision_card_text(
    tender_data: Dict[str, Any], 
    result: CascadeEvaluationResult, 
    profile: CompanyProfileSchema
) -> str:
    """Generates plain-text ASCII Decision Card for fallback"""
    portal_id = tender_data.get("portal_id", "N/A")
    ref = tender_data.get("reference", "N/A")
    buyer = tender_data.get("buyer_name", "Acheteur Inconnu")
    title = tender_data.get("title", "")
    deadline = tender_data.get("deadline_at", "N/A")
    portal_url = f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{portal_id}"
    app_base_url = (settings.app_url or "http://localhost:8000").rstrip("/")
    fiche_url = f"{app_base_url}/#tender={portal_id}"
    verdict_label = "RECOMMENDED GO" if result.decision_recommendation == "GO" else result.decision_recommendation

    return f"""===================================================================
DECISION CARD: Moroccan Procurement Intelligence
Avis BDC #{portal_id} | Ref: {ref}
OVERALL ALIGNMENT: {result.overall_score:.0f}% ({verdict_label})
===================================================================

OBJET: {title}
ACHETEUR: {buyer}
DATE LIMITE: {deadline}
COUVERTURE: {result.coverage_score:.0f}% des articles

SYNTHÈSE:
{result.llm_reasoning}

POINTS DE VIGILANCE:
{chr(10).join('- ' + f for f in result.red_flags) if result.red_flags else 'Aucune contrainte bloquante détectée.'}

ACTIONS RECOMMANDÉES:
⚡ FICHE 60s INTERACTIVE (Chiffrage & Décision) : {fiche_url}
🏛️ AVIS OFFICIEL PORTAIL TGR (Dépôt réglementaire) : {portal_url}
===================================================================
"""

EMAIL_HISTORY_LEDGER_PATH = Path("data/email_history_ledger.json")


class EmailHistoryManager:
    """Dual-persistence history store for sent emails (JSON ledger + PostgreSQL EmailDispatchLog)."""

    def __init__(self, ledger_path: Optional[Path] = None):
        self._custom_ledger_path = ledger_path

    @property
    def ledger_path(self) -> Path:
        if self._custom_ledger_path is not None:
            return self._custom_ledger_path
        from src.core.tenant_context import tenant_scoped_path
        return tenant_scoped_path(EMAIL_HISTORY_LEDGER_PATH, preserve_default=True)

    @ledger_path.setter
    def ledger_path(self, value: Optional[Path]) -> None:
        self._custom_ledger_path = value

    def _load_all(self) -> List[Dict[str, Any]]:
        path = self.ledger_path
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception as e:
            logger.warning(f"Could not read email history ledger: {e}")
            return []

    def _save_all(self, entries: List[Dict[str, Any]]) -> None:
        try:
            path = self.ledger_path
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(entries[:200], ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except Exception as e:
            logger.warning(f"Could not persist email history ledger: {e}")

    def record_local(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        entries = self._load_all()
        entries.insert(0, entry)
        self._save_all(entries)
        return entry

    async def record(
        self,
        email_type: str,
        recipient: str,
        subject: str,
        status: str,
        html_content: str,
        text_content: str,
        portal_ids: Optional[List[int]] = None,
        error_message: Optional[str] = None,
    ) -> Dict[str, Any]:
        from src.core.tenant_context import get_current_tenant_id

        tid = get_current_tenant_id()
        record_id = str(uuid.uuid4())
        sent_at = datetime.now(timezone.utc).isoformat()
        pids = [int(p) for p in (portal_ids or []) if p is not None]
        entry = {
            "id": record_id,
            "tenant_id": str(tid),
            "email_type": email_type,
            "recipient": recipient,
            "subject": subject,
            "status": status,
            "error_message": error_message,
            "offers_count": len(pids),
            "portal_ids": pids,
            "html_content": html_content,
            "text_content": text_content,
            "sent_at": sent_at,
        }
        self.record_local(entry)

        try:
            from src.database.session import async_session_factory
            from src.models.tender import EmailDispatchLog

            async with async_session_factory() as session:
                session.add(EmailDispatchLog(
                    id=uuid.UUID(record_id),
                    tenant_id=tid,
                    email_type=email_type,
                    recipient=recipient,
                    subject=subject[:512],
                    status=status,
                    error_message=error_message,
                    offers_count=len(pids),
                    portal_ids=pids,
                    html_content=html_content,
                    text_content=text_content,
                ))
                await session.commit()
        except Exception as db_err:
            logger.debug(f"EmailDispatchLog DB persistence deferred: {db_err}")

        return entry

    async def list_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            from sqlalchemy import desc, select
            from src.core.tenant_context import get_current_tenant_id
            from src.database.session import async_session_factory
            from src.models.tender import EmailDispatchLog

            tid = get_current_tenant_id()
            async with async_session_factory() as session:
                stmt = (
                    select(EmailDispatchLog)
                    .where(EmailDispatchLog.tenant_id == tid)
                    .order_by(desc(EmailDispatchLog.sent_at))
                    .limit(limit)
                )
                res = await session.execute(stmt)
                rows = res.scalars().all()
                if rows:
                    return [
                        {
                            "id": str(r.id),
                            "email_type": r.email_type,
                            "recipient": r.recipient,
                            "subject": r.subject,
                            "status": r.status,
                            "error_message": r.error_message,
                            "offers_count": r.offers_count,
                            "portal_ids": r.portal_ids or [],
                            "sent_at": r.sent_at.isoformat() if r.sent_at else "",
                        }
                        for r in rows
                    ]
        except Exception:
            pass

        return [
            {k: v for k, v in e.items() if k not in ("html_content", "text_content")}
            for e in self._load_all()[:limit]
        ]

    async def get_detail(self, email_id: str) -> Optional[Dict[str, Any]]:
        try:
            from sqlalchemy import select
            from src.core.tenant_context import get_current_tenant_id
            from src.database.session import async_session_factory
            from src.models.tender import EmailDispatchLog

            tid = get_current_tenant_id()
            async with async_session_factory() as session:
                stmt = select(EmailDispatchLog).where(
                    EmailDispatchLog.id == uuid.UUID(email_id),
                    EmailDispatchLog.tenant_id == tid,
                )
                res = await session.execute(stmt)
                r = res.scalar_one_or_none()
                if r:
                    return {
                        "id": str(r.id),
                        "email_type": r.email_type,
                        "recipient": r.recipient,
                        "subject": r.subject,
                        "status": r.status,
                        "error_message": r.error_message,
                        "offers_count": r.offers_count,
                        "portal_ids": r.portal_ids or [],
                        "html_content": r.html_content,
                        "text_content": r.text_content,
                        "sent_at": r.sent_at.isoformat() if r.sent_at else "",
                    }
        except Exception:
            pass

        for e in self._load_all():
            if str(e.get("id")) == str(email_id):
                return e
        return None


email_history_manager = EmailHistoryManager()


class EmailDispatcher:
    """
    Sends responsive Decision Cards via Gmail SMTP with STARTTLS.
    """
    def __init__(self):
        self.host = settings.smtp_host
        self.port = settings.smtp_port
        self.user = settings.smtp_user.strip() if settings.smtp_user else ""
        self.password = settings.smtp_password.replace(" ", "").strip() if settings.smtp_password else ""
        self.recipient = (settings.alert_recipient_email or self.user).strip()

    def _send_sync_with_status(
        self,
        subject: str,
        text_body: str,
        html_body: str,
        recipient_override: Optional[str] = None,
        from_name: str = "Bergag Alertes Marchés",
    ) -> tuple[bool, str, Optional[str]]:
        target_recipient = (recipient_override or self.recipient or "").strip()
        if not self.user or not self.password:
            logger.info(f"[MOCK EMAIL] Gmail SMTP not configured. Would send to {target_recipient}:\nSubject: {subject}")
            return True, "mocked", None

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        sender_label = (from_name or "Bergag").strip()
        msg["From"] = f"{sender_label} <{self.user}>"
        msg["To"] = target_recipient

        msg.attach(MIMEText(text_body, "plain", "utf-8"))
        if html_body:
            msg.attach(MIMEText(html_body, "html", "utf-8"))

        try:
            with smtplib.SMTP(self.host, self.port, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(self.user, self.password)
                server.send_message(msg)
                logger.info(f"Email '{subject}' successfully sent to {target_recipient} via {self.host}:{self.port} ({self.user})")
                return True, "sent", None
        except Exception as e:
            logger.error(f"Failed to send email via SMTP ({self.host}:{self.port}): {e}")
            return False, "failed", str(e)

    def _send_sync(
        self,
        subject: str,
        text_body: str,
        html_body: str,
        recipient_override: Optional[str] = None,
        from_name: str = "Bergag Alertes Marchés",
    ) -> bool:
        ok, _, _ = self._send_sync_with_status(
            subject,
            text_body,
            html_body,
            recipient_override=recipient_override,
            from_name=from_name,
        )
        return ok

    async def send_password_reset_email(
        self,
        to_email: str,
        full_name: str,
        reset_url: str,
    ) -> bool:
        """Asynchronously sends a transactional password-reset email via configured SMTP and logs redacted history."""
        from html import escape as _html_escape
        import re as _re

        target = (to_email or "").strip()
        if not target:
            return False

        safe_name = _html_escape((full_name or target).strip())
        safe_url = _html_escape(reset_url.strip())
        subject = "Réinitialisation de votre mot de passe Bergag"
        text_body = (
            f"Bonjour {full_name or target},\n\n"
            "Une demande de réinitialisation de votre mot de passe Bergag a été effectuée.\n\n"
            f"Cliquez sur le lien ci-dessous (valable 30 minutes) pour définir un nouveau mot de passe :\n"
            f"{reset_url}\n\n"
            "Si vous n'êtes pas à l'origine de cette demande, ignorez simplement ce message.\n"
        )
        html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:24px;color:#0F172A;">
  <div style="max-width:560px;margin:0 auto;background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0;">
    <div style="background:#0F172A;color:#FFFFFF;padding:20px 24px;">
      <div style="font-size:12px;font-weight:700;letter-spacing:0.06em;color:#34D399;text-transform:uppercase;">Bergag Sécurité</div>
      <h1 style="margin:6px 0 0 0;font-size:18px;line-height:1.35;">Réinitialisation de mot de passe</h1>
    </div>
    <div style="padding:22px 24px;font-size:14px;line-height:1.6;color:#334155;">
      <p style="margin:0 0 12px 0;">Bonjour <strong>{safe_name}</strong>,</p>
      <p style="margin:0 0 18px 0;">Cliquez sur le bouton ci-dessous pour choisir un nouveau mot de passe pour votre compte Bergag (lien valable <strong>30 minutes</strong>) :</p>
      <div style="margin:20px 0;">
        <a href="{safe_url}" style="background:#10B981;color:#052E16;text-decoration:none;font-weight:700;font-size:14px;padding:12px 20px;border-radius:8px;display:inline-block;">Définir un nouveau mot de passe →</a>
      </div>
      <p style="margin:14px 0 6px 0;font-size:12px;color:#64748B;">Si le bouton ne fonctionne pas, copiez ce lien dans votre navigateur :</p>
      <p style="margin:0 0 16px 0;font-size:11px;word-break:break-all;color:#0F172A;background:#F8FAFC;padding:10px;border-radius:6px;border:1px solid #E2E8F0;">{safe_url}</p>
      <p style="margin:0;font-size:12px;color:#64748B;">Si vous n'êtes pas à l'origine de cette demande, ignorez ce message : votre mot de passe actuel reste inchangé.</p>
    </div>
  </div>
</body></html>"""

        ok, status_str, err = await asyncio.to_thread(
            self._send_sync_with_status,
            subject,
            text_body,
            html_body,
            target,
            "Bergag Sécurité",
        )
        redacted_url = _re.sub(r"([?&]token=)[^&\s\"'<>]+", r"\1<REDACTED>", reset_url)
        redacted_text = text_body.replace(reset_url, redacted_url)
        redacted_html = html_body.replace(safe_url, _html_escape(redacted_url))
        await email_history_manager.record(
            email_type="password_reset",
            recipient=target,
            subject=subject,
            status=status_str,
            html_content=redacted_html,
            text_content=redacted_text,
            portal_ids=[],
            error_message=err,
        )
        return ok

    async def send_decision_card(
        self, 
        tender_data: Dict[str, Any], 
        result: CascadeEvaluationResult, 
        profile: CompanyProfileSchema,
        recipient_override: Optional[str] = None,
    ) -> bool:
        """Asynchronously dispatches decision card email and logs full history"""
        ref = tender_data.get("reference", "")
        portal_id = tender_data.get("portal_id")
        target_recipient = (recipient_override or self.recipient or "unconfigured").strip()
        verdict = "RECOMMENDED GO" if result.decision_recommendation == "GO" else result.decision_recommendation
        subject = f"[Alerte {verdict} · {result.overall_score:.0f}%] {tender_data.get('title', '')[:50]} (Réf: {ref})"

        html_body = render_decision_card_html(tender_data, result, profile)
        text_body = render_decision_card_text(tender_data, result, profile)

        ok, status, err = await asyncio.to_thread(
            self._send_sync_with_status, subject, text_body, html_body, target_recipient
        )
        await email_history_manager.record(
            email_type="decision_card",
            recipient=target_recipient,
            subject=subject,
            status=status,
            html_content=html_body,
            text_content=text_body,
            portal_ids=[int(portal_id)] if portal_id else [],
            error_message=err,
        )
        return ok

    async def send_notification_alert(
        self,
        notif_data: Dict[str, Any],
        recipient_email: str,
    ) -> bool:
        """Sends an executive P0/P1 notification alert (award price, cancellation, replacement, or sniper match)."""
        target = (recipient_email or self.recipient or "unconfigured").strip()
        prio = notif_data.get("priority", "P1")
        title = notif_data.get("title", "Alerte Bergag")
        body = notif_data.get("body", "")
        payload = notif_data.get("payload") or {}
        portal_id = notif_data.get("portal_id")
        app_base_url = (settings.app_url or "https://bergag.nexenflow.com").rstrip("/")
        action_url = notif_data.get("action_url") or "/notifications"
        full_url = action_url if action_url.startswith("http") else f"{app_base_url}{action_url}"

        header_bg = "#BE123C" if prio == "P0" else "#059669"
        facts_rows = ""
        if payload.get("winner_name"):
            facts_rows += f"<tr><td style='padding:4px 0;color:#64748B;width:170px;'>🏆 Attributaire :</td><td style='font-weight:700;color:#0F172A;'>{payload['winner_name']}</td></tr>"
        if payload.get("awarded_amount_ttc") is not None:
            amt = f"{int(round(float(payload['awarded_amount_ttc']))):,}".replace(",", " ")
            facts_rows += f"<tr><td style='padding:4px 0;color:#64748B;'>💰 Montant attribué :</td><td style='font-weight:700;color:#059669;'>{amt} MAD TTC</td></tr>"
        if payload.get("our_bid_mad") is not None:
            ob = f"{int(round(float(payload['our_bid_mad']))):,}".replace(",", " ")
            facts_rows += f"<tr><td style='padding:4px 0;color:#64748B;'>📄 Votre offre :</td><td style='font-weight:600;'>{ob} MAD</td></tr>"
        if payload.get("bid_delta_mad") is not None:
            d = float(payload["bid_delta_mad"])
            sign = "+" if d > 0 else ""
            d_fmt = f"{int(round(d)):,}".replace(",", " ")
            pct = f" ({sign}{payload['bid_delta_pct']}%)" if payload.get("bid_delta_pct") is not None else ""
            facts_rows += f"<tr><td style='padding:4px 0;color:#64748B;'>📊 Écart de prix :</td><td style='font-weight:700;color:{'#DC2626' if d > 0 else '#059669'};'>{sign}{d_fmt} MAD{pct}</td></tr>"
        if payload.get("cancellation_source_ref"):
            facts_rows += f"<tr><td style='padding:4px 0;color:#64748B;'>🚫 Avis d'annulation :</td><td style='font-weight:600;'>{payload['cancellation_source_ref']}</td></tr>"
        if payload.get("superseded_by_portal_id"):
            facts_rows += f"<tr><td style='padding:4px 0;color:#64748B;'>🔄 Remplacé par :</td><td style='font-weight:700;color:#0284C7;'>Consultation #{payload['superseded_by_portal_id']}</td></tr>"

        facts_table = f"<table style='width:100%;border-collapse:collapse;margin:14px 0;font-size:13px;'>{facts_rows}</table>" if facts_rows else ""
        subject = f"[{prio} Bergag] {title[:90]}"
        html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:20px;">
<div style="max-width:620px;margin:0 auto;background:#FFFFFF;border-radius:10px;overflow:hidden;border:1px solid #E2E8F0;">
  <div style="background:{header_bg};color:#FFFFFF;padding:18px 22px;">
    <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;opacity:0.9;">Bergag Intelligence &bull; Alerte {prio}</div>
    <h1 style="margin:6px 0 0 0;font-size:18px;line-height:1.35;">{title}</h1>
  </div>
  <div style="padding:20px 22px;color:#1E293B;font-size:14px;line-height:1.55;">
    <p style="margin:0 0 12px 0;">{body}</p>
    {facts_table}
    <div style="margin-top:18px;">
      <a href="{full_url}" style="background:#0F172A;color:#FFFFFF;text-decoration:none;padding:10px 18px;border-radius:6px;font-weight:700;font-size:13px;display:inline-block;">Ouvrir dans Bergag →</a>
    </div>
  </div>
</div>
</body></html>"""
        text_body = f"[{prio}] {title}\n{body}\nLien : {full_url}\n"

        ok, status, err = await asyncio.to_thread(
            self._send_sync_with_status, subject, text_body, html_body, target
        )
        await email_history_manager.record(
            email_type="lifecycle_alert",
            recipient=target,
            subject=subject,
            status=status,
            html_content=html_body,
            text_content=text_body,
            portal_ids=[int(portal_id)] if portal_id else [],
            error_message=err,
        )
        return ok

    async def send_daily_digest(
        self,
        items: List[Dict[str, Any]],
        digest_date: str,
        min_score: float = 70.0,
        recipient_override: Optional[str] = None,
        profile_name: Optional[str] = None,
    ) -> bool:
        """Dispatches the consolidated daily digest of new offers >= min_score and logs full history."""
        if not items:
            logger.info(f"[DailyDigest] No new offers >= {min_score:.0f}% for {digest_date}; skipping email.")
            return False

        target_recipient = (recipient_override or self.recipient or "unconfigured").strip()
        count = len(items)
        top_score = max(max(float(i.get("ai_score", 0.0)), float(i.get("cascade_score", 0.0))) for i in items)
        prefix = f"[{profile_name}] " if profile_name else ""
        subject = (
            f"📢 {prefix}Alertes Marchés Publics ({digest_date}) : "
            f"{count} nouvelle{'s' if count > 1 else ''} offre{'s' if count > 1 else ''} "
            f"· Max {top_score:.0f}%"
        )
        html_body = render_daily_digest_html(items, digest_date, min_score)
        text_body = render_daily_digest_text(items, digest_date, min_score)
        ok, status, err = await asyncio.to_thread(
            self._send_sync_with_status, subject, text_body, html_body, target_recipient
        )
        await email_history_manager.record(
            email_type="daily_digest",
            recipient=target_recipient,
            subject=subject,
            status=status,
            html_content=html_body,
            text_content=text_body,
            portal_ids=[int(i["portal_id"]) for i in items if i.get("portal_id") is not None],
            error_message=err,
        )
        return ok


def _render_digest_card(idx: int, item: Dict[str, Any], app_base_url: str) -> str:
    portal_id = item.get("portal_id", "N/A")
    source_type = item.get("source_type", "bdc")
    ao_info = item.get("ao_detail") or {}
    ref = item.get("reference", "N/A")
    title = item.get("title", "")
    buyer = item.get("buyer_name", "Acheteur Inconnu")
    location = item.get("execution_location") or "Maroc"
    deadline = item.get("deadline_at", "N/A")
    ai_score = float(item.get("ai_score", 0.0))
    cascade_score = float(item.get("cascade_score", 0.0))
    best_score = max(ai_score, cascade_score)
    domain = item.get("ai_domain") or "IT / Logiciel / Data"

    badge_bg = "#059669" if best_score >= 80.0 else "#D97706"
    portal_url = item.get("portal_url") or f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{portal_id}"
    fiche_url = f"{app_base_url}/#tender={portal_id}"

    if source_type == "ao":
        est = ao_info.get("estimation_mad")
        caut = ao_info.get("caution_provisoire_mad")
        mode = ao_info.get("attribution_mode", "Moins-disant")
        lots_count = len(ao_info.get("lots") or [])
        est_str = f"{est:,.0f} MAD" if est is not None else "Non publiée"
        caut_str = f"{caut:,.0f} MAD" if caut is not None else "Non précisée"
        extra_rows = f"""
            <tr><td style="padding:3px 0;color:#6B7280;">💰 Estimation :</td><td style="font-weight:700;color:#059669;">{est_str}</td></tr>
            <tr><td style="padding:3px 0;color:#6B7280;">🏦 Caution prov. :</td><td>{caut_str} &bull; <strong>{mode}</strong> &bull; {lots_count} lot(s)</td></tr>"""
        type_label = f"AO #{ao_info.get('ref_consultation', portal_id)}"
    else:
        headroom = item.get("art91_headroom_mad")
        headroom_str = f"{headroom:,.0f} MAD" if headroom is not None else "Non renseigné"
        extra_rows = f"""<tr><td style="padding:3px 0;color:#6B7280;">💰 Marge Art. 91 :</td><td style="font-weight:600;color:#059669;">{headroom_str}</td></tr>"""
        type_label = f"BDC #{portal_id}"

    line_items = item.get("line_items") or []
    li_rows = ""
    for li in line_items[:10]:
        li_rows += f"""
        <tr style="border-bottom:1px solid #E5E7EB;">
            <td style="padding:6px 8px;color:#374151;font-weight:600;">#{int(li.get('item_order', 0)):02d}</td>
            <td style="padding:6px 8px;color:#111827;">{li.get('designation', '')}</td>
            <td style="padding:6px 8px;text-align:right;color:#4B5563;white-space:nowrap;">{li.get('quantity', 1)} {li.get('unit', 'U')}</td>
        </tr>"""
    if len(line_items) > 10:
        li_rows += f"""<tr><td colspan="3" style="padding:6px 8px;color:#6B7280;font-style:italic;">+ {len(line_items) - 10} autre(s) article(s) sur la Fiche…</td></tr>"""

    red_flags = item.get("red_flags") or []
    flags_html = ""
    if red_flags:
        flags_li = "".join(f"<li>{f}</li>" for f in red_flags[:4])
        flags_html = f"""
        <div style="background:#FEF3C7;border-left:4px solid #F59E0B;padding:8px 12px;margin:10px 0;font-size:12px;color:#78350F;">
            <strong>Vigilance :</strong>
            <ul style="margin:4px 0 0 0;padding-left:18px;">{flags_li}</ul>
        </div>"""

    return f"""
    <div style="border:1px solid #E2E8F0;border-radius:8px;margin-bottom:20px;overflow:hidden;background:#FFFFFF;">
        <div style="background:#0F172A;color:#FFFFFF;padding:12px 16px;">
            <div style="font-size:12px;color:#94A3B8;margin-bottom:4px;">
                #{idx} &bull; {type_label} &bull; Réf: {ref} &bull; {domain}
                <span style="float:right;background:{badge_bg};color:#FFFFFF;padding:2px 8px;border-radius:4px;font-weight:700;">
                    IA {ai_score:.0f}% | Cascade {cascade_score:.0f}%
                </span>
            </div>
            <div style="font-size:15px;font-weight:700;line-height:1.35;">{title}</div>
        </div>
        <div style="padding:14px 16px;font-size:13px;color:#1F2937;">
            <table style="width:100%;border-collapse:collapse;margin-bottom:10px;">
                <tr><td style="padding:3px 0;color:#6B7280;width:140px;">🏛️ Acheteur :</td><td style="font-weight:600;">{buyer}</td></tr>
                <tr><td style="padding:3px 0;color:#6B7280;">📍 Lieu :</td><td>{location}</td></tr>
                <tr><td style="padding:3px 0;color:#6B7280;">⏳ Clôture :</td><td style="color:#DC2626;font-weight:700;">{deadline}</td></tr>
                {extra_rows}
            </table>
            {flags_html}
            <table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:8px;">
                <thead>
                    <tr style="background:#F8FAFC;border-bottom:2px solid #E2E8F0;">
                        <th style="padding:6px 8px;text-align:left;color:#64748B;">N°</th>
                        <th style="padding:6px 8px;text-align:left;color:#64748B;">Désignation</th>
                        <th style="padding:6px 8px;text-align:right;color:#64748B;">Qté</th>
                    </tr>
                </thead>
                <tbody>{li_rows}</tbody>
            </table>
            <div style="margin-top:14px;text-align:left;">
                <a href="{fiche_url}" style="background:#059669;color:#FFFFFF;text-decoration:none;font-weight:700;font-size:12px;padding:8px 14px;border-radius:5px;display:inline-block;margin-right:8px;">⚡ Ouvrir Fiche 60s</a>
                <a href="{portal_url}" target="_blank" style="background:#1E293B;color:#E2E8F0;text-decoration:none;font-weight:600;font-size:12px;padding:8px 14px;border-radius:5px;display:inline-block;">🏛️ Portail Officiel</a>
            </div>
        </div>
    </div>"""


def render_daily_digest_html(
    items: List[Dict[str, Any]],
    digest_date: str,
    min_score: float = 70.0,
) -> str:
    """Generates a detailed executive HTML Daily Digest email for 08:00 AM (BDC + AO sections)."""
    app_base_url = (settings.app_url or "https://bergag.nexenflow.com").rstrip("/")
    bdc_items = [i for i in items if i.get("source_type", "bdc") != "ao"]
    ao_items = [i for i in items if i.get("source_type") == "ao"]

    sections_html = ""
    if bdc_items:
        bdc_cards = "".join(_render_digest_card(idx, it, app_base_url) for idx, it in enumerate(bdc_items, start=1))
        sections_html += f"""
        <h2 style="font-size:15px;color:#0F172A;margin:0 0 12px 0;padding-bottom:6px;border-bottom:2px solid #CBD5E1;">
            📑 Bons de Commande (BDC) — {len(bdc_items)} offre(s)
        </h2>
        {bdc_cards}"""

    if ao_items:
        ao_cards = "".join(_render_digest_card(idx, it, app_base_url) for idx, it in enumerate(ao_items, start=1))
        sections_html += f"""
        <h2 style="font-size:15px;color:#0F172A;margin:18px 0 12px 0;padding-bottom:6px;border-bottom:2px solid #6366F1;">
            🏛️ Appels d'Offres (AO) — {len(ao_items)} offre(s)
        </h2>
        {ao_cards}"""

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:20px;color:#0F172A;">
    <div style="max-width:700px;margin:0 auto;">
        <div style="background:#1E293B;color:#FFFFFF;padding:20px 24px;border-radius:8px 8px 0 0;">
            <div style="font-size:12px;color:#94A3B8;text-transform:uppercase;letter-spacing:0.05em;">Veille Quotidienne 08h00 &bull; {digest_date}</div>
            <h1 style="margin:6px 0 0 0;font-size:20px;">🎯 {len(items)} Nouvelle{'s' if len(items) > 1 else ''} Opportunité{'s' if len(items) > 1 else ''} Marchés Publics (≥ {min_score:.0f}%)</h1>
        </div>
        <div style="background:#F8FAFC;padding:20px;border-radius:0 0 8px 8px;border:1px solid #E2E8F0;border-top:none;">
            {sections_html}
            <p style="font-size:11px;color:#64748B;text-align:center;margin:12px 0 0 0;">
                Digest automatique envoyé uniquement pour les nouvelles offres détectées depuis le dernier envoi.
            </p>
        </div>
    </div>
</body>
</html>"""


def render_daily_digest_text(
    items: List[Dict[str, Any]],
    digest_date: str,
    min_score: float = 70.0,
) -> str:
    """Plain-text fallback for the 08:00 AM daily digest."""
    app_base_url = (settings.app_url or "https://bergag.nexenflow.com").rstrip("/")
    lines = [
        f"DIGEST MARCHÉS PUBLICS ({digest_date}) - {len(items)} nouvelle(s) offre(s) >= {min_score:.0f}%",
        "=" * 72,
        "",
    ]
    for idx, item in enumerate(items, start=1):
        pid = item.get("portal_id", "N/A")
        lines.extend([
            f"[{idx}] BDC #{pid} (Réf: {item.get('reference', 'N/A')}) | IA: {float(item.get('ai_score', 0)):.0f}% | Cascade: {float(item.get('cascade_score', 0)):.0f}%",
            f"Objet     : {item.get('title', '')}",
            f"Acheteur  : {item.get('buyer_name', '')}",
            f"Clôture   : {item.get('deadline_at', '')}",
            f"Fiche 60s : {app_base_url}/#tender={pid}",
            f"TGR       : https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{pid}",
            "-" * 72,
        ])
    return "\n".join(lines)


def send_plain_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    html_body: Optional[str] = None,
    from_name: str = "Bergag Sécurité",
) -> bool:
    """Synchronous plain/HTML transactional email helper backed by EmailDispatcher SMTP configuration."""
    from html import escape as _html_escape

    dispatcher = EmailDispatcher()
    rendered_html = html_body or (
        "<!DOCTYPE html><html><body style=\"font-family:Inter,Arial,sans-serif;color:#0F172A;line-height:1.6;\">"
        f"<pre style=\"font-family:inherit;white-space:pre-wrap;\">{_html_escape(body or '')}</pre>"
        "</body></html>"
    )
    ok, _, _ = dispatcher._send_sync_with_status(
        subject=subject,
        text_body=body or "",
        html_body=rendered_html,
        recipient_override=to_email,
        from_name=from_name,
    )
    return ok
