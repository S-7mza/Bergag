"""Tests for Radar Before-Sales Segmentation & Integrity / Anomaly Detection."""
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
import pytest


@pytest.mark.asyncio
async def test_radar_segmentation_companies_buyers_and_integrity_anomalies():
    from src.engine.radar_segmentation import RadarSegmentationEngine

    comp_rows = [
        MagicMock(
            winner_name="FIGHTER IT SARL",
            total_wins=5,
            priced_wins=5,
            total_mad=Decimal("600000"),
            avg_mad=Decimal("120000"),
            ao_wins=0,
            bdc_wins=5,
            devis_sample=5,
            avg_devis=Decimal("6.4"),
            single_devis_wins=0,
            high_comp_wins=4,
            distinct_buyers=4,
            near_ceiling_bdc=0,
            over_cap_bdc=0,
            avg_discount_pct=None,
            extreme_discount_cnt=0,
        ),
        MagicMock(
            winner_name="CAPTIVE LOCK SARL",
            total_wins=4,
            priced_wins=4,
            total_mad=Decimal("1900000"),
            avg_mad=Decimal("475000"),
            ao_wins=0,
            bdc_wins=4,
            devis_sample=4,
            avg_devis=Decimal("1.0"),
            single_devis_wins=4,
            high_comp_wins=0,
            distinct_buyers=1,
            near_ceiling_bdc=3,
            over_cap_bdc=0,
            avg_discount_pct=None,
            extreme_discount_cnt=0,
        ),
        MagicMock(
            winner_name="AO UNPRICED CORP",
            total_wins=3,
            priced_wins=0,
            total_mad=Decimal("0"),
            avg_mad=None,
            ao_wins=3,
            bdc_wins=0,
            devis_sample=0,
            avg_devis=None,
            single_devis_wins=0,
            high_comp_wins=0,
            distinct_buyers=2,
            near_ceiling_bdc=0,
            over_cap_bdc=0,
            avg_discount_pct=Decimal("-35.0"),
            extreme_discount_cnt=1,
        ),
    ]

    buyer_rows = [
        MagicMock(
            buyer_name="COMMUNE SPLIT X",
            total_contracts=4,
            priced_contracts=4,
            total_mad=Decimal("1900000"),
            avg_mad=Decimal("475000"),
            ao_count=0,
            bdc_count=4,
            devis_sample=4,
            avg_devis=Decimal("1.0"),
            single_devis_cnt=4,
            high_comp_cnt=0,
            distinct_winners=1,
            near_ceiling_bdc=3,
            over_cap_bdc=0,
            extreme_discount_cnt=0,
        ),
        MagicMock(
            buyer_name="MINISTERE OUVERT",
            total_contracts=6,
            priced_contracts=6,
            total_mad=Decimal("900000"),
            avg_mad=Decimal("150000"),
            ao_count=1,
            bdc_count=5,
            devis_sample=5,
            avg_devis=Decimal("5.2"),
            single_devis_cnt=0,
            high_comp_cnt=4,
            distinct_winners=5,
            near_ceiling_bdc=0,
            over_cap_bdc=0,
            extreme_discount_cnt=0,
        ),
    ]

    pair_rows = [
        MagicMock(
            buyer_name="COMMUNE SPLIT X",
            winner_name="CAPTIVE LOCK SARL",
            pair_wins=4,
            pair_mad=Decimal("1900000"),
            pair_single_devis=4,
        ),
        MagicMock(
            buyer_name="MINISTERE OUVERT",
            winner_name="FIGHTER IT SARL",
            pair_wins=2,
            pair_mad=Decimal("240000"),
            pair_single_devis=0,
        ),
    ]

    split_rows = [
        MagicMock(
            buyer_name="COMMUNE SPLIT X",
            sector_slug="it_hardware",
            bdc_cnt=4,
            bdc_mad=Decimal("1900000"),
        )
    ]
    infruct_rows = [
        MagicMock(buyer_name="COMMUNE SPLIT X", infruct_cnt=3),
    ]

    sess = AsyncMock()
    sess.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=comp_rows)),
        MagicMock(all=MagicMock(return_value=buyer_rows)),
        MagicMock(all=MagicMock(return_value=pair_rows)),
        MagicMock(all=MagicMock(return_value=split_rows)),
        MagicMock(all=MagicMock(return_value=infruct_rows)),
    ]

    res = await RadarSegmentationEngine(sess).get_segmentation_dashboard(source_type="all")
    assert res["totals"]["companies_count"] == 3
    assert res["totals"]["buyers_count"] == 2
    assert res["totals"]["flagged_companies_count"] == 2  # CAPTIVE LOCK + AO UNPRICED
    assert res["totals"]["flagged_buyers_count"] == 1     # COMMUNE SPLIT X

    comps = {c["winner_name"]: c for c in res["company_segments"]["items"]}
    assert comps["FIGHTER IT SARL"]["profile_segment"] == "price_fighter"
    assert comps["FIGHTER IT SARL"]["price_zone"] == "core_bdc"
    assert comps["CAPTIVE LOCK SARL"]["profile_segment"] == "captive_specialist"
    assert comps["CAPTIVE LOCK SARL"]["price_zone"] == "high_bdc"
    assert "single_devis_lock" in comps["CAPTIVE LOCK SARL"]["anomaly_codes"]
    assert "near_ceiling_cluster" in comps["CAPTIVE LOCK SARL"]["anomaly_codes"]
    assert comps["AO UNPRICED CORP"]["price_zone"] == "unpriced"
    assert "extreme_ao_discount" in comps["AO UNPRICED CORP"]["anomaly_codes"]

    buyers = {b["buyer_name"]: b for b in res["buyer_segments"]["items"]}
    assert buyers["COMMUNE SPLIT X"]["profile_segment"] == "locked_captive"
    assert set(buyers["COMMUNE SPLIT X"]["anomaly_codes"]) == {
        "bdc_splitting",
        "single_devis_lock",
        "near_ceiling_cluster",
        "high_infructueux",
    }
    assert buyers["MINISTERE OUVERT"]["profile_segment"] == "open_competitive"

    # Integrity list orders highest risk_score first
    assert res["integrity_anomalies"]["items"][0]["entity_name"] == "COMMUNE SPLIT X"
    assert res["integrity_anomalies"]["items"][0]["risk_score"] >= 80


def test_radar_segmentation_endpoint_and_ui_markers():
    from fastapi.testclient import TestClient
    from src.api.auth import User, get_current_user
    from src.api.main import app
    from src.database.session import get_db_session

    sess = AsyncMock()
    sess.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(all=MagicMock(return_value=[])),
    ]
    app.dependency_overrides[get_db_session] = lambda: sess
    app.dependency_overrides[get_current_user] = lambda: User(
        id="u-seg", email="analyst@bergag.ma", full_name="Analyst",
        title="BS", role="analyst", avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    try:
        client = TestClient(app)
        res = client.get("/api/analytics/segmentation?source_type=all")
        assert res.status_code == 200
        payload = res.json()
        assert "company_segments" in payload
        assert "buyer_segments" in payload
        assert "integrity_anomalies" in payload

        html = client.get("/radar").text
        assert "openSegmentationTab()" in html
        assert "filteredSegCompanies" in html
        assert "filteredSegBuyers" in html
        assert "filteredSegAnomalies" in html

        js = client.get("/static/js/pages/radar.js").text
        assert "/api/analytics/segmentation?" in js
        assert "segProfileBadge(" in js
    finally:
        app.dependency_overrides.clear()
