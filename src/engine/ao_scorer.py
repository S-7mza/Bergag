from typing import Any, Dict, List, Optional
from src.engine.ai_diagnostician import AIAvisDiagnostician
from src.engine.lexical_matcher import LexicalMatcher


def evaluate_ao_lots(
    tender_dict: Dict[str, Any],
    ao_detail: Optional[Dict[str, Any]] = None,
    profile: Any = None,
) -> Dict[str, Any]:
    """
    Lot-level X/Y/Z evaluation for formal Appels d'Offres (AO).
    Scores each lot individually so a high-fit lot is surfaced even in multi-lot tenders.
    Uses profile-aware LexicalMatcher for non-hybrid profiles so the Software/AI-hardcoded
    AIAvisDiagnostician is only invoked when profile is None or scoring_mode == 'hybrid'.
    """
    ao_info = ao_detail or {}
    lots = ao_info.get("lots") or []
    use_lexical = profile is not None and getattr(profile, "scoring_mode", "cascade_only") != "hybrid"
    base_title = tender_dict.get("title") or ""
    profile_domain = (
        getattr(profile, "profile_name", None) or getattr(profile, "profile_id", None) or ""
        if profile is not None
        else ""
    )

    scored_lots: List[Dict[str, Any]] = []
    best_lot_score = 0.0
    best_lot_title = None

    for idx, lot in enumerate(lots, start=1):
        lot_title = lot.get("title") or f"Lot {idx}"
        combined_title = f"{base_title} — {lot_title}" if base_title else lot_title

        if use_lexical:
            passed, _, lex_score = LexicalMatcher.evaluate(f"{base_title} {lot_title}".strip(), profile)
            lot_score = float(lex_score) if passed else 0.0
            lot_domain = profile_domain
        else:
            lot_td = {
                **tender_dict,
                "title": combined_title,
                "line_items": [{"designation": lot_title, "technical_specs": lot_title}],
            }
            diag = AIAvisDiagnostician.diagnose_tender(lot_td, profile=profile)
            lot_score = float(diag.matching_rate or 0.0)
            lot_domain = diag.primary_domain

        scored_lots.append({
            **lot,
            "lot_num": lot.get("lot_num") or idx,
            "ai_fit_score": round(lot_score, 1),
            "ai_domain": lot_domain,
        })
        if lot_score > best_lot_score:
            best_lot_score = lot_score
            best_lot_title = lot_title

    if use_lexical:
        base_text = f"{base_title} {tender_dict.get('prestation_type', '')}".strip()
        base_passed, _, base_lex = LexicalMatcher.evaluate(base_text, profile)
        base_score = float(base_lex) if base_passed else 0.0
    else:
        base_diag = AIAvisDiagnostician.diagnose_tender(tender_dict, profile=profile)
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
