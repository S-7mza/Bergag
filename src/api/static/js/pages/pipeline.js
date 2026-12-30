/**
 * Page controller for /pipeline (Situation Hub + Dossiers Follow-up CRM).
 * Fetches full pipeline once for accurate counters across all tabs and
 * pulls live Documents Hub readiness (/api/documents/readiness) in parallel.
 */
function pipelinePage() {
    return {
        pipelineItems: [],
        mainTab: 'dossiers', // 'dossiers' | 'history'
        pipelineFilter: 'all',
        outcomeFilter: 'all',
        searchQuery: '',
        sortBy: 'urgency',
        loadingPipeline: false,
        pipelineError: '',
        checkingAllFollowup: false,
        checkingFollowupId: null,
        // Workspace Activity & Resume Trail state
        historyItems: [],
        historyCounts: { total: 0, with_actions: 0, ao: 0, bdc: 0, active_ai: 0 },
        historyFilter: 'all', // 'all' | 'with_actions' | 'ao' | 'bdc' | 'active_ai'
        historyQuery: '',
        loadingHistory: false,
        historyExpandedIds: {},
        docsReadiness: {
            loaded: false,
            score: 0,
            critical: 0,
            urgent: 0,
            missing: 0,
            expired: 0,
            error: false,
        },

        async init() {
            window.__bergagPullRefreshHandler = () => {
                this.fetchPipeline();
                this.fetchDocsReadiness();
                this.fetchHistory();
            };
            const ok = await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            if (ok) {
                const params = new URLSearchParams(window.location.search);
                const stage = params.get('stage');
                const tab = params.get('tab');
                if (stage) this.pipelineFilter = stage;
                if (tab === 'history') this.mainTab = 'history';
                await Promise.all([this.fetchPipeline(), this.fetchDocsReadiness(), this.fetchHistory()]);
            }
        },

        switchMainTab(tab) {
            this.mainTab = tab === 'history' ? 'history' : 'dossiers';
            try {
                const url = new URL(window.location.href);
                if (this.mainTab === 'history') url.searchParams.set('tab', 'history');
                else url.searchParams.delete('tab');
                window.history.replaceState({}, '', url.pathname + url.search);
            } catch (e) {}
            if (this.mainTab === 'history' && !this.historyItems.length) {
                this.fetchHistory();
            }
        },

        async fetchHistory() {
            if (!window.BergagWorkspace) return;
            this.loadingHistory = true;
            try {
                const cached = window.BergagWorkspace.cachedItems();
                if (cached.length && !this.historyItems.length) {
                    this.historyItems = cached;
                }
                const data = await window.BergagWorkspace.fetchRecent({ limit: 60 });
                if (data && Array.isArray(data.items)) {
                    this.historyItems = data.items;
                    this.historyCounts = data.counts || this.historyCounts;
                }
            } finally {
                this.loadingHistory = false;
            }
        },

        get visibleHistoryItems() {
            let list = [...(this.historyItems || [])];
            if (this.historyFilter === 'with_actions') list = list.filter((i) => i.has_work_in_progress);
            else if (this.historyFilter === 'ao') list = list.filter((i) => i.source_type === 'ao');
            else if (this.historyFilter === 'bdc') list = list.filter((i) => i.source_type !== 'ao');
            else if (this.historyFilter === 'active_ai') list = list.filter((i) => Boolean(i.active_run_status));
            const q = (this.historyQuery || '').trim().toLowerCase();
            if (q) {
                list = list.filter((i) => {
                    const hay = [
                        String(i.portal_id || ''),
                        i.reference || '',
                        i.title || '',
                        i.buyer_name || '',
                        i.last_event_label || '',
                        ...(i.events || []).map((e) => e.label || ''),
                    ].join(' ').toLowerCase();
                    return hay.includes(q);
                });
            }
            return list;
        },

        visibleEventsFor(item) {
            const evs = Array.isArray(item?.events) ? item.events : [];
            if (this.historyExpandedIds[item.portal_id] || evs.length <= 4) return evs;
            return evs.slice(-4);
        },

        toggleHistoryExpand(pid) {
            this.historyExpandedIds = {
                ...this.historyExpandedIds,
                [pid]: !this.historyExpandedIds[pid],
            };
        },

        async dismissHistoryItem(pid) {
            if (!window.BergagWorkspace) return;
            this.historyItems = this.historyItems.filter((i) => i.portal_id !== pid);
            await window.BergagWorkspace.dismiss(pid);
        },

        async followFromHistory(item) {
            if (!item || !item.portal_id) return;
            try {
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: window.BergagAPI?.getActiveProfile ? (window.BergagAPI.getActiveProfile('') || null) : null,
                    tender_id: item.portal_id,
                    action: 'in_preparation',
                });
                if (res.ok) {
                    item.in_pipeline = true;
                    item.pipeline_stage = 'in_preparation';
                    Alpine.store('app').showToast(`Dossier #${item.portal_id} ajouté à Mes Dossiers.`, 'success');
                    await this.fetchPipeline();
                } else {
                    Alpine.store('app').showToast(`Impossible de suivre #${item.portal_id}.`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async fetchPipeline() {
            this.loadingPipeline = true;
            this.pipelineError = '';
            try {
                // Single full fetch so stage/outcome counters never collapse to 0 when filtering
                const res = await window.BergagAPI.get('/api/pipeline');
                if (res.ok) {
                    this.pipelineItems = await res.json();
                } else {
                    const err = await res.json().catch(() => ({}));
                    this.pipelineError = err.detail || `Impossible de charger le pipeline (HTTP ${res.status}).`;
                }
            } catch (e) {
                this.pipelineError = 'Erreur réseau lors du chargement du pipeline.';
                Alpine.store('app').showToast('Erreur chargement pipeline.', 'error');
            } finally {
                this.loadingPipeline = false;
            }
        },

        async fetchDocsReadiness() {
            try {
                const res = await window.BergagAPI.get('/api/documents/readiness');
                if (!res.ok) {
                    this.docsReadiness.error = true;
                    return;
                }
                const data = await res.json();
                const counts = data.counts || {};
                const queues = data.queues || {};
                this.docsReadiness = {
                    loaded: true,
                    score: Math.round(data.readiness_score_pct ?? 0),
                    critical: (queues.critical || []).length,
                    urgent: (queues.urgent || []).length,
                    missing: counts.missing_baseline ?? 0,
                    expired: counts.expired ?? 0,
                    error: false,
                };
            } catch (e) {
                this.docsReadiness.error = true;
            }
        },

        isClosedOutcome(item) {
            return ['attribue', 'annule', 'replaced', 'infructueux'].includes(item?.outcome?.status || '');
        },

        isActivePrep(item) {
            return ['shortlisted', 'in_preparation'].includes(item.action) && !this.isClosedOutcome(item);
        },

        countPipelineByStage(stage) {
            return this.pipelineItems.filter((i) => i.action === stage).length;
        },

        countActivePrep() {
            return this.pipelineItems.filter((i) => this.isActivePrep(i)).length;
        },

        countClosedOrFinished() {
            return this.pipelineItems.filter(
                (i) => this.isClosedOutcome(i) || ['won', 'lost', 'rejected'].includes(i.action)
            ).length;
        },

        countByOutcome(status) {
            return this.pipelineItems.filter((i) => (i.outcome?.status || 'open') === status).length;
        },

        get activeDocsAlertCount() {
            return (this.docsReadiness.critical || 0) + (this.docsReadiness.urgent || 0);
        },

        get docsSubtitle() {
            if (!this.docsReadiness.loaded) return 'Chargement du coffre...';
            const parts = [];
            if (this.docsReadiness.expired > 0) parts.push(`${this.docsReadiness.expired} expiré${this.docsReadiness.expired > 1 ? 's' : ''}`);
            if (this.docsReadiness.missing > 0) parts.push(`${this.docsReadiness.missing} absent${this.docsReadiness.missing > 1 ? 's' : ''}`);
            if (this.docsReadiness.urgent > 0) parts.push(`${this.docsReadiness.urgent} urgent${this.docsReadiness.urgent > 1 ? 's' : ''}`);
            return parts.length ? parts.slice(0, 2).join(' · ') : 'Pièces conformes & à jour';
        },

        get visiblePipelineItems() {
            let items = [...this.pipelineItems];

            // 1. Workflow stage filter (client-side, counters stay intact)
            if (this.pipelineFilter === 'active_prep') {
                items = items.filter((i) => this.isActivePrep(i));
            } else if (this.pipelineFilter === 'closed') {
                items = items.filter((i) => this.isClosedOutcome(i) || ['won', 'lost', 'rejected'].includes(i.action));
            } else if (this.pipelineFilter && this.pipelineFilter !== 'all') {
                items = items.filter((i) => i.action === this.pipelineFilter);
            }

            // 2. TGR Outcome filter
            if (this.outcomeFilter === 'annule') {
                items = items.filter((i) => ['annule', 'replaced'].includes(i.outcome?.status || 'open'));
            } else if (this.outcomeFilter && this.outcomeFilter !== 'all') {
                items = items.filter((i) => (i.outcome?.status || 'open') === this.outcomeFilter);
            }

            // 3. Search filter
            const q = (this.searchQuery || '').trim().toLowerCase();
            if (q) {
                items = items.filter(
                    (i) =>
                        String(i.portal_id || '').includes(q) ||
                        (i.reference || '').toLowerCase().includes(q) ||
                        (i.title || '').toLowerCase().includes(q) ||
                        (i.buyer_name || '').toLowerCase().includes(q)
                );
            }

            // 4. Sort
            if (this.sortBy === 'score') {
                items.sort((a, b) => (b.match_score || 0) - (a.match_score || 0));
            } else if (this.sortBy === 'ref') {
                items.sort((a, b) => (b.portal_id || 0) - (a.portal_id || 0));
            } else {
                // Urgency: active prep first, then awaiting TGR, then closed/attributed
                const rank = (it) => {
                    if (this.isActivePrep(it)) return 0;
                    if (it.action === 'bidded') return 1;
                    if (it.outcome?.status === 'awaiting_result') return 2;
                    return 3;
                };
                items.sort((a, b) => {
                    const ra = rank(a), rb = rank(b);
                    if (ra !== rb) return ra - rb;
                    return (b.match_score || 0) - (a.match_score || 0);
                });
            }

            return items;
        },

        resetFilters() {
            this.pipelineFilter = 'all';
            this.outcomeFilter = 'all';
            this.searchQuery = '';
        },

        async checkSingleFollowup(portalId) {
            if (!portalId) return;
            this.checkingFollowupId = portalId;
            try {
                const res = await window.BergagAPI.post(`/api/pipeline/${encodeURIComponent(portalId)}/check-followup?force_live=true`);
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.outcome) {
                    const target = this.pipelineItems.find((i) => i.portal_id === portalId);
                    if (target) target.outcome = data.outcome;
                    const st = data.outcome.status;
                    const msg = st === 'attribue'
                        ? `Attribué à ${data.outcome.winner_name || 'un concurrent'} (${Math.round(data.outcome.awarded_amount_ttc || 0).toLocaleString('fr-FR')} DH)`
                        : (st === 'annule' || st === 'replaced'
                            ? `Annulation détectée (${data.outcome.cancellation_mode || 'fiche'})`
                            : (st === 'infructueux' ? 'Déclaré infructueux' : 'Toujours en attente de résultat sur TGR'));
                    Alpine.store('app').showToast(msg, st === 'attribue' ? 'success' : 'info');
                } else if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || `Erreur vérification TGR (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur vérification suivi TGR.', 'error');
            } finally {
                this.checkingFollowupId = null;
            }
        },

        async checkAllFollowups() {
            this.checkingAllFollowup = true;
            try {
                const res = await window.BergagAPI.post('/api/pipeline/check-followup-all?force_live=true');
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Suivi mis à jour.', 'success');
                    await this.fetchPipeline();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur vérification suivi.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau vérification suivi.', 'error');
            } finally {
                this.checkingAllFollowup = false;
            }
        },

        async updatePipelineStage(portalId, newStage) {
            const target = this.pipelineItems.find((i) => i.portal_id === portalId);
            const prevStage = target ? target.action : null;
            if (target) target.action = newStage;
            try {
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: window.BergagAPI?.getActiveProfile ? (window.BergagAPI.getActiveProfile('') || null) : null,
                    tender_id: portalId,
                    action: newStage,
                });
                if (res.ok) {
                    const labels = {
                        shortlisted: 'Retenu',
                        in_preparation: 'En chiffrage',
                        bidded: 'Offre soumise',
                        won: 'Gagné',
                        lost: 'Perdu',
                        rejected: 'Ignoré',
                    };
                    Alpine.store('app').showToast(
                        `Statut mis à jour : ${labels[newStage] || newStage} (#${portalId})`,
                        'success'
                    );
                    await this.fetchPipeline();
                } else {
                    if (target && prevStage) target.action = prevStage;
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || `Erreur mise à jour statut (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                if (target && prevStage) target.action = prevStage;
                Alpine.store('app').showToast('Erreur: ' + e, 'error');
            }
        },

        async deletePipelineItem(portalId, title = '') {
            const label = title ? `« ${title.slice(0, 60)} »` : `#${portalId}`;
            if (!window.confirm(`Supprimer le dossier ${label} de votre liste ?`)) return;
            const prev = [...this.pipelineItems];
            this.pipelineItems = this.pipelineItems.filter((i) => i.portal_id !== portalId);
            try {
                const res = await window.BergagAPI.delete(`/api/pipeline/${encodeURIComponent(portalId)}`);
                if (res.ok) {
                    Alpine.store('app').showToast(`Dossier #${portalId} supprimé.`, 'info');
                } else {
                    this.pipelineItems = prev;
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || `Erreur lors de la suppression (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                this.pipelineItems = prev;
                Alpine.store('app').showToast('Erreur réseau suppression.', 'error');
            }
        },
    };
}
