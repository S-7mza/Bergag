"""Moroccan Public Procurement Document Generators (DOCX, XLSX, and ZIP Bid Pack)."""

import io
import math
import re
import zipfile
from datetime import datetime
from html import escape
from typing import Any, Dict, List, Optional, Tuple

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph as RlParagraph
from reportlab.platypus import SimpleDocTemplate, Spacer
from reportlab.platypus import Table as RlTable
from reportlab.platypus import TableStyle

from src.engine import pdf_dossier as _pdf_helpers
from src.engine.bid_prep import (
    compute_readiness,
    detect_dce_models_in_zip,
    detect_rc_language_requirement,
    get_consultation_mode,
    normalize_financials,
    resolve_authoritative_bpde_items,
    resolve_cached_dce_zip,
    validate_document_fields,
)
from src.engine.money import (
    amount_to_french_words,
    format_mad,
    validate_bid_pack_consistency,
)

# Configurable max file size per portal attachment (exact TGR cap UNVERIFIED against live specs; default 15 MB)
PORTAL_MAX_FILE_MB = 15

_NUM_RE = re.compile(r"^[\s\+\-]*[\d\s\u00a0\u202f\.,]+(%|\s*(DH|MAD|EUR|USD|€|\$))?\s*$", re.IGNORECASE)


def _classify_column_role(header: str, values: List[str]) -> str:
    """Semantically classify a table column into: 'id_compact' | 'unit_qty' | 'amount' | 'text_flex'."""
    h = (header or "").strip().lower()
    non_empty = [v.strip() for v in values if v and v.strip() and v.strip() != "—"]
    max_val_len = max((max((len(p) for p in v.splitlines()), default=0) for v in non_empty), default=0)

    if h in ("n°", "no", "n", "id", "#", "ligne", "n° prix", "code") or (
        h in ("réf", "ref", "réf.") and max_val_len <= 8
    ):
        return "id_compact"
    if (
        any(
            k in h
            for k in (
                "unité", "unite", "qté", "qte", "quantité", "quantite",
                "tva", "devise", "retenu", "marge",
                "semaine", "durée", "duree", "date", "pdf joint", "joint ?",
            )
        )
        or h in ("u", "base")
    ):
        return "unit_qty"
    if any(k in h for k in ("p.u", "pu ", "prix", "total", "montant", "coût", "cout", " ht", " ttc", "(dh)", "(mad)")):
        return "amount"
    if non_empty:
        num_ratio = sum(1 for v in non_empty if _NUM_RE.match(v)) / len(non_empty)
        if num_ratio >= 0.7:
            return "amount" if max_val_len >= 6 else "unit_qty"
    return "text_flex"


def _compute_smart_column_widths(
    rows: List[List[str]],
    total_width: float,
    *,
    char_width: float = 4.6,
    cell_padding: float = 8.0,
) -> Tuple[List[float], List[str]]:
    """Compute content-aware column widths (in pt/cm/chars) and semantic roles.

    - Compact ID columns (e.g. 'N°' with '1', '2') take only the tight space needed.
    - Unit/Qty/TVA columns fit their widest token without wasting space.
    - Monetary/Amount columns fit the widest formatted number + buffer so amounts never wrap or show '###'.
    - Designation / Text columns absorb all remaining horizontal width proportionally.
    """
    if not rows:
        return [total_width], ["text_flex"]
    ncols = max((len(r) for r in rows), default=1)
    if ncols <= 1:
        return [total_width], ["text_flex"]

    headers = [str(rows[0][ci] if ci < len(rows[0]) else "") for ci in range(ncols)]
    data_rows = rows[1:] if len(rows) > 1 else []

    roles: List[str] = []
    fixed_widths: List[Optional[float]] = [None] * ncols
    flex_weights: Dict[int, float] = {}

    for ci in range(ncols):
        vals = [str(r[ci] if ci < len(r) else "") for r in data_rows]
        role = _classify_column_role(headers[ci], vals)
        roles.append(role)

        hdr_len = max((len(p.strip()) for p in headers[ci].splitlines()), default=1)
        val_max = max((max((len(p.strip()) for p in v.splitlines()), default=0) for v in vals), default=0)
        val_non_empty = [v.strip() for v in vals if v.strip() and v.strip() != "—"]

        if role == "id_compact":
            # 1-char / short numeric IDs get ultra-tight width (e.g. N° + '1' -> ~4 chars)
            eff_chars = max(3.2, min(10.0, max(hdr_len, val_max) + 1.5))
            fixed_widths[ci] = eff_chars * char_width + cell_padding
        elif role == "unit_qty":
            # Header can wrap slightly on 2 lines if long (e.g. 'Quantité'), values stay crisp
            eff_hdr = min(hdr_len, 10)
            eff_chars = max(4.5, min(13.0, max(eff_hdr, val_max) + 1.8))
            fixed_widths[ci] = eff_chars * char_width + cell_padding
        elif role == "amount":
            # Monetary values must never wrap: reserve exact width for widest formatted amount
            eff_hdr = min(hdr_len, 13)
            eff_chars = max(9.5, min(18.0, max(eff_hdr, val_max) + 2.2))
            fixed_widths[ci] = eff_chars * char_width + cell_padding
        else:
            # Flexible prose column (Désignation, Spécifications, Fournisseur...)
            # If column is effectively empty ('—'), keep it compact so Désignation gets the room!
            if not val_non_empty:
                fixed_widths[ci] = max(6.0, min(12.0, hdr_len + 1.5)) * char_width + cell_padding
            else:
                flex_weights[ci] = max(12.0, min(80.0, float(max(hdr_len, val_max)) ** 0.72))

    used_fixed = sum(w for w in fixed_widths if w is not None)
    remaining = total_width - used_fixed

    # If fixed columns exceed 72% of total_width while flex columns exist, compress fixed gently
    if flex_weights and remaining < total_width * 0.28:
        target_fixed = total_width * 0.68
        scale_f = target_fixed / max(used_fixed, 1.0)
        for ci in range(ncols):
            if fixed_widths[ci] is not None:
                fixed_widths[ci] = fixed_widths[ci] * scale_f
        used_fixed = sum(w for w in fixed_widths if w is not None)
        remaining = max(total_width - used_fixed, total_width * 0.28)

    widths = [0.0] * ncols
    if flex_weights:
        tot_fw = sum(flex_weights.values()) or 1.0
        for ci in range(ncols):
            if fixed_widths[ci] is not None:
                widths[ci] = float(fixed_widths[ci])
            else:
                widths[ci] = remaining * (flex_weights[ci] / tot_fw)
    else:
        scale_all = total_width / max(used_fixed, 1.0)
        widths = [float(w or 0.0) * scale_all for w in fixed_widths]

    # Normalize exact sum to total_width
    s_tot = sum(widths) or 1.0
    widths = [w * (total_width / s_tot) for w in widths]
    return widths, roles


def _autosize_xlsx_sheet(
    ws: Any,
    *,
    header_row: int,
    last_row: int,
    ncols: int,
    last_data_row: Optional[int] = None,
    formula_width_hints: Optional[Dict[int, int]] = None,
) -> None:
    """Applies content-aware Excel column widths, alignment, wrapping, and auto row heights."""
    hints = formula_width_hints or {}
    measure_end = last_data_row if last_data_row is not None else last_row
    rows_txt: List[List[str]] = []
    for r_idx in range(header_row, measure_end + 1):
        row_vals: List[str] = []
        for ci in range(1, ncols + 1):
            v = ws.cell(row=r_idx, column=ci).value
            if v is None:
                row_vals.append("")
            elif isinstance(v, str) and v.startswith("="):
                row_vals.append("0" * hints.get(ci, 13))
            elif isinstance(v, float):
                row_vals.append(f"{v:,.2f}")
            else:
                row_vals.append(str(v))
        rows_txt.append(row_vals)

    # Excel has no fixed A4 width ceiling: size each column to its true semantic content
    headers = rows_txt[0] if rows_txt else [""] * ncols
    data_only = rows_txt[1:] if len(rows_txt) > 1 else []
    roles: List[str] = []
    final_widths: List[float] = []
    for ci in range(ncols):
        vals = [r[ci] if ci < len(r) else "" for r in data_only]
        role = _classify_column_role(headers[ci], vals)
        roles.append(role)
        hdr_len = max((len(p.strip()) for p in headers[ci].splitlines()), default=1)
        val_non_empty = [v.strip() for v in vals if v.strip() and v.strip() != "—"]
        val_max = max((max((len(p.strip()) for p in v.splitlines()), default=0) for v in val_non_empty), default=0)

        if role == "id_compact":
            fw = max(5.0, min(9.0, max(hdr_len, val_max) + 2.5))
        elif role == "unit_qty":
            fw = max(7.0, min(16.0, max(min(hdr_len, 13), val_max) + 2.5))
        elif role == "amount":
            fw = max(14.0, min(22.0, max(min(hdr_len, 15), val_max) + 3.0))
        else:
            if not val_non_empty:
                fw = max(12.0, min(18.0, hdr_len + 2.0))
            else:
                fw = max(14.0, min(56.0, max(hdr_len + 2.5, min(val_max + 3.0, 52.0))))
        fw = round(float(fw), 1)
        ws.column_dimensions[get_column_letter(ci + 1)].width = fw
        final_widths.append(fw)

    # Wrap text & align data cells + auto-fit row height so multi-line designations are never clipped
    ws.row_dimensions[header_row].height = 26
    for r_idx in range(header_row + 1, last_row + 1):
        max_lines = 1
        for ci in range(1, ncols + 1):
            cell = ws.cell(row=r_idx, column=ci)
            role = roles[ci - 1]
            horiz = "center" if role in ("id_compact", "unit_qty") else ("right" if role == "amount" else "left")
            cell.alignment = Alignment(horizontal=horiz, vertical="top" if role == "text_flex" else "center", wrap_text=(role == "text_flex"))
            if role == "text_flex" and cell.value:
                txt = str(cell.value)
                col_chars = max(12.0, final_widths[ci - 1] - 2.0)
                est_lines = sum(max(1, math.ceil(len(line) / col_chars)) for line in txt.splitlines())
                if est_lines > max_lines:
                    max_lines = est_lines
        if max_lines > 1:
            ws.row_dimensions[r_idx].height = min(140, max_lines * 15 + 6)


