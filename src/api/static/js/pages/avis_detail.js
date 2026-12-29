/**
 * Page controller for /avis/{portal_id} (Dedicated BDC 60-Second Decision Sheet).
 */
function avisDetailPage(portalId) {
    const mixin = window.BergagDossierMixin ? window.BergagDossierMixin() : {};
    return Object.defineProperties(mixin, Object.getOwnPropertyDescriptors({
        portalId,
        tender: null,
        pricing: null,
        similarAwards: null,
        tenderHistory: null,
        attachmentFiles: null,
        _autoFetchedPj: false,
        docPreviewOpen: false,
        docPreviewLoading: false,
        docPreviewData: null,
        loading: true,
        error: '',
        loadStep: 1,
        loadStepLabel: 'Connexion & lecture de la fiche officielle…',
        loadElapsedSec: 0,
        loadTimedOut: false,
        _loadTimer: null,

        // Pricing simulator
        targetMarginPct: 25,
        calculatedQuoteTtc: 0,
        calculatedGrossMargin: 0,

        // Progressive accordions & Je postule checklist
        accPricing: true,
        accConcurrence: false,
        accScores: false,
        accExperts: false,
        applyChecklistOpen: false,
        moreMenuOpen: false,

        async init() {
            const authPromise = Alpine.store('app').initAuth({ requireAuth: false }).catch(() => {});
            await Promise.all([authPromise, this.loadDossier()]);
        },

        _startLoadTimer() {
            this._stopLoadTimer();
            const t0 = Date.now();
            this.loadElapsedSec = 0;
            this.loadTimedOut = false;
            this._loadTimer = setInterval(() => {
                this.loadElapsedSec = (Date.now() - t0) / 1000;
                if (this.loadElapsedSec >= 12) this.loadTimedOut = true;
            }, 100);
        },

        _stopLoadTimer() {
            if (this._loadTimer) {
                clearInterval(this._loadTimer);
                this._loadTimer = null;
            }
        },

        async loadDossier() {
            this.loading = true;
            this.error = '';
            this.loadStep = 1;
            this.loadStepLabel = 'Lecture de la fiche officielle…';
            this._startLoadTimer();
            try {
                const userDefault = Alpine.store('app').currentUser?.default_profile || Alpine.store('app').user?.default_profile || '';
                const profile = (window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile(userDefault) : (localStorage.getItem('bergag_selected_profile') || userDefault)) || 'all';
                const encProf = encodeURIComponent(profile);

                // Kick off secondary enrichment in parallel immediately (no waterfall behind fast=1)
                this.attachmentChecking = true;
                const pricingPromise = window.BergagAPI.get(`/api/tenders/${this.portalId}/pricing?target_margin_pct=${this.targetMarginPct}&profile_name=${encProf}`).catch(() => null);
                const awardsPromise = window.BergagAPI.get(`/api/tenders/${this.portalId}/similar-awards`).catch(() => null);
                const historyPromise = window.BergagAPI.get(`/api/tenders/${this.portalId}/history`).catch(() => null);
                const filesPromise = window.BergagAPI.get(`/api/tenders/${this.portalId}/attachment/files`).catch(() => null);

                const res = await window.BergagAPI.get(`/api/tenders/${this.portalId}?profile_name=${encProf}&fast=1`);
                if (!res.ok) {
                    this.error = `Consultation #${this.portalId} introuvable ou accès restreint.`;
                    this.loading = false;
                    this._stopLoadTimer();
                    return;
                }
                this.tender = await res.json();
                this.loadStep = 2;
                this.loadStepLabel = 'Chargement du chiffrage & des lignes…';
                this.pipelineAction = this.tender?.pipeline_action || '';
                if (this.tender?.outcome?.bid_amount_mad) {
                    this.bidAmountInput = this.tender.outcome.bid_amount_mad;
                }
                if (this.tender?.outcome?.status === 'attribue') {
                    this.accPricing = false;
                    this.accConcurrence = false;
                }

                const pDef = this.tender?.profile_config?.pricing_defaults;
                if (pDef && pDef.default_margin_pct !== undefined) {
                    this.targetMarginPct = pDef.default_margin_pct;
                }

                // Render main Fiche 60s immediately; attach secondary & deep context as they land
                this.recalculatePricing();
                this.loading = false;
                this._stopLoadTimer();

                // Background full-enrichment pass (unlinked award, relaunch chain, episode, CPS ZIP, Art.91/XYZ)
                window.BergagAPI.get(`/api/tenders/${this.portalId}?profile_name=${encProf}&fast=0`)
                    .then(async (r) => {
                        if (!r || !r.ok || !this.tender) return;
                        const full = await r.json();
                        if (!full || Number(full.portal_id) !== Number(this.portalId)) return;
                        this.tender = {
                            ...this.tender,
                            match_score: full.match_score,
                            decision_verdict: full.decision_verdict,
                            coverage_score: full.coverage_score,
                            red_flags: full.red_flags,
                            llm_reasoning: full.llm_reasoning,
                            line_item_evaluations: (full.line_item_evaluations && full.line_item_evaluations.length) ? full.line_item_evaluations : this.tender.line_item_evaluations,
                            alignment_feedback: full.alignment_feedback,
                            ai_matching: full.ai_matching || this.tender.ai_matching,
                            xyz_evaluation: full.xyz_evaluation || this.tender.xyz_evaluation,
                            antigravity_study: full.antigravity_study || this.tender.antigravity_study,
                            ao_detail: full.ao_detail || this.tender.ao_detail,
                            dedicated_risk: full.dedicated_risk !== undefined ? full.dedicated_risk : this.tender.dedicated_risk,
                            outcome: full.outcome || this.tender.outcome,
                        };
                        if (full.outcome?.status === 'attribue') {
                            this.accPricing = false;
                            this.accConcurrence = false;
                        }
                    })
                    .catch(() => {});

                pricingPromise
                    .then(async (r) => {
                        if (r && r.ok) {
                            this.applyPricingPayload(await r.json());
                        }
                    })
                    .catch(() => {});

                awardsPromise
                    .then(async (r) => {
                        if (r && r.ok) this.similarAwards = await r.json();
                    })
                    .catch(() => {});

                historyPromise
                    .then(async (r) => {
                        if (r && r.ok) this.tenderHistory = await r.json();
                    })
                    .catch(() => {});

                filesPromise
                    .then(async (r) => {
                        let hasFiles = false;
                        if (r && r.ok) {
                            const f = await r.json();
                            if (f && f.available) {
                                this.attachmentFiles = f;
                                hasFiles = true;
                            }
                        }
                        const role = Alpine.store('app').user?.role
                            || Alpine.store('app').currentUser?.role
                            || window.__BERGAG_SSR_USER__?.role
                            || '';
                        const canFetch = ['admin', 'analyst'].includes(role);
                        const shouldAutoFetch = (
                            !hasFiles
                            && !this._autoFetchedPj
                            && canFetch
                            && (this.tender?.source_type || 'bdc') !== 'ao'
                            && Boolean(this.tender?.attachment_available || this.tender?.attachment_url)
                        );
                        if (shouldAutoFetch && this.fetchSingleTenderOnServer) {
                            this._autoFetchedPj = true;
                            this.attachmentChecking = false;
                            await this.fetchSingleTenderOnServer({ silent: true });
                            return;
                        }
                        if (this.pollOcrStatus) this.pollOcrStatus(this.portalId);
                    })
                    .catch(() => {})
                    .finally(() => { this.attachmentChecking = false; });

                if (this.tender?.buyer_name && this.fetchBuyerArt91Hint) {
                    this.fetchBuyerArt91Hint(this.tender.buyer_name);
                }
                if (this.loadAoBrief) {
                    this.loadAoBrief(this.portalId);
                }
            } catch (e) {
                this.error = 'Erreur réseau lors du chargement du dossier.';
                this.loading = false;
                this._stopLoadTimer();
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
                    Alpine.store('app').showToast(err.detail || 'Aperçu texte indisponible.', 'warning');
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
