"""Canonical exact-Decimal pricing, costing, margin/markup & adjustment engine.

Single source of truth shared by:
- `src/engine/cost_estimator.py` (Annexe A UI)
- `src/engine/agent/pricing_voice.py` (voice proposals & what-if)
- `src/engine/agent/tools.py` (`compute_cost_scenario` agent tool)

Invariants:
- All money arithmetic uses `Decimal` quantized to `0.01` (`ROUND_HALF_UP`).
- Always distinguishes `markup` (taux de majoration on cost: `cost * (1 + m)`)
  from `margin` / `price` (taux de marge brute on selling price: `cost / (1 - m)`),
  and returns BOTH equivalent percentages side by side.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Optional

Q2 = Decimal("0.01")
HUNDRED = Decimal("100")


def to_dec(val: Any, default: str = "0") -> Decimal:
    if isinstance(val, Decimal):
        return val
    if val is None or val == "":
        return Decimal(default)
    try:
        return Decimal(str(val).strip().replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def q2(val: Decimal) -> Decimal:
    return val.quantize(Q2, rounding=ROUND_HALF_UP)


def normalize_margin_basis(basis: Optional[str]) -> str:
    b = str(basis or "markup").strip().lower()
    if b in ("price", "selling_price", "marge", "margin", "gross_margin"):
        return "margin"
    return "markup"


def compute_sell_from_cost(
    cost_ht: Any,
    pct: Any,
    basis: str = "markup",
) -> Dict[str, Any]:
    """Compute exact HT selling price, gross margin MAD, and BOTH equivalent percentages."""
    c = max(Decimal("0.00"), q2(to_dec(cost_ht)))
    m_pct = to_dec(pct)
    norm_basis = normalize_margin_basis(basis)

    if c == Decimal("0.00"):
        return {
            "cost_ht": Decimal("0.00"),
            "sell_ht": Decimal("0.00"),
            "margin_mad": Decimal("0.00"),
            "basis": norm_basis,
            "markup_pct": Decimal("0.00"),
            "margin_on_price_pct": Decimal("0.00"),
        }

    if norm_basis == "margin":
        m = max(Decimal("-0.90"), min(Decimal("0.85"), m_pct / HUNDRED))
        denom = Decimal("1") - m
        sell_ht = q2(c / denom)
        margin_mad = q2(sell_ht - c)
        markup_pct = q2((m / denom) * HUNDRED) if denom > 0 else Decimal("0.00")
        margin_on_price_pct = q2(m * HUNDRED)
    else:
        m = m_pct / HUNDRED
        sell_ht = q2(c * (Decimal("1") + m))
        margin_mad = q2(sell_ht - c)
        markup_pct = q2(m_pct)
        margin_on_price_pct = q2((margin_mad / sell_ht) * HUNDRED) if sell_ht > 0 else Decimal("0.00")

    return {
        "cost_ht": c,
        "sell_ht": sell_ht,
        "margin_mad": margin_mad,
        "basis": norm_basis,
        "markup_pct": markup_pct,
        "margin_on_price_pct": margin_on_price_pct,
    }


def ht_to_ttc(amount_ht: Any, tva_rate: Any = 20) -> Dict[str, Decimal]:
    ht = q2(to_dec(amount_ht))
    tv = q2(to_dec(tva_rate, "20"))
    tva_mad = q2(ht * tv / HUNDRED)
    return {"ht": ht, "tva_rate": tv, "tva_mad": tva_mad, "ttc": q2(ht + tva_mad)}


def ttc_to_ht(amount_ttc: Any, tva_rate: Any = 20) -> Dict[str, Decimal]:
    ttc = q2(to_dec(amount_ttc))
    tv = q2(to_dec(tva_rate, "20"))
    denom = Decimal("1") + (tv / HUNDRED)
    ht = q2(ttc / denom) if denom > 0 else ttc
    return {"ht": ht, "tva_rate": tv, "tva_mad": q2(ttc - ht), "ttc": ttc}


def cost_service(
    *,
    effort_jh: Any,
    tjm_ht: Any,
    licenses_ht: Any = 0,
    travel_ht: Any = 0,
    subcontract_ht: Any = 0,
    risk_pct: Any = 0,
) -> Dict[str, Decimal]:
    """Exact Decimal service costing: `(effort_jh * tjm_ht) + direct extras + risk reserve`."""
    jh = max(Decimal("0"), to_dec(effort_jh))
    tjm = max(Decimal("0"), to_dec(tjm_ht))
    labor_ht = q2(jh * tjm)
    lic = q2(max(Decimal("0"), to_dec(licenses_ht)))
    trav = q2(max(Decimal("0"), to_dec(travel_ht)))
    sub = q2(max(Decimal("0"), to_dec(subcontract_ht)))
    base_ht = q2(labor_ht + lic + trav + sub)
    rp = max(Decimal("0"), to_dec(risk_pct))
    risk_mad = q2(base_ht * rp / HUNDRED)
    total_ht = q2(base_ht + risk_mad)
    return {
        "effort_jh": jh,
        "tjm_ht": q2(tjm),
        "labor_ht": labor_ht,
        "licenses_ht": lic,
        "travel_ht": trav,
        "subcontract_ht": sub,
        "base_cost_ht": base_ht,
        "risk_pct": q2(rp),
        "risk_mad": risk_mad,
        "total_cost_ht": total_ht,
    }


def cost_product(
    *,
    quantity: Any,
    unit_buy_ht: Any,
    transport_ht: Any = 0,
    import_pct: Any = 0,
    warranty_pct: Any = 0,
    risk_pct: Any = 0,
) -> Dict[str, Decimal]:
    """Exact Decimal landed product costing: `(qty * pu) + import + warranty + transport + risk`."""
    qty = max(Decimal("0"), to_dec(quantity))
    pu = max(Decimal("0"), to_dec(unit_buy_ht))
    goods_ht = q2(qty * pu)
    imp = q2(goods_ht * max(Decimal("0"), to_dec(import_pct)) / HUNDRED)
    war = q2(goods_ht * max(Decimal("0"), to_dec(warranty_pct)) / HUNDRED)
    tr = q2(max(Decimal("0"), to_dec(transport_ht)))
    base_ht = q2(goods_ht + imp + war + tr)
    rp = max(Decimal("0"), to_dec(risk_pct))
    risk_mad = q2(base_ht * rp / HUNDRED)
    total_ht = q2(base_ht + risk_mad)
    landed_unit = q2(total_ht / qty) if qty > 0 else Decimal("0.00")
    return {
        "quantity": qty,
        "unit_buy_ht": q2(pu),
        "goods_ht": goods_ht,
        "import_mad": imp,
        "warranty_mad": war,
        "transport_ht": tr,
        "base_cost_ht": base_ht,
        "risk_pct": q2(rp),
        "risk_mad": risk_mad,
        "total_cost_ht": total_ht,
        "landed_unit_cost_ht": landed_unit,
    }


def adjust_amount(
    base_amount: Any,
    *,
    delta_pct: Any = None,
    delta_abs: Any = None,
) -> Dict[str, Decimal]:
    """Apply `+X%` / `-X%` and/or `+X DH` / `-X DH` cleanly with exact Decimal math."""
    before = q2(to_dec(base_amount))
    after = before
    if delta_pct is not None:
        dp = to_dec(delta_pct)
        after = q2(after * (Decimal("1") + dp / HUNDRED))
    if delta_abs is not None:
        after = q2(after + to_dec(delta_abs))
    diff = q2(after - before)
    eff_pct = q2((diff / before) * HUNDRED) if before != 0 else Decimal("0.00")
    return {
        "before": before,
        "after": after,
        "delta_abs": diff,
        "delta_pct": eff_pct,
    }


def reverse_from_budget_ttc(
    *,
    budget_ttc: Any,
    target_pct: Any,
    basis: str = "markup",
    tva_rate: Any = 20,
    logistics_ht: Any = 0,
) -> Dict[str, Decimal]:
    """Given a max TTC budget, compute the maximum sell HT and total/direct cost HT."""
    conv = ttc_to_ht(budget_ttc, tva_rate=tva_rate)
    max_sell_ht = conv["ht"]
    norm_basis = normalize_margin_basis(basis)
    m = to_dec(target_pct) / HUNDRED

    if norm_basis == "margin":
        m_clamped = max(Decimal("-0.90"), min(Decimal("0.85"), m))
        max_total_cost_ht = q2(max_sell_ht * (Decimal("1") - m_clamped))
    else:
        denom = Decimal("1") + m
        max_total_cost_ht = q2(max_sell_ht / denom) if denom > 0 else Decimal("0.00")

    log_ht = q2(max(Decimal("0"), to_dec(logistics_ht)))
    max_direct_cost_ht = q2(max(Decimal("0.00"), max_total_cost_ht - log_ht))
    return {
        "budget_ttc": conv["ttc"],
        "tva_rate": conv["tva_rate"],
        "max_sell_ht": max_sell_ht,
        "margin_mad": q2(max_sell_ht - max_total_cost_ht),
        "logistics_ht": log_ht,
        "max_total_cost_ht": max_total_cost_ht,
        "max_direct_cost_ht": max_direct_cost_ht,
    }
