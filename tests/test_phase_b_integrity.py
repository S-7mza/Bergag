"""Unit tests for Blueprint v3 Sprint 1 Phase B — Pricing, Legal & Reconciliation Integrity."""

from datetime import date
from types import SimpleNamespace

from src.engine.v3.economics import (
    compute_v3_economics_and_decision,
    evaluate_art44_corridor,
    evaluate_pricing_preconditions,
)
from src.engine.v3.legal_morocco import resolve_procurement_rule
from src.engine.v3.pricing_limits import compute_pricing_limits
from src.engine.v3.reconcile import reconcile_v3_report, validate_report_invariants
from src.engine.v3.report_builder import compute_moroccan_working_days


def test_b4_resolve_procurement_rule_covers_state_studies_sdl_afd_and_anomalies():
    # 1. State non-study services -> -25% / +20%, Art. 26 non-disqualifying, Art. 23 5-day check
    r_cc = resolve_procurement_rule(
        legal_regime="DECREE_2_22_431",
        procedure_type="AOON",
        contract_category="SERVICES_NON_STUDY",
        dce_text="conformément aux articles 20 et 23 du décret n° 2-12-349",
        visite_date="2026-12-23",
        deadline_date="2026-12-25",
    )
    assert r_cc["abnormally_low_pct"] == -25.0
    assert r_cc["excessive_high_pct"] == 20.0
    assert r_cc["site_visit_rule"]["absence_eliminatory"] is False
    codes = {a["code"] for a in r_cc["legal_anomalies"]}
    assert "ABROGATED_DECREE_CITATION" in codes
    assert "ART23_SITE_VISIT_SCHEDULE" in codes
    assert any(s["rule_id"] == "MA_DRAFT_REFORM_PM15" for s in r_cc["skipped_rules"])

    # 2. Works -> -20% / +20%
    r_works = resolve_procurement_rule(
        legal_regime="DECREE_2_22_431",
        procedure_type="AOO",
        contract_category="WORKS",
    )
    assert r_works["abnormally_low_pct"] == -20.0
    assert r_works["excessive_high_pct"] == 20.0

    # 3. Studies -> Art. 44B skipped (Art. 144 techno-financial)
    r_studies = resolve_procurement_rule(
        legal_regime="DECREE_2_22_431",
        procedure_type="AOO",
        contract_category="STUDIES",
    )
    assert r_studies["thresholds_status"] == "NOT_APPLICABLE_STUDY_ROUTE"
    assert r_studies["abnormally_low_pct"] is None

    # 4. SDL -> internal rule required
    r_sdl = resolve_procurement_rule(
        legal_regime="INTERNAL_SDL",
        procedure_type="AOO",
        contract_category="SERVICES_NON_STUDY",
    )
    assert r_sdl["thresholds_status"] == "SDL_INTERNAL_RULE_REQUIRED"
    assert r_sdl["caution_cap_pct"] is None

    # 5. AFD / AMI -> pricing NOT_APPLICABLE
    r_ami = resolve_procurement_rule(
        title="Appel à Manifestation d'Intérêt DRPE AFD",
        dce_text="Financé par l'Agence Française de Développement (AFD)",
    )
    assert r_ami["legal_regime"] == "DONOR_AFD"
    assert r_ami["procedure_type"] == "AMI"
    assert r_ami["pricing_applicability"] == "NOT_APPLICABLE"


def test_b1_b2_b3_pricing_limits_award_prix_ferme_cadence_and_permille():
    # Casa-like SDL: 'moins disante', semi-annual billing (NOT payment_days=180!), caution > 2%
    ao_casa = SimpleNamespace(
        estimation_mad=563880.0,
        caution_provisoire_mad=14000.0,
        attribution_mode=None,
        procedure_type="AOO",
        contract_form="reconductible",
        visite_date=None,
        visite_obligatoire=True,
    )
    dce_casa = (
        "Règlement des marchés de Casablanca Prestations SA. "
        "Le paiement sera effectué tous les six mois après dépôt de facture. "
        "L'attribution se fera au concurrent ayant présenté l'offre financière la moins disante. "
        "Le marché est à prix ferme. "
    )
    pl_casa = compute_pricing_limits(
        source_type="ao",
        ao_detail=ao_casa,
        title="Entretien ponts bascules",
        main_category="Services",
        dce_text=dce_casa,
        llm_evidence={},
    )
    assert pl_casa["award_mode"] == "moins_disante"
    assert pl_casa["price_nature"] == "ferme"
    assert pl_casa["billing_cadence"] == "semi_annual"
    assert pl_casa["payment_days"] is None  # cadence MUST NOT leak into payment_days!
    assert pl_casa["caution_pct_of_estimation"] == 2.48
    assert pl_casa["caution_cap_exceeded"] is False  # SDL does not blindly enforce State 2% cap

    # Unknown award clause MUST remain 'unknown' (never silent 'mieux_disante')
    ao_unk = SimpleNamespace(
        estimation_mad=1000000.0,
        caution_provisoire_mad=25000.0,
        attribution_mode=None,
        procedure_type="AOO",
        contract_form=None,
        visite_date=None,
        visite_obligatoire=False,
    )
    pl_unk = compute_pricing_limits(
        source_type="ao",
        ao_detail=ao_unk,
        title="Prestation informatique",
        main_category="Services",
        dce_text="Décret n° 2-22-431. Pénalité d'un pour mille (1‰) par jour calendaire plafonnée à 10%. Décret n° 2-14-272 avance.",
        llm_evidence={"award_mode": "unknown"},
    )
    assert pl_unk["award_mode"] == "unknown"
    assert pl_unk["caution_cap_exceeded"] is True  # 2.5% > State 2% cap!
    assert pl_unk["penalty_rate_per_mille"] == 1.0
    assert pl_unk["penalty_rate_normalized"] == 0.001
    assert pl_unk["avance_clause_detected"] is True


