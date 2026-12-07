/**
 * Page controller for /pipeline (Founder CRM Pipeline).
 */
function pipelinePage() {
    return {
        pipelineItems: [],
        pipelineFilter: 'all',
        loadingPipeline: false,

        async init() {
            window.__bergagPullRefreshHandler = () => this.fetchPipeline();
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (ok) {
                const params = new URLSearchParams(window.location.search);
                const stage = params.get('stage');
                if (stage) this.pipelineFilter = stage;
                await this.fetchPipeline();
            }
        },

        async fetchPipeline() {
            this.loadingPipeline = true;
            try {
                let url = '/api/pipeline';
                if (this.pipelineFilter && this.pipelineFilter !== 'all') {
                    url += `?action=${encodeURIComponent(this.pipelineFilter)}`;
                }
                const res = await window.BergagAPI.get(url);
                if (res.ok) {
                    this.pipelineItems = await res.json();
                }
            } catch (e) {
                console.error('Error fetching pipeline:', e);
                Alpine.store('app').showToast('Erreur chargement pipeline.', 'error');
            } finally {
                this.loadingPipeline = false;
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
                    profile_id: '00000000-0000-0000-0000-000000000000',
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
                    Alpine.store('app').showToast('Erreur mise à jour statut.', 'error');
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
                    Alpine.store('app').showToast('Erreur lors de la suppression.', 'error');
                }
            } catch (e) {
                this.pipelineItems = prev;
                Alpine.store('app').showToast('Erreur réseau suppression.', 'error');
            }
        },
    };
}
