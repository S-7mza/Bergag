"""Tenant-scoped Company Documents Hub tools for Mostachar AI (text & Live Voice).

Provides 100% real-data access to:
- `query_company_documents`: search uploaded documents, exact expiry/issue/review dates,
  validity evaluation, verification status, folder taxonomy_code, and deep-link URLs.
- `get_documents_readiness_summary`: readiness score, 5 priority queues, active renewal
  requests, and entity bidder_type/sectors.
- `get_document_renewal_guide`: step-by-step renewal/acquisition guide (`action_mode`,
  steps, supporting_docs, portal_url, legal_note) + exact `/documents` deep-link URL.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from src.engine.compliance.acquisition_service import get_procedure_guidance
from src.engine.compliance.bootstrap import ensure_primary_company_entity
from src.engine.compliance.readiness_service import compute_company_readiness
from src.engine.compliance.taxonomy import (
    DOC_TYPE_META,
    get_folder_code_for_doc_type,
    get_label_for_doc_type,
)
from src.engine.compliance.validity_engine import evaluate_document_validity
from src.models.documents_hub import (
    CompanyDocument,
    DocAcquisitionRequest,
    DocFolder,
    DocFolderLink,
)


class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryCompanyDocumentsArgs(_StrictArgs):
    document_type_code: Optional[str] = Field(
        default=None,
        max_length=80,
        description="Optional canonical type code or French/Arabic alias (e.g. 'attestation_cnss', 'cnss', 'dgi', 'fiscale', 'rc_modele_9', 'esign', 'barid', 'onssa', 'btp', 'rib').",
    )
    query: Optional[str] = Field(
        default=None,
        max_length=160,
        description="Free-text search on document title, issuing authority, certificate number, or covered activity.",
    )
    status_filter: Optional[str] = Field(
        default=None,
        max_length=48,
        description="Optional status filter: 'expired', 'expiring', 'missing', 'awaiting_verification', 'compliant'.",
    )
    limit: int = Field(default=15, ge=1, le=40)


class EmptyDocsArgs(_StrictArgs):
    pass


class RenewalGuideArgs(_StrictArgs):
    document_type_code: str = Field(
        ...,
        min_length=2,
        max_length=80,
        description="Document type code or common alias (e.g. 'attestation_cnss', 'cnss', 'fiscale', 'dgi', 'esign_certificate_meta', 'barid', 'modele_9', 'btp_qualification', 'onssa_approval', 'rib').",
    )


_DOC_ALIASES: Dict[str, str] = {
    "cnss": "attestation_cnss",
    "damancom": "attestation_cnss",
    "bds": "bds_cnss",
    "fiscale": "attestation_fiscale",
    "fiscal": "attestation_fiscale",
    "dgi": "attestation_fiscale",
    "simpl": "attestation_fiscale",
    "impots": "attestation_fiscale",
    "impôt": "attestation_fiscale",
    "taxe": "taxe_professionnelle",
    "patente": "taxe_professionnelle",
    "tp": "taxe_professionnelle",
    "rc": "rc_modele_9",
    "modele 9": "rc_modele_9",
    "modèle 9": "rc_modele_9",
    "modele_9": "rc_modele_9",
    "registre de commerce": "rc_modele_9",
    "esign": "esign_certificate_meta",
    "e-sign": "esign_certificate_meta",
    "barid": "esign_certificate_meta",
    "barid esign": "esign_certificate_meta",
    "signature": "esign_certificate_meta",
    "certificat signature": "esign_certificate_meta",
    "declaration": "declaration_honneur",
    "déclaration": "declaration_honneur",
    "honneur": "declaration_honneur",
    "procuration": "procuration_pouvoirs",
    "pouvoir": "procuration_pouvoirs",
    "pouvoirs": "procuration_pouvoirs",
    "caution": "cautionnement_provisoire",
    "cautionnement": "cautionnement_provisoire",
    "groupement": "convention_groupement",
    "convention": "convention_groupement",
    "consortium": "convention_groupement",
    "rib": "rib",
    "banque": "rib",
    "btp": "btp_qualification",
    "classification": "btp_qualification",
    "bet": "bet_agrement",
    "labo": "lab_btp_qualification",
    "onssa": "onssa_approval",
    "sanitaire": "onssa_approval",
    "passi": "passi_provider",
    "dgssi": "passi_provider",
    "anrt": "anrt_equipment_approval",
    "oem": "oem_authorization",
    "constructeur": "oem_authorization",
    "maf": "oem_authorization",
    "reference": "technical_reference",
    "référence": "technical_reference",
    "visite technique": "visite_technique",
    "narsa": "visite_technique",
    "auto-entrepreneur": "auto_entrepreneur_reg",
    "auto entrepreneur": "auto_entrepreneur_reg",
    "cooperative": "cooperative_reg",
    "coopérative": "cooperative_reg",
    "architecte": "architect_order_attestation",
    "gardiennage": "gardiennage_autorisation",
    "carte pro": "agent_carte_pro",
    "ammps": "medical_device_reg",
    "dispositif medical": "medical_device_reg",
    "dechets": "waste_hazardous_auth",
    "déchets": "waste_hazardous_auth",
    "transport": "transport_vehicle_auth",
}


def normalize_doc_type_alias(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip().lower()
    if s in DOC_TYPE_META:
        return s
    if s in _DOC_ALIASES:
        return _DOC_ALIASES[s]
    for alias, code in _DOC_ALIASES.items():
        if alias in s:
            return code
    for code, meta in DOC_TYPE_META.items():
        lbl = str(meta.get("label") or "").lower()
        if s in lbl or s in code:
            return code
    return s


def build_documents_deep_link(
    *,
    tab: str = "vault",
    folder_code: Optional[str] = None,
    doc_type_code: Optional[str] = None,
    action: Optional[str] = None,
    return_to: Optional[str] = None,
) -> str:
    params: Dict[str, str] = {}
    if tab and tab in ("readiness", "vault", "requests", "entities", "audit"):
        params["tab"] = tab
    if folder_code:
        params["folder"] = folder_code
    if doc_type_code:
        params["doc"] = doc_type_code
    if action and action in ("upload", "renew", "guide", "open"):
        params["action"] = action
    if return_to and return_to.startswith("/") and not return_to.startswith("//"):
        params["return_to"] = return_to
    qs = urlencode(params)
    return f"/documents?{qs}" if qs else "/documents"


def _add_doc_citation(ctx: Any, ref: str, label: str, excerpt: str) -> None:
    if ref not in ctx.retrieved_source_refs:
        ctx.retrieved_source_refs.add(ref)
        ctx.collected_citations.append({
            "source_type": "evidence",
            "source_ref": ref,
            "page_or_article": label[:120],
            "excerpt_preview": excerpt[:280],
            "verified": True,
        })


async def tool_query_company_documents(ctx: Any, args: QueryCompanyDocumentsArgs) -> Dict[str, Any]:
    """Query tenant's uploaded Company Documents Hub with real validity & expiry dates."""
    if not ctx.tenant_id:
        return {"ok": False, "error": "Espace entreprise manquant."}

    target_type = normalize_doc_type_alias(args.document_type_code) if args.document_type_code else None
    free_q = (args.query or "").strip().lower()
    if not target_type and free_q:
        inferred = normalize_doc_type_alias(free_q)
        if inferred in DOC_TYPE_META:
            target_type = inferred

    docs = (
        await ctx.session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == ctx.tenant_id,
                CompanyDocument.archived_at.is_(None),
            )
        )
    ).scalars().all()

    folders_rows = (
        await ctx.session.execute(
            select(DocFolder).where(DocFolder.tenant_id == ctx.tenant_id, DocFolder.archived_at.is_(None))
        )
    ).scalars().all()
    folder_by_id = {f.id: f for f in folders_rows}

    links_rows = (
        await ctx.session.execute(select(DocFolderLink).where(DocFolderLink.tenant_id == ctx.tenant_id))
    ).scalars().all()
    folder_ids_by_doc: Dict[Any, List[Any]] = {}
    for lk in links_rows:
        folder_ids_by_doc.setdefault(lk.document_id, []).append(lk.folder_id)

    today = date.today()
    items: List[Dict[str, Any]] = []
    for d in docs:
        if target_type and d.document_type_code != target_type:
            continue
        if not target_type and free_q:
            hay = " ".join([
                d.title or "",
                d.document_type_code or "",
                get_label_for_doc_type(d.document_type_code),
                d.issuing_authority or "",
                d.certificate_number or "",
                d.activity_covered or "",
            ]).lower()
            if free_q not in hay:
                continue

        doc_max_age = (
            365
            if d.document_type_code in ("attestation_fiscale", "attestation_cnss", "auto_entrepreneur_reg")
            else None
        )
        ev = evaluate_document_validity(
            verification_status=d.verification_status,
            validity_rule_type=d.validity_rule_type,
            issue_date=d.issue_date,
            expiry_date=d.expiry_date,
            next_review_date=d.next_review_date,
            max_age_days=doc_max_age,
            estimated_lead_time_days=d.estimated_lead_time_days,
            needs_review_reason=d.needs_review_reason,
            is_tender_specific=d.is_tender_specific,
        )
        if args.status_filter:
            sf = args.status_filter.strip().lower()
            if sf == "expiring" and ev.status not in ("expiring_before_required_stage",):
                continue
            if sf == "expired" and ev.status not in ("expired", "max_age_exceeded"):
                continue
            if sf == "awaiting_verification" and d.verification_status == "confirmed":
                continue
            if sf == "compliant" and ev.status != "compliant":
                continue

        fids = folder_ids_by_doc.get(d.id) or []
        primary_folder = folder_by_id.get(fids[0]) if fids else None
        f_code = (primary_folder.taxonomy_code if primary_folder else None) or get_folder_code_for_doc_type(d.document_type_code)
        f_name = primary_folder.display_name if primary_folder else f_code

        items.append({
            "document_id": str(d.id),
            "title": d.title,
            "document_type_code": d.document_type_code,
            "document_type_label": get_label_for_doc_type(d.document_type_code),
            "issuing_authority": d.issuing_authority,
            "certificate_number": d.certificate_number,
            "activity_covered": d.activity_covered,
            "issue_date": d.issue_date.isoformat() if d.issue_date else None,
            "expiry_date": d.expiry_date.isoformat() if d.expiry_date else None,
            "next_review_date": d.next_review_date.isoformat() if d.next_review_date else None,
            "max_age_days": doc_max_age,
            "days_remaining": ev.days_remaining,
            "status": ev.status,
            "verification_status": d.verification_status,
            "lead_time_breached": ev.lead_time_breached,
            "reasons": list(ev.reasons or []),
            "folder_code": f_code,
            "folder_name": f_name,
            "update_url": build_documents_deep_link(tab="vault", folder_code=f_code, doc_type_code=d.document_type_code, action="renew"),
        })

    items.sort(key=lambda x: (x["days_remaining"] is None, x["days_remaining"] if x["days_remaining"] is not None else 99999))
    items = items[: args.limit]

    # If user asked for a specific doc type that is NOT yet uploaded, include exact upload deep-link + renewal guide!
    missing_hint = None
    if target_type and not items and target_type in DOC_TYPE_META:
        f_code = get_folder_code_for_doc_type(target_type)
        g = get_procedure_guidance(target_type)
        missing_hint = {
            "document_type_code": target_type,
            "document_type_label": get_label_for_doc_type(target_type),
            "status": "missing_from_hub",
            "folder_code": f_code,
            "upload_url": build_documents_deep_link(tab="vault", folder_code=f_code, doc_type_code=target_type, action="upload"),
            "action_mode": g["action_mode"],
            "action_mode_label": g["action_mode_label"],
            "portal_url": g["portal_url"],
            "steps": g["steps"],
            "legal_note": g["legal_note"],
        }

    _add_doc_citation(
        ctx,
        f"docs_vault:{target_type or 'all'}",
        f"Coffre Documents ({target_type or 'toutes pièces'})",
        f"{len(items)} document(s) trouvé(s) dans le coffre au {today.isoformat()}.",
    )

    return {
        "ok": True,
        "reference_date": today.isoformat(),
        "total_uploaded_in_vault": len(docs),
        "matched_count": len(items),
        "documents": items,
        "missing_document_hint": missing_hint,
        "note": "Si un document a expiry_date=null, Bergag n'invente jamais de date d'expiration.",
    }


