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


def test_compute_price_confidence_rubric_all_tiers():
    from src.engine.v3.cost_grounding import WebSourceRef, compute_price_confidence

    # 1. USER_QUOTE -> HIGH (90 without source row, 95 with source row)
    s0, l0, _, _ = compute_price_confidence(evidence_tier="USER_QUOTE", sources=[])
    assert (s0, l0) == (90, "HIGH")
    s1, l1, _, _ = compute_price_confidence(
        evidence_tier="USER_QUOTE",
        sources=[WebSourceRef(supplier_name="Mon Grossiste", unit_ht_mad=100.0)],
    )
    assert (s1, l1) == (95, "HIGH")

    # 2. WEB_GROUNDED Morocco exact, 2 coherent sources, in_stock -> 25+25+20+15+5 = 90 HIGH
    s_ma, l_ma, lbl_ma, rsn_ma = compute_price_confidence(
        evidence_tier="WEB_GROUNDED",
        sources=[
            WebSourceRef(
                supplier_name="DistriMA 1",
                unit_ht_mad=1000.0,
                tax_basis="HT",
                source_url="https://distri1.ma/p",
                verification_status="GROUNDED_WEB",
                match_type="exact",
                availability="in_stock",
            ),
            WebSourceRef(
                supplier_name="DistriMA 2",
                unit_ht_mad=1080.0,
                tax_basis="HT",
                source_url="https://distri2.ma/p",
                verification_status="GROUNDED_WEB",
                match_type="exact",
                availability="unknown",
            ),
        ],
        is_international_fallback=False,
    )
    assert (s_ma, l_ma) == (90, "HIGH")
    assert "Confiance élevée" in lbl_ma
    assert "en stock" in rsn_ma.lower()

    # Unknown tax_basis MAD applies transparent -6 penalty ("TVA à confirmer")
    s_unk, l_unk, _, rsn_unk = compute_price_confidence(
        evidence_tier="WEB_GROUNDED",
        sources=[
            WebSourceRef(
                supplier_name="DistriMA 1",
                unit_ht_mad=1000.0,
                tax_basis="UNKNOWN",
                source_url="https://distri1.ma/p",
                verification_status="GROUNDED_WEB",
                match_type="exact",
                availability="in_stock",
            ),
            WebSourceRef(
                supplier_name="DistriMA 2",
                unit_ht_mad=1080.0,
                tax_basis="HT",
                source_url="https://distri2.ma/p",
                verification_status="GROUNDED_WEB",
                match_type="exact",
                availability="unknown",
            ),
        ],
        is_international_fallback=False,
    )
    assert (s_unk, l_unk) == (84, "HIGH")
    assert "tva" in rsn_unk.lower()

    # 3. SNIPPET_ONLY international single-source equivalent -> 10+12+8+4 = 34 LOW
    s_intl, l_intl, lbl_intl, rsn_intl = compute_price_confidence(
        evidence_tier="COMPARABLE_IMPLIED",
        sources=[
            WebSourceRef(
                supplier_name="UK Supplier",
                currency="GBP",
                unit_ht_mad=950.0,
                verification_status="SNIPPET_ONLY",
                match_type="equivalent",
                is_international_fallback=True,
                source_country="Royaume-Uni",
            )
        ],
        is_international_fallback=True,
    )
    assert (s_intl, l_intl) == (34, "LOW")
    assert "devis requis" in lbl_intl.lower()
    assert "international" in rsn_intl.lower()

    # 4. CPS_WBS_ESTIMATE -> 68 MEDIUM
    s_wbs, l_wbs, _, _ = compute_price_confidence(evidence_tier="CPS_WBS_ESTIMATE", sources=[])
    assert (s_wbs, l_wbs) == (68, "MEDIUM")

    # 5. REGEX_HEURISTIC -> 25 LOW; NONE -> 0 LOW
    assert compute_price_confidence(evidence_tier="REGEX_HEURISTIC", sources=[])[:2] == (25, "LOW")
    assert compute_price_confidence(evidence_tier="NONE", sources=[])[:2] == (0, "LOW")


