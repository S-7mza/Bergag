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

import re as _email_re_mod
import time as _time_mod

_RFC5321_EMAIL_RE = _email_re_mod.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def is_valid_email(addr: Optional[str]) -> bool:
    """Strict RFC 5321 basic syntax validation preventing wasted SMTP 553 retries."""
    return bool(addr and _RFC5321_EMAIL_RE.match(str(addr).strip()))


def _is_permanent_smtp_error(exc: Exception) -> bool:
    msg = str(exc or "")
    return any(code in msg for code in ("550", "551", "552", "553", "554", "5.1.1", "5.1.3"))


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
    src_t = str(tender_data.get("source_type") or "bdc").lower()
    ao_d = tender_data.get("ao_detail") or {}
    if src_t == "ao":
        portal_url = (
            tender_data.get("portal_url")
            or ao_d.get("portal_detail_url")
            or f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation={ao_d.get('ref_consultation', portal_id)}"
        )
        app_base_url = (settings.app_url or "http://localhost:8000").rstrip("/")
        fiche_url = f"{app_base_url}/ao/{portal_id}"
    else:
        portal_url = tender_data.get("portal_url") or f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{portal_id}"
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
                <span style="font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: #94A3B8;">{"Appel d'Offres AO" if src_t == "ao" else "Avis d'Achat BDC"} #{portal_id} &bull; Réf: {ref}</span>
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
                Alerte générée automatiquement par Mostachar Alertes Marchés &bull; Profil : {profile.profile_name}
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
    src_t = str(tender_data.get("source_type") or "bdc").lower()
    ao_d = tender_data.get("ao_detail") or {}
    if src_t == "ao":
        portal_url = (
            tender_data.get("portal_url")
            or ao_d.get("portal_detail_url")
            or f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation={ao_d.get('ref_consultation', portal_id)}"
        )
        app_base_url = (settings.app_url or "http://localhost:8000").rstrip("/")
        fiche_url = f"{app_base_url}/ao/{portal_id}"
    else:
        portal_url = tender_data.get("portal_url") or f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{portal_id}"
        app_base_url = (settings.app_url or "http://localhost:8000").rstrip("/")
        fiche_url = f"{app_base_url}/#tender={portal_id}"
    verdict_label = "RECOMMENDED GO" if result.decision_recommendation == "GO" else result.decision_recommendation

    return f"""===================================================================
DECISION CARD: Moroccan Procurement Intelligence
{"Appel d'Offres AO" if src_t == "ao" else "Avis BDC"} #{portal_id} | Ref: {ref}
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
        from_name: str = "Mostachar Alertes Marchés",
        reply_to_override: Optional[str] = None,
    ) -> tuple[bool, str, Optional[str]]:
        target_recipient = (recipient_override or self.recipient or "").strip()
        if not is_valid_email(target_recipient):
            err_msg = f"Adresse e-mail invalide (RFC 5321) : {target_recipient or '<vide>'}"
            logger.warning(f"[EMAIL SKIP] {err_msg} (subject='{subject}')")
            return False, "skipped_invalid_email", err_msg
        if not self.user or not self.password:
            logger.info(f"[MOCK EMAIL] Gmail SMTP not configured. Would send to {target_recipient}:\nSubject: {subject}")
            return True, "mocked", None

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        sender_label = (from_name or "Mostachar").strip()
        sender_addr = (getattr(settings, "smtp_from_email", None) or self.user).strip()
        msg["From"] = f"{sender_label} <{sender_addr}>"
        reply_to = (reply_to_override or getattr(settings, "smtp_reply_to", None) or "").strip()
        if reply_to and is_valid_email(reply_to):
            msg["Reply-To"] = reply_to
        msg["To"] = target_recipient
        app_base = (settings.app_url or "https://mostachar.ma").rstrip("/")
        msg["List-Unsubscribe"] = f"<{app_base}/notifications>"

        msg.attach(MIMEText(text_body, "plain", "utf-8"))
        if html_body:
            msg.attach(MIMEText(html_body, "html", "utf-8"))

        last_err: Optional[str] = None
        for attempt in range(1, 4):
            try:
                with smtplib.SMTP(self.host, self.port, timeout=15) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(self.user, self.password)
                    server.send_message(msg)
                    logger.info(f"Email '{subject}' successfully sent to {target_recipient} via {self.host}:{self.port} ({sender_addr})")
                    return True, "sent", None
            except Exception as e:
                last_err = str(e)
                if _is_permanent_smtp_error(e):
                    logger.error(f"Permanent SMTP error sending to {target_recipient}: {e}")
                    return False, "failed_permanent", last_err
                logger.warning(f"Transient SMTP error (attempt {attempt}/3) sending to {target_recipient}: {e}")
                if attempt < 3:
                    _time_mod.sleep(1.5 * attempt)
        logger.error(f"Failed to send email via SMTP after retries ({self.host}:{self.port}): {last_err}")
        return False, "failed", last_err

    async def send_document_email(
        self,
        *,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str,
        email_type: str = "doc_weekly_digest",
        tenant_id: Optional[str] = None,
        items_count: int = 0,
    ) -> tuple[bool, str, Optional[str]]:
        """Asynchronously sends a Documents Hub compliance email and records it in email_history_store."""
        ok, status_str, err = await asyncio.to_thread(
            self._send_sync_with_status,
            subject,
            text_body,
            html_body,
            recipient_override=to_email,
            from_name="Mostachar Coffre Documents",
        )
        try:
            await email_history_store.record(
                email_type=email_type,
                recipient=to_email,
                subject=subject,
                status=status_str,
                error_message=err,
                offers_count=items_count,
                portal_ids=[],
                html_content=html_body,
                text_content=text_body,
                tenant_id=tenant_id,
            )
        except Exception as log_exc:
            logger.warning(f"email_history_store.record failed for doc email: {log_exc}")
        return ok, status_str, err

    def _send_sync(
        self,
        subject: str,
        text_body: str,
        html_body: str,
        recipient_override: Optional[str] = None,
        from_name: str = "Mostachar Alertes Marchés",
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
        subject = "Réinitialisation de votre mot de passe Mostachar"
        text_body = (
            f"Bonjour {full_name or target},\n\n"
            "Une demande de réinitialisation de votre mot de passe Mostachar a été effectuée.\n\n"
            f"Cliquez sur le lien ci-dessous (valable 30 minutes) pour définir un nouveau mot de passe :\n"
            f"{reset_url}\n\n"
            "Si vous n'êtes pas à l'origine de cette demande, ignorez simplement ce message.\n"
        )
        html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:24px;color:#0F172A;">
  <div style="max-width:560px;margin:0 auto;background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0;">
    <div style="background:#0F172A;color:#FFFFFF;padding:20px 24px;">
      <div style="font-size:12px;font-weight:700;letter-spacing:0.06em;color:#34D399;text-transform:uppercase;">Mostachar Sécurité</div>
      <h1 style="margin:6px 0 0 0;font-size:18px;line-height:1.35;">Réinitialisation de mot de passe</h1>
    </div>
    <div style="padding:22px 24px;font-size:14px;line-height:1.6;color:#334155;">
      <p style="margin:0 0 12px 0;">Bonjour <strong>{safe_name}</strong>,</p>
      <p style="margin:0 0 18px 0;">Cliquez sur le bouton ci-dessous pour choisir un nouveau mot de passe pour votre compte Mostachar (lien valable <strong>30 minutes</strong>) :</p>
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
            "Mostachar Sécurité",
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

    async def send_otp_code_email(
        self,
        to_email: str,
        full_name: str,
        code: str,
        *,
        purpose: str = "verify_email",
        expires_minutes: int = 30,
    ) -> bool:
        """Sends a 6-digit verification or passwordless login OTP via configured SMTP and logs redacted history."""
        from html import escape as _html_escape

        target = (to_email or "").strip()
        if not target:
            return False
        display_name = (full_name or target).strip()
        safe_name = _html_escape(display_name)
        clean_code = str(code or "").strip()
        safe_code = _html_escape(clean_code)
        spaced_code = " ".join(clean_code) if len(clean_code) == 6 else clean_code

        if purpose == "login_otp":
            subject = f"Mostachar — Votre code de connexion : {clean_code}"
            headline = "Code de connexion à usage unique"
            intro = (
                f"Utilisez le code ci-dessous pour vous connecter à votre espace <strong>Mostachar</strong>. "
                f"Ce code expire dans <strong>{expires_minutes} minutes</strong>."
            )
            text_intro = (
                f"Utilisez ce code pour vous connecter à Mostachar (valable {expires_minutes} minutes) :"
            )
            email_type = "otp_login"
        else:
            subject = f"Mostachar — Code de vérification : {clean_code}"
            headline = "Vérifiez votre adresse e-mail"
            intro = (
                f"Bienvenue sur <strong>Mostachar</strong> ! Saisissez ce code à 6 chiffres dans la barre de vérification "
                f"de votre espace pour activer durablement votre compte et recevoir vos alertes marchés publics. "
                f"Ce code est valable <strong>{expires_minutes} minutes</strong>."
            )
            text_intro = (
                f"Bienvenue sur Mostachar ! Saisissez ce code à 6 chiffres dans votre espace pour vérifier votre e-mail "
                f"(valable {expires_minutes} minutes) :"
            )
            email_type = "otp_verify_email"

        text_body = (
            f"Bonjour {display_name},\n\n"
            f"{text_intro}\n\n"
            f"    {clean_code}\n\n"
            f"Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail.\n\n"
            f"— L'équipe Mostachar\n"
        )
        html_body = f"""<!DOCTYPE html>
