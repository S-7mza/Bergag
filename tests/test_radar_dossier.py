"""Tests for Competitor AO/BDC split, Buyer Ligne Budgétaire Art. 91 ranking, and AO award parsing."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
import pytest

from src.models.tender import Award
from src.engine.competitor_radar import CompetitorRadar
from src.engine.buyer_radar import BuyerRadar
from src.ingestion.ao.spider import AoIngestionSpider


def _make_award(
    award_id: int,
    reference: str,
    buyer_name: str,
    title: str,
    winner_name: str,
    amount: float,
    published_at: datetime,
    tender_id: int | None = None,
    compound_ref_key: str = "",
    devis_count: int | None = 3,
) -> Award:
    aw = Award(
        tender_id=tender_id,
        compound_ref_key=compound_ref_key or f"KEY:{award_id}",
        reference=reference,
        buyer_name_raw=buyer_name,
        title_raw=title,
        winner_name=winner_name,
        amount_ttc=Decimal(str(amount)),
        devis_received_count=devis_count,
        status="Attribué",
        published_at=published_at,
    )
    aw.id = award_id
    return aw


@pytest.mark.asyncio
async def test_competitor_ao_vs_bdc_split():
    now_2026 = datetime(2026, 6, 15, tzinfo=timezone.utc)
    mock_session = AsyncMock()

    # 1) get_top_competitors()
    row_top = MagicMock(
        winner_name="TECH MAROC SARL",
        total_wins=3,
        ao_wins=1,
        bdc_wins=2,
        total_awarded_mad=1060000.0,
        ao_total_mad=850000.0,
        bdc_total_mad=210000.0,
        avg_contract_mad=353333.33,
        total_devis=7,
    )
    res_top = MagicMock()
    res_top.all.return_value = [row_top]
    mock_session.execute.return_value = res_top

    radar = CompetitorRadar(mock_session)
    top = await radar.get_top_competitors(limit=10)
    assert len(top) == 1
    assert top[0]["winner_name"] == "TECH MAROC SARL"
    assert top[0]["ao_wins"] == 1
    assert top[0]["bdc_wins"] == 2
    assert top[0]["ao_total_mad"] == 850000.0
    assert top[0]["bdc_total_mad"] == 210000.0

    # 2) get_competitor_profile()
    aw_ao = _make_award(
        1, "AO-10/2026", "Ministère Test",
        "Développement d'une plateforme web et portail IA",
        "TECH MAROC SARL", 850000.0, now_2026, tender_id=9001, compound_ref_key="AO:9001", devis_count=None,
    )
    aw_bdc = _make_award(
        2, "BDC-1/2026", "Commune Alpha",
        "Fourniture de matériel informatique et ordinateurs",
        "TECH MAROC SARL", 120000.0, now_2026, tender_id=None, compound_ref_key="CA:1:2026", devis_count=4,
    )

    res_years = MagicMock()
    res_years.all.return_value = [MagicMock(yr=2026), MagicMock(yr=2025)]

    res_profile = MagicMock()
    res_profile.all.return_value = [(aw_ao, "ao"), (aw_bdc, "bdc")]

    res_est = MagicMock()
    res_est.all.return_value = []

    res_rivals = MagicMock()
    res_rivals.all.return_value = []

    mock_session.execute.side_effect = [res_years, res_profile, res_est, res_rivals]
    dossier = await radar.get_competitor_profile("TECH MAROC SARL", year=2026)

    assert dossier["found"] is True
    assert dossier["years_available"] == [2026, 2025]
    assert dossier["ao_summary"]["count"] == 1
    assert dossier["ao_summary"]["total_mad"] == 850000.0
    assert dossier["bdc_summary"]["count"] == 1
    assert dossier["bdc_summary"]["total_mad"] == 120000.0
    assert dossier["bdc_summary"]["avg_devis"] == 4.0
    assert {w["source_type"] for w in dossier["recent_wins"]} == {"ao", "bdc"}


@pytest.mark.asyncio
async def test_buyer_ligne_budgetaire_and_concentration():
    now_2026 = datetime(2026, 5, 20, tzinfo=timezone.utc)
    mock_session = AsyncMock()

    aw1 = _make_award(1, "1/2026", "Agence Régionale X", "Acquisition d'ordinateurs et serveurs informatiques", "MONOPOLE IT", 180000.0, now_2026, devis_count=2)
    aw2 = _make_award(2, "2/2026", "Agence Régionale X", "Fourniture de routeurs Wi-Fi et switch réseau", "MONOPOLE IT", 150000.0, now_2026, devis_count=1)
    aw3 = _make_award(3, "3/2026", "Agence Régionale X", "Achat d'imprimantes et onduleurs informatique", "MONOPOLE IT", 120000.0, now_2026, devis_count=3)
    aw4 = _make_award(4, "4/2026", "Agence Régionale X", "Travaux d'aménagement et peinture des bureaux", "BATI NORD", 90000.0, now_2026, devis_count=5)
    aw5 = _make_award(5, "5/2026", "Agence Régionale X", "Travaux de réhabilitation et étanchéité", "CLIM SUD", 70000.0, now_2026, devis_count=4)

    res_years = MagicMock()
    res_years.all.return_value = [MagicMock(yr=2026)]

    res_rows = MagicMock()
    res_rows.all.return_value = [(aw1, "bdc"), (aw2, "bdc"), (aw3, "bdc"), (aw4, "bdc"), (aw5, "bdc")]

    res_other = MagicMock()
    res_other.all.return_value = [MagicMock(status="Infructueux", cnt=2)]

    res_active = MagicMock()
    res_active.scalar.return_value = 3

    mock_session.execute.side_effect = [res_years, res_rows, res_other, res_active]
    buyer_radar = BuyerRadar(mock_session)
    dossier = await buyer_radar.get_buyer_dossier(
        "Agence Régionale X",
        year=2026,
        title_hint="Acquisition d'ordinateurs et serveurs informatiques",
    )

    assert dossier["found"] is True
    assert dossier["matching_ligne_label"] == "Matériel IT & Réseaux"
    assert dossier["matching_ligne"] is not None
    assert dossier["matching_ligne"]["competition_verdict"] == "monopoly"
    assert dossier["total_ao_count"] == 0
    assert dossier["ao_concentration"]["distinct_winners_count"] == 0
    assert dossier["lignes_count"] == 2
    assert dossier["total_bdc_count"] == 5
    assert dossier["reconciliation"]["infructueux_count"] == 2
    assert dossier["reconciliation"]["active_tenders_count"] == 3

    line1 = dossier["lignes_budgetaires"][0]
    assert line1["ligne_label"] == "Matériel IT & Réseaux"
    assert line1["exhaustion_pct"] == 90.0
    assert line1["remaining_mad"] == 50000.0
    assert line1["cap_status"] == "critical"
    assert line1["competition_verdict"] == "monopoly"
    assert line1["distinct_winners_count"] == 1
    assert line1["top_winner_name"] == "MONOPOLE IT"
    assert len(line1["bdcs"]) == 3

    line2 = dossier["lignes_budgetaires"][1]
    assert line2["ligne_label"] == "BTP, Travaux & Aménagement"
    assert line2["exhaustion_pct"] == 32.0
    assert line2["competition_verdict"] == "competitive"
    assert line2["distinct_winners_count"] == 2


def test_ao_spider_parses_award_winner_and_amount():
    html = """
    <html><body>
        <div id="ctl0_CONTENU_PAGE_panelObjet">Système d'information géographique</div>
        <div id="ctl0_CONTENU_PAGE_panelAttributaire">Attributaire : GEOMATIQUE MAROC SA</div>
        <div>Montant d'attribution TTC : 1 245 000,00 DH</div>
    </body></html>
    """
    spider = AoIngestionSpider(client=None)
    parsed = spider.parse_ao_detail(html, ref_consultation=55501, org_acronyme="abht")
    assert parsed.get("winner_name") == "GEOMATIQUE MAROC SA"
    assert parsed.get("awarded_amount_mad") == 1245000.0


@pytest.mark.asyncio
async def test_daily_ingestion_volume_endpoint():
    from src.api.routes.batches import get_daily_ingestion_volume

    today = datetime.now(timezone.utc).date()
    mock_session = AsyncMock()
    res_mock = MagicMock()
    res_mock.all.return_value = [
        MagicMock(ingest_day=today, source_type="bdc", cnt=25),
        MagicMock(ingest_day=today, source_type="ao", cnt=4),
    ]
    mock_session.execute.return_value = res_mock

    payload = await get_daily_ingestion_volume(days=14, user=MagicMock(), session=mock_session)
    assert payload["days"] == 14
    assert payload["today"]["bdc"] == 25
    assert payload["today"]["ao"] == 4
    assert payload["today"]["total"] == 29
    assert payload["last_7d"]["total"] == 29
    assert payload["last_14d"]["total"] == 29
    assert len(payload["daily_series"]) == 14
    assert payload["daily_series"][-1]["is_today"] is True


@pytest.mark.asyncio
async def test_ao_awards_radar_includes_placeholder_and_named_winners():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.database.session import get_db_session

    now_2026 = datetime(2026, 7, 1, tzinfo=timezone.utc)
    aw_named = _make_award(
        10, "AO-20/2026", "Ministère Numérique", "Plateforme e-Gov",
        "TECH MAROC SARL", 1450000.0, now_2026, tender_id=1000100001, compound_ref_key="AO:10001", devis_count=None,
    )
    aw_placeholder = _make_award(
        11, "AO-21/2026", "ONEE Branche Eau", "Fourniture compteurs intelligents",
        "Attribué (Voir Avis AO)", 920000.0, now_2026, tender_id=1000100002, compound_ref_key="AO:10002", devis_count=None,
    )

    mock_session = AsyncMock()
    res_mock = MagicMock()
    res_mock.all.return_value = [(aw_named, 1000100001), (aw_placeholder, 1000100002)]
    mock_session.execute.return_value = res_mock

    radar = CompetitorRadar(mock_session)
    ao_data = await radar.get_ao_awards(limit=20)
    assert ao_data["total_count"] == 2
    assert ao_data["total_amount_mad"] == 2370000.0
    assert ao_data["items"][0]["has_named_winner"] is True
    assert ao_data["items"][1]["has_named_winner"] is False

    from src.api.auth import User, get_current_user
    app.dependency_overrides[get_db_session] = lambda: mock_session
    app.dependency_overrides[get_current_user] = lambda: User(
        id="test-admin",
        username="admin",
        email="admin@bergag.ma",
        full_name="Admin Test",
        title="Admin",
        avatar_color="emerald",
        role="admin",
        allowed_profiles=["*"],
        default_profile="it_hardware",
        permissions=["*"],
    )
    client = TestClient(app)
    try:
        api_res = client.get("/api/analytics/ao-awards?limit=20")
        assert api_res.status_code == 200
        assert api_res.json()["total_count"] == 2

        page = client.get("/radar")
        assert page.status_code == 200
        assert "radarFilters.sourceType" in page.text
        assert "marketRadar.aoAwards" in page.text
        assert "selectedBuyer.ao_awards" in page.text
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_ao_spider_parses_attribution_listing_card_and_variants():
    listing_html = """
    <html><body>
        <div class="generalBox">
            <a href="/index.php?page=entreprise.EntrepriseAvisAttribution&refConsultation=88201&orgAcronyme=mef">Voir</a>
            <div class="status p-card">Référence : AO-88/2026</div>
            <div class="p-objet">Objet : Audit cybersécurité SI central</div>
            <div class="a-card">Acheteur public : Ministère des Finances</div>
            <div>Attributaire : CYBERSEC MAROC SARL | Montant d'attribution : 640 000,00 DH</div>
        </div>
    </body></html>
    """
    spider = AoIngestionSpider(client=None)
    cards = spider.parse_ao_listing(listing_html)
    assert len(cards) == 1
    assert cards[0]["ref_consultation"] == 88201
    assert cards[0]["winner_name"] == "CYBERSEC MAROC SARL"
    assert cards[0]["awarded_amount_mad"] == 640000.0

    detail_html = """
    <html><body>
        <div id="ctl0_CONTENU_PAGE_panelObjet">Migration cloud hybride</div>
        <div>Société retenue : CLOUD ATLAS MAROC</div>
        <div>Montant de l'offre retenue : 1 890 000,00 DH</div>
    </body></html>
    """
    parsed_detail = spider.parse_ao_detail(detail_html, ref_consultation=88202, org_acronyme="mef")
    assert parsed_detail.get("winner_name") == "CLOUD ATLAS MAROC"
    assert parsed_detail.get("awarded_amount_mad") == 1890000.0


@pytest.mark.asyncio
async def test_sector_market_overview_and_mobile_radar_ui():
    from fastapi.testclient import TestClient
    from src.api.main import app

    res_rows = MagicMock()
    res_rows.all.return_value = [
        ("Achat de PC portables et switches réseau", Decimal("200000"), "OMNIDATA SA", "ENSA Berrechid"),
        ("Fourniture serveurs firewall et routeurs Wi-Fi", Decimal("300000"), "DISWAY SA", "CHU Rabat"),
        ("Prestation de gardiennage et nettoyage des locaux", Decimal("100000"), "SECURITAS SARL", "ENSA Berrechid"),
    ]
    mock_session = AsyncMock()
    mock_session.execute.return_value = res_rows

    radar = CompetitorRadar(mock_session)
    overview = await radar.get_sector_market_overview(source_type="bdc")

    assert overview["total_awards"] == 3
    assert overview["total_mad"] == 600000.0
    assert overview["avg_ticket_mad"] == 200000.0
    assert overview["distinct_winners"] == 3
    assert overview["distinct_buyers"] == 2
    assert len(overview["sectors"]) == 2
    assert overview["sectors"][0]["nature"] == "Matériel IT & Réseaux"
    assert overview["sectors"][0]["total_mad"] == 500000.0
    assert overview["sectors"][0]["avg_ticket_mad"] == 250000.0
    assert len(overview["catalog"]) == 13  # 'all' + 12 canonical procurement sectors

    client = TestClient(app)
    sectors_res = client.get("/api/analytics/sectors")
    assert sectors_res.status_code == 200
    assert len(sectors_res.json()) == 13

    page_html = client.get("/radar").text
    assert "showHeaderInfo" in page_html
    assert "mobileTab" in page_html
    assert "formatCompactMad" in page_html
    assert "radarFilters.buyerAlert" in page_html
    assert "radarFilters.sortBy" in page_html
    assert "radar-sectors-data" in page_html

    import json, re
    m = re.search(r'<script id="radar-sectors-data" type="application/json">(.*?)</script>', page_html, re.S)
    assert m is not None
    embedded_sectors = json.loads(m.group(1))
    assert len(embedded_sectors) == 13
    assert any("Vidéosurveillance" in s["label"] for s in embedded_sectors)
    assert any("Médical" in s["label"] for s in embedded_sectors)

    radar_js = client.get("/static/js/pages/radar.js").text
    assert "sourceType: 'bdc'" in radar_js
    assert "/api/analytics/sector-overview" in radar_js
    assert "/api/analytics/seasonality" in radar_js
    assert "/api/analytics/sectors" in radar_js

    # Verify sectors are loaded dynamically from src/profiles/configs/*.yaml (not hardcoded)
    from src.engine.competitor_radar import get_radar_sector_catalog
    from src.profiles.loader import load_all_profiles

    all_profiles = load_all_profiles()
    assert len(all_profiles) >= 13
    yaml_catalog = get_radar_sector_catalog()
    assert len(yaml_catalog) == 12
    assert all(sec["keywords"] and sec["label"] and sec["short_label"] for sec in yaml_catalog)
    assert all(sec["slug"] != "special_ai_hybrid" for sec in yaml_catalog)




