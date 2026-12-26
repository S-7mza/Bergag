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
    assert "agent_chat.js?v=20261226c" in html
    assert "agent_voice_readiness.js?v=20261226c" in html
    assert "agent_chat.css?v=20261226c" in html
