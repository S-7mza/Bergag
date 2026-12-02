import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from src.alerts.email_dispatcher import EmailDispatcher
from src.config.settings import settings
from src.db.repositories.tender_repo import TenderRepository
from src.engine.scoring_cascade import CascadeEvaluationResult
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
