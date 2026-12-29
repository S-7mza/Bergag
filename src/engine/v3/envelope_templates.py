"""Standalone individual-file DOCX/XLSX/ZIP templates aligned with Arrêté 1692-23 Art. 12.

Each function produces ONE clean, self-contained file matching a single electronic envelope slot
(never merging distinct Offre Technique pieces or mixing internal costing into submission folders).
"""

from __future__ import annotations

import io
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.shared import Pt, RGBColor
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from src.engine.doc_generator import (
    _add_company_header,
    _apply_docx_draft_watermark,
    _autosize_xlsx_sheet,
    _buyer_name,
    _safe_str,
    _scrub_docx_metadata,
    _scrub_xlsx_metadata,
    _tender_summary_block,
    generate_acte_engagement_docx,
    generate_declaration_honneur_docx,
    generate_devis_docx,
    generate_devis_xlsx,
)
from src.engine.bid_prep import normalize_financials, resolve_authoritative_bpde_items
from src.engine.money import amount_to_french_words, format_mad


_HEADER_FILL = PatternFill("solid", fgColor="1E293B")
_SUBHEADER_FILL = PatternFill("solid", fgColor="E2E8F0")
_HEADER_FONT = Font(color="FFFFFF", bold=True, size=10)
_BOLD_FONT = Font(bold=True, size=10)


def _save_docx(doc: Document) -> bytes:
    _scrub_docx_metadata(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _save_xlsx(wb: Workbook) -> bytes:
    _scrub_xlsx_metadata(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _style_table_header(row_cells: Any, headers: List[str]) -> None:
    for idx, text in enumerate(headers):
        cell = row_cells[idx]
        cell.text = text
        for p in cell.paragraphs:
            for r in p.runs:
                r.bold = True
                r.font.size = Pt(9.5)
                r.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)


def _add_signature_box(doc: Document, company: Dict[str, Any], label: str = "Signature électronique & cachet du concurrent") -> None:
    doc.add_paragraph("")
    t = doc.add_table(rows=2, cols=2)
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    ville = _safe_str(company.get("ville"), "Casablanca")
    _style_table_header(t.rows[0].cells, [f"Fait à {ville}, le {datetime.now().strftime('%d/%m/%Y')}", label])
    t.rows[1].cells[0].text = (
        f"Nom & qualité : {_safe_str(company.get('prenom'), '')} {_safe_str(company.get('nom'), '[À COMPLÉTER]')}\n"
        f"Qualité : {_safe_str(company.get('representant_qualite'), 'Gérant')}"
    ).strip()
    t.rows[1].cells[1].text = "Mention : « Lu et accepté »\n\n\nSignature / Cachet :"


def _get_bpde_lines(prep: Dict[str, Any]) -> List[Dict[str, Any]]:
    return resolve_authoritative_bpde_items(prep)


def _ref_slug(tender: Any) -> str:
    raw = str(getattr(tender, "reference", None) or getattr(tender, "portal_id", "AO"))
    out = "".join(c if c.isalnum() or c in ("-", "_") else "-" for c in raw).strip("-")
    return (out or str(getattr(tender, "portal_id", "AO")))[:40]


# ---------------------------------------------------------------------------
# 0. Bordereau récapitulatif / État des pièces par enveloppe (Arrêté 1692-23)
# ---------------------------------------------------------------------------
def generate_etat_pieces_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "ÉTAT DES PIÈCES & CHECKLIST DE DÉPÔT ÉLECTRONIQUE")
    doc.add_paragraph("Conforme à l'Arrêté n° 1692-23 (Arts. 6, 12, 13) — Une pièce = Un fichier signé électroniquement.")
    _tender_summary_block(doc, tender)
    doc.add_paragraph("")

    rows_data = [
        ("Enveloppe 1 · Admin", "Pouvoirs / Statuts / Procuration", "Coffre / À vérifier", "01_Env1_Pouvoirs.pdf"),
        ("Enveloppe 1 · Admin", "Déclaration sur l'honneur (Modèle 9-1)", "À générer & signer", "01_Env1_Declaration_Honneur.pdf"),
        ("Enveloppe 1 · Admin", "Cautionnement provisoire (Portail e-caution)", "Externe (Banque/Portail)", "Récépissé dématérialisé portail"),
        ("Enveloppe 1 · Tech", "Dossier technique & attestations de référence", "Coffre + Note", "01_Env1_Dossier_Technique_Refs.pdf"),
        ("Enveloppe 1 · Tech", "CPS & RC paraphés et signés « Lu et accepté »", "Version finale + additifs", "01_Env1_CPS_Signe.pdf / RC_Signe.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 1 : Démarche & méthodologie détaillées", "À générer & adapter", "02_Env2_Piece1_Methodologie.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 2 : Planning détaillé & livrables", "À générer & adapter", "02_Env2_Piece2_Planning.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 3 : Note sur les références similaires", "À générer & adapter", "02_Env2_Piece3_References.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 4 : Copies certifiées des diplômes", "Coffre RH", "02_Env2_Piece4_Diplomes.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 5 : Liste récapitulative & CV signés", "À générer & faire signer", "02_Env2_Piece5_CVs_Signes.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 6 : Certifications & matrice vérifiable", "Coffre RH + Matrice", "02_Env2_Piece6_Certifications.pdf"),
        ("Enveloppe 2 · Offre Tech", "Pièce 7 : Attestation éditeur / OEM (si exigée)", "Externe (Éditeur)", "02_Env2_Piece7_Attestation_Editeur.pdf"),
        ("Enveloppe 3 · Financière", "Acte d'engagement (chiffres & lettres)", "À générer & signer", "03_Env3_Acte_Engagement.pdf"),
        ("Enveloppe 3 · Financière", "BPDE / Devis chiffré conforme", "À générer & signer", "03_Env3_BPDE.pdf"),
    ]
    tbl = doc.add_table(rows=1, cols=4)
    tbl.style = "Table Grid"
    _style_table_header(tbl.rows[0].cells, ["Enveloppe", "Pièce", "Origine / Action", "Nom recommandé"])
    for env_l, piece, orig, fname in rows_data:
        rc = tbl.add_row().cells
        rc[0].text, rc[1].text, rc[2].text, rc[3].text = env_l, piece, orig, fname

    _add_signature_box(doc, company)
    return _save_docx(doc)


