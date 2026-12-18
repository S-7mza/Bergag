import copy
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from src.api.auth import (
    ROLE_PERMISSIONS,
    SYSTEM_USERS,
    _AUTH_USER_CACHE,
    _LOGIN_FAILURES,
    _USER_PROFILE_RBAC,
    create_session_token,
    hash_password,
    invalidate_auth_user_cache,
)
from src.api.main import app


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _restore_in_memory_auth_state():
    orig_rbac = copy.deepcopy(_USER_PROFILE_RBAC)
    orig_users = copy.deepcopy(SYSTEM_USERS)
    _LOGIN_FAILURES.clear()
    _AUTH_USER_CACHE.clear()
    try:
        yield
    finally:
        SYSTEM_USERS.clear()
        SYSTEM_USERS.update(orig_users)
        _USER_PROFILE_RBAC.clear()
        _USER_PROFILE_RBAC.update(orig_rbac)
        _LOGIN_FAILURES.clear()
        _AUTH_USER_CACHE.clear()


def test_login_page_uses_text_input_for_username_or_email(client):
    res = client.get("/connexion")
    assert res.status_code == 200
    assert 'id="login-email" type="text"' in res.text
    assert 'type="email"' not in res.text
    assert "Nom d'utilisateur ou E-mail" in res.text


def test_login_accepts_username_with_or_without_leading_at(client):
    res1 = client.post("/api/auth/login", json={"username_or_email": "hamza", "password": "AdminBergag2026!"})
    assert res1.status_code == 200
    u1 = res1.json()["user"]
    assert u1["email"] == "admin@bergag.ma"
    assert u1["username"] == "hamza"
    assert u1["needs_notification_email"] is False
    assert u1["notification_email"] == "admin@bergag.ma"

    res2 = client.post("/api/auth/login", json={"username_or_email": "@hamza", "password": "AdminBergag2026!"})
    assert res2.status_code == 200
    assert res2.json()["user"]["email"] == "admin@bergag.ma"

    # Legacy `{ email: ... }` payload also works for username
    res3 = client.post("/api/auth/login", json={"email": "analyst", "password": "Analyst2026!"})
    assert res3.status_code == 200
    assert res3.json()["user"]["email"] == "analyst@bergag.ma"


def test_username_without_at_triggers_needs_notification_email_and_saves_via_params_api(client):
    SYSTEM_USERS["cactus"] = {
        "id": f"usr-{uuid.uuid4().hex[:8]}",
        "email": "cactus",
        "username": "cactus",
        "password_hash": hash_password("CactusPass2026!"),
        "bcrypt_hash": hash_password("CactusPass2026!"),
        "full_name": "Cactus Informatique",
        "role": "admin",
        "title": "Administrateur Entreprise",
        "avatar_color": "emerald",
        "permissions": ROLE_PERMISSIONS["admin"],
        "is_active": True,
        "is_platform_admin": False,
    }
    invalidate_auth_user_cache("cactus")

    login_res = client.post("/api/auth/login", json={"username_or_email": "cactus", "password": "CactusPass2026!"})
    assert login_res.status_code == 200
    body = login_res.json()
    assert body["user"]["email"] == "cactus"
    assert body["user"]["username"] == "cactus"
    assert body["user"]["notification_email"] is None
    assert body["user"]["needs_notification_email"] is True

    token = body["token"]
    # Authenticated SSR pages render the params prompt markup for missing notification email
    prof_res = client.get("/profil", headers={"Authorization": f"Bearer {token}"})
    assert prof_res.status_code == 200
    assert 'id="notif-email"' in prof_res.text
    assert 'id="prefs-notif-email"' in prof_res.text

    with patch("src.api.auth._save_rbac_profiles"):
        bad_res = client.patch(
            "/api/auth/me/notification-email",
            json={"notification_email": "sans_arobase"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert bad_res.status_code == 422

        save_res = client.patch(
            "/api/auth/me/notification-email",
            json={"notification_email": "contact@cactus.ma"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert save_res.status_code == 200
        saved = save_res.json()
        assert saved["notification_email"] == "contact@cactus.ma"
        assert saved["needs_notification_email"] is False
        assert saved["user"]["notification_email"] == "contact@cactus.ma"
        assert saved["user"]["needs_notification_email"] is False

        me_res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me_res.status_code == 200
        me_data = me_res.json()
        assert me_data["notification_email"] == "contact@cactus.ma"
        assert me_data["needs_notification_email"] is False


@pytest.mark.asyncio
async def test_alert_service_skips_missing_email_and_uses_saved_notification_email():
    from types import SimpleNamespace
    from src.services.alert_service import dispatch_pending_notification_deliveries
    from src.api.auth import set_user_notification_email

    deliv = SimpleNamespace(
        id=uuid.uuid4(),
        channel="email_instant",
        status="pending",
        sent_at=None,
        error_message=None,
    )
    notif = SimpleNamespace(
        id=uuid.uuid4(),
        user_email="cactus",
        tenant_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        priority="P1",
        category="new_match",
        event_type="NEW_TENDER_MATCH",
        portal_id=12345,
        source_type="bdc",
        title="Test Offer",
        body="Body",
        payload={},
        action_url="/avis/12345",
    )

    class _MockResult:
        def __init__(self, rows=None, scalar=None):
            self._rows = rows or []
            self._scalar = scalar

        def all(self):
            return self._rows

        def scalar_one_or_none(self):
            return self._scalar

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(
        side_effect=[
            _MockResult(rows=[(deliv, notif)]),
            _MockResult(scalar=None),
            _MockResult(scalar=None),
        ]
    )

    with patch("src.services.alert_service.EmailDispatcher") as mock_disp_cls:
        mock_disp = mock_disp_cls.return_value
        mock_disp.send_notification_alert = AsyncMock(return_value=True)

        # Case 1: username-only without configured notification_email -> skips SMTP cleanly
        res1 = await dispatch_pending_notification_deliveries(mock_session)
        assert res1["processed"] == 1
        assert deliv.status == "skipped_no_email"
        mock_disp.send_notification_alert.assert_not_awaited()

        # Case 2: configured notification_email -> delivers to that email
        deliv.status = "pending"
        deliv.error_message = None
        with patch("src.api.auth._save_rbac_profiles"):
            set_user_notification_email("cactus", "alertes@cactus.ma")
        mock_session.execute = AsyncMock(
            side_effect=[
                _MockResult(rows=[(deliv, notif)]),
                _MockResult(scalar=None),
            ]
        )
        res2 = await dispatch_pending_notification_deliveries(mock_session)
        assert res2["sent"] == 1
        assert deliv.status == "sent"
        mock_disp.send_notification_alert.assert_awaited_once()
        assert mock_disp.send_notification_alert.call_args.args[1] == "alertes@cactus.ma"
