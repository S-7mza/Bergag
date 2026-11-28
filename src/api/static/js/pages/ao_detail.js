/**
 * Page controller for /ao/{portal_id} (Dedicated Appel d'Offres Dossier).
 */
function aoDetailPage(portalId) {
    return {
        portalId,
        tender: null,
        pricing: null,
        similarAwards: null,
        loading: true,
        error: '',
        targetMarginPct: 20,

        async init() {
            await Alpine.store('app').initAuth({ requireAuth: false });
            await this.loadDossier();
        },

        async loadDossier() {
            this.loading = true;
            this.error = '';
            try {
                const profile = localStorage.getItem('bergag_selected_profile') || 'special_ai_hybrid';
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}?profile_name=${encodeURIComponent(profile)}`);
                if (!res.ok) {
                    this.error = `Appel d'Offres #${this.portalId} introuvable ou accès restreint.`;
                    return;
                }
                this.tender = await res.json();

                const pricingRes = await window.BergagAPI.get(
                    `/api/tenders/${this.portalId}/pricing?target_margin_pct=${this.targetMarginPct}`
                );
                if (pricingRes.ok) {
                    this.pricing = await pricingRes.json();
                }

                const simRes = await window.BergagAPI.get(`/api/tenders/${this.portalId}/similar-awards`);
                if (simRes.ok) {
                    this.similarAwards = await simRes.json();
                }
            } catch (e) {
                this.error = "Erreur réseau lors du chargement de l'Appel d'Offres.";
            } finally {
                this.loading = false;
            }
        },

        get recommendedOfferMad() {
            const est = this.tender?.ao_detail?.estimation_mad;
            if (!est) return null;
            return est * (1 - (Number(this.targetMarginPct) - 20) / 100);
        },

        async setAction(action) {
            try {
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: '00000000-0000-0000-0000-000000000000',
                    tender_id: this.portalId,
                    action,
                });
                if (res.ok) {
                    Alpine.store('app').showToast(`Statut AO mis à jour : ${action}`, 'success');
                } else {
                    Alpine.store('app').showToast('Connexion requise pour qualifier.', 'warning');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },
    };
}