# ---------------------------------------------------------------------------
# 1. Offre Technique — Pièce 1 : Démarche & Méthodologie (autonome)
# ---------------------------------------------------------------------------
def generate_tech_methodologie_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "OFFRE TECHNIQUE — PIÈCE 1 : DÉMARCHE & MÉTHODOLOGIE")
    _tender_summary_block(doc, tender)
    meta = prep.get("analysis_meta") or {}

    sections = [
        ("1. Compréhension du besoin et des objectifs du Maître d'Ouvrage",
         f"À compléter selon les articles techniques du CPS pour : {_safe_str(getattr(tender, 'title', None))}."),
        ("2. Périmètre & prise en compte de toutes les exigences du CPS",
         "Lister chaque exigence fonctionnelle, technique, de sécurité, de performance et d'hébergement prévue au CPS."),
        ("3. Organisation projet, gouvernance et pilotage",
         "Comité de pilotage, comité technique, fréquence des réunions, interlocuteur unique (Chef de projet), gestion des risques."),
        ("4. Méthodologie d'exécution et description des livrables",
         str(meta.get("methodology_note") or "Phasage détaillé : Cadrage → Conception/Maquettes → Réalisation/Intégration → Recette → Mise en production → Accompagnement.")),
        ("5. Stratégie de tests, recette et assurance qualité",
         "Tests unitaires, intégration, sécurité, charge, cahier de recette, levée des anomalies et délais de validation MO."),
        ("6. Accompagnement, formation, transfert de compétences et support",
         str(meta.get("sav_note") or "Sessions de formation administrateurs/utilisateurs, documentation technique & manuels, garantie et assistance post-MEP.")),
        ("7. Dispositif d'assistance éditeur & moyens mis en œuvre",
         "Décrire le support éditeur officiel, l'outillage (gestion de code, ticketing, CI/CD, tests) et la sécurité des données."),
    ]
    for title_s, body in sections:
        doc.add_heading(title_s, level=2)
        doc.add_paragraph(body)

    _add_signature_box(doc, company)
    return _save_docx(doc)


