"""Missing-Document Preparation & Acquisition Assistant (Action-Mode Driven).

Strict anti-fabrication & zero-false-positive invariants:
- `online_guide`: Self-service portal / e-banking (Barid eSign, DGI SIMPL, CNSS Damancom,
  e-RC, Auto-Entrepreneur, RIB) -> shows step-by-step guide + official portal link.
  NEVER offers a generic Word request letter!
- `appointment_guide`: Physical visit / medical exam / technical inspection (NARSA, médecin
  du travail) -> shows visit guide + required documents. NEVER offers a Word request letter!
- `tender_workspace_link`: Tender-specific financial deliverable (Acte d'engagement, BPDE,
  Devis BDC) -> routes to `/dossier/{portal_id}/preparer`.
- `company_draft_docx`: Company-generated internal document with a real pre-filled template
  (`declaration_honneur`, `procuration_pouvoirs`, `convention_groupement`, `agent_carte_pro`),
  clearly marked BROUILLON requiring review & authorised signature.
- `targeted_request_docx`: Context-specific request to a third party (bank caution, past
  client technical reference, manufacturer OEM letter) with a dedicated template.
- `authority_dossier_guide`: Official authority dossier (BTP, BET, ONSSA, AMMPS, DGSSI, ANRT,
  Wilaya, etc.) -> primary focus is the procedure steps + supporting dossier checklist +
  official portal; an optional cover letter DOCX is offered only as a secondary helper.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import io
from typing import Any, Dict, List, Optional, Sequence
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.audit import record_doc_audit
from src.engine.compliance.taxonomy import (
    ACQUISITION_STATUSES,
    get_label_for_doc_type,
    load_moroccan_compliance_rules,
)
from src.models.documents_hub import (
    CompanyEntity,
    CompanyPersonnel,
    ComplianceRule,
    DocAcquisitionRequest,
)


ACTION_MODE_LABELS: Dict[str, str] = {
    "online_guide": "Démarche en ligne (guide + portail)",
    "appointment_guide": "Rendez-vous / visite physique",
    "authority_dossier_guide": "Dossier officiel auprès de l'autorité",
    "company_draft_docx": "Document interne à générer & signer",
    "targeted_request_docx": "Demande ciblée (banque / client / OEM)",
    "tender_workspace_link": "À préparer dans l'espace du marché",
}

WORKFLOW_PATH_LABELS: Dict[str, str] = {
    "A_generate": "Document interne entreprise",
    "B_authority": "Autorité publique / organisme officiel",
    "C_private_issuer": "Émetteur privé / prestataire qualifié",
    "D_internal_prep": "Préparation opérationnelle interne",
    "E_legal_review": "Vérification juridique requise",
}

DOCX_SUPPORTED_MODES = frozenset({
    "company_draft_docx",
    "targeted_request_docx",
    "authority_dossier_guide",
})


@lru_cache(maxsize=1)
def _rules_procedure_by_doc_type() -> Dict[str, Dict[str, Any]]:
    mapping: Dict[str, Dict[str, Any]] = {}
    for r in load_moroccan_compliance_rules():
        code = str(r.get("document_type_code") or "").strip()
        if code and code not in mapping:
            mapping[code] = dict(r.get("authority_procedure_json") or {})
    return mapping


def get_procedure_guidance(
    document_type_code: str,
    *,
    workflow_path: Optional[str] = None,
    rule_proc: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolves action_mode, steps, supporting_docs, portal_url, legal_note, and DOCX eligibility."""
    base = dict(_rules_procedure_by_doc_type().get(document_type_code) or {})
    if rule_proc:
        base.update({k: v for k, v in rule_proc.items() if v is not None})

    wp = str(workflow_path or base.get("workflow_path") or "B_authority")
    action_mode = str(base.get("action_mode") or "").strip()
    if not action_mode:
        if wp == "A_generate":
            action_mode = "company_draft_docx"
        elif wp == "D_internal_prep":
            action_mode = "company_draft_docx"
        elif wp == "C_private_issuer":
            action_mode = "online_guide"
        else:
            action_mode = "authority_dossier_guide"

    supports_docx = action_mode in DOCX_SUPPORTED_MODES
    docx_is_optional = action_mode == "authority_dossier_guide"
    default_docx_label = (
        "Lettre d'accompagnement (optionnelle)"
        if docx_is_optional
        else "Télécharger modèle brouillon (.docx)"
    )
    docx_label = str(base.get("docx_label") or default_docx_label) if supports_docx else None

    return {
        "action_mode": action_mode,
        "action_mode_label": ACTION_MODE_LABELS.get(action_mode, action_mode),
        "workflow_path": wp,
        "workflow_path_label": WORKFLOW_PATH_LABELS.get(wp, wp),
        "issuer": str(base.get("issuer") or "À confirmer"),
        "portal_url": base.get("portal_url"),
        "steps": list(base.get("steps") or []),
        "supporting_docs": list(base.get("supporting_docs") or []),
        "legal_note": str(base.get("legal_note") or ""),
        "supports_docx": supports_docx,
        "docx_is_optional": docx_is_optional,
        "docx_label": docx_label,
    }


