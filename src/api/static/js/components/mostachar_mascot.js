/**
 * MostacharMascot — Reusable T3 Animated Hero Mascot Component (Zero WebGL contexts)
 *
 * Uses GPU-composited DOM/CSS image layers + crisp SVG overlay (lens-clipped blink,
 * gold thinking bubbles, signature/checkmark paper & stamp).
 *
 * - Externalized WebP layers under /static/img/mascot/hero/*.webp (~90 KB total, runtime-cached by SW)
 * - Scoped instance IDs (zero global DOM/button collisions, safe for multiple mounts)
 * - Supports all Mostachar AI states (idle, listening, thinking, researching, comparing,
 *   speaking, ready, uncertain, signing / dossier-ready)
 * - Automatic pausing via IntersectionObserver + document.visibilitychange
 * - Strict prefers-reduced-motion: reduce compliance
 * - Graceful static fallback (mascot-med-384.webp) while hero layers load
 */
(function () {
  "use strict";
  if (typeof window === "undefined" || window.MostacharMascot) return;

  const HERO_BASE = "/static/img/mascot/hero";
  const HERO_VER = "?v=20261230e";
  const FALLBACK_SRC = "/static/img/mascot/mascot-med-384.webp?v=20261230e";
  const BOX = {
    head: [327, 59, 358, 414],
    point: [761, 536, 195, 287],
    pen: [232, 644, 284, 273],
  };
  const D = Math.PI / 180;
  const HP = [510, 455]; // neck pivot
  const PP = [830, 770]; // pointing wrist pivot
  const WR = [330, 812]; // writing wrist pivot
  const TIP = [510, 820]; // pen tip coord

  const STATE_ALIASES = {
    "is-idle": "idle",
    "is-listening": "listening",
    "is-thinking": "thinking",
    "is-researching": "researching",
    "is-comparing": "comparing",
    "is-writing": "thinking",
    "is-speaking": "speaking",
    "is-ready": "ready",
    "is-uncertain": "uncertain",
    "is-dossier-ready": "signing",
    "dossier-ready": "signing",
    signing: "signing",
    idle: "idle",
    listening: "listening",
    thinking: "thinking",
    researching: "researching",
    comparing: "comparing",
    writing: "thinking",
    speaking: "speaking",
    ready: "ready",
    uncertain: "uncertain",
  };

  let _instanceSeq = 0;

  function sm(u) {
    const c = Math.max(0, Math.min(1, u));
    return c * c * (3 - 2 * c);
  }

  function normState(s) {
    return STATE_ALIASES[String(s || "idle").trim().toLowerCase()] || "idle";
  }

  function pctStyle([x, y, w, h]) {
    return (
      `left:${(x / 1024) * 100}%;top:${(y / 1024) * 100}%;` +
      `width:${(w / 1024) * 100}%;height:${(h / 1024) * 100}%;`
    );
  }

  function originStyle([px, py], [x, y, w, h]) {
    const ox = ((px - x) / w) * 100;
    const oy = ((py - y) / h) * 100;
    return `transform-origin:${ox.toFixed(2)}% ${oy.toFixed(2)}%;`;
  }

  function paperCoord(p, slide) {
    const a = -3 * D;
    const dx = p.x - 595;
    const dy = p.y - 868;
    return [
      595 + dx * Math.cos(a) - dy * Math.sin(a),
      868 + dx * Math.sin(a) + dy * Math.cos(a) + slide,
    ];
  }

  function aimPen(q, angleDeg) {
    const dx = TIP[0] - WR[0];
    const dy = TIP[1] - WR[1];
    const co = Math.cos(angleDeg * D);
    const si = Math.sin(angleDeg * D);
    return {
      wa: angleDeg,
      wx: q[0] - (WR[0] + dx * co - dy * si),
      wy: q[1] - (WR[1] + dx * si + dy * co),
    };
  }

  function injectStyles() {
    if (document.getElementById("mostachar-mascot-styles")) return;
    const style = document.createElement("style");
    style.id = "mostachar-mascot-styles";
    style.textContent = `
      .mm-root{position:relative;display:inline-flex;flex-direction:column;align-items:center;gap:8px;user-select:none}
      .mm-stage{position:relative;width:100%;aspect-ratio:1/1;overflow:visible;pointer-events:none}
      .mm-stage>.mm-layer,.mm-stage>.mm-svg,.mm-stage>.mm-fallback{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
      .mm-part{position:absolute;pointer-events:none;will-change:transform}
      .mm-fallback{object-fit:contain;transition:opacity 240ms ease}
      .mm-layers{position:absolute;inset:0;opacity:0;transition:opacity 260ms ease}
      .mm-ready .mm-layers{opacity:1}
      .mm-ready .mm-fallback{opacity:0}
      .mm-glow{position:absolute;inset:10% 10% 6% 10%;border-radius:9999px;pointer-events:none;
        background:radial-gradient(circle at 50% 45%, rgba(16,185,129,0.22) 0%, rgba(16,185,129,0.06) 45%, transparent 72%);
        transition:background 320ms ease, transform 320ms ease}
      .mm-root[data-state="thinking"] .mm-glow{background:radial-gradient(circle at 50% 45%, rgba(201,162,63,0.24) 0%, rgba(16,185,129,0.08) 48%, transparent 74%)}
      .mm-root[data-state="researching"] .mm-glow{background:radial-gradient(circle at 50% 45%, rgba(56,189,248,0.24) 0%, rgba(16,185,129,0.08) 48%, transparent 74%)}
      .mm-root[data-state="uncertain"] .mm-glow{background:radial-gradient(circle at 50% 45%, rgba(245,158,11,0.22) 0%, transparent 72%)}
      .mm-root[data-state="signing"] .mm-glow{background:radial-gradient(circle at 50% 45%, rgba(201,162,63,0.30) 0%, rgba(16,185,129,0.16) 46%, transparent 74%)}
      .mm-caption{font-size:12px;font-weight:600;line-height:1.35;text-align:center;max-width:280px;
        padding:6px 12px;border-radius:9999px;border:1px solid rgba(16,185,129,0.32);
        background:rgba(15,23,42,0.88);color:#e2e8f0;backdrop-filter:blur(8px)}
      html.light .mm-caption{background:rgba(255,255,255,0.94);color:#0f172a;border-color:rgba(15,23,42,0.14)}
      .mm-modal-backdrop{position:fixed;inset:0;z-index:120;display:flex;align-items:center;justify-content:center;
        padding:16px;background:rgba(2,6,23,0.68);backdrop-filter:blur(4px);animation:mm-fade-in 180ms ease}
      .mm-modal-card{position:relative;width:min(100%,340px);border-radius:24px;padding:20px 20px 18px;
        background:#0f172a;color:#f8fafc;border:1px solid rgba(201,162,63,0.45);
        box-shadow:0 24px 64px rgba(0,0,0,0.55);text-align:center}
      html.light .mm-modal-card{background:#ffffff;color:#0f172a;border-color:rgba(23,128,61,0.35)}
      @keyframes mm-fade-in{from{opacity:0;transform:scale(0.96)}to{opacity:1;transform:scale(1)}}
      @media (prefers-reduced-motion: reduce){.mm-part,.mm-glow,.mm-layers,.mm-fallback,.mm-modal-backdrop{animation:none!important;transition:none!important}}
    `;
    document.head.appendChild(style);
  }

  function mount(container, opts = {}) {
    if (!container) return null;
    injectStyles();

    const id = `mm-${++_instanceSeq}`;
    const still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const autoResetSigning = opts.autoResetSigning !== false;
    let state = normState(opts.state || container.dataset.state || "idle");
    let t0 = performance.now();
    let last = t0;
    let blinkAt = t0 + 1600;
    let rafId = null;
    let visible = true;
    let destroyed = false;
    const onDone = typeof opts.onDone === "function" ? opts.onDone : null;

    const root = document.createElement("div");
    root.className = "mm-root";
    root.dataset.state = state;
    if (opts.size) {
      root.style.width = typeof opts.size === "number" ? `${opts.size}px` : String(opts.size);
    } else {
      root.style.width = "100%";
    }

    root.innerHTML = `
      <div class="mm-stage" role="img" aria-label="${(opts.ariaLabel || "Mostachar — Conseiller marchés publics").replace(/"/g, "&quot;")}">
        <div class="mm-glow" aria-hidden="true"></div>
        <img class="mm-fallback" src="${FALLBACK_SRC}" alt="" width="384" height="384" decoding="async">
        <div class="mm-layers" aria-hidden="true">
          <img class="mm-layer mm-base" src="${HERO_BASE}/base.webp${HERO_VER}" alt="" width="384" height="384" decoding="async">
          <img class="mm-part mm-head" src="${HERO_BASE}/head.webp${HERO_VER}" alt="" width="179" height="207" decoding="async" style="${pctStyle(BOX.head)}${originStyle(HP, BOX.head)}">
          <img class="mm-part mm-point" src="${HERO_BASE}/point.webp${HERO_VER}" alt="" width="98" height="144" decoding="async" style="${pctStyle(BOX.point)}${originStyle(PP, BOX.point)}">
        </div>
        <svg class="mm-svg mm-mid-svg" viewBox="0 0 1024 1024" aria-hidden="true">
          <defs>
            <linearGradient id="${id}-lid" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#d4966e"/>
              <stop offset="100%" stop-color="#e8b895"/>
            </linearGradient>
            <clipPath id="${id}-lens-l">
              <rect x="444" y="254" width="69" height="44" rx="18"/>
            </clipPath>
            <clipPath id="${id}-lens-r">
              <rect x="556" y="256" width="64" height="44" rx="18"/>
            </clipPath>
          </defs>
          <!-- Eyelids strictly clipped inside glasses lenses -->
          <g class="mm-lids" opacity="0">
            <g clip-path="url(#${id}-lens-l)">
              <ellipse class="mm-lid-l" cx="481" cy="272" rx="28" ry="0" fill="url(#${id}-lid)" stroke="#4a2a1e" stroke-width="2.2"/>
            </g>
            <g clip-path="url(#${id}-lens-r)">
              <ellipse class="mm-lid-r" cx="588" cy="274" rx="26" ry="0" fill="url(#${id}-lid)" stroke="#4a2a1e" stroke-width="2.2"/>
            </g>
          </g>
          <!-- Gold-trimmed thinking bubbles -->
          <g class="mm-dots" fill="#fffdf6" stroke="#c9a23f" stroke-width="4" opacity="0">
            <circle cx="688" cy="188" r="9"/>
            <circle cx="724" cy="148" r="15"/>
            <circle cx="777" cy="102" r="24"/>
          </g>
          <!-- Research / Compare sky-blue orbital arc -->
          <g class="mm-scan-ring" opacity="0">
            <circle cx="512" cy="512" r="468" fill="none" stroke="#38bdf8" stroke-width="10" stroke-dasharray="140 2800" stroke-linecap="round"/>
          </g>
          <!-- Dossier / Checklist document (sits between body and writing pen hand!) -->
          <g class="mm-doc" opacity="0">
            <g transform="rotate(-3 595 868)">
              <rect x="455" y="788" width="280" height="160" rx="10" fill="#fffdf6" stroke="#c9a23f" stroke-width="3.5"/>
              <path d="M600 808H712" stroke="#9aa1ab" stroke-width="6" stroke-linecap="round"/>
              <path d="M472 850H600" stroke="#b9bec6" stroke-width="2.2" stroke-dasharray="5 4"/>
              <path d="M472 882H712M472 904H690M472 926H702" stroke="#d5d8de" stroke-width="4.5" stroke-linecap="round"/>
              <path class="mm-sig" fill="none" stroke="#153a8a" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"
                    d="M478 842C482 824 494 818 491 834S484 852 500 834S514 822 511 838S520 848 530 832S540 826 548 840"/>
              <g class="mm-stamp">
                <circle cx="680" cy="842" r="24" fill="#ecfdf5" stroke="#17803d" stroke-width="4"/>
                <path d="M669 843l8 8 15-18" fill="none" stroke="#17803d" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/>
              </g>
            </g>
          </g>
        </svg>
        <div class="mm-layers" aria-hidden="true">
          <img class="mm-part mm-pen" src="${HERO_BASE}/pen.webp${HERO_VER}" alt="" width="142" height="137" decoding="async" style="${pctStyle(BOX.pen)}${originStyle(WR, BOX.pen)}">
        </div>
      </div>
      <div class="mm-caption" style="display:none" aria-live="polite"></div>
    `;

    container.innerHTML = "";
    container.appendChild(root);

    const headEl = root.querySelector(".mm-head");
    const pointEl = root.querySelector(".mm-point");
    const penEl = root.querySelector(".mm-pen");
    const lidsEl = root.querySelector(".mm-lids");
    const lidL = root.querySelector(".mm-lid-l");
    const lidR = root.querySelector(".mm-lid-r");
    const dots = Array.from(root.querySelectorAll(".mm-dots > circle"));
    const dotsG = root.querySelector(".mm-dots");
    const scanRing = root.querySelector(".mm-scan-ring");
    const docEl = root.querySelector(".mm-doc");
    const sigEl = root.querySelector(".mm-sig");
    const stampEl = root.querySelector(".mm-stamp");
    const captionEl = root.querySelector(".mm-caption");
    const stageEl = root.querySelector(".mm-stage");

    const sigLen = sigEl && sigEl.getTotalLength ? sigEl.getTotalLength() : 160;
    if (sigEl) sigEl.style.strokeDasharray = String(sigLen);

    const cur = { ha: 0, hx: 0, hy: 0, pa: 0, py: 0, wa: 0, wx: 0, wy: 0, d: 0, th: 0, sr: 0 };

    function setCaption(text) {
      if (!captionEl) return;
      const t = String(text || "").trim();
      captionEl.textContent = t;
      captionEl.style.display = t ? "inline-flex" : "none";
    }
    if (opts.caption || container.dataset.caption) {
      setCaption(opts.caption || container.dataset.caption);
    }

    function applyTransforms(now) {
      const k = 1 - Math.exp(-Math.min(Math.max(now - last, 1), 50) / 170);
      last = now;
      const t = now - t0;
      const w = still ? 0 : 1;
      const S = state === "signing";
      const T = state === "thinking";
      const R = state === "researching";
      const C = state === "comparing";
      const L = state === "listening";
      const SP = state === "speaking";
      const RD = state === "ready";
      const U = state === "uncertain";
      const br = Math.sin((now * 2 * Math.PI) / 4200) * w;

      const g = {
        ha: Math.sin(now / 2700) * 0.9 * w,
        hx: 0,
        hy: br * 1.3,
        pa: Math.sin(now / 1900 + 1) * 1.4 * w,
        py: br,
        wa: Math.sin(now / 2300) * 0.7 * w,
        wx: 0,
        wy: br,
        d: 0,
        th: 0,
        sr: 0,
      };

      if (T) {
        g.ha = 3.0 + Math.sin(now / 1500) * 0.6 * w;
        g.hy = -3 + br;
        g.th = 1;
        g.wa = -4;
        g.wy = -6 + br;
        g.pa = -3 + Math.pow(Math.max(0, Math.sin(now / 300)), 6) * 3 * w;
      } else if (R || C) {
        g.ha = (C ? Math.sin(now / 700) * 2.4 : Math.sin(now / 1100) * 1.6) * w;
        g.hx = (R ? Math.sin(now / 850) * 3 : Math.sin(now / 650) * 2.5) * w;
        g.hy = -2 + br;
        g.sr = 1;
        g.pa = -2 + Math.sin(now / 900) * 1.5 * w;
      } else if (L) {
        g.ha = -1.2;
        g.hy = 2 + br * 0.7;
        g.pa = 1.5;
      } else if (SP) {
        g.ha = Math.sin(now / 600) * 1.3 * w;
        g.hy = Math.sin(now / 260) * 2.2 * w;
        g.pa = -2.5 + Math.sin(now / 520) * 2.8 * w;
      } else if (RD) {
        g.hy = t < 650 ? 6 * Math.sin((t / 650) * Math.PI) : br;
        g.ha = -1;
      } else if (U) {
        g.ha = 4.2 + Math.sin(now / 1600) * 0.5 * w;
        g.hy = -1 + br * 0.6;
        g.pa = 3;
      }

      let write = null;
      let u = 0;
      const slide = (1 - cur.d) * 70;
      if (S) {
        g.d = 1;
        g.ha = -2.2;
        g.hy = 4;
        g.pa = 2;
        if (!still) {
          const start = paperCoord(sigEl.getPointAtLength(0), 0);
          const end = paperCoord(sigEl.getPointAtLength(sigLen), 0);
          if (t < 800) {
            Object.assign(g, aimPen([start[0] - 6, start[1] - 14], -3));
          } else if (t < 2900) {
            u = (t - 800) / 2100;
            u = 0.5 * u + 0.5 * sm(u);
            write = aimPen(paperCoord(sigEl.getPointAtLength(u * sigLen), slide), -2 + Math.sin(u * 26) * 1.3);
          } else if (t < 3500) {
            Object.assign(g, aimPen([end[0] + 14, end[1] - 16], -4));
          }
          if (t > 3200 && t < 4000) {
            g.hy = 4 + 6 * Math.sin(((t - 3200) / 800) * Math.PI);
          }
          if (autoResetSigning && t > 6200) {
            setState("idle");
            if (onDone) onDone("signing");
          }
        } else {
          cur.d = 1;
          u = 1;
        }
      }

      for (const n in g) cur[n] += (g[n] - cur[n]) * (still ? 1 : k);
      if (write) Object.assign(cur, write);

      // Apply GPU-composited transforms (percentage of box dimensions keeps it responsive at any size)
      const hxPct = (cur.hx / BOX.head[2]) * 100;
      const hyPct = (cur.hy / BOX.head[3]) * 100;
      headEl.style.transform = `translate3d(${hxPct.toFixed(2)}%, ${hyPct.toFixed(2)}%, 0) rotate(${cur.ha.toFixed(2)}deg)`;

      const pyPct = (cur.py / BOX.point[3]) * 100;
      pointEl.style.transform = `translate3d(0, ${pyPct.toFixed(2)}%, 0) rotate(${cur.pa.toFixed(2)}deg)`;

      const wxPct = (cur.wx / BOX.pen[2]) * 100;
      const wyPct = (cur.wy / BOX.pen[3]) * 100;
      penEl.style.transform = `translate3d(${wxPct.toFixed(2)}%, ${wyPct.toFixed(2)}%, 0) rotate(${cur.wa.toFixed(2)}deg)`;

      // Lens-clipped blink
      if (now > blinkAt + 160) blinkAt = now + 2400 + Math.random() * 3800;
      const bl = w && now > blinkAt ? Math.sin(((now - blinkAt) / 160) * Math.PI) : 0;
      lidsEl.setAttribute("transform", `translate(${cur.hx.toFixed(2)} ${cur.hy.toFixed(2)}) rotate(${cur.ha.toFixed(2)} ${HP[0]} ${HP[1]})`);
      lidL.setAttribute("ry", (11.5 * bl).toFixed(2));
      lidR.setAttribute("ry", (11.5 * bl).toFixed(2));
      lidsEl.setAttribute("opacity", bl > 0.02 ? "1" : "0");

      // Thought bubbles
      dotsG.setAttribute("opacity", cur.th > 0.02 ? "1" : "0");
      dots.forEach((dot, idx) => {
        const op = cur.th * (w ? sm(((now / 420) % 4.5) - idx) : 1);
        dot.setAttribute("opacity", op.toFixed(2));
      });

      // Scan / Compare ring
      scanRing.setAttribute("opacity", (cur.sr * 0.78).toFixed(2));
      if (cur.sr > 0.02) {
        const deg = ((now / 1000) * 145) % 360;
        scanRing.setAttribute("transform", `rotate(${deg.toFixed(1)} 512 512)`);
      }

      // Document + signature stroke + stamp pop
      docEl.setAttribute("opacity", Math.min(1, cur.d * 1.4).toFixed(2));
      docEl.setAttribute("transform", `translate(0 ${slide.toFixed(1)})`);
      sigEl.style.strokeDashoffset = String(sigLen * (1 - (S ? (still ? 1 : t < 800 ? 0 : t < 2900 ? u : 1) : 1)));
      const z = S ? (still ? 1 : sm((t - 3000) / 260)) : 1;
      const sc = z * (1 + 0.28 * Math.sin(z * Math.PI));
      stampEl.setAttribute("transform", `translate(680 842) scale(${sc.toFixed(3)}) translate(-680 -842)`);
    }

    function loop(now) {
      if (destroyed || !visible || document.hidden) {
        rafId = null;
        return;
      }
      applyTransforms(now);
      if (!still) {
        rafId = requestAnimationFrame(loop);
      } else {
        rafId = null;
      }
    }

    function start() {
      if (destroyed || rafId !== null) return;
      if (!visible || document.hidden) return;
      last = performance.now();
      if (still) {
        applyTransforms(last);
      } else {
        rafId = requestAnimationFrame(loop);
      }
    }

    function stop() {
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
    }

    function setState(nextState) {
      state = normState(nextState);
      t0 = performance.now();
      root.dataset.state = state;
      if (still) applyTransforms(t0);
      else start();
    }

    // Preload 4 lightweight hero layers lazily (~90 KB total, SW runtime-cached)
    const imgs = Array.from(root.querySelectorAll(".mm-layers img"));
    Promise.all(
      imgs.map((img) =>
        img.complete && img.naturalWidth > 0
          ? Promise.resolve()
          : new Promise((res) => {
              img.addEventListener("load", res, { once: true });
              img.addEventListener("error", res, { once: true });
            })
      )
    ).then(() => {
      if (!destroyed) root.classList.add("mm-ready");
    });

    // Pause when scrolled offscreen or tab hidden (0% CPU when not visible)
    let io = null;
    if ("IntersectionObserver" in window) {
      io = new IntersectionObserver(
        (entries) => {
          visible = entries.some((e) => e.isIntersecting);
          if (visible) start();
          else stop();
        },
        { threshold: 0.02 }
      );
      io.observe(stageEl);
    }

    const onVis = () => {
      if (document.hidden) stop();
      else start();
    };
    document.addEventListener("visibilitychange", onVis);

    applyTransforms(performance.now());
    start();

    return {
      el: root,
      setState,
      setCaption,
      pause: () => {
        visible = false;
        stop();
      },
      resume: () => {
        visible = true;
        start();
      },
      destroy: () => {
        destroyed = true;
        stop();
        if (io) io.disconnect();
        document.removeEventListener("visibilitychange", onVis);
        if (root.parentNode) root.parentNode.removeChild(root);
      },
    };
  }

  /**
   * One-shot celebratory milestone modal (e.g. Pack Soumission ZIP generated / Remporté).
   * Respects trust disclaimer: indicative, always verify before official submission.
   */
  function celebrate({
    title = "Dossier prêt à vérifier",
    subtitle = "Votre pack a été généré. Vérifiez chaque pièce avant dépôt officiel.",
    state = "signing",
    durationMs = 5200,
    ctaLabel = "Parfait",
  } = {}) {
    injectStyles();
    const prev = document.getElementById("mm-celebrate-overlay");
    if (prev) prev.remove();

    const backdrop = document.createElement("div");
    backdrop.id = "mm-celebrate-overlay";
    backdrop.className = "mm-modal-backdrop";
    backdrop.setAttribute("role", "dialog");
    backdrop.setAttribute("aria-modal", "true");
    backdrop.setAttribute("aria-label", title);

    const card = document.createElement("div");
    card.className = "mm-modal-card";
    card.innerHTML = `
      <div class="mx-auto flex justify-center mb-2" data-mm-host style="width:196px;max-width:100%"></div>
      <h3 style="font-size:15px;font-weight:800;margin:4px 0 4px;"></h3>
      <p style="font-size:12px;opacity:0.8;line-height:1.45;margin:0 0 14px;"></p>
      <button type="button" data-mm-close
              style="padding:9px 22px;border-radius:12px;border:none;cursor:pointer;font-weight:700;font-size:12px;background:#10b981;color:#052e16;">
      </button>
    `;
    card.querySelector("h3").textContent = title;
    card.querySelector("p").textContent = subtitle;
    card.querySelector("[data-mm-close]").textContent = ctaLabel;
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);

    let inst = null;
    let timer = null;
    const close = () => {
      if (timer) clearTimeout(timer);
      if (inst) inst.destroy();
      backdrop.remove();
      document.removeEventListener("keydown", onKey);
    };
    const onKey = (e) => {
      if (e.key === "Escape") close();
    };
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) close();
    });
    card.querySelector("[data-mm-close]").addEventListener("click", close);
    document.addEventListener("keydown", onKey);

    inst = mount(card.querySelector("[data-mm-host]"), {
      state,
      size: 196,
      autoResetSigning: false,
      ariaLabel: title,
    });
    if (durationMs > 0) {
      timer = setTimeout(close, durationMs);
    }
    return { close };
  }

  function mountEl(el) {
    if (el.__mmMounted) return;
    el.__mmMounted = true;
    const inst = mount(el, {
      state: el.dataset.state || "idle",
      caption: el.dataset.caption || "",
      ariaLabel: el.dataset.ariaLabel || "Mostachar — Conseiller marchés publics",
    });
    el.__mmInstance = inst;
  }

  function autoMountAll() {
    document.querySelectorAll("[data-mostachar-mascot]").forEach((el) => {
      if (el.dataset.deferMount === "idle") {
        const start = () => {
          if ("requestIdleCallback" in window) {
            window.requestIdleCallback(() => mountEl(el), { timeout: 2000 });
          } else {
            setTimeout(() => mountEl(el), 350);
          }
        };
        if (document.readyState === "complete") {
          start();
        } else {
          window.addEventListener("load", start, { once: true });
        }
        return;
      }
      mountEl(el);
    });
  }

  window.MostacharMascot = { mount, celebrate, autoMountAll };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", autoMountAll, { once: true });
  } else {
    autoMountAll();
  }
})();
