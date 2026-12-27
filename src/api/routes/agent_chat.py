"""FastAPI routes for the Mostachar AO/BDC Expert Agent (Slice 1C — read-only, resumable SSE)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect
import json
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role
from src.database.session import get_db_session, tenant_db_session
from src.engine.agent.analysis_bridge import (
    ensure_analysis_opening_message,
    load_latest_analysis_digest,
)
from src.engine.agent.budget import check_agent_daily_budget
from src.engine.agent.orchestrator import _serialize_message, run_agent_turn
from src.engine.ai_runner import load_ai_runtime_config
from src.models.agent import (
    AgentCitation,
    AgentFeedback,
    AgentInjectionEvent,
    AgentKnowledgeGap,
    AgentMessage,
    AgentThread,
)
from src.models.profile import CompanyProfile
from src.models.tender import AoDetail

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Agent Chat"])


class ThreadCreateRequest(BaseModel):
    portal_id: Optional[int] = None
    lot_num: Optional[int] = None
    active_profile_slug: Optional[str] = Field(default=None, max_length=128)
    title: Optional[str] = Field(default=None, max_length=255)


class MessageCreateRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    quick_action_id: Optional[str] = Field(default=None, max_length=64)
    viewport_hint: Optional[str] = Field(default=None, pattern="^(mobile|desktop)$")
    active_profile_slug: Optional[str] = Field(default=None, max_length=128)
    lot_num: Optional[int] = None
    page_ctx: Optional[str] = Field(default=None, max_length=512)
    deepen_message_id: Optional[uuid.UUID] = None


class FeedbackCreateRequest(BaseModel):
    rating: str = Field(..., pattern="^(up|down)$")
    reason: Optional[str] = Field(default=None, max_length=255)
    comment: Optional[str] = Field(default=None, max_length=1000)
    flagged_for_review: bool = False


class OverrideCreateRequest(BaseModel):
    portal_id: Optional[int] = None
    override_kind: str = Field(..., max_length=48)  # decision_suggestion | confirm_action | price_suggestion
    suggested_value: Optional[str] = Field(default=None, max_length=160)
    user_choice: Optional[str] = Field(default=None, max_length=160)
    reason: Optional[str] = Field(default=None, max_length=400)


def _resolve_tenant_uuid(user: User) -> uuid.UUID:
    raw = getattr(user, "tenant_id", None)
    if isinstance(raw, uuid.UUID):
        return raw
    return uuid.UUID(str(raw))


def _resolve_user_uuid(user: User) -> uuid.UUID:
    raw = getattr(user, "id", None)
    if isinstance(raw, uuid.UUID):
        return raw
    return uuid.UUID(str(raw))


async def _ensure_agent_enabled(session: AsyncSession, user: User, tenant_id: uuid.UUID) -> None:
    if getattr(user, "is_platform_admin", False):
        return
    cfg = await load_ai_runtime_config(session)
    if cfg.get("agent_enabled"):
        return
    allowlist = [str(t) for t in (cfg.get("agent_enabled_tenants") or [])]
    if str(tenant_id) in allowlist:
        return
    raise HTTPException(
        status_code=403,
        detail="L'assistant Mostachar n'est pas encore activé pour cet espace.",
    )


def _serialize_thread(t: AgentThread) -> Dict[str, Any]:
    return {
        "id": str(t.id),
        "portal_id": t.portal_id,
        "lot_num": t.lot_num,
        "active_profile_slug": t.active_profile_slug,
        "profile_snapshot_hash": t.profile_snapshot_hash,
        "scope_mode": t.scope_mode,
        "title": t.title,
        "active_language": t.active_language,
        "message_count": t.message_count,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


@router.get("/api/agent/health")
async def get_agent_health(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Real health check for the Mostachar AO/BDC agent (drives Prêt / Indisponible UI)."""
    from src.config.settings import settings

    tenant_id = _resolve_tenant_uuid(user)
    cfg = await load_ai_runtime_config(session)
    base_default = str(cfg.get("default_model") or "gemini-2.5-flash-lite")
    answer_model = str(cfg.get("agent_answer_model") or base_default)
    fallback_model = str(cfg.get("agent_fallback_model") or base_default)
    gate_model = str(cfg.get("agent_gate_model") or base_default)
    is_super = bool(getattr(user, "is_platform_admin", False))
    allowlist = [str(t) for t in (cfg.get("agent_enabled_tenants") or [])]
    enabled = bool(is_super or cfg.get("agent_enabled") or (str(tenant_id) in allowlist))
    key_present = bool((settings.gemini_api_key or "").strip())

    budget: Dict[str, Any] = {"allowed": True, "level": "ok"}
    try:
        budget = await check_agent_daily_budget(
            session,
            tenant_id=tenant_id,
            daily_usd_cap=float(cfg.get("agent_provisional_daily_usd_cap") or 1.0),
            is_platform_admin=is_super,
        )
    except Exception:
        budget = {"allowed": True, "level": "unknown"}

    last_ok_row = None
    try:
        last_ok_row = (
            await session.execute(
                select(AgentMessage.completed_at)
                .where(
                    AgentMessage.tenant_id == tenant_id,
                    AgentMessage.role == "assistant",
                    AgentMessage.status == "done",
                )
                .order_by(desc(AgentMessage.completed_at))
                .limit(1)
            )
        ).scalar_one_or_none()
    except Exception:
        last_ok_row = None

    status = "ready" if (enabled and key_present and budget.get("allowed", True)) else "unavailable"
    reason = None
    if not enabled:
        reason = "AGENT_DISABLED"
    elif not key_present:
        reason = "NO_PROVIDER_KEY"
    elif not budget.get("allowed", True):
        reason = "QUOTA_DAILY"

    from src.engine.agent.live_voice import LIVE_VOICE_VOICES, is_live_voice_enabled, normalize_live_voice_model

    live_voice_enabled = bool(
        key_present and is_live_voice_enabled(cfg, tenant_id=str(tenant_id), is_platform_admin=is_super)
    )
    voices_cfg = cfg.get("live_voice_voices") if isinstance(cfg.get("live_voice_voices"), list) else list(LIVE_VOICE_VOICES)
    return {
        "status": status,
        "reason": reason,
        "enabled": enabled,
        "key_present": key_present,
        "answer_model": answer_model,
        "fallback_model": fallback_model,
        "gate_model": gate_model,
        "live_voice_enabled": live_voice_enabled,
        "live_voice_model": normalize_live_voice_model(cfg.get("agent_live_model")),
        "live_voice_default_voice": str(cfg.get("live_voice_default_voice") or "Kore"),
        "live_voice_voices": voices_cfg,
        "quota": budget,
        "last_success_at": last_ok_row.isoformat() if last_ok_row else None,
    }


