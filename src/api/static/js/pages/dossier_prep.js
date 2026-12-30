/**
 * Page controller for /dossier/{portal_id}/preparer (Interactive Bid Preparation Studio).
 */
function dossierPrepPage(portalId) {
    return {
        portalId,
        loading: true,
        saving: false,
        _savedSnapshot: '',
        get isDirty() {
            if (!this._savedSnapshot || this.loading) return false;
            try { return JSON.stringify(this.prep) !== this._savedSnapshot; } catch (_) { return false; }
        },
        analyzing: false,
        downloading: '',
        error: '',
        activeTab: 'checklist',
        checklistFilter: 'all',
        syncingAnalysis: false,

        tender: null,
        companyProfile: {},
        aiConfigured: false,
        prep: {
            checklist: [],
            sourcing_items: [],
            profiles_needed: [],
            equipment_needed: [],
            analysis_meta: {},
            notes: '',
        },
        readiness: {
            confidence_pct: 0,
            is_ready_to_submit: false,
            blocking_count: 0,
            blockers: [],
            checklist_done: 0,
            checklist_total: 0,
            cv_done: 0,
            cv_total: 0,
            eq_done: 0,
            eq_total: 0,
            exceeds_art91: false,
            missing_company_fields: [],
            financials: {
                total_cost_ht: 0,
                total_sell_ht: 0,
                total_sell_ttc: 0,
                margin_mad: 0,
                margin_pct: 0,
                sourcing_ready_count: 0,
                sourcing_total_count: 0,
            },
        },

        // Modals / helpers
        showPromptModal: false,
        extractionPrompt: '',
        pastedJson: '',
        importingJson: false,

        // Mobile-first UI state
        headerMenuOpen: false,
        blockersOpen: false,
        showAddCheck: false,
        showAddItem: false,
        showAddCv: false,
        showAddEq: false,
        expandedChecks: {},
        expandedSourcingNotes: {},
        openSourcingMenuId: null,

        newCheckTitle: '',
        newCheckCat: 'technique',
        newCheckBlocking: true,

        newItemDes: '',
        newItemSpecs: '',
        newItemQty: 1,
        newItemUnit: 'U',

        newCvRole: '',
        newCvDiploma: '',
        newCvYears: 3,
        hubPersonnel: [],
        hubPersonnelLoaded: false,
        loadingHubPersonnel: false,
        showHubPersonnelPicker: false,
        // Document Round-Trip (Uploaded modified/signed deliverables & v+1 replace)
        tenderDocsByType: {},
        uploadingSlotType: null,
        slotVersionsModal: null,
        deliverableCards: [
            { docType: 'devis_xlsx', code: 'bpde', icon: '📊', title: 'Devis / Bordereau (.XLSX)', desc: 'Excel formules auto (achat, marge %, P.U HT, TVA, TTC).', ext: '.XLSX', fname: 'Devis_Bordereau', primary: true },
            { docType: 'devis_docx', code: 'devis_bdc', icon: '📝', title: 'Devis Officiel (.DOCX)', desc: 'Word en-tête société, montant TTC en chiffres et lettres.', ext: '.DOCX', fname: 'Devis_Officiel', primary: false },
            { docType: 'declaration_docx', code: 'declaration_honneur', icon: '🛡️', title: "Déclaration sur l'Honneur", desc: 'Décret 2-22-431, pré-remplie (RC, ICE, CNSS, Patente).', ext: '.DOCX', fname: 'Declaration_Honneur', primary: false },
            { docType: 'acte_docx', code: 'acte_engagement', icon: '✍️', title: "Acte d'Engagement (AE)", desc: 'Montant TTC concordant, RIB bancaire et mention légale.', ext: '.DOCX', fname: 'Acte_Engagement', primary: false },
            { docType: 'technique_docx', code: 'technical_offer', icon: '📘', title: 'Dossier Technique & CVs', desc: 'Alignement profils/CVs, moyens matériels et conformité.', ext: '.DOCX', fname: 'Dossier_Technique_CVs', primary: false },
        ],

        newEqName: '',
        newEqSpecs: '',
        newEqQty: 1,

        timeline: null,
        activeReminders: [],
        timelineOpen: false,
        armingReminders: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (ok) {
                await Promise.all([this.fetchPreparation(), this.loadTenderUploadedDocs()]);
            }
        },

        async fetchPreparation() {
            this.loading = true;
            this.error = '';
            try {
                const res = await window.BergagAPI.get(`/api/dossier/${this.portalId}/preparer`);
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    this.error = err.detail || (
                        res.status === 404
                            ? `Consultation #${this.portalId} introuvable.`
                            : `Erreur serveur (${res.status}) lors du chargement de la préparation.`
                    );
                    return;
                }
                const data = await res.json();
                this.tender = data.tender;
                this.companyProfile = data.company_profile || {};
                this.aiConfigured = !!data.ai_configured;
                this.prep = data.preparation || this.prep;
                this.readiness = data.readiness || this.readiness;
                this.timeline = data.timeline || null;
                this.activeReminders = data.active_reminders || [];
                try { this._savedSnapshot = JSON.stringify(this.prep); } catch (_) { this._savedSnapshot = ''; }
            } catch (e) {
                this.error = 'Erreur réseau lors du chargement de la préparation.';
            } finally {
                this.loading = false;
            }
        },

        formatMadAmount(val) {
            const num = Math.round((Number(val) || 0) * 100) / 100;
            const decimals = Number.isInteger(num) ? 0 : 2;
            return num.toLocaleString('fr-FR', {
                minimumFractionDigits: decimals,
                maximumFractionDigits: 2,
            }) + ' DH';
        },

        switchTab(tab) {
            this.activeTab = tab;
            this.headerMenuOpen = false;
            this.openSourcingMenuId = null;
            window.scrollTo({ top: 0, behavior: 'smooth' });
        },

        async armReminders() {
            if (this.armingReminders) return;
            this.armingReminders = true;
            try {
                const res = await window.BergagAPI.post(`/api/dossier/${this.portalId}/preparer/arm-reminders`, {});
                if (res.ok) {
                    const data = await res.json();
                    this.timeline = data.timeline || this.timeline;
                    this.activeReminders = data.reminders || this.activeReminders;
                    this.timelineOpen = true;
                    const msg = data.skipped_terminal
                        ? 'Dossier clôturé ou annulé : aucun rappel programmé.'
                        : (data.created > 0
                            ? `${data.created} rappel(s) critique(s) activé(s) (in-app & email).`
                            : 'Tous les rappels critiques sont déjà actifs.');
                    if (window.Alpine?.store('toast')) window.Alpine.store('toast').show(msg, 'success');
                }
            } catch (_) {
                if (window.Alpine?.store('toast')) window.Alpine.store('toast').show('Erreur lors de l’activation des rappels.', 'error');
            } finally {
                this.armingReminders = false;
            }
        },

        jumpToBlocker(blk) {
            const txt = String(blk || '').toLowerCase();
            if (/cv|profil|intervenant|équipe/.test(txt)) {
                this.switchTab('cvs');
            } else if (/matériel|engin|équipement/.test(txt)) {
                this.switchTab('equipment');
            } else if (/sourcing|prix|achat|devis|art\.?\s*91|article/.test(txt)) {
                this.switchTab('sourcing');
            } else if (/entreprise|rc|ice|cnss|patente|rib|document/.test(txt)) {
                this.switchTab('docs');
            } else {
                this.switchTab('checklist');
            }
            this.blockersOpen = false;
        },

        recomputeLocalFinancials() {
            let costHt = 0;
            let sellHt = 0;
            let sellTtc = 0;
            let readyCount = 0;

            for (const it of (this.prep.sourcing_items || [])) {
                const qty = Number(it.quantity) || 0;
                const buy = Number(it.buy_price_ht) || 0;
                const margin = it.margin_pct !== undefined && it.margin_pct !== null ? Number(it.margin_pct) : 25;
                const tva = it.tva_rate !== undefined && it.tva_rate !== null ? Number(it.tva_rate) : 20;

                if (buy > 0) {
                    it.sell_price_ht = Math.round(buy * (1 + margin / 100) * 100) / 100;
                }
                const unitSell = Number(it.sell_price_ht) || 0;
                const lineHt = qty * unitSell;
                costHt += qty * buy;
                sellHt += lineHt;
                sellTtc += lineHt * (1 + tva / 100);
                if (['stock', 'quoted', 'ordered'].includes(it.source_mode) || unitSell > 0) {
                    readyCount += 1;
                }
            }
            const marginMad = sellHt - costHt;
            this.readiness.financials = {
                total_cost_ht: Math.round(costHt * 100) / 100,
                total_sell_ht: Math.round(sellHt * 100) / 100,
                total_sell_ttc: Math.round(sellTtc * 100) / 100,
                margin_mad: Math.round(marginMad * 100) / 100,
                margin_pct: costHt > 0 ? Math.round((marginMad / costHt) * 1000) / 10 : 0,
                sourcing_ready_count: readyCount,
                sourcing_total_count: (this.prep.sourcing_items || []).length,
            };
            this.readiness.exceeds_art91 = (this.tender?.source_type === 'bdc') && (sellTtc > 500000);
        },

        async savePreparation(silent = false) {
            this.saving = true;
            this.recomputeLocalFinancials();
            try {
                const res = await window.BergagAPI.put(`/api/dossier/${this.portalId}/preparer`, this.prep);
                const data = await res.json();
                if (res.ok) {
                    this.prep = data.preparation;
                    this.readiness = data.readiness;
                    try { this._savedSnapshot = JSON.stringify(this.prep); } catch (_) { this._savedSnapshot = ''; }
                    if (!silent) {
                        Alpine.store('app').showToast(data.message || 'Préparation enregistrée.', 'success');
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sauvegarde.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau sauvegarde.', 'error');
            } finally {
                this.saving = false;
            }
        },

        async toggleCheckItem(item, newStatus = null) {
            const next = newStatus || (item.status === 'done' ? 'todo' : 'done');
            item.status = next;
            await this.savePreparation(true);
        },

        async addCheckItem() {
            const title = (this.newCheckTitle || '').trim();
            if (!title) return;
            const isOpt = this.newCheckCat === 'optionnel' || this.newCheckCat === 'apres_attribution';
            this.prep.checklist.push({
                id: 'chk_' + Math.random().toString(36).slice(2, 10),
                category: this.newCheckCat,
                title,
                description: isOpt ? 'Document optionnel / à confirmer après échange client.' : '',
                blocking: isOpt ? false : !!this.newCheckBlocking,
                optional: isOpt,
                status: 'todo',
                owner: '',
                notes: '',
            });
            this.newCheckTitle = '';
            await this.savePreparation(true);
        },

        async removeCheckItem(idx) {
            this.prep.checklist.splice(idx, 1);
            await this.savePreparation(true);
        },

        async syncFromAnalysis() {
            if (this.syncingAnalysis) return;
            this.syncingAnalysis = true;
            try {
                const res = await window.BergagAPI.post(`/api/dossier/${this.portalId}/preparer/sync-from-analysis`, {});
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.success) {
                    if (data.preparation) this.prep = data.preparation;
                    if (data.readiness) this.readiness = data.readiness;
                    Alpine.store('app')?.showToast?.(data.message || 'Synchronisé avec l’analyse IA.', 'success');
                } else {
                    Alpine.store('app')?.showToast?.(data.detail || 'Synchronisation impossible.', 'warning');
                }
            } catch {
                Alpine.store('app')?.showToast?.('Erreur réseau lors de la synchronisation.', 'error');
            } finally {
                this.syncingAnalysis = false;
            }
        },

        getTemplateDownloadUrl(docType) {
            if (!docType) return '';
            return `/api/dossier/${this.portalId}/preparer/download/${docType}`;
        },

        get filteredChecklist() {
            const list = this.prep.checklist || [];
            if (this.checklistFilter === 'all') return list;
            if (this.checklistFilter === 'todo') return list.filter(c => c.status !== 'done' && c.status !== 'na');
            if (this.checklistFilter === 'blockers') return list.filter(c => c.blocking && c.status !== 'done' && c.status !== 'na');
            if (this.checklistFilter === 'optional') return list.filter(c => c.optional || c.category === 'optionnel' || c.category === 'apres_attribution');
            if (this.checklistFilter === 'ai_v3') return list.filter(c => c.source === 'ai_v3');
            return list.filter(c => c.category === this.checklistFilter);
        },

        async addSourcingItem() {
            const des = (this.newItemDes || '').trim();
            if (!des) return;
            const q = encodeURIComponent(`${des} fournisseur grossiste Maroc`);
            const qt = encodeURIComponent(`${des} ${this.newItemSpecs || ''} fiche technique prix`);
            this.prep.sourcing_items.push({
                id: 'src_' + Math.random().toString(36).slice(2, 10),
                item_order: (this.prep.sourcing_items || []).length + 1,
                designation: des,
                specs: (this.newItemSpecs || '').trim(),
                unit: (this.newItemUnit || 'U').trim(),
                quantity: Number(this.newItemQty) || 1,
                tva_rate: 20,
                source_mode: 'to_source',
                supplier_name: '',
                supplier_url: '',
                buy_price_ht: 0,
                margin_pct: 25,
                sell_price_ht: 0,
                search_links: {
                    google_morocco: `https://www.google.com/search?q=${q}`,
                    google_datasheet: `https://www.google.com/search?q=${qt}`,
                    alibaba: `https://www.alibaba.com/trade/search?SearchText=${encodeURIComponent(des)}`,
                },
                notes: '',
            });
            this.newItemDes = '';
            this.newItemSpecs = '';
            this.newItemQty = 1;
            await this.savePreparation(true);
        },

        async removeSourcingItem(idx) {
            this.prep.sourcing_items.splice(idx, 1);
            await this.savePreparation(true);
        },

        linkedinUrl(role, diploma) {
            const loc = this.tender?.execution_location || 'Maroc';
            const q = [role || '', diploma || '', loc].filter(Boolean).join(' ');
            return `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(q)}`;
        },

        async addProfileCv() {
            const role = (this.newCvRole || '').trim();
            if (!role) return;
            const diploma = (this.newCvDiploma || '').trim();
            this.prep.profiles_needed.push({
                id: 'cv_' + Math.random().toString(36).slice(2, 10),
                role,
                requirement: 'Ajouté pour alignement dossier technique',
                min_years: Number(this.newCvYears) || 3,
                diploma,
                source_mode: 'freelance_to_find',
                candidate_name: '',
                candidate_rate_mad: 0,
                linkedin_query: this.linkedinUrl(role, diploma),
                cv_ready: false,
                notes: '',
            });
            this.newCvRole = '';
            this.newCvDiploma = '';
            await this.savePreparation(true);
        },

        async removeProfileCv(idx) {
            this.prep.profiles_needed.splice(idx, 1);
            await this.savePreparation(true);
        },

        async toggleHubPersonnelPicker() {
            this.showHubPersonnelPicker = !this.showHubPersonnelPicker;
            if (this.showHubPersonnelPicker && !this.hubPersonnelLoaded) {
                await this.loadHubPersonnel();
            }
        },

        async loadHubPersonnel() {
            if (this.loadingHubPersonnel) return;
            this.loadingHubPersonnel = true;
            try {
                const res = await fetch('/api/documents/entities', { credentials: 'same-origin' });
                if (res.ok) {
                    const data = await res.json();
                    this.hubPersonnel = Array.isArray(data.personnel) ? data.personnel : [];
                    this.hubPersonnelLoaded = true;
                }
            } catch {
                this.hubPersonnel = [];
            } finally {
                this.loadingHubPersonnel = false;
            }
        },

        async importHubPersonToCv(person) {
            if (!person) return;
            if (!Array.isArray(this.prep.profiles_needed)) this.prep.profiles_needed = [];
            // If an unassigned slot exists, fill it; otherwise append a new internal expert entry
            const emptySlot = this.prep.profiles_needed.find((c) => !c.candidate_name);
            if (emptySlot) {
                emptySlot.candidate_name = person.name || '';
                emptySlot.source_mode = 'internal';
                emptySlot.cv_ready = true;
                emptySlot.hub_person_id = person.id;
            } else {
                const role = person.role_title || person.kind || 'Expert interne';
                this.prep.profiles_needed.push({
                    id: 'cv_' + Math.random().toString(36).slice(2, 10),
                    role,
                    requirement: 'Importé depuis le Coffre RH (Personnel clé)',
                    min_years: 3,
                    diploma: '',
                    source_mode: 'internal',
                    candidate_name: person.name || '',
                    candidate_rate_mad: 0,
                    linkedin_query: this.linkedinUrl(role, ''),
                    cv_ready: true,
                    hub_person_id: person.id,
                    notes: '',
                });
            }
            await this.savePreparation(true);
            Alpine.store('app')?.showToast?.(`${person.name} ajouté(e) depuis le Coffre RH.`, 'success');
        },

        async loadTenderUploadedDocs() {
            try {
                const res = await fetch(`/api/documents/items?portal_id=${this.portalId}`, { credentials: 'same-origin' });
                if (!res.ok) return;
                const data = await res.json();
                const map = {};
                for (const d of (data.documents || [])) {
                    if (d.document_type_code && !map[d.document_type_code]) {
                        map[d.document_type_code] = d;
                    }
                }
                this.tenderDocsByType = map;
            } catch {}
        },

        async uploadModifiedDeliverable(code, title, ev) {
            const file = ev?.target?.files?.[0];
            if (!file) return;
            this.uploadingSlotType = code;
            try {
                const existing = this.tenderDocsByType[code];
                const fd = new FormData();
                fd.append('file', file);
                fd.append('document_type_code', code);
                fd.append('title', `${title} — #${this.portalId}`);
                fd.append('is_tender_specific', 'true');
                fd.append('source_portal_id', String(this.portalId));
                if (existing?.id) {
                    fd.append('replace_document_id', existing.id);
                }
                const res = await fetch('/api/documents/upload', { method: 'POST', credentials: 'same-origin', body: fd });
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app')?.showToast?.(err.detail || 'Erreur lors du téléversement.', 'error');
                    return;
                }
                await this.loadTenderUploadedDocs();
                window.dispatchEvent(new CustomEvent('hub-vault-updated', { detail: { portalId: this.portalId } }));
                const vnum = this.tenderDocsByType[code]?.current_version?.version_number || 1;
                Alpine.store('app')?.showToast?.(`${title} enregistré (v${vnum}) et prioritaire dans le Pack Final.`, 'success');
            } catch {
                Alpine.store('app')?.showToast?.('Erreur réseau pendant le téléversement.', 'error');
            } finally {
                this.uploadingSlotType = null;
                if (ev?.target) ev.target.value = '';
            }
        },

        async openSlotVersions(code, title) {
            const doc = this.tenderDocsByType[code];
            if (!doc?.id) return;
            try {
                const res = await fetch(`/api/documents/items/${doc.id}/versions`, { credentials: 'same-origin' });
                if (!res.ok) return;
                const data = await res.json();
                this.slotVersionsModal = {
                    docId: doc.id,
                    title,
                    versions: Array.isArray(data.versions) ? data.versions : [],
                };
            } catch {}
        },

        async addEquipment() {
            const name = (this.newEqName || '').trim();
            if (!name) return;
            this.prep.equipment_needed.push({
                id: 'eq_' + Math.random().toString(36).slice(2, 10),
                name,
                specs: (this.newEqSpecs || '').trim() || 'Conforme CPS',
                quantity: Number(this.newEqQty) || 1,
                source_mode: 'rent_or_buy',
                supplier_name: '',
                unit_cost_ht: 0,
                notes: '',
            });
            this.newEqName = '';
            this.newEqSpecs = '';
            this.newEqQty = 1;
            await this.savePreparation(true);
        },

        async removeEquipment(idx) {
            this.prep.equipment_needed.splice(idx, 1);
            await this.savePreparation(true);
        },

        async runAiAnalyze(mode = 'auto') {
            this.analyzing = true;
            try {
                const res = await window.BergagAPI.post(`/api/dossier/${this.portalId}/preparer/analyze?mode=${mode}`);
                const data = await res.json();
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Erreur analyse.', 'error');
                    return;
                }
                if (data.mode === 'ai_applied') {
                    this.prep = data.preparation;
                    this.readiness = data.readiness;
                    try { this._savedSnapshot = JSON.stringify(this.prep); } catch (_) { this._savedSnapshot = ''; }
                    Alpine.store('app').showToast(data.message || 'Analyse IA appliquée.', 'success');
                } else {
                    this.extractionPrompt = data.prompt || '';
                    this.showPromptModal = true;
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau analyse.', 'error');
            } finally {
                this.analyzing = false;
            }
        },

        async copyExtractionPrompt() {
            if (!this.extractionPrompt) return;
            try {
                await navigator.clipboard.writeText(this.extractionPrompt);
                Alpine.store('app').showToast('Trame IA copiée — collez-la dans ChatGPT/Claude/Gemini.', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Copie manuelle requise.', 'warning');
            }
        },

        async importPastedJson() {
            if (!(this.pastedJson || '').trim()) return;
            this.importingJson = true;
            try {
                const res = await window.BergagAPI.post(`/api/dossier/${this.portalId}/preparer/import-json`, {
                    raw_json: this.pastedJson,
                });
                const data = await res.json();
                if (res.ok) {
                    this.prep = data.preparation;
                    this.readiness = data.readiness;
                    try { this._savedSnapshot = JSON.stringify(this.prep); } catch (_) { this._savedSnapshot = ''; }
                    this.pastedJson = '';
                    this.showPromptModal = false;
                    Alpine.store('app').showToast(data.message || 'Exigences importées !', 'success');
                } else {
                    Alpine.store('app').showToast(data.detail || 'JSON invalide.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur import JSON.', 'error');
            } finally {
                this.importingJson = false;
            }
        },

        async resetPreparation() {
            if (!confirm('Réinitialiser la checklist et le sourcing selon les données brutes de la consultation ?')) return;
            try {
                const res = await window.BergagAPI.post(`/api/dossier/${this.portalId}/preparer/reset`);
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.prep = data.preparation;
                    this.readiness = data.readiness;
                    try { this._savedSnapshot = JSON.stringify(this.prep); } catch (_) { this._savedSnapshot = ''; }
                    Alpine.store('app').showToast('Préparation réinitialisée.', 'info');
                } else {
                    Alpine.store('app').showToast(data.detail || `Erreur réinitialisation (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réinitialisation.', 'error');
            }
        },

        async downloadDoc(docType, defaultName, itemId = null) {
            this.downloading = docType + (itemId || '');
            try {
                await this.savePreparation(true);
                const qs = itemId ? `?item_id=${encodeURIComponent(itemId)}` : '';
                const res = await window.BergagAPI.get(`/api/dossier/${this.portalId}/preparer/download/${docType}${qs}`);
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Erreur génération document.', 'error');
                    return;
                }
                const blob = await res.blob();
                const url = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = url;
                a.download = defaultName;
                document.body.appendChild(a);
                a.click();
                a.remove();
                URL.revokeObjectURL(url);
                Alpine.store('app').showToast(`Document téléchargé : ${defaultName}`, 'success');
                if (
                    window.MostacharMascot
                    && (docType === 'pack_enveloppes_zip' || docType === 'pack_internal_zip')
                ) {
                    window.MostacharMascot.celebrate({
                        state: 'signing',
                        title: docType === 'pack_enveloppes_zip' ? 'Pack Soumission prêt à vérifier' : 'Pack Interne généré',
                        subtitle: `${defaultName} téléchargé. Vérifiez chaque pièce avant dépôt officiel (indicatif).`,
                        durationMs: 5600,
                        ctaLabel: 'Compris',
                    });
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau génération document.', 'error');
            } finally {
                this.downloading = '';
            }
        },

        async markBiddedInPipeline() {
            try {
                await this.savePreparation(true);
                const res = await window.BergagAPI.post('/api/actions', {
                    profile_id: window.BergagAPI?.getActiveProfile ? (window.BergagAPI.getActiveProfile('') || null) : null,
                    tender_id: this.portalId,
                    action: 'in_preparation',
                    bid_amount_mad: Number(this.readiness?.financials?.total_sell_ttc || 0),
                    user_notes: `Confiance ${this.readiness.confidence_pct}% (${this.readiness.checklist_done}/${this.readiness.checklist_total} checklist)`,
                    tender_metadata: {
                        reference: this.tender?.reference || '',
                        title: this.tender?.title || '',
                        buyer_name: this.tender?.buyer_name || '',
                        source_type: this.tender?.source_type || 'bdc',
                    },
                });
                if (res.ok) {
                    Alpine.store('app').showToast('Montant & statut synchronisés dans Mes Dossiers !', 'success');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur sync Mes Dossiers.', 'error');
            }
        },
    };
}
