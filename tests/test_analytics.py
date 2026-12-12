import pytest
from datetime import datetime
from unittest.mock import AsyncMock, patch, MagicMock
from fastapi.testclient import TestClient
from src.api.main import app
from src.scraper.ao_spider import AoSpider
from src.engine.buyer_radar import BuyerRadar, LEGAL_BDC_ANNUAL_CEILING_MAD
from src.engine.competitor_radar import CompetitorRadar

SAMPLE_AO_HTML = """
<div class="table-results">
    <tbody>
        <tr id="ligne_1">
            <td class="reference">AO-01/2026</td>
            <td class="objet">Acquisition et installation d'un système de vidéosurveillance urbaine</td>
            <td class="organisme">Commune de Casablanca</td>
            <td class="date-limite">15/04/2026 11:00</td>
            <td><a href="index.php?page=entreprise.EntrepriseDetailConsultation&consultationId=987654">Détail</a></td>
        </tr>
        <tr id="ligne_2">
            <td class="reference">AO-02/2026/Sante</td>
            <td class="objet">Etude et audit des systèmes d'information hospitaliers</td>
            <td class="organisme">Ministère de la Santé</td>
            <td class="date-limite">20/04/2026 14:00</td>
            <td><a href="index.php?page=entreprise.EntrepriseDetailConsultation&consultationId=987655">Détail</a></td>
        </tr>
    </tbody>
</div>
"""

@pytest.fixture
def client():
    return TestClient(app)

def test_ao_spider_parser():
    """Verifies that AoSpider correctly parses formal Marchés Publics listings."""
    mock_client = AsyncMock()
    spider = AoSpider(client=mock_client)
    tenders = spider.parse_ao_listing(SAMPLE_AO_HTML)

    assert len(tenders) == 2
    
    ao1 = tenders[0]
    assert ao1["portal_id"] == 987654
    assert ao1["reference"] == "AO-01/2026"
    assert "vidéosurveillance" in ao1["title"].lower()
    assert ao1["buyer_name"] == "Commune de Casablanca"
    assert ao1["source_type"] == "marche_public"
    assert ao1["main_category"] == "Fournitures"

    ao2 = tenders[1]
    assert ao2["portal_id"] == 987655
    assert ao2["reference"] == "AO-02/2026/Sante"
    assert ao2["main_category"] == "Services"  # detected 'etude'

@pytest.mark.asyncio
async def test_buyer_radar_spending_velocity():
    """Verifies that BuyerRadar detects Article 91 cap exhaustion and triggers the AO alarm."""
    mock_session = AsyncMock()

    # Mock SQL execution return rows: one buyer with 450,000 MAD (90%), another with 100,000 MAD (20%)
    mock_row_critical = MagicMock()
    mock_row_critical.buyer_name_raw = "Commune de Fès"
    mock_row_critical.bdc_count = 12
    mock_row_critical.total_spent_mad = 450000.0
    mock_row_critical.avg_bdc_mad = 37500.0

    mock_row_normal = MagicMock()
    mock_row_normal.buyer_name_raw = "Région Rabat-Salé-Kénitra"
    mock_row_normal.bdc_count = 3
    mock_row_normal.total_spent_mad = 100000.0
    mock_row_normal.avg_bdc_mad = 33333.3

    mock_res = MagicMock()
    mock_res.all.return_value = [mock_row_critical, mock_row_normal]
    mock_session.execute.return_value = mock_res

    radar = BuyerRadar(mock_session)
    stats = await radar.get_buyer_spending_velocity(year=2026)

    assert len(stats) == 2

    # Check critical buyer (>400k MAD triggers upcoming_ao_signal)
    critical = stats[0]
    assert critical["buyer_name"] == "Commune de Fès"
    assert critical["budget_exhaustion_pct"] == 90.0
    assert critical["upcoming_ao_signal"] is True
    assert "CRITICAL" in critical["signal_rationale"]
    assert "Article 91" in critical["signal_rationale"]

    # Check normal buyer
    normal = stats[1]
    assert normal["buyer_name"] == "Région Rabat-Salé-Kénitra"
    assert normal["budget_exhaustion_pct"] == 20.0
    assert normal["upcoming_ao_signal"] is False

