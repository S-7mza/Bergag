"""Offline unit tests for Moustashar AI Gemini Live voice beta (Slice 3)."""

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch
import uuid

import pytest

from src.engine.agent.live_voice import (
    LIVE_VOICE_ALLOWED_TOOLS,
    build_live_tool_declarations,
    build_live_voice_system_prompt,
    build_visual_card_from_tool,
    execute_live_tool_call,
    is_live_voice_enabled,
)


def test_live_voice_feature_flag_defaults_off():
    assert is_live_voice_enabled({}, tenant_id="t1") is False
    assert is_live_voice_enabled({"live_voice_enabled": False}, tenant_id="t1", is_platform_admin=True) is False
    assert is_live_voice_enabled({"live_voice_enabled": True}, tenant_id="t1") is True
    assert is_live_voice_enabled({"live_voice_enabled_tenants": ["t1"]}, tenant_id="t1") is True
    assert is_live_voice_enabled({"live_voice_enabled_tenants": ["t2"]}, tenant_id="t1") is False
    assert is_live_voice_enabled({"live_voice_admin_enabled": True}, tenant_id="t1", is_platform_admin=True) is True


def test_live_voice_tools_strictly_read_only_and_hide_tenant():
    assert "find_similar_offers_and_awards" in LIVE_VOICE_ALLOWED_TOOLS
    assert "update_quote_pricing" not in LIVE_VOICE_ALLOWED_TOOLS
    assert "log_knowledge_gap" not in LIVE_VOICE_ALLOWED_TOOLS
    # Notification watch/reminder tools are now Tier 1 propose-only confirmation cards (never write directly)
    assert "propose_notification_watch" in LIVE_VOICE_ALLOWED_TOOLS
    assert "watch_entity" in LIVE_VOICE_ALLOWED_TOOLS

    decls = build_live_tool_declarations()
    names = [d["name"] for d in decls]
    assert "find_similar_offers_and_awards" in names
    assert "update_quote_pricing" not in names
    for d in decls:
        props = (d.get("parameters") or {}).get("properties") or {}
        assert "tenant_id" not in props
        assert "user_id" not in props


def test_live_voice_system_prompt_rules():
    p = build_live_voice_system_prompt(portal_id=434071, lot_num=1, active_profile_slug="it")
    assert "434071" in p
    assert "find_similar_offers_and_awards" in p
    assert "lecture seule" in p.lower()
    assert "indicatif" in p.lower()


@pytest.mark.asyncio
async def test_live_voice_blocks_write_tool_and_builds_similarity_card():
    tid = uuid.uuid4()
    uid = uuid.uuid4()

    @asynccontextmanager
    async def _fake_session_factory(tenant_id=None):
        assert tenant_id == tid
        yield object()

    blocked = await execute_live_tool_call(
        name="update_quote_pricing",
        args={"portal_id": 434071, "target_margin_pct": 10},
        tenant_id=tid,
        user_id=uid,
        role="owner",
        allowed_profiles=["it"],
        active_profile_slug="it",
        portal_id=434071,
        lot_num=None,
        session_factory=_fake_session_factory,
    )
    assert blocked["ok"] is False
    assert "read-only" in blocked["error"].lower()

    fake_sim = {
        "found": True,
        "matching_mode": "hybrid_pgvector_cosine",
        "price_corridor": {"sample_size": 4, "min_mad": 40000, "median_mad": 52000, "max_mad": 65000, "confidence": "Moyenne"},
        "active_similar_offers": [
            {"portal_id": 999, "reference": "15/2026", "title": "Vidéosurveillance", "deadline_at_casa": "30/12/2026 12:00", "similarity_pct": 78.4, "url": "/avis/999"}
        ],
        "closed_similar_awards": [
            {"reference": "04/2026", "title": "Caméras IP", "winner_name": "STE X", "amount_ttc_mad": 52000, "award_date": "10/09/2026", "similarity_pct": 81.0}
        ],
    }
    with patch("src.engine.agent.live_voice.execute_tool", new=AsyncMock(return_value=fake_sim)):
        ok = await execute_live_tool_call(
            name="find_similar_offers_and_awards",
            args={"portal_id": 434071},
            tenant_id=tid,
            user_id=uid,
            role="owner",
            allowed_profiles=["it"],
            active_profile_slug="it",
            portal_id=434071,
            lot_num=None,
            session_factory=_fake_session_factory,
        )
    assert ok["ok"] is True
    assert "52,000 MAD" in ok["summary"]
    assert ok["card"]["kind"] == "similarity"
    assert ok["card"]["matching_mode"] == "hybrid_pgvector_cosine"
    assert ok["card"]["price_corridor"]["sample_size"] == 4
    assert ok["card"]["active_offers"][0]["url"] == "/avis/999"


