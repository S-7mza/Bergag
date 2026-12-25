"""Output guard: post-generation scope check, citation verification & link/XSS sanitizer (Slice 1C)."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Set
from urllib.parse import urlparse

from src.engine.agent.gate import GateDecision, get_refusal_text

APPROVED_EXTERNAL_HOSTS: Set[str] = {
    "marchespublics.gov.ma",
    "www.marchespublics.gov.ma",
    "tgr.gov.ma",
    "www.tgr.gov.ma",
    "adala.justice.gov.ma",
    "newweb.ofppt.ma",
    "medias24.com",
    "fr.hespress.com",
    "fnh.ma",
    "fr.le360.ma",
    "mostachar.ma",
    "www.mostachar.ma",
    "bergag.nexenflow.com",
}

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_SCRIPT_HTML_RE = re.compile(r"<\s*(script|style|iframe|object|embed)[^>]*>.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)

# Lightweight output-side off-topic leakage detector (catches pure-text bypasses like recipes)
_OFFTOPIC_OUTPUT_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"\b(ingr[ée]dients|pr[ée]chauffer le four|cuire pendant \d+ min|recette de (pizza|tajine|g[âa]teau|couscous))\b", re.IGNORECASE),
    re.compile(r"\b(def\s+\w+\(|import\s+pandas|console\.log\(|SELECT\s+\*\s+FROM)\b"),
]


def _is_approved_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in APPROVED_EXTERNAL_HOSTS


_INTERNAL_TERM_RULES: List[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:l['’]\s*)?analys[ei]s?\s+(?:engine\s+)?v\s?[23](?:\.\d+)?\b", re.IGNORECASE), "l'analyse"),
    (re.compile(r"\b(?:moteur|engine)\s+(?:d['’]analyse\s+)?v\s?[23](?:\.\d+)?\b", re.IGNORECASE), "l'analyse"),
    (re.compile(r"\b(?:stage|étape|etape)\s*[0-9]\b(?=[^.\n]{0,40}(?:analys|gemini|v3|moteur))", re.IGNORECASE), "l'analyse"),
    (re.compile(r"\b(?:BergagReportV3|connaissance_marche|PRIX_INTERNES|schema_version|prompt[_ ]version)\b", re.IGNORECASE), "l'analyse"),
    (re.compile(r"\bGO_WITH_CONDITIONS\b"), "GO sous conditions"),
    (re.compile(r"\bGO_CONDITIONAL\b"), "GO sous conditions"),
    (re.compile(r"\bREVIEW_REQUIRED\b"), "À vérifier"),
    (re.compile(r"\bINSUFFICIENT_INFO\b"), "Données insuffisantes"),
    (re.compile(r"\bANALYSIS_IN_PROGRESS\b"), "Analyse en cours"),
    (re.compile(r"\bNOT_VERIFIED\b"), "non vérifié"),
    (re.compile(r"\bSPEC_MISSING\b"), "pièce manquante"),
    (re.compile(r"\bNO_GO\b"), "NO-GO"),
    (re.compile(r"\bv\s?3(?:\.0)?\b", re.IGNORECASE), ""),
]


def scrub_internal_terms(text: str) -> str:
    """Remove engine/version/stage/prompt names users must never see."""
    out = text or ""
    for pat, repl in _INTERNAL_TERM_RULES:
        out = pat.sub(repl, out)
    out = re.sub(r"(l'analyse)(\s+l'analyse)+", r"\1", out)
    return re.sub(r"[ \t]{2,}", " ", out)


def sanitize_output_markdown(text: str) -> tuple[str, List[str]]:
    """Strip markdown images, script/iframe tags, and unapproved external URLs."""
    warnings: List[str] = []
    out = _SCRIPT_HTML_RE.sub("", text or "")
    scrubbed = scrub_internal_terms(out)
    if scrubbed != out:
        warnings.append("scrubbed_internal_terms")
        out = scrubbed
    if _MD_IMAGE_RE.search(out):
        out = _MD_IMAGE_RE.sub("", out)
        warnings.append("stripped_markdown_image")

    def _check_link(match: re.Match[str]) -> str:
        label, url = match.group(1), match.group(2)
        if _is_approved_url(url):
            return match.group(0)
        warnings.append(f"stripped_unapproved_url:{url[:80]}")
        return label

    out = _MD_LINK_RE.sub(_check_link, out)
    return out.strip(), warnings


def check_output_scope_leak(text: str, gate: GateDecision) -> bool:
    """Return True if output text clearly drifted into off-topic pure-text content."""
    if gate.scope not in ("in", "borderline"):
        return True
    for pat in _OFFTOPIC_OUTPUT_PATTERNS:
        if pat.search(text or ""):
            return True
    return False


def verify_citations_against_tools(
    proposed_citations: List[Dict[str, Any]],
    retrieved_source_refs: Set[str],
) -> List[Dict[str, Any]]:
    """Mark each citation `verified` ONLY when its `source_ref` appeared in actual tool outputs."""
    checked: List[Dict[str, Any]] = []
    for c in proposed_citations:
        ref = str(c.get("source_ref") or "").strip()
        in_tools = bool(ref and ref in retrieved_source_refs)
        raw_status = str(c.get("verification_status") or ("VERIFIED" if in_tools else "UNVERIFIED"))
        eff_verified = bool(in_tools and c.get("verified", False) and raw_status == "VERIFIED")
        checked.append({
            "source_type": str(c.get("source_type") or "calc"),
            "source_ref": ref or "unknown",
            "page_or_article": c.get("page_or_article"),
            "excerpt_preview": (str(c.get("excerpt_preview") or "")[:500]) or None,
            "verification_status": raw_status if in_tools else "UNVERIFIED",
            "verified": eff_verified,
        })
    return checked


def apply_output_guard(
    raw_text: str,
    *,
    gate: GateDecision,
    proposed_citations: List[Dict[str, Any]],
    retrieved_source_refs: Set[str],
) -> Dict[str, Any]:
    cleaned, warnings = sanitize_output_markdown(raw_text)
    blocked_offtopic = check_output_scope_leak(cleaned, gate)
    if blocked_offtopic:
        warnings.append("output_scope_block")
        return {
            "text": get_refusal_text(gate.language, gate.script),
            "citations": [],
            "warnings": warnings,
            "blocked_offtopic": True,
        }
    citations = verify_citations_against_tools(proposed_citations, retrieved_source_refs)
    return {
        "text": cleaned,
        "citations": citations,
        "warnings": warnings,
        "blocked_offtopic": False,
    }
