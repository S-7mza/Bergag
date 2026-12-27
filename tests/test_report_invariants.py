"""Regression tests for single-pass v3.0 report reconciliation & invariant gate."""

from src.engine.v3.reconcile import reconcile_v3_report, validate_report_invariants


def _stale_10001058064_snapshot() -> dict:
    """Reproduces the exact split-brain contradictions observed live on AO #10001058064."""
    return {
        "pricing_limits": {
            "regulation_regime": "internal_sdl",
            "regulation_source_quote": "règlement des marchés de Casablanca Prestations :",
            "abnormally_low_pct": -25.0,
            "excessive_high_pct": 20.0,
            "estimation_mad_ttc": 563880.0,
            "estimation_mad_ht": 469900.0,
            "estimation_scope": "annual",
            "contract_form": "reconductible",
            "reconductible_max_years": 3,
            "legal_low_ttc": 422910.0,
            "legal_ceiling_ttc": 676656.0,
            "hard_ceiling_ttc": 676656.0,
            "award_mode": "mieux_disante",
            "payment_days": 180,
            "warranty_months": 36,
            "caution_provisoire_mad": 14000.0,
            "caution_pct_of_estimation": 2.48,
            "caution_definitive_pct": 3.0,
            "retenue_garantie_pct": 7.0,
            "penalty_per_day_mad": 500.0,
            "penalty_cap_pct": 10.0,
            "bpde_lines": [
                {"ref": "BPDE01-P3", "designation": "Réparation et Dépannage", "unit": "Intervention", "qty": 36, "pu_ht": 2500, "line_total_ht": 90000, "pu_source": "ai_estimate"},
                {"ref": "BPDE01-P1", "designation": "Entretien systématique", "unit": "Intervention", "qty": 36, "pu_ht": 1500, "line_total_ht": 54000, "pu_source": "ai_estimate"},
                {"ref": "BPDE02-P7", "designation": "Kit BREHM", "unit": "U", "qty": 1, "pu_ht": 4500, "line_total_ht": 4500, "pu_source": "ai_estimate"},
            ],
            "bpde_missing_qty_alerts": [],
            "bpde_cost_rollup": {"complete": True, "all_user_quoted": False},
        },
        "commercial_analysis": {
            "payment_days": 180,
            "expected_value": 15385.11,
            "recommended_price": {
                "margin_pct": 25.0,
                "purchase_cost_ht": 266600.0,
                "full_cost_ht": 283353.81,
                "selling_price_ht": 377805.08,
                "selling_price_ttc": 453366.10,
                "basis": "AI_BPDE_ESTIMATE",
            },
        },
        "executive_summary": {
            "recommended_price_ht": 159035.25,
            "recommended_price_ttc": 190842.30,
            "estimated_contract_value": 190842.30,
            "estimated_full_cost": 119276.44,
            "expected_value": 6251.47,
            "missing_critical_information": ["BPDE", "Additif"],
            "next_three_actions": ["Obtenir 1 devis fournisseur(s) sur les lignes à forte exposition.", "Valider pièces"],
        },
        "opportunity": {
            "payment_terms_days": 90,
            "legal_basis": "Décret n° 2-22-431 relatif aux marchés publics (texte publié)",
            "estimated_amount_ht": None,
            "estimated_amount_ttc": None,
            "contract_duration": None,
            "guarantee_conditions": None,
            "penalties": None,
        },
        "procurement_compliance": {
            "legal_framework": ["Décret n° 2-22-431 relatif aux marchés publics (texte publié)"],
            "award_method": "Selon RC (moins-disant / mieux-disant / évaluation technique)",
            "ceiling_ttc": None,
        },
        "delivery_execution": {
            "cash_before_delivery": 119276.44,
            "required_confirmations": ["BPDE", "Additif"],
        },
        "sourcing": {
            "sourcing_status": "QUOTES_REQUIRED",
            "critical_quotes_required": [{"line_id": 1, "description": "stale 1-line"}],
        },
        "decision": {
            "verdict": "NO_GO",
            "critical_blockers": [{"type": "sample", "detail": "Attestation de visite des lieux obligatoire (20/11/2026)"}],
            "reasons": [
                "Écart important avec l'estimation MO globale du maître d'ouvrage",
                "Prestation incluant astreinte 24/7 et SLA d'intervention d'une heure",
            ],
            "conditions_to_go": ["Obtenir 1 devis fournisseur(s) sur les lignes à forte exposition."],
        },
        "eligibility": {
            "eligibility_conditions": ["Obtenir 1 devis fournisseur(s) sur les lignes à forte exposition."],
        },
        "action_plan": {
            "most_urgent_action": "Obtenir 1 devis fournisseur(s) sur les lignes à forte exposition.",
            "before_internal_approval": ["Obtenir 1 devis fournisseur(s) sur les lignes à forte exposition."],
        },
    }