def test_live_voice_ws_route_mounted_and_ui_present():
    from src.api.main import app

    def _collect_paths(routes):
        found = set()
        for r in routes:
            p = getattr(r, "path", "")
            if p:
                found.add(p)
            sub = getattr(r, "routes", None)
            if sub:
                found.update(_collect_paths(sub))
            orig = getattr(r, "original_router", None)
            if orig is not None and getattr(orig, "routes", None):
                found.update(_collect_paths(orig.routes))
        return found

    ws_paths = _collect_paths(app.routes)
    assert "/ws/agent/live" in ws_paths

    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    assert "bergag-agent-voice-btn" in drawer
    assert "bergag-agent-voice-bar" in drawer
    assert "agent_live_voice.js" in drawer

    assert build_visual_card_from_tool("calc", {"result": 42}) is None


def test_live_voice_slice35_cost_metering_and_transcript_spacing():
    from src.engine.agent.live_voice import estimate_live_audio_cost_usd, normalize_transcript_chunk

    tok_in, tok_out, cost = estimate_live_audio_cost_usd(10.0, 20.0)
    assert tok_in == 250
    assert tok_out == 500
    assert cost > 0.0

    # Zero / negative inputs clamp cleanly
    assert estimate_live_audio_cost_usd(-5.0, 0.0) == (0, 0, 0.0)

    # Preserve Gemini's own whitespace verbatim so sub-word chunks never split ("cor"+"re"+"ction" -> "correction")
    assert normalize_transcript_chunk("cor", "rection") == "correction"
    assert normalize_transcript_chunk("Bonjour ", "comment") == "Bonjour comment"
    assert normalize_transcript_chunk("Bonjour", ", ça va") == "Bonjour, ça va"
    assert normalize_transcript_chunk("Bonjour ", "ça va") == "Bonjour ça va"
    assert normalize_transcript_chunk("", " Salut") == "Salut"


def test_live_voice_slice35_ui_audio_and_global_base_include():
    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    assert "bergag-agent-voice-meter" in drawer
    assert "bergag-agent-voice-timer" in drawer
    assert "bergag-agent-voice-mute" in drawer

    js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "echoCancellation: true" in js
    assert "noiseSuppression: false" in js
    assert "autoGainControl: false" in js
    assert "noiseSuppression: true" not in js
    assert "autoGainControl: true" not in js
    assert "AudioWorkletNode" in js
    assert "createAnalyser" in js
    assert "is-speaking" in js
    assert "is-listening" in js
    assert "is-thinking" in js

    base = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert 'partials/agent_chat_drawer.html' in base

    # Ensure child templates no longer duplicate the include
    for page in ("ao_detail.html", "avis_detail.html", "dossier_prep.html", "offer_analysis.html"):
        txt = Path(f"src/api/templates/pages/{page}").read_text(encoding="utf-8")
        assert 'partials/agent_chat_drawer.html' not in txt, f"duplicate include in {page}"