# ---------------------------------------------------------------------------
# 2. Offre Technique — Pièce 2 : Planning de réalisation (XLSX autonome)
# ---------------------------------------------------------------------------
def generate_tech_planning_xlsx(tender: Any, prep: Dict[str, Any], company: Dict[str, Any]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Planning_Livrables"
    ws.append([f"OFFRE TECHNIQUE — PIÈCE 2 : PLANNING DE RÉALISATION — {_safe_str(getattr(tender, 'reference', None))}"])
    ws.append([f"Objet : {_safe_str(getattr(tender, 'title', None))}"])
    ws.append([f"Entreprise : {_safe_str(company.get('raison_social'))}"])
    ws.append([])
    headers = ["Phase", "Tâche / Activité", "Livrable attendu", "Profils mobilisés", "Semaine début", "Semaine fin", "Durée (sem.)", "Jalon validation MO"]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=5, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    default_rows = [
        ("Phase 1 · Cadrage", "Réunion de lancement & analyse de l'existant", "PV lancement + Spécifications fonctionnelles & techniques", "Chef de projet, Architecte", "S1", "S3", 3, "Validation MO (5 j ouvrables)"),
        ("Phase 2 · Conception", "Architecture technique, UX/UI & maquettes", "DAT + Charte graphique / Maquettes validées", "Architecte, UX, Infographiste", "S4", "S6", 3, "Validation MO"),
        ("Phase 3 · Réalisation", "Développement, intégration & paramétrage", "Versions alpha/bêta + Codes sources", "Développeurs, Expert solution, DevOps", "S7", "S16", 10, "Démonstrations itératives"),
        ("Phase 4 · Recette", "Tests fonctionnels, sécurité & charge", "Cahier de recette + PV de tests", "Testeurs, DevOps, Chef de projet", "S17", "S20", 4, "PV recette provisoire"),
        ("Phase 5 · Déploiement", "Mise en production, formation & transfert", "Guides utilisateurs/admin + PV MEP", "Chef de projet, DevOps, Formateur", "S21", "S24", 4, "Mise en service"),
        ("Phase 6 · Accompagnement", "Support post-MEP & garantie", "Rapport d'assistance / suivi anomalies", "Expert solution, Développeurs", "Post-MEP", "Fin garantie", "-", "Réception définitive"),
    ]
    for r in default_rows:
        ws.append(list(r))
    _autosize_xlsx_sheet(
        ws,
        header_row=5,
        last_data_row=5 + len(default_rows),
        last_row=5 + len(default_rows),
        ncols=len(headers),
    )
    return _save_xlsx(wb)


# ---------------------------------------------------------------------------
# 3. Offre Technique — Pièce 3 : Note sur les Références Similaires (9 champs RC)
# ---------------------------------------------------------------------------
def generate_tech_references_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "OFFRE TECHNIQUE — PIÈCE 3 : NOTE SUR LES RÉFÉRENCES SIMILAIRES")
    _tender_summary_block(doc, tender)
    doc.add_paragraph(
        "Présenter uniquement des références vérifiables accompagnées de leurs attestations de bonne exécution. "
        "Contrôler les seuils exacts du RC (nombre minimal, montant individuel, montant cumulé et année de début)."
    )
    refs = list((prep.get("analysis_meta") or {}).get("company_references") or [])
    headers = ["Client & Coordonnées", "Année", "Objet", "Montant (DH TTC)", "Nature & Fonctionnalités", "Technologies", "Durée", "Attestation jointe"]
    tbl = doc.add_table(rows=1, cols=len(headers))
    tbl.style = "Table Grid"
    _style_table_header(tbl.rows[0].cells, headers)
    if refs:
        for ref in refs:
            c = tbl.add_row().cells
            c[0].text = str(ref.get("client") or "")
            c[1].text = str(ref.get("year") or "")
            c[2].text = str(ref.get("object") or "")
            c[3].text = str(ref.get("amount") or "")
            c[4].text = str(ref.get("features") or ref.get("object") or "")
            c[5].text = str(ref.get("tech") or "[À COMPLÉTER]")
            c[6].text = str(ref.get("duration") or "[À COMPLÉTER]")
            c[7].text = str(ref.get("proof") or "Oui — jointe")
    else:
        for idx in range(1, 4):
            c = tbl.add_row().cells
            c[0].text = f"[Client #{idx} + Tél/Email]"
            c[1].text = "[Année]"
            c[2].text = "[Objet exact du marché]"
            c[3].text = "[Montant DH]"
            c[4].text = "[Nature & modules]"
            c[5].text = "[Stack technique]"
            c[6].text = "[Durée mois]"
            c[7].text = "☐ Oui / ☐ Non"
    _add_signature_box(doc, company)
    return _save_docx(doc)