def test_invariant_gate_catches_all_split_brain_contradictions_then_reconcile_clears_them():
    stale = _stale_10001058064_snapshot()
    before = validate_report_invariants(stale)
    assert any("price_ht_drift" in x for x in before)
    assert any("price_ttc_drift" in x for x in before)
    assert any("full_cost_drift" in x for x in before)
    assert any("ev_drift" in x for x in before)
    assert any("cash_drift" in x for x in before)
    assert any("payment_days_drift" in x for x in before)
    assert any("estimation_ttc_drift" in x for x in before)
    assert any("legal_basis_drift" in x for x in before)
    assert any("legal_framework_drift" in x for x in before)
    assert any("stale_bpde_missing" in x for x in before)
    assert any("sourcing_count_drift" in x for x in before)
    assert any("ghost_mo_divergence_reason" in x for x in before)

    fixed = reconcile_v3_report(stale)
    assert validate_report_invariants(fixed) == []
    assert fixed["analysis_integrity"]["invariants_ok"] is True

    # Spot-check reconciled values across sections
    assert fixed["executive_summary"]["recommended_price_ttc"] == 453366.10
    assert fixed["executive_summary"]["missing_critical_information"] == ["Additif"]
    assert fixed["delivery_execution"]["required_confirmations"] == ["Additif"]
    assert fixed["delivery_execution"]["cash_before_delivery"] == 283353.81
    assert fixed["opportunity"]["payment_terms_days"] == 180
    assert fixed["opportunity"]["estimated_amount_ttc"] == 563880.0
    assert "reconductible jusqu'à 3 ans" in fixed["opportunity"]["contract_duration"]
    assert "Retenue garantie 7%" in fixed["opportunity"]["guarantee_conditions"]
    assert "500 DH/jour" in fixed["opportunity"]["penalties"]
    assert "SDL" in fixed["opportunity"]["legal_basis"]
    assert fixed["procurement_compliance"]["award_method"] == "Mieux-disante"
    assert fixed["procurement_compliance"]["ceiling_ttc"] == 676656.0
    assert len(fixed["sourcing"]["critical_quotes_required"]) == 3
    assert fixed["sourcing"]["critical_quotes_required"][0]["ref"] == "BPDE01-P3"  # highest exposure first
    assert "3 devis" in fixed["action_plan"]["most_urgent_action"]
    # Hard blocker MUST never be erased
    assert fixed["decision"]["verdict"] == "NO_GO"
    assert "visite des lieux" in fixed["decision"]["critical_blockers"][0]["detail"]


def test_reconcile_clears_quote_requests_when_all_bpde_user_quoted():
    rep = _stale_10001058064_snapshot()
    for b in rep["pricing_limits"]["bpde_lines"]:
        b["pu_source"] = "manual_quote"
    rep["pricing_limits"]["bpde_cost_rollup"]["all_user_quoted"] = True
    fixed = reconcile_v3_report(rep)
    assert validate_report_invariants(fixed) == []
    assert fixed["sourcing"]["sourcing_status"] == "QUOTED"
    assert fixed["sourcing"]["critical_quotes_required"] == []
    assert fixed["decision"]["conditions_to_go"] == []


