"""Zero-LLM Moroccan procurement consortium (`GROUPEMENT`) & separator parser.

Strict precision invariants:
- NEVER split standalone legal names containing `-` (`LABOSUD - MARRAKECH`,
  `MI - BAND TRAVAUX`, `IMASOLAB`, `B2G - STRUCTURE`, `SANOFI-AVENTIS`).
- NEVER split `SARL/AU`, `Import/Export`, `S/A`, `E/SE`, or standalone
  companies starting with digits (`218 LABS`, `3 STD`, `24 POWER`, `2 APUB`).
- NEVER treat `GROUPE ...`, `GROUP ACHGHAL`, or single-entity names like
  `GROUPEMENT COMMERCIAL EL HAGOUNIA` as multi-member consortia unless an
  explicit member separator produces >= 2 valid members.
- Preserve raw `winner_name` verbatim in DB; use parsed members strictly for
  `groupement_members`, canonical consortium keys, and `award_participants`.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

# Matches leading consortium prefixes: GROUPEMENT, GME, GMNT, GPT, GROUP, GRP, GR
# Carefully EXCLUDES "GROUPE" (single holding company) and "GROUP ACHGHAL" (a real company name).
_CONSORTIUM_PREFIX_RE = re.compile(
    r"^\s*(?:(?:la\s+)?(?:st[eé]\.?|soci[eé]t[eé])\s+)?"
    r"(?:"
    r"groupement(?:\s+(?:d\s*['’]?\s*entreprises|des\s+(?:st[eé]s?\.?|soci[eé]t[eé]s?)|conjoint(?:\s+et\s+solidaire)?|solidaire|momentan[eé]|d\s*['’]?\s*int[eé]r[eê]t\s+[eé]conomique))?"
    r"|g\.?\s*m\.?\s*e\.?"
    r"|g\.?\s*m\.?\s*n\.?\s*t\.?"
    r"|g\.?\s*p\.?\s*t\.?"
    r"|grp\.?"
    r"|group(?=\s*[:\-/]|\s+(?:ste|sté|soci[eé]t[eé]|[a-z0-9&.\-]+\s*[/&+;,]\s*))|\bgroup(?=\s+resp\b)"
    r"|gr(?=\s*[:\-]|\s+(?:ste|sté|soci[eé]t[eé])\b)"
    r")"
    r"(?:\s+entre\b|\s+conjoint\b|\s+solidaire\b|\s+et\s+solidaire\b|\s+des\s+(?:st[eé]s?\.?|soci[eé]t[eé]s?)\b)*"
    r"\s*[:\-]?\s*",
    re.IGNORECASE,
)

# Extra leading connector stripped inside consortium body (e.g. "ENTRE LA SOCIETE X")
_BODY_NOISE_PREFIX_RE = re.compile(
    r"^(?:entre\s+|conjoint(?:ement)?\s+|solidaire(?:ment)?\s+|et\s+solidaire\s+|des\s+(?:st[eé]s?\.?|soci[eé]t[eé]s?)\s+|les\s+(?:st[eé]s?\.?|soci[eé]t[eé]s?)\s+|d['’]\s*entreprises\s+|:\s*)+",
    re.IGNORECASE,
)

# Arabic company prefixes ("شركة", "مؤسسة")
_ARABIC_PREFIX_RE = re.compile(r"^(?:شركة|مؤسسة)\s+")

# Legal-form non-splitting slashes to protect before splitting on "/"
_PROTECTED_SLASH_RE = re.compile(
    r"\b(sarl|s\.a\.r\.l|import|export|s|e|a)\s*/\s*(au|a\.u|export|import|a|se|s)\b",
    re.IGNORECASE,
)

# Leading lot-number prefix ONLY inside multi-winner "/"-joined summaries (e.g. "1 AGENTIS / 4 BOTTU")
_SUMMARY_LOT_PREFIX_RE = re.compile(r"^\s*(?:lot\s*(?:n[°o.]?\s*)?)?\d{1,3}\s+(?=[A-Za-zÀ-ÿ]{3,})", re.IGNORECASE)

# Explicit legal-form markers (used to decide whether ", " or " ET " separates two distinct firms)
_LEGAL_ENTITY_MARKER_RE = re.compile(
    r"\b(?:ste|sté|soci[eé]t[eé]|sarl|sarlau|s\.?a\.?r\.?l\.?|s\.?a\.?|entreprise|ets|cabinet|bureau|groupe|group|laboratoire|labo|holding|association|coop[eé]rative)\b",
    re.IGNORECASE,
)

# Trailing city / parenthetical qualifiers that pollute consortium member names
_CITY_PAREN_RE = re.compile(
    r"\s*\(\s*(?:casablanca|casa|rabat|sal[eé]|t[eé]mara|skhirat|fes|f[eè]s|mekn[eè]s|tanger|t[eé]touan|oujda|marrakech|agadir|k[eé]nitra|safi|el\s*jadida|mohammedia|settat|b[eé]ni\s*mellal|errachidia|la[aâ]youne|dakhla|nador|khouribga|ouarzazate|taza|berrechid|larache|guelmim|essaouira|taroudant|al\s*hoceima|maroc|morocco|france|espagne|spain|turquie|chine|china)\s*\)\s*$",
    re.IGNORECASE,
)

_MANDATAIRE_TAG_RE = re.compile(
    r"\(\s*mandataire\s*\)|\bmandataire\s*[:\-]\s*|\bmandataire\b",
    re.IGNORECASE,
)

# Known city/region suffixes after a hyphen that are NOT a second company (e.g. "ERELAB-MEKNES")
_HYPHEN_PLACE_SUFFIXES = {
    "meknes", "fes", "rabat", "sale", "temara", "casablanca", "casa", "tanger", "tetouan",
    "oujda", "marrakech", "agadir", "kenitra", "safi", "nador", "settat", "taza", "dakhla",
    "laayoune", "guelmim", "ouarzazate", "maroc", "morocco", "nord", "sud", "est", "ouest",
    "centre", "au", "sarl", "sa",
}

_NON_MEMBER_STOP = {
    "et", "de", "du", "des", "la", "le", "les", "sa", "sarl", "sarlau", "au", "ste", "societe",
    "conjoint", "solidaire", "mandataire", "entre", "groupement", "gpt", "group", "grp", "gr",
}


@dataclass
class ConsortiumParseResult:
    is_consortium: bool
    members: List[str] = field(default_factory=list)
    mandataire: Optional[str] = None
    reason: str = "single"


def strip_arabic_company_prefix(name: str) -> str:
    return _ARABIC_PREFIX_RE.sub("", (name or "").strip()).strip()


def _clean_text(raw: str) -> str:
    s = html.unescape(str(raw or ""))
    s = s.replace("’", "'").replace("`", "'").replace("–", "-").replace("—", "-")
    s = re.sub(r"<<|>>|[«»“”\"]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .;,:-")
    return strip_arabic_company_prefix(s)


def _strip_accents_lower(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", plain.lower()).strip()


def _is_valid_member(m: str) -> bool:
    plain = _strip_accents_lower(m)
    toks = [t for t in re.split(r"[^a-z0-9]+", plain) if t]
    if not toks or len("".join(toks)) < 2:
        return False
    meaningful = [t for t in toks if t not in _NON_MEMBER_STOP]
    if not meaningful:
        return False
    # Reject pure punctuation/numbers
    if not any(re.search(r"[a-z]", t) for t in meaningful):
        return False
    return True


def _clean_member(m: str) -> Tuple[str, bool]:
    """Normalize a single extracted consortium member name and report if tagged mandataire."""
    s = re.sub(r"\s+", " ", (m or "")).strip(" .;,:-/«»\"")
    s = _BODY_NOISE_PREFIX_RE.sub("", s).strip(" .;,:-/")
    is_mand = bool(_MANDATAIRE_TAG_RE.search(s))
    if is_mand:
        s = _MANDATAIRE_TAG_RE.sub(" ", s)
        s = re.sub(r"\s+", " ", s).strip(" .;,:-/")
    s = _CITY_PAREN_RE.sub("", s).strip(" .;,:-/()")
    # Strip stray unmatched ")" left by OCR inside a split group like "(A-B) C"
    if s.count(")") > s.count("("):
        s = re.sub(r"\)\s*", " ", s)
        s = re.sub(r"\s+", " ", s).strip(" .;,:-/()")
    s = re.sub(r"^(?:et\s+|entre\s+|la\s+(?=soci[eé]t[eé]\b|st[eé]\.?))", "", s, flags=re.IGNORECASE).strip(" .;,:-/()")
    return s, is_mand


def _protect_slashes(text: str) -> str:
    return _PROTECTED_SLASH_RE.sub(lambda m: f"{m.group(1)}__SLASH__{m.group(2)}", text)


def _restore_slashes(text: str) -> str:
    return text.replace("__SLASH__", "/")


def _split_inside_consortium(body: str) -> List[str]:
    """Split the body after a confirmed consortium prefix into individual member strings."""
    protected = _protect_slashes(body)

    # Tier 1: strong explicit separators (/, &, +, ;, |)
    parts = re.split(r"\s*(?:/|&|\+|;|\|)\s*", protected)

    # Tier 2: comma-separated lists (only if comma splits look like distinct members, not ", SARL")
    refined: List[str] = []
    for part in parts:
        if "," in part:
            sub = [p.strip() for p in part.split(",") if p.strip()]
            # Guard against "SOCIETE X, SARL" or "X, S.A"
            if len(sub) >= 2 and all(
                not re.fullmatch(r"(?:sarl(?:\s*au)?|s\.?a\.?r\.?l\.?(?:\s*a\.?u\.?)?|s\.?a\.?|au|snc|scs|sca|maroc)", _strip_accents_lower(x))
                for x in sub
            ):
                refined.extend(sub)
                continue
        refined.append(part)

    # Tier 3: " ET " connector (only split if neither side is a tiny generic phrase like "ETUDES ET TRAVAUX")
    refined_et: List[str] = []
    for part in refined:
        if re.search(r"\s+et\s+", part, flags=re.IGNORECASE):
            et_parts = [p.strip() for p in re.split(r"\s+et\s+", part, flags=re.IGNORECASE) if p.strip()]
            if len(et_parts) >= 2:
                # Split if explicit legal markers exist on >=2 parts OR each side is distinct non-generic
                marker_hits = sum(1 for p in et_parts if _LEGAL_ENTITY_MARKER_RE.search(p))
                if marker_hits >= 2 or (
                    len(et_parts) == 2
                    and not re.search(r"\b(?:etudes?|travaux|conseils?|services?|fournitures?|equipements?|materiels?|developpement|distribution|maintenance|commerce|negoce|gestion|imprimerie|papeterie|construction|batiment|electricite|plomberie|hydraulique|reseaux|telecom|transport|logistique|nettoyage|gardiennage|hygiene|prevention|controle|assainissement|reparation|installation|realisation|conception)\s*$", _strip_accents_lower(et_parts[0]))
                    and not re.match(r"^(?:travaux|conseils?|services?|fournitures?|equipements?|materiels?|developpement|distribution|maintenance|commerce|negoce|gestion|papeterie|construction|batiment|electricite|plomberie|hydraulique|reseaux|telecom|transport|logistique|nettoyage|gardiennage|hygiene|prevention|controle|assainissement|reparation|installation|realisation|conception|urbanisme|environnement|solidaire|de\s|du\s|des\s|d['’])", _strip_accents_lower(et_parts[1]))
                ):
                    refined_et.extend(et_parts)
                    continue
        refined_et.append(part)

    # Tier 4: spaced " - " or unspaced "-" ONLY if still 1 chunk inside a confirmed consortium!
    if len(refined_et) == 1:
        only = refined_et[0]
        if re.search(r"\s+-\s+", only):
            dash_parts = [p.strip() for p in re.split(r"\s+-\s+", only) if p.strip()]
            if len(dash_parts) >= 2 and all(
                _strip_accents_lower(p) not in _HYPHEN_PLACE_SUFFIXES for p in dash_parts
            ):
                refined_et = dash_parts
        elif "-" in only:
            hp_parts = [p.strip() for p in only.split("-") if p.strip()]
            if len(hp_parts) >= 2 and all(
                len(_strip_accents_lower(p)) >= 4
                and _strip_accents_lower(p) not in _HYPHEN_PLACE_SUFFIXES
                for p in hp_parts
            ):
                refined_et = hp_parts

    return [_restore_slashes(p) for p in refined_et]


def parse_consortium(raw_name: str, *, force_flag: bool = False) -> ConsortiumParseResult:
    """Parse a raw winner_name into structured consortium members without losing provenance."""
    cleaned = _clean_text(raw_name)
    if not cleaned:
        return ConsortiumParseResult(is_consortium=False, reason="empty")

    # Never split multi-winner slash-joined summary strings from `awards` here; handle with split_multi_lot_summary()
    m = _CONSORTIUM_PREFIX_RE.match(cleaned)
    has_prefix = m is not None
    if not has_prefix and not force_flag:
        # Special case: non-prefixed "STE X / STE Y" or "GROUP ... / ..." handled only if explicit consortium marker
        return ConsortiumParseResult(is_consortium=False, members=[cleaned], reason="single")

    body = cleaned[m.end():].strip() if has_prefix else cleaned
    body = _BODY_NOISE_PREFIX_RE.sub("", body).strip(" .;,:-/")
    # Strip balanced or OCR-unclosed outer parens wrapping the consortium body: "(A-B-C)" or "(A-B-C"
    if body.startswith("("):
        if body.endswith(")"):
            body = body[1:-1].strip()
        elif body.count("(") == 1 and body.count(")") == 0:
            body = body[1:].strip()
    if not body:
        return ConsortiumParseResult(is_consortium=False, members=[cleaned], reason="prefix_only")

    raw_parts = _split_inside_consortium(body)
    members: List[str] = []
    mandataire: Optional[str] = None
    seen = set()

    for p in raw_parts:
        cm, is_mand = _clean_member(p)
        if not _is_valid_member(cm):
            continue
        k = _strip_accents_lower(re.sub(r"[^a-zA-Z0-9]+", "", cm))
        if is_mand and mandataire is None:
            mandataire = cm
        if k in seen:
            continue
        seen.add(k)
        members.append(cm)

    if len(members) >= 2:
        return ConsortiumParseResult(
            is_consortium=True,
            members=members,
            mandataire=mandataire,
            reason="prefix_split" if has_prefix else "flag_split",
        )

    # Single-entity name starting with "GROUPEMENT COMMERCIAL EL HAGOUNIA" (no 2nd member!)
    return ConsortiumParseResult(
        is_consortium=bool(force_flag and has_prefix),
        members=[cleaned],
        mandataire=mandataire,
        reason="single_groupement_name",
    )


def split_multi_lot_summary(raw_name: str) -> List[str]:
    """Split a `/`-joined multi-lot `awards.winner_name` summary and strip stray lot numbers ONLY there.

    Example: `'1 AGENTIS / 3 AGENTIS / 5 STERIFIL'` -> `['AGENTIS', 'STERIFIL']`.
    Standalone names like `'218 LABS'` or `'3 STD'` are returned untouched.
    """
    cleaned = _clean_text(raw_name)
    if " / " not in cleaned:
        return [cleaned] if cleaned else []
    protected = _protect_slashes(cleaned)
    out: List[str] = []
    seen = set()
    for part in protected.split(" / "):
        p = _restore_slashes(part).strip(" .;,:-")
        # Strip leading lot number ONLY inside a multi-lot "/"-joined summary
        p = _SUMMARY_LOT_PREFIX_RE.sub("", p).strip(" .;,:-")
        if not _is_valid_member(p):
            continue
        key = _strip_accents_lower(re.sub(r"[^a-zA-Z0-9]+", "", p))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out