def _apply_docx_smart_table_layout(tbl: Any, avail_width_cm: float = 16.5) -> None:
    """Applies content-aware fixed column widths, header shading, and semantic alignment to a python-docx table."""
    raw_rows = [[(c.text or "") for c in row.cells] for row in tbl.rows]
    if not raw_rows:
        return
    ncols = max((len(r) for r in raw_rows), default=1)
    # 1 char at 8.5pt ≈ 0.165 cm; cell horizontal padding ≈ 0.28 cm
    widths_cm, roles = _compute_smart_column_widths(raw_rows, avail_width_cm, char_width=0.165, cell_padding=0.28)

    tbl.autofit = False
    tblPr = tbl._tbl.tblPr
    tblLayout = OxmlElement("w:tblLayout")
    tblLayout.set(qn("w:type"), "fixed")
    tblPr.append(tblLayout)

    tblW = OxmlElement("w:tblW")
    tblW.set(qn("w:w"), str(int(round(avail_width_cm * 567))))  # 1 cm ≈ 567 twips
    tblW.set(qn("w:type"), "dxa")
    tblPr.append(tblW)

    # Set explicit <w:tblGrid>
    old_grid = tbl._tbl.find(qn("w:tblGrid"))
    if old_grid is not None:
        tbl._tbl.remove(old_grid)
    new_grid = OxmlElement("w:tblGrid")
    for w_cm in widths_cm:
        gc = OxmlElement("w:gridCol")
        gc.set(qn("w:w"), str(int(round(w_cm * 567))))
        new_grid.append(gc)
    tbl._tbl.insert(1, new_grid)

    for r_idx, row in enumerate(tbl.rows):
        for ci, cell in enumerate(row.cells):
            if ci >= ncols:
                continue
            w_cm = widths_cm[ci]
            cell.width = Cm(w_cm)
            tcPr = cell._tc.get_or_add_tcPr()
            for existing_w in tcPr.findall(qn("w:tcW")):
                tcPr.remove(existing_w)
            tcW = OxmlElement("w:tcW")
            tcW.set(qn("w:w"), str(int(round(w_cm * 567))))
            tcW.set(qn("w:type"), "dxa")
            tcPr.append(tcW)

            role = roles[ci]
            if r_idx == 0:
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:color"), "auto")
                shd.set(qn("w:fill"), "0F4C81")
                tcPr.append(shd)
                for p in cell.paragraphs:
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER if role != "text_flex" else WD_ALIGN_PARAGRAPH.LEFT
                    for run in p.runs:
                        run.bold = True
                        run.font.size = Pt(8.5)
                        run.font.color.rgb = RGBColor(255, 255, 255)
            else:
                align = (
                    WD_ALIGN_PARAGRAPH.CENTER
                    if role in ("id_compact", "unit_qty")
                    else (WD_ALIGN_PARAGRAPH.RIGHT if role == "amount" else WD_ALIGN_PARAGRAPH.LEFT)
                )
                for p in cell.paragraphs:
                    p.alignment = align
                    for run in p.runs:
                        run.font.size = Pt(8.5)


def validate_portal_file_size(
    content: bytes,
    filename: str,
    max_mb: int = PORTAL_MAX_FILE_MB,
) -> None:
    """Blocks portal exports exceeding the configured max per-file size in megabytes."""
    limit_bytes = max_mb * 1024 * 1024
    if len(content) > limit_bytes:
        actual_mb = len(content) / (1024 * 1024)
        raise ValueError(
            f"Fichier trop volumineux pour dépôt portail ({filename} : {actual_mb:.1f} Mo > {max_mb} Mo)."
        )


def _assert_final_allowed(
    doc_type: str,
    company: Dict[str, Any],
    prep: Optional[Dict[str, Any]],
    final: bool,
) -> None:
    if not final:
        return
    check = validate_document_fields(doc_type, company, prep)
    if not check["ok"]:
        raise ValueError(
            f"Export final bloqué pour {doc_type} — champs requis manquants : {', '.join(check['blocking'])}"
        )


def _get_dce_models(tender: Any, prep: Optional[Dict[str, Any]]) -> Dict[str, str]:
    meta_models = dict(((prep or {}).get("analysis_meta") or {}).get("dce_models") or {})
    if meta_models:
        return meta_models
    pid = getattr(tender, "portal_id", None)
    if pid:
        zpath = resolve_cached_dce_zip(int(pid))
        if zpath:
            return detect_dce_models_in_zip(zpath)
    return {}


def _filter_items_for_lot(items: List[Dict[str, Any]], lot_num: Optional[int]) -> List[Dict[str, Any]]:
    if lot_num is None:
        return items
    matched = [it for it in items if it.get("lot_num") == lot_num]
    return matched if matched else items


def _add_buyer_model_notice(doc: Document, dce_models: Dict[str, str], key: str) -> None:
    model_name = dce_models.get(key)
    if not model_name:
        return
    p = doc.add_paragraph()
    r = p.add_run(
        f"⚠ PRIORITÉ MODÈLE ACHETEUR (P1) : Un modèle officiel a été détecté dans le DCE ({model_name}). "
        "Utiliser et renseigner ce modèle officiel en priorité pour le dépôt portail."
    )
    r.bold = True
    r.font.size = Pt(9)
    r.font.color.rgb = RGBColor(146, 64, 14)


def _apply_docx_draft_watermark(doc: Document, final: bool) -> None:
    if final:
        return
    try:
        hdr = doc.sections[0].header
        hp = hdr.paragraphs[0] if hdr.paragraphs else hdr.add_paragraph()
        hp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        hr = hp.add_run("BROUILLON — DOCUMENT DE TRAVAIL NON FINALISÉ")
        hr.bold = True
        hr.font.size = Pt(9)
        hr.font.color.rgb = RGBColor(180, 35, 24)
    except Exception:
        pass
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("⚠ BROUILLON — À VALIDER AVANT DÉPÔT PORTAIL")
    r.bold = True
    r.font.size = Pt(10)
    r.font.color.rgb = RGBColor(180, 35, 24)


def _safe_str(val: Any, fallback: str = "[À COMPLÉTER]") -> str:
    s = str(val or "").strip()
    return s if s else fallback


def _buyer_name(tender: Any) -> str:
    buyer = getattr(tender, "buyer", None)
    if buyer:
        return getattr(buyer, "official_name", None) or getattr(buyer, "name_raw", None) or "Organisme Public"
    return "Organisme Public"


def _add_company_header(doc: Document, company: Dict[str, Any], subtitle: str) -> None:
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    r1 = p.add_run(f"{_safe_str(company.get('raison_social'), 'VOTRE SOCIÉTÉ')}\n")
    r1.bold = True
    r1.font.size = Pt(14)
    r1.font.color.rgb = RGBColor(15, 76, 129)

    details = (
        f"Siège : {_safe_str(company.get('adresse'), '—')} {_safe_str(company.get('cp'), '')} {_safe_str(company.get('ville'), 'Maroc')}\n"
        f"ICE : {_safe_str(company.get('ice'))} | RC : {_safe_str(company.get('rc'))} ({_safe_str(company.get('rc_ville'), '—')}) | "
        f"CNSS : {_safe_str(company.get('cnss'))} | Patente : {_safe_str(company.get('patente'))} | IF : {_safe_str(company.get('identifiant_fiscal'))}\n"
        f"Tél : {_safe_str(company.get('tel'), '—')} | E-mail : {_safe_str(company.get('email'), '—')}"
    )
    r2 = p.add_run(details)
    r2.font.size = Pt(8.5)
    r2.font.color.rgb = RGBColor(90, 100, 115)

    h = doc.add_heading(subtitle, level=1)
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER


