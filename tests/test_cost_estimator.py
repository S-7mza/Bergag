from types import SimpleNamespace

from src.engine.cost_estimator import CostEstimator


def test_gpu_workstation_425550_not_15k_floor():
    items = [
        SimpleNamespace(
            item_order=1,
            designation="Station de calcul haute performance pour calcul GPU, intelligence artificielle",
            technical_specs="Carte graphique dédiée 16 Go GDDR7, >= 8900 cœurs CUDA, >= 1300 TOPS, 32 Go DDR5, écran 27 pouces IPS, Windows 11 Pro",
            unit="U",
            quantity=1,
        )
    ]
    res = CostEstimator.estimate_tender(
        portal_id=425550,
        source_type="bdc",
        title="Achat d'une station de calcul au profit de l'ENSA Berrechid",
        line_items=items,
        target_margin_pct=22.0,
        default_logistics_mad=1500.0,
    )
    assert res["base_cost_ht"] == 65000.0
    assert res["cost_min_ht"] == 48000.0
    assert res["cost_max_ht"] == 95000.0
    assert res["is_sourced"] is False
    assert res["estimation_source"] == "auto_specs_heuristic"
    assert res["line_estimates"][0]["category"] == "Station Calcul GPU / IA Haute Perf."
    # (65000 + 1500) * 1.22 * 1.20 = 97356.0
    assert res["recommended_bid_ttc"] == 97356.0


def test_metric_cabling_uses_linear_rate():
    items = [
        SimpleNamespace(
            item_order=1,
            designation="Fourniture et pose câble réseau Cat6 FTP",
            technical_specs="Pose sous goulotte avec raccordement",
            unit="ml",
            quantity=500,
        )
    ]
    res = CostEstimator.estimate_tender(
        portal_id=999001,
        source_type="bdc",
        title="Extension câblage informatique",
        line_items=items,
    )
    # 500 ml * 35 DH/ml = 17500 DH HT (not 500 * 3500 capped at 350k)
    assert res["base_cost_ht"] == 17500.0
    assert res["line_estimates"][0]["category"] == "Câblage & Pose (ml)"


def test_ao_estimation_anchoring():
    items = [
        SimpleNamespace(item_order=1, designation="Serveur rack Xeon", technical_specs="", unit="U", quantity=2),
        SimpleNamespace(item_order=2, designation="Switch PoE 48 ports", technical_specs="", unit="U", quantity=4),
    ]
    res = CostEstimator.estimate_tender(
        portal_id=10001060000,
        source_type="ao",
        title="Infrastructure serveur et réseau",
        line_items=items,
        ao_estimation_mad=360000.0,
        target_margin_pct=25.0,
    )
    assert res["is_sourced"] is True
    assert res["estimation_source"] == "ao_estimation"
    # 360000 / 1.20 / 1.25 = 240000 HT total
    assert abs(res["base_cost_ht"] - 240000.0) < 5.0
    assert abs(res["recommended_bid_ttc"] - 360000.0) < 10.0
    assert res["statutory_cap_mad"] is None


def test_user_override_exact_math_and_art91_cap_warning():
    items = [
        SimpleNamespace(item_order=1, designation="Station GPU", technical_specs="", unit="U", quantity=1),
    ]
    res = CostEstimator.estimate_tender(
        portal_id=425550,
        source_type="bdc",
        title="Station GPU",
        line_items=items,
        saved_override={
            "line_costs_ht": {"1": 72000.0},
            "logistics_cost_mad": 2000.0,
            "target_margin_pct": 22.0,
            "tva_rate": 20.0,
        },
    )
    assert res["is_sourced"] is True
    assert res["estimation_source"] == "user_override"
    assert res["base_cost_ht"] == 72000.0
    # (72000 + 2000) * 1.22 * 1.20 = 108336.0
    assert res["recommended_bid_ttc"] == 108336.0
    assert res["is_within_statutory_cap"] is True

    # Verify Art. 91 cap alert when exceeding 500k TTC
    over = CostEstimator.estimate_tender(
        portal_id=425550,
        source_type="bdc",
        title="Station GPU",
        line_items=items,
        saved_override={
            "line_costs_ht": {"1": 400000.0},
            "logistics_cost_mad": 0.0,
            "target_margin_pct": 20.0,
        },
    )
    assert over["recommended_bid_ttc"] == 576000.0
    assert over["is_within_statutory_cap"] is False
    assert any("500 000 DH" in w for w in over["warnings"])


def test_unquantified_ao_lot_placeholders_never_use_5k_fallback():
    """Regression for AO #10001072920: 6 '1 Lot' headers without DCE/estimation must NOT invent 31,500 DH HT."""
    lots = [
        SimpleNamespace(item_order=i, designation=d, technical_specs="", unit="Lot", quantity=1.0)
        for i, d in enumerate([
            "Mobilier de Bureau",
            "Matériel informatique",
            "Matériel de cuisine",
            "Matériel de coiffure",
            "Matériel de literie et de couchage",
            "Matériel audiovisuel",
        ], 1)
    ]
    res = CostEstimator.estimate_tender(
        portal_id=10001072920,
        source_type="ao",
        title="Fourniture d'équipements en 6 lots",
        line_items=lots,
        ao_estimation_mad=None,
    )
    assert res["base_cost_ht"] == 0.0
    assert res["logistics_cost_mad"] == 0.0
    assert res["recommended_bid_ttc"] == 0.0
    assert res["is_priceable"] is False
    assert res["has_unquantified_ao_lots"] is True
    assert res["unreliable_reason"] is not None

    # With an official AO estimation or manual override, pricing works cleanly again
    res_est = CostEstimator.estimate_tender(
        portal_id=10001072920,
        source_type="ao",
        title="Fourniture d'équipements en 6 lots",
        line_items=lots,
        ao_estimation_mad=4_000_000.0,
    )
    assert res_est["is_priceable"] is True
    assert res_est["has_unquantified_ao_lots"] is False
    assert res_est["base_cost_ht"] > 0


def test_decree_2_22_431_price_zones_and_single_word_similarity_cap():
    from src.engine.cost_estimator import compute_ao_price_zones
    from src.engine.award_similarity import AwardSimilarityEngine

    z_fourn = compute_ao_price_zones(1_000_000.0, "Fourniture de matériel informatique")
    assert z_fourn is not None
    assert z_fourn["rule_key"] == "default"
    assert z_fourn["oab_pct"] == -25.0
    assert z_fourn["oab_threshold_mad"] == 750_000.0
    assert z_fourn["excessive_threshold_mad"] == 1_200_000.0

    z_trav = compute_ao_price_zones(2_000_000.0, "Travaux de construction de voirie")
    assert z_trav is not None
    assert z_trav["rule_key"] == "travaux"
    assert z_trav["oab_pct"] == -20.0
    assert z_trav["oab_threshold_mad"] == 1_600_000.0
    assert z_trav["excessive_threshold_mad"] == 2_400_000.0

    assert compute_ao_price_zones(None, "Fournitures") is None

    # Single broad word "informatique" must NOT score ~74%
    from datetime import datetime, timezone
    score, same_buyer, matched = AwardSimilarityEngine.score_award_similarity(
        tender_tokens=["informatique", "logiciels"],
        tender_bigrams=set(),
        tender_buyer_norm="chu rabat",
        award_title="Fourniture de consommables informatique",
        award_buyer="Ministere Sante",
        published_at=datetime.now(timezone.utc),
        title_tokens=["informatique"],
    )
    assert matched == ["informatique"]
    assert score <= 35.0
    assert same_buyer is False
