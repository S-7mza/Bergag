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


def test_p0_drone_436267_boilerplate_portail_and_ha_unit_never_45k_x_345():
    """Regression for BDC #436267: 'Portail Marocain des Marchés Publics' in specs + HA must NOT trigger 45k x 345."""
    items = [
        SimpleNamespace(
            item_order=1,
            designation=(
                "Réalisation d'une prise de vues aériennes par drone, établissement des ortho-images "
                "et des plans de restitution pour des localités relevant du ressort territorial de "
                "l'agence urbaine de Beni Mellal"
            ),
            technical_specs=(
                "Voir cahier des charges NB 1 : En complément du dépôt de leurs offres sur le "
                "Portail Marocain des Marchés Publics, les concurrents sont invités à transmettre "
                "leurs attestations ONIGT."
            ),
            unit="HA",
            quantity=345.0,
        )
    ]
    res = CostEstimator.estimate_tender(
        portal_id=436267,
        source_type="bdc",
        title="Prise de vues aériennes par drone Beni Mellal",
        line_items=items,
    )
    ln = res["line_estimates"][0]
    assert ln["unit_cost_ht"] is None
    assert ln["line_total_ht"] is None
    assert ln["price_status"] == "NEEDS_SOURCE"
    assert ln["pricing_basis"] == "PER_AREA"
    assert ln["match_trace"]["rule"] == "3b_area"
    assert res["base_cost_ht"] == 0.0
    assert res["logistics_cost_mad"] == 0.0
    assert res["recommended_bid_ttc"] == 0.0
    assert res["is_priceable"] is False
    assert res["unresolved_lines_count"] == 1
    assert res["priced_lines_count"] == 0


def test_p0_unclassified_print_catering_and_forfait_qty_guard():
    """Copies, catering meals mentioning 'formateurs', and forfait rules with qty > 1 return NEEDS_SOURCE."""
    items = [
        SimpleNamespace(item_order=1, designation="Tirage et photocopie d'examens", technical_specs="", unit="COPIE", quantity=340000),
        SimpleNamespace(item_order=2, designation="Repas de midi pour participants et formateurs", technical_specs="", unit="REPAS", quantity=2100),
        SimpleNamespace(item_order=3, designation="Développement module portail web", technical_specs="", unit="U", quantity=3),
        SimpleNamespace(item_order=4, designation="Fourniture consommables divers non catalogués", technical_specs="", unit="U", quantity=50),
        SimpleNamespace(item_order=5, designation="Ordinateur portable professionnel", technical_specs="", unit="U", quantity=0),
    ]
    res = CostEstimator.estimate_tender(
        portal_id=999002,
        source_type="bdc",
        title="Divers achats et formation",
        line_items=items,
    )
    by_order = {ln["item_order"]: ln for ln in res["line_estimates"]}
    assert by_order[1]["price_status"] == "NEEDS_SOURCE"
    assert by_order[1]["unit_cost_ht"] is None
    assert by_order[2]["price_status"] == "NEEDS_SOURCE"
    assert by_order[2]["pricing_basis"] == "PER_PERSON"
    assert by_order[3]["price_status"] == "NEEDS_SOURCE"
    assert by_order[3]["match_trace"]["rule"] == "9b_dev_guarded_qty"
    assert by_order[4]["price_status"] == "NEEDS_SOURCE"
    assert by_order[4]["unit_cost_ht"] is None
    assert by_order[5]["price_status"] == "INVALID_INPUT"
    assert by_order[5]["quantity"] is None
    assert by_order[5]["quantity_invalid"] is True
    assert res["is_priceable"] is False
    assert res["unresolved_lines_count"] == 4
    assert res["invalid_lines_count"] == 1
    assert res["is_complete_estimate"] is False


def test_p0_partial_subtotal_and_sanity_warning():
    """Known line is summed separately from unknown lines; >500k BDC emits PRICING_SANITY_WARNING."""
    items = [
        SimpleNamespace(item_order=1, designation="Ordinateur portable pro", technical_specs="", unit="U", quantity=2),
        SimpleNamespace(item_order=2, designation="Prestation spécifique non cataloguée", technical_specs="", unit="U", quantity=10),
    ]
    res = CostEstimator.estimate_tender(
        portal_id=999003,
        source_type="bdc",
        title="Achat mixte",
        line_items=items,
    )
    assert res["is_priceable"] is True
    assert res["is_complete_estimate"] is False
    assert res["priced_lines_count"] == 1
    assert res["unresolved_lines_count"] == 1
    # Only the 2 laptops (2 * 9,500 = 19,000) are included in base_cost_ht
    assert res["base_cost_ht"] == 19000.0
    assert any("Sous-total partiel" in w for w in res["warnings"])

    over = CostEstimator.estimate_tender(
        portal_id=999004,
        source_type="bdc",
        title="Gros lot",
        line_items=[SimpleNamespace(item_order=1, designation="PC", technical_specs="", unit="U", quantity=1)],
        saved_override={"line_costs_ht": {"1": 450000.0}, "logistics_cost_mad": 0.0, "target_margin_pct": 20.0},
    )
    assert over["pricing_warning_type"] == "PRICING_SANITY_WARNING"
    assert any("cumul annuel Art. 91" in w for w in over["warnings"])


