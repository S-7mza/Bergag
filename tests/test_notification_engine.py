import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.notification_engine import NotificationEngine, is_within_quiet_hours
from src.models.notification import Notification, NotificationDelivery, NotificationPreference


def _scalar_res(val):
    res = MagicMock()
    res.scalar_one_or_none.return_value = val
    return res


def test_quiet_hours_overnight_casablanca():
    pref = NotificationPreference(
        user_email="sales@bergag.ma",
        timezone="Africa/Casablanca",
        quiet_hours_enabled=True,
        quiet_start="20:00",
        quiet_end="07:30",
        p0_bypass_quiet_hours=True,
    )
    # Morocco is UTC+1 during standard/DST check: 21:00 UTC -> 22:00 Casablanca (quiet)
    night_utc = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)
    day_utc = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    assert is_within_quiet_hours(pref, now_utc=night_utc) is True
    assert is_within_quiet_hours(pref, now_utc=day_utc) is False


@pytest.mark.asyncio
async def test_emit_notification_dedupe_and_p0_bypasses_quiet_hours():
    pref = NotificationPreference(
        user_email="sales@bergag.ma",
        timezone="Africa/Casablanca",
        quiet_hours_enabled=True,
        quiet_start="20:00",
        quiet_end="07:30",
        p0_bypass_quiet_hours=True,
        email_instant_enabled=True,
        pwa_push_enabled=True,
    )
    night_utc = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)

    added_objs = []
    mock_session = AsyncMock()
    mock_session.add = MagicMock(side_effect=lambda obj: added_objs.append(obj))
    mock_session.execute.side_effect = [
        _scalar_res(None),  # dedupe check
        _scalar_res(pref),  # preference check
    ]

    notif = await NotificationEngine.emit_notification(
        mock_session,
        user_email="sales@bergag.ma",
        priority="P0",
        category="dossier_outcome",
        event_type="DOSSIER_CANCELLED",
        dedupe_key="dossier_cancelled:99001:dedicated_notice",
        title="Dossier annulé #99001",
        body="Avis d'annulation DA12/2026 détecté.",
        portal_id=None,
        channels=["in_app", "email_instant", "pwa_push"],
        now_utc=night_utc,
    )

    assert notif is not None
    deliveries = [o for o in added_objs if isinstance(o, NotificationDelivery)]
    statuses = {d.channel: d.status for d in deliveries}
    assert statuses["in_app"] == "sent"
    assert statuses["email_instant"] == "pending"  # P0 bypassed quiet hours!
    assert "pwa_push" not in statuses  # skipped until VAPID_PUBLIC_KEY is configured


@pytest.mark.asyncio
async def test_emit_notification_rolls_up_unread_p2_matches():
    now = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
    existing_rollup = Notification(
        id=uuid.uuid4(),
        user_email="sales@bergag.ma",
        priority="P2",
        category="new_match",
        event_type="NEW_MATCH_SNIPER",
        dedupe_key="match:it_hardware:1001",
        group_key="new_match:it_hardware:2026-12-10-14",
        grouped_count=1,
        portal_id=1001,
        source_type="bdc",
        sector="it_hardware",
        title="BDC #1001 — Serveurs",
        body="Score 78%",
        payload={"tender_title": "Serveurs", "score": 78.0, "sector_label": "Matériel IT"},
        action_url="/?tender=1001",
        is_read=False,
    )

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute.side_effect = [
        _scalar_res(None),             # dedupe check for 1002
        _scalar_res(None),             # muted check for 1002
        _scalar_res(existing_rollup),  # existing unread rollup target
    ]

    updated = await NotificationEngine.emit_notification(
        mock_session,
        user_email="sales@bergag.ma",
        priority="P2",
        category="new_match",
        event_type="NEW_MATCH_SNIPER",
        dedupe_key="match:it_hardware:1002",
        group_key="new_match:it_hardware:2026-12-10-14",
        title="BDC #1002 — Switchs",
        body="Score 76%",
        portal_id=1002,
        source_type="bdc",
        sector="it_hardware",
        payload={"tender_title": "Switchs", "score": 76.0, "sector_label": "Matériel IT"},
        action_url="/?tender=1002",
        now_utc=now,
    )

    assert updated is existing_rollup
    assert updated.grouped_count == 2
    assert updated.event_type == "NEW_MATCH_ROLLUP"
    assert updated.action_url == "/notifications?tab=matches&sector=it_hardware"
    assert len(updated.payload["items"]) == 2
    assert "match:it_hardware:1002" in updated.payload["dedupe_keys"]
    mock_session.add.assert_not_called()


@pytest.mark.asyncio
async def test_emit_notification_does_not_duplicate_existing_rollup_item():
    now = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    existing_rollup = Notification(
        id=uuid.uuid4(),
        user_email="sales@bergag.ma",
        priority="P2",
        category="new_match",
        event_type="NEW_MATCH_ROLLUP",
        dedupe_key="new_match:1001:it_hardware",
        group_key="new_match:it_hardware:2026-12-11-14",
        grouped_count=6,
        portal_id=1001,
        source_type="bdc",
        sector="it_hardware",
        title="6 nouvelles offres · Matériel IT",
        body="Serveurs · Switchs (+4 autres)",
        payload={
            "sector_label": "Matériel IT",
            "items": [
                {"portal_id": 1001, "title": "Serveurs", "published_at": "10/12/2026 09:15"},
                {"portal_id": 1002, "title": "Switchs"},
                {"portal_id": 1002, "title": "Switchs"},
                {"portal_id": 1002, "title": "Switchs"},
            ],
        },
        action_url="/notifications?tab=matches&sector=it_hardware",
        is_read=False,
    )

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [
        _scalar_res(None),             # dedupe check for 1002
        _scalar_res(None),             # muted check for 1002
        _scalar_res(existing_rollup),  # existing unread rollup target
    ]

    updated = await NotificationEngine.emit_notification(
        mock_session,
        user_email="sales@bergag.ma",
        priority="P2",
        category="new_match",
        event_type="NEW_MATCH_ROLLUP",
        dedupe_key="new_match:1002:special_ai_hybrid",
        group_key="new_match:it_hardware:2026-12-11-14",
        title="Switchs",
        body="Score 76%",
        portal_id=1002,
        source_type="bdc",
        sector="it_hardware",
        payload={"tender_title": "Switchs", "score": 76.0, "sector_label": "Matériel IT"},
        action_url="/avis/1002",
        now_utc=now,
    )

    assert updated is existing_rollup
    assert updated.grouped_count == 2
    assert [i["portal_id"] for i in updated.payload["items"]] == [1001, 1002]
    assert updated.payload["items"][0]["published_at"] == "10/12/2026 09:15"
    keys, pids = NotificationEngine.extract_notified_keys_and_pids([updated])
    assert "new_match:1001:it_hardware" in keys
    assert pids == {1001, 1002}
