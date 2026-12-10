import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session
from src.models.notification import EntityWatch, Notification, NotificationPreference, NotificationRule


def _mock_session_with_scalars(scalar_items=None, scalar_one=None, scalar_count=0):
    session = AsyncMock()
    session.add = MagicMock()
    res = MagicMock()
    scalars = MagicMock()
    scalars.all.return_value = scalar_items or []
    scalars.first.return_value = (scalar_items or [None])[0]
    res.scalars.return_value = scalars
    res.scalar_one_or_none.return_value = scalar_one
    res.scalar.return_value = scalar_count
    session.execute.return_value = res
    return session


def test_notifications_inbox_list_and_unread_count():
    n1 = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P0",
        category="dossier_outcome",
        event_type="DOSSIER_AWARDED_COMPETITOR",
        dedupe_key="d1",
        grouped_count=1,
        portal_id=101,
        source_type="ao",
        title="Attribué à OMNIDATA — 184 500 MAD TTC",
        body="Votre offre : 195 000 MAD",
        payload={"winner_name": "OMNIDATA", "awarded_amount_ttc": 184500.0},
        action_url="/radar?competitor=OMNIDATA",
        is_read=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    pref = NotificationPreference(user_email="analyst@bergag.ma")

    res_list = MagicMock()
    sc = MagicMock()
    sc.all.return_value = [n1]
    res_list.scalars.return_value = sc

    res_cnt1 = MagicMock()
    res_cnt1.scalar.return_value = 3
    res_cnt2 = MagicMock()
    res_cnt2.scalar.return_value = 1
    res_pref = MagicMock()
    res_pref.scalar_one_or_none.return_value = pref

    res_user = MagicMock()
    res_user.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res_user, res_list, res_cnt1, res_cnt2, res_pref]
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        resp = client.get("/api/notifications?tab=dossiers", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["unread_count"] == 3
        assert data["p0_unread_count"] == 1
        assert len(data["items"]) == 1
        assert data["items"][0]["event_type"] == "DOSSIER_AWARDED_COMPETITOR"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_create_rule_enforces_sector_rbac_and_allows_self_service():
    mock_session = _mock_session_with_scalars()
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        bm_tok = create_session_token("info@basculemondial.com", "analyst")

        # Forbidden to subscribe to an unauthorized sector
        deny = client.post(
            "/api/notifications/rules",
            json={
                "name": "Sneaky IT",
                "tier": "core",
                "profile_ids": ["software_data"],
                "source_types": ["bdc"],
                "min_score_bdc": 75,
                "min_score_ao": 65,
            },
            headers={"Authorization": f"Bearer {bm_tok}"},
        )
        assert deny.status_code == 403

        # Allowed on own sector (self-service, no admin needed!)
        ok = client.post(
            "/api/notifications/rules",
            json={
                "name": "Pesage Sniper",
                "tier": "core",
                "profile_ids": ["bascule_mondial"],
                "source_types": ["bdc", "ao"],
                "min_score_bdc": 70,
                "min_score_ao": 60,
                "include_keywords": ["pont-bascule"],
            },
            headers={"Authorization": f"Bearer {bm_tok}"},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["success"] is True
        assert body["rule"]["profile_ids"] == ["bascule_mondial"]
        assert body["rule"]["min_score_ao"] == 60.0
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_rule_preview_and_watch_toggle():
    mock_session = _mock_session_with_scalars(scalar_one=None)
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        with patch(
            "src.api.routes.notifications.preview_rule_matches",
            AsyncMock(return_value={"days": 7, "matched_count": 4, "bdc_count": 3, "ao_count": 1, "sample_items": []}),
        ):
            prev = client.post(
                "/api/notifications/rules/preview?days=7",
                json={"name": "Test", "profile_ids": ["it_hardware"], "source_types": ["bdc", "ao"]},
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert prev.status_code == 200
            assert prev.json()["matched_count"] == 4

        tog = client.post(
            "/api/notifications/watches/toggle",
            json={"entity_type": "buyer", "entity_key": "onee-branche-eau", "entity_label": "ONEE Branche Eau"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert tog.status_code == 200
        assert tog.json()["following"] is True
        assert tog.json()["watch"]["entity_type"] == "buyer"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_home_page_includes_notification_bell_without_p0_strip():
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "notifications_center.js" in resp.text
    assert "$store.notifications.togglePopover()" in resp.text
    assert "bergag-bell-badge" in resp.text
    assert "sm:w-[500px] md:w-[560px]" in resp.text
    assert "latestP0" not in resp.text
    assert "Centre d'alertes" in resp.text


def test_profile_page_exposes_tous_secteurs_uncheck_controls():
    client = TestClient(app)
    resp = client.get("/profil")
    assert resp.status_code == 200
    assert "🌐 Tous secteurs" in resp.text
    assert "Tout décocher" in resp.text
    assert "toggleRuleArray('profile_ids', '*')" in resp.text


def test_clear_all_notifications_archives_and_advances_cursor():
    pref = NotificationPreference(user_email="analyst@bergag.ma", last_seen_at=None)
    mock_session = _mock_session_with_scalars(scalar_one=pref)
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        resp = client.post("/api/notifications/clear-all", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert pref.last_seen_at is not None
    finally:
        app.dependency_overrides.pop(get_db_session, None)

