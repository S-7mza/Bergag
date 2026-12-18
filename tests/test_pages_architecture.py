from fastapi.testclient import TestClient
from src.api.main import app


client = TestClient(app)


def test_all_feature_pages_render():
    pages = [
        ("/login", "Bergag Intelligence"),
        ("/profil", "Mon Profil"),
        ("/pipeline", "Suivi de Dossiers"),
        ("/radar", "Prix attribués &amp; Concurrence"),
        ("/tuner", "Réglage de votre activité"),
        ("/chiffrage", "Simulateur de Prix"),
        ("/admin/ingestion", "Couverture Zéro-Perte"),
        ("/admin/profils", "Profils Métier Déclaratifs"),
        ("/admin/equipe", "Gestion d'Équipe"),
        ("/admin/crawler", "Centre d'Opérations Scraping"),
        ("/admin/emails", "Historique des E-mails Envoyés"),
        ("/admin/profil-entreprise", "Profil Entreprise Réel"),
        ("/", "Bergag"),
    ]
    for route, expected_text in pages:
        res = client.get(route)
        assert res.status_code == 200, f"Expected 200 for {route}, got {res.status_code}"
        assert expected_text in res.text, f"Missing '{expected_text}' on {route}"


def test_avis_detail_page_renders_with_og_tags():
    res = client.get("/avis/409807")
    assert res.status_code == 200
    assert "Dossier #409807" in res.text
    assert 'property="og:title"' in res.text
    assert "/static/js/pages/avis_detail.js" in res.text
    assert "/static/js/components/radar_dossiers.js" in res.text
    assert "runFullOfferAnalysis()" in res.text
    assert "Contrôle Limites" in res.text
    assert "Synthèse Moteur IA" in res.text
    assert "Cadre Art. 91, Fenêtre &amp; Intégrité Acheteur" not in res.text
    assert "Garantie exigée" in res.text
    assert "Note de Décision &amp; Points de Vigilance" not in res.text
    assert "Pas pour moi" not in res.text
    assert "formatUrgencyLabel(tender.deadline_at)" in res.text


def test_ao_detail_page_renders():
    res = client.get("/ao/10001065517")
    assert res.status_code == 200
    assert "Appel d'Offres #10001065517" in res.text
    assert "/static/js/pages/ao_detail.js" in res.text
    assert "/static/js/components/radar_dossiers.js" in res.text
    assert "runFullOfferAnalysis()" in res.text
    assert "Contrôle Limites" in res.text
    assert "Synthèse Moteur IA" in res.text
    assert "Clauses Administratives, Ouverture &amp; Qualifications" in res.text
    assert "Note de Décision &amp; Clauses Éliminatoires" not in res.text
    assert "Pas pour moi" not in res.text
    assert "Annexe E" not in res.text

    from src.api.auth import User, get_current_user

    assert client.get("/api/tenders/999999/attachment/ocr-status").status_code == 401
    app.dependency_overrides[get_current_user] = lambda: User(
        id="1",
        email="admin@bergag.local",
        full_name="Admin",
        role="admin",
        title="Admin",
        avatar_color="#10b981",
        permissions=["*"],
        default_profile="special_ai_hybrid",
        allowed_profiles=["*"],
    )
    try:
        ocr_res = client.get("/api/tenders/999999/attachment/ocr-status")
        assert ocr_res.status_code == 200
        assert ocr_res.json()["status"] == "no_archive"
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_dossier_preparer_endpoint_loads_bdc_with_cached_zip(tmp_path, monkeypatch):
    import zipfile
    from datetime import datetime, timezone
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session
    import src.api.routes.preparation as prep_mod

    att_dir = tmp_path / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(att_dir / "tender_419715.zip", "w") as zf:
        zf.writestr("AVIS_64_2026.txt", "WordPress et cPanel 6 vcores 16 GB RAM")

    monkeypatch.setattr(prep_mod, "ATTACHMENTS_CACHE_DIR", att_dir)
    monkeypatch.setattr(prep_mod, "load_prep_fallback", lambda _pid: None)
    monkeypatch.setattr(prep_mod, "save_prep_fallback", lambda _pid, _st: None)

    fake_tender = SimpleNamespace(
        portal_id=419715,
        source_type="bdc",
        reference="64/2026/ENAAGADIR",
        title="Achat WordPress et cPanel",
        buyer=SimpleNamespace(official_name="ENAA AGADIR"),
        execution_location="Agadir",
        deadline_at=datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc),
        portal_url="https://marchespublics.gov.ma",
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation="Logiciel WordPress & cPanel",
                technical_specs="6 vcores 16 GB RAM",
                unit="Forfait",
                quantity=Decimal("1"),
            )
        ],
    )
    r1 = MagicMock()
    r1.scalar_one_or_none.return_value = fake_tender
    r2 = MagicMock()
    r2.scalar_one_or_none.return_value = None
    fake_session = AsyncMock()
    fake_session.execute.side_effect = [r1, r2, r2]

    async def _override_user():
        return User(
            id="1",
            email="admin@bergag.local",
            full_name="Admin",
            role="admin",
            title="Admin",
            avatar_color="#10b981",
            permissions=["*"],
        )

    async def _override_db():
        yield fake_session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db_session] = _override_db
    try:
        res = client.get("/api/dossier/419715/preparer")
        assert res.status_code == 200
        data = res.json()
        assert data["success"] is True
        assert data["tender"]["portal_id"] == 419715
        assert data["tender"]["has_cached_zip"] is True
    finally:
        app.dependency_overrides.clear()


def test_stale_in_progress_batches_are_reconciled_and_abortable():
    from datetime import datetime, timedelta, timezone
    from src.engine.batch_manager import IngestionBatchManager, IngestionBatchRecord

    mgr = IngestionBatchManager.__new__(IngestionBatchManager)
    mgr.active_batch = None
    mgr._abort_requested = False
    mgr.batches = [
        IngestionBatchRecord(
            batch_id="BATCH-ZOMBIE-1",
            trigger_type="active_sync_100_pct",
            status="in_progress",
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
            progress_pct=5,
        ),
        IngestionBatchRecord(
            batch_id="BATCH-FRESH-1",
            trigger_type="scheduled",
            status="in_progress",
            started_at=datetime.now(timezone.utc) - timedelta(minutes=2),
            progress_pct=15,
        ),
    ]
    mgr._save_to_storage = lambda: None

    reconciled = mgr._reconcile_stale_batches(max_age_minutes=25)
    assert [b.batch_id for b in reconciled] == ["BATCH-ZOMBIE-1"]
    assert mgr.batches[0].status == "aborted"
    assert mgr.batches[0].progress_pct == 100
    assert mgr.batches[1].status == "in_progress"

    res = mgr.abort_active_batch(user_name="Admin", batch_id="BATCH-FRESH-1")
    assert res["status"] == "aborted"
    assert mgr.batches[1].status == "aborted"


