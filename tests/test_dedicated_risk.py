from datetime import datetime, timezone
from src.engine.dedicated_risk import compute_business_hours, evaluate_dedicated_risk


def test_clean_bdc_returns_none():
    res = evaluate_dedicated_risk(
        source_type="bdc",
        published_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        deadline_at=datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc),
        title="Achat de matériel informatique",
        buyer_stats={"total_with_devis": 10, "single_devis_count": 1, "total_awards": 10, "top_winner_wins": 2, "top_winner_share": 0.2},
    )
    assert res is None


def test_friday_evening_trap_business_hours_and_watch_tier():
    # Friday Dec 4, 2026 16:00 -> Monday Dec 7, 2026 09:00 = 65h raw, but ONLY 1.0 real working hour!
    biz_h = compute_business_hours(
        datetime(2026, 12, 4, 16, 0),
        datetime(2026, 12, 7, 9, 0),
    )
    assert biz_h == 1.0

    res = evaluate_dedicated_risk(
        source_type="bdc",
        published_at=datetime(2026, 12, 4, 16, 0),
        deadline_at=datetime(2026, 12, 7, 9, 0),
        title="Travaux d'aménagement",
    )
    assert res is not None
    assert res["level"] == "watch"
    assert res["business_hours"] == 1.0
    assert res["pillars"]["business_hours"] >= 26
    assert any("ouvrées" in r for r in res["reasons"])


def test_48h_plus_captured_buyer_flagged_high():
    res = evaluate_dedicated_risk(
        source_type="bdc",
        published_at="03/12/2026 11:00",
        deadline_at="05/12/2026 11:00",
        title="Fourniture de bureau",
        buyer_stats={
            "total_awards": 11,
            "top_winner_name": "ZRY TRAVAUX DIVERS",
            "top_winner_wins": 8,
            "top_winner_share": 0.727,
            "avg_devis": 35.5,
            "z_score": 12.4,
            "total_with_devis": 11,
            "single_devis_count": 0,
        },
    )
    assert res is not None
    assert res["level"] == "high"
    assert res["score"] >= 60
    assert res["dominant_winner"]["name"] == "ZRY TRAVAUX DIVERS"
    assert res["pillars"]["buyer_capture"] >= 40


def test_poison_pill_bundling_and_burst_flagged_high():
    res = evaluate_dedicated_risk(
        source_type="bdc",
        published_at="03/12/2026 19:00",
        deadline_at="05/12/2026 19:00",
        title="Travaux divers et achats urgents",
        items_text="Climatisation split, peinture murale, ordinateur portable, pneus et pause-café",
        line_item_count=2,
        attachment_available=False,
        same_day_count=6,
    )
    assert res is not None
    assert res["level"] == "high"
    assert res["score"] >= 60
    assert res["pillars"]["spec_structure"] > 0
    assert res["pillars"]["burst_split"] == 15


def test_proprietary_lockin_or_regularization_flagged_high():
    res = evaluate_dedicated_risk(
        source_type="bdc",
        published_at="01/12/2026 10:00",
        deadline_at="08/12/2026 13:00",
        title="Achat de réactifs",
        items_text="Pour automate capillaire ABI PRISM 3500, déjà acquis et inventorié par l’établissement.",
    )
    assert res is not None
    assert res["level"] == "high"
    assert res["score"] >= 60
    assert res["pillars"]["lockin_terms"] == 60
