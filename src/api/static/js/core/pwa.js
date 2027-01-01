/**
 * Mostachar Progressive Web App (PWA) & >=70% High-Score Notification Controller
 * Shared across index.html SPA and all multi-page views (via layouts/base.html).
 */
(function () {
    if (typeof window === 'undefined') return;

    const ALERTS_ENABLED_KEY = 'bergag_pwa_alerts_70_v1';
    const BATCH_ALERTS_ENABLED_KEY = 'bergag_pwa_batch_progress_v1';
    const NOTIFIED_LEDGER_KEY = 'bergag_pwa_notified_70_v1';
    const PROFILE_STORAGE_KEY = 'bergag_active_profile';
    const POLL_INTERVAL_MS = 5 * 60 * 1000; // 5 minutes while open/backgrounded
    const BATCH_POLL_ACTIVE_MS = 8 * 1000;
    const BATCH_POLL_IDLE_MS = 25 * 1000;
    const MIN_SCORE_THRESHOLD = 70;

    let deferredInstallPrompt = window.__BERGAG_PWA_PROMPT__ || null;
    let swRegistration = null;
    let pollTimer = null;
    let batchPollTimer = null;
    let checkInFlight = false;
    let batchCheckInFlight = false;
    let batchNotifForbidden = false;
    let lastBatchSnapshot = null;
    let lastNotifiedBatchSig = '';
    let lastCheckedTs = 0;
    let alertsReqSeq = 0;
    let radarPrewarmTimer = null;
    let radarPrewarmInFlight = false;
    let radarTier2Timer = null;
    let radarTier2InFlight = false;
    let radarPrewarmAbortCtrl = null;
    let radarPrewarmListenersBound = false;

    function abortRadarPrewarm() {
        if (radarPrewarmTimer) {
            clearTimeout(radarPrewarmTimer);
            radarPrewarmTimer = null;
        }
        if (radarTier2Timer) {
            clearTimeout(radarTier2Timer);
            radarTier2Timer = null;
        }
        if (radarPrewarmAbortCtrl) {
            try { radarPrewarmAbortCtrl.abort(); } catch (e) {}
            radarPrewarmAbortCtrl = null;
        }
        try {
            const store = window.Alpine?.store?.('pwa');
            if (store && store.prewarmStatus?.active) {
                store.prewarmStatus = { active: false, phase: '', label: '' };
            }
        } catch (e) {}
    }

    function bindRadarPrewarmAbortListeners() {
        if (radarPrewarmListenersBound || typeof window === 'undefined') return;
        radarPrewarmListenersBound = true;
        window.addEventListener('pagehide', abortRadarPrewarm, { passive: true });
        window.addEventListener('beforeunload', abortRadarPrewarm, { passive: true });
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) abortRadarPrewarm();
        }, { passive: true });
        // Abort background prewarm the instant the user clicks any internal link so navigation always gets priority.
        document.addEventListener('click', (ev) => {
            const a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
            if (!a || a.target === '_blank' || a.hasAttribute('download')) return;
            const href = a.getAttribute('href') || '';
            if (href && !href.startsWith('#') && !href.startsWith('javascript:')) {
                abortRadarPrewarm();
            }
        }, { capture: true, passive: true });
    }

    function _prewarmYield(ms, signal) {
        return new Promise((resolve) => {
            if (signal?.aborted) return resolve();
            const t = setTimeout(resolve, ms);
            if (signal) {
                signal.addEventListener('abort', () => { clearTimeout(t); resolve(); }, { once: true });
            }
        });
    }

    function detectIos() {
        const ua = navigator.userAgent || '';
        const isAppleTouch = /iPad|iPhone|iPod/.test(ua) ||
            (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
        return isAppleTouch && !window.MSStream;
    }

    function detectStandalone() {
        return (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
            window.navigator.standalone === true;
    }

    function isSecureContextForPush() {
        return Boolean(window.isSecureContext || ['localhost', '127.0.0.1'].includes(window.location.hostname));
    }

    function _isPlatformAdmin() {
        try {
            if (window.Alpine?.store?.('app')?.isAuthenticated) {
                return Boolean(window.Alpine.store('app').currentUser?.is_platform_admin);
            }
            if (window.__BERGAG_SSR_USER__ && window.__BERGAG_SSR_USER__.email) {
                return Boolean(window.__BERGAG_SSR_USER__.is_platform_admin);
            }
            if (window.BergagAPI?.isPlatformAdmin) {
                return Boolean(window.BergagAPI.isPlatformAdmin());
            }
        } catch (e) {}
        return false;
    }

    function _tenantStorageKey(baseKey) {
        return window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey(baseKey) : baseKey;
    }

    function readNotifiedLedger() {
        try {
            const raw = localStorage.getItem(_tenantStorageKey(NOTIFIED_LEDGER_KEY));
            const parsed = raw ? JSON.parse(raw) : {};
            return (parsed && typeof parsed === 'object') ? parsed : {};
        } catch (e) {
            return {};
        }
    }

    function writeNotifiedLedger(ledger) {
        try {
            const now = Date.now();
            const cutoff = now - 72 * 3600 * 1000; // keep 72h history
            const entries = Object.entries(ledger)
                .filter(([, ts]) => typeof ts === 'number' && ts >= cutoff)
                .sort((a, b) => b[1] - a[1])
                .slice(0, 300);
            localStorage.setItem(_tenantStorageKey(NOTIFIED_LEDGER_KEY), JSON.stringify(Object.fromEntries(entries)));
        } catch (e) {}
    }

    function resolveActiveProfile() {
        try {
            const secMatch = window.location.pathname.match(/\/(?:offres(?:\/(?:bdc|ao|all))?\/)?secteur\/([^/?#]+)/i);
            if (secMatch && secMatch[1]) {
                return decodeURIComponent(secMatch[1]).replace(/-/g, '_');
            }
            const urlProf = new URLSearchParams(window.location.search).get('profile');
            if (urlProf) return urlProf;
            if (window.BergagAPI?.getActiveProfile) {
                const apiProf = window.BergagAPI.getActiveProfile('');
                if (apiProf) return apiProf;
            }
            const saved = localStorage.getItem(_tenantStorageKey(PROFILE_STORAGE_KEY)) || localStorage.getItem(_tenantStorageKey('bergag_selected_profile'));
            if (saved) return saved;
            const userJson = localStorage.getItem('bergag_user');
            if (userJson) {
                const u = JSON.parse(userJson);
                if (u && u.default_profile) return u.default_profile;
            }
        } catch (e) {}
        if (window.__BERGAG_SSR_USER__ && window.__BERGAG_SSR_USER__.default_profile) {
            return window.__BERGAG_SSR_USER__.default_profile;
        }
        try {
            if (window.Alpine && window.Alpine.store('app') && window.Alpine.store('app').currentUser?.default_profile) {
                return window.Alpine.store('app').currentUser.default_profile;
            }
        } catch (e) {}
        return 'all';
    }

    function showToastMessage(msg, type, duration = 5000) {
        const safeDuration = Number(duration) > 0 ? Number(duration) : 5000;
        try {
            if (typeof window.__BERGAG_SHOW_TOAST__ === 'function') {
                window.__BERGAG_SHOW_TOAST__(msg, type || 'info', safeDuration);
                return;
            }
            if (window.Alpine && window.Alpine.store('app') && typeof window.Alpine.store('app').showToast === 'function') {
                window.Alpine.store('app').showToast(msg, type || 'info', safeDuration);
                return;
            }
        } catch (e) {}
        try {
            const existing = document.getElementById('bergag-pwa-fallback-toast');
            if (existing) existing.remove();
            const el = document.createElement('div');
            el.id = 'bergag-pwa-fallback-toast';
            const bg = type === 'warning' ? '#b45309' : (type === 'success' ? '#047857' : '#1e293b');
            el.style.cssText = `position:fixed;top:20px;right:20px;z-index:99999;background:${bg};color:#fff;padding:12px 16px;border-radius:12px;font:600 12px/1.4 Inter,sans-serif;box-shadow:0 10px 25px rgba(0,0,0,0.45);max-width:360px;`;
            el.textContent = msg;
            document.body.appendChild(el);
            setTimeout(() => { if (el.parentNode) el.remove(); }, safeDuration);
        } catch (e2) {}
    }

    function showInAppAlertBanner({ title, body, url }) {
        try {
            const existing = document.getElementById('bergag-pwa-alert-banner');
            if (existing) existing.remove();

            const card = document.createElement('div');
            card.id = 'bergag-pwa-alert-banner';
            card.className = 'fixed top-16 right-4 z-[99998] w-[calc(100vw-2rem)] max-w-sm bg-[#11141b] border border-emerald-500/45 rounded-2xl p-3.5 shadow-2xl text-xs text-slate-100 space-y-2';

            const row = document.createElement('div');
            row.className = 'flex items-start justify-between gap-2';

            const info = document.createElement('div');
            info.className = 'min-w-0 space-y-0.5';
            const tEl = document.createElement('div');
            tEl.className = 'font-bold text-emerald-300 leading-snug';
            tEl.textContent = title || 'Alerte Mostachar ≥ 70%';
            const bEl = document.createElement('div');
            bEl.className = 'text-[11px] text-slate-300 line-clamp-2';
            bEl.textContent = body || '';
            info.appendChild(tEl);
            if (body) info.appendChild(bEl);

            const closeBtn = document.createElement('button');
            closeBtn.type = 'button';
            closeBtn.className = 'text-slate-400 hover:text-white text-base leading-none px-1 shrink-0';
            closeBtn.textContent = '×';
            closeBtn.onclick = () => card.remove();

            row.appendChild(info);
            row.appendChild(closeBtn);
            card.appendChild(row);

            if (url) {
                const act = document.createElement('a');
                act.href = url;
                act.className = 'inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold text-[11px]';
                act.textContent = 'Ouvrir l’offre →';
                card.appendChild(act);
            }

            document.body.appendChild(card);
            setTimeout(() => { if (card.parentNode) card.remove(); }, 9000);
        } catch (e) {}
    }

    async function getActiveSwRegistration() {
        if (!('serviceWorker' in navigator)) return null;
        try {
            if (!window.__bergagSwControllerHooked) {
                window.__bergagSwControllerHooked = true;
                const hadController = Boolean(navigator.serviceWorker.controller);
                let reloadingForSwUpdate = false;
                navigator.serviceWorker.addEventListener('controllerchange', () => {
                    if (!hadController || reloadingForSwUpdate) return;
                    reloadingForSwUpdate = true;
                    // Auto-refresh once when a new SW deploys so installed PWAs pick up new JS/HTML without manual reinstall
                    window.location.reload();
                });
            }
            if (!swRegistration) {
                swRegistration = await navigator.serviceWorker.register('/sw.js', { scope: '/', updateViaCache: 'none' });
            }
            swRegistration.update().catch(() => null);
            if (swRegistration.active) return swRegistration;
            const ready = await Promise.race([
                navigator.serviceWorker.ready,
                new Promise((resolve) => setTimeout(() => resolve(swRegistration), 1800)),
            ]);
            if (ready) swRegistration = ready;
            return swRegistration;
        } catch (err) {
            console.warn('[Mostachar PWA] ServiceWorker registration failed:', err);
            return null;
        }
    }

    const pwaState = {
        swReady: false,
        canNativeInstall: Boolean(deferredInstallPrompt),
        isInstalled: detectStandalone(),
        isIos: detectIos(),
        installGuideOpen: false,
        clearingCache: false,
        updateProgress: {
            active: false,
            pct: 0,
            step: 0,
            total: 4,
            label: '',
        },
        notifSupported: typeof window !== 'undefined' && 'Notification' in window,
        notifPermission: (typeof Notification !== 'undefined' && Notification.permission) ? Notification.permission : 'default',
        notifEnabled: false,
        batchProgressEnabled: true,
        activeBatchSummary: null,
        osNotifGranted: false,
        checkingAlerts: false,
        lastCheckText: '',
        lastMatchCount: null,
        recentAlerts: [],
        diagNote: '',
        minScore: MIN_SCORE_THRESHOLD,
        prewarmStatus: { active: false, phase: '', label: '' },

        syncState() {
            this.isInstalled = detectStandalone();
            this.canNativeInstall = Boolean(deferredInstallPrompt) && !this.isInstalled;
            this.notifSupported = typeof window !== 'undefined' && 'Notification' in window;
            this.notifPermission = (typeof Notification !== 'undefined' && Notification.permission) ? Notification.permission : 'default';
            this.osNotifGranted = this.notifSupported && this.notifPermission === 'granted';

            let storedEnabled = false;
            let storedBatchEnabled = true;
            try {
                storedEnabled = localStorage.getItem(_tenantStorageKey(ALERTS_ENABLED_KEY)) === '1';
                const rawBatch = localStorage.getItem(_tenantStorageKey(BATCH_ALERTS_ENABLED_KEY));
                if (rawBatch === '0') storedBatchEnabled = false;
            } catch (e) {}

            // Alert scanning runs if user enabled alerts (using OS popups if granted, or in-app banner fallback)
            this.notifEnabled = storedEnabled;
            this.batchProgressEnabled = storedBatchEnabled;
            this.diagNote = this._computeDiagNote();
        },

        _computeDiagNote() {
            if (!this.notifEnabled) return '';
            if (!isSecureContextForPush()) {
                return 'Mode in-app actif (HTTPS requis pour popups OS)';
            }
            if (!this.notifSupported) {
                if (this.isIos && !this.isInstalled) {
                    return 'Mode in-app actif (iOS : installez PWA pour push)';
                }
                return 'Mode in-app actif (navigateur sans API Notification)';
            }
            if (this.notifPermission === 'denied') {
                return 'Mode in-app actif (notifs bloquées dans ce navigateur)';
            }
            if (this.notifPermission === 'granted') {
                return 'Popups navigateur + alertes in-app actifs';
            }
            return 'Mode in-app actif';
        },

        setActiveProfile(profileId, { forceRefresh = false } = {}) {
            if (!profileId) return;
            const normalized = String(profileId).trim();
            let prev = '';
            try {
                prev = window.BergagAPI?.getActiveProfile
                    ? window.BergagAPI.getActiveProfile('')
                    : (localStorage.getItem(_tenantStorageKey(PROFILE_STORAGE_KEY)) || '');
                if (window.BergagAPI?.setActiveProfile) {
                    window.BergagAPI.setActiveProfile(normalized);
                } else {
                    localStorage.setItem(_tenantStorageKey(PROFILE_STORAGE_KEY), normalized);
                    localStorage.setItem(_tenantStorageKey('bergag_selected_profile'), normalized);
                }
            } catch (e) {}
            if (normalized !== prev || forceRefresh) {
                this.recentAlerts = [];
                this.lastMatchCount = null;
                this.scheduleRadarPrewarm({ profile: normalized, delayMs: 650, force: false });
            }
            if (forceRefresh) {
                return this.refreshSectorAlerts({ profile: normalized });
            }
        },

        _resolveRadarEligibility() {
            const p = (window.location.pathname || '').toLowerCase();
            // Never compete for sockets/workers on Radar itself, auth pages, or Avis/AO/Dossier/Admin detail workflows.
            if (
                p.startsWith('/radar')
                || p.startsWith('/login')
                || p.startsWith('/mot-de-passe')
                || p.startsWith('/avis/')
                || p.startsWith('/ao/')
                || p.startsWith('/dossier')
                || p.startsWith('/admin')
                || p.startsWith('/settings')
            ) {
                return { eligible: false, resolved: true, role: '' };
            }
            let u = null;
            if (window.__BERGAG_SSR_USER__ && window.__BERGAG_SSR_USER__.email) {
                u = window.__BERGAG_SSR_USER__;
            } else if (window.Alpine?.store?.('app')?.isAuthenticated && window.Alpine.store('app').currentUser?.email) {
                u = window.Alpine.store('app').currentUser;
            } else if (window.BergagAPI?.getCurrentUser) {
                u = window.BergagAPI.getCurrentUser();
            } else {
                try {
                    const raw = localStorage.getItem('bergag_user');
                    if (raw) u = JSON.parse(raw);
                } catch (e) {}
            }
            if (!u || !u.email) {
                const hasTok = Boolean(window.BergagAPI?.getToken?.());
                return { eligible: false, resolved: !hasTok, role: '' };
            }
            const role = String(u.role || 'viewer').toLowerCase();
            return { eligible: ['admin', 'analyst'].includes(role), resolved: true, role };
        },

        _compactRadarOppSummary(data) {
            if (!data || typeof data !== 'object') return data;
            const niches = Array.isArray(data.niches) ? data.niches.slice(0, 15).map((n) => ({
                ...n,
                monthly: [],
                histogram: [],
                regions: [],
                top_buyers: Array.isArray(n.top_buyers) ? n.top_buyers.slice(0, 3) : [],
                top_winners: Array.isArray(n.top_winners) ? n.top_winners.slice(0, 3) : [],
            })) : [];
            return {
                meta: { ...(data.meta || {}), compact_local: true },
                brief: Array.isArray(data.brief) ? data.brief.slice(0, 3) : [],
                niches,
                unclassified_clusters: [],
                data_gaps: Array.isArray(data.data_gaps) ? data.data_gaps.slice(0, 3) : [],
            };
        },

        async getRadarCachedEntry(cacheKey, knownEpoch = '') {
            const epKnown = String(knownEpoch || window.BergagAPI?.getKnownRadarEpoch?.() || '');
            if (typeof caches !== 'undefined') {
                try {
                    const cache = await caches.open('bergag-radar-data-v1');
                    const reqUrl = `${window.location.origin}/__bergag_radar_cache__/${encodeURIComponent(String(cacheKey || ''))}`;
                    const res = await cache.match(reqUrl);
                    if (res) {
                        const entry = await res.json().catch(() => null);
                        const epochOk = !epKnown || !entry?.radarEpoch || entry.radarEpoch === epKnown;
                        if (entry && entry.data && Array.isArray(entry.data.niches) && epochOk) {
                            return { data: entry.data, ts: Number(entry.ts || 0), radarEpoch: entry.radarEpoch || '', source: 'cache_storage' };
                        }
                    }
                } catch (e) {}
            }
            try {
                const raw = localStorage.getItem('bergag_radar_opp_cache_v1');
                if (raw) {
                    const map = JSON.parse(raw);
                    const entry = map && typeof map === 'object' ? map[cacheKey] : null;
                    const epochOk = !epKnown || !entry?.radarEpoch || entry.radarEpoch === epKnown;
                    if (entry && entry.data && Array.isArray(entry.data.niches) && epochOk) {
                        return { data: entry.data, ts: Number(entry.ts || 0), radarEpoch: entry.radarEpoch || '', source: 'local_storage' };
                    }
                }
            } catch (e) {}
            return null;
        },

        async saveRadarCachedEntry(cacheKey, data, radarEpoch = '') {
            if (!cacheKey || !data || !Array.isArray(data.niches)) return;
            const ep = String(radarEpoch || data?.meta?.radar_epoch || window.BergagAPI?.getKnownRadarEpoch?.() || '');
            const ts = Date.now();
            if (typeof caches !== 'undefined') {
                try {
                    const cache = await caches.open('bergag-radar-data-v1');
                    const reqUrl = `${window.location.origin}/__bergag_radar_cache__/${encodeURIComponent(String(cacheKey))}`;
                    await cache.put(
                        reqUrl,
                        new Response(JSON.stringify({ ts, radarEpoch: ep, data }), {
                            headers: { 'Content-Type': 'application/json', 'X-Bergag-Cached-At': String(ts) },
                        })
                    );
                } catch (e) {}
            }
            try {
                const compact = this._compactRadarOppSummary(data);
                localStorage.setItem('bergag_radar_opp_last_v2', JSON.stringify(compact));
                let map = {};
                const raw = localStorage.getItem('bergag_radar_opp_cache_v1');
                if (raw) {
                    const parsed = JSON.parse(raw);
                    if (parsed && typeof parsed === 'object') map = parsed;
                }
                map[cacheKey] = { ts, radarEpoch: ep, data: compact };
                const entries = Object.entries(map).sort((a, b) => (b[1]?.ts || 0) - (a[1]?.ts || 0)).slice(0, 4);
                localStorage.setItem('bergag_radar_opp_cache_v1', JSON.stringify(Object.fromEntries(entries)));
            } catch (e) {}
        },

        getInflightRadarMeta(cacheKey) {
            try {
                const raw = sessionStorage.getItem('bergag_radar_inflight_v1');
                if (!raw) return null;
                const map = JSON.parse(raw);
                const item = map && typeof map === 'object' ? map[cacheKey] : null;
                if (!item || !item.startedAt) return null;
                if ((Date.now() - Number(item.startedAt)) > 90000) return null;
                return item;
            } catch (e) {
                return null;
            }
        },

        setInflightRadarMeta(cacheKey, meta) {
            try {
                let map = {};
                const raw = sessionStorage.getItem('bergag_radar_inflight_v1');
                if (raw) {
                    const parsed = JSON.parse(raw);
                    if (parsed && typeof parsed === 'object') map = parsed;
                }
                map[cacheKey] = { startedAt: Date.now(), ...(meta || {}) };
                sessionStorage.setItem('bergag_radar_inflight_v1', JSON.stringify(map));
            } catch (e) {}
        },

        clearInflightRadarMeta(cacheKey) {
            try {
                const raw = sessionStorage.getItem('bergag_radar_inflight_v1');
                if (!raw) return;
                const map = JSON.parse(raw);
                if (map && typeof map === 'object' && cacheKey in map) {
                    delete map[cacheKey];
                    sessionStorage.setItem('bergag_radar_inflight_v1', JSON.stringify(map));
                }
            } catch (e) {}
        },

        async queryRadarJobStatus(cacheKey, radarEpoch = '') {
            const ctrl = typeof navigator !== 'undefined' && navigator.serviceWorker ? navigator.serviceWorker.controller : null;
            if (!ctrl) {
                const localMeta = this.getInflightRadarMeta(cacheKey);
                return localMeta ? { status: 'running', startedAt: localMeta.startedAt, phase: 2, source: 'session' } : { status: 'idle' };
            }
            return new Promise((resolve) => {
                let settled = false;
                const finish = (val) => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer);
                    try { navigator.serviceWorker.removeEventListener('message', onMsg); } catch (e) {}
                    resolve(val);
                };
                const onMsg = (ev) => {
                    const d = ev?.data;
                    if (d && d.type === 'BERGAG_RADAR_JOB_STATE' && d.cacheKey === cacheKey) {
                        finish(d);
                    }
                };
                const timer = setTimeout(() => {
                    const localMeta = this.getInflightRadarMeta(cacheKey);
                    finish(localMeta ? { status: 'running', startedAt: localMeta.startedAt, phase: 2, source: 'session' } : { status: 'idle' });
                }, 400);
                try {
                    navigator.serviceWorker.addEventListener('message', onMsg);
                    ctrl.postMessage({ type: 'BERGAG_RADAR_STATUS', cacheKey, radarEpoch: String(radarEpoch || '') });
                } catch (e) {
                    finish({ status: 'idle' });
                }
            });
        },

        requestRadarOpportunities({ cacheKey, url, radarEpoch = '', force = false, onState = null } = {}) {
            const existingMeta = this.getInflightRadarMeta(cacheKey);
            const startedAtInit = existingMeta?.startedAt || Date.now();
            this.setInflightRadarMeta(cacheKey, { startedAt: startedAtInit, status: 'running' });

            const directFetch = async () => {
                try {
                    const headers = window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {};
                    const r = await fetch(url, { credentials: 'same-origin', headers });
                    if (!r || !r.ok) {
                        this.clearInflightRadarMeta(cacheKey);
                        return { ok: false, status: r?.status || 0, startedAt: startedAtInit };
                    }
                    const rEp = r.headers?.get('X-Bergag-Radar-Epoch');
                    const fEp = r.headers?.get('X-Bergag-Feed-Epoch');
                    if (r.headers && window.BergagAPI?.syncServerEpochs) {
                        window.BergagAPI.syncServerEpochs({ radarEpoch: rEp, feedEpoch: fEp });
                    }
                    const data = await r.json();
                    const finalEp = String(rEp || data?.meta?.radar_epoch || radarEpoch || '');
                    // NEVER persist empty/warming/stale responses in client CacheStorage.
                    const isCacheable = Boolean(
                        data &&
                        Array.isArray(data.niches) &&
                        !data?.meta?.warming &&
                        !(data?.meta?.stale && data?.meta?.refreshing)
                    );
                    if (isCacheable) {
                        await this.saveRadarCachedEntry(cacheKey, data, finalEp);
                    }
                    this.clearInflightRadarMeta(cacheKey);
                    return { ok: true, fromCache: false, data, ts: Date.now(), radarEpoch: finalEp, startedAt: startedAtInit };
                } catch (e) {
                    this.clearInflightRadarMeta(cacheKey);
                    return { ok: false, status: 0, error: e, startedAt: startedAtInit };
                }
            };

            const ctrl = typeof navigator !== 'undefined' && navigator.serviceWorker ? navigator.serviceWorker.controller : null;
            if (!ctrl) {
                return directFetch();
            }

            return new Promise((resolve) => {
                let settled = false;
                let acked = false;
                let bc = null;

                const cleanup = () => {
                    clearTimeout(ackTimer);
                    try { navigator.serviceWorker.removeEventListener('message', onMsg); } catch (e) {}
                    if (bc) {
                        try { bc.close(); } catch (e) {}
                        bc = null;
                    }
                };
                const finish = (result) => {
                    if (settled) return;
                    settled = true;
                    cleanup();
                    resolve(result);
                };
                const handleEvent = async (d) => {
                    if (!d || d.type !== 'BERGAG_RADAR_JOB_STATE' || d.cacheKey !== cacheKey) return;
                    acked = true;
                    clearTimeout(ackTimer);
                    if (d.status === 'running') {
                        const stAt = Number(d.startedAt || startedAtInit);
                        this.setInflightRadarMeta(cacheKey, { startedAt: stAt, status: 'running' });
                        if (typeof onState === 'function') {
                            try { onState({ status: 'running', startedAt: stAt, phase: d.phase || 2 }); } catch (e) {}
                        }
                        return;
                    }
                    if (d.status === 'done' && d.data) {
                        if (window.BergagAPI?.syncServerEpochs && (d.radarEpoch || d.feedEpoch)) {
                            window.BergagAPI.syncServerEpochs({ radarEpoch: d.radarEpoch, feedEpoch: d.feedEpoch });
                        }
                        await this.saveRadarCachedEntry(cacheKey, d.data, d.radarEpoch || '');
                        this.clearInflightRadarMeta(cacheKey);
                        finish({
                            ok: true,
                            fromCache: Boolean(d.fromCache),
                            data: d.data,
                            ts: Number(d.ts || Date.now()),
                            radarEpoch: d.radarEpoch || '',
                            startedAt: Number(d.startedAt || startedAtInit),
                        });
                        return;
                    }
                    if (d.status === 'error') {
                        this.clearInflightRadarMeta(cacheKey);
                        finish({
                            ok: false,
                            status: Number(d.statusCode || 0),
                            message: d.message || '',
                            startedAt: Number(d.startedAt || startedAtInit),
                        });
                    }
                };
                const onMsg = (ev) => { handleEvent(ev?.data); };
                if (typeof BroadcastChannel !== 'undefined') {
                    try {
                        bc = new BroadcastChannel('bergag-radar-sync');
                        bc.onmessage = (ev) => { handleEvent(ev?.data); };
                    } catch (e) {}
                }
                try { navigator.serviceWorker.addEventListener('message', onMsg); } catch (e) {}

                const ackTimer = setTimeout(() => {
                    if (!acked && !settled) {
                        cleanup();
                        directFetch().then(finish);
                    }
                }, 1500);

                try {
                    const headers = window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {};
                    ctrl.postMessage({
                        type: 'BERGAG_RADAR_FETCH',
                        cacheKey,
                        url,
                        headers,
                        radarEpoch: String(radarEpoch || ''),
                        force: Boolean(force),
                    });
                } catch (e) {
                    cleanup();
                    directFetch().then(finish);
                }
            });
        },

        scheduleRadarPrewarm({ profile = null, delayMs = 4500, force = false, attempt = 0 } = {}) {
            bindRadarPrewarmAbortListeners();
            if (radarPrewarmTimer) {
                clearTimeout(radarPrewarmTimer);
                radarPrewarmTimer = null;
            }
            const run = () => {
                if (!force && typeof document !== 'undefined' && document.hidden) return;
                if (!force && typeof window !== 'undefined' && window.__BERGAG_RADAR_ACTIVE_LOADING__ && attempt < 6) {
                    radarPrewarmTimer = setTimeout(() => {
                        this.scheduleRadarPrewarm({ profile, delayMs: 2500, force, attempt: attempt + 1 });
                    }, 2500);
                    return;
                }
                const elig = this._resolveRadarEligibility();
                if (!elig.resolved && attempt < 3) {
                    radarPrewarmTimer = setTimeout(() => {
                        this.scheduleRadarPrewarm({ profile, delayMs: 1800, force, attempt: attempt + 1 });
                    }, 1800);
                    return;
                }
                if (!elig.eligible) return;
                if (typeof window.requestIdleCallback === 'function' && !force) {
                    window.requestIdleCallback(() => {
                        this.prewarmRadarData({ profile, force });
                    }, { timeout: 3000 });
                } else {
                    this.prewarmRadarData({ profile, force });
                }
            };
            radarPrewarmTimer = setTimeout(run, Math.max(250, Number(delayMs) || 4500));
        },

        async prewarmRadarData({ profile = null, force = false } = {}) {
            if (radarPrewarmInFlight) return false;
            if (!force && typeof window !== 'undefined' && window.__BERGAG_RADAR_ACTIVE_LOADING__) {
                this.scheduleRadarPrewarm({ profile, delayMs: 2200, force: false, attempt: 1 });
                return false;
            }
            const elig = this._resolveRadarEligibility();
            if (!elig.eligible) return false;

            const pid = String(profile || resolveActiveProfile() || 'all').trim() || 'all';
            const scope = pid === 'all' ? 'all' : 'profile';
            const oppKey = ['bdc', 'rolling', 'd', '12', 'segment', scope, pid, ''].join('|');
            const mktKey = ['', '', '', 'all', 'all', 'all', 'bdc', 'amount', 'award', ''].join('|');
            const mktStoreKey = _tenantStorageKey('bergag_radar_market_cache_v1');
            const profStoreKey = _tenantStorageKey('bergag_radar_profiles_v1');
            const knownEpoch = window.BergagAPI?.getKnownRadarEpoch?.() || '';
            const nowMs = Date.now();
            const TTL_MS = 1800000; // 30m (X-Bergag-Radar-Epoch invalidates instantly on data changes)

            let needOpp = Boolean(force);
            let needMkt = Boolean(force);
            let needProf = Boolean(force);
            try {
                if (!needOpp) {
                    const rawOpp = localStorage.getItem('bergag_radar_opp_cache_v1');
                    const oppMap = rawOpp ? JSON.parse(rawOpp) : null;
                    const e = oppMap && typeof oppMap === 'object' ? oppMap[oppKey] : null;
                    const epochOk = !knownEpoch || !e?.radarEpoch || e.radarEpoch === knownEpoch;
                    needOpp = !(epochOk && e && e.data && Array.isArray(e.data.niches) && (nowMs - Number(e.ts || 0)) < TTL_MS);
                }
                if (!needMkt) {
                    const rawMkt = localStorage.getItem(mktStoreKey);
                    const mktMap = rawMkt ? JSON.parse(rawMkt) : null;
                    const e = mktMap && typeof mktMap === 'object' ? mktMap[mktKey] : null;
                    const epochOk = !knownEpoch || !e?.radarEpoch || e.radarEpoch === knownEpoch;
                    needMkt = !(epochOk && e && e.data && Array.isArray(e.data.competitors) && (nowMs - Number(e.ts || 0)) < TTL_MS);
                }
                if (!needProf) {
                    const rawProf = localStorage.getItem(profStoreKey);
                    const profObj = rawProf ? JSON.parse(rawProf) : null;
                    needProf = !(profObj && Array.isArray(profObj.profiles) && profObj.profiles.length > 0 && (nowMs - Number(profObj.ts || 0)) < 300000);
                }
            } catch (e) {
                needOpp = true;
                needMkt = true;
                needProf = true;
            }

            if (!needOpp && !needMkt && !needProf) {
                this.scheduleTier2Prewarm({ profile: pid, force: false });
                return true;
            }

            radarPrewarmInFlight = true;
            if (radarPrewarmAbortCtrl) {
                try { radarPrewarmAbortCtrl.abort(); } catch (e) {}
            }
            radarPrewarmAbortCtrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
            const signal = radarPrewarmAbortCtrl ? radarPrewarmAbortCtrl.signal : undefined;
            const fetchJson = async (url) => {
                if (signal?.aborted || (typeof document !== 'undefined' && document.hidden && !force)) return null;
                const baseHeaders = window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {};
                const headers = { ...baseHeaders, 'X-Bergag-Prewarm': '1' };
                const r = await fetch(url, { credentials: 'same-origin', headers, signal, priority: 'low' });
                if (!r.ok) return null;
                if (r.headers && window.BergagAPI?.syncServerEpochs) {
                    window.BergagAPI.syncServerEpochs({
                        radarEpoch: r.headers.get('X-Bergag-Radar-Epoch'),
                        feedEpoch: r.headers.get('X-Bergag-Feed-Epoch'),
                    });
                }
                return r.json().catch(() => null);
            };

            try {
                this.prewarmStatus = { active: true, phase: 'opportunities', label: 'Préchargement Radar & Redis en arrière-plan…' };
                if (needOpp) {
                    const oppUrl = `/api/radar/opportunities?type=bdc&mode=rolling&window=12&level=segment&scope=${encodeURIComponent(scope)}&profile_id=${encodeURIComponent(pid)}`;
                    const data = await fetchJson(oppUrl);
                    if (data && Array.isArray(data.niches) && !data?.meta?.warming) {
                        const ep = String(data?.meta?.radar_epoch || window.BergagAPI?.getKnownRadarEpoch?.() || '');
                        await this.saveRadarCachedEntry(oppKey, data, ep);
                    }
                    await _prewarmYield(350, signal);
                }

                if (needProf && !signal?.aborted) {
                    const list = await fetchJson('/api/profiles');
                    if (Array.isArray(list)) {
                        try {
                            localStorage.setItem(profStoreKey, JSON.stringify({ ts: Date.now(), profiles: list }));
                        } catch (e) {}
                    }
                    await _prewarmYield(350, signal);
                }

                if (needMkt && !signal?.aborted && !(typeof window !== 'undefined' && window.__BERGAG_RADAR_ACTIVE_LOADING__ && !force)) {
                    this.prewarmStatus = { active: true, phase: 'market', label: 'Préchargement Observatoire Marché…' };
                    // Strictly sequential (concurrency=1, low priority) so 5/6 browser sockets & 3/4 workers stay free for user actions.
                    const sectorOverview = await fetchJson('/api/analytics/sector-overview?source_type=bdc');
                    await _prewarmYield(350, signal);
                    const seasonality = await fetchJson('/api/analytics/seasonality?source_type=bdc&date_basis=award');
                    await _prewarmYield(350, signal);
                    const activeTargetBuyers = await fetchJson('/api/analytics/active-buyers?source_type=bdc&limit=5');
                    await _prewarmYield(350, signal);
                    const competitors = await fetchJson('/api/analytics/competitors?limit=30&page=1&source_type=bdc&sort_by=amount');
                    await _prewarmYield(350, signal);
                    const buyers = await fetchJson('/api/analytics/buyers?alert=all&source_type=bdc&limit=30');
                    await _prewarmYield(350, signal);
                    const dataQuality = await fetchJson('/api/analytics/data-quality?source_type=bdc');
                    if (!signal?.aborted && (Array.isArray(competitors) || Array.isArray(buyers) || seasonality)) {
                        try {
                            const ep = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                            let map = {};
                            const raw = localStorage.getItem(mktStoreKey);
                            if (raw) {
                                const parsed = JSON.parse(raw);
                                if (parsed && typeof parsed === 'object') map = parsed;
                            }
                            map[mktKey] = {
                                ts: Date.now(),
                                radarEpoch: ep,
                                data: {
                                    sourceType: 'bdc',
                                    competitors: Array.isArray(competitors) ? competitors : [],
                                    buyers: Array.isArray(buyers) ? buyers : [],
                                    sectorOverview: sectorOverview || null,
                                    seasonality: seasonality || null,
                                    activeTargetBuyers: Array.isArray(activeTargetBuyers) ? activeTargetBuyers : [],
                                    dataQuality: dataQuality || null,
                                },
                            };
                            const entries = Object.entries(map).sort((a, b) => (b[1]?.ts || 0) - (a[1]?.ts || 0)).slice(0, 6);
                            localStorage.setItem(mktStoreKey, JSON.stringify(Object.fromEntries(entries)));
                        } catch (e) {}
                    }
                }

                this.scheduleTier2Prewarm({ profile: pid, force });
                return true;
            } catch (e) {
                return false;
            } finally {
                radarPrewarmInFlight = false;
                this.prewarmStatus = { active: false, phase: '', label: '' };
            }
        },

        scheduleTier2Prewarm({ profile = null, force = false } = {}) {
            if (radarTier2Timer) {
                clearTimeout(radarTier2Timer);
                radarTier2Timer = null;
            }
            const conn = typeof navigator !== 'undefined' ? navigator.connection : null;
            if (!force && conn && (conn.saveData || conn.effectiveType === '2g' || conn.effectiveType === 'slow-2g')) {
                return;
            }
            radarTier2Timer = setTimeout(() => {
                if (typeof window.requestIdleCallback === 'function' && !force) {
                    window.requestIdleCallback(() => {
                        this.prewarmTier2Data({ profile, force });
                    }, { timeout: 3500 });
                } else {
                    this.prewarmTier2Data({ profile, force });
                }
            }, 2200);
        },

        async prewarmTier2Data({ profile = null, force = false } = {}) {
            if (radarTier2InFlight) return false;
            if (!force && typeof window !== 'undefined' && window.__BERGAG_RADAR_ACTIVE_LOADING__) {
                this.scheduleTier2Prewarm({ profile, force: false });
                return false;
            }
            const elig = this._resolveRadarEligibility();
            if (!elig.eligible) return false;

            const pid = String(profile || resolveActiveProfile() || 'all').trim() || 'all';
            const scope = pid === 'all' ? 'all' : 'profile';
            const oppAoKey = ['ao', 'rolling', 'd', '12', 'segment', scope, pid, ''].join('|');
            const oppOverallKey = ['bdc', 'overall', 'd', '12', 'segment', scope, pid, ''].join('|');
            const mktAoKey = ['', '', '', 'all', 'all', 'all', 'ao', 'amount', 'award', ''].join('|');
            const mktStoreKey = _tenantStorageKey('bergag_radar_market_cache_v1');
            const segStoreKey = _tenantStorageKey('bergag_radar_seg_cache_v1');
            const knownEpoch = window.BergagAPI?.getKnownRadarEpoch?.() || '';
            const nowMs = Date.now();
            const TTL_MS = 1800000; // 30m (X-Bergag-Radar-Epoch invalidates instantly on data changes)

            let needAoOpp = Boolean(force);
            let needOverallOpp = Boolean(force);
            let needAoMkt = Boolean(force);
            let needSeg = Boolean(force);
            try {
                if (!needAoOpp || !needOverallOpp) {
                    const rawOpp = localStorage.getItem('bergag_radar_opp_cache_v1');
                    const oppMap = rawOpp ? JSON.parse(rawOpp) : null;
                    if (!needAoOpp) {
                        const e = oppMap && typeof oppMap === 'object' ? oppMap[oppAoKey] : null;
                        const epochOk = !knownEpoch || !e?.radarEpoch || e.radarEpoch === knownEpoch;
                        needAoOpp = !(epochOk && e && e.data && Array.isArray(e.data.niches) && (nowMs - Number(e.ts || 0)) < TTL_MS);
                    }
                    if (!needOverallOpp) {
                        const e2 = oppMap && typeof oppMap === 'object' ? oppMap[oppOverallKey] : null;
                        const epochOk2 = !knownEpoch || !e2?.radarEpoch || e2.radarEpoch === knownEpoch;
                        needOverallOpp = !(epochOk2 && e2 && e2.data && Array.isArray(e2.data.niches) && (nowMs - Number(e2.ts || 0)) < TTL_MS);
                    }
                }
                if (!needAoMkt) {
                    const rawMkt = localStorage.getItem(mktStoreKey);
                    const mktMap = rawMkt ? JSON.parse(rawMkt) : null;
                    const e = mktMap && typeof mktMap === 'object' ? mktMap[mktAoKey] : null;
                    const epochOk = !knownEpoch || !e?.radarEpoch || e.radarEpoch === knownEpoch;
                    needAoMkt = !(epochOk && e && e.data && Array.isArray(e.data.competitors) && (nowMs - Number(e.ts || 0)) < TTL_MS);
                }
                if (!needSeg) {
                    const rawSeg = localStorage.getItem(segStoreKey);
                    const segObj = rawSeg ? JSON.parse(rawSeg) : null;
                    const epochOk = !knownEpoch || !segObj?.radarEpoch || segObj.radarEpoch === knownEpoch;
                    needSeg = !(epochOk && segObj && segObj.data && (nowMs - Number(segObj.ts || 0)) < TTL_MS);
                }
            } catch (e) {
                needAoOpp = true;
                needAoMkt = true;
                needSeg = true;
            }

            radarTier2InFlight = true;
            const signal = radarPrewarmAbortCtrl ? radarPrewarmAbortCtrl.signal : undefined;
            const fetchJson = async (url) => {
                if (signal?.aborted || (typeof document !== 'undefined' && document.hidden && !force)) return null;
                const baseHeaders = window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {};
                const headers = { ...baseHeaders, 'X-Bergag-Prewarm': '1' };
                const r = await fetch(url, { credentials: 'same-origin', headers, signal, priority: 'low' });
                if (!r.ok) return null;
                if (r.headers && window.BergagAPI?.syncServerEpochs) {
                    window.BergagAPI.syncServerEpochs({
                        radarEpoch: r.headers.get('X-Bergag-Radar-Epoch'),
                        feedEpoch: r.headers.get('X-Bergag-Feed-Epoch'),
                    });
                }
                return r.json().catch(() => null);
            };

            try {
                // Sequential, low-priority Tier 2 warm (skips heavy `mode=overall` & 7-way AO `Promise.all` burst).
                if (needAoOpp && !signal?.aborted) {
                    const aoOppUrl = `/api/radar/opportunities?type=ao&mode=rolling&window=12&level=segment&scope=${encodeURIComponent(scope)}&profile_id=${encodeURIComponent(pid)}`;
                    const data = await fetchJson(aoOppUrl);
                    if (data && Array.isArray(data.niches) && !data?.meta?.warming) {
                        try {
                            const ep = String(data?.meta?.radar_epoch || window.BergagAPI?.getKnownRadarEpoch?.() || '');
                            let map = {};
                            const raw = localStorage.getItem('bergag_radar_opp_cache_v1');
                            if (raw) {
                                const parsed = JSON.parse(raw);
                                if (parsed && typeof parsed === 'object') map = parsed;
                            }
                            map[oppAoKey] = { ts: Date.now(), radarEpoch: ep, data };
                            const entries = Object.entries(map).sort((a, b) => (b[1]?.ts || 0) - (a[1]?.ts || 0)).slice(0, 8);
                            localStorage.setItem('bergag_radar_opp_cache_v1', JSON.stringify(Object.fromEntries(entries)));
                        } catch (e) {}
                    }
                    await _prewarmYield(450, signal);
                }

                if (needAoMkt && !signal?.aborted) {
                    const competitors = await fetchJson('/api/analytics/competitors?limit=30&page=1&source_type=ao&sort_by=amount');
                    await _prewarmYield(450, signal);
                    const buyers = await fetchJson('/api/analytics/buyers?alert=all&source_type=ao&limit=30');
                    await _prewarmYield(450, signal);
                    const sectorOverview = await fetchJson('/api/analytics/sector-overview?source_type=ao');
                    await _prewarmYield(450, signal);
                    const seasonality = await fetchJson('/api/analytics/seasonality?source_type=ao&date_basis=award');
                    await _prewarmYield(450, signal);
                    const activeTargetBuyers = await fetchJson('/api/analytics/active-buyers?source_type=ao&limit=5');
                    await _prewarmYield(450, signal);
                    const dataQuality = await fetchJson('/api/analytics/data-quality?source_type=ao');
                    if (!signal?.aborted && (Array.isArray(competitors) || Array.isArray(buyers) || seasonality)) {
                        try {
                            const ep = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                            let map = {};
                            const raw = localStorage.getItem(mktStoreKey);
                            if (raw) {
                                const parsed = JSON.parse(raw);
                                if (parsed && typeof parsed === 'object') map = parsed;
                            }
                            map[mktAoKey] = {
                                ts: Date.now(),
                                radarEpoch: ep,
                                data: {
                                    sourceType: 'ao',
                                    competitors: Array.isArray(competitors) ? competitors : [],
                                    buyers: Array.isArray(buyers) ? buyers : [],
                                    sectorOverview: sectorOverview || null,
                                    seasonality: seasonality || null,
                                    activeTargetBuyers: Array.isArray(activeTargetBuyers) ? activeTargetBuyers : [],
                                    dataQuality: dataQuality || null,
                                },
                            };
                            const entries = Object.entries(map).sort((a, b) => (b[1]?.ts || 0) - (a[1]?.ts || 0)).slice(0, 6);
                            localStorage.setItem(mktStoreKey, JSON.stringify(Object.fromEntries(entries)));
                        } catch (e) {}
                    }
                    await _prewarmYield(450, signal);
                }

                if (needSeg && !signal?.aborted) {
                    const seg = await fetchJson('/api/analytics/segmentation?source_type=bdc&limit=500');
                    if (seg && seg.company_segments) {
                        try {
                            const ep = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                            localStorage.setItem(segStoreKey, JSON.stringify({
                                ts: Date.now(),
                                radarEpoch: ep,
                                key: 'source_type=bdc',
                                data: seg,
                            }));
                        } catch (e) {}
                    }
                    await _prewarmYield(450, signal);
                }

                const curPath = (window.location.pathname || '').toLowerCase();
                if (!curPath.startsWith('/dossiers') && !signal?.aborted) {
                    const pip = await fetchJson('/api/pipeline');
                    if (pip && typeof pip === 'object') {
                        try {
                            localStorage.setItem(_tenantStorageKey('bergag_pipeline_swr_v1'), JSON.stringify({ ts: Date.now(), data: pip }));
                        } catch (e) {}
                    }
                }
                return true;
            } catch (e) {
                return false;
            } finally {
                radarTier2InFlight = false;
            }
        },

        async refreshSectorAlerts({ profile = null } = {}) {
            const targetProfile = (profile || resolveActiveProfile() || 'all').trim();
            const seq = ++alertsReqSeq;
            try {
                const { status, items } = await this._fetchAlertsPayload(targetProfile, { forceRefresh: true });
                if (seq !== alertsReqSeq) return 0;
                if (resolveActiveProfile() !== targetProfile) return 0;
                if (status >= 200 && status < 400) {
                    const list = Array.isArray(items) ? items : [];
                    this.lastMatchCount = list.length;
                    this.recentAlerts = list.slice(0, 5);
                    this.lastCheckText = new Date().toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
                    return list.length;
                }
            } catch (e) {}
            return 0;
        },

        installStatusLabel() {
            if (this.isInstalled) return 'Installée ✓';
            if (this.canNativeInstall) return 'Prête à installer';
            return this.isIos ? 'iPhone / iPad' : 'Guide local';
        },

        async registerServiceWorker() {
            const reg = await getActiveSwRegistration();
            if (reg && reg.active) {
                this.swReady = true;
            }
            return reg;
        },

        async forceRefreshApp() {
            if (this.clearingCache) return;
            this.clearingCache = true;

            const setStep = (step, pct, label) => {
                this.updateProgress = { active: true, pct, step, total: 4, label };
                try {
                    let el = document.getElementById('bergag-pwa-update-progress');
                    if (!el) {
                        el = document.createElement('div');
                        el.id = 'bergag-pwa-update-progress';
                        el.style.cssText = 'position:fixed;bottom:74px;left:12px;right:12px;max-width:420px;margin:0 auto;z-index:99999;background:rgba(13,17,26,0.96);backdrop-filter:blur(12px);border:1px solid rgba(16,185,129,0.45);border-radius:14px;padding:12px 14px;color:#e2e8f0;font:500 12px/1.4 Inter,sans-serif;box-shadow:0 20px 40px rgba(0,0,0,0.55);';
                        el.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;"><span id="bup-title" style="font-weight:700;color:#fff;font-size:12px;"></span><span id="bup-pct" style="font-family:monospace;font-weight:700;color:#34d399;font-size:12px;"></span></div><div style="width:100%;height:6px;background:#0f172a;border-radius:999px;overflow:hidden;"><div id="bup-bar" style="height:100%;width:0%;background:linear-gradient(90deg,#10b981,#22d3ee);transition:width .2s ease;border-radius:999px;"></div></div><div id="bup-sub" style="margin-top:6px;font-size:11px;color:#94a3b8;"></div>';
                        document.body.appendChild(el);
                    }
                    document.getElementById('bup-title').textContent = `📲 Mise à jour (${step}/4)`;
                    document.getElementById('bup-pct').textContent = `${pct}%`;
                    document.getElementById('bup-bar').style.width = `${pct}%`;
                    document.getElementById('bup-sub').textContent = label;
                } catch (e) {}
            };

            try {
                setStep(1, 20, 'Purge des caches Service Worker...');
                if ('caches' in window) {
                    const keys = await caches.keys();
                    await Promise.all(keys.map((k) => caches.delete(k)));
                }

                setStep(2, 50, 'Vérification de la dernière version du Service Worker...');
                if ('serviceWorker' in navigator) {
                    const regs = await navigator.serviceWorker.getRegistrations();
                    for (const reg of regs) {
                        try {
                            if (reg.active) reg.active.postMessage({ type: 'BERGAG_CLEAR_CACHE' });
                            await Promise.race([
                                reg.update(),
                                new Promise((resolve) => setTimeout(resolve, 1500)),
                            ]);
                        } catch (e) {}
                    }
                }

                setStep(3, 80, 'Purge des données locales obsolètes...');
                try {
                    Object.keys(localStorage).forEach((k) => {
                        if (k.startsWith('bergag_feed_swr_') || k.startsWith('bergag_radar_')) localStorage.removeItem(k);
                    });
                    sessionStorage.setItem(_tenantStorageKey('bergag_post_update_sync'), String(Date.now()));
                } catch (e) {}

                setStep(4, 100, 'Rechargement progressif des opportunités...');
                await new Promise((r) => setTimeout(r, 150));
            } catch (err) {
                console.warn('[Mostachar PWA] Force refresh error:', err);
            }
            try {
                const u = new URL(window.location.href);
                u.searchParams.set('_cb', String(Date.now()));
                window.location.replace(u.toString());
            } catch (e) {
                window.location.reload();
            }
        },

        async promptInstall() {
            this.syncState();
            if (this.isInstalled) {
                showToastMessage('Mostachar est déjà installée sur cet appareil.', 'info');
                return false;
            }
            if (deferredInstallPrompt) {
                try {
                    await deferredInstallPrompt.prompt();
                    const choice = await deferredInstallPrompt.userChoice;
                    if (choice && choice.outcome === 'accepted') {
                        deferredInstallPrompt = null;
                        window.__BERGAG_PWA_PROMPT__ = null;
                        this.canNativeInstall = false;
                        this.isInstalled = true;
                        showToastMessage("Application Mostachar installée localement !", 'success');
                        return true;
                    }
                    deferredInstallPrompt = null;
                    window.__BERGAG_PWA_PROMPT__ = null;
                    this.syncState();
                    return false;
                } catch (err) {
                    console.warn('[Mostachar PWA] Native prompt error:', err);
                }
            }
            this.openInstallGuide();
            return false;
        },

        openInstallGuide() {
            this.installGuideOpen = true;
            renderInstallGuideModal();
        },

        closeInstallGuide() {
            this.installGuideOpen = false;
            const modal = document.getElementById('bergag-pwa-guide-modal');
            if (modal) modal.remove();
        },

        async toggleScoreAlerts() {
            this.syncState();
            if (this.notifEnabled) {
                try { localStorage.setItem(_tenantStorageKey(ALERTS_ENABLED_KEY), '0'); } catch (e) {}
                this.notifEnabled = false;
                this.diagNote = '';
                if (pollTimer) {
                    clearInterval(pollTimer);
                    pollTimer = null;
                }
                showToastMessage('Notifications offres ≥ 70% désactivées.', 'info');
                return false;
            }

            // Enable alerts first so permission issues still support reliable in-app live alerts
            try { localStorage.setItem(_tenantStorageKey(ALERTS_ENABLED_KEY), '1'); } catch (e) {}
            this.notifEnabled = true;

            if (this.notifSupported && Notification.permission === 'default') {
                try {
                    this.notifPermission = await Notification.requestPermission();
                } catch (e) {
                    this.notifPermission = Notification.permission || 'denied';
                }
            } else if (this.notifSupported) {
                this.notifPermission = Notification.permission;
            }

            this.osNotifGranted = this.notifSupported && this.notifPermission === 'granted';
            this.diagNote = this._computeDiagNote();

            await this.registerServiceWorker();
            startPollingLoop();
            await this.checkHighScoreOffers({ notifyOnEnable: true });
            return true;
        },

        async deliverNotification({ title, body, url, tag, renotify = false, silent = false, forceBanner = false }) {
            let osDelivered = false;

            if (this.notifSupported && Notification.permission === 'granted') {
                const opts = {
                    body: body || '',
                    icon: '/static/icons/icon-192.png',
                    badge: '/static/icons/badge-96.png',
                    tag: tag || 'bergag-offer-alert',
                    renotify: Boolean(renotify),
                    silent: Boolean(silent),
                    data: { url: url || '/' },
                };

                const reg = await this.registerServiceWorker();
                if (reg && reg.active && typeof reg.showNotification === 'function') {
                    try {
                        await reg.showNotification(title, opts);
                        osDelivered = true;
                    } catch (err) {
                        console.warn('[Mostachar PWA] SW showNotification failed, falling back to window.Notification:', err);
                    }
                }

                if (!osDelivered) {
                    try {
                        const notif = new Notification(title, opts);
                        notif.onclick = () => {
                            window.focus();
                            window.location.href = url || '/';
                        };
                        osDelivered = true;
                    } catch (err2) {
                        console.warn('[Mostachar PWA] window.Notification failed:', err2);
                    }
                }
            }

            if (forceBanner || !osDelivered) {
                showInAppAlertBanner({ title, body, url });
            }
            try {
                window.dispatchEvent(new CustomEvent('bergag:pwa-alert'));
            } catch (e) {}
            return osDelivered;
        },

        async _fetchAlertsPayload(profile, { forceRefresh = false } = {}) {
            const headers = { 'Accept': 'application/json' };
            try {
                const token = localStorage.getItem('bergag_token');
                if (token) headers['Authorization'] = `Bearer ${token}`;
            } catch (e) {}
            const cleanProfile = (profile || '').trim();
            const isAll = !cleanProfile || ['all', 'tous', 'all_sectors', '*'].includes(cleanProfile.toLowerCase());
            const fetchOpts = forceRefresh ? { cache: 'no-store' } : {};

            // Primary: Server-persisted Notification Center (covers P0 outcomes, cancellations & user rules)
            try {
                const notifQs = new URLSearchParams({ tab: 'unread', limit: '15' });
                if (!isAll) notifQs.set('sector', cleanProfile);
                if (forceRefresh) notifQs.set('_ts', String(Date.now()));
                const notifRes = await fetch(`/api/notifications?${notifQs.toString()}`, {
                    method: 'GET',
                    credentials: 'same-origin',
                    headers,
                    ...fetchOpts,
                });
                if (notifRes.status === 401) {
                    return { status: 401, items: [] };
                }
                if (notifRes.ok) {
                    const nPayload = await notifRes.json();
                    const nItems = Array.isArray(nPayload.items) ? nPayload.items : [];
                    try {
                        const bellStore = window.Alpine && typeof window.Alpine.store === 'function'
                            ? window.Alpine.store('notifications')
                            : null;
                        if (bellStore && typeof bellStore.applyInboxPayload === 'function') {
                            bellStore.applyInboxPayload(nPayload, isAll ? 'all' : cleanProfile);
                        }
                    } catch (eSync) {}
                    if (nItems.length > 0) {
                        const mapped = nItems.map((n) => ({
                            portal_id: n.portal_id || n.id,
                            source_type: n.source_type || (n.priority === 'P0' ? 'P0' : 'bdc'),
                            reference: n.payload?.reference || '',
                            title: n.title,
                            buyer_name: n.payload?.buyer_name || n.body,
                            score: Number(n.payload?.score ?? (n.priority === 'P0' ? 100 : 75)),
                            url: n.action_url || '/notifications',
                            priority: n.priority,
                            notification_id: n.id,
                        }));
                        return { status: 200, items: mapped };
                    }
                }
            } catch (e) {}

            // Secondary: high-score feed check across user's active profile
            const qs = new URLSearchParams({
                profile_name: cleanProfile || 'all',
                min_score: String(MIN_SCORE_THRESHOLD),
                limit: '15',
            });
            if (forceRefresh) qs.set('_ts', String(Date.now()));
            const res = await fetch(`/api/feed/high-score-alerts?${qs.toString()}`, {
                method: 'GET',
                credentials: 'same-origin',
                headers,
                ...fetchOpts,
            });
            if (res.ok) {
                const payload = await res.json();
                const items = Array.isArray(payload.items) ? payload.items : [];
                const usedProf = payload.profile_used || cleanProfile;
                if (items.length > 0 && usedProf && !['all', 'tous', 'all_sectors', '*'].includes(String(usedProf).toLowerCase())) {
                    await this._bridgeToBellCenter(headers, usedProf, items);
                }
                return { status: 200, items };
            }
            if (res.status === 401) {
                return { status: 401, items: [] };
            }

            // Fallback to /api/feed without hard min_score filter so AI>=70% items are still caught
            const fallbackQs = new URLSearchParams({
                profile_name: cleanProfile || 'all',
                min_score: '0',
                source_type: 'all',
                status_filter: 'open',
                sort_by: 'score_desc',
                limit: '100',
            });
            if (forceRefresh) fallbackQs.set('_ts', String(Date.now()));
            const fb = await fetch(`/api/feed?${fallbackQs.toString()}`, {
                method: 'GET',
                credentials: 'same-origin',
                headers,
                ...fetchOpts,
            });
            if (!fb.ok) {
                return { status: fb.status, items: [] };
            }
            const raw = await fb.json();
            const parsed = (Array.isArray(raw) ? raw : [])
                .map((it) => {
                    const best = Math.max(
                        Number(it.match_score ?? 0),
                        Number(it.ai_matching?.matching_rate ?? 0),
                        Number(it.xyz_evaluation?.opportunity_score ?? 0)
                    );
                    const src = String(it.source_type || 'bdc').toLowerCase();
                    return {
                        portal_id: it.portal_id,
                        source_type: src,
                        reference: it.reference,
                        title: it.title,
                        buyer_name: it.buyer_name,
                        score: Math.round(best * 10) / 10,
                        match_score: Math.round(Number(it.match_score ?? 0) * 10) / 10,
                        url: src === 'ao' ? `/ao/${it.portal_id}` : `/avis/${it.portal_id}`,
                    };
                })
                .filter((x) => x.score >= MIN_SCORE_THRESHOLD);
            if (parsed.length > 0) {
                await this._bridgeToBellCenter(headers, profile, parsed.slice(0, 15));
            }
            return { status: 200, items: parsed };
        },

        async _bridgeToBellCenter(baseHeaders, profile, items) {
            try {
                const res = await fetch('/api/notifications/bridge-alerts', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { ...baseHeaders, 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        profile_name: profile,
                        items: items.slice(0, 15).map((it) => ({
                            portal_id: Number(it.portal_id),
                            score: Number(it.score || 70),
                            match_score: it.match_score !== undefined && it.match_score !== null ? Number(it.match_score) : null,
                            source_type: it.source_type || 'bdc',
                        })),
                    }),
                });
                if (res.ok) {
                    const data = await res.json();
                    if (window.Alpine && typeof window.Alpine.store === 'function') {
                        const bellStore = window.Alpine.store('notifications');
                        if (bellStore && typeof bellStore.silentRefresh === 'function') {
                            await bellStore.silentRefresh({ withItems: true });
                        } else if (bellStore && typeof bellStore.refreshUnreadCount === 'function') {
                            await bellStore.refreshUnreadCount();
                        }
                    }
                    if (Number(data.emitted || 0) > 0) {
                        try {
                            window.dispatchEvent(new CustomEvent('bergag:pwa-alert'));
                        } catch (eEvt) {}
                    }
                }
            } catch (e) {}
        },

        async checkHighScoreOffers({ forceTest = false, notifyOnEnable = false } = {}) {
            this.syncState();
            if (!this.notifEnabled && !forceTest) {
                return 0;
            }
            if (forceTest && !this.notifEnabled) {
                await this.toggleScoreAlerts();
                return this.lastMatchCount || 0;
            }
            if (checkInFlight) return 0;
            checkInFlight = true;
            this.checkingAlerts = true;

            try {
                const profile = resolveActiveProfile();
                const { status, items: matches } = await this._fetchAlertsPayload(profile);

                if (status === 401) {
                    if (forceTest || notifyOnEnable) {
                        showToastMessage('Connectez-vous pour recevoir les alertes ≥ 70%.', 'warning');
                    }
                    return 0;
                }
                if (status >= 400) {
                    if (forceTest || notifyOnEnable) {
                        showToastMessage(`Erreur lors du scan alertes (HTTP ${status}).`, 'warning');
                    }
                    return 0;
                }

                this.lastMatchCount = matches.length;
                this.recentAlerts = matches.slice(0, 5);
                lastCheckedTs = Date.now();
                this.lastCheckText = new Date().toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });

                const ledger = readNotifiedLedger();
                const unseen = matches.filter((item) => !ledger[`${item.source_type || 'bdc'}:${item.portal_id}`]);

                if (forceTest || notifyOnEnable) {
                    if (matches.length > 0) {
                        const top = matches[0];
                        const src = String(top.source_type || 'bdc').toUpperCase();
                        const score = Math.round(Number(top.score || 70));
                        const osSent = await this.deliverNotification({
                            title: `🎯 ${matches.length} offre(s) ≥ 70% • Top ${src} ${score}%`,
                            body: `${top.buyer_name || 'Acheteur public'} — ${(top.title || '').slice(0, 105)}`,
                            url: top.url,
                            tag: `bergag-top-${src}-${top.portal_id}`,
                            renotify: true,
                            forceBanner: true,
                        });
                        const now = Date.now();
                        matches.forEach((m) => {
                            ledger[`${m.source_type || 'bdc'}:${m.portal_id}`] = now;
                        });
                        writeNotifiedLedger(ledger);
                        const suffix = osSent ? 'Notification envoyée !' : 'Alerte affichée dans l’app (notifs OS bloquées/HTTP).';
                        showToastMessage(`${matches.length} offre(s) ≥ 70% sur "${profile}". ${suffix}`, 'success');
                    } else {
                        await this.deliverNotification({
                            title: '🔔 Alertes Mostachar ≥ 70% actives',
                            body: `Surveillance active sur "${profile}". Aucune offre ouverte ≥ 70% détectée à cet instant.`,
                            url: '/?min_score=70',
                            tag: 'bergag-alerts-enabled',
                            renotify: true,
                            forceBanner: true,
                        });
                        showToastMessage(`Alertes ≥ 70% actives (0 offre ouverte ≥ 70% sur "${profile}").`, 'info');
                    }
                    return matches.length;
                }

                if (unseen.length > 0) {
                    const now = Date.now();
                    const toSend = unseen.slice(0, 2);
                    for (const item of toSend) {
                        const src = String(item.source_type || 'bdc').toUpperCase();
                        const score = Math.round(Number(item.score || 70));
                        await this.deliverNotification({
                            title: `${src === 'AO' ? '🚀' : '🎯'} ${src} #${item.portal_id} • Score ${score}%`,
                            body: `${item.buyer_name || 'Acheteur public'} — ${(item.title || '').slice(0, 105)}`,
                            url: item.url,
                            tag: `bergag-${src}-${item.portal_id}`,
                            renotify: true,
                        });
                    }
                    if (unseen.length > 2) {
                        await this.deliverNotification({
                            title: `🔥 +${unseen.length - 2} autres offres ≥ 70% (BDC & AO)`,
                            body: 'Cliquez pour ouvrir les opportunités ≥ 70%.',
                            url: '/?min_score=70',
                            tag: 'bergag-batch-70',
                            renotify: true,
                        });
                    }
                    unseen.forEach((m) => {
                        ledger[`${m.source_type || 'bdc'}:${m.portal_id}`] = now;
                    });
                    writeNotifiedLedger(ledger);
                }

                return unseen.length;
            } catch (err) {
                console.warn('[Mostachar PWA] checkHighScoreOffers error:', err);
                if (forceTest) {
                    showToastMessage('Erreur réseau lors du test d’alertes.', 'warning');
                }
                return 0;
            } finally {
                checkInFlight = false;
                this.checkingAlerts = false;
            }
        },

        toggleBatchProgressAlerts() {
            this.batchProgressEnabled = !this.batchProgressEnabled;
            try {
                localStorage.setItem(_tenantStorageKey(BATCH_ALERTS_ENABLED_KEY), this.batchProgressEnabled ? '1' : '0');
            } catch (e) {}
            if (this.notifEnabled && this.batchProgressEnabled) {
                batchNotifForbidden = false;
                this.checkActiveBatchProgress({ forceNotify: true });
            } else {
                this.activeBatchSummary = null;
                lastBatchSnapshot = null;
            }
        },

        _buildProgressBar(pct) {
            const p = Math.max(0, Math.min(100, Math.round(Number(pct || 0))));
            const filled = Math.round(p / 10);
            return `[${'█'.repeat(filled)}${'░'.repeat(10 - filled)}] ${p}%`;
        },

        async updateBatchProgressNotification(batch, { forceNotify = false, allowFinalize = true, resolution = null } = {}) {
            if (!_isPlatformAdmin()) {
                this.activeBatchSummary = null;
                lastBatchSnapshot = null;
                lastNotifiedBatchSig = '';
                return false;
            }
            const incomingBatchId = String(batch?.batch_id || '').trim();
            if (!batch || typeof batch !== 'object' || !incomingBatchId || !['in_progress', 'resuming', 'running'].includes(batch.status)) {
                if (!allowFinalize) {
                    // Caller (e.g., cached /dashboard) must never falsely mark a live batch complete
                    return false;
                }
                if (lastBatchSnapshot) {
                    const prev = lastBatchSnapshot;
                    const prevId = String(prev.batch_id || '').trim();
                    const resStatus = String(resolution?.status || '').toLowerCase();
                    // If server confirms the batch is still running (transient Redis/network gap), keep snapshot alive
                    if (resolution && ['in_progress', 'resuming', 'running'].includes(resStatus)) {
                        return false;
                    }
                    // Never fire a fake completion notification without authoritative DB confirmation
                    if (!resolution || !['completed', 'completed_with_retries'].includes(resStatus)) {
                        if (resolution && ['paused', 'aborted', 'failed', 'interrupted', 'incomplete'].includes(resStatus)) {
                            lastBatchSnapshot = null;
                            lastNotifiedBatchSig = '';
                            this.activeBatchSummary = null;
                        }
                        return false;
                    }
                    lastBatchSnapshot = null;
                    lastNotifiedBatchSig = '';
                    this.activeBatchSummary = null;
                    const curPathDone = typeof window !== 'undefined' ? String(window.location?.pathname || '') : '';
                    const allowPopupDone = curPathDone.startsWith('/admin') && !curPathDone.startsWith('/admin/ingestion');
                    if (allowPopupDone && this.notifEnabled && this.batchProgressEnabled && prevId && this._lastCompletedBatchId !== prevId) {
                        this._lastCompletedBatchId = prevId;
                        const domLabel = String(prev.domain || resolution.domain || 'bdc').toUpperCase();
                        const finalCount = Number(
                            resolution.tenders_ingested
                            ?? prev.tenders_ingested
                            ?? 0
                        );
                        const updNote = Number(resolution.updated_count || 0) > 0
                            ? ` (+${resolution.updated_count} MàJ)`
                            : '';
                        await this.deliverNotification({
                            title: `✅ Lot ${domLabel} terminé (${prevId})`,
                            body: `${finalCount} avis traités${updNote} · Cliquez pour voir le bilan.`,
                            url: '/admin/ingestion',
                            tag: 'bergag-active-batch-progress',
                            renotify: true,
                            silent: false,
                            forceBanner: false,
                        });
                    }
                } else {
                    this.activeBatchSummary = null;
                }
                return false;
            }

            const domain = String(batch.domain || (incomingBatchId.includes('-AO-') ? 'ao' : 'bdc')).toLowerCase();
            const domLabel = domain === 'ao' ? 'AO' : (domain === 'awards' ? 'Attributions' : 'BDC');
            const pct = Math.max(0, Math.min(100, Math.round(Number(batch.progress_pct || 0))));
            const step = String(batch.current_step || batch.phase_label || batch.current_phase || 'En cours...').trim();
            const ingested = Number(batch.tenders_ingested ?? batch.ingested ?? 0);
            const rate = Number(batch.items_per_min || 0);
            const isMissingMode = Boolean(batch.missing_only);
            const missingTarget = Number(batch.missing_target || 0);
            const missingReached = Number(batch.missing_reached || 0);

            this.activeBatchSummary = {
                batch_id: incomingBatchId,
                domain,
                domLabel,
                missing_only: isMissingMode,
                missing_target: missingTarget,
                missing_reached: missingReached,
                progress_pct: pct,
                current_step: step,
                tenders_ingested: ingested,
                items_per_min: rate,
            };
            lastBatchSnapshot = this.activeBatchSummary;

            const curPathNow = typeof window !== 'undefined' ? String(window.location?.pathname || '') : '';
            // Never show batch progress popups on the offers home page (/) or inside /admin/ingestion (dedicated per-tab bars handle progress)
            if (!forceNotify || !curPathNow.startsWith('/admin') || curPathNow.startsWith('/admin/ingestion')) return false;
            if (!this.notifEnabled || !this.batchProgressEnabled) return false;

            const sig = `${batch.batch_id}:${pct}:${missingReached}:${step.slice(0, 48)}`;
            if (!forceNotify && sig === lastNotifiedBatchSig) {
                return false;
            }
            lastNotifiedBatchSig = sig;

            const metrics = [];
            if (isMissingMode && missingTarget > 0) {
                metrics.push(`${missingReached}/${missingTarget} manquants`);
            } else if (ingested > 0) {
                metrics.push(`${ingested} traités`);
            }
            if (rate > 0) metrics.push(`${rate}/min`);
            const bar = this._buildProgressBar(pct);
            const title = (isMissingMode && missingTarget > 0)
                ? `🎯 Rattrapage AO • ${pct}% (${missingReached}/${missingTarget})`
                : `⏳ Ingestion ${domLabel} • ${pct}% (${batch.batch_id})`;
            const body = `${bar} · ${step.slice(0, 95)}${metrics.length ? ' · ' + metrics.join(' · ') : ''}`;

            await this.deliverNotification({
                title,
                body,
                url: '/admin/ingestion',
                tag: 'bergag-active-batch-progress',
                renotify: false,
                silent: !forceNotify,
                forceBanner: false,
            });
            return true;
        },

        async checkActiveBatchProgress({ forceNotify = false } = {}) {
            if (batchCheckInFlight || batchNotifForbidden) return false;
            if (!this.batchProgressEnabled) return false;
            if (!_isPlatformAdmin()) {
                this.activeBatchSummary = null;
                lastBatchSnapshot = null;
                return false;
            }

            const headers = { 'Accept': 'application/json' };
            let hasToken = false;
            try {
                const token = localStorage.getItem('bergag_token');
                if (token) {
                    headers['Authorization'] = `Bearer ${token}`;
                    hasToken = true;
                }
            } catch (e) {}
            if (!hasToken) return false;

            batchCheckInFlight = true;
            try {
                const trackedId = lastBatchSnapshot?.batch_id ? String(lastBatchSnapshot.batch_id) : '';
                const url = trackedId
                    ? `/api/admin/ingestion/live-progress?last_batch_id=${encodeURIComponent(trackedId)}`
                    : '/api/admin/ingestion/live-progress';
                const res = await fetch(url, {
                    method: 'GET',
                    credentials: 'same-origin',
                    cache: 'no-store',
                    headers,
                });
                if (res.status === 401 || res.status === 403) {
                    batchNotifForbidden = true;
                    this.activeBatchSummary = null;
                    return false;
                }
                if (!res.ok) return false;
                const data = await res.json();
                await this.updateBatchProgressNotification(data?.primary || null, {
                    forceNotify,
                    allowFinalize: true,
                    resolution: data?.last_batch_resolution || null,
                });
                return Boolean(data?.has_active);
            } catch (e) {
                return false;
            } finally {
                batchCheckInFlight = false;
                scheduleBatchProgressPoll();
            }
        },
    };

    function scheduleBatchProgressPoll() {
        if (batchPollTimer) clearTimeout(batchPollTimer);
        if (!pwaState.batchProgressEnabled || batchNotifForbidden || !_isPlatformAdmin()) return;
        const delay = lastBatchSnapshot ? BATCH_POLL_ACTIVE_MS : BATCH_POLL_IDLE_MS;
        batchPollTimer = setTimeout(() => {
            pwaState.checkActiveBatchProgress();
        }, delay);
    }

    function startPollingLoop() {
        if (pollTimer) clearInterval(pollTimer);
        pollTimer = setInterval(() => {
            if (pwaState.notifEnabled) {
                pwaState.checkHighScoreOffers();
            }
        }, POLL_INTERVAL_MS);
        if (_isPlatformAdmin()) {
            scheduleBatchProgressPoll();
        }
    }

    function renderInstallGuideModal() {
        const existing = document.getElementById('bergag-pwa-guide-modal');
        if (existing) existing.remove();

        const isIos = pwaState.isIos;
        const ua = navigator.userAgent || '';
        const isSamsung = /SamsungBrowser/i.test(ua);
        const isFirefox = /Firefox|FxiOS/i.test(ua);
        const isOpera = /OPR|Opera/i.test(ua);
        const isEdge = /EdgA|Edg\//i.test(ua);
        const browserLabel = isSamsung
            ? 'Samsung Internet'
            : isFirefox
            ? 'Firefox'
            : isOpera
            ? 'Opera'
            : isEdge
            ? 'Edge'
            : 'votre navigateur';

        const stepsHtml = isIos
            ? `
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">1</span><span>Ouvrez cette page dans <strong>Safari</strong> (iPhone / iPad).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">2</span><span>Appuyez sur le bouton <strong>Partager</strong> (carré avec flèche vers le haut).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">3</span><span>Choisissez <strong>« Sur l'écran d'accueil »</strong> puis validez <strong>Ajouter</strong>.</span></li>
            `
            : isSamsung
            ? `
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">1</span><span>Dans <strong>Samsung Internet</strong>, appuyez sur le menu <strong>≡</strong> (en bas à droite) ou sur l'icône <strong>↓ / +</strong> dans la barre d'adresse.</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">2</span><span>Choisissez <strong>« Ajouter la page à »</strong> puis <strong>« Écran d'accueil »</strong> (ou <strong>« Installer »</strong> si proposé).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">3</span><span>Lancez ensuite <strong>Mostachar</strong> depuis votre écran d'accueil comme une application native.</span></li>
            `
            : isFirefox
            ? `
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">1</span><span>Dans <strong>Firefox</strong>, ouvrez le menu (<strong>⋮</strong>).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">2</span><span>Appuyez sur <strong>« Installer »</strong> ou <strong>« Ajouter à l'écran d'accueil »</strong>.</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">3</span><span>Lancez ensuite <strong>Mostachar</strong> depuis votre écran d'accueil comme une application native.</span></li>
            `
            : `
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">1</span><span>Dans <strong>${browserLabel}</strong> (mobile ou PC), ouvrez le menu du navigateur (<strong>⋮</strong> ou <strong>≡</strong>, ou l'icône d'installation dans la barre d'adresse).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">2</span><span>Sélectionnez <strong>« Installer l'application Mostachar »</strong> ou <strong>« Ajouter à l'écran d'accueil »</strong>.</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">3</span><span>Lancez ensuite Mostachar comme une application native, avec alertes BDC &amp; AO ≥ 70%.</span></li>
            `;

        const wrapper = document.createElement('div');
        wrapper.id = 'bergag-pwa-guide-modal';
        wrapper.className = 'fixed inset-0 z-[90] bg-black/75 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4';
        wrapper.innerHTML = `
            <div class="w-full sm:max-w-md bg-[#11141b] border border-white/10 rounded-t-3xl sm:rounded-3xl p-5 shadow-2xl space-y-4 text-slate-200">
                <div class="flex items-start justify-between gap-3">
                    <div class="flex items-center gap-3">
                        <img src="/static/icons/icon-192.png" alt="Mostachar" class="w-11 h-11 rounded-full shadow-md ring-1 ring-emerald-500/40">
                        <div>
                            <h3 class="text-base font-bold text-white leading-tight">Installer Mostachar localement</h3>
                            <p class="text-[11px] text-slate-400">Application Web Progressive (PWA) &bull; Accès direct</p>
                        </div>
                    </div>
                    <button type="button" data-close-pwa-guide class="w-8 h-8 rounded-full bg-white/[0.06] hover:bg-white/[0.12] text-slate-400 hover:text-white flex items-center justify-center text-lg leading-none">&times;</button>
                </div>
                <ol class="space-y-2.5 text-xs text-slate-300 bg-[#0a0c10] border border-white/[0.07] rounded-2xl p-3.5">
                    ${stepsHtml}
                </ol>
                <div class="flex items-center justify-end gap-2 pt-1">
                    <button type="button" data-close-pwa-guide class="px-4 py-2 rounded-xl bg-emerald-500 hover:bg-emerald-400 text-slate-950 text-xs font-bold transition-colors">Compris</button>
                </div>
            </div>
        `;
        wrapper.addEventListener('click', (e) => {
            if (e.target === wrapper || e.target.closest('[data-close-pwa-guide]')) {
                pwaState.closeInstallGuide();
            }
        });
        document.body.appendChild(wrapper);
    }

    window.addEventListener('beforeinstallprompt', (e) => {
        e.preventDefault();
        deferredInstallPrompt = e;
        window.__BERGAG_PWA_PROMPT__ = e;
        if (window.BergagPWA) {
            window.BergagPWA.syncState();
        }
    });

    window.addEventListener('appinstalled', () => {
        deferredInstallPrompt = null;
        window.__BERGAG_PWA_PROMPT__ = null;
        if (window.BergagPWA) {
            window.BergagPWA.isInstalled = true;
            window.BergagPWA.canNativeInstall = false;
            window.BergagPWA.syncState();
        }
        showToastMessage('Mostachar installée sur votre appareil !', 'success');
    });

    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && window.BergagPWA && window.BergagPWA.notifEnabled) {
            if (Date.now() - lastCheckedTs > 3 * 60 * 1000) {
                window.BergagPWA.checkHighScoreOffers();
            }
        }
    });

    function initMobilePullToRefresh() {
        const isTouch = 'ontouchstart' in window || (navigator.maxTouchPoints || 0) > 0;
        if (!isTouch || window.__bergagPtrInitialized) return;
        window.__bergagPtrInitialized = true;

        const THRESHOLD = 68;
        let tracking = false;
        let refreshing = false;
        let startY = 0;
        let startX = 0;
        let currentPull = 0;
        let pill = null;

        function ensurePill() {
            if (pill && document.body.contains(pill)) return pill;
            pill = document.createElement('div');
            pill.id = 'bergag-ptr-pill';
            pill.className = 'fixed top-3 left-1/2 -translate-x-1/2 z-[95] pointer-events-none px-3.5 py-1.5 rounded-full bg-[#11141b]/95 border border-white/15 shadow-2xl text-xs font-semibold text-slate-200 flex items-center gap-2 transition-all duration-150 opacity-0';
            pill.style.transform = 'translate(-50%, -48px)';
            document.body.appendChild(pill);
            return pill;
        }

        function setPill(visible, label, ready = false, spinning = false) {
            const el = ensurePill();
            if (!visible) {
                el.style.opacity = '0';
                el.style.transform = 'translate(-50%, -48px)';
                return;
            }
            el.style.opacity = '1';
            const offset = spinning ? 10 : Math.min(28, Math.max(4, Math.round(currentPull * 0.35)));
            el.style.transform = `translate(-50%, ${offset}px)`;
            el.className = `fixed top-3 left-1/2 z-[95] pointer-events-none px-3.5 py-1.5 rounded-full border shadow-2xl text-xs font-semibold flex items-center gap-2 transition-opacity duration-150 ${
                ready || spinning
                    ? 'bg-emerald-950/95 border-emerald-500/40 text-emerald-300'
                    : 'bg-[#11141b]/95 border-white/15 text-slate-200'
            }`;
            const icon = spinning
                ? '<span class="inline-block animate-spin">&#8635;</span>'
                : (ready ? '<span>&#8635;</span>' : '<span>&#8595;</span>');
            el.innerHTML = `${icon}<span>${label}</span>`;
        }

        function hasOpenBlockingOverlay(target) {
            if (!target || !target.closest) return false;
            if (target.closest('input, textarea, select, [contenteditable="true"]')) return true;
            if (target.closest('[role="dialog"], .fixed.inset-0')) return true;
            let el = target;
            while (el && el !== document.body && el !== document.documentElement) {
                if (el.scrollTop > 2) return true;
                el = el.parentElement;
            }
            return false;
        }

        document.addEventListener('touchstart', (e) => {
            if (refreshing || e.touches.length !== 1) return;
            if ((window.scrollY || document.documentElement.scrollTop || 0) > 2) return;
            if (hasOpenBlockingOverlay(e.target)) return;
            tracking = true;
            startY = e.touches[0].clientY;
            startX = e.touches[0].clientX;
            currentPull = 0;
        }, { passive: true });

        document.addEventListener('touchmove', (e) => {
            if (!tracking || refreshing || e.touches.length !== 1) return;
            if ((window.scrollY || document.documentElement.scrollTop || 0) > 2) {
                tracking = false;
                setPill(false, '');
                return;
            }
            const dy = e.touches[0].clientY - startY;
            const dx = Math.abs(e.touches[0].clientX - startX);
            if (dy <= 8) {
                if (dy < -6) {
                    tracking = false;
                    setPill(false, '');
                }
                return;
            }
            if (dx > dy * 1.1) {
                tracking = false;
                setPill(false, '');
                return;
            }
            currentPull = dy;
            if (dy >= THRESHOLD) {
                setPill(true, 'Relâcher pour actualiser', true, false);
            } else if (dy >= 20) {
                setPill(true, 'Tirer pour actualiser', false, false);
            }
        }, { passive: true });

        async function runRefresh() {
            refreshing = true;
            setPill(true, 'Actualisation...', true, true);
            try {
                const handler = window.__bergagPullRefreshHandler;
                if (typeof handler === 'function') {
                    const tasks = [Promise.resolve(handler())];
                    const jobsStore = window.Alpine && typeof window.Alpine.store === 'function'
                        ? window.Alpine.store('jobs')
                        : null;
                    if (jobsStore && typeof jobsStore.syncActiveFromServer === 'function') {
                        tasks.push(Promise.resolve(jobsStore.syncActiveFromServer()));
                    }
                    if (typeof pwaState?.checkActiveBatchProgress === 'function') {
                        tasks.push(Promise.resolve(pwaState.checkActiveBatchProgress({ forceNotify: false })));
                    }
                    await Promise.race([
                        Promise.allSettled(tasks),
                        new Promise((resolve) => setTimeout(resolve, 6500)),
                    ]);
                    showToastMessage('Données & suivi actualisés.', 'success', 2000);
                } else {
                    window.location.reload();
                    return;
                }
            } catch (err) {
                console.warn('[Mostachar PTR] Refresh error:', err);
                showToastMessage('Erreur lors de l’actualisation.', 'warning');
            } finally {
                refreshing = false;
                currentPull = 0;
                setPill(false, '');
            }
        }

        document.addEventListener('touchend', () => {
            if (!tracking) return;
            tracking = false;
            if (currentPull >= THRESHOLD && !refreshing) {
                runRefresh();
            } else {
                currentPull = 0;
                setPill(false, '');
            }
        }, { passive: true });

        document.addEventListener('touchcancel', () => {
            tracking = false;
            currentPull = 0;
            if (!refreshing) setPill(false, '');
        }, { passive: true });
    }

    function initPwa() {
        const store = window.BergagPWA || pwaState;
        store.syncState();
        store.registerServiceWorker();
        initMobilePullToRefresh();
        if (store.notifEnabled) {
            startPollingLoop();
            setTimeout(() => {
                if (store.notifEnabled) {
                    store.checkHighScoreOffers();
                }
            }, 3500);
        }
        if (store.batchProgressEnabled && _isPlatformAdmin()) {
            scheduleBatchProgressPoll();
            setTimeout(() => {
                store.checkActiveBatchProgress();
            }, 1500);
        }
        store.scheduleRadarPrewarm({ delayMs: 1200 });
    }

    document.addEventListener('alpine:init', () => {
        if (window.Alpine) {
            window.Alpine.store('pwa', pwaState);
            window.BergagPWA = window.Alpine.store('pwa');
            initPwa();
        }
    });

    window.BergagPWA = pwaState;
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => {
            if (!window.Alpine) initPwa();
        });
    } else if (!window.Alpine) {
        initPwa();
    }
})();