def test_p0_single_unit_dev_still_estimates_and_strips_boilerplate():
    """A genuine qty=1 web portal dev still estimates 45k HT, while boilerplate 'Portail' in specs does not."""
    genuine = CostEstimator.estimate_tender(
        portal_id=999005,
        source_type="bdc",
        title="Refonte portail web institutionnel",
        line_items=[SimpleNamespace(item_order=1, designation="Développement d'un portail web", technical_specs="", unit="Forfait", quantity=1)],
    )
    ln = genuine["line_estimates"][0]
    assert ln["price_status"] == "ESTIMATED"
    assert ln["pricing_basis"] == "FIXED_PRICE"
    assert ln["unit_cost_ht"] == 45000.0
    assert ln["match_trace"]["field"] == "designation"
    assert ln["match_trace"]["rule"] == "9b_dev"

    boilerplate_only = CostEstimator.estimate_tender(
        portal_id=999006,
        source_type="bdc",
        title="Achat de chaises de bureau",
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation="Chaise visiteur ergonomique",
                technical_specs="Dépôt des offres sur le Portail Marocain des Marchés Publics (www.marchespublics.gov.ma).",
                unit="U",
                quantity=1,
            )
        ],
    )
    assert boilerplate_only["line_estimates"][0]["price_status"] == "NEEDS_SOURCE"
    assert boilerplate_only["line_estimates"][0]["unit_cost_ht"] is None


def test_p1_consumables_specs_bleed_part_numbers_and_metric_default():
    """Regressions from the remaining 19 over-500k BDCs after P0."""
    items = [
        SimpleNamespace(item_order=1, designation="Toner pour photocopieur Konica Minolta bizhub", technical_specs="", unit="Unité", quantity=10),
        SimpleNamespace(item_order=2, designation="PILES CMOS CR2032", technical_specs="Compatible serveur HP", unit="Unité", quantity=80),
        SimpleNamespace(item_order=3, designation="Câble HDMI 5 m (PC-8675-5-2.0) ou équivalent", technical_specs="", unit="U", quantity=45),
        SimpleNamespace(item_order=4, designation="Logitech M185 Souris Sans Fil pour ordinateur", technical_specs="", unit="Unité", quantity=20),
        SimpleNamespace(item_order=5, designation="Impression de diplôme en couleur papier spécial", technical_specs="Fournir un scanner ou PDF", unit="U", quantity=4650),
        SimpleNamespace(item_order=6, designation="Bureau directeur en bois MDF placage bois", technical_specs="Caisson pour unite centrale intégré", unit="U", quantity=40),
        SimpleNamespace(item_order=7, designation="Fourniture et livraison de bois de chauffage", technical_specs="", unit="KG", quantity=313700),
        SimpleNamespace(item_order=8, designation="Forfait séminaire", technical_specs="Inclut ecran de projection", unit="journée-personne", quantity=364),
        SimpleNamespace(item_order=9, designation="Switch réseau de 05 Ports non managé", technical_specs="", unit="U", quantity=30),
        SimpleNamespace(item_order=10, designation="Réfection des joints d'étanchéité silicone", technical_specs="Application propre sans bavures", unit="ENS", quantity=1),
    ]
    res = CostEstimator.estimate_tender(
        portal_id=999007,
        source_type="bdc",
        title="Divers achats P1",
        line_items=items,
    )
    by_order = {ln["item_order"]: ln for ln in res["line_estimates"]}
    assert by_order[1]["category"] == "Consommables Impression"
    assert by_order[1]["unit_cost_ht"] == 650.0
    assert by_order[2]["category"] == "Accessoire / Consommable IT"
    assert by_order[2]["unit_cost_ht"] == 150.0
    assert by_order[3]["category"] == "Accessoire / Consommable IT"
    assert by_order[3]["unit_cost_ht"] == 150.0
    assert by_order[4]["category"] == "Accessoire / Consommable IT"
    assert by_order[4]["unit_cost_ht"] == 150.0
    assert by_order[5]["price_status"] == "NEEDS_SOURCE"
    assert by_order[6]["price_status"] == "NEEDS_SOURCE"
    assert by_order[7]["price_status"] == "NEEDS_SOURCE"
    assert by_order[8]["price_status"] == "NEEDS_SOURCE"
    assert by_order[8]["pricing_basis"] == "PER_PERSON"
    assert by_order[9]["category"] == "Switch Bureau Non Managé"
    assert by_order[9]["unit_cost_ht"] == 350.0
    assert by_order[10]["price_status"] == "NEEDS_SOURCE"
    assert res["article_91_compliance"]["status"] == "NOT_EVALUATED_HERE"


