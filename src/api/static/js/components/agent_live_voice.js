/* Mostachar Mostachar AI — Gemini Live Audio Client (Slice 3.5)
 *
 * - Echo-cancelled mono capture (`echoCancellation: true`, `noiseSuppression: false`, `autoGainControl: false`).
 * - AudioWorklet off-main-thread capture with muted-gain ScriptProcessor fallback.
 * - Real-time AnalyserNode waveform bars (mic & speaker) + Mostachar avatar state sync.
 * - Mute mic toggle, live session timer (00:00 / 10:00), normalized transcript spacing.
 * - Passes/syncs `thread_id` so voice turns persist in PostgreSQL alongside typed chat.
 * - Bounded auto-reconnect on unexpected drop; stays alive across mobile screen lock / tab switch with Wake Lock + auto-resume.
 */
(() => {
  if (window.__BERGAG_LIVE_VOICE_INIT__) return;
  window.__BERGAG_LIVE_VOICE_INIT__ = true;

  const voiceBtn = document.getElementById("bergag-agent-voice-btn");
  const voiceBar = document.getElementById("bergag-agent-voice-bar");
  const voiceStatus = document.getElementById("bergag-agent-voice-status");
  const voiceTimer = document.getElementById("bergag-agent-voice-timer");
  const voiceSelect = document.getElementById("bergag-agent-voice-select");
  const voiceMute = document.getElementById("bergag-agent-voice-mute");
  const voiceStop = document.getElementById("bergag-agent-voice-stop");
  const voiceOutputBtn = document.getElementById("bergag-agent-voice-output");
  const voiceMeter = document.getElementById("bergag-agent-voice-meter");
  const phaseUserPill = document.getElementById("ms-phase-user");
  const phaseAgentPill = document.getElementById("ms-phase-agent");
  const phaseAgentSpeaker = document.getElementById("ms-phase-agent-speaker");
  const phaseAgentThink = document.getElementById("ms-phase-agent-think");
  const copyAllBtn = document.getElementById("bergag-agent-copy-all-btn");
  const headerAvatar = document.getElementById("ms-header-avatar");
  const msgContainer = document.getElementById("bergag-agent-messages");
  const root = document.getElementById("bergag-agent-root");
  if (!voiceBtn || !root) return;

  const VOICE_STORAGE_KEY = "bergag_live_voice";
  const LIVE_RESUME_KEY = "bergag_live_voice_resume";
  const LIVE_RESUME_TTL_MS = 20000;
  let resumedElapsedSec = 0;
  let pendingManualResume = false;
  try {
    const savedVoice = localStorage.getItem(VOICE_STORAGE_KEY);
    if (voiceSelect && savedVoice && voiceSelect.querySelector(`option[value="${savedVoice}"]`)) {
      voiceSelect.value = savedVoice;
    }
  } catch {}

  const meterBars = voiceMeter ? Array.from(voiceMeter.querySelectorAll(".ms-voice-bar")) : [];

  let ws = null;
  let micStream = null;
  let audioCtx = null;
  let micNode = null;
  let silentGain = null;
  let micAnalyser = null;
  let micFreqData = null;
  let playCtx = null;
  let playWorkletNode = null;
  let playWorkletReady = false;
  let playWorkletUrl = null;
  let playWorkletLevel = 0;
  let playWorkletPlaying = false;
  let playAnalyser = null;
  let playFreqData = null;
  let nextPlayTime = 0;
  let activeSources = [];
  let isActive = false;
  let isMuted = false;
  let isSpeaking = false;
  let lastSpeakingEndMs = 0;
  let lastUserSpeechMs = 0;
  let userSpeechStartMs = 0;
  let sentEndTurnForUtterance = false;
  let noiseFloorRms = 0.006;
  let currentPhase = "idle";
  let pendingGreet = false;
  let playDestNode = null;
  let playAudioEl = null;
  let availableOutputs = [];
  let selectedOutputIdx = 0;
  let dspNodes = [];
  const ECHO_TAIL_COOLDOWN_MS = 220;
  const ECHO_BARGE_IN_RMS = 0.018;
  const ECHO_TAIL_BARGE_IN_RMS = 0.010;
  const GATE_HANGOVER_MS = 900;
  const LOCAL_THINKING_DELAY_MS = 1600;
  const THINKING_FALLBACK_MS = 6000;
  let inServerTool = false;
  let thinkingFallbackTimer = null;
  let pendingSpokenActionId = null;
  const silentB64Cache = new Map();
  const silentBufCache = new Map();
  let wsGen = 0;
  let reconnectTimer = null;
  let resumeHandle = null;
  let resumableSession = false;
  let hasGrantedMic = false;
  let binaryAudioOut = false;
  let pttMediaRecorder = null;
  let pttChunks = [];
  let pttActive = false;
  let pttSpeakReply = true;
  let pttWrapEl = null;
  let diagChunksSent = 0;
  let diagSilentChunks = 0;
  let diagInTr = 0;
  let diagOutAudio = 0;
  let diagLastRms = 0;
  let diagMaxRmsSinceReady = 0;
  let diagReadyAtMs = 0;
  let silentMicWarned = false;
  const VR = window.BergagVoiceReadiness || null;
  let liveTracer = null;
  let liveWsReady = false;
  let liveMicStreamReady = false;
  let liveMicPipelineReady = false;
  let liveGreetingPending = false;
  let liveReadyAnnounced = false;
  let liveReadinessTimer = null;
  let liveReadyHideTimer = null;
  let greetingFallbackTimer = null;
  let zeroChunkWatchdogTimer = null;
  let setupMicPipelinePromise = null;
  let inTrAtSpeechStart = 0;
  let liveErrorState = null;
  const preRollBuffer = VR ? VR.createPreRollBuffer(24000) : null;
  let userStopped = false;
  let reconnectAttempts = 0;
  const MAX_RECONNECTS = 2;
  let wakeLockSentinel = null;
  let isReconnectingOnResume = false;
  let activeThreadId = null;
  let liveUserBubble = null;
  let lastUserBubble = null;
  let userBubbleLocked = false;
  let pendingVoiceSwitch = false;
  let lastUserLang = "";
  let liveAsstBubble = null;
  let sessionStartMs = 0;
  let maxSessionSeconds = 600;
  let timerInterval = null;
  let meterRaf = null;
  let workletUrl = null;

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function appendTranscriptChunk(existing, chunk) {
    if (!chunk) return existing || "";
    if (!existing) return chunk.replace(/^\s+/, "");
    if (/\s$/.test(existing) || /^\s/.test(chunk)) return existing + chunk;
    if (/^[.,!?;:)\]}%»]/.test(chunk) || /[(['«/—-]$/.test(existing)) return existing + chunk;
    // Keep Arabic script fragments joined (Gemini emits Arabic sub-word chunks without spaces).
    // Preserve Gemini Live's own whitespace verbatim — forcing spaces between ASCII fragments
    // splits words mid-word ("cor"+"re"+"ction" -> "cor re ction", "To"+"u"+"tes" -> "To u tes").
    return existing + chunk;
  }

  function fmtMMSS(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function setVoiceStatus(text) {
    if (voiceStatus) voiceStatus.textContent = text;
  }

  const MOSTACHARA_BUST = "/static/img/mascot/mostachara-bust-160.webp?v=20270101k";
  const MOSTACHARA_MED = "/static/img/mascot/mostachara-med-384.webp?v=20270101k";

  function isMostacharaVoice() {
    const v = String((voiceSelect && voiceSelect.value) || "").trim();
    return v === "Kore" || v === "Aoede";
  }

  function personaLabel() {
    return isMostacharaVoice() ? "Mostachara" : "Mostachar";
  }

  function syncPersonaVisuals() {
    const female = isMostacharaVoice();
    const hdr = document.getElementById("bergag-agent-header");
    if (hdr) {
      const titleEl = hdr.querySelector("div.font-bold.tracking-tight");
      if (titleEl && (titleEl.textContent === "MOSTACHAR AI" || titleEl.textContent === "MOSTACHARA AI")) {
        titleEl.textContent = female ? "MOSTACHARA AI" : "MOSTACHAR AI";
      }
      const img = hdr.querySelector("#ms-header-avatar img");
      if (img) {
        if (!img.dataset.maleSrc) img.dataset.maleSrc = img.getAttribute("src") || "";
        img.setAttribute("src", female ? MOSTACHARA_BUST : img.dataset.maleSrc);
      }
    }
  }

  function setVoicePhase(phase, customLabel) {
    currentPhase = phase || "listening";
    const who = personaLabel();
    const LABELS = {
      connecting: "Connexion vocale…",
      greeting: `${who} vous salue…`,
      listening: "À vous de parler…",
      user_speaking: "Vous parlez…",
      thinking: "Réflexion / recherche…",
      agent_speaking: `${who} répond…`,
      muted: "Micro coupé",
    };
    setVoiceStatus(customLabel || LABELS[currentPhase] || "Écoute…");

    const resetPill = (el) => {
      if (!el) return;
      el.style.borderColor = "var(--chat-border)";
      el.style.color = "var(--chat-muted)";
      el.style.background = "transparent";
      el.style.opacity = "0.6";
    };
    resetPill(phaseUserPill);
    resetPill(phaseAgentPill);
    phaseAgentSpeaker?.classList.remove("hidden");
    phaseAgentThink?.classList.add("hidden");

    if (currentPhase === "user_speaking" && phaseUserPill) {
      if (liveReadyAnnounced && liveReadyHideTimer) {
        clearTimeout(liveReadyHideTimer);
        liveReadyHideTimer = null;
        if (VR && typeof VR.updateStageUi === "function") VR.updateStageUi({ visible: false });
      }
      phaseUserPill.style.borderColor = "rgba(16,185,129,0.75)";
      phaseUserPill.style.color = "#34d399";
      phaseUserPill.style.background = "rgba(16,185,129,0.16)";
      phaseUserPill.style.opacity = "1";
      setAvatarState("is-listening");
    } else if (currentPhase === "muted" && phaseUserPill) {
      phaseUserPill.style.borderColor = "rgba(244,63,94,0.65)";
      phaseUserPill.style.color = "#fb7185";
      phaseUserPill.style.background = "rgba(244,63,94,0.12)";
      phaseUserPill.style.opacity = "1";
      setAvatarState("is-idle");
    } else if ((currentPhase === "thinking" || currentPhase === "connecting") && phaseAgentPill) {
      phaseAgentPill.style.borderColor = "rgba(245,158,11,0.75)";
      phaseAgentPill.style.color = "#fbbf24";
      phaseAgentPill.style.background = "rgba(245,158,11,0.14)";
      phaseAgentPill.style.opacity = "1";
      phaseAgentSpeaker?.classList.add("hidden");
      phaseAgentThink?.classList.remove("hidden");
      setAvatarState("is-thinking");
    } else if ((currentPhase === "agent_speaking" || currentPhase === "greeting") && phaseAgentPill) {
      phaseAgentPill.style.borderColor = "rgba(6,182,212,0.8)";
      phaseAgentPill.style.color = "#22d3ee";
      phaseAgentPill.style.background = "rgba(6,182,212,0.16)";
      phaseAgentPill.style.opacity = "1";
      setAvatarState("is-speaking");
    } else {
      setAvatarState("is-listening");
    }
  }

  let stageMascotInst = null;
  let stageMascotMode = "";

  function syncStageMascot(state) {
    const host = document.getElementById("ms-voice-stage-mascot");
    const micIcon = document.getElementById("ms-voice-stage-icon-mic");
    syncPersonaVisuals();
    if (!host) return;
    if (isActive) {
      const female = isMostacharaVoice();
      const targetMode = female ? "female" : "male";
      if (stageMascotMode !== targetMode) {
        try { if (stageMascotInst && typeof stageMascotInst.destroy === "function") stageMascotInst.destroy(); } catch (_) {}
        stageMascotInst = null;
        host.innerHTML = "";
        stageMascotMode = targetMode;
      }
      if (female) {
        if (!host.querySelector("img")) {
          host.innerHTML = `<img src="${MOSTACHARA_MED}" alt="Mostachara" class="w-full h-full object-cover rounded-full" />`;
        }
        host.classList.remove("hidden");
        if (micIcon) micIcon.classList.add("hidden");
        return;
      }
      if (window.MostacharMascot && typeof window.MostacharMascot.mount === "function") {
        if (!stageMascotInst) {
          try {
            stageMascotInst = window.MostacharMascot.mount(host, {
              state: state || "is-listening",
              size: 40,
            });
          } catch (_) {
            stageMascotInst = null;
          }
        }
        if (stageMascotInst) {
          host.classList.remove("hidden");
          if (micIcon) micIcon.classList.add("hidden");
          try {
            if (typeof stageMascotInst.setState === "function") {
              stageMascotInst.setState(state || "is-idle");
            }
          } catch (_) {}
          return;
        }
      }
    }
    if (!isActive && (stageMascotInst || stageMascotMode)) {
      try { if (stageMascotInst && typeof stageMascotInst.destroy === "function") stageMascotInst.destroy(); } catch (_) {}
      stageMascotInst = null;
      stageMascotMode = "";
      host.innerHTML = "";
      host.classList.add("hidden");
      if (micIcon) micIcon.classList.remove("hidden");
    }
  }

  function setAvatarState(state) {
    syncStageMascot(state);
    const targets = ["ms-header-avatar", "ms-mobile-bar-avatar", "ms-desktop-launcher-avatar"]
      .map((id) => document.getElementById(id))
      .filter(Boolean);
    if (headerAvatar && !targets.includes(headerAvatar)) targets.push(headerAvatar);
    if (!targets.length) return;
    targets.forEach((el) => {
      el.classList.remove(
        "is-idle",
        "is-listening",
        "is-thinking",
        "is-researching",
        "is-comparing",
        "is-writing",
        "is-ready",
        "is-speaking",
        "is-uncertain",
        "is-dossier-ready"
      );
      el.classList.add(state || "is-idle");
    });
  }

  function clearGreetingFallback() {
    if (greetingFallbackTimer) {
      clearTimeout(greetingFallbackTimer);
      greetingFallbackTimer = null;
    }
  }

  function scheduleGreetingFallback() {
    clearGreetingFallback();
    greetingFallbackTimer = setTimeout(() => {
      greetingFallbackTimer = null;
      if (isActive && liveGreetingPending && !isPlaybackActive()) {
        liveGreetingPending = false;
        syncLiveReadinessUi();
      }
    }, 8000);
  }

  function clearZeroChunkWatchdog() {
    if (zeroChunkWatchdogTimer) {
      clearTimeout(zeroChunkWatchdogTimer);
      zeroChunkWatchdogTimer = null;
    }
  }

  function scheduleZeroChunkWatchdog() {
    clearZeroChunkWatchdog();
    zeroChunkWatchdogTimer = setTimeout(async () => {
      zeroChunkWatchdogTimer = null;
      if (!isActive || isMuted || !liveMicStreamReady || diagChunksSent > 0) return;
      if (audioCtx && audioCtx.state === "suspended") {
        try { await audioCtx.resume(); } catch {}
      }
      if (!isActive || isMuted || !liveMicStreamReady || diagChunksSent > 0) return;
      if (liveMicStreamReady && !liveMicPipelineReady) {
        try { await setupMicPipeline(); } catch {}
      }
      setTimeout(() => {
        if (!isActive || isMuted || !liveMicStreamReady || diagChunksSent > 0 || silentMicWarned) return;
        silentMicWarned = true;
        console.warn("[BergagLiveVoice] zero PCM chunks sent after session_ready", {
          audioCtxState: audioCtx ? audioCtx.state : "none",
          liveMicStreamReady,
          liveMicPipelineReady,
        });
        setVoiceStatus("Micro inactif — touchez Micro ou réessayez");
        if (VR && typeof VR.updateStageUi === "function") {
          VR.updateStageUi({
            visible: true,
            owner: "live",
            phase: "error",
            label: "Aucun flux micro détecté",
            detail: "Le flux audio n'a pas démarré. Coupez puis relancez le micro.",
            hideTimer: true,
          });
        }
      }, 1500);
    }, 2500);
  }

  function clearReadinessTimers() {
    if (liveReadinessTimer) { clearInterval(liveReadinessTimer); liveReadinessTimer = null; }
    if (liveReadyHideTimer) { clearTimeout(liveReadyHideTimer); liveReadyHideTimer = null; }
    clearGreetingFallback();
    clearZeroChunkWatchdog();
  }

  function syncLiveReadinessUi() {
    if (!isActive || !VR) return;
    const elapsedMs = liveTracer ? liveTracer.elapsedMs() : 0;
    const gate = VR.evaluateLiveReadiness({
      micStreamReady: liveMicStreamReady,
      micPipelineReady: liveMicPipelineReady,
      wsReady: liveWsReady,
      audioCtxState: audioCtx ? audioCtx.state : "none",
      chunksSent: diagChunksSent,
      greetingPending: liveGreetingPending,
      error: liveErrorState,
      elapsedMs,
    });

    if (gate.ready) {
      if (!liveReadyAnnounced) {
        liveReadyAnnounced = true;
        diagReadyAtMs = performance.now();
        diagMaxRmsSinceReady = diagLastRms;
        silentMicWarned = false;
        if (liveTracer) {
          liveTracer.mark("ready_announced");
          window.__BERGAG_VOICE_WATERFALL__ = liveTracer.snapshot();
        }
        VR.playReadyChime(playCtx || audioCtx, { muted: isMuted });
        setVoicePhase("listening", "Prêt — parlez maintenant");
        VR.updateStageUi({
          visible: true,
          owner: "live",
          phase: "ready",
          label: gate.label,
          detail: gate.detail,
          elapsedMs,
          hideTimer: false,
        });
        if (liveReadinessTimer) { clearInterval(liveReadinessTimer); liveReadinessTimer = null; }
        liveReadyHideTimer = setTimeout(() => {
          liveReadyHideTimer = null;
          if (!silentMicWarned && VR) {
            const el = document.getElementById("bergag-agent-voice-stage");
            if (el && el.dataset.owner === "live" && el.dataset.phase === "ready") {
              VR.updateStageUi({ visible: false });
            }
          }
        }, 2200);
        // Zero-input watchdog: warn gently if mic appears completely dead after 2.5 s while unmuted
        setTimeout(() => {
          if (!isActive || isMuted || isPlaybackActive() || silentMicWarned) return;
          if (currentPhase === "listening" && diagMaxRmsSinceReady < 0.0004 && diagChunksSent >= 5) {
            silentMicWarned = true;
            setVoiceStatus("Aucun son détecté — vérifiez votre micro");
            VR.updateStageUi({
              visible: true,
              owner: "live",
              phase: "error",
              label: "Aucun son détecté",
              detail: "Vérifiez que votre micro n'est pas coupé au niveau du système.",
              hideTimer: true,
            });
          }
        }, 2600);
      }
      return;
    }

    const isSilentMicReconnect = reconnectAttempts > 0 && hasGrantedMic && gate.phase === "requesting_mic";
    if (isSilentMicReconnect) {
      setVoiceStatus(`Reconnexion (${reconnectAttempts}/${MAX_RECONNECTS})…`);
      setAvatarState("is-thinking");
      return;
    }
    setVoiceStatus(gate.label);
    VR.updateStageUi({
      visible: true,
      owner: "live",
      phase: gate.phase,
      label: gate.label,
      detail: gate.detail,
      elapsedMs,
      hideTimer: gate.phase === "error" || gate.phase === "audio_suspended",
    });
    if (gate.phase === "greeting") {
      setVoicePhase("greeting", gate.label);
    } else if (gate.phase !== "error") {
      setAvatarState("is-thinking");
    }
  }

  function flushPreRollIfReady() {
    if (!preRollBuffer || !ws || ws.readyState !== WebSocket.OPEN || !liveWsReady) return;
    const queued = preRollBuffer.drain();
    // Don't flush pre-greeting room noise into Gemini while it is about to greet.
    if (liveGreetingPending) return;
    for (const q of queued) {
      sendPcmChunk(q.samples, q.sampleRate);
    }
  }

  function setUiActive(active) {
    isActive = active;
    voiceBtn.classList.toggle("is-live", active);
    voiceBtn.setAttribute("aria-pressed", active ? "true" : "false");
    voiceBtn.title = active ? "Arrêter la conversation vocale" : "Parler à Mostachar (Live Audio)";
    voiceBar?.classList.toggle("hidden", !active);
    if (!active) {
      clearReadinessTimers();
      if (VR && typeof VR.updateStageUi === "function" && !liveErrorState) {
        const el = document.getElementById("bergag-agent-voice-stage");
        if (!el || el.dataset.owner === "live") VR.updateStageUi({ visible: false });
      }
      restoreFromDock();
      setAvatarState("is-idle");
      voiceMeter?.classList.remove("is-speaking", "is-muted");
      for (const b of meterBars) b.style.height = "4px";
    }
    try {
      window.dispatchEvent(new CustomEvent("bergag:live-voice-state", { detail: { active } }));
    } catch (_) {}
  }

  function minimizeToDock() {
    const dock = document.getElementById("bergag-agent-minimized-dock");
    const expandBtn = document.getElementById("bergag-agent-voice-expand");
    if (!isActive || !voiceBar || !dock) return false;
    if (voiceBar.parentElement !== dock) {
      dock.appendChild(voiceBar);
    }
    voiceBar.classList.remove("hidden");
    dock.classList.remove("hidden");
    if (expandBtn) expandBtn.setAttribute("aria-expanded", "false");
    return true;
  }

  function restoreFromDock() {
    const composerWrap = document.getElementById("bergag-agent-composer-wrap");
    const form = document.getElementById("bergag-agent-form");
    const dock = document.getElementById("bergag-agent-minimized-dock");
    const expandBtn = document.getElementById("bergag-agent-voice-expand");
    if (voiceBar && composerWrap && voiceBar.parentElement !== composerWrap) {
      if (form && form.parentElement === composerWrap) {
        composerWrap.insertBefore(voiceBar, form);
      } else {
        composerWrap.prepend(voiceBar);
      }
    }
    dock?.classList.add("hidden");
    if (expandBtn) expandBtn.setAttribute("aria-expanded", "true");
    return true;
  }

  function updateMuteUi() {
    if (voiceMute) {
      voiceMute.setAttribute("aria-pressed", isMuted ? "true" : "false");
      voiceMute.textContent = isMuted ? "Muet" : "Micro";
      voiceMute.style.borderColor = isMuted ? "rgba(244,63,94,0.45)" : "var(--chat-border)";
      voiceMute.style.color = isMuted ? "#fb7185" : "var(--chat-text)";
    }
    voiceMeter?.classList.toggle("is-muted", isMuted);
  }

  function toggleMute() {
    if (!isActive) return;
    isMuted = !isMuted;
    if (micStream) {
      for (const t of micStream.getAudioTracks()) t.enabled = !isMuted;
    }
    updateMuteUi();
    setVoicePhase(isMuted ? "muted" : "listening");
  }

  function startTimer() {
    stopTimer();
    sessionStartMs = Date.now() - Math.max(0, resumedElapsedSec) * 1000;
    resumedElapsedSec = 0;
    const tick = () => {
      const elapsed = (Date.now() - sessionStartMs) / 1000;
      if (voiceTimer) voiceTimer.textContent = `${fmtMMSS(elapsed)} / ${fmtMMSS(maxSessionSeconds)}`;
    };
    tick();
    timerInterval = setInterval(tick, 1000);
  }

  function stopTimer() {
    if (timerInterval) {
      clearInterval(timerInterval);
      timerInterval = null;
    }
  }

  function startMeterLoop() {
    stopMeterLoop();
    const weights = [0.65, 1.0, 0.85, 1.0, 0.6];
    const loop = () => {
      if (!isActive) return;
      let level = 0;
      if (isSpeaking && playWorkletReady) {
        level = Math.min(1, playWorkletLevel * 2.4);
        voiceMeter?.classList.add("is-speaking");
      } else if (isSpeaking && playAnalyser && playFreqData) {
        playAnalyser.getByteFrequencyData(playFreqData);
        let sum = 0;
        for (let i = 0; i < playFreqData.length; i++) sum += playFreqData[i];
        level = Math.min(1, (sum / playFreqData.length) / 90);
        voiceMeter?.classList.add("is-speaking");
      } else if (!isMuted && micAnalyser && micFreqData) {
        micAnalyser.getByteFrequencyData(micFreqData);
        let sum = 0;
        for (let i = 0; i < micFreqData.length; i++) sum += micFreqData[i];
        level = Math.min(1, (sum / micFreqData.length) / 80);
        voiceMeter?.classList.remove("is-speaking");
      }
      for (let i = 0; i < meterBars.length; i++) {
        const jitter = level > 0.05 ? 0.75 + 0.35 * Math.sin(performance.now() / 90 + i * 1.4) : 1;
        const h = Math.round(4 + Math.min(1, level * weights[i] * jitter) * 12);
        meterBars[i].style.height = `${h}px`;
      }
      meterRaf = requestAnimationFrame(loop);
    };
    meterRaf = requestAnimationFrame(loop);
  }

  function stopMeterLoop() {
    if (meterRaf) {
      cancelAnimationFrame(meterRaf);
      meterRaf = null;
    }
  }

  function applyTranscriptCorrection(bubbleEl, original, corrected, reason) {
    if (!bubbleEl || !corrected) return;
    bubbleEl.textContent = corrected;
    const wrap = bubbleEl.parentElement;
    if (!wrap) return;
    wrap.className = "flex flex-col items-end gap-1";
    // Avoid duplicating the "!" badge if Gemini refines the correction a second time.
    wrap.querySelector(".agent-transcript-orig-meta")?.remove();
    const meta = document.createElement("div");
    meta.className = "agent-transcript-orig-meta flex items-center gap-1.5 px-1";
    const tooltip = reason
      ? `Texte original : « ${original} » (${reason})`
      : `Texte original : « ${original} »`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "agent-transcript-orig-btn";
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-label", "Voir le texte original entendu");
    btn.title = tooltip;
    btn.textContent = "!";
    const pop = document.createElement("div");
    pop.className = "agent-transcript-orig-pop hidden";
    pop.dir = "auto";
    pop.innerHTML = `<span class="opacity-70">Audio détecté :</span> « ${esc(original)} »${reason ? ` <span class="opacity-70">· ${esc(reason)}</span>` : ""}`;
    btn.addEventListener("click", () => {
      const open = pop.classList.contains("hidden");
      pop.classList.toggle("hidden", !open);
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    });
    const lbl = document.createElement("span");
    lbl.className = "text-[10px]";
    lbl.style.color = "var(--chat-muted)";
    lbl.textContent = "Corrigé";
    meta.appendChild(lbl);
    meta.appendChild(btn);
    wrap.appendChild(meta);
    wrap.appendChild(pop);
    if (msgContainer) msgContainer.scrollTop = msgContainer.scrollHeight;
  }

  function appendLiveBubble(role, initialText) {
    if (!msgContainer) return null;
    const wrap = document.createElement("div");
    wrap.className = role === "user" ? "flex justify-end" : "flex justify-start";
    const bubble = document.createElement("div");
    bubble.dir = "auto";
    bubble.className =
      role === "user"
        ? "max-w-[85%] rounded-2xl px-3 py-2 text-xs leading-relaxed border"
        : "max-w-[92%] rounded-2xl px-3 py-2 text-xs leading-relaxed border";
    bubble.style.background = role === "user" ? "var(--chat-accent)" : "var(--chat-surface)";
    bubble.style.color = role === "user" ? "var(--chat-accent-ink)" : "var(--chat-text)";
    bubble.style.borderColor = "var(--chat-border)";
    bubble.textContent = initialText;
    wrap.appendChild(bubble);
    msgContainer.appendChild(wrap);
    msgContainer.scrollTop = msgContainer.scrollHeight;
    return bubble;
  }

  function renderVisualCard(card) {
    if (!msgContainer || !card || typeof card !== "object") return;
    const el = document.createElement("div");
    el.className = "rounded-xl p-3 border text-[11.5px] space-y-2";
    el.style.background = "var(--chat-elevated)";
    el.style.borderColor = "var(--chat-border)";
    el.style.color = "var(--chat-text)";

    if (card.kind === "similarity") {
      const c = card.price_corridor;
      const modeBadge =
        card.matching_mode === "hybrid_pgvector_cosine"
          ? "Hybride sémantique + lexical"
          : "Lexical";
      let html = `<div class="flex items-center justify-between gap-2">
        <span class="font-semibold">${esc(card.title || "Comparables")}</span>
        <span class="text-[10px] px-1.5 py-0.5 rounded border" style="border-color: var(--chat-border); color: var(--chat-muted);">${esc(modeBadge)}</span>
      </div>`;
      if (c && c.sample_size > 0 && c.median_mad != null) {
        html += `<div class="text-[11px] font-mono" style="color: var(--chat-accent);">
          Médiane attribuée : <bdi dir="ltr">${esc(Number(c.median_mad).toLocaleString("fr-FR"))} MAD</bdi>
          (n=${esc(c.sample_size)} · ${esc(c.confidence || "Indicatif")})
        </div>`;
      }
      if (Array.isArray(card.closed_awards) && card.closed_awards.length) {
        html += `<div class="space-y-1"><div class="text-[10px] uppercase tracking-wide font-mono" style="color: var(--chat-muted);">Clôturés / Attribués</div>`;
        for (const a of card.closed_awards.slice(0, 3)) {
          const amt = a.amount_ttc_mad ? `${Number(a.amount_ttc_mad).toLocaleString("fr-FR")} MAD` : "Non communiqué";
          html += `<div class="flex items-center justify-between gap-2 text-[11px]">
            <span class="truncate">${esc(a.title || a.reference || "")}</span>
            <bdi dir="ltr" class="font-mono shrink-0 font-semibold">${esc(amt)}</bdi>
          </div>`;
        }
        html += `</div>`;
      }
      if (Array.isArray(card.active_offers) && card.active_offers.length) {
        html += `<div class="space-y-1"><div class="text-[10px] uppercase tracking-wide font-mono" style="color: var(--chat-muted);">Offres actives similaires</div>`;
        for (let i = 0; i < Math.min(4, card.active_offers.length); i++) {
          const o = card.active_offers[i];
          const idxNum = o.index || (i + 1);
          const href = o.url && String(o.url).startsWith("/") ? esc(o.url) : "#";
          html += `<a href="${href}" class="flex items-center justify-between gap-2 text-[11px] underline">
            <span class="truncate"><span class="inline-block font-mono text-[10px] px-1 rounded mr-1 no-underline" style="background: rgba(16,185,129,0.14); color: var(--chat-accent);">#${esc(idxNum)}</span>${esc(o.title || o.reference || "")}</span>
            <span class="font-mono shrink-0">${esc(o.similarity_pct)}%</span>
          </a>`;
        }
        html += `</div>`;
      }
      el.innerHTML = html;
    } else if (card.kind === "offer_summary") {
      const refBadge = card.reference ? ` · Réf. ${esc(card.reference)}` : "";
      const pidBadge = card.portal_id ? `#${esc(card.portal_id)}` : "Offre active";
      const estHtml = card.estimation_mad != null && Number(card.estimation_mad) > 0
        ? ` · Est. <bdi dir="ltr" class="font-mono">${esc(Number(card.estimation_mad).toLocaleString("fr-FR"))} DH</bdi>`
        : "";
      el.innerHTML = `<div class="flex items-center justify-between gap-2 text-[10px] font-mono uppercase tracking-wide" style="color: var(--chat-accent);">
          <span>Offre active · ${pidBadge}${refBadge}</span>
        </div>
        <div class="font-semibold line-clamp-2">${esc(card.title || "Offre")}</div>
        <div class="text-[11px]" style="color: var(--chat-muted);">
          ${esc(card.buyer_name || "")}${card.deadline_at_casa ? " · Clôture " + esc(card.deadline_at_casa) : ""}${estHtml}
        </div>`;
    } else if (card.kind === "law" && Array.isArray(card.items)) {
      el.innerHTML =
        `<div class="font-semibold">${esc(card.title || "Références")}</div>` +
        card.items
          .map(
            (r) =>
              `<div class="text-[11px]">• <strong>${esc(r.source || "")} ${esc(r.article || "")}</strong> — ${esc(r.title || "")}</div>`
          )
          .join("");
    } else if (card.kind === "radar") {
      const med = card.median_award_mad_sample != null ? `${Number(card.median_award_mad_sample).toLocaleString("fr-FR")} MAD` : "—";
      const avg = card.avg_award_mad_sample != null ? `${Number(card.avg_award_mad_sample).toLocaleString("fr-FR")} MAD` : "—";
      const tot = card.total_awarded_mad_sample != null ? `${Number(card.total_awarded_mad_sample).toLocaleString("fr-FR")} MAD` : "—";
      let html = `<div class="flex items-center justify-between gap-2">
        <span class="font-semibold truncate">${esc(card.title || "Radar")}</span>
        <span class="text-[10px] px-1.5 py-0.5 rounded border shrink-0" style="border-color: var(--chat-border); color: var(--chat-muted);">n=${esc(card.sample_count || 0)}</span>
      </div>`;
      html += `<div class="grid grid-cols-2 gap-1.5 text-[11px] font-mono">
        <div><span style="color: var(--chat-muted);">Médiane:</span> <bdi dir="ltr">${esc(med)}</bdi></div>
        <div><span style="color: var(--chat-muted);">Moyenne:</span> <bdi dir="ltr">${esc(avg)}</bdi></div>
        <div><span style="color: var(--chat-muted);">Total (éch.):</span> <bdi dir="ltr">${esc(tot)}</bdi></div>
        <div><span style="color: var(--chat-muted);">Offres moy.:</span> <bdi dir="ltr">${esc(card.avg_bidders_sample ?? "—")}</bdi></div>
      </div>`;
      if (card.concentration && card.concentration.competition_verdict) {
        const cv = card.concentration.competition_verdict;
        const cvLabels = {
          monopoly: "Monopole",
          concentrated: "Concentré",
          competitive: "Concurrentiel",
          single: "1 attrib.",
        };
        const cvColor = cv === "monopoly" ? "#fb7185" : (cv === "concentrated" ? "#f59e0b" : "#34d399");
        html += `<div class="flex items-center justify-between gap-2 px-2 py-1 rounded-lg border text-[10.5px]" style="border-color: ${cvColor}55; color: ${cvColor};">
          <span class="font-semibold">${esc(cvLabels[cv] || cv)}</span>
          <span class="font-mono">Top 1 : ${esc(card.concentration.top_winner_share_pct ?? "—")}% · HHI ${esc(card.concentration.hhi_index ?? "—")}</span>
        </div>`;
      }
      if (Array.isArray(card.top_winners) && card.top_winners.length) {
        html += `<div class="space-y-0.5"><div class="text-[10px] uppercase font-mono" style="color: var(--chat-muted);">Top attributaires</div>`;
        for (const w of card.top_winners.slice(0, 3)) {
          html += `<div class="flex items-center justify-between gap-2 text-[11px]"><span class="truncate">${esc(w.name || "")}</span><span class="font-mono shrink-0">${esc(w.count)}x</span></div>`;
        }
        html += `</div>`;
      }
      if (Array.isArray(card.top_sectors) && card.top_sectors.length) {
        html += `<div class="flex flex-wrap gap-1">${card.top_sectors.slice(0, 3).map((s) => `<span class="text-[10px] px-1.5 py-0.5 rounded border" style="border-color: var(--chat-border); color: var(--chat-muted);">${esc(s.sector)} (${esc(s.count)})</span>`).join("")}</div>`;
      }
      if (card.radar_url && String(card.radar_url).startsWith("/")) {
        html += `<a href="${esc(card.radar_url)}" class="inline-flex items-center gap-1 text-[11px] font-semibold underline" style="color: var(--chat-accent);">Ouvrir le Radar complet →</a>`;
      }
      el.innerHTML = html;
    } else if (card.kind === "confirm_action" && card.action) {
      el.style.borderColor = "rgba(245, 158, 11, 0.55)";
      el.style.borderLeftWidth = "3px";
      el.innerHTML = `<div class="font-semibold">${esc(card.title || "Action proposée")}</div>
        <div class="text-[11px]" style="color: var(--chat-muted);">${esc(card.summary || "")}</div>
        <div class="flex items-center gap-2 pt-1">
          <button type="button" data-voice-apply class="px-3 py-1.5 rounded-lg text-[11px] font-semibold"
                  style="background: var(--chat-accent); color: var(--chat-accent-ink);">${esc(card.action_label || "Appliquer")}</button>
          <button type="button" data-voice-dismiss class="px-2.5 py-1.5 rounded-lg text-[11px] border"
                  style="border-color: var(--chat-border); color: var(--chat-muted);">Ignorer</button>
        </div>`;
      const applyBtn = el.querySelector("[data-voice-apply]");
      const dismissBtn = el.querySelector("[data-voice-dismiss]");
      applyBtn?.addEventListener("click", async () => {
        if (typeof window.BergagAgentApplyUiAction === "function") {
          applyBtn.disabled = true;
          applyBtn.textContent = "Application…";
          await window.BergagAgentApplyUiAction(card.action);
          applyBtn.textContent = "✓ Appliqué";
          dismissBtn?.remove();
        } else {
          applyBtn.textContent = "Ouvrez la fiche offre pour appliquer";
        }
      });
      dismissBtn?.addEventListener("click", () => {
        el.innerHTML = `<div class="text-[11px]" style="color: var(--chat-muted);">Proposition ignorée.</div>`;
      });
    } else if (card.kind === "link_action" && card.url && String(card.url).startsWith("/")) {
      el.innerHTML = `<div class="flex items-center justify-between gap-2">
        <span class="font-semibold truncate">${esc(card.title || "Action")}</span>
        <a href="${esc(card.url)}" class="shrink-0 px-2.5 py-1 rounded-lg text-[11px] font-semibold"
           style="background: var(--chat-accent); color: var(--chat-accent-ink);">${esc(card.label || "Ouvrir")}</a>
      </div>`;
    } else {
      return;
    }
    msgContainer.appendChild(el);
    msgContainer.scrollTop = msgContainer.scrollHeight;
  }

  function floatTo16BitPCMBuffer(float32Arr, inSampleRate, outSampleRate = 16000) {
    let data = float32Arr;
    if (inSampleRate !== outSampleRate) {
      // Anti-aliasing boxcar-averaged downsampler (prevents consonant aliasing on 48kHz -> 16kHz).
      const ratio = inSampleRate / outSampleRate;
      const newLen = Math.max(1, Math.floor(float32Arr.length / ratio));
      const resampled = new Float32Array(newLen);
      for (let i = 0; i < newLen; i++) {
        const start = Math.floor(i * ratio);
        const end = Math.min(float32Arr.length, Math.max(start + 1, Math.floor((i + 1) * ratio)));
        let sum = 0;
        for (let j = start; j < end; j++) sum += float32Arr[j];
        resampled[i] = sum / (end - start);
      }
      data = resampled;
    }
    const buffer = new ArrayBuffer(data.length * 2);
    const view = new DataView(buffer);
    for (let i = 0; i < data.length; i++) {
      let s = data[i];
      // Soft-knee limiter above 0.75 prevents harsh square-wave clipping on close-mic speech.
      const abs = Math.abs(s);
      if (abs > 0.75) {
        s = Math.sign(s) * (0.75 + 0.25 * Math.tanh((abs - 0.75) / 0.25));
      }
      s = Math.max(-1, Math.min(1, s));
      view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return buffer;
  }

  function floatTo16BitPCMBase64(float32Arr, inSampleRate, outSampleRate = 16000) {
    const buffer = floatTo16BitPCMBuffer(float32Arr, inSampleRate, outSampleRate);
    const bytes = new Uint8Array(buffer);
    let bin = "";
    for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin);
  }

  function getSilentPcmBuffer(floatLen, inSampleRate, outSampleRate = 16000) {
    const key = `${floatLen}:${inSampleRate}:${outSampleRate}`;
    let cached = silentBufCache.get(key);
    if (!cached) {
      cached = floatTo16BitPCMBuffer(new Float32Array(floatLen), inSampleRate, outSampleRate);
      silentBufCache.set(key, cached);
    }
    return cached;
  }

  function sendAudioFrame(pcmBufOrB64, isBinary) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (isBinary) {
      ws.send(pcmBufOrB64);
    } else {
      ws.send(JSON.stringify({ type: "audio", data: pcmBufOrB64 }));
    }
  }

  function resetUserUtteranceTracking() {
    userSpeechStartMs = 0;
    lastUserSpeechMs = 0;
    sentEndTurnForUtterance = false;
  }

  function onPlaybackDrained() {
    isSpeaking = false;
    playWorkletPlaying = false;
    playWorkletLevel = 0;
    lastSpeakingEndMs = performance.now();
    if (pendingSpokenActionId && ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(JSON.stringify({ type: "tts_playback_done", action_id: pendingSpokenActionId }));
      } catch {}
      pendingSpokenActionId = null;
    }
    if (isActive && !isMuted) {
      if (liveGreetingPending) {
        liveGreetingPending = false;
        clearGreetingFallback();
        syncLiveReadinessUi();
      } else {
        setVoicePhase("listening");
      }
    }
  }

  function flushPlayback() {
    if (playWorkletNode && playWorkletReady) {
      try { playWorkletNode.port.postMessage({ cmd: "flush" }); } catch {}
    }
    for (const src of activeSources) {
      try { src.stop(); } catch {}
    }
    activeSources = [];
    if (isSpeaking) lastSpeakingEndMs = performance.now();
    isSpeaking = false;
    playWorkletPlaying = false;
    playWorkletLevel = 0;
    if (playCtx) nextPlayTime = playCtx.currentTime;
  }

  function isPlaybackActive() {
    if (!isSpeaking) return false;
    if (playWorkletReady) return playWorkletPlaying;
    if (!playCtx || playCtx.state !== "running" || playCtx.currentTime >= (nextPlayTime + 0.08)) {
      // Safety net: never stay stuck in isSpeaking if a browser missed src.onended.
      activeSources = [];
      isSpeaking = false;
      lastSpeakingEndMs = performance.now();
      return false;
    }
    return true;
  }

  function getSilentPcmBase64(floatLen, inSampleRate, outSampleRate = 16000) {
    const key = `${floatLen}:${inSampleRate}:${outSampleRate}`;
    let cached = silentB64Cache.get(key);
    if (!cached) {
      cached = floatTo16BitPCMBase64(new Float32Array(floatLen), inSampleRate, outSampleRate);
      silentB64Cache.set(key, cached);
    }
    return cached;
  }

  function clearThinkingFallback() {
    if (thinkingFallbackTimer) {
      clearTimeout(thinkingFallbackTimer);
      thinkingFallbackTimer = null;
    }
  }

  function scheduleThinkingFallback() {
    clearThinkingFallback();
    thinkingFallbackTimer = setTimeout(() => {
      thinkingFallbackTimer = null;
      if (isActive && !isMuted && !isPlaybackActive() && !inServerTool && currentPhase === "thinking") {
        setVoicePhase("listening");
      }
    }, THINKING_FALLBACK_MS);
  }

  function ensurePlaybackWorkletUrl() {
    if (playWorkletUrl) return playWorkletUrl;
    const code = `
      class PcmPlaybackProcessor extends AudioWorkletProcessor {
        constructor() {
          super();
          this.inRate = 24000;
          this.step = this.inRate / sampleRate;
          this.cap = 24000 * 12; // 12s ring buffer
          this.ring = new Float32Array(this.cap);
          this.rd = 0;
          this.wr = 0;
          this.count = 0;
          this.frac = 0;
          this.playing = false;
          this.drain = false;
          this.fadeInLeft = 0;
          this.fadeInLen = 96; // 4ms @ 24kHz
          this.lastOut = 0;
          this.reportAcc = 0;
          this.rmsSum = 0;
          this.rmsCnt = 0;
          this.prebufferSamples = Math.floor(24000 * 0.24); // 240ms jitter cushion
          this.port.onmessage = (ev) => {
            const d = ev.data;
            if (!d) return;
            if (d.cmd === "flush") {
              this.rd = 0; this.wr = 0; this.count = 0; this.frac = 0;
              this.playing = false; this.drain = false; this.lastOut = 0;
              this.port.postMessage({ type: "state", playing: false, level: 0 });
              return;
            }
            if (d.cmd === "drain") {
              this.drain = true;
              if (!this.playing && this.count > 0) {
                this.playing = true;
                this.fadeInLeft = this.fadeInLen;
                this.port.postMessage({ type: "state", playing: true, level: 0 });
              } else if (!this.playing && this.count === 0) {
                this.drain = false;
                this.port.postMessage({ type: "state", playing: false, level: 0 });
              }
              return;
            }
            if (d.cmd === "push" && d.samples) {
              const s = d.samples;
              for (let i = 0; i < s.length; i++) {
                if (this.count >= this.cap) {
                  this.rd = (this.rd + 1) % this.cap;
                  this.count--;
                }
                this.ring[this.wr] = s[i];
                this.wr = (this.wr + 1) % this.cap;
                this.count++;
              }
              if (!this.playing && this.count >= this.prebufferSamples) {
                this.playing = true;
                this.drain = false;
                this.fadeInLeft = this.fadeInLen;
                this.port.postMessage({ type: "state", playing: true, level: 0 });
              }
            }
          };
        }
        process(_inputs, outputs) {
          const out = outputs[0] && outputs[0][0];
          if (!out) return true;
          const n = out.length;
          if (!this.playing) {
            for (let i = 0; i < n; i++) {
              this.lastOut *= 0.90;
              out[i] = this.lastOut;
            }
            return true;
          }
          for (let i = 0; i < n; i++) {
            if (this.count < 2) {
              // Smooth exponential decay avoids hard step clicks on Wi-Fi underruns
              this.lastOut *= 0.92;
              out[i] = this.lastOut;
              if (this.drain && Math.abs(this.lastOut) < 0.0005 && this.count < 2) {
                this.playing = false;
                this.drain = false;
                this.count = 0;
                this.rd = this.wr;
                this.frac = 0;
                this.lastOut = 0;
                this.port.postMessage({ type: "state", playing: false, level: 0 });
              }
              continue;
            }
            const idx0 = this.rd;
            const idx1 = (this.rd + 1) % this.cap;
            const sample = this.ring[idx0] + (this.ring[idx1] - this.ring[idx0]) * this.frac;
            let val = sample;
            if (this.fadeInLeft > 0) {
              val *= 1 - (this.fadeInLeft / this.fadeInLen);
              this.fadeInLeft--;
            }
            out[i] = val;
            this.lastOut = val;
            this.rmsSum += val * val;
            this.rmsCnt++;
            this.frac += this.step;
            while (this.frac >= 1 && this.count > 0) {
              this.frac -= 1;
              this.rd = (this.rd + 1) % this.cap;
              this.count--;
            }
          }
          if (this.drain && this.count < 2) {
            this.playing = false;
            this.drain = false;
            this.port.postMessage({ type: "state", playing: false, level: 0 });
          } else {
            this.reportAcc += n;
            if (this.reportAcc >= Math.floor(sampleRate * 0.06)) {
              const lvl = this.rmsCnt > 0 ? Math.sqrt(this.rmsSum / this.rmsCnt) : 0;
              this.reportAcc = 0; this.rmsSum = 0; this.rmsCnt = 0;
              this.port.postMessage({ type: "state", playing: true, level: lvl });
            }
          }
          return true;
        }
      }
      registerProcessor("bergag-pcm-playback", PcmPlaybackProcessor);
    `;
    try {
      const blob = new Blob([code], { type: "application/javascript" });
      playWorkletUrl = URL.createObjectURL(blob);
    } catch {}
    return playWorkletUrl;
  }

  let playWorkletInitPromise = null;
  function ensurePlaybackContext() {
    // Prefer iOS 17+ duplex audio session so speaker output doesn't fall into quiet earpiece routing.
    try {
      if (navigator.audioSession && navigator.audioSession.type !== "play-and-record") {
        navigator.audioSession.type = "play-and-record";
      }
    } catch {}
    if (!playCtx || playCtx.state === "closed") {
      const AC = window.AudioContext || window.webkitAudioContext;
      // Use native hardware sample rate so playback matches capture AudioContext (avoids OS dual-rate crackle);
      // the AudioWorklet interpolates 24 kHz -> hardware rate smoothly inside the audio render thread.
      playCtx = new AC();
      playWorkletReady = false;
      playWorkletNode = null;
      playAnalyser = playCtx.createAnalyser();
      playAnalyser.fftSize = 64;
      playFreqData = new Uint8Array(playAnalyser.frequencyBinCount);
      playAnalyser.connect(playCtx.destination);
      nextPlayTime = playCtx.currentTime;
      if (playCtx.audioWorklet && typeof AudioWorkletNode === "function" && !playWorkletInitPromise) {
        const targetCtx = playCtx;
        playWorkletInitPromise = (async () => {
          try {
            const url = ensurePlaybackWorkletUrl();
            if (!url || targetCtx.state === "closed") return;
            await targetCtx.audioWorklet.addModule(url);
            if (targetCtx !== playCtx || targetCtx.state === "closed") return;
            const node = new AudioWorkletNode(targetCtx, "bergag-pcm-playback", {
              numberOfInputs: 0,
              numberOfOutputs: 1,
              outputChannelCount: [1],
            });
            node.port.onmessage = (ev) => {
              const d = ev.data;
              if (!d || d.type !== "state") return;
              playWorkletLevel = Number(d.level || 0);
              if (d.playing) {
                playWorkletPlaying = true;
                if (!isSpeaking) {
                  isSpeaking = true;
                  setVoicePhase("agent_speaking");
                }
              } else if (playWorkletPlaying) {
                onPlaybackDrained();
              }
            };
            node.connect(playCtx.destination);
            playWorkletNode = node;
            playWorkletReady = true;
          } catch {
            playWorkletReady = false;
          } finally {
            playWorkletInitPromise = null;
          }
        })();
      }
    }
    if (playCtx.state === "suspended") {
      playCtx.resume().catch(() => {});
    }
    return playCtx;
  }

  async function refreshAudioOutputs() {
    if (!voiceOutputBtn || !playAudioEl || typeof playAudioEl.setSinkId !== "function") return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
    try {
      const devices = await navigator.mediaDevices.enumerateDevices();
      availableOutputs = devices.filter((d) => d.kind === "audiooutput");
      voiceOutputBtn.classList.toggle("hidden", availableOutputs.length < 2);
    } catch {}
  }

  async function cycleAudioOutput() {
    if (!playAudioEl || typeof playAudioEl.setSinkId !== "function" || availableOutputs.length < 2) return;
    selectedOutputIdx = (selectedOutputIdx + 1) % availableOutputs.length;
    const dev = availableOutputs[selectedOutputIdx];
    try {
      await playAudioEl.setSinkId(dev.deviceId);
      const shortLabel = (dev.label || `Sortie ${selectedOutputIdx + 1}`).split("(")[0].trim().slice(0, 14);
      if (voiceOutputBtn) voiceOutputBtn.textContent = `🔊 ${shortLabel}`;
    } catch {}
  }

  function enqueueAudio24kFloats(floats) {
    ensurePlaybackContext();
    if (!floats || floats.length <= 0) return;

    // Preferred path: dedicated AudioWorklet jitter ring buffer (zero chunk-boundary clicks/GC churn).
    if (playWorkletNode && playWorkletReady) {
      playWorkletNode.port.postMessage({ cmd: "push", samples: floats }, [floats.buffer]);
      isSpeaking = true;
      playWorkletPlaying = true;
      setVoicePhase("agent_speaking");
      return;
    }

    // Fallback path: AudioBufferSourceNode with 220ms jitter lead + 4ms fade-in AND fade-out.
    const now = playCtx.currentTime;
    const isGap = activeSources.length === 0 || nextPlayTime < (now + 0.010);
    const fadeSamples = Math.min(96, Math.floor(floats.length / 4));
    if (isGap) {
      for (let i = 0; i < fadeSamples; i++) floats[i] *= i / fadeSamples;
    }
    for (let i = 0; i < fadeSamples; i++) {
      floats[floats.length - 1 - i] *= i / fadeSamples;
    }
    const buf = playCtx.createBuffer(1, floats.length, 24000);
    buf.getChannelData(0).set(floats);
    const src = playCtx.createBufferSource();
    src.buffer = buf;
    src.connect(playAnalyser);
    const leadSec = isGap ? 0.22 : 0.0;
    const startAt = Math.max(nextPlayTime, now + leadSec);
    src.start(startAt);
    nextPlayTime = startAt + buf.duration;
    activeSources.push(src);
    isSpeaking = true;
    setVoicePhase("agent_speaking");
    src.onended = () => {
      activeSources = activeSources.filter((x) => x !== src);
      if (activeSources.length === 0) onPlaybackDrained();
    };
  }

  function enqueueAudio24kBytes(arrayBuf) {
    if (!arrayBuf || arrayBuf.byteLength < 2) return;
    const evenLen = arrayBuf.byteLength - (arrayBuf.byteLength % 2);
    const view = new DataView(arrayBuf, 0, evenLen);
    const n = evenLen / 2;
    const floats = new Float32Array(n);
    for (let i = 0; i < n; i++) floats[i] = view.getInt16(i * 2, true) / 0x8000;
    enqueueAudio24kFloats(floats);
  }

  function enqueueAudio24k(base64Pcm) {
    const bin = atob(base64Pcm);
    const evenLen = bin.length - (bin.length % 2);
    if (evenLen <= 0) return;
    const bytes = new Uint8Array(evenLen);
    for (let i = 0; i < evenLen; i++) bytes[i] = bin.charCodeAt(i);
    enqueueAudio24kBytes(bytes.buffer);
  }

  function chunkRms(float32Arr) {
    let sum = 0;
    for (let i = 0; i < float32Arr.length; i++) {
      const v = float32Arr[i];
      sum += v * v;
    }
    return float32Arr.length ? Math.sqrt(sum / float32Arr.length) : 0;
  }

  function sendPcmChunk(float32Arr, sampleRate) {
    if (isMuted) return;
    // Buffer the last ~500 ms while WS/Gemini Live handshake completes so early speech isn't clipped.
    if (!ws || ws.readyState !== WebSocket.OPEN || !liveWsReady) {
      if (preRollBuffer && isActive) preRollBuffer.push(float32Arr, sampleRate);
      return;
    }
    const rms = chunkRms(float32Arr);
    if (liveReadyAnnounced && rms > diagMaxRmsSinceReady) diagMaxRmsSinceReady = rms;
    const nowMs = performance.now();
    const playingNow = isPlaybackActive();

    // Update UI phase indicator from real mic level — NEVER drop silence frames from Gemini's stream,
    // because Gemini's server-side VAD needs continuous trailing silence to detect end-of-speech!
    // Also keep sending digital silence while the opening greeting is pending (before its first audio
    // chunk arrives) so room noise or early speech never collides with send_client_content(greet_hint).
    if (liveGreetingPending && !playingNow) {
      const silFrame = binaryAudioOut
        ? getSilentPcmBuffer(float32Arr.length, sampleRate, 16000)
        : getSilentPcmBase64(float32Arr.length, sampleRate, 16000);
      diagSilentChunks += 1;
      diagChunksSent += 1;
      sendAudioFrame(silFrame, binaryAudioOut);
      return;
    }
    if (playingNow || (nowMs - lastSpeakingEndMs) < ECHO_TAIL_COOLDOWN_MS) {
      const bargeThreshold = playingNow ? ECHO_BARGE_IN_RMS : ECHO_TAIL_BARGE_IN_RMS;
      if (rms < bargeThreshold) {
        // Send cached digital silence instead of dropping frames so playback echo never triggers self-replies.
        const silFrame = binaryAudioOut
          ? getSilentPcmBuffer(float32Arr.length, sampleRate, 16000)
          : getSilentPcmBase64(float32Arr.length, sampleRate, 16000);
        diagSilentChunks += 1;
        diagChunksSent += 1;
        sendAudioFrame(silFrame, binaryAudioOut);
        return;
      }
      lastUserSpeechMs = nowMs;
    } else {
      const uiThreshold = Math.max(0.007, Math.min(0.035, noiseFloorRms * 2.2));
      if (rms >= uiThreshold) {
        if (!userSpeechStartMs) {
          userSpeechStartMs = nowMs;
          inTrAtSpeechStart = diagInTr;
        }
        lastUserSpeechMs = nowMs;
        // Allow returning from local "Traitement…" hangover if the user keeps speaking!
        if (currentPhase !== "user_speaking" && !inServerTool && currentPhase !== "greeting") {
          clearThinkingFallback();
          setVoicePhase("user_speaking");
        }
      } else {
        noiseFloorRms = Math.max(0.002, Math.min(0.015, noiseFloorRms * 0.94 + rms * 0.06));
        const silenceMs = nowMs - lastUserSpeechMs;
        const spokeMs = userSpeechStartMs ? (lastUserSpeechMs - userSpeechStartMs) : 0;
        // Do NOT emit client `end_turn` (`audio_stream_end=True`) during Gemini server auto-VAD —
        // let server-side VAD (1200ms, END_SENSITIVITY_LOW) own turn completion cleanly.
        if (silenceMs > GATE_HANGOVER_MS && currentPhase === "user_speaking") {
          if (spokeMs >= 450 && silenceMs >= LOCAL_THINKING_DELAY_MS) {
            userSpeechStartMs = 0;
            setVoicePhase("thinking", "Traitement…");
            scheduleThinkingFallback();
          }
        }
      }
    }

    const outFrame = binaryAudioOut
      ? floatTo16BitPCMBuffer(float32Arr, sampleRate, 16000)
      : floatTo16BitPCMBase64(float32Arr, sampleRate, 16000);
    diagChunksSent += 1;
    diagLastRms = rms;
    if (diagChunksSent === 1) {
      if (liveTracer) liveTracer.mark("first_pcm_sent");
      if (!liveReadyAnnounced) syncLiveReadinessUi();
    }
    if (diagChunksSent === 1 || diagChunksSent === 20 || diagChunksSent % 120 === 0) {
      const playRemMs = playCtx && nextPlayTime > playCtx.currentTime
        ? Math.round((nextPlayTime - playCtx.currentTime) * 1000)
        : 0;
      window.__BERGAG_LIVE_DIAG__ = {
        audioCtxState: audioCtx ? audioCtx.state : "none",
        playCtxState: playCtx ? playCtx.state : "none",
        playWorkletReady,
        binaryAudioOut,
        resumable: Boolean(resumeHandle),
        sampleRate,
        rms: Number(rms.toFixed(4)),
        chunksSent: diagChunksSent,
        silentChunks: diagSilentChunks,
        playRemainingMs: playRemMs,
        inServerTool,
        inTr: diagInTr,
        outAudio: diagOutAudio,
        phase: currentPhase,
        isSpeaking,
      };
      console.info("[BergagLiveVoice]", window.__BERGAG_LIVE_DIAG__);
    }
    sendAudioFrame(outFrame, binaryAudioOut);
  }

  async function copyConversation() {
    if (!msgContainer) return false;
    const lines = [];
    for (const child of Array.from(msgContainer.children)) {
      const userEl = child.querySelector(".agent-msg-user");
      const asstEl = child.querySelector(".agent-msg-assistant");
      if (userEl && userEl.textContent.trim()) {
        lines.push(`Utilisateur : ${userEl.textContent.trim()}`);
      } else if (asstEl && asstEl.textContent.trim()) {
        lines.push(`Mostachar : ${asstEl.textContent.trim()}`);
      } else {
        const txt = (child.innerText || child.textContent || "").trim();
        if (!txt) continue;
        const isRight = child.classList.contains("justify-end") || child.classList.contains("items-end");
        lines.push(`${isRight ? "Utilisateur" : "Mostachar"} : ${txt}`);
      }
    }
    const payload = lines.join("\n\n");
    if (!payload) return false;
    let ok = false;
    try {
      await navigator.clipboard.writeText(payload);
      ok = true;
    } catch {
      try {
        const ta = document.createElement("textarea");
        ta.value = payload;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand("copy");
        ta.remove();
      } catch {}
    }
    if (copyAllBtn && ok) {
      const prevTitle = copyAllBtn.title;
      copyAllBtn.title = "Conversation copiée !";
      copyAllBtn.style.color = "var(--chat-accent)";
      setTimeout(() => {
        copyAllBtn.title = prevTitle;
        copyAllBtn.style.color = "";
      }, 1800);
    }
    return ok;
  }

  let prewarmedWorkletUrl = null;
  let micPermissionState = "unknown";
  let lastWarmupAtMs = 0;
  const WARMUP_COOLDOWN_MS = 60000;

  function ensureWorkletUrl() {
    if (prewarmedWorkletUrl) return prewarmedWorkletUrl;
    const workletCode = `
      class PcmCaptureProcessor extends AudioWorkletProcessor {
        constructor() { super(); this._buf = []; this._len = 0; }
        process(inputs) {
          const ch = inputs[0] && inputs[0][0];
          if (!ch) return true;
          this._buf.push(ch.slice());
          this._len += ch.length;
          if (this._len >= 2048) {
            const out = new Float32Array(this._len);
            let off = 0;
            for (const b of this._buf) { out.set(b, off); off += b.length; }
            this._buf = []; this._len = 0;
            this.port.postMessage(out, [out.buffer]);
          }
          return true;
        }
      }
      registerProcessor('bergag-pcm-capture', PcmCaptureProcessor);
    `;
    try {
      const blob = new Blob([workletCode], { type: "application/javascript" });
      prewarmedWorkletUrl = URL.createObjectURL(blob);
    } catch (_) {}
    return prewarmedWorkletUrl;
  }

  function prewarmVoiceSafely() {
    // Privacy- & billing-safe pre-warm: NEVER calls getUserMedia() and NEVER opens /ws/agent/live.
    ensureWorkletUrl();
    if (navigator.permissions && typeof navigator.permissions.query === "function") {
      navigator.permissions.query({ name: "microphone" })
        .then((res) => { micPermissionState = res.state || "unknown"; })
        .catch(() => {});
    }
    const now = Date.now();
    if (now - lastWarmupAtMs < WARMUP_COOLDOWN_MS) return;
    lastWarmupAtMs = now;
    try {
      fetch("/api/agent/live/warmup", { method: "POST", credentials: "same-origin" }).catch(() => {});
    } catch (_) {}
  }

  async function setupMicPipeline() {
    if (liveMicPipelineReady && micNode) return;
    if (setupMicPipelinePromise) return setupMicPipelinePromise;
    setupMicPipelinePromise = (async () => {
      try {
        if (!micStream) return;
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!audioCtx || audioCtx.state === "closed") {
          audioCtx = new AC();
        }
        if (audioCtx.state === "suspended") {
          try { await audioCtx.resume(); } catch {}
        }
        if (micNode) {
          try { micNode.disconnect(); } catch {}
          micNode = null;
        }
        for (const n of dspNodes) {
          try { n.disconnect(); } catch {}
        }
        dspNodes = [];
        if (silentGain) {
          try { silentGain.disconnect(); } catch {}
          silentGain = null;
        }

        const source = audioCtx.createMediaStreamSource(micStream);
        // Clean speech-band filtering: remove hum/rumble (<90Hz) and prevent >7.2kHz aliasing before 16kHz resample.
        // Avoid DynamicsCompressor so soft speech vs noise SNR stays natural for Gemini's VAD.
        const highpass = audioCtx.createBiquadFilter();
        highpass.type = "highpass";
        highpass.frequency.value = 70;
        highpass.Q.value = 0.7;

        const lowpass = audioCtx.createBiquadFilter();
        lowpass.type = "lowpass";
        lowpass.frequency.value = 7600;
        lowpass.Q.value = 0.7;

        source.connect(highpass);
        highpass.connect(lowpass);
        dspNodes = [source, highpass, lowpass];

        micAnalyser = audioCtx.createAnalyser();
        micAnalyser.fftSize = 64;
        micFreqData = new Uint8Array(micAnalyser.frequencyBinCount);
        lowpass.connect(micAnalyser);

        silentGain = audioCtx.createGain();
        silentGain.gain.value = 0; // Mute mic path to speakers while keeping graph pulled!
        silentGain.connect(audioCtx.destination);

        // Preferred: off-main-thread AudioWorkletNode (reuses pre-warmed Blob URL).
        if (audioCtx.audioWorklet && typeof AudioWorkletNode === "function") {
          try {
            const url = ensureWorkletUrl();
            if (url) {
              await audioCtx.audioWorklet.addModule(url);
              const node = new AudioWorkletNode(audioCtx, "bergag-pcm-capture", {
                numberOfInputs: 1,
                numberOfOutputs: 1,
                outputChannelCount: [1],
              });
              node.port.onmessage = (ev) => sendPcmChunk(ev.data, audioCtx.sampleRate);
              lowpass.connect(node);
              node.connect(silentGain); // Prevents Chromium/WebKit from culling the capture node!
              micNode = node;
              liveMicPipelineReady = true;
              return;
            }
          } catch {
            // Fall through to muted-gain ScriptProcessor fallback for older Safari or duplicate registration.
          }
        }

        const proc = audioCtx.createScriptProcessor(4096, 1, 1);
        proc.onaudioprocess = (ae) => sendPcmChunk(ae.inputBuffer.getChannelData(0), audioCtx.sampleRate);
        lowpass.connect(proc);
        proc.connect(silentGain);
        micNode = proc;
        liveMicPipelineReady = true;
      } finally {
        setupMicPipelinePromise = null;
      }
    })();
    return setupMicPipelinePromise;
  }

  async function cleanupMediaAndWs(opts = {}) {
    const resetSession = Boolean(opts && opts.resetSession);
    wsGen += 1;
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    clearReadinessTimers();
    stopTimer();
    stopMeterLoop();
    clearThinkingFallback();
    liveWsReady = false;
    liveMicStreamReady = false;
    liveMicPipelineReady = false;
    setupMicPipelinePromise = null;
    liveGreetingPending = false;
    liveReadyAnnounced = false;
    binaryAudioOut = false;
    inTrAtSpeechStart = 0;
    if (resetSession) {
      resumeHandle = null;
      resumableSession = false;
    }
    if (preRollBuffer) preRollBuffer.clear();
    inServerTool = false;
    pendingSpokenActionId = null;
    resetUserUtteranceTracking();
    flushPlayback();
    if (micNode) {
      try { micNode.disconnect(); } catch {}
      micNode = null;
    }
    for (const n of dspNodes) {
      try { n.disconnect(); } catch {}
    }
    dspNodes = [];
    if (silentGain) {
      try { silentGain.disconnect(); } catch {}
      silentGain = null;
    }
    if (workletUrl) {
      try { URL.revokeObjectURL(workletUrl); } catch {}
      workletUrl = null;
    }
    micAnalyser = null;
    micFreqData = null;
    if (audioCtx) {
      try { await audioCtx.close(); } catch {}
      audioCtx = null;
    }
    if (opts.closePlayback !== false) {
      if (playWorkletNode) {
        try { playWorkletNode.disconnect(); } catch {}
        playWorkletNode = null;
      }
      playWorkletReady = false;
      playWorkletInitPromise = null;
      if (playCtx) {
        try { await playCtx.close(); } catch {}
        playCtx = null;
      }
      playAnalyser = null;
      playFreqData = null;
    }
    if (micStream) {
      for (const t of micStream.getTracks()) {
        try { t.stop(); } catch {}
      }
      micStream = null;
    }
    if (ws) {
      const oldWs = ws;
      ws = null;
      try {
        oldWs.onopen = null;
        oldWs.onmessage = null;
        oldWs.onerror = null;
        oldWs.onclose = null;
        if (oldWs.readyState === WebSocket.OPEN) oldWs.send(JSON.stringify({ type: "close" }));
        oldWs.close();
      } catch {}
    }
    liveUserBubble = null;
    lastUserBubble = null;
    userBubbleLocked = false;
    liveAsstBubble = null;
  }

  async function requestWakeLock() {
    if (!isActive || userStopped || document.hidden) return;
    if (!("wakeLock" in navigator) || !navigator.wakeLock || typeof navigator.wakeLock.request !== "function") return;
    if (wakeLockSentinel && !wakeLockSentinel.released) return;
    try {
      const sentinel = await navigator.wakeLock.request("screen");
      wakeLockSentinel = sentinel;
      sentinel.addEventListener("release", () => {
        if (wakeLockSentinel === sentinel) wakeLockSentinel = null;
      });
    } catch {
      // Unsupported context (e.g. battery saver / HTTP) — gracefully continue.
    }
  }

  function releaseWakeLock() {
    const s = wakeLockSentinel;
    wakeLockSentinel = null;
    if (s && !s.released) {
      try { s.release().catch(() => {}); } catch {}
    }
  }

  function setMediaSessionActive(active) {
    if (!("mediaSession" in navigator) || !navigator.mediaSession) return;
    try {
      if (active) {
        if (typeof MediaMetadata === "function") {
          navigator.mediaSession.metadata = new MediaMetadata({
            title: "Mostachar AI — Appel en direct",
            artist: "Bergag Marchés Publics",
          });
        }
        navigator.mediaSession.playbackState = "playing";
        try {
          navigator.mediaSession.setActionHandler("pause", () => { if (isActive && !isMuted) toggleMute(); });
          navigator.mediaSession.setActionHandler("play", () => { if (isActive && isMuted) toggleMute(); });
          navigator.mediaSession.setActionHandler("stop", () => { if (isActive) stopSession(); });
        } catch {}
      } else {
        navigator.mediaSession.playbackState = "none";
        navigator.mediaSession.metadata = null;
        try {
          navigator.mediaSession.setActionHandler("pause", null);
          navigator.mediaSession.setActionHandler("play", null);
          navigator.mediaSession.setActionHandler("stop", null);
        } catch {}
      }
    } catch {}
  }

  async function resumeAfterVisibilityChange() {
    if (!isActive || userStopped || isReconnectingOnResume) return;
    await requestWakeLock();
    setMediaSessionActive(true);
    // Resume Web Audio contexts suspended by mobile OS during screen lock.
    try {
      if (audioCtx && audioCtx.state === "suspended") await audioCtx.resume();
    } catch {}
    try {
      if (playCtx && playCtx.state === "suspended") await playCtx.resume();
    } catch {}
    const micEnded = !micStream || micStream.getTracks().every((t) => t.readyState === "ended");
    const wsClosed = !ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING;
    if (wsClosed || micEnded) {
      isReconnectingOnResume = true;
      try {
        reconnectAttempts = 0;
        setVoiceStatus("Reprise de l'appel…");
        setAvatarState("is-thinking");
        if (wsClosed) {
          await cleanupMediaAndWs();
        }
        const needMic = !micStream || micStream.getTracks().every((t) => t.readyState === "ended");
        if (needMic) {
          micStream = await navigator.mediaDevices.getUserMedia({
            audio: {
              echoCancellation: true,
              noiseSuppression: false,
              autoGainControl: false,
              channelCount: 1,
            },
          });
          liveMicStreamReady = true;
          await setupMicPipeline();
          liveMicPipelineReady = Boolean(micNode);
          startMeterLoop();
        }
        if (isActive && !userStopped && (!ws || ws.readyState !== WebSocket.OPEN)) {
          await connectWs();
        }
        syncLiveReadinessUi();
      } catch (err) {
        console.warn("[BergagLiveVoice] resume after unlock failed:", err);
        setVoiceStatus("Appuyez sur Micro pour reprendre");
      } finally {
        isReconnectingOnResume = false;
      }
    } else {
      syncLiveReadinessUi();
    }
  }

  function speakTextWithBrowserTts(text) {
    if (!pttSpeakReply || typeof window.speechSynthesis === "undefined" || !text) return;
    try {
      window.speechSynthesis.cancel();
      const cleaned = String(text).replace(/[*_`#>]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 700);
      if (!cleaned) return;
      const utter = new SpeechSynthesisUtterance(cleaned);
      const isArabic = /[\u0600-\u06FF]/.test(cleaned);
      utter.lang = isArabic ? "ar-MA" : "fr-FR";
      const voices = window.speechSynthesis.getVoices ? window.speechSynthesis.getVoices() : [];
      const match = voices.find((v) => v.lang && v.lang.toLowerCase().startsWith(isArabic ? "ar" : "fr"));
      if (match) utter.voice = match;
      utter.rate = 1.05;
      window.speechSynthesis.speak(utter);
    } catch {}
  }

  function stopPttFallback() {
    if (pttMediaRecorder && pttMediaRecorder.state !== "inactive") {
      try { pttMediaRecorder.stop(); } catch {}
    }
    pttMediaRecorder = null;
    pttChunks = [];
    pttActive = false;
    try { window.speechSynthesis?.cancel(); } catch {}
    if (pttWrapEl) {
      pttWrapEl.remove();
      pttWrapEl = null;
    }
  }

  function startPttFallback(reasonMsg) {
    const composerWrap = document.getElementById("bergag-agent-composer-wrap");
    if (!composerWrap) return;
    stopPttFallback();
    const wrap = document.createElement("div");
    wrap.id = "bergag-agent-ptt-fallback";
    wrap.className = "rounded-xl px-3 py-2 mb-1.5 border text-[11.5px] flex flex-wrap items-center justify-between gap-2";
    wrap.style.background = "var(--chat-elevated)";
    wrap.style.borderColor = "rgba(16,185,129,0.45)";
    wrap.style.color = "var(--chat-text)";
    wrap.innerHTML = `<span class="truncate min-w-0 font-medium">${esc(reasonMsg || "Mode vocal sécurisé (Appuyer pour parler)")}</span>
      <span class="flex items-center gap-1.5 shrink-0">
        <button type="button" data-ptt-rec class="px-2.5 py-1 rounded-lg text-[11px] font-semibold"
                style="background: var(--chat-accent); color: var(--chat-accent-ink);">Parler</button>
        <button type="button" data-ptt-tts class="px-2 py-1 rounded-lg text-[11px] border"
                style="border-color: var(--chat-border); color: var(--chat-muted);">${pttSpeakReply ? "Audio ON" : "Audio OFF"}</button>
        <button type="button" data-ptt-retry class="px-2 py-1 rounded-lg text-[11px] border"
                style="border-color: var(--chat-border); color: var(--chat-text);">Live</button>
        <button type="button" data-ptt-close class="px-1.5 py-1 rounded-lg text-[11px]"
                style="color: var(--chat-muted);" aria-label="Fermer le mode sécurisé">✕</button>
      </span>`;
    composerWrap.prepend(wrap);
    pttWrapEl = wrap;

    const recBtn = wrap.querySelector("[data-ptt-rec]");
    const ttsBtn = wrap.querySelector("[data-ptt-tts]");
    const retryBtn = wrap.querySelector("[data-ptt-retry]");
    const closeBtn = wrap.querySelector("[data-ptt-close]");

    ttsBtn?.addEventListener("click", () => {
      pttSpeakReply = !pttSpeakReply;
      ttsBtn.textContent = pttSpeakReply ? "Audio ON" : "Audio OFF";
      if (!pttSpeakReply) {
        try { window.speechSynthesis?.cancel(); } catch {}
      }
    });
    retryBtn?.addEventListener("click", () => {
      stopPttFallback();
      startSession();
    });
    closeBtn?.addEventListener("click", stopPttFallback);

    recBtn?.addEventListener("click", async () => {
      if (pttActive && pttMediaRecorder && pttMediaRecorder.state !== "inactive") {
        pttMediaRecorder.stop();
        return;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder !== "function") {
        appendLiveBubble("assistant", "Enregistrement audio indisponible sur ce navigateur — écrivez votre question.");
        return;
      }
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: false, autoGainControl: false } });
        const mime = (VR && typeof VR.pickSupportedAudioMimeType === "function")
          ? VR.pickSupportedAudioMimeType((m) => MediaRecorder.isTypeSupported(m))
          : "";
        const rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
        pttChunks = [];
        pttMediaRecorder = rec;
        pttActive = true;
        recBtn.textContent = "Envoyer";
        recBtn.style.background = "#e11d48";
        recBtn.style.color = "#ffffff";
        rec.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) pttChunks.push(ev.data); };
        rec.onstop = async () => {
          pttActive = false;
          for (const t of stream.getTracks()) { try { t.stop(); } catch {} }
          recBtn.disabled = true;
          recBtn.textContent = "Envoi…";
          recBtn.style.background = "var(--chat-accent)";
          recBtn.style.color = "var(--chat-accent-ink)";
          try {
            const blob = new Blob(pttChunks, { type: rec.mimeType || "audio/webm" });
            const fd = new FormData();
            fd.append("file", blob, "ptt.webm");
            fd.append("lang", lastUserLang || "auto");
            const headers = {};
            const tok = window.BergagAPI && typeof window.BergagAPI.getToken === "function" ? window.BergagAPI.getToken() : "";
            if (tok) headers.Authorization = `Bearer ${tok}`;
            const resp = await fetch("/api/agent/dictate", { method: "POST", body: fd, headers, credentials: "same-origin" });
            const data = await resp.json().catch(() => ({}));
            const txt = String(data.text || "").trim();
            if (!txt) {
              appendLiveBubble("assistant", "Je n'ai pas bien entendu — réessayez en parlant plus près du micro.");
            } else {
              const prevCount = msgContainer ? msgContainer.querySelectorAll(".agent-msg-assistant").length : 0;
              if (window.BergagAgent && typeof window.BergagAgent.ask === "function") {
                window.BergagAgent.ask(txt, true);
                if (pttSpeakReply && msgContainer) {
                  let checks = 0;
                  let lastLen = -1;
                  const waitTimer = setInterval(() => {
                    checks += 1;
                    const nodes = msgContainer.querySelectorAll(".agent-msg-assistant");
                    if (nodes.length > prevCount) {
                      const latest = nodes[nodes.length - 1];
                      const curText = (latest.textContent || "").trim();
                      if (curText.length > 0 && curText.length === lastLen) {
                        clearInterval(waitTimer);
                        speakTextWithBrowserTts(curText);
                        return;
                      }
                      lastLen = curText.length;
                    }
                    if (checks >= 60) clearInterval(waitTimer);
                  }, 500);
                }
              }
            }
          } catch {
            appendLiveBubble("assistant", "Erreur d'envoi vocal — réessayez ou écrivez votre message.");
          } finally {
            recBtn.disabled = false;
            recBtn.textContent = "Parler";
          }
        };
        rec.start();
      } catch {
        appendLiveBubble("assistant", "Autorisez le microphone pour utiliser le mode sécurisé.");
      }
    });
  }

  function clearLiveCallResume() {
    pendingManualResume = false;
    try { sessionStorage.removeItem(LIVE_RESUME_KEY); } catch {}
  }

  function persistLiveCallForNavigation(navUrl = "") {
    if (!isActive || userStopped) return false;
    try {
      const elapsedSec = sessionStartMs > 0 ? Math.max(0, Math.floor((Date.now() - sessionStartMs) / 1000)) : 0;
      const payload = {
        active: true,
        threadId: activeThreadId || null,
        muted: Boolean(isMuted),
        voice: voiceSelect && voiceSelect.value ? voiceSelect.value : null,
        resumeHandle: resumeHandle || null,
        resumableSession: Boolean(resumableSession && resumeHandle),
        elapsedSec,
        maxSeconds: maxSessionSeconds || 600,
        navUrl: String(navUrl || ""),
        savedAt: Date.now(),
        ttlMs: LIVE_RESUME_TTL_MS,
      };
      sessionStorage.setItem(LIVE_RESUME_KEY, JSON.stringify(payload));
      if (activeThreadId) {
        sessionStorage.setItem("bergag_agent_last_thread_id", String(activeThreadId));
      }
      sessionStorage.setItem("bergag_agent_open", "1");
      sessionStorage.setItem("bergag_agent_keep_thread_once", "1");
      return true;
    } catch {
      return false;
    }
  }

  function consumeLiveCallResumeState() {
    try {
      const raw = sessionStorage.getItem(LIVE_RESUME_KEY);
      if (!raw) return null;
      sessionStorage.removeItem(LIVE_RESUME_KEY);
      const data = JSON.parse(raw);
      if (!data || !data.active || !data.savedAt) return null;
      const ttl = Number(data.ttlMs) || LIVE_RESUME_TTL_MS;
      if (Date.now() - Number(data.savedAt) > ttl) return null;
      return data;
    } catch {
      return null;
    }
  }

  async function stopSession() {
    userStopped = true;
    clearLiveCallResume();
    reconnectAttempts = 0;
    isMuted = false;
    releaseWakeLock();
    setMediaSessionActive(false);
    updateMuteUi();
    setUiActive(false);
    await cleanupMediaAndWs({ resetSession: true, closePlayback: true });
  }

  let lastSentProfileSlug = "";

  function getActiveProfileSlug() {
    const profSel = document.getElementById("bergag-agent-profile-select");
    const selVal = profSel && profSel.value ? String(profSel.value).trim() : "";
    if (selVal && selVal !== "all") return selVal;
    const apiVal = (window.BergagAPI && typeof window.BergagAPI.getActiveProfile === "function")
      ? String(window.BergagAPI.getActiveProfile("") || "").trim()
      : "";
    if (apiVal && apiVal !== "all") return apiVal;
    return "";
  }

  function sendProfileChangeToWs(nextSlug) {
    const slug = String(nextSlug || "").trim();
    if (!slug || slug === "all" || slug === lastSentProfileSlug) return;
    lastSentProfileSlug = slug;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    try {
      ws.send(JSON.stringify({ type: "profile_change", profile_slug: slug }));
    } catch (_) {}
  }

  function buildWsUrl() {
    const portalId = root.dataset.portalId || "";
    const lotSel = document.getElementById("bergag-agent-lot-select");
    const params = new URLSearchParams();
    let pinnedPid = null;
    try { pinnedPid = sessionStorage.getItem("bergag_agent_pinned_portal_id"); } catch (_) {}
    const effPortalId = portalId || pinnedPid;
    if (effPortalId) params.set("portal_id", effPortalId);
    if (lotSel && lotSel.value) params.set("lot_num", lotSel.value);
    const activeProf = getActiveProfileSlug();
    if (activeProf) {
      params.set("profile", activeProf);
      lastSentProfileSlug = activeProf;
    }
    if (activeThreadId) params.set("thread_id", activeThreadId);
    if (voiceSelect && voiceSelect.value) params.set("voice", voiceSelect.value);
    params.set("bin", "1");
    if (resumeHandle && resumableSession) {
      params.set("resume_handle", resumeHandle);
    }
    const liveCtx = (typeof window !== "undefined" && typeof window.BergagGetLivePageCtx === "function")
      ? window.BergagGetLivePageCtx()
      : `${location.pathname}${location.search || ""}`;
    if (liveCtx) {
      let decoded = liveCtx;
      try { decoded = decodeURIComponent(liveCtx); } catch (_) {}
      params.set("page_ctx", decoded.slice(0, 500));
    }
    if (pendingVoiceSwitch) {
      params.set("voice_switched", "1");
      if (lastUserLang) params.set("lang", lastUserLang);
      pendingVoiceSwitch = false;
      pendingGreet = false;
    } else if (pendingGreet && !(resumeHandle && resumableSession)) {
      params.set("greet", "1");
      if (lastUserLang) params.set("lang", lastUserLang);
      pendingGreet = false;
    }
    const tok = window.BergagAPI && typeof window.BergagAPI.getToken === "function"
      ? window.BergagAPI.getToken()
      : "";
    if (tok) params.set("token", tok);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}/ws/agent/live?${params.toString()}`;
  }

  async function connectWs() {
    if (ws) {
      const prev = ws;
      ws = null;
      try {
        prev.onopen = null; prev.onmessage = null; prev.onerror = null; prev.onclose = null;
        prev.close();
      } catch {}
    }
    const myGen = ++wsGen;
    const url = buildWsUrl();
    const sock = new WebSocket(url);
    sock.binaryType = "arraybuffer";
    ws = sock;

    sock.onopen = () => {
      if (myGen !== wsGen) return;
      if (liveTracer) liveTracer.mark("ws_open");
    };

    sock.onmessage = async (ev) => {
      if (myGen !== wsGen) return;
      // P1 fast path: raw 24kHz PCM16LE binary frame (zero JSON parse, zero atob!)
      if (ev.data instanceof ArrayBuffer) {
        if (liveTracer) liveTracer.mark("first_audio_in");
        clearThinkingFallback();
        resetUserUtteranceTracking();
        diagOutAudio += 1;
        enqueueAudio24kBytes(ev.data);
        return;
      }
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "session_handle") {
        if (msg.handle) {
          resumeHandle = String(msg.handle);
          resumableSession = Boolean(msg.resumable !== false);
        } else {
          resumeHandle = null;
          resumableSession = false;
        }
        return;
      }
      if (msg.type === "vad") {
        if (msg.state === "start" && !isPlaybackActive()) {
          clearThinkingFallback();
          setVoicePhase("user_speaking");
        } else if (msg.state === "end" && !isPlaybackActive() && !inServerTool) {
          setVoicePhase("thinking", "Traitement…");
          scheduleThinkingFallback();
        }
        return;
      }
      if (msg.type === "session_ready") {
        reconnectAttempts = 0;
        liveWsReady = true;
        binaryAudioOut = Boolean(msg.binary_audio);
        if (liveTracer) {
          liveTracer.mark("session_ready");
          if (msg.timings_ms) liveTracer.setServerTimings(msg.timings_ms);
          window.__BERGAG_VOICE_WATERFALL__ = liveTracer.snapshot();
        }
        if (msg.thread_id) activeThreadId = msg.thread_id;
        if (msg.max_seconds) maxSessionSeconds = Number(msg.max_seconds) || 600;
        liveGreetingPending = Boolean(msg.greeting_expected) && !msg.resumed;
        if (liveGreetingPending) scheduleGreetingFallback();
        else clearGreetingFallback();
        startTimer();
        if (liveMicStreamReady && !liveMicPipelineReady) {
          try {
            await setupMicPipeline();
            if (liveMicPipelineReady && liveTracer) liveTracer.mark("mic_pipeline_ready");
            startMeterLoop();
          } catch (micErr) {
            console.warn("[BergagLiveVoice] setupMicPipeline on session_ready failed:", micErr);
          }
        }
        scheduleZeroChunkWatchdog();
        flushPreRollIfReady();
        syncLiveReadinessUi();
      } else if (msg.type === "phase" && msg.phase) {
        if (msg.phase === "greeting") {
          liveGreetingPending = true;
          scheduleGreetingFallback();
        }
        setVoicePhase(msg.phase);
      } else if (msg.type === "audio" && msg.data) {
        if (liveTracer) liveTracer.mark("first_audio_in");
        clearThinkingFallback();
        resetUserUtteranceTracking();
        diagOutAudio += 1;
        enqueueAudio24k(msg.data);
      } else if (msg.type === "interrupted") {
        clearThinkingFallback();
        resetUserUtteranceTracking();
        flushPlayback();
        liveAsstBubble = null;
        setVoicePhase("listening");
      } else if (msg.type === "transcript" && msg.text) {
        if (msg.role === "user") {
          diagInTr += 1;
          const cleaned = String(msg.text).replace(/<\s*(?:noise|music|laughter|silence|applause|cough|sigh|inaudible|unk|crosstalk)\s*>|\[\s*(?:noise|music|laughter|silence|applause|inaudible|bruit)\s*\]/gi, "").replace(/\s{2,}/g, " ");
          const strippedCheck = cleaned.replace(/[.,!?;:،؛؟…\s]+/g, "");
          if (!strippedCheck) {
            if (msg.final) {
              liveUserBubble = null;
              userBubbleLocked = false;
            }
          } else {
            if (/[\u0600-\u06FF]/.test(cleaned)) lastUserLang = "darija";
            else if (!lastUserLang) lastUserLang = "fr";
            if (!userBubbleLocked) {
              if (!liveUserBubble) {
                liveUserBubble = appendLiveBubble("user", cleaned.replace(/^\s+/, ""));
                lastUserBubble = liveUserBubble;
              } else {
                liveUserBubble.textContent = appendTranscriptChunk(liveUserBubble.textContent, cleaned);
              }
            }
            if (msg.final) {
              liveUserBubble = null;
              userBubbleLocked = false;
            }
          }
        } else {
          if (!liveAsstBubble) liveAsstBubble = appendLiveBubble("assistant", msg.text.replace(/^\s+/, ""));
          else liveAsstBubble.textContent = appendTranscriptChunk(liveAsstBubble.textContent, msg.text);
          if (msg.final) liveAsstBubble = null;
        }
        if (msgContainer) msgContainer.scrollTop = msgContainer.scrollHeight;
      } else if (msg.type === "user_transcript_corrected" && msg.corrected) {
        const target = liveUserBubble || lastUserBubble;
        if (target) {
          applyTranscriptCorrection(target, msg.original || target.textContent, msg.corrected, msg.reason || "");
          userBubbleLocked = true;
        }
      } else if (msg.type === "set_voice" && msg.voice) {
        if (voiceSelect && voiceSelect.querySelector(`option[value="${msg.voice}"]`)) {
          voiceSelect.value = msg.voice;
        }
        try { localStorage.setItem(VOICE_STORAGE_KEY, msg.voice); } catch {}
        setVoiceStatus(`Changement de voix → ${msg.voice}…`);
        await stopSession();
        pendingVoiceSwitch = true;
        await startSession();
      } else if (msg.type === "copy_conversation") {
        const copied = await copyConversation();
        setVoiceStatus(copied ? "Conversation copiée ✓" : "Rien à copier");
      } else if (msg.type === "navigate" && msg.url && String(msg.url).startsWith("/")) {
        const navUrl = String(msg.url);
        let cancelled = false;
        const navCard = document.createElement("div");
        navCard.className = "rounded-xl p-2.5 border text-[11.5px] flex items-center justify-between gap-2";
        navCard.style.background = "var(--chat-elevated)";
        navCard.style.borderColor = "rgba(16,185,129,0.5)";
        navCard.innerHTML = `<span class="truncate font-medium">Ouverture : ${esc(msg.label || navUrl)}</span>
          <span class="flex items-center gap-1.5 shrink-0">
            <button type="button" data-nav-cancel class="px-2 py-0.5 rounded border text-[10.5px]" style="border-color: var(--chat-border); color: var(--chat-muted);">Annuler</button>
            <a href="${esc(navUrl)}" class="px-2 py-0.5 rounded text-[10.5px] font-semibold" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Ouvrir</a>
          </span>`;
        const persistHandover = () => {
          try {
            persistLiveCallForNavigation(navUrl);
            if (activeThreadId) {
              sessionStorage.setItem("bergag_agent_last_thread_id", String(activeThreadId));
            }
            sessionStorage.setItem("bergag_agent_open", "1");
            sessionStorage.setItem("bergag_agent_keep_thread_once", "1");
            if (msg.guide && msg.guide.target) {
              sessionStorage.setItem("bergag_pending_ui_guide", JSON.stringify({
                ...msg.guide,
                urlPath: new URL(navUrl, location.origin).pathname,
                expiresAt: Date.now() + 60000,
              }));
            }
          } catch {}
        };
        navCard.querySelector("[data-nav-cancel]")?.addEventListener("click", () => {
          cancelled = true;
          navCard.remove();
        });
        navCard.querySelector("a[href]")?.addEventListener("click", persistHandover);
        msgContainer?.appendChild(navCard);
        if (msgContainer) msgContainer.scrollTop = msgContainer.scrollHeight;
        if (msg.auto !== false) {
          setTimeout(() => {
            if (cancelled) return;
            persistHandover();
            location.href = navUrl;
          }, 1100);
        }
      } else if (msg.type === "tool_start") {
        inServerTool = true;
        resetUserUtteranceTracking();
        clearThinkingFallback();
        setVoicePhase(
          "thinking",
          msg.name === "find_similar_offers_and_awards"
            ? "Recherche d'offres similaires…"
            : "Vérification des données…"
        );
      } else if (msg.type === "tool_result") {
        inServerTool = false;
        if (msg.card) renderVisualCard(msg.card);
        setVoicePhase(isPlaybackActive() ? "agent_speaking" : "thinking", msg.summary ? `Trouvé : ${msg.summary}` : undefined);
        if (!isPlaybackActive()) scheduleThinkingFallback();
      } else if (msg.type === "action_proposed" && msg.proposal) {
        if (msg.proposal.id) pendingSpokenActionId = String(msg.proposal.id);
        if (window.BergagAgent && typeof window.BergagAgent.appendActionProposalCard === "function") {
          window.BergagAgent.appendActionProposalCard(msg.proposal);
        }
      } else if (msg.type === "action_applied" && msg.action) {
        pendingSpokenActionId = null;
        if (msg.action.kind === "update_pricing" && msg.action.payload && typeof window.BergagAgentApplyUiAction === "function") {
          await window.BergagAgentApplyUiAction({
            type: "update_pricing",
            ...msg.action.payload,
            expand_annex_a: true,
            save: false,
          });
        }
        setVoiceStatus("✓ Action appliquée");
      } else if (msg.type === "action_rejected") {
        pendingSpokenActionId = null;
        setVoiceStatus("Proposition annulée");
      } else if (msg.type === "action_undone") {
        pendingSpokenActionId = null;
        setVoiceStatus("↺ Action annulée");
      } else if (msg.type === "ui_action" && msg.action) {
        if (typeof window.BergagAgentApplyUiAction === "function") {
          await window.BergagAgentApplyUiAction(msg.action);
        }
      } else if (msg.type === "turn_complete") {
        inServerTool = false;
        resetUserUtteranceTracking();
        clearThinkingFallback();
        liveUserBubble = null;
        userBubbleLocked = false;
        liveAsstBubble = null;
        if (playWorkletNode && playWorkletReady) {
          try { playWorkletNode.port.postMessage({ cmd: "drain" }); } catch {}
        }
        if (!isPlaybackActive()) {
          if (liveGreetingPending) {
            liveGreetingPending = false;
            clearGreetingFallback();
            syncLiveReadinessUi();
          } else {
            setVoicePhase(isMuted ? "muted" : "listening");
          }
        }
      } else if (msg.type === "go_away") {
        setVoiceStatus(msg.message || "Reconnexion vocale…");
        setAvatarState("is-thinking");
      } else if (msg.type === "error") {
        if (msg.recoverable && reconnectAttempts < MAX_RECONNECTS) {
          setVoiceStatus(msg.message || "Reconnexion vocale…");
          setAvatarState("is-thinking");
          return;
        }
        userStopped = true;
        const baseMsg = msg.message || "Session vocale interrompue.";
        const fullMsg = msg.detail ? `${baseMsg}\n(${msg.detail})` : baseMsg;
        appendLiveBubble("assistant", fullMsg);
        await stopSession();
        startPttFallback("Live interrompu — basculé en mode vocal sécurisé");
      }
    };

    sock.onerror = () => {
      // Handled in onclose with bounded auto-reconnect.
    };

    sock.onclose = async () => {
      if (myGen !== wsGen || !isActive || userStopped) return;
      // If mobile screen is locked / tab hidden, keep session alive and auto-resume on unlock.
      if (document.hidden) {
        liveWsReady = false;
        setVoiceStatus("En veille — reprise au déverrouillage");
        return;
      }
      if (reconnectAttempts < MAX_RECONNECTS) {
        reconnectAttempts += 1;
        setVoiceStatus(`Reconnexion (${reconnectAttempts}/${MAX_RECONNECTS})…`);
        setAvatarState("is-thinking");
        // Keep playCtx alive smoothly if just swapping sockets; always preserve resumeHandle!
        await cleanupMediaAndWs({ resetSession: false, closePlayback: false });
        try {
          micStream = await navigator.mediaDevices.getUserMedia({
            audio: {
              echoCancellation: true,
              noiseSuppression: false,
              autoGainControl: false,
              channelCount: 1,
            },
          });
          if (!isActive || userStopped) return;
          hasGrantedMic = true;
          liveMicStreamReady = true;
          await setupMicPipeline();
          startMeterLoop();
          const retryGen = wsGen;
          reconnectTimer = setTimeout(() => {
            reconnectTimer = null;
            if (isActive && !userStopped && retryGen === wsGen) connectWs();
          }, 500 * reconnectAttempts);
          return;
        } catch (recErr) {
          console.warn("[BergagLiveVoice] reconnect mic restore failed:", recErr);
        }
      }
      appendLiveBubble("assistant", "Connexion vocale interrompue — mode vocal sécurisé activé (Appuyer pour parler).");
      await stopSession();
      startPttFallback("Live instable — basculé en mode vocal sécurisé");
    };
  }

  async function startSession(opts = null) {
    const resumeOpts = (opts && typeof opts === "object" && opts.isNavResume) ? opts : null;
    if (isActive && !resumeOpts) {
      await stopSession();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      appendLiveBubble("assistant", "Micro non disponible sur ce navigateur — vous pouvez continuer par écrit.");
      return;
    }

    if (resumeOpts) {
      if (resumeOpts.threadId) activeThreadId = String(resumeOpts.threadId);
      if (resumeOpts.voice && voiceSelect && voiceSelect.querySelector(`option[value="${resumeOpts.voice}"]`)) {
        voiceSelect.value = resumeOpts.voice;
      }
      if (resumeOpts.resumeHandle && resumeOpts.resumableSession) {
        resumeHandle = String(resumeOpts.resumeHandle);
        resumableSession = true;
      }
      if (Number.isFinite(resumeOpts.maxSeconds) && resumeOpts.maxSeconds > 0) {
        maxSessionSeconds = Number(resumeOpts.maxSeconds);
      }
      resumedElapsedSec = Number.isFinite(resumeOpts.elapsedSec) ? Math.max(0, Number(resumeOpts.elapsedSec)) : 0;
    } else {
      resumedElapsedSec = 0;
    }

    // Unlock BOTH playback and capture AudioContexts synchronously inside the user click gesture!
    // Creating capture AudioContext later inside ws.onmessage causes iOS/Android to leave it suspended.
    ensurePlaybackContext();
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!audioCtx || audioCtx.state === "closed") audioCtx = new AC();
      if (audioCtx.state === "suspended") audioCtx.resume().catch(() => {});
    } catch {}
    diagChunksSent = 0;
    diagSilentChunks = 0;
    diagInTr = 0;
    diagOutAudio = 0;
    diagLastRms = 0;
    diagMaxRmsSinceReady = 0;
    diagReadyAtMs = 0;
    silentMicWarned = false;
    liveWsReady = false;
    liveMicStreamReady = false;
    liveMicPipelineReady = false;
    liveGreetingPending = !pendingVoiceSwitch && !resumeOpts;
    liveReadyAnnounced = false;
    liveErrorState = null;
    if (preRollBuffer) preRollBuffer.clear();
    liveTracer = VR ? VR.createWaterfallTracer("live") : null;
    inServerTool = false;
    pendingSpokenActionId = null;
    clearThinkingFallback();

    userStopped = false;
    reconnectAttempts = 0;
    isMuted = Boolean(resumeOpts && resumeOpts.muted);
    pendingGreet = !pendingVoiceSwitch && !resumeOpts;
    noiseFloorRms = 0.006;
    updateMuteUi();
    setUiActive(true);
    if (resumeOpts) setVoiceStatus("Reprise de la conversation…");
    requestWakeLock();
    setMediaSessionActive(true);
    syncLiveReadinessUi();
    clearReadinessTimers();
    liveReadinessTimer = setInterval(() => {
      if (!isActive || liveReadyAnnounced) return;
      syncLiveReadinessUi();
    }, 150);

    const baseAudioConstraints = {
      echoCancellation: true,
      noiseSuppression: false,
      autoGainControl: false,
      channelCount: 1,
    };

    // Start WebSocket handshake and mic permission/capture IN PARALLEL instead of serially.
    const wsPromise = connectWs();
    try {
      // Avoid voiceIsolation: true — on Windows/Android Chrome it frequently crushes soft
      // Darija/French speech down below Gemini VAD thresholds when stacked with noiseSuppression.
      micStream = await navigator.mediaDevices.getUserMedia({ audio: baseAudioConstraints });
      if (!isActive || userStopped) {
        await stopSession();
        return;
      }
      liveMicStreamReady = true;
      hasGrantedMic = true;
      if (liveTracer) liveTracer.mark("mic_stream_ready");
      await setupMicPipeline();
      liveMicPipelineReady = Boolean(micNode);
      if (liveMicPipelineReady && liveTracer) liveTracer.mark("mic_pipeline_ready");
      startMeterLoop();
      flushPreRollIfReady();
      syncLiveReadinessUi();
    } catch (err) {
      if (resumeOpts) {
        // Mobile browsers (especially iOS Safari) may block auto-resume without a tap gesture.
        pendingManualResume = true;
        await cleanupMediaAndWs({ resetSession: false, closePlayback: false });
        setUiActive(false);
        if (VR && typeof VR.updateStageUi === "function") {
          VR.updateStageUi({
            visible: true,
            owner: "live",
            phase: "audio_suspended",
            label: "Touchez pour reprendre l'appel",
            detail: "Votre conversation continue sur cette page.",
          });
        }
        return;
      }
      const info = VR ? VR.classifyMicError(err) : { code: "not_allowed", message: "Autorisez l'accès au microphone pour utiliser le mode vocal." };
      liveErrorState = { code: info.code, label: "Micro indisponible", message: info.message };
      syncLiveReadinessUi();
      appendLiveBubble("assistant", info.message);
      await stopSession();
      setTimeout(() => {
        if (VR && !isActive && liveErrorState) {
          VR.updateStageUi({ visible: false });
          liveErrorState = null;
        }
      }, 3600);
      return;
    }

    await wsPromise;
  }

  // Allow tapping the stage banner when AudioContext is suspended (mobile autoplay policy) or manual nav resume.
  document.getElementById("bergag-agent-voice-stage")?.addEventListener("click", () => {
    const el = document.getElementById("bergag-agent-voice-stage");
    if (!el || el.dataset.phase !== "audio_suspended") return;
    if (pendingManualResume) {
      pendingManualResume = false;
      startSession({ isNavResume: true });
      return;
    }
    if (audioCtx && audioCtx.state === "suspended") {
      audioCtx.resume().then(() => syncLiveReadinessUi()).catch(() => {});
    }
    if (playCtx && playCtx.state === "suspended") {
      playCtx.resume().catch(() => {});
    }
  });

  // Preserve active live voice conversation when user clicks any same-origin navigation link.
  document.addEventListener("click", (e) => {
    if (!isActive || userStopped) return;
    const t = e.target;
    if (!t || typeof t.closest !== "function") return;
    const link = t.closest("a[href]");
    if (!link) return;
    if (link.target && link.target !== "_self") return;
    if (link.hasAttribute("download")) return;
    const rawHref = link.getAttribute("href") || "";
    if (!rawHref || rawHref.startsWith("#") || rawHref.startsWith("javascript:") || rawHref.startsWith("mailto:") || rawHref.startsWith("tel:")) return;
    try {
      const targetUrl = new URL(rawHref, location.origin);
      if (targetUrl.origin !== location.origin) return;
      if (targetUrl.pathname === location.pathname && targetUrl.search === location.search) return;
      persistLiveCallForNavigation(targetUrl.pathname + targetUrl.search + targetUrl.hash);
    } catch {}
  }, true);

  voiceBtn.addEventListener("click", () => startSession());
  voiceBtn.addEventListener("pointerenter", prewarmVoiceSafely, { passive: true });
  voiceBtn.addEventListener("focus", prewarmVoiceSafely, { passive: true });
  document.getElementById("bergag-agent-dictate-btn")?.addEventListener("pointerenter", prewarmVoiceSafely, { passive: true });
  document.querySelectorAll("[data-agent-open]").forEach((el) => {
    el.addEventListener("click", () => { setTimeout(prewarmVoiceSafely, 120); }, { passive: true });
  });
  voiceMute?.addEventListener("click", toggleMute);
  voiceStop?.addEventListener("click", stopSession);
  voiceOutputBtn?.addEventListener("click", cycleAudioOutput);
  copyAllBtn?.addEventListener("click", () => { copyConversation(); });
  voiceSelect?.addEventListener("change", async () => {
    try { localStorage.setItem(VOICE_STORAGE_KEY, voiceSelect.value); } catch {}
    syncPersonaVisuals();
    if (isActive) {
      await stopSession();
      pendingVoiceSwitch = true;
      await startSession();
    }
  });
  syncPersonaVisuals();
  document.addEventListener("visibilitychange", () => {
    if (!isActive || userStopped) return;
    if (!document.hidden) {
      resumeAfterVisibilityChange();
    }
  });
  window.addEventListener("pageshow", () => {
    if (isActive && !userStopped && !document.hidden) {
      resumeAfterVisibilityChange();
    }
  });
  window.addEventListener("online", () => {
    if (isActive && !userStopped && !document.hidden) {
      resumeAfterVisibilityChange();
    }
  });
  window.addEventListener("pagehide", (e) => {
    if (!e.persisted && isActive && !userStopped) {
      // Check whether this unload is an active handover navigation (already persisted).
      let hasHandover = false;
      try { hasHandover = Boolean(sessionStorage.getItem(LIVE_RESUME_KEY)); } catch {}
      if (!hasHandover) {
        persistLiveCallForNavigation(location.pathname + location.search);
      }
      // Close local WS/media cleanly without clearing the handover flag.
      userStopped = true;
      releaseWakeLock();
      setMediaSessionActive(false);
      cleanupMediaAndWs({ resetSession: false, closePlayback: true });
    }
  });
  // Decoupled: [data-agent-close] only minimizes during an active call (handled in agent_chat.js).
  // ONLY #bergag-agent-voice-stop terminates the Live Voice session.
  window.addEventListener("bergag:radar-context", (e) => {
    const fallbackCtx = (typeof window !== "undefined" && typeof window.BergagGetLivePageCtx === "function")
      ? window.BergagGetLivePageCtx()
      : `${location.pathname}${location.search || ""}`;
    const raw = (e && e.detail && e.detail.page_ctx) || fallbackCtx;
    if (!raw || !ws || ws.readyState !== WebSocket.OPEN) return;
    let decoded = raw;
    try { decoded = decodeURIComponent(raw); } catch (_) {}
    try {
      ws.send(JSON.stringify({ type: "page_context", page_ctx: decoded.slice(0, 500) }));
    } catch (_) {}
  });
  window.addEventListener("bergag:profile-changed", (e) => {
    const nextSlug = String((e && e.detail && e.detail.profile_slug) || "").trim();
    if (!nextSlug || nextSlug === "all") return;
    sendProfileChangeToWs(nextSlug);
  });
  window.BergagAgentCopyConversation = copyConversation;
  window.BergagLiveVoice = {
    start: startSession,
    stop: stopSession,
    startPttFallback,
    stopPttFallback,
    toggleMute,
    minimizeToDock,
    restoreFromDock,
    setProfile: sendProfileChangeToWs,
    persistForNavigation: persistLiveCallForNavigation,
    isCallActive: () => isActive,
    isCallMuted: () => isMuted,
    getCallState: () => ({
      active: isActive,
      muted: isMuted,
      threadId: activeThreadId,
      wsOpen: Boolean(ws && ws.readyState === WebSocket.OPEN),
      transport: binaryAudioOut ? "binary_ws" : "json_ws",
      resumable: Boolean(resumeHandle && resumableSession),
      playWorkletReady,
      audioState: audioCtx ? audioCtx.state : null,
      readyAnnounced: liveReadyAnnounced,
      micPermissionState,
      prewarmedWorklet: Boolean(prewarmedWorkletUrl),
      chunksSent: diagChunksSent,
      waterfall: liveTracer ? liveTracer.snapshot() : null,
    }),
    prewarm: prewarmVoiceSafely,
    getWaterfall: () => (liveTracer ? liveTracer.snapshot() : null),
    renderVisualCard,
    getThreadId: () => activeThreadId,
    setThreadId: (id) => { activeThreadId = id || null; },
  };

  // Auto-resume live voice seamlessly after cross-page navigation.
  function tryAutoResumeAfterNavigation() {
    const resumeState = consumeLiveCallResumeState();
    if (!resumeState) return;
    setTimeout(async () => {
      if (isActive || userStopped) return;
      try {
        await startSession({ ...resumeState, isNavResume: true });
        if (isActive && ((audioCtx && audioCtx.state === "suspended") || (playCtx && playCtx.state === "suspended"))) {
          if (VR && typeof VR.updateStageUi === "function") {
            VR.updateStageUi({
              visible: true,
              owner: "live",
              phase: "audio_suspended",
              label: "Touchez pour reprendre l'audio",
              detail: "La conversation continue sur cette page.",
            });
          }
        }
      } catch (err) {
        console.warn("[BergagLiveVoice] auto-resume after navigation blocked:", err);
        pendingManualResume = true;
        if (VR && typeof VR.updateStageUi === "function") {
          VR.updateStageUi({
            visible: true,
            owner: "live",
            phase: "audio_suspended",
            label: "Touchez pour reprendre l'appel",
            detail: "Votre conversation en direct est prête.",
          });
        }
      }
    }, 180);
  }
  tryAutoResumeAfterNavigation();
})();
