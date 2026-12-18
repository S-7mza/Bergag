/**
 * Page controller for /admin/ingestion:
 * Operational tabs: Dashboard | BDC | AO | Attributions | Plan & Calendrier
 * Connected to ARQ worker-crawl queues, Redis distributed live state, and PostgreSQL Zero-Loss retry queue.
 */
function adminIngestionPage() {
    return {
        ingestionDomain: 'dashboard',
        ingestionData: {
            active_batch: null,
            batches: [],
            resumable_batches: [],
            queued_jobs: [],
            live_pipelines: {},
            freshness: { last_sync_formatted: '—' },
            gap_analysis: { missing_rows: 0 },
            retry_queue: { pending_count: 0, dead_letter_count: 0, resolved_count: 0, due_now_count: 0, items: [] },
        },
        showLiveEvents: false,
        showDailyTable: false,
        showBdcManualTools: false,
        showRetryQueue: false,
        showAoAdvancedTools: false,
        showPlanTimeline: false,
        expandedBatchKey: null,
        batchConflictModal: null,
        conflictActionBusy: false,
        showRestartModal: false,
        restartingService: false,
        restartRequeueBdc: true,
        restartRequeueAo: false,
        resumingBatchId: null,
        pausingBatchId: null,
        activeAudit: null,
        awardsStats: null,
        awardsSyncState: null,
        awardsAudit: null,
        auditingAwards: false,
        aoStatus: null,
        aoAudit: null,
        auditingActive: false,
        auditingAo: false,
        healingAo: false,
        wasAoRunning: false,
        locatingBdc: false,
        bdcLocateResult: null,
        locatingAo: false,
        aoLocateResult: null,
        syncingAllActive: false,
        aoSyncing: false,
        aoBackfilling: false,
        aoBackfillLimit: 150,
        aoBackfillKeyword: '',
        scanningDceInbox: false,
        drainingRetry: false,
        runningWatchdog: false,
        aoPages: 5,
        aoIncludeAwards: true,
        batchPages: 5,
        histStartDate: '',
        histEndDate: '',
        histPages: 20,
        histStartPage: '',
        seekerOverview: { bdc: [], awards: [] },
        seekerBusyKey: null,
        awardsLocateResult: null,
        awardsYearFilter: '',
        batchFilter: 'all',
        batchSourceFilter: 'all',
        forcePollUntil: 0,
        queuedNotice: null,
        liveEventFilter: 'all',

        // Daily BDC & AO ingestion volume (Dashboard)
        dailyVolume: null,
        dailyDays: 14,
        loadingDaily: false,
        selectedDay: null,
        dailyPlan: null,
        planDate: '',
        loadingDailyPlan: false,
        planFilter: 'all',
        pollTimer: null,
        refreshingLive: false,
        liveProgressData: null,
        lastLiveSyncAt: null,
        _pollInFlight: false,

        async init() {
            window.__bergagPullRefreshHandler = async () => {
                const tasks = [
                    this.fetchLiveProgress(),
                    this.fetchIngestionDashboard(),
                    this.fetchAoStatus(),
                    this.fetchAwardsData(),
                    this.fetchDailyVolume(this.dailyDays),
                    this.fetchDailyPlan(this.planDate),
                    this.auditAoCoverage(true),
                ];
                if (this.ingestionDomain === 'recent' && typeof this.fetchRecentIngestedProfile === 'function') {
                    tasks.push(this.fetchRecentIngestedProfile());
                }
                await Promise.allSettled(tasks);
            };
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true, requirePlatformAdmin: true });
            if (ok) {
                const today = new Date();
                const dStr = `${String(today.getDate()).padStart(2, '0')}/${String(today.getMonth() + 1).padStart(2, '0')}/${today.getFullYear()}`;
                this.histStartDate = dStr;
                this.histEndDate = dStr;

                await Promise.all([
                    this.fetchDailyVolume(this.dailyDays),
                    this.fetchDailyPlan(),
                    this.fetchLiveProgress(),
                    this.fetchIngestionDashboard(),
                    this.fetchAoStatus(),
                    this.auditAoCoverage(false),
                    this.fetchAwardsData(),
                    this.fetchSeekerOverview(),
                ]);

                // Live polling when a crawl batch is active or recently triggered (non-overlapping)
                this.pollTimer = setInterval(async () => {
                    if (this._pollInFlight) return;
                    if (
                        this.ingestionData?.active_batch ||
                        this.aoStatus?.is_running ||
                        this.awardsSyncState?.is_running ||
                        this.liveProgressData?.has_active ||
                        this.primaryLiveRun ||
                        (this.ingestionData?.queued_jobs?.length || 0) > 0 ||
                        Date.now() < this.forcePollUntil
                    ) {
                        this._pollInFlight = true;
                        try {
                            await Promise.allSettled([
                                this.fetchLiveProgress(),
                                this.fetchIngestionDashboard(),
                                this.fetchAoStatus(),
                                this.fetchAwardsData(),
                            ]);
                        } finally {
                            this._pollInFlight = false;
                        }
                    }
                }, 2000);
            }
        },

        setDomain(domain) {
            this.ingestionDomain = domain;
            if (domain === 'bdc' || domain === 'ao' || domain === 'awards') {
                this.batchSourceFilter = domain;
            } else {
                this.batchSourceFilter = 'all';
            }
            this.expandedBatchKey = null;

            if (domain === 'dashboard') {
                this.fetchDailyVolume(this.dailyDays);
                this.fetchIngestionDashboard();
            } else if (domain === 'bdc') {
                this.fetchIngestionDashboard();
            } else if (domain === 'ao') {
                this.fetchAoStatus();
                this.auditAoCoverage(false);
            } else if (domain === 'awards') {
                this.fetchAwardsData();
                this.fetchLiveProgress();
            } else if (domain === 'plan') {
                this.fetchDailyPlan();
            }
        },

        toggleBatchExpand(key) {
            this.expandedBatchKey = (this.expandedBatchKey === key) ? null : key;
        },

        formatBatchDate(ts) {
            if (!ts) return '—';
            const s = String(ts).trim();
            const dmy = s.match(/^(\d{2})\/(\d{2})\/(\d{4})(?:\s+(\d{2}:\d{2}))?/);
            if (dmy) {
                return `${dmy[3]}-${dmy[2]}-${dmy[1]} ${dmy[4] || ''}`.trim();
            }
            return s.slice(0, 16).replace('T', ' ');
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

        get filteredBatches() {
            const rawBdc = this.ingestionData?.batches || this.ingestionData?.recent_batches || [];
            const bdcBatches = rawBdc.map((b) => ({
                ...b,
                source_kind: 'bdc',
                display_id: b.batch_id || b.id,
                display_type: b.trigger_label || b.trigger_type || 'BDC',
                display_fetched: b.cards_scraped ?? b.total_fetched ?? 0,
                display_ingested: b.tenders_ingested ?? b.new_tenders ?? 0,
                display_errors: b.errors_count || 0,
            }));

            const rawAoHistory = (Array.isArray(this.aoStatus?.history) && this.aoStatus.history.length > 0)
                ? [...this.aoStatus.history]
                : (this.aoStatus?.last_run ? [this.aoStatus.last_run] : []);
            if (this.aoStatus?.is_running && this.aoStatus?.current_run) {
                const curBid = this.aoStatus.current_run.batch_id;
                if (!curBid || !rawAoHistory.some((x) => x.batch_id === curBid)) {
                    rawAoHistory.unshift(this.aoStatus.current_run);
                }
            }
            const aoRuns = rawAoHistory.map((h, idx) => {
                const isJal = h.type === 'jal_backfill' || (!h.max_pages && (h.scanned !== undefined || h.updated_winners !== undefined));
                const aoCount = Number(h.ingested || 0);
                const awCount = Number(h.awards_ingested || 0);
                const updCount = Number(h.updated_count ?? h.reconciliation_summary?.excluded_existing_count ?? 0);
                const errCount = Number(h.errors || 0);
                const statusVal = h.status || (h.error_message ? 'failed' : 'completed');
                const pageLabel = (h.pages_fetched != null && h.max_pages && Number(h.pages_fetched) < Number(h.max_pages))
                    ? `${h.pages_fetched}/${h.max_pages}p`
                    : `${h.max_pages || '?'}p`;
                const aoVal = isJal ? (Number(h.updated_winners || 0) + Number(h.updated_amounts || 0)) : aoCount;
                const aoSummary = isJal
                    ? `+${aoVal} JAL`
                    : `+${aoCount} manquant(s)${updCount > 0 ? ` · ~${updCount} MàJ (exclus)` : ''}${awCount > 0 ? ` · +${awCount} Awards` : ''}`;
                const recSum = h.reconciliation_summary || {};
                const missingIds = Array.isArray(recSum.missing_ao_ids) ? recSum.missing_ao_ids : [];
                const exclIds = Array.isArray(recSum.excluded_existing_ao_ids) ? recSum.excluded_existing_ao_ids : [];
                const auditLog = Array.isArray(recSum.ao_ingest_log) ? recSum.ao_ingest_log : [];
                const rawConsidered = Array.isArray(recSum.considered_ao_ids) && recSum.considered_ao_ids.length > 0
                    ? recSum.considered_ao_ids
                    : [...new Set([...missingIds, ...exclIds, ...auditLog.map((x) => x.portal_id).filter(Boolean)])];
                const consideredCount = Number(recSum.considered_ao_ids_count || rawConsidered.length || 0);
                const firstAoId = recSum.first_ao_id ?? h.first_ao_id ?? h.first_bdc_id ?? (rawConsidered.length ? rawConsidered[0] : null);
                const lastAoId = recSum.last_ao_id ?? h.last_ao_id ?? h.last_bdc_id ?? (rawConsidered.length ? rawConsidered[rawConsidered.length - 1] : null);
                let aoIdsRangeLabel = '';
                if (firstAoId && lastAoId && firstAoId !== lastAoId) {
                    aoIdsRangeLabel = `${consideredCount > 0 ? consideredCount + ' IDs · ' : ''}#${firstAoId} … #${lastAoId}`;
                } else if (firstAoId) {
                    aoIdsRangeLabel = `#${firstAoId}`;
                } else if (consideredCount > 0) {
                    aoIdsRangeLabel = `${consideredCount} ID(s) AO`;
                }
                const effectiveAuditIds = auditLog.length > 0
                    ? auditLog
                    : rawConsidered.map((pid) => ({
                        portal_id: pid,
                        reference: '',
                        reason: missingIds.includes(pid) ? 'new_missing' : (exclIds.includes(pid) ? 'existing_refresh' : 'considered'),
                        counted_in_missing: missingIds.includes(pid),
                    }));
                return {
                    ...h,
                    source_kind: 'ao',
                    display_id: h.batch_id || `AO-${(h.started_at || h.finished_at || String(idx)).slice(0, 16).replace(/[^0-9A-Za-z]/g, '')}`,
                    display_type: isJal
                        ? `JAL AO (${h.scanned || 0} scannés)`
                        : `Sync AO (${pageLabel}${h.include_awards ? ' + Awards' : ''})`,
                    status: statusVal,
                    trigger_type: 'ao',
                    display_fetched: isJal ? (h.scanned || 0) : (aoCount + awCount),
                    display_ingested: aoVal + (isJal ? 0 : awCount),
                    display_summary: aoSummary,
                    display_errors: errCount,
                    excludedCount: updCount,
                    firstAoId,
                    lastAoId,
                    consideredAoIds: rawConsidered,
                    consideredAoIdsCount: consideredCount,
                    aoIdsRangeLabel,
                    missingAoIds: missingIds,
                    excludedExistingAoIds: exclIds,
                    aoAuditIds: effectiveAuditIds,
                };
            });

            const rawAwardsHistory = Array.isArray(this.awardsSyncState?.history)
                ? [...this.awardsSyncState.history]
                : [];
            if (this.awardsSyncState?.is_running && this.awardsSyncState?.active_job) {
                const curAwId = this.awardsSyncState.active_job.batch_id;
                if (!curAwId || !rawAwardsHistory.some((x) => x.batch_id === curAwId)) {
                    rawAwardsHistory.unshift(this.awardsSyncState.active_job);
                }
            }
            const awardsRuns = rawAwardsHistory.map((a, idx) => ({
                ...a,
                source_kind: 'awards',
                display_id: a.batch_id || `AW-${idx}`,
                display_type: `Awards BDC (${a.pages_completed || a.pages_requested || '?'}p)`,
                status: a.status || 'completed',
                trigger_type: 'awards',
                display_fetched: Number(a.pages_completed || a.pages_requested || 0),
                display_ingested: Number(a.awards_ingested || 0),
                display_errors: Number(a.errors_count || 0),
                error_message: a.error_details || a.error_message || null,
            }));

            const toEpochMs = (ts) => {
                if (!ts) return 0;
                let s = String(ts).trim();
                const dmy = s.match(/^(\d{2})\/(\d{2})\/(\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?/);
                if (dmy) {
                    s = `${dmy[3]}-${dmy[2]}-${dmy[1]}T${dmy[4] || '00:00:00'}Z`;
                } else {
                    if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s)) s = s.replace(' ', 'T');
                    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(s)) s += 'Z';
                }
                const ms = Date.parse(s);
                return Number.isFinite(ms) ? ms : 0;
            };

            let combined = [...bdcBatches, ...aoRuns, ...awardsRuns].map((item) => {
                const rawStatus = item.status || 'completed';
                const errCount = Number(item.display_errors || 0);
                const displayStatus = (rawStatus === 'completed' && errCount > 0) ? 'partial' : rawStatus;

                let issueSummary = '';
                const detailMsg = item.error_message
                    || (Array.isArray(item.error_details) && item.error_details.length
                        ? item.error_details.slice(0, 2).map((d) => (typeof d === 'string' ? d : (d?.error || d?.message || JSON.stringify(d)))).join(' | ')
                        : '');

                if (detailMsg) {
                    issueSummary = errCount > 0 ? `${errCount} erreur(s) — ${detailMsg}` : detailMsg;
                } else if (displayStatus === 'paused') {
                    issueSummary = `Mis en pause (${this.stopReasonLabel(item.crawl_stop_reason)}) — checkpoint sauvegardé, prêt à continuer.`;
                } else if (displayStatus === 'incomplete') {
                    issueSummary = 'Lot incomplet (< 98% de couverture) — reprise ou audit recommandé.';
                } else if (displayStatus === 'interrupted' || displayStatus === 'aborted') {
                    issueSummary = 'Lot interrompu avant la fin (redémarrage worker, timeout ou arrêt manuel).';
                } else if (displayStatus === 'failed') {
                    issueSummary = 'Échec du lot (erreur réseau, blocage WAF portail ou erreur base de données).';
                } else if (displayStatus === 'in_progress') {
                    issueSummary = 'Lot encore en cours (ou bloqué si démarré depuis longtemps).';
                } else if (errCount > 0) {
                    issueSummary = `${errCount} erreur(s) pendant l'ingestion : certains éléments n'ont pas pu être importés.`;
                } else if (item.source_kind === 'ao' && Number(item.display_ingested || 0) === 0 && Number(item.display_fetched || 0) === 0) {
                    issueSummary = 'Aucun nouvel AO importé sur ce cycle (déjà à jour, ou portail Atexo indisponible).';
                }

                const canResume = Boolean(item.resume_eligible) || ['paused', 'incomplete', 'interrupted'].includes(displayStatus);
                return {
                    ...item,
                    display_status: displayStatus,
                    can_resume: canResume,
                    issue_summary: issueSummary,
                };
            });
            combined.sort((a, b) => {
                const ta = toEpochMs(a.started_at || a.completed_at || a.finished_at);
                const tb = toEpochMs(b.started_at || b.completed_at || b.finished_at);
                if (tb !== ta) return tb - ta;
                return String(b.display_id || '').localeCompare(String(a.display_id || ''));
            });

            if (this.batchSourceFilter === 'bdc') {
                combined = combined.filter((b) => b.source_kind === 'bdc');
            } else if (this.batchSourceFilter === 'ao') {
                combined = combined.filter((b) => b.source_kind === 'ao');
            } else if (this.batchSourceFilter === 'awards') {
                combined = combined.filter((b) => b.source_kind === 'awards');
            }

            if (this.batchFilter === 'all') return combined;
            if (this.batchFilter === 'auto') {
                return combined.filter((b) => {
                    const tt = String(b.trigger_type || '').toLowerCase();
                    const tb = String(b.triggered_by || b.display_type || '').toLowerCase();
                    return ['scheduled', 'active_sync_100_pct', 'auto'].includes(tt)
                        || ['daemon', 'arq', 'système', 'system', 'auto', 'scheduler'].some((k) => tb.includes(k));
                });
            }
            if (this.batchFilter === 'historical') {
                return combined.filter((b) => b.trigger_type === 'historical');
            }
            if (this.batchFilter === 'errors') {
                return combined.filter((b) => Boolean(b.issue_summary) || (b.display_errors || 0) > 0 || ['failed', 'interrupted', 'aborted', 'partial'].includes(b.display_status));
            }
            return combined.filter((b) => b.status === this.batchFilter || b.display_status === this.batchFilter);
        },

        get filteredPlanSlots() {
            const slots = this.dailyPlan?.slots || [];
            if (this.planFilter === 'issues') {
                return slots.filter((s) => ['partial', 'failed', 'missed'].includes(s.status));
            }
            if (this.planFilter === 'completed') {
                return slots.filter((s) => s.status === 'completed');
            }
            return slots;
        },

        async fetchDailyPlan(dateOverride = null) {
            this.loadingDailyPlan = true;
            try {
                const targetDate = dateOverride || this.planDate || '';
                const qs = new URLSearchParams({ days: '14' });
                if (targetDate) qs.set('date', targetDate);
                const res = await window.BergagAPI.get(`/api/admin/ingestion/daily-plan?${qs.toString()}`);
                if (res.ok) {
                    this.dailyPlan = await res.json();
                    if (this.dailyPlan?.selected_date) {
                        this.planDate = this.dailyPlan.selected_date;
                    }
                    if ((this.dailyPlan?.summary?.issues_count || 0) > 0) {
                        this.showPlanTimeline = true;
                        this.planFilter = 'issues';
                    }
                }
            } catch (e) {
                console.error('Error fetching daily plan:', e);
            } finally {
                this.loadingDailyPlan = false;
            }
        },

        async fetchLiveProgress() {
            try {
                const res = await window.BergagAPI.get('/api/admin/ingestion/live-progress');
                if (res.ok) {
                    this.liveProgressData = await res.json();
                    this.lastLiveSyncAt = new Date().toISOString();
                }
            } catch (e) {
                console.debug('Live progress poll skipped:', e);
            }
        },

        async refreshLiveBanner() {
            if (this.refreshingLive) return;
            this.refreshingLive = true;
            try {
                await Promise.allSettled([
                    this.fetchLiveProgress(),
                    this.fetchAoStatus(),
                    this.fetchIngestionDashboard(),
                    this.fetchAwardsData(),
                ]);
                this.lastLiveSyncAt = new Date().toISOString();
            } finally {
                this.refreshingLive = false;
            }
        },

        async fetchIngestionDashboard() {
            try {
                const res = await window.BergagAPI.get('/api/admin/ingestion/dashboard');
                if (res.ok) {
                    this.ingestionData = await res.json();
                    if (this.ingestionData.active_audit) {
                        this.activeAudit = this.ingestionData.active_audit;
                    }
                    const rq = this.ingestionData?.retry_queue;
                    if ((rq?.pending_count || 0) > 0 || (rq?.dead_letter_count || 0) > 0) {
                        this.showRetryQueue = true;
                    }
                    const liveBatch = this.ingestionData?.active_batch
                        || this.ingestionData?.live_pipelines?.ao
                        || this.ingestionData?.live_pipelines?.awards
                        || null;
                    if (liveBatch && window.BergagPWA && typeof window.BergagPWA.updateBatchProgressNotification === 'function') {
                        window.BergagPWA.updateBatchProgressNotification(liveBatch, { allowFinalize: false });
                    }
                }
            } catch (e) {
                console.error('Error fetching ingestion dashboard:', e);
            }
        },

        async _safeJson(res) {
            try {
                return await res.json();
            } catch (err) {
                return { detail: `Erreur serveur HTTP ${res?.status || 500}` };
            }
        },

        _registerInJobsCenter(data, { title, icon = '⚙️', message = 'Tâche lancée...' }) {
            const js = window.Alpine && Alpine.store('jobs');
            if (!js) return;
            if (data && data.job_id) {
                js.trackServerJob({
                    jobId: data.job_id,
                    title,
                    icon,
                    actionUrl: '/admin/ingestion',
                    initialMessage: data.message || message,
                });
            } else {
                setTimeout(() => js.syncActiveFromServer(), 350);
            }
        },

        _handleBatchConflict(res, data, requestedLabel, retryFn) {
            if (res.status === 409 || data?.status === 'conflict' || data?.status === 'already_running') {
                const rawConflict = data?.conflict || {};
                this.batchConflictModal = {
                    message: data?.detail || data?.message || 'Un autre lot est déjà en cours d’exécution.',
                    requestedLabel: requestedLabel || 'Nouveau lot',
                    retryFn: retryFn || null,
                    conflict: {
                        domain: rawConflict.domain || 'bdc',
                        batch_id: rawConflict.batch_id || null,
                        trigger_type: rawConflict.trigger_type || rawConflict.domain || 'bdc',
                        progress_pct: rawConflict.progress_pct ?? null,
                        current_step: rawConflict.current_step || data?.detail || data?.message || 'Lot en cours d’exécution',
                        started_at: rawConflict.started_at || null,
                        created_by: rawConflict.created_by || null,
                        lock_owner: rawConflict.lock_owner || null,
                        lock_acquired_at: rawConflict.lock_acquired_at || null,
                        can_pause: Boolean(rawConflict.can_pause && rawConflict.batch_id),
                        can_abort: rawConflict.can_abort !== false,
                    },
                };
                return true;
            }
            return false;
        },

        _handleQueuedAfterActive(res, data, requestedLabel, forceFn) {
            if (res.ok && data?.status === 'queued_after_active') {
                this.forcePollUntil = Date.now() + 30000;
                this.queuedNotice = {
                    message: data.message || 'Lot mis en file d’attente — démarrera automatiquement après le lot actif.',
                    requestedLabel: requestedLabel || 'Nouveau lot',
                    activeConflict: data.conflict || {},
                    forceFn: forceFn || null,
                };
                Alpine.store('app').showToast(this.queuedNotice.message, 'info');
                return true;
            }
            return false;
        },

        async resolveConflictAndStart(mode = 'abort') {
            if (!this.batchConflictModal || this.conflictActionBusy) return;
            const modal = this.batchConflictModal;
            const c = modal.conflict || {};
            const dom = c.domain || 'bdc';
            const bid = c.batch_id;
            const retryFn = modal.retryFn;
            this.conflictActionBusy = true;
            try {
                let actRes;
                if (mode === 'queue') {
                    this.batchConflictModal = null;
                    if (typeof retryFn === 'function') {
                        await retryFn(false);
                    }
                    return;
                }
                if (mode === 'pause' && bid) {
                    actRes = await window.BergagAPI.post(`/api/admin/ingestion/batches/${encodeURIComponent(bid)}/pause`);
                } else if (dom === 'ao') {
                    actRes = await window.BergagAPI.post('/api/admin/ao/abort');
                } else if (dom === 'awards') {
                    actRes = await window.BergagAPI.post('/api/admin/ingestion/awards/abort');
                } else {
                    const qs = bid ? `?batch_id=${encodeURIComponent(bid)}` : '';
                    actRes = await window.BergagAPI.post(`/api/admin/ingestion/batches/abort${qs}`);
                }
                if (actRes && !actRes.ok) {
                    const errData = await actRes.json().catch(() => ({}));
                    Alpine.store('app').showToast(errData.detail || 'Impossible d’interrompre le lot en cours.', 'error');
                    return;
                }
                Alpine.store('app').showToast(
                    mode === 'pause' ? 'Lot mis en pause — lancement du nouveau lot...' : 'Lot actuel annulé — lancement du nouveau lot...',
                    'info'
                );
                this.batchConflictModal = null;
                await new Promise((r) => setTimeout(r, mode === 'pause' ? 700 : 350));
                await Promise.all([this.fetchIngestionDashboard(), this.fetchAoStatus(), this.fetchAwardsData()]);
                if (typeof retryFn === 'function') {
                    await retryFn();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de l’interruption.', 'error');
            } finally {
                this.conflictActionBusy = false;
            }
        },

        async triggerIncrementalBatch(forceStart = false) {
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/batches/trigger', {
                    pages: parseInt(this.batchPages, 10),
                    queue_if_running: !forceStart,
                    force: !!forceStart,
                });
                const data = await res.json();
                if (this._handleBatchConflict(res, data, `Lot manuel BDC (${this.batchPages} pages)`, () => this.triggerIncrementalBatch(true))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, `Lot manuel BDC (${this.batchPages} pages)`, () => this.triggerIncrementalBatch(true))) {
                    await this.fetchIngestionDashboard();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 30000;
                    this._registerInJobsCenter(data, { title: 'Ingestion BDC Actifs', icon: '📥', message: 'Lot BDC en cours...' });
                    Alpine.store('app').showToast(data.message || 'Lot d’ingestion BDC mis en file.', 'success');
                    await this.fetchIngestionDashboard();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lancement lot.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async triggerHistoricalBatch(forceStart = false, startDateOverride = null, endDateOverride = null, startPageOverride = null, pagesOverride = null) {
            const sDate = startDateOverride || this.histStartDate;
            const eDate = endDateOverride || this.histEndDate || sDate;
            if (!sDate) {
                Alpine.store('app').showToast('Veuillez saisir une date (JJ/MM/AAAA).', 'warning');
                return;
            }
            const rawSp = startPageOverride != null ? startPageOverride : this.histStartPage;
            const parsedSp = rawSp ? parseInt(rawSp, 10) : null;
            const parsedPages = parseInt(pagesOverride || this.histPages || 20, 10);
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/batches/trigger-historical', {
                    start_date: sDate,
                    end_date: eDate,
                    period_mode: 'range',
                    pages: parsedPages,
                    start_page: (parsedSp && parsedSp >= 1) ? parsedSp : null,
                    auto_seek: true,
                    send_emails: false,
                    queue_if_running: !forceStart,
                    force: !!forceStart,
                });
                const data = await res.json();
                if (this._handleBatchConflict(res, data, `Rattrapage historique (${sDate} → ${eDate})`, () => this.triggerHistoricalBatch(true, sDate, eDate, parsedSp, parsedPages))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, `Rattrapage historique (${sDate} → ${eDate})`, () => this.triggerHistoricalBatch(true, sDate, eDate, parsedSp, parsedPages))) {
                    this.showHistoricalBox = false;
                    await this.fetchIngestionDashboard();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 30000;
                    this._registerInJobsCenter(data, { title: 'Ingestion Historique BDC', icon: '📜', message: 'Rattrapage historique (Seeker)...' });
                    Alpine.store('app').showToast(data.message || 'Rattrapage historique lancé.', 'success');
                    this.showHistoricalBox = false;
                    await Promise.all([this.fetchIngestionDashboard(), this.fetchSeekerOverview()]);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lancement historique.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async fetchSeekerOverview() {
            try {
                const res = await window.BergagAPI.get('/api/admin/ingestion/seeker/status?years_back=5');
                if (res.ok) {
                    const data = await res.json();
                    if (data && data.seeker) {
                        this.seekerOverview = data.seeker;
                    }
                }
            } catch (e) {
                console.debug('Seeker overview skipped:', e);
            }
        },

        async seekBdcYear(year) {
            this.seekerBusyKey = `bdc:${year}`;
            try {
                const res = await window.BergagAPI.post(`/api/admin/ingestion/bdc/seek?year=${year}`);
                const data = await this._safeJson(res);
                if (res.ok) {
                    await this.fetchSeekerOverview();
                    if (data.status === 'complete') {
                        Alpine.store('app').showToast(`BDC ${year} : ✓ 100% couvert (${data.db_count}/${data.portal_total}, ${data.probes} sonde).`, 'success');
                    } else {
                        Alpine.store('app').showToast(
                            `Seeker BDC ${year} : ${data.db_count}/${data.portal_total} en base → 1er manquant p.${data.start_page}/${data.total_pages} (${data.probes} sondes).`,
                            'info'
                        );
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || `Erreur Seeker BDC ${year}.`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau Seeker BDC.', 'error');
            } finally {
                this.seekerBusyKey = null;
            }
        },

        async seekAwardsYear(year = null) {
            this.seekerBusyKey = `awards:${year || 'all'}`;
            try {
                const qs = year ? `?year=${year}` : '';
                const res = await window.BergagAPI.get(`/api/admin/ingestion/awards/locate-first-missing${qs}`);
                const data = await this._safeJson(res);
                if (res.ok) {
                    this.awardsLocateResult = data;
                    await this.fetchSeekerOverview();
                    const lbl = year ? `Attributions ${year}` : 'Attributions';
                    if (data.timed_out) {
                        Alpine.store('app').showToast(
                            `Seeker ${lbl} partiel (budget temps) : position estimée p.${data.start_page}/${data.total_pages} (${data.probes} sondes).`,
                            'warning'
                        );
                    } else if (data.status === 'complete') {
                        Alpine.store('app').showToast(`${lbl} : ✓ couvert (${data.db_count} en base, ${data.probes} sondes).`, 'success');
                    } else {
                        Alpine.store('app').showToast(
                            `Seeker ${lbl} : 1er manquant p.${data.start_page}/${data.total_pages} (${data.probes} sondes).`,
                            'info'
                        );
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur Seeker Attributions.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau Seeker Attributions.', 'error');
            } finally {
                this.seekerBusyKey = null;
            }
        },

        async resumeBdcYearFromSeeker(row) {
            const yr = Number(row?.year || new Date().getFullYear());
            const sp = Number(row?.next_start_page || 1);
            const totP = Number(row?.total_pages || 0);
            const remPages = totP >= sp ? Math.min(200, Math.max(20, totP - sp + 1)) : 50;
            this.histStartDate = `01/01/${yr}`;
            this.histEndDate = `31/12/${yr}`;
            this.histStartPage = String(sp);
            this.histPages = remPages;
            return await this.triggerHistoricalBatch(false, `01/01/${yr}`, `31/12/${yr}`, sp, remPages);
        },

        async resumeAwardsYearFromSeeker(row) {
            const yr = Number(row?.year || new Date().getFullYear());
            const sp = Number(row?.next_start_page || 1);
            const endP = Number(row?.end_page_for_year || 0);
            const pages = endP >= sp ? Math.min(250, Math.max(20, endP - sp + 1)) : 50;
            return await this.triggerAwardsSync(pages, false, true, sp, false, yr, false);
        },

        _buildLiveRunsByDomain() {
            const isLiveStatus = (st) => !st || ['in_progress', 'resuming', 'running'].includes(String(st).toLowerCase());
            const isAliveHb = (iso) => {
                if (!iso) return false;
                const ts = new Date(iso).getTime();
                return !Number.isNaN(ts) && (Date.now() - ts) <= 30000;
            };
            const liveByDom = {};
            const liveArr = Array.isArray(this.liveProgressData?.active_batches) ? this.liveProgressData.active_batches : [];
            liveArr.forEach((it) => { if (it && it.domain) liveByDom[it.domain] = it; });

            const bdc = this.ingestionData?.active_batch;
            let bdcRunObj = null;
            if (bdc && isLiveStatus(bdc.status)) {
                const loaded = Number(bdc.tenders_ingested || bdc.total_loaded || 0);
                const queued = Number(bdc.total_queued || 0);
                const total = loaded + queued + (bdc.current_loading_item ? 1 : 0);
                const curPg = Number(bdc.pages_completed || 0);
                const totPg = Number(bdc.pages_requested || 0);
                const hb = bdc.heartbeat_at || bdc.updated_at || bdc.last_checkpoint_at || this.lastLiveSyncAt || null;
                bdcRunObj = {
                    domain: 'bdc',
                    domain_label: 'BDC (TGR)',
                    batch_id: bdc.batch_id,
                    stage_step: Number(bdc.stage_step || (bdc.current_phase === 'discovery' ? 1 : (bdc.current_phase === 'completed' ? 4 : 2))),
                    progress_pct: Number(bdc.progress_pct || 5),
                    phase_label: bdc.current_step || 'Collecte BDC en cours...',
                    processed: loaded,
                    total: total || Number(bdc.cards_scraped || 0),
                    remaining: queued,
                    throughput_per_min: Number(bdc.throughput_per_min || 0),
                    eta_seconds: bdc.eta_seconds ?? null,
                    last_checkpoint_at: bdc.last_checkpoint_at || null,
                    heartbeat_at: hb,
                    is_worker_alive: isAliveHb(hb),
                    current_page: curPg,
                    total_pages: totPg,
                    pages_scanned: curPg,
                    pages_text: totPg ? `${curPg}/${totPg}p` : null,
                    pages_detail_text: totPg ? `Page ${curPg} / ${totPg}` : 'Initialisation...',
                    active_window: null,
                    skipped_count: Number(bdc.skipped_count || 0),
                    errors_count: Number(bdc.errors_count || 0),
                    current_item: bdc.current_loading_item ? (`#${bdc.current_loading_item.portal_id} · ${bdc.current_loading_item.title || ''}`) : (bdc.current_step || '—'),
                    events_log: bdc.events_log || [],
                };
            }
            const aoBase = (this.aoStatus?.is_running && this.aoStatus?.current_run) ? this.aoStatus.current_run : this.ingestionData?.live_pipelines?.ao;
            const aoRedis = liveByDom.ao || null;
            let aoRun = aoBase;
            if (aoRedis && (!aoRun || (aoRedis.updated_at && (!aoRun.updated_at || aoRedis.updated_at >= aoRun.updated_at)))) {
                aoRun = aoRun ? { ...aoRun, ...aoRedis } : aoRedis;
            }
            let aoRunObj = null;
            if (aoRun && isLiveStatus(aoRun.status)) {
                const curPg = Number(aoRun.current_page || 0);
                const totPg = Number(aoRun.total_pages || 0);
                const pgScanned = Number(aoRun.pages_scanned || curPg || 0);
                const hb = aoRun.heartbeat_at || aoRun.updated_at || aoRun.last_checkpoint_at || null;
                aoRunObj = {
                    domain: 'ao',
                    domain_label: aoRun.missing_only ? 'AO • Rattrapage 100%' : 'AO (Atexo)',
                    batch_id: aoRun.batch_id,
                    stage_step: Number(aoRun.stage_step || (aoRun.phase === 'listing_ao' ? 1 : (aoRun.phase === 'ai_scoring' ? 4 : 2))),
                    progress_pct: aoRun.progress_pct != null ? Number(aoRun.progress_pct) : 0,
                    phase_label: aoRun.phase_label || 'Collecte AO en cours...',
                    missing_only: Boolean(aoRun.missing_only),
                    missing_target: Number(aoRun.missing_target || 0),
                    missing_reached: Number(aoRun.missing_reached || 0),
                    missing_achievement_pct: aoRun.missing_achievement_pct != null ? Number(aoRun.missing_achievement_pct) : Number(aoRun.progress_pct || 0),
                    processed: Number(aoRun.processed || 0),
                    total: Number(aoRun.total || 0),
                    remaining: Number(aoRun.remaining_count || 0),
                    throughput_per_min: Number(aoRun.throughput_per_min || 0),
                    eta_seconds: aoRun.eta_seconds ?? null,
                    last_checkpoint_at: aoRun.last_checkpoint_at || null,
                    heartbeat_at: hb,
                    is_worker_alive: isAliveHb(hb),
                    current_page: curPg,
                    total_pages: totPg,
                    pages_scanned: pgScanned,
                    pages_text: totPg ? `${curPg}/${totPg}p` : (pgScanned ? `${pgScanned}p` : null),
                    pages_detail_text: totPg
                        ? `Page ${curPg} / ${totPg}`
                        : (pgScanned > 0 ? `${pgScanned} page(s) lue(s)` : 'Sondage fenêtres Atexo...'),
                    active_window: aoRun.active_window || null,
                    skipped_count: Number(aoRun.skipped_existing || 0),
                    errors_count: Number(aoRun.errors || 0),
                    current_item: aoRun.current_item || '—',
                    events_log: aoRun.events_log || [],
                };
            }
            const awBase = (this.awardsSyncState?.is_running && this.awardsSyncState?.active_job) ? this.awardsSyncState.active_job : this.ingestionData?.live_pipelines?.awards;
            const awRedis = liveByDom.awards || null;
            let awRun = awBase;
            if (awRedis && (!awRun || (awRedis.updated_at && (!awRun.updated_at || awRedis.updated_at >= awRun.updated_at)))) {
                awRun = awRun ? { ...awRun, ...awRedis } : awRedis;
            }
            let awRunObj = null;
            if (awRun && isLiveStatus(awRun.status)) {
                const curPg = Number(awRun.pages_completed || 0);
                const totPg = Number(awRun.pages_requested || 0);
                const hb = awRun.heartbeat_at || awRun.updated_at || this.lastLiveSyncAt || null;
                const awCount = Number(awRun.awards_ingested || 0);
                const startedMs = awRun.started_at ? new Date(awRun.started_at).getTime() : NaN;
                const elapsedMin = Number.isFinite(startedMs) ? Math.max(0.1, (Date.now() - startedMs) / 60000) : 0;
                const computedRate = (elapsedMin > 0 && awCount > 0) ? Math.round((awCount / elapsedMin) * 10) / 10 : 0;
                const computedEta = (elapsedMin > 0 && curPg > 0 && totPg > curPg)
                    ? Math.round(((totPg - curPg) / (curPg / elapsedMin)) * 60)
                    : null;
                awRunObj = {
                    domain: 'awards',
                    domain_label: 'Attributions TGR',
                    batch_id: awRun.batch_id,
                    stage_step: 2,
                    progress_pct: Number(awRun.progress_pct || 10),
                    phase_label: awRun.current_step || awRun.step_description || 'Collecte Attributions...',
                    processed: Number(awRun.awards_ingested || awRun.pages_completed || 0),
                    total: totPg,
                    remaining: Math.max(0, totPg - curPg),
                    throughput_per_min: Number(awRun.throughput_per_min || computedRate || 0),
                    eta_seconds: awRun.eta_seconds ?? computedEta,
                    last_checkpoint_at: awRun.last_checkpoint_at || awRun.updated_at || hb,
                    heartbeat_at: hb,
                    is_worker_alive: isAliveHb(hb),
                    current_page: curPg,
                    total_pages: totPg,
                    pages_scanned: curPg,
                    pages_text: totPg ? `${curPg}/${totPg}p` : null,
                    pages_detail_text: totPg ? `Page ${curPg} / ${totPg}` : 'Initialisation...',
                    active_window: null,
                    skipped_count: Number(awRun.skipped_count || 0),
                    errors_count: Number(awRun.errors_count || 0),
                    current_item: awRun.current_step || awRun.batch_id || 'Awards',
                    events_log: awRun.events_log || [],
                };
            }
            return { bdc: bdcRunObj, ao: aoRunObj, awards: awRunObj };
        },

        get liveBdcRun() {
            return this._buildLiveRunsByDomain().bdc;
        },

        get liveAoRun() {
            return this._buildLiveRunsByDomain().ao;
        },

        get liveAwardsRun() {
            return this._buildLiveRunsByDomain().awards;
        },

        get primaryLiveRun() {
            const runs = this._buildLiveRunsByDomain();
            // Strictly scope domain tabs to their own active batch so e.g. Awards never renders inside BDC
            if (this.ingestionDomain === 'bdc') return runs.bdc || null;
            if (this.ingestionDomain === 'ao') return runs.ao || null;
            if (this.ingestionDomain === 'awards') return runs.awards || null;
            return runs.bdc || runs.ao || runs.awards || null;
        },

        get filteredLiveEvents() {
            const list = this.primaryLiveRun?.events_log || [];
            if (this.liveEventFilter === 'issues') {
                return list.filter((ev) => ['error', 'warning'].includes(ev.level) || ['error', 'warning', 'watchdog', 'paused'].includes(ev.stage));
            }
            if (this.liveEventFilter === 'success') {
                return list.filter((ev) => ev.level === 'success' || ['ingested', 'completed'].includes(ev.stage));
            }
            return list;
        },

        formatEventTime(ts) {
            if (!ts) return '—';
            try {
                const d = new Date(ts);
                if (!Number.isNaN(d.getTime())) {
                    return d.toLocaleTimeString('fr-FR', { timeZone: 'Africa/Casablanca', hour: '2-digit', minute: '2-digit', second: '2-digit' });
                }
            } catch (e) {}
            return String(ts).slice(11, 19);
        },

        eventUrl(ev, domainHint = null) {
            if (!ev) return null;
            const rawUrl = ev.url ? String(ev.url).trim() : '';
            const pid = ev.portal_id;
            const dom = String(domainHint || ev.domain || ev.source_type || this.primaryLiveRun?.domain || '').toLowerCase();
            const isAo = dom === 'ao'
                || rawUrl.startsWith('/ao/')
                || /\bAO\s*#/i.test(String(ev.message || ''))
                || ['missing_found', 'existing_sync'].includes(String(ev.stage || ''));
            if (isAo && pid) return `/ao/${pid}`;
            if (rawUrl) {
                if (isAo && rawUrl.startsWith('/avis/')) return rawUrl.replace('/avis/', '/ao/');
                return rawUrl;
            }
            if (pid) return isAo ? `/ao/${pid}` : `/avis/${pid}`;
            return null;
        },

        async copyLiveJournal() {
            const list = this.primaryLiveRun?.events_log || [];
            if (!list.length) return;
            const txt = list.map((ev) => `${this.formatEventTime(ev.ts)} [${ev.stage || 'info'}] ${ev.message}`).join('\n');
            try {
                await navigator.clipboard.writeText(txt);
                Alpine.store('app').showToast('Journal temps réel copié.', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Impossible de copier dans le presse-papiers.', 'warning');
            }
        },

        stopReasonLabel(reason) {
            const map = {
                server_restart: 'Redémarrage serveur / Build Docker',
                paused_by_user: 'Pause opérateur',
                gate_failed: 'Couverture < 98%',
                postback_failed: 'Erreur pagination PRADO',
                duplicate_page: 'Dérive pagination',
                aborted: 'Arrêt manuel',
                completed: 'Terminé',
            };
            return map[reason] || reason || 'Interrompu';
        },

        formatEta(seconds) {
            if (seconds === null || seconds === undefined || seconds <= 0) return '—';
            const s = Math.round(seconds);
            if (s < 60) return `~${s}s`;
            const m = Math.floor(s / 60);
            const r = s % 60;
            return r > 0 ? `~${m}m ${r}s` : `~${m}m`;
        },

        timeAgoIso(iso) {
            if (!iso) return '—';
            const ms = Date.parse(iso);
            if (!Number.isFinite(ms)) return '—';
            const sec = Math.max(0, Math.round((Date.now() - ms) / 1000));
            if (sec < 60) return `il y a ${sec}s`;
            const min = Math.floor(sec / 60);
            return min < 60 ? `il y a ${min}m` : `il y a ${Math.floor(min / 60)}h`;
        },

        async pauseBatch(batchId) {
            if (!batchId) return;
            this.pausingBatchId = batchId;
            try {
                const res = await window.BergagAPI.post(`/api/admin/ingestion/batches/${encodeURIComponent(batchId)}/pause`);
                const data = await res.json();
                if (res.ok) {
                    this.forcePollUntil = Date.now() + 20000;
                    Alpine.store('app').showToast(data.message || 'Pause propre demandée — sauvegarde du checkpoint...', 'warning');
                    await Promise.all([this.fetchIngestionDashboard(), this.fetchAoStatus()]);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur mise en pause.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.pausingBatchId = null;
            }
        },

        async resumeBatch(batchId, forceStart = false) {
            if (!batchId) return;
            this.resumingBatchId = batchId;
            try {
                const res = await window.BergagAPI.post(`/api/admin/ingestion/batches/${encodeURIComponent(batchId)}/resume?queue_if_running=${!forceStart}&force=${!!forceStart}`);
                const data = await res.json();
                if (this._handleBatchConflict(res, data, `Reprise du lot ${batchId}`, () => this.resumeBatch(batchId, true))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, `Reprise du lot ${batchId}`, () => this.resumeBatch(batchId, true))) {
                    await Promise.all([this.fetchIngestionDashboard(), this.fetchAwardsData(), this.fetchLiveProgress()]);
                    return;
                }
                if (res.ok && data.status === 'resume_started') {
                    this.forcePollUntil = Date.now() + 45000;
                    if (Array.isArray(this.ingestionData?.resumable_batches)) {
                        this.ingestionData.resumable_batches = this.ingestionData.resumable_batches.filter(
                            (b) => b.batch_id !== batchId
                        );
                    }
                    this._registerInJobsCenter(data, { title: `Reprise ${batchId}`, icon: '▶️', message: 'Reprise depuis checkpoint...' });
                    Alpine.store('app').showToast(data.message || `Reprise du lot ${batchId} lancée.`, 'success');
                    await Promise.all([
                        this.fetchIngestionDashboard(),
                        this.fetchAoStatus(),
                        this.fetchAwardsData(),
                        this.fetchLiveProgress(),
                    ]);
                    setTimeout(() => {
                        this.fetchIngestionDashboard();
                        this.fetchAwardsData();
                        this.fetchLiveProgress();
                    }, 1500);
                } else {
                    Alpine.store('app').showToast(data.detail || data.message || 'Impossible de reprendre ce lot.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.resumingBatchId = null;
            }
        },

        async dismissResumableBatch(batchId) {
            if (!batchId) return;
            try {
                const res = await window.BergagAPI.post(`/api/admin/ingestion/batches/${encodeURIComponent(batchId)}/dismiss`);
                if (res.ok) {
                    Alpine.store('app').showToast(`Lot ${batchId} archivé.`, 'success');
                    await this.fetchIngestionDashboard();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur archivage.', 'error');
            }
        },

        async abortActiveBatch(batchId = null) {
            try {
                const qs = batchId ? `?batch_id=${encodeURIComponent(batchId)}` : '';
                const res = await window.BergagAPI.post(`/api/admin/ingestion/batches/abort${qs}`);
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
                const res = await window.BergagAPI.get('/api/admin/ingestion/audit-active?force=true&deep=true');
                if (res.ok) {
                    this.activeAudit = await res.json();
                    Alpine.store('app').showToast(
                        `Audit BDC terminé : ${this.activeAudit.missing_count || 0} avis actif(s) manquant(s).`,
                        'success'
                    );
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur audit actif.', 'error');
            } finally {
                this.auditingActive = false;
            }
        },

        async syncAllActiveMarket(forceStart = false) {
            this.syncingAllActive = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/audit-active/sync-all', {
                    queue_if_running: !forceStart,
                    force: !!forceStart,
                });
                const data = await res.json();
                if (this._handleBatchConflict(res, data, 'Synchronisation 100% Marché Actif BDC', () => this.syncAllActiveMarket(true))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, 'Synchronisation 100% Marché Actif BDC', () => this.syncAllActiveMarket(true))) {
                    await this.fetchIngestionDashboard();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 30000;
                    this._registerInJobsCenter(data, { title: 'Synchronisation 100% BDC', icon: '📥', message: 'Sync complète BDC...' });
                    Alpine.store('app').showToast(data.message || 'Synchronisation 100% BDC lancée.', 'success');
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

        async drainRetryQueue(forceStart = false) {
            this.drainingRetry = true;
            try {
                const res = await window.BergagAPI.post(`/api/admin/ingestion/retry-queue/drain?source_type=bdc&limit=40&queue_if_running=${!forceStart}&force=${!!forceStart}`);
                const data = await res.json();
                if (this._handleBatchConflict(res, data, 'Rattrapage File Zéro-Perte', () => this.drainRetryQueue(true))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, 'Rattrapage File Zéro-Perte', () => this.drainRetryQueue(true))) {
                    await this.fetchIngestionDashboard();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 30000;
                    this._registerInJobsCenter(data, { title: 'Rattrapage File Zero-Perte', icon: '🔁', message: 'Drainage de la file...' });
                    Alpine.store('app').showToast(data.message || 'Rattrapage File Zero-Perte lancé.', 'success');
                    await this.fetchIngestionDashboard();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur rattrapage file.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.drainingRetry = false;
            }
        },

        async runWatchdogRecovery() {
            this.runningWatchdog = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/watchdog/recover?stale_minutes=30');
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(
                        `Watchdog : ${data.batches_recovered || 0} lot(s) débloqué(s), ${data.retries_reset || 0} retry réinitialisé(s).`,
                        'info'
                    );
                    await this.fetchIngestionDashboard();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur Watchdog.', 'error');
            } finally {
                this.runningWatchdog = false;
            }
        },

        async fetchAwardsData() {
            const wasRunning = !!(this.awardsSyncState && this.awardsSyncState.is_running);
            try {
                const [statsRes, stateRes] = await Promise.all([
                    window.BergagAPI.get('/api/admin/ingestion/awards/stats'),
                    window.BergagAPI.get('/api/admin/ingestion/awards/state'),
                ]);
                if (statsRes.ok) this.awardsStats = await statsRes.json();
                if (stateRes.ok) this.awardsSyncState = await stateRes.json();
                const nowRunning = !!(this.awardsSyncState && this.awardsSyncState.is_running);
                if (!this.awardsAudit && !this.auditingAwards) {
                    this.auditAwardsTgr(false);
                } else if (wasRunning && !nowRunning && !this.auditingAwards) {
                    this.auditAwardsTgr(true);
                }
            } catch (e) {
                console.error('Error fetching awards data:', e);
            }
        },

        async auditAwardsTgr(force = true) {
            this.auditingAwards = true;
            try {
                const res = await window.BergagAPI.get(`/api/admin/ingestion/awards/audit?force=${force ? 'true' : 'false'}`);
                if (res.ok) {
                    this.awardsAudit = await res.json();
                    if (force) {
                        Alpine.store('app').showToast(
                            `Audit TGR terminé : ${this.awardsAudit.coverage_pct || 0}% couverts (${this.awardsAudit.missing_bdc_awards || 0} manquants).`,
                            'success'
                        );
                    }
                } else if (force) {
                    Alpine.store('app').showToast('Erreur lors de la vérification TGR.', 'error');
                }
            } catch (e) {
                if (force) Alpine.store('app').showToast('Erreur réseau lors de la vérification TGR.', 'error');
            } finally {
                this.auditingAwards = false;
            }
        },

        async catchupMissingAwards() {
            const pages = Math.min(25000, Math.max(10, Number(this.awardsAudit?.pages_needed || this.awardsAudit?.total_tgr_pages || 50)));
            const startPage = this.awardsAudit?.next_backfill_page ? Number(this.awardsAudit.next_backfill_page) : null;
            const includePage1Delta = !!(this.awardsAudit?.include_page1_delta_needed || ((this.awardsAudit?.page1_missing_count || 0) > 0 && (startPage || 1) > 1));
            return await this.triggerAwardsSync(pages, false, true, startPage, includePage1Delta, null, true);
        },

        async triggerAwardsSync(pages = 5, forceStart = false, fullBackfill = false, startPage = null, includePage1Delta = false, year = null, autoSeek = true) {
            try {
                const payload = {
                    pages,
                    start_page: (startPage && Number(startPage) >= 1) ? Number(startPage) : null,
                    year: year ? Number(year) : null,
                    auto_seek: !!autoSeek,
                    full_backfill: !!(fullBackfill || pages >= 20),
                    include_page1_delta: !!includePage1Delta,
                    queue_if_running: !forceStart,
                    force: !!forceStart,
                };
                const res = await window.BergagAPI.post('/api/admin/ingestion/awards/sync', payload);
                const data = await res.json();
                if (this._handleBatchConflict(res, data, `Synchronisation Attributions (${pages}p)`, () => this.triggerAwardsSync(pages, true, fullBackfill, startPage, includePage1Delta, year, autoSeek))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, `Synchronisation Attributions (${pages}p)`, () => this.triggerAwardsSync(pages, true, fullBackfill, startPage, includePage1Delta, year, autoSeek))) {
                    await this.fetchAwardsData();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 30000;
                    this._registerInJobsCenter(data, { title: 'Synchronisation Attributions', icon: '🏆', message: 'Collecte des attributions (Seeker)...' });
                    Alpine.store('app').showToast(data.message || 'Sync attributions lancée.', 'success');
                    await Promise.all([this.fetchAwardsData(), this.fetchLiveProgress(), this.fetchSeekerOverview()]);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sync attributions.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async abortAwardsSync() {
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/awards/abort');
                if (res.ok) {
                    Alpine.store('app').showToast('Arrêt sync attributions demandé.', 'warning');
                    await this.fetchAwardsData();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur lors de l’arrêt.', 'error');
            }
        },

        async fetchAoStatus() {
            try {
                const res = await window.BergagAPI.get('/api/admin/ao/status');
                if (res.ok) {
                    const prevRunning = !!this.wasAoRunning;
                    const data = await res.json();
                    this.aoStatus = data;
                    const nowRunning = !!(data && data.is_running);
                    this.wasAoRunning = nowRunning;
                    if (prevRunning && !nowRunning) {
                        this.auditAoCoverage(true);
                        this.fetchIngestionDashboard();
                        this.fetchDailyVolume(this.dailyDays);
                    }
                }
            } catch (e) {
                console.error('Error fetching AO status:', e);
            }
        },

        async healAoActive() {
            this.healingAo = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ao/heal-active');
                const data = await res.json();
                if (res.ok) {
                    const n = Number(data.total_healed || 0);
                    Alpine.store('app').showToast(
                        n > 0
                            ? `⚡ ${n} AO restaurés en base (${data.db_active_ao_before} → ${data.db_active_ao_after} actifs).`
                            : 'Aucune anomalie réparable trouvée en base (les manquants sont absents de la DB).',
                        n > 0 ? 'success' : 'info'
                    );
                    await Promise.all([this.fetchAoStatus(), this.auditAoCoverage(true)]);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur réparation DB AO.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.healingAo = false;
            }
        },

        async auditAoCoverage(force = true) {
            this.auditingAo = true;
            try {
                const res = await window.BergagAPI.get(`/api/admin/ao/audit?force=${force ? 'true' : 'false'}`);
                if (res.ok) {
                    this.aoAudit = await res.json();
                    if (force) {
                        Alpine.store('app').showToast(
                            `Audit AO terminé : ${this.aoAudit.coverage_pct || 0}% couverts (${this.aoAudit.missing_ao_count || 0} manquants).`,
                            'success'
                        );
                    }
                }
            } catch (e) {
                if (force) Alpine.store('app').showToast('Erreur lors de l’audit AO.', 'error');
            } finally {
                this.auditingAo = false;
            }
        },

        async locateFirstMissingBdc() {
            this.locatingBdc = true;
            this.bdcLocateResult = null;
            try {
                const res = await window.BergagAPI.get('/api/admin/ingestion/bdc/locate-first-missing');
                const data = await this._safeJson(res);
                if (res.ok) {
                    this.bdcLocateResult = data;
                    if (data.found) {
                        const loc = data.first_missing_page
                            ? `Page ${data.first_missing_page}/${data.total_pages || '?'}`
                            : `${data.first_missing_window?.start_date || ''} → ${data.first_missing_window?.end_date || ''}`;
                        Alpine.store('app').showToast(`1er BDC manquant localisé (${loc}, ${data.probes || 0} sondes).`, 'success');
                    } else {
                        Alpine.store('app').showToast(`Aucun BDC manquant détecté (${data.probes || 0} sondes).`, 'info');
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || `Erreur localisation BDC (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Connexion interrompue ou délai dépassé.', 'error');
            } finally {
                this.locatingBdc = false;
            }
        },

        async locateFirstMissingAo() {
            this.locatingAo = true;
            this.aoLocateResult = null;
            try {
                const res = await window.BergagAPI.get('/api/admin/ao/locate-first-missing');
                const data = await this._safeJson(res);
                if (res.ok) {
                    this.aoLocateResult = data;
                    if (data.found && data.first_missing_window) {
                        Alpine.store('app').showToast(
                            `1er AO manquant : ${data.first_missing_window.start_date} → ${data.first_missing_window.end_date} (${data.probes || 0} sondes).`,
                            'success'
                        );
                    } else {
                        Alpine.store('app').showToast(`Aucun AO manquant localisé (${data.probes || 0} sondes).`, 'info');
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || `Erreur localisation AO (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Connexion interrompue ou délai dépassé.', 'error');
            } finally {
                this.locatingAo = false;
            }
        },

        async triggerAoSync(pagesOverride = null, includeActive = true, fullBackfill = false, forceStart = false) {
            this.aoSyncing = true;
            const pages = parseInt(pagesOverride || this.aoPages || 5, 10);
            const incAw = includeActive ? !!this.aoIncludeAwards : true;
            try {
                const res = await window.BergagAPI.post(
                    `/api/admin/ao/sync?max_pages=${pages}&include_awards=${incAw}&include_active=${!!includeActive}&full_backfill=${!!fullBackfill}&queue_if_running=${!forceStart}&force=${!!forceStart}`
                );
                const data = await this._safeJson(res);
                if (this._handleBatchConflict(res, data, `Synchronisation AO (${pages}p)`, () => this.triggerAoSync(pagesOverride, includeActive, fullBackfill, true))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, `Synchronisation AO (${pages}p)`, () => this.triggerAoSync(pagesOverride, includeActive, fullBackfill, true))) {
                    await this.fetchAoStatus();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 30000;
                    this._registerInJobsCenter(data, {
                        title: includeActive ? 'Synchronisation Appels d\'Offres' : 'Collecte Awards AO 2026',
                        icon: '🏛️',
                        message: data.message || 'Sync AO en cours...',
                    });
                    Alpine.store('app').showToast(data.message || 'Sync AO lancée.', 'success');
                    if (!this.aoStatus) this.aoStatus = {};
                    this.aoStatus.is_running = true;
                    if (!this.aoStatus.current_run) {
                        this.aoStatus.current_run = {
                            phase_label: includeActive ? 'Démarrage Sync AO...' : 'Démarrage Collecte Awards 2026...',
                            progress_pct: 2,
                            current_item: 'Connexion au portail Atexo PRADO...',
                        };
                    }
                    await this.fetchAoStatus();
                    setTimeout(() => this.fetchAoStatus(), 1500);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sync AO.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.aoSyncing = false;
            }
        },

        async triggerAoAwardsCatchup(pages = 300) {
            return this.triggerAoSync(pages, false, true);
        },

        async triggerAoMissingCatchup(forceStart = false) {
            this.aoSyncing = true;
            try {
                const res = await window.BergagAPI.post(`/api/admin/ao/catchup-missing?include_awards=false&queue_if_running=${!forceStart}&force=${!!forceStart}`);
                const data = await this._safeJson(res);
                if (this._handleBatchConflict(res, data, 'Rattrapage Garanti 100% AO Manquants', () => this.triggerAoMissingCatchup(true))) {
                    return;
                }
                if (this._handleQueuedAfterActive(res, data, 'Rattrapage Garanti 100% AO Manquants', () => this.triggerAoMissingCatchup(true))) {
                    await this.fetchIngestionDashboard();
                    return;
                }
                if (res.ok) {
                    this.queuedNotice = null;
                    this.forcePollUntil = Date.now() + 180000;
                    this._registerInJobsCenter(data, {
                        title: 'Rattrapage 100% AO manquants',
                        icon: '🎯',
                        message: data.message || 'Rattrapage garanti des AO manquants lancé...',
                    });
                    Alpine.store('app').showToast(data.message || 'Rattrapage garanti 100% AO manquants lancé.', 'success');
                    if (!this.aoStatus) this.aoStatus = {};
                    this.aoStatus.is_running = true;
                    const nowIso = new Date().toISOString();
                    this.aoStatus.current_run = {
                        batch_id: data.batch_id || this.aoStatus?.current_run?.batch_id || `AO-${nowIso.slice(0, 10)}`,
                        status: 'in_progress',
                        stage_step: 1,
                        missing_only: true,
                        missing_target: Number(this.aoAudit?.missing_ao_count || 0),
                        missing_reached: 0,
                        missing_achievement_pct: 0,
                        phase_label: '🎯 Sondage et rattrapage garanti 100% AO manquants...',
                        progress_pct: 0,
                        current_item: 'Découpage intelligent par fenêtres Atexo...',
                        heartbeat_at: nowIso,
                        updated_at: nowIso,
                    };
                    await this.refreshLiveBanner();
                    setTimeout(() => this.refreshLiveBanner(), 1200);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur rattrapage AO.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.aoSyncing = false;
            }
        },

        async triggerAoBackfill() {
            this.aoBackfilling = true;
            const lim = parseInt(this.aoBackfillLimit || 150, 10);
            const kw = (this.aoBackfillKeyword || '').trim();
            const qs = new URLSearchParams({ limit: String(lim) });
            if (kw) qs.set('keyword', kw);
            try {
                const res = await window.BergagAPI.post(`/api/admin/ao/backfill-awards?${qs.toString()}`);
                const data = await res.json();
                if (this._handleBatchConflict(res, data, `Enrichissement JAL AO (${lim})`, () => this.triggerAoBackfill())) {
                    return;
                }
                if (res.ok) {
                    this._registerInJobsCenter(data, { title: 'Enrichissement JAL AO', icon: '📰', message: 'OCR JAL des attributions AO...' });
                    Alpine.store('app').showToast(data.message || 'Enrichissement JAL lancé.', 'success');
                    await this.fetchAoStatus();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur enrichissement JAL.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.aoBackfilling = false;
            }
        },

        async abortAoSync() {
            try {
                const res = await window.BergagAPI.post('/api/admin/ao/abort');
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Arrêt AO demandé.', 'warning');
                    await this.fetchAoStatus();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur arrêt AO.', 'error');
            }
        },

        async restartIngestionService() {
            this.restartingService = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ingestion/service/restart', {
                    requeue_bdc: !!this.restartRequeueBdc,
                    requeue_ao: !!this.restartRequeueAo,
                    reason: 'admin_ui_restart',
                });
                const data = await res.json();
                if (res.ok) {
                    this.showRestartModal = false;
                    this.batchConflictModal = null;
                    this.forcePollUntil = Date.now() + 20000;
                    const closed = data.batches_closed || 0;
                    const locks = (data.locks_cleared || []).length;
                    const rq = Object.entries(data.requeued_jobs || {})
                        .filter(([k, v]) => v && !k.endsWith('_error'))
                        .map(([k]) => k.toUpperCase())
                        .join(' + ');
                    Alpine.store('app').showToast(
                        `Service réinitialisé (${closed} lot(s) clos, ${locks} verrous libérés)${rq ? ' · Relance : ' + rq : ''}`,
                        'success'
                    );
                    await Promise.all([
                        this.fetchIngestionDashboard(),
                        this.fetchAoStatus(),
                        this.fetchAwardsData(),
                    ]);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors du redémarrage du service.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors du redémarrage du service.', 'error');
            } finally {
                this.restartingService = false;
            }
        },

        async scanAoDceInbox() {
            this.scanningDceInbox = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/ao/scan-inbox');
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(
                        `Boîte DCE scannée : ${data.matched_count || 0} dossier(s) rattaché(s).`,
                        'success'
                    );
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur scan boîte DCE.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau scan DCE.', 'error');
            } finally {
                this.scanningDceInbox = false;
            }
        },
    };
}
