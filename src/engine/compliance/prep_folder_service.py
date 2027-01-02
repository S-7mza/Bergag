"""Dedicated Per-AO / Per-BDC Preparation Folder Service.

Reuses existing `DocFolder`, `DocFolderLink`, `CompanyDocument`, `CompanyDocumentVersion`,
and `VaultStorageService` (zero duplicate tables, zero DB migration needed).

Structure:
- AO: 1 parent folder (`taxonomy_code = "tender_prep:{portal_id}"`) + 3 envelope subfolders:
    - `tender_prep:{portal_id}:env1` -> Env. 1 · Administratif
    - `tender_prep:{portal_id}:env2` -> Env. 2 · Technique
    - `tender_prep:{portal_id}:env3` -> Env. 3 · Financier (Devis / BPDE)
- BDC: 1 flat folder (`taxonomy_code = "tender_prep:{portal_id}"`).

Permanent company Vault documents (CNSS, DGI, RC/Modèle 9, RIB, etc.) are symlinked via
`DocFolderLink` so renewing a certificate once refreshes every active AO/BDC automatically.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.bootstrap import ensure_primary_company_entity
from src.engine.compliance.taxonomy import get_sensitivity_for_doc_type
from src.models.documents_hub import (
    CompanyDocument,
    CompanyDocumentVersion,
    DocFolder,
    DocFolderLink,
)
from src.services.vault_storage import VaultStorageService

logger = logging.getLogger(__name__)

_ENV_LABELS: Dict[str, str] = {
    "env1": "Env. 1 · Administratif",
    "env2": "Env. 2 · Technique",
    "env3": "Env. 3 · Financier (Devis / BPDE)",
}

_ENV_LABELS_2ENV: Dict[str, str] = {
    "env1": "Env. 1 · Admin, Technique, CPS & RC",
    "env2": "Env. 2 · Financier (AE & BPDE)",
}

_ENV3_CODES = frozenset({
    "bpde",
    "devis_bdc",
    "devis",
    "acte_engagement",
    "financial_offer",
    "bordereau_prix",
    "offre_financiere_signee",
    "decompte_facture",
})
_ENV2_CODES = frozenset({
    "technical_offer",
    "memoire_technique",
    "memoire_technique_depose",
    "tech_methodologie",
    "tech_planning",
    "tech_cvs",
    "tech_references",
    "tech_certifs",
    "cps_specs",
    "pv_reception_provisoire",
    "pv_reception_definitive",
})

# Canonical 7-item starter Vault checklist codes (shared by readiness + live dossier checklists)
STARTER_VAULT_DEFS: Tuple[Tuple[str, str], ...] = (
    ("statuts_societe", "Statuts enregistrés de la société"),
    ("procuration_pouvoirs", "PV de nomination / Procuration"),
    ("rc_modele_9", "Registre de Commerce (Modèle 9)"),
    ("attestation_fiscale", "Attestation de régularité fiscale"),
    ("attestation_cnss", "Attestation CNSS"),
    ("rib", "RIB bancaire cacheté"),
    ("esign_certificate_meta", "Certificat signature électronique"),
)
STARTER_VAULT_CODES = frozenset(code for code, _ in STARTER_VAULT_DEFS)

# Permanent reusable company docs auto-linked into every active AO/BDC folder
_AUTO_LINK_VAULT_CODES = frozenset({
    "cnss_attestation",
    "attestation_cnss",
    "cnss",
    "tax_clearance",
    "attestation_fiscale",
    "dgi",
    "fiscal_attestation",
    "rc_model9",
    "rc_modele_9",
    "modele_9",
    "rc",
    "statuts",
    "statuts_societe",
    "procuration_pouvoirs",
    "rib",
    "electronic_signature",
    "esign_certificate_meta",
    "barid_esign",
    "assurance_rc",
    "assurance_rc_pro",
    "assurance_accidents_travail",
    "patente",
    "taxe_professionnelle",
})


def is_auto_link_permanent_code(doc_type_code: Optional[str]) -> bool:
    code_low = str(doc_type_code or "").strip().lower()
    if not code_low:
        return False
    return code_low in _AUTO_LINK_VAULT_CODES or any(
        tok in code_low
        for tok in ("cnss", "dgi", "fiscal", "modele", "rc_model", "rib", "statut", "procuration", "esign", "signature", "patente", "taxe_prof")
    )


def detect_envelope_mode(envelopes_summary: Optional[str]) -> str:
    """Detect whether an AO uses 2 or 3 electronic portal envelopes from its RC/analysis summary."""
    txt = str(envelopes_summary or "").lower()
    if not txt:
        return "3_env"
    if re.search(r"\b(?:2|deux)\s+enveloppes?\b", txt):
        return "2_env"
    if "dossier administratif" in txt and "dossier technique" in txt and re.search(r"(?:1[èe]re|premi[èe]re)\b", txt):
        return "2_env"
    return "3_env"


def resolve_envelope_key(doc_type_code: Optional[str], envelope_mode: str = "3_env") -> str:
    """Map a canonical `document_type_code` to portal envelope key (`env1`/`env2` or `env1`/`env2`/`env3`)."""
    c = str(doc_type_code or "").strip().lower()
    is_fin = c in _ENV3_CODES or any(tok in c for tok in ("devis", "bpde", "acte_engagement", "financ"))
    if envelope_mode == "2_env":
        return "env2" if is_fin else "env1"
    if is_fin:
        return "env3"
    if c in _ENV2_CODES or any(tok in c for tok in ("tech_", "methodolog", "memoire", "planning", "cv", "certif")):
        return "env2"
    return "env1"


def _build_folder_display_name(source_type: str, portal_id: int, reference: Optional[str], title: Optional[str]) -> str:
    prefix = "AO" if str(source_type or "ao").lower() == "ao" else "BDC"
    ref_clean = " ".join(str(reference or "").split())[:36]
    title_clean = " ".join(str(title or "").split())[:80]
    if ref_clean and title_clean:
        return f"{prefix} {ref_clean} — {title_clean}"[:175]
    if title_clean:
        return f"{prefix} #{portal_id} — {title_clean}"[:175]
    return f"{prefix} #{portal_id}"


async def _get_or_create_folder(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    taxonomy_code: str,
    display_name: str,
    description: str = "",
    parent_id: Optional[uuid.UUID] = None,
    sort_order: int = 0,
) -> DocFolder:
    existing = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.tenant_id == tenant_id,
                DocFolder.taxonomy_code == taxonomy_code,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.archived_at is not None:
            existing.archived_at = None
        return existing
    fld = DocFolder(
        tenant_id=tenant_id,
        parent_id=parent_id,
        taxonomy_code=taxonomy_code,
        display_name=display_name[:180],
        description=description[:400],
        sort_order=sort_order,
        is_system=True,
    )
    session.add(fld)
    await session.flush()
    return fld


async def _ensure_link(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    folder_id: uuid.UUID,
    document_id: uuid.UUID,
) -> bool:
    exists = (
        await session.execute(
            select(DocFolderLink.id).where(
                DocFolderLink.folder_id == folder_id,
                DocFolderLink.document_id == document_id,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if exists is not None:
        return False
    session.add(DocFolderLink(tenant_id=tenant_id, folder_id=folder_id, document_id=document_id))
    return True


async def _load_envelopes_summary_for_portal(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
) -> Optional[str]:
    """Read `envelopes_summary` from the latest v3 AI analysis run for an AO (safe fallback: None)."""
    try:
        from src.models.ai_auto import AiAnalysisRun

        res = (
            await session.execute(
                select(AiAnalysisRun.result_json)
                .where(
                    AiAnalysisRun.tenant_id == tenant_id,
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.schema_version == "3.0",
                )
                .order_by(AiAnalysisRun.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(res, dict):
            dr = res.get("documentation_requirements") or res.get("documentation") or {}
            if isinstance(dr, dict):
                return dr.get("envelopes_summary")
    except Exception:
        return None
    return None


async def ensure_tender_prep_folder(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    source_type: str = "ao",
    reference: Optional[str] = None,
    title: Optional[str] = None,
    auto_link_existing: bool = True,
    envelopes_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """Idempotently create/return the dedicated preparation folder (+ 2 or 3 envelope subfolders matching the AO)."""
    pid = int(portal_id)
    is_ao = str(source_type or "ao").lower() == "ao"
    parent_tax = f"tender_prep:{pid}"
    display = _build_folder_display_name(source_type, pid, reference, title)
    parent = await _get_or_create_folder(
        session,
        tenant_id=tenant_id,
        taxonomy_code=parent_tax,
        display_name=display,
        description=f"Dossier de préparation dédié — {source_type.upper()} #{pid}",
        parent_id=None,
        sort_order=900,
    )

    if is_ao:
        eff_summary = envelopes_summary
        if eff_summary is None:
            eff_summary = await _load_envelopes_summary_for_portal(
                session, tenant_id=tenant_id, portal_id=pid
            )
        env_mode = detect_envelope_mode(eff_summary)
    else:
        env_mode = "flat"

    envelopes: Dict[str, DocFolder] = {}
    if is_ao:
        env_specs = (
            (("env1", _ENV_LABELS_2ENV["env1"]), ("env2", _ENV_LABELS_2ENV["env2"]))
            if env_mode == "2_env"
            else (("env1", _ENV_LABELS["env1"]), ("env2", _ENV_LABELS["env2"]), ("env3", _ENV_LABELS["env3"]))
        )
        for order_i, (env_key, env_label) in enumerate(env_specs, start=901):
            fld = await _get_or_create_folder(
                session,
                tenant_id=tenant_id,
                taxonomy_code=f"{parent_tax}:{env_key}",
                display_name=env_label,
                description=f"{env_label} — {display}",
                parent_id=parent.id,
                sort_order=order_i,
            )
            # If upgrading an existing 3-env AO folder to 2-env, preserve old tech links in env1 before renaming env2
            if env_mode == "2_env" and env_key == "env2" and fld.display_name == _ENV_LABELS["env2"]:
                env1_fld = envelopes.get("env1")
                if env1_fld is not None:
                    old_links = (
                        await session.execute(select(DocFolderLink).where(DocFolderLink.folder_id == fld.id))
                    ).scalars().all()
                    for olk in old_links:
                        await _ensure_link(session, tenant_id=tenant_id, folder_id=env1_fld.id, document_id=olk.document_id)
                        await session.delete(olk)
            if fld.display_name != env_label:
                fld.display_name = env_label[:180]
                fld.description = f"{env_label} — {display}"[:400]
            fld.sort_order = order_i
            fld.archived_at = None
            envelopes[env_key] = fld

        # Soft-archive unused `:env3` folder when AO only requires 2 electronic envelopes (and move any links to env2)
        if env_mode == "2_env":
            old_env3 = (
                await session.execute(
                    select(DocFolder).where(
                        DocFolder.tenant_id == tenant_id,
                        DocFolder.taxonomy_code == f"{parent_tax}:env3",
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if old_env3 is not None:
                env2_target = envelopes.get("env2")
                if env2_target is not None:
                    e3_links = (
                        await session.execute(select(DocFolderLink).where(DocFolderLink.folder_id == old_env3.id))
                    ).scalars().all()
                    for lk in e3_links:
                        await _ensure_link(session, tenant_id=tenant_id, folder_id=env2_target.id, document_id=lk.document_id)
                        await session.delete(lk)
                if old_env3.archived_at is None:
                    old_env3.archived_at = datetime.now(timezone.utc)

    if auto_link_existing:
        # 1. Symlink tender-specific documents belonging to this exact portal_id
        t_docs = (
            await session.execute(
                select(CompanyDocument).where(
                    CompanyDocument.tenant_id == tenant_id,
                    CompanyDocument.source_portal_id == pid,
                )
            )
        ).scalars().all()
        for td in t_docs:
            env_k = resolve_envelope_key(td.document_type_code, envelope_mode=env_mode)
            target = envelopes.get(env_k) if is_ao else parent
            if target is not None:
                await _ensure_link(session, tenant_id=tenant_id, folder_id=target.id, document_id=td.id)

        # 2. Symlink reusable permanent Vault documents into Env. 1 (or flat BDC folder)
        v_target = envelopes.get("env1") if is_ao else parent
        if v_target is not None:
            v_docs = (
                await session.execute(
                    select(CompanyDocument).where(
                        CompanyDocument.tenant_id == tenant_id,
                        CompanyDocument.archived_at.is_(None),
                        CompanyDocument.is_tender_specific == False,  # noqa: E712
                    ).order_by(desc(CompanyDocument.updated_at)).limit(80)
                )
            ).scalars().all()
            seen_codes = set()
            for vd in v_docs:
                code_low = str(vd.document_type_code or "").lower()
                if code_low in seen_codes:
                    continue
                if is_auto_link_permanent_code(code_low):
                    await _ensure_link(session, tenant_id=tenant_id, folder_id=v_target.id, document_id=vd.id)
                    seen_codes.add(code_low)

    await session.flush()
    return {
        "parent": parent,
        "envelopes": envelopes,
        "is_ao": is_ao,
        "envelope_mode": env_mode,
    }


async def sync_permanent_doc_to_active_dossiers(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    document_type_code: Optional[str],
) -> int:
    """Propagate a reusable permanent company doc into every active (non-historical) `tender_prep:*` dossier."""
    if not is_auto_link_permanent_code(document_type_code):
        return 0
    all_prep = (
        await session.execute(
            select(DocFolder).where(
                DocFolder.tenant_id == tenant_id,
                DocFolder.archived_at.is_(None),
                DocFolder.taxonomy_code.like("tender_prep:%"),
            )
        )
    ).scalars().all()
    if not all_prep:
        return 0

    roots: List[DocFolder] = []
    children_by_parent: Dict[uuid.UUID, List[DocFolder]] = {}
    for f in all_prep:
        code = str(f.taxonomy_code or "")
        if code.endswith((":env1", ":env2", ":env3")):
            if f.parent_id:
                children_by_parent.setdefault(f.parent_id, []).append(f)
        else:
            meta = f.dossier_meta if isinstance(f.dossier_meta, dict) else {}
            if meta.get("is_historical"):
                continue
            roots.append(f)

    linked = 0
    for root in roots:
        env_children = children_by_parent.get(root.id, [])
        env1 = next((c for c in env_children if str(c.taxonomy_code or "").endswith(":env1")), None)
        target = env1 if env1 is not None else root
        existed = (
            await session.execute(
                select(DocFolderLink.id).where(
                    DocFolderLink.tenant_id == tenant_id,
                    DocFolderLink.folder_id == target.id,
                    DocFolderLink.document_id == document_id,
                ).limit(1)
            )
        ).scalar_one_or_none()
        if existed is None:
            session.add(DocFolderLink(tenant_id=tenant_id, folder_id=target.id, document_id=document_id))
            linked += 1
    if linked:
        await session.flush()
    return linked


async def link_document_to_tender_folder(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    document_id: uuid.UUID,
    document_type_code: Optional[str] = None,
    source_type: str = "ao",
    reference: Optional[str] = None,
    title: Optional[str] = None,
) -> Tuple[DocFolder, DocFolder]:
    """Ensure the tender's dedicated folder exists and link `document_id` into the right envelope."""
    bundle = await ensure_tender_prep_folder(
        session,
        tenant_id=tenant_id,
        portal_id=portal_id,
        source_type=source_type,
        reference=reference,
        title=title,
        auto_link_existing=False,
    )
    parent: DocFolder = bundle["parent"]
    envelopes: Dict[str, DocFolder] = bundle["envelopes"]
    env_k = resolve_envelope_key(document_type_code, envelope_mode=bundle.get("envelope_mode", "3_env"))
    target = envelopes.get(env_k) if bundle["is_ao"] else parent
    await _ensure_link(session, tenant_id=tenant_id, folder_id=target.id, document_id=document_id)
    await session.flush()
    return parent, target