def test_comparable_implied_web_snippet_promoted_to_low_heuristic_in_post_mortem():
    ctx_base = PostMortemContext(
        portal_id=434764,
        title="Films radiologie FUJIFILM",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="RADIOLOMED",
        awarded_amount_ttc=69030.0,
        tva_rate=20.0,
        our_total_cost_ht=9720.0,
        estimation_source="auto_specs_heuristic",
        is_priceable=True,
    )
    gc_snippet = {
        "overall_evidence_tier": "COMPARABLE_IMPLIED",
        "regime_labels": ["Tier-1 (-15%)", "Base Web", "Prudent (+10%)"],
        "total_low_cost_ht": 57405.0,
        "total_base_cost_ht": 67536.0,
        "total_high_cost_ht": 74289.0,
        "lines": [
            {
                "item_order": 1,
                "designation": "Films FUJIFILM 8x10",
                "evidence_tier": "COMPARABLE_IMPLIED",
                "web_sources": [
                    {
                        "supplier_name": "MedSupply UK",
                        "unit_ht_mad": 950.0,
                        "verification_status": "SNIPPET_ONLY",
                        "is_international_fallback": True,
                        "source_country": "Royaume-Uni",
                    }
                ],
            }
        ],
    }
    econ = compute_post_mortem_economics(ctx_base.model_copy(update={"grounded_cost": gc_snippet}))
    assert econ.cost_reliability == "LOW_HEURISTIC"
    assert econ.evidence_tier == "COMPARABLE_IMPLIED"
    assert [s.assumed_cost_ht for s in econ.margin_sensitivity] == [57405.0, 67536.0, 74289.0]

    # Without web_sources, COMPARABLE_IMPLIED stays ignored; absurd 9,720 DH heuristic falls back to UNRELIABLE
    gc_empty = {**gc_snippet, "lines": [{"item_order": 1, "web_sources": []}]}
    econ_no_src = compute_post_mortem_economics(ctx_base.model_copy(update={"grounded_cost": gc_empty}))
    assert econ_no_src.cost_reliability == "UNRELIABLE"
    assert econ_no_src.evidence_tier == "NONE"


def test_moroccan_unknown_tax_mad_beats_international_fallback_and_never_mixes_median():
    """Regression for #434764: Med Chariot MAD (tax_basis=UNKNOWN) must NOT be dropped for UK/DE EUR fallback,
    and CIA Medical USD must NOT be averaged into the Moroccan Line 1 median."""
    ev_rows = [
        # Line 1: Radiolomed (MA TTC), Med Chariot (MA UNKNOWN), CIA Medical (US HT)
        {
            "line_order": 1,
            "query_ref": "Films Fujifilm DI-HL 8x10",
            "supplier_name": "Radiolomed",
            "match_type": "exact",
            "price_raw": 950.0,
            "currency": "MAD",
            "tax_basis": "TTC",
            "price_ht_normalized": 791.67,
            "availability": "in_stock",
            "source_url": "https://www.radiolomed.com/collections/film",
            "verification_status": "GROUNDED_WEB",
        },
        {
            "line_order": 1,
            "query_ref": "Films Fujifilm DI-HL 8x10",
            "supplier_name": "Med Chariot",
            "match_type": "exact",
            "price_raw": 1150.0,
            "currency": "MAD",
            "tax_basis": "UNKNOWN",
            "price_ht_normalized": None,
            "availability": "in_stock",
            "source_url": "https://www.medchariot.ma/produit/films-de-radiologie-fujifilm-laser-di-hl/",
            "verification_status": "GROUNDED_WEB",
        },
        {
            "line_order": 1,
            "query_ref": "Films Fujifilm DI-HL 8x10",
            "supplier_name": "CIA Medical",
            "match_type": "exact",
            "price_raw": 133.47,
            "currency": "USD",
            "tax_basis": "HT",
            "price_ht_normalized": 1334.7,
            "availability": "on_order",
            "source_url": "https://www.ciamedical.com/fuji",
            "verification_status": "GROUNDED_WEB",
            "notes": "[Source internationale : États-Unis — hors transport, douane et frais d'importation]",
        },
        # Line 2: Med Chariot (MA UNKNOWN) + Medem LTD (UK EUR HT)
        {
            "line_order": 2,
            "query_ref": "Films Fujifilm DI-HL 10x14",
            "supplier_name": "Med Chariot",
            "match_type": "exact",
            "price_raw": 1950.0,
            "currency": "MAD",
            "tax_basis": "UNKNOWN",
            "price_ht_normalized": None,
            "availability": "in_stock",
            "source_url": "https://www.medchariot.ma/produit/films-de-radiologie-fujifilm-laser-di-hl/",
            "verification_status": "GROUNDED_WEB",
        },
        {
            "line_order": 2,
            "query_ref": "Films Fujifilm DI-HL 10x14",
            "supplier_name": "Medem LTD",
            "match_type": "exact",
            "price_raw": 110.0,
            "currency": "EUR",
            "tax_basis": "HT",
            "price_ht_normalized": 1188.0,
            "availability": "unknown",
            "verification_status": "SNIPPET_ONLY",
            "notes": "[Source internationale : Royaume-Uni — hors transport, douane et frais d'importation]",
        },
    ]
    gc = compute_grounded_cost_scenarios(
        line_items=[
            {"item_order": 1, "designation": "Films FUJIFILM 8x10", "quantity": 30},
            {"item_order": 2, "designation": "Films FUJIFILM 10x14", "quantity": 15},
        ],
        plan={"lines": [{"item_order": 1, "archetype": "SKU_HARDWARE"}, {"item_order": 2, "archetype": "SKU_HARDWARE"}]},
        evidence_rows=ev_rows,
        source_type="bdc",
    )
    l1, l2 = gc.lines[0], gc.lines[1]
    # Line 1: strictly Moroccan (Radiolomed 791.67 + Med Chariot 1150/1.2=958.33 -> median 875.00), CIA Medical excluded!
    assert l1.is_international_fallback is False
    assert {ws.supplier_name for ws in l1.web_sources} == {"Radiolomed", "Med Chariot"}
    assert round(l1.base_cost_ht, 2) == round(875.0 * 30, 2)
    assert "tva" in l1.formula_note.lower()
    assert "tva" in l1.price_confidence_reason.lower()

    # Line 2: Med Chariot MAD kept (1950/1.2 = 1625.00), UK fallback NOT triggered!
    assert l2.is_international_fallback is False
    assert l2.source_country_note is None
    assert [ws.supplier_name for ws in l2.web_sources] == ["Med Chariot"]
    assert round(l2.base_cost_ht, 2) == round(1625.0 * 15, 2)