def test_index_separates_admin_layer_to_dedicated_routes():
    res = client.get("/app")
    assert res.status_code == 200
    assert res.headers.get("x-robots-tag") == "noindex, nofollow"
    assert "/static/js/pages/feed.js" in res.text
    for href in ('href="/admin/ingestion"', 'href="/pipeline"', 'href="/radar"', 'href="/tuner"'):
        assert href in res.text, f"Missing separated route link {href} in index.html"
    for legacy_marker in (
        "MODULE 5: ADMIN CONTROL CENTER",
        "MODULE 2: PIPELINE - MES DOSSIERS",
        "MODULE 2B: ACTIVE LEARNING SWIPE & TUNE",
        "MODULE 3: PRICING & DEVIS STUDIO",
        "MODULE 4: MARKET RADAR & COMPETITORS",
    ):
        assert legacy_marker not in res.text, f"Legacy embedded block {legacy_marker} should not be in index.html"


def test_market_pulse_endpoint_returns_expected_keys():
    res = client.get("/api/analytics/market-pulse")
    assert res.status_code == 200
    data = res.json()
    for key in ("active_bdc", "active_ao", "closing_24h", "total_awards", "last_sync_display"):
        assert key in data


def test_competitor_radar_nature_filter_builds_query():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from src.engine.competitor_radar import CompetitorRadar

    mock_row = MagicMock()
    mock_row.winner_name = "OMNIDATA MAROC SA"
    mock_row.total_wins = 5
    mock_row.total_awarded_mad = 1500000.0
    mock_row.avg_contract_mad = 300000.0
    mock_row.total_devis = 12

    mock_res = MagicMock()
    mock_res.all.return_value = [mock_row]
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res

    radar = CompetitorRadar(mock_session)
    rows = asyncio.run(radar.get_top_competitors(nature="Matériel IT, Réseau & Sécurité"))
    assert len(rows) == 1
    assert rows[0]["winner_name"] == "OMNIDATA MAROC SA"

    # Ensure the compiled SQL statement filters by the nature's keywords
    stmt = mock_session.execute.call_args[0][0]
    sql_text = str(stmt).lower()
    assert "title_raw" in sql_text


def test_all_static_assets_served():
    assets = [
        "/static/css/app.css",
        "/static/manifest.json",
        "/static/js/core/api.js",
        "/static/js/core/store.js",
        "/static/js/core/pwa.js",
        "/static/js/pages/feed.js",
        "/static/icons/icon-192.png",
        "/static/icons/icon-512.png",
        "/static/icons/icon-180.png",
        "/static/js/pages/profile.js",
        "/static/js/pages/avis_detail.js",
        "/static/js/pages/ao_detail.js",
        "/static/js/pages/pipeline.js",
        "/static/js/pages/radar.js",
        "/static/js/pages/tuner.js",
        "/static/js/pages/pricing.js",
        "/static/js/pages/admin_ingestion.js",
        "/static/js/pages/admin_profiles.js",
        "/static/js/pages/admin_team.js",
        "/static/js/pages/admin_crawler.js",
        "/static/js/pages/admin_emails.js",
        "/static/js/pages/admin_company_profile.js",
    ]
    for path in assets:
        res = client.get(path)
        assert res.status_code == 200, f"Expected 200 for {path}, got {res.status_code}"
        assert len(res.content) > 0


def test_pwa_service_worker_and_plus_controls():
    sw_res = client.get("/sw.js")
    assert sw_res.status_code == 200
    assert "javascript" in sw_res.headers.get("content-type", "")
    assert sw_res.headers.get("service-worker-allowed") == "/"
    assert "BERGAG_SHOW_NOTIFICATION" in sw_res.text

    manifest_res = client.get("/static/manifest.json")
    assert manifest_res.status_code == 200
    manifest_data = manifest_res.json()
    assert manifest_data["display"] == "standalone"
    assert len(manifest_data["icons"]) >= 3

    for route in ("/app", "/radar"):
        page = client.get(route)
        assert page.status_code == 200
        assert "/static/js/core/pwa.js" in page.text
        assert "Télécharger l'App (PWA)" in page.text
        assert "Alertes BDC &amp; AO &ge; 70%" in page.text or "Notifications BDC &amp; AO &ge; 70%" in page.text


def test_recent_ingested_profile_summarizer():
    from src.api.routes.batches import _summarize_recent_tenders

    rows = [
        {
            "portal_id": 101,
            "source_type": "bdc",
            "title": "Serveurs & Switchs",
            "main_category": "Fournitures",
            "primary_domain": "Infrastructure IT",
            "execution_location": "Rabat",
            "match_score": 88.0,
            "decision_verdict": "GO",
        },
        {
            "portal_id": 102,
            "source_type": "ao",
            "title": "Portail Web IA",
            "main_category": "Services",
            "primary_domain": "Web & IA",
            "execution_location": "Casablanca",
            "match_score": 65.0,
            "decision_verdict": "CONSIDER",
        },
        {
            "portal_id": 103,
            "source_type": "bdc",
            "title": "Travaux de voirie",
            "main_category": "Travaux",
            "primary_domain": "BTP",
            "execution_location": "Rabat",
            "match_score": 10.0,
            "decision_verdict": "NO-GO",
        },
    ]
    res = _summarize_recent_tenders(rows, days=2, profile_name="special_ai_hybrid")
    assert res["summary"]["total_ingested"] == 3
    assert res["summary"]["bdc_count"] == 2
    assert res["summary"]["ao_count"] == 1
    assert res["summary"]["go_count"] == 1
    assert res["summary"]["consider_count"] == 1
    assert res["summary"]["nogo_count"] == 1
    assert res["important_items"][0]["portal_id"] == 101
    assert len(res["by_category"]) == 3
    assert len(res["by_domain"]) == 3


