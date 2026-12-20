/**
 * Page controller for /ao/{portal_id} (Dedicated Appel d'Offres 60-Second Decision Sheet).
 */
function aoDetailPage(portalId) {
    const mixin = window.BergagDossierMixin ? window.BergagDossierMixin() : {};
    return Object.defineProperties(mixin, Object.getOwnPropertyDescriptors({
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
                const userDefault = Alpine.store('app').currentUser?.default_profile || Alpine.store('app').user?.default_profile || '';
                const profile = (window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile(userDefault) : (localStorage.getItem('bergag_selected_profile') || userDefault)) || 'all';
                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}?profile_name=${encodeURIComponent(profile)}`);
                if (!res.ok) {
                    this.error = `Appel d'Offres #${this.portalId} introuvable ou accès restreint.`;
                    this.loading = false;
                    return;
                }
                this.tender = await res.json();
                this.pipelineAction = this.tender?.pipeline_action || '';
                if (this.tender?.outcome?.bid_amount_mad) {
                    this.bidAmountInput = this.tender.outcome.bid_amount_mad;
                }
                if (this.tender?.outcome?.status === 'attribue') {
                    this.accConcurrence = true;
                }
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

        aoTypeInfo(t) {
            const target = t || this.tender;
            return window.BergagAoTypes ? window.BergagAoTypes.describe(target) : {};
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
    }));
}
