import math
import re
import unicodedata
from typing import Tuple, List, Optional
from src.profiles.schema import CompanyProfileSchema

_APOSTROPHE_TRANS = str.maketrans({
    "\u2019": "'",  # ’
    "\u2018": "'",  # ‘
    "\u02bc": "'",  # ʼ
    "\u2032": "'",  # ′
    "`": "'",
})

def strip_accents(text: str) -> str:
    """Normalizes text by normalizing apostrophes, removing diacritics/accents, and lowercasing."""
    if not text:
        return ""
    cleaned = text.translate(_APOSTROPHE_TRANS)
    nfkd = unicodedata.normalize('NFKD', cleaned)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()

def tokenize(text: str) -> set[str]:
    """Extracts lowercase normalized alphanumeric word tokens"""
    norm = strip_accents(text)
    tokens = re.findall(r'\b[a-zA-Z0-9_\u0600-\u06FF]{3,}\b', norm)
    return set(tokens)

_LEXICAL_PATTERN_CACHE: dict[str, re.Pattern] = {}

def _get_lexical_pattern(term: str) -> re.Pattern:
    pat = _LEXICAL_PATTERN_CACHE.get(term)
    if pat is None:
        pat = re.compile(rf'\b{re.escape(term)}(?:s|x)?\b', re.IGNORECASE)
        _LEXICAL_PATTERN_CACHE[term] = pat
    return pat

_NEG_PATTERN_CACHE: dict[str, re.Pattern] = {}

def _get_neg_pattern(term: str) -> re.Pattern:
    pat = _NEG_PATTERN_CACHE.get(term)
    if pat is None:
        pat = re.compile(rf'\b{re.escape(term)}(?:s|x|es|e)?\b', re.IGNORECASE)
        _NEG_PATTERN_CACHE[term] = pat
    return pat


_PHRASE_STOPWORDS = frozenset({
    "de", "du", "des", "la", "le", "les", "un", "une", "et", "ou", "en",
    "au", "aux", "par", "sur", "sous", "pour", "dans", "avec", "sans",
    "chez", "vers", "a", "d", "l", "y", "n", "s", "c", "se", "ne",
    "ni", "of", "to", "in", "on", "at", "by", "or", "an", "for",
})


def matches_normalized_term(
    term_norm: str,
    norm_text: str,
    tokens: Optional[set[str]] = None,
) -> bool:
    """Matches a normalized single/multi-word trigger against normalized text with word-boundary fallback.

    Preserves critical 2-char domain acronyms (`pc`, `it`, `ia`, `ip`, `si`, `hp`, `tv`, `3d`, etc.)
    by filtering only true stopwords instead of blindly dropping all tokens with `len <= 2`.
    """
    if not term_norm or not norm_text:
        return False
    if " " in term_norm or "'" in term_norm:
        if _get_lexical_pattern(term_norm).search(norm_text):
            return True
        raw_words = re.findall(r"[a-zA-Z0-9_\u0600-\u06FF]+", term_norm)
        trig_words = [
            w for w in raw_words
            if w and w not in _PHRASE_STOPWORDS and (len(w) >= 2 or w.isdigit())
        ]
        if not trig_words:
            return False
        # Require contiguous phrase match or ALL meaningful tokens (incl. 2-char acronyms like 'pc', 'ip', 'ia')
        return all(
            (tokens is not None and w in tokens) or _get_lexical_pattern(w).search(norm_text)
            for w in trig_words
        )
    return bool(
        (tokens is not None and term_norm in tokens)
        or _get_lexical_pattern(term_norm).search(norm_text)
    )

class LexicalMatcher:
    """
    Stage 2: Lexical Keyword & Negative Constraints Filter.
    1. Checks for negative keyword exclusions (Instant Veto).
    2. Computes weighted lexical match score against profile catalog synonyms & tech keywords.
    Normalizes accents to ensure robust matching across Moroccan tender titles and descriptions.
    """
    @staticmethod
    def evaluate(tender_text: str, profile: CompanyProfileSchema) -> Tuple[bool, Optional[str], float]:
        """
        Returns:
            (passed: bool, veto_reason: Optional[str], score: float 0.0 to 100.0)
        """
        if not tender_text:
            return True, None, 0.0

        norm_tender = strip_accents(tender_text)
        tokens = tokenize(tender_text)

        # 1. Negative Keyword Gate (Instant Veto)
        # Exempt IT backup/restore context when checking 'restauration'
        neg_corpus = re.sub(
            r"\b(?:sauvegarde\s+et\s+restauration|restauration\s+(?:de\s+la\s+base|des\s+donn[eé]es|de\s+donn[eé]es|du\s+site|du\s+syst[eè]me|syst[eè]me)|plan\s+de\s+restauration)\b",
            " ",
            norm_tender,
            flags=re.IGNORECASE,
        )
        for neg_word in profile.negative_constraints.keywords:
            neg_norm = strip_accents(neg_word).strip()
            if not neg_norm:
                continue
            target_text = neg_corpus if neg_norm == "restauration" else norm_tender
            # Match singular, plural (s/x), and feminine forms (e/es) so "photocopieur" matches "photocopieurs"
            if _get_neg_pattern(neg_norm).search(target_text):
                return False, f"Veto par mot-clé négatif exclu : '{neg_word}'", 0.0

        # 2. Positive Lexical & Synonym Scoring
        total_weight = 0.0
        matched_weight = 0.0

        for item in profile.catalog:
            item_weight = item.weight
            total_weight += item_weight

            # Collect all positive triggers for this SKU
            triggers = set(item.synonyms_fr + item.synonyms_ar + item.technical_keywords)
            
            matched = False
            for trigger in triggers:
                trig_norm = strip_accents(trigger).strip()
                if matches_normalized_term(trig_norm, norm_tender, tokens):
                    matched = True
                    break

            if matched:
                matched_weight += item_weight

        if total_weight == 0.0 or matched_weight <= 0.0:
            return True, None, 0.0

        # Saturation curve avoids punishing broad profiles (a single tender rarely spans all SKUs)
        # while keeping zero-match tenders strictly at 0.0 and reducing quantized score ties.
        lexical_score = min(100.0, 100.0 * (1.0 - math.exp(-1.15 * matched_weight)))
        return True, None, round(lexical_score, 2)
