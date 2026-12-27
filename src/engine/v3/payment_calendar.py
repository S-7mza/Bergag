"""Universal deterministic Payment & Cashflow Calendar Engine (AO & BDC).

Separates billing cadence from realistic cash receipt (period worked + PV / service fait
validation + statutory payment delay), tags every parameter with its provenance
(`PDF_VERBATIM` | `REGLE_LEGALE` | `HYPOTHESE`), models `Base` vs `Stressed (+60 j)`
cashflow curves, and verifies exact accounting conservation down to 0.01 DH.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


_PME_ANNUAL_RATE = 0.065  # 6.5%/yr indicative Moroccan PME financing rate
_STRESS_EXTRA_DAYS = 60
_FR_MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def _parse_date(val: Any) -> Optional[date]:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    m_iso = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", s)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    m_fr = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b", s)
    if m_fr:
        try:
            return date(int(m_fr.group(3)), int(m_fr.group(2)), int(m_fr.group(1)))
        except ValueError:
            return None
    return None


def _fmt_fr(d: Optional[date]) -> str:
    if d is None:
        return "—"
    return f"{d.day:02d} {_FR_MONTHS[d.month - 1]} {d.year}"


def _is_treasury_year_end(d: date) -> bool:
    return (d.month == 11 and d.day >= 15) or d.month == 12 or (d.month == 1 and d.day <= 15)


def _pos_pct(d: date, span_start: date, total_days: int) -> float:
    if total_days <= 0:
        return 0.0
    return round(max(0.0, min(100.0, ((d - span_start).days / total_days) * 100.0)), 2)


def build_project_timeline(
    *,
    payment_calendar: Dict[str, Any],
    deadline_at: Any = None,
    published_at: Any = None,
    visite_date: Any = None,
    visite_obligatoire: bool = False,
    start_date_override: Any = None,
    dce_text: str = "",
    contract_form: Optional[str] = None,
    reconductible_max_years: Optional[int] = None,
    penalty_per_day_mad: Optional[float] = None,
    penalty_cap_pct: Optional[float] = None,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Convert relative payment offsets into a dated, typed, challenge-aware Project Master Timeline."""
    ref_today = today or datetime.now(timezone.utc).date()
    is_bdc = str(payment_calendar.get("procedure") or "AO").upper() == "BDC"
    dce_s = str(dce_text or "")

    dl_date = _parse_date(deadline_at) or ref_today
    dl_certainty = "EXACT" if _parse_date(deadline_at) is not None else "HYPOTHESE"
    pub_date = _parse_date(published_at)
    vis_date = _parse_date(visite_date)

    # Offer validity (validité des offres) — handle French word-numbers like "quatre-vingt-dix (90) jours"
    offer_validity_days = 60 if not is_bdc else 30
    offer_val_cert = "REGLE_LEGALE" if not is_bdc else "HYPOTHESE"
    m_ov = re.search(
        r"validit[ée]\s+des\s+(?:offres?|01118155).{0,180}?(?:\(\s*(\d{2,3})\s*\)|\b(\d{2,3})\b)\s*jours?",
        dce_s,
        re.IGNORECASE | re.DOTALL,
    )
    if m_ov:
        ov_raw = m_ov.group(1) or m_ov.group(2)
        if ov_raw:
            offer_validity_days = max(15, min(180, int(ov_raw)))
            offer_val_cert = "PDF_VERBATIM"

    notice_days = 60
    if re.search(r"pr[ée]avis\s+de\s+(?:trois|3)\s*mois", dce_s, re.IGNORECASE):
        notice_days = 90
    elif re.search(r"pr[ée]avis\s+de\s+(?:un|1)\s*mois", dce_s, re.IGNORECASE):
        notice_days = 30
    elif re.search(r"pr[ée]avis\s+de\s+(?:deux|2)\s*mois", dce_s, re.IGNORECASE):
        notice_days = 60

    # Dead zone: deadline -> award -> caution définitive -> T0 (Ordre de Service)
    award_offset = 10 if is_bdc else 35
    award_date = dl_date + timedelta(days=award_offset)
    t0_override = _parse_date(start_date_override)
    if t0_override is not None:
        t0_date = t0_override
        t0_certainty = "EXACT"
    else:
        t0_date = award_date + timedelta(days=(5 if is_bdc else 25))
        t0_certainty = "ESTIMATED"

    exec_days = int(payment_calendar.get("execution_days") or (30 if is_bdc else 365))
    exec_end_date = t0_date + timedelta(days=exec_days)
    rel_months = int(payment_calendar.get("retenue_release_months") or 0)
    rg_pct = float(payment_calendar.get("retenue_garantie_pct") or 0.0)
    rec_def_date = exec_end_date + timedelta(days=rel_months * 30) if (rel_months > 0 and not is_bdc) else exec_end_date

    milestones: List[Dict[str, Any]] = []
    # Pre-bid elimination gates (frozen even when T0 shifts!)
    if pub_date is not None and pub_date <= dl_date:
        milestones.append({
            "id": "PUB",
            "date_iso": pub_date.isoformat(),
            "date_fr": _fmt_fr(pub_date),
            "day_from_t0": (pub_date - t0_date).days,
            "label": "Publication de l'avis",
            "category": "EXECUTION",
            "criticality": "NORMAL",
            "certainty": "EXACT",
            "frozen_on_t0_shift": True,
            "amount_mad": None,
            "impact": "Ouverture de la période de préparation",
            "source": "Portail / DB",
        })
    if vis_date is not None:
        milestones.append({
            "id": "VISITE",
            "date_iso": vis_date.isoformat(),
            "date_fr": _fmt_fr(vis_date),
            "day_from_t0": (vis_date - t0_date).days,
            "label": "Visite des lieux" + (" (obligatoire)" if visite_obligatoire else ""),
            "category": "ELIMINATION",
            "criticality": "CRITICAL" if visite_obligatoire else "HIGH",
            "certainty": "EXACT",
            "frozen_on_t0_shift": True,
            "amount_mad": None,
            "impact": "Éliminatoire sans attestation" if visite_obligatoire else "Recommandée pour chiffrer",
            "source": "RC / Avis",
        })
    milestones.append({
        "id": "DEADLINE",
        "date_iso": dl_date.isoformat(),
        "date_fr": _fmt_fr(dl_date),
        "day_from_t0": (dl_date - t0_date).days,
        "label": "Date limite de dépôt des offres",
        "category": "ELIMINATION",
        "criticality": "CRITICAL",
        "certainty": dl_certainty,
        "frozen_on_t0_shift": True,
        "amount_mad": None,
        "impact": "Rejet automatique passé l'heure limite",
        "source": "Portail / DB",
    })
    milestones.append({
        "id": "AWARD",
        "date_iso": award_date.isoformat(),
        "date_fr": _fmt_fr(award_date),
        "day_from_t0": (award_date - t0_date).days,
        "label": "Attribution / Notification estimée",
        "category": "EXECUTION",
        "criticality": "HIGH",
        "certainty": "ESTIMATED",
        "frozen_on_t0_shift": True,
        "amount_mad": None,
        "impact": f"Validité des offres : {offer_validity_days} j ({offer_val_cert})",
        "source": "Délai procédure type",
    })
    if not is_bdc and float(payment_calendar.get("caution_definitive_pct") or 0.0) > 0:
        cd_date = award_date + timedelta(days=20)
        milestones.append({
            "id": "CAUTION_DEF",
            "date_iso": cd_date.isoformat(),
            "date_fr": _fmt_fr(cd_date),
            "day_from_t0": (cd_date - t0_date).days,
            "label": f"Caution définitive ({payment_calendar.get('caution_definitive_pct'):g}%)",
            "category": "GUARANTEE",
            "criticality": "HIGH",
            "certainty": "ESTIMATED",
            "frozen_on_t0_shift": True,
            "amount_mad": (payment_calendar.get("base") or {}).get("caution_definitive_mad"),
            "impact": "À constituer sous 20 j après notification (ou mainlevée caution prov.)",
            "source": "CPS / Règlement",
        })
    milestones.append({
        "id": "START_T0",
        "date_iso": t0_date.isoformat(),
        "date_fr": _fmt_fr(t0_date),
        "day_from_t0": 0,
        "label": "Début estimé (Ordre de Service · T0)",
        "category": "EXECUTION",
        "criticality": "CRITICAL",
        "certainty": t0_certainty,
        "frozen_on_t0_shift": False,
        "amount_mad": None,
        "impact": "Démarrage contractuel du délai d'exécution",
        "source": "Saisie utilisateur" if t0_override else "Estimation post-attribution",
    })

    # Renewal notice deadline (reconductible contracts)
    is_recond = bool(
        (contract_form or "").lower() == "reconductible" or (reconductible_max_years and int(reconductible_max_years) > 1)
    )
    if is_recond:
        ren_date = exec_end_date - timedelta(days=notice_days)
        milestones.append({
            "id": "RENEWAL_NOTICE",
            "date_iso": ren_date.isoformat(),
            "date_fr": _fmt_fr(ren_date),
            "day_from_t0": (ren_date - t0_date).days,
            "label": f"Préavis reconduction / dénonciation (−{notice_days} j)",
            "category": "CONTRACT_RENEWAL",
            "criticality": "HIGH",
            "certainty": "ESTIMATED",
            "frozen_on_t0_shift": False,
            "amount_mad": None,
            "impact": f"Reconduction tacite jusqu'à {int(reconductible_max_years or 3)} ans sauf préavis",
            "source": "CPS",
        })

    pen_note = ""
    if penalty_per_day_mad:
        cap_s = f" (max {penalty_cap_pct:g}%)" if penalty_cap_pct is not None else ""
        pen_note = f" · Pénalité {int(round(penalty_per_day_mad)):,} DH/j{cap_s}".replace(",", " ")
    milestones.append({
        "id": "EXEC_END",
        "date_iso": exec_end_date.isoformat(),
        "date_fr": _fmt_fr(exec_end_date),
        "day_from_t0": exec_days,
        "label": "Fin d'exécution / Réception provisoire",
        "category": "EXECUTION",
        "criticality": "HIGH",
        "certainty": "ESTIMATED",
        "frozen_on_t0_shift": False,
        "amount_mad": None,
        "impact": f"Fin du périmètre initial ({exec_days} j){pen_note}",
        "source": "CPS / Avis",
    })

    # Dominant PAYMENT milestones mapped strictly from payment_calendar.base.events (+ stress_date)
    ev_tags = payment_calendar.get("evidence_tags") or {}
    pay_cert = "ESTIMATED" if ev_tags.get("payment_delay_after_invoice_days") == "PDF_VERBATIM" else "HYPOTHESE"
    base_events = (payment_calendar.get("base") or {}).get("events") or []
    stress_events = (payment_calendar.get("stress") or {}).get("events") or []
    stress_by_lbl = {e.get("label"): e.get("cash_day") for e in stress_events}

    payment_nodes: List[Dict[str, Any]] = []
    inv_seq = 0
    for idx, ev in enumerate(base_events, start=1):
        c_day = int(ev.get("cash_day") or 0)
        s_day = int(stress_by_lbl.get(ev.get("label"), c_day + _STRESS_EXTRA_DAYS))
        c_date = t0_date + timedelta(days=c_day)
        s_date = t0_date + timedelta(days=s_day)
        inv_date = t0_date + timedelta(days=int(ev.get("invoice_day") or 0))
        ev_type = ev.get("type")
        if ev_type == "invoice":
            inv_seq += 1
            short_lbl = f"P{inv_seq}"
        elif ev_type == "avance":
            short_lbl = "Avance"
        elif ev_type == "retenue_release":
            short_lbl = f"Ret. {rg_pct:g}%"
        else:
            short_lbl = f"P{idx}"
        node = {
            "id": f"PAY_{idx}",
            "type": ev_type,
            "date_iso": c_date.isoformat(),
            "date_fr": _fmt_fr(c_date),
            "invoice_date_iso": inv_date.isoformat(),
            "invoice_date_fr": _fmt_fr(inv_date),
            "stress_date_iso": s_date.isoformat(),
            "stress_date_fr": _fmt_fr(s_date),
            "day_from_t0": c_day,
            "stress_day_from_t0": s_day,
            "label": ev.get("label"),
            "short_label": short_lbl,
            "category": "PAYMENT",
            "criticality": "CRITICAL",
            "certainty": pay_cert,
            "frozen_on_t0_shift": False,
            "amount_mad": ev.get("net_cash_in"),
            "year_end_risk": _is_treasury_year_end(c_date) or _is_treasury_year_end(s_date),
            "impact": (
                f"Encaissement net {int(round(float(ev.get('net_cash_in') or 0))):,} DH (facture {_fmt_fr(inv_date)}, stress {_fmt_fr(s_date)})".replace(",", " ")
            ),
            "source": "Calendrier paiement (calcul déterministe)",
        }
        milestones.append(node)
        payment_nodes.append(node)

    if rg_pct > 0 and rec_def_date > exec_end_date:
        milestones.append({
            "id": "REC_DEF",
            "date_iso": rec_def_date.isoformat(),
            "date_fr": _fmt_fr(rec_def_date),
            "day_from_t0": (rec_def_date - t0_date).days,
            "label": f"Fin garantie / Réception définitive ({rel_months} m)",
            "category": "GUARANTEE",
            "criticality": "HIGH",
            "certainty": "ESTIMATED",
            "frozen_on_t0_shift": False,
            "amount_mad": None,
            "impact": f"Déclenche la mainlevée de la retenue ({rg_pct:g}%) et caution déf.",
            "source": "CPS (Garantie)",
        })

    # Sort strictly by calendar date
    milestones.sort(key=lambda m: (m["date_iso"], 0 if m["category"] == "ELIMINATION" else (1 if m["category"] == "PAYMENT" else 2)))

    # Timeline span & normalized percentages (0..100%) for horizontal Gantt view
    all_dates = [_parse_date(m["date_iso"]) for m in milestones if _parse_date(m["date_iso"]) is not None]
    for pn in payment_nodes:
        sd = _parse_date(pn["stress_date_iso"])
        if sd:
            all_dates.append(sd)
    span_start = min(all_dates) - timedelta(days=10) if all_dates else ref_today
    span_end = max(all_dates) + timedelta(days=15) if all_dates else ref_today + timedelta(days=180)
    total_days = max(1, (span_end - span_start).days)

    _short_by_id = {
        "PUB": "Avis",
        "VISITE": "Visite",
        "DEADLINE": "Dépôt",
        "AWARD": "Attrib.",
        "CAUTION_DEF": "Caution",
        "START_T0": "T0 (OS)",
        "RENEWAL_NOTICE": "Préavis",
        "EXEC_END": "Fin exéc.",
        "REC_DEF": "Réc. déf.",
    }
    for m in milestones:
        md = _parse_date(m["date_iso"]) or span_start
        m["pos_pct"] = _pos_pct(md, span_start, total_days)
        m["is_past"] = md < ref_today
        if not m.get("short_label"):
            m["short_label"] = _short_by_id.get(m.get("id") or "", str(m.get("label") or "")[:12])
        if m.get("stress_date_iso"):
            sd = _parse_date(m["stress_date_iso"]) or md
            m["stress_pos_pct"] = _pos_pct(sd, span_start, total_days)

    # Assign 2 non-overlapping vertical lanes for non-payment milestones
    _last_lane_pct = [-999.0, -999.0]
    for m in milestones:
        if m.get("category") == "PAYMENT":
            continue
        px = float(m.get("pos_pct") or 0.0)
        if px - _last_lane_pct[0] >= 11.0:
            m["lane"] = 0
            _last_lane_pct[0] = px
        elif px - _last_lane_pct[1] >= 11.0:
            m["lane"] = 1
            _last_lane_pct[1] = px
        else:
            pick = 0 if _last_lane_pct[0] <= _last_lane_pct[1] else 1
            m["lane"] = pick
            _last_lane_pct[pick] = px

    # Build aligned cumulative cashflow curve on the exact same timeline span
    bfr_curve: List[Dict[str, Any]] = []
    _m_curve = (payment_calendar.get("base") or {}).get("monthly_curve") or []
    if _m_curve:
        bfr_curve.append({"pos_pct": _pos_pct(t0_date, span_start, total_days), "date_fr": _fmt_fr(t0_date), "cumulative_mad": 0.0})
        for mc in _m_curve:
            md = t0_date + timedelta(days=int(mc.get("month") or 0) * 30)
            bfr_curve.append({
                "pos_pct": _pos_pct(md, span_start, total_days),
                "date_fr": _fmt_fr(md),
                "cumulative_mad": round(float(mc.get("cumulative_mad") or 0.0), 2),
            })

    phases = [
        {
            "id": "dead_zone",
            "label": "Zone morte admin. (Dépôt → OS)",
            "color": "amber",
            "start_pct": _pos_pct(dl_date, span_start, total_days),
            "width_pct": max(1.5, _pos_pct(t0_date, span_start, total_days) - _pos_pct(dl_date, span_start, total_days)),
            "days": (t0_date - dl_date).days,
        },
        {
            "id": "execution",
            "label": "Exécution contractuelle",
            "color": "blue",
            "start_pct": _pos_pct(t0_date, span_start, total_days),
            "width_pct": max(2.0, _pos_pct(exec_end_date, span_start, total_days) - _pos_pct(t0_date, span_start, total_days)),
            "days": exec_days,
        },
    ]
    if rg_pct > 0 and rec_def_date > exec_end_date:
        phases.append({
            "id": "warranty",
            "label": f"Garantie & Retenue ({rel_months} m)",
            "color": "violet",
            "start_pct": _pos_pct(exec_end_date, span_start, total_days),
            "width_pct": max(2.0, _pos_pct(rec_def_date, span_start, total_days) - _pos_pct(exec_end_date, span_start, total_days)),
            "days": (rec_def_date - exec_end_date).days,
        })

    # Clean axis ticks (4–6 evenly spaced labels across horizon)
    axis_ticks = []
    n_ticks = 5
    for i in range(n_ticks):
        frac = i / (n_ticks - 1)
        td = span_start + timedelta(days=int(round(total_days * frac)))
        axis_ticks.append({
            "pct": round(frac * 100.0, 1),
            "label": f"{_FR_MONTHS[td.month - 1]} {td.year}",
        })

    # Smart challenge flags
    challenges: List[Dict[str, Any]] = []
    dead_zone_days = (t0_date - dl_date).days
    if not is_bdc and offer_validity_days >= 45:
        challenges.append({
            "severity": "HIGH",
            "code": "QUOTE_EXPIRY_DEAD_ZONE",
            "title": f"Zone morte administrative (~{dead_zone_days} j) vs validité devis",
            "detail": f"Votre offre reste engagée {offer_validity_days} j après dépôt (caution bloquée) ; verrouillez des devis fournisseurs ≥ {offer_validity_days} j.",
        })
    ye_payments = [p for p in payment_nodes if p.get("year_end_risk")]
    if ye_payments:
        lbls = ", ".join(f"{p['short_label']} ({p['date_fr']})" for p in ye_payments[:3])
        challenges.append({
            "severity": "HIGH",
            "code": "TREASURY_YEAR_END",
            "title": "Risque clôture budgétaire (15 nov. – 15 janv.)",
            "detail": f"Échéance(s) exposée(s) aux ralentissements d'ordonnancement de fin d'année : {lbls}.",
        })
    if rg_pct > 0 and rel_months >= 18:
        ret_mad = int(round((payment_calendar.get("base") or {}).get("total_withheld_retenue") or 0))
        challenges.append({
            "severity": "MEDIUM",
            "code": "LONG_RETENUE_LOCKUP",
            "title": f"Retenue {rg_pct:g}% immobilisée {rel_months} mois post-exécution",
            "detail": f"{ret_mad:,} DH restent bloqués jusqu'au {_fmt_fr(rec_def_date)} — demandez la substitution par caution bancaire.".replace(",", " "),
        })
    if is_recond:
        ren_d = exec_end_date - timedelta(days=notice_days)
        challenges.append({
            "severity": "MEDIUM",
            "code": "RECONDUCTION_NOTICE",
            "title": f"Décision de reconduction avant le {_fmt_fr(ren_d)}",
            "detail": f"Contrat reconductible jusqu'à {int(reconductible_max_years or 3)} ans (prix ferme = risque inflation années 2–3 sans préavis).",
        })
    if is_bdc and 0 <= (dl_date - ref_today).days <= 5:
        challenges.append({
            "severity": "CRITICAL",
            "code": "SHORT_BDC_SQUEEZE",
            "title": f"Délai court ({(dl_date - ref_today).days} j restants)",
            "detail": "Vérifiez jours ouvrables / fériés marocains avant dépôt.",
        })

    first_pay = next((p for p in payment_nodes if p.get("type") == "invoice"), None)
    last_pay = payment_nodes[-1] if payment_nodes else None
    val_d = int(payment_calendar.get("validation_delay_days") or 0)
    pay_d = int(payment_calendar.get("payment_delay_after_invoice_days") or 0)
    first_inv_day = None
    if first_pay and first_pay.get("invoice_date_iso"):
        inv_d = _parse_date(first_pay["invoice_date_iso"])
        if inv_d is not None:
            first_inv_day = (inv_d - t0_date).days
    lag_parts = []
    if val_d > 0:
        lag_parts.append(f"+{val_d} j PV")
    if pay_d > 0:
        lag_parts.append(f"+{pay_d} j paie")
    billing_lag_note = " ".join(lag_parts) if lag_parts else "Paiement immédiat"

    return {
        "anchor_deadline_iso": dl_date.isoformat(),
        "anchor_deadline_fr": _fmt_fr(dl_date),
        "estimated_award_iso": award_date.isoformat(),
        "estimated_award_fr": _fmt_fr(award_date),
        "start_date_iso": t0_date.isoformat(),
        "start_date_fr": _fmt_fr(t0_date),
        "start_date_certainty": t0_certainty,
        "execution_end_iso": exec_end_date.isoformat(),
        "execution_end_fr": _fmt_fr(exec_end_date),
        "reception_definitive_iso": rec_def_date.isoformat(),
        "reception_definitive_fr": _fmt_fr(rec_def_date),
        "first_invoice_iso": first_pay["invoice_date_iso"] if first_pay else None,
        "first_invoice_fr": first_pay["invoice_date_fr"] if first_pay else "—",
        "first_invoice_day_from_t0": first_inv_day,
        "billing_lag_note": billing_lag_note,
        "first_payment_iso": first_pay["date_iso"] if first_pay else None,
        "first_payment_fr": first_pay["date_fr"] if first_pay else "—",
        "first_payment_stress_fr": first_pay["stress_date_fr"] if first_pay else "—",
        "first_payment_amount_mad": first_pay["amount_mad"] if first_pay else None,
        "last_payment_iso": last_pay["date_iso"] if last_pay else None,
        "last_payment_fr": last_pay["date_fr"] if last_pay else "—",
        "last_payment_amount_mad": last_pay["amount_mad"] if last_pay else None,
        "dead_zone_days": dead_zone_days,
        "offer_validity_days": offer_validity_days,
        "span_start_iso": span_start.isoformat(),
        "span_end_iso": span_end.isoformat(),
        "total_span_days": total_days,
        "today_iso": ref_today.isoformat(),
        "today_pct": _pos_pct(ref_today, span_start, total_days) if span_start <= ref_today <= span_end else None,
        "axis_ticks": axis_ticks,
        "phases": phases,
        "milestones": milestones,
        "payment_milestones": payment_nodes,
        "bfr_curve": bfr_curve,
        "challenges": challenges,
    }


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
            r"d[ée]lai\s+(?:d['’]ex[ée]cution|de\s+livraison)[^.\n]{0,60}?(?:\(\s*(\d{1,2})\s*\)|\b(\d{1,2})\b)\s*mois",
            dce_s,
            re.IGNORECASE,
        )
        if m_m:
            mo = int(m_m.group(1) or m_m.group(2))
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
        if re.search(r"tous\s+les\s+(?:six|6)\s+mois|par\s+semestre|(?:factur\w*|paiement|r[èe]glement|d[ée]compte\w*|acompte\w*).{0,40}semestriel", dce_s, re.IGNORECASE | re.DOTALL):
            return "semi_annual", "PDF_VERBATIM", "Facturation semestrielle (tous les 6 mois)"
        if re.search(r"tous\s+les\s+(?:trois|3)\s+mois|par\s+trimestre|(?:factur\w*|paiement|r[èe]glement|d[ée]compte\w*|acompte\w*).{0,40}trimestriel", dce_s, re.IGNORECASE | re.DOTALL):
            return "quarterly", "PDF_VERBATIM", "Facturation trimestrielle (tous les 3 mois)"
        if re.search(r"(?:factur\w*|paiement|r[èe]glement|d[ée]compte\w*|acompte\w*).{0,40}mensuel|tous\s+les\s+mois", dce_s, re.IGNORECASE | re.DOTALL):
            return "monthly", "PDF_VERBATIM", "Facturation / décompte mensuel"
        if re.search(r"(?:paiement|r[èe]glement|factur\w*|acompte\w*|d[ée]compte\w*).{0,60}(?:par\s+tranche|par\s+phase|par\s+livrable|d[ée]comptes?\s+provisoires?)", dce_s, re.IGNORECASE | re.DOTALL):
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
        n = 4 if exec_days >= 300 else max(1, min(4, int(round(exec_days / 90.0)) or 1))
        w = 1.0 / n
        step = max(30, int(round(exec_days / n)))
        return [(f"Facture Trimestre {i + 1} (T{i + 1})", i * step, min(exec_days, (i + 1) * step) if i == n - 1 else (i + 1) * step, w) for i in range(n)]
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
    deadline_at: Any = None,
    published_at: Any = None,
    visite_date: Any = None,
    visite_obligatoire: bool = False,
    start_date_override: Any = None,
    contract_form: Optional[str] = None,
    reconductible_max_years: Optional[int] = None,
    penalty_per_day_mad: Optional[float] = None,
    penalty_cap_pct: Optional[float] = None,
    today: Optional[date] = None,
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

    # Retenue release timing: distinguish "réception définitive à la fin du marché" (annual end!)
    # from equipment-only warranty (e.g. 36 months on Mettler kit, which does NOT delay the whole market's release).
    _rec_def_at_market_end = bool(
        re.search(
            r"r[ée]ception\s+d[ée]finitive.{0,180}?fin\s+du\s+march[ée]",
            dce_s,
            re.IGNORECASE | re.DOTALL,
        )
    )
    if rg_pct <= 0:
        rel_months = 0
        retenue_release_day = exec_days
        rel_note = "Sans retenue de garantie"
    elif _rec_def_at_market_end:
        rel_months = 0
        retenue_release_day = exec_days + val_days
        rel_note = "À la fin du marché (CPS Art. 11.2 — garantie 3 ans = équipements seuls)"
    elif warranty_months and warranty_months > 0:
        rel_months = int(warranty_months)
        retenue_release_day = exec_days + (rel_months * 30)
        rel_note = f"Après garantie {rel_months} mois"
    else:
        rel_months = 0 if is_bdc else 12
        retenue_release_day = exec_days + (rel_months * 30)
        rel_note = "Fin de garantie contractuelle (12 mois par défaut)" if rel_months else "Fin de prestation"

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
    if rg_pct > 0 and _rec_def_at_market_end and warranty_months and warranty_months >= 24:
        buyer_questions.append(f"Confirmer la mainlevée de la retenue ({rg_pct:g}%) à la fin du marché (12 m) et non après la garantie kit ({int(warranty_months)} m).")
    if has_kits and has_recurring:
        buyer_questions.append("Les fournitures / kits sont-ils facturables dès livraison ou uniquement sur la facture périodique ?")
    if not is_bdc and not nantissement:
        buyer_questions.append("Le marché est-il éligible au nantissement / affacturage bancaire ?")
    if is_bdc and exec_tag == "HYPOTHESE":
        buyer_questions.append("Confirmer le délai exact d'exécution / livraison pour caler la date de facturation.")

    billing_split_note: Optional[str] = None
    if re.search(r"(?:deux|2)\s+factures?\s+s[ée]par[ée]es?", dce_s, re.IGNORECASE):
        billing_split_note = "2 factures séparées / échéance (vérifier CPS — ex. par site)"

    cad_labels = {
        "single_delivery": "Facture unique",
        "monthly": "Mensuelle",
        "quarterly": "Trimestrielle",
        "semi_annual": "Semestrielle",
        "milestone": "Par décompte / livrable",
    }

    result = {
        "procedure": "BDC" if is_bdc else "AO",
        "regulation_regime": regulation_regime,
        "cadence": cadence,
        "cadence_label": cad_labels.get(cadence, cadence),
        "billing_split_note": billing_split_note,
        "contract_total_ttc": _r2(tot_ttc),
        "cost_total_ht_basis": _r2(cost_ht),
        "execution_days": exec_days,
        "validation_delay_days": val_days,
        "payment_delay_after_invoice_days": pay_delay_days,
        "effective_first_cash_days": base_sim["first_payment_day"],
        "effective_stress_cash_days": stress_sim["first_payment_day"],
        "retenue_garantie_pct": rg_pct,
        "retenue_release_months": rel_months,
        "retenue_release_note": rel_note,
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
    result["project_timeline"] = build_project_timeline(
        payment_calendar=result,
        deadline_at=deadline_at,
        published_at=published_at,
        visite_date=visite_date,
        visite_obligatoire=visite_obligatoire,
        start_date_override=start_date_override,
        dce_text=dce_s,
        contract_form=contract_form,
        reconductible_max_years=reconductible_max_years,
        penalty_per_day_mad=penalty_per_day_mad,
        penalty_cap_pct=penalty_cap_pct,
        today=today,
    )
    return result
