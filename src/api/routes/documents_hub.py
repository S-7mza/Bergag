"""REST API for the Company Documents Hub & Procurement Readiness Engine."""

from __future__ import annotations

from datetime import date, datetime, timezone
import io
import json
import re
from typing import Any, Dict, List, Optional, Set
import uuid
import zipfile

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role
from src.database.session import get_db_session
from src.engine.compliance.acquisition_service import (
    create_acquisition_request,
    generate_acquisition_draft_docx,
    get_procedure_guidance,
    transition_acquisition_request,
)
from src.engine.compliance.audit import record_doc_audit
from src.engine.compliance.bootstrap import (
    ensure_primary_company_entity,
    ensure_tenant_folders,
    seed_compliance_rules,
)
from src.engine.compliance.doc_extractor import extract_document_metadata
from src.engine.compliance.readiness_service import compute_company_readiness
from src.engine.compliance.taxonomy import (
    DOC_TYPE_META,
    SECTOR_LABELS,
    SENSITIVITY_TIERS,
    get_folder_code_for_doc_type,
    get_sensitivity_for_doc_type,
    normalize_sector_codes,
    normalize_sensitivity,
)
from src.engine.compliance.tender_matcher import match_tender_against_hub
from src.engine.compliance.validity_engine import compute_entity_change_flags, evaluate_document_validity
from src.models.documents_hub import (
    CompanyAsset,
    CompanyDocument,
    CompanyDocumentVersion,
    CompanyEntity,
    CompanyPersonnel,
    CompanyProduct,
    CompanySite,
    ComplianceRule,
    DocAcquisitionRequest,
    DocAuditLog,
    DocFolder,
    DocFolderLink,
)
from src.models.tender import Buyer, Tender
from src.services.vault_storage import VaultSecurityError, VaultStorageService

router = APIRouter(prefix="/api/documents", tags=["Company Documents Hub"])
_storage = VaultStorageService()


# ==================== Helpers & Permissions ====================

def _parse_uuid(val: str, label: str = "id") -> uuid.UUID:
    try:
        return uuid.UUID(str(val))
    except Exception:
        raise HTTPException(status_code=400, detail=f"Identifiant {label} invalide.")


def _tenant_uuid(user: User) -> uuid.UUID:
    raw = getattr(user, "tenant_id", None)
    if isinstance(raw, uuid.UUID):
        return raw
    return uuid.UUID(str(raw))


def _parse_date_opt(val: Optional[str]) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        raise HTTPException(status_code=400, detail=f"Date invalide : {val} (attendu YYYY-MM-DD).")


def _can_access_sensitivity(user: User, sensitivity: str) -> bool:
    perms = set(user.permissions or [])
    if user.role == "admin" or "*" in perms:
        return True
    norm = normalize_sensitivity(sensitivity)
    if norm == "standard":
        return True
    has_profile = bool(getattr(user, "functional_role", None))
    if norm == "bid_technical_hr":
        return (
            "documents:bid_technical_hr" in perms
            or "documents:sensitive_hr" in perms
            or "documents:strict_hr_payroll" in perms
            or (user.role == "analyst" and not has_profile)
        )
    if norm == "financial_legal":
        return "documents:financial_legal" in perms or (user.role == "analyst" and not has_profile)
    if norm == "strict_hr_payroll":
        return "documents:strict_hr_payroll" in perms or "documents:sensitive_hr" in perms
    return False


def allowed_sensitivities_for_user(user: User) -> set[str]:
    return {tier for tier in SENSITIVITY_TIERS if _can_access_sensitivity(user, tier)}


def _can_verify_document(user: User, sensitivity: str) -> bool:
    perms = set(user.permissions or [])
    if user.role == "admin" or "*" in perms or "documents:verify" in perms:
        return True
    if not _can_access_sensitivity(user, sensitivity):
        return False
    norm = normalize_sensitivity(sensitivity)
    if norm == "financial_legal":
        return "documents:verify_finance" in perms
    if norm == "strict_hr_payroll":
        return "documents:verify_hr" in perms
    if norm == "bid_technical_hr":
        return "documents:verify_hr" in perms or "documents:verify_tech" in perms
    return any(p in perms for p in ("documents:verify_tech", "documents:verify_finance", "documents:verify_hr"))


def _serialize_entity(e: CompanyEntity, *, include_financial_pii: bool = True) -> Dict[str, Any]:
    return {
        "id": str(e.id),
        "entity_role": e.entity_role,
        "legal_name": e.legal_name,
        "legal_form": e.legal_form,
        "bidder_type": e.bidder_type,
        "ice": e.ice,
        "rc": e.rc,
        "rc_ville": e.rc_ville,
        "cnss": e.cnss if include_financial_pii else None,
        "patente": e.patente,
        "identifiant_fiscal": e.identifiant_fiscal if include_financial_pii else None,
        "rib": e.rib if include_financial_pii else None,
        "address": e.address,
        "city": e.city,
        "country": e.country,
        "representant_name": e.representant_name,
        "representant_qualite": e.representant_qualite,
        "representant_cin": e.representant_cin if include_financial_pii else None,
        "email": e.email,
        "phone": e.phone,
        "capital_mad": e.capital_mad,
        "banque_nom": e.banque_nom,
        "banque_agence": e.banque_agence,
        "sectors": list(e.sectors or []),
        "activities": list(e.activities or []),
        "is_primary": e.is_primary,
        "is_active": e.is_active,
        "pii_redacted": not include_financial_pii,
    }


_DOSSIER_PREFIXES = ("tender_prep:", "historical_dossier:")
_ENV_SUFFIX_RE = re.compile(r":(env[123])$")
_VALID_DOSSIER_OUTCOMES = frozenset({"in_progress", "submitted", "won", "lost", "cancelled", "archived"})
_ZIP_ENV_DIRS = {
    "env1": "Env_1_Administratif",
    "env2": "Env_2_Technique",
    "env3": "Env_3_Financier",
}
_ZIP_ENV_DIRS_2ENV = {
    "env1": "Env_1_Admin_Technique",
    "env2": "Env_2_Financier",
}


def _is_dossier_taxonomy(tax_code: Optional[str]) -> bool:
    code = str(tax_code or "")
    return code.startswith(_DOSSIER_PREFIXES)


def _dossier_envelope_key(tax_code: Optional[str]) -> Optional[str]:
    code = str(tax_code or "")
    if not _is_dossier_taxonomy(code):
        return None
    m = _ENV_SUFFIX_RE.search(code)
    return m.group(1) if m else None


def _is_dossier_root(f: DocFolder) -> bool:
    return _is_dossier_taxonomy(f.taxonomy_code) and _dossier_envelope_key(f.taxonomy_code) is None


def _infer_dossier_kind(f: DocFolder, *, has_children: bool = False) -> Optional[str]:
    if not _is_dossier_taxonomy(f.taxonomy_code):
        return None
    meta = f.dossier_meta if isinstance(f.dossier_meta, dict) else {}
    k = str(meta.get("kind") or "").lower().strip()
    if k in ("ao", "bdc"):
        return k
    name_up = (f.display_name or "").strip().upper()
    if name_up.startswith("BDC"):
        return "bdc"
    if name_up.startswith("AO"):
        return "ao"
    return "ao" if has_children else None


def _extract_portal_id_from_folder(f: DocFolder) -> Optional[int]:
    meta = f.dossier_meta if isinstance(f.dossier_meta, dict) else {}
    raw_pid = meta.get("portal_id")
    if raw_pid is not None and str(raw_pid).strip().isdigit():
        return int(raw_pid)
    code = str(f.taxonomy_code or "")
    if code.startswith("tender_prep:"):
        tail = code.split(":", 2)[1] if ":" in code else ""
        if tail.isdigit():
            return int(tail)
    return None


def _build_dossier_display_name(meta: Dict[str, Any], fallback_name: Optional[str] = None) -> str:
    prefix = "AO" if str(meta.get("kind") or "ao").lower() == "ao" else "BDC"
    ref = " ".join(str(meta.get("reference") or "").split())[:40]
    buyer = " ".join(str(meta.get("buyer_name") or "").split())[:70]
    year = meta.get("year")
    clean_fallback = " ".join(str(fallback_name or "").split())[:120]
    if clean_fallback:
        return clean_fallback[:175]
    if ref and buyer:
        return f"{prefix} {ref} — {buyer}"[:175]
    if ref:
        return f"{prefix} {ref}" + (f" ({year})" if year else "")
    if buyer:
        return f"{prefix} — {buyer}" + (f" ({year})" if year else "")
    return f"{prefix} ({year or 'Archive'})"


def _safe_zip_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "document").strip()).strip("_")
    return cleaned[:90] or "document"


def _serialize_folder(
    f: DocFolder,
    doc_count: int = 0,
    *,
    reusable_count: Optional[int] = None,
    tender_specific_count: int = 0,
    has_children: bool = False,
) -> Dict[str, Any]:
    eff_reusable = doc_count if reusable_count is None else reusable_count
    meta = dict(f.dossier_meta) if isinstance(f.dossier_meta, dict) else None
    return {
        "id": str(f.id),
        "parent_id": str(f.parent_id) if f.parent_id else None,
        "taxonomy_code": f.taxonomy_code,
        "display_name": f.display_name,
        "description": f.description,
        "sector_code": f.sector_code,
        "sort_order": f.sort_order,
        "is_system": f.is_system,
        "archived_at": f.archived_at.isoformat() if f.archived_at else None,
        "dossier_meta": meta,
        "is_dossier_folder": _is_dossier_taxonomy(f.taxonomy_code),
        "is_dossier_root": _is_dossier_root(f),
        "envelope_key": _dossier_envelope_key(f.taxonomy_code),
        "dossier_kind": _infer_dossier_kind(f, has_children=has_children),
        "reusable_count": eff_reusable,
        "tender_specific_count": tender_specific_count,
        "document_count": doc_count,
    }


def _serialize_document(
    d: CompanyDocument,
    folder_ids: List[str],
    current_version: Optional[CompanyDocumentVersion] = None,
) -> Dict[str, Any]:
    ev = evaluate_document_validity(
        verification_status=d.verification_status,
        validity_rule_type=d.validity_rule_type,
        issue_date=d.issue_date,
        expiry_date=d.expiry_date,
        next_review_date=d.next_review_date,
        max_age_days=365 if d.document_type_code in ("attestation_fiscale", "attestation_cnss", "auto_entrepreneur_reg") else None,
        estimated_lead_time_days=d.estimated_lead_time_days,
        needs_review_reason=d.needs_review_reason,
        is_tender_specific=d.is_tender_specific,
    )
    return {
        "id": str(d.id),
        "entity_id": str(d.entity_id),
        "document_type_code": d.document_type_code,
        "title": d.title,
        "issuing_authority": d.issuing_authority,
        "certificate_number": d.certificate_number,
        "language": d.language,
        "sensitivity_level": d.sensitivity_level,
        "scope_type": d.scope_type,
        "site_id": str(d.site_id) if d.site_id else None,
        "person_id": str(d.person_id) if d.person_id else None,
        "asset_id": str(d.asset_id) if d.asset_id else None,
        "product_id": str(d.product_id) if d.product_id else None,
        "sector_code": d.sector_code,
        "activity_covered": d.activity_covered,
        "geo_scope": d.geo_scope,
        "validity_rule_type": d.validity_rule_type,
        "applicable_rule_code": d.applicable_rule_code,
        "issue_date": d.issue_date.isoformat() if d.issue_date else None,
        "effective_date": d.effective_date.isoformat() if d.effective_date else None,
        "expiry_date": d.expiry_date.isoformat() if d.expiry_date else None,
        "next_review_date": d.next_review_date.isoformat() if d.next_review_date else None,
        "required_renewal_date": d.required_renewal_date.isoformat() if d.required_renewal_date else None,
        "last_verified_at": d.last_verified_at.isoformat() if d.last_verified_at else None,
        "estimated_lead_time_days": d.estimated_lead_time_days,
        "verification_status": d.verification_status,
        "verification_method": d.verification_method,
        "verified_by": d.verified_by,
        "confidence": d.confidence,
        "notes": d.notes,
        "metadata_json": dict(d.metadata_json or {}),
        "is_tender_specific": d.is_tender_specific,
        "source_portal_id": d.source_portal_id,
        "needs_review_reason": d.needs_review_reason,
        "folder_ids": folder_ids,
        "current_version": {
            "id": str(current_version.id),
            "version_number": current_version.version_number,
            "file_name": current_version.file_name,
            "mime_type": current_version.mime_type,
            "byte_size": current_version.byte_size,
            "sha256": current_version.sha256,
            "uploaded_by": current_version.uploaded_by,
            "created_at": current_version.created_at.isoformat() if current_version.created_at else None,
        } if current_version else None,
        "computed": {
            "status": ev.status,
            "risk_level": ev.risk_level,
            "urgency_bucket": ev.urgency_bucket,
            "days_remaining": ev.days_remaining,
            "lead_time_breached": ev.lead_time_breached,
            "reasons": ev.reasons,
        },
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
    }


