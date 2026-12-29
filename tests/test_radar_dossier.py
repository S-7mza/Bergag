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
async def test_ao_non_company_criterion_phrase_rejected_from_companies():
    from src.ingestion.utils import is_non_company_winner

    bad_phrase = "L’offre financière économiquement la plus avantageuse"
    assert is_non_company_winner(bad_phrase) is True
    assert is_non_company_winner("L'offre la moins disante") is True
    assert is_non_company_winner("GEOMATIQUE MAROC SA") is False

    # Spider must never capture attribution criteria text into winner_name
    html = """
    <html><body>
        <div id="ctl0_CONTENU_PAGE_panelObjet">Système d'information</div>
        <div id="ctl0_CONTENU_PAGE_modeAttributaire">L’offre financière économiquement la plus avantageuse</div>
    </body></html>
    """
    spider = AoIngestionSpider(client=None)
    parsed = spider.parse_ao_detail(html, ref_consultation=55502, org_acronyme="mef")
    assert not parsed.get("winner_name")

    # CompetitorRadar must exclude non-company criteria from company rankings & profile dossiers
    mock_session = AsyncMock()
    res_mock = MagicMock()
    res_mock.all.return_value = [
        MagicMock(
            winner_name=bad_phrase,
            total_wins=7,
            ao_wins=7,
            bdc_wins=0,
            total_awarded_mad=0.0,
            ao_total_mad=0.0,
            bdc_total_mad=0.0,
            avg_contract_mad=0.0,
            total_devis=0,
        ),
        MagicMock(
            winner_name="OMNIDATA MAROC SA",
            total_wins=3,
            ao_wins=3,
            bdc_wins=0,
            total_awarded_mad=2500000.0,
            ao_total_mad=2500000.0,
            bdc_total_mad=0.0,
            avg_contract_mad=833333.33,
            total_devis=0,
        ),
    ]
    mock_session.execute.return_value = res_mock

    radar = CompetitorRadar(mock_session)
    top = await radar.get_top_competitors(source_type="ao", limit=10)
    assert [c["winner_name"] for c in top] == ["OMNIDATA MAROC SA"]
    compiled_params = " ".join(str(v).lower() for v in mock_session.execute.call_args_list[0][0][0].compile().params.values())
    assert "%plus avantageuse%" in compiled_params

    profile = await radar.get_competitor_profile(bad_phrase)
    assert profile["found"] is False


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
        assert "setContractScope('bdc')" in page.text
        assert "setContractScope('ao')" in page.text
        assert "setContractScope('all')" in page.text
        assert "formatCountFr(" in page.text
        assert 'id="radar-source-type"' not in page.text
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
    assert len(overview["catalog"]) == 20  # 'all' + 19 canonical procurement sectors

    client = TestClient(app)
    sectors_res = client.get("/api/analytics/sectors")
    assert sectors_res.status_code == 200
    assert len(sectors_res.json()) == 20

    page_html = client.get("/radar").text
    assert "oppActiveTooltip" in page_html
    assert "kpiTooltipText" in page_html
    assert "mobileTab" in page_html
    assert "formatCompactMad" in page_html
    assert "radarFilters.buyerAlert" in page_html
    assert "radarFilters.sortBy" in page_html
    assert "radar-sectors-data" in page_html

    import json, re
    m = re.search(r'<script id="radar-sectors-data" type="application/json">(.*?)</script>', page_html, re.S)
    assert m is not None
    embedded_sectors = json.loads(m.group(1))
    assert len(embedded_sectors) == 20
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
    assert len(yaml_catalog) == 19
    assert all(sec["keywords"] and sec["label"] and sec["short_label"] for sec in yaml_catalog)
    assert all(sec["slug"] != "special_ai_hybrid" for sec in yaml_catalog)


@pytest.mark.asyncio
async def test_buyer_radar_seasonality_scoped_by_sector():
    mock_session = AsyncMock()
    row_may = MagicMock(month=5, awards_count=6, monthly_mad=480000.0, avg_devis=2.0, unique_buyers=4)
    row_nov = MagicMock(month=11, awards_count=10, monthly_mad=1400000.0, avg_devis=2.5, unique_buyers=7)
    row_dec = MagicMock(month=12, awards_count=12, monthly_mad=1600000.0, avg_devis=5.0, unique_buyers=8)
    res_season = MagicMock()
    res_season.all.return_value = [row_may, row_nov, row_dec]
    mock_session.execute.return_value = res_season

    radar = BuyerRadar(mock_session)
    res = await radar.get_seasonality_radar(nature="Matériel IT & Réseaux", source_type="bdc")

    assert len(res["monthly_distribution"]) == 12
    assert res["peak_month"] == 12
    assert res["sweet_spot_month"] == 11  # 1.4M / 2.5 = 560k > 1.6M / 5.0 = 320k
    assert res["q4_concentration_pct"] == 86.2
    assert "Matériel IT & Réseaux" in res["seasonality_insight"]
    nov_entry = next(m for m in res["monthly_distribution"] if m["month"] == 11)
    assert nov_entry["avg_devis"] == 2.5
    assert nov_entry["unique_buyers"] == 7


