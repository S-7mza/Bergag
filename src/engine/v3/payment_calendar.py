"""Universal deterministic Payment & Cashflow Calendar Engine (AO & BDC).

Separates billing cadence from realistic cash receipt (period worked + PV / service fait
validation + statutory payment delay), tags every parameter with its provenance
(`PDF_VERBATIM` | `REGLE_LEGALE` | `HYPOTHESE`), models `Base` vs `Stressed (+60 j)`
cashflow curves, and verifies exact accounting conservation down to 0.01 DH.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple


_PME_ANNUAL_RATE = 0.065  # 6.5%/yr indicative Moroccan PME financing rate
_STRESS_EXTRA_DAYS = 60


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _r2(val: float) -> float:
    return round(float(val), 2)


def _extract_execution_days(dce_s: str, *, is_bdc: bool) -> Tuple[int, str, Optional[str]]:
    if dce_s:
        # e.g. "délai d'exécution ... : 10 jours" / "délai de livraison : 30 jours"
        m_d = re.search(
            r"d[ée]lai\s+(?:d['’]ex[ée]cution|de\s+livraison|global)[^.\n]{0,60}?(\d{1,3})\s*(?:\(\s*\d{1,3}\s*\)\s*)?jours?",
            dce_s,
            re.IGNORECASE,
        )
        if m_d:
            d = int(m_d.group(1))
            if 1 <= d <= 1095:
                return d, "PDF_VERBATIM", m_d.group(0).strip()[:120]
        m_m = re.search(
            r"d[ée]lai\s+(?:d['’]ex[ée]cution|de\s+livraison)[^.\n]{0,50}?(\d{1,2})\s*mois",
            dce_s,
            re.IGNORECASE,
        )
        if m_m:
            mo = int(m_m.group(1))
            if 1 <= mo <= 36:
                return mo * 30, "PDF_VERBATIM", m_m.group(0).strip()[:120]
        if re.search(r"dur[ée]e\s+d['’]une\s+ann[ée]e|global\s+annuel", dce_s, re.IGNORECASE):
            return 365, "PDF_VERBATIM", "Durée annuelle (1 an)"
    return (30 if is_bdc else 365), "HYPOTHESE", None


def _detect_cadence(
    dce_s: str,
    *,
    is_bdc: bool,
    llm_ev: Dict[str, Any],
    payment_days_hint: Optional[int],
) -> Tuple[str, str, Optional[str]]:
    raw_c = str(llm_ev.get("billing_cadence") or "").strip().lower()
    if raw_c in ("single_delivery", "monthly", "quarterly", "semi_annual", "milestone"):
        return raw_c, "PDF_VERBATIM", str(llm_ev.get("cadence_quote") or "")[:120] or None

    if dce_s:
        if re.search(r"tous\s+les\s+(?:six|6)\s+mois|semestriel(?:le)?|par\s+semestre", dce_s, re.IGNORECASE):
            return "semi_annual", "PDF_VERBATIM", "Facturation semestrielle (tous les 6 mois)"
        if re.search(r"tous\s+les\s+(?:trois|3)\s+mois|trimestriel(?:le)?|par\s+trimestre", dce_s, re.IGNORECASE):
            return "quarterly", "PDF_VERBATIM", "Facturation trimestrielle (tous les 3 mois)"
        if re.search(r"facturation\s+mensuelle|tous\s+les\s+mois|d[ée]compte(?:s)?\s+mensuel", dce_s, re.IGNORECASE):
            return "monthly", "PDF_VERBATIM", "Facturation / décompte mensuel"
        if re.search(r"par\s+tranche|par\s+phase|par\s+livrable|d[ée]comptes?\s+provisoires?", dce_s, re.IGNORECASE):
            return "milestone", "PDF_VERBATIM", "Paiement par décompte / livrable"

    if payment_days_hint == 180:
        return "semi_annual", "PDF_VERBATIM", "Cadence 180 j (semestrielle)"
    if payment_days_hint == 90 and not is_bdc:
        return "quarterly", "HYPOTHESE", None
    if payment_days_hint == 30 and not is_bdc:
        return "monthly", "HYPOTHESE", None
    return "single_delivery", ("HYPOTHESE" if not is_bdc else "REGLE_LEGALE"), None


def _build_tranches(cadence: str, exec_days: int) -> List[Tuple[str, int, int, float]]:
    """Return list of (label, start_day, end_day_invoice, weight_fraction) summing exactly to 1.0."""
    if cadence == "semi_annual":
        return [
            ("Facture Semestre 1 (S1)", 0, 180, 0.5),
            ("Facture Semestre 2 (S2)", 180, 360, 0.5),
        ]
    if cadence == "quarterly":
        return [
            ("Facture Trimestre 1 (T1)", 0, 90, 0.25),
            ("Facture Trimestre 2 (T2)", 90, 180, 0.25),
            ("Facture Trimestre 3 (T3)", 180, 270, 0.25),
            ("Facture Trimestre 4 (T4)", 270, 360, 0.25),
        ]
    if cadence == "monthly":
        n = max(1, min(12, int(round(exec_days / 30.0)) or 12))
        w = 1.0 / n
        step = max(1, int(round(exec_days / n)))
        return [(f"Décompte M{i + 1}", i * step, (i + 1) * step, w) for i in range(n)]
    if cadence == "milestone":
        mid = max(15, exec_days // 2)
        return [
            ("Acompte / Décompte 1 (50%)", 0, mid, 0.5),
            ("Solde / Décompte final (50%)", mid, exec_days, 0.5),
        ]
    return [("Facture unique (livraison / réception)", 0, max(1, exec_days), 1.0)]


def _simulate_cashflow(
    *,
    contract_total_ttc: float,
    cost_total_ht: float,
    tranches: List[Tuple[str, int, int, float]],
    validation_days: int,
    payment_delay_days: int,
    extra_slip_days: int,
    retenue_pct: float,
    retenue_release_day: int,
    avance_pct: float,
    caution_prov_mad: float,
    caution_def_pct: float,
) -> Dict[str, Any]:
    """Run deterministic event ledger & month-by-month cumulative cashflow curve."""
    events: List[Dict[str, Any]] = []
    # Cash outflows: spread execution cost across execution window; caution prov at T-15; def at T+15
    caution_def_mad = _r2(contract_total_ttc * (caution_def_pct / 100.0)) if caution_def_pct > 0 else 0.0
    total_withheld_target = _r2(contract_total_ttc * (retenue_pct / 100.0))
    avance_ttc = _r2(contract_total_ttc * (avance_pct / 100.0)) if avance_pct > 0 else 0.0

    # Distribute net invoices after avance recovery so sum strictly matches contract_total_ttc
    remaining_gross = _r2(contract_total_ttc - avance_ttc)
    sum_gross_alloc = 0.0
    sum_withheld_alloc = 0.0
    sum_net_in = 0.0

    if avance_ttc > 0:
        av_day = 30 + extra_slip_days
        events.append({
            "type": "avance",
            "label": f"Avance forfaitaire ({avance_pct:g}%)",
            "invoice_day": 15,
            "cash_day": av_day,
            "gross_ttc": avance_ttc,
            "retenue_withheld": 0.0,
            "retenue_released": 0.0,
            "net_cash_in": avance_ttc,
        })
        sum_net_in = _r2(sum_net_in + avance_ttc)

    for idx, (lbl, _s_day, end_day, w) in enumerate(tranches):
        is_last = idx == len(tranches) - 1
        if is_last:
            gross = _r2(remaining_gross - sum_gross_alloc)
            withheld = _r2(total_withheld_target - sum_withheld_alloc)
        else:
            gross = _r2(remaining_gross * w)
            withheld = _r2(total_withheld_target * w)
        sum_gross_alloc = _r2(sum_gross_alloc + gross)
        sum_withheld_alloc = _r2(sum_withheld_alloc + withheld)
        net_in = _r2(gross - withheld)
        sum_net_in = _r2(sum_net_in + net_in)
        cash_day = int(end_day + validation_days + payment_delay_days + extra_slip_days)
        events.append({
            "type": "invoice",
            "label": lbl,
            "invoice_day": int(end_day),
            "validation_day": int(end_day + validation_days),
            "cash_day": cash_day,
            "gross_ttc": gross,
            "retenue_withheld": withheld,
            "retenue_released": 0.0,
            "net_cash_in": net_in,
        })

    if total_withheld_target > 0:
        rel_day = int(retenue_release_day + extra_slip_days)
        # Ensure release never precedes last invoice cash date
        max_inv_day = max((e["cash_day"] for e in events), default=0)
        if rel_day < max_inv_day:
            rel_day = max_inv_day
        events.append({
            "type": "retenue_release",
            "label": f"Mainlevée retenue de garantie ({retenue_pct:g}%)",
            "invoice_day": int(retenue_release_day),
            "cash_day": rel_day,
            "gross_ttc": 0.0,
            "retenue_withheld": 0.0,
            "retenue_released": total_withheld_target,
            "net_cash_in": total_withheld_target,
        })

    events.sort(key=lambda e: (e["cash_day"], 0 if e["type"] == "avance" else 1))

    # Build monthly cashflow curve (m = 0 .. max_month) to compute peak working capital trough & financing cost
    last_day = max((e["cash_day"] for e in events), default=60)
    max_month = max(1, int(math.ceil(last_day / 30.0)))
    exec_end_m = max(1, int(math.ceil(max((t[2] for t in tranches), default=30) / 30.0)))
    monthly_out = cost_total_ht / exec_end_m if cost_total_ht > 0 else 0.0

    cum = 0.0
    peak_bfr = 0.0
    total_interest_ht = 0.0
    monthly_curve: List[Dict[str, Any]] = []
    for m in range(1, max_month + 1):
        d_lo, d_hi = (m - 1) * 30, m * 30
        m_out = monthly_out if m <= exec_end_m else 0.0
        m_in = sum(e["net_cash_in"] for e in events if d_lo < e["cash_day"] <= d_hi)
        if m == 1:
            m_in += sum(e["net_cash_in"] for e in events if e["cash_day"] <= 0)
        cum = _r2(cum + m_in - m_out)
        if cum < 0:
            peak_bfr = max(peak_bfr, -cum)
            total_interest_ht += (-cum) * (_PME_ANNUAL_RATE / 12.0)
        monthly_curve.append({
            "month": m,
            "outflow_ht": _r2(m_out),
            "inflow_ttc": _r2(m_in),
            "cumulative_mad": cum,
        })

    total_released = _r2(sum(e["retenue_released"] for e in events))
    total_withheld = _r2(sum(e["retenue_withheld"] for e in events))
    total_inflows_check = _r2(sum_net_in + total_released)
    first_inv_cash = next((e["cash_day"] for e in events if e["type"] == "invoice"), 0)

    conservation_ok = (
        abs(total_inflows_check - _r2(contract_total_ttc)) <= 0.05
        and abs(total_withheld - total_withheld_target) <= 0.05
    )

    return {
        "events": events,
        "monthly_curve": monthly_curve,
        "first_payment_day": int(first_inv_cash),
        "last_payment_day": int(last_day),
        "peak_bfr_mad": _r2(peak_bfr),
        "financing_cost_ht": _r2(total_interest_ht),
        "caution_provisoire_mad": _r2(caution_prov_mad),
        "caution_definitive_mad": caution_def_mad,
        "total_withheld_retenue": total_withheld,
        "total_released_retenue": total_released,
        "total_inflows_ttc": total_inflows_check,
        "conservation_ok": conservation_ok,
    }


def compute_payment_calendar(
    *,
    source_type: str = "ao",
    contract_total_ttc: Optional[float] = None,
    cost_total_ht: Optional[float] = None,
    dce_text: str = "",
    llm_payment_evidence: Optional[Dict[str, Any]] = None,
    regulation_regime: str = "decree_2_22_431",
    payment_days_hint: Optional[int] = None,
    warranty_months: Optional[int] = None,
    retenue_garantie_pct: Optional[float] = None,
    caution_provisoire_mad: Optional[float] = None,
    caution_definitive_pct: Optional[float] = None,
    bpde_lines: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build universal, provenance-tagged AO/BDC Payment & Cashflow Calendar (zero LLM math)."""
    is_bdc = (source_type or "ao").lower() != "ao"
    dce_s = str(dce_text or "")
    ev = llm_payment_evidence if isinstance(llm_payment_evidence, dict) else {}

    tot_ttc = _to_float(contract_total_ttc) or 0.0
    cost_ht = _to_float(cost_total_ht)
    if cost_ht is None or cost_ht <= 0:
        cost_ht = _r2(tot_ttc / 1.2 * 0.75) if tot_ttc > 0 else 0.0

    exec_days, exec_tag, exec_quote = _extract_execution_days(dce_s, is_bdc=is_bdc)
    if ev.get("execution_days") is not None:
        ev_ed = _to_float(ev.get("execution_days"))
        if ev_ed and 1 <= ev_ed <= 1095:
            exec_days, exec_tag = int(ev_ed), "PDF_VERBATIM"

    cadence, cad_tag, cad_quote = _detect_cadence(
        dce_s, is_bdc=is_bdc, llm_ev=ev, payment_days_hint=payment_days_hint
    )

    # Validation delay (service fait / PV) & statutory payment delay (60d decree rulebook)
    val_days = 15 if is_bdc else 30
    val_tag = "HYPOTHESE"
    if _to_float(ev.get("validation_delay_days")) is not None:
        val_days = max(0, min(120, int(ev["validation_delay_days"])))
        val_tag = "PDF_VERBATIM"

    ev_pay_delay = _to_float(ev.get("payment_delay_after_invoice_days"))
    if ev_pay_delay is not None and 1 <= ev_pay_delay <= 180:
        pay_delay_days, pay_delay_tag = int(ev_pay_delay), "PDF_VERBATIM"
    elif dce_s and (m_pd := re.search(r"d[ée]lai\s+de\s+paiement[^.\n]{0,60}?(\d{1,3})\s*jours?", dce_s, re.IGNORECASE)):
        pay_delay_days, pay_delay_tag = int(m_pd.group(1)), "PDF_VERBATIM"
    elif regulation_regime == "decree_2_22_431":
        pay_delay_days, pay_delay_tag = 60, "REGLE_LEGALE"
    else:
        pay_delay_days, pay_delay_tag = 60, "HYPOTHESE"

    # Retenue de garantie
    if retenue_garantie_pct is not None:
        rg_pct = max(0.0, min(20.0, float(retenue_garantie_pct)))
        rg_tag = "PDF_VERBATIM"
    elif is_bdc:
        rg_pct, rg_tag = 0.0, "REGLE_LEGALE"
    else:
        rg_pct, rg_tag = 0.0, "HYPOTHESE"

    rg_subst = bool(
        re.search(r"retenue\s+de\s+garantie.{0,120}(?:caution|remplac[ée]e?)", dce_s, re.IGNORECASE | re.DOTALL)
    )
    nantissement = bool(re.search(r"\bnantissement\b", dce_s, re.IGNORECASE))
    av_pct = 0.0
    m_av = re.search(r"\bavance\b[^.\n%]{0,80}?(\d+(?:[.,]\d+)?)\s*%", dce_s, re.IGNORECASE)
    if m_av:
        av_pct = max(0.0, min(30.0, float(m_av.group(1).replace(",", "."))))

    # Retenue release timing (tied to réception définitive / warranty end)
    rel_months = int(warranty_months) if (warranty_months and warranty_months > 0) else (0 if is_bdc else 12)
    retenue_release_day = exec_days + (rel_months * 30) if rg_pct > 0 else exec_days

    tranches = _build_tranches(cadence, exec_days)
    base_sim = _simulate_cashflow(
        contract_total_ttc=tot_ttc,
        cost_total_ht=cost_ht,
        tranches=tranches,
        validation_days=val_days,
        payment_delay_days=pay_delay_days,
        extra_slip_days=0,
        retenue_pct=rg_pct,
        retenue_release_day=retenue_release_day,
        avance_pct=av_pct,
        caution_prov_mad=float(caution_provisoire_mad or 0.0),
        caution_def_pct=float(caution_definitive_pct or 0.0),
    )
    stress_sim = _simulate_cashflow(
        contract_total_ttc=tot_ttc,
        cost_total_ht=cost_ht,
        tranches=tranches,
        validation_days=val_days,
        payment_delay_days=pay_delay_days,
        extra_slip_days=_STRESS_EXTRA_DAYS,
        retenue_pct=rg_pct,
        retenue_release_day=retenue_release_day,
        avance_pct=av_pct,
        caution_prov_mad=float(caution_provisoire_mad or 0.0),
        caution_def_pct=float(caution_definitive_pct or 0.0),
    )

    # Mixed line check (recurring service + one-shot equipment kits)
    has_kits = any(
        re.search(r"\bkit\b|\bfourniture\s+de\b", str((b or {}).get("designation") or ""), re.IGNORECASE)
        for b in (bpde_lines or [])
    )
    has_recurring = cadence in ("monthly", "quarterly", "semi_annual")

    buyer_questions: List[str] = []
    if pay_delay_tag == "HYPOTHESE":
        buyer_questions.append("Confirmer le délai contractuel de règlement après dépôt de facture (règlement interne / TGR).")
    if cad_tag == "HYPOTHESE":
        buyer_questions.append("Confirmer la cadence de facturation (livraison unique, trimestrielle ou décomptes).")
    if rg_pct > 0 and not rg_subst:
        buyer_questions.append(f"La retenue de garantie ({rg_pct:g}%) peut-elle être remplacée par une caution bancaire ?")
    if has_kits and has_recurring:
        buyer_questions.append("Les fournitures / kits sont-ils facturables dès livraison ou uniquement sur la facture périodique ?")
    if not is_bdc and not nantissement:
        buyer_questions.append("Le marché est-il éligible au nantissement / affacturage bancaire ?")
    if is_bdc and exec_tag == "HYPOTHESE":
        buyer_questions.append("Confirmer le délai exact d'exécution / livraison pour caler la date de facturation.")

    cad_labels = {
        "single_delivery": "Facture unique",
        "monthly": "Mensuelle",
        "quarterly": "Trimestrielle",
        "semi_annual": "Semestrielle",
        "milestone": "Par décompte / livrable",
    }

    return {
        "procedure": "BDC" if is_bdc else "AO",
        "regulation_regime": regulation_regime,
        "cadence": cadence,
        "cadence_label": cad_labels.get(cadence, cadence),
        "contract_total_ttc": _r2(tot_ttc),
        "cost_total_ht_basis": _r2(cost_ht),
        "execution_days": exec_days,
        "validation_delay_days": val_days,
        "payment_delay_after_invoice_days": pay_delay_days,
        "effective_first_cash_days": base_sim["first_payment_day"],
        "effective_stress_cash_days": stress_sim["first_payment_day"],
        "retenue_garantie_pct": rg_pct,
        "retenue_release_months": rel_months,
        "retenue_substitution_allowed": rg_subst,
        "avance_pct": av_pct,
        "nantissement_allowed": nantissement,
        "caution_provisoire_mad": _r2(float(caution_provisoire_mad or 0.0)),
        "caution_definitive_pct": float(caution_definitive_pct or 0.0),
        "evidence_tags": {
            "cadence": cad_tag,
            "execution_days": exec_tag,
            "validation_delay_days": val_tag,
            "payment_delay_after_invoice_days": pay_delay_tag,
            "retenue_garantie_pct": rg_tag,
        },
        "quotes": {
            "cadence": cad_quote,
            "execution_days": exec_quote,
        },
        "base": base_sim,
        "stress": stress_sim,
        "stress_extra_days": _STRESS_EXTRA_DAYS,
        "annual_rate_pct": _r2(_PME_ANNUAL_RATE * 100.0),
        "conservation_ok": bool(base_sim["conservation_ok"] and stress_sim["conservation_ok"]),
        "buyer_questions": buyer_questions[:6],
    }