@pytest.mark.asyncio
async def test_buyer_radar_seasonality():
    """Verifies monthly spend aggregation and Q4 concentration percentage."""
    mock_session = AsyncMock()

    # 100k in month 3, 100k in month 6, 200k in month 11, 200k in month 12 (Total = 600k, Q4 = 400k = 66.7%)
    row1 = MagicMock(month=3, awards_count=5, monthly_mad=100000.0)
    row2 = MagicMock(month=6, awards_count=5, monthly_mad=100000.0)
    row3 = MagicMock(month=11, awards_count=10, monthly_mad=200000.0)
    row4 = MagicMock(month=12, awards_count=10, monthly_mad=200000.0)

    mock_res = MagicMock()
    mock_res.all.return_value = [row1, row2, row3, row4]
    mock_session.execute.return_value = mock_res

    radar = BuyerRadar(mock_session)
    seasonality = await radar.get_seasonality_radar()

    assert len(seasonality["monthly_distribution"]) == 4
    assert seasonality["q4_concentration_pct"] == pytest.approx(66.7, abs=0.1)
    assert "Q4 (Oct-Dec) represents 66.7%" in seasonality["seasonality_insight"]

@pytest.mark.asyncio
async def test_competitor_radar_top_winners():
    """Verifies competitor ranking queries."""
    mock_session = AsyncMock()

    row1 = MagicMock(
        winner_name="SOCIETE MAROCAINE DE SECURITE SARL",
        total_wins=15,
        total_awarded_mad=3500000.0,
        avg_contract_mad=233333.3,
        total_devis=48
    )

    mock_res = MagicMock()
    mock_res.all.return_value = [row1]
    mock_session.execute.return_value = mock_res

    radar = CompetitorRadar(mock_session)
    top = await radar.get_top_competitors(limit=5)

    assert len(top) == 1
    assert top[0]["winner_name"] == "SOCIETE MAROCAINE DE SECURITE SARL"
    assert top[0]["total_wins"] == 15
    assert top[0]["total_awarded_mad"] == 3500000.0
    assert top[0]["total_devis"] == 48

def test_api_analytics_endpoints(client):
    """Tests FastAPI /api/analytics endpoints with mocked radar calls."""
    with patch("src.api.routes.analytics.CompetitorRadar.get_top_competitors") as mock_top, \
         patch("src.api.routes.analytics.CompetitorRadar.get_competitor_profile") as mock_profile, \
         patch("src.api.routes.analytics.BuyerRadar.get_buyer_spending_velocity") as mock_buyers, \
         patch("src.api.routes.analytics.BuyerRadar.get_seasonality_radar") as mock_seas:

        mock_top.return_value = [
            {"winner_name": "TECH DATA SARL", "total_wins": 8, "total_awarded_mad": 1200000.0, "avg_contract_mad": 150000.0, "avg_competition_density": 2.5}
        ]
        mock_profile.return_value = {
            "winner_name": "TECH DATA SARL",
            "found": True,
            "total_recorded_wins": 8,
            "total_awarded_mad": 1200000.0,
            "recent_wins": []
        }
        mock_buyers.return_value = [
            {"buyer_name": "Commune de Rabat", "year": 2026, "total_spent_mad": 420000.0, "budget_exhaustion_pct": 84.0, "upcoming_ao_signal": True}
        ]
        mock_seas.return_value = {
            "monthly_distribution": [],
            "q4_concentration_pct": 45.5,
            "seasonality_insight": "Test insight"
        }

        # Test GET /api/analytics/competitors
        res_comp = client.get("/api/analytics/competitors?limit=10")
        assert res_comp.status_code == 200
        comp_data = res_comp.json()
        assert len(comp_data) == 1
        assert comp_data[0]["winner_name"] == "TECH DATA SARL"

        # Test GET /api/analytics/competitors/{name}
        res_prof = client.get("/api/analytics/competitors/TECH DATA SARL")
        assert res_prof.status_code == 200
        prof_data = res_prof.json()
        assert prof_data["total_recorded_wins"] == 8

        # Test GET /api/analytics/buyers
        res_buyers = client.get("/api/analytics/buyers?year=2026")
        assert res_buyers.status_code == 200
        buyer_data = res_buyers.json()
        assert len(buyer_data) == 1
        assert buyer_data[0]["upcoming_ao_signal"] is True

        # Test GET /api/analytics/seasonality
        res_seas = client.get("/api/analytics/seasonality")
        assert res_seas.status_code == 200
        seas_data = res_seas.json()
        assert seas_data["q4_concentration_pct"] == 45.5


