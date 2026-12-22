"""Voice-first pricing, supplier quotes, Decimal what-if, Art. 91 ceiling & RFQ engine (Prompt 4).

Invariants:
- All arithmetic uses `Decimal` quantized to 0.01 (never float drift, never LLM math).
- `price_whatif` and `check_ceiling` are read-only, deterministic, and FREE (0 credits).
- Dictated supplier prices use `source="voice"` and Tier 2 numeric-safety readback.
- `price_corridor` always carries `tax_basis="TTC"` plus sample size `n` and similarity level.
- No auto-sending emails to suppliers when no mailer is configured.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine.agent.config_constants import (
    AGENT_CREDIT_COSTS,
    ART91_DEFAULT_CEILING_TTC,
    DEFAULT_MARGIN_PCT,
    DEFAULT_TVA_RATE,
)

Q2 = Decimal("0.01")

_FR_UNITS: Dict[str, int] = {
    "zero": 0, "zéro": 0,
    "un": 1, "une": 1,
    "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "six": 6, "sept": 7, "huit": 8, "neuf": 9,
    "dix": 10, "onze": 11, "douze": 12, "treize": 13, "quatorze": 14, "quinze": 15, "seize": 16,
    "vingt": 20, "trente": 30, "quarante": 40, "cinquante": 50, "soixante": 60,
}


def _d(val: Any, default: str = "0") -> Decimal:
    if isinstance(val, Decimal):
        return val
    if val is None or val == "":
        return Decimal(default)
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _q(val: Decimal) -> Decimal:
    return val.quantize(Q2, rounding=ROUND_HALF_UP)


def _fmt_fr(val: Decimal) -> str:
    """Format Decimal with French thin-space thousands (e.g. '1 250' or '1 250,50')."""
    qv = _q(val)
    if qv == qv.to_integral_value():
        return f"{int(qv):,}".replace(",", " ")
    return f"{qv:,.2f}".replace(",", " ").replace(".", ",")


def parse_spoken_amount(raw: Any) -> Decimal:
    """Parse numeric or French-spoken amounts into exact `Decimal` (centime precision).

    Examples:
        parse_spoken_amount("1250") -> Decimal("1250.00")
        parse_spoken_amount("1 250,50 DH HT") -> Decimal("1250.50")
        parse_spoken_amount("mille deux cent cinquante") -> Decimal("1250.00")
    """
    if isinstance(raw, (int, float, Decimal)):
        return _q(_d(raw))

    s = str(raw or "").strip().lower()
    if not s:
        raise ValueError("Montant vide.")

    # Direct numeric extraction first
    cleaned = s.replace("\u00a0", " ").replace("\u202f", " ")
    cleaned = re.sub(r"(?i)\b(dh|mad|dirhams?|ht|ttc|hors\s+taxe|toutes\s+taxes\s+comprises)\b", "", cleaned)
    cleaned_num = cleaned.replace(" ", "").replace(",", ".")
    if re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned_num):
        return _q(Decimal(cleaned_num))

    # French words parser
    tokens = re.sub(r"[-'’]+", " ", cleaned).split()
    total = 0
    current = 0
    matched_any = False

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("et",):
            i += 1
            continue
        if tok in _FR_UNITS:
            current += _FR_UNITS[tok]
            matched_any = True
        elif tok == "quatre" and i + 1 < len(tokens) and tokens[i + 1] == "vingts":
            current += 80
            matched_any = True
            i += 1
        elif tok in ("cent", "cents"):
            current = (current if current else 1) * 100
            matched_any = True
        elif tok in ("mille", "milles"):
            total += (current if current else 1) * 1000
            current = 0
            matched_any = True
        elif tok in ("million", "millions"):
            total += (current if current else 1) * 1_000_000
            current = 0
            matched_any = True
        elif re.fullmatch(r"\d+(?:[.,]\d+)?", tok):
            return _q(Decimal(tok.replace(",", ".")))
        i += 1

    if not matched_any:
        raise ValueError(f"Montant non reconnu : « {raw} »")
    return _q(Decimal(total + current))


def compute_quote_totals(
    items: Sequence[Dict[str, Any]],
    *,
    margin_pct: Any = 25,
    logistics_ht: Any = 0,
    tva_rate: Any = 20,
    margin_basis: str = "markup",
) -> Dict[str, Any]:
    """Compute exact Decimal totals delegating to canonical `pricing_math.py`."""
    from src.engine.pricing_math import compute_sell_from_cost, ht_to_ttc

    subtotal_ht = Decimal("0.00")
    for it in items or []:
        qty = _d(it.get("quantity") if it.get("quantity") is not None else it.get("qty"), "0")
        pu = _d(it.get("unit_cost_ht") if it.get("unit_cost_ht") is not None else it.get("unit_price_ht"), "0")
        subtotal_ht += _q(qty * pu)

    log_ht = _q(_d(logistics_ht, "0"))
    cost_total_ht = _q(subtotal_ht + log_ht)
    mg_pct = _q(_d(margin_pct, "0"))
    tv_rate = _q(_d(tva_rate, "20"))

    sell = compute_sell_from_cost(cost_total_ht, mg_pct, basis=margin_basis)
    ttc_res = ht_to_ttc(sell["sell_ht"], tva_rate=tv_rate)

    return {
        "subtotal_cost_ht": subtotal_ht,
        "logistics_ht": log_ht,
        "cost_total_ht": cost_total_ht,
        "margin_pct": mg_pct,
        "margin_basis": sell["basis"],
        "markup_pct": sell["markup_pct"],
        "margin_on_price_pct": sell["margin_on_price_pct"],
        "gross_margin_mad": sell["margin_mad"],
        "sell_ht": sell["sell_ht"],
        "tva_rate": ttc_res["tva_rate"],
        "tva_mad": ttc_res["tva_mad"],
        "sell_ttc": ttc_res["ttc"],
    }


def build_pricing_impact_summary(
    *,
    line_changes: Optional[Sequence[Dict[str, Any]]] = None,
    margin_before: Any = None,
    margin_after: Any = None,
    total_ht_after: Any = None,
    lang: str = "fr",
) -> str:
    """Build exact deterministic spoken summary with Decimal impact.

    Example:
        "ligne 3 passe de 900 à 1 250 DH HT, la marge passe de 22 à 17 %, total 48 300 DH HT."
    """
    parts: List[str] = []
    for ch in line_changes or []:
        lno = ch.get("line_no")
        before = ch.get("before")
        after = ch.get("after")
        if before is not None:
            parts.append(f"ligne {lno} passe de {_fmt_fr(_d(before))} à {_fmt_fr(_d(after))} DH HT")
        else:
            parts.append(f"ligne {lno} à {_fmt_fr(_d(after))} DH HT")

    if margin_before is not None and margin_after is not None:
        mb = _fmt_fr(_d(margin_before))
        ma = _fmt_fr(_d(margin_after))
        if mb != ma:
            parts.append(f"la marge passe de {mb} à {ma} %")

    if total_ht_after is not None:
        parts.append(f"total {_fmt_fr(_d(total_ht_after))} DH HT")

    if not parts:
        return "Je propose de mettre à jour le chiffrage."
    return ", ".join(parts) + "."


def build_supplier_price_proposal(
    *,
    portal_id: int,
    line_no: int,
    supplier: str,
    unit_price_ht: Any,
    validity: Optional[str] = None,
    source: str = "voice",
    current_unit_cost: Any = None,
    current_items: Sequence[Dict[str, Any]] = (),
    margin_pct: Any = 25,
    logistics_ht: Any = 0,
    tva_rate: Any = 20,
) -> Dict[str, Any]:
    """Parse dictated/quoted supplier unit price into a normalized Tier 2 proposal payload."""
    pu_dec = parse_spoken_amount(unit_price_ht)
    if pu_dec <= 0:
        raise ValueError("Le prix unitaire HT doit être strictement supérieur à 0.")

    # Compute exact Decimal before/after totals
    before_totals = compute_quote_totals(
        current_items, margin_pct=margin_pct, logistics_ht=logistics_ht, tva_rate=tva_rate
    )
    after_items = [dict(it) for it in current_items]
    matched = False
    before_pu = current_unit_cost
    for it in after_items:
        ln = int(it.get("line_no") or it.get("num") or 0)
        if ln == int(line_no):
            if before_pu is None:
                before_pu = it.get("unit_cost_ht") if it.get("unit_cost_ht") is not None else it.get("unit_price_ht")
            it["unit_cost_ht"] = float(pu_dec)
            it["supplier"] = supplier
            it["source"] = source
            matched = True
            break
    if not matched:
        after_items.append({"line_no": int(line_no), "quantity": 1, "unit_cost_ht": float(pu_dec), "supplier": supplier, "source": source})

    after_totals = compute_quote_totals(
        after_items, margin_pct=margin_pct, logistics_ht=logistics_ht, tva_rate=tva_rate
    )
    summary = build_pricing_impact_summary(
        line_changes=[{"line_no": int(line_no), "before": before_pu, "after": pu_dec}],
        margin_before=before_totals["margin_pct"],
        margin_after=after_totals["margin_pct"],
        total_ht_after=after_totals["sell_ht"],
    )

    return {
        "portal_id": int(portal_id),
        "line_no": int(line_no),
        "supplier": str(supplier or "Fournisseur").strip(),
        "unit_price_ht": float(pu_dec),
        "unit_price_ht_decimal": str(pu_dec),
        "validity": validity,
        "source": source,
        "risk_tier": 2,
        "before_total_ht": float(before_totals["sell_ht"]),
        "after_total_ht": float(after_totals["sell_ht"]),
        "spoken_summary": summary,
        "payload": {
            "portal_id": int(portal_id),
            "line_costs_ht": {str(int(line_no)): float(pu_dec)},
            "supplier_meta": {
                str(int(line_no)): {
                    "supplier": str(supplier or "Fournisseur").strip(),
                    "validity": validity,
                    "source": source,
                }
            },
        },
        "diff": {
            "lines": {str(int(line_no)): {"before": float(_d(before_pu)) if before_pu is not None else None, "after": float(pu_dec)}},
            "margin_before_pct": float(before_totals["margin_pct"]),
            "margin_after_pct": float(after_totals["margin_pct"]),
            "total_ht_after": float(after_totals["sell_ht"]),
        },
    }


def _tokenize_label(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9\u0600-\u06ff]{3,}", (text or "").lower())}


def match_supplier_quote_lines(
    extracted_lines: Sequence[Dict[str, Any]],
    bordereau_lines: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Match OCR-extracted supplier quote lines to bordereau lines.

    Confident matches (`score >= 0.5`) go into `proposed_lines`.
    Low-confidence rows are flagged in `unmatched_to_confirm`.
    """
    proposed: List[Dict[str, Any]] = []
    unmatched: List[Dict[str, Any]] = []

    for ext in extracted_lines or []:
        desc = str(ext.get("designation") or ext.get("description") or "").strip()
        raw_price = ext.get("unit_price_ht") or ext.get("pu_ht") or ext.get("price")
        try:
            pu = parse_spoken_amount(raw_price)
        except ValueError:
            unmatched.append({"description": desc, "reason": "prix_invalide", "status": "à confirmer"})
            continue

        ext_toks = _tokenize_label(desc)
        best_score = 0.0
        best_line: Optional[Dict[str, Any]] = None
        for bl in bordereau_lines or []:
            bl_no = int(bl.get("line_no") or bl.get("num") or 0)
            if ext.get("line_no") is not None and int(ext["line_no"]) == bl_no:
                best_score = 1.0
                best_line = bl
                break
            bl_toks = _tokenize_label(str(bl.get("designation") or bl.get("label") or ""))
            if not ext_toks or not bl_toks:
                continue
            score = len(ext_toks & bl_toks) / max(1, min(len(ext_toks), len(bl_toks)))
            if score > best_score:
                best_score = score
                best_line = bl

        if best_line is not None and best_score >= 0.5:
            proposed.append({
                "line_no": int(best_line.get("line_no") or best_line.get("num") or 0),
                "designation": best_line.get("designation") or best_line.get("label"),
                "unit_price_ht": float(pu),
                "match_score": round(best_score, 2),
                "source": "supplier_quote_ocr",
            })
        else:
            unmatched.append({
                "description": desc,
                "unit_price_ht": float(pu),
                "best_score": round(best_score, 2),
                "status": "à confirmer",
            })

    return {
        "proposed_lines": proposed,
        "unmatched_to_confirm": unmatched,
        "estimated_credits": AGENT_CREDIT_COSTS["ingest_supplier_quote"],
        "risk_tier": 2,
    }


