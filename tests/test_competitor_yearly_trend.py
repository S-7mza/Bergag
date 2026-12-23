"""Offline unit tests for longitudinal Competitor `yearly_trend` & partial-year YoY guards."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from src.engine.competitor_radar import CompetitorRadar, _build_yearly_trend


def test_build_yearly_trend_partial_current_year_and_low_sample():
    rows = [
        {"year": 2024, "count": 4, "priced_count": 4, "total_mad": 132000.0, "estimated_mad": 0.0},
        {"year": 2025, "count": 4, "priced_count": 4, "total_mad": 155000.0, "estimated_mad": 0.0},
        {"year": 2026, "count": 3, "priced_count": 3, "total_mad": 102000.0, "estimated_mad": 0.0},
    ]
    trend = _build_yearly_trend(
        rows,
        default_metric="mad",
        wins_90d=1,
        total_wins=3,
        now_utc=datetime(2026, 12, 23, tzinfo=timezone.utc),
    )
    assert [y["year"] for y in trend["years"]] == [2024, 2025, 2026]
    assert trend["is_partial_year"] is True
    assert trend["low_sample"] is True
    assert trend["momentum"] == "in_progress"
    assert "partielle" in trend["momentum_label"].lower()
    assert "éch. faible" in trend["momentum_label"].lower()
    assert "en repli" not in trend["momentum_label"].lower()
    assert trend["years"][-1]["is_partial"] is True
    assert trend["yoy_delta_pct"] == pytest.approx(-34.2, abs=0.2)


def test_build_yearly_trend_completed_years_declining_and_growing():
    rows_down = [
        {"year": 2023, "count": 10, "priced_count": 10, "total_mad": 400000.0, "estimated_mad": 0.0},
        {"year": 2024, "count": 6, "priced_count": 6, "total_mad": 200000.0, "estimated_mad": 0.0},
    ]
    t_down = _build_yearly_trend(
        rows_down,
        default_metric="mad",
        now_utc=datetime(2026, 12, 23, tzinfo=timezone.utc),
    )
    assert t_down["is_partial_year"] is False
    assert t_down["low_sample"] is False
    assert t_down["momentum"] == "declining"
    assert t_down["momentum_label"] == "En repli"
    assert t_down["yoy_delta_pct"] == -50.0


@pytest.mark.asyncio
async def test_get_competitor_profile_keeps_all_years_in_yearly_trend_when_single_year_selected():
    award_2026 = SimpleNamespace(
        id=uuid.uuid4(),
        tender_id=None,
        compound_ref_key=None,
        reference="10/2026",
        title_raw="Fourniture réactifs",
        buyer_name_raw="CHU RABAT",
        winner_name="ISOMED",
        winner_key="isomed",
        amount_ttc=102000.0,
        devis_received_count=4,
        published_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
        status="Attribué",
    )

    years_res = MagicMock()
    years_res.all.return_value = [
        SimpleNamespace(yr=2024),
        SimpleNamespace(yr=2025),
        SimpleNamespace(yr=2026),
    ]
    yr_agg_res = MagicMock()
    yr_agg_res.all.return_value = [
        SimpleNamespace(yr=2024, cnt=4, priced_cnt=4, total_mad=132000.0),
        SimpleNamespace(yr=2025, cnt=4, priced_cnt=4, total_mad=155000.0),
        SimpleNamespace(yr=2026, cnt=1, priced_cnt=1, total_mad=102000.0),
    ]
    awards_res = MagicMock()
    awards_res.all.return_value = [(award_2026, "bdc")]
    rivals_res = MagicMock()
    rivals_res.all.return_value = []

    sess = MagicMock()
    sess.execute = AsyncMock(side_effect=[years_res, yr_agg_res, awards_res, rivals_res])

    radar = CompetitorRadar(sess)
    prof = await radar.get_competitor_profile(winner_name="ISOMED", year=2026, source_type="bdc")

    assert prof["found"] is True
    assert prof["active_year"] == 2026
    # Snapshot KPIs remain strictly scoped to 2026
    assert prof["total_recorded_wins"] == 1
    assert prof["total_awarded_mad"] == 102000.0
    # Longitudinal yearly_trend keeps all 3 years
    assert [y["year"] for y in prof["yearly_trend"]["years"]] == [2024, 2025, 2026]
    assert prof["yearly_trend"]["years"][0]["total_mad"] == 132000.0
    assert prof["yearly_trend"]["years"][1]["total_mad"] == 155000.0
    assert prof["yearly_trend"]["years"][2]["total_mad"] == 102000.0
