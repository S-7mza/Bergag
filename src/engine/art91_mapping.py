"""Canonical Art. 91 legal-dimension mappings (Decree 2-22-431).

Strict separation from commercial Before-Sales analytics:
- `Award.sector_slug` is NEVER used as a legal Art. 91 "prestation de même nature".
- `Award.buyer_name_raw` is NEVER used alone to infer an ordonnateur / sous-ordonnateur.
- Unmapped or uncertain records remain explicitly `'unresolved'` and reviewable.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import yaml

ART91_MAPPING_VERSION = "2026.12.annexe4.v7"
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
    lowered = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    return re.sub(r"\s*,\s*", ", ", lowered)


_SIGNAL_PATTERN_CACHE: Dict[str, re.Pattern] = {}
_CATEGORY_REGEX_CACHE: Dict[str, Dict[str, Any]] = {}
_SHORT_PLURAL_NOUNS = {"kit", "lit", "sac", "bac", "lot", "pot", "rat", "fut", "cle"}


def build_art91_text_bundle(
    title_text: Optional[str],
    line_items: Optional[Iterable[Any]] = None,
    *,
    max_designations_chars: int = 2500,
    max_specs_chars: int = 2000,
) -> Dict[str, str]:
    """
    Unified text extractor shared across `buyer_radar.py`, `profiles.py`, and CI evals.
    Keeps `title`, `designation`, and `technical_specs` separate with consistent char caps
    instead of truncating at arbitrary 6x120 vs 1200 limits.
    """
    clean_title = re.sub(r"\s+", " ", (title_text or "").strip())
    desig_parts: list[str] = []
    spec_parts: list[str] = []
    preview_parts: list[str] = []

    if line_items:
        for row in line_items:
            desig = ""
            spec = ""
            if isinstance(row, Mapping):
                desig = str(row.get("designation") or "").strip()
                spec = str(row.get("technical_specs") or "").strip()
            elif isinstance(row, (tuple, list)):
                desig = str(row[0] or "").strip() if len(row) > 0 and row[0] is not None else ""
                spec = str(row[1] or "").strip() if len(row) > 1 and row[1] is not None else ""
            else:
                desig = str(getattr(row, "designation", None) or "").strip()
                spec = str(getattr(row, "technical_specs", None) or "").strip()

            if desig:
                desig_parts.append(re.sub(r"\s+", " ", desig))
            if spec:
                spec_parts.append(re.sub(r"\s+", " ", spec))
            joined = " ".join(p for p in (desig, spec) if p).strip()
            if joined:
                preview_parts.append(re.sub(r"\s+", " ", joined))

    designations_text = " | ".join(desig_parts)[:max_designations_chars]
    specs_text = " | ".join(spec_parts)[:max_specs_chars]
    detail_text = " | ".join(preview_parts)[: max_designations_chars + max_specs_chars]
    combined_text = " ".join(p for p in (clean_title, designations_text, specs_text) if p).strip()

    return {
        "title_text": clean_title,
        "designations_text": designations_text,
        "specs_text": specs_text,
        "detail_text": detail_text,
        "detail_snippet": detail_text[:320],
        "combined_text": combined_text,
    }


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
            if ch.isalpha() and len(ch) >= 6 and ch.endswith("eaux"):
                out.append(f"{re.escape(ch[:-1])}x?")
            elif ch.isalpha() and len(ch) >= 5 and ch.endswith("eau"):
                out.append(f"{re.escape(ch)}x?")
            elif ch.isalpha() and len(ch) >= 5 and ch.endswith("au"):
                out.append(f"{re.escape(ch)}x?")
            elif ch.isalpha() and len(ch) >= 5 and not ch.endswith(("s", "x")):
                out.append(f"{re.escape(ch)}(?:s|x)?")
            elif ch.lower() in _SHORT_PLURAL_NOUNS:
                out.append(f"{re.escape(ch)}s?")
            else:
                out.append(re.escape(ch))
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
            str(meta.get("default_work_type") or ""),
            tuple(meta.get("title_exclusions") or ()),
            tuple(meta.get("line_item_exclusions") or ()),
            tuple(meta.get("negative_signals") or ()),
            tuple(meta.get("annexe4_exact_strings") or ()),
            tuple(sigs.get("priority") or sigs.get("high_weight") or ()),
            tuple(sigs.get("strong") or ()),
            tuple(sigs.get("contextual") or ()),
        )
        h ^= hash(tup)
    return f"{len(cat)}:{h}"


def _norm_token_stem(tok: str) -> str:
    if len(tok) >= 6 and tok.endswith("eaux"):
        return tok[:-1]
    if len(tok) >= 5 and tok.endswith("x"):
        return tok[:-1]
    if len(tok) >= 5 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    if len(tok) == 4 and tok.endswith("s") and tok[:-1] in _SHORT_PLURAL_NOUNS:
        return tok[:-1]
    return tok


def _norm_surface_key(text: str) -> str:
    s = re.sub(r"\s+", " ", _strip_accents_lower(text)).strip()
    if not s:
        return ""
    return " ".join(_norm_token_stem(tok) for tok in s.split())


def _get_compiled_catalog(cat: Mapping[str, Any]) -> Dict[str, Any]:
    fp = _catalog_fingerprint(cat)
    cached = _CATEGORY_REGEX_CACHE.get(fp)
    if cached is not None:
        return cached
    if len(_CATEGORY_REGEX_CACHE) >= 8:
        _CATEGORY_REGEX_CACHE.clear()

    term_cat_freq: Dict[str, set[str]] = defaultdict(set)
    for code, meta in cat.items():
        if not isinstance(meta, dict):
            continue
        sigs = meta.get("line_item_signals") if isinstance(meta.get("line_item_signals"), dict) else {}
        all_terms = (
            list(meta.get("annexe4_exact_strings") or [])
            + list(sigs.get("priority") or [])
            + list(sigs.get("high_weight") or [])
            + list(sigs.get("strong") or [])
            + list(sigs.get("contextual") or [])
        )
        for raw_t in all_terms:
            sk = _norm_surface_key(str(raw_t or ""))
            if sk:
                term_cat_freq[sk].add(code)

    idf_map: Dict[str, float] = {
        sk: 1.0 / math.log2(1.0 + len(codes))
        for sk, codes in term_cat_freq.items()
    }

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
            "default_work_type": str(meta.get("default_work_type") or "").strip().lower(),
            "title_excl_pat": _build_group_pattern(list(meta.get("title_exclusions") or [])),
            "excl_pat": _build_group_pattern(list(meta.get("line_item_exclusions") or [])),
            "neg_pat": _build_group_pattern(list(meta.get("negative_signals") or [])),
            "exact_pat": _build_group_pattern(list(meta.get("annexe4_exact_strings") or [])),
            "priority_pat": _build_group_pattern(priority_terms),
            "strong_pat": _build_group_pattern(list(sigs.get("strong") or [])),
            "ctx_pat": _build_group_pattern(list(sigs.get("contextual") or [])),
        })
    bundle = {"entries": compiled, "idf_map": idf_map}
    _CATEGORY_REGEX_CACHE[fp] = bundle
    return bundle


_ACTION_COMPAT: Dict[str, Dict[str, float]] = {
    "fourniture": {
        "fourniture": 3.0,
        "installation": -1.5,
        "maintenance": -3.5,
        "service": -2.5,
        "etude": -3.5,
        "travaux": -2.0,
        "concession": -4.0,
    },
    "installation": {
        "installation": 3.0,
        "travaux": 2.0,
        "fourniture": -2.5,
        "maintenance": -3.0,
        "service": -2.5,
        "etude": -3.5,
        "concession": -4.0,
    },
    "maintenance": {
        "maintenance": 3.0,
        "fourniture": -3.5,
        "installation": -3.0,
        "travaux": -1.5,
        "etude": -3.0,
        "service": -1.0,
        "concession": -4.0,
    },
    "travaux": {
        "travaux": 3.0,
        "installation": 2.0,
        "fourniture": -2.5,
        "etude": -3.5,
        "service": -2.0,
        "maintenance": -1.0,
        "concession": -4.0,
    },
    "service": {
        "service": 3.0,
        "maintenance": 1.0,
        "etude": 0.5,
        "fourniture": -2.5,
        "travaux": -2.5,
        "installation": -2.5,
        "concession": -3.0,
    },
    "etude": {
        "etude": 3.5,
        "fourniture": -3.5,
        "travaux": -3.0,
        "installation": -3.5,
        "maintenance": -2.5,
        "concession": -4.0,
    },
    "concession": {
        "concession": 4.0,
        "fourniture": -4.0,
        "travaux": -4.0,
        "installation": -4.0,
        "maintenance": -4.0,
        "service": -2.0,
        "etude": -4.0,
    },
}

_CLAUSE_SPLIT_RE = re.compile(
    r"\b(?:"
    r"dans\s+le\s+cadre\s+(?:de\s+l['\s]?|de\s+|du\s+|des\s+|d['\s]?)|"
    r"a\s+l['\s]?occasion\s+(?:de\s+l['\s]?|de\s+|du\s+|des\s+|d['\s]?)|"
    r"en\s+marge\s+(?:de\s+l['\s]?|de\s+|du\s+|des\s+|d['\s]?)|"
    r"destines?\s+aux?|destinees?\s+aux?|au\s+profit\s+de|pour\s+le\s+compte|"
    r"pour\s+(?:l['\s]?amenagement|les?\s+travaux|la\s+realisation|l['\s]?entretien|les\s+besoins|la\s+commune)"
    r")\b"
)


def _split_title_head_purpose(norm_title: str) -> Tuple[str, str]:
    """Splits a normalized title into primary object head and trailing purpose/context clause."""
    cleaned = (norm_title or "").strip()
    if not cleaned:
        return "", ""
    parts = _CLAUSE_SPLIT_RE.split(cleaned, maxsplit=1)
    head = parts[0].strip() if parts else cleaned
    purpose = parts[1].strip() if len(parts) > 1 else ""
    return (head or cleaned), purpose


def _build_scoring_sections(
    norm_txt: str,
    norm_title: str,
    norm_desig: str,
    norm_specs: str,
) -> Tuple[list[Tuple[str, str, float]], str, str, str, bool]:
    """
    Constructs weighted scoring sections and returns `(sections, full_norm, title_scope, title_head, has_sections)`.
    When a title contains a trailing context clause (`dans le cadre de...`, `destines aux...`),
    the primary object head receives full weight (`1.6x`) while the purpose clause is downweighted (`0.35x`).
    """
    title_head, title_purpose = _split_title_head_purpose(norm_title)
    has_detail_sections = bool(norm_desig.strip() or norm_specs.strip())
    has_sections = has_detail_sections or bool(title_purpose)
    if has_sections:
        sections: list[Tuple[str, str, float]] = []
        if title_head:
            sections.append(("title_head", title_head, 1.6 if title_purpose else 1.5))
        if title_purpose:
            sections.append(("title_purpose", title_purpose, 0.35))
        if norm_desig.strip():
            sections.append(("desig", norm_desig, 1.15))
        if norm_specs.strip():
            sections.append(("specs", norm_specs, 0.75))
        if not norm_title.strip() and norm_txt.strip() and not has_detail_sections:
            sections.append(("combined", norm_txt, 1.0))
        full_norm = " ".join(s for _, s, _ in sections)
    else:
        sections = [("combined", norm_txt, 1.0)] if norm_txt.strip() else []
        full_norm = norm_txt

    if title_head:
        title_scope = title_head
    elif norm_txt.strip():
        title_scope, _ = _split_title_head_purpose(norm_txt[:220])
    else:
        title_scope = ""
    return sections, full_norm, title_scope, title_head, has_sections


def detect_title_action(title_text: Optional[str]) -> Optional[str]:
    """
    Extracts primary procurement intent from the object title (ignoring trailing purpose
    clauses like 'dans le cadre de...', 'destines aux travaux...' that describe context).
    """
    norm = _strip_accents_lower(title_text or "").strip()
    if not norm:
        return None
    head, _ = _split_title_head_purpose(norm)

    if re.search(r"\b(?:affermage|gestion\s+deleguee|occupation\s+du\s+domaine\s+public|concession)\b", head):
        return "concession"
    if re.search(r"\b(?:travaux\s+(?:divers\s+)?d['\s]?(?:impression|edition)|prestations?\s+d['\s]?impression|edition\s+et\s+pose)\b", head):
        return "service"
    if re.search(
        r"\b(?:(?:achat|acquisition|fourniture)[,\s]+et\s+(?:pose|installation|mise\s+en\s+service)|"
        r"travaux\s+d['\s]?installation|installation\s+et\s+mise\s+en\s+service)\b",
        head,
    ):
        if re.search(r"\b(?:logiciel|progiciel|tableau[x]?\s+interactif[s]?|ecran[s]?\s+interactif[s]?)\b", head) and re.search(
            r"\b(?:achat|acquisition|fourniture)\b", head
        ):
            return "fourniture"
        return "installation"
    if re.search(
        r"\b(?:etudes?\s+(?:techniques?|de\s+diagnostic|geotechniques?|relatives?)|"
        r"mission\s+d['\s]?amoa|assistance\s+a\s+maitrise\s+d['\s]?ouvrage|amoa|"
        r"audit|expertise\s+(?:technique|judiciaire)|leves?\s+topographiques?|"
        r"(?:organisation\s+d['\s]?(?:une?\s+)?)?formations?(?:\s+(?:des|du|continue|sur|en))?|"
        r"preparation\s+(?:au\s+|de\s+)?(?:toefl|ielts|toeic)|"
        r"renforcement\s+des\s+capacites)\b",
        head,
    ):
        return "etude"
    if re.search(r"^(?:location\s+d(?:e|u|es|')|transit\s+d(?:e|u|es|'))\b", head) or re.search(
        r"^la\s+location\s+d(?:e|u|es|')\b", head
    ):
        return "service"
    if (
        re.search(
            r"\b(?:billet\s+d['\s]?avion|billet\s+(?:paris|casablanca|aller)|paris\s+orly|transport\s+aerien|"
            r"titre\s+de\s+transport|hebergement|hotellerie|restauration|"
            r"campagne\s+(?:publicitaire|de\s+communication)|"
            r"pause[-\s]?cafe|traiteur|stand\s+d['\s]?exposition|grand\s+menage|ceremonie\s+d(?:e|u|es|')|"
            r"production\s+d['\s]?un\s+contenu\s+institutionnel|supports?\s+(?:de\s+communication|pour\s+affichage)|"
            r"(?:amenagement|equipement|fabrication|location)\s+(?:du|de|d['\s]?)\s*(?:deux\s+|un\s+)?stands?|"
            r"(?:demande|realisation)\s+d['\s]?analyses?|"
            r"analyses?\s+(?:physico[-\s]?chimiques?|microbiologiques?|biologiques?|medicales?))\b",
            head,
        )
        or (
            re.search(r"(?:^(?:organisation\s+d(?:e|es|')\s+|prestations?\s+d['\s]?)?receptions?\b|\borganisation\s+d(?:e|es|')\s+receptions?\b)", head)
            and not re.search(r"\breceptions?\s+(?:provisoires?|definitives?|des\s+travaux)\b", head)
        )
    ):
        return "service"
    if re.search(r"^(?:l['\s]?)?(?:achat|acquisition|approvisionnement|fournitures?\s+(?:de|du|des|d'|administratives?))\b", head):
        return "fourniture"
    if re.search(r"^(?:refection|travaux\s+de\s+refection)\b", head):
        return "travaux"
    if re.search(r"\b(?:maintenance|infogerance|depannage|vidange|rechargement|remise\s+a\s+niveau|reparation|defectueux|defectueuse|renouvellement\s+de\s+certificat)\b", head):
        if re.search(
            r"\b(?:points?\s+d['\s]?eau|installations?\s+d['\s]?eau|reseau(?:x)?\s+(?:d['\s]?eau|d['\s]?assainissement|d['\s]?eclairage)|eclairage\s+public)\b",
            head,
        ) or (
            re.search(r"\b(?:voirie|chaussee|voies|pistes?|batiments?|immeubles?|ouvrage)\b", head) and "travaux" in head
        ):
            return "travaux"
        return "maintenance"
    if re.search(r"\bentret?ien(?:\s+annuel|\s+courant|\s+et\s+reparation|\s+preventi[fv]e?)?\b", head):
        if re.search(
            r"\b(?:espaces?\s+verts?|voirie|voies|pistes?|batiments?|immeubles?|locaux\s+administratifs|logements?|complexe|salles?|magasin|ouvrage|"
            r"points?\s+d['\s]?eau|installations?\s+d['\s]?eau|reseau(?:x)?\s+(?:d['\s]?eau|d['\s]?assainissement|d['\s]?eclairage)|eclairage\s+public|puits)\b",
            head,
        ) and not re.search(r"\b(?:nettoyage|gardiennage|climatiseur|climatisation|ascenseur|vehicule|materiel\s+(?:informatique|de\s+bureau)|mobilier)\b", head):
            return "travaux"
        if re.search(r"\b(?:nettoyage|gardiennage)\b", head):
            return "service"
        return "maintenance"
    if re.search(
        r"\b(?:travaux\s+d['\s]?(?:amenagement|construction|rehabilitation|refection|peinture|voirie|vrd|genie\s+civil|assainissement|elagage|entretien)|"
        r"amenagement\s+(?:des|du|d['\s]|interieur)|genie\s+civil)\b",
        head,
    ):
        return "travaux"
    if re.search(
        r"\b(?:location\s+d(?:e|u|es|')|prestations?\s+d(?:e|u|es|')|sous[-\s]?traitance\s+d(?:e|u|es|')|"
        r"externalisation\s+d(?:e|u|es|')|nettoyage\s+des?\s+locaux|gardiennage|restauration|hebergement|"
        r"hotellerie|pause[-\s]?cafe|traiteur|billet\s+d['\s]?avion|analyses?\s+medicales?|impression\s+d(?:e|u|es|'))\b",
        head,
    ):
        return "service"
    if (
        re.search(r"^(?:l['\s]?)?(?:demande\s+d['\s]?achat|achat|acquisition|fournitures?\s+d|fourniture\s+d|approvisionnement|besoins\s+en)\b", head)
        or re.search(
            r"\b(?:demande\s+de\s+prix\s+relative\s+a\s+l['\s]?(?:achat|acquisition)|"
            r"achat\s+d|acquisition\s+d|fourniture\s+de\s+(?:materiel|fournitures|produits|denrees|carburant|mobilier|tuyaux|pieces|tenues|equipements?))\b",
            head,
        )
    ):
        return "fourniture"
    if re.search(r"\b(?:travaux|realisation\s+des\s+travaux|rehabilitation|amenagement|forage|approfondissement\s+de\s+puits|construction\s+d)\b", head):
        return "travaux"
    return None


def infer_macro_nature_layer(
    title_text: Optional[str],
    macro_category_hint: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """
    Complementary Macro-Nature triage layer (`Fournitures` / `Services` / `Travaux` / `Hors_Champ`)
    derived from the primary procurement verb (`Achat`, `Prestation`, `Travaux`, etc.) or portal macro category.
    Used ONLY for informational grouping/filtering when specific Annexe 4 line signals are unresolved;
    never counted toward legal 500k Art. 91 ceilings.
    """
    act = detect_title_action(title_text)
    if act == "fourniture":
        return {"macro_category": "Fournitures", "icon": "📦", "detected_action": act, "label": "Macro : Fournitures (Annexe 4 à préciser)"}
    if act in ("service", "maintenance", "etude"):
        return {"macro_category": "Services", "icon": "🛠️", "detected_action": act, "label": "Macro : Services (Annexe 4 à préciser)"}
    if act in ("travaux", "installation"):
        return {"macro_category": "Travaux", "icon": "🏗️", "detected_action": act, "label": "Macro : Travaux (Annexe 4 à préciser)"}
    if act == "concession":
        return {"macro_category": "Hors_Champ", "icon": "⚖️", "detected_action": act, "label": "Hors champ Art. 91 (Concession / Affermage)"}

    macro_norm = _strip_accents_lower(macro_category_hint or "").strip()
    if macro_norm == "fournitures":
        return {"macro_category": "Fournitures", "icon": "📦", "detected_action": None, "label": "Macro portail : Fournitures (Annexe 4 à préciser)"}
    if macro_norm == "services":
        return {"macro_category": "Services", "icon": "🛠️", "detected_action": None, "label": "Macro portail : Services (Annexe 4 à préciser)"}
    if macro_norm == "travaux":
        return {"macro_category": "Travaux", "icon": "🏗️", "detected_action": None, "label": "Macro portail : Travaux (Annexe 4 à préciser)"}
    return {"macro_category": None, "icon": "❓", "detected_action": None, "label": "Nature indéterminée"}


def _spans_overlap(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    return not (a[1] <= b[0] or a[0] >= b[1])


def match_annexe4_signals(
    text: Optional[str],
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
    *,
    macro_category_hint: Optional[str] = None,
    title_text: Optional[str] = None,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
    min_score: float = 1.0,
    min_accept_score: float = 4.5,
    min_margin: float = 1.5,
    return_review_as_unresolved: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Span-masked, IDF-weighted, action-calibrated matcher over `annexe4_exact_strings`,
    `line_item_signals` (priority/strong/contextual), scoped exclusions (`title_exclusions`,
    `line_item_exclusions`), and soft `negative_signals`.
    Returns top candidate with `match_status` (`accepted` | `review`), `runner_up_code`,
    `margin`, `detected_action`, and `confidence`, or `None` if unresolved.
    """
    norm_txt = _strip_accents_lower(text or "")
    norm_title = _strip_accents_lower(title_text or "") if title_text else ""
    norm_desig = _strip_accents_lower(designations_text or "") if designations_text else ""
    norm_specs = _strip_accents_lower(specs_text or "") if specs_text else ""

    if not any(s.strip() for s in (norm_txt, norm_title, norm_desig, norm_specs)):
        return None

    sections, full_norm, title_scope, title_head, has_sections = _build_scoring_sections(
        norm_txt, norm_title, norm_desig, norm_specs
    )
    detected_action = detect_title_action(title_scope)

    cat = dict(annexe4_catalog) if annexe4_catalog is not None else dict(load_art91_mappings().get("annexe4_catalog") or {})
    compiled_bundle = _get_compiled_catalog(cat)
    entries = compiled_bundle["entries"]
    idf_map: Dict[str, float] = compiled_bundle["idf_map"]

    macro_hint_norm = _strip_accents_lower(macro_category_hint or "").strip()
    candidates: list[Dict[str, Any]] = []

    tier_defs = (
        ("exact_pat", 6.0, True),
        ("priority_pat", 5.0, True),
        ("strong_pat", 3.0, True),
        ("ctx_pat", 1.0, False),
    )

    for entry in entries:
        title_excl_pat = entry["title_excl_pat"]
        if title_excl_pat is not None and title_scope and title_excl_pat.search(title_scope):
            continue

        excl_pat = entry["excl_pat"]
        excl_penalty = 0.0
        if excl_pat is not None:
            if title_scope and excl_pat.search(title_scope):
                continue
            detail_excl_hits = list(dict.fromkeys(excl_pat.findall(full_norm)))
            if detail_excl_hits:
                excl_penalty += min(6.0, 3.0 * len(detail_excl_hits))

        # Track best weighted contribution per unique normalized term surface across sections
        strong_terms: Dict[str, float] = {}
        ctx_terms: Dict[str, float] = {}
        matched_display: list[str] = []
        seen_display: set[str] = set()
        strong_hits = 0
        contextual_hits = 0

        for _sec_name, sec_txt, sec_mult in sections:
            occupied: list[Tuple[int, int]] = []
            for pat_key, base_w, is_strong in tier_defs:
                pat = entry[pat_key]
                if pat is None:
                    continue
                for m in pat.finditer(sec_txt):
                    sp = m.span()
                    if any(_spans_overlap(sp, prev) for prev in occupied):
                        continue
                    occupied.append(sp)
                    raw_hit = m.group(0).strip()
                    sk = _norm_surface_key(raw_hit)
                    if not sk:
                        continue
                    idf = idf_map.get(sk, 1.0)
                    term_score = base_w * sec_mult * idf
                    if is_strong:
                        if sk not in strong_terms:
                            strong_hits += 1
                        if term_score > strong_terms.get(sk, 0.0):
                            strong_terms[sk] = term_score
                    else:
                        if sk not in strong_terms and sk not in ctx_terms:
                            contextual_hits += 1
                        if term_score > ctx_terms.get(sk, 0.0):
                            ctx_terms[sk] = term_score
                    if raw_hit not in seen_display:
                        seen_display.add(raw_hit)
                        matched_display.append(raw_hit)

        entry_work = entry.get("default_work_type") or ""
        entry_macro_norm = _strip_accents_lower(str(entry.get("macro_category") or "")).strip()
        action_compat_score = _ACTION_COMPAT.get(detected_action, {}).get(entry_work, 0.0) if (detected_action and entry_work) else 0.0
        macro_disagrees = bool(
            macro_hint_norm in ("travaux", "fournitures", "services")
            and entry_macro_norm in ("travaux", "fournitures", "services")
            and entry_macro_norm != macro_hint_norm
        )
        action_confirmed_ctx = bool(
            strong_hits == 0
            and contextual_hits == 1
            and detected_action
            and entry_work
            and action_compat_score >= 2.0
            and excl_penalty == 0.0
            and not macro_disagrees
        )
        if strong_hits == 0 and contextual_hits < 2 and not action_confirmed_ctx:
            continue

        # Sublinear dampening on contextual hits so huge lexicons cannot swamp targeted hits
        ctx_sorted = sorted(ctx_terms.values(), reverse=True)
        ctx_score = sum(v / (1.0 + 0.15 * idx) for idx, v in enumerate(ctx_sorted))
        score = sum(strong_terms.values()) + ctx_score - excl_penalty

        neg_penalty = 0.0
        neg_pat = entry["neg_pat"]
        if neg_pat is not None:
            neg_hits = list(dict.fromkeys(neg_pat.findall(full_norm)))
            if neg_hits:
                neg_penalty = min(7.0, 3.5 * len(neg_hits))
                score -= neg_penalty
        if action_confirmed_ctx and neg_penalty > 0.0:
            continue

        title_strong_hits = 0
        if title_head:
            title_occupied: list[Tuple[int, int]] = []
            for pat_key in ("exact_pat", "priority_pat", "strong_pat"):
                t_pat = entry[pat_key]
                if t_pat is None:
                    continue
                for tm in t_pat.finditer(title_head):
                    sp = tm.span()
                    if any(_spans_overlap(sp, prev) for prev in title_occupied):
                        continue
                    title_occupied.append(sp)
                    title_strong_hits += 1
            if not has_sections and title_strong_hits > 0:
                score += 1.5 * min(title_strong_hits, 2)

        heuristic_adj = action_compat_score
        if macro_hint_norm in ("travaux", "fournitures", "services") and entry_macro_norm in ("travaux", "fournitures", "services"):
            if entry_macro_norm == macro_hint_norm:
                heuristic_adj += 3.0
            else:
                heuristic_adj -= 2.5

        # Cap heuristic action+macro penalty at -3.0 and never let heuristic priors erase
        # a genuine strong domain match (when no explicit negative/exclusion penalty fired)
        if heuristic_adj < -3.0:
            heuristic_adj = -3.0
        score += heuristic_adj
        if strong_hits >= 1 and excl_penalty == 0.0 and neg_penalty == 0.0 and score < 1.5:
            score = 1.5

        if score < min_score:
            continue

        max_span_len = max((len(s) for s in matched_display), default=0)
        candidates.append({
            "code": entry["code"],
            "label": entry["label"],
            "macro_category": entry["macro_category"],
            "score": round(score, 2),
            "matched_signals": matched_display[:5],
            "action_confirmed": action_confirmed_ctx,
            "_title_hits": title_strong_hits,
            "_max_span_len": max_span_len,
        })

    if not candidates:
        return None

    candidates.sort(key=lambda c: (-c["score"], -c["_title_hits"], -c["_max_span_len"]))
    best = {k: v for k, v in candidates[0].items() if not k.startswith("_")}
    if len(candidates) > 1:
        second = candidates[1]
        best["runner_up_code"] = second["code"]
        best["runner_up_label"] = second["label"]
        best["runner_up_score"] = second["score"]
        best["margin"] = round(best["score"] - second["score"], 2)
    else:
        best["runner_up_code"] = None
        best["runner_up_label"] = None
        best["runner_up_score"] = 0.0
        best["margin"] = best["score"]

    is_clear = best["score"] >= min_accept_score and (len(candidates) == 1 or best["margin"] >= min_margin)
    best["match_status"] = "accepted" if is_clear else "review"
    best["detected_action"] = detected_action
    best["confidence"] = round(min(0.99, max(0.35, 0.45 + 0.04 * best["score"] + 0.04 * min(best["margin"], 5.0))), 2)

    if return_review_as_unresolved and best["match_status"] != "accepted":
        return None
    return best


