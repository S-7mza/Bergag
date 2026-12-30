"""API routes for hybrid automatic Gemini offer analysis, daily quota, and admin config."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.api.routes.ao_brief import (
    ATTACHMENTS_CACHE_DIR,
    _build_brief_proposals_safe,
    _ensure_bdc_zip_cached,
    extract_archive_once_async,
    extract_dce_texts_for_prompt,
    save_ao_brief,
    slice_extracted_result_for_prompt,
)
from src.config.settings import settings
from src.core.tenant_context import use_tenant_context
from src.database.session import get_db_session
from src.engine.ai_quota import (
    acquire_tenant_run_lock,
    casablanca_day_bounds,
    get_daily_platform_spend_usd,
    get_quota_status,
    release_tenant_run_lock,
    resolve_tenant_ai_auto_policy,
    sync_redis_quota_counter,
)
from src.engine.ai_runner import (
    _compute_days_left,
    build_api_analysis_payload,
    compute_content_hash,
    compute_deterministic_economics,
    format_structured_result_to_brief,
    load_ai_runtime_config,
    mask_api_key,
    run_gemini_analysis,
    save_ai_runtime_config,
    select_model,
    test_gemini_connection,
)
from src.engine.award_similarity import AwardSimilarityEngine
from src.engine.cps_extractor import CPSDeterministicExtractor
from src.engine.v3.pipeline import (
    build_v3_from_stage_outputs,
    run_v3_analysis_pipeline,
    run_v3_post_mortem_pipeline,
)
from src.engine.v3.post_mortem import (
    build_post_mortem_context_from_db,
    compute_ao_prebid_corridor,
    compute_post_mortem_content_hash,
    compute_post_mortem_economics,
    is_closed_pending_award,
    is_post_mortem_eligible,
)
from src.engine.v3.prompts import build_manual_v3_context_block, build_manual_v3_prompt
from src.models.ai_auto import AiAnalysisRun, OfferEvidenceDocument
from src.models.tenant import DEFAULT_TENANT_ID, Tenant
from src.models.tender import AoDetail, Buyer, Tender, TenderOutcome
from src.profiles.loader import load_profile

logger = logging.getLogger(__name__)
router = APIRouter(tags=["AI Auto Analysis"])


class AiAutoRunRequest(BaseModel):
    profile_name: Optional[str] = None
    target_margin_pct: float = Field(default=25.0, ge=0.0, le=100.0)
    force: bool = False
    allow_without_dce: bool = False
    engine_version: Optional[str] = None
    mode: Optional[str] = None  # None (auto-detect) | "post_mortem" | "pre_bid"
    async_mode: bool = True  # Phase 2 default: return 202 {run_id, status} backed by ARQ + DB heartbeat


class AiRuntimeConfigUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    default_model: Optional[str] = None
    ao_model: Optional[str] = None
    fallback_model: Optional[str] = None
    ao_routing_threshold_mad: Optional[float] = Field(default=None, ge=0.0)
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    thinking_budget: Optional[int] = Field(default=None, ge=0, le=8192)
    max_output_tokens: Optional[int] = Field(default=None, ge=500, le=8192)
    bdc_input_chars: Optional[int] = Field(default=None, ge=2000, le=80000)
    ao_input_chars: Optional[int] = Field(default=None, ge=4000, le=120000)
    daily_limit_default: Optional[int] = Field(default=None, ge=0, le=100)
    timeout_s: Optional[int] = Field(default=None, ge=10, le=120)
    max_concurrency: Optional[int] = Field(default=None, ge=1, le=16)
    daily_spend_cap_usd: Optional[float] = Field(default=None, ge=0.0, le=1000.0)
    price_in_per_1m: Optional[Dict[str, float]] = None
    price_out_per_1m: Optional[Dict[str, float]] = None
    # v3.0 engine controls
    engine_version: Optional[str] = None
    v3_enabled_tenants: Optional[List[str]] = None
    v3_stage1_model: Optional[str] = None
    v3_stage2_model: Optional[str] = None
    v3_max_output_tokens_stage1: Optional[int] = Field(default=None, ge=500, le=8192)
    v3_max_output_tokens_stage2: Optional[int] = Field(default=None, ge=500, le=8192)
    legal_verification_date: Optional[str] = None
    ev_multiple: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    # Mostachar AO/BDC Expert Agent controls
    agent_enabled: Optional[bool] = None
    agent_enabled_tenants: Optional[List[str]] = None
    # Google-grounded web price research controls
    price_research_enabled: Optional[bool] = None
    price_research_model: Optional[str] = None
    # Gemini Live Audio voice beta controls
    live_voice_enabled: Optional[bool] = None
    live_voice_admin_enabled: Optional[bool] = None
    live_voice_enabled_tenants: Optional[List[str]] = None
    agent_live_model: Optional[str] = None


class EvidenceDocumentPatchRequest(BaseModel):
    document_name: Optional[str] = None
    category: Optional[str] = None
    requirement_status: Optional[str] = None
    evidence_status: str
    issuer: Optional[str] = None
    ref_number: Optional[str] = None
    issued_at: Optional[str] = None
    expires_at: Optional[str] = None
    file_path: Optional[str] = None
    notes: Optional[str] = None


def _sanitize_evidence_file_path(raw: Optional[str]) -> Optional[str]:
    """Validate optional evidence file reference (reject absolute paths, traversal, URLs, null bytes)."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    if "\x00" in val or "://" in val or "\\" in val:
        raise HTTPException(status_code=400, detail="Chemin de fichier invalide.")
    if val.startswith("/") or (len(val) >= 2 and val[1] == ":"):
        raise HTTPException(status_code=400, detail="Chemin absolu non autorisé.")
    parts = val.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise HTTPException(status_code=400, detail="Traversée de répertoire non autorisée.")
    if len(val) > 256:
        raise HTTPException(status_code=400, detail="Chemin de fichier trop long.")
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9._\-/ ]+", val):
        raise HTTPException(status_code=400, detail="Caractères non autorisés dans le chemin de fichier.")
    return val


def _resolve_engine_version(
    requested: Optional[str],
    tenant_id: uuid.UUID,
    cfg: Dict[str, Any],
) -> str:
    if requested and requested.strip().lower() in ("v2", "v3"):
        return requested.strip().lower()
    enabled_tenants = [str(x) for x in (cfg.get("v3_enabled_tenants") or [])]
    if str(tenant_id) in enabled_tenants:
        return "v3"
    if str(cfg.get("engine_version") or "v2").strip().lower() == "v3":
        return "v3"
    return "v2"


async def _load_vault_docs_summary(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    portal_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Load tenant's active Vault documents (permanent + scoped to this tender) for 3-tier matching."""
    try:
        from sqlalchemy import or_
        from src.models.documents_hub import CompanyDocument

        filters = [
            CompanyDocument.tenant_id == tenant_id,
            CompanyDocument.archived_at.is_(None),
        ]
        if portal_id is not None:
            filters.append(
                or_(
                    CompanyDocument.is_tender_specific.is_(False),
                    CompanyDocument.source_portal_id == int(portal_id),
                )
            )
        else:
            filters.append(CompanyDocument.is_tender_specific.is_(False))

        rows = (
            await session.execute(
                select(
                    CompanyDocument.id,
                    CompanyDocument.document_type_code,
                    CompanyDocument.title,
                    CompanyDocument.expiry_date,
                    CompanyDocument.verification_status,
                    CompanyDocument.sensitivity_level,
                ).where(*filters)
            )
        ).all()
        return [
            {
                "id": str(r[0]),
                "document_type_code": r[1],
                "title": r[2],
                "expiry_date": r[3],
                "verification_status": r[4],
                "sensitivity_level": r[5],
            }
            for r in rows
        ]
    except Exception as exc:
        logger.debug("Vault summary lookup skipped: %s", exc)
        return []


async def _load_evidence_overrides(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    portal_id: int,
) -> Dict[str, Dict[str, Any]]:
    stmt = select(OfferEvidenceDocument).where(
        OfferEvidenceDocument.tenant_id == tenant_id,
        OfferEvidenceDocument.portal_id == portal_id,
    )
    rows = list((await session.execute(stmt)).scalars().all())
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        out[r.document_id] = {
            "evidence_status": r.evidence_status,
            "requirement_status": r.requirement_status,
            "issuer": r.issuer,
            "ref_number": r.ref_number,
            "issued_at": r.issued_at,
            "expires_at": r.expires_at,
            "file_path": r.file_path,
            "verified_by_email": r.verified_by_email,
            "notes": r.notes,
        }
    return out


def _verdict_for_brief(raw_verdict: Optional[str]) -> str:
    v = str(raw_verdict or "STUDY").upper().replace("_", "-")
    if v.startswith("GO-WITH-CONDITIONS"):
        return "STUDY"
    if v in ("GO", "STUDY", "NO-GO"):
        return v
    return "STUDY"


class TenantAiPolicyRequest(BaseModel):
    enabled: Optional[bool] = None
    daily_limit: Optional[int] = Field(default=None, ge=0, le=100)


def _is_platform_admin(user: User) -> bool:
    return bool(getattr(user, "is_platform_admin", False) or (user.role == "admin" and "*" in (user.allowed_profiles or [])))


def _require_platform_admin(user: User = Depends(get_current_user)) -> User:
    if not _is_platform_admin(user):
        raise HTTPException(status_code=403, detail="Accès réservé au Super Admin plateforme.")
    return user


def _resolve_tenant_uuid(user: User) -> uuid.UUID:
    raw = getattr(user, "tenant_id", None)
    if isinstance(raw, uuid.UUID):
        return raw
    if raw:
        try:
            return uuid.UUID(str(raw))
        except Exception:
            pass
    return DEFAULT_TENANT_ID


async def _load_tenant_row(session: AsyncSession, tenant_id: uuid.UUID) -> Optional[Tenant]:
    res = await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    return res.scalar_one_or_none()


async def _find_cached_run(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    portal_id: int,
    content_hash: Optional[str] = None,
) -> Optional[AiAnalysisRun]:
    stmt = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == tenant_id,
            AiAnalysisRun.portal_id == portal_id,
            AiAnalysisRun.status == "ok",
            AiAnalysisRun.result_summary.is_not(None),
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(1)
    )
    if content_hash:
        stmt = stmt.where(AiAnalysisRun.content_hash == content_hash)
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