def test_p0_pack_size_reconciliation_and_mismatch_penalty():
    # Case 1: BPDE asks for RAMETTE, web quote is carton de 5 ramettes (520.83 DH HT) -> divides by 5
    gc_carton = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Papier A3 80 g", "quantity": 43, "unit": "RAMETTE"}],
        plan={"lines": [{"item_order": 1, "archetype": "SKU_HARDWARE"}]},
        evidence_rows=[{
            "line_order": 1,
            "supplier_name": "PaperMA",
            "product_title": "Papier A3 80g carton de 5 ramettes",
            "match_type": "exact",
            "price_raw": 520.83,
            "currency": "MAD",
            "tax_basis": "HT",
            "price_ht_normalized": 520.83,
            "verification_status": "GROUNDED_WEB",
            "source_url": "https://paper.ma/a3",
            "notes": "[PACK: 5 ramettes]",
        }],
        source_type="bdc",
    )
    assert round(gc_carton.lines[0].base_cost_ht, 2) == round(104.17 * 43, 2)
    assert "÷ 5" in gc_carton.lines[0].formula_note

    # Case 2: Extreme pack mismatch (boîte de 150 films vs. lot de 50 films -> ratio 3.0) flags mismatch & -10 confidence
    gc_mismatch = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Films (boîte de 150 films) FUJIFILM", "quantity": 10, "unit": "BOITE"}],
        plan={"lines": [{"item_order": 1, "archetype": "SKU_HARDWARE"}]},
        evidence_rows=[{
            "line_order": 1,
            "supplier_name": "MedMA",
            "product_title": "Films FUJIFILM boîte de 50 films",
            "match_type": "exact",
            "price_raw": 300.0,
            "currency": "MAD",
            "tax_basis": "HT",
            "price_ht_normalized": 300.0,
            "verification_status": "GROUNDED_WEB",
            "source_url": "https://med.ma/fuji",
            "notes": "[PACK: 50 films]",
        }],
        source_type="bdc",
    )
    assert "conditionnement" in gc_mismatch.lines[0].price_confidence_reason.lower()
    # Base score without mismatch would be 25+25+20+4 = 74; with -10 mismatch -> 64 MEDIUM
    assert gc_mismatch.lines[0].price_confidence_score == 64


