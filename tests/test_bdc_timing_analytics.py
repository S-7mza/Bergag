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


def test_caution_enforcement_classifier_and_breakdown():
    from src.engine.bdc_timing_analytics import (
        build_friday_trap_audit,
        classify_caution_enforcement_type,
    )

    # #419983 regression: POST_OPENING ("concurrent retenu") MUST override "sous peine de rejet"
    assert (
        classify_caution_enforcement_type(
            "Le concurrent retenu doit transmettre par email, dans un délai de 24 heures, "
            "la caution provisoire sous peine de rejet."
        )
        == "POST_OPENING_SOFT"
    )
    # #421539 regression (exact live PMP text): typo tolerance "apprès la confirmation"
    assert (
        classify_caution_enforcement_type(
            "Garanties exigées ( échantillons exigés)+une caution de 1000 dhs "
            "dans le délai de 24h apprès la confirmation de son offre."
        )
        == "POST_OPENING_SOFT"
    )
    # #419086 regression (exact live PMP text): "au plus tard le <date>" + bureau d'ordre
    assert (
        classify_caution_enforcement_type(
            "Caution provisoire d'un montant de 5 000.00 dhs déposée au bureau d’ordre "
            "du Conseil Provincial de Guelmim au plus tard le 09/12/2026 à 12H00."
        )
        == "PRE_OPENING_HARD_CHANNEL"
    )
    # Explicit pre-opening text without separate channel -> PRE_OPENING_HARD_TEXT
    assert (
        classify_caution_enforcement_type(
            "Caution provisoire exigée avant la date limite de dépôt des offres."
        )
        == "PRE_OPENING_HARD_TEXT"
    )
    # Explicit pre-opening time beats ambiguous concurrent mention
    assert (
        classify_caution_enforcement_type(
            "Caution provisoire à envoyer par email à x@y.ma avant l'ouverture par le concurrent retenu."
        )
        == "PRE_OPENING_HARD_CHANNEL"
    )
    # Separate channel without timing -> CHANNEL_ONLY_AMBIGUOUS
    assert (
        classify_caution_enforcement_type(
            "Caution provisoire de 5 000 DH (copie par email à marche@org.ma)."
        )
        == "CHANNEL_ONLY_AMBIGUOUS"
    )
    # #428854: bare amount -> AMBIGUOUS_VAGUE
    assert (
        classify_caution_enforcement_type("- Caution de 1 000 dhs - Catalogues et prospectus")
        == "AMBIGUOUS_VAGUE"
    )

    audit = build_friday_trap_audit([
        {
            "portal_id": 419086,
            "buyer": "Buyer Hard",
            "weekday_py": 4,
            "hr": 16,
            "bank_hours": 0.5,
            "deposit_status": "bank_deposit",
            "deposit_amount": "2 000 DH",
            "delivery_channel": "PHYSICAL_OFFICE",
            "enforcement_type": "PRE_OPENING_HARD_CHANNEL",
            "has_pdf": True,
            "devis_received_count": 8,
            "award_status": "attribue",
            "pub_fr": "Fri 11/12 16:00",
            "dl_fr": "Mon 14/12 09:00",
            "garantie_excerpt": "Caution provisoire bureau d'ordre avant l'ouverture",
        },
        {
            "portal_id": 428854,
            "buyer": "Buyer Vague",
            "weekday_py": 4,
            "hr": 17,
            "bank_hours": 0.2,
            "deposit_status": "bank_deposit",
            "deposit_amount": "1 000 DH",
            "delivery_channel": "PORTAL_OR_UNSPECIFIED",
            "enforcement_type": "AMBIGUOUS_VAGUE",
            "has_pdf": False,
            "devis_received_count": 16,
            "award_status": "attribue",
            "pub_fr": "Fri 11/12 17:00",
            "dl_fr": "Sun 13/12 18:00",
            "garantie_excerpt": "- Caution de 1 000 dhs - Catalogues",
        },
        {
            "portal_id": 428855,
            "buyer": "Buyer Infruct",
            "weekday_py": 2,
            "hr": 11,
            "bank_hours": 14.0,
            "deposit_status": "bank_deposit",
            "deposit_amount": "1 500 DH",
            "delivery_channel": "PORTAL_OR_UNSPECIFIED",
            "enforcement_type": "AMBIGUOUS_VAGUE",
            "has_pdf": True,
            "devis_received_count": None,
            "award_status": "infructueux",
            "pub_fr": "Wed 09/12 11:00",
            "dl_fr": "Fri 11/12 11:00",
            "garantie_excerpt": "Caution de 1 500 dhs",
        },
        {
            "portal_id": 419983,
            "buyer": "Buyer Soft",
            "weekday_py": 4,
            "hr": 18,
            "bank_hours": 0.0,
            "deposit_status": "bank_deposit",
            "deposit_amount": "3 000 DH",
            "delivery_channel": "EMAIL_SEPARATE",
            "enforcement_type": "POST_OPENING_SOFT",
            "has_pdf": True,
            "devis_received_count": 14,
            "award_status": "attribue",
            "pub_fr": "Fri 11/12 18:00",
            "dl_fr": "Sun 13/12 18:30",
            "garantie_excerpt": "Le concurrent retenu doit transmettre par email sous peine de rejet",
        },
    ])

    by_sub = {r["subtype"]: r for r in audit["enforcement_breakdown"]}
    assert set(by_sub.keys()) == {
        "PRE_OPENING_HARD_CHANNEL",
        "PRE_OPENING_HARD_TEXT",
        "CHANNEL_ONLY_AMBIGUOUS",
        "AMBIGUOUS_VAGUE",
        "POST_OPENING_SOFT",
    }
    assert by_sub["AMBIGUOUS_VAGUE"]["n"] == 2
    assert by_sub["AMBIGUOUS_VAGUE"]["share_pct"] == 50.0
    assert by_sub["AMBIGUOUS_VAGUE"]["avg_devis"] == 16.0
    assert by_sub["AMBIGUOUS_VAGUE"]["infruct_n"] == 1
    assert by_sub["AMBIGUOUS_VAGUE"]["infruct_pct"] == 50.0
    assert by_sub["AMBIGUOUS_VAGUE"]["pct_att"] == 50.0
    assert by_sub["PRE_OPENING_HARD_CHANNEL"]["fri_pm_avg_devis"] == 8.0
    assert by_sub["POST_OPENING_SOFT"]["avg_devis"] == 14.0
    # Ensure trap_cases carry enforcement_type + provisional_guarantee parity
    tc_map = {tc["portal_id"]: tc for tc in audit["trap_cases"]}
    assert tc_map[419983]["enforcement_type"] == "POST_OPENING_SOFT"
    assert tc_map[419983]["provisional_guarantee"]["enforcement_type"] == "POST_OPENING_SOFT"
    assert tc_map[428854]["enforcement_type"] == "AMBIGUOUS_VAGUE"
    assert tc_map[428854]["has_pdf"] is False
    assert tc_map[428854]["devis_received_count"] == 16
    assert tc_map[419086]["enforcement_type"] == "PRE_OPENING_HARD_CHANNEL"
    assert tc_map[419086]["has_pdf"] is True
