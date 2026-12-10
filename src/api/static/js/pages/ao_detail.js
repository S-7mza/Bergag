/**
 * Page controller for /ao/{portal_id} (Dedicated Appel d'Offres 60-Second Decision Sheet).
 */
function aoDetailPage(portalId) {
    const mixin = window.BergagDossierMixin ? window.BergagDossierMixin() : {};
    return {
        ...mixin,
        portalId,
        tender: null,
        pricing: null,
        similarAwards: null,
        attachmentFiles: null,
        attachmentUploading: false,
        docPreviewOpen: false,
        docPreviewLoading: false,
        docPreviewData: null,
        loading: true,
        error: '',
        targetMarginPct: 20,

        // Progressive accordions & Je postule checklist
        accPricing: true,
        accConcurrence: false,
        accScores: false,
        accAdmin: false,
        accExperts: false,
        applyChecklistOpen: false,
        moreMenuOpen: false,

        async init() {
            await Alpine.store('app').initAuth({ requireAuth: false });
            await this.loadDossier();
        },

        async loadDossier() {
            this.loading = true;
            this.error = '';
            try {
                const userDefault = Alpine.store('app').user?.default_profile;
                const profile = localStorage.getItem('bergag_selected_profile') || userDefault || 'special_ai_hybrid';
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}?profile_name=${encodeURIComponent(profile)}`);
                if (!res.ok) {
                    this.error = `Appel d'Offres #${this.portalId} introuvable ou accès restreint.`;
                    this.loading = false;
                    return;
                }
                this.tender = await res.json();
                this.loading = false;

                window.BergagAPI.get(`/api/tenders/${this.portalId}/pricing?target_margin_pct=${this.targetMarginPct}&profile_name=${encodeURIComponent(profile)}`)
                    .then(async (r) => { if (r.ok) this.applyPricingPayload(await r.json()); })
                    .catch(() => {});

                window.BergagAPI.get(`/api/tenders/${this.portalId}/similar-awards`)
                    .then(async (r) => { if (r.ok) this.similarAwards = await r.json(); })
                    .catch(() => {});

                window.BergagAPI.get(`/api/tenders/${this.portalId}/attachment/files`)
                    .then(async (r) => {
                        if (r.ok) {
                            const filesData = await r.json();
                            if (filesData && filesData.available) this.attachmentFiles = filesData;
                        }
                        if (this.pollOcrStatus) this.pollOcrStatus(this.portalId);
                    })
                    .catch(() => {});

                if (this.tender?.buyer_name && this.fetchBuyerArt91Hint) {
                    this.fetchBuyerArt91Hint(this.tender.buyer_name);
                }
                if (this.loadAoBrief) {
                    this.loadAoBrief(this.portalId);
                }
            } catch (e) {
                this.error = "Erreur réseau lors du chargement de l'Appel d'Offres.";
                this.loading = false;
            }
        },

        get recommendedOfferMad() {
            const est = this.tender?.ao_detail?.estimation_mad;
            if (!est) return null;
            return est * (1 - (Number(this.targetMarginPct) - 20) / 100);
        },

        async uploadDceZip(event) {
            const file = event?.target?.files?.[0];
            if (!file) return;
            this.attachmentUploading = true;
            try {
                const tok = localStorage.getItem('bergag_token') || '';
                const form = new FormData();
                form.append('file', file);
                const res = await fetch(`/api/tenders/${this.portalId}/attachment/upload`, {
                    method: 'POST',
                    headers: tok ? { 'Authorization': `Bearer ${tok}` } : {},
                    body: form,
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || `Erreur import ZIP (HTTP ${res.status})`);
                this.attachmentFiles = data;
                if (this.tender) this.tender.cached_zip_available = true;
                const count = data.file_count || 0;
                Alpine.store('app').showToast(`✅ DCE importé (${count} ${count > 1 ? 'documents' : 'document'})`, 'success');
            } catch (e) {
                Alpine.store('app').showToast('Erreur import DCE : ' + (e.message || e), 'error');
            } finally {
                this.attachmentUploading = false;
                if (event?.target) event.target.value = '';
            }
        },

        async openTextPreview(rawPath) {
            this.docPreviewOpen = true;
            this.docPreviewLoading = true;
            this.docPreviewData = null;
            try {
                const res = await window.BergagAPI.get(
                    `/api/tenders/${this.portalId}/attachment/text-preview?path=${encodeURIComponent(rawPath)}`
                );
                if (res.ok) {
                    this.docPreviewData = await res.json();
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Aperçu texte indisponible pour ce format.', 'warning');
                    this.docPreviewOpen = false;
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la lecture du document.', 'error');
                this.docPreviewOpen = false;
            } finally {
                this.docPreviewLoading = false;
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
                    Alpine.store('app').showToast(`Statut AO mis à jour : ${action}`, 'success');
                } else {
                    const err = await res.json().catch(() => ({}));
                    const msg = res.status === 401
                        ? 'Connexion requise pour qualifier.'
                        : (err.detail || `Erreur mise à jour statut (HTTP ${res.status}).`);
                    Alpine.store('app').showToast(msg, res.status === 401 ? 'warning' : 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },
    };
}
