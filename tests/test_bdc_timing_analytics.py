"""Offline unit tests for BDC Timing & Preparation Optimization Analytics."""

from src.engine.bdc_timing_analytics import (
    build_heatmap_7x17,
    classify_effort_tier,
    compute_best_windows_summary,
    compute_checkin_slots,
    compute_confidence_badge,
    is_canonical_profile_slug,
)


def test_canonical_profile_slug_filters_cloned_variants():
    assert is_canonical_profile_slug("it_hardware") is True
    assert is_canonical_profile_slug("bascule_mondial") is True
    assert is_canonical_profile_slug("it-hardware-morocco") is False
    assert is_canonical_profile_slug("btp-construction-morocco") is False
    assert is_canonical_profile_slug("hamza-solutions") is False
    assert is_canonical_profile_slug("") is False
    assert is_canonical_profile_slug(None) is False


def test_effort_tier_classification():
    assert classify_effort_tier(1, False) == "S"
    assert classify_effort_tier(2, True) == "M"
    assert classify_effort_tier(4, False) == "M"
    assert classify_effort_tier(8, True) == "L"
    assert classify_effort_tier(8, False) == "M"
    assert classify_effort_tier(16, True) == "XL"
    assert classify_effort_tier(20, False) == "L"


def test_confidence_badge_honesty_levels():
    c_prov = compute_confidence_badge(14960, 21, 1, verified_only=True)
    assert c_prov["level"] == "PROVISOIRE"
    assert "1 mois" in c_prov["label"]

    c_ok = compute_confidence_badge(35000, 90, 3, verified_only=True)
    assert c_ok["level"] == "FIABLE"

    c_low = compute_confidence_badge(12, 4, 1, verified_only=True)
    assert c_low["level"] == "FAIBLE"

    c_unv = compute_confidence_badge(27000, 55, 3, verified_only=False)
    assert c_unv["level"] == "UNVERIFIED_MIX"


def test_heatmap_normalization_prevents_unequal_day_skew():
    # Wed has 2 days (100 total => 50/j); Fri has 4 days (160 total => 40/j)
    # Out of total_n=300 (includes e.g. 40 overnight BDCs), Wed 15h = 33.33% and Fri 15h = 53.33%
    cells = [
        {"isodow": 3, "hr": 15, "n": 100, "n_urgent": 60, "n_l_xl": 20, "n_att": 80, "med_win_h": 49.5},
        {"isodow": 5, "hr": 15, "n": 160, "n_urgent": 80, "n_l_xl": 40, "n_att": 120, "med_win_h": 51.0},
    ]
    grid = build_heatmap_7x17(cells, {1: 3, 2: 3, 3: 2, 4: 3, 5: 4, 6: 3, 7: 3}, total_n=300)
    assert len(grid) == 7 * 17
    wed15 = next(c for c in grid if c["isodow"] == 3 and c["hr"] == 15)
    fri15 = next(c for c in grid if c["isodow"] == 5 and c["hr"] == 15)
    assert wed15["per_day"] == 50.0
    assert fri15["per_day"] == 40.0
    assert wed15["share_pct"] == 33.33
    assert fri15["share_pct"] == 53.33
    assert wed15["n_urgent"] == 60
    assert wed15["n_l_xl"] == 20
    assert wed15["n_att"] == 80
    assert wed15["priority_score"] > fri15["priority_score"]
    assert wed15["pct_le_52h"] == 60.0
    assert wed15["pct_l_xl"] == 20.0
    assert wed15["pct_att"] == 80.0


def test_parse_iso_date_validation():
    from datetime import date
    from src.engine.bdc_timing_analytics import _parse_iso_date

    assert _parse_iso_date("2026-12-07") == date(2026, 12, 7)
    assert _parse_iso_date("2026-12-07T14:00:00Z") == date(2026, 12, 7)
    assert _parse_iso_date("not-a-date") is None
    assert _parse_iso_date("") is None
    assert _parse_iso_date(None) is None


def test_checkin_slots_and_best_windows_sum_to_100():
    hr_rows = [
        {"hr": 9, "n": 10, "n_urgent": 6, "share_pct": 10.0},
        {"hr": 11, "n": 30, "n_urgent": 21, "share_pct": 30.0},
        {"hr": 15, "n": 40, "n_urgent": 20, "share_pct": 40.0},
        {"hr": 20, "n": 20, "n_urgent": 5, "share_pct": 20.0},
    ]
    slots = compute_checkin_slots(hr_rows)
    assert [s["time"] for s in slots] == ["13:00", "16:45", "09:15"]
    assert round(sum(s["share_pct"] for s in slots), 1) == 100.0
    assert slots[0]["urgent_pct"] == 67.5  # (6+21)/40

    dow_rows = [
        {"day_full": "Mercredi", "day_label": "Mer", "per_day": 873.7},
        {"day_full": "Vendredi", "day_label": "Ven", "per_day": 978.3},
    ]
    best = compute_best_windows_summary(dow_rows, hr_rows)
    assert best["best_day"] == "Vendredi"
    assert best["best_hour"] == 15
    assert best["best_hour_label"] == "15:00"
