"""Tests for public landing page and frictionless 3-step self-serve workspace subscription."""

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth import SYSTEM_USERS, invalidate_auth_user_cache
from src.api.main import app
from src.api.routes import auth as auth_routes
from src.database.session import get_db_session
from src.models.base import Base
from src.models.notification import NotificationPreference
from src.models.profile import CompanyProfile, ProfileAlertSubscription
from src.models.tenant import Tenant
from src.models.user import User as DBUser


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


class _SyncToAsyncSession:
    def __init__(self, sync_session):
        self._s = sync_session

    def add(self, obj):
        self._s.add(obj)

    async def execute(self, stmt, params=None):
        return self._s.execute(stmt, params or {})

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    async def refresh(self, obj):
        self._s.refresh(obj)


@pytest.fixture
def sqlite_db(monkeypatch):
    from src.alerts import email_dispatcher as email_disp

    sent_calls = []

    def _fake_send(
        self,
        subject,
        text_body,
        html_body,
        recipient_override=None,
        from_name="Mostachar Alertes Marchés",
        reply_to_override=None,
    ):
        sent_calls.append(
            {
                "subject": subject,
                "text_body": text_body,
                "html_body": html_body,
                "recipient": recipient_override,
                "from_name": from_name,
                "reply_to": reply_to_override,
            }
        )
        return True, "mocked", None

    recorded_logs = []

    async def _fake_record(**kwargs):
        recorded_logs.append(kwargs)
        return kwargs

    monkeypatch.setattr(email_disp.EmailDispatcher, "_send_sync_with_status", _fake_send)
    monkeypatch.setattr(email_disp.email_history_manager, "record", _fake_record)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sync_sess = SessionLocal()
    sync_sess.info["sent_calls"] = sent_calls
    sync_sess.info["recorded_logs"] = recorded_logs

    async def _override_db():
        yield _SyncToAsyncSession(sync_sess)

    app.dependency_overrides[get_db_session] = _override_db
    auth_routes._REGISTER_ATTEMPTS.clear()
    try:
        yield sync_sess
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        auth_routes._REGISTER_ATTEMPTS.clear()
        invalidate_auth_user_cache()
        sync_sess.close()
        engine.dispose()


def test_signup_options_public_and_excludes_private_profiles():
    client = TestClient(app)
    res = client.get("/api/auth/signup-options")
    assert res.status_code == 200
    data = res.json()
    assert isinstance(data["sectors"], list) and len(data["sectors"]) >= 5
    slugs = {s["id"] for s in data["sectors"]}
    assert "bascule_mondial" not in slugs
    assert "btp_construction" in slugs
    assert "Tout le Maroc" in data["regions"]


def test_landing_pages_render_3step_subscription_without_breaking_dashboard():
    client = TestClient(app)
    home = client.get("/")
    assert home.status_code == 200
    assert "Se connecter" in home.text
    assert "/decouvrir" in home.text
    assert "/inscription" in home.text
    assert "dashboardApp()" not in home.text

    app_page = client.get("/app")
    assert app_page.status_code == 200
    assert "dashboardApp()" in app_page.text

    signup_page = client.get("/inscription")
    assert signup_page.status_code == 200
    assert "landingSignupWidget" in signup_page.text
    assert "Lancer mon espace Mostachar" in signup_page.text

    welcome_page = client.get("/bienvenue")
    assert welcome_page.status_code == 200
    assert "landingSignupWidget" in welcome_page.text

    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "username_or_email" in login_page.text
    assert 'href="/inscription"' in login_page.text