def _add_entity_header(doc: Any, entity: CompanyEntity) -> None:
    doc.add_paragraph(f"Société / Entité : {entity.legal_name} ({entity.legal_form.upper()})")
    if entity.ice:
        doc.add_paragraph(f"ICE : {entity.ice}")
    if entity.rc:
        doc.add_paragraph(f"RC : {entity.rc} {entity.rc_ville}".strip())
    if entity.cnss:
        doc.add_paragraph(f"N° CNSS : {entity.cnss}")
    if entity.identifiant_fiscal:
        doc.add_paragraph(f"Identifiant Fiscal (IF) : {entity.identifiant_fiscal}")
    if entity.patente:
        doc.add_paragraph(f"Taxe Professionnelle (TP) : {entity.patente}")
    if entity.address or entity.city:
        doc.add_paragraph(f"Siège social : {entity.address} {entity.city}".strip())


def _save_docx(doc: Any) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_procuration_docx(entity: CompanyEntity) -> bytes:
    """Path A template: Délégation de pouvoir / Procuration for AO & e-signature."""
    from docx import Document

    doc = Document()
    doc.add_heading("BROUILLON — PROCURATION / DÉLÉGATION DE POUVOIR", level=1)
    p_warn = doc.add_paragraph(
        "MODÈLE INTERNE À COMPLÉTER, SIGNER ET LÉGALISER. Vérifier la cohérence avec les statuts "
        "et le titulaire du certificat de signature électronique (Décret n° 2-22-431, Art. 28)."
    )
    p_warn.runs[0].italic = True

    _add_entity_header(doc, entity)
    doc.add_paragraph("")
    doc.add_paragraph(
        f"Je soussigné(e), {entity.representant_name or '[Nom et prénom du représentant légal]'}, "
        f"titulaire de la CIN n° {entity.representant_cin or '[N° CIN]'}, "
        f"agissant en qualité de {entity.representant_qualite or 'Gérant / Directeur Général'} "
        f"de la société {entity.legal_name}, dûment habilité(e) par les statuts et procès-verbaux en vigueur,"
    )
    doc.add_paragraph("DONNE PAR LA PRÉSENTE POUVOIR À :")
    doc.add_paragraph("Nom et prénom du mandataire : ___________________________________________")
    doc.add_paragraph("Fonction : ___________________________________________")
    doc.add_paragraph("CIN n° : ___________________________________________")
    doc.add_paragraph("")
    doc.add_paragraph(
        "À l'effet de représenter la société dans le cadre de sa participation aux appels d'offres et "
        "consultations de bons de commande publics régis par le Décret n° 2-22-431, et notamment :"
    )
    for item in [
        "Signer électroniquement et déposer les dossiers administratifs, techniques et financiers sur marchespublics.gov.ma ;",
        "Signer les déclarations sur l'honneur, actes d'engagement, bordereaux des prix et pièces justificatives ;",
        "Assister aux séances d'ouverture des plis et répondre aux demandes d'éclaircissements ou de compléments ;",
        "Accomplir toutes formalités utiles au dépôt et au suivi des offres au nom et pour le compte de la société.",
    ]:
        doc.add_paragraph(f"• {item}")
    doc.add_paragraph("")
    doc.add_paragraph("Durée de validité de la délégation : du ___/___/20___ au ___/___/20___ (ou jusqu'à révocation expresse).")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph("Signature du mandant (précédée de « Bon pour pouvoir » + cachet + légalisation) :")
    doc.add_paragraph("Signature du mandataire (précédée de « Bon pour acceptation ») :")
    return _save_docx(doc)


