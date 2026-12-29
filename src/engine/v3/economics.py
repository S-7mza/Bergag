"""Deterministic commercial economics, RFQ prioritization, and 4-verdict decision engine (v3.0)."""

from __future__ import annotations

from decimal import Decimal
import re
from typing import Any, Dict, List, Optional, Tuple

from src.engine.pricing_math import compute_sell_from_cost, ht_to_ttc, q2, to_dec

_PURE_SERVICE_RE = re.compile(
    r"\b(d[ée]veloppement|portail|logiciel|plateforme|assistance\s+technique|conseil|audit|"
    r"infog[ée]rance|h[ée]bergement|cloud|maintenance\s+applicative|bi\b|data)\b",
    re.IGNORECASE,
)
_GOODS_RE = re.compile(
    r"\b(fourniture|livraison|mat[ée]riel|acquisition|mobilier|imprim[ée]s?|consommables?|"
    r"dispositif\s+m[ée]dical|r[ée]actif|serveurs?|ordinateurs?|v[ée]hicules?)\b",
    re.IGNORECASE,
)


def evaluate_art44_corridor(
    *,
    offer_ttc: Optional[Any],
    estimate_ttc: Optional[Any],
    rule_resolution: Optional[Dict[str, Any]] = None,
    low_pct: Optional[Any] = None,
    high_pct: Optional[Any] = None,
) -> Dict[str, Any]:
    """Exact Decimal Art. 44 total-offer corridor check (never modifies cost!)."""
    rr = rule_resolution if isinstance(rule_resolution, dict) else {}
    t_status = str(rr.get("thresholds_status") or "").upper()
    if rr.get("pricing_applicability") == "NOT_APPLICABLE":
        return {"status": "NOT_APPLICABLE", "delta_pct": None, "low_ttc": None, "high_ttc": None}
    if t_status == "NOT_APPLICABLE_STUDY_ROUTE":
        return {"status": "NOT_APPLICABLE_STUDY_ROUTE", "delta_pct": None, "low_ttc": None, "high_ttc": None}
    if t_status in ("DONOR_FRAMEWORK_REQUIRED", "SDL_INTERNAL_RULE_REQUIRED") and low_pct is None and high_pct is None:
        return {"status": "RULESET_UNKNOWN", "delta_pct": None, "low_ttc": None, "high_ttc": None}

    eff_low = low_pct if low_pct is not None else rr.get("abnormally_low_pct")
    eff_hi = high_pct if high_pct is not None else rr.get("excessive_high_pct")
    if offer_ttc is None or estimate_ttc is None or eff_low is None or eff_hi is None:
        return {"status": "BASIS_NOT_COMPARABLE", "delta_pct": None, "low_ttc": None, "high_ttc": None}

    off = to_dec(offer_ttc)
    est = to_dec(estimate_ttc)
    if est <= Decimal("0") or off <= Decimal("0"):
        return {"status": "BASIS_NOT_COMPARABLE", "delta_pct": None, "low_ttc": None, "high_ttc": None}

    low_b = q2(est * (Decimal("1") + to_dec(eff_low) / Decimal("100")))
    hi_b = q2(est * (Decimal("1") + to_dec(eff_hi) / Decimal("100")))
    delta_pct = float(q2(((off - est) / est) * Decimal("100")))
    if off > hi_b:
        status = "TOTAL_OFFER_EXCESSIVE"
    elif off < low_b:
        status = "TOTAL_OFFER_ABNORMALLY_LOW"
    else:
        status = "WITHIN_TOTAL_OFFER_THRESHOLDS"
    return {
        "status": status,
        "delta_pct": delta_pct,
        "low_ttc": float(low_b),
        "high_ttc": float(hi_b),
    }


def evaluate_pricing_preconditions(
    *,
    pricing_applicability: str,
    has_internal_cost_basis: bool,
    buyer_schedule_count: int = 0,
    schedule_required: bool = False,
) -> Tuple[str, List[str]]:
    """Separate `pricing_applicability`, `buyer_pricing_schedule`, and `internal_cost_lines` (Blueprint v3 §0.2)."""
    if str(pricing_applicability or "APPLICABLE").upper() == "NOT_APPLICABLE":
        return "NOT_APPLICABLE", []
    reasons: List[str] = []
    if schedule_required and int(buyer_schedule_count or 0) <= 0:
        reasons.append("BPDE_LINES_MISSING")
    if not has_internal_cost_basis:
        reasons.append("COST_BASIS_MISSING")
    if reasons:
        return "NOT_READY", reasons
    return "READY_FOR_REVIEW", []