@router.get("/api/tenders/{portal_id}/ai-auto/status")
@router.get("/api/ao/{portal_id}/ai-auto/status")
async def get_ai_auto_status(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return availability and remaining daily quota for automatic Gemini analysis."""
    tenant_id = _resolve_tenant_uuid(user)
    cfg = await load_ai_runtime_config(session)
    tenant = await _load_tenant_row(session, tenant_id)
    is_super = _is_platform_admin(user)
    policy = resolve_tenant_ai_auto_policy(
        getattr(tenant, "settings", None) if tenant else None,
        global_enabled=bool(cfg.get("enabled", False)),
        global_daily_limit=int(cfg.get("daily_limit_default", 2)),
        is_platform_admin=is_super,
    )
    quota = await get_quota_status(session, tenant_id, policy["daily_limit"])
    cached = await _find_cached_run(session, tenant_id, portal_id)

    key_configured = bool((settings.gemini_api_key or "").strip())
    role_ok = user.role in ("admin", "analyst")

    reason = ""
    available = True
    if not role_ok:
        available, reason = False, "viewer"
    elif not key_configured:
        available, reason = False, "no_key"
    elif not policy["enabled"]:
        available, reason = False, "disabled"
    elif cached is not None:
        # Re-opening an already-analysed offer is always free
        available, reason = True, "cached_result_available"
    elif quota["remaining"] <= 0:
        available, reason = False, "quota"
    else:
        spend = await get_daily_platform_spend_usd(session, quota["start_utc"])
        cap = float(cfg.get("daily_spend_cap_usd") or 0.0)
        if cap > 0 and spend >= cap:
            available, reason = False, "spend_cap"

    # Resolve source type for model label preview
    t_row = (await session.execute(select(Tender.source_type).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    st = (t_row or "bdc").lower()
    model_preview = select_model(st, None, cfg)

    cached_rj = cached.result_json if (cached and isinstance(cached.result_json, dict)) else {}
    cached_verdict = (
        (cached_rj.get("decision") or {}).get("verdict")
        if isinstance(cached_rj.get("decision"), dict)
        else cached_rj.get("verdict")
    )

    return {
        "available": available,
        "enabled": policy["enabled"],
        "key_configured": key_configured,
        "reason": reason,
        "used": quota["used"],
        "remaining": quota["remaining"],
        "limit": quota["limit"],
        "resets_at": quota["resets_at"],
        "day_key": quota["day_key"],
        "model_preview": model_preview,
        "is_platform_admin": is_super,
        "unlimited_chat": bool(policy.get("unlimited_chat", False)),
        "cached_result_available": cached is not None,
        "cached_model": getattr(cached, "model", None) if cached else None,
        "cached_at": cached.created_at.isoformat() if cached and cached.created_at else None,
        "status": "completed" if cached is not None else "not_started",
        "portal_id": int(portal_id),
        "verdict": cached_verdict,
    }


async def _bg_index_dce_chunks_safe(portal_id: int, tenant_id: Any) -> None:
    """Deferred post-response vector indexing so embeddings never block the user waiting on the report."""
    try:
        from src.database.session import async_session_factory
        from src.engine.agent.dce_store import index_cached_tender_into_dce_chunks

        async with async_session_factory() as idx_session:
            await index_cached_tender_into_dce_chunks(
                idx_session,
                portal_id=int(portal_id),
                tenant_id=tenant_id,
                max_chunks=250,
                auto_commit=True,
            )
    except Exception as exc:
        logger.debug("Deferred dce_chunks indexing skipped for #%s: %s", portal_id, exc)


async def _load_tenant_run_or_404(session: AsyncSession, tenant_id: uuid.UUID, run_id: str, portal_id: Optional[int] = None) -> AiAnalysisRun:
    """Strictly load a run belonging to the caller's tenant (never leaks cross-tenant runs)."""
    try:
        rid = uuid.UUID(str(run_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Analyse introuvable.")
    stmt = select(AiAnalysisRun).where(AiAnalysisRun.id == rid, AiAnalysisRun.tenant_id == tenant_id)
    if portal_id is not None:
        stmt = stmt.where(AiAnalysisRun.portal_id == int(portal_id))
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Analyse introuvable.")
    return row


@router.get("/api/tenders/{portal_id}/ai-auto/runs/{run_id}")
@router.get("/api/ao/{portal_id}/ai-auto/runs/{run_id}")
async def get_ai_auto_run_snapshot(
    portal_id: int,
    run_id: str,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
) -> Dict[str, Any]:
    """Return the exact server-computed snapshot for an analysis run (tenant-isolated)."""
    from src.engine.v3.server_run import build_run_snapshot

    tenant_id = _resolve_tenant_uuid(user)
    row = await _load_tenant_run_or_404(session, tenant_id, run_id, portal_id=portal_id)
    return build_run_snapshot(row)


@router.get("/api/ai-auto/runs/active")
async def get_active_ai_auto_run(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
) -> Dict[str, Any]:
    """Return the caller tenant's latest active/stopped/incomplete run for the global comeback pill."""
    from src.engine.v3.server_run import build_run_snapshot

    tenant_id = _resolve_tenant_uuid(user)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    row = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.status.in_(("queued", "running", "stopped", "incomplete")),
                AiAnalysisRun.updated_at >= cutoff,
            )
            .order_by(desc(AiAnalysisRun.updated_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return {"active": False, "run": None}
    return {"active": True, "run": build_run_snapshot(row)}


@router.get("/api/tenders/{portal_id}/calendar.ics")
@router.get("/api/ao/{portal_id}/calendar.ics")
async def download_tender_deadline_ics(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
):
    """Download an RFC 5545 `.ics` invite for the tender submission deadline."""
    from fastapi.responses import Response
    from src.engine.v3.public_dce_cache import build_tender_deadline_ics

    t = (
        await session.execute(
            select(Tender).options(selectinload(Tender.buyer)).where(Tender.portal_id == int(portal_id))
        )
    ).scalar_one_or_none()
    if t is None or getattr(t, "deadline_at", None) is None:
        raise HTTPException(status_code=404, detail="Date de clôture introuvable pour ce dossier.")
    buyer_name = getattr(getattr(t, "buyer", None), "official_name", "") or ""
    ics = build_tender_deadline_ics(
        portal_id=int(portal_id),
        title=str(getattr(t, "title", None) or f"Dossier #{portal_id}"),
        deadline_at=t.deadline_at,
        buyer_name=buyer_name,
        source_type=str(getattr(t, "source_type", "ao") or "ao"),
        detail_url=f"{(settings.app_url or 'https://mostachar.ma').rstrip('/')}/dossier/{portal_id}/analyse",
    )
    return Response(
        content=ics.encode("utf-8"),
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="cloture-{portal_id}.ics"'},
    )


@router.get("/api/ai-auto/runs/{run_id}")
async def get_ai_auto_run_snapshot_by_id(
    run_id: str,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
) -> Dict[str, Any]:
    """Convenience snapshot endpoint keyed by `run_id` alone (tenant-isolated)."""
    from src.engine.v3.server_run import build_run_snapshot

    tenant_id = _resolve_tenant_uuid(user)
    row = await _load_tenant_run_or_404(session, tenant_id, run_id)
    return build_run_snapshot(row)


@router.get("/api/tenders/{portal_id}/ai-auto/runs/{run_id}/events")
@router.get("/api/ao/{portal_id}/ai-auto/runs/{run_id}/events")
async def stream_ai_auto_run_events(
    portal_id: int,
    run_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
):
    """Stream run snapshots over SSE whenever `seq` advances (polling fallback always available)."""
    from src.database.session import async_session_factory
    from src.engine.v3.server_run import TERMINAL_STATUSES, build_run_snapshot

    tenant_id = _resolve_tenant_uuid(user)
    # Validate ownership immediately before opening the stream
    row = await _load_tenant_run_or_404(session, tenant_id, run_id, portal_id=portal_id)
    rid = row.id

    async def _gen():
        last_seq = -1
        last_status = ""
        idle_ticks = 0
        try:
            for _ in range(360):  # max ~6 min per connection; client reconnects or polls
                if await request.is_disconnected():
                    break
                async with async_session_factory() as s:
                    cur = (
                        await s.execute(
                            select(AiAnalysisRun).where(AiAnalysisRun.id == rid, AiAnalysisRun.tenant_id == tenant_id)
                        )
                    ).scalar_one_or_none()
                if cur is None:
                    break
                snap = build_run_snapshot(cur)
                if snap["seq"] != last_seq or snap["status"] != last_status:
                    last_seq = snap["seq"]
                    last_status = snap["status"]
                    idle_ticks = 0
                    yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
                else:
                    idle_ticks += 1
                    if idle_ticks >= 10:
                        idle_ticks = 0
                        yield ": keepalive\n\n"
                if snap["status"] in TERMINAL_STATUSES:
                    break
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/tenders/{portal_id}/ai-auto/runs/{run_id}/resume")
@router.post("/api/ao/{portal_id}/ai-auto/runs/{run_id}/resume")
async def resume_ai_auto_run(
    portal_id: int,
    run_id: str,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """Resume a stopped/failed run from its last completed checkpoint without double-charging."""
    from src.core.redis_bus import QUEUE_AI, enqueue_job
    from src.engine.v3.server_run import build_run_snapshot, is_run_stale

    tenant_id = _resolve_tenant_uuid(user)
    row = await _load_tenant_run_or_404(session, tenant_id, run_id, portal_id=portal_id)
    cur_status = str(row.status or "").lower()
    if cur_status == "running" and not is_run_stale(row):
        return JSONResponse(status_code=202, content={"run_id": str(row.id), "status": "running", "snapshot": build_run_snapshot(row)})
    if cur_status == "ok":
        return {"run_id": str(row.id), "status": "ok", "snapshot": build_run_snapshot(row)}

    row.status = "queued"
    row.error_code = None
    row.error_message = None
    row.lease_expires_at = None
    row.run_seq = int(row.run_seq or 0) + 1
    await session.commit()

    enqueued = False
    try:
        enqueued = bool(await enqueue_job("task_run_ai_auto_server", queue_name=QUEUE_AI, run_id=str(row.id), tenant_id=str(tenant_id)))
    except Exception as exc:
        logger.warning("Could not enqueue resumed run %s: %s", row.id, exc)
    return JSONResponse(
        status_code=202,
        content={"run_id": str(row.id), "status": "queued", "enqueued": enqueued, "snapshot": build_run_snapshot(row)},
    )


@router.post("/api/tenders/{portal_id}/ai-auto/runs/{run_id}/cancel")
@router.post("/api/ao/{portal_id}/ai-auto/runs/{run_id}/cancel")
async def cancel_ai_auto_run(
    portal_id: int,
    run_id: str,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Cooperatively cancel an in-flight analysis run (never charged)."""
    from src.engine.v3.server_run import build_run_snapshot

    tenant_id = _resolve_tenant_uuid(user)
    row = await _load_tenant_run_or_404(session, tenant_id, run_id, portal_id=portal_id)
    if str(row.status or "").lower() in ("queued", "running"):
        row.status = "cancelled"
        row.lease_expires_at = None
        row.completed_at = datetime.now(timezone.utc)
        row.run_seq = int(row.run_seq or 0) + 1
        await session.commit()
    return build_run_snapshot(row)


@router.post("/api/tenders/{portal_id}/ai-auto/run")
@router.post("/api/ao/{portal_id}/ai-auto/run")
async def run_ai_auto_analysis(
    portal_id: int,
    payload: AiAutoRunRequest = AiAutoRunRequest(),
    background_tasks: BackgroundTasks = None,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Run structured Gemini analysis with strict per-tenant daily quota & manual fallback."""
    t_wall_start = time.monotonic()
    tenant_id = _resolve_tenant_uuid(user)
    cfg = await load_ai_runtime_config(session)
    tenant = await _load_tenant_row(session, tenant_id)
    is_super = _is_platform_admin(user)
    policy = resolve_tenant_ai_auto_policy(
        getattr(tenant, "settings", None) if tenant else None,
        global_enabled=bool(cfg.get("enabled", False)),
        global_daily_limit=int(cfg.get("daily_limit_default", 2)),
        is_platform_admin=is_super,
    )
    quota = await get_quota_status(session, tenant_id, policy["daily_limit"])

    if not (settings.gemini_api_key or "").strip():
        return {
            "success": False,
            "fallback": "manual",
            "reason": "no_key",
            "detail": "Clé API Gemini non configurée sur le serveur — utilisez le mode manuel.",
            "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
        }
    if not policy["enabled"]:
        return {
            "success": False,
            "fallback": "manual",
            "reason": "disabled",
            "detail": "L'analyse automatique est désactivée pour votre espace — utilisez le mode manuel.",
            "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
        }

    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    t = (await session.execute(stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=_resolve_tenant_uuid(user),
            portal_id=int(portal_id),
            event_type="ai_analysis_started",
            label="Analyse IA lancée",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            dedupe_seconds=60,
            commit=True,
        )
    except Exception:
        pass

    source_type = (getattr(t, "source_type", None) or "bdc").lower()
    ao_detail = None
    if source_type == "ao":
        ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()

    buyer_name = "Administration publique"
    if getattr(t, "buyer", None):
        buyer_name = getattr(t.buyer, "official_name", None) or buyer_name
    elif getattr(t, "buyer_id", None):
        buyer = (await session.execute(select(Buyer).where(Buyer.id == t.buyer_id))).scalar_one_or_none()
        if buyer:
            buyer_name = getattr(buyer, "official_name", None) or buyer_name

    resolved_profile_id = payload.profile_name or getattr(user, "default_profile", None)
    if resolved_profile_id and not user_can_access_profile(user, resolved_profile_id):
        resolved_profile_id = getattr(user, "default_profile", None)
    active_profile = None
    if resolved_profile_id and resolved_profile_id not in ("all", "*"):
        try:
            active_profile = load_profile(resolved_profile_id)
        except FileNotFoundError:
            active_profile = None

    # Non-blocking single-flight discovery & warming of target + linked BDC PDFs in QUEUE_CRAWL
    linked_docs_status: Dict[str, Any] = {}
    try:
        from src.core.redis_bus import QUEUE_CRAWL, enqueue_job
        from src.engine.linked_doc_warmer import enqueue_linked_doc_warming

        warm = await enqueue_linked_doc_warming(session, int(portal_id), max_linked=6, auto_commit=True)
        linked_docs_status = warm.get("progress") or {}
        if int(warm.get("enqueued") or 0) > 0 and not warm.get("waf_circuit_open"):
            await enqueue_job(
                "task_warm_linked_documents",
                queue_name=QUEUE_CRAWL,
                root_portal_id=int(portal_id),
                max_jobs=8,
            )
    except Exception as warm_exc:
        logger.debug("Linked-doc warming enqueue skipped for #%s: %s", portal_id, type(warm_exc).__name__)

    # Gather DCE excerpts & minimal comparables
    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    if source_type != "ao":
        await _ensure_bdc_zip_cached(t, zip_path, session)
    elif not zip_path.exists() and not payload.allow_without_dce:
        # Atexo/TGR blocks automated AO DCE downloads (HTTP 433): ask the user to download & import
        # the .ZIP first (or explicitly opt in to metadata-only analysis) before spending quota.
        dce_url = None
        if ao_detail is not None and getattr(ao_detail, "dce_url", None):
            dce_url = str(ao_detail.dce_url)
        elif getattr(t, "attachment_url", None):
            raw_u = str(t.attachment_url)
            dce_url = raw_u if raw_u.startswith("http") else f"https://www.marchespublics.gov.ma{raw_u}"
        return {
            "success": False,
            "fallback": "manual",
            "reason": "dce_missing",
            "source_type": "ao",
            "portal_id": int(portal_id),
            "dce_url": dce_url,
            "upload_endpoint": f"/api/tenders/{portal_id}/attachment/upload",
            "detail": (
                "Le dossier DCE (.ZIP) de cet Appel d'Offres n'est pas encore importé "
                "(le portail TGR/Atexo bloque le téléchargement automatique). "
                "Téléchargez-le puis importez-le ici pour analyser les pièces réelles (CPS, RC, BPDE)."
            ),
            "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
        }

    # Phase 2: Server-owned async run (returns 202 {run_id, status} immediately).
    # Deduplicates same (tenant_id, portal_id, file_hashes_sha256) so double taps never double-charge.
    if payload.async_mode:
        from src.core.redis_bus import QUEUE_AI, enqueue_job
        from src.engine.v3.server_run import (
            build_initial_stages,
            build_run_snapshot,
            compute_file_hashes_for_zip,
            compute_run_dedup_hash,
            is_run_stale,
        )

        spend = await get_daily_platform_spend_usd(session)
        cap = float(cfg.get("daily_spend_cap_usd") or 0.0)
        if cap > 0 and spend >= cap:
            return {
                "success": False,
                "fallback": "manual",
                "reason": "spend_cap",
                "detail": "Budget quotidien API plateforme atteint.",
                "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
            }

        file_hashes = await asyncio.to_thread(compute_file_hashes_for_zip, zip_path) if zip_path.exists() else {}
        eng_ver = _resolve_engine_version(payload.engine_version, tenant_id, cfg)
        prof_name = (getattr(active_profile, "name", None) or getattr(active_profile, "profile_id", None)) if active_profile else None
        dedup_hash = compute_run_dedup_hash(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            file_hashes=file_hashes,
            engine_version=eng_ver,
            profile_name=prof_name,
        )

        if not payload.force:
            existing = (
                await session.execute(
                    select(AiAnalysisRun)
                    .where(
                        AiAnalysisRun.tenant_id == tenant_id,
                        AiAnalysisRun.portal_id == int(portal_id),
                        AiAnalysisRun.content_hash == dedup_hash,
                        AiAnalysisRun.status.in_(("queued", "running", "ok", "incomplete")),
                    )
                    .order_by(desc(AiAnalysisRun.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is not None:
                snap = build_run_snapshot(existing)
                eff_st = snap["status"]
                if eff_st in ("queued", "running") or (eff_st == "running" and not is_run_stale(existing)):
                    return JSONResponse(
                        status_code=202,
                        content={"success": True, "async": True, "deduplicated": True, "run_id": snap["run_id"], "status": eff_st, "snapshot": snap},
                    )
                if eff_st in ("ok", "incomplete"):
                    return JSONResponse(
                        status_code=200,
                        content={"success": True, "async": True, "deduplicated": True, "cache_hit": True, "run_id": snap["run_id"], "status": eff_st, "snapshot": snap},
                    )

        if quota["remaining"] <= 0:
            return {
                "success": False,
                "fallback": "manual",
                "reason": "quota",
                "detail": "Quota du jour atteint — renouvelé à 00:00 (heure du Maroc).",
                "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
            }

        run_row = AiAnalysisRun(
            tenant_id=tenant_id,
            user_email=user.email,
            portal_id=int(portal_id),
            source_type=source_type,
            mode="auto",
            schema_version="3.0" if eng_ver == "v3" else "v2",
            status="queued",
            counted=False,
            content_hash=dedup_hash,
            run_seq=1,
            publication_status="DRAFT",
            verification_status="CURRENT",
            file_hashes_json=file_hashes or None,
            progress_json={"stages": build_initial_stages(), "findings": []},
            checkpoint_json={
                "profile_name": resolved_profile_id,
                "target_margin_pct": float(payload.target_margin_pct),
            },
        )
        session.add(run_row)
        await session.commit()
        await session.refresh(run_row)

        enqueued = False
        try:
            enqueued = bool(
                await enqueue_job(
                    "task_run_ai_auto_server",
                    queue_name=QUEUE_AI,
                    run_id=str(run_row.id),
                    tenant_id=str(tenant_id),
                )
            )
        except Exception as enq_exc:
            logger.warning("ARQ enqueue failed for run %s: %s", run_row.id, enq_exc)
        snap = build_run_snapshot(run_row)
        return JSONResponse(
            status_code=202,
            content={
                "success": True,
                "async": True,
                "enqueued": enqueued,
                "run_id": snap["run_id"],
                "status": snap["status"],
                "snapshot": snap,
            },
        )

    # Phase 1: Wait for any in-flight background OCR task instead of racing CPU with it,
    # then extract the archive EXACTLY ONCE and slice in memory for every downstream stage.
    ocr_wait_ms = 0
    if zip_path.exists():
        _t_ocr_wait = time.monotonic()
        try:
            from src.api.routes.attachments import await_background_attachment_extraction

            await await_background_attachment_extraction(int(portal_id), timeout=120.0)
        except Exception as _ow_exc:
            logger.debug("OCR prewarm await skipped for #%s: %s", portal_id, _ow_exc)
        ocr_wait_ms = int((time.monotonic() - _t_ocr_wait) * 1000)

    cfg_in = int(cfg.get("ao_input_chars" if source_type == "ao" else "bdc_input_chars") or (32000 if source_type == "ao" else 12000))
    input_budget = max(32000, cfg_in) if source_type == "ao" else max(4000, cfg_in)
    raw_archive_result = None
    extract_meta: Dict[str, Any] = {"extract_ms": 0, "pages_total": 0, "pages_read": 0, "readers_used": [], "gemini_pdf_cost_usd": 0.0}
    if zip_path.exists() and zip_path.stat().st_size > 0:
        _pdf_model = str(cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-3.5-flash-lite")
        raw_archive_result, extract_meta = await extract_archive_once_async(
            zip_path,
            source_type=source_type,
            use_gemini_pdf=bool(cfg.get("use_gemini_pdf_reader", True)),
            model=_pdf_model,
            config=cfg,
        )
        dce_bundle = slice_extracted_result_for_prompt(
            raw_archive_result,
            zip_name=zip_path.name,
            max_chars=input_budget,
            source_type=source_type,
        )
    else:
        dce_bundle = {"has_zip": False, "files_included": [], "files_skipped": [], "files_manifest": [], "sections": []}
    outcome_row = (
        await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id == portal_id))
    ).scalar_one_or_none()
    from src.models.tender import Award as _Award
    awards_cnt = int(
        (await session.execute(select(func.count(_Award.id)).where(_Award.tender_id == portal_id))).scalar_one() or 0
    )
    is_post_mortem = is_post_mortem_eligible(t, outcome_row, explicit_mode=payload.mode, awards_count=awards_cnt)
    _dce_all_txt = "\n".join(str(f.get("text") or "") for f in ((dce_bundle or {}).get("files_included") or []))
    prebid_corridor = compute_ao_prebid_corridor(
        t, ao_detail, outcome=outcome_row, awards_count=awards_cnt, dce_text=_dce_all_txt
    ) if source_type == "ao" else None

    similarity_data: Dict[str, Any] = {}
    try:
        similarity_data = await AwardSimilarityEngine.find_similar_awards(
            session=session, tender=t, min_similarity=30.0, limit=12 if is_post_mortem else 3
        )
    except Exception:
        similarity_data = {}

    episode_data: Optional[Dict[str, Any]] = None
    if source_type == "bdc":
        try:
            from src.engine.procurement_episode import load_procurement_episode

            episode_data = await load_procurement_episode(session, t)
        except Exception:
            episode_data = None

    user_payload, dce_digest = build_api_analysis_payload(
        tender=t,
        source_type=source_type,
        ao_detail=ao_detail,
        buyer_name=buyer_name,
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile=active_profile,
        target_margin_pct=payload.target_margin_pct,
        max_input_chars=input_budget,
        episode_data=episode_data,
    )

    pm_ctx = None
    pm_econ = None
    if is_post_mortem:
        pricing_override = None
        try:
            from src.models.preparation import TenderPreparation

            prep_row = (
                await session.execute(
                    select(TenderPreparation).where(
                        TenderPreparation.tenant_id == tenant_id,
                        TenderPreparation.portal_id == portal_id,
                    )
                )
            ).scalar_one_or_none()
            if prep_row and isinstance(prep_row.analysis_meta, dict):
                pricing_override = prep_row.analysis_meta.get("pricing_override")
        except Exception:
            pricing_override = None

        pm_ctx = await build_post_mortem_context_from_db(
            session,
            t,
            ao_detail=ao_detail,
            buyer_name=buyer_name,
            dce_bundle=dce_bundle,
            similarity_data=similarity_data,
            episode_data=episode_data,
            pricing_override=pricing_override,
            target_margin_pct=payload.target_margin_pct,
        )
        pm_econ = compute_post_mortem_economics(pm_ctx)
        content_hash = compute_post_mortem_content_hash(
            portal_id=portal_id,
            outcome_status=pm_ctx.outcome_status,
            winner_name=pm_ctx.winner_name,
            awarded_amount_ttc=pm_ctx.awarded_amount_ttc,
            our_total_cost_ht=pm_ctx.our_total_cost_ht,
            dce_digest=dce_digest,
        )
    else:
        content_hash = compute_content_hash(portal_id, dce_digest, resolved_profile_id, payload.target_margin_pct)

    # 1. Free cache hit check (does NOT consume quota!)
    if not payload.force:
        cached = await _find_cached_run(session, tenant_id, portal_id, content_hash=content_hash)
        if cached and cached.result_summary:
            cache_log = AiAnalysisRun(
                tenant_id=tenant_id,
                user_email=user.email,
                portal_id=portal_id,
                source_type=source_type,
                mode="post_mortem" if is_post_mortem else "auto",
                model=cached.model,
                status="cache_hit",
                counted=False,
                content_hash=content_hash,
                completed_at=datetime.now(timezone.utc),
            )
            session.add(cache_log)
            await session.commit()
            verdict_val = str((cached.result_json or {}).get("verdict") or "STUDY").upper()
            if verdict_val not in ("GO", "STUDY", "NO-GO"):
                verdict_val = "STUDY"
            with use_tenant_context(user.tenant_id):
                saved = save_ao_brief(
                    portal_id=portal_id,
                    decision=verdict_val,
                    summary=cached.result_summary,
                    updated_by=f"api:{cached.model}",
                )
            proposals = await _build_brief_proposals_safe(portal_id, cached.result_summary, session)
            return {
                "success": True,
                "cache_hit": True,
                "engine_version": "v3" if getattr(cached, "schema_version", None) == "3.0" else "v2",
                "analysis_mode": (cached.result_json or {}).get("analysis_mode") or ("post_mortem" if is_post_mortem else "pre_bid"),
                "model": cached.model,
                "publication_status": getattr(cached, "publication_status", "DRAFT"),
                "verification_status": getattr(cached, "verification_status", "CURRENT"),
                "gate_results": getattr(cached, "gate_results_json", None),
                "snapshot_sha256": getattr(cached, "snapshot_sha256", None),
                "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cost_usd": 0.0, "latency_ms": 0},
                "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
                "report_v3": cached.result_json if getattr(cached, "schema_version", None) == "3.0" else None,
                "post_mortem_economics": pm_econ.model_dump() if pm_econ is not None else None,
                "prebid_corridor": prebid_corridor,
                **saved,
                "proposals": proposals,
                "linked_docs_status": linked_docs_status,
            }

    # 2. Daily quota gate
    if quota["remaining"] <= 0:
        session.add(AiAnalysisRun(
            tenant_id=tenant_id,
            user_email=user.email,
            portal_id=portal_id,
            source_type=source_type,
            mode="auto",
            status="quota_blocked",
            counted=False,
            content_hash=content_hash,
            error_code="quota_exhausted",
            completed_at=datetime.now(timezone.utc),
        ))
        await session.commit()
        return {
            "success": False,
            "fallback": "manual",
            "reason": "quota",
            "detail": f"Quota du jour atteint ({quota['used']}/{quota['limit']}). Renouvelé à 00:00 (heure du Maroc). Utilisez le mode manuel.",
            "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
        }

    # 3. Global spend cap kill-switch
    spend = await get_daily_platform_spend_usd(session, quota["start_utc"])
    cap = float(cfg.get("daily_spend_cap_usd") or 0.0)
    if cap > 0 and spend >= cap:
        session.add(AiAnalysisRun(
            tenant_id=tenant_id,
            user_email=user.email,
            portal_id=portal_id,
            source_type=source_type,
            mode="auto",
            status="spend_cap_blocked",
            counted=False,
            content_hash=content_hash,
            error_code="spend_cap",
            completed_at=datetime.now(timezone.utc),
        ))
        await session.commit()
        return {
            "success": False,
            "fallback": "manual",
            "reason": "spend_cap",
            "detail": "Budget quotidien API plateforme atteint. Bascule vers le mode manuel.",
            "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
        }

    # 4. Short per-tenant lock to prevent double-clicks racing past quota
    locked = await acquire_tenant_run_lock(tenant_id, ttl_seconds=int(cfg.get("timeout_s") or 45) + 10)
    if not locked:
        return {
            "success": False,
            "fallback": "manual",
            "reason": "in_flight",
            "detail": "Une analyse automatique est déjà en cours pour votre entreprise. Patientez quelques secondes.",
            "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
        }

    try:
        # Re-check DB quota inside lock
        quota = await get_quota_status(session, tenant_id, policy["daily_limit"])
        if quota["remaining"] <= 0:
            return {
                "success": False,
                "fallback": "manual",
                "reason": "quota",
                "detail": "Quota du jour atteint. Utilisez le mode manuel.",
                "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
            }

        est_mad = getattr(ao_detail, "estimation_mad", None) if ao_detail is not None else None
        chosen_model = select_model(source_type, float(est_mad) if est_mad is not None else None, cfg)
        fallback_model = str(cfg.get("fallback_model") or "") or None
        engine_version = _resolve_engine_version(payload.engine_version, tenant_id, cfg)

        if is_post_mortem and pm_ctx is not None:
            try:
                pm_res = await run_v3_post_mortem_pipeline(
                    ctx=pm_ctx,
                    config=cfg,
                    session=session,
                    tenant_id=tenant_id,
                    user_email=user.email,
                )
            except Exception as exc:
                logger.exception(f"V3 post-mortem pipeline failed for #{portal_id}: {exc}")
                session.add(AiAnalysisRun(
                    tenant_id=tenant_id,
                    user_email=user.email,
                    portal_id=portal_id,
                    source_type=source_type,
                    mode="post_mortem",
                    model=chosen_model,
                    schema_version="3.0",
                    status="error",
                    counted=False,
                    content_hash=content_hash,
                    error_code=type(exc).__name__,
                    error_message=str(exc)[:500],
                    completed_at=datetime.now(timezone.utc),
                ))
                await session.commit()
                return {
                    "success": False,
                    "fallback": "manual",
                    "reason": "provider_error",
                    "engine_version": "v3",
                    "analysis_mode": "post_mortem",
                    "detail": "L'analyse post-mortem IA est momentanément indisponible (quota non débité).",
                    "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
                }

            report_pm = pm_res["report"]
            brief_md = pm_res["brief_markdown"]
            used_model = pm_res["model"]
            with use_tenant_context(user.tenant_id):
                saved = save_ao_brief(
                    portal_id=portal_id,
                    decision="STUDY",
                    summary=brief_md,
                    updated_by=f"api-v3-pm:{used_model}",
                )

            run_row = AiAnalysisRun(
                tenant_id=tenant_id,
                user_email=user.email,
                portal_id=portal_id,
                source_type=source_type,
                mode="post_mortem",
                model=used_model,
                schema_version="3.0",
                stage_metrics=pm_res.get("stage_metrics"),
                input_tokens=pm_res["input_tokens"],
                output_tokens=pm_res["output_tokens"],
                thinking_tokens=pm_res["thinking_tokens"],
                cost_usd=pm_res["cost_usd"],
                latency_ms=pm_res["latency_ms"],
                status="ok",
                counted=True,
                content_hash=content_hash,
                result_summary=brief_md,
                result_json=report_pm,
                completed_at=datetime.now(timezone.utc),
            )
            session.add(run_row)
            try:
                from src.core.entitlements import check_and_increment_usage

                await check_and_increment_usage(session, user.tenant_id, "ai_diagnoses_count")
            except Exception:
                pass
            await session.commit()

            new_used = quota["used"] + 1
            await sync_redis_quota_counter(tenant_id, quota["day_key"], new_used, quota["ttl_seconds"])
            new_quota = {
                "used": new_used,
                "remaining": max(0, quota["limit"] - new_used),
                "limit": quota["limit"],
                "resets_at": quota["resets_at"],
                "day_key": quota["day_key"],
            }
            return {
                "success": True,
                "cache_hit": False,
                "engine_version": "v3",
                "analysis_mode": "post_mortem",
                "model": used_model,
                "usage": {
                    "input_tokens": pm_res["input_tokens"],
                    "output_tokens": pm_res["output_tokens"],
                    "thinking_tokens": pm_res["thinking_tokens"],
                    "cost_usd": pm_res["cost_usd"],
                    "latency_ms": pm_res["latency_ms"],
                },
                "stage_metrics": pm_res.get("stage_metrics"),
                "quota": new_quota,
                "report_v3": report_pm,
                "post_mortem_economics": pm_res.get("economics"),
                **saved,
                "proposals": [],
                "linked_docs_status": linked_docs_status,
            }

        if engine_version == "v3":
            evidence_overrides = await _load_evidence_overrides(session, tenant_id, portal_id)
            hub_matrix = None
            try:
                from src.engine.compliance.tender_matcher import match_tender_against_hub
                _dce_txt = "\n".join(str(f.get("text") or "") for f in ((dce_bundle or {}).get("files_included") or []))
                hub_matrix = await match_tender_against_hub(
                    session,
                    tenant_id=tenant_id,
                    portal_id=portal_id,
                    source_type=source_type,
                    title=str(getattr(t, "title", None) or ""),
                    deadline_at=getattr(t, "deadline_at", None),
                    dce_text=_dce_txt,
                    caution_required_mad=float(ao_detail.caution_provisoire_mad) if (ao_detail and getattr(ao_detail, "caution_provisoire_mad", None)) else None,
                    persist=True,
                )
            except Exception as _hub_exc:
                logger.debug(f"Documents Hub match skipped during V3 run for #{portal_id}: {_hub_exc}")
            prebid_grounded_cost = None
            prebid_cg_metrics: Dict[str, Any] = {}
            # Load any verified Vision/manual BPDE overrides so re-runs preserve user corrections
            _bpde_overrides_run: List[Dict[str, Any]] = []
            _pr_run = None
            try:
                from src.models.preparation import TenderPreparation as _TP
                _pr_run = (
                    await session.execute(
                        select(_TP).where(_TP.tenant_id == tenant_id, _TP.portal_id == portal_id)
                    )
                ).scalar_one_or_none()
                if _pr_run and isinstance(_pr_run.analysis_meta, dict):
                    _bpde_overrides_run = [
                        x for x in (_pr_run.analysis_meta.get("bpde_overrides") or []) if isinstance(x, dict)
                    ]
            except Exception:
                _bpde_overrides_run = []
            from src.engine.v3.cost_orchestrator import (
                extract_structured_tables_from_archive,
                run_unified_cost_orchestration,
            )
            _structured_tables_run = extract_structured_tables_from_archive(raw_archive_result, dce_bundle)
            try:
                v3_res = await run_v3_analysis_pipeline(
                    tender=t,
                    source_type=source_type,
                    ao_detail=ao_detail,
                    buyer_name=buyer_name,
                    dce_bundle=dce_bundle,
                    similarity_data=similarity_data,
                    profile=active_profile,
                    target_margin_pct=payload.target_margin_pct,
                    config=cfg,
                    evidence_overrides=evidence_overrides,
                    hub_compliance_matrix=hub_matrix,
                    grounded_cost=prebid_grounded_cost,
                    bpde_overrides=_bpde_overrides_run or None,
                    structured_tables=_structured_tables_run or None,
                    defer_bpde_reprice=True,
                    zip_path=ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip",
                )
            except Exception as exc:
                logger.exception(f"V3 analysis pipeline failed for #{portal_id}: {exc}")
                session.add(AiAnalysisRun(
                    tenant_id=tenant_id,
                    user_email=user.email,
                    portal_id=portal_id,
                    source_type=source_type,
                    mode="auto",
                    model=chosen_model,
                    schema_version="3.0",
                    status="error",
                    counted=False,
                    content_hash=content_hash,
                    error_code=type(exc).__name__,
                    error_message=str(exc)[:500],
                    completed_at=datetime.now(timezone.utc),
                ))
                await session.commit()
                return {
                    "success": False,
                    "fallback": "manual",
                    "reason": "provider_error",
                    "engine_version": "v3",
                    "detail": "L'analyse automatique v3 est momentanément indisponible (quota non débité). Bascule vers le mode manuel.",
                    "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
                }

            report_v3 = v3_res["report"]
            brief_md = v3_res["brief_markdown"]
            used_model = v3_res["model"]
            verdict_val = _verdict_for_brief(((report_v3.get("decision") or {}).get("verdict")))
            stage_metrics_store = dict(v3_res.get("stage_metrics") or {})
            if prebid_cg_metrics:
                stage_metrics_store["cost_grounding"] = prebid_cg_metrics
            stage_metrics_store["cached_outputs"] = {
                "stage1": v3_res["stage1"],
                "stage2": v3_res["stage2"],
                "profile_name": (getattr(active_profile, "name", None) or getattr(active_profile, "profile_id", None)) if active_profile else None,
                "target_margin_pct": payload.target_margin_pct,
            }
            # Unified post-BPDE Cost Orchestrator: grounds ALL real BPDE lines (Tier 1..5), writes back to
            # pricing_limits + commercial_analysis + grounded_cost, and reconciles invariants in one pass!
            _bpde_line_plans_merged: Dict[str, Any] = {}
            _bpde_line_metrics: Dict[str, Any] = {}
            try:
                _existing_lp = {}
                if _pr_run and isinstance(_pr_run.analysis_meta, dict):
                    _existing_lp = _pr_run.analysis_meta.get("bpde_line_plans") or {}
                _full_dce_for_bpde = dce_bundle
                if raw_archive_result is not None and source_type == "ao":
                    _full_dce_for_bpde = slice_extracted_result_for_prompt(
                        raw_archive_result, zip_name=zip_path.name, max_chars=80000, source_type=source_type
                    )
                _orch_overrides_in = v3_res.get("bpde_overrides_merged") or _bpde_overrides_run
                _orch_res = await run_unified_cost_orchestration(
                    session,
                    tenant_id=tenant_id,
                    portal_id=int(portal_id),
                    tender=t,
                    source_type=source_type,
                    ao_detail=ao_detail,
                    dce_bundle=_full_dce_for_bpde,
                    report_v3=report_v3,
                    similarity_data=similarity_data,
                    active_profile=active_profile,
                    base_cfg=cfg,
                    existing_overrides=_orch_overrides_in,
                    existing_line_plans=_existing_lp,
                    raw_archive_result=raw_archive_result,
                    target_margin_pct=payload.target_margin_pct,
                    created_by_email=user.email,
                )
                report_v3 = _orch_res["report"]
                _bpde_line_plans_merged = _orch_res.get("bpde_line_plans") or {}
                if _orch_res.get("bpde_overrides_merged"):
                    v3_res["bpde_overrides_merged"] = _orch_res["bpde_overrides_merged"]
                _orch_m = _orch_res.get("metrics") or {}
                prebid_cg_metrics = dict(_orch_m.get("cost_grounding") or {})
                _bpde_line_metrics = dict(_orch_m.get("bpde_line_pdf") or {})
                if prebid_cg_metrics:
                    stage_metrics_store["cost_grounding"] = prebid_cg_metrics
                if _bpde_line_metrics:
                    stage_metrics_store["bpde_line_pdf"] = _bpde_line_metrics
                stage_metrics_store["cost_orchestrator"] = _orch_m
            except Exception as _blp_exc:
                logger.warning("Unified cost orchestration skipped for #%s: %s", portal_id, _blp_exc)

            # Auto-verify required documents against full PDFs (in-memory slice — zero re-OCR!)
            # Vector indexing & embeddings are deferred to BackgroundTasks after the response is returned.
            _doc_verify_status = "SKIPPED"
            _doc_verify_error: Optional[str] = None
            _doc_verify_cost = 0.0
            _doc_verify_ms = 0
            _zip_p_docs = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
            if raw_archive_result is not None and ((dce_bundle or {}).get("files_included") or []):
                _t_dv = time.monotonic()
                try:
                    from src.engine.agent.dce_store import get_indexed_dce_chunks
                    from src.engine.v3.document_grounder import (
                        apply_grounded_documents_to_register,
                        ground_required_documents_from_pdfs,
                    )
                    _idx_chunks = await get_indexed_dce_chunks(session, tenant_id=tenant_id, portal_id=int(portal_id))
                    _full_dce_docs = slice_extracted_result_for_prompt(
                        raw_archive_result, zip_name=zip_path.name, max_chars=200000, source_type=source_type
                    )
                    _gdoc_res = await ground_required_documents_from_pdfs(
                        source_type=source_type,
                        title=str(getattr(t, "title", None) or ""),
                        dce_bundle=_full_dce_docs,
                        indexed_chunks=_idx_chunks,
                        config=cfg,
                    )
                    _doc_verify_ms = int(_gdoc_res.get("latency_ms") or (time.monotonic() - _t_dv) * 1000)
                    _doc_verify_cost = float(_gdoc_res.get("cost_usd") or 0.0)
                    _gstatus = str(_gdoc_res.get("status") or ("ok" if _gdoc_res.get("documents") else "error")).lower()
                    if _gstatus == "ok" and _gdoc_res.get("documents"):
                        _doc_verify_status = "OK"
                        report_v3["documentation"] = apply_grounded_documents_to_register(
                            report_v3.get("documentation"),
                            _gdoc_res,
                            evidence_overrides=evidence_overrides,
                        )
                    elif _gstatus == "skipped_no_evidence":
                        _doc_verify_status = "SKIPPED"
                    else:
                        _doc_verify_status = "FAILED"
                        _doc_verify_error = str(_gdoc_res.get("error") or "verification_incomplete")[:200]
                        logger.warning("Auto PDF document verification failed for #%s: %s", portal_id, _doc_verify_error)
                    stage_metrics_store["documentation_pdf_verify"] = {
                        "status": _doc_verify_status,
                        "error": _doc_verify_error,
                        "documents": len(_gdoc_res.get("documents") or []),
                        "cost_usd": _doc_verify_cost,
                        "latency_ms": _doc_verify_ms,
                        "vector_review": _gdoc_res.get("vector_review") or {},
                    }
                except Exception as _gdoc_exc:
                    _doc_verify_status = "FAILED"
                    _doc_verify_error = str(_gdoc_exc)[:200]
                    _doc_verify_ms = int((time.monotonic() - _t_dv) * 1000)
                    logger.warning("Auto PDF document verification skipped for #%s: %s", portal_id, _gdoc_exc)
                    stage_metrics_store["documentation_pdf_verify"] = {
                        "status": "FAILED",
                        "error": _doc_verify_error,
                        "documents": 0,
                        "cost_usd": 0.0,
                        "latency_ms": _doc_verify_ms,
                    }

                # Defer embedding/indexing until AFTER the analysis response is delivered
                if background_tasks is not None and _zip_p_docs.exists():
                    background_tasks.add_task(_bg_index_dce_chunks_safe, int(portal_id), tenant_id)

            # Finalize release gates AFTER all mandatory post-steps (bpde_line_grounder & document_grounder)!
            _final_gate_results = v3_res.get("gate_results")
            _final_pub_status = str(v3_res.get("publication_status") or "DRAFT")
            _final_snap_sha = v3_res.get("snapshot_sha256")
            try:
                from src.engine.v3.gates import evaluate_release_gates

                _req_spans = v3_res.get("request_spans") or {}
                _doc_spans = list(_req_spans.get("documents") or [])
                _cov_final = {
                    "unread_zip_files": [d["filename"] for d in _doc_spans if not d.get("included_in_payload")],
                    "unsupported_files": [
                        str(m.get("filename") or "")
                        for m in (getattr(raw_archive_result, "manifest", None) or [])
                        if isinstance(m, dict) and m.get("parse_status") == "UNSUPPORTED"
                    ],
                }
                _final_gate_results = evaluate_release_gates(
                    report_v3,
                    archive_coverage=_cov_final,
                    request_spans=_req_spans,
                    tenant_scoped=True,
                    dce_wrapped_untrusted=True,
                    human_approved=False,
                    doc_verification_status=_doc_verify_status if _doc_verify_status in ("OK", "FAILED") else None,
                    doc_verification_error=_doc_verify_error,
                )
                report_v3["release_gates"] = _final_gate_results
                _final_pub_status = str(_final_gate_results.get("publication_status") or _final_pub_status)
                _final_snap_sha = _final_gate_results.get("snapshot_sha256") or _final_snap_sha
            except Exception as _gate_exc:
                logger.warning("Post-step gate finalization failed for #%s: %s", portal_id, _gate_exc)

            _wall_latency_ms = int((time.monotonic() - t_wall_start) * 1000)
            stage_metrics_store["timing"] = {
                "wall_ms": _wall_latency_ms,
                "ocr_wait_ms": ocr_wait_ms,
                "extract_ms": int(extract_meta.get("extract_ms") or 0),
                "pages_total": int(extract_meta.get("pages_total") or 0),
                "pages_read": int(extract_meta.get("pages_read") or 0),
                "files_total": int(extract_meta.get("files_total") or 0),
                "files_cached": int(extract_meta.get("files_cached") or 0),
                "readers_used": list(extract_meta.get("readers_used") or []),
                "gemini_pdf_cost_usd": float(extract_meta.get("gemini_pdf_cost_usd") or 0.0),
                "cost_grounding_ms": int(prebid_cg_metrics.get("latency_ms") or 0),
                "stage1_ms": int(((v3_res.get("stage_metrics") or {}).get("stage1") or {}).get("latency_ms") or 0),
                "stage2_ms": int(((v3_res.get("stage_metrics") or {}).get("stage2") or {}).get("latency_ms") or 0),
                "bpde_line_ms": int(_bpde_line_metrics.get("latency_ms") or 0),
                "doc_verify_ms": _doc_verify_ms,
                "embed_deferred": bool(background_tasks is not None and _zip_p_docs.exists()),
            }

            if v3_res.get("bpde_overrides_merged") or v3_res.get("bpde_auto_meta") or _bpde_line_plans_merged:
                try:
                    from sqlalchemy.orm.attributes import flag_modified as _fm_bpde
                    from src.models.preparation import TenderPreparation as _TPAuto
                    _pr_auto = (
                        await session.execute(
                            select(_TPAuto).where(_TPAuto.tenant_id == tenant_id, _TPAuto.portal_id == int(portal_id))
                        )
                    ).scalar_one_or_none()
                    _meta_auto = dict(_pr_auto.analysis_meta or {}) if _pr_auto is not None else {}
                    if v3_res.get("bpde_overrides_merged"):
                        _meta_auto["bpde_overrides"] = v3_res["bpde_overrides_merged"]
                    if v3_res.get("bpde_auto_meta"):
                        _meta_auto["bpde_auto_meta"] = v3_res["bpde_auto_meta"]
                    if _bpde_line_plans_merged:
                        _meta_auto["bpde_line_plans"] = _bpde_line_plans_merged
                    if _pr_auto is None:
                        session.add(_TPAuto(
                            tenant_id=tenant_id,
                            portal_id=int(portal_id),
                            source_type=source_type,
                            analysis_meta=_meta_auto,
                            updated_by="auto_bpde_vision",
                        ))
                    else:
                        _pr_auto.analysis_meta = _meta_auto
                        _fm_bpde(_pr_auto, "analysis_meta")
                except Exception as _bpde_persist_exc:
                    logger.warning("Failed persisting auto BPDE overrides for #%s: %s", portal_id, _bpde_persist_exc)

            with use_tenant_context(user.tenant_id):
                saved = save_ao_brief(
                    portal_id=portal_id,
                    decision=verdict_val,
                    summary=brief_md,
                    updated_by=f"api-v3:{used_model}",
                )

            run_row = AiAnalysisRun(
                tenant_id=tenant_id,
                user_email=user.email,
                portal_id=portal_id,
                source_type=source_type,
                mode="auto",
                model=used_model,
                schema_version="3.0",
                publication_status=_final_pub_status,
                verification_status="CURRENT",
                gate_results_json=_final_gate_results,
                snapshot_sha256=_final_snap_sha,
                stage_metrics=stage_metrics_store,
                input_tokens=int(v3_res["input_tokens"] or 0) + int(prebid_cg_metrics.get("in") or 0),
                output_tokens=int(v3_res["output_tokens"] or 0) + int(prebid_cg_metrics.get("out") or 0),
                thinking_tokens=v3_res["thinking_tokens"],
                cost_usd=round(float(v3_res["cost_usd"] or 0.0) + float(prebid_cg_metrics.get("cost_usd") or 0.0) + float(_bpde_line_metrics.get("cost_usd") or 0.0) + _doc_verify_cost + float(extract_meta.get("gemini_pdf_cost_usd") or 0.0), 6),
                latency_ms=_wall_latency_ms,
                status="ok",
                counted=True,
                content_hash=content_hash,
                result_summary=brief_md,
                result_json=report_v3,
                completed_at=datetime.now(timezone.utc),
            )
            session.add(run_row)
            try:
                from src.core.entitlements import check_and_increment_usage

                await check_and_increment_usage(session, user.tenant_id, "ai_diagnoses_count")
            except Exception:
                pass
            await session.commit()

            new_used = quota["used"] + 1
            await sync_redis_quota_counter(tenant_id, quota["day_key"], new_used, quota["ttl_seconds"])
            new_quota = {
                "used": new_used,
                "remaining": max(0, quota["limit"] - new_used),
                "limit": quota["limit"],
                "resets_at": quota["resets_at"],
                "day_key": quota["day_key"],
            }
            proposals = await _build_brief_proposals_safe(portal_id, brief_md, session)
            return {
                "success": True,
                "cache_hit": False,
                "engine_version": "v3",
                "analysis_mode": "pre_bid",
                "model": used_model,
                "usage": {
                    "input_tokens": v3_res["input_tokens"],
                    "output_tokens": v3_res["output_tokens"],
                    "thinking_tokens": v3_res["thinking_tokens"],
                    "cost_usd": round(float(v3_res["cost_usd"] or 0.0) + float(prebid_cg_metrics.get("cost_usd") or 0.0) + float(_bpde_line_metrics.get("cost_usd") or 0.0) + _doc_verify_cost + float(extract_meta.get("gemini_pdf_cost_usd") or 0.0), 6),
                    "latency_ms": _wall_latency_ms,
                },
                "publication_status": _final_pub_status,
                "gate_results": _final_gate_results,
                "stage_metrics": stage_metrics_store,
                "quota": new_quota,
                "report_v3": report_v3,
                "prebid_corridor": prebid_corridor,
                **saved,
                "proposals": proposals,
                "linked_docs_status": linked_docs_status,
            }

        try:
            api_res = await run_gemini_analysis(
                user_payload=user_payload,
                model=chosen_model,
                fallback_model=fallback_model,
                config=cfg,
            )
        except Exception as exc:
            logger.exception(f"Gemini analysis failed for #{portal_id}: {exc}")
            session.add(AiAnalysisRun(
                tenant_id=tenant_id,
                user_email=user.email,
                portal_id=portal_id,
                source_type=source_type,
                mode="auto",
                model=chosen_model,
                status="error",
                counted=False,
                content_hash=content_hash,
                error_code=type(exc).__name__,
                error_message=str(exc)[:500],
                completed_at=datetime.now(timezone.utc),
            ))
            await session.commit()
            return {
                "success": False,
                "fallback": "manual",
                "reason": "provider_error",
                "detail": "L'analyse automatique est momentanément indisponible (quota non débité). Bascule vers le mode manuel.",
                "quota": {k: quota[k] for k in ("used", "remaining", "limit", "resets_at", "day_key")},
            }

        parsed = api_res["parsed"]
        used_model = api_res["model"]
        days_left = _compute_days_left(getattr(t, "deadline_at", None))
        econ = compute_deterministic_economics(
            parsed,
            config=cfg,
            tender=t,
            days_left=days_left,
            target_margin_pct=payload.target_margin_pct,
        )
        brief_md = format_structured_result_to_brief(parsed, used_model, econ=econ)
        verdict_val = str(econ.get("verdict") or parsed.get("verdict") or "STUDY").upper()
        if verdict_val not in ("GO", "STUDY", "NO-GO"):
            verdict_val = "STUDY"
        parsed["economics"] = econ
        parsed["verdict"] = verdict_val

        with use_tenant_context(user.tenant_id):
            saved = save_ao_brief(
                portal_id=portal_id,
                decision=verdict_val,
                summary=brief_md,
                updated_by=f"api:{used_model}",
            )

        run_row = AiAnalysisRun(
            tenant_id=tenant_id,
            user_email=user.email,
            portal_id=portal_id,
            source_type=source_type,
            mode="auto",
            model=used_model,
            input_tokens=api_res["input_tokens"],
            output_tokens=api_res["output_tokens"],
            thinking_tokens=api_res["thinking_tokens"],
            cost_usd=api_res["cost_usd"],
            latency_ms=api_res["latency_ms"],
            status="ok",
            counted=True,
            content_hash=content_hash,
            result_summary=brief_md,
            result_json=parsed,
            completed_at=datetime.now(timezone.utc),
        )
        session.add(run_row)
        try:
            from src.core.entitlements import check_and_increment_usage

            await check_and_increment_usage(session, user.tenant_id, "ai_diagnoses_count")
        except Exception:
            pass
        await session.commit()

        new_used = quota["used"] + 1
        await sync_redis_quota_counter(tenant_id, quota["day_key"], new_used, quota["ttl_seconds"])
        new_quota = {
            "used": new_used,
            "remaining": max(0, quota["limit"] - new_used),
            "limit": quota["limit"],
            "resets_at": quota["resets_at"],
            "day_key": quota["day_key"],
        }
        proposals = await _build_brief_proposals_safe(portal_id, brief_md, session)
        return {
            "success": True,
            "cache_hit": False,
            "model": used_model,
            "usage": {
                "input_tokens": api_res["input_tokens"],
                "output_tokens": api_res["output_tokens"],
                "thinking_tokens": api_res["thinking_tokens"],
                "cost_usd": api_res["cost_usd"],
                "latency_ms": api_res["latency_ms"],
            },
            "quota": new_quota,
            **saved,
            "proposals": proposals,
            "linked_docs_status": linked_docs_status,
        }
    finally:
        await release_tenant_run_lock(tenant_id)


@router.get("/api/admin/ai-config")
async def admin_get_ai_config(
    session: AsyncSession = Depends(get_db_session),
    _admin: User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """Return editable runtime parameters plus masked API key status."""
    cfg = await load_ai_runtime_config(session)
    _, start_utc, reset_utc, _ = casablanca_day_bounds()
    today_spend = await get_daily_platform_spend_usd(session, start_utc)
    return {
        "key_configured": bool((settings.gemini_api_key or "").strip()),
        "key_preview": mask_api_key(settings.gemini_api_key),
        "config": cfg,
        "today_spend_usd": round(today_spend, 6),
        "resets_at": reset_utc.isoformat(),
    }


@router.put("/api/admin/ai-config")
async def admin_update_ai_config(
    payload: AiRuntimeConfigUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    admin: User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """Update platform runtime AI parameters without redeploy."""
    updates = payload.model_dump(exclude_none=True)
    cfg = await save_ai_runtime_config(session, updates, updated_by_email=admin.email)
    await session.commit()
    return {"success": True, "config": cfg}


@router.post("/api/admin/ai-config/test")
async def admin_test_ai_config(
    session: AsyncSession = Depends(get_db_session),
    _admin: User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """Send a minimal ping to verify GEMINI_API_KEY and default model connectivity."""
    cfg = await load_ai_runtime_config(session)
    return await test_gemini_connection(cfg)


@router.get("/api/admin/ai-usage")
async def admin_get_ai_usage(
    days: int = Query(14, ge=1, le=90),
    session: AsyncSession = Depends(get_db_session),
    _admin: User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """Aggregate automatic analysis runs, tokens, and USD cost over recent days."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = (
        select(AiAnalysisRun)
        .where(AiAnalysisRun.created_at >= since)
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(200)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    total_cost = round(sum(float(r.cost_usd or 0.0) for r in rows), 6)
    total_in = sum(int(r.input_tokens or 0) for r in rows)
    total_out = sum(int(r.output_tokens or 0) for r in rows)
    total_think = sum(int(r.thinking_tokens or 0) for r in rows)
    by_status: Dict[str, int] = {}
    for r in rows:
        by_status[r.status] = by_status.get(r.status, 0) + 1
    return {
        "days": days,
        "total_runs": len(rows),
        "counted_runs": sum(1 for r in rows if r.counted),
        "by_status": by_status,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "thinking_tokens": total_think,
        "total_cost_usd": total_cost,
        "recent": [
            {
                "id": str(r.id),
                "tenant_id": str(r.tenant_id),
                "user_email": r.user_email,
                "portal_id": r.portal_id,
                "source_type": r.source_type,
                "model": r.model,
                "status": r.status,
                "counted": r.counted,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "thinking_tokens": r.thinking_tokens,
                "cost_usd": r.cost_usd,
                "latency_ms": r.latency_ms,
                "error_code": r.error_code,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows[:50]
        ],
    }


@router.put("/api/admin/ai-tenants/{tenant_id}/policy")
async def admin_update_tenant_ai_policy(
    tenant_id: str,
    payload: TenantAiPolicyRequest,
    session: AsyncSession = Depends(get_db_session),
    _admin: User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """Override automatic AI analysis enabled/daily_limit for a specific tenant."""
    try:
        t_uuid = uuid.UUID(tenant_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant tenant invalide.")
    tenant = await _load_tenant_row(session, t_uuid)
    if not tenant:
        raise HTTPException(status_code=404, detail="Entreprise introuvable.")
    cur_settings = dict(tenant.settings or {})
    cur_override = dict(cur_settings.get("ai_auto") or {})
    if payload.enabled is not None:
        cur_override["enabled"] = bool(payload.enabled)
    if payload.daily_limit is not None:
        cur_override["daily_limit"] = int(payload.daily_limit)
    cur_settings["ai_auto"] = cur_override
    tenant.settings = cur_settings
    await session.commit()
    return {"success": True, "tenant_id": str(t_uuid), "ai_auto": cur_override}


@router.get("/api/tenders/{portal_id}/ai-v3/history")
@router.get("/api/ao/{portal_id}/ai-v3/history")
async def get_ai_v3_history(
    portal_id: int,
    limit: int = Query(default=10, ge=1, le=25),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return tenant-scoped version history of Analysis Engine runs for a tender."""
    tenant_id = _resolve_tenant_uuid(user)
    stmt = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == tenant_id,
            AiAnalysisRun.portal_id == portal_id,
            AiAnalysisRun.status == "ok",
            AiAnalysisRun.result_json.is_not(None),
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    versions: List[Dict[str, Any]] = []
    for r in rows:
        rj = r.result_json if isinstance(r.result_json, dict) else {}
        dec = rj.get("decision") if isinstance(rj.get("decision"), dict) else {}
        meta = rj.get("meta") if isinstance(rj.get("meta"), dict) else {}
        versions.append({
            "run_id": str(r.id),
            "schema_version": r.schema_version,
            "publication_status": getattr(r, "publication_status", "DRAFT"),
            "verification_status": getattr(r, "verification_status", "CURRENT"),
            "model": r.model,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "verdict": dec.get("verdict") or rj.get("verdict"),
            "confidence": dec.get("confidence"),
            "data_completeness": meta.get("data_completeness"),
            "cost_usd": round(float(r.cost_usd or 0.0), 6),
        })
    return {"portal_id": portal_id, "versions": versions}


@router.get("/api/tenders/{portal_id}/ai-v3/report")
@router.get("/api/ao/{portal_id}/ai-v3/report")
async def get_ai_v3_report(
    portal_id: int,
    mode: Optional[str] = Query(None, description="Optional explicit mode filter: pre_bid | post_mortem"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return latest validated Mostachar Analysis Engine v3.0 report + evidence overrides."""
    tenant_id = _resolve_tenant_uuid(user)
    req_mode = str(mode or "").strip().lower()
    if req_mode in ("prebid", "avant_vente"):
        req_mode = "pre_bid"
    if req_mode not in ("pre_bid", "post_mortem"):
        req_mode = ""

    stmt = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == tenant_id,
            AiAnalysisRun.portal_id == portal_id,
            AiAnalysisRun.status == "ok",
            AiAnalysisRun.schema_version == "3.0",
            AiAnalysisRun.result_json.is_not(None),
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(12)
    )
    cand_rows = (await session.execute(stmt)).scalars().all()
    run_row = None
    if req_mode == "post_mortem":
        run_row = next(
            (r for r in cand_rows if r.mode == "post_mortem" or (r.result_json or {}).get("analysis_mode") == "post_mortem"),
            None,
        )
    elif req_mode == "pre_bid":
        run_row = next(
            (r for r in cand_rows if r.mode != "post_mortem" and (r.result_json or {}).get("analysis_mode") != "post_mortem"),
            None,
        )
    else:
        run_row = cand_rows[0] if cand_rows else None
    evidence = await _load_evidence_overrides(session, tenant_id, portal_id)

    procurement_episode: Optional[Dict[str, Any]] = None
    post_mortem_eligible = False
    closed_pending_award = False
    post_mortem_economics: Optional[Dict[str, Any]] = None
    prebid_corridor: Optional[Dict[str, Any]] = None
    pricing_limits: Optional[Dict[str, Any]] = None
    db_sync_suggestions: List[Dict[str, Any]] = []
    stale_sections: List[str] = []
    try:
        from src.engine.procurement_episode import load_procurement_episode
        from src.engine.v3.pricing_limits import compute_pricing_limits
        from src.models.tender import Award as _Award

        t_ep = (
            await session.execute(
                select(Tender)
                .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                .where(Tender.portal_id == portal_id)
            )
        ).scalar_one_or_none()
        if t_ep is not None:
            if (getattr(t_ep, "source_type", "bdc") or "bdc").lower() == "bdc":
                ep = await load_procurement_episode(session, t_ep)
                if (ep.get("summary") or {}).get("show_panel"):
                    procurement_episode = ep
            out_row = (
                await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id == portal_id))
            ).scalar_one_or_none()
            awards_cnt = int(
                (await session.execute(select(func.count(_Award.id)).where(_Award.tender_id == portal_id))).scalar_one() or 0
            )
            closed_pending_award = is_closed_pending_award(t_ep, out_row, awards_count=awards_cnt)
            post_mortem_eligible = is_post_mortem_eligible(
                t_ep, out_row, explicit_mode=(req_mode or None), awards_count=awards_cnt
            )
            _dce_txt_cached: Optional[str] = None

            def _read_extracted_dce_once() -> str:
                nonlocal _dce_txt_cached
                if _dce_txt_cached is None:
                    _txt_p_once = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
                    _dce_txt_cached = _txt_p_once.read_text(encoding="utf-8", errors="ignore") if _txt_p_once.exists() else ""
                return _dce_txt_cached

            ao_det = None
            if (getattr(t_ep, "source_type", "bdc") or "bdc").lower() == "ao":
                ao_det = (
                    await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))
                ).scalar_one_or_none()
                prebid_corridor = compute_ao_prebid_corridor(
                    t_ep, ao_det, outcome=out_row, awards_count=awards_cnt, dce_text=_read_extracted_dce_once()
                )
            _bpde_overrides_get: List[Dict[str, Any]] = []
            try:
                from src.models.preparation import TenderPreparation as _TPGet
                _pr_get = (
                    await session.execute(
                        select(_TPGet).where(_TPGet.tenant_id == tenant_id, _TPGet.portal_id == portal_id)
                    )
                ).scalar_one_or_none()
                if _pr_get and isinstance(_pr_get.analysis_meta, dict):
                    _bpde_overrides_get = [
                        x for x in (_pr_get.analysis_meta.get("bpde_overrides") or []) if isinstance(x, dict)
                    ]
            except Exception:
                _bpde_overrides_get = []
            _existing_pl = (run_row.result_json or {}).get("pricing_limits") if run_row else None
            if isinstance(_existing_pl, dict) and not _bpde_overrides_get:
                pricing_limits = _existing_pl
            elif isinstance(_existing_pl, dict) and _bpde_overrides_get and int(_existing_pl.get("bpde_overrides_count") or 0) == len(_bpde_overrides_get):
                pricing_limits = _existing_pl
            else:
                _dce_t = _read_extracted_dce_once()
                _sim_pl: Dict[str, Any] = {}
                # Reuse cached comparable stats from _existing_pl instead of blocking 3.4s on GET!
                if isinstance(_existing_pl, dict) and (
                    _existing_pl.get("comparable_p50_ttc") is not None
                    or _existing_pl.get("comparable_p25_ttc") is not None
                    or _existing_pl.get("comparable_count") is not None
                ):
                    _sim_pl = {
                        "price_estimation": {
                            "p25_mad": _existing_pl.get("comparable_p25_ttc"),
                            "median_mad": _existing_pl.get("comparable_p50_ttc"),
                            "p75_mad": _existing_pl.get("comparable_p75_ttc"),
                            "sample_size": int(_existing_pl.get("comparable_count") or 0),
                        }
                    }
                else:
                    try:
                        _sim_pl = await AwardSimilarityEngine.find_similar_awards(
                            session=session, tender=t_ep, min_similarity=30.0, limit=8
                        )
                    except Exception:
                        _sim_pl = {}
                pricing_limits = compute_pricing_limits(
                    source_type=str(getattr(t_ep, "source_type", "ao") or "ao"),
                    title=str(getattr(t_ep, "title", None) or ""),
                    main_category=str(getattr(t_ep, "main_category", None) or ""),
                    ao_detail=ao_det,
                    dce_text=_dce_t,
                    bpde_overrides=_bpde_overrides_get or None,
                    grounded_cost=(run_row.result_json or {}).get("grounded_cost") if run_row else None,
                    similarity_data=_sim_pl,
                    is_closed_pending_award=closed_pending_award,
                    deadline_at=getattr(t_ep, "deadline_at", None),
                    published_at=getattr(t_ep, "published_at", None),
                )
            try:
                from src.engine.v3.reconcile import compute_stale_sections, detect_db_sync_suggestions

                _dce_txt_chk = (
                    _read_extracted_dce_once()
                    if (getattr(t_ep, "source_type", "bdc") or "bdc").lower() == "ao"
                    else ""
                )
                db_sync_suggestions = detect_db_sync_suggestions(
                    ao_det,
                    (run_row.result_json if run_row and isinstance(run_row.result_json, dict) else {"pricing_limits": pricing_limits}),
                    dce_text=_dce_txt_chk,
                )
                stale_sections = compute_stale_sections(
                    run_row.result_json if run_row and isinstance(run_row.result_json, dict) else None,
                    bpde_overrides=_bpde_overrides_get,
                    run_created_at=(run_row.created_at.isoformat() if (run_row and run_row.created_at) else None),
                )
            except Exception:
                db_sync_suggestions = []
                stale_sections = []
            if post_mortem_eligible:
                buyer_nm = (
                    getattr(t_ep.buyer, "official_name", None)
                    if getattr(t_ep, "buyer", None)
                    else "Administration publique"
                ) or "Administration publique"
                pricing_ovr = None
                try:
                    from src.models.preparation import TenderPreparation

                    pr = (
                        await session.execute(
                            select(TenderPreparation).where(
                                TenderPreparation.tenant_id == tenant_id,
                                TenderPreparation.portal_id == portal_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if pr and isinstance(pr.analysis_meta, dict):
                        pricing_ovr = pr.analysis_meta.get("pricing_override")
                except Exception:
                    pricing_ovr = None
                sim_d: Dict[str, Any] = {}
                try:
                    sim_d = await AwardSimilarityEngine.find_similar_awards(
                        session=session, tender=t_ep, min_similarity=30.0, limit=12
                    )
                except Exception:
                    sim_d = {}
                pm_c = await build_post_mortem_context_from_db(
                    session,
                    t_ep,
                    ao_detail=ao_det,
                    buyer_name=buyer_nm,
                    similarity_data=sim_d,
                    episode_data=procurement_episode,
                    pricing_override=pricing_ovr,
                )
                post_mortem_economics = compute_post_mortem_economics(pm_c).model_dump()
    except Exception:
        procurement_episode = procurement_episode or None

    if not run_row:
        return {
            "available": False,
            "portal_id": portal_id,
            "report": None,
            "requested_mode": req_mode or None,
            "evidence_overrides": evidence,
            "procurement_episode": procurement_episode,
            "is_post_mortem_eligible": post_mortem_eligible,
            "is_closed_pending_award": closed_pending_award,
            "post_mortem_economics": post_mortem_economics,
            "prebid_corridor": prebid_corridor,
            "pricing_limits": pricing_limits,
            "db_sync_suggestions": db_sync_suggestions,
            "stale_sections": stale_sections,
        }
    bpde_auto_eligible = False
    try:
        from src.engine.v3.bpde_vision import needs_auto_bpde_reprice, needs_auto_bpde_vision
        _zp_el = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
        _src_el = str(getattr(t_ep, "source_type", "ao") or "ao") if 't_ep' in locals() and t_ep is not None else "ao"
        if run_row and _src_el.lower() == "ao" and _zp_el.exists():
            _zip_sig_el = f"{_zp_el.stat().st_size}:{int(_zp_el.stat().st_mtime)}"
            _am_el = (_pr_get.analysis_meta or {}) if ('_pr_get' in locals() and _pr_get and isinstance(_pr_get.analysis_meta, dict)) else {}
            _prev_auto_el = _am_el.get("bpde_auto_meta") if isinstance(_am_el.get("bpde_auto_meta"), dict) else {}
            if _prev_auto_el.get("zip_sig") != _zip_sig_el:
                bpde_auto_eligible = bool(
                    needs_auto_bpde_vision(pricing_limits, source_type=_src_el)
                    or needs_auto_bpde_reprice(pricing_limits, source_type=_src_el)
                )
    except Exception:
        bpde_auto_eligible = False

    # Enrich documentation register dynamically with 3-tier classification, accurate guides, templates & live Vault status
    _report_out = dict(run_row.result_json) if isinstance(run_row.result_json, dict) else run_row.result_json
    if isinstance(_report_out, dict) and isinstance(_report_out.get("documentation"), dict):
        try:
            from src.api.routes.documents_hub import allowed_sensitivities_for_user
            from src.engine.compliance.registry_matcher import enrich_documentation_register_with_tiers
            _vault_rows = await _load_vault_docs_summary(session, tenant_id, portal_id=int(portal_id))
            _report_out["documentation"] = enrich_documentation_register_with_tiers(
                _report_out.get("documentation"),
                portal_id=int(portal_id),
                vault_docs=_vault_rows,
                allowed_sensitivities=allowed_sensitivities_for_user(user),
            )
        except Exception as _rm_exc:
            logger.debug("Documentation tier enrichment skipped for #%s: %s", portal_id, _rm_exc)

    return {
        "available": True,
        "portal_id": portal_id,
        "run_id": str(run_row.id),
        "model": run_row.model,
        "schema_version": run_row.schema_version,
        "publication_status": getattr(run_row, "publication_status", "DRAFT"),
        "verification_status": getattr(run_row, "verification_status", "CURRENT"),
        "gate_results": getattr(run_row, "gate_results_json", None),
        "request_spans": ((getattr(run_row, "stage_metrics", None) or {}).get("request_spans") if isinstance(getattr(run_row, "stage_metrics", None), dict) else None),
        "snapshot_sha256": getattr(run_row, "snapshot_sha256", None),
        "analysis_mode": (run_row.result_json or {}).get("analysis_mode") or "pre_bid",
        "requested_mode": req_mode or None,
        "created_at": run_row.created_at.isoformat() if run_row.created_at else None,
        "report": _report_out,
        "evidence_overrides": evidence,
        "procurement_episode": procurement_episode,
        "is_post_mortem_eligible": post_mortem_eligible,
        "is_closed_pending_award": closed_pending_award,
        "post_mortem_economics": post_mortem_economics,
        "prebid_corridor": prebid_corridor,
        "pricing_limits": pricing_limits,
        "db_sync_suggestions": db_sync_suggestions,
        "stale_sections": stale_sections,
        "bpde_auto_eligible": bpde_auto_eligible,
    }


@router.patch("/api/tenders/{portal_id}/ai-v3/documents/{document_id}")
@router.patch("/api/ao/{portal_id}/ai-v3/documents/{document_id}")
async def patch_ai_v3_document_evidence(
    portal_id: int,
    document_id: str,
    payload: EvidenceDocumentPatchRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Update document evidence status and re-run Stage 3/4 deterministically (0 LLM calls, 0 quota)."""
    tenant_id = _resolve_tenant_uuid(user)
    clean_doc_id = document_id.strip()[:64]
    if not clean_doc_id:
        raise HTTPException(status_code=400, detail="Identifiant de document invalide.")
    safe_file_path = _sanitize_evidence_file_path(payload.file_path)

    stmt_doc = select(OfferEvidenceDocument).where(
        OfferEvidenceDocument.tenant_id == tenant_id,
        OfferEvidenceDocument.portal_id == portal_id,
        OfferEvidenceDocument.document_id == clean_doc_id,
    )
    doc_row = (await session.execute(stmt_doc)).scalar_one_or_none()
    if doc_row is None:
        doc_row = OfferEvidenceDocument(
            tenant_id=tenant_id,
            portal_id=portal_id,
            document_id=clean_doc_id,
            document_name=payload.document_name or clean_doc_id,
            category=payload.category or "submission",
            requirement_status=payload.requirement_status or "UNKNOWN",
            evidence_status=payload.evidence_status,
            issuer=payload.issuer,
            ref_number=payload.ref_number,
            issued_at=payload.issued_at,
            expires_at=payload.expires_at,
            file_path=safe_file_path,
            verified_by_email=user.email,
            notes=payload.notes,
        )
        session.add(doc_row)
    else:
        if payload.document_name is not None:
            doc_row.document_name = payload.document_name
        if payload.category is not None:
            doc_row.category = payload.category
        if payload.requirement_status is not None:
            doc_row.requirement_status = payload.requirement_status
        doc_row.evidence_status = payload.evidence_status
        if payload.issuer is not None:
            doc_row.issuer = payload.issuer
        if payload.ref_number is not None:
            doc_row.ref_number = payload.ref_number
        if payload.issued_at is not None:
            doc_row.issued_at = payload.issued_at
        if payload.expires_at is not None:
            doc_row.expires_at = payload.expires_at
        if payload.file_path is not None:
            doc_row.file_path = safe_file_path
        if payload.notes is not None:
            doc_row.notes = payload.notes
        doc_row.verified_by_email = user.email

    await session.flush()

    # Re-run deterministic Stage 3 + Stage 4 using cached Stage 1/2 outputs (0 LLM cost)
    stmt_run = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == tenant_id,
            AiAnalysisRun.portal_id == portal_id,
            AiAnalysisRun.status == "ok",
            AiAnalysisRun.schema_version == "3.0",
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(1)
    )
    latest_run = (await session.execute(stmt_run)).scalar_one_or_none()
    reassessed = False
    new_report = None
    if latest_run and isinstance(latest_run.stage_metrics, dict) and latest_run.stage_metrics.get("cached_outputs"):
        cached_out = latest_run.stage_metrics["cached_outputs"]
        t_stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
            .where(Tender.portal_id == portal_id)
        )
        t = (await session.execute(t_stmt)).scalar_one_or_none()
        if t is not None:
            cfg = await load_ai_runtime_config(session)
            evidence_overrides = await _load_evidence_overrides(session, tenant_id, portal_id)
            source_type = (getattr(t, "source_type", None) or "bdc").lower()
            buyer_name = (getattr(t.buyer, "official_name", None) if getattr(t, "buyer", None) else None) or "Administration publique"
            prev_rj = latest_run.result_json if isinstance(latest_run.result_json, dict) else {}
            prev_gc = prev_rj.get("grounded_cost")
            prev_pl = prev_rj.get("pricing_limits")
            prev_comp = prev_rj.get("competition")
            ao_det_ra = (
                await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))
            ).scalar_one_or_none()
            bpde_ov_ra: List[Dict[str, Any]] = []
            try:
                from src.models.preparation import TenderPreparation as _TPRa
                _pr_ra = (
                    await session.execute(
                        select(_TPRa).where(_TPRa.tenant_id == tenant_id, _TPRa.portal_id == portal_id)
                    )
                ).scalar_one_or_none()
                if _pr_ra and isinstance(_pr_ra.analysis_meta, dict):
                    bpde_ov_ra = [x for x in (_pr_ra.analysis_meta.get("bpde_overrides") or []) if isinstance(x, dict)]
            except Exception:
                bpde_ov_ra = []

            built = build_v3_from_stage_outputs(
                tender=t,
                source_type=source_type,
                buyer_name=buyer_name,
                dce_bundle=None,
                similarity_data=None,
                profile_name=cached_out.get("profile_name"),
                stage1_parsed=cached_out.get("stage1") or {},
                stage2_parsed=cached_out.get("stage2") or {},
                config=cfg,
                model_info={
                    "stage1": (latest_run.stage_metrics.get("stage1") or {}).get("model"),
                    "stage2": (latest_run.stage_metrics.get("stage2") or {}).get("model"),
                },
                target_margin_pct=float(cached_out.get("target_margin_pct") or 25.0),
                evidence_overrides=evidence_overrides,
            )
            new_report = built["report"]
            if isinstance(prev_gc, dict) and prev_gc:
                new_report["grounded_cost"] = prev_gc
            if isinstance(prev_comp, dict) and prev_comp and not (new_report.get("competition") or {}).get("historical_win_price_comparables"):
                new_report["competition"] = prev_comp
            # Re-apply deterministic pricing_limits + bpde_overrides + full cross-section reconciliation
            try:
                from src.engine.v3.pricing_limits import (
                    compute_pricing_limits,
                    sync_commercial_analysis_from_bpde,
                    sync_grounded_cost_from_bpde,
                )
                from src.engine.v3.reconcile import reconcile_v3_report

                _tp_ra = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
                _dce_ra = _tp_ra.read_text(encoding="utf-8", errors="ignore") if _tp_ra.exists() else ""
                _pl_ra = compute_pricing_limits(
                    source_type=source_type,
                    title=str(getattr(t, "title", None) or ""),
                    main_category=str(getattr(t, "main_category", None) or ""),
                    ao_detail=ao_det_ra,
                    dce_text=_dce_ra,
                    llm_evidence=(cached_out.get("stage1") or {}).get("pricing_limits_evidence"),
                    bpde_overrides=bpde_ov_ra or None,
                    grounded_cost=prev_gc,
                    is_closed_pending_award=(str(getattr(t, "status", None) or "").lower() in ("closed", "cloture")),
                    deadline_at=getattr(t, "deadline_at", None),
                    published_at=getattr(t, "published_at", None),
                )
                if isinstance(prev_pl, dict) and not bpde_ov_ra and not _dce_ra:
                    _pl_ra = prev_pl
                new_report["pricing_limits"] = _pl_ra
                if (_pl_ra.get("bpde_cost_rollup") or {}).get("complete"):
                    new_report["commercial_analysis"] = sync_commercial_analysis_from_bpde(
                        new_report.get("commercial_analysis"), _pl_ra
                    )
                    new_report["grounded_cost"] = sync_grounded_cost_from_bpde(
                        new_report.get("grounded_cost"), _pl_ra
                    )
                new_report = reconcile_v3_report(new_report, _pl_ra)
            except Exception as _ra_exc:
                logger.warning("Reassess reconciliation skipped for #%s: %s", portal_id, _ra_exc)
            latest_run.result_json = new_report
            latest_run.result_summary = built["brief_markdown"]
            with use_tenant_context(user.tenant_id):
                save_ao_brief(
                    portal_id=portal_id,
                    decision=_verdict_for_brief((new_report.get("decision") or {}).get("verdict")),
                    summary=built["brief_markdown"],
                    updated_by=f"reassess:{user.email}",
                )
            reassessed = True

    # Bidirectional sync: mirror evidence status into TenderPreparation.checklist when a prep record exists
    try:
        from src.models.preparation import TenderPreparation
        prep_row = (
            await session.execute(
                select(TenderPreparation).where(
                    TenderPreparation.tenant_id == tenant_id,
                    TenderPreparation.portal_id == int(portal_id),
                )
            )
        ).scalar_one_or_none()
        if prep_row is not None:
            cl = list(prep_row.checklist or [])
            is_done = doc_row.evidence_status == "PROVIDED_AND_VALID"
            updated_cl = False
            doc_name_low = (doc_row.document_name or "").strip().lower()
            for item in cl:
                if not isinstance(item, dict):
                    continue
                if item.get("document_id") == clean_doc_id or (
                    doc_name_low and str(item.get("label") or "").strip().lower() == doc_name_low
                ):
                    item["done"] = is_done
                    item["status"] = "ready" if is_done else "todo"
                    item["evidence_status"] = doc_row.evidence_status
                    updated_cl = True
            if updated_cl:
                prep_row.checklist = cl
                flag_modified(prep_row, "checklist")
    except Exception as _sync_exc:
        logger.debug("Checklist bidirectional sync skipped for #%s: %s", portal_id, _sync_exc)

    await session.commit()
    if isinstance(new_report, dict) and isinstance(new_report.get("documentation"), dict):
        try:
            from src.api.routes.documents_hub import allowed_sensitivities_for_user
            from src.engine.compliance.registry_matcher import enrich_documentation_register_with_tiers
            _v_ra = await _load_vault_docs_summary(session, tenant_id, portal_id=int(portal_id))
            new_report = dict(new_report)
            new_report["documentation"] = enrich_documentation_register_with_tiers(
                new_report.get("documentation"),
                portal_id=int(portal_id),
                vault_docs=_v_ra,
                allowed_sensitivities=allowed_sensitivities_for_user(user),
            )
        except Exception:
            pass
    return {
        "success": True,
        "portal_id": portal_id,
        "document_id": clean_doc_id,
        "evidence_status": doc_row.evidence_status,
        "llm_calls": 0,
        "quota_used": 0,
        "reassessed": reassessed,
        "report": new_report,
    }


@router.get("/api/tenders/{portal_id}/ai-v3/manual-prompt")
@router.get("/api/ao/{portal_id}/ai-v3/manual-prompt")
async def get_ai_v3_manual_prompt(
    portal_id: int,
    profile_name: Optional[str] = Query(default=None),
    target_margin_pct: float = Query(default=25.0, ge=0.0, le=100.0),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Build Stage 0 facts block + Master Prompt v3.0 for manual external AI execution."""
    t_stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    t = (await session.execute(t_stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    cfg = await load_ai_runtime_config(session)
    source_type = (getattr(t, "source_type", None) or "bdc").lower()
    ao_detail = None
    if source_type == "ao":
        ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
    buyer_name = (getattr(t.buyer, "official_name", None) if getattr(t, "buyer", None) else None) or "Administration publique"

    resolved_profile_id = profile_name or getattr(user, "default_profile", None)
    if resolved_profile_id and not user_can_access_profile(user, resolved_profile_id):
        resolved_profile_id = getattr(user, "default_profile", None)
    active_profile = None
    if resolved_profile_id and resolved_profile_id not in ("all", "*"):
        try:
            active_profile = load_profile(resolved_profile_id)
        except FileNotFoundError:
            active_profile = None

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    if source_type != "ao":
        await _ensure_bdc_zip_cached(t, zip_path, session)
    input_budget = int(cfg.get("ao_input_chars" if source_type == "ao" else "bdc_input_chars") or 12000)
    dce_bundle = await asyncio.to_thread(
        extract_dce_texts_for_prompt, zip_path, max_chars=max(4000, input_budget), source_type=source_type
    )
    similarity_data: Dict[str, Any] = {}
    try:
        similarity_data = await AwardSimilarityEngine.find_similar_awards(
            session=session, tender=t, min_similarity=30.0, limit=5
        )
    except Exception:
        similarity_data = {}

    tender_snapshot = {
        "portal_id": portal_id,
        "source_type": source_type,
        "title": getattr(t, "title", "") or "",
        "prestation_type": getattr(t, "prestation_type", "") or "",
        "line_items": [
            {
                "designation": getattr(it, "designation", ""),
                "technical_specs": getattr(it, "technical_specs", ""),
                "warranty_required": getattr(it, "warranty_required", None),
            }
            for it in (getattr(t, "line_items", None) or [])
        ],
    }
    cps_findings = CPSDeterministicExtractor.extract_multi_file_findings(tender_snapshot, zip_path=zip_path)

    facts_payload = build_manual_v3_context_block(
        tender=t,
        source_type=source_type,
        buyer_name=buyer_name,
        ao_detail=ao_detail,
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        cps_findings=cps_findings,
        profile=active_profile,
        target_margin_pct=target_margin_pct,
        tjm_mad=float(cfg.get("tjm_mad") or 1500.0),
        max_dce_chars=max(8000, input_budget),
    )
    prompt = build_manual_v3_prompt(facts_payload)
    return {
        "success": True,
        "portal_id": portal_id,
        "engine_version": "v3",
        "prompt": prompt,
        "facts_length": len(facts_payload),
        "prompt_length": len(prompt),
    }


@router.post("/api/admin/ai-v3/compare/{portal_id}")
async def admin_compare_v2_vs_v3(
    portal_id: int,
    payload: AiAutoRunRequest = AiAutoRunRequest(),
    session: AsyncSession = Depends(get_db_session),
    _admin: User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """Platform-admin benchmark: run v2 and v3 side-by-side on one offer and return diff summary."""
    t_stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    t = (await session.execute(t_stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    cfg = await load_ai_runtime_config(session)
    source_type = (getattr(t, "source_type", None) or "bdc").lower()
    ao_detail = None
    if source_type == "ao":
        ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
    buyer_name = (getattr(t.buyer, "official_name", None) if getattr(t, "buyer", None) else None) or "Administration publique"

    active_profile = None
    if payload.profile_name and payload.profile_name not in ("all", "*"):
        try:
            active_profile = load_profile(payload.profile_name)
        except FileNotFoundError:
            active_profile = None

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    if source_type != "ao":
        await _ensure_bdc_zip_cached(t, zip_path, session)
    input_budget = int(cfg.get("ao_input_chars" if source_type == "ao" else "bdc_input_chars") or 12000)
    dce_bundle = await asyncio.to_thread(
        extract_dce_texts_for_prompt, zip_path, max_chars=max(4000, input_budget), source_type=source_type
    )
    similarity_data: Dict[str, Any] = {}
    try:
        similarity_data = await AwardSimilarityEngine.find_similar_awards(
            session=session, tender=t, min_similarity=30.0, limit=5
        )
    except Exception:
        similarity_data = {}

    user_payload, _ = build_api_analysis_payload(
        tender=t,
        source_type=source_type,
        ao_detail=ao_detail,
        buyer_name=buyer_name,
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile=active_profile,
        target_margin_pct=payload.target_margin_pct,
        max_input_chars=input_budget,
    )
    est_mad = getattr(ao_detail, "estimation_mad", None) if ao_detail is not None else None
    v2_model = select_model(source_type, float(est_mad) if est_mad is not None else None, cfg)
    v2_res = await run_gemini_analysis(
        user_payload=user_payload,
        model=v2_model,
        fallback_model=str(cfg.get("fallback_model") or "") or None,
        config=cfg,
    )
    v2_econ = compute_deterministic_economics(
        v2_res["parsed"],
        config=cfg,
        tender=t,
        days_left=_compute_days_left(getattr(t, "deadline_at", None)),
        target_margin_pct=payload.target_margin_pct,
    )
    v3_res = await run_v3_analysis_pipeline(
        tender=t,
        source_type=source_type,
        ao_detail=ao_detail,
        buyer_name=buyer_name,
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile=active_profile,
        target_margin_pct=payload.target_margin_pct,
        config=cfg,
    )
    r3 = v3_res["report"]
    dec3 = r3.get("decision") or {}
    docs3 = r3.get("documentation") or {}
    all_docs3 = (
        list(docs3.get("submission_documents") or [])
        + list(docs3.get("conditional_eligibility_documents") or [])
        + list(docs3.get("after_award_documents") or [])
        + list(docs3.get("delivery_acceptance_payment_documents") or [])
        + list(docs3.get("internal_pre_sales_documents") or [])
    )
    return {
        "portal_id": portal_id,
        "v2": {
            "model": v2_res["model"],
            "verdict": v2_econ.get("verdict") or v2_res["parsed"].get("verdict"),
            "cost_usd": v2_res["cost_usd"],
            "input_tokens": v2_res["input_tokens"],
            "output_tokens": v2_res["output_tokens"],
            "latency_ms": v2_res["latency_ms"],
        },
        "v3": {
            "model": v3_res["model"],
            "verdict": dec3.get("verdict"),
            "confidence": dec3.get("confidence"),
            "sections_count": len(((r3.get("full_report") or {}).get("sections") or [])),
            "documents_count": len(all_docs3),
            "risks_count": len(r3.get("risk_register") or []),
            "cost_usd": v3_res["cost_usd"],
            "input_tokens": v3_res["input_tokens"],
            "output_tokens": v3_res["output_tokens"],
            "latency_ms": v3_res["latency_ms"],
            "stage_metrics": v3_res.get("stage_metrics"),
        },
    }


class CostScenarioItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=80)
    preset_code: Optional[str] = Field(default=None, max_length=40)
    params: Dict[str, Any] = Field(default_factory=dict)


class CostScenariosUpdateRequest(BaseModel):
    scenarios: List[CostScenarioItem] = Field(default_factory=list, max_length=6)


class TjmGridUpdateRequest(BaseModel):
    junior: float = Field(..., ge=100.0, le=10000.0)
    confirmed: float = Field(..., ge=100.0, le=15000.0)
    senior: float = Field(..., ge=100.0, le=20000.0)
    lead: float = Field(..., ge=100.0, le=25000.0)


@router.get("/api/tenders/{portal_id}/cost-scenarios")
@router.get("/api/ao/{portal_id}/cost-scenarios")
async def get_cost_scenarios(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Load persisted user cost simulator scenarios (zero migration, stored in analysis_meta)."""
    from src.models.preparation import TenderPreparation

    tenant_id = _resolve_tenant_uuid(user)
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == portal_id,
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if (prep and isinstance(prep.analysis_meta, dict)) else {}
    return {
        "portal_id": int(portal_id),
        "scenarios": list(meta.get("cost_scenarios") or []),
    }


@router.put("/api/tenders/{portal_id}/cost-scenarios")
@router.put("/api/ao/{portal_id}/cost-scenarios")
async def save_cost_scenarios(
    portal_id: int,
    payload: CostScenariosUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Persist up to 6 named parameter-diff scenarios in TenderPreparation.analysis_meta."""
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation

    tenant_id = _resolve_tenant_uuid(user)
    clean = [s.model_dump() for s in payload.scenarios[:6]]
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == portal_id,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        prep = TenderPreparation(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            analysis_meta={"cost_scenarios": clean},
        )
        session.add(prep)
    else:
        meta = dict(prep.analysis_meta or {})
        meta["cost_scenarios"] = clean
        prep.analysis_meta = meta
        flag_modified(prep, "analysis_meta")
    await session.commit()
    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            event_type="price_simulated",
            label=f"Scénario(s) prix mis à jour ({len(clean)} enregistré{'s' if len(clean) > 1 else ''})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            meta={"scenarios_count": len(clean)},
            dedupe_seconds=60,
            commit=True,
        )
    except Exception:
        pass
    return {
        "success": True,
        "portal_id": int(portal_id),
        "scenarios": clean,
    }


@router.put("/api/ai/tjm-grid")
async def update_default_tjm_grid(
    payload: TjmGridUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Save the Moroccan PME internal TJM grid as default for future WBS analyses."""
    grid = {
        "junior": round(float(payload.junior), 2),
        "confirmed": round(float(payload.confirmed), 2),
        "senior": round(float(payload.senior), 2),
        "lead": round(float(payload.lead), 2),
    }
    await save_ai_runtime_config(session, {"tjm_grid_ht": grid}, updated_by_email=user.email)
    return {"success": True, "tjm_grid_ht": grid}


class BpdeVisionVerifyRequest(BaseModel):
    pages: Optional[str] = Field(default=None, description="Optional page spec, e.g. '10,11' or '10-12'")
    filename_hint: Optional[str] = None


class BpdeOverrideItem(BaseModel):
    ref: str
    designation: Optional[str] = None
    unit: Optional[str] = None
    qty: Optional[float] = None
    pu_ht: Optional[float] = None
    pu_source: Optional[str] = None
    page: Optional[int] = None
    source: str = "manual_user"
    note: Optional[str] = None


class BpdeOverridesSaveRequest(BaseModel):
    items: List[BpdeOverrideItem] = Field(default_factory=list)
    replace_all: bool = False


@router.post("/api/tenders/{portal_id}/bpde/vision-verify")
async def verify_bpde_with_vision(
    portal_id: int,
    payload: BpdeVisionVerifyRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """On-demand surgical Gemini Vision check on targeted BPDE PDF pages (preview/diff only, no DB write)."""
    from src.engine.v3.bpde_vision import (
        build_bpde_diff,
        detect_bpde_pages,
        extract_bpde_via_gemini_vision,
        get_pdf_page_count,
        parse_pages_spec,
        pick_bpde_pdf_from_zip,
        render_pdf_pages_png,
    )
    from src.engine.v3.pricing_limits import compute_pricing_limits

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
    if not zip_path.exists():
        return {
            "success": False,
            "reason": "no_zip",
            "detail": "Archive DCE (.ZIP) introuvable sur le serveur. Importez le DCE avant la vérification Vision IA.",
        }
    try:
        pdf_name, pdf_bytes = await asyncio.to_thread(
            pick_bpde_pdf_from_zip, zip_path, payload.filename_hint
        )
        total_pages = await asyncio.to_thread(get_pdf_page_count, pdf_bytes)
        txt_path = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
        ocr_txt = txt_path.read_text(encoding="utf-8", errors="ignore") if txt_path.exists() else ""

        pages = parse_pages_spec(payload.pages, total_pages)
        if not pages:
            pages = await asyncio.to_thread(detect_bpde_pages, pdf_bytes, ocr_text=ocr_txt, max_pages=4)
        if not pages:
            return {
                "success": False,
                "reason": "pages_not_found",
                "pdf_file": pdf_name,
                "total_pages": total_pages,
                "detail": (
                    f"Pages BPDE non détectées automatiquement dans « {pdf_name} » ({total_pages} pages). "
                    "Indiquez les numéros de pages exacts (ex. 10,11)."
                ),
            }
        page_images = await asyncio.to_thread(render_pdf_pages_png, pdf_bytes, pages, dpi=180)
        cfg = await load_ai_runtime_config(session)
        vision_res = await extract_bpde_via_gemini_vision(
            page_images=page_images,
            model=str(cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-2.5-flash-lite"),
            config=cfg,
            timeout_s=int(cfg.get("timeout_s") or 45),
        )
    except Exception as exc:
        logger.exception("BPDE Vision verify failed for #%s: %s", portal_id, exc)
        return {
            "success": False,
            "reason": "vision_error",
            "detail": f"Vérification Vision IA indisponible : {type(exc).__name__}.",
        }

    # Compare against current pricing_limits.bpde_lines (if saved) or deterministic regex extraction
    tenant_id = user.tenant_id
    run_row = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == int(portal_id),
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.schema_version == "3.0",
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    current_lines: List[Dict[str, Any]] = []
    if run_row and isinstance(run_row.result_json, dict):
        current_lines = list(((run_row.result_json.get("pricing_limits") or {}).get("bpde_lines")) or [])
    if not current_lines:
        pl_tmp = compute_pricing_limits(source_type="ao", dce_text=ocr_txt)
        current_lines = list(pl_tmp.get("bpde_lines") or [])

    diff = build_bpde_diff(current_lines, vision_res.get("rows") or [])
    return {
        "success": True,
        "portal_id": int(portal_id),
        "pdf_file": pdf_name,
        "total_pages": total_pages,
        "pages_scanned": vision_res.get("pages_scanned") or pages,
        "rows": vision_res.get("rows") or [],
        "diff": diff,
        "model": vision_res.get("model"),
        "cost_usd": vision_res.get("cost_usd"),
        "latency_ms": vision_res.get("latency_ms"),
    }


async def _resolve_base_bpde_lines_for_tender(
    session: AsyncSession,
    tenant_id: Any,
    portal_id: int,
    latest_run: Optional[AiAnalysisRun] = None,
    *,
    for_restore: bool = False,
) -> Tuple[List[Dict[str, Any]], str]:
    """Return the richest intact baseline BPDE lines across AI runs and DB line_items.

    Prevents a 1-line manual override from wiping out the remaining articles when
    regex extraction from `extracted/{portal_id}.txt` returns fewer rows.
    """
    import re as _re
    from src.models.tender import LineItem

    best_lines: List[Dict[str, Any]] = []
    best_source = "NONE"

    # 1) Check current + up to 6 recent ok v3 runs for the richest bpde_lines list
    try:
        run_rows = (
            await session.execute(
                select(AiAnalysisRun.result_json)
                .where(
                    AiAnalysisRun.tenant_id == tenant_id,
                    AiAnalysisRun.portal_id == int(portal_id),
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.schema_version == "3.0",
                )
                .order_by(desc(AiAnalysisRun.created_at))
                .limit(6)
            )
        ).scalars().all()
    except Exception:
        run_rows = []
    if latest_run is not None and isinstance(latest_run.result_json, dict):
        run_rows = [latest_run.result_json] + list(run_rows)

    for rj in run_rows:
        if not isinstance(rj, dict):
            continue
        pl = rj.get("pricing_limits") if isinstance(rj.get("pricing_limits"), dict) else {}
        cand = [dict(x) for x in (pl.get("bpde_lines") or []) if isinstance(x, dict)]
        if len(cand) > len(best_lines):
            best_lines = cand
            best_source = "AI_RUN"

    # 2) Check authoritative PostgreSQL line_items table (scraped directly from portal)
    try:
        li_rows = (
            await session.execute(
                select(LineItem)
                .where(LineItem.tender_id == int(portal_id))
                .order_by(LineItem.item_order)
            )
        ).scalars().all()
    except Exception:
        li_rows = []

    if li_rows and len(li_rows) >= len(best_lines):
        from src.engine.v3.pricing_limits import is_synthetic_ao_placeholder_line_items
        from src.models.tender import Tender as _TenderModel

        _t_meta = (
            await session.execute(
                select(_TenderModel.source_type, _TenderModel.title).where(_TenderModel.portal_id == int(portal_id))
            )
        ).first()
        _st_val = str(_t_meta[0] if _t_meta else "bdc")
        _tt_val = str(_t_meta[1] if _t_meta else "")
        if not is_synthetic_ao_placeholder_line_items(li_rows, source_type=_st_val, title=_tt_val):
            db_lines: List[Dict[str, Any]] = []
            for li in li_rows:
                des = str(getattr(li, "designation", "") or "").strip()
                m_ref = _re.search(r"r[ée]f[ée]rence\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9\s/\-]{1,24})", des, _re.IGNORECASE)
                ref_val = _re.sub(r"\s+", " ", m_ref.group(1)).strip() if m_ref else f"L{getattr(li, 'item_order', len(db_lines) + 1)}"
                qty_raw = getattr(li, "quantity", None)
                unit_raw = str(getattr(li, "unit", "") or "").strip() or None
                db_lines.append({
                    "ref": ref_val[:40],
                    "designation": des[:160],
                    "unit": unit_raw,
                    "qty": float(qty_raw) if qty_raw is not None else None,
                    "qty_ocr_status": "ok",
                })
            if len(db_lines) > len(best_lines) or best_source == "NONE":
                best_lines = db_lines
                best_source = "DB_LINE_ITEMS"

    if for_restore and best_lines:
        cleaned: List[Dict[str, Any]] = []
        for row in best_lines:
            c = {
                "ref": row.get("ref"),
                "designation": row.get("designation") or "",
                "unit": row.get("unit"),
                "qty": row.get("qty"),
                "qty_ocr_status": "ok" if row.get("qty") is not None else (row.get("qty_ocr_status") or "missing_verify_pdf"),
            }
            if row.get("page") is not None:
                c["page"] = row.get("page")
            cleaned.append(c)
        best_lines = cleaned

    return best_lines, best_source


@router.post("/api/tenders/{portal_id}/bpde/restore")
async def restore_initial_bpde(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Restore ALL initial BPDE articles & numbers from DB line_items / intact AI runs (0 LLM calls).

    Backs up previous `bpde_overrides` under `analysis_meta['bpde_overrides_backup']` before clearing them.
    """
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation
    from src.engine.v3.pricing_limits import compute_pricing_limits
    from src.engine.v3.reconcile import reconcile_v3_report

    tenant_id = user.tenant_id
    t = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail="Appel d'offres introuvable.")
    ao_det = (await session.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))).scalar_one_or_none()
    latest_run = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == int(portal_id),
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.schema_version == "3.0",
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()

    restored_lines, restore_source = await _resolve_base_bpde_lines_for_tender(
        session, tenant_id, int(portal_id), latest_run, for_restore=True
    )

    if prep is not None:
        meta = dict(prep.analysis_meta or {})
        old_ov = meta.get("bpde_overrides")
        if old_ov:
            meta["bpde_overrides_backup"] = {
                "backed_up_at": datetime.now(timezone.utc).isoformat(),
                "backed_up_by": user.email,
                "items": old_ov,
            }
        meta["bpde_overrides"] = []
        prep.analysis_meta = meta
        prep.updated_by = f"bpde_restore:{user.email}"
        flag_modified(prep, "analysis_meta")

    txt_p = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
    dce_t = txt_p.read_text(encoding="utf-8", errors="ignore") if txt_p.exists() else ""
    base_gc = (latest_run.result_json or {}).get("grounded_cost") if (latest_run and isinstance(latest_run.result_json, dict)) else None
    new_pl = compute_pricing_limits(
        source_type=str(getattr(t, "source_type", "ao") or "ao"),
        title=str(getattr(t, "title", None) or ""),
        main_category=str(getattr(t, "main_category", None) or ""),
        ao_detail=ao_det,
        dce_text=dce_t,
        llm_evidence={"bpde_lines": restored_lines} if restored_lines else None,
        bpde_overrides=None,
        grounded_cost=base_gc,
        deadline_at=getattr(t, "deadline_at", None),
        published_at=getattr(t, "published_at", None),
        target_margin_pct=(((latest_run.result_json or {}).get("commercial_analysis") or {}).get("recommended_price") or {}).get("margin_pct") if (latest_run and isinstance(latest_run.result_json, dict)) else None,
    )

    reconciled_report = None
    updated_ca = None
    if latest_run is not None and isinstance(latest_run.result_json, dict):
        rj = dict(latest_run.result_json)
        rj["pricing_limits"] = new_pl
        rj = reconcile_v3_report(rj, new_pl)
        reconciled_report = rj
        updated_ca = rj.get("commercial_analysis")
        latest_run.result_json = rj
        flag_modified(latest_run, "result_json")

    await session.commit()
    try:
        from src.services.workspace_activity import record_workspace_event
        restored_n = len(new_pl.get("bpde_lines") or [])
        await record_workspace_event(
            session,
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            event_type="bpde_restored",
            label=f"BPDE initial restauré ({restored_n} ligne{'s' if restored_n > 1 else ''})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            meta={"restored_count": restored_n},
            commit=True,
        )
    except Exception:
        pass
    try:
        from src.api.routes.feed import _bump_pricing_epoch
        await _bump_pricing_epoch(int(portal_id))
    except Exception:
        pass
    return {
        "success": True,
        "portal_id": int(portal_id),
        "restored_count": len(new_pl.get("bpde_lines") or []),
        "restore_source": restore_source,
        "pricing_limits": new_pl,
        "report": reconciled_report,
        "commercial_analysis": updated_ca,
    }


@router.post("/api/tenders/{portal_id}/bpde/overrides")
async def save_bpde_overrides(
    portal_id: int,
    payload: BpdeOverridesSaveRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Persist verified Vision/manual BPDE corrections into analysis_meta, pricing_limits, and RAG dce_chunks."""
    import hashlib
    import re as _re
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation
    from src.engine.v3.pricing_limits import (
        compute_pricing_limits,
        sync_commercial_analysis_from_bpde,
        sync_grounded_cost_from_bpde,
    )
    from src.engine.v3.reconcile import reconcile_v3_report

    tenant_id = user.tenant_id
    now_iso = datetime.now(timezone.utc).isoformat()

    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    existing = [] if payload.replace_all else [x for x in (meta.get("bpde_overrides") or []) if isinstance(x, dict)]

    def _nref(v: Any) -> str:
        return _re.sub(r"[^A-Z0-9]", "", str(v or "").upper())

    def _ndes(v: Any) -> str:
        return _re.sub(r"[^a-z0-9]", "", str(v or "").lower())[:28]

    def _okey(ref_v: Any, des_v: Any) -> Tuple[str, str]:
        return (_nref(ref_v), _ndes(des_v))

    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    ref_only_idx: Dict[str, List[Tuple[str, str]]] = {}
    for x in existing:
        if not x.get("ref"):
            continue
        k = _okey(x.get("ref"), x.get("designation"))
        by_key[k] = dict(x)
        ref_only_idx.setdefault(k[0], []).append(k)
    for it in payload.items:
        ref_clean = str(it.ref or "").strip()[:40]
        if not ref_clean:
            continue
        des_clean = str(it.designation or "").strip()[:160]
        src = "vision_ai" if "vision" in (it.source or "").lower() else "manual_user"
        k = _okey(ref_clean, des_clean)
        if k in by_key:
            prev_k = k
        elif len(ref_only_idx.get(k[0], [])) == 1 and (not k[1] or not ref_only_idx[k[0]][0][1]):
            prev_k = ref_only_idx[k[0]][0]
        else:
            prev_k = k
        prev = by_key.get(prev_k, {})
        eff_pu = float(it.pu_ht) if it.pu_ht is not None else prev.get("pu_ht")
        eff_pu_src = (
            (it.pu_source or "manual_quote")
            if it.pu_ht is not None
            else prev.get("pu_source")
        )
        entry: Dict[str, Any] = {
            "ref": ref_clean,
            "designation": des_clean or prev.get("designation", ""),
            "unit": str(it.unit or "").strip()[:32] or prev.get("unit"),
            "qty": float(it.qty) if it.qty is not None else prev.get("qty"),
            "pu_ht": round(float(eff_pu), 2) if eff_pu is not None else None,
            "pu_source": eff_pu_src,
            "page": int(it.page) if it.page is not None else prev.get("page"),
            "source": src,
            "note": str(it.note or "").strip()[:160] or prev.get("note"),
            "verified_by": user.email,
            "verified_at": now_iso,
        }
        if prev_k != k and prev_k in by_key:
            by_key.pop(prev_k, None)
        by_key[k] = entry
        if k not in ref_only_idx.get(k[0], []):
            ref_only_idx.setdefault(k[0], []).append(k)
    merged = list(by_key.values())

    if prep is None:
        meta["bpde_overrides"] = merged
        prep = TenderPreparation(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            source_type="ao",
            analysis_meta=meta,
            updated_by=f"bpde:{user.email}",
        )
        session.add(prep)
    else:
        meta["bpde_overrides"] = merged
        prep.analysis_meta = meta
        prep.updated_by = f"bpde:{user.email}"
        flag_modified(prep, "analysis_meta")

    # Immediately recompute pricing_limits (0 LLM calls) and persist onto latest v3 run if present
    t = (
        await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))
    ).scalar_one_or_none()
    ao_det = (
        await session.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))
    ).scalar_one_or_none()
    latest_run = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == int(portal_id),
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.schema_version == "3.0",
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    txt_p = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
    dce_t = txt_p.read_text(encoding="utf-8", errors="ignore") if txt_p.exists() else ""
    base_gc = (latest_run.result_json or {}).get("grounded_cost") if (latest_run and isinstance(latest_run.result_json, dict)) else None
    base_bpde_lines, _ = await _resolve_base_bpde_lines_for_tender(session, tenant_id, int(portal_id), latest_run)
    new_pl = compute_pricing_limits(
        source_type=str(getattr(t, "source_type", "ao") or "ao") if t else "ao",
        title=str(getattr(t, "title", None) or "") if t else "",
        main_category=str(getattr(t, "main_category", None) or "") if t else "",
        ao_detail=ao_det,
        dce_text=dce_t,
        llm_evidence={"bpde_lines": base_bpde_lines} if base_bpde_lines else None,
        bpde_overrides=merged,
        grounded_cost=base_gc,
        deadline_at=getattr(t, "deadline_at", None) if t else None,
        published_at=getattr(t, "published_at", None) if t else None,
        target_margin_pct=(((latest_run.result_json or {}).get("commercial_analysis") or {}).get("recommended_price") or {}).get("margin_pct") if (latest_run and isinstance(latest_run.result_json, dict)) else None,
    )
    updated_ca = None
    reconciled_report = None
    if latest_run is not None and isinstance(latest_run.result_json, dict):
        rj = dict(latest_run.result_json)
        rj["pricing_limits"] = new_pl
        if (new_pl.get("bpde_cost_rollup") or {}).get("complete"):
            updated_ca = sync_commercial_analysis_from_bpde(rj.get("commercial_analysis"), new_pl)
            rj["commercial_analysis"] = updated_ca
            rj["grounded_cost"] = sync_grounded_cost_from_bpde(rj.get("grounded_cost"), new_pl)
        rj = reconcile_v3_report(rj, new_pl)
        reconciled_report = rj
        updated_ca = rj.get("commercial_analysis")
        latest_run.result_json = rj
        flag_modified(latest_run, "result_json")

    await session.commit()
    try:
        from src.api.routes.feed import _bump_pricing_epoch
        await _bump_pricing_epoch(int(portal_id))
    except Exception:
        pass

    # Sync a verified BPDE summary chunk into dce_chunks (+ pgvector embedding) so Chat Agent RAG finds it immediately
    rag_synced = False
    try:
        from sqlalchemy import delete as _sa_delete
        from src.models.agent import DceChunk
        from src.engine.agent.dce_store import upsert_dce_chunks

        lines_txt = [
            f"BPDE vérifié (source de vérité prioritaire sur OCR brut) — {len(merged)} ligne(s), MAJ {now_iso[:10]} par {user.email}:"
        ]
        for row in merged:
            q_s = f"{row['qty']:g}" if row.get("qty") is not None else "N/P"
            u_s = f" {row['unit']}" if row.get("unit") else ""
            p_s = f" (p.{row['page']})" if row.get("page") else ""
            pu_s = f" | PU HT={row['pu_ht']:,.2f} DH ({row.get('pu_source') or 'devis'})" if row.get("pu_ht") is not None else ""
            lines_txt.append(f"- {row['ref']}{p_s}: {row.get('designation') or ''} | Qté={q_s}{u_s}{pu_s} | Source={row.get('source')}")
        summary_text = "\n".join(lines_txt)
        sha = hashlib.sha256(f"bpde_verified|{portal_id}|{summary_text}".encode("utf-8")).hexdigest()

        await session.execute(
            _sa_delete(DceChunk).where(
                DceChunk.tenant_id == tenant_id,
                DceChunk.portal_id == int(portal_id),
                DceChunk.source_trust == "user_verified",
                DceChunk.file_name == "BPDE_VERIFIE_UTILISATEUR.md",
            )
        )
        await session.commit()
        ins = await upsert_dce_chunks(
            session,
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            chunks=[{
                "file_name": "BPDE_VERIFIE_UTILISATEUR.md",
                "page": int(next((r["page"] for r in merged if r.get("page")), 1)),
                "chunk_idx": 0,
                "sha256": sha,
                "source_trust": "user_verified",
                "language": "fr",
                "ocr_confidence": 1.0,
                "needs_vision_fallback": False,
                "text": summary_text,
            }],
        )
        await session.commit()
        rag_synced = ins > 0
    except Exception as rag_exc:
        logger.warning("BPDE RAG sync skipped for #%s: %s", portal_id, rag_exc)

    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            event_type="bpde_edited",
            label=f"Prix / BPDE modifié ({len(merged)} ligne{'s' if len(merged) > 1 else ''})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            meta={"overrides_count": len(merged)},
            dedupe_seconds=45,
            commit=True,
        )
    except Exception:
        pass

    return {
        "success": True,
        "portal_id": int(portal_id),
        "overrides_count": len(merged),
        "bpde_overrides": merged,
        "pricing_limits": new_pl,
        "commercial_analysis": updated_ca,
        "report": reconciled_report,
        "rag_synced": rag_synced,
    }


@router.post("/api/tenders/{portal_id}/bpde/reprice")
async def reprice_bpde_lines(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Re-run ONLY Stage 2 pricing over all verified BPDE rows (never overwrites user manual_quote prices)."""
    import re as _re
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation
    from src.engine.v3.pipeline import reprice_bpde_lines_with_stage2
    from src.engine.v3.pricing_limits import (
        compute_pricing_limits,
        sync_commercial_analysis_from_bpde,
        sync_grounded_cost_from_bpde,
    )
    from src.engine.v3.reconcile import reconcile_v3_report

    tenant_id = user.tenant_id
    t = (
        await session.execute(
            select(Tender).options(selectinload(Tender.buyer)).where(Tender.portal_id == int(portal_id))
        )
    ).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")
    ao_det = (
        await session.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))
    ).scalar_one_or_none()
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    existing_ov = [x for x in (meta.get("bpde_overrides") or []) if isinstance(x, dict)]

    latest_run = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == int(portal_id),
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.schema_version == "3.0",
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    txt_p = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
    dce_t = txt_p.read_text(encoding="utf-8", errors="ignore") if txt_p.exists() else ""
    base_gc = (latest_run.result_json or {}).get("grounded_cost") if (latest_run and isinstance(latest_run.result_json, dict)) else None
    base_bpde_lines, _ = await _resolve_base_bpde_lines_for_tender(session, tenant_id, int(portal_id), latest_run)
    pre_pl = compute_pricing_limits(
        source_type=str(getattr(t, "source_type", "ao") or "ao"),
        title=str(getattr(t, "title", None) or ""),
        main_category=str(getattr(t, "main_category", None) or ""),
        ao_detail=ao_det,
        dce_text=dce_t,
        llm_evidence={"bpde_lines": base_bpde_lines} if base_bpde_lines else None,
        bpde_overrides=existing_ov or None,
        grounded_cost=base_gc,
        deadline_at=getattr(t, "deadline_at", None),
        published_at=getattr(t, "published_at", None),
    )
    bpde_lines = list(pre_pl.get("bpde_lines") or [])
    if not bpde_lines:
        return {"success": False, "detail": "Aucune ligne BPDE extraite à chiffrer."}

    buyer_name = (getattr(t.buyer, "official_name", None) if getattr(t, "buyer", None) else None) or "Administration publique"
    ctx_parts = []
    if pre_pl.get("payment_days"):
        ctx_parts.append(f"paiement {pre_pl['payment_days']}j")
    if pre_pl.get("warranty_months"):
        ctx_parts.append(f"garantie {pre_pl['warranty_months']} mois")
    if pre_pl.get("caution_definitive_pct"):
        ctx_parts.append(f"caution def. {pre_pl['caution_definitive_pct']}%")
    if pre_pl.get("retenue_garantie_pct"):
        ctx_parts.append(f"retenue {pre_pl['retenue_garantie_pct']}%")
    if pre_pl.get("penalty_per_day_mad"):
        ctx_parts.append(f"pénalité {pre_pl['penalty_per_day_mad']} DH/j")

    cfg = await load_ai_runtime_config(session)
    try:
        reprice_res = await reprice_bpde_lines_with_stage2(
            bpde_lines=bpde_lines,
            title=str(getattr(t, "title", None) or ""),
            buyer_name=buyer_name,
            estimation_mad_ttc=pre_pl.get("estimation_mad_ttc"),
            contract_context=", ".join(ctx_parts),
            config=cfg,
        )
    except Exception as exc:
        logger.exception("BPDE reprice failed for #%s: %s", portal_id, exc)
        return {"success": False, "detail": f"Chiffrage Stage 2 indisponible : {type(exc).__name__}."}

    def _nref(v: Any) -> str:
        return _re.sub(r"[^A-Z0-9]", "", str(v or "").upper())

    now_iso = datetime.now(timezone.utc).isoformat()
    by_key: Dict[str, Dict[str, Any]] = {_nref(x.get("ref")): dict(x) for x in existing_ov if x.get("ref")}
    line_map = {_nref(b.get("ref")): b for b in bpde_lines if b.get("ref")}
    for est in reprice_res.get("line_estimates") or []:
        k = _nref(est.get("ref"))
        if k in by_key and by_key[k].get("pu_source") == "manual_quote" and by_key[k].get("pu_ht") is not None:
            continue  # Never overwrite a real user supplier quote
        base = by_key.get(k) or line_map.get(k) or {}
        by_key[k] = {
            "ref": base.get("ref") or est["ref"],
            "designation": str(base.get("designation") or "")[:160],
            "unit": base.get("unit"),
            "qty": base.get("qty"),
            "page": base.get("page"),
            "source": base.get("verified_source") or base.get("source") or "ai_estimate",
            "pu_ht": est["pu_ht"],
            "pu_ht_min": est.get("pu_ht_min"),
            "pu_ht_max": est.get("pu_ht_max"),
            "pu_source": "ai_estimate",
            "note": est.get("basis") or None,
            "verified_by": user.email,
            "verified_at": now_iso,
        }
    merged = list(by_key.values())
    if prep is None:
        meta["bpde_overrides"] = merged
        prep = TenderPreparation(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            source_type=str(getattr(t, "source_type", "ao") or "ao"),
            analysis_meta=meta,
            updated_by=f"bpde_reprice:{user.email}",
        )
        session.add(prep)
    else:
        meta["bpde_overrides"] = merged
        prep.analysis_meta = meta
        prep.updated_by = f"bpde_reprice:{user.email}"
        flag_modified(prep, "analysis_meta")

    new_pl = compute_pricing_limits(
        source_type=str(getattr(t, "source_type", "ao") or "ao"),
        title=str(getattr(t, "title", None) or ""),
        main_category=str(getattr(t, "main_category", None) or ""),
        ao_detail=ao_det,
        dce_text=dce_t,
        llm_evidence={"bpde_lines": base_bpde_lines} if base_bpde_lines else None,
        bpde_overrides=merged,
        grounded_cost=base_gc,
        deadline_at=getattr(t, "deadline_at", None) if t else None,
        published_at=getattr(t, "published_at", None) if t else None,
        target_margin_pct=(((latest_run.result_json or {}).get("commercial_analysis") or {}).get("recommended_price") or {}).get("margin_pct") if (latest_run and isinstance(latest_run.result_json, dict)) else None,
    )
    updated_ca = None
    reconciled_report = None
    if latest_run is not None and isinstance(latest_run.result_json, dict):
        rj = dict(latest_run.result_json)
        rj["pricing_limits"] = new_pl
        updated_ca = sync_commercial_analysis_from_bpde(rj.get("commercial_analysis"), new_pl)
        rj["commercial_analysis"] = updated_ca
        rj["grounded_cost"] = sync_grounded_cost_from_bpde(rj.get("grounded_cost"), new_pl)
        rj = reconcile_v3_report(rj, new_pl)
        reconciled_report = rj
        updated_ca = rj.get("commercial_analysis")
        latest_run.result_json = rj
        flag_modified(latest_run, "result_json")

    await session.commit()
    try:
        from src.services.workspace_activity import record_workspace_event
        n_priced = len(reprice_res.get("line_estimates") or [])
        await record_workspace_event(
            session,
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            event_type="bpde_repriced",
            label=f"Re-chiffrage BPDE ({n_priced} ligne{'s' if n_priced > 1 else ''})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            meta={"lines_priced": n_priced},
            commit=True,
        )
    except Exception:
        pass
    return {
        "success": True,
        "portal_id": int(portal_id),
        "model": reprice_res.get("model"),
        "cost_usd": round(float(reprice_res.get("cost_usd") or 0.0), 6),
        "latency_ms": reprice_res.get("latency_ms"),
        "lines_priced": len(reprice_res.get("line_estimates") or []),
        "pricing_limits": new_pl,
        "commercial_analysis": updated_ca,
        "report": reconciled_report,
    }


@router.post("/api/tenders/{portal_id}/bpde/auto-verify-reprice")
async def auto_verify_reprice_bpde_endpoint(
    portal_id: int,
    force: bool = False,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Automatically run BPDE Vision (when OCR missed/degraded rows) + Stage 2 reprice without manual clicks.

    Idempotent per DCE ZIP signature unless `force=true`. Never overwrites `manual_user` or `manual_quote` rows.
    """
    import hashlib
    from sqlalchemy import delete as _sa_delete
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation
    from src.engine.v3.bpde_vision import (
        auto_verify_and_reprice_bpde,
        needs_auto_bpde_reprice,
        needs_auto_bpde_vision,
    )
    from src.engine.v3.pricing_limits import (
        compute_pricing_limits,
        sync_commercial_analysis_from_bpde,
        sync_grounded_cost_from_bpde,
    )
    from src.engine.v3.reconcile import reconcile_v3_report

    tenant_id = user.tenant_id
    t = (
        await session.execute(
            select(Tender).options(selectinload(Tender.buyer)).where(Tender.portal_id == int(portal_id))
        )
    ).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")
    ao_det = (
        await session.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))
    ).scalar_one_or_none()
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    existing_ov = [x for x in (meta.get("bpde_overrides") or []) if isinstance(x, dict)]
    prev_auto = meta.get("bpde_auto_meta") if isinstance(meta.get("bpde_auto_meta"), dict) else {}

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
    if not zip_path.exists():
        return {"success": True, "triggered": False, "skipped": True, "reason": "no_zip"}
    zip_sig = f"{zip_path.stat().st_size}:{int(zip_path.stat().st_mtime)}"
    if not force and prev_auto.get("zip_sig") == zip_sig:
        return {"success": True, "triggered": False, "skipped": True, "reason": "already_attempted", "meta": prev_auto}

    latest_run = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == int(portal_id),
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.schema_version == "3.0",
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    txt_p = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
    dce_t = txt_p.read_text(encoding="utf-8", errors="ignore") if txt_p.exists() else ""
    rj_base = dict(latest_run.result_json) if (latest_run and isinstance(latest_run.result_json, dict)) else {}
    src_type = str(getattr(t, "source_type", "ao") or "ao")
    pre_pl = rj_base.get("pricing_limits") if isinstance(rj_base.get("pricing_limits"), dict) else compute_pricing_limits(
        source_type=src_type,
        title=str(getattr(t, "title", None) or ""),
        main_category=str(getattr(t, "main_category", None) or ""),
        ao_detail=ao_det,
        dce_text=dce_t,
        bpde_overrides=existing_ov or None,
        grounded_cost=rj_base.get("grounded_cost"),
        deadline_at=getattr(t, "deadline_at", None),
        published_at=getattr(t, "published_at", None),
        target_margin_pct=((rj_base.get("commercial_analysis") or {}).get("recommended_price") or {}).get("margin_pct"),
    )
    if not force and not (needs_auto_bpde_vision(pre_pl, source_type=src_type) or needs_auto_bpde_reprice(pre_pl, source_type=src_type)):
        return {"success": True, "triggered": False, "skipped": True, "reason": "already_complete"}

    buyer_name = (getattr(t.buyer, "official_name", None) if getattr(t, "buyer", None) else None) or "Administration publique"
    ctx_parts = []
    if pre_pl.get("payment_days"):
        ctx_parts.append(f"paiement {pre_pl['payment_days']}j")
    if pre_pl.get("warranty_months"):
        ctx_parts.append(f"garantie {pre_pl['warranty_months']} mois")
    if pre_pl.get("caution_definitive_pct"):
        ctx_parts.append(f"caution def. {pre_pl['caution_definitive_pct']}%")
    if pre_pl.get("retenue_garantie_pct"):
        ctx_parts.append(f"retenue {pre_pl['retenue_garantie_pct']}%")

    cfg = await load_ai_runtime_config(session)
    auto_res = await auto_verify_and_reprice_bpde(
        portal_id=int(portal_id),
        zip_path=zip_path,
        ocr_text=dce_t,
        title=str(getattr(t, "title", None) or ""),
        buyer_name=buyer_name,
        estimation_mad_ttc=pre_pl.get("estimation_mad_ttc"),
        contract_context=", ".join(ctx_parts),
        pricing_limits=pre_pl,
        existing_overrides=existing_ov,
        config=cfg,
        source_type=src_type,
        actor=f"auto_vision_ai:{user.email}",
    )
    merged = auto_res.get("overrides") or existing_ov
    am = auto_res.get("meta") or {}
    meta["bpde_auto_meta"] = am
    if merged:
        meta["bpde_overrides"] = merged
    if prep is None:
        prep = TenderPreparation(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            source_type=src_type,
            analysis_meta=meta,
            updated_by=f"auto_bpde_vision:{user.email}",
        )
        session.add(prep)
    else:
        prep.analysis_meta = meta
        prep.updated_by = f"auto_bpde_vision:{user.email}"
        flag_modified(prep, "analysis_meta")

    auto_base_lines, _ = await _resolve_base_bpde_lines_for_tender(session, tenant_id, int(portal_id), latest_run)
    new_pl = compute_pricing_limits(
        source_type=src_type,
        title=str(getattr(t, "title", None) or ""),
        main_category=str(getattr(t, "main_category", None) or ""),
        ao_detail=ao_det,
        dce_text=dce_t,
        llm_evidence={"bpde_lines": auto_base_lines} if auto_base_lines else None,
        bpde_overrides=merged or None,
        grounded_cost=rj_base.get("grounded_cost"),
        deadline_at=getattr(t, "deadline_at", None),
        published_at=getattr(t, "published_at", None),
        target_margin_pct=((rj_base.get("commercial_analysis") or {}).get("recommended_price") or {}).get("margin_pct"),
    )
    updated_ca = None
    reconciled_report = None
    if latest_run is not None and isinstance(latest_run.result_json, dict) and merged:
        rj = dict(latest_run.result_json)
        rj["pricing_limits"] = new_pl
        if (new_pl.get("bpde_cost_rollup") or {}).get("complete"):
            rj["commercial_analysis"] = sync_commercial_analysis_from_bpde(rj.get("commercial_analysis"), new_pl)
            rj["grounded_cost"] = sync_grounded_cost_from_bpde(rj.get("grounded_cost"), new_pl)
        # Auto-analyze newly discovered BPDE lines against the real PDFs so simulator opens pre-filled!
        _auto_bpde_lines = list(new_pl.get("bpde_lines") or [])
        if _auto_bpde_lines and zip_path.exists():
            try:
                from src.engine.v3.bpde_line_grounder import (
                    analyze_all_bpde_lines_from_pdfs,
                    attach_bpde_line_plans_to_grounded_cost,
                )
                _dce_auto_b = await asyncio.to_thread(
                    extract_dce_texts_for_prompt, zip_path, max_chars=80000, source_type=src_type
                )
                _lp_auto, _ = await analyze_all_bpde_lines_from_pdfs(
                    dce_bundle=_dce_auto_b,
                    bpde_lines=_auto_bpde_lines,
                    existing_plans=meta.get("bpde_line_plans") if isinstance(meta.get("bpde_line_plans"), dict) else {},
                    title=str(getattr(t, "title", None) or ""),
                    config=cfg,
                    max_lines=6,
                )
                if _lp_auto:
                    meta["bpde_line_plans"] = _lp_auto
                    prep.analysis_meta = meta
                    flag_modified(prep, "analysis_meta")
                    rj["grounded_cost"] = attach_bpde_line_plans_to_grounded_cost(rj.get("grounded_cost"), _lp_auto)
            except Exception as _lp_exc:
                logger.warning("Auto BPDE line PDF analysis after Vision skipped for #%s: %s", portal_id, _lp_exc)
        rj = reconcile_v3_report(rj, new_pl)
        reconciled_report = rj
        updated_ca = rj.get("commercial_analysis")
        latest_run.result_json = rj
        flag_modified(latest_run, "result_json")
    await session.commit()

    # Sync verified BPDE summary chunk into RAG dce_chunks
    rag_synced = False
    if merged:
        try:
            from src.models.agent import DceChunk
            from src.engine.agent.dce_store import upsert_dce_chunks

            lines_txt = [
                f"BPDE vérifié automatiquement via Vision IA ({len(merged)} ligne(s), {am.get('attempted_at', '')[:10]}):"
            ]
            for row in merged:
                q_s = f"{row['qty']:g}" if row.get("qty") is not None else "N/P"
                u_s = f" {row['unit']}" if row.get("unit") else ""
                p_s = f" (p.{row['page']})" if row.get("page") else ""
                pu_s = f" | PU HT={row['pu_ht']:,.2f} DH ({row.get('pu_source') or 'ai_estimate'})" if row.get("pu_ht") is not None else ""
                lines_txt.append(f"- {row['ref']}{p_s}: {row.get('designation') or ''} | Qté={q_s}{u_s}{pu_s} | Source={row.get('source')}")
            summary_text = "\n".join(lines_txt)
            sha = hashlib.sha256(f"bpde_verified|{portal_id}|{summary_text}".encode("utf-8")).hexdigest()
            await session.execute(
                _sa_delete(DceChunk).where(
                    DceChunk.tenant_id == tenant_id,
                    DceChunk.portal_id == int(portal_id),
                    DceChunk.source_trust == "user_verified",
                    DceChunk.file_name == "BPDE_VERIFIE_UTILISATEUR.md",
                )
            )
            await session.commit()
            await upsert_dce_chunks(
                session,
                tenant_id=tenant_id,
                portal_id=int(portal_id),
                file_name="BPDE_VERIFIE_UTILISATEUR.md",
                file_type="bpde_verified",
                content_sha256=sha,
                chunks=[{"chunk_index": 0, "page_number": None, "text": summary_text, "source_trust": "user_verified"}],
            )
            rag_synced = True
        except Exception as exc:
            logger.warning("Auto BPDE RAG sync failed for #%s: %s", portal_id, exc)

    return {
        "success": True,
        "triggered": bool(auto_res.get("ran")),
        "skipped": False,
        "meta": am,
        "rag_synced": rag_synced,
        "pricing_limits": new_pl,
        "commercial_analysis": updated_ca,
        "report": reconciled_report,
    }


class AoDetailsSyncRequest(BaseModel):
    fields: List[str] = Field(default_factory=list, description="Allowed: visite_obligatoire, contract_form")


@router.post("/api/tenders/{portal_id}/ao-details/sync-from-dce")
async def sync_ao_details_from_dce(
    portal_id: int,
    payload: AoDetailsSyncRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Explicit user-confirmed update of verified DB-vs-DCE mismatches on ao_details (never silent)."""
    import re as _re
    from sqlalchemy.orm.attributes import flag_modified
    from src.engine.v3.reconcile import detect_db_sync_suggestions, reconcile_v3_report

    tenant_id = user.tenant_id
    ao_det = (
        await session.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))
    ).scalar_one_or_none()
    if ao_det is None:
        raise HTTPException(status_code=404, detail=f"Fiche AO #{portal_id} introuvable.")

    latest_run = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == int(portal_id),
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.schema_version == "3.0",
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    txt_p = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
    dce_t = txt_p.read_text(encoding="utf-8", errors="ignore") if txt_p.exists() else ""
    rep_obj = latest_run.result_json if (latest_run and isinstance(latest_run.result_json, dict)) else {}
    suggestions = detect_db_sync_suggestions(ao_det, rep_obj, dce_text=dce_t)
    sugg_by_field = {s["field"]: s for s in suggestions}

    requested = set(payload.fields) if payload.fields else set(sugg_by_field.keys())
    applied: List[Dict[str, Any]] = []
    for fld in ("visite_obligatoire", "contract_form"):
        if fld in requested and fld in sugg_by_field:
            s = sugg_by_field[fld]
            setattr(ao_det, fld, s["suggested_value"])
            applied.append({"field": fld, "from": s["current_value"], "to": s["suggested_value"]})

    if not applied:
        return {
            "success": True,
            "portal_id": int(portal_id),
            "applied": [],
            "db_sync_suggestions": suggestions,
            "report": rep_obj or None,
        }

    # Clear resolved conflict text from the latest saved report and re-reconcile
    updated_report = None
    if latest_run is not None and isinstance(latest_run.result_json, dict):
        rj = dict(latest_run.result_json)
        applied_fields = {a["field"] for a in applied}
        if "visite_obligatoire" in applied_fields:
            opp = dict(rj.get("opportunity") or {})
            opp["clarifications_required"] = [
                x for x in (opp.get("clarifications_required") or [])
                if not _re.search(r"visite_obligatoire\s*=\s*non", str(x or ""), _re.IGNORECASE)
            ]
            rj["opportunity"] = opp
            rj["analysis_limitations"] = [
                x for x in (rj.get("analysis_limitations") or [])
                if not _re.search(r"visite_obligatoire\s*=\s*non", str(x or ""), _re.IGNORECASE)
            ]
        rj = reconcile_v3_report(rj)
        updated_report = rj
        latest_run.result_json = rj
        flag_modified(latest_run, "result_json")

    await session.commit()
    remaining = detect_db_sync_suggestions(ao_det, updated_report or {}, dce_text=dce_t)
    return {
        "success": True,
        "portal_id": int(portal_id),
        "applied": applied,
        "applied_by": user.email,
        "db_sync_suggestions": remaining,
        "report": updated_report,
    }


@router.post("/api/tenders/{portal_id}/avis/vision-verify")
async def verify_avis_with_vision(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """On-demand surgical Gemini Vision check on AVIS Fr / RC cover pages (read-only diff vs DB)."""
    from src.engine.v3.bpde_vision import (
        build_avis_diff,
        get_pdf_page_count,
        pick_avis_rc_pdf_from_zip,
        render_pdf_pages_png,
        verify_avis_rc_via_gemini_vision,
    )

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
    if not zip_path.exists():
        return {
            "success": False,
            "reason": "no_zip",
            "detail": "Archive DCE (.ZIP) introuvable sur le serveur.",
        }
    t = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
    ao_det = (await session.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))).scalar_one_or_none()
    try:
        pdf_name, pdf_bytes = await asyncio.to_thread(pick_avis_rc_pdf_from_zip, zip_path)
        total_pages = await asyncio.to_thread(get_pdf_page_count, pdf_bytes)
        pages = [p for p in (1, 2) if p <= total_pages]
        page_images = await asyncio.to_thread(render_pdf_pages_png, pdf_bytes, pages, dpi=180)
        cfg = await load_ai_runtime_config(session)
        vision_res = await verify_avis_rc_via_gemini_vision(
            page_images=page_images,
            model=str(cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-2.5-flash-lite"),
            config=cfg,
            timeout_s=int(cfg.get("timeout_s") or 45),
        )
    except Exception as exc:
        logger.exception("Avis Vision verify failed for #%s: %s", portal_id, exc)
        return {
            "success": False,
            "reason": "vision_error",
            "detail": f"Vérification Avis Vision IA indisponible : {type(exc).__name__}.",
        }
    diff = build_avis_diff(vision_res.get("extracted") or {}, ao_detail=ao_det, tender=t)
    return {
        "success": True,
        "portal_id": int(portal_id),
        "pdf_file": pdf_name,
        "pages_scanned": vision_res.get("pages_scanned") or pages,
        "extracted": vision_res.get("extracted") or {},
        "diff": diff,
        "model": vision_res.get("model"),
        "cost_usd": vision_res.get("cost_usd"),
        "latency_ms": vision_res.get("latency_ms"),
    }


class BpdeLineAnalyzeRequest(BaseModel):
    ref: str
    designation: str = ""
    unit: Optional[str] = None
    qty: Optional[float] = 1.0
    force: bool = False


@router.get("/api/tenders/{portal_id}/bpde/line-evidence")
async def get_bpde_line_evidence(
    portal_id: int,
    ref: str,
    designation: str = "",
    unit: Optional[str] = None,
    qty: Optional[float] = None,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return verbatim PDF excerpts (CPS/RC/Avis/BPDE) for ONE BPDE line + any cached AI breakdown (0 LLM)."""
    from src.models.preparation import TenderPreparation
    from src.engine.v3.bpde_line_grounder import _norm_ref, extract_bpde_line_pdf_evidence

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
    t = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
    src_type = str(getattr(t, "source_type", "ao") or "ao") if t is not None else "ao"

    dce_bundle: Dict[str, Any] = {}
    if zip_path.exists():
        dce_bundle = await asyncio.to_thread(
            extract_dce_texts_for_prompt, zip_path, max_chars=80000, source_type=src_type
        )
    ev = await asyncio.to_thread(
        extract_bpde_line_pdf_evidence,
        dce_bundle,
        ref=ref,
        designation=designation or ref,
        unit=unit,
        qty=qty,
    )

    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == user.tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    saved_plans = meta.get("bpde_line_plans") if isinstance(meta.get("bpde_line_plans"), dict) else {}
    saved_plan = saved_plans.get(_norm_ref(ref))
    if isinstance(saved_plan, dict):
        try:
            from src.engine.v3.bpde_line_grounder import anchor_line_plan_to_supplier_quotes
            from src.models.price_evidence import SupplierPriceEvidence
            _ev_rows = (
                await session.execute(
                    select(SupplierPriceEvidence).where(
                        SupplierPriceEvidence.tenant_id == user.tenant_id,
                        SupplierPriceEvidence.portal_id == int(portal_id),
                    )
                )
            ).scalars().all()
            if _ev_rows:
                _sq = [
                    {
                        "supplier_name": r.supplier_name,
                        "model_ref": getattr(r, "model_ref", None),
                        "query_ref": r.query_ref,
                        "match_type": r.match_type,
                        "price_ht_normalized": float(r.price_ht_normalized) if r.price_ht_normalized is not None else None,
                        "is_selected": bool(r.is_selected),
                    }
                    for r in _ev_rows
                ]
                saved_plan = anchor_line_plan_to_supplier_quotes(saved_plan, _sq)
        except Exception:
            pass

    return {
        "success": True,
        "portal_id": int(portal_id),
        "zip_available": zip_path.exists(),
        **ev,
        "saved_plan": saved_plan,
    }


@router.post("/api/tenders/{portal_id}/bpde/line-analyze")
async def analyze_bpde_line_endpoint(
    portal_id: int,
    payload: BpdeLineAnalyzeRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Run strictly PDF-grounded breakdown for ONE BPDE line and cache it in analysis_meta['bpde_line_plans']."""
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation
    from src.engine.v3.bpde_line_grounder import (
        _norm_ref,
        analyze_bpde_line_from_pdfs,
        extract_bpde_line_pdf_evidence,
    )

    tenant_id = user.tenant_id
    ref_key = _norm_ref(payload.ref)
    if not ref_key:
        raise HTTPException(status_code=400, detail="Référence BPDE requise.")

    t = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
    src_type = str(getattr(t, "source_type", "ao") or "ao") if t is not None else "ao"
    title = str(getattr(t, "title", "") or "") if t is not None else ""

    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    plans = dict(meta.get("bpde_line_plans") or {}) if isinstance(meta.get("bpde_line_plans"), dict) else {}

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
    dce_bundle: Dict[str, Any] = {}
    if zip_path.exists():
        dce_bundle = await asyncio.to_thread(
            extract_dce_texts_for_prompt, zip_path, max_chars=80000, source_type=src_type
        )
    ev = await asyncio.to_thread(
        extract_bpde_line_pdf_evidence,
        dce_bundle,
        ref=payload.ref,
        designation=payload.designation or payload.ref,
        unit=payload.unit,
        qty=payload.qty,
    )

    # Load live verified Moroccan supplier quotes for this tender to anchor supply/hardware estimates
    _supplier_quotes: List[Dict[str, Any]] = []
    try:
        from src.engine.v3.bpde_line_grounder import anchor_line_plan_to_supplier_quotes
        from src.models.price_evidence import SupplierPriceEvidence
        _ev_rows_la = (
            await session.execute(
                select(SupplierPriceEvidence).where(
                    SupplierPriceEvidence.tenant_id == tenant_id,
                    SupplierPriceEvidence.portal_id == int(portal_id),
                )
            )
        ).scalars().all()
        _supplier_quotes = [
            {
                "supplier_name": r.supplier_name,
                "model_ref": getattr(r, "model_ref", None),
                "query_ref": r.query_ref,
                "match_type": r.match_type,
                "price_ht_normalized": float(r.price_ht_normalized) if r.price_ht_normalized is not None else None,
                "is_selected": bool(r.is_selected),
            }
            for r in _ev_rows_la
        ]
    except Exception:
        _supplier_quotes = []

    if not payload.force and ref_key in plans and isinstance(plans[ref_key], dict):
        cached_pl = plans[ref_key]
        if _supplier_quotes:
            from src.engine.v3.bpde_line_grounder import anchor_line_plan_to_supplier_quotes
            cached_pl = anchor_line_plan_to_supplier_quotes(cached_pl, _supplier_quotes) or cached_pl
        return {
            "success": True,
            "cache_hit": True,
            "portal_id": int(portal_id),
            "evidence": ev,
            "plan": cached_pl,
        }

    cfg = await load_ai_runtime_config(session)
    eff_qty = float(payload.qty) if (payload.qty is not None and payload.qty > 0) else 1.0
    try:
        plan = await analyze_bpde_line_from_pdfs(
            ref=payload.ref,
            designation=payload.designation or payload.ref,
            unit=payload.unit,
            qty=eff_qty,
            excerpts=ev.get("excerpts") or [],
            title=title,
            supplier_quotes=_supplier_quotes or None,
            config=cfg,
        )
    except Exception as exc:
        logger.exception("Per-BPDE line analyze failed for #%s %s: %s", portal_id, payload.ref, exc)
        return {
            "success": False,
            "detail": f"Analyse PDF de la ligne indisponible : {type(exc).__name__}.",
            "evidence": ev,
        }

    prev_plan = plans.get(ref_key) if isinstance(plans.get(ref_key), dict) else None
    if prev_plan and prev_plan.get("line_total_base_ht"):
        prev_tot = float(prev_plan.get("line_total_base_ht") or 0.0)
        new_tot = float(plan.get("line_total_base_ht") or 0.0)
        delta_pct = round(((new_tot - prev_tot) / prev_tot) * 100.0, 1) if prev_tot > 0 else 0.0
        plan["previous_plan_summary"] = {
            "total_jh_base": prev_plan.get("total_jh_base"),
            "line_total_base_ht": prev_tot,
            "delta_pct": delta_pct,
        }

    plans[ref_key] = plan
    meta["bpde_line_plans"] = plans
    if prep is None:
        prep = TenderPreparation(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            source_type=src_type,
            analysis_meta=meta,
            updated_by=f"bpde_line_ai:{user.email}",
        )
        session.add(prep)
    else:
        prep.analysis_meta = meta
        prep.updated_by = f"bpde_line_ai:{user.email}"
        flag_modified(prep, "analysis_meta")
    await session.commit()

    return {
        "success": True,
        "cache_hit": False,
        "portal_id": int(portal_id),
        "evidence": ev,
        "plan": plan,
    }


class BpdeLineParametricRequest(BaseModel):
    ref: str
    designation: str = ""
    unit: Optional[str] = None
    qty: Optional[float] = 1.0
    service_archetype: Optional[str] = None
    drivers: Dict[str, Any] = Field(default_factory=dict)
    tjm_grid_ht: Optional[Dict[str, float]] = None


@router.post("/api/tenders/{portal_id}/bpde/line-parametric")
async def recalculate_bpde_line_parametric(
    portal_id: int,
    payload: BpdeLineParametricRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Zero-LLM deterministic parametric + PERT recalculation for ONE BPDE line from explicit sizing drivers."""
    from sqlalchemy.orm.attributes import flag_modified
    from src.models.preparation import TenderPreparation
    from src.engine.v3.bpde_line_grounder import (
        _norm_ref,
        compute_parametric_bpde_line_plan,
        extract_bpde_line_pdf_evidence,
    )
    from src.engine.v3.cost_grounding import _resolve_tjm_grid

    tenant_id = user.tenant_id
    ref_key = _norm_ref(payload.ref)
    if not ref_key:
        raise HTTPException(status_code=400, detail="Référence BPDE requise.")

    t = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
    src_type = str(getattr(t, "source_type", "ao") or "ao") if t is not None else "ao"

    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tenant_id,
                TenderPreparation.portal_id == int(portal_id),
            )
        )
    ).scalar_one_or_none()
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    plans = dict(meta.get("bpde_line_plans") or {}) if isinstance(meta.get("bpde_line_plans"), dict) else {}
    existing_plan = plans.get(ref_key) if isinstance(plans.get(ref_key), dict) else None

    contract_signals = (existing_plan or {}).get("contract_signals") or None
    if not contract_signals:
        zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
        if zip_path.exists():
            dce_bundle = await asyncio.to_thread(
                extract_dce_texts_for_prompt, zip_path, max_chars=80000, source_type=src_type
            )
            ev = await asyncio.to_thread(
                extract_bpde_line_pdf_evidence,
                dce_bundle,
                ref=payload.ref,
                designation=payload.designation or payload.ref,
                unit=payload.unit,
                qty=payload.qty,
            )
            contract_signals = ev.get("contract_signals") or {}

    cfg = await load_ai_runtime_config(session)
    tjm_grid = payload.tjm_grid_ht or _resolve_tjm_grid(cfg)
    eff_qty = float(payload.qty) if (payload.qty is not None and payload.qty > 0) else 1.0

    plan = compute_parametric_bpde_line_plan(
        ref=payload.ref,
        designation=payload.designation or payload.ref,
        unit=payload.unit,
        qty=eff_qty,
        service_archetype=payload.service_archetype,
        drivers=payload.drivers,
        contract_signals=contract_signals,
        existing_plan=existing_plan,
        tjm_grid=tjm_grid,
    )

    plans[ref_key] = plan
    meta["bpde_line_plans"] = plans
    if prep is None:
        prep = TenderPreparation(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            source_type=src_type,
            analysis_meta=meta,
            updated_by=f"bpde_parametric:{user.email}",
        )
        session.add(prep)
    else:
        prep.analysis_meta = meta
        prep.updated_by = f"bpde_parametric:{user.email}"
        flag_modified(prep, "analysis_meta")
    await session.commit()

    return {
        "success": True,
        "portal_id": int(portal_id),
        "plan": plan,
    }


@router.post("/api/tenders/{portal_id}/documentation/verify-pdfs")
async def verify_documentation_with_pdfs_endpoint(
    portal_id: int,
    user: User = Depends(require_role(["admin", "analyst"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Re-index missing ZIP PDFs (e.g., RC) into dce_chunks, verify required docs against PDFs & vectors, and persist."""
    from sqlalchemy.orm.attributes import flag_modified
    from src.engine.agent.dce_store import (
        get_indexed_dce_chunks,
        index_cached_tender_into_dce_chunks,
    )
    from src.engine.v3.document_grounder import (
        apply_grounded_documents_to_register,
        ground_required_documents_from_pdfs,
    )

    tenant_id = _resolve_tenant_uuid(user)
    t = (await session.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail="Offre introuvable")
    latest_run = await _latest_ok_run(session, tenant_id, int(portal_id))
    if latest_run is None or not isinstance(latest_run.result_json, dict):
        raise HTTPException(status_code=404, detail="Aucune analyse IA trouvée pour ce dossier.")

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{int(portal_id)}.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive DCE/pièces jointes absente du cache.")

    src_type = str(getattr(t, "source_type", None) or "ao").lower()
    cfg = await load_ai_runtime_config(session)
    dce_bundle = await asyncio.to_thread(
        extract_dce_texts_for_prompt, zip_path, max_chars=200000, source_type=src_type
    )
    zip_names = {str(f.get("filename") or "") for f in (dce_bundle.get("files_included") or []) if f.get("filename")}
    idx_chunks = await get_indexed_dce_chunks(session, tenant_id=tenant_id, portal_id=int(portal_id))
    vec_names = {str(c.get("file_name") or "") for c in (idx_chunks or []) if c.get("file_name")}

    reindexed = 0
    if zip_names - vec_names:
        reindexed = int(
            await index_cached_tender_into_dce_chunks(
                session, portal_id=int(portal_id), tenant_id=tenant_id, max_chunks=250, auto_commit=False
            )
        )
        idx_chunks = await get_indexed_dce_chunks(session, tenant_id=tenant_id, portal_id=int(portal_id))

    try:
        gdoc_res = await ground_required_documents_from_pdfs(
            source_type=src_type,
            title=str(getattr(t, "title", None) or ""),
            dce_bundle=dce_bundle,
            indexed_chunks=idx_chunks,
            config=cfg,
        )
    except Exception as exc:
        logger.exception("PDF documentation verification failed for #%s: %s", portal_id, exc)
        raise HTTPException(status_code=502, detail=f"Vérification documentaire PDF indisponible : {type(exc).__name__}")

    ev_overrides = await _load_evidence_overrides(session, tenant_id, int(portal_id))
    rj = dict(latest_run.result_json or {})
    merged_doc = apply_grounded_documents_to_register(
        rj.get("documentation"),
        gdoc_res,
        evidence_overrides=ev_overrides,
    )
    rj["documentation"] = merged_doc
    latest_run.result_json = rj
    flag_modified(latest_run, "result_json")
    await session.commit()

    # Return dynamically enriched 3-tier + live Vault view
    try:
        from src.api.routes.documents_hub import allowed_sensitivities_for_user
        from src.engine.compliance.registry_matcher import enrich_documentation_register_with_tiers
        _v_rows = await _load_vault_docs_summary(session, tenant_id, portal_id=int(portal_id))
        merged_doc_out = enrich_documentation_register_with_tiers(
            merged_doc,
            portal_id=int(portal_id),
            vault_docs=_v_rows,
            allowed_sensitivities=allowed_sensitivities_for_user(user),
        )
    except Exception:
        merged_doc_out = merged_doc

    return {
        "success": True,
        "portal_id": int(portal_id),
        "reindexed_chunks": reindexed,
        "documents_count": len(gdoc_res.get("documents") or []),
        "cost_usd": gdoc_res.get("cost_usd", 0.0),
        "latency_ms": gdoc_res.get("latency_ms", 0),
        "vector_review": merged_doc_out.get("vector_review") or {},
        "documentation": merged_doc_out,
    }