def _build_convention_groupement_docx(
    entity: CompanyEntity,
    members: Sequence[CompanyEntity],
    portal_ref: Optional[str] = None,
) -> bytes:
    """Path A template: Convention constitutive de groupement (Art. 157 Décret 2-22-431)."""
    from docx import Document

    doc = Document()
    doc.add_heading("BROUILLON — CONVENTION CONSTITUTIVE DE GROUPEMENT", level=1)
    p_warn = doc.add_paragraph(
        "MODÈLE À ADAPTER ET SIGNER PAR TOUS LES MEMBRES DU GROUPEMENT (Décret n° 2-22-431, Art. 157). "
        "Choisir explicitement la forme (conjoint ou solidaire) exigée par le Règlement de Consultation (RC)."
    )
    p_warn.runs[0].italic = True

    doc.add_paragraph(f"Marché / Appel d'offres concerné : {portal_ref or '[Référence et objet de l\'AO]'}")
    doc.add_paragraph("Nature du groupement : [ ] Groupement conjoint   [ ] Groupement solidaire")
    doc.add_paragraph("")
    doc.add_heading("Article 1 — Membres du groupement", level=2)
    doc.add_paragraph(
        f"1. Mandataire commun : {entity.legal_name} ({entity.legal_form.upper()}), "
        f"RC : {entity.rc or '___'}, ICE : {entity.ice or '___'}, "
        f"représentée par {entity.representant_name or '___'} ({entity.representant_qualite or 'Représentant légal'})."
    )
    other_members = [m for m in members if m.id != entity.id and m.entity_role == "consortium_member"]
    if other_members:
        for idx, m in enumerate(other_members, start=2):
            doc.add_paragraph(
                f"{idx}. Membre : {m.legal_name} ({m.legal_form.upper()}), "
                f"RC : {m.rc or '___'}, ICE : {m.ice or '___'}, "
                f"représentée par {m.representant_name or '___'}."
            )
    else:
        doc.add_paragraph("2. Membre : [Raison sociale, forme juridique, RC, ICE, représentant légal].")

    doc.add_heading("Article 2 — Objet et répartition des prestations", level=2)
    doc.add_paragraph(
        "Les membres conviennent de constituer un groupement en vue de soumissionner et, le cas échéant, "
        "d'exécuter conjointement / solidairement le marché susvisé selon la répartition suivante :"
    )
    doc.add_paragraph("• Mandataire commun : [Lots / prestations et part en %]")
    doc.add_paragraph("• Autre(s) membre(s) : [Lots / prestations et part en %]")

    doc.add_heading("Article 3 — Mandataire commun & compte bancaire", level=2)
    doc.add_paragraph(
        f"{entity.legal_name} est désignée mandataire commun pour coordonner l'exécution, représenter "
        "le groupement auprès du Maître d'ouvrage et transmettre les situations/décomptes."
    )
    doc.add_paragraph(f"RIB du compte commun (ou comptes séparés si groupement conjoint) : {entity.rib or '[RIB 24 chiffres]'}")
    doc.add_paragraph("")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}, en autant d'exemplaires que de membres.")
    doc.add_paragraph("Signatures, cachets et légalisations de tous les membres :")
    return _save_docx(doc)


