"""
Executive-grade A4 PDF dossier generator for BDC (Art. 91) and AO (Appels d'Offres).

Generates 3 distinct, single-source-of-truth PDF documents using ReportLab:
- ``exec``: Fiche Exécutive Décisionnelle (strict 1-2 page synthesis & pricing corridor).
- ``rfq``: Demande de Prix Fournisseur (external-safe vendor quote request with ZERO internal scores/margins).
- ``full``: Dossier Complet d'Analyse & Soumission (regulatory clauses, full bordereau/lots, benchmark, DCE/CPS inventory).
"""

from __future__ import annotations

import io
import os
import re
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

# ---------------------------------------------------------------------------
# Color Palette & Font Registration
# ---------------------------------------------------------------------------
INK = colors.HexColor("#0f172a")
INK_MUTED = colors.HexColor("#475569")
INK_LIGHT = colors.HexColor("#64748b")
BORDER_SUBTLE = colors.HexColor("#cbd5e1")
BORDER_SOFT = colors.HexColor("#e2e8f0")
FILL_SOFT = colors.HexColor("#f8fafc")
FILL_HEADER = colors.HexColor("#f1f5f9")

EMERALD_DARK = colors.HexColor("#065f46")
EMERALD_MAIN = colors.HexColor("#059669")
EMERALD_BG = colors.HexColor("#ecfdf5")

SKY_DARK = colors.HexColor("#075985")
SKY_MAIN = colors.HexColor("#0284c7")
SKY_BG = colors.HexColor("#f0f9ff")

INDIGO_DARK = colors.HexColor("#3730a3")
INDIGO_MAIN = colors.HexColor("#4f46e5")
INDIGO_BG = colors.HexColor("#eef2ff")

AMBER_DARK = colors.HexColor("#92400e")
AMBER_MAIN = colors.HexColor("#d97706")
AMBER_BG = colors.HexColor("#fffbeb")

ROSE_DARK = colors.HexColor("#9f1239")
ROSE_MAIN = colors.HexColor("#e11d48")
ROSE_BG = colors.HexColor("#fff1f2")

VIOLET_DARK = colors.HexColor("#5b21b6")
VIOLET_BG = colors.HexColor("#f5f3ff")

_FONTS_INITIALIZED = False
_FONT_REGULAR = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
_FONT_ITALIC = "Helvetica-Oblique"
_USE_UNICODE_TTF = False


def _init_fonts() -> None:
    """Registers a Unicode TTF font family (DejaVu / Liberation / Arial) if present on the OS."""
    global _FONTS_INITIALIZED, _FONT_REGULAR, _FONT_BOLD, _FONT_ITALIC, _USE_UNICODE_TTF
    if _FONTS_INITIALIZED:
        return
    _FONTS_INITIALIZED = True

    candidates: List[Tuple[str, str, str]] = [
        # Linux / Debian (fonts-dejavu-core)
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
        ),
        # Linux Liberation Sans
        (
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
        ),
        # Windows Arial
        (
            r"C:\Windows\Fonts\arial.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            r"C:\Windows\Fonts\ariali.ttf",
        ),
        # Windows Calibri
        (
            r"C:\Windows\Fonts\calibri.ttf",
            r"C:\Windows\Fonts\calibrib.ttf",
            r"C:\Windows\Fonts\calibrii.ttf",
        ),
    ]
    for reg_path, bold_path, ital_path in candidates:
        if os.path.exists(reg_path) and os.path.exists(bold_path):
            try:
                pdfmetrics.registerFont(TTFont("BergagSans", reg_path))
                pdfmetrics.registerFont(TTFont("BergagSans-Bold", bold_path))
                if os.path.exists(ital_path):
                    pdfmetrics.registerFont(TTFont("BergagSans-Italic", ital_path))
                else:
                    pdfmetrics.registerFont(TTFont("BergagSans-Italic", reg_path))
                pdfmetrics.registerFontFamily(
                    "BergagSans",
                    normal="BergagSans",
                    bold="BergagSans-Bold",
                    italic="BergagSans-Italic",
                    boldItalic="BergagSans-Bold",
                )
                _FONT_REGULAR = "BergagSans"
                _FONT_BOLD = "BergagSans-Bold"
                _FONT_ITALIC = "BergagSans-Italic"
                _USE_UNICODE_TTF = True
                return
            except Exception:
                continue


# ---------------------------------------------------------------------------
# Text & Data Formatters
# ---------------------------------------------------------------------------
_EMOJI_STRIP_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF]+",
    flags=re.UNICODE,
)


def _clean_text(val: Any, fallback: str = "") -> str:
    """Strips emojis that fail to render in Type1/DejaVu fonts and normalizes whitespace."""
    if val is None:
        return fallback
    txt = str(val)
    txt = _EMOJI_STRIP_RE.sub("", txt)
    txt = txt.replace("\u2192", "->").replace("\u2197", "").replace("\u2022", " | ")
    if not _USE_UNICODE_TTF:
        txt = (
            txt.replace("\u2264", "<=")
            .replace("\u2265", ">=")
            .replace("\u00d7", "x")
            .replace("\u2014", "-")
            .replace("\u2013", "-")
            .replace("\u2026", "...")
            .replace("\u202f", " ")
            .replace("\u00a0", " ")
        )
        txt = txt.encode("latin-1", "ignore").decode("latin-1")
    txt = re.sub(r"[ \t]+", " ", txt).strip()
    return txt or fallback


def _fmt_mad(amount: Optional[float], fallback: str = "N/C") -> str:
    if amount is None:
        return fallback
    try:
        num = int(round(float(amount)))
        if num <= 0:
            return fallback
        return f"{num:,}".replace(",", " ") + " DH"
    except Exception:
        return fallback


def _fmt_dt(val: Any, include_time: bool = True) -> str:
    if val is None:
        return "N/C"
    if isinstance(val, datetime):
        return val.strftime("%d/%m/%Y %H:%M" if include_time else "%d/%m/%Y")
    s = str(val).strip()
    if not s:
        return "N/C"
    m = re.match(r"^(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{1,2}:\d{2}))?", s)
    if m:
        if include_time and m.group(4):
            return f"{m.group(1)}/{m.group(2)}/{m.group(3)} {m.group(4)}"
        return f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.strftime("%d/%m/%Y %H:%M" if include_time else "%d/%m/%Y")
    except Exception:
        return _clean_text(s[:16])


