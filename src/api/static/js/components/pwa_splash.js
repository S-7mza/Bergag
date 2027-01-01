/**
 * Mostachar PWA Cold-Start Splash & Greeting Overlay.
 *
 * Seamlessly hands off from the native Android/iOS OS splash (#0f172a) into the
 * animated MostacharMascot with a personalized time-of-day greeting, subtle
 * speaking wave indicator, and smooth fade into the app.
 *
 * Triggers ONLY once per session on standalone PWA launches
 * (display-mode: standalone, navigator.standalone, or ?source=pwa),
 * OR anytime with `?splash=1` for live preview.
 */
(function () {
  "use strict";
  if (typeof window === "undefined" || window.__BERGAG_PWA_SPLASH_INIT__) return;
  window.__BERGAG_PWA_SPLASH_INIT__ = true;

  const SEEN_KEY = "bergag_pwa_splash_seen_v1";
  const MASCOT_JS = "/static/js/components/mostachar_mascot.js?v=20261230e";
  const MASCOT_FALLBACK = "/static/img/mascot/mascot-med-384.webp?v=20261230e";
  const SKIP_NAMES = new Set([
    "admin", "administrateur", "administrator", "test", "tester", "user",
    "utilisateur", "demo", "support", "contact", "info", "bergag", "mostachar",
    "guest", "invite", "client", "owner", "root", "superadmin",
  ]);

  function shouldShowSplash() {
    try {
      const qs = new URLSearchParams(location.search || "");
      if (qs.get("splash") === "1") return true;
      if (window.__BERGAG_PWA_SPLASH_DONE__) return false;

      // Only run in a real installed standalone PWA — never in a normal browser tab.
      const isStandalone =
        (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) ||
        window.navigator.standalone === true;
      if (!isStandalone) return false;

      // Never show when moving between pages inside the app.
      if (document.referrer && document.referrer.startsWith(location.origin)) {
        sessionStorage.setItem(SEEN_KEY, "1");
        return false;
      }

      // Skip back/forward and manual reloads — cold-start launch only.
      try {
        const nav = performance.getEntriesByType && performance.getEntriesByType("navigation")[0];
        if (nav && (nav.type === "back_forward" || nav.type === "reload")) {
          sessionStorage.setItem(SEEN_KEY, "1");
          return false;
        }
      } catch (_) {}

      if (sessionStorage.getItem(SEEN_KEY) === "1") return false;
      return true;
    } catch (_) {
      return false;
    }
  }

  function getCasaHour() {
    try {
      const parts = new Intl.DateTimeFormat("en-GB", {
        hour: "numeric",
        hour12: false,
        timeZone: "Africa/Casablanca",
      }).formatToParts(new Date());
      const h = parts.find((p) => p.type === "hour");
      return h ? Number(h.value) : new Date().getHours();
    } catch (_) {
      return new Date().getHours();
    }
  }

  function getGreetingData() {
    const h = getCasaHour();
    let salutation = "Bonjour";
    if (h >= 18 || h < 5) salutation = "Bonsoir";
    let firstName = "";
    try {
      const u = window.BergagAPI && typeof window.BergagAPI.getCurrentUser === "function"
        ? window.BergagAPI.getCurrentUser()
        : null;
      const rawName = String((u && (u.full_name || u.name || "")) || "").trim();
      const candidate = rawName.split(/\s+/)[0] || "";
      if (candidate.length >= 2 && !SKIP_NAMES.has(candidate.toLowerCase())) {
        firstName = candidate;
      }
    } catch (_) {}
    const headline = firstName ? `${salutation}, ${firstName}` : `${salutation} !`;
    const sub = "Vos marchés publics & opportunités du jour sont prêts.";
    return { headline, sub };
  }

  function injectStyles() {
    if (document.getElementById("bergag-pwa-splash-css")) return;
    const st = document.createElement("style");
    st.id = "bergag-pwa-splash-css";
    st.textContent = `
      #bergag-pwa-splash {
        position: fixed;
        inset: 0;
        z-index: 9999;
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        background: radial-gradient(circle at 50% 42%, rgba(16, 185, 129, 0.16), transparent 55%), #0f172a;
        color: #f8fafc;
        padding: 24px;
        opacity: 1;
        transition: opacity 0.42s ease, transform 0.42s ease;
        user-select: none;
        -webkit-tap-highlight-color: transparent;
      }
      #bergag-pwa-splash.is-leaving {
        opacity: 0;
        transform: scale(1.03);
        pointer-events: none;
      }
      .bpwa-halo {
        position: relative;
        width: 172px;
        height: 172px;
        display: flex;
        align-items: center;
        justify-content: center;
        border-radius: 9999px;
        background: radial-gradient(circle, rgba(16, 185, 129, 0.22) 0%, rgba(15, 23, 42, 0) 70%);
        box-shadow: 0 0 0 1px rgba(16, 185, 129, 0.3), 0 18px 48px rgba(0, 0, 0, 0.45);
        animation: bpwa-pop 0.55s cubic-bezier(0.22, 1, 0.36, 1) both;
      }
      .bpwa-mascot {
        width: 152px;
        height: 152px;
        border-radius: 9999px;
        overflow: hidden;
        position: relative;
      }
      .bpwa-mascot img {
        width: 100%;
        height: 100%;
        object-fit: cover;
        display: block;
      }
      .bpwa-wave {
        display: inline-flex;
        align-items: flex-end;
        gap: 3px;
        height: 14px;
        margin-top: 14px;
      }
      .bpwa-wave span {
        width: 3px;
        border-radius: 9999px;
        background: #10b981;
        animation: bpwa-bar 0.9s ease-in-out infinite;
      }
      .bpwa-wave span:nth-child(2) { animation-delay: 0.12s; }
      .bpwa-wave span:nth-child(3) { animation-delay: 0.24s; }
      .bpwa-wave span:nth-child(4) { animation-delay: 0.36s; }
      .bpwa-wave span:nth-child(5) { animation-delay: 0.48s; }
      .bpwa-title {
        margin-top: 16px;
        font-size: 22px;
        font-weight: 700;
        letter-spacing: -0.02em;
        color: #f8fafc;
        text-align: center;
        animation: bpwa-rise 0.55s 0.12s ease both;
      }
      .bpwa-sub {
        margin-top: 6px;
        font-size: 13.5px;
        color: #94a3b8;
        text-align: center;
        max-width: 290px;
        line-height: 1.45;
        animation: bpwa-rise 0.55s 0.24s ease both;
      }
      .bpwa-track {
        margin-top: 24px;
        width: 148px;
        height: 3px;
        border-radius: 9999px;
        background: rgba(148, 163, 184, 0.2);
        overflow: hidden;
      }
      .bpwa-bar {
        height: 100%;
        width: 0%;
        border-radius: 9999px;
        background: linear-gradient(90deg, #10b981, #34d399, #fbbf24);
        animation: bpwa-load 2.3s cubic-bezier(0.22, 1, 0.36, 1) forwards;
      }
      .bpwa-skip {
        position: absolute;
        bottom: max(28px, env(safe-area-inset-bottom, 20px));
        font-size: 12px;
        font-weight: 600;
        color: #94a3b8;
        background: rgba(30, 41, 59, 0.65);
        border: 1px solid rgba(148, 163, 184, 0.22);
        border-radius: 9999px;
        padding: 7px 18px;
        cursor: pointer;
      }
      @keyframes bpwa-pop {
        from { opacity: 0; transform: scale(0.86); }
        to { opacity: 1; transform: scale(1); }
      }
      @keyframes bpwa-rise {
        from { opacity: 0; transform: translateY(8px); }
        to { opacity: 1; transform: translateY(0); }
      }
      @keyframes bpwa-bar {
        0%, 100% { height: 4px; opacity: 0.55; }
        50% { height: 14px; opacity: 1; }
      }
      @keyframes bpwa-load {
        from { width: 0%; }
        to { width: 100%; }
      }
      @media (prefers-reduced-motion: reduce) {
        .bpwa-halo, .bpwa-title, .bpwa-sub, .bpwa-wave span, .bpwa-bar {
          animation: none !important;
        }
        .bpwa-bar { width: 100%; }
        #bergag-pwa-splash { transition: opacity 0.2s ease; }
      }
    `;
    document.head.appendChild(st);
  }

  function ensureMascotScript(cb) {
    if (window.MostacharMascot) { cb(); return; }
    const existing = document.querySelector('script[src*="mostachar_mascot.js"]');
    if (existing) {
      existing.addEventListener("load", cb, { once: true });
      setTimeout(cb, 900);
      return;
    }
    const s = document.createElement("script");
    s.src = MASCOT_JS;
    s.async = true;
    s.onload = cb;
    s.onerror = cb;
    document.head.appendChild(s);
  }

  function mountSplash() {
    if (!shouldShowSplash()) return;
    window.__BERGAG_PWA_SPLASH_DONE__ = true;
    try { sessionStorage.setItem(SEEN_KEY, "1"); } catch (_) {}
    injectStyles();

    const { headline, sub } = getGreetingData();
    const overlay = document.createElement("div");
    overlay.id = "bergag-pwa-splash";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-label", "Bienvenue sur Mostachar");
    overlay.innerHTML = `
      <div class="bpwa-halo">
        <div class="bpwa-mascot" id="bpwa-mascot-host">
          <img src="${MASCOT_FALLBACK}" alt="Mostachar" width="152" height="152" decoding="async" />
        </div>
      </div>
      <div class="bpwa-wave" aria-hidden="true">
        <span></span><span></span><span></span><span></span><span></span>
      </div>
      <div class="bpwa-title" id="bpwa-title"></div>
      <div class="bpwa-sub" id="bpwa-sub"></div>
      <div class="bpwa-track" aria-hidden="true"><div class="bpwa-bar"></div></div>
      <button type="button" class="bpwa-skip" id="bpwa-skip-btn">Passer</button>
    `;

    overlay.querySelector("#bpwa-title").textContent = headline;
    overlay.querySelector("#bpwa-sub").textContent = sub;
    document.body.appendChild(overlay);

    let mascotInst = null;
    let dismissed = false;
    let autoTimer = null;
    let readyTimer = null;

    function dismiss() {
      if (dismissed) return;
      dismissed = true;
      clearTimeout(autoTimer);
      clearTimeout(readyTimer);
      overlay.classList.add("is-leaving");
      setTimeout(() => {
        try { if (mascotInst && typeof mascotInst.destroy === "function") mascotInst.destroy(); } catch (_) {}
        overlay.remove();
      }, 460);
    }

    overlay.addEventListener("click", dismiss);
    const skipBtn = overlay.querySelector("#bpwa-skip-btn");
    if (skipBtn) {
      skipBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        dismiss();
      });
    }

    ensureMascotScript(() => {
      if (dismissed) return;
      const host = overlay.querySelector("#bpwa-mascot-host");
      if (host && window.MostacharMascot && typeof window.MostacharMascot.mount === "function") {
        try {
          mascotInst = window.MostacharMascot.mount(host, { state: "speaking", size: 152 });
        } catch (_) {}
      }
    });

    readyTimer = setTimeout(() => {
      try {
        if (mascotInst && typeof mascotInst.setState === "function") mascotInst.setState("ready");
      } catch (_) {}
    }, 1750);

    const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    autoTimer = setTimeout(dismiss, reduced ? 1200 : 2500);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountSplash, { once: true });
  } else {
    mountSplash();
  }
})();
