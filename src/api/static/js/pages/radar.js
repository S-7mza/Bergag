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
            aoAwardsTotalCount: 0,
            aoAwardsPricedCount: 0,
            aoAwardsTotalMad: 0,
            aoAwardsTotalEstMad: 0,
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
                date_basis: 'award',
                q4_concentration_pct: 0,
                q4_awards_pct: 0,
                q4_normalized_count_pct: 0,
                q4_normalized_mad_pct: 0,
                avg_day_coverage_pct: 0,
                covered_months: 0,
                seasonality_insight: '',
            },
        },
        seasonalityMetric: 'mad',
        marketSectorMetric: 'mad',
        companyChartMetric: 'mad',
        buyerChartMetric: 'mad',
        _userPickedSort: false,
        _userPickedSeasonalityMetric: false,
        segmentationData: null,
        segmentationLoading: false,
        _segCacheKey: '',
        segSubTab: 'companies',
        segCompanyProfileFilter: 'all',
        segCompanyPriceFilter: 'all',
        segBuyerProfileFilter: 'all',
        segBuyerPriceFilter: 'all',
        segAnomalyFilter: 'all',
        segDevisMode: 'lock_3plus',
        segSearchQuery: '',
        seasonalityDateBasis: 'award',
        seasonalityYear: '',
        seasonalityLoading: false,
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
        natureTags: (() => {
            try {
                const el = typeof document !== 'undefined' ? document.getElementById('radar-sectors-data') : null;
                if (el && el.textContent) {
                    const parsed = JSON.parse(el.textContent);
                    if (Array.isArray(parsed) && parsed.length > 0) return parsed;
                }
            } catch (e) {}
            return [{ id: 'all', slug: 'all', label: 'Tous secteurs', short_label: 'Tous secteurs' }];
        })(),
        selectedCompetitor: null,
        dossierOpen: false,
        competitorDossierLoading: false,
        competitorYear: null,
        competitorSourceFilter: 'all',
        competitorNatureScope: 'all',
        compareCompetitor: null,
        compareLoading: false,
        compareTargetName: '',
        dataQuality: null,
        _dqCache: {},
        dataQualityOpen: false,
        activeDataTrust: null,
        methodologyOpen: false,
        catReqOpen: false,
        catReqSaving: false,
        catCandidates: [],
        catCandidatesLoading: false,
        catCandidatesMeta: { detected_action: '', macro_hint: '' },
        catRankFilter: '',
        expandedBdcLines: {},
        catReqForm: { award_id: '', reference: '', buyer_name: '', title: '', detail_snippet: '', line_items: [], line_items_total: 0, current_category: '', requested_category: '', note: '' },
        activeQuestionPreset: '',
        companySubTab: 'overview',
        companyWinSearch: '',
        companyNatureFilter: 'all',
        companyMonthFilter: null,
        companyAmountBandFilter: null,
        companyDevisBandFilter: null,
        companyDiscountBandFilter: null,
        previousRadarTab: 'competitors',
        companyQuery: '',
        companySuggestions: [],
        buyerSuggestions: [],
        companySuggestOpen: false,
        companySuggestLoading: false,
        _companySuggestTimer: null,
        selectedBuyer: null,
        buyerDossierOpen: false,
        buyerDossierLoading: false,
        buyerDossierYear: new Date().getFullYear(),
        buyerDashboardYear: 0,
        buyerSubTab: 'winners',
        buyerSectorFilter: 'all',
        buyerMonthFilter: null,
        buyerAmountBandFilter: null,
        buyerDevisBandFilter: null,
        buyerDiscountBandFilter: null,
        buyerAwardSearch: '',
        buyerExpandedLine: 0,
        awardModalOpen: false,
        awardModalLoading: false,
        awardModalData: null,
        radarPdfExporting: false,
        radarShareModalOpen: false,
        radarShareEntityType: 'company',
        radarShareEntityName: '',
        radarShareYear: null,
        radarShareExpiryHours: 168,
        radarSharePin: '',
        radarShareLabel: '',
        radarShareCreating: false,
        radarShareLoading: false,
        radarShareLinks: [],

        async init() {
            window.__bergagPullRefreshHandler = () => this.fetchMarketRadar();
            const ok = await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            if (!ok) return;

            if (this.natureTags.length <= 1) {
                try {
                    const secRes = await window.BergagAPI.get('/api/analytics/sectors');
                    if (secRes.ok) {
                        const secTags = await secRes.json();
                        if (Array.isArray(secTags) && secTags.length > 0) this.natureTags = secTags;
                    }
                } catch (e) {}
            }

            const params = new URLSearchParams(window.location.search);
            const deepCompetitor = (params.get('competitor') || params.get('company') || '').trim();
            const deepBuyer = (params.get('buyer_entity') || '').trim();
            if (params.get('winner')) this.radarFilters.winner = params.get('winner');
            if (params.get('keyword')) this.radarFilters.keyword = params.get('keyword');
            if (params.get('buyer')) this.radarFilters.buyer = params.get('buyer');
            if (params.get('nature')) {
                const rawNat = params.get('nature').trim();
                const foundTag = this.natureTags.find(
                    (t) => t.id === rawNat || t.slug === rawNat || t.id.toLowerCase() === rawNat.toLowerCase()
                );
                this.radarFilters.nature = foundTag ? foundTag.id : rawNat;
            }
            if (params.get('source_type')) this.radarFilters.sourceType = params.get('source_type');
            if (params.get('tab') && ['buyers', 'competitors', 'company', 'buyer', 'market', 'segments'].includes(params.get('tab'))) {
                this.mobileTab = params.get('tab');
            }

            const tasks = [this.fetchMarketRadar()];
            if (this.mobileTab === 'segments') {
                tasks.push(this.fetchSegmentation(true));
            }
            if (deepBuyer) {
                this.companyQuery = deepBuyer;
                tasks.push(this.openBuyerDashboard(deepBuyer, 0));
            } else if (deepCompetitor) {
                this.companyQuery = deepCompetitor;
                tasks.push(this.openCompetitorDossier(deepCompetitor, null));
            }
            await Promise.all(tasks);
        },

        syncUrl() {
            const params = new URLSearchParams();
            if (this.radarFilters.winner.trim()) params.set('winner', this.radarFilters.winner.trim());
            if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
            if (this.radarFilters.buyer.trim()) params.set('buyer', this.radarFilters.buyer.trim());
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
            if (this.radarFilters.sourceType && this.radarFilters.sourceType !== 'bdc') params.set('source_type', this.radarFilters.sourceType);
            if (this.selectedCompetitor?.winner_name && this.mobileTab === 'company') {
                params.set('competitor', this.selectedCompetitor.winner_name);
            }
            if (this.selectedBuyer?.buyer_name && this.mobileTab === 'buyer') {
                params.set('buyer_entity', this.selectedBuyer.buyer_name);
            }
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

        formatCompactCount(val) {
            const num = Number(val || 0);
            if (!isFinite(num) || num <= 0) return '0';
            if (num >= 1000000) return (num / 1000000).toFixed(1).replace(/\.0$/, '').replace('.', ',') + 'M';
            if (num >= 1000) return (num / 1000).toFixed(num >= 10000 ? 0 : 1).replace(/\.0$/, '').replace('.', ',') + 'k';
            return Math.round(num).toLocaleString('fr-FR');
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
            return cnt;
        },

        monthShortLabel(m) {
            const labels = ['Jan', 'Fév', 'Mar', 'Avr', 'Mai', 'Juin', 'Juil', 'Août', 'Sep', 'Oct', 'Nov', 'Déc'];
            return labels[Number(m) - 1] || String(m);
        },

        seasonalityRawValue(m) {
            if (!m) return 0;
            if (this.seasonalityMetric === 'count') return Number(m.awards_count || 0);
            if (this.seasonalityMetric === 'avg_ticket') return Number(m.avg_ticket_mad || 0);
            if (this.seasonalityMetric === 'daily_rate') return Number(m.awards_per_day || 0);
            return Number(m.total_mad || m.monthly_mad || 0);
        },

        maxSeasonalityMad() {
            const dist = this.marketRadar.seasonality?.monthly_distribution || [];
            let maxVal = 1;
            for (const row of dist) {
                const v = this.seasonalityRawValue(row);
                if (v > maxVal) maxVal = v;
            }
            return maxVal;
        },

        seasonalityMonthHasData(m) {
            return Number(m?.awards_count || 0) > 0 || Number(m?.total_mad || m?.monthly_mad || 0) > 0;
        },

        seasonalityBarHeight(m) {
            if (!this.seasonalityMonthHasData(m)) return 4;
            const val = this.seasonalityRawValue(m);
            const maxVal = this.maxSeasonalityMad();
            if (val <= 0 || maxVal <= 0) return 4;
            return Math.max(10, Math.round((val / maxVal) * 100));
        },

        seasonalitySubLabel(m) {
            if (!this.seasonalityMonthHasData(m)) return '';
            if (this.seasonalityMetric === 'count') return m.awards_count ? String(m.awards_count) : '';
            if (this.seasonalityMetric === 'daily_rate') {
                return m.awards_per_day ? (m.awards_per_day + '/j') : '';
            }
            if (this.seasonalityMetric === 'avg_ticket') {
                const avg = Number(m.avg_ticket_mad || 0);
                if (avg <= 0) return '';
                return avg >= 1000 ? Math.round(avg / 1000) + 'k' : String(Math.round(avg));
            }
            return m.avg_devis ? (m.avg_devis + 'd') : '';
        },

        seasonalityBarTooltip(m) {
            const lbl = this.monthShortLabel(m.month);
            const mad = this.formatCompactMad(m.total_mad || m.monthly_mad);
            const cnt = m.awards_count || 0;
            const avgT = this.formatCompactMad(m.avg_ticket_mad || 0);
            const rate = m.awards_per_day ? (m.awards_per_day + '/j') : '—';
            const cov = m.day_coverage_pct != null ? ('Couverture ' + m.day_coverage_pct + '% (' + (m.active_days || 0) + '/' + (m.days_in_month || 30) + 'j)') : '';
            const dev = (m.avg_devis || '—') + ' devis moy.';
            return `${lbl}: ${mad} · ${cnt} marchés · Moy: ${avgT} · Rythme: ${rate} · ${dev}${cov ? ' · ' + cov : ''}`;
        },

        seasonalityActiveMonthsCount() {
            const cov = this.marketRadar.seasonality?.covered_months;
            if (typeof cov === 'number') return cov;
            const dist = this.marketRadar.seasonality?.monthly_distribution || [];
            return dist.filter((m) => this.seasonalityMonthHasData(m)).length;
        },

        buildSeasonalityParams(sourceType) {
            const params = new URLSearchParams({
                source_type: sourceType || this.radarFilters.sourceType || 'bdc',
                date_basis: this.seasonalityDateBasis || 'award',
            });
            if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
            if (this.radarFilters.buyer.trim()) params.set('buyer', this.radarFilters.buyer.trim());
            if (this.radarFilters.winner.trim()) params.set('winner', this.radarFilters.winner.trim());
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
            if (this.seasonalityYear) {
                params.set('year', this.seasonalityYear);
            } else if (this.radarFilters.period === 'year_2026') {
                params.set('year', '2026');
            }
            return params;
        },

        async fetchSeasonalityOnly() {
            this.seasonalityLoading = true;
            try {
                const params = this.buildSeasonalityParams(this.radarFilters.sourceType || 'bdc');
                const res = await window.BergagAPI.get('/api/analytics/seasonality?' + params.toString());
                if (res && res.ok) {
                    this.marketRadar.seasonality = await res.json();
                }
            } catch (e) {
                console.warn('Seasonality refresh failed', e);
            } finally {
                this.seasonalityLoading = false;
            }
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
                const seasonParams = this.buildSeasonalityParams(sourceType);
                const aoParams = new URLSearchParams({ limit: '100' });
                const buyerParams = new URLSearchParams({
                    alert: this.radarFilters.buyerAlert || 'all',
                    source_type: sourceType,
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

                const needStats = this.awardsStats === null;
                const requests = [
                    window.BergagAPI.get('/api/analytics/competitors?' + compParams.toString(), { signal }),
                    window.BergagAPI.get('/api/analytics/buyers?' + buyerParams.toString(), { signal }),
                    window.BergagAPI.get('/api/analytics/sector-overview?' + sectorParams.toString(), { signal }),
                    window.BergagAPI.get('/api/analytics/seasonality?' + seasonParams.toString(), { signal }),
                    needStats ? window.BergagAPI.get('/api/admin/ingestion/awards/stats', { signal }) : Promise.resolve(null),
                ];
                if (sourceType !== 'bdc') {
                    requests.push(window.BergagAPI.get('/api/analytics/ao-awards?' + aoParams.toString(), { signal }));
                }

                const responses = await Promise.all(requests);
                const [compRes, buyerRes, sectorRes, seasonRes, statsRes, aoRes] = responses;

                if (signal.aborted || reqSeq !== this._radarRequestSeq) return;

                const failed = [compRes, buyerRes].filter((r) => r && !r.ok);
                if (compRes && compRes.ok) this.marketRadar.competitors = await compRes.json();
                if (buyerRes && buyerRes.ok) {
                    this.marketRadar.buyers = await buyerRes.json();
                } else {
                    this.marketRadar.buyers = [];
                }
                if (sectorRes && sectorRes.ok) {
                    const secData = await sectorRes.json();
                    this.marketRadar.sectorOverview = secData;
                    if (secData?.default_metric) {
                        this.marketSectorMetric = secData.default_metric;
                    }
                    if (Array.isArray(secData?.catalog) && secData.catalog.length > 0) {
                        this.natureTags = secData.catalog;
                    }
                }
                if (seasonRes && seasonRes.ok) {
                    const seasonData = await seasonRes.json();
                    this.marketRadar.seasonality = seasonData;
                    if (!this._userPickedSeasonalityMetric && seasonData?.default_metric) {
                        this.seasonalityMetric = seasonData.default_metric;
                    }
                }
                if (statsRes && statsRes.ok) this.awardsStats = await statsRes.json();
                this.fetchDataQuality(sourceType);
                if (this.mobileTab === 'segments') {
                    this.fetchSegmentation(true);
                }
                if (sourceType !== 'bdc' && aoRes && aoRes.ok) {
                    const aoData = await aoRes.json();
                    this.marketRadar.aoAwards = Array.isArray(aoData.items) ? aoData.items : [];
                    this.marketRadar.aoAwardsTotalCount = Number(aoData.total_count || this.marketRadar.aoAwards.length || 0);
                    this.marketRadar.aoAwardsPricedCount = Number(aoData.priced_count || 0);
                    this.marketRadar.aoAwardsTotalMad = Number(aoData.total_amount_mad || 0);
                    this.marketRadar.aoAwardsTotalEstMad = Number(aoData.total_estimation_mad || 0);
                } else {
                    this.marketRadar.aoAwards = [];
                    this.marketRadar.aoAwardsTotalCount = 0;
                    this.marketRadar.aoAwardsPricedCount = 0;
                    this.marketRadar.aoAwardsTotalMad = 0;
                    this.marketRadar.aoAwardsTotalEstMad = 0;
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

        async fetchDataQuality(sourceType = 'bdc') {
            const st = sourceType || 'bdc';
            if (this._dqCache[st]) {
                this.dataQuality = this._dqCache[st];
                return;
            }
            try {
                const res = await window.BergagAPI.get('/api/analytics/data-quality?source_type=' + encodeURIComponent(st));
                if (res.ok) {
                    const data = await res.json();
                    this._dqCache[st] = data;
                    this.dataQuality = data;
                    this.syncDataTrust(data);
                }
            } catch (e) {
                // Trust strip is informative only; never block the Radar.
            }
        },

        syncDataTrust(payload) {
            if (payload && typeof payload === 'object' && payload.data_trust) {
                this.activeDataTrust = payload.data_trust;
            }
        },

        formatTrustScopeLabel() {
            const st = String(this.activeDataTrust?.source_type || this.radarFilters?.sourceType || 'bdc').toLowerCase();
            if (st === 'ao') return 'AO seuls';
            if (st === 'all') return 'BDC + AO';
            return 'BDC seuls';
        },

        formatTrustDateBasis() {
            const db = String(this.activeDataTrust?.date_basis || (this.radarTab === 'seasonality' ? this.seasonalityDateBasis : 'award') || 'award').toLowerCase();
            return db === 'publication' ? 'Date publication AO' : 'Date attribution';
        },

        trustFindingTone(sev) {
            const s = String(sev || 'info').toLowerCase();
            if (s === 'high') return 'text-rose-200 border-rose-500/35 bg-rose-500/10';
            if (s === 'medium') return 'text-amber-200 border-amber-500/35 bg-amber-500/10';
            return 'text-slate-300 border-slate-700/80 bg-slate-900/70';
        },

        get filteredCatCandidates() {
            const list = this.catCandidates || [];
            const norm = (s) => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().trim();
            const q = norm(this.catRankFilter);
            if (!q) return list;
            return list.filter((c) => {
                const hay = norm(`${c.label || ''} ${c.code || ''} ${c.macro_category || ''} ${(c.matched_signals || []).join(' ')}`);
                return hay.includes(q);
            });
        },

        toggleBdcLines(key) {
            if (!key) return;
            this.expandedBdcLines = { ...this.expandedBdcLines, [key]: !this.expandedBdcLines[key] };
        },

        async openCatRequestModal(aw) {
            const curCode = (aw?.legal_nature_code && aw.legal_nature_code !== 'unresolved') ? String(aw.legal_nature_code) : '';
            this.catReqForm = {
                award_id: String(aw?.award_id || ''),
                reference: String(aw?.reference || ''),
                buyer_name: String(this.selectedBuyer?.buyer_name || ''),
                title: String(aw?.title || ''),
                detail_snippet: String(aw?.detail_snippet || ''),
                line_items: Array.isArray(aw?.line_items_preview) ? aw.line_items_preview : [],
                line_items_total: Number(aw?.line_items_total || 0),
                current_category: String(curCode || aw?.ligne_label || 'Autre / Divers'),
                requested_category: String(aw?.suggested_legal_nature || ''),
                note: '',
            };
            this.catRankFilter = '';
            this.catCandidates = [];
            this.catCandidatesMeta = { detected_action: '', macro_hint: '' };
            this.catCandidatesLoading = true;
            this.catReqOpen = true;
            try {
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/candidates', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        award_id: this.catReqForm.award_id,
                        title: this.catReqForm.title,
                        detail_snippet: this.catReqForm.detail_snippet,
                        current_code: curCode,
                    }),
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok && Array.isArray(data.candidates)) {
                    this.catCandidates = data.candidates;
                    this.catCandidatesMeta = {
                        detected_action: data.detected_action || '',
                        macro_hint: data.macro_hint || '',
                    };
                    if (!this.catReqForm.detail_snippet && data.detail_preview) {
                        this.catReqForm.detail_snippet = data.detail_preview;
                    }
                    if (Array.isArray(data.line_items_preview) && data.line_items_preview.length > 0) {
                        this.catReqForm.line_items = data.line_items_preview;
                        this.catReqForm.line_items_total = Number(data.line_items_total || data.line_items_preview.length);
                    }
                    if (!this.catReqForm.requested_category && data.candidates.length > 0 && data.candidates[0].score > 0) {
                        this.catReqForm.requested_category = data.candidates[0].code;
                    }
                }
            } catch (e) {
                // Keep manual fallback input functional even on transient network failure
            } finally {
                this.catCandidatesLoading = false;
            }
        },

        selectCatCandidate(cand) {
            if (!cand || !cand.code) return;
            this.catReqForm.requested_category = cand.code;
        },

        async submitCatRequest() {
            if (!this.catReqForm.title) return;
            this.catReqSaving = true;
            try {
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/requests', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(this.catReqForm),
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.catReqOpen = false;
                    if (window.Alpine?.store('app')?.showToast) {
                        window.Alpine.store('app').showToast('Demande consolidée pour révision IA dans /admin/profils.', 'success');
                    }
                } else if (window.Alpine?.store('app')?.showToast) {
                    window.Alpine.store('app').showToast(data.detail || 'Erreur envoi demande.', 'error');
                }
            } catch (e) {
                if (window.Alpine?.store('app')?.showToast) {
                    window.Alpine.store('app').showToast('Erreur réseau.', 'error');
                }
            } finally {
                this.catReqSaving = false;
            }
        },

        trustTone() {
            const s = Number(this.dataQuality?.trust_score || 0);
            if (s >= 85) return { cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35', label: 'Fiable' };
            if (s >= 65) return { cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35', label: 'À surveiller' };
            return { cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35', label: 'Peu fiable' };
        },

        resetRadarFilters() {
            this._userPickedSort = false;
            this._userPickedSeasonalityMetric = false;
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

        companyInitials(name) {
            const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
            if (!parts.length) return 'ST';
            if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
            return (parts[0][0] + parts[1][0]).toUpperCase();
        },

        companyStyleBadge(comp) {
            const style = comp?.competition_profile?.competitiveness_style || 'unknown';
            if (style === 'price_fighter') {
                return { icon: '⚔️', label: comp?.competition_profile?.style_label || 'Combatif Prix', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' };
            }
            if (style === 'captive_specialist') {
                return { icon: '🔒', label: comp?.competition_profile?.style_label || 'Ancrage Acheteur', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' };
            }
            if (style === 'balanced') {
                return { icon: '⚖️', label: comp?.competition_profile?.style_label || 'Équilibré', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' };
            }
            return { icon: '🏢', label: 'Société', cls: 'bg-slate-800 text-slate-300 border-slate-700' };
        },

        maxCompanyMonthlyMad() {
            const months = this.selectedCompetitor?.monthly_trend?.months || [];
            let maxVal = 1;
            for (const m of months) {
                const v = Number(m.total_mad || 0);
                if (v > maxVal) maxVal = v;
            }
            return maxVal;
        },

        maxCompanyMonthlyCount() {
            const months = this.selectedCompetitor?.monthly_trend?.months || [];
            let maxVal = 1;
            for (const m of months) {
                const v = Number(m.count || 0);
                if (v > maxVal) maxVal = v;
            }
            return maxVal;
        },

        companyMonthlyBarHeight(m) {
            const cnt = Number(m?.count || 0);
            if (cnt === 0) return 4;
            if (this.companyChartMetric === 'count' || !(Number(m?.total_mad || 0) > 0 && this.maxCompanyMonthlyMad() > 1)) {
                return Math.max(14, Math.round((cnt / this.maxCompanyMonthlyCount()) * 100));
            }
            return Math.max(12, Math.round((Number(m.total_mad || 0) / this.maxCompanyMonthlyMad()) * 100));
        },

        maxTicketBucketCount() {
            const buckets = this.selectedCompetitor?.ticket_distribution || [];
            let maxVal = 1;
            for (const b of buckets) {
                const v = Number(b.count || 0);
                if (v > maxVal) maxVal = v;
            }
            return maxVal;
        },

        _awardMonth(awardedAt) {
            const parts = String(awardedAt || '').split('/');
            if (parts.length !== 3) return null;
            const m = parseInt(parts[1], 10);
            return (m >= 1 && m <= 12) ? m : null;
        },

        _matchesAmountBand(amountTtc, bandLabel) {
            if (!bandLabel) return true;
            const amt = Number(amountTtc || 0);
            if (bandLabel === 'Montant non publié') return !(amt > 0);
            if (!(amt > 0)) return false;
            if (bandLabel === '< 50k DH') return amt < 50000;
            if (bandLabel === '50k–150k DH') return amt >= 50000 && amt < 150000;
            if (bandLabel === '150k–300k DH') return amt >= 150000 && amt < 300000;
            if (bandLabel === '300k–500k (Art. 91)') return amt >= 300000 && amt < 500000.01;
            if (bandLabel === '> 500k (AO)') return amt >= 500000.01;
            if (bandLabel === '≤ 500k DH') return amt < 500000.01;
            if (bandLabel === '500k–2M DH' || bandLabel === '500k–2M (AO)') return amt >= 500000.01 && amt < 2000000;
            if (bandLabel === '2M–5M DH') return amt >= 2000000 && amt < 5000000;
            if (bandLabel === '5M–15M DH') return amt >= 5000000 && amt < 15000000;
            if (bandLabel === '> 15M DH') return amt >= 15000000;
            if (bandLabel === '< 100k DH') return amt < 100000;
            if (bandLabel === '100k–300k DH') return amt >= 100000 && amt < 300000;
            if (bandLabel === '> 2M (AO)') return amt >= 2000000;
            return true;
        },

        _matchesDevisBand(devisCount, bandKey) {
            if (!bandKey) return true;
            const d = Number(devisCount);
            if (!Number.isFinite(d) || d <= 0) return false;
            if (bandKey === 'low') return d <= 2;
            if (bandKey === 'mid') return d >= 3 && d <= 4;
            if (bandKey === 'high') return d >= 5;
            return true;
        },

        devisBandLabel(bandKey) {
            if (bandKey === 'low') return '1–2 devis';
            if (bandKey === 'mid') return '3–4 devis';
            if (bandKey === 'high') return '5+ devis';
            return bandKey || '';
        },

        _matchesDiscountBand(discPct, bandKey) {
            if (!bandKey) return true;
            if (discPct === null || discPct === undefined) return false;
            const d = Number(discPct);
            if (!Number.isFinite(d)) return false;
            if (bandKey === 'deep') return d < -15;
            if (bandKey === 'tight') return d >= -15 && d < -5;
            if (bandKey === 'aligned') return d >= -5 && d <= 5;
            if (bandKey === 'over') return d > 5;
            return true;
        },

        discountBandLabel(bandKey) {
            if (bandKey === 'deep') return 'Décote > 15%';
            if (bandKey === 'tight') return '-15% à -5%';
            if (bandKey === 'aligned') return '-5% à +5%';
            if (bandKey === 'over') return '> Est. MO';
            return bandKey || '';
        },

        async setContractScope(scope) {
            const eff = ['bdc', 'ao', 'all'].includes(scope) ? scope : 'bdc';
            this.radarFilters.sourceType = eff;
            if (eff === 'ao' && ['ao_imminent', 'available'].includes(this.radarFilters.buyerAlert)) {
                this.radarFilters.buyerAlert = 'all';
            } else if (eff !== 'ao' && ['priced', 'open_ao'].includes(this.radarFilters.buyerAlert)) {
                this.radarFilters.buyerAlert = 'all';
            }
            if (!this._userPickedSort) {
                this.radarFilters.sortBy = eff === 'ao' ? 'wins' : 'amount';
            }
            this._userPickedSeasonalityMetric = false;
            this.companyAmountBandFilter = null;
            this.companyDevisBandFilter = null;
            this.companyDiscountBandFilter = null;
            this.buyerAmountBandFilter = null;
            this.buyerDevisBandFilter = null;
            this.buyerDiscountBandFilter = null;
            const tasks = [this.fetchMarketRadar()];
            if (this.mobileTab === 'company' && this.selectedCompetitor?.winner_name) {
                tasks.push(this.openCompetitorDossier(this.selectedCompetitor.winner_name));
            } else if (this.mobileTab === 'buyer' && this.selectedBuyer?.buyer_name) {
                tasks.push(this.openBuyerDashboard(this.selectedBuyer.buyer_name));
            } else {
                this.syncUrl();
            }
            await Promise.all(tasks);
        },

        toggleCompanyChartFilter(kind, value) {
            if (kind === 'month') {
                const m = Number(value);
                this.companyMonthFilter = this.companyMonthFilter === m ? null : m;
            } else if (kind === 'amount') {
                this.companyAmountBandFilter = this.companyAmountBandFilter === value ? null : value;
            } else if (kind === 'devis') {
                this.companyDevisBandFilter = this.companyDevisBandFilter === value ? null : value;
            } else if (kind === 'discount') {
                this.companyDiscountBandFilter = this.companyDiscountBandFilter === value ? null : value;
            }
            this.companySubTab = 'wins';
        },

        toggleBuyerChartFilter(kind, value) {
            if (kind === 'month') {
                const m = Number(value);
                this.buyerMonthFilter = this.buyerMonthFilter === m ? null : m;
            } else if (kind === 'amount') {
                this.buyerAmountBandFilter = this.buyerAmountBandFilter === value ? null : value;
            } else if (kind === 'devis') {
                this.buyerDevisBandFilter = this.buyerDevisBandFilter === value ? null : value;
            } else if (kind === 'discount') {
                this.buyerDiscountBandFilter = this.buyerDiscountBandFilter === value ? null : value;
            }
            this.buyerSubTab = 'contracts';
        },

        get filteredCompanyWins() {
            const wins = this.selectedCompetitor?.recent_wins || [];
            const src = this.competitorSourceFilter || 'all';
            const nat = this.companyNatureFilter || 'all';
            const mo = this.companyMonthFilter;
            const band = this.companyAmountBandFilter;
            const dBand = this.companyDevisBandFilter;
            const discBand = this.companyDiscountBandFilter;
            const q = String(this.companyWinSearch || '').trim().toLowerCase();
            return wins.filter((w) => {
                if (src !== 'all' && w.source_type !== src) return false;
                if (nat !== 'all' && w.nature !== nat) return false;
                if (mo && this._awardMonth(w.awarded_at) !== mo) return false;
                if (band && !this._matchesAmountBand(w.amount_ttc, band)) return false;
                if (dBand && !this._matchesDevisBand(w.devis_count, dBand)) return false;
                if (discBand && !this._matchesDiscountBand(w.discount_vs_est_pct, discBand)) return false;
                if (q) {
                    const hay = `${w.title || ''} ${w.buyer || ''} ${w.reference || ''} ${w.nature || ''}`.toLowerCase();
                    if (!hay.includes(q)) return false;
                }
                return true;
            });
        },

        async searchByKeyword() {
            if (this.mobileTab === 'company') {
                this.mobileTab = (this.previousRadarTab && this.previousRadarTab !== 'company') ? this.previousRadarTab : 'buyers';
            }
            await this.fetchMarketRadar();
        },

        scheduleCompanySearch() {
            clearTimeout(this._companySuggestTimer);
            const q = String(this.companyQuery || '').trim();
            if (q.length < 2) {
                this.companySuggestions = [];
                this.buyerSuggestions = [];
                this.companySuggestOpen = false;
                return;
            }
            this._companySuggestTimer = setTimeout(() => this.searchCompanies(false), 220);
        },

        async searchCompanies(openTopOnExact = true) {
            const q = String(this.companyQuery || '').trim();
            if (!q) {
                this.companySuggestions = [];
                this.buyerSuggestions = [];
                this.companySuggestOpen = false;
                if (openTopOnExact) {
                    const inp = typeof document !== 'undefined' ? document.getElementById('radar-company-search') : null;
                    if (inp) inp.focus();
                    Alpine.store('app').showToast("Saisissez le nom d'une société ou d'un acheteur public.", 'info');
                }
                return;
            }
            this.companySuggestLoading = true;
            try {
                const compParams = new URLSearchParams({
                    winner: q,
                    limit: '6',
                    page: '1',
                    source_type: 'all',
                    sort_by: 'amount',
                });
                const buyerParams = new URLSearchParams({ q, limit: '6' });
                const [compRes, buyerRes] = await Promise.all([
                    window.BergagAPI.get('/api/analytics/competitors?' + compParams.toString()),
                    window.BergagAPI.get('/api/analytics/buyers/search?' + buyerParams.toString()),
                ]);
                const compRows = compRes.ok ? await compRes.json() : [];
                const buyerRows = buyerRes.ok ? await buyerRes.json() : [];
                this.companySuggestions = Array.isArray(compRows) ? compRows : [];
                this.buyerSuggestions = Array.isArray(buyerRows) ? buyerRows : [];
                const totalHits = this.companySuggestions.length + this.buyerSuggestions.length;
                this.companySuggestOpen = totalHits > 0;

                if (openTopOnExact && totalHits > 0) {
                    const qLow = q.toLowerCase();
                    const exactComp = this.companySuggestions.find(
                        (r) => String(r.winner_name || '').trim().toLowerCase() === qLow
                    );
                    const exactBuyer = this.buyerSuggestions.find(
                        (b) => String(b.buyer_name || '').trim().toLowerCase() === qLow
                    );
                    if (exactBuyer && !exactComp) {
                        this.companySuggestOpen = false;
                        await this.openBuyerDashboard(exactBuyer.buyer_name, 0);
                    } else if (exactComp && !exactBuyer) {
                        this.companySuggestOpen = false;
                        await this.openCompetitorDossier(exactComp.winner_name, null);
                    } else if (totalHits === 1) {
                        this.companySuggestOpen = false;
                        if (this.buyerSuggestions.length === 1) {
                            await this.openBuyerDashboard(this.buyerSuggestions[0].buyer_name, 0);
                        } else {
                            await this.openCompetitorDossier(this.companySuggestions[0].winner_name, null);
                        }
                    } else {
                        this.companySuggestOpen = true;
                        Alpine.store('app').showToast('Sélectionnez un acheteur ou une société dans la liste.', 'info');
                    }
                } else if (openTopOnExact && totalHits === 0) {
                    Alpine.store('app').showToast('Aucune société ni acheteur trouvé pour « ' + q + ' ».', 'warning');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur recherche société / acheteur.', 'error');
            } finally {
                this.companySuggestLoading = false;
            }
        },

        backToRadarLists() {
            this.mobileTab = (this.previousRadarTab && !['company', 'buyer'].includes(this.previousRadarTab))
                ? this.previousRadarTab
                : 'buyers';
            this.syncUrl();
        },

        async openCompetitorDossier(winnerName, yearOverride = undefined, natureOverride = undefined) {
            if (!winnerName) return;
            const cleanName = String(winnerName).trim();
            const isDifferentCompany = (this.selectedCompetitor?.winner_name || '') !== cleanName;
            if (this.mobileTab !== 'company') {
                this.previousRadarTab = this.mobileTab || 'competitors';
            }
            this.buyerDossierOpen = false;
            this.dossierOpen = false;
            this.companySuggestOpen = false;
            this.companyQuery = cleanName;
            this.mobileTab = 'company';
            this.competitorDossierLoading = true;
            this.selectedCompetitor = { winner_name: cleanName };
            this.competitorSourceFilter = this.radarFilters.sourceType || 'all';
            this.companyNatureFilter = 'all';
            this.companyMonthFilter = null;
            this.companyAmountBandFilter = null;
            this.companyDevisBandFilter = null;
            this.companyDiscountBandFilter = null;
            this.companyWinSearch = '';
            this.companySubTab = 'overview';
            this.compareCompetitor = null;
            this.compareTargetName = '';
            if (yearOverride !== undefined) this.competitorYear = yearOverride;
            if (natureOverride !== undefined) {
                this.competitorNatureScope = natureOverride || 'all';
            } else if (isDifferentCompany) {
                this.competitorNatureScope = 'all';
            }
            this.syncUrl();

            const qsParams = new URLSearchParams();
            qsParams.set('source_type', this.radarFilters.sourceType || 'all');
            if (this.competitorYear !== null && this.competitorYear !== undefined) {
                qsParams.set('year', String(this.competitorYear));
            }
            if (this.competitorNatureScope && this.competitorNatureScope !== 'all') {
                qsParams.set('nature', this.competitorNatureScope);
            }
            const qs = qsParams.toString() ? `?${qsParams.toString()}` : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/competitors/${encodeURIComponent(cleanName)}${qs}`);
                if (res.ok) {
                    this.selectedCompetitor = await res.json();
                    this.companyChartMetric = this.selectedCompetitor?.default_metric || 'mad';
                } else {
                    this.selectedCompetitor = {
                        winner_name: cleanName,
                        found: false,
                        recent_wins: [],
                        years_available: [],
                        nature_breakdown: [],
                        top_client_buyers_detail: [],
                        before_sales_insights: [],
                    };
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur ouverture dashboard société.', 'error');
            } finally {
                this.competitorDossierLoading = false;
            }
        },

        async compareWithRival(rivalName) {
            const primary = String(this.selectedCompetitor?.winner_name || '').trim();
            const rival = String(rivalName || '').trim();
            if (!primary || !rival) return;
            if (this.compareTargetName === rival && this.compareCompetitor) {
                this.compareCompetitor = null;
                this.compareTargetName = '';
                return;
            }
            this.compareLoading = true;
            this.compareTargetName = rival;
            try {
                const qsParams = new URLSearchParams({
                    winner_a: primary,
                    winner_b: rival,
                });
                if (this.competitorYear !== null && this.competitorYear !== undefined) {
                    qsParams.set('year', String(this.competitorYear));
                }
                if (this.competitorNatureScope && this.competitorNatureScope !== 'all') {
                    qsParams.set('nature', this.competitorNatureScope);
                }
                const res = await window.BergagAPI.get(`/api/analytics/competitors-compare?${qsParams.toString()}`);
                if (res.ok) {
                    this.compareCompetitor = await res.json();
                } else {
                    Alpine.store('app').showToast('Comparaison indisponible pour ce rival.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur lors de la comparaison.', 'error');
            } finally {
                this.compareLoading = false;
            }
        },

        applyQuestionPreset(presetId) {
            this.activeQuestionPreset = presetId;
            if (presetId === 'top_buyers' || presetId === 'open_buyers') {
                this.mobileTab = 'buyers';
                this.radarFilters.buyerAlert = 'all';
            } else if (presetId === 'captive_buyers' || presetId === 'closing_ao') {
                this.mobileTab = 'buyers';
                this.radarFilters.buyerAlert = 'monopoly';
            } else if (presetId === 'price_winners') {
                this.mobileTab = 'competitors';
                this.radarFilters.sortBy = 'amount';
            } else if (presetId === 'sector_timing') {
                this.mobileTab = 'market';
            }
            this.fetchMarketRadar();
        },

        activeFiltersCount() {
            let n = 0;
            if ((this.radarFilters.keyword || '').trim()) n += 1;
            if ((this.radarFilters.buyer || '').trim()) n += 1;
            if ((this.radarFilters.winner || '').trim()) n += 1;
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') n += 1;
            if (this.radarFilters.period && this.radarFilters.period !== 'all') n += 1;
            return n;
        },

        sectorMonthlyShares(sec) {
            if (this.marketSectorMetric === 'count' && Array.isArray(sec?.monthly_count_shares) && sec.monthly_count_shares.length === 12) {
                return sec.monthly_count_shares;
            }
            return sec?.monthly_shares || [];
        },

        sectorMaxShare(sec) {
            const arr = this.sectorMonthlyShares(sec);
            let maxVal = 1;
            for (const v of arr) {
                const num = Number(v || 0);
                if (num > maxVal) maxVal = num;
            }
            return maxVal;
        },

        maxBuyerMonthlyMad() {
            const months = this.selectedBuyer?.monthly_trend?.months || this.selectedBuyer?.monthly_seasonality || [];
            let m = 1;
            for (const row of months) {
                const v = Number(row.total_mad || 0);
                if (v > m) m = v;
            }
            return m;
        },

        maxBuyerMonthlyCount() {
            const months = this.selectedBuyer?.monthly_trend?.months || this.selectedBuyer?.monthly_seasonality || [];
            let m = 1;
            for (const row of months) {
                const v = Number(row.count || 0);
                if (v > m) m = v;
            }
            return m;
        },

        buyerMonthlyBarHeight(row) {
            const cnt = Number(row?.count || 0);
            if (cnt === 0) return 4;
            if (this.buyerChartMetric === 'count' || !(Number(row?.total_mad || 0) > 0 && this.maxBuyerMonthlyMad() > 1)) {
                return Math.max(14, Math.round((cnt / this.maxBuyerMonthlyCount()) * 100));
            }
            return Math.max(12, Math.round((Number(row.total_mad || 0) / this.maxBuyerMonthlyMad()) * 100));
        },

        async openBuyerDashboard(buyerName, yearOverride = undefined) {
            if (!buyerName) return;
            const cleanName = String(buyerName).trim();
            if (this.mobileTab !== 'buyer') {
                this.previousRadarTab = this.mobileTab || 'buyers';
            }
            this.buyerDossierOpen = false;
            this.dossierOpen = false;
            this.companySuggestOpen = false;
            this.companyQuery = cleanName;
            this.mobileTab = 'buyer';
            this.buyerDossierLoading = true;
            this.buyerSubTab = 'winners';
            this.buyerSectorFilter = 'all';
            this.buyerMonthFilter = null;
            this.buyerAmountBandFilter = null;
            this.buyerDevisBandFilter = null;
            this.buyerDiscountBandFilter = null;
            this.buyerAwardSearch = '';
            this.buyerExpandedLine = 0;
            if (yearOverride !== undefined) this.buyerDashboardYear = yearOverride;
            this.selectedBuyer = { buyer_name: cleanName };
            this.syncUrl();
            const yr = this.buyerDashboardYear !== null && this.buyerDashboardYear !== undefined ? this.buyerDashboardYear : 0;
            const st = this.radarFilters.sourceType || 'all';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(cleanName)}?year=${encodeURIComponent(yr)}&source_type=${encodeURIComponent(st)}`);
                if (res.ok) {
                    this.selectedBuyer = await res.json();
                    this.buyerChartMetric = this.selectedBuyer?.default_metric || 'mad';
                } else {
                    this.selectedBuyer = { buyer_name: cleanName, found: false, lignes_budgetaires: [], ao_awards: [] };
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement dashboard acheteur.', 'error');
            } finally {
                this.buyerDossierLoading = false;
            }
        },

        get filteredBuyerAwards() {
            const list = this.selectedBuyer?.recent_awards || [];
            const sec = this.buyerSectorFilter;
            const mo = this.buyerMonthFilter;
            const band = this.buyerAmountBandFilter;
            const dBand = this.buyerDevisBandFilter;
            const discBand = this.buyerDiscountBandFilter;
            const q = String(this.buyerAwardSearch || '').trim().toLowerCase();
            return list.filter((w) => {
                if (sec && sec !== 'all' && w.ligne_label !== sec) return false;
                if (mo && this._awardMonth(w.awarded_at) !== mo) return false;
                if (band && !this._matchesAmountBand(w.amount_ttc, band)) return false;
                if (dBand && !this._matchesDevisBand(w.devis_count, dBand)) return false;
                if (discBand && !this._matchesDiscountBand(w.discount_vs_est_pct, discBand)) return false;
                if (q) {
                    const hay = `${w.title || ''} ${w.winner_name || ''} ${w.reference || ''}`.toLowerCase();
                    if (!hay.includes(q)) return false;
                }
                return true;
            });
        },

        maxBuyerTicketBucketCount() {
            const list = this.selectedBuyer?.ticket_distribution || [];
            let m = 1;
            for (const b of list) {
                const c = Number(b.count || 0);
                if (c > m) m = c;
            }
            return m;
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
                    this.buyerChartMetric = this.selectedBuyer?.default_metric || 'mad';
                } else {
                    this.selectedBuyer = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [] };
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur ouverture dossier acheteur.', 'error');
            } finally {
                this.buyerDossierLoading = false;
            }
        },

        async openAwardModal(awardId) {
            if (!awardId) return;
            this.awardModalOpen = true;
            this.awardModalLoading = true;
            this.awardModalData = null;
            try {
                const res = await window.BergagAPI.get(`/api/analytics/awards/${encodeURIComponent(awardId)}`);
                if (res.ok) {
                    this.awardModalData = await res.json();
                } else {
                    Alpine.store('app').showToast('Détail attribution introuvable.', 'warning');
                    this.awardModalOpen = false;
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement attribution.', 'error');
                this.awardModalOpen = false;
            } finally {
                this.awardModalLoading = false;
            }
        },

        async exportRadarPdf(entityType, entityName, year = null) {
            const name = String(entityName || '').trim();
            if (!name || this.radarPdfExporting) return;
            this.radarPdfExporting = true;
            try {
                Alpine.store('app').showToast('📄 Génération du PDF A4 en cours...', 'info');
                const params = new URLSearchParams({
                    entity_type: entityType,
                    name,
                    source_type: this.radarFilters.sourceType || 'all',
                });
                if (year && Number(year) > 0) params.set('year', String(year));
                const res = await window.BergagAPI.get('/api/analytics/export-pdf?' + params.toString());
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const blob = await res.blob();
                const cd = res.headers.get('Content-Disposition') || '';
                const mFn = cd.match(/filename="?([^";]+)"?/i);
                const filename = mFn ? mFn[1] : `Bergag_${entityType}.pdf`;
                const objUrl = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = objUrl;
                a.download = filename;
                document.body.appendChild(a);
                a.click();
                setTimeout(() => {
                    URL.revokeObjectURL(objUrl);
                    a.remove();
                }, 1500);
                Alpine.store('app').showToast(`✅ PDF téléchargé : ${filename}`, 'success');
            } catch (e) {
                Alpine.store('app').showToast('Erreur génération PDF.', 'error');
            } finally {
                this.radarPdfExporting = false;
            }
        },

        async openRadarShareModal(entityType, entityName, year = null) {
            const name = String(entityName || '').trim();
            if (!name) return;
            this.radarShareEntityType = entityType;
            this.radarShareEntityName = name;
            this.radarShareYear = (year && Number(year) > 0) ? Number(year) : null;
            this.radarSharePin = '';
            this.radarShareLabel = '';
            this.radarShareModalOpen = true;
            await this.fetchRadarShares();
        },

        async fetchRadarShares() {
            this.radarShareLoading = true;
            try {
                const params = new URLSearchParams({
                    entity_type: this.radarShareEntityType,
                    entity_name: this.radarShareEntityName,
                });
                const res = await window.BergagAPI.get('/api/analytics/shares?' + params.toString());
                this.radarShareLinks = res.ok ? await res.json() : [];
            } catch (e) {
                this.radarShareLinks = [];
            } finally {
                this.radarShareLoading = false;
            }
        },

        async createRadarShareLink() {
            if (!this.radarShareEntityName || this.radarShareCreating) return;
            this.radarShareCreating = true;
            try {
                const res = await window.BergagAPI.post('/api/analytics/shares', {
                    entity_type: this.radarShareEntityType,
                    entity_name: this.radarShareEntityName,
                    source_type: this.radarFilters.sourceType || 'all',
                    year: this.radarShareYear,
                    expires_hours: Number(this.radarShareExpiryHours || 168),
                    label: this.radarShareLabel.trim() || null,
                    pin: this.radarSharePin.trim() || null,
                });
                if (res.ok) {
                    const created = await res.json();
                    this.radarSharePin = '';
                    this.radarShareLabel = '';
                    await this.fetchRadarShares();
                    if (created.share_url) await this.copyRadarShareUrl(created.share_url);
                } else {
                    Alpine.store('app').showToast('Impossible de créer le lien.', 'error');
                }
            } finally {
                this.radarShareCreating = false;
            }
        },

        async revokeRadarShareLink(token) {
            if (!token) return;
            const res = await window.BergagAPI.delete(`/api/analytics/shares/${encodeURIComponent(token)}`);
            if (res.ok) {
                Alpine.store('app').showToast('Lien révoqué.', 'info');
                await this.fetchRadarShares();
            }
        },

        async copyRadarShareUrl(url) {
            try {
                await navigator.clipboard.writeText(url);
                Alpine.store('app').showToast('🔗 Lien de partage copié !', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Lien créé — copiez-le ci-dessous.', 'info');
            }
        },

        async openSegmentationTab() {
            this.mobileTab = 'segments';
            this.syncUrl();
            await this.fetchSegmentation(false);
        },

        async fetchSegmentation(force = false) {
            const params = new URLSearchParams({
                source_type: this.radarFilters.sourceType || 'all',
            });
            if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
            const period = this.radarFilters.period;
            if (period === '3m') params.set('months', '3');
            else if (period === '6m') params.set('months', '6');
            else if (period === '12m') params.set('months', '12');
            else if (period === 'year_2026') params.set('year', '2026');

            const key = params.toString();
            if (!force && this.segmentationData && this._segCacheKey === key) return;
            this.segmentationLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/analytics/segmentation?' + key);
                if (res && res.ok) {
                    this.segmentationData = await res.json();
                    this._segCacheKey = key;
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement segmentation.', 'error');
            } finally {
                this.segmentationLoading = false;
            }
        },

        get filteredSegCompanies() {
            const list = this.segmentationData?.company_segments?.items || [];
            const prof = this.segCompanyProfileFilter;
            const pz = this.segCompanyPriceFilter;
            const q = String(this.segSearchQuery || '').trim().toLowerCase();
            return list.filter((c) => {
                if (prof !== 'all' && c.profile_segment !== prof) return false;
                if (pz !== 'all' && c.price_zone !== pz) return false;
                if (q && !String(c.winner_name || '').toLowerCase().includes(q)) return false;
                return true;
            });
        },

        get filteredSegBuyers() {
            const list = this.segmentationData?.buyer_segments?.items || [];
            const prof = this.segBuyerProfileFilter;
            const pz = this.segBuyerPriceFilter;
            const q = String(this.segSearchQuery || '').trim().toLowerCase();
            return list.filter((b) => {
                if (prof !== 'all' && b.profile_segment !== prof) return false;
                if (pz !== 'all' && b.price_zone !== pz) return false;
                if (q && !String(b.buyer_name || '').toLowerCase().includes(q)) return false;
                return true;
            });
        },

        get filteredSegAnomalies() {
            const list = this.segmentationData?.integrity_anomalies?.items || [];
            const sig = this.segAnomalyFilter;
            const q = String(this.segSearchQuery || '').trim().toLowerCase();
            return list.filter((a) => {
                if (sig !== 'all' && !(a.anomaly_codes || []).includes(sig)) return false;
                if (q && !String(a.entity_name || '').toLowerCase().includes(q)) return false;
                return true;
            });
        },

        get filteredLowDevisDuos() {
            const list = this.segmentationData?.integrity_anomalies?.low_competition_duos || [];
            const mode = this.segDevisMode || 'lock_3plus';
            const q = String(this.segSearchQuery || '').trim().toLowerCase();
            return list.filter((d) => {
                const s1 = Number(d.single_devis_wins || 0);
                const s2 = Number(d.two_devis_wins || 0);
                const s3 = Number(d.three_devis_wins || 0);
                const low = Number(d.low_devis_wins || 0);
                const tot = Number(d.pair_wins || 0);
                if (mode === 'lock_3plus' && s1 < 3) return false;
                else if (mode === '1_devis_min2' && s1 < 2) return false;
                else if (mode === '1_devis_min1' && s1 < 1) return false;
                else if (mode === 'exact_1_1' && !(s1 === 1 && tot === 1)) return false;
                else if (mode === '2_devis' && s2 < 1) return false;
                else if (mode === '3_devis' && s3 < 1) return false;
                else if (mode === 'lte_3_devis' && low < 1) return false;
                if (q) {
                    const hay = `${d.buyer_name || ''} ${d.winner_name || ''} ${d.sector_label || ''}`.toLowerCase();
                    if (!hay.includes(q)) return false;
                }
                return true;
            });
        },

        segProfileBadge(code, isBuyer = false) {
            const map = isBuyer ? {
                locked_captive: { label: '🔒 Captif', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' },
                ao_imminent: { label: '⚠️ Art. 91', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' },
                open_competitive: { label: '🟢 Ouvert', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' },
                high_volume_ao: { label: '🏛️ AO', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
                standard: { label: '📋 Standard', cls: 'bg-slate-800 text-slate-300 border-slate-700' },
            } : {
                price_fighter: { label: '⚔️ Combatif Prix', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' },
                captive_specialist: { label: '🔒 Captif', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' },
                balanced: { label: '⚖️ Équilibré', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' },
                ao_specialist: { label: '🏛️ Spéc. AO', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
                unknown: { label: '📊 Partiel', cls: 'bg-slate-800 text-slate-300 border-slate-700' },
            };
            return map[code] || { label: code || '—', cls: 'bg-slate-800 text-slate-300 border-slate-700' };
        },

        segPriceZoneLabel(code) {
            const map = {
                micro: '< 50k DH',
                core_bdc: '50k–200k DH',
                high_bdc: '200k–500k DH',
                ao_large: '> 500k DH',
                unpriced: 'Montant N/P',
            };
            return map[code] || code || '—';
        },
    };
}
