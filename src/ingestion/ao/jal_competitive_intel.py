"""Competitive & rejection-motif intelligence extractor for `ao_jal_extractions`.

Design invariants:
- Pure-Python regex pass first (zero LLM cost, deterministic, offline-testable).
- Only high-signal rows (`extrait_pv`, `annulation`, rejection motifs, cancellation reasons)
  receive 768-dim embeddings in `ao_jal_insights.embedding`.
- Bulk OCR on the ~12,600+ short `resultat_definitif` PDFs is intentionally NOT performed;
  selective PDF text extraction targets ONLY missing `extrait_pv` + `annulation` PDFs on disk.
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

EXTRACTOR_VERSION = "jal_intel_v1_regex"

# (code, label_fr, regex pattern)
_REJECTION_RULES: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "OAB_ANORMALEMENT_BASSE",
        "Offre anormalement basse (OAB)",
        re.compile(r"anormalement\s+basse|\boab\b|moins\s+de\s+(?:20|25)\s*%", re.I),
    ),
    (
        "OFFRE_EXCESSIVE",
        "Offre excessive (> +20%)",
        re.compile(r"offre\s+excessive|plus\s+de\s+20\s*%|d[ée]passe\s+l['’]estimation", re.I),
    ),
    (
        "CAUTION_NON_CONFORME",
        "Caution provisoire manquante / non conforme",
        re.compile(r"caution(?:nement)?\s+(?:provisoire\s+)?(?:non\s+conforme|absent|manquant|insuffisant|non\s+joint|non\s+fourni)", re.I),
    ),
    (
        "DOSSIER_ADMIN_INCOMPLET",
        "Dossier administratif incomplet / non conforme",
        re.compile(r"dossier\s+administratif\s+(?:incomplet|non\s+conforme)|pi[èe]ces?\s+(?:administratives?\s+)?(?:manquant|non\s+fourni|expir[ée])", re.I),
    ),
    (
        "OFFRE_TECH_NON_CONFORME",
        "Offre technique non conforme / note insuffisante",
        re.compile(r"(?:offre|dossier)\s+technique\s+(?:non\s+conforme|insuffisant|incomplet)|note\s+technique\s+(?:inf[ée]rieure|[ée]liminatoire)|non\s+conformit[ée]\s+technique", re.I),
    ),
    (
        "HORS_DELAI",
        "Dépôt hors délai",
        re.compile(r"hors\s+d[ée]lai|apr[èe]s\s+(?:l['’]heure|la\s+date)\s+limite", re.I),
    ),
    (
        "OFFRE_ECARTEE_AUTRE",
        "Offre / concurrent écarté(e) ou éliminé(e)",
        re.compile(r"(?:concurrent|soumissionnaire|offre)s?\s+(?:a\s+[ée]t[ée]\s+|ont\s+[ée]t[ée]\s+)?(?:[ée]cart[ée]|rejet[ée]|[ée]limin[ée])", re.I),
    ),
)

_CANCELLATION_RULES: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "ANNULATION_CREDITS",
        "Crédits / budget indisponibles",
        re.compile(r"annul.{0,80}(?:cr[ée]dit|budg[ée]t|financier|financement)", re.I | re.S),
    ),
    (
        "ANNULATION_INTERET_GENERAL",
        "Motif d'intérêt général",
        re.compile(r"annul.{0,80}int[ée]r[êe]t\s+g[ée]n[ée]ral", re.I | re.S),
    ),
    (
        "ANNULATION_VICE_PROCEDURE",
        "Vice de procédure / erreur au CPS-RC",
        re.compile(r"annul.{0,80}(?:vice\s+de\s+proc[ée]dure|erreur|irr[ée]gularit[ée]|modification.{0,30}cps)", re.I | re.S),
    ),
    (
        "ANNULATION_BESOIN_MODIFIE",
        "Disparition ou modification du besoin",
        re.compile(r"annul.{0,80}(?:disparition|modification|changement)\s+du\s+besoin|sans\s+objet", re.I | re.S),
    ),
)

_BIDDER_COUNT_RE = re.compile(
    r"\b(\d{1,3})\s+(?:concurrents?|soumissionnaires?|plis?\s+re[çc]us?|offres?\s+re[çc]ues?)\b",
    re.I,
)
_REJECTED_COUNT_RE = re.compile(
    r"\b(\d{1,3})\s+(?:concurrents?|soumissionnaires?|offres?|plis?)\s+(?:[ée]cart[ée]s?|rejet[ée]s?|[ée]limin[ée]s?)\b",
    re.I,
)
_TECH_SCORE_RE = re.compile(r"note\s+technique|bar[èe]me|points?\s+obtenus?|score\s+technique", re.I)


def _snippet(text: str, start: int, end: int, radius: int = 90) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    return re.sub(r"\s+", " ", text[lo:hi]).strip()[:220]


def extract_jal_competitive_intel(
    ocr_text: Optional[str],
    *,
    doc_type: Optional[str] = None,
    outcome: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically extract structured competitive & rejection signals from JAL text."""
    raw = str(ocr_text or "").strip()
    dt = str(doc_type or "").strip().lower()
    out = str(outcome or "").strip().lower()

    if not raw:
        has_rich = dt in ("extrait_pv", "annulation")
        return {
            "doc_type": dt or None,
            "bidder_count": None,
            "rejected_count": None,
            "rejection_motifs": [],
            "cancellation_reason": None,
            "technical_scores_present": False,
            "has_rich_signal": has_rich,
            "excerpt": None,
            "extractor_version": EXTRACTOR_VERSION,
        }

    # Normalize whitespace slightly for regexes while preserving verbatim snippets
    flat = re.sub(r"\s+", " ", raw)

    motifs: List[Dict[str, str]] = []
    seen_codes = set()
    first_excerpt: Optional[str] = None
    for code, label, rx in _REJECTION_RULES:
        m = rx.search(flat)
        if not m:
            continue
        # Only keep generic OFFRE_ECARTEE_AUTRE if no more specific motif fired
        if code == "OFFRE_ECARTEE_AUTRE" and motifs:
            continue
        if code in seen_codes:
            continue
        seen_codes.add(code)
        ex = _snippet(flat, m.start(), m.end())
        if first_excerpt is None:
            first_excerpt = ex
        motifs.append({"code": code, "label": label, "excerpt": ex})

    cancellation_reason: Optional[str] = None
    if dt == "annulation" or out in ("annule", "annulé") or re.search(r"\bannul(?:ation|[ée])\b", flat, re.I):
        for _ccode, clabel, rx in _CANCELLATION_RULES:
            m = rx.search(flat)
            if m:
                cancellation_reason = clabel
                if first_excerpt is None:
                    first_excerpt = _snippet(flat, m.start(), m.end())
                break

    bidder_count: Optional[int] = None
    bm = _BIDDER_COUNT_RE.search(flat)
    if bm:
        val = int(bm.group(1))
        if 1 <= val <= 200:
            bidder_count = val

    rejected_count: Optional[int] = None
    rm = _REJECTED_COUNT_RE.search(flat)
    if rm:
        val = int(rm.group(1))
        if 0 <= val <= 200 and (bidder_count is None or val <= bidder_count):
            rejected_count = val

    tech_scores = bool(_TECH_SCORE_RE.search(flat))

    has_rich = bool(
        dt in ("extrait_pv", "annulation")
        or motifs
        or cancellation_reason
        or (rejected_count is not None and rejected_count > 0)
    )

    if first_excerpt is None and has_rich:
        first_excerpt = flat[:220]

    return {
        "doc_type": dt or None,
        "bidder_count": bidder_count,
        "rejected_count": rejected_count,
        "rejection_motifs": motifs,
        "cancellation_reason": cancellation_reason,
        "technical_scores_present": tech_scores,
        "has_rich_signal": has_rich,
        "excerpt": first_excerpt,
        "extractor_version": EXTRACTOR_VERSION,
    }


