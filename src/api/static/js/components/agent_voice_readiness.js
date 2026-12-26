/* Shared Voice Readiness State Machine, Pre-Roll Buffer & Latency Waterfall
 * Used by both Live Voice (`agent_live_voice.js`) and Dictation (`agent_chat.js`).
 * Pure UMD-style helper so Node unit tests can import & verify every invariant offline.
 */
((root, factory) => {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.BergagVoiceReadiness = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), () => {
  "use strict";

  const MIC_ERROR_MESSAGES = {
    not_allowed: "Accès au microphone refusé. Autorisez le micro dans votre navigateur puis réessayez.",
    no_device: "Aucun microphone détecté sur cet appareil.",
    busy: "Le microphone est utilisé par une autre application.",
    audio_capture: "Impossible de capturer l'audio depuis ce microphone.",
    no_speech: "Aucune voix détectée — parlez un peu plus près du micro.",
    network: "Problème réseau pendant la reconnaissance vocale.",
    unsupported: "Micro non disponible sur ce navigateur — vous pouvez continuer par écrit.",
    unknown: "Impossible de démarrer le microphone. Vérifiez vos permissions.",
  };

  function classifyMicError(err) {
    const rawName = String((err && (err.name || err.error || err.code)) || "").toLowerCase();
    const rawMsg = String((err && err.message) || "").toLowerCase();
    if (rawName === "notallowederror" || rawName === "permissiondeniederror" || rawName === "not-allowed" || rawName === "service-not-allowed") {
      return { code: "not_allowed", message: MIC_ERROR_MESSAGES.not_allowed };
    }
    if (rawName === "notfounderror" || rawName === "devicesnotfounderror" || rawName === "no-device") {
      return { code: "no_device", message: MIC_ERROR_MESSAGES.no_device };
    }
    if (rawName === "notreadableerror" || rawName === "trackstarterror" || rawMsg.includes("in use")) {
      return { code: "busy", message: MIC_ERROR_MESSAGES.busy };
    }
    if (rawName === "audio-capture") {
      return { code: "audio_capture", message: MIC_ERROR_MESSAGES.audio_capture };
    }
    if (rawName === "no-speech") {
      return { code: "no_speech", message: MIC_ERROR_MESSAGES.no_speech };
    }
    if (rawName === "network") {
      return { code: "network", message: MIC_ERROR_MESSAGES.network };
    }
    if (rawName === "unsupported") {
      return { code: "unsupported", message: MIC_ERROR_MESSAGES.unsupported };
    }
    return { code: "unknown", message: MIC_ERROR_MESSAGES.unknown };
  }

  /**
   * Strict readiness gate for Live Voice.
   * Returns `{ ready, phase, label, detail, blocker }` — NEVER returns `ready: true`
   * unless WS session is ready, mic pipeline is armed, AudioContext is running,
   * at least one PCM chunk has flowed, and no opening greeting is pending.
   */
  function evaluateLiveReadiness(state) {
    const s = state || {};
    const elapsedMs = Math.max(0, Number(s.elapsedMs || 0));
    const slowHint = elapsedMs >= 4000 ? "Connexion plus lente que prévu…" : "";

    if (s.error) {
      return {
        ready: false,
        phase: "error",
        label: s.error.label || "Micro indisponible",
        detail: s.error.message || MIC_ERROR_MESSAGES.unknown,
        blocker: s.error.code || "error",
      };
    }
    if (!s.micStreamReady) {
      return {
        ready: false,
        phase: "requesting_mic",
        label: "Autorisation micro…",
        detail: s.wsReady ? "Connexion prête — en attente du micro" : (slowHint || "Acceptez la demande du navigateur"),
        blocker: "mic_stream",
      };
    }
    if (s.audioCtxState === "suspended") {
      return {
        ready: false,
        phase: "audio_suspended",
        label: "Audio en pause",
        detail: "Touchez ici pour activer le son et le micro",
        blocker: "audio_suspended",
      };
    }
    if (!s.wsReady) {
      return {
        ready: false,
        phase: "connecting_ws",
        label: "Connexion à Mostachar…",
        detail: slowHint || (s.micPipelineReady ? "Micro prêt — établissement de la session" : "Ouverture du canal vocal"),
        blocker: "ws_session",
      };
    }
    if (!s.micPipelineReady || s.audioCtxState !== "running") {
      return {
        ready: false,
        phase: "arming_capture",
        label: "Activation audio…",
        detail: "Préparation de la capture haute qualité",
        blocker: "mic_pipeline",
      };
    }
    if (s.greetingPending) {
      return {
        ready: false,
        phase: "greeting",
        label: "Mostachar vous salue…",
        detail: "Écoutez — votre tour arrive juste après",
        blocker: "greeting_pending",
      };
    }
    if (Number(s.chunksSent || 0) <= 0) {
      return {
        ready: false,
        phase: "confirming_stream",
        label: "Vérification du flux…",
        detail: "Confirmation du premier paquet audio",
        blocker: "first_chunk",
      };
    }
    return {
      ready: true,
      phase: "ready",
      label: "Prêt — parlez maintenant",
      detail: "Micro actif — vous êtes entendu",
      blocker: null,
    };
  }

  const DICTATION_LANG_OPTIONS = [
    { id: "auto", label: "Auto · Darija/FR", short: "Auto", speechLang: "ar-MA" },
    { id: "darija", label: "الدارجة (MA)", short: "الدارجة", speechLang: "ar-MA" },
    { id: "fr", label: "Français", short: "FR", speechLang: "fr-FR" },
    { id: "ar", label: "العربية", short: "AR", speechLang: "ar-MA" },
  ];

  function normalizeDictationLang(raw) {
    const val = String(raw || "auto").trim().toLowerCase();
    if (val === "fr" || val === "fr-fr") return "fr";
    if (val === "darija" || val === "ar-ma" || val === "ma") return "darija";
    if (val === "ar" || val === "ar-sa") return "ar";
    return "auto";
  }

  function getDictationLangOption(raw) {
    const id = normalizeDictationLang(raw);
    return DICTATION_LANG_OPTIONS.find((o) => o.id === id) || DICTATION_LANG_OPTIONS[0];
  }

  function mergeDictationTranscript(baseText, committedFinal, interim, maxLen = 2000) {
    const parts = [];
    const b = String(baseText || "").replace(/\s+$/, "");
    const f = String(committedFinal || "").trim();
    const i = String(interim || "").trim();
    if (b) parts.push(b);
    if (f) parts.push(f);
    if (i) parts.push(i);
    return parts.join(" ").slice(0, maxLen);
  }

  function pickSupportedAudioMimeType(isTypeSupportedFn) {
    const candidates = [
      "audio/webm;codecs=opus",
      "audio/webm",
      "audio/mp4",
      "audio/ogg;codecs=opus",
      "audio/ogg",
    ];
    if (typeof isTypeSupportedFn !== "function") return "";
    for (const mime of candidates) {
      try {
        if (isTypeSupportedFn(mime)) return mime;
      } catch (_) {}
    }
    return "";
  }

  function audioExtFromMime(mime) {
    const base = String(mime || "").split(";")[0].trim().toLowerCase();
    if (base.includes("mp4") || base.includes("m4a")) return "m4a";
    if (base.includes("ogg")) return "ogg";
    if (base.includes("wav")) return "wav";
    return "webm";
  }

  function shouldRestartSpeechRecognition({ dictating, errorCode, restartCount = 0, maxRestarts = 20 } = {}) {
    if (!dictating) return false;
    if (Number(restartCount) >= Number(maxRestarts)) return false;
    const fatal = new Set(["not-allowed", "service-not-allowed", "audio-capture", "aborted", "network", "language-not-supported"]);
    if (errorCode && fatal.has(String(errorCode).toLowerCase())) return false;
    return true;
  }

  /**
   * Dictation readiness state transition helper.
   * Never promotes to `ready` from `onstart` alone — requires `onaudiostart`
   * (or explicit fallback flag for browsers that omit `onaudiostart`).
   */
  function evaluateDictationPhase(eventName, { fallbackConfirmed = false, langLabel = "" } = {}) {
    switch (eventName) {
      case "click":
        return { ready: false, phase: "requesting_mic", label: "Autorisation micro…", detail: "Acceptez l'accès si demandé" };
      case "start":
        if (fallbackConfirmed) {
          return { ready: true, phase: "ready", label: "Prêt — parlez maintenant", detail: "Dictée active" };
        }
        return { ready: false, phase: "arming_audio", label: "Activation audio…", detail: "Préparation du micro" };
      case "audiostart":
        return { ready: true, phase: "ready", label: "Prêt — parlez maintenant", detail: "Dictée active — parlez clairement" };
      case "recording":
        return {
          ready: true,
          phase: "capturing",
          label: "Je vous écoute…",
          detail: langLabel ? `${langLabel} · Appuyez sur Stop pour transcrire` : "Parlez librement · Appuyez sur Stop pour transcrire",
        };
      case "speechstart":
        return { ready: true, phase: "capturing", label: "Je vous écoute…", detail: "Transcription en direct" };
      case "transcribing":
        return {
          ready: false,
          phase: "transcribing",
          label: "Transcription en cours…",
          detail: langLabel ? `Reconnaissance ${langLabel}` : "Reconnaissance Darija / Français",
        };
      case "error":
        return { ready: false, phase: "error", label: "Erreur micro", detail: "" };
      default:
        return { ready: false, phase: "idle", label: "", detail: "" };
    }
  }

  /**
   * Bounded FIFO pre-roll buffer holding recent PCM chunks (~300–500 ms) while
   * the WebSocket / Gemini Live handshake completes, so the first syllable
   * spoken right at the transition is never dropped.
   */
  function createPreRollBuffer(maxSamples = 8192) {
    const cap = Math.max(512, Number(maxSamples) || 8192);
    let queue = [];
    let totalSamples = 0;

    return {
      push(float32Chunk, sampleRate) {
        if (!float32Chunk || !float32Chunk.length) return;
        const copy = new Float32Array(float32Chunk.length);
        copy.set(float32Chunk);
        queue.push({ samples: copy, sampleRate: Number(sampleRate) || 16000 });
        totalSamples += copy.length;
        while (totalSamples > cap && queue.length > 1) {
          const dropped = queue.shift();
          totalSamples -= dropped.samples.length;
        }
      },
      drain() {
        const out = queue;
        queue = [];
        totalSamples = 0;
        return out;
      },
      clear() {
        queue = [];
        totalSamples = 0;
      },
      sizeSamples() {
        return totalSamples;
      },
      sizeChunks() {
        return queue.length;
      },
    };
  }

  /**
   * Lightweight latency waterfall tracer using monotonic timestamps (`nowMs`).
   */
  function createWaterfallTracer(mode, nowFn) {
    const now = typeof nowFn === "function"
      ? nowFn
      : () => (typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now());
    const t0 = now();
    const marks = { click: 0 };
    const serverTimings = {};

    return {
      mode: mode || "live",
      mark(name) {
        if (marks[name] === undefined) {
          const rel = Math.max(0, Math.round(now() - t0));
          marks[name] = rel;
          try {
            if (typeof performance !== "undefined" && performance.mark) {
              performance.mark(`bergag:voice:${mode}:${name}`);
            }
          } catch (_) {}
        }
        return marks[name];
      },
      setServerTimings(timings) {
        if (!timings || typeof timings !== "object") return;
        for (const [k, v] of Object.entries(timings)) {
          if (typeof v === "number" && Number.isFinite(v)) {
            serverTimings[k] = Math.round(v);
          }
        }
      },
      elapsedMs() {
        return Math.max(0, Math.round(now() - t0));
      },
      snapshot() {
        return {
          mode: mode || "live",
          marks: { ...marks },
          serverTimings: { ...serverTimings },
          elapsedMs: Math.max(0, Math.round(now() - t0)),
        };
      },
    };
  }

  /**
   * Gentle ~65 ms Web Audio chime confirming genuine readiness without jarring audio.
   */
  function playReadyChime(ctx, { muted = false, volume = 0.05 } = {}) {
    if (muted || !ctx || ctx.state !== "running") return false;
    try {
      const now = ctx.currentTime;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.exponentialRampToValueAtTime(880, now + 0.055);
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.exponentialRampToValueAtTime(Math.min(0.12, Math.max(0.005, volume)), now + 0.012);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.09);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.1);
      return true;
    } catch (_) {
      return false;
    }
  }

  function formatElapsedSec(ms) {
    const s = Math.max(0, Number(ms || 0)) / 1000;
    return `${s.toFixed(1)} s`;
  }

  /**
   * Shared DOM renderer for `#bergag-agent-voice-stage` (used by both Live Voice and Dictation).
   */
  function updateStageUi(opts) {
    if (typeof document === "undefined") return;
    const stage = document.getElementById("bergag-agent-voice-stage");
    if (!stage) return;
    const labelEl = document.getElementById("bergag-agent-voice-stage-label");
    const detailEl = document.getElementById("bergag-agent-voice-stage-detail");
    const timerEl = document.getElementById("bergag-agent-voice-stage-timer");
    const iconMic = document.getElementById("ms-voice-stage-icon-mic");
    const iconCheck = document.getElementById("ms-voice-stage-icon-check");
    const iconAlert = document.getElementById("ms-voice-stage-icon-alert");
    const dictControls = document.getElementById("bergag-agent-dictate-controls");

    const o = opts || {};
    if (!o.visible) {
      stage.hidden = true;
      stage.classList.add("hidden");
      stage.classList.remove("is-ready", "is-capturing", "is-greeting", "is-error", "is-audio-suspended");
      stage.dataset.phase = "idle";
      stage.dataset.owner = "";
      if (labelEl) labelEl.textContent = "";
      if (detailEl) detailEl.textContent = "";
      if (timerEl) { timerEl.textContent = ""; timerEl.classList.add("hidden"); }
      if (dictControls) dictControls.classList.add("hidden");
      return;
    }
    const phase = String(o.phase || "preparing");
    stage.hidden = false;
    stage.classList.remove("hidden", "is-ready", "is-capturing", "is-greeting", "is-error", "is-audio-suspended");
    if (phase === "ready") stage.classList.add("is-ready");
    else if (phase === "capturing") stage.classList.add("is-capturing");
    else if (phase === "greeting") stage.classList.add("is-greeting");
    else if (phase === "error") stage.classList.add("is-error");
    else if (phase === "audio_suspended") stage.classList.add("is-audio-suspended");
    stage.dataset.phase = phase;
    stage.dataset.owner = String(o.owner || "");

    const isCheck = phase === "ready" || phase === "capturing";
    const isErr = phase === "error" || phase === "audio_suspended";
    if (iconMic) iconMic.classList.toggle("hidden", isCheck || isErr);
    if (iconCheck) iconCheck.classList.toggle("hidden", !isCheck);
    if (iconAlert) iconAlert.classList.toggle("hidden", !isErr);

    if (labelEl && o.label !== undefined) labelEl.textContent = String(o.label || "");
    if (detailEl && o.detail !== undefined) detailEl.textContent = String(o.detail || "");
    if (timerEl) {
      if (o.hideTimer) {
        timerEl.classList.add("hidden");
      } else {
        timerEl.classList.remove("hidden");
        timerEl.textContent = formatElapsedSec(o.elapsedMs || 0);
      }
    }
    if (dictControls) {
      const showDictControls = o.owner === "dictation" && phase !== "error" && phase !== "transcribing";
      dictControls.classList.toggle("hidden", !showDictControls);
    }
  }

  return {
    MIC_ERROR_MESSAGES,
    DICTATION_LANG_OPTIONS,
    normalizeDictationLang,
    getDictationLangOption,
    mergeDictationTranscript,
    pickSupportedAudioMimeType,
    audioExtFromMime,
    shouldRestartSpeechRecognition,
    classifyMicError,
    evaluateLiveReadiness,
    evaluateDictationPhase,
    createPreRollBuffer,
    createWaterfallTracer,
    playReadyChime,
    formatElapsedSec,
    updateStageUi,
  };
});
