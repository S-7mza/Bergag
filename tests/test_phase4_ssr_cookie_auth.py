from unittest.mock import AsyncMock, MagicMock
from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session


def test_httponly_cookie_auth_and_ssr_hydration():
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = None
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        login_res = client.post(
            "/api/auth/login",
            json={"username_or_email": "analyst", "password": "Analyst2026!"},
        )
        assert login_res.status_code == 200
        assert "bergag_session" in login_res.cookies
        set_cookie = login_res.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie

        # Call /api/auth/me using ONLY the HttpOnly cookie (no Authorization header)
        me_res = client.get("/api/auth/me")
        assert me_res.status_code == 200
        assert me_res.json()["email"] == "analyst@bergag.ma"

        # Verify Bascule Mondial scoped cookie hydrates default_profile on first byte
        bm_token = create_session_token("info@basculemondial.com", "analyst")
        client.cookies.set("bergag_session", bm_token)
        ssr_res = client.get("/profil")
        assert ssr_res.status_code == 200
        assert "window.__BERGAG_SSR_USER__" in ssr_res.text
        assert "bascule_mondial" in ssr_res.text

        # Logout clears cookie
        out_res = client.post("/api/auth/logout")
        assert out_res.status_code == 200
    finally:
        app.dependency_overrides.pop(get_db_session, None)
