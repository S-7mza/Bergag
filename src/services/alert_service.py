import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.alerts.email_dispatcher import EmailDispatcher
from src.alerts.webhook_dispatcher import WebhookDispatcher
from src.config.settings import settings
from src.db.repositories.tender_repo import TenderRepository
from src.engine.scoring_cascade import CascadeEvaluationResult
from src.models.notification import Notification, NotificationDelivery, NotificationPreference
from src.profiles.schema import CompanyProfileSchema

logger = logging.getLogger(__name__)


class AlertRoutingService:
    """Routes procurement alerts strictly to each sector profile's subscribed recipients."""

    def __init__(self, dispatcher: Optional[EmailDispatcher] = None):
        self.dispatcher = dispatcher or EmailDispatcher()

    async def resolve_recipients(
        self,
        session: Optional[AsyncSession],
        profile_id: str,
        *,
        instant_only: bool = False,
        digest_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Resolves active subscribed recipients for a profile from PostgreSQL.
        Falls back to profile.contact_email (or settings.alert_recipient_email) if none stored.
        """
        if session is not None:
            try:
                subs = await TenderRepository.get_active_subscriptions_for_profile(
                    session,
                    profile_id,
                    digest_only=digest_only,
                    instant_only=instant_only,
                )
                if subs:
                    return [
                        {
                            "email": s.user_email,
                            "min_score": float(s.min_score),
                            "webhook_url": s.webhook_url,
                        }
                        for s in subs
                    ]
            except Exception as e:
                logger.debug(f"Subscription DB lookup fallback for {profile_id}: {e}")

        fallback = (self.dispatcher.recipient or settings.alert_recipient_email or "").strip()
        return [{"email": fallback, "min_score": settings.alert_min_score, "webhook_url": settings.webhook_url}] if fallback else []

    async def dispatch_profile_decision_card(
        self,
        session: Optional[AsyncSession],
        tender_data: Dict[str, Any],
        result: CascadeEvaluationResult,
        profile: CompanyProfileSchema,
    ) -> int:
        recipients = await self.resolve_recipients(session, profile.profile_id, instant_only=True)
        if not recipients and getattr(profile, "contact_email", None):
            recipients = [{"email": profile.contact_email, "min_score": settings.alert_min_score}]
        sent = 0
        for rec in recipients:
            if result.overall_score >= float(rec.get("min_score", 70.0)):
                ok = await self.dispatcher.send_decision_card(
                    tender_data,
                    result,
                    profile,
                    recipient_override=rec["email"],
                )
                if ok:
                    sent += 1
        return sent


async def dispatch_pending_notification_deliveries(
    session: AsyncSession,
    *,
    limit: int = 50,
    tenant_id: Optional[object] = None,
) -> Dict[str, int]:
    """Flushes pending `email_instant` and `webhook` notification deliveries."""
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.models.tenant import DEFAULT_TENANT_ID

    stmt = (
        select(NotificationDelivery, Notification)
        .join(Notification, NotificationDelivery.notification_id == Notification.id)
        .where(
            NotificationDelivery.status == "pending",
            NotificationDelivery.channel.in_(["email_instant", "webhook"]),
        )
    )
    if tenant_id is not None:
        stmt = stmt.where(Notification.tenant_id == parse_tenant_uuid(tenant_id))
    stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    if not rows:
        return {"processed": 0, "sent": 0, "failed": 0}

    email_disp = EmailDispatcher()
    hook_disp = WebhookDispatcher()
    pref_cache: Dict[tuple[str, str], Optional[NotificationPreference]] = {}

    sent_cnt = 0
    failed_cnt = 0
    now = datetime.now(timezone.utc)

    for deliv, notif in rows:
        u_email = notif.user_email.strip().lower()
        t_tid = parse_tenant_uuid(getattr(notif, "tenant_id", None), default=DEFAULT_TENANT_ID)
        cache_key = (str(t_tid), u_email)
        if cache_key not in pref_cache:
            pref_cache[cache_key] = (
                await session.execute(
                    select(NotificationPreference).where(
                        NotificationPreference.tenant_id == t_tid,
                        NotificationPreference.user_email == u_email,
                    )
                )
            ).scalar_one_or_none()
        pref = pref_cache[cache_key]

        notif_dict = {
            "id": str(notif.id),
            "tenant_id": str(t_tid),
            "priority": notif.priority,
            "category": notif.category,
            "event_type": notif.event_type,
            "portal_id": notif.portal_id,
            "source_type": notif.source_type,
            "title": notif.title,
            "body": notif.body,
            "payload": notif.payload or {},
            "action_url": notif.action_url,
        }

        try:
            ok = False
            with use_tenant_context(t_tid):
                if deliv.channel == "email_instant":
                    from src.api.auth import (
                        build_user_notification_fields,
                        is_valid_email_address,
                        sync_user_notification_email_from_tenant,
                    )

                    explicit_notif = None
                    if not is_valid_email_address(u_email):
                        explicit_notif = await sync_user_notification_email_from_tenant(session, t_tid, u_email)
                    target_email = build_user_notification_fields(u_email, explicit_notif).get("notification_email")
                    if not is_valid_email_address(target_email):
                        deliv.status = "skipped_no_email"
                        deliv.error_message = "E-mail de notification non renseigné"
                        continue
                    ok = await email_disp.send_notification_alert(notif_dict, target_email)
                elif deliv.channel == "webhook":
                    target_hook = pref.webhook_url if pref else None
                    if target_hook:
                        ok = await hook_disp.send_lifecycle_notification(target_hook, notif_dict)
                    else:
                        deliv.status = "skipped_no_webhook"
                        continue

            if ok:
                deliv.status = "sent"
                deliv.sent_at = now
                sent_cnt += 1
            else:
                deliv.status = "failed"
                deliv.error_message = "Delivery returned False"
                failed_cnt += 1
        except Exception as exc:
            deliv.status = "failed"
            deliv.error_message = str(exc)[:300]
            failed_cnt += 1

    await session.commit()
    return {"processed": len(rows), "sent": sent_cnt, "failed": failed_cnt}