# ---------------------------------------------------------------------------
# 4. Offre Technique — Pièce 5 : Liste Récapitulative & Fiches CV Signables
# ---------------------------------------------------------------------------
def generate_tech_cvs_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "OFFRE TECHNIQUE — PIÈCE 5 : RESSOURCES MOBILISÉES & CV SIGNÉS")
    _tender_summary_block(doc, tender)

    doc.add_heading("1. Liste récapitulative des ressources proposées", level=2)
    cvs = list(prep.get("profiles_needed") or [])
    tbl = doc.add_table(rows=1, cols=6)
    tbl.style = "Table Grid"
    _style_table_header(tbl.rows[0].cells, ["N°", "Nom & Prénom", "Profil affecté", "Diplôme", "Exp. (ans)", "CV & Diplôme signés"])
    if cvs:
        for idx, cv in enumerate(cvs, start=1):
            c = tbl.add_row().cells
            c[0].text = str(idx)
            c[1].text = str(cv.get("candidate_name") or "[Nom Prénom]")
            c[2].text = str(cv.get("role") or "")
            c[3].text = str(cv.get("diploma") or "")
            c[4].text = str(cv.get("min_years") or "")
            c[5].text = "☐ Signé / ☐ Certifié"
    else:
        for idx in range(1, 5):
            c = tbl.add_row().cells
            c[0].text = str(idx)
            c[1].text = "[Nom Prénom]"
            c[2].text = "[Rôle exigé au RC]"
            c[3].text = "[Diplôme]"
            c[4].text = "[Ans]"
            c[5].text = "☐ Signé / ☐ Certifié"

    doc.add_heading("2. Modèle de fiche CV normalisée (dupliquer par intervenant)", level=2)
    f_tbl = doc.add_table(rows=4, cols=2)
    f_tbl.style = "Table Grid"
    f_tbl.rows[0].cells[0].text = "Nom & Prénom : [À COMPLÉTER]"
    f_tbl.rows[0].cells[1].text = "Profil affecté : [À COMPLÉTER]"
    f_tbl.rows[1].cells[0].text = "Diplôme / École / Année : [À COMPLÉTER]"
    f_tbl.rows[1].cells[1].text = "Total années d'expérience : [À COMPLÉTER]"
    f_tbl.rows[2].cells[0].text = "Certifications vérifiables : [À COMPLÉTER]"
    f_tbl.rows[2].cells[1].text = "Langues : [Français / Arabe / Anglais]"
    f_tbl.rows[3].cells[0].text = "Signature de l'intéressé(e) :\n\n\n"
    f_tbl.rows[3].cells[1].text = "Signature & cachet de l'entreprise :\n\n\n"

    doc.add_paragraph("Expériences pertinentes (du plus récent au plus ancien) :")
    e_tbl = doc.add_table(rows=2, cols=5)
    e_tbl.style = "Table Grid"
    _style_table_header(e_tbl.rows[0].cells, ["Date début", "Date fin", "Client / Projet", "Tâches exécutées", "Technologies"])
    for c in e_tbl.rows[1].cells:
        c.text = "[À COMPLÉTER]"
    return _save_docx(doc)


# ---------------------------------------------------------------------------
# 5. Offre Technique — Pièce 6 : Matrice des Certifications Vérifiables (XLSX)
# ---------------------------------------------------------------------------
def generate_tech_certifs_xlsx(tender: Any, prep: Dict[str, Any], company: Dict[str, Any]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Matrice_Certifications"
    ws.append([f"OFFRE TECHNIQUE — PIÈCE 6 : MATRICE DES CERTIFICATIONS — {_safe_str(getattr(tender, 'reference', None))}"])
    ws.append([f"Entreprise : {_safe_str(company.get('raison_social'))}"])
    ws.append([])
    headers = ["Nom de la ressource", "Profil affecté", "Technologie / Certification", "Organisme éditeur officiel", "N° Certificat / Lien vérifiable", "Date expiration", "PDF joint ?"]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=4, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="center", wrap_text=True)
    for _ in range(5):
        ws.append(["[À COMPLÉTER]", "[Profil]", "[Ex. PMP / AWS / Java / Solution]", "[Éditeur officiel]", "[URL de vérification]", "[AAAA-MM-JJ]", "Oui / Non"])
    _autosize_xlsx_sheet(
        ws,
        header_row=4,
        last_data_row=9,
        last_row=9,
        ncols=len(headers),
    )
    return _save_xlsx(wb)