def _build_bank_caution_request_docx(
    entity: CompanyEntity,
    portal_ref: Optional[str] = None,
) -> bytes:
    """Path C targeted request: Bank request for Cautionnement Provisoire."""
    from docx import Document

    doc = Document()
    doc.add_heading("DEMANDE D'ÉMISSION DE CAUTIONNEMENT PROVISOIRE", level=1)
    p_warn = doc.add_paragraph(
        "BROUILLON DE DEMANDE BANCAIRE — À compléter avec le montant exact du RC et transmettre à votre agence bancaire."
    )
    p_warn.runs[0].italic = True

    _add_entity_header(doc, entity)
    if entity.banque_nom or entity.banque_agence:
        doc.add_paragraph(f"Banque / Agence : {entity.banque_nom or '[Nom banque]'} — {entity.banque_agence or '[Agence]'}")
    if entity.rib:
        doc.add_paragraph(f"RIB : {entity.rib}")
    doc.add_paragraph("")
    doc.add_paragraph(f"À l'attention de : Monsieur le Directeur de l'Agence {entity.banque_nom or '[Banque]'} {entity.banque_agence or ''}".strip())
    doc.add_paragraph(f"Objet : Demande de cautionnement provisoire — AO {portal_ref or '[N° Appel d\'Offres]'}")
    doc.add_paragraph("")
    doc.add_paragraph("Monsieur le Directeur,")
    doc.add_paragraph(
        f"Nous vous prions de bien vouloir émettre au profit du Maître d'ouvrage désigné ci-dessous une "
        f"caution personnelle et solidaire tenant lieu de cautionnement provisoire pour le compte de notre société {entity.legal_name} :"
    )
    for line in [
        f"Bénéficiaire (Maître d'ouvrage) : [Nom exact tel que mentionné dans le RC]",
        f"Référence & objet de l'Appel d'Offres : {portal_ref or '[N° AO et objet exact]'}",
        "Lot(s) concerné(s) : [Lot unique ou n° des lots]",
        "Montant de la caution en chiffres et en lettres : [Montant exact en DH TTC selon RC]",
        "Date limite de remise des plis : [JJ/MM/AAAA à HH:MM]",
    ]:
        doc.add_paragraph(f"• {line}")
    doc.add_paragraph("")
    doc.add_paragraph("Vous trouverez ci-joint copie de l'avis d'appel d'offres et de l'extrait du Règlement de Consultation.")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph(f"Signature & cachet ({entity.representant_qualite or 'Représentant légal'} : {entity.representant_name or '___________'})")
    return _save_docx(doc)


def _build_technical_reference_request_docx(
    entity: CompanyEntity,
    portal_ref: Optional[str] = None,
) -> bytes:
    """Path C targeted request: Request to a previous client/MO for an Attestation de référence technique."""
    from docx import Document

    doc = Document()
    doc.add_heading("DEMANDE D'ATTESTATION DE RÉFÉRENCE TECHNIQUE", level=1)
    p_warn = doc.add_paragraph(
        "BROUILLON À ADRESSER À UN ANCIEN MAÎTRE D'OUVRAGE / CLIENT (Décret n° 2-22-431, Art. 28)."
    )
    p_warn.runs[0].italic = True

    _add_entity_header(doc, entity)
    doc.add_paragraph("")
    doc.add_paragraph("À l'attention de : [Nom du Maître d'ouvrage / Direction / Client antérieur]")
    doc.add_paragraph("Objet : Demande d'attestation de bonne exécution / référence technique")
    doc.add_paragraph("")
    doc.add_paragraph("Madame, Monsieur,")
    doc.add_paragraph(
        f"Dans le cadre de la constitution de notre dossier technique pour notre participation aux marchés publics"
        f"{' (notamment consultation ' + portal_ref + ')' if portal_ref else ''}, "
        f"nous avons l'honneur de solliciter la délivrance d'une attestation de référence technique relative au marché "
        f"exécuté par notre société {entity.legal_name} au profit de votre organisme :"
    )
    for line in [
        "Numéro du marché / Bon de commande : [N° marché / BDC]",
        "Objet précis des prestations : [Objet exact]",
        "Montant total TTC exécuté : [Montant en DH TTC]",
        "Année(s) / période d'exécution : [Année début – Année fin]",
        "Réception définitive / appréciation : [Date du PV de réception définitive]",
    ]:
        doc.add_paragraph(f"• {line}")
    doc.add_paragraph("")
    doc.add_paragraph("Vous trouverez ci-joint copie du marché / PV de réception pour faciliter l'établissement de l'attestation.")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph(f"Signature & cachet ({entity.representant_qualite or 'Représentant légal'} : {entity.representant_name or '___________'})")
    return _save_docx(doc)