def test_self_serve_register_creates_isolated_tenant_and_auto_logs_in(sqlite_db):
    client = TestClient(app)
    payload = {
        "email": "founder@atlas-btp.ma",
        "password": "StrongPassword2026!",
        "company_name": "Atlas BTP Maroc",
        "sector_slug": "btp_construction",
        "region": "Casablanca-Settat",
        "alerts_enabled": True,
        "website": "",
    }
    res = client.post("/api/auth/register", json=payload)
    assert res.status_code == 201, res.text
    body = res.json()

    assert body["token"]
    assert body["user"]["email"] == "founder@atlas-btp.ma"
    assert body["user"]["role"] == "admin"
    assert body["user"]["is_platform_admin"] is False
    assert body["user"]["default_profile"] == "btp_construction"
    assert body["tenant"]["company_name"] == "Atlas BTP Maroc"
    assert body["tenant"]["plan"] == "launch_free"
    assert body["tenant"]["plan_status"] == "launch_free"
    assert body["tenant"]["entitlements"]["effective_plan"] == "pro_pme"
    assert body["tenant"]["entitlements"]["is_launch_free"] is True
    assert "bergag_session" in res.cookies

    # Verify DB records exist and match tenant isolation
    db_user = sqlite_db.execute(select(DBUser).where(DBUser.email == "founder@atlas-btp.ma")).scalar_one()
    db_tenant = sqlite_db.execute(select(Tenant).where(Tenant.id == db_user.tenant_id)).scalar_one()
    db_prof = sqlite_db.execute(select(CompanyProfile).where(CompanyProfile.tenant_id == db_tenant.id)).scalar_one()
    db_pref = sqlite_db.execute(select(NotificationPreference).where(NotificationPreference.tenant_id == db_tenant.id)).scalar_one()
    db_sub = sqlite_db.execute(select(ProfileAlertSubscription).where(ProfileAlertSubscription.tenant_id == db_tenant.id)).scalar_one()

    assert db_prof.profile_slug == "btp_construction"
    assert db_pref.digest_enabled is True
    assert db_sub.profile_id == "btp_construction"
    assert db_sub.is_active is True

    # Auto-logged-in session works immediately on /api/auth/me
    me_res = client.get("/api/auth/me")
    assert me_res.status_code == 200
    assert me_res.json()["tenant_id"] == str(db_tenant.id)

    # Login with registered credentials also succeeds
    login_res = client.post(
        "/api/auth/login",
        json={"username_or_email": "founder@atlas-btp.ma", "password": "StrongPassword2026!"},
    )
    assert login_res.status_code == 200
    assert login_res.json()["user"]["tenant_id"] == str(db_tenant.id)


def test_self_serve_register_rejects_duplicate_honeypot_weak_password_and_rate_limit(sqlite_db):
    client = TestClient(app)

    # Honeypot triggered
    bot_res = client.post(
        "/api/auth/register",
        json={
            "email": "bot@example.ma",
            "password": "Password2026!",
            "company_name": "Bot Corp",
            "website": "https://spam.example",
        },
    )
    assert bot_res.status_code == 400

    # Weak password
    weak_res = client.post(
        "/api/auth/register",
        json={
            "email": "weak@example.ma",
            "password": "123",
            "company_name": "Weak Corp",
        },
    )
    assert weak_res.status_code == 422

    # Built-in seed email rejected
    seed_email = next(iter(SYSTEM_USERS.keys()))
    dup_seed = client.post(
        "/api/auth/register",
        json={
            "email": seed_email,
            "password": "Password2026!",
            "company_name": "Seed Clone",
        },
    )
    assert dup_seed.status_code == 409

    # First valid registration succeeds
    ok_res = client.post(
        "/api/auth/register",
        json={
            "email": "unique@maroc-it.ma",
            "password": "Password2026!",
            "company_name": "Maroc IT",
        },
    )
    assert ok_res.status_code == 201

    # Duplicate email returns 409
    dup_res = client.post(
        "/api/auth/register",
        json={
            "email": "unique@maroc-it.ma",
            "password": "Password2026!",
            "company_name": "Maroc IT 2",
        },
    )
    assert dup_res.status_code == 409

    # Exceeding MAX_REGISTER_ATTEMPTS triggers 429
    for idx in range(auth_routes.MAX_REGISTER_ATTEMPTS):
        res = client.post(
            "/api/auth/register",
            json={
                "email": f"burst{idx}@maroc-it.ma",
                "password": "Password2026!",
                "company_name": f"Burst {idx}",
            },
        )
        if res.status_code == 429:
            break
    else:
        pytest.fail("Expected 429 rate limit on burst self-serve registrations")