def test_p0_moroccan_tva_resolver_and_ttc_recalculation():
    from src.engine.v3.cost_grounding import resolve_moroccan_tva_rate

    assert resolve_moroccan_tva_rate(title="Fourniture de médicaments essentiels")[0] == 0.0
    assert resolve_moroccan_tva_rate(title="Prestation de restauration et pause café")[0] == 10.0
    assert resolve_moroccan_tva_rate(title="Transport de voyageurs interurbain")[0] == 14.0
    assert resolve_moroccan_tva_rate(title="Achat de PC portables")[0] == 20.0
    assert resolve_moroccan_tva_rate(title="Achat équipements (exonéré de TVA)")[0] == 0.0
    assert resolve_moroccan_tva_rate(title="Prestation IT", cps_terms={"tva_rate": 10})[0] == 10.0

    # Verify catering TTC quote (110 MAD TTC) normalizes at 10% -> 100.00 DH HT (not 91.67 DH HT!)
    gc_cat = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Pause café et repas buffet", "quantity": 10}],
        plan={"lines": [{"item_order": 1, "archetype": "SKU_HARDWARE"}]},
        evidence_rows=[{
            "line_order": 1,
            "supplier_name": "TraiteurMA",
            "match_type": "exact",
            "price_raw": 110.0,
            "currency": "MAD",
            "tax_basis": "TTC",
            "price_ht_normalized": 91.67,
            "verification_status": "GROUNDED_WEB",
            "source_url": "https://traiteur.ma/offre",
        }],
        title="Prestation de restauration et hébergement hôtel",
    )
    assert gc_cat.tva_rate_used == 10.0
    assert round(gc_cat.lines[0].base_cost_ht, 2) == 1000.0


