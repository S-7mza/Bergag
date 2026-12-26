"""Deterministic Moroccan AO reference-price & winner evaluator (Décret n° 2-22-431, Art. 41 & Art. 44).

Strictly pure Python math (zero LLM guesswork):
- Excessive offer threshold: > estimate * 1.20 (+20%).
- Abnormally low (OAB) offer threshold:
  * travaux: < estimate * 0.80 (-20%).
  * fournitures / services (non-études): < estimate * 0.75 (-25%).
  * etudes: automatic -25% OAB exclusion does NOT apply (Art. 44 exception).
- Reference price: P_ref = (estimate + mean(conforming_offers)) / 2.
- Winner: highest conforming offer <= P_ref (fallback: lowest conforming offer > P_ref).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


def _parse_amount(raw: str) -> Optional[float]:
    s = (raw or "").replace("\u202f", "").replace("\u00a0", "").replace(" ", "").strip()
    if not s:
        return None
    if "," in s and "." not in s:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", s):
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        val = float(s)
        return val if val > 0 else None
    except ValueError:
        return None


def extract_reference_price_inputs_from_text(text: str) -> Optional[Dict[str, Any]]:
    """Detect structured AO simulation inputs (estimate + competitor offers [+ our offer]) in user text."""
    raw = str(text or "").replace("\u202f", " ").replace("\u00a0", " ")
    low = raw.lower()
    m_est = re.search(
        r"estimation\s*(?:de\s*)?(?:est\s*(?:de\s*)?)?(:?\s*)(\d[\d\s.,]{3,16})",
        low,
    )
    if not m_est:
        return None
    estimate = _parse_amount(m_est.group(2))
    if not estimate or estimate < 10000:
        return None

    # Determine category
    if "travaux" in low:
        category = "travaux"
    elif "étude" in low or "etude" in low:
        category = "etudes"
    elif "service" in low:
        category = "services"
    else:
        category = "fournitures"

    # Extract our offer (e.g., "si nous proposons 965 000" / "montons à 990 000" / "notre offre 965 000")
    our_offer: Optional[float] = None
    m_our = re.search(
        r"(?:nous\s+(?:proposons|montons\s+[àa]|offrons|soumissionnons\s+[àa])|notre\s+offre\s*(?:est\s*(?:de|[àa])?)?)\s*(\d[\d\s.,]{3,16})",
        low,
    )
    if m_our:
        our_offer = _parse_amount(m_our.group(1))

    # Extract all large candidate monetary amounts (exclude estimate and our_offer)
    all_nums: List[Tuple[float, int, int]] = []
    for m in re.finditer(r"\b(\d{1,3}(?:[ ]\d{3})+|\d{5,9})(?:[.,]\d{1,2})?\b", raw):
        val = _parse_amount(m.group(0))
        if val is not None and val >= 10000:
            all_nums.append((val, m.start(), m.end()))

    est_start, est_end = m_est.span(2)
    our_span = m_our.span(1) if m_our else (-1, -1)
    others: List[float] = []
    for val, s_idx, e_idx in all_nums:
        if not (e_idx <= est_start or s_idx >= est_end):
            continue
        if our_span[0] >= 0 and not (e_idx <= our_span[0] or s_idx >= our_span[1]):
            continue
        # Ignore amounts identical to estimate when only appearing as a boundary description
        others.append(val)

    if len(others) < 2:
        return None
    return {
        "estimate_ttc": estimate,
        "category": category,
        "other_offers_ttc": others,
        "our_offer_ttc": our_offer,
    }


def evaluate_reference_price(
    *,
    estimate_ttc: float,
    other_offers_ttc: List[float],
    our_offer_ttc: Optional[float] = None,
    category: str = "fournitures",
) -> Dict[str, Any]:
    """Compute exact Decree 2-22-431 Art. 41/44 thresholds, reference price & winning offer."""
    est = float(estimate_ttc)
    cat = (category or "fournitures").strip().lower()
    if cat not in ("travaux", "fournitures", "services", "etudes"):
        cat = "fournitures"

    excessive_threshold = round(est * 1.20, 2)
    if cat == "travaux":
        oab_pct = 0.20
        oab_threshold: Optional[float] = round(est * 0.80, 2)
    elif cat == "etudes":
        oab_pct = 0.0
        oab_threshold = None  # Art. 44: automatic -25% OAB exclusion does NOT apply to études
    else:
        oab_pct = 0.25
        oab_threshold = round(est * 0.75, 2)

    tagged_offers: List[Dict[str, Any]] = []
    for amt in other_offers_ttc:
        tagged_offers.append({"label": "Concurrent", "amount_ttc": round(float(amt), 2), "is_ours": False})
    if our_offer_ttc is not None:
        tagged_offers.append({"label": "Notre offre", "amount_ttc": round(float(our_offer_ttc), 2), "is_ours": True})

    excluded_excessive: List[Dict[str, Any]] = []
    excluded_abnormally_low: List[Dict[str, Any]] = []
    conforming: List[Dict[str, Any]] = []

    for o in tagged_offers:
        amt = o["amount_ttc"]
        if amt > excessive_threshold:
            excluded_excessive.append({**o, "reason": "excessive (> +20%)"})
        elif oab_threshold is not None and amt < oab_threshold:
            excluded_abnormally_low.append({**o, "reason": f"anormalement basse (< -{int(oab_pct * 100)}%)"})
        else:
            conforming.append(o)

    if not conforming:
        return {
            "ok": False,
            "error": "no_conforming_offers",
            "estimate_ttc": est,
            "category": cat,
            "excessive_threshold_ttc": excessive_threshold,
            "abnormally_low_threshold_ttc": oab_threshold,
            "excluded_excessive": excluded_excessive,
            "excluded_abnormally_low": excluded_abnormally_low,
        }

    mean_conf = sum(o["amount_ttc"] for o in conforming) / len(conforming)
    ref_price = (est + mean_conf) / 2.0

    below_or_eq = [o for o in conforming if o["amount_ttc"] <= ref_price]
    above = [o for o in conforming if o["amount_ttc"] > ref_price]
    if below_or_eq:
        winner = max(below_or_eq, key=lambda o: o["amount_ttc"])
        winner_rule = "offre conforme la plus élevée inférieure ou égale au prix de référence"
    else:
        winner = min(above, key=lambda o: o["amount_ttc"])
        winner_rule = "aucune offre ≤ prix de référence — offre conforme la plus basse au-dessus"

    our_status = None
    if our_offer_ttc is not None:
        if any(o["is_ours"] for o in excluded_excessive):
            our_status = "ÉCARTÉE (excessive > +20%)"
        elif any(o["is_ours"] for o in excluded_abnormally_low):
            our_status = f"ÉCARTÉE (anormalement basse < -{int(oab_pct * 100)}%)"
        elif winner["is_ours"]:
            our_status = "GAGNANTE"
        else:
            our_status = (
                "NON RETENUE (au-dessus du prix de référence)"
                if float(our_offer_ttc) > ref_price
                else "NON RETENUE (plus éloignée du prix de référence)"
            )

    return {
        "ok": True,
        "legal_basis": "Décret n° 2-22-431 (Art. 41 & Art. 44 — vérifier conditions CPS/RC)",
        "category": cat,
        "estimate_ttc": round(est, 2),
        "excessive_threshold_ttc": excessive_threshold,
        "abnormally_low_threshold_ttc": oab_threshold,
        "etudes_oab_exception": cat == "etudes",
        "excluded_excessive": excluded_excessive,
        "excluded_abnormally_low": excluded_abnormally_low,
        "conforming_offers": sorted(conforming, key=lambda o: o["amount_ttc"]),
        "conforming_mean_ttc": round(mean_conf, 2),
        "reference_price_ttc": round(ref_price, 2),
        "winner": winner,
        "winner_rule": winner_rule,
        "our_offer_ttc": round(float(our_offer_ttc), 2) if our_offer_ttc is not None else None,
        "our_status": our_status,
    }
