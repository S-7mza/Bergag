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

ART91_MAPPING_VERSION = "2026.12.annexe4.v6"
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
    elif RUNTIME_MAPPINGS_PATH.exists() and DEFAULT_MAPPINGS_PATH.exists():
        # Prefer whichever file was updated more recently (image deploy vs live Admin UI save)
        try:
            rt_mtime = RUNTIME_MAPPINGS_PATH.stat().st_mtime
            def_mtime = DEFAULT_MAPPINGS_PATH.stat().st_mtime
            target = DEFAULT_MAPPINGS_PATH if def_mtime > rt_mtime + 1.0 else RUNTIME_MAPPINGS_PATH
        except OSError:
            target = DEFAULT_MAPPINGS_PATH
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
    cleaned = (
        (text or "")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u02bc", "'")
        .replace("\u00b4", "'")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2212", "-")
        .replace("\u00a0", " ")
        .replace("\u202f", " ")
        .replace("œ", "oe")
        .replace("Œ", "oe")
        .replace("æ", "ae")
        .replace("Æ", "ae")
    )
    nfkd = unicodedata.normalize("NFKD", cleaned)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


_SIGNAL_PATTERN_CACHE: Dict[str, re.Pattern] = {}
_CATEGORY_REGEX_CACHE: Dict[str, list[Dict[str, Any]]] = {}


def _compile_phrase_fragment(term: str) -> str:
    chunks = re.split(r"([ '\-]+)", term.strip())
    out: list[str] = []
    for ch in chunks:
        if not ch:
            continue
        if re.fullmatch(r"[ '\-]+", ch):
            if "'" in ch:
                out.append(r"['\s]+")
            elif "-" in ch:
                out.append(r"[-\s]+")
            else:
                out.append(r"\s+")
        else:
            ep = re.escape(ch)
            if ch.isalpha() and len(ch) >= 5 and not ch.endswith(("s", "x")):
                out.append(f"{ep}(?:s|x)?")
            else:
                out.append(ep)
    return "".join(out)


def _build_group_pattern(terms: list[str]) -> Optional[re.Pattern]:
    cleaned = sorted({_strip_accents_lower(str(t)).strip() for t in terms if t and str(t).strip()}, key=len, reverse=True)
    if not cleaned:
        return None
    parts = [_compile_phrase_fragment(t) for t in cleaned]
    joined = "|".join(p for p in parts if p)
    if not joined:
        return None
    return re.compile(rf"(?<![a-z0-9])(?:{joined})(?:s|x)?(?![a-z0-9])")


def _catalog_fingerprint(cat: Mapping[str, Any]) -> str:
    h = 0
    for code, meta in sorted(cat.items()):
        if not isinstance(meta, dict):
            continue
        sigs = meta.get("line_item_signals") if isinstance(meta.get("line_item_signals"), dict) else {}
        tup = (
            code,
            tuple(meta.get("line_item_exclusions") or ()),
            tuple(meta.get("annexe4_exact_strings") or ()),
            tuple(sigs.get("priority") or sigs.get("high_weight") or ()),
            tuple(sigs.get("strong") or ()),
            tuple(sigs.get("contextual") or ()),
        )
        h ^= hash(tup)
    return f"{len(cat)}:{h}"


def _get_compiled_catalog(cat: Mapping[str, Any]) -> list[Dict[str, Any]]:
    fp = _catalog_fingerprint(cat)
    cached = _CATEGORY_REGEX_CACHE.get(fp)
    if cached is not None:
        return cached
    if len(_CATEGORY_REGEX_CACHE) >= 8:
        _CATEGORY_REGEX_CACHE.clear()
    compiled: list[Dict[str, Any]] = []
    for code, meta in cat.items():
        if not isinstance(meta, dict):
            continue
        sigs = meta.get("line_item_signals") if isinstance(meta.get("line_item_signals"), dict) else {}
        priority_terms = list(sigs.get("priority") or []) + list(sigs.get("high_weight") or [])
        compiled.append({
            "code": code,
            "label": meta.get("label") or code,
            "macro_category": meta.get("macro_category"),
            "excl_pat": _build_group_pattern(list(meta.get("line_item_exclusions") or [])),
            "exact_pat": _build_group_pattern(list(meta.get("annexe4_exact_strings") or [])),
            "priority_pat": _build_group_pattern(priority_terms),
            "strong_pat": _build_group_pattern(list(sigs.get("strong") or [])),
            "ctx_pat": _build_group_pattern(list(sigs.get("contextual") or [])),
        })
    _CATEGORY_REGEX_CACHE[fp] = compiled
    return compiled


def match_annexe4_signals(
    text: Optional[str],
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
    *,
    macro_category_hint: Optional[str] = None,
    title_text: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Advisory matcher using `annexe4_exact_strings`, `line_item_signals` (priority/strong/contextual),
    and `line_item_exclusions` over combined title + line-item detail text.
    Uses compiled per-category word-boundary regexes and requires >=1 exact/priority/strong match
    or >=2 contextual matches to prevent single-token false positives.
    """
    norm_txt = _strip_accents_lower(text or "")
    if not norm_txt.strip():
        return None
    norm_title = _strip_accents_lower(title_text or "") if title_text else ""
    cat = dict(annexe4_catalog) if annexe4_catalog is not None else dict(load_art91_mappings().get("annexe4_catalog") or {})
    compiled = _get_compiled_catalog(cat)
    macro_hint_norm = _strip_accents_lower(macro_category_hint or "").strip()
    best: Optional[Dict[str, Any]] = None
    best_score = 0

    for entry in compiled:
        excl_pat = entry["excl_pat"]
        if excl_pat is not None and excl_pat.search(norm_txt):
            continue
        score = 0
        strong_hits = 0
        contextual_hits = 0
        matched: list[str] = []

        if entry["exact_pat"] is not None:
            hits = list(dict.fromkeys(entry["exact_pat"].findall(norm_txt)))
            if hits:
                score += 6 * len(hits)
                strong_hits += len(hits)
                matched.extend(hits)
        if entry["priority_pat"] is not None:
            hits = list(dict.fromkeys(entry["priority_pat"].findall(norm_txt)))
            if hits:
                score += 5 * len(hits)
                strong_hits += len(hits)
                matched.extend(hits)
        if entry["strong_pat"] is not None:
            hits = list(dict.fromkeys(entry["strong_pat"].findall(norm_txt)))
            if hits:
                score += 3 * len(hits)
                strong_hits += len(hits)
                matched.extend(hits)
        if entry["ctx_pat"] is not None:
            hits = list(dict.fromkeys(entry["ctx_pat"].findall(norm_txt)))
            if hits:
                score += len(hits)
                contextual_hits += len(hits)
                matched.extend(hits)

        if strong_hits == 0 and contextual_hits < 2:
            continue

        if norm_title:
            title_anchor = (
                (entry["exact_pat"] is not None and entry["exact_pat"].search(norm_title))
                or (entry["priority_pat"] is not None and entry["priority_pat"].search(norm_title))
                or (entry["strong_pat"] is not None and entry["strong_pat"].search(norm_title))
            )
            if title_anchor:
                score += 2

        if macro_hint_norm and _strip_accents_lower(str(entry.get("macro_category") or "")).strip() == macro_hint_norm:
            score += 3

        if score > best_score:
            best_score = score
            best = {
                "code": entry["code"],
                "label": entry["label"],
                "macro_category": entry["macro_category"],
                "score": score,
                "matched_signals": matched[:5],
            }
    return best