@pytest.mark.asyncio
async def test_competitor_profile_nature_classification_and_sorting():
    from datetime import datetime, timezone
    from src.engine.competitor_radar import classify_award_nature
    from src.models.tender import Award

    assert classify_award_nature("Développement d'une plateforme web") == "Software, Web & Data / IA"
    assert classify_award_nature("Achat de matériel informatique") == "Matériel IT & Réseaux"
    assert classify_award_nature("Acquisition de mobilier de bureau") == "Bureau, Papeterie & Mobilier"
    assert classify_award_nature("Prestation de nettoyage des locaux") == "Maintenance, Nettoyage & Gardiennage"
    assert classify_award_nature("Fourniture de caméras de vidéosurveillance") == "Vidéosurveillance & Sécurité"
    assert classify_award_nature("Achat de véhicules utilitaires et carburant") == "Véhicules & Carburant"

    mock_session = AsyncMock()
    a1 = MagicMock(
        spec=Award,
        reference="01/2026",
        title_raw="Prestation de maintenance préventive",
        buyer_name_raw="MINISTERE X",
        amount_ttc=50000.0,
        devis_received_count=4,
        published_at=datetime(2026, 6, 10, tzinfo=timezone.utc),
    )
    a2 = MagicMock(
        spec=Award,
        reference="02/2026",
        title_raw="Développement d'une application mobile",
        buyer_name_raw="MINISTERE Y",
        amount_ttc=120000.0,
        devis_received_count=3,
        published_at=datetime(2026, 7, 15, tzinfo=timezone.utc),
    )
    a3 = MagicMock(
        spec=Award,
        reference="03/2026",
        title_raw="Achat de fournitures de bureau",
        buyer_name_raw="MINISTERE Z",
        amount_ttc=30000.0,
        devis_received_count=7,
        published_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )

    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = [a1, a2, a3]
    mock_session.execute.return_value = mock_res

    radar = CompetitorRadar(mock_session)
    profile = await radar.get_competitor_profile("TECH DATA SARL")

    assert profile["found"] is True
    assert len(profile["recent_wins"]) == 3
    natures = [w["nature"] for w in profile["recent_wins"]]
    assert natures == sorted(natures)
    assert len(profile["nature_breakdown"]) == 3
    assert profile["price_corridor"]["median_mad"] == 50000.0
    assert profile["price_corridor"]["p25_mad"] == 40000.0
    assert profile["price_corridor"]["p75_mad"] == 85000.0
    assert profile["competition_profile"]["avg_devis_count"] == 4.7
    assert profile["competition_profile"]["competitiveness_style"] == "balanced"
    assert profile["buyer_concentration"]["top1_buyer_name"] == "MINISTERE Y"
    assert profile["buyer_concentration"]["top1_share_pct"] == 60.0
    assert len(profile["ticket_distribution"]) == 5
    assert len(profile["monthly_trend"]["months"]) == 12
    assert len(profile["before_sales_insights"]) >= 2


@pytest.mark.asyncio
async def test_company_dashboard_price_fighter_and_ao_discount_insights():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from src.models.tender import Award

    now = datetime.now(timezone.utc)
    a_ao = MagicMock(
        spec=Award,
        id="aw-1",
        tender_id=100010999,
        compound_ref_key="AO:MIN:01:2026",
        reference="AO 01/2026",
        title_raw="Fourniture serveurs Datacenter",
        buyer_name_raw="MINISTERE SANTE",
        amount_ttc=850000.0,
        devis_received_count=None,
        published_at=now - timedelta(days=10),
    )
    a_bdc1 = MagicMock(
        spec=Award,
        id="aw-2",
        tender_id=400101,
        compound_ref_key="mef:02:2026",
        reference="BDC 02/2026",
        title_raw="Postes de travail",
        buyer_name_raw="MINISTERE FINANCES",
        amount_ttc=120000.0,
        devis_received_count=9,
        published_at=now - timedelta(days=5),
    )
    a_bdc2 = MagicMock(
        spec=Award,
        id="aw-3",
        tender_id=400102,
        compound_ref_key="mef:03:2026",
        reference="BDC 03/2026",
        title_raw="Switchs réseau",
        buyer_name_raw="MINISTERE FINANCES",
        amount_ttc=95000.0,
        devis_received_count=7,
        published_at=now - timedelta(days=20),
    )

    mock_session = AsyncMock()
    years_res = MagicMock()
    years_res.all.return_value = [SimpleNamespace(yr=now.year)]
    main_res = MagicMock()
    main_res.all.return_value = [(a_ao, "ao"), (a_bdc1, "bdc"), (a_bdc2, "bdc")]
    est_res = MagicMock()
    est_res.all.return_value = [SimpleNamespace(tender_id=100010999, estimation_mad=1000000.0)]
    rival_res = MagicMock()
    rival_res.all.return_value = []

    mock_session.execute.side_effect = [years_res, main_res, est_res, rival_res]

    radar = CompetitorRadar(mock_session)
    profile = await radar.get_competitor_profile("AGGRESSIVE IT")

    assert profile["found"] is True
    assert profile["competition_profile"]["competitiveness_style"] == "price_fighter"
    assert profile["competition_profile"]["high_comp_pct"] == 100.0
    assert profile["ao_discount_stats"]["sample_size"] == 1
    assert profile["ao_discount_stats"]["median_discount_pct"] == -15.0
    assert profile["monthly_trend"]["wins_90d"] == 3
    assert any("Décote AO médiane" in ins["title"] for ins in profile["before_sales_insights"])


