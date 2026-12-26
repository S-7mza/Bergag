"""Offline unit tests for hybrid Darija/FR/AR dictation (backend STT helper + route + JS helpers)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import types as py_types
import pytest

from src.engine.agent.dictation import (
    DICTATION_MAX_CHARS,
    build_dictation_prompt,
    clean_transcription_output,
    normalize_audio_mime_type,
    normalize_dictation_lang,
    transcribe_dictation_audio,
)

ROOT = Path(__file__).resolve().parent.parent
READINESS_JS = ROOT / "src/api/static/js/components/agent_voice_readiness.js"
AGENT_CHAT_JS = ROOT / "src/api/static/js/components/agent_chat.js"
DRAWER_HTML = ROOT / "src/api/templates/partials/agent_chat_drawer.html"


def test_normalize_dictation_lang_and_mime():
    assert normalize_dictation_lang(None) == "auto"
    assert normalize_dictation_lang("fr-FR") == "fr"
    assert normalize_dictation_lang("ar-MA") == "darija"
    assert normalize_dictation_lang("الدارجة") == "darija"
    assert normalize_dictation_lang("Arabic") == "ar"
    assert normalize_dictation_lang("unknown-xyz") == "auto"

    assert normalize_audio_mime_type("audio/webm;codecs=opus") == "audio/webm"
    assert normalize_audio_mime_type("audio/x-m4a") == "audio/mp4"
    assert normalize_audio_mime_type("audio/x-wav") == "audio/wav"
    assert normalize_audio_mime_type("application/octet-stream", "clip.m4a") == "audio/mp4"
    assert normalize_audio_mime_type("application/pdf", "doc.pdf") is None


def test_build_dictation_prompt_covers_darija_and_procurement_terms():
    p_auto = build_dictation_prompt("auto")
    assert "darija" in p_auto.lower()
    assert "code-switching" in p_auto.lower()
    assert "BDC" in p_auto and "Art. 91" in p_auto and "CNSS" in p_auto
    p_da = build_dictation_prompt("darija")
    assert "الدارجة المغربية" in p_da
    assert "EMPTY" in p_da


def test_clean_transcription_output_strips_noise_and_sentinels():
    assert clean_transcription_output("EMPTY") == ""
    assert clean_transcription_output("[silence]") == ""
    assert clean_transcription_output("```text\nواش هاد الـ BDC فيه caution؟\n```") == "واش هاد الـ BDC فيه caution؟"
    assert clean_transcription_output("Transcription : Quel est le délai ?") == "Quel est le délai ?"
    assert clean_transcription_output("« 12/2026 »") == "12/2026"
    assert len(clean_transcription_output("a" * (DICTATION_MAX_CHARS + 200))) == DICTATION_MAX_CHARS


@pytest.mark.asyncio
async def test_transcribe_dictation_audio_mocked_and_fallback(monkeypatch):
    calls = []

    class _FakePart:
        @staticmethod
        def from_bytes(data, mime_type):
            return {"len": len(data), "mime": mime_type}

    class _FakeConfig:
        def __init__(self, **kw):
            self.kw = kw

    class _FakeThinking:
        def __init__(self, thinking_budget=0):
            self.thinking_budget = thinking_budget

    class _FakeModels:
        async def generate_content(self, model, contents, config):
            calls.append((model, "thinking_config" in config.kw))
            if model == "gemini-3.5-flash-lite":
                raise RuntimeError("503 unavailable")
            return py_types.SimpleNamespace(
                text="واش هاد الـ BDC فيه caution provisoire؟",
                usage_metadata=py_types.SimpleNamespace(
                    prompt_token_count=120,
                    candidates_token_count=18,
                    thoughts_token_count=0,
                ),
            )

    class _FakeClient:
        def __init__(self):
            self.aio = py_types.SimpleNamespace(models=_FakeModels())

    fake_types = py_types.SimpleNamespace(
        Part=_FakePart,
        GenerateContentConfig=_FakeConfig,
        ThinkingConfig=_FakeThinking,
    )
    fake_genai = py_types.SimpleNamespace(types=fake_types)
    fake_google = py_types.SimpleNamespace(genai=fake_genai)
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    res = await transcribe_dictation_audio(
        b"\x1a\x45\xdf\xa3" + b"\x00" * 512,
        "audio/webm",
        lang="auto",
        config={"default_model": "gemini-3.5-flash-lite"},
        api_key="test-key",
        client_factory=lambda _k: _FakeClient(),
    )
    assert res["ok"] is True
    assert "caution provisoire" in res["text"]
    assert res["model"] == "gemini-2.5-flash-lite"
    # Gemini 3.x must NOT receive thinking_config; 2.5 MAY receive it
    assert calls[0] == ("gemini-3.5-flash-lite", False)
    assert calls[1] == ("gemini-2.5-flash-lite", True)


def test_dictation_js_helpers_and_drawer_markup():
    proc = subprocess.run(
        [
            "node",
            "-e",
            f"""
            const vr = require({json.dumps(str(READINESS_JS))});
            console.log(JSON.stringify({{
              langAuto: vr.normalizeDictationLang(''),
              langDarija: vr.normalizeDictationLang('ar-MA'),
              optAuto: vr.getDictationLangOption('auto'),
              merged: vr.mergeDictationTranscript('Bonjour', 'wach had', 'BDC?'),
              mimeWebm: vr.pickSupportedAudioMimeType(m => m === 'audio/webm;codecs=opus'),
              mimeMp4: vr.pickSupportedAudioMimeType(m => m === 'audio/mp4'),
              extMp4: vr.audioExtFromMime('audio/mp4'),
              restartNoSpeech: vr.shouldRestartSpeechRecognition({{ dictating: true, errorCode: 'no-speech', restartCount: 1 }}),
              restartNormal: vr.shouldRestartSpeechRecognition({{ dictating: true, errorCode: '', restartCount: 0 }}),
              noRestartDenied: vr.shouldRestartSpeechRecognition({{ dictating: true, errorCode: 'not-allowed', restartCount: 0 }}),
              noRestartStopped: vr.shouldRestartSpeechRecognition({{ dictating: false, errorCode: '', restartCount: 0 }}),
              noRestartCap: vr.shouldRestartSpeechRecognition({{ dictating: true, errorCode: '', restartCount: 20, maxRestarts: 20 }}),
              recPhase: vr.evaluateDictationPhase('recording', {{ langLabel: 'Auto · Darija/FR' }}),
              trPhase: vr.evaluateDictationPhase('transcribing', {{ langLabel: 'Auto · Darija/FR' }}),
            }}));
            """,
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["langAuto"] == "auto"
    assert out["langDarija"] == "darija"
    assert out["optAuto"]["speechLang"] == "ar-MA"
    assert out["merged"] == "Bonjour wach had BDC?"
    assert out["mimeWebm"] == "audio/webm;codecs=opus"
    assert out["mimeMp4"] == "audio/mp4"
    assert out["extMp4"] == "m4a"
    assert out["restartNoSpeech"] is True
    assert out["restartNormal"] is True
    assert out["noRestartDenied"] is False
    assert out["noRestartStopped"] is False
    assert out["noRestartCap"] is False
    assert out["recPhase"]["ready"] is True and out["recPhase"]["phase"] == "capturing"
    assert out["trPhase"]["phase"] == "transcribing"

    # Syntax checks for both modified JS files
    subprocess.run(["node", "--check", str(READINESS_JS)], check=True)
    subprocess.run(["node", "--check", str(AGENT_CHAT_JS)], check=True)

    # Drawer contains language pills & controls hidden by default
    html = DRAWER_HTML.read_text(encoding="utf-8")
    assert 'id="bergag-agent-dictate-controls"' in html
    assert 'data-dictate-lang="auto"' in html
    assert 'data-dictate-lang="darija"' in html
    assert 'data-dictate-lang="fr"' in html
    assert 'id="bergag-agent-dictate-stop"' in html
    assert 'id="bergag-agent-dictate-cancel"' in html
    assert "agent_chat.js?v=20261226d" in html
    assert "agent_voice_readiness.js?v=20261226d" in html
    assert "agent_chat.css?v=20261226d" in html
    assert 'id="bergag-agent-dictate-live-text"' in html
    assert 'id="bergag-agent-dictate-resume"' in html
    assert 'id="bergag-agent-dictate-ctas"' in html
    assert 'id="bergag-agent-summary-btn"' in html


def test_dictation_vad_fsm_live_buffer_and_wav_encoder():
    proc = subprocess.run(
        [
            "node",
            "-e",
            f"""
            const vr = require({json.dumps(str(READINESS_JS))});

            // 1. Adaptive VAD: 1.5s mid-sentence pause must NOT auto-pause; 2.2s triggers countdown;
            //    speaking during countdown emits speech_resumed; sustained silence emits auto_pause.
            const vad = vr.createAdaptiveVad({{
              minOnset: 0.014,
              minOffset: 0.009,
              microPauseMs: 650,
              minSpeechForFlushMs: 400,
              maxSegmentMs: 3200,
              silenceCountdownMs: 2200,
              countdownMs: 2500,
            }});
            const s1 = vad.push(0.08, 0);        // speech start
            const s2 = vad.push(0.07, 500);      // continue (500ms spoken)
            vad.push(0.003, 550);                // speech_end_frame
            const q1 = vad.push(0.003, 1200);    // 700ms pause -> micro_pause (NO auto_pause!)
            vad.markFlushed(1200);
            const qMid = vad.push(0.003, 2000);  // 1500ms thinking pause -> STILL NOT auto_pause!
            const qCd = vad.push(0.003, 2750);   // 2250ms silence -> pause_countdown!
            const r1 = vad.push(0.08, 3200);     // speech during countdown -> speech_resumed!
            vad.push(0.003, 3300);               // speech_end_frame
            const q2 = vad.push(0.003, 5550);    // 2350ms silence -> pause_countdown again
            const ap = vad.push(0.003, 8150);    // +2600ms -> auto_pause!

            // 2. Live BiDi transcript buffer: dedupe overlap + reject stale rev
            const buf = vr.createLiveTranscriptBuffer(2000);
            buf.reset('Bonjour');
            const c1 = buf.commitSegment('واش هاد الـ BDC فيه', 2);
            const stale = buf.commitSegment('OLD STALE CHUNK', 1);
            const c2 = buf.commitSegment('BDC فيه caution provisoire؟', 3);
            const snap = buf.getSnapshot();

            // 3. Formal FSM
            const fsm = vr.createDictationFsm();
            const tIllegal = fsm.transition('paused_resumable');
            const tOk = [
              fsm.transition('arming'),
              fsm.transition('listening'),
              fsm.transition('speech'),
              fsm.transition('pause_countdown'),
              fsm.transition('paused_resumable'),
              fsm.transition('listening'), // Continuer!
            ];

            // 4. 48kHz -> 16kHz WAV encoder
            const samples48k = new Float32Array(48000).fill(0.25);
            const wavBuf = vr.encodePcm16Wav(samples48k, 48000, 16000);
            const dv = new DataView(wavBuf);
            const riff = String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3));
            const wave = String.fromCharCode(dv.getUint8(8), dv.getUint8(9), dv.getUint8(10), dv.getUint8(11));
            const sr = dv.getUint32(24, true);
            const dataLen = dv.getUint32(40, true);

            console.log(JSON.stringify({{
              vad: {{ s1: s1.event, q1: q1.event, qMidAuto: qMid.autoPaused, qMidCd: qMid.inCountdown, qCd: qCd.event, r1: r1.event, ap: ap.event }},
              buf: {{ c1, stale, c2, fullText: snap.fullText, segs: snap.segmentCount }},
              fsm: {{ tIllegal, tOk, final: fsm.getState() }},
              wav: {{ riff, wave, sr, dataLen, byteLen: wavBuf.byteLength }},
            }}));
            """,
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["vad"] == {
        "s1": "speech_start",
        "q1": "micro_pause",
        "qMidAuto": False,
        "qMidCd": False,
        "qCd": "pause_countdown",
        "r1": "speech_resumed",
        "ap": "auto_pause",
    }
    assert out["buf"]["c1"] is True
    assert out["buf"]["stale"] is False
    assert out["buf"]["c2"] is True
    assert out["buf"]["segs"] == 2
    assert "OLD STALE" not in out["buf"]["fullText"]
    # Overlap "BDC فيه" deduplicated cleanly
    assert out["buf"]["fullText"] == "Bonjour واش هاد الـ BDC فيه caution provisoire؟"
    assert out["fsm"]["tIllegal"] is False
    assert all(out["fsm"]["tOk"])
    assert out["fsm"]["final"] == "listening"
    assert out["wav"]["riff"] == "RIFF"
    assert out["wav"]["wave"] == "WAVE"
    assert out["wav"]["sr"] == 16000
    assert out["wav"]["dataLen"] == 32000  # 16000 samples * 2 bytes
    assert out["wav"]["byteLen"] == 32044


@pytest.mark.asyncio
async def test_grounded_cta_extraction_and_thread_summary_safety():
    from src.engine.agent.dictation import (
        build_thread_summary_ctas,
        build_transcript_confirmation_ctas,
        extract_deterministic_slots,
        is_safe_bergag_route,
    )

    assert is_safe_bergag_route("/documents") is True
    assert is_safe_bergag_route("/dossier/436726/preparer") is True
    assert is_safe_bergag_route("https://evil.example/phish") is False
    assert is_safe_bergag_route("//evil.example") is False

    # Empty / noise
    empty_res = await build_transcript_confirmation_ctas("   ", api_key="")
    assert empty_res["status"] == "empty" and empty_res["ctas"] == []

    # Ambiguous multiple portal IDs -> must NOT fabricate a mutation CTA
    amb_res = await build_transcript_confirmation_ctas(
        "programme un rappel sur 436726 et 436276",
        api_key="",
    )
    assert amb_res["status"] == "ambiguous"
    assert amb_res["ctas"][0]["kind"] == "edit_transcript"
    assert all(not c["requires_confirmation"] for c in amb_res["ctas"])

    # Clear mutating reminder request -> MUST require confirmation and echo slots
    rem_res = await build_transcript_confirmation_ctas(
        "فكرني فـ BDC 436726 قبل deadline",
        active_portal_id=436726,
        api_key="",
    )
    assert rem_res["status"] == "ready"
    assert len(rem_res["ctas"]) == 2
    assert rem_res["ctas"][0]["kind"] == "confirm_action_prompt"
    assert rem_res["ctas"][0]["requires_confirmation"] is True
    assert any("436726" in s for s in rem_res["ctas"][0]["slots_echo"])

    slots = extract_deterministic_slots("BDC 49/12/PUCD/2026 montant 450k DH TTC #436726")
    assert slots["portal_id"] == 436726
    assert "49/12/PUCD/2026" in slots["references"]

    # End-of-conversation summary -> exactly 2 grounded CTAs
    sum_res = await build_thread_summary_ctas(
        [
            {"role": "user", "content": "Vérifie le plafond Art. 91 pour #436726"},
            {"role": "assistant", "content": "Le plafond annuel Art. 91 est de 500 000 DH TTC."},
        ],
        portal_id=436726,
        api_key="",
    )
    assert sum_res["ok"] is True
    assert len(sum_res["ctas"]) == 2
    assert all(c["route"] is None or is_safe_bergag_route(c["route"]) for c in sum_res["ctas"])