# ---------------------------------------------------------------------------
# 6. Demandes & Post-Attribution / Exécution
# ---------------------------------------------------------------------------
def generate_demande_eclaircissements_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "DEMANDE D'ÉCLAIRCISSEMENTS (ARTICLE 5 RC / ART. 22 DÉCRET 2-22-431)")
    _tender_summary_block(doc, tender)
    doc.add_paragraph(
        f"À l'attention de Monsieur/Madame le Directeur / Responsable des Marchés — {_buyer_name(tender)}\n\n"
        "Objet : Demande de précisions relatives au dossier d'appel d'offres.\n\n"
        "Dans le cadre de l'étude du dossier de consultation cité en référence, nous vous prions de bien vouloir "
        "nous apporter des éclaircissements sur les points suivants :"
    )
    tbl = doc.add_table(rows=3, cols=3)
    tbl.style = "Table Grid"
    _style_table_header(tbl.rows[0].cells, ["Référence (Document / Article)", "Question précise", "Impact (Technique / Prix)"])
    for r in (1, 2):
        tbl.rows[r].cells[0].text = "[Ex. CPS Art. ... / BPDE Prix n°...]"
        tbl.rows[r].cells[1].text = "[Formuler la question]"
        tbl.rows[r].cells[2].text = "[Préciser]"
    _add_signature_box(doc, company, "Signature du représentant")
    return _save_docx(doc)


def generate_engagement_confidentialite_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "ENGAGEMENT DE CONFIDENTIALITÉ & NON-DIVULGATION")
    _tender_summary_block(doc, tender)
    doc.add_paragraph(
        f"Je soussigné(e) {_safe_str(company.get('prenom'), '')} {_safe_str(company.get('nom'), '[NOM PRÉNOM]')}, "
        f"agissant en qualité de {_safe_str(company.get('representant_qualite'), 'Gérant')} de la société "
        f"{_safe_str(company.get('raison_social'))} (ICE : {_safe_str(company.get('ice'))}, RC : {_safe_str(company.get('rc'))}), "
        f"m'engage expressément envers {_buyer_name(tender)} à :\n"
        "1. Respecter strictement la confidentialité de toutes les informations, données, accès et documents portés à ma connaissance dans le cadre du marché ;\n"
        "2. Ne divulguer aucune donnée sensible à des tiers sans autorisation écrite préalable du Maître d'Ouvrage ;\n"
        "3. M'interdire tout stockage ou sauvegarde de données sensibles de l'Administration sur des plateformes cloud non autorisées ;\n"
        "4. Restituer ou détruire de manière sécurisée les supports confidentiels dès l'achèvement des prestations ;\n"
        "5. Faire respecter le présent engagement par l'ensemble de mes collaborateurs et sous-traitants autorisés."
    )
    _add_signature_box(doc, company)
    return _save_docx(doc)


def generate_caution_definitive_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "DEMANDE DE CAUTIONNEMENT DÉFINITIF (3%) & MAINLEVÉE")
    _tender_summary_block(doc, tender)
    items = _get_bpde_lines(prep)
    fin = normalize_financials(items, analysis_meta=prep.get("analysis_meta"))
    ttc = float(fin.get("total_sell_ttc") or 0.0)
    caut_def = round(ttc * 0.03, 2) if ttc > 0 else 0.0
    doc.add_paragraph(
        f"À l'attention de : {_safe_str(company.get('banque_nom'), '[NOM DE LA BANQUE]')} — Agence {_safe_str(company.get('banque_agence'), '[AGENCE]')}\n\n"
        f"Objet : Émission du cautionnement définitif (3%) et demande de mainlevée de la caution provisoire.\n\n"
        f"Suite à l'attribution du marché visé en référence au profit de {_safe_str(company.get('raison_social'))}, "
        f"nous vous prions de bien vouloir émettre :\n"
        f"• Le cautionnement définitif à hauteur de 3% du montant initial TTC du marché"
        + (f", soit {format_mad(caut_def)} (base TTC : {format_mad(ttc)})." if caut_def > 0 else " : [MONTANT EXACT À COMPLÉTER].")
        + "\n• La mainlevée de la caution provisoire émise au titre de ce même appel d'offres.\n"
        f"Bénéficiaire : {_buyer_name(tender)}\n"
        f"Compte à débiter (RIB) : {_safe_str(company.get('rib'))}"
    )
    _add_signature_box(doc, company, "Cachet & signature autorisée")
    return _save_docx(doc)


def generate_assurance_execution_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "DEMANDE D'ATTESTATIONS D'ASSURANCES D'EXÉCUTION")
    _tender_summary_block(doc, tender)
    doc.add_paragraph(
        "À l'attention de notre courtier / compagnie d'assurances :\n\n"
        "Merci de nous délivrer les attestations d'assurances exigées au CPS (Accidents du Travail, "
        "Responsabilité Civile Professionnelle / Exploitation, et TRC/Véhicules le cas échéant) mentionnant :\n"
        f"• L'objet exact du marché : {_safe_str(getattr(tender, 'title', None))}\n"
        f"• Le Maître d'Ouvrage : {_buyer_name(tender)}\n"
        "• La durée de validité couvrant toute la période d'exécution et de garantie."
    )
    _add_signature_box(doc, company, "Signature")
    return _save_docx(doc)


