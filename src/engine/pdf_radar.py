"""Executive-grade A4 PDF generator for Company (Competitor) & Public Buyer 360° Dashboards."""
from __future__ import annotations

import io
from datetime import datetime, timezone
from html import escape
from typing import Any, Dict, List, Optional

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

from src.engine import pdf_dossier as _pd


def _fmt_mad(val: Any) -> str:
    try:
        num = float(val or 0.0)
    except (TypeError, ValueError):
        return "0 DH"
    if num <= 0:
        return "0 DH"
    return f"{round(num):,}".replace(",", " ") + " DH"


def _fmt_contract_amt(amount_ttc: Any, estimation_mad: Any = None) -> str:
    try:
        amt = float(amount_ttc or 0.0)
    except (TypeError, ValueError):
        amt = 0.0
    if amt > 0:
        return _fmt_mad(amt)
    try:
        est = float(estimation_mad or 0.0)
    except (TypeError, ValueError):
        est = 0.0
    if est > 0:
        return f"Est. {_fmt_mad(est)}"
    return "N/P"


def _p(text: Any, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text or "")).replace("\n", "<br/>"), style)


def _section_heading(title: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(f"<b>{escape(title)}</b>", style)


def build_radar_entity_pdf_bytes(
    *,
    entity_type: str,
    entity_name: str,
    profile_data: Dict[str, Any],
    year: Optional[int] = None,
) -> bytes:
    """Renders a crisp A4 PDF report for either a Company ('company') or Public Buyer ('buyer')."""
    _pd._init_fonts()
    font_reg = _pd._FONT_REGULAR
    font_bold = _pd._FONT_BOLD

    is_buyer = (entity_type or "").strip().lower() == "buyer"
    scope = (profile_data.get("source_type") or "all").strip().lower()
    scope_label = "AO seuls" if scope == "ao" else ("BDC seuls" if scope == "bdc" else "BDC + AO consolidé")
    accent_dark = _pd.EMERALD_DARK if is_buyer else _pd.INDIGO_DARK
    accent_bg = _pd.EMERALD_BG if is_buyer else _pd.INDIGO_BG
    badge_label = "FICHE ACHETEUR PUBLIC 360°" if is_buyer else "FICHE CONCURRENT 360°"

    buf = io.BytesIO()
    page_w, page_h = A4
    margin_x = 14 * mm
    usable_w = page_w - 2 * margin_x

    s_title = ParagraphStyle("rd_title", fontName=font_bold, fontSize=14, leading=18, textColor=_pd.INK)
    s_sub = ParagraphStyle("rd_sub", fontName=font_reg, fontSize=8.5, leading=12, textColor=_pd.INK_MUTED)
    s_h2 = ParagraphStyle(
        "rd_h2", fontName=font_bold, fontSize=10, leading=14,
        textColor=accent_dark, spaceBefore=6, spaceAfter=3,
    )
    s_cell = ParagraphStyle("rd_cell", fontName=font_reg, fontSize=8, leading=11, textColor=_pd.INK)
    s_cell_bold = ParagraphStyle("rd_cell_b", fontName=font_bold, fontSize=8, leading=11, textColor=_pd.INK)
    s_cell_muted = ParagraphStyle("rd_cell_m", fontName=font_reg, fontSize=7.5, leading=10, textColor=_pd.INK_MUTED)
    s_cell_right = ParagraphStyle("rd_cell_r", fontName=font_bold, fontSize=8, leading=11, textColor=_pd.INK, alignment=TA_RIGHT)
    s_th = ParagraphStyle("rd_th", fontName=font_bold, fontSize=7.5, leading=10, textColor=_pd.INK_MUTED)
    s_th_r = ParagraphStyle("rd_th_r", fontName=font_bold, fontSize=7.5, leading=10, textColor=_pd.INK_MUTED, alignment=TA_RIGHT)

    generated_str = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
    year_label = str(year) if year and int(year) > 0 else "Toutes années"

    def _on_page(canvas_obj, doc_obj):
        canvas_obj.saveState()
        canvas_obj.setFont(font_reg, 7.5)
        canvas_obj.setFillColor(_pd.INK_LIGHT)
        canvas_obj.drawString(margin_x, 10 * mm, f"Bergag · {badge_label} · {entity_name[:55]} ({year_label})")
        canvas_obj.drawRightString(page_w - margin_x, 10 * mm, f"Généré le {generated_str} · Page {doc_obj.page}")
        canvas_obj.restoreState()

    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
        title=f"{badge_label} - {entity_name}",
    )
    frame = Frame(margin_x, 16 * mm, usable_w, page_h - 30 * mm, id="main")
    doc.addPageTemplates([PageTemplate(id="radar_a4", frames=[frame], onPage=_on_page)])

    story: List[Any] = []

    # 1. Banner Header
    banner = Table(
        [[
            Paragraph(f"<font size='8' color='#475569'><b>{escape(badge_label)} · {escape(scope_label)} · {escape(year_label)}</b></font><br/>"
                      f"<b>{escape(entity_name)}</b>", s_title)
        ]],
        colWidths=[usable_w],
    )
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), accent_bg),
        ("BOX", (0, 0), (-1, -1), 0.75, accent_dark),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
    ]))
    story.append(banner)
    dt_meta = profile_data.get("data_trust") if isinstance(profile_data.get("data_trust"), dict) else {}
    dt_cov = dt_meta.get("coverage") if isinstance(dt_meta.get("coverage"), dict) else {}
    dt_as_of = dt_meta.get("data_as_of") or dt_meta.get("last_ingested_at")
    dt_basis = "Publication AO" if dt_meta.get("date_basis") == "publication" else "Attribution"
    pub_cnt = dt_cov.get("published_amount_count")
    if pub_cnt is None:
        pub_cnt = profile_data.get("priced_count") or profile_data.get("priced_wins_count")
    tot_cnt = dt_cov.get("total_records")
    if tot_cnt is None:
        tot_cnt = profile_data.get("total_recorded_wins") or (profile_data.get("summary_kpis") or {}).get("total_contracts")
    est_tot = dt_cov.get("estimated_total_mad") or profile_data.get("estimated_total_mad") or 0
    cov_txt = f"Couverture prix : {pub_cnt}/{tot_cnt} chiffré(s)" if (pub_cnt is not None and tot_cnt is not None) else "Moyennes sur marchés chiffrés uniquement"
    est_txt = f" · Estimations MO séparées : {_fmt_mad(est_tot)}" if float(est_tot or 0) > 0 else ""
    as_of_txt = f" · Données au {str(dt_as_of)[:16].replace('T', ' ')}" if dt_as_of else ""
    story.append(
        Paragraph(
            f"<font size='7.2' color='#475569'>Fiabilité &amp; Périmètre : {escape(scope_label)} · Base dates : {escape(dt_basis)} · "
            f"{escape(cov_txt)}{escape(est_txt)}{escape(as_of_txt)} · Généré le {escape(generated_str)}</font>",
            s_sub,
        )
    )
    story.append(Spacer(1, 4 * mm))

    # 2. KPI Summary Grid (4 columns)
    ao_an = profile_data.get("ao_analytics") or {}
    ao_disc = (ao_an.get("discount_stats") or {})
    ao_caut = (ao_an.get("caution_stats") or {})
    is_count_mode = (profile_data.get("default_metric") or "").strip().lower() == "count"
    share_unit = "marchés" if is_count_mode else "vol."
    if is_buyer:
        kpis = profile_data.get("summary_kpis") or {}
        pc = profile_data.get("price_corridor") or {}
        cp = profile_data.get("competition_profile") or {}
        sc = profile_data.get("supplier_concentration") or {}
        tot_cnt = int(kpis.get("total_contracts") or 0)
        tot_vol = float(kpis.get("total_volume_mad") or 0.0)
        priced_cnt = int(profile_data.get("priced_count") or kpis.get("priced_count") or 0)
        est_tot = float(profile_data.get("estimated_total_mad") or kpis.get("estimated_total_mad") or 0.0)
        kpi1_lbl = "Budget Attribué Total" if tot_vol > 0 else "Volume & Contrats"
        kpi1_val = _fmt_mad(tot_vol) if tot_vol > 0 else f"{tot_cnt} marché(s)"
        priced_hint = f" ({priced_cnt}/{tot_cnt} ch.)" if tot_cnt > 0 and priced_cnt < tot_cnt else ""
        kpi1_sub = f"{profile_data.get('total_bdc_count', 0)} BDC · {profile_data.get('total_ao_count', 0)} AO{priced_hint}"
        if tot_vol <= 0 and est_tot > 0:
            kpi1_sub += f" · Est. {_fmt_mad(est_tot)}"
        if scope == "ao":
            kpi_3 = (
                "Décote AO vs Est. MO",
                f"{'+' if (ao_disc.get('median_discount_pct') or 0) > 0 else ''}{ao_disc.get('median_discount_pct')}%"
                if ao_disc.get("median_discount_pct") is not None else "N/C",
                f"{ao_disc.get('under_est_pct', 0)}% sous Est. ({ao_disc.get('sample_size', 0)} AO)"
                if ao_disc.get("sample_size") else "Aucune est. MO",
            )
            caut_med = _fmt_mad(ao_caut.get("median_caution_mad"))
            top_proc = (ao_an.get("procedure_split") or [{}])[0].get("label") or "AOO"
            kpi_4 = (
                "Procédures & Caution",
                f"{top_proc} · {ao_an.get('multi_lot_count', 0)} multi-lots",
                f"Caution méd. : {caut_med}" if ao_caut.get("sample_size") else f"Pub. montants : {ao_an.get('priced_ratio_pct', 0)}%",
            )
        else:
            kpi_3 = (
                "Concurrence (Devis)",
                f"{cp.get('avg_devis_count')} devis moy." if cp.get("avg_devis_count") else "N/C",
                f"{cp.get('single_devis_pct', 0)}% mono · {cp.get('high_comp_pct', 0)}% ≥5 devis",
            )
            kpi_4 = (
                "Concentration Top 1",
                f"{sc.get('top1_share_pct', 0)}% {share_unit}",
                f"Top 3 : {sc.get('top3_share_pct', 0)}% · {kpis.get('unique_winners_count', 0)} titulaires",
            )
        med_val = pc.get("median_mad") or kpis.get("avg_ticket_mad") or 0
        kpi_cells = [
            (kpi1_lbl, kpi1_val, kpi1_sub),
            ("Prix Médian (IQR)", _fmt_mad(med_val) if float(med_val or 0) > 0 else "N/P", f"P25–P75 : {_fmt_mad(pc.get('p25_mad'))} – {_fmt_mad(pc.get('p75_mad'))}" if pc.get("sample_size") else "Montants non publiés"),
            kpi_3,
            kpi_4,
        ]
    else:
        pc = profile_data.get("price_corridor") or {}
        cp = profile_data.get("competition_profile") or {}
        bc = profile_data.get("buyer_concentration") or {}
        tot_cnt = int(profile_data.get("total_recorded_wins") or 0)
        tot_vol = float(profile_data.get("total_awarded_mad") or 0.0)
        priced_cnt = int(profile_data.get("priced_wins_count") or profile_data.get("priced_count") or 0)
        est_tot = float(profile_data.get("estimated_total_mad") or 0.0)
        kpi1_lbl = "CA Attribué Total" if tot_vol > 0 else "Volume & Contrats"
        kpi1_val = _fmt_mad(tot_vol) if tot_vol > 0 else f"{tot_cnt} marché(s)"
        priced_hint = f" ({priced_cnt}/{tot_cnt} ch.)" if tot_cnt > 0 and priced_cnt < tot_cnt else ""
        kpi1_sub = f"{(profile_data.get('bdc_summary') or {}).get('count', 0)} BDC · {(profile_data.get('ao_summary') or {}).get('count', 0)} AO{priced_hint}"
        if tot_vol <= 0 and est_tot > 0:
            kpi1_sub += f" · Est. {_fmt_mad(est_tot)}"
        if scope == "ao":
            kpi_3 = (
                "Décote AO vs Est. MO",
                f"{'+' if (ao_disc.get('median_discount_pct') or 0) > 0 else ''}{ao_disc.get('median_discount_pct')}%"
                if ao_disc.get("median_discount_pct") is not None else "N/C",
                f"{ao_disc.get('under_est_pct', 0)}% sous Est. ({ao_disc.get('sample_size', 0)} AO)"
                if ao_disc.get("sample_size") else "Aucune est. MO",
            )
        else:
            kpi_3 = (
                "Concurrence (Devis)",
                f"{cp.get('avg_devis_count')} devis moy." if cp.get("avg_devis_count") else "N/C",
                f"{cp.get('single_devis_pct', 0)}% mono · {cp.get('high_comp_pct', 0)}% ≥5 devis",
            )
        med_val = pc.get("median_mad") or profile_data.get("avg_amount_mad") or 0
        kpi_cells = [
            (kpi1_lbl, kpi1_val, kpi1_sub),
            ("Prix Médian (IQR)", _fmt_mad(med_val) if float(med_val or 0) > 0 else "N/P", f"P25–P75 : {_fmt_mad(pc.get('p25_mad'))} – {_fmt_mad(pc.get('p75_mad'))}" if pc.get("sample_size") else "Montants non publiés"),
            kpi_3,
            ("Portefeuille Acheteurs", f"{profile_data.get('unique_buyers_count', 0)} acheteur(s)", f"Top 1 : {bc.get('top1_share_pct', 0)}% · Top 3 : {bc.get('top3_share_pct', 0)}% ({share_unit})"),
        ]

    kpi_row = [
        Paragraph(
            f"<font size='7' color='#64748b'><b>{escape(lbl.upper())}</b></font><br/>"
            f"<font size='10' color='#0f172a'><b>{escape(val)}</b></font><br/>"
            f"<font size='7' color='#475569'>{escape(sub)}</font>",
            s_cell,
        )
        for lbl, val, sub in kpi_cells
    ]
    kpi_tbl = Table([kpi_row], colWidths=[usable_w / 4.0] * 4)
    kpi_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _pd.FILL_SOFT),
        ("GRID", (0, 0), (-1, -1), 0.5, _pd.BORDER_SOFT),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(kpi_tbl)
    story.append(Spacer(1, 4 * mm))

    # 3. Before-Sales Tactical Insights
    insights = profile_data.get("before_sales_insights") or []
    if insights:
        story.append(_section_heading("Insights Stratégiques Before-Sales", s_h2))
        ins_rows = [
            [
                _p(ins.get("title") or "", s_cell_bold),
                _p(ins.get("detail") or "", s_cell_muted),
            ]
            for ins in insights[:6]
        ]
        ins_tbl = Table(ins_rows, colWidths=[usable_w * 0.42, usable_w * 0.58])
        ins_tbl.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, _pd.BORDER_SOFT),
            ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(ins_tbl)
        story.append(Spacer(1, 4 * mm))

    # 4. Sectors Breakdown
    sectors = (profile_data.get("sector_breakdown") if is_buyer else profile_data.get("nature_breakdown")) or []
    if sectors:
        part_hdr = "Part (Nb)" if is_count_mode else "Part %"
        story.append(_section_heading("Répartition par Secteur", s_h2))
        sec_rows = [[_p("Secteur", s_th), _p("Contrats", s_th_r), _p(part_hdr, s_th_r), _p("Ticket Moy.", s_th_r)]]
        for sec in sectors[:10]:
            lbl = sec.get("label") if is_buyer else sec.get("nature")
            cnt = sec.get("contracts_count") if is_buyer else sec.get("count")
            avg = sec.get("avg_ticket_mad") if is_buyer else sec.get("avg_mad")
            sec_rows.append([
                _p(lbl or "—", s_cell),
                _p(str(cnt or 0), s_cell_right),
                _p(f"{sec.get('share_pct', 0)}%", s_cell_right),
                _p(_fmt_mad(avg) if float(avg or 0) > 0 else "N/P", s_cell_right),
            ])
        sec_tbl = Table(sec_rows, colWidths=[usable_w * 0.50, usable_w * 0.14, usable_w * 0.14, usable_w * 0.22], repeatRows=1)
        sec_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
            ("GRID", (0, 0), (-1, -1), 0.4, _pd.BORDER_SOFT),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(sec_tbl)
        story.append(Spacer(1, 4 * mm))

    # 5. Top Partners (Top Winners for Buyer | Top Buyers for Company)
    if is_buyer:
        partners = profile_data.get("top_winners") or []
        if partners:
            part_hdr = "Part (Nb)" if is_count_mode else "Part %"
            story.append(_section_heading("Principaux Titulaires Gagnants", s_h2))
            p_rows = [[_p("Titulaire", s_th), _p("Gains (BDC/AO)", s_th_r), _p(part_hdr, s_th_r), _p("Volume TTC", s_th_r)]]
            for w in partners[:12]:
                p_rows.append([
                    _p(w.get("winner_name") or "—", s_cell),
                    _p(f"{w.get('wins_count', 0)} ({w.get('bdc_wins', 0)}B / {w.get('ao_wins', 0)}A)", s_cell_right),
                    _p(f"{w.get('share_pct', 0)}%", s_cell_right),
                    _p(_fmt_contract_amt(w.get("total_mad")), s_cell_right),
                ])
            p_tbl = Table(p_rows, colWidths=[usable_w * 0.44, usable_w * 0.20, usable_w * 0.14, usable_w * 0.22], repeatRows=1)
            p_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
                ("GRID", (0, 0), (-1, -1), 0.4, _pd.BORDER_SOFT),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))
            story.append(p_tbl)
            story.append(Spacer(1, 4 * mm))
    else:
        partners = profile_data.get("top_client_buyers_detail") or []
        if partners:
            part_hdr = "Part (Nb)" if is_count_mode else "Part CA"
            story.append(_section_heading("Principaux Acheteurs Clients", s_h2))
            p_rows = [[_p("Acheteur Public", s_th), _p("Marchés", s_th_r), _p(part_hdr, s_th_r), _p("Volume TTC", s_th_r)]]
            for b in partners[:12]:
                p_rows.append([
                    _p(b.get("buyer_name") or "—", s_cell),
                    _p(str(b.get("wins_count", 0)), s_cell_right),
                    _p(f"{b.get('share_pct', 0)}%", s_cell_right),
                    _p(_fmt_contract_amt(b.get("total_mad")), s_cell_right),
                ])
            p_tbl = Table(p_rows, colWidths=[usable_w * 0.48, usable_w * 0.14, usable_w * 0.14, usable_w * 0.24], repeatRows=1)
            p_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
                ("GRID", (0, 0), (-1, -1), 0.4, _pd.BORDER_SOFT),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))
            story.append(p_tbl)
            story.append(Spacer(1, 4 * mm))

    # 6. Recent Contracts Table (up to 30)
    contracts = (profile_data.get("recent_awards") if is_buyer else profile_data.get("recent_wins")) or []
    if contracts:
        story.append(_section_heading(f"Historique Contrats ({min(len(contracts), 30)} récents)", s_h2))
        c_rows = [[_p("Date / Réf.", s_th), _p("Objet du Marché", s_th), _p("Titulaire" if is_buyer else "Acheteur", s_th), _p("Montant TTC", s_th_r)]]
        for c in contracts[:30]:
            other_party = c.get("winner_name") if is_buyer else c.get("buyer")
            c_rows.append([
                _p(f"{c.get('awarded_at') or '—'}\n{c.get('reference') or ''}", s_cell_muted),
                _p((c.get("title") or "—")[:140], s_cell),
                _p((other_party or "—")[:45], s_cell_muted),
                _p(_fmt_contract_amt(c.get("amount_ttc"), c.get("estimation_mad")), s_cell_right),
            ])
        c_tbl = Table(c_rows, colWidths=[usable_w * 0.17, usable_w * 0.43, usable_w * 0.22, usable_w * 0.18], repeatRows=1)
        c_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
            ("GRID", (0, 0), (-1, -1), 0.4, _pd.BORDER_SOFT),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(c_tbl)

    doc.build(story)
    return buf.getvalue()
