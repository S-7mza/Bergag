"""Offline unit tests for Unified Grounded Costing & WBS Engine (Mostachar v3.1)."""

from __future__ import annotations

import pytest

from src.engine.agent import price_research as pr
from src.engine.v3.cost_grounding import (
    compute_grounded_cost_scenarios,
    compute_moroccan_indirects_ht,
)
from src.engine.v3.post_mortem import PostMortemContext, compute_post_mortem_economics


def test_fx_normalization_preserves_default_and_converts_with_rates():
    # Backwards compatibility: no fx_to_mad => foreign currency returns None
    assert pr.normalize_price_ht(30, "USD", "HT") is None
    assert pr.normalize_price_ht(100, "EUR", "HT") is None

    fx = {"MAD": 1.0, "USD": 10.0, "EUR": 10.8}
    assert pr.normalize_price_ht(30, "USD", "HT", fx_to_mad=fx) == 300.0
    assert pr.normalize_price_ht(100, "EUR", "TTC", fx_to_mad=fx) == 900.0  # 1080 / 1.2

    offers = [
        {
            "supplier_name": "Microsoft",
            "product_title": "Microsoft 365 Copilot",
            "match_type": "exact",
            "price_raw": 30,
            "currency": "USD",
            "tax_basis": "HT",
            "source_url": "https://www.microsoft.com/copilot",
            "notes": "par utilisateur/mois, facturation annuelle",
        }
    ]
    cleaned = pr.sanitize_grounded_offers(
        offers, {"https://www.microsoft.com/copilot"}, query_ref="Microsoft 365 Copilot", fx_to_mad=fx
    )
    assert cleaned[0]["verification_status"] == "GROUNDED_WEB"
    assert cleaned[0]["price_ht_normalized"] == 300.0
    assert "[FX USD->MAD @ 10.00]" in (cleaned[0]["notes"] or "")


def test_saas_web_grounded_scales_monthly_to_annual_and_csp_band():
    line_items = [
        {"item_order": 1, "designation": "Licence Microsoft 365 Copilot (12 mois)", "quantity": 10}
    ]
    plan = {
        "lines": [
            {
                "item_order": 1,
                "archetype": "SAAS_LICENSE",
                "unit_multiplier": 10,
                "billing_months": 12,
                "web_price_period": "monthly",
                "web_query": "Microsoft 365 Copilot price USD",
            }
        ],
        "cps_terms": {"warranty_months": 12, "payment_days": 90, "requires_site_delivery": False},
    }
    evidence = [
        {
            "line_order": 1,
            "supplier_name": "Microsoft",
            "product_title": "Microsoft 365 Copilot",
            "match_type": "exact",
            "price_raw": 30,
            "currency": "USD",
            "tax_basis": "HT",
            "price_ht_normalized": 300.0,  # 30 USD/mo @ 10.0
            "verification_status": "GROUNDED_WEB",
            "source_url": "https://www.microsoft.com/copilot",
            "notes": "par utilisateur/mois",
        }
    ]
    gc = compute_grounded_cost_scenarios(
        line_items=line_items,
        plan=plan,
        evidence_rows=evidence,
        source_type="bdc",
    )
    assert gc.overall_evidence_tier == "WEB_GROUNDED"
    assert gc.cost_reliability == "MEDIUM"
    # 300 DH/mo × 12 months × 10 seats = 36,000 DH HT list price
    # SaaS band: -15% (30,600), -5% (34,200), +5% (37,800) direct
    assert gc.direct_low_cost_ht == 30600.0
    assert gc.direct_base_cost_ht == 34200.0
    assert gc.direct_high_cost_ht == 37800.0
    assert gc.indirects.total_indirects_ht > 0
    assert "CSP" in gc.regime_labels[0]