def test_signup_page_does_not_auto_redirect_to_app_and_logout_revokes_cookie(sqlite_db):
    client = TestClient(app)

    # Register and verify cookie-based /me works, then logout revokes cookie
    reg_res = client.post(
        "/api/auth/register",
        json={
            "email": "flow@maroc-it.ma",
            "password": "Password2026!",
            "company_name": "Flow SARL",
            "sector_slug": "special_ai_hybrid",
        },
    )
    assert reg_res.status_code == 201
    assert "bergag_session" in client.cookies

    me_res = client.get("/api/auth/me")
    assert me_res.status_code == 200
    assert me_res.json()["email"] == "flow@maroc-it.ma"

    # /inscription stays accessible even when a session cookie exists (never bounces to /app)
    page_res = client.get("/inscription")
    assert page_res.status_code == 200
    assert "window.location.replace('/app')" not in page_res.text
    assert "landingSignupWidget" in page_res.text

    # Logout clears the session cookie cleanly
    out_res = client.post("/api/auth/logout")
    assert out_res.status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_feed_js_calls_server_logout_and_resumes_cookie_session():
    client = TestClient(app)
    feed_res = client.get("/static/js/pages/feed.js")
    assert feed_res.status_code == 200
    js_body = feed_res.text
    assert "/api/auth/logout" in js_body
    assert "_tryResumeCookieSession" in js_body


def test_render_new_subscription_notice_escapes_and_formats():
    from datetime import datetime, timezone
    from src.alerts.email_dispatcher import render_new_subscription_notice

    subject, text_body, html_body = render_new_subscription_notice(
        company_name="Atlas <script>alert(1)</script>\r\nSARL",
        full_name="Karim & Co",
        subscriber_email="karim@atlas-btp.ma",
        sector_name="Solutions Numériques & IA (Profil Hybride Maître)",
        sector_slug="special_ai_hybrid",
        region="Casablanca-Settat",
        alerts_enabled=True,
        auth_provider="password",
        email_verified=False,
        plan_label="Accès Lancement (Pro PME)",
        trial_ends_at=datetime(2027, 2, 1, 12, 0, tzinfo=timezone.utc),
        tenant_slug="atlas-sarl",
        signed_up_at=datetime(2027, 1, 2, 17, 0, tzinfo=timezone.utc),
        recipient_email="mostacharmp@gmail.com",
        app_url="https://mostachar.ma",
    )

    assert "\r" not in subject and "\n" not in subject
    assert "(Profil Hybride Maître)" not in subject
    assert "Solutions Numériques & IA" in subject
    assert "<script>" not in html_body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_body
    assert "mailto:karim@atlas-btp.ma" in html_body
    assert "en attente OTP" in text_body
    assert "01/02/2027" in text_body
    assert "https://mostachar.ma/admin/platform" in html_body
    assert "mostacharmp@gmail.com" in html_body


def test_self_serve_register_sends_subscription_notice_to_default_recipient(sqlite_db, monkeypatch):
    from src.config.settings import settings

    monkeypatch.setattr(settings, "subscription_notice_email", "mostacharmp@gmail.com")
    client = TestClient(app)
    res = client.post(
        "/api/auth/register",
        json={
            "email": "notice@atlas-btp.ma",
            "password": "StrongPassword2026!",
            "company_name": "Atlas Notice SARL",
            "full_name": "Nadia Benali",
            "sector_slug": "btp_construction",
            "region": "Rabat-Salé-Kénitra",
            "alerts_enabled": False,
        },
    )
    assert res.status_code == 201, res.text

    sub_calls = [c for c in sqlite_db.info["sent_calls"] if c["from_name"] == "Mostachar Inscriptions"]
    assert len(sub_calls) == 1
    call = sub_calls[0]
    assert call["recipient"] == "mostacharmp@gmail.com"
    assert call["reply_to"] == "notice@atlas-btp.ma"
    assert "Atlas Notice SARL" in call["subject"]
    assert "Nadia Benali" in call["text_body"]
    assert "Désactivées" in call["text_body"]
    assert "Rabat-Salé-Kénitra" in call["html_body"]
    assert "E-mail + mot de passe" in call["text_body"]

    sub_logs = [r for r in sqlite_db.info["recorded_logs"] if r.get("email_type") == "new_subscription"]
    assert len(sub_logs) == 1
    assert sub_logs[0]["recipient"] == "mostacharmp@gmail.com"


