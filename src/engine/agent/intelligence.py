"""Deterministic procurement intelligence helpers for Moustashar SSE events (Batches 2, 3, 4).

Produces versioned (`v: 1`), strictly factual event payloads from tool outputs and
saved analysis digests without any extra LLM calls:
- `decision_suggestion`
- `risk_flag` (including Avis vs CPS contradiction detection)
- `entity_card` (price benchmark, buyer profile, competitor, bordereau line)
- `confirm_action` (human-in-the-loop gate for heavy/costly actions)
- `flag_price_anomaly` (abnormally-low / excessive heuristic, always labeled INDICATIF)
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_DATE_DMY_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b")


def flag_price_anomaly(
    proposed_ht: Optional[float],
    benchmark_ht: Optional[float],
) -> Optional[Dict[str, Any]]:
    """Heuristic abnormally-low / excessive offer check (Décret 2-22-431 — strictly INDICATIF)."""
    if proposed_ht is None or benchmark_ht is None:
        return None
    try:
        prop = float(proposed_ht)
        bench = float(benchmark_ht)
    except (TypeError, ValueError):
        return None
    if prop <= 0 or bench <= 0:
        return None
    ratio = prop / bench
    if ratio < 0.75:
        pct = round((1.0 - ratio) * 100.0, 1)
        return {
            "kind": "abnormally_low",
            "severity": "high",
            "delta_pct": -pct,
            "label": f"Prix {pct}% sous le repère — risque d'offre anormalement basse (à justifier).",
            "verification_status": "INDICATIF",
        }
    if ratio > 1.25:
        pct = round((ratio - 1.0) * 100.0, 1)
        return {
            "kind": "excessive",
            "severity": "medium",
            "delta_pct": pct,
            "label": f"Prix {pct}% au-dessus du repère — risque d'offre excessive / non compétitive.",
            "verification_status": "INDICATIF",
        }
    return None


def detect_document_contradictions(
    offer_summary: Optional[Dict[str, Any]],
    doc_data: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Spot potential date contradictions between the official tender header and extracted DCE text."""
    if not isinstance(offer_summary, dict) or not isinstance(doc_data, dict):
        return []
    dl_raw = str(offer_summary.get("deadline_casablanca") or "")
    matches = doc_data.get("matches") or []
    if not dl_raw or not matches:
        return []

    m_iso = re.match(r"(\d{4})-(\d{2})-(\d{2})", dl_raw)
    if not m_iso:
        return []
    iso_y, iso_m, iso_d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))

    flags: List[Dict[str, Any]] = []
    seen_dates = set()
    for ch in matches:
        if not isinstance(ch, dict):
            continue
        raw = str(ch.get("content") or "")
        low = raw.lower()
        if not any(kw in low for kw in ("limite", "clôture", "cloture", "ouverture", "dépôt", "depot", "أجل", "إيداع")):
            continue
        fname = str(ch.get("file_name") or "Document")
        page = ch.get("page") or 1
        for dm in _DATE_DMY_RE.finditer(raw):
            dd, mm, yyyy = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
            if not (1 <= dd <= 31 and 1 <= mm <= 12):
                continue
            if (yyyy, mm, dd) == (iso_y, iso_m, iso_d):
                continue
            # Only flag dates in the same year & within plausible consultation window
            if yyyy != iso_y:
                continue
            key = (fname, dd, mm, yyyy)
            if key in seen_dates:
                continue
            seen_dates.add(key)
            flags.append({
                "v": 1,
                "severity": "medium",
                "code": "DATE_CONTRADICTION",
                "label": f"Date différente détectée dans {fname} p.{page} ({dd:02d}/{mm:02d}/{yyyy}) vs avis ({iso_d:02d}/{iso_m:02d}/{iso_y}) — vérifier additif / date limite.",
                "source_ref": f"{fname} · p.{page}",
                "verification_status": "INDICATIF",
            })
            if len(flags) >= 2:
                return flags
    return flags


