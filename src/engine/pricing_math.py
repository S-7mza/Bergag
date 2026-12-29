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


def compute_per_line_tva(
    lines: list[Dict[str, Any]],
    *,
    default_tva_rate: Any = 20,
    amount_key: str = "line_sell_ht",
) -> Dict[str, Any]:
    """Compute exact Decimal HT, per-rate TVA, and TTC across mixed-TVA Moroccan schedules (0/7/10/14/20%)."""
    def_tva = q2(max(Decimal("0"), to_dec(default_tva_rate, "20")))
    by_rate: Dict[Decimal, Decimal] = {}
    total_ht = Decimal("0.00")
    for ln in lines or []:
        if not isinstance(ln, dict):
            continue
        amt_raw = ln.get(amount_key)
        if amt_raw is None:
            continue
        amt = q2(max(Decimal("0"), to_dec(amt_raw)))
        r_raw = ln.get("tva_rate")
        rate = q2(max(Decimal("0"), to_dec(r_raw))) if r_raw is not None else def_tva
        by_rate[rate] = by_rate.get(rate, Decimal("0.00")) + amt
        total_ht += amt

    total_ht = q2(total_ht)
    total_tva = Decimal("0.00")
    breakdown: Dict[str, Dict[str, Decimal]] = {}
    for rate, base_ht in sorted(by_rate.items()):
        base_q = q2(base_ht)
        tva_q = q2(base_q * rate / HUNDRED)
        total_tva += tva_q
        breakdown[str(rate)] = {"base_ht": base_q, "tva_mad": tva_q}
    total_tva = q2(total_tva)
    eff_rate = q2((total_tva / total_ht) * HUNDRED) if total_ht > Decimal("0") else def_tva
    return {
        "total_ht": total_ht,
        "total_tva_mad": total_tva,
        "total_ttc": q2(total_ht + total_tva),
        "effective_tva_rate": eff_rate,
        "has_mixed_tva": len(by_rate) > 1,
        "by_rate": breakdown,
    }


_CANONICAL_FREIGHT_ZONES: Dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "hub": (Decimal("0.02"), Decimal("500.00"), Decimal("6000.00")),
    "regional": (Decimal("0.025"), Decimal("750.00"), Decimal("9000.00")),
    "remote": (Decimal("0.04"), Decimal("1800.00"), Decimal("14000.00")),
    "south": (Decimal("0.055"), Decimal("3000.00"), Decimal("20000.00")),
}


def compute_canonical_indirects_ht(
    *,
    direct_base_cost_ht: Any,
    source_type: str = "bdc",
    payment_days: int = 90,
    warranty_months: int = 12,
    retenue_garantie_pct: Any = 0,
    caution_provisoire_mad: Any = None,
    caution_definitive_pct: Any = None,
    annual_financing_rate: Any = "0.065",
    payment_calendar_bfr_ht: Any = None,
    requires_site_delivery: bool = True,
    freight_zone: str = "hub",
    logistics_override_ht: Any = None,
    sga_pct: Any = 0,
    risk_reserve_ht: Any = 0,
) -> Dict[str, Decimal]:
    """Single canonical Decimal Moroccan landed-cost indirects calculator (shared across AO & BDC engines)."""
    direct = q2(max(Decimal("0"), to_dec(direct_base_cost_ht)))
    if direct <= Decimal("0"):
        z = Decimal("0.00")
        return {
            "logistics_ht": z,
            "bfr_financing_ht": z,
            "guarantee_fees_ht": z,
            "warranty_reserve_ht": z,
            "sga_ht": z,
            "risk_reserve_ht": z,
            "total_indirects_ht": z,
        }

    is_ao = str(source_type or "bdc").strip().lower() == "ao"
    # 1. Logistics / delivery HT
    if logistics_override_ht is not None:
        logistics = q2(max(Decimal("0"), to_dec(logistics_override_ht)))
    elif requires_site_delivery:
        rate_f, min_f, max_f = _CANONICAL_FREIGHT_ZONES.get(freight_zone, _CANONICAL_FREIGHT_ZONES["hub"])
        logistics = q2(min(max(direct * rate_f, min_f), max_f))
    else:
        logistics = Decimal("0.00")

    # 2. BFR financing (prefer payment_calendar single source of truth when supplied)
    rate_ann = max(Decimal("0"), to_dec(annual_financing_rate, "0.065"))
    rg_pct = max(Decimal("0"), to_dec(retenue_garantie_pct, "0"))
    if is_ao and rg_pct == Decimal("0"):
        rg_pct = Decimal("7")
    w_months = max(0, min(int(warranty_months or 12), 60))
    if payment_calendar_bfr_ht is not None and to_dec(payment_calendar_bfr_ht) > Decimal("0"):
        bfr = q2(to_dec(payment_calendar_bfr_ht))
    else:
        p_days = max(0, min(int(payment_days or 90), 365))
        bfr_base = direct * rate_ann * (Decimal(p_days) / Decimal("365"))
        rg_m = max(12, w_months)
        bfr_rg = direct * (rg_pct / HUNDRED) * rate_ann * (Decimal(rg_m) / Decimal("12")) if rg_pct > Decimal("0") else Decimal("0")
        bfr = q2(bfr_base + bfr_rg)

    # 3. Bank guarantee fees (AO: caution provisoire + 3% caution définitive over warranty horizon)
    guar = Decimal("0.00")
    if caution_provisoire_mad is not None and to_dec(caution_provisoire_mad) > Decimal("0"):
        guar += to_dec(caution_provisoire_mad) * Decimal("0.015")
    cd_pct = to_dec(caution_definitive_pct, "3" if is_ao else "0") if (caution_definitive_pct is not None or is_ao) else Decimal("0")
    if is_ao and cd_pct > Decimal("0"):
        cd_years = max(Decimal("1"), Decimal(w_months) / Decimal("12"))
        guar += direct * (cd_pct / HUNDRED) * Decimal("0.02") * cd_years
    guar = q2(guar)

    # 4. Warranty / SAV reserve
    sav_rate = Decimal("0.03") if w_months >= 24 else Decimal("0.015")
    warranty = q2(direct * sav_rate) if w_months > 0 else Decimal("0.00")

    # 5. Optional SG&A + risk reserve
    sga = q2(direct * max(Decimal("0"), to_dec(sga_pct, "0")) / HUNDRED)
    risk = q2(max(Decimal("0"), to_dec(risk_reserve_ht, "0")))

    total = q2(logistics + bfr + guar + warranty + sga + risk)
    return {
        "logistics_ht": logistics,
        "bfr_financing_ht": bfr,
        "guarantee_fees_ht": guar,
        "warranty_reserve_ht": warranty,
        "sga_ht": sga,
        "risk_reserve_ht": risk,
        "total_indirects_ht": total,
    }
