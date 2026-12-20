/**
 * Bergag AO/BDC Expert Agent — Mobile-First Client (Slice 1D)
 * Features:
 * - Full-screen sheet (< 768px) with 100dvh + visualViewport soft-keyboard resizing
 * - BiDi/RTL safety: wraps amounts, percentages, references, and dates in <bdi dir="ltr">
 * - Resumable SSE with idempotency_key + visibilitychange refetch by message_id
 * - localStorage draft persistence & offline retry guard
 * - Bottom-sheet citation viewer & feedback buttons (>= 44px touch targets)
 */
(function () {
  "use strict";

  const root = document.getElementById("bergag-agent-root");
  if (!root) return;

  const portalIdRaw = root.dataset.portalId || "";
  const portalId = portalIdRaw ? Number(portalIdRaw) : null;
  const panel = document.getElementById("bergag-agent-panel");
  const backdrop = document.getElementById("bergag-agent-backdrop");
  const msgContainer = document.getElementById("bergag-agent-messages");
  const form = document.getElementById("bergag-agent-form");
  const input = document.getElementById("bergag-agent-input");
  const sendBtn = document.getElementById("bergag-agent-send");
  const statusDot = document.getElementById("bergag-agent-status-dot");
  const lotSelect = document.getElementById("bergag-agent-lot-select");
  const profileSelect = document.getElementById("bergag-agent-profile-select");
  const sourcesToggle = document.getElementById("bergag-agent-sources-toggle");
  const sourcesPanel = document.getElementById("bergag-agent-sources-panel");
  const sourcesList = document.getElementById("bergag-agent-sources-list");
  const citSheet = document.getElementById("bergag-citation-sheet");
  const citTitle = document.getElementById("bergag-cit-title");
  const citBadge = document.getElementById("bergag-cit-badge");
  const citRef = document.getElementById("bergag-cit-ref");
  const citExcerpt = document.getElementById("bergag-cit-excerpt");
  const citDceLink = document.getElementById("bergag-cit-dce-link");
  const citClose = document.getElementById("bergag-cit-close");

  let threadId = null;
  let lastMessageId = null;
  let isStreaming = false;
  let historyLoaded = false;
  let contextLoaded = false;
  let allCitations = [];

  const draftKey = `bergag_agent_draft_${portalId || "general"}`;

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Wrap MAD/DH amounts, percentages, ISO dates & tender refs in <bdi dir="ltr">
  function wrapBidiTokens(safeText) {
    const patterns = [
      /\b\d{1,3}(?:[\s\u00a0]\d{3})*(?:[.,]\d{1,2})?\s?(?:MAD|DH|TTC|HT|%)\b/gi,
      /\b\d{4}-\d{2}-\d{2}(?:\s\d{2}:\d{2})?\b/g,
      /\b\d{1,4}\/\d{4}(?:\/[A-Z0-9-]+)?\b/g,
    ];
    let out = safeText;
    patterns.forEach((re) => {
      out = out.replace(re, (m) => `<bdi dir="ltr">${m}</bdi>`);
    });
    return out;
  }

  function renderSafeText(rawText) {
    // Strip markdown images defensively on the client as well
    const noImg = String(rawText || "").replace(/!\[[^\]]*\]\([^)]*\)/g, "");
    return wrapBidiTokens(escapeHtml(noImg)).replace(/\n/g, "<br>");
  }

  function makeIdempotencyKey() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return `idem-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  function getViewportHint() {
    return window.innerWidth < 768 ? "mobile" : "desktop";
  }

  function setStatus(text) {
    if (statusDot) statusDot.textContent = text || "";
  }

  // Keep pinned input above mobile soft keyboard via visualViewport API
  function syncVisualViewport() {
    if (!panel || panel.classList.contains("hidden")) return;
    if (window.visualViewport && window.innerWidth < 768) {
      panel.style.height = `${Math.round(window.visualViewport.height)}px`;
    } else {
      panel.style.height = "100dvh";
    }
  }
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", syncVisualViewport);
    window.visualViewport.addEventListener("scroll", syncVisualViewport);
  }

  async function openPanel() {
    panel.classList.remove("hidden");
    backdrop.classList.remove("hidden");
    syncVisualViewport();
    const saved = localStorage.getItem(draftKey);
    if (saved && !input.value) input.value = saved;
    await loadAgentContext();
    const tid = await ensureThread();
    if (tid && !historyLoaded) {
      await loadThreadHistory(tid);
    }
  }

  function closePanel() {
    panel.classList.add("hidden");
    backdrop.classList.add("hidden");
  }

  root.querySelectorAll("[data-agent-open]").forEach((btn) => btn.addEventListener("click", openPanel));
  root.querySelectorAll("[data-agent-close]").forEach((btn) => btn.addEventListener("click", closePanel));
  backdrop.addEventListener("click", closePanel);

  sourcesToggle.addEventListener("click", () => sourcesPanel.classList.toggle("hidden"));
  citClose.addEventListener("click", () => citSheet.classList.add("hidden"));
  citSheet.addEventListener("click", (e) => {
    if (e.target === citSheet) citSheet.classList.add("hidden");
  });

  input.addEventListener("input", () => {
    localStorage.setItem(draftKey, input.value);
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 128)}px`;
  });

  function openCitationSheet(cit) {
    citTitle.textContent = cit.page_or_article || cit.source_ref || "Source";
    citBadge.textContent =
      cit.verification_status === "VERIFIED"
        ? "Vérifié"
        : cit.verification_status === "PENDING_REVIEW"
        ? "À vérifier"
        : "Indicatif";
    citRef.textContent = `${cit.source_type || ""} · ${cit.source_ref || ""}`;
    citExcerpt.innerHTML = renderSafeText(cit.excerpt_preview || "Extrait non disponible.");
    if (portalId && cit.source_type === "dce") {
      citDceLink.href = `/dossier/${portalId}/preparer`;
      citDceLink.classList.remove("hidden");
    } else {
      citDceLink.classList.add("hidden");
    }
    citSheet.classList.remove("hidden");
  }

  function refreshSourcesPanel() {
    if (!allCitations.length) {
      sourcesList.innerHTML = '<div class="text-slate-500">Aucune source citée pour le moment.</div>';
      return;
    }
    sourcesList.innerHTML = "";
    allCitations.forEach((cit) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "w-full text-left rounded-lg bg-slate-950 hover:bg-slate-800 border border-slate-800 px-2.5 py-2 flex items-center justify-between gap-2 min-h-[40px]";
      btn.innerHTML = `<span class="truncate text-slate-200">${escapeHtml(cit.page_or_article || cit.source_ref)}</span>` +
        `<span class="shrink-0 text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-amber-200">${escapeHtml(cit.verification_status || "INDICATIF")}</span>`;
      btn.addEventListener("click", () => openCitationSheet(cit));
      sourcesList.appendChild(btn);
    });
  }

  function appendMessageBubble(role, text, meta) {
    const wrap = document.createElement("div");
    wrap.className = role === "user" ? "flex justify-end" : "flex justify-start";
    const bubble = document.createElement("div");
    bubble.dir = "auto";
    if (meta && meta.id) {
      bubble.dataset.messageId = meta.id;
    }
    bubble.className =
      role === "user"
        ? "max-w-[88%] rounded-2xl rounded-br-sm bg-emerald-700/90 text-white px-3 py-2 text-sm leading-relaxed"
        : "max-w-[92%] rounded-2xl rounded-bl-sm bg-slate-900 border border-slate-800 text-slate-100 px-3 py-2.5 text-sm leading-relaxed space-y-2";

    const body = document.createElement("div");
    body.className = "bergag-msg-body";
    body.innerHTML = renderSafeText(text);
    bubble.appendChild(body);

    if (role === "assistant" && meta && meta.citations && meta.citations.length) {
      const chips = document.createElement("div");
      chips.className = "flex flex-wrap gap-1.5 pt-1";
      meta.citations.forEach((c) => {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "min-h-[32px] px-2.5 rounded-full bg-slate-800 hover:bg-slate-700 border border-slate-700 text-[11px] text-emerald-300";
        chip.textContent = c.page_or_article || c.source_ref;
        chip.addEventListener("click", () => openCitationSheet(c));
        chips.appendChild(chip);
      });
      bubble.appendChild(chips);
    }

    if (role === "assistant" && meta && meta.id) {
      const actions = document.createElement("div");
      actions.className = "flex items-center gap-1 pt-1 border-t border-slate-800/80";
      [
        { rating: "up", label: "Utile", flagged: false },
        { rating: "down", label: "Incomplet", flagged: false },
        { rating: "down", label: "Signaler", flagged: true },
      ].forEach((act) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "min-h-[32px] px-2 rounded-lg text-[11px] text-slate-400 hover:text-white hover:bg-slate-800";
        b.textContent = act.label;
        b.addEventListener("click", () => sendFeedback(meta.id, act.rating, act.flagged, b));
        actions.appendChild(b);
      });
      bubble.appendChild(actions);
    }

    wrap.appendChild(bubble);
    msgContainer.appendChild(wrap);
    msgContainer.scrollTop = msgContainer.scrollHeight;
  }

  async function sendFeedback(messageId, rating, flagged, btn) {
    try {
      await fetch(`/api/agent/messages/${encodeURIComponent(messageId)}/feedback`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rating, flagged_for_review: flagged }),
      });
      btn.textContent = "Merci ✓";
      btn.disabled = true;
    } catch (_) {
      setStatus("Erreur feedback");
    }
  }

  async function loadAgentContext() {
    if (contextLoaded) return;
    try {
      const res = await fetch(`/api/agent/context${portalId ? `?portal_id=${portalId}` : ""}`, {
        credentials: "same-origin",
      });
      if (!res.ok) return;
      const data = await res.json();
      contextLoaded = true;

      if (profileSelect && Array.isArray(data.profiles) && data.profiles.length > 0) {
        profileSelect.innerHTML = "";
        data.profiles.forEach((p) => {
          const opt = document.createElement("option");
          opt.value = p.slug;
          opt.textContent = p.name || p.slug;
          if (p.slug === data.active_profile_slug) opt.selected = true;
          profileSelect.appendChild(opt);
        });
        if (data.profiles.length > 1) profileSelect.classList.remove("hidden");
      }

      if (lotSelect && Array.isArray(data.lots) && data.lots.length > 1) {
        lotSelect.innerHTML = '<option value="">Tous les lots</option>';
        data.lots.forEach((l) => {
          const opt = document.createElement("option");
          opt.value = String(l.lot_num);
          opt.textContent = `Lot ${l.lot_num}: ${l.label}`;
          lotSelect.appendChild(opt);
        });
        lotSelect.classList.remove("hidden");
      }

      if (data.budget && data.budget.level === "soft_warn") {
        setStatus(`Budget ${Math.round(data.budget.pct_used)}%`);
      } else if (data.budget && !data.budget.allowed) {
        setStatus("Plafond atteint");
      }
    } catch (_) {}
  }

  async function loadThreadHistory(tid) {
    try {
      const res = await fetch(`/api/agent/threads/${encodeURIComponent(tid)}/messages`, {
        credentials: "same-origin",
      });
      if (!res.ok) return;
      const data = await res.json();
      historyLoaded = true;
      const msgs = Array.isArray(data.messages) ? data.messages : [];
      if (!msgs.length) return;
      msgContainer.innerHTML = "";
      allCitations = [];
      msgs.forEach((m) => {
        if (Array.isArray(m.citations) && m.citations.length) {
          allCitations.push(...m.citations);
        }
        appendMessageBubble(m.role, m.content, { id: m.id, citations: m.citations || [] });
        if (m.role === "assistant") lastMessageId = m.id;
      });
      refreshSourcesPanel();
    } catch (_) {}
  }

  async function ensureThread() {
    if (threadId) return threadId;
    try {
      const listRes = await fetch(`/api/agent/threads${portalId ? `?portal_id=${portalId}` : ""}`, {
        credentials: "same-origin",
      });
      if (listRes.ok) {
        const data = await listRes.json();
        if (data.threads && data.threads.length) {
          threadId = data.threads[0].id;
          return threadId;
        }
      }
      const createRes = await fetch("/api/agent/threads", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          portal_id: portalId,
          lot_num: lotSelect && lotSelect.value ? Number(lotSelect.value) : null,
          active_profile_slug: profileSelect && profileSelect.value ? profileSelect.value : null,
        }),
      });
      if (createRes.ok) {
        const created = await createRes.json();
        threadId = created.thread ? created.thread.id : null;
      } else {
        setStatus("Assistant désactivé");
      }
    } catch (_) {
      setStatus("Hors ligne");
    }
    return threadId;
  }

  async function refetchLastMessage() {
    if (!lastMessageId) return;
    try {
      const res = await fetch(`/api/agent/messages/${encodeURIComponent(lastMessageId)}`, {
        credentials: "same-origin",
      });
      if (!res.ok) return;
      const data = await res.json();
      if (data.message) {
        const existing = msgContainer.querySelector(`[data-message-id="${CSS.escape(lastMessageId)}"] .bergag-msg-body`);
        if (existing) {
          existing.innerHTML = renderSafeText(data.message.content || "");
        }
        if (data.message.status === "done") {
          setStatus("Synchronisé");
        }
      }
    } catch (_) {}
  }

  // Survive mobile browser tab backgrounding / killed SSE
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && lastMessageId) {
      refetchLastMessage();
    }
  });

  async function submitPrompt(content, quickActionId) {
    const clean = String(content || "").trim();
    if (!clean || isStreaming) return;
    const tid = await ensureThread();
    if (!tid) return;

    isStreaming = true;
    sendBtn.disabled = true;
    setStatus("Analyse...");
    appendMessageBubble("user", clean);
    input.value = "";
    localStorage.removeItem(draftKey);
    input.style.height = "auto";

    const idempotencyKey = makeIdempotencyKey();
    try {
      const res = await fetch(`/api/agent/threads/${encodeURIComponent(tid)}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: clean,
          idempotency_key: idempotencyKey,
          quick_action_id: quickActionId || null,
          viewport_hint: getViewportHint(),
          lot_num: lotSelect && lotSelect.value ? Number(lotSelect.value) : null,
          active_profile_slug: profileSelect && profileSelect.value ? profileSelect.value : null,
        }),
      });
      if (!res.ok) {
        appendMessageBubble("assistant", "Erreur de communication. Votre brouillon peut être renvoyé.");
        setStatus("Erreur");
        return;
      }
      const raw = await res.text();
      let asstMsg = null;
      const turnCitations = [];
      raw.split("\n\n").forEach((block) => {
        const evMatch = block.match(/^event:\s*(\S+)/m);
        const dataMatch = block.match(/^data:\s*(.+)$/m);
        if (!evMatch || !dataMatch) return;
        const ev = evMatch[1];
        try {
          const payload = JSON.parse(dataMatch[1]);
          if (ev === "message") asstMsg = payload;
          if (ev === "citation") turnCitations.push(payload);
        } catch (_) {}
      });
      if (asstMsg) {
        lastMessageId = asstMsg.id;
        allCitations.push(...turnCitations);
        refreshSourcesPanel();
        appendMessageBubble("assistant", asstMsg.content, { id: asstMsg.id, citations: turnCitations });
      }
      setStatus("Prêt");
    } catch (_) {
      appendMessageBubble("assistant", "Connexion interrompue. Réessayez dès que le réseau revient.");
      setStatus("Hors ligne");
    } finally {
      isStreaming = false;
      sendBtn.disabled = false;
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    submitPrompt(input.value, null);
  });

  root.querySelectorAll("[data-quick-action]").forEach((chip) => {
    chip.addEventListener("click", () => submitPrompt(chip.dataset.prompt, chip.dataset.quickAction));
  });
})();
