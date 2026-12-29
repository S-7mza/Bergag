"""Deterministic 4-Layer Pricing Limits Engine (Mostachar v3.x).

Strictly separates roles:
  - OCR / LLM (Stage 1 `pricing_limits_evidence`): extracts verbatim clauses, rulebook,
    BPDE lines, missing qty flags, and payment/warranty/penalty terms — ZERO mental math.
  - Python (this module): merges explicit LLM evidence -> deterministic DCE regexes ->
    DB metadata -> explicitly labeled defaults, and computes exact MAD HT/TTC bounds:
      1. Legal / Regulatory limits (Decree 2-22-431 Art. 44 vs. SDL internal rule vs. BDC 500k cap)
      2. Economic break-even floor (from grounded_cost / quotes, marked unreliable when divergent)
      3. Market / Award-mode zone (cleaned comparable P25–P75 + mieux/moins-disante)
      4. Final 3 actionable limits: HARD_FLOOR, TARGET_ZONE, HARD_CEILING + bar markers.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


_BDC_ART91_CAP_TTC = 500_000.0

_UNIT_TOKEN = (
    r"Interventions?|Unit[ée]s?|J/H|H/J|JH|Forfaits?|Lots?|Mois|An(?:n[ée]e)?s?|"
    r"Jours?|Heures?|Kg|Tonnes?|Litres?|Bo[îi]tes?|Paquets?|Ramettes?|Cartouches?|"
    r"Flacons?|Sacs?|Tubes?|Rouleaux?|Postes?|Kits?|Licences?|Copies?|Pages?|"
    r"Repas|Personnes?|S[ée]ances?|Trimestres?|Semestres?|Sites?|Points?|"
    r"Hectares?|Ha|Km|Ens(?:emble)?|ML|M[23²³]?|U|F|L|H"
)
_UNIT_QTY_RE = re.compile(rf"\b({_UNIT_TOKEN})\s+(\d+(?:[.,]\d+)?)\b", re.IGNORECASE)
_TRAILING_UNIT_QTY_RE = re.compile(rf"(?:^|\s)({_UNIT_TOKEN})\s+(\d+(?:[.,]\d+)?)\s*$", re.IGNORECASE)
_BPDE_HEADER_RE = re.compile(
    r"(?:BORDEREAU\s+DES\s+PRIX(?:\s*[-–]\s*D[ÉE]TAIL\s+ESTIMATIF)?(?:\s+N[°oº]?\s*(\d{1,2}))?|"
    r"AVIS\s+D['’]ACHAT\s+SUR\s+BONS?\s+DE\s+COMMANDE(?:\s+N[°oº]?\s*(\d{1,2}))?|"
    r"CONSISTANCE\s+DE\s+LA\s+PRESTATION)",
    re.IGNORECASE,
)
_BPDE_STOP_RE = re.compile(
    r"\(\s*Signature\s+et\s+cachet|SIGNATURES?\s*&\s*CACHETS?|ARR[ÊE]T[ÉE]\s+LE\s+PR[ÉE]SENT|^CHAPITRE\s+\d",
    re.IGNORECASE | re.MULTILINE,
)
_BPDE_ITEM_LEAD_RE = re.compile(
    r"(?:^|\n)(?=(?:Entretien\s+syst[ée]matique|[ÉE]talonnage|R[ée]paration\s+et\s+D[ée]pannage|"
    r"Fourniture\s+de|Prestation\s+de|Maintenance|Installation|Acquisition|Livraison)\b)",
    re.IGNORECASE,
)


def is_synthetic_ao_placeholder_line_items(
    line_items: Optional[List[Any]],
    source_type: str = "ao",
    title: str = "",
) -> bool:
    """Detect synthetic AO lot/title placeholder LineItems created by `ao/service.py` (never real BPDE rows)."""
    if (source_type or "").strip().lower() != "ao":
        return False
    items = list(line_items or [])
    if not items:
        return True
    if len(items) == 1:
        it = items[0]
        u = str((it.get("unit") if isinstance(it, dict) else getattr(it, "unit", "")) or "").strip().lower()
        q = _to_float(it.get("quantity") if isinstance(it, dict) else getattr(it, "quantity", None))
        des = str((it.get("designation") if isinstance(it, dict) else getattr(it, "designation", "")) or "").strip().lower()
        t_low = str(title or "").strip().lower()
        if u in ("f", "lot", "lots", "") and (q is None or q <= 1.0):
            if not t_low or des == t_low or des.startswith("lot ") or des == "marché global" or des[:40] in t_low:
                return True
    if all(
        str((it.get("unit") if isinstance(it, dict) else getattr(it, "unit", "")) or "").strip().lower() in ("lot", "lots")
        and (_to_float(it.get("quantity") if isinstance(it, dict) else getattr(it, "quantity", None)) or 1.0) <= 1.0
        for it in items
    ):
        return True
    return False


def _clean_ocr_line(line: str) -> str:
    s = re.sub(r"[\u200e\u200f\u202a-\u202e\u0600-\u06ff]+", " ", line or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def sync_commercial_analysis_from_bpde(
    commercial_analysis: Optional[Dict[str, Any]],
    pricing_limits: Dict[str, Any],
) -> Dict[str, Any]:
    """Deterministically sync top-level KPI cards (`recommended_price`, `cost_scenarios`, `line_costs`, `payment_days`, `expected_value`)
    from a complete `pricing_limits.bpde_cost_rollup` so the entire page shows ONE single source of truth.
    """
    ca = dict(commercial_analysis or {})
    rollup = pricing_limits.get("bpde_cost_rollup") if isinstance(pricing_limits, dict) else None
    if not isinstance(rollup, dict) or not rollup.get("complete"):
        ca["bpde_cost_rollup"] = rollup
        return ca

    from src.engine.pricing_math import compute_sell_from_cost, ht_to_ttc, normalize_margin_basis, q2, to_dec

    purchase_d = q2(to_dec(rollup.get("purchase_total_ht") or 0))
    overhead_d = q2(to_dec(rollup.get("financing_overhead_ht") or 0))
    full_cost_d = q2(to_dec(rollup.get("break_even_ht") or (purchase_d + overhead_d)))
    tva_d = max(to_dec("0"), to_dec(pricing_limits.get("tva_rate") or 20))
    purchase_ht = float(purchase_d)
    overhead_ht = float(overhead_d)
    full_cost_ht = float(full_cost_d)
    if purchase_ht <= 0 or full_cost_ht <= 0:
        ca["bpde_cost_rollup"] = rollup
        return ca

    prev_rec = ca.get("recommended_price") if isinstance(ca.get("recommended_price"), dict) else {}
    margin_pct = _to_float(prev_rec.get("margin_pct"))
    if margin_pct is None or not (0.0 <= margin_pct < 80.0):
        margin_pct = _to_float(ca.get("target_margin_pct")) or 25.0
    raw_basis = prev_rec.get("margin_basis") or ca.get("margin_basis") or "margin"
    eff_basis = normalize_margin_basis(str(raw_basis))
    sell_res = compute_sell_from_cost(full_cost_d, to_dec(margin_pct), basis=eff_basis)
    ttc_res = ht_to_ttc(sell_res["sell_ht"], tva_rate=tva_d)
    selling_ht = float(sell_res["sell_ht"])
    selling_ttc = float(ttc_res["ttc"])
    margin_amt = float(sell_res["margin_mad"])

    rec = {
        **prev_rec,
        "margin_pct": round(margin_pct, 1),
        "margin_basis": eff_basis,
        "markup_pct": float(sell_res["markup_pct"]),
        "gross_margin_pct": float(sell_res["margin_on_price_pct"]),
        "purchase_cost_ht": purchase_ht,
        "external_charges_ht": overhead_ht,
        "full_cost_ht": full_cost_ht,
        "margin_amount": margin_amt,
        "selling_price_ht": selling_ht,
        "selling_price_ttc": selling_ttc,
        "basis": "VERIFIED_BPDE_QUOTES" if rollup.get("all_user_quoted") else "AI_BPDE_ESTIMATE",
    }
    ca["recommended_price"] = rec
    ca["bpde_cost_rollup"] = rollup

    # Rebuild all 3 pricing_scenarios (Agressif 10%, Équilibré cible, Confort 35%) on the SAME full_cost_ht
    def _build_scenario(name: str, m_pct: float, cost_ht: float) -> Dict[str, Any]:
        c_d = q2(to_dec(cost_ht))
        sr = compute_sell_from_cost(c_d, to_dec(m_pct), basis=eff_basis)
        tr = ht_to_ttc(sr["sell_ht"], tva_rate=tva_d)
        p_d = q2(c_d - overhead_d) if c_d > overhead_d else purchase_d
        return {
            "name": name,
            "margin_pct": round(m_pct, 1),
            "target_margin_pct": round(m_pct, 1),
            "margin_basis": eff_basis,
            "markup_pct": float(sr["markup_pct"]),
            "gross_margin_pct": float(sr["margin_on_price_pct"]),
            "purchase_cost_ht": float(p_d),
            "external_charges_ht": overhead_ht,
            "full_cost_ht": float(c_d),
            "margin_amount": float(sr["margin_mad"]),
            "selling_price_ht": float(sr["sell_ht"]),
            "selling_price_ttc": float(tr["ttc"]),
            "basis": "VERIFIED_BPDE_QUOTES" if rollup.get("all_user_quoted") else "AI_BPDE_ESTIMATE",
        }

    ca["pricing_scenarios"] = [
        _build_scenario("Agressif (Plancher)", 10.0, full_cost_ht),
        _build_scenario("Équilibré (Cible)", margin_pct, full_cost_ht),
        _build_scenario("Confort", 35.0, full_cost_ht),
    ]

    # Compute min / likely / max direct purchase totals from bpde_lines (if min/max present)
    bpde_lines = [b for b in (pricing_limits.get("bpde_lines") or []) if isinstance(b, dict)]
    min_purchase = 0.0
    max_purchase = 0.0
    has_bounds = False
    for b in bpde_lines:
        q = float(_to_float(b.get("qty")) or 0.0)
        pu_l = float(_to_float(b.get("pu_ht")) or 0.0)
        pu_min = _to_float(b.get("pu_ht_min"))
        pu_max = _to_float(b.get("pu_ht_max"))
        if pu_min is not None or pu_max is not None:
            has_bounds = True
        min_purchase += q * (pu_min if pu_min is not None else pu_l)
        max_purchase += q * (pu_max if pu_max is not None else pu_l)
    if not has_bounds:
        min_purchase = purchase_ht
        max_purchase = purchase_ht
    min_full_ht = round(min_purchase + overhead_ht, 2)
    max_full_ht = round(max_purchase + overhead_ht, 2)

    ca["cost_scenarios"] = {
        "minimum": _build_scenario("Minimum", margin_pct, min_full_ht),
        "likely": dict(rec),
        "maximum": _build_scenario("Maximum", margin_pct, max_full_ht),
    }

    # Recompute EV using existing win_probability & prep effort estimate
    win_p = _to_float(ca.get("win_probability"))
    if win_p is not None and 0.0 <= win_p <= 1.0:
        prev_ev = _to_float(ca.get("expected_value"))
        prev_m = _to_float(prev_rec.get("margin_amount"))
        prep_cost = max(0.0, (prev_m * win_p) - prev_ev) if (prev_ev is not None and prev_m is not None) else 375.0
        ca["expected_value"] = round((margin_amt * win_p) - prep_cost, 2)

    pay_days = pricing_limits.get("payment_days")
    if pay_days is not None:
        ca["payment_days"] = int(pay_days)
        wc = dict(ca.get("working_capital") or {})
        wc["buyer_payment_days"] = int(pay_days)
        wc["net_financing_days"] = int(pay_days) - int(wc.get("supplier_payment_days") or 0)
        wc["cash_before_delivery_ht"] = round(full_cost_ht, 2)
        ca["working_capital"] = wc

    # Replace stale 1-line summary in line_costs with all real priced BPDE rows (+ min/max/exposure)
    if bpde_lines:
        ca["line_costs"] = [
            {
                "line_id": idx,
                "ref": b.get("ref"),
                "description": b.get("designation") or "",
                "pack_unit": _clean_bpde_unit(b.get("unit"), b.get("designation")),
                "quantity": b.get("qty"),
                "pu_ht_min": b.get("pu_ht_min"),
                "pu_ht_likely": b.get("pu_ht"),
                "pu_ht_max": b.get("pu_ht_max"),
                "total_likely_ht": b.get("line_total_ht"),
                "source": b.get("pu_source") or b.get("verified_source") or "ai_estimate",
                "needs_quote": str(b.get("pu_source") or "") != "manual_quote",
                "cost_exposure_mad": (
                    round(float(_to_float(b.get("qty")) or 0.0) * (float(_to_float(b.get("pu_ht_max")) or 0.0) - float(_to_float(b.get("pu_ht_min")) or 0.0)), 2)
                    if (_to_float(b.get("pu_ht_min")) is not None and _to_float(b.get("pu_ht_max")) is not None and _to_float(b.get("qty")) is not None)
                    else None
                ),
            }
            for idx, b in enumerate(bpde_lines, start=1)
        ]

    # Single BFR source: prefer Payment Calendar financing_cost_ht over flat approximation
    pcal_bfr = _to_float((((pricing_limits.get("payment_calendar") or {}).get("base") or {}).get("financing_cost_ht")))
    bfr_amt = pcal_bfr if (pcal_bfr is not None and pcal_bfr > 0) else (rollup.get("bfr_financing_ht") or 0.0)
    ext_charges: List[Dict[str, Any]] = []
    log_amt = _to_float(rollup.get("logistics_ht")) or 0.0
    if log_amt > 0:
        ext_charges.append({"category": "logistics", "label": "Logistique / livraison site", "amount_ht": round(float(log_amt), 2), "status": "COMPUTED"})
    ext_charges.extend([
        {"category": "finance", "label": "BFR financement (calendrier paiement)", "amount_ht": round(float(bfr_amt), 2), "status": "COMPUTED"},
        {"category": "finance", "label": "Frais cautions (provisoire & définitive)", "amount_ht": round(float(rollup.get("caution_fee_ht") or 0.0), 2), "status": "COMPUTED"},
        {"category": "sav", "label": f"Réserve garantie ({pricing_limits.get('warranty_months') or 12} mois)", "amount_ht": round(float(rollup.get("warranty_reserve_ht") or 0.0), 2), "status": "COMPUTED"},
    ])
    ca["external_charges"] = ext_charges
    return ca


def _clean_bpde_unit(unit: Any, designation: Any) -> str:
    u = str(unit or "").strip()
    if u:
        return u
    des = str(designation or "")
    if re.search(r"entretien|[ée]talonnage|r[ée]paration|d[ée]pannage|intervention|visite", des, re.IGNORECASE):
        return "Intervention"
    return "U"


def sync_grounded_cost_from_bpde(
    grounded_cost: Optional[Dict[str, Any]],
    pricing_limits: Dict[str, Any],
) -> Dict[str, Any]:
    """Rebuild `grounded_cost` from verified BPDE lines so « Sources des prix » and Cost Simulator stay 100% synced."""
    gc = dict(grounded_cost or {})
    rollup = pricing_limits.get("bpde_cost_rollup") if isinstance(pricing_limits, dict) else None
    bpde_lines = [b for b in (pricing_limits.get("bpde_lines") or []) if isinstance(b, dict)]
    if not isinstance(rollup, dict) or not rollup.get("complete") or not bpde_lines:
        return gc

    tva_rate = float(pricing_limits.get("tva_rate") or 20.0)
    purchase_ht = float(rollup.get("purchase_total_ht") or 0.0)
    overhead_ht = float(rollup.get("financing_overhead_ht") or 0.0)
    bfr_ht = float(rollup.get("bfr_financing_ht") or 0.0)
    caution_ht = float(rollup.get("caution_fee_ht") or 0.0)
    warr_ht = float(rollup.get("warranty_reserve_ht") or 0.0)

    # Preserve any previously attached PDF-grounded line details (WBS tasks, cited requirements, missing gaps)
    prev_by_ref: Dict[str, Dict[str, Any]] = {}
    for _pln in (gc.get("lines") or []):
        if isinstance(_pln, dict) and _pln.get("ref"):
            _pk = re.sub(r"[^A-Z0-9]", "", str(_pln["ref"]).upper())
            if _pk:
                prev_by_ref[_pk] = _pln

    new_lines: List[Dict[str, Any]] = []
    d_low = d_base = d_high = 0.0
    for idx, b in enumerate(bpde_lines, start=1):
        q = float(_to_float(b.get("qty")) or 0.0)
        pu_l = float(_to_float(b.get("pu_ht")) or 0.0)
        pu_min = _to_float(b.get("pu_ht_min"))
        pu_max = _to_float(b.get("pu_ht_max"))
        l_base = round(q * pu_l, 2)
        l_low = round(q * (pu_min if pu_min is not None else pu_l), 2)
        l_high = round(q * (pu_max if pu_max is not None else pu_l), 2)
        d_low += l_low
        d_base += l_base
        d_high += l_high
        pu_src = str(b.get("pu_source") or "ai_estimate").lower()
        is_quoted = pu_src == "manual_quote"
        _prev_ln = prev_by_ref.get(re.sub(r"[^A-Z0-9]", "", str(b.get("ref") or "").upper()), {})
        _kept_wbs = list(_prev_ln.get("wbs_tasks") or [])
        _tier_map = {
            "manual_quote": ("VERIFIED_BPDE_QUOTE", "SUPPLIER_QUOTE", "HIGH", 95, "Devis vérifié"),
            "tenant_catalog_quote": ("TENANT_CATALOG_QUOTE", "TENANT_CATALOG_QUOTE", "HIGH", 85, "Catalogue devis interne"),
            "web_wholesale_grounded": ("WEB_WHOLESALE", "GROUNDED_WEB", "MEDIUM", 76, "Prix web gros/import vérifié"),
            "pdf_wbs_3d": ("EFFORT_WBS", "EFFORT_WBS", "MEDIUM", 74, "WBS PDF 3D (CPS)"),
            "web_snippet_fallback": ("WEB_SNIPPET", "WEB_SNIPPET", "LOW", 48, "Référence web indicative"),
        }
        _arch, _ev_tier, _conf_lvl, _conf_sc, _conf_lbl = _tier_map.get(
            pu_src,
            ("EFFORT_WBS" if _kept_wbs else "AI_BPDE_ESTIMATE", "AI_BPDE_ESTIMATE", "LOW", 32, "Estimation IA — Devis requis"),
        )
        _entry: Dict[str, Any] = {
            "item_order": idx,
            "ref": b.get("ref"),
            "designation": str(b.get("designation") or ""),
            "quantity": q,
            "unit": _clean_bpde_unit(b.get("unit"), b.get("designation")),
            "archetype": _arch,
            "evidence_tier": _ev_tier,
            "pu_source": pu_src,
            "low_cost_ht": l_low,
            "base_cost_ht": l_base,
            "high_cost_ht": l_high,
            "formula_note": f"{q:g} × {pu_l:,.0f} DH HT ({_conf_lbl.lower()})".replace(",", " "),
            "price_confidence_level": _conf_lvl,
            "price_confidence_score": _conf_sc,
            "price_confidence_label_fr": _conf_lbl,
            "wbs_tasks": _kept_wbs,
            "web_sources": list(_prev_ln.get("web_sources") or []),
        }
        for _pf in (
            "pdf_scope_summary",
            "pdf_requirements",
            "pdf_hidden_cost_flags",
            "pdf_missing_from_pdf",
            "pdf_confidence",
            "pdf_source_files",
            "pdf_pu_ht_base",
            "pdf_unit_estimate_ht",
            "pdf_total_jh_base",
        ):
            if _prev_ln.get(_pf) is not None:
                _entry[_pf] = _prev_ln[_pf]
        new_lines.append(_entry)

    from src.engine.pricing_math import compute_sell_from_cost, ht_to_ttc, q2, to_dec

    tot_low = float(q2(to_dec(d_low) + to_dec(overhead_ht)))
    tot_base = float(q2(to_dec(d_base) + to_dec(overhead_ht)))
    tot_high = float(q2(to_dec(d_high) + to_dec(overhead_ht)))
    tot_base_ttc = float(ht_to_ttc(tot_base, tva_rate=max(0.0, tva_rate))["ttc"])
    est_ttc = _to_float(pricing_limits.get("estimation_mad_ttc"))

    # Triangulate PROJECTED SELLING PRICE TTC (cost + target margin + TVA) against EMO TTC (selling price!),
    # never raw 0%-margin cost against buyer EMO. Also flag unprofitable bids where cost alone exceeds ceiling.
    eff_m_pct = _to_float(pricing_limits.get("target_margin_pct")) or 25.0
    proj_sell_ht = compute_sell_from_cost(tot_base, eff_m_pct, basis="margin")["sell_ht"]
    proj_sell_ttc = float(ht_to_ttc(proj_sell_ht, tva_rate=max(0.0, tva_rate))["ttc"])
    low_lim_pct = _to_float(pricing_limits.get("abnormally_low_pct"))
    low_thresh = low_lim_pct if low_lim_pct is not None else -25.0
    hi_lim_pct = _to_float(pricing_limits.get("excessive_high_pct"))
    hi_thresh = hi_lim_pct if hi_lim_pct is not None else 20.0

    div_pct = None
    tri_status = "NO_CORRIDOR"
    tri_note = None
    if est_ttc and est_ttc > 0:
        div_pct = round(((proj_sell_ttc - est_ttc) / est_ttc) * 100.0, 1)
        if tot_base_ttc > est_ttc * (1.0 + hi_thresh / 100.0):
            tri_status = "DIVERGENT_HIGH"
            tri_note = (
                f"Coût de revient BPDE seul ({int(round(tot_base_ttc)):,} DH TTC) supérieur au plafond Art. 44 "
                f"(+{hi_thresh:.0f}% vs estimation MO {int(round(est_ttc)):,} DH TTC) — marché déficitaire même à 0% de marge."
            ).replace(",", " ")
        elif div_pct < low_thresh:
            tri_status = "DIVERGENT_LOW"
            tri_note = (
                f"Prix de vente projeté BPDE ({int(round(proj_sell_ttc)):,} DH TTC à {eff_m_pct:.0f}% marge) inférieur de "
                f"{abs(div_pct):.1f}% à l'estimation MO ({int(round(est_ttc)):,} DH TTC) — vérifiez sous-traitance / postes omis."
            ).replace(",", " ")
        elif div_pct > hi_thresh:
            tri_status = "DIVERGENT_HIGH"
            tri_note = (
                f"Prix de vente projeté BPDE ({int(round(proj_sell_ttc)):,} DH TTC à {eff_m_pct:.0f}% marge) supérieur de "
                f"{div_pct:.1f}% à l'estimation MO ({int(round(est_ttc)):,} DH TTC, plafond +{hi_thresh:.0f}%)."
            ).replace(",", " ")
        else:
            tri_status = "ALIGNED"
            tri_note = (
                f"Prix de vente projeté BPDE ({int(round(proj_sell_ttc)):,} DH TTC, coût de revient {int(round(tot_base_ttc)):,} DH TTC) "
                f"cohérent avec l'estimation MO ({int(round(est_ttc)):,} DH TTC)."
            ).replace(",", " ")

    all_quoted = bool(rollup.get("all_user_quoted"))
    gc["lines"] = new_lines
    gc["direct_low_cost_ht"] = round(d_low, 2)
    gc["direct_base_cost_ht"] = round(d_base, 2)
    gc["direct_high_cost_ht"] = round(d_high, 2)
    gc["total_low_cost_ht"] = tot_low
    gc["total_base_cost_ht"] = tot_base
    gc["total_high_cost_ht"] = tot_high
    pay_days_lbl = pricing_limits.get("payment_days") or 90
    warr_m_lbl = pricing_limits.get("warranty_months") or 12
    gc["indirects"] = {
        **(gc.get("indirects") or {}),
        "bfr_ht": round(bfr_ht, 2),
        "bfr_financing_ht": round(bfr_ht, 2),
        "caution_fee_ht": round(caution_ht, 2),
        "caution_bank_fee_ht": round(caution_ht, 2),
        "warranty_ht": round(warr_ht, 2),
        "sav_warranty_reserve_ht": round(warr_ht, 2),
        "total_indirects_ht": round(overhead_ht, 2),
        "notes": [
            f"BFR financement (calendrier paiement, {pay_days_lbl} j) : {int(round(bfr_ht)):,} DH HT".replace(",", " "),
            f"Frais caution provisoire : {int(round(caution_ht)):,} DH HT".replace(",", " "),
            f"Réserve garantie / SAV ({warr_m_lbl} mois) : {int(round(warr_ht)):,} DH HT".replace(",", " "),
        ],
    }
    gc["triangulation_divergence_pct"] = div_pct
    gc["triangulation_status"] = tri_status
    gc["triangulation_note"] = tri_note
    gc["overall_evidence_tier"] = "SUPPLIER_QUOTES" if all_quoted else "AI_BPDE_ESTIMATE"
    gc["cost_reliability"] = "HIGH" if all_quoted else "MEDIUM_ESTIMATE"
    gc["price_confidence_score"] = 90 if all_quoted else 58
    gc["price_confidence_level"] = "HIGH" if all_quoted else "MEDIUM"
    gc["price_confidence_label_fr"] = (
        "Confiance élevée — devis fournisseurs vérifiés"
        if all_quoted
        else f"Estimation BPDE complète ({len(new_lines)} lignes) — devis requis pour confirmer"
    )
    gc["dominant_archetype"] = "VERIFIED_BPDE"
    return gc


def _extract_retenue_garantie_pct(dce_s: str) -> Optional[float]:
    """Extract retenue de garantie percentage from CPS/RC text (handles OCR line breaks)."""
    if not dce_s:
        return None
    if re.search(
        r"(?:pas\s+de|aucune|n['’]est\s+pas\s+(?:pr[ée]vue?|exig[ée]e?)\s+de)\s+retenue\s+de\s+garantie",
        dce_s,
        re.IGNORECASE,
    ):
        return 0.0
    m = re.search(
        r"retenue\s+de\s+garantie[^%\n.]{0,80}?(?:est\s+fix[ée]e?\s+[àa]|fix[ée]e?\s+[àa]|de|:)\s*(\d+(?:[.,]\d+)?)\s*%",
        dce_s,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        val = _to_float(m.group(1).replace(",", "."))
        if val is not None and 0.0 <= val <= 20.0:
            return round(val, 2)
    # Handle Moroccan Decree 2-22-431 cap wording: "cessera de croître lorsqu'elle atteindra sept pour cent (7 %)"
    m_cap = re.search(
        r"retenue\s+de\s+garantie.{0,260}?(?:cessera\s+de\s+cro[îi]tre|atteindra)\s+[^%\n.]{0,60}?\(?(\d+(?:[.,]\d+)?)\s*%\)?",
        dce_s,
        re.IGNORECASE | re.DOTALL,
    )
    if m_cap:
        val = _to_float(m_cap.group(1).replace(",", "."))
        if val is not None and 0.0 <= val <= 20.0:
            return round(val, 2)
    return None


_FOOTER_ROW_RE = re.compile(
    r"^\s*(?:total(?:\s+(?:g[ée]n[ée]ral|ht|h\.t\.?|ttc|t\.t\.c\.?|tva|partiel|lot))?|"
    r"sous[\s-]?total|tva(?:\s+\d{1,2}\s*%)?|montant\s+(?:total|ht|ttc)|"
    r"arr[êe]t[ée]\s+le\s+pr[ée]sent|signature|cachet)\b",
    re.IGNORECASE,
)


def _parse_num_cell(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.startswith("[FORMULA:"):
        return None
    s = re.sub(r"[\s\u00a0]+", "", s).replace(",", ".")
    if not re.match(r"^-?\d+(?:\.\d+)?$", s):
        return None
    try:
        v = float(s)
        return v if v == v else None
    except ValueError:
        return None


def _parse_tva_cell(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace("%", "").replace(",", ".").strip()
    v = _parse_num_cell(s)
    if v is None:
        return None
    if 0.0 < v < 1.0:
        v = round(v * 100.0, 2)
    return v if v in (0.0, 7.0, 10.0, 14.0, 20.0) else None


def _parse_pipe_tables_from_text(dce_s: str) -> List[List[List[str]]]:
    """Reconstruct 2D tables from `R{n}: col1 | col2 | ...` blocks emitted by AttachmentWorker (.xlsx/.xls/.docx)."""
    if not dce_s or " | " not in dce_s:
        return []
    tables: List[List[List[str]]] = []
    cur: List[List[str]] = []
    for raw_ln in dce_s.splitlines():
        m = re.match(r"^\s*R\d+\s*:\s*(.+)$", raw_ln)
        if m and "|" in m.group(1):
            cells = [c.strip() for c in m.group(1).split("|")]
            cur.append(cells)
        else:
            if len(cur) >= 2:
                tables.append(cur)
            cur = []
    if len(cur) >= 2:
        tables.append(cur)
    return tables


def extract_bpde_from_structured_tables(
    tables: Optional[List[List[List[str]]]] = None,
    *,
    dce_text: str = "",
) -> List[Dict[str, Any]]:
    """Deterministically extract BPDE rows from structured 2D tables (.xlsx/.xls/.docx/pdfplumber)
    or pipe-serialized `R{n}: ... | ...` tables in `dce_text`, preserving exact unit, qty, lot, and TVA.
    """
    all_tables: List[List[List[str]]] = []
    for t in (tables or []):
        if isinstance(t, list) and len(t) >= 2:
            all_tables.append([[str(c or "").strip() for c in row] for row in t if isinstance(row, list)])
    if not all_tables and dce_text:
        all_tables = _parse_pipe_tables_from_text(dce_text)
    if not all_tables:
        return []

    results: List[Dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for t_idx, grid in enumerate(all_tables, start=1):
        # Find header row within first 8 rows
        hdr_idx: Optional[int] = None
        col_ref: Optional[int] = None
        col_des: Optional[int] = None
        col_unit: Optional[int] = None
        col_qty: Optional[int] = None
        col_tva: Optional[int] = None
        col_lot: Optional[int] = None

        for r_i, row in enumerate(grid[:8]):
            norm_cells = [re.sub(r"\s+", " ", (c or "").strip().lower()) for c in row]
            c_ref = c_des = c_unit = c_qty = c_tva = c_lot = None
            for c_i, cell in enumerate(norm_cells):
                if not cell:
                    continue
                if c_des is None and re.search(r"d[ée]signation|prestation|libell[ée]|ouvrage|article|intitul[ée]", cell):
                    c_des = c_i
                elif c_qty is None and re.search(r"\bquantit[ée]s?\b|\bqt[ée]\b|\bqte\b", cell):
                    c_qty = c_i
                elif c_unit is None and re.search(r"\bunit[ée](?:\s+de\s+mesure)?\b|^u$", cell):
                    c_unit = c_i
                elif c_ref is None and re.search(r"^n[°oº]?(?:\s*(?:de\s+)?prix)?$|^prix$|^r[ée]f(?:[ée]rence)?$|^code$|^art\.?$", cell):
                    c_ref = c_i
                elif c_tva is None and re.search(r"\btva\b", cell):
                    c_tva = c_i
                elif c_lot is None and re.search(r"^lot(?:\s*n[°oº]?)?$", cell):
                    c_lot = c_i
            if c_des is not None and (c_qty is not None or c_unit is not None):
                hdr_idx = r_i
                col_ref, col_des, col_unit, col_qty, col_tva, col_lot = c_ref, c_des, c_unit, c_qty, c_tva, c_lot
                break

        if hdr_idx is None or col_des is None:
            continue

        row_seq = 0
        for row in grid[hdr_idx + 1 :]:
            des = row[col_des].strip() if col_des < len(row) else ""
            raw_ref = row[col_ref].strip() if (col_ref is not None and col_ref < len(row)) else ""
            # Skip empty, formula-only, or footer rows
            if not des or des.startswith("[FORMULA:"):
                continue
            if _FOOTER_ROW_RE.match(des) or (raw_ref and _FOOTER_ROW_RE.match(raw_ref)):
                continue
            # Skip section sub-headers that have neither ref nor qty nor unit
            raw_unit = row[col_unit].strip() if (col_unit is not None and col_unit < len(row)) else ""
            raw_qty = row[col_qty].strip() if (col_qty is not None and col_qty < len(row)) else ""
            if not raw_ref and not raw_unit and not raw_qty:
                continue
            row_seq += 1
            ref_clean = re.sub(r"\s+", "", raw_ref)
            if ref_clean and re.match(r"^\d+(?:\.\d+)*$", ref_clean):
                ref_val = f"P{ref_clean}"
            elif ref_clean:
                ref_val = ref_clean[:30]
            else:
                ref_val = f"T{t_idx}-P{row_seq}"
            qty_val = _parse_num_cell(raw_qty)
            if qty_val is not None and qty_val <= 0:
                qty_val = None
            tva_val = _parse_tva_cell(row[col_tva]) if (col_tva is not None and col_tva < len(row)) else None
            lot_val = row[col_lot].strip() if (col_lot is not None and col_lot < len(row) and row[col_lot].strip()) else None

            dedup_k = (ref_val.upper(), des[:60].lower())
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)

            entry: Dict[str, Any] = {
                "ref": ref_val,
                "designation": des[:300],
                "unit": raw_unit or None,
                "qty": qty_val,
                "qty_ocr_status": "verified_cell" if qty_val is not None else "missing_verify_pdf",
            }
            if tva_val is not None:
                entry["tva_rate"] = tva_val
            if lot_val is not None:
                entry["lot"] = lot_val
            results.append(entry)

    return results


def _strip_bpde_noise(text: str) -> List[str]:
    out: List[str] = []
    for raw in text.splitlines():
        ln = _clean_ocr_line(raw)
        if not ln:
            continue
        if re.search(r"prix\s+(?:unitaire|total)|total\s+ht|en\s+dh\s*\(?[ah]t\)?|\(?at\)?$", ln, re.IGNORECASE):
            # Keep if it's clearly a designation line rather than a header
            if len(ln) < 42 and not re.search(r"entretien|étalonnage|etalonnage|fourniture|réparation|reparation", ln, re.IGNORECASE):
                continue
        if re.match(r"^(?:d[ée]signation|n°\s*de|prix\b|unit[ée]\b|quantit[ée]\b|d[ée]tail\s+estimatif)", ln, re.IGNORECASE):
            continue
        if re.match(r"^[+=_\-|./\\0\s]{1,20}$", ln):
            continue
        out.append(ln)
    return out


def _extract_bpde_lines_deterministic(dce_s: str) -> List[Dict[str, Any]]:
    """Extract BPDE line items & OCR qty status from structured tables or scanned/digital DCE text.

    Precedence:
      1. Structured pipe-serialized tables (`R{n}: ... | ...` from `.xlsx`/`.xls`/`.docx`)
      2. Column-separated OCR tables (`Désignation` block + trailing `Unité Quantité` block)
      3. Row-ordered OCR tables (numbered rows with trailing `Unit Qty`)
    Never guesses missing or misaligned quantities — flags them `missing_verify_pdf` or `ambiguous`.
    """
    if not dce_s:
        return []
    structured = extract_bpde_from_structured_tables(dce_text=dce_s)
    if structured:
        return structured

    matches = list(_BPDE_HEADER_RE.finditer(dce_s))
    results: List[Dict[str, Any]] = []
    seen_sections: set[tuple[str, str]] = set()

    for idx, m in enumerate(matches):
        bpde_num = m.group(1) or (m.group(2) if m.lastindex and m.lastindex >= 2 else None)
        sec_prefix = f"BPDE{int(bpde_num):02d}" if bpde_num else "BPDE"
        start = m.end()
        next_hdr = matches[idx + 1].start() if (idx + 1 < len(matches)) else len(dce_s)
        chunk = dce_s[start : min(start + 40000, next_hdr)]
        m_stop = _BPDE_STOP_RE.search(chunk)
        if m_stop:
            chunk = chunk[: m_stop.start()]

        # Skip TOC entries (must contain real table column headers)
        if not re.search(r"d[ée]signation|unit[ée]|quantit[ée]|qt[ée]|prix\s+unitaire", chunk[:600], re.IGNORECASE):
            continue

        # De-duplicate repeated OCR copies of the same table body
        sig = (sec_prefix, re.sub(r"\s+", " ", chunk[:180]).lower())
        if sig in seen_sections:
            continue
        seen_sections.add(sig)

        # Case 1: Column-separated OCR (descriptions first, trailing "Unité Quantité" block)
        m_col = re.search(r"\bunit[ée]\s+quantit[ée]\b", chunk, re.IGNORECASE)
        desc_before = chunk[: m_col.start()] if m_col else ""
        m_des_hdr = re.search(r"d[ée]signation(?:\s+de\s+la\s+prestation|\s+des\s+ouvrages)?", desc_before, re.IGNORECASE) if m_col else None
        des_part = desc_before[m_des_hdr.end() :] if m_des_hdr else ""
        if m_col and m_des_hdr and len(des_part.strip()) >= 80:
            des_lines = _strip_bpde_noise(des_part)
            des_blob = "\n".join(des_lines)
            # First try splitting on numbered items (`1 ...`, `2 ...`, `1.1 ...`), then fall back to lead phrases
            num_split = [s.strip() for s in re.split(r"(?:^|\n)(?=\d{1,3}(?:\.\d+)*[\.\)\-]?\s+\S)", des_blob) if len(s.strip()) >= 6]
            if len(num_split) >= 2:
                raw_items = num_split
            else:
                raw_items = [s.strip() for s in _BPDE_ITEM_LEAD_RE.split(des_blob) if len(s.strip()) >= 8]
            qty_pairs = _UNIT_QTY_RE.findall(chunk[m_col.end() :])
            aligned_ok = len(qty_pairs) == len(raw_items) and len(raw_items) > 0
            for i, it_txt in enumerate(raw_items, start=1):
                clean_des = re.sub(r"^\d{1,3}(?:\.\d+)*[\.\)\-]?\s+", "", re.sub(r"\s+", " ", it_txt)).strip()
                if aligned_ok:
                    u_val = qty_pairs[i - 1][0].strip()
                    q_val = _to_float(qty_pairs[i - 1][1].replace(",", "."))
                    results.append({
                        "ref": f"{sec_prefix}-P{i}",
                        "designation": clean_des[:240],
                        "unit": u_val or None,
                        "qty": q_val,
                        "qty_ocr_status": "ok" if q_val is not None else "missing_verify_pdf",
                    })
                else:
                    results.append({
                        "ref": f"{sec_prefix}-P{i}",
                        "designation": clean_des[:240],
                        "unit": None,
                        "qty": None,
                        "qty_ocr_status": "ambiguous" if qty_pairs else "missing_verify_pdf",
                    })
            continue

        # Case 2: Row-ordered OCR (header line contains Désignation + Unité + Quantité)
        m_tbl = re.search(r"d[ée]signation[^\n]{0,80}(?:unit[ée]|quantit[ée]|qt[ée])", chunk[:900], re.IGNORECASE)
        body = chunk[m_tbl.end() :] if m_tbl else chunk
        cleaned_lines = _strip_bpde_noise(body)

        # Group lines into numbered rows (preserving wrapped header lines right before row number)
        row_items: List[tuple[str, int, List[str]]] = []
        pending_prefix: List[str] = []
        for ln in cleaned_lines:
            if _FOOTER_ROW_RE.match(ln):
                break
            # Skip standalone short OCR noise like bare "0", "0 01", "11", etc.
            if re.match(r"^(?:\d{1,2}(?:\s+\d{1,2})*|[+=_\-|.,/\\]+)$", ln):
                continue
            m_num = re.match(r"^(\d{1,3}(?:\.\d+)*)[\.\)\-]?\s+(.+)$", ln)
            expected_next = (row_items[-1][1] + 1) if row_items else 1
            if m_num:
                raw_ref_num = m_num.group(1)
                n_major = int(raw_ref_num.split(".")[0])
                is_sub = "." in raw_ref_num
                rest = m_num.group(2).strip()
                if is_sub or (not row_items and n_major in (1, 2)) or (row_items and expected_next <= n_major <= expected_next + 2):
                    if not is_sub and n_major == 2 and not row_items and pending_prefix:
                        row_items.append(("1", 1, pending_prefix))
                        pending_prefix = []
                        row_items.append((raw_ref_num, n_major, [rest]))
                    else:
                        row_items.append((raw_ref_num, n_major, pending_prefix + [rest]))
                        pending_prefix = []
                    continue
            # Detect start of a new wrapped row heading
            if row_items and re.match(
                r"^(?:Entretien\s+syst[ée]matique|[ÉE]talonnage\s+annuel|Fourniture\s+de|R[ée]paration\s+et\s+D[ée]pannage)",
                ln,
                re.IGNORECASE,
            ):
                if _TRAILING_UNIT_QTY_RE.search(" ".join(row_items[-1][2])) or _UNIT_QTY_RE.search(" ".join(row_items[-1][2])):
                    pending_prefix.append(ln)
                    continue
            if row_items:
                row_items[-1][2].append(ln)
            else:
                pending_prefix.append(ln)

        for raw_ref_num, _n_maj, parts in row_items:
            blob = re.sub(r"\s+", " ", " ".join(parts)).strip()
            # Prefer trailing column `Unit Qty` at end of row to prevent inline hijacking (e.g. "lot 1" mid-sentence!)
            m_tail = _TRAILING_UNIT_QTY_RE.search(blob)
            chosen_m = m_tail
            if chosen_m is None:
                uq_matches = [
                    um for um in _UNIT_QTY_RE.finditer(blob)
                    if um.group(1).lower() not in ("lot", "lots")
                ]
                if uq_matches:
                    chosen_m = uq_matches[-1]
            qty_val: Optional[float] = None
            unit_val: Optional[str] = None
            qty_status = "missing_verify_pdf"
            if chosen_m is not None:
                unit_val = chosen_m.group(1).strip()
                raw_q = chosen_m.group(2).replace(",", ".")
                qty_val = _to_float(raw_q)
                if qty_val is not None:
                    qty_status = "ok"
                    blob = (blob[: chosen_m.start()] + " " + blob[chosen_m.end() :]).strip()
                    blob = re.sub(r"\s+", " ", blob)
            if len(blob) >= 5:
                results.append({
                    "ref": f"{sec_prefix}-P{raw_ref_num}",
                    "designation": blob[:240],
                    "unit": unit_val,
                    "qty": qty_val,
                    "qty_ocr_status": qty_status,
                })

    return results[:200]


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _norm_pos(val: Optional[float], lo: float, hi: float) -> Optional[float]:
    if val is None or hi <= lo:
        return None
    return round(max(0.0, min(100.0, ((val - lo) / (hi - lo)) * 100.0)), 1)


def compute_bpde_cost_rollup(
    bpde_lines: List[Dict[str, Any]],
    *,
    tva_rate: float = 20.0,
    payment_days: Optional[float] = None,
    caution_provisoire_mad: Optional[float] = None,
    caution_definitive_pct: Optional[float] = None,
    warranty_months: Optional[float] = None,
    retenue_garantie_pct: Optional[float] = None,
    source_type: str = "ao",
    logistics_pct: Optional[float] = None,
    logistics_min_mad: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministically roll up per-line BPDE unit purchase costs (HT) + canonical indirects + mixed TVA (exact Decimal)."""
    from decimal import Decimal as _Dec
    from src.engine.pricing_math import (
        compute_canonical_indirects_ht as _canon_indirects,
        compute_per_line_tva as _per_line_tva,
        ht_to_ttc as _ht_to_ttc,
        q2 as _q2,
        to_dec as _to_dec,
    )

    grounded_sources = frozenset({
        "manual_quote",
        "tenant_catalog_quote",
        "web_wholesale_grounded",
        "pdf_wbs_3d",
    })

    total_lines = len(bpde_lines)
    priced_lines = 0
    user_quoted_lines = 0
    grounded_lines = 0
    missing_qty_lines = 0
    purchase_total_d = _Dec("0.00")
    grounded_spend_d = _Dec("0.00")
    ungrounded_entries: List[Dict[str, Any]] = []

    for bl in bpde_lines:
        q = _to_float(bl.get("qty"))
        pu = _to_float(bl.get("pu_ht"))
        if q is None or q <= 0:
            missing_qty_lines += 1
            bl["line_total_ht"] = None
            continue
        if pu is not None and pu >= 0:
            tot_d = _q2(_to_dec(q) * _to_dec(pu))
            bl["line_total_ht"] = float(tot_d)
            purchase_total_d += tot_d
            priced_lines += 1
            psrc = str(bl.get("pu_source") or "ai_estimate").lower()
            if psrc == "manual_quote":
                user_quoted_lines += 1
            if psrc in grounded_sources:
                grounded_lines += 1
                grounded_spend_d += tot_d
            else:
                ungrounded_entries.append({
                    "ref": str(bl.get("ref") or ""),
                    "designation": str(bl.get("designation") or "")[:120],
                    "line_total_ht": float(tot_d),
                    "pu_source": psrc,
                })
        else:
            bl["line_total_ht"] = None

    purchase_total_d = _q2(purchase_total_d)
    purchase_total_ht = float(purchase_total_d)
    complete = bool(total_lines > 0 and missing_qty_lines == 0 and priced_lines == total_lines and purchase_total_ht > 0)
    all_user_quoted = bool(complete and user_quoted_lines == total_lines)
    grounded_spend_ht = float(_q2(grounded_spend_d))
    grounded_spend_pct = round((float(grounded_spend_d) / purchase_total_ht) * 100.0, 1) if purchase_total_ht > 0 else 0.0
    for ue in ungrounded_entries:
        ue["share_pct"] = round((ue["line_total_ht"] / purchase_total_ht) * 100.0, 1) if purchase_total_ht > 0 else 0.0
    ungrounded_entries.sort(key=lambda x: x["line_total_ht"], reverse=True)

    eff_pay_days = int(round(float(payment_days))) if (payment_days is not None and payment_days > 0) else 90
    eff_warr_m = int(round(float(warranty_months))) if (warranty_months is not None and warranty_months > 0) else 12

    # Optional tenant logistics override
    log_override: Optional[_Dec] = None
    if purchase_total_d > _Dec("0.00") and (logistics_pct is not None or logistics_min_mad is not None):
        lp = _to_dec(logistics_pct if logistics_pct is not None else 0.02)
        if lp > _Dec("1"):
            lp = lp / _Dec("100")
        lmin = _to_dec(logistics_min_mad if logistics_min_mad is not None else 250.0)
        log_override = _q2(max(purchase_total_d * lp, lmin))

    ind = _canon_indirects(
        direct_base_cost_ht=purchase_total_d,
        source_type=source_type,
        payment_days=eff_pay_days,
        warranty_months=eff_warr_m,
        retenue_garantie_pct=retenue_garantie_pct if retenue_garantie_pct is not None else 0,
        caution_provisoire_mad=caution_provisoire_mad,
        caution_definitive_pct=caution_definitive_pct,
        requires_site_delivery=True,
        logistics_override_ht=log_override,
    )
    logistics_d = ind["logistics_ht"]
    bfr_d = ind["bfr_financing_ht"]
    caution_d = ind["guarantee_fees_ht"]
    warranty_d = ind["warranty_reserve_ht"]
    overhead_d = ind["total_indirects_ht"]
    break_even_d = _q2(purchase_total_d + overhead_d) if purchase_total_d > 0 else None

    # Mixed per-line TVA (0/7/10/14/20%) with fallback to flat tva_rate
    tva_summary = _per_line_tva(bpde_lines, default_tva_rate=max(0.0, tva_rate), amount_key="line_total_ht")
    eff_tva_d = tva_summary["effective_tva_rate"]
    if break_even_d is not None:
        if tva_summary["has_mixed_tva"]:
            ov_tva = _q2(overhead_d * _to_dec(max(0.0, tva_rate)) / _Dec("100"))
            break_even_ttc_d = _q2(tva_summary["total_ttc"] + overhead_d + ov_tva)
        else:
            break_even_ttc_d = _ht_to_ttc(break_even_d, tva_rate=max(0.0, tva_rate))["ttc"]
    else:
        break_even_ttc_d = None

    return {
        "total_lines": total_lines,
        "priced_lines": priced_lines,
        "unpriced_lines": max(0, total_lines - priced_lines),
        "user_quoted_lines": user_quoted_lines,
        "grounded_lines": grounded_lines,
        "grounded_spend_ht": grounded_spend_ht if priced_lines > 0 else 0.0,
        "grounded_spend_pct": grounded_spend_pct if priced_lines > 0 else 0.0,
        "ungrounded_top_lines": ungrounded_entries[:8],
        "missing_qty_lines": missing_qty_lines,
        "purchase_total_ht": purchase_total_ht if priced_lines > 0 else None,
        "logistics_ht": float(logistics_d) if priced_lines > 0 else None,
        "bfr_financing_ht": float(bfr_d) if priced_lines > 0 else None,
        "caution_fee_ht": float(caution_d) if priced_lines > 0 else None,
        "warranty_reserve_ht": float(warranty_d) if priced_lines > 0 else None,
        "financing_overhead_ht": float(overhead_d) if priced_lines > 0 else None,
        "effective_tva_rate": float(eff_tva_d),
        "has_mixed_tva": bool(tva_summary["has_mixed_tva"]),
        "break_even_ht": float(break_even_d) if break_even_d is not None else None,
        "break_even_ttc": float(break_even_ttc_d) if break_even_ttc_d is not None else None,
        "retenue_garantie_pct_ref": retenue_garantie_pct,
        "complete": complete,
        "all_user_quoted": all_user_quoted,
    }