def _serialize_request(r: DocAcquisitionRequest) -> Dict[str, Any]:
    guidance = get_procedure_guidance(r.document_type_code, workflow_path=r.workflow_path)
    return {
        "id": str(r.id),
        "document_id": str(r.document_id) if r.document_id else None,
        "entity_id": str(r.entity_id) if r.entity_id else None,
        "document_type_code": r.document_type_code,
        "title": r.title,
        "linked_portal_id": r.linked_portal_id,
        "workflow_path": r.workflow_path,
        "workflow_path_label": guidance["workflow_path_label"],
        "action_mode": guidance["action_mode"],
        "action_mode_label": guidance["action_mode_label"],
        "steps": guidance["steps"],
        "supporting_docs": guidance["supporting_docs"],
        "legal_note": guidance["legal_note"],
        "supports_docx": guidance["supports_docx"],
        "docx_is_optional": guidance["docx_is_optional"],
        "docx_label": guidance["docx_label"],
        "status": r.status,
        "authority_name": r.authority_name or guidance["issuer"],
        "authority_url": r.authority_url or guidance["portal_url"],
        "reference_number": r.reference_number,
        "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
        "expected_response_at": r.expected_response_at.isoformat() if r.expected_response_at else None,
        "due_date": r.due_date.isoformat() if r.due_date else None,
        "lead_time_verified": r.lead_time_verified,
        "estimated_lead_time_days": r.estimated_lead_time_days,
        "assigned_to": r.assigned_to,
        "checklist": list(r.checklist_json or []),
        "history": list(r.history_json or []),
        "notes": r.notes,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


# ==================== Payloads ====================

class FolderCreatePayload(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=180)
    parent_id: Optional[str] = None
    description: str = Field(default="", max_length=400)
    sort_order: int = 500


class FolderUpdatePayload(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=180)
    parent_id: Optional[str] = None
    description: Optional[str] = Field(default=None, max_length=400)
    sort_order: Optional[int] = None
    archived: Optional[bool] = None


class DocumentUpdatePayload(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=255)
    document_type_code: Optional[str] = None
    issuing_authority: Optional[str] = None
    certificate_number: Optional[str] = None
    activity_covered: Optional[str] = None
    geo_scope: Optional[str] = None
    scope_type: Optional[str] = None
    site_id: Optional[str] = None
    person_id: Optional[str] = None
    asset_id: Optional[str] = None
    product_id: Optional[str] = None
    sector_code: Optional[str] = None
    validity_rule_type: Optional[str] = None
    issue_date: Optional[str] = None
    effective_date: Optional[str] = None
    expiry_date: Optional[str] = None
    next_review_date: Optional[str] = None
    estimated_lead_time_days: Optional[int] = None
    amount_mad: Optional[float] = None
    verification_status: Optional[str] = None
    sensitivity_level: Optional[str] = None
    notes: Optional[str] = None
    folder_ids: Optional[List[str]] = None
    is_tender_specific: Optional[bool] = None
    clear_needs_review: bool = False


class DossierCreatePayload(BaseModel):
    kind: str = Field(..., min_length=2, max_length=8)
    reference: str = Field(default="", max_length=120)
    buyer_name: str = Field(default="", max_length=200)
    display_name: str = Field(default="", max_length=180)
    year: Optional[int] = Field(default=None, ge=1990, le=2100)
    outcome: str = Field(default="won", max_length=40)
    submission_date: Optional[str] = None
    award_amount_mad: Optional[float] = Field(default=None, ge=0)
    is_historical: bool = True
    portal_id: Optional[int] = None
    envelope_mode: str = Field(default="3_env", max_length=16)
    notes: str = Field(default="", max_length=1500)
    sector_code: Optional[str] = Field(default=None, max_length=64)


class DossierUpdatePayload(BaseModel):
    kind: Optional[str] = Field(default=None, min_length=2, max_length=8)
    reference: Optional[str] = Field(default=None, max_length=120)
    buyer_name: Optional[str] = Field(default=None, max_length=200)
    display_name: Optional[str] = Field(default=None, max_length=180)
    year: Optional[int] = Field(default=None, ge=1990, le=2100)
    outcome: Optional[str] = Field(default=None, max_length=40)
    submission_date: Optional[str] = None
    award_amount_mad: Optional[float] = Field(default=None, ge=0)
    is_historical: Optional[bool] = None
    portal_id: Optional[int] = None
    envelope_mode: Optional[str] = Field(default=None, max_length=16)
    notes: Optional[str] = Field(default=None, max_length=1500)
    sector_code: Optional[str] = Field(default=None, max_length=64)
    archived: Optional[bool] = None


class EntityPayload(BaseModel):
    entity_role: str = "consortium_member"
    legal_name: str = Field(..., min_length=1, max_length=255)
    legal_form: str = "sarl"
    bidder_type: str = "standard"
    ice: str = ""
    rc: str = ""
    rc_ville: str = ""
    cnss: str = ""
    patente: str = ""
    identifiant_fiscal: str = ""
    rib: str = ""
    address: str = ""
    city: str = ""
    representant_name: str = ""
    representant_qualite: str = "Gérant"
    representant_cin: str = ""
    email: str = ""
    phone: str = ""
    sectors: List[str] = Field(default_factory=list)
    activities: List[str] = Field(default_factory=list)


class ScopedObjectPayload(BaseModel):
    entity_id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=255)
    kind: str = ""
    identifier: str = ""
    extra: Dict[str, Any] = Field(default_factory=dict)


class AcquisitionCreatePayload(BaseModel):
    document_type_code: str
    document_id: Optional[str] = None
    entity_id: Optional[str] = None
    linked_portal_id: Optional[int] = None
    notes: str = ""


class AcquisitionUpdatePayload(BaseModel):
    status: str
    reference_number: Optional[str] = None
    note: str = ""


# ==================== Readiness & Taxonomy ====================

