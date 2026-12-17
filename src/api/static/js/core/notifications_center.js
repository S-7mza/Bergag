/**
 * Shared Alpine.store('notifications') — LinkedIn/Facebook-style Bell Inbox,
 * P0 Outcome Alerts, Rollups, and Entity Watch Toggles.
 * Works identically on both MPA sub-pages (with BergagAPI + Alpine.store('app'))
 * and the standalone SPA home page (index.html).
 */
document.addEventListener('alpine:init', () => {
    function _getToken() {
        try {
            return localStorage.getItem('bergag_token') || '';
        } catch (e) {
            return '';
        }
    }

    function _normalizeSector(val) {
        const raw = String(val || '').trim().toLowerCase();
        if (!raw || raw === 'all' || raw === 'tous' || raw === 'all_sectors' || raw === '*') {
            return 'all';
        }
        return raw;
    }

    function _readInitialSector() {
        try {
            const qs = new URLSearchParams(window.location.search);
            const qProf = qs.get('profile') || qs.get('sector');
            if (qProf) return _normalizeSector(qProf);
            const saved = window.BergagAPI?.getActiveProfile
                ? window.BergagAPI.getActiveProfile('')
                : (localStorage.getItem('bergag_active_profile') || localStorage.getItem('bergag_selected_profile'));
            if (saved) return _normalizeSector(saved);
            const ssrDef = window.__BERGAG_SSR_USER__?.default_profile;
            if (ssrDef) return _normalizeSector(ssrDef);
            const uRaw = localStorage.getItem('bergag_user');
            if (uRaw) {
                const u = JSON.parse(uRaw);
                if (u?.default_profile) return _normalizeSector(u.default_profile);
            }
        } catch (e) {}
        return 'all';
    }

    async function _apiFetch(url, options = {}) {
        const headers = { 'Accept': 'application/json', ...(options.headers || {}) };
        const tok = _getToken();
        if (tok && !headers['Authorization']) {
            headers['Authorization'] = `Bearer ${tok}`;
        }
        if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
            headers['Content-Type'] = 'application/json';
        }
        // On MPA pages with BergagAPI, reuse it unless it's background polling where 401 should not force redirect
        if (window.BergagAPI && options.allowRedirect && typeof window.BergagAPI.request === 'function') {
            return window.BergagAPI.request(url, { ...options, headers });
        }
        return fetch(url, {
            credentials: 'same-origin',
            ...options,
            headers,
        });
    }

    function _notifyToast(msg, type = 'info', duration = 3000) {
        try {
            const appStore = Alpine.store('app');
            if (appStore && typeof appStore.showToast === 'function') {
                appStore.showToast(msg, type, duration);
                return;
            }
            if (typeof window.__BERGAG_SHOW_TOAST__ === 'function') {
                window.__BERGAG_SHOW_TOAST__(msg, type, duration);
            }
        } catch (e) {}
    }

    Alpine.store('notifications', {
        items: [],
        watches: [],
        sector: _readInitialSector(),
        unreadCount: 0,
        p0UnreadCount: 0,
        latestP0: null,
        lastSeenAt: null,
        tab: 'unread',
        popoverOpen: false,
        loading: false,
        syncing: false,
        clearing: false,
        openMenuId: null,
        expandedGroupId: null,
        _pollTimer: null,
        _started: false,
        _listenersBound: false,
        _sectorSeq: 0,
        _inboxSeq: 0,
        _countSeq: 0,

        init() {
            if (this._started) return;
            this._started = true;
            this._bindRealtimeListeners();
            setTimeout(() => this._bootstrap(), 350);
        },

        _bindRealtimeListeners() {
            if (this._listenersBound) return;
            this._listenersBound = true;
            document.addEventListener('visibilitychange', () => {
                if (document.visibilityState === 'visible' && this._hasAuthContext()) {
                    this.refreshUnreadCount();
                }
            });
            window.addEventListener('bergag:pwa-alert', () => {
                if (this._hasAuthContext()) {
                    this.silentRefresh({ withItems: true });
                }
            });
            window.addEventListener('bergag:sector-changed', (ev) => {
                const nextSec = ev?.detail?.sector;
                if (nextSec !== undefined) {
                    this.setSector(nextSec, { forceRefresh: ev?.detail?.forceRefresh !== false });
                }
            });
            window.addEventListener('storage', (ev) => {
                if ((ev.key === 'bergag_active_profile' || ev.key === 'bergag_selected_profile') && ev.newValue) {
                    const nextSec = _normalizeSector(ev.newValue);
                    if (nextSec !== this.sector) {
                        this.setSector(nextSec, { forceRefresh: true });
                    }
                }
            });
            if ('serviceWorker' in navigator && typeof navigator.serviceWorker.addEventListener === 'function') {
                navigator.serviceWorker.addEventListener('message', (ev) => {
                    if (ev?.data?.type === 'BERGAG_NOTIFICATION_SYNC' && this._hasAuthContext()) {
                        this.silentRefresh({ withItems: true });
                    }
                });
            }
        },

        _hasAuthContext() {
            const appStore = Alpine.store('app');
            if (appStore && appStore.isAuthenticated) return true;
            if (window.__BERGAG_SSR_USER__ && window.__BERGAG_SSR_USER__.email) return true;
            return Boolean(_getToken());
        },

        sectorLabel() {
            if (!this.sector || this.sector === 'all') return '🌐 Tous secteurs';
            try {
                const map = window.__BERGAG_PROFILE_LABELS__;
                if (map && map[this.sector]) return map[this.sector];
            } catch (e) {}
            return this.sector.replace(/_/g, ' ');
        },

        _buildParams(base = {}, { forceRefresh = false } = {}) {
            const params = new URLSearchParams(base);
            if (this.sector && this.sector !== 'all') {
                params.set('sector', this.sector);
            }
            if (forceRefresh) {
                params.set('_ts', String(Date.now()));
            }
            return params;
        },

        async setSector(nextSector, { forceRefresh = true } = {}) {
            const normalized = _normalizeSector(nextSector);
            const changed = normalized !== this.sector;
            this.sector = normalized;
            try {
                if (window.BergagAPI?.setActiveProfile) {
                    window.BergagAPI.setActiveProfile(normalized);
                } else {
                    localStorage.setItem('bergag_active_profile', normalized);
                    localStorage.setItem('bergag_selected_profile', normalized);
                }
            } catch (e) {}
            if (!changed && !forceRefresh) return false;

            this._sectorSeq += 1;
            this.items = [];
            this.unreadCount = 0;
            this.p0UnreadCount = 0;
            this.latestP0 = null;
            this.openMenuId = null;
            this.expandedGroupId = null;

            if (!this._hasAuthContext() || !forceRefresh) {
                return true;
            }
            await Promise.all([
                this.refreshUnreadCount({ forceRefresh: true }),
                this.fetchInbox({ limit: 40, forceRefresh: true }),
            ]);
            return true;
        },

        applyInboxPayload(data, expectedSector = null) {
            if (!data || typeof data !== 'object') return;
            if (expectedSector && _normalizeSector(expectedSector) !== this.sector) return;
            if (data.sector && _normalizeSector(data.sector) !== this.sector) return;
            const incoming = Array.isArray(data.items) ? data.items : [];
            if (this.tab === 'unread') {
                this.items = incoming;
            }
            if (data.unread_count !== undefined) {
                this.unreadCount = Number(data.unread_count || 0);
            }
            if (data.p0_unread_count !== undefined) {
                this.p0UnreadCount = Number(data.p0_unread_count || 0);
            }
            if (data.last_seen_at !== undefined) {
                this.lastSeenAt = data.last_seen_at || null;
            }
            const firstP0 = incoming.find((x) => !x.is_read && x.priority === 'P0');
            this.latestP0 = firstP0 || (this.p0UnreadCount === 0 ? null : this.latestP0);
        },

        async silentRefresh({ withItems = false, forceRefresh = false } = {}) {
            const reqSector = this.sector;
            const secSeq = this._sectorSeq;
            try {
                if (withItems) {
                    const params = this._buildParams({ tab: this.tab, limit: '40' }, { forceRefresh });
                    const res = await _apiFetch('/api/notifications?' + params.toString(), {
                        method: 'GET',
                        ...(forceRefresh ? { cache: 'no-store' } : {}),
                    });
                    if (res.ok) {
                        const data = await res.json();
                        if (secSeq !== this._sectorSeq || reqSector !== this.sector) return false;
                        this.applyInboxPayload(data, reqSector);
                        return true;
                    }
                }
                return await this.refreshUnreadCount({ forceRefresh });
            } catch (e) {
                return false;
            }
        },

        async _bootstrap() {
            const prevUnread = this.unreadCount;
            const ok = await this.refreshUnreadCount();
            if (ok && this.unreadCount > 0 && this.unreadCount !== prevUnread && this.items.length === 0) {
                this.silentRefresh({ withItems: true });
            }
            if (!ok && !this._hasAuthContext()) {
                setTimeout(() => this._bootstrap(), 2500);
            } else {
                await this.loadWatches();
            }
            if (!this._pollTimer) {
                this._pollTimer = setInterval(async () => {
                    if (document.visibilityState === 'visible' && this._hasAuthContext()) {
                        const before = this.unreadCount;
                        const refreshed = await this.refreshUnreadCount();
                        if (refreshed && this.unreadCount > before) {
                            this.silentRefresh({ withItems: true });
                        }
                    }
                }, 20 * 1000);
            }
        },

        async refreshUnreadCount({ forceRefresh = false } = {}) {
            const reqSector = this.sector;
            const secSeq = this._sectorSeq;
            const countSeq = ++this._countSeq;
            try {
                const params = this._buildParams({}, { forceRefresh });
                const qs = params.toString();
                const res = await _apiFetch('/api/notifications/unread-count' + (qs ? `?${qs}` : ''), {
                    method: 'GET',
                    ...(forceRefresh ? { cache: 'no-store' } : {}),
                });
                if (res.ok) {
                    const data = await res.json();
                    if (countSeq !== this._countSeq || secSeq !== this._sectorSeq || reqSector !== this.sector) {
                        return false;
                    }
                    if (data.sector && _normalizeSector(data.sector) !== this.sector) {
                        return false;
                    }
                    this.unreadCount = Number(data.unread_count || 0);
                    this.p0UnreadCount = Number(data.p0_unread_count || 0);
                    this.latestP0 = data.latest_p0 || null;
                    return true;
                }
            } catch (e) {}
            return false;
        },

        async togglePopover() {
            this.popoverOpen = !this.popoverOpen;
            this.openMenuId = null;
            if (this.popoverOpen) {
                await this.fetchInbox({ limit: 40, forceRefresh: true });
            }
        },

        async setTab(nextTab) {
            this.tab = nextTab;
            this.openMenuId = null;
            await this.fetchInbox({ limit: 40, forceRefresh: true });
        },

        async fetchInbox({ limit = 40, forceRefresh = false } = {}) {
            const reqSector = this.sector;
            const secSeq = this._sectorSeq;
            const inboxSeq = ++this._inboxSeq;
            this.loading = true;
            try {
                const params = this._buildParams({ tab: this.tab, limit: String(limit) }, { forceRefresh });
                const res = await _apiFetch('/api/notifications?' + params.toString(), {
                    method: 'GET',
                    ...(forceRefresh ? { cache: 'no-store' } : {}),
                });
                if (res.ok) {
                    const data = await res.json();
                    if (inboxSeq !== this._inboxSeq || secSeq !== this._sectorSeq || reqSector !== this.sector) {
                        return;
                    }
                    if (data.sector && _normalizeSector(data.sector) !== this.sector) {
                        return;
                    }
                    this.items = Array.isArray(data.items) ? data.items : [];
                    this.unreadCount = Number(data.unread_count || 0);
                    this.p0UnreadCount = Number(data.p0_unread_count || 0);
                    this.lastSeenAt = data.last_seen_at || null;
                    const firstP0 = this.items.find((x) => !x.is_read && x.priority === 'P0');
                    this.latestP0 = firstP0 || (this.p0UnreadCount === 0 ? null : this.latestP0);
                }
            } catch (e) {
            } finally {
                if (inboxSeq === this._inboxSeq && secSeq === this._sectorSeq) {
                    this.loading = false;
                }
            }
        },

        resolveUrl(item, sub = null) {
            const target = sub || item;
            const rawUrl = String(target?.action_url || '');
            const pid = target?.portal_id || item?.portal_id;
            const src = String(target?.source_type || item?.source_type || 'bdc').toLowerCase();
            const popupMatch = rawUrl.match(/[?&]tender=(\d+)/);
            const resolvedPid = popupMatch ? popupMatch[1] : pid;
            const isLegacyAwardRadar = rawUrl.startsWith('/radar?competitor=') && Boolean(resolvedPid);
            const isAwardOutcome = ['DOSSIER_AWARDED_COMPETITOR', 'DOSSIER_AWARDED_SELF'].includes(target?.event_type || '') && Boolean(resolvedPid);
            if (popupMatch || isLegacyAwardRadar || isAwardOutcome || (!rawUrl && resolvedPid)) {
                const isAo = src === 'ao' || Number(resolvedPid) >= 10000000000;
                return isAo ? `/ao/${resolvedPid}` : `/avis/${resolvedPid}`;
            }
            return rawUrl || item?.action_url || '/notifications';
        },

        async openNotification(item) {
            if (!item) return;
            if (Number(item.grouped_count || 1) > 1 && Array.isArray(item.payload?.items) && item.payload.items.length > 0) {
                this.expandedGroupId = this.expandedGroupId === item.id ? null : item.id;
                return;
            }
            if (!item.is_read) {
                await this.markRead(item);
            }
            this.popoverOpen = false;
            const targetUrl = this.resolveUrl(item);
            if (targetUrl) {
                window.location.href = targetUrl;
            }
        },

        async openSubItem(parentItem, sub) {
            if (parentItem && !parentItem.is_read) {
                await this.markRead(parentItem);
            }
            this.popoverOpen = false;
            const targetUrl = this.resolveUrl(parentItem, sub);
            if (targetUrl) {
                window.location.href = targetUrl;
            }
        },

        async markRead(item) {
            if (!item || item.is_read) return;
            try {
                const res = await _apiFetch(`/api/notifications/${item.id}/read`, {
                    method: 'POST',
                    body: JSON.stringify({}),
                });
                if (res.ok) {
                    item.is_read = true;
                    this.unreadCount = Math.max(0, this.unreadCount - 1);
                    if (item.priority === 'P0') {
                        this.p0UnreadCount = Math.max(0, this.p0UnreadCount - 1);
                        if (this.latestP0 && this.latestP0.id === item.id) {
                            this.latestP0 = this.items.find((x) => !x.is_read && x.priority === 'P0' && x.id !== item.id) || null;
                            if (!this.latestP0 && this.p0UnreadCount > 0) {
                                this.refreshUnreadCount();
                            }
                        }
                    }
                }
            } catch (e) {}
        },

        async markAllRead() {
            try {
                const params = this._buildParams();
                const qs = params.toString();
                const res = await _apiFetch('/api/notifications/read-all' + (qs ? `?${qs}` : ''), {
                    method: 'POST',
                    body: JSON.stringify({}),
                });
                if (res.ok) {
                    this.items.forEach((it) => { it.is_read = true; });
                    if (this.tab === 'unread') {
                        this.items = [];
                    }
                    this.unreadCount = 0;
                    this.p0UnreadCount = 0;
                    this.latestP0 = null;
                    _notifyToast('Toutes les notifications marquées comme lues', 'success', 2500);
                }
            } catch (e) {}
        },

        async clearAll() {
            if (this.clearing) return;
            this.clearing = true;
            try {
                const params = this._buildParams();
                const qs = params.toString();
                const res = await _apiFetch('/api/notifications/clear-all' + (qs ? `?${qs}` : ''), {
                    method: 'POST',
                    body: JSON.stringify({}),
                });
                if (res.ok) {
                    this.items = [];
                    this.unreadCount = 0;
                    this.p0UnreadCount = 0;
                    this.latestP0 = null;
                    this.openMenuId = null;
                    _notifyToast('Liste nettoyée — seuls les prochains nouveaux avis et résultats suivis apparaîtront', 'success', 3200);
                }
            } catch (e) {
            } finally {
                this.clearing = false;
            }
        },

        async muteTender(item) {
            if (!item || !item.portal_id) return;
            try {
                const res = await _apiFetch(`/api/notifications/mute-tender/${item.portal_id}`, {
                    method: 'POST',
                    body: JSON.stringify({}),
                });
                if (res.ok) {
                    this.openMenuId = null;
                    await this.archive(item);
                    _notifyToast(`Alertes coupées pour le dossier #${item.portal_id}`, 'info', 3000);
                }
            } catch (e) {}
        },

        async archive(item) {
            if (!item) return;
            try {
                const res = await _apiFetch(`/api/notifications/${item.id}/archive`, {
                    method: 'POST',
                    body: JSON.stringify({}),
                });
                if (res.ok) {
                    if (!item.is_read) {
                        this.unreadCount = Math.max(0, this.unreadCount - 1);
                        if (item.priority === 'P0') {
                            this.p0UnreadCount = Math.max(0, this.p0UnreadCount - 1);
                            if (this.latestP0 && this.latestP0.id === item.id) {
                                this.latestP0 = null;
                                if (this.p0UnreadCount > 0) this.refreshUnreadCount();
                            }
                        }
                    }
                    this.items = this.items.filter((x) => x.id !== item.id);
                    this.openMenuId = null;
                }
            } catch (e) {}
        },

        async syncNow() {
            if (this.syncing) return;
            this.syncing = true;
            try {
                const params = this._buildParams();
                const qs = params.toString();
                const res = await _apiFetch('/api/notifications/sync-now' + (qs ? `?${qs}` : ''), {
                    method: 'POST',
                    body: JSON.stringify({}),
                });
                if (res.ok) {
                    const data = await res.json();
                    const totalNew = (data.dossiers?.notifications_emitted || 0) + (data.matches?.emitted || 0) + (data.deadlines?.emitted || 0);
                    if (totalNew > 0 && this.tab === 'all') {
                        this.tab = 'unread';
                    }
                    await Promise.all([
                        this.fetchInbox({ limit: 40, forceRefresh: true }),
                        this.refreshUnreadCount({ forceRefresh: true }),
                    ]);
                    _notifyToast(
                        totalNew > 0 ? `${totalNew} nouvelle(s) alerte(s) détectée(s)` : 'Aucune nouveauté depuis le dernier contrôle',
                        totalNew > 0 ? 'success' : 'info',
                        3500
                    );
                }
            } catch (e) {
            } finally {
                this.syncing = false;
            }
        },

        async loadWatches() {
            try {
                const res = await _apiFetch('/api/notifications/watches', { method: 'GET' });
                if (res.ok) {
                    const data = await res.json();
                    this.watches = Array.isArray(data.watches) ? data.watches : [];
                }
            } catch (e) {}
        },

        isFollowing(entityType, entityKey) {
            const key = String(entityKey || '').trim().toLowerCase();
            if (!key) return false;
            return this.watches.some(
                (w) => w.entity_type === entityType && String(w.entity_key || '').trim().toLowerCase() === key && !w.muted
            );
        },

        async toggleWatch(entityType, entityKey, entityLabel) {
            const cleanKey = String(entityKey || '').trim();
            if (!cleanKey) return;
            try {
                const res = await _apiFetch('/api/notifications/watches/toggle', {
                    method: 'POST',
                    body: JSON.stringify({
                        entity_type: entityType,
                        entity_key: cleanKey,
                        entity_label: entityLabel || cleanKey,
                    }),
                });
                if (res.ok) {
                    const data = await res.json();
                    await this.loadWatches();
                    _notifyToast(
                        data.following ? `Suivi activé : ${entityLabel || cleanKey}` : `Suivi retiré : ${entityLabel || cleanKey}`,
                        data.following ? 'success' : 'info',
                        2800
                    );
                }
            } catch (e) {}
        },

        isNewSinceLastSeen(item) {
            if (!this.lastSeenAt || !item?.created_at || item.is_read) return false;
            return new Date(item.created_at) > new Date(this.lastSeenAt);
        },

        formatRelativeTime(isoStr) {
            if (!isoStr) return '';
            const diffSec = Math.max(0, Math.floor((Date.now() - new Date(isoStr).getTime()) / 1000));
            if (diffSec < 60) return 'À l\'instant';
            if (diffSec < 3600) return `Il y a ${Math.floor(diffSec / 60)} min`;
            if (diffSec < 86400) return `Il y a ${Math.floor(diffSec / 3600)} h`;
            return `Il y a ${Math.floor(diffSec / 86400)} j`;
        },

        formatPublishedAt(raw) {
            if (!raw) return '';
            const txt = String(raw).trim();
            if (!txt) return '';
            if (/^\d{2}\/\d{2}\/\d{4}\s+\d{2}:\d{2}$/.test(txt)) {
                return txt;
            }
            const parsed = new Date(txt);
            if (isNaN(parsed.getTime())) return txt;
            try {
                const parts = new Intl.DateTimeFormat('fr-FR', {
                    timeZone: 'Africa/Casablanca',
                    day: '2-digit',
                    month: '2-digit',
                    year: 'numeric',
                    hour: '2-digit',
                    minute: '2-digit',
                    hour12: false,
                }).formatToParts(parsed);
                const map = {};
                for (const p of parts) {
                    if (p.type !== 'literal') map[p.type] = p.value;
                }
                if (map.day && map.month && map.year && map.hour && map.minute) {
                    return `${map.day}/${map.month}/${map.year} ${map.hour}:${map.minute}`;
                }
            } catch (e) {}
            const dd = String(parsed.getDate()).padStart(2, '0');
            const mm = String(parsed.getMonth() + 1).padStart(2, '0');
            const yyyy = parsed.getFullYear();
            const hh = String(parsed.getHours()).padStart(2, '0');
            const mi = String(parsed.getMinutes()).padStart(2, '0');
            return `${dd}/${mm}/${yyyy} ${hh}:${mi}`;
        },

        getPublishedAt(item, sub = null) {
            if (!item || item.is_read || item.category !== 'new_match') return '';
            const raw = sub
                ? (sub.published_at || '')
                : (item.payload?.published_at || item.payload?.items?.[0]?.published_at || '');
            return this.formatPublishedAt(raw);
        },

        eventBadge(item) {
            const ev = item?.event_type || '';
            if (ev === 'DOSSIER_AWARDED_SELF') return { label: 'Gagné 🏆', cls: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40' };
            if (ev === 'DOSSIER_AWARDED_COMPETITOR') return { label: 'Attribué Concurrent', cls: 'bg-amber-500/20 text-amber-300 border-amber-500/40' };
            if (ev === 'DOSSIER_REPLACED') return { label: 'Annule & Remplace', cls: 'bg-cyan-500/20 text-cyan-300 border-cyan-500/40' };
            if (ev === 'DOSSIER_CANCELLED') return { label: 'Annulé', cls: 'bg-rose-500/20 text-rose-300 border-rose-500/40' };
            if (ev === 'DOSSIER_INFRUCTUEUX') return { label: 'Infructueux', cls: 'bg-orange-500/20 text-orange-300 border-orange-500/40' };
            if (ev === 'DOSSIER_AMENDED') return { label: 'Modifié', cls: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/40' };
            if (ev === 'DEADLINE_COUNTDOWN') return { label: 'Échéance', cls: 'bg-amber-500/20 text-amber-300 border-amber-500/40' };
            if (ev === 'ENTITY_RADAR_SIGNAL') return { label: 'Suivi Prix & Marché', cls: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/40' };
            if (item?.grouped_count > 1) return { label: `${item.grouped_count} Offres`, cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' };
            const src = (item?.source_type || 'BDC').toUpperCase();
            const sc = item?.payload?.score;
            return {
                label: sc ? `${src} · ${Math.round(Number(sc))}%` : src,
                cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
            };
        },
    });

    document.addEventListener('alpine:initialized', () => {
        if (Alpine.store('notifications')) {
            Alpine.store('notifications').init();
        }
    });
});
