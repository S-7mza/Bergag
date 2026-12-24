from typing import Any, Dict, List, Optional
from src.engine.ai_diagnostician import AIAvisDiagnostician


def evaluate_ao_lots(
    tender_dict: Dict[str, Any],
    ao_detail: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Lot-level X/Y/Z evaluation for formal Appels d'Offres (AO).
    Scores each lot individually so a high-fit IT/BI lot is surfaced even in multi-lot tenders.
    """
    ao_info = ao_detail or {}
    lots = ao_info.get("lots") or []
    scored_lots: List[Dict[str, Any]] = []
    best_lot_score = 0.0
    best_lot_title = None

    for idx, lot in enumerate(lots, start=1):
        lot_title = lot.get("title") or f"Lot {idx}"
        lot_td = {
            **tender_dict,
            "title": f"{tender_dict.get('title', '')} — {lot_title}",
            "line_items": [{"designation": lot_title, "technical_specs": lot_title}],
        }
        diag = AIAvisDiagnostician.diagnose_tender(lot_td)
        lot_score = float(diag.matching_rate or 0.0)
        scored_lots.append({
            **lot,
            "lot_num": lot.get("lot_num") or idx,
            "ai_fit_score": round(lot_score, 1),
            "ai_domain": diag.primary_domain,
        })
        if lot_score > best_lot_score:
            best_lot_score = lot_score
            best_lot_title = lot_title

    base_diag = AIAvisDiagnostician.diagnose_tender(tender_dict)
    base_score = float(base_diag.matching_rate or 0.0)
    x_score = max(base_score, best_lot_score)

    # Y: Commercial value based on estimation_mad & Mieux-disant mode (outside Art. 91)
    est = ao_info.get("estimation_mad")
    y_score = 55.0
    if est is not None:
        if est >= 1_000_000:
            y_score = 88.0
        elif est >= 500_000:
            y_score = 78.0
        elif est >= 200_000:
            y_score = 65.0
        else:
            y_score = 45.0
    attr_low = str(ao_info.get("attribution_mode") or "").lower()
    is_mieux_tech = "mieux-disant" in attr_low and "art. 43" not in attr_low
    if is_mieux_tech:
        y_score = min(100.0, y_score + 10.0)

    # Z: Win probability & RC/CPS eliminatory risks
    z_score = 68.0
    if is_mieux_tech:
        z_score += 8.0
    if ao_info.get("visite_obligatoire"):
        z_score -= 12.0
    if ao_info.get("references_requises"):
        z_score -= 8.0
    caution = ao_info.get("caution_provisoire_mad")
    if caution and caution > 50_000:
        z_score -= 10.0
    z_score = max(10.0, min(95.0, z_score))

    return {
        "best_lot_score": round(x_score, 1),
        "best_lot_title": best_lot_title,
        "scored_lots": scored_lots,
        "commercial_value_y": round(y_score, 1),
        "win_probability_z": round(z_score, 1),
    }
