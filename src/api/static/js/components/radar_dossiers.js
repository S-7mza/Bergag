/**
 * Reusable Alpine mixin for Buyer Art. 91 Ligne Budgétaire Dossier & Competitor 360° (AO vs BDC) Dossier
 * plus shared Fiche 60s formatting helpers for dedicated /avis/{id} and /ao/{id} pages.
 */
window.BergagDossierMixin = function () {
    return {
        buyerArt91Hint: null,
        buyerDossierOpen: false,
        buyerDossierLoading: false,
        buyerDossier: null,
        buyerDossierYear: new Date().getFullYear(),
        buyerDossierExpandedLine: 0,

        competitorDossierOpen: false,
        competitorDossierLoading: false,
        competitorDossier: null,
        competitorDossierYear: new Date().getFullYear(),
        competitorDossierSourceFilter: 'all',
        competitorDossierTab: 'wins',

        awardDetailOpen: false,
        awardDetailLoading: false,
        awardDetailData: null,

        // Live OCR & unified "Analyser cette offre" workflow state
        ocrStatus: null,
        fullAnalysisRunning: false,
        fullAnalysisStep: '',
        _ocrPollTimer: null,
        attachmentUploadPct: 0,
        attachmentUploadPhase: '',
        attachmentUploadMeta: '',
        dceGuideOpen: (typeof localStorage === 'undefined' || localStorage.getItem('mostachar_dce_guide_collapsed_v1') !== '1'),

        // Pre-sales AI brief diff & point-by-point validation state
        aiProposals: null,
        aiValidationOpen: false,
        aiValidationApplying: false,
        aiValidationHistory: null,

        // Unified 3-Step Analysis Wizard state (Prompt -> Paste & Save -> Validate Figures)
        analysisWizardOpen: false,
        analysisWizardStep: 1,
        analysisWizardEchoWarning: false,
        analysisWizardNoProposalsNotice: false,
        aiSynthesisModalOpen: false,
        pipelineAction: '',
        aiAutoStatus: null,
        aiAutoLoading: false,
        showManualPromptPreview: false,
        aiAutoRunning: false,
        aiAutoPhase: '',
        activeRunId: null,
        activeRunSnapshot: null,
        _runEventSource: null,
        _runPollTimer: null,
        _runVisibilityHandler: null,
        aiDraft: {
            apply_line_costs: true,
            line_rows: [],
            apply_logistics: true,
            logistics_mad: 1500,
            apply_margin: true,
            target_margin_pct: 25,
            apply_study: true,
            study: null,
            apply_checklist: true,
            checklist_rows: [],
            apply_sourcing: true,
            sourcing_rows: [],
        },

        // PDF / Print export state
        pdfMenuOpen: false,
        pricingMenuOpen: false,
        devisMenuOpen: false,
        pricingSnapshot: null,
        pdfGenerating: false,
        devisDownloading: '',
        printMode: 'full',
        printTimestamp: '',

        _isLinePriced(ln) {
            if (!ln || ln.quantity_invalid || ln.price_status === 'INVALID_INPUT') return false;
            const raw = ln.unit_cost_ht;
            if (raw === null || raw === undefined || raw === '') return false;
            const n = Number(raw);
            return Number.isFinite(n) && n >= 0;
        },

        lineSubtotalText(ln) {
            if (!ln) return '—';
            if (ln.quantity_invalid || ln.price_status === 'INVALID_INPUT') return 'Qté invalide';
            if (!this._isLinePriced(ln)) return 'À saisir';
            const qty = Number(ln.quantity);
            if (!Number.isFinite(qty) || qty <= 0) return 'Qté invalide';
            return '= ' + this.formatMadAmount(qty * Number(ln.unit_cost_ht));
        },

        _serializePricingState() {
            const lines = {};
            for (const ln of (this.pricingLines || [])) {
                lines[String(ln.key)] = this._isLinePriced(ln)
                    ? Math.round(Number(ln.unit_cost_ht) * 100) / 100
                    : null;
            }
            return JSON.stringify({
                lines,
                logistics: Math.round((Number(this.logisticsCostMad) || 0) * 100) / 100,
                margin: Math.round((Number(this.targetMarginPct ?? 25)) * 100) / 100,
                marginBasis: this.marginBasis || 'markup',
                tva: Math.round((Number(this.tvaRate ?? 20)) * 100) / 100,
            });
        },

        get isPricingDirty() {
            if (!this.pricingSnapshot) return false;
            return this._serializePricingState() !== this.pricingSnapshot;
        },

        discardPricingChanges() {
            if (!this.pricingSnapshot) return;
            try {
                const snap = JSON.parse(this.pricingSnapshot);
                if (Array.isArray(this.pricingLines) && snap.lines) {
                    for (const ln of this.pricingLines) {
                        const k = String(ln.key);
                        if (Object.prototype.hasOwnProperty.call(snap.lines, k)) {
                            ln.unit_cost_ht = snap.lines[k];
                        }
                    }
                }
                if (snap.logistics !== undefined) this.logisticsCostMad = snap.logistics;
                if (snap.margin !== undefined) this.targetMarginPct = snap.margin;
                if (snap.tva !== undefined) this.tvaRate = snap.tva;
                this.recalculatePricing();
                Alpine.store('app')?.showToast?.('Modifications annulées.', 'info');
            } catch {}
        },

        selectedScenarioKey: 'balanced',

        get activePricingScenarios() {
            const fullCost = Math.max(0, Number(this.baseCostHt || 0)) + (this.pricedLinesCount > 0 ? Math.max(0, Number(this.logisticsCostMad || 0)) : 0);
            const tva = Math.max(0, Number(this.tvaRate ?? 20)) / 100;
            if (fullCost <= 0) {
                return Array.isArray(this.pricing?.pricing_scenarios) ? this.pricing.pricing_scenarios : [];
            }
            const baseList = [
                { key: 'aggressive', name: 'Agressif (Plancher)', margin_pct: 10.0, recommended: false },
                { key: 'balanced', name: 'Équilibré (Cible)', margin_pct: 25.0, recommended: true },
                { key: 'comfort', name: 'Confort', margin_pct: 35.0, recommended: false },
            ];
            return baseList.map((s) => {
                const d = Math.max(0.15, 1 - s.margin_pct / 100);
                const ht = Math.round((fullCost / d) * 100) / 100;
                const ttc = Math.round(ht * (1 + tva) * 100) / 100;
                return {
                    ...s,
                    margin_basis: 'selling_price',
                    full_cost_ht: Math.round(fullCost * 100) / 100,
                    selling_price_ht: ht,
                    selling_price_ttc: ttc,
                    margin_amount: Math.round((ht - fullCost) * 100) / 100,
                };
            });
        },

        selectPricingScenario(sc) {
            if (!sc) return;
            this.selectedScenarioKey = sc.key || 'custom';
            this.marginBasis = sc.margin_basis === 'markup' ? 'markup' : 'margin';
            this.targetMarginPct = Number(sc.margin_pct ?? 25);
            this.recalculatePricing();
            Alpine.store('app')?.showToast?.(`Scénario « ${sc.name} » sélectionné (${this.targetMarginPct}% sur prix).`, 'info');
        },

        async downloadDevis(docType = 'devis_pdf') {
            this.pdfMenuOpen = false;
            this.devisMenuOpen = false;
            const portalId = this.tender?.portal_id || this.portalId;
            if (!portalId || this.devisDownloading) return;
            // Auto-save unsaved pricing edits seamlessly before exporting
            if (this.isPricingDirty && Alpine.store('app')?.currentUser?.role !== 'viewer') {
                const saved = await this.saveCustomPricing();
                if (!saved) return;
            }
            const meta = {
                devis_pdf: { file: `Devis_Officiel_${portalId}.pdf`, label: 'Devis PDF' },
                devis_docx: { file: `Devis_Officiel_${portalId}.docx`, label: 'Devis Word (.DOCX)' },
                devis_xlsx: { file: `Devis_Bordereau_${portalId}.xlsx`, label: 'Bordereau Excel (.XLSX)' },
            }[docType] || { file: `Devis_Officiel_${portalId}.pdf`, label: 'Devis' };
            this.devisDownloading = docType;
            try {
                const qs = new URLSearchParams({ final: 'false' });
                if (this.targetMarginPct !== undefined && this.targetMarginPct !== null) {
                    qs.set('margin_pct', String(this.targetMarginPct));
                    qs.set('margin_basis', this.marginBasis === 'margin' ? 'selling_price' : 'markup');
                }
                const url = `/api/dossier/${portalId}/preparer/download/${docType}?${qs.toString()}`;
                const res = await fetch(url, {
                    method: 'GET',
                    credentials: 'same-origin',
                    headers: window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {},
                });
                if (res.status === 401) {
                    const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
                    window.location.href = `/login?next=${nextUrl}`;
                    return;
                }
                if (!res.ok) {
                    let msg = `Erreur génération ${meta.label} (${res.status})`;
                    try {
                        const err = await res.json();
                        if (err && err.detail) msg = err.detail;
                    } catch (e) {}
                    Alpine.store('app')?.showToast?.(msg, 'error');
                    return;
                }
                const blob = await res.blob();
                const blobUrl = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = blobUrl;
                a.download = meta.file;
                a.style.display = 'none';
                document.body.appendChild(a);
                a.click();
                a.remove();
                setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
                Alpine.store('app')?.showToast?.(`${meta.label} téléchargé (${meta.file}).`, 'success');
            } catch (e) {
                Alpine.store('app')?.showToast?.(`Impossible de générer le ${meta.label}.`, 'error');
            } finally {
                this.devisDownloading = '';
            }
        },

        async exportPdf(mode = 'full') {
            this.pdfMenuOpen = false;
            const effMode = ['exec', 'rfq', 'full'].includes(mode) ? mode : 'full';
            const portalId = this.tender?.portal_id || this.portalId;
            if (!portalId) {
                this._fallbackWindowPrint(effMode);
                return;
            }

            this.pdfGenerating = true;
            const userDef = Alpine.store('app')?.currentUser?.default_profile || Alpine.store('app')?.user?.default_profile || 'all';
            const profile = (window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile(userDef) : (localStorage.getItem('bergag_selected_profile') || userDef)) || 'all';
            const margin = Number(this.targetMarginPct || 25);
            const url = `/api/tenders/${portalId}/export-pdf?mode=${encodeURIComponent(effMode)}&profile_name=${encodeURIComponent(profile)}&margin_pct=${encodeURIComponent(margin)}`;

            try {
                Alpine.store('app').showToast('Génération du PDF A4 en cours...', 'info');
                const res = await window.BergagAPI.get(url);
                if (!res.ok) {
                    throw new Error(`HTTP ${res.status}`);
                }
                const blob = await res.blob();
                const cd = res.headers.get('Content-Disposition') || '';
                const mFn = cd.match(/filename\*=UTF-8''([^;\s]+)|filename="?([^";]+)"?/i);
                const filename = mFn ? decodeURIComponent(mFn[1] || mFn[2]) : `Mostachar_${portalId}_${effMode}.pdf`;

                const objUrl = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = objUrl;
                a.download = filename;
                document.body.appendChild(a);
                a.click();
                setTimeout(() => {
                    URL.revokeObjectURL(objUrl);
                    a.remove();
                }, 1500);
                Alpine.store('app').showToast(`PDF téléchargé : ${filename}`, 'success');
            } catch (e) {
                console.warn('[PDF Export] Falling back to browser print:', e);
                Alpine.store('app').showToast('Impression navigateur activée (fallback)...', 'warning');
                this._fallbackWindowPrint(effMode);
            } finally {
                this.pdfGenerating = false;
            }
        },

        _fallbackWindowPrint(mode = 'full') {
            this.printMode = mode || 'full';
            this.printTimestamp = new Date().toLocaleString('fr-FR');

            const snapshot = {
                showAllItems: Boolean(this.showAllItems),
                accPricing: Boolean(this.accPricing),
                accConcurrence: Boolean(this.accConcurrence),
                accScores: Boolean(this.accScores),
                accExperts: Boolean(this.accExperts),
            };

            if (mode === 'rfq') {
                document.body.classList.add('print-mode-rfq');
                if ('showAllItems' in this) this.showAllItems = true;
                if ('accPricing' in this) this.accPricing = false;
                if ('accConcurrence' in this) this.accConcurrence = false;
                if ('accScores' in this) this.accScores = false;
                if ('accExperts' in this) this.accExperts = false;
            } else if (mode === 'exec') {
                document.body.classList.remove('print-mode-rfq');
                if ('showAllItems' in this) this.showAllItems = false;
                if ('accPricing' in this) this.accPricing = true;
                if ('accConcurrence' in this) this.accConcurrence = true;
                if ('accScores' in this) this.accScores = false;
                if ('accExperts' in this) this.accExperts = false;
            } else {
                document.body.classList.remove('print-mode-rfq');
                if ('showAllItems' in this) this.showAllItems = true;
                if ('accPricing' in this) this.accPricing = true;
                if ('accConcurrence' in this) this.accConcurrence = true;
                if ('accScores' in this) this.accScores = true;
                if ('accExperts' in this) this.accExperts = false;
            }

            const restore = () => {
                document.body.classList.remove('print-mode-rfq');
                if ('showAllItems' in this) this.showAllItems = snapshot.showAllItems;
                if ('accPricing' in this) this.accPricing = snapshot.accPricing;
                if ('accConcurrence' in this) this.accConcurrence = snapshot.accConcurrence;
                if ('accScores' in this) this.accScores = snapshot.accScores;
                if ('accExperts' in this) this.accExperts = snapshot.accExperts;
                this.printMode = 'full';
                window.removeEventListener('afterprint', restore);
            };
            window.addEventListener('afterprint', restore, { once: true });

            const trigger = () => setTimeout(() => window.print(), 120);
            if (typeof this.$nextTick === 'function') {
                this.$nextTick(trigger);
            } else {
                trigger();
            }
        },

        // Interactive Per-Line Pricing Simulator State (shared across BDC & AO detail pages)
        pricingLines: [],
        pricedLinesCount: 0,
        unresolvedLinesCount: 0,
        invalidLinesCount: 0,
        baseCostHt: 0,
        logisticsCostMad: 1500,
        showCostComponents: false,
        costComponentsHt: {
            transport_ht: 0,
            customs_ht: 0,
            installation_ht: 0,
            labour_ht: 0,
            subcontracting_ht: 0,
            warranty_ht: 0,
            guarantee_fees_ht: 0,
            financing_ht: 0,
            overheads_ht: 0,
            contingency_ht: 0,
        },
        costComponentDefs: [
            { key: 'transport_ht', label: 'Transport / Livraison' },
            { key: 'customs_ht', label: 'Douane / Import' },
            { key: 'installation_ht', label: 'Installation / Mise en service' },
            { key: 'labour_ht', label: 'Main-d\'œuvre interne' },
            { key: 'subcontracting_ht', label: 'Sous-traitance' },
            { key: 'warranty_ht', label: 'Provision garantie / SAV' },
            { key: 'guarantee_fees_ht', label: 'Frais bancaires / Cautions' },
            { key: 'financing_ht', label: 'Coût financement / BFR' },
            { key: 'overheads_ht', label: 'Frais généraux alloués' },
            { key: 'contingency_ht', label: 'Aléas / Risques' },
        ],
        marginBasis: 'markup',
        tvaRate: 20,
        calculatedFloorTtc: 0,
        calculatedQuoteTtc: 0,
        calculatedGrossMargin: 0,
        pricingSaving: false,
        bidAmountInput: '',
        bidAmountSaving: false,
        editPostMortemBidOpen: false,

        applyPricingPayload(data) {
            if (!data) return;
            this.pricing = data;
            this.pricingLines = Array.isArray(data.line_estimates)
                ? data.line_estimates.map((ln) => ({ ...ln }))
                : [];
            this.logisticsCostMad = Number(data.logistics_cost_mad ?? 1500);
            if (data.cost_components_ht && typeof data.cost_components_ht === 'object') {
                const next = {};
                for (const d of this.costComponentDefs) {
                    next[d.key] = Number(data.cost_components_ht[d.key] || 0);
                }
                this.costComponentsHt = next;
            }
            this.tvaRate = Number(data.tva_rate ?? 20);
            if (data.margin_basis) {
                this.marginBasis = data.margin_basis === 'selling_price' ? 'margin' : 'markup';
            }
            if ((data.estimation_source === 'user_override' || data.estimation_source === 'ai_v3_analysis') && data.target_margin_pct !== undefined) {
                this.targetMarginPct = Number(data.target_margin_pct);
            }
            if (Math.abs(Number(this.targetMarginPct) - 10) < 0.2) this.selectedScenarioKey = 'aggressive';
            else if (Math.abs(Number(this.targetMarginPct) - 25) < 0.2) this.selectedScenarioKey = 'balanced';
            else if (Math.abs(Number(this.targetMarginPct) - 35) < 0.2) this.selectedScenarioKey = 'comfort';
            else this.selectedScenarioKey = 'custom';
            if (!this.bidAmountInput && this.tender?.outcome?.bid_amount_mad) {
                this.bidAmountInput = this.tender.outcome.bid_amount_mad;
            }
            this.recalculatePricing();
            this.pricingSnapshot = this._serializePricingState();
        },

        formatMadAmount(val) {
            const num = Math.round((Number(val) || 0) * 100) / 100;
            const decimals = Number.isInteger(num) ? 0 : 2;
            return num.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: 2,
            }) + ' DH';
        },

        recalculatePricing() {
            let lineSum = 0;
            let pricedCount = 0;
            let unresolvedCount = 0;
            let invalidCount = 0;
            if (Array.isArray(this.pricingLines) && this.pricingLines.length > 0) {
                for (const ln of this.pricingLines) {
                    if (ln.quantity_invalid || ln.price_status === 'INVALID_INPUT') {
                        invalidCount += 1;
                        continue;
                    }
                    if (!this._isLinePriced(ln)) {
                        unresolvedCount += 1;
                        continue;
                    }
                    const qty = Number(ln.quantity);
                    if (!Number.isFinite(qty) || qty <= 0) {
                        invalidCount += 1;
                        continue;
                    }
                    pricedCount += 1;
                    lineSum += qty * Number(ln.unit_cost_ht);
                }
            } else {
                const base = Number(this.pricing?.base_cost_ht || 0);
                if (base > 0) {
                    lineSum = base;
                    pricedCount = 1;
                } else {
                    unresolvedCount = 1;
                }
            }
            this.pricedLinesCount = pricedCount;
            this.unresolvedLinesCount = unresolvedCount;
            this.invalidLinesCount = invalidCount;
            this.baseCostHt = Math.round(lineSum * 100) / 100;
            if (this.pricing) this.pricing.base_cost_ht = this.baseCostHt;

            const log = pricedCount > 0 ? Math.max(0, Number(this.logisticsCostMad || 0)) : 0;
            const rawPct = Number(this.targetMarginPct ?? 25);
            const tva = Math.max(0, Number(this.tvaRate ?? 20)) / 100;
            const subtotalHt = this.baseCostHt + log;
            this.calculatedFloorTtc = subtotalHt * (1 + tva);
            if (this.marginBasis === 'margin') {
                const m = Math.max(-0.90, Math.min(0.85, rawPct / 100));
                const sellHt = subtotalHt > 0 ? subtotalHt / (1 - m) : 0;
                this.calculatedGrossMargin = sellHt - subtotalHt;
                this.calculatedQuoteTtc = sellHt * (1 + tva);
            } else {
                const m = Math.max(-0.90, rawPct / 100);
                this.calculatedGrossMargin = subtotalHt * m;
                this.calculatedQuoteTtc = (subtotalHt + this.calculatedGrossMargin) * (1 + tva);
            }
        },

        syncCostComponentsTotal() {
            let sum = 0;
            for (const d of this.costComponentDefs) {
                sum += Math.max(0, Number(this.costComponentsHt?.[d.key] || 0));
            }
            this.logisticsCostMad = Math.round(sum * 100) / 100;
            this.recalculatePricing();
        },

        confBadgeClass(level) {
            if (level === 'high') return 'bg-emerald-500/15 border-emerald-500/35 text-emerald-300';
            if (level === 'medium') return 'bg-amber-500/15 border-amber-500/35 text-amber-300';
            if (level === 'low') return 'bg-rose-500/15 border-rose-500/35 text-rose-300';
            return 'bg-slate-800/80 border-slate-700 text-slate-400';
        },

        confLabel(level) {
            if (level === 'high') return 'Élevée';
            if (level === 'medium') return 'Moyenne';
            if (level === 'low') return 'Faible';
            return '—';
        },

        get marketPriceScenarios() {
            const stats = this.similarAwards?.price_stats;
            const n = Number(stats?.count || 0);
            const med = Number(stats?.median_mad || 0);
            if (!n || !med) return null;
            const p25 = Number(stats?.p25_mad || 0);
            const p75 = Number(stats?.p75_mad || 0);
            const tva = 1 + Math.max(0, Number(this.tvaRate ?? 20)) / 100;
            const mktConf = (n >= 5 && Number(stats?.avg_similarity_pct || 0) >= 55) ? 'high' : (n >= 3 ? 'medium' : 'low');
            const scenarios = [];
            if (this.pricedLinesCount > 0 && (this.baseCostHt + Number(this.logisticsCostMad || 0)) > 0) {
                const beHt = this.baseCostHt + Number(this.logisticsCostMad || 0);
                scenarios.push({ key: 'break_even', label: 'Plancher (0% marge)', ttc: Math.round(beHt * tva), ht: Math.round(beHt), tone: 'amber' });
            }
            if (p25 > 0) {
                scenarios.push({ key: 'p25', label: 'Compétitif (P25)', ttc: Math.round(p25), ht: Math.round(p25 / tva), tone: 'cyan' });
            }
            scenarios.push({ key: 'median', label: 'Cible (Médiane)', ttc: Math.round(med), ht: Math.round(med / tva), tone: 'emerald' });
            if (p75 > 0) {
                scenarios.push({ key: 'p75', label: 'Haut (P75)', ttc: Math.round(p75), ht: Math.round(p75 / tva), tone: 'slate' });
            }
            return { count: n, confidence: mktConf, scenarios };
        },

        get marginEquivalenceLabel() {
            const pct = Math.round(Number(this.targetMarginPct || 0) * 10) / 10;
            if (this.marginBasis === 'margin') {
                const clamped = Math.max(-90, Math.min(85, pct));
                const mk = Math.round(((clamped / (100 - clamped)) * 100) * 10) / 10;
                return `${pct}% du prix de vente HT = +${mk}% sur coût (markup)`;
            }
            const gm = Math.round(((pct / (100 + pct)) * 100) * 10) / 10;
            return `+${pct}% sur coût (markup) = ${gm}% du prix de vente HT`;
        },

        async saveCustomPricing() {
            if (!this.portalId) return;
            this.pricingSaving = true;
            try {
                const lineCosts = {};
                for (const ln of (this.pricingLines || [])) {
                    if (this._isLinePriced(ln)) {
                        lineCosts[String(ln.key)] = Math.max(0, Number(ln.unit_cost_ht));
                    }
                }
                const res = await window.BergagAPI.put(`/api/tenders/${this.portalId}/pricing`, {
                    line_costs_ht: lineCosts,
                    logistics_cost_mad: Math.max(0, Number(this.logisticsCostMad || 0)),
                    cost_components_ht: this.showCostComponents ? { ...this.costComponentsHt } : null,
                    target_margin_pct: Math.max(0, Math.min(80, Number(this.targetMarginPct ?? 25))),
                    margin_basis: this.marginBasis || 'markup',
                    tva_rate: Math.max(0, Number(this.tvaRate ?? 20)),
                });
                if (res.ok) {
                    const updated = await res.json();
                    this.applyPricingPayload(updated);
                    Alpine.store('app').showToast('Chiffrage enregistré dans le dossier.', 'success');
                    return true;
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Erreur sauvegarde chiffrage.', 'error');
                    return false;
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la sauvegarde.', 'error');
                return false;
            } finally {
                this.pricingSaving = false;
            }
        },

        async resetCustomPricing() {
            if (!this.portalId) return;
            this.pricingSaving = true;
            try {
                const res = await window.BergagAPI.put(`/api/tenders/${this.portalId}/pricing`, { reset: true });
                if (res.ok) {
                    const updated = await res.json();
                    if (updated?.target_margin_pct !== undefined) {
                        this.targetMarginPct = Number(updated.target_margin_pct);
                    }
                    this.applyPricingPayload(updated);
                    Alpine.store('app').showToast('↺ Chiffrage réinitialisé sur estimation auto.', 'info');
                }
            } finally {
                this.pricingSaving = false;
            }
        },

        get isClosedTender() {
            const t = this.tender;
            if (!t) return false;
            const outStatus = String(t.outcome?.status || '').toLowerCase();
            if (['attribue', 'annule', 'infructueux', 'replaced'].includes(outStatus)) return true;
            const st = String(t.status || '').toLowerCase();
            if (['attribue', 'awarded', 'annule', 'annulé', 'cancelled', 'infructueux', 'clôturé', 'cloture', 'closed'].includes(st)) {
                return true;
            }
            const verdict = String(t.decision_verdict || '').toUpperCase();
            if (verdict === 'CLÔTURÉ' || verdict === 'ANNULÉ') return true;
            const dlMs = this._parseDeadlineMs(t.deadline_at);
            return !isNaN(dlMs) && dlMs <= Date.now();
        },

        lineAiCostHt(ln) {
            if (!ln) return null;
            const val = this.pricing?.ai_baseline?.line_costs_ht?.[String(ln.key)];
            return (val !== undefined && val !== null) ? Number(val) : null;
        },

        lineAutoCostHt(ln) {
            if (!ln) return null;
            const val = this.pricing?.auto_baseline?.line_costs_ht?.[String(ln.key)];
            return (val !== undefined && val !== null) ? Number(val) : null;
        },

        lineBreakdown(ln) {
            if (!ln) return [];
            if (Array.isArray(ln.breakdown) && ln.breakdown.length > 0) {
                return ln.breakdown;
            }
            const base = this.pricing?.ai_baseline?.line_breakdowns?.[String(ln.key)];
            return Array.isArray(base) ? base : [];
        },

        breakdownKindLabel(kind) {
            const map = {
                produit: 'Produit',
                main_oeuvre: "Main d'œuvre",
                sous_traitance: 'Sous-traitance',
                frais_administratifs: 'Frais admin.',
                deplacement: 'Déplacement',
                reproduction: 'Reproduction',
                autre: 'Autre',
            };
            return map[String(kind || '').toLowerCase()] || 'Composante';
        },

        loadPricingBaseline(which) {
            const base = which === 'ai' ? this.pricing?.ai_baseline : this.pricing?.auto_baseline;
            if (!base) return;
            const lineMap = base.line_costs_ht || {};
            if (Array.isArray(this.pricingLines)) {
                this.pricingLines.forEach((ln) => {
                    const k = String(ln.key);
                    if (lineMap[k] !== undefined && lineMap[k] !== null) {
                        ln.unit_cost_ht = Number(lineMap[k]);
                    }
                });
            }
            if (base.logistics_cost_mad !== undefined && base.logistics_cost_mad !== null) {
                this.logisticsCostMad = Number(base.logistics_cost_mad);
            }
            if (base.target_margin_pct !== undefined && base.target_margin_pct !== null) {
                this.targetMarginPct = Number(base.target_margin_pct);
            }
            if (base.tva_rate !== undefined && base.tva_rate !== null) {
                this.tvaRate = Number(base.tva_rate);
            }
            this.recalculatePricing();
            Alpine.store('app').showToast(
                which === 'ai'
                    ? 'Paramètres IA chargés dans le simulateur (lecture libre).'
                    : 'Estimation auto rechargée dans le simulateur (lecture libre).',
                'info'
            );
        },

        matchWinnerPrice() {
            const awardedTtc = Number(this.tender?.outcome?.awarded_amount_ttc || 0);
            const subtotalHt = Number(this.baseCostHt || 0) + Number(this.logisticsCostMad || 0);
            const tva = Math.max(0, Number(this.tvaRate ?? 20)) / 100;
            if (awardedTtc <= 0 || subtotalHt <= 0) return;
            const awardedHt = awardedTtc / (1 + tva);
            const impliedPct = Math.round((((awardedHt / subtotalHt) - 1) * 100) * 10) / 10;
            this.targetMarginPct = Math.max(-90, Math.min(200, impliedPct));
            this.recalculatePricing();
            Alpine.store('app').showToast(
                `Marge calée sur le prix attributaire : ${impliedPct > 0 ? '+' : ''}${impliedPct}%`,
                impliedPct < 0 ? 'warning' : 'success'
            );
        },

        get postMortemAnalysis() {
            const t = this.tender;
            const out = t?.outcome || null;
            const awardedTtc = out?.awarded_amount_ttc ? Number(out.awarded_amount_ttc) : null;
            const tvaPct = Math.max(0, Number(this.tvaRate ?? this.pricing?.tva_rate ?? 20));
            const awardedHt = awardedTtc && awardedTtc > 0 ? (awardedTtc / (1 + tvaPct / 100)) : null;

            // Align simulation scope strictly to awarded lots when multi-lot outcome is available
            const awardLots = Array.isArray(out?.award_lots) ? out.award_lots : [];
            const excludedLotNums = new Set(
                awardLots
                    .filter((l) => l && l.lot_no != null && ['infructueux', 'annule'].includes(String(l.lot_status || '').toLowerCase()))
                    .map((l) => Number(l.lot_no))
            );
            let simBaseHtForScope = Number(this.baseCostHt || 0);
            if (excludedLotNums.size > 0 && Array.isArray(this.pricingLines) && this.pricingLines.length > 0) {
                simBaseHtForScope = this.pricingLines.reduce((acc, ln) => {
                    const ord = Number(ln?.item_order ?? ln?.key);
                    if (Number.isFinite(ord) && excludedLotNums.has(ord)) return acc;
                    const q = Math.max(0, Number(ln?.quantity ?? 1));
                    const u = Math.max(0, Number(ln?.unit_cost_ht ?? 0));
                    return acc + (q * u);
                }, 0);
            }
            const simCostHt = Math.max(0, simBaseHtForScope + Number(this.logisticsCostMad || 0));
            const simFloorTtc = excludedLotNums.size > 0
                ? (simCostHt * (1 + tvaPct / 100))
                : Number(this.calculatedFloorTtc || 0);
            const simQuoteTtc = excludedLotNums.size > 0
                ? (simFloorTtc * (1 + Math.max(0, Number(this.targetMarginPct || 0)) / 100))
                : Number(this.calculatedQuoteTtc || 0);

            const aiBase = this.pricing?.ai_baseline?.available ? this.pricing.ai_baseline : null;
            const autoBase = this.pricing?.auto_baseline || null;
            const refBase = aiBase || autoBase;
            const hasExplicitAiRec = Boolean(aiBase);
            const refLabel = aiBase ? (aiBase.source_label || 'Reco IA') : (autoBase?.source_label || 'Est. Mostachar');
            const refCostHt = refBase
                ? (Number(refBase.base_cost_ht || 0) + Number(refBase.logistics_cost_mad || 0))
                : simCostHt;
            const refFloorTtc = refBase?.floor_price_ttc ? Number(refBase.floor_price_ttc) : simFloorTtc;
            const refRecTtc = refBase?.recommended_bid_ttc
                ? Number(refBase.recommended_bid_ttc)
                : Number(this.pricing?.recommended_bid_ttc || simQuoteTtc || 0);
            const refMarginPct = refBase?.target_margin_pct !== undefined
                ? Number(refBase.target_margin_pct)
                : Number(this.pricing?.target_margin_pct ?? this.targetMarginPct ?? 25);

            const myBidRaw = out?.bid_amount_mad ?? (Number(this.bidAmountInput || 0) > 0 ? Number(this.bidAmountInput) : null);
            const myBidTtc = myBidRaw && Number(myBidRaw) > 0 ? Number(myBidRaw) : null;
            const aoEstMad = t?.ao_detail?.estimation_mad ? Number(t.ao_detail.estimation_mad) : null;

            // Confidence & sanity gate: never show "+11449.9% Marge confortable" on placeholder / unquantified AO estimates!
            const estSrc = String(this.pricing?.estimation_source || '');
            const isUserOverride = estSrc === 'user_override' || Boolean(this.pricing?.is_sourced && estSrc === 'user_override');
            const hasUnquantifiedLots = Boolean(this.pricing?.has_unquantified_ao_lots) || (
                t?.source_type === 'ao'
                && !aoEstMad
                && !isUserOverride
                && Array.isArray(this.pricingLines)
                && this.pricingLines.length > 0
                && this.pricingLines.every((ln) => ['lot', 'lots'].includes(String(ln?.unit || '').trim().toLowerCase()) && Number(ln?.quantity ?? 1) <= 1)
            );
            const rawImpliedPct = (awardedHt !== null && simCostHt > 0)
                ? (((awardedHt - simCostHt) / simCostHt) * 100)
                : null;
            const isAbsurdRatio = rawImpliedPct !== null && !isUserOverride && (rawImpliedPct > 300 || rawImpliedPct < -90);
            const isEstimateReliable = Boolean(
                this.pricing?.is_priceable !== false
                && !hasUnquantifiedLots
                && simCostHt > 0
                && !isAbsurdRatio
            );
            const unreliableReason = !isEstimateReliable
                ? (this.pricing?.unreliable_reason || 'Chiffrage non fiable — DCE / coûts réels requis')
                : null;

            let winnerImpliedMarginPct = null;
            let winnerImpliedMarginDh = null;
            if (isEstimateReliable && awardedHt !== null && simCostHt > 0) {
                winnerImpliedMarginDh = Math.round(awardedHt - simCostHt);
                winnerImpliedMarginPct = Math.round((((awardedHt - simCostHt) / simCostHt) * 100) * 10) / 10;
            }

            let winnerRefMarginPct = null;
            if (isEstimateReliable && awardedHt !== null && refCostHt > 0) {
                winnerRefMarginPct = Math.round((((awardedHt - refCostHt) / refCostHt) * 100) * 10) / 10;
            }

            const gapVsRefTtc = (isEstimateReliable && awardedTtc && refRecTtc > 0) ? Math.round(awardedTtc - refRecTtc) : null;
            const gapVsRefPct = (isEstimateReliable && awardedTtc && refRecTtc > 0)
                ? Math.round((((awardedTtc - refRecTtc) / refRecTtc) * 100) * 10) / 10
                : null;

            const gapVsSimTtc = (isEstimateReliable && awardedTtc && simQuoteTtc > 0) ? Math.round(awardedTtc - simQuoteTtc) : null;
            const gapVsSimPct = (isEstimateReliable && awardedTtc && simQuoteTtc > 0)
                ? Math.round((((awardedTtc - simQuoteTtc) / simQuoteTtc) * 100) * 10) / 10
                : null;

            const gapVsAoEstPct = (awardedTtc && aoEstMad && aoEstMad > 0)
                ? Math.round((((awardedTtc - aoEstMad) / aoEstMad) * 100) * 10) / 10
                : null;

            const myBidGapTtc = (awardedTtc && myBidTtc) ? Math.round(myBidTtc - awardedTtc) : null;
            const myBidGapPct = (awardedTtc && myBidTtc)
                ? Math.round((((myBidTtc - awardedTtc) / awardedTtc) * 100) * 10) / 10
                : null;

            let verdictBadge = null;
            if (awardedTtc && !isEstimateReliable) {
                verdictBadge = {
                    tone: 'neutral',
                    text: 'Chiffrage non fiable — DCE / coûts réels requis',
                };
            } else if (winnerImpliedMarginPct !== null) {
                if (winnerImpliedMarginPct < 0) {
                    verdictBadge = {
                        tone: 'danger',
                        text: `Sous notre coût plancher HT (${winnerImpliedMarginPct}%)`,
                    };
                } else if (winnerImpliedMarginPct < 10) {
                    verdictBadge = {
                        tone: 'warning',
                        text: `Marge agressive (+${winnerImpliedMarginPct}% vs ${refMarginPct}% cible)`,
                    };
                } else if (gapVsRefPct !== null && gapVsRefPct <= 5) {
                    verdictBadge = {
                        tone: 'info',
                        text: `Proche ${refLabel} (+${winnerImpliedMarginPct}% marge)`,
                    };
                } else {
                    verdictBadge = {
                        tone: 'ok',
                        text: `Marge confortable (+${winnerImpliedMarginPct}% estimée)`,
                    };
                }
            }

            const sensitivityScenarios = [];
            if (isEstimateReliable && awardedHt !== null && simCostHt > 0) {
                for (const [label, mult] of [
                    ['Coût -20% (Tier-1)', 0.8],
                    ['Coût Base', 1.0],
                    ['Coût +20% (Prudent)', 1.2],
                ]) {
                    const assumedCost = Math.round(simCostHt * mult);
                    const marginDh = Math.round(awardedHt - assumedCost);
                    const grossMarginPct = awardedHt > 0 ? Math.round(((marginDh / awardedHt) * 100) * 10) / 10 : null;
                    const markupPct = assumedCost > 0 ? Math.round(((marginDh / assumedCost) * 100) * 10) / 10 : null;
                    const band = grossMarginPct === null ? 'NORMAL' : (grossMarginPct < 0 ? 'LOSS' : (grossMarginPct < 8 ? 'THIN' : (grossMarginPct <= 25 ? 'NORMAL' : 'COMFORTABLE')));
                    sensitivityScenarios.push({ label, mult, assumedCost, marginDh, grossMarginPct, markupPct, band });
                }
            }

            return {
                hasAwardedPrice: Boolean(awardedTtc && awardedTtc > 0),
                isEstimateReliable,
                unreliableReason,
                excludedInfructueuxLots: excludedLotNums.size,
                awardedTtc,
                awardedHt: awardedHt !== null ? Math.round(awardedHt) : null,
                tvaPct,
                simCostHt: Math.round(simCostHt),
                simFloorTtc: Math.round(simFloorTtc),
                simQuoteTtc: Math.round(simQuoteTtc),
                hasExplicitAiRec,
                refLabel,
                refCostHt: Math.round(refCostHt),
                refFloorTtc: Math.round(refFloorTtc),
                refRecTtc: Math.round(refRecTtc),
                refMarginPct,
                autoRecTtc: autoBase?.recommended_bid_ttc ? Math.round(Number(autoBase.recommended_bid_ttc)) : null,
                aiRecTtc: aiBase?.recommended_bid_ttc ? Math.round(Number(aiBase.recommended_bid_ttc)) : null,
                myBidTtc: myBidTtc ? Math.round(myBidTtc) : null,
                aoEstMad: aoEstMad ? Math.round(aoEstMad) : null,
                winnerImpliedMarginPct,
                winnerImpliedMarginDh,
                winnerRefMarginPct,
                gapVsRefTtc,
                gapVsRefPct,
                gapVsSimTtc,
                gapVsSimPct,
                gapVsAoEstPct,
                myBidGapTtc,
                myBidGapPct,
                verdictBadge,
                sensitivityScenarios,
            };
        },

        get aoPriceZoneAnalysis() {
            const t = this.tender;
            if (!t || t.source_type !== 'ao') return null;
            const rules = this.pricing?.price_zone_rules;
            const emo = Number(rules?.estimation_mad || t?.ao_detail?.estimation_mad || 0);
            if (!Number.isFinite(emo) || emo <= 0) return null;
            const titleLow = String(t?.main_category || t?.prestation_type || t?.title || '').toLowerCase();
            const isTravaux = rules ? rules.rule_key === 'travaux' : /travaux|construction|am[ée]nagement|g[ée]nie civil|voirie|b[âa]timent/i.test(titleLow);
            const isEtudes = rules ? rules.rule_key === 'etudes' : (!isTravaux && /\b([ée]tudes?|ma[îi]trise d['’][œo]uvre|sch[ée]ma directeur|audit|expertise)\b/i.test(titleLow));
            const autoOab = rules ? (rules.auto_oab_applicable !== false && rules.oab_pct !== null && rules.oab_pct !== undefined) : !isEtudes;
            const oabPct = autoOab ? Number(rules?.oab_pct ?? (isTravaux ? -20 : -25)) : null;
            const excPct = Number(rules?.excessive_pct ?? 20);
            const oabMad = oabPct !== null ? Math.round(emo * (1 + oabPct / 100)) : null;
            const excMad = Math.round(emo * (1 + excPct / 100));
            const bidTtc = Number(this.calculatedQuoteTtc || 0);
            const gapPct = bidTtc > 0 ? Math.round((((bidTtc - emo) / emo) * 100) * 10) / 10 : null;
            // Map [-40%, +40%] onto [0%, 100%] bar
            const toPos = (p) => Math.max(0, Math.min(100, ((p + 40) / 80) * 100));
            let status = 'none';
            let label = 'Saisir une offre';
            if (gapPct !== null) {
                if (oabPct !== null && gapPct < oabPct) {
                    status = 'oab';
                    label = `Anormalement basse (${gapPct}%) — rejet d'office`;
                } else if (gapPct > excPct) {
                    status = 'excessive';
                    label = `Excessive (+${gapPct}%) — rejet d'office`;
                } else {
                    status = 'ok';
                    label = isEtudes
                        ? `Hors excès (${gapPct > 0 ? '+' : ''}${gapPct}% vs EMO · OAB auto n/a)`
                        : `Recevable (${gapPct > 0 ? '+' : ''}${gapPct}% vs EMO)`;
                }
            }
            return {
                ruleLabel: rules?.rule_label || (isTravaux ? 'Travaux' : (isEtudes ? 'Études' : 'Fournitures / Services (hors études)')),
                autoOab,
                note: rules?.note || '',
                emo: Math.round(emo),
                oabPct,
                excPct,
                oabMad,
                excMad,
                oabPos: oabPct !== null ? toPos(oabPct) : 0,
                excPos: toPos(excPct),
                markerPos: gapPct !== null ? toPos(gapPct) : null,
                gapPct,
                status,
                label,
            };
        },

        // Modal navigation history stack (Back / Forward across Buyer <-> Competitor <-> Closed Avis popups)
        dossierHistory: [],
        dossierHistoryIndex: -1,

        get canDossierBack() {
            return this.dossierHistoryIndex > 0;
        },
        get canDossierForward() {
            return this.dossierHistoryIndex >= 0 && this.dossierHistoryIndex < (this.dossierHistory.length - 1);
        },
        get previousDossierLabel() {
            return this.canDossierBack ? (this.dossierHistory[this.dossierHistoryIndex - 1]?.name || '') : '';
        },

        _pushDossierHistory(type, name, year, item = null) {
            const cur = this.dossierHistory[this.dossierHistoryIndex];
            if (cur && cur.type === type && cur.name === name) {
                cur.year = year;
                if (item) cur.item = item;
                return;
            }
            const nextList = this.dossierHistory.slice(0, this.dossierHistoryIndex + 1);
            nextList.push({ type, name, year, item });
            this.dossierHistory = nextList;
            this.dossierHistoryIndex = nextList.length - 1;
        },

        async dossierBack() {
            if (!this.canDossierBack) return;
            this.dossierHistoryIndex -= 1;
            const entry = this.dossierHistory[this.dossierHistoryIndex];
            if (!entry) return;
            if (entry.type === 'buyer') {
                await this.openBuyerDossier(entry.name, entry.year, true);
            } else if (entry.type === 'competitor') {
                await this.openCompetitorDossier(entry.name, entry.year, true);
            } else if (entry.type === 'award' && entry.item) {
                await this.openClosedAwardPopup(entry.item, true);
            }
        },

        async dossierForward() {
            if (!this.canDossierForward) return;
            this.dossierHistoryIndex += 1;
            const entry = this.dossierHistory[this.dossierHistoryIndex];
            if (!entry) return;
            if (entry.type === 'buyer') {
                await this.openBuyerDossier(entry.name, entry.year, true);
            } else if (entry.type === 'competitor') {
                await this.openCompetitorDossier(entry.name, entry.year, true);
            } else if (entry.type === 'award' && entry.item) {
                await this.openClosedAwardPopup(entry.item, true);
            }
        },

        _emitModalRadarContext(modalUrl) {
            if (typeof window === 'undefined') return;
            try {
                if (modalUrl) window.__BERGAG_ACTIVE_MODAL_CTX__ = modalUrl;
                else delete window.__BERGAG_ACTIVE_MODAL_CTX__;
                const effCtx = modalUrl || `${window.location.pathname}${window.location.search || ''}`;
                window.dispatchEvent(new CustomEvent('bergag:radar-context', { detail: { page_ctx: effCtx } }));
            } catch (_) {}
        },

        closeAllDossiers() {
            this.buyerDossierOpen = false;
            this.competitorDossierOpen = false;
            this.awardDetailOpen = false;
            this.dossierHistory = [];
            this.dossierHistoryIndex = -1;
            this._emitModalRadarContext(null);
        },

        // Zone 2 expand & 4-step Je postule checklist state
        showAllItems: false,
        applyStep1Done: false,
        applyStep2Done: false,
        applyStep3Note: '',
        alignmentFeedbackState: null,

        // Prompt IA & Synthèse Stratégique state
        aoPromptText: '',
        textStudioModalOpen: false,
        textStudioMode: 'prompt', // 'prompt' | 'synthesis'
        textStudioTab: 'read',    // 'read' | 'edit'
        textStudioDraft: '',
        briefPreviewMode: false,

        _insertAtCursor(el, fieldName, snippet) {
            const cur = String(this[fieldName] || '');
            const start = typeof el?.selectionStart === 'number' ? el.selectionStart : cur.length;
            const end = typeof el?.selectionEnd === 'number' ? el.selectionEnd : cur.length;
            this[fieldName] = cur.slice(0, start) + snippet + cur.slice(end);
            if (el && typeof el.setSelectionRange === 'function') {
                setTimeout(() => {
                    const pos = start + snippet.length;
                    try { el.setSelectionRange(pos, pos); } catch (e) {}
                }, 0);
            }
        },

        async handleRichBriefPaste(event, targetField = 'aoBriefSummary') {
            const cb = event?.clipboardData;
            if (!cb) return;
            const el = event.target;
            const pid = this.portalId || this.tender?.portal_id;

            // 1. Pasted screenshot / image file
            const items = Array.from(cb.items || []);
            const imgItem = items.find((it) => it.kind === 'file' && /^image\//i.test(it.type));
            if (imgItem && pid) {
                const file = imgItem.getAsFile();
                if (file) {
                    event.preventDefault();
                    try {
                        const tok = localStorage.getItem('bergag_token') || '';
                        const form = new FormData();
                        form.append('file', file, file.name || 'capture.png');
                        const res = await fetch(`/api/tenders/${pid}/ai-brief/image`, {
                            method: 'POST',
                            headers: tok ? { 'Authorization': `Bearer ${tok}` } : {},
                            body: form,
                        });
                        const data = await res.json().catch(() => ({}));
                        if (!res.ok || !data.url) throw new Error(data.detail || 'Upload image échoué');
                        this._insertAtCursor(el, targetField, `\n![capture](${data.url})\n`);
                        Alpine.store('app').showToast('Image importée et insérée en Markdown !', 'success');
                    } catch (e) {
                        Alpine.store('app').showToast('Erreur collage image : ' + (e.message || e), 'error');
                    }
                    return;
                }
            }

            // 2. Rich HTML copied from ChatGPT / Claude / Gemini (convert unless plain text is already raw Markdown)
            const html = cb.getData('text/html') || '';
            const plain = cb.getData('text/plain') || '';
            const looksLikeMarkdown = /(^#{1,6}\s|^\|.*\|$|```|\[[^\]]+\]\(https?:\/\/)/m.test(plain);
            if (html && !looksLikeMarkdown && window.BergagMarkdown?.htmlToMarkdown) {
                const md = window.BergagMarkdown.htmlToMarkdown(html);
                if (md && md.trim()) {
                    event.preventDefault();
                    this._insertAtCursor(el, targetField, md);
                    Alpine.store('app').showToast('Mise en forme, tableaux & liens convertis en Markdown !', 'success');
                }
            }
        },

        get hasAiAnalysis() {
            return Boolean(
                (this.aoBriefSummary && String(this.aoBriefSummary).trim().length > 0)
                || (this.aiValidationHistory?.applied_sections?.length > 0)
            );
        },

        openAiAnalysisResults() {
            const portalId = this.tender?.portal_id || this.portalId;
            if (portalId && (this.aoBriefSummary && String(this.aoBriefSummary).trim().length > 0)) {
                window.location.href = `/dossier/${portalId}/analyse`;
                return;
            }
            if (this.aiProposals?.has_proposals && typeof this.openAiValidationModal === 'function') {
                this.openAiValidationModal();
                return;
            }
            this.runFullOfferAnalysis();
        },

        renderTextStudioCharts() {
            const run = () => {
                const el = document.getElementById('text-studio-md-body');
                if (el && window.BergagMarkdown?.renderChartsIn) {
                    window.BergagMarkdown.renderChartsIn(el);
                }
            };
            if (typeof this.$nextTick === 'function') {
                this.$nextTick(run);
            } else {
                setTimeout(run, 40);
            }
        },

        openTextStudio(mode = 'prompt', tab = 'read') {
            this.textStudioMode = mode;
            this.textStudioTab = tab;
            this.textStudioDraft = (mode === 'prompt' ? this.aoPromptText : this.aoBriefSummary) || '';
            this.textStudioModalOpen = true;
            if (tab === 'read') this.renderTextStudioCharts();
        },

        switchTextStudioTab(tab) {
            if (tab === 'edit' && this.textStudioTab !== 'edit') {
                this.textStudioDraft = (this.textStudioMode === 'prompt' ? this.aoPromptText : this.aoBriefSummary) || '';
            }
            this.textStudioTab = tab;
            if (tab === 'read') this.renderTextStudioCharts();
        },

        async copyTextStudioContent() {
            const txt = this.textStudioTab === 'edit'
                ? this.textStudioDraft
                : (this.textStudioMode === 'prompt' ? this.aoPromptText : this.aoBriefSummary);
            if (!txt) return;
            const ok = await this._copyPromptText(txt);
            Alpine.store('app').showToast(ok ? 'Texte copié !' : 'Copie manuelle requise.', ok ? 'success' : 'warning');
        },

        async copyTextStudio() {
            return this.copyTextStudioContent();
        },

        renderMarkdown(md) {
            if (window.BergagMarkdown && typeof window.BergagMarkdown.render === 'function') {
                return window.BergagMarkdown.render(md);
            }
            if (!md) return '<p class="text-slate-400 italic">Aucun contenu disponible.</p>';
            return `<pre class="whitespace-pre-wrap text-xs">${String(md).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')}</pre>`;
        },

        applyTextStudioEdit() {
            const nextVal = this.textStudioDraft || '';
            if (this.textStudioMode === 'prompt') {
                this.aoPromptText = nextVal;
                const pid = this.tender?.portal_id;
                if (pid) {
                    try {
                        const cacheVal = JSON.stringify({
                            prompt: nextVal,
                            meta: { ...(this.aoPromptMeta || {}), char_count: nextVal.length },
                            generatedAt: Date.now(),
                        });
                        if (window.BergagAPI?.setTenantItem) {
                            window.BergagAPI.setTenantItem(`bergag_prompt_cache_v1_${pid}`, cacheVal);
                        } else {
                            localStorage.setItem(`bergag_prompt_cache_v1_${pid}`, cacheVal);
                        }
                    } catch (e) {}
                }
                Alpine.store('app').showToast('Trame d\'analyse mise à jour.', 'success');
            } else {
                this.aoBriefSummary = nextVal;
                Alpine.store('app').showToast('Synthèse mise à jour (pensez à Enregistrer).', 'success');
            }
            this.textStudioTab = 'read';
            this.renderTextStudioCharts();
        },

        formatRichText(raw) {
            if (!raw) return '<p class="text-slate-500 italic">Aucun contenu pour le moment.</p>';
            const esc = String(raw)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;');
            const lines = esc.split('\n');
            const html = [];
            for (const line of lines) {
                const trimmed = line.trim();
                if (!trimmed) {
                    html.push('<div class="h-2"></div>');
                    continue;
                }
                if (/^={3,}/.test(trimmed) || /^-{3,}$/.test(trimmed)) {
                    html.push('<hr class="border-slate-800 my-2">');
                    continue;
                }
                const hMatch = trimmed.match(/^(#{1,3})\s+(.+)$/);
                if (hMatch) {
                    const lvl = hMatch[1].length;
                    const cls = lvl === 1
                        ? 'text-sm font-extrabold text-emerald-300 mt-3 mb-1'
                        : (lvl === 2 ? 'text-xs font-bold text-indigo-300 mt-2.5 mb-1 uppercase tracking-wider' : 'text-xs font-bold text-cyan-300 mt-2 mb-0.5');
                    html.push(`<div class="${cls}">${hMatch[2]}</div>`);
                    continue;
                }
                const formatted = trimmed
                    .replace(/\*\*(.+?)\*\*/g, '<strong class="text-white font-semibold">$1</strong>')
                    .replace(/`([^`]+)`/g, '<code class="px-1 py-0.5 rounded bg-slate-800 text-emerald-300 font-mono text-[10px]">$1</code>');
                if (/^[-*•]\s+/.test(trimmed)) {
                    html.push(`<div class="pl-3 flex items-start gap-1.5 text-slate-200 leading-relaxed"><span class="text-emerald-400 shrink-0">•</span><span>${formatted.replace(/^[-*•]\s+/, '')}</span></div>`);
                } else {
                    html.push(`<p class="text-slate-200 leading-relaxed">${formatted}</p>`);
                }
            }
            return html.join('');
        },
        aoPromptMeta: null,
        aoPromptLoading: false,
        aoPromptShowPreview: false,
        aoPromptMaxChars: 16000,
        aoPromptIncludeRadar: true,
        aoBriefDecision: '',
        aoBriefSummary: '',
        aoBriefUpdatedAt: null,
        aoBriefEditMode: true,
        aoBriefSaving: false,

        // Antigravity Study Editor state
        agStudyEditorOpen: false,
        agStudyJsonInput: '',
        attachmentFetchingServer: false,
        attachmentChecking: false,
        attachmentFetchError: '',

        cleanLines(txt, singleLine = false) {
            if (!txt) return '';
            let s = String(txt).replace(/<br\s*\/?>/gi, singleLine ? ' ' : '\n').replace(/\r\n/g, '\n');
            if (singleLine) {
                return s.replace(/\s+/g, ' ').trim();
            }
            return s.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
        },

        _parseDeadlineMs(raw) {
            if (!raw) return NaN;
            const str = String(raw).trim();
            // Handle Moroccan DD/MM/YYYY [HH:MM] format explicitly so 04/12/2026 is Dec 4, not Apr 12
            const m = str.match(/^(\d{2})\/(\d{2})\/(\d{4})(?:\s+(\d{1,2})[:h](\d{2}))?/);
            if (m) {
                const day = parseInt(m[1], 10);
                const month = parseInt(m[2], 10) - 1;
                const year = parseInt(m[3], 10);
                const hour = m[4] ? parseInt(m[4], 10) : 10;
                const min = m[5] ? parseInt(m[5], 10) : 0;
                return new Date(year, month, day, hour, min).getTime();
            }
            return new Date(str).getTime();
        },

        formatCountdown(deadlineIso) {
            if (!deadlineIso) return 'En cours';
            const diff = this._parseDeadlineMs(deadlineIso) - Date.now();
            if (isNaN(diff)) return String(deadlineIso);
            if (diff <= 0) return 'Clôturé';
            const hrs = Math.floor(diff / 3600000);
            const mins = Math.floor((diff % 3600000) / 60000);
            if (hrs >= 48) {
                const days = Math.floor(hrs / 24);
                return `${days}j ${hrs % 24}h`;
            }
            return `${hrs}h ${String(mins).padStart(2, '0')}m`;
        },

        countdownClass(deadlineIso) {
            if (!deadlineIso) return 'text-slate-300';
            const diff = this._parseDeadlineMs(deadlineIso) - Date.now();
            if (isNaN(diff) || diff <= 0) return 'text-slate-500';
            if (diff < 48 * 3600000) return 'text-amber-300';
            return 'text-emerald-300';
        },

        isUrgent48h(deadlineIso) {
            if (!deadlineIso) return false;
            const diff = this._parseDeadlineMs(deadlineIso) - Date.now();
            return !isNaN(diff) && diff > 0 && diff < 48 * 3600000;
        },

        formatUrgencyLabel(deadlineIso) {
            const raw = String(this.formatCountdown(deadlineIso) || '').replace(/⏳/g, '').trim();
            return raw ? `Clôture dans ${raw}` : 'Clôture imminente';
        },

        isSyntheticDeadline(tender) {
            if (!tender || !tender.deadline_at) return false;
            const dlMs = this._parseDeadlineMs(tender.deadline_at);
            if (isNaN(dlMs)) return false;
            // Bulk-imported AO results carry placeholder deadlines in 2027-06..2029-12 or >180 days from publication.
            if (dlMs >= Date.UTC(2027, 5, 1)) return true;
            const pubMs = this._parseDeadlineMs(tender.published_at);
            if (!isNaN(pubMs) && (dlMs - pubMs) > (180 * 86400000)) return true;
            return false;
        },

        formatPublicationWindow(tender) {
            if (!tender) return '—';
            if (this.isSyntheticDeadline(tender)) return 'Date limite non publiée (archive)';
            const bizHrs = tender.dedicated_risk?.business_hours;
            if (typeof bizHrs === 'number' && !isNaN(bizHrs) && bizHrs > 0) {
                return `${Math.round(bizHrs)}h ouvrées`;
            }
            const pubMs = this._parseDeadlineMs(tender.published_at);
            const dlMs = this._parseDeadlineMs(tender.deadline_at);
            if (!isNaN(pubMs) && !isNaN(dlMs) && dlMs > pubMs) {
                const totHrs = Math.round((dlMs - pubMs) / 3600000);
                if (totHrs < 72) return `${totHrs}h calendaires`;
                return `${Math.round(totHrs / 24)} jours`;
            }
            return 'Voir avis officiel';
        },

        parseDecisionNote(tender) {
            if (!tender) return { chips: [], recommendation: '', technologies: [], vigilances: [], riskTag: null, riskScore: 0 };
            const raw = String(tender.llm_reasoning || '').trim();
            const isHybrid = raw.includes('Moteur Hybride Unifié');
            const chips = [];

            const covRate = tender.coverage_score ?? (raw.match(/Bordereau:\s*(\d+)%/i)?.[1]);
            if (covRate !== undefined && covRate !== null && covRate !== '') {
                chips.push({ label: tender.source_type === 'ao' ? 'Lots/Tech' : 'Bordereau', value: `${Math.round(Number(covRate))}%`, tone: 'emerald' });
            }

            const domainVal = tender.ai_matching?.primary_domain || (raw.match(/Domaine\s*:\s*([^.\n]+)/i)?.[1] || '').trim();
            if (domainVal) {
                chips.push({ label: 'Domaine', value: domainVal, tone: 'slate' });
            }

            const rlhfMatch = raw.match(/Modèle calibré par retours d'expérience\s*\(([^)]+)\)/i);
            if (rlhfMatch) {
                chips.push({ label: 'Calibrage', value: rlhfMatch[1].trim(), tone: 'cyan' });
            }
            const swipeMatch = raw.match(/Préférence Swipe\s*\(([^)]+)\)/i);
            if (swipeMatch) {
                chips.push({ label: 'Swipe', value: swipeMatch[1].trim(), tone: 'slate' });
            }
            const weightMatch = raw.match(/Pondération nature\s*\(([^)]+)\)/i);
            if (weightMatch) {
                chips.push({ label: 'Nature', value: weightMatch[1].trim(), tone: 'slate' });
            }

            let techs = Array.isArray(tender.ai_matching?.detected_technologies) ? [...tender.ai_matching.detected_technologies] : [];
            if (!techs.length) {
                const techStr = raw.match(/Technologies\s*:\s*([^.\n•]+)/i)?.[1];
                if (techStr && !/^standard$/i.test(techStr.trim())) {
                    techs = techStr.split(',').map((s) => s.trim()).filter(Boolean);
                }
            }

            const aiRec = String(tender.ai_matching?.strategic_recommendation || '').trim();
            const matchScoreNum = Number(tender.match_score ?? 0);
            const covNum = Number(covRate ?? 0);
            const iaRate = tender.ai_matching?.matching_rate ?? (raw.match(/IA:\s*(\d+)%/i)?.[1]);
            const iaNum = Number(iaRate ?? matchScoreNum);
            const isCascadePositive = !isHybrid && Boolean(raw) && (
                matchScoreNum >= 50 || tender.decision_verdict === 'GO' || covNum >= 50
            );
            const aiContradictsCascade = isCascadePositive && (
                iaNum < 45 || /hors cible|ignorer/i.test(aiRec)
            );
            let recommendation = aiContradictsCascade ? '' : aiRec;
            if (!recommendation && raw) {
                if (isHybrid) {
                    let body = raw
                        .replace(/^⚡\s*Moteur Hybride Unifié\s*\([^)]+\)\s*[—\-–]?\s*/i, '')
                        .replace(/Domaine\s*:\s*[^.]+\.\s*/i, '')
                        .replace(/Technologies\s*:\s*[^.]+\.\s*/i, '')
                        .split(/\s*•\s*(?:🧠|⚖️|🎯)/)[0]
                        .trim();
                    recommendation = body;
                } else {
                    recommendation = raw
                        .replace(/^[✅❌💡ℹ️⚡]+\s*/u, '')
                        .split(/\s*•\s*(?:🧠|⚖️|🎯)/)[0]
                        .trim();
                }
            }

            const seenVig = new Set();
            const vigilances = [];
            const pushVig = (text, tone = 'warning') => {
                const clean = String(text || '').replace(/^[⚠️ℹ️🚨]+\s*/u, '').trim();
                if (!clean) return;
                const key = clean.toLowerCase();
                if (seenVig.has(key)) return;
                seenVig.add(key);
                vigilances.push({ text: clean, tone });
            };

            // Rank legal/CPS/eliminatory blockers FIRST; demote generic catalog warnings below them
            const dr = tender.dedicated_risk;
            if (dr && Array.isArray(dr.reasons)) {
                dr.reasons.forEach((r) => pushVig(r, dr.score >= 55 ? 'danger' : 'warning'));
            }

            const cps = tender.xyz_evaluation?.cps_findings;
            const hasCpsBlockers = Boolean(cps && Array.isArray(cps.blocking_alerts) && cps.blocking_alerts.length > 0);
            if (hasCpsBlockers) {
                cps.blocking_alerts.forEach((al) => {
                    const txt = String(al || '');
                    if (tender.source_type === 'ao' && tender.ao_detail?.visite_obligatoire && /visite/i.test(txt)) {
                        return;
                    }
                    const tone = /OBLIGATOIRE|ÉLIMINATOIRE|Additif|Visite des lieux|Partenaire agréé|Qualification requise|Ordre \/ Certification|Échantillon/i.test(txt) ? 'danger' : 'warning';
                    pushVig(txt, tone);
                });
            }

            const deferredFlags = [];
            (tender.red_flags || []).forEach((flag) => {
                const txt = String(flag || '');
                // Skip <24h urgency flag if the sticky urgent deadline banner is already displayed
                if (this.isUrgent48h(tender.deadline_at) && /délai.*très court|clôture/i.test(txt)) {
                    return;
                }
                if (/articles?\s+hors\s+catalogue\s+standard/i.test(txt)) {
                    deferredFlags.push(txt);
                    return;
                }
                pushVig(txt, 'warning');
            });
            // Keep generic catalog warning only when list has room (and never ahead of CPS/legal blockers)
            deferredFlags.forEach((txt) => {
                if (!hasCpsBlockers || vigilances.length < 6) {
                    pushVig(txt, 'warning');
                }
            });

            return {
                chips,
                recommendation,
                technologies: [...new Set(techs)].slice(0, 6),
                vigilances: vigilances.slice(0, 8),
                riskTag: dr?.label || null,
                riskScore: Number(dr?.score || 0),
                unreadableFiles: Array.isArray(cps?.unreadable_files) ? cps.unreadable_files : [],
                filesAnalyzed: Array.isArray(cps?.files_analyzed) ? cps.files_analyzed : [],
            };
        },

        buyerSegmentSummary(tender, hint, similar) {
            const isAo = (tender?.source_type || 'bdc') === 'ao';
            const dom = tender?.dedicated_risk?.dominant_winner;
            const drScore = Number(tender?.dedicated_risk?.score || 0);
            const art91Line = hint?.matching_art91_line || null;
            const art91LabelHint = hint?.matching_art91_label || '';
            const seg = hint?.matching_ligne;
            const segLabelHint = hint?.matching_ligne_label || '';
            const activeSeg = isAo ? seg : (art91Line || (art91LabelHint ? null : seg));
            const capPct = activeSeg ? Number(activeSeg.exhaustion_pct || 0) : 0;
            const capLabel = activeSeg?.ligne_label
                || (art91LabelHint ? `${art91LabelHint} (0 BDC)` : (segLabelHint ? `${segLabelHint} (0 BDC)` : 'Segment non isolé'));
            const capExact = Boolean(activeSeg || art91LabelHint || segLabelHint);

            // Post-mortem Gate 3: Compare actual awarded winner against buyer's historical dominant incumbent.
            const outStatus = String(tender?.outcome?.status || '').toLowerCase();
            const rawWinner = String(tender?.outcome?.winner_name || '').trim();
            const isNamedWin = outStatus === 'attribue' && rawWinner && tender?.outcome?.is_named_winner !== false
                && !/voir\s+avis|infructueux|annul[ée]|sans\s+suite|non\s+pr[ée]cis[ée]|offre\s+retenue|moins[\s\-]disant|mieux[\s\-]disant/i.test(rawWinner);
            if (isNamedWin) {
                const _normCo = (s) => String(s || '')
                    .toLowerCase()
                    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
                    .replace(/\b(sarl|au|sa|sas|snc|ste|societe|ets|etablissement|maroc)\b/g, ' ')
                    .replace(/[^a-z0-9]+/g, ' ')
                    .trim();
                const aoConc = isAo ? hint?.ao_concentration : null;
                const incName = (dom && dom.name)
                    || (aoConc && Number(aoConc.top_winner_share_pct || 0) >= 35 ? aoConc.top_winner_name : '')
                    || (activeSeg && Number(activeSeg.top_winner_share_pct || 0) >= 35 ? activeSeg.top_winner_name : '');
                const incShare = (dom && dom.name)
                    ? Number(dom.share_pct || 0)
                    : Number((aoConc?.top_winner_share_pct ?? activeSeg?.top_winner_share_pct) || 0);
                if (incName) {
                    const nw = _normCo(rawWinner);
                    const ni = _normCo(incName);
                    const matched = Boolean(nw && ni && (nw === ni || nw.includes(ni) || ni.includes(nw)));
                    if (matched) {
                        return {
                            isAlert: true,
                            concTitle: `🔁 Titulaire confirmé (${incShare}%)`,
                            concSub: `${rawWinner} reconduit · voir historique →`,
                            capPct,
                            capLabel,
                            capExact,
                        };
                    }
                    if (incShare >= 50 || (dom && dom.name)) {
                        return {
                            isAlert: false,
                            concTitle: '⚡ Nouveau gagnant',
                            concSub: `${rawWinner} (vs ${incName} ${incShare}%) →`,
                            capPct,
                            capLabel,
                            capExact,
                        };
                    }
                }
                return {
                    isAlert: false,
                    concTitle: `🏆 ${rawWinner}`,
                    concSub: 'Ouvrir historique acheteur →',
                    capPct,
                    capLabel,
                    capExact,
                };
            }

            if (dom && dom.name) {
                return {
                    isAlert: true,
                    concTitle: `${dom.name} (${dom.share_pct}%)`,
                    concSub: `${dom.wins}/${dom.total} marchés attribués chez cet acheteur →`,
                    capPct,
                    capLabel,
                    capExact,
                };
            }
            if (isAo) {
                const aoConc = hint?.ao_concentration;
                const aoWinCount = Number(aoConc?.distinct_winners_count || 0);
                const aoTotal = Number(hint?.total_ao_count || 0);
                const simComps = Array.isArray(similar?.top_competitors) ? similar.top_competitors.length : 0;
                if (aoTotal > 0) {
                    const topShare = Number(aoConc?.top_winner_share_pct || 0);
                    const isConc = topShare >= 50 || drScore >= 35;
                    return {
                        isAlert: isConc,
                        concTitle: isConc
                            ? `${aoConc.top_winner_name || 'Concentré'} (${topShare}% AO)`
                            : `${aoWinCount} titulaire(s) AO (${aoTotal} AO)`,
                        concSub: simComps > 0 ? `${simComps} concurrent(s) similaire(s) identifié(s) →` : 'Cliquer pour historique AO acheteur →',
                        capPct: 0,
                        capLabel: 'Budget AO',
                        capExact: true,
                    };
                }
                return {
                    isAlert: simComps === 0 && drScore >= 35,
                    concTitle: simComps > 0 ? `${simComps} concurrent(s) similaire(s)` : 'Historique AO acheteur',
                    concSub: 'Ouvrir dossier acheteur & attributions →',
                    capPct: 0,
                    capLabel: 'Budget AO',
                    capExact: false,
                };
            }

            const globalWin = Number(hint?.overall_concentration?.distinct_winners_count || 0);
            if (activeSeg) {
                const segWin = Number(activeSeg.distinct_winners_count || 0);
                const topShare = Number(activeSeg.top_winner_share_pct || 0);
                const isConc = activeSeg.competition_verdict === 'monopoly' || activeSeg.competition_verdict === 'concentrated' || drScore >= 35;
                return {
                    isAlert: isConc,
                    concTitle: isConc
                        ? `Segment : ${activeSeg.top_winner_name || 'Concentré'} (${topShare}%)`
                        : `Segment : ${segWin} titulaire(s) (${activeSeg.bdc_count || 0} BDC)`,
                    concSub: `${activeSeg.ligne_label} · ${globalWin} tous secteurs →`,
                    capPct,
                    capLabel,
                    capExact: true,
                };
            }
            if (hint?.found) {
                const zeroHint = art91LabelHint || segLabelHint;
                return {
                    isAlert: drScore >= 35,
                    concTitle: zeroHint ? `0 BDC antérieur (${zeroHint})` : `Acheteur : ${globalWin} titulaire(s) global`,
                    concSub: `${hint.total_bdc_count || 0} BDC tous secteurs →`,
                    capPct: 0,
                    capLabel,
                    capExact,
                };
            }
            return {
                isAlert: false,
                concTitle: 'Aucune capture détectée',
                concSub: 'Cliquer pour voir historique acheteur →',
                capPct: 0,
                capLabel: 'Plafond annuel 500k DH',
                capExact: false,
            };
        },

        requirementGatesSummary(tender) {
            const note = this.parseDecisionNote(tender);
            const refs = Array.isArray(tender?.ao_detail?.references_requises) ? tender.ao_detail.references_requises : [];
            const unread = note.unreadableFiles || [];
            const analyzed = note.filesAnalyzed || [];
            const hasPendingAttachments = Boolean(tender?.attachment_available && !tender?.cached_zip_available && analyzed.length === 0 && unread.length === 0);

            if (note.vigilances.length > 0) {
                const dangerCount = note.vigilances.filter((v) => v.tone === 'danger').length;
                const cats = [];
                const joined = note.vigilances.map((v) => v.text).join(' ');
                if (/caution/i.test(joined)) cats.push('Caution');
                if (/cv|dipl[ôo]me|équipe|intervenant/i.test(joined)) cats.push('Équipe/CV');
                if (/note\s+m[ée]thodologique|planning\s+pr[ée]visionnel/i.test(joined)) cats.push('Pièces tech.');
                if (/double\s+d[ée]p[ôo]t|d[ée]p[ôo]t\s+physique|email|gmail/i.test(joined)) cats.push('Canal dépôt');
                if (/d[ée]lai/i.test(joined)) cats.push('Délai');
                if (/visite/i.test(joined)) cats.push('Visite');
                if (/additif/i.test(joined)) cats.push('Additif');
                if (!cats.length && /hors\s+catalogue/i.test(joined)) cats.push('Sourcing');
                const catSummary = cats.length ? cats.slice(0, 3).join(' · ') : 'Voir détail ci-dessous';
                return {
                    tone: (note.riskScore >= 55 || dangerCount > 0) ? 'danger' : 'warning',
                    title: `${note.vigilances.length} point(s) de vigilance`,
                    sub: catSummary + (unread.length ? ` (+${unread.length} scan non lu)` : ''),
                };
            }
            if (unread.length > 0) {
                return {
                    tone: 'warning',
                    title: `${unread.length} pièce(s) non lue(s) (scan)`,
                    sub: `${unread[0]} — vérification manuelle requise`,
                };
            }
            if (refs.length > 0) {
                return {
                    tone: 'warning',
                    title: `${refs.length} référence(s) requise(s)`,
                    sub: refs[0],
                };
            }
            if (hasPendingAttachments) {
                return {
                    tone: 'info',
                    title: 'Pièces RC / CPS non auditées',
                    sub: 'Cliquer Analyser pour scanner toutes les pièces',
                };
            }
            return {
                tone: 'ok',
                title: analyzed.length > 0 ? `${analyzed.length} pièce(s) auditée(s) · OK` : 'Aucun point bloquant détecté',
                sub: analyzed.length > 0 ? analyzed.slice(0, 2).join(', ') : 'Vérifier CPS / BPDE ci-dessous',
            };
        },

        formatShortDate(raw, includeTime = true) {
            if (!raw) return 'N/C';
            const ms = this._parseDeadlineMs(raw);
            if (isNaN(ms)) return String(raw);
            const d = new Date(ms);
            const datePart = d.toLocaleDateString('fr-FR', {
                day: '2-digit',
                month: 'short',
                year: 'numeric',
            });
            if (!includeTime) return datePart;
            const hh = String(d.getHours()).padStart(2, '0');
            const mm = String(d.getMinutes()).padStart(2, '0');
            return `${datePart} · ${hh}:${mm}`;
        },

        parseTechSpecs(raw) {
            if (!raw) return [];
            const normalized = String(raw)
                .replace(/\r\n?/g, '\n')
                .replace(/\s+[•●▪]\s+/g, '\n')
                .replace(/\s+-\s+(?=[A-ZÀ-ÿ0-9])/g, '\n')
                .replace(/;\s+(?=[A-ZÀ-ÿ0-9])/g, '\n');
            const lines = normalized
                .split('\n')
                .map((s) => s.replace(/^[\s\-•●▪]+/, '').trim())
                .filter(Boolean);
            return lines.map((line) => {
                const colonIdx = line.indexOf(':');
                if (colonIdx > 1 && colonIdx <= 34) {
                    const key = line.slice(0, colonIdx).trim();
                    const val = line.slice(colonIdx + 1).trim();
                    if (key && val && !/^https?$/i.test(key)) {
                        return { key, val, raw: line };
                    }
                }
                return { key: '', val: line, raw: line };
            });
        },

        copyDirectLink() {
            navigator.clipboard?.writeText(window.location.href).then(() => {
                Alpine.store('app').showToast('Lien direct copié !', 'success');
            }).catch(() => {});
        },

        // Secure Read-Only Share Modal State & Methods
        shareModalOpen: false,
        shareCreating: false,
        sharePreset: 'partner',
        lastCreatedShare: null,
        tenderShares: [],
        shareForm: {
            label: '',
            expires_hours: 168,
            include_analysis: true,
            include_documents: true,
            include_zip_download: false,
            pin: '',
        },

        applySharePreset(preset) {
            this.sharePreset = preset;
            if (preset === 'partner') {
                this.shareForm.include_analysis = true;
                this.shareForm.include_documents = true;
                this.shareForm.include_zip_download = false;
            } else if (preset === 'supplier') {
                this.shareForm.include_analysis = false;
                this.shareForm.include_documents = true;
                this.shareForm.include_zip_download = true;
            } else if (preset === 'executive') {
                this.shareForm.include_analysis = true;
                this.shareForm.include_documents = false;
                this.shareForm.include_zip_download = false;
            }
        },

        async openShareModal() {
            this.shareModalOpen = true;
            this.lastCreatedShare = null;
            await this.loadTenderShares();
        },

        async loadTenderShares() {
            const pid = this.tender?.portal_id;
            if (!pid) return;
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${pid}/shares`);
                if (res.ok) {
                    const data = await res.json();
                    this.tenderShares = Array.isArray(data?.shares) ? data.shares : [];
                }
            } catch (e) {}
        },

        async createShareLink() {
            const pid = this.tender?.portal_id;
            if (!pid || this.shareCreating) return;
            this.shareCreating = true;
            try {
                const userDef = Alpine.store('app')?.currentUser?.default_profile || 'all';
                const profile = (window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile(userDef) : (localStorage.getItem('bergag_selected_profile') || userDef)) || 'all';
                const res = await window.BergagAPI.post(`/api/tenders/${pid}/shares`, {
                    profile_name: profile,
                    label: this.shareForm.label || null,
                    expires_hours: Number(this.shareForm.expires_hours || 168),
                    include_analysis: !!this.shareForm.include_analysis,
                    include_documents: !!this.shareForm.include_documents,
                    include_zip_download: !!this.shareForm.include_zip_download,
                    pin: (this.shareForm.pin || '').trim() || null,
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.share_url) {
                    this.lastCreatedShare = data;
                    this.copyShareUrl(data.share_url);
                    await this.loadTenderShares();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur création lien de partage.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau partage.', 'error');
            } finally {
                this.shareCreating = false;
            }
        },

        async revokeShareLink(token) {
            if (!token) return;
            try {
                const res = await window.BergagAPI.delete(`/api/shares/${encodeURIComponent(token)}`);
                if (res.ok) {
                    Alpine.store('app').showToast('Lien révoqué.', 'info');
                    if (this.lastCreatedShare?.token === token) this.lastCreatedShare = null;
                    await this.loadTenderShares();
                }
            } catch (e) {}
        },

        copyShareUrl(url) {
            if (!url) return;
            navigator.clipboard?.writeText(url).then(() => {
                Alpine.store('app').showToast('Lien de partage copié !', 'success');
            }).catch(() => {});
        },

        async submitAlignmentVote(tenderId, isAligned) {
            if (!tenderId) return;
            const profile = localStorage.getItem('bergag_selected_profile')
                || Alpine.store('app')?.currentUser?.default_profile
                || 'special_ai_hybrid';
            try {
                const res = await window.BergagAPI.post('/api/feed/feedback', {
                    portal_id: Number(tenderId),
                    profile_name: profile,
                    is_aligned: !!isAligned,
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    this.alignmentFeedbackState = isAligned ? 'aligned' : 'misaligned';
                    if (this.tender) {
                        this.tender.alignment_feedback = this.alignmentFeedbackState;
                        if (typeof data.new_score === 'number') this.tender.match_score = data.new_score;
                        if (data.new_verdict) this.tender.decision_verdict = data.new_verdict;
                    }
                    Alpine.store('app').showToast(
                        isAligned ? 'Pertinent confirmé (+15% IA)' : 'Signalé hors profil',
                        isAligned ? 'success' : 'info'
                    );
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Connexion requise pour voter.', 'warning');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async setAction(action) {
            const pid = this.tender?.portal_id || this.portalId;
            if (!pid) return;
            try {
                const payload = {
                    profile_id: window.BergagAPI?.getActiveProfile ? (window.BergagAPI.getActiveProfile('') || null) : null,
                    tender_id: Number(pid),
                    action,
                };
                if (action === 'bidded' && Number(this.calculatedQuoteTtc || 0) > 0) {
                    payload.bid_amount_mad = Math.round(Number(this.calculatedQuoteTtc) * 100) / 100;
                }
                const res = await window.BergagAPI.post('/api/actions', payload);
                if (res.ok) {
                    this.pipelineAction = action;
                    if (this.tender) this.tender.pipeline_action = action;
                    if (payload.bid_amount_mad && this.tender) {
                        if (!this.tender.outcome) this.tender.outcome = { status: 'open' };
                        this.tender.outcome.bid_amount_mad = payload.bid_amount_mad;
                        this.bidAmountInput = payload.bid_amount_mad;
                        if (this.tender.outcome.awarded_amount_ttc) {
                            this.tender.outcome.bid_delta_mad = Math.round(payload.bid_amount_mad - Number(this.tender.outcome.awarded_amount_ttc));
                        }
                    }
                    const labels = {
                        rejected: 'Dossier classé No-Go.',
                        shortlisted: 'Ajouté aux dossiers À étudier.',
                        in_preparation: 'En préparation — passez à « Préparer Offre » pour chiffrer & exporter.',
                        bidded: 'Offre marquée comme soumise.',
                    };
                    Alpine.store('app').showToast(labels[action] || `Statut mis à jour : ${action}`, action === 'rejected' ? 'info' : 'success');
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

        async recordPostMortemBid() {
            const pid = this.tender?.portal_id || this.portalId;
            const bidVal = Math.round(Number(this.bidAmountInput || 0) * 100) / 100;
            if (!pid || !bidVal || bidVal <= 0) {
                Alpine.store('app').showToast('Saisissez un montant TTC valide (> 0 DH).', 'warning');
                return;
            }
            this.bidAmountSaving = true;
            try {
                const actionToSave = (this.pipelineAction && this.pipelineAction !== 'rejected') ? this.pipelineAction : 'bidded';
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: window.BergagAPI?.getActiveProfile ? (window.BergagAPI.getActiveProfile('') || null) : null,
                    tender_id: Number(pid),
                    action: actionToSave,
                    bid_amount_mad: bidVal,
                });
                if (res.ok) {
                    this.pipelineAction = actionToSave;
                    if (this.tender) {
                        this.tender.pipeline_action = actionToSave;
                        if (!this.tender.outcome) this.tender.outcome = { status: this.isClosedTender ? 'awaiting_result' : 'open' };
                        this.tender.outcome.bid_amount_mad = bidVal;
                        if (this.tender.outcome.awarded_amount_ttc) {
                            this.tender.outcome.bid_delta_mad = Math.round(bidVal - Number(this.tender.outcome.awarded_amount_ttc));
                        }
                    }
                    this.editPostMortemBidOpen = false;
                    Alpine.store('app').showToast('Votre offre soumise a été enregistrée pour le comparatif.', 'success');
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Connexion requise pour enregistrer votre offre.', 'warning');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.bidAmountSaving = false;
            }
        },

        async fetchBuyerArt91Hint(buyerName) {
            if (!buyerName) return;
            try {
                const params = new URLSearchParams();
                if (this.tender?.title) params.set('title_hint', this.tender.title);
                if (this.tender?.prestation_type) params.set('prestation_type', this.tender.prestation_type);
                if (this.tender?.main_category) params.set('main_category', this.tender.main_category);
                const qs = params.toString() ? `?${params.toString()}` : '';
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(buyerName)}${qs}`);
                if (res.ok) {
                    const data = await res.json();
                    if (data && data.found) this.buyerArt91Hint = data;
                }
            } catch (e) {}
        },

        async openBuyerDossier(buyerName, yearOverride = undefined, fromHistory = false, focusLigneLabel = null) {
            if (!buyerName) return;
            this.competitorDossierOpen = false;
            this.awardDetailOpen = false;
            this.buyerDossierOpen = true;
            this.buyerDossierLoading = true;
            this.buyerDossierExpandedLine = 0;
            if (yearOverride !== undefined) this.buyerDossierYear = yearOverride;
            const yr = this.buyerDossierYear;
            if (!fromHistory) this._pushDossierHistory('buyer', buyerName, yr);
            const yrParam = (yr !== null && yr !== undefined && yr !== '') ? Number(yr) : 0;
            this._emitModalRadarContext(`/radar/acheteur/${encodeURIComponent(buyerName)}?b_year=${encodeURIComponent(Number.isFinite(yrParam) ? yrParam : 0)}`);
            const qs = (yr !== null && yr !== undefined) ? `?year=${encodeURIComponent(yr)}` : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(buyerName)}${qs}`);
                if (res.ok) {
                    this.buyerDossier = await res.json();
                    if (focusLigneLabel && Array.isArray(this.buyerDossier?.lignes_budgetaires)) {
                        const matchIdx = this.buyerDossier.lignes_budgetaires.findIndex(
                            lg => lg.ligne_label === focusLigneLabel
                        );
                        if (matchIdx >= 0) {
                            this.buyerDossierExpandedLine = matchIdx;
                        }
                    }
                } else {
                    this.buyerDossier = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [] };
                }
            } catch (e) {
                this.buyerDossier = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [] };
            } finally {
                this.buyerDossierLoading = false;
            }
        },

        async openCompetitorDossier(winnerName, yearOverride = undefined, fromHistory = false) {
            if (!winnerName) return;
            this.buyerDossierOpen = false;
            this.awardDetailOpen = false;
            this.competitorDossierOpen = true;
            this.competitorDossierLoading = true;
            this.competitorDossierSourceFilter = 'all';
            this.competitorDossierTab = 'wins';
            if (yearOverride !== undefined) this.competitorDossierYear = yearOverride;
            const yr = this.competitorDossierYear;
            if (!fromHistory) this._pushDossierHistory('competitor', winnerName, yr);
            const compCtx = `/radar/concurrent/${encodeURIComponent(winnerName)}` + (yr ? `?c_year=${encodeURIComponent(yr)}` : '');
            this._emitModalRadarContext(compCtx);
            const qs = yr ? `?year=${encodeURIComponent(yr)}` : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/competitors/${encodeURIComponent(winnerName)}${qs}`);
                if (res.ok) {
                    this.competitorDossier = await res.json();
                } else {
                    this.competitorDossier = { winner_name: winnerName, found: false, recent_wins: [], years_available: [] };
                }
            } catch (e) {
                this.competitorDossier = { winner_name: winnerName, found: false, recent_wins: [], years_available: [] };
            } finally {
                this.competitorDossierLoading = false;
            }
        },

        async openClosedAwardPopup(item, fromHistory = false) {
            if (!item) return;
            this.buyerDossierOpen = false;
            this.competitorDossierOpen = false;
            this.awardDetailOpen = true;
            this.awardDetailLoading = true;
            this.awardDetailData = null;

            const label = item.reference || item.title || 'Avis clôturé';
            if (!fromHistory) this._pushDossierHistory('award', label, null, item);

            try {
                let merged = {
                    ...item,
                    buyer_name: item.buyer_name || item.buyer || '',
                    is_closed_award: true,
                    line_items: [],
                };

                let tid = item.tender_id;
                if (item.award_id) {
                    const awRes = await window.BergagAPI.get(`/api/analytics/awards/${encodeURIComponent(item.award_id)}`);
                    if (awRes.ok) {
                        const awPayload = await awRes.json();
                        if (awPayload.award) {
                            merged = { ...merged, ...awPayload.award };
                        }
                        if (!tid && awPayload.tender_id) {
                            tid = awPayload.tender_id;
                        }
                    }
                }

                if (tid) {
                    const profile = localStorage.getItem('bergag_selected_profile') || 'special_ai_hybrid';
                    const tRes = await window.BergagAPI.get(`/api/tenders/${tid}?profile_name=${encodeURIComponent(profile)}`);
                    if (tRes.ok) {
                        const tData = await tRes.json();
                        merged = {
                            ...tData,
                            ...merged,
                            portal_id: tData.portal_id,
                            line_items: tData.line_items || [],
                            attachment_available: tData.attachment_available || tData.cached_zip_available,
                            portal_url: tData.portal_url,
                        };
                    }
                }

                this.awardDetailData = merged;
            } catch (e) {
                this.awardDetailData = { ...item, buyer_name: item.buyer_name || item.buyer || '', is_closed_award: true };
            } finally {
                this.awardDetailLoading = false;
            }
        },

        async loadAoBrief(portalId) {
            this.aoPromptText = '';
            this.aoPromptMeta = null;
            this.aoPromptShowPreview = false;
            this.aoBriefDecision = '';
            this.aoBriefSummary = '';
            this.aoBriefUpdatedAt = null;
            this.aoBriefEditMode = true;
            this.aoPromptMaxChars = this.tender?.source_type === 'ao' ? 60000 : 32000;
            this.aiProposals = null;
            this.aiValidationHistory = null;
            this.aiValidationOpen = false;
            if (!portalId) return;

            // Restore previously generated prompt from localStorage if still fresh (< 7 days)
            try {
                const cachedRaw = window.BergagAPI?.getTenantItem
                    ? window.BergagAPI.getTenantItem(`bergag_prompt_cache_v1_${portalId}`)
                    : localStorage.getItem(`bergag_prompt_cache_v1_${portalId}`);
                if (cachedRaw) {
                    const cached = JSON.parse(cachedRaw);
                    if (cached && cached.prompt && (Date.now() - (cached.generatedAt || 0)) < 7 * 86400 * 1000) {
                        this.aoPromptText = cached.prompt;
                        this.aoPromptMeta = cached.meta || { char_count: cached.prompt.length };
                    }
                }
            } catch (e) {}

            try {
                const res = await window.BergagAPI.get(`/api/tenders/${portalId}/ai-brief`);
                if (res.ok) {
                    const data = await res.json();
                    this.aoBriefDecision = data.decision || '';
                    this.aoBriefSummary = data.summary || '';
                    this.aoBriefUpdatedAt = data.updated_at || null;
                    this.aoBriefEditMode = !this.aoBriefSummary;
                    if (Array.isArray(data.updated_references) && this.tender?.ao_detail) {
                    this.tender.ao_detail.references_requises = data.updated_references;
                }
                this.aiValidationHistory = data.validation_history || null;
                    this.aiProposals = data.proposals || null;
                    if (this.aiProposals?.has_proposals) {
                        this._initAiProposalDraft(this.aiProposals);
                    }
                }
            } catch (e) {}
        },

        _initAiProposalDraft(proposals) {
            if (!proposals) return;
            const lc = proposals.line_costs || {};
            const lg = proposals.logistics || {};
            const mg = proposals.margin || {};
            const st = proposals.study || null;
            const refsProp = proposals.references_requises || {};
            this.aiDraft = {
                apply_line_costs: Boolean(lc.available && lc.changed),
                line_rows: (lc.rows || []).map((r) => ({ ...r, enabled: true })),
                apply_logistics: Boolean(lg.available && lg.changed),
                logistics_mad: Number(lg.proposed_mad ?? lg.current_mad ?? 1500),
                external_charges: Array.isArray(lg.external_charges) ? lg.external_charges.map((c) => ({ ...c })) : [],
                apply_margin: Boolean(mg.available && mg.changed),
                target_margin_pct: Number(mg.proposed_pct ?? mg.current_pct ?? 25),
                apply_study: Boolean(st),
                study: st ? { ...st, why_reasons: [...(st.why_reasons || [])] } : null,
                apply_references: Boolean(refsProp.available && refsProp.changed),
                references_requises: Array.isArray(refsProp.proposed) ? [...refsProp.proposed] : [],
                apply_checklist: Array.isArray(proposals.checklist_items) && proposals.checklist_items.length > 0,
                checklist_rows: (proposals.checklist_items || []).map((txt) => ({ label: txt, checked: true })),
                apply_sourcing: Array.isArray(proposals.sourcing_items) && proposals.sourcing_items.length > 0,
                sourcing_rows: (proposals.sourcing_items || []).map((s) => ({ ...s, checked: true })),
            };
        },

        openAiValidationModal() {
            if (!this.aiProposals?.has_proposals) {
                Alpine.store('app').showToast('Enregistrez d\'abord une synthèse IA contenant des recommandations chiffrées.', 'info');
                return;
            }
            if (!this.aiDraft || (!this.aiDraft.line_rows?.length && !this.aiDraft.study && !this.aiDraft.checklist_rows?.length)) {
                this._initAiProposalDraft(this.aiProposals);
            }
            this.aiValidationOpen = true;
        },

        triageAiProposals(mode = 'all') {
            const d = this.aiDraft;
            if (!d) return;
            const p = this.aiProposals || {};
            if (mode === 'all') {
                d.apply_line_costs = Boolean(p.line_costs?.available);
                d.apply_logistics = Boolean(p.logistics?.available);
                d.apply_margin = Boolean(p.margin?.available);
                d.apply_study = Boolean(d.study);
                d.apply_references = Boolean(p.references_requises?.available);
                d.apply_checklist = d.checklist_rows.length > 0;
                d.apply_sourcing = d.sourcing_rows.length > 0;
                d.checklist_rows.forEach((r) => { r.checked = true; });
                d.sourcing_rows.forEach((r) => { r.checked = true; });
            } else if (mode === 'pricing') {
                d.apply_line_costs = Boolean(p.line_costs?.available);
                d.apply_logistics = Boolean(p.logistics?.available);
                d.apply_margin = Boolean(p.margin?.available);
                d.apply_study = false;
                d.apply_references = false;
                d.apply_checklist = false;
                d.apply_sourcing = false;
            } else {
                d.apply_line_costs = false;
                d.apply_logistics = false;
                d.apply_margin = false;
                d.apply_study = false;
                d.apply_references = false;
                d.apply_checklist = false;
                d.apply_sourcing = false;
            }
        },

        selectedAiProposalCount() {
            const d = this.aiDraft;
            if (!d) return 0;
            let n = 0;
            if (d.apply_line_costs && d.line_rows.length) n += 1;
            if (d.apply_logistics) n += 1;
            if (d.apply_margin) n += 1;
            if (d.apply_study && d.study) n += 1;
            if (d.apply_references) n += 1;
            if (d.apply_checklist && d.checklist_rows.some((r) => r.checked)) n += 1;
            if (d.apply_sourcing && d.sourcing_rows.some((r) => r.checked)) n += 1;
            return n;
        },

        recalcExternalChargesTotal() {
            const d = this.aiDraft;
            if (!d || !Array.isArray(d.external_charges) || !d.external_charges.length) return;
            d.logistics_mad = Math.round(
                d.external_charges.reduce((sum, c) => sum + Math.max(0, Number(c.amount_ht || 0)), 0) * 100
            ) / 100;
        },

        aiLiveQuotePreview() {
            const d = this.aiDraft || {};
            const pLines = this.pricingLines || [];
            let matHt = 0;
            if (d.apply_line_costs && d.line_rows?.length) {
                const mapByKey = {};
                d.line_rows.forEach((r) => { mapByKey[String(r.key)] = Number(r.proposed_unit_ht || 0); });
                if (pLines.length) {
                    pLines.forEach((ln, idx) => {
                        const k = String(ln.item_order || (idx + 1));
                        const unit = (k in mapByKey) ? mapByKey[k] : Number(ln.unit_cost_ht || 0);
                        matHt += unit * Number(ln.quantity || 1);
                    });
                } else {
                    d.line_rows.forEach((r) => { matHt += Number(r.proposed_unit_ht || 0) * Number(r.quantity || 1); });
                }
            } else {
                matHt = Number(this.baseCostHt || this.pricing?.base_cost_ht || 0);
            }
            const logHt = d.apply_logistics ? Number(d.logistics_mad || 0) : Number(this.logisticsCostMad ?? this.pricing?.logistics_cost_mad ?? 1500);
            const marginPct = d.apply_margin ? Number(d.target_margin_pct ?? 25) : Number(this.targetMarginPct ?? this.pricing?.target_margin_pct ?? 25);
            const tvaPct = Number(this.tvaRate ?? 20);
            const costHt = matHt + logHt;
            const totalHt = costHt * (1 + marginPct / 100);
            const totalTtc = totalHt * (1 + tvaPct / 100);
            const capLine = this.buyerArt91Hint?.matching_art91_line
                || (this.buyerArt91Hint?.matching_art91_label ? null : this.buyerArt91Hint?.matching_ligne);
            const segRem = Number(capLine?.remaining_mad ?? 500000);
            const segLabel = capLine?.ligne_label || this.buyerArt91Hint?.matching_art91_label || '';
            const isBdc = (this.tender?.source_type || 'bdc') !== 'ao';
            const within500k = totalTtc <= 500000;
            const withinSeg = !capLine || totalTtc <= segRem;
            let art91Msg = '≤ 500k';
            if (isBdc) {
                if (!within500k) {
                    art91Msg = '> Plafond 500 000 DH';
                } else if (!withinSeg) {
                    art91Msg = `> Reste ${segLabel || 'ligne'} (${Math.round(segRem).toLocaleString('fr-FR')} DH)`;
                } else if (capLine) {
                    art91Msg = `≤ Reste ${Math.round(segRem).toLocaleString('fr-FR')} DH`;
                }
            }
            return {
                costHt: Math.round(costHt),
                totalHt: Math.round(totalHt),
                totalTtc: Math.round(totalTtc),
                marginPct: Math.round(marginPct * 10) / 10,
                art91Ok: !isBdc || (within500k && withinSeg),
                art91Msg,
                segRem: Math.round(segRem),
            };
        },

        async generateAoPrompt() {
            const portalId = this.tender?.portal_id;
            if (!portalId) return;
            this.aoPromptLoading = true;
            try {
                const activeProfile = Alpine.store('app')?.currentUser?.default_profile || '';
                const params = new URLSearchParams({
                    max_chars: String(this.aoPromptMaxChars || (this.tender?.source_type === 'ao' ? 60000 : 32000)),
                    include_radar: String(!!this.aoPromptIncludeRadar),
                    target_margin_pct: String(this.targetMarginPct ?? 25),
                    tjm_mad: '1500',
                });
                if (activeProfile) params.set('profile_name', activeProfile);
                const res = await window.BergagAPI.get(`/api/tenders/${portalId}/ai-prompt?${params.toString()}`);
                const data = await res.json();
                if (res.ok) {
                    this.aoPromptText = data.prompt || '';
                    this.aoPromptMeta = data;
                    this.aoPromptShowPreview = true;
                    try {
                        const cacheVal = JSON.stringify({
                            prompt: this.aoPromptText,
                            meta: data,
                            generatedAt: Date.now(),
                        });
                        if (window.BergagAPI?.setTenantItem) {
                            window.BergagAPI.setTenantItem(`bergag_prompt_cache_v1_${portalId}`, cacheVal);
                        } else {
                            localStorage.setItem(`bergag_prompt_cache_v1_${portalId}`, cacheVal);
                        }
                    } catch (e) {}
                    const cpsBadge = data.cps_included ? ' · CPS inclus' : (data.has_zip ? ' · PJ incluses' : ' · Sans PJ');
                    const copied = await this._copyPromptText(this.aoPromptText);
                    if (copied) {
                        Alpine.store('app').showToast(`Trame générée et copiée (${(data.char_count || 0).toLocaleString()} car.${cpsBadge}) — prête à coller dans votre IA !`, 'success');
                    } else {
                        Alpine.store('app').showToast(`Trame générée (${(data.char_count || 0).toLocaleString()} car.${cpsBadge}) — cliquez sur Copier.`, 'success');
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur préparation de la trame.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau préparation trame.', 'error');
            } finally {
                this.aoPromptLoading = false;
            }
        },

        async _copyPromptText(text) {
            if (!text) return false;
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(text);
                    return true;
                }
            } catch (e) {}
            try {
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.setAttribute('readonly', '');
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.select();
                const ok = document.execCommand('copy');
                ta.remove();
                return !!ok;
            } catch (e) {
                return false;
            }
        },

        async fetchAiAutoStatus() {
            const portalId = this.tender?.portal_id;
            if (!portalId || !window.BergagAPI?.get) return null;
            this.aiAutoLoading = true;
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${portalId}/ai-auto/status`);
                if (res && res.ok) {
                    const data = await res.json();
                    this.aiAutoStatus = data;
                    return data;
                }
            } catch (e) {
            } finally {
                this.aiAutoLoading = false;
            }
            return null;
        },

        _stopRunWatchers() {
            if (this._runEventSource) {
                try { this._runEventSource.close(); } catch (e) {}
                this._runEventSource = null;
            }
            if (this._runPollTimer) {
                clearTimeout(this._runPollTimer);
                this._runPollTimer = null;
            }
            if (this._runVisibilityHandler) {
                document.removeEventListener('visibilitychange', this._runVisibilityHandler);
                this._runVisibilityHandler = null;
            }
        },

        async fetchRunSnapshot(portalId, runId) {
            const pid = portalId || this.tender?.portal_id;
            const rid = runId || this.activeRunId;
            if (!pid || !rid) return null;
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${pid}/ai-auto/runs/${rid}`);
                if (res.ok) {
                    const snap = await res.json();
                    this.activeRunSnapshot = snap;
                    return snap;
                }
            } catch (e) {}
            return null;
        },

        watchServerRun(portalId, runId) {
            this._stopRunWatchers();
            this.activeRunId = runId;
            const terminal = new Set(['ok', 'incomplete', 'error', 'cancelled', 'stopped']);

            return new Promise((resolve) => {
                let settled = false;
                const finish = (snap) => {
                    if (settled) return;
                    settled = true;
                    this._stopRunWatchers();
                    resolve(Boolean(snap && snap.status === 'ok'));
                };

                const applySnap = (snap) => {
                    if (!snap) return;
                    if (!this.activeRunSnapshot || Number(snap.seq || 0) >= Number(this.activeRunSnapshot.seq || 0)) {
                        this.activeRunSnapshot = snap;
                    }
                    if (terminal.has(snap.status)) {
                        finish(snap);
                    }
                };

                // Refetch snapshot immediately whenever the user unlocks phone / returns to tab
                this._runVisibilityHandler = async () => {
                    if (document.visibilityState === 'visible' && !settled) {
                        applySnap(await this.fetchRunSnapshot(portalId, runId));
                    }
                };
                document.addEventListener('visibilitychange', this._runVisibilityHandler);

                const startPolling = () => {
                    if (settled || this._runPollTimer) return;
                    const tick = async () => {
                        if (settled) return;
                        applySnap(await this.fetchRunSnapshot(portalId, runId));
                        if (!settled) {
                            this._runPollTimer = setTimeout(tick, 2500);
                        }
                    };
                    this._runPollTimer = setTimeout(tick, 1000);
                };

                if (typeof EventSource !== 'undefined') {
                    try {
                        const es = new EventSource(`/api/tenders/${portalId}/ai-auto/runs/${runId}/events`);
                        this._runEventSource = es;
                        es.onmessage = (ev) => {
                            try { applySnap(JSON.parse(ev.data)); } catch (e) {}
                        };
                        es.onerror = () => {
                            try { es.close(); } catch (e) {}
                            if (this._runEventSource === es) this._runEventSource = null;
                            startPolling();
                        };
                    } catch (e) {
                        startPolling();
                    }
                } else {
                    startPolling();
                }
            });
        },

        async resumeServerRun() {
            const pid = this.tender?.portal_id;
            const rid = this.activeRunId;
            if (!pid || !rid || this.aiAutoRunning) return false;
            this.aiAutoRunning = true;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${pid}/ai-auto/runs/${rid}/resume`, {});
                const data = await res.json().catch(() => ({}));
                if (data.snapshot) this.activeRunSnapshot = data.snapshot;
                if (res.status === 202 || data.status === 'queued' || data.status === 'running') {
                    const ok = await this.watchServerRun(pid, rid);
                    if (ok) window.location.href = `/dossier/${pid}/analyse`;
                    return ok;
                }
                return data.status === 'ok';
            } finally {
                this.aiAutoRunning = false;
            }
        },

        async cancelServerRun() {
            const pid = this.tender?.portal_id;
            const rid = this.activeRunId;
            if (!pid || !rid) return null;
            const res = await window.BergagAPI.post(`/api/tenders/${pid}/ai-auto/runs/${rid}/cancel`, {});
            if (res.ok) {
                const snap = await res.json().catch(() => null);
                if (snap) this.activeRunSnapshot = snap;
                this._stopRunWatchers();
                this.aiAutoRunning = false;
                return snap;
            }
            return null;
        },

        async runAutoAnalysis() {
            const portalId = this.tender?.portal_id;
            if (!portalId || this.aiAutoRunning) return false;
            this.aiAutoRunning = true;
            this.aiAutoPhase = 'Vérification des règles, des prix et des documents obligatoires…';
            this.analysisWizardEchoWarning = false;
            this.analysisWizardNoProposalsNotice = false;
            try {
                const activeProfile = Alpine.store('app')?.currentUser?.default_profile || '';
                const res = await window.BergagAPI.post(`/api/tenders/${portalId}/ai-auto/run`, {
                    profile_name: activeProfile || null,
                    target_margin_pct: Number(this.targetMarginPct ?? 25),
                    engine_version: 'v3',
                    async_mode: true,
                });
                const data = await res.json().catch(() => ({}));
                if (data?.quota && this.aiAutoStatus) {
                    this.aiAutoStatus = { ...this.aiAutoStatus, ...data.quota };
                }
                // Phase 2/3: hand straight off to /dossier/{id}/analyse (one screen, one bar — no modal wait!)
                if ((res.status === 202 || data.async) && data.run_id) {
                    this.activeRunId = data.run_id;
                    if (data.snapshot) this.activeRunSnapshot = data.snapshot;
                    this.analysisWizardOpen = false;
                    this.aiValidationOpen = false;
                    window.location.href = `/dossier/${portalId}/analyse?run_id=${encodeURIComponent(data.run_id)}`;
                    return true;
                }
                if (res.ok && data.success) {
                    this.aoBriefDecision = data.decision || this.aoBriefDecision;
                    this.aoBriefSummary = data.summary || this.aoBriefSummary;
                    this.aoBriefUpdatedAt = data.updated_at || new Date().toISOString();
                    this.aoBriefEditMode = false;
                    this.aiValidationHistory = data.validation_history || this.aiValidationHistory;
                    this.aiProposals = data.proposals || null;
                    if (this.aiAutoStatus) {
                        this.aiAutoStatus = {
                            ...this.aiAutoStatus,
                            cached_result_available: true,
                            cached_model: data.model || this.aiAutoStatus.cached_model,
                            available: true,
                        };
                    }
                    // Auto-check & apply all extracted proposals before redirecting to the dedicated analysis page
                    if (this.aiProposals?.has_proposals) {
                        this.aiAutoPhase = 'Application automatique des chiffres & sections détectés…';
                        this._initAiProposalDraft(this.aiProposals);
                        if (typeof this.triageAiProposals === 'function') {
                            this.triageAiProposals('all');
                        }
                        try {
                            await this.applyAiProposals();
                        } catch (applyErr) {
                            console.warn('[AutoAnalysis] auto-apply skipped:', applyErr);
                        }
                    }
                    this.analysisWizardOpen = false;
                    this.aiValidationOpen = false;
                    Alpine.store('app')?.showToast?.(
                        data.cache_hit
                            ? 'Analyse en cache chargée — ouverture du rapport complet…'
                            : 'Analyse terminée — ouverture du rapport complet…',
                        'success'
                    );
                    window.location.href = `/dossier/${portalId}/analyse`;
                    return true;
                }
                // Automatic fallback to manual copy/paste prompt mode (admin only)
                const msg = data.detail || 'L’analyse automatique a échoué.';
                Alpine.store('app')?.showToast?.(msg, 'warning');
                if (data.reason === 'quota' || data.reason === 'disabled' || data.reason === 'no_key' || data.reason === 'spend_cap') {
                    if (this.aiAutoStatus) {
                        this.aiAutoStatus = { ...this.aiAutoStatus, available: false, reason: data.reason };
                    }
                }
                const isAdmin = Alpine.store('app')?.currentUser?.role === 'admin';
                if (isAdmin && !this.aoPromptText) {
                    await this.generateAoPrompt();
                }
                return false;
            } catch (e) {
                Alpine.store('app')?.showToast?.('Erreur réseau — analyse interrompue (quota non débité).', 'error');
                const isAdmin = Alpine.store('app')?.currentUser?.role === 'admin';
                if (isAdmin && !this.aoPromptText) {
                    await this.generateAoPrompt();
                }
                return false;
            } finally {
                this.aiAutoRunning = false;
                this.aiAutoPhase = '';
            }
        },

        openAnalysisWizard(step = 1) {
            this.analysisWizardEchoWarning = false;
            this.analysisWizardNoProposalsNotice = false;
            this.analysisWizardStep = [1, 2, 3, 4].includes(Number(step)) ? Number(step) : 1;
            this.analysisWizardOpen = true;
            this.fetchAiAutoStatus();
            if (this.analysisWizardStep === 3 && this.$nextTick) {
                this.$nextTick(() => {
                    try { this.$refs?.wizardBriefTextarea?.focus(); } catch (e) {}
                });
            }
        },

        closeAnalysisWizard() {
            this.analysisWizardOpen = false;
        },

        async copyPromptAndAdvance() {
            if (!this.aoPromptText) return;
            const copied = await this._copyPromptText(this.aoPromptText);
            if (copied) {
                Alpine.store('app').showToast('Trame copiée ! Collez-la dans votre IA puis collez sa réponse ici.', 'success');
            } else {
                Alpine.store('app').showToast('Copie auto bloquée — passage à l’étape 3.', 'warning');
            }
            setTimeout(() => {
                this.analysisWizardEchoWarning = false;
                this.analysisWizardNoProposalsNotice = false;
                this.analysisWizardStep = 3;
                if (this.$nextTick) {
                    this.$nextTick(() => {
                        try { this.$refs?.wizardBriefTextarea?.focus(); } catch (e) {}
                    });
                }
            }, 250);
        },

        async copyAoPrompt() {
            if (!this.aoPromptText) return;
            const copied = await this._copyPromptText(this.aoPromptText);
            if (copied) {
                Alpine.store('app').showToast('Trame copiée ! Collez-la dans votre IA.', 'success');
            } else {
                Alpine.store('app').showToast('Utilisez l’aperçu pour copier.', 'warning');
            }
        },

        async saveAoBrief() {
            const portalId = this.tender?.portal_id;
            if (!portalId) return;
            this.aoBriefSaving = true;
            this.analysisWizardEchoWarning = false;
            this.analysisWizardNoProposalsNotice = false;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${portalId}/ai-brief`, {
                    decision: this.aoBriefDecision,
                    summary: this.aoBriefSummary,
                });
                const data = await res.json();
                if (res.ok) {
                    this.aoBriefUpdatedAt = data.updated_at || new Date().toISOString();
                    if (this.aoBriefSummary) this.aoBriefEditMode = false;
                    this.aiValidationHistory = data.validation_history || this.aiValidationHistory;
                    this.aiProposals = data.proposals || null;
                    if (this.aiProposals?.is_prompt_echo) {
                        this.analysisWizardEchoWarning = true;
                        Alpine.store('app').showToast('Vous avez collé le prompt modèle. Collez plutôt la réponse générée par votre IA.', 'warning');
                    } else if (this.aiProposals?.has_proposals) {
                        this._initAiProposalDraft(this.aiProposals);
                        if (!this.aoBriefDecision && this.aiProposals.detected_verdict) {
                            this.aoBriefDecision = this.aiProposals.detected_verdict === 'GO' ? 'GO' : (this.aiProposals.detected_verdict === 'NO-GO' ? 'NO-GO' : 'STUDY');
                        }
                        if (this.analysisWizardOpen) {
                            this.analysisWizardStep = 4;
                        } else {
                            this.aiValidationOpen = true;
                        }
                        Alpine.store('app').showToast('Synthèse enregistrée — validez les chiffres proposés !', 'success');
                    } else {
                        if (this.analysisWizardOpen) {
                            this.analysisWizardNoProposalsNotice = true;
                        }
                        Alpine.store('app').showToast('Synthèse enregistrée !', 'success');
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sauvegarde synthèse.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau sauvegarde.', 'error');
            } finally {
                this.aoBriefSaving = false;
            }
        },

        async applyAiProposals() {
            const portalId = this.tender?.portal_id;
            if (!portalId || !this.aiDraft) return;
            const d = this.aiDraft;
            const lineCosts = {};
            const lineBreakdowns = {};
            if (d.apply_line_costs) {
                (d.line_rows || []).forEach((r) => {
                    const val = Number(r.proposed_unit_ht);
                    if (!Number.isNaN(val) && val >= 0) lineCosts[String(r.key)] = val;
                    if (Array.isArray(r.breakdown) && r.breakdown.length > 0) {
                        lineBreakdowns[String(r.key)] = r.breakdown;
                    }
                });
            }
            const reqBody = {
                apply_line_costs: Boolean(d.apply_line_costs && Object.keys(lineCosts).length > 0),
                line_costs_ht: lineCosts,
                line_breakdowns: Object.keys(lineBreakdowns).length > 0 ? lineBreakdowns : null,
                apply_logistics: Boolean(d.apply_logistics),
                logistics_cost_mad: d.apply_logistics ? Number(d.logistics_mad || 0) : null,
                external_charges: (d.apply_logistics && Array.isArray(d.external_charges) && d.external_charges.length) ? d.external_charges : null,
                apply_margin: Boolean(d.apply_margin),
                target_margin_pct: d.apply_margin ? Number(d.target_margin_pct ?? 25) : null,
                tva_rate: Number(this.tvaRate ?? 20),
                apply_study: Boolean(d.apply_study && d.study),
                study: d.apply_study ? d.study : null,
                apply_checklist: Boolean(d.apply_checklist),
                checklist_items: (d.checklist_rows || []).filter((r) => r.checked).map((r) => r.label),
                apply_sourcing: Boolean(d.apply_sourcing),
                sourcing_items: (d.sourcing_rows || []).filter((r) => r.checked),
                apply_references: Boolean(d.apply_references),
                references_requises: d.apply_references ? (d.references_requises || []) : null,
            };

            this.aiValidationApplying = true;
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${portalId}/ai-brief/apply-proposals`, reqBody);
                const data = await res.json();
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la validation.', 'error');
                    return;
                }
                if (data.updated_pricing && typeof this.applyPricingPayload === 'function') {
                    this.applyPricingPayload(data.updated_pricing);
                }
                if (data.updated_study && this.tender) {
                    this.tender.antigravity_study = data.updated_study;
                    this.tender.match_score = data.updated_study.opportunity_score;
                    this.tender.decision_verdict = data.updated_study.verdict;
                    this.tender.xyz_evaluation = {
                        ...(this.tender.xyz_evaluation || {}),
                        source: 'expert_study',
                        opportunity_score: data.updated_study.opportunity_score,
                        technical_fit_x: data.updated_study.technical_fit_x,
                        commercial_value_y: data.updated_study.commercial_value_y,
                        win_probability_z: data.updated_study.win_probability_z,
                        priority_tier: data.updated_study.priority_tier,
                    };
                }
                if (Array.isArray(data.updated_references) && this.tender?.ao_detail) {
                    this.tender.ao_detail.references_requises = data.updated_references;
                }
                this.aiValidationHistory = data.validation_history || null;
                this.aiValidationOpen = false;
                this.analysisWizardOpen = false;
                const countApplied = (data.applied_sections || []).length;
                Alpine.store('app').showToast(`${countApplied} amélioration(s) IA validée(s) et appliquée(s) au dossier !`, 'success');
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau validation IA.', 'error');
            } finally {
                this.aiValidationApplying = false;
            }
        },

        openAgStudyEditor() {
            if (!this.tender) return;
            const existing = this.tender.antigravity_study;
            if (existing) {
                this.agStudyJsonInput = JSON.stringify(existing, null, 2);
            } else {
                const xyz = this.tender.xyz_evaluation || {};
                this.agStudyJsonInput = JSON.stringify({
                    verdict: this.tender.decision_verdict === 'GO' ? 'GO' : 'CONSIDER',
                    priority_tier: xyz.priority_tier || 'P2',
                    opportunity_score: xyz.opportunity_score || this.tender.match_score || 50,
                    technical_fit_x: xyz.technical_fit_x || 50,
                    commercial_value_y: xyz.commercial_value_y || 55,
                    win_probability_z: xyz.win_probability_z || 70,
                    why_reasons: (xyz.attention_drivers || []).map(d => `${d.axis}: ${d.label} — ${d.detail}`),
                    bid_strategy: '',
                }, null, 2);
            }
            this.agStudyEditorOpen = !this.agStudyEditorOpen;
        },

        copyAntigravityPrompt() {
            if (!this.tender) return;
            const t = this.tender;
            const itemsText = (t.line_items || []).map(i => `- [${i.item_order || ''}] ${i.designation || i.title} (${i.quantity || ''} ${i.unit || ''}) : ${i.technical_specs || ''}`).join('\n');
            const cps = t.xyz_evaluation?.cps_findings || {};
            const customPrompt = window.BergagAPI?.getTenantItem ? window.BergagAPI.getTenantItem('bergag_ag_prompt') : localStorage.getItem('bergag_ag_prompt');
            const activePrompt = customPrompt || t.profile_config?.expert_prompt || 'Analyse ce marché public marocain en tant qu’expert.';
            const promptPack = [
                activePrompt,
                `Avis #${t.portal_id} | Réf: ${t.reference} | Acheteur: ${t.buyer_name} | Lieu: ${t.execution_location} | Clôture: ${t.deadline_at}`,
                `<tender_cps_data>\nIntitulé: ${t.title}\nPrestation: ${t.prestation_type || 'N/A'}\nBordereau:\n${itemsText || '(Aucun article HTML)'}\n${cps.cps_excerpt ? 'Extrait CPS:\n' + cps.cps_excerpt : ''}\n</tender_cps_data>`,
                `Format JSON attendu pour POST /api/agent/expert/study/${t.portal_id}: {"verdict":"GO|CONSIDER|NO-GO","priority_tier":"P1|P2|P3|ARCHIVE","opportunity_score":0,"technical_fit_x":0,"commercial_value_y":0,"win_probability_z":0,"why_reasons":["X: ...","Y: ...","Z: ..."],"bid_strategy":"..."}`,
            ].filter(Boolean).join('\n\n');

            navigator.clipboard.writeText(promptPack).then(() => {
                Alpine.store('app').showToast(`Dossier #${t.portal_id} + trame Analyse IA copiée !`, 'success');
            }).catch(() => {
                Alpine.store('app').showToast('Impossible de copier.', 'error');
            });
        },

        async saveAntigravityJson() {
            if (!this.tender) return;
            try {
                const parsed = JSON.parse(this.agStudyJsonInput);
                const res = await window.BergagAPI.post(`/api/agent/expert/study/${this.tender.portal_id}`, parsed);
                const data = await res.json();
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Erreur sauvegarde Analyse IA.', 'error');
                    return;
                }
                this.agStudyEditorOpen = false;
                Alpine.store('app').showToast(`Étude Experte enregistrée pour #${this.tender.portal_id} !`, 'success');
                if (this.loadDossier) await this.loadDossier();
            } catch (e) {
                Alpine.store('app').showToast('JSON invalide : ' + (e.message || e), 'error');
            }
        },

        async fetchSingleTenderOnServer({ silent = false } = {}) {
            if (!this.tender?.portal_id) return false;
            this.attachmentFetchingServer = true;
            this.attachmentFetchError = '';
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${this.tender.portal_id}/attachment/fetch-server`, {});
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    if (data && (data.downloading || data.status === 'downloading')) {
                        this.ocrStatus = data;
                        this.pollOcrStatus(this.tender.portal_id, 90);
                        return true;
                    }
                    if (!silent) Alpine.store('app').showToast('Pièces récupérées depuis le serveur !', 'success');
                    if (data && data.available) {
                        this.attachmentFiles = data;
                    } else {
                        const filesRes = await window.BergagAPI.get(`/api/tenders/${this.tender.portal_id}/attachment/files`);
                        if (filesRes.ok) {
                            const f = await filesRes.json();
                            if (f && f.available) this.attachmentFiles = f;
                        }
                    }
                    this.pollOcrStatus(this.tender.portal_id);
                    return true;
                } else {
                    const err = await res.json().catch(() => ({}));
                    this.attachmentFetchError = err.detail || `Serveur TGR indisponible (HTTP ${res.status}).`;
                    if (!silent) {
                        Alpine.store('app').showToast(this.attachmentFetchError, 'warning');
                    }
                    return false;
                }
            } catch (e) {
                this.attachmentFetchError = 'Erreur réseau lors de la récupération TGR.';
                if (!silent) Alpine.store('app').showToast('Erreur réseau.', 'error');
                return false;
            } finally {
                this.attachmentFetchingServer = false;
            }
        },

        getPjLoadState() {
            const hasFiles = Boolean(this.attachmentFiles?.files?.length);
            const st = this.ocrStatus;
            const fReady = Number(st?.files_ready || 0);
            const fTotal = Number(st?.files_total || this.attachmentFiles?.file_count || 0);
            const pRead = Number(st?.pages_read || 0);
            const pTotal = Number(st?.pages_total || 0);
            const chars = Number(st?.chars_extracted || 0);
            const charsLbl = chars >= 1000 ? `${Math.round(chars / 100) / 10}k car.` : `${chars} car.`;

            if (this.attachmentUploading) {
                return { active: true, pct: 38, step: 1, tone: 'indigo', label: 'Import du DCE (.ZIP) en cours…', sub: 'Extraction de l’archive', indeterminate: true };
            }
            if (this.attachmentFetchingServer) {
                return { active: true, pct: 20, step: 1, tone: 'emerald', label: 'Connexion au portail TGR…', sub: 'Récupération des pièces officielles', indeterminate: true };
            }
            if (st && st.status === 'downloading') {
                const readB = Number(st.bytes_read || 0);
                const totalB = Number(st.total_bytes || 0);
                const fmtMb = (b) => (b >= 1048576 ? `${(b / 1048576).toFixed(1)} Mo` : `${Math.max(1, Math.round(b / 1024))} Ko`);
                const rawPct = Number(st.download_pct || 10);
                const barPct = Math.min(44, Math.max(12, Math.round(10 + rawPct * 0.34)));
                const sizeSub = totalB > 0
                    ? `${fmtMb(readB)} / ${fmtMb(totalB)} (${rawPct}%) · flux TGR en arrière-plan`
                    : (readB > 0 ? `${fmtMb(readB)} reçus · flux TGR en arrière-plan` : 'Initialisation du téléchargement TGR…');
                return { active: true, pct: barPct, step: 1, tone: 'emerald', label: 'Téléchargement des pièces officielles…', sub: sizeSub, indeterminate: totalB === 0 };
            }
            if (st && st.status === 'download_error' && !hasFiles) {
                return { active: true, pct: 100, step: 0, tone: 'rose', label: 'Téléchargement TGR interrompu', sub: st.error || 'Veuillez réessayer.', indeterminate: false, isError: true };
            }
            if (this.attachmentChecking && !hasFiles) {
                return { active: true, pct: 16, step: 1, tone: 'slate', label: 'Vérification du dossier officiel…', sub: 'Lecture du cache serveur', indeterminate: true };
            }
            if (this.attachmentFetchError && !hasFiles) {
                return { active: true, pct: 100, step: 0, tone: 'rose', label: 'Récupération automatique impossible', sub: this.attachmentFetchError, indeterminate: false, isError: true };
            }
            if (st && st.status === 'running') {
                const docFrac = fTotal > 0 ? (fReady / fTotal) : 0;
                const pageFrac = pTotal > 0 ? (pRead / pTotal) : docFrac;
                const frac = Math.max(docFrac, pageFrac);
                const pct = Math.min(96, Math.max(48, Math.round(45 + 50 * frac)));
                const countPart = fTotal > 0 ? `${fReady}/${fTotal} doc` : 'lecture…';
                const pagePart = pTotal > 0 ? ` · ${pRead}/${pTotal} p.` : (pRead > 0 ? ` · ${pRead} p.` : '');
                const charPart = chars > 0 ? ` · ${charsLbl}` : '';
                return {
                    active: true,
                    pct,
                    step: 3,
                    tone: 'amber',
                    label: st.ocr_applied ? 'Analyse OCR en cours…' : 'Extraction du texte en cours…',
                    sub: `${countPart}${pagePart}${charPart}`,
                    indeterminate: fTotal === 0 && pTotal === 0,
                };
            }
            if (hasFiles && (!st || st.status === 'idle' || st.status === 'unknown')) {
                return { active: true, pct: 60, step: 2, tone: 'sky', label: 'Fichiers prêts — lecture du texte…', sub: `${fTotal} ${fTotal > 1 ? 'pièces' : 'pièce'}`, indeterminate: true };
            }
            if (hasFiles && st && st.status === 'ready') {
                const pagePart = pTotal > 0 ? ` · ${pRead}/${pTotal} p.` : (pRead > 0 ? ` · ${pRead} p.` : '');
                return {
                    active: false,
                    pct: 100,
                    step: 4,
                    tone: 'emerald',
                    label: st.ocr_applied ? 'OCR prêt' : 'Texte extrait',
                    sub: `${fReady}/${fTotal || fReady}${pagePart}${chars > 0 ? ' · ' + charsLbl : ''}`,
                    indeterminate: false,
                };
            }
            return { active: false, pct: 0, step: 0, tone: 'slate', label: '', sub: '', indeterminate: false };
        },

        formatOcrBadge() {
            const st = this.ocrStatus;
            if (st && st.status === 'ready') {
                const prefix = st.ocr_applied ? 'OCR' : 'Texte';
                const fTotal = Number(st.files_total || 0);
                const fReady = Number(st.files_ready || 0);
                const pRead = Number(st.pages_read || 0);
                const pTotal = Number(st.pages_total || 0);
                const chars = Number(st.chars_extracted || 0);
                const charsLbl = chars >= 1000 ? `${Math.round(chars / 100) / 10}k car.` : `${chars} car.`;
                const countPart = fTotal > 0 ? ` (${fReady}/${fTotal})` : '';
                const pagePart = pRead > 0 ? (pTotal > 0 ? ` · ${pRead}/${pTotal} p.` : ` · ${pRead} p.`) : ' read';
                return `${prefix}${countPart}${pagePart} - ${charsLbl}`;
            }
            if (st && st.status === 'running') {
                const fTotal = Number(st.files_total || 0);
                const fReady = Number(st.files_ready || 0);
                return fTotal > 0 ? `OCR (${fReady}/${fTotal})...` : 'OCR...';
            }
            return this.attachmentFiles?.available ? 'Prêt' : 'Non chargé';
        },

        toggleDceGuide() {
            this.dceGuideOpen = !this.dceGuideOpen;
            try {
                localStorage.setItem('mostachar_dce_guide_collapsed_v1', this.dceGuideOpen ? '0' : '1');
            } catch (_) {}
        },

        async uploadDceZip(event) {
            const file = event?.target?.files?.[0];
            if (!file) return;
            const pid = this.portalId || this.tender?.portal_id;
            if (!pid) return;
            this.attachmentUploading = true;
            this.dceGuideOpen = false;
            this.attachmentUploadPct = 0;
            this.attachmentUploadPhase = 'Envoi du DCE…';
            this.attachmentUploadMeta = `${(file.size / 1048576).toFixed(1)} Mo`;
            try {
                const tok = window.BergagAPI?.getToken?.() || localStorage.getItem('bergag_token') || '';
                const form = new FormData();
                form.append('file', file);
                const data = await new Promise((resolve, reject) => {
                    const xhr = new XMLHttpRequest();
                    xhr.open('POST', `/api/tenders/${pid}/attachment/upload`, true);
                    xhr.withCredentials = true;
                    if (tok) xhr.setRequestHeader('Authorization', `Bearer ${tok}`);
                    xhr.upload.onprogress = (ev) => {
                        if (!ev.lengthComputable || ev.total <= 0) return;
                        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
                        this.attachmentUploadPct = pct;
                        this.attachmentUploadPhase = 'Envoi du DCE en cours…';
                        this.attachmentUploadMeta = `${(ev.loaded / 1048576).toFixed(1)} / ${(ev.total / 1048576).toFixed(1)} Mo`;
                    };
                    xhr.upload.onload = () => {
                        this.attachmentUploadPct = 100;
                        this.attachmentUploadPhase = 'Envoi terminé · Extraction des pièces…';
                        this.attachmentUploadMeta = '';
                    };
                    xhr.onerror = () => reject(new Error("Erreur réseau pendant l'envoi du fichier."));
                    xhr.onabort = () => reject(new Error('Envoi interrompu.'));
                    xhr.onload = () => {
                        let parsed = {};
                        try { parsed = JSON.parse(xhr.responseText || '{}'); } catch {}
                        if (xhr.status >= 200 && xhr.status < 300) {
                            resolve(parsed);
                        } else {
                            reject(new Error(parsed.detail || `Erreur import ZIP (HTTP ${xhr.status})`));
                        }
                    };
                    xhr.send(form);
                });
                this.attachmentFiles = data;
                if (this.tender) {
                    this.tender.cached_zip_available = true;
                    this.tender.attachment_available = true;
                }
                const count = data.file_count || 0;
                Alpine.store('app').showToast(`DCE importé (${count} ${count > 1 ? 'documents' : 'document'}) · Lecture en cours...`, 'success');
                // Single-poller rule: runFullOfferAnalysis polls ocr-status itself; only poll directly otherwise.
                if (this.analysisWizardOpen && this.analysisWizardStep === 1 && (this.fullAnalysisStep === 'awaiting_dce' || !this.aoPromptText)) {
                    this.runFullOfferAnalysis({ skipDceCheck: true });
                } else if (this.pollOcrStatus) {
                    this.pollOcrStatus(pid);
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur import DCE : ' + (e.message || e), 'error');
            } finally {
                this.attachmentUploading = false;
                this.attachmentUploadPct = 0;
                this.attachmentUploadPhase = '';
                this.attachmentUploadMeta = '';
                if (event?.target) event.target.value = '';
            }
        },

        async fetchOcrStatus(portalId) {
            const pid = portalId || this.tender?.portal_id;
            if (!pid) return null;
            try {
                const res = await window.BergagAPI.get(`/api/tenders/${pid}/attachment/ocr-status`);
                if (res.ok) {
                    const data = await res.json();
                    this.ocrStatus = data;
                    return data;
                }
            } catch (e) {}
            return null;
        },

        async pollOcrStatus(portalId, maxAttempts = 20) {
            const pid = portalId || this.tender?.portal_id;
            if (!pid) return null;
            if (this._ocrPollTimer) {
                clearTimeout(this._ocrPollTimer);
                this._ocrPollTimer = null;
            }
            const prevStatus = this.ocrStatus?.status;
            const status = await this.fetchOcrStatus(pid);
            if (prevStatus === 'downloading' && status && status.status !== 'downloading' && status.status !== 'download_error') {
                try {
                    const filesRes = await window.BergagAPI.get(`/api/tenders/${pid}/attachment/files`);
                    if (filesRes.ok) {
                        const f = await filesRes.json();
                        if (f && f.available) this.attachmentFiles = f;
                    }
                } catch {}
            }
            if (status && (status.status === 'running' || status.status === 'downloading') && maxAttempts > 1) {
                const delayMs = status.status === 'downloading' ? 2000 : 1500;
                this._ocrPollTimer = setTimeout(() => {
                    this.pollOcrStatus(pid, maxAttempts - 1);
                }, delayMs);
            }
            return status;
        },

        async runFullOfferAnalysis(options = {}) {
            const portalId = this.tender?.portal_id;
            if (!portalId || this.fullAnalysisRunning) return;
            this.fullAnalysisRunning = true;
            this.fullAnalysisStep = 'files';
            this.openAnalysisWizard(1);

            const jobsStore = window.Alpine && Alpine.store('jobs');
            const jobKey = `local_analysis_${portalId}`;
            const targetUrl = `${(this.tender?.source_type || 'bdc') === 'ao' ? '/ao/' : '/avis/'}${portalId}`;
            const steps = [
                { id: 'files', label: 'Pièces & Dossier CPS/DCE', status: 'in_progress', detail: '' },
                { id: 'ocr', label: 'Extraction OCR des PDF', status: 'pending', detail: '' },
                { id: 'market', label: 'Fourchette Prix & Art. 91', status: 'pending', detail: '' },
                { id: 'prompt', label: 'Préparation Trame IA', status: 'pending', detail: '' },
            ];
            if (jobsStore) {
                jobsStore.trackLocalAction({
                    id: jobKey,
                    title: `Analyse Offre #${portalId}`,
                    icon: '',
                    actionUrl: targetUrl,
                    message: 'Vérification des pièces...',
                    progress: 15,
                    steps: [...steps],
                });
            }

            try {
                // 1. Ensure attachments exist (for BDC if not cached yet)
                if (!this.attachmentFiles?.available) {
                    const filesRes = await window.BergagAPI.get(`/api/tenders/${portalId}/attachment/files`);
                    if (filesRes.ok) {
                        const f = await filesRes.json();
                        if (f && f.available) this.attachmentFiles = f;
                    }
                    if (!this.attachmentFiles?.available && (this.tender?.source_type || 'bdc') !== 'ao') {
                        await this.fetchSingleTenderOnServer({ silent: true });
                    }
                }
                if ((this.tender?.source_type || 'bdc') === 'ao' && !this.attachmentFiles?.available && !options?.skipDceCheck) {
                    this.fullAnalysisStep = 'awaiting_dce';
                    this.fullAnalysisRunning = false;
                    if (jobsStore) {
                        jobsStore.updateLocalAction(jobKey, {
                            status: 'running',
                            progress: 20,
                            message: 'En attente du DCE (.ZIP)...',
                            steps: [...steps],
                        });
                    }
                    return;
                }
                steps[0].status = 'done';
                steps[1].status = 'in_progress';
                if (jobsStore) jobsStore.updateLocalAction(jobKey, { progress: 40, message: 'Extraction OCR des PDF...', steps: [...steps] });

                // 2. Wait for background extraction to finish (single poller; stop clearly if still running)
                this.fullAnalysisStep = 'ocr';
                let st = await this.fetchOcrStatus(portalId);
                let tries = 0;
                while (st && st.status === 'running' && tries < 60) {
                    tries += 1;
                    await new Promise((r) => setTimeout(r, 2000));
                    st = await this.fetchOcrStatus(portalId);
                }
                if (st && st.status === 'ready') {
                    steps[1].status = 'done';
                } else {
                    steps[1].status = 'pending';
                }
                steps[2].status = 'in_progress';
                if (jobsStore) jobsStore.updateLocalAction(jobKey, { progress: 68, message: 'Vérification des prix et des règles...', steps: [...steps] });

                // 3. Ensure Market Corridor & Art. 91 buyer intelligence are loaded
                this.fullAnalysisStep = 'market';
                const marketTasks = [];
                if (!this.similarAwards) {
                    marketTasks.push(
                        window.BergagAPI.get(`/api/tenders/${portalId}/similar-awards`)
                            .then(async (r) => { if (r.ok) this.similarAwards = await r.json(); })
                            .catch(() => {})
                    );
                }
                if (!this.buyerArt91Hint && this.tender?.buyer_name && this.fetchBuyerArt91Hint) {
                    marketTasks.push(this.fetchBuyerArt91Hint(this.tender.buyer_name));
                }
                if (marketTasks.length) {
                    await Promise.allSettled(marketTasks);
                }
                steps[2].status = 'done';
                steps[3].status = 'in_progress';
                if (jobsStore) jobsStore.updateLocalAction(jobKey, { progress: 88, message: 'Préparation de la Trame IA...', steps: [...steps] });

                // 4. Launch automatic analysis directly; never mark a failed run as complete.
                const autoStatus = this.aiAutoStatus || await this.fetchAiAutoStatus();
                if (!options?.manualOnly && autoStatus?.available) {
                    this.fullAnalysisStep = 'auto_running';
                    steps[3].label = 'Analyse automatique du dossier';
                    steps[3].status = 'in_progress';
                    if (jobsStore) jobsStore.updateLocalAction(jobKey, { progress: 85, message: 'Analyse automatique en cours...', steps: [...steps] });
                    this.openAnalysisWizard(2);
                    const ok = await this.runAutoAnalysis();
                    if (ok) {
                        this.fullAnalysisStep = 'done';
                        steps[3].status = 'done';
                        if (jobsStore) jobsStore.updateLocalAction(jobKey, { status: 'complete', progress: 100, message: `Analyse #${portalId} prête`, steps: [...steps] });
                    } else {
                        this.fullAnalysisStep = 'failed';
                        steps[3].status = 'failed';
                        if (jobsStore) jobsStore.updateLocalAction(jobKey, { status: 'failed', progress: 100, message: `Échec analyse #${portalId}` });
                    }
                    return;
                }

                // Fallback: manual copy/paste prompt mode (quota hit / disabled / no key / viewer)
                this.fullAnalysisStep = 'prompt';
                this.accExperts = true;
                await this.generateAoPrompt();
                this.fullAnalysisStep = 'done';
                steps[3].status = 'done';
                if (jobsStore) jobsStore.updateLocalAction(jobKey, { status: 'complete', progress: 100, message: `Analyse #${portalId} prête`, steps: [...steps] });
                if (this.aoPromptText) {
                    this.openAnalysisWizard(2);
                }
            } catch (e) {
                if (jobsStore) jobsStore.updateLocalAction(jobKey, { status: 'failed', progress: 100, message: 'Erreur analyse #' + portalId });
            } finally {
                this.fullAnalysisRunning = false;
            }
        },
    };
};
