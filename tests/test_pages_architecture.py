from fastapi.testclient import TestClient
from src.api.main import app


client = TestClient(app)


def test_all_feature_pages_render():
    pages = [
        ("/login", "Bergag Intelligence"),
        ("/profil", "Mon Profil"),
        ("/pipeline", "Pipeline de Suivi"),
        ("/radar", "Radar &amp; Concurrence"),
        ("/tuner", "Swipe &amp; Tune"),
        ("/chiffrage", "Simulateur de Prix"),
        ("/admin/ingestion", "Consultations Actives (BDC)"),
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


def test_ao_detail_page_renders():
    res = client.get("/ao/10001065517")
    assert res.status_code == 200
    assert "Appel d'Offres #10001065517" in res.text
    assert "/static/js/pages/ao_detail.js" in res.text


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
        "/static/js/core/api.js",
        "/static/js/core/store.js",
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
        assert len(res.text) > 0
