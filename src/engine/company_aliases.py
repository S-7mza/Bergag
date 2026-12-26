"""High-precision, zero-LLM company entity resolution anchored on BDC awards.

Rules (strictly avoiding false merges on generic Moroccan company suffixes):
1. Exact `company_group_key()` match (e.g. `STE SANOFI-AVENTIS MAROC` == `SANOFI-AVENTIS MAROC`).
2. Unique missing trailing `MAROC` (`SANOFI-AVENTIS` -> `SANOFI-AVENTIS MAROC`, `NOVARTIS PHARMA` -> `STE NOVARTIS PHARMA MAROC`).
3. High-confidence same-sector typo match:
   - full key similarity >= 0.92
   - AND stripped-generic-token core similarity >= 0.85 (with core length >= 7)
   - blocks `AMZA TRAVAUX` vs `AMAV TRAVAUX`, `ALY TRAVAUX` vs `A.L.J TRAVAUX`,
     `COOPERATIVE JAWHARAT ANNKAA` vs `COOPERATIVE JAWHARATE ANNADAFA`, `STR MAROC` vs `STNC MAROC`.
4. Verified alias registry (`company_aliases` table) seeded with confirmed aliases
   (e.g. `SANOFI` -> `SANOFI-AVENTIS MAROC`) and super-admin manual merges.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Dict, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.ingestion.utils import company_group_key, is_non_company_winner

_GENERIC_NAME_TOKENS = {
    "ste", "st", "societe", "soc", "sarl", "sarlau", "sa", "snc", "scs", "sca", "au",
    "travaux", "trav", "divers", "cooperative", "coop", "negoce", "services", "service",
    "conseil", "conseils", "etudes", "etude", "equipement", "equipements", "materiel",
    "entreprise", "etablissement", "ets", "compagnie", "cie", "groupe", "group",
    "maroc", "morocco", "maghreb", "nord", "sud", "atlas", "plus", "pro", "global",
    "international", "inter", "technologies", "technologie", "tech", "distribution",
    "commerce", "trading", "solutions", "solution", "industrie", "industriel",
    "ingenierie", "engineering", "consulting", "management", "medical", "medicale",
    "pharma", "pharmaceutique", "laboratoire", "laboratoires", "lab", "sante",
    "maintenance", "construction", "batiment", "btp", "transit", "transport", "logistique",
    "informatique", "digital", "systemes", "systeme", "securite", "guard", "guards",
    "gardiennage", "nettoyage", "hygiene", "des", "les", "de", "du", "la", "le", "et", "d", "l",
}

_GROUPEMENT_RE = re.compile(r"\b(?:groupement|gmnt|g\.?m\.?e\.?|conjoint|solidaire)\b", re.I)

_DIRECTIONAL_QUALIFIERS = {"nord", "sud", "est", "ouest", "centre"}

# Verified distinct-looking pairs blocked from automatic typo merging
BLOCKED_AUTO_ALIAS_PAIRS: frozenset[Tuple[str, str]] = frozenset({
    ("relancetravaux", "revalancetravaux"),
})

# High-certainty verified brand aliases where short form is unambiguous in Moroccan procurement
VERIFIED_SEED_ALIASES: Tuple[Tuple[str, str, str, str], ...] = (
    ("sanofi", "sanofiaventismaroc", "SANOFI-AVENTIS MAROC", "medical_pharma"),
    ("sanofianentismaroc", "sanofiaventismaroc", "SANOFI-AVENTIS MAROC", "medical_pharma"),
    ("sanofiaventis", "sanofiaventismaroc", "SANOFI-AVENTIS MAROC", "medical_pharma"),
    ("groupepapera", "groupeparera", "GROUPE PARERA", "etudes_audit"),
)


def _strip_accents_lower(text: str) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", raw.lower()).strip()


def _plain_tokens(name: str) -> list[str]:
    plain = _strip_accents_lower(name)
    plain = re.sub(r"[^a-z0-9]+", " ", plain).strip()
    return [t for t in plain.split() if t and len(t) >= 2]


def _is_single_edit_sub_or_del(a: str, b: str) -> bool:
    """Return True when two strings differ by at most 1 substitution, insertion, or deletion."""
    if abs(len(a) - len(b)) > 1:
        return False
    if a == b:
        return True
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long):
        if short[i] == long[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def core_brand_key(name: str) -> str:
    """Return distinctive company name stem with legal forms & generic suffixes removed."""
    tokens = [t for t in _plain_tokens(name) if t not in _GENERIC_NAME_TOKENS]
    return "".join(tokens)


def _pairwise_core_keys(ao_name: str, bdc_name: str) -> Tuple[str, str]:
    """Build distinctive cores while ignoring typos/truncations of generic tokens (e.g. ENGENIERIE/INGENIERIE, MARO/MAROC)."""
    ao_toks = _plain_tokens(ao_name)
    bdc_toks = _plain_tokens(bdc_name)
    ao_generic_present = {t for t in ao_toks if t in _GENERIC_NAME_TOKENS}
    bdc_generic_present = {t for t in bdc_toks if t in _GENERIC_NAME_TOKENS}

    def _is_generic_or_typo(tok: str, other_generics: set[str]) -> bool:
        if tok in _GENERIC_NAME_TOKENS:
            return True
        if len(tok) < 4:
            return False
        for g in other_generics:
            if len(g) >= 5 and _is_single_edit_sub_or_del(tok, g):
                return True
        return False

    c_ao = "".join(t for t in ao_toks if not _is_generic_or_typo(t, bdc_generic_present))
    c_bdc = "".join(t for t in bdc_toks if not _is_generic_or_typo(t, ao_generic_present))
    return c_ao, c_bdc


def strip_maroc_tail(key: str) -> str:
    """Strip trailing 'maroc' only when remaining stem is distinctive (>= 6 chars)."""
    if len(key) >= 11 and key.endswith("maroc"):
        return key[:-5]
    return key


def is_safe_typo_match(ao_name: str, bdc_name: str) -> Tuple[bool, float]:
    """Return (is_safe, full_similarity) for auto-merging an AO typo to a BDC gold name."""
    if not ao_name or not bdc_name:
        return False, 0.0
    if is_non_company_winner(ao_name) or is_non_company_winner(bdc_name):
        return False, 0.0
    if _GROUPEMENT_RE.search(ao_name) or _GROUPEMENT_RE.search(bdc_name):
        return False, 0.0
    if " / " in ao_name or " / " in bdc_name:
        return False, 0.0

    k_ao = company_group_key(ao_name)
    k_bdc = company_group_key(bdc_name)
    if not k_ao or not k_bdc or k_ao == k_bdc:
        return False, 0.0
    if (k_ao, k_bdc) in BLOCKED_AUTO_ALIAS_PAIRS or (k_bdc, k_ao) in BLOCKED_AUTO_ALIAS_PAIRS:
        return False, 0.0
    if abs(len(k_ao) - len(k_bdc)) > 3 or k_ao[:2] != k_bdc[:2]:
        return False, 0.0

    # Block merging a generic name with a distinct regional branch (e.g. "X" vs "X SUD")
    dir_ao = {t for t in _plain_tokens(ao_name) if t in _DIRECTIONAL_QUALIFIERS}
    dir_bdc = {t for t in _plain_tokens(bdc_name) if t in _DIRECTIONAL_QUALIFIERS}
    if dir_ao != dir_bdc:
        return False, 0.0

    full_sim = difflib.SequenceMatcher(None, k_ao, k_bdc).ratio()
    if full_sim < 0.92:
        return False, full_sim

    c_ao, c_bdc = _pairwise_core_keys(ao_name, bdc_name)
    min_core = min(len(c_ao), len(c_bdc))
    if min_core < 6:
        return False, full_sim

    # Case 1: identical distinctive core (difference was a typo/truncation inside a generic token like MARO/MAROC or ENGENIERIE/INGENIERIE)
    if c_ao == c_bdc:
        return True, round(full_sim, 4)

    # Case 2: 6-char core with extra context (full key >= 12) and exactly 1-char edit (e.g. WEMACH DIGITAL / WEMASH DIGITAL)
    if min_core == 6:
        if min(len(k_ao), len(k_bdc)) >= 12 and c_ao[:3] == c_bdc[:3] and _is_single_edit_sub_or_del(c_ao, c_bdc):
            return True, round(full_sim, 4)
        return False, full_sim

    # Require distinctive core (without generic words like TRAVAUX/COOPERATIVE/CONSEIL) to match tightly
    core_sim = difflib.SequenceMatcher(None, c_ao, c_bdc).ratio()
    if core_sim < 0.85:
        return False, full_sim

    return True, round(full_sim, 4)


def clean_display_name(name: str) -> str:
    """Drop redundant leading 'STE '/'Société ' only when choosing a gold display label."""
    s = re.sub(r"\s+", " ", str(name or "").strip())
    return re.sub(r"^(?:la\s+)?(?:st[eé]\.?|soci[eé]t[eé])\s+", "", s, flags=re.IGNORECASE).strip() or s


async def load_company_alias_map(session: AsyncSession) -> Dict[str, Tuple[str, str]]:
    """Return {alias_key: (canonical_key, canonical_name)} from `company_aliases` (safe fallback {})."""
    try:
        from src.models.tender import CompanyAlias

        rows = (
            await session.execute(
                select(
                    CompanyAlias.alias_key,
                    CompanyAlias.canonical_key,
                    CompanyAlias.canonical_name,
                )
            )
        ).all()
        return {str(ak): (str(ck), str(cn)) for ak, ck, cn in rows if ak and ck}
    except Exception:
        return {}