def test_recent_ingested_profile_endpoint_scores_uncached_tender(monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from src.api.routes import batches as batches_mod
    from src.api.auth import User

    fake_tender = SimpleNamespace(
        portal_id=999991,
        source_type="bdc",
        reference="10/2026/TEST",
        title="Développement d'une plateforme web et IA",
        buyer=SimpleNamespace(name_raw="Ministère Test"),
        main_category="Services",
        execution_location="Rabat",
        created_at=datetime.now(timezone.utc),
        deadline_at=datetime.now(timezone.utc),
        line_items=[SimpleNamespace(designation="Développement portail web", technical_specs="", quantity=1, unit="F")],
    )

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [fake_tender]
    mock_res = MagicMock()
    mock_res.scalars.return_value = mock_scalars

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    import src.database.session as db_sess
    monkeypatch.setattr(db_sess, "async_session_factory", lambda: mock_cm)

    admin_user = User(
        id="u1",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        is_platform_admin=True,
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    out = asyncio.run(
        batches_mod.get_recent_ingested_profile(
            days=2,
            profile_name="special_ai_hybrid",
            source_type="all",
            user=admin_user,
        )
    )
    assert out["success"] is True
    assert out["summary"]["total_ingested"] == 1
    assert out["important_items"][0]["portal_id"] == 999991


def test_high_score_alerts_endpoint_and_pwa_fallback(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.api.auth import User, get_current_user
    from src.api.main import app
    from src.api.routes import feed as feed_mod
    from src.database.session import get_db_session

    async def fake_feed(*args, **kwargs):
        return [
            SimpleNamespace(
                portal_id=700001,
                source_type="bdc",
                reference="01/2026",
                title="Plateforme IA",
                buyer_name="Ministère A",
                deadline_at="31/12/2026 12:00",
                match_score=48.0,
                ai_matching=SimpleNamespace(matching_rate=82.0),
                xyz_evaluation={"opportunity_score": 60.0},
            ),
            SimpleNamespace(
                portal_id=700002,
                source_type="ao",
                reference="02/2026/AO",
                title="Système Vidéo",
                buyer_name="Ministère B",
                deadline_at="31/12/2026 12:00",
                match_score=76.0,
                ai_matching=None,
                xyz_evaluation={"opportunity_score": 76.0},
            ),
            SimpleNamespace(
                portal_id=700003,
                source_type="bdc",
                reference="03/2026",
                title="Hors sujet",
                buyer_name="Ministère C",
                deadline_at="31/12/2026 12:00",
                match_score=20.0,
                ai_matching=SimpleNamespace(matching_rate=15.0),
                xyz_evaluation={"opportunity_score": 18.0},
            ),
        ]

    monkeypatch.setattr(feed_mod, "get_tender_feed", fake_feed)

    restricted_user = User(
        id="u2",
        email="analyst@bergag.ma",
        full_name="Analyst",
        title="Analyst",
        role="analyst",
        avatar_color="cyan",
        permissions=["feed:view"],
        default_profile="special_ai_hybrid",
        allowed_profiles=["special_ai_hybrid"],
    )

    app.dependency_overrides[get_current_user] = lambda: restricted_user
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    try:
        # Passing disallowed 'it_hardware' should gracefully fall back to user's allowed profile instead of 403
        res = client.get("/api/feed/high-score-alerts?profile_name=it_hardware&min_score=70")
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        assert body["profile_used"] == "special_ai_hybrid"
        assert body["total_count"] == 2
        pids = {item["portal_id"] for item in body["items"]}
        assert pids == {700001, 700002}
        assert next(i for i in body["items"] if i["portal_id"] == 700002)["url"] == "/ao/700002"

        pwa_js = client.get("/static/js/core/pwa.js").text
        assert "/api/feed/high-score-alerts" in pwa_js
        assert "reg.active" in pwa_js
        assert "showInAppAlertBanner" in pwa_js

        feed_js = client.get("/static/js/pages/feed.js").text
        assert "window.__BERGAG_SHOW_TOAST__" in feed_js
    finally:
        app.dependency_overrides.clear()


def test_home_smart_headroom_navigation():
    page = client.get("/app")
    assert page.status_code == 200
    assert 'id="smart-top-nav"' in page.text
    assert "overflow-x: clip" in page.text
    assert "scrollNavVisible" in page.text
    assert "revealNavMenu()" in page.text

    feed_js = client.get("/static/js/pages/feed.js").text
    assert "scrollNavVisible: true" in feed_js
    assert "window.requestAnimationFrame" in feed_js
    assert "revealNavMenu()" in feed_js


def test_high_score_alerts_calls_real_get_tender_feed_without_query_descriptor_error():
    from unittest.mock import AsyncMock, MagicMock
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = []
    mock_res = MagicMock()
    mock_res.scalars.return_value = mock_scalars
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res

    admin_user = User(
        id="u1",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        is_platform_admin=True,
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db_session] = lambda: mock_session
    try:
        res = client.get("/api/feed/high-score-alerts?profile_name=special_ai_hybrid&min_score=70&limit=15")
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        assert body["profile_used"] == "special_ai_hybrid"
        assert isinstance(body["items"], list)
    finally:
        app.dependency_overrides.clear()


def test_ao_tender_detail_endpoint_normalizes_dce_url_without_name_error():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from src.database.session import get_db_session

    now = datetime.now(timezone.utc)
    fake_tender = SimpleNamespace(
        portal_id=10001058786,
        source_type="ao",
        reference="AO-99/2026",
        title="Audit sécurité SI",
        buyer=SimpleNamespace(official_name="Ministère Test"),
        execution_location="Rabat",
        main_category="Services",
        prestation_type="Prestations",
        published_at=now - timedelta(days=2),
        deadline_at=now + timedelta(days=10),
        status="active",
        attachment_url="index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=58786&orgAcronyme=m8s",
        attachment_available=False,
        line_items=[],
    )
    fake_ao = SimpleNamespace(
        tender_id=10001058786,
        ref_consultation=58786,
        org_acronyme="m8s",
        procedure_type="AOO",
        attribution_mode="Moins-disant",
        estimation_mad=500000.0,
        caution_provisoire_mad=10000.0,
        lots=[],
        visite_obligatoire=False,
        visite_date=None,
        references_requises=[],
        dce_url="index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=58786&orgAcronyme=m8s",
        portal_detail_url="https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailsConsultation&refConsultation=58786&orgAcronyme=m8s",
        updated_at=now,
    )

    res_tender = MagicMock()
    res_tender.scalar_one_or_none.return_value = fake_tender
    res_ao = MagicMock()
    res_ao.scalar_one_or_none.return_value = fake_ao

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res_tender, res_ao]

    from src.api.auth import User, get_current_user

    app.dependency_overrides[get_current_user] = lambda: User(
        id="1",
        email="admin@bergag.local",
        full_name="Admin",
        role="admin",
        title="Admin",
        avatar_color="#10b981",
        permissions=["*"],
        default_profile="special_ai_hybrid",
        allowed_profiles=["*"],
    )
    app.dependency_overrides[get_db_session] = lambda: mock_session
    try:
        res = client.get("/api/tenders/10001058786?profile_name=special_ai_hybrid")
        assert res.status_code == 200
        body = res.json()
        assert body["portal_id"] == 10001058786
        assert body["ao_detail"]["dce_url"].startswith("https://www.marchespublics.gov.ma/")
    finally:
        app.dependency_overrides.clear()


def test_avis_and_ao_detail_pages_show_published_time():
    avis_html = client.get("/avis/409807").text
    assert "formatShortDate(tender.published_at)" in avis_html
    assert "formatShortDate(tender.published_at, false)" not in avis_html

    ao_html = client.get("/ao/10001058786").text
    assert "formatShortDate(tender.published_at)" in ao_html
    assert "formatShortDate(tender.published_at, false)" not in ao_html


def test_home_theme_switcher_unified_inside_plus_menu():
    home_html = client.get("/app").text
    assert "Passer au mode sombre (Black)" not in home_html
    assert "Apparence" in home_html
    assert "toggleTheme('light')" in home_html
    assert "toggleTheme('dark')" in home_html


def test_detail_pages_show_attribution_only_when_awarded():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from src.database.session import get_db_session

    avis_html = client.get("/avis/423653").text
    ao_html = client.get("/ao/10001058786").text
    assert "tender.outcome && tender.outcome.status === 'attribue'" in avis_html
    assert "tender.outcome && tender.outcome.status === 'attribue'" in ao_html
    assert "Marché Attribué" in avis_html
    assert "Marché Attribué" in ao_html

    now = datetime.now(timezone.utc)
    fake_tender = SimpleNamespace(
        portal_id=423653,
        source_type="bdc",
        reference="BDC-42/2026",
        title="Fourniture serveurs",
        buyer=SimpleNamespace(official_name="ENSA Test"),
        buyer_id=None,
        execution_location="Berrechid",
        main_category="Fournitures",
        prestation_type="Informatique",
        published_at=now - timedelta(days=5),
        deadline_at=now - timedelta(days=1),
        status="active",
        attachment_url=None,
        attachment_available=False,
        line_items=[],
    )
    fake_award = SimpleNamespace(
        status="Attribué",
        winner_name="DISWAY MAROC SA",
        amount_ttc=195000.0,
        devis_received_count=6,
        published_at=now,
        tender_id=423653,
    )

    res_tender = MagicMock()
    res_tender.scalar_one_or_none.return_value = fake_tender
    res_outcome = MagicMock()
    res_outcome.scalar_one_or_none.return_value = None
    res_award = MagicMock()
    res_award.scalar_one_or_none.return_value = fake_award

    # Note: intermediate helpers (fetch_market_context_for_tender, fetch_buyer_single_devis_stats, fetch_same_day_burst_counts, get_tender_action)
    # catch empty mock results cleanly when scalars/all return defaults; let's route via targeted mock helper
    mock_session = AsyncMock()
    default_scalars = MagicMock()
    default_scalars.all.return_value = []
    default_scalars.first.return_value = None
    default_res = MagicMock()
    default_res.scalars.return_value = default_scalars
    default_res.scalar_one_or_none.return_value = None
    default_res.scalar.return_value = None
    default_res.all.return_value = []

    call_count = 0

    def _exec_side_effect(stmt, *args, **kwargs):
        nonlocal call_count
        idx = call_count
        call_count += 1
        if idx == 0:
            return res_tender
        sql_txt = str(stmt)
        if "FROM tender_outcomes" in sql_txt:
            return res_outcome
        if "FROM awards" in sql_txt:
            return res_award
        if "FROM tenders" in sql_txt and "tenders.portal_id =" in sql_txt:
            return res_tender
        return default_res

    from src.api.auth import User, get_current_user

    mock_session.execute.side_effect = _exec_side_effect
    app.dependency_overrides[get_current_user] = lambda: User(
        id="1",
        email="admin@bergag.local",
        full_name="Admin",
        role="admin",
        title="Admin",
        avatar_color="#10b981",
        permissions=["*"],
        default_profile="special_ai_hybrid",
        allowed_profiles=["*"],
    )
    app.dependency_overrides[get_db_session] = lambda: mock_session
    try:
        res = client.get("/api/tenders/423653?profile_name=special_ai_hybrid")
        assert res.status_code == 200
        body = res.json()
        assert body["outcome"] is not None
        assert body["outcome"]["status"] == "attribue"
        assert body["outcome"]["winner_name"] == "DISWAY MAROC SA"
        assert body["outcome"]["awarded_amount_ttc"] == 195000.0
        assert body["outcome"]["devis_count"] == 6

        # Without attribution, outcome must stay None
        res_award.scalar_one_or_none.return_value = None
        res_no_aw = client.get("/api/tenders/423653?profile_name=special_ai_hybrid")
        assert res_no_aw.status_code == 200
        assert res_no_aw.json()["outcome"] is None
    finally:
        app.dependency_overrides.clear()


def test_admin_ao_awards_catchup_and_jal_backfill_ui_and_routes(monkeypatch):
    from unittest.mock import AsyncMock
    import src.core.redis_bus as redis_bus
    from src.api.auth import User, get_current_user

    page = client.get("/admin/ingestion")
    assert page.status_code == 200
    assert "Rattraper Awards 2026 (300p)" in page.text
    assert "Enrichir Attributaires JAL" in page.text
    assert "admin_ingestion.js?v=20261215a" in page.text

    admin_js = client.get("/static/js/pages/admin_ingestion.js").text
    assert "triggerAoAwardsCatchup" in admin_js
    assert "triggerAoBackfill" in admin_js

    captured_calls = []

    async def fake_enqueue(task_name, *args, **kwargs):
        captured_calls.append((task_name, kwargs))
        return {"job_id": "test-job-1", "queue_name": "crawl"}

    monkeypatch.setattr(redis_bus, "get_ingestion_lock", AsyncMock(return_value=False))
    monkeypatch.setattr(redis_bus, "enqueue_job", fake_enqueue)

    admin_user = User(
        id="u1",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        is_platform_admin=True,
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    app.dependency_overrides[get_current_user] = lambda: admin_user
    try:
        r_sync = client.post("/api/admin/ao/sync?max_pages=300&include_active=false&include_awards=true")
        assert r_sync.status_code == 202
        assert r_sync.json()["status"] == "started"

        r_bf = client.post("/api/admin/ao/backfill-awards?limit=150&keyword=progiciel")
        assert r_bf.status_code == 202
        assert r_bf.json()["status"] == "started"

        assert captured_calls[0][0] == "task_run_ao_sync"
        assert captured_calls[0][1]["max_pages"] == 300
        assert captured_calls[0][1]["include_active"] is False
        assert captured_calls[1][0] == "task_backfill_ao_awards"
        assert captured_calls[1][1]["limit"] == 150
        assert captured_calls[1][1]["keyword"] == "progiciel"
    finally:
        app.dependency_overrides.clear()


def test_recalculate_scores_live_progress_ui_and_task_steps(monkeypatch):
    import asyncio
    import src.api.routes.feed as feed_mod
    import src.core.redis_bus as redis_bus
    from src.workers.tasks import task_recalculate_scores

    home = client.get("/app")
    assert home.status_code == 200
    assert "$store.jobs" in home.text
    assert "/static/js/pages/feed.js" in home.text

    feed_js = client.get("/static/js/pages/feed.js").text
    assert "pollRecalculateJob" in feed_js
    assert "data.status === 'queued'" in feed_js

    recorded_states = []

    async def fake_update_job_state(job_id, **kwargs):
        recorded_states.append(kwargs)
        return {"job_id": job_id, **kwargs}

    monkeypatch.setattr("src.workers.tasks.update_job_state", fake_update_job_state)
    monkeypatch.setattr("src.workers.tasks.bump_feed_cache_epoch", lambda *a, **kw: asyncio.sleep(0))
    monkeypatch.setattr(feed_mod, "invalidate_feed_cache", lambda *a, **kw: None)

    async def fake_prewarm(targets):
        return None

    monkeypatch.setattr(feed_mod, "prewarm_feed_caches", fake_prewarm)

    res = asyncio.run(
        task_recalculate_scores({"job_id": "job-recalc-1"}, profile_name="special_ai_hybrid", source_type="all")
    )
    assert res["count"] >= 2
    assert len(res["steps"]) >= 4
    assert all(st["status"] == "done" for st in res["steps"])
    assert recorded_states[-1]["status"] == "complete"
    assert recorded_states[-1]["progress"] == 100


def test_closed_avis_and_ao_postmortem_price_margin_ui():
    for url in ("/avis/409807", "/ao/10001065517"):
        html = client.get(url).text
        assert "Marge Implicite Gagnant" in html
        assert "matchWinnerPrice()" in html
        assert "loadPricingBaseline('ai')" in html
        assert "recordPostMortemBid()" in html
        assert "Caler Marge Gagnant" in html
        assert "postMortemAnalysis" in html

    radar_js = client.get("/static/js/components/radar_dossiers.js").text
    assert "get postMortemAnalysis()" in radar_js
    assert "get isClosedTender()" in radar_js
    assert "matchWinnerPrice()" in radar_js


def test_closed_outcomes_and_pricing_baselines_preserved(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from src.database.session import get_db_session
    from src.engine.pipeline_manager import pipeline_manager

    now = datetime.now(timezone.utc)
    fake_tender = SimpleNamespace(
        portal_id=499999,
        source_type="bdc",
        reference="BDC-99/2026",
        title="Acquisition postes de travail",
        buyer=SimpleNamespace(official_name="Ministère Test"),
        buyer_id=None,
        execution_location="Rabat",
        main_category="Fournitures",
        prestation_type="Informatique",
        published_at=now - timedelta(days=10),
        deadline_at=now - timedelta(days=2),
        status="annule",
        attachment_url=None,
        attachment_available=False,
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation="PC Portable i7",
                technical_specs="16 Go RAM",
                unit="U",
                quantity=10.0,
                tva_rate=20.0,
                warranty_required="12 mois",
            )
        ],
    )
    fake_prep = SimpleNamespace(
        portal_id=499999,
        analysis_meta={
            "pricing_override": {
                "line_costs_ht": {"1": 7200.0},
                "logistics_cost_mad": 1000.0,
                "target_margin_pct": 18.0,
                "tva_rate": 20.0,
            },
            "ai_pricing_snapshot": {
                "source_label": "Reco IA (Étude)",
                "base_cost_ht": 80000.0,
                "logistics_cost_mad": 1500.0,
                "target_margin_pct": 25.0,
                "tva_rate": 20.0,
                "floor_price_ttc": 97800.0,
                "recommended_bid_ttc": 122250.0,
                "line_costs_ht": {"1": 8000.0},
            },
        },
    )

    res_tender = MagicMock()
    res_tender.scalar_one_or_none.return_value = fake_tender
    res_prep = MagicMock()
    res_prep.scalar_one_or_none.return_value = fake_prep
    default_res = MagicMock()
    default_res.scalar_one_or_none.return_value = None
    default_res.scalars.return_value.all.return_value = []
    default_res.all.return_value = []

    async def fake_execute(stmt, *args, **kwargs):
        sql_txt = str(stmt)
        if "FROM tender_preparations" in sql_txt:
            return res_prep
        if "FROM tenders" in sql_txt and "tenders.portal_id =" in sql_txt:
            return res_tender
        return default_res

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=fake_execute)

    async def override_get_db():
        yield mock_session

    # Preserve pipeline_manager state safely across test
    from src.api.auth import User, get_current_user

    saved_mem = dict(pipeline_manager._memory_pipeline)
    monkeypatch.setattr(pipeline_manager, "_save_to_storage", lambda: None)
    app.dependency_overrides[get_current_user] = lambda: User(
        id="1",
        email="admin@bergag.local",
        full_name="Admin",
        role="admin",
        title="Admin",
        avatar_color="#10b981",
        permissions=["*"],
        default_profile="special_ai_hybrid",
        allowed_profiles=["*"],
    )
    app.dependency_overrides[get_db_session] = override_get_db
    try:
        # 1. Cancelled tender exposes closed outcome with saved bid_amount_mad
        pipeline_manager._memory_pipeline[499999] = {
            "portal_id": 499999,
            "action": "bidded",
            "bid_amount_mad": 91000.0,
        }
        detail_res = client.get("/api/tenders/499999?profile_name=special_ai_hybrid")
        assert detail_res.status_code == 200
        detail_body = detail_res.json()
        assert detail_body["outcome"] is not None
        assert detail_body["outcome"]["status"] == "annule"
        assert detail_body["outcome"]["bid_amount_mad"] == 91000.0

        # 2. /pricing returns both auto_baseline and ai_baseline alongside user override
        pricing_res = client.get("/api/tenders/499999/pricing?profile_name=special_ai_hybrid")
        assert pricing_res.status_code == 200
        p_body = pricing_res.json()
        assert p_body["estimation_source"] == "user_override"
        assert p_body["auto_baseline"]["recommended_bid_ttc"] > 0
        assert p_body["auto_baseline"]["line_costs_ht"]["1"] != 7200.0
        assert p_body["ai_baseline"]["available"] is True
        assert p_body["ai_baseline"]["recommended_bid_ttc"] == 122250.0
        assert p_body["ai_baseline"]["line_costs_ht"]["1"] == 8000.0

        # 3. Updating stage without bid_amount_mad preserves existing bid_amount_mad
        import asyncio
        updated_entry = asyncio.run(
            pipeline_manager.record_action(portal_id=499999, action="lost", session=None)
        )
        assert updated_entry["bid_amount_mad"] == 91000.0
    finally:
        pipeline_manager._memory_pipeline.clear()
        pipeline_manager._memory_pipeline.update(saved_mem)
        app.dependency_overrides.clear()


def test_markdown_studio_visualizer_tables_and_charts():
    import subprocess

    for url in ("/avis/409807", "/ao/10001065517"):
        html = client.get(url).text
        assert "/static/js/core/markdown.js" in html
        assert "mermaid" in html
        assert 'id="text-studio-md-body"' in html
        assert "hasAiAnalysis ? openAiAnalysisResults() : runFullOfferAnalysis()" in html
        assert "Relancer l'étude IA" in html

    md_js = client.get("/static/js/core/markdown.js")
    assert md_js.status_code == 200
    assert "BergagMarkdown" in md_js.text

    radar_js = client.get("/static/js/components/radar_dossiers.js").text
    assert "openAiAnalysisResults()" in radar_js
    assert "get hasAiAnalysis()" in radar_js

    css = client.get("/static/css/app.css")
    assert css.status_code == 200
    assert ".bergag-md-table" in css.text
    assert ".bergag-md-chart" in css.text

    # Functional smoke check with Node.js on sample GFM + Mermaid + ASCII + system_updates JSON
    js_script = r"""
global.window = global;
require('./src/api/static/js/core/markdown.js');
const sample = [
  '# 1. Verdict Go / No-Go BDC',
  'NO-GO – dépôt initial · Confiance : élevée',
  '',
  '1. Délai dépassé',
  '2. Attribution signalée',
  '',
  '| Point contrôlé | Constat | Risque |',
  '| :--- | --- | ---: |',
  '| Compatibilité E3 | Licence requise | Moyen |',
  '',
  '```mermaid',
  'pie title Budget',
  '  "Licences" : 85',
  '```',
  '',
  'Marge Cible  ████████░░ 80%',
  '',
  '```json',
  '{"verdict":"NO-GO","system_updates":{"line_costs_ht":{"1":3300}}}',
  '```',
].join('\n');
const out = global.BergagMarkdown.render(sample);
if (!out.includes('<table class="bergag-md-table">')) throw new Error('Missing table');
if (!out.includes('<ol class="bergag-md-ol">')) throw new Error('Missing ordered list');
if (!out.includes('bergag-md-pill-danger')) throw new Error('Missing verdict pill');
if (!out.includes('bergag-md-pill-warn')) throw new Error('Missing risk cell pill');
if (!out.includes('<div class="mermaid">')) throw new Error('Missing mermaid chart');
if (!out.includes('<pre class="bergag-md-ascii">')) throw new Error('Missing ASCII chart block');
if (!out.includes('<details class="bergag-md-json-collapse">')) throw new Error('Missing collapsible JSON block');
console.log('MARKDOWN_OK');
"""
    proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node test failed: {proc.stderr}"
    assert "MARKDOWN_OK" in proc.stdout


def test_profile_pill_and_auth_modal_synced_across_home_and_other_pages():
    pages = ["/app", "/pipeline", "/radar", "/tuner", "/profil", "/avis/409807", "/ao/10001065517"]
    for url in pages:
        res = client.get(url)
        assert res.status_code == 200
        html = res.text
        assert "w-7 h-7 rounded-lg flex items-center justify-center font-black text-xs uppercase shadow-sm" in html
        assert "<span>&bull;</span>" in html
        assert "S\\'identifier" in html
        assert '<span class="text-slate-500 text-[10px]">▼</span>' in html
        assert "Changer de compte" in html
        assert "Se déconnecter" in html
        assert "Mon Profil &amp; Préférences" in html
        assert 'href="/abonnement"' in html
        if url == "/radar":
            assert "oppScopeHeaderSummary()" not in html
            assert "Art. 91 · 500k" in html
        if url != "/app":
            assert "$store.app.openAuthModal()" in html
            assert "Quitter" not in html

    store_js = client.get("/static/js/core/store.js")
    assert store_js.status_code == 200
    assert "openAuthModal()" in store_js.text
    assert "submitAuthLogin()" in store_js.text


def test_radar_company_dashboard_view_and_search_wired():
    res = client.get("/radar")
    assert res.status_code == 200
    html = res.text
    assert 'id="radar-company-search"' in html
    assert "mobileTab === 'company'" in html
    assert "Prix Médian &amp; IQR" in html or "Montant Médian &amp; IQR" in html
    assert "Concurrence (Devis)" in html
    assert "Tranches de Montants" in html
    assert "Spécialisation Secteurs" in html
    assert "Rivaux Directs" in html
    assert "filteredCompanyWins" in html
    assert "x-show=\"mobileTab === 'buyers'\"" in html
    assert "x-show=\"mobileTab === 'competitors'\"" in html
    assert "nicheSheetOpen" in html
    assert "oppFilterSheetOpen" in html
    assert "setMobileTab('market')" in html
    assert "setMobileTab('buyers')" in html
    assert "setMobileTab('competitors')" in html
    assert 'id="radar-sector-filters" class="flex items-center gap-1.5 overflow-x-auto no-scrollbar' not in html

    radar_js = client.get("/static/js/pages/radar.js").text
    assert "searchCompanies(" in radar_js
    assert "get filteredCompanyWins()" in radar_js
    assert "params.get('competitor')" in radar_js
    assert "openCompetitorDossier(" in radar_js


def test_radar_buyer_search_and_360_dashboard_wired():
    res = client.get("/radar")
    assert res.status_code == 200
    html = res.text
    assert "buyerSuggestions" in html
    assert "Acheteurs Clients (Entités Publiques)" in html
    assert "mobileTab === 'buyer'" in html
    assert "before_sales_insights" in html
    assert "Secteurs d'Achat" in html
    assert "filteredBuyerAwards" in html
    assert "Répartition selon Nombre de Devis" in html
    assert "openAwardModal(" in html
    assert "toggleCompanyChartFilter(" in html
    assert "toggleBuyerChartFilter(" in html
    assert "exportRadarPdf(" in html
    assert "openRadarShareModal(" in html
    assert "radarShareModalOpen" in html
    assert "setContractScope('ao')" in html
    assert "Décote AO vs Est. MO" in html
    assert "Distribution Décotes AO vs Est. MO" in html
    avis_html = client.get("/avis/1").text
    assert "/radar/acheteur/" in avis_html
    ao_html = client.get("/ao/1").text
    assert "/radar/acheteur/" in ao_html

    for clean_path in [
        "/offres/bdc/segment/logiciels-progiciels",
        "/offres/ao/secteur/it-hardware",
        "/radar/acheteurs",
        "/radar/secteur/it-hardware",
        "/profil/alertes",
        "/notifications/matches",
    ]:
        r_clean = client.get(clean_path)
        assert r_clean.status_code == 200, f"{clean_path} returned {r_clean.status_code}"

    radar_js = client.get("/static/js/pages/radar.js").text
    assert "/api/analytics/buyers/search?" in radar_js
    assert "openBuyerDashboard(" in radar_js
    assert "get filteredBuyerAwards()" in radar_js

    # Verify /api/analytics/buyers/search endpoint route exists and responds
    from unittest.mock import AsyncMock, MagicMock
    from src.database.session import get_db_session
    from src.api.auth import User, get_current_user

    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.all.return_value = [
        MagicMock(buyer_name="POLYCLINIQUE CNSS DERB GHALLEF", total_contracts=4, total_mad=320000.0)
    ]
    mock_session.execute.return_value = mock_result
    user = User(
        id="1", email="a@b.ma", full_name="A", title="Analyst", role="analyst",
        avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    app.dependency_overrides[get_db_session] = lambda: mock_session
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        sres = client.get("/api/analytics/buyers/search?q=CNSS")
        assert sres.status_code == 200
        data = sres.json()
        assert len(data) == 1
        assert data[0]["buyer_name"] == "POLYCLINIQUE CNSS DERB GHALLEF"
        assert data[0]["total_contracts"] == 4
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_radar_share_link_and_pdf_export(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, patch
    from src.api.routes import radar_shares
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session
    from src.engine.pdf_radar import build_radar_entity_pdf_bytes

    monkeypatch.setattr(radar_shares, "_SHARES_PATH", tmp_path / "radar_shares.json")

    sample_buyer = {
        "buyer_name": "CHU RABAT",
        "found": True,
        "total_bdc_count": 2,
        "total_bdc_mad": 300000.0,
        "total_ao_count": 0,
        "total_ao_mad": 0.0,
        "summary_kpis": {"total_contracts": 2, "total_volume_mad": 300000.0, "avg_ticket_mad": 150000.0, "unique_winners_count": 2},
        "price_corridor": {"sample_size": 2, "p25_mad": 100000.0, "median_mad": 150000.0, "p75_mad": 200000.0},
        "competition_profile": {"avg_devis_count": 4.0, "single_devis_pct": 0.0, "high_comp_pct": 50.0},
        "supplier_concentration": {"top1_share_pct": 60.0, "top3_share_pct": 100.0},
        "before_sales_insights": [{"tone": "indigo", "icon": "🎯", "title": "Zone test", "detail": "Détail test"}],
        "sector_breakdown": [{"slug": "medical_pharma", "label": "Médical", "contracts_count": 2, "share_pct": 100.0, "avg_ticket_mad": 150000.0}],
        "top_winners": [{"winner_name": "MEDTECH SARL", "wins_count": 1, "bdc_wins": 1, "share_pct": 60.0, "total_mad": 180000.0}],
        "recent_awards": [{"reference": "01/2026", "awarded_at": "12/12/2026", "title": "Achat test", "winner_name": "MEDTECH SARL", "amount_ttc": 180000.0}],
    }
    pdf_bytes = build_radar_entity_pdf_bytes(entity_type="buyer", entity_name="CHU RABAT", profile_data=sample_buyer, year=2026)
    assert pdf_bytes.startswith(b"%PDF-")

    user = User(
        id="1", email="a@b.ma", full_name="A", title="Analyst", role="analyst",
        avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    try:
        with patch.object(radar_shares, "_fetch_entity_profile", AsyncMock(return_value=sample_buyer)):
            c_res = client.post("/api/analytics/shares", json={
                "entity_type": "buyer",
                "entity_name": "CHU RABAT",
                "source_type": "ao",
                "year": 2026,
                "expires_hours": 24,
                "pin": "4820",
                "label": "Partage direction",
            })
            assert c_res.status_code == 201
            assert c_res.json()["source_type"] == "ao"
            tok = c_res.json()["token"]

            # Direct PDF export for authenticated user
            exp = client.get("/api/analytics/export-pdf?entity_type=buyer&name=CHU%20RABAT&year=2026&source_type=ao")
            assert exp.status_code == 200
            assert exp.headers["content-type"] == "application/pdf"
            assert exp.content.startswith(b"%PDF-")

            # External viewer without PIN -> 401 on data
            assert client.get(f"/share/radar/{tok}").status_code == 200
            assert client.get(f"/api/share/radar/{tok}/data").status_code == 401

            # Unlock with PIN -> data + PDF succeed
            u_res = client.post(f"/api/share/radar/{tok}/unlock", json={"pin": "4820"})
            assert u_res.status_code == 200
            d_res = client.get(f"/api/share/radar/{tok}/data")
            assert d_res.status_code == 200
            assert d_res.json()["profile"]["buyer_name"] == "CHU RABAT"
            p_res = client.get(f"/api/share/radar/{tok}/export-pdf")
            assert p_res.status_code == 200
            assert p_res.content.startswith(b"%PDF-")

            # Revoke -> 410 Gone
            r_res = client.delete(f"/api/analytics/shares/{tok}")
            assert r_res.status_code == 200
            assert client.get(f"/api/share/radar/{tok}/data").status_code == 410
    finally:
        app.dependency_overrides.clear()


def test_phase0_phase1_tokens_icons_zebra_and_detail_layout():
    from fastapi.testclient import TestClient
    from src.api.main import app

    client = TestClient(app)

    # Static assets: icon registry & CSS tokens
    icons_js = client.get("/static/js/core/icons.js")
    assert icons_js.status_code == 200
    assert "BergagIcons" in icons_js.text

    css_res = client.get("/static/css/app.css")
    assert css_res.status_code == 200
    for token in ("--text-display", "--row-alt", "--row-hover", "--row-selected", ".detail-container", ".detail-rail"):
        assert token in css_res.text

    # Home feed: SVG sprite, vector sector icons, and index-based zebra striping
    home = client.get("/app")
    assert home.status_code == 200
    assert 'id="i-monitor"' in home.text
    assert "profileIconHref" in home.text
    assert "feed-table-row" in home.text
    assert "'row-alt': idx % 2 === 1" in home.text

    # Detail pages (/avis/{id} and /ao/{id}): shared .detail-container, .detail-grid, and sticky rail
    for path in ("/avis/429318", "/ao/1001047164"):
        res = client.get(path)
        assert res.status_code == 200
        assert "detail-container" in res.text
        assert "detail-grid" in res.text
        assert "detail-rail" in res.text
        assert "offer_side_rail" in res.text or "Décision &amp; Suite" in res.text


def test_radar_share_sanitization_limited_filters_and_dashboard_parity(tmp_path, monkeypatch):
    from pathlib import Path
    from unittest.mock import AsyncMock, patch
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.routes import radar_shares
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    monkeypatch.setattr(radar_shares, "_SHARES_PATH", tmp_path / "radar_shares.json")
    client = TestClient(app)

    rich_buyer = {
        "buyer_name": "CHU RABAT",
        "found": True,
        "source_type": "all",
        "years_available": [2026, 2025],
        "total_bdc_count": 2,
        "total_bdc_mad": 300000.0,
        "total_ao_count": 1,
        "total_ao_mad": 600000.0,
        "summary_kpis": {"total_contracts": 3, "total_volume_mad": 900000.0, "avg_ticket_mad": 300000.0, "unique_winners_count": 2},
        "price_corridor": {"sample_size": 3, "p25_mad": 100000.0, "median_mad": 200000.0, "p75_mad": 400000.0},
        "competition_profile": {"avg_devis_count": 5.0, "devis_sample_size": 2, "single_devis_pct": 0.0, "high_comp_pct": 50.0},
        "supplier_concentration": {"top1_share_pct": 60.0, "top3_share_pct": 100.0},
        "monthly_trend": {"months": [{"month": 1, "count": 1, "total_mad": 100000.0}], "q4_share_pct": 25.0, "wins_90d": 1},
        "ticket_distribution": [{"label": "50k–150k DH", "count": 1, "share_pct": 33.3}],
        "sector_breakdown": [{"slug": "medical_pharma", "label": "Médical", "contracts_count": 3, "share_pct": 100.0, "avg_ticket_mad": 300000.0}],
        "devis_price_brackets": [{"key": "low", "label": "1–2 devis", "count": 1, "median_mad": 180000.0}],
        "price_compression_pct": -12.0,
        "active_tenders": [
            {"portal_id": 9991, "detail_url": "/avis/9991", "source_type": "bdc", "reference": "BC-99/2026", "title": "Achat réactifs", "deadline_at": "28/12/2026"}
        ],
        "art91_monitor": {"eligible_count": 1, "confirmed_ttc_mad": 180000.0, "groups": []},
        "art91_summary": {"missing_authority_count": 3, "missing_db_nature_count": 2, "unknown_tax_count": 1},
        "art91_yaml_lines": [
            {
                "ligne_label": "Médicaments & réactifs",
                "macro_category": "Fournitures",
                "legal_nature_code": "annexe4_fourn_medicaments_reactifs",
                "total_spent_mad": 180000.0,
                "exhaustion_pct": 36.0,
                "remaining_mad": 320000.0,
                "bdc_count": 1,
                "distinct_winners_count": 1,
                "review_count": 1,
                "bdcs": [
                    {
                        "award_id": "aw-internal-1",
                        "tender_id": 8881,
                        "detail_url": "/avis/8881",
                        "title": "Achat réactifs biochimie",
                        "winner_name": "MEDTECH SARL",
                        "awarded_at": "10/12/2026",
                        "amount_ttc": 180000.0,
                        "devis_count": 4,
                        "art91_classification_source": "yaml_review",
                        "suggested_score": 4.2,
                        "suggested_matched_signals": ["reactifs"],
                        "legal_nature_match_status": "review",
                        "multi_nature_flag": True,
                        "line_items_preview": [{"designation": "Kit réactif", "specs": "500 tests", "internal_id": 42}],
                    }
                ],
            }
        ],
        "recent_awards": [
            {
                "award_id": "aw-internal-1",
                "tender_id": 8881,
                "portal_id": 8881,
                "title": "Achat réactifs biochimie",
                "winner_name": "MEDTECH SARL",
                "reference": "01/2026",
                "awarded_at": "10/12/2026",
                "amount_ttc": 180000.0,
                "devis_count": 4,
                "art91_classification_source": "yaml_review",
                "suggested_score": 4.2,
            }
        ],
        "rival_awards_at_buyers": [{"winner_name": "OTHER", "award_id": "secret"}],
    }

    user = User(
        id="1", email="secret-owner@bergag.ma", full_name="Owner", title="Analyst", role="analyst",
        avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    try:
        fetch_mock = AsyncMock(return_value=rich_buyer)
        with patch.object(radar_shares, "_fetch_entity_profile", fetch_mock):
            # 1) Locked link (allow_period_switch=False, allow_pdf=False)
            r1 = client.post("/api/analytics/shares", json={
                "entity_type": "buyer",
                "entity_name": "CHU RABAT",
                "source_type": "all",
                "year": 2026,
                "allow_period_switch": False,
                "include_art91": True,
                "include_active_tenders": True,
                "allow_pdf": False,
            })
            assert r1.status_code == 201
            t1 = r1.json()["token"]

            data_res = client.get(f"/api/share/radar/{t1}/data")
            assert data_res.status_code == 200
            payload = data_res.json()
            assert payload["pdf_url"] is None
            prof = payload["profile"]
            raw_text = str(payload)

            # Sensitive/internal keys & links must NEVER leak
            for forbidden in (
                "secret-owner@bergag.ma",
                "art91_monitor",
                "art91_summary",
                "rival_awards_at_buyers",
                "art91_classification_source",
                "suggested_score",
                "suggested_matched_signals",
                "missing_authority_count",
                "/avis/9991",
                "/avis/8881",
                "aw-internal-1",
            ):
                assert forbidden not in raw_text, f"Forbidden internal field leaked in share API: {forbidden}"

            # Safe business content & clean bordereau MUST survive
            assert prof["art91_yaml_lines"][0]["bdcs"][0]["line_items_preview"] == [{"designation": "Kit réactif", "specs": "500 tests"}]
            assert prof["active_tenders"] == [{"source_type": "bdc", "reference": "BC-99/2026", "title": "Achat réactifs", "deadline_at": "28/12/2026"}]

            # Locked overrides -> 403
            assert client.get(f"/api/share/radar/{t1}/data?year=2025").status_code == 403
            assert client.get(f"/api/share/radar/{t1}/export-pdf").status_code == 403

            # 2) Flexible link (allow_period_switch=True, include_art91=False, include_active_tenders=False)
            r2 = client.post("/api/analytics/shares", json={
                "entity_type": "buyer",
                "entity_name": "CHU RABAT",
                "source_type": "all",
                "year": 2026,
                "allow_period_switch": True,
                "include_art91": False,
                "include_active_tenders": False,
                "allow_pdf": True,
            })
            assert r2.status_code == 201
            t2 = r2.json()["token"]
            d2 = client.get(f"/api/share/radar/{t2}/data?year=2025&source_type=bdc")
            assert d2.status_code == 200
            assert d2.json()["effective_filters"] == {"source_type": "bdc", "year": 2025, "nature": "all"}
            assert d2.json()["profile"]["art91_yaml_lines"] == []
            assert d2.json()["profile"]["active_tenders"] == []
            assert fetch_mock.await_args_list[-1].kwargs["year"] == 2025
            assert fetch_mock.await_args_list[-1].kwargs["source_type"] == "bdc"
    finally:
        app.dependency_overrides.clear()

    # Shared view HTML/JS parity & zero internal navigation leakage
    from pathlib import Path
    share_html = Path("src/api/templates/pages/radar_share_view.html").read_text(encoding="utf-8")
    share_js = Path("src/api/static/js/pages/radar_share.js").read_text(encoding="utf-8")
    for required_ui in (
        "📅 Activité Mensuelle",
        "💰 Tranches de Montants",
        "⚖️ Répartition selon Nombre de Devis",
        "Familles d'objets observées",
        "📈 Trajectoire Pluriannuelle",
        "🔓 Consultations Ouvertes en Cours",
        "⚖️ Plafonds Art. 91",
        "📜 Historique Contrats",
        "⚔️ Rivaux Directs",
        "switchPeriod(",
        "setAwardSort(",
        "toggleTheme()",
    ):
        assert required_ui in share_html
    for forbidden_ui in (
        "/avis/",
        "/ao/",
        "openBuyerDashboard",
        "openCompetitorDossier",
        "openCatRequestModal",
        "compareWithRival",
        "À auditer",
        "✏️ Catégorie",
        "DB vérifié",
        "suggested_score",
    ):
        assert forbidden_ui not in share_html
        assert forbidden_ui not in share_js