@pytest.mark.asyncio
async def test_live_voice_ws_auth_matches_resolve_user_signature_and_config_merge():
    from types import SimpleNamespace
    from src.api.routes.agent_live import _authenticate_ws
    from src.engine.agent.live_voice import LIVE_VOICE_DEFAULT_MODEL, normalize_live_voice_model
    from src.engine.ai_runner import merge_runtime_config

    assert normalize_live_voice_model("gemini-2.5-flash-native-audio-preview") == "gemini-2.5-flash-native-audio-preview-12-2025"
    assert normalize_live_voice_model(None) == "gemini-4-live"
    assert normalize_live_voice_model(None) == LIVE_VOICE_DEFAULT_MODEL
    assert normalize_live_voice_model("custom-live-model") == "custom-live-model"

    # 1. merge_runtime_config MUST preserve all live_voice_* keys
    merged = merge_runtime_config({
        "live_voice_enabled": False,
        "live_voice_admin_enabled": True,
        "live_voice_enabled_tenants": ["t1"],
        "agent_live_model": "gemini-2.5-flash-native-audio-preview-12-2025",
    })
    assert merged["live_voice_admin_enabled"] is True
    assert merged["live_voice_enabled_tenants"] == ["t1"]
    assert merged["agent_live_model"] == "gemini-2.5-flash-native-audio-preview-12-2025"
    # Admin beta works even when global default live_voice_enabled is False
    assert is_live_voice_enabled(merged, tenant_id="other", is_platform_admin=True) is True
    assert is_live_voice_enabled(merged, tenant_id="other", is_platform_admin=False) is False

    # 2. _authenticate_ws calls _resolve_user_by_email with its real (user_email, session, *, token_payload) signature
    fake_user = SimpleNamespace(email="admin@bergag.ma", is_platform_admin=True)
    ws = SimpleNamespace(headers={}, cookies={"bergag_session": "tok123"}, query_params={})

    @asynccontextmanager
    async def _fake_session_ctx():
        yield "fake_db_session"

    async def _strict_resolve(user_email, session, *, token_payload=None):
        assert user_email == "admin@bergag.ma"
        assert session == "fake_db_session"
        assert token_payload["email"].lower() == "admin@bergag.ma"
        return fake_user

    with (
        patch("src.api.routes.agent_live.verify_session_token", return_value={"email": "ADMIN@bergag.ma"}),
        patch("src.api.routes.agent_live.async_session_factory", side_effect=_fake_session_ctx),
        patch("src.api.routes.agent_live._resolve_user_by_email", side_effect=_strict_resolve),
    ):
        resolved = await _authenticate_ws(ws)
    assert resolved is fake_user

    # 3. File-scoped tokens are rejected
    with patch("src.api.routes.agent_live.verify_session_token", return_value={"email": "a@b.c", "typ": "file"}):
        assert await _authenticate_ws(ws) is None

    # 4. Query param ?token= works when cookie & header are absent
    ws_q = SimpleNamespace(headers={}, cookies={}, query_params={"token": "qtok"})
    with (
        patch("src.api.routes.agent_live.verify_session_token", return_value={"email": "admin@bergag.ma"}),
        patch("src.api.routes.agent_live.async_session_factory", side_effect=_fake_session_ctx),
        patch("src.api.routes.agent_live._resolve_user_by_email", side_effect=_strict_resolve),
    ):
        assert await _authenticate_ws(ws_q) is fake_user


def test_live_voice_multiturn_loop_no_thought_leak_and_audio_unlock():
    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert "while not closed.is_set():" in srv
    assert 'getattr(part, "thought", False)' in srv
    assert 'api_version": "v1beta"' in srv
    assert "speech_config" in srv

    js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "function ensurePlaybackContext()" in js
    # Called inside startSession() user gesture to satisfy browser autoplay policy
    assert js.count("ensurePlaybackContext();") >= 2


