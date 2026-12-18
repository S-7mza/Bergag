"""Verification tests for the 3-experience architecture (/, /decouvrir, /app), B2B contact, password reset, onboarding persistence, and sector dictionary quality."""

from importlib.machinery import SourceFileLoader
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth import create_password_reset_token, create_session_token, invalidate_auth_user_cache
from src.api.main import app
from src.api.routes import auth as auth_routes
from src.database.session import get_db_session
from src.models.base import Base
from src.models.tenant import B2BContactRequest
from src.models.user import User as DBUser
from src.profiles.loader import load_all_profiles
from src.profiles.validator import validate_profile_dictionary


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


def test_quick_access_home_excludes_app_and_dev_jargon():
    client = TestClient(app)
    res = client.get("/")
    assert res.status_code == 200
    assert "bergag." in res.text
    assert "Se connecter" in res.text
    assert "Créer un compte gratuitement" in res.text
    assert "/decouvrir" in res.text
    assert "/contact" in res.text
    assert "/mot-de-passe-oublie" in res.text

    # No application DOM or developer terminology leaked on /
    for forbidden in (
        "dashboardApp()",
        "PostgreSQL",
        "Séquence X",
        "Studio Expert",
        "YAML",
        "DCE Inbox",
        "Article 91",
    ):
        assert forbidden not in res.text, f"Unexpected internal marker '{forbidden}' on /"


def test_authenticated_user_opening_home_redirects_to_app(sqlite_db):
    client = TestClient(app)
    token = create_session_token("analyst@bergag.ma", "analyst")
    client.cookies.set("bergag_session", token)
    res = client.get("/", follow_redirects=False)
    assert res.status_code == 302
    assert res.headers["location"] == "/app"


