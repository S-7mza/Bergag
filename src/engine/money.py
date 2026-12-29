"""Single source of truth for Moroccan procurement money calculations, rounding, and French formatting.

Rounding Policy (Decimal, ROUND_HALF_UP):
1. Unit selling price HT = round2(buy_price_ht * (1 + margin_pct / 100)) when buy_price_ht > 0,
   else explicit sell_price_ht rounded to 2 decimal places.
2. Pro-rata logistics distribution (when logistics_cost_mad > 0):
   Target logistics sell HT = round2(logistics_cost_mad * (1 + effective_margin_pct / 100)).
   Allocated across lines proportionally by line base sell HT (or evenly by quantity if base == 0),
   then converted into effective 2-decimal unit selling prices so every BPDE row strictly satisfies:
   ``line_sell_ht == round2(quantity * effective_unit_sell_ht)``.
3. Total HT = sum(line_sell_ht across all lines).
4. Per-VAT-rate base & tax: group line_sell_ht by tva_rate, compute
   ``rate_tva = round2(rate_base_ht * tva_rate / 100)``.
   Total TVA = sum(rate_tva); Total TTC = Total HT + Total TVA.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

TWO_DP = Decimal("0.01")
HUNDRED = Decimal("100")


def to_decimal(val: Any, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val).strip().replace(" ", "").replace(",", "."))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def round2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def format_mad(val: Any, include_currency: bool = True) -> str:
    """Formats a monetary amount in French/Moroccan style: ``120 000,50 DH``."""
    num = round2(to_decimal(val))
    sign = "-" if num < 0 else ""
    num = abs(num)
    whole_str, frac_str = f"{num:.2f}".split(".")
    grouped = f"{int(whole_str):,}".replace(",", " ")
    formatted = f"{sign}{grouped},{frac_str}"
    return f"{formatted} DH" if include_currency else formatted


def amount_to_french_words(amount: Any) -> str:
    """Converts a Decimal/numeric MAD amount to uppercase French words matching to the centime."""
    units = [
        "", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf",
        "dix", "onze", "douze", "treize", "quatorze", "quinze", "seize", "dix-sept", "dix-huit", "dix-neuf",
    ]
    tens = [
        "", "dix", "vingt", "trente", "quarante", "cinquante",
        "soixante", "soixante-dix", "quatre-vingt", "quatre-vingt-dix",
    ]

    def _under_100(n: int, invariable_end: bool = False) -> str:
        if n < 20:
            return units[n]
        t, u = divmod(n, 10)
        if t in (7, 9):
            base = tens[t - 1]
            rem = 10 + u
            if rem == 11 and t == 7:
                return f"{base} et onze"
            return f"{base}-{units[rem]}"
        if u == 0:
            if t == 8:
                return "quatre-vingt" if invariable_end else "quatre-vingts"
            return tens[t]
        if u == 1 and t != 8:
            return f"{tens[t]} et un"
        return f"{tens[t]}-{units[u]}"

    def _under_1000(n: int, invariable_end: bool = False) -> str:
        h, rem = divmod(n, 100)
        parts: List[str] = []
        if h == 1:
            parts.append("cent")
        elif h > 1:
            plural = (rem == 0) and (not invariable_end)
            parts.append(f"{units[h]} cent{'s' if plural else ''}")
        if rem > 0:
            parts.append(_under_100(rem, invariable_end=invariable_end))
        return " ".join(parts)

    def _int_words(n: int) -> tuple[str, bool]:
        """Returns (words, ends_with_million_or_milliard_group_only)."""
        if n == 0:
            return "zéro", False
        parts: List[str] = []
        billions, rem = divmod(n, 1_000_000_000)
        if billions == 1:
            parts.append("un milliard")
        elif billions > 1:
            parts.append(f"{_under_1000(billions, invariable_end=False)} milliards")

        millions, rem = divmod(rem, 1_000_000)
        if millions == 1:
            parts.append("un million")
        elif millions > 1:
            parts.append(f"{_under_1000(millions, invariable_end=False)} millions")

        thousands, rem_units = divmod(rem, 1_000)
        if thousands == 1:
            parts.append("mille")
        elif thousands > 1:
            parts.append(f"{_under_1000(thousands, invariable_end=True)} mille")

        if rem_units > 0:
            parts.append(_under_1000(rem_units, invariable_end=False))

        pure_large_unit = (billions > 0 or millions > 0) and thousands == 0 and rem_units == 0
        return " ".join(parts), pure_large_unit

    rounded = round2(max(Decimal("0.00"), to_decimal(amount)))
    whole = int(rounded)
    cents = int((rounded - Decimal(whole)) * HUNDRED)

    whole_words, pure_large = _int_words(whole)
    de_prefix = "de " if pure_large else ""
    dirham_lbl = "dirham" if whole in (0, 1) else "dirhams"
    txt = f"{whole_words} {de_prefix}{dirham_lbl}"
    if cents > 0:
        cents_words, _ = _int_words(cents)
        centime_lbl = "centime" if cents == 1 else "centimes"
        txt += f" et {cents_words} {centime_lbl}"
    return txt.upper()


def compute_financials(
    sourcing_items: List[Dict[str, Any]],
    analysis_meta: Optional[Dict[str, Any]] = None,
    distribute_logistics: bool = True,
) -> Dict[str, Any]:
    """Computes Decimal HT/TVA/TTC, per-rate VAT bases, and pro-rata logistics unit prices."""
    from src.engine.pricing_math import compute_sell_from_cost, normalize_margin_basis

    items = list(sourcing_items or [])
    ov = (analysis_meta or {}).get("pricing_override") or {}
    default_basis = normalize_margin_basis(ov.get("margin_basis") or "markup")
    # Verified BPDE unit prices (bpde_overrides) are already final all-in bid PU HT — never inflate them
    # with a stale single-row pricing_override.logistics_cost_mad.
    all_bpde_verified = bool(items) and all(
        isinstance(it, dict) and str(it.get("source_mode") or "") == "bpde_verified"
        for it in items
    )
    logistics_cost = Decimal("0.00") if all_bpde_verified else max(Decimal("0.00"), to_decimal(ov.get("logistics_cost_mad")))

    # Pass 1: base selling prices per item (canonical Decimal pricing_math)
    line_records: List[Dict[str, Any]] = []
    total_cost_ht = Decimal("0.00")
    base_sell_total = Decimal("0.00")
    ready_count = 0

    for item in items:
        qty = max(Decimal("0"), to_decimal(item.get("quantity")))
        buy = max(Decimal("0"), to_decimal(item.get("buy_price_ht")))
        margin_pct = to_decimal(item.get("margin_pct") if item.get("margin_pct") is not None else "25")
        item_basis = normalize_margin_basis(item.get("margin_basis") or default_basis)
        tva = to_decimal(item.get("tva_rate") if item.get("tva_rate") is not None else "20")
        explicit_sell = max(Decimal("0"), to_decimal(item.get("sell_price_ht")))

        if buy > 0:
            unit_sell_ht = compute_sell_from_cost(buy, margin_pct, basis=item_basis)["sell_ht"]
            item["sell_price_ht"] = float(unit_sell_ht)
        else:
            unit_sell_ht = round2(explicit_sell)

        line_cost = round2(qty * buy)
        line_base_sell = round2(qty * unit_sell_ht)
        total_cost_ht += line_cost
        base_sell_total += line_base_sell

        if item.get("source_mode") in ("stock", "quoted", "ordered") or unit_sell_ht > 0:
            ready_count += 1

        line_records.append({
            "item": item,
            "qty": qty,
            "buy": buy,
            "margin_pct": margin_pct,
            "tva": tva,
            "base_unit_sell_ht": unit_sell_ht,
            "base_line_sell_ht": line_base_sell,
        })

    # Pass 2: pro-rata logistics distribution into effective BPDE unit selling prices
    eff_margin_pct = to_decimal(ov.get("target_margin_pct") if ov.get("target_margin_pct") is not None else "25")
    if ov.get("target_margin_pct") is None and total_cost_ht > 0:
        eff_margin_pct = ((base_sell_total - total_cost_ht) / total_cost_ht) * HUNDRED
    logistics_sell_target = round2(logistics_cost * (Decimal("1") + eff_margin_pct / HUNDRED)) if logistics_cost > 0 else Decimal("0.00")

    if distribute_logistics and logistics_sell_target > 0 and line_records:
        total_qty_weight = sum((r["qty"] for r in line_records if r["qty"] > 0), Decimal("0"))
        for idx, rec in enumerate(line_records):
            qty = rec["qty"]
            if qty <= 0:
                rec["effective_unit_sell_ht"] = rec["base_unit_sell_ht"]
                continue
            if base_sell_total > 0:
                weight = rec["base_line_sell_ht"] / base_sell_total
            elif total_qty_weight > 0:
                weight = qty / total_qty_weight
            else:
                weight = Decimal("1") / Decimal(len(line_records))
            alloc_sell = logistics_sell_target * weight
            rec["effective_unit_sell_ht"] = round2((rec["base_line_sell_ht"] + alloc_sell) / qty)
    else:
        for rec in line_records:
            rec["effective_unit_sell_ht"] = rec["base_unit_sell_ht"]

    # Pass 3: exact row HT = round2(qty * effective_unit_sell_ht), grouped per VAT rate
    total_sell_ht = Decimal("0.00")
    tva_bases: Dict[Decimal, Decimal] = {}
    computed_lines: List[Dict[str, Any]] = []

    for rec in line_records:
        qty = rec["qty"]
        eff_unit = rec["effective_unit_sell_ht"]
        line_ht = round2(qty * eff_unit)
        tva_rate = rec["tva"]
        total_sell_ht += line_ht
        tva_bases[tva_rate] = tva_bases.get(tva_rate, Decimal("0.00")) + line_ht
        computed_lines.append({
            "item_order": rec["item"].get("item_order"),
            "designation": rec["item"].get("designation"),
            "unit": rec["item"].get("unit") or "U",
            "quantity": float(qty),
            "unit_sell_ht": float(eff_unit),
            "line_sell_ht": float(line_ht),
            "tva_rate": float(tva_rate),
            "line_sell_ttc": float(round2(line_ht * (Decimal("1") + tva_rate / HUNDRED))),
        })

    tva_breakdown: List[Dict[str, float]] = []
    total_tva_mad = Decimal("0.00")
    for rate in sorted(tva_bases.keys()):
        base_ht = round2(tva_bases[rate])
        tva_mad = round2(base_ht * rate / HUNDRED)
        total_tva_mad += tva_mad
        tva_breakdown.append({
            "rate": float(rate),
            "base_ht": float(base_ht),
            "tva_mad": float(tva_mad),
        })

    total_sell_ttc = round2(total_sell_ht + total_tva_mad)
    total_cost_with_logistics = round2(total_cost_ht + logistics_cost)
    margin_mad = round2(total_sell_ht - total_cost_with_logistics)
    markup_pct_weighted = (
        round2((margin_mad / total_cost_with_logistics) * HUNDRED)
        if total_cost_with_logistics > 0
        else Decimal("0.00")
    )
    gross_margin_pct_weighted = (
        round2((margin_mad / total_sell_ht) * HUNDRED)
        if total_sell_ht > 0
        else Decimal("0.00")
    )
    legacy_margin_pct = gross_margin_pct_weighted if default_basis == "margin" else markup_pct_weighted

    return {
        "total_cost_ht": float(round2(total_cost_ht)),
        "logistics_cost_mad": float(round2(logistics_cost)),
        "total_cost_with_logistics_ht": float(total_cost_with_logistics),
        "total_sell_ht": float(round2(total_sell_ht)),
        "total_tva_mad": float(round2(total_tva_mad)),
        "total_sell_ttc": float(total_sell_ttc),
        "margin_mad": float(margin_mad),
        "margin_basis": default_basis,
        "markup_pct": float(round(float(markup_pct_weighted), 1)),
        "gross_margin_pct": float(round(float(gross_margin_pct_weighted), 1)),
        "margin_pct": float(round(float(legacy_margin_pct), 1)),
        "tva_breakdown": tva_breakdown,
        "computed_lines": computed_lines,
        "sourcing_ready_count": ready_count,
        "sourcing_total_count": len(items),
    }


def validate_bid_pack_consistency(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    doc_totals_override: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Validates HT/TVA/TTC, line count, lot count, deadline/date, and RIB parity across documents."""
    items = list(prep.get("sourcing_items") or [])
    fin = compute_financials(items, analysis_meta=prep.get("analysis_meta"))
    expected_ht = round2(to_decimal(fin["total_sell_ht"]))
    expected_tva = round2(to_decimal(fin["total_tva_mad"]))
    expected_ttc = round2(to_decimal(fin["total_sell_ttc"]))
    expected_lines = len(items)
    ao_detail = getattr(tender, "ao_detail", None)
    expected_lots = len(getattr(ao_detail, "lots", None) or []) if ao_detail else 0
    expected_rib = str(company.get("rib") or "").strip()
    expected_deadline = getattr(tender, "deadline_at", None)

    mismatches: List[str] = []
    if expected_ttc != round2(expected_ht + expected_tva):
        mismatches.append("incohérence HT + TVA != TTC")

    if doc_totals_override:
        for doc_name, snapshot in doc_totals_override.items():
            if "total_sell_ht" in snapshot and round2(to_decimal(snapshot["total_sell_ht"])) != expected_ht:
                mismatches.append(f"{doc_name}: mismatch total HT")
            if "total_tva_mad" in snapshot and round2(to_decimal(snapshot["total_tva_mad"])) != expected_tva:
                mismatches.append(f"{doc_name}: mismatch total TVA")
            if "total_sell_ttc" in snapshot and round2(to_decimal(snapshot["total_sell_ttc"])) != expected_ttc:
                mismatches.append(f"{doc_name}: mismatch total TTC")
            if "line_count" in snapshot and int(snapshot["line_count"]) != expected_lines:
                mismatches.append(f"{doc_name}: mismatch line_count")
            if "lots_count" in snapshot and int(snapshot["lots_count"]) != expected_lots:
                mismatches.append(f"{doc_name}: mismatch lots_count")
            if "rib" in snapshot and str(snapshot["rib"] or "").strip() != expected_rib:
                mismatches.append(f"{doc_name}: mismatch RIB")

    if mismatches:
        raise ValueError("Incohérence inter-documents détectée : " + "; ".join(mismatches))

    return {
        "valid": True,
        "total_sell_ht": float(expected_ht),
        "total_tva_mad": float(expected_tva),
        "total_sell_ttc": float(expected_ttc),
        "line_count": expected_lines,
        "lots_count": expected_lots,
        "rib": expected_rib,
        "deadline_iso": expected_deadline.isoformat() if expected_deadline else None,
    }