def test_google_complete_sends_subscription_notice(sqlite_db, monkeypatch):
    from src.config.settings import settings
    from src.services.google_auth_service import GoogleIdentity, create_google_onboarding_token

    monkeypatch.setattr(settings, "subscription_notice_email", "mostacharmp@gmail.com")
    tok = create_google_onboarding_token(
        GoogleIdentity(
            sub="google-sub-notice-1",
            email="ceo@google-atlas.ma",
            email_verified=True,
            full_name="Youssef Google",
        )
    )
    client = TestClient(app)
    res = client.post(
        "/api/auth/google/complete",
        json={
            "onboarding_token": tok,
            "company_name": "Google Atlas SARL",
            "sector_slug": "btp_construction",
            "region": "Tanger-Tétouan-Al Hoceïma",
            "alerts_enabled": True,
        },
    )
    assert res.status_code == 201, res.text

    sub_calls = [c for c in sqlite_db.info["sent_calls"] if c["from_name"] == "Mostachar Inscriptions"]
    assert len(sub_calls) == 1
    call = sub_calls[0]
    assert call["recipient"] == "mostacharmp@gmail.com"
    assert call["reply_to"] == "ceo@google-atlas.ma"
    assert "Google Atlas SARL" in call["subject"]
    assert "Google" in call["text_body"]
    assert "vérifié" in call["text_body"]


def test_register_succeeds_even_if_subscription_notice_raises(sqlite_db, monkeypatch):
    from src.alerts.email_dispatcher import EmailDispatcher

    async def _boom(self, **kwargs):
        raise RuntimeError("SMTP temporarily down")

    monkeypatch.setattr(EmailDispatcher, "send_new_subscription_notice", _boom)
    client = TestClient(app)
    res = client.post(
        "/api/auth/register",
        json={
            "email": "resilient@atlas-btp.ma",
            "password": "StrongPassword2026!",
            "company_name": "Resilient SARL",
            "sector_slug": "btp_construction",
        },
    )
    assert res.status_code == 201, res.text


@pytest.mark.asyncio
async def test_send_new_subscription_notice_skips_when_empty(monkeypatch):
    from src.alerts.email_dispatcher import EmailDispatcher
    from src.config.settings import settings

    called = False

    def _unexpected_send(*args, **kwargs):
        nonlocal called
        called = True
        return True, "sent", None

    monkeypatch.setattr(settings, "subscription_notice_email", "")
    monkeypatch.setattr(EmailDispatcher, "_send_sync_with_status", _unexpected_send)

    ok = await EmailDispatcher().send_new_subscription_notice(
        company_name="Silent Corp",
        full_name="Test User",
        subscriber_email="test@silent.ma",
        sector_name="BTP",
    )
    assert ok is False
    assert called is False


def test_admin_emails_template_maps_new_subscription_badge():
    from pathlib import Path

    html = Path("src/api/templates/pages/admin/emails.html").read_text(encoding="utf-8")
    assert "new_subscription: 'INSCRIPTION'" in html