@pytest.mark.asyncio
async def test_p0_spend_ranked_queries_and_cache_ttl(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from src.engine.v3 import cost_grounding as cg

    now = datetime.now(timezone.utc)
    stale_ts = (now - timedelta(days=45)).isoformat()
    fresh_ts = (now - timedelta(days=5)).isoformat()

    existing = [
        # L1: fresh GROUNDED_WEB -> stays cached
        {"line_order": 1, "verification_status": "GROUNDED_WEB", "checked_at": fresh_ts, "price_ht_normalized": 50.0},
        # L2: stale GROUNDED_WEB (45d) -> eligible for retry
        {"line_order": 2, "verification_status": "GROUNDED_WEB", "checked_at": stale_ts, "price_ht_normalized": 20.0},
        # L3: SNIPPET_ONLY -> eligible for retry
        {"line_order": 3, "verification_status": "SNIPPET_ONLY", "checked_at": fresh_ts, "price_ht_normalized": 100.0},
        # L5: VERIFIED_QUOTE -> ALWAYS stays cached
        {"line_order": 5, "verification_status": "VERIFIED_QUOTE", "checked_at": stale_ts, "price_ht_normalized": 50000.0},
    ]

    async def fake_list(*args, **kwargs):
        return {"items": list(existing)}

    called_orders = []

    async def fake_run_and_store(*args, line_order=None, **kwargs):
        called_orders.append(line_order)
        return {"items": [{"line_order": line_order, "verification_status": "GROUNDED_WEB", "price_ht_normalized": 1000.0}]}

    monkeypatch.setattr(cg, "list_price_evidence", fake_list)
    monkeypatch.setattr(cg, "run_and_store_price_research", fake_run_and_store)

    rows, w_exec, w_cached = await cg.ground_top_lines_via_web(
        session=None,
        tenant_id="t1",
        portal_id=999,
        plan={
            "lines": [
                {"item_order": 1, "archetype": "SKU_HARDWARE", "web_query": "cable rj45 maroc"},
                {"item_order": 2, "archetype": "SKU_HARDWARE", "web_query": "stylo bic maroc"},
                {"item_order": 3, "archetype": "SKU_HARDWARE", "web_query": "souris usb maroc"},
                {"item_order": 4, "archetype": "SKU_HARDWARE", "web_query": "serveur dell poweredge maroc"},
                {"item_order": 5, "archetype": "SKU_HARDWARE", "web_query": "baie stockage maroc"},
            ]
        },
        line_items=[
            {"item_order": 1, "quantity": 5, "unit_cost_ht": 50.0},
            {"item_order": 2, "quantity": 10, "unit_cost_ht": 15.0},
            {"item_order": 3, "quantity": 5, "unit_cost_ht": 40.0},
            {"item_order": 4, "quantity": 2, "unit_cost_ht": 60000.0},  # 120,000 DH -> MUST BE PICKED FIRST!
            {"item_order": 5, "quantity": 1, "unit_cost_ht": 50000.0},
        ],
        config={"price_research_enabled": True, "cost_grounding_max_web_queries": 2, "price_evidence_ttl_days": 30},
    )
    assert w_cached == 2  # L1 (fresh) + L5 (VERIFIED_QUOTE)
    assert w_exec == 2
    assert called_orders[0] == 4  # Highest spend picked first!
    assert called_orders[1] == 3  # Next highest eligible (L3=200 > L2=150)


def test_p0_generic_pack_guard_blocks_industrial_keeps_stationery():
    from types import SimpleNamespace
    from src.engine.cost_estimator import CostEstimator

    est = CostEstimator.estimate_tender(
        portal_id=999001,
        source_type="bdc",
        title="Fournitures diverses",
        line_items=[
            SimpleNamespace(item_order=1, designation="Peinture glycéro blanche 25L", quantity=10, unit="BIDON"),
            SimpleNamespace(item_order=2, designation="Filtre à huile moteur diesel", quantity=8, unit="BOITE"),
            SimpleNamespace(item_order=3, designation="Paquet d'enveloppes kraft A4", quantity=10, unit="PAQUET"),
        ],
    )
    by_order = {e["item_order"]: e for e in est["line_estimates"]}
    assert by_order[1]["price_status"] == "NEEDS_SOURCE"
    assert by_order[2]["price_status"] == "NEEDS_SOURCE"
    assert by_order[3]["price_status"] != "NEEDS_SOURCE"
    assert by_order[3]["unit_cost_ht"] == 110.0


def test_p0_bpde_qty_never_overwritten_by_llm_pack_unit_multiplier():
    """Regression for #437494: 'Lot de 5 Ramettes' qty=43 must multiply by 43, NEVER by LLM unit_multiplier=5."""
    gc = compute_grounded_cost_scenarios(
        line_items=[{
            "item_order": 1,
            "designation": "Papier A3 80 g",
            "technical_specs": "Lot de 5 Ramettes papier blanc TARGET",
            "quantity": 43.0,
            "unit": "Lot de 5 Ramettes",
        }],
        plan={"lines": [{"item_order": 1, "archetype": "SKU_HARDWARE", "unit_multiplier": 5.0}]},
        evidence_rows=[{
            "line_order": 1,
            "supplier_name": "Fournishop",
            "product_title": "Lot de 5 Ramettes papier blanc TARGET Professional A3",
            "match_type": "exact",
            "price_raw": 650.0,
            "currency": "MAD",
            "tax_basis": "TTC",
            "price_ht_normalized": 541.67,
            "verification_status": "GROUNDED_WEB",
            "source_url": "https://fournishop.ma/a3",
        }],
        source_type="bdc",
    )
    assert gc.lines[0].quantity == 43.0
    assert round(gc.lines[0].base_cost_ht, 2) == round(541.67 * 43, 2)


def test_p1_ad_media_spend_artisway_436726():
    """#436726 ARTISWAY: 50,000 mobile app downloads MUST be priced as paid media (CPI × 50,000 + agency fee),
    NEVER as agency TJM man-days or with truck delivery indirects."""
    gc = compute_grounded_cost_scenarios(
        line_items=[{
            "item_order": 1,
            "designation": "Publicité et référencement de l’Application Mobile ARTISWAY sur App Store et Google Play Store.",
            "quantity": 50000.0,
            "unit": "Téléchargement",
        }],
        plan={
            "lines": [{
                "item_order": 1,
                "archetype": "AD_MEDIA_SPEND",
                "ad_media_plan": {"metric": "app_install", "target_volume": 50000, "months": 2},
            }],
            "cps_terms": {"requires_site_delivery": True, "payment_days": 90, "warranty_months": 0},
        },
        title="Publicité et référencement de l’Application Mobile ARTISWAY",
        source_type="bdc",
    )
    assert gc.dominant_archetype == "AD_MEDIA_SPEND"
    assert gc.overall_evidence_tier == "CPS_WBS_ESTIMATE"
    assert gc.price_confidence_level == "MEDIUM"
    assert gc.indirects.logistics_ht == 0.0  # No physical delivery on digital ads!
    # 50,000 × 5.5 = 275,000 + agency fee 33,000 (12%, capped 35,000) = 308,000 direct base HT
    assert gc.direct_base_cost_ht == 308000.0
    assert gc.direct_low_cost_ht < gc.direct_base_cost_ht < gc.direct_high_cost_ht
    assert "50,000" in gc.lines[0].formula_note
    assert "agence" in gc.lines[0].formula_note.lower()
    assert {p["code"] for p in gc.presets} == {"ad_agency_managed", "ad_performance_direct"}


def test_p1_labor_fte_floor_smig_2026_and_missing_postes_guard():
    """Moroccan SMIG 2026 guarding/cleaning: computes legal FTE floor when postes given,
    and refuses to invent fake totals on `1 F` AO without postes (still surfaces SMIG unit floor!)."""
    # 1. Missing postes (typical `1 F` AO #10001076905 without parsed CPS PDF)
    gc_missing = compute_grounded_cost_scenarios(
        line_items=[{
            "item_order": 1,
            "designation": "PRESTATIONS DE GARDIENNAGE, SURVEILLANCE DES EQUIPEMENTS PUBLICS DE LA VILLE DE DAKHLA",
            "quantity": 1.0,
            "unit": "F",
        }],
        plan={"lines": [{"item_order": 1, "archetype": "LABOR_FTE_FLOOR", "labor_plan": {"postes": None, "coverage": "24_7"}}]},
        title="PRESTATIONS DE GARDIENNAGE DAKHLA",
        source_type="ao",
    )
    assert gc_missing.overall_evidence_tier == "NONE"
    assert gc_missing.lines[0].base_cost_ht is None
    assert "4,145" in gc_missing.lines[0].formula_note or "4145" in gc_missing.lines[0].formula_note
    assert "24h/24" in gc_missing.lines[0].formula_note

    # 2. Explicit 2 postes 24/7 × 12 months -> legal floor = 2 × 3.8 × 4,144.56 × 12 + uniforms
    gc_ok = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Gardiennage 2 postes 24/7", "quantity": 1.0, "unit": "F"}],
        plan={
            "lines": [{
                "item_order": 1,
                "archetype": "LABOR_FTE_FLOOR",
                "labor_plan": {"postes": 2, "coverage": "24_7", "months": 12},
            }],
            "cps_terms": {"requires_site_delivery": True, "payment_days": 60, "warranty_months": 0},
        },
        title="Prestation de gardiennage",
        source_type="ao",
    )
    assert gc_ok.dominant_archetype == "LABOR_FTE_FLOOR"
    assert gc_ok.indirects.logistics_ht == 0.0  # Staffing != truck delivery
    min_legal = round((2 * 3.8 * 4144.56 * 12) + (2 * 3.8 * 600.0), 2)
    assert gc_ok.lines[0].low_cost_ht == min_legal
    assert gc_ok.lines[0].base_cost_ht > gc_ok.lines[0].low_cost_ht
    assert "SMIG 2026" in gc_ok.lines[0].formula_note


