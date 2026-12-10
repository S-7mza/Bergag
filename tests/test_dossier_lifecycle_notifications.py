import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.engine.notification_watcher import (
    check_deadline_countdowns,
    is_our_company_winner,
    watch_tracked_dossiers,
)
from src.models.notification import EntityWatch, Notification, NotificationPreference
from src.models.tender import Buyer, Tender, TenderChangeLog


def _list_res(items):
    res = MagicMock()
    scalars = MagicMock()
    scalars.all.return_value = items
    scalars.first.return_value = items[0] if items else None
    res.scalars.return_value = scalars
    return res


def _scalar_res(val):
    res = MagicMock()
    res.scalar_one_or_none.return_value = val
    return res


def test_is_our_company_winner_fuzzy():
    assert is_our_company_winner("STE BERGAG SOLUTIONS SARL", "Bergag Solutions") is True
    assert is_our_company_winner("OMNIDATA MAROC SA", "Bergag Solutions") is False
    assert is_our_company_winner("LES BASCULES MONDIAL", "Ste Les Bascules Mondial SARL") is True


@pytest.mark.asyncio
async def test_watch_tracked_dossiers_emits_competitor_award_with_price_delta():
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    buyer = Buyer(id=uuid.uuid4(), slug="chu-rabat", official_name="CHU Ibn Sina Rabat", buyer_type="etablissement")
    tender = Tender(
        portal_id=77001,
        source_type="ao",
        reference="AO-45/2026",
        compound_natural_key="chu-rabat:ao-45-2026:2026",
        buyer_id=buyer.id,
        title="Acquisition serveurs et baie de stockage",
        main_category="Fournitures",
        published_at=now - timedelta(days=20),
        deadline_at=now - timedelta(days=5),
        status="attribue",
    )
    tender.buyer = buyer

    pref = NotificationPreference(
        user_email="presales@bergag.ma",
        timezone="Africa/Casablanca",
        quiet_hours_enabled=False,
        email_instant_enabled=True,
        pwa_push_enabled=True,
    )

    emitted_calls = []

    async def _fake_emit(session, **kwargs):
        emitted_calls.append(kwargs)
        return Notification(
            id=uuid.uuid4(),
            user_email=kwargs["user_email"],
            priority=kwargs["priority"],
            category=kwargs["category"],
            event_type=kwargs["event_type"],
            dedupe_key=kwargs["dedupe_key"],
            title=kwargs["title"],
            body=kwargs["body"],
            payload=kwargs.get("payload") or {},
        )

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [
        _list_res([]),      # DBUser
        _list_res([pref]),  # NotificationPreference
        _list_res([]),      # EntityWatch(tender)
        _scalar_res(tender),
        _list_res([]),      # TenderChangeLog
    ]

    with patch("src.engine.notification_watcher.SYSTEM_USERS", {}), \
         patch("src.engine.notification_watcher.pipeline_manager.get_pipeline_items", AsyncMock(return_value=[
             {"portal_id": 77001, "action": "bidded", "bid_amount_mad": 210000.0, "source_type": "ao"}
         ])), \
         patch("src.engine.notification_watcher.DossierFollowupService.resolve_dossier_outcome", AsyncMock(return_value={
             "status": "attribue",
             "winner_name": "DISWAY MAROC SA",
             "awarded_amount_ttc": 195000.0,
             "bid_delta_mad": 15000.0,
             "devis_count": 5,
             "awarded_at": "09/12/2026",
         })), \
         patch("src.engine.notification_watcher.NotificationEngine.emit_notification", side_effect=_fake_emit):
        res = await watch_tracked_dossiers(mock_session, now_utc=now, our_company_name="Bergag Tech SARL")

    assert res["dossiers_checked"] == 1
    assert res["notifications_emitted"] == 1
    ev = emitted_calls[0]
    assert ev["priority"] == "P0"
    assert ev["event_type"] == "DOSSIER_AWARDED_COMPETITOR"
    assert "DISWAY MAROC SA" in ev["title"]
    assert "195 000 MAD TTC" in ev["title"]
    assert ev["payload"]["bid_delta_mad"] == 15000.0
    assert ev["payload"]["bid_delta_pct"] == 7.7
    assert "competitor=DISWAY%20MAROC%20SA" in ev["action_url"]


