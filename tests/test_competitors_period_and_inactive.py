"""Offline tests for /radar/concurrents period switcher, YoY/lifecycle guards, and inactive-in-year company dashboards."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.competitor_radar import (
    CompetitorRadar,
    _classify_competitor_lifecycle,
    _competitor_period_bounds,
)


def test_competitor_period_bounds_ytd_vs_full_year_and_leap_guard():
    # Partial current year -> YTD same-elapsed-days cutoff
    cs, ce, ps, pe, is_p, basis = _competitor_period_bounds(
        2026, now_dt=datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    )
    assert is_p is True
    assert basis == "ytd"
    assert cs == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert ce == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert ps == datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert pe == datetime(2025, 6, 16, tzinfo=timezone.utc)

    # Prior complete year -> full-year comparison
    _, _, ps2, pe2, is_p2, basis2 = _competitor_period_bounds(
        2025, now_dt=datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    )
    assert is_p2 is False
    assert basis2 == "full_year"
    assert ps2 == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert pe2 == datetime(2025, 1, 1, tzinfo=timezone.utc)

    # Leap-day Feb 29, 2024 -> clamps prior year cutoff safely to Feb 28, 2023 + 1 day
    _, _, _, pe_leap, is_p_leap, _ = _competitor_period_bounds(
        2024, now_dt=datetime(2024, 2, 29, 12, 0, tzinfo=timezone.utc)
    )
    assert is_p_leap is True
    assert pe_leap == datetime(2023, 3, 1, tzinfo=timezone.utc)


def test_classify_competitor_lifecycle_and_small_sample_guard():
    now_dt = datetime(2026, 6, 15, tzinfo=timezone.utc)

    yoy, st, lbl = _classify_competitor_lifecycle(
        total_wins=5, total_awarded_mad=200_000, prev_wins=4, prev_awarded_mad=100_000,
        year=2026, last_award_at=now_dt, now_dt=now_dt,
    )
    assert yoy == 100.0 and st == "rising" and lbl == "En hausse"

    yoy2, st2, lbl2 = _classify_competitor_lifecycle(
        total_wins=2, total_awarded_mad=50_000, prev_wins=4, prev_awarded_mad=100_000,
        year=2026, last_award_at=now_dt, now_dt=now_dt,
    )
    assert yoy2 == -50.0 and st2 == "declining" and lbl2 == "En repli"

    # Small sample guard: suppress YoY % when prev_wins < 2
    yoy_ss, st_ss, lbl_ss = _classify_competitor_lifecycle(
        total_wins=3, total_awarded_mad=150_000, prev_wins=1, prev_awarded_mad=50_000,
        year=2026, last_award_at=now_dt, now_dt=now_dt,
    )
    assert yoy_ss is None and st_ss == "active" and lbl_ss == "Actif"

    # New entrant in selected year
    yoy_new, st_new, lbl_new = _classify_competitor_lifecycle(
        total_wins=2, total_awarded_mad=80_000, prev_wins=0, prev_awarded_mad=0,
        year=2026, last_award_at=now_dt, now_dt=now_dt,
    )
    assert yoy_new is None and st_new == "new" and lbl_new == "Nouveau"

    # Cumulative view flags supplier whose last award was before current year
    _, st_inact, lbl_inact = _classify_competitor_lifecycle(
        total_wins=4, total_awarded_mad=300_000, prev_wins=0, prev_awarded_mad=0,
        year=None, last_award_at=datetime(2025, 4, 10, tzinfo=timezone.utc), now_dt=now_dt,
    )
    assert st_inact == "inactive" and "2026" in lbl_inact


@pytest.mark.asyncio
async def test_competitor_profile_inactive_in_2026_keeps_found_true_and_trend():
    """Company active in 2024–2025 with 0 wins in 2026 returns found=True + inactive_in_year=True (not blank 404)."""
    yr_res = MagicMock()
    yr_res.all.return_value = [
        SimpleNamespace(yr=2024),
        SimpleNamespace(yr=2025),
    ]
    unfilt_res = MagicMock()
    unfilt_res.all.return_value = [
        SimpleNamespace(yr=2024, cnt=3, priced_cnt=3, total_mad=120_000.0, max_pub=datetime(2024, 11, 2, tzinfo=timezone.utc)),
        SimpleNamespace(yr=2025, cnt=2, priced_cnt=2, total_mad=95_000.0, max_pub=datetime(2025, 8, 14, tzinfo=timezone.utc)),
    ]
    empty_rows = MagicMock()
    empty_rows.all.return_value = []
    empty_rows.scalars.return_value.all.return_value = []

    sess = AsyncMock()
    sess.execute = AsyncMock(side_effect=[yr_res, unfilt_res, empty_rows])
    radar = CompetitorRadar(sess)

    prof = await radar.get_competitor_profile("OLD INCUMBENT SARL", year=2026, source_type="bdc")
    assert prof["found"] is True
    assert prof["inactive_in_year"] is True
    assert prof["requested_year"] == 2026
    assert prof["last_active_year"] == 2025
    assert prof["last_award_date"] == "2025-08-14"
    assert prof["years_available"] == [2025, 2024]
    assert len(prof["yearly_trend"]["years"]) == 2


@pytest.mark.asyncio
async def test_competitor_profile_truly_unknown_returns_found_false():
    empty = MagicMock()
    empty.all.return_value = []
    empty.scalars.return_value.all.return_value = []

    sess = AsyncMock()
    sess.execute = AsyncMock(side_effect=[empty, empty, empty])
    radar = CompetitorRadar(sess)

    prof = await radar.get_competitor_profile("DOES NOT EXIST XYZ", year=2026, source_type="bdc")
    assert prof["found"] is False
    assert prof["inactive_in_year"] is False
    assert prof["last_active_year"] is None


def test_competitors_period_ui_and_cache_version_wiring():
    root = Path(__file__).resolve().parents[1]
    analytics_py = (root / "src/api/routes/analytics.py").read_text(encoding="utf-8")
    radar_js = (root / "src/api/static/js/pages/radar.js").read_text(encoding="utf-8")
    radar_html = (root / "src/api/templates/pages/radar.html").read_text(encoding="utf-8")

    assert ":comp:v5:" in analytics_py
    assert "X-Competitors-Period" in analytics_py
    assert "period: `year_${new Date().getFullYear()}`" in radar_js
    assert "competitorPeriodChips()" in radar_js
    assert "competitorAutoFallback" in radar_js
    assert "data.inactive_in_year" in radar_js
    assert "competitorPeriodChips()" in radar_html
    assert "competitorAutoFallback || selectedCompetitor.inactive_in_year" in radar_html
    assert "flex flex-wrap items-center gap-1.5" in radar_html