@router.post("/api/agent/dictate")
async def transcribe_agent_dictation(
    audio: UploadFile = File(...),
    lang: str = Form("auto"),
    user: User = Depends(get_current_user),
) -> Any:
    """Transcribe dictated audio (Darija / French / Arabic / code-switching) into text."""
    from src.config.settings import settings
    from src.engine.agent.dictation import (
        DICTATION_MAX_BYTES,
        DICTATION_MIN_BYTES,
        normalize_audio_mime_type,
        normalize_dictation_lang,
        transcribe_dictation_audio,
    )

    tenant_id = _resolve_tenant_uuid(user)
    is_super = bool(getattr(user, "is_platform_admin", False))

    if not (settings.gemini_api_key or "").strip():
        async with tenant_db_session(tenant_id, is_platform_admin=is_super) as session:
            await _ensure_agent_enabled(session, user, tenant_id)
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "code": "no_key",
                "detail": "Transcription serveur indisponible (clé API manquante). Bascule vers le navigateur.",
            },
        )

    # Acquire & release DB session BEFORE uploading/transcribing audio with Gemini.
    async with tenant_db_session(tenant_id, is_platform_admin=is_super) as session:
        await _ensure_agent_enabled(session, user, tenant_id)
        cfg = await load_ai_runtime_config(session)
        try:
            budget = await check_agent_daily_budget(
                session,
                tenant_id=tenant_id,
                daily_usd_cap=float(cfg.get("agent_provisional_daily_usd_cap") or 1.0),
                is_platform_admin=is_super,
            )
        except Exception:
            budget = {"allowed": True}
    if not budget.get("allowed", True):
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "code": "quota",
                "detail": "Quota quotidien IA atteint — la dictée utilise la reconnaissance du navigateur.",
            },
        )

    mime = normalize_audio_mime_type(audio.content_type, audio.filename)
    if not mime:
        raise HTTPException(
            status_code=400,
            detail=f"Format audio non supporté ({audio.content_type or 'inconnu'}).",
        )

    raw = await audio.read(DICTATION_MAX_BYTES + 1)
    if len(raw) > DICTATION_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Enregistrement trop long (max 10 Mo).",
        )
    if len(raw) < DICTATION_MIN_BYTES:
        return {"ok": True, "text": "", "lang": normalize_dictation_lang(lang), "empty": True}

    try:
        res = await transcribe_dictation_audio(
            raw,
            mime,
            lang=lang,
            config=cfg,
        )
    except Exception as exc:
        logger.exception("[Dictation] Transcription failed for tenant=%s: %s", tenant_id, exc)
        return JSONResponse(
            status_code=502,
            content={
                "ok": False,
                "code": "provider_error",
                "detail": "La transcription a échoué momentanément. Réessayez ou parlez à nouveau.",
            },
        )

    return res


