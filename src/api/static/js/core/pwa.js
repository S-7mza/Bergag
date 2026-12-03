/**
 * Bergag Progressive Web App (PWA) & >=70% High-Score Notification Controller
 * Shared across index.html SPA and all multi-page views (via layouts/base.html).
 */
(function () {
    if (typeof window === 'undefined') return;

    const ALERTS_ENABLED_KEY = 'bergag_pwa_alerts_70_v1';
    const NOTIFIED_LEDGER_KEY = 'bergag_pwa_notified_70_v1';
    const PROFILE_STORAGE_KEY = 'bergag_active_profile';
    const POLL_INTERVAL_MS = 10 * 60 * 1000; // 10 minutes while open/backgrounded
    const MIN_SCORE_THRESHOLD = 70;

    let deferredInstallPrompt = window.__BERGAG_PWA_PROMPT__ || null;
    let swRegistration = null;
    let pollTimer = null;
    let checkInFlight = false;
    let lastCheckedTs = 0;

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

    function readNotifiedLedger() {
        try {
            const raw = localStorage.getItem(NOTIFIED_LEDGER_KEY);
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
            localStorage.setItem(NOTIFIED_LEDGER_KEY, JSON.stringify(Object.fromEntries(entries)));
        } catch (e) {}
    }

    function resolveActiveProfile() {
        try {
            const urlProf = new URLSearchParams(window.location.search).get('profile');
            if (urlProf) return urlProf;
            const saved = localStorage.getItem(PROFILE_STORAGE_KEY);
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
        return 'it_hardware';
    }

    function showToastMessage(msg, type) {
        try {
            if (typeof window.__BERGAG_SHOW_TOAST__ === 'function') {
                window.__BERGAG_SHOW_TOAST__(msg, type || 'info');
                return;
            }
            if (window.Alpine && window.Alpine.store('app') && typeof window.Alpine.store('app').showToast === 'function') {
                window.Alpine.store('app').showToast(msg, type || 'info');
                return;
            }
        } catch (e) {}
        // Standalone DOM fallback toast so feedback is never silent
        try {
            const existing = document.getElementById('bergag-pwa-fallback-toast');
            if (existing) existing.remove();
            const el = document.createElement('div');
            el.id = 'bergag-pwa-fallback-toast';
            const bg = type === 'warning' ? '#b45309' : (type === 'success' ? '#047857' : '#1e293b');
            el.style.cssText = `position:fixed;top:20px;right:20px;z-index:99999;background:${bg};color:#fff;padding:12px 16px;border-radius:12px;font:600 12px/1.4 Inter,sans-serif;box-shadow:0 10px 25px rgba(0,0,0,0.35);max-width:360px;`;
            el.textContent = msg;
            document.body.appendChild(el);
            setTimeout(() => { if (el.parentNode) el.remove(); }, 4500);
        } catch (e2) {}
        console.info('[Bergag PWA]', msg);
    }

    const pwaState = {
        swReady: false,
        canNativeInstall: Boolean(deferredInstallPrompt),
        isInstalled: detectStandalone(),
        isIos: detectIos(),
        installGuideOpen: false,
        notifSupported: typeof window !== 'undefined' && 'Notification' in window,
        notifPermission: (typeof Notification !== 'undefined' && Notification.permission) ? Notification.permission : 'default',
        notifEnabled: false,
        checkingAlerts: false,
        lastCheckText: '',
        lastMatchCount: null,
        minScore: MIN_SCORE_THRESHOLD,

        syncState() {
            this.isInstalled = detectStandalone();
            this.canNativeInstall = Boolean(deferredInstallPrompt) && !this.isInstalled;
            this.notifPermission = (typeof Notification !== 'undefined' && Notification.permission) ? Notification.permission : 'default';
            let storedEnabled = false;
            try {
                storedEnabled = localStorage.getItem(ALERTS_ENABLED_KEY) === '1';
            } catch (e) {}
            this.notifEnabled = this.notifSupported && this.notifPermission === 'granted' && storedEnabled;
        },

        setActiveProfile(profileId) {
            if (!profileId) return;
            try {
                localStorage.setItem(PROFILE_STORAGE_KEY, String(profileId));
            } catch (e) {}
        },

        installStatusLabel() {
            if (this.isInstalled) return 'Installée ✓';
            if (this.canNativeInstall) return 'Prête à installer';
            return this.isIos ? 'iPhone / iPad' : 'Guide local';
        },

        async registerServiceWorker() {
            if (!('serviceWorker' in navigator)) return null;
            if (swRegistration) return swRegistration;
            try {
                swRegistration = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
                this.swReady = true;
                return swRegistration;
            } catch (err) {
                console.warn('[Bergag PWA] ServiceWorker registration failed:', err);
                return null;
            }
        },

        async promptInstall() {
            this.syncState();
            if (this.isInstalled) {
                showToastMessage('Bergag est déjà installée sur cet appareil.', 'info');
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
                        showToastMessage("Application Bergag installée localement !", 'success');
                        return true;
                    }
                    deferredInstallPrompt = null;
                    window.__BERGAG_PWA_PROMPT__ = null;
                    this.syncState();
                    return false;
                } catch (err) {
                    console.warn('[Bergag PWA] Native prompt error:', err);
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
            if (!this.notifSupported) {
                showToastMessage('Les notifications navigateur ne sont pas supportées sur cet appareil.', 'warning');
                return false;
            }
            this.syncState();
            if (this.notifEnabled) {
                try { localStorage.setItem(ALERTS_ENABLED_KEY, '0'); } catch (e) {}
                this.notifEnabled = false;
                if (pollTimer) {
                    clearInterval(pollTimer);
                    pollTimer = null;
                }
                showToastMessage('Notifications offres ≥ 70% désactivées.', 'info');
                return false;
            }

            let perm = Notification.permission;
            if (perm !== 'granted') {
                try {
                    perm = await Notification.requestPermission();
                } catch (e) {
                    perm = Notification.permission || 'denied';
                }
            }
            this.notifPermission = perm;
            if (perm !== 'granted') {
                showToastMessage(
                    perm === 'denied'
                        ? 'Notifications bloquées par le navigateur : autorisez-les dans les paramètres du site.'
                        : 'Autorisation requise pour recevoir les alertes ≥ 70%.',
                    'warning'
                );
                return false;
            }

            try { localStorage.setItem(ALERTS_ENABLED_KEY, '1'); } catch (e) {}
            await this.registerServiceWorker();
            this.notifEnabled = true;
            startPollingLoop();
            await this.checkHighScoreOffers({ notifyOnEnable: true });
            return true;
        },

        async deliverNotification({ title, body, url, tag, renotify = false }) {
            if (!this.notifSupported || Notification.permission !== 'granted') return false;
            const reg = await this.registerServiceWorker();
            const opts = {
                body: body || '',
                icon: '/static/icons/icon-192.png',
                badge: '/static/icons/icon-192.png',
                tag: tag || 'bergag-offer-alert',
                renotify: Boolean(renotify),
                data: { url: url || '/' },
            };
            try {
                if (reg && typeof reg.showNotification === 'function') {
                    await reg.showNotification(title, opts);
                    return true;
                }
                if (reg && reg.active) {
                    reg.active.postMessage({ type: 'BERGAG_SHOW_NOTIFICATION', title, ...opts, url });
                    return true;
                }
                const notif = new Notification(title, opts);
                notif.onclick = () => {
                    window.focus();
                    window.location.href = url || '/';
                };
                return true;
            } catch (err) {
                console.warn('[Bergag PWA] showNotification failed:', err);
                return false;
            }
        },

        async checkHighScoreOffers({ forceTest = false, notifyOnEnable = false } = {}) {
            if (!this.notifSupported || Notification.permission !== 'granted') {
                if (forceTest) {
                    return await this.toggleScoreAlerts();
                }
                return 0;
            }
            if (checkInFlight) return 0;
            checkInFlight = true;
            this.checkingAlerts = true;

            try {
                const profile = resolveActiveProfile();
                const params = new URLSearchParams({
                    profile_name: profile,
                    min_score: String(MIN_SCORE_THRESHOLD),
                    source_type: 'all',
                    status_filter: 'open',
                    sort_by: 'id_desc',
                    limit: '25',
                });
                const headers = { 'Accept': 'application/json' };
                try {
                    const token = localStorage.getItem('bergag_token');
                    if (token) headers['Authorization'] = `Bearer ${token}`;
                } catch (e) {}

                const res = await fetch(`/api/feed?${params.toString()}`, {
                    method: 'GET',
                    credentials: 'same-origin',
                    headers,
                });

                if (!res.ok) {
                    if (forceTest) {
                        showToastMessage(
                            res.status === 401
                                ? 'Connectez-vous pour scanner vos opportunités ≥ 70%.'
                                : `Vérification indisponible (${res.status}).`,
                            'warning'
                        );
                    }
                    return 0;
                }

                const items = await res.json();
                const getBestScore = (item) => Math.max(
                    Number(item.match_score ?? 0),
                    Number(item.ai_matching?.matching_rate ?? 0),
                    Number(item.score ?? item.matching_rate ?? 0)
                );
                const matches = Array.isArray(items)
                    ? items.filter((item) => getBestScore(item) >= MIN_SCORE_THRESHOLD)
                    : [];

                this.lastMatchCount = matches.length;
                lastCheckedTs = Date.now();
                this.lastCheckText = new Date().toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });

                const ledger = readNotifiedLedger();
                const unseen = matches.filter((item) => {
                    const key = `${item.source_type || 'bdc'}:${item.portal_id}`;
                    return !ledger[key];
                });

                if (forceTest || notifyOnEnable) {
                    if (matches.length > 0) {
                        const top = matches[0];
                        const src = String(top.source_type || 'bdc').toUpperCase();
                        const score = Math.round(getBestScore(top));
                        const url = src === 'AO' ? `/ao/${top.portal_id}` : `/avis/${top.portal_id}`;
                        await this.deliverNotification({
                            title: `🎯 ${matches.length} offre(s) ≥ 70% • Top ${src} ${score}%`,
                            body: `${top.buyer_name || 'Acheteur public'} — ${(top.title || '').slice(0, 105)}`,
                            url,
                            tag: `bergag-top-${src}-${top.portal_id}`,
                            renotify: true,
                        });
                        // Mark current matches as seen so periodic polling doesn't re-spam them immediately
                        const now = Date.now();
                        matches.forEach((m) => {
                            ledger[`${m.source_type || 'bdc'}:${m.portal_id}`] = now;
                        });
                        writeNotifiedLedger(ledger);
                        showToastMessage(`Alertes ≥ 70% actives : ${matches.length} BDC/AO trouvés.`, 'success');
                    } else {
                        await this.deliverNotification({
                            title: '🔔 Alertes Bergag ≥ 70% activées (BDC & AO)',
                            body: `Surveillance active sur le profil "${profile}". Aucune nouvelle offre ouverte ≥ 70% pour l'instant.`,
                            url: '/?min_score=70',
                            tag: 'bergag-alerts-enabled',
                            renotify: true,
                        });
                        showToastMessage('Alertes ≥ 70% activées (aucune nouvelle offre ouverte ≥ 70% pour le moment).', 'success');
                    }
                    return matches.length;
                }

                if (unseen.length > 0) {
                    const now = Date.now();
                    const toSend = unseen.slice(0, 2);
                    for (const item of toSend) {
                        const src = String(item.source_type || 'bdc').toUpperCase();
                        const score = Math.round(getBestScore(item));
                        const url = src === 'AO' ? `/ao/${item.portal_id}` : `/avis/${item.portal_id}`;
                        await this.deliverNotification({
                            title: `${src === 'AO' ? '🚀' : '🎯'} ${src} #${item.portal_id} • Score ${score}%`,
                            body: `${item.buyer_name || 'Acheteur public'} — ${(item.title || '').slice(0, 105)}`,
                            url,
                            tag: `bergag-${src}-${item.portal_id}`,
                            renotify: true,
                        });
                    }
                    if (unseen.length > 2) {
                        await this.deliverNotification({
                            title: `🔥 +${unseen.length - 2} autres offres ≥ 70% (BDC & AO)`,
                            body: 'Cliquez pour ouvrir le flux filtré sur les scores ≥ 70%.',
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
                console.warn('[Bergag PWA] checkHighScoreOffers error:', err);
                return 0;
            } finally {
                checkInFlight = false;
                this.checkingAlerts = false;
            }
        },
    };

    function startPollingLoop() {
        if (pollTimer) clearInterval(pollTimer);
        pollTimer = setInterval(() => {
            if (pwaState.notifEnabled) {
                pwaState.checkHighScoreOffers();
            }
        }, POLL_INTERVAL_MS);
    }

    function renderInstallGuideModal() {
        const existing = document.getElementById('bergag-pwa-guide-modal');
        if (existing) existing.remove();

        const isIos = pwaState.isIos;
        const stepsHtml = isIos
            ? `
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">1</span><span>Ouvrez cette page dans <strong>Safari</strong> (iPhone / iPad).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">2</span><span>Appuyez sur le bouton <strong>Partager</strong> (carré avec flèche vers le haut).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">3</span><span>Choisissez <strong>« Sur l'écran d'accueil »</strong> puis validez <strong>Ajouter</strong>.</span></li>
            `
            : `
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">1</span><span>Dans <strong>Chrome / Edge</strong> (mobile ou PC), ouvrez le menu du navigateur (<strong>⋮</strong> ou icône d'installation dans la barre d'adresse).</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">2</span><span>Sélectionnez <strong>« Installer l'application Bergag »</strong> ou <strong>« Ajouter à l'écran d'accueil »</strong>.</span></li>
                <li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-300 font-bold text-xs flex items-center justify-center shrink-0">3</span><span>Lancez ensuite Bergag comme une application native, avec alertes BDC &amp; AO ≥ 70%.</span></li>
            `;

        const wrapper = document.createElement('div');
        wrapper.id = 'bergag-pwa-guide-modal';
        wrapper.className = 'fixed inset-0 z-[90] bg-black/75 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4';
        wrapper.innerHTML = `
            <div class="w-full sm:max-w-md bg-[#11141b] border border-white/10 rounded-t-3xl sm:rounded-3xl p-5 shadow-2xl space-y-4 text-slate-200">
                <div class="flex items-start justify-between gap-3">
                    <div class="flex items-center gap-3">
                        <img src="/static/icons/icon-192.png" alt="Bergag" class="w-11 h-11 rounded-2xl shadow-md">
                        <div>
                            <h3 class="text-base font-bold text-white leading-tight">Installer Bergag localement</h3>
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

    // Capture browser install prompt as early as possible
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
        showToastMessage('Bergag installée sur votre appareil !', 'success');
    });

    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && window.BergagPWA && window.BergagPWA.notifEnabled) {
            if (Date.now() - lastCheckedTs > 5 * 60 * 1000) {
                window.BergagPWA.checkHighScoreOffers();
            }
        }
    });

    function initPwa() {
        const store = window.BergagPWA || pwaState;
        store.syncState();
        store.registerServiceWorker();
        if (store.notifEnabled) {
            startPollingLoop();
            setTimeout(() => {
                if (store.notifEnabled) store.checkHighScoreOffers();
            }, 3500);
        }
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