def _tender_summary_block(doc: Document, tender: Any) -> None:
    src = (getattr(tender, "source_type", "bdc") or "bdc").upper()
    ref = _safe_str(getattr(tender, "reference", None), f"#{getattr(tender, 'portal_id', '')}")
    deadline = getattr(tender, "deadline_at", None)
    dl_str = deadline.strftime("%d/%m/%Y à %H:%M") if deadline else "À vérifier sur marchespublics.gov.ma"

    tbl = doc.add_table(rows=4, cols=2)
    tbl.style = "Table Grid"
    rows = [
        ("Acheteur Public / Maître d'Ouvrage", _buyer_name(tender)),
        (f"Consultation ({src})", f"{ref} (ID Portail : #{getattr(tender, 'portal_id', '')})"),
        ("Objet", _safe_str(getattr(tender, "title", None), "—")),
        ("Date limite / Lieu d'exécution", f"{dl_str} — {_safe_str(getattr(tender, 'execution_location', None), 'Maroc')}"),
    ]
    for idx, (k, v) in enumerate(rows):
        tbl.rows[idx].cells[0].text = k
        tbl.rows[idx].cells[1].text = v


def _scrub_docx_metadata(doc: Document) -> None:
    """Clears tool/local author metadata and doc comments from generated DOCX."""
    props = doc.core_properties
    props.author = ""
    props.last_modified_by = ""
    props.comments = ""
    props.keywords = ""
    props.category = ""
    props.subject = ""


def _scrub_xlsx_metadata(wb: Workbook) -> None:
    """Clears creator/author metadata, defined names, and cell comments from XLSX."""
    props = wb.properties
    props.creator = ""
    props.lastModifiedBy = ""
    props.description = ""
    props.keywords = ""
    props.category = ""
    props.subject = ""
    wb.defined_names.clear()
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.comment is not None:
                    cell.comment = None