def test_live_voice_darija_spacing_voice_choice_and_propose_cards():
    from src.engine.agent.live_voice import (
        LIVE_VOICE_DEFAULT_VOICE,
        build_live_voice_system_prompt,
        build_visual_card_from_tool,
        normalize_live_voice_name,
        normalize_transcript_chunk,
    )

    # Arabic sub-word chunks stay joined instead of "شو ف كم ل"
    assert normalize_transcript_chunk("شو", "ف") == "شوف"
    assert normalize_transcript_chunk("اع", "طي") == "اعطي"
    assert normalize_transcript_chunk("شوف ", "كمل") == "شوف كمل"
    # ASCII sub-word chunks stay joined unless Gemini emitted whitespace
    assert normalize_transcript_chunk("To", "utes") == "Toutes"
    assert normalize_transcript_chunk("Bonjour ", "comment") == "Bonjour comment"

    # Voice validation
    assert normalize_live_voice_name("Puck") == "Puck"
    assert normalize_live_voice_name("Charon") == "Charon"
    assert normalize_live_voice_name("UnknownVoice") == LIVE_VOICE_DEFAULT_VOICE

    # Prompt enforces MAD/derhem, consistent Darija register, propose-only cards (no forced blocking ASR tool call)
    prompt = build_live_voice_system_prompt(portal_id=434025, lot_num=None, active_profile_slug="lab")
    assert "propose_quote_update" in prompt
    assert "open_offer_action" in prompt
    assert "dinar" in prompt.lower()
    assert "correct_user_transcript" not in prompt

    # Propose-only & link tools allowed; direct mutation still strictly blocked
    assert "propose_quote_update" in LIVE_VOICE_ALLOWED_TOOLS
    assert "open_offer_action" in LIVE_VOICE_ALLOWED_TOOLS
    assert "update_quote_pricing" not in LIVE_VOICE_ALLOWED_TOOLS

    # Radar visual card
    rcard = build_visual_card_from_tool(
        "get_radar_kpis",
        {
            "found": True,
            "entity_type": "buyer",
            "query": "IAV HASSAN II",
            "sample_count": 50,
            "median_award_mad_sample": 32000,
            "avg_award_mad_sample": 45438,
            "total_awarded_mad_sample": 2271900,
            "top_winners": [{"name": "STE ABC", "count": 5, "total_mad": 150000}],
            "top_sectors": [{"sector": "labo", "count": 12}],
            "radar_url": "/radar/acheteur/IAV%20HASSAN%20II",
        },
    )
    assert rcard["kind"] == "radar"
    assert rcard["radar_url"] == "/radar/acheteur/IAV%20HASSAN%20II"
    assert rcard["top_winners"][0]["name"] == "STE ABC"

    # Confirm-action visual card (propose-only Annexe A update)
    ccard = build_visual_card_from_tool(
        "propose_quote_update",
        {
            "ok": True,
            "summary": "Ligne 01 → 15,000 DH HT",
            "proposed_action": {"type": "update_pricing", "portal_id": 434025, "line_costs_ht": {"1": 15000}},
        },
    )
    assert ccard["kind"] == "confirm_action"
    assert ccard["action"]["line_costs_ht"]["1"] == 15000

    # Link-action visual card (DCE ZIP / Radar)
    lcard = build_visual_card_from_tool(
        "open_offer_action",
        {"ok": True, "title": "Pièces officielles", "label": "Télécharger le DCE (.ZIP)", "url": "/api/tenders/434025/attachment/download"},
    )
    assert lcard["kind"] == "link_action"
    assert lcard["url"] == "/api/tenders/434025/attachment/download"


def test_live_voice_history_cleanup_and_card_rehydration():
    from types import SimpleNamespace
    from src.engine.agent.orchestrator import _serialize_message

    # _serialize_message exposes is_voice, voice_cards, and hidden_billing_only
    msg_hidden = SimpleNamespace(
        id=uuid.uuid4(),
        thread_id=uuid.uuid4(),
        role="assistant",
        content="[Session vocale]",
        language=None,
        script=None,
        viewport_hint=None,
        status="done",
        error_code=None,
        model="gemini-2.5-flash-native-audio-preview-12-2025",
        prompt_version="live-voice-v1",
        input_tokens=10,
        output_tokens=0,
        thinking_tokens=0,
        cached_tokens=0,
        cost_usd=0.001,
        latency_ms=100,
        created_at=None,
        gate_json={"voice": True, "hidden_billing_only": True, "ui_cards": []},
    )
    ser_hidden = _serialize_message(msg_hidden)
    assert ser_hidden["is_voice"] is True
    assert ser_hidden["hidden_billing_only"] is True

    msg_card = SimpleNamespace(**{**msg_hidden.__dict__, "content": "Médiane 15 918 MAD", "gate_json": {"voice": True, "ui_cards": [{"kind": "radar"}]}})
    ser_card = _serialize_message(msg_card)
    assert ser_card["voice_cards"] == [{"kind": "radar"}]
    assert "hidden_billing_only" not in ser_card

    # History endpoint filters billing-only rows
    chat_py = Path("src/api/routes/agent_chat.py").read_text(encoding="utf-8")
    assert "hidden_billing_only" in chat_py
    assert "_HIDDEN_PLACEHOLDERS" in chat_py

    # Frontend re-hydrates voice_cards, renders voice dividers, and hides feedback until hover
    chat_js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert "renderVisualCard" in chat_js
    assert "appendVoiceDivider" in chat_js
    assert "formatCurrencyText" in chat_js
    assert "agent-feedback-bar" in chat_js

    css = Path("src/api/static/css/agent_chat.css").read_text(encoding="utf-8")
    assert ".agent-voice-divider" in css
    assert ".agent-feedback-bar" in css