def build_jal_insight_embed_text(row: Dict[str, Any]) -> str:
    """Build compact text representation for embedding rich `ao_jal_insights` rows."""
    parts: List[str] = []
    if row.get("doc_type"):
        parts.append(str(row["doc_type"]).replace("_", " "))
    if row.get("buyer_slug"):
        parts.append(str(row["buyer_slug"]).replace("-", " ").replace("_", " "))
    if row.get("cancellation_reason"):
        parts.append(f"Annulation: {row['cancellation_reason']}")
    motifs = row.get("rejection_motifs") or []
    if motifs:
        parts.append("Motifs: " + "; ".join(str(m.get("label") or m.get("code") or "") for m in motifs))
    if row.get("excerpt"):
        parts.append(str(row["excerpt"]))
    return " | ".join(p for p in parts if p)[:1100]


def extract_pdf_text_light(pdf_path: Path, *, max_pages: int = 4, max_chars: int = 6000) -> str:
    """Fast local text extraction (pypdf / fitz) with OCR fallback when text is empty."""
    if not pdf_path.exists():
        return ""
    text_parts: List[str] = []
    try:
        import fitz  # PyMuPDF

        with fitz.open(str(pdf_path)) as doc:
            for page in list(doc)[:max_pages]:
                t = (page.get_text("text") or "").strip()
                if t:
                    text_parts.append(t)
    except Exception:
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(pdf_path))
            for page in reader.pages[:max_pages]:
                t = (page.extract_text() or "").strip()
                if t:
                    text_parts.append(t)
        except Exception:
            pass
    joined = "\n\n".join(text_parts).strip()
    if len(joined) >= 60:
        return joined[:max_chars]

    # Scanned PDF fallback via pdftoppm + pytesseract (both installed in prod mp_web; works without PyMuPDF)
    try:
        import subprocess
        import tempfile
        import pytesseract
        from PIL import Image

        head = pdf_path.read_bytes()[:4]
        ocr_parts: List[str] = []
        if head.startswith(b"\xff\xd8"):
            # Some PMMP "PDF" files are actually raw JPEG scans
            with Image.open(pdf_path) as img:
                t = (pytesseract.image_to_string(img, lang="fra+ara") or "").strip()
                if t:
                    ocr_parts.append(t)
        else:
            with tempfile.TemporaryDirectory() as td:
                prefix = str(Path(td) / "pg")
                subprocess.run(
                    ["pdftoppm", "-png", "-r", "180", "-f", "1", "-l", str(min(max_pages, 3)), str(pdf_path), prefix],
                    check=False,
                    timeout=35,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                for img_path in sorted(Path(td).glob("pg-*.png")):
                    with Image.open(img_path) as img:
                        t = (pytesseract.image_to_string(img, lang="fra+ara") or "").strip()
                        if t:
                            ocr_parts.append(t)
        return "\n\n".join(ocr_parts).strip()[:max_chars]
    except Exception as exc:
        logger.debug("OCR fallback skipped for %s: %s", pdf_path.name, type(exc).__name__)
        return joined[:max_chars]
