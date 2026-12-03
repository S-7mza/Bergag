"""Moroccan Public Procurement Document Generators (DOCX, XLSX, and ZIP Bid Pack)."""

import io
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt, RGBColor
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from src.engine.bid_prep import compute_readiness, normalize_financials


def _safe_str(val: Any, fallback: str = "[À COMPLÉTER]") -> str:
    s = str(val or "").strip()
    return s if s else fallback


def amount_to_french_words(amount: float) -> str:
    """Converts a numeric MAD amount to uppercase French words (e.g. 'CENT VINGT MILLE DIRHAMS')."""
    units = ["", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf",
             "dix", "onze", "douze", "treize", "quatorze", "quinze", "seize", "dix-sept", "dix-huit", "dix-neuf"]
    tens = ["", "dix", "vingt", "trente", "quarante", "cinquante", "soixante", "soixante-dix", "quatre-vingt", "quatre-vingt-dix"]

    def _under_100(n: int) -> str:
        if n < 20:
            return units[n]
        t, u = divmod(n, 10)
        if t in (7, 9):
            base = tens[t - 1]
            rem = 10 + u
            if rem == 11 and t == 7:
                return f"{base} et onze"
            return f"{base}-{units[rem]}"
        if u == 0:
            return "quatre-vingts" if t == 8 else tens[t]
        if u == 1 and t != 8:
            return f"{tens[t]} et un"
        return f"{tens[t]}-{units[u]}"

    def _under_1000(n: int) -> str:
        h, rem = divmod(n, 100)
        parts: List[str] = []
        if h == 1:
            parts.append("cent")
        elif h > 1:
            parts.append(f"{units[h]} cent{'s' if rem == 0 else ''}")
        if rem > 0:
            parts.append(_under_100(rem))
        return " ".join(parts)

    def _int_words(n: int) -> str:
        if n == 0:
            return "zéro"
        parts: List[str] = []
        millions, rem = divmod(n, 1_000_000)
        if millions == 1:
            parts.append("un million")
        elif millions > 1:
            parts.append(f"{_under_1000(millions)} millions")
        thousands, rem = divmod(rem, 1_000)
        if thousands == 1:
            parts.append("mille")
        elif thousands > 1:
            parts.append(f"{_under_1000(thousands)} mille")
        if rem > 0:
            parts.append(_under_1000(rem))
        return " ".join(parts)

    rounded = round(max(0.0, float(amount or 0.0)), 2)
    whole = int(rounded)
    cents = round((rounded - whole) * 100)
    txt = f"{_int_words(whole)} dirham{'s' if whole != 1 else ''}"
    if cents > 0:
        txt += f" et {_int_words(cents)} centime{'s' if cents != 1 else ''}"
    return txt.upper()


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


