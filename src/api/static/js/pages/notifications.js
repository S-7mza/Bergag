/**
 * Full Notification Center Page (/notifications)
 */
window.notificationsPage = function () {
    return {
        tab: 'unread',
        sourceFilter: 'all',
        sectorFilter: 'all',
        items: [],
        sectors: [],
        unreadCount: 0,
        p0UnreadCount: 0,
        lastSeenAt: null,
        loading: false,
        syncing: false,
        clearing: false,
        expandedRollups: {},

        async init() {
            const qs = new URLSearchParams(window.location.search);
            const pathTab = (window.location.pathname.replace(/^\/notifications\/?/, '').split('/')[0] || '').toLowerCase();
            const qTab = pathTab || qs.get('tab');
            const qSector = qs.get('sector') || qs.get('profile');
            if (qTab && ['unread', 'dossiers', 'outcomes', 'matches', 'all'].includes(qTab)) {
                this.tab = qTab;
            }
            if (qSector) {
                this.sectorFilter = qSector.trim().toLowerCase();
            } else {
                try {
                    const savedSec = window.BergagAPI?.getActiveProfile
                        ? window.BergagAPI.getActiveProfile('')
                        : (localStorage.getItem('bergag_active_profile') || localStorage.getItem('bergag_selected_profile'));
                    if (savedSec) {
                        this.sectorFilter = savedSec.trim().toLowerCase();
                    }
                } catch (e) {}
            }
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (!ok) return;
            const store = Alpine.store('notifications');
            if (store && typeof store.setSector === 'function') {
                store.setSector(this.sectorFilter, { forceRefresh: false });
            }
            await Promise.all([this.loadSectors(), this.loadItems({ forceRefresh: true })]);
        },

        async onSectorChange() {
            this.items = [];
            const nextSec = (this.sectorFilter || 'all').trim().toLowerCase() || 'all';
            this.sectorFilter = nextSec;
            const store = Alpine.store('notifications');
            if (store && typeof store.setSector === 'function') {
                store.setSector(nextSec, { forceRefresh: true });
            }
            if (window.BergagPWA && typeof window.BergagPWA.setActiveProfile === 'function') {
                window.BergagPWA.setActiveProfile(nextSec, { forceRefresh: true });
            }
            await this.loadItems({ forceRefresh: true });
        },

        async loadSectors() {
            try {
                const res = await window.BergagAPI.get('/api/notifications/rules');
                if (res.ok) {
                    const data = await res.json();
                    this.sectors = data.allowed_sectors || [];
                    try {
                        const labelMap = { 'all': '🌐 Tous les Secteurs' };
                        for (const s of this.sectors) {
                            if (s && s.id) {
                                labelMap[String(s.id).toLowerCase()] = (s.icon ? s.icon + ' ' : '') + s.name;
                            }
                        }
                        window.__BERGAG_PROFILE_LABELS__ = { ...(window.__BERGAG_PROFILE_LABELS__ || {}), ...labelMap };
                    } catch (e) {}
                }
            } catch (e) {}
        },

        async loadItems({ forceRefresh = false } = {}) {
            this.loading = true;
            try {
                const params = new URLSearchParams({
                    tab: this.tab,
                    source_type: this.sourceFilter,
                    sector: this.sectorFilter,
                    limit: '100',
                });
                if (forceRefresh) {
                    params.set('_ts', String(Date.now()));
                }
                const res = await window.BergagAPI.request(
                    '/api/notifications?' + params.toString(),
                    { method: 'GET', ...(forceRefresh ? { cache: 'no-store' } : {}) }
                );
                if (res.ok) {
                    const data = await res.json();
                    this.items = data.items || [];
                    this.items.forEach((it) => {
                        if (it.grouped_count > 1) {
                            this.expandedRollups[it.id] = true;
                        }
                    });
                    this.unreadCount = Number(data.unread_count || 0);
                    this.p0UnreadCount = Number(data.p0_unread_count || 0);
                    this.lastSeenAt = data.last_seen_at || null;
                    const store = Alpine.store('notifications');
                    if (store) {
                        store.unreadCount = this.unreadCount;
                        store.p0UnreadCount = this.p0UnreadCount;
                    }
                }
            } catch (e) {
            } finally {
                this.loading = false;
            }
        },

        toggleRollup(id) {
            this.expandedRollups[id] = !this.expandedRollups[id];
        },

        async markRead(item) {
            const store = Alpine.store('notifications');
            if (store) await store.markRead(item);
            this.unreadCount = Math.max(0, this.unreadCount - (item.is_read ? 0 : 1));
        },

        async markAllRead() {
            const store = Alpine.store('notifications');
            if (store) await store.markAllRead();
            this.items.forEach((it) => { it.is_read = true; });
            this.unreadCount = 0;
            this.p0UnreadCount = 0;
        },

        async archive(item) {
            const store = Alpine.store('notifications');
            if (store) await store.archive(item);
            this.items = this.items.filter((x) => x.id !== item.id);
        },

        async muteTender(item) {
            const store = Alpine.store('notifications');
            if (store) await store.muteTender(item);
            this.items = this.items.filter((x) => x.id !== item.id);
        },

        async syncNow() {
            this.syncing = true;
            try {
                const store = Alpine.store('notifications');
                if (store) await store.syncNow();
                await this.loadItems();
            } finally {
                this.syncing = false;
            }
        },

        async clearAll() {
            this.clearing = true;
            try {
                const store = Alpine.store('notifications');
                if (store) await store.clearAll();
                this.items = [];
                this.unreadCount = 0;
                this.p0UnreadCount = 0;
            } finally {
                this.clearing = false;
            }
        },
    };
};
