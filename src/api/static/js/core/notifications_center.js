/**
 * Shared Alpine.store('notifications') — LinkedIn/Facebook-style Bell Inbox,
 * P0 Outcome Alerts, Rollups, and Entity Watch Toggles.
 */
document.addEventListener('alpine:init', () => {
    Alpine.store('notifications', {
        items: [],
        watches: [],
        unreadCount: 0,
        p0UnreadCount: 0,
        lastSeenAt: null,
        tab: 'all',
        popoverOpen: false,
        loading: false,
        syncing: false,
        openMenuId: null,
        _pollTimer: null,
        _started: false,

        init() {
            if (this._started) return;
            this._started = true;
            // Start badge polling once authenticated
            setTimeout(() => this._bootstrap(), 400);
        },

        async _bootstrap() {
            const appStore = Alpine.store('app');
            if (!appStore || !appStore.isAuthenticated) {
                setTimeout(() => this._bootstrap(), 1200);
                return;
            }
            await Promise.all([this.refreshUnreadCount(), this.loadWatches()]);
            if (!this._pollTimer) {
                this._pollTimer = setInterval(() => {
                    if (document.visibilityState === 'visible') {
                        this.refreshUnreadCount();
                    }
                }, 60 * 1000);
            }
        },

        async refreshUnreadCount() {
            try {
                const res = await window.BergagAPI.get('/api/notifications/unread-count');
                if (res.ok) {
                    const data = await res.json();
                    this.unreadCount = Number(data.unread_count || 0);
                    this.p0UnreadCount = Number(data.p0_unread_count || 0);
                }
            } catch (e) {}
        },

        async togglePopover() {
            this.popoverOpen = !this.popoverOpen;
            this.openMenuId = null;
            if (this.popoverOpen) {
                await this.fetchInbox({ limit: 18 });
            }
        },

        async setTab(nextTab) {
            this.tab = nextTab;
            this.openMenuId = null;
            await this.fetchInbox({ limit: 18 });
        },

        async fetchInbox({ limit = 18 } = {}) {
            this.loading = true;
            try {
                const params = new URLSearchParams({ tab: this.tab, limit: String(limit) });
                const res = await window.BergagAPI.get('/api/notifications?' + params.toString());
                if (res.ok) {
                    const data = await res.json();
                    this.items = Array.isArray(data.items) ? data.items : [];
                    this.unreadCount = Number(data.unread_count || 0);
                    this.p0UnreadCount = Number(data.p0_unread_count || 0);
                    this.lastSeenAt = data.last_seen_at || null;
                }
            } catch (e) {
            } finally {
                this.loading = false;
            }
        },

        async openNotification(item) {
            if (!item) return;
            if (!item.is_read) {
                await this.markRead(item);
            }
            this.popoverOpen = false;
            if (item.action_url) {
                window.location.href = item.action_url;
            }
        },

        async markRead(item) {
            if (!item || item.is_read) return;
            try {
                const res = await window.BergagAPI.post(`/api/notifications/${item.id}/read`, {});
                if (res.ok) {
                    item.is_read = true;
                    this.unreadCount = Math.max(0, this.unreadCount - 1);
                    if (item.priority === 'P0') {
                        this.p0UnreadCount = Math.max(0, this.p0UnreadCount - 1);
                    }
                }
            } catch (e) {}
        },

        async markAllRead() {
            try {
                const res = await window.BergagAPI.post('/api/notifications/read-all', {});
                if (res.ok) {
                    this.items.forEach((it) => { it.is_read = true; });
                    this.unreadCount = 0;
                    this.p0UnreadCount = 0;
                    Alpine.store('app').showToast('Toutes les notifications marquées comme lues', 'success', 2500);
                }
            } catch (e) {}
        },

        async muteTender(item) {
            if (!item || !item.portal_id) return;
            try {
                const res = await window.BergagAPI.post(`/api/notifications/mute-tender/${item.portal_id}`, {});
                if (res.ok) {
                    this.openMenuId = null;
                    await this.archive(item);
                    Alpine.store('app').showToast(`Alertes coupées pour le dossier #${item.portal_id}`, 'info', 3000);
                }
            } catch (e) {}
        },

        async archive(item) {
            if (!item) return;
            try {
                const res = await window.BergagAPI.post(`/api/notifications/${item.id}/archive`, {});
                if (res.ok) {
                    if (!item.is_read) {
                        this.unreadCount = Math.max(0, this.unreadCount - 1);
                        if (item.priority === 'P0') this.p0UnreadCount = Math.max(0, this.p0UnreadCount - 1);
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
                const res = await window.BergagAPI.post('/api/notifications/sync-now', {});
                if (res.ok) {
                    const data = await res.json();
                    await this.fetchInbox({ limit: 18 });
                    const totalNew = (data.dossiers?.notifications_emitted || 0) + (data.matches?.emitted || 0) + (data.deadlines?.emitted || 0);
                    Alpine.store('app').showToast(
                        totalNew > 0 ? `${totalNew} nouvelle(s) alerte(s) détectée(s)` : 'Veille à jour (aucun nouvel événement)',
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
                const res = await window.BergagAPI.get('/api/notifications/watches');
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
                const res = await window.BergagAPI.post('/api/notifications/watches/toggle', {
                    entity_type: entityType,
                    entity_key: cleanKey,
                    entity_label: entityLabel || cleanKey,
                });
                if (res.ok) {
                    const data = await res.json();
                    await this.loadWatches();
                    Alpine.store('app').showToast(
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

        eventBadge(item) {
            const ev = item?.event_type || '';
            if (ev === 'DOSSIER_AWARDED_SELF') return { label: 'Gagné 🏆', cls: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40' };
            if (ev === 'DOSSIER_AWARDED_COMPETITOR') return { label: 'Attribué Concurrent', cls: 'bg-amber-500/20 text-amber-300 border-amber-500/40' };
            if (ev === 'DOSSIER_REPLACED') return { label: 'Annule & Remplace', cls: 'bg-cyan-500/20 text-cyan-300 border-cyan-500/40' };
            if (ev === 'DOSSIER_CANCELLED') return { label: 'Annulé', cls: 'bg-rose-500/20 text-rose-300 border-rose-500/40' };
            if (ev === 'DOSSIER_INFRUCTUEUX') return { label: 'Infructueux', cls: 'bg-orange-500/20 text-orange-300 border-orange-500/40' };
            if (ev === 'DOSSIER_AMENDED') return { label: 'Modifié', cls: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/40' };
            if (ev === 'DEADLINE_COUNTDOWN') return { label: 'Échéance', cls: 'bg-amber-500/20 text-amber-300 border-amber-500/40' };
            if (ev === 'ENTITY_RADAR_SIGNAL') return { label: 'Radar Suivi', cls: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/40' };
            if (item?.grouped_count > 1) return { label: `${item.grouped_count} Offres`, cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' };
            return { label: (item?.source_type || 'BDC').toUpperCase(), cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' };
        },
    });

    document.addEventListener('alpine:initialized', () => {
        if (Alpine.store('notifications')) {
            Alpine.store('notifications').init();
        }
    });
});