def test_p1_per_diem_unit_catering_uses_10pct_tva_and_missing_headcount_guard():
    """#10001076736 catering/hotel: missing headcount stays NONE (no invented total);
    explicit headcount × days computes clean HT cost with automatic 10% Moroccan TVA."""
    gc_missing = compute_grounded_cost_scenarios(
        line_items=[{
            "item_order": 1,
            "designation": "PRESTATION D'HEBERGEMENT ET DE RESTAURATION",
            "quantity": 1.0,
            "unit": "F",
        }],
        plan={"lines": [{"item_order": 1, "archetype": "PER_DIEM_UNIT", "per_diem_plan": {"headcount": None}}]},
        title="PRESTATION D’HEBERGEMENT ET DE RESTAURATION",
        source_type="ao",
    )
    assert gc_missing.overall_evidence_tier == "NONE"
    assert gc_missing.tva_rate_used == 10.0
    assert "10%" in gc_missing.lines[0].formula_note

    gc_ok = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Hébergement et restauration séminaire", "quantity": 1.0, "unit": "F"}],
        plan={
            "lines": [{
                "item_order": 1,
                "archetype": "PER_DIEM_UNIT",
                "per_diem_plan": {"service_kind": "pension_complete", "headcount": 40, "days": 3, "fixed_logistics_ht": 5000.0},
            }]
        },
        title="PRESTATION D’HEBERGEMENT ET DE RESTAURATION",
        source_type="ao",
    )
    assert gc_ok.tva_rate_used == 10.0
    assert gc_ok.overall_evidence_tier == "CPS_WBS_ESTIMATE"
    # 40 × 3 × 1050 + 5000 = 131,000 DH HT
    assert gc_ok.direct_base_cost_ht == 131000.0
    assert {p["code"] for p in gc_ok.presets} == {"catering_standard", "catering_volume"}