def compute_v3_economics_and_decision(
    *,
    stage1: Dict[str, Any],
    stage2: Dict[str, Any],
    documentation: Dict[str, Any],
    procurement_compliance: Dict[str, Any],
    config: Dict[str, Any],
    tender: Any = None,
    payment_days: int = 90,
    supplier_payment_days: int = 0,
    avg_bidders: float = 6.0,
    days_left: Optional[float] = None,
    target_margin_pct: float = 25.0,
    vat_rate: float = 0.20,
    vat_status: str = "PROVISIONAL",
) -> Dict[str, Any]:
    """Compute exact HT/TTC scenarios, Margin vs Markup, EV, Cost Exposure, and 4-state verdict."""
    qty_map: Dict[int, float] = {}
    des_map: Dict[int, str] = {}
    unit_map: Dict[int, str] = {}
    if tender is not None:
        for idx, it in enumerate(getattr(tender, "line_items", None) or [], start=1):
            try:
                qty_map[idx] = max(0.0, float(getattr(it, "quantity", 1) or 1))
            except (TypeError, ValueError):
                qty_map[idx] = 1.0
            des_map[idx] = str(getattr(it, "designation", None) or f"Ligne {idx}")
            unit_map[idx] = str(getattr(it, "unit", None) or "unité")

    s1_by_n: Dict[int, Dict[str, Any]] = {}
    for row in (stage1.get("lines") or []):
        if isinstance(row, dict) and row.get("n") is not None:
            try:
                s1_by_n[int(row["n"])] = row
            except (TypeError, ValueError):
                pass

    cost_min = 0.0
    cost_likely = 0.0
    cost_max = 0.0
    line_costs: List[Dict[str, Any]] = []
    line_costs_ht_map: Dict[str, float] = {}
    critical_quotes: List[Dict[str, Any]] = []

    for row in (stage2.get("lines") or []):
        if not isinstance(row, dict) or row.get("n") is None:
            continue
        try:
            n_idx = int(row["n"])
        except (TypeError, ValueError):
            continue
        q = qty_map.get(n_idx, 1.0)
        s1 = s1_by_n.get(n_idx) or {}
        pl_raw = row.get("pu_ht_likely")
        pm_raw = row.get("pu_ht_min")
        px_raw = row.get("pu_ht_max")
        pl = max(0.0, float(pl_raw)) if pl_raw is not None else None
        pm = max(0.0, float(pm_raw)) if pm_raw is not None else pl
        px = max(pl or 0.0, float(px_raw)) if px_raw is not None else pl

        exposure = round(q * ((px or 0.0) - (pm or 0.0)), 2) if (pm is not None and px is not None) else 0.0
        if pl is not None:
            cost_min += (pm or pl) * q
            cost_likely += pl * q
            cost_max += (px or pl) * q
            line_costs_ht_map[str(n_idx)] = round(pl, 2)

        line_src = str(row.get("source") or "aucune").strip().lower()
        is_user_quoted = line_src in ("manual_quote", "devis_fournisseur", "user_verified")
        needs_q = False if is_user_quoted else bool(row.get("needs_quote") or exposure >= 500.0)
        item_obj = {
            "line_id": n_idx,
            "description": des_map.get(n_idx, f"Ligne {n_idx}"),
            "pack_unit": s1.get("pack_unit") or unit_map.get(n_idx, "unité"),
            "quantity": q,
            "pu_ht_min": round(pm, 2) if pm is not None else None,
            "pu_ht_likely": round(pl, 2) if pl is not None else None,
            "pu_ht_max": round(px, 2) if px is not None else None,
            "total_likely_ht": round(pl * q, 2) if pl is not None else None,
            "cost_exposure_mad": exposure,
            "source": row.get("source") or "aucune",
            "confidence": row.get("confidence") or "faible",
            "basis": row.get("basis") or "",
            "needs_quote": needs_q,
        }
        line_costs.append(item_obj)
        if needs_q:
            critical_quotes.append(item_obj)

    critical_quotes.sort(key=lambda r: -float(r.get("cost_exposure_mad") or 0.0))

    t_min = float(config.get("transport_min_mad") or 250.0)
    t_pct = float(config.get("transport_pct") or 0.03)
    ann_rate = float(config.get("cost_of_money_annual") or 0.08)
    risk_w = float(config.get("risk_weight") or 0.5)
    tjm = float(config.get("tjm_mad") or 1500.0)
    prep_days = float(config.get("default_prep_days") or 0.25)
    ev_mult = float(config.get("ev_multiple") or 1.0)
    margin_basis = str(config.get("margin_basis") or "SELLING_PRICE").upper()
    m_target = max(0.05, min(0.60, float(target_margin_pct or 25.0) / 100.0))

    # Working capital financing gap = buyer payment days - supplier payment days
    title_str = str(getattr(tender, "title", None) or "") if tender is not None else ""
    is_pure_service = bool(_PURE_SERVICE_RE.search(title_str)) and not bool(_GOODS_RE.search(title_str))
    net_fin_days = max(0, int(payment_days) - int(supplier_payment_days))
    is_local_city = False
    if cost_likely > 0 and not is_pure_service:
        raw_transport = max(to_dec(t_min), to_dec(t_pct) * to_dec(cost_likely))
        comp_city = str((config.get("company_city") or "")).strip().lower()
        exec_city = str(
            (getattr(tender, "normalized_city", None) or getattr(tender, "execution_location", None) or "")
            if tender is not None else ""
        ).strip().lower()
        if comp_city and exec_city and comp_city in exec_city:
            is_local_city = True
            # Local same-city delivery: cap at modest urban logistics instead of 3% inter-city freight
            raw_transport = min(raw_transport, max(to_dec(t_min), min(Decimal("1200.00"), Decimal("0.01") * to_dec(cost_likely))))
        transport = float(q2(raw_transport))
    else:
        transport = 0.0
    financing = float(q2(to_dec(cost_likely) * to_dec(ann_rate) * (to_dec(net_fin_days) / Decimal("365")))) if cost_likely > 0 else 0.0
    risk_buffer = float(q2(max(Decimal("0"), to_dec(risk_w) * (to_dec(cost_max) - to_dec(cost_likely))))) if cost_max > cost_likely else 0.0
    charges = float(q2(to_dec(transport) + to_dec(financing) + to_dec(risk_buffer)))
    full_cost = float(q2(to_dec(cost_likely) + to_dec(charges)))

    vat_pct = to_dec(vat_rate) * Decimal("100")

    def _scn(c_base: float, m: float) -> Dict[str, Any]:
        c_full_d = q2(to_dec(c_base) + to_dec(charges)) if c_base > 0 else Decimal("0")
        if c_full_d <= Decimal("0"):
            return {
                "purchase_cost_ht": 0.0,
                "external_charges_ht": charges,
                "full_cost_ht": 0.0,
                "selling_price_ht": 0.0,
                "selling_price_ttc": 0.0,
                "margin_amount": 0.0,
                "margin_basis": "margin" if "PRICE" in margin_basis or "MARGIN" in margin_basis else "markup",
                "markup_pct": 0.0,
                "gross_margin_pct": 0.0,
                "margin_pct": 0.0,
            }
        basis_norm = "margin" if "PRICE" in margin_basis or "MARGIN" in margin_basis else "markup"
        sell_res = compute_sell_from_cost(c_full_d, to_dec(m) * Decimal("100"), basis=basis_norm)
        p_ht_d = sell_res["sell_ht"]
        p_ttc_d = ht_to_ttc(p_ht_d, tva_rate=vat_pct)["ttc"]
        m_amt_d = q2(p_ht_d - c_full_d)
        m_pct_f = float(q2((m_amt_d / p_ht_d) * Decimal("100"))) if p_ht_d > Decimal("0") else 0.0
        markup_pct_f = float(q2((m_amt_d / c_full_d) * Decimal("100"))) if c_full_d > Decimal("0") else 0.0
        return {
            "purchase_cost_ht": float(q2(to_dec(c_base))),
            "external_charges_ht": charges,
            "full_cost_ht": float(c_full_d),
            "selling_price_ht": float(p_ht_d),
            "selling_price_ttc": float(p_ttc_d),
            "margin_amount": float(m_amt_d),
            "margin_basis": basis_norm,
            "markup_pct": markup_pct_f,
            "gross_margin_pct": m_pct_f,
            "margin_pct": m_pct_f,
        }

    cost_scenarios = {
        "minimum": _scn(cost_min, m_target),
        "likely": _scn(cost_likely, m_target),
        "maximum": _scn(cost_max, m_target),
    }
    pricing_scenarios = [
        {"name": "Agressif (Plancher)", "target_margin_pct": 10.0, **_scn(cost_likely, 0.10)},
        {"name": "Équilibré (Cible)", "target_margin_pct": round(m_target * 100.0, 1), **_scn(cost_likely, m_target)},
        {"name": "Confort", "target_margin_pct": round(min(45.0, m_target * 100.0 + 10.0), 1), **_scn(cost_likely, min(0.45, m_target + 0.10))},
    ]

    p0 = min(0.5, 1.0 / max(1.0, float(avg_bidders or 6.0)))
    balanced = pricing_scenarios[1]
    contrib = float(balanced["margin_amount"] or 0.0)
    prep_cost = round(prep_days * tjm, 2)
    ev = round(p0 * contrib - prep_cost, 2)
    breakeven_p = round(prep_cost / contrib, 3) if contrib > 0 else None

    # 4-verdict decision engine (critical blockers cannot be overridden by score)
    raw_blockers = [b for b in (stage1.get("blockers") or []) if isinstance(b, dict)]
    _proc = str((procurement_compliance or {}).get("applicable_procedure") or "").upper()
    _is_bdc = "BON DE COMMANDE" in _proc or "BDC" in _proc or "ART. 91" in _proc
    _files_read = [str(f or "") for f in ((stage1.get("coverage") or {}).get("files_read") or [])]
    blockers: List[Dict[str, Any]] = []
    for b in raw_blockers:
        b_copy = dict(b)
        b_detail = str(b_copy.get("detail") or "").lower()
        b_type = str(b_copy.get("type") or "").lower()
        b_sev = str(b_copy.get("severity") or "").lower()
        # Art. 91 BDCs rely on an Avis d'achat PDF rather than an AO-style CPS.
        # Do not let a hallucinated "absence du CPS" blocker force a false NO-GO P4 when the PDF was read.
        if (
            _is_bdc
            and _files_read
            and b_sev == "bloquant"
            and b_type == "spec_missing"
            and ("cps" in b_detail or "rc " in b_detail)
            and "absence" in b_detail
        ):
            b_copy["severity"] = "majeur"
            b_copy["detail"] = f"{b_copy.get('detail', '')} (BDC Art. 91 : vérifier précisions manquantes dans l'Avis d'achat — pas un blocage AO type CPS)."
        blockers.append(b_copy)
    critical_blockers = [b for b in blockers if str(b.get("severity") or "").lower() == "bloquant"]
    major_blockers = [b for b in blockers if str(b.get("severity") or "").lower() == "majeur"]
    gate = stage1.get("gate_inputs") if isinstance(stage1.get("gate_inputs"), dict) else {}
    profile_match = str(gate.get("profile_match") or "inconnu").lower()
    sub_ready = str(documentation.get("submission_readiness") or "NOT_VERIFIED")
    elig_ready = str(documentation.get("eligibility_readiness") or "NOT_VERIFIED")

    conditions_to_go: List[str] = []
    # Pricing preconditions (Blueprint v3 §0.2) + Company Fit Track B
    _rule_res = (procurement_compliance or {}).get("rule_resolution") if isinstance(procurement_compliance, dict) else None
    _pricing_app = str((_rule_res or {}).get("pricing_applicability") or "APPLICABLE").upper()
    price_status, price_blocking_reasons = evaluate_pricing_preconditions(
        pricing_applicability=_pricing_app,
        has_internal_cost_basis=(cost_likely > 0 and bool(line_costs)),
        buyer_schedule_count=len(line_costs),
        schedule_required=False,
    )
    if profile_match in ("oui", "yes"):
        company_fit_status = "ELIGIBLE_ON_KNOWN_EVIDENCE"
    elif profile_match in ("partiel", "partial"):
        company_fit_status = "ELIGIBLE_WITH_GAPS"
    elif profile_match in ("non", "no"):
        company_fit_status = "NOT_ELIGIBLE_ON_EVIDENCE"
    else:
        company_fit_status = "UNKNOWN_COMPANY_PROFILE"

    if critical_quotes:
        conditions_to_go.append(f"Obtenir {len(critical_quotes)} devis fournisseur(s) sur les lignes à forte exposition.")
    if sub_ready != "READY":
        conditions_to_go.append("Compléter et valider les pièces obligatoires de soumission.")
    if elig_ready not in ("READY", "NOT_APPLICABLE"):
        conditions_to_go.append("Confirmer l'éligibilité réglementaire / autorisations sectorielles.")

    # Never turn UNKNOWN_COMPANY_PROFILE into automatic NO_GO (only explicit 'non' / critical blocker / <1d / NOT_READY).
    if critical_blockers or (days_left is not None and days_left < 1.0) or profile_match == "non" or sub_ready == "NOT_READY":
        verdict = "NO_GO"
        tier = "P4" if critical_blockers else "P3"
    elif price_status == "NOT_APPLICABLE":
        verdict = "STUDY"
        tier = "P2"
    elif price_status == "READY_FOR_REVIEW" and full_cost > 0 and ev >= ev_mult * prep_cost and not major_blockers and not critical_quotes and sub_ready == "READY":
        verdict = "GO"
        tier = "P1"
    elif price_status == "READY_FOR_REVIEW" and full_cost > 0 and ev >= 0 and (conditions_to_go or major_blockers):
        verdict = "GO_WITH_CONDITIONS"
        tier = "P2"
    else:
        verdict = "STUDY"
        tier = "P3"

    confidence = "HIGH" if (cost_likely > 0 and not critical_quotes and not (stage1.get("coverage") or {}).get("gaps")) else (
        "MEDIUM" if (cost_likely > 0 and not (stage1.get("coverage") or {}).get("gaps")) else "LOW" if cost_likely > 0 else "INSUFFICIENT"
    )

    external_charges = []
    if transport > 0:
        t_rationale = "Livraison locale (même ville)" if is_local_city else f"max({int(t_min)} DH, {round(t_pct*100,1)}%)"
        external_charges.append({"category": "transport", "label": "Transport & Livraison", "amount_ht": transport, "status": "ESTIMATED", "rationale": t_rationale})
    if financing > 0:
        external_charges.append({"category": "finance", "label": f"Financement (écart {net_fin_days}j)", "amount_ht": financing, "status": "ESTIMATED", "rationale": f"{round(ann_rate*100,1)}%/an × {net_fin_days}/365"})
    if risk_buffer > 0:
        external_charges.append({"category": "imprevus", "label": "Réserve incertitude prix", "amount_ht": risk_buffer, "status": "ESTIMATED", "rationale": f"{risk_w} × (max − probable)"})

    return {
        "verdict": verdict,
        "priority_tier": tier,
        "confidence": confidence,
        "price_status": price_status,
        "price_blocking_reasons": price_blocking_reasons,
        "pricing_applicability": _pricing_app,
        "company_fit_status": company_fit_status,
        "submission_readiness": sub_ready,
        "critical_blockers": critical_blockers,
        "major_blockers": major_blockers,
        "conditions_to_go": conditions_to_go,
        "line_costs": line_costs,
        "line_costs_ht_map": line_costs_ht_map,
        "critical_quotes_required": critical_quotes,
        "external_charges": external_charges,
        "logistics_ht": charges,
        "cost_scenarios": cost_scenarios,
        "pricing_scenarios": pricing_scenarios,
        "recommended_price": balanced,
        "margin_basis": margin_basis,
        "target_margin_pct": round(m_target * 100.0, 1),
        "tax_assumptions": [f"TVA provisoire {int(vat_rate*100)}% ({vat_status}) — à vérifier par ligne selon fiscalité applicable."],
        "working_capital": {"buyer_payment_days": int(payment_days), "supplier_payment_days": int(supplier_payment_days), "net_financing_days": net_fin_days, "cash_before_delivery_ht": full_cost},
        "preparation_effort_jh": prep_days,
        "daily_rate": tjm,
        "preparation_cost": prep_cost,
        "expected_contribution": contrib,
        "win_probability": round(p0, 3),
        "expected_value": ev,
        "break_even_win_probability": breakeven_p,
        "maximum_preparation_effort": round((p0 * contrib) / tjm, 2) if (tjm > 0 and contrib > 0) else 0.0,
    }
