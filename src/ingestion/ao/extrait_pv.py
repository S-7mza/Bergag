"""Deterministic HTML parser for TGR `Extrait du PV` pages (`?page=entreprise.ExtraitPV`).

Used as a zero-LLM-cost fallback in `run_jal_archive_wave.py` when
`EntrepriseDownloadAvisJAL` is missing or returns an empty HTML shell.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

_FR_MONTHS: Dict[str, int] = {
    "jan": 1, "janv": 1, "janvier": 1,
    "fev": 2, "fév": 2, "fevr": 2, "févr": 2, "fevrier": 2, "février": 2,
    "mar": 3, "mars": 3,
    "avr": 4, "avril": 4,
    "mai": 5,
    "jun": 6, "juin": 6,
    "jul": 7, "juil": 7, "juillet": 7,
    "aou": 8, "aoû": 8, "aout": 8, "août": 8,
    "sep": 9, "sept": 9, "septembre": 9,
    "oct": 10, "octobre": 10,
    "nov": 11, "novembre": 11,
    "dec": 12, "déc": 12, "decembre": 12, "décembre": 12,
}

_EMPTY_MARKERS = {"", "néant", "neant", "-", "--", "n/a", "aucun", "aucune", "sans"}
_EXTRAIT_PV_HREF_RE = re.compile(r"page=entreprise\.ExtraitPV\b", re.I)
_DDMMYYYY_RE = re.compile(r"\b(\d{2})/(\d{2})/(20\d{2})\b")
_FR_DATE_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\.?\s+(20\d{2})\b")
_SPACE_RE = re.compile(r"\s+")
_AMOUNT_RE = re.compile(r"(\d[\d\s.,]*\d)\s*(?:dh|dhs|mad)?", re.I)


def _norm_ws(raw: str) -> str:
    return _SPACE_RE.sub(" ", (raw or "").replace("\xa0", " ")).strip()


def _is_empty_value(val: str) -> bool:
    v = _norm_ws(val).lower().rstrip(".;:")
    return v in _EMPTY_MARKERS


def _parse_date(raw: str) -> Optional[date]:
    s = _norm_ws(raw)
    if not s:
        return None
    m = _DDMMYYYY_RE.search(s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    m_fr = _FR_DATE_RE.search(s)
    if m_fr:
        mo = _FR_MONTHS.get(m_fr.group(2).lower())
        if mo:
            try:
                return date(int(m_fr.group(3)), mo, int(m_fr.group(1)))
            except ValueError:
                return None
    return None


def _extract_label_value(text: str, label_pattern: str, stop_patterns: List[str]) -> str:
    stops = "|".join(stop_patterns)
    pat = re.compile(
        rf"{label_pattern}\s*:?\s*(.*?)(?=(?:{stops})|$)",
        re.I | re.S,
    )
    m = pat.search(text)
    if not m:
        return ""
    return _norm_ws(m.group(1))


def extract_extrait_pv_url(html: str, *, base_url: str = "https://www.marchespublics.gov.ma") -> Optional[str]:
    """Returns the first `?page=entreprise.ExtraitPV` URL found in an AO detail HTML page."""
    if not html or "extraitpv" not in html.lower():
        return None
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if _EXTRAIT_PV_HREF_RE.search(href):
            return urljoin(base_url.rstrip("/") + "/", href)
    return None


@dataclass
class ExtraitPvParsed:
    """Structured outcome parsed deterministically from TGR `Extrait du PV` HTML."""

    outcome: Optional[str] = None  # "infructueux" | "attribue" | None
    winner_names: List[str] = field(default_factory=list)
    amount_mad: Optional[float] = None
    commission_end_date: Optional[date] = None
    publication_date: Optional[date] = None
    procedure_label: Optional[str] = None
    infructueux_declaration: str = ""
    retained_bidders: str = ""
    justification: str = ""
    cancellation_reason: Optional[str] = None
    inferred_from_empty_pv: bool = False
    sha256: str = ""
    raw_excerpt: str = ""

    def to_jal_record(self) -> Dict[str, object]:
        return {
            "doc_type": "extrait_pv_html",
            "outcome": self.outcome or "other",
            "winners": list(self.winner_names),
            "amount_mad": self.amount_mad,
            "tax_basis": "unknown",
            "opening_date": self.commission_end_date.isoformat() if self.commission_end_date else None,
            "award_date": self.commission_end_date.isoformat() if self.commission_end_date else None,
            "cancellation_reason": self.cancellation_reason,
            "inferred_from_empty_pv": self.inferred_from_empty_pv,
            "procedure_label": self.procedure_label,
            "justification": self.justification or None,
            "lots": [],
        }


_SECTION_STOPS = [
    r"Liste\s+des\s+concurrents\s+ayant\s+d[ée]pos[ée]\s+un\s+pli",
    r"Dossier\s+Administratif",
    r"Liste\s+des\s+concurrents\s+ou\s+architectes\s+[ée]vinc[ée]s",
    r"Liste\s+des\s+concurrents\s+ou\s+architectes\s+admissibles\s+sans\s+r[ée]serve",
    r"Liste\s+des\s+concurrents\s+ou\s+architectes\s+admissibles\s+avec\s+r[ée]serve",
    r"Offre\s+Technique",
    r"Montant\s+des\s+actes\s+d['’]engagement\s+des\s+concurrents",
    r"Concurrents\s+Retenus",
    r"Justification\s+du\s+choix\s+de\s+l['’]attributaire",
    r"D[ée]claration\s+Infructueux",
    r"Date\s+d['’]ach[èe]vement\s+des\s+travaux\s+de\s+la\s+commission",
    r"Retour\s+Copyright",
]


def parse_extrait_pv_html(html: str) -> Optional[ExtraitPvParsed]:
    """Deterministically parses a TGR `Extrait du PV` HTML page.

    Returns `None` if the page is not a valid Extrait du PV page or if the
    commission outcome is empty / inconclusive.
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    text = _norm_ws(soup.get_text(" ", strip=True))
    start_idx = text.lower().find("extrait du pv")
    if start_idx < 0:
        return None
    body = text[start_idx:]
    pv_sha = hashlib.sha256(body.encode("utf-8", errors="ignore")).hexdigest()

    # Ensure we actually have the PV decision section
    if "concurrents retenus" not in body.lower() and "infructueux" not in body.lower():
        return None

    pub_raw = _extract_label_value(
        body,
        r"Date\s+de\s+mise\s+en\s+ligne",
        [r"Date\s+et\s+heure\s+limite", r"Modalit[ée]s\s+de\s+r[ée]ponse"],
    )
    proc_raw = _extract_label_value(
        body,
        r"Proc[ée]dure",
        [r"Cat[ée]gorie\s+principale", r"Lieu\s+d['’]ex[ée]cution"],
    )
    comm_raw = _extract_label_value(
        body,
        r"Date\s+d['’]ach[èe]vement\s+des\s+travaux\s+de\s+la\s+commission(?:\s*\(ou\s+du\s+jury\))?",
        [r"Retour\b", r"Copyright\b"],
    )

    evinced_admin = _extract_label_value(body, r"Dossier\s+Administratif\s+Liste\s+des\s+concurrents\s+ou\s+architectes\s+[ée]vinc[ée]s", _SECTION_STOPS)
    if not evinced_admin:
        evinced_admin = _extract_label_value(body, r"Liste\s+des\s+concurrents\s+ou\s+architectes\s+[ée]vinc[ée]s", _SECTION_STOPS)
    adm_clean = _extract_label_value(body, r"Liste\s+des\s+concurrents\s+ou\s+architectes\s+admissibles\s+sans\s+r[ée]serve", _SECTION_STOPS)
    adm_res = _extract_label_value(body, r"Liste\s+des\s+concurrents\s+ou\s+architectes\s+admissibles\s+avec\s+r[ée]serve", _SECTION_STOPS)
    evinced_tech = _extract_label_value(body, r"Offre\s+Technique\s+Liste\s+des\s+concurrents\s+ou\s+architectes\s+[ée]vinc[ée]s", _SECTION_STOPS)
    bid_amounts = _extract_label_value(body, r"Montant\s+des\s+actes\s+d['’]engagement\s+des\s+concurrents", _SECTION_STOPS)
    retained = _extract_label_value(body, r"Concurrents\s+Retenus", _SECTION_STOPS)
    justification = _extract_label_value(body, r"Justification\s+du\s+choix\s+de\s+l['’]attributaire", _SECTION_STOPS)
    infructueux = _extract_label_value(body, r"D[ée]claration\s+Infructueux", _SECTION_STOPS)

    pub_dt = _parse_date(pub_raw)
    comm_dt = _parse_date(comm_raw)

    result = ExtraitPvParsed(
        commission_end_date=comm_dt,
        publication_date=pub_dt,
        procedure_label=(proc_raw.split("|")[0].strip() if proc_raw else None) or None,
        infructueux_declaration="" if _is_empty_value(infructueux) else infructueux,
        retained_bidders="" if _is_empty_value(retained) else retained,
        justification="" if _is_empty_value(justification) else justification,
        sha256=pv_sha,
        raw_excerpt=body[max(0, body.lower().find("liste des concurrents")):][:2500],
    )

    if result.infructueux_declaration:
        result.outcome = "infructueux"
        result.cancellation_reason = result.infructueux_declaration[:500]
        return result

    if result.retained_bidders:
        winner = result.retained_bidders[:240].strip()
        if len(winner) >= 2:
            result.outcome = "attribue"
            result.winner_names = [winner]
            # Parse explicit MAD amount from retained or bid_amounts text only when unambiguous
            m_amt = _AMOUNT_RE.search(result.retained_bidders)
            if m_amt and re.search(r"(?:dh|dhs|mad)", result.retained_bidders, re.I):
                raw_num = m_amt.group(1).replace(" ", "").replace("\xa0", "").replace(",", ".")
                try:
                    val = float(raw_num)
                    if val > 0:
                        result.amount_mad = val
                except ValueError:
                    pass
            return result

    all_empty = all(
        _is_empty_value(v)
        for v in (evinced_admin, adm_clean, adm_res, evinced_tech, bid_amounts, retained, justification)
    )
    if comm_dt is not None and all_empty:
        result.outcome = "infructueux"
        result.inferred_from_empty_pv = True
        result.cancellation_reason = (
            f"Extrait PV du {comm_dt.strftime('%d/%m/%Y')} : aucun pli / concurrents retenus = Néant "
            "(Déclaration Infructueux laissée vierge)."
        )
        return result

    return None