def test_p1_art44_etudes_disables_auto_oab():
    from src.engine.cost_estimator import compute_ao_price_zones

    z_etudes = compute_ao_price_zones(1_000_000.0, "Études techniques et suivi des travaux d'alimentation")
    assert z_etudes is not None
    # Contains 'travaux' in follow-up phrase — confirm travaux precedence check doesn't misbehave;
    # test pure études title below
    z_pure = compute_ao_price_zones(1_000_000.0, "Étude architecturale et schéma directeur informatique")
    assert z_pure is not None
    assert z_pure["rule_key"] == "etudes"
    assert z_pure["oab_pct"] is None
    assert z_pure["oab_threshold_mad"] is None
    assert z_pure["auto_oab_applicable"] is False
    assert z_pure["excessive_threshold_mad"] == 1_200_000.0
    assert "cps_principal_unit_prices_check" in z_pure


def test_p2_structured_cost_components_evidence_and_4d_confidence():
    items = [
        SimpleNamespace(item_order=1, designation="Ordinateur portable pro", technical_specs="", unit="U", quantity=2),
    ]
    # Unverified manual override (no supplier_quote ref) stays MANUAL_UNVERIFIED / UNVERIFIED
    unv = CostEstimator.estimate_tender(
        portal_id=999010,
        source_type="bdc",
        title="PC portables",
        line_items=items,
        saved_override={
            "line_costs_ht": {"1": 8000.0},
            "cost_components_ht": {
                "transport_ht": 600.0,
                "installation_ht": 900.0,
                "guarantee_fees_ht": 250.0,
                "warranty_ht": 400.0,
            },
        },
    )
    assert unv["cost_breakdown_mode"] == "structured_components"
    assert unv["logistics_cost_mad"] == 2150.0
    assert unv["cost_components_ht"]["guarantee_fees_ht"] == 250.0
    assert unv["amount_semantics"] == "MANUAL_LANDED_COST"
    ln_u = unv["line_estimates"][0]
    assert ln_u["price_status"] == "MANUAL_UNVERIFIED"
    assert ln_u["evidence"]["verification_status"] == "UNVERIFIED"
    assert ln_u["confidence_dimensions"]["price_evidence"] == "low"

    # With supplier_quote reference, line upgrades to VERIFIED and evidence confidence becomes high
    ver = CostEstimator.estimate_tender(
        portal_id=999010,
        source_type="bdc",
        title="PC portables",
        line_items=items,
        saved_override={
            "line_costs_ht": {"1": 8000.0},
            "line_evidence": {
                "1": {
                    "source_type": "supplier_quote",
                    "source_reference": "DEV-DISWAY-2026-114",
                    "observed_at": "2026-12-25",
                    "valid_until": "2027-01-25",
                }
            },
        },
    )
    assert ver["amount_semantics"] == "VERIFIED_LANDED_COST"
    assert ver["verified_lines_count"] == 1
    assert ver["line_estimates"][0]["price_status"] == "VERIFIED"
    assert ver["line_estimates"][0]["evidence"]["source_reference"] == "DEV-DISWAY-2026-114"
    assert ver["confidence_dimensions"]["price_evidence"] == "high"


