from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.api.auth import build_user_verification_fields, verify_password
from src.services.email_otp_service import EmailOtpService
from src.services.google_auth_service import (
    GoogleIdentity,
    create_google_onboarding_token,
    verify_google_id_token,
    verify_google_onboarding_token,
)


@pytest.mark.asyncio
async def test_email_otp_issue_verify_cooldown_and_max_attempts():
    svc = EmailOtpService()
    # Force pure in-memory offline mode for deterministic unit test
    svc._redis_failed_at = 9e18

    email = "test.entreprise@example.ma"
    issued = await svc.issue_code(email, purpose="verify_email", client_ip="127.0.0.1")
    assert issued.ok is True
    assert issued.code is not None and len(issued.code) == 6 and issued.code.isdigit()

    # Immediate resend must hit 60s cooldown
    again = await svc.issue_code(email, purpose="verify_email", client_ip="127.0.0.1")
    assert again.ok is False
    assert again.error_code == "COOLDOWN"

    # Wrong code decrements attempts
    wrong = await svc.verify_code(email, "000000" if issued.code != "000000" else "111111", purpose="verify_email")
    assert wrong.ok is False
    assert wrong.error_code == "INVALID_CODE"
    assert wrong.attempts_remaining == 4

    # Correct code succeeds and consumes OTP (single-use)
    ok_res = await svc.verify_code(email, issued.code, purpose="verify_email")
    assert ok_res.ok is True

    replay = await svc.verify_code(email, issued.code, purpose="verify_email")
    assert replay.ok is False
    assert replay.error_code == "EXPIRED_OR_MISSING"


@pytest.mark.asyncio
async def test_email_otp_invalidates_after_5_wrong_attempts():
    svc = EmailOtpService()
    svc._redis_failed_at = 9e18

    email = "lockout@example.ma"
    issued = await svc.issue_code(email, purpose="login_otp", client_ip="10.0.0.1")
    assert issued.ok and issued.code
    bad = "999999" if issued.code != "999999" else "888888"

    for idx in range(4):
        r = await svc.verify_code(email, bad, purpose="login_otp")
        assert r.ok is False
        assert r.error_code == "INVALID_CODE"

    fifth = await svc.verify_code(email, bad, purpose="login_otp")
    assert fifth.ok is False
    assert fifth.error_code == "TOO_MANY_ATTEMPTS"

    # Even the real code is now rejected
    after = await svc.verify_code(email, issued.code, purpose="login_otp")
    assert after.ok is False
    assert after.error_code == "EXPIRED_OR_MISSING"


def test_12h_deferred_verification_fields_and_oauth_sentinel():
    now = datetime.now(timezone.utc)

    # Active within 12h grace window
    u_grace = SimpleNamespace(
        email_verified=False,
        verification_deadline_at=now + timedelta(hours=11),
        auth_provider="password",
        google_sub=None,
    )
    f_grace = build_user_verification_fields(u_grace)
    assert f_grace["email_verified"] is False
    assert f_grace["verification_locked"] is False
    assert f_grace["verification_seconds_remaining"] > 36000

    # Expired past 12h -> soft-locked
    u_expired = SimpleNamespace(
        email_verified=False,
        verification_deadline_at=now - timedelta(minutes=5),
        auth_provider="password",
        google_sub=None,
    )
    f_expired = build_user_verification_fields(u_expired)
    assert f_expired["email_verified"] is False
    assert f_expired["verification_locked"] is True
    assert f_expired["verification_seconds_remaining"] == 0

    # Verified Google user -> never locked
    u_google = SimpleNamespace(
        email_verified=True,
        verification_deadline_at=None,
        auth_provider="google",
        google_sub="google-sub-123",
    )
    f_google = build_user_verification_fields(u_google)
    assert f_google["email_verified"] is True
    assert f_google["verification_locked"] is False
    assert f_google["google_linked"] is True

    # OAuth sentinel hash must never match any password
    assert verify_password("anything", "!oauth-google!:abcdef123456") is False


def test_google_onboarding_token_roundtrip_and_tamper():
    ident = GoogleIdentity(sub="10987654321", email="ceo@atlas.ma", email_verified=True, full_name="Youssef Atlas")
    tok = create_google_onboarding_token(ident)
    parsed = verify_google_onboarding_token(tok)
    assert parsed is not None
    assert parsed.sub == ident.sub
    assert parsed.email == ident.email
    assert parsed.full_name == ident.full_name

    # Tampered token must fail
    assert verify_google_onboarding_token(tok + "x") is None


@pytest.mark.asyncio
async def test_verify_google_id_token_validates_audience_and_email(monkeypatch):
    from src.config.settings import settings

    monkeypatch.setattr(settings, "google_oauth_client_id", "test-client-id.apps.googleusercontent.com")

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.content = b"{}"

        def json(self):
            return self._payload

    future_exp = str(int(datetime.now(timezone.utc).timestamp()) + 3600)
    good_payload = {
        "aud": "test-client-id.apps.googleusercontent.com",
        "iss": "https://accounts.google.com",
        "sub": "sub-999",
        "email": "founder@maroc.ma",
        "email_verified": "true",
        "name": "Founder Maroc",
        "exp": future_exp,
    }

    with patch("src.services.google_auth_service.httpx.AsyncClient.get", new=AsyncMock(return_value=_FakeResp(200, good_payload))):
        ident = await verify_google_id_token("aaa.bbb.ccc")
        assert ident.email == "founder@maroc.ma"
        assert ident.sub == "sub-999"

    bad_aud = {**good_payload, "aud": "wrong-client.apps.googleusercontent.com"}
    with patch("src.services.google_auth_service.httpx.AsyncClient.get", new=AsyncMock(return_value=_FakeResp(200, bad_aud))):
        with pytest.raises(ValueError, match="non autorisé"):
            await verify_google_id_token("aaa.bbb.ccc")


def test_migration_060_and_ui_wiring_invariants():
    mig = Path("alembic/versions/060_user_auth_google_otp.py").read_text(encoding="utf-8")
    assert 'revision = "060_user_auth_google_otp"' in mig
    assert 'down_revision = "059_workspace_activity"' in mig
    assert len("060_user_auth_google_otp") <= 32
    assert "UPDATE users SET email_verified = true" in mig

    base_html = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    index_html = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    assert "partials/_email_verification_bar.html" in base_html
    assert "partials/_email_verification_bar.html" in index_html

    for page in ("login.html", "signup.html", "quick_access.html"):
        txt = Path(f"src/api/templates/pages/{page}").read_text(encoding="utf-8")
        assert "google_auth.js" in txt