@pytest.mark.asyncio
async def test_buyer_radar_seasonality_handles_postgres_decimal_avg_devis():
    from decimal import Decimal

    mock_session = AsyncMock()
    # PostgreSQL asyncpg returns Decimal for AVG(devis_received_count) & SUM(amount_ttc)
    row_mar = MagicMock(
        month=3,
        awards_count=12,
        monthly_mad=Decimal("900000.00"),
        avg_devis=Decimal("2.000000"),
        unique_buyers=6,
    )
    row_dec = MagicMock(
        month=12,
        awards_count=10,
        monthly_mad=Decimal("1000000.00"),
        avg_devis=Decimal("10.000000"),
        unique_buyers=5,
    )
    res_season = MagicMock()
    res_season.all.return_value = [row_mar, row_dec]
    mock_session.execute.return_value = res_season

    radar = BuyerRadar(mock_session)
    res = await radar.get_seasonality_radar(source_type="bdc")

    mar_entry = next(m for m in res["monthly_distribution"] if m["month"] == 3)
    assert mar_entry["avg_devis"] == 2.0
    assert res["peak_month"] == 12
    assert res["sweet_spot_month"] == 3  # 900k / 2.0 = 450k > 1M / 10.0 = 100k
    assert res["covered_months"] == 2
    assert res["q4_awards_pct"] == pytest.approx(45.5, abs=0.1)


@pytest.mark.asyncio
async def test_buyer_radar_seasonality_publication_basis_and_normalized_coverage():
    mock_session = AsyncMock()
    # Jan has 50 awards in just 2 active days (partial backfill -> 25/day), Dec has 300 in 30 active days (10/day)
    row_jan = MagicMock(
        month=1,
        awards_count=50,
        monthly_mad=500000.0,
        avg_devis=3.0,
        unique_buyers=20,
        active_days=2,
    )
    row_dec = MagicMock(
        month=12,
        awards_count=300,
        monthly_mad=3000000.0,
        avg_devis=5.0,
        unique_buyers=80,
        active_days=30,
    )
    res_season = MagicMock()
    res_season.all.return_value = [row_jan, row_dec]
    mock_session.execute.return_value = res_season

    radar = BuyerRadar(mock_session)
    res = await radar.get_seasonality_radar(
        nature="Matériel IT & Réseaux",
        year=2026,
        source_type="ao",
        date_basis="publication",
    )

    executed_stmt = mock_session.execute.call_args[0][0]
    compiled_sql = str(executed_stmt).lower()
    assert "tenders.published_at" in compiled_sql
    assert res["date_basis"] == "publication"
    assert len(res["monthly_distribution"]) == 12

    jan = next(m for m in res["monthly_distribution"] if m["month"] == 1)
    dec = next(m for m in res["monthly_distribution"] if m["month"] == 12)
    assert jan["active_days"] == 2
    assert jan["day_coverage_pct"] == pytest.approx(6.5, abs=0.1)  # 2 / 31
    assert jan["awards_per_day"] == 25.0
    assert jan["avg_ticket_mad"] == 10000.0
    assert dec["active_days"] == 30
    assert dec["day_coverage_pct"] == pytest.approx(96.8, abs=0.1)  # 30 / 31
    assert dec["awards_per_day"] == 10.0

    # Raw count is Q4-heavy (300/350 = 85.7%), while normalized daily pace reveals Jan's 25/j vs Dec's 10/j (28.6%)
    assert res["q4_awards_pct"] == pytest.approx(85.7, abs=0.1)
    assert res["q4_normalized_count_pct"] == pytest.approx(28.6, abs=0.1)
    assert "Publication (tenders)" in res["seasonality_insight"]


@pytest.mark.asyncio
async def test_radar_pg_sector_agg_fast_path_and_clean_sector_filter():
    from src.engine.competitor_radar import build_nature_filter_expr

    # Pure index-friendly sector_slug filter when no NULL fallback is needed
    pure_expr = build_nature_filter_expr("Software, Web & Data / IA", include_legacy_fallback=False)
    pure_sql = str(pure_expr).lower()
    assert "awards.sector_slug =" in pure_sql
    assert "title_raw" not in pure_sql

    # PostgreSQL SQL-side aggregate path in get_sector_market_overview
    mock_pg_session = AsyncMock()
    mock_bind = MagicMock()
    mock_bind.dialect.name = "postgresql"
    mock_pg_session.get_bind = MagicMock(return_value=mock_bind)

    res_monthly = MagicMock()
    res_monthly.all.return_value = [
        MagicMock(
            sector_slug="software_data", mo=5, cnt=4,
            sum_mad=Decimal("400000"), priced_cnt=4, sum_devis=8, cnt_devis=4,
        ),
        MagicMock(
            sector_slug="software_data", mo=11, cnt=6,
            sum_mad=Decimal("900000"), priced_cnt=6, sum_devis=18, cnt_devis=6,
        ),
    ]
    res_distinct = MagicMock()
    res_distinct.all.return_value = [
        MagicMock(sector_slug="software_data", dw=5, db=3),
    ]
    res_global = MagicMock()
    res_global.first.return_value = MagicMock(dw=5, db=3, null_slugs=0)

    mock_pg_session.execute.side_effect = [res_monthly, res_distinct, res_global]

    radar = CompetitorRadar(mock_pg_session)
    overview = await radar.get_sector_market_overview(source_type="bdc")

    assert mock_pg_session.execute.call_count == 3  # no raw full-table row scan
    assert overview["total_awards"] == 10
    assert overview["total_mad"] == 1300000.0
    assert overview["avg_ticket_mad"] == 130000.0
    assert overview["avg_devis"] == 2.6
    assert overview["distinct_winners"] == 5
    assert overview["distinct_buyers"] == 3
    assert len(overview["sectors"]) == 1
    sec = overview["sectors"][0]
    assert sec["nature"] == "Software, Web & Data / IA"
    assert sec["peak_month"] == 11
    assert sec["sweet_spot_month"] == 11
    assert sec["q4_share_pct"] == pytest.approx(69.2, abs=0.1)


