"""Single-pass deterministic reconciliation & invariant gate for Mostachar v3.0 reports.

Prevents split-brain drift across report sections after any document verification,
BPDE override, Stage 2 reprice, or full pipeline run (0 LLM calls).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _close(a: Any, b: Any, tol: float = 1.0) -> bool:
    fa, fb = _to_float(a), _to_float(b)
    if fa is None or fb is None:
        return fa is None and fb is None
    return abs(fa - fb) <= tol


def _is_bpde_resolved(pl: Dict[str, Any]) -> bool:
    lines = pl.get("bpde_lines") or []
    alerts = pl.get("bpde_missing_qty_alerts") or []
    return bool(lines) and not alerts and all(_to_float(b.get("qty")) is not None for b in lines if isinstance(b, dict))


def _strip_resolved_bpde(items: Any) -> List[Any]:
    if not isinstance(items, list):
        return []
    return [x for x in items if not re.match(r"^\s*bpde(?:\s+détaillé)?\s*$", str(x or ""), re.IGNORECASE)]


def _legal_basis_label(pl: Dict[str, Any]) -> Optional[str]:
    reg = str(pl.get("regulation_regime") or "").strip().lower()
    quote = str(pl.get("regulation_source_quote") or "").strip().rstrip(": ")
    if reg == "internal_sdl":
        lbl = f"Règlement interne SDL ({quote})" if quote else "Règlement interne SDL"
        return f"{lbl} — seuils {pl.get('abnormally_low_pct', -25):.0f}% / +{pl.get('excessive_high_pct', 20):.0f}% indicatifs (Décret 2-22-431)"
    if reg == "special_other":
        return f"Régime spécial ({quote})" if quote else "Régime spécial (vérifier règlement applicable)"
    if reg == "decree_2_22_431":
        return "Décret n° 2-22-431 relatif aux marchés publics"
    return None


def _build_contract_duration(pl: Dict[str, Any]) -> Optional[str]:
    scope = str(pl.get("estimation_scope") or "").lower()
    years = pl.get("reconductible_max_years")
    cform = str(pl.get("contract_form") or "").lower()
    parts: List[str] = []
    if scope == "annual":
        parts.append("1 an (base annuelle)")
    if years and (cform == "reconductible" or int(years) > 1):
        parts.append(f"reconductible jusqu'à {int(years)} ans")
    elif cform == "reconductible":
        parts.append("reconductible")
    return " · ".join(parts) if parts else None


def _build_guarantee_text(pl: Dict[str, Any]) -> Optional[str]:
    parts: List[str] = []
    if _to_float(pl.get("caution_provisoire_mad")):
        pct = f" ({pl['caution_pct_of_estimation']}%)" if pl.get("caution_pct_of_estimation") is not None else ""
        parts.append(f"Caution prov. {int(round(float(pl['caution_provisoire_mad']))):,} DH{pct}".replace(",", " "))
    if _to_float(pl.get("caution_definitive_pct")):
        parts.append(f"Caution déf. {pl['caution_definitive_pct']:g}%")
    if pl.get("retenue_garantie_pct") is not None:
        parts.append(f"Retenue garantie {pl['retenue_garantie_pct']:g}%")
    if _to_float(pl.get("warranty_months")):
        parts.append(f"Garantie technique {int(pl['warranty_months'])} mois")
    return " · ".join(parts) if parts else None


def _build_penalty_text(pl: Dict[str, Any]) -> Optional[str]:
    p_day = _to_float(pl.get("penalty_per_day_mad"))
    if p_day is None:
        return None
    cap = f" (plafonnée à {pl['penalty_cap_pct']:g}%)" if _to_float(pl.get("penalty_cap_pct")) is not None else ""
    return f"{int(round(p_day)):,} DH/jour calendaire{cap}".replace(",", " ")


def _award_mode_label(pl: Dict[str, Any]) -> Optional[str]:
    am = str(pl.get("award_mode") or "").lower()
    if am == "moins_disante":
        return "Moins-disante"
    if am == "mieux_disante":
        return "Mieux-disante"
    if am == "technical_financial_weighted":
        return "Pondérée technique / financière"
    return None


def reconcile_v3_report(
    report: Dict[str, Any],
    pricing_limits: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministically reconcile all cross-linked v3.0 report sections from canonical facts.

    Source-of-truth precedence:
      1. `pricing_limits` (verified BPDE overrides + deterministic CPS clauses + legal corridor)
      2. `commercial_analysis.recommended_price` (synced from complete BPDE rollup)
    Never mutates hard eligibility/visit blockers (e.g. mandatory site visit stays NO_GO).
    """
    rep = dict(report or {})
    pl = pricing_limits if isinstance(pricing_limits, dict) else rep.get("pricing_limits")
    if not isinstance(pl, dict):
        rep["analysis_integrity"] = {
            "invariants_ok": False,
            "contradictions": ["pricing_limits absent du rapport"],
            "reconciled": False,
        }
        return rep

    rep["pricing_limits"] = pl
    ca = dict(rep.get("commercial_analysis") or {})
    rec = dict(ca.get("recommended_price") or {})
    es = dict(rep.get("executive_summary") or {})
    opp = dict(rep.get("opportunity") or {})
    pc = dict(rep.get("procurement_compliance") or {})
    de = dict(rep.get("delivery_execution") or {})
    src = dict(rep.get("sourcing") or {})
    dec = dict(rep.get("decision") or {})
    elig = dict(rep.get("eligibility") or {})
    ap = dict(rep.get("action_plan") or {})

    bpde_resolved = _is_bpde_resolved(pl)
    bpde_lines = [b for b in (pl.get("bpde_lines") or []) if isinstance(b, dict)]
    rollup = pl.get("bpde_cost_rollup") if isinstance(pl.get("bpde_cost_rollup"), dict) else {}

    # 1. Sync opportunity metadata from verified pricing_limits / CPS clauses
    if _to_float(pl.get("estimation_mad_ttc")) is not None:
        opp["estimated_amount_ttc"] = round(float(pl["estimation_mad_ttc"]), 2)
    if _to_float(pl.get("estimation_mad_ht")) is not None:
        opp["estimated_amount_ht"] = round(float(pl["estimation_mad_ht"]), 2)
    if pl.get("payment_days") is not None:
        opp["payment_terms_days"] = int(pl["payment_days"])
    dur_txt = _build_contract_duration(pl)
    if dur_txt:
        opp["contract_duration"] = dur_txt
    guar_txt = _build_guarantee_text(pl)
    if guar_txt:
        opp["guarantee_conditions"] = guar_txt
    pen_txt = _build_penalty_text(pl)
    if pen_txt:
        opp["penalties"] = pen_txt
    leg_txt = _legal_basis_label(pl)
    if leg_txt:
        opp["legal_basis"] = leg_txt
    rep["opportunity"] = opp

    # 2. Sync procurement_compliance legal regime, award method & ceiling
    if leg_txt:
        pc["legal_framework"] = [leg_txt]
    am_lbl = _award_mode_label(pl)
    if am_lbl:
        pc["award_method"] = am_lbl
    if _to_float(pl.get("hard_ceiling_ttc")) is not None:
        pc["ceiling_ttc"] = round(float(pl["hard_ceiling_ttc"]), 2)
    rep["procurement_compliance"] = pc

    # 3. Sync executive_summary KPIs & missing-info list
    if _to_float(rec.get("selling_price_ht")) is not None:
        es["recommended_price_ht"] = round(float(rec["selling_price_ht"]), 2)
    if _to_float(rec.get("selling_price_ttc")) is not None:
        es["recommended_price_ttc"] = round(float(rec["selling_price_ttc"]), 2)
        es["estimated_contract_value"] = round(float(rec["selling_price_ttc"]), 2)
    if _to_float(rec.get("full_cost_ht")) is not None:
        es["estimated_full_cost"] = round(float(rec["full_cost_ht"]), 2)
    if _to_float(rec.get("margin_pct")) is not None:
        es["estimated_margin_pct"] = round(float(rec["margin_pct"]), 1)
    if _to_float(ca.get("expected_value")) is not None:
        es["expected_value"] = round(float(ca["expected_value"]), 2)
    if bpde_resolved:
        es["missing_critical_information"] = _strip_resolved_bpde(es.get("missing_critical_information"))
    rep["executive_summary"] = es

    # 4. Sync delivery_execution cashflow & resolved BPDE confirmations
    if _to_float(rec.get("full_cost_ht")) is not None:
        de["cash_before_delivery"] = round(float(rec["full_cost_ht"]), 2)
    if bpde_resolved:
        de["required_confirmations"] = _strip_resolved_bpde(de.get("required_confirmations"))
    rep["delivery_execution"] = de

    # 4b. Sync universal Payment & Cashflow Calendar summary into commercial_analysis.working_capital
    pcal = pl.get("payment_calendar") if isinstance(pl.get("payment_calendar"), dict) else None
    if pcal is not None:
        ca["payment_calendar"] = pcal
        wc = dict(ca.get("working_capital") or {})
        wc["effective_first_cash_days"] = pcal.get("effective_first_cash_days")
        wc["effective_stress_cash_days"] = pcal.get("effective_stress_cash_days")
        wc["peak_bfr_mad"] = (pcal.get("base") or {}).get("peak_bfr_mad")
        wc["stress_peak_bfr_mad"] = (pcal.get("stress") or {}).get("peak_bfr_mad")
        wc["financing_cost_ht"] = (pcal.get("base") or {}).get("financing_cost_ht")
        wc["stress_financing_cost_ht"] = (pcal.get("stress") or {}).get("financing_cost_ht")
        wc["cadence"] = pcal.get("cadence")
        ca["working_capital"] = wc
        rep["commercial_analysis"] = ca

    # 5. Sync sourcing queue from real unquoted BPDE lines (sorted by total exposure HT desc)
    if bpde_lines:
        unquoted = [
            b for b in bpde_lines
            if str(b.get("pu_source") or "").lower() != "manual_quote"
        ]
        unquoted.sort(key=lambda b: float(_to_float(b.get("line_total_ht")) or _to_float(b.get("pu_ht")) or 0.0), reverse=True)
        if not unquoted:
            src["sourcing_status"] = "QUOTED"
            src["critical_quotes_required"] = []
            src["supplier_strategy"] = "Toutes les lignes BPDE sont adossées à des devis fournisseurs."
        else:
            src["sourcing_status"] = "QUOTES_REQUIRED"
            src["critical_quotes_required"] = [
                {
                    "line_id": idx,
                    "ref": b.get("ref"),
                    "description": str(b.get("designation") or "")[:160],
                    "pack_unit": b.get("unit") or "U",
                    "quantity": b.get("qty"),
                    "pu_ht_likely": b.get("pu_ht"),
                    "total_likely_ht": b.get("line_total_ht"),
                    "source": b.get("pu_source") or b.get("verified_source") or "ai_estimate",
                    "needs_quote": True,
                    "cost_exposure_mad": b.get("line_total_ht"),
                }
                for idx, b in enumerate(unquoted, start=1)
            ]
            top_refs = ", ".join(str(b.get("ref") or "") for b in unquoted[:4] if b.get("ref"))
            src["supplier_strategy"] = (
                f"Obtenir {len(unquoted)} devis fournisseur(s) sur les lignes BPDE vérifiées"
                + (f" (priorité : {top_refs})." if top_refs else ".")
            )
        src["items"] = [
            {
                "ref": b.get("ref"),
                "designation": b.get("designation"),
                "unit": b.get("unit") or "U",
                "qty": b.get("qty"),
                "pu_ht": b.get("pu_ht"),
                "line_total_ht": b.get("line_total_ht"),
                "pu_source": b.get("pu_source") or "unpriced",
                "needs_quote": str(b.get("pu_source") or "").lower() != "manual_quote",
            }
            for b in bpde_lines
        ]
        rep["sourcing"] = src

        # Sync quote-count messaging in decision.conditions_to_go, eligibility, action_plan, executive_summary
        quote_msg = (
            f"Obtenir {len(unquoted)} devis fournisseur(s) sur les lignes BPDE vérifiées"
            + (f" (priorité : {', '.join(str(b.get('ref')) for b in unquoted[:3] if b.get('ref'))})." if unquoted else ".")
        )
        def _replace_quote_line(lst: Any) -> List[Any]:
            if not isinstance(lst, list):
                return []
            out: List[Any] = []
            replaced = False
            for item in lst:
                s = str(item or "")
                if re.search(r"obtenir\s+\d+\s+devis\s+fournisseur", s, re.IGNORECASE):
                    if unquoted and not replaced:
                        out.append(quote_msg)
                        replaced = True
                    continue
                out.append(item)
            if unquoted and not replaced and lst:
                out.insert(0, quote_msg)
            return out

        dec["conditions_to_go"] = _replace_quote_line(dec.get("conditions_to_go"))
        elig["eligibility_conditions"] = _replace_quote_line(elig.get("eligibility_conditions"))
        ap["before_internal_approval"] = _replace_quote_line(ap.get("before_internal_approval"))
        if re.search(r"obtenir\s+\d+\s+devis\s+fournisseur", str(ap.get("most_urgent_action") or ""), re.IGNORECASE):
            ap["most_urgent_action"] = quote_msg if unquoted else (
                (ap.get("before_internal_approval") or [None])[0] or "Valider le dossier de soumission."
            )
        es["next_three_actions"] = _replace_quote_line(es.get("next_three_actions"))[:3]
        rep["eligibility"] = elig
        rep["action_plan"] = ap
        rep["executive_summary"] = es

    # 6. ALWAYS regenerate price reason sentence from canonical price_object (Blueprint v3 B-6: NEVER freeze stale numbers!)
    sell_ttc = _to_float(rec.get("selling_price_ttc"))
    low_ttc = _to_float(pl.get("legal_low_ttc"))
    hi_ttc = _to_float(pl.get("hard_ceiling_ttc") or pl.get("legal_ceiling_ttc"))
    in_corridor = bool(sell_ttc is not None and low_ttc is not None and hi_ttc is not None and low_ttc <= sell_ttc <= hi_ttc)
    if isinstance(dec.get("reasons"), list):
        filtered_reasons = [
            r for r in dec["reasons"]
            if not re.search(
                r"[ée]cart\s+important\s+avec\s+l['’]estimation\s+mo|^prix\s+recommand[ée]\s*\(|anormalement\s+basse|offre\s+excessive",
                str(r or ""),
                re.IGNORECASE,
            )
        ]
        if sell_ttc is not None and sell_ttc > 0:
            sell_fmt = f"{int(round(sell_ttc)):,}".replace(",", " ")
            if rollup.get("complete"):
                basis_lbl = "devis vérifiés" if rollup.get("all_user_quoted") else "estimation IA BPDE à confirmer par devis"
            else:
                basis_lbl = "estimation indicative — devis requis"
            if in_corridor:
                filtered_reasons.append(f"Prix recommandé ({sell_fmt} DH TTC, {basis_lbl}) dans le corridor indicatif.")
            elif low_ttc is not None and sell_ttc < low_ttc:
                low_fmt = f"{int(round(low_ttc)):,}".replace(",", " ")
                filtered_reasons.append(
                    f"ALERTE Art. 44 : Prix recommandé ({sell_fmt} DH TTC, {basis_lbl}) sous le plancher ({low_fmt} DH TTC) — risque d'élimination pour offre anormalement basse."
                )
            elif hi_ttc is not None and sell_ttc > hi_ttc:
                hi_fmt = f"{int(round(hi_ttc)):,}".replace(",", " ")
                filtered_reasons.append(
                    f"ALERTE Art. 44 : Prix recommandé ({sell_fmt} DH TTC, {basis_lbl}) au-dessus du plafond ({hi_fmt} DH TTC) — risque d'élimination pour offre excessive."
                )
        dec["reasons"] = filtered_reasons

    # Sync dynamic condition count in one_sentence_recommendation (fixes 'lever 3 condition(s)' vs 2!)
    conds_now = dec.get("conditions_to_go") if isinstance(dec.get("conditions_to_go"), list) else []
    if dec.get("one_sentence_recommendation") and re.search(r"lever\s+\d+\s+condition\(s\)", str(dec["one_sentence_recommendation"]), re.IGNORECASE):
        dec["one_sentence_recommendation"] = re.sub(
            r"lever\s+\d+\s+condition\(s\)",
            f"lever {len(conds_now)} condition(s)",
            str(dec["one_sentence_recommendation"]),
            flags=re.IGNORECASE,
        )
    rep["decision"] = dec

    # 7. Run invariant check and stamp integrity metadata
    contradictions = validate_report_invariants(rep)
    rep["analysis_integrity"] = {
        "invariants_ok": len(contradictions) == 0,
        "contradictions": contradictions,
        "reconciled": True,
        "bpde_resolved": bpde_resolved,
        "price_basis": rec.get("basis") or ("AI_BPDE_ESTIMATE" if rollup.get("complete") else "LEGACY_STAGE2"),
    }
    return rep