async def save_generated_bytes_to_prep_folder(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    actor_email: str,
    doc_type_code: str,
    title: str,
    file_name: str,
    content_bytes: bytes,
    mime_type: str,
    source_type: str = "ao",
    tender_reference: Optional[str] = None,
    tender_title: Optional[str] = None,
    metadata_extra: Optional[Dict[str, Any]] = None,
    storage: Optional[VaultStorageService] = None,
) -> Dict[str, Any]:
    """Persist a generated template draft (`v1` or `v+1`) into the AO/BDC's dedicated Hub folder."""
    vault = storage or VaultStorageService()
    pid = int(portal_id)
    safe_code = re.sub(r"[^a-z0-9_]+", "_", (doc_type_code or "tender_doc").lower()).strip("_")[:64] or "tender_doc"
    entity = await ensure_primary_company_entity(session, tenant_id)

    stored = vault.store(tenant_id, file_name, content_bytes, mime_type)
    sha256_hex = stored.get("sha256") or hashlib.sha256(content_bytes).hexdigest()

    # Reuse existing tender-specific draft document of same type unless it is already locked as signed_final
    existing_doc = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == tenant_id,
                CompanyDocument.source_portal_id == pid,
                CompanyDocument.document_type_code == safe_code,
            ).order_by(desc(CompanyDocument.updated_at)).limit(1)
        )
    ).scalar_one_or_none()

    meta_in = dict(metadata_extra or {})
    meta_in["generated_draft"] = True
    meta_in["generated_at"] = datetime.now(timezone.utc).isoformat()
    meta_in["generated_by"] = actor_email

    if existing_doc is not None and not (existing_doc.metadata_json or {}).get("is_signed_final"):
        doc = existing_doc
        prev_vers = (
            await session.execute(
                select(CompanyDocumentVersion).where(CompanyDocumentVersion.document_id == doc.id)
            )
        ).scalars().all()
        for pv in prev_vers:
            pv.is_current = False
        next_num = max((pv.version_number for pv in prev_vers), default=0) + 1
        doc.title = title[:255]
        merged_meta = dict(doc.metadata_json or {})
        merged_meta.update(meta_in)
        doc.metadata_json = merged_meta
    else:
        next_num = 1
        doc = CompanyDocument(
            tenant_id=tenant_id,
            entity_id=entity.id,
            document_type_code=safe_code,
            title=title[:255],
            sensitivity_level=get_sensitivity_for_doc_type(safe_code),
            scope_type="company",
            sector_code="general",
            verification_status="pending_review",
            verification_method="generated_template",
            metadata_json=meta_in,
            is_tender_specific=True,
            source_portal_id=pid,
        )
        session.add(doc)
        await session.flush()

    ver = CompanyDocumentVersion(
        tenant_id=tenant_id,
        document_id=doc.id,
        version_number=next_num,
        supersedes_version_id=doc.current_version_id if next_num > 1 else None,
        file_name=stored["file_name"],
        mime_type=stored["mime_type"],
        byte_size=stored["byte_size"],
        sha256=sha256_hex,
        storage_rel_path=stored["storage_rel_path"],
        uploaded_by=actor_email,
        is_current=True,
    )
    session.add(ver)
    await session.flush()
    doc.current_version_id = ver.id

    parent_fld, target_fld = await link_document_to_tender_folder(
        session,
        tenant_id=tenant_id,
        portal_id=pid,
        document_id=doc.id,
        document_type_code=safe_code,
        source_type=source_type,
        reference=tender_reference,
        title=tender_title,
    )
    return {
        "document_id": str(doc.id),
        "version_id": str(ver.id),
        "version_number": next_num,
        "file_name": ver.file_name,
        "download_url": f"/api/documents/items/{doc.id}/download",
        "folder_id": str(parent_fld.id),
        "envelope_folder_id": str(target_fld.id),
        "envelope_key": resolve_envelope_key(safe_code),
    }