@pytest.mark.asyncio
async def test_competitor_dashboard_decision_analytics_and_sector_scope():
    mock_session = AsyncMock()

    aw1 = _make_award(
        10, "BDC-10/2025", "Ministère IT",
        "Acquisition ordinateurs portables et serveurs",
        "OMNIDATA SA", 200000.0, datetime(2025, 4, 10, tzinfo=timezone.utc),
        tender_id=8001, compound_ref_key="CA:10:2025", devis_count=1,
    )
    aw2 = _make_award(
        11, "BDC-11/2026", "CHU Rabat",
        "Fourniture switches réseau et routeurs Wi-Fi",
        "OMNIDATA SA", 260000.0, datetime(2026, 3, 12, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:11:2026", devis_count=2,
    )
    aw3 = _make_award(
        12, "BDC-12/2026", "ENSA Berrechid",
        "Fourniture PC bureautique et imprimantes réseau",
        "OMNIDATA SA", 100000.0, datetime(2026, 5, 18, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:12:2026", devis_count=6,
    )
    # Out-of-sector award filtered out when nature="Matériel IT & Réseaux"
    aw_other = _make_award(
        13, "BDC-13/2026", "Commune Z",
        "Prestation de nettoyage et gardiennage",
        "OMNIDATA SA", 90000.0, datetime(2026, 5, 20, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:13:2026", devis_count=3,
    )

    rival_it = _make_award(
        20, "BDC-20/2026", "CHU Rabat",
        "Achat ordinateurs portables et écrans",
        "DISWAY SA", 180000.0, datetime(2026, 4, 2, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:20:2026", devis_count=2,
    )
    rival_btp = _make_award(
        21, "BDC-21/2026", "CHU Rabat",
        "Travaux de peinture et réhabilitation",
        "BATI PRO SARL", 350000.0, datetime(2026, 4, 5, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:21:2026", devis_count=3,
    )

    res_years = MagicMock()
    res_years.all.return_value = [MagicMock(yr=2026), MagicMock(yr=2025)]
    res_profile = MagicMock()
    res_profile.all.return_value = [(aw1, "bdc"), (aw2, "bdc"), (aw3, "bdc")]
    res_rivals = MagicMock()
    res_rivals.all.return_value = [(rival_it, "bdc"), (rival_btp, "bdc")]

    mock_session.execute.side_effect = [res_years, res_profile, res_rivals]
    radar = CompetitorRadar(mock_session)
    dossier = await radar.get_competitor_profile("OMNIDATA SA", nature="Matériel IT & Réseaux")

    # Verify SQL WHERE included sector keyword filter on the profile query
    profile_stmt_sql = str(mock_session.execute.call_args_list[1].args[0]).lower()
    assert "lower(awards.title_raw) like" in profile_stmt_sql

    assert dossier["found"] is True
    assert dossier["total_recorded_wins"] == 3
    assert dossier["yearly_trend"]["yoy_delta_pct"] == 80.0  # 360k vs 200k
    assert dossier["yearly_trend"]["momentum"] == "growing"
    brackets = {b["key"]: b for b in dossier["devis_price_brackets"]}
    assert brackets["low"]["count"] == 2
    assert brackets["high"]["count"] == 1
    assert dossier["price_compression_pct"] is not None and dossier["price_compression_pct"] < 0

    rivals = dossier["rivals_summary"]
    assert rivals[0]["winner_name"] == "DISWAY SA"
    assert rivals[0]["same_sector"] is True
    assert rivals[1]["winner_name"] == "BATI PRO SARL"
    assert rivals[1]["same_sector"] is False


def test_radar_before_sales_endpoints_and_ui_markers():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.database.session import get_db_session
    from src.api.auth import User, get_current_user

    aw_a = _make_award(
        31, "BDC-31/2026", "CHU Rabat",
        "Acquisition caméras de vidéosurveillance IP et NVR",
        "ALPHA SEC SARL", 180000.0, datetime(2026, 11, 5, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:31:2026", devis_count=2,
    )
    aw_b = _make_award(
        32, "BDC-32/2026", "CHU Rabat",
        "Installation système de vidéosurveillance CCTV",
        "BETA CAM SARL", 220000.0, datetime(2026, 11, 8, tzinfo=timezone.utc),
        tender_id=None, compound_ref_key="CA:32:2026", devis_count=4,
    )

    class _FakeSession:
        def __init__(self, mode: str):
            self.mode = mode
            self.call_idx = 0

        async def execute(self, stmt):
            res = MagicMock()
            if self.mode == "seasonality":
                res.all.return_value = [
                    MagicMock(month=11, awards_count=4, monthly_mad=400000.0, avg_devis=2.5, unique_buyers=2)
                ]
            elif self.mode == "matrix":
                res.all.return_value = [
                    ("Achat caméras vidéosurveillance IP", Decimal("180000"), "ALPHA SEC SARL", "CHU Rabat", datetime(2026, 11, 5, tzinfo=timezone.utc), 2),
                    ("Installation vidéosurveillance CCTV", Decimal("220000"), "BETA CAM SARL", "CHU Rabat", datetime(2026, 11, 8, tzinfo=timezone.utc), 4),
                ]
            elif self.mode == "compare":
                # Two sequential get_competitor_profile calls (neither has tender_id so 3 executes each: years, profile, rivals)
                idx = self.call_idx % 3
                is_first = self.call_idx < 3
                self.call_idx += 1
                if idx == 0:
                    res.all.return_value = [MagicMock(yr=2026)]
                elif idx == 1:
                    res.all.return_value = [(aw_a if is_first else aw_b, "bdc")]
                else:
                    res.all.return_value = []
            return res

    fake_user = User(
        id="1",
        email="analyst@bergag.ma",
        full_name="Analyst",
        title="Before-Sales",
        role="analyst",
        avatar_color="#6366f1",
        permissions=["view:radar"],
        is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: fake_user

    try:
        app.dependency_overrides[get_db_session] = lambda: _FakeSession("seasonality")
        client = TestClient(app)
        s_res = client.get("/api/analytics/seasonality?nature=Vidéosurveillance&source_type=bdc")
        assert s_res.status_code == 200
        s_json = s_res.json()
        assert len(s_json["monthly_distribution"]) == 12
        assert s_json["sweet_spot_month"] == 11

        app.dependency_overrides[get_db_session] = lambda: _FakeSession("matrix")
        m_res = client.get("/api/analytics/seasonality-by-sector?source_type=bdc")
        assert m_res.status_code == 200
        m_json = m_res.json()
        assert len(m_json["sectors"]) == 1
        assert m_json["sectors"][0]["peak_month"] == 11
        assert len(m_json["sectors"][0]["monthly_shares"]) == 12
        assert m_json["sectors"][0]["avg_devis"] == 3.0

        app.dependency_overrides[get_db_session] = lambda: _FakeSession("compare")
        c_res = client.get("/api/analytics/competitors-compare?winner_a=ALPHA%20SEC%20SARL&winner_b=BETA%20CAM%20SARL")
        assert c_res.status_code == 200
        c_json = c_res.json()
        assert c_json["winner_a"]["winner_name"] == "ALPHA SEC SARL"
        assert c_json["winner_b"]["winner_name"] == "BETA CAM SARL"
        assert len(c_json["shared_buyers"]) == 1
        assert c_json["shared_buyers"][0]["buyer"] == "CHU Rabat"
        assert c_json["median_gap_pct"] == 22.2

        radar_html = client.get("/radar").text
        for marker in [
            "Décision de la semaine",
            "Classement des niches",
            "Saisonnalité budgétaire (12 mois)",
            "compareWithRival(",
            "Répartition selon Nombre de Devis",
            "Trajectoire Pluriannuelle",
            "Comparatif Direct",
            "Attribution",
            "Publication",
            "Moyenne par marché",
        ]:
            assert marker in radar_html

        radar_js = client.get("/static/js/pages/radar.js").text
        assert "/api/analytics/competitors-compare" in radar_js
        assert "applyQuestionPreset" in radar_js
        assert "compareWithRival" in radar_js
        assert "seasonalityDateBasis" in radar_js
        assert "fetchSeasonalityOnly" in radar_js
    finally:
        app.dependency_overrides.clear()


def test_radar_browser_history_navigation_support():
    """Radar pushes filter/tab/dossier state onto browser history and restores on popstate."""
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.auth import User, get_current_user

    fake_user = User(
        id="1",
        email="analyst@bergag.ma",
        full_name="Analyst",
        title="Before-Sales",
        role="analyst",
        avatar_color="#6366f1",
        permissions=["view:radar"],
        is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: fake_user
    try:
        client = TestClient(app)
        radar_html = client.get("/radar").text
        for marker in [
            "/static/js/pages/radar.js?v=20261219a",
            "radar-sticky-bar",
            "oppFilterSheetOpen",
            "art91InfoOpen",
            "profileSheetOpen",
            "id=\"radar-profile-pill-btn\"",
            "id=\"radar-sector-dropdown-btn\"",
            "Décision de la semaine",
            "Classement des niches",
            "Carte des niches",
            "setMobileTab('buyers')",
            "setMobileTab('competitors')",
            "setMobileTab('market')",
            "backToRadarLists()",
            "setCompanySubTab('wins')",
            "setBuyerSubTab('art91')",
            "setBuyerSubTab('contracts')",
            "setSegSubTab('companies')",
        ]:
            assert marker in radar_html

        pipeline_html = client.get("/pipeline").text
        assert "radar-sticky-bar" not in pipeline_html

        radar_js = client.get("/static/js/pages/radar.js").text
        for js_marker in [
            "window.history.pushState",
            "window.history.replaceState",
            "addEventListener('popstate'",
            "handlePopState()",
            "_buildRadarUrlParams()",
            "_buildRadarCleanPath()",
            "_parseCleanRadarPath()",
            "_applyUrlParams(",
            "_restoringHistory",
            "preserveSubFilters",
            "'b_sub'",
            "'c_sub'",
            "'s_sub'",
            "'sort_by'",
            "'alert'",
            "'period'",
            "mobileTab: 'market'",
            "buyerParams.set('months'",
            "activeMarketKpis()",
            "marketCr3ConcentrationPct()",
            "/api/analytics/active-buyers",
        ]:
            assert js_marker in radar_js

        # Verify 12-month seasonality bar chart places absolute value above bar (before monthShortLabel)
        lbl_idx = radar_html.index('x-text="seasonalitySubLabel(m)"')
        bar_idx = radar_html.index('height:\' + seasonalityBarHeight(m)')
        mon_idx = radar_html.index('x-text="monthShortLabel(m.month)"', bar_idx)
        assert lbl_idx < bar_idx < mon_idx
        assert "formatBarAbsoluteValue(" in radar_js
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_market_overview_median_iqr_devis_coverage_and_months_sync():
    """Verify _finalize_sector_overview computes median/P25/P75/devis coverage and BuyerRadar accepts months."""
    mock_session = AsyncMock()
    rows = [
        ("Acquisition serveurs rack Dell", 100000.0, "ALPHA SARL", "CHU Rabat", datetime(2026, 2, 10, tzinfo=timezone.utc), 2, "it_hardware"),
        ("Acquisition switches réseau Cisco", 200000.0, "BETA SARL", "CHU Casa", datetime(2026, 3, 12, tzinfo=timezone.utc), 4, "it_hardware"),
        ("Acquisition PC portables", 300000.0, "GAMMA SARL", "CHU Fes", datetime(2026, 4, 15, tzinfo=timezone.utc), None, "it_hardware"),
        ("Acquisition stations travail", 400000.0, "ALPHA SARL", "CHU Tanger", datetime(2026, 5, 20, tzinfo=timezone.utc), 6, "it_hardware"),
    ]
    res_rows = MagicMock()
    res_rows.all.return_value = rows
    mock_session.execute.return_value = res_rows

    radar = CompetitorRadar(mock_session)
    ov = await radar.get_sector_market_overview(source_type="bdc")
    assert ov["total_awards"] == 4
    assert ov["priced_awards"] == 4
    assert ov["priced_ratio_pct"] == 100.0
    assert ov["avg_ticket_mad"] == 250000.0
    assert ov["median_ticket_mad"] == 250000.0
    assert ov["p25_ticket_mad"] == 175000.0
    assert ov["p75_ticket_mad"] == 325000.0
    assert ov["avg_devis"] == 4.0
    assert ov["devis_sample_count"] == 3
    assert ov["devis_coverage_pct"] == 75.0
    assert ov["sectors"][0]["median_ticket_mad"] == 250000.0
    assert ov["sectors"][0]["devis_coverage_pct"] == 75.0

    # Verify BuyerRadar.get_buyer_spending_velocity & get_seasonality_radar accept months cleanly
    buyer_res = MagicMock()
    buyer_res.all.return_value = []
    mock_buyer_sess = AsyncMock()
    mock_buyer_sess.execute.return_value = buyer_res
    br = BuyerRadar(mock_buyer_sess)
    assert await br.get_buyer_spending_velocity(months=3, source_type="bdc") == []
    s = await br.get_seasonality_radar(months=6, source_type="bdc")
    assert s["is_filtered_empty"] is True


@pytest.mark.asyncio
async def test_active_target_buyers_engine_and_route():
    """Verify Top 5 Acheteurs à cibler ranks buyers by active open tenders & routes cleanly."""
    from datetime import timedelta
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    soon = datetime.now(timezone.utc) + timedelta(hours=18)
    active_rows = [
        SimpleNamespace(
            buyer_name="CHU IBN SINA RABAT",
            active_count=3,
            active_bdc_count=2,
            active_ao_count=1,
            urgent_count=1,
            next_deadline_at=soon,
            sample_title="Acquisition de licences logiciel cybersécurité",
        )
    ]
    hist_rows = [
        SimpleNamespace(
            buyer_name_raw="CHU IBN SINA RABAT",
            hist_cnt=14,
            hist_mad=1250000.0,
        )
    ]

    res1 = MagicMock()
    res1.all.return_value = active_rows
    res2 = MagicMock()
    res2.all.return_value = hist_rows

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res1, res2]

    br = BuyerRadar(mock_session)
    out = await br.get_active_target_buyers(
        source_type="all",
        nature="Software & IA",
        title_keyword="cybersécurité",
        limit=5,
    )
    assert len(out) == 1
    assert out[0]["buyer_name"] == "CHU IBN SINA RABAT"
    assert out[0]["active_count"] == 3
    assert out[0]["active_bdc_count"] == 2
    assert out[0]["active_ao_count"] == 1
    assert out[0]["urgent_count"] == 1
    assert out[0]["hours_left"] is not None and out[0]["hours_left"] <= 18
    assert out[0]["historical_awards_count"] == 14
    assert out[0]["historical_mad"] == 1250000.0

    # Verify the first query strictly targets Tender active status & future deadline
    first_stmt_sql = str(mock_session.execute.call_args_list[0].args[0])
    assert "tenders.status" in first_stmt_sql
    assert "tenders.deadline_at" in first_stmt_sql

    # Verify HTTP /api/analytics/active-buyers is not shadowed by /buyers/{buyer_name:path}
    r1 = MagicMock()
    r1.all.return_value = active_rows
    r2 = MagicMock()
    r2.all.return_value = hist_rows
    route_sess = AsyncMock()
    route_sess.execute.side_effect = [r1, r2]

    fake_user = User(
        id="1",
        email="analyst@bergag.ma",
        full_name="Analyst",
        title="Before-Sales",
        role="analyst",
        avatar_color="#6366f1",
        permissions=["view:radar"],
        is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[get_db_session] = lambda: route_sess
    try:
        client = TestClient(app)
        resp = client.get("/api/analytics/active-buyers?source_type=all&limit=5")
        assert resp.status_code == 200
        payload = resp.json()
        assert isinstance(payload, list)
        assert len(payload) == 1
        assert payload[0]["buyer_name"] == "CHU IBN SINA RABAT"
        assert payload[0]["active_count"] == 3
    finally:
        app.dependency_overrides.clear()


def test_radar_default_profile_endpoint_and_deduped_filters_popup():
    """Verifies PATCH /api/auth/me/default-profile + unified profile picker & deduped Filtres Radar popup."""
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    fake_sess = AsyncMock()
    r_none = MagicMock()
    r_none.scalar_one_or_none.return_value = None
    fake_sess.execute.return_value = r_none

    restricted_user = User(
        id="99",
        email="restricted_radar@bergag.ma",
        full_name="Analyst Restricted",
        title="Before-Sales",
        role="analyst",
        avatar_color="#10b981",
        permissions=["radar:view_all"],
        is_active=True,
        default_profile="it_hardware",
        allowed_profiles=["it_hardware", "special_ai_hybrid"],
    )

    app.dependency_overrides[get_current_user] = lambda: restricted_user
    app.dependency_overrides[get_db_session] = lambda: fake_sess
    try:
        client = TestClient(app)

        # 1) Valid update to allowed profile works & returns updated user + profile_name
        res_ok = client.patch(
            "/api/auth/me/default-profile",
            json={"default_profile": "special_ai_hybrid"},
        )
        assert res_ok.status_code == 200
        d_ok = res_ok.json()
        assert d_ok["success"] is True
        assert d_ok["default_profile"] == "special_ai_hybrid"
        assert "Solutions Numériques" in d_ok["profile_name"]
        assert d_ok["user"]["default_profile"] == "special_ai_hybrid"

        # 2) Unauthorized profile (not in allowed_profiles) returns 403
        res_403 = client.patch(
            "/api/auth/me/default-profile",
            json={"default_profile": "btp_construction"},
        )
        assert res_403.status_code == 403

        # 3) Nonexistent profile returns 404
        res_404 = client.patch(
            "/api/auth/me/default-profile",
            json={"default_profile": "nonexistent_sector_xyz"},
        )
        assert res_404.status_code == 404

        # 4) Verify Radar UI: same mobile+desktop header as Home with attached sector bar below </header>,
        #    desktop profile dropdown between Brand and Bell, Art. 91 "+" popup indicator, and deduped Filtres Observatoire.
        html = client.get("/radar").text
        hdr_start = html.index("<header")
        hdr_end = html.index("</header>")
        assert 'hidden md:block' not in html[:hdr_start]
        brand_pos = html.index("Portail Marocain des Marchés Publics", hdr_start, hdr_end)
        prof_btn_pos = html.index('id="radar-sector-dropdown-btn"', hdr_start, hdr_end)
        bell_pos = html.index("bergag-bell-btn", hdr_start, hdr_end)
        assert brand_pos < prof_btn_pos < bell_pos

        # Attached mobile sector bar sits directly after </header>
        mob_sec_pos = html.index('id="radar-profile-pill-btn"')
        assert hdr_end < mob_sec_pos < html.index("<main")

        flt_start = html.index('aria-label="Filtres Observatoire"')
        flt_end = html.index('aria-label="Qualité des données Observatoire"')
        flt_block = html[flt_start:flt_end]
        assert "Ou fenêtre glissante (tous onglets)" in flt_block
        assert "setRadarWindow(w)" in flt_block
        assert "Changer le secteur principal" not in flt_block
        assert "Rechercher une société ou un acheteur" not in flt_block
        assert "BDC (Bons de commande)" not in flt_block
        assert 'aria-label="Indicateur de suivi du seuil réglementaire Art. 91"' in html
        assert "art91InfoOpen = true" in html

        radar_js = client.get("/static/js/pages/radar.js").text
        for marker in [
            "setPrincipalProfile(",
            "selectRadarProfile(",
            "setRadarWindow(",
            "params.set('profile_id'",
            "period === '24m'",
            "setDefaultProfile(",
        ]:
            assert marker in radar_js

        store_js = client.get("/static/js/core/store.js").text
        assert "/api/auth/me/default-profile" in store_js
        assert "setDefaultProfile(" in store_js
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_radar_background_prewarm_client_and_server_cache(monkeypatch):
    """Verifies site-entry background prewarming in pwa.js/radar.js and server-side prewarm_radar_analytics_caches."""
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.routes import analytics as analytics_mod
    import src.core.redis_bus as redis_bus

    # 1) Server-side prewarm populates Redis keys cleanly without failing on single slots
    written_cache = {}

    async def fake_get_cached_json(key):
        return written_cache.get(key)

    async def fake_set_cached_json(key, payload, ttl_seconds=300):
        written_cache[key] = (payload, ttl_seconds)

    monkeypatch.setattr(redis_bus, "get_cached_json", fake_get_cached_json)
    monkeypatch.setattr(redis_bus, "set_cached_json", fake_set_cached_json)

    comp_inst = MagicMock()
    comp_inst.get_top_competitors = AsyncMock(return_value=[{"winner_name": "DISWAY", "total_wins": 5}])
    comp_inst.get_sector_market_overview = AsyncMock(return_value={"sectors": [{"nature": "IT"}], "total_awards": 10})
    comp_inst.get_data_quality = AsyncMock(return_value={"trust_score": 92.0, "total_awards": 10})

    buyer_inst = MagicMock()
    buyer_inst.get_buyer_spending_velocity = AsyncMock(return_value=[{"buyer_name": "CHU Rabat", "bdc_count": 3}])
    buyer_inst.get_seasonality_radar = AsyncMock(return_value={"monthly_distribution": [], "date_basis": "award"})
    buyer_inst.get_active_target_buyers = AsyncMock(return_value=[{"buyer_name": "CHU Rabat", "active_count": 2}])

    monkeypatch.setattr(analytics_mod, "CompetitorRadar", lambda sess: comp_inst)
    monkeypatch.setattr(analytics_mod, "BuyerRadar", lambda sess: buyer_inst)

    radar_ep = await redis_bus.get_radar_cache_epoch()
    warmed_count = await analytics_mod.prewarm_radar_analytics_caches(
        AsyncMock(),
        source_types=("bdc",),
        prewarm_dossiers=False,
        prewarm_segmentation=False,
    )
    assert warmed_count == 6
    assert f"bergag:radar:e:{radar_ep}:comp:v3:30:0:::::amount::bdc" in written_cache
    assert f"bergag:radar:e:{radar_ep}:buyers:v4::::::all:30:bdc" in written_cache
    assert f"bergag:radar:e:{radar_ep}:sectors:v3::::::bdc" in written_cache
    assert f"bergag:radar:e:{radar_ep}:seasonality:v4::::::bdc:award" in written_cache
    assert f"bergag:radar:e:{radar_ep}:active-buyers:v1:bdc::::5" in written_cache
    assert f"bergag:radar:e:{radar_ep}:data-quality:v3:bdc" in written_cache
    assert "data_trust" in written_cache[f"bergag:radar:e:{radar_ep}:sectors:v3::::::bdc"][0]

    # 2) Client-side pwa.js + radar.js share identical SWR localStorage keys & schedule on site entry
    client = TestClient(app)
    pwa_js = client.get("/static/js/core/pwa.js").text
    for marker in [
        "scheduleRadarPrewarm(",
        "prewarmRadarData(",
        "_resolveRadarEligibility(",
        "bergag_radar_opp_cache_v1",
        "bergag_radar_opp_last_v2",
        "bergag_radar_market_cache_v1",
        "bergag_radar_profiles_v1",
        "/api/radar/opportunities?type=bdc&mode=rolling&window=12&level=segment",
        "/api/analytics/competitors?limit=30&page=1&source_type=bdc&sort_by=amount",
        "/api/analytics/buyers?alert=all&source_type=bdc&limit=30",
        "/api/analytics/sector-overview?source_type=bdc",
        "/api/analytics/seasonality?source_type=bdc&date_basis=award",
        "/api/analytics/active-buyers?source_type=bdc&limit=5",
        "/api/analytics/data-quality?source_type=bdc",
        "['admin', 'analyst'].includes(role)",
    ]:
        assert marker in pwa_js

    radar_js = client.get("/static/js/pages/radar.js").text
    for marker in [
        "_buildMarketLocalCacheKey()",
        "_getLocalMarketCache(",
        "_saveLocalMarketCache(",
        "_applyMarketSnapshot(",
        "bergag_radar_market_cache_v1",
        "bergag_radar_profiles_v1",
    ]:
        assert marker in radar_js

    api_js = client.get("/static/js/core/api.js").text
    assert "'bergag_radar_'" in api_js


@pytest.mark.asyncio
async def test_buyer_matching_art91_resolves_annexe4_across_radar_sectors():
    """
    Regression test for BDC #437825: a SaaS/AI software title whose official portal
    prestation_type is `annexe4_fourn_it_logiciels` must match buyer awards in that
    Annexe 4 legal line even when the radar sector labels differ
    ('Software, Web & Data / IA' vs 'Matériel IT & Réseaux').
    """
    now_2026 = datetime(2026, 11, 25, tzinfo=timezone.utc)
    mock_session = AsyncMock()

    aw1 = _make_award(
        1,
        "001/2026",
        "FACULTE D'ECONOMIE ET DE GESTION DE SAFI",
        "Achat de matériel informatique pour la Faculté d'Economie et de Gestion de Safi",
        "IT SELLER A",
        142440.0,
        now_2026,
        devis_count=2,
    )
    aw1.legal_nature_code = "annexe4_fourn_it_logiciels"
    aw1.legal_nature_source = "portal"
    aw1.sector_slug = "it_hardware"

    aw2 = _make_award(
        2,
        "002/2026",
        "FACULTE D'ECONOMIE ET DE GESTION DE SAFI",
        "Achat de matériel de bureau pour la Faculté d'Economie et de Gestion de Safi",
        "IT SELLER B",
        160560.0,
        now_2026,
        devis_count=3,
    )
    aw2.legal_nature_code = "annexe4_fourn_it_logiciels"
    aw2.legal_nature_source = "db"
    aw2.sector_slug = "it_hardware"

    res_years = MagicMock()
    res_years.all.return_value = [MagicMock(yr=2026)]

    res_rows = MagicMock()
    res_rows.all.return_value = [
        (aw1, "bdc", "Fournitures", "Achat de matériel technique, de logiciels et de matériel informatique", None),
        (aw2, "bdc", "Fournitures", None, None),
    ]

    res_other = MagicMock()
    res_other.all.return_value = []

    res_active = MagicMock()
    res_active.scalar.return_value = 1

    mock_session.execute.side_effect = [res_years, res_rows, res_other, res_active]
    buyer_radar = BuyerRadar(mock_session)
    dossier = await buyer_radar.get_buyer_dossier(
        "FACULTE D'ECONOMIE ET DE GESTION DE SAFI",
        year=2026,
        title_hint="Acquisition de licences logicielles en mode SaaS – Solution d’Intelligence Artificielle Générative Claude Team",
        prestation_type="Achat de matériel technique, de logiciels et de matériel informatique",
        main_category="Fournitures",
    )

    assert dossier["found"] is True
    # Legacy radar sector lookup stays unchanged (doesn't match Matériel IT & Réseaux)
    assert dossier["matching_ligne_label"] == "Software, Web & Data / IA"
    assert dossier["matching_ligne"] is None
    # Annexe 4 legal line resolves accurately to annexe4_fourn_it_logiciels (303,000 MAD = 60.6%)
    assert dossier["matching_art91_code"] == "annexe4_fourn_it_logiciels"
    assert dossier["matching_art91_source"] == "portal"
    assert dossier["matching_art91_line"] is not None
    assert dossier["matching_art91_line"]["bdc_count"] == 2
    assert dossier["matching_art91_line"]["total_spent_mad"] == 303000.0
    assert dossier["matching_art91_line"]["remaining_mad"] == 197000.0
    assert dossier["matching_art91_line"]["exhaustion_pct"] == 60.6


@pytest.mark.asyncio
async def test_buyer_matching_art91_falls_back_to_title_signals():
    """When prestation_type is omitted, title_hint still resolves via Annexe 4 signals."""
    now_2026 = datetime(2026, 11, 25, tzinfo=timezone.utc)
    mock_session = AsyncMock()

    aw1 = _make_award(
        1,
        "001/2026",
        "FACULTE TEST",
        "Achat de matériel informatique",
        "IT SELLER",
        250000.0,
        now_2026,
        devis_count=2,
    )
    aw1.legal_nature_code = "annexe4_fourn_it_logiciels"
    aw1.legal_nature_source = "portal"
    aw1.sector_slug = "it_hardware"

    res_years = MagicMock()
    res_years.all.return_value = [MagicMock(yr=2026)]
    res_rows = MagicMock()
    res_rows.all.return_value = [(aw1, "bdc", "Fournitures", None, None)]
    res_other = MagicMock()
    res_other.all.return_value = []
    res_active = MagicMock()
    res_active.scalar.return_value = 0

    mock_session.execute.side_effect = [res_years, res_rows, res_other, res_active]
    dossier = await BuyerRadar(mock_session).get_buyer_dossier(
        "FACULTE TEST",
        year=2026,
        title_hint="Acquisition de licences logicielles en mode SaaS",
    )

    assert dossier["matching_art91_code"] == "annexe4_fourn_it_logiciels"
    assert dossier["matching_art91_source"] == "signals"
    assert dossier["matching_art91_line"] is not None
    assert dossier["matching_art91_line"]["exhaustion_pct"] == 50.0


@pytest.mark.asyncio
async def test_buyer_matching_art91_ao_scope_nulls_line():
    """AO scope must not attach BDC Annexe 4 line stats."""
    now_2026 = datetime(2026, 11, 25, tzinfo=timezone.utc)
    mock_session = AsyncMock()

    aw1 = _make_award(1, "10/2026", "FACULTE TEST", "Acquisition serveurs", "AO WIN", 1000000.0, now_2026, devis_count=4)
    res_years = MagicMock()
    res_years.all.return_value = [MagicMock(yr=2026)]
    res_rows = MagicMock()
    res_rows.all.return_value = [(aw1, "ao", "Fournitures", None, None)]
    res_other = MagicMock()
    res_other.all.return_value = []
    res_active = MagicMock()
    res_active.scalar.return_value = 0

    mock_session.execute.side_effect = [res_years, res_rows, res_other, res_active]
    dossier = await BuyerRadar(mock_session).get_buyer_dossier(
        "FACULTE TEST",
        year=2026,
        source_type="ao",
        prestation_type="Achat de matériel technique, de logiciels et de matériel informatique",
    )

    assert dossier["matching_art91_code"] == "annexe4_fourn_it_logiciels"
    assert dossier["matching_art91_line"] is None





