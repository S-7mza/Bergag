/**
 * Dedicated Pre-Sales AI Analysis Page Controller (Bergag Analysis Engine v3.0).
 * Consumes GET /api/tenders/{id}/ai-v3/report, POST /api/tenders/{id}/ai-auto/run,
 * PATCH /api/tenders/{id}/ai-v3/documents/{doc_id}, and falls back to /ao-brief.
 */
function offerAnalysisPage(portalId) {
    return {
        portalId: Number(portalId),
        loading: true,
        error: null,
        running: false,
        runningMsg: '',
        updatingDocId: null,
        headerMenuOpen: false,

        activeTab: 'synthesis', // synthesis | documents | pricing | risks | audit
        qaFilter: 'all',
        expandedQa: {},
        auditView: 'sections', // sections | markdown | json
        openSectionId: 'executive_decision',

        tender: null,
        report: null,
        runMeta: null,
        evidenceOverrides: {},
        aiAutoStatus: null,
        aoBrief: null,
        targetMarginPct: 25,

        async init() {
            this.loading = true;
            this.error = null;
            try {
                const [tenderRes, reportRes, statusRes, briefRes] = await Promise.all([
                    window.BergagAPI.get(`/api/tenders/${this.portalId}`).catch(() => null),
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/report`).catch(() => null),
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-auto/status`).catch(() => null),
                    window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-brief`).catch(() => null),
                ]);

                if (tenderRes && tenderRes.ok) {
                    this.tender = await tenderRes.json();
                } else if (tenderRes && tenderRes.status === 404) {
                    this.error = `Offre #${this.portalId} introuvable.`;
                    return;
                }

                if (reportRes && reportRes.ok) {
                    const data = await reportRes.json();
                    if (data && data.available && data.report) {
                        this.report = data.report;
                        this.runMeta = {
                            run_id: data.run_id,
                            model: data.model,
                            schema_version: data.schema_version,
                            created_at: data.created_at,
                        };
                        const m = Number(data.report?.commercial_analysis?.target_margin_pct);
                        if (Number.isFinite(m) && m >= 5 && m <= 60) {
                            this.targetMarginPct = m;
                        }
                    }
                }

                if (statusRes && statusRes.ok) {
                    this.aiAutoStatus = await statusRes.json();
                }

                if (briefRes && briefRes.ok) {
                    const b = await briefRes.json();
                    if (b && (b.summary || b.decision)) {
                        this.aoBrief = b;
                    }
                }

                if (!this.report && this.aoBrief?.summary) {
                    this.activeTab = 'audit';
                    this.auditView = 'markdown';
                }
            } catch (e) {
                this.error = "Impossible de charger le rapport d'analyse avant-vente.";
            } finally {
                this.loading = false;
            }
        },

        get detailUrl() {
            const isAo = (this.tender?.source_type || this.report?.meta?.procurement_type || 'bdc').toLowerCase() === 'ao';
            return `${isAo ? '/ao/' : '/avis/'}${this.portalId}`;
        },

        get isAo() {
            return (this.tender?.source_type || this.report?.meta?.procurement_type || 'bdc').toLowerCase() === 'ao';
        },

        get decision() {
            return this.report?.decision || {};
        },

        get summary() {
            return this.report?.executive_summary || {};
        },

        get commercial() {
            return this.report?.commercial_analysis || {};
        },

        get recommendedPrice() {
            return this.commercial?.recommended_price || {};
        },

        get documentation() {
            return this.report?.documentation || {};
        },

        get competition() {
            return this.report?.competition || {};
        },

        get sourcing() {
            return this.report?.sourcing || {};
        },

        get delivery() {
            return this.report?.delivery_execution || {};
        },

        get actionPlan() {
            return this.report?.action_plan || {};
        },

        get compliance() {
            return this.report?.procurement_compliance || {};
        },

        get eligibility() {
            return this.report?.eligibility || {};
        },

        get opportunity() {
            return this.report?.opportunity || {};
        },

        get qaList() {
            const all = Array.isArray(this.report?.questions_and_answers) ? this.report.questions_and_answers : [];
            if (this.qaFilter === 'all') return all;
            return all.filter((q) => (q.related_section || '') === this.qaFilter);
        },

        get qaCategories() {
            const all = Array.isArray(this.report?.questions_and_answers) ? this.report.questions_and_answers : [];
            const set = new Set(all.map((q) => q.related_section).filter(Boolean));
            const labels = {
                opportunity: 'Opportunité',
                executive_decision: 'Décision',
                documentation: 'Documents',
                eligibility: 'Éligibilité',
                sourcing: 'Sourcing',
                financial_analysis: 'Finance',
                action_plan: 'Actions',
            };
            return Array.from(set).map((code) => ({ code, label: labels[code] || code }));
        },

        get docGroups() {
            const d = this.documentation;
            return [
                { key: 'submission', title: '1. Pièces obligatoires au dépôt', tone: 'rose', items: d.submission_documents || [] },
                { key: 'conditional', title: '2. Pièces d’éligibilité conditionnelles', tone: 'amber', items: d.conditional_eligibility_documents || [] },
                { key: 'after_award', title: '3. Pièces après attribution', tone: 'cyan', items: d.after_award_documents || [] },
                { key: 'execution', title: '4. Livraison, réception & paiement', tone: 'emerald', items: d.delivery_acceptance_payment_documents || [] },
                { key: 'buyer', title: '5. Pièces acheteur / tiers', tone: 'slate', items: d.buyer_or_other_party_documents || [] },
            ].filter((g) => g.items.length > 0);
        },

        get allDocCount() {
            return this.docGroups.reduce((acc, g) => acc + g.items.length, 0);
        },

        get canEditEvidence() {
            const role = Alpine.store('app')?.user?.role;
            return role === 'admin' || role === 'analyst';
        },

        verdictLabel(v) {
            const map = {
                GO: 'GO · Participer',
                GO_WITH_CONDITIONS: 'GO sous conditions',
                STUDY: 'À étudier',
                NO_GO: 'NO-GO · Écarter',
                'NO-GO': 'NO-GO · Écarter',
            };
            return map[String(v || '').toUpperCase()] || (v || '—');
        },

        verdictBadgeClass(v) {
            const k = String(v || '').toUpperCase();
            if (k === 'GO') return 'bg-emerald-500/20 text-emerald-300 border-emerald-500/45';
            if (k === 'GO_WITH_CONDITIONS') return 'bg-cyan-500/20 text-cyan-300 border-cyan-500/45';
            if (k === 'NO_GO' || k === 'NO-GO') return 'bg-rose-500/20 text-rose-300 border-rose-500/45';
            return 'bg-amber-500/20 text-amber-300 border-amber-500/45';
        },

        severityClass(sev) {
            const s = String(sev || '').toUpperCase();
            if (s === 'CRITICAL' || s === 'BLOQUANT') return 'bg-rose-500/20 text-rose-300 border-rose-500/40';
            if (s === 'HIGH' || s === 'MAJEUR') return 'bg-amber-500/20 text-amber-300 border-amber-500/40';
            return 'bg-slate-800 text-slate-300 border-slate-700';
        },

        evidenceLabel(st) {
            const map = {
                PROVIDED_AND_VALID: 'Fournie & valide',
                PROVIDED_BUT_EXPIRED: 'Fournie (expirée)',
                PROVIDED_BUT_INCOMPLETE: 'Fournie (incomplète)',
                PROVIDED_BUT_SCOPE_MISMATCH: 'Hors périmètre',
                NOT_PROVIDED: 'Non fournie',
                VERIFIED: 'Vérifiée',
                AVAILABLE: 'Disponible',
                EXPIRED: 'Expirée',
                MISSING: 'Manquante',
                PENDING: 'En attente',
                NOT_VERIFIED: 'Non vérifiée',
                NOT_REQUIRED: 'Non requise',
                READY: 'Prêt',
                READY_WITH_CONDITIONS: 'Prêt sous conditions',
                NOT_READY: 'Non prêt',
                CONDITIONAL: 'Conditionnel',
                NOT_APPLICABLE: 'Non applicable',
                UNKNOWN: 'À confirmer',
            };
            return map[String(st || '').toUpperCase()] || (st || '—');
        },

        procedureLabel(p) {
            const map = {
                BDC_ART_91: 'Bon de Commande (Décret 2-22-431, Art. 91)',
                AO_OUVERT: 'Appel d\'Offres Ouvert',
                AO_SIMPLIFIE: 'Appel d\'Offres Simplifié',
                AO_RESTREINT: 'Appel d\'Offres Restreint',
            };
            return map[String(p || '').toUpperCase()] || (p || '—');
        },

        routeLabel(r) {
            const map = {
                ELECTRONIC: 'Électronique (marchespublics.gov.ma)',
                PHYSICAL: 'Physique (sous pli fermé)',
                MIXED_CHECK_NOTICE: 'Mixte — vérifier l\'avis',
                UNKNOWN: 'Non précisé (à vérifier dans l\'avis)',
            };
            return map[String(r || '').toUpperCase()] || (r || '—');
        },

        matchLabel(m) {
            const map = {
                oui: 'Oui — aligné avec le profil',
                partiel: 'Partiel — vérification conseillée',
                non: 'Non — hors métier actuel',
            };
            return map[String(m || '').toLowerCase()] || (m || 'À confirmer');
        },

        riskLevelLabel(r) {
            const map = {
                faible: 'Faible',
                moyen: 'Moyen',
                eleve: 'Élevé',
                low: 'Faible',
                medium: 'Moyen',
                high: 'Élevé',
                critical: 'Critique',
                bloquant: 'Bloquant',
                majeur: 'Majeur',
                mineur: 'Mineur',
            };
            return map[String(r || '').toLowerCase()] || (r || '—');
        },

        partyLabel(p) {
            const map = {
                BIDDER: 'Votre entreprise',
                BUYER: 'Acheteur public',
                BIDDER_AND_BUYER: 'Vous & Acheteur',
                BIDDER_OR_PARTNER: 'Vous ou partenaire',
                SUPPLIER_OR_MANUFACTURER: 'Fournisseur / Fabricant',
                INTERNAL_TEAM: 'Équipe interne',
                PRE_SALES: 'Avant-vente',
            };
            return map[String(p || '').toUpperCase()] || (p || '—');
        },

        reqStatusLabel(s) {
            const map = {
                MANDATORY_AT_SUBMISSION: 'Obligatoire au dépôt',
                CONDITIONALLY_REQUIRED_AT_SUBMISSION: 'Conditionnelle au dépôt',
                REQUIRED_AFTER_AWARD: 'Après attribution',
                REQUIRED_FOR_DELIVERY: 'À la livraison',
                REQUIRED_FOR_ACCEPTANCE: 'À la réception',
                REQUIRED_FOR_PAYMENT: 'Pour le paiement',
                INTERNAL_ONLY: 'Interne uniquement',
                UNKNOWN: 'À confirmer',
            };
            return map[String(s || '').toUpperCase()] || (s || '—');
        },

        riskCategoryLabel(c) {
            const map = {
                SPEC_MISSING: 'Spécification manquante',
                REGULATORY: 'Réglementaire',
                DELAY: 'Délai',
                SAMPLE: 'Échantillon',
                CERTIFICATION: 'Certification',
                PROFILE: 'Adéquation profil',
                CAUTION: 'Cautionnement',
                OTHER: 'Autre point de vigilance',
            };
            return map[String(c || '').toUpperCase()] || (c || '—');
        },

        evidenceClass(st) {
            const s = String(st || '').toUpperCase();
            if (s === 'PROVIDED_AND_VALID' || s === 'VERIFIED' || s === 'READY' || s === 'AVAILABLE') return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35';
            if (s === 'PROVIDED_BUT_EXPIRED' || s === 'PROVIDED_BUT_INCOMPLETE' || s === 'PROVIDED_BUT_SCOPE_MISMATCH' || s === 'MISSING' || s === 'EXPIRED' || s === 'NOT_READY') return 'bg-rose-500/15 text-rose-300 border-rose-500/35';
            if (s === 'NOT_PROVIDED' || s === 'PENDING' || s === 'CONDITIONAL' || s === 'NOT_VERIFIED' || s === 'READY_WITH_CONDITIONS') return 'bg-amber-500/15 text-amber-300 border-amber-500/35';
            return 'bg-slate-800 text-slate-300 border-slate-700';
        },

        formatMad(val, decimals = 0) {
            const n = Number(val);
            if (!Number.isFinite(n)) return '—';
            return n.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: decimals,
            }) + ' DH';
        },

        formatPct(val, decimals = 1) {
            const n = Number(val);
            if (!Number.isFinite(n)) return '—';
            return n.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: decimals,
            }) + '%';
        },

        formatDate(iso) {
            if (!iso) return '—';
            try {
                const d = new Date(iso);
                if (Number.isNaN(d.getTime())) return String(iso);
                return d.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit', year: 'numeric' });
            } catch {
                return String(iso);
            }
        },

        renderMd(text) {
            if (!text) return '';
            if (window.BergagMarkdown?.render) return window.BergagMarkdown.render(text);
            return String(text).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c])).replace(/\n/g, '<br>');
        },

        toggleQa(qid) {
            this.expandedQa[qid] = !this.expandedQa[qid];
        },

        async runAnalysis(force = false) {
            if (this.running) return;
            this.running = true;
            this.runningMsg = 'Analyse avant-vente v3.0 en cours (DCE → Conformité → Finance → Rapport)…';
            try {
                const activeProfile = Alpine.store('app')?.currentUser?.default_profile || null;
                const res = await window.BergagAPI.post(`/api/tenders/${this.portalId}/ai-auto/run`, {
                    profile_name: activeProfile,
                    target_margin_pct: Number(this.targetMarginPct || 25),
                    force: Boolean(force),
                    engine_version: 'v3',
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.success) {
                    const msg = data.detail || "Impossible de lancer l'analyse automatique v3.0.";
                    Alpine.store('app')?.showToast?.(msg, 'warning');
                    return;
                }
                if (data.report_v3) {
                    this.report = data.report_v3;
                    this.runMeta = {
                        model: data.model,
                        schema_version: data.report_v3?.meta?.schema_version || '3.0',
                        created_at: data.updated_at || new Date().toISOString(),
                    };
                    this.activeTab = 'synthesis';
                } else {
                    const rRes = await window.BergagAPI.get(`/api/tenders/${this.portalId}/ai-v3/report`);
                    if (rRes && rRes.ok) {
                        const rData = await rRes.json();
                        if (rData.available && rData.report) {
                            this.report = rData.report;
                            this.runMeta = {
                                run_id: rData.run_id,
                                model: rData.model,
                                schema_version: rData.schema_version,
                                created_at: rData.created_at,
                            };
                            this.activeTab = 'synthesis';
                        }
                    }
                }
                if (data.summary) {
                    this.aoBrief = { ...(this.aoBrief || {}), summary: data.summary, decision: data.decision };
                }
                Alpine.store('app')?.showToast?.(
                    data.cache_hit ? 'Rapport v3.0 rechargé depuis le cache.' : 'Rapport avant-vente v3.0 généré !',
                    'success'
                );
            } catch (e) {
                Alpine.store('app')?.showToast?.("Erreur réseau lors de l'analyse.", 'error');
            } finally {
                this.running = false;
                this.runningMsg = '';
            }
        },

        async updateDocumentStatus(doc, newStatus, category) {
            if (!doc || !newStatus || this.updatingDocId) return;
            const docId = doc.document_id || doc.document_name;
            if (!docId) return;
            this.updatingDocId = docId;
            try {
                const res = await window.BergagAPI.patch(
                    `/api/tenders/${this.portalId}/ai-v3/documents/${encodeURIComponent(docId)}`,
                    {
                        document_name: doc.document_name,
                        category: category || doc.document_category || 'submission',
                        requirement_status: doc.requirement_status || 'UNKNOWN',
                        evidence_status: newStatus,
                    }
                );
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.success) {
                    doc.evidence_status = newStatus;
                    if (data.report) {
                        this.report = data.report;
                    }
                    Alpine.store('app')?.showToast?.(
                        data.reassessed
                            ? 'Statut mis à jour — verdict & préparation recalculés (0 coût IA).'
                            : 'Statut documentaire enregistré.',
                        'success'
                    );
                } else {
                    Alpine.store('app')?.showToast?.(data.detail || 'Échec de mise à jour.', 'error');
                }
            } catch (e) {
                Alpine.store('app')?.showToast?.('Erreur réseau.', 'error');
            } finally {
                this.updatingDocId = null;
            }
        },

        downloadJson() {
            const payload = this.report || this.aoBrief;
            if (!payload) return;
            const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json;charset=utf-8' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `bergag_analyse_v3_${this.portalId}.json`;
            a.click();
            URL.revokeObjectURL(a.href);
        },

        downloadMarkdown() {
            const md = this.aoBrief?.summary || '';
            if (!md) return;
            const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `bergag_analyse_${this.portalId}.md`;
            a.click();
            URL.revokeObjectURL(a.href);
        },

        exportPdf(mode = 'full') {
            const profile = encodeURIComponent(Alpine.store('app')?.currentUser?.default_profile || '');
            const url = `/api/tenders/${this.portalId}/export-pdf?mode=${encodeURIComponent(mode)}&profile_name=${profile}&margin_pct=${encodeURIComponent(this.targetMarginPct || 25)}`;
            window.open(url, '_blank', 'noopener');
        },
    };
}
