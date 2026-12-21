"""FastAPI WebSocket proxy for Moustashar AI Gemini Live audio beta (`/ws/agent/live`).

Authenticates via the exact same `bergag_session` HttpOnly cookie / Bearer token as REST routes,
enforces the `live_voice_enabled` feature flag, daily tenant budget, idle timeout (2 min),
hard session duration cap (10 min), and strictly read-only tool execution.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, Dict, Optional
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from src.api.auth import _resolve_user_by_email, verify_session_token
from src.config.settings import settings
from src.database.session import async_session_factory, tenant_db_session
from src.engine.agent.budget import check_agent_daily_budget
from src.engine.agent.live_voice import (
    LIVE_IDLE_TIMEOUT_SECONDS,
    LIVE_MAX_SESSION_SECONDS,
    LIVE_VOICE_DEFAULT_MODEL,
    build_live_tool_declarations,
    build_live_voice_system_prompt,
    execute_live_tool_call,
    is_live_voice_enabled,
)
from src.engine.ai_runner import load_ai_runtime_config

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Agent Live Voice"])


async def _authenticate_ws(websocket: WebSocket):
    """Resolve authenticated User from Bearer header or `bergag_session` cookie."""
    auth_header = websocket.headers.get("authorization") or ""
    cookie_token = websocket.cookies.get("bergag_session") or ""
    raw_token = (
        auth_header.replace("Bearer ", "").strip()
        if auth_header.startswith("Bearer ")
        else cookie_token.strip()
    )
    if not raw_token:
        return None
    payload = verify_session_token(raw_token)
    if not payload or not payload.get("email"):
        return None
    async with async_session_factory() as session:
        try:
            return await _resolve_user_by_email(
                email=str(payload["email"]),
                role=str(payload.get("role") or "viewer"),
                session=session,
                token_payload=payload,
            )
        except Exception:
            return None


def _to_genai_tool_declarations(schemas: list[Dict[str, Any]]) -> list[Any]:
    from google.genai import types

    decls = []
    for s in schemas:
        decls.append(
            types.FunctionDeclaration(
                name=s["name"],
                description=s["description"],
                parameters=s.get("parameters"),
            )
        )
    return [types.Tool(function_declarations=decls)] if decls else []


@router.websocket("/ws/agent/live")
async def agent_live_voice_ws(websocket: WebSocket) -> None:
    """Bidirectional audio conversation proxied to Gemini Live API."""
    await websocket.accept()

    user = await _authenticate_ws(websocket)
    if user is None:
        await websocket.send_json({"type": "error", "code": "UNAUTHORIZED", "message": "Authentification requise."})
        await websocket.close(code=4401)
        return

    try:
        tenant_id = user.tenant_id if isinstance(user.tenant_id, uuid.UUID) else uuid.UUID(str(user.tenant_id))
        user_id = user.id if isinstance(user.id, uuid.UUID) else uuid.UUID(str(user.id))
    except Exception:
        await websocket.send_json({"type": "error", "code": "INVALID_TENANT", "message": "Compte invalide."})
        await websocket.close(code=4401)
        return

    is_super = bool(getattr(user, "is_platform_admin", False))
    async with async_session_factory() as session:
        cfg = await load_ai_runtime_config(session)
        enabled = is_live_voice_enabled(cfg, tenant_id=str(tenant_id), is_platform_admin=is_super)
        api_key = (settings.gemini_api_key or "").strip()
        if not enabled:
            await websocket.send_json({
                "type": "error",
                "code": "LIVE_VOICE_DISABLED",
                "message": "Le mode vocal Live n'est pas encore activé pour ce compte.",
            })
            await websocket.close(code=4403)
            return
        if not api_key:
            await websocket.send_json({
                "type": "error",
                "code": "NO_PROVIDER_KEY",
                "message": "Clé API IA non configurée sur le serveur.",
            })
            await websocket.close(code=4503)
            return

        budget = await check_agent_daily_budget(
            session,
            tenant_id=tenant_id,
            daily_usd_cap=float(cfg.get("agent_provisional_daily_usd_cap") or 1.0),
            is_platform_admin=is_super,
        )
        if not budget.get("allowed", True):
            await websocket.send_json({
                "type": "error",
                "code": "QUOTA_DAILY",
                "message": "Quota quotidien atteint — réessayez demain.",
            })
            await websocket.close(code=4429)
            return

    # Optional offer context from query params (validated server-side)
    qp = websocket.query_params
    portal_id: Optional[int] = None
    if qp.get("portal_id"):
        try:
            portal_id = int(qp["portal_id"])
        except ValueError:
            portal_id = None
    lot_num: Optional[int] = None
    if qp.get("lot_num"):
        try:
            lot_num = int(qp["lot_num"])
        except ValueError:
            lot_num = None

    allowed_profiles = list(getattr(user, "allowed_profiles", None) or [])
    requested_profile = (qp.get("profile") or "").strip() or None
    active_profile = (
        requested_profile
        if requested_profile and (not allowed_profiles or requested_profile in allowed_profiles)
        else (getattr(user, "default_profile", None) or (allowed_profiles[0] if allowed_profiles else None))
    )

    live_model = str(cfg.get("agent_live_model") or LIVE_VOICE_DEFAULT_MODEL)
    ao_award_regime = str(cfg.get("ao_award_regime") or "mieux_disant")
    tool_schemas = build_live_tool_declarations()
    system_prompt = build_live_voice_system_prompt(
        portal_id=portal_id,
        lot_num=lot_num,
        active_profile_slug=active_profile,
        ao_award_regime=ao_award_regime,
    )

    try:
        from google import genai
        from google.genai import types
    except Exception:
        await websocket.send_json({
            "type": "error",
            "code": "SDK_UNAVAILABLE",
            "message": "Module vocal indisponible sur le serveur.",
        })
        await websocket.close(code=4503)
        return

    client = genai.Client(api_key=api_key)
    live_config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_prompt,
        tools=_to_genai_tool_declarations(tool_schemas),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )

    started_at = time.monotonic()
    last_activity = started_at
    closed = asyncio.Event()

    try:
        async with client.aio.live.connect(model=live_model, config=live_config) as live_session:
            await websocket.send_json({
                "type": "session_ready",
                "model": live_model,
                "portal_id": portal_id,
                "lot_num": lot_num,
                "tools": [s["name"] for s in tool_schemas],
                "max_seconds": LIVE_MAX_SESSION_SECONDS,
                "idle_seconds": LIVE_IDLE_TIMEOUT_SECONDS,
            })

            async def _pump_client_to_gemini() -> None:
                nonlocal last_activity
                try:
                    while not closed.is_set():
                        raw = await websocket.receive_text()
                        last_activity = time.monotonic()
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "close":
                            closed.set()
                            return
                        if mtype == "audio" and msg.get("data"):
                            pcm = base64.b64decode(msg["data"])
                            await live_session.send_realtime_input(
                                audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                            )
                        elif mtype == "text" and msg.get("text"):
                            await live_session.send_client_content(
                                turns={"role": "user", "parts": [{"text": str(msg["text"])[:1000]}]},
                                turn_complete=True,
                            )
                        elif mtype == "end_turn":
                            await live_session.send_realtime_input(audio_stream_end=True)
                except WebSocketDisconnect:
                    closed.set()
                except Exception as exc:
                    logger.debug("[LiveVoice] client->gemini ended: %s", type(exc).__name__)
                    closed.set()

            async def _pump_gemini_to_client() -> None:
                nonlocal last_activity
                try:
                    async for resp in live_session.receive():
                        if closed.is_set():
                            return
                        last_activity = time.monotonic()

                        sc = getattr(resp, "server_content", None)
                        if sc is not None:
                            if getattr(sc, "interrupted", False):
                                await websocket.send_json({"type": "interrupted"})
                            in_tr = getattr(sc, "input_transcription", None)
                            if in_tr and getattr(in_tr, "text", None):
                                await websocket.send_json({
                                    "type": "transcript",
                                    "role": "user",
                                    "text": str(in_tr.text),
                                    "final": bool(getattr(in_tr, "finished", False)),
                                })
                            out_tr = getattr(sc, "output_transcription", None)
                            if out_tr and getattr(out_tr, "text", None):
                                await websocket.send_json({
                                    "type": "transcript",
                                    "role": "assistant",
                                    "text": str(out_tr.text),
                                    "final": bool(getattr(out_tr, "finished", False)),
                                })
                            mt = getattr(sc, "model_turn", None)
                            if mt and getattr(mt, "parts", None):
                                for part in mt.parts:
                                    inline = getattr(part, "inline_data", None)
                                    if inline and getattr(inline, "data", None):
                                        b64 = base64.b64encode(inline.data).decode("ascii")
                                        await websocket.send_json({"type": "audio", "data": b64})
                                    elif getattr(part, "text", None):
                                        await websocket.send_json({
                                            "type": "transcript",
                                            "role": "assistant",
                                            "text": str(part.text),
                                            "final": False,
                                        })
                            if getattr(sc, "turn_complete", False):
                                await websocket.send_json({"type": "turn_complete"})

                        tc = getattr(resp, "tool_call", None)
                        if tc and getattr(tc, "function_calls", None):
                            fn_responses = []
                            for fc in tc.function_calls:
                                fname = str(getattr(fc, "name", "") or "")
                                fargs = dict(getattr(fc, "args", None) or {})
                                fcid = getattr(fc, "id", None)
                                await websocket.send_json({"type": "tool_start", "name": fname})
                                out = await execute_live_tool_call(
                                    name=fname,
                                    args=fargs,
                                    tenant_id=tenant_id,
                                    user_id=user_id,
                                    role=str(getattr(user, "role", "viewer")),
                                    allowed_profiles=allowed_profiles,
                                    active_profile_slug=active_profile,
                                    portal_id=portal_id,
                                    lot_num=lot_num,
                                    session_factory=tenant_db_session,
                                )
                                await websocket.send_json({
                                    "type": "tool_result",
                                    "name": fname,
                                    "ok": bool(out.get("ok")),
                                    "summary": out.get("summary"),
                                    "card": out.get("card"),
                                    "citations": out.get("citations") or [],
                                })
                                payload = out.get("result") if out.get("ok") else {"error": out.get("error")}
                                safe_payload = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
                                fn_responses.append(
                                    types.FunctionResponse(
                                        id=fcid,
                                        name=fname,
                                        response={"result": safe_payload},
                                    )
                                )
                            await live_session.send_tool_response(function_responses=fn_responses)
                except Exception as exc:
                    logger.debug("[LiveVoice] gemini->client ended: %s: %s", type(exc).__name__, str(exc)[:180])
                    closed.set()

            async def _watchdog() -> None:
                while not closed.is_set():
                    await asyncio.sleep(5)
                    now_m = time.monotonic()
                    if (now_m - started_at) >= LIVE_MAX_SESSION_SECONDS:
                        try:
                            await websocket.send_json({
                                "type": "error",
                                "code": "MAX_DURATION",
                                "message": "Session vocale terminée (limite 10 min atteinte).",
                            })
                        except Exception:
                            pass
                        closed.set()
                        return
                    if (now_m - last_activity) >= LIVE_IDLE_TIMEOUT_SECONDS:
                        try:
                            await websocket.send_json({
                                "type": "error",
                                "code": "IDLE_TIMEOUT",
                                "message": "Session vocale mise en pause après 2 min d'inactivité.",
                            })
                        except Exception:
                            pass
                        closed.set()
                        return

            tasks = [
                asyncio.create_task(_pump_client_to_gemini()),
                asyncio.create_task(_pump_gemini_to_client()),
                asyncio.create_task(_watchdog()),
            ]
            await closed.wait()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as exc:
        logger.warning("[LiveVoice] session failed: %s: %s", type(exc).__name__, str(exc)[:240])
        try:
            await websocket.send_json({
                "type": "error",
                "code": "LIVE_UNAVAILABLE",
                "message": "Service vocal Live temporairement indisponible — vous pouvez continuer par écrit.",
            })
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
