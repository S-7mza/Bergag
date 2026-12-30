/**
 * Dedicated Pre-Sales AI Analysis Page Controller (Mostachar Analysis Engine v3.0).
 * Consumes GET /api/tenders/{id}/ai-v3/report, POST /api/tenders/{id}/ai-auto/run,
 * PATCH /api/tenders/{id}/ai-v3/documents/{doc_id}, and falls back to /ao-brief.
 */
function offerAnalysisPage(portalId) {
    return {
        portalId: Number(portalId),
        loading: true,
        error: null,
        runError: '',
        runErrorReason: '',
        manualPromptLoading: false,
        running: false,
        runningMsg: '',
        runningProgress: 0,
        runningElapsed: 0,
        _runTimer: null,
        // Phase 3: single server-driven 8px progress bar state
        serverRun: null,
        activeRunId: null,
        _serverRunEs: null,
        _serverRunPoll: null,
        _serverVisHandler: null,
        _serverTickTimer: null,
        _serverClockOffsetMs: 0,
        _barMaxPct: 0,
        _lastEtaText: '',
        _lastEtaUpdatedAt: 0,
        _lastUnitsKey: '',
        _lastUnitsChangedAt: 0,
        _lastAnnouncedStage: '',
        stageAnnouncement: '',
        barNowTick: 0,
        cancelConfirmOpen: false,
        _wakeLock: null,
        iosHintDismissed: false,
        verdictAnswers: {},
        updatingDocId: null,
        headerMenuOpen: false,
        historyOpen: false,
        metaOpen: false,
        nogoModalOpen: false,
        dceModalOpen: false,
        dceModalUrl: '',
        dceModalUploadEndpoint: '',
        dceModalDetail: '',
        dceUploading: false,
        dceUploadError: '',
        dceUploadPct: 0,
        dceUploadPhase: '',
        dceUploadMeta: '',
        dceGuideOpen: (typeof localStorage === 'undefined' || localStorage.getItem('mostachar_dce_guide_collapsed_v1') !== '1'),
        showFullTitle: false,
        versionHistory: [],

        activeTab: 'synthesis', // synthesis | documents | pricing | risks | audit
        qaFilter: 'all',
        expandedQa: {},
        expandedDocGuide: {},
        auditView: 'sections', // sections | markdown | json
        openSectionId: 'executive_decision',

        tender: null,
        report: null,
        selectedMode: null, // null (auto) | 'pre_bid' | 'post_mortem'
        isPostMortemEligible: false,
        isClosedPendingAward: false,
        postMortemEconomics: null,
        prebidCorridor: null,
        pricingLimits: null,
        procurementEpisode: null,
        dbSyncSuggestions: [],
        staleSections: [],
        syncingAoDetails: false,

        // BPDE Vision AI verify & manual override state
        bpdePagesSpec: '',
        bpdeVisionLoading: false,
        bpdeVisionResult: null,
        bpdeSaving: false,
        bpdeRestoring: false,
        selectedScenarioIdx: 1,
        devisMenuOpen: false,
        devisDownloading: '',
        bpdeRepricing: false,
        bpdeEditMode: false,
        bpdeDraftRows: [],
        bpdeFeedback: '',
        bpdeFeedbackIsError: false,
        avisVisionLoading: false,
        avisVisionResult: null,
        timelineFilter: 'all',
        timelineT0Override: '',
        selectedTimelineId: null,
        timelineOpen: true,
        timelineLedgerTab: 'calendar', // 'calendar' | 'cashflow'
        activeLens: (typeof localStorage !== 'undefined' && localStorage.getItem('ms_analysis_lens')) || 'all',

        // Parametric Cost & Moroccan Scenario Simulator state (v3.1)
        simParams: {
            tjm_grid_ht: { junior: 600, confirmed: 1000, senior: 1500, lead: 2000 },
            jh_multiplier: 1.0,
            overhead_multiplier: 1.0,
            infra_multiplier: 1.0,
            discount_pct: 0.0,
            payment_days: 90,
            warranty_months: 12,
            retenue_garantie_pct: 0.0,
            archetype_overrides: {},
        },
        activePresetCode: 'baseline',
        savedScenarios: [],
        newScenarioName: '',
        savingScenarios: false,
        savingDefaultTjm: false,
        // Guided Per-BPDE Line Simulator & PDF Evidence state
        bpdeSimIdx: 0,
        bpdeSimEvidenceByRef: {},
        bpdeSimPlansByRef: {},
        bpdeSimLoadingEvidence: false,
        bpdeSimAnalyzingRef: null,
        bpdeSimError: '',
        bpdeSimExcerptsOpen: false,
        bpdeSimRequirementsOpen: false,
        bpdeSimDraftPuHt: '',
        bpdeSimDraftNote: '',
        bpdeSimValidating: false,
        bpdeSimDriversOpen: false,
        bpdeSimRecalculating: false,
        bpdeSimDriverDraft: {
            service_archetype: 'tma_corrective_evolutive',
            duration_months: 12,
            complexity: 'M',
            sla_tier: 'standard',
            tickets_per_month: 8,
            evolutive_jh: 50,
            module_count: 4,
            integration_count: 2,
            include_transition: true,
            include_reversibility: false,
            include_warranty: true,
            include_training: false,
            utilization_pct: 78,
            overhead_pct: 12,
            risk_buffer_pct: 15,
        },
        // PDF & Vector Document Register verification state
        verifyingDocs: false,
        verifyDocsError: '',
        docTierFilter: 'all',
        docPriorityOnly: false,
        // Inline Vault upload / confirm modal state (Tab 2 <-> Hub bridge)
        inlineVaultDoc: null,
        inlineVaultReplaceId: null,
        inlineVaultFile: null,
        inlineVaultScope: 'vault',
        inlineVaultSignedFinal: false,
        inlineVaultUploading: false,
        confirmingVaultDocId: null,
        // Dedicated per-AO/BDC Preparation Folder & Interactive Document/Devis Wizard
        prepFolder: null,
        prepFolderLoading: false,
        docWizardOpen: false,
        docWizardLoading: false,
        docWizardSubmitting: false,
        docWizardDoc: null,
        docWizardCtx: null,
        docWizardFormat: 'pdf',
        docWizardSelectedScenarioKey: null,
        docWizardCustomMargin: 25,
        docWizardMarginBasis: 'selling_price',
        docWizardFields: {},
        docWizardSyncActe: true,
        docWizardResult: null,
        docWizardError: '',
        // Progressive disclosure toggles (simple view first!)
        pmDetailsOpen: false,
        simAdvancedOpen: false,
        pmHypExpanded: {},
        episodeExpanded: false,
        runMeta: null,
        evidenceOverrides: {},
        priceEvidence: [],
        priceEvidenceSummary: null,
        priceEvidenceLoading: false,
        researchingPrices: false,
        researchError: '',
        researchQuery: '',
        showAddQuote: false,
        savingQuote: false,
        newQuote: {
            query_ref: '',
            supplier_name: '',
            price_raw: '',
            tax_basis: 'HT',
            match_type: 'exact',
            availability: 'in_stock',
            source_url: '',
            is_written_quote: true,
        },
        aiAutoStatus: null,
        aoBrief: null,
        targetMarginPct: 25,

        async init() {
            this.loading = true;
            this.error = null;
            // Default lens from user's functional_role when no manual preference is saved
            try {
                const savedLens = localStorage.getItem('ms_analysis_lens');
                if (!savedLens) {
                    const frole = Alpine.store('app')?.currentUser?.functional_role || '';
                    const lensMap = {
                        dg_admin: 'gm',
                        cfo_finance: 'cfo',
                        bid_manager: 'presales',
                        hr_compliance: 'compliance',
                        tech_lead: 'presales',
                    };
                    if (lensMap[frole]) this.activeLens = lensMap[frole];
                }
            } catch {}
            try {
                const initUrlParams = new URLSearchParams(window.location.search || '');
                const urlMode = String(initUrlParams.get('mode') || '').trim().toLowerCase();
                if (urlMode === 'pre_bid' || urlMode === 'post_mortem') {
                    this.selectedMode = urlMode;
                }
                const reportUrl = this.selectedMode
                    ? `/api/tenders/${this.portalId}/ai-v3/report?mode=${encodeURIComponent(this.selectedMode)}`
                    : `/api/tenders/${this.portalId}/ai-v3/report`;
                const histPromise = window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/history`).catch(() => null);
                const [tenderRes, reportRes, statusRes, briefRes] = await Promise.all([
                    window.BergagAPI.get(`/api/tenders/${this.portalId}?fast=true`).catch(() => null),
                    window.BergagAPI.get(reportUrl).catch(() => null),
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-auto/status`).catch(() => null),
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-brief`).catch(() => null),
                ]);

                histPromise.then(async (histRes) => {
                    if (histRes && histRes.ok) {
                        const hd = await histRes.json();
                        this.versionHistory = Array.isArray(hd?.versions) ? hd.versions : [];
                    }
                }).catch(() => {});
                this.loadPriceEvidence();
                this.loadPrepFolder();

                if (tenderRes && tenderRes.ok) {
                    this.tender = await tenderRes.json();
                } else if (tenderRes && tenderRes.status === 404) {
                    this.error = `Offre #${this.portalId} introuvable.`;
                    return;
                }

                if (reportRes && reportRes.ok) {
                    const data = await reportRes.json();
                    if (data && data.procurement_episode) {
                        this.procurementEpisode = data.procurement_episode;
                    }
                    this.isPostMortemEligible = Boolean(data?.is_post_mortem_eligible);
                    this.isClosedPendingAward = Boolean(data?.is_closed_pending_award);
                    if (data?.post_mortem_economics) {
                        this.postMortemEconomics = data.post_mortem_economics;
                    }
                    if (data?.prebid_corridor) {
                        this.prebidCorridor = data.prebid_corridor;
                    }
                    if (data?.pricing_limits) {
                        this.pricingLimits = data.pricing_limits;
                    }
                    this.dbSyncSuggestions = Array.isArray(data?.db_sync_suggestions) ? data.db_sync_suggestions : [];
                    this.staleSections = Array.isArray(data?.stale_sections) ? data.stale_sections : [];
                    if (!this.selectedMode) {
                        this.selectedMode = this.isPostMortemEligible ? 'post_mortem' : 'pre_bid';
                    }
                    if (data && data.available && data.report) {
                        this.report = data.report;
                        this.runMeta = {
                            run_id: data.run_id,
                            model: data.model,
                            schema_version: data.schema_version,
                            created_at: data.created_at,
                            request_spans: data.request_spans || null,
                        };
                        const m = Number(data.report?.commercial_analysis?.target_margin_pct);
                        if (Number.isFinite(m) && m >= 5 && m <= 60) {
                            this.targetMarginPct = m;
                        }
                        this.initSimulatorFromReport();
                    }
                    if (data?.bpde_auto_eligible && !this._bpdeAutoTriggered) {
                        this._bpdeAutoTriggered = true;
                        setTimeout(() => this.runAutoBpdeVerifyAndReprice(), 250);
                    }
                }
                this.loadSavedScenarios();
                if (!this.procurementEpisode && this.tender?.attribution_outcome?.procurement_episode) {
                    this.procurementEpisode = this.tender.attribution_outcome.procurement_episode;
                }

                if (statusRes && statusRes.ok) {
                    this.aiAutoStatus = await statusRes.json();
                }

                if (briefRes && briefRes.ok) {
                    const b = await briefRes.json();
                    if (b && (b.summary || b.decision)) {
                        this.aoBrief = b;
                    }
                }

                if (!this.report && this.aoBrief?.summary) {
                    this.activeTab = 'audit';
                    this.auditView = 'markdown';
                }

                // Phase 3: ?run_id=... attaches straight to the server-owned run bar on /dossier/{id}/analyse
                const urlParams = new URLSearchParams(window.location.search);
                const urlRunId = urlParams.get('run_id');
                if (urlRunId) {
                    this.activeRunId = urlRunId;
                    this.loading = false;
                    await this.attachServerRun(urlRunId);
                    return;
                }
                // Support ?autorun=1 (direct launch) & ?watching=1 (poll background run started by Mostachar AI)
                if (urlParams.get('autorun') === '1' && !this.report && !this.running) {
                    urlParams.delete('autorun');
                    const cleanQs = urlParams.toString();
                    window.history.replaceState({}, '', window.location.pathname + (cleanQs ? `?${cleanQs}` : '') + window.location.hash);
                    this.loading = false;
                    await this.runAnalysis(false);
                    return;
                }
                if (urlParams.get('watching') === '1' && !this.report) {
                    urlParams.delete('watching');
                    const cleanQs = urlParams.toString();
                    window.history.replaceState({}, '', window.location.pathname + (cleanQs ? `?${cleanQs}` : '') + window.location.hash);
                    this.loading = false;
                    this.running = true;
                    this.runningMsg = 'Analyse lancée en arrière-plan depuis Mostachar AI…';
                    this.pollForAnalysisResult();
                    return;
                }
            } catch (e) {
                this.error = "Impossible de charger le rapport d'analyse avant-vente.";
            } finally {
                this.loading = false;
            }
        },

        startRunProgressTimer(initialMsg) {
            this.stopRunProgressTimer();
            this.running = true;
            if (initialMsg) this.runningMsg = initialMsg;
            if (!this._lastUnitsChangedAt) this._lastUnitsChangedAt = Date.now();
            this._serverTickTimer = setInterval(() => {
                this.barNowTick += 1;
            }, 1000);
        },

        stopRunProgressTimer() {
            if (this._runTimer) {
                clearInterval(this._runTimer);
                this._runTimer = null;
            }
            if (this._serverTickTimer) {
                clearInterval(this._serverTickTimer);
                this._serverTickTimer = null;
            }
        },

        _stopServerRunWatchers() {
            if (this._serverRunEs) {
                try { this._serverRunEs.close(); } catch (_) {}
                this._serverRunEs = null;
            }
            if (this._serverRunPoll) {
                clearTimeout(this._serverRunPoll);
                this._serverRunPoll = null;
            }
            if (this._serverVisHandler) {
                document.removeEventListener('visibilitychange', this._serverVisHandler);
                this._serverVisHandler = null;
            }
            this.stopRunProgressTimer();
        },

        _serverNowMs() {
            return Date.now() + (this._serverClockOffsetMs || 0);
        },

        _applyServerSnapshot(snap) {
            if (!snap || typeof snap !== 'object') return;
            if (this.serverRun && Number(snap.seq || 0) < Number(this.serverRun.seq || 0)) return;
            if (snap.server_now) {
                const srvMs = Date.parse(snap.server_now);
                if (Number.isFinite(srvMs)) {
                    this._serverClockOffsetMs = srvMs - Date.now();
                }
            }
            // Detect unit movement for the 10s shimmer rule
            const activeSt = (snap.stages || []).find((s) => s.state === 'running');
            const uKey = activeSt && activeSt.units
                ? `${activeSt.id}:${activeSt.units.file || ''}:${activeSt.units.done || 0}:${activeSt.units.total || 0}`
                : (activeSt ? `${activeSt.id}:nouni` : `status:${snap.status}`);
            if (uKey !== this._lastUnitsKey) {
                this._lastUnitsKey = uKey;
                this._lastUnitsChangedAt = Date.now();
            }
            // Screen-reader announcement ONLY on stage transitions
            const stageAnnKey = activeSt ? `${activeSt.id}:running` : `status:${snap.status}`;
            if (stageAnnKey !== this._lastAnnouncedStage) {
                this._lastAnnouncedStage = stageAnnKey;
                const stageLbls = { eligibilite: 'Éligibilité', prix: 'Prix', dossier: 'Dossier' };
                if (activeSt) {
                    this.stageAnnouncement = `Étape en cours : ${stageLbls[activeSt.id] || activeSt.id}`;
                } else if (snap.status === 'ok') {
                    this.stageAnnouncement = 'Analyse terminée.';
                } else if (snap.status === 'incomplete') {
                    this.stageAnnouncement = 'Analyse incomplète : pièces obligatoires non vérifiées.';
                } else if (snap.status === 'stopped') {
                    this.stageAnnouncement = 'Analyse arrêtée. Vous pouvez reprendre.';
                } else if (snap.status === 'cancelled') {
                    this.stageAnnouncement = 'Analyse annulée.';
                } else if (snap.status === 'error') {
                    this.stageAnnouncement = 'Analyse interrompue par une erreur.';
                }
            }
            // Coarse ETA updated at most every 10 seconds
            const nowMs = Date.now();
            if (snap.eta_s != null && (nowMs - this._lastEtaUpdatedAt >= 10000 || !this._lastEtaText)) {
                this._lastEtaText = this.formatCoarseEta(snap.eta_s);
                this._lastEtaUpdatedAt = nowMs;
            }
            this.serverRun = snap;
            this.running = ['queued', 'running'].includes(snap.status);
        },

        formatCoarseEta(etaS) {
            const s = Number(etaS);
            if (!Number.isFinite(s) || s <= 0) return '';
            if (s < 55) return 'Moins d’une minute';
            const mins = Math.max(1, Math.round(s / 60));
            return `Environ ${mins} min`;
        },

        get barExpectedTotalS() {
            const stages = this.serverRun?.stages || [];
            return stages.reduce((acc, s) => acc + Math.max(1, Number(s.expected_s || 15)), 0) || 60;
        },

        get showSingleBar() {
            if (this.dceUploading) return true;
            const st = this.serverRun?.status;
            if (!st) return false;
            if (['stopped', 'incomplete', 'queued', 'running', 'error'].includes(st)) {
                if (st === 'queued' && this.barExpectedTotalS < 10) return false;
                return true;
            }
            return false;
        },

        get analysisMascotClass() {
            if (this.dceUploading) return 'is-researching';
            const st = this.serverRun?.status;
            if (st === 'ok') return 'is-dossier-ready';
            if (st === 'stopped' || st === 'incomplete' || st === 'error') return 'is-uncertain';
            if (st === 'running' || st === 'queued') {
                const activeSt = (this.serverRun?.stages || []).find((s) => s.state === 'running');
                if (activeSt?.id === 'eligibilite') return 'is-researching';
                if (activeSt?.id === 'prix') return 'is-comparing';
                return 'is-thinking';
            }
            return this.running ? 'is-thinking' : 'is-idle';
        },

        toggleDceGuide() {
            this.dceGuideOpen = !this.dceGuideOpen;
            try {
                localStorage.setItem('mostachar_dce_guide_collapsed_v1', this.dceGuideOpen ? '0' : '1');
            } catch (_) {}
        },

        barSegmentWidthPct(stageId) {
            const stages = this.serverRun?.stages || [
                { id: 'eligibilite', expected_s: 20 },
                { id: 'prix', expected_s: 30 },
                { id: 'dossier', expected_s: 15 },
            ];
            const total = stages.reduce((a, s) => a + Math.max(1, Number(s.expected_s || 15)), 0) || 1;
            const target = stages.find((s) => s.id === stageId);
            if (!target) return 33.3;
            return Math.round((Math.max(1, Number(target.expected_s || 15)) / total) * 1000) / 10;
        },

        barStageFraction(stage) {
            if (!stage) return 0;
            if (stage.state === 'done') return 1;
            if (stage.state === 'incomplete') return 1;
            if (stage.state !== 'running') return 0;
            const _tick = this.barNowTick; // reactive dependency
            void _tick;
            if (stage.units && Number(stage.units.total || 0) > 0) {
                return Math.min(0.98, Math.max(0, Number(stage.units.done || 0) / Number(stage.units.total)));
            }
            if (stage.started_at) {
                const startMs = Date.parse(stage.started_at);
                const expS = Math.max(5, Number(stage.expected_s || 20));
                if (Number.isFinite(startMs)) {
                    const elapsedS = Math.max(0, (this._serverNowMs() - startMs) / 1000);
                    // Uncountable work eases smoothly toward 0.90; completes ONLY on server event
                    return Math.min(0.90, 1 - Math.exp(-elapsedS / (expS * 0.65)));
                }
            }
            return 0.08;
        },

        get barTotalPct() {
            const _tick = this.barNowTick;
            void _tick;
            if (this.dceUploading) {
                const raw = Math.min(100, Math.max(0, Number(this.dceUploadPct || 0)));
                return Math.round(raw);
            }
            const sr = this.serverRun;
            if (!sr) return 0;
            if (sr.status === 'ok') return 100;
            if (sr.status === 'incomplete') return 100;
            const stages = sr.stages || [];
            const totalW = stages.reduce((a, s) => a + Math.max(1, Number(s.expected_s || 15)), 0) || 1;
            let acc = 0;
            for (const st of stages) {
                const w = Math.max(1, Number(st.expected_s || 15));
                acc += w * this.barStageFraction(st);
            }
            const rawPct = Math.min(99, (acc / totalW) * 100);
            if (rawPct > this._barMaxPct) this._barMaxPct = rawPct;
            return Math.round(this._barMaxPct);
        },

        get barIsShimmering() {
            const _tick = this.barNowTick;
            void _tick;
            if (this.dceUploading) return false;
            const st = this.serverRun?.status;
            if (st === 'queued') return true;
            if (st !== 'running') return false;
            return (Date.now() - (this._lastUnitsChangedAt || Date.now())) >= 10000;
        },

        get barIsSlow() {
            const _tick = this.barNowTick;
            void _tick;
            const sr = this.serverRun;
            if (!sr || sr.status !== 'running') return false;
            const active = (sr.stages || []).find((s) => s.state === 'running');
            if (!active || !active.started_at) return false;
            const elapsedS = (this._serverNowMs() - Date.parse(active.started_at)) / 1000;
            return Number.isFinite(elapsedS) && elapsedS > Math.max(15, Number(active.expected_s || 20) * 1.4);
        },

        get barLine1() {
            if (this.dceUploading) return 'Envoi du DCE. Gardez cette page ouverte.';
            const sr = this.serverRun;
            if (!sr) return '';
            if (sr.status === 'queued') return 'En file d’attente. Vous pouvez quitter.';
            if (sr.status === 'stopped') {
                const active = (sr.stages || []).find((s) => s.state === 'running' && s.units);
                if (active && active.units && Number(active.units.done || 0) > 0) {
                    return `La lecture s’est arrêtée à la page ${active.units.done}.`;
                }
                return 'La lecture s’est arrêtée.';
            }
            if (sr.status === 'incomplete') return 'Pièces obligatoires non vérifiées.';
            if (sr.status === 'cancelled') return 'Analyse annulée.';
            if (sr.status === 'error') return sr.error_message || 'Une erreur est survenue.';
            if (this.barIsSlow) return 'Plus long que prévu, toujours en cours.';
            const active = (sr.stages || []).find((s) => s.state === 'running');
            if (!active) return 'Préparation de l’analyse…';
            if (active.units && Number(active.units.total || 0) > 0) {
                const fLbl = active.units.file || 'document';
                return `Lecture du ${fLbl}, page ${active.units.done || 0} sur ${active.units.total}`;
            }
            if (active.detail) return active.detail;
            const verbs = {
                eligibilite: 'Vérification des règles et de l’éligibilité…',
                prix: 'Extraction BPDE, prix marché & calcul du corridor…',
                dossier: 'Vérification des pièces obligatoires…',
            };
            return verbs[active.id] || 'Analyse en cours…';
        },

        get barLine2() {
            if (this.dceUploading) return '';
            const sr = this.serverRun;
            if (!sr || sr.status !== 'running') return '';
            return this._lastEtaText ? `${this._lastEtaText}. Vous pouvez quitter.` : 'Vous pouvez quitter.';
        },

        get barLine3() {
            if (this.dceUploading) return '';
            const findings = this.serverRun?.findings || [];
            if (!findings.length) return '';
            const last = findings[findings.length - 1];
            if (!last || !last.label) return '';
            const loc = last.file ? ` (${last.file}${last.page ? `, p. ${last.page}` : ''})` : '';
            return `Trouvé : ${last.label}${last.value ? ` — ${last.value}` : ''}${loc}`;
        },

        get barAriaValueText() {
            return [this.barLine1, this.barLine2].filter(Boolean).join('. ');
        },

        stageCardState(stageId) {
            const sr = this.serverRun;
            if (!sr) return this.report ? 'prêt' : 'aperçu';
            const st = (sr.stages || []).find((s) => s.id === stageId);
            if (!st) return 'en attente';
            if (st.state === 'done') return 'prêt';
            if (st.state === 'running') return sr.status === 'stopped' ? 'arrêté' : 'en cours';
            if (st.state === 'incomplete' || (sr.status === 'incomplete' && stageId === 'dossier')) return 'à vérifier';
            return 'en attente';
        },

        stageCardBadgeClass(stageId) {
            const lbl = this.stageCardState(stageId);
            if (lbl === 'prêt') return 'bg-emerald-500/15 border-emerald-500/40 text-emerald-300';
            if (lbl === 'en cours') return 'bg-cyan-500/15 border-cyan-500/40 text-cyan-200';
            if (lbl === 'arrêté' || lbl === 'à vérifier') return 'bg-amber-500/15 border-amber-500/45 text-amber-200';
            return 'bg-slate-800 border-slate-700 text-slate-400';
        },

        get deadlineCountdownText() {
            const raw = this.tender?.deadline_at;
            if (!raw) return '';
            const dMs = Date.parse(raw);
            if (!Number.isFinite(dMs)) return '';
            const diffDays = Math.ceil((dMs - Date.now()) / 86400000);
            if (diffDays < 0) return 'Clôturé';
            if (diffDays === 0) return 'Clôture aujourd’hui';
            return `Clôture : J-${diffDays}`;
        },

        get showIosPushHint() {
            if (this.iosHintDismissed) return false;
            try {
                if (localStorage.getItem('ms_ios_hint_dismissed') === '1') return false;
            } catch (_) {}
            const ua = (typeof navigator !== 'undefined' ? navigator.userAgent : '') || '';
            const isIos = /iPhone|iPad|iPod/i.test(ua);
            const standalone = Boolean(typeof window !== 'undefined' && (window.navigator?.standalone === true || window.matchMedia?.('(display-mode: standalone)')?.matches));
            return isIos && !standalone;
        },

        dismissIosPushHint() {
            this.iosHintDismissed = true;
            try { localStorage.setItem('ms_ios_hint_dismissed', '1'); } catch (_) {}
        },

        get optionalQuickPrompt() {
            // Show AT MOST ONE non-blocking prompt: first unanswered yes/no eligibility question, else calendar invite.
            let stored = {};
            try {
                stored = JSON.parse(localStorage.getItem(`ms_verdict_q_${this.portalId}`) || '{}') || {};
            } catch (_) { stored = {}; }
            const merged = { ...stored, ...(this.verdictAnswers || {}) };
            const refs = Array.isArray(this.tender?.ao_detail?.references_requises)
                ? this.tender.ao_detail.references_requises
                : [];
            for (let i = 0; i < refs.length; i += 1) {
                const txt = String(refs[i] || '').trim();
                if (!txt) continue;
                const key = `ref_${i}`;
                if (merged[key] === undefined) {
                    return {
                        kind: 'yesno',
                        key,
                        question: `Disposez-vous de : ${txt.slice(0, 90)} ?`,
                    };
                }
            }
            if (this.tender?.deadline_at && !merged['calendar_done']) {
                const dMs = Date.parse(this.tender.deadline_at);
                if (Number.isFinite(dMs) && dMs > Date.now()) {
                    return {
                        kind: 'calendar',
                        key: 'calendar_done',
                        question: `Ajouter la clôture (${this.deadlineCountdownText || 'échéance'}) au calendrier ?`,
                    };
                }
            }
            return null;
        },

        answerQuickPrompt(key, val) {
            this.verdictAnswers = { ...(this.verdictAnswers || {}), [key]: val };
            try {
                const prev = JSON.parse(localStorage.getItem(`ms_verdict_q_${this.portalId}`) || '{}') || {};
                prev[key] = val;
                localStorage.setItem(`ms_verdict_q_${this.portalId}`, JSON.stringify(prev));
            } catch (_) {}
        },

        async fetchServerRunSnapshot(runId) {
            const rid = runId || this.activeRunId;
            if (!rid) return null;
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-auto/runs/${rid}`);
                if (res && res.ok) {
                    const snap = await res.json();
                    this._applyServerSnapshot(snap);
                    return snap;
                }
            } catch (_) {}
            return null;
        },

        async attachServerRun(runId) {
            this._stopServerRunWatchers();
            this.activeRunId = runId;
            this._barMaxPct = 0;
            this.startRunProgressTimer();
            const initial = await this.fetchServerRunSnapshot(runId);
            const terminal = new Set(['ok', 'incomplete', 'error', 'cancelled', 'stopped']);
            if (initial && terminal.has(initial.status)) {
                this.stopRunProgressTimer();
                if (initial.status === 'ok' || initial.status === 'incomplete') {
                    await this._reloadReportAfterRun();
                }
                return initial;
            }
            return new Promise((resolve) => {
                let settled = false;
                const finish = async (snap) => {
                    if (settled) return;
                    settled = true;
                    this._stopServerRunWatchers();
                    if (snap && (snap.status === 'ok' || snap.status === 'incomplete')) {
                        await this._reloadReportAfterRun();
                    }
                    resolve(snap);
                };
                const onSnap = (snap) => {
                    if (!snap) return;
                    this._applyServerSnapshot(snap);
                    if (terminal.has(snap.status)) finish(snap);
                };
                this._serverVisHandler = async () => {
                    if (document.visibilityState === 'visible' && !settled) {
                        onSnap(await this.fetchServerRunSnapshot(runId));
                    }
                };
                document.addEventListener('visibilitychange', this._serverVisHandler);

                const startPoll = () => {
                    if (settled || this._serverRunPoll) return;
                    const tick = async () => {
                        if (settled) return;
                        onSnap(await this.fetchServerRunSnapshot(runId));
                        if (!settled) this._serverRunPoll = setTimeout(tick, 2500);
                    };
                    this._serverRunPoll = setTimeout(tick, 1200);
                };

                if (typeof EventSource !== 'undefined') {
                    try {
                        const es = new EventSource(`/api/tenders/${this.portalId}/ai-auto/runs/${runId}/events`);
                        this._serverRunEs = es;
                        es.onmessage = (ev) => {
                            try { onSnap(JSON.parse(ev.data)); } catch (_) {}
                        };
                        es.onerror = () => {
                            try { es.close(); } catch (_) {}
                            if (this._serverRunEs === es) this._serverRunEs = null;
                            startPoll();
                        };
                    } catch (_) {
                        startPoll();
                    }
                } else {
                    startPoll();
                }
            });
        },

        async _reloadReportAfterRun() {
            const rRes = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/report`).catch(() => null);
            if (rRes && rRes.ok) {
                const rData = await rRes.json();
                if (rData.available && rData.report) {
                    this.report = rData.report;
                    this.runMeta = {
                        run_id: rData.run_id,
                        model: rData.model,
                        schema_version: rData.schema_version,
                        created_at: rData.created_at,
                        publication_status: rData.publication_status,
                        verification_status: rData.verification_status,
                    };
                    if (rData.pricing_limits) this.pricingLimits = rData.pricing_limits;
                    this.activeTab = 'synthesis';
                    this.initSimulatorFromReport();
                }
            }
        },

        async resumeActiveRun() {
            const rid = this.activeRunId || this.serverRun?.run_id;
            if (!rid) return;
            const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/ai-auto/runs/${rid}/resume`, {});
            const data = await res.json().catch(() => ({}));
            if (data.snapshot) this._applyServerSnapshot(data.snapshot);
            if (res.status === 202 || data.status === 'queued' || data.status === 'running') {
                await this.attachServerRun(rid);
            }
        },

        async cancelActiveRun() {
            this.cancelConfirmOpen = false;
            this.headerMenuOpen = false;
            const rid = this.activeRunId || this.serverRun?.run_id;
            if (!rid) return;
            const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/ai-auto/runs/${rid}/cancel`, {});
            if (res.ok) {
                const snap = await res.json().catch(() => null);
                if (snap) this._applyServerSnapshot(snap);
            }
            this._stopServerRunWatchers();
            this.running = false;
        },

        async pollForAnalysisResult(attempts = 30) {
            this.startRunProgressTimer('Analyse en cours en arrière-plan…');
            for (let i = 0; i < attempts; i++) {
                await new Promise((r) => setTimeout(r, 3000));
                try {
                    const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/report`);
                    if (res && res.ok) {
                        const data = await res.json();
                        if (data && data.available && data.report) {
                            this.stopRunProgressTimer();
                            this.runningProgress = 100;
                            this.report = data.report;
                            this.runMeta = {
                                run_id: data.run_id,
                                model: data.model,
                                schema_version: data.schema_version,
                                created_at: data.created_at,
                            };
                            this.initSimulatorFromReport();
                            this.running = false;
                            this.runningMsg = '';
                            return;
                        }
                    }
                } catch (_) {}
            }
            this.stopRunProgressTimer();
            this.running = false;
            this.runningMsg = '';
        },

        get detailUrl() {
            const isAo = (this.tender?.source_type || this.report?.meta?.procurement_type || 'bdc').toLowerCase() === 'ao';
            return `${isAo ? '/ao/' : '/avis/'}${this.portalId}`;
        },

        get isAo() {
            return (this.tender?.source_type || this.report?.meta?.procurement_type || this.report?.source_type || 'bdc').toLowerCase() === 'ao';
        },

        get isPostMortemReport() {
            return this.report?.analysis_mode === 'post_mortem';
        },

        get effectiveMode() {
            if (this.selectedMode === 'pre_bid' || this.selectedMode === 'post_mortem') {
                return this.selectedMode;
            }
            return this.isPostMortemEligible ? 'post_mortem' : 'pre_bid';
        },

        async switchAnalysisMode(nextMode) {
            if (nextMode !== 'pre_bid' && nextMode !== 'post_mortem') return;
            if (this.selectedMode === nextMode) return;
            this.selectedMode = nextMode;
            const u = new URL(window.location.href);
            u.searchParams.set('mode', nextMode);
            window.history.replaceState({}, '', u.toString());
            this.report = null;
            this.runError = '';
            try {
                const r = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/report?mode=${encodeURIComponent(nextMode)}`);
                if (r && r.ok) {
                    const data = await r.json();
                    this.isPostMortemEligible = Boolean(data?.is_post_mortem_eligible);
                    this.isClosedPendingAward = Boolean(data?.is_closed_pending_award);
                    this.postMortemEconomics = data?.post_mortem_economics || null;
                    this.prebidCorridor = data?.prebid_corridor || this.prebidCorridor;
                    if (data && data.available && data.report) {
                        this.report = data.report;
                        this.runMeta = {
                            run_id: data.run_id,
                            model: data.model,
                            schema_version: data.schema_version,
                            created_at: data.created_at,
                            request_spans: data.request_spans || null,
                        };
                        this.initSimulatorFromReport();
                    }
                    if (data?.bpde_auto_eligible && !this._bpdeAutoTriggered) {
                        this._bpdeAutoTriggered = true;
                        setTimeout(() => this.runAutoBpdeVerifyAndReprice(), 250);
                    }
                }
            } catch (e) {}
        },

        get pmEcon() {
            return this.report?.economics || this.postMortemEconomics || null;
        },

        // ---- Plain-French formatters (zero raw codes / English enums) ----
        pmOutcomeLabel(status) {
            const m = {
                attribue: 'Marché attribué',
                awarded: 'Marché attribué',
                infructueux: 'Sans suite (infructueux)',
                annule: 'Annulé',
                cancelled: 'Annulé',
                withdrawn: 'Retiré',
                closed: 'Clôturé',
                cloture: 'Clôturé',
            };
            return m[String(status || '').toLowerCase()] || 'Marché clôturé';
        },

        pmTierLabel(tier) {
            const m = {
                USER_QUOTE: 'Basé sur vos devis',
                WEB_GROUNDED: 'Prix vérifiés sur le web',
                CPS_WBS_ESTIMATE: 'Estimation détaillée par tâches',
                COMPARABLE_IMPLIED: 'Basé sur des marchés similaires',
                REGEX_HEURISTIC: 'Estimation rapide (à confirmer)',
                NONE: 'À chiffrer',
            };
            return m[String(tier || '').toUpperCase()] || 'Estimation indicative';
        },

        pmArchetypeLabel(arch) {
            const m = {
                EFFORT_WBS: 'Prestation sur mesure',
                SAAS_LICENSE: 'Licences / Abonnements',
                SKU_HARDWARE: 'Matériel & fournitures',
                WORKS_SDP: 'Travaux & installation',
                AD_MEDIA_SPEND: 'Campagne publicitaire / média',
                LABOR_FTE_FLOOR: 'Main-d\'œuvre & agents (SMIG)',
                PER_DIEM_UNIT: 'Restauration & hôtellerie',
            };
            return m[String(arch || '').toUpperCase()] || 'Prestation';
        },

        pmProfileLabel(prof) {
            const m = {
                junior: 'Débutant',
                confirmed: 'Confirmé',
                senior: 'Senior',
                lead: 'Chef de projet',
            };
            return m[String(prof || '').toLowerCase()] || prof;
        },

        pmTargetAreaLabel(area) {
            const m = {
                COSTING: '💰 Calcul des prix',
                SOURCING: '🤝 Sous-traitance & achats',
                SPECS: '📋 Cahier des charges',
                STRATEGY: '🎯 Stratégie commerciale',
                BUYER_INTEL: '🏛 Connaissance acheteur',
            };
            return m[String(area || '').toUpperCase()] || '🎯 Action';
        },

        pmLikelihoodLabel(lv) {
            const m = { HIGH: 'Très probable', MEDIUM: 'Probable', LOW: 'Piste secondaire' };
            return m[String(lv || '').toUpperCase()] || 'Probable';
        },

        pmConfidenceLabel(lv) {
            const m = { HIGH: 'Élevée', MEDIUM: 'Moyenne', LOW: 'Limitée' };
            return m[String(lv || '').toUpperCase()] || 'Moyenne';
        },

        pmBandShortLabel(band) {
            const m = {
                BELOW_P25: 'Prix bas',
                P25_P50: 'Moitié basse du marché',
                P50_P75: 'Moitié haute du marché',
                ABOVE_P75: 'Prix élevé',
                NO_CORRIDOR: 'Peu de comparables',
            };
            return m[String(band || '').toUpperCase()] || 'Marché variable';
        },

        pmPresetIcon(code) {
            const m = {
                pme_internal: '👥',
                cms_reuse: '⚡',
                freelance_local: '🧑‍💻',
                reference_play: '🎯',
                esn_custom: '🏢',
                tier1_csp: '🏭',
                local_stock_wholesale: '📦',
                public_retail: '🏷️',
                ad_agency_managed: '📢',
                ad_performance_direct: '🎯',
                labor_smig_strict: '🛡️',
                labor_optimized_ops: '🤝',
                catering_standard: '🍽️',
                catering_volume: '📦',
            };
            return m[String(code || '').toLowerCase()] || '⚙️';
        },

        pmPresetShortDesc(pr) {
            const m = {
                pme_internal: 'Vos salariés internes',
                cms_reuse: 'Kit / modèle déjà prêt',
                freelance_local: 'Coût réduit à la tâche',
                reference_play: 'Marge basse pour référence',
                esn_custom: 'Sur-mesure complet',
                tier1_csp: 'Remise partenaire (-15%)',
                local_stock_wholesale: 'Grossiste Maroc (-5%)',
                public_retail: 'Prix catalogue',
                ad_agency_managed: 'Achat média + agence',
                ad_performance_direct: 'Ciblage opti. (-20% CPI)',
                labor_smig_strict: 'Plancher SMIG 2026',
                labor_optimized_ops: 'Mutualisation (-8%)',
                catering_standard: 'Tarif standard HT',
                catering_volume: 'Convention volume (-15%)',
            };
            return m[String(pr?.code || '').toLowerCase()] || pr?.description || '';
        },

        get pmInternationalFallbackNote() {
            const lines = this.simGroundedCost?.lines || [];
            const noteLine = lines.find((l) => l && l.is_international_fallback && l.source_country_note);
            return noteLine ? noteLine.source_country_note : null;
        },

        get pmMarketGauge() {
            const bm = this.report?.market_benchmarks || {};
            const p25 = Number(bm.p25_ttc || 0);
            const p50 = Number(bm.p50_ttc || 0);
            const p75 = Number(bm.p75_ttc || 0);
            const won = Number(this.report?.awarded_amount_ttc || 0);
            const rel = String(this.report?.cost_audit?.reliability || '').toUpperCase();
            // Never plot a garbage UNRELIABLE cost pin (e.g. 9 720 DH office-box guess) on the market gauge
            const ours = rel === 'UNRELIABLE' ? 0 : Number(this.report?.cost_audit?.our_floor_ttc || 0);
            if (!(p25 > 0 && p75 > p25 && won > 0)) return null;
            const lo = Math.min(p25, won, ours > 0 ? ours : won) * 0.85;
            const hi = Math.max(p75, won, ours > 0 ? ours : won) * 1.08;
            const span = Math.max(1, hi - lo);
            const pct = (v) => Math.max(2, Math.min(98, Math.round(((v - lo) / span) * 1000) / 10));
            return {
                p25, p50, p75, won, ours: ours > 0 ? ours : null,
                p25Pct: pct(p25),
                p50Pct: p50 > 0 ? pct(p50) : null,
                p75Pct: pct(p75),
                wonPct: pct(won),
                oursPct: ours > 0 ? pct(ours) : null,
                bandWidthPct: Math.max(2, pct(p75) - pct(p25)),
            };
        },

        get pmWinnerSplit() {
            const won = Number(this.report?.awarded_amount_ht || 0);
            const inf = this.report?.winner_scenario_inference;
            if (!inf || !(won > 0) || inf.estimated_cost_ht == null) return null;
            const cost = Math.max(0, Number(inf.estimated_cost_ht));
            const margin = won - cost;
            const costPct = Math.max(0, Math.min(100, Math.round((cost / won) * 100)));
            const marginPct = margin > 0 ? Math.max(0, 100 - costPct) : 0;
            return {
                won, cost, margin,
                costPct,
                marginPct,
                grossMarginPct: inf.estimated_gross_margin_pct,
                isLoss: margin < 0,
            };
        },

        get simQuickDailyRate() {
            return Math.round(Number(this.simCurrentEval?.avg_effective_tjm || this.simParams?.tjm_grid_ht?.confirmed || 1000));
        },

        setSimQuickDailyRate(newAvg) {
            const cur = Number(this.simCurrentEval?.avg_effective_tjm || 1000);
            const target = Math.max(300, Math.min(6000, Number(newAvg || 1000)));
            if (!(cur > 0)) return;
            const ratio = target / cur;
            const g = this.simParams.tjm_grid_ht || { junior: 600, confirmed: 1000, senior: 1500, lead: 2000 };
            this.simParams.tjm_grid_ht = {
                junior: Math.max(200, Math.round((Number(g.junior) * ratio) / 10) * 10),
                confirmed: Math.max(300, Math.round((Number(g.confirmed) * ratio) / 10) * 10),
                senior: Math.max(400, Math.round((Number(g.senior) * ratio) / 10) * 10),
                lead: Math.max(500, Math.round((Number(g.lead) * ratio) / 10) * 10),
            };
            this.activePresetCode = 'custom';
        },

        togglePmHyp(key) {
            this.pmHypExpanded = { ...this.pmHypExpanded, [key]: !this.pmHypExpanded[key] };
        },

        get simGroundedCost() {
            return this.report?.cost_audit?.grounded_cost || this.report?.grounded_cost || this.postMortemEconomics?.grounded_cost || null;
        },

        pmConfidenceBadgeClass(lvl) {
            const k = String(lvl || '').toUpperCase();
            if (k === 'HIGH') return 'bg-emerald-500/15 border-emerald-500/40 text-emerald-800 dark:text-emerald-200';
            if (k === 'MEDIUM') return 'bg-cyan-500/15 border-cyan-500/40 text-cyan-800 dark:text-cyan-200';
            return 'bg-amber-500/15 border-amber-500/40 text-amber-800 dark:text-amber-200';
        },

        pmLikelihoodShortConf(lvl) {
            const k = String(lvl || '').toUpperCase();
            if (k === 'HIGH') return 'Fiable';
            if (k === 'MEDIUM') return 'Moyenne';
            return 'À confirmer';
        },

        pmStockLabel(av) {
            const k = String(av || '').toLowerCase();
            if (k === 'in_stock') return 'En stock';
            if (k === 'on_order') return 'Sur commande';
            if (k === 'out_of_stock') return 'Rupture';
            return 'Non précisé';
        },

        get coverageDocs() {
            const docs = this.runMeta?.request_spans?.documents;
            return Array.isArray(docs) ? docs : [];
        },

        get coverageSkippedFiles() {
            const sk = this.runMeta?.request_spans?.skipped_files;
            return Array.isArray(sk) ? sk : [];
        },

        get hasTruncatedCoverage() {
            return this.coverageDocs.some((d) => d && (d.truncated || (d.coverage_pct != null && Number(d.coverage_pct) < 95)))
                || this.coverageSkippedFiles.length > 0;
        },

        askMostacharToVerify(claim) {
            const txt = String(claim || '').trim().slice(0, 320);
            if (!txt) return;
            const prompt = `Approfondis et vérifie directement dans TOUS les PDF/OCR originaux du dossier #${this.portalId} (CPS, RC, Avis, AE) le point suivant : "${txt}". Cite le nom exact du fichier et le numéro de page, et indique clairement si l'information est présente ou réellement absente.`;
            if (window.BergagAgent && typeof window.BergagAgent.ask === 'function') {
                window.BergagAgent.ask(prompt, true);
            } else if (window.BergagAgent && typeof window.BergagAgent.open === 'function') {
                window.BergagAgent.open();
            } else {
                Alpine.store('app')?.showToast?.('Ouvrez le chat Mostachar pour vérifier ce point.', 'info');
            }
        },

        puSourceLabel(src) {
            const k = String(src || '').toLowerCase();
            if (k === 'manual_quote') return 'Devis vérifié';
            if (k === 'tenant_catalog_quote') return 'Catalogue interne';
            if (k === 'web_wholesale_grounded') return 'Web gros/import';
            if (k === 'pdf_wbs_3d') return 'WBS PDF 3D';
            if (k === 'web_snippet_fallback') return 'Web indicatif';
            return 'RFQ / Est. IA';
        },

        pmCountryLabel(ws) {
            const c = String(ws?.source_country || '').trim();
            if (!ws?.is_international_fallback || c.toLowerCase() === 'maroc') {
                return '🇲🇦 Maroc';
            }
            return `🌍 ${c || ws?.currency || 'International'}`;
        },

        get simHasWbs() {
            const lines = this.simGroundedCost?.lines || [];
            return lines.some((l) => l && l.archetype === 'EFFORT_WBS' && Array.isArray(l.wbs_tasks) && l.wbs_tasks.length > 0);
        },

        get simArchetypeInputs() {
            const lines = this.simGroundedCost?.lines || [];
            const found = lines.find((l) => l && l.archetype_inputs && l.archetype_inputs.kind);
            return found ? found.archetype_inputs : null;
        },

        get simArchetypeKind() {
            return this.simArchetypeInputs?.kind || null;
        },

        get simComplianceWarnings() {
            if (!window.BergagCostSim || !this.simCurrentEval) return [];
            return window.BergagCostSim.checkComplianceWarnings(this.simGroundedCost, this.simCurrentEval, this.simOpts);
        },

        get simOpts() {
            const recScenario = Array.isArray(this.commercial?.pricing_scenarios)
                ? (this.commercial.pricing_scenarios[1] || this.commercial.pricing_scenarios[0])
                : null;
            const refPriceHt = this.report?.awarded_amount_ht
                ?? this.postMortemEconomics?.awarded_amount_ht
                ?? this.commercial?.recommended_bid_ht
                ?? recScenario?.selling_price_ht
                ?? null;
            const estTtc = this.opportunity?.estimate_ttc
                ?? this.report?.estimate_ttc
                ?? this.tender?.ao_detail?.estimation_mad
                ?? this.tender?.estimation_mad
                ?? null;
            return {
                source_type: this.report?.source_type || this.tender?.source_type || 'bdc',
                tva_rate: this.simGroundedCost?.tva_rate_used ?? this.report?.economics?.tva_rate ?? 20,
                awarded_amount_ht: refPriceHt != null ? Number(refPriceHt) : null,
                estimate_ttc: estTtc != null ? Number(estTtc) : null,
                price_label_fr: this.isPostMortemReport ? 'prix attribué' : 'prix cible recommandé',
            };
        },

        get simPresets() {
            return Array.isArray(this.simGroundedCost?.presets) ? this.simGroundedCost.presets : [];
        },

        get simBaselineEval() {
            if (!window.BergagCostSim || !this.simGroundedCost?.lines?.length) return null;
            return window.BergagCostSim.evaluateScenario(this.simGroundedCost, {}, this.simOpts);
        },

        get simCurrentEval() {
            if (!window.BergagCostSim || !this.simGroundedCost?.lines?.length) return null;
            return window.BergagCostSim.evaluateScenario(this.simGroundedCost, this.simParams, this.simOpts);
        },

        get simBreakEven0() {
            if (!window.BergagCostSim || !this.simGroundedCost?.lines?.length || !this.simOpts.awarded_amount_ht) return null;
            return window.BergagCostSim.solveBreakEven(this.simGroundedCost, this.simParams, this.simOpts, 0);
        },

        get simBreakEven20() {
            if (!window.BergagCostSim || !this.simGroundedCost?.lines?.length || !this.simOpts.awarded_amount_ht) return null;
            return window.BergagCostSim.solveBreakEven(this.simGroundedCost, this.simParams, this.simOpts, 20);
        },

        initSimulatorFromReport() {
            const gc = this.simGroundedCost;
            if (!gc) return;
            const g = gc.tjm_grid_used || { junior: 600, confirmed: 1000, senior: 1500, lead: 2000 };
            const t = gc.cps_terms || {};
            const ai = this.simArchetypeInputs;
            const archOv = ai ? Object.assign({}, ai) : {};
            this.simParams = {
                tjm_grid_ht: {
                    junior: Number(g.junior ?? 600),
                    confirmed: Number(g.confirmed ?? 1000),
                    senior: Number(g.senior ?? 1500),
                    lead: Number(g.lead ?? 2000),
                },
                jh_multiplier: 1.0,
                overhead_multiplier: 1.0,
                infra_multiplier: 1.0,
                discount_pct: 0.0,
                payment_days: Number(t.payment_days ?? 90),
                warranty_months: Number(t.warranty_months ?? 12),
                retenue_garantie_pct: Number(t.retenue_garantie_pct ?? 0),
                archetype_overrides: archOv,
            };
            this.activePresetCode = 'baseline';
            // Auto-hydrate pre-analyzed PDF line plans from grounded_cost so simulator opens pre-filled (0 extra clicks!)
            const hydrated = { ...this.bpdeSimPlansByRef };
            for (const ln of (gc.lines || [])) {
                const ref = String(ln?.ref || '').trim();
                if (!ref || hydrated[ref]) continue;
                if ((ln?.wbs_tasks?.length > 0) || ln?.pdf_scope_summary || (ln?.pdf_requirements?.length > 0)) {
                    hydrated[ref] = {
                        ref,
                        designation: ln.designation,
                        unit: ln.unit,
                        qty: ln.quantity,
                        archetype: ln.archetype || 'EFFORT_WBS',
                        scope_summary: ln.pdf_scope_summary || '',
                        requirements: ln.pdf_requirements || [],
                        wbs_tasks: JSON.parse(JSON.stringify(ln.wbs_tasks || [])),
                        hidden_cost_flags: ln.pdf_hidden_cost_flags || [],
                        missing_from_pdf: ln.pdf_missing_from_pdf || [],
                        confidence: ln.pdf_confidence || 'MEDIUM',
                        source_files: ln.pdf_source_files || [],
                        pu_ht_base: ln.pdf_pu_ht_base ?? null,
                        unit_estimate_ht: ln.pdf_unit_estimate_ht || {},
                        total_jh_base: ln.pdf_total_jh_base ?? 0,
                    };
                }
            }
            this.bpdeSimPlansByRef = hydrated;
        },

        applySimPreset(preset) {
            if (!preset) return;
            const g = preset.tjm_grid_ht || preset.params?.tjm_grid_ht || this.simParams.tjm_grid_ht;
            this.simParams = {
                ...this.simParams,
                tjm_grid_ht: {
                    junior: Number(g.junior ?? 600),
                    confirmed: Number(g.confirmed ?? 1000),
                    senior: Number(g.senior ?? 1500),
                    lead: Number(g.lead ?? 2000),
                },
                jh_multiplier: Number(preset.jh_multiplier ?? preset.params?.jh_multiplier ?? 1.0),
                overhead_multiplier: Number(preset.overhead_multiplier ?? preset.params?.overhead_multiplier ?? 1.0),
                infra_multiplier: Number(preset.infra_multiplier ?? preset.params?.infra_multiplier ?? 1.0),
                discount_pct: Number(preset.discount_pct ?? preset.params?.discount_pct ?? 0.0),
            };
            this.activePresetCode = preset.code || 'custom';
            // If guided BPDE line simulator has WBS tasks loaded, update draft PU live!
            if (this.bpdeSimCurrentWbsTotal != null && this.bpdeSimCurrentLine) {
                const q = Math.max(1, Number(this.bpdeSimCurrentLine.qty || 1));
                this.bpdeSimDraftPuHt = Math.round(this.bpdeSimCurrentWbsTotal / q);
            }
        },

        // ---- Guided Step-by-Step BPDE Simulator (PDF-grounded, 0 hallucination!) ----
        get bpdeSimLines() {
            return Array.isArray(this.pricingLimits?.bpde_lines) ? this.pricingLimits.bpde_lines : [];
        },

        get bpdeSimMode() {
            return !this.isPostMortemReport && this.bpdeSimLines.length > 0;
        },

        get bpdeSimCurrentLine() {
            const lines = this.bpdeSimLines;
            if (!lines.length) return null;
            const i = Math.max(0, Math.min(this.bpdeSimIdx, lines.length - 1));
            return lines[i] || null;
        },

        get bpdeSimValidatedCount() {
            return this.bpdeSimLines.filter(l => l && l.pu_source === 'manual_quote' && l.pu_ht != null).length;
        },

        get bpdeSimCurrentRef() {
            return String(this.bpdeSimCurrentLine?.ref || '').trim();
        },

        get bpdeSimCurrentEvidence() {
            const ref = this.bpdeSimCurrentRef;
            return ref ? (this.bpdeSimEvidenceByRef[ref] || null) : null;
        },

        get bpdeSimCurrentPlan() {
            const ref = this.bpdeSimCurrentRef;
            return ref ? (this.bpdeSimPlansByRef[ref] || null) : null;
        },

        bpdeSimStepLabel(ln, idx) {
            const num = String(idx + 1);
            const rawRef = String(ln?.ref || '').trim().replace(/^L(?=\d+$)/i, '');
            if (!rawRef || rawRef === num || rawRef === `#${num}` || rawRef === `0${num}`) return num;
            return rawRef;
        },

        bpdeSimShortSource(file, article) {
            const f = String(file || '').trim();
            const a = String(article || '').trim();
            let docLbl = '';
            const fl = f.toLowerCase();
            if (fl.includes('cps')) docLbl = 'CPS';
            else if (fl.includes('rc')) docLbl = 'RC';
            else if (fl.includes('bpde') || fl.includes('bpu') || fl.includes('dqe')) docLbl = 'BPDE';
            else if (fl.includes('avis')) docLbl = 'Avis';
            else if (f) docLbl = f.split('/').pop().replace(/\.pdf$/i, '').slice(0, 18);
            const artMatch = a.match(/(?:article|art\.?)\s*([0-9]+(?:[.\-][0-9]+)?)/i);
            const artLbl = artMatch ? `Art. ${artMatch[1]}` : (a ? a.slice(0, 16) : '');
            return [docLbl, artLbl].filter(Boolean).join(' · ') || 'PDF';
        },

        get bpdeSimMarketDeltaPct() {
            const draft = Number(this.bpdeSimDraftPuHt || 0);
            const base = Number(this.bpdeSimCurrentPlan?.unit_estimate_ht?.base || 0);
            if (!Number.isFinite(draft) || draft <= 0 || !Number.isFinite(base) || base <= 0) return null;
            return Math.round(((draft - base) / base) * 100);
        },

        get bpdeSimHasWbs() {
            return Boolean(this.bpdeSimCurrentPlan?.wbs_tasks?.length);
        },

        get bpdeSimMissingItems() {
            return Array.isArray(this.bpdeSimCurrentPlan?.missing_from_pdf) ? this.bpdeSimCurrentPlan.missing_from_pdf : [];
        },

        get bpdeSimHiddenFlags() {
            return Array.isArray(this.bpdeSimCurrentPlan?.hidden_cost_flags) ? this.bpdeSimCurrentPlan.hidden_cost_flags : [];
        },

        get bpdeSimCurrentWbsTotal() {
            const plan = this.bpdeSimCurrentPlan;
            const tasks = Array.isArray(plan?.wbs_tasks) ? plan.wbs_tasks : [];
            if (!tasks.length) return null;
            const g = plan?.tjm_grid_used || this.simParams?.tjm_grid_ht || { junior: 600, confirmed: 1000, senior: 1500, lead: 2000 };
            const jhMult = Math.max(0.1, Number(this.simParams?.jh_multiplier ?? 1.0));
            const ovMult = Math.max(0.5, Number(this.simParams?.overhead_multiplier ?? 1.0));
            let sum = 0;
            for (const wt of tasks) {
                const prof = String(wt?.profile || 'confirmed').toLowerCase();
                const tjm = Number(g[prof] ?? g.confirmed ?? 1000);
                const jh = Math.max(0, Number(wt?.likely_jh || 0)) * jhMult;
                sum += jh * tjm * ovMult;
            }
            return Math.round(sum);
        },

        get bpdeSimPertStats() {
            const plan = this.bpdeSimCurrentPlan;
            const tasks = Array.isArray(plan?.wbs_tasks) ? plan.wbs_tasks : [];
            if (!tasks.length) {
                return { lowHt: 0, pertHt: 0, p80Ht: 0, highHt: 0, blendedTjm: 0, seniorSharePct: 0 };
            }
            const g = plan?.tjm_grid_used || this.simParams?.tjm_grid_ht || { junior: 600, confirmed: 1000, senior: 1500, lead: 2000 };
            const jhMult = Math.max(0.1, Number(this.simParams?.jh_multiplier ?? 1.0));
            const ovMult = Math.max(0.5, Number(this.simParams?.overhead_multiplier ?? 1.0));
            let low = 0, base = 0, high = 0, pert = 0, varSum = 0, jhTot = 0, srJh = 0;
            for (const wt of tasks) {
                const prof = String(wt?.profile || 'confirmed').toLowerCase();
                const tjm = Number(g[prof] ?? g.confirmed ?? 1000) * ovMult;
                const m = Math.max(0, Number(wt?.likely_jh || 0)) * jhMult;
                const o = Math.max(0, Number(wt?.min_jh ?? m * 0.75)) * jhMult;
                const p = Math.max(m, Number(wt?.max_jh ?? m * 1.45)) * jhMult;
                const e = (o + 4 * m + p) / 6;
                const s = ((p - o) / 6) * tjm;
                low += o * tjm;
                base += m * tjm;
                high += p * tjm;
                pert += e * tjm;
                varSum += s * s;
                jhTot += m;
                if (prof === 'senior' || prof === 'lead') srJh += m;
            }
            const sigma = Math.sqrt(varSum);
            return {
                lowHt: Math.round(low),
                pertHt: Math.round(pert),
                p80Ht: Math.round(pert + 0.84 * sigma),
                highHt: Math.round(high),
                blendedTjm: jhTot > 0 ? Math.round(base / jhTot) : 0,
                seniorSharePct: jhTot > 0 ? Math.round((srJh / jhTot) * 100) : 0,
            };
        },

        bpdeSimArchetypeLabel(code) {
            return ({
                tma_corrective_evolutive: 'TMA (Correctif + Évolutif)',
                forfait_project: 'Forfait Projet',
                audit_study: 'Audit / Étude',
                regie_fte: 'Régie / J-H',
            })[code] || code;
        },

        syncDriverDraftFromPlan() {
            const plan = this.bpdeSimCurrentPlan;
            const d = plan?.sizing_drivers || {};
            this.bpdeSimDriverDraft = {
                service_archetype: plan?.service_archetype || 'tma_corrective_evolutive',
                duration_months: Number(d.duration_months ?? 12),
                complexity: d.complexity || 'M',
                sla_tier: d.sla_tier || 'standard',
                tickets_per_month: Number(d.tickets_per_month ?? 8),
                evolutive_jh: Number(d.evolutive_jh ?? 50),
                module_count: Number(d.module_count ?? 4),
                integration_count: Number(d.integration_count ?? 2),
                include_transition: d.include_transition !== false,
                include_reversibility: Boolean(d.include_reversibility),
                include_warranty: Boolean(d.include_warranty),
                include_training: Boolean(d.include_training),
                utilization_pct: Math.round(Number(d.utilization_rate ?? 0.78) * 100),
                overhead_pct: Math.round(Number(d.overhead_pct ?? 0.12) * 100),
                risk_buffer_pct: Math.round(Number(d.risk_buffer_pct ?? 0.15) * 100),
            };
        },

        applyP80ToDraft() {
            const q = Math.max(1, Number(this.bpdeSimCurrentLine?.qty || 1));
            const p80 = this.bpdeSimPertStats?.p80Ht;
            if (p80 > 0) {
                this.bpdeSimDraftPuHt = Math.round(p80 / q);
                Alpine.store('app')?.showToast?.(`P80 (${this.formatMad(p80)} DH HT) appliqué au PU retenu.`, 'info');
            }
        },

        async recalculateCurrentBpdeParametric() {
            const ln = this.bpdeSimCurrentLine;
            if (!ln || !ln.ref || this.bpdeSimRecalculating) return;
            const ref = String(ln.ref).trim();
            this.bpdeSimRecalculating = true;
            this.bpdeSimError = '';
            try {
                const d = this.bpdeSimDriverDraft;
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/line-parametric`, {
                    ref,
                    designation: String(ln.designation || ''),
                    unit: ln.unit || null,
                    qty: ln.qty != null ? Number(ln.qty) : 1,
                    service_archetype: d.service_archetype,
                    drivers: {
                        duration_months: Number(d.duration_months || 12),
                        complexity: d.complexity || 'M',
                        sla_tier: d.sla_tier || 'standard',
                        tickets_per_month: Number(d.tickets_per_month ?? 8),
                        evolutive_jh: Number(d.evolutive_jh ?? 50),
                        module_count: Number(d.module_count ?? 4),
                        integration_count: Number(d.integration_count ?? 2),
                        include_transition: Boolean(d.include_transition),
                        include_reversibility: Boolean(d.include_reversibility),
                        include_warranty: Boolean(d.include_warranty),
                        include_training: Boolean(d.include_training),
                        utilization_rate: Math.max(0.5, Math.min(1.0, Number(d.utilization_pct || 78) / 100)),
                        overhead_pct: Math.max(0.0, Math.min(0.6, Number(d.overhead_pct || 0) / 100)),
                        risk_buffer_pct: Math.max(0.0, Math.min(0.5, Number(d.risk_buffer_pct || 0) / 100)),
                    },
                    tjm_grid_ht: this.simParams?.tjm_grid_ht || null,
                });
                const data = await res.json().catch(() => ({}));
                if (res && res.ok && data.success && data.plan) {
                    this.bpdeSimPlansByRef = { ...this.bpdeSimPlansByRef, [ref]: data.plan };
                    if (data.plan.pu_ht_base != null) {
                        this.bpdeSimDraftPuHt = Math.round(Number(data.plan.pu_ht_base));
                    }
                    Alpine.store('app')?.showToast?.('WBS déterministe recalculé (0 IA, reproductible).', 'success');
                } else {
                    this.bpdeSimError = data?.detail || 'Recalcul déterministe indisponible.';
                }
            } catch (_) {
                this.bpdeSimError = 'Erreur réseau pendant le recalcul déterministe.';
            } finally {
                this.bpdeSimRecalculating = false;
            }
        },

        get bpdeSimCurrentWbsJh() {
            const tasks = Array.isArray(this.bpdeSimCurrentPlan?.wbs_tasks) ? this.bpdeSimCurrentPlan.wbs_tasks : [];
            if (!tasks.length) return 0;
            const jhMult = Math.max(0.1, Number(this.simParams?.jh_multiplier ?? 1.0));
            return Math.round(tasks.reduce((a, wt) => a + Math.max(0, Number(wt?.likely_jh || 0)) * jhMult, 0) * 10) / 10;
        },

        get bpdeSimDraftLineTotal() {
            const q = Math.max(0, Number(this.bpdeSimCurrentLine?.qty || 1));
            const pu = Number(this.bpdeSimDraftPuHt);
            if (!Number.isFinite(pu) || pu < 0) return null;
            return Math.round(pu * q);
        },

        syncBpdeDraftFromWbs() {
            if (this.bpdeSimCurrentWbsTotal != null && this.bpdeSimCurrentLine) {
                const q = Math.max(1, Number(this.bpdeSimCurrentLine.qty || 1));
                this.bpdeSimDraftPuHt = Math.round(this.bpdeSimCurrentWbsTotal / q);
            }
        },

        async selectBpdeSimLine(idx, autoLoad = true) {
            const lines = this.bpdeSimLines;
            if (!lines.length) return;
            const safeIdx = Math.max(0, Math.min(Number(idx) || 0, lines.length - 1));
            this.bpdeSimIdx = safeIdx;
            this.bpdeSimError = '';
            const ln = lines[safeIdx];
            this.bpdeSimDraftPuHt = ln.pu_ht != null ? Math.round(Number(ln.pu_ht)) : '';
            this.bpdeSimDraftNote = ln.note || '';
            if (autoLoad && ln.ref) {
                await this.loadBpdeLineEvidence(ln, false);
            }
        },

        async loadBpdeLineEvidence(ln, forceReload = false) {
            const target = ln || this.bpdeSimCurrentLine;
            if (!target || !target.ref) return;
            const ref = String(target.ref).trim();
            if (!forceReload && this.bpdeSimEvidenceByRef[ref]) {
                // Only seed draft from saved AI plan if the canonical BPDE line has no PU yet
                if ((target.pu_ht == null || Number(target.pu_ht) <= 0) && this.bpdeSimPlansByRef[ref]?.pu_ht_base != null) {
                    this.bpdeSimDraftPuHt = Math.round(Number(this.bpdeSimPlansByRef[ref].pu_ht_base));
                }
                return;
            }
            this.bpdeSimLoadingEvidence = true;
            this.bpdeSimError = '';
            try {
                const qs = new URLSearchParams({
                    ref,
                    designation: String(target.designation || ''),
                    unit: String(target.unit || ''),
                    qty: target.qty != null ? String(target.qty) : '1',
                });
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}/bpde/line-evidence?${qs.toString()}`);
                const data = await res.json().catch(() => ({}));
                if (res && res.ok && data.success) {
                    this.bpdeSimEvidenceByRef = { ...this.bpdeSimEvidenceByRef, [ref]: data };
                    if (data.saved_plan) {
                        this.bpdeSimPlansByRef = { ...this.bpdeSimPlansByRef, [ref]: data.saved_plan };
                        if ((target.pu_ht == null || Number(target.pu_ht) <= 0) && data.saved_plan.pu_ht_base != null) {
                            this.bpdeSimDraftPuHt = Math.round(Number(data.saved_plan.pu_ht_base));
                        }
                    }
                } else {
                    this.bpdeSimError = data?.detail || 'Impossible de charger les extraits PDF pour cette ligne.';
                }
            } catch (_) {
                this.bpdeSimError = 'Erreur réseau lors du chargement des extraits PDF.';
            } finally {
                this.bpdeSimLoadingEvidence = false;
            }
        },

        async analyzeCurrentBpdeLine(force = false) {
            const ln = this.bpdeSimCurrentLine;
            if (!ln || !ln.ref || this.bpdeSimAnalyzingRef) return;
            const ref = String(ln.ref).trim();
            this.bpdeSimAnalyzingRef = ref;
            this.bpdeSimError = '';
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/line-analyze`, {
                    ref,
                    designation: String(ln.designation || ''),
                    unit: ln.unit || null,
                    qty: ln.qty != null ? Number(ln.qty) : 1,
                    force: Boolean(force),
                });
                const data = await res.json().catch(() => ({}));
                if (res && res.ok && data.success) {
                    if (data.evidence) {
                        this.bpdeSimEvidenceByRef = { ...this.bpdeSimEvidenceByRef, [ref]: data.evidence };
                    }
                    if (data.plan) {
                        this.bpdeSimPlansByRef = { ...this.bpdeSimPlansByRef, [ref]: data.plan };
                        if (data.plan.pu_ht_base != null) {
                            this.bpdeSimDraftPuHt = Math.round(Number(data.plan.pu_ht_base));
                        }
                    }
                    const msg = data.cache_hit
                        ? `Analyse PDF chargée depuis le cache pour ${ref}.`
                        : `Analyse PDF terminée pour ${ref} ($${Number(data.plan?.cost_usd || 0).toFixed(4)}).`;
                    Alpine.store('app')?.showToast?.(msg, 'success');
                } else {
                    this.bpdeSimError = data?.detail || 'Analyse PDF indisponible pour cette ligne.';
                }
            } catch (_) {
                this.bpdeSimError = 'Erreur réseau pendant l’analyse PDF de cette ligne.';
            } finally {
                this.bpdeSimAnalyzingRef = null;
            }
        },

        async validateCurrentBpdeLineAndNext() {
            const ln = this.bpdeSimCurrentLine;
            if (!ln || !ln.ref || this.bpdeSimValidating) return;
            const puVal = Number(this.bpdeSimDraftPuHt);
            if (!Number.isFinite(puVal) || puVal <= 0) {
                this.bpdeSimError = 'Saisissez un PU HT valide supérieur à 0 DH avant de valider.';
                return;
            }
            this.bpdeSimValidating = true;
            this.bpdeSimError = '';
            try {
                const ref = String(ln.ref).trim();
                const payloadItem = {
                    ref,
                    designation: ln.designation || '',
                    unit: ln.unit || null,
                    qty: ln.qty != null ? Number(ln.qty) : null,
                    pu_ht: puVal,
                    pu_source: 'manual_quote',
                    page: ln.page != null ? Number(ln.page) : null,
                    source: 'manual_user',
                    note: (this.bpdeSimDraftNote || '').trim().slice(0, 160) || (this.bpdeSimCurrentPlan ? 'Validé depuis analyse PDF + simulation interne' : 'Validé dans le simulateur BPDE'),
                };
                await this._persistBpdeOverrides([payloadItem], 'manual');

                // Auto-advance to the next unvalidated BPDE line (or next index)
                const lines = this.bpdeSimLines;
                let nextIdx = -1;
                for (let offset = 1; offset < lines.length; offset++) {
                    const cand = (this.bpdeSimIdx + offset) % lines.length;
                    if (lines[cand]?.pu_source !== 'manual_quote') {
                        nextIdx = cand;
                        break;
                    }
                }
                if (nextIdx >= 0) {
                    await this.selectBpdeSimLine(nextIdx, true);
                } else {
                    Alpine.store('app')?.showToast?.('Toutes les lignes BPDE sont validées !', 'success');
                }
            } finally {
                this.bpdeSimValidating = false;
            }
        },

        loadSavedScenarioIntoSim(sc) {
            if (!sc || !sc.params) return;
            this.simParams = JSON.parse(JSON.stringify(sc.params));
            this.activePresetCode = sc.preset_code || sc.id || 'custom';
        },

        evalSavedScenario(sc) {
            if (!window.BergagCostSim || !this.simGroundedCost?.lines?.length || !sc?.params) return null;
            return window.BergagCostSim.evaluateScenario(this.simGroundedCost, sc.params, this.simOpts);
        },

        async loadSavedScenarios() {
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}/cost-scenarios`);
                if (res && res.ok) {
                    const d = await res.json();
                    this.savedScenarios = Array.isArray(d?.scenarios) ? d.scenarios : [];
                }
            } catch (_) {
                this.savedScenarios = [];
            }
        },

        async saveCurrentScenario() {
            const name = (this.newScenarioName || '').trim() || `Scénario ${this.savedScenarios.length + 1}`;
            if (this.savedScenarios.length >= 6) {
                Alpine.store('app')?.showToast?.('Maximum 6 scénarios enregistrés par offre.', 'warning');
                return;
            }
            const next = [
                ...this.savedScenarios,
                {
                    id: `sc_${Date.now()}`,
                    name: name.slice(0, 80),
                    preset_code: this.activePresetCode || 'custom',
                    params: JSON.parse(JSON.stringify(this.simParams)),
                },
            ];
            await this._persistScenarios(next, `Scénario « ${name} » enregistré.`);
            this.newScenarioName = '';
        },

        async deleteSavedScenario(id) {
            const next = this.savedScenarios.filter((s) => s.id !== id);
            await this._persistScenarios(next, 'Scénario supprimé.');
        },

        async _persistScenarios(list, toastMsg) {
            this.savingScenarios = true;
            try {
                const res = await window.BergagAPI.put(`/api/tenders/${this.portalId}/cost-scenarios`, {
                    scenarios: list,
                });
                if (res && res.ok) {
                    const d = await res.json();
                    this.savedScenarios = Array.isArray(d?.scenarios) ? d.scenarios : list;
                    Alpine.store('app')?.showToast?.(toastMsg || 'Enregistré.', 'success');
                } else {
                    Alpine.store('app')?.showToast?.("Impossible d'enregistrer le scénario.", 'error');
                }
            } catch (_) {
                Alpine.store('app')?.showToast?.('Erreur réseau lors de la sauvegarde.', 'error');
            } finally {
                this.savingScenarios = false;
            }
        },

        async saveTjmAsDefault() {
            this.savingDefaultTjm = true;
            try {
                const res = await window.BergagAPI.put('/api/ai/tjm-grid', this.simParams.tjm_grid_ht);
                if (res && res.ok) {
                    Alpine.store('app')?.showToast?.('Grille TJM enregistrée comme défaut pour vos prochaines analyses.', 'success');
                } else {
                    Alpine.store('app')?.showToast?.('Droits admin requis pour modifier la grille TJM par défaut.', 'warning');
                }
            } catch (_) {
                Alpine.store('app')?.showToast?.('Erreur réseau.', 'error');
            } finally {
                this.savingDefaultTjm = false;
            }
        },

        get decision() {
            return this.report?.decision || {};
        },

        get summary() {
            return this.report?.executive_summary || {};
        },

        get commercial() {
            return this.report?.commercial_analysis || {};
        },

        get recommendedPrice() {
            return this.commercial?.recommended_price || {};
        },

        get documentation() {
            return this.report?.documentation || {};
        },

        get competition() {
            return this.report?.competition || {};
        },

        get sourcing() {
            return this.report?.sourcing || {};
        },

        get delivery() {
            return this.report?.delivery_execution || {};
        },

        get actionPlan() {
            return this.report?.action_plan || {};
        },

        get compliance() {
            return this.report?.procurement_compliance || {};
        },

        get eligibility() {
            return this.report?.eligibility || {};
        },

        get opportunity() {
            return this.report?.opportunity || {};
        },

        get qaList() {
            const all = Array.isArray(this.report?.questions_and_answers) ? this.report.questions_and_answers : [];
            const filtered = this.qaFilter === 'all' ? all : all.filter((q) => (q.related_section || '') === this.qaFilter);
            return filtered.map((q) => this.humanizeQa(q));
        },

        humanizeQa(q) {
            if (!q || typeof q !== 'object') return q;
            const id = String(q.question_id || '').toUpperCase();
            let sa = String(q.short_answer || '').trim();
            let da = String(q.detailed_answer || '').trim();

            const matchMap = {
                oui: 'Oui — aligné avec le profil',
                partiel: 'Partiel — vérification ou partenaire conseillé',
                non: 'Non — hors périmètre actuel (partenaire requis)',
                unknown: 'À vérifier selon votre profil',
            };
            const confMap = {
                HIGH: 'Confiance : Élevée',
                MEDIUM: 'Confiance : Moyenne',
                LOW: 'Confiance : Faible',
                INSUFFICIENT: 'Confiance : Insuffisante',
            };

            if (id === 'Q02' && ['GO', 'GO_WITH_CONDITIONS', 'STUDY', 'NO_GO'].includes(sa.toUpperCase())) {
                sa = this.verdictLabel(sa);
            } else if (id === 'Q03' && confMap[sa.toUpperCase()]) {
                sa = confMap[sa.toUpperCase()];
            } else if (id === 'Q04' && /^\d+$/.test(sa)) {
                sa = sa === '0' ? 'À vérifier dans l’avis' : `${sa} document${Number(sa) > 1 ? 's' : ''} obligatoire${Number(sa) > 1 ? 's' : ''}`;
            } else if (id === 'Q05' && /^\d+$/.test(sa)) {
                sa = sa === '0' ? 'Aucun' : `${sa} document${Number(sa) > 1 ? 's' : ''} conditionnel${Number(sa) > 1 ? 's' : ''}`;
            } else if (id === 'Q06' && /^\d+$/.test(sa)) {
                sa = sa === '0' ? 'Aucune manquante' : `${sa} pièce${Number(sa) > 1 ? 's' : ''} à récupérer`;
            } else if (id === 'Q07' && matchMap[sa.toLowerCase()]) {
                sa = matchMap[sa.toLowerCase()];
            } else if (id === 'Q08' && /^\d+$/.test(sa)) {
                sa = sa === '0' ? 'Aucun devis urgent' : `${sa} devis prioritaire${Number(sa) > 1 ? 's' : ''}`;
            } else if (id === 'Q12' && sa && da && sa === da) {
                sa = 'Action prioritaire';
            }

            // Humanize common inline technical tokens for historical saved reports.
            sa = sa.replace(/\bMAD\b/g, 'DH').replace(/(\d),(\d{3})/g, '$1 $2');
            da = da
                .replace(/Base de marge\s*:\s*PRICE\s*\(([^)]+)\)/gi, 'Marge sur prix de vente ($1)')
                .replace(/Base de marge\s*:\s*COST\s*\(([^)]+)\)/gi, "Marge sur coût d'achat ($1)")
                .replace(/P\(gain\)\s*réf\./gi, 'Chances de gain')
                .replace(/−\s*prép\./gi, '− coût préparation')
                .replace(/\bL(\d+)\s*\(/g, 'Ligne $1 (')
                .replace(/\bMAD\b/g, 'DH')
                .replace(/Profil actif\s*:\s*([a-z0-9_]+)/gi, (_, slug) => `Profil actif : ${slug.replace(/_/g, ' ')}`)
                .replace(/(\d),(\d{3})/g, '$1 $2');

            return { ...q, short_answer: sa, detailed_answer: da };
        },

        toggleDocGuide(key) {
            this.expandedDocGuide[key] = !this.expandedDocGuide[key];
        },

        getDocGuide(doc) {
            // Prefer authoritative backend-matched 3-tier guide & templates (zero misleading fallback!)
            if (doc && doc.guide && doc.guide.what) {
                return {
                    what: doc.guide.what,
                    contents: doc.guide.contents || '',
                    how: doc.guide.how || '',
                    trap: doc.guide.trap || '',
                    validity: doc.guide.validity || null,
                    portal_url: doc.guide.portal_url || null,
                    portal_label: doc.guide.portal_label || null,
                    templates: Array.isArray(doc.templates) ? doc.templates : (Array.isArray(doc.guide.templates) ? doc.guide.templates : []),
                };
            }
            const name = String(doc?.document_name || '').toLowerCase();
            const pid = this.portalId;
            const dl = (type, label) => ({ url: `/api/dossier/${pid}/preparer/download/${type}`, label });

            if (/d[eé]claration\s+sur\s+l.?honneur/.test(name)) {
                return {
                    what: "Engagement légal attestant la régularité de votre entreprise (non-exclusion, exactitude des informations).",
                    contents: "Dénomination sociale, ICE, RC, CNSS, identifiant fiscal, capital, adresse et signataire habilité.",
                    how: "Formulaire conforme au modèle officiel, daté, cacheté et signé (signature électronique qualifiée si dépôt sur marchespublics.gov.ma).",
                    trap: "Omettre la date, le cachet, la signature du représentant légal ou utiliser un modèle périmé.",
                    templates: [dl('declaration_pdf', 'Modèle PDF'), dl('declaration_docx', 'Modèle DOCX')],
                };
            }
            if (/acte\s+d.?engagement/.test(name) || /bpde|bordereau|d[eé]tail\s+estimatif/.test(name)) {
                return {
                    what: "Offre financière officielle : votre engagement ferme sur le montant total (HT, TVA, TTC) et les prix unitaires.",
                    contents: "Prix unitaires HT par ligne, totaux calculés, montant global en chiffres ET en lettres, délai de livraison/exécution.",
                    how: "Remplir le BPDE exact du RC sans modifier les quantités ni les désignations. Signer électroniquement ou manuellement selon le RC.",
                    trap: "Écart arithmétique entre prix unitaire × quantité et total, différence chiffres/lettres, ou case prix laissée vide.",
                    templates: [dl('acte_pdf', 'Acte PDF'), dl('acte_docx', 'Acte DOCX'), dl('devis_xlsx', 'BPDE Excel'), dl('devis_pdf', 'Devis PDF')],
                };
            }
            if (/dossier\s+administratif/.test(name)) {
                return {
                    what: "Preuve de l'existence légale, des pouvoirs du signataire et de la régularité fiscale/sociale.",
                    contents: "Déclaration sur l'honneur, pouvoirs du signataire (statuts/PV), récépissé de cautionnement provisoire, attestations fiscale (< 1 an) et CNSS (< 1 an), extrait RC.",
                    how: "Copies scannées lisibles en PDF (éviter les photos floues). Vérifier la date de validité de chaque attestation avant le dépôt.",
                    trap: "Attestation CNSS ou fiscale expirée (> 1 an), pouvoir du signataire absent si ce n'est pas le gérant unique.",
                    templates: [dl('declaration_pdf', 'Déclaration PDF'), dl('declaration_docx', 'Déclaration DOCX')],
                };
            }
            if (/dossier\s+technique|r[eé]f[eé]rence|m[eé]thodologie|cv/.test(name)) {
                return {
                    what: "Preuve de votre capacité technique et de votre expérience sur des prestations similaires.",
                    contents: "Note de moyens humains/techniques, CV signés de l'équipe clé, attestations de référence signées par les clients (objet, montant, année), diplômes/certifications exigés au RC.",
                    how: "Regrouper en un PDF structuré avec sommaire. Chaque référence doit comporter une attestation client vérifiable (pas seulement une facture).",
                    trap: "Références non justifiées par une attestation signée, CV non signés ou profil ne répondant pas aux années d'expérience exigées.",
                    templates: [dl('technique_pdf', 'Dossier PDF'), dl('technique_docx', 'Dossier DOCX')],
                };
            }
            if (/caution/.test(name)) {
                return {
                    what: "Garantie bancaire provisoire (exigée pour les AO et parfois selon RC) couvrant la validité de votre offre.",
                    contents: "Montant exact indiqué dans l'avis/RC, référence exacte de la consultation, nom de l'acheteur et durée de validité conforme.",
                    how: "Demander à votre banque (ou dépôt électronique sur marchespublics.gov.ma via cautionnement dématérialisé) au moins 48–72h avant la clôture.",
                    trap: "Montant inférieur même de 1 DH, erreur sur le numéro de consultation, ou caution demandée trop tard auprès de la banque.",
                    templates: [],
                };
            }
            if (/cps|rc|additif/.test(name)) {
                return {
                    what: "Pièce contractuelle officielle publiée par l'acheteur (définit les clauses techniques, pénalités et règles de jugement).",
                    contents: "À lire intégralement avant de chiffrer ; certains RC exigent le paraphe/signature de chaque page.",
                    how: "Télécharger la dernière version (incluant tout additif/rectificatif) depuis marchespublics.gov.ma.",
                    trap: "Chiffrer sur une ancienne version sans intégrer un additif ou oublier de parapher/signer si le RC le demande.",
                    templates: [],
                };
            }
            return {
                what: "Pièce spécifique demandée dans les clauses du présent dossier.",
                contents: "Vérifier l'intitulé exact, la forme exigée et les annexes éventuelles dans le RC / Avis d'achat.",
                how: "Fournir un document PDF lisible, daté et signé électroniquement (ou via le portail officiel si pièce dématérialisée).",
                trap: "Document manquant, périmé, illisible ou non signé.",
                templates: [],
            };
        },

        tierBadgeClass(tier) {
            if (tier === 'VAULT') return 'bg-indigo-500/15 border-indigo-500/40 text-indigo-200';
            if (tier === 'TENDER_GEN') return 'bg-emerald-500/15 border-emerald-500/40 text-emerald-200';
            return 'bg-amber-500/15 border-amber-500/40 text-amber-200';
        },

        vaultBadgeLabel(st) {
            const map = {
                PRESENT_VALID: '✓ Au Coffre',
                AWAITING_VERIFICATION: '⏳ À confirmer',
                EXPIRING_SOON: '⚠ Expire bientôt',
                EXPIRED: '✕ Expiré au Coffre',
                MISSING_IN_VAULT: 'Absent du Coffre',
            };
            return map[st] || '';
        },

        vaultBadgeClass(st) {
            if (st === 'PRESENT_VALID') return 'bg-emerald-500/15 border-emerald-500/35 text-emerald-300';
            if (st === 'AWAITING_VERIFICATION') return 'bg-sky-500/15 border-sky-500/35 text-sky-300';
            if (st === 'EXPIRING_SOON') return 'bg-amber-500/15 border-amber-500/35 text-amber-300';
            if (st === 'EXPIRED') return 'bg-rose-500/15 border-rose-500/35 text-rose-300';
            return 'bg-slate-800/80 border-slate-700 text-slate-400';
        },

        get qaCategories() {
            const all = Array.isArray(this.report?.questions_and_answers) ? this.report.questions_and_answers : [];
            const set = new Set(all.map((q) => q.related_section).filter(Boolean));
            const labels = {
                opportunity: 'Opportunité',
                executive_decision: 'Décision',
                documentation: 'Documents',
                eligibility: 'Éligibilité',
                sourcing: 'Sourcing',
                financial_analysis: 'Finance',
                action_plan: 'Actions',
            };
            return Array.from(set).map((code) => ({ code, label: labels[code] || code }));
        },

        _docMatchesActiveLens(doc) {
            const lens = this.activeLens || 'all';
            if (lens === 'all' || lens === 'gm') return true;
            const code = String(doc?.canonical_code || '').toLowerCase();
            const env = String(doc?.envelope || '').toLowerCase();
            if (lens === 'cfo') {
                return ['attestation_fiscale', 'cautionnement_provisoire', 'acte_engagement', 'bpde', 'devis_bdc', 'rib', 'financial_statements', 'assurance_rc_pro', 'assurance_trc', 'paiement_cnss'].includes(code) || env === 'env3_financial';
            }
            if (lens === 'presales') {
                return ['technical_offer', 'technical_reference', 'cv_diploma', 'iso_certificate', 'oem_authorization', 'reseller_certificate', 'passi_provider', 'passi_auditor', 'btp_qualification', 'bet_agrement', 'cps_rc_signed'].includes(code) || env === 'env2_tech_offer';
            }
            if (lens === 'compliance') {
                return ['declaration_honneur', 'statuts_societe', 'procuration_pouvoirs', 'rc_modele_9', 'attestation_cnss', 'bds_cnss', 'liste_nominative_salaries', 'bulletins_paie_virements', 'cv_diploma', 'esign_certificate_meta', 'assurance_accidents_travail', 'agent_carte_pro'].includes(code) || env === 'env1_admin_tech';
            }
            return true;
        },

        get docGroups() {
            const d = this.documentation;
            const tf = this.docTierFilter || 'all';
            const prioOnly = Boolean(this.docPriorityOnly) && this.activeLens && this.activeLens !== 'all';
            const filt = (arr) => (arr || []).filter((it) => {
                if (tf !== 'all' && it.tier && it.tier !== tf) return false;
                if (prioOnly && !this._docMatchesActiveLens(it)) return false;
                return true;
            });
            return [
                { key: 'submission', title: '1. Pièces obligatoires au dépôt', tone: 'rose', items: filt(d.submission_documents) },
                { key: 'conditional', title: '2. Pièces d’éligibilité conditionnelles', tone: 'amber', items: filt(d.conditional_eligibility_documents) },
                { key: 'after_award', title: '3. Pièces après attribution', tone: 'cyan', items: filt(d.after_award_documents) },
                { key: 'execution', title: '4. Livraison, réception & paiement', tone: 'emerald', items: filt(d.delivery_acceptance_payment_documents) },
                { key: 'buyer', title: '5. Pièces acheteur / tiers', tone: 'slate', items: filt(d.buyer_or_other_party_documents) },
            ].filter((g) => g.items.length > 0);
        },

        openInlineVaultUpload(doc, replaceDocId = null) {
            this.inlineVaultDoc = doc;
            this.inlineVaultReplaceId = replaceDocId || null;
            this.inlineVaultFile = null;
            const tenderOnlyCodes = ['cautionnement_provisoire', 'declaration_honneur', 'acte_engagement', 'bpde', 'cps_rc_signed', 'devis_bdc', 'technical_offer', 'assurance_trc'];
            const isTenderDoc = tenderOnlyCodes.includes(doc?.canonical_code) || doc?.tier === 'TENDER_GEN' || doc?.tier === 'EXTERNAL';
            this.inlineVaultScope = isTenderDoc ? 'tender' : 'vault';
            this.inlineVaultSignedFinal = Boolean(isTenderDoc);
        },

        async loadPrepFolder() {
            if (!this.portalId) return;
            this.prepFolderLoading = true;
            try {
                const r = await window.BergagAPI.get(`/api/documents/tender/${this.portalId}/folder`).catch(() => null);
                if (r && r.ok) {
                    const data = await r.json();
                    if (data && data.folder_id) this.prepFolder = data;
                }
            } catch (_) {} finally {
                this.prepFolderLoading = false;
            }
        },

        getFolderFileForDoc(doc) {
            const files = this.prepFolder?.files;
            if (!Array.isArray(files) || !doc) return null;
            const code = String(doc.canonical_code || '').toLowerCase();
            if (!code) return null;
            const match = files.find((f) => String(f.document_type_code || '').toLowerCase() === code && f.is_tender_specific);
            return match || files.find((f) => String(f.document_type_code || '').toLowerCase() === code) || null;
        },

        _zipBaseName(fn) {
            return String(fn || '').replace(/\\/g, '/').split('/').pop().trim();
        },

        getAttachmentFileUrl(zipPath, inline = false) {
            if (!this.portalId || !zipPath) return '#';
            return `/api/tenders/${this.portalId}/attachment/file?path=${encodeURIComponent(zipPath)}&inline=${inline ? 'true' : 'false'}`;
        },

        get envelopeMode() {
            const pfMode = this.prepFolder?.envelope_mode;
            if (pfMode === '2_env' || pfMode === '3_env') return pfMode;
            const txt = String(this.documentation?.envelopes_summary || '').toLowerCase();
            if (/\b(?:2|deux)\s+enveloppes?\b/.test(txt)) return '2_env';
            if (txt.includes('dossier administratif') && txt.includes('dossier technique') && /(?:1[èe]re|premi[èe]re)\b/.test(txt)) return '2_env';
            return '3_env';
        },

        get requiresIndividualPortalESign() {
            const rule = String(this.documentation?.electronic_signature_rule || '').toLowerCase();
            return /(?:s[ée]par[ée]ment|individuellement|chaque pi[èe]ce|via le portail)/.test(rule);
        },

        docRequiresPortalESign(doc) {
            if (!this.requiresIndividualPortalESign || !doc) return false;
            const code = String(doc.canonical_code || '').toLowerCase();
            const name = String(doc.document_name || '').toLowerCase();
            const rule = String(this.documentation?.electronic_signature_rule || '').toLowerCase();
            if (doc.responsible_party && doc.responsible_party !== 'company') return false;
            const isFin = ['bpde', 'devis_bdc', 'acte_engagement'].includes(code) || /acte\s+d['’]engagement|bordereau|b\.?p\.?u|b\.?p\.?d\.?e|offre\s+financi/.test(name);
            const isCpsRc = code === 'cps_rc_signed' || /\bcps\b|\brc\b|paraph/.test(name);
            if (isFin || isCpsRc) return true;
            if (rule.includes('administratif') || rule.includes('chaque pi')) {
                const env = String(doc.envelope || '').toLowerCase();
                return env !== 'env2_technique' && !/m[ée]moire\s+technique|planning|r[ée]f[ée]rences/.test(name);
            }
            return false;
        },

        get vectorAuditSummary() {
            const vr = this.documentation?.vector_review || {};
            const filesInZip = Array.isArray(vr.files_in_zip) ? vr.files_in_zip : [];
            const filesInVec = Array.isArray(vr.files_in_vectors) ? vr.files_in_vectors : [];
            const vecBases = new Set(filesInVec.map((f) => this._zipBaseName(f).toLowerCase()));
            const rawMissing = Array.isArray(vr.missing_from_vectors) ? vr.missing_from_vectors : [];

            const classify = (fn) => {
                const base = this._zipBaseName(fn);
                const low = base.toLowerCase();
                if (!low) return null;
                if (/(?:^|[^a-z0-9])(ae|acte[\s_-]*d[\s'’_-]*engagement)(?:$|[^a-z0-9])/.test(low)) {
                    return { filename: fn, basename: base, kind: 'ae', label: "Acte d'engagement", doc_code: 'acte_engagement' };
                }
                if (/(?:^|[^a-z0-9])(dh|declaration|déclaration[\s_-]*honneur)(?:$|[^a-z0-9])/.test(low)) {
                    return { filename: fn, basename: base, kind: 'dh', label: "Déclaration sur l'honneur", doc_code: 'declaration_honneur' };
                }
                if (/(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau)(?:$|[^a-z0-9])/.test(low)) {
                    return { filename: fn, basename: base, kind: 'bpde', label: 'Bordereau des prix', doc_code: 'bpde' };
                }
                if (/(?:^|[^a-z0-9])(cps|cctp|tdr|cahier|prescription)(?:$|[^a-z0-9])/.test(low)) {
                    return { filename: fn, basename: base, kind: 'cps', label: 'CPS (à parapher)', doc_code: 'cps_rc_signed' };
                }
                if (/(?:^|[^a-z0-9])(rc|reglement|règlement)(?:$|[^a-z0-9])/.test(low)) {
                    return { filename: fn, basename: base, kind: 'rc', label: 'RC (à parapher)', doc_code: 'cps_rc_signed' };
                }
                return null;
            };

            const isCriticalName = (fn) => {
                const low = this._zipBaseName(fn).toLowerCase();
                return /(?:^|[^a-z0-9])(rc|reglement|règlement|cps|cctp|tdr|avis)(?:$|[^a-z0-9])/.test(low);
            };

            const trueMissing = (Array.isArray(vr.critical_missing_from_vectors) ? vr.critical_missing_from_vectors : rawMissing.filter((fn) => {
                const baseLow = this._zipBaseName(fn).toLowerCase();
                return !vecBases.has(baseLow) && isCriticalName(fn);
            }));

            let officialTemplates = Array.isArray(vr.official_templates) ? vr.official_templates : [];
            if (!officialTemplates.length) {
                const pool = Array.from(new Set([...filesInZip, ...rawMissing, ...filesInVec]));
                const seen = new Set();
                officialTemplates = [];
                for (const fn of pool) {
                    const cls = classify(fn);
                    if (cls && !seen.has(cls.kind + ':' + cls.basename.toLowerCase())) {
                        officialTemplates.push(cls);
                        seen.add(cls.kind + ':' + cls.basename.toLowerCase());
                    }
                }
            }
            return {
                criticalMissing: trueMissing.map((fn) => this._zipBaseName(fn)),
                officialTemplates,
                totalChunks: vr.total_chunks_in_vectors || 0,
                rcChunks: vr.rc_chunks_count || 0,
                cpsChunks: vr.cps_chunks_count || 0,
                avisChunks: vr.avis_chunks_count || 0,
                verified: Boolean(vr.verified_against_pdfs),
            };
        },

        getOfficialTemplateForDoc(doc) {
            const tpls = this.vectorAuditSummary.officialTemplates || [];
            if (!tpls.length || !doc) return null;
            const code = String(doc.canonical_code || '').toLowerCase();
            const name = String(doc.document_name || '').toLowerCase();
            if (code === 'acte_engagement' || /acte\s+d['’]engagement/.test(name)) {
                return tpls.find((t) => t.kind === 'ae') || null;
            }
            if (code === 'declaration_honneur' || /d[ée]claration\s+sur\s+l['’]honneur/.test(name)) {
                return tpls.find((t) => t.kind === 'dh') || null;
            }
            if (code === 'bpde' || code === 'devis_bdc' || /bordereau|b\.?p\.?u|b\.?p\.?d\.?e/.test(name)) {
                return tpls.find((t) => t.kind === 'bpde') || null;
            }
            if (/\bcps\b/.test(name) && !/\brc\b/.test(name)) {
                return tpls.find((t) => t.kind === 'cps') || null;
            }
            if (/\brc\b|r[èe]glement\s+de\s+consultation/.test(name) && !/\bcps\b/.test(name)) {
                return tpls.find((t) => t.kind === 'rc') || null;
            }
            return null;
        },

        getDisplayEnvelopeLabel(doc) {
            if (!doc) return '';
            if (this.envelopeMode === '2_env') {
                const code = String(doc.canonical_code || '').toLowerCase();
                const name = String(doc.document_name || '').toLowerCase();
                const isFin = ['bpde', 'devis_bdc', 'acte_engagement'].includes(code) || /acte\s+d['’]engagement|bordereau|b\.?p\.?u|b\.?p\.?d\.?e|offre\s+financi/.test(name);
                return isFin ? 'Env. 2 · Financier' : 'Env. 1 · Admin / Tech / CPS-RC';
            }
            return doc.envelope_label || '';
        },

        get portalChecklistSummary() {
            const sub = Array.isArray(this.documentation?.submission_documents) ? this.documentation.submission_documents : [];
            const isTwoEnv = this.envelopeMode === '2_env';
            let e1T = 0, e1R = 0, e2T = 0, e2R = 0, e3T = 0, e3R = 0, eSign = 0;
            for (const doc of sub) {
                const ready = doc.evidence_status === 'PROVIDED_AND_VALID' || Boolean(this.getFolderFileForDoc(doc)?.is_signed_final);
                const code = String(doc.canonical_code || '').toLowerCase();
                const name = String(doc.document_name || '').toLowerCase();
                const isFin = ['bpde', 'devis_bdc', 'acte_engagement'].includes(code) || /acte\s+d['’]engagement|bordereau|b\.?p\.?u|b\.?p\.?d\.?e|offre\s+financi/.test(name);
                const isTech = String(doc.envelope || '').toLowerCase() === 'env2_technique' || /m[ée]moire\s+technique|planning|r[ée]f[ée]rences/.test(name);
                if (this.docRequiresPortalESign(doc)) eSign += 1;
                if (isTwoEnv) {
                    if (isFin) { e2T += 1; if (ready) e2R += 1; }
                    else { e1T += 1; if (ready) e1R += 1; }
                } else {
                    if (isFin) { e3T += 1; if (ready) e3R += 1; }
                    else if (isTech) { e2T += 1; if (ready) e2R += 1; }
                    else { e1T += 1; if (ready) e1R += 1; }
                }
            }
            const totalSubmission = sub.length;
            const totalReady = e1R + e2R + e3R;
            return {
                isTwoEnv,
                env1Label: isTwoEnv ? 'Env. 1 (Admin/Tech/CPS-RC)' : 'Env. 1 (Admin)',
                env2Label: isTwoEnv ? 'Env. 2 (Financier)' : 'Env. 2 (Tech)',
                env3Label: 'Env. 3 (Financier)',
                env1Total: e1T, env1Ready: e1R,
                env2Total: e2T, env2Ready: e2R,
                env3Total: e3T, env3Ready: e3R,
                eSignCount: eSign,
                totalSubmission,
                totalReady,
                missingCount: Math.max(0, totalSubmission - totalReady),
            };
        },

        getWizardKindForDoc(doc) {
            const code = String(doc?.canonical_code || '').toLowerCase();
            const name = String(doc?.document_name || '').toLowerCase();
            if (code === 'bpde' || code === 'devis_bdc' || /bordereau|devis|b\.?p\.?d\.?e/.test(name)) return 'devis';
            if (code === 'acte_engagement' || /acte\s+d['’]engagement/.test(name)) return 'acte';
            if (code === 'declaration_honneur' || /d[ée]claration\s+sur\s+l['’]honneur/.test(name)) return 'declaration';
            if (code === 'cautionnement_provisoire' || /cautionnement\s+provisoire/.test(name)) return 'caution_banque';
            if (code === 'technical_offer' || /m[ée]moire\s+technique|m[ée]thodologie/.test(name)) return 'technique';
            return null;
        },

        async openDocWizard(doc) {
            const kind = this.getWizardKindForDoc(doc);
            if (!kind) return;
            this.docWizardDoc = doc;
            this.docWizardOpen = true;
            this.docWizardLoading = true;
            this.docWizardResult = null;
            this.docWizardError = '';
            this.docWizardCtx = null;
            this.docWizardFields = {};
            this.docWizardFormat = kind === 'caution_banque' ? 'docx' : 'pdf';
            try {
                const r = await window.BergagAPI.get(`/api/dossier/${this.portalId}/preparer/wizard/${encodeURIComponent(kind)}`);
                const data = await r.json().catch(() => ({}));
                if (!r.ok) {
                    this.docWizardError = data.detail || 'Impossible de charger l’assistant documentaire.';
                    return;
                }
                this.docWizardCtx = data;
                const fMap = {};
                for (const f of (data.fields || [])) fMap[f.key] = f.value || '';
                this.docWizardFields = fMap;
                this.docWizardCustomMargin = Number(data.default_margin_pct || this.targetMarginPct || 25);
                const rec = (data.scenarios || []).find((s) => s.recommended) || (data.scenarios || [])[0] || null;
                this.docWizardSelectedScenarioKey = rec ? rec.key : 'custom';
                if (rec) {
                    this.docWizardCustomMargin = Number(rec.margin_pct || 25);
                    this.docWizardMarginBasis = rec.margin_basis || 'selling_price';
                }
                this.docWizardSyncActe = Boolean(data.supports_sync_acte);
            } catch (_) {
                this.docWizardError = 'Erreur réseau lors du chargement.';
            } finally {
                this.docWizardLoading = false;
            }
        },

        selectWizardScenario(sc) {
            if (!sc) {
                this.docWizardSelectedScenarioKey = 'custom';
                return;
            }
            this.docWizardSelectedScenarioKey = sc.key;
            this.docWizardCustomMargin = Number(sc.margin_pct || 25);
            this.docWizardMarginBasis = sc.margin_basis || 'selling_price';
        },

        async submitDocWizard() {
            if (!this.docWizardCtx || this.docWizardSubmitting) return;
            this.docWizardSubmitting = true;
            this.docWizardError = '';
            const scObj = (this.docWizardCtx.scenarios || []).find((s) => s.key === this.docWizardSelectedScenarioKey) || null;
            try {
                const r = await window.BergagAPI.post(`/api/dossier/${this.portalId}/preparer/generate-to-hub`, {
                    doc_type: this.docWizardCtx.kind,
                    format: this.docWizardFormat,
                    margin_pct: this.docWizardCtx.supports_scenario ? Number(this.docWizardCustomMargin || 25) : null,
                    margin_basis: this.docWizardMarginBasis || 'selling_price',
                    scenario_name: scObj ? scObj.name : (this.docWizardCtx.supports_scenario ? `Personnalisé (${this.docWizardCustomMargin}%)` : null),
                    total_ttc_ref: scObj ? scObj.selling_price_ttc : null,
                    fields: this.docWizardFields,
                    sync_acte: Boolean(this.docWizardSyncActe),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok || !data.success) {
                    this.docWizardError = data.detail || 'Erreur lors de la génération.';
                    return;
                }
                this.docWizardResult = data;
                if (data.folder) this.prepFolder = data.folder;
                Alpine.store('app')?.showToast?.(
                    data.synced_acte
                        ? 'Devis & Acte d’engagement enregistrés dans le dossier de préparation !'
                        : 'Document généré et enregistré dans le dossier de préparation !',
                    'success'
                );
            } catch (_) {
                this.docWizardError = 'Erreur réseau pendant la génération.';
            } finally {
                this.docWizardSubmitting = false;
            }
        },

        async submitInlineVaultUpload() {
            if (!this.inlineVaultDoc || !this.inlineVaultFile || this.inlineVaultUploading) return;
            this.inlineVaultUploading = true;
            try {
                const fd = new FormData();
                fd.append('file', this.inlineVaultFile);
                fd.append('document_type_code', this.inlineVaultDoc.canonical_code || '');
                fd.append('title', this.inlineVaultDoc.document_name || this.inlineVaultFile.name);
                if (this.inlineVaultReplaceId) {
                    fd.append('replace_document_id', this.inlineVaultReplaceId);
                } else {
                    const isTender = this.inlineVaultScope === 'tender';
                    fd.append('is_tender_specific', isTender ? 'true' : 'false');
                    if (isTender) fd.append('source_portal_id', String(this.portalId));
                }
                if (this.inlineVaultScope === 'tender') {
                    fd.append('source_portal_id', String(this.portalId));
                }
                if (this.inlineVaultSignedFinal) {
                    fd.append('is_signed_final', 'true');
                }
                const r = await fetch('/api/documents/upload', { method: 'POST', credentials: 'same-origin', body: fd });
                if (!r.ok) {
                    const err = await r.json().catch(() => ({}));
                    Alpine.store('app')?.showToast?.(err.detail || 'Erreur lors du dépôt dans le Coffre.', 'error');
                    return;
                }
                const wasReplace = Boolean(this.inlineVaultReplaceId);
                const docToMark = this.inlineVaultDoc;
                const markValid = Boolean(this.inlineVaultSignedFinal);
                this.inlineVaultDoc = null;
                this.inlineVaultReplaceId = null;
                this.inlineVaultFile = null;
                this.inlineVaultSignedFinal = false;
                Alpine.store('app')?.showToast?.(wasReplace ? 'Nouvelle version (v+1) enregistrée dans le dossier.' : 'Pièce déposée et liée au dossier de préparation.', 'success');
                window.dispatchEvent(new CustomEvent('hub-vault-updated', { detail: { portalId: this.portalId } }));
                await this.loadPrepFolder();
                if (markValid && docToMark && this.canEditEvidence) {
                    await this.updateDocumentStatus(docToMark, 'PROVIDED_AND_VALID');
                }
                await this.refreshReportOnly();
            } catch {
                Alpine.store('app')?.showToast?.('Erreur réseau pendant le dépôt.', 'error');
            } finally {
                this.inlineVaultUploading = false;
            }
        },

        async confirmVaultDoc(doc) {
            if (!doc?.matched_vault_doc_id || this.confirmingVaultDocId) return;
            this.confirmingVaultDocId = doc.matched_vault_doc_id;
            try {
                const r = await fetch(`/api/documents/items/${doc.matched_vault_doc_id}`, {
                    method: 'PATCH',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ verification_status: 'confirmed', clear_needs_review: true }),
                });
                if (!r.ok) {
                    const err = await r.json().catch(() => ({}));
                    Alpine.store('app')?.showToast?.(err.detail || 'Permission insuffisante pour confirmer cette pièce.', 'error');
                    return;
                }
                Alpine.store('app')?.showToast?.('Pièce confirmée au Coffre.', 'success');
                window.dispatchEvent(new CustomEvent('hub-vault-updated', { detail: { portalId: this.portalId } }));
                await this.refreshReportOnly();
            } catch {
                Alpine.store('app')?.showToast?.('Erreur réseau pendant la confirmation.', 'error');
            } finally {
                this.confirmingVaultDocId = null;
            }
        },

        async requestVaultDoc(doc) {
            const code = doc?.canonical_code;
            if (!code) return;
            try {
                const r = await fetch('/api/documents/requests', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        document_type_code: code,
                        title: doc.document_name || code,
                        linked_portal_id: Number(this.portalId),
                    }),
                });
                if (!r.ok) {
                    const err = await r.json().catch(() => ({}));
                    Alpine.store('app')?.showToast?.(err.detail || 'Impossible de créer la demande.', 'error');
                    return;
                }
                Alpine.store('app')?.showToast?.('Demande créée et liée à ce marché dans le Coffre.', 'success');
            } catch {
                Alpine.store('app')?.showToast?.('Erreur réseau lors de la demande.', 'error');
            }
        },

        async refreshReportOnly() {
            try {
                const reportUrl = this.selectedMode
                    ? `/api/tenders/${this.portalId}/ai-v3/report?mode=${encodeURIComponent(this.selectedMode)}`
                    : `/api/tenders/${this.portalId}/ai-v3/report`;
                const reportRes = await window.BergagAPI.get(reportUrl);
                if (reportRes?.report) this.report = reportRes.report;
            } catch {}
        },

        get allDocCount() {
            return this.docGroups.reduce((acc, g) => acc + g.items.length, 0);
        },

        get hasMissingDocsFlag() {
            return this.docGroups.some((g) =>
                (g.items || []).some((d) =>
                    ['MISSING', 'EXPIRED', 'PROVIDED_BUT_EXPIRED', 'NOT_PROVIDED', 'NOT_READY'].includes(
                        String(d?.evidence_status || d?.status || '').toUpperCase()
                    )
                )
            );
        },

        get hasHighRiskFlag() {
            return (this.report?.risk_register || []).some((r) =>
                ['CRITICAL', 'BLOQUANT', 'HIGH', 'MAJEUR'].includes(
                    String(r?.severity || r?.level || '').toUpperCase()
                )
            );
        },

        selectTab(tabId, el = null) {
            this.activeTab = tabId;
            if (tabId === 'timeline') this.timelineOpen = true;
            this.$nextTick(() => {
                try {
                    const targetBtn = el || document.querySelector(`[data-analysis-tab="${tabId}"]`);
                    targetBtn?.scrollIntoView?.({ inline: 'center', block: 'nearest', behavior: 'smooth' });
                    const navEl = document.getElementById('analysis-tabs-nav');
                    if (navEl) {
                        const navTop = navEl.getBoundingClientRect().top + window.scrollY;
                        if (window.scrollY > navTop + 40) {
                            window.scrollTo({ top: Math.max(0, navTop - 6), behavior: 'smooth' });
                        }
                    }
                } catch (_) {}
            });
        },

        get harmonizedConfidenceReason() {
            const raw = String(this.simGroundedCost?.price_confidence_reason || '').trim();
            if (!raw) return 'Ajoutez un devis fournisseur pour atteindre une confiance maximale.';
            const wf = this.costWaterfallSummary;
            const liveTtc = wf.fullTtc || 0;
            if (liveTtc > 0 && /notre co[ûu]t de base \([^)]+DH TTC\)/i.test(raw)) {
                const fmt = `${Math.round(liveTtc).toLocaleString('fr-FR')} DH TTC`;
                return raw.replace(/notre co[ûu]t de base \([^)]+DH TTC\)/i, `notre coût complet actuel (${fmt})`);
            }
            return raw;
        },

        get costWaterfallSummary() {
            const sc = this.selectedCommercialScenario || (this.commercial?.pricing_scenarios || [])[1] || (this.commercial?.pricing_scenarios || [])[0] || null;
            const bpdeLines = Array.isArray(this.pricingLimits?.bpde_lines) ? this.pricingLimits.bpde_lines : [];
            const bpdeSumHt = bpdeLines.reduce((acc, ln) => {
                const t = ln?.total_ht != null ? Number(ln.total_ht) : (Number(ln?.qty || 0) * Number(ln?.pu_ht || 0));
                return acc + (Number.isFinite(t) ? t : 0);
            }, 0);
            const fullHt = Number(sc?.full_cost_ht ?? this.commercial?.full_cost_ht ?? this.pricingLimits?.bpde_full_cost_ht ?? 0);
            const tvaRate = Number(this.simGroundedCost?.tva_rate_used ?? 20) / 100;
            const fullTtc = fullHt > 0 ? Math.round(fullHt * (1 + tvaRate)) : 0;
            const directHt = bpdeSumHt > 0 ? Math.round(bpdeSumHt) : Math.round(fullHt);
            const overheadHt = fullHt > 0 && directHt > 0 && fullHt > directHt ? Math.round(fullHt - directHt) : 0;
            return {
                hasData: fullHt > 0,
                directHt,
                overheadHt,
                fullHt: Math.round(fullHt),
                fullTtc,
                sellHt: sc ? Math.round(Number(sc.selling_price_ht || 0)) : 0,
                sellTtc: sc ? Math.round(Number(sc.selling_price_ttc || 0)) : 0,
                marginPct: sc ? sc.margin_pct : null,
            };
        },

        get canEditEvidence() {
            const u = Alpine.store('app')?.currentUser;
            const role = u?.role;
            return role === 'admin' || role === 'analyst';
        },

        get canVerifyVaultDocs() {
            const app = Alpine.store('app');
            return Boolean(app?.currentUser?.role === 'admin' || app?.hasPermission?.('documents:verify') || app?.hasPermission?.('documents:verify_finance') || app?.hasPermission?.('documents:verify_hr') || app?.hasPermission?.('documents:verify_tech'));
        },

        verdictLabel(v) {
            const key = String(v || '').trim().toUpperCase().replace(/-/g, '_');
            const map = {
                GO: 'GO · Participer',
                GO_WITH_CONDITIONS: 'GO sous conditions',
                GO_CONDITIONAL: 'GO sous conditions',
                STUDY: 'À étudier',
                REVIEW_REQUIRED: 'Revue requise',
                INSUFFICIENT_INFO: 'Données insuffisantes',
                ANALYSIS_IN_PROGRESS: 'Analyse en cours',
                NO_GO: 'NO-GO · Écarter',
                UNKNOWN: 'À préciser',
            };
            return map[key] || (v ? String(v).replace(/_/g, ' ') : '—');
        },

        levelLabel(v) {
            const key = String(v || '').trim().toUpperCase().replace(/-/g, '_');
            const map = {
                LOW: 'Faible',
                VERY_LOW: 'Très faible',
                MEDIUM: 'Moyen',
                MODERATE: 'Modéré',
                HIGH: 'Élevé',
                VERY_HIGH: 'Très élevé',
                PARTIAL: 'Partielle',
                FULL: 'Complète',
                COMPLETE: 'Complète',
                INSUFFICIENT: 'Insuffisante',
                UNKNOWN: 'À préciser',
            };
            return map[key] || (v ? String(v).replace(/_/g, ' ') : '—');
        },

        profileMatchLabel(v) {
            const key = String(v || '').trim().toUpperCase().replace(/-/g, '_');
            const map = {
                ELIGIBLE: 'Éligible',
                MATCH: 'Compatible',
                PARTIAL: 'Partiel',
                PARTIAL_MATCH: 'Partiel',
                INELIGIBLE: 'Non éligible',
                NOT_ELIGIBLE: 'Non éligible',
                NO_MATCH: 'Hors profil',
                UNKNOWN: 'À vérifier',
                PENDING: 'À vérifier',
            };
            return map[key] || (v ? String(v).replace(/_/g, ' ') : (this.isHardNoGo ? 'À vérifier' : 'OK'));
        },

        matchTypeLabel(v) {
            const map = { exact: 'Exacte', equivalent: 'Équivalente', unknown: 'À vérifier' };
            return map[String(v || '').toLowerCase()] || 'À vérifier';
        },

        priceStatusLabel(v) {
            const map = {
                VERIFIED_QUOTE: 'Devis vérifié',
                GROUNDED_WEB: 'Source web vérifiée',
                SNIPPET_ONLY: 'À confirmer',
                USER_ENTERED: 'Saisi manuellement',
                REJECTED: 'Écarté',
            };
            return map[String(v || '').toUpperCase()] || (v ? String(v).replace(/_/g, ' ') : 'À confirmer');
        },

        get effectiveVerdict() {
            if (this.running) return 'ANALYSIS_IN_PROGRESS';
            const raw = String(this.decision.verdict || '').toUpperCase();
            if (!raw) return 'INSUFFICIENT_INFO';
            const comp = String(this.report?.meta?.data_completeness || '').toUpperCase();
            if ((raw === 'STUDY' || raw === 'UNKNOWN') && comp === 'LOW') return 'INSUFFICIENT_INFO';
            return raw;
        },

        get isHardNoGo() {
            const v = String(this.decision.verdict || '').toUpperCase();
            if (v !== 'NO_GO' && v !== 'NO-GO') return false;
            return (this.hardBlockersList || []).length > 0;
        },

        get formattedDeadline() {
            const raw = this.opportunity.submission_deadline || this.tender?.deadline_at;
            if (!raw) return 'Non précisée';
            const d = new Date(raw);
            if (Number.isNaN(d.getTime())) return String(raw);
            try {
                return new Intl.DateTimeFormat('fr-MA', {
                    timeZone: 'Africa/Casablanca',
                    weekday: 'short',
                    day: '2-digit',
                    month: 'short',
                    year: 'numeric',
                    hour: '2-digit',
                    minute: '2-digit',
                }).format(d) + ' (Casablanca)';
            } catch (_) {
                return d.toLocaleString('fr-FR');
            }
        },

        get deadlineUrgencyClass() {
            const days = this.delivery?.working_days_remaining;
            if (days == null) return 'text-slate-600 dark:text-slate-300';
            if (Number(days) <= 0) return 'text-rose-600 dark:text-rose-400 font-bold';
            if (Number(days) <= 2) return 'text-amber-700 dark:text-amber-300 font-bold';
            return 'text-emerald-700 dark:text-emerald-300 font-semibold';
        },

        get complexityTooltip() {
            const map = {
                P1: 'Priorité P1 : opportunité stratégique / forte adéquation et faible friction.',
                P2: 'Priorité P2 : opportunité attractive nécessitant quelques vérifications.',
                P3: 'Priorité P3 : complexité ou risque modéré — à instruire prudemment.',
                P4: 'Priorité P4 : forte friction, faible espérance ou blocage d’éligibilité.',
            };
            return map[String(this.decision.priority_tier || '').toUpperCase()] || 'Niveau de priorité calculé par Mostachar.';
        },

        get hardBlockersList() {
            const raw = Array.isArray(this.decision.critical_blockers) ? this.decision.critical_blockers : [];
            return raw.map((b) => ({
                title: typeof b === 'string' ? b : (b.title || b.code || 'Blocage critique'),
                detail: typeof b === 'string' ? b : (b.detail || b.description || ''),
                reversible: Boolean(b && b.reversible),
            }));
        },

        get verificationItemsList() {
            const rawCond = Array.isArray(this.decision.conditions_to_go) ? this.decision.conditions_to_go : [];
            if (this.isHardNoGo) {
                return rawCond.filter((c) => !/passer\s+go/i.test(String(c)));
            }
            return rawCond;
        },

        get commercialRisksList() {
            const risks = Array.isArray(this.report?.risk_register) ? this.report.risk_register : [];
            return risks.filter((r) => {
                const cat = String(r.category || '').toUpperCase();
                return cat !== 'ELIGIBILITY' && cat !== 'LEGAL';
            }).slice(0, 4);
        },

        verdictBadgeClass(v) {
            const k = String(v || '').toUpperCase();
            if (k === 'GO') return 'bg-emerald-50 text-emerald-800 border-emerald-200 dark:bg-emerald-500/20 dark:text-emerald-300 dark:border-emerald-500/45';
            if (k === 'GO_WITH_CONDITIONS') return 'bg-cyan-50 text-cyan-800 border-cyan-200 dark:bg-cyan-500/20 dark:text-cyan-300 dark:border-cyan-500/45';
            if (k === 'NO_GO' || k === 'NO-GO') return 'bg-rose-50 text-rose-800 border-rose-200 dark:bg-rose-500/20 dark:text-rose-300 dark:border-rose-500/45';
            if (k === 'INSUFFICIENT_INFO' || k === 'ANALYSIS_IN_PROGRESS') return 'bg-slate-100 text-slate-700 border-slate-300 dark:bg-slate-800 dark:text-slate-200 dark:border-slate-600';
            return 'bg-amber-50 text-amber-800 border-amber-200 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/45';
        },

        severityClass(sev) {
            const s = String(sev || '').toUpperCase();
            if (s === 'CRITICAL' || s === 'BLOQUANT') return 'bg-rose-500/20 text-rose-300 border-rose-500/40';
            if (s === 'HIGH' || s === 'MAJEUR') return 'bg-amber-500/20 text-amber-300 border-amber-500/40';
            return 'bg-slate-800 text-slate-300 border-slate-700';
        },

        evidenceLabel(st) {
            const map = {
                PROVIDED_AND_VALID: 'Fournie & valide',
                PROVIDED_BUT_EXPIRED: 'Fournie (expirée)',
                PROVIDED_BUT_INCOMPLETE: 'Fournie (incomplète)',
                PROVIDED_BUT_SCOPE_MISMATCH: 'Hors périmètre',
                NOT_PROVIDED: 'Non fournie',
                VERIFIED: 'Vérifiée',
                AVAILABLE: 'Disponible',
                EXPIRED: 'Expirée',
                MISSING: 'Manquante',
                PENDING: 'En attente',
                NOT_VERIFIED: 'Non vérifiée',
                NOT_REQUIRED: 'Non requise',
                READY: 'Prêt',
                READY_WITH_CONDITIONS: 'Prêt sous conditions',
                NOT_READY: 'Non prêt',
                CONDITIONAL: 'Conditionnel',
                NOT_APPLICABLE: 'Non applicable',
                UNKNOWN: 'À confirmer',
            };
            return map[String(st || '').toUpperCase()] || (st || '—');
        },

        procedureLabel(p) {
            const map = {
                BDC_ART_91: 'Bon de Commande (Décret 2-22-431, Art. 91)',
                AO_OUVERT: 'Appel d\'Offres Ouvert',
                AO_SIMPLIFIE: 'Appel d\'Offres Simplifié',
                AO_RESTREINT: 'Appel d\'Offres Restreint',
            };
            return map[String(p || '').toUpperCase()] || (p || '—');
        },

        routeLabel(r) {
            const map = {
                ELECTRONIC: 'Électronique (marchespublics.gov.ma)',
                PHYSICAL: 'Physique (sous pli fermé)',
                MIXED_CHECK_NOTICE: 'Mixte — vérifier l\'avis',
                UNKNOWN: 'Non précisé (à vérifier dans l\'avis)',
            };
            return map[String(r || '').toUpperCase()] || (r || '—');
        },

        matchLabel(m) {
            const map = {
                oui: 'Oui — aligné avec le profil',
                partiel: 'Partiel — vérification conseillée',
                non: 'Non — hors métier actuel',
            };
            return map[String(m || '').toLowerCase()] || (m || 'À confirmer');
        },

        riskLevelLabel(r) {
            const map = {
                faible: 'Faible',
                moyen: 'Moyen',
                eleve: 'Élevé',
                low: 'Faible',
                medium: 'Moyen',
                high: 'Élevé',
                critical: 'Critique',
                bloquant: 'Bloquant',
                majeur: 'Majeur',
                mineur: 'Mineur',
            };
            return map[String(r || '').toLowerCase()] || (r || '—');
        },

        partyLabel(p) {
            const map = {
                BIDDER: 'Votre entreprise',
                BUYER: 'Acheteur public',
                SUPPLIER: 'Fournisseur',
                MANUFACTURER: 'Fabricant / Éditeur',
                PARTNER: 'Partenaire / Sous-traitant',
                AUTHORITY: 'Administration / Acheteur',
                BIDDER_AND_BUYER: 'Vous & Acheteur',
                BIDDER_OR_PARTNER: 'Vous ou partenaire',
                SUPPLIER_OR_MANUFACTURER: 'Fournisseur / Fabricant',
                INTERNAL_TEAM: 'Équipe interne',
                PRE_SALES: 'Avant-vente',
            };
            return map[String(p || '').toUpperCase()] || (p || '—');
        },

        async verifyDocsWithPdfs() {
            if (this.verifyingDocs) return;
            this.verifyingDocs = true;
            this.verifyDocsError = '';
            try {
                const res = await fetch(`/api/tenders/${this.portalId}/documentation/verify-pdfs`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.success) {
                    this.verifyDocsError = data.detail || 'Impossible de vérifier les documents avec les PDF.';
                    return;
                }
                if (this.report && data.documentation) {
                    this.report = { ...this.report, documentation: data.documentation };
                }
            } catch (e) {
                this.verifyDocsError = 'Erreur réseau lors de la vérification PDF.';
            } finally {
                this.verifyingDocs = false;
            }
        },

        reqStatusLabel(s) {
            const map = {
                MANDATORY_AT_SUBMISSION: 'Obligatoire au dépôt',
                CONDITIONALLY_REQUIRED_AT_SUBMISSION: 'Conditionnelle au dépôt',
                REQUIRED_AFTER_AWARD: 'Après attribution',
                REQUIRED_FOR_DELIVERY: 'À la livraison',
                REQUIRED_FOR_ACCEPTANCE: 'À la réception',
                REQUIRED_FOR_PAYMENT: 'Pour le paiement',
                INTERNAL_ONLY: 'Interne uniquement',
                UNKNOWN: 'À confirmer',
            };
            return map[String(s || '').toUpperCase()] || (s || '—');
        },

        riskCategoryLabel(c) {
            const map = {
                SPEC_MISSING: 'Spécification manquante',
                REGULATORY: 'Réglementaire',
                DELAY: 'Délai',
                SAMPLE: 'Échantillon',
                CERTIFICATION: 'Certification',
                PROFILE: 'Adéquation profil',
                CAUTION: 'Cautionnement',
                OTHER: 'Autre point de vigilance',
            };
            return map[String(c || '').toUpperCase()] || (c || '—');
        },

        evidenceClass(st) {
            const s = String(st || '').toUpperCase();
            if (s === 'PROVIDED_AND_VALID' || s === 'VERIFIED' || s === 'READY' || s === 'AVAILABLE') return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35';
            if (s === 'PROVIDED_BUT_EXPIRED' || s === 'PROVIDED_BUT_INCOMPLETE' || s === 'PROVIDED_BUT_SCOPE_MISMATCH' || s === 'MISSING' || s === 'EXPIRED' || s === 'NOT_READY') return 'bg-rose-500/15 text-rose-300 border-rose-500/35';
            if (s === 'NOT_PROVIDED' || s === 'PENDING' || s === 'CONDITIONAL' || s === 'NOT_VERIFIED' || s === 'READY_WITH_CONDITIONS') return 'bg-amber-500/15 text-amber-300 border-amber-500/35';
            return 'bg-slate-800 text-slate-300 border-slate-700';
        },

        formatMad(val, decimals = 0) {
            const n = Number(val);
            if (!Number.isFinite(n)) return '—';
            return n.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: decimals,
            }) + ' DH';
        },

        formatPriceWithCurrency(val, currency = 'MAD', decimals = 0) {
            const n = Number(val);
            if (!Number.isFinite(n)) return '—';
            const cur = String(currency || 'MAD').toUpperCase();
            const sym = cur === 'MAD' ? 'DH' : (cur === 'EUR' ? '€' : (cur === 'GBP' ? '£' : (cur === 'USD' ? '$' : cur)));
            return n.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: decimals,
            }) + ' ' + sym;
        },

        isDirectProductUrl(url) {
            if (!url) return false;
            try {
                const u = new URL(String(url));
                if (u.hostname.includes('vertexaisearch.cloud.google.com')) return false;
                const p = (u.pathname || '').replace(/^\/+|\/+$/g, '');
                return Boolean(p.length > 0 || (u.search || '').length > 0);
            } catch (_) {
                return false;
            }
        },

        formatPct(val, decimals = 1) {
            const n = Number(val);
            if (!Number.isFinite(n)) return '—';
            return n.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: decimals,
            }) + '%';
        },

        formatDate(iso) {
            if (!iso) return '—';
            try {
                const d = new Date(iso);
                if (Number.isNaN(d.getTime())) return String(iso);
                return d.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit', year: 'numeric' });
            } catch {
                return String(iso);
            }
        },

        renderMd(text) {
            if (!text) return '';
            if (window.BergagMarkdown?.render) return window.BergagMarkdown.render(text);
            return String(text).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c])).replace(/\n/g, '<br>');
        },

        toggleQa(qid) {
            this.expandedQa[qid] = !this.expandedQa[qid];
        },

        async uploadDceAndRun(event) {
            const file = event?.target?.files?.[0];
            if (!file || this.dceUploading) return;
            this.dceUploading = true;
            this.dceGuideOpen = false;
            this.dceUploadError = '';
            this.dceUploadPct = 0;
            this.dceUploadPhase = `Envoi du DCE…`;
            this.dceUploadMeta = `${(file.size / 1048576).toFixed(1)} Mo`;
            // Screen Wake Lock during upload only (released immediately after)
            try {
                if (navigator.wakeLock && typeof navigator.wakeLock.request === 'function') {
                    this._wakeLock = await navigator.wakeLock.request('screen');
                }
            } catch (_) {}
            const startedMs = Date.now();
            try {
                const fd = new FormData();
                fd.append('file', file);
                const endpoint = this.dceModalUploadEndpoint || `/api/tenders/${this.portalId}/attachment/upload`;
                const token = window.BergagAPI?.getToken?.() || '';
                const data = await new Promise((resolve, reject) => {
                    const xhr = new XMLHttpRequest();
                    xhr.open('POST', endpoint, true);
                    xhr.withCredentials = true;
                    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
                    xhr.upload.onprogress = (ev) => {
                        if (!ev.lengthComputable || ev.total <= 0) return;
                        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
                        this.dceUploadPct = pct;
                        this.dceUploadPhase = 'Envoi du DCE. Gardez cette page ouverte.';
                        const loadedMb = (ev.loaded / 1048576).toFixed(1);
                        const totalMb = (ev.total / 1048576).toFixed(1);
                        this.dceUploadMeta = `${loadedMb} / ${totalMb} Mo`;
                    };
                    xhr.upload.onload = () => {
                        this.dceUploadPct = 100;
                        this.dceUploadPhase = 'Envoi terminé. Lancement de l’analyse…';
                        this.dceUploadMeta = '';
                    };
                    xhr.onerror = () => reject(new Error("Erreur réseau pendant l'envoi du fichier."));
                    xhr.onabort = () => reject(new Error("Envoi interrompu."));
                    xhr.onload = () => {
                        let parsed = {};
                        try { parsed = JSON.parse(xhr.responseText || '{}'); } catch {}
                        if (xhr.status >= 200 && xhr.status < 300) {
                            resolve(parsed);
                        } else {
                            reject(new Error(parsed.detail || `Erreur import (${xhr.status})`));
                        }
                    };
                    xhr.send(fd);
                });
                if (!data) throw new Error("Réponse vide du serveur.");
                void startedMs;
                this.dceModalOpen = false;
                this.dceUploading = false;
                // Phase 2+3: server owns extraction & analysis — start immediately (no 60s blocking OCR poll!)
                await this.runAnalysis(true, false);
            } catch (err) {
                this.dceUploadError = err?.message || "Impossible d'importer l'archive .ZIP.";
                this.dceUploadPhase = '';
                this.dceUploadMeta = '';
            } finally {
                if (this._wakeLock) {
                    try { await this._wakeLock.release(); } catch (_) {}
                    this._wakeLock = null;
                }
                this.dceUploading = false;
                this.dceUploadPct = 0;
                if (event?.target) event.target.value = '';
            }
        },

        async continueWithoutDce() {
            this.dceModalOpen = false;
            await this.runAnalysis(false, true);
        },

        async runAnalysis(force = false, allowWithoutDce = false) {
            if (this.running) return;
            this.runError = '';
            this.runErrorReason = '';
            const modeToRun = this.effectiveMode;
            const isPm = modeToRun === 'post_mortem';
            this.startRunProgressTimer(
                isPm
                    ? 'Forensique post-mortem en cours (audit coût → WBS/web → scénarios → synthèse)…'
                    : 'Analyse pré-offre en cours (pièces → éligibilité → Art. 44 / prix → synthèse)…'
            );
            // Optimistically display the sticky 3-segment progress bar immediately before 202 returns
            this.serverRun = {
                status: 'running',
                stages: [
                    { id: 'eligibilite', state: 'running', expected_s: 10, started_at: new Date().toISOString(), detail: 'Préparation et lecture du dossier DCE…' },
                    { id: 'prix', state: 'pending', expected_s: 45 },
                    { id: 'dossier', state: 'pending', expected_s: 15 },
                ],
                findings: [],
            };
            this._barMaxPct = 0;
            let attachedAsync = false;
            try {
                const activeProfile = Alpine.store('app')?.currentUser?.default_profile || null;
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/ai-auto/run`, {
                    profile_name: activeProfile,
                    target_margin_pct: Number(this.targetMarginPct || 25),
                    force: Boolean(force),
                    allow_without_dce: Boolean(allowWithoutDce),
                    engine_version: 'v3',
                    mode: modeToRun,
                    async_mode: true,
                });
                const data = await res.json().catch(() => ({}));
                if (data?.quota && this.aiAutoStatus) {
                    this.aiAutoStatus = { ...this.aiAutoStatus, ...data.quota };
                }
                // Phase 2/3: attach live server-owned 8px bar right on this page (no modal, no redirect!)
                if ((res.status === 202 || data.async) && data.run_id) {
                    attachedAsync = true;
                    if (data.snapshot) this._applyServerSnapshot(data.snapshot);
                    await this.attachServerRun(data.run_id);
                    return;
                }
                if (!res.ok || !data.success) {
                    if (data && data.reason === 'dce_missing') {
                        this.dceModalUrl = (data.dce_url && /^https?:\/\//i.test(String(data.dce_url)))
                            ? String(data.dce_url)
                            : (this.tender?.ao_detail?.dce_url || '');
                        this.dceModalUploadEndpoint = data.upload_endpoint || `/api/tenders/${this.portalId}/attachment/upload`;
                        this.dceModalDetail = data.detail || "Téléchargez le dossier DCE (.ZIP) depuis TGR/Atexo puis importez-le ici pour analyser les pièces réelles (CPS, RC, BPDE).";
                        this.dceUploadError = '';
                        this.dceModalOpen = true;
                        return;
                    }
                    const msg = data.detail || "Impossible de lancer l'analyse automatique.";
                    this.runError = msg;
                    this.runErrorReason = data.reason || 'error';
                    Alpine.store('app')?.showToast?.(msg, 'warning');
                    return;
                }
                if (data.post_mortem_economics) {
                    this.postMortemEconomics = data.post_mortem_economics;
                }
                if (data.prebid_corridor) {
                    this.prebidCorridor = data.prebid_corridor;
                }
                if (data.report_v3?.pricing_limits) {
                    this.pricingLimits = data.report_v3.pricing_limits;
                }
                if (data.report_v3) {
                    this.report = data.report_v3;
                    this.runMeta = {
                        model: data.model,
                        schema_version: data.report_v3?.meta?.schema_version || '3.0',
                        created_at: data.updated_at || new Date().toISOString(),
                    };
                    this.activeTab = 'synthesis';
                    this.initSimulatorFromReport();
                } else {
                    const rRes = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/report`);
                    if (rRes && rRes.ok) {
                        const rData = await rRes.json();
                        if (rData.available && rData.report) {
                            this.report = rData.report;
                            this.runMeta = {
                                run_id: rData.run_id,
                                model: rData.model,
                                schema_version: rData.schema_version,
                                created_at: rData.created_at,
                            };
                            this.activeTab = 'synthesis';
                            this.initSimulatorFromReport();
                        }
                    }
                }
                if (data.summary) {
                    this.aoBrief = { ...(this.aoBrief || {}), summary: data.summary, decision: data.decision };
                }
                Alpine.store('app')?.showToast?.(
                    data.cache_hit ? 'Rapport chargé depuis le cache.' : 'Analyse terminée !',
                    'success'
                );
            } catch (e) {
                this.runError = "Erreur réseau lors de l'analyse — quota non débité. Vous pouvez réessayer ou copier le prompt manuel.";
                this.runErrorReason = 'network';
                Alpine.store('app')?.showToast?.("Erreur réseau lors de l'analyse.", 'error');
            } finally {
                const stillRunningOnServer = Boolean(this.serverRun && ['queued', 'running'].includes(this.serverRun.status));
                if (!attachedAsync || !stillRunningOnServer) {
                    this.stopRunProgressTimer();
                    this.running = false;
                    this.runningMsg = '';
                }
            }
        },

        async copyManualPrompt() {
            if (this.manualPromptLoading) return;
            this.manualPromptLoading = true;
            try {
                const activeProfile = Alpine.store('app')?.currentUser?.default_profile || '';
                const qs = new URLSearchParams();
                if (activeProfile) qs.set('profile_name', activeProfile);
                qs.set('target_margin_pct', String(Number(this.targetMarginPct || 25)));
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/manual-prompt?${qs.toString()}`);
                const data = await res.json().catch(() => ({}));
                if (res.ok && data?.prompt) {
                    await navigator.clipboard.writeText(data.prompt);
                    Alpine.store('app')?.showToast?.('Prompt v3.0 copié — collez-le dans votre IA externe.', 'success');
                } else {
                    Alpine.store('app')?.showToast?.(data?.detail || 'Impossible de générer le prompt manuel.', 'warning');
                }
            } catch (e) {
                Alpine.store('app')?.showToast?.('Copie impossible — vérifiez les permissions presse-papiers.', 'error');
            } finally {
                this.manualPromptLoading = false;
            }
        },

        async updateDocumentStatus(doc, newStatus, category) {
            if (!doc || !newStatus || this.updatingDocId) return;
            const docId = doc.document_id || doc.document_name;
            if (!docId) return;
            this.updatingDocId = docId;
            try {
                const res = await window.BergagAPI.patch(
                    `/api/tenders/${this.portalId}/ai-v3/documents/${encodeURIComponent(docId)}`,
                    {
                        document_name: doc.document_name,
                        category: category || doc.document_category || 'submission',
                        requirement_status: doc.requirement_status || 'UNKNOWN',
                        evidence_status: newStatus,
                    }
                );
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.success) {
                    doc.evidence_status = newStatus;
                    if (data.report) {
                        this.report = data.report;
                    }
                    Alpine.store('app')?.showToast?.(
                        data.reassessed
                            ? 'Statut mis à jour — verdict & préparation recalculés (0 coût IA).'
                            : 'Statut documentaire enregistré.',
                        'success'
                    );
                } else {
                    Alpine.store('app')?.showToast?.(data.detail || 'Échec de mise à jour.', 'error');
                }
            } catch (e) {
                Alpine.store('app')?.showToast?.('Erreur réseau.', 'error');
            } finally {
                this.updatingDocId = null;
            }
        },

        downloadJson() {
            const payload = this.report || this.aoBrief;
            if (!payload) return;
            const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json;charset=utf-8' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `mostachar_analyse_v3_${this.portalId}.json`;
            a.click();
            URL.revokeObjectURL(a.href);
        },

        downloadMarkdown() {
            const md = this.aoBrief?.summary || '';
            if (!md) return;
            const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `mostachar_analyse_${this.portalId}.md`;
            a.click();
            URL.revokeObjectURL(a.href);
        },

        exportPdf(mode = 'full') {
            const profile = encodeURIComponent(Alpine.store('app')?.currentUser?.default_profile || '');
            const url = `/api/tenders/${this.portalId}/export-pdf?mode=${encodeURIComponent(mode)}&profile_name=${profile}&margin_pct=${encodeURIComponent(this.targetMarginPct || 25)}`;
            window.open(url, '_blank', 'noopener');
        },

        async loadPriceEvidence() {
            this.priceEvidenceLoading = true;
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}/price-evidence`).catch(() => null);
                if (res && res.ok) {
                    const data = await res.json();
                    this.priceEvidence = Array.isArray(data.items) ? data.items : [];
                    this.priceEvidenceSummary = data.summary || null;
                }
            } finally {
                this.priceEvidenceLoading = false;
            }
        },

        async researchPrices() {
            if (this.researchingPrices) return;
            const lines = Array.isArray(this.simGroundedCost?.lines) ? this.simGroundedCost.lines : [];
            const preferred = lines.find((l) => l && l.archetype !== 'EFFORT_WBS' && (l.web_query_used || l.designation))
                || lines.find((l) => l && (l.web_query_used || l.designation))
                || null;
            const fallbackQ = (preferred?.web_query_used || preferred?.designation || this.tender?.title || '').trim().slice(0, 120);
            if (!(this.researchQuery || '').trim() && fallbackQ.length >= 2) {
                this.researchQuery = fallbackQ;
            }
            return this.runWebPriceResearch();
        },

        async runWebPriceResearch() {
            if (this.researchingPrices) return;
            const q = (this.researchQuery || '').trim();
            if (q.length < 2) {
                Alpine.store('app')?.showToast?.('Saisissez une référence produit (min. 2 caractères).', 'error');
                return;
            }
            this.researchingPrices = true;
            this.researchError = '';
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/price-evidence/research`, {
                    query_ref: q,
                });
                const data = await res.json().catch(() => ({}));
                if (res && res.ok) {
                    await this.loadPriceEvidence();
                    Alpine.store('app')?.showToast?.(
                        `${data.saved_count || 0} référence(s) ajoutée(s) avec sources vérifiées.`,
                        'success'
                    );
                } else {
                    const msg = data?.detail || `Recherche prix indisponible (HTTP ${res?.status || '—'}).`;
                    this.researchError = msg;
                    Alpine.store('app')?.showToast?.(msg, 'error');
                }
            } catch (e) {
                const msg = 'Erreur réseau pendant la recherche prix. Réessayez ou ajoutez un devis manuel.';
                this.researchError = msg;
                Alpine.store('app')?.showToast?.(msg, 'error');
            } finally {
                this.researchingPrices = false;
            }
        },

        async addManualPriceQuote() {
            const q = this.newQuote || {};
            const price = Number(q.price_raw);
            if (!q.query_ref || !q.supplier_name || !Number.isFinite(price) || price <= 0) {
                Alpine.store('app')?.showToast?.('Référence, fournisseur et prix positif requis.', 'error');
                return;
            }
            this.savingQuote = true;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/price-evidence`, {
                    query_ref: q.query_ref.trim(),
                    supplier_name: q.supplier_name.trim(),
                    price_raw: price,
                    currency: 'MAD',
                    tax_basis: q.tax_basis || 'HT',
                    match_type: q.match_type || 'exact',
                    availability: q.availability || 'in_stock',
                    source_url: (q.source_url || '').trim() || null,
                    is_written_quote: !!q.is_written_quote,
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.showAddQuote = false;
                    this.newQuote = {
                        query_ref: '',
                        supplier_name: '',
                        price_raw: '',
                        tax_basis: 'HT',
                        match_type: 'exact',
                        availability: 'in_stock',
                        source_url: '',
                        is_written_quote: true,
                    };
                    await this.loadPriceEvidence();
                    Alpine.store('app')?.showToast?.('Devis / référence prix enregistrée.', 'success');
                } else {
                    Alpine.store('app')?.showToast?.(data.detail || 'Échec de l’enregistrement.', 'error');
                }
            } finally {
                this.savingQuote = false;
            }
        },

        async selectPriceEvidence(id) {
            if (!id) return;
            try {
                const res = await window.BergagAPI.patch(`/api/tenders/${this.portalId}/price-evidence/${id}/select`, {});
                if (!res.ok) return;
                const data = await res.json().catch(() => ({}));
                await this.loadPriceEvidence();

                // Harmonize: immediately propagate the retained supplier quote's HT price into the matching BPDE line,
                // Cost Waterfall, Selling Price Scenarios, Line Grounder, and Top KPIs!
                const item = data?.item || (this.priceEvidence || []).find((e) => e.id === id);
                const unitHt = Number(item?.price_ht_normalized ?? item?.unit_ht_mad ?? item?.price_raw);
                const bpdeLines = Array.isArray(this.pricingLimits?.bpde_lines) ? this.pricingLimits.bpde_lines : [];
                if (Number.isFinite(unitHt) && unitHt > 0 && bpdeLines.length > 0) {
                    let targetIdx = 0;
                    if (bpdeLines.length > 1) {
                        const lo = Number(item?.line_order || 0);
                        if (lo >= 1 && lo <= bpdeLines.length) {
                            targetIdx = lo - 1;
                        } else if (this.bpdeSimIdx >= 0 && this.bpdeSimIdx < bpdeLines.length) {
                            targetIdx = this.bpdeSimIdx;
                        }
                    }
                    const ln = bpdeLines[targetIdx];
                    if (ln && ln.ref) {
                        const supplierLabel = [item.supplier_name, item.query_ref].filter(Boolean).join(' · ');
                        const note = (`Retenu : ${supplierLabel}`).slice(0, 160);
                        await this._persistBpdeOverrides([{
                            ref: String(ln.ref).trim(),
                            designation: ln.designation || '',
                            unit: ln.unit || null,
                            qty: ln.qty != null ? Number(ln.qty) : null,
                            pu_ht: Math.round(unitHt),
                            pu_source: 'manual_quote',
                            page: ln.page != null ? Number(ln.page) : null,
                            source: 'supplier_evidence',
                            note,
                        }], 'manual');
                        if (this.bpdeSimIdx === targetIdx) {
                            this.bpdeSimDraftPuHt = Math.round(unitHt);
                            this.bpdeSimDraftNote = note;
                        }
                        Alpine.store('app')?.showToast?.(
                            `Prix retenu (${this.formatMad(Math.round(unitHt))} HT · ${item.supplier_name || 'Fournisseur'}) appliqué au BPDE, scénarios et devis.`,
                            'success'
                        );
                        return;
                    }
                }
                Alpine.store('app')?.showToast?.('Référence prix retenue (reprise dans Calcul_Interne.xlsx).', 'success');
            } catch {}
        },

        async deletePriceEvidence(id) {
            if (!id) return;
            try {
                const res = await window.BergagAPI.delete(`/api/tenders/${this.portalId}/price-evidence/${id}`);
                if (res.ok) {
                    await this.loadPriceEvidence();
                    Alpine.store('app')?.showToast?.('Référence prix supprimée.', 'success');
                }
            } catch {}
        },

        startBpdeEdit() {
            this.bpdeEditMode = !this.bpdeEditMode;
            this.bpdeFeedback = '';
            if (this.bpdeEditMode) {
                const rows = Array.isArray(this.pricingLimits?.bpde_lines) ? this.pricingLimits.bpde_lines : [];
                this.bpdeDraftRows = rows.map(r => ({
                    ref: r.ref || '',
                    designation: r.designation || '',
                    unit: r.unit || '',
                    qty: r.qty != null ? r.qty : '',
                    pu_ht: r.pu_ht != null ? r.pu_ht : '',
                    pu_source: r.pu_source || '',
                    page: r.page != null ? r.page : '',
                    qty_ocr_status: r.qty_ocr_status || '',
                    verified_source: r.verified_source || '',
                }));
            }
        },

        async runAutoBpdeVerifyAndReprice() {
            if (this.bpdeVisionLoading || this.bpdeRepricing) return;
            this.bpdeVisionLoading = true;
            this.bpdeRepricing = true;
            this.bpdeFeedback = 'Vérification BPDE Vision IA + re-chiffrage automatique en cours…';
            this.bpdeFeedbackIsError = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/auto-verify-reprice`, {});
                const data = await res.json();
                if (res.ok && data.success && !data.skipped) {
                    if (data.pricing_limits) this.pricingLimits = data.pricing_limits;
                    if (data.report) this.report = data.report;
                    const rows = data.meta?.rows_extracted || 0;
                    const priced = data.meta?.lines_priced || 0;
                    const costStr = data.meta?.cost_usd ? ` ($${Number(data.meta.cost_usd).toFixed(4)})` : '';
                    if (rows > 0 || priced > 0) {
                        this.bpdeFeedback = `BPDE auto-vérifié (${rows} ligne(s)) & chiffré (${priced} poste(s))${costStr}${data.rag_synced ? ' + synchronisé Chat Agent' : ''}.`;
                        Alpine.store('app')?.showToast?.(this.bpdeFeedback, 'success');
                    } else {
                        this.bpdeFeedback = '';
                    }
                } else {
                    this.bpdeFeedback = '';
                }
            } catch (err) {
                this.bpdeFeedback = '';
            } finally {
                this.bpdeVisionLoading = false;
                this.bpdeRepricing = false;
            }
        },

        async runBpdeVisionVerify() {
            if (this.bpdeVisionLoading) return;
            this.bpdeVisionLoading = true;
            this.bpdeFeedback = '';
            this.bpdeFeedbackIsError = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/vision-verify`, {
                    pages: (this.bpdePagesSpec || '').trim() || null,
                });
                const data = await res.json();
                if (!res.ok || !data.success) {
                    this.bpdeFeedback = data?.detail || 'Vérification Vision IA impossible.';
                    this.bpdeFeedbackIsError = true;
                    return;
                }
                data.diff = (data.diff || []).map(d => ({
                    ...d,
                    edit_qty: d.vision_qty != null ? d.vision_qty : (d.old_qty != null ? d.old_qty : ''),
                    edit_unit: d.vision_unit || '',
                    apply: d.vision_qty != null && d.change_type !== 'match',
                }));
                this.bpdeVisionResult = data;
                this.bpdeFeedback = `${data.pdf_file} — page(s) ${(data.pages_scanned || []).join(', ')} analysée(s) (${data.cost_usd != null ? '$' + Number(data.cost_usd).toFixed(4) : 'ok'}). Vérifiez puis confirmez.`;
            } catch (err) {
                this.bpdeFeedback = 'Erreur réseau pendant la vérification Vision IA.';
                this.bpdeFeedbackIsError = true;
            } finally {
                this.bpdeVisionLoading = false;
            }
        },

        async saveBpdeVisionDiff() {
            if (!this.bpdeVisionResult || this.bpdeSaving) return;
            const selected = (this.bpdeVisionResult.diff || []).filter(d => d.apply);
            if (!selected.length) {
                this.bpdeFeedback = 'Sélectionnez au moins une ligne à appliquer.';
                this.bpdeFeedbackIsError = true;
                return;
            }
            const items = selected.map(d => ({
                ref: d.ref,
                designation: d.designation,
                unit: (d.edit_unit || '').trim() || null,
                qty: d.edit_qty !== '' && d.edit_qty != null ? Number(d.edit_qty) : null,
                page: d.page != null ? Number(d.page) : null,
                source: 'vision_ai',
                note: d.note || null,
            }));
            await this._persistBpdeOverrides(items, 'vision');
        },

        async saveBpdeManualEdits() {
            if (this.bpdeSaving) return;
            const items = (this.bpdeDraftRows || [])
                .filter(r => (r.ref || '').trim())
                .map(r => ({
                    ref: r.ref,
                    designation: r.designation,
                    unit: (r.unit || '').trim() || null,
                    qty: r.qty !== '' && r.qty != null ? Number(r.qty) : null,
                    pu_ht: r.pu_ht !== '' && r.pu_ht != null ? Number(r.pu_ht) : null,
                    pu_source: r.pu_ht !== '' && r.pu_ht != null ? (r.pu_source === 'ai_estimate' ? 'ai_estimate' : 'manual_quote') : null,
                    page: r.page !== '' && r.page != null ? Number(r.page) : null,
                    source: 'manual_user',
                }));
            if (!items.length) return;
            await this._persistBpdeOverrides(items, 'manual');
        },

        async repriceBpdeLines() {
            if (this.bpdeRepricing) return;
            this.bpdeRepricing = true;
            this.bpdeFeedback = '';
            this.bpdeFeedbackIsError = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/reprice`, {});
                const data = await res.json();
                if (!res.ok || !data.success) {
                    this.bpdeFeedback = data?.detail || 'Re-chiffrage BPDE indisponible.';
                    this.bpdeFeedbackIsError = true;
                    return;
                }
                if (data.pricing_limits) {
                    this.pricingLimits = data.pricing_limits;
                }
                if (data.report) {
                    this.report = data.report;
                } else if (data.commercial_analysis && this.report) {
                    this.report = { ...this.report, commercial_analysis: data.commercial_analysis };
                }
                const costStr = data.cost_usd != null ? ` ($${Number(data.cost_usd).toFixed(4)})` : '';
                this.bpdeFeedback = `${data.lines_priced} ligne(s) BPDE chiffrée(s) via Stage 2${costStr}. Saisissez vos devis réels pour fiabiliser le point mort.`;
                Alpine.store('app')?.showToast?.(this.bpdeFeedback, 'success');
            } catch (err) {
                this.bpdeFeedback = 'Erreur réseau pendant le re-chiffrage BPDE.';
                this.bpdeFeedbackIsError = true;
            } finally {
                this.bpdeRepricing = false;
            }
        },

        selectPricingScenario(idx) {
            const list = Array.isArray(this.commercial?.pricing_scenarios) ? this.commercial.pricing_scenarios : [];
            if (!list.length) return;
            this.selectedScenarioIdx = Math.max(0, Math.min(Number(idx) || 0, list.length - 1));
        },

        get selectedCommercialScenario() {
            const list = Array.isArray(this.commercial?.pricing_scenarios) ? this.commercial.pricing_scenarios : [];
            if (!list.length) return null;
            return list[this.selectedScenarioIdx] || list[1] || list[0];
        },

        async downloadScenarioDevis(docType = 'devis_pdf') {
            this.devisMenuOpen = false;
            if (!this.portalId || this.devisDownloading) return;
            const sc = this.selectedCommercialScenario;
            const meta = {
                devis_pdf: { file: `Devis_Officiel_${this.portalId}.pdf`, label: 'Devis PDF' },
                devis_docx: { file: `Devis_Officiel_${this.portalId}.docx`, label: 'Devis Word (.DOCX)' },
                devis_xlsx: { file: `Devis_Bordereau_${this.portalId}.xlsx`, label: 'Bordereau Excel (.XLSX)' },
            }[docType] || { file: `Devis_Officiel_${this.portalId}.pdf`, label: 'Devis' };
            this.devisDownloading = docType;
            try {
                const qs = new URLSearchParams({ final: 'false', sync_v3: 'true' });
                if (sc && sc.margin_pct !== undefined && sc.margin_pct !== null) {
                    qs.set('margin_pct', String(sc.margin_pct));
                    const rawBasis = String(this.commercial?.margin_basis || 'SELLING_PRICE').toUpperCase();
                    qs.set('margin_basis', rawBasis.includes('SELLING') || rawBasis.includes('PRICE') ? 'selling_price' : 'markup');
                }
                const url = `/api/dossier/${this.portalId}/preparer/download/${docType}?${qs.toString()}`;
                const res = await fetch(url, {
                    method: 'GET',
                    credentials: 'same-origin',
                    headers: window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {},
                });
                if (res.status === 401) {
                    window.location.href = `/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}`;
                    return;
                }
                if (!res.ok) {
                    let msg = `Erreur génération ${meta.label} (${res.status})`;
                    try {
                        const err = await res.json();
                        if (err && err.detail) msg = err.detail;
                    } catch (_) {}
                    Alpine.store('app')?.showToast?.(msg, 'error');
                    return;
                }
                const blob = await res.blob();
                const blobUrl = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = blobUrl;
                a.download = meta.file;
                a.style.display = 'none';
                document.body.appendChild(a);
                a.click();
                a.remove();
                setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
                const scLabel = sc?.name ? ` (${sc.name})` : '';
                Alpine.store('app')?.showToast?.(`${meta.label}${scLabel} téléchargé.`, 'success');
            } catch (_) {
                Alpine.store('app')?.showToast?.(`Impossible de générer le ${meta.label}.`, 'error');
            } finally {
                this.devisDownloading = '';
            }
        },

        async restoreInitialBpde() {
            if (this.bpdeRestoring) return;
            this.bpdeRestoring = true;
            this.bpdeFeedback = '';
            this.bpdeFeedbackIsError = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/restore`, {});
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.success) {
                    this.bpdeFeedback = data?.detail || 'Impossible de restaurer le BPDE initial.';
                    this.bpdeFeedbackIsError = true;
                    return;
                }
                if (data.pricing_limits) {
                    this.pricingLimits = data.pricing_limits;
                }
                if (data.report) {
                    this.report = data.report;
                } else if (data.commercial_analysis && this.report) {
                    this.report = { ...this.report, commercial_analysis: data.commercial_analysis };
                }
                this.bpdeOpen = true;
                this.bpdeEditMode = false;
                this.bpdeSimIdx = 0;
                this.bpdeFeedback = `${data.restored_count} ligne(s) BPDE initiale(s) restaurée(s) (source : ${data.restore_source}).`;
                Alpine.store('app')?.showToast?.(this.bpdeFeedback, 'success');
            } catch (_) {
                this.bpdeFeedback = 'Erreur réseau lors de la restauration du BPDE initial.';
                this.bpdeFeedbackIsError = true;
            } finally {
                this.bpdeRestoring = false;
            }
        },

        async _persistBpdeOverrides(items, origin) {
            this.bpdeSaving = true;
            this.bpdeFeedback = '';
            this.bpdeFeedbackIsError = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/bpde/overrides`, { items });
                const data = await res.json();
                if (!res.ok || !data.success) {
                    this.bpdeFeedback = data?.detail || 'Erreur lors de la sauvegarde BPDE.';
                    this.bpdeFeedbackIsError = true;
                    return;
                }
                if (data.pricing_limits) {
                    this.pricingLimits = data.pricing_limits;
                }
                if (data.report) {
                    this.report = data.report;
                } else if (data.commercial_analysis && this.report) {
                    this.report = { ...this.report, commercial_analysis: data.commercial_analysis };
                }
                if (origin === 'vision') {
                    this.bpdeVisionResult = null;
                } else {
                    this.bpdeEditMode = false;
                }
                const ragTxt = data.rag_synced ? ' + synchronisé Chat Agent (RAG)' : '';
                this.bpdeFeedback = `${data.overrides_count} correction(s) BPDE enregistrée(s)${ragTxt}.`;
                Alpine.store('app')?.showToast?.(this.bpdeFeedback, 'success');
            } catch (err) {
                this.bpdeFeedback = 'Erreur réseau lors de la sauvegarde BPDE.';
                this.bpdeFeedbackIsError = true;
            } finally {
                this.bpdeSaving = false;
            }
        },

        async runAvisVisionVerify() {
            if (this.avisVisionLoading) return;
            this.avisVisionLoading = true;
            this.bpdeFeedback = '';
            this.bpdeFeedbackIsError = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/avis/vision-verify`, {});
                const data = await res.json();
                if (!res.ok || !data.success) {
                    this.bpdeFeedback = data?.detail || 'Vérification Avis Vision IA impossible.';
                    this.bpdeFeedbackIsError = true;
                    return;
                }
                this.avisVisionResult = data;
            } catch (err) {
                this.bpdeFeedback = 'Erreur réseau pendant la vérification Avis Vision IA.';
                this.bpdeFeedbackIsError = true;
            } finally {
                this.avisVisionLoading = false;
            }
        },

        get computedTimeline() {
            const base = this.pricingLimits?.payment_calendar?.project_timeline;
            if (!base) return null;
            const origT0 = base.start_date_iso;
            const ovT0 = (this.timelineT0Override || '').trim();
            const fmtFr = (iso) => {
                if (!iso) return '—';
                const parts = iso.split('-');
                if (parts.length !== 3) return iso;
                const months = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.'];
                const m = Math.max(0, Math.min(11, Number(parts[1]) - 1));
                return `${parts[2]} ${months[m]} ${parts[0]}`;
            };
            const addDays = (iso, delta) => {
                if (!iso) return iso;
                const d = new Date(iso + 'T00:00:00Z');
                d.setUTCDate(d.getUTCDate() + Number(delta || 0));
                return d.toISOString().slice(0, 10);
            };
            const diffDays = (a, b) => Math.round((new Date(a + 'T00:00:00Z') - new Date(b + 'T00:00:00Z')) / 86400000);
            const delta = (ovT0 && /^\d{4}-\d{2}-\d{2}$/.test(ovT0) && origT0) ? diffDays(ovT0, origT0) : 0;

            const shiftMs = (base.milestones || []).map(m => {
                const shift = (!m.frozen_on_t0_shift && delta !== 0);
                const dIso = shift ? addDays(m.date_iso, delta) : m.date_iso;
                const sIso = m.stress_date_iso ? (shift ? addDays(m.stress_date_iso, delta) : m.stress_date_iso) : null;
                const iIso = m.invoice_date_iso ? (shift ? addDays(m.invoice_date_iso, delta) : m.invoice_date_iso) : null;
                return {
                    ...m,
                    date_iso: dIso,
                    date_fr: fmtFr(dIso),
                    stress_date_iso: sIso,
                    stress_date_fr: sIso ? fmtFr(sIso) : null,
                    invoice_date_iso: iIso,
                    invoice_date_fr: iIso ? fmtFr(iIso) : null,
                    certainty: (m.id === 'START_T0' && delta !== 0) ? 'EXACT' : m.certainty,
                };
            }).sort((a, b) => a.date_iso.localeCompare(b.date_iso));

            const startIso = delta !== 0 ? addDays(base.start_date_iso, delta) : base.start_date_iso;
            const endIso = delta !== 0 ? addDays(base.execution_end_iso, delta) : base.execution_end_iso;
            const recIso = delta !== 0 ? addDays(base.reception_definitive_iso, delta) : base.reception_definitive_iso;
            const allDates = shiftMs.map(m => m.date_iso);
            shiftMs.forEach(m => { if (m.stress_date_iso) allDates.push(m.stress_date_iso); });
            allDates.sort();
            const spanStart = addDays(allDates[0], -10);
            const spanEnd = addDays(allDates[allDates.length - 1], 15);
            const totalDays = Math.max(1, diffDays(spanEnd, spanStart));
            const pct = (iso) => Math.round(Math.max(0, Math.min(100, (diffDays(iso, spanStart) / totalDays) * 100)) * 10) / 10;

            const shortById = {
                PUB: 'Avis',
                VISITE: 'Visite',
                DEADLINE: 'Dépôt',
                AWARD: 'Attrib.',
                CAUTION_DEF: 'Caution',
                START_T0: 'T0 (OS)',
                RENEWAL_NOTICE: 'Préavis',
                EXEC_END: 'Fin exéc.',
                REC_DEF: 'Réc. déf.',
            };
            const fmtShortFr = (iso) => {
                if (!iso) return '';
                const p = iso.split('-');
                if (p.length !== 3) return iso;
                const ms = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.'];
                return `${Number(p[2])} ${ms[Math.max(0, Math.min(11, Number(p[1]) - 1))]}`;
            };
            const milestones = shiftMs.map(m => ({
                ...m,
                short_label: m.short_label || shortById[m.id] || String(m.label || '').slice(0, 12),
                short_date_fr: fmtShortFr(m.date_iso),
                pos_pct: pct(m.date_iso),
                stress_pos_pct: m.stress_date_iso ? pct(m.stress_date_iso) : null,
            }));
            const paymentNodes = milestones.filter(m => m.category === 'PAYMENT');
            const otherNodes = milestones.filter(m => m.category !== 'PAYMENT');
            // Recompute 2 non-overlapping lanes for payment pills (in case dense monthly/quarterly) & non-payment milestones
            const assignLanes = (arr, gap) => {
                const last = [-999, -999];
                return arr.map(item => {
                    const px = Number(item.pos_pct || 0);
                    let lane = 0;
                    if (px - last[0] >= gap) { lane = 0; }
                    else if (px - last[1] >= gap) { lane = 1; }
                    else { lane = last[0] <= last[1] ? 0 : 1; }
                    last[lane] = px;
                    return { ...item, lane };
                });
            };
            const paymentNodesLaned = assignLanes(paymentNodes, 13);
            const otherNodesLaned = assignLanes(otherNodes, 12);

            const firstPay = paymentNodesLaned.find(p => p.type === 'invoice') || paymentNodesLaned[0] || null;
            const lastPay = paymentNodesLaned.length ? paymentNodesLaned[paymentNodesLaned.length - 1] : null;
            const dlIso = base.anchor_deadline_iso;
            const dzDays = Math.max(0, diffDays(startIso, dlIso));
            const exDays = Math.max(1, diffDays(endIso, startIso));
            const phases = [
                { id: 'dead_zone', label: `Attente (${dzDays} j)`, color: 'amber', start_pct: pct(dlIso), width_pct: Math.max(2.0, pct(startIso) - pct(dlIso)), days: dzDays },
                { id: 'execution', label: `Exécution (${exDays} j)`, color: 'blue', start_pct: pct(startIso), width_pct: Math.max(2.5, pct(endIso) - pct(startIso)), days: exDays },
            ];
            if (recIso && recIso > endIso) {
                const wDays = Math.max(1, diffDays(recIso, endIso));
                phases.push({ id: 'warranty', label: `Garantie & Retenue (${Math.round(wDays / 30)} m)`, color: 'violet', start_pct: pct(endIso), width_pct: Math.max(2.5, pct(recIso) - pct(endIso)), days: wDays });
            }

            // Build aligned BFR cashflow SVG (viewBox 1000 x 60) on the exact same timeline X-axis
            const curveRaw = Array.isArray(this.pricingLimits?.payment_calendar?.base?.monthly_curve)
                ? this.pricingLimits.payment_calendar.base.monthly_curve
                : [];
            let bfrSvg = null;
            if (curveRaw.length > 0 && startIso) {
                const pts = [{ x: pct(startIso) * 10, val: 0, date_fr: fmtShortFr(startIso) }];
                curveRaw.forEach(mc => {
                    const iso = addDays(startIso, Number(mc.month || 0) * 30);
                    pts.push({ x: pct(iso) * 10, val: Number(mc.cumulative_mad || 0), date_fr: fmtShortFr(iso) });
                });
                const vals = pts.map(p => p.val);
                const minV = Math.min(0, ...vals);
                const maxV = Math.max(1, ...vals);
                const spanV = Math.max(1, maxV - minV);
                const mapY = (v) => Math.round((54 - ((v - minV) / spanV) * 46) * 10) / 10;
                const lineD = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x.toFixed(1)},${mapY(p.val)}`).join(' ');
                const zeroY = mapY(0);
                const areaD = `${lineD} L${pts[pts.length - 1].x.toFixed(1)},${zeroY} L${pts[0].x.toFixed(1)},${zeroY} Z`;
                let peakPt = pts[0];
                pts.forEach(p => { if (p.val < peakPt.val) peakPt = p; });
                bfrSvg = {
                    line_d: lineD,
                    area_d: areaD,
                    zero_y: zeroY,
                    min_mad: minV,
                    max_mad: maxV,
                    peak_x_pct: Math.round((peakPt.x / 10) * 10) / 10,
                    peak_mad: peakPt.val,
                    peak_date_fr: peakPt.date_fr,
                };
            }

            const todayIso = base.today_iso;
            const todayPct = (todayIso >= spanStart && todayIso <= spanEnd) ? pct(todayIso) : null;
            const axisTicks = [0, 0.25, 0.5, 0.75, 1].map(f => {
                const td = addDays(spanStart, Math.round(totalDays * f));
                const ps = td.split('-');
                const months = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.'];
                return { pct: Math.round(f * 100), label: `${months[Math.max(0, Math.min(11, Number(ps[1]) - 1))]} ${ps[0]}` };
            });

            return {
                ...base,
                start_date_iso: startIso,
                start_date_fr: fmtFr(startIso),
                start_date_certainty: delta !== 0 ? 'EXACT' : base.start_date_certainty,
                execution_end_iso: endIso,
                execution_end_fr: fmtFr(endIso),
                reception_definitive_iso: recIso,
                reception_definitive_fr: fmtFr(recIso),
                first_invoice_iso: firstPay ? firstPay.invoice_date_iso : null,
                first_invoice_fr: firstPay ? (firstPay.invoice_date_fr || '—') : '—',
                first_invoice_day_from_t0: (firstPay && firstPay.invoice_date_iso && startIso) ? diffDays(firstPay.invoice_date_iso, startIso) : base.first_invoice_day_from_t0,
                billing_lag_note: base.billing_lag_note || '',
                first_payment_fr: firstPay ? firstPay.date_fr : '—',
                first_payment_stress_fr: firstPay ? firstPay.stress_date_fr : '—',
                first_payment_amount_mad: firstPay ? firstPay.amount_mad : null,
                last_payment_fr: lastPay ? lastPay.date_fr : '—',
                last_payment_amount_mad: lastPay ? lastPay.amount_mad : null,
                milestones,
                payment_milestones: paymentNodesLaned,
                other_milestones: otherNodesLaned,
                phases,
                bfr_svg: bfrSvg,
                axis_ticks: axisTicks,
                today_pct: todayPct,
                dead_zone_days: dzDays,
            };
        },

        focusTimelineMilestone(id) {
            this.selectedTimelineId = id;
            this.timelineLedgerTab = 'calendar';
            this.timelineFilter = 'all';
            this.$nextTick(() => {
                const el = document.getElementById('tl-row-' + id);
                if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
            });
        },

        setLens(lens) {
            this.activeLens = lens || 'all';
            try { localStorage.setItem('ms_analysis_lens', this.activeLens); } catch {}
            if (this.activeLens === 'gm') {
                this.activeTab = 'synthesis';
            } else if (this.activeLens === 'cfo') {
                this.activeTab = 'timeline';
                this.timelineOpen = true;
            } else if (this.activeLens === 'presales') {
                this.activeTab = 'pricing';
            } else if (this.activeLens === 'compliance') {
                this.activeTab = 'eligibility';
                this.docPriorityOnly = true;
            }
        },

        get filteredTimelineMilestones() {
            const tl = this.computedTimeline;
            if (!tl) return [];
            const f = this.timelineFilter || 'all';
            if (f === 'all') return tl.milestones || [];
            if (f === 'guarantee_renewal') return (tl.milestones || []).filter(m => m.category === 'GUARANTEE' || m.category === 'CONTRACT_RENEWAL');
            return (tl.milestones || []).filter(m => m.category === f);
        },

        async applyDbSyncSuggestions(fields = null) {
            if (this.syncingAoDetails) return;
            this.syncingAoDetails = true;
            try {
                const payload = fields ? { fields } : { fields: (this.dbSyncSuggestions || []).map(s => s.field) };
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/ao-details/sync-from-dce`, payload);
                const data = await res.json();
                if (!res.ok || !data.success) {
                    Alpine.store('app')?.showToast?.(data?.detail || 'Erreur lors de la correction fiche AO.', 'error');
                    return;
                }
                this.dbSyncSuggestions = Array.isArray(data.db_sync_suggestions) ? data.db_sync_suggestions : [];
                if (data.report) {
                    this.report = data.report;
                }
                const n = (data.applied || []).length;
                Alpine.store('app')?.showToast?.(`${n} champ(s) de la fiche AO mis à jour depuis le DCE.`, 'success');
            } catch (err) {
                Alpine.store('app')?.showToast?.('Erreur réseau pendant la mise à jour fiche AO.', 'error');
            } finally {
                this.syncingAoDetails = false;
            }
        },
    };
}
