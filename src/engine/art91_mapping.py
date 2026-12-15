"""Canonical Art. 91 legal-dimension mappings (Decree 2-22-431).

Strict separation from commercial Before-Sales analytics:
- `Award.sector_slug` is NEVER used as a legal Art. 91 "prestation de même nature".
- `Award.buyer_name_raw` is NEVER used alone to infer an ordonnateur / sous-ordonnateur.
- Unmapped or uncertain records remain explicitly `'unresolved'` and reviewable.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

import yaml

ART91_MAPPING_VERSION = "2026.12.annexe4.v2"
UNRESOLVED_CODE = "unresolved"
STATUTORY_MACRO_CATEGORIES = ("Travaux", "Fournitures", "Services")
DEFAULT_MAPPINGS_PATH = Path(__file__).resolve().parent.parent / "profiles" / "art91_mappings.yaml"
RUNTIME_MAPPINGS_PATH = Path("data/art91_mappings.yaml")


@lru_cache(maxsize=4)
def load_art91_mappings(path_str: Optional[str] = None) -> Dict[str, Any]:
    """
    Loads official Decree 2-22-431 (Annexe 4) legal_natures and verified authority_scopes.
    Commercial profile YAMLs (src/profiles/configs/*.yaml) are NEVER used as legal categories.
    """
    if path_str:
        target = Path(path_str)
    elif RUNTIME_MAPPINGS_PATH.exists():
        target = RUNTIME_MAPPINGS_PATH
    else:
        target = DEFAULT_MAPPINGS_PATH
    if not target.exists():
        return {
            "version": ART91_MAPPING_VERSION,
            "annexe4_catalog": {},
            "legal_natures": {},
            "authority_scopes": {},
        }
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except Exception:
        raw = {}
    return {
        "version": str(raw.get("version") or ART91_MAPPING_VERSION),
        "annexe4_catalog": dict(raw.get("annexe4_catalog") or {}),
        "legal_natures": dict(raw.get("legal_natures") or {}),
        "authority_scopes": dict(raw.get("authority_scopes") or {}),
    }


def _norm_key(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.strip()).upper()


def resolve_budget_year(
    published_at: Optional[datetime],
    *,
    fiscal_year_hint: Optional[int] = None,
) -> Optional[int]:
    """Resolves explicit budget/fiscal year without guessing from missing dates."""
    if isinstance(fiscal_year_hint, int) and 2000 <= fiscal_year_hint <= 2100:
        return fiscal_year_hint
    if isinstance(published_at, datetime):
        return int(published_at.year)
    return None


def resolve_authority_scope(
    buyer_name_raw: Optional[str],
    *,
    ordonnateur_hint: Optional[str] = None,
    explicit_authority_map: Optional[Mapping[str, str]] = None,
    mapping_version: str = ART91_MAPPING_VERSION,
) -> Dict[str, Any]:
    """
    Resolves verified ordonnateur / sous-ordonnateur scope.
    Never infers legal authority from buyer display name without an explicit reviewed mapping.
    """
    if ordonnateur_hint and ordonnateur_hint.strip():
        clean_hint = re.sub(r"\s+", " ", ordonnateur_hint.strip())
        slug = re.sub(r"[^a-z0-9]+", "_", clean_hint.lower()).strip("_")[:64] or UNRESOLVED_CODE
        if slug != UNRESOLVED_CODE:
            return {
                "authority_scope_key": slug,
                "authority_label": clean_hint,
                "mapping_status": "resolved_source",
                "confidence": 1.0,
                "reason": "Ordonnateur / sous-ordonnateur issu d'un champ source explicite.",
                "mapping_version": mapping_version,
            }

    norm_buyer = _norm_key(buyer_name_raw)
    if norm_buyer and explicit_authority_map:
        normalized_map = {_norm_key(k): v for k, v in explicit_authority_map.items() if k and v}
        mapped = normalized_map.get(norm_buyer)
        if mapped and mapped.strip() and mapped.strip().lower() != UNRESOLVED_CODE:
            return {
                "authority_scope_key": mapped.strip()[:64],
                "authority_label": buyer_name_raw.strip() if buyer_name_raw else mapped.strip(),
                "mapping_status": "resolved_reviewed",
                "confidence": 0.95,
                "reason": "Correspondance ordonnateur vérifiée dans la table de mapping.",
                "mapping_version": mapping_version,
            }

    return {
        "authority_scope_key": UNRESOLVED_CODE,
        "authority_label": None,
        "mapping_status": UNRESOLVED_CODE,
        "confidence": 0.0,
        "reason": "Ordonnateur / sous-ordonnateur non vérifié (non inféré du nom d'affichage).",
        "mapping_version": mapping_version,
    }


def resolve_legal_nature(
    *,
    nature_raw: Optional[str] = None,
    category_raw: Optional[str] = None,
    explicit_nature_map: Optional[Mapping[str, str]] = None,
    mapping_version: str = ART91_MAPPING_VERSION,
) -> Dict[str, Any]:
    """
    Resolves verified legal Art. 91 'prestation de même nature'.
    Commercial `sector_slug` is intentionally ignored here.
    """
    if nature_raw and explicit_nature_map:
        normalized_map = {_norm_key(k): v for k, v in explicit_nature_map.items() if k and v}
        mapped = normalized_map.get(_norm_key(nature_raw))
        if mapped and mapped.strip() and mapped.strip().lower() != UNRESOLVED_CODE:
            return {
                "legal_nature_code": mapped.strip()[:64],
                "legal_nature_label": nature_raw.strip(),
                "mapping_status": "resolved_reviewed",
                "confidence": 0.95,
                "reason": "Nature juridique Art. 91 mappée depuis la nomenclature officielle.",
                "mapping_version": mapping_version,
            }

    if category_raw and explicit_nature_map:
        normalized_map = {_norm_key(k): v for k, v in explicit_nature_map.items() if k and v}
        mapped = normalized_map.get(_norm_key(category_raw))
        if mapped and mapped.strip() and mapped.strip().lower() != UNRESOLVED_CODE:
            return {
                "legal_nature_code": mapped.strip()[:64],
                "legal_nature_label": category_raw.strip(),
                "mapping_status": "resolved_reviewed",
                "confidence": 0.85,
                "reason": "Nature juridique Art. 91 mappée depuis la catégorie source.",
                "mapping_version": mapping_version,
            }

    return {
        "legal_nature_code": UNRESOLVED_CODE,
        "legal_nature_label": None,
        "mapping_status": UNRESOLVED_CODE,
        "confidence": 0.0,
        "reason": "Nature juridique Art. 91 non mappée (le secteur commercial YAML ne vaut pas nature légale).",
        "mapping_version": mapping_version,
    }


def resolve_art91_dimensions(
    *,
    published_at: Optional[datetime],
    buyer_name_raw: Optional[str],
    fiscal_year_hint: Optional[int] = None,
    ordonnateur_hint: Optional[str] = None,
    nature_raw: Optional[str] = None,
    category_raw: Optional[str] = None,
    explicit_authority_map: Optional[Mapping[str, str]] = None,
    explicit_nature_map: Optional[Mapping[str, str]] = None,
    mapping_version: str = ART91_MAPPING_VERSION,
) -> Dict[str, Any]:
    """Resolves canonical `(budget_year, authority_scope_key, legal_nature_code)` without guessing."""
    yr = resolve_budget_year(published_at, fiscal_year_hint=fiscal_year_hint)
    auth = resolve_authority_scope(
        buyer_name_raw,
        ordonnateur_hint=ordonnateur_hint,
        explicit_authority_map=explicit_authority_map,
        mapping_version=mapping_version,
    )
    nat = resolve_legal_nature(
        nature_raw=nature_raw,
        category_raw=category_raw,
        explicit_nature_map=explicit_nature_map,
        mapping_version=mapping_version,
    )
    fully_resolved = (
        yr is not None
        and auth["authority_scope_key"] != UNRESOLVED_CODE
        and nat["legal_nature_code"] != UNRESOLVED_CODE
    )
    return {
        "budget_year": yr,
        "authority_scope_key": auth["authority_scope_key"],
        "authority": auth,
        "legal_nature_code": nat["legal_nature_code"],
        "legal_nature": nat,
        "is_fully_resolved": fully_resolved,
        "mapping_version": mapping_version,
    }


def _strip_accents_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


_SIGNAL_PATTERN_CACHE: Dict[str, re.Pattern] = {}


def _compile_signal_pattern(norm_kw: str) -> re.Pattern:
    pat = _SIGNAL_PATTERN_CACHE.get(norm_kw)
    if pat is None:
        escaped = re.escape(norm_kw.strip())
        # Allow flexible whitespace between multi-word phrases and optional French plural s/x at end
        escaped = re.sub(r"\\ +", r"\\s+", escaped)
        pat = re.compile(rf"(?<![a-z0-9]){escaped}(?:s|x)?(?![a-z0-9])")
        _SIGNAL_PATTERN_CACHE[norm_kw] = pat
    return pat


def _signal_matches(norm_kw: str, norm_txt: str) -> bool:
    if not norm_kw:
        return False
    return bool(_compile_signal_pattern(norm_kw).search(norm_txt))


def match_annexe4_signals(
    text: Optional[str],
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Advisory matcher using `annexe4_exact_strings`, `line_item_signals` (strong/contextual),
    and `line_item_exclusions` over combined title + line-item detail text.
    Uses word-boundary matching and requires >=1 strong/exact match or >=2 contextual matches
    to prevent single-token false positives.
    """
    norm_txt = _strip_accents_lower(text or "")
    if not norm_txt.strip():
        return None
    cat = dict(annexe4_catalog) if annexe4_catalog is not None else dict(load_art91_mappings().get("annexe4_catalog") or {})
    best: Optional[Dict[str, Any]] = None
    best_score = 0

    for code, meta in cat.items():
        if not isinstance(meta, dict):
            continue
        excls = meta.get("line_item_exclusions") or []
        if any(_signal_matches(_strip_accents_lower(str(ex)), norm_txt) for ex in excls if ex):
            continue
        score = 0
        strong_hits = 0
        contextual_hits = 0
        matched: list[str] = []
        for exact in (meta.get("annexe4_exact_strings") or []):
            nk = _strip_accents_lower(str(exact))
            if nk and _signal_matches(nk, norm_txt):
                score += 6
                strong_hits += 1
                matched.append(str(exact))
        sigs = meta.get("line_item_signals") if isinstance(meta.get("line_item_signals"), dict) else {}
        for kw in (sigs.get("strong") or []):
            nk = _strip_accents_lower(str(kw))
            if nk and _signal_matches(nk, norm_txt):
                score += 3
                strong_hits += 1
                matched.append(str(kw))
        for kw in (sigs.get("contextual") or []):
            nk = _strip_accents_lower(str(kw))
            if nk and _signal_matches(nk, norm_txt):
                score += 1
                contextual_hits += 1
                matched.append(str(kw))

        # Guard against single weak contextual word false positives
        if strong_hits == 0 and contextual_hits < 2:
            continue

        if score > best_score:
            best_score = score
            best = {
                "code": code,
                "label": meta.get("label") or code,
                "macro_category": meta.get("macro_category"),
                "score": score,
                "matched_signals": matched[:5],
            }
    return best