def validate_report_invariants(report: Dict[str, Any]) -> List[str]:
    """Return list of cross-section contradictions inside a v3.0 report ([] means zero drift)."""
    issues: List[str] = []
    if not isinstance(report, dict):
        return ["report_not_dict"]

    pl = report.get("pricing_limits") if isinstance(report.get("pricing_limits"), dict) else {}
    ca = report.get("commercial_analysis") if isinstance(report.get("commercial_analysis"), dict) else {}
    rec = ca.get("recommended_price") if isinstance(ca.get("recommended_price"), dict) else {}
    es = report.get("executive_summary") if isinstance(report.get("executive_summary"), dict) else {}
    opp = report.get("opportunity") if isinstance(report.get("opportunity"), dict) else {}
    pc = report.get("procurement_compliance") if isinstance(report.get("procurement_compliance"), dict) else {}
    de = report.get("delivery_execution") if isinstance(report.get("delivery_execution"), dict) else {}
    src = report.get("sourcing") if isinstance(report.get("sourcing"), dict) else {}
    dec = report.get("decision") if isinstance(report.get("decision"), dict) else {}

    # Price / cost / EV consistency
    if rec.get("selling_price_ht") is not None and not _close(es.get("recommended_price_ht"), rec.get("selling_price_ht")):
        issues.append(f"price_ht_drift: executive_summary={es.get('recommended_price_ht')} vs commercial_analysis={rec.get('selling_price_ht')}")
    if rec.get("selling_price_ttc") is not None and not _close(es.get("recommended_price_ttc"), rec.get("selling_price_ttc")):
        issues.append(f"price_ttc_drift: executive_summary={es.get('recommended_price_ttc')} vs commercial_analysis={rec.get('selling_price_ttc')}")
    if rec.get("full_cost_ht") is not None and not _close(es.get("estimated_full_cost"), rec.get("full_cost_ht")):
        issues.append(f"full_cost_drift: executive_summary={es.get('estimated_full_cost')} vs commercial_analysis={rec.get('full_cost_ht')}")
    if ca.get("expected_value") is not None and not _close(es.get("expected_value"), ca.get("expected_value")):
        issues.append(f"ev_drift: executive_summary={es.get('expected_value')} vs commercial_analysis={ca.get('expected_value')}")
    if rec.get("full_cost_ht") is not None and not _close(de.get("cash_before_delivery"), rec.get("full_cost_ht")):
        issues.append(f"cash_drift: delivery_execution={de.get('cash_before_delivery')} vs commercial_analysis={rec.get('full_cost_ht')}")

    # Payment days & estimation consistency
    if pl.get("payment_days") is not None and opp.get("payment_terms_days") != int(pl["payment_days"]):
        issues.append(f"payment_days_drift: opportunity={opp.get('payment_terms_days')} vs pricing_limits={pl.get('payment_days')}")
    if _to_float(pl.get("estimation_mad_ttc")) is not None and not _close(opp.get("estimated_amount_ttc"), pl.get("estimation_mad_ttc")):
        issues.append(f"estimation_ttc_drift: opportunity={opp.get('estimated_amount_ttc')} vs pricing_limits={pl.get('estimation_mad_ttc')}")

    # Legal regime drift (internal_sdl must never show plain Decree 2-22-431 without SDL)
    if str(pl.get("regulation_regime") or "").lower() == "internal_sdl":
        if "sdl" not in str(opp.get("legal_basis") or "").lower():
            issues.append(f"legal_basis_drift: opportunity.legal_basis missing SDL ({opp.get('legal_basis')})")
        if not any("sdl" in str(x or "").lower() for x in (pc.get("legal_framework") or [])):
            issues.append("legal_framework_drift: procurement_compliance.legal_framework missing SDL")

    # Resolved BPDE must not linger in missing_critical_information / required_confirmations
    if _is_bpde_resolved(pl):
        if any(re.match(r"^\s*bpde\s*$", str(x or ""), re.IGNORECASE) for x in (es.get("missing_critical_information") or [])):
            issues.append("stale_bpde_missing_in_executive_summary")
        if any(re.match(r"^\s*bpde\s*$", str(x or ""), re.IGNORECASE) for x in (de.get("required_confirmations") or [])):
            issues.append("stale_bpde_missing_in_delivery_execution")

    # Sourcing quote count alignment with unquoted BPDE lines
    bpde_lines = [b for b in (pl.get("bpde_lines") or []) if isinstance(b, dict)]
    if bpde_lines:
        unquoted_cnt = sum(1 for b in bpde_lines if str(b.get("pu_source") or "").lower() != "manual_quote")
        crit_cnt = len(src.get("critical_quotes_required") or [])
        if crit_cnt != unquoted_cnt:
            issues.append(f"sourcing_count_drift: critical_quotes_required={crit_cnt} vs unquoted_bpde={unquoted_cnt}")

    # Ghost MO divergence reason & stale prose price detection + Art. 44 breach check (Blueprint v3 B-6)
    sell_ttc = _to_float(rec.get("selling_price_ttc"))
    low_ttc = _to_float(pl.get("legal_low_ttc"))
    hi_ttc = _to_float(pl.get("hard_ceiling_ttc") or pl.get("legal_ceiling_ttc"))
    if sell_ttc is not None and low_ttc is not None and hi_ttc is not None:
        if low_ttc <= sell_ttc <= hi_ttc:
            if any(re.search(r"[ée]cart\s+important\s+avec\s+l['’]estimation\s+mo", str(r or ""), re.IGNORECASE) for r in (dec.get("reasons") or [])):
                issues.append("ghost_mo_divergence_reason_in_decision")
        elif sell_ttc > 0 and sell_ttc < low_ttc:
            issues.append(f"art44_abnormally_low_breach: recommended={sell_ttc} < floor={low_ttc}")
        elif sell_ttc > hi_ttc:
            issues.append(f"art44_excessive_breach: recommended={sell_ttc} > ceiling={hi_ttc}")

    if sell_ttc is not None:
        for r in (dec.get("reasons") or []):
            m_pr = re.search(r"prix\s+recommand[ée]\s*\(\s*([\d\s\u00a0]+)\s*dh\s*ttc", str(r or ""), re.IGNORECASE)
            if m_pr:
                prose_val = _to_float(re.sub(r"[\s\u00a0]", "", m_pr.group(1)))
                if prose_val is not None and abs(prose_val - sell_ttc) > 5.0:
                    issues.append(f"prose_price_drift: decision.reasons={prose_val} vs recommended_price={sell_ttc}")

    conds_list = dec.get("conditions_to_go") if isinstance(dec.get("conditions_to_go"), list) else []
    m_cc = re.search(r"lever\s+(\d+)\s+condition\(s\)", str(dec.get("one_sentence_recommendation") or ""), re.IGNORECASE)
    if m_cc and int(m_cc.group(1)) != len(conds_list):
        issues.append(f"condition_count_drift: one_sentence={m_cc.group(1)} vs conditions_to_go={len(conds_list)}")

    # Payment calendar accounting conservation & cross-section parity
    pcal = pl.get("payment_calendar") if isinstance(pl.get("payment_calendar"), dict) else None
    if pcal is not None:
        if not bool(pcal.get("conservation_ok")):
            issues.append("payment_calendar_conservation_failed")
        ca_pcal = ca.get("payment_calendar") if isinstance(ca.get("payment_calendar"), dict) else None
        if ca_pcal is not None and not _close(
            (ca_pcal.get("base") or {}).get("peak_bfr_mad"),
            (pcal.get("base") or {}).get("peak_bfr_mad"),
        ):
            issues.append("payment_calendar_bfr_drift")

    # Closed blind spots: pricing_scenarios, cost_scenarios, grounded_cost & BFR parity
    gc = report.get("grounded_cost") if isinstance(report.get("grounded_cost"), dict) else {}
    rollup = pl.get("bpde_cost_rollup") if isinstance(pl.get("bpde_cost_rollup"), dict) else {}
    if rollup.get("complete") and rec.get("full_cost_ht") is not None:
        if gc.get("total_base_cost_ht") is not None and not _close(gc.get("total_base_cost_ht"), rec.get("full_cost_ht")):
            issues.append(f"grounded_cost_drift: grounded_cost={gc.get('total_base_cost_ht')} vs recommended_price.full_cost_ht={rec.get('full_cost_ht')}")
        for ps in (ca.get("pricing_scenarios") or []):
            if isinstance(ps, dict) and ps.get("full_cost_ht") is not None and not _close(ps.get("full_cost_ht"), rec.get("full_cost_ht")):
                issues.append(f"pricing_scenarios_drift: {ps.get('name')}={ps.get('full_cost_ht')} vs recommended_price.full_cost_ht={rec.get('full_cost_ht')}")
                break
        cs = ca.get("cost_scenarios") if isinstance(ca.get("cost_scenarios"), dict) else {}
        if isinstance(cs.get("likely"), dict) and cs["likely"].get("full_cost_ht") is not None and not _close(cs["likely"].get("full_cost_ht"), rec.get("full_cost_ht")):
            issues.append(f"cost_scenarios_likely_drift: {cs['likely'].get('full_cost_ht')} vs {rec.get('full_cost_ht')}")
        if pcal is not None:
            pcal_fin = _to_float((pcal.get("base") or {}).get("financing_cost_ht"))
            bfr_row = next((x for x in (ca.get("external_charges") or []) if isinstance(x, dict) and "bfr" in str(x.get("label") or "").lower()), None)
            if pcal_fin and bfr_row and not _close(bfr_row.get("amount_ht"), pcal_fin):
                issues.append(f"bfr_parity_drift: external_charges={bfr_row.get('amount_ht')} vs payment_calendar={pcal_fin}")
            pcal_tot = _to_float(pcal.get("contract_total_ttc"))
            if pcal_tot is not None and sell_ttc is not None and abs(pcal_tot - sell_ttc) > 1.0:
                issues.append(f"payment_calendar_total_drift: payment_calendar={pcal_tot} vs recommended_price={sell_ttc}")
        # Verify external_charges list sums to recommended_price.external_charges_ht
        ext_list = [x for x in (ca.get("external_charges") or []) if isinstance(x, dict) and x.get("amount_ht") is not None]
        if ext_list and rec.get("external_charges_ht") is not None:
            ext_sum = round(sum(float(_to_float(x.get("amount_ht")) or 0.0) for x in ext_list), 2)
            if not _close(ext_sum, rec.get("external_charges_ht")):
                issues.append(f"external_charges_sum_drift: sum(external_charges)={ext_sum} vs recommended_price={rec.get('external_charges_ht')}")

    # Verify hard_floor_ttc is never stale below economic_break_even_ttc when floor is reliable
    econ_be_ttc = _to_float(pl.get("economic_break_even_ttc"))
    hard_fl_ttc = _to_float(pl.get("hard_floor_ttc"))
    if bool(pl.get("economic_floor_reliable")) and econ_be_ttc is not None and hard_fl_ttc is not None:
        if hard_fl_ttc + 1.0 < econ_be_ttc:
            issues.append(f"hard_floor_drift: hard_floor_ttc={hard_fl_ttc} < economic_break_even_ttc={econ_be_ttc}")

    # Verify displayed bpde_lines sum matches bpde_cost_rollup.purchase_total_ht
    if bpde_lines and rollup.get("purchase_total_ht") is not None:
        bl_sum = round(sum(float(_to_float(b.get("line_total_ht")) or 0.0) for b in bpde_lines if b.get("line_total_ht") is not None), 2)
        if bl_sum > 0 and not _close(bl_sum, rollup.get("purchase_total_ht")):
            issues.append(f"bpde_rollup_sum_drift: sum(bpde_lines)={bl_sum} vs purchase_total_ht={rollup.get('purchase_total_ht')}")

    return issues