async def tool_get_documents_readiness_summary(ctx: Any, _args: EmptyDocsArgs) -> Dict[str, Any]:
    """Return full tenant Documents Hub readiness score, 5 priority queues, and active requests."""
    if not ctx.tenant_id:
        return {"ok": False, "error": "Espace entreprise manquant."}
    readiness = await compute_company_readiness(ctx.session, ctx.tenant_id)
    entity = await ensure_primary_company_entity(ctx.session, ctx.tenant_id)
    reqs = (
        await ctx.session.execute(
            select(DocAcquisitionRequest).where(
                DocAcquisitionRequest.tenant_id == ctx.tenant_id,
                DocAcquisitionRequest.status.notin_(["issued", "cancelled"]),
            )
        )
    ).scalars().all()

    queues_compact = {
        k: [
            {
                "title": it.get("title"),
                "document_type_code": it.get("document_type_code"),
                "status": it.get("status"),
                "due_date": it.get("due_date"),
                "required_stage": it.get("required_stage"),
                "reason": ((it.get("reasons") or [None])[0] or it.get("next_action")),
            }
            for it in (v or [])[:8]
        ]
        for k, v in (readiness.get("queues") or {}).items()
    }

    _add_doc_citation(
        ctx,
        "docs_readiness:summary",
        "Indice de préparation — Coffre Documents",
        f"Score : {readiness.get('readiness_score_pct', 0)}% · {readiness.get('counts', {})}",
    )

    return {
        "ok": True,
        "entity": {
            "legal_name": entity.legal_name,
            "legal_form": entity.legal_form,
            "bidder_type": entity.bidder_type,
            "sectors": list(entity.sectors or []),
        },
        "readiness_score_pct": readiness.get("readiness_score_pct", 0),
        "counts": readiness.get("counts") or {},
        "priority_queues": queues_compact,
        "active_requests": [
            {
                "title": r.title,
                "document_type_code": r.document_type_code,
                "status": r.status,
                "authority_name": r.authority_name,
                "authority_url": r.authority_url,
            }
            for r in reqs[:10]
        ],
        "documents_url": "/documents",
    }


