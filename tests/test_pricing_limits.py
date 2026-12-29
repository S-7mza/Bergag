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


def test_deterministic_retenue_garantie_and_bpde_lines_from_scanned_ocr():
    ocr_text = """
ARTICLE 10 : GARANTIE ET RETENUE DE GARANTIE. 3
ARTICLE 11 : MODALITES DE RECEPTION

BORDEREAU DES PRIX-DETAIL ESTIMATIF N°01 mme
Entretien et Maintenance des ponts bascules 10
BORDEREAU DES PRIX-DETAIL ESTIMATIF N°02 sn
Entretien et Maintenance 11

ARTICLE 10 : GARANTIE ET RETENUE DE GARANTIE
La retenue de garantie est fixée à 7% (sept pour cent) du montant initial du marché T.V.A.
comprise.

BORDEREAU DES PRIX-DETAIL ESTIMATIF N°01
Entretien et Maintenance des ponts bascules électroniques installés au Marché de Gros
N° de
prix Désignation de la prestation
Entretien systématique (global annuel)
Entretien 6 fois par an et par pont bascule (entretien bimestriel)
Etalonnage (global annuel) validé par un organisme agréé (étalonnage 1 fois par an)
Réparation et Dépannage
Fourniture de Kit Indicateur de Pesage Mettler Toledo IND246PDX
Unité Quantité
Intervention
Intervention 6
Intervention 36
(Signature et cachet du concurrent)

BORDEREAU DES PRIX-DETAIL ESTIMATIF N°02
Entretien et Maintenance des ponts bascules électroniques et pèses-palettes
Désignation de la prestation Unité Quantité
Entretien systématique (global annuel)
1 Entretien 6 fois par an et par pont bascule Intervention 12
Entretien systématique (global annuel)
2 Entretien 2 fois par an et par pèse palettes Intervention 6
Etalonnage annuel des ponts bascule validé
3 par un organisme agréé Intervention 2
Etalonnage annuel des pèses-palettes validé
4 par un organisme agréé Intervention 3
5 Réparation et Dépannage Intervention 14
Fourniture de Kit Indicateur de Pesage de
6 marque Mettler Toledo IND246PDX U 1
7 Fourniture de Kit indicateur BREHM ou équivalent pour pèse-Palette
(Signature et cachet du concurrent)
"""
    pl = compute_pricing_limits(
        source_type="ao",
        title="Entretien et maintenance ponts bascules",
        main_category="Services",
        ao_detail=SimpleNamespace(estimation_mad=563880.0, caution_provisoire_mad=14000.0),
        dce_text=ocr_text,
        llm_evidence={
            "retenue_garantie_pct": None,
            "bpde_lines": [{"ref": "1", "designation": "Résumé LLM", "qty": 1, "qty_ocr_status": "ok"}],
        },
    )
    assert pl["retenue_garantie_pct"] == 7.0
    assert pl["source_tags"]["retenue_garantie_pct"] == "DOCUMENT_REGEX"
    assert pl["source_tags"]["bpde_lines"] == "DOCUMENT_REGEX"

    lines = pl["bpde_lines"]
    by_ref = {ln["ref"]: ln for ln in lines}
    assert len(lines) == 11, f"expected 11 BPDE lines, got {len(lines)}: {lines}"

    # BPDE01 is column-separated with 2 qty pairs vs 4 items -> flagged ambiguous, never misaligned
    for i in range(1, 5):
        assert by_ref[f"BPDE01-P{i}"]["qty"] is None
        assert by_ref[f"BPDE01-P{i}"]["qty_ocr_status"] == "ambiguous"

    # BPDE02 rows 1..6 parsed with exact inline quantities; row 7 flagged missing_verify_pdf
    assert by_ref["BPDE02-P1"]["qty"] == 12.0
    assert by_ref["BPDE02-P2"]["qty"] == 6.0
    assert by_ref["BPDE02-P3"]["qty"] == 2.0
    assert by_ref["BPDE02-P4"]["qty"] == 3.0
    assert by_ref["BPDE02-P5"]["qty"] == 14.0
    assert by_ref["BPDE02-P6"]["qty"] == 1.0
    assert by_ref["BPDE02-P7"]["qty"] is None
    assert by_ref["BPDE02-P7"]["qty_ocr_status"] == "missing_verify_pdf"

    assert any("BPDE02-P7" in a for a in pl["bpde_missing_qty_alerts"])
    assert any("BPDE01-P1" in a for a in pl["bpde_missing_qty_alerts"])


def test_deterministic_retenue_garantie_zero_when_absent():
    pl = compute_pricing_limits(
        source_type="ao",
        title="Services IT",
        main_category="Services",
        ao_detail=SimpleNamespace(estimation_mad=300000.0),
        dce_text="Il n'est pas prévu de retenue de garantie pour le présent marché.",
        llm_evidence={},
    )
    assert pl["retenue_garantie_pct"] == 0.0
    assert pl["source_tags"]["retenue_garantie_pct"] == "DOCUMENT_REGEX"


def test_bpde_override_preserves_baseline_and_duplicate_refs():
    """Regression test for BDC #437914 (56/2026/BC/ORTAF):
    - Saving a 1-row override must keep all other baseline BPDE lines intact.
    - Duplicate references with distinct designations (e.g. WK 12 008 Docker vs Duster)
      must both survive and receive targeted overrides without colliding.
    """
    baseline = [
        {"ref": "W 7032", "designation": "Filtre à huile Dacia Docker / Renault Express", "qty": 30.0, "unit": "U", "qty_ocr_status": "ok"},
        {"ref": "WK 12 008", "designation": "Filtre à gasoil Dacia Docker / Renault Express", "qty": 15.0, "unit": "U", "qty_ocr_status": "ok"},
        {"ref": "WK 12 008", "designation": "Filtre à gasoil Dacia Duster", "qty": 8.0, "unit": "U", "qty_ocr_status": "ok"},
    ]
    overrides = [
        {"ref": "W 7032", "designation": "Filtre à huile Dacia Docker / Renault Express", "qty": 30.0, "pu_ht": 60.0, "pu_source": "manual_quote", "source": "manual_user"},
        {"ref": "WK 12 008", "designation": "Filtre à gasoil Dacia Duster", "qty": 8.0, "pu_ht": 120.0, "pu_source": "manual_quote", "source": "manual_user"},
    ]
    pl = compute_pricing_limits(
        source_type="bdc",
        title="ACHAT DE PIECES DE RECHANGE",
        main_category="Fournitures",
        dce_text="",
        llm_evidence={"bpde_lines": baseline},
        bpde_overrides=overrides,
    )
    lines = pl["bpde_lines"]
    assert len(lines) == 3
    assert lines[0]["ref"] == "W 7032" and lines[0]["pu_ht"] == 60.0
    # Docker WK 12 008 remains unpriced (qty=15), Duster WK 12 008 gets pu_ht=120 (qty=8)
    assert lines[1]["ref"] == "WK 12 008" and lines[1]["qty"] == 15.0 and lines[1].get("pu_ht") is None
    assert lines[2]["ref"] == "WK 12 008" and lines[2]["qty"] == 8.0 and lines[2]["pu_ht"] == 120.0

