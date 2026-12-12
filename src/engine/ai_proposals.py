"""Deterministic parser & diff builder converting AI pre-sales briefs into reviewable system updates."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional


def _parse_mad_number(raw: Any) -> Optional[float]:
    """Parses French/international numeric formats like '42 500,50 MAD HT' -> 42500.5."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    # Strip currency/unit suffixes and non-breaking spaces
    cleaned = re.sub(r"[\s\u00a0\u202f]+", "", text)
    m = re.search(r"-?\d+(?:[.,]\d+)?", cleaned)
    if not m:
        return None
    num_str = m.group(0)
    # If comma acts as decimal separator (e.g. 42500,50) convert to dot; if both comma & dot, strip comma
    if "," in num_str and "." in num_str:
        num_str = num_str.replace(",", "")
    elif "," in num_str:
        parts = num_str.split(",")
        if len(parts[-1]) == 3 and len(parts[0]) <= 3:
            num_str = "".join(parts)
        else:
            num_str = num_str.replace(",", ".")
    try:
        return round(float(num_str), 2)
    except ValueError:
        return None


_PLACEHOLDER_PATTERNS = (
    r"^action critique\s*\d*$",
    r"^composant\s*/\s*norme cl[ée]\s*[àa]\s*sourcer$",
    r"^<[^>]+>$",
    r"^(?:x|y|z)\s*:\s*\.{3}$",
    r"^\.\.\.$",
    r"^go\|consider\|no-go$",
)


def _is_placeholder_text(text: Any) -> bool:
    s = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if not s:
        return True
    return any(re.match(pat, s) for pat in _PLACEHOLDER_PATTERNS)


