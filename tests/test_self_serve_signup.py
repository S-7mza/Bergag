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
def sqlite_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sync_sess = SessionLocal()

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

