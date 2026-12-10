import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.models.notification import Notification, NotificationDelivery, NotificationPreference
from src.services.alert_service import dispatch_pending_notification_deliveries


@pytest.mark.asyncio
async def test_dispatch_pending_notification_deliveries_sends_email_and_webhook():
    notif = Notification(
        id=uuid.uuid4(),
        user_email="presales@bergag.ma",
        priority="P0",
        category="dossier_outcome",
        event_type="DOSSIER_AWARDED_COMPETITOR",
        dedupe_key="aw:101",
        portal_id=101,
        source_type="ao",
        title="Attribué à OMNIDATA — 184 500 MAD TTC",
        body="Votre offre : 195 000 MAD",
        payload={
            "winner_name": "OMNIDATA",
            "awarded_amount_ttc": 184500.0,
            "our_bid_mad": 195000.0,
            "bid_delta_mad": 10500.0,
            "bid_delta_pct": 5.7,
        },
        action_url="/radar?competitor=OMNIDATA",
    )
    d_email = NotificationDelivery(id=uuid.uuid4(), notification_id=notif.id, channel="email_instant", status="pending")
    d_hook = NotificationDelivery(id=uuid.uuid4(), notification_id=notif.id, channel="webhook", status="pending")
    pref = NotificationPreference(user_email="presales@bergag.ma", webhook_url="https://hooks.example.test/bergag")

    res_rows = MagicMock()
    res_rows.all.return_value = [(d_email, notif), (d_hook, notif)]
    res_pref = MagicMock()
    res_pref.scalar_one_or_none.return_value = pref

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res_rows, res_pref]

    with patch("src.alerts.email_dispatcher.EmailDispatcher.send_notification_alert", AsyncMock(return_value=True)) as mock_em, \
         patch("src.alerts.webhook_dispatcher.WebhookDispatcher.send_lifecycle_notification", AsyncMock(return_value=True)) as mock_hk:
        summary = await dispatch_pending_notification_deliveries(mock_session)

    assert summary == {"processed": 2, "sent": 2, "failed": 0}
    assert d_email.status == "sent"
    assert d_hook.status == "sent"
    mock_em.assert_awaited_once()
    mock_hk.assert_awaited_once()


def test_notifications_page_renders_html():
    client = TestClient(app)
    resp = client.get("/notifications")
    assert resp.status_code == 200
    assert "Centre de Notifications Avant-Vente" in resp.text