def detect_db_sync_suggestions(
    ao_detail: Optional[Any],
    report: Optional[Dict[str, Any]] = None,
    *,
    dce_text: str = "",
) -> List[Dict[str, Any]]:
    """Return high-precision DB-vs-DCE field corrections for explicit user confirmation (never auto-mutates DB)."""
    if ao_detail is None:
        return []
    rep = report if isinstance(report, dict) else {}
    pl = rep.get("pricing_limits") if isinstance(rep.get("pricing_limits"), dict) else {}
    dec = rep.get("decision") if isinstance(rep.get("decision"), dict) else {}
    opp = rep.get("opportunity") if isinstance(rep.get("opportunity"), dict) else {}
    suggestions: List[Dict[str, Any]] = []

    # 1. visite_obligatoire=False in DB vs explicitly mandatory in RC/Avis/blockers
    if not bool(getattr(ao_detail, "visite_obligatoire", False)):
        blocker_texts = " ".join(str((b or {}).get("detail") or "") for b in (dec.get("critical_blockers") or []) if isinstance(b, dict))
        clar_texts = " ".join(str(x or "") for x in (opp.get("clarifications_required") or []))
        lim_texts = " ".join(str(x or "") for x in (rep.get("analysis_limitations") or []))
        evidence_blob = f"{blocker_texts} {clar_texts} {lim_texts}"
        mandatory_in_report = bool(
            re.search(r"visite\s+des\s+lieux\s+obligatoire|visite_obligatoire\s*=\s*non", evidence_blob, re.IGNORECASE)
        )
        mandatory_in_dce = bool(
            dce_text and re.search(r"visite\s+des\s+lieux\s+(?:est\s+)?obligatoire|attestation\s+de\s+visite\s+des\s+lieux", dce_text, re.IGNORECASE)
        )
        if mandatory_in_report or mandatory_in_dce:
            v_date = getattr(ao_detail, "visite_date", None)
            suggestions.append({
                "field": "visite_obligatoire",
                "label": "Visite des lieux obligatoire",
                "current_value": False,
                "suggested_value": True,
                "current_display": "Non",
                "suggested_display": "Oui" + (f" ({v_date})" if v_date else ""),
                "reason": "Le RC/Avis exige une attestation de visite des lieux obligatoire, mais la fiche AO indique « Non ».",
                "source": "RC / AVIS",
            })

    # 2. contract_form missing/non_determine in DB while DCE confirms reconductible
    cur_cf = str(getattr(ao_detail, "contract_form", None) or "").strip().lower()
    if cur_cf in ("", "non_determine", "unknown") and (
        pl.get("reconductible_max_years") or str(pl.get("contract_form") or "").lower() == "reconductible"
    ):
        suggestions.append({
            "field": "contract_form",
            "label": "Forme du marché",
            "current_value": cur_cf or "non_determine",
            "suggested_value": "reconductible",
            "current_display": cur_cf or "Non déterminé",
            "suggested_display": "Reconductible",
            "reason": "La reconduction tacite est détectée dans le CPS.",
            "source": "CPS",
        })

    return suggestions


def compute_stale_sections(
    report: Optional[Dict[str, Any]],
    *,
    bpde_overrides: Optional[List[Dict[str, Any]]] = None,
    run_created_at: Optional[str] = None,
) -> List[str]:
    """Identify report sections that came from an earlier LLM snapshot after verified BPDE changes."""
    if not run_created_at or not bpde_overrides:
        return []
    latest_ov = max((str(o.get("verified_at") or "") for o in bpde_overrides if isinstance(o, dict)), default="")
    if latest_ov and latest_ov > str(run_created_at):
        return ["competition", "risk_register"]
    return []
