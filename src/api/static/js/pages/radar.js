/**
 * Page controller for /radar (Buyer Art. 91 Spend Velocity & Competitor Intelligence).
 */
function radarPage() {
    return {
        loadingRadar: false,
        radarError: '',
        _radarAbortController: null,
        _radarRequestSeq: 0,
        awardsStats: null,
        mobileTab: 'buyers',
        showHeaderInfo: false,
        filtersOpen: false,
        marketRadar: {
            competitors: [],
            buyers: [],
            aoAwards: [],
            aoAwardsTotalMad: 0,
            sectorOverview: {
                total_awards: 0,
                total_mad: 0,
                avg_ticket_mad: 0,
                distinct_winners: 0,
                distinct_buyers: 0,
                sectors: [],
            },
            seasonality: {
                monthly_distribution: [],
                q4_concentration_pct: 0,
                seasonality_insight: '',
            },
        },
        radarFilters: {
            winner: '',
            keyword: '',
            buyer: '',
            nature: 'all',
            period: 'all',
            buyerAlert: 'all',
            sourceType: 'bdc',
            sortBy: 'amount',
        },
        natureTags: [
            { id: 'all', label: 'Tous secteurs' },
            { id: 'Matériel IT, Réseau & Sécurité', label: '🖥️ Matériel IT, Réseau & Sécurité' },
            { id: 'Développement & Solutions IT', label: '💻 Développement & Solutions IT' },
            { id: 'Achat Produits & Équipements', label: '📦 Achat Produits & Équipements' },
            { id: 'Services & Maintenance', label: '🛠️ Services & Maintenance' },
            { id: 'Travaux & Aménagement', label: '🏗️ Travaux & Aménagement' },
            { id: 'Études, Conseil & Audit', label: '📊 Études, Conseil & Audit' },
        ],
        selectedCompetitor: null,
        dossierOpen: false,
        competitorDossierLoading: false,
        competitorYear: new Date().getFullYear(),
        competitorSourceFilter: 'all',
        selectedBuyer: null,
        buyerDossierOpen: false,
        buyerDossierLoading: false,
        buyerDossierYear: new Date().getFullYear(),
        buyerExpandedLine: 0,

        async init() {
            window.__bergagPullRefreshHandler = () => this.fetchMarketRadar();
            const ok = await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            if (!ok) return;

            const params = new URLSearchParams(window.location.search);
            if (params.get('winner')) this.radarFilters.winner = params.get('winner');
            if (params.get('keyword')) this.radarFilters.keyword = params.get('keyword');
            if (params.get('buyer')) this.radarFilters.buyer = params.get('buyer');
            if (params.get('nature')) this.radarFilters.nature = params.get('nature');
            if (params.get('source_type')) this.radarFilters.sourceType = params.get('source_type');
            if (params.get('tab') && ['buyers', 'competitors', 'market'].includes(params.get('tab'))) {
                this.mobileTab = params.get('tab');
            }

            await this.fetchMarketRadar();
        },

        syncUrl() {
            const params = new URLSearchParams();
            if (this.radarFilters.winner.trim()) params.set('winner', this.radarFilters.winner.trim());
            if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
            if (this.radarFilters.buyer.trim()) params.set('buyer', this.radarFilters.buyer.trim());
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
            if (this.radarFilters.sourceType && this.radarFilters.sourceType !== 'bdc') params.set('source_type', this.radarFilters.sourceType);
            if (this.mobileTab && this.mobileTab !== 'buyers') params.set('tab', this.mobileTab);
            const qs = params.toString();
            history.replaceState(null, '', qs ? `/radar?${qs}` : '/radar');
        },

        formatCompactMad(val) {
            const num = Number(val || 0);
            if (!isFinite(num) || num <= 0) return '0 DH';
            if (num >= 1000000) {
                const decimals = num >= 10000000 ? 1 : 2;
                return (num / 1000000).toFixed(decimals).replace('.', ',') + ' M DH';
            }
            if (num >= 1000) {
                return Math.round(num / 1000).toLocaleString('fr-FR') + ' k DH';
            }
            return Math.round(num).toLocaleString('fr-FR') + ' DH';
        },

        buyerSpentMad(b) {
            return Number(b?.top_ligne?.total_spent_mad ?? b?.total_spent_mad ?? 0);
        },

        buyerRemainingMad(b) {
            if (b?.top_ligne && b.top_ligne.remaining_mad !== undefined && b.top_ligne.remaining_mad !== null) {
                return Math.max(0, Number(b.top_ligne.remaining_mad));
            }
            return Math.max(0, 500000 - this.buyerSpentMad(b));
        },

        buyerExhaustionPct(b) {
            return Math.min(100, Math.round(Number(b?.top_ligne?.exhaustion_pct ?? b?.budget_exhaustion_pct ?? 0)));
        },

        activeFilterCount() {
            let cnt = 0;
            if (this.radarFilters.winner.trim()) cnt++;
            if (this.radarFilters.buyer.trim()) cnt++;
            if (this.radarFilters.period && this.radarFilters.period !== 'all') cnt++;
            if (this.radarFilters.sourceType && this.radarFilters.sourceType !== 'bdc') cnt++;
            return cnt;
        },

        monthShortLabel(m) {
            const labels = ['Jan', 'Fév', 'Mar', 'Avr', 'Mai', 'Juin', 'Juil', 'Août', 'Sep', 'Oct', 'Nov', 'Déc'];
            return labels[Number(m) - 1] || String(m);
        },

        maxSeasonalityMad() {
            const dist = this.marketRadar.seasonality?.monthly_distribution || [];
            let maxVal = 1;
            for (const row of dist) {
                const v = Number(row.total_mad || row.monthly_mad || 0);
                if (v > maxVal) maxVal = v;
            }
            return maxVal;
        },

        async fetchMarketRadar() {
            if (this._radarAbortController) {
                try { this._radarAbortController.abort(); } catch (e) {}
            }
            const controller = new AbortController();
            this._radarAbortController = controller;
            const reqSeq = ++this._radarRequestSeq;
            const signal = controller.signal;

            this.loadingRadar = true;
            this.radarError = '';
            this.syncUrl();
            try {
                const sourceType = this.radarFilters.sourceType || 'bdc';
                const compParams = new URLSearchParams({
                    limit: '30',
                    page: '1',
                    source_type: sourceType,
                    sort_by: this.radarFilters.sortBy || 'amount',
                });
                const sectorParams = new URLSearchParams({ source_type: sourceType });
                const aoParams = new URLSearchParams({ limit: '50' });
                const buyerParams = new URLSearchParams({
                    alert: this.radarFilters.buyerAlert || 'all',
                    limit: '30',
                });

                if (this.radarFilters.keyword.trim()) {
                    const kw = this.radarFilters.keyword.trim();
                    compParams.set('keyword', kw);
                    sectorParams.set('keyword', kw);
                    aoParams.set('keyword', kw);
                    buyerParams.set('keyword', kw);
                }
                if (this.radarFilters.buyer.trim()) {
                    const bu = this.radarFilters.buyer.trim();
                    compParams.set('buyer', bu);
                    sectorParams.set('buyer', bu);
                    aoParams.set('buyer', bu);
                    buyerParams.set('buyer', bu);
                }
                if (this.radarFilters.winner.trim()) {
                    const wi = this.radarFilters.winner.trim();
                    compParams.set('winner', wi);
                    sectorParams.set('winner', wi);
                    aoParams.set('winner', wi);
                    buyerParams.set('winner', wi);
                }
                if (this.radarFilters.nature && this.radarFilters.nature !== 'all') {
                    compParams.set('nature', this.radarFilters.nature);
                    aoParams.set('nature', this.radarFilters.nature);
                    buyerParams.set('nature', this.radarFilters.nature);
                }

                const period = this.radarFilters.period;
                if (period === '3m') { compParams.set('months', '3'); sectorParams.set('months', '3'); aoParams.set('months', '3'); }
                else if (period === '6m') { compParams.set('months', '6'); sectorParams.set('months', '6'); aoParams.set('months', '6'); }
                else if (period === '12m') { compParams.set('months', '12'); sectorParams.set('months', '12'); aoParams.set('months', '12'); }
                else if (period === 'year_2026') {
                    compParams.set('year', '2026');
                    sectorParams.set('year', '2026');
                    aoParams.set('year', '2026');
                    buyerParams.set('year', '2026');
                }

                const requests = [
                    window.BergagAPI.get('/api/analytics/competitors?' + compParams.toString(), { signal }),
                    window.BergagAPI.get('/api/analytics/buyers?' + buyerParams.toString(), { signal }),
                    window.BergagAPI.get('/api/analytics/sector-overview?' + sectorParams.toString(), { signal }),
                    window.BergagAPI.get('/api/analytics/seasonality', { signal }),
                    window.BergagAPI.get('/api/admin/ingestion/awards/stats', { signal }),
                ];
                if (sourceType !== 'bdc') {
                    requests.push(window.BergagAPI.get('/api/analytics/ao-awards?' + aoParams.toString(), { signal }));
                }

                const responses = await Promise.all(requests);
                const [compRes, buyerRes, sectorRes, seasonRes, statsRes, aoRes] = responses;

                if (signal.aborted || reqSeq !== this._radarRequestSeq) return;

                const failed = [compRes, buyerRes].filter((r) => !r.ok);
                if (compRes.ok) this.marketRadar.competitors = await compRes.json();
                if (buyerRes.ok) this.marketRadar.buyers = await buyerRes.json();
                if (sectorRes && sectorRes.ok) {
                    this.marketRadar.sectorOverview = await sectorRes.json();
                }
                if (seasonRes && seasonRes.ok) {
                    this.marketRadar.seasonality = await seasonRes.json();
                }
                if (statsRes && statsRes.ok) this.awardsStats = await statsRes.json();
                if (sourceType !== 'bdc' && aoRes && aoRes.ok) {
                    const aoData = await aoRes.json();
                    this.marketRadar.aoAwards = Array.isArray(aoData.items) ? aoData.items : [];
                    this.marketRadar.aoAwardsTotalMad = Number(aoData.total_amount_mad || 0);
                } else {
                    this.marketRadar.aoAwards = [];
                    this.marketRadar.aoAwardsTotalMad = 0;
                }
                if (failed.length > 0) {
                    this.radarError = `Certaines données Radar n'ont pas pu être chargées (HTTP ${failed[0].status}).`;
                }
            } catch (e) {
                if (e && e.name === 'AbortError') return;
                this.radarError = 'Erreur réseau lors du chargement du Radar.';
                Alpine.store('app').showToast('Erreur chargement Radar.', 'error');
            } finally {
                if (reqSeq === this._radarRequestSeq) {
                    this.loadingRadar = false;
                }
            }
        },

        resetRadarFilters() {
            this.radarFilters = {
                winner: '',
                keyword: '',
                buyer: '',
                nature: 'all',
                period: 'all',
                buyerAlert: 'all',
                sourceType: 'bdc',
                sortBy: 'amount',
            };
            this.fetchMarketRadar();
        },

        async openCompetitorDossier(winnerName, yearOverride = undefined) {
            if (!winnerName) return;
            this.dossierOpen = true;
            this.competitorDossierLoading = true;
            this.selectedCompetitor = { winner_name: winnerName };
            this.competitorSourceFilter = 'all';
            if (yearOverride !== undefined) this.competitorYear = yearOverride;
            const qs = this.competitorYear ? `?year=${encodeURIComponent(this.competitorYear)}` : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/competitors/${encodeURIComponent(winnerName)}${qs}`);
                if (res.ok) {
                    this.selectedCompetitor = await res.json();
                } else {
                    this.selectedCompetitor = { winner_name: winnerName, found: false, recent_wins: [], years_available: [] };
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur ouverture dossier concurrent.', 'error');
            } finally {
                this.competitorDossierLoading = false;
            }
        },

        async openBuyerDossier(buyerName, yearOverride = undefined) {
            if (!buyerName) return;
            this.buyerDossierOpen = true;
            this.buyerDossierLoading = true;
            this.buyerExpandedLine = 0;
            if (yearOverride !== undefined) this.buyerDossierYear = yearOverride;
            const qs = (this.buyerDossierYear !== null && this.buyerDossierYear !== undefined)
                ? `?year=${encodeURIComponent(this.buyerDossierYear)}`
                : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(buyerName)}${qs}`);
                if (res.ok) {
                    this.selectedBuyer = await res.json();
                } else {
                    this.selectedBuyer = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [] };
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur ouverture dossier acheteur.', 'error');
            } finally {
                this.buyerDossierLoading = false;
            }
        },
    };
}