def generate_bon_livraison_xlsx(tender: Any, prep: Dict[str, Any], company: Dict[str, Any]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Bon_de_Livraison"
    ws.append([f"BON DE LIVRAISON — {_safe_str(company.get('raison_social'))}"])
    ws.append([f"ICE : {_safe_str(company.get('ice'))} | RC : {_safe_str(company.get('rc'))} | IF : {_safe_str(company.get('identifiant_fiscal'))}"])
    ws.append([f"Client : {_buyer_name(tender)} | Réf. Marché / BC : {_safe_str(getattr(tender, 'reference', None))} | Date : {datetime.now().strftime('%d/%m/%Y')}"])
    ws.append([])
    headers = ["N° Prix", "Désignation exacte", "Unité", "Qté commandée", "Qté livrée", "Observations / Réserves"]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=5, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
    lines = _get_bpde_lines(prep)
    for idx, it in enumerate(lines, start=1):
        qty = it.get("quantity") if it.get("quantity") is not None else it.get("qty")
        ws.append([it.get("item_order") or it.get("ref") or idx, it.get("designation") or "", it.get("unit") or "U", qty or 1, qty or 1, ""])
    last_data_row = max(5, 5 + len(lines))
    ws.append([])
    ws.append(["Signature & cachet du fournisseur :", "", "", "Nom, qualité, date & cachet du réceptionnaire :", "", ""])
    _autosize_xlsx_sheet(
        ws,
        header_row=5,
        last_data_row=last_data_row,
        last_row=last_data_row,
        ncols=len(headers),
    )
    return _save_xlsx(wb)


def generate_facture_proforma_xlsx(tender: Any, prep: Dict[str, Any], company: Dict[str, Any]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Facture"
    ws.append([f"FACTURE N° [AAAA-001] — {_safe_str(company.get('raison_social'))}"])
    ws.append([f"Adresse : {_safe_str(company.get('adresse'))} ({_safe_str(company.get('ville'))})"])
    ws.append([f"ICE : {_safe_str(company.get('ice'))} | IF : {_safe_str(company.get('identifiant_fiscal'))} | RC : {_safe_str(company.get('rc'))} | CNSS : {_safe_str(company.get('cnss'))} | TP : {_safe_str(company.get('patente'))}"])
    ws.append([f"Client : {_buyer_name(tender)} | Marché / BC n° : {_safe_str(getattr(tender, 'reference', None))} | Date : {datetime.now().strftime('%d/%m/%Y')}"])
    ws.append([])
    headers = ["N° Prix", "Désignation", "Unité", "Qté", "PU HT (DH)", "TVA (%)", "Total HT (DH)"]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=6, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
    items = _get_bpde_lines(prep)
    fin = normalize_financials(items, analysis_meta=prep.get("analysis_meta"))
    computed = fin.get("computed_lines") or []
    row_num = 7
    for idx, it in enumerate(computed or items, start=1):
        qty = float(it.get("quantity") if it.get("quantity") is not None else 1)
        pu = float(it.get("effective_unit_sell_ht") or it.get("unit_sell_ht") or it.get("sell_price_ht") or it.get("sell_unit_ht") or 0)
        tva = float(it.get("tva_rate") if it.get("tva_rate") is not None else 20)
        ws.append([it.get("item_order") or idx, it.get("designation") or "", it.get("unit") or "U", qty, pu, tva, f"=D{row_num}*E{row_num}"])
        ws.cell(row=row_num, column=5).number_format = "#,##0.00"
        ws.cell(row=row_num, column=7).number_format = "#,##0.00"
        row_num += 1
    last_data_row = max(6, row_num - 1)
    ws.append([])
    ht_row = row_num + 1
    tva_row = row_num + 2
    ttc_row = row_num + 3
    ws.append(["", "", "", "", "", "Total HT", fin["total_sell_ht"]])
    ws.append(["", "", "", "", "", "Total TVA", fin["total_tva_mad"]])
    ws.append(["", "", "", "", "", "TOTAL TTC", fin["total_sell_ttc"]])
    for r_tot in (ht_row, tva_row, ttc_row):
        ws.cell(row=r_tot, column=6).font = _BOLD_FONT
        ws.cell(row=r_tot, column=7).font = _BOLD_FONT
        ws.cell(row=r_tot, column=7).number_format = "#,##0.00"
    ws.append([f"Arrêtée la présente facture à la somme de : {amount_to_french_words(fin['total_sell_ttc'])}."])
    ws.append([f"Règlement par virement au RIB : {_safe_str(company.get('rib'))} ({_safe_str(company.get('banque_nom'))})"])
    _autosize_xlsx_sheet(
        ws,
        header_row=6,
        last_data_row=last_data_row,
        last_row=ttc_row,
        ncols=len(headers),
        formula_width_hints={7: 14},
    )
    return _save_xlsx(wb)


def generate_pv_reception_docx(
    tender: Any, prep: Dict[str, Any], company: Dict[str, Any], final: bool = False
) -> bytes:
    doc = Document()
    _apply_docx_draft_watermark(doc, final)
    _add_company_header(doc, company, "PROJET DE PV DE RÉCEPTION / ATTESTATION DE SERVICE FAIT")
    _tender_summary_block(doc, tender)
    doc.add_paragraph(
        f"Nature : ☐ Réception provisoire   ☐ Réception définitive   ☐ Attestation de service fait\n"
        f"Date : {datetime.now().strftime('%d/%m/%Y')}\n"
        f"Titulaire : {_safe_str(company.get('raison_social'))} (ICE : {_safe_str(company.get('ice'))})\n"
        f"Maître d'Ouvrage : {_buyer_name(tender)}\n\n"
        "Les soussignés attestent que les prestations / fournitures prévues au marché susvisé ont été exécutées et livrées :\n"
        "☐ Sans réserve et conformément au CPS/BC.\n"
        "☐ Avec les réserves ci-après : ________________________________________\n"
        "Date de départ du délai de garantie (si applicable) : ___ / ___ / ______"
    )
    tbl = doc.add_table(rows=2, cols=2)
    tbl.style = "Table Grid"
    _style_table_header(tbl.rows[0].cells, ["Pour le Titulaire (Signature & cachet)", "Pour le Maître d'Ouvrage / Commission"])
    tbl.rows[1].cells[0].text = "\n\n\n"
    tbl.rows[1].cells[1].text = "\n\n\n"
    return _save_docx(doc)


# ---------------------------------------------------------------------------
# 7. Structured ZIP Pack by Electronic Envelopes (Arrêté 1692-23 Art. 12)
# ---------------------------------------------------------------------------
def generate_envelope_pack_zip(
    tender: Any,
    prep: Dict[str, Any],
    company: Dict[str, Any],
    *,
    final: bool = False,
    vault_files: Optional[List[Dict[str, Any]]] = None,
    uploaded_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    compliance_manifest_md: Optional[str] = None,
) -> Tuple[str, bytes]:
    """Generate a clean ZIP organized into Enveloppe 1 / Enveloppe 2 / Enveloppe 3 / Post-Attribution folders,
    prioritizing user-uploaded modified/signed deliverables over raw generated templates and merging verified Vault PDFs."""
    slug = _ref_slug(tender)
    pid = getattr(tender, "portal_id", "AO")
    ov = uploaded_overrides or {}
    buf = io.BytesIO()

    def _write_or_override(zf_obj: zipfile.ZipFile, slot_code: str, folder: str, default_name: str, generator_fn) -> None:
        item = ov.get(slot_code)
        if item and isinstance(item.get("content"), (bytes, bytearray)) and item.get("filename"):
            ver = item.get("version") or 1
            zf_obj.writestr(f"{folder}/v{ver}_{item['filename']}", item["content"])
        else:
            zf_obj.writestr(f"{folder}/{default_name}", generator_fn())

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"00_Etat_des_Pieces_{slug}.docx", generate_etat_pieces_docx(tender, prep, company, final=final))
        if compliance_manifest_md:
            zf.writestr("00_MANIFESTE_CONFORMITE_COFFRE.md", compliance_manifest_md)
        # Enveloppe 1 : Admin & Technique
        _write_or_override(
            zf,
            "declaration_honneur",
            "01_Enveloppe_Admin_Tech",
            f"01_Declaration_Honneur_{slug}.docx",
            lambda: generate_declaration_honneur_docx(tender, prep, company, final=final),
        )
        zf.writestr(f"01_Enveloppe_Admin_Tech/02_Demande_Eclaircissements_Art5_{slug}.docx", generate_demande_eclaircissements_docx(tender, prep, company, final=final))
        # Enveloppe 2 : Offre Technique (1 file per piece!)
        _write_or_override(
            zf,
            "technical_offer",
            "02_Enveloppe_Offre_Technique",
            f"Piece1_Methodologie_{slug}.docx",
            lambda: generate_tech_methodologie_docx(tender, prep, company, final=final),
        )
        zf.writestr(f"02_Enveloppe_Offre_Technique/Piece2_Planning_{slug}.xlsx", generate_tech_planning_xlsx(tender, prep, company))
        zf.writestr(f"02_Enveloppe_Offre_Technique/Piece3_Note_References_{slug}.docx", generate_tech_references_docx(tender, prep, company, final=final))
        zf.writestr(f"02_Enveloppe_Offre_Technique/Piece5_Liste_CVs_{slug}.docx", generate_tech_cvs_docx(tender, prep, company, final=final))
        zf.writestr(f"02_Enveloppe_Offre_Technique/Piece6_Matrice_Certifications_{slug}.xlsx", generate_tech_certifs_xlsx(tender, prep, company))
        # Enveloppe 3 : Financière
        _write_or_override(
            zf,
            "acte_engagement",
            "03_Enveloppe_Offre_Financiere",
            f"Acte_Engagement_{slug}.docx",
            lambda: generate_acte_engagement_docx(tender, prep, company, final=final),
        )
        _write_or_override(
            zf,
            "bpde",
            "03_Enveloppe_Offre_Financiere",
            f"BPDE_Devis_{slug}.xlsx",
            lambda: generate_devis_xlsx(tender, prep, company, final=final),
        )
        _write_or_override(
            zf,
            "devis_bdc",
            "03_Enveloppe_Offre_Financiere",
            f"Devis_Officiel_{slug}.docx",
            lambda: generate_devis_docx(tender, prep, company, final=final),
        )
        # Post-attribution & Exécution
        zf.writestr(f"04_Apres_Attribution_Execution/Engagement_Confidentialite_{slug}.docx", generate_engagement_confidentialite_docx(tender, prep, company, final=final))
        zf.writestr(f"04_Apres_Attribution_Execution/Demande_Caution_Definitive_{slug}.docx", generate_caution_definitive_docx(tender, prep, company, final=final))
        zf.writestr(f"04_Apres_Attribution_Execution/Demande_Assurances_{slug}.docx", generate_assurance_execution_docx(tender, prep, company, final=final))
        zf.writestr(f"04_Apres_Attribution_Execution/Bon_de_Livraison_{slug}.xlsx", generate_bon_livraison_xlsx(tender, prep, company))
        zf.writestr(f"04_Apres_Attribution_Execution/Facture_Conforme_{slug}.xlsx", generate_facture_proforma_xlsx(tender, prep, company))
        zf.writestr(f"04_Apres_Attribution_Execution/PV_Reception_{slug}.docx", generate_pv_reception_docx(tender, prep, company, final=final))

        # Merge verified Vault PDFs into their target Arrêté 1692-23 envelopes
        for vf in (vault_files or []):
            vname = str(vf.get("name") or "").strip()
            vbytes = vf.get("content")
            if not vname or not isinstance(vbytes, (bytes, bytearray)):
                continue
            slot = vf.get("folder_slot") or "env1"
            if slot == "env2":
                zf.writestr(f"02_Enveloppe_Offre_Technique/Coffre/{vname}", vbytes)
            elif slot == "post_award":
                zf.writestr(f"04_Apres_Attribution_Execution/Coffre/{vname}", vbytes)
            else:
                zf.writestr(f"01_Enveloppe_Admin_Tech/Coffre/{vname}", vbytes)

        readme = (
            f"PACK PAR ENVELOPPES — Consultation #{pid} ({slug})\n"
            "==================================================\n"
            "Structure conforme à l'Arrêté n° 1692-23 (Arts. 6, 12, 13) :\n"
            "- 01_Enveloppe_Admin_Tech/ : modèles + pièces vérifiées du Coffre (Coffre/) — vérifiez CPS & RC signés et e-caution portail.\n"
            "- 02_Enveloppe_Offre_Technique/ : 1 fichier séparé par pièce + diplômes/références vérifiés du Coffre (Coffre/).\n"
            "- 03_Enveloppe_Offre_Financiere/ : vérifiez la parfaite cohérence HT/TVA/TTC (chiffres = lettres) avant signature électronique.\n"
            "- 04_Apres_Attribution_Execution/ : modèles + attestations fiscales/CNSS/RC (à NE PAS déposer avant attribution sauf mention RC).\n\n"
            "IMPORTANT : Convertissez chaque fichier final en PDF et signez-le INDIVIDUELLEMENT par certificat électronique qualifié.\n"
        )
        zf.writestr("00_LISEZ_MOI.txt", readme)

    return f"Pack_Enveloppes_1692-23_{pid}.zip", buf.getvalue()
