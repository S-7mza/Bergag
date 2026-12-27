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
from typing import Any, Dict, List, Optional


_BDC_ART91_CAP_TTC = 500_000.0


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


def compute_pricing_limits(
    *,
    source_type: str = "ao",
    title: str = "",
    main_category: str = "",
    ao_detail: Optional[Any] = None,
    dce_text: str = "",
    llm_evidence: Optional[Dict[str, Any]] = None,
    grounded_cost: Optional[Dict[str, Any]] = None,
    similarity_data: Optional[Dict[str, Any]] = None,
    tva_rate: float = 20.0,
    is_closed_pending_award: bool = False,
) -> Dict[str, Any]:
    """Compute transparent, provenance-tagged pricing limits (HT & TTC) with zero hidden defaults."""
    ev = llm_evidence if isinstance(llm_evidence, dict) else {}
    gc = grounded_cost if isinstance(grounded_cost, dict) else {}
    is_bdc = (source_type or "ao").lower() != "ao"
    eff_tva = max(0.0, _to_float(gc.get("tva_rate_used")) or _to_float(tva_rate) or 20.0)
    dce_s = str(dce_text or "")

    # ---- Layer 1: Legal / Regulatory Limits ----
    cat_blob = f"{main_category} {title}".lower()
    is_travaux = bool(re.search(r"\btravaux\b", cat_blob))
    nature_label = "Travaux" if is_travaux else "Fournitures / Services"

    # Rulebook detection (LLM quote > regex fallback > default Decree 2-22-431)
    reg_regime = str(ev.get("regulation_regime") or "").strip().lower()
    reg_quote = str(ev.get("regulation_source_quote") or "").strip()[:200] or None
    if reg_regime not in ("decree_2_22_431", "internal_sdl", "special_other"):
        m_sdl = re.search(
            r"r[èe]glement\s+des\s+march[ée]s\s+(?:de\s+(?:la\s+soci[ée]t[ée]\s+)?)?([^\n.;,]{4,60})",
            dce_s,
            re.IGNORECASE,
        )
        if m_sdl and not re.search(r"2[\-\s]?22[\-\s]?431|march[ée]s\s+publics\s*$", m_sdl.group(1), re.IGNORECASE):
            reg_regime = "internal_sdl"
            reg_quote = reg_quote or f"règlement des marchés de {' '.join(m_sdl.group(1).split()).strip()}"
        else:
            reg_regime = "decree_2_22_431"

    # Threshold percentages: explicit from OCR/LLM > Decree 2-22-431 defaults (marked indicative on SDL!)
    ev_low = _to_float(ev.get("abnormally_low_pct"))
    ev_high = _to_float(ev.get("excessive_high_pct"))
    if ev_low is not None and -60.0 <= ev_low <= -5.0:
        low_pct = round(ev_low, 1)
        low_source = "DOCUMENT_EXPLICIT"
    else:
        low_pct = -20.0 if is_travaux else -25.0
        low_source = "DEFAULT_INDICATIVE" if reg_regime != "decree_2_22_431" else "DEFAULT_DECREE_2_22_431"

    if ev_high is not None and 5.0 <= ev_high <= 60.0:
        high_pct = round(ev_high, 1)
        high_source = "DOCUMENT_EXPLICIT"
    else:
        high_pct = 20.0
        high_source = "DEFAULT_INDICATIVE" if reg_regime != "decree_2_22_431" else "DEFAULT_DECREE_2_22_431"

    thresholds_source = (
        "DOCUMENT_EXPLICIT"
        if (low_source == "DOCUMENT_EXPLICIT" and high_source == "DOCUMENT_EXPLICIT")
        else ("DEFAULT_INDICATIVE" if reg_regime != "decree_2_22_431" else "DEFAULT_DECREE_2_22_431")
    )

    regulation_note: Optional[str] = None
    if reg_regime == "internal_sdl":
        lbl = f" ({reg_quote})" if reg_quote else ""
        regulation_note = (
            f"Règlement interne SDL détecté{lbl} : seuils {low_pct:.0f}% / +{high_pct:.0f}% "
            f"{'extraits du document' if thresholds_source == 'DOCUMENT_EXPLICIT' else 'indicatifs (Décret 2-22-431) — vérifier le règlement interne'}."
        )
    elif reg_regime == "special_other":
        regulation_note = (
            f"Régime spécial détecté : vérifier les seuils d'offre anormalement basse/excessive "
            f"(indicatifs {low_pct:.0f}% / +{high_pct:.0f}%)."
        )

    # Estimation MO (TTC & HT)
    est_ttc = _to_float(getattr(ao_detail, "estimation_mad", None)) if ao_detail is not None else None
    est_source = "DB_AO_DETAIL" if (est_ttc and est_ttc > 0) else "UNKNOWN"
    est_ht = round(est_ttc / (1.0 + eff_tva / 100.0), 2) if (est_ttc and est_ttc > 0) else None
    legal_low_ttc = round(est_ttc * (1.0 + low_pct / 100.0), 2) if (est_ttc and est_ttc > 0) else None
    legal_ceiling_ttc = round(est_ttc * (1.0 + high_pct / 100.0), 2) if (est_ttc and est_ttc > 0) else None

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
    payment_days = _to_float(ev.get("payment_cadence_days")) or _to_float(gc_terms.get("payment_days"))
    if payment_days is None and re.search(r"tous\s+les\s+(?:six|6)\s+mois", dce_s, re.IGNORECASE):
        payment_days = 180.0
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
    penalty_cap_pct = _to_float(ev.get("penalty_cap_pct"))
    if penalty_cap_pct is None and dce_s:
        m_pc = re.search(r"plafonn[ée]e?s?\s+[àa]\s*(\d+(?:[.,]\d+)?)\s*%", dce_s, re.IGNORECASE)
        if m_pc:
            penalty_cap_pct = float(m_pc.group(1).replace(",", "."))

    award_mode = str(ev.get("award_mode") or "").strip().lower()
    if award_mode not in ("mieux_disante", "moins_disante", "technical_financial_weighted"):
        attr_raw = str(getattr(ao_detail, "attribution_mode", None) or "").lower()
        award_mode = "moins_disante" if "moins" in attr_raw else "mieux_disante"

    price_nature = str(ev.get("price_nature") or "").strip().lower()
    if price_nature not in ("ferme", "revisable", "mixte"):
        if re.search(r"fermes?\s+et\s+non\s+r[ée]visables", dce_s, re.IGNORECASE):
            price_nature = "ferme"
        elif re.search(r"r[ée]visables?", dce_s, re.IGNORECASE):
            price_nature = "revisable"
        else:
            price_nature = "unknown"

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

    # ---- Layer 3: Market Comparable Band ----
    sim = similarity_data if isinstance(similarity_data, dict) else {}
    pe = sim.get("price_estimation") if isinstance(sim.get("price_estimation"), dict) else {}
    comp_p25 = _to_float(pe.get("p25_mad"))
    comp_p50 = _to_float(pe.get("median_mad"))
    comp_p75 = _to_float(pe.get("p75_mad"))
    comp_n = int(pe.get("sample_size") or 0)

    # ---- Layer 4: Final 3 Combined Actionable Limits ----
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

    # Target zone (mieux-disante anchors around estimation/P50; moins-disante leans toward hard floor)
    target_low_ttc: Optional[float] = None
    target_high_ttc: Optional[float] = None
    target_label = "Devis fournisseur requis pour définir la zone cible"
    if hard_floor_ttc is not None and hard_ceiling_ttc is not None and hard_floor_ttc <= hard_ceiling_ttc:
        if award_mode == "moins_disante":
            target_low_ttc = round(hard_floor_ttc, 2)
            target_high_ttc = round(min(hard_ceiling_ttc, est_ttc if est_ttc else hard_ceiling_ttc), 2)
            target_label = "Moins-disante : rester proche du plancher légal / coût réel"
        else:
            anchor_hi = est_ttc if est_ttc else hard_ceiling_ttc
            if comp_p50 and hard_floor_ttc <= comp_p50 <= hard_ceiling_ttc:
                target_low_ttc = round(max(hard_floor_ttc, min(comp_p50, anchor_hi) * 0.95), 2)
                target_high_ttc = round(min(hard_ceiling_ttc, max(comp_p50, anchor_hi) * 1.03), 2)
            else:
                target_low_ttc = round(max(hard_floor_ttc, (est_ttc or hard_floor_ttc) * 0.85), 2)
                target_high_ttc = round(min(hard_ceiling_ttc, (est_ttc or hard_ceiling_ttc) * 1.00), 2)
            target_label = "Mieux-disante : cibler autour du prix de référence (estimation + offres)"

    # BPDE OCR missing/ambiguous qty alerts
    bpde_lines = [b for b in (ev.get("bpde_lines") or []) if isinstance(b, dict)]
    bpde_missing_alerts: List[str] = []
    for bl in bpde_lines:
        if str(bl.get("qty_ocr_status") or "").lower() in ("missing_verify_pdf", "missing", "ambiguous") or bl.get("qty") is None:
            bpde_missing_alerts.append(f"{bl.get('ref') or 'BPDE'} — {str(bl.get('designation') or '')[:60]} (quantité à vérifier sur PDF)")
    for mf in (ev.get("missing_or_ambiguous_fields") or [])[:6]:
        ms = str(mf or "").strip()
        if ms and ms not in bpde_missing_alerts:
            bpde_missing_alerts.append(ms)

    # Normalized visual corridor bar (0–100%)
    bar_points = [v for v in (legal_low_ttc, est_ttc, legal_ceiling_ttc, gc_base_ttc if economic_floor_reliable else None, comp_p50 if (comp_n >= 3 and est_ttc and 0.3 * est_ttc <= (comp_p50 or 0) <= 2.5 * est_ttc) else None) if v is not None and v > 0]
    bar_min = min(bar_points) * 0.88 if bar_points else 0.0
    bar_max = max(bar_points) * 1.08 if bar_points else 1.0

    source_tags = {
        "estimation": est_source,
        "thresholds": thresholds_source,
        "economic_floor": "GROUNDED_COST" if economic_floor_reliable else ("UNRELIABLE_" + cost_rel),
        "payment_days": "DOCUMENT_OR_CPS" if payment_days is not None else "UNKNOWN",
        "warranty_months": "DOCUMENT_OR_CPS" if warranty_months is not None else "UNKNOWN",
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
        "profitability_status": profitability_status,
        "award_mode": award_mode,
        "price_nature": price_nature,
        "caution_provisoire_mad": round(caution_mad, 2) if caution_mad else None,
        "caution_pct_of_estimation": caution_pct,
        "caution_definitive_pct": caution_def_pct,
        "payment_days": int(payment_days) if payment_days else None,
        "warranty_months": int(warranty_months) if warranty_months else None,
        "penalty_per_day_mad": penalty_day_mad,
        "penalty_cap_pct": penalty_cap_pct,
        "comparable_count": comp_n,
        "comparable_p25_ttc": comp_p25,
        "comparable_p50_ttc": comp_p50,
        "comparable_p75_ttc": comp_p75,
        "bpde_lines": bpde_lines[:25],
        "bpde_missing_qty_alerts": bpde_missing_alerts[:8],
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
