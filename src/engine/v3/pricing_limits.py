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

_UNIT_TOKEN = (
    r"Interventions?|Unit[ée]s?|U|Lots?|Forfaits?|Mois|An(?:n[ée]e)?s?|"
    r"Jours?|Kg|Tonnes?|Bo[îi]tes?|Paquets?|Ens(?:emble)?|ML|M[23²³]?"
)
_UNIT_QTY_RE = re.compile(rf"\b({_UNIT_TOKEN})\s+(\d+(?:[.,]\d+)?)\b", re.IGNORECASE)
_BPDE_HEADER_RE = re.compile(
    r"BORDEREAU\s+DES\s+PRIX(?:\s*[-–]\s*D[ÉE]TAIL\s+ESTIMATIF)?(?:\s+N[°oº]?\s*(\d{1,2}))?",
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


def _clean_ocr_line(line: str) -> str:
    s = re.sub(r"[\u200e\u200f\u202a-\u202e\u0600-\u06ff]+", " ", line or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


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
    return None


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
    """Extract BPDE line items & OCR qty status from scanned/digital DCE text.

    Handles both row-ordered tables (inline `Unit Qty`) and column-separated OCR tables
    (where `Unité Quantité` appears in a trailing block after descriptions). Never guesses
    missing or misaligned quantities — flags them `missing_verify_pdf` or `ambiguous`.
    """
    if not dce_s:
        return []
    matches = list(_BPDE_HEADER_RE.finditer(dce_s))
    results: List[Dict[str, Any]] = []
    seen_sections: set[tuple[str, str]] = set()

    for idx, m in enumerate(matches):
        bpde_num = m.group(1)
        sec_prefix = f"BPDE{int(bpde_num):02d}" if bpde_num else "BPDE"
        start = m.end()
        next_hdr = matches[idx + 1].start() if (idx + 1 < len(matches)) else len(dce_s)
        chunk = dce_s[start : min(start + 3500, next_hdr)]
        m_stop = _BPDE_STOP_RE.search(chunk)
        if m_stop:
            chunk = chunk[: m_stop.start()]

        # Skip TOC entries (must contain real table column headers)
        if not re.search(r"d[ée]signation|unit[ée]|quantit[ée]|prix\s+unitaire", chunk[:600], re.IGNORECASE):
            continue

        # De-duplicate repeated OCR copies of the same table body
        sig = (sec_prefix, re.sub(r"\s+", " ", chunk[:180]).lower())
        if sig in seen_sections:
            continue
        seen_sections.add(sig)

        # Case 1: Column-separated OCR (descriptions first, trailing "Unité Quantité" block)
        m_col = re.search(r"\bunit[ée]\s+quantit[ée]\b", chunk, re.IGNORECASE)
        desc_before = chunk[: m_col.start()] if m_col else ""
        m_des_hdr = re.search(r"d[ée]signation(?:\s+de\s+la\s+prestation)?", desc_before, re.IGNORECASE) if m_col else None
        des_part = desc_before[m_des_hdr.end() :] if m_des_hdr else ""
        if m_col and m_des_hdr and len(des_part.strip()) >= 80:
            des_lines = _strip_bpde_noise(des_part)
            des_blob = "\n".join(des_lines)
            raw_items = [s.strip() for s in _BPDE_ITEM_LEAD_RE.split(des_blob) if len(s.strip()) >= 8]
            qty_pairs = _UNIT_QTY_RE.findall(chunk[m_col.end() :])
            aligned_ok = len(qty_pairs) == len(raw_items) and len(raw_items) > 0
            for i, it_txt in enumerate(raw_items, start=1):
                clean_des = re.sub(r"^\d{1,2}\s+", "", re.sub(r"\s+", " ", it_txt)).strip()
                if aligned_ok:
                    q_val = _to_float(qty_pairs[i - 1][1].replace(",", "."))
                    results.append({
                        "ref": f"{sec_prefix}-P{i}",
                        "designation": clean_des[:110],
                        "qty": q_val,
                        "qty_ocr_status": "ok" if q_val is not None else "missing_verify_pdf",
                    })
                else:
                    results.append({
                        "ref": f"{sec_prefix}-P{i}",
                        "designation": clean_des[:110],
                        "qty": None,
                        "qty_ocr_status": "ambiguous" if qty_pairs else "missing_verify_pdf",
                    })
            continue

        # Case 2: Row-ordered OCR (header line contains Désignation + Unité + Quantité)
        m_tbl = re.search(r"d[ée]signation[^\n]{0,80}(?:unit[ée]|quantit[ée])", chunk[:900], re.IGNORECASE)
        body = chunk[m_tbl.end() :] if m_tbl else chunk
        cleaned_lines = _strip_bpde_noise(body)

        # Group lines into numbered rows (preserving wrapped header lines right before row number)
        row_items: List[tuple[int, List[str]]] = []
        pending_prefix: List[str] = []
        for ln in cleaned_lines:
            # Skip standalone short OCR noise like bare "0", "0 01", "11", etc.
            if re.match(r"^(?:\d{1,2}(?:\s+\d{1,2})*|[+=_\-|.,/\\]+)$", ln):
                continue
            m_num = re.match(r"^(\d{1,2})\s+(.+)$", ln)
            expected_next = (row_items[-1][0] + 1) if row_items else 1
            if m_num:
                n = int(m_num.group(1))
                rest = m_num.group(2).strip()
                if (not row_items and n in (1, 2)) or (row_items and expected_next <= n <= expected_next + 1):
                    # If previous item had no prefix consumed and pending_prefix looks like a new item lead, attach to this row
                    if n == 2 and not row_items and pending_prefix:
                        row_items.append((1, pending_prefix))
                        pending_prefix = []
                        row_items.append((n, [rest]))
                    else:
                        row_items.append((n, pending_prefix + [rest]))
                        pending_prefix = []
                    continue
            # Detect start of a new wrapped row heading (e.g. "Entretien systématique" / "Etalonnage annuel" / "Fourniture de")
            if row_items and re.match(
                r"^(?:Entretien\s+syst[ée]matique|[ÉE]talonnage\s+annuel|Fourniture\s+de|R[ée]paration\s+et\s+D[ée]pannage)",
                ln,
                re.IGNORECASE,
            ):
                # Only hold as prefix for the next numbered row if current row already has a qty or heading belongs to next item
                if _UNIT_QTY_RE.search(" ".join(row_items[-1][1])):
                    pending_prefix.append(ln)
                    continue
            if row_items:
                row_items[-1][1].append(ln)
            else:
                pending_prefix.append(ln)

        for n, parts in row_items:
            blob = re.sub(r"\s+", " ", " ".join(parts)).strip()
            # Keep the last unit+qty match on the row (trailing column)
            uq_matches = list(_UNIT_QTY_RE.finditer(blob))
            qty_val: Optional[float] = None
            qty_status = "missing_verify_pdf"
            if uq_matches:
                # Filter out phrasing like "6 fois" (not in unit token) and pick the column unit+qty
                raw_q = uq_matches[-1].group(2).replace(",", ".")
                qty_val = _to_float(raw_q)
                if qty_val is not None:
                    qty_status = "ok"
                    # Remove standalone unit+qty token from designation display
                    blob = (blob[: uq_matches[-1].start()] + " " + blob[uq_matches[-1].end() :]).strip()
                    blob = re.sub(r"\s+", " ", blob)
            if len(blob) >= 5:
                results.append({
                    "ref": f"{sec_prefix}-P{n}",
                    "designation": blob[:110],
                    "qty": qty_val,
                    "qty_ocr_status": qty_status,
                })

    return results[:40]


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
    bpde_overrides: Optional[List[Dict[str, Any]]] = None,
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
    retenue_garantie_pct = _to_float(ev.get("retenue_garantie_pct"))
    retenue_source = "LLM_EVIDENCE" if retenue_garantie_pct is not None else "UNKNOWN"
    if retenue_garantie_pct is None:
        det_rg = _extract_retenue_garantie_pct(dce_s)
        if det_rg is not None:
            retenue_garantie_pct = det_rg
            retenue_source = "DOCUMENT_REGEX"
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

    # BPDE OCR missing/ambiguous qty alerts (merge deterministic regex extraction when richer than LLM recall)
    llm_bpde_lines = [b for b in (ev.get("bpde_lines") or []) if isinstance(b, dict)]
    det_bpde_lines = _extract_bpde_lines_deterministic(dce_s)
    if len(det_bpde_lines) > len(llm_bpde_lines):
        bpde_lines = [dict(b) for b in det_bpde_lines]
        bpde_source = "DOCUMENT_REGEX"
    elif llm_bpde_lines:
        bpde_lines = [dict(b) for b in llm_bpde_lines]
        bpde_source = "LLM_EVIDENCE"
    else:
        bpde_lines = []
        bpde_source = "UNKNOWN"

    # Apply verified Vision AI / manual user overrides on top of OCR/regex lines (single source of truth)
    overrides_applied = 0
    ov_list = [o for o in (bpde_overrides or []) if isinstance(o, dict)]
    if ov_list:
        def _norm_bpde_ref(v: Any) -> str:
            return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())

        by_ref: Dict[str, int] = {_norm_bpde_ref(b.get("ref")): i for i, b in enumerate(bpde_lines) if b.get("ref")}
        for ov in ov_list:
            ov_ref = str(ov.get("ref") or "").strip()
            if not ov_ref:
                continue
            ov_qty = _to_float(ov.get("qty"))
            ov_unit = str(ov.get("unit") or "").strip() or None
            ov_src = str(ov.get("source") or "manual_user").strip().lower()
            ov_status = "verified_vision" if "vision" in ov_src else "verified_manual"
            ov_page = ov.get("page")
            ov_des = str(ov.get("designation") or "").strip()
            key = _norm_bpde_ref(ov_ref)
            if key in by_ref:
                row = dict(bpde_lines[by_ref[key]])
                if ov_des:
                    row["designation"] = ov_des[:160]
                if ov_unit is not None:
                    row["unit"] = ov_unit
                if ov_qty is not None:
                    row["qty"] = ov_qty
                    row["qty_ocr_status"] = ov_status
                elif ov.get("status"):
                    row["qty_ocr_status"] = str(ov.get("status"))
                row["verified_source"] = ov_src
                if ov_page is not None:
                    row["page"] = ov_page
                if ov.get("verified_at"):
                    row["verified_at"] = ov.get("verified_at")
                bpde_lines[by_ref[key]] = row
            else:
                bpde_lines.append({
                    "ref": ov_ref,
                    "designation": ov_des[:160],
                    "unit": ov_unit,
                    "qty": ov_qty,
                    "qty_ocr_status": ov_status if ov_qty is not None else "missing_verify_pdf",
                    "verified_source": ov_src,
                    "page": ov_page,
                    "verified_at": ov.get("verified_at"),
                })
                by_ref[key] = len(bpde_lines) - 1
            overrides_applied += 1
        if overrides_applied > 0:
            bpde_source = "VERIFIED_OVERRIDE"

    bpde_missing_alerts: List[str] = []
    for bl in bpde_lines:
        st = str(bl.get("qty_ocr_status") or "").lower()
        if st in ("verified_vision", "verified_manual") and bl.get("qty") is not None:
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
        "economic_floor": "GROUNDED_COST" if economic_floor_reliable else ("UNRELIABLE_" + cost_rel),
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
        "retenue_garantie_pct": retenue_garantie_pct,
        "payment_days": int(payment_days) if payment_days else None,
        "warranty_months": int(warranty_months) if warranty_months else None,
        "penalty_per_day_mad": penalty_day_mad,
        "penalty_cap_pct": penalty_cap_pct,
        "comparable_count": comp_n,
        "comparable_p25_ttc": comp_p25,
        "comparable_p50_ttc": comp_p50,
        "comparable_p75_ttc": comp_p75,
        "bpde_lines": bpde_lines[:40],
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