def test_p1_heuristic_archetype_classification():
    from src.engine.v3.cost_grounding import _infer_line_archetype_heuristic

    assert _infer_line_archetype_heuristic("Publicité et référencement de l'Application Mobile ARTISWAY") == "AD_MEDIA_SPEND"
    assert _infer_line_archetype_heuristic("PRESTATIONS DE GARDIENNAGE, SURVEILLANCE") == "LABOR_FTE_FLOOR"
    assert _infer_line_archetype_heuristic("Entretien et nettoyage des locaux") == "LABOR_FTE_FLOOR"
    assert _infer_line_archetype_heuristic("Hébergement et restauration des invités") == "PER_DIEM_UNIT"
    assert _infer_line_archetype_heuristic("Gestion du service de restauration internat") == "PER_DIEM_UNIT"


def test_p2_tiered_freight_cold_chain_and_js_parity():
    """#434764 FUJIFILM to Zagora: remote zone (4%) × 1.25 + 1,200 DH cold-chain handling,
    with exact Python ↔ JS simulator parity (<= 0.05 DH)."""
    import json
    import subprocess
    from src.engine.v3.cost_grounding import classify_moroccan_freight_profile

    z_hub, cc_hub, _ = classify_moroccan_freight_profile(delivery_location="Casablanca", title="Achat PC portables")
    assert (z_hub, cc_hub) == ("hub", False)

    z_zag, cc_zag, lbl_zag = classify_moroccan_freight_profile(
        delivery_location="Zagora",
        title="Films radiologie FUJIFILM",
    )
    assert (z_zag, cc_zag) == ("remote", True)
    assert "Zagora" in lbl_zag and "isotherme" in lbl_zag

    z_dakh, _, _ = classify_moroccan_freight_profile(delivery_location="Dakhla", title="Matériel réseau")
    assert z_dakh == "south"

    ind_hub = compute_moroccan_indirects_ht(direct_base_cost_ht=73125.0, freight_zone="hub", cold_chain=False)
    ind_zag = compute_moroccan_indirects_ht(direct_base_cost_ht=73125.0, freight_zone="remote", cold_chain=True)
    # Hub = 73,125 × 2% = 1,462.50; Zagora cold-chain = 73,125 × 4% × 1.25 + 1,200 = 4,856.25
    assert ind_hub.logistics_ht == 1462.50
    assert ind_zag.logistics_ht == 4856.25
    assert ind_zag.logistics_ht > ind_hub.logistics_ht * 3

    # Verify exact JS parity via Node
    js_out = subprocess.check_output(
        [
            "node",
            "-e",
            "const sim = require('./src/api/static/js/components/cost_simulator.js');"
            "console.log(JSON.stringify(sim.computeMoroccanIndirectsHt({direct_base_cost_ht:73125,freight_zone:'remote',cold_chain:true,source_type:'bdc',warranty_months:12,payment_days:90})));",
        ],
        text=True,
    ).strip()
    js_ind = json.loads(js_out)
    assert abs(js_ind["logistics_ht"] - ind_zag.logistics_ht) <= 0.05
    assert abs(js_ind["total_indirects_ht"] - ind_zag.total_indirects_ht) <= 0.05


def test_p2_volume_aware_b2b_discount_bands():
    def _run(qty: float, arch: str = "SKU_HARDWARE"):
        return compute_grounded_cost_scenarios(
            line_items=[{"item_order": 1, "designation": "Item", "quantity": qty}],
            plan={"lines": [{"item_order": 1, "archetype": arch}]},
            evidence_rows=[{
                "line_order": 1,
                "supplier_name": "DistMA",
                "match_type": "exact",
                "price_raw": 1000.0,
                "currency": "MAD",
                "tax_basis": "HT",
                "price_ht_normalized": 1000.0,
                "verification_status": "GROUNDED_WEB",
                "source_url": "https://dist.ma/p",
            }],
        ).lines[0]

    s_small = _run(2)    # <= 5: -5% low / 0% base / +10% high
    s_std = _run(15)     # 6..49: -15% low / 0% base / +10% high
    s_bulk = _run(60)    # >= 50: -22% low / 0% base / +8% high
    assert round(s_small.low_cost_ht / s_small.base_cost_ht, 2) == 0.95
    assert round(s_std.low_cost_ht / s_std.base_cost_ht, 2) == 0.85
    assert round(s_bulk.low_cost_ht / s_bulk.base_cost_ht, 2) == 0.78
    assert round(s_bulk.high_cost_ht / s_bulk.base_cost_ht, 2) == 1.08

    saas_small = _run(3, "SAAS_LICENSE")   # <= 5: -5% / 0% / +5%
    saas_bulk = _run(100, "SAAS_LICENSE")  # >= 50: -22% / -8% / +5%
    assert saas_small.base_cost_ht == 3000.0
    assert saas_bulk.low_cost_ht == 78000.0
    assert saas_bulk.base_cost_ht == 92000.0