@pytest.mark.asyncio
async def test_watch_tracked_dossiers_emits_replaced_and_amended():
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    buyer = Buyer(id=uuid.uuid4(), slug="onee", official_name="ONEE Branche Eau", buyer_type="etablissement")
    tender = Tender(
        portal_id=77002,
        source_type="bdc",
        reference="18/2026",
        compound_natural_key="onee:18-2026:2026",
        buyer_id=buyer.id,
        title="Matériel réseau Cisco",
        main_category="Fournitures",
        published_at=now - timedelta(days=5),
        deadline_at=now + timedelta(days=4),
        status="annule",
    )
    tender.buyer = buyer

    chg = TenderChangeLog(
        id=uuid.uuid4(),
        portal_id=77002,
        field_name="deadline_at",
        old_value="12/12/2026 10:00",
        new_value="19/12/2026 10:00",
        detected_at=now - timedelta(hours=2),
    )

    pref = NotificationPreference(user_email="presales@bergag.ma")
    emitted_calls = []

    async def _fake_emit(session, **kwargs):
        emitted_calls.append(kwargs)
        return MagicMock()

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [
        _list_res([]),       # DBUser
        _list_res([pref]),   # NotificationPreference
        _list_res([]),       # EntityWatch(tender)
        _scalar_res(tender),
        _list_res([chg]),    # TenderChangeLog
    ]

    with patch("src.engine.notification_watcher.SYSTEM_USERS", {}), \
         patch("src.engine.notification_watcher.pipeline_manager.get_pipeline_items", AsyncMock(return_value=[
             {"portal_id": 77002, "action": "shortlisted", "source_type": "bdc"}
         ])), \
         patch("src.engine.notification_watcher.DossierFollowupService.resolve_dossier_outcome", AsyncMock(return_value={
             "status": "replaced",
             "cancellation_mode": "annule_et_remplace",
             "cancellation_source_ref": "25/2026",
             "cancellation_reason": "Annule et remplace Avis 18/2026",
             "superseded_by_portal_id": 77999,
         })), \
         patch("src.engine.notification_watcher.NotificationEngine.emit_notification", side_effect=_fake_emit):
        res = await watch_tracked_dossiers(mock_session, now_utc=now)

    assert res["notifications_emitted"] == 2
    ev_types = {c["event_type"] for c in emitted_calls}
    assert ev_types == {"DOSSIER_REPLACED", "DOSSIER_AMENDED"}
    rep = next(c for c in emitted_calls if c["event_type"] == "DOSSIER_REPLACED")
    assert rep["action_url"] == "/?tender=77999"


@pytest.mark.asyncio
async def test_check_deadline_countdowns_emits_h6_and_j3():
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    buyer = Buyer(id=uuid.uuid4(), slug="mef", official_name="Ministère des Finances", buyer_type="ministere")
    t_bdc = Tender(
        portal_id=88101,
        source_type="bdc",
        reference="09/2026",
        compound_natural_key="mef:09-2026:2026",
        buyer_id=buyer.id,
        title="Licences cybersécurité",
        main_category="Services",
        published_at=now - timedelta(days=4),
        deadline_at=now + timedelta(hours=4),
        status="active",
    )
    t_bdc.buyer = buyer
    t_ao = Tender(
        portal_id=88102,
        source_type="ao",
        reference="AO-90/2026",
        compound_natural_key="mef:ao-90-2026:2026",
        buyer_id=buyer.id,
        title="Plateforme BI & Data Warehouse",
        main_category="Services",
        published_at=now - timedelta(days=15),
        deadline_at=now + timedelta(hours=60),
        status="active",
    )
    t_ao.buyer = buyer

    pref = NotificationPreference(user_email="presales@bergag.ma")
    emitted_calls = []

    async def _fake_emit(session, **kwargs):
        emitted_calls.append(kwargs)
        return MagicMock()

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [
        _list_res([]),              # DBUser
        _list_res([pref]),          # NotificationPreference
        _list_res([t_bdc, t_ao]),   # Active pre-bid tenders
    ]

    with patch("src.engine.notification_watcher.SYSTEM_USERS", {}), \
         patch("src.engine.notification_watcher.pipeline_manager.get_pipeline_items", AsyncMock(return_value=[
             {"portal_id": 88101, "action": "in_preparation"},
             {"portal_id": 88102, "action": "shortlisted"},
         ])), \
         patch("src.engine.notification_watcher.NotificationEngine.emit_notification", side_effect=_fake_emit):
        res = await check_deadline_countdowns(mock_session, now_utc=now)

    assert res["checked"] == 2
    assert res["emitted"] == 2
    milestones = {c["payload"]["milestone"] for c in emitted_calls}
    assert milestones == {"h6", "j3"}
