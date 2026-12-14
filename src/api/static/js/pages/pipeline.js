/**
 * Page controller for /pipeline (Founder CRM Pipeline).
 */
function pipelinePage() {
    return {
        pipelineItems: [],
        pipelineFilter: 'all',
        outcomeFilter: 'all',
        loadingPipeline: false,
        pipelineError: '',
        checkingAllFollowup: false,
        checkingFollowupId: null,

        async init() {
            window.__bergagPullRefreshHandler = () => this.fetchPipeline();
            const ok = await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            if (ok) {
                const params = new URLSearchParams(window.location.search);
                const stage = params.get('stage');
                if (stage) this.pipelineFilter = stage;
                await this.fetchPipeline();
            }
        },

        async fetchPipeline() {
            this.loadingPipeline = true;
            this.pipelineError = '';
            try {
                let url = '/api/pipeline';
                if (this.pipelineFilter && this.pipelineFilter !== 'all') {
                    url += `?action=${encodeURIComponent(this.pipelineFilter)}`;
                }
                const res = await window.BergagAPI.get(url);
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

        get visiblePipelineItems() {
            if (!this.outcomeFilter || this.outcomeFilter === 'all') return this.pipelineItems;
            if (this.outcomeFilter === 'annule') {
                return this.pipelineItems.filter((i) => ['annule', 'replaced'].includes(i.outcome?.status || 'open'));
            }
            return this.pipelineItems.filter((i) => (i.outcome?.status || 'open') === this.outcomeFilter);
        },

        countByOutcome(status) {
            return this.pipelineItems.filter((i) => (i.outcome?.status || 'open') === status).length;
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
                        ? `🏆 Attribué à ${data.outcome.winner_name || 'un concurrent'} (${Math.round(data.outcome.awarded_amount_ttc || 0).toLocaleString('fr-FR')} DH)`
                        : (st === 'annule' || st === 'replaced'
                            ? `🚫 Annulation détectée (${data.outcome.cancellation_mode || 'fiche'})`
                            : (st === 'infructueux' ? '⚠️ Déclaré Infructueux' : '⏳ Toujours en attente de résultat sur TGR'));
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

        countPipelineByStage(stage) {
            return this.pipelineItems.filter((i) => i.action === stage).length;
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
                        shortlisted: '⭐ Retenu',
                        in_preparation: '📝 En chiffrage',
                        bidded: '🚀 Offre soumise',
                        won: '🏆 Gagné',
                        lost: '💔 Perdu',
                        rejected: '❌ Ignoré',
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
                    Alpine.store('app').showToast(`🗑️ Dossier #${portalId} supprimé.`, 'info');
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