def test_discover_page_jargon_free_with_legal_and_portal_clarity():
    client = TestClient(app)
    res = client.get("/decouvrir")
    assert res.status_code == 200
    assert "Le portail officiel publie les opportunités" in res.text
    assert "Indicateur de suivi du seuil réglementaire" in res.text
    assert "Bergag, une solution NexenFlow" in res.text
    assert "bergag@nexenflow.com" in res.text

    for forbidden in ("PostgreSQL", "Séquence X", "Studio Expert", "Score Cascade", "Competitor Radar", "YAML", "JSON", "DCE Inbox"):
        assert forbidden not in res.text, f"Developer jargon '{forbidden}' leaked on /decouvrir"

    # Alias redirects work cleanly
    for alias in ("/fonctionnalites", "/tarifs", "/secteurs"):
        r = client.get(alias, follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"].startswith("/decouvrir#")


def test_app_route_noindex_and_business_labels():
    client = TestClient(app)
    res = client.get("/app")
    assert res.status_code == 200
    assert res.headers.get("x-robots-tag") == "noindex, nofollow"
    assert "Opportunités" in res.text
    assert "Prix attribués &amp; Concurrence" in res.text
    assert "Paramètres de mon entreprise" in res.text
    assert 'href="/app/aide"' in res.text

    help_res = client.get("/app/aide")
    assert help_res.status_code == 200
    assert help_res.headers.get("x-robots-tag") == "noindex, nofollow"

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /app" in robots.text
    assert "Allow: /decouvrir" in robots.text

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "/decouvrir</loc>" in sitemap.text
    assert "/app</loc>" not in sitemap.text


def test_public_contact_demo_persistence_and_honeypot(sqlite_db):
    client = TestClient(app)
    assert client.get("/contact").status_code == 200
    assert client.get("/conditions").status_code == 200
    assert client.get("/confidentialite").status_code == 200

    bot = client.post(
        "/api/public/contact-demo",
        json={
            "company_name": "Spam Corp",
            "contact_name": "Bot",
            "email": "bot@spam.ma",
            "website": "http://spam.example",
        },
    )
    assert bot.status_code == 400

    res = client.post(
        "/api/public/contact-demo",
        json={
            "company_name": "Atlas Réseaux",
            "contact_name": "Karim Bennani",
            "email": "k.bennani@atlas-reseaux.ma",
            "phone": "+212600000000",
            "preferred_channel": "rencontre",
            "activity_summary": "Veille BDC et AO matériel informatique",
        },
    )
    assert res.status_code == 201
    assert res.json()["reference"].startswith("B2B-")

    saved = sqlite_db.execute(select(B2BContactRequest)).scalar_one()
    assert saved.email == "k.bennani@atlas-reseaux.ma"
    assert saved.preferred_channel == "rencontre"


def test_onboarding_persistence_and_password_reset_flow(sqlite_db):
    client = TestClient(app)
    reg = client.post(
        "/api/auth/register",
        json={
            "email": "user@pme-maroc.ma",
            "password": "OldPassword2026!",
            "company_name": "PME Maroc",
            "sector_slug": "it_hardware",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Dismiss onboarding persistently on user account
    patch_res = client.patch("/api/auth/me/onboarding", headers=headers, json={"dismissed": True})
    assert patch_res.status_code == 200
    assert patch_res.json()["onboarding_dismissed"] is True

    me_res = client.get("/api/auth/me", headers=headers)
    assert me_res.status_code == 200
    assert me_res.json()["onboarding_dismissed"] is True

    # Forgot password dispatches actual reset link via EmailDispatcher and returns anti-enumeration response
    with patch("src.alerts.email_dispatcher.EmailDispatcher.send_password_reset_email", new_callable=AsyncMock, return_value=True) as send_mock:
        fp_res = client.post("/api/auth/forgot-password", json={"email": "user@pme-maroc.ma"})
        assert fp_res.status_code == 200
        send_mock.assert_awaited_once()
        call_kw = send_mock.call_args.kwargs
        assert call_kw["to_email"] == "user@pme-maroc.ma"
        assert "/mot-de-passe-oublie?token=" in call_kw["reset_url"]

    # Reset password via signed token updates password and bumps token_version
    db_user = sqlite_db.execute(select(DBUser).where(DBUser.email == "user@pme-maroc.ma")).scalar_one()
    reset_tok = create_password_reset_token(db_user.email, token_version=db_user.token_version)
    rst_res = client.post(
        "/api/auth/reset-password",
        json={"token": reset_tok, "new_password": "NewStrongPassword2026!"},
    )
    assert rst_res.status_code == 200

    # Reusing the same reset token fails
    reuse_res = client.post(
        "/api/auth/reset-password",
        json={"token": reset_tok, "new_password": "AnotherPassword2026!"},
    )
    assert reuse_res.status_code == 400

    # Login succeeds with the new password
    login_res = client.post(
        "/api/auth/login",
        json={"username_or_email": "user@pme-maroc.ma", "password": "NewStrongPassword2026!"},
    )
    assert login_res.status_code == 200


def test_all_sector_dictionaries_pass_quality_validation():
    profiles = load_all_profiles(include_inactive=True)
    assert len(profiles) >= 10
    for prof in profiles:
        issues = validate_profile_dictionary(prof.model_dump())
        assert issues == [], f"Profile {prof.profile_id} has dictionary issues: {issues}"

    # Verify validator catches bad tokens while keeping legitimate technical acronyms
    bad = validate_profile_dictionary({
        "catalog": [
            {
                "id": "test-item",
                "synonyms_fr": ["a", "12345", "achat"],
                "technical_keywords": ["NAS", "SSD", "2U", "PC"],
            }
        ]
    })
    assert len(bad) == 3

    good = validate_profile_dictionary({
        "catalog": [
            {
                "id": "servers",
                "synonyms_fr": ["serveurs informatiques", "serveur rack"],
                "technical_keywords": ["NAS", "SSD", "2U", "RJ45", "Xeon", "RAID"],
            }
        ]
    })
    assert good == []


def test_migration_028_adds_contact_and_onboarding_columns():
    fake_op = MagicMock()
    fake_bind = MagicMock()
    fake_op.get_bind.return_value = fake_bind
    fake_inspector = MagicMock()
    fake_inspector.get_table_names.return_value = ["users"]
    fake_inspector.get_columns.return_value = [{"name": "id"}, {"name": "email"}]

    with patch.dict(sys.modules, {"alembic": SimpleNamespace(op=fake_op)}):
        with patch("sqlalchemy.inspect", return_value=fake_inspector):
            mod_028 = SourceFileLoader(
                "m028", "alembic/versions/028_public_contact_and_onboarding.py"
            ).load_module()
            assert len(mod_028.revision) <= 32
            mod_028.upgrade()

    assert fake_op.add_column.call_count == 2
    assert fake_op.create_table.call_count == 1


@pytest.mark.asyncio
async def test_password_reset_email_dispatcher_smtp_and_token_redaction():
    """Verifies send_password_reset_email + send_plain_email dispatch over SMTP and redact tokens in history."""
    from src.alerts.email_dispatcher import EmailDispatcher, email_history_manager, send_plain_email

    sent_messages = []

    class _FakeSMTP:
        def __init__(self, host, port, timeout=15):
            self.host = host
            self.port = port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, password):
            self.logged_in = (user, password)

        def send_message(self, msg):
            sent_messages.append(msg)

    dispatcher = EmailDispatcher()
    dispatcher.user = "savflowops@gmail.com"
    dispatcher.password = "app-pass-test"
    secret_url = "https://bergag.nexenflow.com/mot-de-passe-oublie?token=abc.secret.xyz"

    with patch("src.alerts.email_dispatcher.smtplib.SMTP", _FakeSMTP), \
         patch.object(email_history_manager, "record", new_callable=AsyncMock) as rec_mock:
        ok = await dispatcher.send_password_reset_email(
            to_email="user@pme-maroc.ma",
            full_name="Hamza Test",
            reset_url=secret_url,
        )
        assert ok is True
        assert len(sent_messages) == 1
        msg = sent_messages[0]
        assert "Bergag Sécurité <savflowops@gmail.com>" == msg["From"]
        assert msg["To"] == "user@pme-maroc.ma"
        rec_mock.assert_awaited_once()
        logged_kw = rec_mock.call_args.kwargs
        assert logged_kw["email_type"] == "password_reset"
        assert logged_kw["status"] == "sent"
        assert "abc.secret.xyz" not in logged_kw["text_content"]
        assert "abc.secret.xyz" not in logged_kw["html_content"]
        assert "token=<REDACTED>" in logged_kw["text_content"]

    with patch("src.alerts.email_dispatcher.EmailDispatcher._send_sync_with_status", return_value=(True, "sent", None)) as sync_mock:
        assert send_plain_email("dest@example.ma", "Sujet Test", "Corps test") is True
        sync_mock.assert_called_once()


def test_forgot_password_rate_limit_message(sqlite_db):
    from src.api.routes import auth as auth_routes

    client = TestClient(app)
    auth_routes._REGISTER_ATTEMPTS.clear()
    with patch("src.alerts.email_dispatcher.EmailDispatcher.send_password_reset_email", new_callable=AsyncMock, return_value=True):
        for _ in range(auth_routes.MAX_REGISTER_ATTEMPTS):
            r = client.post("/api/auth/forgot-password", json={"email": "nobody@example.ma"})
            assert r.status_code == 200
        blocked = client.post("/api/auth/forgot-password", json={"email": "nobody@example.ma"})
        assert blocked.status_code == 429
        assert "réinitialisation" in blocked.json()["detail"].lower()
    auth_routes._REGISTER_ATTEMPTS.clear()


def test_public_showcase_selects_high_score_offer_by_sector(sqlite_db):
    """Verifies /api/auth/public-showcase returns 1 random high-scoring offer with partial Client/Competitors teaser & zero raw IDs."""
    from datetime import datetime, timedelta, timezone
    from src.models.tender import Award, Buyer, Tender

    client = TestClient(app)
    now = datetime.now(timezone.utc)

    # Empty DB returns a clean static sector fallback without failing or leaking internal IDs
    empty_res = client.get("/api/auth/public-showcase?sector=cctv_security")
    assert empty_res.status_code == 200
    empty_data = empty_res.json()
    assert empty_data["sector"]["id"] == "cctv_security"
    assert "portal_id" not in empty_data["offer"]
    assert "pool_size" not in empty_data
    assert empty_data["offer"]["requires_auth_for_full_report"] is True
    assert len(empty_data["offer"]["line_items_preview"]) >= 2
    assert len(empty_data["offer"]["client_report"]["points"]) >= 2
    assert len(empty_data["offer"]["competitors_report"]["points"]) >= 2

    # Seed open active tenders and awards in different sectors
    buyer = Buyer(
        id=uuid.uuid4(),
        slug="ville-rabat-test",
        official_name="Commune de Rabat",
        buyer_type="commune",
        region="Rabat-Salé-Kénitra",
        city="Rabat",
    )
    sqlite_db.add(buyer)
    sqlite_db.flush()

    t_cctv = Tender(
        portal_id=990001,
        source_type="bdc",
        reference="10/2026/CR",
        compound_natural_key="ville-rabat-test:10/2026/CR:2026",
        buyer_id=buyer.id,
        title="Fourniture et installation de caméras de surveillance IP et enregistreur NVR",
        main_category="Fournitures",
        execution_location="Rabat",
        normalized_region="Rabat-Salé-Kénitra",
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=6),
        status="active",
        line_item_count=3,
    )
    t_soft = Tender(
        portal_id=990002,
        source_type="ao",
        reference="22/2026/CR",
        compound_natural_key="ville-rabat-test:22/2026/CR:2026",
        buyer_id=buyer.id,
        title="Développement d'une application web et tableau de bord analytique Cloud",
        main_category="Services",
        execution_location="Rabat",
        normalized_region="Rabat-Salé-Kénitra",
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=10),
        status="active",
        line_item_count=2,
    )
    aw_cctv = Award(
        compound_ref_key="ville-rabat-test:05/2026/CR:2026",
        reference="05/2026/CR",
        buyer_name_raw="Commune de Rabat",
        title_raw="Installation de caméras de surveillance",
        winner_name="VISION SECURE MAROC",
        winner_key="vision secure maroc",
        amount_ttc=120000,
        devis_received_count=9,
        status="Attribué",
        published_at=now - timedelta(days=20),
        sector_slug="cctv_security",
    )
    sqlite_db.add_all([t_cctv, t_soft, aw_cctv])
    sqlite_db.commit()

    # Protected similar-awards endpoint rejects unauthenticated requests
    unauth_sim = client.get("/api/tenders/990001/similar-awards")
    assert unauth_sim.status_code == 401

    res_cctv = client.get("/api/auth/public-showcase?sector=cctv_security")
    assert res_cctv.status_code == 200
    data_cctv = res_cctv.json()
    assert data_cctv["sector"]["id"] == "cctv_security"
    assert "caméras de surveillance" in data_cctv["offer"]["title"].lower()
    assert data_cctv["offer"]["source_type"] == "bdc"
    assert data_cctv["offer"]["match_score"] >= 40
    assert "portal_id" not in data_cctv["offer"]
    assert "reference" not in data_cctv["offer"]
    assert "VISION SECURE MAROC" not in str(data_cctv)
    assert "VI**** SE****" in str(data_cctv["offer"]["competitors_report"])

    res_soft = client.get("/api/auth/public-showcase?sector=software_data")
    assert res_soft.status_code == 200
    data_soft = res_soft.json()
    assert data_soft["sector"]["id"] == "software_data"
    assert "application web" in data_soft["offer"]["title"].lower()
    assert data_soft["offer"]["source_type"] == "ao"
    assert data_soft["offer"]["match_score"] >= 40

    # Homepage renders sector listbox + animated showcase cleanly, with auth-first ordering on mobile
    home_res = client.get("/")
    assert home_res.status_code == 200
    assert "Secteur d’activité" in home_res.text
    assert "Rapport Client" in home_res.text
    assert "Rapport Concurrents" in home_res.text
    assert "Trouver" in home_res.text and "Analyser" in home_res.text and "Préparer" in home_res.text
    assert "qa-col-auth order-1 lg:order-2" in home_res.text
    assert "qa-col-showcase order-2 lg:order-1" in home_res.text
    assert 'href="#qa-discover"' in home_res.text
    assert "openOfferDetail()" in home_res.text
    assert "01 · Détail de la consultation" in home_res.text
    assert "02 · Analyse Client (Aperçu)" in home_res.text