def _build_oem_authorization_request_docx(
    entity: CompanyEntity,
    portal_ref: Optional[str] = None,
) -> bytes:
    """Path C targeted request: Manufacturer Authorization Form (MAF / OEM letter) request."""
    from docx import Document

    doc = Document()
    doc.add_heading("DEMANDE D'AUTORISATION CONSTRUCTEUR / LETTRE OEM (MAF)", level=1)
    p_warn = doc.add_paragraph(
        "BROUILLON À ENVOYER AU CONSTRUCTEUR / DISTRIBUTEUR OFFICIEL — Préciser l'AO, les lots et les références produits."
    )
    p_warn.runs[0].italic = True

    _add_entity_header(doc, entity)
    doc.add_paragraph("")
    doc.add_paragraph("À l'attention de : [Constructeur / Éditeur / Grossiste officiel]")
    doc.add_paragraph(f"Objet : Demande de lettre d'autorisation fabricant (OEM / MAF) — AO {portal_ref or '[Référence AO]'}")
    doc.add_paragraph("")
    doc.add_paragraph("Madame, Monsieur,")
    doc.add_paragraph(
        f"En notre qualité de partenaire / revendeur, notre société {entity.legal_name} prépare une offre pour "
        "la consultation publique suivante et sollicite une lettre d'autorisation constructeur (Manufacturer Authorization Form) :"
    )
    for line in [
        "Maître d'ouvrage : [Nom de l'acheteur public]",
        f"Référence et objet de la consultation : {portal_ref or '[N° AO et objet]'}",
        "Lot(s) et références produits / licences concernés : [Marque, modèle, SKU, quantités]",
        "Mentions exigées par le RC/CPS : [Autorisation de vente, garantie constructeur, support / maintenance au Maroc]",
        "Date limite souhaitée de réception : [JJ/MM/AAAA]",
    ]:
        doc.add_paragraph(f"• {line}")
    doc.add_paragraph("")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph(f"Signature & cachet ({entity.representant_qualite or 'Représentant légal'} : {entity.representant_name or '___________'})")
    return _save_docx(doc)


def _build_agent_list_docx(
    entity: CompanyEntity,
    personnel: Sequence[CompanyPersonnel],
    portal_ref: Optional[str] = None,
) -> bytes:
    """Path A/D internal template: Liste nominative des agents affectés (gardiennage/nettoyage)."""
    from docx import Document

    doc = Document()
    doc.add_heading("BROUILLON — LISTE NOMINATIVE DES AGENTS AFFECTÉS", level=1)
    p_warn = doc.add_paragraph(
        "DOCUMENT INTERNE À COMPLÉTER ET SIGNER — Joindre les copies des cartes professionnelles et déclarations CNSS correspondantes."
    )
    p_warn.runs[0].italic = True

    _add_entity_header(doc, entity)
    if portal_ref:
        doc.add_paragraph(f"Marché concerné : {portal_ref}")
    doc.add_paragraph("")
    table = doc.add_table(rows=1, cols=5)
    hdr = table.rows[0].cells
    for idx, label in enumerate(["Nom & Prénom", "CIN", "Rôle / Poste", "N° CNSS", "N° Carte Pro / Validité"]):
        hdr[idx].text = label

    if personnel:
        for p in personnel:
            row = table.add_row().cells
            row[0].text = p.full_name or ""
            row[1].text = getattr(p, "cin_or_ref", "") or ""
            row[2].text = p.role_title or ""
            row[3].text = p.cnss_number or ""
            row[4].text = "[À compléter]"
    else:
        row = table.add_row().cells
        row[0].text = "[Ajouter vos salariés dans Entités & périmètre]"

    doc.add_paragraph("")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph(f"Signature & cachet ({entity.representant_qualite or 'Représentant légal'} : {entity.representant_name or '___________'})")
    return _save_docx(doc)


