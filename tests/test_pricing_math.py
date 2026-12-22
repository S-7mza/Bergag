"""Golden parity tests for canonical Decimal `src/engine/pricing_math.py` and `calc` chained %."""

from __future__ import annotations

from decimal import Decimal

from src.engine import pricing_math as pm
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS
from src.engine.agent.pricing_voice import compute_quote_totals
from src.engine.agent.tools import TOOL_REGISTRY, safe_eval_arithmetic
from src.engine.cost_estimator import compute_selling_price_ht


def test_service_costing_sage1000_case():
    # 30 J/H x 990 DH HT = 29 700 DH HT (+ 1 500 travel = 31 200 HT, + 25% markup = 39 000 HT, + 20% TVA = 46 800 TTC)
    svc = pm.cost_service(effort_jh=30, tjm_ht=990, travel_ht=1500)
    assert svc["labor_ht"] == Decimal("29700.00")
    assert svc["total_cost_ht"] == Decimal("31200.00")

    sell = pm.compute_sell_from_cost(svc["total_cost_ht"], 25, basis="markup")
    assert sell["sell_ht"] == Decimal("39000.00")
    assert sell["margin_mad"] == Decimal("7800.00")
    assert sell["markup_pct"] == Decimal("25.00")
    assert sell["margin_on_price_pct"] == Decimal("20.00")

    ttc = pm.ht_to_ttc(sell["sell_ht"], tva_rate=20)
    assert ttc["tva_mad"] == Decimal("7800.00")
    assert ttc["ttc"] == Decimal("46800.00")


def test_product_costing_landed_fees():
    # 100 x 120 = 12 000 + 8% import (960) + 500 transport = 13 460 HT -> 134.60 landed unit cost
    prod = pm.cost_product(quantity=100, unit_buy_ht=120, import_pct=8, transport_ht=500)
    assert prod["goods_ht"] == Decimal("12000.00")
    assert prod["import_mad"] == Decimal("960.00")
    assert prod["total_cost_ht"] == Decimal("13460.00")
    assert prod["landed_unit_cost_ht"] == Decimal("134.60")


def test_margin_vs_markup_and_cross_module_parity():
    mk = pm.compute_sell_from_cost(10000, 25, basis="markup")
    mg = pm.compute_sell_from_cost(10000, 25, basis="margin")

    assert mk["sell_ht"] == Decimal("12500.00")
    assert mk["margin_on_price_pct"] == Decimal("20.00")
    assert mg["sell_ht"] == Decimal("13333.33")
    assert mg["markup_pct"] == Decimal("33.33")

    # Parity with CostEstimator
    ce_sell, ce_mg, ce_other = compute_selling_price_ht(10000, 25, margin_basis="markup")
    assert ce_sell == 12500.0 and ce_mg == 2500.0 and ce_other == 20.0
    ce_sell2, ce_mg2, ce_other2 = compute_selling_price_ht(10000, 25, margin_basis="price")
    assert ce_sell2 == 13333.33 and ce_mg2 == 3333.33 and ce_other2 == 33.33

    # Parity with pricing_voice (both markup and margin)
    items = [{"line_no": 1, "quantity": 1, "unit_cost_ht": 10000}]
    pv_mk = compute_quote_totals(items, margin_pct=25, logistics_ht=0, tva_rate=20, margin_basis="markup")
    pv_mg = compute_quote_totals(items, margin_pct=25, logistics_ht=0, tva_rate=20, margin_basis="margin")
    assert pv_mk["sell_ht"] == Decimal("12500.00")
    assert pv_mg["sell_ht"] == Decimal("13333.33")


def test_adjustments_chained_pct_and_reverse_budget():
    a1 = pm.adjust_amount(1000, delta_pct=10)
    assert a1["after"] == Decimal("1100.00")
    a2 = pm.adjust_amount(1000, delta_pct=-15)
    assert a2["after"] == Decimal("850.00")
    a3 = pm.adjust_amount(1000, delta_abs=2500)
    assert a3["after"] == Decimal("3500.00")

    # Previously silently returned 1000.3!
    assert safe_eval_arithmetic("1000 + 20% + 10%") == 1320.0
    assert safe_eval_arithmetic("1000 - 10% + 10%") == 990.0

    # Reverse from 60 000 DH TTC at 20% TVA -> 50 000 HT -> /1.25 = 40 000 max total cost HT
    rev = pm.reverse_from_budget_ttc(budget_ttc=60000, target_pct=25, basis="markup", tva_rate=20, logistics_ht=1500)
    assert rev["max_sell_ht"] == Decimal("50000.00")
    assert rev["max_total_cost_ht"] == Decimal("40000.00")
    assert rev["max_direct_cost_ht"] == Decimal("38500.00")

    assert "compute_cost_scenario" in TOOL_REGISTRY
    assert "compute_cost_scenario" in LIVE_VOICE_ALLOWED_TOOLS
