"""Objective offline verification for Voice Readiness gate, pre-roll buffer, dictation lifecycle, and reduced-motion CSS."""

import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
READINESS_JS = ROOT / "src/api/static/js/components/agent_voice_readiness.js"
DRAWER_HTML = ROOT / "src/api/templates/partials/agent_chat_drawer.html"
MOUSTASHAR_CSS = ROOT / "src/api/static/css/moustashar.css"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout.strip())


def test_live_readiness_gate_never_fires_prematurely():
    res = _run_node(
        f"""
        const vr = require({json.dumps(str(READINESS_JS))});
        const base = {{
          micStreamReady: true,
          micPipelineReady: true,
          wsReady: true,
          audioCtxState: 'running',
          chunksSent: 1,
          greetingPending: false,
          error: null,
          elapsedMs: 650,
        }};
        console.log(JSON.stringify({{
          noMic: vr.evaluateLiveReadiness({{ ...base, micStreamReady: false }}),
          suspended: vr.evaluateLiveReadiness({{ ...base, audioCtxState: 'suspended' }}),
          noWs: vr.evaluateLiveReadiness({{ ...base, wsReady: false, elapsedMs: 4500 }}),
          noPipeline: vr.evaluateLiveReadiness({{ ...base, micPipelineReady: false }}),
          greeting: vr.evaluateLiveReadiness({{ ...base, greetingPending: true }}),
          zeroChunks: vr.evaluateLiveReadiness({{ ...base, chunksSent: 0 }}),
          ok: vr.evaluateLiveReadiness(base),
          errDenied: vr.classifyMicError({{ name: 'NotAllowedError' }}),
          errMissing: vr.classifyMicError({{ name: 'NotFoundError' }}),
          errBusy: vr.classifyMicError({{ name: 'NotReadableError' }}),
        }}));
        """
    )
    assert res["noMic"]["ready"] is False and res["noMic"]["phase"] == "requesting_mic"
    assert res["suspended"]["ready"] is False and res["suspended"]["phase"] == "audio_suspended"
    assert res["noWs"]["ready"] is False and "lente" in res["noWs"]["detail"].lower()
    assert res["noPipeline"]["ready"] is False and res["noPipeline"]["phase"] == "arming_capture"
    assert res["greeting"]["ready"] is False and res["greeting"]["phase"] == "greeting"
    assert res["zeroChunks"]["ready"] is False and res["zeroChunks"]["phase"] == "confirming_stream"
    assert res["ok"]["ready"] is True and res["ok"]["phase"] == "ready"
    assert res["errDenied"]["code"] == "not_allowed"
    assert res["errMissing"]["code"] == "no_device"
    assert res["errBusy"]["code"] == "busy"


def test_dictation_requires_audiostart_and_preroll_preserves_latest_audio():
    res = _run_node(
        f"""
        const vr = require({json.dumps(str(READINESS_JS))});
        const buf = vr.createPreRollBuffer(4096);
        // Push 3 chunks of 2048 -> oldest (value 1) must be dropped, keeping 2 & 3
        buf.push(new Float32Array(2048).fill(1), 16000);
        buf.push(new Float32Array(2048).fill(2), 16000);
        buf.push(new Float32Array(2048).fill(3), 16000);
        const drained = buf.drain();

        let fakeNow = 1000;
        const tr = vr.createWaterfallTracer('live', () => fakeNow);
        fakeNow = 1350; tr.mark('mic_stream_ready');
        fakeNow = 1820; tr.mark('session_ready');
        tr.setServerTimings({{ auth_ms: 12.4, genai_connect_ms: 610.2 }});

        console.log(JSON.stringify({{
          onClick: vr.evaluateDictationPhase('click'),
          onStart: vr.evaluateDictationPhase('start'),
          onStartFallback: vr.evaluateDictationPhase('start', {{ fallbackConfirmed: true }}),
          onAudioStart: vr.evaluateDictationPhase('audiostart'),
          onSpeechStart: vr.evaluateDictationPhase('speechstart'),
          drainedVals: drained.map(c => c.samples[0]),
          remainingAfterDrain: buf.sizeSamples(),
          wf: tr.snapshot(),
        }}));
        """
    )
    assert res["onClick"]["ready"] is False
    assert res["onStart"]["ready"] is False and res["onStart"]["phase"] == "arming_audio"
    assert res["onStartFallback"]["ready"] is True
    assert res["onAudioStart"]["ready"] is True and res["onAudioStart"]["phase"] == "ready"
    assert res["onSpeechStart"]["ready"] is True and res["onSpeechStart"]["phase"] == "capturing"
    assert res["drainedVals"] == [2, 3]
    assert res["remainingAfterDrain"] == 0
    assert res["wf"]["marks"]["mic_stream_ready"] == 350
    assert res["wf"]["marks"]["session_ready"] == 820
    assert res["wf"]["serverTimings"]["genai_connect_ms"] == 610


def test_drawer_accessibility_and_reduced_motion_css():
    html = DRAWER_HTML.read_text(encoding="utf-8")
    css = MOUSTASHAR_CSS.read_text(encoding="utf-8")
    assert 'id="bergag-agent-voice-stage"' in html
    assert 'aria-live="polite"' in html
    assert 'role="status"' in html
    assert 'agent_voice_readiness.js' in html
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert ".ms-voice-orb-ring" in css
    assert "will-change: transform, opacity;" in css