def test_b5_art44_corridor_and_pricing_preconditions():
    rr = resolve_procurement_rule(
        legal_regime="DECREE_2_22_431",
        procedure_type="AOOI",
        contract_category="SERVICES_NON_STUDY",
    )
    # Douanes: 997,863 vs 5,736,000 -> -82.6% abnormally low
    a_douanes = evaluate_art44_corridor(offer_ttc=997863.38, estimate_ttc=5736000.0, rule_resolution=rr)
    assert a_douanes["status"] == "TOTAL_OFFER_ABNORMALLY_LOW"
    assert a_douanes["delta_pct"] == -82.6

    # MIATNRA: 2,855,342 vs 1,920,000 -> +48.7% excessive
    a_mia = evaluate_art44_corridor(offer_ttc=2855342.46, estimate_ttc=1920000.0, rule_resolution=rr)
    assert a_mia["status"] == "TOTAL_OFFER_EXCESSIVE"
    assert a_mia["delta_pct"] == 48.72

    # Cour des Comptes: 803,323 vs 509,400 -> +57.7% excessive
    a_cc = evaluate_art44_corridor(offer_ttc=803322.73, estimate_ttc=509400.0, rule_resolution=rr)
    assert a_cc["status"] == "TOTAL_OFFER_EXCESSIVE"

    # Preconditions
    assert evaluate_pricing_preconditions(pricing_applicability="NOT_APPLICABLE", has_internal_cost_basis=False) == ("NOT_APPLICABLE", [])
    assert evaluate_pricing_preconditions(pricing_applicability="APPLICABLE", has_internal_cost_basis=False) == ("NOT_READY", ["COST_BASIS_MISSING"])
    assert evaluate_pricing_preconditions(pricing_applicability="APPLICABLE", has_internal_cost_basis=True, buyer_schedule_count=0, schedule_required=True) == ("NOT_READY", ["BPDE_LINES_MISSING"])

    # Empty cost basis + unknown company profile -> STUDY (NOT NO_GO!), price_status=NOT_READY, no physical transport on IT
    tender = SimpleNamespace(title="Développement d'un portail web", line_items=[])
    econ = compute_v3_economics_and_decision(
        stage1={"blockers": [], "lines": [], "coverage": {"gaps": ["CPS"]}, "gate_inputs": {}},
        stage2={"lines": []},
        documentation={"submission_readiness": "NOT_VERIFIED", "eligibility_readiness": "NOT_VERIFIED"},
        procurement_compliance={"applicable_procedure": "APPEL_OFFRES"},
        config={},
        tender=tender,
        days_left=30.0,
    )
    assert econ["price_status"] == "NOT_READY"
    assert econ["company_fit_status"] == "UNKNOWN_COMPANY_PROFILE"
    assert econ["verdict"] == "STUDY"
    assert econ["confidence"] == "INSUFFICIENT"


def test_b6_reconcile_never_freezes_stale_price_prose_and_catches_breaches():
    # Simulate Douanes split-brain: stale 6 038 478 DH TTC while actual selling_price_ttc = 997 863.38 (below floor 4 302 000!)
    stale_report = {
        "pricing_limits": {
            "legal_low_ttc": 4302000.0,
            "hard_ceiling_ttc": 6883200.0,
            "estimation_mad_ttc": 5736000.0,
            "bpde_cost_rollup": {"complete": True, "all_user_quoted": True},
        },
        "commercial_analysis": {
            "recommended_price": {
                "selling_price_ht": 831552.82,
                "selling_price_ttc": 997863.38,
                "full_cost_ht": 665242.26,
                "margin_pct": 20.0,
            },
        },
        "executive_summary": {},
        "delivery_execution": {},
        "decision": {
            "verdict": "GO_WITH_CONDITIONS",
            "conditions_to_go": ["Cond 1", "Cond 2"],
            "one_sentence_recommendation": "Participer sous réserve de lever 3 condition(s) avant dépôt.",
            "reasons": ["Prix recommandé (6 038 478 DH TTC, estimation IA BPDE) dans le corridor indicatif."],
        },
    }
    # Validator MUST catch stale prose price, Art. 44 breach, and condition-count drift BEFORE reconcile
    pre_issues = validate_report_invariants(stale_report)
    assert any("prose_price_drift" in i for i in pre_issues)
    assert any("art44_abnormally_low_breach" in i for i in pre_issues)
    assert any("condition_count_drift" in i for i in pre_issues)

    reconciled = reconcile_v3_report(stale_report)
    reasons_text = " ".join(reconciled["decision"]["reasons"])
    assert "6 038 478" not in reasons_text
    assert "997 863" in reasons_text
    assert "ALERTE Art. 44" in reasons_text
    assert "lever 2 condition(s)" in reconciled["decision"]["one_sentence_recommendation"]
    # invariants_ok MUST stay False because the Art. 44 breach is real!
    assert reconciled["analysis_integrity"]["invariants_ok"] is False


def test_b6_moroccan_working_days_excludes_weekends_and_fixed_holidays():
    # 2026-12-27 (Sun) -> 2027-02-10 (Wed): 33 weekdays minus Jan 1 & Jan 11 & Jan 14 = 30 working days
    wd = compute_moroccan_working_days("2027-02-10T10:00:00+00:00", today=date(2026, 12, 27))
    assert wd == 30