def test_live_voice_transcript_correction_tool_and_original_popover():
    from types import SimpleNamespace
    from src.engine.agent.live_voice import build_live_tool_declarations, build_live_voice_system_prompt
    from src.engine.agent.orchestrator import _serialize_message

    # Kept in security allowlist for explicit callers, omitted from lean default core set for low latency.
    assert "correct_user_transcript" in LIVE_VOICE_ALLOWED_TOOLS
    decls = {d["name"]: d for d in build_live_tool_declarations(["correct_user_transcript"])}
    assert "correct_user_transcript" in decls
    props = (decls["correct_user_transcript"].get("parameters") or {}).get("properties") or {}
    assert "corrected_text" in props
    assert "tenant_id" not in props

    default_decls = {d["name"]: d for d in build_live_tool_declarations()}
    assert "correct_user_transcript" not in default_decls
    assert len(default_decls) <= 15

    prompt = build_live_voice_system_prompt(portal_id=434025, lot_num=None, active_profile_slug="lab")
    assert len(prompt) <= 3000

    msg = SimpleNamespace(
        id=uuid.uuid4(),
        thread_id=uuid.uuid4(),
        role="user",
        content="قلب على ميكروسكوب binoculaire",
        language="ar",
        script="arabic",
        viewport_hint=None,
        status="done",
        error_code=None,
        model=None,
        prompt_version=None,
        input_tokens=0,
        output_tokens=0,
        thinking_tokens=0,
        cached_tokens=0,
        cost_usd=0.0,
        latency_ms=0,
        created_at=None,
        gate_json={
            "voice": True,
            "original_transcript": "قلب على ميكروسوفت بينير",
            "transcript_correction_reason": "Terme technique corrigé",
        },
    )
    ser = _serialize_message(msg)
    assert ser["original_transcript"] == "قلب على ميكروسوفت بينير"
    assert ser["transcript_correction_reason"] == "Terme technique corrigé"

    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert '"user_transcript_corrected"' in srv
    assert "original_transcript" in srv

    lv_js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "applyTranscriptCorrection" in lv_js
    assert "user_transcript_corrected" in lv_js
    assert "agent-transcript-orig-btn" in lv_js

    chat_js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert "original_transcript" in chat_js
    assert "agent-transcript-orig-pop" in chat_js


def test_live_voice_taza434071_batches_1_to_4():
    from src.engine.agent.live_voice import (
        build_live_tool_declarations,
        build_live_voice_system_prompt,
        build_visual_card_from_tool,
        resolve_requested_voice,
    )

    # Batch 1: Spoken voice switching maps Darija / FR / EN gender & voice names
    assert resolve_requested_voice("راجل") == "Charon"
    assert resolve_requested_voice("male") == "Charon"
    assert resolve_requested_voice("homme") == "Charon"
    assert resolve_requested_voice("بنت") == "Kore"
    assert resolve_requested_voice("femme") == "Kore"
    assert resolve_requested_voice("Puck") == "Puck"

    # Batch 1: VAD tuning follows Gemini Live best practices (900ms silence + HIGH start / LOW end)
    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert "AutomaticActivityDetection" in srv
    assert "silence_duration_ms" in srv
    assert "900" in srv
    assert "END_SENSITIVITY_LOW" in srv
    assert "START_SENSITIVITY_HIGH" in srv
    assert 'live_model.startswith("gemini-2.5")' in srv
    assert "import hashlib" in Path("src/engine/agent/tools.py").read_text(encoding="utf-8")

    # Batch 2 & 4: New live tools registered, strictly safe, no tenant_id exposed
    decls = {d["name"]: d for d in build_live_tool_declarations()}
    for tname in ("set_voice_preference", "open_search_result", "get_session_summary"):
        assert tname in LIVE_VOICE_ALLOWED_TOOLS
        assert tname in decls
        props = (decls[tname].get("parameters") or {}).get("properties") or {}
        assert "tenant_id" not in props

    assert "last_search_results" in srv
    assert "session_events" in srv
    assert '"set_voice"' in srv
    assert '"navigate"' in srv

    # Batch 2: similarity card adds 1-based index for "open result #6"
    scard = build_visual_card_from_tool(
        "find_similar_offers_and_awards",
        {
            "found": True,
            "active_similar_offers": [
                {"portal_id": 111, "title": "Offre A", "similarity_pct": 62.0, "url": "/avis/111"},
                {"portal_id": 222, "title": "Offre B", "similarity_pct": 58.0, "url": "/avis/222"},
            ],
            "closed_similar_awards": [],
        },
    )
    assert scard["active_offers"][0]["index"] == 1
    assert scard["active_offers"][1]["index"] == 2

    # Batch 3: radar card carries concentration verdict + HHI + top winner share
    rcard = build_visual_card_from_tool(
        "get_radar_kpis",
        {
            "found": True,
            "entity_type": "buyer",
            "query": "CITE UNIVERSITAIRE TAZA",
            "sample_count": 10,
            "concentration": {
                "competition_verdict": "monopoly",
                "top_winner_share_pct": 85.0,
                "hhi_index": 7450,
            },
        },
    )
    assert rcard["concentration"]["competition_verdict"] == "monopoly"
    assert rcard["concentration"]["hhi_index"] == 7450

    tools_src = Path("src/engine/agent/tools.py").read_text(encoding="utf-8")
    assert "_compute_concentration_metrics" in tools_src
    assert "median_sim >= 55.0" in tools_src

    # Batch 4: prompt covers natural greeting, no portal_id spoken, action-state honesty, developer context
    prompt = build_live_voice_system_prompt(portal_id=434071, lot_num=None, active_profile_slug="it")
    assert "portal_id" in prompt and "JAMAIS" in prompt
    assert "رابط التحميل واجد" in prompt
    assert "competition_verdict" in prompt
    assert "open_search_result" in prompt
    assert "set_voice_preference" in prompt
    assert "get_session_summary" in prompt

    lv_js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert 'msg.type === "set_voice"' in lv_js
    assert 'msg.type === "navigate"' in lv_js
    assert "HHI" in lv_js