def _fmt_countdown(deadline_at: Any) -> Tuple[str, bool]:
    """Returns (countdown_label, is_urgent_48h)."""
    if deadline_at is None:
        return ("En cours", False)
    dt: Optional[datetime] = None
    if isinstance(deadline_at, datetime):
        dt = deadline_at
    else:
        s = str(deadline_at).strip()
        m = re.match(r"^(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{1,2}):(\d{2}))?", s)
        if m:
            dt = datetime(
                int(m.group(3)),
                int(m.group(2)),
                int(m.group(1)),
                int(m.group(4) or 10),
                int(m.group(5) or 0),
                tzinfo=timezone.utc,
            )
        else:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except Exception:
                dt = None
    if dt is None:
        return ("N/C", False)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    diff_sec = (dt - datetime.now(timezone.utc)).total_seconds()
    if diff_sec <= 0:
        return ("Clôturé", False)
    hrs = int(diff_sec // 3600)
    mins = int((diff_sec % 3600) // 60)
    if hrs >= 48:
        days = hrs // 24
        return (f"{days}j {hrs % 24}h restants", False)
    return (f"{hrs}h {mins:02d}m restants", True)


def _split_specs_lines(raw_specs: Any, max_lines: Optional[int] = None) -> List[str]:
    if not raw_specs:
        return []
    norm = (
        str(raw_specs)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    norm = re.sub(r"\s+[•●▪]\s+", "\n", norm)
    norm = re.sub(r"\s+-\s+(?=[A-ZÀ-ÿ0-9])", "\n", norm)
    norm = re.sub(r";\s+(?=[A-ZÀ-ÿ0-9])", "\n", norm)
    lines = [
        _clean_text(re.sub(r"^[\s\-•●▪]+", "", ln))
        for ln in norm.split("\n")
    ]
    lines = [ln for ln in lines if ln]
    if max_lines is not None and len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = lines[:max_lines] + [f"(+{extra} autre(s) spécification(s) technique(s))"]
    return lines


def parse_decision_summary(tender: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts structured chips, clean strategic recommendation, and deduplicated alerts."""
    raw = str(tender.get("llm_reasoning") or "").strip()
    is_hybrid = "Moteur Hybride Unifié" in raw
    ai_diag = tender.get("ai_matching") or {}
    if not isinstance(ai_diag, dict):
        ai_diag = {}

    chips: List[str] = []
    ia_rate = ai_diag.get("matching_rate")
    if ia_rate is None:
        m_ia = re.search(r"IA:\s*(\d+)%", raw, re.IGNORECASE)
        if m_ia:
            ia_rate = float(m_ia.group(1))
    if ia_rate is not None:
        chips.append(f"Fit IA: {round(float(ia_rate))}%")

    cov_rate = tender.get("coverage_score")
    if cov_rate is None:
        m_cov = re.search(r"Bordereau:\s*(\d+)%", raw, re.IGNORECASE)
        if m_cov:
            cov_rate = float(m_cov.group(1))
    if cov_rate is not None:
        lbl = "Lots/Tech" if tender.get("source_type") == "ao" else "Bordereau"
        chips.append(f"{lbl}: {round(float(cov_rate))}%")

    domain_val = ai_diag.get("primary_domain")
    if not domain_val:
        m_dom = re.search(r"Domaine\s*:\s*([^.\n]+)", raw, re.IGNORECASE)
        if m_dom:
            domain_val = m_dom.group(1).strip()
    if domain_val:
        chips.append(f"Domaine: {_clean_text(domain_val)}")

    m_rlhf = re.search(r"Modèle calibré par retours d'expérience\s*\(([^)]+)\)", raw, re.IGNORECASE)
    if m_rlhf:
        chips.append(f"Calibrage: {_clean_text(m_rlhf.group(1))}")

    m_sw = re.search(r"Préférence Swipe\s*\(([^)]+)\)", raw, re.IGNORECASE)
    if m_sw:
        chips.append(f"Swipe: {_clean_text(m_sw.group(1))}")

    techs = list(ai_diag.get("detected_technologies") or [])
    if not techs:
        m_t = re.search(r"Technologies\s*:\s*([^.\n•]+)", raw, re.IGNORECASE)
        if m_t and m_t.group(1).strip().lower() != "standard":
            techs = [s.strip() for s in m_t.group(1).split(",") if s.strip()]

    recommendation = _clean_text(ai_diag.get("strategic_recommendation") or "")
    if not recommendation and raw:
        if is_hybrid:
            body = re.sub(r"^⚡\s*Moteur Hybride Unifié\s*\([^)]+\)\s*[—\-–]?\s*", "", raw, flags=re.IGNORECASE)
            body = re.sub(r"Domaine\s*:\s*[^.]+\.\s*", "", body, flags=re.IGNORECASE)
            body = re.sub(r"Technologies\s*:\s*[^.]+\.\s*", "", body, flags=re.IGNORECASE)
            body = re.split(r"\s*•\s*(?:🧠|⚖️|🎯)", body)[0]
            recommendation = _clean_text(body)
        else:
            body = re.split(r"\s*•\s*(?:🧠|⚖️|🎯)", raw)[0]
            recommendation = _clean_text(body)

    seen: set[str] = set()
    vigilances: List[str] = []
    _, urgent_48h = _fmt_countdown(tender.get("deadline_at"))

    def _add_vig(msg: Any) -> None:
        c = _clean_text(msg)
        if not c:
            return
        k = c.lower()
        if k in seen:
            return
        seen.add(k)
        vigilances.append(c)

    dr = tender.get("dedicated_risk") or {}
    if isinstance(dr, dict):
        for r in dr.get("reasons") or []:
            _add_vig(r)
    for rf in tender.get("red_flags") or []:
        if urgent_48h and re.search(r"délai.*très court|clôture", str(rf), re.IGNORECASE):
            continue
        _add_vig(rf)

    return {
        "chips": chips,
        "technologies": [_clean_text(t) for t in techs if _clean_text(t)][:6],
        "recommendation": recommendation,
        "vigilances": vigilances[:6],
        "risk_label": _clean_text(dr.get("label")) if isinstance(dr, dict) else "",
        "risk_score": int(dr.get("score") or 0) if isinstance(dr, dict) else 0,
    }


# ---------------------------------------------------------------------------
# Running Header / Footer Canvas ("Page X / Y")
# ---------------------------------------------------------------------------
class _ProcurementPdfCanvas(canvas.Canvas):
    def __init__(self, *args, doc_meta: Optional[Dict[str, str]] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states: List[Dict[str, Any]] = []
        self._doc_meta = doc_meta or {}

    def showPage(self) -> None:
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_chrome(num_pages)
            super().showPage()
        super().save()

    def _draw_chrome(self, total_pages: int) -> None:
        w, h = A4
        margin_x = 13 * mm
        page_num = self._pageNumber
        self.saveState()

        # Running top header on page 2+ (page 1 has the full executive banner)
        if page_num > 1:
            self.setFont(_FONT_BOLD, 7.5)
            self.setFillColor(INK_MUTED)
            self.drawString(margin_x, h - 11.5 * mm, self._doc_meta.get("header_left", ""))
            self.setFont(_FONT_REGULAR, 7.5)
            self.setFillColor(INK_LIGHT)
            self.drawRightString(w - margin_x, h - 11.5 * mm, self._doc_meta.get("header_right", ""))
            self.setStrokeColor(BORDER_SOFT)
            self.setLineWidth(0.5)
            self.line(margin_x, h - 13.5 * mm, w - margin_x, h - 13.5 * mm)

        # Running footer on every page
        self.setStrokeColor(BORDER_SUBTLE)
        self.setLineWidth(0.5)
        self.line(margin_x, 12.5 * mm, w - margin_x, 12.5 * mm)
        self.setFont(_FONT_REGULAR, 7.5)
        self.setFillColor(INK_LIGHT)
        self.drawString(margin_x, 8.8 * mm, self._doc_meta.get("footer_left", ""))
        self.setFont(_FONT_BOLD, 7.5)
        self.setFillColor(INK_MUTED)
        self.drawRightString(w - margin_x, 8.8 * mm, f"Page {page_num} / {total_pages}")

        self.restoreState()


# ---------------------------------------------------------------------------
# Style & Building Blocks Helpers
# ---------------------------------------------------------------------------
def _build_styles() -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()["Normal"]
    return {
        "kicker": ParagraphStyle(
            "kicker", parent=base, fontName=_FONT_BOLD, fontSize=8, leading=10, textColor=EMERALD_DARK
        ),
        "title": ParagraphStyle(
            "title", parent=base, fontName=_FONT_BOLD, fontSize=13.5, leading=17, textColor=INK
        ),
        "subtitle": ParagraphStyle(
            "subtitle", parent=base, fontName=_FONT_REGULAR, fontSize=9, leading=12.5, textColor=INK_MUTED
        ),
        "section": ParagraphStyle(
            "section", parent=base, fontName=_FONT_BOLD, fontSize=9.5, leading=13, textColor=INK, spaceBefore=6, spaceAfter=4
        ),
        "label": ParagraphStyle(
            "label", parent=base, fontName=_FONT_BOLD, fontSize=7, leading=9, textColor=INK_LIGHT
        ),
        "kpi_val": ParagraphStyle(
            "kpi_val", parent=base, fontName=_FONT_BOLD, fontSize=10, leading=13, textColor=INK
        ),
        "kpi_sub": ParagraphStyle(
            "kpi_sub", parent=base, fontName=_FONT_REGULAR, fontSize=7.5, leading=10, textColor=INK_MUTED
        ),
        "body": ParagraphStyle(
            "body", parent=base, fontName=_FONT_REGULAR, fontSize=8.8, leading=12.5, textColor=INK
        ),
        "body_bold": ParagraphStyle(
            "body_bold", parent=base, fontName=_FONT_BOLD, fontSize=8.8, leading=12.5, textColor=INK
        ),
        "small": ParagraphStyle(
            "small", parent=base, fontName=_FONT_REGULAR, fontSize=7.8, leading=10.8, textColor=INK_MUTED
        ),
        "small_bold": ParagraphStyle(
            "small_bold", parent=base, fontName=_FONT_BOLD, fontSize=7.8, leading=10.8, textColor=INK
        ),
        "th": ParagraphStyle(
            "th", parent=base, fontName=_FONT_BOLD, fontSize=7.6, leading=10, textColor=INK_MUTED
        ),
        "th_right": ParagraphStyle(
            "th_right", parent=base, fontName=_FONT_BOLD, fontSize=7.6, leading=10, textColor=INK_MUTED, alignment=TA_RIGHT
        ),
        "th_center": ParagraphStyle(
            "th_center", parent=base, fontName=_FONT_BOLD, fontSize=7.6, leading=10, textColor=INK_MUTED, alignment=TA_CENTER
        ),
        "td_center": ParagraphStyle(
            "td_center", parent=base, fontName=_FONT_REGULAR, fontSize=8.2, leading=11, textColor=INK, alignment=TA_CENTER
        ),
        "td_right": ParagraphStyle(
            "td_right", parent=base, fontName=_FONT_BOLD, fontSize=8.3, leading=11, textColor=INK, alignment=TA_RIGHT
        ),
        "verdict_title": ParagraphStyle(
            "verdict_title", parent=base, fontName=_FONT_BOLD, fontSize=7, leading=9, alignment=TA_RIGHT, textColor=INK_MUTED
        ),
        "verdict_val": ParagraphStyle(
            "verdict_val", parent=base, fontName=_FONT_BOLD, fontSize=11, leading=13, alignment=TA_RIGHT, textColor=EMERALD_DARK
        ),
    }


def _verdict_palette(verdict: str) -> Tuple[colors.Color, colors.Color, colors.Color]:
    v = (verdict or "").upper()
    if v == "GO":
        return (EMERALD_DARK, EMERALD_BG, EMERALD_MAIN)
    if v in ("NO-GO", "ANNULÉ", "ANNULE"):
        return (ROSE_DARK, ROSE_BG, ROSE_MAIN)
    if v in ("CLÔTURÉ", "CLOTURE"):
        return (VIOLET_DARK, VIOLET_BG, VIOLET_DARK)
    return (AMBER_DARK, AMBER_BG, AMBER_MAIN)


def _p(text: Any, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(_clean_text(text)), style)


def _p_html(raw_markup: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(raw_markup, style)


def _section_heading(num: str, title: str, accent: colors.Color, st: Dict[str, ParagraphStyle]) -> Paragraph:
    hex_col = accent.hexval()[2:]
    return Paragraph(
        f'<font color="#{hex_col}"><b>{escape(num)}</b></font>  <b>{escape(_clean_text(title))}</b>',
        st["section"],
    )


def _kv_grid(cells: List[Tuple[str, str]], total_w: float, st: Dict[str, ParagraphStyle]) -> Table:
    """Renders a 2-column hairline key-value registry grid cleanly."""
    rows: List[List[Any]] = []
    for i in range(0, len(cells), 2):
        pair = cells[i : i + 2]
        row: List[Any] = []
        for lbl, val in pair:
            cell_html = (
                f'<font size="7" color="#64748b"><b>{escape(_clean_text(lbl.upper()))}</b></font><br/>'
                f'<font size="8.6" color="#0f172a">{escape(_clean_text(val or "Non précisé"))}</font>'
            )
            row.append(Paragraph(cell_html, st["body"]))
        if len(row) == 1:
            row.append(Paragraph("", st["body"]))
        rows.append(row)

    tbl = Table(rows, colWidths=[total_w / 2.0, total_w / 2.0])
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, BORDER_SUBTLE),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    return tbl


def _build_kpi_strip(kpis: List[Tuple[str, str, str, colors.Color]], total_w: float, st: Dict[str, ParagraphStyle]) -> Table:
    col_w = total_w / len(kpis)
    row = []
    for lbl, val, sub, val_col in kpis:
        vc_hex = val_col.hexval()[2:]
        html = (
            f'<font size="6.8" color="#64748b"><b>{escape(_clean_text(lbl.upper()))}</b></font><br/>'
            f'<font size="9.8" color="#{vc_hex}"><b>{escape(_clean_text(val))}</b></font><br/>'
            f'<font size="7.3" color="#475569">{escape(_clean_text(sub))}</font>'
        )
        row.append(Paragraph(html, st["body"]))

    tbl = Table([row], colWidths=[col_w] * len(kpis))
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.6, BORDER_SUBTLE),
                ("BACKGROUND", (0, 0), (-1, -1), FILL_SOFT),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    return tbl


def _build_bordereau_table(
    line_items: Sequence[Dict[str, Any]],
    total_w: float,
    st: Dict[str, ParagraphStyle],
    *,
    is_rfq: bool = False,
    limit: Optional[int] = None,
    max_specs_per_item: Optional[int] = None,
) -> Tuple[Table, int]:
    """Builds clean A4 Bordereau des Prix table (standard or RFQ quote fill-in)."""
    items = list(line_items or [])
    omitted = 0
    if limit is not None and len(items) > limit:
        omitted = len(items) - limit
        items = items[:limit]

    if is_rfq:
        widths = [14 * mm, total_w - 86 * mm, 13 * mm, 15 * mm, 22 * mm, 22 * mm]
        rows: List[List[Any]] = [
            [
                _p("N°", st["th_center"]),
                _p("Désignation & Spécifications Techniques", st["th"]),
                _p("Unité", st["th_center"]),
                _p("Qté", st["th_right"]),
                _p("P.U. HT", st["th_right"]),
                _p("Total HT", st["th_right"]),
            ]
        ]
    else:
        widths = [15 * mm, total_w - 49 * mm, 16 * mm, 18 * mm]
        rows = [
            [
                _p("N° Prix", st["th_center"]),
                _p("Désignation & Spécifications Techniques", st["th"]),
                _p("Unité", st["th_center"]),
                _p("Quantité", st["th_right"]),
            ]
        ]

    for idx, li in enumerate(items, start=1):
        order_str = str(li.get("item_order") or idx).zfill(2)
        des = _clean_text(li.get("designation") or li.get("title") or "Prestation")
        spec_lines = _split_specs_lines(li.get("technical_specs"), max_lines=max_specs_per_item)
        cell_parts = [f"<b>{escape(des)}</b>"]
        for sl in spec_lines:
            cell_parts.append(f'<font size="7.6" color="#475569">- {escape(sl)}</font>')
        des_cell = Paragraph("<br/>".join(cell_parts), st["body"])

        qty_raw = li.get("quantity")
        qty_str = (
            str(int(qty_raw))
            if isinstance(qty_raw, (int, float)) and float(qty_raw).is_integer()
            else (str(qty_raw) if qty_raw is not None else "-")
        )
        unit_str = _clean_text(li.get("unit") or "U")

        row: List[Any] = [
            _p(order_str, st["td_center"]),
            des_cell,
            _p(unit_str, st["td_center"]),
            _p(qty_str, st["td_right"]),
        ]
        if is_rfq:
            row.extend([_p("__________", st["td_right"]), _p("__________", st["td_right"])])
        rows.append(row)

    tbl = Table(rows, colWidths=widths, repeatRows=1)
    style_cmds: List[Tuple[Any, ...]] = [
        ("GRID", (0, 0), (-1, -1), 0.45, BORDER_SUBTLE),
        ("BACKGROUND", (0, 0), (-1, 0), FILL_HEADER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]
    for r_idx in range(2, len(rows), 2):
        style_cmds.append(("BACKGROUND", (0, r_idx), (-1, r_idx), FILL_SOFT))
    tbl.setStyle(TableStyle(style_cmds))
    return tbl, omitted


def _build_ao_lots_table(
    lots: Sequence[Dict[str, Any]],
    total_w: float,
    st: Dict[str, ParagraphStyle],
    *,
    is_rfq: bool = False,
    limit: Optional[int] = None,
) -> Tuple[Table, int]:
    """Builds clean A4 AO Allotissement (Lots) table (standard or RFQ)."""
    items = list(lots or [])
    omitted = 0
    if limit is not None and len(items) > limit:
        omitted = len(items) - limit
        items = items[:limit]

    if is_rfq:
        widths = [18 * mm, total_w - 64 * mm, 24 * mm, 22 * mm]
        rows: List[List[Any]] = [
            [
                _p("Lot N°", st["th_center"]),
                _p("Intitulé du Lot", st["th"]),
                _p("Offre HT (DH)", st["th_right"]),
                _p("Délai", st["th_center"]),
            ]
        ]
    else:
        widths = [18 * mm, total_w - 72 * mm, 28 * mm, 26 * mm]
        rows = [
            [
                _p("Lot N°", st["th_center"]),
                _p("Objet du Lot", st["th"]),
                _p("Estimation TTC", st["th_right"]),
                _p("Caution Prov.", st["th_right"]),
            ]
        ]

    for idx, lot in enumerate(items, start=1):
        lot_num = str(lot.get("lot_num") or idx).zfill(2)
        title = _clean_text(lot.get("title") or "Lot principal")
        if is_rfq:
            rows.append([
                _p(f"Lot {lot_num}", st["td_center"]),
                _p(title, st["body_bold"]),
                _p("____________", st["td_right"]),
                _p("________", st["td_center"]),
            ])
        else:
            est = _fmt_mad(lot.get("estimation_mad"), "-")
            caut = _fmt_mad(lot.get("caution_mad"), "-")
            rows.append([
                _p(f"Lot {lot_num}", st["td_center"]),
                _p(title, st["body_bold"]),
                _p(est, st["td_right"]),
                _p(caut, st["td_right"]),
            ])

    tbl = Table(rows, colWidths=widths, repeatRows=1)
    style_cmds: List[Tuple[Any, ...]] = [
        ("GRID", (0, 0), (-1, -1), 0.45, BORDER_SUBTLE),
        ("BACKGROUND", (0, 0), (-1, 0), FILL_HEADER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]
    for r_idx in range(2, len(rows), 2):
        style_cmds.append(("BACKGROUND", (0, r_idx), (-1, r_idx), FILL_SOFT))
    tbl.setStyle(TableStyle(style_cmds))
    return tbl, omitted


# ---------------------------------------------------------------------------
# Main Public Entrypoint
# ---------------------------------------------------------------------------
def build_tender_pdf_bytes(
    *,
    tender: Dict[str, Any],
    mode: str = "full",
    pricing: Optional[Dict[str, Any]] = None,
    similar_awards: Optional[Dict[str, Any]] = None,
    buyer_art91_hint: Optional[Dict[str, Any]] = None,
    attachment_files: Optional[List[Dict[str, Any]]] = None,
    ao_brief: Optional[Dict[str, Any]] = None,
    company_profile: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Generates an executive-grade A4 PDF document for either a BDC or AO tender.

    Modes:
    - ``exec``: 1-2 page Fiche Exécutive (Verdict, KPIs, Synthèse, Corridor Prix, Aperçu Lots/Prix)
    - ``rfq``: External-safe Demande de Prix Fournisseur (zero internal scores, margins, or buyer Art. 91 intelligence)
    - ``full``: Dossier Complet d'Analyse & Soumission (all regulatory clauses, complete Bordereau/Lots, benchmark, pièces)
    """
    _init_fonts()
    eff_mode = mode if mode in ("exec", "rfq", "full") else "full"
    is_rfq = eff_mode == "rfq"
    is_exec = eff_mode == "exec"
    is_ao = str(tender.get("source_type") or "bdc").lower() == "ao"
    accent = SKY_MAIN if is_ao else EMERALD_MAIN

    st = _build_styles()
    margin_x = 13 * mm
    total_w = A4[0] - 2 * margin_x

    portal_id = tender.get("portal_id") or ""
    ref = _clean_text(tender.get("reference") or f"#{portal_id}")
    type_tag = "AO" if is_ao else "BDC"
    ao_det = tender.get("ao_detail") or {}
    if not isinstance(ao_det, dict):
        ao_det = {}
    proc_tag = _clean_text(ao_det.get("procedure_type") or ("AOO" if is_ao else "BDC Art. 91"))

    company = company_profile if isinstance(company_profile, dict) else {}
    company_name = _clean_text(company.get("company_name") or "MOSTACHAR INTELLIGENCE")
    now_str = datetime.now().strftime("%d/%m/%Y %H:%M")

    mode_titles = {
        "exec": "FICHE EXÉCUTIVE DÉCISIONNELLE",
        "rfq": "DEMANDE DE PRIX FOURNISSEUR (RFQ)",
        "full": "DOSSIER COMPLET D'ANALYSE & SOUMISSION",
    }
    doc_meta = {
        "header_left": (
            f"{company_name}  |  DEMANDE DE PRIX {type_tag}"
            if is_rfq
            else f"MOSTACHAR INTELLIGENCE  |  {type_tag} #{portal_id}  |  {ref}"
        ),
        "header_right": mode_titles[eff_mode],
        "footer_left": (
            f"{company_name}  |  Ref. RFQ-{portal_id}  |  {now_str}"
            if is_rfq
            else f"{ref} (#{portal_id})  |  Généré le {now_str}"
        ),
    }

    buf = io.BytesIO()
    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=16 * mm,
        bottomMargin=17 * mm,
        title=f"{type_tag} #{portal_id} - {mode_titles[eff_mode]}",
        author=company_name,
    )
    frame = Frame(
        margin_x,
        16 * mm,
        total_w,
        A4[1] - 32 * mm,
        leftPadding=0,
        rightPadding=0,
        topPadding=0,
        bottomPadding=0,
    )
    doc.addPageTemplates([PageTemplate(id="A4", frames=[frame])])

    story: List[Any] = []
    cd_label, is_urgent = _fmt_countdown(tender.get("deadline_at"))
    dl_str = _fmt_dt(tender.get("deadline_at"), include_time=True)
    pub_str = _fmt_dt(tender.get("published_at"), include_time=False)

    # =========================================================================
    # MODE: RFQ (External-Safe Commercial Vendor Document)
    # =========================================================================
    if is_rfq:
        # Company & Document Banner
        co_lines = [f'<font size="11" color="#0f172a"><b>{escape(company_name)}</b></font>']
        legal_bits = [
            _clean_text(company.get(k))
            for k in ("legal_form", "city", "address")
            if _clean_text(company.get(k))
        ]
        if legal_bits:
            co_lines.append(f'<font size="7.8" color="#475569">{escape(" · ".join(legal_bits))}</font>')
        ids_bits = []
        if company.get("ice"):
            ids_bits.append(f"ICE: {_clean_text(company['ice'])}")
        if company.get("rc"):
            ids_bits.append(f"RC: {_clean_text(company['rc'])}")
        if company.get("phone"):
            ids_bits.append(f"Tél: {_clean_text(company['phone'])}")
        if company.get("email"):
            ids_bits.append(_clean_text(company["email"]))
        if ids_bits:
            co_lines.append(f'<font size="7.4" color="#64748b">{escape(" | ".join(ids_bits))}</font>')

        rfq_box_html = (
            f'<font size="7.2" color="#3730a3"><b>CONSULTATION FOURNISSEUR</b></font><br/>'
            f'<font size="11.5" color="#0f172a"><b>DEMANDE DE PRIX</b></font><br/>'
            f'<font size="8" color="#475569">Réf. RFQ-{escape(str(portal_id))} | Date: {escape(now_str[:10])}</font>'
        )
        hdr_tbl = Table(
            [[Paragraph("<br/>".join(co_lines), st["body"]), Paragraph(rfq_box_html, st["verdict_title"])]],
            colWidths=[total_w * 0.62, total_w * 0.38],
        )
        hdr_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, 0), FILL_SOFT),
                    ("BACKGROUND", (1, 0), (1, 0), INDIGO_BG),
                    ("BOX", (0, 0), (-1, -1), 0.7, BORDER_SUBTLE),
                    ("LINEBEFORE", (1, 0), (1, 0), 0.7, INDIGO_MAIN),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("LEFTPADDING", (0, 0), (-1, -1), 9),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ]
            )
        )
        story.append(hdr_tbl)
        story.append(Spacer(1, 5 * mm))

        story.append(_p(f"Objet : {tender.get('title') or ''}", st["title"]))
        story.append(Spacer(1, 3 * mm))

        rfq_proc_label = _clean_text(ao_det.get("procedure_type") or ("Appel d'Offres" if is_ao else "Bon de Commande"))
        story.append(
            _kv_grid(
                [
                    ("Référence Marché", f"{rfq_proc_label} N° {ref}"),
                    ("Lieu de Livraison / Exécution", str(tender.get("execution_location") or "Maroc")),
                    ("Catégorie / Prestation", str(tender.get("main_category") or tender.get("prestation_type") or "Fournitures / Services")),
                    ("Retour Offre Souhaité Avant", f"{dl_str} (hors délai d'établissement interne)"),
                ],
                total_w,
                st,
            )
        )
        story.append(Spacer(1, 4 * mm))

        if is_ao and (ao_det.get("lots") or []):
            lots = list(ao_det.get("lots") or [])
            story.append(_section_heading("§ I.", f"Allotissement à Chiffrer ({len(lots)} lot(s))", INDIGO_MAIN, st))
            lot_tbl, _ = _build_ao_lots_table(lots, total_w, st, is_rfq=True)
            story.append(lot_tbl)
        else:
            items = list(tender.get("line_items") or [])
            story.append(_section_heading("§ I.", f"Bordereau Technique à Chiffrer ({len(items)} poste(s))", INDIGO_MAIN, st))
            if items:
                b_tbl, _ = _build_bordereau_table(items, total_w, st, is_rfq=True)
                story.append(b_tbl)
            else:
                story.append(_p("Consulter le CPS / DCE joint pour le détail des prestations.", st["small"]))

        story.append(Spacer(1, 5 * mm))
        story.append(_section_heading("§ II.", "Conditions Commerciales & Validation Fournisseur", INDIGO_MAIN, st))
        story.append(
            _kv_grid(
                [
                    ("Validité de l'Offre", "30 jours minimum (ou 60 jours pour AO)"),
                    ("TVA Applicable", "Prix à indiquer en MAD HT et taux TVA (%)"),
                    ("Délai de Livraison Ferme", "À préciser par article / globalement (en jours ouvrables)"),
                    ("Garantie & Origine", "Matériel neuf d'origine, fiche technique jointe exigée"),
                    ("Total HT / TTC Offert (MAD)", "HT : _______________ DH   |   TTC : _______________ DH"),
                    ("Cachet, Date & Signature Fournisseur", "\n\n"),
                ],
                total_w,
                st,
            )
        )

        doc.build(
            story,
            canvasmaker=lambda *a, **kw: _ProcurementPdfCanvas(*a, doc_meta=doc_meta, **kw),
        )
        return buf.getvalue()

    # =========================================================================
    # MODES: EXEC & FULL (Internal Mostachar Executive & Complete Dossier)
    # =========================================================================
    verdict = str(tender.get("decision_verdict") or "ANALYSE").upper()
    score = tender.get("match_score")
    score_str = f" · {round(float(score))}%" if score is not None else ""
    v_ink, v_bg, v_border = _verdict_palette(verdict)
    v_hex = v_ink.hexval()[2:]
    kicker_hex = accent.hexval()[2:]

    kicker_html = (
        f'<font size="7.5" color="#{kicker_hex}"><b>{escape(proc_tag)}</b></font>  '
        f'<font size="7.5" color="#475569">|  N° {escape(ref)}  |  ID #{escape(str(portal_id))}</font><br/>'
        f'<font size="12.5" color="#0f172a"><b>{escape(_clean_text(tender.get("title") or ""))}</b></font><br/>'
        f'<font size="8.3" color="#3730a3"><b>{escape(_clean_text(tender.get("buyer_name") or "Organisme Public"))}</b></font>'
        f'<font size="8.3" color="#64748b">  |  {escape(_clean_text(tender.get("execution_location") or "Maroc (National)"))}</font>'
    )
    verdict_html = (
        f'<font size="6.5" color="#475569"><b>VERDICT MOSTACHAR</b></font><br/>'
        f'<font size="11.5" color="#{v_hex}"><b>{escape(verdict + score_str)}</b></font><br/>'
        f'<font size="7" color="#475569">{escape(mode_titles[eff_mode].split()[0] + " · " + type_tag)}</font>'
    )
    banner_tbl = Table(
        [[Paragraph(kicker_html, st["body"]), Paragraph(verdict_html, st["verdict_title"])]],
        colWidths=[total_w * 0.74, total_w * 0.26],
    )
    banner_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, 0), FILL_SOFT),
                ("BACKGROUND", (1, 0), (1, 0), v_bg),
                ("BOX", (0, 0), (-1, -1), 0.75, BORDER_SUBTLE),
                ("LINEBEFORE", (1, 0), (1, 0), 1.0, v_border),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ]
        )
    )
    story.append(banner_tbl)
    story.append(Spacer(1, 3 * mm))

    # Compact Urgent / Site-Visit Banner (Single Source of Truth)
    alerts_banner: List[str] = []
    if is_urgent:
        alerts_banner.append(f"URGENT : Clôture dans {cd_label.replace(' restants', '')} - Soumission prioritaire requise.")
    if is_ao and ao_det.get("visite_obligatoire"):
        v_dt = _clean_text(ao_det.get("visite_date") or "")
        alerts_banner.append(f"VISITE DES LIEUX OBLIGATOIRE{(' le ' + v_dt) if v_dt else ''}")
    if alerts_banner:
        al_tbl = Table(
            [[Paragraph(f'<font size="8.2" color="#92400e"><b>{"  |  ".join(escape(a) for a in alerts_banner)}</b></font>', st["body"])]],
            colWidths=[total_w],
        )
        al_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), AMBER_BG),
                    ("BOX", (0, 0), (-1, -1), 0.6, AMBER_MAIN),
                    ("TOPPADDING", (0, 0), (-1, -1), 4.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(al_tbl)
        story.append(Spacer(1, 3 * mm))

    # 4 Vital Signs KPI Strip
    pr = pricing if isinstance(pricing, dict) else {}
    sim = similar_awards if isinstance(similar_awards, dict) else {}
    pe = sim.get("price_estimation") or {}
    art91 = buyer_art91_hint if isinstance(buyer_art91_hint, dict) else {}

    if is_ao:
        lots_list = list(ao_det.get("lots") or [])
        kpis = [
            ("Date Limite", dl_str, cd_label, AMBER_DARK if is_urgent else INK),
            ("Estimation TTC", _fmt_mad(ao_det.get("estimation_mad"), "Non publiée"), _clean_text(ao_det.get("attribution_mode") or "Moins-disant"), EMERALD_DARK),
            ("Caution Provisoire", _fmt_mad(ao_det.get("caution_provisoire_mad"), "Non précisée"), "Garantie bancaire", AMBER_DARK),
            ("Allotissement", f"{len(lots_list) or 1} lot(s)", _clean_text(ao_det.get("dce_size_label") or f"Publié {pub_str}"), SKY_DARK),
        ]
    else:
        items_list = list(tender.get("line_items") or [])
        base_ht = pr.get("base_cost_ht")
        ex_pct = None
        if art91.get("found") and art91.get("lignes_budgetaires"):
            ex_pct = art91["lignes_budgetaires"][0].get("exhaustion_pct")
        kpis = [
            ("Date Limite", dl_str, cd_label, AMBER_DARK if is_urgent else INK),
            ("Plafond / Base HT", _fmt_mad(base_ht, "<= 500 000 DH"), "Coût estimatif HT" if base_ht else "Plafond Art. 91 TTC/an", EMERALD_DARK),
            ("Bordereau", f"{len(items_list)} prix", f"TVA {(items_list[0].get('tva_rate') if items_list else 20) or 20}%", INK),
            ("Publication & Art. 91", pub_str, f"Art.91: {ex_pct}%" if ex_pct is not None else str(tender.get("status") or "Actif"), INDIGO_DARK),
        ]
    story.append(_build_kpi_strip(kpis, total_w, st))
    story.append(Spacer(1, 4 * mm))

    # Synthèse Décisionnelle & Vigilance (Parsed cleanly, Zero Duplication)
    parsed = parse_decision_summary(tender)
    brief = ao_brief if isinstance(ao_brief, dict) else {}
    ag_study = tender.get("antigravity_study") if isinstance(tender.get("antigravity_study"), dict) else {}

    synth_lines: List[str] = []
    if parsed["chips"]:
        chips_str = "  |  ".join(parsed["chips"] + parsed["technologies"])
        synth_lines.append(f'<font size="7.8" color="#3730a3"><b>Indicateurs :</b> {escape(chips_str)}</font>')
    if parsed["recommendation"]:
        synth_lines.append(f'<font size="8.6" color="#0f172a"><b>Recommandation :</b> {escape(parsed["recommendation"])}</font>')
    if brief.get("summary"):
        excerpt = _clean_text(brief["summary"])
        if is_exec and len(excerpt) > 360:
            excerpt = excerpt[:357] + "..."
        synth_lines.append(f'<font size="8.2" color="#065f46"><b>Note Stratégique ({_clean_text(brief.get("decision") or "IA")}):</b> {escape(excerpt)}</font>')
    if parsed["risk_label"]:
        synth_lines.append(f'<font size="8" color="#9f1239"><b>Score Risque Intégrité :</b> {escape(parsed["risk_label"])} ({parsed["risk_score"]}/100)</font>')
    for vig in parsed["vigilances"]:
        synth_lines.append(f'<font size="8" color="#92400e">[!] {escape(vig)}</font>')

    if synth_lines:
        story.append(_section_heading("SYNTHÈSE", "Décision & Points de Vigilance", accent, st))
        s_tbl = Table([[Paragraph("<br/>".join(synth_lines), st["body"])]], colWidths=[total_w])
        s_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), v_bg),
                    ("BOX", (0, 0), (-1, -1), 0.6, v_border),
                    ("TOPPADDING", (0, 0), (-1, -1), 6.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6.5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(s_tbl)
        story.append(Spacer(1, 4 * mm))

    # Section § I: Regulatory Clauses (only full OR AO key clauses)
    if not is_exec:
        if is_ao:
            story.append(_section_heading("§ I.", "Clauses Administratives, Ouverture & Qualifications", accent, st))
            c_admin = ao_det.get("contact_administratif") if isinstance(ao_det.get("contact_administratif"), dict) else {}
            contact_txt = " ".join(filter(None, [_clean_text(c_admin.get("name")), _clean_text(c_admin.get("email"))])) or "Voir Règlement de Consultation"
            refs_txt = ", ".join(_clean_text(r) for r in (ao_det.get("references_requises") or [])) or "Voir Règlement de Consultation (RC)"
            story.append(
                _kv_grid(
                    [
                        ("Ouverture des Plis", str(ao_det.get("lieu_ouverture_plis") or "Voir RC")),
                        ("Modalités de Dépôt", str(ao_det.get("modalites_reponse") or "Dépôt électronique (Admin / Technique / Financier)")),
                        ("Contact Maître d'Ouvrage", contact_txt),
                        ("Qualifications & Références", refs_txt),
                    ],
                    total_w,
                    st,
                )
            )
        else:
            story.append(_section_heading("§ I.", "Cadre Art. 91, Dépôt & Intégrité Acheteur", accent, st))
            dom_w = (tender.get("dedicated_risk") or {}).get("dominant_winner") if isinstance(tender.get("dedicated_risk"), dict) else None
            integrity_txt = (
                f"Titulaire récurrent: {dom_w.get('name')} ({dom_w.get('share_pct')}% sur {dom_w.get('total')} BDC)"
                if isinstance(dom_w, dict) and dom_w.get("name")
                else (
                    f"{art91.get('total_bdc_count', 0)} BDC attribués | {(art91.get('overall_concentration') or {}).get('distinct_winners_count', 0)} attributaire(s) distinct(s)"
                    if art91.get("found")
                    else "Aucune concentration anormale détectée"
                )
            )
            story.append(
                _kv_grid(
                    [
                        ("Cadre Légal", "Bon de Commande - Décret n° 2-22-431 (Article 91)"),
                        ("Canal de Remise", "Dépôt électronique sur marchespublics.gov.ma"),
                        ("Intégrité Acheteur", integrity_txt),
                        ("Statut & Catégorie", f"{tender.get('status') or 'Actif'} | {tender.get('main_category') or 'Marché Public'}"),
                    ],
                    total_w,
                    st,
                )
            )
        story.append(Spacer(1, 4 * mm))

    # Section § II: Financial Target & Market Corridor (shown prominently in both Exec & Full)
    med_mad = pe.get("median_mad") or pe.get("median_amount_mad")
    has_pricing_block = bool(pr.get("recommended_bid_ttc") or med_mad or (is_ao and ao_det.get("estimation_mad")))
    if has_pricing_block:
        sec_num = "§ II." if not is_exec else "FINANCES"
        story.append(_section_heading(sec_num, "Positionnement Prix & Benchmark Marché", accent, st))
        if is_ao:
            est_m = ao_det.get("estimation_mad")
            target_m = pr.get("recommended_bid_ttc") or est_m
            fin_kpis = [
                ("Estimation Officielle", _fmt_mad(est_m, "N/P"), "Base Maître d'Ouvrage", INK),
                ("Offre Cible Conseillée", _fmt_mad(target_m, "N/P"), f"Marge cible {int(pr.get('target_margin_pct') or 20)}%", EMERALD_DARK),
                ("Médiane Marché", _fmt_mad(med_mad, "N/C"), f"Échantillon: {pe.get('sample_size') or 0} avis", AMBER_DARK),
                ("Fourchette P25 - P75", f"{_fmt_mad(pe.get('p25_mad'), '-')} / {_fmt_mad(pe.get('p75_mad'), '-')}", "Corridor historique", INDIGO_DARK),
            ]
        else:
            fin_kpis = [
                ("Base Coût Estimée HT", _fmt_mad(pr.get("base_cost_ht"), "N/C"), "Estimation interne", INK),
                ("Plancher 0% TTC", _fmt_mad(pr.get("floor_price_ttc"), "N/C"), "Seuil rentabilité", INK_MUTED),
                ("Devis Conseillé TTC", _fmt_mad(pr.get("recommended_bid_ttc"), "N/C"), f"Marge {int(pr.get('target_margin_pct') or 25)}% ({_fmt_mad(pr.get('gross_margin_mad'), '0 DH')})", EMERALD_DARK),
                ("Médiane Marché", _fmt_mad(med_mad, "N/C"), f"Échantillon: {pe.get('sample_size') or 0} avis | {pe.get('avg_devis_count') or '-'} devis", AMBER_DARK),
            ]
        story.append(_build_kpi_strip(fin_kpis, total_w, st))

        # Top Historical Competitors / Similar Awards
        top_comps = list(sim.get("top_competitors") or [])[: (3 if is_exec else 6)]
        sim_aws = list(sim.get("similar_awards") or [])[: (3 if is_exec else 6)]
        if top_comps and not is_exec:
            story.append(Spacer(1, 2.5 * mm))
            comp_rows = [[_p("Concurrent Attributaire", st["th"]), _p("Marchés", st["th_center"]), _p("Dont cet Acheteur", st["th_center"]), _p("Montant Moyen", st["th_right"])]]
            for c in top_comps:
                comp_rows.append([
                    _p(c.get("winner_name") or "-", st["body_bold"]),
                    _p(str(c.get("wins_count") or 0), st["td_center"]),
                    _p(str(c.get("same_buyer_wins") or 0), st["td_center"]),
                    _p(_fmt_mad(c.get("avg_amount_mad"), "N/C"), st["td_right"]),
                ])
            ctbl = Table(comp_rows, colWidths=[total_w - 64 * mm, 18 * mm, 22 * mm, 24 * mm], repeatRows=1)
            ctbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.45, BORDER_SUBTLE), ("BACKGROUND", (0, 0), (-1, 0), FILL_HEADER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
            story.append(ctbl)

        if sim_aws:
            story.append(Spacer(1, 2.5 * mm))
            aw_rows = [[_p("Sim.", st["th_center"]), _p("Référence Comparable", st["th"]), _p("Attributaire", st["th"]), _p("Montant TTC", st["th_right"])]]
            for a in sim_aws:
                aw_rows.append([
                    _p(f"{int(a.get('similarity_pct') or 0)}%", st["td_center"]),
                    _p(str(a.get("title") or "")[:90], st["small"]),
                    _p(str(a.get("winner_name") or "N/C")[:38], st["small_bold"]),
                    _p(_fmt_mad(a.get("amount_ttc"), "N/C"), st["td_right"]),
                ])
            atbl = Table(aw_rows, colWidths=[12 * mm, total_w - 78 * mm, 42 * mm, 24 * mm], repeatRows=1)
            atbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.45, BORDER_SUBTLE), ("BACKGROUND", (0, 0), (-1, 0), FILL_HEADER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5)]))
            story.append(atbl)
        story.append(Spacer(1, 4 * mm))

    # Section § III: Core Bordereau / Lots Table
    scope_num = "APERÇU" if is_exec else "§ III."
    if is_ao and (ao_det.get("lots") or []):
        lots = list(ao_det.get("lots") or [])
        story.append(_section_heading(scope_num, f"Décomposition en Lots ({len(lots)} lot(s))", accent, st))
        ltbl, omitted = _build_ao_lots_table(lots, total_w, st, is_rfq=False, limit=(6 if is_exec else None))
        story.append(ltbl)
        if omitted > 0:
            story.append(Spacer(1, 1.5 * mm))
            story.append(_p(f"+ {omitted} autre(s) lot(s) détaillé(s) dans le Dossier Complet.", st["small"]))
    else:
        items = list(tender.get("line_items") or [])
        story.append(_section_heading(scope_num, f"Bordereau des Prix - Détail Estimatif ({len(items)} poste(s))", accent, st))
        if items:
            btbl, omitted = _build_bordereau_table(
                items,
                total_w,
                st,
                is_rfq=False,
                limit=(6 if is_exec else None),
                max_specs_per_item=(2 if is_exec else None),
            )
            story.append(btbl)
            if omitted > 0:
                story.append(Spacer(1, 1.5 * mm))
                story.append(_p(f"+ {omitted} autre(s) article(s) dans le Dossier Complet.", st["small"]))
        else:
            story.append(_p("Aucun poste structuré extrait ; se référer au CPS/DCE officiel.", st["small"]))

    # Section § IV (Full mode only): Expert Study & Attachment Inventory
    files_list = list(attachment_files or [])
    if not is_exec and (files_list or ag_study):
        story.append(Spacer(1, 4 * mm))
        story.append(_section_heading("§ IV.", "Étude Experte & Inventaire des Pièces Jointes (CPS / DCE)", accent, st))
        if ag_study:
            ag_lines: List[str] = []
            if ag_study.get("bid_strategy"):
                ag_lines.append(f'<b>Stratégie Studio Expert ({escape(_clean_text(ag_study.get("priority_tier") or "P2"))}):</b> {escape(_clean_text(ag_study["bid_strategy"]))}')
            for wr in (ag_study.get("why_reasons") or [])[:5]:
                ag_lines.append(f'- {escape(_clean_text(wr))}')
            if ag_lines:
                story.append(Paragraph("<br/>".join(ag_lines), st["body"]))
                story.append(Spacer(1, 2.5 * mm))

        if files_list:
            f_rows = [[_p("Pièce / Fichier", st["th"]), _p("Type", st["th_center"]), _p("Taille", st["th_right"])]]
            for f in files_list[:20]:
                f_type = "CPS" if f.get("is_cps") else ("RC" if "rc" in str(f.get("filename") or "").lower() else "Pièce")
                f_rows.append([
                    _p(f.get("filename") or f.get("raw_path") or "-", st["small_bold"]),
                    _p(f_type, st["td_center"]),
                    _p(_clean_text(f.get("size_formatted") or "-"), st["td_right"]),
                ])
            ftbl = Table(f_rows, colWidths=[total_w - 46 * mm, 22 * mm, 24 * mm], repeatRows=1)
            ftbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.45, BORDER_SUBTLE), ("BACKGROUND", (0, 0), (-1, 0), FILL_HEADER), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
            story.append(ftbl)

    doc.build(
        story,
        canvasmaker=lambda *a, **kw: _ProcurementPdfCanvas(*a, doc_meta=doc_meta, **kw),
    )
    return buf.getvalue()