def test_real_copilot_423653_qty_and_monthly_note_regression():
    """LLM default unit_multiplier=1.0 must never wipe BPDE qty=15, and parenthetical '/an' must not block '/mois'."""
    line_items = [
        {"item_order": 1, "designation": "Licences Microsoft 365 Copilot", "quantity": 15.0}
    ]
    plan = {
        "lines": [
            {
                "item_order": 1,
                "archetype": "SAAS_LICENSE",
                "unit_multiplier": 1.0,
                "billing_months": 12,
                "web_price_period": None,
            }
        ],
        "cps_terms": {"warranty_months": 12, "payment_days": 90, "requires_site_delivery": False},
    }
    evidence = [
        {
            "line_order": 1,
            "supplier_name": "Microsoft",
            "product_title": "Microsoft 365 Copilot",
            "match_type": "exact",
            "price_raw": 30.0,
            "currency": "USD",
            "tax_basis": "HT",
            "price_ht_normalized": 300.0,
            "verification_status": "GROUNDED_WEB",
            "source_url": "https://www.microsoft.com/copilot",
            "notes": "Prix public éditeur officiel de 30,00 USD par utilisateur/mois (soit 360,00 USD par utilisateur/an), hors taxes.",
        }
    ]
    gc = compute_grounded_cost_scenarios(line_items=line_items, plan=plan, evidence_rows=evidence, source_type="bdc")
    # 300 DH/mo × 12 months × 15 seats = 54,000 DH HT list price
    assert gc.lines[0].quantity == 15.0
    assert gc.direct_low_cost_ht == 45900.0   # -15% CSP
    assert gc.direct_base_cost_ht == 51300.0  # -5%
    assert gc.direct_high_cost_ht == 56700.0  # +5%

    # Even if LLM sets billing_months=None, title fallback detects "12 mois"
    plan["lines"][0]["billing_months"] = None
    gc2 = compute_grounded_cost_scenarios(
        line_items=line_items,
        plan=plan,
        evidence_rows=evidence,
        source_type="bdc",
        title="Acquisition de licences Microsoft 365 Copilot pour une durée de 12 mois",
    )
    assert gc2.direct_base_cost_ht == 51300.0


def test_effort_wbs_2_regimes_and_moroccan_indirects():
    line_items = [
        {"item_order": 1, "designation": "Conception, réalisation et maintenance portail web", "quantity": 1}
    ]
    plan = {
        "lines": [
            {
                "item_order": 1,
                "archetype": "EFFORT_WBS",
                "wbs_tasks": [
                    {"task": "Maquettes & UX", "profile": "confirmed", "min_jh": 2, "likely_jh": 4, "max_jh": 6, "template_allowed": True},
                    {"task": "Développement & intégration", "profile": "senior", "min_jh": 4, "likely_jh": 8, "max_jh": 14, "template_allowed": True},
                ],
                "infra_pass_through_ht": {"low": 1500, "base": 3000, "high": 6000},
            }
        ],
        "cps_terms": {"warranty_months": 12, "payment_days": 90, "requires_site_delivery": False},
    }
    gc = compute_grounded_cost_scenarios(
        line_items=line_items,
        plan=plan,
        evidence_rows=[],
        source_type="bdc",
        comparable_count=6,
        comparable_p25_ttc=40000.0,
        comparable_p50_ttc=55000.0,
        comparable_p75_ttc=75000.0,
    )
    assert gc.overall_evidence_tier == "CPS_WBS_ESTIMATE"
    assert gc.cost_reliability == "MEDIUM"
    # PME internal cost grid: confirmed=1000, senior=1500
    # Low: (2×1000 + 4×1500) + 1500 = 9,500
    # Base: (4×1000 + 8×1500) + 3000 = 19,000
    # High: (6×1000 + 14×1500) + 6000 = 33,000
    assert gc.direct_low_cost_ht == 9500.0
    assert gc.direct_base_cost_ht == 19000.0
    assert gc.direct_high_cost_ht == 33000.0
    assert gc.triangulation_status == "DIVERGENT_LOW"
    assert "CMS" in gc.regime_labels[0]


