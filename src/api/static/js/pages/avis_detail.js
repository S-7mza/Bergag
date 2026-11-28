/**
 * Page controller for /avis/{portal_id} (Full-page 60s Decision Dossier).
 */
function avisDetailPage(portalId) {
    return {
        portalId,
        tender: null,
        pricing: null,
        attachments: [],
        loading: true,
        error: '',

        async init() {
            await Alpine.store('app').initAuth({ requireAuth: false });
            await this.loadDossier();
        },

        async loadDossier() {
            this.loading = true;
            this.error = '';
            try {
                const profile = localStorage.getItem('bergag_selected_profile') || 'it_hardware';
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}?profile_name=${encodeURIComponent(profile)}`);
                if (!res.ok) {
                    this.error = `Consultation #${this.portalId} introuvable ou accès restreint.`;
                    return;
                }
                this.tender = await res.json();

                const [pricingRes, attRes] = await Promise.all([
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/pricing?target_margin_pct=25`),
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/attachments`),
                ]);
                if (pricingRes.ok) this.pricing = await pricingRes.json();
                if (attRes.ok) {
                    const attData = await attRes.json();
                    this.attachments = attData.attachments || attData || [];
                }
            } catch (e) {
                this.error = 'Erreur réseau lors du chargement du dossier.';
            } finally {
                this.loading = false;
            }
        },

        async setAction(action) {
            try {
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: '00000000-0000-0000-0000-000000000000',
                    tender_id: this.portalId,
                    action,
                });
                if (res.ok) {
                    Alpine.store('app').showToast(`Statut mis à jour : ${action}`, 'success');
                } else {
                    Alpine.store('app').showToast('Connexion requise pour qualifier.', 'warning');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },
    };
}
