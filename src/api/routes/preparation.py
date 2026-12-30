"""API endpoints for Tender Preparation Studio (/dossier/{portal_id}/preparer)."""

import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import User, get_current_user, require_role
from src.api.routes.ao_brief import ATTACHMENTS_CACHE_DIR, extract_dce_texts_for_prompt
from src.api.routes.company_profile import load_company_profile
from src.config.settings import settings
from src.database.session import get_db_session
from src.engine.bid_prep import (
    build_initial_preparation,
    build_linkedin_search_url,
    build_preparation_extraction_prompt,
    build_supplier_search_links,
    compute_readiness,
    extract_preparation_with_ai,
    load_prep_fallback,
    merge_extracted_requirements,
    normalize_financials,
    parse_json_payload,
    record_generation_snapshot,
    save_prep_fallback,
    sync_pricing_override_to_sourcing,
    sync_sourcing_to_pricing_override,
)
from src.engine.doc_generator import (
    generate_acte_engagement_docx,
    generate_complete_bid_pack_zip,
    generate_declaration_honneur_docx,
    generate_devis_docx,
    generate_devis_xlsx,
    generate_dossier_technique_docx,
    generate_internal_pricing_xlsx,
    generate_portal_pdf,
    generate_rfq_fournisseur_docx,
    validate_portal_file_size,
)
from src.models.preparation import TenderPreparation
from src.models.tender import AoDetail, Tender

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/dossier", tags=["Tender Preparation Studio"])


class PreparationSavePayload(BaseModel):
    checklist: List[Dict[str, Any]] = Field(default_factory=list)
    sourcing_items: List[Dict[str, Any]] = Field(default_factory=list)
    profiles_needed: List[Dict[str, Any]] = Field(default_factory=list)
    equipment_needed: List[Dict[str, Any]] = Field(default_factory=list)
    analysis_meta: Dict[str, Any] = Field(default_factory=dict)
    notes: str = Field(default="")


class PreparationImportJsonPayload(BaseModel):
    raw_json: str


def _resolve_cached_zip(portal_id: int) -> Path:
    preferred = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    if preferred.exists():
        return preferred
    return ATTACHMENTS_CACHE_DIR / f"{portal_id}.zip"


def _extract_cached_dce_text(portal_id: int, source_type: str) -> str:
    zip_path = _resolve_cached_zip(portal_id)
    if not zip_path.exists():
        return ""
    bundle = extract_dce_texts_for_prompt(zip_path, max_chars=32000, source_type=source_type)
    sections = bundle.get("sections") or []
    return "\n\n".join(
        s if isinstance(s, str) else f"[{s.get('filename', 'DCE')}]\n{s.get('text', '')}"
        for s in sections
    )


async def _extract_cached_dce_text_async(portal_id: int, source_type: str) -> str:
    import asyncio
    return await asyncio.to_thread(_extract_cached_dce_text, portal_id, source_type)


async def _load_tender_and_ao(portal_id: int, session: AsyncSession) -> tuple[Any, Optional[Any]]:
    stmt = (
        select(Tender)
        .options(
            selectinload(Tender.buyer),
            selectinload(Tender.line_items),
        )
        .where(Tender.portal_id == portal_id)
    )
    res = await session.execute(stmt)
    tender = res.scalar_one_or_none()
    if not tender:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    ao_detail: Optional[AoDetail] = getattr(tender, "ao_detail", None)
    if ao_detail is None and (tender.source_type or "").lower() == "ao":
        try:
            ao_res = await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))
            ao_detail = ao_res.scalar_one_or_none()
        except Exception:
            ao_detail = None

    # Detach into plain SimpleNamespace snapshots so subsequent session.commit()/rollback()
    # in _load_or_init_preparation/_persist_preparation can never trigger MissingGreenlet.
    buyer_obj = getattr(tender, "buyer", None)
    buyer_snap = (
        SimpleNamespace(
            official_name=getattr(buyer_obj, "official_name", None),
            name_raw=getattr(buyer_obj, "name_raw", None),
        )
        if buyer_obj is not None
        else None
    )
    items_snap = [
        SimpleNamespace(
            item_order=getattr(it, "item_order", idx + 1),
            designation=getattr(it, "designation", None),
            technical_specs=getattr(it, "technical_specs", None),
            unit=getattr(it, "unit", None),
            quantity=getattr(it, "quantity", None),
            tva_rate=getattr(it, "tva_rate", None),
        )
        for idx, it in enumerate(getattr(tender, "line_items", None) or [])
    ]
    tender_snap = SimpleNamespace(
        portal_id=tender.portal_id,
        source_type=getattr(tender, "source_type", "bdc"),
        reference=getattr(tender, "reference", None),
        title=getattr(tender, "title", None),
        main_category=getattr(tender, "main_category", None),
        prestation_type=getattr(tender, "prestation_type", None),
        execution_location=getattr(tender, "execution_location", None),
        deadline_at=getattr(tender, "deadline_at", None),
        portal_url=getattr(tender, "portal_url", None),
        buyer=buyer_snap,
        line_items=items_snap,
    )
    ao_snap = (
        SimpleNamespace(
            estimation_mad=getattr(ao_detail, "estimation_mad", None),
            caution_provisoire_mad=getattr(ao_detail, "caution_provisoire_mad", None),
            visite_obligatoire=getattr(ao_detail, "visite_obligatoire", False),
            visite_date=getattr(ao_detail, "visite_date", None),
            lots=list(getattr(ao_detail, "lots", None) or []),
            procedure_type=getattr(ao_detail, "procedure_type", None),
            attribution_mode=getattr(ao_detail, "attribution_mode", None),
        )
        if ao_detail is not None
        else None
    )
    return tender_snap, ao_snap


async def _persist_preparation(
    portal_id: int,
    state: Dict[str, Any],
    session: AsyncSession,
    updated_by: str,
    tenant_id: Optional[object] = None,
) -> Dict[str, Any]:
    """Dual-writes preparation state to PostgreSQL + per-tenant JSON fallback ledger."""
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid

    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()

    # Ensure computed links & financials stay consistent
    for it in state.get("sourcing_items") or []:
        if not it.get("search_links"):
            it["search_links"] = build_supplier_search_links(it.get("designation", ""), it.get("specs", ""))
    normalize_financials(state.get("sourcing_items") or [], analysis_meta=state.get("analysis_meta"))

    for cv in state.get("profiles_needed") or []:
        if not cv.get("linkedin_query"):
            cv["linkedin_query"] = build_linkedin_search_url(
                cv.get("role", ""), cv.get("diploma", ""), "Maroc"
            )

    from src.core.tenant_context import use_tenant_context
    with use_tenant_context(tid):
        save_prep_fallback(portal_id, {**state, "updated_by": updated_by})

    try:
        res = await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == portal_id,
            )
        )
        rec = res.scalar_one_or_none()
        if rec is None:
            rec = TenderPreparation(
                tenant_id=tid,
                portal_id=portal_id,
                source_type=state.get("source_type") or "bdc",
                checklist=state.get("checklist") or [],
                sourcing_items=state.get("sourcing_items") or [],
                profiles_needed=state.get("profiles_needed") or [],
                equipment_needed=state.get("equipment_needed") or [],
                analysis_meta=state.get("analysis_meta") or {},
                notes=state.get("notes") or "",
                updated_by=updated_by,
            )
            session.add(rec)
        else:
            rec.source_type = state.get("source_type") or rec.source_type
            rec.checklist = state.get("checklist") or []
            rec.sourcing_items = state.get("sourcing_items") or []
            rec.profiles_needed = state.get("profiles_needed") or []
            rec.equipment_needed = state.get("equipment_needed") or []
            rec.analysis_meta = state.get("analysis_meta") or {}
            rec.notes = state.get("notes") or ""
            rec.updated_by = updated_by
        await session.commit()
    except Exception as exc:
        logger.warning(f"DB persistence warning for prep #{portal_id} (JSON fallback active): {exc}")
        try:
            await session.rollback()
        except Exception:
            pass

    return state