def test_python_js_simulator_parity_breakeven_and_monotonicity():
    """Verify 0/<=1 DH parity between Python cost_grounding.py and production cost_simulator.js."""
    import json
    import subprocess
    from src.engine.v3.cost_grounding import compute_scenario_fit_and_breakeven

    line_items = [
        {"item_order": 1, "designation": "Portail web + refonte application attestations", "quantity": 1}
    ]
    plan = {
        "lines": [
            {
                "item_order": 1,
                "archetype": "EFFORT_WBS",
                "wbs_tasks": [
                    {"task": "UX & Design", "profile": "junior", "min_jh": 4, "likely_jh": 8, "max_jh": 12},
                    {"task": "Dev Backend/Front", "profile": "confirmed", "min_jh": 10, "likely_jh": 22, "max_jh": 32},
                    {"task": "Architecture & App", "profile": "senior", "min_jh": 8, "likely_jh": 16, "max_jh": 24},
                    {"task": "Recette & MEP", "profile": "confirmed", "min_jh": 4, "likely_jh": 7, "max_jh": 10},
                ],
                "infra_pass_through_ht": {"low": 2000, "base": 4000, "high": 7000},
            }
        ],
        "cps_terms": {"warranty_months": 12, "payment_days": 90, "requires_site_delivery": False},
    }
    gc = compute_grounded_cost_scenarios(
        line_items=line_items,
        plan=plan,
        evidence_rows=[],
        source_type="bdc",
    ).model_dump()

    awarded_ht = 66000.0
    py_fit = compute_scenario_fit_and_breakeven(gc, awarded_amount_ht=awarded_ht, target_margin_pct=20.0, source_type="bdc")

    # Invoke production JS simulator via Node
    js_script = """
    const sim = require('./src/api/static/js/components/cost_simulator.js');
    const data = JSON.parse(require('fs').readFileSync(0, 'utf8'));
    const opts = { source_type: 'bdc', tva_rate: 20, awarded_amount_ht: data.awarded_ht };
    const presets = data.presets.map(p => ({
      code: p.code,
      ev: sim.evaluateScenario(data.gc, p.params, opts)
    }));
    const be0 = sim.solveBreakEven(data.gc, {}, opts, 0);
    const beCheck = sim.evaluateScenario(data.gc, { jh_multiplier: be0.required_multiplier }, opts);
    const t1000 = sim.evaluateScenario(data.gc, { tjm_grid_ht: { junior: 1000, confirmed: 1000, senior: 1000, lead: 1000 } }, opts);
    const t800  = sim.evaluateScenario(data.gc, { tjm_grid_ht: { junior: 800,  confirmed: 800,  senior: 800,  lead: 800  } }, opts);
    console.log(JSON.stringify({ presets, be0, beCheck, t1000, t800 }));
    """
    proc = subprocess.run(
        ["node", "-e", js_script],
        input=json.dumps({"gc": gc, "presets": py_fit["preset_fits"], "awarded_ht": awarded_ht}),
        text=True,
        capture_output=True,
        check=True,
    )
    js_out = json.loads(proc.stdout)

    # 1. Exact parity across every Moroccan operating preset (<= 1.0 DH)
    py_by_code = {f["code"]: f for f in py_fit["preset_fits"]}
    for jp in js_out["presets"]:
        pf = py_by_code[jp["code"]]
        assert abs(jp["ev"]["total_ht"] - pf["total_ht"]) <= 1.0, f"Drift on {jp['code']}"
        assert abs(jp["ev"]["indirects_ht"] - pf["indirects_ht"]) <= 1.0

    # 2. Break-even round-trip yields ~0.0% gross margin
    assert abs(js_out["beCheck"]["gross_margin_pct"]) <= 0.5

    # 3. Monotonicity: 1000 -> 800 DH/j reduces labor by exact 20% and keeps infra unchanged
    assert abs(js_out["t800"]["labor_ht"] - js_out["t1000"]["labor_ht"] * 0.8) <= 0.1
    assert js_out["t800"]["infra_ht"] == js_out["t1000"]["infra_ht"]


def test_percentile_band_label_prevents_p25_p50_confusion():
    ctx = PostMortemContext(
        portal_id=412597,
        title="Portail web",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="HIGH SKILLS",
        awarded_amount_ttc=79200.0,
        tva_rate=20.0,
        our_total_cost_ht=50000.0,
        estimation_source="auto_specs_heuristic",
        comparable_count=12,
        comparable_p25_ttc=27300.0,
        comparable_p50_ttc=51990.0,
        comparable_p75_ttc=236172.0,
    )
    econ = compute_post_mortem_economics(ctx)
    assert econ.comparable_percentile_band == "P50_P75"
    assert "moitié haute" in econ.comparable_percentile_band_label
    assert "51,990" in econ.comparable_percentile_band_label
    assert "236,172" in econ.comparable_percentile_band_label
    assert "P50" not in econ.comparable_percentile_band_label
    assert "P25" not in econ.comparable_percentile_band_label