def generate_devis_xlsx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    lot_num: Optional[int] = None,
) -> bytes:
    """Generates a portal-safe Excel (.xlsx) Devis / BPDE (no buy prices, margins, or supplier info)."""
    _assert_final_allowed("devis_xlsx", company, prep, final)
    wb = Workbook()
    ws = wb.active
    ws.title = f"Devis Lot {lot_num}" if lot_num is not None else "Devis Bordereau"

    header_fill = PatternFill("solid", fgColor="0F4C81")
    sub_fill = PatternFill("solid", fgColor="E2E8F0")
    total_fill = PatternFill("solid", fgColor="DCFCE7")
    white_bold = Font(bold=True, color="FFFFFF", size=10)
    bold = Font(bold=True, size=10)

    lot_suffix = f" — LOT {lot_num}" if lot_num is not None else ""
    ws["A1"] = f"ROYAUME DU MAROC — DEVIS / BORDEREAU DES PRIX CHIFFRÉ{lot_suffix}"
    ws["A1"].font = Font(bold=True, size=13, color="0F4C81")
    ws["A2"] = f"Soumissionnaire : {_safe_str(company.get('raison_social'))} | ICE : {_safe_str(company.get('ice'))} | RC : {_safe_str(company.get('rc'))}"
    ws["A3"] = f"Acheteur Public : {_buyer_name(tender)}"
    ws["A4"] = f"Consultation : {_safe_str(getattr(tender, 'reference', None))} (#{getattr(tender, 'portal_id', '')}) — {_safe_str(getattr(tender, 'title', None))}"
    if not final:
        ws["A5"] = "BROUILLON — DOCUMENT NON FINALISÉ (NE PAS SOUMETTRE EN L'ÉTAT)"
        ws["A5"].font = Font(bold=True, size=10, color="B42318")

    headers = [
        "N°", "Désignation des Prestations", "Spécifications Techniques", "Unité",
        "Quantité", "Prix Unit. Vente HT (DH)", "TVA %", "Total HT (DH)", "Total TTC (DH)"
    ]
    start_row = 6
    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=start_row, column=col_idx, value=h)
        cell.fill = header_fill
        cell.font = white_bold
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    items = _filter_items_for_lot(resolve_authoritative_bpde_items(prep), lot_num)
    fin = normalize_financials(items, analysis_meta=prep.get("analysis_meta"))
    computed = fin.get("computed_lines") or []
    row_idx = start_row + 1
    first_data_row = row_idx

    for idx, it in enumerate(items, start=1):
        comp = computed[idx - 1] if idx - 1 < len(computed) else {}
        qty = float(comp.get("quantity") if comp else (it.get("quantity") or 1))
        sell_ht = float(comp.get("unit_sell_ht") if comp else (it.get("sell_price_ht") or 0))
        tva = float(comp.get("tva_rate") if comp else (it.get("tva_rate") if it.get("tva_rate") is not None else 20.0)) / 100.0
        designation_str = str(it.get("designation") or f"Article {idx}").strip()
        raw_spec = str(it.get("client_spec") or it.get("specs") or "").strip()
        norm_des = " ".join(designation_str.lower().split())
        norm_spec = " ".join(raw_spec.lower().split())
        client_spec = "Conforme CPS" if (not raw_spec or norm_spec == norm_des) else raw_spec

        ws.cell(row=row_idx, column=1, value=it.get("item_order") or idx)
        ws.cell(row=row_idx, column=2, value=designation_str)
        ws.cell(row=row_idx, column=3, value=client_spec)
        ws.cell(row=row_idx, column=4, value=it.get("unit") or "U")
        ws.cell(row=row_idx, column=5, value=qty)
        ws.cell(row=row_idx, column=6, value=sell_ht).number_format = "#,##0.00"
        ws.cell(row=row_idx, column=7, value=tva).number_format = "0%"
        ws.cell(row=row_idx, column=8, value=f"=ROUND(E{row_idx}*F{row_idx},2)").number_format = "#,##0.00"
        ws.cell(row=row_idx, column=9, value=f"=ROUND(H{row_idx}*(1+G{row_idx}),2)").number_format = "#,##0.00"
        row_idx += 1

    last_data_row = max(first_data_row, row_idx - 1)
    ht_row = row_idx + 1
    tva_row = row_idx + 2
    ttc_row = row_idx + 3
    ws.cell(row=ht_row, column=7, value="TOTAL HT (DH)").font = bold
    ws.cell(row=ht_row, column=8, value=f"=SUM(H{first_data_row}:H{last_data_row})").number_format = "#,##0.00"
    ws.cell(row=ht_row, column=8).fill = sub_fill
    ws.cell(row=ht_row, column=8).font = bold

    ws.cell(row=tva_row, column=7, value="TOTAL TVA (DH)").font = bold
    ws.cell(row=tva_row, column=8, value=f"=ROUND(SUMPRODUCT(H{first_data_row}:H{last_data_row},G{first_data_row}:G{last_data_row}),2)").number_format = "#,##0.00"
    ws.cell(row=tva_row, column=8).font = bold

    ws.cell(row=ttc_row, column=7, value="TOTAL TTC (DH)").font = bold
    ws.cell(row=ttc_row, column=9, value=f"=H{ht_row}+H{tva_row}").number_format = "#,##0.00"
    ws.cell(row=ttc_row, column=9).fill = total_fill
    ws.cell(row=ttc_row, column=9).font = bold

    _autosize_xlsx_sheet(
        ws,
        header_row=start_row,
        last_data_row=last_data_row,
        last_row=ttc_row,
        ncols=9,
        formula_width_hints={8: 14, 9: 14},
    )

    _scrub_xlsx_metadata(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_internal_pricing_xlsx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    price_evidence: Optional[List[Dict[str, Any]]] = None,
) -> bytes:
    """Generates the INTERNAL profitability spreadsheet (02_INTERNE) with buy prices, suppliers, and margins."""
    _assert_final_allowed("internal_xlsx", company, prep, final)
    wb = Workbook()
    ws = wb.active
    ws.title = "Calcul Interne"

    header_fill = PatternFill("solid", fgColor="7C2D12")
    sub_fill = PatternFill("solid", fgColor="E2E8F0")
    total_fill = PatternFill("solid", fgColor="FEF3C7")
    white_bold = Font(bold=True, color="FFFFFF", size=10)
    bold = Font(bold=True, size=10)

    ws["A1"] = "DOCUMENT INTERNE CONFIDENTIEL — NE PAS SOUMETTRE AU PORTAIL"
    ws["A1"].font = Font(bold=True, size=13, color="991B1B")
    ws["A2"] = f"Entreprise : {_safe_str(company.get('raison_social'))} | Consultation : {_safe_str(getattr(tender, 'reference', None))} (#{getattr(tender, 'portal_id', '')})"

    headers = [
        "N°", "Désignation", "Fournisseur (Interne)", "Unité", "Quantité",
        "Prix Achat Unit. HT (Interne)", "Marge % (Interne)", "P.U Vente HT (DH)",
        "TVA %", "Coût Achat HT (Interne)", "Total Vente HT (DH)", "Total TTC (DH)"
    ]
    start_row = 4
    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=start_row, column=col_idx, value=h)
        cell.fill = header_fill
        cell.font = white_bold
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    items = resolve_authoritative_bpde_items(prep)
    fin = normalize_financials(items, analysis_meta=prep.get("analysis_meta"))
    computed = fin.get("computed_lines") or []
    row_idx = start_row + 1
    first_data_row = row_idx

    for idx, it in enumerate(items, start=1):
        comp = computed[idx - 1] if idx - 1 < len(computed) else {}
        qty = float(comp.get("quantity") if comp else (it.get("quantity") or 1))
        buy = float(it.get("buy_price_ht") or 0)
        margin_pct = float(it.get("margin_pct") if it.get("margin_pct") is not None else 25.0) / 100.0
        sell_ht = float(comp.get("unit_sell_ht") if comp else (it.get("sell_price_ht") or 0))
        tva = float(comp.get("tva_rate") if comp else (it.get("tva_rate") if it.get("tva_rate") is not None else 20.0)) / 100.0

        ws.cell(row=row_idx, column=1, value=it.get("item_order") or idx)
        ws.cell(row=row_idx, column=2, value=it.get("designation") or f"Article {idx}")
        ws.cell(row=row_idx, column=3, value=it.get("supplier_name") or "—")
        ws.cell(row=row_idx, column=4, value=it.get("unit") or "U")
        ws.cell(row=row_idx, column=5, value=qty)
        ws.cell(row=row_idx, column=6, value=buy).number_format = "#,##0.00"
        ws.cell(row=row_idx, column=7, value=margin_pct).number_format = "0.0%"
        ws.cell(row=row_idx, column=8, value=sell_ht).number_format = "#,##0.00"
        ws.cell(row=row_idx, column=9, value=tva).number_format = "0%"
        ws.cell(row=row_idx, column=10, value=f"=ROUND(E{row_idx}*F{row_idx},2)").number_format = "#,##0.00"
        ws.cell(row=row_idx, column=11, value=f"=ROUND(E{row_idx}*H{row_idx},2)").number_format = "#,##0.00"
        ws.cell(row=row_idx, column=12, value=f"=ROUND(K{row_idx}*(1+I{row_idx}),2)").number_format = "#,##0.00"
        row_idx += 1

    last_data_row = max(first_data_row, row_idx - 1)
    cost_row = row_idx + 1
    log_row = row_idx + 2
    margin_row = row_idx + 3
    ws.cell(row=cost_row, column=9, value="COÛT ACHAT HT").font = bold
    ws.cell(row=cost_row, column=10, value=f"=SUM(J{first_data_row}:J{last_data_row})").number_format = "#,##0.00"
    ws.cell(row=cost_row, column=10).fill = sub_fill

    ws.cell(row=log_row, column=9, value="LOGISTIQUE HT").font = bold
    ws.cell(row=log_row, column=10, value=fin.get("logistics_cost_mad", 0.0)).number_format = "#,##0.00"

    ws.cell(row=margin_row, column=9, value="MARGE NETTE HT").font = bold
    ws.cell(row=margin_row, column=11, value=f"=SUM(K{first_data_row}:K{last_data_row})-J{cost_row}-J{log_row}").number_format = "#,##0.00"
    ws.cell(row=margin_row, column=11).fill = total_fill
    ws.cell(row=margin_row, column=11).font = bold

    _autosize_xlsx_sheet(
        ws,
        header_row=start_row,
        last_row=row_idx - 1,
        ncols=12,
        formula_width_hints={10: 15, 11: 15, 12: 15},
    )

    ev_rows = list(price_evidence or [])
    if ev_rows:
        ws_ev = wb.create_sheet(title="Sources Prix")
        ev_headers = [
            "Ligne", "Référence", "Fournisseur", "Correspondance",
            "Prix brut", "Devise", "Base", "Prix HT (MAD)",
            "Disponibilité", "Statut", "Retenu", "URL Source", "Vérifié le",
        ]
        ws_ev["A1"] = "PREUVES DE PRIX FOURNISSEURS — INTERNE UNIQUEMENT"
        ws_ev["A1"].font = Font(bold=True, size=12, color="065F46")
        for col_idx, h in enumerate(ev_headers, start=1):
            c = ws_ev.cell(row=3, column=col_idx, value=h)
            c.fill = PatternFill("solid", fgColor="065F46")
            c.font = white_bold
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for r_off, ev in enumerate(ev_rows, start=4):
            ws_ev.cell(row=r_off, column=1, value=ev.get("line_order") if ev.get("line_order") is not None else "—")
            ws_ev.cell(row=r_off, column=2, value=str(ev.get("query_ref") or "—")[:120])
            ws_ev.cell(row=r_off, column=3, value=str(ev.get("supplier_name") or "—")[:120])
            ws_ev.cell(row=r_off, column=4, value=str(ev.get("match_type") or "unknown"))
            pr_cell = ws_ev.cell(row=r_off, column=5, value=ev.get("price_raw"))
            if isinstance(ev.get("price_raw"), (int, float)):
                pr_cell.number_format = "#,##0.00"
            ws_ev.cell(row=r_off, column=6, value=str(ev.get("currency") or "MAD"))
            ws_ev.cell(row=r_off, column=7, value=str(ev.get("tax_basis") or "UNKNOWN"))
            ht_cell = ws_ev.cell(row=r_off, column=8, value=ev.get("price_ht_normalized"))
            if isinstance(ev.get("price_ht_normalized"), (int, float)):
                ht_cell.number_format = "#,##0.00"
            ws_ev.cell(row=r_off, column=9, value=str(ev.get("availability") or "unknown"))
            ws_ev.cell(row=r_off, column=10, value=str(ev.get("verification_status") or "SNIPPET_ONLY"))
            ws_ev.cell(row=r_off, column=11, value="OUI" if ev.get("is_selected") else "")
            ws_ev.cell(row=r_off, column=12, value=str(ev.get("source_url") or ""))
            ws_ev.cell(row=r_off, column=13, value=str(ev.get("checked_at") or "")[:19])
        _autosize_xlsx_sheet(
            ws_ev,
            header_row=3,
            last_row=3 + len(ev_rows),
            ncols=13,
        )

    _scrub_xlsx_metadata(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_devis_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    lot_num: Optional[int] = None,
) -> bytes:
    """Generates an official printable Word (.docx) Devis / Bordereau des Prix - Détail Estimatif."""
    _assert_final_allowed("devis_docx", company, prep, final)
    cm = get_consultation_mode(tender, prep)
    dce_models = _get_dce_models(tender, prep)
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    lot_suffix = f" — LOT {lot_num}" if lot_num is not None else ""
    subtitle = (
        f"DEVIS CONTRADICTOIRE (BON DE COMMANDE — ARTICLE 91){lot_suffix}"
        if cm["mode"] == "bdc"
        else f"DEVIS / BORDEREAU DES PRIX - DÉTAIL ESTIMATIF{lot_suffix}"
    )
    _add_company_header(doc, company, subtitle)
    if cm["mode"] == "ao":
        _add_buyer_model_notice(doc, dce_models, "bpde")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    items = _filter_items_for_lot(resolve_authoritative_bpde_items(prep), lot_num)
    fin = normalize_financials(items, analysis_meta=prep.get("analysis_meta"))
    computed = fin.get("computed_lines") or []

    tbl = doc.add_table(rows=1, cols=7)
    tbl.style = "Table Grid"
    hdr = tbl.rows[0].cells
    for i, h in enumerate(["N°", "Désignation", "Unité", "Qté", "P.U HT (DH)", "TVA", "Total HT (DH)"]):
        hdr[i].text = h

    for idx, it in enumerate(items, start=1):
        comp = computed[idx - 1] if idx - 1 < len(computed) else {}
        qty = float(comp.get("quantity") if comp else (it.get("quantity") or 1))
        sell_ht = float(comp.get("unit_sell_ht") if comp else (it.get("sell_price_ht") or 0))
        tva = float(comp.get("tva_rate") if comp else (it.get("tva_rate") if it.get("tva_rate") is not None else 20.0))
        line_ht = float(comp.get("line_sell_ht") if comp else round(qty * sell_ht, 2))
        row = tbl.add_row().cells
        row[0].text = str(it.get("item_order") or idx)
        des_txt = str(it.get("designation") or "").strip()
        spec_txt = str(it.get("specs") or "").strip()
        norm_des = " ".join(des_txt.lower().split())
        norm_spec = " ".join(spec_txt.lower().split())
        if spec_txt and norm_spec != norm_des and norm_spec not in norm_des:
            row[1].text = f"{des_txt}\n{spec_txt}" if des_txt else spec_txt
        else:
            row[1].text = des_txt
        row[2].text = str(it.get("unit") or "U")
        row[3].text = f"{qty:g}"
        row[4].text = format_mad(sell_ht, include_currency=False)
        row[5].text = f"{tva:.0f}%"
        row[6].text = format_mad(line_ht, include_currency=False)

    _apply_docx_smart_table_layout(tbl, avail_width_cm=16.5)

    tva_mad = fin["total_tva_mad"]
    doc.add_paragraph("")
    p_tot = doc.add_paragraph()
    p_tot.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    tva_lines = ""
    if len(fin.get("tva_breakdown") or []) > 1:
        tva_lines = "".join(
            f"TVA {b['rate']:.0f}% (base {format_mad(b['base_ht'])}) : {format_mad(b['tva_mad'])}\n"
            for b in fin["tva_breakdown"]
        )
    p_tot.add_run(
        f"TOTAL HORS TAXES : {format_mad(fin['total_sell_ht'])}\n"
        f"{tva_lines}"
        f"MONTANT TVA TOTAL : {format_mad(tva_mad)}\n"
        f"TOTAL TOUTES TAXES COMPRISES (TTC) : {format_mad(fin['total_sell_ttc'])}\n"
    ).bold = True

    doc.add_paragraph(
        f"Arrêté le présent devis à la somme Toutes Taxes Comprises de : "
        f"{amount_to_french_words(fin['total_sell_ttc'])} ({format_mad(fin['total_sell_ttc'])} TTC)."
    )
    doc.add_paragraph(
        f"Fait à {_safe_str(company.get('ville'), 'Casablanca')}, le {datetime.now().strftime('%d/%m/%Y')}\n"
        f"Cachet et signature de l'entreprise ({_safe_str(company.get('nom'))} {_safe_str(company.get('prenom'))} — {_safe_str(company.get('representant_qualite'), 'Gérant')})"
    )

    _scrub_docx_metadata(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_declaration_honneur_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
) -> bytes:
    """Generates a Decree 2-22-431 (Art. 29 / Arrêté 1689-23 model 9-1) compliant Déclaration sur l'Honneur (.docx)."""
    _assert_final_allowed("declaration_docx", company, prep, final)
    cm = get_consultation_mode(tender, prep)
    dce_models = _get_dce_models(tender, prep)
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "DÉCLARATION SUR L'HONNEUR")
    doc.add_paragraph(
        "(Établie conformément à l'article 29 du décret n° 2-22-431 du 8 mars 2023 relatif aux marchés publics "
        "— Modèle de référence : arrêté n° 1689-23)"
    )
    _add_buyer_model_notice(doc, dce_models, "declaration")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    statut = str(company.get("statut_concurrent") or "standard").strip().lower()
    participation = str(company.get("participation_mode") or "solo").strip().lower()
    forme = f" ({company.get('forme_juridique')})" if company.get("forme_juridique") else ""
    full_name = f"{_safe_str(company.get('prenom'), 'Prénom')} {_safe_str(company.get('nom'), 'NOM')}".strip()
    doc.add_paragraph(
        f"Je soussigné(e) : {full_name}, agissant en qualité de {_safe_str(company.get('representant_qualite'), 'Gérant')}, "
        f"titulaire de la C.I.N n° {_safe_str(company.get('representant_cin'))}, au nom et pour le compte de l'entité "
        f"{_safe_str(company.get('raison_social'))}{forme}, au capital de {_safe_str(company.get('capital_mad'), '[À COMPLÉTER]')}, "
        f"inscrite au Registre de Commerce de {_safe_str(company.get('rc_ville'), 'Casablanca')} sous le n° {_safe_str(company.get('rc'))}, "
        f"affiliée à la C.N.S.S sous le n° {_safe_str(company.get('cnss'))}, Taxe Professionnelle n° {_safe_str(company.get('patente'))}, "
        f"I.F n° {_safe_str(company.get('identifiant_fiscal'))}, ICE n° {_safe_str(company.get('ice'))}, "
        f"faisant élection de domicile à {_safe_str(company.get('adresse'))} ({_safe_str(company.get('ville'), 'Maroc')})."
    )
    if participation == "groupement":
        doc.add_paragraph(
            "Mode de participation : En groupement (Article 150 du décret n° 2-22-431 — joindre la convention de groupement et désignation du mandataire)."
        )
    if statut in ("auto_entrepreneur", "cooperative", "etablissement_public", "pme"):
        doc.add_paragraph(
            f"Statut déclaré (Article 28/29 du décret n° 2-22-431) : {statut.upper()} — pièces justificatives adaptées à vérifier selon le modèle 9-1."
        )

    doc.add_paragraph("Déclare sur l'honneur :", style="Heading 2")
    offer_scope = (
        "dans la présente consultation par Bon de Commande (Article 91)"
        if cm["mode"] == "bdc"
        else "au titre d'un même lot dans la présente consultation"
    )
    clauses = [
        "1. M'engager à couvrir, dans les limites et conditions fixées dans le cahier des charges, par une police d'assurance les risques découlant de mon activité professionnelle ;",
        "2. Remplir les conditions requises par l'article 27 du décret n° 2-22-431 précité ;",
        "3. Être en situation fiscale régulière et avoir souscrit mes déclarations et réglé les sommes exigibles auprès de l'administration fiscale et de la CNSS ;",
        "4. Ne pas être en état de liquidation judiciaire ou de redressement judiciaire (sauf autorisation spéciale de l'autorité judiciaire compétente) ;",
        f"5. Ne pas être représenté par la même personne ou participer dans plus d'une offre {offer_scope} ;",
        "6. Ne pas faire l'objet d'une décision d'exclusion définitive ou temporaire prononcée conformément à l'article 152 du décret n° 2-22-431 ;",
        "7. Ne pas me trouver en situation de conflit d'intérêts et m'engager à ne recourir à aucune pratique frauduleuse ou de corruption dans le cadre de la présente procédure (Article 29) ;",
        "8. Certifier l'exactitude des renseignements contenus dans la présente déclaration sur l'honneur et dans les pièces fournies dans mon dossier.",
    ]
    for c in clauses:
        doc.add_paragraph(c)

    doc.add_paragraph(
        f"\nFait à {_safe_str(company.get('ville'), 'Casablanca')}, le {datetime.now().strftime('%d/%m/%Y')}\n"
        "Signature et cachet du soumissionnaire :"
    )

    _scrub_docx_metadata(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_acte_engagement_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    lot_num: Optional[int] = None,
) -> bytes:
    """Generates a formal Moroccan Acte d'Engagement (.docx) synced with prepared Devis totals."""
    _assert_final_allowed("acte_docx", company, prep, final)
    cm = get_consultation_mode(tender, prep)
    dce_models = _get_dce_models(tender, prep)
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    lot_suffix = f" — LOT {lot_num}" if lot_num is not None else ""
    _add_company_header(doc, company, f"ACTE D'ENGAGEMENT{lot_suffix}")
    _add_buyer_model_notice(doc, dce_models, "acte")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    items = _filter_items_for_lot(resolve_authoritative_bpde_items(prep), lot_num)
    fin = normalize_financials(items, analysis_meta=prep.get("analysis_meta"))
    ttc = fin["total_sell_ttc"]
    ht = fin["total_sell_ht"]
    tva_mad = fin["total_tva_mad"]
    full_name = f"{_safe_str(company.get('prenom'), 'Prénom')} {_safe_str(company.get('nom'), 'NOM')}".strip()

    lot_info = f" (Lot {lot_num})" if lot_num is not None else ""
    doc.add_paragraph(
        f"A) Partie réservée à l'Administration : Consultation {_safe_str(getattr(tender, 'reference', None))}{lot_info} "
        f"pour le compte de {_buyer_name(tender)}."
    )
    doc.add_paragraph(
        f"B) Partie réservée au Concurrent :\n"
        f"Je soussigné(e) {full_name}, agissant en qualité de {_safe_str(company.get('representant_qualite'), 'Gérant')} "
        f"de la société {_safe_str(company.get('raison_social'))} (ICE : {_safe_str(company.get('ice'))}, RC : {_safe_str(company.get('rc'))}, "
        f"CNSS : {_safe_str(company.get('cnss'))}, Patente : {_safe_str(company.get('patente'))})."
    )
    tva_detail = ""
    if len(fin.get("tva_breakdown") or []) > 1:
        tva_detail = " (" + " + ".join(
            f"TVA {b['rate']:.0f}% : {format_mad(b['tva_mad'])}" for b in fin["tva_breakdown"]
        ) + ")"
    ref_clause = (
        "du devis et de la consultation par Bon de Commande (Article 91 du décret n° 2-22-431)"
        if cm["mode"] == "bdc"
        else "du dossier de consultation (CPS / RC / BPDE)"
    )
    doc.add_paragraph(
        f"Après avoir pris connaissance {ref_clause}, je m'engage à exécuter les prestations "
        f"objet de la présente consultation{lot_info} conformément aux clauses techniques et administratives, moyennant les prix unitaires "
        f"arrêtés au Bordereau des Prix - Détail Estimatif pour un montant total de :\n\n"
        f"- Montant Hors Taxes (HT) : {format_mad(ht)}\n"
        f"- Montant T.V.A : {format_mad(tva_mad)}{tva_detail}\n"
        f"- Montant Total Toutes Taxes Comprises (TTC) : {format_mad(ttc)}\n"
        f"- Soit en lettres : {amount_to_french_words(ttc)}."
    )
    bank_str = f"{_safe_str(company.get('rib'))}"
    if company.get("banque_nom"):
        agence = f" ({company.get('banque_agence')})" if company.get("banque_agence") else ""
        bank_str += f" ouvert auprès de {company.get('banque_nom')}{agence}"
    doc.add_paragraph(
        f"L'Administration se libérera des sommes dues par virement au compte bancaire RIB n° {bank_str}."
    )
    doc.add_paragraph(
        f"Fait à {_safe_str(company.get('ville'), 'Casablanca')}, le {datetime.now().strftime('%d/%m/%Y')}\n"
        "Signature et cachet (Mention manuscrite « Lu et accepté ») :"
    )

    _scrub_docx_metadata(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_dossier_technique_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
) -> bytes:
    """Generates Dossier Technique (Méthodologie, Alignement Moyens Humains/CVs & Matériel)."""
    _assert_final_allowed("technique_docx", company, prep, final)
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "DOSSIER TECHNIQUE : MOYENS HUMAINS, MATÉRIELS & ALIGNEMENT")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    doc.add_heading("1. Présentation & Engagement Technique", level=2)
    doc.add_paragraph(
        f"La société {_safe_str(company.get('raison_social'))} s'engage à mobiliser l'équipe projet, "
        f"les équipements et la chaîne d'approvisionnement ci-dessous pour exécuter les prestations conformément au CPS."
    )

    cvs = prep.get("profiles_needed") or []
    doc.add_heading(f"2. Moyens Humains & Intervenants Mobilisés ({len(cvs)})", level=2)
    if cvs:
        t_cv = doc.add_table(rows=1, cols=5)
        t_cv.style = "Table Grid"
        for i, h in enumerate(["Rôle / Poste", "Profil / Diplôme", "Exp. Min", "Intervenant / Statut", "CV Joint"]):
            t_cv.rows[0].cells[i].text = h
        for cv in cvs:
            r = t_cv.add_row().cells
            r[0].text = str(cv.get("role") or "")
            r[1].text = f"{cv.get('diploma') or ''}\n{cv.get('requirement') or ''}".strip()
            r[2].text = f"{cv.get('min_years') or 0} an(s)"
            mode_lbl = {
                "internal": "Équipe permanente",
                "sourced": "Expert dédié",
                "freelance_to_find": "Intervenant affecté",
            }.get(cv.get("source_mode") or "", "Intervenant affecté")
            candidate = str(cv.get("candidate_name") or "").strip() or str(cv.get("role") or "Profil qualifié")
            r[3].text = f"{candidate}\n({mode_lbl})"
            r[4].text = "Joint au dossier" if cv.get("cv_ready") else "À joindre"
    else:
        doc.add_paragraph("Aucun profil spécifique exigé — encadrement assuré par la direction technique.")

    eqs = prep.get("equipment_needed") or []
    doc.add_heading(f"3. Moyens Matériels & Équipements Affectés ({len(eqs)})", level=2)
    if eqs:
        t_eq = doc.add_table(rows=1, cols=4)
        t_eq.style = "Table Grid"
        for i, h in enumerate(["Équipement / Matériel", "Spécifications", "Qté", "Disponibilité"]):
            t_eq.rows[0].cells[i].text = h
        for eq in eqs:
            r = t_eq.add_row().cells
            r[0].text = str(eq.get("name") or "")
            r[1].text = str(eq.get("specs") or "Conforme")
            r[2].text = str(eq.get("quantity") or 1)
            r[3].text = "Parc propre" if eq.get("source_mode") == "owned" else "Parc mobilisé / Mise à disposition"
    else:
        doc.add_paragraph("Moyens logistiques et outillages standards de l'entreprise mobilisés.")

    items = resolve_authoritative_bpde_items(prep)
    doc.add_heading(f"4. Matrice de Conformité au CPS ({len(items)})", level=2)
    if items:
        t_it = doc.add_table(rows=1, cols=4)
        t_it.style = "Table Grid"
        for i, h in enumerate(["N°", "Exigence CPS", "Solution proposée", "Justificatif"]):
            t_it.rows[0].cells[i].text = h
        for idx, it in enumerate(items, start=1):
            r = t_it.add_row().cells
            r[0].text = str(it.get("item_order") or idx)
            cps_req = f"{it.get('designation') or ''}\n{it.get('specs') or ''}".strip()
            r[1].text = f"{cps_req}\n(Qté : {it.get('quantity') or 1} {it.get('unit') or 'U'})".strip()
            # Trust zone P2 allowlist: only client-visible fields, never internal notes or supplier names.
            client_parts = [
                str(it.get("client_spec") or "Conforme aux prescriptions techniques").strip()
            ]
            brand = str(it.get("proposed_brand") or "").strip()
            if brand:
                client_parts.append(f"Marque / Réf. : {brand}")
            r[2].text = "\n".join(p for p in client_parts if p)
            r[3].text = str(it.get("proof_doc") or "Fiche technique / Engagement de conformité").strip()

    meta = prep.get("analysis_meta") or {}
    sec_num = 5

    # P5: References, Methodology, and SAV sections are included ONLY when requested by RC or user-entered
    refs = list(meta.get("company_references") or [])
    if meta.get("rc_requests_references") or refs:
        doc.add_heading(f"{sec_num}. Références & Attestations de Bonne Exécution", level=2)
        sec_num += 1
        if refs:
            t_ref = doc.add_table(rows=1, cols=5)
            t_ref.style = "Table Grid"
            for i, h in enumerate(["Client / Organisme", "Objet", "Année", "Montant", "Justificatif"]):
                t_ref.rows[0].cells[i].text = h
            for ref in refs:
                rr = t_ref.add_row().cells
                rr[0].text = str(ref.get("client") or "")
                rr[1].text = str(ref.get("object") or "")
                rr[2].text = str(ref.get("year") or "")
                rr[3].text = str(ref.get("amount") or "")
                rr[4].text = str(ref.get("proof") or "Attestation de bonne exécution")
        else:
            doc.add_paragraph("Attestations de bonne exécution exigées par le RC : à joindre depuis le référentiel entreprise.")

    meth_note = str(meta.get("methodology_note") or "").strip()
    if meta.get("rc_requests_methodology") or meth_note:
        doc.add_heading(f"{sec_num}. Note Méthodologique & Planning d'Exécution", level=2)
        sec_num += 1
        doc.add_paragraph(meth_note or "Méthodologie et planning d'exécution détaillés conformément au RC.")

    sav_note = str(meta.get("sav_note") or "").strip()
    if meta.get("rc_requests_sav") or sav_note:
        doc.add_heading(f"{sec_num}. Service Après-Vente & Garantie", level=2)
        doc.add_paragraph(sav_note or "Conditions de garantie, support et intervention SAV conformes au CPS.")

    _scrub_docx_metadata(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_rfq_fournisseur_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    item_id: Optional[str] = None,
    final: bool = False,
) -> bytes:
    """Generates a Supplier RFQ (Demande de Prix) — zero buyer identity, full vendor response columns."""
    _assert_final_allowed("rfq_docx", company, prep, final)
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "DEMANDE DE PRIX / CONSULTATION FOURNISSEUR (RFQ)")

    items = list(prep.get("sourcing_items") or [])
    if item_id:
        filtered = [it for it in items if it.get("id") == item_id]
        if filtered:
            items = filtered

    meta = prep.get("analysis_meta") or {}
    rfq_deadline = meta.get("rfq_deadline")
    if not rfq_deadline and getattr(tender, "deadline_at", None):
        rfq_deadline = f"Avant le {tender.deadline_at.strftime('%d/%m/%Y')} (réponse urgente souhaitée sous 48h)"
    rfq_deadline = rfq_deadline or "Réponse souhaitée sous 48h ouvrées"
    loc = _safe_str(getattr(tender, "execution_location", None), "Maroc")

    # P2 Trust Zone: NEVER mention the public buyer name in supplier RFQs
    doc.add_paragraph(
        f"Référence interne : CONSULT-{getattr(tender, 'portal_id', '')}\n"
        f"Lieu de livraison prévu : {loc} (Franco de port et d'emballage souhaité)\n"
        f"Date limite de réponse : {rfq_deadline}\n"
        "Merci de compléter le tableau ci-dessous avec votre meilleure offre ferme : marque/référence, "
        "disponibilité, prix unitaire HT, garantie constructeur, fiche technique jointe et conditions franco."
    )

    tbl = doc.add_table(rows=1, cols=11)
    tbl.style = "Table Grid"
    headers = [
        "N°",
        "Article / Désignation",
        "Spécifications Exigées",
        "Unité",
        "Qté",
        "Marque / Réf. proposée",
        "Disponibilité / Délai",
        "P.U HT (DH)",
        "Garantie",
        "Fiche Tech.",
        "Franco (Oui/Non)",
    ]
    for i, h in enumerate(headers):
        tbl.rows[0].cells[i].text = h

    for idx, it in enumerate(items, start=1):
        r = tbl.add_row().cells
        r[0].text = str(idx)
        r[1].text = str(it.get("designation") or "")
        r[2].text = str(it.get("specs") or "Voir descriptif")
        r[3].text = str(it.get("unit") or "U")
        r[4].text = str(it.get("quantity") or 1)
        for col_blank in range(5, 11):
            r[col_blank].text = ""

    doc.add_paragraph(
        f"\nDevis à retourner par e-mail à : {_safe_str(company.get('email'))} | Tél : {_safe_str(company.get('tel'))}."
    )

    _scrub_docx_metadata(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_complete_bid_pack_zip(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    *,
    include_internal: bool = True,
    price_evidence: Optional[List[Dict[str, Any]]] = None,
) -> bytes:
    """Bundles generated bid documents into a .zip archive.

    When `include_internal=False` (external submission package), ONLY allowlisted
    portal-safe files under `01_A_SOUMETTRE_PORTAIL/` are written — internal costing,
    margins, price evidence, and supplier RFQs are strictly excluded.
    """
    _assert_final_allowed("pack_zip", company, prep, final)
    validate_bid_pack_consistency(tender, prep, company)
    pid = getattr(tender, "portal_id", 0)
    readiness = compute_readiness(prep, company)
    cm = get_consultation_mode(tender, prep)

    checklist_lines = [
        f"# DOSSIER DE PRÉPARATION #{pid} — {getattr(tender, 'reference', '')}",
        f"Mode : {cm['mode'].upper()} | Alloti : {'Oui' if cm['allotted'] else 'Non'} ({len(cm['lots'])} lot(s))",
        f"Objet : {getattr(tender, 'title', '')}",
        f"Confiance avant dépôt : {readiness['confidence_pct']}% ({'PRÊT' if readiness['is_ready_to_submit'] else 'INCOMPLET'})",
        f"Total Chiffré HT : {format_mad(readiness['financials']['total_sell_ht'])} | TTC : {format_mad(readiness['financials']['total_sell_ttc'])}",
        "",
    ]
    stage_headings = [
        ("remise", "## 1. PIÈCES À JOINDRE À LA REMISE DES OFFRES"),
        ("caution_art24", "## 2. GARANTIE / CAUTION PROVISOIRE (ART. 24)"),
        ("attributaire_art43", "## 3. PIÈCES EXIGÉES DU CONCURRENT ENVISAGÉ ATTRIBUTAIRE (ART. 43)"),
    ]
    all_chk = list(prep.get("checklist") or [])
    grouped_ids = set()
    for st_key, heading in stage_headings:
        st_items = [c for c in all_chk if (c.get("stage") or "remise") == st_key]
        if st_items:
            checklist_lines.append(heading)
            for c in st_items:
                grouped_ids.add(id(c))
                box = "x" if c.get("status") == "done" else " "
                blk = " [BLOQUANT]" if c.get("blocking") else ""
                checklist_lines.append(f"- [{box}] ({c.get('category', '').upper()}){blk} {c.get('title')}")
                if str(c.get("notes") or "").strip():
                    checklist_lines.append(f"  Note / Échéance : {c['notes'].strip()}")
            checklist_lines.append("")
    extra = [c for c in all_chk if id(c) not in grouped_ids]
    if extra:
        checklist_lines.append("## AUTRES ÉLÉMENTS")
        for c in extra:
            box = "x" if c.get("status") == "done" else " "
            blk = " [BLOQUANT]" if c.get("blocking") else ""
            checklist_lines.append(f"- [{box}] ({c.get('category', '').upper()}){blk} {c.get('title')}")
            if str(c.get("notes") or "").strip():
                checklist_lines.append(f"  Note / Échéance : {c['notes'].strip()}")

    if readiness.get("language_warning"):
        checklist_lines.append(f"\n## ALERTE LANGUE DU RC\n- ⚠️ {readiness['language_warning']}")

    checklist_lines.append(
        "\n## SIGNATURE ÉLECTRONIQUE & DÉPÔT PORTAIL (DÉMATÉRIALISATION)\n"
        "- [ ] Convertir et vérifier chaque pièce portail au format PDF (< 15 Mo par fichier).\n"
        "- [ ] Signer électroniquement chaque document requis avec votre certificat Barid eSign (signature PAdES) avant téléversement sur marchespublics.gov.ma."
    )

    if readiness["blockers"]:
        checklist_lines.append("\n## POINTS BLOQUANTS RESTANTS")
        for b in readiness["blockers"]:
            checklist_lines.append(f"- ⚠️ {b}")

    def _put_portal(zf: zipfile.ZipFile, name: str, data: bytes) -> None:
        validate_portal_file_size(data, name)
        zf.writestr(f"01_A_SOUMETTRE_PORTAIL/{name}", data)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if cm["allotted"]:
            for idx, lot in enumerate(cm["lots"], start=1):
                lnum = int(lot.get("lot_num") or idx)
                _put_portal(zf, f"Lot_{lnum}_DEVIS_BORDEREAU_{pid}.xlsx", generate_devis_xlsx(tender, prep, company, final=final, lot_num=lnum))
                d_doc = generate_devis_docx(tender, prep, company, final=final, lot_num=lnum)
                _put_portal(zf, f"Lot_{lnum}_DEVIS_OFFICIEL_{pid}.docx", d_doc)
                _put_portal(zf, f"Lot_{lnum}_DEVIS_OFFICIEL_{pid}.pdf", _docx_bytes_to_pdf(d_doc, f"Devis_Lot_{lnum}_{pid}"))
                a_doc = generate_acte_engagement_docx(tender, prep, company, final=final, lot_num=lnum)
                _put_portal(zf, f"Lot_{lnum}_ACTE_ENGAGEMENT_{pid}.docx", a_doc)
                _put_portal(zf, f"Lot_{lnum}_ACTE_ENGAGEMENT_{pid}.pdf", _docx_bytes_to_pdf(a_doc, f"Acte_Lot_{lnum}_{pid}"))
        else:
            _put_portal(zf, f"01_DEVIS_BORDEREAU_{pid}.xlsx", generate_devis_xlsx(tender, prep, company, final=final))
            d_doc = generate_devis_docx(tender, prep, company, final=final)
            _put_portal(zf, f"02_DEVIS_OFFICIEL_{pid}.docx", d_doc)
            _put_portal(zf, f"02_DEVIS_OFFICIEL_{pid}.pdf", _docx_bytes_to_pdf(d_doc, f"Devis_{pid}"))
            if cm["mode"] == "ao" or (prep.get("analysis_meta") or {}).get("include_acte_engagement", True):
                a_doc = generate_acte_engagement_docx(tender, prep, company, final=final)
                _put_portal(zf, f"04_ACTE_ENGAGEMENT_{pid}.docx", a_doc)
                _put_portal(zf, f"04_ACTE_ENGAGEMENT_{pid}.pdf", _docx_bytes_to_pdf(a_doc, f"Acte_Engagement_{pid}"))

        decl_doc = generate_declaration_honneur_docx(tender, prep, company, final=final)
        _put_portal(zf, f"03_DECLARATION_HONNEUR_{pid}.docx", decl_doc)
        _put_portal(zf, f"03_DECLARATION_HONNEUR_{pid}.pdf", _docx_bytes_to_pdf(decl_doc, f"Declaration_Honneur_{pid}"))

        tech_doc = generate_dossier_technique_docx(tender, prep, company, final=final)
        _put_portal(zf, f"05_DOSSIER_TECHNIQUE_CVS_MATERIEL_{pid}.docx", tech_doc)
        _put_portal(zf, f"05_DOSSIER_TECHNIQUE_CVS_MATERIEL_{pid}.pdf", _docx_bytes_to_pdf(tech_doc, f"Dossier_Technique_{pid}"))

        if include_internal:
            zf.writestr(f"02_INTERNE/00_CHECKLIST_DOSSIER_{pid}.md", "\n".join(checklist_lines).encode("utf-8"))
            zf.writestr(
                f"02_INTERNE/01_Calcul_Interne_{pid}.xlsx",
                generate_internal_pricing_xlsx(tender, prep, company, final=final, price_evidence=price_evidence),
            )
            zf.writestr(
                f"03_FOURNISSEURS/01_DEMANDE_PRIX_FOURNISSEURS_{pid}.docx",
                generate_rfq_fournisseur_docx(tender, prep, company, final=final),
            )

    return buf.getvalue()


def generate_internal_working_pack_zip(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    *,
    price_evidence: Optional[List[Dict[str, Any]]] = None,
) -> bytes:
    """Bundles internal-only costing, margins, price evidence, checklist notes, and supplier RFQs."""
    pid = getattr(tender, "portal_id", 0)
    readiness = compute_readiness(prep, company)
    cm = get_consultation_mode(tender, prep)

    checklist_lines = [
        f"# DOSSIER INTERNE DE PRÉPARATION #{pid} — {getattr(tender, 'reference', '')}",
        f"Mode : {cm['mode'].upper()} | Alloti : {'Oui' if cm['allotted'] else 'Non'} ({len(cm['lots'])} lot(s))",
        f"Objet : {getattr(tender, 'title', '')}",
        f"Confiance avant dépôt : {readiness['confidence_pct']}% ({'PRÊT' if readiness['is_ready_to_submit'] else 'INCOMPLET'})",
        f"Total Chiffré HT : {format_mad(readiness['financials']['total_sell_ht'])} | TTC : {format_mad(readiness['financials']['total_sell_ttc'])}",
        "",
        "## ⚠️ CONFIDENTIEL — NE JAMAIS SOUMETTRE SUR LE PORTAIL",
        "",
    ]
    for c in (prep.get("checklist") or []):
        box = "x" if c.get("status") == "done" else " "
        blk = " [BLOQUANT]" if c.get("blocking") else ""
        checklist_lines.append(f"- [{box}] ({c.get('category', '').upper()}){blk} {c.get('title')}")
        if str(c.get("notes") or "").strip():
            checklist_lines.append(f"  Note : {c['notes'].strip()}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"02_INTERNE/00_CHECKLIST_DOSSIER_{pid}.md", "\n".join(checklist_lines).encode("utf-8"))
        zf.writestr(
            f"02_INTERNE/01_Calcul_Interne_{pid}.xlsx",
            generate_internal_pricing_xlsx(tender, prep, company, final=final, price_evidence=price_evidence),
        )
        zf.writestr(
            f"03_FOURNISSEURS/01_DEMANDE_PRIX_FOURNISSEURS_{pid}.docx",
            generate_rfq_fournisseur_docx(tender, prep, company, final=final),
        )
    return buf.getvalue()


def _docx_bytes_to_pdf(docx_bytes: bytes, title: str = "Document") -> bytes:
    """Renders any portal DOCX byte payload into an A4 ReportLab PDF (zero content drift)."""
    _pdf_helpers._init_fonts()
    font_reg = _pdf_helpers._FONT_REGULAR
    font_bold = _pdf_helpers._FONT_BOLD

    d = Document(io.BytesIO(docx_bytes))
    buf = io.BytesIO()
    pdf_doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
        title=_pdf_helpers._clean_text(title),
        author="",
        creator="",
    )

    st_body = ParagraphStyle("Body", fontName=font_reg, fontSize=9.5, leading=13, textColor=colors.HexColor("#0f172a"), spaceAfter=4)
    st_bold = ParagraphStyle("BodyB", parent=st_body, fontName=font_bold)
    st_h1 = ParagraphStyle("H1", fontName=font_bold, fontSize=13, leading=16, textColor=colors.HexColor("#0f4c81"), spaceBefore=6, spaceAfter=6)
    st_h2 = ParagraphStyle("H2", fontName=font_bold, fontSize=10.5, leading=14, textColor=colors.HexColor("#0f4c81"), spaceBefore=6, spaceAfter=4)
    st_warn = ParagraphStyle("Warn", fontName=font_bold, fontSize=9.5, leading=12, textColor=colors.HexColor("#b42318"), spaceAfter=4)
    st_tbl = ParagraphStyle("Tbl", fontName=font_reg, fontSize=8.0, leading=10.5, textColor=colors.HexColor("#0f172a"), wordWrap="CJK")
    st_tbl_hdr = ParagraphStyle("TblH", fontName=font_bold, fontSize=8.0, leading=10.5, textColor=colors.white)

    story: List[Any] = []
    avail_w = A4[0] - 32 * mm

    def _smart_col_widths(rows: List[List[str]], ncols: int) -> Tuple[List[float], List[str]]:
        if ncols <= 1:
            return [avail_w], ["text_flex"]
        # 8pt font: ~4.4pt average char width + ~10pt horizontal cell padding
        return _compute_smart_column_widths(rows, avail_w, char_width=4.4, cell_padding=10.0)

    for child in d.element.body:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = DocxParagraph(child, d)
            txt = (para.text or "").strip()
            if not txt:
                story.append(Spacer(1, 3 * mm))
                continue
            safe = escape(_pdf_helpers._clean_text(txt)).replace("\n", "<br/>")
            sname = (para.style.name or "") if para.style else ""
            if "BROUILLON" in txt or "PRIORITÉ MODÈLE ACHETEUR" in txt:
                style = st_warn
            elif sname.startswith("Heading 1"):
                style = st_h1
            elif sname.startswith("Heading"):
                style = st_h2
            elif para.runs and all(r.bold for r in para.runs if r.text.strip()):
                style = st_bold
            else:
                style = st_body
            story.append(RlParagraph(safe, style))
        elif tag == "tbl":
            tbl = DocxTable(child, d)
            raw_rows: List[List[str]] = []
            ncols = max((len(r.cells) for r in tbl.rows), default=1)
            for row in tbl.rows:
                raw_rows.append([c.text or "" for c in row.cells])
            if raw_rows:
                col_w, col_roles = _smart_col_widths(raw_rows, ncols)
                st_tbl_center = ParagraphStyle("TblC", parent=st_tbl, alignment=1)
                st_tbl_right = ParagraphStyle("TblR", parent=st_tbl, alignment=2)
                st_hdr_center = ParagraphStyle("TblHC", parent=st_tbl_hdr, alignment=1)
                rows_data: List[List[Any]] = []
                for r_idx, cell_texts in enumerate(raw_rows):
                    row_paras: List[Any] = []
                    for ci, ct in enumerate(cell_texts):
                        role = col_roles[ci] if ci < len(col_roles) else "text_flex"
                        if r_idx == 0:
                            cst = st_hdr_center if role != "text_flex" else st_tbl_hdr
                        elif role in ("id_compact", "unit_qty"):
                            cst = st_tbl_center
                        elif role == "amount":
                            cst = st_tbl_right
                        else:
                            cst = st_tbl
                        row_paras.append(RlParagraph(escape(_pdf_helpers._clean_text(ct)).replace("\n", "<br/>"), cst))
                    rows_data.append(row_paras)
                rl_t = RlTable(
                    rows_data,
                    colWidths=col_w,
                    repeatRows=1,
                    splitByRow=1,
                    splitInRow=1,
                )
                rl_t.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f4c81")),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ("LEFTPADDING", (0, 0), (-1, -1), 3),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ]))
                story.append(rl_t)
                story.append(Spacer(1, 3 * mm))

    story.append(Spacer(1, 4 * mm))
    story.append(RlParagraph(
        escape("Rappel dématérialisation : signer électroniquement ce PDF (Barid eSign / PAdES) avant dépôt sur marchespublics.gov.ma."),
        ParagraphStyle("Foot", fontName=font_reg, fontSize=7.5, leading=10, textColor=colors.HexColor("#64748b")),
    ))
    pdf_doc.build(story)
    return buf.getvalue()


def generate_portal_pdf(
    doc_kind: str,
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    final: bool = False,
    lot_num: Optional[int] = None,
) -> bytes:
    """Generates a ready-to-sign A4 PDF for a portal document ('devis', 'declaration', 'acte', 'technique')."""
    kind = doc_kind.replace("_pdf", "").replace("_docx", "").lower()
    pid = getattr(tender, "portal_id", 0)
    if kind == "devis":
        docx_b = generate_devis_docx(tender, prep, company, final=final, lot_num=lot_num)
        return _docx_bytes_to_pdf(docx_b, f"Devis_Officiel_{pid}")
    if kind == "declaration":
        docx_b = generate_declaration_honneur_docx(tender, prep, company, final=final)
        return _docx_bytes_to_pdf(docx_b, f"Declaration_Honneur_{pid}")
    if kind == "acte":
        docx_b = generate_acte_engagement_docx(tender, prep, company, final=final, lot_num=lot_num)
        return _docx_bytes_to_pdf(docx_b, f"Acte_Engagement_{pid}")
    if kind == "technique":
        docx_b = generate_dossier_technique_docx(tender, prep, company, final=final)
        return _docx_bytes_to_pdf(docx_b, f"Dossier_Technique_{pid}")
    raise ValueError(f"Type PDF portail non supporté : {doc_kind}")
