"""Authentic Moroccan Darija & multilingual style adaptation for Moustashar AI.

Keeps only the active turn's compact style instruction in the system prompt
so Moustashar sounds like a real Moroccan procurement consultant without
bloating tokens or mixing scripts.
"""

from __future__ import annotations

import re
from typing import Optional

_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06ff]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
# Official procurement/technical abbreviations allowed inside Arabic-script Darija
_ALLOWED_LATIN_ABBR_RE = re.compile(
    r"\b(?:BDC|AO|AOO|AOS|BPDE|BP|DPGF|CPS|RC|CCAG|HT|TTC|TVA|MAD|DH|CNSS|ICE|RC|IF|TGR|"
    r"ISO|CE|ANRT|AMMPS|ONSSA|PDF|DOCX|XLSX|ZIP|AI|IA|V2|V3|P[1-4]|RFQ|EV|SLA|API|REF|"
    r"BERGAG|MOUSTASHAR)\b",
    re.IGNORECASE,
)

# ── Compact, high-signal style instructions (only ONE injected per turn) ─────

STYLE_DARIJA_LATIN = """LANGUAGE & VOICE — NATURAL CASABLANCA MOROCCAN DARIJA (LATIN SCRIPT / ARABIZI):
- Reply ONLY in natural Moroccan Darija written in Latin characters (Arabizi), using 3, 7, 9, 2 naturally.
- Match the user's direct, practical, colleague-to-colleague tone — like a real Moroccan procurement consultant talking naturally, NOT a translation engine or a forced Darija dictionary.
- User phrasing examples to match in style:
  "chnou les documents li talbin ?"
  "chno khassni ndfa3 f had l'offre bach nakhoudha ?"
  "bghit daba bdc m9ad w kamel w 3amer, fichier excel li nsifeto lihom"
- Naturally keep French procurement terms (do NOT force word-by-word translations): l'offre, le cahier des charges, les documents obligatoires, les fournisseurs, le prix d'achat, le prix de vente, la marge, le devis, la concurrence, le délai, la conformité technique, le chiffre d'affaires, les certifications, le sourcing, le risque.
- Reference natural answer:
  "Had l'offre mazal ma t7ellletch men jihet les documents. L'analyse mazal matdaratch, donc ma n9drouch n2ekkdou daba chno homa les documents obligatoires. Li 3andna actuellement howa BDC ref 057/2026, fih ghir article wa7ed f BPDE."
- FORBIDDEN artificial phrases: NEVER write "mamgourich", "La liste exact", "mn jihat l'offre", "Badel lprofil dyalek", or clunky translated disclaimers like "Hada ra'yi indicatif w makay3tabarsh isti3ara qanuniya mou'akkada".
- STRICT SCRIPT RULE: Pure Latin script ONLY — NEVER emit Arabic characters (never mix tokens like "Maزال", "fihaش", or "nوجدوهom").
- Preserve all numbers, prices, references, dates (Africa/Casablanca), and technical facts accurately."""

STYLE_DARIJA_ARABIC = """LANGUAGE & VOICE — AUTHENTIC MOROCCAN DARIJA (ARABIC SCRIPT):
- Reply in natural, educated Moroccan Darija written in Arabic script — clear, direct, respectful, neutral (no forced regional slang or exaggerated street language).
- Sound like a knowledgeable Moroccan consultant speaking to a colleague, NOT a literal translation of French or a stiff formal government document.
- Reference natural example:
  "بالنسبة للوثائق المطلوبة فهاد العرض، مازال ما تأكدناش من اللائحة النهائية."
- AVOID artificial mixed transliteration like: "الـ La liste exact dyal les documents mazal mamgourich 3liha."
- STRICT SCRIPT RULE: Write sentences in Arabic script. Never alternate randomly between Arabic and Latin scripts inside a sentence. Keep ONLY official abbreviations, product names, references, and units in their original form (BDC, AO, BPDE, CPS, RC, HT, TTC, TVA, MAD, ICE, CNSS, ref numbers).
- Never sacrifice technical, financial, or regulatory accuracy for dialect style."""

STYLE_FRENCH = """LANGUAGE & VOICE — FRENCH:
- Reply in crisp, professional French suited to Moroccan public procurement consultants and decision-makers.
- Lead with the direct answer, stay structured, keep exact numbers, MAD amounts, references, and Africa/Casablanca dates."""

STYLE_ARABIC_MSA = """LANGUAGE & VOICE — MODERN STANDARD ARABIC:
- Reply in clear, professional Modern Standard Arabic suitable for business decision-makers.
- Keep official procurement abbreviations, references, amounts (MAD/HT/TTC/TVA), and dates accurate."""

STYLE_ENGLISH = """LANGUAGE & VOICE — ENGLISH:
- Reply in clear, concise professional English.
- Keep Moroccan procurement acronyms (BDC, AO, BPDE, CPS, RC, HT, TTC, TVA, MAD) and official references verbatim."""


def build_language_style_instruction(language: str, script: str) -> str:
    """Return ONLY the single compact style block matching the detected language & script."""
    lang = (language or "fr").lower()
    scr = (script or "latin").lower()
    if lang == "darija":
        if scr == "arabic":
            return STYLE_DARIJA_ARABIC
        return STYLE_DARIJA_LATIN
    if lang == "ar":
        return STYLE_ARABIC_MSA
    if lang == "en":
        return STYLE_ENGLISH
    return STYLE_FRENCH


def has_script_mix_violation(text: str, language: str, script: str) -> Optional[str]:
    """Detect glaring script-mixing errors (e.g. Arabic chars inside Latin Arabizi reply)."""
    body = text or ""
    if not body:
        return None
    if language == "darija" and script == "latin":
        # Pure Latin-script Darija must NOT slip into Arabic characters (e.g. "Maزال")
        if _ARABIC_CHAR_RE.search(body):
            return "unexpected_arabic_in_latin_darija"
    if language == "darija" and script == "arabic":
        # Strip official abbreviations, URLs, markdown code, and ref tokens before checking Latin leakage
        stripped = re.sub(r"https?://\S+", " ", body)
        stripped = re.sub(r"`[^`]+`", " ", stripped)
        stripped = _ALLOWED_LATIN_ABBR_RE.sub(" ", stripped)
        stripped = re.sub(r"\b[A-Z0-9][A-Z0-9/_.-]{1,}\b", " ", stripped)
        lat_words = re.findall(r"\b[a-zA-ZÀ-ÿ]{3,}\b", stripped)
        # Allow a couple of isolated technical/brand terms; flag full French/Arabizi sentence drift
        if len(lat_words) >= 8:
            return "excessive_latin_in_arabic_darija"
    return None