def _extract_json_block(summary: str) -> Optional[Dict[str, Any]]:
    """Extracts the structured Section 6 JSON object from an AI Markdown response, skipping prompt templates."""
    if not summary:
        return None
    candidates: List[str] = []
    for m in re.finditer(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", summary, re.IGNORECASE):
        candidates.append(m.group(1))
    # Fallback: scan for final JSON block containing verdict or system_updates
    if not candidates:
        for m in re.finditer(r"(\{[\s\S]{20,8000}\})", summary):
            blob = m.group(1)
            if '"verdict"' in blob or '"system_updates"' in blob:
                candidates.append(blob)
    for raw in reversed(candidates):
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                continue
            # Ignore raw untouched prompt schema templates
            verdict_s = str(obj.get("verdict") or "").strip().upper()
            if verdict_s == "GO|CONSIDER|NO-GO":
                continue
            return obj
        except Exception:
            continue
    return None


def _parse_markdown_devis_table(summary: str) -> List[Dict[str, Any]]:
    """Parses Section 3 Markdown quote table rows: | N° | Désignation | ... | Coût Revient HT | Marge % | ... |."""
    rows: List[Dict[str, Any]] = []
    if not summary:
        return rows
    lines = summary.splitlines()
    header_idx: Optional[int] = None
    col_map: Dict[str, int] = {}

    for idx, ln in enumerate(lines):
        if "|" not in ln:
            continue
        low = ln.lower()
        if ("désignation" in low or "designation" in low) and ("coût" in low or "cout" in low or "revient" in low or "marge" in low):
            cols = [c.strip().lower() for c in ln.strip().strip("|").split("|")]
            for ci, cname in enumerate(cols):
                if cname in {"n°", "n", "no"} or cname.startswith("n°"):
                    col_map["order"] = ci
                elif "désignation" in cname or "designation" in cname:
                    col_map["designation"] = ci
                elif "qté" in cname or "qte" in cname:
                    col_map["qty"] = ci
                elif "coût" in cname or "cout" in cname or "revient" in cname:
                    col_map["cost_ht"] = ci
                elif "marge" in cname:
                    col_map["margin_pct"] = ci
                elif "pu proposé" in cname or "pu propose" in cname:
                    col_map["pu_ht"] = ci
            if "cost_ht" in col_map or "margin_pct" in col_map:
                header_idx = idx
                break

    if header_idx is None:
        return rows

    for ln in lines[header_idx + 1 :]:
        s = ln.strip()
        if not s.startswith("|"):
            if rows:
                break
            continue
        if re.match(r"^\|[\s:\-|]+\|$", s):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 4:
            continue
        desig = cells[col_map["designation"]] if "designation" in col_map and col_map["designation"] < len(cells) else ""
        if "total" in desig.lower():
            continue
        ord_raw = cells[col_map["order"]] if "order" in col_map and col_map["order"] < len(cells) else str(len(rows) + 1)
        ord_digits = re.sub(r"\D+", "", ord_raw) or str(len(rows) + 1)
        qty_val = _parse_mad_number(cells[col_map["qty"]]) if "qty" in col_map and col_map["qty"] < len(cells) else 1.0
        cost_val = _parse_mad_number(cells[col_map["cost_ht"]]) if "cost_ht" in col_map and col_map["cost_ht"] < len(cells) else None
        margin_val = _parse_mad_number(cells[col_map["margin_pct"]]) if "margin_pct" in col_map and col_map["margin_pct"] < len(cells) else None
        if cost_val is not None and cost_val >= 0:
            rows.append({
                "key": ord_digits,
                "designation": desig[:140],
                "quantity": max(1.0, float(qty_val or 1.0)),
                "cost_ht": round(cost_val, 2),
                "margin_pct": round(margin_val, 1) if margin_val is not None else None,
            })
    return rows


def _parse_markdown_checklist(summary: str) -> List[str]:
    """Extracts actionable `- [ ] ...` items from Section 5 of an AI brief."""
    if not summary:
        return []
    items: List[str] = []
    seen = set()
    for m in re.finditer(r"^\s*[-*]\s*\[\s*[xX ]?\s*\]\s*(.+)$", summary, re.MULTILINE):
        txt = re.sub(r"\s+", " ", m.group(1)).strip(" -•\t")
        txt = re.sub(r"\*\*(.*?)\*\*", r"\1", txt)
        if len(txt) < 6:
            continue
        low = txt.lower()
        if low not in seen:
            seen.add(low)
            items.append(txt[:220])
    return items[:12]


def _extract_verdict_from_text(summary: str) -> Optional[str]:
    m = re.search(
        r"(?:d[ée]cision\s+recommand[ée]e|verdict)[`*\s]*[:\-–]\s*[`*]*(NO[\s\-]?GO|GO\s+SOUS\s+R[ÉE]SERVE|CONSIDER|STUDY|À\s+[ÉE]TUDIER|GO)\b",
        summary or "",
        re.IGNORECASE,
    )
    if not m:
        return None
    raw = m.group(1).upper().strip()
    if "NO" in raw:
        return "NO-GO"
    if "RÉSERVE" in raw or "RESERVE" in raw or "CONSIDER" in raw or "STUDY" in raw or "ÉTUDIER" in raw:
        return "CONSIDER"
    if raw == "GO":
        return "GO"
    return None


def extract_ai_proposals(
    summary: str,
    current_pricing: Optional[Dict[str, Any]] = None,
    current_study: Optional[Dict[str, Any]] = None,
    current_tender: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Compares parsed AI pre-sales engineering recommendations against current system values
    and returns structured, point-by-point confirmable proposals.
    """
    pricing = current_pricing or {}
    study = current_study or {}
    tender = current_tender or {}

    # Guard against saving the raw prompt itself instead of the LLM's reply
    if summary and ("FORMAT DE RÉPONSE ATTENDU" in summary or "FORMAT DE SYNTHÈSE DÉCISIONNELLE ATTENDU" in summary):
        if not re.search(r"##\s*1\.", summary.split("FORMAT DE")[0]):
            return {
                "has_proposals": False,
                "is_prompt_echo": True,
                "sections": [],
                "has_diff": False,
                "line_costs": {"available": False, "changed": False, "rows": [], "estimation_source": pricing.get("estimation_source") or "auto"},
                "logistics": {"available": False, "changed": False, "current_mad": 1500.0, "proposed_mad": 1500.0, "rationale": ""},
                "margin": {"available": False, "changed": False, "current_pct": 25.0, "proposed_pct": 25.0, "scenario_name": "Équilibré"},
                "study": None,
                "checklist_items": [],
                "sourcing_items": [],
                "detected_verdict": "",
            }

    json_obj = _extract_json_block(summary) or {}
    sys_upd = json_obj.get("system_updates") if isinstance(json_obj.get("system_updates"), dict) else {}

    # 1. Line-item costs & margin from JSON system_updates (positive real numbers) or Markdown Section 3 table
    md_rows = _parse_markdown_devis_table(summary)
    md_by_key = {str(mr["key"]): mr for mr in md_rows}
    sourcing_raw_pre = sys_upd.get("sourcing_specs") if isinstance(sys_upd.get("sourcing_specs"), list) else []
    src_by_key = {
        str(sr.get("line") or sr.get("item_order") or (idx + 1)): sr
        for idx, sr in enumerate(sourcing_raw_pre)
        if isinstance(sr, dict)
    }
    existing_lines = list(pricing.get("line_items") or [])
    cur_line_map = {str(ln.get("item_order") or (idx + 1)): ln for idx, ln in enumerate(existing_lines)}

    def _row_details(key_s: str, cur_ln: Dict[str, Any], desig: str) -> str:
        parts: List[str] = []
        for candidate in (
            cur_ln.get("technical_specs"),
            cur_ln.get("specs"),
            cur_ln.get("description"),
            md_by_key.get(key_s, {}).get("designation"),
            src_by_key.get(key_s, {}).get("designation"),
            src_by_key.get(key_s, {}).get("spec"),
        ):
            txt = str(candidate or "").strip()
            if txt and txt != desig and txt not in parts and not _is_placeholder_text(txt):
                parts.append(txt)
        return " · ".join(parts)[:320]

    raw_line_costs = sys_upd.get("line_costs_ht") if isinstance(sys_upd.get("line_costs_ht"), dict) else {}
    raw_breakdowns = sys_upd.get("line_breakdown") if isinstance(sys_upd.get("line_breakdown"), dict) else {}

    def _clean_breakdown(raw_list: Any) -> List[Dict[str, Any]]:
        comps: List[Dict[str, Any]] = []
        if not isinstance(raw_list, list):
            return comps
        for c in raw_list[:15]:
            if not isinstance(c, dict):
                continue
            label = str(c.get("component") or c.get("label") or "").strip()
            amt = _parse_mad_number(c.get("amount_ht"))
            if not label or _is_placeholder_text(label) or amt is None or amt < 0:
                continue
            basis = str(c.get("basis") or "").strip()
            rat = str(c.get("rationale") or "").strip()
            comps.append({
                "component": label[:140],
                "kind": str(c.get("kind") or "autre").strip()[:30],
                "amount_ht": round(float(amt), 2),
                "basis": "" if _is_placeholder_text(basis) else basis[:140],
                "rationale": "" if _is_placeholder_text(rat) else rat[:220],
            })
        return comps
    json_line_rows: List[Dict[str, Any]] = []
    for k, val in raw_line_costs.items():
        key_s = str(k)
        pu_cost = _parse_mad_number(val)
        # Treat 0 in placeholder JSON as unset so Markdown table extraction takes precedence
        if pu_cost is None or pu_cost <= 0:
            continue
        cur_ln = cur_line_map.get(key_s, {})
        qty = float(cur_ln.get("quantity") or md_by_key.get(key_s, {}).get("quantity") or 1.0)
        cur_pu = float(cur_ln.get("unit_cost_ht") or 0.0)
        desig = (
            str(cur_ln.get("designation") or "").strip()
            or str(md_by_key.get(key_s, {}).get("designation") or "").strip()
            or str(src_by_key.get(key_s, {}).get("designation") or "").strip()
            or f"Article {key_s}"
        )
        breakdown = _clean_breakdown(raw_breakdowns.get(key_s))
        json_line_rows.append({
            "key": key_s,
            "item_order": cur_ln.get("item_order") or key_s,
            "designation": desig,
            "unit": str(cur_ln.get("unit") or "").strip(),
            "details": _row_details(key_s, cur_ln, desig),
            "quantity": qty,
            "current_unit_ht": round(cur_pu, 2),
            "proposed_unit_ht": round(pu_cost, 2),
            "breakdown": breakdown,
            "breakdown_total_ht": round(sum(c["amount_ht"] for c in breakdown), 2),
            "rationale": str(sys_upd.get("cost_rationale") or "Estimation chiffrage IA").strip(),
        })

    proposed_line_rows: List[Dict[str, Any]] = json_line_rows
    if not proposed_line_rows and md_rows:
        for idx, mr in enumerate(md_rows):
            key_s = str(mr["key"])
            cur_ln = cur_line_map.get(key_s) or (existing_lines[idx] if idx < len(existing_lines) else {})
            qty = float(cur_ln.get("quantity") or mr.get("quantity") or 1.0)
            pu_cost = float(mr["cost_ht"])
            cur_pu = float(cur_ln.get("unit_cost_ht") or 0.0)
            if qty > 1 and cur_pu > 0 and abs(pu_cost / qty - cur_pu) < abs(pu_cost - cur_pu):
                pu_cost = round(pu_cost / qty, 2)
            proposed_line_rows.append({
                "key": str(cur_ln.get("item_order") or key_s),
                "item_order": cur_ln.get("item_order") or key_s,
                "designation": cur_ln.get("designation") or mr["designation"] or f"Article {key_s}",
                "quantity": qty,
                "current_unit_ht": round(cur_pu, 2),
                "proposed_unit_ht": round(pu_cost, 2),
                "rationale": "Extrait tableau devis IA",
            })

    # Fallback: single-line tender where AI gave base_cost_ht > 0 at tender level
    if not proposed_line_rows and len(existing_lines) == 1 and sys_upd.get("base_cost_ht") is not None:
        base_v = _parse_mad_number(sys_upd.get("base_cost_ht"))
        if base_v is not None and base_v > 0:
            ln0 = existing_lines[0]
            qty0 = float(ln0.get("quantity") or 1.0)
            proposed_line_rows.append({
                "key": str(ln0.get("item_order") or 1),
                "item_order": ln0.get("item_order") or 1,
                "designation": ln0.get("designation") or "Article 1",
                "quantity": qty0,
                "current_unit_ht": round(float(ln0.get("unit_cost_ht") or 0.0), 2),
                "proposed_unit_ht": round(base_v / max(1.0, qty0), 2),
                "rationale": "Estimation globale IA",
            })

    # 2. External charges (itemized transport, import, SAV, finance, imprevus) & total logistics_ht
    raw_ext = sys_upd.get("external_charges") if isinstance(sys_upd.get("external_charges"), list) else []
    external_charges: List[Dict[str, Any]] = []
    for idx, ch in enumerate(raw_ext[:12]):
        if not isinstance(ch, dict):
            continue
        amt_ch = _parse_mad_number(ch.get("amount_ht"))
        lbl_ch = str(ch.get("label") or ch.get("category") or f"Charge {idx + 1}").strip()
        if _is_placeholder_text(lbl_ch) or amt_ch is None or amt_ch < 0:
            continue
        rat_ch = str(ch.get("rationale") or "").strip()
        if _is_placeholder_text(rat_ch):
            rat_ch = ""
        external_charges.append({
            "category": str(ch.get("category") or "autre").strip()[:40],
            "label": lbl_ch[:140],
            "amount_ht": round(float(amt_ch), 2),
            "rationale": rat_ch[:220],
        })

    cur_logistics = round(float(pricing.get("logistics_cost_mad") if pricing.get("logistics_cost_mad") is not None else 1500.0), 2)
    prop_logistics = _parse_mad_number(sys_upd.get("logistics_ht"))
    if external_charges:
        ext_sum = round(sum(c["amount_ht"] for c in external_charges), 2)
        if ext_sum > 0 and (prop_logistics is None or prop_logistics <= 0 or abs(prop_logistics - ext_sum) > 1.0):
            prop_logistics = ext_sum
    if prop_logistics is not None and prop_logistics <= 0:
        prop_logistics = None
    if prop_logistics is None and summary:
        m_log = re.search(
            r"frais\s+cach[ée]s\s*(?:&|et)?\s*logistiques[^\n:]*[:\-–]\s*(?:[^\d\n]{0,25})?([0-9][0-9\s.,]*)\s*(?:MAD|DH)",
            summary,
            re.IGNORECASE,
        )
        if m_log:
            parsed_log = _parse_mad_number(m_log.group(1))
            if parsed_log is not None and parsed_log > 0:
                prop_logistics = parsed_log
    logistics_rationale = str(sys_upd.get("logistics_rationale") or "").strip()
    if _is_placeholder_text(logistics_rationale):
        logistics_rationale = ""
    effort_jh = _parse_mad_number(sys_upd.get("effort_jh"))
    if not logistics_rationale:
        logistics_rationale = (
            f"Effort ({effort_jh:g} j/h) + transport & garantie"
            if effort_jh and effort_jh > 0
            else "Transport, installation & frais cachés estimés par l'IA"
        )

    # 3. Target Margin & Scenario
    cur_margin = round(float(pricing.get("target_margin_pct") if pricing.get("target_margin_pct") is not None else 25.0), 1)
    prop_margin = _parse_mad_number(sys_upd.get("target_margin_pct"))
    if prop_margin is None and md_rows:
        margins = [r["margin_pct"] for r in md_rows if r.get("margin_pct") is not None]
        if margins:
            prop_margin = round(sum(margins) / len(margins), 1)
    scenario_name = str(sys_upd.get("scenario_name") or "Équilibré").strip()

    # 4. Decision / X-Y-Z Study
    cur_score = round(float(tender.get("match_score") or 0.0), 1)
    cur_verdict = str(study.get("verdict") or tender.get("decision_verdict") or "").strip()
    prop_verdict = str(json_obj.get("verdict") or _extract_verdict_from_text(summary) or "").upper().strip()
    if prop_verdict == "STUDY":
        prop_verdict = "CONSIDER"
    if prop_verdict not in {"GO", "CONSIDER", "NO-GO"}:
        prop_verdict = ""

    prop_study: Optional[Dict[str, Any]] = None
    opp_num = _parse_mad_number(json_obj.get("opportunity_score")) if json_obj else None
    if json_obj and prop_verdict and opp_num is not None and opp_num > 0:
        clean_reasons = [str(r)[:220] for r in (json_obj.get("why_reasons") or []) if not _is_placeholder_text(r)][:6]
        bid_strat = str(json_obj.get("bid_strategy") or "").strip()[:600]
        if _is_placeholder_text(bid_strat):
            bid_strat = ""
        prop_study = {
            "verdict": prop_verdict,
            "priority_tier": str(json_obj.get("priority_tier") or ("P1" if prop_verdict == "GO" else "P2")).upper(),
            "opportunity_score": min(100.0, max(0.0, float(opp_num))),
            "technical_fit_x": min(100.0, max(0.0, float(_parse_mad_number(json_obj.get("technical_fit_x")) or 0.0))),
            "commercial_value_y": min(100.0, max(0.0, float(_parse_mad_number(json_obj.get("commercial_value_y")) or 0.0))),
            "win_probability_z": min(100.0, max(0.0, float(_parse_mad_number(json_obj.get("win_probability_z")) or 0.0))),
            "why_reasons": clean_reasons,
            "bid_strategy": bid_strat,
            "current_verdict": cur_verdict or "AUTO",
            "current_score": cur_score,
        }

    # 5. Checklist items (strip template placeholders; fall back to Section 5 Markdown `- [ ]`)
    checklist_raw = sys_upd.get("checklist") if isinstance(sys_upd.get("checklist"), list) else []
    checklist_items = [str(c).strip()[:220] for c in checklist_raw if str(c).strip() and not _is_placeholder_text(c)]
    if not checklist_items:
        checklist_items = _parse_markdown_checklist(summary)

    # 6. Sourcing items (strip template placeholders)
    sourcing_raw = sys_upd.get("sourcing_specs") if isinstance(sys_upd.get("sourcing_specs"), list) else []
    sourcing_items: List[Dict[str, Any]] = []
    for idx, sr in enumerate(sourcing_raw[:8]):
        if not isinstance(sr, dict):
            continue
        spec_txt = str(sr.get("spec") or sr.get("designation") or "").strip()
        if not spec_txt or _is_placeholder_text(spec_txt):
            continue
        line_k = str(sr.get("line") or sr.get("item_order") or (idx + 1))
        cur_ln = cur_line_map.get(line_k, {})
        pu_est = _parse_mad_number(sr.get("estimated_pu_ht"))
        if pu_est is not None and pu_est <= 0:
            pu_est = None
        sourcing_items.append({
            "line_key": line_k,
            "designation": str(sr.get("designation") or cur_ln.get("designation") or f"Article {line_k}")[:120],
            "specs": spec_txt[:240],
            "estimated_pu_ht": pu_est,
        })

    # 7. Confirmed / corrected references_requises (from RC/CPS verification; [] clears false positives)
    has_refs_update = isinstance(sys_upd.get("references_requises"), list)
    cur_refs = [str(x).strip() for x in (tender.get("references_requises") or []) if str(x).strip()]
    prop_refs: List[str] = []
    if has_refs_update:
        for r_item in sys_upd["references_requises"]:
            r_txt = str(r_item or "").strip()
            if r_txt and not _is_placeholder_text(r_txt):
                prop_refs.append(r_txt[:220])
    refs_changed = has_refs_update and (prop_refs != cur_refs)

    # Determine whether meaningful improvements exist
    line_changed = any(abs(r["proposed_unit_ht"] - r["current_unit_ht"]) >= 10.0 for r in proposed_line_rows)
    logistics_changed = prop_logistics is not None and abs(prop_logistics - cur_logistics) >= 50.0
    margin_changed = prop_margin is not None and (abs(prop_margin - cur_margin) >= 0.5 or line_changed or logistics_changed)

    sections_available = []
    if proposed_line_rows:
        sections_available.append("line_costs")
    if prop_logistics is not None and prop_logistics >= 0:
        sections_available.append("logistics")
    if prop_margin is not None:
        sections_available.append("margin")
    if prop_study is not None:
        sections_available.append("study")
    if checklist_items:
        sections_available.append("checklist")
    if sourcing_items:
        sections_available.append("sourcing")
    if has_refs_update:
        sections_available.append("references_requises")

    return {
        "has_proposals": bool(sections_available),
        "sections": sections_available,
        "has_diff": bool(line_changed or logistics_changed or margin_changed or prop_study or checklist_items or sourcing_items or refs_changed),
        "references_requises": {
            "available": has_refs_update,
            "changed": refs_changed,
            "current": cur_refs,
            "proposed": prop_refs,
        },
        "line_costs": {
            "available": bool(proposed_line_rows),
            "changed": line_changed,
            "rows": proposed_line_rows,
            "estimation_source": pricing.get("estimation_source") or "auto",
        },
        "logistics": {
            "available": prop_logistics is not None or bool(external_charges),
            "changed": logistics_changed or bool(external_charges),
            "current_mad": cur_logistics,
            "proposed_mad": round(prop_logistics, 2) if prop_logistics is not None else cur_logistics,
            "effort_jh": effort_jh,
            "rationale": logistics_rationale,
            "external_charges": external_charges,
        },
        "margin": {
            "available": prop_margin is not None,
            "changed": margin_changed,
            "current_pct": cur_margin,
            "proposed_pct": round(max(0.0, min(80.0, prop_margin)), 1) if prop_margin is not None else cur_margin,
            "scenario_name": scenario_name,
            "current_quote_ttc": round(float(pricing.get("recommended_bid_ttc") or 0.0), 2),
        },
        "study": prop_study,
        "checklist_items": checklist_items,
        "sourcing_items": sourcing_items,
        "detected_verdict": prop_verdict,
    }