def test_p3_market_price_scenarios_separate_from_cost():
    from src.engine.cost_estimator import build_market_price_scenarios

    res = build_market_price_scenarios(
        price_stats={"count": 6, "p25_mad": 36000.0, "median_mad": 48000.0, "p75_mad": 60000.0, "avg_similarity_pct": 62.0},
        total_cost_ht=30000.0,
        tva_rate=20.0,
    )
    assert res["reference_type"] == "MARKET_SELL_PRICE_REFERENCE"
    assert res["available"] is True
    assert res["confidence"] == "high"
    keys = [s["key"] for s in res["scenarios"]]
    assert keys == ["break_even", "competitive_p25", "target_median", "upper_p75"]
    assert res["scenarios"][0]["price_ttc"] == 36000.0
    assert res["scenarios"][2]["implied_ht"] == 40000.0
    assert "non normalis" in res["normalization_warning"].lower()

    empty = build_market_price_scenarios(price_stats={"count": 0, "median_mad": 0.0})
    assert empty["available"] is False
    assert empty["confidence"] == "none"


def test_procurement_compliance_engine_separates_sanity_warning_from_art91_risk():
    from src.engine.cost_estimator import CostEstimator
    from src.engine.procurement_compliance import ProcurementComplianceEngine

    # 1. High simulated BDC without cumulative buyer spend => commercial warning ONLY, NOT legal violation
    c1 = ProcurementComplianceEngine.evaluate(source_type="bdc", recommended_bid_ttc=600000.0)
    assert c1["engine_version"] == "1.0.0"
    assert c1["pricing_warning_type"] == "PRICING_SANITY_WARNING"
    assert c1["article_91_compliance"]["status"] == "NOT_EVALUATED_HERE"

    # 2. Small single BDC that pushes cumulative annual buyer spend > 500k => ARTICLE_91_COMPLIANCE_RISK
    c2 = ProcurementComplianceEngine.evaluate(
        source_type="bdc",
        recommended_bid_ttc=120000.0,
        buyer_cumulative_year_mad=420000.0,
        annex4_eligible=True,
    )
    assert c2["pricing_warning_type"] is None
    assert c2["article_91_compliance"]["status"] == "ARTICLE_91_COMPLIANCE_RISK"
    assert "CUMULATIVE_CAP_EXCEEDED" in c2["article_91_compliance"]["risk_flags"]
    assert c2["is_within_statutory_cap"] is False

    # 3. Outside Annex 4 => ARTICLE_91_COMPLIANCE_RISK even under 500k
    c3 = ProcurementComplianceEngine.evaluate(
        source_type="bdc",
        recommended_bid_ttc=50000.0,
        buyer_cumulative_year_mad=0.0,
        annex4_eligible=False,
    )
    assert c3["article_91_compliance"]["status"] == "ARTICLE_91_COMPLIANCE_RISK"
    assert "OUTSIDE_ANNEX_4" in c3["article_91_compliance"]["risk_flags"]

    # 4. Within cap + Annex 4 confirmed => WITHIN_CAP
    c4 = ProcurementComplianceEngine.evaluate(
        source_type="bdc",
        recommended_bid_ttc=100000.0,
        buyer_cumulative_year_mad=200000.0,
        annex4_eligible=True,
    )
    assert c4["article_91_compliance"]["status"] == "WITHIN_CAP"
    assert c4["is_within_statutory_cap"] is True

    # 5. CostEstimator delegates cleanly and exposes compliance_engine_version
    est = CostEstimator.estimate_tender(
        portal_id=777001,
        source_type="bdc",
        title="Achat PC portables",
        line_items=[SimpleNamespace(item_order=1, designation="PC portable", technical_specs="", quantity=10, unit="U")],
        saved_override={"line_costs_ht": {"1": 8000.0}},
        buyer_cumulative_year_mad=450000.0,
        annex4_eligible=True,
    )
    assert est["compliance_engine_version"] == "1.0.0"
    assert est["article_91_compliance"]["status"] == "ARTICLE_91_COMPLIANCE_RISK"
    assert est["article_91_compliance"]["projected_cumulative_mad"] > 500000.0






def test_ipad_air_with_charger_specs_never_classified_as_150dh_accessory():
    """Regression for /avis/437092: iPad Air 11" (puce M4) with charger/cable specs must not be 150 DH."""
    item = SimpleNamespace(
        item_order=1,
        designation="Article 1",
        technical_specs="Tablette numérique professionnelle iPad Air 11 pouces (puce M4), 256 Go, avec chargeur USB-C et clavier.",
        unit="U",
        quantity=1,
    )
    res = CostEstimator.estimate_tender(
        portal_id=437092,
        source_type="bdc",
        title="Achat de matériel informatique dans le cadre du projet SCHISTES",
        line_items=[item],
    )
    ln = res["line_estimates"][0]
    assert ln["category"] != "Accessoire / Consommable IT"
    assert ln["unit_cost_ht"] != 150.0
