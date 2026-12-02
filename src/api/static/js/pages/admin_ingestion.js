/**
 * Page controller for /admin/ingestion (BDC Coverage, Batches, Awards & AO Sync).
 */
function adminIngestionPage() {
    return {
        ingestionDomain: 'bdc',
        ingestionData: {
            active_batch: null,
            batches: [],
            freshness: { last_sync_formatted: '—' },
            gap_analysis: { missing_rows: 0 },
        },
        activeAudit: null,
        awardsStats: null,
        awardsSyncState: null,
        aoStatus: null,
        auditingActive: false,
        syncingAllActive: false,
        aoSyncing: false,
        batchPages: 5,
        batchFilter: 'all',
        recentProfileDays: 2,
        recentProfileSource: 'all',
        recentProfileId: 'special_ai_hybrid',
        recentProfileData: null,
        loadingRecentProfile: false,
        availableProfiles: [],

        // Daily BDC & AO ingestion volume (Main Info)
        dailyVolume: null,
        dailyDays: 14,
        loadingDaily: false,
        selectedDay: null,
        showSyncTools: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await Promise.all([
                    this.fetchDailyVolume(this.dailyDays),
                    this.fetchIngestionDashboard(),
                    this.fetchProfiles(),
                ]);
            }
        },

        async fetchDailyVolume(daysOverride = undefined) {
            if (daysOverride !== undefined) this.dailyDays = daysOverride;
            this.loadingDaily = true;
            try {
                const res = await window.BergagAPI.get(`/api/admin/ingestion/daily-volume?days=${this.dailyDays}`);
                if (res.ok) {
                    this.dailyVolume = await res.json();
                    const series = this.dailyVolume?.daily_series || [];
                    this.selectedDay = series.length ? series[series.length - 1] : null;
                }
            } catch (e) {
                console.error('Error fetching daily ingestion volume:', e);
            } finally {
                this.loadingDaily = false;
            }
        },

        get dailySeriesNewestFirst() {
            const series = this.dailyVolume?.daily_series || [];
            return [...series].reverse();
        },

        async fetchProfiles() {
            try {
                const res = await window.BergagAPI.get('/api/profiles');
                if (res.ok) this.availableProfiles = await res.json();
            } catch (e) {}
        },

        get filteredBatches() {
            const batches = this.ingestionData?.batches || [];
            if (this.batchFilter === 'all') return batches;
            if (this.batchFilter === 'historical') {
                return batches.filter((b) => b.trigger_type === 'historical');
            }
            return batches.filter((b) => b.status === this.batchFilter);
        },

        async fetchIngestionDashboard() {
            try {
                const res = await window.BergagAPI.get('/api/admin/ingestion/dashboard');
                if (res.ok) {
                    this.ingestionData = await res.json();
                    if (this.ingestionData.active_audit) {
                        this.activeAudit = this.ingestionData.active_audit;
                    }
                }
            } catch (e) {
                console.error('Error fetching ingestion dashboard:', e);
            }
        },

        async triggerIncrementalBatch() {
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/batch', {
                    pages: parseInt(this.batchPages, 10),
                });
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Lot d’ingestion lancé.', 'success');
                    await this.fetchIngestionDashboard();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lancement lot.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async abortActiveBatch() {
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/batch/abort');
                if (res.ok) {
                    Alpine.store('app').showToast('Arrêt du lot demandé.', 'warning');
                    await this.fetchIngestionDashboard();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur lors de l’arrêt.', 'error');
            }
        },

        async auditActiveMarket() {
            this.auditingActive = true;
            try {
                const res = await window.BergagAPI.get('/api/admin/ingestion/audit-active');
                if (res.ok) {
                    this.activeAudit = await res.json();
                    Alpine.store('app').showToast('Audit du marché actif terminé.', 'success');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur audit actif.', 'error');
            } finally {
                this.auditingActive = false;
            }
        },

        async syncAllActiveMarket() {
            this.syncingAllActive = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/audit-active/sync-all', {});
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Synchronisation 100% lancée.', 'success');
                    await this.fetchIngestionDashboard();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sync 100%.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.syncingAllActive = false;
            }
        },

        async fetchAwardsData() {
            try {
                const [statsRes, stateRes] = await Promise.all([
                    window.BergagAPI.get('/api/admin/awards/stats'),
                    window.BergagAPI.get('/api/admin/awards/sync/state'),
                ]);
                if (statsRes.ok) this.awardsStats = await statsRes.json();
                if (stateRes.ok) this.awardsSyncState = await stateRes.json();
            } catch (e) {
                console.error('Error fetching awards data:', e);
            }
        },

        async triggerAwardsSync(pages = 5) {
            try {
                const res = await window.BergagAPI.post('/api/admin/awards/sync', { pages });
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Sync attributions lancée.', 'success');
                    await this.fetchAwardsData();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sync attributions.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async fetchAoStatus() {
            try {
                const res = await window.BergagAPI.get('/api/admin/ao/status');
                if (res.ok) this.aoStatus = await res.json();
            } catch (e) {
                console.error('Error fetching AO status:', e);
            }
        },

        async triggerAoSync(pages = 2) {
            this.aoSyncing = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ao/sync', { pages });
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Sync AO lancée.', 'success');
                    await this.fetchAoStatus();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sync AO.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.aoSyncing = false;
            }
        },

        async fetchRecentIngestedProfile() {
            this.loadingRecentProfile = true;
            try {
                const prof = encodeURIComponent(this.recentProfileId || 'special_ai_hybrid');
                const res = await window.BergagAPI.get(
                    `/api/admin/ingestion/recent-profile?days=${this.recentProfileDays}&profile_name=${prof}&source_type=${this.recentProfileSource}`
                );
                if (res.ok) {
                    this.recentProfileData = await res.json();
                }
            } catch (e) {
                console.error('Error fetching recent ingested profile:', e);
            } finally {
                this.loadingRecentProfile = false;
            }
        },
    };
}