def test_select_high_signal_dce_excerpts_finds_buried_staffing_and_bpde():
    from src.engine.v3.cost_grounding import select_high_signal_dce_excerpts

    filler = "Conditions générales administratives standard sans information chiffrée. " * 25
    buried_staff = (
        "Article 14 : Consistance de la prestation. Effectif minimum requis : 4 postes de gardiennage 24h/24 et 7j/7 "
        "pendant une durée de 12 mois avec tenue réglementaire et retenue de garantie 7%."
    )
    bpde_xls = "BPDE Bordereau des prix détail estimatif N°1 Gardiennage 4 postes Quantité 12 mois Prix unitaire HT"
    bundle = {
        "files_included": [
            {"filename": "CPS.pdf", "text": filler + "\n" + filler + "\n" + buried_staff},
            {"filename": "BPDE_chiffrage.xlsx", "text": bpde_xls},
        ]
    }
    excerpts = select_high_signal_dce_excerpts(bundle, max_excerpts=3, snippet_chars=400)
    joined = "\n".join(excerpts)
    assert "4 postes de gardiennage" in joined
    assert "BPDE_chiffrage.xlsx" in joined


def test_archetype_inputs_and_js_smig_oab_warnings():
    import json
    import subprocess

    # 1. Even on a `1 F` AO missing postes, archetype_inputs is populated for instant 0-LLM simulation
    gc_lab = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Gardiennage 24/7", "quantity": 1.0, "unit": "F"}],
        plan={"lines": [{"item_order": 1, "archetype": "LABOR_FTE_FLOOR", "labor_plan": {"postes": None, "coverage": "24_7"}}]},
        title="Gardiennage Dakhla",
        source_type="ao",
    )
    ai = gc_lab.lines[0].archetype_inputs
    assert ai is not None and ai["kind"] == "labor_fte" and ai["postes"] == 0 and ai["smig_floor_monthly"] == 4144.56

    # 2. Verify JS simulator evaluates user-typed postes=2 & triggers SMIG floor violation on aggressive discount
    js_script = (
        "const sim = require('./src/api/static/js/components/cost_simulator.js');"
        f"const gc = {json.dumps(gc_lab.model_dump())};"
        "const evOk = sim.evaluateScenario(gc, {archetype_overrides: {postes: 2, coverage: '24_7', months: 12, night_pct: 10}, discount_pct: 0}, {source_type: 'ao'});"
        "const evBad = sim.evaluateScenario(gc, {archetype_overrides: {postes: 2, coverage: '24_7', months: 12, night_pct: 0}, discount_pct: 25}, {source_type: 'ao'});"
        "const wBad = sim.checkComplianceWarnings(gc, evBad, {source_type: 'ao'});"
        "const wOab = sim.checkComplianceWarnings({dominant_archetype: 'SKU_HARDWARE'}, {direct_ht: 70000, legal_floor_ht: 0}, {source_type: 'ao', tva_rate: 20, estimate_ttc: 100000, awarded_amount_ht: 60000});"
        "const wEtude = sim.checkComplianceWarnings({dominant_archetype: 'EFFORT_WBS'}, {direct_ht: 70000, legal_floor_ht: 0}, {source_type: 'ao', is_etudes: true, tva_rate: 20, estimate_ttc: 100000, awarded_amount_ht: 60000});"
        "console.log(JSON.stringify({evOk, evBad, wBad, wOab, wEtude}));"
    )
    out = json.loads(subprocess.check_output(["node", "-e", js_script], text=True).strip())

    # Exact parity with Python legal floor formula for 2 postes × 3.8 × 12m + uniforms
    py_floor = round((2 * 3.8 * 4144.56 * 12) + (2 * 3.8 * 600.0), 2)
    assert abs(out["evOk"]["legal_floor_ht"] - py_floor) <= 0.05
    assert out["evOk"]["total_ht"] > py_floor
    assert any(w["code"] == "SMIG_FLOOR_VIOLATION" for w in out["wBad"])
    assert any(w["code"] == "OAB_ART44_RISK" for w in out["wOab"])
    assert out["wEtude"] == []  # Art. 44 excludes études