async def tool_get_document_renewal_guide(ctx: Any, args: RenewalGuideArgs) -> Dict[str, Any]:
    """Return step-by-step renewal/acquisition instructions + exact `/documents` upload deep-link."""
    code = normalize_doc_type_alias(args.document_type_code) or args.document_type_code
    folder_code = get_folder_code_for_doc_type(code)
    guidance = get_procedure_guidance(code)
    deep_link = build_documents_deep_link(
        tab="vault",
        folder_code=folder_code,
        doc_type_code=code,
        action="upload",
    )
    _add_doc_citation(
        ctx,
        f"docs_guide:{code}",
        f"Guide démarche : {get_label_for_doc_type(code)}",
        guidance.get("legal_note") or guidance.get("action_mode_label") or "",
    )
    return {
        "ok": True,
        "document_type_code": code,
        "document_type_label": get_label_for_doc_type(code),
        "folder_code": folder_code,
        "upload_deep_link": deep_link,
        "requests_tab_url": "/documents?tab=requests",
        **guidance,
    }


HOW_TO_TASK_MAP = """HOW-TO APP NAVIGATION & TASKS (direct the user accurately using `navigate_to_page`):
- Update/upload/renew ANY company document (CNSS, DGI, Modèle 9, Barid eSign, RIB, BTP, ONSSA, etc.): call `get_document_renewal_guide` (and `query_company_documents` if asking about expiry/status) + `navigate_to_page(page='documents', documents_tab='vault', folder_code=..., doc_type=..., doc_action='upload')`.
- Check overall document readiness / expiring queue: `get_documents_readiness_summary` + `navigate_to_page(page='documents', documents_tab='readiness')`.
- Track issuance/renewal requests: `navigate_to_page(page='documents', documents_tab='requests')`.
- Change company legal form / bidder_type / sectors / consortium members: `navigate_to_page(page='documents', documents_tab='entities')`.
- View tender preparation / BPDE / quote / Pack Administratif AO ZIP: `navigate_to_page(page='preparation', portal_id=...)`.
- Filter/search the active BDC or AO list on the home page (e.g. "only maison de l'artisan BDCs", "show IT AOs"): `navigate_to_page(page='offers', source_type='bdc'|'ao', query='<buyer or keyword>')`. NEVER send the user to `/radar` when they ask to filter the active BDC/AO offers list!
- Inspect buyers, competitors, Art. 91 caps, historical award prices & win rates: `navigate_to_page(page='radar' | 'buyer_radar' | 'competitor_radar', buyer_name=...)`.
- View active offers & follow-ups: `navigate_to_page(page='pipeline')`.
- Edit company scoring preferences / keywords: `navigate_to_page(page='settings')`.
- Edit official company identity (ICE, RC, RIB, legal rep): `navigate_to_page(page='company_profile')`."""
