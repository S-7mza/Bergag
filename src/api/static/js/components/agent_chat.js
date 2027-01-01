/**
 * Mostachar AO/BDC Expert Agent — Client Controller (Part B Redesign)
 * - Docked resizable panel on >=1280px (no backdrop dimming), overlay on tablet, 100dvh sheet on mobile
 * - Real health indicator via GET /api/agent/health (Prêt / Réflexion / Indisponible)
 * - Static localized empty state with 2x3 starter cards (NO LLM greeting)
 * - Safe markdown renderer (bold, italic, lists, code, tables) with ZERO literal `*` leaks
 * - BiDi/RTL safety: dir="auto" + <bdi dir="ltr"> for amounts, dates, percentages, and references
 * - Dedicated typed error/quota cards with copyable Réf. + conditional Retry (no feedback buttons on errors)
 * - Slide-over Sources sheet (hidden by default) + citation chips + icon-only feedback row
 */
(function () {
  "use strict";
  if (window.__BERGAG_AGENT_CHAT_INIT__) return;
  window.__BERGAG_AGENT_CHAT_INIT__ = true;

  const root = document.getElementById("bergag-agent-root");
  if (!root) return;

  const portalIdRaw = root.dataset.portalId || "";
  const portalId = portalIdRaw ? Number(portalIdRaw) : null;
  const panel = document.getElementById("bergag-agent-panel");
  const backdrop = document.getElementById("bergag-agent-backdrop");
  const resizeHandle = document.getElementById("bergag-agent-resize-handle");
  const msgContainer = document.getElementById("bergag-agent-messages");
  const scrollBtn = document.getElementById("bergag-agent-scroll-btn");
  const form = document.getElementById("bergag-agent-form");
  const input = document.getElementById("bergag-agent-input");
  const sendBtn = document.getElementById("bergag-agent-send");
  const charCounter = document.getElementById("bergag-agent-char-counter");
  const statusDot = document.getElementById("bergag-agent-status-dot");
  const statusText = document.getElementById("bergag-agent-status-text");
  const msAvatar = document.getElementById("ms-header-avatar");
  const expandBtn = document.getElementById("bergag-agent-expand-btn");
  const analysisBar = document.getElementById("bergag-agent-analysis-bar");
  const analysisLabel = document.getElementById("bergag-agent-analysis-label");
  const analysisBtn = document.getElementById("bergag-agent-analysis-btn");
  let currentAnalysisCta = null;
  let msReadyTimer = null;
  const lotSelect = document.getElementById("bergag-agent-lot-select");
  const profileSelect = document.getElementById("bergag-agent-profile-select");
  const profileBtn = document.getElementById("bergag-agent-profile-btn");
  const profileLabel = document.getElementById("bergag-agent-profile-label");
  const sourcesToggle = document.getElementById("bergag-agent-sources-toggle");
  const sourcesBadge = document.getElementById("bergag-agent-sources-badge");
  const sourcesPanel = document.getElementById("bergag-agent-sources-panel");
  const sourcesClose = document.getElementById("bergag-agent-sources-close");
  const sourcesList = document.getElementById("bergag-agent-sources-list");
  const quickChips = document.getElementById("bergag-agent-quick-chips");
  const newBtn = document.getElementById("bergag-agent-new-btn");
  const offlineBar = document.getElementById("bergag-agent-offline-bar");
  const mobileUnread = document.getElementById("bergag-agent-mobile-unread");
  const unifiedUnread = document.getElementById("bergag-agent-unified-unread");
  const desktopUnread = document.getElementById("bergag-agent-desktop-unread");
  const citShowInAvis = document.getElementById("bergag-cit-show-in-avis");
  let hasUnreadAnswer = false;
  const sheetHandle = document.getElementById("bergag-agent-sheet-handle");
  const sheetToggleBtn = document.getElementById("bergag-agent-sheet-toggle");
  const sheetArrow = document.getElementById("bergag-agent-sheet-arrow");
  const sheetLabel = document.getElementById("bergag-agent-sheet-label");
  const sheetCtxBtn = document.getElementById("bergag-agent-sheet-ctx-btn");
  const minimizeBtn = document.getElementById("bergag-agent-minimize-btn");
  const headerBar = document.getElementById("bergag-agent-header");
  const voiceExpandBtn = document.getElementById("bergag-agent-voice-expand");
  let mobileSheetState = "closed"; // "closed" | "peek" | "split" | "expanded" | "minimized"
  let isMinimizedCall = false;
  let peekSummaryLabel = "";
  let peekUndoFn = null;
  let sheetHistoryPushed = false;
  let lastCitedTargetId = null;
  let savedScrollYBeforeAgent = null;
  let scrollAnimId = null;
  let wasKbOpen = false;
  let maxMobileViewportH = 0;
  let lastMobileWidth = 0;
  let kbScrollAnimId = null;
  let kbSettleTimer = null;
  let justFocusedInput = false;
  const citSheet = document.getElementById("bergag-citation-sheet");
  const citTitle = document.getElementById("bergag-cit-title");
  const citBadge = document.getElementById("bergag-cit-badge");
  const citRef = document.getElementById("bergag-cit-ref");
  const citExcerpt = document.getElementById("bergag-cit-excerpt");
  const citDceLink = document.getElementById("bergag-cit-dce-link");
  const citClose = document.getElementById("bergag-cit-close");

  let threadId = null;
  let activeProfileSlug = "";
  let lastUserPrompt = "";
  let isStreaming = false;
  let abortCtrl = null;
  let historyLoaded = false;
  let contextLoaded = false;
  let allCitations = [];
  let messageCount = 0;

  const draftKey = `bergag_agent_draft_${portalId || "general"}`;
  const widthKey = "bergag_agent_panel_width";

  // Restore remembered docked width
  const savedWidth = Number(localStorage.getItem(widthKey) || 440);
  if (Number.isFinite(savedWidth) && savedWidth >= 380 && savedWidth <= 640) {
    document.documentElement.style.setProperty("--bergag-agent-width", `${savedWidth}px`);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function wrapBidiTokens(safeText) {
    return safeText
      .replace(/\b\d{1,3}(?:[\s\u00a0]\d{3})*(?:[.,]\d{1,2})?\s?(?:MAD|DH|TTC|HT|%)\b/gi, (m) => `<bdi dir="ltr">${m}</bdi>`)
      .replace(/\b\d{4}-\d{2}-\d{2}(?:\s\d{2}:\d{2})?\b/g, (m) => `<bdi dir="ltr">${m}</bdi>`)
      .replace(/\b\d{1,4}\/\d{4}(?:\/[A-Z0-9-]+)?\b/g, (m) => `<bdi dir="ltr">${m}</bdi>`);
  }

  const _APPROVED_EXT_HOSTS = [
    "marchespublics.gov.ma",
    "www.marchespublics.gov.ma",
    "tgr.gov.ma",
    "www.tgr.gov.ma",
    "adala.justice.gov.ma",
    "newweb.ofppt.ma",
    "medias24.com",
    "fr.hespress.com",
    "fnh.ma",
    "fr.le360.ma",
    "mostachar.ma",
    "www.mostachar.ma",
    "bergag.nexenflow.com",
  ];

  function isSafeHref(rawUrl) {
    const u = String(rawUrl || "").trim().replace(/&amp;/g, "&");
    if (/^\/(?!\/)/.test(u)) return u;
    try {
      const parsed = new URL(u);
      if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return "";
      if (_APPROVED_EXT_HOSTS.includes(parsed.hostname.toLowerCase())) return u;
    } catch {}
    return "";
  }

  function renderInlineMd(raw) {
    let s = escapeHtml(raw);
    const held = [];
    const hold = (html) => {
      const idx = held.length;
      held.push(html);
      return `\u0000MD${idx}\u0000`;
    };
    s = s.replace(/`([^`]+)`/g, (_, c) => hold(`<code>${c}</code>`));
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
      const safe = isSafeHref(url);
      if (!safe) return label;
      const isFile = /\/preparer\/download\/|\/export-bordereau|\/export-pdf/.test(safe);
      if (isFile) {
        return hold(`<a href="${escapeHtml(safe)}" class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg font-semibold underline decoration-emerald-500/60" style="background: var(--chat-elevated); color: var(--chat-accent);" target="_blank" rel="noopener">⬇ ${label}</a>`);
      }
      const ext = /^https?:\/\//i.test(safe) ? ' target="_blank" rel="noopener noreferrer"' : "";
      return hold(`<a href="${escapeHtml(safe)}" class="underline decoration-emerald-500/50 hover:opacity-85" style="color: var(--chat-accent);"${ext}>${label}</a>`);
    });
    s = s.replace(/\*\*([^*\n](?:.*?[^*\n])?)\*\*/g, (_, b) => `<strong>${b}</strong>`);
    s = s.replace(/__([^_\n](?:.*?[^_\n])?)__/g, (_, b) => `<strong>${b}</strong>`);
    s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,;:!?]|$)/g, (_, pre, em) => `${pre}<em>${em}</em>`);
    s = s.replace(/(^|[\s(])_([^_\n]+)_(?=[\s).,;:!?]|$)/g, (_, pre, em) => `${pre}<em>${em}</em>`);
    s = wrapBidiTokens(s);
    return s.replace(/\u0000MD(\d+)\u0000/g, (_, idx) => held[Number(idx)] || "");
  }

  function renderMarkdown(rawText) {
    const noImg = String(rawText || "").replace(/!\[[^\]]*\]\([^)]*\)/g, "").trim();
    if (!noImg) return "";
    const lines = noImg.split(/\r?\n/);
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const startIdx = i;
      const ln = lines[i];
      const trimmed = ln.trim();
      if (!trimmed) { i++; continue; }
      if (/^#{1,4}\s+/.test(trimmed)) {
        const m = trimmed.match(/^(#{1,4})\s+(.*)$/);
        const lvl = Math.min(4, m[1].length);
        out.push(`<h${lvl} dir="auto" class="font-bold mt-2 mb-1">${renderInlineMd(m[2])}</h${lvl}>`);
        i++;
        continue;
      }
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        out.push(`<hr class="my-2 opacity-20">`);
        i++;
        continue;
      }
      if (/^>\s?/.test(trimmed)) {
        const qLines = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          qLines.push(renderInlineMd(lines[i].trim().replace(/^>\s?/, "")));
          i++;
        }
        out.push(`<blockquote dir="auto" class="border-l-2 pl-2.5 my-1.5 opacity-90" style="border-color: var(--chat-accent);">${qLines.join("<br>")}</blockquote>`);
        continue;
      }
      if (trimmed.startsWith("```")) {
        const codeLines = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith("```")) {
          codeLines.push(escapeHtml(lines[i]));
          i++;
        }
        i++;
        out.push(`<pre><code>${codeLines.join("\n")}</code></pre>`);
        continue;
      }
      if (/^\|.+\|/.test(trimmed) && i + 1 < lines.length && /^\|[\s:|-]+\|/.test(lines[i + 1].trim())) {
        const headers = trimmed.slice(1, -1).split("|").map((c) => `<th>${renderInlineMd(c.trim())}</th>`).join("");
        i += 2;
        const rows = [];
        while (i < lines.length && /^\|.+\|/.test(lines[i].trim())) {
          const cells = lines[i].trim().slice(1, -1).split("|").map((c) => `<td>${renderInlineMd(c.trim())}</td>`).join("");
          rows.push(`<tr>${cells}</tr>`);
          i++;
        }
        out.push(`<div class="overflow-x-auto my-2"><table><thead><tr>${headers}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`);
        continue;
      }
      if (/^\s*[-*•]\s+/.test(ln)) {
        const items = [];
        while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
          items.push(`<li dir="auto">${renderInlineMd(lines[i].replace(/^\s*[-*•]\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (/^\s*\d+[.)]\s+/.test(ln)) {
        const items = [];
        while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
          items.push(`<li dir="auto">${renderInlineMd(lines[i].replace(/^\s*\d+[.)]\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      const para = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^\s*(#{1,4}\s+|>\s?|[-*•]\s+|\d+[.)]\s+|```)/.test(lines[i]) &&
        !(/^\|.+\|/.test(lines[i].trim()) && i + 1 < lines.length && /^\|[\s:|-]+\|/.test(lines[i + 1].trim()))
      ) {
        para.push(renderInlineMd(lines[i]));
        i++;
      }
      // Guaranteed forward progress (prevents any infinite loop on edge-case markdown)
      if (i === startIdx) {
        para.push(renderInlineMd(ln));
        i++;
      }
      out.push(`<p dir="auto">${para.join("<br>")}</p>`);
    }
    return `<div class="agent-md">${out.join("")}</div>`;
  }

  const _MS_STATES = ["is-idle", "is-listening", "is-thinking", "is-researching", "is-comparing", "is-writing", "is-ready", "is-speaking", "is-uncertain", "is-dossier-ready"];
  let _msCurrentState = "is-idle";
  let _msHoldUntil = 0;
  let _emptyMascotInst = null;

  const _STEP_TO_MS_STATE = {
    start: "is-thinking",
    deepen_diag: "is-thinking",
    context: "is-thinking",
    bpde: "is-researching",
    dce: "is-researching",
    deepen_dce: "is-researching",
    law: "is-researching",
    deepen_law: "is-researching",
    ref_price: "is-comparing",
    keyword_winners: "is-comparing",
    similarity: "is-comparing",
    deepen_radar: "is-comparing",
    deepen_price: "is-comparing",
    deepen_valid: "is-comparing",
    model: "is-writing",
  };

  function mapAgentStepToMascotState(step) {
    const key = String(step || "").trim().toLowerCase();
    return _STEP_TO_MS_STATE[key] || "is-thinking";
  }

  function _getAllMoustasharAvatars() {
    const ids = ["ms-header-avatar", "ms-mobile-bar-avatar", "ms-desktop-launcher-avatar", "ms-activity-avatar"];
    const els = [];
    ids.forEach((id) => {
      const el = document.getElementById(id);
      if (el) els.push(el);
    });
    if (msAvatar && !els.includes(msAvatar)) els.push(msAvatar);
    return els;
  }

  function setMoustasharState(msState) {
    const next = msState || "is-idle";
    _msCurrentState = next;
    const avatars = _getAllMoustasharAvatars();
    if (msReadyTimer) {
      clearTimeout(msReadyTimer);
      msReadyTimer = null;
    }
    if (next === "is-ready" || next === "is-dossier-ready" || next === "is-uncertain") {
      _msHoldUntil = Date.now() + (next === "is-dossier-ready" ? 4200 : next === "is-uncertain" ? 2600 : 2200);
    } else {
      _msHoldUntil = 0;
    }
    avatars.forEach((el) => {
      _MS_STATES.forEach((cls) => el.classList.remove(cls));
      el.classList.add(next);
    });
    if (_emptyMascotInst && typeof _emptyMascotInst.setState === "function") {
      try { _emptyMascotInst.setState(next); } catch {}
    }
    if (next === "is-ready" || next === "is-dossier-ready") {
      msReadyTimer = setTimeout(() => {
        if (!isStreaming) setMoustasharState("is-idle");
      }, next === "is-dossier-ready" ? 4200 : 2200);
    }
  }

  function setStatus(state, label) {
    if (statusDot) {
      statusDot.className = "w-2 h-2 rounded-full shrink-0 " + (
        state === "ready" ? "bg-emerald-500" :
        state === "thinking" || state === "researching" || state === "comparing" || state === "writing" ? "bg-amber-400 animate-pulse" :
        "bg-rose-500"
      );
    }
    if (statusText) statusText.textContent = label;
    if (state === "thinking") setMoustasharState("is-thinking");
    else if (state === "researching") setMoustasharState("is-researching");
    else if (state === "comparing") setMoustasharState("is-comparing");
    else if (state === "writing") setMoustasharState("is-writing");
    else if (state === "error" || state === "unavailable") setMoustasharState("is-uncertain");
    else if (state === "ready" && label === "Prêt") {
      // Do not clobber a transient completion nod / celebration / error alert triggered right before loadHealth() finishes.
      if (!isStreaming && Date.now() >= _msHoldUntil) {
        setMoustasharState("is-idle");
      }
    }
  }

  function authHeaders(jsonBody = false) {
    const h = window.BergagAPI?.authHeaders ? { ...window.BergagAPI.authHeaders() } : {};
    if (jsonBody) h["Content-Type"] = "application/json";
    return h;
  }

  function makeIdempotencyKey() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return `idem-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  function getOfferPageVm() {
    try {
      const hostEl = document.querySelector('[x-data*="avisDetailPage"], [x-data*="aoDetailPage"], [x-data*="offerAnalysisPage"]');
      if (hostEl && window.Alpine && typeof window.Alpine.$data === "function") {
        return window.Alpine.$data(hostEl) || null;
      }
    } catch {}
    return null;
  }

  function measureOfferTopZone() {
    // Target the REAL visible offer <h1> inside its loaded .doc-sheet (never the hidden loading div or a fake card).
    const toolbar = document.querySelector(".doc-toolbar");
    const candidates = Array.from(document.querySelectorAll(".detail-main h1, main h1, h1"));
    const titleEl =
      candidates.find((el) => el.closest(".doc-sheet") && el.getBoundingClientRect().height > 0) ||
      candidates.find((el) => el.getBoundingClientRect().height > 0);
    if (!titleEl) return null;
    const toolbarH = toolbar ? Math.round(toolbar.getBoundingClientRect().height) : 0;
    const stickyTop = 8; // matches .doc-toolbar sticky top-2
    const gapBelowToolbar = 12;
    const titleRect = titleEl.getBoundingClientRect();
    const titleTopDoc = (window.scrollY || window.pageYOffset || 0) + titleRect.top;
    const titleH = Math.max(24, Math.round(titleRect.height));
    const scrollTargetY = Math.max(0, Math.round(titleTopDoc - (stickyTop + toolbarH + gapBelowToolbar)));
    const visibleTopHeight = Math.round(stickyTop + toolbarH + gapBelowToolbar + titleH + 14);
    return { toolbarH, scrollTargetY, visibleTopHeight };
  }

  function cancelScrollAnimation() {
    if (scrollAnimId !== null) {
      cancelAnimationFrame(scrollAnimId);
      scrollAnimId = null;
    }
  }

  function animatePageScrollTo(targetY) {
    cancelScrollAnimation();
    const prefersReduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (prefersReduced) {
      window.scrollTo(0, targetY);
      return;
    }
    const startY = window.scrollY || window.pageYOffset || 0;
    const diff = targetY - startY;
    if (Math.abs(diff) < 2) return;
    const duration = 360;
    const t0 = performance.now();
    // Smooth cubic ease-out paired with the sheet slide transition
    const step = (now) => {
      const p = Math.min(1, (now - t0) / duration);
      const ease = 1 - Math.pow(1 - p, 3);
      window.scrollTo(0, Math.round(startY + diff * ease));
      if (p < 1) {
        scrollAnimId = requestAnimationFrame(step);
      } else {
        scrollAnimId = null;
      }
    };
    scrollAnimId = requestAnimationFrame(step);
  }

  window.addEventListener("touchstart", cancelScrollAnimation, { passive: true });
  window.addEventListener("wheel", cancelScrollAnimation, { passive: true });

  function resolveCitationTargetId(cit) {
    const ref = String(cit?.source_ref || "").toLowerCase();
    if (ref.startsWith("bpde:") || ref.startsWith("price:")) {
      return document.getElementById("annex-pricing-card") ? "annex-pricing-card" : null;
    }
    if (ref.startsWith("offer:") || ref.startsWith("changelog:")) {
      return document.getElementById("annex-pricing-card") ? "annex-pricing-card" : null;
    }
    return null;
  }

  function setUnreadState(unread) {
    hasUnreadAnswer = Boolean(unread);
    mobileUnread?.classList.toggle("hidden", !hasUnreadAnswer);
    unifiedUnread?.classList.toggle("hidden", !hasUnreadAnswer);
    desktopUnread?.classList.toggle("hidden", !hasUnreadAnswer);
  }

  function getSheetCollapseLabel() {
    const p = String(location.pathname || "/");
    if (p === "/" || p === "/app" || p.startsWith("/offres")) return "Réduire vers les offres";
    if (p.startsWith("/radar")) return "Réduire vers le Radar";
    if (p.startsWith("/documents")) return "Réduire vers le Coffre";
    return "Réduire vers l'avis";
  }

  function refreshSheetContextBtn() {
    if (!sheetCtxBtn) return;
    if (mobileSheetState === "peek") {
      if (typeof peekUndoFn === "function") {
        sheetCtxBtn.textContent = "Annuler";
        sheetCtxBtn.dataset.ctxAction = "undo_filter";
        sheetCtxBtn.classList.remove("hidden");
      } else {
        sheetCtxBtn.textContent = "▲ Chat";
        sheetCtxBtn.dataset.ctxAction = "expand";
        sheetCtxBtn.classList.remove("hidden");
      }
      return;
    }
    const vm = getOfferPageVm();
    if (hasUnreadAnswer && mobileSheetState === "split") {
      sheetCtxBtn.textContent = "Réponse prête";
      sheetCtxBtn.dataset.ctxAction = "expand";
      sheetCtxBtn.classList.remove("hidden");
      return;
    }
    if (vm?.isPricingDirty) {
      sheetCtxBtn.textContent = "Voir le devis";
      sheetCtxBtn.dataset.ctxAction = "pricing";
      sheetCtxBtn.classList.remove("hidden");
      return;
    }
    if (lastCitedTargetId) {
      sheetCtxBtn.textContent = "Voir la source";
      sheetCtxBtn.dataset.ctxAction = "source";
      sheetCtxBtn.classList.remove("hidden");
      return;
    }
    if (currentAnalysisCta && currentAnalysisCta.status === "missing") {
      // Avoid duplicate "Lancer" button when the analysis strip directly below already shows it
      const stripVisible = analysisBar && !analysisBar.classList.contains("hidden");
      if (stripVisible) {
        sheetCtxBtn.classList.add("hidden");
      } else {
        sheetCtxBtn.textContent = "Lancer l'étude IA";
        sheetCtxBtn.dataset.ctxAction = "autorun";
        sheetCtxBtn.classList.remove("hidden");
      }
      return;
    }
    if (vm && document.getElementById("annex-pricing-card")) {
      sheetCtxBtn.textContent = "Voir le chiffrage";
      sheetCtxBtn.dataset.ctxAction = "pricing";
      sheetCtxBtn.classList.remove("hidden");
      return;
    }
    sheetCtxBtn.classList.add("hidden");
  }

  function cancelMsgScrollAnimation() {
    if (kbScrollAnimId !== null) {
      cancelAnimationFrame(kbScrollAnimId);
      kbScrollAnimId = null;
    }
    if (kbSettleTimer !== null) {
      clearTimeout(kbSettleTimer);
      kbSettleTimer = null;
    }
  }

  function smoothScrollMessagesToBottom() {
    if (!msgContainer) return;
    cancelMsgScrollAnimation();
    const prefersReduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const targetTop = Math.max(0, msgContainer.scrollHeight - msgContainer.clientHeight);
    if (prefersReduced || Math.abs(targetTop - msgContainer.scrollTop) < 3) {
      msgContainer.scrollTop = msgContainer.scrollHeight;
      scrollBtn?.classList.add("hidden");
      return;
    }
    const startTop = msgContainer.scrollTop;
    const duration = 260;
    const t0 = performance.now();
    const step = (now) => {
      const p = Math.min(1, (now - t0) / duration);
      const ease = 1 - Math.pow(1 - p, 3);
      const liveTarget = Math.max(0, msgContainer.scrollHeight - msgContainer.clientHeight);
      msgContainer.scrollTop = Math.round(startTop + (liveTarget - startTop) * ease);
      if (p < 1) {
        kbScrollAnimId = requestAnimationFrame(step);
      } else {
        kbScrollAnimId = null;
        msgContainer.scrollTop = msgContainer.scrollHeight;
        scrollBtn?.classList.add("hidden");
      }
    };
    kbScrollAnimId = requestAnimationFrame(step);
  }

  function followMessagesOnKeyboard(force = false) {
    if (!msgContainer) return;
    if (!force && !isNearBottom()) {
      scrollBtn?.classList.remove("hidden");
      return;
    }
    requestAnimationFrame(() => smoothScrollMessagesToBottom());
    if (kbSettleTimer !== null) clearTimeout(kbSettleTimer);
    kbSettleTimer = setTimeout(() => {
      kbSettleTimer = null;
      if (force || isNearBottom()) smoothScrollMessagesToBottom();
    }, 330);
  }

  function applyMobileSheetGeometry(opts = {}) {
    if (window.innerWidth >= 768) {
      panel.classList.remove("ms-sheet-closed", "is-kb-open", "is-peek");
      panel.style.bottom = "";
      panel.style.removeProperty("--ms-vv-h");
      return;
    }
    const vv = window.visualViewport;
    const curW = window.innerWidth;
    const vh = Math.round(vv ? vv.height : window.innerHeight);
    const vvOffsetTop = vv ? Math.max(0, vv.offsetTop || 0) : 0;
    panel.style.setProperty("--ms-vv-h", `${vh}px`);
    // Track baseline mobile height per orientation (needed when Android interactive-widget=resizes-content shrinks innerHeight too)
    if (Math.abs(curW - lastMobileWidth) > 80) {
      lastMobileWidth = curW;
      maxMobileViewportH = vh;
    } else if (vh > maxMobileViewportH) {
      maxMobileViewportH = vh;
    }
    const inputFocused = document.activeElement === input;
    const kbHeightDiff = vv ? (window.innerHeight - vh) : 0;
    const baselineDrop = Math.max(0, maxMobileViewportH - vh);
    const kbOpen = Boolean(mobileSheetState !== "peek" && (kbHeightDiff > 120 || (inputFocused && baselineDrop > 130)));
    // Always anchor sheet flush to the bottom of the visual viewport (covers keyboard AND dynamic mobile browser toolbars)
    const vvBottomInset = vv ? Math.max(0, Math.round(window.innerHeight - vh - vvOffsetTop)) : 0;
    const prevKbOpen = wasKbOpen;
    const wasNearBottom = isNearBottom();
    wasKbOpen = kbOpen;

    if (mobileSheetState === "closed" || panel.classList.contains("ms-sheet-closed")) {
      panel.classList.remove("is-kb-open", "is-peek");
      panel.style.bottom = "0px";
      return;
    }
    if (mobileSheetState === "peek") {
      panel.classList.remove("is-kb-open");
      panel.classList.add("is-peek");
      panel.style.bottom = "";
      panel.style.height = "64px";
      backdrop?.classList.add("hidden");
      if (sheetArrow) sheetArrow.textContent = "▲";
      if (sheetLabel) sheetLabel.textContent = peekSummaryLabel || "Résultats affichés · Toucher pour le chat";
      sheetToggleBtn?.setAttribute("aria-label", "Réouvrir Mostachar");
      refreshSheetContextBtn();
      return;
    }
    panel.classList.remove("is-peek");
    panel.classList.toggle("is-kb-open", kbOpen);
    panel.style.bottom = `${vvBottomInset}px`;
    backdrop?.classList.add("hidden"); // Non-modal on mobile so the real Avis/AO page stays visible & scrollable!
    const topZone = measureOfferTopZone();

    if (mobileSheetState === "expanded") {
      setUnreadState(false);
      // On keyboard open, keep just the compact toolbar visible above the sheet so chat has maximum room.
      // Otherwise leave the exact measured toolbar + full <h1> title visible above the sheet!
      let topLeave;
      if (topZone) {
        topLeave = kbOpen
          ? Math.max(48, Math.min(topZone.toolbarH + 10, Math.round(vh * 0.16)))
          : Math.max(Math.round(vh * 0.2), Math.min(Math.round(vh * 0.46), topZone.visibleTopHeight));
        if (opts.scrollPage) {
          animatePageScrollTo(topZone.scrollTargetY);
        }
      } else {
        topLeave = Math.round(vh * (kbOpen ? 0.1 : 0.2));
      }
      panel.style.height = `${Math.max(200, vh - topLeave)}px`;
      if (sheetArrow) sheetArrow.textContent = "▼";
      if (sheetLabel) sheetLabel.textContent = getSheetCollapseLabel();
      sheetToggleBtn?.setAttribute("aria-label", getSheetCollapseLabel());
    } else {
      // "split" (~50%, expands when keyboard opens so chat stays usable)
      const targetH = kbOpen ? Math.max(220, Math.round(vh * 0.8)) : Math.round(vh * 0.5);
      panel.style.height = `${targetH}px`;
      if (sheetArrow) sheetArrow.textContent = "▲";
      if (sheetLabel) sheetLabel.textContent = "Agrandir Mostachar";
      sheetToggleBtn?.setAttribute("aria-label", "Agrandir le panneau Mostachar");
    }
    refreshSheetContextBtn();

    // When keyboard opens, smoothly scroll the chat down to the latest message so user sees what they're replying to
    if (kbOpen && (!prevKbOpen || opts.forceScrollMessages)) {
      followMessagesOnKeyboard(justFocusedInput || wasNearBottom || Boolean(opts.forceScrollMessages));
      justFocusedInput = false;
    }
  }

  function enterMobilePeek(summaryText, undoFn = null) {
    if (window.innerWidth >= 768) return;
    peekSummaryLabel = String(summaryText || "Filtres appliqués");
    peekUndoFn = typeof undoFn === "function" ? undoFn : null;
    try { input?.blur(); } catch (_) {}
    requestAnimationFrame(() => {
      setMobileSheetState("peek", { scrollPage: false });
    });
  }

  const PENDING_GUIDE_KEY = "bergag_pending_ui_guide";

  function persistOpenState(isOpen) {
    const val = isOpen ? "1" : "0";
    // Tab-scoped sessionStorage prevents cross-tab flicker; mirror only when explicitly closing/opening
    try { sessionStorage.setItem("bergag_agent_open", val); } catch {}
  }

  function readOpenState() {
    try {
      const sv = sessionStorage.getItem("bergag_agent_open");
      if (sv === "1" || sv === "0") return sv;
    } catch {}
    return null;
  }

  function hasPendingUiGuide() {
    try {
      const raw = sessionStorage.getItem(PENDING_GUIDE_KEY);
      if (!raw) return false;
      const g = JSON.parse(raw);
      return Boolean(g && (!g.expiresAt || g.expiresAt > Date.now()));
    } catch {
      return false;
    }
  }

  function queuePendingUiGuide(guide, navUrl) {
    if (!guide || !guide.target) return;
    try {
      const payload = {
        target: String(guide.target),
        tooltip: String(guide.tooltip || ""),
        tab: guide.tab ? String(guide.tab) : null,
        doc_type: guide.doc_type ? String(guide.doc_type) : null,
        urlPath: navUrl ? new URL(navUrl, location.origin).pathname : null,
        expiresAt: Date.now() + 60000,
      };
      sessionStorage.setItem(PENDING_GUIDE_KEY, JSON.stringify(payload));
    } catch {}
  }

  function clearSpotlight() {
    document.querySelectorAll("[data-agent-spotlight-active]").forEach((el) => {
      el.removeAttribute("data-agent-spotlight-active");
      el.classList.remove("ring-4", "ring-emerald-400", "ring-offset-2", "ring-offset-slate-950", "animate-pulse");
    });
    const oldTip = document.getElementById("bergag-agent-spotlight-tip");
    if (oldTip) oldTip.remove();
  }

  function renderSpotlightOnElement(el, tooltip) {
    clearSpotlight();
    if (!el) return;
    el.setAttribute("data-agent-spotlight-active", "1");
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("ring-4", "ring-emerald-400", "ring-offset-2", "ring-offset-slate-950");

    if (tooltip) {
      const tip = document.createElement("div");
      tip.id = "bergag-agent-spotlight-tip";
      tip.setAttribute("role", "status");
      tip.setAttribute("aria-live", "polite");
      tip.className = "fixed z-[75] max-w-xs px-3.5 py-2.5 rounded-xl border border-emerald-400/70 bg-slate-950/95 text-slate-100 text-xs shadow-2xl flex items-start gap-2.5";
      tip.innerHTML = `<span class="text-emerald-400 font-bold shrink-0">→</span>
        <span class="flex-1 leading-snug">${escapeHtml(tooltip)}</span>
        <button type="button" aria-label="Fermer l'indication" class="text-slate-400 hover:text-white text-xs font-bold shrink-0">✕</button>`;
      tip.querySelector("button")?.addEventListener("click", () => clearSpotlight());
      document.body.appendChild(tip);

      const positionTip = () => {
        if (!document.body.contains(tip) || !document.body.contains(el)) return;
        const r = el.getBoundingClientRect();
        const tw = tip.offsetWidth || 260;
        const th = tip.offsetHeight || 60;
        let top = r.bottom + 10;
        if (top + th > window.innerHeight - 16) top = Math.max(12, r.top - th - 10);
        let left = Math.max(12, Math.min(r.left, window.innerWidth - tw - 16));
        tip.style.top = `${Math.round(top)}px`;
        tip.style.left = `${Math.round(left)}px`;
      };
      requestAnimationFrame(positionTip);
      setTimeout(positionTip, 400);
      el.addEventListener("click", () => clearSpotlight(), { once: true });
      setTimeout(() => {
        el.classList.remove("animate-pulse");
      }, 4500);
      setTimeout(() => {
        if (el.getAttribute("data-agent-spotlight-active") === "1") clearSpotlight();
      }, 15000);
    }
  }

  function consumePendingUiGuideIfAny() {
    let guide = null;
    try {
      const raw = sessionStorage.getItem(PENDING_GUIDE_KEY);
      if (!raw) return;
      guide = JSON.parse(raw);
      if (!guide || (guide.expiresAt && guide.expiresAt < Date.now())) {
        sessionStorage.removeItem(PENDING_GUIDE_KEY);
        return;
      }
      if (guide.urlPath && location.pathname !== guide.urlPath && !location.pathname.startsWith(guide.urlPath)) {
        return;
      }
      sessionStorage.removeItem(PENDING_GUIDE_KEY);
    } catch {
      return;
    }

    const selector = /^[a-zA-Z0-9_-]{1,64}$/.test(guide.target)
      ? `[data-agent-target="${guide.target}"], #${guide.target}`
      : null;
    if (!selector) return;

    const tryFind = () => {
      const nodes = Array.from(document.querySelectorAll(selector));
      return nodes.find((n) => n && n.offsetParent !== null) || nodes[0] || null;
    };

    const hitNow = tryFind();
    if (hitNow && hitNow.offsetParent !== null) {
      setTimeout(() => renderSpotlightOnElement(hitNow, guide.tooltip), 180);
      return;
    }

    // Async Alpine load wait (up to 8s) for tabs/modals/tables populated after API calls
    const started = Date.now();
    const obs = new MutationObserver(() => {
      const found = tryFind();
      if (found && found.offsetParent !== null) {
        obs.disconnect();
        clearInterval(iv);
        setTimeout(() => renderSpotlightOnElement(found, guide.tooltip), 180);
      }
    });
    obs.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["style", "class", "hidden"] });
    const iv = setInterval(() => {
      const found = tryFind();
      if (found && found.offsetParent !== null) {
        obs.disconnect();
        clearInterval(iv);
        setTimeout(() => renderSpotlightOnElement(found, guide.tooltip), 180);
      } else if (Date.now() - started > 8000) {
        obs.disconnect();
        clearInterval(iv);
      }
    }, 250);
  }

  function setMobileSheetState(nextState, opts = {}) {
    const prev = mobileSheetState;
    mobileSheetState = nextState;
    if (window.innerWidth < 768) {
      if (nextState === "closed") {
        panel.classList.add("ms-sheet-closed");
        backdrop?.classList.add("hidden");
        persistOpenState(false);
        if (savedScrollYBeforeAgent !== null && !opts.skipScrollRestore) {
          const restoreY = savedScrollYBeforeAgent;
          savedScrollYBeforeAgent = null;
          animatePageScrollTo(restoreY);
        }
        if (sheetHistoryPushed && opts.fromPopState !== true) {
          sheetHistoryPushed = false;
          try { if (history.state && history.state.bergagSheet) history.back(); } catch {}
        }
        return;
      }
      if (prev === "closed") {
        savedScrollYBeforeAgent = window.scrollY || window.pageYOffset || 0;
        if (opts.instant) {
          panel.classList.remove("hidden", "ms-sheet-closed");
        } else if (panel.classList.contains("hidden") || !panel.classList.contains("ms-sheet-closed")) {
          // Guarantee a starting keyframe off-screen so the slide-up transition always animates on mobile
          panel.classList.add("ms-sheet-closed");
          panel.classList.remove("hidden");
          void panel.offsetWidth;
        }
      } else {
        panel.classList.remove("hidden");
      }
      if (prev === "closed" && opts.pushHistory !== false && !sheetHistoryPushed) {
        try {
          history.pushState({ bergagSheet: true }, "");
          sheetHistoryPushed = true;
        } catch {}
      }
      const shouldScroll = opts.scrollPage !== undefined ? opts.scrollPage : (prev === "closed" || nextState === "expanded");
      if (opts.instant) {
        applyMobileSheetGeometry({ scrollPage: false });
      } else {
        requestAnimationFrame(() => {
          panel.classList.remove("ms-sheet-closed");
          applyMobileSheetGeometry({ scrollPage: shouldScroll });
        });
      }
    }
  }

  function syncDockAndViewport() {
    if (isMinimizedCall && window.innerWidth >= 768) {
      panel.classList.add("hidden");
      backdrop?.classList.add("hidden");
    }
    const isDesktopDock = window.innerWidth >= 1280 && !panel.classList.contains("hidden");
    document.body.classList.toggle("bergag-agent-docked", isDesktopDock);
    if (window.innerWidth < 768 && !panel.classList.contains("hidden")) {
      if (mobileSheetState === "closed") mobileSheetState = "expanded";
      applyMobileSheetGeometry({ scrollPage: false });
    } else {
      panel.style.height = "100dvh";
    }
  }

  function syncComposerActionSlot() {
    if (!input) return;
    const hasText = input.value.trim().length > 0;
    const showSend = hasText || isStreaming;
    const liveBtnEl = document.getElementById("bergag-agent-voice-btn");
    if (sendBtn) {
      sendBtn.classList.toggle("hidden", !showSend);
      if (!isStreaming) sendBtn.disabled = !hasText;
    }
    if (liveBtnEl) {
      liveBtnEl.classList.toggle("hidden", showSend);
    }
  }

  function autoGrowInput() {
    if (!input) return;
    input.style.height = "auto";
    input.style.height = `${Math.min(156, input.scrollHeight)}px`;
    const len = input.value.length;
    syncComposerActionSlot();
    if (charCounter) {
      if (len >= 1800) {
        charCounter.textContent = `${len}/2000`;
        charCounter.classList.remove("hidden");
      } else {
        charCounter.classList.add("hidden");
      }
    }
  }

  // Live-streaming, BiDi-safe, pause-resilient dictation & 2-CTA confirmation engine:
  // - PRIMARY: Clause-aligned 16 kHz PCM -> 44-byte WAV snapshots -> POST /api/agent/dictate
  //   (Gemini 3.5 Flash Lite verbatim STT, native Moroccan Darija ↔ FR ↔ AR code-switching).
  //   Updates `#bergag-agent-dictate-live-text` LIVE while speaking (no waiting until stop!),
  //   uses adaptive noise-floor hysteresis VAD + resumable pause countdown ("Continuer"),
  //   and never drops prior words across pauses.
  // - FALLBACK: Hardened continuous Web Speech API when getUserMedia/AudioContext unavailable
  //   or server STT returns 503/quota.
  // - POST-TRANSCRIPT: Calls POST /api/agent/dictate/proposals for up to 2 grounded CTAs
  //   (echoed slots, explicit ambiguity banner, mutation confirmation safety).
  // - END-OF-CONVERSATION: Header button calls POST /api/agent/threads/{id}/summary
  //   for a verified recap + 2 concrete next-step CTAs.
  let stopDictationCtrl = null;
  (function initDictationMic() {
    const dictateBtn = document.getElementById("bergag-agent-dictate-btn");
    const stopBtn = document.getElementById("bergag-agent-dictate-stop");
    const resumeBtn = document.getElementById("bergag-agent-dictate-resume");
    const cancelBtn = document.getElementById("bergag-agent-dictate-cancel");
    const meterEl = document.getElementById("bergag-agent-dictate-meter");
    const liveTextBox = document.getElementById("bergag-agent-dictate-live-text");
    const committedEl = document.getElementById("bergag-agent-dictate-committed");
    const interimEl = document.getElementById("bergag-agent-dictate-interim");
    const countdownEl = document.getElementById("bergag-agent-dictate-countdown");
    const ctaBarEl = document.getElementById("bergag-agent-dictate-ctas");
    const summaryBtn = document.getElementById("bergag-agent-summary-btn");
    const langPills = Array.from(document.querySelectorAll("[data-dictate-lang]"));

    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    const canLivePcm = Boolean(
      navigator.mediaDevices &&
      typeof navigator.mediaDevices.getUserMedia === "function" &&
      (window.AudioContext || window.webkitAudioContext)
    );
    if (!dictateBtn || !input || (!canLivePcm && !SpeechRec)) return;
    dictateBtn.classList.remove("hidden");

    const VR = window.BergagVoiceReadiness || null;
    const LANG_KEY = "bergag_agent_dictate_lang";
    const MAX_SESSION_MS = 180000;
    const MAX_SPEECH_RESTARTS = 20;
    const TARGET_RATE = 16000;

    const fsm = VR && VR.createDictationFsm ? VR.createDictationFsm() : {
      getState: () => (dictating ? "listening" : "idle"),
      transition: () => true,
      forceReset: () => {},
    };
    const txBuf = VR && VR.createLiveTranscriptBuffer ? VR.createLiveTranscriptBuffer(2000) : null;
    const preRoll = VR && VR.createPreRollBuffer ? VR.createPreRollBuffer(Math.round(TARGET_RATE * 0.45)) : null;
    const vad = VR && VR.createAdaptiveVad
      ? VR.createAdaptiveVad({
          minOnset: 0.014,
          minOffset: 0.009,
          microPauseMs: 650,
          minSpeechForFlushMs: 420,
          maxSegmentMs: 3200,
          silenceCountdownMs: 2200,
          countdownMs: 2500,
        })
      : null;

    let dictLang = VR ? VR.normalizeDictationLang(localStorage.getItem(LANG_KEY) || "auto") : (localStorage.getItem(LANG_KEY) || "auto");
    let engineMode = "idle"; // idle | pcm | browser
    let dictating = false;
    let pausedResumable = false;
    let sessionSeq = 0;
    let chunkRev = 0;
    let inFlightChunks = 0;
    let totalAudioSec = 0;
    let totalCostUsd = 0;
    let pauseResumeCount = 0;
    let firstPartialMs = null;
    let editedBeforeCta = false;
    let lastFinalizedTranscript = "";
    let dictTracer = null;
    let dictAudioReady = false;
    let dictErrorShown = false;

    let dictTimerId = null;
    let dictFallbackId = null;
    let dictHideId = null;
    let dictMaxId = null;
    let dictRestartId = null;

    // Live PCM state
    let mediaStream = null;
    let audioCtx = null;
    let sourceNode = null;
    let procNode = null;
    let activePcmChunks = [];
    let activePcmSamples = 0;
    let activeSampleRate = 16000;
    let chunkHasSpeech = false;
    let pendingFinalValidate = false;

    // Browser SpeechRecognition fallback state
    let rec = null;
    let speechRestartCount = 0;
    let baseTextFallback = "";

    function getLangOpt() {
      if (VR && typeof VR.getDictationLangOption === "function") {
        return VR.getDictationLangOption(dictLang);
      }
      return { id: "auto", label: "Auto · Darija/FR", speechLang: "ar-MA" };
    }

    function syncLangPills() {
      langPills.forEach((pill) => {
        const active = pill.getAttribute("data-dictate-lang") === dictLang;
        pill.setAttribute("aria-checked", active ? "true" : "false");
      });
    }
    syncLangPills();

    function sendTelemetry(ctaAction = null) {
      try {
        const snap = txBuf ? txBuf.getSnapshot() : { segmentCount: 0 };
        fetch("/api/agent/dictate/telemetry", {
          method: "POST",
          credentials: "same-origin",
          headers: authHeaders(true),
          body: JSON.stringify({
            first_partial_ms: firstPartialMs,
            segment_count: snap.segmentCount || 0,
            pause_resume_count: pauseResumeCount,
            edit_before_cta: editedBeforeCta,
            cta_action: ctaAction,
            total_audio_s: Number(totalAudioSec.toFixed(2)),
            est_cost_usd: Number(totalCostUsd.toFixed(6)),
            mode: engineMode === "browser" ? "browser_sr" : "pcm_wav",
          }),
        }).catch(() => {});
      } catch {}
    }

    function clearDictTimers() {
      if (dictTimerId) { clearInterval(dictTimerId); dictTimerId = null; }
      if (dictFallbackId) { clearTimeout(dictFallbackId); dictFallbackId = null; }
      if (dictHideId) { clearTimeout(dictHideId); dictHideId = null; }
      if (dictMaxId) { clearTimeout(dictMaxId); dictMaxId = null; }
      if (dictRestartId) { clearTimeout(dictRestartId); dictRestartId = null; }
    }

    function resetMeterBars() {
      if (!meterEl) return;
      meterEl.querySelectorAll("span").forEach((bar) => { bar.style.height = "5px"; });
    }

    function updateMeterBars(rms) {
      if (!meterEl) return;
      const level = Math.min(1, Number(rms || 0) * 6.0);
      meterEl.querySelectorAll("span").forEach((bar, idx) => {
        const scale = idx === 1 ? 1.0 : 0.7;
        bar.style.height = `${Math.round(5 + level * 12 * scale)}px`;
      });
    }

    function renderLiveTranscriptDom() {
      if (!liveTextBox || !committedEl || !interimEl) return;
      const snap = txBuf ? txBuf.getSnapshot() : { committed: [], interim: "", fullText: "" };
      const hasAny = snap.committed.length > 0 || Boolean(snap.interim);
      liveTextBox.classList.toggle("hidden", !hasAny && !dictating && !pausedResumable);
      committedEl.innerHTML = "";
      snap.committed.forEach((seg, idx) => {
        const span = document.createElement("span");
        span.className = "ms-dictate-seg";
        span.dir = "auto";
        span.textContent = (idx > 0 ? " " : "") + seg;
        committedEl.appendChild(span);
      });
      interimEl.dir = "auto";
      interimEl.textContent = snap.interim
        ? snap.interim
        : (inFlightChunks > 0 ? "…" : (dictating && !snap.committed.length ? "Parlez maintenant…" : ""));
      if (hasAny) {
        liveTextBox.scrollTop = liveTextBox.scrollHeight;
      }
      if (txBuf) {
        input.value = snap.fullText;
        localStorage.setItem(draftKey, input.value);
        autoGrowInput();
      }
    }

    function hideCountdown() {
      if (countdownEl) {
        countdownEl.classList.add("hidden");
        countdownEl.textContent = "";
      }
    }

    function showCountdown(remainingMs) {
      if (!countdownEl) return;
      const sec = Math.max(0.1, remainingMs / 1000).toFixed(1);
      countdownEl.textContent = `Pause auto dans ${sec}s — parlez pour continuer`;
      countdownEl.classList.remove("hidden");
    }

    function hideCtaBar() {
      if (ctaBarEl) {
        ctaBarEl.classList.add("hidden");
        ctaBarEl.innerHTML = "";
      }
    }

    function executeCta(cta) {
      sendTelemetry(cta.id || cta.kind);
      hideCtaBar();
      if (cta.kind === "edit_transcript") {
        input.focus();
        return;
      }
      if (cta.kind === "open_route" && cta.route) {
        window.location.href = cta.route;
        return;
      }
      if ((cta.kind === "ask_agent" || cta.kind === "confirm_action_prompt") && cta.prompt_text) {
        sendMessage(cta.prompt_text);
      }
    }

    function renderCtaBar(res) {
      if (!ctaBarEl) return;
      const ctas = Array.isArray(res?.ctas) ? res.ctas.slice(0, 2) : [];
      if (!ctas.length) {
        hideCtaBar();
        return;
      }
      ctaBarEl.innerHTML = "";
      const head = document.createElement("div");
      head.className = "ms-dictate-ctas-head";
      head.innerHTML = `<span>${res.status === "ambiguous" ? "Vérification recommandée" : "Confirmer l'action détectée"}</span>`;
      const dismissBtn = document.createElement("button");
      dismissBtn.type = "button";
      dismissBtn.textContent = "✕";
      dismissBtn.style.cssText = "background:none;border:none;color:inherit;opacity:0.65;cursor:pointer;font-size:12px;";
      dismissBtn.setAttribute("aria-label", "Fermer les suggestions");
      dismissBtn.addEventListener("click", () => {
        sendTelemetry("dismiss_ctas");
        hideCtaBar();
      });
      head.appendChild(dismissBtn);
      ctaBarEl.appendChild(head);

      if (res.status === "ambiguous" && res.ambiguity_reason) {
        const warn = document.createElement("div");
        warn.className = "ms-dictate-ctas-warn";
        warn.textContent = res.ambiguity_reason;
        ctaBarEl.appendChild(warn);
      }

      const grid = document.createElement("div");
      grid.className = "ms-dictate-ctas-grid";
      ctas.forEach((cta, idx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `ms-dictate-cta-btn${idx === 0 ? " is-primary" : ""}`;
        const label = document.createElement("span");
        label.className = "ms-dictate-cta-label";
        label.textContent = cta.label || "Continuer";
        btn.appendChild(label);
        if (cta.sublabel) {
          const sub = document.createElement("span");
          sub.className = "ms-dictate-cta-sub";
          sub.textContent = cta.sublabel;
          btn.appendChild(sub);
        }
        if (Array.isArray(cta.slots_echo) && cta.slots_echo.length) {
          const chips = document.createElement("div");
          chips.className = "ms-dictate-cta-chips";
          cta.slots_echo.forEach((s) => {
            const c = document.createElement("span");
            c.className = "ms-dictate-cta-chip";
            c.textContent = s;
            chips.appendChild(c);
          });
          btn.appendChild(chips);
        }
        btn.addEventListener("click", () => executeCta(cta));
        grid.appendChild(btn);
      });
      ctaBarEl.appendChild(grid);
      ctaBarEl.classList.remove("hidden");
    }

    async function fetchAndShowTranscriptCtas(finalText) {
      const clean = String(finalText || "").trim();
      if (!clean) {
        hideCtaBar();
        return;
      }
      lastFinalizedTranscript = clean;
      editedBeforeCta = false;
      fsm.transition("confirming_ctas");
      try {
        const res = await fetch("/api/agent/dictate/proposals", {
          method: "POST",
          credentials: "same-origin",
          headers: authHeaders(true),
          body: JSON.stringify({
            transcript: clean,
            portal_id: typeof portalId === "number" ? portalId : (parseInt(portalId, 10) || null),
            page_ctx: window.location.pathname,
            lang: dictLang,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (data && data.ok) {
          renderCtaBar(data);
        }
      } catch {}
    }

    function releaseMediaResources() {
      resetMeterBars();
      if (procNode) {
        try { procNode.disconnect(); } catch {}
        procNode.onaudioprocess = null;
        procNode = null;
      }
      if (sourceNode) {
        try { sourceNode.disconnect(); } catch {}
        sourceNode = null;
      }
      if (mediaStream) {
        try { mediaStream.getTracks().forEach((t) => t.stop()); } catch {}
        mediaStream = null;
      }
      if (audioCtx) {
        try { audioCtx.close(); } catch {}
        audioCtx = null;
      }
    }

    function showDictStage(evName, opts = {}) {
      if (!VR || typeof VR.updateStageUi !== "function") return;
      if (window.BergagLiveVoice && window.BergagLiveVoice.isCallActive && window.BergagLiveVoice.isCallActive()) return;
      const opt = getLangOpt();
      const st = VR.evaluateDictationPhase(evName, {
        fallbackConfirmed: Boolean(opts.fallbackConfirmed),
        langLabel: opt.label,
      });
      VR.updateStageUi({
        visible: true,
        owner: "dictation",
        phase: st.phase,
        label: opts.label || st.label,
        detail: opts.detail !== undefined ? opts.detail : st.detail,
        elapsedMs: dictTracer ? dictTracer.elapsedMs() : 0,
        hideTimer: Boolean(opts.hideTimer),
      });
      if (resumeBtn) resumeBtn.classList.toggle("hidden", !pausedResumable);
      if (stopBtn) stopBtn.textContent = "Valider";
    }

    function setDictateState(on) {
      dictating = on;
      dictateBtn.setAttribute("aria-pressed", on ? "true" : "false");
      dictateBtn.title = on ? "Valider la dictée" : `Dictée vocale en direct (${getLangOpt().label})`;
    }
    setDictateState(false);

    function finishDictationUi({ keepErrorMs = 0 } = {}) {
      clearDictTimers();
      releaseMediaResources();
      hideCountdown();
      setDictateState(false);
      pausedResumable = false;
      pendingFinalValidate = false;
      engineMode = "idle";
      dictAudioReady = false;
      if (resumeBtn) resumeBtn.classList.add("hidden");
      if (dictTracer) {
        window.__BERGAG_VOICE_WATERFALL__ = dictTracer.snapshot();
      }
      if (!VR || typeof VR.updateStageUi !== "function") return;
      if (keepErrorMs > 0) {
        dictHideId = setTimeout(() => {
          const stageEl = document.getElementById("bergag-agent-voice-stage");
          if (stageEl && stageEl.dataset.owner === "dictation") {
            VR.updateStageUi({ visible: false });
          }
        }, keepErrorMs);
      } else {
        const stageEl = document.getElementById("bergag-agent-voice-stage");
        if (stageEl && stageEl.dataset.owner === "dictation") {
          VR.updateStageUi({ visible: false });
        }
      }
    }

    function mergeActivePcm() {
      if (!activePcmSamples) return new Float32Array(0);
      const out = new Float32Array(activePcmSamples);
      let off = 0;
      for (const ch of activePcmChunks) {
        out.set(ch, off);
        off += ch.length;
      }
      activePcmChunks = [];
      activePcmSamples = 0;
      chunkHasSpeech = false;
      return out;
    }

    async function flushPcmSegment(mySeq, { isFinalFlush = false } = {}) {
      const rawPcm = mergeActivePcm();
      if (rawPcm.length < Math.round(activeSampleRate * 0.25)) {
        if (isFinalFlush && inFlightChunks === 0) {
          completeValidation(mySeq);
        }
        return;
      }
      const myRev = ++chunkRev;
      const wavBuf = VR.encodePcm16Wav(rawPcm, activeSampleRate, TARGET_RATE);
      const durSec = rawPcm.length / activeSampleRate;
      totalAudioSec += durSec;
      inFlightChunks += 1;
      renderLiveTranscriptDom();

      const fd = new FormData();
      fd.append("audio", new Blob([wavBuf], { type: "audio/wav" }), `seg-${myRev}.wav`);
      fd.append("lang", dictLang);

      try {
        const res = await fetch("/api/agent/dictate", {
          method: "POST",
          credentials: "same-origin",
          headers: authHeaders(false),
          body: fd,
        });
        const data = await res.json().catch(() => ({}));
        if (mySeq !== sessionSeq) return;
        if (!res.ok || !data.ok) {
          if (res.status === 503 || data.code === "no_key" || data.code === "quota") {
            finishDictationUi();
            if (SpeechRec) startBrowserFallback(data.detail || "Mode navigateur actif.");
            return;
          }
          return;
        }
        if (data.cost_usd) totalCostUsd += Number(data.cost_usd) || 0;
        const txt = String(data.text || "").trim();
        if (txt && txBuf) {
          if (firstPartialMs === null && dictTracer) {
            firstPartialMs = dictTracer.mark("first_transcript");
          }
          txBuf.commitSegment(txt, myRev);
        }
      } catch {
        // Keep dictation running on transient single-chunk error
      } finally {
        inFlightChunks = Math.max(0, inFlightChunks - 1);
        if (mySeq === sessionSeq) {
          renderLiveTranscriptDom();
          if (pendingFinalValidate && inFlightChunks === 0) {
            completeValidation(mySeq);
          }
        }
      }
    }

    function completeValidation(mySeq) {
      if (mySeq !== sessionSeq) return;
      const snap = txBuf ? txBuf.getSnapshot() : { fullText: input.value.trim() };
      const finalTxt = String(snap.fullText || input.value || "").trim();
      fsm.transition("finalized");
      finishDictationUi();
      if (!finalTxt) {
        showDictStage("error", {
          label: "Aucune parole détectée",
          detail: "Parlez un peu plus près du micro puis réessayez.",
          hideTimer: true,
        });
        finishDictationUi({ keepErrorMs: 2600 });
        return;
      }
      if (!isStreaming) setMoustasharState("is-listening");
      input.focus();
      fetchAndShowTranscriptCtas(finalTxt);
    }

    function enterPausedResumable() {
      if (!dictating) return;
      if (engineMode === "pcm" && chunkHasSpeech && activePcmSamples > 0) {
        flushPcmSegment(sessionSeq, { isFinalFlush: false });
      }
      clearDictTimers();
      releaseMediaResources();
      hideCountdown();
      setDictateState(false);
      pausedResumable = true;
      fsm.transition("paused_resumable");
      showDictStage("paused_resumable");
      renderLiveTranscriptDom();
    }

    function cancelActiveDictation() {
      sessionSeq += 1;
      pendingFinalValidate = false;
      fsm.transition("cancelled");
      if (rec) {
        try { rec.abort(); } catch {}
        rec = null;
      }
      if (txBuf) {
        input.value = txBuf.getSnapshot().baseText;
        localStorage.setItem(draftKey, input.value);
        autoGrowInput();
      }
      activePcmChunks = [];
      activePcmSamples = 0;
      inFlightChunks = 0;
      hideCtaBar();
      sendTelemetry("cancelled");
      finishDictationUi();
    }

    function validateAndFinalize() {
      if (engineMode === "browser" && rec) {
        dictating = false;
        try { rec.stop(); } catch {}
        rec = null;
        completeValidation(sessionSeq);
        return;
      }
      if (pausedResumable) {
        completeValidation(sessionSeq);
        return;
      }
      if (engineMode === "pcm" && (dictating || inFlightChunks > 0)) {
        pendingFinalValidate = true;
        setDictateState(false);
        hideCountdown();
        clearDictTimers();
        if (chunkHasSpeech && activePcmSamples > 0) {
          flushPcmSegment(sessionSeq, { isFinalFlush: true });
        }
        releaseMediaResources();
        if (inFlightChunks === 0) {
          completeValidation(sessionSeq);
        } else {
          showDictStage("transcribing");
        }
      }
    }

    async function startLivePcmDictation({ isResume = false } = {}) {
      const mySeq = ++sessionSeq;
      clearDictTimers();
      releaseMediaResources();
      hideCountdown();
      hideCtaBar();
      engineMode = "pcm";
      pausedResumable = false;
      pendingFinalValidate = false;
      dictAudioReady = false;
      dictErrorShown = false;
      activePcmChunks = [];
      activePcmSamples = 0;
      chunkHasSpeech = false;
      if (preRoll) preRoll.clear();
      if (vad) vad.reset({ keepNoiseFloor: isResume });

      if (!isResume) {
        chunkRev = 0;
        inFlightChunks = 0;
        totalAudioSec = 0;
        totalCostUsd = 0;
        pauseResumeCount = 0;
        firstPartialMs = null;
        dictTracer = VR ? VR.createWaterfallTracer("dictation") : null;
        if (txBuf) txBuf.reset(input.value ? input.value.replace(/\s+$/, "") : "");
      } else {
        pauseResumeCount += 1;
        if (dictTracer) dictTracer.mark("resume");
      }

      fsm.transition("arming");
      setDictateState(true);
      showDictStage("click");
      renderLiveTranscriptDom();

      let stream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });
      } catch (err) {
        if (mySeq !== sessionSeq) return;
        const info = VR ? VR.classifyMicError(err) : { message: "Accès au microphone refusé." };
        showDictStage("error", { label: "Dictée indisponible", detail: info.message, hideTimer: true });
        finishDictationUi({ keepErrorMs: 3800 });
        return;
      }

      if (mySeq !== sessionSeq || !dictating) {
        try { stream.getTracks().forEach((t) => t.stop()); } catch {}
        return;
      }
      mediaStream = stream;

      try {
        const AudioCtor = window.AudioContext || window.webkitAudioContext;
        audioCtx = new AudioCtor();
        if (audioCtx.state === "suspended") await audioCtx.resume().catch(() => {});
        activeSampleRate = audioCtx.sampleRate || 48000;
        sourceNode = audioCtx.createMediaStreamSource(stream);
        procNode = audioCtx.createScriptProcessor(4096, 1, 1);
      } catch {
        releaseMediaResources();
        if (SpeechRec) {
          startBrowserFallback();
          return;
        }
        showDictStage("error", { label: "Audio indisponible", detail: "Votre navigateur ne supporte pas la capture en direct.", hideTimer: true });
        finishDictationUi({ keepErrorMs: 3600 });
        return;
      }

      procNode.onaudioprocess = (ev) => {
        if (!dictating || mySeq !== sessionSeq) return;
        const ch = ev.inputBuffer.getChannelData(0);
        const copy = new Float32Array(ch.length);
        copy.set(ch);
        let sumSq = 0;
        for (let i = 0; i < copy.length; i++) sumSq += copy[i] * copy[i];
        const rms = Math.sqrt(sumSq / copy.length);
        updateMeterBars(rms);

        const now = performance.now();
        const st = vad ? vad.push(rms, now) : { speaking: rms > 0.014, event: "none", inCountdown: false, remainingCountdownMs: 0 };

        if (preRoll && !chunkHasSpeech && !st.speaking) {
          preRoll.push(copy, activeSampleRate);
        } else {
          if (preRoll && preRoll.sizeChunks() > 0) {
            for (const p of preRoll.drain()) {
              activePcmChunks.push(p.samples);
              activePcmSamples += p.samples.length;
            }
          }
          activePcmChunks.push(copy);
          activePcmSamples += copy.length;
          if (st.speaking) chunkHasSpeech = true;
        }

        if (st.event === "speech_resumed") {
          hideCountdown();
          fsm.transition("speech");
          showDictStage("recording");
        } else if (st.event === "speech_start") {
          hideCountdown();
          fsm.transition("speech");
        } else if (st.event === "micro_pause" || st.event === "max_segment") {
          if (vad) vad.markFlushed(now);
          if (chunkHasSpeech) {
            flushPcmSegment(mySeq, { isFinalFlush: false });
          }
        } else if (st.event === "pause_countdown") {
          fsm.transition("pause_countdown");
          showDictStage("pause_countdown");
          showCountdown(st.remainingCountdownMs);
        } else if (st.inCountdown) {
          showCountdown(st.remainingCountdownMs);
        } else if (st.event === "auto_pause") {
          enterPausedResumable();
        }
      };

      sourceNode.connect(procNode);
      procNode.connect(audioCtx.destination);

      dictAudioReady = true;
      fsm.transition("listening");
      if (dictTracer) {
        dictTracer.mark("audiostart");
        window.__BERGAG_VOICE_WATERFALL__ = dictTracer.snapshot();
      }
      showDictStage("recording");
      renderLiveTranscriptDom();

      dictTimerId = setInterval(() => {
        if (!dictating || mySeq !== sessionSeq) return;
        const stEl = document.getElementById("bergag-agent-voice-stage-timer");
        if (stEl && VR && dictTracer) stEl.textContent = VR.formatElapsedSec(dictTracer.elapsedMs());
      }, 250);

      dictMaxId = setTimeout(() => {
        if (dictating && mySeq === sessionSeq) enterPausedResumable();
      }, MAX_SESSION_MS);
    }

    function markBrowserReady(source, fallbackConfirmed = false) {
      if (dictAudioReady || !dictating) return;
      dictAudioReady = true;
      if (dictFallbackId) { clearTimeout(dictFallbackId); dictFallbackId = null; }
      if (dictTracer) {
        dictTracer.mark(fallbackConfirmed ? "audiostart_fallback" : source);
        window.__BERGAG_VOICE_WATERFALL__ = dictTracer.snapshot();
      }
      showDictStage(fallbackConfirmed ? "start" : "audiostart", {
        fallbackConfirmed,
        detail: `${getLangOpt().label} · Continu (navigateur)`,
      });
    }

    function spawnSpeechInstance(mySeq) {
      if (!SpeechRec || !dictating || mySeq !== sessionSeq) return;
      const instance = new SpeechRec();
      rec = instance;
      instance.lang = getLangOpt().speechLang;
      instance.interimResults = true;
      instance.continuous = true;
      instance.maxAlternatives = 1;
      let instanceHadFatal = false;
      let instanceLastError = "";

      instance.onstart = () => {
        if (mySeq !== sessionSeq) return;
        if (dictTracer) dictTracer.mark("onstart");
        if (!dictAudioReady) {
          showDictStage("start");
          dictFallbackId = setTimeout(() => {
            if (mySeq === sessionSeq) markBrowserReady("audiostart_fallback", true);
          }, 850);
        }
      };
      instance.onaudiostart = () => {
        if (mySeq === sessionSeq) markBrowserReady("onaudiostart", false);
      };
      instance.onspeechstart = () => {
        if (mySeq !== sessionSeq) return;
        if (!dictAudioReady) markBrowserReady("onspeechstart", false);
        showDictStage("speechstart", { detail: `${getLangOpt().label} · Transcription continue` });
      };
      instance.onresult = (ev) => {
        if (mySeq !== sessionSeq) return;
        if (firstPartialMs === null && dictTracer) firstPartialMs = dictTracer.mark("first_transcript");
        let interim = "";
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          const seg = ev.results[i][0]?.transcript || "";
          if (ev.results[i].isFinal && txBuf) {
            txBuf.commitSegment(seg, ++chunkRev);
          } else {
            interim += seg;
          }
        }
        if (txBuf) txBuf.setInterim(interim, chunkRev);
        else input.value = (baseTextFallback + " " + interim).trim().slice(0, 2000);
        renderLiveTranscriptDom();
      };
      instance.onerror = (ev) => {
        if (mySeq !== sessionSeq) return;
        const code = String(ev?.error || "").toLowerCase();
        instanceLastError = code;
        if (code === "no-speech") return;
        if (code === "aborted" && !dictating) return;
        instanceHadFatal = true;
        dictErrorShown = true;
        const info = VR ? VR.classifyMicError(ev) : { message: "Erreur microphone." };
        showDictStage("error", { label: "Dictée interrompue", detail: info.message, hideTimer: true });
        finishDictationUi({ keepErrorMs: 3600 });
      };
      instance.onend = () => {
        if (mySeq !== sessionSeq || instanceHadFatal || dictErrorShown) return;
        const shouldRestart = VR
          ? VR.shouldRestartSpeechRecognition({
              dictating,
              errorCode: instanceLastError,
              restartCount: speechRestartCount,
              maxRestarts: MAX_SPEECH_RESTARTS,
            })
          : dictating && speechRestartCount < MAX_SPEECH_RESTARTS;
        if (shouldRestart) {
          speechRestartCount += 1;
          dictRestartId = setTimeout(() => {
            if (dictating && mySeq === sessionSeq) spawnSpeechInstance(mySeq);
          }, 150);
        } else if (!pausedResumable) {
          completeValidation(mySeq);
        }
      };
      try {
        instance.start();
      } catch (err) {
        if (mySeq !== sessionSeq) return;
        const info = VR ? VR.classifyMicError(err) : { message: "Impossible de démarrer la dictée." };
        showDictStage("error", { label: "Dictée indisponible", detail: info.message, hideTimer: true });
        finishDictationUi({ keepErrorMs: 3600 });
      }
    }

    function startBrowserFallback(hintDetail = "") {
      if (!SpeechRec) return;
      const mySeq = ++sessionSeq;
      clearDictTimers();
      releaseMediaResources();
      engineMode = "browser";
      pausedResumable = false;
      dictAudioReady = false;
      dictErrorShown = false;
      speechRestartCount = 0;
      baseTextFallback = input.value ? input.value.replace(/\s+$/, "") : "";
      if (txBuf) txBuf.reset(baseTextFallback);
      dictTracer = VR ? VR.createWaterfallTracer("dictation") : null;
      setDictateState(true);
      showDictStage("click", hintDetail ? { detail: hintDetail } : undefined);
      renderLiveTranscriptDom();
      spawnSpeechInstance(mySeq);
    }

    // Track if user edits the transcript before clicking one of the 2 CTAs
    input.addEventListener("input", () => {
      if (lastFinalizedTranscript && input.value.trim() !== lastFinalizedTranscript) {
        editedBeforeCta = true;
      }
    });

    langPills.forEach((pill) => {
      pill.addEventListener("click", () => {
        const next = pill.getAttribute("data-dictate-lang") || "auto";
        dictLang = VR ? VR.normalizeDictationLang(next) : next;
        localStorage.setItem(LANG_KEY, dictLang);
        syncLangPills();
        if (dictating && engineMode === "pcm") {
          showDictStage("recording");
        } else if (dictating && engineMode === "browser" && rec) {
          const mySeq = ++sessionSeq;
          try { rec.abort(); } catch {}
          speechRestartCount = 0;
          dictAudioReady = false;
          spawnSpeechInstance(mySeq);
        } else {
          setDictateState(false);
        }
      });
    });

    resumeBtn?.addEventListener("click", () => {
      if (canLivePcm) startLivePcmDictation({ isResume: true });
      else if (SpeechRec) startBrowserFallback();
    });
    stopBtn?.addEventListener("click", () => validateAndFinalize());
    cancelBtn?.addEventListener("click", () => cancelActiveDictation());

    dictateBtn.addEventListener("click", () => {
      if (isLiveVoiceActive()) {
        showDictStage("error", {
          label: "Appel vocal en cours",
          detail: "Terminez l'appel vocal avant d'utiliser la dictée.",
          hideTimer: true,
        });
        finishDictationUi({ keepErrorMs: 2600 });
        return;
      }
      if (dictating || pausedResumable) {
        validateAndFinalize();
        return;
      }
      if (canLivePcm) {
        startLivePcmDictation({ isResume: false });
      } else if (SpeechRec) {
        startBrowserFallback();
      }
    });

    // End-of-conversation verified recap + 2 grounded next-step CTAs
    summaryBtn?.addEventListener("click", async () => {
      if (summaryBtn.disabled) return;
      const tid = threadId;
      if (!tid) {
        appendAssistantInfoCard("Aucune conversation active à résumer.");
        return;
      }
      summaryBtn.disabled = true;
      try {
        const res = await fetch(`/api/agent/threads/${tid}/summary`, {
          method: "POST",
          credentials: "same-origin",
          headers: authHeaders(true),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          return;
        }
        const card = document.createElement("div");
        card.className = "ms-summary-card";
        const title = document.createElement("div");
        title.className = "text-xs font-bold";
        title.textContent = "Résumé de l'échange";
        card.appendChild(title);

        const recap = document.createElement("p");
        recap.className = "text-xs leading-relaxed";
        recap.dir = "auto";
        recap.textContent = data.recap || "";
        card.appendChild(recap);

        if (Array.isArray(data.checked) && data.checked.length) {
          const ul = document.createElement("ul");
          ul.className = "text-[11px] opacity-85 list-disc pl-4 space-y-0.5";
          data.checked.forEach((item) => {
            const li = document.createElement("li");
            li.textContent = item;
            ul.appendChild(li);
          });
          card.appendChild(ul);
        }

        const ctas = Array.isArray(data.ctas) ? data.ctas.slice(0, 2) : [];
        if (ctas.length) {
          const grid = document.createElement("div");
          grid.className = "ms-dictate-ctas-grid";
          ctas.forEach((cta, idx) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = `ms-dictate-cta-btn${idx === 0 ? " is-primary" : ""}`;
            const l = document.createElement("span");
            l.className = "ms-dictate-cta-label";
            l.textContent = cta.label || "Ouvrir";
            btn.appendChild(l);
            if (cta.sublabel) {
              const s = document.createElement("span");
              s.className = "ms-dictate-cta-sub";
              s.textContent = cta.sublabel;
              btn.appendChild(s);
            }
            btn.addEventListener("click", () => executeCta(cta));
            grid.appendChild(btn);
          });
          card.appendChild(grid);
        }
        msgContainer.appendChild(card);
        scrollToBottom(true);
      } finally {
        summaryBtn.disabled = false;
      }
    });

    function appendAssistantInfoCard(msg) {
      const div = document.createElement("div");
      div.className = "text-xs px-3 py-2 rounded-xl my-2";
      div.style.cssText = "background: var(--chat-elevated); color: var(--chat-muted);";
      div.textContent = msg;
      msgContainer.appendChild(div);
      scrollToBottom(true);
    }

    stopDictationCtrl = {
      stop: validateAndFinalize,
      cancel: cancelActiveDictation,
      isActive: () => dictating || pausedResumable || inFlightChunks > 0,
    };
    window.BergagAgentDictation = stopDictationCtrl;
  })();

  function isNearBottom() {
    return msgContainer.scrollHeight - msgContainer.scrollTop - msgContainer.clientHeight < 90;
  }

  function scrollToBottom(force = false) {
    if (force || isNearBottom()) {
      msgContainer.scrollTop = msgContainer.scrollHeight;
      if (scrollBtn) scrollBtn.classList.add("hidden");
    } else if (scrollBtn) {
      scrollBtn.classList.remove("hidden");
    }
  }

  function formatTime(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleTimeString("fr-FR", {
        hour: "2-digit",
        minute: "2-digit",
        timeZone: "Africa/Casablanca",
      });
    } catch {
      return "";
    }
  }

  function getPageContextMeta() {
    const path = String(location.pathname || "/");
    const vm = getOfferPageVm();
    const srcType = String(vm?.tender?.source_type || currentAnalysisCta?.source_type || "").toLowerCase();
    if (path.startsWith("/documents")) return { kind: "documents", isBdc: false, isAo: false };
    if (path.startsWith("/pipeline")) return { kind: "pipeline", isBdc: false, isAo: false };
    if (/^\/dossier\/\d+\/preparer/i.test(path)) return { kind: "preparation", isBdc: srcType === "bdc", isAo: srcType === "ao" };
    if (path.startsWith("/radar")) return { kind: "radar", isBdc: false, isAo: false };
    if (path.startsWith("/tuner") || path.startsWith("/admin/profil-entreprise") || path.startsWith("/admin/company-profile")) return { kind: "settings", isBdc: false, isAo: false };
    if (portalId) {
      const isBdc = srcType === "bdc" || path.startsWith("/avis/");
      const isAo = srcType === "ao" || path.startsWith("/ao/");
      return { kind: isAo ? "ao" : (isBdc ? "bdc" : "offer"), isBdc, isAo };
    }
    return { kind: "home", isBdc: false, isAo: false };
  }

  function getStarterCardsForContext() {
    const meta = getPageContextMeta();
    if (meta.kind === "documents") {
      return {
        heading: "Posez une question sur votre Coffre Documents",
        sub: "Validités réelles, alertes d'expiration, renouvellements officiels et préparation AO/BDC.",
        cards: [
          { title: "Expirations à venir", desc: "Pièces expirées ou sous 90j", prompt: "Quels documents dans mon coffre sont expirés ou expirent bientôt ?" },
          { title: "Date d'expiration CNSS", desc: "Vérifier mon attestation CNSS", prompt: "Quand expire mon attestation CNSS et est-elle vérifiée ?" },
          { title: "Renouveler Barid eSign", desc: "Étapes & lien officiel", prompt: "Comment renouveler mon certificat de signature électronique (Barid eSign ou autre prestataire agréé) ?" },
          { title: "Score de préparation", desc: "Synthèse & files prioritaires", prompt: "Quel est mon indice de préparation documentaire et quelles sont les priorités ?" },
          { title: "Mettre à jour DGI / RC", desc: "Aller au bon dossier", prompt: "Je veux mettre à jour mon attestation fiscale DGI — ouvre le bon dossier." },
          { title: "Pièces par secteur", desc: "BTP, ONSSA, IT, Santé…", prompt: "Quelles pièces obligatoires manquent pour les secteurs de mon entreprise ?" },
        ],
      };
    }
    if (meta.kind === "ao") {
      return {
        heading: "Posez une question sur cet appel d'offres",
        sub: "Caution provisoire, RC/CPS, critères Art. 43–44, seuils OAB et Coffre Documents.",
        cards: [
          { title: "Caution & exigences RC", desc: "Garantie provisoire & pièces", prompt: "Quel est le montant du cautionnement provisoire et les exigences clés du RC ?" },
          { title: "Risques éliminatoires", desc: "Clauses & références requises", prompt: "Quels sont les risques éliminatoires et les pièces exigées dans cet AO ?" },
          { title: "Critères d'évaluation", desc: "Mieux-disante (Art. 43–44)", prompt: "Quels sont les critères d'évaluation et la pondération technique/financière ?" },
          { title: "Seuils OAB & prix", desc: "-25% / -20% & estimation", prompt: "Analyse l'estimation, le risque OAB et la stratégie de prix pour cet AO." },
          { title: "Coffre Documents (AO)", desc: "Ma conformité actuelle", prompt: "Mon Coffre Documents est-il prêt pour déposer une offre sur cet AO ?" },
          { title: "Délais & visite", desc: "Clôture, exécution & lieux", prompt: "Quelles sont les dates clés (clôture, visite des lieux, délai d'exécution) ?" },
        ],
      };
    }
    if (meta.kind === "bdc") {
      return {
        heading: "Posez une question sur ce bon de commande",
        sub: "Bordereau, plafond Art. 91 (500k MAD TTC/an), prix attribués et devis.",
        cards: [
          { title: "Quantités & bordereau", desc: "Lister les lignes et totaux", prompt: "Résume les quantités exactes du bordereau ligne par ligne." },
          { title: "Plafond Art. 91", desc: "500k DH TTC/an & règles BDC", prompt: "Vérifie le plafond Art. 91 et la conformité réglementaire de ce BDC." },
          { title: "Prix équilibré", desc: "Comparables & marge cible", prompt: "Quel prix équilibré et quelle marge recommandez-vous ?" },
          { title: "Pièces & risques", desc: "Exigences & délais courts", prompt: "Quelles pièces et risques bloquants vérifier pour ce BDC ?" },
          { title: "Concurrence", desc: "Acheteur & prix attribués", prompt: "Qui gagne habituellement ce type de BDC chez cet acheteur ?" },
          { title: "Mon Coffre Documents", desc: "Vérifier CNSS / DGI / e-sign", prompt: "Mes documents administratifs (CNSS, DGI, e-sign) sont-ils à jour pour ce BDC ?" },
        ],
      };
    }
    if (meta.kind === "preparation") {
      return {
        heading: "Préparez et sécurisez votre dossier",
        sub: "Matrice documentaire, chiffrage BPDE, Pack Administratif AO et exports.",
        cards: [
          { title: "Pièces bloquantes", desc: "Avant dépôt de l'offre", prompt: "Quelles pièces obligatoires manquent ou bloquent encore mon dépôt ?" },
          { title: "Contrôler mon chiffrage", desc: "Marges, TVA & seuils", prompt: "Vérifie mon chiffrage actuel, les marges et les risques de prix." },
          { title: "Fichiers à déposer", desc: "Checklist finale & signatures", prompt: "Liste tous les fichiers à déposer et les signatures électroniques requises." },
          { title: "Déclaration sur l'honneur", desc: "Mentions Art. 29", prompt: "Quelles informations manquent pour finaliser ma Déclaration sur l'honneur ?" },
        ],
      };
    }
    if (meta.kind === "pipeline") {
      return {
        heading: "Pilotez vos dossiers actifs",
        sub: "Priorités, suivi TGR et alertes du Coffre Documents.",
        cards: [
          { title: "Dossier le plus urgent", desc: "Clôtures imminentes", prompt: "Quels dossiers actifs arrivent bientôt à échéance ?" },
          { title: "Coffre vs dossiers", desc: "Blocages documentaires", prompt: "Quel est l'état de mon coffre documentaire et quelles pièces risquent de bloquer mes offres ?" },
          { title: "Attentes TGR", desc: "Résultats à suivre", prompt: "Fais le point sur mes dossiers en attente de résultat TGR." },
          { title: "Mettre à jour CNSS", desc: "Aller au bon dossier", prompt: "Je veux mettre à jour mon attestation CNSS — dirige-moi vers le bon dossier." },
        ],
      };
    }
    if (meta.kind === "radar") {
      return {
        heading: "Analysez les acheteurs & concurrents",
        sub: "Prix attribués, rabais, concurrence et plafond Art. 91.",
        cards: [
          { title: "Qui gagne ici ?", desc: "Parts de marché & rivaux", prompt: "Qui gagne le plus souvent sur cet écran et avec quelle part de marché ?" },
          { title: "Rabais & intensité", desc: "Nombre moyen de devis", prompt: "Quel est le nombre moyen de devis et le rabais typique observé ?" },
          { title: "Plafond Art. 91", desc: "Exposition BDC acheteur", prompt: "Vérifie l'exposition au plafond Art. 91 pour cet acheteur." },
          { title: "Saisonnalité", desc: "Meilleurs mois de publication", prompt: "Quelle est la saisonnalité des publications sur ce segment ou acheteur ?" },
        ],
      };
    }
    if (meta.kind === "settings") {
      return {
        heading: "Paramétrez votre entreprise",
        sub: "Identité Art. 29, secteurs, dossiers automatiques et alertes.",
        cards: [
          { title: "État de mon coffre", desc: "Score & pièces manquantes", prompt: "Quel est le statut de mon coffre documentaire ?" },
          { title: "Mettre à jour CNSS", desc: "Ouvrir le bon dossier", prompt: "Je veux mettre à jour mon attestation CNSS." },
          { title: "Profil légal & secteurs", desc: "Configurer mes dossiers", prompt: "Comment configurer la forme juridique et les secteurs de mon entreprise ?" },
          { title: "Règles Art. 29", desc: "Mentions obligatoires", prompt: "Quelles informations d'entreprise sont obligatoires dans la Déclaration sur l'honneur Art. 29 ?" },
        ],
      };
    }
    return {
      heading: "Posez une question sur les marchés publics",
      sub: "Offres actives, Coffre Documents (CNSS, DGI, e-sign…), Radar ou réglementation marocaine.",
      cards: [
        { title: "Mettre à jour mon CNSS", desc: "Accès direct au bon dossier", prompt: "Je veux mettre à jour mon document CNSS — dirige-moi vers le bon dossier." },
        { title: "Statut de mon coffre", desc: "Expirations & pièces manquantes", prompt: "Quel est l'état de mes documents et quand expire mon CNSS ?" },
        { title: "Trouver des offres", desc: "BDC & AO pour mon profil", prompt: "Quelles offres BDC ou AO ouvertes correspondent à mon profil ?" },
        { title: "Mes dossiers urgents", desc: "Accéder à Mes Dossiers", prompt: "Montre-moi mes dossiers urgents dans le pipeline." },
        { title: "Cadre légal", desc: "Décret 2-22-431 & Art. 91", prompt: "Explique la différence entre AO et BDC (Art. 91) sous le Décret 2-22-431." },
        { title: "Analyser la concurrence", desc: "Ouvrir le Radar prix", prompt: "Ouvre le Radar des prix attribués et de la concurrence." },
      ],
    };
  }

  function destroyEmptyMascot() {
    if (_emptyMascotInst && typeof _emptyMascotInst.destroy === "function") {
      try { _emptyMascotInst.destroy(); } catch {}
    }
    _emptyMascotInst = null;
  }

  function renderEmptyState() {
    if (msgContainer.children.length > 0 && !msgContainer.querySelector("#bergag-agent-empty")) return;
    destroyEmptyMascot();
    msgContainer.innerHTML = "";
    const wrap = document.createElement("div");
    wrap.id = "bergag-agent-empty";
    wrap.className = "py-6 space-y-4";
    const ctxDef = getStarterCardsForContext();
    wrap.innerHTML = `
      <div class="flex items-center gap-3.5 p-3 rounded-2xl border"
           style="background: var(--chat-elevated); border-color: var(--chat-border);">
        <div id="bergag-empty-mascot-host" class="w-[76px] h-[76px] shrink-0 flex items-center justify-center">
          <img src="/static/img/mascot/mascot-med-384.webp"
               alt="Mostachar"
               width="76"
               height="76"
               decoding="async"
               class="w-[76px] h-[76px] object-contain shrink-0 drop-shadow-md">
        </div>
        <div class="min-w-0 space-y-0.5">
          <div class="text-sm font-semibold leading-snug" style="color: var(--chat-text);">${escapeHtml(ctxDef.heading)}</div>
          <div class="text-xs leading-snug" style="color: var(--chat-muted);">${escapeHtml(ctxDef.sub)}</div>
        </div>
      </div>
      <div class="grid grid-cols-2 gap-2">
        ${ctxDef.cards.map((c) => `
          <button type="button" class="agent-starter-card" data-prompt="${escapeHtml(c.prompt)}">
            <div class="text-xs font-semibold" style="color: var(--chat-text);">${escapeHtml(c.title)}</div>
            <div class="text-[11px] mt-0.5 leading-snug" style="color: var(--chat-muted);">${escapeHtml(c.desc)}</div>
          </button>
        `).join("")}
      </div>
    `;
    wrap.querySelectorAll(".agent-starter-card").forEach((btn) => {
      btn.addEventListener("click", () => sendMessage(btn.dataset.prompt));
    });
    msgContainer.appendChild(wrap);
    // Upgrade to full articulated T3 mascot (blink, breathe, gentle head tilt) when script is available
    const host = wrap.querySelector("#bergag-empty-mascot-host");
    if (host && window.MostacharMascot && typeof window.MostacharMascot.mount === "function") {
      try {
        host.innerHTML = "";
        _emptyMascotInst = window.MostacharMascot.mount(host, {
          state: _msCurrentState || "is-idle",
          size: 76,
          ariaLabel: "Mostachar — Conseiller marchés publics",
        });
      } catch {
        _emptyMascotInst = null;
      }
    }
  }

  function clearEmptyState() {
    destroyEmptyMascot();
    const el = msgContainer.querySelector("#bergag-agent-empty");
    if (el) el.remove();
  }

  function updateSourcesUI() {
    const count = allCitations.length;
    if (sourcesToggle) {
      sourcesToggle.disabled = count === 0;
      sourcesToggle.title = count > 0 ? `${count} source(s) citée(s)` : "Aucune source citée";
    }
    if (sourcesBadge) {
      sourcesBadge.textContent = String(count);
      sourcesBadge.classList.toggle("hidden", count === 0);
    }
    if (!sourcesList) return;
    if (!count) {
      sourcesList.innerHTML = `<div style="color: var(--chat-muted);">Aucune source citée pour le moment.</div>`;
      return;
    }
    sourcesList.innerHTML = allCitations
      .slice()
      .reverse()
      .map((c, idx) => `
        <button type="button" data-cit-idx="${count - 1 - idx}"
                class="w-full text-left p-2.5 rounded-xl block"
                style="background: var(--chat-elevated); border: 1px solid var(--chat-border);">
          <div class="flex items-center justify-between gap-2">
            <span class="font-mono text-[11px] font-semibold truncate" style="color: var(--chat-accent);">${escapeHtml(c.page_or_article || c.source_ref || "Source")}</span>
            <span class="text-[10px] font-mono" style="color: var(--chat-muted);">${c.verified ? "Vérifié" : "Indicatif"}</span>
          </div>
          <div class="text-[11px] mt-1 line-clamp-2" style="color: var(--chat-text);">${escapeHtml(c.excerpt_preview || "")}</div>
        </button>
      `)
      .join("");
    sourcesList.querySelectorAll("[data-cit-idx]").forEach((btn) => {
      btn.addEventListener("click", () => openCitationSheet(allCitations[Number(btn.dataset.citIdx)]));
    });
  }

  function openCitationSheet(cit) {
    if (!cit || !citSheet) return;
    citTitle.textContent = cit.page_or_article || cit.source_ref || "Source";
    citBadge.textContent = cit.verified ? "Vérifié" : "Indicatif";
    citBadge.style.background = cit.verified ? "rgba(16,185,129,0.16)" : "rgba(245,158,11,0.16)";
    citBadge.style.color = cit.verified ? "#10b981" : "#f59e0b";
    citRef.textContent = cit.source_ref || "";
    citExcerpt.textContent = cit.excerpt_preview || "Aucun extrait disponible.";
    if (portalId && citDceLink) {
      citDceLink.href = `/avis/${portalId}`;
      citDceLink.classList.remove("hidden");
    } else if (citDceLink) {
      citDceLink.classList.add("hidden");
    }
    const targetId = resolveCitationTargetId(cit);
    if (targetId && citShowInAvis && window.innerWidth < 768) {
      lastCitedTargetId = targetId;
      citShowInAvis.dataset.targetId = targetId;
      citShowInAvis.classList.remove("hidden");
    } else if (citShowInAvis) {
      citShowInAvis.classList.add("hidden");
    }
    citSheet.classList.remove("hidden");
  }

  async function recordOverride(kind, suggestedValue, userChoice, reason = "") {
    try {
      await fetch("/api/agent/overrides", {
        method: "POST",
        credentials: "same-origin",
        headers: authHeaders(true),
        body: JSON.stringify({
          portal_id: portalId,
          override_kind: kind,
          suggested_value: suggestedValue || null,
          user_choice: userChoice || null,
          reason: reason || null,
        }),
      });
    } catch {}
  }

  function appendDecisionSuggestionCard(dec, targetEl = null) {
    if (!dec || !dec.suggest) return;
    if (!targetEl) clearEmptyState();
    const host = targetEl || msgContainer;
    const labelMap = {
      go: "GO · Participer",
      go_with_conditions: "GO sous conditions",
      study: "À étudier",
      no_go: "NO-GO · Écarter",
    };
    const card = document.createElement("div");
    card.className = `agent-decision-card verdict-${escapeHtml(dec.suggest)} space-y-1.5`;
    const reasonsHtml = (dec.reasons || []).slice(0, 3)
      .map((r) => `<li class="text-[11.5px] leading-snug" style="color: var(--chat-muted);">${escapeHtml(r)}</li>`)
      .join("");
    card.innerHTML = `
      <div class="flex items-center justify-between gap-2">
        <span class="text-[11px] font-mono uppercase tracking-wider font-semibold" style="color: var(--chat-muted);">Avis de Mostachar</span>
        <span class="text-[10px] font-mono px-2 py-0.5 rounded-full" style="background: var(--chat-elevated); color: var(--chat-text);">${escapeHtml(dec.confidence || "INDICATIF")}</span>
      </div>
      <div class="text-xs font-bold">${escapeHtml(labelMap[dec.suggest] || dec.verdict_label || dec.suggest)}</div>
      ${reasonsHtml ? `<ul class="list-disc list-inside space-y-0.5">${reasonsHtml}</ul>` : ""}
      <div class="flex items-center gap-2 pt-1">
        <button type="button" data-dismiss class="text-[11px] font-medium px-2 py-0.5 rounded-lg" style="color: var(--chat-muted); border: 1px solid var(--chat-border);">Ignorer</button>
      </div>
    `;
    card.querySelector("[data-dismiss]")?.addEventListener("click", () => {
      recordOverride("decision_suggestion", dec.suggest, "dismissed");
      card.remove();
    });
    host.appendChild(card);
    if (!targetEl) scrollToBottom(true);
  }

  function appendRiskFlags(flags, targetEl = null) {
    if (!Array.isArray(flags) || !flags.length) return;
    if (!targetEl) clearEmptyState();
    const host = targetEl || msgContainer;
    const high = flags.some((f) => f.severity === "high");
    const strip = document.createElement("div");
    strip.className = `agent-risk-strip ${high ? "severity-high" : ""} space-y-1.5`;
    strip.innerHTML = `
      <div class="text-[11px] font-mono uppercase tracking-wider font-semibold" style="color: var(--chat-muted);">Points de vigilance (${flags.length})</div>
      <div class="space-y-1">
        ${flags.map((f) => `
          <div class="text-[11.5px] leading-snug flex items-start justify-between gap-2">
            <span>${escapeHtml(f.label)}</span>
            ${f.anchor_url ? `<a href="${escapeHtml(f.anchor_url)}" class="shrink-0 font-mono text-[10px] underline" style="color: var(--chat-accent);">Voir</a>` : ""}
          </div>
        `).join("")}
      </div>
    `;
    host.appendChild(strip);
    if (!targetEl) scrollToBottom(true);
  }

  function appendEntityCards(cards, targetEl = null) {
    if (!Array.isArray(cards) || !cards.length) return;
    if (!targetEl) clearEmptyState();
    const host = targetEl || msgContainer;
    const wrap = document.createElement("div");
    wrap.className = "space-y-2";
    wrap.innerHTML = cards.map((c) => {
      const metricsHtml = (c.metrics || []).map((m) => `
        <div>
          <div class="text-[10px]" style="color: var(--chat-muted);">${escapeHtml(m.label)}</div>
          <div class="text-xs font-bold font-mono tabular-nums"><bdi dir="ltr">${escapeHtml(m.value)}</bdi></div>
        </div>
      `).join("");
      return `
        <div class="agent-entity-card space-y-1.5">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-semibold truncate">${escapeHtml(c.title || "Référence")}</span>
            <span class="text-[10px] font-mono" style="color: var(--chat-muted);">${escapeHtml(c.confidence || "")}</span>
          </div>
          ${c.subtitle ? `<div class="text-[11px] leading-snug" style="color: var(--chat-muted);">${escapeHtml(c.subtitle)}</div>` : ""}
          ${metricsHtml ? `<div class="flex flex-wrap gap-4 pt-1">${metricsHtml}</div>` : ""}
          ${c.action_url && c.action_label ? `<a href="${escapeHtml(c.action_url)}" class="inline-block text-[11px] font-semibold underline pt-0.5" style="color: var(--chat-accent);">${escapeHtml(c.action_label)}</a>` : ""}
        </div>
      `;
    }).join("");
    host.appendChild(wrap);
    if (!targetEl) scrollToBottom(true);
  }

  // Collapsible bottom CTA bar for analysis insights (Repère prix · Risques · Avis de Mostachar).
  // Hidden by default so answers aren't spammed; auto-hides whenever the user sends a new message.
  const insightsBar = document.getElementById("bergag-agent-insights-bar");
  const insightsToggle = document.getElementById("bergag-agent-insights-toggle");
  const insightsLabel = document.getElementById("bergag-agent-insights-label");
  const insightsChevron = document.getElementById("bergag-agent-insights-chevron");
  const insightsDrawer = document.getElementById("bergag-agent-insights-drawer");

  function hideInsightsDrawer() {
    if (!insightsDrawer) return;
    insightsDrawer.classList.add("hidden");
    insightsToggle?.setAttribute("aria-expanded", "false");
    if (insightsChevron) insightsChevron.style.transform = "";
  }

  function resetInsightsBar() {
    hideInsightsDrawer();
    if (insightsDrawer) insightsDrawer.innerHTML = "";
    insightsBar?.classList.add("hidden");
  }

  function setLatestInsights({ entity_cards = [], risk_flags = [], decision_suggestion = null } = {}) {
    if (!insightsBar || !insightsDrawer) return;
    const hasCards = Array.isArray(entity_cards) && entity_cards.length > 0;
    const hasRisks = Array.isArray(risk_flags) && risk_flags.length > 0;
    const hasDecision = Boolean(decision_suggestion && decision_suggestion.suggest);
    if (!hasCards && !hasRisks && !hasDecision) return;

    insightsDrawer.innerHTML = "";
    if (hasCards) appendEntityCards(entity_cards, insightsDrawer);
    if (hasRisks) appendRiskFlags(risk_flags, insightsDrawer);
    if (hasDecision) appendDecisionSuggestionCard(decision_suggestion, insightsDrawer);

    const bits = [];
    if (hasCards) bits.push("prix");
    if (hasRisks) bits.push(`${risk_flags.length} risque${risk_flags.length > 1 ? "s" : ""}`);
    if (hasDecision) {
      const shortMap = { go: "GO", go_with_conditions: "GO cond.", study: "À étudier", no_go: "NO-GO" };
      bits.push(shortMap[decision_suggestion.suggest] || decision_suggestion.suggest);
    }
    if (insightsLabel) {
      insightsLabel.textContent = `Synthèse analyse · ${bits.join(" · ")}`;
    }
    hideInsightsDrawer();
    insightsBar.classList.remove("hidden");
  }

  insightsToggle?.addEventListener("click", () => {
    if (!insightsDrawer) return;
    const isClosed = insightsDrawer.classList.contains("hidden");
    insightsDrawer.classList.toggle("hidden", !isClosed);
    insightsToggle.setAttribute("aria-expanded", isClosed ? "true" : "false");
    if (insightsChevron) insightsChevron.style.transform = isClosed ? "rotate(180deg)" : "";
  });

  function appendConfirmActionCard(ca) {
    if (!ca || !ca.action_id) return;
    clearEmptyState();
    const card = document.createElement("div");
    card.className = "agent-proposal-card space-y-2";
    card.innerHTML = `
      <div class="text-[11px] font-mono uppercase tracking-wider font-semibold" style="color: var(--chat-warn);">Action proposée</div>
      <div class="text-xs font-bold">${escapeHtml(ca.label || "Action")}</div>
      <div class="text-[11.5px] leading-snug" style="color: var(--chat-muted);">${escapeHtml(ca.description || "")}</div>
      <div class="flex flex-wrap items-center gap-2 pt-1">
        ${ca.target_url ? `<a href="${escapeHtml(ca.target_url)}" class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold inline-flex items-center" style="background: var(--chat-accent); color: var(--chat-accent-ink);">${escapeHtml(ca.confirm_label || "Confirmer")}</a>` : ""}
        <button type="button" data-later class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-medium" style="color: var(--chat-muted); border: 1px solid var(--chat-border);">Plus tard</button>
      </div>
    `;
    if (ca.action_id.startsWith("run_analysis:") && currentAnalysisCta?.run_endpoint) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold inline-flex items-center";
      btn.style.cssText = "background: var(--chat-accent); color: var(--chat-accent-ink);";
      btn.textContent = ca.confirm_label || "Lancer l'analyse";
      btn.addEventListener("click", () => {
        card.remove();
        startAnalysisInline(currentAnalysisCta);
      });
      const linkEl = card.querySelector("a");
      if (linkEl) linkEl.replaceWith(btn);
    }
    card.querySelector("[data-later]")?.addEventListener("click", () => {
      recordOverride("confirm_action", ca.action_id, "deferred");
      card.remove();
    });
    msgContainer.appendChild(card);
    scrollToBottom(true);
  }

  function showActionNotice(text, tone = "warn") {
    if (!msgContainer || !text) return;
    clearEmptyState();
    const border = tone === "ok" ? "rgba(16,185,129,0.5)" : (tone === "error" ? "rgba(244,63,94,0.55)" : "rgba(245,158,11,0.5)");
    const icon = tone === "ok" ? "✓" : (tone === "error" ? "!" : "•");
    const notice = document.createElement("div");
    notice.className = "rounded-xl px-3 py-2 border text-[11.5px] leading-snug flex items-start gap-2";
    notice.style.background = "var(--chat-elevated)";
    notice.style.borderColor = border;
    notice.style.color = "var(--chat-text)";
    notice.innerHTML = `<span class="font-bold shrink-0" aria-hidden="true">${icon}</span><span>${escapeHtml(text)}</span>`;
    msgContainer.appendChild(notice);
    scrollToBottom(true);
  }

  let _ocrPollTimer = null;
  function startOcrPendingPoll() {
    if (!portalId || _ocrPollTimer) return;
    showActionNotice("Extraction OCR des pièces scannées lancée en arrière-plan… vous serez notifié ici dès qu'elle est prête.", "warn");
    let attempts = 0;
    _ocrPollTimer = setInterval(async () => {
      attempts += 1;
      try {
        const res = await fetch(`/api/tenders/${portalId}/attachment/files`, {
          credentials: "same-origin",
          headers: authHeaders(),
        });
        if (res.ok) {
          const data = await res.json();
          if (data && data.available && !data.ocr_pending) {
            clearInterval(_ocrPollTimer);
            _ocrPollTimer = null;
            showActionNotice("OCR terminé — vos pièces jointes sont maintenant lisibles. Vous pouvez reposer votre question.", "ok");
            return;
          }
        }
      } catch (_e) {}
      if (attempts >= 12) {
        clearInterval(_ocrPollTimer);
        _ocrPollTimer = null;
        showActionNotice("L'extraction OCR est toujours en cours côté serveur. Réessayez dans un instant.", "warn");
      }
    }, 5000);
  }

  let cachedAgentProfiles = [];

  function syncProfileBadgeFromApp(overrideSlug = "") {
    if (!profileBtn && !profileSelect) return;
    const meta = getPageContextMeta();
    if (meta.kind === "documents" || meta.kind === "settings") {
      if (profileSelect) profileSelect.classList.add("hidden");
      if (profileBtn && profileLabel) {
        profileLabel.textContent = "Entreprise (multi-secteurs)";
        profileBtn.title = "Le Coffre Documents couvre tous les secteurs de votre entité juridique.";
        profileBtn.classList.remove("hidden");
      }
      return;
    }
    const appSlug = (
      overrideSlug ||
      (window.BergagAPI && typeof window.BergagAPI.getActiveProfile === "function" ? window.BergagAPI.getActiveProfile("") : "") ||
      ""
    ).trim();
    if (appSlug && appSlug !== "all") {
      activeProfileSlug = appSlug;
    }
    const cur = cachedAgentProfiles.find((p) => p.slug === activeProfileSlug) || cachedAgentProfiles[0] || null;
    if (cur && (!activeProfileSlug || !cachedAgentProfiles.some((p) => p.slug === activeProfileSlug))) {
      activeProfileSlug = cur.slug;
    }
    const display = cur ? (cur.name || cur.slug) : activeProfileSlug;

    if (profileSelect && cachedAgentProfiles.length > 1) {
      const existingValues = Array.from(profileSelect.options).map((o) => o.value).join("\n");
      const nextValues = cachedAgentProfiles.map((p) => p.slug).join("\n");
      if (existingValues !== nextValues) {
        profileSelect.innerHTML = cachedAgentProfiles
          .map((p) => `<option value="${escapeHtml(p.slug)}">${escapeHtml(p.name || p.slug)}</option>`)
          .join("");
      }
      if (activeProfileSlug) {
        profileSelect.value = activeProfileSlug;
      }
      profileSelect.title = `Secteur actif : ${display} (cliquer pour changer)`;
      profileSelect.classList.remove("hidden");
      if (profileBtn) profileBtn.classList.add("hidden");
      return;
    }

    if (profileSelect) profileSelect.classList.add("hidden");
    if (display && profileBtn && profileLabel) {
      profileLabel.textContent = `Secteur : ${display}`;
      profileBtn.title = `Synchronisé avec le secteur actif de l'application (${display}).`;
      profileBtn.classList.remove("hidden");
    }
  }

  profileSelect?.addEventListener("change", () => {
    const nextSlug = String(profileSelect.value || "").trim();
    if (!nextSlug || nextSlug === "all") return;
    activeProfileSlug = nextSlug;
    const cur = cachedAgentProfiles.find((p) => p.slug === nextSlug);
    const display = cur ? (cur.name || cur.slug) : nextSlug;
    profileSelect.title = `Secteur actif : ${display} (cliquer pour changer)`;
    if (window.BergagAPI && typeof window.BergagAPI.setActiveProfile === "function") {
      window.BergagAPI.setActiveProfile(nextSlug);
    } else {
      window.dispatchEvent(new CustomEvent("bergag:profile-changed", { detail: { profile_slug: nextSlug } }));
    }
  });

  window.addEventListener("bergag:profile-changed", (e) => {
    const nextSlug = String((e && e.detail && e.detail.profile_slug) || "").trim();
    if (!nextSlug || nextSlug === "all") return;
    activeProfileSlug = nextSlug;
    syncProfileBadgeFromApp(nextSlug);
  });

  function applyContextUpdate(ctx) {
    if (!ctx || typeof ctx !== "object") return;
    if (ctx.active_profile_slug) activeProfileSlug = ctx.active_profile_slug;
    if (statusText) {
      const bits = [];
      if (ctx.line_items_count != null) bits.push(`${ctx.line_items_count} ligne(s)`);
      if (Array.isArray(ctx.files_read) && ctx.files_read.length) bits.push(`${ctx.files_read.length} fichier(s) lu(s)`);
      if (ctx.ocr_pending) bits.push("OCR en cours");
      if (ctx.degraded) bits.push("mode dégradé");
      if (bits.length) {
        statusText.title = `Contexte : ${bits.join(" · ")}`;
      }
    }
    if (ctx.ocr_pending) {
      startOcrPendingPoll();
    }
    if (ctx.active_profile_slug || ctx.active_profile_name) {
      if (profileSelect && !profileSelect.classList.contains("hidden") && ctx.active_profile_slug) {
        if (Array.from(profileSelect.options).some((o) => o.value === ctx.active_profile_slug)) {
          profileSelect.value = ctx.active_profile_slug;
        }
        const disp = ctx.active_profile_name || ctx.active_profile_slug;
        profileSelect.title = `Secteur actif : ${disp} (cliquer pour changer)`;
      } else if (ctx.active_profile_name && profileLabel && profileBtn) {
        profileLabel.textContent = `Secteur : ${ctx.active_profile_name}`;
        profileBtn.title = `Synchronisé avec le secteur actif (${ctx.active_profile_name}).`;
      }
    }
  }

  let lastFollowups = [];

  function renderQuickFollowups(itemsOverride = null) {
    if (!quickChips || messageCount < 2) return;
    const meta = getPageContextMeta();
    const fallbackFollowups = meta.kind === "documents"
      ? ["Quels documents expirent bientôt ?", "Comment renouveler CNSS / DGI / e-sign ?", "Quel est mon indice de préparation ?"]
      : meta.kind === "ao"
        ? ["Vérifie caution provisoire & RC", "Quels risques OAB / Art. 43–44 ?", "Contrôle mon Coffre Documents"]
        : meta.kind === "pipeline"
          ? ["Quel dossier actif est le plus urgent ?", "Mes pièces coffre bloquent-elles un dossier ?", "Quels dossiers attendent TGR ?"]
          : meta.kind === "radar"
            ? ["Qui gagne souvent ici ?", "Rabais moyen & nombre de devis", "Vérifie le plafond Art. 91 acheteur"]
            : meta.kind === "home"
              ? ["État de mon coffre documentaire", "Mettre à jour mon attestation CNSS", "Trouver des BDC/AO pour mon profil"]
              : ["Détaille les pièces manquantes", "Vérifie le plafond Art. 91", "Quel prix conseiller ?"];
    const followups = (Array.isArray(itemsOverride) && itemsOverride.length)
      ? itemsOverride.slice(0, 3)
      : (lastFollowups.length ? lastFollowups : fallbackFollowups);
    lastFollowups = followups;
    quickChips.innerHTML = followups
      .map((f) => `
        <button type="button" data-q="${escapeHtml(f)}"
                class="shrink-0 text-[11.5px] px-3 py-1 rounded-full whitespace-nowrap"
                style="background: var(--chat-elevated); color: var(--chat-text); border: 1px solid var(--chat-border);">
          ${escapeHtml(f)}
        </button>
      `)
      .join("");
    quickChips.querySelectorAll("[data-q]").forEach((b) => {
      b.addEventListener("click", () => sendMessage(b.dataset.q));
    });
    quickChips.classList.remove("hidden");
  }

  function appendErrorCard(errInfo) {
    clearEmptyState();
    const isQuota = errInfo.code === "QUOTA_DAILY" || errInfo.code === "QUOTA_MONTHLY";
    const card = document.createElement("div");
    card.className = isQuota ? "agent-quota-card" : "agent-error-card";
    const refHtml = errInfo.ref ? `<span class="font-mono text-[11px]" style="color: var(--chat-muted);">Réf. ${escapeHtml(errInfo.ref)}</span>` : "";
    card.innerHTML = `
      <div class="text-xs font-semibold">${isQuota ? "Quota atteint" : "L'assistant n'a pas pu répondre"}</div>
      <div class="text-[12.5px] mt-1 leading-snug" style="color: var(--chat-muted);">${escapeHtml(errInfo.message || "Incident technique.")}</div>
      <div class="mt-2.5 flex flex-wrap items-center gap-2">
        ${errInfo.retryable && lastUserPrompt ? `<button type="button" data-retry class="text-[11.5px] font-semibold px-3 py-1 rounded-lg" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Réessayer</button>` : ""}
        ${portalId ? `<a href="/dossier/${portalId}/analyse" class="text-[11.5px] font-semibold px-2.5 py-1 rounded-lg" style="background: var(--chat-elevated); color: var(--chat-text); border: 1px solid var(--chat-border);">Rapport complet</a>` : ""}
        ${refHtml}
      </div>
    `;
    const retryBtn = card.querySelector("[data-retry]");
    if (retryBtn) {
      retryBtn.addEventListener("click", () => {
        card.remove();
        sendMessage(lastUserPrompt);
      });
    }
    msgContainer.appendChild(card);
    scrollToBottom(true);
  }

  function formatCurrencyText(html) {
    // Wrap bare amounts like "45438 درهم" / "320400 MAD" / "15000 DH" with thin spaces + <bdi dir="ltr">.
    return String(html || "").replace(
      /(^|[\s(])(\d{4,9})(?:[.,](\d{1,2}))?\s*(MAD|DH|درهم)\b/g,
      (_, pre, intPart, decPart, unit) => {
        const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, "\u202f");
        const num = decPart ? `${grouped},${decPart}` : grouped;
        return `${pre}<bdi dir="ltr" class="tabular-nums font-medium">${num} ${unit}</bdi>`;
      }
    );
  }

  function appendVoiceDivider(timeLabel) {
    const div = document.createElement("div");
    div.className = "agent-voice-divider";
    div.innerHTML = `<span class="inline-flex items-center gap-1"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/></svg>Session vocale${timeLabel ? ` · ${escapeHtml(timeLabel)}` : ""}</span>`;
    msgContainer.appendChild(div);
  }

  function buildCitationChipsHtml(citations) {
    if (!Array.isArray(citations) || !citations.length) return "";
    // Group 3+ BPDE line citations into one smart summary pill (e.g. "BPDE · 11 lignes")
    const bpdeItems = [];
    const displayItems = [];
    citations.forEach((c, idx) => {
      const label = String(c.page_or_article || c.source_ref || "").trim();
      const m = label.match(/^BPDE\s*[·•-]\s*ligne\s*(\d+)/i);
      if (m) {
        bpdeItems.push({ idx, line: Number(m[1]), label, cit: c });
      } else {
        displayItems.push({ kind: "single", idx, label, cit: c });
      }
    });
    if (bpdeItems.length >= 3) {
      const nums = bpdeItems.map((b) => b.line).sort((a, b) => a - b);
      const first = String(nums[0]).padStart(2, "0");
      const last = String(nums[nums.length - 1]).padStart(2, "0");
      displayItems.push({
        kind: "bpde_group",
        label: `BPDE · ${bpdeItems.length} lignes (${first}–${last})`,
        items: bpdeItems,
      });
    } else {
      bpdeItems.forEach((b) => displayItems.push({ kind: "single", idx: b.idx, label: b.label, cit: b.cit }));
    }

    const MAX_VISIBLE = 2;
    const renderItem = (it, extraClass = "") => {
      if (it.kind === "bpde_group") {
        const idxs = it.items.map((x) => x.idx).join(",");
        return `<button type="button" class="agent-citation-chip agent-cit-group ${extraClass}" data-cidxs="${idxs}" title="Afficher les ${it.items.length} lignes BPDE">${escapeHtml(it.label)}</button>`;
      }
      return `<button type="button" class="agent-citation-chip agent-cit-trunc ${extraClass}" data-cidx="${it.idx}" title="${escapeHtml(it.label)}">${escapeHtml(it.label)}</button>`;
    };

    const hiddenItems = displayItems.slice(MAX_VISIBLE);
    const visibleHtml = displayItems.slice(0, MAX_VISIBLE).map((it) => renderItem(it)).join("");
    const hiddenHtml = hiddenItems.map((it) => renderItem(it, "agent-cit-extra hidden")).join("");
    const moreBtn = hiddenItems.length
      ? `<button type="button" class="agent-citation-chip agent-cit-more" data-more-count="${hiddenItems.length}" aria-expanded="false">+${hiddenItems.length}</button>`
      : "";
    return `<div class="agent-citations-row mt-2">${visibleHtml}${hiddenHtml}${moreBtn}</div>`;
  }

  function appendMessage(msg, citations = [], opts = {}) {
    if (!msg) return;
    if (msg.hidden_billing_only) return;
    const rawTrim = String(msg.content || "").trim();
    if (
      msg.role === "assistant" &&
      (rawTrim === "[Session vocale]" || rawTrim === "[Réponse vocale interrompue]") &&
      !(Array.isArray(msg.voice_cards) && msg.voice_cards.length)
    ) {
      return;
    }
    clearEmptyState();
    if (msg.status === "error") {
      appendErrorCard({
        code: msg.error_code || "INTERNAL",
        retryable: msg.error_code === "PROVIDER_UNAVAILABLE",
        ref: (msg.content.match(/req_[a-f0-9]+/i) || [""])[0],
        message: msg.content,
      });
      return;
    }

    const row = document.createElement("div");
    const isRtl = msg.script === "arabic" || msg.language === "ar" || /[\u0600-\u06FF]/.test(msg.content || "");
    const tLabel = formatTime(msg.created_at);
    const isVoice = Boolean(msg.is_voice);
    const isLast = Boolean(opts.isLast);

    if (msg.role === "user") {
      const origTxt = msg.original_transcript ? String(msg.original_transcript) : "";
      const corrReason = msg.transcript_correction_reason ? String(msg.transcript_correction_reason) : "";
      const origTip = origTxt
        ? `Texte original : « ${origTxt} »${corrReason ? ` (${corrReason})` : ""}`
        : "";
      const origBtnHtml = origTxt
        ? `<button type="button" class="agent-transcript-orig-btn" aria-expanded="false" aria-label="Voir le texte original entendu" title="${escapeHtml(origTip)}">!</button>`
        : "";
      const origPopHtml = origTxt
        ? `<div class="agent-transcript-orig-pop hidden" dir="auto"><span class="opacity-70">Audio détecté :</span> « ${escapeHtml(origTxt)} »${corrReason ? ` <span class="opacity-70">· ${escapeHtml(corrReason)}</span>` : ""}</div>`
        : "";
      const metaRow = (isVoice && tLabel) || origTxt
        ? `<div class="flex items-center gap-1.5 px-1">${origTxt ? `<span class="text-[10px]" style="color: var(--chat-muted);">Corrigé</span>${origBtnHtml}` : ""}${isVoice && tLabel ? `<span class="text-[10px]" style="color: var(--chat-muted);">${escapeHtml(tLabel)}</span>` : ""}</div>`
        : "";
      row.className = "flex flex-col items-end gap-0.5";
      row.innerHTML = `<div class="agent-msg-user bergag-msg-body ${isRtl ? "agent-msg-rtl" : ""}" dir="auto">${formatCurrencyText(escapeHtml(msg.content))}</div>${metaRow}${origPopHtml}`;
      const oBtn = row.querySelector(".agent-transcript-orig-btn");
      const oPop = row.querySelector(".agent-transcript-orig-pop");
      if (oBtn && oPop) {
        oBtn.addEventListener("click", () => {
          const open = oPop.classList.contains("hidden");
          oPop.classList.toggle("hidden", !open);
          oBtn.setAttribute("aria-expanded", open ? "true" : "false");
        });
      }
    } else {
      row.className = `agent-msg-row flex items-start gap-2${isLast ? " is-last-assistant" : ""}`;
      const citChipsHtml = buildCitationChipsHtml(citations);
      const hasGroundedData = citations.length > 0 || (Array.isArray(msg.voice_cards) && msg.voice_cards.length > 0) || /\d+\s*(MAD|DH|درهم|%)/i.test(msg.content || "");
      const isSubstantive = msg.status === "done" && (rawTrim.length > 40 || hasGroundedData);
      const confBadge = hasGroundedData
        ? `<span>${citations.some((c) => c.verified) ? "✓ Confirmé" : "~ Estimation / Indicatif"}</span>`
        : `<span>${isVoice && tLabel ? escapeHtml(tLabel) : ""}</span>`;
      const voiceMeta = isVoice && hasGroundedData && tLabel
        ? `<span class="agent-voice-badge" title="Réponse vocale"><svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/></svg>${escapeHtml(tLabel)}</span>`
        : "";
      const deepenMeta = msg.deepen_meta && typeof msg.deepen_meta === "object" ? msg.deepen_meta : null;
      const deepenHtml = deepenMeta
        ? (() => {
            const outKey = String(deepenMeta.outcome || "");
            const toneCls =
              outKey === "materially_improved"
                ? "is-improved"
                : outKey === "precision_improved"
                ? "is-precision"
                : "is-none";
            const srcLabels = Array.isArray(deepenMeta.new_source_labels) ? deepenMeta.new_source_labels : [];
            const lims = Array.isArray(deepenMeta.limitations) ? deepenMeta.limitations : [];
            const srcPills = srcLabels
              .map((lbl) => `<span class="agent-deepen-pill">+ ${escapeHtml(lbl)}</span>`)
              .join("");
            const limHtml = lims.length
              ? `<div class="agent-deepen-limit">${escapeHtml(lims[0])}</div>`
              : "";
            return `<div class="agent-deepen-card ${toneCls}">
              <div class="agent-deepen-head">
                <span class="agent-deepen-dot" aria-hidden="true"></span>
                <span class="agent-deepen-label">${escapeHtml(deepenMeta.outcome_label || "Réponse approfondie")}</span>
                ${deepenMeta.new_primary_citations > 0 ? `<span class="agent-deepen-count">+${Number(deepenMeta.new_primary_citations)} source${Number(deepenMeta.new_primary_citations) > 1 ? "s" : ""}</span>` : ""}
              </div>
              ${srcPills ? `<div class="agent-deepen-pills">${srcPills}</div>` : ""}
              ${limHtml}
            </div>`;
          })()
        : "";
      const canDeepen = isSubstantive && (!deepenMeta || deepenMeta.outcome !== "no_new_evidence");
      const feedbackHtml = isSubstantive
        ? `<div class="agent-feedback-bar" data-mid="${escapeHtml(msg.id)}">
             ${canDeepen ? `<button type="button" class="agent-deepen-btn" data-act="deepen" title="Rechercher des sources complémentaires (DCE, Radar, Décret 2-22-431) et approfondir" aria-label="Approfondir cette réponse">
               <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.8a2 2 0 0 0 1.3 1.3L21 12l-5.8 1.9a2 2 0 0 0-1.3 1.3L12 21l-1.9-5.8a2 2 0 0 0-1.3-1.3L3 12l5.8-1.9a2 2 0 0 0 1.3-1.3L12 3z"/></svg>
               <span>Approfondir</span>
             </button>` : ""}
             <button type="button" class="agent-icon-btn" data-act="copy" title="Copier" aria-label="Copier">
               <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
             </button>
             <button type="button" class="agent-icon-btn" data-act="up" title="Utile" aria-label="Utile">
               <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3H14z"/></svg>
             </button>
             <button type="button" class="agent-icon-btn" data-act="down" title="À améliorer" aria-label="À améliorer">
               <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M10 15v4a3 3 0 0 0 3 3l4-9V2H5.72a2 2 0 0 0-2 1.7l-1.38 9a2 2 0 0 0 2 2.3H10z"/></svg>
             </button>
           </div>`
        : "";
      row.innerHTML = `
        <div class="w-6 h-6 rounded-lg flex items-center justify-center shrink-0 mt-0.5"
             style="background: rgba(16,185,129,0.12); color: var(--chat-accent); border: 1px solid rgba(16,185,129,0.28);" aria-hidden="true">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
        </div>
        <div class="min-w-0 flex-1 space-y-1">
          <div class="agent-msg-assistant bergag-msg-body ${isRtl ? "agent-msg-rtl" : ""}" dir="auto">
            ${formatCurrencyText(renderMarkdown(msg.content))}
            ${deepenHtml}
            ${citChipsHtml}
          </div>
          ${(isSubstantive || (isVoice && tLabel)) ? `<div class="agent-msg-meta"><span class="inline-flex items-center gap-2">${confBadge}${voiceMeta}</span>${feedbackHtml}</div>` : ""}
        </div>
      `;
      row.querySelectorAll(".agent-citation-chip[data-cidx]").forEach((btn) => {
        btn.addEventListener("click", () => openCitationSheet(citations[Number(btn.dataset.cidx)]));
      });
      row.querySelectorAll(".agent-cit-group").forEach((btn) => {
        btn.addEventListener("click", () => {
          const idxs = String(btn.dataset.cidxs || "").split(",").filter(Boolean).map(Number);
          if (idxs.length && citations[idxs[0]]) {
            openCitationSheet(citations[idxs[0]]);
          }
        });
      });
      row.querySelectorAll(".agent-cit-more").forEach((moreBtn) => {
        moreBtn.addEventListener("click", () => {
          const wrap = moreBtn.closest(".agent-citations-row");
          if (!wrap) return;
          const expanded = moreBtn.getAttribute("aria-expanded") === "true";
          wrap.querySelectorAll(".agent-cit-extra").forEach((el) => el.classList.toggle("hidden", expanded));
          wrap.classList.toggle("is-expanded", !expanded);
          moreBtn.setAttribute("aria-expanded", expanded ? "false" : "true");
          moreBtn.textContent = expanded ? `+${moreBtn.dataset.moreCount}` : "Réduire";
        });
      });
      row.querySelectorAll("[data-act]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const act = btn.dataset.act;
          if (act === "deepen") {
            if (isStreaming) return;
            const msgLang = String(msg.language || "fr").toLowerCase();
            const msgScript = String(msg.script || "latin").toLowerCase();
            const deepenPrompt =
              msgLang === "en"
                ? "Deepen this answer"
                : msgLang === "ar"
                  ? "تعمق أكثر في هذه الإجابة"
                  : msgLang === "darija" && msgScript === "arabic"
                    ? "تعمق أكثر فهاد الجواب"
                    : msgLang === "darija"
                      ? "Zid f tefsil f had jawab"
                      : "Approfondir cette réponse";
            sendMessage(deepenPrompt, { deepenMessageId: msg.id });
            return;
          }
          if (act === "copy") {
            await navigator.clipboard?.writeText(msg.content || "");
            window.Alpine?.store?.("app")?.showToast?.("Réponse copiée.", "success");
            return;
          }
          await fetch(`/api/agent/messages/${msg.id}/feedback`, {
            method: "POST",
            credentials: "same-origin",
            headers: authHeaders(true),
            body: JSON.stringify({ rating: act }),
          }).catch(() => {});
          btn.style.color = act === "up" ? "#10b981" : "#f43f5e";
        });
      });
    }
    msgContainer.appendChild(row);
    scrollToBottom(msg.role === "user");
  }

  let agentDisabledReason = null;
  let lastThreadErrorMessage = null;

  async function loadHealth() {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 6000);
    try {
      const res = await fetch("/api/agent/health", {
        credentials: "same-origin",
        headers: authHeaders(),
        signal: ctrl.signal,
      });
      if (!res.ok) {
        setStatus("error", `Indisponible (${res.status})`);
        if (statusText) statusText.title = `HTTP ${res.status}`;
        return;
      }
      const data = await res.json();
      const ok = data.status === "ready";
      agentDisabledReason = data.reason === "AGENT_DISABLED" ? "AGENT_DISABLED" : null;
      setStatus(ok ? "ready" : "error", ok ? "Prêt" : "Indisponible");
      const voiceBtn = document.getElementById("bergag-agent-voice-btn");
      if (voiceBtn && data.live_voice_enabled === false) {
        voiceBtn.classList.add("hidden");
      } else if (voiceBtn && data.live_voice_enabled === true) {
        voiceBtn.classList.remove("hidden");
      }
      if (Array.isArray(data.live_voice_voices) && data.live_voice_voices.length) {
        const vSel = document.getElementById("bergag-agent-voice-select");
        if (vSel) {
          let preferred = "";
          try { preferred = localStorage.getItem("bergag_live_voice") || ""; } catch {}
          vSel.innerHTML = data.live_voice_voices
            .filter((v) => v && v.id)
            .map((v) => `<option value="${escapeHtml(v.id)}">${escapeHtml(v.label || v.id)}</option>`)
            .join("");
          const defaultV = preferred || data.live_voice_default_voice || data.live_voice_voices[0].id;
          if (vSel.querySelector(`option[value="${defaultV}"]`)) {
            vSel.value = defaultV;
          }
        }
      }
      if (statusText) {
        statusText.title = ok
          ? `Modèle : ${data.answer_model || "—"}`
          : `Raison : ${data.reason || "inconnue"}`;
      }
    } catch (e) {
      setStatus("error", "Indisponible");
      if (statusText) statusText.title = e && e.name === "AbortError" ? "Délai dépassé (>6s)" : String(e);
    } finally {
      clearTimeout(timer);
    }
  }

  function humanVerdictLabel(raw) {
    const k = String(raw || "").trim().toUpperCase().replace(/-/g, "_");
    const map = {
      GO: "GO · Participer",
      GO_WITH_CONDITIONS: "GO sous conditions",
      GO_CONDITIONAL: "GO sous conditions",
      STUDY: "À étudier",
      REVIEW_REQUIRED: "À vérifier",
      INSUFFICIENT_INFO: "Données insuffisantes",
      ANALYSIS_IN_PROGRESS: "Analyse en cours",
      NO_GO: "NO-GO · Écarter",
    };
    return map[k] || (raw ? String(raw).replace(/_/g, " ").toLowerCase().replace(/^./, (c) => c.toUpperCase()) : "");
  }

  function renderAnalysisBar(cta) {
    currentAnalysisCta = cta || null;
    if (!analysisBar || !analysisLabel || !analysisBtn) return;
    if (!cta || !cta.results_url) {
      analysisBar.classList.add("hidden");
      return;
    }
    if (cta.status === "missing") {
      analysisLabel.textContent = "Analyse non lancée pour cette offre";
      analysisBtn.textContent = "Lancer & ouvrir →";
      analysisBtn.dataset.mode = "autorun";
      analysisBar.classList.remove("hidden");
    } else {
      const vl = humanVerdictLabel(cta.verdict);
      const v = vl ? ` · ${vl}` : "";
      analysisLabel.textContent = `Analyse terminée${v}`;
      analysisBtn.textContent = "Voir résultats →";
      analysisBtn.dataset.mode = "open";
      analysisBar.classList.remove("hidden");
    }
    refreshSheetContextBtn();
  }

  function launchAnalysisAndOpen(cta) {
    if (!cta || !cta.results_url) return;
    if (cta.status === "missing" && cta.run_endpoint) {
      // Fire analysis once in background (keepalive survives navigation) & open results page in watching mode
      try {
        fetch(cta.run_endpoint, {
          method: "POST",
          credentials: "same-origin",
          keepalive: true,
          headers: authHeaders(true),
          body: JSON.stringify({ engine_version: "v3" }),
        }).catch(() => {});
      } catch {}
      setMoustasharState("is-researching");
      window.location.href = `${cta.results_url}?watching=1`;
      return;
    }
    window.location.href = cta.results_url;
  }

  analysisBtn?.addEventListener("click", () => launchAnalysisAndOpen(currentAnalysisCta));

  async function loadAgentContext() {
    if (contextLoaded) return;
    try {
      const qs = portalId ? `?portal_id=${portalId}` : "";
      const res = await fetch(`/api/agent/context${qs}`, { credentials: "same-origin", headers: authHeaders() });
      if (!res.ok) return;
      const data = await res.json();
      contextLoaded = true;
      const profiles = data.profiles || [];
      cachedAgentProfiles = profiles;
      if (profiles.length && (profileSelect || (profileBtn && profileLabel))) {
        // Single Source of Truth: mirror the app's active sector (fallback to user's default_profile)
        const appSlug = (window.BergagAPI && typeof window.BergagAPI.getActiveProfile === "function"
          ? window.BergagAPI.getActiveProfile("")
          : "").trim();
        const validAppSlug = appSlug && appSlug !== "all" && profiles.some((p) => p.slug === appSlug) ? appSlug : "";
        activeProfileSlug = validAppSlug || data.active_profile_slug || data.default_profile_slug || profiles[0].slug;
        syncProfileBadgeFromApp(activeProfileSlug);
      }
      const lots = data.lots || [];
      if (lots.length > 1 && lotSelect) {
        lotSelect.innerHTML = `<option value="">Tous les lots</option>` + lots.map((l) => {
          const num = l.lot_num != null ? l.lot_num : l.lot_number;
          return `<option value="${num}">Lot ${num}</option>`;
        }).join("");
        lotSelect.classList.remove("hidden");
      }
      if (data.analysis_cta) {
        renderAnalysisBar(data.analysis_cta);
      }
    } catch {}
  }

  async function ensureThread(forceNew = false) {
    if (threadId && !forceNew) return threadId;
    lastThreadErrorMessage = null;
    if (agentDisabledReason === "AGENT_DISABLED") {
      lastThreadErrorMessage = "L'assistant Mostachar n'est pas encore activé pour cet espace.";
      return null;
    }
    let effPid = portalId;
    if (!effPid && isSupportingPage(location.pathname)) {
      try {
        const rawP = sessionStorage.getItem(PINNED_PORTAL_KEY);
        if (rawP && Number.isFinite(Number(rawP)) && Number(rawP) > 0) effPid = Number(rawP);
      } catch {}
    }
    const res = await fetch("/api/agent/threads", {
      method: "POST",
      credentials: "same-origin",
      headers: authHeaders(true),
      body: JSON.stringify({
        portal_id: effPid,
        lot_num: lotSelect && lotSelect.value ? Number(lotSelect.value) : null,
        active_profile_slug: activeProfileSlug || null,
      }),
    });
    if (!res.ok) {
      if (res.status === 403) agentDisabledReason = "AGENT_DISABLED";
      try {
        const errBody = await res.json();
        if (errBody && typeof errBody.detail === "string" && errBody.detail.trim()) {
          lastThreadErrorMessage = errBody.detail.trim();
        }
      } catch {}
      return null;
    }
    const t = await res.json();
    threadId = t?.thread?.id || t?.id || null;
    if (threadId) {
      try { sessionStorage.setItem(LAST_THREAD_KEY, String(threadId)); } catch {}
    }
    if (window.BergagLiveVoice && window.BergagLiveVoice.setThreadId) {
      window.BergagLiveVoice.setThreadId(threadId);
    }
    return threadId;
  }

  let activeAnalysisRun = false;

  async function startAnalysisInline(cta, opts) {
    if (!cta || !cta.run_endpoint || activeAnalysisRun) return;
    const allowWithoutDce = Boolean(opts && opts.allowWithoutDce);
    const forceRerun = Boolean(opts && opts.force);
    activeAnalysisRun = true;
    clearEmptyState();
    setMoustasharState("is-researching");

    const card = document.createElement("div");
    card.className = "agent-proposal-card space-y-2";
    card.innerHTML = `
      <div class="flex items-center justify-between gap-2">
        <div class="text-xs font-bold flex items-center gap-2">
          <span class="w-2 h-2 rounded-full bg-emerald-400 animate-pulse" data-dot></span>
          <span data-title>Analyse en cours…</span>
        </div>
        <span class="text-[10px] font-mono" style="color: var(--chat-muted);" data-elapsed>0s</span>
      </div>
      <div class="w-full h-1.5 rounded-full overflow-hidden" style="background: var(--chat-elevated);">
        <div data-bar class="h-full rounded-full bg-emerald-400 animate-pulse transition-all duration-300" style="width: 100%;"></div>
      </div>
      <div class="text-[11px]" style="color: var(--chat-muted);" data-step>Exécution réelle en cours côté serveur…</div>
      <div data-actions class="hidden flex flex-wrap items-center gap-2 pt-1"></div>
    `;
    msgContainer.appendChild(card);
    scrollToBottom(true);

    const dotEl = card.querySelector("[data-dot]");
    const titleEl = card.querySelector("[data-title]");
    const stepEl = card.querySelector("[data-step]");
    const barEl = card.querySelector("[data-bar]");
    const elapsedEl = card.querySelector("[data-elapsed]");
    const actionsEl = card.querySelector("[data-actions]");

    const startedAt = Date.now();
    const timer = setInterval(() => {
      const s = Math.floor((Date.now() - startedAt) / 1000);
      if (elapsedEl) elapsedEl.textContent = `${s}s`;
    }, 1000);

    try {
      const reqBody = activeProfileSlug ? { profile_name: activeProfileSlug } : {};
      if (allowWithoutDce) reqBody.allow_without_dce = true;
      if (forceRerun) reqBody.force = true;
      const res = await fetch(cta.run_endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: authHeaders(true),
        body: JSON.stringify(reqBody),
      });
      const data = await res.json().catch(() => ({}));
      clearInterval(timer);
      activeAnalysisRun = false;

      if (!res.ok || data.success === false) {
        const rCode = String(data.reason || "");

        // AO requires manual DCE download from TGR/Atexo + .ZIP upload before analysis.
        if (rCode === "dce_missing") {
          const uploadUrl = data.upload_endpoint || (cta.portal_id ? `/api/tenders/${cta.portal_id}/attachment/upload` : "");
          const dceUrl = data.dce_url && /^https?:\/\//i.test(String(data.dce_url)) ? String(data.dce_url) : "";
          if (dotEl) dotEl.className = "w-2 h-2 rounded-full bg-amber-400";
          if (titleEl) titleEl.textContent = "Étape 1/2 · Dossier DCE (.ZIP) requis";
          if (stepEl) {
            stepEl.textContent = data.detail || "Téléchargez le .ZIP depuis TGR/Atexo puis importez-le ici pour analyser les pièces réelles (CPS, RC, BPDE).";
          }
          if (barEl) { barEl.classList.remove("animate-pulse"); barEl.style.width = "35%"; barEl.className = "h-full rounded-full bg-amber-400"; }
          if (elapsedEl) elapsedEl.textContent = "AO";
          if (actionsEl) {
            let dceHtml = "";
            if (dceUrl) {
              dceHtml += `<a href="${escapeHtml(dceUrl)}" target="_blank" rel="noopener noreferrer" class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold inline-flex items-center gap-1 border border-cyan-500/50 bg-cyan-500/15 text-cyan-200">1 · 📥 Télécharger DCE (TGR) ↗</a>`;
            }
            if (uploadUrl) {
              dceHtml += `<label class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold inline-flex items-center gap-1 cursor-pointer" style="background: var(--chat-accent); color: var(--chat-accent-ink);">3 · 📤 Importer le .ZIP<input type="file" accept=".zip,application/zip" class="hidden" data-dce-upload-input></label>`;
            }
            dceHtml += `<button type="button" data-skip-dce class="min-h-[34px] px-2.5 py-1 rounded-lg text-xs font-medium border" style="border-color: var(--chat-border); color: var(--chat-muted);">Continuer sans DCE</button>`;
            dceHtml += `<button type="button" data-toggle-guide class="min-h-[34px] px-2.5 py-1 rounded-lg text-xs font-medium border" style="border-color: var(--chat-border); color: var(--chat-text);">🖼️ Guide illustré (3 étapes)</button>`;
            dceHtml += `<div data-dce-guide class="hidden w-full mt-2 rounded-xl border p-2 space-y-2" style="background: var(--chat-surface); border-color: var(--chat-border);">
              <div class="space-y-2">
                <div class="rounded-lg border border-cyan-500/30 bg-slate-900/75 p-1.5 space-y-1">
                  <div class="text-[10.5px] font-bold text-cyan-200">1 · Ouvrir TGR</div>
                  <img src="/static/img/guides/dce-step-1-open.svg?v=3" alt="Étape 1 : Ouvrir le portail TGR" class="w-full h-auto block rounded bg-white">
                  <div class="text-[10px] leading-snug" style="color: var(--chat-muted);">Cliquez sur « 1 · Télécharger DCE (TGR) ↗ » pour ouvrir la fiche officielle.</div>
                </div>
                <div class="rounded-lg border border-amber-500/30 bg-slate-900/75 p-1.5 space-y-1">
                  <div class="text-[10.5px] font-bold text-amber-200">2 · Valider &amp; .ZIP</div>
                  <img src="/static/img/guides/dce-step-2-form.svg?v=3" alt="Étape 2 : Champs obligatoires et téléchargement ZIP" class="w-full h-auto block rounded bg-white">
                  <div class="text-[10px] leading-snug" style="color: var(--chat-muted);">Obligatoires (*) : NOM, Prénom, E-mail, Raison sociale + Conditions. ICE (Maroc) / adresse (hors Maroc) optionnels. Validez et enregistrez le .ZIP.</div>
                </div>
                <div class="rounded-lg border border-emerald-500/30 bg-slate-900/75 p-1.5 space-y-1">
                  <div class="text-[10.5px] font-bold text-emerald-200">3 · Importer ici</div>
                  <img src="/static/img/guides/dce-step-3-upload.svg?v=3" alt="Étape 3 : Importer le ZIP" class="w-full h-auto block rounded bg-white">
                  <div class="text-[10px] leading-snug" style="color: var(--chat-muted);">Cliquez « 3 · Importer le .ZIP » : l'OCR (CPS, RC, BPDE) et l'analyse démarrent automatiquement.</div>
                </div>
              </div>
            </div>`;
            actionsEl.innerHTML = dceHtml;
            actionsEl.classList.remove("hidden");

            const guideBox = actionsEl.querySelector("[data-dce-guide]");
            actionsEl.querySelector("[data-toggle-guide]")?.addEventListener("click", () => {
              guideBox?.classList.toggle("hidden");
              scrollToBottom(true);
            });

            const fileInput = actionsEl.querySelector("[data-dce-upload-input]");
            fileInput?.addEventListener("change", async (ev) => {
              const file = ev.target && ev.target.files ? ev.target.files[0] : null;
              if (!file) return;
              const startedMs = Date.now();
              if (titleEl) titleEl.textContent = `Envoi de « ${file.name} »…`;
              if (stepEl) stepEl.textContent = `0.0 / ${(file.size / 1048576).toFixed(1)} Mo · préparation…`;
              if (elapsedEl) elapsedEl.textContent = "0%";
              if (barEl) { barEl.style.width = "2%"; barEl.className = "h-full rounded-full bg-emerald-400 transition-all duration-150"; }
              actionsEl.classList.add("hidden");
              try {
                const fd = new FormData();
                fd.append("file", file);
                const hdrs = authHeaders(false);
                delete hdrs["Content-Type"];
                await new Promise((resolve, reject) => {
                  const xhr = new XMLHttpRequest();
                  xhr.open("POST", uploadUrl, true);
                  xhr.withCredentials = true;
                  for (const [k, v] of Object.entries(hdrs || {})) {
                    if (v != null) xhr.setRequestHeader(k, String(v));
                  }
                  xhr.upload.onprogress = (pev) => {
                    if (!pev.lengthComputable || pev.total <= 0) return;
                    const pct = Math.min(99, Math.round((pev.loaded / pev.total) * 100));
                    const elapsedS = Math.max(0.2, (Date.now() - startedMs) / 1000);
                    const speedBps = pev.loaded / elapsedS;
                    const remainS = speedBps > 0 ? Math.ceil((pev.total - pev.loaded) / speedBps) : 0;
                    if (barEl) barEl.style.width = `${Math.max(2, pct)}%`;
                    if (elapsedEl) elapsedEl.textContent = `${pct}%`;
                    if (titleEl) titleEl.textContent = `Envoi du .ZIP… ${pct}%`;
                    if (stepEl) {
                      stepEl.textContent =
                        `${(pev.loaded / 1048576).toFixed(1)} / ${(pev.total / 1048576).toFixed(1)} Mo · ` +
                        `${(speedBps / 1048576).toFixed(2)} Mo/s` +
                        (remainS > 0 ? ` · ~${remainS}s restant` : "");
                    }
                  };
                  xhr.upload.onload = () => {
                    if (barEl) { barEl.style.width = "100%"; barEl.className = "h-full rounded-full bg-cyan-400 animate-pulse"; }
                    if (elapsedEl) elapsedEl.textContent = "100%";
                    if (titleEl) titleEl.textContent = "Vérification & OCR (serveur)…";
                    if (stepEl) stepEl.textContent = "Archive reçue — extraction en cours avant l'analyse IA.";
                  };
                  xhr.onerror = () => reject(new Error("Erreur réseau pendant l'envoi du fichier."));
                  xhr.onabort = () => reject(new Error("Envoi interrompu."));
                  xhr.onload = () => {
                    let upData = {};
                    try { upData = JSON.parse(xhr.responseText || "{}"); } catch {}
                    if (xhr.status >= 200 && xhr.status < 300) resolve(upData);
                    else reject(new Error(upData.detail || `Erreur import (${xhr.status})`));
                  };
                  xhr.send(fd);
                });
                // Wait briefly for background OCR so scanned PDFs are ready before auto-rerunning analysis.
                const pidForOcr = cta.portal_id || (uploadUrl.match(/\/tenders\/(\d+)\//) || [])[1];
                if (pidForOcr) {
                  const pollStart = Date.now();
                  while (Date.now() - pollStart < 60000) {
                    try {
                      const ocrRes = await fetch(`/api/tenders/${pidForOcr}/attachment/ocr-status`, {
                        credentials: "same-origin",
                        headers: authHeaders(false),
                      });
                      if (!ocrRes.ok) break;
                      const ocr = await ocrRes.json();
                      const tot = Number(ocr.files_total || 0);
                      const ready = Number(ocr.files_ready || 0);
                      const chars = Number(ocr.chars_extracted || 0);
                      if (tot > 0) {
                        const pct = Math.min(100, Math.round((ready / tot) * 100));
                        if (barEl) barEl.style.width = `${Math.max(5, pct)}%`;
                        if (elapsedEl) elapsedEl.textContent = `${pct}%`;
                        if (titleEl) titleEl.textContent = ocr.status === "running" ? `Extraction & OCR : ${ready}/${tot} doc.…` : `Extraction prête (${ready}/${tot})`;
                        if (stepEl) stepEl.textContent = chars > 0 ? `${chars >= 1000 ? (Math.round(chars / 100) / 10 + "k") : chars} car. extraits — relance IA ensuite…` : "Lecture des pièces…";
                      }
                      if (ocr.status !== "running") break;
                    } catch {
                      break;
                    }
                    await new Promise((r) => setTimeout(r, 2000));
                  }
                }
                card.remove();
                activeAnalysisRun = false;
                startAnalysisInline(cta, { force: true });
              } catch (err) {
                if (dotEl) dotEl.className = "w-2 h-2 rounded-full bg-rose-400";
                if (titleEl) titleEl.textContent = "Échec de l'import .ZIP";
                if (stepEl) stepEl.textContent = (err && err.message) ? err.message : "Vérifiez que le fichier est une archive .ZIP valide.";
                if (barEl) { barEl.style.width = "100%"; barEl.className = "h-full rounded-full bg-rose-500"; }
                if (elapsedEl) elapsedEl.textContent = "Erreur";
                actionsEl.classList.remove("hidden");
              }
            });

            actionsEl.querySelector("[data-skip-dce]")?.addEventListener("click", () => {
              card.remove();
              startAnalysisInline(cta, { allowWithoutDce: true });
            });
          }
          setMoustasharState("is-idle");
          return;
        }

        const reasonTitles = {
          no_key: "Clé API IA non configurée",
          disabled: "Analyse automatique désactivée",
          quota: "Quota quotidien atteint",
          spend_cap: "Plafond journalier atteint",
          in_flight: "Analyse déjà en cours",
          provider_error: "Le moteur IA n'a pas répondu",
        };
        const canRetry = !["no_key", "disabled", "quota", "spend_cap"].includes(rCode);
        if (dotEl) dotEl.className = "w-2 h-2 rounded-full bg-rose-400";
        if (titleEl) titleEl.textContent = reasonTitles[rCode] || "L'analyse n'a pas pu être lancée";
        if (stepEl) stepEl.textContent = data.detail || `Erreur (${res.status}). Vérifiez ou lancez en mode manuel.`;
        if (barEl) { barEl.style.width = "100%"; barEl.className = "h-full rounded-full bg-rose-500"; }
        if (actionsEl) {
          let actHtml = "";
          if (canRetry) {
            actHtml += `<button type="button" data-retry-run class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold bg-slate-800 border border-slate-600 text-slate-100">Réessayer</button>`;
          }
          if (cta.results_url) {
            actHtml += `<a href="${escapeHtml(cta.results_url)}" class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold inline-flex items-center border" style="border-color: var(--chat-border); color: var(--chat-text);">Mode manuel →</a>`;
          }
          actionsEl.innerHTML = actHtml;
          actionsEl.classList.remove("hidden");
          actionsEl.querySelector("[data-retry-run]")?.addEventListener("click", () => {
            card.remove();
            startAnalysisInline(cta);
          });
        }
        setMoustasharState("is-uncertain");
        return;
      }

      const finalVerdict = data?.report?.decision?.verdict || data?.result?.decision?.verdict || data?.verdict || "";
      if (dotEl) dotEl.className = "w-2 h-2 rounded-full bg-emerald-400";
      if (titleEl) titleEl.textContent = finalVerdict ? `✓ Analyse terminée (${finalVerdict})` : "✓ Analyse terminée";
      if (stepEl) stepEl.textContent = "Actualisation de la page…";
      if (barEl) { barEl.classList.remove("animate-pulse"); barEl.style.width = "100%"; }
      if (actionsEl && cta.results_url) {
        actionsEl.innerHTML = `<a href="${escapeHtml(cta.results_url)}" class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold inline-flex items-center" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Voir les résultats →</a>`;
        actionsEl.classList.remove("hidden");
      }
      renderAnalysisBar({ ...cta, status: "ready", verdict: finalVerdict });
      setMoustasharState("is-dossier-ready");
      if (panel.classList.contains("hidden") || (window.innerWidth < 768 && mobileSheetState === "closed")) {
        setUnreadState(true);
      }
      // Persist open drawer state and refresh the underlying offer page so new verdict/pricing appear immediately.
      try {
        persistOpenState(true);
      } catch {}
      setTimeout(() => {
        try { location.reload(); } catch {}
      }, 1200);
    } catch {
      clearInterval(timer);
      activeAnalysisRun = false;
      if (dotEl) dotEl.className = "w-2 h-2 rounded-full bg-rose-400";
      if (titleEl) titleEl.textContent = "Connexion interrompue";
      if (stepEl) stepEl.textContent = "Impossible de joindre le serveur. Réessayez dans un instant.";
      if (barEl) { barEl.style.width = "100%"; barEl.className = "h-full rounded-full bg-rose-500"; }
      setMoustasharState("is-uncertain");
    }
  }

  function appendActionProposalCard(prop) {
    if (!prop || !prop.id) return;
    if (prop.status && prop.status !== "pending_confirmation") return;
    const card = document.createElement("div");
    card.className = "agent-proposal-card space-y-2";
    const kind = String(prop.kind || "update_pricing");
    const p = prop.payload || {};
    const d = prop.diff || {};
    const metaByKind = {
      update_pricing: { title: "Confirmation requise — Annexe A", btn: "Confirmer & appliquer", done: "Appliqué dans Annexe A", reloadUndo: true, color: "#fbbf24" },
      set_reminder: { title: "Rappel programmé — Confirmation", btn: "Programmer le rappel", done: "Rappel programmé", reloadUndo: false, color: "#38bdf8" },
      cancel_reminder: { title: "Annulation de rappel — Confirmation", btn: "Confirmer l'annulation", done: "Rappel annulé", reloadUndo: false, color: "#fb7185" },
      watch_entity: { title: "Veille & alertes — Confirmation", btn: "Activer la veille", done: "Veille activée", reloadUndo: false, color: "#34d399" },
      create_notification_rule: { title: "Nouvelle règle d'alerte — Confirmation", btn: "Créer l'alerte", done: "Règle d'alerte créée", reloadUndo: false, color: "#34d399" },
      update_notification_prefs: { title: "Préférences notifications — Confirmation", btn: "Appliquer", done: "Préférences mises à jour", reloadUndo: false, color: "#a78bfa" },
      set_decision: { title: "Décision dossier — Confirmation", btn: "Enregistrer", done: "Décision enregistrée", reloadUndo: false, color: "#fbbf24" },
      update_checklist: { title: "Checklist dossier — Confirmation", btn: "Mettre à jour", done: "Checklist mise à jour", reloadUndo: false, color: "#38bdf8" },
      update_company_field: { title: "Profil entreprise — Confirmation", btn: "Enregistrer", done: "Profil mis à jour", reloadUndo: false, color: "#fbbf24" },
    };
    const meta = metaByKind[kind] || { title: "Confirmation requise", btn: "Confirmer", done: "Action appliquée", reloadUndo: false, color: "#fbbf24" };
    card.style.borderColor = meta.color + "88";
    card.style.borderLeftWidth = "3px";
    const summary = prop.spoken_summary || meta.title;
    const chips = [];
    if (kind === "update_pricing") {
      if (p.line_costs_ht && typeof p.line_costs_ht === "object") {
        for (const [k, v] of Object.entries(p.line_costs_ht)) {
          if (v != null) chips.push(`Ligne ${k} → ${Number(v).toLocaleString("fr-FR")} DH HT`);
        }
      }
      if (p.logistics_cost_mad != null) chips.push(`Logistique → ${Number(p.logistics_cost_mad).toLocaleString("fr-FR")} DH HT`);
      if (p.target_margin_pct != null) chips.push(`Marge → ${Number(p.target_margin_pct)}%`);
      if (p.tva_rate != null) chips.push(`TVA → ${Number(p.tva_rate)}%`);
    } else if (kind === "set_reminder") {
      if (p.portal_id) chips.push(`Dossier #${p.portal_id}`);
      if (d.offset_days != null) chips.push(`J-${d.offset_days} avant clôture`);
      if (d.offset_hours != null) chips.push(`H-${d.offset_hours} avant clôture`);
      if (p.document_type_code) chips.push(`Pièce : ${p.document_type_code}`);
      if (p.when) {
        try {
          chips.push(new Date(p.when).toLocaleString("fr-FR", { timeZone: "Africa/Casablanca", dateStyle: "short", timeStyle: "short" }));
        } catch {
          chips.push(String(p.when).slice(0, 16));
        }
      }
    } else if (kind === "watch_entity") {
      const tMap = { tender: "Consultation", buyer: "Acheteur", competitor: "Concurrent" };
      chips.push(tMap[p.entity_type] || String(p.entity_type || ""));
      if (p.entity_label || p.entity_key) chips.push(String(p.entity_label || p.entity_key));
      if (d.triggers) chips.push(String(d.triggers));
    } else if (kind === "create_notification_rule") {
      const rp = p.rule_payload || d;
      if (rp.name) chips.push(String(rp.name));
      if (Array.isArray(rp.source_types) && rp.source_types.length) chips.push(rp.source_types.map((s) => String(s).toUpperCase()).join(" / "));
      if (Array.isArray(rp.include_keywords) && rp.include_keywords.length) chips.push("Mots: " + rp.include_keywords.slice(0, 3).join(", "));
      if (Array.isArray(rp.regions) && rp.regions.length) chips.push(rp.regions.slice(0, 2).join(", "));
      if (rp.max_estimation_mad != null) chips.push(`<= ${Number(rp.max_estimation_mad).toLocaleString("fr-FR")} DH`);
      if (rp.grouping_mode) chips.push(`Mode: ${rp.grouping_mode}`);
    } else if (kind === "cancel_reminder") {
      if (p.portal_id) chips.push(`Dossier #${p.portal_id}`);
      if (d.count) chips.push(`${d.count} rappel(s)`);
    } else if (kind === "update_notification_prefs" && p.updates) {
      for (const [k, v] of Object.entries(p.updates)) chips.push(`${k}: ${v}`);
    } else if (kind === "set_decision" && d.decision) {
      chips.push(String(d.decision));
    } else if (kind === "update_checklist" && d.item) {
      chips.push(`${d.item} → ${d.done ? "fait" : "à faire"}`);
    }
    const chipsHtml = chips.length
      ? `<div class="flex flex-wrap gap-1">${chips.map((c) => `<span class="px-1.5 py-0.5 rounded-md font-mono text-[10.5px] border" style="background: var(--chat-elevated); border-color: var(--chat-border); color: var(--chat-text);">${escapeHtml(c)}</span>`).join("")}</div>`
      : "";
    const warnHtml = d.clamped_warning
      ? `<div class="text-[10.5px]" style="color: #fbbf24;">${escapeHtml(d.clamped_warning)}</div>`
      : "";
    card.innerHTML = `
      <div class="text-xs font-bold flex items-center gap-1.5" style="color: ${meta.color};">
        <span>${escapeHtml(meta.title)}</span>
      </div>
      <div class="text-[11.5px] leading-relaxed" style="color: var(--chat-text);">${escapeHtml(summary)}</div>
      ${chipsHtml}
      ${warnHtml}
      <div class="flex flex-wrap items-center gap-2 pt-1" data-prop-actions>
        <button type="button" data-prop-confirm
                class="min-h-[34px] px-3 py-1 rounded-lg text-xs font-semibold"
                style="background: var(--chat-accent); color: var(--chat-accent-ink);">
          ✓ ${escapeHtml(meta.btn)}
        </button>
        <button type="button" data-prop-reject
                class="min-h-[34px] px-2.5 py-1 rounded-lg text-xs border"
                style="border-color: var(--chat-border); color: var(--chat-muted);">
          Annuler
        </button>
      </div>`;
    msgContainer.appendChild(card);
    scrollToBottom(true);

    const actionsRow = card.querySelector("[data-prop-actions]");
    const confirmBtn = card.querySelector("[data-prop-confirm]");
    const rejectBtn = card.querySelector("[data-prop-reject]");

    confirmBtn?.addEventListener("click", async () => {
      confirmBtn.disabled = true;
      confirmBtn.textContent = "Application…";
      try {
        const res = await fetch(`/api/agent/actions/${encodeURIComponent(prop.id)}/confirm`, {
          method: "POST",
          credentials: "same-origin",
          headers: authHeaders(true),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.ok === false) {
          throw new Error(data.detail || data.error || `Erreur (${res.status})`);
        }
        const appliedKind = prop.kind || (data.action && data.action.kind) || kind;
        const appliedPayload = (data.action && data.action.payload) ? data.action.payload : p;
        if (appliedKind === "update_pricing" && appliedPayload) {
          await applyUiAction({
            type: "update_pricing",
            ...appliedPayload,
            expand_annex_a: true,
            save: false,
          });
        }
        const notifLink = ["set_reminder", "cancel_reminder", "watch_entity", "create_notification_rule", "update_notification_prefs"].includes(appliedKind)
          ? ` <a href="/notifications" class="underline text-[10.5px]" style="color: var(--chat-muted);">Voir /notifications →</a>`
          : "";
        if (actionsRow) {
          actionsRow.innerHTML = `<span class="text-[11px] font-semibold" style="color: #34d399;">✓ ${escapeHtml(meta.done)}</span>${notifLink}
            <button type="button" data-prop-undo class="px-2 py-0.5 rounded-md text-[10.5px] border" style="border-color: var(--chat-border); color: var(--chat-muted);">↺ Annuler</button>`;
          actionsRow.querySelector("[data-prop-undo]")?.addEventListener("click", async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            btn.textContent = "Annulation…";
            try {
              const uRes = await fetch(`/api/agent/actions/${encodeURIComponent(prop.id)}/undo`, {
                method: "POST",
                credentials: "same-origin",
                headers: authHeaders(true),
              });
              const uData = await uRes.json().catch(() => ({}));
              if (uRes.ok && uData.ok !== false) {
                actionsRow.innerHTML = `<span class="text-[11px]" style="color: var(--chat-muted);">↺ Modification annulée${meta.reloadUndo ? " — actualisation…" : "."}</span>`;
                if (meta.reloadUndo) setTimeout(() => { try { location.reload(); } catch {} }, 600);
              } else {
                btn.disabled = false;
                btn.textContent = "↺ Annuler";
              }
            } catch {
              btn.disabled = false;
              btn.textContent = "↺ Annuler";
            }
          });
        }
      } catch (err) {
        confirmBtn.disabled = false;
        confirmBtn.textContent = `✓ ${meta.btn}`;
        showActionNotice(err?.message || "Impossible d'appliquer l'action.", "error");
      }
    });

    rejectBtn?.addEventListener("click", async () => {
      rejectBtn.disabled = true;
      try {
        await fetch(`/api/agent/actions/${encodeURIComponent(prop.id)}/reject`, {
          method: "POST",
          credentials: "same-origin",
          headers: authHeaders(true),
        });
      } catch {}
      card.innerHTML = `<div class="text-[11px]" style="color: var(--chat-muted);">Proposition annulée — aucune modification enregistrée.</div>`;
    });
  }

  async function applyUiAction(action) {
    if (!action || typeof action !== "object") return;
    if (action.type === "switch_sector" && action.profile_slug) {
      const nextSlug = String(action.profile_slug).trim();
      if (nextSlug && nextSlug !== "all") {
        activeProfileSlug = nextSlug;
        if (window.BergagAPI && typeof window.BergagAPI.setActiveProfile === "function") {
          window.BergagAPI.setActiveProfile(nextSlug);
        } else {
          window.dispatchEvent(new CustomEvent("bergag:profile-changed", { detail: { profile_slug: nextSlug } }));
        }
        syncProfileBadgeFromApp(nextSlug);
        showActionNotice(`Secteur activé : ${action.profile_name || nextSlug}`, "info");
      }
      return;
    }
    if (action.type === "start_analysis") {
      if (!action.run_endpoint) {
        showActionNotice("Impossible de lancer l'analyse : point d'entrée manquant pour cette offre.", "error");
        return;
      }
      startAnalysisInline(action);
      return;
    }
    if (action.type === "apply_feed_filters") {
      const hostEl = document.querySelector('[x-data*="dashboardApp"]');
      const vm = (hostEl && window.Alpine && typeof window.Alpine.$data === "function")
        ? window.Alpine.$data(hostEl)
        : null;
      const summary = action.summary || {};
      const cntTxt = (typeof summary.total === "number")
        ? ` · ${summary.total} résultat(s) (${summary.bdc ?? 0} BDC / ${summary.ao ?? 0} AO)`
        : "";
      const labelTxt = `${action.label || "Filtres offres"}${cntTxt}`;
      const navUrl = (action.url && String(action.url).startsWith("/")) ? String(action.url) : "/app";
      clearEmptyState();

      if (vm && typeof vm.applyAgentFilters === "function") {
        const card = document.createElement("div");
        card.className = "rounded-xl p-2.5 border text-[11.5px] flex items-center justify-between gap-2";
        card.style.background = "var(--chat-elevated)";
        card.style.borderColor = "rgba(16,185,129,0.5)";
        card.style.color = "var(--chat-text)";

        if (action.auto === false) {
          card.innerHTML = `<span class="min-w-0 truncate font-medium">🔎 ${escapeHtml(labelTxt)}</span>
            <button type="button" data-apply-filters class="px-2.5 py-1 rounded text-[10.5px] font-semibold shrink-0" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Appliquer ces filtres</button>`;
          card.querySelector("[data-apply-filters]")?.addEventListener("click", async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            btn.textContent = "Application…";
            const snap = await vm.applyAgentFilters({ mode: "replace", filters: action.filters || {}, url: navUrl, scrollToResults: true });
            const undoAction = (snap && snap.previous)
              ? async () => { await vm.applyAgentFilters({ mode: "replace", filters: snap.previous, scrollToResults: false }); }
              : null;
            if (window.innerWidth < 768) {
              enterMobilePeek(`✓ ${labelTxt}`, undoAction);
            }
            btn.textContent = "✓ Appliqué";
            if (undoAction) {
              const undoBtn = document.createElement("button");
              undoBtn.type = "button";
              undoBtn.className = "px-2 py-0.5 rounded border text-[10px] shrink-0";
              undoBtn.style.borderColor = "var(--chat-border)";
              undoBtn.style.color = "var(--chat-muted)";
              undoBtn.textContent = "Annuler";
              undoBtn.addEventListener("click", async () => {
                await undoAction();
                undoBtn.remove();
              });
              card.appendChild(undoBtn);
            }
          });
        } else {
          const snap = await vm.applyAgentFilters({ mode: action.mode || "replace", filters: action.filters || {}, url: navUrl, scrollToResults: true });
          const undoAction = (snap && snap.previous)
            ? async () => { await vm.applyAgentFilters({ mode: "replace", filters: snap.previous, scrollToResults: false }); }
            : null;
          if (window.innerWidth < 768) {
            enterMobilePeek(`✓ ${labelTxt}`, undoAction);
          }
          card.innerHTML = `<span class="min-w-0 truncate font-medium">✓ Filtres appliqués : ${escapeHtml(labelTxt)}</span>
            <span class="flex items-center gap-1.5 shrink-0">
              <button type="button" data-peek-results class="md:hidden px-2 py-0.5 rounded text-[10px] font-semibold" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Voir</button>
              <button type="button" data-undo-filters class="px-2 py-0.5 rounded border text-[10.5px]" style="border-color: var(--chat-border); color: var(--chat-muted);">Annuler</button>
            </span>`;
          card.querySelector("[data-peek-results]")?.addEventListener("click", () => {
            enterMobilePeek(`✓ ${labelTxt}`, undoAction);
          });
          card.querySelector("[data-undo-filters]")?.addEventListener("click", async (ev) => {
            if (!undoAction) return;
            await undoAction();
            peekUndoFn = null;
            ev.currentTarget.textContent = "Annulé";
            ev.currentTarget.disabled = true;
          });
        }
        msgContainer.appendChild(card);
        scrollToBottom(true);
      } else {
        const card = document.createElement("div");
        card.className = "rounded-xl p-2.5 border text-[11.5px] flex items-center justify-between gap-2";
        card.style.background = "var(--chat-elevated)";
        card.style.borderColor = "rgba(16,185,129,0.5)";
        card.style.color = "var(--chat-text)";
        card.innerHTML = `<span class="min-w-0 truncate font-medium">🔎 ${escapeHtml(labelTxt)}</span>
          <a href="${escapeHtml(navUrl)}" class="px-2.5 py-1 rounded text-[10.5px] font-semibold shrink-0" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Ouvrir</a>`;
        msgContainer.appendChild(card);
        scrollToBottom(true);
      }
      return;
    }
    if (action.type === "open_doc" && action.url && String(action.url).startsWith("/") && !String(action.url).startsWith("//")) {
      const docUrl = String(action.url);
      const label = `${action.file_name || "Document"}${action.page ? ` · p.${action.page}` : ""}`;
      clearEmptyState();
      const docCard = document.createElement("div");
      docCard.className = "rounded-xl p-2.5 border text-[11.5px] flex items-center justify-between gap-2";
      docCard.style.background = "var(--chat-elevated)";
      docCard.style.borderColor = "rgba(56,189,248,0.45)";
      docCard.style.color = "var(--chat-text)";
      docCard.innerHTML = `<span class="truncate font-medium">📄 ${escapeHtml(label)}</span>
        <a href="${escapeHtml(docUrl)}" target="_blank" rel="noopener" class="px-2 py-0.5 rounded text-[10.5px] font-semibold shrink-0" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Ouvrir</a>`;
      msgContainer.appendChild(docCard);
      scrollToBottom(true);
      try {
        window.dispatchEvent(new CustomEvent("bergag:open-doc", { detail: { portal_id: action.portal_id, file_name: action.file_name, page: action.page, highlight_text: action.highlight_text, url: docUrl } }));
      } catch (_) {}
      return;
    }
    if (action.type === "navigate" && action.url && String(action.url).startsWith("/")) {
      const navUrl = String(action.url);
      let samePageOnlyGuide = false;
      try {
        const parsedNav = new URL(navUrl, location.origin);
        samePageOnlyGuide =
          Boolean(action.guide && action.guide.target) &&
          parsedNav.pathname === location.pathname &&
          !parsedNav.searchParams.get("action") &&
          !parsedNav.searchParams.get("doc");
      } catch {}
      if (samePageOnlyGuide) {
        queuePendingUiGuide(action.guide, navUrl);
        consumePendingUiGuideIfAny();
        return;
      }
      let cancelled = false;
      clearEmptyState();
      const navCard = document.createElement("div");
      navCard.className = "rounded-xl p-2.5 border text-[11.5px] flex items-center justify-between gap-2";
      navCard.style.background = "var(--chat-elevated)";
      navCard.style.borderColor = "rgba(16,185,129,0.5)";
      navCard.style.color = "var(--chat-text)";
      navCard.innerHTML = `<span class="truncate font-medium">Ouverture : ${escapeHtml(action.label || navUrl)}</span>
        <span class="flex items-center gap-1.5 shrink-0">
          <button type="button" data-nav-cancel class="px-2 py-0.5 rounded border text-[10.5px]" style="border-color: var(--chat-border); color: var(--chat-muted);">Annuler</button>
          <a href="${escapeHtml(navUrl)}" class="px-2 py-0.5 rounded text-[10.5px] font-semibold" style="background: var(--chat-accent); color: var(--chat-accent-ink);">Ouvrir</a>
        </span>`;
      navCard.querySelector("[data-nav-cancel]")?.addEventListener("click", () => {
        cancelled = true;
        navCard.remove();
      });
      msgContainer.appendChild(navCard);
      scrollToBottom(true);
      if (action.auto !== false) {
        setTimeout(() => {
          if (cancelled) return;
          try {
            if (window.BergagLiveVoice && typeof window.BergagLiveVoice.persistForNavigation === "function") {
              window.BergagLiveVoice.persistForNavigation(navUrl);
            }
            if (threadId) sessionStorage.setItem(LAST_THREAD_KEY, String(threadId));
            // Keep active thread across the redirect without silently wiping it
            sessionStorage.setItem("bergag_agent_keep_thread_once", "1");
            if (action.guide) queuePendingUiGuide(action.guide, navUrl);
            persistOpenState(true);
          } catch {}
          location.href = navUrl;
        }, 1100);
      } else if (action.guide) {
        navCard.querySelector("a[href]")?.addEventListener("click", () => {
          try {
            if (window.BergagLiveVoice && typeof window.BergagLiveVoice.persistForNavigation === "function") {
              window.BergagLiveVoice.persistForNavigation(navUrl);
            }
            if (threadId) sessionStorage.setItem(LAST_THREAD_KEY, String(threadId));
            sessionStorage.setItem("bergag_agent_keep_thread_once", "1");
            queuePendingUiGuide(action.guide, navUrl);
            persistOpenState(true);
          } catch {}
        });
      }
      return;
    }
    // Safe navigation-only split-sheet moves (NEVER triggers Je postule / saveCustomPricing)
    if (action.type === "navigate_sheet" || (!action.type && (action.state === "split" || action.target))) {
      if (action.state === "split" && window.innerWidth < 768) {
        setMobileSheetState("split");
      }
      if (typeof action.target === "string" && /^[a-zA-Z0-9_-]{1,80}$/.test(action.target)) {
        const el = document.getElementById(action.target);
        if (el) {
          lastCitedTargetId = action.target;
          refreshSheetContextBtn();
          el.scrollIntoView({ behavior: "smooth", block: "center" });
          el.classList.add("ring-2", "ring-emerald-400");
          setTimeout(() => el.classList.remove("ring-2", "ring-emerald-400"), 2400);
        } else {
          showActionNotice("La section demandée n'est pas affichée sur cette page.", "warn");
        }
      }
      return;
    }
    if (action.type !== "update_pricing") return;
    if (action.portal_id && portalId && Number(action.portal_id) !== Number(portalId)) {
      showActionNotice("Cette mise à jour de chiffrage concerne une autre offre.", "warn");
      return;
    }
    try {
      const hostEl = document.querySelector('[x-data*="avisDetailPage"], [x-data*="aoDetailPage"]');
      if (!hostEl || !window.Alpine || typeof window.Alpine.$data !== "function") {
        showActionNotice("Ouvrez la fiche de l'offre (/avis ou /ao) pour appliquer cette mise à jour de chiffrage en direct.", "warn");
        return;
      }
      const vm = window.Alpine.$data(hostEl);
      if (!vm) {
        showActionNotice("Impossible de trouver le simulateur de chiffrage sur cette page.", "error");
        return;
      }

      // Always expand Annexe A even if hidden/collapsed
      if (action.expand_annex_a !== false && "accPricing" in vm) {
        vm.accPricing = true;
      }

      // Ensure line items exist before patching
      if (action.line_costs_ht && typeof action.line_costs_ht === "object" && Array.isArray(vm.pricingLines)) {
        for (const [rawKey, rawVal] of Object.entries(action.line_costs_ht)) {
          const val = Number(rawVal);
          if (!Number.isFinite(val) || val < 0) continue;
          const kStr = String(rawKey).trim();
          const kNum = parseInt(kStr, 10);
          const targetLine = vm.pricingLines.find((ln, idx) => {
            if (String(ln.key) === kStr) return true;
            if (!Number.isNaN(kNum) && Number(ln.item_order) === kNum) return true;
            if (!Number.isNaN(kNum) && (idx + 1) === kNum) return true;
            return false;
          });
          if (targetLine) {
            targetLine.unit_cost_ht = val;
          }
        }
      }

      if (action.logistics_cost_mad !== null && action.logistics_cost_mad !== undefined) {
        const lg = Number(action.logistics_cost_mad);
        if (Number.isFinite(lg) && lg >= 0) vm.logisticsCostMad = lg;
      }
      if (action.target_margin_pct !== null && action.target_margin_pct !== undefined) {
        const mg = Number(action.target_margin_pct);
        if (Number.isFinite(mg) && mg >= 0 && mg <= 80) vm.targetMarginPct = mg;
      }
      if (action.tva_rate !== null && action.tva_rate !== undefined) {
        const tv = Number(action.tva_rate);
        if (Number.isFinite(tv) && tv >= 0 && tv <= 30) vm.tvaRate = tv;
      }

      if (typeof vm.recalculatePricing === "function") {
        vm.recalculatePricing();
      }

      // Smooth scroll + highlight flash on Annexe A card
      setTimeout(() => {
        const card = document.getElementById("annex-pricing-card");
        if (card) {
          card.scrollIntoView({ behavior: "smooth", block: "center" });
          card.style.boxShadow = "0 0 0 3px rgba(16, 185, 129, 0.7)";
          setTimeout(() => { card.style.boxShadow = ""; }, 1800);
        }
      }, 120);

      if (action.save !== false && typeof vm.saveCustomPricing === "function") {
        await vm.saveCustomPricing();
      }
    } catch (err) {
      console.warn("Mostachar applyUiAction failed:", err);
      showActionNotice("La mise à jour automatique du chiffrage a échoué — vérifiez les montants dans l'Annexe A.", "error");
    }
  }

  window.BergagAgentApplyUiAction = applyUiAction;

  async function sendMessage(text, opts = {}) {
    const content = String(text || "").trim();
    const deepenMessageId = opts && opts.deepenMessageId ? String(opts.deepenMessageId) : null;
    if (!content || isStreaming) return;
    if (!navigator.onLine) {
      offlineBar?.classList.remove("hidden");
      return;
    }
    offlineBar?.classList.add("hidden");

    lastUserPrompt = content;
    if (stopDictationCtrl && stopDictationCtrl.isActive()) {
      stopDictationCtrl.cancel();
    }
    const ctaBarHide = document.getElementById("bergag-agent-dictate-ctas");
    if (ctaBarHide) { ctaBarHide.classList.add("hidden"); ctaBarHide.innerHTML = ""; }
    hideInsightsDrawer();
    input.value = "";
    localStorage.removeItem(draftKey);
    autoGrowInput();

    const tid = await ensureThread();
    if (!tid) {
      appendErrorCard({
        code: agentDisabledReason === "AGENT_DISABLED" ? "AGENT_DISABLED" : "INTERNAL",
        retryable: false,
        message: lastThreadErrorMessage || "Impossible d'ouvrir la conversation.",
      });
      return;
    }

    appendMessage({ role: "user", content, created_at: new Date().toISOString() });
    messageCount += 1;

    isStreaming = true;
    setStatus("thinking", "Réflexion…");
    sendBtn.disabled = true;

    const activity = document.createElement("div");
    activity.className = "flex items-center gap-2.5 text-xs px-2.5 py-1.5 rounded-xl border w-fit max-w-full";
    activity.style.background = "var(--chat-elevated)";
    activity.style.borderColor = "var(--chat-border)";
    activity.style.color = "var(--chat-muted)";
    if (msAvatar) {
      const mini = msAvatar.cloneNode(true);
      mini.id = "ms-activity-avatar";
      mini.style.width = "26px";
      mini.style.height = "26px";
      _MS_STATES.forEach((cls) => mini.classList.remove(cls));
      mini.classList.add("is-thinking");
      activity.appendChild(mini);
    } else {
      const dot = document.createElement("span");
      dot.className = "w-2 h-2 rounded-full bg-amber-400 animate-pulse shrink-0";
      activity.appendChild(dot);
    }
    const activityTextNode = document.createElement("span");
    activityTextNode.textContent = "Analyse du bordereau et du dossier…";
    activity.appendChild(activityTextNode);
    msgContainer.appendChild(activity);
    scrollToBottom(true);

    abortCtrl = new AbortController();
    let gotErrorEvent = null;
    const turnCitations = [];

    try {
      const res = await fetch(`/api/agent/threads/${tid}/messages`, {
        method: "POST",
        credentials: "same-origin",
        headers: authHeaders(true),
        signal: abortCtrl.signal,
        body: JSON.stringify({
          content,
          idempotency_key: makeIdempotencyKey(),
          viewport_hint: window.innerWidth < 768 ? "mobile" : "desktop",
          active_profile_slug: activeProfileSlug || null,
          lot_num: lotSelect && lotSelect.value ? Number(lotSelect.value) : null,
          page_ctx: getCurrentPageCtx(),
          ...(deepenMessageId ? { deepen_message_id: deepenMessageId } : {}),
        }),
      });
      if (!res.ok) {
        let msg =
          res.status >= 500
            ? "Je rencontre un souci momentané pour traiter cette question. Réessayez dans quelques secondes ou consultez directement le rapport de l'offre."
            : res.status === 429
            ? "Plafond quotidien atteint pour l'assistant. Réessayez demain ou utilisez la page d'analyse."
            : "Impossible de traiter cette demande pour le moment. Réessayez dans un instant.";
        try {
          const e = await res.json();
          if (e.detail && typeof e.detail === "string") msg = e.detail;
        } catch {}
        activity.remove();
        appendErrorCard({ code: res.status === 429 ? "QUOTA_DAILY" : "INTERNAL", retryable: res.status >= 500, message: msg });
        return;
      }

      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      let asstMsg = null;
      let pendingStartAnalysis = null;
      let turnFollowups = null;
      let turnDecision = null;
      let turnActionProposals = [];
      let turnAppliedPricing = [];
      const turnRisks = [];
      const turnCards = [];
      const turnConfirms = [];
      const activityTextEl = activityTextNode;
      const handlers = {
        error: (d) => {
          gotErrorEvent = d;
          setMoustasharState("is-uncertain");
        },
        status: (d) => {
          if (!d) return;
          if (d.label && activityTextEl) activityTextEl.textContent = d.label;
          if (d.step) {
            const msNext = mapAgentStepToMascotState(d.step);
            setMoustasharState(msNext);
            if (statusText && d.label) {
              statusText.textContent = d.label.length > 26 ? d.label.slice(0, 25) + "…" : d.label;
            }
          }
        },
        credit_estimate: (d) => {
          window.__BERGAG_LAST_CREDIT_ESTIMATE__ = d;
        },
        credit_receipt: (d) => {
          window.__BERGAG_LAST_CREDIT_RECEIPT__ = d;
        },
        analysis_cta: (d) => { renderAnalysisBar(d); },
        context_update: (d) => { applyContextUpdate(d); },
        decision_suggestion: (d) => { turnDecision = d; },
        risk_flag: (d) => { if (d) turnRisks.push(d); },
        entity_card: (d) => { if (d) turnCards.push(d); },
        confirm_action: (d) => { if (d) turnConfirms.push(d); },
        action_proposed: (d) => { if (d && d.id) turnActionProposals.push(d); },
        action_applied: (d) => {
          if (d && d.kind === "update_pricing" && d.payload) {
            turnAppliedPricing.push(d.payload);
          }
        },
        action_rejected: () => {
          showActionNotice("Modification annulée — aucune valeur changée.", "info");
        },
        action_undone: (d) => {
          if (d && d.kind === "update_pricing") {
            showActionNotice("Modification annulée — actualisation de Annexe A…", "info");
            setTimeout(() => { try { location.reload(); } catch {} }, 600);
          }
        },
        ui_action: (d) => {
          if (d && d.type === "start_analysis") {
            pendingStartAnalysis = d;
          } else {
            applyUiAction(d);
          }
        },
        message: (d) => { asstMsg = d; },
        citation: (d) => {
          turnCitations.push(d);
          allCitations.push(d);
        },
        followups: (d) => {
          if (d && Array.isArray(d.items)) turnFollowups = d.items;
        },
        usage: (d) => {
          window.__BERGAG_LAST_AGENT_USAGE__ = d;
        },
      };
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const chunks = buf.split("\n\n");
        buf = chunks.pop() || "";
        for (const ch of chunks) {
          const evMatch = ch.match(/^event:\s*(\S+)/m);
          const dataMatch = ch.match(/^data:\s*(.+)$/m);
          if (!evMatch || !dataMatch) continue;
          const ev = evMatch[1];
          let data;
          try {
            data = JSON.parse(dataMatch[1]);
          } catch {
            continue;
          }
          (handlers[ev] || (() => {}))(data);
        }
      }
      activity.remove();
      if (gotErrorEvent) {
        appendErrorCard(gotErrorEvent);
        setMoustasharState("is-uncertain");
      } else if (asstMsg) {
        appendMessage(asstMsg, turnCitations);
        if (turnAppliedPricing.length > 0) {
          setMoustasharState("is-dossier-ready");
        } else if (!pendingStartAnalysis) {
          setMoustasharState("is-ready");
        }
        if (pendingStartAnalysis) {
          startAnalysisInline(pendingStartAnalysis);
          pendingStartAnalysis = null;
        }
        if (turnCards.length || turnRisks.length || turnDecision) {
          setLatestInsights({
            entity_cards: turnCards,
            risk_flags: turnRisks,
            decision_suggestion: turnDecision,
          });
        }
        turnConfirms.forEach((ca) => appendConfirmActionCard(ca));
        turnActionProposals.forEach((prop) => appendActionProposalCard(prop));
        for (const pPayload of turnAppliedPricing) {
          applyUiAction({
            type: "update_pricing",
            ...pPayload,
            expand_annex_a: true,
            save: false,
          });
        }
        messageCount += 1;
        updateSourcesUI();
        renderQuickFollowups(turnFollowups);
        if (panel.classList.contains("hidden") || (window.innerWidth < 768 && mobileSheetState === "closed")) {
          setUnreadState(true);
        }
      }
    } catch (e) {
      activity.remove();
      if (e.name !== "AbortError") {
        appendErrorCard({ code: "PROVIDER_UNAVAILABLE", retryable: true, message: "Connexion interrompue. Vous pouvez réessayer." });
        setMoustasharState("is-uncertain");
      } else {
        setMoustasharState("is-idle");
      }
    } finally {
      isStreaming = false;
      abortCtrl = null;
      sendBtn.disabled = !input.value.trim();
      loadHealth();
    }
  }

  async function loadThreadHistory(tid) {
    if (!tid) return;
    try {
      const res = await fetch(`/api/agent/threads/${tid}/messages`, {
        credentials: "same-origin",
        headers: authHeaders(),
      });
      if (!res.ok) {
        console.warn("Mostachar history load failed", res.status);
        return;
      }
      const data = await res.json();
      const msgs = Array.isArray(data.messages) ? data.messages : [];
      if (!msgs.length) {
        resetInsightsBar();
        renderEmptyState();
        return;
      }
      destroyEmptyMascot();
      msgContainer.innerHTML = "";
      allCitations = [];
      let lastFollowups = null;
      let latestInsights = null;
      let prevWasVoice = false;
      const lastAsstIdx = msgs.reduce((acc, m, idx) => (m.role === "assistant" ? idx : acc), -1);
      msgs.forEach((m, idx) => {
        const cits = Array.isArray(m.citations) ? m.citations : [];
        cits.forEach((c) => allCitations.push(c));
        if (m.is_voice && !prevWasVoice) {
          appendVoiceDivider(formatTime(m.created_at));
        }
        prevWasVoice = Boolean(m.is_voice);
        appendMessage(m, cits, { isLast: idx === lastAsstIdx });
        if (Array.isArray(m.voice_cards) && m.voice_cards.length && window.BergagLiveVoice?.renderVisualCard) {
          m.voice_cards.forEach((vc) => window.BergagLiveVoice.renderVisualCard(vc));
        }
        const ui = m.ui_cards && typeof m.ui_cards === "object" ? m.ui_cards : null;
        if (ui) {
          const hasEC = Array.isArray(ui.entity_cards) && ui.entity_cards.length > 0;
          const hasRF = Array.isArray(ui.risk_flags) && ui.risk_flags.length > 0;
          const hasDS = Boolean(ui.decision_suggestion);
          if (hasEC || hasRF || hasDS) {
            latestInsights = {
              entity_cards: hasEC ? ui.entity_cards : (latestInsights?.entity_cards || []),
              risk_flags: hasRF ? ui.risk_flags : (latestInsights?.risk_flags || []),
              decision_suggestion: hasDS ? ui.decision_suggestion : (latestInsights?.decision_suggestion || null),
            };
          }
          if (Array.isArray(ui.confirm_actions)) {
            ui.confirm_actions.forEach((ca) => appendConfirmActionCard(ca));
          }
          if (Array.isArray(ui.action_proposals)) {
            ui.action_proposals.forEach((prop) => appendActionProposalCard(prop));
          }
          if (Array.isArray(ui.followups) && ui.followups.length) {
            lastFollowups = ui.followups;
          }
        }
      });
      if (latestInsights) {
        setLatestInsights(latestInsights);
      } else {
        resetInsightsBar();
      }
      messageCount = msgs.length;
      updateSourcesUI();
      renderQuickFollowups(lastFollowups);
    } catch {}
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && threadId && !isStreaming && !panel.classList.contains("hidden")) {
      loadThreadHistory(threadId);
    }
  });

  const OPEN_STATE_KEY = "bergag_agent_open";
  const LAST_PORTAL_KEY = "bergag_agent_last_portal_id";
  const PINNED_PORTAL_KEY = "bergag_agent_pinned_portal_id";
  const LAST_THREAD_KEY = "bergag_agent_last_thread_id";

  function isSupportingPage(pathname) {
    const p = String(pathname || "");
    return p === "/" || /^\/(app|documents|radar|pipeline|notifications|tuner|comparateur|offres|admin|profile|pricing|help)(\/|$)/.test(p) || /^\/dossier\/\d+/.test(p);
  }

  function getCurrentPageCtx() {
    const activeModalCtx = (typeof window !== "undefined" && window.__BERGAG_ACTIVE_MODAL_CTX__) ? String(window.__BERGAG_ACTIVE_MODAL_CTX__) : "";
    if (activeModalCtx) return activeModalCtx.slice(0, 500);
    const p = String(location.pathname || "/");
    if (p === "/" || p === "/app" || p.startsWith("/offres")) {
      try {
        const hostEl = document.querySelector('[x-data*="dashboardApp"]');
        const vm = (hostEl && window.Alpine && typeof window.Alpine.$data === "function")
          ? window.Alpine.$data(hostEl)
          : null;
        if (vm && typeof vm.getAgentFilterSnapshot === "function") {
          const snap = vm.getAgentFilterSnapshot();
          if (snap) return `${p}?${snap}`.slice(0, 500);
        }
      } catch (_) {}
    }
    return `${p}${location.search || ""}`.slice(0, 500);
  }
  window.BergagGetLivePageCtx = getCurrentPageCtx;

  function formatPageChipLabel(pageCtx) {
    try {
      const u = new URL(pageCtx, location.origin);
      const p = decodeURIComponent(u.pathname || "");
      if (p === "/" || p === "/app" || p.startsWith("/offres")) {
        const bits = [];
        const st = u.searchParams.get("source_type");
        if (st && st !== "all") bits.push(st.toUpperCase());
        const q = u.searchParams.get("q") || u.searchParams.get("search");
        if (q) bits.push(`«${q.slice(0, 18)}»`);
        const aot = u.searchParams.get("ao_type");
        if (aot && aot !== "all") bits.push(aot.replace(/_/g, " "));
        const reg = u.searchParams.get("region");
        if (reg && reg !== "all") bits.push(reg);
        return bits.length ? `Filtres · ${bits.slice(0, 2).join(" · ")}` : "";
      }
      const mBuyer = p.match(/^\/radar\/acheteur\/([^/]+)/i);
      if (mBuyer) {
        const yr = u.searchParams.get("b_year") || u.searchParams.get("year");
        const nm = mBuyer[1].length > 26 ? mBuyer[1].slice(0, 25) + "…" : mBuyer[1];
        return `Acheteur · ${nm}${yr ? " · " + yr : ""}`;
      }
      const mComp = p.match(/^\/radar\/concurrent\/([^/]+)/i);
      if (mComp) {
        const yr = u.searchParams.get("c_year") || u.searchParams.get("year");
        const nm = mComp[1].length > 26 ? mComp[1].slice(0, 25) + "…" : mComp[1];
        return `Concurrent · ${nm}${yr ? " · " + yr : ""}`;
      }
      if (p.startsWith("/documents")) {
        const doc = u.searchParams.get("doc");
        const tab = u.searchParams.get("tab");
        return doc ? `Coffre · ${doc}` : (tab ? `Coffre · ${tab}` : "Coffre Documents");
      }
      if (p.startsWith("/pipeline")) return "Mes Dossiers";
      if (/^\/dossier\/\d+\/preparer/i.test(p)) return "Préparation";
      if (p.startsWith("/tuner") || p.startsWith("/admin/profil-entreprise") || p.startsWith("/admin/company-profile")) return "Entreprise";
      if (p.startsWith("/radar")) return "Radar";
      return "";
    } catch (_) {
      return "";
    }
  }

  function renderDualContextChips(pinnedPid, pageCtx) {
    if (!msgContainer) return;
    let bar = msgContainer.parentElement && msgContainer.parentElement.querySelector("[data-dual-ctx-bar]");
    const pageLabel = formatPageChipLabel(pageCtx);
    const hasPinned = Boolean(pinnedPid);
    if (!hasPinned && !pageLabel) {
      if (bar) bar.remove();
      return;
    }
    if (!bar) {
      bar = document.createElement("div");
      bar.setAttribute("data-dual-ctx-bar", "1");
      bar.className = "px-3 py-1.5 flex flex-wrap items-center gap-1.5 text-[11px] shrink-0 border-b";
      bar.style.cssText = "border-color: var(--chat-border); background: var(--chat-elevated);";
      msgContainer.parentElement.insertBefore(bar, msgContainer);
    }
    bar.innerHTML = "";
    if (hasPinned) {
      const chip = document.createElement("span");
      chip.className = "inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium";
      chip.style.cssText = "background: rgba(16,185,129,0.14); color: var(--chat-accent); border: 1px solid rgba(16,185,129,0.35);";
      chip.textContent = `Offre #${pinnedPid}`;
      if (isSupportingPage(location.pathname)) {
        const unpin = document.createElement("button");
        unpin.type = "button";
        unpin.setAttribute("aria-label", "Détacher l'offre");
        unpin.title = "Détacher l'offre et passer en discussion générale";
        unpin.className = "ml-0.5 leading-none opacity-80 hover:opacity-100";
        unpin.textContent = "×";
        unpin.onclick = () => {
          try {
            sessionStorage.removeItem(PINNED_PORTAL_KEY);
            sessionStorage.removeItem(LAST_THREAD_KEY);
            sessionStorage.setItem(LAST_PORTAL_KEY, "");
          } catch (_) {}
          threadId = null;
          if (window.BergagLiveVoice && window.BergagLiveVoice.setThreadId) {
            window.BergagLiveVoice.setThreadId(null);
          }
          renderDualContextChips(null, getCurrentPageCtx());
          openPanel();
        };
        chip.appendChild(unpin);
      }
      bar.appendChild(chip);
    }
    if (pageLabel) {
      const pChip = document.createElement("span");
      pChip.className = "inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium truncate max-w-[260px]";
      pChip.style.cssText = "background: rgba(59,130,246,0.12); color: var(--chat-text); border: 1px solid rgba(59,130,246,0.32);";
      pChip.textContent = pageLabel;
      pChip.title = pageLabel;
      bar.appendChild(pChip);
    }
  }

  window.addEventListener("bergag:radar-context", (e) => {
    const nextCtx = (e && e.detail && e.detail.page_ctx) || getCurrentPageCtx();
    let pinned = portalId || null;
    if (!pinned && isSupportingPage(location.pathname)) {
      try { pinned = sessionStorage.getItem(PINNED_PORTAL_KEY) || null; } catch (_) {}
    }
    renderDualContextChips(pinned, nextCtx);
  });

  function showContextSwitchBanner(prevPortalId, curPortalId) {
    if (!msgContainer) return;
    const oldBanner = msgContainer.querySelector("[data-context-switch-banner]");
    if (oldBanner) oldBanner.remove();
    const banner = document.createElement("div");
    banner.setAttribute("data-context-switch-banner", "1");
    banner.className = "mx-1 mb-2 px-3 py-2 rounded-xl text-[11.5px] leading-snug border";
    banner.style.cssText = "background: rgba(16,185,129,0.10); border-color: rgba(16,185,129,0.35); color: var(--chat-text);";
    if (curPortalId && prevPortalId) {
      banner.textContent = `Contexte changé : vous consultez maintenant l'offre #${curPortalId} (précédente : #${prevPortalId}). Les réponses sont adaptées à cette nouvelle consultation.`;
    } else if (curPortalId && !prevPortalId) {
      banner.textContent = `Contexte changé : conversation liée à l'offre #${curPortalId}.`;
    } else if (!curPortalId && prevPortalId) {
      banner.textContent = `Contexte changé : discussion générale (offre précédente : #${prevPortalId}).`;
    } else {
      return;
    }
    msgContainer.prepend(banner);
  }

  async function openPanel(initialMobileState = "expanded", opts = {}) {
    isMinimizedCall = false;
    if (window.BergagLiveVoice && typeof window.BergagLiveVoice.restoreFromDock === "function") {
      window.BergagLiveVoice.restoreFromDock();
    }
    if (window.innerWidth >= 768) {
      panel.classList.remove("hidden");
    }
    backdrop.classList.toggle("hidden", window.innerWidth >= 1280 || window.innerWidth < 768);
    setUnreadState(false);
    persistOpenState(true);
    if (window.innerWidth < 768) {
      setMobileSheetState(initialMobileState === "split" ? "split" : "expanded", {
        pushHistory: opts.pushHistory,
        instant: Boolean(opts.instant),
        scrollPage: opts.scrollPage,
      });
    } else {
      syncDockAndViewport();
    }
    const saved = localStorage.getItem(draftKey);
    if (saved && !input.value) {
      input.value = saved;
      autoGrowInput();
    }
    if (!historyLoaded) {
      renderEmptyState();
      historyLoaded = true;
    }
    loadHealth();
    await loadAgentContext();

    // Dual-Context continuity: keep active conversation thread intact across agent-requested navigations!
    let prevPortalRaw = null;
    let pinnedRaw = null;
    let keepThreadOnce = false;
    try {
      prevPortalRaw = sessionStorage.getItem(LAST_PORTAL_KEY);
      pinnedRaw = sessionStorage.getItem(PINNED_PORTAL_KEY);
      keepThreadOnce = sessionStorage.getItem("bergag_agent_keep_thread_once") === "1";
      if (keepThreadOnce) sessionStorage.removeItem("bergag_agent_keep_thread_once");
    } catch {}
    const onSupportingPage = isSupportingPage(location.pathname);
    let effectivePortalId = portalId ? String(portalId) : "";
    if (portalId) {
      if (!keepThreadOnce || !pinnedRaw) {
        pinnedRaw = String(portalId);
        try { sessionStorage.setItem(PINNED_PORTAL_KEY, pinnedRaw); } catch {}
      } else {
        effectivePortalId = String(pinnedRaw);
      }
    } else if (onSupportingPage && pinnedRaw) {
      effectivePortalId = String(pinnedRaw);
    } else if (!onSupportingPage) {
      pinnedRaw = null;
      try { sessionStorage.removeItem(PINNED_PORTAL_KEY); } catch {}
    }
    const portalChanged = !keepThreadOnce && prevPortalRaw !== null && prevPortalRaw !== effectivePortalId;
    try { sessionStorage.setItem(LAST_PORTAL_KEY, effectivePortalId); } catch {}
    if (portalChanged) {
      threadId = null;
      allCitations = [];
      messageCount = 0;
    }
    renderDualContextChips(effectivePortalId || null, getCurrentPageCtx());

    // When agent navigated user to a detail page while keeping their old thread, offer explicit 1-click context switch
    if (keepThreadOnce && portalId && String(portalId) !== String(effectivePortalId)) {
      const oldChipBar = msgContainer?.parentElement?.querySelector("[data-dual-ctx-bar]");
      if (oldChipBar && !oldChipBar.querySelector("[data-switch-portal-ctx]")) {
        const sw = document.createElement("button");
        sw.type = "button";
        sw.setAttribute("data-switch-portal-ctx", "1");
        sw.className = "ml-auto px-2 py-0.5 rounded-full text-[10.5px] font-semibold border border-emerald-500/50 bg-emerald-500/15 text-emerald-300 hover:bg-emerald-500/25";
        sw.textContent = `Basculer sur #${portalId}`;
        sw.onclick = () => {
          try {
            sessionStorage.setItem(PINNED_PORTAL_KEY, String(portalId));
            sessionStorage.setItem(LAST_PORTAL_KEY, String(portalId));
            sessionStorage.removeItem(LAST_THREAD_KEY);
          } catch {}
          threadId = null;
          allCitations = [];
          messageCount = 0;
          openPanel(undefined, { isRestore: false });
        };
        oldChipBar.appendChild(sw);
      }
    }

    // Always restore active/latest thread across page navigations (so moving between pages never wipes chat)
    try {
      let savedTid = null;
      try { savedTid = sessionStorage.getItem(LAST_THREAD_KEY) || null; } catch {}
      const q = effectivePortalId ? `?portal_id=${encodeURIComponent(effectivePortalId)}` : "";
      const listRes = await fetch(`/api/agent/threads${q}`, {
        credentials: "same-origin",
        headers: authHeaders(),
      });
      if (listRes.ok) {
        const listData = await listRes.json();
        const threads = Array.isArray(listData.threads) ? listData.threads : [];
        const bySaved = savedTid ? threads.find((t) => String(t.id) === String(savedTid)) : null;
        const matched = bySaved || (effectivePortalId
          ? threads.find((t) => String(t.portal_id) === String(effectivePortalId))
          : threads.find((t) => !t.portal_id));
        if (matched) {
          threadId = matched.id;
          try { sessionStorage.setItem(LAST_THREAD_KEY, String(threadId)); } catch {}
          if (window.BergagLiveVoice && window.BergagLiveVoice.setThreadId) {
            window.BergagLiveVoice.setThreadId(threadId);
          }
        } else if (savedTid && onSupportingPage) {
          // Preserve pinned thread across page switches even if thread list was filtered by portal_id
          threadId = savedTid;
          if (window.BergagLiveVoice && window.BergagLiveVoice.setThreadId) {
            window.BergagLiveVoice.setThreadId(threadId);
          }
        }
      }
      const tid =
        threadId ||
        (portalId && currentAnalysisCta && currentAnalysisCta.status === "ready"
          ? await ensureThread()
          : null);
      if (tid) {
        await loadThreadHistory(tid);
      } else {
        renderEmptyState();
      }
    } catch {}

    if (portalChanged) {
      showContextSwitchBanner(prevPortalRaw || null, effectivePortalId || null);
    }
    // Never steal focus away from a freshly opened page modal or active UI spotlight guide on restore
    const guideActive = hasPendingUiGuide() || Boolean(document.querySelector("[data-agent-spotlight-active]"));
    if (window.innerWidth >= 768 && !opts.isRestore && !guideActive) {
      input?.focus();
    }
  }

  function isLiveVoiceActive() {
    return Boolean(
      window.BergagLiveVoice &&
      typeof window.BergagLiveVoice.isCallActive === "function" &&
      window.BergagLiveVoice.isCallActive()
    );
  }

  function closePanel(opts = {}) {
    if (stopDictationCtrl && stopDictationCtrl.isActive()) {
      stopDictationCtrl.cancel();
    }
    const keepCallAlive = isLiveVoiceActive() && opts.forceClose !== true;
    if (keepCallAlive) {
      isMinimizedCall = true;
      window.BergagLiveVoice.minimizeToDock();
    } else {
      isMinimizedCall = false;
      if (window.BergagLiveVoice && typeof window.BergagLiveVoice.restoreFromDock === "function") {
        window.BergagLiveVoice.restoreFromDock();
      }
    }
    if (window.innerWidth < 768) {
      setMobileSheetState("closed", opts);
      if (keepCallAlive) mobileSheetState = "minimized";
    } else {
      panel.classList.add("hidden");
      backdrop.classList.add("hidden");
      document.body.classList.remove("bergag-agent-docked");
      persistOpenState(false);
    }
  }

  window.addEventListener("bergag:live-voice-state", (e) => {
    const active = Boolean(e && e.detail && e.detail.active);
    if (!active && isMinimizedCall) {
      isMinimizedCall = false;
      if (mobileSheetState === "minimized") mobileSheetState = "closed";
    }
  });

  voiceExpandBtn?.addEventListener("click", () => {
    openPanel(window.innerWidth < 768 ? "expanded" : undefined, { pushHistory: true });
  });

  minimizeBtn?.addEventListener("click", () => {
    closePanel();
  });

  let suppressNextToggleClick = false;

  // Mobile split-sheet controls: tap handle arrow, contextual button, Pointer Events drag, Android Back
  sheetToggleBtn?.addEventListener("click", () => {
    if (suppressNextToggleClick) {
      suppressNextToggleClick = false;
      return;
    }
    if (mobileSheetState === "expanded") {
      closePanel();
    } else if (mobileSheetState === "peek") {
      setMobileSheetState("split", { scrollPage: false });
    } else {
      setMobileSheetState("expanded");
    }
  });

  sheetCtxBtn?.addEventListener("click", async () => {
    const act = sheetCtxBtn.dataset.ctxAction;
    if (act === "undo_filter" && typeof peekUndoFn === "function") {
      const fn = peekUndoFn;
      peekUndoFn = null;
      await fn();
      peekSummaryLabel = "Filtres précédents restaurés";
      if (sheetLabel) sheetLabel.textContent = peekSummaryLabel;
      refreshSheetContextBtn();
    } else if (act === "expand") {
      setUnreadState(false);
      setMobileSheetState("expanded");
    } else if (act === "autorun" && currentAnalysisCta) {
      launchAnalysisAndOpen(currentAnalysisCta);
    } else if (act === "source" && lastCitedTargetId) {
      setMobileSheetState("split", { scrollPage: false });
      document.getElementById(lastCitedTargetId)?.scrollIntoView({ behavior: "smooth", block: "center" });
    } else if (act === "pricing") {
      const vm = getOfferPageVm();
      if (vm && "accPricing" in vm) vm.accPricing = true;
      setMobileSheetState("split", { scrollPage: false });
      setTimeout(() => document.getElementById("annex-pricing-card")?.scrollIntoView({ behavior: "smooth", block: "start" }), 120);
    }
  });

  // Keep sheet non-blocking when navigating via citation/pricing links
  citShowInAvis?.addEventListener("click", () => {
    const tid = citShowInAvis.dataset.targetId || lastCitedTargetId;
    citSheet?.classList.add("hidden");
    if (tid) {
      setMobileSheetState("split", { scrollPage: false });
      const vm = getOfferPageVm();
      if (tid === "annex-pricing-card" && vm && "accPricing" in vm) vm.accPricing = true;
      setTimeout(() => {
        const el = document.getElementById(tid);
        if (el) {
          el.scrollIntoView({ behavior: "smooth", block: "start" });
          el.classList.add("ring-2", "ring-emerald-400");
          setTimeout(() => el.classList.remove("ring-2", "ring-emerald-400"), 2400);
        }
      }, 150);
    }
  });

  // Pointer Events drag strictly on the handle bar (never fights message scroll)
  if (sheetHandle) {
    let sheetDragging = false;
    let dragStartY = 0;
    let dragStartH = 0;
    let dragLastY = 0;
    let dragLastT = 0;
    let dragVelocityY = 0;
    let dragMoved = false;

    sheetHandle.addEventListener("pointerdown", (e) => {
      if (window.innerWidth >= 768) return;
      if (e.target && e.target.closest && e.target.closest("#bergag-agent-sheet-ctx-btn")) return;
      sheetDragging = true;
      dragMoved = false;
      dragStartY = e.clientY;
      dragLastY = e.clientY;
      dragLastT = performance.now();
      dragVelocityY = 0;
      dragStartH = panel.getBoundingClientRect().height;
      panel.classList.add("is-dragging");
      try { sheetHandle.setPointerCapture(e.pointerId); } catch {}
    });

    sheetHandle.addEventListener("pointermove", (e) => {
      if (!sheetDragging) return;
      const now = performance.now();
      const dt = Math.max(1, now - dragLastT);
      // Positive vy = dragging downward (closing/minimizing)
      dragVelocityY = (e.clientY - dragLastY) / dt;
      dragLastY = e.clientY;
      dragLastT = now;
      const dy = dragStartY - e.clientY;
      if (Math.abs(dy) > 6) dragMoved = true;
      const vh = window.visualViewport ? window.visualViewport.height : window.innerHeight;
      const nextH = Math.max(116, Math.min(Math.round(vh * 0.9), Math.round(dragStartH + dy)));
      panel.style.height = `${nextH}px`;
    });

    const endDrag = () => {
      if (!sheetDragging) return;
      sheetDragging = false;
      panel.classList.remove("is-dragging");
      if (!dragMoved) return;
      suppressNextToggleClick = true;
      setTimeout(() => { suppressNextToggleClick = false; }, 120);
      const vh = window.visualViewport ? window.visualViewport.height : window.innerHeight;
      const ratio = panel.getBoundingClientRect().height / Math.max(1, vh);
      if (dragVelocityY > 0.55 || ratio < 0.30) {
        closePanel();
      } else if (dragVelocityY < -0.55 || ratio >= 0.65) {
        setMobileSheetState("expanded");
      } else {
        setMobileSheetState("split");
      }
    };
    sheetHandle.addEventListener("pointerup", endDrag);
    sheetHandle.addEventListener("pointercancel", endDrag);
  }

  // Tablet/Desktop: dragging the header downward (>72px) during a live call minimizes to the floating call bar
  if (headerBar) {
    let hdrDragging = false;
    let hdrStartY = 0;
    headerBar.addEventListener("pointerdown", (e) => {
      if (window.innerWidth < 768) return;
      if (!isLiveVoiceActive()) return;
      if (e.target && e.target.closest && e.target.closest("button, a, select, input")) return;
      hdrDragging = true;
      hdrStartY = e.clientY;
      try { headerBar.setPointerCapture(e.pointerId); } catch {}
    });
    headerBar.addEventListener("pointermove", (e) => {
      if (!hdrDragging) return;
      const dy = e.clientY - hdrStartY;
      if (dy > 72) {
        hdrDragging = false;
        closePanel();
      }
    });
    const endHdrDrag = () => { hdrDragging = false; };
    headerBar.addEventListener("pointerup", endHdrDrag);
    headerBar.addEventListener("pointercancel", endHdrDrag);
  }

  // Android Back button steps out of the sheet (or minimizes live call) before leaving the BDC/AO page
  window.addEventListener("popstate", () => {
    if (window.innerWidth < 768 && mobileSheetState !== "closed" && mobileSheetState !== "minimized") {
      sheetHistoryPushed = false;
      closePanel({ fromPopState: true });
    }
  });

  // Event delegation (works even for buttons rendered dynamically by Alpine)
  document.addEventListener("click", (e) => {
    const t = e.target;
    if (!t || typeof t.closest !== "function") return;
    if (t.closest("[data-agent-open]")) {
      e.preventDefault();
      openPanel();
      return;
    }
    if (t.closest("[data-agent-close]")) {
      e.preventDefault();
      closePanel();
    }
  });
  window.BergagAgent = {
    open: () => openPanel(),
    close: (opts) => closePanel(opts),
    minimize: () => closePanel(),
    setMobileState: (s) => setMobileSheetState(s),
    getState: () => ({ mobileSheetState, minimizedCall: isMinimizedCall }),
    appendActionProposalCard: (prop) => appendActionProposalCard(prop),
    ask: (prompt, autoSend = false) => {
      openPanel();
      if (input && prompt) {
        input.value = String(prompt).slice(0, 1800);
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.focus();
        if (autoSend && form) {
          setTimeout(() => form.requestSubmit?.(), 80);
        }
      }
    },
  };
  backdrop?.addEventListener("click", closePanel);
  sourcesToggle?.addEventListener("click", () => sourcesPanel?.classList.toggle("hidden"));
  sourcesClose?.addEventListener("click", () => sourcesPanel?.classList.add("hidden"));
  citClose?.addEventListener("click", () => citSheet?.classList.add("hidden"));
  scrollBtn?.addEventListener("click", () => scrollToBottom(true));
  msgContainer?.addEventListener("touchstart", cancelMsgScrollAnimation, { passive: true });
  msgContainer?.addEventListener("wheel", cancelMsgScrollAnimation, { passive: true });
  msgContainer?.addEventListener("scroll", () => { if (isNearBottom()) scrollBtn?.classList.add("hidden"); });

  newBtn?.addEventListener("click", async () => {
    threadId = null;
    try { sessionStorage.removeItem(LAST_THREAD_KEY); } catch {}
    allCitations = [];
    messageCount = 0;
    updateSourcesUI();
    quickChips?.classList.add("hidden");
    msgContainer.innerHTML = "";
    resetInsightsBar();
    renderEmptyState();
    await ensureThread(true);
  });

  form?.addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage(input.value);
  });

  input?.addEventListener("input", () => {
    localStorage.setItem(draftKey, input.value);
    autoGrowInput();
    if (!isStreaming) setMoustasharState(input.value.trim() ? "is-listening" : "is-idle");
  });

  input?.addEventListener("focus", () => {
    if (!isStreaming) setMoustasharState("is-listening");
    if (window.innerWidth < 768) {
      justFocusedInput = true;
      followMessagesOnKeyboard(true);
      // Re-run geometry shortly after tap so browsers that delay visualViewport still compact & follow
      setTimeout(() => applyMobileSheetGeometry({ scrollPage: false, forceScrollMessages: true }), 180);
      setTimeout(() => applyMobileSheetGeometry({ scrollPage: false }), 420);
    }
  });
  input?.addEventListener("blur", () => {
    justFocusedInput = false;
    if (!isStreaming) setMoustasharState("is-idle");
    if (window.innerWidth < 768) {
      setTimeout(() => applyMobileSheetGeometry({ scrollPage: false }), 120);
    }
  });
  panel?.addEventListener("transitionend", (e) => {
    if (e.target === panel && e.propertyName === "height" && window.innerWidth < 768 && wasKbOpen) {
      smoothScrollMessagesToBottom();
    }
  });

  expandBtn?.addEventListener("click", () => {
    if (window.innerWidth < 1280) return;
    const cur = parseInt(getComputedStyle(document.documentElement).getPropertyValue("--bergag-agent-width"), 10) || 440;
    const nextW = cur >= 580 ? 440 : 640;
    document.documentElement.style.setProperty("--bergag-agent-width", `${nextW}px`);
    localStorage.setItem(widthKey, String(nextW));
  });

  input?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && window.innerWidth >= 768) {
      e.preventDefault();
      sendMessage(input.value);
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !panel.classList.contains("hidden")) {
      if (stopDictationCtrl && stopDictationCtrl.isActive()) {
        stopDictationCtrl.cancel();
        return;
      }
      closePanel();
    }
    if (e.key === "/" && !panel.classList.contains("hidden") && document.activeElement !== input && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
      e.preventDefault();
      if (window.innerWidth >= 768) input?.focus();
    }
  });

  window.addEventListener("resize", syncDockAndViewport);
  window.addEventListener("online", () => offlineBar?.classList.add("hidden"));
  window.addEventListener("offline", () => offlineBar?.classList.remove("hidden"));
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", syncDockAndViewport);
    window.visualViewport.addEventListener("scroll", syncDockAndViewport);
  }

  // Desktop left-edge resize drag (380px–640px)
  if (resizeHandle) {
    let dragging = false;
    resizeHandle.addEventListener("mousedown", (e) => {
      if (window.innerWidth < 1280) return;
      dragging = true;
      resizeHandle.classList.add("dragging");
      e.preventDefault();
    });
    document.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const nextW = Math.max(380, Math.min(640, window.innerWidth - e.clientX));
      document.documentElement.style.setProperty("--bergag-agent-width", `${nextW}px`);
    });
    document.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      resizeHandle.classList.remove("dragging");
      const val = parseInt(getComputedStyle(document.documentElement).getPropertyValue("--bergag-agent-width"), 10);
      if (Number.isFinite(val)) localStorage.setItem(widthKey, String(val));
    });
  }

  // Persist open drawer across page navigations (e.g. Avis -> Préparer -> Analyse -> AO) & bfcache restores
  function restoreOpenStateIfNeeded() {
    const pendingGuide = hasPendingUiGuide();
    if (pendingGuide) {
      consumePendingUiGuideIfAny();
    }
    let hasLiveResume = false;
    try {
      const rawResume = sessionStorage.getItem("bergag_live_voice_resume");
      if (rawResume) {
        const parsed = JSON.parse(rawResume);
        hasLiveResume = Boolean(parsed && parsed.active && parsed.savedAt && (Date.now() - Number(parsed.savedAt) <= (Number(parsed.ttlMs) || 20000)));
      }
    } catch {}
    const explicitOpen = readOpenState() === "1";
    // Honor defaultClosed ONLY when there is no active session navigation handover / guide / live call resume
    if (root.dataset.defaultClosed === "1" && !explicitOpen && !pendingGuide && !hasLiveResume) return;
    if (explicitOpen || pendingGuide || hasLiveResume) {
      if (window.innerWidth >= 768) {
        openPanel("expanded", { pushHistory: false, instant: true, scrollPage: false, isRestore: true });
      } else if (pendingGuide || hasLiveResume) {
        // On mobile, keep split sheet open so user sees both the new page and the active live conversation
        openPanel("split", { pushHistory: false, instant: true, scrollPage: false, isRestore: true });
      }
    }
  }
  restoreOpenStateIfNeeded();
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) restoreOpenStateIfNeeded();
  });
})();