class DictateProposalsRequest(BaseModel):
    transcript: str = Field(..., max_length=2000)
    portal_id: Optional[int] = None
    page_ctx: Optional[str] = Field(default=None, max_length=512)
    lang: Optional[str] = Field(default="auto", max_length=24)


class DictateTelemetryRequest(BaseModel):
    first_partial_ms: Optional[int] = None
    segment_count: int = 0
    pause_resume_count: int = 0
    edit_before_cta: bool = False
    cta_action: Optional[str] = Field(default=None, max_length=48)
    total_audio_s: float = 0.0
    est_cost_usd: float = 0.0
    mode: Optional[str] = Field(default="pcm_wav", max_length=32)


@router.post("/api/agent/dictate/proposals")
async def propose_dictation_ctas(
    payload: DictateProposalsRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return up to 2 strictly grounded confirmation CTAs for a finalized transcript."""
    from src.engine.agent.dictation import build_transcript_confirmation_ctas

    tenant_id = _resolve_tenant_uuid(user)
    await _ensure_agent_enabled(session, user, tenant_id)
    cfg = await load_ai_runtime_config(session)
    return await build_transcript_confirmation_ctas(
        payload.transcript,
        active_portal_id=payload.portal_id,
        page_ctx=payload.page_ctx,
        config=cfg,
    )


@router.post("/api/agent/dictate/telemetry")
async def log_dictation_telemetry(
    payload: DictateTelemetryRequest,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Structured telemetry log for tuning silence thresholds and live STT latency."""
    logger.info(
        "[Dictation][telemetry] tenant=%s mode=%s first_partial_ms=%s segs=%d resumes=%d edit=%s cta=%s audio_s=%.2f est_usd=%.6f",
        getattr(user, "tenant_id", ""),
        payload.mode,
        payload.first_partial_ms,
        payload.segment_count,
        payload.pause_resume_count,
        payload.edit_before_cta,
        payload.cta_action,
        payload.total_audio_s,
        payload.est_cost_usd,
    )
    return {"ok": True}


@router.post("/api/agent/threads/{thread_id}/summary")
async def summarize_agent_thread(
    thread_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Generate a verified end-of-conversation recap + exactly 2 grounded next-step CTAs."""
    from src.engine.agent.dictation import build_thread_summary_ctas

    tenant_id = _resolve_tenant_uuid(user)
    await _ensure_agent_enabled(session, user, tenant_id)
    thread = (
        await session.execute(
            select(AgentThread).where(AgentThread.id == thread_id, AgentThread.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if thread is None:
        raise HTTPException(status_code=404, detail="Conversation introuvable.")
    msgs = (
        await session.execute(
            select(AgentMessage)
            .where(AgentMessage.thread_id == thread_id, AgentMessage.tenant_id == tenant_id)
            .order_by(AgentMessage.created_at.asc())
            .limit(24)
        )
    ).scalars().all()
    msg_dicts = [
        {"role": m.role, "content": m.content or ""}
        for m in msgs
        if not (isinstance(m.gate_json, dict) and m.gate_json.get("hidden_billing_only"))
    ]
    cfg = await load_ai_runtime_config(session)
    return await build_thread_summary_ctas(
        msg_dicts,
        portal_id=thread.portal_id,
        config=cfg,
    )


@router.get("/api/agent/context")
async def get_agent_context(
    portal_id: Optional[int] = Query(None),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return allowed sector profiles, active default, and optional offer lots for header selectors."""
    tenant_id = _resolve_tenant_uuid(user)
    allowed = list(getattr(user, "allowed_profiles", None) or ["*"])
    allow_all = "*" in allowed
    prof_rows = (
        await session.execute(
            select(CompanyProfile).where(
                CompanyProfile.tenant_id == tenant_id,
                CompanyProfile.is_active.is_(True),
            )
        )
    ).scalars().all()
    profiles = [
        {"slug": p.profile_slug or p.profile_name, "name": p.profile_name}
        for p in prof_rows
        if allow_all or (p.profile_slug in allowed)
    ]

    lots: List[Dict[str, Any]] = []
    analysis_cta: Optional[Dict[str, Any]] = None
    if portal_id is not None:
        ao = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        raw_lots = getattr(ao, "lots", None) if ao is not None else None
        if isinstance(raw_lots, list):
            for idx, lot in enumerate(raw_lots, start=1):
                if isinstance(lot, dict):
                    lots.append({
                        "lot_num": int(lot.get("lot_num") or lot.get("num") or lot.get("numero") or idx),
                        "label": str(lot.get("title") or lot.get("label") or lot.get("objet") or f"Lot {idx}")[:80],
                    })
        analysis_cta, _ = await load_latest_analysis_digest(
            session,
            tenant_id=tenant_id,
            portal_id=portal_id,
        )

    cfg = await load_ai_runtime_config(session)
    budget = await check_agent_daily_budget(
        session,
        tenant_id=tenant_id,
        daily_usd_cap=float(cfg.get("agent_provisional_daily_usd_cap") or 1.0),
        is_platform_admin=bool(getattr(user, "is_platform_admin", False)),
    )
    return {
        "active_profile_slug": getattr(user, "default_profile", None),
        "profiles": profiles,
        "lots": lots,
        "budget": budget,
        "analysis_cta": analysis_cta,
    }


@router.get("/api/agent/threads/{thread_id}/messages")
async def list_thread_messages(
    thread_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Load persisted conversation history & citations when opening or resuming the drawer."""
    tenant_id = _resolve_tenant_uuid(user)
    user_id = _resolve_user_uuid(user)
    thread = (
        await session.execute(
            select(AgentThread).where(
                AgentThread.id == thread_id,
                AgentThread.tenant_id == tenant_id,
                AgentThread.user_id == user_id,
                AgentThread.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if thread is None:
        raise HTTPException(status_code=404, detail="Conversation introuvable.")

    # Snapshot plain values BEFORE nested savepoint: if begin_nested() rolls back,
    # SQLAlchemy expires all ORM instances on the session (even with expire_on_commit=False),
    # which would trigger MissingGreenlet when accessing thread.id / thread.portal_id / etc.
    thread_id_val = thread.id
    portal_id_val = thread.portal_id
    thread_snapshot = _serialize_thread(thread)

    # Auto-seed deterministic opening brief once latest BDC/AO analysis completes (0 LLM cost)
    try:
        async with session.begin_nested():
            await ensure_analysis_opening_message(session, thread=thread, tenant_id=tenant_id)
        thread_snapshot = _serialize_thread(thread)
    except Exception:
        logger.exception("opening brief seeding failed thread_id=%s portal_id=%s", thread_id_val, portal_id_val)

    msgs = (
        await session.execute(
            select(AgentMessage)
            .where(AgentMessage.thread_id == thread_id_val, AgentMessage.tenant_id == tenant_id)
            .order_by(
                AgentMessage.created_at.asc(),
                case((AgentMessage.role == "user", 0), else_=1).asc(),
                AgentMessage.id.asc(),
            )
            .limit(100)
        )
    ).scalars().all()
    msg_ids = [m.id for m in msgs]
    cits_by_msg: Dict[uuid.UUID, List[Dict[str, Any]]] = {}
    if msg_ids:
        cits = (
            await session.execute(
                select(AgentCitation).where(
                    AgentCitation.message_id.in_(msg_ids),
                    AgentCitation.tenant_id == tenant_id,
                )
            )
        ).scalars().all()
        for c in cits:
            cits_by_msg.setdefault(c.message_id, []).append({
                "id": str(c.id),
                "source_type": c.source_type,
                "source_ref": c.source_ref,
                "page_or_article": c.page_or_article,
                "excerpt_preview": c.excerpt_preview,
                "verification_status": c.verification_status,
                "verified": c.verified,
            })
    _HIDDEN_PLACEHOLDERS = {"[Session vocale]", "[Réponse vocale interrompue]"}
    visible_msgs = [
        m for m in msgs
        if not (
            isinstance(m.gate_json, dict) and m.gate_json.get("hidden_billing_only")
        )
        and not (
            m.role == "assistant"
            and (m.content or "").strip() in _HIDDEN_PLACEHOLDERS
            and not (isinstance(m.gate_json, dict) and m.gate_json.get("ui_cards"))
        )
    ]
    return {
        "thread": thread_snapshot,
        "messages": [
            {**_serialize_message(m), "citations": cits_by_msg.get(m.id, [])}
            for m in visible_msgs
        ],
    }


@router.get("/api/agent/threads")
async def list_agent_threads(
    portal_id: Optional[int] = Query(None),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    user_id = _resolve_user_uuid(user)
    stmt = select(AgentThread).where(
        AgentThread.tenant_id == tenant_id,
        AgentThread.user_id == user_id,
        AgentThread.deleted_at.is_(None),
    )
    if portal_id is not None:
        stmt = stmt.where(AgentThread.portal_id == portal_id)
    stmt = stmt.order_by(desc(AgentThread.updated_at)).limit(30)
    rows = (await session.execute(stmt)).scalars().all()
    return {"threads": [_serialize_thread(r) for r in rows]}


@router.post("/api/agent/threads")
async def create_agent_thread(
    payload: ThreadCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    user_id = _resolve_user_uuid(user)
    await _ensure_agent_enabled(session, user, tenant_id)

    thread = AgentThread(
        tenant_id=tenant_id,
        user_id=user_id,
        portal_id=payload.portal_id,
        lot_num=payload.lot_num,
        active_profile_slug=payload.active_profile_slug or getattr(user, "default_profile", None),
        scope_mode="offer" if payload.portal_id is not None else "general",
        title=payload.title or (f"Offre #{payload.portal_id}" if payload.portal_id else "Discussion générale"),
    )
    session.add(thread)
    await session.flush()
    return {"thread": _serialize_thread(thread)}


@router.delete("/api/agent/threads/{thread_id}")
async def delete_agent_thread(
    thread_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Cascade-delete thread transcript & summaries (does not affect approved bid documents)."""
    tenant_id = _resolve_tenant_uuid(user)
    user_id = _resolve_user_uuid(user)
    stmt = select(AgentThread).where(
        AgentThread.id == thread_id,
        AgentThread.tenant_id == tenant_id,
        AgentThread.user_id == user_id,
    )
    thread = (await session.execute(stmt)).scalar_one_or_none()
    if thread is None:
        raise HTTPException(status_code=404, detail="Conversation introuvable.")
    await session.delete(thread)
    await session.flush()
    return {"deleted": True, "thread_id": str(thread_id)}


@router.post("/api/agent/threads/{thread_id}/messages")
async def send_agent_message_sse(
    thread_id: uuid.UUID,
    payload: MessageCreateRequest,
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    tenant_id = _resolve_tenant_uuid(user)
    user_id = _resolve_user_uuid(user)
    is_platform_admin = bool(getattr(user, "is_platform_admin", False))

    # Acquire & release validation session BEFORE returning StreamingResponse so the
    # SSE stream never holds two DB connections or leaves an idle-in-transaction row
    # lock on `agent_threads` while `run_agent_turn` updates the same thread.
    async with tenant_db_session(tenant_id, is_platform_admin=is_platform_admin) as session:
        await _ensure_agent_enabled(session, user, tenant_id)

        thread = (
            await session.execute(
                select(AgentThread).where(
                    AgentThread.id == thread_id,
                    AgentThread.tenant_id == tenant_id,
                    AgentThread.user_id == user_id,
                    AgentThread.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if thread is None:
            raise HTTPException(status_code=404, detail="Conversation introuvable.")

        if payload.lot_num is not None:
            thread.lot_num = payload.lot_num

        try:
            cfg = await load_ai_runtime_config(session)
            budget = await check_agent_daily_budget(
                session,
                tenant_id=tenant_id,
                daily_usd_cap=float(cfg.get("agent_provisional_daily_usd_cap") or 1.0),
                is_platform_admin=is_platform_admin,
            )
        except Exception:
            logger.exception("Budget/config check failed for thread_id=%s — allowing turn gracefully", thread_id)
            budget = {"allowed": True}
        if not budget["allowed"]:
            raise HTTPException(
                status_code=429,
                detail="Plafond quotidien provisoire atteint pour l'assistant IA. Réessayez demain ou utilisez la page d'analyse.",
            )

    credit_estimate = {
        "v": 1,
        "cost_tier": "standard",
        "unlimited": is_platform_admin,
        "remaining_usd": (
            round(max(0.0, float(budget.get("cap_usd", 0.0)) - float(budget.get("spend_usd", 0.0))), 4)
            if (not is_platform_admin and budget.get("cap_usd") is not None)
            else None
        ),
    }

    async def _sse_stream() -> AsyncGenerator[str, None]:
        def _ev(name: str, data: Any) -> str:
            payload_out = {"v": 1, **data} if isinstance(data, dict) and "v" not in data else data
            return f"event: {name}\ndata: {json.dumps(payload_out, ensure_ascii=False, default=str)}\n\n"

        yield _ev("credit_estimate", credit_estimate)
        yield _ev("status", {"step": "start", "label": "Analyse de votre question…"})

        q: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue()

        async def _on_status(step: str, label: str) -> None:
            await q.put({"step": step, "label": label})

        async def _run() -> Dict[str, Any]:
            try:
                async with tenant_db_session(tenant_id, is_platform_admin=is_platform_admin) as run_session:
                    run_thread = (
                        await run_session.execute(
                            select(AgentThread).where(
                                AgentThread.id == thread_id,
                                AgentThread.tenant_id == tenant_id,
                                AgentThread.user_id == user_id,
                                AgentThread.deleted_at.is_(None),
                            )
                        )
                    ).scalar_one_or_none()
                    if run_thread is None:
                        raise RuntimeError("Conversation introuvable.")
                    if payload.lot_num is not None:
                        run_thread.lot_num = payload.lot_num
                    kwargs: Dict[str, Any] = {
                        "thread": run_thread,
                        "user": user,
                        "tenant_id": tenant_id,
                        "user_message": payload.content,
                        "idempotency_key": payload.idempotency_key,
                        "quick_action_id": payload.quick_action_id,
                        "viewport_hint": payload.viewport_hint,
                        "requested_profile_slug": payload.active_profile_slug,
                    }
                    _turn_params = inspect.signature(run_agent_turn).parameters
                    if "on_status" in _turn_params:
                        kwargs["on_status"] = _on_status
                    if "page_ctx" in _turn_params:
                        kwargs["page_ctx"] = payload.page_ctx
                    if payload.deepen_message_id is not None and "deepen_target_message_id" in _turn_params:
                        kwargs["deepen_target_message_id"] = payload.deepen_message_id
                        kwargs["deepen_mode"] = True
                    return await run_agent_turn(run_session, **kwargs)
            except Exception:
                logger.exception("Unhandled error in send_agent_message_sse thread_id=%s", thread_id)
                ref = f"req_{uuid.uuid4().hex[:6]}"
                friendly_msg = (
                    "Je rencontre un souci technique momentané pour répondre à cette question. "
                    f"Réessayez dans quelques secondes ou consultez directement le rapport de l'offre. (Réf. {ref})"
                )
                return {
                    "replayed": False,
                    "degraded": True,
                    "request_id": ref,
                    "error_info": {
                        "code": "INTERNAL",
                        "retryable": True,
                        "ref": ref,
                        "stage": "route",
                        "message": friendly_msg,
                    },
                    "assistant_message": None,
                    "citations": [],
                }
            finally:
                await q.put(None)

        task = asyncio.create_task(_run())
        while True:
            st = await q.get()
            if st is None:
                break
            yield _ev("status", st)
        result = await task

        if result.get("gate"):
            yield _ev("gate", result["gate"])
        if result.get("context_update"):
            yield _ev("context_update", result["context_update"])
        if result.get("analysis_cta"):
            yield _ev("analysis_cta", result["analysis_cta"])
        if result.get("decision_suggestion"):
            yield _ev("decision_suggestion", result["decision_suggestion"])
        for rf in result.get("risk_flags") or []:
            yield _ev("risk_flag", rf)
        for card in result.get("entity_cards") or []:
            yield _ev("entity_card", card)
        for ca in result.get("confirm_actions") or []:
            yield _ev("confirm_action", ca)
        for action in result.get("ui_actions") or []:
            yield _ev("ui_action", action)
        for act_ev in result.get("action_events") or []:
            if isinstance(act_ev, dict) and act_ev.get("event"):
                yield _ev(str(act_ev["event"]), act_ev.get("data") or {})
        if result.get("error_info"):
            yield _ev("error", result["error_info"])
        asst = result.get("assistant_message")
        if asst:
            yield _ev("message", asst)
        for cit in result.get("citations") or []:
            yield _ev("citation", cit)
        if result.get("credit_receipt"):
            yield _ev("credit_receipt", result["credit_receipt"])
        if result.get("followups") and not result.get("error_info"):
            yield _ev("followups", result["followups"])
        if is_platform_admin and result.get("usage"):
            yield _ev("usage", result["usage"])
        yield _ev(
            "done",
            {
                "replayed": bool(result.get("replayed")),
                "degraded": bool(result.get("degraded")),
                "request_id": result.get("request_id"),
                "disclaimer": "Indicatif — ne constitue pas un avis juridique.",
            },
        )

    return StreamingResponse(_sse_stream(), media_type="text/event-stream")


@router.post("/api/agent/overrides")
async def record_agent_override(
    payload: OverrideCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Log when a user rejects or adjusts an agent suggestion to improve future scoring."""
    tenant_id = _resolve_tenant_uuid(user)
    row = AgentKnowledgeGap(
        tenant_id=tenant_id,
        portal_id=payload.portal_id,
        category=f"override:{payload.override_kind}"[:48],
        question=f"Suggested={payload.suggested_value or '—'} | Choice={payload.user_choice or '—'}"[:500],
        missing_info=(payload.reason or "")[:400] or None,
        status="open",
    )
    session.add(row)
    await session.flush()
    return {"recorded": True, "id": str(row.id)}


@router.get("/api/agent/messages/{message_id}")
async def get_agent_message(
    message_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Reload/resume message after mobile tab backgrounding or dropped SSE."""
    tenant_id = _resolve_tenant_uuid(user)
    msg = (
        await session.execute(
            select(AgentMessage).where(
                AgentMessage.id == message_id,
                AgentMessage.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if msg is None:
        raise HTTPException(status_code=404, detail="Message introuvable.")
    cits = (
        await session.execute(
            select(AgentCitation).where(
                AgentCitation.message_id == msg.id,
                AgentCitation.tenant_id == tenant_id,
            )
        )
    ).scalars().all()
    return {
        "message": _serialize_message(msg),
        "citations": [
            {
                "id": str(c.id),
                "source_type": c.source_type,
                "source_ref": c.source_ref,
                "page_or_article": c.page_or_article,
                "excerpt_preview": c.excerpt_preview,
                "verification_status": c.verification_status,
                "verified": c.verified,
            }
            for c in cits
        ],
    }


@router.get("/api/agent/sources/{citation_id}")
async def get_agent_citation_source(
    citation_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    cit = (
        await session.execute(
            select(AgentCitation).where(
                AgentCitation.id == citation_id,
                AgentCitation.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if cit is None:
        raise HTTPException(status_code=404, detail="Source introuvable.")
    return {
        "id": str(cit.id),
        "source_type": cit.source_type,
        "source_ref": cit.source_ref,
        "page_or_article": cit.page_or_article,
        "excerpt_preview": cit.excerpt_preview,
        "verification_status": cit.verification_status,
        "verified": cit.verified,
    }


@router.post("/api/agent/messages/{message_id}/feedback")
async def submit_agent_feedback(
    message_id: uuid.UUID,
    payload: FeedbackCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    user_id = _resolve_user_uuid(user)
    msg = (
        await session.execute(
            select(AgentMessage).where(
                AgentMessage.id == message_id,
                AgentMessage.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if msg is None:
        raise HTTPException(status_code=404, detail="Message introuvable.")
    fb = AgentFeedback(
        message_id=msg.id,
        tenant_id=tenant_id,
        user_id=user_id,
        rating=payload.rating,
        reason=payload.reason,
        comment=payload.comment,
        flagged_for_review=payload.flagged_for_review,
    )
    session.add(fb)
    await session.flush()
    return {"saved": True, "feedback_id": str(fb.id)}


@router.get("/api/admin/agent/telemetry")
async def get_agent_telemetry(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    msg_filter = [] if getattr(user, "is_platform_admin", False) else [AgentMessage.tenant_id == tenant_id]
    inj_filter = [] if getattr(user, "is_platform_admin", False) else [AgentInjectionEvent.tenant_id == tenant_id]
    gap_filter = [] if getattr(user, "is_platform_admin", False) else [AgentKnowledgeGap.tenant_id == tenant_id]

    total_msgs = int((await session.execute(select(func.count(AgentMessage.id)).where(*msg_filter))).scalar() or 0)
    refused_msgs = int(
        (await session.execute(select(func.count(AgentMessage.id)).where(AgentMessage.status == "refused", *msg_filter))).scalar() or 0
    )
    total_cost = float((await session.execute(select(func.coalesce(func.sum(AgentMessage.cost_usd), 0.0)).where(*msg_filter))).scalar() or 0.0)
    injection_count = int((await session.execute(select(func.count(AgentInjectionEvent.id)).where(*inj_filter))).scalar() or 0)
    open_gaps = int(
        (await session.execute(select(func.count(AgentKnowledgeGap.id)).where(AgentKnowledgeGap.status == "open", *gap_filter))).scalar() or 0
    )
    return {
        "total_messages": total_msgs,
        "refused_messages": refused_msgs,
        "refusal_rate": round(refused_msgs / total_msgs, 4) if total_msgs else 0.0,
        "total_cost_usd": round(total_cost, 6),
        "injection_events": injection_count,
        "open_knowledge_gaps": open_gaps,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/api/agent/actions/{action_id}/confirm")
async def confirm_agent_action(
    action_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Fallback REST endpoint to confirm & atomically apply a server-side proposal."""
    from src.engine.agent.actions import apply_action

    tenant_id = _resolve_tenant_uuid(user)
    res = await apply_action(session, action_id, tenant_id=tenant_id, require_spoken=False)
    if not res.get("ok"):
        code = 404 if res.get("error") == "not_found" else 409
        raise HTTPException(status_code=code, detail=res.get("error") or "Impossible d'appliquer l'action.")
    await session.commit()
    return res


@router.post("/api/agent/actions/{action_id}/reject")
async def reject_agent_action(
    action_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Fallback REST endpoint to reject a pending server-side proposal."""
    from src.engine.agent.actions import reject_action

    tenant_id = _resolve_tenant_uuid(user)
    res = await reject_action(session, action_id, tenant_id=tenant_id)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail="Action introuvable.")
    await session.commit()
    return res


@router.post("/api/agent/actions/{action_id}/undo")
async def undo_agent_action(
    action_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Fallback REST endpoint to undo the last applied tier <= 2 proposal."""
    from src.engine.agent.actions import undo_action

    tenant_id = _resolve_tenant_uuid(user)
    res = await undo_action(session, action_id, tenant_id=tenant_id)
    if not res.get("ok"):
        code = 404 if res.get("error") == "not_found" else 409
        raise HTTPException(status_code=code, detail=res.get("error") or "Impossible d'annuler l'action.")
    await session.commit()
    return res
