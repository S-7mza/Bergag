"""One-Click 'Pack Administratif AO' ZIP exporter with strict pre-flight compliance gate.

Reuses `build_submission_pack_zip` slot ordering and `VaultStorageService`.
- Blocks export (`PreFlightBlockedError`) if any mandatory `bid_submission` requirement
  is expired, max-age-exceeded, wrong-entity, wrong-scope, or conflicting — unless
  `allow_incomplete=True` (in which case the ZIP & manifest are stamped `INCOMPLET_BROUILLON`).
- Includes a `00_MANIFESTE_CONFORMITE.md` + `00_manifeste.json` audit summary.
"""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import re
from typing import Any, Dict, List, Optional, Set
import uuid
import zipfile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.acquisition_service import generate_acquisition_draft_docx
from src.engine.compliance.bootstrap import ensure_primary_company_entity
from src.engine.compliance.taxonomy import normalize_sensitivity
from src.engine.compliance.tender_matcher import match_tender_against_hub
from src.models.documents_hub import (
    CompanyDocument,
    CompanyDocumentVersion,
    DocAcquisitionRequest,
)
from src.services.vault_storage import VaultStorageService

_BLOCKING_STATUSES = {
    "expired",
    "max_age_exceeded",
    "expiring_before_required_stage",
    "wrong_legal_entity",
    "wrong_activity_or_scope",
    "wrong_subject_scope",
    "conflicting_requirements",
}


class PreFlightBlockedError(ValueError):
    """Raised when mandatory submission-stage compliance blockers prevent exporting a clean AO pack."""

    def __init__(self, blockers: List[Dict[str, Any]]) -> None:
        self.blockers = blockers
        super().__init__(f"Export bloqué : {len(blockers)} blocage(s) critique(s) au dépôt.")


def _safe_filename(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "document").strip()).strip("_")
    return cleaned[:90] or "document"