def compute_pricing_limits(
    *,
    source_type: str = "ao",
    title: str = "",
    main_category: str = "",
    ao_detail: Optional[Any] = None,
    dce_text: str = "",
    llm_evidence: Optional[Dict[str, Any]] = None,
    bpde_overrides: Optional[List[Dict[str, Any]]] = None,
    structured_tables: Optional[List[List[List[str]]]] = None,
    grounded_cost: Optional[Dict[str, Any]] = None,
    similarity_data: Optional[Dict[str, Any]] = None,
    tva_rate: float = 20.0,
    is_closed_pending_award: bool = False,
    deadline_at: Any = None,
    published_at: Any = None,
    visite_date: Any = None,
    visite_obligatoire: Optional[bool] = None,
    target_margin_pct: Optional[float] = None,
    logistics_pct: Optional[float] = None,
    logistics_min_mad: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute transparent, provenance-tagged pricing limits (HT & TTC) with zero hidden defaults."""
    ev = llm_evidence if isinstance(llm_evidence, dict) else {}
    gc = grounded_cost if isinstance(grounded_cost, dict) else {}
    is_bdc = (source_type or "ao").lower() != "ao"
    eff_tva = max(0.0, _to_float(gc.get("tva_rate_used")) or _to_float(tva_rate) or 20.0)
    dce_s = str(dce_text or "")

    # ---- Layer 1: Legal / Regulatory Limits (Blueprint v3 B-3 / B-4: Decimal + Rule Resolver) ----
    from decimal import Decimal as _Dec
    from src.engine.pricing_math import q2 as _q2, to_dec as _to_dec, ttc_to_ht as _ttc_to_ht
    from src.engine.v3.legal_morocco import (
        _STUDIES_CATEGORY_RE,
        resolve_procurement_rule,
        simulate_art44_reference_price,
    )

    cat_blob = f"{main_category} {title}".lower()
    is_travaux = bool(re.search(r"\btravaux\b", cat_blob))
    is_studies = (not is_travaux) and bool(_STUDIES_CATEGORY_RE.search(cat_blob))
    nature_label = "Travaux" if is_travaux else ("Études / AMI" if is_studies else "Fournitures / Services")

    # Rulebook detection (LLM quote > regex fallback > explicit resolver — never silently force State decree on SDL/AFD)
    reg_regime = str(ev.get("regulation_regime") or "").strip().lower()
    reg_quote = str(ev.get("regulation_source_quote") or "").strip()[:200] or None
    if reg_regime not in ("decree_2_22_431", "internal_sdl", "special_other", "donor_afd"):
        if re.search(r"\b(afd|agence\s+fran[cç]aise\s+de\s+d[eé]veloppement)\b", dce_s, re.IGNORECASE):
            reg_regime = "donor_afd"
        else:
            m_sdl = re.search(
                r"r[èe]glement\s+des\s+march[ée]s\s+(?:de\s+(?:la\s+soci[ée]t[ée]\s+)?)?([^\n.;,]{4,60})",
                dce_s,
                re.IGNORECASE,
            )
            if m_sdl and not re.search(r"2[\-\s]?22[\-\s]?431|march[ée]s\s+publics\s*$", m_sdl.group(1), re.IGNORECASE):
                reg_regime = "internal_sdl"
                reg_quote = reg_quote or f"règlement des marchés de {' '.join(m_sdl.group(1).split()).strip()}"
            elif re.search(r"2[\-\s\.]?22[\-\s\.]?431", dce_s):
                reg_regime = "decree_2_22_431"
            else:
                reg_regime = "decree_2_22_431"

    rule_res = resolve_procurement_rule(
        legal_regime=reg_regime.upper(),
        procedure_type=str(getattr(ao_detail, "procedure_type", None) or ("BDC" if is_bdc else "UNKNOWN")),
        contract_category="WORKS" if is_travaux else ("STUDIES" if is_studies else "SERVICES_NON_STUDY"),
        dce_text=dce_s,
        title=title,
        visite_date=visite_date if visite_date is not None else (getattr(ao_detail, "visite_date", None) if ao_detail is not None else None),
        deadline_date=deadline_at,
    )
    if reg_regime == "internal_sdl" and rule_res.get("legal_regime") == "INTERNAL_SDL":
        pass
    elif rule_res.get("legal_regime") == "DONOR_AFD":
        reg_regime = "donor_afd"

    # Threshold percentages: explicit from OCR/LLM > rule resolver (None for STUDIES/DONOR_AFD!)
    ev_low = _to_float(ev.get("abnormally_low_pct"))
    ev_high = _to_float(ev.get("excessive_high_pct"))
    if ev_low is not None and -60.0 <= ev_low <= -5.0:
        low_pct: Optional[float] = round(ev_low, 1)
        low_source = "DOCUMENT_EXPLICIT"
    elif rule_res.get("abnormally_low_pct") is not None:
        low_pct = float(rule_res["abnormally_low_pct"])
        low_source = "DEFAULT_DECREE_2_22_431"
    elif reg_regime == "internal_sdl":
        low_pct = -20.0 if is_travaux else -25.0
        low_source = "DEFAULT_INDICATIVE"
    else:
        low_pct = None
        low_source = str(rule_res.get("thresholds_status") or "UNKNOWN")

    if ev_high is not None and 5.0 <= ev_high <= 60.0:
        high_pct: Optional[float] = round(ev_high, 1)
        high_source = "DOCUMENT_EXPLICIT"
    elif rule_res.get("excessive_high_pct") is not None:
        high_pct = float(rule_res["excessive_high_pct"])
        high_source = "DEFAULT_DECREE_2_22_431"
    elif reg_regime == "internal_sdl":
        high_pct = 20.0
        high_source = "DEFAULT_INDICATIVE"
    else:
        high_pct = None
        high_source = str(rule_res.get("thresholds_status") or "UNKNOWN")

    thresholds_source = (
        "DOCUMENT_EXPLICIT"
        if (low_source == "DOCUMENT_EXPLICIT" and high_source == "DOCUMENT_EXPLICIT")
        else (
            "DEFAULT_INDICATIVE"
            if reg_regime in ("internal_sdl", "special_other")
            else (low_source if low_pct is not None else str(rule_res.get("thresholds_status") or "UNKNOWN"))
        )
    )

    regulation_note: Optional[str] = None
    if reg_regime == "internal_sdl":
        lbl = f" ({reg_quote})" if reg_quote else ""
        regulation_note = (
            f"Règlement interne SDL détecté{lbl} : seuils {low_pct:.0f}% / +{high_pct:.0f}% "
            f"{'extraits du document' if thresholds_source == 'DOCUMENT_EXPLICIT' else 'indicatifs (Décret 2-22-431) — vérifier le règlement interne'}."
            if (low_pct is not None and high_pct is not None)
            else f"Règlement interne SDL détecté{lbl} — vérifier les seuils dans le RC."
        )
    elif reg_regime == "donor_afd":
        regulation_note = "Marché financé par bailleur (AFD) : directives bailleur applicables (seuils Art. 44 non appliqués automatiquement)."
    elif reg_regime == "special_other":
        regulation_note = (
            f"Régime spécial détecté : vérifier les seuils d'offre anormalement basse/excessive "
            f"(indicatifs {low_pct:.0f}% / +{high_pct:.0f}%)."
            if (low_pct is not None and high_pct is not None)
            else "Régime spécial détecté : vérifier les seuils applicables."
        )

    # Estimation MO (TTC & HT) — exact Decimal arithmetic (B-3)
    est_ttc = _to_float(getattr(ao_detail, "estimation_mad", None)) if ao_detail is not None else None
    est_source = "DB_AO_DETAIL" if (est_ttc and est_ttc > 0) else "UNKNOWN"
    if est_ttc and est_ttc > 0:
        _est_d = _to_dec(est_ttc)
        _tva_d = _to_dec(eff_tva)
        est_ht: Optional[float] = float(_ttc_to_ht(_est_d, tva_rate=_tva_d)["ht"])
        legal_low_ttc: Optional[float] = (
            float(_q2(_est_d * (_Dec("1") + _to_dec(low_pct) / _Dec("100")))) if low_pct is not None else None
        )
        legal_ceiling_ttc: Optional[float] = (
            float(_q2(_est_d * (_Dec("1") + _to_dec(high_pct) / _Dec("100")))) if high_pct is not None else None
        )
    else:
        est_ht = None
        legal_low_ttc = None
        legal_ceiling_ttc = None

    # Scope: annual vs multi-year reconductible
    contract_form = str(getattr(ao_detail, "contract_form", None) or "").strip().lower()
    recond_years = _to_float(ev.get("reconductible_max_years"))
    if recond_years is None and dce_s:
        if re.search(r"reconduct\w*.{0,160}\b(?:trois|3)\s+ann[ée]es?", dce_s, re.IGNORECASE | re.DOTALL):
            recond_years = 3.0
        elif re.search(r"reconduct\w*.{0,160}\b(?:deux|2)\s+ann[ée]es?", dce_s, re.IGNORECASE | re.DOTALL):
            recond_years = 2.0
    est_scope = str(ev.get("estimation_scope") or "").strip().lower()
    if est_scope not in ("annual", "multi_year_total", "per_lot"):
        if re.search(r"\bglobal\s+annuel\b|\b1\s+fois\s+par\s+an\b", dce_s, re.IGNORECASE):
            est_scope = "annual"
        else:
            est_scope = "unknown"

    # Contractual cost clauses (evidence > grounded_cost.cps_terms > regex > None)
    gc_terms = gc.get("cps_terms") if isinstance(gc.get("cps_terms"), dict) else {}
    caution_mad = _to_float(ev.get("caution_provisoire_mad")) or (
        _to_float(getattr(ao_detail, "caution_provisoire_mad", None)) if ao_detail is not None else None
    )
    caution_pct = round((caution_mad / est_ttc) * 100.0, 2) if (caution_mad and est_ttc and est_ttc > 0) else _to_float(gc_terms.get("caution_pct"))
    caution_def_pct = _to_float(ev.get("caution_definitive_pct"))
    if caution_def_pct is None and dce_s:
        m_cd = re.search(r"cautionnement\s+d[ée]finitif.{0,90}?(\d+(?:[.,]\d+)?)\s*%", dce_s, re.IGNORECASE | re.DOTALL)
        if m_cd:
            caution_def_pct = float(m_cd.group(1).replace(",", "."))
    retenue_garantie_pct = _to_float(ev.get("retenue_garantie_pct"))
    retenue_source = "LLM_EVIDENCE" if retenue_garantie_pct is not None else "UNKNOWN"
    if retenue_garantie_pct is None:
        det_rg = _extract_retenue_garantie_pct(dce_s)
        if det_rg is not None:
            retenue_garantie_pct = det_rg
            retenue_source = "DOCUMENT_REGEX"
    # Separate billing cadence from invoice payment delay (Blueprint v3 B-2 — NEVER map 'tous les 6 mois' -> payment_days=180!)
    billing_cadence = str(ev.get("billing_cadence") or "").strip().lower() or None
    if billing_cadence not in ("single_delivery", "monthly", "quarterly", "semi_annual", "milestone"):
        if re.search(r"tous\s+les\s+(?:six|6)\s+mois|semestriel(?:le)?", dce_s, re.IGNORECASE):
            billing_cadence = "semi_annual"
        elif re.search(r"tous\s+les\s+(?:trois|3)\s+mois|trimestriel(?:le)?", dce_s, re.IGNORECASE):
            billing_cadence = "quarterly"
        elif re.search(r"\bmensuel(?:le)?\b|chaque\s+mois", dce_s, re.IGNORECASE):
            billing_cadence = "monthly"
        else:
            billing_cadence = None

    payment_delay_after_invoice = _to_float(ev.get("payment_delay_after_invoice_days"))
    payment_days = payment_delay_after_invoice or _to_float(gc_terms.get("payment_days"))
    # Only accept ev.payment_cadence_days if distinct from billing cadence length (avoid 180d semi-annual leak)
    if payment_days is None:
        raw_pcd = _to_float(ev.get("payment_cadence_days"))
        if raw_pcd is not None and not (billing_cadence == "semi_annual" and raw_pcd == 180.0):
            payment_days = raw_pcd
    warranty_months = _to_float(ev.get("warranty_months")) or _to_float(gc_terms.get("warranty_months"))
    if warranty_months is None and re.search(r"garantie\s+minimale.{0,140}(?:trois|3)\s*\(?3?\)?\s*ans?", dce_s, re.IGNORECASE | re.DOTALL):
        warranty_months = 36.0
    penalty_day_mad = _to_float(ev.get("penalty_per_day_mad"))
    if penalty_day_mad is None and dce_s:
        m_p = re.search(r"p[ée]nalit[ée].{0,160}?(\d[\d\s.,]*)\s*(?:dhs?|mad|dirhams?)", dce_s, re.IGNORECASE | re.DOTALL)
        if m_p:
            try:
                penalty_day_mad = float(m_p.group(1).replace(" ", "").replace(".", "").replace(",", "."))
            except ValueError:
                penalty_day_mad = None
    # Distinguish per-mille (1‰ = 0.001) from percent (1% = 0.01) — fixes OCR 1‰ -> 1% 10x error!
    penalty_rate_per_mille: Optional[float] = None
    if re.search(r"(?:un|1)\s*pour\s*mille|1\s*[‰%o]|1\s*‰", dce_s, re.IGNORECASE):
        if re.search(r"p[ée]nalit[ée].{0,180}?(?:un|1)\s*pour\s*mille|p[ée]nalit[ée].{0,180}?1\s*‰|p[ée]nalit[ée].{0,180}?1\s*%o", dce_s, re.IGNORECASE | re.DOTALL):
            penalty_rate_per_mille = 1.0
    penalty_cap_pct = _to_float(ev.get("penalty_cap_pct"))
    if penalty_cap_pct is None and dce_s:
        m_pc = re.search(r"plafonn[ée]e?s?\s+[àa]\s*(\d+(?:[.,]\d+)?)\s*%", dce_s, re.IGNORECASE)
        if m_pc:
            penalty_cap_pct = float(m_pc.group(1).replace(",", "."))

    avance_clause_detected = bool(
        re.search(r"2[\-\s]?14[\-\s]?272|octroy[ée]\s+au\s+titulaire\s+du\s+march[ée]\s+une\s+avance", dce_s, re.IGNORECASE)
    )

    # Remove silent default to 'mieux_disante' (Blueprint v3 B-1)
    award_mode = str(ev.get("award_mode") or "").strip().lower()
    if award_mode not in ("mieux_disante", "moins_disante", "technical_financial_weighted"):
        attr_raw = str(getattr(ao_detail, "attribution_mode", None) or "").lower()
        if "moins" in attr_raw or re.search(r"offre\s+financi[èe]re\s+la\s+moins[\s-]?disante", dce_s, re.IGNORECASE):
            award_mode = "moins_disante"
        elif "mieux" in attr_raw or re.search(r"offre\s+la\s+mieux[\s-]?disante", dce_s, re.IGNORECASE):
            award_mode = "mieux_disante"
        elif "pond[ée]r" in attr_raw:
            award_mode = "technical_financial_weighted"
        else:
            award_mode = "unknown"

    # Match both 'fermes et non révisables' and plain 'à prix ferme' (Blueprint v3 B-1)
    price_nature = str(ev.get("price_nature") or "").strip().lower()
    if price_nature not in ("ferme", "revisable", "mixte"):
        if re.search(r"fermes?\s+et\s+non\s+r[ée]visables|[àa]\s+prix\s+fermes?|prix\s+est\s+ferme", dce_s, re.IGNORECASE):
            price_nature = "ferme"
        elif re.search(r"\b(?:prix\s+)?r[ée]visables?\b", dce_s, re.IGNORECASE):
            price_nature = "revisable"
        else:
            price_nature = "unknown"

    # ---- BPDE line merge & verified overrides (structured tables > regex/LLM > overrides) ----
    llm_bpde_lines = [b for b in (ev.get("bpde_lines") or []) if isinstance(b, dict)]
    struct_bpde_lines = extract_bpde_from_structured_tables(structured_tables, dce_text=dce_s)
    det_bpde_lines = struct_bpde_lines if struct_bpde_lines else _extract_bpde_lines_deterministic(dce_s)
    if struct_bpde_lines:
        bpde_lines = [dict(b) for b in struct_bpde_lines]
        bpde_source = "STRUCTURED_TABLE"
    elif len(det_bpde_lines) > len(llm_bpde_lines):
        bpde_lines = [dict(b) for b in det_bpde_lines]
        bpde_source = "DOCUMENT_REGEX"
    elif llm_bpde_lines:
        bpde_lines = [dict(b) for b in llm_bpde_lines]
        bpde_source = "LLM_EVIDENCE"
    else:
        bpde_lines = []
        bpde_source = "UNKNOWN"

    overrides_applied = 0
    ov_list = [o for o in (bpde_overrides or []) if isinstance(o, dict)]
    if ov_list:
        def _norm_bpde_ref(v: Any) -> str:
            return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())

        def _norm_bpde_des(v: Any) -> str:
            return re.sub(r"[^a-z0-9]", "", str(v or "").lower())[:28]

        by_ref: Dict[str, int] = {}
        ref_counts: Dict[str, int] = {}
        by_ref_des: Dict[Tuple[str, str], int] = {}
        for i, b in enumerate(bpde_lines):
            rk = _norm_bpde_ref(b.get("ref"))
            if not rk:
                continue
            ref_counts[rk] = ref_counts.get(rk, 0) + 1
            by_ref.setdefault(rk, i)
            dk = _norm_bpde_des(b.get("designation"))
            if dk:
                by_ref_des.setdefault((rk, dk), i)

        for ov in ov_list:
            ov_ref = str(ov.get("ref") or "").strip()
            if not ov_ref:
                continue
            ov_qty = _to_float(ov.get("qty"))
            ov_unit = str(ov.get("unit") or "").strip() or None
            ov_pu = _to_float(ov.get("pu_ht"))
            ov_pu_min = _to_float(ov.get("pu_ht_min"))
            ov_pu_max = _to_float(ov.get("pu_ht_max"))
            ov_pu_src = str(ov.get("pu_source") or "").strip().lower() or None
            if ov_pu is not None and not ov_pu_src:
                ov_pu_src = "manual_quote"
            ov_src = str(ov.get("source") or "manual_user").strip().lower()
            ov_status = "verified_vision" if "vision" in ov_src else "verified_manual"
            ov_page = ov.get("page")
            ov_des = str(ov.get("designation") or "").strip()
            key = _norm_bpde_ref(ov_ref)
            dkey = _norm_bpde_des(ov_des)
            match_idx: Optional[int] = None
            if dkey and (key, dkey) in by_ref_des:
                match_idx = by_ref_des[(key, dkey)]
            elif key in by_ref and ref_counts.get(key, 1) == 1:
                match_idx = by_ref[key]
            elif key in by_ref and not dkey:
                match_idx = by_ref[key]
            if match_idx is not None:
                row = dict(bpde_lines[match_idx])
                if ov_des:
                    row["designation"] = ov_des[:160]
                if ov_unit is not None:
                    row["unit"] = ov_unit
                if ov_qty is not None:
                    row["qty"] = ov_qty
                    row["qty_ocr_status"] = ov_status
                elif ov.get("status"):
                    row["qty_ocr_status"] = str(ov.get("status"))
                if ov_pu is not None:
                    row["pu_ht"] = round(ov_pu, 2)
                    row["pu_source"] = ov_pu_src
                if ov_pu_min is not None:
                    row["pu_ht_min"] = round(ov_pu_min, 2)
                if ov_pu_max is not None:
                    row["pu_ht_max"] = round(ov_pu_max, 2)
                row["verified_source"] = ov_src
                if ov_page is not None:
                    row["page"] = ov_page
                if ov.get("verified_at"):
                    row["verified_at"] = ov.get("verified_at")
                bpde_lines[match_idx] = row
            else:
                new_row: Dict[str, Any] = {
                    "ref": ov_ref,
                    "designation": ov_des[:160],
                    "unit": ov_unit,
                    "qty": ov_qty,
                    "qty_ocr_status": ov_status if ov_qty is not None else "missing_verify_pdf",
                    "verified_source": ov_src,
                    "page": ov_page,
                    "verified_at": ov.get("verified_at"),
                }
                if ov_pu is not None:
                    new_row["pu_ht"] = round(ov_pu, 2)
                    new_row["pu_source"] = ov_pu_src
                if ov_pu_min is not None:
                    new_row["pu_ht_min"] = round(ov_pu_min, 2)
                if ov_pu_max is not None:
                    new_row["pu_ht_max"] = round(ov_pu_max, 2)
                bpde_lines.append(new_row)
                new_i = len(bpde_lines) - 1
                by_ref.setdefault(key, new_i)
                ref_counts[key] = ref_counts.get(key, 0) + 1
                if dkey:
                    by_ref_des[(key, dkey)] = new_i
            overrides_applied += 1
        if overrides_applied > 0:
            bpde_source = "VERIFIED_OVERRIDE"

    bpde_cost_rollup = compute_bpde_cost_rollup(
        bpde_lines,
        tva_rate=eff_tva,
        payment_days=payment_days,
        caution_provisoire_mad=caution_mad,
        caution_definitive_pct=caution_def_pct,
        warranty_months=warranty_months,
        retenue_garantie_pct=retenue_garantie_pct,
        source_type=source_type,
        logistics_pct=logistics_pct,
        logistics_min_mad=logistics_min_mad,
    )

    # ---- Layer 2: Economic Break-Even Floor ----
    gc_base_ht = _to_float(gc.get("total_base_cost_ht"))
    gc_base_ttc = round(gc_base_ht * (1.0 + eff_tva / 100.0), 2) if (gc_base_ht and gc_base_ht > 0) else None
    cost_rel = str(gc.get("cost_reliability") or "UNRELIABLE")
    tri_status = str(gc.get("triangulation_status") or "NO_CORRIDOR")
    economic_floor_reliable = bool(
        gc_base_ttc is not None
        and cost_rel in ("HIGH", "MEDIUM")
        and tri_status not in ("DIVERGENT_LOW", "DIVERGENT_HIGH")
    )
    econ_floor_source = "GROUNDED_COST" if economic_floor_reliable else ("UNRELIABLE_" + cost_rel)
    if bpde_cost_rollup["all_user_quoted"] and bpde_cost_rollup["break_even_ttc"] is not None:
        gc_base_ht = bpde_cost_rollup["break_even_ht"]
        gc_base_ttc = bpde_cost_rollup["break_even_ttc"]
        cost_rel = "HIGH"
        economic_floor_reliable = True
        econ_floor_source = "VERIFIED_BPDE_QUOTES"
    elif bpde_cost_rollup["complete"] and bpde_cost_rollup["break_even_ttc"] is not None:
        # All lines priced (mix of AI estimates &/or quotes) -> show as indicative, never claim HIGH unless all quoted
        econ_floor_source = "AI_BPDE_ESTIMATE"
    elif (bpde_cost_rollup["priced_lines"] or 0) > 0:
        econ_floor_source = "PARTIAL_BPDE_QUOTES"

    # ---- Layer 3: Market Comparable Band ----
    sim = similarity_data if isinstance(similarity_data, dict) else {}
    pe = sim.get("price_estimation") if isinstance(sim.get("price_estimation"), dict) else {}
    comp_p25 = _to_float(pe.get("p25_mad"))
    comp_p50 = _to_float(pe.get("median_mad"))
    comp_p75 = _to_float(pe.get("p75_mad"))
    comp_n = int(pe.get("sample_size") or 0)

    # ---- Universal Payment & Cashflow Calendar (converge BFR BEFORE Layer 4 floor/target limits!) ----
    from src.engine.pricing_math import compute_sell_from_cost as _pm_sell, ht_to_ttc as _pm_ht_to_ttc
    from src.engine.v3.payment_calendar import compute_payment_calendar

    _eff_margin = _to_float(target_margin_pct)
    if _eff_margin is None or not (0.0 <= _eff_margin < 80.0):
        _eff_margin = 25.0

    cal_total_ttc = est_ttc
    if bpde_cost_rollup.get("complete") and bpde_cost_rollup.get("break_even_ht"):
        _init_sell = _pm_sell(bpde_cost_rollup["break_even_ht"], _eff_margin, basis="margin")["sell_ht"]
        cal_total_ttc = float(_pm_ht_to_ttc(_init_sell, tva_rate=max(0.0, eff_tva))["ttc"])
    cal_cost_ht = _to_float(bpde_cost_rollup.get("purchase_total_ht")) or _to_float(gc_base_ht)
    _eff_vis_date = visite_date if visite_date is not None else (getattr(ao_detail, "visite_date", None) if ao_detail is not None else None)
    _eff_vis_obl = bool(visite_obligatoire) if visite_obligatoire is not None else bool(
        (getattr(ao_detail, "visite_obligatoire", False) if ao_detail is not None else False)
        or re.search(r"visite\s+des\s+lieux\s+(?:est\s+)?obligatoire", dce_s, re.IGNORECASE)
    )

    def _run_pcal(_tot_ttc: Optional[float]) -> Dict[str, Any]:
        return compute_payment_calendar(
            source_type=source_type,
            contract_total_ttc=_tot_ttc,
            cost_total_ht=cal_cost_ht,
            dce_text=dce_s,
            llm_payment_evidence=ev,
            regulation_regime=reg_regime,
            payment_days_hint=int(payment_days) if payment_days else None,
            warranty_months=int(warranty_months) if warranty_months else None,
            retenue_garantie_pct=retenue_garantie_pct,
            caution_provisoire_mad=round(caution_mad, 2) if caution_mad else None,
            caution_definitive_pct=caution_def_pct,
            bpde_lines=bpde_lines,
            deadline_at=deadline_at,
            published_at=published_at,
            visite_date=_eff_vis_date,
            visite_obligatoire=_eff_vis_obl,
            contract_form=contract_form or None,
            reconductible_max_years=int(recond_years) if recond_years else None,
            penalty_per_day_mad=penalty_day_mad,
            penalty_cap_pct=penalty_cap_pct,
        )

    # Fixed-point convergence (max 2 extra passes): harmonize bpde_cost_rollup.bfr_financing_ht
    # and payment_calendar.contract_total_ttc BEFORE computing hard_floor_ttc / target_zone / bar.
    payment_calendar = _run_pcal(cal_total_ttc)
    for _pass in range(2):
        _pcal_fin = _to_float(((payment_calendar.get("base") or {}).get("financing_cost_ht")))
        if not (_pcal_fin is not None and _pcal_fin > 0 and bpde_cost_rollup.get("purchase_total_ht")):
            break
        _p_d = _q2(_to_dec(bpde_cost_rollup["purchase_total_ht"]))
        _l_d = _q2(_to_dec(bpde_cost_rollup.get("logistics_ht") or 0))
        _c_d = _q2(_to_dec(bpde_cost_rollup.get("caution_fee_ht") or 0))
        _w_d = _q2(_to_dec(bpde_cost_rollup.get("warranty_reserve_ht") or 0))
        _fin_d = _q2(_to_dec(_pcal_fin))
        _ov_d = _q2(_l_d + _fin_d + _c_d + _w_d)
        _be_d = _q2(_p_d + _ov_d)
        _eff_tva_conv = _to_float(bpde_cost_rollup.get("effective_tva_rate"))
        _be_ttc_d = _pm_ht_to_ttc(_be_d, tva_rate=max(0.0, _eff_tva_conv if _eff_tva_conv is not None else eff_tva))["ttc"]
        bpde_cost_rollup["bfr_financing_ht"] = float(_fin_d)
        bpde_cost_rollup["financing_overhead_ht"] = float(_ov_d)
        bpde_cost_rollup["break_even_ht"] = float(_be_d)
        bpde_cost_rollup["break_even_ttc"] = float(_be_ttc_d)
        if bpde_cost_rollup.get("all_user_quoted"):
            gc_base_ht = float(_be_d)
            gc_base_ttc = float(_be_ttc_d)
        if bpde_cost_rollup.get("complete") and _be_d > 0:
            _recalc_sell = _pm_sell(_be_d, _eff_margin, basis="margin")["sell_ht"]
            _recalc_ttc = float(_pm_ht_to_ttc(_recalc_sell, tva_rate=max(0.0, eff_tva))["ttc"])
            _prev_ttc = float(payment_calendar.get("contract_total_ttc") or 0.0)
            if abs(_recalc_ttc - _prev_ttc) <= 0.50:
                break
            payment_calendar = _run_pcal(_recalc_ttc)
        else:
            break

    # ---- Layer 4: Final 3 Combined Actionable Limits (computed on converged break-even!) ----
    bdc_cap_applied = False
    if is_bdc and (legal_ceiling_ttc is None or legal_ceiling_ttc > _BDC_ART91_CAP_TTC):
        hard_ceiling_ttc = _BDC_ART91_CAP_TTC
        hard_ceiling_driver = "BDC_ART91_CAP"
        bdc_cap_applied = True
    elif legal_ceiling_ttc is not None:
        hard_ceiling_ttc = legal_ceiling_ttc
        hard_ceiling_driver = "LEGAL_EXCESSIVE"
    else:
        hard_ceiling_ttc = None
        hard_ceiling_driver = "UNKNOWN"

    if economic_floor_reliable and gc_base_ttc is not None and legal_low_ttc is not None:
        if gc_base_ttc >= legal_low_ttc:
            hard_floor_ttc = gc_base_ttc
            hard_floor_driver = "ECONOMIC_BREAK_EVEN"
        else:
            hard_floor_ttc = legal_low_ttc
            hard_floor_driver = "LEGAL_ABNORMALLY_LOW"
    elif economic_floor_reliable and gc_base_ttc is not None:
        hard_floor_ttc = gc_base_ttc
        hard_floor_driver = "ECONOMIC_BREAK_EVEN"
    elif legal_low_ttc is not None:
        hard_floor_ttc = legal_low_ttc
        hard_floor_driver = "LEGAL_ABNORMALLY_LOW"
    else:
        hard_floor_ttc = None
        hard_floor_driver = "UNKNOWN_QUOTE_REQUIRED"

    # Profitability / Feasibility Status
    if not economic_floor_reliable:
        profitability_status = "NEEDS_QUOTES"
    elif hard_ceiling_ttc is not None and gc_base_ttc is not None and gc_base_ttc > hard_ceiling_ttc:
        profitability_status = "UNPROFITABLE_BELOW_COST"
    elif hard_ceiling_ttc is not None and gc_base_ttc is not None and gc_base_ttc >= hard_ceiling_ttc * 0.90:
        profitability_status = "TIGHT"
    else:
        profitability_status = "VIABLE"

    # Target zone (mieux-disante anchors around Art. 44 Prix de Référence P=(EMO+M)/2; moins-disante leans toward hard floor)
    art44_ref_sim = (
        simulate_art44_reference_price(
            est_ttc,
            contract_category="WORKS" if is_travaux else ("STUDIES" if is_studies else "SERVICES_NON_STUDY"),
        )
        if (not is_bdc and est_ttc and est_ttc > 0 and reg_regime == "decree_2_22_431")
        else None
    )
    target_low_ttc: Optional[float] = None
    target_high_ttc: Optional[float] = None
    target_label = "Devis fournisseur requis pour définir la zone cible"
    if hard_floor_ttc is not None and hard_ceiling_ttc is not None and hard_floor_ttc <= hard_ceiling_ttc:
        if award_mode == "moins_disante":
            target_low_ttc = round(hard_floor_ttc, 2)
            target_high_ttc = round(min(hard_ceiling_ttc, est_ttc if est_ttc else hard_ceiling_ttc), 2)
            target_label = "Moins-disante : rester proche du plancher légal / coût réel"
        elif award_mode == "mieux_disante":
            if art44_ref_sim and art44_ref_sim.get("applicable"):
                p_lo = float(art44_ref_sim["reference_price_low_ttc"])
                p_hi = float(art44_ref_sim["reference_price_high_ttc"])
                target_low_ttc = round(min(hard_ceiling_ttc, max(hard_floor_ttc, p_lo)), 2)
                target_high_ttc = round(min(hard_ceiling_ttc, max(target_low_ttc, p_hi)), 2)
                target_label = "Mieux-disante (Art. 44) : cibler juste sous le Prix de Référence P = (EMO + M) / 2"
            else:
                anchor_hi = est_ttc if est_ttc else hard_ceiling_ttc
                if comp_p50 and hard_floor_ttc <= comp_p50 <= hard_ceiling_ttc:
                    target_low_ttc = round(max(hard_floor_ttc, min(comp_p50, anchor_hi) * 0.95), 2)
                    target_high_ttc = round(min(hard_ceiling_ttc, max(comp_p50, anchor_hi) * 1.03), 2)
                else:
                    target_low_ttc = round(max(hard_floor_ttc, (est_ttc or hard_floor_ttc) * 0.85), 2)
                    target_high_ttc = round(min(hard_ceiling_ttc, (est_ttc or hard_ceiling_ttc) * 1.00), 2)
                target_label = "Mieux-disante : cibler autour du prix de référence (estimation + offres)"
        else:
            target_low_ttc = round(hard_floor_ttc, 2)
            target_high_ttc = round(hard_ceiling_ttc, 2)
            target_label = "Mode d'attribution non confirmé dans le RC : vérifier moins-disante vs mieux-disante"

    bpde_missing_alerts: List[str] = []
    for bl in bpde_lines:
        st = str(bl.get("qty_ocr_status") or "").lower()
        if st in ("verified_vision", "verified_manual", "verified_cell") and bl.get("qty") is not None:
            continue
        if st in ("missing_verify_pdf", "missing", "ambiguous", "illegible") or bl.get("qty") is None:
            reason = "quantité ambiguë (colonne OCR décalée)" if st == "ambiguous" else "quantité à vérifier sur PDF"
            bpde_missing_alerts.append(f"{bl.get('ref') or 'BPDE'} — {str(bl.get('designation') or '')[:60]} ({reason})")
    # Suppress generic Stage 1 "BPDE manquant" note once verified overrides cover the table
    for mf in (ev.get("missing_or_ambiguous_fields") or [])[:6]:
        ms = str(mf or "").strip()
        if overrides_applied > 0 and not bpde_missing_alerts and re.search(r"\bbpde\b", ms, re.IGNORECASE):
            continue
        if ms and ms not in bpde_missing_alerts:
            bpde_missing_alerts.append(ms)

    # Normalized visual corridor bar (0–100%)
    bar_points = [v for v in (legal_low_ttc, est_ttc, legal_ceiling_ttc, gc_base_ttc if economic_floor_reliable else None, comp_p50 if (comp_n >= 3 and est_ttc and 0.3 * est_ttc <= (comp_p50 or 0) <= 2.5 * est_ttc) else None) if v is not None and v > 0]
    bar_min = min(bar_points) * 0.88 if bar_points else 0.0
    bar_max = max(bar_points) * 1.08 if bar_points else 1.0

    source_tags = {
        "estimation": est_source,
        "thresholds": thresholds_source,
        "economic_floor": econ_floor_source,
        "payment_days": "DOCUMENT_OR_CPS" if payment_days is not None else "UNKNOWN",
        "warranty_months": "DOCUMENT_OR_CPS" if warranty_months is not None else "UNKNOWN",
        "retenue_garantie_pct": retenue_source,
        "bpde_lines": bpde_source,
    }

    return {
        "regulation_regime": reg_regime,
        "regulation_note": regulation_note,
        "regulation_source_quote": reg_quote,
        "nature_label": nature_label,
        "thresholds_source": thresholds_source,
        "abnormally_low_pct": low_pct,
        "excessive_high_pct": high_pct,
        "tva_rate": eff_tva,
        "target_margin_pct": round(_eff_margin, 1),
        "estimation_mad_ttc": round(est_ttc, 2) if est_ttc else None,
        "estimation_mad_ht": est_ht,
        "estimation_scope": est_scope,
        "contract_form": contract_form or None,
        "reconductible_max_years": int(recond_years) if recond_years else None,
        "legal_low_ttc": legal_low_ttc,
        "legal_ceiling_ttc": legal_ceiling_ttc,
        "bdc_cap_applied": bdc_cap_applied,
        "economic_break_even_ttc": gc_base_ttc,
        "economic_floor_reliable": economic_floor_reliable,
        "cost_reliability": cost_rel,
        "hard_floor_ttc": hard_floor_ttc,
        "hard_floor_driver": hard_floor_driver,
        "hard_ceiling_ttc": hard_ceiling_ttc,
        "hard_ceiling_driver": hard_ceiling_driver,
        "target_zone_low_ttc": target_low_ttc,
        "target_zone_high_ttc": target_high_ttc,
        "target_zone_label": target_label,
        "art44_reference_price": art44_ref_sim,
        "profitability_status": profitability_status,
        "award_mode": award_mode,
        "price_nature": price_nature,
        "caution_provisoire_mad": round(caution_mad, 2) if caution_mad else None,
        "caution_pct_of_estimation": caution_pct,
        "caution_cap_exceeded": bool(
            caution_pct is not None
            and rule_res.get("caution_cap_pct") is not None
            and caution_pct > float(rule_res["caution_cap_pct"])
        ),
        "caution_definitive_pct": caution_def_pct,
        "retenue_garantie_pct": retenue_garantie_pct,
        "billing_cadence": billing_cadence,
        "payment_delay_after_invoice_days": int(payment_delay_after_invoice) if payment_delay_after_invoice else None,
        "payment_days": int(payment_days) if payment_days else None,
        "avance_clause_detected": avance_clause_detected,
        "warranty_months": int(warranty_months) if warranty_months else None,
        "penalty_per_day_mad": penalty_day_mad,
        "penalty_rate_per_mille": penalty_rate_per_mille,
        "penalty_rate_normalized": (penalty_rate_per_mille / 1000.0) if penalty_rate_per_mille is not None else None,
        "penalty_cap_pct": penalty_cap_pct,
        "pricing_applicability": rule_res.get("pricing_applicability"),
        "rule_resolution": rule_res,
        "comparable_count": comp_n,
        "comparable_p25_ttc": comp_p25,
        "comparable_p50_ttc": comp_p50,
        "comparable_p75_ttc": comp_p75,
        "bpde_lines": bpde_lines,
        "bpde_cost_rollup": bpde_cost_rollup,
        "payment_calendar": payment_calendar,
        "bpde_missing_qty_alerts": bpde_missing_alerts[:12],
        "bpde_overrides_count": overrides_applied,
        "source_tags": source_tags,
        "is_closed_pending_award": bool(is_closed_pending_award),
        "bar": {
            "min_ttc": round(bar_min, 2),
            "max_ttc": round(bar_max, 2),
            "legal_low_pct": _norm_pos(legal_low_ttc, bar_min, bar_max),
            "estimation_pct": _norm_pos(est_ttc, bar_min, bar_max),
            "legal_ceiling_pct": _norm_pos(hard_ceiling_ttc, bar_min, bar_max),
            "target_low_pct": _norm_pos(target_low_ttc, bar_min, bar_max),
            "target_high_pct": _norm_pos(target_high_ttc, bar_min, bar_max),
            "break_even_pct": _norm_pos(gc_base_ttc if economic_floor_reliable else None, bar_min, bar_max),
        },
    }