def diagnose_annexe4_near_miss(
    text: Optional[str],
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
    *,
    macro_category_hint: Optional[str] = None,
    title_text: Optional[str] = None,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Explains WHY an unclassified BDC missed classification by scoring all categories without
    hard exclusion veto or contextual floor drops, surfacing the nearest candidate category,
    any triggered exclusion/veto terms, single-contextual hits, or action/macro penalties.
    """
    norm_txt = _strip_accents_lower(text or "")
    norm_title = _strip_accents_lower(title_text or "") if title_text else ""
    norm_desig = _strip_accents_lower(designations_text or "") if designations_text else ""
    norm_specs = _strip_accents_lower(specs_text or "") if specs_text else ""

    if not any(s.strip() for s in (norm_txt, norm_title, norm_desig, norm_specs)):
        return {
            "nearest_code": None,
            "nearest_label": None,
            "nearest_raw_score": 0.0,
            "nearest_effective_score": 0.0,
            "nearest_confirmable": False,
            "nearest_incompatible": False,
            "nearest_signals": [],
            "veto_terms": [],
            "miss_reason_code": "no_signal",
            "miss_reason": "Texte vide — aucun mot-clé Annexe 4 détectable",
            "fallback_code": None,
            "fallback_label": None,
            "fallback_score": 0.0,
        }

    sections, full_norm, title_scope, title_head, has_sections = _build_scoring_sections(
        norm_txt, norm_title, norm_desig, norm_specs
    )
    detected_action = detect_title_action(title_scope)

    cat = dict(annexe4_catalog) if annexe4_catalog is not None else dict(load_art91_mappings().get("annexe4_catalog") or {})
    compiled_bundle = _get_compiled_catalog(cat)
    entries = compiled_bundle["entries"]
    idf_map: Dict[str, float] = compiled_bundle["idf_map"]
    macro_hint_norm = _strip_accents_lower(macro_category_hint or "").strip()

    tier_defs = (
        ("exact_pat", 6.0, True),
        ("priority_pat", 5.0, True),
        ("strong_pat", 3.0, True),
        ("ctx_pat", 1.0, False),
    )

    best_miss: Optional[Dict[str, Any]] = None
    best_fallback: Optional[Dict[str, Any]] = None
    for entry in entries:
        strong_terms: Dict[str, float] = {}
        ctx_terms: Dict[str, float] = {}
        matched_display: list[str] = []
        seen_display: set[str] = set()
        strong_hits = 0
        contextual_hits = 0

        for _sec_name, sec_txt, sec_mult in sections:
            occupied: list[Tuple[int, int]] = []
            for pat_key, base_w, is_strong in tier_defs:
                pat = entry[pat_key]
                if pat is None:
                    continue
                for m in pat.finditer(sec_txt):
                    sp = m.span()
                    if any(_spans_overlap(sp, prev) for prev in occupied):
                        continue
                    occupied.append(sp)
                    raw_hit = m.group(0).strip()
                    sk = _norm_surface_key(raw_hit)
                    if not sk:
                        continue
                    idf = idf_map.get(sk, 1.0)
                    term_score = base_w * sec_mult * idf
                    if is_strong:
                        if sk not in strong_terms:
                            strong_hits += 1
                        if term_score > strong_terms.get(sk, 0.0):
                            strong_terms[sk] = term_score
                    else:
                        if sk not in strong_terms and sk not in ctx_terms:
                            contextual_hits += 1
                        if term_score > ctx_terms.get(sk, 0.0):
                            ctx_terms[sk] = term_score
                    if raw_hit not in seen_display:
                        seen_display.add(raw_hit)
                        matched_display.append(raw_hit)

        veto_terms: list[str] = []
        if title_scope:
            if entry["title_excl_pat"] is not None:
                veto_terms.extend(entry["title_excl_pat"].findall(title_scope))
            if entry["excl_pat"] is not None:
                veto_terms.extend(entry["excl_pat"].findall(title_scope))
        veto_terms = list(dict.fromkeys(v.strip() for v in veto_terms if v and v.strip()))

        if strong_hits == 0 and contextual_hits == 0:
            continue

        ctx_sorted = sorted(ctx_terms.values(), reverse=True)
        ctx_score = sum(v / (1.0 + 0.15 * idx) for idx, v in enumerate(ctx_sorted))
        raw_score = sum(strong_terms.values()) + ctx_score

        penalties = 0.0
        penalty_notes: list[str] = []
        if entry["excl_pat"] is not None and not veto_terms:
            d_excl = list(dict.fromkeys(entry["excl_pat"].findall(full_norm)))
            if d_excl:
                penalties += min(6.0, 3.0 * len(d_excl))
                penalty_notes.append(f"exclusion détail: {', '.join(d_excl[:2])}")
        if entry["neg_pat"] is not None:
            n_hits = list(dict.fromkeys(entry["neg_pat"].findall(full_norm)))
            if n_hits:
                penalties += min(7.0, 3.5 * len(n_hits))
                penalty_notes.append(f"négatifs: {', '.join(n_hits[:2])}")

        entry_work = entry.get("default_work_type") or ""
        act_adj = _ACTION_COMPAT.get(detected_action, {}).get(entry_work, 0.0) if (detected_action and entry_work) else 0.0
        if act_adj < 0:
            penalty_notes.append(f"action '{detected_action}' vs '{entry_work}' ({act_adj:+.1f})")

        entry_macro_norm = _strip_accents_lower(str(entry.get("macro_category") or "")).strip()
        mac_adj = 0.0
        if macro_hint_norm in ("travaux", "fournitures", "services") and entry_macro_norm in ("travaux", "fournitures", "services"):
            mac_adj = 3.0 if entry_macro_norm == macro_hint_norm else -2.5
            if mac_adj < 0:
                penalty_notes.append(f"macro '{macro_category_hint}' vs '{entry.get('macro_category')}' (-2.5)")

        eff_score = raw_score - penalties + act_adj + mac_adj

        if veto_terms:
            reason_code = "title_veto"
            reason_txt = f"Veto titre (« {', '.join(veto_terms[:3])} »)"
        elif strong_hits == 0 and contextual_hits == 1:
            reason_code = "single_contextual_hit"
            reason_txt = f"1 seul signal contextuel (« {matched_display[0] if matched_display else ''} ») — requiert ≥2 ou un signal strong"
        elif penalties > 0 or act_adj < 0 or mac_adj < 0:
            reason_code = "penalized_below_floor"
            reason_txt = f"Sous le seuil après pénalités ({'; '.join(penalty_notes[:2])})"
        else:
            reason_code = "below_score_floor"
            reason_txt = f"Score insuffisant ({round(eff_score, 2)} < 1.0)"

        has_domain_mismatch = (act_adj < 0) or (mac_adj < 0)
        is_confirmable = bool((not veto_terms) and (not has_domain_mismatch) and (eff_score > 0.0))

        # Rank near-misses prioritizing domain-compatible (action/macro aligned & positive effective score) candidates first
        rank_tuple = (
            1 if (not has_domain_mismatch and eff_score > 0) else 0,
            1 if (not veto_terms and eff_score > 0) else 0,
            round(raw_score, 2),
            strong_hits,
            contextual_hits,
            1 if veto_terms else 0,
            round(eff_score, 2),
        )
        if best_miss is None or rank_tuple > best_miss["_rank"]:
            best_miss = {
                "nearest_code": entry["code"],
                "nearest_label": entry["label"],
                "nearest_raw_score": round(raw_score, 2),
                "nearest_effective_score": round(eff_score, 2),
                "nearest_confirmable": is_confirmable,
                "nearest_incompatible": bool(has_domain_mismatch or eff_score <= 0.0),
                "nearest_signals": matched_display[:4],
                "veto_terms": veto_terms[:4],
                "miss_reason_code": reason_code,
                "miss_reason": reason_txt,
                "_rank": rank_tuple,
            }

        if not veto_terms and not has_domain_mismatch and eff_score > 0:
            fb_rank = (round(eff_score, 2), round(raw_score, 2), strong_hits, contextual_hits)
            if best_fallback is None or fb_rank > best_fallback["_fb_rank"]:
                best_fallback = {
                    "fallback_code": entry["code"],
                    "fallback_label": entry["label"],
                    "fallback_score": round(max(0.5, eff_score), 2),
                    "_fb_rank": fb_rank,
                }

    if best_miss is None:
        return {
            "nearest_code": None,
            "nearest_label": None,
            "nearest_raw_score": 0.0,
            "nearest_effective_score": 0.0,
            "nearest_confirmable": False,
            "nearest_incompatible": False,
            "nearest_signals": [],
            "veto_terms": [],
            "miss_reason_code": "no_signal",
            "miss_reason": "Aucun signal YAML correspondant dans l'objet ni le bordereau",
            "fallback_code": None,
            "fallback_label": None,
            "fallback_score": 0.0,
        }

    best_miss.pop("_rank", None)
    if best_fallback is not None:
        best_miss["fallback_code"] = best_fallback["fallback_code"]
        best_miss["fallback_label"] = best_fallback["fallback_label"]
        best_miss["fallback_score"] = best_fallback["fallback_score"]
    else:
        best_miss["fallback_code"] = None
        best_miss["fallback_label"] = None
        best_miss["fallback_score"] = 0.0
    return best_miss


def rank_annexe4_candidates(
    text: Optional[str],
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
    *,
    macro_category_hint: Optional[str] = None,
    title_text: Optional[str] = None,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Scores and ranks ALL Annexe 4 categories for a contract so analysts can pick the best segment."""
    norm_txt = _strip_accents_lower(text or "")
    norm_title = _strip_accents_lower(title_text or "") if title_text else ""
    norm_desig = _strip_accents_lower(designations_text or "") if designations_text else ""
    norm_specs = _strip_accents_lower(specs_text or "") if specs_text else ""

    sections, full_norm, title_scope, title_head, has_sections = _build_scoring_sections(
        norm_txt, norm_title, norm_desig, norm_specs
    )
    detected_action = detect_title_action(title_scope)

    cat = dict(annexe4_catalog) if annexe4_catalog is not None else dict(load_art91_mappings().get("annexe4_catalog") or {})
    compiled_bundle = _get_compiled_catalog(cat)
    entries = compiled_bundle["entries"]
    idf_map: Dict[str, float] = compiled_bundle["idf_map"]
    macro_hint_norm = _strip_accents_lower(macro_category_hint or "").strip()

    tier_defs = (
        ("exact_pat", 6.0, True),
        ("priority_pat", 5.0, True),
        ("strong_pat", 3.0, True),
        ("ctx_pat", 1.0, False),
    )

    ranked: list[Dict[str, Any]] = []
    for entry in entries:
        strong_terms: Dict[str, float] = {}
        ctx_terms: Dict[str, float] = {}
        matched_display: list[str] = []
        seen_display: set[str] = set()
        strong_hits = 0
        contextual_hits = 0

        for _sec_name, sec_txt, sec_mult in sections:
            occupied: list[Tuple[int, int]] = []
            for pat_key, base_w, is_strong in tier_defs:
                pat = entry[pat_key]
                if pat is None:
                    continue
                for m in pat.finditer(sec_txt):
                    sp = m.span()
                    if any(_spans_overlap(sp, prev) for prev in occupied):
                        continue
                    occupied.append(sp)
                    raw_hit = m.group(0).strip()
                    sk = _norm_surface_key(raw_hit)
                    if not sk:
                        continue
                    idf = idf_map.get(sk, 1.0)
                    term_score = base_w * sec_mult * idf
                    if is_strong:
                        if sk not in strong_terms:
                            strong_hits += 1
                        if term_score > strong_terms.get(sk, 0.0):
                            strong_terms[sk] = term_score
                    else:
                        if sk not in strong_terms and sk not in ctx_terms:
                            contextual_hits += 1
                        if term_score > ctx_terms.get(sk, 0.0):
                            ctx_terms[sk] = term_score
                    if raw_hit not in seen_display:
                        seen_display.add(raw_hit)
                        matched_display.append(raw_hit)

        veto_terms: list[str] = []
        if title_scope:
            if entry["title_excl_pat"] is not None:
                veto_terms.extend(entry["title_excl_pat"].findall(title_scope))
            if entry["excl_pat"] is not None:
                veto_terms.extend(entry["excl_pat"].findall(title_scope))
        veto_terms = list(dict.fromkeys(v.strip() for v in veto_terms if v and v.strip()))

        ctx_sorted = sorted(ctx_terms.values(), reverse=True)
        ctx_score = sum(v / (1.0 + 0.15 * idx) for idx, v in enumerate(ctx_sorted))
        raw_score = sum(strong_terms.values()) + ctx_score

        penalties_notes: list[str] = []
        if veto_terms:
            penalties_notes.append(f"Veto titre : {', '.join(veto_terms[:2])}")

        excl_penalty = 0.0
        if entry["excl_pat"] is not None and not veto_terms and full_norm:
            d_excl = list(dict.fromkeys(entry["excl_pat"].findall(full_norm)))
            if d_excl:
                excl_penalty = min(6.0, 3.0 * len(d_excl))
                penalties_notes.append(f"Exclusion détail : {', '.join(d_excl[:2])}")

        neg_penalty = 0.0
        if entry["neg_pat"] is not None and full_norm:
            n_hits = list(dict.fromkeys(entry["neg_pat"].findall(full_norm)))
            if n_hits:
                neg_penalty = min(7.0, 3.5 * len(n_hits))
                penalties_notes.append(f"Négatif : {', '.join(n_hits[:2])}")

        title_strong_hits = 0
        if title_head:
            t_occ: list[Tuple[int, int]] = []
            for pk in ("exact_pat", "priority_pat", "strong_pat"):
                t_pat = entry[pk]
                if t_pat is None:
                    continue
                for tm in t_pat.finditer(title_head):
                    sp = tm.span()
                    if any(_spans_overlap(sp, prev) for prev in t_occ):
                        continue
                    t_occ.append(sp)
                    title_strong_hits += 1

        entry_work = entry.get("default_work_type") or ""
        act_adj = _ACTION_COMPAT.get(detected_action, {}).get(entry_work, 0.0) if (detected_action and entry_work) else 0.0
        if act_adj < 0:
            penalties_notes.append(f"Action '{detected_action}' vs '{entry_work}' ({act_adj:+.1f})")

        entry_macro_norm = _strip_accents_lower(str(entry.get("macro_category") or "")).strip()
        mac_adj = 0.0
        if macro_hint_norm in ("travaux", "fournitures", "services") and entry_macro_norm in ("travaux", "fournitures", "services"):
            mac_adj = 3.0 if entry_macro_norm == macro_hint_norm else -2.5
            if mac_adj < 0:
                penalties_notes.append(f"Macro '{macro_category_hint}' vs '{entry.get('macro_category')}' (-2.5)")

        compat_adj = act_adj + mac_adj
        if raw_score > 0:
            score = raw_score - excl_penalty - neg_penalty
            if not has_sections and title_strong_hits > 0 and not veto_terms:
                score += 1.5 * min(title_strong_hits, 2)
            eff_adj = max(-3.0, compat_adj)
            score += eff_adj
            if strong_hits >= 1 and not veto_terms and excl_penalty == 0.0 and neg_penalty == 0.0 and score < 1.5:
                score = 1.5
            if veto_terms:
                score = min(score, -1.0)
        else:
            score = 0.0

        if veto_terms:
            status = "vetoed"
        elif (strong_hits >= 1 or contextual_hits >= 2) and score >= 1.5:
            status = "accepted"
        elif raw_score > 0:
            status = "near_miss"
        elif compat_adj > 0:
            status = "compatible"
        else:
            status = "unmatched"

        has_hits = raw_score > 0
        tier_bucket = 2 if (has_hits and not veto_terms) else (1 if (not veto_terms and compat_adj >= 0) else 0)
        ranked.append({
            "code": entry["code"],
            "label": entry["label"],
            "macro_category": entry["macro_category"],
            "score": round(score, 2),
            "raw_score": round(raw_score, 2),
            "compat_adj": round(compat_adj, 2),
            "status": status,
            "matched_signals": matched_display[:4],
            "penalties": penalties_notes[:3],
            "_sort": (
                tier_bucket,
                round(score, 2),
                round(compat_adj, 2),
                title_strong_hits,
                round(raw_score, 2),
                entry["code"],
            ),
        })

    ranked.sort(key=lambda c: (-c["_sort"][0], -c["_sort"][1], -c["_sort"][2], -c["_sort"][3], -c["_sort"][4], c["_sort"][5]))
    for idx, item in enumerate(ranked, 1):
        item.pop("_sort", None)
        item["rank"] = idx

    return {
        "detected_action": detected_action,
        "candidates": ranked,
    }


def format_line_items_preview(
    line_items: Optional[Sequence[Tuple[str, str]]],
    *,
    max_items: int = 60,
    max_desig_chars: int = 200,
    max_specs_chars: int = 220,
) -> Tuple[list[Dict[str, str]], int]:
    """Formats & deduplicates `(designation, technical_specs)` pairs for clean UI preview cards."""
    if not line_items:
        return [], 0
    cleaned: list[Dict[str, str]] = []
    for raw_pair in line_items:
        des = " ".join(str(raw_pair[0] or "").split()) if len(raw_pair) > 0 else ""
        spec = " ".join(str(raw_pair[1] or "").split()) if len(raw_pair) > 1 else ""
        if not des and not spec:
            continue
        if not des and spec:
            des, spec = spec, ""
        d_norm = _strip_accents_lower(des)
        s_norm = _strip_accents_lower(spec)
        if not s_norm or s_norm == d_norm:
            spec_out = ""
        elif d_norm and len(d_norm) >= 10 and s_norm.startswith(d_norm):
            spec_out = spec[len(des):].lstrip(" :-—–,;./\t") if len(spec) > len(des) else ""
        else:
            spec_out = spec
        cleaned.append({
            "designation": (des[: max_desig_chars - 1] + "…") if len(des) > max_desig_chars else des,
            "specs": (spec_out[: max_specs_chars - 1] + "…") if len(spec_out) > max_specs_chars else spec_out,
        })
    return cleaned[:max_items], len(cleaned)
