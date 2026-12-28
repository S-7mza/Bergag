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


def test_bank_hours_and_deposit_classifier_exclude_retenue():
    from datetime import datetime, timezone
    from src.engine.bdc_timing_analytics import (
        bank_hours_between,
        build_friday_trap_audit,
        classify_deposit_requirement,
        two_proportion_z_test,
    )

    # Fri 18/12 18:52 UTC+1 (=17:52 UTC) -> Sun 20/12 19:00 UTC+1 (=18:00 UTC) => 0 bank hours!
    assert bank_hours_between(
        datetime(2026, 12, 18, 17, 52, tzinfo=timezone.utc),
        datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc),
    ) == 0.0
    # Fri 18/12 16:00 MA (=15:00 UTC) -> Mon 21/12 09:00 MA (=08:00 UTC) => 0.5h Fri + 0.5h Mon = 1.0h
    assert bank_hours_between(
        datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc),
    ) == 1.0

    # Retenue de garantie is post-award, NEVER upfront bank deposit
    assert classify_deposit_requirement("Retenue de garantie : Sept pour cent (7 %) du montant")[0] == "none_or_other"
    assert classify_deposit_requirement("Aucune caution provisoire n'est exigée")[0] == "none_or_other"
    assert classify_deposit_requirement("Échantillon obligatoire avant ouverture")[0] == "sample"
    assert classify_deposit_requirement("Visite des lieux obligatoire")[0] == "visit"
    st, amt = classify_deposit_requirement("1/Caution Bancaire de 3 000,00 Dhs au profit de la Direction")
    assert st == "bank_deposit"
    assert amt and "3 000" in amt

    zt = two_proportion_z_test(75, 1388, 250, 4108)
    assert zt["rr"] == 0.89
    assert zt["p_value"] > 0.05

    audit = build_friday_trap_audit([
        {"portal_id": 1, "buyer": "Buyer A", "weekday_py": 4, "hr": 17, "bank_hours": 1.0, "deposit_status": "bank_deposit", "deposit_amount": "3 000 DH", "pub_fr": "Fri", "dl_fr": "Mon", "garantie_excerpt": "Caution"},
        {"portal_id": 2, "buyer": "Buyer B", "weekday_py": 2, "hr": 16, "bank_hours": 16.0, "deposit_status": "none_or_other", "deposit_amount": None, "pub_fr": "Wed", "dl_fr": "Fri", "garantie_excerpt": ""},
    ])
    assert audit["verdict_code"] == "LOW_SAMPLE"
    assert audit["scope"] == "BDC_ONLY"
    assert len(audit["trap_cases"]) == 1
    assert audit["trap_cases"][0]["portal_id"] == 1
    assert audit["trap_cases"][0]["provisional_guarantee"]["legal_status"] == "CAUTION_LEGAL_REVIEW"
    assert audit["trap_cases"][0]["provisional_guarantee"]["applicable_legal_regime"] == "BDC_ART_91"
    assert audit["fri_pm_trap_rate_among_cautions_pct"] == 100.0


def test_bdc_banking_risk_holidays_schedule_and_channel():
    from datetime import datetime, timezone
    from src.engine.bdc_timing_analytics import (
        bank_hours_between,
        classify_banking_risk,
        detect_guarantee_channel_and_basis,
    )

    assert classify_banking_risk(0.0) == "CRITICAL"
    assert classify_banking_risk(2.5) == "HIGH"
    assert classify_banking_risk(6.0) == "ELEVATED"
    assert classify_banking_risk(10.0) == "NORMAL"

    # Fixed Moroccan civil holiday (18 Nov Independence Day) contributes 0 banking hours
    assert bank_hours_between(
        datetime(2026, 11, 18, 7, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc),
    ) == 0.0

    # Configurable Ramadan schedule (09:00-14:30 MA = 09:00-14:30 UTC when UTC+0; check 1 weekday)
    # Using Dec 14 (Mon, UTC+1): 09:00 MA = 08:00 UTC -> 14:30 MA = 13:30 UTC => 5.5h max
    assert bank_hours_between(
        datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc),
        open_hhmm=(9, 0),
        close_hhmm=(14, 30),
    ) == 5.5

    ch, basis = detect_guarantee_channel_and_basis("Caution de 2% à envoyer par email à marche@prov.ma avant ouverture")
    assert ch == "EMAIL_SEPARATE"
    assert basis == "PERCENT_OF_ESTIMATE"
    ch2, basis2 = detect_guarantee_channel_and_basis("Caution provisoire de 2 000 DH déposée au bureau d'ordre")
    assert ch2 == "PHYSICAL_OFFICE"
    assert basis2 == "FIXED_AMOUNT"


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