def test_app_mobile_home_filter_sheet_spacing_and_shadow():
    """Verify mobile home moved quick-filter buttons into Trier & Filtrer sheet, tightened top gap, and uses light bottom shadow."""
    from pathlib import Path

    html = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    css = Path("src/api/static/css/app.css").read_text(encoding="utf-8")
    js = Path("src/api/static/js/pages/feed.js").read_text(encoding="utf-8")

    # Tightened mobile gap between attached sector bar and BDC/AO switcher + light bottom shadow class
    assert 'class="flex-1 max-w-7xl mx-auto px-3.5 sm:px-6 lg:px-8 pt-2 pb-24 md:py-6 w-full"' in html
    assert 'class="flex flex-wrap items-center justify-between gap-3 !mt-0"' in html
    assert "bergag-hero-switcher" in html
    assert ".bergag-hero-switcher" in css and "html.light .bergag-hero-switcher" in css

    # Inline mobile search rail stays uncluttered (quick filters removed from inline feed row)
    inline_start = html.index("Native Mobile Search & Swipeable Quick-Filter Chip Rail")
    inline_end = html.index("<!-- Mobile Active Filter Chips", inline_start)
    inline_block = html[inline_start:inline_end]
    for moved_label in ("Toutes ", "⭐ Top", "👍 Confirmées", "Actives", "🆕 24h", "🔥 &lt;48h"):
        assert moved_label not in inline_block

    # Quick-filter buttons live at the top of the "Trier & Filtrer" bottom sheet, right before "Trier par"
    sheet_start = html.index('x-show="mobileFilterSheetOpen"')
    trier_idx = html.index("Trier par", sheet_start)
    top_sheet_block = html[sheet_start:trier_idx]
    for moved_label in ("Toutes", "⭐ Top", "👍 Confirmées", "Actives", "🆕 24h", "🔥 &lt;48h"):
        assert moved_label in top_sheet_block

    # Filter badge / chips support publishedWithin=24h and urgency=1d,2d
    assert "'1d,2d':" in js
    assert "key: 'publishedWithin'" in js

    # Prix & Marché (/radar) BDC/AO mobile switcher matches Offers page small bottom shadow and current app.css
    radar_html = Path("src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    base_html = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert 'aria-label="Type de marché"' in radar_html
    assert "bergag-hero-switcher" in radar_html
    assert "app.css?v=20261217b" in base_html

    # Desktop toolbar keeps only Row 1 visible by default; Row 2 quick pills/selects live inside showAdvancedFilters after Échéances
    desk_start = html.index("Clean Progressive-Disclosure Filter Bar (Desktop)")
    adv_start = html.index('x-show="showAdvancedFilters"', desk_start)
    chips_start = html.index("<!-- Active Filter Chips Bar -->", adv_start)
    desk_top_row = html[desk_start:adv_start]
    adv_drawer = html[adv_start:chips_start]
    for marker in ("⭐ Recommandées", "👍 Confirmées", "🆕 Nouvelles :", "📝 Notes IA : Toutes", "🛡️ Intégrité : Tous"):
        assert marker not in desk_top_row
        assert marker in adv_drawer
    assert adv_drawer.index("Échéances :") < adv_drawer.index("⭐ Recommandées")
    assert adv_drawer.index("Région / Territoire") < adv_drawer.index("Échéances :")