def test_classify_award_nature_avoids_institutional_and_substring_false_positives():
    from src.engine.competitor_radar import build_nature_filter_expr, classify_award_nature

    # Regression: ADS cleaning titles must NEVER classify as Software/IA via "agence de développement social"
    assert (
        classify_award_nature("Réalisation des prestations de nettoyage des locaux de l’agence de développement social.")
        == "Maintenance, Nettoyage & Gardiennage"
    )
    # Regression: "papier" must NEVER match "api", and "agence de développement agricole" must not trigger Software
    assert (
        classify_award_nature("Fourniture de papier A4 et fournitures de bureau pour l'agence de développement agricole")
        == "Bureau, Papeterie & Mobilier"
    )
    # Regression: domain-specific IT nouns beat generic "maintenance"
    assert (
        classify_award_nature("Maintenance des ordinateurs portables et serveurs informatiques")
        == "Matériel IT & Réseaux"
    )
    # Regression: "réseau d'assainissement" stays BTP rather than IT Hardware
    assert (
        classify_award_nature("Travaux d'aménagement du réseau d'assainissement")
        == "BTP, Travaux & Aménagement"
    )

    # SQL filter for Software must not emit bare '%développement%' or '%api%'
    # (expression = persisted sector_slug match OR legacy keyword fallback for not-yet-enriched rows)
    expr = build_nature_filter_expr("Software, Web & Data / IA")
    bound_vals = [str(v).lower() for v in expr.compile().params.values()]
    assert "%développement%" not in bound_vals
    assert "%api%" not in bound_vals
    assert "%développement logiciel%" in bound_vals
    assert "% erp %" in bound_vals
    from src.engine.competitor_radar import get_radar_sector_catalog
    software_slug = next(s["slug"] for s in get_radar_sector_catalog() if "Software" in s["label"])
    assert software_slug.lower() in bound_vals


@pytest.mark.asyncio
async def test_competitor_get_award_detail_linked_and_unlinked():
    import uuid
    from datetime import datetime, timezone
    from src.models.tender import Award

    award_uuid = uuid.uuid4()

    # 1. Linked award -> returns linked=True + tender_id
    mock_session_linked = AsyncMock()
    a_linked = MagicMock(
        spec=Award,
        id=award_uuid,
        tender_id=409807,
        compound_ref_key="dgr:08-2026-dgr:2026",
    )
    res_linked = MagicMock()
    res_linked.scalar_one_or_none.return_value = a_linked
    mock_session_linked.execute.return_value = res_linked

    radar = CompetitorRadar(mock_session_linked)
    detail_linked = await radar.get_award_detail(str(award_uuid))
    assert detail_linked["found"] is True
    assert detail_linked["linked"] is True
    assert detail_linked["tender_id"] == 409807

    # 2. Unlinked award -> returns Fiche 60s-compatible closed award dossier
    mock_session_unlinked = AsyncMock()
    a_unlinked = MagicMock(
        spec=Award,
        id=award_uuid,
        tender_id=None,
        compound_ref_key="dgr:08-2026-dgr:2026",
        reference="08/2026/DGR",
        title_raw="Achat de matériels informatiques pour la DGR",
        buyer_name_raw="Direction Générale des Routes",
        winner_name="TECH DATA SARL",
        amount_ttc=13740.0,
        devis_received_count=5,
        status="Attribué",
        published_at=datetime(2026, 11, 26, tzinfo=timezone.utc),
    )
    res_award = MagicMock()
    res_award.scalar_one_or_none.return_value = a_unlinked
    res_tender_lookup = MagicMock()
    res_tender_lookup.scalar_one_or_none.return_value = None
    mock_session_unlinked.execute.side_effect = [res_award, res_tender_lookup]

    radar2 = CompetitorRadar(mock_session_unlinked)
    detail_unlinked = await radar2.get_award_detail(str(award_uuid))
    assert detail_unlinked["found"] is True
    assert detail_unlinked["linked"] is False
    assert detail_unlinked["award"]["is_closed_award"] is True
    assert detail_unlinked["award"]["winner_name"] == "TECH DATA SARL"
    assert detail_unlinked["award"]["amount_ttc"] == 13740.0
    assert detail_unlinked["award"]["decision_verdict"] == "CLÔTURÉ"