<html lang="fr">
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; background-color: #F3F4F6; margin: 0; padding: 24px;">
  <div style="max-width: 540px; margin: 0 auto; background: #FFFFFF; border-radius: 14px; overflow: hidden; box-shadow: 0 4px 16px rgba(15,23,42,0.08); border: 1px solid #E5E7EB;">
    <div style="background: #0F172A; color: #FFFFFF; padding: 20px 24px;">
      <div style="font-size: 12px; text-transform: uppercase; letter-spacing: 0.08em; color: #34D399; font-weight: 700;">Mostachar · Sécurité</div>
      <h1 style="margin: 6px 0 0 0; font-size: 19px; font-weight: 700;">{headline}</h1>
    </div>
    <div style="padding: 24px; color: #1F2937; font-size: 14px; line-height: 1.6;">
      <p style="margin-top: 0;">Bonjour <strong>{safe_name}</strong>,</p>
      <p>{intro}</p>
      <div style="text-align: center; margin: 24px 0; padding: 18px 16px; background: #F0FDF4; border: 1px solid #BBF7D0; border-radius: 12px;">
        <div style="font-family: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 30px; font-weight: 800; letter-spacing: 0.22em; color: #065F46;">
          {_html_escape(spaced_code)}
        </div>
      </div>
      <p style="font-size: 12px; color: #6B7280; margin-bottom: 0;">
        Si vous n'êtes pas à l'origine de cette demande, vous pouvez ignorer cet e-mail en toute sécurité.
      </p>
    </div>
  </div>
