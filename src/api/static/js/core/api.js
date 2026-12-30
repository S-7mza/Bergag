/**
 * Core HTTP client for Mostachar MPA pages.
 * Uses HttpOnly SameSite=Lax cookies automatically (credentials: 'same-origin')
 * with defensive localStorage Bearer fallback (safe under Tracking Prevention).
 */
window.BergagAPI = {
    getToken() {
        try {
            return localStorage.getItem('bergag_token') || '';
        } catch (e) {
            return '';
        }
    },

    setToken(token) {
        try {
            if (token) {
                localStorage.setItem('bergag_token', token);
            } else {
                localStorage.removeItem('bergag_token');
            }
        } catch (e) {}
    },

    _tenantSafeId(raw) {
        return String(raw || 'default').replace(/[^a-zA-Z0-9_-]/g, '_');
    },

    getCurrentUser() {
        try {
            if (window.__BERGAG_SSR_USER__ && window.__BERGAG_SSR_USER__.email) {
                return window.__BERGAG_SSR_USER__;
            }
            if (window.Alpine && typeof Alpine.store === 'function') {
                const appUser = Alpine.store('app')?.currentUser;
                if (appUser && appUser.email) return appUser;
            }
            const raw = localStorage.getItem('bergag_user');
            if (raw) return JSON.parse(raw);
        } catch (e) {}
        return null;
    },

    getTenantId() {
        const u = this.getCurrentUser();
        return (u && u.tenant_id) ? String(u.tenant_id) : 'default';
    },

    isPlatformAdmin() {
        return Boolean(this.getCurrentUser()?.is_platform_admin);
    },

    tenantKey(baseKey, tenantId = null) {
        const tid = this._tenantSafeId(tenantId || this.getTenantId());
        return `${baseKey}__t_${tid}`;
    },

    getTenantItem(baseKey, storageType = 'local', tenantId = null) {
        try {
            const store = storageType === 'session' ? sessionStorage : localStorage;
            const tid = tenantId || this.getTenantId();
            const val = store.getItem(this.tenantKey(baseKey, tid));
            if (val !== null) return val;
            if (tid === 'default' || tid === '00000000-0000-0000-0000-000000000001') {
                return store.getItem(baseKey);
            }
        } catch (e) {}
        return null;
    },

    setTenantItem(baseKey, value, storageType = 'local', tenantId = null) {
        try {
            const store = storageType === 'session' ? sessionStorage : localStorage;
            store.setItem(this.tenantKey(baseKey, tenantId), String(value));
        } catch (e) {}
    },

    removeTenantItem(baseKey, storageType = 'local', tenantId = null) {
        try {
            const store = storageType === 'session' ? sessionStorage : localStorage;
            store.removeItem(this.tenantKey(baseKey, tenantId));
            store.removeItem(baseKey);
        } catch (e) {}
    },

    getActiveProfile(fallback = '') {
        const saved = (this.getTenantItem('bergag_active_profile') || this.getTenantItem('bergag_selected_profile') || '').trim();
        if (saved) return saved;
        const u = this.getCurrentUser();
        return (u && u.default_profile) ? u.default_profile : fallback;
    },

    setActiveProfile(profileId) {
        if (!profileId) return;
        const norm = String(profileId).trim();
        this.setTenantItem('bergag_active_profile', norm);
        this.setTenantItem('bergag_selected_profile', norm);
        try {
            window.dispatchEvent(new CustomEvent('bergag:profile-changed', { detail: { profile_slug: norm } }));
        } catch (_) {}
    },

    clearClientCaches({ keepAuth = false } = {}) {
        const prefixes = [
            'bergag_feed_swr_',
            'bergag_feed_nav_v1_',
            'bergag_prompt_cache_v1_',
            'bergag_jobs_center',
            'bergag_pwa_notified_70_v1',
            'bergag_active_profile',
            'bergag_selected_profile',
            'bergag_ag_prompt',
            'bergag_last_source_type',
            'bergag_post_update_sync',
            'bergag_radar_',
            'bergag_server_epochs_v1',
            'bergag_pipeline_swr_v1',
        ];
        try {
            [localStorage, sessionStorage].forEach((store) => {
                Object.keys(store).forEach((k) => {
                    if (prefixes.some((p) => k.startsWith(p))) {
                        store.removeItem(k);
                    }
                });
                if (!keepAuth) {
                    store.removeItem('bergag_token');
                    store.removeItem('bergag_user');
                }
            });
        } catch (e) {}
    },

    getKnownServerEpochs() {
        try {
            const raw = localStorage.getItem(this.tenantKey('bergag_server_epochs_v1'));
            const parsed = raw ? JSON.parse(raw) : {};
            return (parsed && typeof parsed === 'object') ? parsed : {};
        } catch (e) {
            return {};
        }
    },

    getKnownRadarEpoch() {
        return String(this.getKnownServerEpochs().radarEpoch || '');
    },

    purgeRadarClientCaches() {
        try {
            Object.keys(localStorage).forEach((k) => {
                if (k.startsWith('bergag_radar_') || k.includes(':bergag_radar_')) {
                    localStorage.removeItem(k);
                }
            });
        } catch (e) {}
    },

    purgeFeedClientCaches() {
        try {
            Object.keys(localStorage).forEach((k) => {
                if (k.startsWith('bergag_feed_swr_') || k.includes(':bergag_feed_swr_')) {
                    localStorage.removeItem(k);
                }
            });
            Object.keys(sessionStorage).forEach((k) => {
                if (k.startsWith('bergag_feed_nav_v1_') || k.includes(':bergag_feed_nav_v1_')) {
                    sessionStorage.removeItem(k);
                }
            });
        } catch (e) {}
    },

    syncServerEpochs({ radarEpoch = null, feedEpoch = null } = {}) {
        const res = { radarEpochChanged: false, feedEpochChanged: false };
        const cleanRadar = radarEpoch && radarEpoch !== 'test' ? String(radarEpoch).trim() : '';
        const cleanFeed = feedEpoch && feedEpoch !== 'test' ? String(feedEpoch).trim() : '';
        if (!cleanRadar && !cleanFeed) return res;
        try {
            const key = this.tenantKey('bergag_server_epochs_v1');
            const cur = this.getKnownServerEpochs();
            if (cleanRadar && cur.radarEpoch && cur.radarEpoch !== cleanRadar) {
                this.purgeRadarClientCaches();
                res.radarEpochChanged = true;
            }
            if (cleanFeed && cur.feedEpoch && cur.feedEpoch !== cleanFeed) {
                this.purgeFeedClientCaches();
                res.feedEpochChanged = true;
            }
            const next = {
                radarEpoch: cleanRadar || cur.radarEpoch || '',
                feedEpoch: cleanFeed || cur.feedEpoch || '',
                ts: Date.now(),
            };
            localStorage.setItem(key, JSON.stringify(next));
        } catch (e) {}
        return res;
    },

    syncUserSession(userObj, token = null) {
        try {
            const prevRaw = localStorage.getItem('bergag_user');
            const prev = prevRaw ? JSON.parse(prevRaw) : null;
            const prevTid = prev?.tenant_id ? String(prev.tenant_id) : '';
            const nextTid = userObj?.tenant_id ? String(userObj.tenant_id) : '';
            const prevEmail = String(prev?.email || '').toLowerCase();
            const nextEmail = String(userObj?.email || '').toLowerCase();
            if ((prevTid && nextTid && prevTid !== nextTid) || (prevEmail && nextEmail && prevEmail !== nextEmail)) {
                this.clearClientCaches({ keepAuth: true });
            }
            if (token) {
                localStorage.setItem('bergag_token', token);
            }
            if (userObj) {
                localStorage.setItem('bergag_user', JSON.stringify(userObj));
                if (userObj.default_profile && !this.getTenantItem('bergag_active_profile', 'local', nextTid || null)) {
                    this.setTenantItem('bergag_active_profile', userObj.default_profile, 'local', nextTid || null);
                    this.setTenantItem('bergag_selected_profile', userObj.default_profile, 'local', nextTid || null);
                }
            }
        } catch (e) {}
    },

    authHeaders(extra = {}) {
        const tok = this.getToken();
        const headers = { ...extra };
        if (tok) {
            headers['Authorization'] = `Bearer ${tok}`;
        }
        return headers;
    },

    async request(url, options = {}) {
        const headers = this.authHeaders(options.headers || {});
        if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
            headers['Content-Type'] = 'application/json';
        }
        const res = await fetch(url, {
            credentials: 'same-origin',
            ...options,
            headers,
        });
        if (res.ok && res.headers) {
            this.syncServerEpochs({
                radarEpoch: res.headers.get('X-Bergag-Radar-Epoch'),
                feedEpoch: res.headers.get('X-Bergag-Feed-Epoch'),
            });
        }
        if (res.status === 401 && !url.includes('/api/auth/')) {
            const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
            window.location.href = `/login?next=${nextUrl}`;
        }
        return res;
    },

    get(url, options = {}) {
        return this.request(url, { method: 'GET', ...options });
    },

    post(url, body = null) {
        return this.request(url, {
            method: 'POST',
            body: body !== null ? JSON.stringify(body) : undefined,
        });
    },

    put(url, body = null) {
        return this.request(url, {
            method: 'PUT',
            body: body !== null ? JSON.stringify(body) : undefined,
        });
    },

    patch(url, body = null) {
        return this.request(url, {
            method: 'PATCH',
            body: body !== null ? JSON.stringify(body) : undefined,
        });
    },

    del(url) {
        return this.request(url, { method: 'DELETE' });
    },

    _extractFilenameFromHeader(disposition, fallbackUrl) {
        if (disposition) {
            const utf8Match = disposition.match(/filename\*\s*=\s*UTF-8''([^;\n]+)/i);
            if (utf8Match && utf8Match[1]) {
                try { return decodeURIComponent(utf8Match[1].trim()); } catch (e) {}
            }
            const plainMatch = disposition.match(/filename\s*=\s*"?([^";\n]+)"?/i);
            if (plainMatch && plainMatch[1]) return plainMatch[1].trim();
        }
        try {
            const u = new URL(fallbackUrl, window.location.origin);
            const pathParam = u.searchParams.get('path');
            if (pathParam) return pathParam.split('/').pop() || 'document';
            return u.pathname.split('/').pop() || 'document';
        } catch (e) {
            return 'document';
        }
    },

    async _withFreshFileToken(url) {
        try {
            const m = String(url).match(/\/api\/tenders\/(\d+)\//);
            if (!m) return url;
            const res = await this.get(`/api/tenders/${m[1]}/attachment/file-token`);
            if (!res.ok) return url;
            const data = await res.json();
            if (!data || !data.ft) return url;
            const u = new URL(url, window.location.origin);
            u.searchParams.set('ft', data.ft);
            return u.pathname + u.search + u.hash;
        } catch (e) {
            return url;
        }
    },

    async openFile(url, { inline = true, filename = '' } = {}) {
        const win = inline ? window.open('about:blank', '_blank') : null;
        try {
            const res = await fetch(url, {
                method: 'GET',
                credentials: 'same-origin',
                headers: this.authHeaders(),
            });
            if (res.status === 401) {
                if (win && !win.closed) win.close();
                const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
                window.location.href = `/login?next=${nextUrl}`;
                return;
            }
            if (!res.ok) {
                if (win && !win.closed) win.close();
                let msg = `Erreur chargement document (${res.status})`;
                try {
                    const err = await res.json();
                    if (err && err.detail) msg = err.detail;
                } catch (e) {}
                if (window.Alpine && Alpine.store('app')?.showToast) {
                    Alpine.store('app').showToast(msg, 'error');
                }
                return;
            }
            const blob = await res.blob();
            const blobUrl = URL.createObjectURL(blob);
            if (inline) {
                if (win && !win.closed) {
                    win.location.replace(blobUrl);
                } else {
                    window.location.href = blobUrl;
                }
            } else {
                const a = document.createElement('a');
                a.href = blobUrl;
                a.download = filename || this._extractFilenameFromHeader(res.headers.get('content-disposition'), url);
                a.style.display = 'none';
                document.body.appendChild(a);
                a.click();
                a.remove();
            }
            setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
        } catch (e) {
            // CORS redirect fallback (e.g. external Atexo DCE redirect) using fresh short-lived ?ft=
            const signedUrl = await this._withFreshFileToken(url);
            if (win && !win.closed) {
                win.location.replace(signedUrl);
            } else if (inline) {
                window.open(signedUrl, '_blank');
            } else {
                window.location.href = signedUrl;
            }
        }
    },
};

document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
    }
    const anchor = event.target && event.target.closest ? event.target.closest('a[href]') : null;
    if (!anchor) return;
    const rawHref = anchor.getAttribute('href') || '';
    if (!/^\/api\/tenders\/\d+\/(?:attachment\/(?:file|download)|export-bordereau)(?:[?#]|$)/.test(rawHref)) {
        return;
    }
    event.preventDefault();
    let inline = anchor.getAttribute('target') === '_blank' && !anchor.hasAttribute('download');
    try {
        const parsed = new URL(rawHref, window.location.origin);
        if (parsed.searchParams.has('inline')) {
            inline = parsed.searchParams.get('inline') === 'true';
        }
    } catch (e) {}
    const dlName = anchor.getAttribute('download') || '';
    window.BergagAPI.openFile(rawHref, { inline, filename: dlName });
});