def generate_devis_xlsx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
) -> bytes:
    """Generates an Excel (.xlsx) Devis / BPDE with live formulas from sourcing buy prices & margins."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Devis Chiffre"

    header_fill = PatternFill("solid", fgColor="0F4C81")
    sub_fill = PatternFill("solid", fgColor="E2E8F0")
    total_fill = PatternFill("solid", fgColor="DCFCE7")
    white_bold = Font(bold=True, color="FFFFFF", size=10)
    bold = Font(bold=True, size=10)

    ws["A1"] = "ROYAUME DU MAROC — DEVIS / BORDEREAU DES PRIX CHIFFRÉ"
    ws["A1"].font = Font(bold=True, size=13, color="0F4C81")
    ws["A2"] = f"Soumissionnaire : {_safe_str(company.get('raison_social'))} | ICE : {_safe_str(company.get('ice'))} | RC : {_safe_str(company.get('rc'))}"
    ws["A3"] = f"Acheteur Public : {_buyer_name(tender)}"
    ws["A4"] = f"Consultation : {_safe_str(getattr(tender, 'reference', None))} (#{getattr(tender, 'portal_id', '')}) — {_safe_str(getattr(tender, 'title', None))}"

    headers = [
        "N°", "Désignation des Prestations", "Spécifications Techniques", "Unité",
        "Quantité", "Prix Achat Unit. HT (Interne)", "Marge % (Interne)",
        "Prix Unit. Vente HT (DH)", "TVA %", "Total HT (DH)", "Total TTC (DH)"
    ]
    start_row = 6
    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=start_row, column=col_idx, value=h)
        cell.fill = header_fill
        cell.font = white_bold
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    items = list(prep.get("sourcing_items") or [])
    normalize_financials(items)
    row_idx = start_row + 1
    first_data_row = row_idx

    for idx, it in enumerate(items, start=1):
        qty = float(it.get("quantity") or 1)
        buy = float(it.get("buy_price_ht") or 0)
        margin_pct = float(it.get("margin_pct") if it.get("margin_pct") is not None else 25.0) / 100.0
        sell_ht = float(it.get("sell_price_ht") or 0)
        tva = float(it.get("tva_rate") if it.get("tva_rate") is not None else 20.0) / 100.0

        ws.cell(row=row_idx, column=1, value=it.get("item_order") or idx)
        ws.cell(row=row_idx, column=2, value=it.get("designation") or f"Article {idx}")
        ws.cell(row=row_idx, column=3, value=it.get("specs") or "Conforme CPS")
        ws.cell(row=row_idx, column=4, value=it.get("unit") or "U")
        ws.cell(row=row_idx, column=5, value=qty)
        ws.cell(row=row_idx, column=6, value=buy)
        ws.cell(row=row_idx, column=7, value=margin_pct).number_format = "0.0%"

        if buy > 0:
            ws.cell(row=row_idx, column=8, value=f"=ROUND(F{row_idx}*(1+G{row_idx}),2)").number_format = "#,##0.00"
        else:
            ws.cell(row=row_idx, column=8, value=sell_ht).number_format = "#,##0.00"

        ws.cell(row=row_idx, column=9, value=tva).number_format = "0%"
        ws.cell(row=row_idx, column=10, value=f"=ROUND(E{row_idx}*H{row_idx},2)").number_format = "#,##0.00"
        ws.cell(row=row_idx, column=11, value=f"=ROUND(J{row_idx}*(1+I{row_idx}),2)").number_format = "#,##0.00"
        row_idx += 1

    last_data_row = max(first_data_row, row_idx - 1)
    ws.cell(row=row_idx + 1, column=9, value="TOTAL HT (DH)").font = bold
    ws.cell(row=row_idx + 1, column=10, value=f"=SUM(J{first_data_row}:J{last_data_row})").number_format = "#,##0.00"
    ws.cell(row=row_idx + 1, column=10).fill = sub_fill
    ws.cell(row=row_idx + 1, column=10).font = bold

    ws.cell(row=row_idx + 2, column=9, value="TOTAL TTC (DH)").font = bold
    ws.cell(row=row_idx + 2, column=11, value=f"=SUM(K{first_data_row}:K{last_data_row})").number_format = "#,##0.00"
    ws.cell(row=row_idx + 2, column=11).fill = total_fill
    ws.cell(row=row_idx + 2, column=11).font = bold

    widths = [6, 38, 34, 10, 10, 16, 12, 18, 10, 16, 16]
    for i, w in enumerate(widths, start=1):
        col_letter = chr(64 + i)
        ws.column_dimensions[col_letter].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_devis_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
) -> bytes:
    """Generates an official printable Word (.docx) Devis / Bordereau des Prix - Détail Estimatif."""
    doc = Document()
    _add_company_header(doc, company, "DEVIS / BORDEREAU DES PRIX - DÉTAIL ESTIMATIF")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    items = list(prep.get("sourcing_items") or [])
    fin = normalize_financials(items)

    tbl = doc.add_table(rows=1, cols=7)
    tbl.style = "Table Grid"
    hdr = tbl.rows[0].cells
    for i, h in enumerate(["N°", "Désignation", "Unité", "Qté", "P.U HT (DH)", "TVA", "Total HT (DH)"]):
        hdr[i].text = h

    for idx, it in enumerate(items, start=1):
        qty = float(it.get("quantity") or 1)
        sell_ht = float(it.get("sell_price_ht") or 0)
        tva = float(it.get("tva_rate") if it.get("tva_rate") is not None else 20.0)
        line_ht = round(qty * sell_ht, 2)
        row = tbl.add_row().cells
        row[0].text = str(it.get("item_order") or idx)
        specs = f"\n{it.get('specs')}" if it.get("specs") else ""
        row[1].text = f"{it.get('designation') or ''}{specs}"
        row[2].text = str(it.get("unit") or "U")
        row[3].text = f"{qty:g}"
        row[4].text = f"{sell_ht:,.2f}".replace(",", " ")
        row[5].text = f"{tva:.0f}%"
        row[6].text = f"{line_ht:,.2f}".replace(",", " ")

    tva_mad = round(fin["total_sell_ttc"] - fin["total_sell_ht"], 2)
    doc.add_paragraph("")
    p_tot = doc.add_paragraph()
    p_tot.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_tot.add_run(
        f"TOTAL HORS TAXES : {fin['total_sell_ht']:,.2f} DH\n"
        f"MONTANT TVA : {tva_mad:,.2f} DH\n"
        f"TOTAL TOUTES TAXES COMPRISES (TTC) : {fin['total_sell_ttc']:,.2f} DH\n"
    ).bold = True

    doc.add_paragraph(
        f"Arrêté le présent devis à la somme Toutes Taxes Comprises de : "
        f"{amount_to_french_words(fin['total_sell_ttc'])} ({fin['total_sell_ttc']:,.2f} DH TTC)."
    )
    doc.add_paragraph(
        f"Fait à {_safe_str(company.get('ville'), 'Casablanca')}, le {datetime.now().strftime('%d/%m/%Y')}\n"
        f"Cachet et signature de l'entreprise ({_safe_str(company.get('nom'))} {_safe_str(company.get('prenom'))} — {_safe_str(company.get('representant_qualite'), 'Gérant')})"
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_declaration_honneur_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
) -> bytes:
    """Generates a Decree 2-22-431 compliant Déclaration sur l'Honneur (.docx)."""
    doc = Document()
    _add_company_header(doc, company, "DÉCLARATION SUR L'HONNEUR")
    doc.add_paragraph("(Établie conformément au Décret n° 2-22-431 du 8 mars 2023 relatif aux marchés publics)")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    full_name = f"{_safe_str(company.get('prenom'), 'Prénom')} {_safe_str(company.get('nom'), 'NOM')}".strip()
    doc.add_paragraph(
        f"Je soussigné(e) : {full_name}, agissant en qualité de {_safe_str(company.get('representant_qualite'), 'Gérant')}, "
        f"titulaire de la C.I.N n° {_safe_str(company.get('representant_cin'))}, au nom et pour le compte de la société "
        f"{_safe_str(company.get('raison_social'))}, au capital de {_safe_str(company.get('capital_mad'), '[À COMPLÉTER]')}, "
        f"inscrite au Registre de Commerce de {_safe_str(company.get('rc_ville'), 'Casablanca')} sous le n° {_safe_str(company.get('rc'))}, "
        f"affiliée à la C.N.S.S sous le n° {_safe_str(company.get('cnss'))}, Taxe Professionnelle n° {_safe_str(company.get('patente'))}, "
        f"I.F n° {_safe_str(company.get('identifiant_fiscal'))}, ICE n° {_safe_str(company.get('ice'))}, "
        f"faisant élection de domicile à {_safe_str(company.get('adresse'))} ({_safe_str(company.get('ville'), 'Maroc')})."
    )

    doc.add_paragraph("Déclare sur l'honneur :", style="Heading 2")
    clauses = [
        "1. M'engager à couvrir, dans les limites et conditions fixées dans le cahier des charges, par une police d'assurance les risques découlant de mon activité professionnelle ;",
        "2. Remplir les conditions requises par l'article 27 du décret n° 2-22-431 précité ;",
        "3. Être en situation fiscale régulière et avoir souscrit mes déclarations et réglé les sommes exigibles auprès de l'administration fiscale et de la CNSS ;",
        "4. Ne pas être en état de liquidation judiciaire ou de redressement judiciaire (sauf autorisation spéciale de l'autorité judiciaire compétente) ;",
        "5. Ne pas être représenté par la même personne ou participer dans plus d'une offre au titre d'un même lot dans la présente consultation ;",
        "6. Certifier l'exactitude des renseignements contenus dans la présente déclaration sur l'honneur et dans les pièces fournies dans mon dossier de candidature.",
    ]
    for c in clauses:
        doc.add_paragraph(c)

    doc.add_paragraph(
        f"\nFait à {_safe_str(company.get('ville'), 'Casablanca')}, le {datetime.now().strftime('%d/%m/%Y')}\n"
        "Signature et cachet du soumissionnaire :"
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_acte_engagement_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
) -> bytes:
    """Generates a formal Moroccan Acte d'Engagement (.docx) synced with prepared Devis totals."""
    doc = Document()
    _add_company_header(doc, company, "ACTE D'ENGAGEMENT")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    fin = normalize_financials(list(prep.get("sourcing_items") or []))
    ttc = fin["total_sell_ttc"]
    ht = fin["total_sell_ht"]
    tva_mad = round(ttc - ht, 2)
    full_name = f"{_safe_str(company.get('prenom'), 'Prénom')} {_safe_str(company.get('nom'), 'NOM')}".strip()

    doc.add_paragraph(
        f"A) Partie réservée à l'Administration : Consultation {_safe_str(getattr(tender, 'reference', None))} "
        f"pour le compte de {_buyer_name(tender)}."
    )
    doc.add_paragraph(
        f"B) Partie réservée au Concurrent :\n"
        f"Je soussigné(e) {full_name}, agissant en qualité de {_safe_str(company.get('representant_qualite'), 'Gérant')} "
        f"de la société {_safe_str(company.get('raison_social'))} (ICE : {_safe_str(company.get('ice'))}, RC : {_safe_str(company.get('rc'))}, "
        f"CNSS : {_safe_str(company.get('cnss'))}, Patente : {_safe_str(company.get('patente'))})."
    )
    doc.add_paragraph(
        f"Après avoir pris connaissance du dossier de consultation (CPS / RC / BPDE), je m'engage à exécuter les prestations "
        f"objet de la présente consultation conformément aux clauses techniques et administratives, moyennant les prix unitaires "
        f"arrêtés au Bordereau des Prix - Détail Estimatif pour un montant total de :\n\n"
        f"- Montant Hors Taxes (HT) : {ht:,.2f} DH\n"
        f"- Montant T.V.A : {tva_mad:,.2f} DH\n"
        f"- Montant Total Toutes Taxes Comprises (TTC) : {ttc:,.2f} DH\n"
        f"- Soit en lettres : {amount_to_french_words(ttc)}."
    )
    doc.add_paragraph(
        f"L'Administration se libérera des sommes dues par virement au compte bancaire RIB n° {_safe_str(company.get('rib'))}."
    )
    doc.add_paragraph(
        f"Fait à {_safe_str(company.get('ville'), 'Casablanca')}, le {datetime.now().strftime('%d/%m/%Y')}\n"
        "Signature et cachet (Mention manuscrite « Lu et accepté ») :"
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_dossier_technique_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
) -> bytes:
    """Generates Dossier Technique (Méthodologie, Alignement Moyens Humains/CVs & Matériel)."""
    doc = Document()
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
            mode_lbl = {"internal": "Équipe interne", "sourced": "Consultant sourcé", "freelance_to_find": "À finaliser"}.get(
                cv.get("source_mode") or "", ""
            )
            r[3].text = f"{cv.get('candidate_name') or '[À désigner]'}\n({mode_lbl})"
            r[4].text = "Oui" if cv.get("cv_ready") else "En cours"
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
            r[3].text = "Parc propre" if eq.get("source_mode") == "owned" else (eq.get("supplier_name") or "Mobilisé / Location")
    else:
        doc.add_paragraph("Moyens logistiques et outillages standards de l'entreprise mobilisés.")

    items = prep.get("sourcing_items") or []
    doc.add_heading(f"4. Conformité des Prestations & Matériels à Fournir ({len(items)})", level=2)
    if items:
        t_it = doc.add_table(rows=1, cols=4)
        t_it.style = "Table Grid"
        for i, h in enumerate(["N°", "Désignation", "Spécifications CPS / Marque proposée", "Qté / Unité"]):
            t_it.rows[0].cells[i].text = h
        for idx, it in enumerate(items, start=1):
            r = t_it.add_row().cells
            r[0].text = str(it.get("item_order") or idx)
            r[1].text = str(it.get("designation") or "")
            r[2].text = f"{it.get('specs') or 'Conforme aux prescriptions'}\n{it.get('notes') or ''}".strip()
            r[3].text = f"{it.get('quantity') or 1} {it.get('unit') or 'U'}"

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_rfq_fournisseur_docx(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    item_id: Optional[str] = None,
) -> bytes:
    """Generates a Supplier RFQ (Demande de Prix) document to request quotes cleanly."""
    doc = Document()
    _add_company_header(doc, company, "DEMANDE DE PRIX / DEVIS FOURNISSEUR (RFQ)")

    items = list(prep.get("sourcing_items") or [])
    if item_id:
        filtered = [it for it in items if it.get("id") == item_id]
        if filtered:
            items = filtered

    doc.add_paragraph(
        f"Objet : Consultation d'achat urgente (Réf. interne #{getattr(tender, 'portal_id', '')} — "
        f"Livraison prévue : {_safe_str(getattr(tender, 'execution_location', None), 'Maroc')})\n"
        "Merci de nous transmettre votre meilleure offre de prix HT/TTC, fiche technique constructeur, "
        "délai de disponibilité et conditions de garantie dans les plus brefs délais."
    )

    tbl = doc.add_table(rows=1, cols=5)
    tbl.style = "Table Grid"
    for i, h in enumerate(["N°", "Article / Désignation", "Spécifications Techniques Exigées", "Unité", "Quantité"]):
        tbl.rows[0].cells[i].text = h

    for idx, it in enumerate(items, start=1):
        r = tbl.add_row().cells
        r[0].text = str(idx)
        r[1].text = str(it.get("designation") or "")
        r[2].text = str(it.get("specs") or "Voir cahier des charges")
        r[3].text = str(it.get("unit") or "U")
        r[4].text = str(it.get("quantity") or 1)

    doc.add_paragraph(
        f"\nRéponse souhaitée par e-mail à : {_safe_str(company.get('email'))} | Tél : {_safe_str(company.get('tel'))}."
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_complete_bid_pack_zip(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
) -> bytes:
    """Bundles all generated bid documents + checklist readiness report into a single .zip archive."""
    pid = getattr(tender, "portal_id", 0)
    readiness = compute_readiness(prep, company)

    checklist_lines = [
        f"# DOSSIER DE PRÉPARATION #{pid} — {getattr(tender, 'reference', '')}",
        f"Objet : {getattr(tender, 'title', '')}",
        f"Confiance avant dépôt : {readiness['confidence_pct']}% ({'PRÊT' if readiness['is_ready_to_submit'] else 'INCOMPLET'})",
        f"Total Chiffré HT : {readiness['financials']['total_sell_ht']:,.2f} DH | TTC : {readiness['financials']['total_sell_ttc']:,.2f} DH",
        "",
        "## CHECKLIST",
    ]
    for c in prep.get("checklist") or []:
        box = "x" if c.get("status") == "done" else " "
        blk = " [BLOQUANT]" if c.get("blocking") else ""
        checklist_lines.append(f"- [{box}] ({c.get('category', '').upper()}){blk} {c.get('title')}")
    if readiness["blockers"]:
        checklist_lines.append("\n## POINTS BLOQUANTS RESTANTS")
        for b in readiness["blockers"]:
            checklist_lines.append(f"- ⚠️ {b}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"00_CHECKLIST_DOSSIER_{pid}.md", "\n".join(checklist_lines).encode("utf-8"))
        zf.writestr(f"01_DEVIS_BORDEREAU_{pid}.xlsx", generate_devis_xlsx(tender, prep, company))
        zf.writestr(f"02_DEVIS_OFFICIEL_{pid}.docx", generate_devis_docx(tender, prep, company))
        zf.writestr(f"03_DECLARATION_HONNEUR_{pid}.docx", generate_declaration_honneur_docx(tender, prep, company))
        zf.writestr(f"04_ACTE_ENGAGEMENT_{pid}.docx", generate_acte_engagement_docx(tender, prep, company))
        zf.writestr(f"05_DOSSIER_TECHNIQUE_CVS_MATERIEL_{pid}.docx", generate_dossier_technique_docx(tender, prep, company))
        zf.writestr(f"06_DEMANDE_PRIX_FOURNISSEURS_{pid}.docx", generate_rfq_fournisseur_docx(tender, prep, company))

    return buf.getvalue()