</body>
</html>"""

        ok, status_str, err = await asyncio.to_thread(
            self._send_sync_with_status,
            subject,
            text_body,
            html_body,
            target,
            "Mostachar Sécurité",
        )
        redacted_subject = subject.replace(clean_code, "******")
        redacted_text = text_body.replace(clean_code, "******")
        redacted_html = html_body.replace(safe_code, "******").replace(_html_escape(spaced_code), "* * * * * *")
        await email_history_manager.record(
            email_type=email_type,
            recipient=target,
            subject=redacted_subject,
            status=status_str,
            html_content=redacted_html,
            text_content=redacted_text,
            portal_ids=[],
            error_message=err,
        )
        return ok

    async def send_new_subscription_notice(
        self,
        *,
        company_name: str,
        full_name: str,
        subscriber_email: str,
        sector_name: str,
        sector_slug: str = "",
        region: str = "Tout le Maroc",
        alerts_enabled: bool = True,
        auth_provider: str = "password",
        email_verified: bool = False,
        plan_label: str = "Accès Lancement",
        trial_ends_at: Any = None,
        tenant_slug: str = "",
        signed_up_at: Optional[datetime] = None,
        recipient_override: Optional[str] = None,
    ) -> bool:
        """Sends a concise internal notification when a new workspace subscribes."""
        from src.core.tenant_context import use_tenant_context
        from src.models.tenant import DEFAULT_TENANT_ID

        target = (recipient_override if recipient_override is not None else (settings.subscription_notice_email or "")).strip()
        if not target:
            logger.info("Subscription notice skipped: SUBSCRIPTION_NOTICE_EMAIL is empty.")
            return False

        subject, text_body, html_body = render_new_subscription_notice(
            company_name=company_name,
            full_name=full_name,
            subscriber_email=subscriber_email,
            sector_name=sector_name,
            sector_slug=sector_slug,
            region=region,
            alerts_enabled=alerts_enabled,
            auth_provider=auth_provider,
            email_verified=email_verified,
            plan_label=plan_label,
            trial_ends_at=trial_ends_at,
            tenant_slug=tenant_slug,
            signed_up_at=signed_up_at,
            recipient_email=target,
        )

        reply_to = subscriber_email.strip() if is_valid_email(subscriber_email) else None
        ok, status_str, err = await asyncio.to_thread(
            self._send_sync_with_status,
            subject,
            text_body,
            html_body,
            target,
            "Mostachar Inscriptions",
            reply_to,
        )
        try:
            with use_tenant_context(DEFAULT_TENANT_ID):
                await email_history_manager.record(
                    email_type="new_subscription",
                    recipient=target,
                    subject=subject,
                    status=status_str,
                    html_content=html_body,
                    text_content=text_body,
                    portal_ids=[],
                    error_message=err,
                )
        except Exception as log_exc:
            logger.warning(f"email_history_manager.record failed for new subscription notice: {log_exc}")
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
        title = notif_data.get("title", "Alerte Mostachar")
        body = notif_data.get("body", "")
        payload = notif_data.get("payload") or {}
        portal_id = notif_data.get("portal_id")
        app_base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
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
        subject = f"[{prio} Mostachar] {title[:90]}"
        html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:20px;">
<div style="max-width:620px;margin:0 auto;background:#FFFFFF;border-radius:10px;overflow:hidden;border:1px solid #E2E8F0;">
  <div style="background:{header_bg};color:#FFFFFF;padding:18px 22px;">
    <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;opacity:0.9;">Mostachar Intelligence &bull; Alerte {prio}</div>
    <h1 style="margin:6px 0 0 0;font-size:18px;line-height:1.35;">{title}</h1>
  </div>
  <div style="padding:20px 22px;color:#1E293B;font-size:14px;line-height:1.55;">
    <p style="margin:0 0 12px 0;">{body}</p>
    {facts_table}
    <div style="margin-top:18px;">
      <a href="{full_url}" style="background:#0F172A;color:#FFFFFF;text-decoration:none;padding:10px 18px;border-radius:6px;font-weight:700;font-size:13px;display:inline-block;">Ouvrir dans Mostachar →</a>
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
        min_score_ao: Optional[float] = None,
    ) -> bool:
        """Dispatches the consolidated daily digest of new offers >= min_score and logs full history."""
        if not items:
            logger.info(f"[DailyDigest] No new offers >= {min_score:.0f}% for {digest_date}; skipping email.")
            return False

        target_recipient = (recipient_override or self.recipient or "unconfigured").strip()
        count = len(items)
        prefix = f"[{profile_name}] " if profile_name else ""
        if count == 1:
            it0 = items[0]
            kind0 = "AO" if it0.get("source_type") == "ao" else "BDC"
            ref0 = str((it0.get("ao_detail") or {}).get("ref_consultation") or it0.get("reference") or it0.get("portal_id") or "")
            loc0 = str(it0.get("execution_location") or "").strip().title()
            dl_info = _format_casablanca_deadline(it0.get("deadline_dt") or it0.get("deadline_at"))
            short_dl = f" | Clôture {dl_info['short']}" if dl_info.get("short") else ""
            loc_part = f" — {loc0}" if loc0 else ""
            subject = f"{prefix}[Mostachar] {kind0} {ref0}{loc_part}{short_dl}".strip()
        else:
            urgent_cnt = sum(
                1 for i in items
                if _format_casablanca_deadline(i.get("deadline_dt") or i.get("deadline_at")).get("urgent")
            )
            urg_txt = f" ({urgent_cnt} urgente{'s' if urgent_cnt > 1 else ''})" if urgent_cnt else ""
            subject = f"{prefix}[Mostachar] {count} nouvelles offres{urg_txt} · {digest_date}"
        html_body = render_daily_digest_html(items, digest_date, min_score, min_score_ao=min_score_ao)
        text_body = render_daily_digest_text(items, digest_date, min_score, min_score_ao=min_score_ao)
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


_FR_DAYS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
_FR_MONTHS = [
    "", "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]


def _format_casablanca_deadline(raw_val: Any) -> Dict[str, Any]:
    """Convert UTC/ISO/datetime deadline into localized Africa/Casablanca display + urgency."""
    from zoneinfo import ZoneInfo

    if not raw_val or str(raw_val).strip().upper() == "N/A":
        return {"date_label": "Non précisée", "time_label": "", "short": "", "badge": "À vérifier", "urgent": False, "closed": False}
    dt: Optional[datetime] = None
    if isinstance(raw_val, datetime):
        dt = raw_val
    else:
        s = str(raw_val).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except Exception:
            return {"date_label": s, "time_label": "", "short": "", "badge": "À vérifier", "urgent": False, "closed": False}
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ma = dt.astimezone(ZoneInfo("Africa/Casablanca"))
    now_ma = datetime.now(ZoneInfo("Africa/Casablanca"))
    delta_h = (ma - now_ma).total_seconds() / 3600.0
    if delta_h < 0:
        badge, urgent, closed = "Clôturé", False, True
    elif delta_h <= 48:
        hrs = max(1, int(round(delta_h)))
        badge, urgent, closed = (f"Urgent · {hrs}h" if hrs < 24 else f"Dans {max(1, int(delta_h // 24))}j {hrs % 24}h"), True, False
    else:
        days = int(delta_h // 24)
        badge, urgent, closed = f"Dans {days} jours", False, False
    date_label = f"{_FR_DAYS[ma.weekday()]} {ma.day} {_FR_MONTHS[ma.month]} {ma.year}"
    time_label = ma.strftime("%H:%M")
    short = ma.strftime("%d/%m à %Hh%M").replace("h00", "h")
    return {
        "date_label": date_label,
        "time_label": time_label,
        "short": short,
        "badge": badge,
        "urgent": urgent,
        "closed": closed,
    }


def _human_qty_label(qty: Any, unit: Any) -> str:
    u = str(unit or "U").strip()
    try:
        q = float(qty if qty is not None else 1)
    except Exception:
        q = 1.0
    q_txt = str(int(q)) if q.is_integer() else f"{q:g}"
    u_low = u.lower()
    if u_low in ("f", "forfait", "forf", "forf."):
        return f"{q_txt} forfait{'s' if q > 1 else ''}"
    if u_low in ("u", "unité", "unite", "pcs"):
        return f"{q_txt} unité{'s' if q > 1 else ''}"
    return f"{q_txt} {u}"


def _esc(val: Any) -> str:
    from html import escape as _html_escape
    return _html_escape(str(val if val is not None else ""), quote=True)


def _offer_urls(item: Dict[str, Any], app_base_url: str) -> Dict[str, str]:
    pid = item.get("portal_id", "N/A")
    source_type = str(item.get("source_type") or "bdc").lower()
    ao_info = item.get("ao_detail") or {}
    if source_type == "ao":
        fiche_url = f"{app_base_url}/ao/{pid}"
        analyse_url = f"{app_base_url}/ao/{pid}/analyse"
        portal_url = (
            item.get("portal_url")
            or ao_info.get("portal_detail_url")
            or f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation={ao_info.get('ref_consultation', pid)}"
        )
    else:
        fiche_url = f"{app_base_url}/avis/{pid}"
        analyse_url = f"{app_base_url}/avis/{pid}/analyse"
        portal_url = item.get("portal_url") or f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{pid}"
    return {"fiche_url": fiche_url, "analyse_url": analyse_url, "portal_url": portal_url}


def _render_digest_card(idx: int, item: Dict[str, Any], app_base_url: str, *, compact: bool = False) -> str:
    portal_id = item.get("portal_id", "N/A")
    source_type = str(item.get("source_type") or "bdc").lower()
    ao_info = item.get("ao_detail") or {}
    ref = str(item.get("reference") or "N/A")
    title = str(item.get("title") or "")
    buyer = str(item.get("buyer_name") or "Acheteur public")
    location = str(item.get("execution_location") or "Maroc")
    dl = _format_casablanca_deadline(item.get("deadline_dt") or item.get("deadline_at"))
    ai_score = item.get("ai_score")
    cascade_score = item.get("cascade_score")
    ai_txt = f"{float(ai_score):.0f} %" if ai_score is not None else "Non calculé"
    cas_txt = f"{float(cascade_score):.0f} %" if cascade_score is not None else "Non calculé"
    domain = str(item.get("ai_domain") or "Marché public")
    urls = _offer_urls(item, app_base_url)

    type_badge = "APPEL D'OFFRES" if source_type == "ao" else "BON DE COMMANDE"
    type_color = "#3730A3" if source_type == "ao" else "#3448B5"
    type_bg = "#EEF2FF" if source_type == "ao" else "#EEF1FF"

    # Gate 1: Délai & Visite
    visite = bool(ao_info.get("visite_obligatoire") or item.get("visite_obligatoire"))
    visite_date = str(ao_info.get("visite_date") or item.get("visite_date") or "").strip()
    if dl["closed"]:
        g1_bg, g1_fg, g1_val = "#F1F5F9", "#475569", "Clôturé"
    elif dl["urgent"] or visite:
        g1_bg, g1_fg = "#FFF5F3", "#9A2F25"
        g1_val = f"Visite obligatoire{(' · ' + visite_date[:10]) if visite_date else ''}" if visite else dl["badge"]
    else:
        g1_bg, g1_fg, g1_val = "#F0FDF4", "#166534", dl["badge"]
    g1_sub = f"{dl['short']} · Maroc" if dl["short"] else "Date à vérifier"

    # Gate 2: Plafond Art. 91 (ce secteur) vs Caution / Budget MO (AO)
    if source_type == "ao":
        est = ao_info.get("estimation_mad")
        caut = ao_info.get("caution_provisoire_mad")
        proc = str(ao_info.get("procedure_type") or "").strip()
        attr_mode = str(ao_info.get("attribution_mode") or "").strip()
        g2_title = "2. Caution &amp; Budget MO"
        g2_val = f"Caution : {caut:,.0f} DH".replace(",", " ") if caut is not None else "Caution : voir RC"
        parts_g2 = []
        if est is not None:
            parts_g2.append(f"Est. {est:,.0f} DH".replace(",", " "))
        if proc:
            parts_g2.append(proc)
        if attr_mode:
            parts_g2.append(attr_mode)
        g2_sub = _esc(" · ".join(parts_g2)) if parts_g2 else "Budget : non communiqué"
        g2_bg, g2_fg = "#F8FAFC", "#1E293B"
    else:
        g2_title = "2. Plafond Art. 91 (secteur)"
        hr_sector = item.get("art91_sector_remaining_mad")
        hr_pct = item.get("art91_sector_pct")
        hr_legacy = item.get("art91_headroom_mad")
        if hr_pct is not None:
            g2_val = f"{float(hr_pct):.0f} % consommé"
            rem_txt = f" ({float(hr_sector):,.0f} DH rest.)".replace(",", " ") if hr_sector is not None else ""
            g2_sub = _esc((str(item.get("art91_sector_label") or "Secteur actif"))[:40] + rem_txt)
            if float(hr_pct) >= 90:
                g2_bg, g2_fg = "#FFF5F3", "#9A2F25"
            elif float(hr_pct) >= 70:
                g2_bg, g2_fg = "#FFFBEB", "#92400E"
            else:
                g2_bg, g2_fg = "#F0FDF4", "#166534"
        elif hr_sector is not None:
            if float(hr_sector) <= 0:
                g2_val, g2_sub, g2_bg, g2_fg = "Plafond atteint (0 DH)", "Aucune marge Art. 91", "#FFF5F3", "#9A2F25"
            else:
                g2_val, g2_sub, g2_bg, g2_fg = f"{float(hr_sector):,.0f} DH restant".replace(",", " "), "Ce secteur (indicatif)", "#F0FDF4", "#166534"
        elif hr_legacy is not None and float(hr_legacy) <= 0:
            # NEVER render an unverified global 0 MAD as green!
            g2_val, g2_sub, g2_bg, g2_fg = "À vérifier", "Total acheteur tous secteurs", "#FFFBEB", "#92400E"
        elif hr_legacy is not None:
            g2_val, g2_sub, g2_bg, g2_fg = f"{float(hr_legacy):,.0f} DH (global)".replace(",", " "), "À vérifier par secteur", "#FFFBEB", "#92400E"
        else:
            g2_val, g2_sub, g2_bg, g2_fg = "Non calculée", "À vérifier sur la fiche", "#F8FAFC", "#475569"

    # Gate 3: Concurrence Acheteur (strictly BDC vs AO + top competitor when available)
    b_sec = item.get("buyer_sector_bdc") if source_type != "ao" else item.get("buyer_sector_ao")
    b_all = item.get("buyer_total_bdc") if source_type != "ao" else item.get("buyer_total_ao")
    b_ytd = item.get("buyer_ytd_bdc") if source_type != "ao" else None
    top_comps = item.get("buyer_top_competitors") or []
    inc_share = item.get("incumbent_share_pct")
    unit_lbl = "AO" if source_type == "ao" else "BDC"
    if b_sec is not None:
        g3_val = f"{int(b_sec)} {unit_lbl} (même secteur)"
        if top_comps and top_comps[0].get("name"):
            tc_name = str(top_comps[0]["name"])[:24]
            tc_sh = f" ({top_comps[0]['share_pct']:.0f}%)" if top_comps[0].get("share_pct") is not None else ""
            g3_sub = f"Top acheteur : {tc_name}{tc_sh}"
        else:
            g3_sub = f"{int(b_all)} {unit_lbl} au total" if b_all is not None else "Historique observé"
        g3_bg, g3_fg = ("#FFFBEB", "#92400E") if (int(b_sec) >= 5 or (inc_share is not None and float(inc_share) >= 50)) else ("#F0FDF4", "#166534")
    elif b_all is not None:
        ytd_part = f" ({int(b_ytd)} cette année)" if b_ytd is not None else ""
        g3_val = f"{int(b_all)} {unit_lbl} observé{'s' if int(b_all) > 1 else ''}{ytd_part}"
        if top_comps and top_comps[0].get("name"):
            tc_name = str(top_comps[0]["name"])[:24]
            tc_sh = f" ({top_comps[0]['share_pct']:.0f}%)" if top_comps[0].get("share_pct") is not None else ""
            g3_sub = f"Top acheteur : {tc_name}{tc_sh}"
        else:
            g3_sub = "Historique acheteur" if int(b_all) > 0 else "Aucun historique connu"
        g3_bg, g3_fg = ("#FFFBEB", "#92400E") if (inc_share is not None and float(inc_share) >= 50) else ("#F0FDF4", "#166534")
    elif top_comps and top_comps[0].get("name"):
        tc_name = str(top_comps[0]["name"])[:24]
        g3_val = f"Leader : {tc_name}"
        g3_sub = f"Part {float(inc_share):.0f}% (marchés sim.)" if inc_share is not None else "Concurrents similaires"
        g3_bg, g3_fg = "#FFFBEB", "#92400E"
    else:
        g3_val, g3_sub, g3_bg, g3_fg = "À vérifier sur la fiche", "Historique acheteur", "#F8FAFC", "#475569"

    # Gate 4: Exigences & Risques
    red_flags = [str(f) for f in (item.get("red_flags") or []) if f]
    unreadable = [str(f) for f in (item.get("unreadable_files") or []) if f]
    total_vigs = len(red_flags) + len(unreadable)
    if total_vigs:
        g4_bg, g4_fg = "#FFFBEB", "#92400E"
        g4_val = f"{total_vigs} point{'s' if total_vigs > 1 else ''} de vigilance"
        g4_sub = _esc((red_flags[0] if red_flags else f"À lire : {unreadable[0]}")[:62])
    else:
        g4_bg, g4_fg, g4_val, g4_sub = "#F0FDF4", "#166534", "Aucun blocage détecté", "Vérifier pièces officielles"

    # Line items (single forfait skips redundant description table!)
    line_items = item.get("line_items") or []
    scope_html = ""
    if len(line_items) == 1 and str(line_items[0].get("unit") or "").lower() in ("f", "forfait", "forf", "forf."):
        qty_summary = _human_qty_label(line_items[0].get("quantity", 1), line_items[0].get("unit", "F"))
        scope_html = f'<div style="font-family:Arial,Helvetica,sans-serif;color:#52627A;font-size:12px;padding-top:10px;">Quantité : <strong style="color:#17243A;">{_esc(qty_summary)}</strong></div>'
    elif line_items and not compact:
        rows = ""
        for li in line_items[:5]:
            rows += (
                f'<tr>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:12px;color:#52627A;font-weight:700;white-space:nowrap;">#{int(li.get("item_order", 0)):02d}</td>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:12px;color:#17243A;">{_esc(li.get("designation", ""))}</td>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:12px;color:#475569;text-align:right;white-space:nowrap;">{_esc(_human_qty_label(li.get("quantity", 1), li.get("unit", "U")))}</td>'
                f'</tr>'
            )
        if len(line_items) > 5:
            rows += f'<tr><td colspan="3" style="padding:6px 8px;font-size:11px;color:#64748B;font-style:italic;">+ {len(line_items) - 5} autre(s) ligne(s) sur la fiche</td></tr>'
        scope_html = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:14px;border:1px solid #E2E8F0;border-radius:8px;">'
            '<tr><th align="left" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">N°</th>'
            '<th align="left" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">Désignation</th>'
            '<th align="right" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">Qté</th></tr>'
            f'{rows}</table>'
        )

    flags_html = ""
    if red_flags and not compact:
        items_li = "".join(f'<li style="margin:2px 0;">{_esc(f)}</li>' for f in red_flags[:4])
        flags_html = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:12px;background:#FFFBEB;border:1px solid #FDE68A;border-left:3px solid #D97706;border-radius:6px;">'
            f'<tr><td style="padding:9px 12px;font-family:Arial,Helvetica,sans-serif;font-size:12px;color:#78350F;"><strong>Points de vigilance :</strong><ul style="margin:4px 0 0;padding-left:18px;">{items_li}</ul></td></tr></table>'
        )

    # Financial reference (Budget MO & Comparatif, clearly separated)
    sim_med = item.get("similar_awards_median_mad")
    sim_cnt = int(item.get("similar_awards_count") or 0)
    budget_mo = ao_info.get("estimation_mad") if source_type == "ao" else item.get("estimation_mad")
    budget_txt = f"{float(budget_mo):,.0f} MAD".replace(",", " ") if budget_mo is not None else "Non communiqué"
    comp_txt = f"~{float(sim_med):,.0f} MAD (n={sim_cnt}, à vérifier)".replace(",", " ") if sim_med is not None else "Non disponible"

    dl_box_bg = "#FFF5F3" if (dl["urgent"] or not dl["closed"]) else "#F1F5F9"
    dl_box_bd = "#F6D7D2" if (dl["urgent"] or not dl["closed"]) else "#CBD5E1"
    dl_box_fg = "#7D271F" if (dl["urgent"] or not dl["closed"]) else "#334155"
    dl_badge_bg = "#FCE4E0" if dl["urgent"] else ("#E2E8F0" if dl["closed"] else "#FEF3C7")
    dl_badge_fg = "#9A2F25" if dl["urgent"] else ("#475569" if dl["closed"] else "#92400E")

    return f"""
    <table id="offer-{_esc(portal_id)}" role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #E2E8F0;border-radius:12px;margin-bottom:18px;background:#FFFFFF;">
      <tr>
        <td style="padding:18px 20px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr>
              <td valign="middle" style="font-family:Arial,Helvetica,sans-serif;">
                <span style="display:inline-block;background:{type_bg};color:{type_color};font-size:10px;line-height:16px;letter-spacing:.7px;font-weight:700;padding:3px 8px;border-radius:4px;">{type_badge}</span>
                {('<span style="display:inline-block;background:#FEF3C7;color:#92400E;font-size:10px;line-height:16px;letter-spacing:.5px;font-weight:700;padding:3px 7px;border-radius:4px;margin-left:4px;">PROLONGATION</span>') if item.get("alert_reason") == "deadline_extended" else ''}
                <span style="display:inline-block;color:#66748A;font-size:11px;padding-left:6px;">#{idx} · Réf. {_esc(ref)}</span>
              </td>
              <td align="right" valign="middle" style="font-family:Arial,Helvetica,sans-serif;color:#66748A;font-size:11px;white-space:nowrap;">Mostachar #{_esc(portal_id)}</td>
            </tr>
          </table>

          <div class="title" style="font-family:Arial,Helvetica,sans-serif;color:#17243A;font-size:{'17px' if compact else '20px'};line-height:1.32;font-weight:700;padding-top:12px;">{_esc(title)}</div>
          <div style="font-family:Arial,Helvetica,sans-serif;color:#66748A;font-size:12px;line-height:18px;padding-top:6px;">
            <strong style="color:#24334A;">{_esc(buyer)}</strong> &nbsp;|&nbsp; {_esc(location)} &nbsp;|&nbsp; {_esc(domain)}
          </div>

          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:14px;background:{dl_box_bg};border:1px solid {dl_box_bd};border-radius:8px;">
            <tr>
              <td style="padding:11px 14px;font-family:Arial,Helvetica,sans-serif;">
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                  <tr>
                    <td valign="middle">
                      <div style="font-size:10px;letter-spacing:.8px;text-transform:uppercase;font-weight:700;color:{dl_box_fg};opacity:.85;">Date limite de remise</div>
                      <div style="font-size:13px;font-weight:700;color:{dl_box_fg};padding-top:2px;">{_esc(dl['date_label'])}{(' · ' + _esc(dl['time_label']) + ' · Heure du Maroc') if dl['time_label'] else ''}</div>
                    </td>
                    <td align="right" valign="middle" style="padding-left:8px;white-space:nowrap;">
                      <span style="display:inline-block;background:{dl_badge_bg};color:{dl_badge_fg};border-radius:20px;padding:5px 10px;font-size:11px;font-weight:700;">{_esc(dl['badge'])}</span>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
          </table>

          <!-- Contrôle Limites & Éligibilité (4 gates: 2x2 desktop / stacked mobile) -->
          <div style="font-family:Arial,Helvetica,sans-serif;font-size:10px;letter-spacing:.8px;text-transform:uppercase;font-weight:700;color:#64748B;padding-top:14px;padding-bottom:6px;">Contrôle limites &amp; éligibilité</div>
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr class="mobile-stack">
              <td width="50%" valign="top" style="padding:0 5px 8px 0;">
                <div style="background:{g1_bg};border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;font-family:Arial,Helvetica,sans-serif;">
                  <div style="font-size:9px;text-transform:uppercase;letter-spacing:.5px;color:#64748B;font-weight:700;">1. Délai &amp; Visite</div>
                  <div style="font-size:12px;font-weight:700;color:{g1_fg};padding-top:2px;">{_esc(g1_val)}</div>
                  <div style="font-size:10px;color:#64748B;padding-top:1px;">{_esc(g1_sub)}</div>
                </div>
              </td>
              <td width="50%" valign="top" style="padding:0 0 8px 5px;">
                <div style="background:{g2_bg};border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;font-family:Arial,Helvetica,sans-serif;">
                  <div style="font-size:9px;text-transform:uppercase;letter-spacing:.5px;color:#64748B;font-weight:700;">{g2_title}</div>
                  <div style="font-size:12px;font-weight:700;color:{g2_fg};padding-top:2px;">{_esc(g2_val)}</div>
                  <div style="font-size:10px;color:#64748B;padding-top:1px;">{g2_sub}</div>
                </div>
              </td>
            </tr>
            <tr class="mobile-stack">
              <td width="50%" valign="top" style="padding:0 5px 0 0;">
                <div style="background:{g3_bg};border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;font-family:Arial,Helvetica,sans-serif;">
                  <div style="font-size:9px;text-transform:uppercase;letter-spacing:.5px;color:#64748B;font-weight:700;">3. Concurrence acheteur</div>
                  <div style="font-size:12px;font-weight:700;color:{g3_fg};padding-top:2px;">{_esc(g3_val)}</div>
                  <div style="font-size:10px;color:#64748B;padding-top:1px;">{_esc(g3_sub)}</div>
                </div>
              </td>
              <td width="50%" valign="top" style="padding:0 0 0 5px;">
                <div style="background:{g4_bg};border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;font-family:Arial,Helvetica,sans-serif;">
                  <div style="font-size:9px;text-transform:uppercase;letter-spacing:.5px;color:#64748B;font-weight:700;">4. Exigences &amp; Risques</div>
                  <div style="font-size:12px;font-weight:700;color:{g4_fg};padding-top:2px;">{_esc(g4_val)}</div>
                  <div style="font-size:10px;color:#64748B;padding-top:1px;">{g4_sub}</div>
                </div>
              </td>
            </tr>
          </table>

          <!-- Pertinence séparée + Repères financiers -->
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:12px;border-top:1px solid #EDF2F7;padding-top:10px;">
            <tr class="mobile-stack">
              <td width="50%" style="padding:10px 8px 0 0;font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#52627A;">
                Pertinence IA : <strong style="color:#17243A;">{_esc(ai_txt)}</strong> &nbsp;|&nbsp; Règles : <strong style="color:#17243A;">{_esc(cas_txt)}</strong>
              </td>
              <td width="50%" align="right" style="padding:10px 0 0 8px;font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#52627A;">
                Budget MO : <strong style="color:#17243A;">{_esc(budget_txt)}</strong>
                {(' · Comp. : <strong style="color:#17243A;">' + _esc(comp_txt) + '</strong>') if sim_med is not None else ''}
              </td>
            </tr>
          </table>

          {scope_html}
          {flags_html}

          <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:16px;">
            <tr class="mobile-stack">
              <td class="mobile-full" style="padding-right:8px;">
                <a href="{_esc(urls['fiche_url'])}" style="display:inline-block;background:#14233B;color:#FFFFFF;font-family:Arial,Helvetica,sans-serif;font-size:12px;font-weight:700;padding:10px 16px;border-radius:7px;text-decoration:none;">Ouvrir la fiche &amp; analyser</a>
              </td>
              <td class="mobile-full">
                <a href="{_esc(urls['portal_url'])}" target="_blank" style="display:inline-block;background:#F1F5F9;color:#1E293B;border:1px solid #CBD5E1;font-family:Arial,Helvetica,sans-serif;font-size:12px;font-weight:600;padding:9px 14px;border-radius:7px;text-decoration:none;">Source officielle</a>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>"""


def render_daily_digest_html(
    items: List[Dict[str, Any]],
    digest_date: str,
    min_score: float = 70.0,
    min_score_ao: Optional[float] = None,
) -> str:
    """Responsive table-based Mostachar Workspace Digest V2 (adaptive 1-offer vs multi-offer + 4-gate limits)."""
    app_base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
    count = len(items)
    compact = count > 2
    has_ao = any(str(i.get("source_type") or "bdc").lower() == "ao" for i in items)
    has_bdc = any(str(i.get("source_type") or "bdc").lower() != "ao" for i in items)
    if min_score_ao is not None and has_ao and has_bdc and float(min_score_ao) != float(min_score):
        threshold_label = f"Seuils actifs : BDC ≥ {min_score:.0f} % · AO ≥ {float(min_score_ao):.0f} %"
    elif min_score_ao is not None and has_ao and not has_bdc:
        threshold_label = f"Seuil AO actif : ≥ {float(min_score_ao):.0f} %"
    else:
        threshold_label = f"Seuil de pertinence actif : ≥ {min_score:.0f} %"

    # Preheader (first visible inbox preview line)
    if count == 1:
        dl0 = _format_casablanca_deadline(items[0].get("deadline_dt") or items[0].get("deadline_at"))
        preheader = f"{items[0].get('reference', '')} — {str(items[0].get('title', ''))[:90]}. Clôture {dl0['short']} (heure Maroc)."
    else:
        preheader = f"{count} nouvelles opportunités marchés publics >= {min_score:.0f} % détectées par Mostachar."

    # Top summary table when sending multiple offers (avoids scroll fatigue & Gmail clip)
    summary_table = ""
    if count > 1:
        srows = ""
        for idx, it in enumerate(items, start=1):
            dl_s = _format_casablanca_deadline(it.get("deadline_dt") or it.get("deadline_at"))
            pid = _esc(it.get("portal_id", ""))
            best = max(float(it.get("ai_score") or 0), float(it.get("cascade_score") or 0))
            srows += (
                f'<tr>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:11px;font-weight:700;"><a href="#offer-{pid}" style="color:#3448B5;text-decoration:none;">{_esc(it.get("reference") or pid)}</a></td>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:11px;color:#24334A;">{_esc(str(it.get("buyer_name") or "")[:34])}</td>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:11px;color:{"#9A2F25" if dl_s["urgent"] else "#475569"};font-weight:600;white-space:nowrap;">{_esc(dl_s["short"] or "À vérifier")}</td>'
                f'<td align="right" style="padding:7px 8px;border-bottom:1px solid #E5EAF1;font-size:11px;font-weight:700;color:#17243A;white-space:nowrap;">{best:.0f} %</td>'
                f'</tr>'
            )
        summary_table = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:18px;border:1px solid #E2E8F0;border-radius:10px;">'
            '<tr><th align="left" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">Réf.</th>'
            '<th align="left" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">Acheteur</th>'
            '<th align="left" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">Clôture</th>'
            '<th align="right" style="padding:7px 8px;background:#F8FAFC;border-bottom:1px solid #E2E8F0;font-size:10px;color:#64748B;text-transform:uppercase;">Score</th></tr>'
            f'{srows}</table>'
        )

    cards_html = "".join(
        _render_digest_card(idx, it, app_base_url, compact=compact)
        for idx, it in enumerate(items, start=1)
    )
    headline = (
        "1 nouvelle opportunité à examiner"
        if count == 1
        else f"{count} nouvelles opportunités à examiner"
    )

    return f"""<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light">
  <title>Mostachar Workspace — {_esc(headline)}</title>
  <style>
    html,body{{margin:0!important;padding:0!important;width:100%!important;background:#F3F5F9;}}
    table{{border-collapse:collapse!important;border-spacing:0!important;}}
    a{{text-decoration:none;}}
    .preheader{{display:none!important;visibility:hidden;opacity:0;color:transparent;height:0;width:0;overflow:hidden;mso-hide:all;}}
    @media screen and (max-width:600px){{
      .outer-pad{{padding:10px 6px!important;}}
      .container{{width:100%!important;max-width:100%!important;}}
      .content-pad{{padding-left:16px!important;padding-right:16px!important;}}
      .title{{font-size:19px!important;line-height:1.28!important;}}
      .mobile-stack,.mobile-stack>td{{display:block!important;width:100%!important;box-sizing:border-box!important;padding-left:0!important;padding-right:0!important;}}
      .mobile-stack>td+td{{padding-top:8px!important;}}
      .mobile-full,.mobile-full a{{display:block!important;width:100%!important;box-sizing:border-box!important;text-align:center!important;}}
    }}
  </style>
</head>
<body style="margin:0;padding:0;background:#F3F5F9;">
  <div class="preheader">{_esc(preheader)}</div>
  <table role="presentation" width="100%" bgcolor="#F3F5F9" cellpadding="0" cellspacing="0" border="0">
    <tr>
      <td align="center" class="outer-pad" style="padding:24px 12px;">
        <table role="presentation" class="container" width="680" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:680px;">
          <tr>
            <td bgcolor="#14233B" class="content-pad" style="padding:20px 28px;border-radius:14px 14px 0 0;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td align="left" valign="middle" style="font-family:Arial,Helvetica,sans-serif;">
                    <div style="color:#FFFFFF;font-size:19px;font-weight:700;letter-spacing:.3px;">MOSTACHAR<span style="color:#8FA7FF;">.</span></div>
                    <div style="color:#B9C5D8;font-size:10px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase;padding-top:3px;">Workspace · Veille marchés publics</div>
                  </td>
                  <td align="right" valign="middle" style="font-family:Arial,Helvetica,sans-serif;color:#D7DFEC;font-size:11px;line-height:16px;">
                    <strong style="color:#FFFFFF;">{_esc(digest_date)}</strong><br>Synthèse quotidienne
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td bgcolor="#FFFFFF" class="content-pad" style="padding:22px 28px 14px;border-left:1px solid #E5EAF1;border-right:1px solid #E5EAF1;">
              <div style="font-family:Arial,Helvetica,sans-serif;color:#4258C8;font-size:10px;letter-spacing:1.1px;font-weight:700;text-transform:uppercase;">Votre sélection du jour</div>
              <div style="font-family:Arial,Helvetica,sans-serif;color:#17243A;font-size:22px;line-height:28px;font-weight:700;padding-top:5px;">{_esc(headline)}</div>
              <div style="font-family:Arial,Helvetica,sans-serif;color:#66748A;font-size:12px;line-height:18px;padding-top:4px;">{_esc(threshold_label)} · Scores indicatifs à vérifier dans la publication officielle.</div>
            </td>
          </tr>
          <tr>
            <td bgcolor="#FFFFFF" class="content-pad" style="padding:4px 28px 20px;border-left:1px solid #E5EAF1;border-right:1px solid #E5EAF1;">
              {summary_table}
              {cards_html}
            </td>
          </tr>
          <tr>
            <td bgcolor="#F8FAFC" class="content-pad" style="padding:16px 28px;border:1px solid #E5EAF1;border-top:none;border-radius:0 0 14px 14px;font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#64748B;text-align:center;line-height:18px;">
              Informations indicatives — vérifiez toujours l'avis et le DCE officiels sur marchespublics.gov.ma.<br>
              <a href="{_esc(app_base_url)}/notifications" style="color:#3448B5;font-weight:600;text-decoration:underline;">Gérer mes alertes</a>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def render_daily_digest_text(
    items: List[Dict[str, Any]],
    digest_date: str,
    min_score: float = 70.0,
    min_score_ao: Optional[float] = None,
) -> str:
    """Plain-text fallback with localized Casablanca deadlines and exact BDC/AO links."""
    app_base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
    has_ao = any(str(i.get("source_type") or "bdc").lower() == "ao" for i in items)
    has_bdc = any(str(i.get("source_type") or "bdc").lower() != "ao" for i in items)
    if min_score_ao is not None and has_ao and not has_bdc:
        thr_txt = f">= {float(min_score_ao):.0f} % (AO)"
    elif min_score_ao is not None and has_ao and has_bdc and float(min_score_ao) != float(min_score):
        thr_txt = f"BDC >= {min_score:.0f} % · AO >= {float(min_score_ao):.0f} %"
    else:
        thr_txt = f">= {min_score:.0f} %"
    lines = [
        f"MOSTACHAR WORKSPACE — SYNTHÈSE DU {digest_date} ({len(items)} offre(s) {thr_txt})",
        "=" * 72,
        "",
    ]
    for idx, item in enumerate(items, start=1):
        pid = item.get("portal_id", "N/A")
        kind = "AO" if item.get("source_type") == "ao" else "BDC"
        urls = _offer_urls(item, app_base_url)
        dl = _format_casablanca_deadline(item.get("deadline_dt") or item.get("deadline_at"))
        ai_txt = f"{float(item['ai_score']):.0f}%" if item.get("ai_score") is not None else "Non calculé"
        cas_txt = f"{float(item['cascade_score']):.0f}%" if item.get("cascade_score") is not None else "Non calculé"
        lines.extend([
            f"[{idx}] {kind} #{pid} (Réf: {item.get('reference', 'N/A')}) | IA: {ai_txt} | Règles: {cas_txt}",
            f"Objet     : {item.get('title', '')}",
            f"Acheteur  : {item.get('buyer_name', '')} ({item.get('execution_location', 'Maroc')})",
            f"Clôture   : {dl['date_label']}{(' · ' + dl['time_label'] + ' · Heure Maroc') if dl['time_label'] else ''} ({dl['badge']})",
            f"Fiche     : {urls['fiche_url']}",
            f"Officiel  : {urls['portal_url']}",
        ])
        for rf in (item.get("red_flags") or [])[:3]:
            lines.append(f"Vigilance : {rf}")
        lines.append("-" * 72)
    lines.append(f"Gérer mes alertes : {app_base_url}/notifications")
    return "\n".join(lines)


def send_plain_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    html_body: Optional[str] = None,
    from_name: str = "Mostachar Sécurité",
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


def _clean_single_line(value: Any, fallback: str = "-") -> str:
    txt = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return txt or fallback


def _format_notice_datetime(raw_val: Any, *, include_time: bool = True) -> str:
    """Formats a datetime/ISO timestamp in Africa/Casablanca with safe UTC fallback."""
    from zoneinfo import ZoneInfo

    dt: Optional[datetime] = None
    if isinstance(raw_val, datetime):
        dt = raw_val
    elif isinstance(raw_val, str) and raw_val.strip():
        try:
            dt = datetime.fromisoformat(raw_val.strip().replace("Z", "+00:00"))
        except ValueError:
            return _clean_single_line(raw_val)
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        local_dt = dt.astimezone(ZoneInfo("Africa/Casablanca"))
        tz_label = "Casablanca"
    except Exception:
        local_dt = dt.astimezone(timezone.utc)
        tz_label = "UTC"
    if include_time:
        return f"{local_dt.strftime('%d/%m/%Y à %H:%M')} ({tz_label})"
    return local_dt.strftime("%d/%m/%Y")


def render_new_subscription_notice(
    *,
    company_name: str,
    full_name: str,
    subscriber_email: str,
    sector_name: str,
    sector_slug: str = "",
    region: str = "Tout le Maroc",
    alerts_enabled: bool = True,
    auth_provider: str = "password",
    email_verified: bool = False,
    plan_label: str = "Accès Lancement",
    trial_ends_at: Any = None,
    tenant_slug: str = "",
    signed_up_at: Optional[datetime] = None,
    recipient_email: str = "",
    app_url: Optional[str] = None,
) -> tuple[str, str, str]:
    """Builds a minimal, scannable (subject, text_body, html_body) notice for a new workspace signup."""
    from html import escape as _html_escape

    clean_company = _clean_single_line(company_name, "Nouvelle entreprise")
    clean_name = _clean_single_line(full_name)
    clean_email = _clean_single_line(subscriber_email)
    clean_sector = _clean_single_line(sector_name or sector_slug)
    short_sector = clean_sector.split(" (", 1)[0].strip()
    if len(short_sector) > 36:
        short_sector = short_sector[:35].rstrip() + "…"
    clean_region = _clean_single_line(region, "Tout le Maroc")
    clean_plan = _clean_single_line(plan_label, "Accès Lancement")
    clean_slug = _clean_single_line(tenant_slug)
    clean_recipient = _clean_single_line(recipient_email, "")
    method_label = "Google" if str(auth_provider or "").lower() == "google" else "E-mail + mot de passe"
    alerts_label = "Activées" if alerts_enabled else "Désactivées"
    verify_label = "vérifié" if email_verified else "en attente OTP"
    signed_label = _format_notice_datetime(signed_up_at or datetime.now(timezone.utc), include_time=True)
    trial_label = _format_notice_datetime(trial_ends_at, include_time=False)
    plan_full = f"{clean_plan} (essai jusqu'au {trial_label})" if trial_label else clean_plan

    raw_base = (app_url if app_url is not None else (settings.app_url or "https://mostachar.ma")).strip().rstrip("/")
    if not raw_base.startswith(("https://", "http://")):
        raw_base = "https://mostachar.ma"
    admin_url = f"{raw_base}/admin/platform"

    subject = f"Nouvelle inscription — {clean_company}"
    if short_sector and short_sector != "-":
        subject = f"{subject} ({short_sector})"

    text_lines = [
        "Nouvelle inscription Mostachar",
        "----------------------------------------",
        f"Entreprise : {clean_company}",
        f"Contact    : {clean_name}",
        f"E-mail     : {clean_email} ({verify_label})",
        f"Secteur    : {clean_sector}",
        f"Région     : {clean_region}",
        f"Alertes    : {alerts_label}",
        f"Offre      : {plan_full}",
        f"Méthode    : {method_label}",
        f"Espace     : {clean_slug}",
        f"Date       : {signed_label}",
        "",
        f"Admin Plateforme : {admin_url}",
    ]
    text_body = "\n".join(text_lines)

    esc = lambda v: _html_escape(str(v), quote=True)
    email_html = (
        f'<a href="mailto:{esc(clean_email)}" style="color:#0F172A;text-decoration:underline;">{esc(clean_email)}</a>'
        f' <span style="color:#64748B;font-size:12px;">({esc(verify_label)})</span>'
        if is_valid_email(clean_email)
        else f"{esc(clean_email)}"
    )
    rows: List[tuple[str, str]] = [
        ("Entreprise", f"<strong>{esc(clean_company)}</strong>"),
        ("Contact", esc(clean_name)),
        ("E-mail", email_html),
        ("Secteur", esc(clean_sector)),
        ("Région", esc(clean_region)),
        ("Alertes e-mail", esc(alerts_label)),
        ("Offre", esc(plan_full)),
        ("Méthode", esc(method_label)),
        ("Espace", f'<span style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#334155;">{esc(clean_slug)}</span>'),
    ]
    rows_html = "\n".join(
        f"""<tr>
          <td style="padding:10px 0;border-bottom:1px solid #E2E8F0;color:#64748B;font-size:13px;width:128px;vertical-align:top;">{esc(label)}</td>
          <td style="padding:10px 0;border-bottom:1px solid #E2E8F0;color:#0F172A;font-size:14px;line-height:1.4;vertical-align:top;">{val_html}</td>
        </tr>"""
        for label, val_html in rows
    )
    footer_note = (
        f"Notification interne automatique envoyée à {esc(clean_recipient)}."
        if clean_recipient
        else "Notification interne automatique Mostachar."
    )

    html_body = f"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#F1F5F9;margin:0;padding:24px 12px;color:#0F172A;">
  <div style="max-width:540px;margin:0 auto;background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0;">
    <div style="background:#0F172A;color:#FFFFFF;padding:18px 24px;">
      <div style="font-size:11px;font-weight:700;letter-spacing:0.08em;color:#34D399;text-transform:uppercase;">Mostachar · Nouvelle inscription</div>
      <h1 style="margin:6px 0 4px 0;font-size:20px;font-weight:700;line-height:1.3;">{esc(clean_company)}</h1>
      <div style="font-size:12px;color:#94A3B8;">{esc(clean_plan)} · {esc(signed_label)}</div>
    </div>
    <div style="padding:14px 24px 22px 24px;">
      <table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;">
        {rows_html}
      </table>
      <div style="margin-top:20px;">
        <a href="{esc(admin_url)}" style="background:#10B981;color:#052E16;text-decoration:none;font-weight:700;font-size:13px;padding:11px 18px;border-radius:8px;display:inline-block;">Voir dans Admin Plateforme →</a>
      </div>
    </div>
    <div style="background:#F8FAFC;border-top:1px solid #E2E8F0;padding:12px 24px;font-size:11px;color:#64748B;">
      {footer_note}
    </div>
  </div>
</body>
</html>"""

    return subject, text_body, html_body