def _reconcile_pricing_override(state: Dict[str, Any]) -> None:
    """Heals sourcing_items if analysis_meta['pricing_override'] has unsynced buy/sell/margin/tva values."""
    ov = (state.get("analysis_meta") or {}).get("pricing_override")
    if not isinstance(ov, dict):
        return
    if not ov.get("line_costs_ht") and ov.get("target_margin_pct") is None and ov.get("tva_rate") is None:
        return

    raw_costs = {str(k): v for k, v in (ov.get("line_costs_ht") or {}).items()}
    s_items = state.get("sourcing_items") or []
    use_zero = len(s_items) == 1 and "0" in raw_costs
    ov_margin = ov.get("target_margin_pct")
    ov_tva = ov.get("tva_rate")

    for idx, si in enumerate(s_items):
        key = str(si.get("item_order") or (idx + 1))
        ov_buy = raw_costs.get(key) if key in raw_costs else (raw_costs.get("0") if use_zero else None)
        drift_buy = ov_buy is not None and float(ov_buy) > 0 and (
            abs(float(si.get("buy_price_ht") or 0) - float(ov_buy)) > 0.01 or float(si.get("sell_price_ht") or 0) <= 0
        )
        drift_margin = ov_margin is not None and abs(float(si.get("margin_pct") or 0) - float(ov_margin)) > 0.05
        drift_tva = ov_tva is not None and abs(float(si.get("tva_rate") or 0) - float(ov_tva)) > 0.05
        if drift_buy or drift_margin or drift_tva:
            state["sourcing_items"] = sync_pricing_override_to_sourcing(s_items, ov)
            return


def _infer_template_doc_type(doc_name: str) -> Optional[str]:
    low = (doc_name or "").lower()
    if any(k in low for k in ("déclaration sur l'honneur", "declaration sur l'honneur", "honneur")):
        return "declaration_pdf"
    if any(k in low for k in ("acte d'engagement", "acte d’engagement", "engagement")):
        return "acte_pdf"
    if any(k in low for k in ("bpde", "bpu", "bordereau", "détail estimatif", "detail estimatif", "devis")):
        return "devis_xlsx"
    if any(k in low for k in ("dossier technique", "méthodologie", "methodologie", "référence", "reference", "cv")):
        return "technique_pdf"
    return None


def _infer_checklist_category(doc_name: str, default_cat: str = "admin") -> str:
    low = (doc_name or "").lower()
    if any(k in low for k in ("bpde", "bpu", "bordereau", "acte d'engagement", "acte d’engagement", "devis", "caution", "financ")):
        return "financier"
    if any(k in low for k in ("technique", "cv", "référence", "reference", "méthodologie", "methodologie", "catalogue", "échantillon", "echantillon")):
        return "technique"
    return default_cat


