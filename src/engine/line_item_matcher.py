from typing import Tuple, List, Dict, Any
from src.profiles.schema import CompanyProfileSchema
from src.engine.lexical_matcher import strip_accents, matches_normalized_term
from src.engine.sector_matcher import _WEAK_CATALOG_SINGLE_WORDS

# Short domain acronyms allowed to qualify a line item on their own when the line is short
_SHORT_CRITICAL_ACRONYMS = frozenset({
    "pc", "nvr", "dvr", "ups", "erp", "crm", "ged", "api", "bi", "ia",
    "cctv", "vpn", "vlan", "poe", "sfp",
})


class LineItemMatcher:
    """
    Stage 3: Line-Item Catalog Mapping & Bill of Materials (BOM) Coverage.
    Decomposes each individual article requested by the public buyer and determines:
    1. Can the company actually supply this specific item?
    2. What percentage of the overall consultation can the company deliver?
    Normalizes accents to ensure robust matching across Moroccan designations and specs.
    """
    @staticmethod
    def match_line_items(
        line_items: List[Dict[str, Any]], 
        profile: CompanyProfileSchema
    ) -> Tuple[float, List[Dict[str, Any]], List[str]]:
        """
        Returns:
            (coverage_score: float 0-100, 
             item_evaluations: list[dict], 
             unmatched_designations: list[str])
        """
        if not line_items:
            return 0.0, [], []

        item_evaluations = []
        matched_count = 0
        unmatched_items = []

        for item in line_items:
            desig = item.get("designation", "")
            specs = item.get("technical_specs", "") or ""
            desig_norm = strip_accents(desig).strip()
            full_item_text = strip_accents(f"{desig} {specs}").strip()
            is_short_line = len(full_item_text.split()) <= 16
            is_short_desig = bool(desig_norm) and len(desig_norm.split()) <= 10

            best_catalog_match = None
            best_matched_weight = 1.0
            highest_score = 0.0

            for cat_sku in profile.catalog:
                triggers = set(cat_sku.synonyms_fr + cat_sku.synonyms_ar + cat_sku.technical_keywords)
                matched_norm_triggers: set[str] = set()
                for trigger in triggers:
                    trig_norm = strip_accents(trigger).strip()
                    if trig_norm and matches_normalized_term(trig_norm, full_item_text):
                        matched_norm_triggers.add(trig_norm)

                hits = len(matched_norm_triggers)
                if hits == 0:
                    continue

                # Require >= 2 distinct triggers, OR 1 multi-word phrase,
                # OR 1 specific non-weak single word (len >= 4), OR 1 critical acronym on a short line/designation.
                has_phrase = any(" " in t for t in matched_norm_triggers)
                has_strong_single = any(
                    (" " not in t) and len(t) >= 4 and t not in _WEAK_CATALOG_SINGLE_WORDS
                    for t in matched_norm_triggers
                )
                has_critical_acronym = any(
                    t in _SHORT_CRITICAL_ACRONYMS
                    and (is_short_line or (is_short_desig and matches_normalized_term(t, desig_norm)))
                    for t in matched_norm_triggers
                )
                sku_qualified = hits >= 2 or has_phrase or has_strong_single or has_critical_acronym
                if not sku_qualified:
                    continue

                score = min(1.0, 0.4 + (hits * 0.2)) * cat_sku.weight
                if best_catalog_match is None or score > highest_score:
                    highest_score = score
                    best_catalog_match = cat_sku.id
                    best_matched_weight = cat_sku.weight

            is_matched = best_catalog_match is not None

            if is_matched:
                matched_count += 1
            else:
                unmatched_items.append(desig)

            item_evaluations.append({
                "item_order": item.get("item_order"),
                "designation": desig,
                "quantity": item.get("quantity"),
                "unit": item.get("unit"),
                "is_matched": is_matched,
                "matched_catalog_sku": best_catalog_match,
                "matched_weight": best_matched_weight if is_matched else 1.0,
                "confidence_score": round(highest_score * 100, 1)
            })

        total_items = len(line_items)
        coverage_ratio = (matched_count / total_items) * 100.0 if total_items > 0 else 0.0
        return round(coverage_ratio, 2), item_evaluations, unmatched_items
