/* Bergag Moustashar AI — Gemini Live Audio Beta Client (Slice 3)
 *
 * Security & UX notes:
 * - Button stays hidden unless `/api/agent/health` returns `live_voice_enabled: true`.
 * - Audio runs strictly through our authenticated FastAPI `/ws/agent/live` proxy.
 * - Read-only voice mode: verified tables/cards render inside #bergag-agent-messages
 *   while Moustashar speaks concise 1-3 sentence takeaways.
 * - Stops cleanly on drawer close or tab backgrounding (`visibilitychange`).
 */
(() => {
  const voiceBtn = document.getElementById("bergag-agent-voice-btn");
  const voiceBar = document.getElementById("bergag-agent-voice-bar");
  const voiceStatus = document.getElementById("bergag-agent-voice-status");
  const voiceStop = document.getElementById("bergag-agent-voice-stop");
  const msgContainer = document.getElementById("bergag-agent-messages");
  const root = document.getElementById("bergag-agent-root");
  if (!voiceBtn || !root) return;

  let ws = null;
  let micStream = null;
  let audioCtx = null;
  let micNode = null;
  let playCtx = null;
  let nextPlayTime = 0;
  let activeSources = [];
  let isActive = false;
  let liveUserBubble = null;
  let liveAsstBubble = null;

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function setVoiceStatus(text) {
    if (voiceStatus) voiceStatus.textContent = text;
  }

  function setUiActive(active) {
    isActive = active;
    voiceBtn.classList.toggle("is-live", active);
    voiceBtn.setAttribute("aria-pressed", active ? "true" : "false");
    voiceBtn.title = active ? "Arrêter la conversation vocale" : "Parler à Moustashar (Live Audio)";
    voiceBar?.classList.toggle("hidden", !active);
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
        for (const o of card.active_offers.slice(0, 3)) {
          const href = o.url && String(o.url).startsWith("/") ? esc(o.url) : "#";
          html += `<a href="${href}" class="flex items-center justify-between gap-2 text-[11px] underline">
            <span class="truncate">${esc(o.title || o.reference || "")}</span>
            <span class="font-mono shrink-0">${esc(o.similarity_pct)}%</span>
          </a>`;
        }
        html += `</div>`;
      }
      el.innerHTML = html;
    } else if (card.kind === "offer_summary") {
      el.innerHTML = `<div class="font-semibold">${esc(card.title || "Offre")}</div>
        <div class="text-[11px]" style="color: var(--chat-muted);">
          ${esc(card.buyer_name || "")}${card.deadline_at_casa ? " · Clôture " + esc(card.deadline_at_casa) : ""}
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
    } else {
      return;
    }
    msgContainer.appendChild(el);
    msgContainer.scrollTop = msgContainer.scrollHeight;
  }

  function floatTo16BitPCMBase64(float32Arr, inSampleRate, outSampleRate = 16000) {
    let data = float32Arr;
    if (inSampleRate !== outSampleRate) {
      const ratio = inSampleRate / outSampleRate;
      const newLen = Math.round(float32Arr.length / ratio);
      const resampled = new Float32Array(newLen);
      for (let i = 0; i < newLen; i++) {
        resampled[i] = float32Arr[Math.min(float32Arr.length - 1, Math.floor(i * ratio))];
      }
      data = resampled;
    }
    const buffer = new ArrayBuffer(data.length * 2);
    const view = new DataView(buffer);
    for (let i = 0; i < data.length; i++) {
      const s = Math.max(-1, Math.min(1, data[i]));
      view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    const bytes = new Uint8Array(buffer);
    let bin = "";
    for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin);
  }

  function flushPlayback() {
    for (const src of activeSources) {
      try { src.stop(); } catch {}
    }
    activeSources = [];
    if (playCtx) nextPlayTime = playCtx.currentTime;
  }

  function enqueueAudio24k(base64Pcm) {
    if (!playCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      playCtx = new AC({ sampleRate: 24000 });
      nextPlayTime = playCtx.currentTime;
    }
    if (playCtx.state === "suspended") {
      playCtx.resume().catch(() => {});
    }
    const bin = atob(base64Pcm);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const int16 = new Int16Array(bytes.buffer);
    const floats = new Float32Array(int16.length);
    for (let i = 0; i < int16.length; i++) floats[i] = int16[i] / 0x8000;

    const buf = playCtx.createBuffer(1, floats.length, 24000);
    buf.getChannelData(0).set(floats);
    const src = playCtx.createBufferSource();
    src.buffer = buf;
    src.connect(playCtx.destination);
    const startAt = Math.max(nextPlayTime, playCtx.currentTime + 0.02);
    src.start(startAt);
    nextPlayTime = startAt + buf.duration;
    activeSources.push(src);
    src.onended = () => {
      activeSources = activeSources.filter((x) => x !== src);
    };
  }

  async function stopSession() {
    setUiActive(false);
    flushPlayback();
    if (micNode) {
      try { micNode.disconnect(); } catch {}
      micNode = null;
    }
    if (audioCtx) {
      try { await audioCtx.close(); } catch {}
      audioCtx = null;
    }
    if (micStream) {
      for (const t of micStream.getTracks()) {
        try { t.stop(); } catch {}
      }
      micStream = null;
    }
    if (ws) {
      try {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "close" }));
        ws.close();
      } catch {}
      ws = null;
    }
    liveUserBubble = null;
    liveAsstBubble = null;
  }

  async function startSession() {
    if (isActive) {
      await stopSession();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      appendLiveBubble("assistant", "Micro non disponible sur ce navigateur — vous pouvez continuer par écrit.");
      return;
    }

    const portalId = root.dataset.portalId || "";
    const lotSel = document.getElementById("bergag-agent-lot-select");
    const profSel = document.getElementById("bergag-agent-profile-select");
    const params = new URLSearchParams();
    if (portalId) params.set("portal_id", portalId);
    if (lotSel && lotSel.value) params.set("lot_num", lotSel.value);
    if (profSel && profSel.value) params.set("profile", profSel.value);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${location.host}/ws/agent/live?${params.toString()}`;

    setUiActive(true);
    setVoiceStatus("Connexion vocale…");

    try {
      micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
      setUiActive(false);
      appendLiveBubble("assistant", "Autorisez l'accès au microphone pour utiliser le mode vocal.");
      return;
    }

    ws = new WebSocket(url);
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "session_ready") {
        setVoiceStatus("Écoute… parlez librement");
        const AC = window.AudioContext || window.webkitAudioContext;
        audioCtx = new AC();
        const source = audioCtx.createMediaStreamSource(micStream);
        const proc = audioCtx.createScriptProcessor(4096, 1, 1);
        proc.onaudioprocess = (ae) => {
          if (!ws || ws.readyState !== WebSocket.OPEN) return;
          const b64 = floatTo16BitPCMBase64(ae.inputBuffer.getChannelData(0), audioCtx.sampleRate, 16000);
          ws.send(JSON.stringify({ type: "audio", data: b64 }));
        };
        source.connect(proc);
        proc.connect(audioCtx.destination);
        micNode = proc;
      } else if (msg.type === "audio" && msg.data) {
        setVoiceStatus("Moustashar parle…");
        enqueueAudio24k(msg.data);
      } else if (msg.type === "interrupted") {
        flushPlayback();
        liveAsstBubble = null;
        setVoiceStatus("Écoute…");
      } else if (msg.type === "transcript" && msg.text) {
        if (msg.role === "user") {
          if (!liveUserBubble) liveUserBubble = appendLiveBubble("user", msg.text);
          else liveUserBubble.textContent += msg.text;
          if (msg.final) liveUserBubble = null;
        } else {
          if (!liveAsstBubble) liveAsstBubble = appendLiveBubble("assistant", msg.text);
          else liveAsstBubble.textContent += msg.text;
          if (msg.final) liveAsstBubble = null;
        }
        if (msgContainer) msgContainer.scrollTop = msgContainer.scrollHeight;
      } else if (msg.type === "tool_start") {
        setVoiceStatus(
          msg.name === "find_similar_offers_and_awards"
            ? "Recherche d'offres similaires & prix attribués…"
            : "Vérification des données…"
        );
      } else if (msg.type === "tool_result") {
        if (msg.card) renderVisualCard(msg.card);
        setVoiceStatus(msg.summary ? `Trouvé : ${msg.summary}` : "Écoute…");
      } else if (msg.type === "turn_complete") {
        liveUserBubble = null;
        liveAsstBubble = null;
        setVoiceStatus("Écoute…");
      } else if (msg.type === "error") {
        appendLiveBubble("assistant", msg.message || "Session vocale interrompue.");
        stopSession();
      }
    };
    ws.onerror = () => {
      appendLiveBubble("assistant", "Connexion vocale interrompue — continuez par écrit.");
      stopSession();
    };
    ws.onclose = () => {
      if (isActive) stopSession();
    };
  }

  voiceBtn.addEventListener("click", startSession);
  voiceStop?.addEventListener("click", stopSession);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && isActive) stopSession();
  });
  document.addEventListener("click", (e) => {
    if (isActive && e.target && e.target.closest && e.target.closest("[data-agent-close]")) {
      stopSession();
    }
  });
  window.BergagLiveVoice = { start: startSession, stop: stopSession };
})();
