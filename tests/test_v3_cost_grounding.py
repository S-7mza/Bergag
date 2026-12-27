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
    # Low: (2×3200 + 4×4200) + 1500 = 24,700
    # Base: (4×3200 + 8×4200) + 3000 = 49,400
    # High: (6×3200 + 14×4200) + 6000 = 84,000
    assert gc.direct_low_cost_ht == 24700.0
    assert gc.direct_base_cost_ht == 49400.0
    assert gc.direct_high_cost_ht == 84000.0
    assert gc.triangulation_status == "ALIGNED"
    assert "CMS" in gc.regime_labels[0]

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
