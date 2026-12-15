from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.engine.radar_segmentation import RadarSegmentationEngine


@pytest.mark.asyncio
async def test_segmentation_separates_infructueux_annule_and_unknown_devis():
    comp_rows = [
        MagicMock(
            winner_name="STE ALPHA",
            total_wins=4,
            priced_wins=4,
            total_mad=200_000.0,
            avg_mad=50_000.0,
            ao_wins=0,
            bdc_wins=4,
            devis_sample=1,  # 3 contracts have NULL devis_received_count
            avg_devis=1.0,
            single_devis_wins=1,
            high_comp_wins=0,
            distinct_buyers=1,
            near_ceiling_bdc=0,
            over_cap_bdc=0,
            avg_discount_pct=None,
            extreme_discount_cnt=0,
        )
    ]
    buyer_rows = [
        MagicMock(
            buyer_name="COMMUNE TEST",
            total_contracts=5,
            priced_contracts=5,
            total_mad=300_000.0,
            avg_mad=60_000.0,
            ao_contracts=0,
            bdc_contracts=5,
            devis_sample=2,  # 3 contracts have NULL devis_received_count -> unknown_devis_count == 3
            avg_devis=3.0,
            single_devis_contracts=0,
            distinct_winners=3,
            near_ceiling_bdc=0,
            over_cap_bdc=0,
            avg_discount_pct=None,
            extreme_discount_cnt=0,
        )
    ]
    infruct_rows = [
        MagicMock(buyer_name="COMMUNE TEST", infruct_cnt=4, infruct_only_cnt=3, annule_only_cnt=1)
    ]

    sess = AsyncMock()
    sess.bind = MagicMock(dialect=MagicMock(name="sqlite"))
    sess.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=comp_rows)),
        MagicMock(all=MagicMock(return_value=buyer_rows)),
        MagicMock(all=MagicMock(return_value=[])),  # pair_rows
        MagicMock(all=MagicMock(return_value=[])),  # split_rows
        MagicMock(all=MagicMock(return_value=infruct_rows)),
    ]

    dash = await RadarSegmentationEngine(sess).get_segmentation_dashboard(source_type="all")
    b = dash["buyer_segments"]["items"][0]
    assert b["unknown_devis_count"] == 3
    assert b["infructueux_count"] == 3
    assert b["annule_count"] == 1
    inf_anom = next(a for a in b["anomalies"] if a["code"] == "high_infructueux")
    assert "3 Infructueux" in inf_anom["detail"]
    assert "1 Annulé(s)" in inf_anom["detail"]


def test_radar_html_displays_art91_monitor_coverage_caveat():
    html = TestClient(app).get("/radar").text
    assert "selectedBuyer.art91_monitor" in html
    assert "selectedBuyer.art91_summary" in html
    assert "Annexe 4 classé :" in html
    assert "Audit légal strict" in html
    assert "Couverture insuffisante" in html
    assert "Catégories légales Annexe 4" in html
    assert "Reste observé ~" in html
    assert "(non mappés / HT / annulés)" not in html