def price_whatif(
    items: Sequence[Dict[str, Any]],
    *,
    current_margin_pct: Any = 25,
    current_logistics_ht: Any = 0,
    current_tva_rate: Any = 20,
    new_margin_pct: Any = None,
    new_unit_costs: Optional[Dict[str, Any]] = None,
    new_logistics_ht: Any = None,
    price_corridor: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Read-only, free, exact-Decimal what-if simulator (never mutates stored data)."""
    current = compute_quote_totals(
        items,
        margin_pct=current_margin_pct,
        logistics_ht=current_logistics_ht,
        tva_rate=current_tva_rate,
    )

    sim_items = [dict(it) for it in items]
    if new_unit_costs:
        for it in sim_items:
            lno = str(int(it.get("line_no") or it.get("num") or 0))
            if lno in {str(k) for k in new_unit_costs}:
                raw_v = new_unit_costs.get(lno, new_unit_costs.get(int(lno) if lno.isdigit() else lno))
                it["unit_cost_ht"] = float(parse_spoken_amount(raw_v))

    eff_margin = new_margin_pct if new_margin_pct is not None else current_margin_pct
    eff_log = new_logistics_ht if new_logistics_ht is not None else current_logistics_ht
    simulated = compute_quote_totals(
        sim_items,
        margin_pct=eff_margin,
        logistics_ht=eff_log,
        tva_rate=current_tva_rate,
    )

    delta_ht = _q(simulated["sell_ht"] - current["sell_ht"])
    delta_ttc = _q(simulated["sell_ttc"] - current["sell_ttc"])
    delta_margin_mad = _q(simulated["gross_margin_mad"] - current["gross_margin_mad"])
    delta_margin_pct = _q(simulated["margin_pct"] - current["margin_pct"])

    scenarios: Optional[Dict[str, Any]] = None
    corridor_note = ""
    if price_corridor and price_corridor.get("sample_size"):
        n = int(price_corridor["sample_size"])
        tax_basis = str(price_corridor.get("tax_basis") or "TTC")
        scenarios = {
            "aggressive": price_corridor.get("p25_mad"),
            "balanced": price_corridor.get("median_mad"),
            "safe": price_corridor.get("p75_mad"),
            "sample_size": n,
            "tax_basis": tax_basis,
            "similarity_level": price_corridor.get("confidence") or "Inconnue",
        }
        corridor_note = f" Repère indicatif {tax_basis} sur n={n} marchés ({scenarios['similarity_level']})."

    sign = "+" if delta_ht >= 0 else ""
    spoken = (
        f"Avec cette simulation, le total passe à {_fmt_fr(simulated['sell_ht'])} DH HT "
        f"({_fmt_fr(simulated['sell_ttc'])} DH TTC), soit {sign}{_fmt_fr(delta_ht)} DH HT. "
        f"La marge nette brute est de {_fmt_fr(simulated['gross_margin_mad'])} DH HT ({_fmt_fr(simulated['margin_pct'])} %).{corridor_note}"
    )

    return {
        "read_only": True,
        "credits_charged": 0,
        "current": {k: float(v) if isinstance(v, Decimal) else v for k, v in current.items()},
        "simulated": {k: float(v) if isinstance(v, Decimal) else v for k, v in simulated.items()},
        "delta": {
            "sell_ht": float(delta_ht),
            "sell_ttc": float(delta_ttc),
            "gross_margin_mad": float(delta_margin_mad),
            "margin_pct": float(delta_margin_pct),
        },
        "scenarios": scenarios,
        "spoken_summary": spoken,
    }


def check_art91_ceiling(
    *,
    portal_id: int,
    offer_total_ttc: Any,
    consumed_ttc: Any,
    ceiling_ttc: Any = ART91_DEFAULT_CEILING_TTC,
) -> Dict[str, Any]:
    """Compare offer TTC total against the Art. 91 annual ceiling (free, deterministic)."""
    offer = _q(_d(offer_total_ttc, "0"))
    consumed = _q(_d(consumed_ttc, "0"))
    ceiling = _q(_d(ceiling_ttc, "500000"))

    projected = _q(consumed + offer)
    remaining = _q(ceiling - projected)
    exceeded = remaining < Decimal("0")

    if exceeded:
        diff_abs = _q(abs(remaining))
        spoken = f"Attention : tu dépasses le plafond Article 91 de {_fmt_fr(diff_abs)} DH TTC."
    else:
        spoken = f"Après ce marché, il reste {_fmt_fr(remaining)} DH TTC sur le plafond Article 91."

    return {
        "portal_id": int(portal_id),
        "credits_charged": 0,
        "ceiling_ttc": float(ceiling),
        "consumed_ttc": float(consumed),
        "offer_total_ttc": float(offer),
        "projected_ttc": float(projected),
        "remaining_ttc": float(remaining),
        "exceeded": exceeded,
        "spoken_summary": spoken,
    }


def create_supplier_rfq_draft(
    *,
    portal_id: int,
    tender: Any = None,
    lines: Optional[Sequence[Dict[str, Any]]] = None,
    supplier_name: Optional[str] = None,
    company: Optional[Dict[str, Any]] = None,
    mailer_available: bool = False,
) -> Dict[str, Any]:
    """Generate `rfq_docx` draft bytes via `doc_generator`. Export only when no mailer exists."""
    from src.engine import doc_generator as dg

    class _StubTender:
        reference = f"REF-{portal_id}"
        title = "Marché public"
        buyer_name = "Acheteur public"
        source_type = "bdc"

    eff_tender = tender if tender is not None else _StubTender()
    if not hasattr(eff_tender, "portal_id"):
        setattr(eff_tender, "portal_id", int(portal_id))

    eff_prep = {
        "sourcing_items": list(lines or []),
        "notes": f"Fournisseur : {supplier_name}" if supplier_name else "",
    }
    raw_bytes = dg.generate_rfq_fournisseur_docx(eff_tender, eff_prep, dict(company or {}))
    file_name = f"rfq_fournisseur_{int(portal_id)}.docx"

    if not mailer_available:
        spoken = "Brouillon RFQ généré en export uniquement. Aucun serveur mail n'est configuré pour l'envoi."
        send_status = "export_only_no_mailer"
    else:
        spoken = "Brouillon RFQ prêt. Pour envoyer par e-mail, vérifiez les destinataires et dites « confirme l'envoi »."
        send_status = "awaiting_tier3_confirmation"

    return {
        "ok": True,
        "status": "draft_generated",
        "portal_id": int(portal_id),
        "file_name": file_name,
        "bytes_size": len(raw_bytes),
        "sent": False,
        "mailer_available": mailer_available,
        "send_status": send_status,
        "risk_tier": 3 if mailer_available else 1,
        "spoken_summary": spoken,
    }