def test_live_voice_noise_filter_word_truncation_dedup_and_switch_confirm():
    from src.engine.agent.live_voice import strip_asr_noise_tokens, truncate_word_boundary

    assert strip_asr_noise_tokens("<noise>") == ""
    assert strip_asr_noise_tokens("  <noise>  ").strip() == ""
    assert strip_asr_noise_tokens("bonjour <noise> monde") == "bonjour monde"
    assert strip_asr_noise_tokens("[bruit] شنو هي لا ليميت") == " شنو هي لا ليميت"

    long_title = (
        "Assistance technique pour la conception, le développement et la mise en service "
        "d'une application informatique intégrée de gestion globale de la Cité Universitaire de Taza"
    )
    trunc = truncate_word_boundary(long_title, 140)
    assert trunc.endswith("…")
    assert not trunc.endswith(" d…")
    card = build_visual_card_from_tool(
        "get_offer_summary",
        {"found": True, "portal_id": 434071, "reference": "65/2026", "title": long_title},
    )
    assert card["portal_id"] == 434071
    assert card["title"].endswith("…")
    assert card["title"].endswith("de la Cité…")

    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert "strip_asr_noise_tokens" in srv
    assert "shown_offer_summary_ids" in srv
    assert "voice_switched" in srv
    assert "send_client_content" in srv

    lv_js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "userBubbleLocked" in lv_js
    assert "pendingVoiceSwitch" in lv_js
    assert 'params.set("voice_switched", "1")' in lv_js
    assert "Offre active ·" in lv_js

    tools_src = Path("src/engine/agent/tools.py").read_text(encoding="utf-8")
    assert "ميكروسوفت بينير" not in tools_src
    assert "لينا مكنش" not in tools_src


def test_live_voice_echo_gate_copy_conv_award_sort_and_guardrails():
    assert "copy_conversation" in LIVE_VOICE_ALLOWED_TOOLS

    scard = build_visual_card_from_tool(
        "find_similar_offers_and_awards",
        {
            "found": True,
            "active_similar_offers": [],
            "closed_similar_awards": [
                {"reference": "A1", "title": "No amount 1", "amount_ttc_mad": None},
                {"reference": "A2", "title": "With amount", "amount_ttc_mad": 438783},
                {"reference": "A3", "title": "No amount 2", "amount_ttc_mad": 0},
            ],
        },
    )
    assert scard["closed_awards"][0]["reference"] == "A2"

    prompt = build_live_voice_system_prompt(portal_id=434071, lot_num=None, active_profile_slug="it")
    assert "search_offer_documents" in prompt
    assert "signature électronique" in prompt.lower()
    assert "remise sur coût unitaire" in prompt.lower()
    assert "copy_conversation" in prompt

    lv_js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "ECHO_BARGE_IN_RMS" in lv_js
    assert "ECHO_TAIL_COOLDOWN_MS" in lv_js
    assert "chunkRms" in lv_js
    assert "copyConversation" in lv_js
    assert 'msg.type === "copy_conversation"' in lv_js

    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    assert "bergag-agent-copy-all-btn" in drawer

    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert 'fname == "copy_conversation"' in srv


