"""Sector dictionary quality validation & normalization (prevents low-signal or malformed terms)."""

from typing import Any, Dict, List

ALLOWED_SHORT_TECH_TOKENS = {
    "2u", "1u", "4u", "3d", "4g", "5g", "4k", "ac", "ai", "api", "bi", "bt",
    "bim", "btp", "cad", "cctv", "cpu", "crm", "dc", "dvr", "epi", "erp",
    "gps", "gpu", "gsm", "hd", "hse", "ht", "ia", "ip", "ir", "it", "lan",
    "led", "lv", "hv", "nas", "nvr", "os", "pc", "pdf", "poe", "ptz", "ram",
    "rh", "rj45", "san", "sas", "sata", "sql", "ssd", "tv", "ups", "usb",
    "vm", "vpn", "wan", "xeon", "raid", "c#", "c++", ".net",
}

GENERIC_BLACKLIST_TOKENS = {
    "achat", "travaux", "fourniture", "fournitures", "service", "services",
    "marche", "marché", "maroc", "appel", "offres", "offre", "bon", "commande",
    "divers", "autre", "autres", "test", "exemple", "article", "lot", "lots",
}


def validate_profile_dictionary(profile_data: Dict[str, Any]) -> List[str]:
    """
    Validates catalog items and negative constraints in a sector profile dict.
    Returns a list of French validation error messages (empty list when valid).
    """
    errors: List[str] = []
    catalog = profile_data.get("catalog") or []
    if not isinstance(catalog, list):
        return ["Le catalogue du secteur doit être une liste."]

    seen_global: Dict[str, set[str]] = {
        "synonyms_fr": set(),
        "synonyms_ar": set(),
        "technical_keywords": set(),
    }

    for item in catalog:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "item")
        for field in ("synonyms_fr", "synonyms_ar", "technical_keywords"):
            kws = item.get(field) or []
            for raw in kws:
                s = str(raw or "").strip()
                if not s:
                    errors.append(f"[{item_id}] Mot-clé vide détecté dans '{field}'.")
                    continue
                low = s.lower()
                if len(low) <= 1:
                    errors.append(f"[{item_id}] Jeton trop court '{s}' dans '{field}'.")
                    continue
                if low.isdigit():
                    errors.append(f"[{item_id}] Code numérique isolé '{s}' interdit dans '{field}'.")
                    continue
                if len(low) <= 3 and low not in ALLOWED_SHORT_TECH_TOKENS and field != "synonyms_ar":
                    # Allow short French/tech acronyms only when explicitly validated
                    if low in GENERIC_BLACKLIST_TOKENS or not low.isalnum():
                        errors.append(f"[{item_id}] Terme ambigu ou fragment '{s}' dans '{field}'.")
                        continue
                if low in GENERIC_BLACKLIST_TOKENS:
                    errors.append(f"[{item_id}] Mot générique sans contexte métier '{s}' dans '{field}'.")
                    continue
                if low in seen_global[field]:
                    errors.append(f"[{item_id}] Doublon '{s}' détecté dans '{field}'.")
                    continue
                seen_global[field].add(low)

    neg = profile_data.get("negative_constraints") or {}
    neg_seen: set[str] = set()
    for raw in (neg.get("keywords") or []):
        s = str(raw or "").strip()
        if not s:
            errors.append("[exclusions] Mot-clé d'exclusion vide.")
            continue
        low = s.lower()
        if len(low) <= 1 or low.isdigit():
            errors.append(f"[exclusions] Terme d'exclusion invalide '{s}'.")
            continue
        if low in neg_seen:
            errors.append(f"[exclusions] Doublon '{s}' dans les exclusions.")
            continue
        neg_seen.add(low)

    return errors


def deduplicate_profile_dictionary(profile_data: Dict[str, Any]) -> Dict[str, Any]:
    """Returns a shallow-copied profile dict with case-insensitive duplicates and blanks stripped."""
    cleaned = dict(profile_data)
    seen_fields: Dict[str, set[str]] = {
        "synonyms_fr": set(),
        "synonyms_ar": set(),
        "technical_keywords": set(),
    }
    new_catalog = []
    for item in (cleaned.get("catalog") or []):
        if not isinstance(item, dict):
            continue
        item_copy = dict(item)
        for field in ("synonyms_fr", "synonyms_ar", "technical_keywords"):
            deduped = []
            for raw in (item_copy.get(field) or []):
                s = str(raw or "").strip()
                low = s.lower()
                if not s or len(low) <= 1 or low.isdigit() or low in seen_fields[field]:
                    continue
                seen_fields[field].add(low)
                deduped.append(s)
            item_copy[field] = deduped
        new_catalog.append(item_copy)
    cleaned["catalog"] = new_catalog
    return cleaned