def test_detect_db_sync_suggestions_and_stale_sections():
    from types import SimpleNamespace
    from src.engine.v3.reconcile import compute_stale_sections, detect_db_sync_suggestions

    ao = SimpleNamespace(visite_obligatoire=False, visite_date="20/11/2026 10:00", contract_form="non_determine")
    rep = _stale_10001058064_snapshot()
    suggs = detect_db_sync_suggestions(ao, rep)
    fields = [s["field"] for s in suggs]
    assert "visite_obligatoire" in fields
    assert "contract_form" in fields
    vis = next(s for s in suggs if s["field"] == "visite_obligatoire")
    assert vis["suggested_value"] is True

    # Already accurate DB row produces zero suggestions
    ao_clean = SimpleNamespace(visite_obligatoire=True, visite_date="20/11/2026 10:00", contract_form="reconductible")
    assert detect_db_sync_suggestions(ao_clean, rep) == []

    # Stale section detection after BPDE override timestamp > run timestamp
    stale = compute_stale_sections(
        rep,
        bpde_overrides=[{"ref": "BPDE01-P1", "verified_at": "2026-12-27T20:10:00+00:00"}],
        run_created_at="2026-12-27T19:33:00+00:00",
    )
    assert stale == ["competition", "risk_register"]
    assert compute_stale_sections(
        rep,
        bpde_overrides=[{"ref": "BPDE01-P1", "verified_at": "2026-12-27T19:00:00+00:00"}],
        run_created_at="2026-12-27T19:33:00+00:00",
    ) == []


def test_invariant_gate_catches_grounded_cost_scenarios_and_bfr_drift():
    from src.engine.v3.pricing_limits import sync_commercial_analysis_from_bpde, sync_grounded_cost_from_bpde

    pl = {
        "tva_rate": 20.0,
        "estimation_mad_ttc": 563880.0,
        "payment_days": 180,
        "warranty_months": 36,
        "bpde_cost_rollup": {
            "complete": True,
            "all_user_quoted": False,
            "purchase_total_ht": 54000.0,
            "bfr_financing_ht": 5482.07,
            "caution_fee_ht": 210.0,
            "warranty_reserve_ht": 7998.0,
            "financing_overhead_ht": 13690.07,
            "break_even_ht": 67690.07,
            "break_even_ttc": 81228.08,
        },
        "payment_calendar": {
            "conservation_ok": True,
            "base": {"peak_bfr_mad": 177733.36, "financing_cost_ht": 5482.07},
        },
        "bpde_lines": [
            {"ref": "BPDE01-P1", "designation": "Entretien systématique", "unit": None, "qty": 36, "pu_ht": 1500, "pu_ht_min": 1200, "pu_ht_max": 1900, "line_total_ht": 54000, "pu_source": "ai_estimate"},
        ],
    }
    stale = {
        "pricing_limits": pl,
        "grounded_cost": {"total_base_cost_ht": 96525.82},
        "commercial_analysis": {
            "recommended_price": {"full_cost_ht": 67690.07, "selling_price_ht": 90253.43, "selling_price_ttc": 108304.11},
            "pricing_scenarios": [{"name": "Équilibré (Cible)", "full_cost_ht": 119276.44}],
            "cost_scenarios": {"likely": {"full_cost_ht": 119276.44}},
            "external_charges": [{"label": "BFR financement (180 j)", "amount_ht": 8545.81}],
        },
    }
    issues = validate_report_invariants(stale)
    assert any("grounded_cost_drift" in x for x in issues)
    assert any("pricing_scenarios_drift" in x for x in issues)
    assert any("cost_scenarios_likely_drift" in x for x in issues)
    assert any("bfr_parity_drift" in x for x in issues)

    synced = dict(stale)
    synced["commercial_analysis"] = sync_commercial_analysis_from_bpde(stale["commercial_analysis"], pl)
    synced["grounded_cost"] = sync_grounded_cost_from_bpde(stale["grounded_cost"], pl)
    synced = reconcile_v3_report(synced, pl)
    assert validate_report_invariants(synced) == []
    assert synced["commercial_analysis"]["line_costs"][0]["pack_unit"] == "Intervention"
    assert synced["commercial_analysis"]["line_costs"][0]["cost_exposure_mad"] == 25200.0
    assert len(synced["commercial_analysis"]["pricing_scenarios"]) == 3
    assert all(abs(ps["full_cost_ht"] - 67690.07) <= 0.05 for ps in synced["commercial_analysis"]["pricing_scenarios"])
    assert synced["grounded_cost"]["total_base_cost_ht"] == 67690.07
