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
                        bidded: '🚀 Offre déposée',
                        won: '🏆 Gagné',
                        rejected: '❌ Ignoré',
                    };
                    Alpine.store('app').showToast(
                        `Étape mise à jour : ${labels[newStage] || newStage} (#${portalId})`,
                        'success'
                    );
                    await this.fetchPipeline();
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur: ' + e, 'error');
            }
        },
    };
}