def test_vertex_redirect_domain_match_and_international_source_country_note():
    from types import SimpleNamespace

    # Simulate Gemini grounding chunk with Vertex redirect URI + real domain in web.title
    fake_resp = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                grounding_metadata=SimpleNamespace(
                    grounding_chunks=[
                        SimpleNamespace(
                            web=SimpleNamespace(
                                uri="https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQ123",
                                title="medelem.com",
                            )
                        )
                    ]
                )
            )
        ]
    )
    urls = pr._extract_grounding_urls(fake_resp)
    cleaned = pr.sanitize_grounded_offers(
        [
            {
                "supplier_name": "MedElem",
                "product_title": "Fujifilm DI-HL 8x10 (150 sheets)",
                "match_type": "exact",
                "price_raw": 95.0,
                "currency": "USD",
                "tax_basis": "HT",
                "market_scope": "international_fallback",
                "source_country": "États-Unis",
                "source_url": "https://www.medelem.com/fujifilm-di-hl-8x10",
            }
        ],
        urls,
        query_ref="FUJIFILM 8x10 150 films",
        fx_to_mad={"MAD": 1.0, "USD": 10.0, "EUR": 10.8},
    )
    assert cleaned[0]["verification_status"] == "GROUNDED_WEB"
    assert cleaned[0]["price_ht_normalized"] == 950.0
    assert "Source internationale : États-Unis" in (cleaned[0]["notes"] or "")

    gc = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Films FUJIFILM 8x10", "quantity": 30}],
        plan={"lines": [{"item_order": 1, "archetype": "SKU_HARDWARE"}]},
        evidence_rows=cleaned,
        source_type="bdc",
    )
    assert gc.overall_evidence_tier == "WEB_GROUNDED"
    assert gc.lines[0].is_international_fallback is True
    assert "États-Unis" in (gc.lines[0].source_country_note or "")
    assert "transport" in (gc.lines[0].source_country_note or "").lower()


def test_medical_boite_never_uses_110dh_office_box_heuristic():
    from types import SimpleNamespace
    from src.engine.cost_estimator import CostEstimator

    est = CostEstimator.estimate_tender(
        portal_id=434764,
        source_type="bdc",
        title="ACHAT DE FOURNITURE POUR LE MATÉRIEL MÉDICO-TECHNIQUE DU SERVICE DE RADIOLOGIE",
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation="Films (boîte de 150 films) pour radio-standard FUJIFILM",
                technical_specs="Dimensions : 8 × 10 inch",
                quantity=30,
                unit="BOITE",
            )
        ],
    )
    assert est["line_estimates"][0]["price_status"] == "NEEDS_SOURCE"
    assert est["base_cost_ht"] == 0.0

    ind = compute_moroccan_indirects_ht(
        direct_base_cost_ht=100000.0,
        source_type="ao",
        warranty_months=24,
        payment_days=90,
        has_effort_wbs=True,
    )
    assert ind.caution_bank_fee_ht > 0
    assert ind.bfr_financing_ht > 0
    assert ind.sav_warranty_reserve_ht == 4000.0


def test_provenance_hierarchy_downgrades_regex_heuristic_and_uses_grounded_regimes():
    # Without grounded_cost, legacy auto_specs_heuristic MUST be LOW_HEURISTIC (never MEDIUM!)
    ctx_heur = PostMortemContext(
        portal_id=412597,
        title="Portail web",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="HIGH SKILLS",
        awarded_amount_ttc=79200.0,
        tva_rate=20.0,
        our_total_cost_ht=46500.0,
        estimation_source="auto_specs_heuristic",
        is_priceable=True,
    )
    econ_heur = compute_post_mortem_economics(ctx_heur)
    assert econ_heur.cost_reliability == "LOW_HEURISTIC"
    assert econ_heur.evidence_tier == "REGEX_HEURISTIC"

    # With grounded_cost + triangulation mismatch, driver-based scenarios override flat ±20%
    gc_payload = {
        "overall_evidence_tier": "CPS_WBS_ESTIMATE",
        "regime_labels": ["Optimisé / CMS", "Réaliste", "Sur-mesure"],
        "total_low_cost_ht": 26000.0,
        "total_base_cost_ht": 51000.0,
        "total_high_cost_ht": 86000.0,
        "triangulation_status": "DIVERGENT_HIGH",
        "triangulation_note": "Divergence > 35% vs Annexe B",
    }
    ctx_gc = ctx_heur.model_copy(update={"grounded_cost": gc_payload})
    econ_gc = compute_post_mortem_economics(ctx_gc)
    assert econ_gc.cost_reliability == "MEDIUM"
    assert econ_gc.evidence_tier == "CPS_WBS_ESTIMATE"
    assert [s.label for s in econ_gc.margin_sensitivity] == ["Optimisé / CMS", "Réaliste", "Sur-mesure"]
    assert [s.assumed_cost_ht for s in econ_gc.margin_sensitivity] == [26000.0, 51000.0, 86000.0]
    assert "TRIANGULATION_MISMATCH" in {s.code for s in econ_gc.signals}