def build_decision_suggestion(
    analysis_digest: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Build a structured `decision_suggestion` payload from the latest analysis digest."""
    if not isinstance(analysis_digest, dict):
        return None
    raw_v = str(analysis_digest.get("verdict") or "").strip().upper().replace("-", "_")
    if not raw_v:
        return None
    mapping = {
        "GO": "go",
        "GO_WITH_CONDITIONS": "go_with_conditions",
        "STUDY": "study",
        "NO_GO": "no_go",
    }
    suggest = mapping.get(raw_v, "study")
    reasons: List[str] = []
    rec = analysis_digest.get("one_sentence_recommendation")
    if rec:
        reasons.append(str(rec)[:180])
    for blk in (analysis_digest.get("critical_blockers") or [])[:2]:
        reasons.append(f"Blocage : {str(blk)[:140]}")
    for cond in (analysis_digest.get("conditions_to_go") or [])[:2]:
        if len(reasons) >= 4:
            break
        reasons.append(f"Condition : {str(cond)[:140]}")
    return {
        "v": 1,
        "suggest": suggest,
        "verdict_label": raw_v,
        "confidence": str(analysis_digest.get("confidence") or "MEDIUM"),
        "priority_tier": analysis_digest.get("priority_tier"),
        "missing_submission_docs": int(analysis_digest.get("missing_submission_docs") or 0),
        "reasons": reasons[:4],
    }


def build_risk_flags(
    *,
    analysis_digest: Optional[Dict[str, Any]] = None,
    doc_data: Optional[Dict[str, Any]] = None,
    offer_summary: Optional[Dict[str, Any]] = None,
    portal_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Collect up to 5 structured `risk_flag` items for the live vigilance strip."""
    flags: List[Dict[str, Any]] = []

    if isinstance(analysis_digest, dict):
        for blk in (analysis_digest.get("critical_blockers") or [])[:3]:
            flags.append({
                "v": 1,
                "severity": "high",
                "code": "CRITICAL_BLOCKER",
                "label": str(blk)[:200],
                "source_ref": f"Analyse #{portal_id}" if portal_id else "Analyse",
                "anchor_url": f"/dossier/{portal_id}/analyse" if portal_id else None,
            })
        rec_p = analysis_digest.get("recommended_price") if isinstance(analysis_digest.get("recommended_price"), dict) else {}
        est_mad = (offer_summary or {}).get("estimation_mad") if isinstance(offer_summary, dict) else None
        anom = flag_price_anomaly(rec_p.get("selling_price_ttc") or rec_p.get("selling_price_ht"), est_mad)
        if anom:
            flags.append({
                "v": 1,
                "severity": anom["severity"],
                "code": anom["kind"].upper(),
                "label": anom["label"],
                "source_ref": "Estimation MO vs Prix recommandé",
                "anchor_url": f"/avis/{portal_id}#annex-pricing-card" if portal_id else None,
            })

    if isinstance(doc_data, dict):
        if doc_data.get("ocr_pending"):
            pending = ", ".join(str(x) for x in (doc_data.get("pending_ocr_files") or [])[:3])
            flags.append({
                "v": 1,
                "severity": "medium",
                "code": "OCR_PENDING",
                "label": f"OCR en cours sur pièce(s) scannée(s){' : ' + pending if pending else ''}. Vérification visuelle recommandée.",
                "source_ref": "Pièces jointes",
                "anchor_url": None,
            })
        low_conf = doc_data.get("low_ocr_confidence_files") or []
        if low_conf:
            flags.append({
                "v": 1,
                "severity": "medium",
                "code": "LOW_OCR_CONFIDENCE",
                "label": f"Confiance OCR faible sur {', '.join(str(x) for x in low_conf[:2])} (souvent AR scanné) — vérifier le PDF original.",
                "source_ref": str(low_conf[0]),
                "anchor_url": None,
            })

    flags.extend(detect_document_contradictions(offer_summary, doc_data))
    return flags[:5]


def build_entity_cards(
    *,
    analysis_digest: Optional[Dict[str, Any]] = None,
    line_data: Optional[Dict[str, Any]] = None,
    offer_summary: Optional[Dict[str, Any]] = None,
    portal_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Build compact structured `entity_card` objects (price benchmark, bordereau line)."""
    cards: List[Dict[str, Any]] = []

    if isinstance(analysis_digest, dict):
        rec_p = analysis_digest.get("recommended_price") if isinstance(analysis_digest.get("recommended_price"), dict) else {}
        if rec_p.get("selling_price_ttc") or rec_p.get("full_cost_ht"):
            metrics: List[Dict[str, str]] = []
            if rec_p.get("full_cost_ht") is not None:
                metrics.append({"label": "Coût HT", "value": f"{float(rec_p['full_cost_ht']):,.0f} DH".replace(",", " ")})
            if rec_p.get("selling_price_ttc") is not None:
                metrics.append({"label": "Offre TTC", "value": f"{float(rec_p['selling_price_ttc']):,.0f} DH".replace(",", " ")})
            if rec_p.get("margin_pct") is not None:
                metrics.append({"label": "Marge", "value": f"{float(rec_p['margin_pct']):.1f}%"})
            cards.append({
                "v": 1,
                "kind": "price_benchmark",
                "title": "Repère prix · Analyse",
                "confidence": str(analysis_digest.get("confidence") or "INDICATIF"),
                "metrics": metrics,
                "action_label": "Ouvrir le rapport",
                "action_url": f"/dossier/{portal_id}/analyse" if portal_id else None,
            })

    if isinstance(line_data, dict):
        lines = line_data.get("lines") or []
        if lines and len(lines) <= 2:
            for ln in lines[:2]:
                if not isinstance(ln, dict):
                    continue
                cards.append({
                    "v": 1,
                    "kind": "line_item",
                    "title": f"BPDE · ligne {ln.get('line_no')}",
                    "subtitle": str(ln.get("designation") or "")[:120],
                    "confidence": "VERIFIED",
                    "metrics": [
                        {"label": "Quantité", "value": f"{float(ln.get('quantity') or 0):g} {ln.get('unit') or ''}".strip()},
                    ],
                    "action_label": "Chiffrer dans Annexe A",
                    "action_url": f"#annex-pricing-card" if portal_id else None,
                })

    if isinstance(offer_summary, dict) and offer_summary.get("buyer") and not cards:
        cards.append({
            "v": 1,
            "kind": "buyer_profile",
            "title": str(offer_summary["buyer"])[:80],
            "confidence": "VERIFIED",
            "metrics": [
                {"label": "Lignes", "value": str(offer_summary.get("line_items_count") or 0)},
            ],
            "action_label": "Fiche acheteur",
            "action_url": None,
        })

    return cards[:3]


def build_confirm_actions(
    *,
    intent: str,
    analysis_cta: Optional[Dict[str, Any]],
    portal_id: Optional[int],
    source_type: str = "bdc",
) -> List[Dict[str, Any]]:
    """Suggest human-in-the-loop `confirm_action` cards for heavy/costly operations."""
    if portal_id is None:
        return []
    actions: List[Dict[str, Any]] = []
    if isinstance(analysis_cta, dict) and analysis_cta.get("status") == "missing" and intent in ("offer_qa", "pricing", "dce_clause", "validator"):
        actions.append({
            "v": 1,
            "action_id": f"run_analysis:{portal_id}",
            "kind": "navigate",
            "label": "Lancer l'analyse complète",
            "description": "Génère le verdict, les risques, le registre documentaire 4+1 et les fourchettes de prix.",
            "confirm_label": "Lancer l'analyse",
            "target_url": analysis_cta.get("autorun_url") or f"/dossier/{portal_id}/analyse?autorun=1",
        })
    elif intent == "doc_generate":
        actions.append({
            "v": 1,
            "action_id": f"download_devis_pdf:{portal_id}",
            "kind": "navigate",
            "label": "Télécharger le Devis PDF",
            "description": "Téléchargement direct à partir du chiffrage enregistré (sans passer par le Studio).",
            "confirm_label": "Télécharger PDF",
            "target_url": f"/api/dossier/{portal_id}/preparer/download/devis_pdf?final=false",
        })
    return actions[:1]
