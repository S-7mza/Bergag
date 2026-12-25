"""Missing-Document Preparation & Acquisition Assistant (Paths A-E).

Strict anti-fabrication invariant:
- Path A (company-generated): prepares a DRAFT DOCX (e.g., Déclaration sur l'honneur Art. 29)
  requiring human review & signature by an authorised representative.
- Path B (government-issued): generates a REQUEST LETTER DRAFT + supporting-docs checklist +
  verified official procedure link. NEVER fabricates an official certificate!
- If processing time is not legally/officially verified, explicitly marks `lead_time_verified = False`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import io
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.audit import record_doc_audit
from src.engine.compliance.taxonomy import ACQUISITION_STATUSES, get_label_for_doc_type
from src.models.documents_hub import CompanyEntity, ComplianceRule, DocAcquisitionRequest


def _build_request_letter_docx(
    *,
    entity: CompanyEntity,
    doc_label: str,
    authority_name: str,
    portal_ref: Optional[str] = None,
) -> bytes:
    """Generates a polite formal French administrative request letter DRAFT (never the certificate itself)."""
    from docx import Document

    doc = Document()
    doc.add_heading("BROUILLON — DEMANDE DE DOCUMENT ADMINISTRATIF", level=1)
    p_warn = doc.add_paragraph(
        "AVERTISSEMENT : Ce document est un modèle de demande à relire et signer par le représentant légal. "
        "Il ne remplace en aucun cas le certificat officiel délivré par l'autorité compétente."
    )
    p_warn.runs[0].italic = True

    doc.add_paragraph(f"Émetteur : {entity.legal_name} ({entity.legal_form.upper()})")
    if entity.ice:
        doc.add_paragraph(f"ICE : {entity.ice}")
    if entity.rc:
        doc.add_paragraph(f"RC : {entity.rc} {entity.rc_ville}".strip())
    if entity.cnss:
        doc.add_paragraph(f"N° CNSS : {entity.cnss}")
    if entity.identifiant_fiscal:
        doc.add_paragraph(f"Identifiant Fiscal (IF) : {entity.identifiant_fiscal}")
    if entity.address or entity.city:
        doc.add_paragraph(f"Adresse : {entity.address} {entity.city}".strip())

    doc.add_paragraph("")
    doc.add_paragraph(f"À l'attention de : {authority_name or 'Autorité compétente'}")
    doc.add_paragraph(f"Objet : Demande de délivrance / renouvellement — {doc_label}")
    if portal_ref:
        doc.add_paragraph(f"Référence du marché concerné : {portal_ref}")

    doc.add_paragraph("")
    doc.add_paragraph("Madame, Monsieur,")
    doc.add_paragraph(
        f"Nous avons l'honneur de solliciter la délivrance (ou le renouvellement) de la pièce suivante : « {doc_label} », "
        f"au profit de notre société {entity.legal_name}, dans le cadre de nos obligations réglementaires et de notre "
        "participation aux marchés publics conformément au Décret n° 2-22-431."
    )
    doc.add_paragraph(
        "Vous trouverez ci-joint les pièces justificatives requises selon la procédure en vigueur. "
        "Nous vous remercions par avance de bien vouloir nous confirmer la réception de cette demande "
        "ainsi que le délai de traitement estimé."
    )
    doc.add_paragraph("")
    doc.add_paragraph(f"Fait à {entity.city or '___________'}, le {datetime.now().strftime('%d/%m/%Y')}")
    doc.add_paragraph(f"Signature & cachet ({entity.representant_qualite or 'Représentant légal'} : {entity.representant_name or '___________'})")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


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
    """Creates a tracked issuance/renewal workflow seeded from the matching `ComplianceRule`."""
    rule = (
        await session.execute(
            select(ComplianceRule).where(
                ComplianceRule.document_type_code == document_type_code,
                ComplianceRule.is_active.is_(True),
            ).limit(1)
        )
    ).scalar_one_or_none()

    proc = dict(rule.authority_procedure_json or {}) if rule else {}
    workflow_path = str(proc.get("workflow_path") or "B_authority")
    doc_label = rule.title_fr if rule else get_label_for_doc_type(document_type_code)
    authority_name = str(proc.get("issuer") or "À confirmer")
    portal_url = proc.get("portal_url")
    lead_verified = bool(proc.get("lead_time_verified", False))
    lead_days = rule.default_lead_time_days if (rule and rule.default_lead_time_days) else None

    supporting = list(proc.get("supporting_docs") or [])
    checklist: List[Dict[str, Any]] = [
        {"label": s, "done": False} for s in supporting
    ]
    if workflow_path == "A_generate":
        checklist.append({"label": "Relire et faire signer le brouillon par le représentant légal habilité", "done": False})
    elif workflow_path == "B_authority":
        checklist.append({"label": "Téléverser la pièce officielle reçue dans le coffre Bergag", "done": False})
    if not lead_verified:
        checklist.append({"label": "Délai de traitement officiel non vérifié — confirmer auprès de l'émetteur", "done": False})

    now_iso = datetime.now(timezone.utc).isoformat()
    req = DocAcquisitionRequest(
        tenant_id=tenant_id,
        document_id=document_id,
        entity_id=entity.id,
        document_type_code=document_type_code,
        title=f"Demande / préparation : {doc_label}"[:255],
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
            {"at": now_iso, "actor": actor_email, "status": "to_prepare", "note": "Demande créée."}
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
        after_json={"document_type_code": document_type_code, "workflow_path": workflow_path, "status": req.status},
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
) -> tuple[str, bytes]:
    """Generates either a Path A company draft or a Path B official request letter (never a fake cert)."""
    doc_label = get_label_for_doc_type(req.document_type_code)
    portal_ref = f"#{req.linked_portal_id}" if req.linked_portal_id else None

    if req.workflow_path == "A_generate" and req.document_type_code == "declaration_honneur":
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
            f"BROUILLON_Declaration_Honneur_{req.document_type_code}.docx",
            generate_declaration_honneur_docx(tender_stub, {}, profile, final=False),
        )

    return (
        f"BROUILLON_Demande_{req.document_type_code}.docx",
        _build_request_letter_docx(
            entity=entity,
            doc_label=doc_label,
            authority_name=req.authority_name,
            portal_ref=portal_ref,
        ),
    )