def test_signup_options_plain_copy_keywords_and_live_counts(sqlite_db):
    from datetime import datetime, timedelta, timezone
    import uuid
    from src.models.tender import Buyer, Tender

    auth_routes._SIGNUP_SECTOR_COUNTS_CACHE = None
    buyer = Buyer(id=uuid.uuid4(), slug="chu-test", official_name="CHU Test", buyer_type="etablissement_public")
    sqlite_db.add(buyer)
    sqlite_db.flush()
    now_utc = datetime.now(timezone.utc)
    future = now_utc + timedelta(days=10)
    sqlite_db.add_all([
        Tender(
            portal_id=900001, source_type="bdc", reference="1/2027", compound_natural_key="chu-test:1:2027",
            buyer_id=buyer.id, title="Acquisition de caméras IP et NVR de vidéosurveillance", main_category="Fournitures",
            published_at=now_utc, deadline_at=future, status="active",
        ),
        Tender(
            portal_id=900002, source_type="ao", reference="2/2027", compound_natural_key="chu-test:2:2027",
            buyer_id=buyer.id, title="Travaux de rénovation bâtiment administratif et voirie", main_category="Travaux",
            published_at=now_utc, deadline_at=future, status="active",
        ),
    ])
    sqlite_db.commit()

    client = TestClient(app)
    res = client.get("/api/auth/signup-options")
    assert res.status_code == 200
    data = res.json()
    assert data["max_secondary_sectors"] == 2
    by_id = {s["id"]: s for s in data["sectors"]}
    assert "Profil Hybride Maître" not in by_id["special_ai_hybrid"]["name"]
    assert by_id["it_hardware"]["description"]
    assert by_id["cctv_security"]["description"]
    assert len(by_id["cctv_security"]["keywords"]) >= 5
    assert by_id["cctv_security"]["live_counts"]["active_bdc"] >= 1
    assert by_id["btp_construction"]["live_counts"]["active_ao"] >= 1
    auth_routes._SIGNUP_SECTOR_COUNTS_CACHE = None


def test_register_and_google_complete_persist_secondary_sectors(sqlite_db):
    client = TestClient(app)
    res = client.post(
        "/api/auth/register",
        json={
            "email": "multi@atlas-it.ma",
            "password": "StrongPassword2026!",
            "company_name": "Atlas Multi SARL",
            "sector_slug": "it_hardware",
            "secondary_sectors": ["cctv_security", "it_hardware", "bureau_mobilier"],
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["onboarding"]["secondary_sectors"] == ["cctv_security", "bureau_mobilier"]

    tenant = sqlite_db.execute(select(Tenant).where(Tenant.slug == body["tenant"]["slug"])).scalar_one()
    assert tenant.settings["secondary_sectors"] == ["cctv_security", "bureau_mobilier"]
    profs = sqlite_db.execute(select(CompanyProfile).where(CompanyProfile.tenant_id == tenant.id)).scalars().all()
    assert {p.profile_slug for p in profs} == {"it_hardware", "cctv_security", "bureau_mobilier"}
    subs = sqlite_db.execute(select(ProfileAlertSubscription).where(ProfileAlertSubscription.tenant_id == tenant.id)).scalars().all()
    assert {s.profile_id for s in subs} == {"it_hardware", "cctv_security", "bureau_mobilier"}

    sent = sqlite_db.info["sent_calls"]
    assert any("Atlas Multi SARL" in c["subject"] and "Vidéosurveillance" in c["text_body"] and "Fournitures" in c["text_body"] for c in sent)


def test_signup_and_login_templates_wire_smart_sector_picker():
    from pathlib import Path

    login_html = Path("src/api/templates/pages/login.html").read_text(encoding="utf-8")
    signup_html = Path("src/api/templates/pages/signup.html").read_text(encoding="utf-8")
    assert "sector_picker.js?v=" in login_html
    assert "sector_picker.js?v=" in signup_html
    assert '<select x-model="googleSector"' not in login_html
    assert "sectorExplicitlyChosen" in signup_html
    assert "Décrivez votre activité en 1 phrase" in login_html
    assert "Décrivez votre activité en 1 phrase" in signup_html
    assert "toggleSecondarySector" in login_html
    assert "toggleSecondarySector" in signup_html