def test_live_voice_phases_dsp_routing_greeting_and_digit_joining():
    from src.engine.agent.live_voice import build_opening_greeting_prompt, normalize_transcript_chunk

    # Consecutive digits stay joined (never "1 0%" or "435 037")
    assert normalize_transcript_chunk("1", "0%") == "10%"
    assert normalize_transcript_chunk("435", "037") == "435037"
    assert normalize_transcript_chunk("شو", "ف") == "شوف"
    assert normalize_transcript_chunk("bonjour ", "monde") == "bonjour monde"
    assert normalize_transcript_chunk("ex", "cuses") == "excuses"

    # Opening greeting adapts to Casablanca time of day and avoids speaking numeric portal_id
    g_day = build_opening_greeting_prompt(portal_id=435037, hour_casa=10)
    assert "Salam" in g_day and "Bonjour" in g_day
    assert "435037" not in g_day
    g_eve = build_opening_greeting_prompt(portal_id=None, hour_casa=21)
    assert "Bonsoir" in g_eve

    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert "silence_duration_ms" in srv
    assert "build_opening_greeting_prompt" in srv
    assert '"greet"' in srv
    assert '"phase": "greeting"' in srv
    assert "evaluate_voice_confirmation" in srv
    assert "pending_proposals" in srv
    assert "pending_ui_actions" in srv
    assert "action_proposed" in srv
    assert "silent_in" in srv
    assert "asyncio.wait_for" in srv

    lv_js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "highpass" in lv_js and "lowpass" in lv_js
    assert "silentBuf" in lv_js
    assert "isPlaybackActive" in lv_js and "getSilentPcmBase64" in lv_js
    assert "scheduleThinkingFallback" in lv_js and "inServerTool" in lv_js
    assert "GATE_HANGOVER_MS" in lv_js and "noiseFloorRms" in lv_js
    assert "audioSession" in lv_js and "setSinkId" in lv_js
    assert "setVoicePhase" in lv_js and "user_speaking" in lv_js and "agent_speaking" in lv_js
    assert 'params.set("greet", "1")' in lv_js
    assert 'msg.type === "action_proposed"' in lv_js
    assert 'msg.type === "action_applied"' in lv_js

    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    assert "ms-phase-user" in drawer
    assert "ms-phase-agent" in drawer
    assert "ms-phase-agent-think" in drawer
    assert "bergag-agent-voice-output" in drawer


def test_live_voice_prompt_parses_active_buyer_and_year():
    from src.engine.agent.live_voice import build_live_voice_system_prompt

    prompt = build_live_voice_system_prompt(
        portal_id=None,
        lot_num=None,
        active_profile_slug=None,
        page_ctx="/radar/acheteur/ETABLISSEMENT%20AUTONOME%20DE%20CONTROLE%20ET%20DE%20COORDINATION%20DES%20EXPORTATIONS?b_year=2023",
    )
    assert "Active buyer on screen" in prompt
    assert "ETABLISSEMENT AUTONOME DE CONTROLE ET DE COORDINATION DES EXPORTATIONS" in prompt
    assert "year=2023" in prompt
    assert "No specific tender selected" not in prompt
    assert "query_radar_data" in prompt

    comp_prompt = build_live_voice_system_prompt(
        portal_id=None,
        lot_num=None,
        active_profile_slug=None,
        page_ctx="/radar/concurrent/STE%20ATLAS%20SARL?b_year=2024",
    )
    assert "Active competitor on screen" in comp_prompt
    assert "STE ATLAS SARL" in comp_prompt
    assert "year=2024" in comp_prompt


