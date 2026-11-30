/**
 * Page controller for /radar (Buyer Art. 91 Spend Velocity & Competitor Intelligence).
 */
function radarPage() {
    return {
        loadingRadar: false,
        awardsStats: null,
        marketRadar: {
            competitors: [],
            buyers: [],
            seasonality: [],
        },
        radarFilters: {
            winner: '',
            keyword: '',
            buyer: '',
            nature: 'all',
            period: 'all',
            buyerAlert: 'all',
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

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (!ok) return;

            const params = new URLSearchParams(window.location.search);
            if (params.get('winner')) this.radarFilters.winner = params.get('winner');
            if (params.get('keyword')) this.radarFilters.keyword = params.get('keyword');
            if (params.get('buyer')) this.radarFilters.buyer = params.get('buyer');
            if (params.get('nature')) this.radarFilters.nature = params.get('nature');

            await this.fetchMarketRadar();
        },

        syncUrl() {
            const params = new URLSearchParams();
            if (this.radarFilters.winner.trim()) params.set('winner', this.radarFilters.winner.trim());
            if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
            if (this.radarFilters.buyer.trim()) params.set('buyer', this.radarFilters.buyer.trim());
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
            const qs = params.toString();
            history.replaceState(null, '', qs ? `/radar?${qs}` : '/radar');
        },

        async fetchMarketRadar() {
            this.loadingRadar = true;
            this.syncUrl();
            try {
                const compParams = new URLSearchParams({ limit: '30', page: '1' });
                const buyerParams = new URLSearchParams({ alert: this.radarFilters.buyerAlert || 'all', limit: '30' });

                if (this.radarFilters.keyword.trim()) {
                    compParams.set('keyword', this.radarFilters.keyword.trim());
                    buyerParams.set('keyword', this.radarFilters.keyword.trim());
                }
                if (this.radarFilters.buyer.trim()) {
                    compParams.set('buyer', this.radarFilters.buyer.trim());
                    buyerParams.set('buyer', this.radarFilters.buyer.trim());
                }
                if (this.radarFilters.winner.trim()) {
                    compParams.set('winner', this.radarFilters.winner.trim());
                    buyerParams.set('winner', this.radarFilters.winner.trim());
                }
                if (this.radarFilters.nature && this.radarFilters.nature !== 'all') {
                    compParams.set('nature', this.radarFilters.nature);
                }

                const period = this.radarFilters.period;
                if (period === '3m') compParams.set('months', '3');
                else if (period === '6m') compParams.set('months', '6');
                else if (period === '12m') compParams.set('months', '12');
                else if (period === 'year_2026') {
                    compParams.set('year', '2026');
                    buyerParams.set('year', '2026');
                }

                const [compRes, buyerRes, statsRes] = await Promise.all([
                    window.BergagAPI.get('/api/analytics/competitors?' + compParams.toString()),
                    window.BergagAPI.get('/api/analytics/buyers?' + buyerParams.toString()),
                    window.BergagAPI.get('/api/admin/awards/stats'),
                ]);

                if (compRes.ok) this.marketRadar.competitors = await compRes.json();
                if (buyerRes.ok) this.marketRadar.buyers = await buyerRes.json();
                if (statsRes.ok) this.awardsStats = await statsRes.json();
            } catch (e) {
                console.error('Error fetching market radar:', e);
                Alpine.store('app').showToast('Erreur chargement Radar.', 'error');
            } finally {
                this.loadingRadar = false;
            }
        },

        resetRadarFilters() {
            this.radarFilters = { winner: '', keyword: '', buyer: '', nature: 'all', period: 'all', buyerAlert: 'all' };
            this.fetchMarketRadar();
        },

        async openCompetitorDossier(winnerName) {
            try {
                const res = await window.BergagAPI.get(`/api/analytics/competitors/${encodeURIComponent(winnerName)}`);
                if (res.ok) {
                    this.selectedCompetitor = await res.json();
                    this.dossierOpen = true;
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur ouverture dossier concurrent.', 'error');
            }
        },
    };
}