async def _load_latest_v3_documentation(
    session: AsyncSession,
    tenant_id: object,
    portal_id: int,
) -> Optional[Dict[str, Any]]:
    from sqlalchemy import desc
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.ai_auto import AiAnalysisRun

    try:
        tid = parse_tenant_uuid(tenant_id)
        row = (
            await session.execute(
                select(AiAnalysisRun.result_json)
                .where(
                    AiAnalysisRun.tenant_id == tid,
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.result_json.is_not(None),
                )
                .order_by(desc(AiAnalysisRun.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(row, dict) and isinstance(row.get("documentation"), dict):
            return row["documentation"]
    except Exception as exc:
        logger.debug("Could not load v3 documentation for portal_id=%s: %s", portal_id, exc)
    return None


async def _load_latest_v3_milestones(
    session: AsyncSession,
    tenant_id: Optional[object],
    portal_id: int,
) -> List[Dict[str, Any]]:
    from sqlalchemy import desc
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.ai_auto import AiAnalysisRun

    try:
        tid = parse_tenant_uuid(tenant_id)
        row = (
            await session.execute(
                select(AiAnalysisRun.result_json)
                .where(
                    AiAnalysisRun.tenant_id == tid,
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.result_json.is_not(None),
                )
                .order_by(desc(AiAnalysisRun.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(row, dict) and isinstance(row.get("milestones"), list):
            return [m for m in row["milestones"] if isinstance(m, dict)]
    except Exception:
        pass
    return []


def _merge_v3_docs_into_checklist(
    checklist: List[Dict[str, Any]],
    documentation: Optional[Dict[str, Any]],
) -> int:
    """Merge AI v3 required, conditional/optional, and after-award documents into checklist."""
    import uuid as _uuid

    existing_by_key: Dict[str, Dict[str, Any]] = {}
    for item in checklist:
        if not isinstance(item, dict):
            continue
        k = " ".join(str(item.get("title") or "").lower().split())
        if k:
            existing_by_key[k] = item
        if not item.get("template_doc_type"):
            tpl = _infer_template_doc_type(str(item.get("title") or ""))
            if tpl:
                item["template_doc_type"] = tpl

    if not isinstance(documentation, dict):
        return 0

    added = 0
    buckets = (
        ("submission_documents", False, True, "admin", "Pièce obligatoire identifiée par l'analyse IA."),
        ("conditional_eligibility_documents", True, False, "optionnel", "Pièce optionnelle / conditionnelle (à confirmer après échange client ou lecture RC)."),
        ("after_award_documents", True, False, "apres_attribution", "Pièce demandée après attribution du marché."),
    )
    for bucket_key, is_optional, is_blocking, default_cat, default_desc in buckets:
        for d in (documentation.get(bucket_key) or []):
            if not isinstance(d, dict):
                continue
            name = str(d.get("document_name") or "").strip()
            if not name:
                continue
            norm = " ".join(name.lower().split())
            tpl = _infer_template_doc_type(name)
            if norm in existing_by_key:
                ex = existing_by_key[norm]
                if tpl and not ex.get("template_doc_type"):
                    ex["template_doc_type"] = tpl
                continue
            cat = default_cat if is_optional else _infer_checklist_category(name, default_cat=default_cat)
            ev = str(d.get("evidence_status") or "").upper()
            st = "done" if ev == "PROVIDED_AND_VALID" else ("na" if ev == "NOT_APPLICABLE" else "todo")
            notes = str(d.get("notes") or d.get("condition") or "").strip()
            new_item: Dict[str, Any] = {
                "id": f"chk_ai_{_uuid.uuid4().hex[:8]}",
                "category": cat,
                "title": name,
                "description": notes or default_desc,
                "blocking": is_blocking,
                "optional": is_optional,
                "source": "ai_v3",
                "template_doc_type": tpl,
                "status": st,
                "owner": str(d.get("responsible_party") or ""),
                "notes": "",
            }
            checklist.append(new_item)
            existing_by_key[norm] = new_item
            added += 1
    return added


async def _load_or_init_preparation(
    tender: Tender,
    ao_detail: Optional[AoDetail],
    session: AsyncSession,
    updated_by: str = "system",
    tenant_id: Optional[object] = None,
) -> Dict[str, Any]:
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid

    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    pid = tender.portal_id
    state: Optional[Dict[str, Any]] = None

    try:
        res = await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == pid,
            )
        )
        rec = res.scalar_one_or_none()
        if rec is not None:
            state = {
                "portal_id": pid,
                "source_type": rec.source_type,
                "checklist": list(rec.checklist or []),
                "sourcing_items": list(rec.sourcing_items or []),
                "profiles_needed": list(rec.profiles_needed or []),
                "equipment_needed": list(rec.equipment_needed or []),
                "analysis_meta": dict(rec.analysis_meta or {}),
                "notes": rec.notes or "",
            }
    except Exception as exc:
        logger.debug(f"DB read fallback for prep #{pid}: {exc}")
        try:
            await session.rollback()
        except Exception:
            pass

    if state is None:
        from src.core.tenant_context import use_tenant_context
        with use_tenant_context(tid):
            state = load_prep_fallback(pid)

    if state is None:
        src_type = (getattr(tender, "source_type", "bdc") or "bdc").lower()
        dce_blob = await _extract_cached_dce_text_async(pid, src_type)
        state = build_initial_preparation(tender, ao_detail, dce_blob)
        v3_docs = await _load_latest_v3_documentation(session, tid, pid)
        _merge_v3_docs_into_checklist(state.setdefault("checklist", []), v3_docs)
        await _persist_preparation(pid, state, session, updated_by, tenant_id=tid)
    else:
        # Auto-hydrate any new AI v3.0 analysis documents without manual sync click
        v3_docs = await _load_latest_v3_documentation(session, tid, pid)
        if v3_docs:
            added = _merge_v3_docs_into_checklist(state.setdefault("checklist", []), v3_docs)
            if added > 0:
                await _persist_preparation(pid, state, session, updated_by, tenant_id=tid)

    _reconcile_pricing_override(state)
    return state


def _serialize_tender_summary(tender: Tender, ao: Optional[AoDetail] = None) -> Dict[str, Any]:
    buyer_name = (
        getattr(tender.buyer, "official_name", None) or getattr(tender.buyer, "name_raw", None)
        if tender.buyer else "Organisme Public"
    )
    return {
        "portal_id": tender.portal_id,
        "source_type": (tender.source_type or "bdc").lower(),
        "reference": tender.reference,
        "title": tender.title,
        "buyer_name": buyer_name,
        "execution_location": tender.execution_location or "Maroc",
        "deadline_at": tender.deadline_at.isoformat() if tender.deadline_at else None,
        "portal_url": tender.portal_url,
        "has_cached_zip": _resolve_cached_zip(tender.portal_id).exists(),
        "estimation_mad": float(ao.estimation_mad) if ao and ao.estimation_mad else None,
        "caution_provisoire_mad": float(ao.caution_provisoire_mad) if ao and ao.caution_provisoire_mad else None,
        "visite_obligatoire": bool(ao.visite_obligatoire) if ao else False,
        "visite_date": ao.visite_date if ao else None,
        "lots_count": len(ao.lots or []) if ao and ao.lots else 1,
    }


@router.get("/{portal_id}/preparer")
async def get_tender_preparation(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Loads or auto-initializes the preparation workspace for an Avis (BDC) or AO."""
    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(current_user.tenant_id):
        tender, ao = await _load_tender_and_ao(portal_id, session)
        state = await _load_or_init_preparation(
            tender, ao, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
        )
        company = load_company_profile(tenant_id=current_user.tenant_id)
        readiness = compute_readiness(state, company)
        compliance_matrix = None
        try:
            from src.engine.compliance.tender_matcher import match_tender_against_hub
            dce_txt = await _extract_cached_dce_text_async(portal_id, (tender.source_type or "bdc").lower())
            compliance_matrix = await match_tender_against_hub(
                session,
                tenant_id=current_user.tenant_id,
                portal_id=portal_id,
                source_type=(tender.source_type or "bdc").lower(),
                title=tender.title or "",
                deadline_at=tender.deadline_at,
                dce_text=dce_txt,
                caution_required_mad=float(ao.caution_provisoire_mad) if (ao and getattr(ao, "caution_provisoire_mad", None)) else None,
                persist=False,
            )
        except Exception as exc:
            logger.debug(f"Documents Hub matrix unavailable for #{portal_id}: {exc}")

        from src.engine.compliance.timeline_builder import build_preparation_timeline
        v3_milestones = await _load_latest_v3_milestones(session, current_user.tenant_id, portal_id)
        timeline = build_preparation_timeline(
            portal_id=portal_id,
            source_type=(tender.source_type or "bdc").lower(),
            deadline_at=tender.deadline_at,
            caution_provisoire_mad=float(ao.caution_provisoire_mad) if (ao and getattr(ao, "caution_provisoire_mad", None)) else None,
            visite_obligatoire=bool(ao and getattr(ao, "visite_obligatoire", False)),
            visite_date=getattr(ao, "visite_date", None) if ao else None,
            v3_milestones=v3_milestones,
        )
        active_reminders: List[Dict[str, Any]] = []
        try:
            from src.core.tenant_context import parse_tenant_uuid
            from src.models.agent import DossierReminder
            tid = parse_tenant_uuid(current_user.tenant_id)
            rem_rows = (
                await session.execute(
                    select(DossierReminder)
                    .where(
                        DossierReminder.tenant_id == tid,
                        DossierReminder.portal_id == int(portal_id),
                        DossierReminder.status == "scheduled",
                    )
                    .order_by(DossierReminder.remind_at.asc())
                )
            ).scalars().all()
            active_reminders = [
                {
                    "id": str(r.id),
                    "text": r.text,
                    "remind_at": r.remind_at.isoformat() if r.remind_at else None,
                    "status": r.status,
                    "document_type_code": r.document_type_code,
                }
                for r in rem_rows
            ]
        except Exception as exc:
            logger.debug(f"Could not load dossier reminders for #{portal_id}: {exc}")

        return {
            "success": True,
            "tender": _serialize_tender_summary(tender, ao),
            "company_profile": company,
            "preparation": state,
            "readiness": readiness,
            "compliance_matrix": compliance_matrix,
            "timeline": timeline,
            "active_reminders": active_reminders,
            "ai_configured": bool(settings.gemini_api_key or settings.openai_api_key),
        }


@router.post("/{portal_id}/preparer/arm-reminders")
async def arm_preparation_reminders(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Idempotently schedule critical-path DossierReminder rows for this BDC/AO."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.engine.compliance.timeline_builder import arm_dossier_timeline_reminders, build_preparation_timeline

    tender, ao = await _load_tender_and_ao(portal_id, session)
    tid = parse_tenant_uuid(current_user.tenant_id)
    v3_milestones = await _load_latest_v3_milestones(session, tid, portal_id)
    timeline = build_preparation_timeline(
        portal_id=portal_id,
        source_type=(tender.source_type or "bdc").lower(),
        deadline_at=tender.deadline_at,
        caution_provisoire_mad=float(ao.caution_provisoire_mad) if (ao and getattr(ao, "caution_provisoire_mad", None)) else None,
        visite_obligatoire=bool(ao and getattr(ao, "visite_obligatoire", False)),
        visite_date=getattr(ao, "visite_date", None) if ao else None,
        v3_milestones=v3_milestones,
    )
    res = await arm_dossier_timeline_reminders(
        session,
        tenant_id=tid,
        portal_id=portal_id,
        user_id=getattr(current_user, "id", None),
        timeline=timeline,
        tender_status=getattr(tender, "status", None),
    )
    await session.commit()
    return {"success": True, "timeline": timeline, **res}


@router.put("/{portal_id}/preparer")
async def save_tender_preparation(
    portal_id: int,
    payload: PreparationSavePayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Persists updated checklist, sourcing BOM, CV alignment & material readiness."""
    tender, _ = await _load_tender_and_ao(portal_id, session)
    warnings: List[str] = []
    _SUSPICIOUS_COST_KEYS = ("unit_cost_ht", "cost_ht", "prix_achat_ht", "purchase_price_ht", "unit_buy_ht")
    for idx, si in enumerate(payload.sourcing_items or [], start=1):
        if not isinstance(si, dict):
            continue
        found_aliases = [k for k in _SUSPICIOUS_COST_KEYS if k in si and si.get(k) not in (None, "", 0, 0.0)]
        if found_aliases and float(si.get("buy_price_ht") or 0) <= 0:
            warnings.append(
                f"Ligne {si.get('item_order') or idx}: clé ignorée {found_aliases[0]!r} — utilisez 'buy_price_ht'."
            )
    if warnings:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "Clé de coût non reconnue dans sourcing_items (utilisez 'buy_price_ht').",
                "warnings": warnings,
            },
        )
    synced_meta = sync_sourcing_to_pricing_override(
        payload.sourcing_items,
        payload.analysis_meta,
        has_line_items=bool(getattr(tender, "line_items", None)),
    )
    state = {
        "portal_id": portal_id,
        "source_type": (tender.source_type or "bdc").lower(),
        "checklist": payload.checklist,
        "sourcing_items": payload.sourcing_items,
        "profiles_needed": payload.profiles_needed,
        "equipment_needed": payload.equipment_needed,
        "analysis_meta": synced_meta,
        "notes": payload.notes,
    }
    saved = await _persist_preparation(
        portal_id, state, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    company = load_company_profile(tenant_id=current_user.tenant_id)
    readiness = compute_readiness(saved, company)
    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=current_user.tenant_id,
            portal_id=portal_id,
            event_type="prep_updated",
            label=f"Préparation sauvegardée ({readiness['confidence_pct']}% prête)",
            user_id=getattr(current_user, "id", None),
            user_email=current_user.email,
            step_url=f"/dossier/{portal_id}/preparer",
            meta={"readiness_pct": readiness["confidence_pct"]},
            dedupe_seconds=60,
            commit=True,
        )
    except Exception:
        pass
    return {
        "success": True,
        "preparation": saved,
        "readiness": readiness,
        "message": f"Préparation sauvegardée ({readiness['confidence_pct']}% prête).",
    }


@router.post("/{portal_id}/preparer/analyze")
async def analyze_tender_preparation(
    portal_id: int,
    mode: str = Query("auto", pattern="^(auto|prompt)$"),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Runs in-app AI DCE/CPS extraction (if API key set) or returns structured JSON prompt."""
    tender, ao = await _load_tender_and_ao(portal_id, session)
    src_type = (tender.source_type or "bdc").lower()
    dce_blob = await _extract_cached_dce_text_async(portal_id, src_type)

    if mode == "prompt":
        prompt = build_preparation_extraction_prompt(tender, ao, dce_blob)
        return {"success": True, "mode": "prompt", "prompt": prompt, "has_dce_text": bool(dce_blob)}

    extracted, provider = await extract_preparation_with_ai(tender, ao, dce_blob)
    if extracted is None:
        prompt = build_preparation_extraction_prompt(tender, ao, dce_blob)
        return {
            "success": True,
            "mode": "prompt_fallback",
            "provider": provider,
            "prompt": prompt,
            "has_dce_text": bool(dce_blob),
            "message": "Aucune clé API IA configurée sur le serveur — copiez ce prompt vers ChatGPT/Claude/Gemini puis collez le JSON résultat.",
        }

    current_state = await _load_or_init_preparation(
        tender, ao, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    merged = merge_extracted_requirements(
        current_state,
        extracted,
        location=tender.execution_location or "Maroc",
        mode=provider,
    )
    saved = await _persist_preparation(
        portal_id, merged, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    company = load_company_profile(tenant_id=current_user.tenant_id)
    readiness = compute_readiness(saved, company)
    return {
        "success": True,
        "mode": "ai_applied",
        "provider": provider,
        "preparation": saved,
        "readiness": readiness,
        "message": f"Exigences, produits & CVs extraits automatiquement via {provider.upper()}.",
    }


@router.post("/{portal_id}/preparer/import-json")
async def import_preparation_json(
    portal_id: int,
    payload: PreparationImportJsonPayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Merges pasted structured JSON (from external AI) into the active preparation workspace."""
    tender, ao = await _load_tender_and_ao(portal_id, session)
    try:
        parsed = parse_json_payload(payload.raw_json)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"JSON invalide : {exc}")

    current_state = await _load_or_init_preparation(
        tender, ao, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    merged = merge_extracted_requirements(
        current_state,
        parsed,
        location=tender.execution_location or "Maroc",
        mode="imported_json",
    )
    saved = await _persist_preparation(
        portal_id, merged, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    company = load_company_profile(tenant_id=current_user.tenant_id)
    readiness = compute_readiness(saved, company)
    return {
        "success": True,
        "preparation": saved,
        "readiness": readiness,
        "message": "Checklist, produits et CVs importés avec succès.",
    }


@router.post("/{portal_id}/preparer/reset")
async def reset_tender_preparation(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Rebuilds deterministic Decree 2-22-431 baseline checklist & sourcing BOM."""
    tender, ao = await _load_tender_and_ao(portal_id, session)
    src_type = (tender.source_type or "bdc").lower()
    dce_blob = await _extract_cached_dce_text_async(portal_id, src_type)
    fresh = build_initial_preparation(tender, ao, dce_blob)
    v3_docs = await _load_latest_v3_documentation(session, current_user.tenant_id, portal_id)
    _merge_v3_docs_into_checklist(fresh.setdefault("checklist", []), v3_docs)
    saved = await _persist_preparation(
        portal_id, fresh, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    company = load_company_profile(tenant_id=current_user.tenant_id)
    readiness = compute_readiness(saved, company)
    return {"success": True, "preparation": saved, "readiness": readiness}


@router.post("/{portal_id}/preparer/sync-from-analysis")
async def sync_preparation_from_analysis(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Merge required, optional/conditional & after-award documents from latest AI v3 analysis without losing user progress."""
    tender, ao = await _load_tender_and_ao(portal_id, session)
    state = await _load_or_init_preparation(
        tender, ao, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    v3_docs = await _load_latest_v3_documentation(session, current_user.tenant_id, portal_id)
    if not v3_docs:
        company = load_company_profile(tenant_id=current_user.tenant_id)
        return {
            "success": True,
            "added": 0,
            "message": "Aucune analyse IA v3.0 trouvée pour cette consultation.",
            "preparation": state,
            "readiness": compute_readiness(state, company),
        }
    added = _merge_v3_docs_into_checklist(state.setdefault("checklist", []), v3_docs)
    saved = await _persist_preparation(
        portal_id, state, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    company = load_company_profile(tenant_id=current_user.tenant_id)
    readiness = compute_readiness(saved, company)
    return {
        "success": True,
        "added": added,
        "message": f"{added} document(s) synchronisé(s) depuis l'analyse IA." if added else "La checklist est déjà à jour avec l'analyse IA.",
        "preparation": saved,
        "readiness": readiness,
    }


@router.get("/{portal_id}/preparer/download/{doc_type}")
async def download_preparation_document(
    portal_id: int,
    doc_type: str,
    item_id: Optional[str] = Query(None),
    lot_num: Optional[int] = Query(None),
    final: bool = Query(False),
    format: Optional[str] = Query(None),
    margin_pct: Optional[float] = Query(None, ge=-50.0, le=150.0),
    margin_basis: Optional[str] = Query(None),
    sync_v3: bool = Query(True),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Response:
    """Generates and downloads ready-to-submit XLSX, DOCX, PDF, or ZIP Bid Pack documents."""
    tender, ao = await _load_tender_and_ao(portal_id, session)
    state = await _load_or_init_preparation(
        tender, ao, session, updated_by=current_user.email, tenant_id=current_user.tenant_id
    )
    company = load_company_profile(tenant_id=current_user.tenant_id)

    # Bridge analyzed v3 / BPDE prices into Devis export when sourcing_items lacks buy prices
    if sync_v3 and doc_type in ("devis_xlsx", "devis_docx", "devis_pdf", "acte_docx", "acte_pdf"):
        try:
            s_items = state.get("sourcing_items") or []
            has_any_buy = any(float(si.get("buy_price_ht") or 0.0) > 0 for si in s_items if isinstance(si, dict))
            if not has_any_buy:
                from src.api.routes.feed import _load_latest_v3_pricing_bridge
                from src.engine.bid_prep import sync_pricing_override_to_sourcing
                v3_b = await _load_latest_v3_pricing_bridge(
                    portal_id,
                    session,
                    tenant_id=current_user.tenant_id,
                    line_items=list(getattr(tender, "line_items", None) or []),
                    source_type=str(getattr(tender, "source_type", "bdc") or "bdc"),
                )
                if v3_b and v3_b.get("line_costs_ht"):
                    meta_copy = dict(state.get("analysis_meta") or {})
                    ov_bridge: Dict[str, Any] = {
                        "line_costs_ht": v3_b["line_costs_ht"],
                        "logistics_cost_mad": v3_b["logistics_cost_mad"],
                        "target_margin_pct": v3_b["target_margin_pct"],
                        "margin_basis": v3_b["margin_basis"],
                        "tva_rate": v3_b["tva_rate"],
                    }
                    meta_copy["pricing_override"] = ov_bridge
                    state["analysis_meta"] = meta_copy
                    state["sourcing_items"] = sync_pricing_override_to_sourcing(s_items, ov_bridge)
        except Exception as _bridge_exc:
            logger.debug(f"v3 pricing bridge skipped for export #{portal_id}: {_bridge_exc}")

    # Apply explicit scenario margin override (in-memory only) so download matches selected scenario card
    if margin_pct is not None and doc_type in ("devis_xlsx", "devis_docx", "devis_pdf", "acte_docx", "acte_pdf"):
        from src.engine.pricing_math import normalize_margin_basis
        from src.engine.bid_prep import normalize_financials
        eff_basis = normalize_margin_basis(margin_basis or "selling_price")
        meta_copy = dict(state.get("analysis_meta") or {})
        ov_copy = dict(meta_copy.get("pricing_override") or {})
        ov_copy["target_margin_pct"] = float(margin_pct)
        ov_copy["margin_basis"] = eff_basis
        ov_copy["apply_margin_to_bpde"] = True
        meta_copy["pricing_override"] = ov_copy
        state["analysis_meta"] = meta_copy
        s_items = [dict(si) for si in (state.get("sourcing_items") or []) if isinstance(si, dict)]
        for si in s_items:
            si["margin_pct"] = float(margin_pct)
            si["margin_basis"] = eff_basis
        normalize_financials(s_items, analysis_meta=meta_copy)
        state["sourcing_items"] = s_items

    docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    pdf_mime = "application/pdf"
    lot_prefix = f"Lot_{lot_num}_" if lot_num is not None else ""
    want_pdf = (format or "").lower() == "pdf" or doc_type.endswith("_pdf")
    base_type = doc_type.replace("_pdf", "_docx") if doc_type.endswith("_pdf") else doc_type

    content: Optional[bytes] = None
    media_type: Optional[str] = None
    fname: Optional[str] = None
    eff_doc_type = doc_type

    from src.engine.doc_generator import generate_internal_working_pack_zip

    async def _load_ev_items() -> List[Dict[str, Any]]:
        try:
            from src.engine.agent.price_research import list_price_evidence
            ev_payload = await list_price_evidence(
                session,
                tenant_id=uuid.UUID(str(getattr(current_user, "tenant_id"))),
                portal_id=portal_id,
            )
            return list(ev_payload.get("items") or [])
        except Exception:
            return []

    try:
        if want_pdf and base_type in ("devis_docx", "declaration_docx", "acte_docx", "technique_docx"):
            kind = base_type.replace("_docx", "")
            pdf_names = {
                "devis": f"{lot_prefix}Devis_Officiel_{portal_id}.pdf",
                "declaration": f"Declaration_Honneur_{portal_id}.pdf",
                "acte": f"{lot_prefix}Acte_Engagement_{portal_id}.pdf",
                "technique": f"Dossier_Technique_CVs_{portal_id}.pdf",
            }
            fname = pdf_names[kind]
            eff_doc_type = f"{kind}_pdf"
            content = generate_portal_pdf(kind, tender, state, company, final=final, lot_num=lot_num)
            validate_portal_file_size(content, fname)
            media_type = pdf_mime
        elif doc_type == "devis_xlsx":
            fname = f"{lot_prefix}Devis_Bordereau_{portal_id}.xlsx"
            content = generate_devis_xlsx(tender, state, company, final=final, lot_num=lot_num)
            validate_portal_file_size(content, fname)
            media_type = xlsx_mime
        elif doc_type == "internal_xlsx":
            fname = f"Calcul_Interne_{portal_id}.xlsx"
            ev_items = await _load_ev_items()
            content = generate_internal_pricing_xlsx(tender, state, company, final=final, price_evidence=ev_items)
            media_type = xlsx_mime
        elif doc_type == "devis_docx":
            fname = f"{lot_prefix}Devis_Officiel_{portal_id}.docx"
            content = generate_devis_docx(tender, state, company, final=final, lot_num=lot_num)
            validate_portal_file_size(content, fname)
            media_type = docx_mime
        elif doc_type == "declaration_docx":
            fname = f"Declaration_Honneur_{portal_id}.docx"
            content = generate_declaration_honneur_docx(tender, state, company, final=final)
            validate_portal_file_size(content, fname)
            media_type = docx_mime
        elif doc_type == "acte_docx":
            fname = f"{lot_prefix}Acte_Engagement_{portal_id}.docx"
            content = generate_acte_engagement_docx(tender, state, company, final=final, lot_num=lot_num)
            validate_portal_file_size(content, fname)
            media_type = docx_mime
        elif doc_type == "technique_docx":
            fname = f"Dossier_Technique_CVs_{portal_id}.docx"
            content = generate_dossier_technique_docx(tender, state, company, final=final)
            validate_portal_file_size(content, fname)
            media_type = docx_mime
        elif doc_type == "rfq_docx":
            fname = f"Demande_Prix_Fournisseur_{portal_id}.docx"
            content = generate_rfq_fournisseur_docx(tender, state, company, item_id=item_id, final=final)
            media_type = docx_mime
        elif doc_type == "pack_submission_zip":
            fname = f"Dossier_Soumission_Portail_{portal_id}.zip"
            content = generate_complete_bid_pack_zip(tender, state, company, final=final, include_internal=False)
            media_type = "application/zip"
        elif doc_type == "pack_internal_zip":
            fname = f"Dossier_Interne_Confidentiel_{portal_id}.zip"
            ev_items = await _load_ev_items()
            content = generate_internal_working_pack_zip(tender, state, company, final=final, price_evidence=ev_items)
            media_type = "application/zip"
        elif doc_type == "pack_zip":
            fname = f"Dossier_Complet_Soumission_{portal_id}.zip"
            ev_items = await _load_ev_items()
            content = generate_complete_bid_pack_zip(tender, state, company, final=final, include_internal=True, price_evidence=ev_items)
            media_type = "application/zip"
        # --- Phase 1: Existing acquisition_service.py DOCX templates wired directly ---
        elif doc_type in (
            "procuration_docx",
            "convention_groupement_docx",
            "caution_banque_docx",
            "reference_demande_docx",
            "oem_demande_docx",
            "agent_list_docx",
        ):
            from types import SimpleNamespace
            from src.engine.compliance.acquisition_service import (
                _build_agent_list_docx,
                _build_bank_caution_request_docx,
                _build_convention_groupement_docx,
                _build_oem_authorization_request_docx,
                _build_procuration_docx,
                _build_technical_reference_request_docx,
            )
            entity_stub = SimpleNamespace(
                legal_name=str(company.get("raison_social") or "[RAISON SOCIALE]"),
                legal_form=str(company.get("forme_juridique") or "SARL"),
                ice=str(company.get("ice") or ""),
                rc=str(company.get("rc") or ""),
                rc_ville=str(company.get("rc_ville") or ""),
                cnss=str(company.get("cnss") or ""),
                identifiant_fiscal=str(company.get("identifiant_fiscal") or ""),
                patente=str(company.get("patente") or ""),
                rib=str(company.get("rib") or ""),
                address=str(company.get("adresse") or ""),
                city=str(company.get("ville") or "Casablanca"),
                representant_name=f"{company.get('prenom') or ''} {company.get('nom') or ''}".strip() or "[À COMPLÉTER]",
                representant_qualite=str(company.get("representant_qualite") or "Gérant"),
                representant_cin=str(company.get("representant_cin") or ""),
                capital_mad=str(company.get("capital_mad") or ""),
                banque_nom=str(company.get("banque_nom") or ""),
                banque_agence=str(company.get("banque_agence") or ""),
                bidder_type=str(company.get("statut_concurrent") or "standard"),
            )
            portal_ref = f"#{portal_id} ({getattr(tender, 'reference', '') or ''})".strip()
            if doc_type == "procuration_docx":
                fname = f"Procuration_Pouvoirs_{portal_id}.docx"
                content = _build_procuration_docx(entity_stub)
            elif doc_type == "convention_groupement_docx":
                fname = f"Convention_Groupement_{portal_id}.docx"
                content = _build_convention_groupement_docx(entity_stub, (), portal_ref)
            elif doc_type == "caution_banque_docx":
                fname = f"Demande_Caution_Provisoire_{portal_id}.docx"
                content = _build_bank_caution_request_docx(entity_stub, portal_ref)
            elif doc_type == "reference_demande_docx":
                fname = f"Demande_Attestation_Reference_{portal_id}.docx"
                content = _build_technical_reference_request_docx(entity_stub, portal_ref)
            elif doc_type == "oem_demande_docx":
                fname = f"Demande_Attestation_Editeur_OEM_{portal_id}.docx"
                content = _build_oem_authorization_request_docx(entity_stub, portal_ref)
            else:
                fname = f"Liste_Nominative_Agents_{portal_id}.docx"
                content = _build_agent_list_docx(entity_stub, (), portal_ref)
            media_type = docx_mime
        # --- Phase 2: Standalone 1-file-per-piece templates (Arrêté 1692-23 Art. 12) ---
        elif doc_type in (
            "etat_pieces_docx",
            "tech_methodologie_docx",
            "tech_planning_xlsx",
            "tech_references_docx",
            "tech_cvs_docx",
            "tech_certifs_xlsx",
            "demande_eclaircissements_docx",
            "engagement_confidentialite_docx",
            "caution_definitive_docx",
            "assurance_execution_docx",
            "bon_livraison_xlsx",
            "facture_proforma_xlsx",
            "pv_reception_docx",
            "pack_enveloppes_zip",
        ):
            from src.engine.v3 import envelope_templates as et

            if doc_type == "etat_pieces_docx":
                fname, content, media_type = f"00_Etat_des_Pieces_{portal_id}.docx", et.generate_etat_pieces_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "tech_methodologie_docx":
                fname, content, media_type = f"02_Env2_Piece1_Methodologie_{portal_id}.docx", et.generate_tech_methodologie_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "tech_planning_xlsx":
                fname, content, media_type = f"02_Env2_Piece2_Planning_{portal_id}.xlsx", et.generate_tech_planning_xlsx(tender, state, company), xlsx_mime
            elif doc_type == "tech_references_docx":
                fname, content, media_type = f"02_Env2_Piece3_References_{portal_id}.docx", et.generate_tech_references_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "tech_cvs_docx":
                fname, content, media_type = f"02_Env2_Piece5_Liste_CVs_{portal_id}.docx", et.generate_tech_cvs_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "tech_certifs_xlsx":
                fname, content, media_type = f"02_Env2_Piece6_Certifications_{portal_id}.xlsx", et.generate_tech_certifs_xlsx(tender, state, company), xlsx_mime
            elif doc_type == "demande_eclaircissements_docx":
                fname, content, media_type = f"Demande_Eclaircissements_Art5_{portal_id}.docx", et.generate_demande_eclaircissements_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "engagement_confidentialite_docx":
                fname, content, media_type = f"Engagement_Confidentialite_{portal_id}.docx", et.generate_engagement_confidentialite_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "caution_definitive_docx":
                fname, content, media_type = f"Demande_Caution_Definitive_{portal_id}.docx", et.generate_caution_definitive_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "assurance_execution_docx":
                fname, content, media_type = f"Demande_Assurances_{portal_id}.docx", et.generate_assurance_execution_docx(tender, state, company, final=final), docx_mime
            elif doc_type == "bon_livraison_xlsx":
                fname, content, media_type = f"Bon_de_Livraison_{portal_id}.xlsx", et.generate_bon_livraison_xlsx(tender, state, company), xlsx_mime
            elif doc_type == "facture_proforma_xlsx":
                fname, content, media_type = f"Facture_Conforme_{portal_id}.xlsx", et.generate_facture_proforma_xlsx(tender, state, company), xlsx_mime
            elif doc_type == "pv_reception_docx":
                fname, content, media_type = f"PV_Reception_{portal_id}.docx", et.generate_pv_reception_docx(tender, state, company, final=final), docx_mime
            else:
                # Unified 1692-23 Pack: merge user's re-uploaded tender deliverables (priority over raw templates) + verified Vault PDFs
                vault_files_pack: List[Dict[str, Any]] = []
                uploaded_overrides_pack: Dict[str, Dict[str, Any]] = {}
                manifest_md_pack: Optional[str] = None
                try:
                    import re as _re_pack
                    import uuid as _uuid_pack
                    from src.api.routes.documents_hub import allowed_sensitivities_for_user
                    from src.engine.compliance.taxonomy import normalize_sensitivity
                    from src.engine.compliance.tender_matcher import match_tender_against_hub
                    from src.models.documents_hub import CompanyDocument, CompanyDocumentVersion
                    from src.services.vault_storage import VaultStorageService

                    _allowed_s = allowed_sensitivities_for_user(current_user)
                    _vstorage = VaultStorageService()

                    # 1. Load tender-specific re-uploaded/signed deliverables (highest priority in Pack Final)
                    _override_codes = {"declaration_honneur", "technical_offer", "acte_engagement", "bpde", "devis_bdc"}
                    _tdocs = (
                        await session.execute(
                            select(CompanyDocument)
                            .where(
                                CompanyDocument.tenant_id == current_user.tenant_id,
                                CompanyDocument.archived_at.is_(None),
                                CompanyDocument.is_tender_specific.is_(True),
                                CompanyDocument.source_portal_id == int(portal_id),
                                CompanyDocument.document_type_code.in_(_override_codes),
                            )
                            .order_by(CompanyDocument.updated_at.desc())
                        )
                    ).scalars().all()
                    _tver_ids = [d.current_version_id for d in _tdocs if d.current_version_id]
                    _tvmap = {
                        v.id: v
                        for v in (
                            await session.execute(
                                select(CompanyDocumentVersion).where(
                                    CompanyDocumentVersion.tenant_id == current_user.tenant_id,
                                    CompanyDocumentVersion.id.in_(_tver_ids),
                                )
                            )
                        ).scalars().all()
                    } if _tver_ids else {}
                    _override_lines: List[str] = []
                    for _td in _tdocs:
                        if _td.document_type_code in uploaded_overrides_pack:
                            continue
                        if normalize_sensitivity(_td.sensitivity_level) not in _allowed_s:
                            continue
                        _tv = _tvmap.get(_td.current_version_id) if _td.current_version_id else None
                        if not _tv:
                            continue
                        try:
                            _tblob = _vstorage.read_bytes(current_user.tenant_id, _tv.storage_rel_path)
                        except FileNotFoundError:
                            continue
                        _tsafe = _re_pack.sub(r"[^A-Za-z0-9._-]+", "_", _tv.file_name or f"{_td.document_type_code}.pdf").strip("_")[:90]
                        uploaded_overrides_pack[_td.document_type_code] = {
                            "filename": _tsafe,
                            "content": _tblob,
                            "version": _tv.version_number,
                        }
                        _override_lines.append(
                            f"- `{_td.document_type_code}` — **VERSION MODIFIÉE/SIGNÉE v{_tv.version_number}** (`{_tsafe}`, remplace le modèle vierge)"
                        )

                    # 2. Match verified permanent Vault PDFs
                    _mx = await match_tender_against_hub(
                        session,
                        tenant_id=current_user.tenant_id,
                        portal_id=portal_id,
                        source_type=getattr(tender, "source_type", None) or "ao",
                        title=getattr(tender, "title", None) or "",
                        deadline_at=getattr(tender, "deadline_at", None),
                        persist=False,
                    )
                    _matched_ids = {
                        _uuid_pack.UUID(r["matched_document_id"])
                        for r in (_mx.get("rows") or [])
                        if r.get("matched_document_id") and r.get("compliance_status") == "compliant"
                    }
                    _manifest_lines = [
                        f"# Manifeste Coffre Entreprise — Consultation #{portal_id}",
                        f"- **Conformes :** {_mx.get('summary', {}).get('compliant', 0)} | **Absents :** {_mx.get('summary', {}).get('missing_from_hub', 0)} | **À risque :** {_mx.get('summary', {}).get('expired_or_at_risk', 0)}",
                        "",
                    ]
                    if _override_lines:
                        _manifest_lines.append("## Livrables modifiés / signés inclus en priorité")
                        _manifest_lines.extend(_override_lines)
                        _manifest_lines.append("")
                    _manifest_lines.append("## Pièces vérifiées du Coffre incluses dans ce pack")
                    _restricted_lines: List[str] = []
                    if _matched_ids:
                        _vdocs = (
                            await session.execute(
                                select(CompanyDocument).where(
                                    CompanyDocument.tenant_id == current_user.tenant_id,
                                    CompanyDocument.id.in_(_matched_ids),
                                )
                            )
                        ).scalars().all()
                        _ver_ids = [d.current_version_id for d in _vdocs if d.current_version_id]
                        _vmap = {
                            v.id: v
                            for v in (
                                await session.execute(
                                    select(CompanyDocumentVersion).where(
                                        CompanyDocumentVersion.tenant_id == current_user.tenant_id,
                                        CompanyDocumentVersion.id.in_(_ver_ids),
                                    )
                                )
                            ).scalars().all()
                        } if _ver_ids else {}
                        for _d in _vdocs:
                            if _d.document_type_code in uploaded_overrides_pack:
                                continue
                            _ns = normalize_sensitivity(_d.sensitivity_level)
                            if _ns not in _allowed_s:
                                _restricted_lines.append(
                                    f"- `{_d.document_type_code}` — **RESTRICTED_OWNER_ACTION_REQUIRED** (niveau `{_ns}`)"
                                )
                                continue
                            _v = _vmap.get(_d.current_version_id) if _d.current_version_id else None
                            if not _v:
                                continue
                            try:
                                _blob = _vstorage.read_bytes(current_user.tenant_id, _v.storage_rel_path)
                            except FileNotFoundError:
                                continue
                            _safe_fn = _re_pack.sub(r"[^A-Za-z0-9._-]+", "_", f"{_d.document_type_code}_{_v.file_name}").strip("_")[:90]
                            if _d.document_type_code in ("cv_diploma", "technical_reference", "iso_certificate", "passi_auditor", "oem_authorization", "reseller_certificate"):
                                _slot = "env2"
                            elif _d.document_type_code in ("attestation_fiscale", "attestation_cnss", "rc_modele_9", "assurance_rc_pro", "assurance_accidents_travail", "rib"):
                                _slot = "post_award"
                            else:
                                _slot = "env1"
                            vault_files_pack.append({"name": _safe_fn, "content": _blob, "folder_slot": _slot})
                            _manifest_lines.append(f"- `{_d.document_type_code}` — {_d.title} (v{_v.version_number}) → `{_slot}`")
                    if not vault_files_pack:
                        _manifest_lines.append("- *(Aucune pièce vérifiée correspondante dans le Coffre pour votre profil)*")
                    if _restricted_lines:
                        _manifest_lines.extend(["", "## Pièces confidentielles non extraites (action propriétaire requise)"])
                        _manifest_lines.extend(_restricted_lines)
                    manifest_md_pack = "\n".join(_manifest_lines)
                except Exception as _vp_exc:
                    logger.debug("Unified pack Vault merge skipped for #%s: %s", portal_id, _vp_exc)

                fname, content = et.generate_envelope_pack_zip(
                    tender,
                    state,
                    company,
                    final=final,
                    vault_files=vault_files_pack,
                    uploaded_overrides=uploaded_overrides_pack,
                    compliance_manifest_md=manifest_md_pack,
                )
                media_type = "application/zip"
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    if content is None or media_type is None or fname is None:
        raise HTTPException(status_code=400, detail=f"Type de document inconnu : {doc_type}")

    from src.core.entitlements import check_and_increment_usage

    await check_and_increment_usage(session, current_user.tenant_id, "bid_packs_count")

    record_generation_snapshot(
        state,
        eff_doc_type,
        tender,
        company,
        content,
        final=final,
        lot_num=lot_num,
    )
    await _persist_preparation(portal_id, state, session, updated_by=current_user.email, tenant_id=current_user.tenant_id)
    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=current_user.tenant_id,
            portal_id=portal_id,
            event_type="doc_downloaded",
            label=f"Document généré ({fname[:60]})",
            user_id=getattr(current_user, "id", None),
            user_email=current_user.email,
            step_url=f"/dossier/{portal_id}/preparer",
            meta={"doc_type": doc_type, "filename": fname},
            dedupe_seconds=30,
            commit=True,
        )
    except Exception:
        pass
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


_WIZARD_DOC_LABELS: Dict[str, str] = {
    "devis": "Devis / Bordereau des Prix (BPDE)",
    "bpde": "Devis / Bordereau des Prix (BPDE)",
    "devis_bdc": "Devis BDC",
    "acte_engagement": "Acte d'engagement",
    "acte": "Acte d'engagement",
    "declaration_honneur": "Déclaration sur l'honneur",
    "declaration": "Déclaration sur l'honneur",
    "cautionnement_provisoire": "Demande de cautionnement provisoire (banque)",
    "caution_banque": "Demande de cautionnement provisoire (banque)",
    "technical_offer": "Mémoire technique (Pièce 1)",
    "technique": "Mémoire technique (Pièce 1)",
}


def _normalize_wizard_kind(doc_type: str) -> str:
    d = str(doc_type or "").strip().lower()
    if d in ("bpde", "devis_bdc", "devis", "devis_pdf", "devis_xlsx", "devis_docx"):
        return "devis"
    if d in ("acte_engagement", "acte", "acte_pdf", "acte_docx"):
        return "acte"
    if d in ("declaration_honneur", "declaration", "declaration_pdf", "declaration_docx"):
        return "declaration"
    if d in ("cautionnement_provisoire", "caution_banque", "caution_banque_docx"):
        return "caution_banque"
    if d in ("technical_offer", "technique", "tech_methodologie_docx", "technique_docx", "technique_pdf"):
        return "technique"
    return "devis"


@router.get("/{portal_id}/preparer/wizard/{doc_type}")
async def get_document_wizard_context(
    portal_id: int,
    doc_type: str,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Return pre-filled fields, missing required info, and (for Devis/Acte) live 3 pricing scenarios."""
    from src.api.routes.feed import _load_latest_v3_pricing_bridge
    from src.models.ai_auto import AiAnalysisRun

    kind = _normalize_wizard_kind(doc_type)
    tender, ao = await _load_tender_and_ao(portal_id, session)
    company = load_company_profile(tenant_id=current_user.tenant_id)
    comp_d = company.model_dump() if hasattr(company, "model_dump") else dict(company or {})

    # Check common company fields needed for Moroccan submission forms
    field_defs = [
        {"key": "legal_name", "label": "Raison sociale", "value": comp_d.get("legal_name") or comp_d.get("company_name") or "", "required": True},
        {"key": "ice", "label": "ICE", "value": comp_d.get("ice") or "", "required": True},
        {"key": "rc", "label": "N° Registre de Commerce (RC)", "value": comp_d.get("rc") or "", "required": kind in ("declaration", "acte", "caution_banque")},
        {"key": "signatory_name", "label": "Signataire (nom & prénom)", "value": comp_d.get("signatory_name") or comp_d.get("representant_name") or "", "required": True},
        {"key": "signatory_role", "label": "Qualité du signataire", "value": comp_d.get("signatory_role") or comp_d.get("representant_qualite") or "Gérant", "required": True},
        {"key": "delivery_delay", "label": "Délai d'exécution / livraison", "value": "", "required": kind in ("devis", "acte")},
        {"key": "offer_validity_days", "label": "Validité de l'offre (jours)", "value": "60" if (tender.source_type or "bdc").lower() == "ao" else "30", "required": kind in ("devis", "acte")},
    ]
    if kind == "caution_banque":
        field_defs.append({
            "key": "caution_amount_mad",
            "label": "Montant du cautionnement (DH)",
            "value": str(int(round(float(ao.caution_provisoire_mad)))) if (ao and getattr(ao, "caution_provisoire_mad", None)) else "",
            "required": True,
        })
        field_defs.append({"key": "bank_name", "label": "Banque destinataire", "value": comp_d.get("banque_nom") or "", "required": True})

    missing_fields = [f["label"] for f in field_defs if f["required"] and not str(f["value"] or "").strip()]

    scenarios: List[Dict[str, Any]] = []
    unquoted_lines_count = 0
    grounded_spend_pct: Optional[float] = None
    default_margin = 25.0
    if kind in ("devis", "acte"):
        v3_b = await _load_latest_v3_pricing_bridge(
            portal_id,
            session,
            tenant_id=current_user.tenant_id,
            line_items=list(getattr(tender, "line_items", None) or []),
            source_type=str(getattr(tender, "source_type", "bdc") or "bdc"),
        )
        if v3_b:
            scenarios = list(v3_b.get("pricing_scenarios") or [])
            if v3_b.get("target_margin_pct") is not None:
                default_margin = float(v3_b["target_margin_pct"])
        run_row = (
            await session.execute(
                select(AiAnalysisRun)
                .where(
                    AiAnalysisRun.tenant_id == current_user.tenant_id,
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.schema_version == "3.0",
                )
                .order_by(AiAnalysisRun.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if run_row and isinstance(run_row.result_json, dict):
            pl = run_row.result_json.get("pricing_limits") or {}
            rollup = pl.get("bpde_cost_rollup") or {}
            grounded_spend_pct = rollup.get("grounded_spend_pct")
            for bl in (pl.get("bpde_lines") or []):
                if isinstance(bl, dict) and str(bl.get("pu_source") or "ai_estimate") == "ai_estimate":
                    unquoted_lines_count += 1
            if not scenarios:
                ca_sc = ((run_row.result_json.get("commercial_analysis") or {}).get("pricing_scenarios")) or []
                for idx_s, sc in enumerate(ca_sc):
                    if isinstance(sc, dict):
                        scenarios.append({
                            "key": ["aggressive", "balanced", "comfort"][idx_s] if idx_s < 3 else f"s{idx_s}",
                            "name": sc.get("name") or f"Scénario {idx_s + 1}",
                            "margin_pct": float(sc.get("margin_pct") or 25.0),
                            "margin_basis": str(sc.get("margin_basis") or "selling_price"),
                            "selling_price_ht": sc.get("selling_price_ht"),
                            "selling_price_ttc": sc.get("selling_price_ttc"),
                            "recommended": idx_s == 1,
                        })

    format_options = (
        [{"id": "pdf", "label": "PDF (soumission)"}, {"id": "xlsx", "label": "Excel (.xlsx formules)"}, {"id": "docx", "label": "Word (.docx)"}]
        if kind == "devis"
        else (
            [{"id": "docx", "label": "Word (.docx)"}]
            if kind == "caution_banque"
            else [{"id": "pdf", "label": "PDF (soumission)"}, {"id": "docx", "label": "Word (.docx)"}]
        )
    )
    return {
        "portal_id": int(portal_id),
        "kind": kind,
        "label": _WIZARD_DOC_LABELS.get(kind, doc_type),
        "source_type": str(getattr(tender, "source_type", "ao") or "ao"),
        "fields": field_defs,
        "missing_fields": missing_fields,
        "scenarios": scenarios,
        "default_margin_pct": default_margin,
        "unquoted_lines_count": unquoted_lines_count,
        "grounded_spend_pct": grounded_spend_pct,
        "formats": format_options,
        "supports_scenario": kind in ("devis", "acte"),
        "supports_sync_acte": kind == "devis" and str(getattr(tender, "source_type", "ao") or "ao").lower() == "ao",
    }


class WizardGenerateToHubPayload(BaseModel):
    doc_type: str
    format: str = "pdf"
    margin_pct: Optional[float] = Field(default=None, ge=-50.0, le=150.0)
    margin_basis: str = "selling_price"
    scenario_name: Optional[str] = None
    total_ttc_ref: Optional[float] = None
    fields: Dict[str, Any] = Field(default_factory=dict)
    sync_acte: bool = True


@router.post("/{portal_id}/preparer/generate-to-hub")
async def generate_document_to_prep_folder(
    portal_id: int,
    payload: WizardGenerateToHubPayload,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Generate a draft from the Wizard, save it into the AO/BDC dedicated Hub folder, and optionally sync Acte."""
    from src.engine.compliance.prep_folder_service import (
        get_tender_prep_folder_summary,
        save_generated_bytes_to_prep_folder,
    )

    kind = _normalize_wizard_kind(payload.doc_type)
    fmt = str(payload.format or "pdf").strip().lower()
    if fmt not in ("pdf", "xlsx", "docx"):
        fmt = "pdf"
    if kind == "caution_banque":
        fmt = "docx"
    elif kind != "devis" and fmt == "xlsx":
        fmt = "pdf"

    target_download_type = f"{kind}_{fmt}"
    if kind == "technique" and fmt == "docx":
        target_download_type = "tech_methodologie_docx"

    canonical_code_map = {
        "devis": "bpde",
        "acte": "acte_engagement",
        "declaration": "declaration_honneur",
        "caution_banque": "cautionnement_provisoire",
        "technique": "technical_offer",
    }
    canon_code = canonical_code_map.get(kind, "tender_doc")

    tender, ao = await _load_tender_and_ao(portal_id, session)
    resp = await download_preparation_document(
        portal_id=portal_id,
        doc_type=target_download_type,
        item_id=None,
        lot_num=None,
        final=False,
        format=None,
        margin_pct=payload.margin_pct,
        margin_basis=payload.margin_basis,
        sync_v3=True,
        session=session,
        current_user=current_user,
    )
    body_bytes = bytes(resp.body)
    disp = resp.headers.get("Content-Disposition") or ""
    m_fn = re.search(r'filename="([^"]+)"', disp)
    fname = m_fn.group(1) if m_fn else f"{canon_code}_{portal_id}.{fmt}"
    media = resp.media_type or "application/octet-stream"

    saved_main = await save_generated_bytes_to_prep_folder(
        session,
        tenant_id=current_user.tenant_id,
        portal_id=int(portal_id),
        actor_email=current_user.email,
        doc_type_code=canon_code,
        title=_WIZARD_DOC_LABELS.get(kind, canon_code),
        file_name=fname,
        content_bytes=body_bytes,
        mime_type=media,
        source_type=str(getattr(tender, "source_type", "ao") or "ao"),
        tender_reference=getattr(tender, "reference", None),
        tender_title=getattr(tender, "title", None),
        metadata_extra={
            "scenario_name": payload.scenario_name,
            "margin_pct": payload.margin_pct,
            "margin_basis": payload.margin_basis,
            "total_ttc": payload.total_ttc_ref,
            "wizard_fields": {k: str(v)[:200] for k, v in (payload.fields or {}).items() if v},
        },
    )

    synced_acte = None
    if payload.sync_acte and kind == "devis" and str(getattr(tender, "source_type", "ao") or "ao").lower() == "ao":
        try:
            acte_resp = await download_preparation_document(
                portal_id=portal_id,
                doc_type="acte_pdf",
                item_id=None,
                lot_num=None,
                final=False,
                format=None,
                margin_pct=payload.margin_pct,
                margin_basis=payload.margin_basis,
                sync_v3=True,
                session=session,
                current_user=current_user,
            )
            a_disp = acte_resp.headers.get("Content-Disposition") or ""
            ma_fn = re.search(r'filename="([^"]+)"', a_disp)
            a_fname = ma_fn.group(1) if ma_fn else f"acte_engagement_{portal_id}.pdf"
            synced_acte = await save_generated_bytes_to_prep_folder(
                session,
                tenant_id=current_user.tenant_id,
                portal_id=int(portal_id),
                actor_email=current_user.email,
                doc_type_code="acte_engagement",
                title="Acte d'engagement (synchronisé avec Devis)",
                file_name=a_fname,
                content_bytes=bytes(acte_resp.body),
                mime_type=acte_resp.media_type or "application/pdf",
                source_type="ao",
                tender_reference=getattr(tender, "reference", None),
                tender_title=getattr(tender, "title", None),
                metadata_extra={
                    "scenario_name": payload.scenario_name,
                    "margin_pct": payload.margin_pct,
                    "margin_basis": payload.margin_basis,
                    "total_ttc": payload.total_ttc_ref,
                    "synced_from_devis": True,
                },
            )
        except Exception as _act_exc:
            logger.debug("Acte sync skipped for #%s: %s", portal_id, _act_exc)

    folder_summary = await get_tender_prep_folder_summary(
        session,
        tenant_id=current_user.tenant_id,
        portal_id=int(portal_id),
        source_type=str(getattr(tender, "source_type", "ao") or "ao"),
        reference=getattr(tender, "reference", None),
        title=getattr(tender, "title", None),
    )
    await session.commit()
    return {
        "success": True,
        "document": saved_main,
        "synced_acte": synced_acte,
        "folder": folder_summary,
    }