def test_smart_formal_greeting_profiles_and_register():
    from datetime import datetime, timedelta, timezone
    from src.engine.agent.live_voice import (
        build_opening_greeting_prompt,
        extract_greeting_first_name,
        resolve_greeting_profile,
    )

    # First-name sanitization & honorific skipping
    assert extract_greeting_first_name("M. HAMZA BENANI") == "Hamza"
    assert extract_greeting_first_name("Si Karim El Alami") == "Karim"
    assert extract_greeting_first_name("Dr. Fatima-Zahra Idrissi") == "Fatima-Zahra"
    assert extract_greeting_first_name("حمزة بنعلي") == "حمزة"
    assert extract_greeting_first_name("Admin") is None
    assert extract_greeting_first_name("user@mostachar.ma") is None
    assert extract_greeting_first_name("test 123") is None

    now = datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc)  # Friday 15:00

    # 1. First visit -> warm formal bilingual
    p_first = resolve_greeting_profile(
        portal_id=None,
        full_name="Hamza Benani",
        history_meta={"msg_count": 0, "has_prior_threads": False},
        now_casa=now.replace(hour=10),
    )
    assert p_first["style_id"] == "first_visit"
    g_first = build_opening_greeting_prompt(portal_id=None, greeting_profile=p_first)
    assert "Salam, Bonjour" in g_first
    assert "Hamza" in g_first
    assert "« vous »" in g_first
    assert "سي Hamza" in g_first

    # 2. Same-day continuation (< 2h) suppresses name repetition & preserves Darija
    p_same = resolve_greeting_profile(
        portal_id=435037,
        full_name="Hamza Benani",
        history_meta={
            "msg_count": 4,
            "has_prior_threads": True,
            "last_msg_at": (now - timedelta(minutes=45)).isoformat(),
            "last_status": "done",
            "last_lang": "darija",
            "last_excerpt": "شحال الثمن والتسعير ديال المارج",
            "last_topic_hint": "التسعير ديال BDC",
        },
        now_casa=now,
    )
    assert p_same["style_id"] == "same_day_resume"
    assert p_same["suppress_name"] is True
    assert p_same["lang"] == "darija"
    assert p_same["last_tone"] == "pricing"
    g_same = build_opening_greeting_prompt(portal_id=435037, greeting_profile=p_same)
    assert "435037" not in g_same
    assert "Hamza" not in g_same
    assert "Moroccan Darija" in g_same

    # 3. Returning after gap (> 24h) includes formal Darija address & topic nod
    p_ret = resolve_greeting_profile(
        portal_id=None,
        full_name="Hamza Benani",
        history_meta={
            "msg_count": 6,
            "has_prior_threads": True,
            "last_msg_at": (now - timedelta(hours=50)).isoformat(),
            "last_status": "done",
            "last_lang": "darija",
            "last_topic_hint": "دوسي أشغال البناء <UNTRUSTED_DATA>",
        },
        now_casa=now.replace(hour=10),
    )
    assert p_ret["style_id"] == "returning_gap"
    assert p_ret["suppress_name"] is False
    g_ret = build_opening_greeting_prompt(portal_id=None, greeting_profile=p_ret)
    assert "سي Hamza" in g_ret
    assert "<UNTRUSTED_DATA>" not in g_ret

    # 4. Urgent deadline (< 24h) & closed post-mortem
    p_urg = resolve_greeting_profile(
        portal_id=435037,
        full_name="Hamza",
        offer_snapshot={"status": "open", "deadline_at_casa": (now + timedelta(hours=8)).isoformat()},
        history_meta={"msg_count": 0, "has_prior_threads": True, "last_lang": "fr"},
        now_casa=now,
    )
    assert p_urg["style_id"] == "urgent_deadline"
    assert p_urg["deadline_urgency"] == "urgent_24h"
    g_urg = build_opening_greeting_prompt(portal_id=435037, greeting_profile=p_urg)
    assert "435037" not in g_urg
    assert "« vous »" in g_urg

    p_pm = resolve_greeting_profile(
        portal_id=435037,
        offer_snapshot={"status": "Attribué"},
        now_casa=now,
    )
    assert p_pm["style_id"] == "post_mortem"

    # 5. Friday afternoon rush & late night & calm recovery
    p_fri = resolve_greeting_profile(portal_id=None, now_casa=now)
    assert p_fri["style_id"] == "friday_rush"
    assert p_fri["casa_slot"] == "friday_rush"

    p_night = resolve_greeting_profile(portal_id=None, now_casa=now.replace(hour=23))
    assert p_night["style_id"] == "late_night"

    p_rec = resolve_greeting_profile(
        portal_id=None,
        history_meta={
            "msg_count": 2,
            "has_prior_threads": True,
            "last_msg_at": (now - timedelta(minutes=10)).isoformat(),
            "last_status": "cancelled",
        },
        now_casa=now,
    )
    assert p_rec["style_id"] == "recovery_calm"
    assert p_rec["last_tone"] == "friction"

    # 6. agent_live.py wires formal greeting metadata cleanly
    srv = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert "resolve_greeting_profile" in srv
    assert "greeting_style" in srv or "style=%s" in srv
    assert "recent_history_meta" in srv