def _build_request_letter_docx(
    *,
    entity: CompanyEntity,
    doc_label: str,
    authority_name: str,
    portal_ref: Optional[str] = None,
) -> bytes:
    """Optional formal cover letter for `authority_dossier_guide` submissions (never the certificate itself)."""
    from docx import Document

    doc = Document()
    doc.add_heading("BROUILLON — LETTRE D'ACCOMPAGNEMENT DE DOSSIER ADMINISTRATIF", level=1)
    p_warn = doc.add_paragraph(
        "LETTRE D'ACCOMPAGNEMENT OPTIONNELLE — Ce document accompagne le dossier réglementaire officiel "
        "(formulaire de l'autorité + pièces justificatives). Il ne remplace jamais le formulaire officiel ni le certificat."
    )
    p_warn.runs[0].italic = True

    _add_entity_header(doc, entity)
    doc.add_paragraph("")
    doc.add_paragraph(f"À l'attention de : {authority_name or 'Autorité compétente'}")
    doc.add_paragraph(f"Objet : Dépôt de dossier de demande / renouvellement — {doc_label}")
    if portal_ref:
        doc.add_paragraph(f"Référence du marché concerné : {portal_ref}")

    doc.add_paragraph("")
    doc.add_paragraph("Madame, Monsieur,")
    doc.add_paragraph(
        f"Nous avons l'honneur de vous transmettre le dossier complet relatif à la demande (ou au renouvellement) "
        f"de la pièce suivante : « {doc_label} », au profit de notre société {entity.legal_name}, conformément "
        "à la réglementation en vigueur."
    )
    doc.add_paragraph(
        "Vous trouverez ci-joint le formulaire officiel ainsi que l'ensemble des pièces justificatives requises. "
        "Nous vous remercions de bien vouloir nous accuser réception du présent dossier."
    )
    doc.add_paragraph("")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph(f"Signature & cachet ({entity.representant_qualite or 'Représentant légal'} : {entity.representant_name or '___________'})")
    return _save_docx(doc)


_OPEN_REQUEST_STATUSES = (
    "to_prepare",
    "ready_for_submission",
    "submitted",
    "awaiting_info",
    "under_review",
)


