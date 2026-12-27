"""Offline unit tests for 4-layer deterministic pricing limits engine."""

from types import SimpleNamespace

from src.engine.v3.pricing_limits import compute_pricing_limits


def test_ao_10001058064_sdl_needs_quotes_when_wbs_divergent():
    ao = SimpleNamespace(
        estimation_mad=563880.0,
        caution_provisoire_mad=14000.0,
        contract_form="reconductible",
        attribution_mode="Mieux-disante (Art. 43–44)",
    )
    dce = (
        "Conformément au règlement des marchés de Casablanca Prestations.\n"
        "Le marché reconductible portera sur une durée d'une année, sans excéder trois années consécutives.\n"
        "Entretien systématique (global annuel).\n"
        "Le paiement sera effectué tous les six mois.\n"
        "Durée de garantie minimale est de trois (3) ans.\n"
        "Cautionnement définitif fixé à 3%.\n"
        "Pénalité forfaitaire par jour calendaire de retard de 500,00 Dhs, plafonnée à 10%.\n"
    )
    gc = {
        "total_base_cost_ht": 61417.76,
        "tva_rate_used": 20.0,
        "cost_reliability": "LOW_HEURISTIC",
        "triangulation_status": "DIVERGENT_LOW",
        "cps_terms": {"payment_days": 180, "warranty_months": 36, "caution_pct": 2.48},
    }
    pl = compute_pricing_limits(
        source_type="ao",
        title="ENTRETIEN ET MAINTENANCE DES PONTS BASCULES ELECTRONIQUES",
        main_category="Services",
        ao_detail=ao,
        dce_text=dce,
        grounded_cost=gc,
        is_closed_pending_award=True,
    )
    assert pl["regulation_regime"] == "internal_sdl"
    assert pl["thresholds_source"] == "DEFAULT_INDICATIVE"
    assert pl["estimation_mad_ttc"] == 563880.0
    assert pl["estimation_mad_ht"] == 469900.0
    assert pl["estimation_scope"] == "annual"
    assert pl["reconductible_max_years"] == 3
    assert pl["legal_low_ttc"] == 422910.0
    assert pl["legal_ceiling_ttc"] == 676656.0
    assert pl["caution_provisoire_mad"] == 14000.0
    assert pl["caution_pct_of_estimation"] == 2.48
    assert pl["caution_definitive_pct"] == 3.0
    assert pl["payment_days"] == 180
    assert pl["warranty_months"] == 36
    assert pl["penalty_per_day_mad"] == 500.0
    assert pl["penalty_cap_pct"] == 10.0
    assert pl["economic_floor_reliable"] is False
    assert pl["hard_floor_ttc"] == 422910.0
    assert pl["hard_floor_driver"] == "LEGAL_ABNORMALLY_LOW"
    assert pl["profitability_status"] == "NEEDS_QUOTES"
    assert pl["bar"]["legal_low_pct"] is not None
    assert pl["bar"]["break_even_pct"] is None  # unreliable floor must NOT plot as truth


def test_explicit_llm_evidence_overrides_default_thresholds_and_flags_missing_bpde_qty():
    ao = SimpleNamespace(
        estimation_mad=1000000.0,
        caution_provisoire_mad=20000.0,
        contract_form="ordinaire",
        attribution_mode="Moins-disante",
    )
    ev = {
        "regulation_regime": "internal_sdl",
        "regulation_source_quote": "Art. 15 du règlement interne: -30% / +15%",
        "abnormally_low_pct": -30,
        "excessive_high_pct": 15,
        "estimation_scope": "annual",
        "award_mode": "moins_disante",
        "bpde_lines": [
            {"ref": "N°01-4", "designation": "Kit Mettler Toledo IND246PDX", "qty": None, "qty_ocr_status": "missing_verify_pdf"},
        ],
    }
    pl = compute_pricing_limits(
        source_type="ao",
        title="Fourniture de matériel",
        main_category="Fournitures",
        ao_detail=ao,
        llm_evidence=ev,
    )
    assert pl["thresholds_source"] == "DOCUMENT_EXPLICIT"
    assert pl["legal_low_ttc"] == 700000.0
    assert pl["legal_ceiling_ttc"] == 1150000.0
    assert pl["award_mode"] == "moins_disante"
    assert len(pl["bpde_missing_qty_alerts"]) == 1
    assert "N°01-4" in pl["bpde_missing_qty_alerts"][0]


def test_economic_break_even_above_legal_low_and_above_ceiling():
    ao = SimpleNamespace(estimation_mad=500000.0, caution_provisoire_mad=10000.0, contract_form="ordinaire", attribution_mode="Mieux-disante")
    # Reliable cost 400k HT = 480k TTC -> above legal low (375k), below ceiling (600k)
    pl_ok = compute_pricing_limits(
        source_type="ao", title="Services IT", main_category="Services", ao_detail=ao,
        grounded_cost={"total_base_cost_ht": 400000.0, "tva_rate_used": 20.0, "cost_reliability": "HIGH", "triangulation_status": "ALIGNED"},
    )
    assert pl_ok["hard_floor_driver"] == "ECONOMIC_BREAK_EVEN"
    assert pl_ok["hard_floor_ttc"] == 480000.0
    assert pl_ok["profitability_status"] == "VIABLE"

    # Reliable cost 550k HT = 660k TTC -> above ceiling (600k) => UNPROFITABLE_BELOW_COST
    pl_loss = compute_pricing_limits(
        source_type="ao", title="Services IT", main_category="Services", ao_detail=ao,
        grounded_cost={"total_base_cost_ht": 550000.0, "tva_rate_used": 20.0, "cost_reliability": "HIGH", "triangulation_status": "ALIGNED"},
    )
    assert pl_loss["profitability_status"] == "UNPROFITABLE_BELOW_COST"


def test_bdc_cap_clamps_ceiling_to_500k_ttc():
    pl = compute_pricing_limits(
        source_type="bdc",
        title="Achat de fournitures de bureau",
        main_category="Fournitures",
        ao_detail=None,
        grounded_cost={"total_base_cost_ht": 200000.0, "tva_rate_used": 20.0, "cost_reliability": "HIGH", "triangulation_status": "ALIGNED"},
    )
    assert pl["bdc_cap_applied"] is True
    assert pl["hard_ceiling_ttc"] == 500000.0
    assert pl["hard_ceiling_driver"] == "BDC_ART91_CAP"


def test_parse_api_json_tolerates_trailing_commas_and_outer_braces():
    from src.engine.ai_runner import parse_api_json

    raw = 'Voici le résultat:\n```json\n{"a": 1, "b": [1, 2,],}\n```'
    # Strip trailing fence then outer-brace + trailing comma recovery
    assert parse_api_json('{"a": 1, "b": [1, 2,],}') == {"a": 1, "b": [1, 2]}
    assert parse_api_json('note {"ok": true,} fin') == {"ok": True}
    assert parse_api_json(raw) == {"a": 1, "b": [1, 2]}