async def build_ao_admin_pack_zip(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    source_type: str,
    title: str,
    deadline_at: Any = None,
    dce_text: str = "",
    caution_required_mad: Optional[float] = None,
    award_delivery_offset_days: int = 30,
    allow_incomplete: bool = False,
    allowed_sensitivities: Optional[Set[str]] = None,
    storage: Optional[VaultStorageService] = None,
) -> Dict[str, Any]:
    """Builds a portal-slot-ordered administrative ZIP pack with manifest & pre-flight gate."""
    vault = storage or VaultStorageService()
    entity = await ensure_primary_company_entity(session, tenant_id)
    matrix = await match_tender_against_hub(
        session,
        tenant_id=tenant_id,
        portal_id=portal_id,
        source_type=source_type,
        title=title,
        deadline_at=deadline_at,
        dce_text=dce_text,
        caution_required_mad=caution_required_mad,
        award_delivery_offset_days=award_delivery_offset_days,
        persist=False,
    )

    blockers = [
        {
            "requirement": r["requirement"],
            "status": r["compliance_status"],
            "action": r["required_action"],
        }
        for r in matrix["rows"]
        if r.get("is_mandatory")
        and r.get("required_stage") == "bid_submission"
        and r.get("compliance_status") in _BLOCKING_STATUSES
    ]
    if blockers and not allow_incomplete:
        raise PreFlightBlockedError(blockers)

    # Load matched confirmed vault files
    matched_doc_ids = {
        uuid.UUID(r["matched_document_id"])
        for r in matrix["rows"]
        if r.get("matched_document_id") and r.get("compliance_status") == "compliant"
    }
    slot_files: List[Dict[str, Any]] = []
    included_log: List[Dict[str, Any]] = []
    restricted_log: List[Dict[str, Any]] = []
    norm_allowed = {normalize_sensitivity(s) for s in allowed_sensitivities} if allowed_sensitivities is not None else None

    if matched_doc_ids:
        docs = (
            await session.execute(
                select(CompanyDocument).where(
                    CompanyDocument.tenant_id == tenant_id,
                    CompanyDocument.id.in_(matched_doc_ids),
                )
            )
        ).scalars().all()
        ver_ids = [d.current_version_id for d in docs if d.current_version_id]
        versions = {
            v.id: v
            for v in (
                await session.execute(
                    select(CompanyDocumentVersion).where(
                        CompanyDocumentVersion.tenant_id == tenant_id,
                        CompanyDocumentVersion.id.in_(ver_ids),
                    )
                )
            ).scalars().all()
        } if ver_ids else {}

        for d in docs:
            doc_sens = normalize_sensitivity(d.sensitivity_level)
            if norm_allowed is not None and doc_sens not in norm_allowed:
                restricted_log.append({
                    "document_type_code": d.document_type_code,
                    "sensitivity_level": doc_sens,
                    "status": "RESTRICTED_OWNER_ACTION_REQUIRED",
                })
                continue
            ver = versions.get(d.current_version_id) if d.current_version_id else None
            if not ver:
                continue
            try:
                blob = vault.read_bytes(tenant_id, ver.storage_rel_path)
            except FileNotFoundError:
                continue
            safe_name = f"{_safe_filename(d.document_type_code)}_{_safe_filename(ver.file_name)}"
            slot_files.append({"name": safe_name, "content": blob})
            included_log.append({
                "document_id": str(d.id),
                "document_type_code": d.document_type_code,
                "title": d.title,
                "version": ver.version_number,
                "sha256": ver.sha256,
            })

    # Include draft Déclaration sur l'honneur (Art. 29) for AO if not already compliant
    has_decl = any(
        r.get("document_type_code") == "declaration_honneur" and r.get("compliance_status") == "compliant"
        for r in matrix["rows"]
    )
    extra_drafts: List[tuple[str, bytes]] = []
    if (source_type or "").lower() == "ao" and not has_decl:
        stub_req = DocAcquisitionRequest(
            tenant_id=tenant_id,
            entity_id=entity.id,
            document_type_code="declaration_honneur",
            title="Déclaration sur l'honneur (Art. 29)",
            linked_portal_id=portal_id,
            workflow_path="A_generate",
            status="to_prepare",
        )
        fname, docx_bytes = generate_acquisition_draft_docx(entity=entity, req=stub_req)
        extra_drafts.append((f"01_BROUILLON_A_SIGNER_{fname}", docx_bytes))

    # Build slot-ordered ZIP directly so every valid vault document is preserved (no dropped files)
    def _slot_dir(doc_type_code: str) -> str:
        if doc_type_code in ("declaration_honneur", "procuration_pouvoirs", "statuts_societe", "convention_groupement"):
            return "01_administratif_depot"
        if doc_type_code in ("attestation_fiscale", "attestation_cnss", "rc_modele_9", "auto_entrepreneur_reg", "cooperative_reg", "taxe_professionnelle"):
            return "02_fiscal_social_rc"
        if doc_type_code in ("btp_qualification", "bet_agrement", "onssa_approval", "passi_provider", "passi_auditor", "anrt_equipment_approval", "medical_establishment_decl", "medical_device_reg", "waste_hazardous_auth", "waste_medical_auth"):
            return "03_qualifications_agrements"
        if doc_type_code in ("rib", "cautionnement_provisoire", "assurance_accidents_travail", "assurance_trc", "assurance_rc_pro", "financial_statements"):
            return "04_financier_assurances"
        return "05_pieces_complementaires"

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as dst_zf:
        for sf, inc in zip(slot_files, included_log):
            dst_zf.writestr(f"{_slot_dir(inc['document_type_code'])}/{sf['name']}", sf["content"])
        for dname, dbytes in extra_drafts:
            dst_zf.writestr(dname, dbytes)

        manifest = {
            "portal_id": portal_id,
            "procedure_type": matrix["procedure_type"],
            "entity_name": entity.legal_name,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "incomplete_draft": bool(blockers),
            "blockers_count": len(blockers),
            "blockers": blockers,
            "summary": matrix["summary"],
            "included_documents": included_log,
            "restricted_documents": restricted_log,
            "generated_drafts": [name for name, _ in extra_drafts],
            "warning": "Pack préparatoire indicatif. Vérifiez et signez électroniquement chaque pièce sur marchespublics.gov.ma.",
        }
        dst_zf.writestr("00_manifeste.json", json.dumps(manifest, ensure_ascii=False, indent=2))

        md_lines = [
            f"# Pack Administratif — Consultation #{portal_id}",
            f"- **Entreprise :** {entity.legal_name} ({entity.bidder_type})",
            f"- **Procédure :** {matrix['procedure_type'].upper()}",
            f"- **État :** {'INCOMPLET / BROUILLON' if blockers else 'PRÊT POUR RELECTURE & SIGNATURE'}",
            f"- **Conformes :** {matrix['summary']['compliant']} | **Absents du coffre :** {matrix['summary']['missing_from_hub']} | **À risque :** {matrix['summary']['expired_or_at_risk']}",
            "",
            "## Pièces incluses (vérifiées)",
        ]
        for inc in included_log:
            md_lines.append(f"- `{inc['document_type_code']}` — {inc['title']} (v{inc['version']}, sha256 `{inc['sha256'][:10]}`)")
        if restricted_log:
            md_lines.extend(["", "## Pièces confidentielles non extraites (action propriétaire requise)"])
            for rdoc in restricted_log:
                md_lines.append(
                    f"- `{rdoc['document_type_code']}` — **{rdoc['status']}** (niveau `{rdoc['sensitivity_level']}` : demander l'export au profil autorisé Finance / RH / DG)"
                )
        if extra_drafts:
            md_lines.extend(["", "## Brouillons générés (à relire et signer)"])
            for name, _ in extra_drafts:
                md_lines.append(f"- `{name}`")
        if blockers:
            md_lines.extend(["", "## Blocages détectés"])
            for b in blockers:
                md_lines.append(f"- **{b['requirement']}** ({b['status']}) — {b['action']}")
        md_lines.extend(["", "> Ne constitue pas une garantie de recevabilité. La signature électronique sur marchespublics.gov.ma reste strictement humaine."])
        dst_zf.writestr("00_MANIFESTE_CONFORMITE.md", "\n".join(md_lines))

    prefix = "INCOMPLET_BROUILLON_" if blockers else ""
    filename = f"{prefix}Pack_Admin_Bergag_{portal_id}.zip"
    return {
        "filename": filename,
        "zip_bytes": out_buf.getvalue(),
        "included_count": len(included_log),
        "restricted_count": len(restricted_log),
        "drafts_count": len(extra_drafts),
        "blockers_count": len(blockers),
        "incomplete": bool(blockers),
    }