async def create_acquisition_request(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    entity: CompanyEntity,
    document_type_code: str,
    actor_email: str,
    document_id: Optional[uuid.UUID] = None,
    linked_portal_id: Optional[int] = None,
    notes: str = "",
) -> DocAcquisitionRequest:
    """Creates a tracked issuance/renewal workflow seeded from the matching `ComplianceRule`.

    Idempotent: if an open/active request already exists for the same
    `(tenant_id, entity_id, document_type_code, document_id, linked_portal_id)`,
    returns that existing request instead of creating a duplicate on double-click.
    """
    existing_stmt = select(DocAcquisitionRequest).where(
        DocAcquisitionRequest.tenant_id == tenant_id,
        DocAcquisitionRequest.entity_id == entity.id,
        DocAcquisitionRequest.document_type_code == document_type_code,
        DocAcquisitionRequest.status.in_(_OPEN_REQUEST_STATUSES),
    )
    if document_id is None:
        existing_stmt = existing_stmt.where(DocAcquisitionRequest.document_id.is_(None))
    else:
        existing_stmt = existing_stmt.where(DocAcquisitionRequest.document_id == document_id)
    if linked_portal_id is None:
        existing_stmt = existing_stmt.where(DocAcquisitionRequest.linked_portal_id.is_(None))
    else:
        existing_stmt = existing_stmt.where(DocAcquisitionRequest.linked_portal_id == linked_portal_id)

    existing = (
        await session.execute(existing_stmt.order_by(DocAcquisitionRequest.created_at.asc()).limit(1))
    ).scalar_one_or_none()
    if existing is not None:
        setattr(existing, "_reused", True)
        return existing

    rule = (
        await session.execute(
            select(ComplianceRule).where(
                ComplianceRule.document_type_code == document_type_code,
                ComplianceRule.is_active.is_(True),
            ).limit(1)
        )
    ).scalar_one_or_none()

    proc = dict(rule.authority_procedure_json or {}) if rule else {}
    guidance = get_procedure_guidance(document_type_code, rule_proc=proc)
    workflow_path = guidance["workflow_path"]
    action_mode = guidance["action_mode"]
    doc_label = rule.title_fr if rule else get_label_for_doc_type(document_type_code)
    authority_name = guidance["issuer"]
    portal_url = guidance["portal_url"]
    lead_verified = bool(proc.get("lead_time_verified", False))
    lead_days = rule.default_lead_time_days if (rule and rule.default_lead_time_days) else None

    supporting = list(guidance["supporting_docs"])
    checklist: List[Dict[str, Any]] = [
        {"label": s, "done": False} for s in supporting
    ]
    if action_mode == "company_draft_docx":
        checklist.append({"label": "Relire et faire signer le brouillon par le représentant légal habilité", "done": False})
    elif action_mode in ("online_guide", "appointment_guide", "authority_dossier_guide", "targeted_request_docx"):
        checklist.append({"label": "Téléverser la pièce officielle / métadonnées à jour dans le coffre Bergag", "done": False})
    if not lead_verified and action_mode not in ("online_guide", "tender_workspace_link", "company_draft_docx"):
        checklist.append({"label": "Délai de traitement officiel non vérifié — confirmer auprès de l'émetteur", "done": False})

    now_iso = datetime.now(timezone.utc).isoformat()
    req = DocAcquisitionRequest(
        tenant_id=tenant_id,
        document_id=document_id,
        entity_id=entity.id,
        document_type_code=document_type_code,
        title=f"Préparation : {doc_label}"[:255],
        linked_portal_id=linked_portal_id,
        workflow_path=workflow_path,
        status="to_prepare",
        authority_name=authority_name[:200],
        authority_url=portal_url,
        lead_time_verified=lead_verified,
        estimated_lead_time_days=lead_days,
        assigned_to=actor_email,
        checklist_json=checklist,
        history_json=[
            {"at": now_iso, "actor": actor_email, "status": "to_prepare", "note": "Suivi créé."}
        ],
        notes=notes,
    )
    session.add(req)
    await session.flush()
    await record_doc_audit(
        session,
        tenant_id=tenant_id,
        actor_email=actor_email,
        action="acquisition_request_created",
        target_type="doc_acquisition_request",
        target_id=str(req.id),
        after_json={
            "document_type_code": document_type_code,
            "workflow_path": workflow_path,
            "action_mode": action_mode,
            "status": req.status,
        },
    )
    return req


async def transition_acquisition_request(
    session: AsyncSession,
    *,
    req: DocAcquisitionRequest,
    new_status: str,
    actor_email: str,
    reference_number: Optional[str] = None,
    note: str = "",
) -> DocAcquisitionRequest:
    if new_status not in ACQUISITION_STATUSES:
        raise ValueError(f"Statut invalide ({new_status}). Valeurs permises : {', '.join(ACQUISITION_STATUSES)}.")
    old_status = req.status
    req.status = new_status
    if reference_number is not None:
        req.reference_number = reference_number[:120]
    if new_status == "submitted" and req.submitted_at is None:
        req.submitted_at = datetime.now(timezone.utc)
    hist = list(req.history_json or [])
    hist.append({
        "at": datetime.now(timezone.utc).isoformat(),
        "actor": actor_email,
        "status": new_status,
        "note": note or f"Statut changé : {old_status} → {new_status}",
    })
    req.history_json = hist
    await record_doc_audit(
        session,
        tenant_id=req.tenant_id,
        actor_email=actor_email,
        action="acquisition_request_status",
        target_type="doc_acquisition_request",
        target_id=str(req.id),
        before_json={"status": old_status},
        after_json={"status": new_status, "reference_number": req.reference_number},
    )
    await session.flush()
    return req