@router.get("/readiness")
async def get_readiness_dashboard(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if current_user.is_platform_admin:
        existing_rule = (await session.execute(select(ComplianceRule.id).limit(1))).scalar_one_or_none()
        if existing_rule is None:
            await seed_compliance_rules(session)
    entity = await ensure_primary_company_entity(session, _tenant_uuid(current_user))
    await ensure_tenant_folders(session, _tenant_uuid(current_user), list(entity.sectors or []))
    data = await compute_company_readiness(session, _tenant_uuid(current_user))
    await session.commit()
    return {"success": True, **data}


@router.get("/catalog")
async def get_taxonomy_catalog(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    rules = (
        await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
    ).scalars().all()
    if not rules and current_user.is_platform_admin:
        await seed_compliance_rules(session)
        rules = (
            await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
        ).scalars().all()
    await session.commit()
    return {
        "success": True,
        "sectors": [{"code": k, "label": v} for k, v in SECTOR_LABELS.items()],
        "doc_types": [
            {"code": k, "label": v["label"], "folder": v["folder"], "sensitivity": v["sensitivity"]}
            for k, v in sorted(DOC_TYPE_META.items(), key=lambda kv: kv[1]["label"])
        ],
        "rules_count": len(rules),
    }


# ==================== Folders ====================

@router.get("/folders")
async def list_folders(
    include_archived: bool = Query(default=False),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    entity = await ensure_primary_company_entity(session, _tenant_uuid(current_user))
    await ensure_tenant_folders(session, _tenant_uuid(current_user), list(entity.sectors or []))
    stmt = select(DocFolder).where(DocFolder.tenant_id == _tenant_uuid(current_user))
    if not include_archived:
        stmt = stmt.where(DocFolder.archived_at.is_(None))
    folders = (await session.execute(stmt.order_by(DocFolder.sort_order, DocFolder.display_name))).scalars().all()
    links = (
        await session.execute(
            select(DocFolderLink).where(DocFolderLink.tenant_id == _tenant_uuid(current_user))
        )
    ).scalars().all()
    active_docs = (
        await session.execute(
            select(CompanyDocument.id, CompanyDocument.is_tender_specific).where(
                CompanyDocument.tenant_id == _tenant_uuid(current_user),
                CompanyDocument.archived_at.is_(None),
            )
        )
    ).all()
    doc_tender_flag: Dict[uuid.UUID, bool] = {row[0]: bool(row[1]) for row in active_docs}

    children_by_parent: Dict[uuid.UUID, List[uuid.UUID]] = {}
    for f in folders:
        if f.parent_id:
            children_by_parent.setdefault(f.parent_id, []).append(f.id)

    docs_by_folder: Dict[uuid.UUID, Set[uuid.UUID]] = {}
    for lk in links:
        if lk.document_id in doc_tender_flag:
            docs_by_folder.setdefault(lk.folder_id, set()).add(lk.document_id)

    serialized_folders: List[Dict[str, Any]] = []
    for f in folders:
        child_ids = children_by_parent.get(f.id, [])
        doc_ids: Set[uuid.UUID] = set(docs_by_folder.get(f.id, set()))
        # Roll up child envelope docs onto root dossier folders so counts reflect all pieces in the dossier
        if _is_dossier_root(f) and child_ids:
            for cid in child_ids:
                doc_ids.update(docs_by_folder.get(cid, set()))
        t_spec_cnt = sum(1 for did in doc_ids if doc_tender_flag.get(did))
        reus_cnt = len(doc_ids) - t_spec_cnt
        serialized_folders.append(
            _serialize_folder(
                f,
                len(doc_ids),
                reusable_count=reus_cnt,
                tender_specific_count=t_spec_cnt,
                has_children=bool(child_ids),
            )
        )
    await session.commit()
    return {
        "success": True,
        "folders": serialized_folders,
    }


@router.get("/dossiers")
async def list_dossiers(
    kind: str = Query(default="all"),
    lifecycle: str = Query(default="all"),
    year: Optional[int] = Query(default=None),
    outcome: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    include_archived: bool = Query(default=False),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """List live (`tender_prep:*`) and historical (`historical_dossier:*`) AO/BDC dossiers."""
    stmt = select(DocFolder).where(DocFolder.tenant_id == _tenant_uuid(current_user))
    if not include_archived:
        stmt = stmt.where(DocFolder.archived_at.is_(None))
    all_folders = (
        await session.execute(stmt.order_by(DocFolder.updated_at.desc(), DocFolder.display_name))
    ).scalars().all()

    dossier_folders = [f for f in all_folders if _is_dossier_taxonomy(f.taxonomy_code)]
    roots = [f for f in dossier_folders if _is_dossier_root(f)]
    children_by_parent: Dict[uuid.UUID, List[DocFolder]] = {}
    for f in dossier_folders:
        if f.parent_id and not _is_dossier_root(f):
            children_by_parent.setdefault(f.parent_id, []).append(f)

    # Load linked active docs & metadata for counts and search
    links = (
        await session.execute(
            select(DocFolderLink).where(DocFolderLink.tenant_id == _tenant_uuid(current_user))
        )
    ).scalars().all()
    active_docs = (
        await session.execute(
            select(
                CompanyDocument.id,
                CompanyDocument.is_tender_specific,
                CompanyDocument.metadata_json,
                CompanyDocument.sensitivity_level,
                CompanyDocument.document_type_code,
            ).where(
                CompanyDocument.tenant_id == _tenant_uuid(current_user),
                CompanyDocument.archived_at.is_(None),
            )
        )
    ).all()
    doc_info: Dict[uuid.UUID, Dict[str, Any]] = {
        row[0]: {
            "is_tender_specific": bool(row[1]),
            "is_signed_final": bool((row[2] or {}).get("is_signed_final")),
            "sensitivity_level": row[3],
            "document_type_code": str(row[4] or ""),
        }
        for row in active_docs
    }
    docs_by_folder: Dict[uuid.UUID, Set[uuid.UUID]] = {}
    for lk in links:
        if lk.document_id in doc_info:
            docs_by_folder.setdefault(lk.folder_id, set()).add(lk.document_id)

    # Enrich live `tender_prep:*` dossiers with Tender & Buyer info when available
    portal_ids = sorted({pid for pid in (_extract_portal_id_from_folder(r) for r in roots) if pid})
    tenders_by_pid: Dict[int, Dict[str, Any]] = {}
    if portal_ids:
        t_rows = (
            await session.execute(
                select(
                    Tender.portal_id,
                    Tender.reference,
                    Tender.title,
                    Tender.source_type,
                    Tender.deadline_at,
                    Buyer.official_name,
                )
                .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
                .where(Tender.portal_id.in_(portal_ids))
            )
        ).all()
        for pid, ref, t_title, s_type, dl, buyer_nm in t_rows:
            tenders_by_pid[int(pid)] = {
                "reference": ref or "",
                "title": t_title or "",
                "source_type": (s_type or "ao").lower(),
                "deadline_at": dl.isoformat() if dl else None,
                "year": dl.year if dl else None,
                "buyer_name": buyer_nm or "",
            }

    from src.engine.compliance.prep_folder_service import STARTER_VAULT_CODES

    active_dossier_count = sum(
        1 for rr in roots
        if str(rr.taxonomy_code or "").startswith("tender_prep:")
        and not bool((rr.dossier_meta or {}).get("is_historical"))
    )
    kind_filter = (kind or "all").strip().lower()
    life_filter = (lifecycle or "all").strip().lower()
    outcome_filter = (outcome or "").strip().lower()
    q_filter = (q or "").strip().lower()

    dossiers_out: List[Dict[str, Any]] = []
    for r in roots:
        meta = dict(r.dossier_meta) if isinstance(r.dossier_meta, dict) else {}
        child_list = sorted(
            children_by_parent.get(r.id, []),
            key=lambda c: (c.sort_order, _dossier_envelope_key(c.taxonomy_code) or "", c.display_name),
        )
        pid = _extract_portal_id_from_folder(r)
        t_info = tenders_by_pid.get(pid) if pid else None

        eff_kind = (
            meta.get("kind")
            or (t_info["source_type"] if t_info else None)
            or _infer_dossier_kind(r, has_children=bool(child_list))
            or "ao"
        ).lower()
        eff_is_hist = bool(
            meta["is_historical"]
            if "is_historical" in meta
            else str(r.taxonomy_code or "").startswith("historical_dossier:")
        )
        eff_ref = str(meta.get("reference") or (t_info["reference"] if t_info else "") or "").strip()
        eff_buyer = str(meta.get("buyer_name") or (t_info["buyer_name"] if t_info else "") or "").strip()
        eff_year = meta.get("year") or (t_info["year"] if t_info else None) or (r.created_at.year if r.created_at else None)
        eff_outcome = str(meta.get("outcome") or ("archived" if eff_is_hist else "in_progress")).lower()
        eff_env_mode = str(meta.get("envelope_mode") or ("2_env" if len(child_list) == 2 else "3_env"))

        if kind_filter in ("ao", "bdc") and eff_kind != kind_filter:
            continue
        if life_filter == "historical" and not eff_is_hist:
            continue
        if life_filter == "active" and eff_is_hist:
            continue
        if year is not None and eff_year != year:
            continue
        if outcome_filter and outcome_filter != "all" and eff_outcome != outcome_filter:
            continue
        if q_filter:
            haystack = " ".join([
                r.display_name or "",
                eff_ref,
                eff_buyer,
                str(meta.get("notes") or ""),
                str(t_info["title"] if t_info else ""),
            ]).lower()
            if q_filter not in haystack:
                continue

        all_doc_ids: Set[uuid.UUID] = set(docs_by_folder.get(r.id, set()))
        envelopes_out: List[Dict[str, Any]] = []
        for ch in child_list:
            c_docs = docs_by_folder.get(ch.id, set())
            all_doc_ids.update(c_docs)
            c_tspec = sum(1 for did in c_docs if doc_info[did]["is_tender_specific"])
            envelopes_out.append({
                "id": str(ch.id),
                "envelope_key": _dossier_envelope_key(ch.taxonomy_code),
                "display_name": ch.display_name,
                "document_count": len(c_docs),
                "tender_specific_count": c_tspec,
                "reusable_count": len(c_docs) - c_tspec,
            })

        tspec_cnt = sum(1 for did in all_doc_ids if doc_info[did]["is_tender_specific"])
        signed_cnt = sum(1 for did in all_doc_ids if doc_info[did]["is_signed_final"])
        reus_cnt = len(all_doc_ids) - tspec_cnt
        starter_codes_linked = {
            doc_info[did]["document_type_code"]
            for did in all_doc_ids
            if (not doc_info[did]["is_tender_specific"]) and doc_info[did]["document_type_code"] in STARTER_VAULT_CODES
        }

        dossiers_out.append({
            "id": str(r.id),
            "taxonomy_code": r.taxonomy_code,
            "display_name": r.display_name,
            "kind": eff_kind,
            "is_historical": eff_is_hist,
            "reference": eff_ref,
            "buyer_name": eff_buyer,
            "year": int(eff_year) if eff_year else None,
            "outcome": eff_outcome,
            "submission_date": meta.get("submission_date") or (t_info["deadline_at"][:10] if t_info and t_info["deadline_at"] else None),
            "award_amount_mad": meta.get("award_amount_mad"),
            "portal_id": pid,
            "envelope_mode": eff_env_mode,
            "sector_code": r.sector_code,
            "notes": str(meta.get("notes") or ""),
            "archived_at": r.archived_at.isoformat() if r.archived_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "total_docs": len(all_doc_ids),
            "reusable_count": reus_cnt,
            "tender_specific_count": tspec_cnt,
            "signed_final_count": signed_cnt,
            "starter_vault_ready": len(starter_codes_linked),
            "starter_vault_total": len(STARTER_VAULT_CODES),
            "envelopes": envelopes_out,
            "dossier_meta": meta or None,
        })

    available_years = sorted({d["year"] for d in dossiers_out if d.get("year")}, reverse=True)
    return {
        "success": True,
        "active_dossier_count": active_dossier_count,
        "dossiers": dossiers_out,
        "years": available_years,
    }


@router.post("/dossiers")
async def create_dossier(
    payload: DossierCreatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Create a standalone (off-platform/historical or manual) AO or BDC dossier folder."""
    from src.engine.compliance.prep_folder_service import _ENV_LABELS, _ENV_LABELS_2ENV

    kind = payload.kind.strip().lower()
    if kind not in ("ao", "bdc"):
        raise HTTPException(status_code=400, detail="Type de dossier invalide (ao ou bdc).")
    outcome = (payload.outcome or "won").strip().lower()
    if outcome not in _VALID_DOSSIER_OUTCOMES:
        raise HTTPException(status_code=400, detail=f"Statut invalide : {outcome}")
    env_mode = "2_env" if str(payload.envelope_mode or "").strip().lower() == "2_env" else "3_env"
    sub_date = _parse_date_opt(payload.submission_date) if payload.submission_date else None
    eff_year = payload.year or (sub_date.year if sub_date else date.today().year)

    meta: Dict[str, Any] = {
        "kind": kind,
        "is_historical": bool(payload.is_historical),
        "reference": payload.reference.strip()[:120],
        "buyer_name": payload.buyer_name.strip()[:200],
        "year": int(eff_year),
        "outcome": outcome,
        "submission_date": sub_date.isoformat() if sub_date else None,
        "award_amount_mad": float(payload.award_amount_mad) if payload.award_amount_mad is not None else None,
        "portal_id": int(payload.portal_id) if payload.portal_id else None,
        "envelope_mode": env_mode,
        "notes": payload.notes.strip()[:1500],
    }
    display_name = _build_dossier_display_name(meta, fallback_name=payload.display_name)
    tax_code = f"historical_dossier:{uuid.uuid4().hex[:8]}"

    root = DocFolder(
        tenant_id=_tenant_uuid(current_user),
        taxonomy_code=tax_code,
        display_name=display_name,
        description=f"{'AO' if kind == 'ao' else 'BDC'} {'historique' if meta['is_historical'] else 'en cours'} — {meta['buyer_name'] or meta['reference'] or 'Dossier'}".strip()[:400],
        sector_code=payload.sector_code or None,
        sort_order=200 if kind == "ao" else 210,
        is_system=False,
        dossier_meta=meta,
    )
    session.add(root)
    await session.flush()

    envelopes_out: List[Dict[str, Any]] = []
    if kind == "ao":
        labels = _ENV_LABELS_2ENV if env_mode == "2_env" else _ENV_LABELS
        for idx, (env_key, env_label) in enumerate(labels.items(), start=1):
            ch = DocFolder(
                tenant_id=_tenant_uuid(current_user),
                parent_id=root.id,
                taxonomy_code=f"{tax_code}:{env_key}",
                display_name=env_label,
                description=f"Enveloppe {env_key} — {display_name}"[:400],
                sector_code=payload.sector_code or None,
                sort_order=idx * 10,
                is_system=False,
            )
            session.add(ch)
            await session.flush()
            envelopes_out.append({
                "id": str(ch.id),
                "envelope_key": env_key,
                "display_name": ch.display_name,
                "document_count": 0,
                "tender_specific_count": 0,
                "reusable_count": 0,
            })

    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="folder_created",
        target_type="doc_folder",
        target_id=str(root.id),
        after_json={"display_name": root.display_name, "taxonomy_code": tax_code, "kind": kind, "is_historical": meta["is_historical"]},
    )
    await session.commit()
    return {
        "success": True,
        "dossier": {
            "id": str(root.id),
            "taxonomy_code": root.taxonomy_code,
            "display_name": root.display_name,
            "kind": kind,
            "is_historical": meta["is_historical"],
            "reference": meta["reference"],
            "buyer_name": meta["buyer_name"],
            "year": meta["year"],
            "outcome": meta["outcome"],
            "submission_date": meta["submission_date"],
            "award_amount_mad": meta["award_amount_mad"],
            "portal_id": meta["portal_id"],
            "envelope_mode": env_mode,
            "sector_code": root.sector_code,
            "notes": meta["notes"],
            "total_docs": 0,
            "reusable_count": 0,
            "tender_specific_count": 0,
            "signed_final_count": 0,
            "envelopes": envelopes_out,
            "dossier_meta": meta,
        },
        "folder": _serialize_folder(root, 0, has_children=bool(envelopes_out)),
    }


@router.patch("/dossiers/{folder_id}")
async def update_dossier(
    folder_id: str,
    payload: DossierUpdatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Update metadata (buyer, ref, outcome, amount, notes, display name) on an AO/BDC dossier."""
    fid = _parse_uuid(folder_id, "folder_id")
    root = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.id == fid,
                DocFolder.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not root or not _is_dossier_root(root):
        raise HTTPException(status_code=404, detail="Dossier AO/BDC introuvable.")

    before = {"display_name": root.display_name, "dossier_meta": dict(root.dossier_meta or {})}
    meta = dict(root.dossier_meta or {})
    if payload.kind is not None:
        k = payload.kind.strip().lower()
        if k not in ("ao", "bdc"):
            raise HTTPException(status_code=400, detail="Type invalide (ao ou bdc).")
        meta["kind"] = k
    elif "kind" not in meta:
        meta["kind"] = _infer_dossier_kind(root) or "ao"
    if payload.reference is not None:
        meta["reference"] = payload.reference.strip()[:120]
    if payload.buyer_name is not None:
        meta["buyer_name"] = payload.buyer_name.strip()[:200]
    if payload.year is not None:
        meta["year"] = int(payload.year)
    if payload.outcome is not None:
        oc = payload.outcome.strip().lower()
        if oc not in _VALID_DOSSIER_OUTCOMES:
            raise HTTPException(status_code=400, detail=f"Statut invalide : {oc}")
        meta["outcome"] = oc
    if payload.submission_date is not None:
        meta["submission_date"] = _parse_date_opt(payload.submission_date).isoformat() if payload.submission_date else None
    if payload.award_amount_mad is not None:
        meta["award_amount_mad"] = float(payload.award_amount_mad)
    if payload.is_historical is not None:
        meta["is_historical"] = bool(payload.is_historical)
    if payload.portal_id is not None:
        meta["portal_id"] = int(payload.portal_id) if payload.portal_id else None
    if payload.envelope_mode is not None:
        meta["envelope_mode"] = "2_env" if payload.envelope_mode.strip().lower() == "2_env" else "3_env"
    if payload.notes is not None:
        meta["notes"] = payload.notes.strip()[:1500]

    root.dossier_meta = meta
    if payload.display_name is not None and payload.display_name.strip():
        root.display_name = payload.display_name.strip()[:180]
    else:
        root.display_name = _build_dossier_display_name(meta, fallback_name=None)
    if payload.sector_code is not None:
        root.sector_code = payload.sector_code or None
    if payload.archived is not None:
        root.archived_at = datetime.now(timezone.utc) if payload.archived else None

    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="folder_updated",
        target_type="doc_folder",
        target_id=str(root.id),
        before_json=before,
        after_json={"display_name": root.display_name, "dossier_meta": meta},
    )
    await session.commit()
    return {"success": True, "folder": _serialize_folder(root, 0)}


def _expected_deliverables_for_dossier(kind: str, is_historical: bool, envelope_mode: str) -> List[tuple]:
    """Return expected tender-specific `(doc_type_code, label, envelope_key)` slots for a dossier."""
    from src.engine.compliance.prep_folder_service import resolve_envelope_key

    if kind == "bdc":
        if is_historical:
            rows = [
                ("bon_commande_signe", "Bon de commande (BC) signé / notifié"),
                ("devis_bdc", "Devis chiffré BDC (Art. 91)"),
                ("pv_reception_provisoire", "PV de réception provisoire"),
                ("decompte_facture", "Facture / décompte"),
            ]
        else:
            rows = [
                ("devis_bdc", "Devis chiffré BDC (Art. 91)"),
                ("cps_rc_signed", "CPS / cahier des charges signé"),
                ("technical_offer", "Fiche technique / offre"),
            ]
        return [(code, label, "flat") for code, label in rows]

    if is_historical:
        rows = [
            ("marche_signe", "Marché signé / approuvé"),
            ("ordre_service", "Ordre de service (OS)"),
            ("cautionnement_definitif", "Cautionnement définitif"),
            ("memoire_technique_depose", "Mémoire technique déposé"),
            ("pv_reception_provisoire", "PV de réception provisoire"),
            ("pv_reception_definitive", "PV de réception définitive"),
            ("offre_financiere_signee", "Offre financière signée"),
            ("decompte_facture", "Décompte / facture / attachement"),
        ]
    else:
        rows = [
            ("cps_rc_signed", "CPS & RC paraphés et signés"),
            ("cautionnement_provisoire", "Cautionnement provisoire (Art. 24)"),
            ("technical_offer", "Mémoire / offre technique"),
            ("acte_engagement", "Acte d'engagement signé"),
            ("bpde", "BPDE chiffré"),
        ]
    return [(code, label, resolve_envelope_key(code, envelope_mode=envelope_mode)) for code, label in rows]


@router.get("/dossiers/{folder_id}/checklist")
async def get_dossier_checklist(
    folder_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return guided 2-zone checklist (auto-injected Vault assets + tender-specific deliverables) for any dossier."""
    from src.engine.compliance.prep_folder_service import STARTER_VAULT_DEFS, STARTER_VAULT_CODES
    from src.engine.compliance.taxonomy import get_label_for_doc_type

    fid = _parse_uuid(folder_id, "folder_id")
    tid = _tenant_uuid(current_user)
    root = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.id == fid,
                DocFolder.tenant_id == tid,
                DocFolder.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not root or not _is_dossier_taxonomy(root.taxonomy_code):
        raise HTTPException(status_code=404, detail="Dossier AO/BDC introuvable.")
    if not _is_dossier_root(root) and root.parent_id:
        par = (
            await session.execute(
                select(DocFolder).where(DocFolder.id == root.parent_id, DocFolder.tenant_id == tid)
            )
        ).scalar_one_or_none()
        if par:
            root = par

    children = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.tenant_id == tid,
                DocFolder.parent_id == root.id,
                DocFolder.archived_at.is_(None),
            ).order_by(DocFolder.sort_order, DocFolder.display_name)
        )
    ).scalars().all()
    meta = dict(root.dossier_meta) if isinstance(root.dossier_meta, dict) else {}
    kind = str(meta.get("kind") or _infer_dossier_kind(root, has_children=bool(children)) or "ao").lower()
    is_hist = bool(
        meta["is_historical"]
        if "is_historical" in meta
        else str(root.taxonomy_code or "").startswith("historical_dossier:")
    )
    env_mode = str(meta.get("envelope_mode") or ("2_env" if len(children) == 2 else "3_env"))

    folder_ids = [root.id] + [c.id for c in children]
    links = (
        await session.execute(
            select(DocFolderLink).where(DocFolderLink.tenant_id == tid, DocFolderLink.folder_id.in_(folder_ids))
        )
    ).scalars().all()
    linked_doc_ids = {lk.document_id for lk in links}

    # Fetch tenant's active permanent docs (for starter Vault status even if not yet linked) + all docs linked to this dossier
    all_relevant_docs = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == tid,
                CompanyDocument.archived_at.is_(None),
                (CompanyDocument.is_tender_specific.is_(False)) | (CompanyDocument.id.in_(list(linked_doc_ids) or [uuid.UUID(int=0)])),
            ).order_by(CompanyDocument.updated_at.desc())
        )
    ).scalars().all()

    allowed_sens = allowed_sensitivities_for_user(current_user)
    best_perm_by_code: Dict[str, CompanyDocument] = {}
    dossier_docs_by_code: Dict[str, CompanyDocument] = {}
    linked_perm_extra: List[CompanyDocument] = []
    restricted_hidden_count = 0
    for d in all_relevant_docs:
        if (not d.is_tender_specific) and d.document_type_code not in best_perm_by_code:
            best_perm_by_code[d.document_type_code] = d
        if d.id in linked_doc_ids:
            if not _can_access_sensitivity(current_user, d.sensitivity_level):
                restricted_hidden_count += 1
                continue
            if d.document_type_code not in dossier_docs_by_code:
                dossier_docs_by_code[d.document_type_code] = d
            if (not d.is_tender_specific) and d.document_type_code not in STARTER_VAULT_CODES:
                linked_perm_extra.append(d)

    def _doc_state(d: Optional[CompanyDocument]) -> str:
        if d is None:
            return "missing"
        ev = evaluate_document_validity(
            verification_status=d.verification_status,
            validity_rule_type=d.validity_rule_type,
            issue_date=d.issue_date,
            expiry_date=d.expiry_date,
            next_review_date=d.next_review_date,
            max_age_days=365 if d.document_type_code in ("attestation_fiscale", "attestation_cnss", "auto_entrepreneur_reg") else None,
            estimated_lead_time_days=d.estimated_lead_time_days,
            needs_review_reason=d.needs_review_reason,
            is_tender_specific=d.is_tender_specific,
        )
        if ev.status == "compliant":
            return "ready"
        if ev.status == "awaiting_verification":
            return "pending_review"
        if ev.status == "expiring_before_required_stage":
            return "expiring"
        if ev.status in ("expired", "max_age_exceeded"):
            return "expired"
        return "pending_review"

    permanent_injected: List[Dict[str, Any]] = []
    for code, label in STARTER_VAULT_DEFS:
        doc_obj = best_perm_by_code.get(code)
        restricted = bool(doc_obj and not _can_access_sensitivity(current_user, doc_obj.sensitivity_level))
        permanent_injected.append({
            "document_type_code": code,
            "label": label,
            "state": _doc_state(doc_obj) if not restricted else "restricted",
            "document_id": str(doc_obj.id) if (doc_obj and not restricted) else None,
            "title": doc_obj.title if (doc_obj and not restricted) else None,
            "is_linked": bool(doc_obj and doc_obj.id in linked_doc_ids),
            "is_core": True,
        })
    for ed in linked_perm_extra:
        permanent_injected.append({
            "document_type_code": ed.document_type_code,
            "label": get_label_for_doc_type(ed.document_type_code) or ed.title,
            "state": _doc_state(ed),
            "document_id": str(ed.id),
            "title": ed.title,
            "is_linked": True,
            "is_core": False,
        })

    specific_deliverables: List[Dict[str, Any]] = []
    for code, label, env_k in _expected_deliverables_for_dossier(kind, is_hist, env_mode):
        hit = dossier_docs_by_code.get(code)
        if hit and hit.is_tender_specific:
            present = True
            hit_id = str(hit.id)
            hit_title = hit.title
            hit_signed = bool((hit.metadata_json or {}).get("is_signed_final"))
        elif hit and not hit.is_tender_specific and code in ("pv_reception_provisoire", "pv_reception_definitive", "technical_reference"):
            present = True
            hit_id = str(hit.id)
            hit_title = hit.title
            hit_signed = bool((hit.metadata_json or {}).get("is_signed_final"))
        else:
            present = False
            hit_id = None
            hit_title = None
            hit_signed = False
        specific_deliverables.append({
            "document_type_code": code,
            "label": label,
            "envelope_key": env_k,
            "present": present,
            "document_id": hit_id,
            "title": hit_title,
            "is_signed_final": hit_signed,
        })

    return {
        "success": True,
        "dossier": {
            "id": str(root.id),
            "display_name": root.display_name,
            "kind": kind,
            "is_historical": is_hist,
            "reference": str(meta.get("reference") or ""),
            "buyer_name": str(meta.get("buyer_name") or ""),
            "year": meta.get("year"),
            "outcome": str(meta.get("outcome") or ("archived" if is_hist else "in_progress")),
            "envelope_mode": env_mode,
            "award_amount_mad": meta.get("award_amount_mad"),
            "portal_id": _extract_portal_id_from_folder(root),
            "document_count": len(linked_doc_ids),
        },
        "envelopes": [
            {
                "id": str(ch.id),
                "envelope_key": _dossier_envelope_key(ch.taxonomy_code),
                "display_name": ch.display_name,
                "document_count": sum(1 for lk in links if lk.folder_id == ch.id),
            }
            for ch in children
        ],
        "permanent_injected": permanent_injected,
        "specific_deliverables": specific_deliverables,
        "restricted_hidden_count": restricted_hidden_count,
    }


@router.get("/folders/{folder_id}/pack-zip")
async def export_dossier_folder_pack_zip(
    folder_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Response:
    """Export any AO/BDC dossier folder (or envelope) as a structured ZIP honoring RBAC sensitivity."""
    fid = _parse_uuid(folder_id, "folder_id")
    folder = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.id == fid,
                DocFolder.tenant_id == _tenant_uuid(current_user),
                DocFolder.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not folder:
        raise HTTPException(status_code=404, detail="Dossier introuvable.")

    child_folders = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.tenant_id == _tenant_uuid(current_user),
                DocFolder.parent_id == folder.id,
                DocFolder.archived_at.is_(None),
            ).order_by(DocFolder.sort_order, DocFolder.display_name)
        )
    ).scalars().all()

    meta = folder.dossier_meta if isinstance(folder.dossier_meta, dict) else {}
    env_mode = str(meta.get("envelope_mode") or ("2_env" if len(child_folders) == 2 else "3_env"))
    dir_map = _ZIP_ENV_DIRS_2ENV if env_mode == "2_env" else _ZIP_ENV_DIRS

    folder_prefixes: Dict[uuid.UUID, str] = {}
    if _dossier_envelope_key(folder.taxonomy_code):
        folder_prefixes[folder.id] = ""
    else:
        folder_prefixes[folder.id] = ""
        for ch in child_folders:
            ek = _dossier_envelope_key(ch.taxonomy_code)
            folder_prefixes[ch.id] = dir_map.get(ek, _safe_zip_name(ch.display_name)) if ek else _safe_zip_name(ch.display_name)

    target_folder_ids = list(folder_prefixes.keys())
    links = (
        await session.execute(
            select(DocFolderLink).where(
                DocFolderLink.tenant_id == _tenant_uuid(current_user),
                DocFolderLink.folder_id.in_(target_folder_ids),
            )
        )
    ).scalars().all()
    if not links:
        raise HTTPException(status_code=404, detail="Ce dossier ne contient aucun document exportable.")

    doc_ids = sorted({lk.document_id for lk in links})
    docs = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == _tenant_uuid(current_user),
                CompanyDocument.archived_at.is_(None),
                CompanyDocument.id.in_(doc_ids),
            )
        )
    ).scalars().all()
    docs_by_id = {d.id: d for d in docs}

    ver_ids = [d.current_version_id for d in docs if d.current_version_id]
    versions: Dict[uuid.UUID, CompanyDocumentVersion] = {}
    if ver_ids:
        vrows = (
            await session.execute(
                select(CompanyDocumentVersion).where(
                    CompanyDocumentVersion.tenant_id == _tenant_uuid(current_user),
                    CompanyDocumentVersion.id.in_(ver_ids),
                )
            )
        ).scalars().all()
        versions = {v.id: v for v in vrows}

    allowed_sens = allowed_sensitivities_for_user(current_user)
    buf = io.BytesIO()
    manifest_files: List[Dict[str, Any]] = []
    warnings: List[str] = []
    restricted_count = 0
    used_paths: Set[str] = set()
    placed_doc_folder: Set[tuple] = set()

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for lk in links:
            d = docs_by_id.get(lk.document_id)
            if not d:
                continue
            key = (d.id, lk.folder_id)
            if key in placed_doc_folder:
                continue
            placed_doc_folder.add(key)
            if normalize_sensitivity(d.sensitivity_level) not in allowed_sens:
                restricted_count += 1
                continue
            ver = versions.get(d.current_version_id) if d.current_version_id else None
            if not ver or not ver.storage_rel_path:
                warnings.append(f"Fichier manquant pour « {d.title} ».")
                continue
            try:
                raw_bytes = _storage.read_bytes(_tenant_uuid(current_user), ver.storage_rel_path)
            except Exception:
                warnings.append(f"Lecture impossible pour « {d.title} » ({ver.file_name}).")
                continue

            prefix_dir = folder_prefixes.get(lk.folder_id, "")
            fname = _safe_zip_name(ver.file_name or d.title)
            arc_path = f"{prefix_dir}/{fname}" if prefix_dir else fname
            if arc_path in used_paths:
                stem, dot, ext = fname.rpartition(".")
                idx = 2
                while True:
                    cand = f"{stem}_{idx}.{ext}" if dot else f"{fname}_{idx}"
                    arc_cand = f"{prefix_dir}/{cand}" if prefix_dir else cand
                    if arc_cand not in used_paths:
                        arc_path = arc_cand
                        break
                    idx += 1
            used_paths.add(arc_path)
            zf.writestr(arc_path, raw_bytes)
            manifest_files.append({
                "path": arc_path,
                "document_id": str(d.id),
                "title": d.title,
                "document_type_code": d.document_type_code,
                "is_tender_specific": bool(d.is_tender_specific),
                "is_signed_final": bool((d.metadata_json or {}).get("is_signed_final")),
                "version": ver.version_number,
                "sha256": ver.sha256,
            })

        manifest = {
            "dossier": folder.display_name,
            "folder_id": str(folder.id),
            "taxonomy_code": folder.taxonomy_code,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "exported_by": current_user.email,
            "files_count": len(manifest_files),
            "restricted_omitted_count": restricted_count,
            "warnings": warnings,
            "files": manifest_files,
        }
        zf.writestr("00_manifeste.json", json.dumps(manifest, ensure_ascii=False, indent=2))

    zip_slug = _safe_zip_name(meta.get("reference") or folder.display_name)[:60]
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="dossier_{zip_slug}.zip"'},
    )


@router.post("/folders")
async def create_folder(
    payload: FolderCreatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    parent_uuid = _parse_uuid(payload.parent_id, "parent_id") if payload.parent_id else None
    f = DocFolder(
        tenant_id=_tenant_uuid(current_user),
        parent_id=parent_uuid,
        taxonomy_code=None,  # custom folder
        display_name=payload.display_name.strip(),
        description=payload.description.strip(),
        sort_order=payload.sort_order,
        is_system=False,
    )
    session.add(f)
    await session.flush()
    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="folder_created",
        target_type="doc_folder",
        target_id=str(f.id),
        after_json={"display_name": f.display_name},
    )
    await session.commit()
    await session.refresh(f)
    return {"success": True, "folder": _serialize_folder(f, 0)}


@router.patch("/folders/{folder_id}")
async def update_folder(
    folder_id: str,
    payload: FolderUpdatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    fid = _parse_uuid(folder_id, "folder_id")
    f = (
        await session.execute(
            select(DocFolder).where(DocFolder.id == fid, DocFolder.tenant_id == _tenant_uuid(current_user))
        )
    ).scalar_one_or_none()
    if not f:
        raise HTTPException(status_code=404, detail="Dossier introuvable.")
    before = {"display_name": f.display_name, "archived": bool(f.archived_at)}
    if payload.display_name is not None:
        # User-facing rename NEVER modifies `taxonomy_code`!
        f.display_name = payload.display_name.strip()
    if payload.description is not None:
        f.description = payload.description.strip()
    if payload.sort_order is not None:
        f.sort_order = payload.sort_order
    if payload.parent_id is not None:
        f.parent_id = _parse_uuid(payload.parent_id, "parent_id") if payload.parent_id else None
    if payload.archived is not None:
        f.archived_at = datetime.now(timezone.utc) if payload.archived else None
    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="folder_updated",
        target_type="doc_folder",
        target_id=str(f.id),
        before_json=before,
        after_json={"display_name": f.display_name, "archived": bool(f.archived_at)},
    )
    await session.commit()
    await session.refresh(f)
    return {"success": True, "folder": _serialize_folder(f)}


@router.delete("/folders/{folder_id}")
async def delete_folder(
    folder_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Removes a folder from the vault sidebar.

    Empty custom folders are deleted permanently; system folders or folders containing
    documents are soft-archived (`archived_at`) so documents stay safe in "Tous les documents"
    and taxonomy folders are not re-created automatically on refresh.
    """
    fid = _parse_uuid(folder_id, "folder_id")
    f = (
        await session.execute(
            select(DocFolder).where(DocFolder.id == fid, DocFolder.tenant_id == _tenant_uuid(current_user))
        )
    ).scalar_one_or_none()
    if not f:
        raise HTTPException(status_code=404, detail="Dossier introuvable.")

    links = (
        await session.execute(
            select(DocFolderLink).where(
                DocFolderLink.folder_id == fid,
                DocFolderLink.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalars().all()
    children = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.parent_id == fid,
                DocFolder.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalars().all()
    for child in children:
        child.parent_id = f.parent_id

    before = {"display_name": f.display_name, "is_system": bool(f.is_system), "doc_count": len(links)}
    if not f.is_system and len(links) == 0:
        await session.delete(f)
        mode = "deleted"
    else:
        f.archived_at = datetime.now(timezone.utc)
        mode = "archived"

    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action=f"folder_{mode}",
        target_type="doc_folder",
        target_id=str(fid),
        before_json=before,
    )
    await session.commit()
    return {"success": True, "mode": mode, "folder_id": str(fid)}


# ==================== Documents Upload, List, Version, Edit, Download ====================

@router.get("/items")
async def list_documents(
    folder_id: Optional[str] = Query(default=None),
    sector_code: Optional[str] = Query(default=None),
    document_type_code: Optional[str] = Query(default=None),
    entity_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    include_tender_specific: bool = Query(default=False),
    doc_scope: Optional[str] = Query(default=None),
    portal_id: Optional[int] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    all_tenant_folders = (
        await session.execute(
            select(DocFolder).where(DocFolder.tenant_id == _tenant_uuid(current_user))
        )
    ).scalars().all()
    folders_by_id: Dict[uuid.UUID, DocFolder] = {f.id: f for f in all_tenant_folders}

    selected_folder: Optional[DocFolder] = None
    target_folder_ids: Optional[Set[str]] = None
    is_selected_dossier = False
    if folder_id:
        fid_uuid = _parse_uuid(folder_id, "folder_id")
        selected_folder = folders_by_id.get(fid_uuid)
        target_folder_ids = {str(fid_uuid)}
        if selected_folder and _is_dossier_taxonomy(selected_folder.taxonomy_code):
            is_selected_dossier = True
            # When clicking a root AO dossier, include docs stored inside its child envelopes
            if _is_dossier_root(selected_folder):
                for f in all_tenant_folders:
                    if f.parent_id == selected_folder.id:
                        target_folder_ids.add(str(f.id))

    eff_scope = (doc_scope or "").strip().lower()
    stmt = select(CompanyDocument).where(
        CompanyDocument.tenant_id == _tenant_uuid(current_user),
        CompanyDocument.archived_at.is_(None),
    )
    if portal_id is not None:
        stmt = stmt.where(
            CompanyDocument.is_tender_specific.is_(True),
            CompanyDocument.source_portal_id == int(portal_id),
        )
    elif eff_scope == "dossier":
        stmt = stmt.where(CompanyDocument.is_tender_specific.is_(True))
    elif eff_scope == "permanent":
        stmt = stmt.where(CompanyDocument.is_tender_specific.is_(False))
    elif eff_scope == "all" or include_tender_specific or is_selected_dossier:
        pass  # Show both reusable vault docs and AO/BDC-specific files
    else:
        stmt = stmt.where(CompanyDocument.is_tender_specific.is_(False))

    if sector_code:
        stmt = stmt.where(CompanyDocument.sector_code == sector_code)
    if document_type_code:
        stmt = stmt.where(CompanyDocument.document_type_code == document_type_code)
    if entity_id:
        stmt = stmt.where(CompanyDocument.entity_id == _parse_uuid(entity_id, "entity_id"))
    docs = (await session.execute(stmt.order_by(CompanyDocument.updated_at.desc()))).scalars().all()

    links = (
        await session.execute(
            select(DocFolderLink).where(DocFolderLink.tenant_id == _tenant_uuid(current_user))
        )
    ).scalars().all()
    folders_by_doc: Dict[uuid.UUID, List[str]] = {}
    for lk in links:
        folders_by_doc.setdefault(lk.document_id, []).append(str(lk.folder_id))

    if target_folder_ids is not None:
        docs = [d for d in docs if target_folder_ids.intersection(folders_by_doc.get(d.id, []))]

    if q:
        ql = q.lower().strip()
        def _matches_query(d: CompanyDocument) -> bool:
            if (
                ql in (d.title or "").lower()
                or ql in (d.document_type_code or "").lower()
                or ql in (d.issuing_authority or "").lower()
                or ql in (d.certificate_number or "").lower()
                or ql in (d.notes or "").lower()
                or ql in (d.activity_covered or "").lower()
            ):
                return True
            meta_j = d.metadata_json or {}
            if ql in str(meta_j.get("source_reference") or "").lower():
                return True
            for fid_s in folders_by_doc.get(d.id, []):
                try:
                    fld_obj = folders_by_id.get(uuid.UUID(fid_s))
                except Exception:
                    fld_obj = None
                if not fld_obj:
                    continue
                if ql in (fld_obj.display_name or "").lower():
                    return True
                dmeta = fld_obj.dossier_meta if isinstance(fld_obj.dossier_meta, dict) else {}
                if ql in str(dmeta.get("reference") or "").lower() or ql in str(dmeta.get("buyer_name") or "").lower():
                    return True
                if fld_obj.parent_id and fld_obj.parent_id in folders_by_id:
                    par = folders_by_id[fld_obj.parent_id]
                    pmeta = par.dossier_meta if isinstance(par.dossier_meta, dict) else {}
                    if (
                        ql in (par.display_name or "").lower()
                        or ql in str(pmeta.get("reference") or "").lower()
                        or ql in str(pmeta.get("buyer_name") or "").lower()
                    ):
                        return True
            return False

        docs = [d for d in docs if _matches_query(d)]

    # RBAC sensitivity filter (with non-silent restricted summary)
    visible_docs: List[CompanyDocument] = []
    restricted_by_sensitivity: Dict[str, int] = {}
    for d in docs:
        if _can_access_sensitivity(current_user, d.sensitivity_level):
            visible_docs.append(d)
        else:
            norm_s = normalize_sensitivity(d.sensitivity_level)
            restricted_by_sensitivity[norm_s] = restricted_by_sensitivity.get(norm_s, 0) + 1
    docs = visible_docs

    ver_ids = [d.current_version_id for d in docs if d.current_version_id]
    versions: Dict[uuid.UUID, CompanyDocumentVersion] = {}
    if ver_ids:
        vrows = (
            await session.execute(
                select(CompanyDocumentVersion).where(
                    CompanyDocumentVersion.tenant_id == _tenant_uuid(current_user),
                    CompanyDocumentVersion.id.in_(ver_ids),
                )
            )
        ).scalars().all()
        versions = {v.id: v for v in vrows}

    # Compute how many active (non-historical) `tender_prep:*` root dossiers link each doc
    active_root_ids: Set[uuid.UUID] = set()
    root_for_folder: Dict[uuid.UUID, uuid.UUID] = {}
    for f_obj in all_tenant_folders:
        if f_obj.archived_at is not None:
            continue
        code = str(f_obj.taxonomy_code or "")
        if code.startswith("tender_prep:") and _is_dossier_root(f_obj):
            if not bool((f_obj.dossier_meta or {}).get("is_historical")):
                active_root_ids.add(f_obj.id)
                root_for_folder[f_obj.id] = f_obj.id
    for f_obj in all_tenant_folders:
        if f_obj.archived_at is None and f_obj.parent_id in active_root_ids:
            root_for_folder[f_obj.id] = f_obj.parent_id

    used_roots_by_doc: Dict[uuid.UUID, Set[uuid.UUID]] = {}
    for lk in links:
        r_id = root_for_folder.get(lk.folder_id)
        if r_id is not None:
            used_roots_by_doc.setdefault(lk.document_id, set()).add(r_id)

    serialized_docs: List[Dict[str, Any]] = []
    for d in docs:
        item = _serialize_document(
            d,
            folders_by_doc.get(d.id, []),
            versions.get(d.current_version_id) if d.current_version_id else None,
        )
        item["used_in_active_dossiers_count"] = len(used_roots_by_doc.get(d.id, set()))
        serialized_docs.append(item)

    return {
        "success": True,
        "active_dossier_count": len(active_root_ids),
        "restricted_hidden_count": sum(restricted_by_sensitivity.values()),
        "restricted_by_sensitivity": restricted_by_sensitivity,
        "documents": serialized_docs,
    }


@router.post("/upload")
async def upload_document(
    file: UploadFile = File(...),
    document_type_code: Optional[str] = Form(default=None),
    title: Optional[str] = Form(default=None),
    entity_id: Optional[str] = Form(default=None),
    folder_id: Optional[str] = Form(default=None),
    replace_document_id: Optional[str] = Form(default=None),
    sector_code: Optional[str] = Form(default=None),
    scope_type: str = Form(default=""),
    site_id: Optional[str] = Form(default=None),
    person_id: Optional[str] = Form(default=None),
    asset_id: Optional[str] = Form(default=None),
    product_id: Optional[str] = Form(default=None),
    activity_covered: Optional[str] = Form(default=None),
    amount_mad: Optional[float] = Form(default=None),
    allow_ai_ocr: bool = Form(default=True),
    issue_date: Optional[str] = Form(default=None),
    expiry_date: Optional[str] = Form(default=None),
    issuing_authority: Optional[str] = Form(default=None),
    certificate_number: Optional[str] = Form(default=None),
    is_tender_specific: bool = Form(default=False),
    source_portal_id: Optional[int] = Form(default=None),
    dossier_folder_id: Optional[str] = Form(default=None),
    is_signed_final: bool = Form(default=False),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    raw = await file.read()
    try:
        stored = _storage.store(_tenant_uuid(current_user), file.filename or "document.pdf", raw, file.content_type)
    except VaultSecurityError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Duplicate check (same SHA-256 within tenant)
    dup = (
        await session.execute(
            select(CompanyDocumentVersion).where(
                CompanyDocumentVersion.tenant_id == _tenant_uuid(current_user),
                CompanyDocumentVersion.sha256 == stored["sha256"],
            ).limit(1)
        )
    ).scalar_one_or_none()

    extracted_text, ai_meta = await extract_document_metadata(
        raw, stored["file_name"], stored["mime_type"], allow_llm=bool(allow_ai_ocr)
    )

    if replace_document_id:
        did = _parse_uuid(replace_document_id, "replace_document_id")
        doc = (
            await session.execute(
                select(CompanyDocument).where(
                    CompanyDocument.id == did,
                    CompanyDocument.tenant_id == _tenant_uuid(current_user),
                )
            )
        ).scalar_one_or_none()
        if not doc:
            raise HTTPException(status_code=404, detail="Document à renouveler introuvable.")
        if not _can_access_sensitivity(current_user, doc.sensitivity_level):
            raise HTTPException(status_code=403, detail="Accès restreint à ce niveau de confidentialité.")
        prev_versions = (
            await session.execute(
                select(CompanyDocumentVersion).where(CompanyDocumentVersion.document_id == doc.id)
            )
        ).scalars().all()
        for pv in prev_versions:
            pv.is_current = False
        next_num = max((pv.version_number for pv in prev_versions), default=0) + 1
        ver = CompanyDocumentVersion(
            tenant_id=_tenant_uuid(current_user),
            document_id=doc.id,
            version_number=next_num,
            supersedes_version_id=doc.current_version_id,
            file_name=stored["file_name"],
            mime_type=stored["mime_type"],
            byte_size=stored["byte_size"],
            sha256=stored["sha256"],
            storage_rel_path=stored["storage_rel_path"],
            extracted_text=extracted_text,
            ai_extracted_json=ai_meta,
            ai_confidence=ai_meta.get("confidence"),
            uploaded_by=current_user.email,
            is_current=True,
        )
        session.add(ver)
        await session.flush()
        doc.current_version_id = ver.id
        doc.verification_status = "pending_review"
        doc.needs_review_reason = None
        if issue_date:
            doc.issue_date = _parse_date_opt(issue_date)
        elif ai_meta.get("issue_date"):
            doc.issue_date = _parse_date_opt(ai_meta["issue_date"])
        if expiry_date:
            doc.expiry_date = _parse_date_opt(expiry_date)
        elif ai_meta.get("expiry_date"):
            doc.expiry_date = _parse_date_opt(ai_meta["expiry_date"])
        await record_doc_audit(
            session,
            tenant_id=_tenant_uuid(current_user),
            actor_email=current_user.email,
            action="document_version_uploaded",
            target_type="company_document",
            target_id=str(doc.id),
            after_json={"version_number": next_num, "sha256": stored["sha256"]},
        )
        if is_signed_final:
            _m = dict(doc.metadata_json or {})
            _m["is_signed_final"] = True
            _m["signed_uploaded_at"] = datetime.now(timezone.utc).isoformat()
            _m["signed_uploaded_by"] = current_user.email
            doc.metadata_json = _m
            doc.verification_status = "confirmed"
        eff_pid = source_portal_id or doc.source_portal_id
        if eff_pid:
            try:
                from src.engine.compliance.prep_folder_service import link_document_to_tender_folder
                t_row_link = (await session.execute(select(Tender).where(Tender.portal_id == int(eff_pid)).limit(1))).scalar_one_or_none()
                await link_document_to_tender_folder(
                    session,
                    tenant_id=_tenant_uuid(current_user),
                    portal_id=int(eff_pid),
                    document_id=doc.id,
                    document_type_code=doc.document_type_code,
                    source_type=(getattr(t_row_link, "source_type", "ao") if t_row_link else "ao"),
                    reference=(getattr(t_row_link, "reference", None) if t_row_link else None),
                    title=(getattr(t_row_link, "title", None) if t_row_link else None),
                )
            except Exception:
                pass
        synced_active_dossiers_count = 0
        if not doc.is_tender_specific:
            try:
                from src.engine.compliance.prep_folder_service import sync_permanent_doc_to_active_dossiers
                synced_active_dossiers_count = await sync_permanent_doc_to_active_dossiers(
                    session,
                    tenant_id=_tenant_uuid(current_user),
                    document_id=doc.id,
                    document_type_code=doc.document_type_code,
                )
            except Exception:
                pass
        links = (
            await session.execute(select(DocFolderLink).where(DocFolderLink.document_id == doc.id))
        ).scalars().all()
        doc_payload = _serialize_document(doc, [str(l.folder_id) for l in links], ver)
        dup_detected = dup is not None
        await session.commit()
        return {
            "success": True,
            "duplicate_detected": dup_detected,
            "synced_active_dossiers_count": synced_active_dossiers_count,
            "document": doc_payload,
            "ai_extraction": ai_meta,
        }

    # New document
    if entity_id:
        eid = _parse_uuid(entity_id, "entity_id")
        entity = (
            await session.execute(
                select(CompanyEntity).where(CompanyEntity.id == eid, CompanyEntity.tenant_id == _tenant_uuid(current_user))
            )
        ).scalar_one_or_none()
        if not entity:
            raise HTTPException(status_code=404, detail="Entité juridique introuvable.")
    else:
        entity = await ensure_primary_company_entity(session, _tenant_uuid(current_user))

    resolved_type = (document_type_code or ai_meta.get("document_type_code") or "other").strip()
    meta = DOC_TYPE_META.get(resolved_type) or {}
    resolved_title = (title or meta.get("label") or stored["file_name"])[:255]
    parsed_issue = _parse_date_opt(issue_date) or _parse_date_opt(ai_meta.get("issue_date"))
    # Strict invariant: NEVER invent expiry_date if absent in form AND extraction
    parsed_expiry = _parse_date_opt(expiry_date) or _parse_date_opt(ai_meta.get("expiry_date"))

    # Auto-inherit validity_rule_type, scope_type, and lead time from ComplianceRule (critical for CNSS/DGI < 1 yr & BTP 2-yr review!)
    matched_rule = (
        await session.execute(
            select(ComplianceRule).where(
                ComplianceRule.document_type_code == resolved_type,
                ComplianceRule.is_active.is_(True),
            ).limit(1)
        )
    ).scalar_one_or_none()
    eff_validity_rule = (
        matched_rule.validity_rule_type
        if matched_rule and matched_rule.validity_rule_type
        else ("fixed_expiry" if parsed_expiry else "no_fixed_expiry_status_check")
    )
    eff_scope_type = (
        scope_type.strip()
        if scope_type and scope_type.strip()
        else (matched_rule.scope_type if matched_rule else "company")
    )
    doc_meta_json: Dict[str, Any] = {}
    if amount_mad is not None and amount_mad > 0:
        doc_meta_json["amount_mad"] = float(amount_mad)

    doc = CompanyDocument(
        tenant_id=_tenant_uuid(current_user),
        entity_id=entity.id,
        document_type_code=resolved_type,
        title=resolved_title,
        issuing_authority=(issuing_authority or ai_meta.get("issuing_authority") or "")[:200],
        certificate_number=(certificate_number or ai_meta.get("certificate_number") or "")[:128],
        sensitivity_level=get_sensitivity_for_doc_type(resolved_type),
        scope_type=eff_scope_type,
        site_id=_parse_uuid(site_id, "site_id") if site_id else None,
        person_id=_parse_uuid(person_id, "person_id") if person_id else None,
        asset_id=_parse_uuid(asset_id, "asset_id") if asset_id else None,
        product_id=_parse_uuid(product_id, "product_id") if product_id else None,
        sector_code=sector_code or "general",
        activity_covered=(activity_covered or ai_meta.get("activity_covered") or "")[:255],
        validity_rule_type=eff_validity_rule,
        applicable_rule_code=matched_rule.rule_code if matched_rule else None,
        estimated_lead_time_days=matched_rule.default_lead_time_days if matched_rule else None,
        issue_date=parsed_issue,
        expiry_date=parsed_expiry,
        verification_status="pending_review",  # Always reviewable before becoming confirmed!
        verification_method=ai_meta.get("extraction_method", "heuristic"),
        confidence=ai_meta.get("confidence"),
        metadata_json=doc_meta_json,
        is_tender_specific=bool(is_tender_specific),
        source_portal_id=source_portal_id,
    )
    session.add(doc)
    await session.flush()

    ver = CompanyDocumentVersion(
        tenant_id=_tenant_uuid(current_user),
        document_id=doc.id,
        version_number=1,
        file_name=stored["file_name"],
        mime_type=stored["mime_type"],
        byte_size=stored["byte_size"],
        sha256=stored["sha256"],
        storage_rel_path=stored["storage_rel_path"],
        extracted_text=extracted_text,
        ai_extracted_json=ai_meta,
        ai_confidence=ai_meta.get("confidence"),
        uploaded_by=current_user.email,
        is_current=True,
    )
    session.add(ver)
    await session.flush()
    doc.current_version_id = ver.id

    # Link to explicit folder, AO/BDC dossier folder (with envelope routing), or auto-suggested taxonomy folder
    await ensure_tenant_folders(session, _tenant_uuid(current_user), list(entity.sectors or []))
    target_folder_id: Optional[uuid.UUID] = None
    dossier_root_for_meta: Optional[DocFolder] = None
    explicit_dossier_uuid = _parse_uuid(dossier_folder_id, "dossier_folder_id") if dossier_folder_id else None
    if explicit_dossier_uuid:
        d_fld = (
            await session.execute(
                select(DocFolder).where(
                    DocFolder.id == explicit_dossier_uuid,
                    DocFolder.tenant_id == _tenant_uuid(current_user),
                    DocFolder.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not d_fld:
            raise HTTPException(status_code=404, detail="Dossier AO/BDC cible introuvable.")
        if _dossier_envelope_key(d_fld.taxonomy_code):
            target_folder_id = d_fld.id
            if d_fld.parent_id:
                dossier_root_for_meta = (
                    await session.execute(
                        select(DocFolder).where(
                            DocFolder.id == d_fld.parent_id,
                            DocFolder.tenant_id == _tenant_uuid(current_user),
                        )
                    )
                ).scalar_one_or_none()
        else:
            dossier_root_for_meta = d_fld
            children = (
                await session.execute(
                    select(DocFolder).where(
                        DocFolder.tenant_id == _tenant_uuid(current_user),
                        DocFolder.parent_id == d_fld.id,
                        DocFolder.archived_at.is_(None),
                    )
                )
            ).scalars().all()
            if children:
                from src.engine.compliance.prep_folder_service import resolve_envelope_key
                d_meta = d_fld.dossier_meta if isinstance(d_fld.dossier_meta, dict) else {}
                env_mode = str(d_meta.get("envelope_mode") or ("2_env" if len(children) == 2 else "3_env"))
                env_key = resolve_envelope_key(resolved_type, envelope_mode=env_mode)
                matched_child = next((c for c in children if _dossier_envelope_key(c.taxonomy_code) == env_key), None)
                target_folder_id = matched_child.id if matched_child else d_fld.id
            else:
                target_folder_id = d_fld.id
    elif folder_id:
        target_folder_id = _parse_uuid(folder_id, "folder_id")
    else:
        tax_code = get_folder_code_for_doc_type(resolved_type)
        fld = (
            await session.execute(
                select(DocFolder).where(
                    DocFolder.tenant_id == _tenant_uuid(current_user),
                    DocFolder.taxonomy_code == tax_code,
                ).limit(1)
            )
        ).scalar_one_or_none()
        if fld:
            target_folder_id = fld.id

    if dossier_root_for_meta:
        _dm = dict(dossier_root_for_meta.dossier_meta or {})
        _nm_d = dict(doc.metadata_json or {})
        _nm_d["dossier_folder_id"] = str(dossier_root_for_meta.id)
        if _dm.get("reference"):
            _nm_d["source_reference"] = str(_dm["reference"])
        elif dossier_root_for_meta.display_name:
            _nm_d["source_reference"] = dossier_root_for_meta.display_name[:80]
        doc.metadata_json = _nm_d
        if not doc.source_portal_id:
            _inherited_pid = _extract_portal_id_from_folder(dossier_root_for_meta)
            if _inherited_pid:
                doc.source_portal_id = _inherited_pid

    linked_ids: List[str] = []
    if target_folder_id:
        session.add(DocFolderLink(tenant_id=_tenant_uuid(current_user), folder_id=target_folder_id, document_id=doc.id))
        linked_ids.append(str(target_folder_id))
    # Auto-link every tender-scoped upload into the AO/BDC's dedicated preparation folder (+ envelope subfolder)
    if source_portal_id and not explicit_dossier_uuid:
        try:
            from src.engine.compliance.prep_folder_service import link_document_to_tender_folder
            t_row_new = (await session.execute(select(Tender).where(Tender.portal_id == int(source_portal_id)).limit(1))).scalar_one_or_none()
            _, env_fld = await link_document_to_tender_folder(
                session,
                tenant_id=_tenant_uuid(current_user),
                portal_id=int(source_portal_id),
                document_id=doc.id,
                document_type_code=resolved_type,
                source_type=(getattr(t_row_new, "source_type", "ao") if t_row_new else "ao"),
                reference=(getattr(t_row_new, "reference", None) if t_row_new else None),
                title=(getattr(t_row_new, "title", None) if t_row_new else None),
            )
            if str(env_fld.id) not in linked_ids:
                linked_ids.append(str(env_fld.id))
        except Exception:
            pass
    if is_signed_final:
        _nm = dict(doc.metadata_json or {})
        _nm["is_signed_final"] = True
        _nm["signed_uploaded_at"] = datetime.now(timezone.utc).isoformat()
        _nm["signed_uploaded_by"] = current_user.email
        doc.metadata_json = _nm
        doc.verification_status = "confirmed"

    synced_active_dossiers_count = 0
    if not doc.is_tender_specific:
        try:
            from src.engine.compliance.prep_folder_service import sync_permanent_doc_to_active_dossiers
            synced_active_dossiers_count = await sync_permanent_doc_to_active_dossiers(
                session,
                tenant_id=_tenant_uuid(current_user),
                document_id=doc.id,
                document_type_code=resolved_type,
            )
        except Exception:
            pass
    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="document_uploaded",
        target_type="company_document",
        target_id=str(doc.id),
        after_json={"document_type_code": resolved_type, "sha256": stored["sha256"], "is_tender_specific": bool(is_tender_specific)},
    )
    await session.flush()
    doc_payload = _serialize_document(doc, linked_ids, ver)
    dup_detected = dup is not None
    dup_doc_id = str(dup.document_id) if dup else None
    await session.commit()
    return {
        "success": True,
        "duplicate_detected": dup_detected,
        "duplicate_document_id": dup_doc_id,
        "synced_active_dossiers_count": synced_active_dossiers_count,
        "document": doc_payload,
        "ai_extraction": ai_meta,
    }


@router.patch("/items/{document_id}")
async def update_document_metadata(
    document_id: str,
    payload: DocumentUpdatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    did = _parse_uuid(document_id, "document_id")
    doc = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.id == did,
                CompanyDocument.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document introuvable.")
    if not _can_access_sensitivity(current_user, doc.sensitivity_level):
        raise HTTPException(status_code=403, detail="Accès restreint à ce niveau de confidentialité.")

    before = {"title": doc.title, "verification_status": doc.verification_status, "expiry_date": str(doc.expiry_date)}
    for attr in ("title", "document_type_code", "issuing_authority", "certificate_number", "activity_covered", "geo_scope", "scope_type", "sector_code", "validity_rule_type", "estimated_lead_time_days", "sensitivity_level", "notes"):
        val = getattr(payload, attr)
        if val is not None:
            setattr(doc, attr, val)
    if payload.issue_date is not None:
        doc.issue_date = _parse_date_opt(payload.issue_date)
    if payload.effective_date is not None:
        doc.effective_date = _parse_date_opt(payload.effective_date)
    if payload.expiry_date is not None:
        doc.expiry_date = _parse_date_opt(payload.expiry_date)
    if payload.next_review_date is not None:
        doc.next_review_date = _parse_date_opt(payload.next_review_date)
    for fk_attr in ("site_id", "person_id", "asset_id", "product_id"):
        raw_fk = getattr(payload, fk_attr)
        if raw_fk is not None:
            setattr(doc, fk_attr, _parse_uuid(raw_fk, fk_attr) if raw_fk else None)
    if payload.amount_mad is not None:
        m = dict(doc.metadata_json or {})
        m["amount_mad"] = float(payload.amount_mad)
        doc.metadata_json = m
    if payload.clear_needs_review:
        doc.needs_review_reason = None
    if payload.is_tender_specific is not None and bool(payload.is_tender_specific) != bool(doc.is_tender_specific):
        doc.is_tender_specific = bool(payload.is_tender_specific)
        if not doc.is_tender_specific:
            _pm = dict(doc.metadata_json or {})
            _pm["promoted_from_tender_at"] = datetime.now(timezone.utc).isoformat()
            _pm["promoted_by"] = current_user.email
            doc.metadata_json = _pm
            tax_code = get_folder_code_for_doc_type(doc.document_type_code)
            if tax_code == "tender_working_docs":
                tax_code = "technical_references"
            perm_fld = (
                await session.execute(
                    select(DocFolder).where(
                        DocFolder.tenant_id == _tenant_uuid(current_user),
                        DocFolder.taxonomy_code == tax_code,
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if perm_fld:
                existing_lk = (
                    await session.execute(
                        select(DocFolderLink).where(
                            DocFolderLink.folder_id == perm_fld.id,
                            DocFolderLink.document_id == doc.id,
                        ).limit(1)
                    )
                ).scalar_one_or_none()
                if not existing_lk:
                    session.add(DocFolderLink(tenant_id=_tenant_uuid(current_user), folder_id=perm_fld.id, document_id=doc.id))
    if payload.verification_status is not None:
        if payload.verification_status == "confirmed" and not _can_verify_document(current_user, doc.sensitivity_level):
            raise HTTPException(status_code=403, detail="Permission de validation requise pour confirmer ce document.")
        doc.verification_status = payload.verification_status
        if payload.verification_status == "confirmed":
            doc.last_verified_at = datetime.now(timezone.utc)
            doc.verified_by = current_user.email
            doc.needs_review_reason = None
    if not doc.is_tender_specific and (payload.is_tender_specific is False or payload.verification_status == "confirmed"):
        try:
            from src.engine.compliance.prep_folder_service import sync_permanent_doc_to_active_dossiers
            await sync_permanent_doc_to_active_dossiers(
                session,
                tenant_id=_tenant_uuid(current_user),
                document_id=doc.id,
                document_type_code=doc.document_type_code,
            )
        except Exception:
            pass

    if payload.folder_ids is not None:
        old_links = (
            await session.execute(select(DocFolderLink).where(DocFolderLink.document_id == doc.id))
        ).scalars().all()
        for lk in old_links:
            await session.delete(lk)
        for fid_str in dict.fromkeys(payload.folder_ids):
            session.add(DocFolderLink(tenant_id=_tenant_uuid(current_user), folder_id=_parse_uuid(fid_str, "folder_id"), document_id=doc.id))

    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="document_updated",
        target_type="company_document",
        target_id=str(doc.id),
        before_json=before,
        after_json={"title": doc.title, "verification_status": doc.verification_status, "expiry_date": str(doc.expiry_date)},
    )
    await session.flush()
    links = (await session.execute(select(DocFolderLink).where(DocFolderLink.document_id == doc.id))).scalars().all()
    ver = (
        await session.execute(select(CompanyDocumentVersion).where(CompanyDocumentVersion.id == doc.current_version_id))
    ).scalar_one_or_none() if doc.current_version_id else None
    folder_ids_out = [str(l.folder_id) for l in links]
    doc_payload = _serialize_document(doc, folder_ids_out, ver)
    await session.commit()
    return {"success": True, "document": doc_payload}


@router.delete("/items/{document_id}")
async def archive_document(
    document_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Soft-archives a document while preserving immutable version history & audit trail."""
    did = _parse_uuid(document_id, "document_id")
    doc = (
        await session.execute(
            select(CompanyDocument).where(CompanyDocument.id == did, CompanyDocument.tenant_id == _tenant_uuid(current_user))
        )
    ).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document introuvable.")
    if not _can_access_sensitivity(current_user, doc.sensitivity_level):
        raise HTTPException(status_code=403, detail="Accès restreint à ce niveau de confidentialité.")
    doc.archived_at = datetime.now(timezone.utc)
    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="document_archived",
        target_type="company_document",
        target_id=str(doc.id),
        after_json={"archived_at": doc.archived_at.isoformat()},
    )
    await session.commit()
    return {"success": True, "archived": True}


@router.get("/items/{document_id}/versions")
async def list_document_versions(
    document_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    did = _parse_uuid(document_id, "document_id")
    doc = (
        await session.execute(
            select(CompanyDocument).where(CompanyDocument.id == did, CompanyDocument.tenant_id == _tenant_uuid(current_user))
        )
    ).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document introuvable.")
    if not _can_access_sensitivity(current_user, doc.sensitivity_level):
        raise HTTPException(status_code=403, detail="Accès restreint.")
    versions = (
        await session.execute(
            select(CompanyDocumentVersion)
            .where(CompanyDocumentVersion.document_id == doc.id, CompanyDocumentVersion.tenant_id == _tenant_uuid(current_user))
            .order_by(CompanyDocumentVersion.version_number.desc())
        )
    ).scalars().all()
    return {
        "success": True,
        "versions": [
            {
                "id": str(v.id),
                "version_number": v.version_number,
                "supersedes_version_id": str(v.supersedes_version_id) if v.supersedes_version_id else None,
                "file_name": v.file_name,
                "mime_type": v.mime_type,
                "byte_size": v.byte_size,
                "sha256": v.sha256,
                "uploaded_by": v.uploaded_by,
                "is_current": v.is_current,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in versions
        ],
    }


@router.get("/items/{document_id}/download")
async def download_document(
    document_id: str,
    version_id: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Response:
    did = _parse_uuid(document_id, "document_id")
    doc = (
        await session.execute(
            select(CompanyDocument).where(CompanyDocument.id == did, CompanyDocument.tenant_id == _tenant_uuid(current_user))
        )
    ).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document introuvable.")
    if not _can_access_sensitivity(current_user, doc.sensitivity_level):
        raise HTTPException(status_code=403, detail="Accès restreint à ce niveau de confidentialité.")
    vid = _parse_uuid(version_id, "version_id") if version_id else doc.current_version_id
    if not vid:
        raise HTTPException(status_code=404, detail="Aucune version de fichier.")
    ver = (
        await session.execute(
            select(CompanyDocumentVersion).where(
                CompanyDocumentVersion.id == vid,
                CompanyDocumentVersion.document_id == doc.id,
                CompanyDocumentVersion.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not ver:
        raise HTTPException(status_code=404, detail="Version introuvable.")
    try:
        blob = _storage.read_bytes(_tenant_uuid(current_user), ver.storage_rel_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Fichier absent du stockage.")
    return Response(
        content=blob,
        media_type=ver.mime_type or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{ver.file_name}"'},
    )


# ==================== Entities, Operational Scope & Event-Driven Change Flags ====================

@router.get("/entities")
async def list_entities(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    primary = await ensure_primary_company_entity(session, _tenant_uuid(current_user))
    entities = (
        await session.execute(
            select(CompanyEntity)
            .where(CompanyEntity.tenant_id == _tenant_uuid(current_user), CompanyEntity.is_active.is_(True))
            .order_by(CompanyEntity.is_primary.desc(), CompanyEntity.legal_name)
        )
    ).scalars().all()
    sites = (await session.execute(select(CompanySite).where(CompanySite.tenant_id == _tenant_uuid(current_user)))).scalars().all()
    personnel = (await session.execute(select(CompanyPersonnel).where(CompanyPersonnel.tenant_id == _tenant_uuid(current_user)))).scalars().all()
    assets = (await session.execute(select(CompanyAsset).where(CompanyAsset.tenant_id == _tenant_uuid(current_user)))).scalars().all()
    products = (await session.execute(select(CompanyProduct).where(CompanyProduct.tenant_id == _tenant_uuid(current_user)))).scalars().all()
    await session.commit()
    include_fin_pii = _can_access_sensitivity(current_user, "financial_legal")
    return {
        "success": True,
        "primary_entity_id": str(primary.id),
        "entities": [_serialize_entity(e, include_financial_pii=include_fin_pii) for e in entities],
        "sites": [{"id": str(s.id), "entity_id": str(s.entity_id), "name": s.site_name, "kind": s.site_type, "city": s.city} for s in sites],
        "personnel": [{"id": str(p.id), "entity_id": str(p.entity_id), "name": p.full_name, "kind": p.person_category, "role_title": p.role_title} for p in personnel],
        "assets": [{"id": str(a.id), "entity_id": str(a.entity_id), "name": a.name, "kind": a.asset_type, "identifier": a.identifier} for a in assets],
        "products": [{"id": str(pr.id), "entity_id": str(pr.entity_id), "name": pr.product_name, "kind": pr.product_category, "manufacturer": pr.manufacturer} for pr in products],
    }


@router.post("/entities")
async def create_entity(
    payload: EntityPayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    sectors = normalize_sector_codes(payload.sectors)
    ent = CompanyEntity(
        tenant_id=_tenant_uuid(current_user),
        entity_role=payload.entity_role,
        legal_name=payload.legal_name,
        legal_form=payload.legal_form,
        bidder_type=payload.bidder_type,
        ice=payload.ice,
        rc=payload.rc,
        rc_ville=payload.rc_ville,
        cnss=payload.cnss,
        patente=payload.patente,
        identifiant_fiscal=payload.identifiant_fiscal,
        rib=payload.rib,
        address=payload.address,
        city=payload.city,
        representant_name=payload.representant_name,
        representant_qualite=payload.representant_qualite,
        representant_cin=payload.representant_cin,
        email=payload.email,
        phone=payload.phone,
        sectors=sectors,
        activities=payload.activities,
        is_primary=False,
    )
    session.add(ent)
    await session.flush()
    await ensure_tenant_folders(session, _tenant_uuid(current_user), sectors)
    await session.commit()
    await session.refresh(ent)
    return {"success": True, "entity": _serialize_entity(ent)}


@router.patch("/entities/{entity_id}")
async def update_entity(
    entity_id: str,
    payload: EntityPayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    eid = _parse_uuid(entity_id, "entity_id")
    ent = (
        await session.execute(
            select(CompanyEntity).where(CompanyEntity.id == eid, CompanyEntity.tenant_id == _tenant_uuid(current_user))
        )
    ).scalar_one_or_none()
    if not ent:
        raise HTTPException(status_code=404, detail="Entité introuvable.")
    changed: List[str] = []
    before_vals: Dict[str, Any] = {}
    after_vals: Dict[str, Any] = {}

    def _mask_audit_val(field_name: str, val: Any) -> Any:
        if field_name in ("rib", "representant_cin") and val:
            s = str(val).strip()
            return ("***" + s[-4:]) if len(s) > 4 else "***"
        return val

    for fld in ("legal_name", "legal_form", "bidder_type", "ice", "rc", "rc_ville", "cnss", "patente", "identifiant_fiscal", "rib", "address", "city", "representant_name", "representant_qualite", "representant_cin"):
        old_val = getattr(ent, fld)
        new_val = getattr(payload, fld)
        if old_val != new_val:
            before_vals[fld] = _mask_audit_val(fld, old_val)
            after_vals[fld] = _mask_audit_val(fld, new_val)
            setattr(ent, fld, new_val)
            changed.append(fld)

    old_sectors = sorted({s for s in (ent.sectors or []) if s})
    new_sectors = sorted(set(normalize_sector_codes(payload.sectors)))
    if old_sectors != new_sectors:
        before_vals["sectors"] = old_sectors
        after_vals["sectors"] = new_sectors
        ent.sectors = new_sectors
        changed.append("sectors")
        await ensure_tenant_folders(session, _tenant_uuid(current_user), new_sectors)

    old_activities = sorted({str(a).strip() for a in (ent.activities or []) if str(a).strip()})
    new_activities = sorted({str(a).strip() for a in (payload.activities or []) if str(a).strip()})
    if old_activities != new_activities:
        before_vals["activities"] = old_activities
        after_vals["activities"] = new_activities
        ent.activities = new_activities
        changed.append("activities")

    # Event-driven invalidation / review flagging on impacted documents
    flagged_docs = 0
    if changed:
        docs = (
            await session.execute(
                select(CompanyDocument).where(
                    CompanyDocument.tenant_id == _tenant_uuid(current_user),
                    CompanyDocument.entity_id == ent.id,
                    CompanyDocument.archived_at.is_(None),
                )
            )
        ).scalars().all()
        for d in docs:
            reason = compute_entity_change_flags(d.document_type_code, d.validity_rule_type, changed)
            if reason:
                d.needs_review_reason = reason
                if d.verification_status == "confirmed":
                    d.verification_status = "pending_review"
                flagged_docs += 1

        await record_doc_audit(
            session,
            tenant_id=_tenant_uuid(current_user),
            actor_email=current_user.email,
            action="entity_updated",
            target_type="company_entity",
            target_id=str(ent.id),
            before_json=before_vals,
            after_json={**after_vals, "changed_fields": changed, "flagged_docs": flagged_docs},
        )
    await session.commit()
    await session.refresh(ent)
    return {"success": True, "entity": _serialize_entity(ent), "changed_fields": changed, "flagged_documents": flagged_docs}


@router.post("/scope/{scope_kind}")
async def create_scoped_object(
    scope_kind: str,
    payload: ScopedObjectPayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    entity = await ensure_primary_company_entity(session, _tenant_uuid(current_user))
    eid = _parse_uuid(payload.entity_id, "entity_id") if payload.entity_id else entity.id
    if scope_kind == "sites":
        obj = CompanySite(tenant_id=_tenant_uuid(current_user), entity_id=eid, site_name=payload.name, site_type=payload.kind or "branch", city=str(payload.extra.get("city") or ""))
    elif scope_kind == "personnel":
        obj = CompanyPersonnel(tenant_id=_tenant_uuid(current_user), entity_id=eid, full_name=payload.name, person_category=payload.kind or "general", cin_or_ref=payload.identifier, role_title=str(payload.extra.get("role_title") or ""))
    elif scope_kind == "assets":
        obj = CompanyAsset(tenant_id=_tenant_uuid(current_user), entity_id=eid, name=payload.name, asset_type=payload.kind or "vehicle", identifier=payload.identifier, brand_model=str(payload.extra.get("brand_model") or ""))
    elif scope_kind == "products":
        obj = CompanyProduct(tenant_id=_tenant_uuid(current_user), entity_id=eid, product_name=payload.name, product_category=payload.kind or "other", registration_number=payload.identifier, manufacturer=str(payload.extra.get("manufacturer") or ""))
    else:
        raise HTTPException(status_code=400, detail="Type d'objet invalide (sites|personnel|assets|products).")
    session.add(obj)
    await session.flush()
    out_id = str(obj.id)
    await session.commit()
    return {"success": True, "id": out_id, "scope_kind": scope_kind}


# ==================== Tender Compliance Matrix (AO & BDC) ====================

@router.get("/tender/{portal_id}/folder")
async def get_or_create_tender_folder(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return (and idempotently create) the dedicated preparation folder for an AO/BDC."""
    from src.engine.compliance.prep_folder_service import get_tender_prep_folder_summary
    from src.models.ai_auto import AiAnalysisRun

    tender = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)).limit(1))).scalar_one_or_none()
    if not tender:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")
    envelopes_summary = None
    try:
        run_row = (
            await session.execute(
                select(AiAnalysisRun.result_json)
                .where(
                    AiAnalysisRun.tenant_id == _tenant_uuid(current_user),
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.schema_version == "3.0",
                )
                .order_by(AiAnalysisRun.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(run_row, dict):
            dr = run_row.get("documentation_requirements") or run_row.get("documentation") or {}
            if isinstance(dr, dict):
                envelopes_summary = dr.get("envelopes_summary")
    except Exception:
        envelopes_summary = None
    summary = await get_tender_prep_folder_summary(
        session,
        tenant_id=_tenant_uuid(current_user),
        portal_id=int(portal_id),
        source_type=str(getattr(tender, "source_type", "ao") or "ao"),
        reference=getattr(tender, "reference", None),
        title=getattr(tender, "title", None),
        envelopes_summary=envelopes_summary,
    )
    await session.commit()
    return {"success": True, **summary}


@router.get("/tender/{portal_id}/matrix")
async def get_tender_compliance_matrix(
    portal_id: int,
    refresh: bool = Query(default=True),
    award_offset_days: int = Query(default=30, ge=7, le=180),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    from src.models.agent import DceChunk
    from src.models.tender import AoDetail

    tender = (
        await session.execute(select(Tender).where(Tender.portal_id == portal_id))
    ).scalar_one_or_none()
    if not tender:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    ao_detail = (
        await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))
    ).scalar_one_or_none()
    caution_mad = (
        float(ao_detail.caution_provisoire_mad)
        if (ao_detail and getattr(ao_detail, "caution_provisoire_mad", None))
        else None
    )

    # Pull real DCE/RC/CPS text from indexed DceChunk rows first, falling back to cached ZIP
    dce_parts: List[str] = []
    try:
        chunks = (
            await session.execute(
                select(DceChunk.text)
                .where(DceChunk.tenant_id == _tenant_uuid(current_user), DceChunk.portal_id == portal_id)
                .limit(20)
            )
        ).scalars().all()
        if chunks:
            dce_parts.extend(c for c in chunks if c)
    except Exception:
        pass

    if not dce_parts:
        try:
            from src.api.routes.preparation import _extract_cached_dce_text_async
            zip_txt = await _extract_cached_dce_text_async(portal_id, (tender.source_type or "bdc").lower())
            if zip_txt:
                dce_parts.append(zip_txt)
        except Exception:
            pass

    result = await match_tender_against_hub(
        session,
        tenant_id=_tenant_uuid(current_user),
        portal_id=portal_id,
        source_type=tender.source_type or "bdc",
        title=tender.title or "",
        deadline_at=tender.deadline_at,
        dce_text="\n".join(dce_parts)[:24000],
        caution_required_mad=caution_mad,
        award_delivery_offset_days=award_offset_days,
        persist=refresh,
    )
    if refresh:
        await session.commit()
    allowed_sens = allowed_sensitivities_for_user(current_user)
    for row in result.get("rows") or []:
        row_sens = normalize_sensitivity(
            row.get("sensitivity_level") or get_sensitivity_for_doc_type(str(row.get("document_type_code") or ""))
        )
        row["sensitivity_level"] = row_sens
        if row_sens not in allowed_sens:
            row["access_restricted"] = True
            row["matched_document_title"] = None
            row["matched_document_id"] = None
        else:
            row["access_restricted"] = False
    return {"success": True, **result}


@router.get("/tender/{portal_id}/pack-zip")
async def export_ao_admin_pack_zip(
    portal_id: int,
    allow_incomplete: bool = Query(default=False),
    award_offset_days: int = Query(default=30, ge=7, le=180),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Response:
    """Exports a portal-slot-ordered Pack Administratif AO ZIP with pre-flight gate."""
    from src.engine.compliance.pack_exporter import PreFlightBlockedError, build_ao_admin_pack_zip
    from src.models.agent import DceChunk
    from src.models.tender import AoDetail

    tender = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not tender:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")
    ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
    caution_mad = float(ao_detail.caution_provisoire_mad) if (ao_detail and getattr(ao_detail, "caution_provisoire_mad", None)) else None

    dce_parts: List[str] = []
    try:
        chunks = (await session.execute(select(DceChunk.text).where(DceChunk.tenant_id == _tenant_uuid(current_user), DceChunk.portal_id == portal_id).limit(20))).scalars().all()
        dce_parts.extend(c for c in chunks if c)
    except Exception:
        pass
    if not dce_parts:
        try:
            from src.api.routes.preparation import _extract_cached_dce_text_async
            txt = await _extract_cached_dce_text_async(portal_id, (tender.source_type or "bdc").lower())
            if txt:
                dce_parts.append(txt)
        except Exception:
            pass

    try:
        pack = await build_ao_admin_pack_zip(
            session,
            tenant_id=_tenant_uuid(current_user),
            portal_id=portal_id,
            source_type=tender.source_type or "bdc",
            title=tender.title or "",
            deadline_at=tender.deadline_at,
            dce_text="\n".join(dce_parts)[:24000],
            caution_required_mad=caution_mad,
            award_delivery_offset_days=award_offset_days,
            allow_incomplete=allow_incomplete,
            allowed_sensitivities=allowed_sensitivities_for_user(current_user),
        )
    except PreFlightBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "blockers": exc.blockers},
        )
    return Response(
        content=pack["zip_bytes"],
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{pack["filename"]}"'},
    )


# ==================== Acquisition & Renewal Assistant ====================

@router.get("/requests")
async def list_acquisition_requests(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    rows = (
        await session.execute(
            select(DocAcquisitionRequest)
            .where(DocAcquisitionRequest.tenant_id == _tenant_uuid(current_user))
            .order_by(DocAcquisitionRequest.updated_at.desc())
        )
    ).scalars().all()
    return {"success": True, "requests": [_serialize_request(r) for r in rows]}


@router.post("/requests")
async def create_request_endpoint(
    payload: AcquisitionCreatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    entity = await ensure_primary_company_entity(session, _tenant_uuid(current_user))
    if payload.entity_id:
        eid = _parse_uuid(payload.entity_id, "entity_id")
        ent = (
            await session.execute(
                select(CompanyEntity).where(CompanyEntity.id == eid, CompanyEntity.tenant_id == _tenant_uuid(current_user))
            )
        ).scalar_one_or_none()
        if ent:
            entity = ent
    did = _parse_uuid(payload.document_id, "document_id") if payload.document_id else None
    req = await create_acquisition_request(
        session,
        tenant_id=_tenant_uuid(current_user),
        entity=entity,
        document_type_code=payload.document_type_code,
        actor_email=current_user.email,
        document_id=did,
        linked_portal_id=payload.linked_portal_id,
        notes=payload.notes,
    )
    reused = bool(getattr(req, "_reused", False))
    await session.commit()
    await session.refresh(req)
    return {
        "success": True,
        "reused": reused,
        "request": _serialize_request(req),
    }


@router.patch("/requests/{request_id}")
async def update_request_endpoint(
    request_id: str,
    payload: AcquisitionUpdatePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    rid = _parse_uuid(request_id, "request_id")
    req = (
        await session.execute(
            select(DocAcquisitionRequest).where(
                DocAcquisitionRequest.id == rid,
                DocAcquisitionRequest.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Demande introuvable.")
    try:
        await transition_acquisition_request(
            session,
            req=req,
            new_status=payload.status,
            actor_email=current_user.email,
            reference_number=payload.reference_number,
            note=payload.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await session.commit()
    await session.refresh(req)
    return {"success": True, "request": _serialize_request(req)}


@router.delete("/requests/{request_id}")
async def delete_request_endpoint(
    request_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Permanently removes an acquisition/renewal request while preserving an audit entry."""
    rid = _parse_uuid(request_id, "request_id")
    req = (
        await session.execute(
            select(DocAcquisitionRequest).where(
                DocAcquisitionRequest.id == rid,
                DocAcquisitionRequest.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Demande introuvable.")
    before = {
        "document_type_code": req.document_type_code,
        "title": req.title,
        "status": req.status,
    }
    await session.delete(req)
    await record_doc_audit(
        session,
        tenant_id=_tenant_uuid(current_user),
        actor_email=current_user.email,
        action="acquisition_request_deleted",
        target_type="doc_acquisition_request",
        target_id=str(rid),
        before_json=before,
    )
    await session.commit()
    return {"success": True, "deleted": True, "request_id": str(rid)}


@router.get("/requests/{request_id}/draft-docx")
async def download_request_draft_docx(
    request_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Response:
    rid = _parse_uuid(request_id, "request_id")
    req = (
        await session.execute(
            select(DocAcquisitionRequest).where(
                DocAcquisitionRequest.id == rid,
                DocAcquisitionRequest.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Demande introuvable.")
    entity = await ensure_primary_company_entity(session, _tenant_uuid(current_user))
    members: List[CompanyEntity] = []
    personnel: List[CompanyPersonnel] = []
    if req.document_type_code == "convention_groupement":
        members = list(
            (
                await session.execute(
                    select(CompanyEntity).where(
                        CompanyEntity.tenant_id == _tenant_uuid(current_user),
                        CompanyEntity.is_active.is_(True),
                    )
                )
            ).scalars().all()
        )
    elif req.document_type_code == "agent_carte_pro":
        personnel = list(
            (
                await session.execute(
                    select(CompanyPersonnel).where(
                        CompanyPersonnel.tenant_id == _tenant_uuid(current_user),
                        CompanyPersonnel.is_active.is_(True),
                    )
                )
            ).scalars().all()
        )
    try:
        fname, content = generate_acquisition_draft_docx(
            entity=entity, req=req, members=members, personnel=personnel
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ==================== Document Notifications Heartbeat & Test Digest ====================

@router.get("/notifications/status")
async def document_notifications_status(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Returns heartbeat watermarks and resolved/skipped recipients for Documents Hub alerts."""
    from src.engine.compliance.notification_service import resolve_document_recipients
    from src.models.tenant import Tenant

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == _tenant_uuid(current_user)))
    ).scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="Espace introuvable.")
    t_settings = tenant.settings or {}
    recipients = await resolve_document_recipients(session, tenant)
    return {
        "success": True,
        "doc_last_eval_date": t_settings.get("doc_last_eval_date"),
        "doc_last_eval_at": t_settings.get("doc_last_eval_at"),
        "doc_weekly_digest_week": t_settings.get("doc_weekly_digest_week"),
        "recipients": recipients,
    }


@router.post("/notifications/test-digest")
async def send_test_document_digest(
    to_email: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Sends a live test weekly document situation email without advancing the weekly watermark."""
    from src.engine.compliance.notification_service import evaluate_tenant_document_notifications
    from src.models.tenant import Tenant

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == _tenant_uuid(current_user)))
    ).scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="Espace introuvable.")
    override = [to_email.strip()] if (to_email and to_email.strip()) else None
    stats = await evaluate_tenant_document_notifications(
        session,
        tenant,
        send_emails=True,
        force_weekly=True,
        email_override=override,
    )
    await session.commit()
    return {"success": True, **stats}


# ==================== Scheduled Agent Reminders (List / Cancel) ====================

@router.get("/reminders")
async def list_dossier_reminders(
    portal_id: Optional[int] = Query(default=None),
    status: str = Query(default="scheduled"),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Lists scheduled (or all) Agent dossier reminders for the current tenant."""
    from src.models.agent import DossierReminder

    stmt = select(DossierReminder).where(DossierReminder.tenant_id == _tenant_uuid(current_user))
    if portal_id is not None:
        stmt = stmt.where(DossierReminder.portal_id == portal_id)
    if status and status != "all":
        stmt = stmt.where(DossierReminder.status == status)
    rows = (await session.execute(stmt.order_by(DossierReminder.remind_at.asc()).limit(100))).scalars().all()
    return {
        "success": True,
        "reminders": [
            {
                "id": str(r.id),
                "portal_id": r.portal_id,
                "remind_at": r.remind_at.isoformat() if r.remind_at else None,
                "text": r.text,
                "document_type_code": r.document_type_code,
                "offset_days": r.offset_days,
                "last_deadline_at": r.last_deadline_at.isoformat() if r.last_deadline_at else None,
                "status": r.status,
                "delivered_at": r.delivered_at.isoformat() if r.delivered_at else None,
            }
            for r in rows
        ],
    }


@router.delete("/reminders/{reminder_id}")
async def cancel_dossier_reminder(
    reminder_id: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Cancels a scheduled Agent dossier reminder."""
    from src.models.agent import DossierReminder

    rid = _parse_uuid(reminder_id, "reminder_id")
    rem = (
        await session.execute(
            select(DossierReminder).where(
                DossierReminder.id == rid,
                DossierReminder.tenant_id == _tenant_uuid(current_user),
            )
        )
    ).scalar_one_or_none()
    if not rem:
        raise HTTPException(status_code=404, detail="Rappel introuvable.")
    rem.status = "cancelled"
    await session.commit()
    return {"success": True, "cancelled": True, "reminder_id": str(rid)}


# ==================== Audit Log ====================

@router.get("/audit")
async def list_audit_logs(
    limit: int = Query(default=60, le=200),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    logs = (
        await session.execute(
            select(DocAuditLog)
            .where(DocAuditLog.tenant_id == _tenant_uuid(current_user))
            .order_by(DocAuditLog.created_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    return {
        "success": True,
        "logs": [
            {
                "id": str(lg.id),
                "actor_email": lg.actor_email,
                "action": lg.action,
                "target_type": lg.target_type,
                "target_id": lg.target_id,
                "before_json": lg.before_json,
                "after_json": lg.after_json,
                "created_at": lg.created_at.isoformat() if lg.created_at else None,
            }
            for lg in logs
        ],
    }
