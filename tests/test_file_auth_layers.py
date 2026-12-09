import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.auth import create_file_access_token, create_session_token
from src.api.main import app


def test_me_reconciles_missing_session_cookie_from_bearer():
    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    with patch("src.config.settings.settings.allow_anonymous_dev_admin", False):
        resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    cookie_val = (resp.cookies.get("bergag_session") or "").strip('"')
    assert cookie_val == token


def test_file_token_scoped_and_html_redirect_vs_api_401():
    client = TestClient(app, follow_redirects=False)
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    zip_path = cache_dir / "tender_425550.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Numérisation_20261209 (3).pdf", b"%PDF-1.4 sample")

    try:
        file_tok = create_file_access_token("admin@bergag.ma", "admin", portal_id=425550, ttl_seconds=120)
        with patch("src.config.settings.settings.allow_anonymous_dev_admin", False):
            # 1. Valid scoped ?ft= succeeds without Bearer or cookie
            ok_resp = client.get(
                f"/api/tenders/425550/attachment/file?path=Num%C3%A9risation_20261209%20%283%29.pdf&inline=true&ft={file_tok}"
            )
            assert ok_resp.status_code == 200
            assert ok_resp.headers["content-type"] == "application/pdf"
            assert b"%PDF-1.4 sample" in ok_resp.content

            # 2. ?ft= issued for 425550 cannot be replayed against another portal_id
            bad_pid = client.get(
                f"/api/tenders/999999/attachment/file?path=test.pdf&ft={file_tok}",
                headers={"Accept": "application/json"},
            )
            assert bad_pid.status_code == 401

            # 3. ?ft= cannot impersonate a full session token on /api/auth/me
            me_rejected = client.get("/api/auth/me", headers={"Authorization": f"Bearer {file_tok}"})
            assert me_rejected.status_code == 401

            # 4. Browser navigation (Accept: text/html) without auth redirects to /login?next=...
            html_redir = client.get(
                "/api/tenders/425550/attachment/file?path=test.pdf&inline=true",
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
            assert html_redir.status_code == 302
            assert "/login?next=" in html_redir.headers["location"]

            # 5. API/XHR request without auth returns clean 401 JSON
            api_401 = client.get(
                "/api/tenders/425550/attachment/file?path=test.pdf&inline=true",
                headers={"Accept": "application/json"},
            )
            assert api_401.status_code == 401
    finally:
        if zip_path.exists():
            zip_path.unlink()