def generate_acquisition_draft_docx(
    *,
    entity: CompanyEntity,
    req: DocAcquisitionRequest,
    members: Sequence[CompanyEntity] = (),
    personnel: Sequence[CompanyPersonnel] = (),
) -> tuple[str, bytes]:
    """Generates a genuine DOCX draft ONLY when `action_mode` supports it; refuses false-positive requests."""
    guidance = get_procedure_guidance(req.document_type_code, workflow_path=req.workflow_path)
    action_mode = guidance["action_mode"]
    if not guidance["supports_docx"]:
        raise ValueError(
            f"Aucun modèle Word (.docx) n'est requis pour cette pièce ({guidance['action_mode_label']}). "
            "Suivez les étapes indiquées et utilisez le portail officiel ou le rendez-vous correspondant."
        )

    doc_label = get_label_for_doc_type(req.document_type_code)
    portal_ref = f"#{req.linked_portal_id}" if req.linked_portal_id else None
    code = req.document_type_code

    if code == "declaration_honneur":
        from src.engine.doc_generator import generate_declaration_honneur_docx
        from types import SimpleNamespace

        profile = {
            "raison_social": entity.legal_name,
            "forme_juridique": entity.legal_form,
            "ice": entity.ice,
            "rc": entity.rc,
            "rc_ville": entity.rc_ville,
            "cnss": entity.cnss,
            "patente": entity.patente,
            "identifiant_fiscal": entity.identifiant_fiscal,
            "rib": entity.rib,
            "adresse": entity.address,
            "ville": entity.city,
            "nom": entity.representant_name,
            "prenom": "",
            "representant_qualite": entity.representant_qualite,
            "representant_cin": entity.representant_cin,
            "capital_mad": entity.capital_mad,
            "banque_nom": entity.banque_nom,
            "banque_agence": entity.banque_agence,
            "statut_concurrent": entity.bidder_type,
        }
        tender_stub = SimpleNamespace(
            portal_id=req.linked_portal_id or 0,
            reference=portal_ref or "MODÈLE",
            title="Brouillon Déclaration sur l'honneur — à signer par le représentant légal",
            buyer=SimpleNamespace(official_name="Maître d'ouvrage (à compléter)", name_raw=""),
            source_type="ao",
        )
        return (
            "BROUILLON_Declaration_Honneur.docx",
            generate_declaration_honneur_docx(tender_stub, {}, profile, final=False),
        )

    if code == "procuration_pouvoirs":
        return (
            "BROUILLON_Procuration_Delegation_Pouvoir.docx",
            _build_procuration_docx(entity),
        )

    if code == "convention_groupement":
        return (
            "BROUILLON_Convention_Groupement.docx",
            _build_convention_groupement_docx(entity, members, portal_ref),
        )

    if code == "cautionnement_provisoire":
        return (
            "BROUILLON_Demande_Caution_Provisoire_Banque.docx",
            _build_bank_caution_request_docx(entity, portal_ref),
        )

    if code == "technical_reference":
        return (
            "BROUILLON_Demande_Attestation_Reference.docx",
            _build_technical_reference_request_docx(entity, portal_ref),
        )

    if code == "oem_authorization":
        return (
            "BROUILLON_Demande_Autorisation_OEM.docx",
            _build_oem_authorization_request_docx(entity, portal_ref),
        )

    if code == "agent_carte_pro":
        return (
            "BROUILLON_Liste_Nominative_Agents.docx",
            _build_agent_list_docx(entity, personnel, portal_ref),
        )

    # Optional cover letter for `authority_dossier_guide`
    return (
        f"BROUILLON_Lettre_Accompagnement_{code}.docx",
        _build_request_letter_docx(
            entity=entity,
            doc_label=doc_label,
            authority_name=req.authority_name,
            portal_ref=portal_ref,
        ),
    )
