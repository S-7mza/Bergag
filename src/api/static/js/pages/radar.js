/**
 * Page controller for /radar (Buyer Art. 91 Spend Velocity & Competitor Intelligence).
 */
function defaultRadarFiscalYear() {
    const y = new Date().getFullYear();
    // 2027 has just begun — default Acheteurs & Concurrents to full fiscal year 2026
    // while keeping 2027 selectable in period and dossier year chips.
    return y === 2027 ? 2026 : y;
}

function radarPage() {
    return {
        loadingRadar: false,
        loadingMarket: false,
        loadingBuyers: false,
        loadingActiveBuyers: false,
        loadingCompetitors: false,
        radarError: '',
        _radarAbortController: null,
        _radarRequestSeq: 0,
        _restoringHistory: false,
        _popstateBound: false,
        awardsStats: null,
        mobileTab: 'market',
        art91InfoOpen: false,
        showHeaderInfo: false,
        filtersOpen: false,
        sectorDropdownOpen: false,
        mobileSectorSheetOpen: false,
        mobileSearchMode: 'dossier',
        showScrollTop: false,
        showAllBuyersList: false,
        showAllCompetitorsList: false,
        oppLoading: false,
        oppGlanceMode: false,
        oppRefreshingBg: false,
        oppLoadingTarget: '',
        oppError: '',
        oppData: { meta: null, brief: [], niches: [], unclassified_clusters: [], data_gaps: [] },
        oppFilters: { type: 'bdc', mode: 'active', year: new Date().getFullYear(), window: 12, level: 'segment', scope: 'profile', profileId: '', q: '' },
        nicheActiveOffers: { meta: null, offers: [] },
        nicheActiveLoading: false,
        nicheActiveError: '',
        nicheActiveFilter: 'all',
        nicheActiveSort: 'deadline_asc',
        nicheActiveSearch: '',
        _nicheActiveCache: {},
        savingActiveOfferActionId: null,
        _oppAbortCtrl: null,
        _oppRequestSeq: 0,
        _oppCache: {},
        _oppDisplayedKey: '',
        _oppStepTimer: null,
        _oppShowDelayTimer: null,
        _oppHideTimer: null,
        _oppSyncBound: false,
        oppVisibleLimit: 8,
        oppProgress: {
            active: false,
            pct: 0,
            step: 0,
            total: 3,
            stepText: '',
            label: '',
            elapsedText: '',
        },
        availableProfiles: [],
        profilesLoading: false,
        profileSheetOpen: false,
        savingDefaultProfileId: '',
        oppShowAll: false,
        oppClustersOpen: false,
        selectedNiche: null,
        nicheSheetOpen: false,
        oppFilterSheetOpen: false,
        oppActiveTooltip: '',
        tappedSeasonMonth: null,
        tappedNicheMonth: null,
        viabilityInputs: { marginPct: 15, hoursPerBid: 2, hourlyCostMad: 250, _userEdited: false },
        followingNiches: {},
        marketRadar: {
            competitors: [],
            buyers: [],
            activeTargetBuyers: [],
            aoAwards: [],
            aoAwardsTotalCount: 0,
            aoAwardsPricedCount: 0,
            aoAwardsUnnamedCount: 0,
            aoAwardsTruncated: false,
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
            period: `year_${defaultRadarFiscalYear()}`,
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
        competitorYear: defaultRadarFiscalYear(),
        competitorAutoFallback: null,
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
        sectorSyncLoading: false,
        sectorSyncProgress: { status: 'idle', pct: 0, message: '', detail: '', elapsed: '0.0s', scanned: 0, total: 0 },
        _sectorSyncTimer: null,
        catReqOpen: false,
        catReqSaving: false,
        catCandidates: [],
        catCandidatesLoading: false,
        catCandidatesMeta: { detected_action: '', macro_hint: '' },
        catRankFilter: '',
        catReqIncludeLines: true,
        catReqLinesOpen: false,
        expandedBdcLines: {},
        catReqForm: { award_id: '', reference: '', buyer_name: '', title: '', detail_snippet: '', line_items: [], line_items_total: 0, current_category: '', requested_category: '', note: '' },
        activeQuestionPreset: '',
        companySubTab: 'overview',
        companyBuyerSearch: '',
        companyBuyerSort: 'total_mad',
        companyBuyerSortDir: 'desc',
        companyBuyersShowAll: false,
        companyWinSearch: '',
        companyWinSort: 'date',
        companyWinSortDir: 'desc',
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
        competitorsTotalCount: 0,
        competitorMainSectorOnly: false,
        competitorEntityMode: 'companies',
        expandedGroupementKeys: {},
        competitorsAllSectors: [],
        competitorsAllSectorsTotalCount: 0,
        competitorsAllSectorsLoading: false,
        showAllCompetitorsAllSectorsList: false,
        buyersTotalCount: 0,
        buyerMainSectorOnly: false,
        buyersAllSectors: [],
        buyersAllSectorsTotalCount: 0,
        buyersAllSectorsLoading: false,
        showAllBuyersAllSectorsList: false,
        splitMobileCol: 'sector',
        competitorsSearchError: '',
        buyersSearchError: '',
        competitorsLoadingInline: false,
        buyersLoadingInline: false,
        _liveSearchTimer: null,
        _liveSearchAbort: null,
        _liveSearchSeq: 0,
        _companySuggestTimer: null,
        _keywordSearchTimer: null,
        selectedBuyer: null,
        buyerDossierOpen: false,
        buyerDossierLoading: false,
        buyerDossierYear: defaultRadarFiscalYear(),
        buyerDashboardYear: defaultRadarFiscalYear(),
        buyerSubTab: 'winners',
        buyerOutcomeTab: 'awaiting',
        buyerSectorFilter: 'all',
        buyerMonthFilter: null,
        buyerAmountBandFilter: null,
        buyerDevisBandFilter: null,
        buyerDiscountBandFilter: null,
        buyerAwardSearch: '',
        buyerAwardSort: 'date',
        buyerAwardSortDir: 'desc',
        buyerExpandedLine: 0,
        awardModalOpen: false,
        awardModalLoading: false,
        awardModalData: null,
        awardModalLinesOpen: false,
        radarPdfExporting: false,
        radarShareModalOpen: false,
        radarShareEntityType: 'company',
        radarShareEntityName: '',
        radarShareYear: null,
        radarShareExpiryHours: 168,
        radarSharePin: '',
        radarShareLabel: '',
        radarShareAllowPeriodSwitch: false,
        radarShareIncludeArt91: true,
        radarShareIncludeActiveTenders: true,
        radarShareAllowPdf: true,
        radarShareCreating: false,
        radarShareLoading: false,
        radarShareLinks: [],
        _idleWarmTimer: null,
        _activeRadarLoadCount: 0,

        _beginActiveRadarLoad() {
            this._activeRadarLoadCount = Math.max(0, Number(this._activeRadarLoadCount || 0)) + 1;
            if (typeof window !== 'undefined') {
                window.__BERGAG_RADAR_ACTIVE_LOADING__ = true;
            }
        },

        _endActiveRadarLoad() {
            this._activeRadarLoadCount = Math.max(0, Number(this._activeRadarLoadCount || 0) - 1);
            if (typeof window !== 'undefined' && this._activeRadarLoadCount === 0) {
                window.__BERGAG_RADAR_ACTIVE_LOADING__ = false;
            }
        },

        _scheduleSecondaryTabWarm() {
            if (typeof window === 'undefined') return;
            if (this._idleWarmTimer) {
                clearTimeout(this._idleWarmTimer);
                this._idleWarmTimer = null;
            }
            const runWarm = () => {
                if (this._restoringHistory || this.oppLoading || this.loadingRadar || Number(this._activeRadarLoadCount || 0) > 0) {
                    return;
                }
                if (this.mobileTab === 'market') {
                    const mktKey = this._buildMarketLocalCacheKey();
                    const cachedMkt = this._getLocalMarketCache(mktKey);
                    const freshMkt = cachedMkt && cachedMkt.ts > 0 && (Date.now() - cachedMkt.ts) < 90000;
                    if (!freshMkt) {
                        this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: 'all' });
                    }
                } else if ((this.mobileTab === 'buyers' || this.mobileTab === 'competitors') && this.oppAllNiches().length === 0) {
                    this.fetchOpportunities({ target: this.oppFilters.level });
                }
            };
            this._idleWarmTimer = setTimeout(() => {
                if (typeof window.requestIdleCallback === 'function') {
                    window.requestIdleCallback(() => runWarm(), { timeout: 2500 });
                } else {
                    runWarm();
                }
            }, 900);
        },

        async init() {
            window.__bergagPullRefreshHandler = () => {
                if (this.mobileTab === 'market') return this.fetchOpportunities({ force: true });
                return this.fetchMarketRadar({ force: true, activeTabOnly: ['buyers', 'competitors'].includes(this.mobileTab) ? this.mobileTab : 'all' });
            };

            // Pre-auth instantaneous hydration from URL + localStorage before /api/auth/me roundtrip
            this._restoringHistory = true;
            let parsed = { deepBuyer: '', deepCompetitor: '', buyerYearVal: 0, compYearVal: null, compNatVal: 'all' };
            try {
                const preParams = new URLSearchParams(window.location.search);
                parsed = this._applyUrlParams(preParams);
                this.oppFilters.type = this.radarFilters.sourceType === 'ao' ? 'ao' : 'bdc';
                if (!this.oppFilters.profileId) {
                    const preSavedProf = window.BergagAPI?.getActiveProfile?.('') || 'all';
                    this.oppFilters.profileId = preSavedProf || 'all';
                    if (!preParams.get('scope') && this.oppFilters.profileId === 'all') {
                        this.oppFilters.scope = 'all';
                    }
                }
                const preExactCache = this._getLocalOppCache(this._buildOppCacheKey());
                if (preExactCache && Array.isArray(preExactCache.niches)) {
                    this._applyOppPayload(preExactCache, { persistLocal: false });
                } else {
                    const cachedRaw = localStorage.getItem('bergag_radar_opp_last_v2');
                    if (cachedRaw) {
                        const cachedOpp = JSON.parse(cachedRaw);
                        if (cachedOpp && Array.isArray(cachedOpp.niches) && cachedOpp.meta?.level === this.oppFilters.level) {
                            this.oppData = cachedOpp;
                            const firstRanked = cachedOpp.niches.find((n) => n.ranked);
                            if (firstRanked) this.selectedNiche = firstRanked;
                        }
                    }
                }
                const preMkt = this._getLocalMarketCache(this._buildMarketLocalCacheKey());
                if (preMkt && preMkt.data) {
                    this._applyMarketSnapshot(preMkt.data);
                }
            } catch (e) {}

            const ok = await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            if (!ok) {
                this._restoringHistory = false;
                return;
            }

            if (typeof window !== 'undefined' && !this._scrollBound) {
                this._scrollBound = true;
                window.addEventListener('scroll', () => {
                    const threshold = (window.innerHeight || 800) * 1.8;
                    this.showScrollTop = (window.scrollY || document.documentElement.scrollTop || 0) > threshold;
                }, { passive: true });
            }

            this._restoringHistory = true;
            this._beginActiveRadarLoad();
            try {
                const params = new URLSearchParams(window.location.search);
                parsed = this._applyUrlParams(params);
                this.oppFilters.type = this.radarFilters.sourceType === 'ao' ? 'ao' : 'bdc';
                if (!this.oppFilters.profileId) {
                    const savedProf = window.BergagAPI?.getActiveProfile?.('') || Alpine.store('app')?.currentUser?.default_profile || 'all';
                    this.oppFilters.profileId = savedProf || 'all';
                    if (!params.get('scope') && this.oppFilters.profileId === 'all') {
                        this.oppFilters.scope = 'all';
                    }
                }

                // Hydrate cached payload for the exact resolved filter key only (prevents mismatched tab flash)
                try {
                    const exactCache = this._getLocalOppCache(this._buildOppCacheKey());
                    if (exactCache && Array.isArray(exactCache.niches)) {
                        this._applyOppPayload(exactCache, { persistLocal: false });
                    } else if (this.oppData?.meta && (
                        this.oppData.meta.level !== this.oppFilters.level
                        || this.oppData.meta.type !== this.oppFilters.type
                        || this.oppData.meta.scope !== this.oppFilters.scope
                    )) {
                        this.oppData = { meta: null, brief: [], niches: [], unclassified_clusters: [], data_gaps: [] };
                        this.selectedNiche = null;
                    }
                } catch (e) {}

                // Never block active-tab first glance on sector tags or profiles metadata
                if (this.natureTags.length <= 1) {
                    window.BergagAPI.get('/api/analytics/sectors')
                        .then(async (secRes) => {
                            if (secRes && secRes.ok) {
                                const secTags = await secRes.json();
                                if (Array.isArray(secTags) && secTags.length > 0) this._setNatureTags(secTags);
                            }
                        })
                        .catch(() => {});
                }
                const profilePromise = this.loadAvailableProfiles().catch(() => {});

                const activeTasks = [];
                if (this.mobileTab === 'market') {
                    // Strict lazy load: fetch ONLY visible « Où jouer ? » tab first; Observatoire warms on idle
                    activeTasks.push(this.fetchOpportunities({ target: this.oppFilters.level }));
                } else if (this.mobileTab === 'buyers' || this.mobileTab === 'competitors') {
                    activeTasks.push(this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: this.mobileTab }));
                } else if (this.mobileTab === 'segments') {
                    activeTasks.push(this.fetchSegmentation(true));
                } else if (parsed.deepBuyer) {
                    this.companyQuery = parsed.deepBuyer;
                    activeTasks.push(this.openBuyerDashboard(parsed.deepBuyer, parsed.buyerYearVal, { preserveSubFilters: true }));
                } else if (parsed.deepCompetitor) {
                    this.companyQuery = parsed.deepCompetitor;
                    activeTasks.push(this.openCompetitorDossier(parsed.deepCompetitor, parsed.compYearVal, parsed.compNatVal, { preserveSubFilters: true }));
                } else {
                    activeTasks.push(this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: 'all' }));
                }
                await Promise.all([...activeTasks, profilePromise]);
            } finally {
                this._endActiveRadarLoad();
                this._restoringHistory = false;
                this._scheduleSecondaryTabWarm();
            }
            this.syncUrl('replace');

            if (!this._popstateBound && typeof window !== 'undefined') {
                this._popstateBound = true;
                window.addEventListener('popstate', () => this.handlePopState());
            }
        },

        _slugifyClean(val) {
            return String(val || '')
                .normalize('NFKD')
                .replace(/[\u0300-\u036f]/g, '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, '-')
                .replace(/^-+|-+$/g, '');
        },

        _radarSegmentSlug(code) {
            const map = {
                annexe4_trav_amenagement_entretien: 'amenagement-entretien-batiments',
                annexe4_trav_voirie_reseaux: 'entretien-voies-reseaux-ouvrages',
                annexe4_trav_vrd_eau_genie_civil: 'vrd-eau-assainissement-genie-civil',
                annexe4_trav_espaces_verts: 'espaces-verts-jardinage',
                annexe4_trav_equipements_techniques: 'installation-equipements-techniques',
                annexe4_fourn_bureau_papeterie: 'fournitures-bureau-imprimes',
                annexe4_fourn_it_logiciels: 'logiciels-progiciels',
                annexe4_fourn_it_materiel: 'materiel-it-datacenter',
                annexe4_fourn_mobilier: 'mobilier-bureau-equipement',
                annexe4_fourn_cuisine_electromenager: 'cuisine-electromenager-froid',
                annexe4_fourn_carburants: 'carburants-lubrifiants-pneus',
                annexe4_fourn_medicaments_reactifs: 'medicaments-medical-reactifs',
                annexe4_fourn_hygiene_desinfection: 'hygiene-nettoyage-desinfection',
                annexe4_fourn_materiaux_outillage: 'materiaux-outillage-quincaillerie',
                annexe4_fourn_equipements_techniques_industriels: 'equipements-hydrauliques-industriels',
                annexe4_fourn_habillement: 'habillement-tenues-sport',
                annexe4_fourn_pieces_auto: 'pieces-auto-engins',
                annexe4_fourn_denrees_alimentaires: 'denrees-alimentaires-fourrage',
                annexe4_fourn_vehicules_engins: 'vehicules-motocycles-engins',
                annexe4_serv_entretien_it: 'maintenance-it-logiciels',
                annexe4_serv_entretien_clim_elec: 'maintenance-clim-ascenseurs-technique',
                annexe4_serv_entretien_vehicules: 'entretien-reparation-vehicules',
                annexe4_serv_entretien_mobilier_bureau: 'entretien-mobilier-materiel-bureau',
                annexe4_serv_nettoyage_gardiennage: 'nettoyage-locaux-gardiennage',
                annexe4_serv_sante_analyses: 'prestations-medicales-analyses',
                annexe4_serv_etudes_conseil_formation: 'etudes-conseil-audit-formation',
                annexe4_serv_impression_evenementiel: 'impression-restauration-evenementiel',
                annexe4_serv_transport_courrier: 'transport-location-courrier',
            };
            return map[code] || this._slugifyClean(code);
        },

        _radarNatureToSlug(nat) {
            const raw = String(nat || '').trim();
            if (!raw || raw === 'all') return '';
            const found = (this.natureTags || []).find((t) => t.id === raw || t.slug === raw);
            const target = (found && (found.slug || found.id)) || raw;
            return String(target).toLowerCase().replace(/_/g, '-');
        },

        _resolveRadarNature(rawNat) {
            const val = String(rawNat || '').trim();
            if (!val || val.toLowerCase() === 'all' || val.toLowerCase() === 'tous') return 'all';
            const alt = val.toLowerCase().replace(/-/g, '_');
            const found = (this.natureTags || []).find(
                (t) => t.id === val || t.slug === val || t.id.toLowerCase() === val.toLowerCase() || t.id.toLowerCase() === alt || (t.slug && t.slug.toLowerCase() === val.toLowerCase())
            );
            return found ? found.id : (val.includes('-') && !val.includes(' ') ? alt : val);
        },

        _syncSectorSelects() {
            if (typeof this.$nextTick !== 'function') return;
            this.$nextTick(() => {
                if (typeof document === 'undefined') return;
                const val = this.radarFilters.nature || 'all';
                ['radar-buyer-sector', 'radar-competitor-sector'].forEach((id) => {
                    const el = document.getElementById(id);
                    if (el && el.value !== val) el.value = val;
                });
            });
        },

        _setNatureTags(tags) {
            if (!Array.isArray(tags) || tags.length === 0) return;
            this.natureTags = tags;
            const cur = this.radarFilters.nature;
            if (cur && cur !== 'all') {
                const resolved = this._resolveRadarNature(cur);
                if (resolved && resolved !== cur) {
                    this.radarFilters.nature = resolved;
                }
            }
            this._syncSectorSelects();
        },

        _buildRadarUrlParams() {
            const params = new URLSearchParams();
            const curYear = defaultRadarFiscalYear();
            const kw = (this.radarFilters.keyword || this.oppFilters?.q || '').trim();
            if (kw) params.set('q', kw);
            if ((this.radarFilters.winner || '').trim()) params.set('winner', this.radarFilters.winner.trim());
            if ((this.radarFilters.buyer || '').trim()) params.set('buyer', this.radarFilters.buyer.trim());
            if (this.mobileTab === 'buyers' || this.mobileTab === 'competitors') {
                const liveQ = String(this.companyQuery || '').trim();
                if (liveQ) {
                    if (this.mobileTab === 'buyers') params.set('buyer', liveQ);
                    else params.set('winner', liveQ);
                }
                if (this.radarFilters.period && this.radarFilters.period !== `year_${curYear}`) {
                    params.set('period', String(this.radarFilters.period));
                }
                const defSort = this.radarFilters.sourceType === 'ao' ? 'wins' : 'amount';
                if (this.radarFilters.sortBy && (this._userPickedSort || this.radarFilters.sortBy !== defSort)) {
                    params.set('sort_by', this.radarFilters.sortBy);
                }
                if (this.radarFilters.nature && this.radarFilters.nature !== 'all') {
                    if (this.mobileTab === 'buyers' && this.buyerMainSectorOnly) params.set('bm', '1');
                    if (this.mobileTab === 'competitors' && this.competitorMainSectorOnly) params.set('cm', '1');
                    if (this.mobileTab === 'competitors' && this.competitorEntityMode && this.competitorEntityMode !== 'companies') params.set('em', this.competitorEntityMode);
                }
            }
            if (this.radarFilters.buyerAlert && this.radarFilters.buyerAlert !== 'all') params.set('alert', this.radarFilters.buyerAlert);
            if (this.mobileTab === 'company' && this.selectedCompetitor?.winner_name) {
                if (this.competitorYear !== null && this.competitorYear !== undefined && this.competitorYear !== '') {
                    params.set('c_year', String(this.competitorYear));
                } else {
                    // Explicit 0 preserves "Tout l'historique" across reloads instead of reverting to current year
                    params.set('c_year', '0');
                }
                if (this.competitorNatureScope && this.competitorNatureScope !== 'all') {
                    params.set('c_nat', this.competitorNatureScope);
                }
                if (this.competitorSourceFilter && this.competitorSourceFilter !== 'all') {
                    params.set('c_src', this.competitorSourceFilter);
                }
                if (this.companyMonthFilter) params.set('c_mo', String(this.companyMonthFilter));
                if (this.companyAmountBandFilter) params.set('c_amt', this.companyAmountBandFilter);
                if (this.companyDevisBandFilter) params.set('c_dev', this.companyDevisBandFilter);
                if (this.companyDiscountBandFilter) params.set('c_disc', this.companyDiscountBandFilter);
            } else if (this.mobileTab === 'buyer' && this.selectedBuyer?.buyer_name) {
                const bYr = Number(this.buyerDashboardYear || 0);
                params.set('b_year', String(Number.isFinite(bYr) && bYr > 0 ? bYr : 0));
                if (this.radarFilters.sourceType && this.radarFilters.sourceType !== 'all') {
                    params.set('b_src', this.radarFilters.sourceType);
                }
                if (this.buyerSectorFilter && this.buyerSectorFilter !== 'all') {
                    params.set('b_sec', this.buyerSectorFilter);
                }
                if (this.buyerMonthFilter) params.set('b_mo', String(this.buyerMonthFilter));
                if (this.buyerAmountBandFilter) params.set('b_amt', this.buyerAmountBandFilter);
                if (this.buyerDevisBandFilter) params.set('b_dev', this.buyerDevisBandFilter);
                if (this.buyerDiscountBandFilter) params.set('b_disc', this.buyerDiscountBandFilter);
            }
            return params;
        },

        _buildRadarCleanPath() {
            const sourceType = this.radarFilters.sourceType || 'bdc';
            if (this.mobileTab === 'company' && this.selectedCompetitor?.winner_name) {
                let p = `/radar/concurrent/${encodeURIComponent(this.selectedCompetitor.winner_name)}`;
                if (this.companySubTab === 'wins') p += '/marches';
                else if (this.companySubTab === 'rivals') p += '/rivaux';
                return p;
            }
            if (this.mobileTab === 'buyer' && this.selectedBuyer?.buyer_name) {
                let p = `/radar/acheteur/${encodeURIComponent(this.selectedBuyer.buyer_name)}`;
                if (this.buyerSubTab === 'art91') p += '/art91';
                else if (this.buyerSubTab === 'contracts') p += '/contrats';
                return p;
            }
            let base = '/radar';
            if (sourceType && sourceType !== 'bdc') {
                base += `/${encodeURIComponent(sourceType)}`;
            }
            if (this.mobileTab === 'buyers') base += '/acheteurs';
            else if (this.mobileTab === 'competitors') base += '/concurrents';
            else if (this.mobileTab === 'segments') {
                base += '/segments';
                if (this.segSubTab === 'buyers') base += '/acheteurs';
                else if (this.segSubTab === 'anomalies') base += '/alertes';
            }
            const natSlug = this._radarNatureToSlug(this.radarFilters.nature);
            if (natSlug) {
                base += `/secteur/${encodeURIComponent(natSlug)}`;
            }
            return base;
        },

        _parseCleanRadarPath() {
            const out = {
                tab: '',
                sourceType: '',
                nature: '',
                deepBuyer: '',
                buyerSubTab: '',
                deepCompetitor: '',
                companySubTab: '',
                segSubTab: '',
            };
            const p = String(window.location.pathname || '').replace(/\/+$/, '');
            if (!p.startsWith('/radar')) return out;
            const rawRest = p.slice('/radar'.length);
            if (!rawRest || rawRest === '/') return out;
            const parts = rawRest.split('/').filter(Boolean);
            const dec = (x) => {
                try { return decodeURIComponent(x); } catch (e) { return x; }
            };

            const first = (parts[0] || '').toLowerCase();
            if (first === 'acheteur' && parts.length >= 2) {
                out.tab = 'buyer';
                const last = parts[parts.length - 1].toLowerCase();
                if (parts.length >= 3 && ['art91', 'contrats', 'contracts', 'winners'].includes(last)) {
                    out.buyerSubTab = (last === 'contrats' || last === 'contracts') ? 'contracts' : last;
                    out.deepBuyer = parts.slice(1, -1).map(dec).join('/');
                } else {
                    out.deepBuyer = parts.slice(1).map(dec).join('/');
                }
                return out;
            }
            if (first === 'concurrent' && parts.length >= 2) {
                out.tab = 'company';
                const last = parts[parts.length - 1].toLowerCase();
                if (parts.length >= 3 && ['marches', 'wins', 'rivaux', 'rivals', 'overview'].includes(last)) {
                    out.companySubTab = last === 'marches' ? 'wins' : (last === 'rivaux' ? 'rivals' : last);
                    out.deepCompetitor = parts.slice(1, -1).map(dec).join('/');
                } else {
                    out.deepCompetitor = parts.slice(1).map(dec).join('/');
                }
                return out;
            }

            let idx = 0;
            if (parts[idx] && ['bdc', 'ao', 'all'].includes(parts[idx].toLowerCase())) {
                out.sourceType = parts[idx].toLowerCase();
                idx += 1;
            }
            while (idx < parts.length) {
                const seg = parts[idx].toLowerCase();
                if (seg === 'acheteurs') {
                    out.tab = 'buyers';
                    idx += 1;
                } else if (seg === 'concurrents') {
                    out.tab = 'competitors';
                    idx += 1;
                } else if (seg === 'segments') {
                    out.tab = 'segments';
                    idx += 1;
                    const sub = (parts[idx] || '').toLowerCase();
                    if (['acheteurs', 'buyers', 'alertes', 'anomalies', 'companies'].includes(sub)) {
                        out.segSubTab = (sub === 'acheteurs' || sub === 'buyers') ? 'buyers' : (sub === 'alertes' || sub === 'anomalies' ? 'anomalies' : 'companies');
                        idx += 1;
                    }
                } else if (seg === 'secteur' && parts[idx + 1]) {
                    out.nature = dec(parts[idx + 1]);
                    idx += 2;
                } else {
                    idx += 1;
                }
            }
            return out;
        },

        _applyUrlParams(params) {
            const pp = this._parseCleanRadarPath();
            const qSrc = params.get('source_type') || params.get('b_src');
            const sourceType = ['bdc', 'ao', 'all'].includes(pp.sourceType)
                ? pp.sourceType
                : (['bdc', 'ao', 'all'].includes(qSrc) ? qSrc : 'bdc');
            this.radarFilters.winner = params.get('winner') || '';
            this.radarFilters.buyer = params.get('buyer') || '';
            const rawQ = params.get('q') || '';
            if (pp.tab === 'competitors') {
                this.companyQuery = rawQ || this.radarFilters.winner || '';
            } else if (pp.tab === 'buyers') {
                this.companyQuery = rawQ || this.radarFilters.buyer || '';
            } else {
                this.companyQuery = '';
            }
            this.radarFilters.keyword = params.get('keyword') || ((pp.tab === 'buyers' || pp.tab === 'competitors') ? '' : rawQ);
            this.oppFilters.q = this.radarFilters.keyword;
            const rawNat = (pp.nature || params.get('nature') || '').trim();
            this.radarFilters.nature = this._resolveRadarNature(rawNat);
            this.buyerMainSectorOnly = (this.radarFilters.nature !== 'all') && params.get('bm') === '1';
            this.competitorMainSectorOnly = (this.radarFilters.nature !== 'all') && params.get('cm') === '1';
            const emParam = String(params.get('em') || '').trim().toLowerCase();
            this.competitorEntityMode = (emParam === 'all' || emParam === 'consortia' || emParam === 'companies') ? emParam : 'companies';
            this._syncSectorSelects();
            const winRaw = Number(params.get('window') || 0);
            const periodRaw = params.get('period') || '';
            if ([6, 12, 24].includes(winRaw)) {
                this.oppFilters.window = winRaw;
                this.radarFilters.period = periodRaw || `${winRaw}m`;
            } else if (['6m', '12m', '24m'].includes(periodRaw)) {
                this.oppFilters.window = Number(periodRaw.replace('m', ''));
                this.radarFilters.period = periodRaw;
            } else {
                this.oppFilters.window = 12;
                this.radarFilters.period = periodRaw || `year_${defaultRadarFiscalYear()}`;
            }
            const lvlRaw = (params.get('level') || '').trim();
            this.oppFilters.level = ['segment', 'sector', 'category', 'region'].includes(lvlRaw) ? lvlRaw : 'segment';
            const scpRaw = (params.get('scope') || '').trim();
            this.oppFilters.scope = ['profile', 'all'].includes(scpRaw) ? scpRaw : 'profile';
            const profRaw = (params.get('profile') || '').trim();
            if (profRaw) this.oppFilters.profileId = profRaw;
            this.radarFilters.buyerAlert = params.get('alert') || 'all';
            this.radarFilters.sourceType = sourceType;
            const sortParam = params.get('sort_by');
            if (sortParam && ['amount', 'wins', 'avg_amount'].includes(sortParam)) {
                this.radarFilters.sortBy = sortParam;
                this._userPickedSort = true;
            } else {
                this.radarFilters.sortBy = sourceType === 'ao' ? 'wins' : 'amount';
                this._userPickedSort = false;
            }
            this.activeQuestionPreset = params.get('q_preset') || '';

            const deepCompetitor = (pp.deepCompetitor || params.get('competitor') || params.get('company') || '').trim();
            const deepBuyer = (pp.deepBuyer || params.get('buyer_entity') || '').trim();
            const rawTab = pp.tab || params.get('tab');
            const validTabs = ['buyers', 'competitors', 'company', 'buyer', 'market', 'segments'];
            if (rawTab && validTabs.includes(rawTab)) {
                this.mobileTab = rawTab;
            } else if (deepBuyer) {
                this.mobileTab = 'buyer';
            } else if (deepCompetitor) {
                this.mobileTab = 'company';
            } else {
                this.mobileTab = 'market';
            }

            // Restore Competitor 360 sub-filters (absent c_year defaults to default fiscal year; explicit 0 = all years)
            const currentCalYear = defaultRadarFiscalYear();
            const hasCompYear = params.has('c_year');
            const compYearRaw = params.get('c_year');
            let compYearVal = currentCalYear;
            if (hasCompYear) {
                const parsedC = Number(compYearRaw);
                if (compYearRaw === '0' || parsedC === 0) compYearVal = null;
                else if (Number.isFinite(parsedC) && parsedC >= 2020) compYearVal = parsedC;
            }
            const compNatVal = params.get('c_nat') || 'all';
            this.competitorYear = compYearVal;
            this.competitorNatureScope = compNatVal;
            this.competitorSourceFilter = ['all', 'bdc', 'ao'].includes(params.get('c_src')) ? params.get('c_src') : 'all';
            const rawCSub = pp.companySubTab || params.get('c_sub');
            this.companySubTab = ['overview', 'wins', 'rivals'].includes(rawCSub) ? rawCSub : 'overview';
            this.companyNatureFilter = params.get('c_nat_f') || 'all';
            const cMo = Number(params.get('c_mo') || 0);
            this.companyMonthFilter = cMo >= 1 && cMo <= 12 ? cMo : null;
            this.companyAmountBandFilter = params.get('c_amt') || null;
            this.companyDevisBandFilter = params.get('c_dev') || null;
            this.companyDiscountBandFilter = params.get('c_disc') || null;

            // Restore Buyer 360 sub-filters (absent b_year defaults to current year; explicit 0 = all years)
            const hasBuyerYear = params.has('b_year');
            const bYearRaw = Number(params.get('b_year') || 0);
            const buyerYearVal = hasBuyerYear
                ? (Number.isFinite(bYearRaw) && bYearRaw > 0 ? bYearRaw : 0)
                : currentCalYear;
            this.buyerDashboardYear = buyerYearVal;
            const rawBSub = pp.buyerSubTab || params.get('b_sub');
            this.buyerSubTab = ['winners', 'art91', 'contracts'].includes(rawBSub) ? rawBSub : 'winners';
            this.buyerSectorFilter = params.get('b_sec') || 'all';
            const bMo = Number(params.get('b_mo') || 0);
            this.buyerMonthFilter = bMo >= 1 && bMo <= 12 ? bMo : null;
            this.buyerAmountBandFilter = params.get('b_amt') || null;
            this.buyerDevisBandFilter = params.get('b_dev') || null;
            this.buyerDiscountBandFilter = params.get('b_disc') || null;

            // Restore Segmentation sub-tab
            const rawSSub = pp.segSubTab || params.get('s_sub');
            this.segSubTab = ['companies', 'buyers', 'anomalies'].includes(rawSSub) ? rawSSub : 'companies';

            return { deepBuyer, deepCompetitor, buyerYearVal, compYearVal, compNatVal };
        },

        _marketFilterKey() {
            return [
                this.radarFilters.winner || '',
                this.radarFilters.keyword || '',
                this.radarFilters.buyer || '',
                String(this.companyQuery || '').trim(),
                this.radarFilters.nature || 'all',
                this.buyerMainSectorOnly ? '1' : '0',
                this.competitorMainSectorOnly ? '1' : '0',
                this.competitorEntityMode || 'companies',
                this.radarFilters.period || 'all',
                this.radarFilters.buyerAlert || 'all',
                this.radarFilters.sourceType || 'bdc',
                this.radarFilters.sortBy || 'amount',
            ].join('|');
        },

        async handlePopState() {
            const prevMarketKey = this._marketFilterKey();
            const prevTab = this.mobileTab;
            const prevCompKey = `${this.selectedCompetitor?.winner_name || ''}|${this.competitorYear ?? ''}|${this.competitorNatureScope || 'all'}|${this.radarFilters.sourceType || 'bdc'}`;
            const prevBuyerKey = `${this.selectedBuyer?.buyer_name || ''}|${this.buyerDashboardYear ?? 0}|${this.radarFilters.sourceType || 'bdc'}`;
            const prevSegTabActive = this.mobileTab === 'segments';

            this._restoringHistory = true;
            try {
                const params = new URLSearchParams(window.location.search);
                const parsed = this._applyUrlParams(params);
                const nextMarketKey = this._marketFilterKey();
                const nextCompKey = `${parsed.deepCompetitor || ''}|${parsed.compYearVal ?? ''}|${parsed.compNatVal || 'all'}|${this.radarFilters.sourceType || 'bdc'}`;
                const nextBuyerKey = `${parsed.deepBuyer || ''}|${parsed.buyerYearVal ?? 0}|${this.radarFilters.sourceType || 'bdc'}`;

                if (nextMarketKey !== prevMarketKey || this.mobileTab !== prevTab) {
                    this.showAllBuyersList = false;
                    this.showAllCompetitorsList = false;
                    this.showAllBuyersAllSectorsList = false;
                    this.showAllCompetitorsAllSectorsList = false;
                }
                if (this.radarFilters.nature === 'all') {
                    this.buyersAllSectors = [];
                    this.buyersAllSectorsTotalCount = 0;
                    this.competitorsAllSectors = [];
                    this.competitorsAllSectorsTotalCount = 0;
                }

                const tasks = [];
                if (nextMarketKey !== prevMarketKey || ((this.mobileTab === 'buyers' || this.mobileTab === 'competitors') && this.mobileTab !== prevTab)) {
                    tasks.push(this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: this.mobileTab, force: true }));
                }
                if (this.mobileTab === 'segments' && (!this.segmentationData || !prevSegTabActive || nextMarketKey !== prevMarketKey)) {
                    tasks.push(this.fetchSegmentation(false));
                }
                if (this.mobileTab === 'buyer' && parsed.deepBuyer) {
                    if (nextBuyerKey !== prevBuyerKey || !this.selectedBuyer || this.selectedBuyer.buyer_name !== parsed.deepBuyer) {
                        this.companyQuery = parsed.deepBuyer;
                        tasks.push(this.openBuyerDashboard(parsed.deepBuyer, parsed.buyerYearVal, { preserveSubFilters: true }));
                    }
                } else if (this.mobileTab === 'company' && parsed.deepCompetitor) {
                    if (nextCompKey !== prevCompKey || !this.selectedCompetitor || this.selectedCompetitor.winner_name !== parsed.deepCompetitor) {
                        this.companyQuery = parsed.deepCompetitor;
                        tasks.push(this.openCompetitorDossier(parsed.deepCompetitor, parsed.compYearVal, parsed.compNatVal, { preserveSubFilters: true }));
                    }
                }
                if (tasks.length > 0) {
                    await Promise.all(tasks);
                }
            } finally {
                this._syncSectorSelects();
                this._restoringHistory = false;
            }
        },

        syncUrl(mode = 'push') {
            if (this._restoringHistory || typeof window === 'undefined' || !window.history) return;
            const path = this._buildRadarCleanPath();
            const qs = this._buildRadarUrlParams().toString();
            const nextUrl = qs ? `${path}?${qs}` : path;
            const currentUrl = `${window.location.pathname}${window.location.search}`;
            if (nextUrl === currentUrl) return;
            try {
                if (mode === 'replace') {
                    window.history.replaceState({ BergagRadar: true }, '', nextUrl);
                } else {
                    window.history.pushState({ BergagRadar: true }, '', nextUrl);
                }
                window.dispatchEvent(new CustomEvent('bergag:radar-context', {
                    detail: { page_ctx: nextUrl },
                }));
            } catch (e) {}
        },

        setMobileTab(tab) {
            const validTabs = ['buyers', 'competitors', 'company', 'buyer', 'market', 'segments'];
            if (!validTabs.includes(tab)) return;
            this.mobileTab = tab;
            this.syncUrl('push');
            if (tab === 'market' && this.oppAllNiches().length === 0 && !this.oppLoading) {
                this.fetchOpportunities({ target: this.oppFilters.level });
            } else if (tab === 'segments' && !this.segmentationData && !this.segmentationLoading) {
                this.fetchSegmentation(false);
            } else if (tab === 'buyers' && (!this.marketRadar.buyers || this.marketRadar.buyers.length === 0) && !this.loadingBuyers) {
                this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: 'buyers' });
            } else if (tab === 'competitors' && (!this.marketRadar.competitors || this.marketRadar.competitors.length === 0) && !this.loadingCompetitors) {
                this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: 'competitors' });
            }
        },

        setCompanySubTab(sub) {
            if (!['overview', 'wins', 'rivals'].includes(sub)) return;
            this.companySubTab = sub;
            this.syncUrl('push');
        },

        setBuyerSubTab(sub) {
            if (!['winners', 'art91', 'contracts'].includes(sub)) return;
            this.buyerSubTab = sub;
            this.syncUrl('push');
        },

        buyerOutcomeCounts() {
            const b = this.selectedBuyer || {};
            const aw = Array.isArray(b.awaiting_tenders) ? b.awaiting_tenders.length : 0;
            const outs = Array.isArray(b.outcome_tenders) ? b.outcome_tenders : [];
            let inf = 0;
            let ann = 0;
            let rep = 0;
            for (const item of outs) {
                const st = (item?.outcome_status || '').toLowerCase();
                if (st === 'infructueux') inf++;
                else if (st === 'annule') ann++;
                else if (st === 'replaced') rep++;
            }
            return { awaiting: aw, infructueux: inf, annule: ann, replaced: rep, total: aw + inf + ann + rep };
        },

        syncBuyerOutcomeTab() {
            const c = this.buyerOutcomeCounts();
            if (c.awaiting > 0) this.buyerOutcomeTab = 'awaiting';
            else if (c.annule > 0) this.buyerOutcomeTab = 'annule';
            else if (c.infructueux > 0) this.buyerOutcomeTab = 'infructueux';
            else if (c.replaced > 0) this.buyerOutcomeTab = 'replaced';
            else this.buyerOutcomeTab = 'all';
        },

        jumpToBuyerOutcomeTab(tab) {
            this.buyerOutcomeTab = tab || 'all';
            const el = document.getElementById('buyer-awaiting-tenders');
            if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        },

        buyerOutcomeItems(tab = null) {
            const active = tab || this.buyerOutcomeTab || 'awaiting';
            const b = this.selectedBuyer || {};
            const aw = (Array.isArray(b.awaiting_tenders) ? b.awaiting_tenders : []).map((x) => ({
                ...x,
                _kind: 'awaiting',
                outcome_status: 'awaiting',
                status_label: (x.aging_label || 'En attente') + (x.days_since_close != null ? ' · ' + x.days_since_close + 'j' : ''),
                date_label: x.deadline_at || '',
                reason: null,
                link_target_id: x.relaunched_by_portal_id || null,
                link_label: x.relaunched_by_portal_id ? 'Relance possible' : '',
            }));
            const outs = (Array.isArray(b.outcome_tenders) ? b.outcome_tenders : []).map((x) => ({
                ...x,
                _kind: x.outcome_status || 'infructueux',
                link_target_id: x.superseded_by_portal_id || null,
                link_label: x.outcome_status === 'replaced' ? 'Remplacé par' : 'Relancé',
            }));
            if (active === 'awaiting') return aw;
            if (active === 'all') return [...aw, ...outs];
            return outs.filter((x) => x._kind === active);
        },

        buyerOutcomeSourceLabel(src) {
            const s = (src || '').toLowerCase();
            if (s === 'tgr_extrait_pv') return 'Extrait PV';
            if (s === 'manual_pdf_verified') return 'PDF vérifié';
            if (s === 'jal_homepage_dedup' || s === 'jal_replaced') return 'Dédup TGR';
            if (s.startsWith('jal_')) return 'Avis JAL';
            return '';
        },

        setSegSubTab(sub, anomalyFilter = null) {
            if (!['companies', 'buyers', 'anomalies'].includes(sub)) return;
            this.segSubTab = sub;
            if (anomalyFilter !== null) {
                this.segAnomalyFilter = anomalyFilter;
            }
            this.syncUrl('push');
        },

        formatCompactMad(val) {
            if (val === null || val === undefined || val === '') return '—';
            const num = Number(val);
            if (!isFinite(num) || num <= 0) return '—';
            if (num >= 1000000) {
                const decimals = num >= 10000000 ? 1 : 2;
                return (num / 1000000).toFixed(decimals).replace(/\.0+$/, '').replace('.', ',') + ' M DH';
            }
            if (num >= 1000) {
                return Math.round(num / 1000).toLocaleString('fr-FR') + ' k DH';
            }
            return Math.round(num).toLocaleString('fr-FR') + ' DH';
        },

        formatPctFr(val, isFraction = true, withSign = false) {
            if (val === null || val === undefined || !isFinite(Number(val))) return '—';
            const pct = isFraction ? Number(val) * 100 : Number(val);
            const sign = withSign && pct > 0 ? '+' : '';
            return sign + pct.toFixed(1).replace(/\.0$/, '').replace('.', ',') + ' %';
        },

        formatCountFr(val) {
            if (val === null || val === undefined || !isFinite(Number(val))) return '—';
            return Math.round(Number(val)).toLocaleString('fr-FR');
        },

        scrollToTopSmooth() {
            if (typeof window !== 'undefined') {
                window.scrollTo({ top: 0, behavior: 'smooth' });
            }
        },

        verdictBadgeCls(verdict) {
            if (verdict === 'Prioriser') return 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40';
            if (verdict === 'Explorer') return 'bg-cyan-500/20 text-cyan-300 border-cyan-500/40';
            if (verdict === 'Surveiller') return 'bg-amber-500/20 text-amber-300 border-amber-500/40';
            if (verdict === 'À éviter') return 'bg-rose-500/20 text-rose-300 border-rose-500/40';
            return 'bg-slate-800 text-slate-400 border-slate-700';
        },

        briefChips(b) {
            if (!b) return [];
            if (Array.isArray(b.chips) && b.chips.length > 0) return b.chips;
            // Backfill chips client-side when displaying older cached Redis / SW snapshots
            const txt = String(b.text || '');
            const label = String(b.niche_label || '');
            const body = label && txt.startsWith(label) ? txt.slice(label.length).replace(/^\s*:\s*/, '') : txt;
            const firstSentence = (body.split(/\.\s+/)[0] || '').trim();
            if (!firstSentence) return [];
            const chips = [];
            for (const raw of firstSentence.split(/,\s+/)) {
                const seg = raw.trim().replace(/\.$/, '');
                if (!seg) continue;
                if (/urgent.*<72h/i.test(seg)) {
                    chips.push({ label: seg, tone: 'amber' });
                } else if (/volume estim[ée]/i.test(seg)) {
                    chips.push({ label: seg.replace(/volume estim[ée]\s+/i, 'Vol. est. '), tone: 'slate' });
                } else if (/devis typ/i.test(seg)) {
                    const q = parseInt(seg, 10) || 0;
                    chips.push({ label: seg, tone: q >= 10 ? 'rose' : (q >= 6 ? 'amber' : 'slate') });
                } else if (/%\s*vs\s*N-1/i.test(seg)) {
                    chips.push({ label: seg, tone: seg.startsWith('-') ? 'rose' : 'emerald' });
                } else if (seg.length <= 36) {
                    chips.push({ label: seg, tone: 'neutral' });
                }
            }
            return chips;
        },

        briefInsight(b) {
            if (!b) return '';
            if (b.insight) return b.insight;
            const txt = String(b.text || '');
            const label = String(b.niche_label || '');
            const body = label && txt.startsWith(label) ? txt.slice(label.length).replace(/^\s*:\s*/, '') : txt;
            const dotIdx = body.indexOf('. ');
            if (dotIdx === -1) return '';
            let rest = body.slice(dotIdx + 2).trim();
            // Drop redundant verdict sentence or duplicated open-offer count
            if (/^(Priorit[ée]|Verdict)\s*:/i.test(rest)) return '';
            rest = rest
                .replace(/\s*·\s*\d+\s+offre\(s\)\s+ouverte\(s\)/gi, '')
                .replace(/^Atouts\s*:\s*/i, '')
                .replace(/acheteur cl[ée]\s*:\s*([A-ZÀ-ÿ0-9 '\-]{8,})/g, (_, name) => {
                    const tc = name.toLowerCase().replace(/(^|[\s\-'])([a-zà-ÿ])/g, (m, p, c) => p + c.toUpperCase());
                    return 'Clé : ' + tc;
                })
                .replace(/\.$/, '')
                .trim();
            return rest;
        },

        briefMetricTone(m) {
            if (!m) return 'default';
            if (m.tone) return m.tone;
            const lbl = String(m.label || '').toLowerCase();
            const val = String(m.value || '').trim();
            const num = parseFloat(val.replace(/\s/g, '').replace(',', '.'));
            if (lbl.includes('croissance') && !isNaN(num)) return num >= 0 ? 'emerald' : 'rose';
            if (lbl.includes('score') && !isNaN(num)) return num >= 65 ? 'emerald' : (num >= 45 ? 'amber' : 'muted');
            if (lbl.includes('compat') && !isNaN(num)) return num >= 70 ? 'emerald' : (num >= 35 ? 'amber' : 'muted');
            if (lbl.includes('devis') && !isNaN(num)) return num >= 10 ? 'rose' : (num >= 6 ? 'amber' : 'muted');
            if (lbl.includes('captiv') && !isNaN(num)) return num >= 35 ? 'rose' : (num >= 20 ? 'amber' : 'muted');
            return 'default';
        },

        verdictDotColor(verdict) {
            if (verdict === 'Prioriser') return '#10b981';
            if (verdict === 'Explorer') return '#22d3ee';
            if (verdict === 'Surveiller') return '#f59e0b';
            if (verdict === 'À éviter') return '#f43f5e';
            return '#64748b';
        },

        confidenceBadgeCls(conf) {
            if (conf === 'Haute') return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35';
            if (conf === 'Moyenne') return 'bg-amber-500/15 text-amber-300 border-amber-500/35';
            return 'bg-slate-800 text-slate-400 border-slate-700';
        },

        timingBadgeCls(timing) {
            if (timing === 'Fenêtre ouverte') return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35';
            if (timing === 'Fenêtre en fermeture') return 'bg-amber-500/15 text-amber-300 border-amber-500/35';
            if (timing === 'Creux') return 'bg-slate-800 text-slate-300 border-slate-700';
            return 'bg-indigo-500/15 text-indigo-300 border-indigo-500/35';
        },

        async loadAvailableProfiles() {
            if (this.profilesLoading) return;
            const profCacheKey = window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey('bergag_radar_profiles_v1') : 'bergag_radar_profiles_v1';
            try {
                const cachedRaw = localStorage.getItem(profCacheKey);
                if (cachedRaw) {
                    const cached = JSON.parse(cachedRaw);
                    if (cached && Array.isArray(cached.profiles) && cached.profiles.length > 0) {
                        this.availableProfiles = cached.profiles;
                        if (Date.now() - Number(cached.ts || 0) < 300000) return;
                    }
                }
            } catch (e) {}
            this.profilesLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/profiles');
                if (res && res.ok) {
                    const list = await res.json();
                    if (Array.isArray(list)) {
                        this.availableProfiles = list;
                        try {
                            localStorage.setItem(profCacheKey, JSON.stringify({ ts: Date.now(), profiles: list }));
                        } catch (e) {}
                    }
                }
            } catch (e) {
            } finally {
                this.profilesLoading = false;
            }
        },

        profileIconHref(profileOrSlug) {
            if (window.BergagIcons) {
                if (typeof profileOrSlug === 'string') {
                    const found = (this.availableProfiles || []).find(
                        (p) => p.id === profileOrSlug || p.tenant_id === profileOrSlug
                    );
                    return window.BergagIcons.href(found || profileOrSlug);
                }
                return window.BergagIcons.href(profileOrSlug);
            }
            return '#i-globe';
        },

        getActiveProfileLabel() {
            const pid = (this.oppFilters?.profileId || '').trim();
            if (pid === 'all' || this.oppFilters?.scope === 'all') return 'Tous les secteurs';
            const found = (this.availableProfiles || []).find((p) => p.id === pid || p.tenant_id === pid);
            if (found && found.profile_name) return found.profile_name;
            if (this.oppData?.meta?.profile_name) return this.oppData.meta.profile_name;
            return pid || 'Mon profil';
        },

        isRadarActiveProfile(pid) {
            const cur = (this.oppFilters?.profileId || '').trim() || (this.oppData?.meta?.profile_id || 'all');
            return cur === pid;
        },

        isPrincipalProfile(pid) {
            const def = (Alpine.store('app')?.currentUser?.default_profile || '').trim();
            return Boolean(def && def === pid);
        },

        openProfileSheet() {
            if ((this.availableProfiles || []).length === 0) {
                this.loadAvailableProfiles();
            }
            this.profileSheetOpen = true;
        },

        async selectRadarProfile(profileId) {
            const nextPid = String(profileId || 'all').trim() || 'all';
            this.oppFilters.profileId = nextPid;
            this.oppFilters.scope = nextPid === 'all' ? 'all' : 'profile';
            this.sectorDropdownOpen = false;
            this.profileSheetOpen = false;
            try {
                window.BergagAPI?.setActiveProfile?.(nextPid);
            } catch (e) {}
            this.syncUrl('push');
            if (this.mobileTab === 'market') {
                await this.fetchOpportunities();
                this._scheduleSecondaryTabWarm();
            } else {
                const tabOnly = ['buyers', 'competitors'].includes(this.mobileTab) ? this.mobileTab : 'all';
                await Promise.all([
                    this.fetchOpportunities(),
                    this.fetchMarketRadar({ skipUrlSync: true, activeTabOnly: tabOnly }),
                ]);
            }
        },

        async setPrincipalProfile(profileId) {
            const cleanPid = String(profileId || '').trim();
            if (!cleanPid) return;
            this.savingDefaultProfileId = cleanPid;
            try {
                const res = await Alpine.store('app').setDefaultProfile(cleanPid);
                if (res && res.ok) {
                    await this.selectRadarProfile(res.default_profile || cleanPid);
                }
            } finally {
                this.savingDefaultProfileId = '';
            }
        },

        setRadarWindow(winMonths) {
            const w = [6, 12, 24].includes(Number(winMonths)) ? Number(winMonths) : 12;
            this.oppFilters.mode = 'rolling';
            this.oppFilters.window = w;
            this.radarFilters.period = `${w}m`;
        },

        oppAvailableYears() {
            const yrs = this.oppData?.meta?.available_years;
            if (Array.isArray(yrs) && yrs.length > 0) return yrs;
            const curY = new Date().getFullYear();
            return [curY, curY - 1];
        },

        oppModePeriodLabel() {
            const m = this.oppFilters?.mode || 'rolling';
            if (m === 'overall') return 'Situation globale';
            if (m === 'year') return `Année ${this.oppFilters?.year || new Date().getFullYear()}`;
            if (m === 'active') return 'Offres actives';
            return `${this.oppFilters?.window || 12} mois`;
        },

        async setOppMode(mode, year = null) {
            const clean = ['rolling', 'overall', 'year', 'active'].includes(mode) ? mode : 'rolling';
            this.oppFilters.mode = clean;
            if (clean === 'year') {
                const yrs = this.oppAvailableYears();
                this.oppFilters.year = Number(year) || this.oppFilters.year || yrs[0] || new Date().getFullYear();
            }
            await this.fetchOpportunities({ target: 'mode_' + clean });
        },

        async openNicheActiveMode(niche) {
            if (niche) this.selectedNiche = niche;
            this.oppFilters.mode = 'active';
            await this.fetchOpportunities({ target: 'mode_active' });
        },

        oppLevelLabel(lvl = null) {
            const val = lvl || this.oppFilters.level || 'segment';
            if (val === 'sector') return 'Secteurs';
            if (val === 'region') return 'Régions';
            if (val === 'category') return 'Catégories';
            return 'Segments';
        },

        oppScopeButtonLabel() {
            const pid = String(this.oppFilters.profileId || 'all').trim();
            if (!pid || pid === 'all') {
                return 'Tout le marché';
            }
            if (this.oppFilters.scope === 'all') return 'Tout le marché';
            if (this.oppFilters.level === 'region') return 'Mes régions';
            if (this.oppFilters.level === 'sector') return 'Mes secteurs';
            return 'Mes segments';
        },

        oppScopeHeaderSummary() {
            const lvl = this.oppLevelLabel();
            const pid = String(this.oppFilters.profileId || 'all').trim();
            if (!pid || pid === 'all' || this.oppFilters.scope === 'all') {
                return `${lvl} · Tout le marché`;
            }
            return `${lvl} · Mon profil`;
        },

        oppClassementSubtitle() {
            const lvl = this.oppLevelLabel();
            const pid = String(this.oppFilters.profileId || 'all').trim();
            const scopeTxt = (!pid || pid === 'all' || this.oppFilters.scope === 'all')
                ? `Tout le marché (${lvl})`
                : `${this.oppScopeButtonLabel()}`;
            return `${scopeTxt} · Touchez une ligne pour analyser`;
        },

        async setOppGranularity(level) {
            const clean = ['segment', 'sector', 'region', 'category'].includes(level) ? level : 'segment';
            if (this.oppFilters.level === clean && this.oppAllNiches().length > 0 && !this.oppLoading && !this.oppError) {
                return;
            }
            this.oppFilters.level = clean;
            await this.fetchOpportunities({ target: clean });
        },

        async toggleOppScope() {
            const pid = String(this.oppFilters.profileId || 'all').trim();
            if (!pid || pid === 'all') {
                this.openProfileSheet();
                Alpine.store('app')?.showToast?.('Sélectionnez d’abord un profil/secteur pour filtrer « Mes segments ».', 'info');
                return;
            }
            this.oppFilters.scope = (this.oppFilters.scope === 'profile' ? 'all' : 'profile');
            await this.fetchOpportunities({ target: 'scope' });
        },

        _buildOppCacheKey() {
            const f = this.oppFilters || {};
            return [
                f.type || 'bdc',
                f.mode || 'rolling',
                f.mode === 'year' ? String(f.year || new Date().getFullYear()) : 'd',
                String(f.window || 12),
                f.level || 'segment',
                f.scope || 'profile',
                String(f.profileId || 'all').trim() || 'all',
                String(f.q || '').trim().toLowerCase(),
            ].join('|');
        },

        _getLocalOppCache(key, withMeta = false) {
            try {
                const raw = localStorage.getItem('bergag_radar_opp_cache_v1');
                if (!raw) return null;
                const map = JSON.parse(raw);
                const entry = map && typeof map === 'object' ? map[key] : null;
                const knownEpoch = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                const staleEpoch = Boolean(knownEpoch && entry?.radarEpoch && entry.radarEpoch !== knownEpoch);
                if (staleEpoch && !withMeta) {
                    return null;
                }
                if (entry && entry.data && Array.isArray(entry.data.niches)) {
                    return withMeta ? { data: entry.data, ts: Number(entry.ts || 0), staleEpoch } : entry.data;
                }
            } catch (e) {}
            return null;
        },

        _buildMarketLocalCacheKey() {
            const qLive = String(this.companyQuery || '').trim().toLowerCase();
            return `${this._marketFilterKey()}|${this.seasonalityDateBasis || 'award'}|${this.seasonalityYear || ''}|sort:${this.radarFilters.sortBy || 'amount'}|bm:${this.buyerMainSectorOnly ? 1 : 0}|cm:${this.competitorMainSectorOnly ? 1 : 0}|em:${this.competitorEntityMode || 'companies'}|q:${qLive}`;
        },

        _getLocalMarketCache(key) {
            try {
                const storeKey = window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey('bergag_radar_market_cache_v1') : 'bergag_radar_market_cache_v1';
                const raw = localStorage.getItem(storeKey);
                if (!raw) return null;
                const map = JSON.parse(raw);
                const entry = map && typeof map === 'object' ? map[key] : null;
                const knownEpoch = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                if (knownEpoch && entry?.radarEpoch && entry.radarEpoch !== knownEpoch) {
                    return null;
                }
                if (entry && entry.data && typeof entry.data === 'object') {
                    return { data: entry.data, ts: Number(entry.ts || 0) };
                }
            } catch (e) {}
            return null;
        },

        _saveLocalMarketCache(key, data) {
            try {
                const storeKey = window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey('bergag_radar_market_cache_v1') : 'bergag_radar_market_cache_v1';
                let map = {};
                const raw = localStorage.getItem(storeKey);
                if (raw) {
                    const parsed = JSON.parse(raw);
                    if (parsed && typeof parsed === 'object') map = parsed;
                }
                const ep = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                map[key] = { ts: Date.now(), radarEpoch: ep, data };
                const entries = Object.entries(map).sort((a, b) => (b[1]?.ts || 0) - (a[1]?.ts || 0)).slice(0, 6);
                localStorage.setItem(storeKey, JSON.stringify(Object.fromEntries(entries)));
            } catch (e) {}
        },

        _applyMarketSnapshot(snap) {
            if (!snap || typeof snap !== 'object') return;
            if (Array.isArray(snap.competitors)) this.marketRadar.competitors = snap.competitors;
            if (Array.isArray(snap.buyers)) this.marketRadar.buyers = snap.buyers;
            if (snap.sectorOverview && typeof snap.sectorOverview === 'object') {
                this.marketRadar.sectorOverview = snap.sectorOverview;
                if (snap.sectorOverview.default_metric) this.marketSectorMetric = snap.sectorOverview.default_metric;
                if (Array.isArray(snap.sectorOverview.catalog) && snap.sectorOverview.catalog.length > 0) {
                    this._setNatureTags(snap.sectorOverview.catalog);
                }
            }
            if (snap.seasonality && typeof snap.seasonality === 'object') {
                this.marketRadar.seasonality = snap.seasonality;
                if (!this._userPickedSeasonalityMetric && snap.seasonality.default_metric) {
                    this.seasonalityMetric = snap.seasonality.default_metric;
                }
            }
            if (Array.isArray(snap.activeTargetBuyers)) {
                this.marketRadar.activeTargetBuyers = snap.activeTargetBuyers;
            }
            if (snap.dataQuality && typeof snap.dataQuality === 'object') {
                const st = snap.sourceType || this.radarFilters.sourceType || 'bdc';
                this._dqCache[st] = snap.dataQuality;
                this.dataQuality = snap.dataQuality;
                this.syncDataTrust(snap.dataQuality);
            }
        },

        _bindRadarSyncChannel() {
            if (this._oppSyncBound || typeof window === 'undefined') return;
            this._oppSyncBound = true;
            const onEvent = (d) => {
                if (!d || d.type !== 'BERGAG_RADAR_JOB_STATE' || d.status !== 'done' || !d.data) return;
                const activeKey = this._buildOppCacheKey();
                if (d.cacheKey !== activeKey) return;
                this._oppCache[activeKey] = { ts: Number(d.ts || Date.now()), data: d.data };
                this._oppDisplayedKey = activeKey;
                this.oppGlanceMode = false;
                this.oppRefreshingBg = false;
                this.oppLoading = false;
                this.oppLoadingTarget = '';
                this._applyOppPayload(d.data, { persistLocal: false });
                this._clearOppProgressTimers();
                this.oppProgress.active = false;
            };
            if (typeof BroadcastChannel !== 'undefined') {
                try {
                    const bc = new BroadcastChannel('bergag-radar-sync');
                    bc.onmessage = (ev) => onEvent(ev?.data);
                } catch (e) {}
            }
            if (navigator.serviceWorker) {
                try {
                    navigator.serviceWorker.addEventListener('message', (ev) => onEvent(ev?.data));
                } catch (e) {}
            }
        },

        _saveLocalOppCache(key, data) {
            try {
                const ep = String(data?.meta?.radar_epoch || window.BergagAPI?.getKnownRadarEpoch?.() || '');
                if (window.BergagPWA?.saveRadarCachedEntry) {
                    window.BergagPWA.saveRadarCachedEntry(key, data, ep);
                    return;
                }
                const compact = {
                    meta: { ...(data?.meta || {}), compact_local: true },
                    brief: Array.isArray(data?.brief) ? data.brief.slice(0, 3) : [],
                    niches: Array.isArray(data?.niches) ? data.niches.slice(0, 15).map((n) => ({
                        ...n,
                        monthly: [],
                        histogram: [],
                        regions: [],
                    })) : [],
                    unclassified_clusters: [],
                    data_gaps: [],
                };
                localStorage.setItem('bergag_radar_opp_last_v2', JSON.stringify(compact));
                let map = {};
                const raw = localStorage.getItem('bergag_radar_opp_cache_v1');
                if (raw) {
                    const parsed = JSON.parse(raw);
                    if (parsed && typeof parsed === 'object') map = parsed;
                }
                map[key] = { ts: Date.now(), radarEpoch: ep, data: compact };
                const entries = Object.entries(map).sort((a, b) => (b[1]?.ts || 0) - (a[1]?.ts || 0)).slice(0, 4);
                localStorage.setItem('bergag_radar_opp_cache_v1', JSON.stringify(Object.fromEntries(entries)));
            } catch (e) {}
        },

        _applyOppPayload(data, { persistLocal = true, cacheKey = '' } = {}) {
            if (!data || typeof data !== 'object') return;
            this.oppData = data;
            if (!this.oppFilters.profileId && data?.meta?.profile_id) {
                this.oppFilters.profileId = data.meta.profile_id;
            }
            if (!this.viabilityInputs._userEdited && data?.meta) {
                this.viabilityInputs.marginPct = Number(data.meta.margin_pct || 15);
                this.viabilityInputs.hoursPerBid = Number(data.meta.hours_per_bid || 2);
                this.viabilityInputs.hourlyCostMad = Number(data.meta.hourly_cost_mad || 250);
            }
            const niches = Array.isArray(data?.niches) ? data.niches : [];
            if (this.selectedNiche) {
                const refreshed = niches.find((n) => n.id === this.selectedNiche.id);
                this.selectedNiche = refreshed || niches.find((n) => n.ranked) || niches[0] || null;
            } else {
                this.selectedNiche = niches.find((n) => n.ranked) || niches[0] || null;
            }
            if (this.oppFilters?.mode === 'active' && this.selectedNiche?.id) {
                this.fetchNicheActiveOffers(this.selectedNiche);
            }
            if (persistLocal && cacheKey) {
                this._saveLocalOppCache(cacheKey, data);
            }
        },

        _clearOppProgressTimers() {
            if (this._oppStepTimer) {
                clearInterval(this._oppStepTimer);
                this._oppStepTimer = null;
            }
            if (this._oppShowDelayTimer) {
                clearTimeout(this._oppShowDelayTimer);
                this._oppShowDelayTimer = null;
            }
            if (this._oppHideTimer) {
                clearTimeout(this._oppHideTimer);
                this._oppHideTimer = null;
            }
        },

        _startOppProgress(targetLabel, silentRefresh = false, resumedStartedAt = null) {
            this._clearOppProgressTimers();
            const startedAt = Number(resumedStartedAt) > 0 ? Number(resumedStartedAt) : Date.now();
            const initialElapsed = Math.max(0, Date.now() - startedAt);
            const initialSec = (initialElapsed / 1000).toFixed(1) + 's';

            if (silentRefresh) {
                this.oppRefreshingBg = true;
                this.oppProgress = {
                    ...this.oppProgress,
                    active: false,
                    elapsedText: initialSec,
                };
                return startedAt;
            }

            const computeColdStep = (elapsedMs) => {
                if (elapsedMs < 450) {
                    return { step: 1, pct: 18, stepText: '1/3', label: `Étape 1/3 · Préparation (${targetLabel})…` };
                }
                if (elapsedMs >= 5000) {
                    return { step: 2, pct: 86, stepText: '2/3', label: `Étape 2/3 · Agrégation des acheteurs & attributaires (${targetLabel})…` };
                }
                if (elapsedMs >= 2000) {
                    return { step: 2, pct: 70, stepText: '2/3', label: `Étape 2/3 · Calcul des scores & devis sur l’historique (${targetLabel})…` };
                }
                return { step: 2, pct: 52, stepText: '2/3', label: `Étape 2/3 · Analyse ${targetLabel}…` };
            };

            const initState = computeColdStep(initialElapsed);
            const showNow = Boolean(resumedStartedAt && initialElapsed >= 350 && !this.oppGlanceMode && this.oppAllNiches().length === 0);
            this.oppProgress = {
                active: showNow,
                pct: initState.pct,
                step: initState.step,
                total: 3,
                stepText: initState.stepText,
                label: initState.label,
                elapsedText: initialSec,
            };

            if (!showNow) {
                this._oppShowDelayTimer = setTimeout(() => {
                    if (this.oppLoading && !this.oppGlanceMode && this.oppAllNiches().length === 0) {
                        this.oppProgress = { ...this.oppProgress, active: true };
                    }
                }, 350);
            }

            this._oppStepTimer = setInterval(() => {
                const elapsedMs = Math.max(0, Date.now() - startedAt);
                const elapsedSec = (elapsedMs / 1000).toFixed(1) + 's';
                if (this.oppGlanceMode) {
                    this.oppProgress = {
                        ...this.oppProgress,
                        active: false,
                        elapsedText: elapsedSec,
                    };
                    return;
                }
                const next = computeColdStep(elapsedMs);
                this.oppProgress = {
                    active: this.oppProgress.active,
                    pct: next.pct,
                    step: next.step,
                    total: 3,
                    stepText: next.stepText,
                    label: next.label,
                    elapsedText: elapsedSec,
                };
            }, 250);
            return startedAt;
        },

        _finishOppProgress({ ok = true, count = 0, fromCache = false, startedAt = Date.now(), errorMsg = '' } = {}) {
            const wasVisible = Boolean(this.oppProgress?.active);
            this._clearOppProgressTimers();
            this.oppRefreshingBg = false;
            const elapsedSec = ((Math.max(0, Date.now() - startedAt)) / 1000).toFixed(1) + 's';
            if (!ok) {
                this.oppProgress = {
                    active: true,
                    pct: 100,
                    step: 3,
                    total: 3,
                    stepText: 'Erreur',
                    label: errorMsg || 'Échec du chargement des niches.',
                    elapsedText: elapsedSec,
                };
                this._oppHideTimer = setTimeout(() => {
                    this.oppProgress.active = false;
                }, 2200);
                return;
            }
            if (fromCache || !wasVisible) {
                this.oppProgress = {
                    ...this.oppProgress,
                    active: false,
                    pct: 100,
                    step: 3,
                    total: 3,
                    stepText: fromCache ? 'Cache' : '3/3',
                    label: `Étape 3/3 · ${count} niche(s) à jour (${elapsedSec})`,
                    elapsedText: fromCache ? '' : elapsedSec,
                };
                return;
            }
            this.oppProgress = {
                active: true,
                pct: 100,
                step: 3,
                total: 3,
                stepText: '3/3',
                label: `Étape 3/3 · ${count} niche(s) à jour (${elapsedSec})`,
                elapsedText: elapsedSec,
            };
            this._oppHideTimer = setTimeout(() => {
                if (!this.oppLoading) {
                    this.oppProgress.active = false;
                }
            }, 700);
        },

        formatOppComputedAt() {
            const raw = this.oppData?.meta?.computed_at;
            if (!raw) return '';
            const dt = new Date(raw);
            if (isNaN(dt.getTime())) return '';
            try {
                const datePart = dt.toLocaleDateString('fr-FR', { timeZone: 'Africa/Casablanca', day: '2-digit', month: '2-digit' });
                const timePart = dt.toLocaleTimeString('fr-FR', { timeZone: 'Africa/Casablanca', hour: '2-digit', minute: '2-digit' });
                return `${datePart} à ${timePart}`;
            } catch (e) {
                return '';
            }
        },

        async fetchOpportunities(opts = {}) {
            this._bindRadarSyncChannel();
            const cacheKey = this._buildOppCacheKey();
            const target = opts.target || this.oppFilters.level || 'segment';
            const marketTag = (this.oppFilters.type || 'bdc').toUpperCase();
            const targetLabel = `${this.oppLevelLabel()} · ${marketTag}`;
            const nowMs = Date.now();
            const SOFT_TTL_MS = 20 * 60 * 1000;
            const knownEpoch = window.BergagAPI?.getKnownRadarEpoch?.() || '';
            const memEntry = this._oppCache[cacheKey];
            const memFresh = memEntry && (nowMs - memEntry.ts) < SOFT_TTL_MS;

            if (memFresh && !opts.force) {
                if (this._oppAbortCtrl) {
                    try { this._oppAbortCtrl.abort(); } catch (e) {}
                    this._oppAbortCtrl = null;
                }
                this._oppRequestSeq += 1;
                this.oppLoading = false;
                this.oppGlanceMode = false;
                this.oppRefreshingBg = false;
                this.oppLoadingTarget = '';
                this.oppError = '';
                this._oppDisplayedKey = cacheKey;
                this._clearOppProgressTimers();
                this.oppProgress.active = false;
                this._applyOppPayload(memEntry.data, { persistLocal: false });
                return;
            }

            // Check CacheStorage (>50MB, full payload) first, then compact localStorage fallback
            let cachedMeta = null;
            if (!opts.force) {
                if (window.BergagPWA?.getRadarCachedEntry) {
                    cachedMeta = await window.BergagPWA.getRadarCachedEntry(cacheKey, knownEpoch).catch(() => null);
                }
                if (!cachedMeta) {
                    cachedMeta = this._getLocalOppCache(cacheKey, true);
                }
            }
            const localEntry = cachedMeta?.data || null;
            const isLocalWarmingPoisoned = Boolean(
                localEntry &&
                (localEntry?.meta?.warming || (localEntry?.meta?.stale && localEntry?.meta?.refreshing && (!Array.isArray(localEntry.niches) || localEntry.niches.length === 0)))
            );
            const isCompactOnly = Boolean(localEntry?.meta?.compact_local);
            const isStaleEpoch = Boolean(cachedMeta?.staleEpoch);
            let silentRefresh = false;
            if (localEntry && Array.isArray(localEntry.niches) && !isLocalWarmingPoisoned) {
                this._applyOppPayload(localEntry, { persistLocal: false });
                this._oppDisplayedKey = cacheKey;
                if (!isCompactOnly && !isStaleEpoch && cachedMeta.ts > 0 && (nowMs - cachedMeta.ts) < SOFT_TTL_MS) {
                    this._oppCache[cacheKey] = { ts: cachedMeta.ts, data: localEntry };
                    this.oppLoading = false;
                    this.oppGlanceMode = false;
                    this.oppRefreshingBg = false;
                    this.oppLoadingTarget = '';
                    this.oppError = '';
                    this._clearOppProgressTimers();
                    this.oppProgress.active = false;
                    return;
                }
                // Keep previous view visible with timestamp while refreshing in the background
                this.oppRefreshingBg = true;
                silentRefresh = !opts.force;
            }

            // Check if a Service Worker / cross-page job is already running or completed for this cacheKey
            let resumedStartedAt = null;
            if (!opts.force && window.BergagPWA?.queryRadarJobStatus) {
                const jobSt = await window.BergagPWA.queryRadarJobStatus(cacheKey, knownEpoch).catch(() => null);
                if (jobSt && jobSt.status === 'cached' && jobSt.data && Array.isArray(jobSt.data.niches) && !jobSt.data?.meta?.warming) {
                    const age = nowMs - Number(jobSt.ts || 0);
                    this._oppCache[cacheKey] = { ts: Number(jobSt.ts || nowMs), data: jobSt.data };
                    this._oppDisplayedKey = cacheKey;
                    this._applyOppPayload(jobSt.data, { persistLocal: false });
                    if (age < SOFT_TTL_MS) {
                        this.oppLoading = false;
                        this.oppGlanceMode = false;
                        this.oppRefreshingBg = false;
                        this.oppLoadingTarget = '';
                        this.oppError = '';
                        this._clearOppProgressTimers();
                        this.oppProgress.active = false;
                        return;
                    }
                    silentRefresh = true;
                } else if (jobSt && jobSt.status === 'running' && jobSt.startedAt) {
                    resumedStartedAt = Number(jobSt.startedAt);
                }
            }

            if (this._oppAbortCtrl) {
                try { this._oppAbortCtrl.abort(); } catch (e) {}
            }
            const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
            this._oppAbortCtrl = ctrl;
            const seq = ++this._oppRequestSeq;
            this.oppVisibleLimit = 8;

            this.oppLoading = !silentRefresh;
            this.oppGlanceMode = false;
            this.oppLoadingTarget = !silentRefresh ? target : '';
            this.oppError = '';
            const startedAt = this._startOppProgress(targetLabel, silentRefresh, resumedStartedAt);
            if (!silentRefresh) this._beginActiveRadarLoad();

            try {
                const params = new URLSearchParams({
                    type: this.oppFilters.type || 'bdc',
                    mode: this.oppFilters.mode || 'rolling',
                    window: String(this.oppFilters.window || 12),
                    level: this.oppFilters.level || 'segment',
                    scope: this.oppFilters.scope || 'profile',
                });
                if (this.oppFilters.mode === 'year' && this.oppFilters.year) {
                    params.set('year', String(this.oppFilters.year));
                }
                if ((this.oppFilters.profileId || '').trim()) {
                    params.set('profile_id', this.oppFilters.profileId.trim());
                }
                if ((this.oppFilters.q || '').trim()) {
                    params.set('q', this.oppFilters.q.trim());
                }
                const reqOpts = ctrl ? { signal: ctrl.signal } : {};
                let fullResolved = false;

                // Always fire 1st-glance instant snapshot when no cards for THIS filter key are displayed yet
                if (!silentRefresh && (this.oppAllNiches().length === 0 || this._oppDisplayedKey !== cacheKey) && ['rolling', 'overall', 'year', 'active'].includes(this.oppFilters.mode || 'rolling')) {
                    const glanceParams = new URLSearchParams({
                        type: this.oppFilters.type || 'bdc',
                        mode: this.oppFilters.mode || 'rolling',
                        window: String(this.oppFilters.window || 12),
                        level: this.oppFilters.level || 'segment',
                        scope: this.oppFilters.scope || 'profile',
                        limit: '15',
                    });
                    if ((this.oppFilters.profileId || '').trim()) {
                        glanceParams.set('profile_id', this.oppFilters.profileId.trim());
                    }
                    window.BergagAPI.get('/api/radar/opportunities/glance?' + glanceParams.toString(), reqOpts)
                        .then(async (gRes) => {
                            if (fullResolved || seq !== this._oppRequestSeq || !gRes || !gRes.ok) return null;
                            const gData = await gRes.json().catch(() => null);
                            if (fullResolved || seq !== this._oppRequestSeq || !gData || !Array.isArray(gData.niches) || gData.niches.length === 0) return null;
                            this.oppGlanceMode = true;
                            this._oppDisplayedKey = cacheKey;
                            this._applyOppPayload(gData, { persistLocal: false });
                            this.oppLoading = false;
                            if (this._oppShowDelayTimer) {
                                clearTimeout(this._oppShowDelayTimer);
                                this._oppShowDelayTimer = null;
                            }
                            this.oppProgress = {
                                ...this.oppProgress,
                                active: false,
                                pct: Math.max(this.oppProgress.pct || 0, 72),
                                step: 2,
                                stepText: 'Aperçu · 2/3',
                                label: `Aperçu instantané affiché · Calcul profil & cache Redis (${targetLabel})…`,
                            };
                            return gData;
                        })
                        .catch(() => null);
                }

                const oppUrl = '/api/radar/opportunities?' + params.toString();
                let data = null;
                let okResp = false;
                let errStatus = '—';
                let fromSwCache = false;

                if (window.BergagPWA?.requestRadarOpportunities) {
                    const swRes = await window.BergagPWA.requestRadarOpportunities({
                        cacheKey,
                        url: oppUrl,
                        radarEpoch: knownEpoch,
                        force: Boolean(opts.force),
                        onState: (st) => {
                            if (seq !== this._oppRequestSeq || !st) return;
                            if (st.status === 'running' && st.startedAt && !silentRefresh && !resumedStartedAt) {
                                resumedStartedAt = Number(st.startedAt);
                            }
                        },
                    });
                    if (seq !== this._oppRequestSeq) return;
                    if (swRes && swRes.ok && swRes.data) {
                        okResp = true;
                        data = swRes.data;
                        fromSwCache = Boolean(swRes.fromCache);
                    } else {
                        errStatus = swRes?.status || '—';
                    }
                } else {
                    const res = await window.BergagAPI.get(oppUrl, reqOpts);
                    if (seq !== this._oppRequestSeq) return;
                    if (res && res.ok) {
                        data = await res.json();
                        okResp = true;
                    } else {
                        errStatus = res?.status || '—';
                    }
                }

                fullResolved = true;
                if (seq !== this._oppRequestSeq) return;

                if (okResp && data) {
                    const isWarmingEmpty = Boolean(data?.meta?.warming && (!Array.isArray(data?.niches) || data.niches.length === 0));
                    const isServerStale = Boolean((data?.meta?.stale && data?.meta?.refreshing) || isWarmingEmpty);
                    const prevDisplayedKey = this._oppDisplayedKey;
                    this.oppRefreshingBg = isServerStale;
                    if (!isServerStale) {
                        const curTs = Date.parse(this.oppData?.meta?.computed_at || '') || 0;
                        const nextTs = Date.parse(data?.meta?.computed_at || '') || 0;
                        const sameKeyDisplayed = prevDisplayedKey === cacheKey && this.oppAllNiches().length > 0;
                        // Monotonic guard: never overwrite a newer displayed snapshot with an older payload for the same key.
                        if (!(sameKeyDisplayed && curTs > 0 && nextTs > 0 && nextTs < curTs)) {
                            this._oppDisplayedKey = cacheKey;
                            this.oppGlanceMode = false;
                            this._oppCache[cacheKey] = { ts: Date.now(), data };
                            this._applyOppPayload(data, { persistLocal: true, cacheKey });
                        }
                    } else if (!(isWarmingEmpty && this.oppAllNiches().length > 0)) {
                        // Keep instant glance cards visible if we already have them; only apply empty warming state if blank.
                        this._oppDisplayedKey = cacheKey;
                        this.oppGlanceMode = false;
                        this._applyOppPayload(data, { persistLocal: false, cacheKey });
                    }
                    this._finishOppProgress({
                        ok: true,
                        count: Array.isArray(data?.niches) ? data.niches.length : 0,
                        fromCache: fromSwCache || silentRefresh || isServerStale,
                        startedAt,
                    });
                    if (isServerStale) {
                        this._oppStalePollTries = (this._oppStalePollTries || 0) + 1;
                        this._oppErrPollTries = 0;
                        if (this._oppStalePollTries <= 8 && !this._oppStalePollTimer) {
                            const delayMs = Math.min(12000, 4000 + Math.max(0, this._oppStalePollTries - 1) * 1500);
                            this._oppStalePollTimer = setTimeout(() => {
                                this._oppStalePollTimer = null;
                                if (this._buildOppCacheKey() === cacheKey && this.mobileTab === 'market') {
                                    // Always bypass SW/client cache while polling a warming/stale build.
                                    this.fetchOpportunities({ target, bgPoll: true, force: true });
                                }
                            }, delayMs);
                        } else if (this._oppStalePollTries > 8) {
                            this.oppRefreshingBg = false;
                            if (this.oppAllNiches().length === 0) {
                                this.oppError = 'Le calcul serveur prend plus de temps que prévu. Réessayez dans un instant.';
                            }
                        }
                    } else {
                        this._oppStalePollTries = 0;
                        this._oppErrPollTries = 0;
                        if (this._oppStalePollTimer) {
                            clearTimeout(this._oppStalePollTimer);
                            this._oppStalePollTimer = null;
                        }
                    }
                } else {
                    this.oppGlanceMode = false;
                    this.oppRefreshingBg = false;
                    const errMsg = (silentRefresh && this.oppAllNiches().length > 0 && this._oppDisplayedKey === cacheKey)
                        ? `Actualisation différée (HTTP ${errStatus}) — dernière vue conservée.`
                        : `Impossible de charger l'analyse « Où jouer ? » (HTTP ${errStatus}).`;
                    this.oppError = errMsg;
                    this._finishOppProgress({ ok: false, startedAt, errorMsg: errMsg });
                    if (bgPoll && (errStatus === 502 || errStatus === 503)) {
                        this._oppErrPollTries = (this._oppErrPollTries || 0) + 1;
                        if (this._oppErrPollTries <= 3 && !this._oppStalePollTimer) {
                            const retryMs = Math.min(20000, 6000 * this._oppErrPollTries);
                            this._oppStalePollTimer = setTimeout(() => {
                                this._oppStalePollTimer = null;
                                if (this._buildOppCacheKey() === cacheKey && this.mobileTab === 'market') {
                                    this.fetchOpportunities({ target, bgPoll: true, force: true });
                                }
                            }, retryMs);
                        }
                    }
                }
            } catch (e) {
                if (e && e.name === 'AbortError') return;
                if (seq !== this._oppRequestSeq) return;
                this.oppGlanceMode = false;
                this.oppRefreshingBg = false;
                const errMsg = 'Connexion faible ou indisponible lors du chargement des niches.';
                this.oppError = errMsg;
                this._finishOppProgress({ ok: false, startedAt, errorMsg: errMsg });
            } finally {
                if (!silentRefresh) this._endActiveRadarLoad();
                if (seq === this._oppRequestSeq) {
                    this.oppLoading = false;
                    if (!this.oppData?.meta?.warming && !(this.oppData?.meta?.stale && this.oppData?.meta?.refreshing)) {
                        this.oppRefreshingBg = false;
                    }
                    this.oppLoadingTarget = '';
                }
            }
        },

        async applyOppFiltersAndClose() {
            this.oppFilterSheetOpen = false;
            if (['bdc', 'ao'].includes(this.oppFilters.type)) {
                this.radarFilters.sourceType = this.oppFilters.type;
            }
            this.radarFilters.keyword = (this.oppFilters.q || '').trim();
            if ([6, 12, 24].includes(Number(this.oppFilters.window))) {
                this.radarFilters.period = `${Number(this.oppFilters.window)}m`;
            }
            if (this.mobileTab === 'market') {
                await this.fetchOpportunities();
                this._scheduleSecondaryTabWarm();
            } else {
                const tabOnly = ['buyers', 'competitors'].includes(this.mobileTab) ? this.mobileTab : 'all';
                await Promise.all([
                    this.fetchOpportunities(),
                    this.fetchMarketRadar({ activeTabOnly: tabOnly }),
                ]);
            }
        },

        oppAllNiches() {
            return Array.isArray(this.oppData?.niches) ? this.oppData.niches : [];
        },

        oppDisplayedNiches() {
            const all = this.oppAllNiches();
            if (!this.oppShowAll) return all.slice(0, 5);
            return all.slice(0, Math.max(8, Number(this.oppVisibleLimit || 8)));
        },

        loadMoreOppNiches() {
            const total = this.oppAllNiches().length;
            this.oppVisibleLimit = Math.min(total, Math.max(8, Number(this.oppVisibleLimit || 8)) + 10);
        },

        oppBubbleChartItems() {
            const ranked = this.oppAllNiches().filter((n) => n.ranked && n.matrix);
            const top12 = ranked.slice(0, 12);
            const maxAddr = Math.max(1, ...top12.map((n) => Number(n.matrix?.bubble_v_addr || n.kpis?.v || 1)));
            return top12.map((n, idx) => {
                const val = Number(n.matrix?.bubble_v_addr || n.kpis?.v || 0);
                const ratio = Math.sqrt(Math.max(0, val) / maxAddr);
                const r = 7 + Math.round(ratio * 14);
                const px = 18 + Math.round(ratio * 26);
                return {
                    id: n.id,
                    label: n.label,
                    short: n.label.length > 18 ? n.label.slice(0, 16) + '…' : n.label,
                    verdict: n.verdict,
                    score: n.score,
                    showLabel: idx < 3 || (this.selectedNiche && this.selectedNiche.id === n.id),
                    x: Math.max(8, Math.min(92, Number(n.matrix?.x_accessibility ?? 50))),
                    y: Math.max(12, Math.min(88, 100 - Number(n.matrix?.y_attractiveness ?? 50))),
                    r,
                    px,
                    color: this.verdictDotColor(n.verdict),
                    raw: n,
                };
            });
        },

        selectNiche(niche, openMobileSheet = true) {
            if (!niche) return;
            this.selectedNiche = niche;
            this.tappedNicheMonth = null;
            this.oppActiveTooltip = '';
            if (this.oppFilters?.mode === 'active') {
                this.fetchNicheActiveOffers(niche);
            }
            if (openMobileSheet && typeof window !== 'undefined' && window.innerWidth < 1024) {
                this.nicheSheetOpen = true;
            }
        },

        async fetchNicheActiveOffers(niche = null, { force = false } = {}) {
            const target = niche || this.selectedNiche;
            if (!target || !target.id) {
                this.nicheActiveOffers = { meta: null, offers: [] };
                return;
            }
            const st = this.oppFilters?.type || 'bdc';
            const lvl = this.oppFilters?.level || 'segment';
            const pid = String(this.oppFilters?.profileId || 'all').trim() || 'all';
            const cKey = `${st}|${lvl}|${target.id}|${pid}`;
            const cached = this._nicheActiveCache[cKey];
            if (cached && !force && (Date.now() - cached.ts) < 120000) {
                this.nicheActiveOffers = cached.data;
                this.nicheActiveError = '';
                this.nicheActiveLoading = false;
                return;
            }
            this.nicheActiveLoading = true;
            this.nicheActiveError = '';
            try {
                const params = new URLSearchParams({
                    type: st,
                    level: lvl,
                    niche_id: target.id,
                    profile_id: pid,
                });
                const res = await window.BergagAPI.get('/api/radar/opportunities/active-offers?' + params.toString());
                if (res && res.ok) {
                    const data = await res.json();
                    this._nicheActiveCache[cKey] = { ts: Date.now(), data };
                    if (this.selectedNiche?.id === target.id) {
                        this.nicheActiveOffers = data;
                    }
                } else {
                    this.nicheActiveError = `Impossible de charger les offres actives (HTTP ${res?.status || '—'}).`;
                }
            } catch (e) {
                this.nicheActiveError = 'Erreur réseau lors du chargement des offres actives.';
            } finally {
                this.nicheActiveLoading = false;
            }
        },

        filteredNicheActiveOffers() {
            let list = Array.isArray(this.nicheActiveOffers?.offers) ? [...this.nicheActiveOffers.offers] : [];
            if (this.nicheActiveFilter === 'go') {
                list = list.filter((o) => o.decision_verdict === 'GO' || (o.match_score !== null && o.match_score >= 75));
            } else if (this.nicheActiveFilter === 'urgent') {
                list = list.filter((o) => o.is_urgent_72h);
            }
            const q = String(this.nicheActiveSearch || '').trim().toLowerCase();
            if (q) {
                list = list.filter((o) => {
                    const hay = `${o.title || ''} ${o.buyer_name || ''} ${o.reference || ''} ${o.city || ''} ${o.region || ''}`.toLowerCase();
                    return hay.includes(q);
                });
            }
            const sortMode = this.nicheActiveSort || 'deadline_asc';
            if (sortMode === 'score_desc') {
                list.sort((a, b) => (Number(b.match_score ?? -1) - Number(a.match_score ?? -1)) || (Number(a.hours_left ?? 99999) - Number(b.hours_left ?? 99999)));
            } else if (sortMode === 'amount_desc') {
                list.sort((a, b) => (Number(b.estimation_mad || 0) - Number(a.estimation_mad || 0)) || (Number(b.line_item_count || 0) - Number(a.line_item_count || 0)));
            } else {
                list.sort((a, b) => Number(a.hours_left ?? 99999) - Number(b.hours_left ?? 99999));
            }
            return list;
        },

        formatDeadlineCountdown(hoursLeft, isoDate) {
            if (hoursLeft === null || hoursLeft === undefined) {
                if (!isoDate) return 'Ouvert';
                try {
                    return new Date(isoDate).toLocaleDateString('fr-FR');
                } catch (e) {
                    return 'Ouvert';
                }
            }
            const h = Number(hoursLeft);
            if (h <= 0) return 'Clôture imminente';
            if (h < 24) return `${Math.max(1, Math.round(h))}h`;
            const days = Math.floor(h / 24);
            const remH = Math.round(h % 24);
            if (days < 3) return `${days}j ${remH}h`;
            return `${days}j`;
        },

        async shortlistActiveOffer(offer) {
            if (!offer || !offer.portal_id) return;
            if (offer.pipeline_action) {
                Alpine.store('app')?.showToast?.(`Déjà dans Mes Dossiers (#${offer.portal_id}).`, 'info');
                return;
            }
            this.savingActiveOfferActionId = offer.portal_id;
            try {
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: (this.oppFilters?.profileId && this.oppFilters.profileId !== 'all') ? this.oppFilters.profileId : null,
                    tender_id: offer.portal_id,
                    action: 'shortlisted',
                    tender_metadata: {
                        reference: offer.reference,
                        title: offer.title,
                        buyer_name: offer.buyer_name,
                        execution_location: offer.city || offer.region || '',
                        deadline_at: offer.deadline_at,
                        main_category: offer.category,
                        match_score: offer.match_score || 75,
                    },
                });
                if (res && res.ok) {
                    offer.pipeline_action = 'shortlisted';
                    Alpine.store('app')?.showToast?.(`Ajouté à Mes Dossiers (#${offer.portal_id}).`, 'success');
                } else {
                    Alpine.store('app')?.showToast?.('Impossible d\'ajouter ce dossier au suivi.', 'error');
                }
            } catch (e) {
                Alpine.store('app')?.showToast?.('Erreur réseau lors de l\'ajout au suivi.', 'error');
            } finally {
                this.savingActiveOfferActionId = null;
            }
        },

        liveViability(niche) {
            if (!niche || !niche.kpis) return null;
            const q50 = niche.kpis.q50;
            const p50Addr = niche.kpis.p50_addr || niche.kpis.p50;
            const margin = Math.max(0.01, Number(this.viabilityInputs.marginPct || 15) / 100.0);
            const hours = Math.max(0.1, Number(this.viabilityInputs.hoursPerBid || 2));
            const hourly = Math.max(1, Number(this.viabilityInputs.hourlyCostMad || 250));
            const cost = hours * hourly;
            if (!q50 || q50 <= 0) {
                return { cost, ev: null, ratio: null, bidsPerWin: null, breakEven: null, label: null };
            }
            const p0 = 1.0 / Math.max(q50, 1.0);
            const pWin = Math.min(0.5, Math.max(0.0, p0));
            const bidsPerWin = 1.0 / pWin;
            const breakEven = cost / (pWin * margin);
            if (!p50Addr || p50Addr <= 0) {
                return { cost, ev: null, ratio: null, bidsPerWin, breakEven, label: null };
            }
            const profitPerWin = p50Addr * margin;
            const expectedGain = pWin * profitPerWin;
            const ev = expectedGain - cost;
            const ratio = cost > 0 ? expectedGain / cost : null;
            let label = 'Non rentable à ce rythme';
            if (ratio >= 1.5) label = 'Rentable';
            else if (ratio >= 1.0) label = 'Limite';
            return { cost, ev, ratio, bidsPerWin, breakEven, label };
        },

        nicheTrendText(niche) {
            if (this.oppFilters?.mode === 'active') {
                const asum = niche?.active_summary || {};
                const cnt = Number(asum.count ?? niche?.active_offers_count ?? 0);
                const urg = Number(asum.urgent_72h_count || 0);
                return urg > 0 ? `${cnt} ouvertes · ${urg} <72h` : `${cnt} ouverte${cnt > 1 ? 's' : ''}`;
            }
            const k = niche?.kpis;
            if (!k) return '—';
            if (k.growth_v !== null && k.growth_v !== undefined) {
                return this.formatPctFr(k.growth_v, true, true) + ' vs N-1';
            }
            return k.growth_label || 'n/d';
        },

        nicheSummaryLine(niche) {
            const k = niche?.kpis;
            if (this.oppFilters?.mode === 'active') {
                const asum = niche?.active_summary || {};
                const parts = [];
                if (asum.estimated_volume_mad) {
                    const estPrefix = asum.estimation_source === 'ao_estimation' ? 'Est. AO ' : 'Est. ';
                    parts.push(estPrefix + this.formatCompactMad(asum.estimated_volume_mad));
                }
                if (asum.go_count > 0) parts.push(`${asum.go_count} pertinente(s)`);
                if (k?.p50) parts.push('médiane réf. ' + this.formatCompactMad(k.p50));
                if (asum.active_buyers_count > 0) parts.push(`${asum.active_buyers_count} acheteur(s)`);
                return parts.join(' · ') || 'Offres ouvertes à consulter';
            }
            if (!k) return '';
            const parts = [
                this.formatCompactMad(k.v),
                'médiane ' + this.formatCompactMad(k.p50),
                k.q50 ? (Math.round(k.q50) + ' devis') : 'devis —',
            ];
            return parts.join(' · ');
        },

        nicheOfferUrl(niche) {
            if (niche?.cta?.target) return niche.cta.target;
            const st = this.oppFilters.type || 'bdc';
            const base = st === 'all' ? '/offres' : `/offres/${encodeURIComponent(st)}`;
            const lvl = this.oppData?.meta?.level || this.oppFilters.level || 'segment';
            const nid = niche?.id || '';
            if (lvl === 'segment' && nid) {
                return `${base}/segment/${encodeURIComponent(this._radarSegmentSlug(nid))}`;
            }
            if (lvl === 'region' && (niche?.label || nid)) {
                return `${base}/region/${encodeURIComponent(this._slugifyClean(niche?.label || nid))}`;
            }
            if (lvl === 'category' && (niche?.label || nid)) {
                return `${base}/categorie/${encodeURIComponent(this._slugifyClean(niche?.label || nid))}`;
            }
            const pid = (lvl === 'sector' && nid) ? nid : (this.oppData?.meta?.profile_id || 'all');
            if (!pid || pid === 'all' || pid === 'tous') return base;
            return `${base}/secteur/${encodeURIComponent(pid.toLowerCase().replace(/_/g, '-'))}`;
        },

        async followNiche(niche) {
            if (!niche?.id) return;
            try {
                const res = await window.BergagAPI.post('/api/radar/opportunities/follow-niche', {
                    niche_id: niche.id,
                    niche_label: niche.label,
                    min_score: 65,
                });
                const d = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.followingNiches = { ...this.followingNiches, [niche.id]: true };
                    Alpine.store('app').showToast(d.message || 'Suivi activé.', 'success');
                } else {
                    Alpine.store('app').showToast(d.detail || 'Erreur activation suivi.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async ignoreNiche(niche) {
            if (!niche?.id) return;
            try {
                const res = await window.BergagAPI.post('/api/radar/opportunities/ignore-niche', {
                    niche_id: niche.id,
                    niche_label: niche.label,
                    ignored: true,
                    profile_id: this.oppData?.meta?.profile_id || null,
                });
                const d = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.nicheSheetOpen = false;
                    this._oppCache = {};
                    Alpine.store('app').showToast(d.message || 'Secteur ignoré.', 'info');
                    await this.fetchOpportunities({ force: true });
                } else {
                    Alpine.store('app').showToast(d.detail || 'Erreur mise à jour.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        kpiTooltipText(key) {
            const defs = {
                v: 'Somme des attributions chiffrées (> 0 DH) sur la fenêtre sélectionnée.',
                v_addr: 'Volume des marchés correspondant à vos mots-clés (règles Offres), dans votre fourchette de ticket et vos régions.',
                p50: 'Montant médian : moitié des marchés au-dessous, moitié au-dessus.',
                fit: 'Part des marchés du secteur correspondant à votre catalogue de compétences.',
                q50: 'Nombre médian de devis concurrents reçus par marché (— si non publié).',
                conc: 'Dispersion des gagnants : Fragmenté (ouvert), Modéré, ou Concentré sur quelques acteurs.',
                captive: 'Part du volume attribuée à des acheteurs dont ≥ 60 % des marchés vont au même fournisseur.',
                recur: 'Part des acheteurs ayant attribué au moins 3 marchés sur la période + stabilité mensuelle.',
            };
            return defs[key] || '';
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
            return Math.max(8, Math.round((val / maxVal) * 85));
        },

        formatBarAbsoluteValue(val) {
            const num = Number(val || 0);
            if (!isFinite(num) || num <= 0) return '';
            if (num >= 100000000) return Math.round(num / 1000000) + 'M';
            if (num >= 1000000) return (num / 1000000).toFixed(1).replace(/\.0$/, '').replace('.', ',') + 'M';
            if (num >= 10000) return Math.round(num / 1000) + 'k';
            if (num >= 1000) return (num / 1000).toFixed(1).replace(/\.0$/, '').replace('.', ',') + 'k';
            return String(Math.round(num));
        },

        seasonalityShowBarLabel(m) {
            if (!this.seasonalityMonthHasData(m)) return false;
            const mo = Number(m?.month || 0);
            if (this.tappedSeasonMonth !== null && Number(this.tappedSeasonMonth) === mo) return true;
            return Number(this.marketRadar.seasonality?.peak_month || 0) === mo;
        },

        seasonalitySubLabel(m) {
            if (!this.seasonalityMonthHasData(m)) return '';
            if (this.seasonalityMetric === 'count') {
                return m.awards_count ? this.formatBarAbsoluteValue(m.awards_count) : '';
            }
            if (this.seasonalityMetric === 'daily_rate') {
                const r = Number(m.awards_per_day || 0);
                if (r <= 0) return '';
                return (r >= 10 ? r.toFixed(0) : r.toFixed(1).replace(/\.0$/, '').replace('.', ',')) + '/j';
            }
            if (this.seasonalityMetric === 'avg_ticket') {
                return this.formatBarAbsoluteValue(m.avg_ticket_mad || 0);
            }
            return this.formatBarAbsoluteValue(m.total_mad || m.monthly_mad || 0);
        },

        seasonalityBarTooltip(m) {
            const lbl = this.monthShortLabel(m.month);
            const mad = this.formatCompactMad(m.total_mad || m.monthly_mad);
            const cnt = this.formatCountFr(m.awards_count || 0);
            const avgT = this.formatCompactMad(m.avg_ticket_mad || 0);
            const rate = m.awards_per_day ? (String(m.awards_per_day).replace('.', ',') + ' attributions/jour ouvré') : '—';
            const dev = (m.avg_devis ? String(m.avg_devis).replace('.', ',') : '—') + ' devis reçus par marché';
            const isPeak = Number(this.marketRadar.seasonality?.peak_month) === Number(m.month);
            const prefix = isPeak ? `${lbl} (Mois record)` : lbl;
            return `${prefix} : ${mad} · ${cnt} attributions · Moyenne : ${avgT} · ${rate} · ${dev}`;
        },

        seasonalityActiveMonthsCount() {
            const cov = this.marketRadar.seasonality?.covered_months;
            if (typeof cov === 'number') return cov;
            const dist = this.marketRadar.seasonality?.monthly_distribution || [];
            return dist.filter((m) => this.seasonalityMonthHasData(m)).length;
        },

        activeMarketKpis() {
            const ov = this.marketRadar.sectorOverview || {};
            const nat = this.radarFilters.nature || 'all';
            if (nat && nat !== 'all' && Array.isArray(ov.sectors)) {
                const matchedTag = (this.natureTags || []).find((t) => t.id === nat || t.slug === nat);
                const cleanNat = nat.toLowerCase();
                const matched = ov.sectors.find((s) => {
                    const sNat = String(s.nature || '').trim();
                    const sLow = sNat.toLowerCase();
                    if (sLow === cleanNat) return true;
                    if (matchedTag && (sLow === String(matchedTag.label || '').toLowerCase() || sLow.includes(cleanNat))) return true;
                    return false;
                });
                if (matched) {
                    return {
                        total_mad: matched.total_mad || 0,
                        total_awards: matched.awards_count || 0,
                        priced_awards: matched.priced_count || 0,
                        priced_ratio_pct: matched.priced_ratio_pct ?? (matched.awards_count > 0 ? Math.round(((matched.priced_count || 0) / matched.awards_count) * 1000) / 10 : 0),
                        avg_ticket_mad: matched.avg_ticket_mad || 0,
                        median_ticket_mad: matched.median_ticket_mad ?? null,
                        p25_ticket_mad: matched.p25_ticket_mad ?? null,
                        p75_ticket_mad: matched.p75_ticket_mad ?? null,
                        distinct_winners: matched.distinct_winners || 0,
                        distinct_buyers: matched.distinct_buyers || 0,
                        avg_devis: matched.avg_devis ?? null,
                        devis_sample_count: matched.devis_sample_count || 0,
                        devis_coverage_pct: matched.devis_coverage_pct ?? 0,
                        scope_label: matched.nature || nat,
                        is_sector_scoped: true,
                    };
                }
            }
            return {
                total_mad: ov.total_mad || 0,
                total_awards: ov.total_awards || 0,
                priced_awards: ov.priced_awards || 0,
                priced_ratio_pct: ov.priced_ratio_pct ?? 0,
                avg_ticket_mad: ov.avg_ticket_mad || 0,
                median_ticket_mad: ov.median_ticket_mad ?? null,
                p25_ticket_mad: ov.p25_ticket_mad ?? null,
                p75_ticket_mad: ov.p75_ticket_mad ?? null,
                distinct_winners: ov.distinct_winners || 0,
                distinct_buyers: ov.distinct_buyers || 0,
                avg_devis: ov.avg_devis ?? null,
                devis_sample_count: ov.devis_sample_count || 0,
                devis_coverage_pct: ov.devis_coverage_pct ?? 0,
                scope_label: 'Tous secteurs',
                is_sector_scoped: false,
            };
        },

        marketCr3ConcentrationPct() {
            const kpis = this.activeMarketKpis();
            const totalMad = Number(kpis.total_mad || 0);
            const comps = Array.isArray(this.marketRadar.competitors) ? this.marketRadar.competitors : [];
            if (totalMad <= 0 || comps.length < 3) return null;
            const top3Sum = [...comps]
                .sort((a, b) => Number(b.total_awarded_mad || 0) - Number(a.total_awarded_mad || 0))
                .slice(0, 3)
                .reduce((acc, c) => acc + Number(c.total_awarded_mad || 0), 0);
            if (top3Sum <= 0) return null;
            return Math.min(100, Math.round((top3Sum / totalMad) * 1000) / 10);
        },

        marketAttractivenessMeta(sec) {
            const d = Number(sec?.avg_devis || 0);
            if (d > 0 && d <= 2.5) return { label: 'Ouvert (' + d + 'd)', cls: 'bg-emerald-500/15 border-emerald-500/30 text-emerald-300' };
            if (d > 2.5 && d <= 4.5) return { label: 'Modéré (' + d + 'd)', cls: 'bg-cyan-500/15 border-cyan-500/30 text-cyan-300' };
            if (d > 4.5) return { label: 'Dense (' + d + 'd)', cls: 'bg-amber-500/15 border-amber-500/30 text-amber-300' };
            return null;
        },

        topMarketBuyers() {
            return (this.marketRadar.activeTargetBuyers || []).slice(0, 5);
        },

        topMarketCompetitors() {
            return (this.marketRadar.competitors || []).slice(0, 5);
        },

        homeOpenOffersUrl() {
            const st = this.radarFilters.sourceType || this.oppFilters.type || 'bdc';
            const base = st === 'all' ? '/offres' : `/offres/${encodeURIComponent(st)}`;
            const natSlug = this._radarNatureToSlug(this.radarFilters.nature);
            let url = natSlug ? `${base}/secteur/${encodeURIComponent(natSlug)}` : base;
            const kw = (this.radarFilters.keyword || this.oppFilters?.q || '').trim();
            if (kw) url += `?q=${encodeURIComponent(kw)}`;
            return url;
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
            const curYrMatch = String(this.radarFilters.period || '').match(/^year_(\d{4})$/);
            if (this.seasonalityYear) {
                params.set('year', this.seasonalityYear);
            } else if (curYrMatch) {
                params.set('year', curYrMatch[1]);
            } else if (this.radarFilters.period === '3m') {
                params.set('months', '3');
            } else if (this.radarFilters.period === '6m') {
                params.set('months', '6');
            } else if (this.radarFilters.period === '12m') {
                params.set('months', '12');
            } else if (this.radarFilters.period === '24m') {
                params.set('months', '24');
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

        async fetchMarketRadar(opts = {}) {
            if (this._radarAbortController) {
                try { this._radarAbortController.abort(); } catch (e) {}
            }
            const controller = new AbortController();
            this._radarAbortController = controller;
            const reqSeq = ++this._radarRequestSeq;
            const signal = controller.signal;

            if (!opts?.skipUrlSync) {
                this.syncUrl('push');
            }
            const mktKey = this._buildMarketLocalCacheKey();
            const cachedMkt = !opts.force ? this._getLocalMarketCache(mktKey) : null;
            let silentRefresh = false;
            if (cachedMkt && cachedMkt.data) {
                this._applyMarketSnapshot(cachedMkt.data);
                this.radarError = '';
                this.loadingRadar = false;
                this.loadingMarket = false;
                this.loadingBuyers = false;
                this.loadingActiveBuyers = false;
                this.loadingCompetitors = false;
                const hasSecFilter = Boolean(this.radarFilters.nature && this.radarFilters.nature !== 'all');
                const hasSearchQ = Boolean(String(this.companyQuery || '').trim());
                const splitMissing = hasSecFilter && hasSearchQ && (
                    (this.mobileTab === 'competitors' && this.competitorsAllSectors.length === 0 && !this.competitorsAllSectorsLoading) ||
                    (this.mobileTab === 'buyers' && this.buyersAllSectors.length === 0 && !this.buyersAllSectorsLoading)
                );
                if (!splitMissing && cachedMkt.ts > 0 && (Date.now() - cachedMkt.ts) < 90000) {
                    if (this.mobileTab === 'segments') {
                        this.fetchSegmentation(false);
                    }
                    return;
                }
                silentRefresh = true;
            }

            const tabOnly = opts?.activeTabOnly || opts?.tabOnly || (opts?.includeSecondary ? 'all' : 'all');
            const wantBuyers = tabOnly === 'all' || tabOnly === 'buyers' || Boolean(opts?.includeSecondary);
            const wantComp = tabOnly === 'all' || tabOnly === 'competitors' || Boolean(opts?.includeSecondary);
            const wantMarketCore = tabOnly === 'all' || tabOnly === 'market' || Boolean(opts?.includeSecondary);
            const trackBusy = !silentRefresh && tabOnly !== 'all';

            if (!silentRefresh) {
                this.loadingRadar = true;
                this.loadingMarket = wantMarketCore;
                this.loadingBuyers = wantBuyers;
                this.loadingActiveBuyers = wantBuyers || wantMarketCore;
                this.loadingCompetitors = wantComp;
            }
            if (trackBusy) this._beginActiveRadarLoad();
            this.radarError = '';
            try {
                const sourceType = this.radarFilters.sourceType || 'bdc';
                const compParams = new URLSearchParams({
                    limit: '30',
                    page: '1',
                    source_type: sourceType,
                    sort_by: this.radarFilters.sortBy || 'amount',
                    entity_mode: this.competitorEntityMode || 'companies',
                });
                const sectorParams = new URLSearchParams({ source_type: sourceType });
                const seasonParams = this.buildSeasonalityParams(sourceType);
                const aoParams = new URLSearchParams({ limit: '100' });
                const buyerParams = new URLSearchParams({
                    alert: this.radarFilters.buyerAlert || 'all',
                    source_type: sourceType,
                    sort_by: this.radarFilters.sortBy || 'amount',
                    limit: '30',
                });
                const activeBuyerParams = new URLSearchParams({
                    source_type: sourceType,
                    limit: '5',
                });

                if (this.radarFilters.keyword.trim()) {
                    const kw = this.radarFilters.keyword.trim();
                    compParams.set('keyword', kw);
                    sectorParams.set('keyword', kw);
                    aoParams.set('keyword', kw);
                    buyerParams.set('keyword', kw);
                    activeBuyerParams.set('keyword', kw);
                }
                if (this.radarFilters.buyer.trim()) {
                    const bu = this.radarFilters.buyer.trim();
                    compParams.set('buyer', bu);
                    sectorParams.set('buyer', bu);
                    aoParams.set('buyer', bu);
                    buyerParams.set('buyer', bu);
                    activeBuyerParams.set('buyer', bu);
                }
                if (this.radarFilters.winner.trim()) {
                    const wi = this.radarFilters.winner.trim();
                    compParams.set('winner', wi);
                    sectorParams.set('winner', wi);
                    aoParams.set('winner', wi);
                    buyerParams.set('winner', wi);
                }
                const liveQ = String(this.companyQuery || '').trim();
                if (liveQ) {
                    if (this.mobileTab === 'competitors') compParams.set('winner', liveQ);
                    if (this.mobileTab === 'buyers') buyerParams.set('buyer', liveQ);
                }
                if (this.radarFilters.nature && this.radarFilters.nature !== 'all') {
                    compParams.set('nature', this.radarFilters.nature);
                    if (this.competitorMainSectorOnly) compParams.set('main_sector_only', 'true');
                    aoParams.set('nature', this.radarFilters.nature);
                    buyerParams.set('nature', this.radarFilters.nature);
                    if (this.buyerMainSectorOnly) buyerParams.set('main_sector_only', 'true');
                    activeBuyerParams.set('nature', this.radarFilters.nature);
                }

                const period = String(this.radarFilters.period || '');
                const periodYrMatch = period.match(/^year_(\d{4})$/);
                if (period === '3m') {
                    compParams.set('months', '3'); sectorParams.set('months', '3'); aoParams.set('months', '3'); buyerParams.set('months', '3');
                } else if (period === '6m') {
                    compParams.set('months', '6'); sectorParams.set('months', '6'); aoParams.set('months', '6'); buyerParams.set('months', '6');
                } else if (period === '12m') {
                    compParams.set('months', '12'); sectorParams.set('months', '12'); aoParams.set('months', '12'); buyerParams.set('months', '12');
                } else if (period === '24m') {
                    compParams.set('months', '24'); sectorParams.set('months', '24'); aoParams.set('months', '24'); buyerParams.set('months', '24');
                } else if (periodYrMatch) {
                    const yStr = periodYrMatch[1];
                    compParams.set('year', yStr);
                    sectorParams.set('year', yStr);
                    aoParams.set('year', yStr);
                    buyerParams.set('year', yStr);
                }

                const isStale = () => signal.aborted || reqSeq !== this._radarRequestSeq;
                const needStats = (tabOnly === 'all') && this.awardsStats === null;
                const deferSecondaryTabs = (this.mobileTab === 'market') && !opts.includeSecondary && tabOnly === 'all';

                const startCompFetch = () => {
                    const hasSec = Boolean(this.radarFilters.nature && this.radarFilters.nature !== 'all');
                    const hasQ = Boolean(String(this.companyQuery || this.radarFilters.winner || '').trim());
                    const mainP = window.BergagAPI.get('/api/analytics/competitors?' + compParams.toString(), { signal })
                        .then(async (compRes) => {
                            if (isStale()) return compRes;
                            if (compRes && compRes.ok) {
                                const rows = await compRes.json();
                                if (isStale()) return compRes;
                                this.marketRadar.competitors = Array.isArray(rows) ? rows : [];
                                const tc = parseInt(compRes.headers && compRes.headers.get ? (compRes.headers.get('x-total-count') || '') : '', 10);
                                this.competitorsTotalCount = Number.isFinite(tc) ? tc : this.marketRadar.competitors.length;
                                this.competitorsSearchError = '';
                            } else if (compRes && !this.radarError) {
                                this.radarError = `Certaines données de l'Observatoire n'ont pas pu être chargées (HTTP ${compRes.status}).`;
                            }
                            return compRes;
                        })
                        .finally(() => { if (!isStale()) this.loadingCompetitors = false; });

                    if (hasSec && hasQ) {
                        const allParams = new URLSearchParams(compParams.toString());
                        allParams.delete('nature');
                        allParams.delete('main_sector_only');
                        this.competitorsAllSectorsLoading = true;
                        const allP = window.BergagAPI.get('/api/analytics/competitors?' + allParams.toString(), { signal })
                            .then(async (allRes) => {
                                if (isStale()) return allRes;
                                if (allRes && allRes.ok) {
                                    const rows = await allRes.json();
                                    if (isStale()) return allRes;
                                    this.competitorsAllSectors = Array.isArray(rows) ? rows : [];
                                    const tc = parseInt(allRes.headers && allRes.headers.get ? (allRes.headers.get('x-total-count') || '') : '', 10);
                                    this.competitorsAllSectorsTotalCount = Number.isFinite(tc) ? tc : this.competitorsAllSectors.length;
                                }
                                return allRes;
                            })
                            .catch(() => null)
                            .finally(() => { if (!isStale()) this.competitorsAllSectorsLoading = false; });
                        return Promise.all([mainP, allP]).then(([r]) => r);
                    }
                    this.competitorsAllSectors = [];
                    this.competitorsAllSectorsTotalCount = 0;
                    this.competitorsAllSectorsLoading = false;
                    return mainP;
                };

                const startBuyerFetch = () => {
                    const hasSec = Boolean(this.radarFilters.nature && this.radarFilters.nature !== 'all');
                    const hasQ = Boolean(String(this.companyQuery || this.radarFilters.buyer || '').trim());
                    const mainP = window.BergagAPI.get('/api/analytics/buyers?' + buyerParams.toString(), { signal })
                        .then(async (buyerRes) => {
                            if (isStale()) return buyerRes;
                            if (buyerRes && buyerRes.ok) {
                                const rows = await buyerRes.json();
                                if (isStale()) return buyerRes;
                                this.marketRadar.buyers = Array.isArray(rows) ? rows : [];
                                const tb = parseInt(buyerRes.headers && buyerRes.headers.get ? (buyerRes.headers.get('x-total-count') || '') : '', 10);
                                this.buyersTotalCount = Number.isFinite(tb) ? tb : this.marketRadar.buyers.length;
                                this.buyersSearchError = '';
                            } else {
                                this.marketRadar.buyers = [];
                                this.buyersTotalCount = 0;
                                if (buyerRes && !this.radarError) {
                                    this.radarError = `Certaines données de l'Observatoire n'ont pas pu être chargées (HTTP ${buyerRes.status}).`;
                                }
                            }
                            return buyerRes;
                        })
                        .finally(() => { if (!isStale()) this.loadingBuyers = false; });

                    if (hasSec && hasQ) {
                        const allParams = new URLSearchParams(buyerParams.toString());
                        allParams.delete('nature');
                        allParams.delete('main_sector_only');
                        this.buyersAllSectorsLoading = true;
                        const allP = window.BergagAPI.get('/api/analytics/buyers?' + allParams.toString(), { signal })
                            .then(async (allRes) => {
                                if (isStale()) return allRes;
                                if (allRes && allRes.ok) {
                                    const rows = await allRes.json();
                                    if (isStale()) return allRes;
                                    this.buyersAllSectors = Array.isArray(rows) ? rows : [];
                                    const tb = parseInt(allRes.headers && allRes.headers.get ? (allRes.headers.get('x-total-count') || '') : '', 10);
                                    this.buyersAllSectorsTotalCount = Number.isFinite(tb) ? tb : this.buyersAllSectors.length;
                                }
                                return allRes;
                            })
                            .catch(() => null)
                            .finally(() => { if (!isStale()) this.buyersAllSectorsLoading = false; });
                        return Promise.all([mainP, allP]).then(([r]) => r);
                    }
                    this.buyersAllSectors = [];
                    this.buyersAllSectorsTotalCount = 0;
                    this.buyersAllSectorsLoading = false;
                    return mainP;
                };

                const compPromise = (wantComp && !deferSecondaryTabs) ? startCompFetch() : Promise.resolve(null);
                const buyerPromise = (wantBuyers && !deferSecondaryTabs) ? startBuyerFetch() : Promise.resolve(null);

                const sectorPromise = wantMarketCore
                    ? window.BergagAPI.get('/api/analytics/sector-overview?' + sectorParams.toString(), { signal })
                        .then(async (sectorRes) => {
                            if (isStale()) return sectorRes;
                            if (sectorRes && sectorRes.ok) {
                                const secData = await sectorRes.json();
                                this.marketRadar.sectorOverview = secData;
                                if (secData?.default_metric) this.marketSectorMetric = secData.default_metric;
                                if (Array.isArray(secData?.catalog) && secData.catalog.length > 0) this._setNatureTags(secData.catalog);
                            }
                            return sectorRes;
                        })
                    : Promise.resolve(null);

                const seasonPromise = wantMarketCore
                    ? window.BergagAPI.get('/api/analytics/seasonality?' + seasonParams.toString(), { signal })
                        .then(async (seasonRes) => {
                            if (isStale()) return seasonRes;
                            if (seasonRes && seasonRes.ok) {
                                const seasonData = await seasonRes.json();
                                this.marketRadar.seasonality = seasonData;
                                if (!this._userPickedSeasonalityMetric && seasonData?.default_metric) {
                                    this.seasonalityMetric = seasonData.default_metric;
                                }
                            }
                            return seasonRes;
                        })
                    : Promise.resolve(null);

                const activeBuyerPromise = (wantBuyers || wantMarketCore)
                    ? window.BergagAPI.get('/api/analytics/active-buyers?' + activeBuyerParams.toString(), { signal })
                        .then(async (abRes) => {
                            if (isStale()) return abRes;
                            if (abRes && abRes.ok) {
                                const rows = await abRes.json();
                                this.marketRadar.activeTargetBuyers = Array.isArray(rows) ? rows : [];
                            } else {
                                this.marketRadar.activeTargetBuyers = [];
                            }
                            return abRes;
                        })
                        .catch(() => [])
                        .finally(() => { if (!isStale()) this.loadingActiveBuyers = false; })
                    : Promise.resolve(null);

                const marketCorePromise = wantMarketCore
                    ? Promise.all([sectorPromise, seasonPromise]).finally(() => { if (!isStale()) this.loadingMarket = false; })
                    : Promise.resolve(null);

                const statsPromise = needStats
                    ? window.BergagAPI.get('/api/admin/ingestion/awards/stats', { signal }).then(async (statsRes) => {
                        if (!isStale() && statsRes && statsRes.ok) this.awardsStats = await statsRes.json();
                        return statsRes;
                    })
                    : Promise.resolve(null);

                const aoPromise = (sourceType !== 'bdc' && this.mobileTab === 'market' && (wantMarketCore || tabOnly === 'all'))
                    ? window.BergagAPI.get('/api/analytics/ao-awards?' + aoParams.toString(), { signal }).then(async (aoRes) => {
                        if (isStale()) return aoRes;
                        if (aoRes && aoRes.ok) {
                            const aoData = await aoRes.json();
                            this.marketRadar.aoAwards = Array.isArray(aoData.items) ? aoData.items : [];
                            this.marketRadar.aoAwardsTotalCount = Number(aoData.total_count || this.marketRadar.aoAwards.length || 0);
                            this.marketRadar.aoAwardsPricedCount = Number(aoData.priced_count || 0);
                            this.marketRadar.aoAwardsUnnamedCount = Number(aoData.unnamed_winner_count || 0);
                            this.marketRadar.aoAwardsTruncated = Boolean(aoData.truncated);
                            this.marketRadar.aoAwardsTotalMad = Number(aoData.total_amount_mad || 0);
                            this.marketRadar.aoAwardsTotalEstMad = Number(aoData.total_estimation_mad || 0);
                        }
                        return aoRes;
                    })
                    : (() => {
                        if (sourceType === 'bdc') {
                            this.marketRadar.aoAwards = [];
                            this.marketRadar.aoAwardsTotalCount = 0;
                            this.marketRadar.aoAwardsPricedCount = 0;
                            this.marketRadar.aoAwardsUnnamedCount = 0;
                            this.marketRadar.aoAwardsTruncated = false;
                            this.marketRadar.aoAwardsTotalMad = 0;
                            this.marketRadar.aoAwardsTotalEstMad = 0;
                        }
                        return Promise.resolve(null);
                    })();

                if (tabOnly === 'all') {
                    this.fetchDataQuality(sourceType);
                }
                if (this.mobileTab === 'segments') {
                    this.fetchSegmentation(true);
                }

                // Progressive unlock: unblock UI as soon as the active workspace finishes loading
                const activeWait = tabOnly === 'buyers'
                    ? [buyerPromise, activeBuyerPromise]
                    : tabOnly === 'competitors'
                        ? [compPromise, aoPromise]
                        : this.mobileTab === 'market'
                            ? [marketCorePromise]
                            : this.mobileTab === 'buyers'
                                ? [buyerPromise]
                                : this.mobileTab === 'competitors'
                                    ? [compPromise]
                                    : [marketCorePromise, buyerPromise, compPromise];

                await Promise.all(activeWait);
                if (!isStale()) {
                    this.loadingRadar = false;
                }
                const deferredList = [marketCorePromise, activeBuyerPromise, statsPromise, aoPromise];
                if (deferSecondaryTabs && !isStale()) {
                    deferredList.push(startCompFetch(), startBuyerFetch());
                } else {
                    deferredList.push(compPromise, buyerPromise);
                }
                await Promise.all(deferredList);
                if (!isStale() && tabOnly === 'all') {
                    this._saveLocalMarketCache(mktKey, {
                        sourceType,
                        competitors: this.marketRadar.competitors,
                        buyers: this.marketRadar.buyers,
                        sectorOverview: this.marketRadar.sectorOverview,
                        seasonality: this.marketRadar.seasonality,
                        activeTargetBuyers: this.marketRadar.activeTargetBuyers,
                        dataQuality: this.dataQuality || this._dqCache[sourceType] || null,
                    });
                }
            } catch (e) {
                if (e && e.name === 'AbortError') return;
                this.radarError = 'Erreur réseau lors du chargement de l\'Observatoire.';
                Alpine.store('app').showToast('Erreur chargement Observatoire.', 'error');
            } finally {
                if (trackBusy) this._endActiveRadarLoad();
                if (reqSeq === this._radarRequestSeq) {
                    this.loadingRadar = false;
                    this.loadingMarket = false;
                    this.loadingBuyers = false;
                    this.loadingActiveBuyers = false;
                    this.loadingCompetitors = false;
                }
            }
        },

        async fetchDataQuality(sourceType = 'bdc', force = false) {
            const st = sourceType || 'bdc';
            if (!force && this._dqCache[st]) {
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

        async syncSectorsDb(force = false) {
            if (this.sectorSyncLoading) return;
            this.sectorSyncLoading = true;
            const startedAt = Date.now();
            if (this._sectorSyncTimer) clearInterval(this._sectorSyncTimer);
            this.sectorSyncProgress = {
                status: 'loading',
                pct: 5,
                message: 'Initialisation de la synchronisation sectorielle DB...',
                detail: '',
                elapsed: '0.0s',
                scanned: 0,
                total: Number(this.dataQuality?.stale_count || 0),
            };
            this._sectorSyncTimer = setInterval(() => {
                this.sectorSyncProgress = {
                    ...this.sectorSyncProgress,
                    elapsed: ((Date.now() - startedAt) / 1000).toFixed(1) + 's',
                };
            }, 250);

            const finishSuccess = async (data, dur) => {
                const st = data?.stats || {};
                const processed = Number(st.processed || 0);
                const accepted = Number(st.accepted || 0);
                const durTxt = dur != null ? ` en ${dur}s` : '';
                this.sectorSyncProgress = {
                    status: 'success',
                    pct: 100,
                    message: `Synchronisation terminée${durTxt} — ${processed.toLocaleString('fr-FR')} attribution(s) mise(s) à jour`,
                    detail: `${accepted.toLocaleString('fr-FR')} classées · Version ${st.sector_version || ''}`,
                    elapsed: dur != null ? `${dur}s` : this.sectorSyncProgress.elapsed,
                    scanned: processed,
                    total: Number(st.total_candidates || processed),
                };
                this._dqCache = {};
                await Promise.all([
                    this.fetchDataQuality(this.radarFilters.sourceType || 'bdc', true),
                    this.fetchMarketRadar({ skipUrlSync: true }),
                ]);
                if (window.Alpine?.store('app')?.showToast) {
                    window.Alpine.store('app').showToast(`Secteurs synchronisés (${processed.toLocaleString('fr-FR')} lignes).`, 'success');
                }
            };

            try {
                const res = await fetch(`/api/profiles/sectors/sync/stream?force=${force ? 'true' : 'false'}`, {
                    method: 'GET',
                    headers: window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {},
                    credentials: 'same-origin',
                });
                if (!res.ok) {
                    const errBody = await res.json().catch(() => ({}));
                    const errMsg = errBody.detail || `Erreur HTTP ${res.status}.`;
                    this.sectorSyncProgress = { ...this.sectorSyncProgress, status: 'error', message: 'Échec synchronisation sectorielle', detail: errMsg };
                    return;
                }
                if (res.body && typeof res.body.getReader === 'function') {
                    const reader = res.body.getReader();
                    const decoder = new TextDecoder();
                    let buf = '';
                    let completed = false;
                    const handleEvt = async (evt) => {
                        if (!evt || typeof evt !== 'object') return;
                        if (evt.type === 'progress') {
                            this.sectorSyncProgress = {
                                ...this.sectorSyncProgress,
                                status: 'loading',
                                pct: Math.max(this.sectorSyncProgress.pct, Number(evt.pct || 0)),
                                message: evt.stage || this.sectorSyncProgress.message,
                                scanned: Number(evt.scanned || 0),
                                total: Number(evt.total || 0),
                            };
                        } else if (evt.type === 'complete' && evt.data) {
                            completed = true;
                            const dur = evt.duration_s ?? ((Date.now() - startedAt) / 1000).toFixed(1);
                            await finishSuccess(evt.data, dur);
                        } else if (evt.type === 'error') {
                            completed = true;
                            this.sectorSyncProgress = {
                                ...this.sectorSyncProgress,
                                status: 'error',
                                message: 'Échec synchronisation sectorielle',
                                detail: evt.detail || 'Erreur serveur.',
                            };
                        }
                    };
                    while (true) {
                        const { done, value } = await reader.read();
                        if (done) break;
                        buf += decoder.decode(value, { stream: true });
                        const lines = buf.split('\n');
                        buf = lines.pop() || '';
                        for (const rawLine of lines) {
                            const ln = rawLine.trim();
                            if (!ln) continue;
                            try { await handleEvt(JSON.parse(ln)); } catch (_) {}
                        }
                    }
                    if (!completed && buf.trim()) {
                        try { await handleEvt(JSON.parse(buf.trim())); } catch (_) {}
                    }
                    if (!completed && this.sectorSyncProgress.status === 'loading') {
                        this.sectorSyncProgress = { ...this.sectorSyncProgress, status: 'error', message: 'Flux interrompu', detail: 'Réessayez la synchronisation.' };
                    }
                } else {
                    const fallback = await window.BergagAPI.request(`/api/profiles/sectors/sync?force=${force ? 'true' : 'false'}`, { method: 'POST' });
                    const d = await fallback.json().catch(() => ({}));
                    if (fallback.ok) {
                        await finishSuccess(d, ((Date.now() - startedAt) / 1000).toFixed(1));
                    } else {
                        this.sectorSyncProgress = { ...this.sectorSyncProgress, status: 'error', message: 'Échec synchronisation sectorielle', detail: d.detail || `HTTP ${fallback.status}` };
                    }
                }
            } catch (e) {
                this.sectorSyncProgress = { ...this.sectorSyncProgress, status: 'error', message: 'Erreur réseau', detail: String(e?.message || e || 'Réessayez.') };
            } finally {
                if (this._sectorSyncTimer) {
                    clearInterval(this._sectorSyncTimer);
                    this._sectorSyncTimer = null;
                }
                this.sectorSyncLoading = false;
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

        _dedupeLineItems(items) {
            if (!Array.isArray(items)) return [];
            const norm = (s) => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/\s+/g, ' ').trim().toLowerCase();
            return items.map((li) => {
                let des = String(li?.designation || '').replace(/\s+/g, ' ').trim();
                let spec = String(li?.specs || li?.technical_specs || '').replace(/\s+/g, ' ').trim();
                if (!des && spec) { des = spec; spec = ''; }
                const dn = norm(des);
                const sn = norm(spec);
                if (!sn || sn === dn) {
                    spec = '';
                } else if (dn && dn.length >= 10 && sn.startsWith(dn)) {
                    spec = spec.length > des.length ? spec.slice(des.length).replace(/^[\s:\-—–,;./]+/, '').trim() : '';
                }
                return { designation: des, specs: spec };
            }).filter((li) => li.designation || li.specs);
        },

        formatBdcCopyText(item, includeLines = true) {
            if (!item) return '';
            const src = String(item.source_type || 'bdc').toUpperCase();
            const ref = item.reference ? `${src} ${item.reference}` : src;
            const metaParts = [ref];
            if (item.awarded_at) metaParts.push(item.awarded_at);
            if (item.amount_ttc > 0) metaParts.push(`${Math.round(item.amount_ttc).toLocaleString('fr-FR')} DH TTC`);
            if (item.winner_name) metaParts.push(`Titulaire : ${item.winner_name}`);
            if (item.buyer_name || item.buyer) metaParts.push(`Acheteur : ${item.buyer_name || item.buyer}`);

            const out = [metaParts.join(' · ')];
            if (item.title) out.push(`Objet : ${item.title}`);

            if (includeLines) {
                const lines = this._dedupeLineItems(item.line_items_preview || item.line_items || []);
                if (lines.length > 0) {
                    const tot = Number(item.line_items_total || lines.length);
                    out.push(`Lignes de l'Avis (${tot}) :`);
                    lines.forEach((li, idx) => {
                        out.push(`${idx + 1}. ${li.designation}${li.specs ? ' — ' + li.specs : ''}`);
                    });
                } else if (item.detail_snippet) {
                    out.push(`Détail Avis : ${item.detail_snippet}`);
                }
            }
            return out.join('\n');
        },

        async copyTextToClipboard(text, okMsg = 'Copié dans le presse-papiers !') {
            if (!text) return;
            try {
                if (navigator?.clipboard?.writeText) {
                    await navigator.clipboard.writeText(text);
                } else {
                    const ta = document.createElement('textarea');
                    ta.value = text;
                    ta.style.position = 'fixed';
                    ta.style.opacity = '0';
                    document.body.appendChild(ta);
                    ta.select();
                    document.execCommand('copy');
                    document.body.removeChild(ta);
                }
                if (window.Alpine?.store('app')?.showToast) {
                    window.Alpine.store('app').showToast(okMsg, 'success');
                }
            } catch (e) {
                if (window.Alpine?.store('app')?.showToast) {
                    window.Alpine.store('app').showToast('Impossible de copier dans le presse-papiers.', 'warning');
                }
            }
        },

        async copyBdcWithLines(item, includeLines = true) {
            const txt = this.formatBdcCopyText(item, includeLines);
            await this.copyTextToClipboard(txt, 'Objet et lignes de l’Avis copiés !');
        },

        async copyCatReqSummary() {
            const f = this.catReqForm || {};
            const txt = this.formatBdcCopyText({
                reference: f.reference,
                buyer_name: f.buyer_name,
                title: f.title,
                detail_snippet: f.detail_snippet,
                line_items_preview: f.line_items,
                line_items_total: f.line_items_total,
            }, this.catReqIncludeLines);
            await this.copyTextToClipboard(txt, this.catReqIncludeLines ? 'Demande + lignes copiées !' : 'Objet copié !');
        },

        async openCatRequestModal(aw) {
            const curCode = (aw?.legal_nature_code && aw.legal_nature_code !== 'unresolved') ? String(aw.legal_nature_code) : '';
            const cleanLines = this._dedupeLineItems(aw?.line_items_preview || []);
            this.catReqForm = {
                award_id: String(aw?.award_id || ''),
                reference: String(aw?.reference || ''),
                buyer_name: String(this.selectedBuyer?.buyer_name || ''),
                title: String(aw?.title || ''),
                detail_snippet: String(aw?.detail_snippet || ''),
                line_items: cleanLines,
                line_items_total: Number(aw?.line_items_total || cleanLines.length || 0),
                current_category: String(curCode || aw?.ligne_label || 'Autre / Divers'),
                requested_category: String(aw?.suggested_legal_nature || ''),
                note: '',
            };
            this.catRankFilter = '';
            this.catReqIncludeLines = true;
            this.catReqLinesOpen = false;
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
                        const deduped = this._dedupeLineItems(data.line_items_preview);
                        this.catReqForm.line_items = deduped;
                        this.catReqForm.line_items_total = Number(data.line_items_total || deduped.length);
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
                let effSnippet = '';
                if (this.catReqIncludeLines) {
                    const cleanLines = this._dedupeLineItems(this.catReqForm.line_items || []);
                    if (cleanLines.length > 0) {
                        effSnippet = cleanLines
                            .map((li) => (li.specs ? `${li.designation} (${li.specs})` : li.designation))
                            .join(' | ')
                            .slice(0, 500);
                    } else {
                        effSnippet = this.catReqForm.detail_snippet || '';
                    }
                }
                const payload = {
                    award_id: this.catReqForm.award_id,
                    reference: this.catReqForm.reference,
                    buyer_name: this.catReqForm.buyer_name,
                    title: this.catReqForm.title,
                    detail_snippet: effSnippet,
                    current_category: this.catReqForm.current_category,
                    requested_category: this.catReqForm.requested_category,
                    note: this.catReqForm.note,
                };
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/requests', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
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
            this.activeQuestionPreset = '';
            const defProf = Alpine.store('app')?.currentUser?.default_profile || 'all';
            this.companyQuery = '';
            this.companySuggestions = [];
            this.buyerSuggestions = [];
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
            this.oppFilters = {
                type: 'bdc',
                mode: 'active',
                year: new Date().getFullYear(),
                window: 12,
                level: 'segment',
                scope: defProf === 'all' ? 'all' : 'profile',
                profileId: defProf,
                q: '',
            };
            this.oppFilterSheetOpen = false;
            this.fetchMarketRadar();
            this.fetchOpportunities();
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
                return { icon: '', label: comp?.competition_profile?.style_label || 'Concurrence élevée observée', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' };
            }
            if (style === 'captive_specialist') {
                return { icon: '', label: comp?.competition_profile?.style_label || 'Ancrage Acheteur', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' };
            }
            if (style === 'balanced') {
                return { icon: '', label: comp?.competition_profile?.style_label || 'Équilibré', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' };
            }
            return { icon: '', label: 'Société', cls: 'bg-slate-800 text-slate-300 border-slate-700' };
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
            if (['bdc', 'ao'].includes(eff) && this.oppFilters.type !== eff) {
                this.oppFilters.type = eff;
            }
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
            const isInDossier = (this.mobileTab === 'company' && this.selectedCompetitor?.winner_name)
                || (this.mobileTab === 'buyer' && this.selectedBuyer?.buyer_name);
            if (this.mobileTab === 'market') {
                this.marketRadar.buyers = [];
                this.marketRadar.competitors = [];
                await this.fetchOpportunities();
                this._scheduleSecondaryTabWarm();
                return;
            }
            const tabOnly = ['buyers', 'competitors'].includes(this.mobileTab) ? this.mobileTab : 'all';
            const tasks = [this.fetchMarketRadar({ skipUrlSync: Boolean(isInDossier), activeTabOnly: tabOnly })];
            if (this.mobileTab === 'company' && this.selectedCompetitor?.winner_name) {
                tasks.push(this.openCompetitorDossier(this.selectedCompetitor.winner_name));
            } else if (this.mobileTab === 'buyer' && this.selectedBuyer?.buyer_name) {
                tasks.push(this.openBuyerDashboard(this.selectedBuyer.buyer_name));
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
            this.syncUrl('push');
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
            this.syncUrl('push');
        },

        _parseFrDateToIso(str) {
            const raw = String(str || '').trim();
            const m = raw.match(/^(\d{2})\/(\d{2})\/(\d{4})$/);
            if (m) return `${m[3]}-${m[2]}-${m[1]}`;
            return raw;
        },

        onCompanyBuyerSortChange(val) {
            this.companyBuyerSort = val || 'total_mad';
            this.companyBuyerSortDir = this.companyBuyerSort === 'name' ? 'asc' : 'desc';
        },

        toggleCompanyBuyerSortDir() {
            this.companyBuyerSortDir = this.companyBuyerSortDir === 'desc' ? 'asc' : 'desc';
        },

        onCompanyWinSortChange(val) {
            this.companyWinSort = val || 'date';
            if (this.companyWinSort === 'buyer') this.companyWinSortDir = 'asc';
            else if (this.companyWinSort === 'discount_vs_est_pct') this.companyWinSortDir = 'asc';
            else this.companyWinSortDir = 'desc';
        },

        toggleCompanyWinSortDir() {
            this.companyWinSortDir = this.companyWinSortDir === 'desc' ? 'asc' : 'desc';
        },

        get allCompanyBuyers() {
            const sc = this.selectedCompetitor;
            if (!sc) return [];
            if (Array.isArray(sc.all_client_buyers_detail) && sc.all_client_buyers_detail.length > 0) {
                return sc.all_client_buyers_detail;
            }
            return Array.isArray(sc.top_client_buyers_detail) ? sc.top_client_buyers_detail : [];
        },

        get filteredCompanyBuyers() {
            const rows = this.allCompanyBuyers;
            const q = String(this.companyBuyerSearch || '').trim().toLowerCase();
            const filtered = q
                ? rows.filter((b) => String(b.buyer_name || '').toLowerCase().includes(q))
                : rows.slice();
            const sortKey = this.companyBuyerSort || 'total_mad';
            const dir = this.companyBuyerSortDir === 'asc' ? 1 : -1;
            const useCountShare = this.companyChartMetric === 'count';

            filtered.sort((a, b) => {
                if (sortKey === 'name') {
                    return String(a.buyer_name || '').localeCompare(String(b.buyer_name || ''), 'fr', { sensitivity: 'base' }) * dir;
                }
                if (sortKey === 'last_award_iso') {
                    const av = a.last_award_iso || this._parseFrDateToIso(a.last_award_at) || '';
                    const bv = b.last_award_iso || this._parseFrDateToIso(b.last_award_at) || '';
                    if (!av && !bv) return 0;
                    if (!av) return 1;
                    if (!bv) return -1;
                    return av.localeCompare(bv) * dir;
                }
                let av = 0;
                let bv = 0;
                if (sortKey === 'share_pct') {
                    av = Number(useCountShare ? (a.share_count_pct ?? a.share_pct ?? 0) : (a.share_mad_pct ?? a.share_pct ?? 0));
                    bv = Number(useCountShare ? (b.share_count_pct ?? b.share_pct ?? 0) : (b.share_mad_pct ?? b.share_pct ?? 0));
                } else {
                    av = Number(a[sortKey] || 0);
                    bv = Number(b[sortKey] || 0);
                }
                const aMissing = !Number.isFinite(av) || av <= 0;
                const bMissing = !Number.isFinite(bv) || bv <= 0;
                if (aMissing && bMissing) {
                    return (Number(b.wins_count || 0) - Number(a.wins_count || 0));
                }
                if (aMissing) return 1;
                if (bMissing) return -1;
                if (av !== bv) return (av - bv) * dir;
                return (Number(b.total_mad || 0) - Number(a.total_mad || 0)) || (Number(b.wins_count || 0) - Number(a.wins_count || 0));
            });
            return filtered;
        },

        get visibleCompanyBuyers() {
            const list = this.filteredCompanyBuyers;
            if (this.companyBuyersShowAll || String(this.companyBuyerSearch || '').trim()) {
                return list;
            }
            return list.slice(0, 15);
        },

        get otherCompanyBuyersSummary() {
            if (this.companyBuyersShowAll || String(this.companyBuyerSearch || '').trim()) return null;
            const full = this.filteredCompanyBuyers;
            if (full.length <= 15) return null;
            const rest = full.slice(15);
            const count = rest.length;
            const winsCount = rest.reduce((acc, b) => acc + Number(b.wins_count || 0), 0);
            const totalMad = rest.reduce((acc, b) => acc + Number(b.total_mad || 0), 0);
            const compTotalMad = Number(this.selectedCompetitor?.total_awarded_mad || 0);
            const compTotalWins = Number(this.selectedCompetitor?.total_recorded_wins || 0);
            const shareMadPct = compTotalMad > 0 ? Math.round((totalMad / compTotalMad) * 1000) / 10 : 0;
            const shareCountPct = compTotalWins > 0 ? Math.round((winsCount / compTotalWins) * 1000) / 10 : 0;
            return {
                count,
                wins_count: winsCount,
                total_mad: totalMad,
                share_mad_pct: shareMadPct,
                share_count_pct: shareCountPct,
            };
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
            const filtered = wins.filter((w) => {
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

            const sortKey = this.companyWinSort || 'date';
            const dir = this.companyWinSortDir === 'asc' ? 1 : -1;
            filtered.sort((a, b) => {
                if (sortKey === 'buyer') {
                    return String(a.buyer || '').localeCompare(String(b.buyer || ''), 'fr', { sensitivity: 'base' }) * dir;
                }
                if (sortKey === 'date') {
                    const av = a.awarded_iso || this._parseFrDateToIso(a.awarded_at) || '';
                    const bv = b.awarded_iso || this._parseFrDateToIso(b.awarded_at) || '';
                    if (!av && !bv) return 0;
                    if (!av) return 1;
                    if (!bv) return -1;
                    if (av !== bv) return av.localeCompare(bv) * dir;
                    return (Number(b.amount_ttc || 0) - Number(a.amount_ttc || 0));
                }
                if (sortKey === 'discount_vs_est_pct') {
                    const aNull = a.discount_vs_est_pct === null || a.discount_vs_est_pct === undefined || !Number.isFinite(Number(a.discount_vs_est_pct));
                    const bNull = b.discount_vs_est_pct === null || b.discount_vs_est_pct === undefined || !Number.isFinite(Number(b.discount_vs_est_pct));
                    if (aNull && bNull) return 0;
                    if (aNull) return 1;
                    if (bNull) return -1;
                    return (Number(a.discount_vs_est_pct) - Number(b.discount_vs_est_pct)) * dir;
                }
                const av = Number(a[sortKey] || 0);
                const bv = Number(b[sortKey] || 0);
                const aMissing = !Number.isFinite(av) || av <= 0;
                const bMissing = !Number.isFinite(bv) || bv <= 0;
                if (aMissing && bMissing) return 0;
                if (aMissing) return 1;
                if (bMissing) return -1;
                if (av !== bv) return (av - bv) * dir;
                const ad = a.awarded_iso || this._parseFrDateToIso(a.awarded_at) || '';
                const bd = b.awarded_iso || this._parseFrDateToIso(b.awarded_at) || '';
                return bd.localeCompare(ad);
            });
            return filtered;
        },

        getSelectedNatureLabel(short = false) {
            const id = this.radarFilters.nature || 'all';
            if (!id || id === 'all') return 'Tous secteurs';
            const found = (this.natureTags || []).find((t) => t.id === id || t.slug === id);
            if (!found) return id;
            return short ? (found.short_label || found.label || id) : (found.label || found.short_label || id);
        },

        selectRadarNature(natureId) {
            this.radarFilters.nature = natureId || 'all';
            this.sectorDropdownOpen = false;
            this.mobileSectorSheetOpen = false;
            this.fetchMarketRadar();
        },

        scheduleKeywordSearch() {
            clearTimeout(this._keywordSearchTimer);
            this._keywordSearchTimer = setTimeout(() => {
                this.searchByKeyword();
            }, 350);
        },

        clearKeywordSearch() {
            clearTimeout(this._keywordSearchTimer);
            this.radarFilters.keyword = '';
            this.oppFilters.q = '';
            this.searchByKeyword();
        },

        clearCompanySearch() {
            clearTimeout(this._companySuggestTimer);
            this.companyQuery = '';
            this.companySuggestions = [];
            this.buyerSuggestions = [];
            this.companySuggestOpen = false;
        },

        async searchKeywordFromQuery(rawText) {
            const q = String(rawText || '').trim();
            this.companySuggestOpen = false;
            if (!q) return;
            this.radarFilters.keyword = q;
            this.oppFilters.q = q;
            this.mobileSearchMode = 'keyword';
            await this.searchByKeyword();
        },

        async searchByKeyword() {
            if (this.mobileTab === 'company') {
                this.mobileTab = (this.previousRadarTab && this.previousRadarTab !== 'company') ? this.previousRadarTab : 'buyers';
            }
            await this.fetchMarketRadar();
        },

        scheduleCompanySearch(kind = null) {
            const tab = kind || (this.mobileTab === 'buyers' ? 'buyers' : 'competitors');
            clearTimeout(this._liveSearchTimer);
            clearTimeout(this._companySuggestTimer);
            this.companySuggestOpen = false;
            this.companySuggestions = [];
            this.buyerSuggestions = [];
            const q = String(this.companyQuery || '').trim();
            if (!q) {
                this.showAllCompetitorsList = false;
                this.showAllBuyersList = false;
                if (tab === 'competitors' && this.radarFilters.winner) {
                    this.radarFilters.winner = '';
                }
                if (tab === 'buyers' && this.radarFilters.buyer) {
                    this.radarFilters.buyer = '';
                }
                this.syncUrl('replace');
                this.runLiveListSearch(tab, { limit: 30, immediate: true });
                return;
            }
            this._liveSearchTimer = setTimeout(() => {
                this.syncUrl('replace');
                this.runLiveListSearch(tab, { limit: 30 });
            }, 180);
        },

        async runLiveListSearch(tab = 'competitors', opts = {}) {
            if (this._liveSearchAbort) {
                try { this._liveSearchAbort.abort(); } catch (e) {}
            }
            const controller = new AbortController();
            this._liveSearchAbort = controller;
            const seq = ++this._liveSearchSeq;
            const signal = controller.signal;
            const isStale = () => signal.aborted || seq !== this._liveSearchSeq;

            const q = String(this.companyQuery || '').trim();
            const sourceType = this.radarFilters.sourceType || 'bdc';
            const reqLimit = Math.min(100, Math.max(1, Number(opts.limit || 30)));
            const isBuyerTab = tab === 'buyers';

            if (isBuyerTab) {
                this.buyersLoadingInline = true;
                this.buyersSearchError = '';
            } else {
                this.competitorsLoadingInline = true;
                this.competitorsSearchError = '';
            }

            try {
                const params = new URLSearchParams({ source_type: sourceType, limit: String(reqLimit) });
                if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
                if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
                const livePeriod = String(this.radarFilters.period || '');
                const liveYrMatch = livePeriod.match(/^year_(\d{4})$/);
                if (liveYrMatch) {
                    params.set('year', liveYrMatch[1]);
                } else if (livePeriod === '3m' || livePeriod === '6m' || livePeriod === '12m' || livePeriod === '24m') {
                    params.set('months', livePeriod.replace('m', ''));
                } else if (this.radarFilters.year && this.radarFilters.year !== 'all' && this.radarFilters.year !== 'recent') {
                    params.set('year', String(this.radarFilters.year));
                } else if (this.radarFilters.year === 'recent') {
                    params.set('months', '12');
                }
                if (isBuyerTab) {
                    const hasSec = Boolean(this.radarFilters.nature && this.radarFilters.nature !== 'all');
                    const hasQ = Boolean(q || this.radarFilters.buyer.trim());
                    const needOther = hasSec && hasQ;
                    params.set('alert', this.radarFilters.buyerAlert || 'all');
                    params.set('sort_by', this.radarFilters.sortBy || 'amount');
                    if (q) params.set('buyer', q);
                    else if (this.radarFilters.buyer.trim()) params.set('buyer', this.radarFilters.buyer.trim());
                    if (this.radarFilters.winner.trim()) params.set('winner', this.radarFilters.winner.trim());
                    if (hasSec && this.buyerMainSectorOnly) params.set('main_sector_only', 'true');

                    const allParams = new URLSearchParams(params.toString());
                    allParams.delete('nature');
                    allParams.delete('main_sector_only');
                    if (needOther) this.buyersAllSectorsLoading = true;
                    else {
                        this.buyersAllSectors = [];
                        this.buyersAllSectorsTotalCount = 0;
                        this.buyersAllSectorsLoading = false;
                    }

                    const [res, allRes] = await Promise.all([
                        window.BergagAPI.get('/api/analytics/buyers?' + params.toString(), { signal }),
                        needOther ? window.BergagAPI.get('/api/analytics/buyers?' + allParams.toString(), { signal }).catch(() => null) : Promise.resolve(null),
                    ]);
                    if (isStale()) return;
                    if (!res || !res.ok) {
                        this.buyersSearchError = `Erreur de chargement des acheteurs (HTTP ${res ? res.status : 'réseau'}).`;
                        return;
                    }
                    const rows = await res.json();
                    if (isStale()) return;
                    this.marketRadar.buyers = Array.isArray(rows) ? rows : [];
                    const tb = parseInt(res.headers && res.headers.get ? (res.headers.get('x-total-count') || '') : '', 10);
                    this.buyersTotalCount = Number.isFinite(tb) ? tb : this.marketRadar.buyers.length;
                    if (needOther) {
                        if (allRes && allRes.ok) {
                            const allRows = await allRes.json();
                            if (!isStale()) {
                                this.buyersAllSectors = Array.isArray(allRows) ? allRows : [];
                                const atb = parseInt(allRes.headers && allRes.headers.get ? (allRes.headers.get('x-total-count') || '') : '', 10);
                                this.buyersAllSectorsTotalCount = Number.isFinite(atb) ? atb : this.buyersAllSectors.length;
                            }
                        }
                        if (!isStale()) this.buyersAllSectorsLoading = false;
                    }
                } else {
                    const hasSec = Boolean(this.radarFilters.nature && this.radarFilters.nature !== 'all');
                    const hasQ = Boolean(q || this.radarFilters.winner.trim());
                    const needOther = hasSec && hasQ;
                    params.set('page', '1');
                    params.set('sort_by', this.radarFilters.sortBy || 'amount');
                    if (this.radarFilters.buyer.trim()) params.set('buyer', this.radarFilters.buyer.trim());
                    if (q) params.set('winner', q);
                    else if (this.radarFilters.winner.trim()) params.set('winner', this.radarFilters.winner.trim());
                    if (hasSec && this.competitorMainSectorOnly) params.set('main_sector_only', 'true');
                    params.set('entity_mode', this.competitorEntityMode || 'companies');

                    const allParams = new URLSearchParams(params.toString());
                    allParams.delete('nature');
                    allParams.delete('main_sector_only');
                    if (needOther) this.competitorsAllSectorsLoading = true;
                    else {
                        this.competitorsAllSectors = [];
                        this.competitorsAllSectorsTotalCount = 0;
                        this.competitorsAllSectorsLoading = false;
                    }

                    const [res, allRes] = await Promise.all([
                        window.BergagAPI.get('/api/analytics/competitors?' + params.toString(), { signal }),
                        needOther ? window.BergagAPI.get('/api/analytics/competitors?' + allParams.toString(), { signal }).catch(() => null) : Promise.resolve(null),
                    ]);
                    if (isStale()) return;
                    if (!res || !res.ok) {
                        this.competitorsSearchError = `Erreur de chargement des attributaires (HTTP ${res ? res.status : 'réseau'}).`;
                        return;
                    }
                    const rows = await res.json();
                    if (isStale()) return;
                    this.marketRadar.competitors = Array.isArray(rows) ? rows : [];
                    const tc = parseInt(res.headers && res.headers.get ? (res.headers.get('x-total-count') || '') : '', 10);
                    this.competitorsTotalCount = Number.isFinite(tc) ? tc : this.marketRadar.competitors.length;
                    if (needOther) {
                        if (allRes && allRes.ok) {
                            const allRows = await allRes.json();
                            if (!isStale()) {
                                this.competitorsAllSectors = Array.isArray(allRows) ? allRows : [];
                                const atc = parseInt(allRes.headers && allRes.headers.get ? (allRes.headers.get('x-total-count') || '') : '', 10);
                                this.competitorsAllSectorsTotalCount = Number.isFinite(atc) ? atc : this.competitorsAllSectors.length;
                            }
                        }
                        if (!isStale()) this.competitorsAllSectorsLoading = false;
                    }
                }
            } catch (e) {
                if (e && e.name === 'AbortError') return;
                if (isStale()) return;
                if (isBuyerTab) this.buyersSearchError = 'Impossible de joindre le serveur pour filtrer les acheteurs.';
                else this.competitorsSearchError = 'Impossible de joindre le serveur pour filtrer les attributaires.';
            } finally {
                if (!isStale()) {
                    if (isBuyerTab) this.buyersLoadingInline = false;
                    else this.competitorsLoadingInline = false;
                }
            }
        },

        async toggleShowAllBuyers() {
            if (this.showAllBuyersList) {
                this.showAllBuyersList = false;
                return;
            }
            this.showAllBuyersList = true;
            if ((this.buyersTotalCount || 0) > this.marketRadar.buyers.length && this.marketRadar.buyers.length < 100) {
                await this.runLiveListSearch('buyers', { limit: Math.min(100, this.buyersTotalCount) });
            }
        },

        competitorPeriodChips() {
            const curY = new Date().getFullYear();
            const isPartial = (new Date().getMonth() < 11) || (new Date().getDate() < 25);
            return [
                { id: `year_${curY}`, label: String(curY), badge: isPartial ? 'Partielle' : '' },
                { id: `year_${curY - 1}`, label: String(curY - 1), badge: '' },
                { id: `year_${curY - 2}`, label: String(curY - 2), badge: '' },
                { id: '12m', label: '12 mois', badge: '' },
                { id: 'all', label: 'Cumul', badge: '' },
            ];
        },

        setCompetitorPeriod(periodId) {
            if (!periodId || this.radarFilters.period === periodId) return;
            this.radarFilters.period = periodId;
            this.showAllCompetitorsList = false;
            this.showAllCompetitorsAllSectorsList = false;
            this.showAllBuyersList = false;
            this.showAllBuyersAllSectorsList = false;
            this.syncUrl('replace');
            this.fetchMarketRadar({ activeTabOnly: this.mobileTab === 'buyers' ? 'buyers' : 'competitors', force: true });
        },

        competitorLifecycleBadge(c) {
            const st = c?.lifecycle_status || '';
            const lbl = c?.lifecycle_label || '';
            if (st === 'rising') return { label: lbl || 'En hausse', cls: 'bg-emerald-500/15 border-emerald-500/40 text-emerald-300' };
            if (st === 'declining') return { label: lbl || 'En repli', cls: 'bg-rose-500/15 border-rose-500/40 text-rose-300' };
            if (st === 'new') return { label: lbl || 'Nouveau', cls: 'bg-cyan-500/15 border-cyan-500/40 text-cyan-300' };
            if (st === 'inactive') return { label: lbl || 'Inactif', cls: 'bg-amber-500/15 border-amber-500/40 text-amber-200' };
            if (st === 'stable') return { label: lbl || 'Stable', cls: 'bg-slate-800 border-slate-700 text-slate-300' };
            return { label: '', cls: '' };
        },

        formatIsoDateFr(iso) {
            if (!iso) return '—';
            const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})/);
            return m ? `${m[3]}/${m[2]}/${m[1]}` : String(iso);
        },

        selectedSectorSlug() {
            const nat = String(this.radarFilters.nature || 'all').trim();
            if (!nat || nat === 'all') return '';
            const found = (this.natureTags || []).find((t) => t.id === nat || t.slug === nat || t.label === nat);
            return found ? (found.slug || '') : nat.toLowerCase().replace(/-/g, '_');
        },

        isEntityMainSectorSelected(item) {
            const slug = this.selectedSectorSlug();
            if (!slug || !item || !item.main_sector_slug) return false;
            return String(item.main_sector_slug).toLowerCase() === String(slug).toLowerCase();
        },

        getCrossColMatch(item, list, nameField) {
            if (!item || !Array.isArray(list) || list.length === 0) return null;
            const target = String(item[nameField] || '').trim().toLowerCase();
            if (!target) return null;
            return list.find((row) => String(row?.[nameField] || '').trim().toLowerCase() === target) || null;
        },

        hasActiveSearchInSelectedSector(tab = null) {
            const hasSec = Boolean(this.radarFilters.nature && this.radarFilters.nature !== 'all');
            if (!hasSec) return false;
            const activeTab = tab || this.mobileTab;
            const qLive = String(this.companyQuery || '').trim();
            if (qLive) return true;
            if (activeTab === 'buyers' && String(this.radarFilters.buyer || '').trim()) return true;
            if (activeTab === 'competitors' && String(this.radarFilters.winner || '').trim()) return true;
            return false;
        },

        otherSectorsBuyers() {
            if (!this.hasActiveSearchInSelectedSector('buyers')) return [];
            const seen = new Set(
                (this.marketRadar.buyers || []).map((b) => String(b?.buyer_name || '').trim().toLowerCase()).filter(Boolean)
            );
            return (this.buyersAllSectors || []).filter((b) => {
                const k = String(b?.buyer_name || '').trim().toLowerCase();
                return k && !seen.has(k);
            });
        },

        otherSectorsCompetitors() {
            if (!this.hasActiveSearchInSelectedSector('competitors')) return [];
            const seen = new Set(
                (this.marketRadar.competitors || []).map((c) => String(c?.winner_name || '').trim().toLowerCase()).filter(Boolean)
            );
            return (this.competitorsAllSectors || []).filter((c) => {
                const k = String(c?.winner_name || '').trim().toLowerCase();
                return k && !seen.has(k);
            });
        },

        setBuyerSector(natureId) {
            const raw = String(natureId || 'all').trim() || 'all';
            const match = (this.natureTags || []).find((t) => t.id === raw || t.slug === raw || t.label === raw);
            const next = match ? match.id : raw;
            this.radarFilters.nature = next;
            this.splitMobileCol = 'sector';
            if (next === 'all') {
                this.buyerMainSectorOnly = false;
                this.buyersAllSectors = [];
                this.buyersAllSectorsTotalCount = 0;
            }
            this.showAllBuyersList = false;
            this.showAllBuyersAllSectorsList = false;
            this.syncUrl('push');
            this.fetchMarketRadar({ activeTabOnly: 'buyers', force: true });
        },

        toggleBuyerMainSectorOnly() {
            this.buyerMainSectorOnly = !this.buyerMainSectorOnly;
            this.showAllBuyersList = false;
            this.syncUrl('replace');
            this.runLiveListSearch('buyers', { limit: 30, immediate: true });
        },

        async toggleShowAllBuyersAllSectors() {
            if (this.showAllBuyersAllSectorsList) {
                this.showAllBuyersAllSectorsList = false;
                return;
            }
            this.showAllBuyersAllSectorsList = true;
            if ((this.buyersAllSectorsTotalCount || 0) > this.buyersAllSectors.length && this.buyersAllSectors.length < 100) {
                await this.runLiveListSearch('buyers', { limit: Math.min(100, this.buyersAllSectorsTotalCount) });
            }
        },

        setCompetitorSector(natureId) {
            const raw = String(natureId || 'all').trim() || 'all';
            const match = (this.natureTags || []).find((t) => t.id === raw || t.slug === raw || t.label === raw);
            const next = match ? match.id : raw;
            this.radarFilters.nature = next;
            this.splitMobileCol = 'sector';
            if (next === 'all') {
                this.competitorMainSectorOnly = false;
                this.competitorsAllSectors = [];
                this.competitorsAllSectorsTotalCount = 0;
            }
            this.showAllCompetitorsList = false;
            this.showAllCompetitorsAllSectorsList = false;
            this.syncUrl('push');
            this.fetchMarketRadar({ activeTabOnly: 'competitors', force: true });
        },

        toggleCompetitorMainSectorOnly() {
            this.competitorMainSectorOnly = !this.competitorMainSectorOnly;
            this.showAllCompetitorsList = false;
            this.syncUrl('replace');
            this.runLiveListSearch('competitors', { limit: 30, immediate: true });
        },

        setCompetitorEntityMode(mode) {
            const next = (mode === 'all' || mode === 'consortia') ? mode : 'companies';
            if (this.competitorEntityMode === next) return;
            this.competitorEntityMode = next;
            this.showAllCompetitorsList = false;
            this.expandedGroupementKeys = {};
            this.syncUrl('replace');
            this.runLiveListSearch('competitors', { limit: 30, immediate: true });
        },

        toggleGroupementBreakdown(name) {
            const key = String(name || '').trim();
            if (!key) return;
            this.expandedGroupementKeys = {
                ...this.expandedGroupementKeys,
                [key]: !this.expandedGroupementKeys[key],
            };
        },

        isGroupementExpanded(name) {
            return Boolean(this.expandedGroupementKeys && this.expandedGroupementKeys[String(name || '').trim()]);
        },

        async toggleShowAllCompetitors() {
            if (this.showAllCompetitorsList) {
                this.showAllCompetitorsList = false;
                return;
            }
            this.showAllCompetitorsList = true;
            if ((this.competitorsTotalCount || 0) > this.marketRadar.competitors.length && this.marketRadar.competitors.length < 100) {
                await this.runLiveListSearch('competitors', { limit: Math.min(100, this.competitorsTotalCount) });
            }
        },

        async toggleShowAllCompetitorsAllSectors() {
            if (this.showAllCompetitorsAllSectorsList) {
                this.showAllCompetitorsAllSectorsList = false;
                return;
            }
            this.showAllCompetitorsAllSectorsList = true;
            if ((this.competitorsAllSectorsTotalCount || 0) > this.competitorsAllSectors.length && this.competitorsAllSectors.length < 100) {
                await this.runLiveListSearch('competitors', { limit: Math.min(100, this.competitorsAllSectorsTotalCount) });
            }
        },

        async searchCompanies(openTopOnExact = true) {
            const tab = this.mobileTab === 'buyers' ? 'buyers' : 'competitors';
            await this.runLiveListSearch(tab, { limit: 30, immediate: true });
            if (!openTopOnExact) return;
            const list = tab === 'buyers' ? this.marketRadar.buyers : this.marketRadar.competitors;
            if (list.length === 1) {
                if (tab === 'buyers') await this.openBuyerDashboard(list[0].buyer_name);
                else await this.openCompetitorDossier(list[0].winner_name);
            }
        },

        backToRadarLists() {
            this.mobileTab = (this.previousRadarTab && !['company', 'buyer'].includes(this.previousRadarTab))
                ? this.previousRadarTab
                : (this.mobileTab === 'buyer' ? 'buyers' : 'competitors');
            this.syncUrl('push');
        },

        async openCompetitorDossier(winnerName, yearOverride = undefined, natureOverride = undefined, opts = {}) {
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
            if (!opts?.preserveSubFilters) {
                this.competitorSourceFilter = this.radarFilters.sourceType || 'all';
                this.companyNatureFilter = 'all';
                this.companyMonthFilter = null;
                this.companyAmountBandFilter = null;
                this.companyDevisBandFilter = null;
                this.companyDiscountBandFilter = null;
                this.companyBuyerSearch = '';
                this.companyBuyerSort = 'total_mad';
                this.companyBuyerSortDir = 'desc';
                this.companyBuyersShowAll = false;
                this.companyWinSearch = '';
                this.companyWinSort = 'date';
                this.companyWinSortDir = 'desc';
                this.companySubTab = 'overview';
            }
            this.compareCompetitor = null;
            this.compareTargetName = '';
            if (yearOverride !== undefined) {
                this.competitorYear = yearOverride;
                if (!opts?.isAutoFallback) this.competitorAutoFallback = null;
            } else if (isDifferentCompany) {
                this.competitorYear = defaultRadarFiscalYear();
                this.competitorAutoFallback = null;
            }
            if (natureOverride !== undefined) {
                this.competitorNatureScope = natureOverride || 'all';
            } else if (isDifferentCompany) {
                this.competitorNatureScope = 'all';
            }
            this.syncUrl('push');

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
                    const data = await res.json();
                    // If a company stopped winning in the default current year, auto-fallback once to its last active year
                    // with an explicit inline banner so the dashboard is immediately useful instead of blank.
                    if (
                        yearOverride === undefined
                        && !opts?.isAutoFallback
                        && data
                        && data.inactive_in_year
                        && data.last_active_year
                        && Number(data.last_active_year) !== Number(this.competitorYear)
                    ) {
                        this.competitorAutoFallback = {
                            fromYear: Number(data.requested_year || this.competitorYear),
                            toYear: Number(data.last_active_year),
                            lastAwardDate: data.last_award_date || null,
                        };
                        await this.openCompetitorDossier(cleanName, Number(data.last_active_year), natureOverride, {
                            ...opts,
                            isAutoFallback: true,
                            preserveSubFilters: true,
                        });
                        return;
                    }
                    this.selectedCompetitor = data;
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
            const oppQ = (this.oppFilters?.q || '').trim();
            const radKw = (this.radarFilters?.keyword || '').trim();
            if (oppQ || radKw) n += 1;
            if ((this.radarFilters?.buyer || '').trim()) n += 1;
            if ((this.radarFilters?.winner || '').trim()) n += 1;
            if (this.radarFilters?.nature && this.radarFilters.nature !== 'all') n += 1;
            const win = Number(this.oppFilters?.window || 12);
            const per = this.radarFilters?.period || 'all';
            const mode = this.oppFilters?.mode || 'rolling';
            if (mode !== 'rolling' || win !== 12 || (per !== 'all' && per !== '12m')) n += 1;
            if (this.oppFilters?.level && this.oppFilters.level !== 'segment') n += 1;
            if (this.oppFilters?.scope && this.oppFilters.scope !== 'profile' && (this.oppFilters?.profileId || '') !== 'all') n += 1;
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

        async openBuyerDashboard(buyerName, yearOverride = undefined, opts = {}) {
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
            if (!opts?.preserveSubFilters) {
                this.buyerSubTab = 'winners';
                this.buyerSectorFilter = 'all';
                this.buyerMonthFilter = null;
                this.buyerAmountBandFilter = null;
                this.buyerDevisBandFilter = null;
                this.buyerDiscountBandFilter = null;
                this.buyerAwardSearch = '';
                this.buyerAwardSort = 'date';
                this.buyerAwardSortDir = 'desc';
                this.buyerExpandedLine = 0;
            }
            const isDifferentBuyer = (this.selectedBuyer?.buyer_name || '') !== cleanName;
            if (yearOverride !== undefined) this.buyerDashboardYear = yearOverride;
            else if (isDifferentBuyer) this.buyerDashboardYear = defaultRadarFiscalYear();
            this.selectedBuyer = { buyer_name: cleanName };
            this.syncUrl('push');
            const yr = this.buyerDashboardYear !== null && this.buyerDashboardYear !== undefined ? this.buyerDashboardYear : 0;
            const st = this.radarFilters.sourceType || 'all';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(cleanName)}?year=${encodeURIComponent(yr)}&source_type=${encodeURIComponent(st)}`);
                if (res.ok) {
                    this.selectedBuyer = await res.json();
                    this.buyerChartMetric = this.selectedBuyer?.default_metric || 'mad';
                    this.syncBuyerOutcomeTab();
                } else {
                    this.selectedBuyer = { buyer_name: cleanName, found: false, lignes_budgetaires: [], ao_awards: [], awaiting_tenders: [], outcome_tenders: [] };
                    this.syncBuyerOutcomeTab();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement dashboard acheteur.', 'error');
            } finally {
                this.buyerDossierLoading = false;
            }
        },

        setBuyerAwardSort(key) {
            if (this.buyerAwardSort === key) {
                this.buyerAwardSortDir = this.buyerAwardSortDir === 'desc' ? 'asc' : 'desc';
                return;
            }
            this.buyerAwardSort = key;
            this.buyerAwardSortDir = key === 'devis' ? 'asc' : 'desc';
        },

        _parseFrDateNum(ddmmyyyy) {
            const m = String(ddmmyyyy || '').match(/^(\d{2})\/(\d{2})\/(\d{4})$/);
            return m ? Number(`${m[3]}${m[2]}${m[1]}`) : 0;
        },

        get filteredBuyerAwards() {
            const list = this.selectedBuyer?.recent_awards || [];
            const sec = this.buyerSectorFilter;
            const mo = this.buyerMonthFilter;
            const band = this.buyerAmountBandFilter;
            const dBand = this.buyerDevisBandFilter;
            const discBand = this.buyerDiscountBandFilter;
            const q = String(this.buyerAwardSearch || '').trim().toLowerCase();
            const filtered = list.filter((w) => {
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
            const sortKey = this.buyerAwardSort || 'date';
            const dir = this.buyerAwardSortDir === 'asc' ? 1 : -1;
            const valAmt = (x) => (Number(x?.amount_ttc || 0) > 0 ? Number(x.amount_ttc) : Number(x?.estimation_mad || 0));
            const auditScore = (x) => {
                let s = 0;
                const src = String(x?.art91_classification_source || '').toLowerCase();
                const ms = String(x?.legal_nature_match_status || x?.suggested_match_status || '').toLowerCase();
                if (!x?.legal_nature_code || x.legal_nature_code === 'unresolved' || src === 'unresolved') s += 3;
                if (x?.art91_is_tentative || ms === 'review' || src === 'yaml_review' || src === 'near_fallback') s += 2;
                if (x?.multi_nature_flag) s += 1;
                return s;
            };
            return [...filtered].sort((a, b) => {
                if (sortKey === 'amount') {
                    const diff = valAmt(a) - valAmt(b);
                    if (diff !== 0) return diff * dir;
                    return (this._parseFrDateNum(b.awarded_at) - this._parseFrDateNum(a.awarded_at));
                }
                if (sortKey === 'devis') {
                    const da = a.devis_count !== null && a.devis_count !== undefined ? Number(a.devis_count) : null;
                    const db = b.devis_count !== null && b.devis_count !== undefined ? Number(b.devis_count) : null;
                    if (da === null && db !== null) return 1;
                    if (da !== null && db === null) return -1;
                    if (da !== null && db !== null && da !== db) return (da - db) * dir;
                    return valAmt(b) - valAmt(a);
                }
                if (sortKey === 'audit') {
                    const sa = auditScore(a);
                    const sb = auditScore(b);
                    if (sa !== sb) return (sa - sb) * dir;
                    return valAmt(b) - valAmt(a);
                }
                const dDiff = this._parseFrDateNum(a.awarded_at) - this._parseFrDateNum(b.awarded_at);
                if (dDiff !== 0) return dDiff * dir;
                return valAmt(b) - valAmt(a);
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
                    this.syncBuyerOutcomeTab();
                } else {
                    this.selectedBuyer = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [], awaiting_tenders: [], outcome_tenders: [] };
                    this.syncBuyerOutcomeTab();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur ouverture dossier acheteur.', 'error');
            } finally {
                this.buyerDossierLoading = false;
            }
        },

        async openAwardModal(awardId, rowFallback = null) {
            if (!awardId) return;
            this.awardModalOpen = true;
            this.awardModalLoading = true;
            this.awardModalLinesOpen = false;
            this.awardModalData = null;
            try {
                const res = await window.BergagAPI.get(`/api/analytics/awards/${encodeURIComponent(awardId)}`);
                if (res.ok) {
                    const payload = await res.json();
                    const aw = payload?.award || {};
                    let merged = {
                        ...(rowFallback || {}),
                        ...aw,
                        tender_id: payload?.tender_id || aw?.portal_id || rowFallback?.tender_id || null,
                        award_id: payload?.award_id || aw?.award_id || awardId,
                        source_type: rowFallback?.source_type || aw?.source_type || 'bdc',
                        awarded_at: rowFallback?.awarded_at || (aw?.published_at ? String(aw.published_at).slice(0, 10) : ''),
                    };
                    let lines = this._dedupeLineItems(aw?.line_items || rowFallback?.line_items_preview || []);
                    if (payload?.linked && payload?.tender_id) {
                        try {
                            const tRes = await window.BergagAPI.get(`/api/tenders/${payload.tender_id}`);
                            if (tRes.ok) {
                                const tData = await tRes.json();
                                merged = {
                                    ...merged,
                                    title: tData.title || merged.title,
                                    reference: tData.reference || merged.reference,
                                    buyer_name: tData.buyer_name || merged.buyer_name,
                                    source_type: tData.source_type || merged.source_type,
                                    detail_snippet: merged.detail_snippet || '',
                                };
                                if (Array.isArray(tData.line_items) && tData.line_items.length > 0) {
                                    lines = this._dedupeLineItems(tData.line_items);
                                }
                            }
                        } catch (e) {}
                    }
                    merged.line_items_preview = lines;
                    merged.line_items_total = Number(rowFallback?.line_items_total || lines.length || 0);
                    this.awardModalData = merged;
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
                Alpine.store('app').showToast('Génération du PDF A4 en cours...', 'info');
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
                const filename = mFn ? mFn[1] : `Mostachar_${entityType}.pdf`;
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
                Alpine.store('app').showToast(`PDF téléchargé : ${filename}`, 'success');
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
            this.radarShareAllowPeriodSwitch = false;
            this.radarShareIncludeArt91 = true;
            this.radarShareIncludeActiveTenders = true;
            this.radarShareAllowPdf = true;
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
                    nature: this.radarShareEntityType === 'company' ? (this.competitorNatureScope || 'all') : null,
                    expires_hours: Number(this.radarShareExpiryHours || 168),
                    label: this.radarShareLabel.trim() || null,
                    pin: this.radarSharePin.trim() || null,
                    allow_period_switch: Boolean(this.radarShareAllowPeriodSwitch),
                    include_art91: Boolean(this.radarShareIncludeArt91),
                    include_active_tenders: Boolean(this.radarShareIncludeActiveTenders),
                    allow_pdf: Boolean(this.radarShareAllowPdf),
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
                Alpine.store('app').showToast('Lien de partage copié !', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Lien créé — copiez-le ci-dessous.', 'info');
            }
        },

        async openSegmentationTab() {
            this.mobileTab = 'segments';
            this.syncUrl('push');
            await this.fetchSegmentation(false);
        },

        async fetchSegmentation(force = false) {
            const params = new URLSearchParams({
                source_type: this.radarFilters.sourceType || 'all',
            });
            if (this.radarFilters.keyword.trim()) params.set('keyword', this.radarFilters.keyword.trim());
            if (this.radarFilters.nature && this.radarFilters.nature !== 'all') params.set('nature', this.radarFilters.nature);
            const period = String(this.radarFilters.period || '');
            const segYrMatch = period.match(/^year_(\d{4})$/);
            if (period === '3m') params.set('months', '3');
            else if (period === '6m') params.set('months', '6');
            else if (period === '12m') params.set('months', '12');
            else if (period === '24m') params.set('months', '24');
            else if (segYrMatch) params.set('year', segYrMatch[1]);

            const key = params.toString();
            if (!force && this.segmentationData && this._segCacheKey === key) return;
            if (!force) {
                try {
                    const segStoreKey = window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey('bergag_radar_seg_cache_v1') : 'bergag_radar_seg_cache_v1';
                    const rawSeg = localStorage.getItem(segStoreKey);
                    const segObj = rawSeg ? JSON.parse(rawSeg) : null;
                    const knownEp = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                    const epochOk = !knownEp || !segObj?.radarEpoch || segObj.radarEpoch === knownEp;
                    if (epochOk && segObj && segObj.data && segObj.key === key && (Date.now() - Number(segObj.ts || 0)) < 240000) {
                        this.segmentationData = segObj.data;
                        this._segCacheKey = key;
                        return;
                    }
                } catch (e) {}
            }
            this.segmentationLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/analytics/segmentation?' + key);
                if (res && res.ok) {
                    const segPayload = await res.json();
                    this.segmentationData = segPayload;
                    this._segCacheKey = key;
                    try {
                        const segStoreKey = window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey('bergag_radar_seg_cache_v1') : 'bergag_radar_seg_cache_v1';
                        const ep = window.BergagAPI?.getKnownRadarEpoch?.() || '';
                        localStorage.setItem(segStoreKey, JSON.stringify({ ts: Date.now(), radarEpoch: ep, key, data: segPayload }));
                    } catch (e) {}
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
                locked_captive: { label: 'Captif', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' },
                ao_imminent: { label: 'Art. 91', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' },
                open_competitive: { label: 'Ouvert', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' },
                high_volume_ao: { label: 'AO', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
                standard: { label: 'Standard', cls: 'bg-slate-800 text-slate-300 border-slate-700' },
            } : {
                price_fighter: { label: 'Forte concurrence', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
                captive_specialist: { label: 'Captif', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' },
                balanced: { label: 'Équilibré', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' },
                ao_specialist: { label: 'Spéc. AO', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
                unknown: { label: 'Partiel', cls: 'bg-slate-800 text-slate-300 border-slate-700' },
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