async def get_tender_prep_folder_summary(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    source_type: str = "ao",
    reference: Optional[str] = None,
    title: Optional[str] = None,
    envelopes_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """Return full dedicated folder summary including envelope subfolders & latest files."""
    bundle = await ensure_tender_prep_folder(
        session,
        tenant_id=tenant_id,
        portal_id=portal_id,
        source_type=source_type,
        reference=reference,
        title=title,
        auto_link_existing=True,
        envelopes_summary=envelopes_summary,
    )
    env_mode = bundle.get("envelope_mode", "3_env")
    parent: DocFolder = bundle["parent"]
    envelopes: Dict[str, DocFolder] = bundle["envelopes"]
    folder_ids = [parent.id] + [f.id for f in envelopes.values()]
    folder_key_by_id = {parent.id: "root"}
    for ek, ef in envelopes.items():
        folder_key_by_id[ef.id] = ek

    links = (
        await session.execute(select(DocFolderLink).where(DocFolderLink.folder_id.in_(folder_ids)))
    ).scalars().all()
    doc_ids = list({lk.document_id for lk in links})
    doc_env_map: Dict[uuid.UUID, str] = {}
    for lk in links:
        doc_env_map[lk.document_id] = folder_key_by_id.get(lk.folder_id, "root")

    docs_out: List[Dict[str, Any]] = []
    if doc_ids:
        docs = (
            await session.execute(
                select(CompanyDocument)
                .where(CompanyDocument.tenant_id == tenant_id, CompanyDocument.id.in_(doc_ids))
                .order_by(desc(CompanyDocument.updated_at))
            )
        ).scalars().all()
        ver_ids = [d.current_version_id for d in docs if d.current_version_id]
        vers_by_id: Dict[uuid.UUID, CompanyDocumentVersion] = {}
        if ver_ids:
            for v in (
                await session.execute(
                    select(CompanyDocumentVersion).where(CompanyDocumentVersion.id.in_(ver_ids))
                )
            ).scalars().all():
                vers_by_id[v.id] = v

        for d in docs:
            v = vers_by_id.get(d.current_version_id) if d.current_version_id else None
            meta = d.metadata_json if isinstance(d.metadata_json, dict) else {}
            docs_out.append({
                "id": str(d.id),
                "document_type_code": d.document_type_code,
                "title": d.title,
                "envelope_key": doc_env_map.get(d.id, "root"),
                "is_tender_specific": bool(d.is_tender_specific),
                "is_signed_final": bool(meta.get("is_signed_final")),
                "generated_draft": bool(meta.get("generated_draft")),
                "scenario_name": meta.get("scenario_name"),
                "margin_pct": meta.get("margin_pct"),
                "total_ttc": meta.get("total_ttc"),
                "verification_status": d.verification_status,
                "version_number": v.version_number if v else 1,
                "file_name": v.file_name if v else None,
                "download_url": f"/api/documents/items/{d.id}/download",
            })

    tender_files = [d for d in docs_out if d["is_tender_specific"]]
    vault_files = [d for d in docs_out if not d["is_tender_specific"]]
    env_list = [
        {"key": ek, "id": str(ef.id), "label": ef.display_name}
        for ek, ef in envelopes.items()
    ]
    return {
        "folder_id": str(parent.id),
        "taxonomy_code": parent.taxonomy_code,
        "display_name": parent.display_name,
        "hub_url": f"/documents?folder={parent.id}",
        "source_type": "ao" if bundle["is_ao"] else "bdc",
        "envelope_mode": env_mode,
        "envelopes": env_list,
        "files": docs_out,
        "counts": {
            "total": len(docs_out),
            "tender_specific": len(tender_files),
            "linked_vault": len(vault_files),
            "generated_drafts": sum(1 for d in tender_files if d["generated_draft"] and not d["is_signed_final"]),
            "signed_finals": sum(1 for d in tender_files if d["is_signed_final"] or d["verification_status"] == "confirmed"),
        },
    }
