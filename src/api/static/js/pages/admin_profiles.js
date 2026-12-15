/**
 * Page controller for /admin/profils (Declarative YAML Sector Profiles Studio).
 */
function adminProfilesPage() {
    return {
        availableProfiles: [],
        selectedProfile: window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile('') : (localStorage.getItem('bergag_selected_profile') || ''),
        statusFilter: 'all',
        loading: false,
        saving: false,

        // Art. 91 YAML Mappings Modal state
        art91Open: false,
        art91Loading: false,
        art91Tab: 'authorities',
        art91Catalog: {},
        art91Authorities: {},
        art91Natures: {},
        art91RawYaml: '',
        newAuthBuyer: '',
        newAuthScope: '',
        newNatRaw: '',
        newNatCode: '',
        art91Requests: [],
        art91AiPrompt: '',

        // Create / Clone Modal state
        createOpen: false,
        createForm: {
            template_profile_id: '',
            profile_name: '',
            id: '',
            icon: '🏷️',
            description: '',
            is_active: true,
            scoring_mode: 'cascade_only',
            categories: ['Fournitures', 'Services', 'Travaux'],
            positive_keywords: '',
            negative_keywords: '',
            min_amount_mad: 5000,
            max_amount_mad: 500000,
            default_margin_pct: 25,
            default_tva_rate: 20,
            radar_enabled: true,
            radar_short_label: '',
        },

        // Edit Modal state (Params + Raw YAML)
        editOpen: false,
        editTab: 'params',
        editingProfileId: '',
        editingRawYaml: '',
        editForm: {
            profile_name: '',
            icon: '🏷️',
            is_active: true,
            description: '',
            scoring_mode: 'cascade_only',
            categories: ['Fournitures', 'Services', 'Travaux'],
            positive_keywords: '',
            negative_keywords: '',
            min_amount_mad: 5000,
            max_amount_mad: 500000,
            default_margin_pct: 25,
            default_tva_rate: 20,
            ai_engine_weight: 0.0,
            cascade_weight: 1.0,
            radar_enabled: true,
            radar_display_label: '',
            radar_short_label: '',
        },

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await this.fetchProfiles();
            }
        },

        get sectorProfiles() {
            return (this.availableProfiles || []).filter((p) => p.id !== 'all');
        },

        get activeProfilesCount() {
            return this.sectorProfiles.filter((p) => p.is_active !== false).length;
        },

        get inactiveProfilesCount() {
            return this.sectorProfiles.filter((p) => p.is_active === false).length;
        },

        get filteredProfiles() {
            const list = this.sectorProfiles;
            if (this.statusFilter === 'active') return list.filter((p) => p.is_active !== false);
            if (this.statusFilter === 'inactive') return list.filter((p) => p.is_active === false);
            return list;
        },

        async fetchProfiles() {
            this.loading = true;
            try {
                const res = await window.BergagAPI.get('/api/profiles?include_inactive=true');
                if (res.ok) {
                    this.availableProfiles = await res.json();
                }
            } catch (e) {
                console.error('Error fetching profiles:', e);
                Alpine.store('app').showToast('Erreur lors du chargement des profils YAML.', 'error');
            } finally {
                this.loading = false;
            }
        },

        activateProfile(profileId) {
            this.selectedProfile = profileId;
            if (window.BergagAPI?.setActiveProfile) {
                window.BergagAPI.setActiveProfile(profileId);
            } else {
                localStorage.setItem('bergag_selected_profile', profileId);
            }
            window.location.href = `/?profile=${encodeURIComponent(profileId)}`;
        },

        async toggleProfileStatus(prof, targetState) {
            if (!prof || !prof.id) return;
            this.saving = true;
            try {
                const res = await window.BergagAPI.request(`/api/profiles/${encodeURIComponent(prof.id)}/status`, {
                    method: 'PATCH',
                    body: JSON.stringify({ is_active: Boolean(targetState) }),
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Statut YAML mis à jour.', 'success');
                    await this.fetchProfiles();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur changement de statut.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        suggestSlug(name) {
            return String(name || '')
                .normalize('NFD')
                .replace(/[\u0300-\u036f]/g, '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, '_')
                .replace(/^_+|_+$/g, '')
                .slice(0, 48);
        },

        onCreateNameChange() {
            if (!this._manualSlugEdited) {
                this.createForm.id = this.suggestSlug(this.createForm.profile_name);
            }
        },

        _manualSlugEdited: false,

        async openCreateModal(templateId = '') {
            this._manualSlugEdited = false;
            this.createForm = {
                template_profile_id: templateId || '',
                profile_name: '',
                id: '',
                icon: '🏷️',
                description: '',
                is_active: true,
                scoring_mode: 'cascade_only',
                categories: ['Fournitures', 'Services', 'Travaux'],
                positive_keywords: '',
                negative_keywords: '',
                min_amount_mad: 5000,
                max_amount_mad: 500000,
                default_margin_pct: 25,
                default_tva_rate: 20,
                radar_enabled: true,
                radar_short_label: '',
            };
            if (templateId) {
                await this.applyCreateTemplate(templateId);
            }
            this.createOpen = true;
        },

        async applyCreateTemplate(templateId) {
            if (!templateId) return;
            try {
                const res = await window.BergagAPI.get(`/api/profiles/${encodeURIComponent(templateId)}`);
                if (!res.ok) return;
                const d = await res.json();
                this.createForm.icon = d.icon || '🏷️';
                this.createForm.scoring_mode = d.scoring_mode || 'cascade_only';
                this.createForm.categories = Array.isArray(d.macro_filters?.categories)
                    ? [...d.macro_filters.categories]
                    : ['Fournitures', 'Services', 'Travaux'];
                this.createForm.min_amount_mad = d.macro_filters?.financial_bands?.min_amount_mad ?? 5000;
                this.createForm.max_amount_mad = d.macro_filters?.financial_bands?.max_amount_mad ?? 500000;
                this.createForm.default_margin_pct = d.pricing_defaults?.default_margin_pct ?? 25;
                this.createForm.default_tva_rate = d.pricing_defaults?.default_tva_rate ?? 20;
                this.createForm.negative_keywords = (d.negative_constraints?.keywords || []).join(', ');
                this.createForm.radar_enabled = d.radar?.enabled !== false;
                if (!this.createForm.profile_name) {
                    this.createForm.profile_name = `${d.profile_name} (Variante)`;
                    this.createForm.id = `${this.suggestSlug(templateId)}_custom`;
                }
            } catch (e) {}
        },

        toggleCreateCategory(cat) {
            const idx = this.createForm.categories.indexOf(cat);
            if (idx >= 0) {
                if (this.createForm.categories.length > 1) this.createForm.categories.splice(idx, 1);
            } else {
                this.createForm.categories.push(cat);
            }
        },

        toggleEditCategory(cat) {
            const idx = this.editForm.categories.indexOf(cat);
            if (idx >= 0) {
                if (this.editForm.categories.length > 1) this.editForm.categories.splice(idx, 1);
            } else {
                this.editForm.categories.push(cat);
            }
        },

        async submitCreateProfile() {
            const name = (this.createForm.profile_name || '').trim();
            if (!name) {
                Alpine.store('app').showToast('Nom du secteur obligatoire.', 'warning');
                return;
            }
            this.saving = true;
            try {
                const payload = {
                    profile_name: name,
                    id: (this.createForm.id || '').trim() || undefined,
                    template_profile_id: this.createForm.template_profile_id || undefined,
                    icon: (this.createForm.icon || '🏷️').trim(),
                    description: (this.createForm.description || '').trim() || undefined,
                    is_active: Boolean(this.createForm.is_active),
                    scoring_mode: this.createForm.scoring_mode,
                    categories: [...this.createForm.categories],
                    positive_keywords: this.createForm.positive_keywords,
                    negative_keywords: this.createForm.negative_keywords,
                    macro_filters: {
                        categories: [...this.createForm.categories],
                        prestation_types: [],
                        geographic_coverage: { mode: 'national' },
                        financial_bands: {
                            min_amount_mad: Number(this.createForm.min_amount_mad || 0),
                            max_amount_mad: Number(this.createForm.max_amount_mad || 500000),
                        },
                        minimum_deadline_hours: 24,
                    },
                    pricing_defaults: {
                        default_margin_pct: Number(this.createForm.default_margin_pct ?? 25),
                        min_margin_pct: 10,
                        max_margin_pct: 55,
                        default_logistics_mad: 1500,
                        default_tva_rate: Number(this.createForm.default_tva_rate ?? 20),
                        default_base_cost_ht: 25000,
                    },
                    radar: {
                        enabled: Boolean(this.createForm.radar_enabled),
                        display_label: name,
                        short_label: (this.createForm.radar_short_label || name).trim().slice(0, 24),
                    },
                };
                const res = await window.BergagAPI.post('/api/profiles', payload);
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.createOpen = false;
                    Alpine.store('app').showToast(data.message || 'Profil YAML créé.', 'success');
                    this.statusFilter = payload.is_active ? 'active' : 'inactive';
                    await this.fetchProfiles();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur création YAML.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la création.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async openEditModal(prof) {
            if (!prof || !prof.id) return;
            this.editingProfileId = prof.id;
            this.editTab = 'params';
            this.editOpen = true;
            try {
                const res = await window.BergagAPI.get(`/api/profiles/${encodeURIComponent(prof.id)}/yaml`);
                if (!res.ok) {
                    Alpine.store('app').showToast('Impossible de lire le fichier YAML.', 'error');
                    this.editOpen = false;
                    return;
                }
                const data = await res.json();
                this.editingRawYaml = data.yaml_content || '';
                const p = data.profile || {};
                this.editForm = {
                    profile_name: p.profile_name || '',
                    icon: p.icon || '🏷️',
                    is_active: p.is_active !== false,
                    description: p.description || '',
                    scoring_mode: p.scoring_mode || 'cascade_only',
                    categories: Array.isArray(p.macro_filters?.categories) ? [...p.macro_filters.categories] : ['Fournitures'],
                    positive_keywords: '',
                    negative_keywords: (p.negative_constraints?.keywords || []).join(', '),
                    min_amount_mad: p.macro_filters?.financial_bands?.min_amount_mad ?? 5000,
                    max_amount_mad: p.macro_filters?.financial_bands?.max_amount_mad ?? 500000,
                    default_margin_pct: p.pricing_defaults?.default_margin_pct ?? 25,
                    default_tva_rate: p.pricing_defaults?.default_tva_rate ?? 20,
                    ai_engine_weight: p.scoring_weights?.ai_engine_weight ?? 0,
                    cascade_weight: p.scoring_weights?.cascade_weight ?? 1,
                    radar_enabled: p.radar?.enabled !== false,
                    radar_display_label: p.radar?.display_label || '',
                    radar_short_label: p.radar?.short_label || '',
                };
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement YAML.', 'error');
                this.editOpen = false;
            }
        },

        async saveEditedParams() {
            this.saving = true;
            try {
                const curRes = await window.BergagAPI.get(`/api/profiles/${encodeURIComponent(this.editingProfileId)}`);
                const cur = curRes.ok ? await curRes.json() : {};
                const payload = {
                    profile_name: this.editForm.profile_name,
                    icon: this.editForm.icon,
                    is_active: Boolean(this.editForm.is_active),
                    description: this.editForm.description,
                    scoring_mode: this.editForm.scoring_mode,
                    macro_filters: {
                        ...(cur.macro_filters || {}),
                        categories: [...this.editForm.categories],
                        financial_bands: {
                            min_amount_mad: Number(this.editForm.min_amount_mad ?? 5000),
                            max_amount_mad: Number(this.editForm.max_amount_mad ?? 500000),
                        },
                    },
                    pricing_defaults: {
                        ...(cur.pricing_defaults || {}),
                        default_margin_pct: Number(this.editForm.default_margin_pct ?? 25),
                        default_tva_rate: Number(this.editForm.default_tva_rate ?? 20),
                    },
                    scoring_weights: {
                        ...(cur.scoring_weights || {}),
                        ai_engine_weight: Number(this.editForm.ai_engine_weight ?? 0),
                        cascade_weight: Number(this.editForm.cascade_weight ?? 1),
                    },
                    radar: {
                        ...(cur.radar || {}),
                        enabled: Boolean(this.editForm.radar_enabled),
                        display_label: (this.editForm.radar_display_label || '').trim() || null,
                        short_label: (this.editForm.radar_short_label || '').trim() || null,
                    },
                    negative_keywords: this.editForm.negative_keywords,
                };
                if ((this.editForm.positive_keywords || '').trim()) {
                    payload.positive_keywords = this.editForm.positive_keywords;
                }
                const res = await window.BergagAPI.put(`/api/profiles/${encodeURIComponent(this.editingProfileId)}`, payload);
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.editOpen = false;
                    Alpine.store('app').showToast(data.message || 'Paramètres YAML sauvegardés.', 'success');
                    await this.fetchProfiles();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur sauvegarde YAML.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async saveRawYaml() {
            this.saving = true;
            try {
                const res = await window.BergagAPI.put(`/api/profiles/${encodeURIComponent(this.editingProfileId)}/yaml`, {
                    yaml_content: this.editingRawYaml,
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.editOpen = false;
                    Alpine.store('app').showToast(data.message || 'YAML sauvegardé.', 'success');
                    await this.fetchProfiles();
                } else {
                    Alpine.store('app').showToast(data.detail || 'YAML invalide.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async deleteProfile(prof) {
            if (!prof || !prof.id) return;
            if (!window.confirm(`Supprimer définitivement le fichier ${prof.file_name || prof.id + '.yaml'} ?`)) {
                return;
            }
            this.saving = true;
            try {
                const res = await window.BergagAPI.request(`/api/profiles/${encodeURIComponent(prof.id)}`, { method: 'DELETE' });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Profil supprimé.', 'success');
                    await this.fetchProfiles();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Suppression refusée.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async openArt91Modal() {
            this.art91Open = true;
            this.art91Loading = true;
            try {
                const [res, reqRes] = await Promise.all([
                    window.BergagAPI.get('/api/profiles/art91-mappings'),
                    window.BergagAPI.get('/api/profiles/art91-mappings/requests'),
                ]);
                if (!res.ok) {
                    Alpine.store('app').showToast('Impossible de charger art91_mappings.yaml.', 'error');
                    return;
                }
                const data = await res.json();
                this.art91Catalog = data.annexe4_catalog || {};
                this.art91Authorities = { ...(data.authority_scopes || {}) };
                this.art91Natures = { ...(data.legal_natures || {}) };
                this.art91RawYaml = data.yaml_content || '';
                if (reqRes.ok) {
                    const rData = await reqRes.json();
                    this.art91Requests = rData.requests || [];
                    this.art91AiPrompt = rData.ai_review_prompt || '';
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement Art. 91.', 'error');
            } finally {
                this.art91Loading = false;
            }
        },

        addArt91Authority() {
            const b = (this.newAuthBuyer || '').trim();
            const k = (this.newAuthScope || '').trim();
            if (!b || !k) return;
            this.art91Authorities = { ...this.art91Authorities, [b]: k };
            this.newAuthBuyer = '';
            this.newAuthScope = '';
        },

        removeArt91Authority(bName) {
            const next = { ...this.art91Authorities };
            delete next[bName];
            this.art91Authorities = next;
        },

        addArt91Nature() {
            const raw = (this.newNatRaw || '').trim();
            const code = (this.newNatCode || '').trim();
            if (!raw || !code) return;
            this.art91Natures = { ...this.art91Natures, [raw]: code };
            this.newNatRaw = '';
        },

        removeArt91Nature(rawStr) {
            const next = { ...this.art91Natures };
            delete next[rawStr];
            this.art91Natures = next;
        },

        async saveArt91Mappings() {
            this.saving = true;
            try {
                const body = this.art91Tab === 'yaml'
                    ? { yaml_content: this.art91RawYaml }
                    : { authority_scopes: this.art91Authorities, legal_natures: this.art91Natures };
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'art91_mappings.yaml enregistré.', 'success');
                    await this.openArt91Modal();
                } else {
                    console.error('Art. 91 YAML validation error:', data);
                    Alpine.store('app').showToast(data.detail || 'Erreur sauvegarde Art. 91.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        async saveAndSyncArt91Mappings() {
            this.saving = true;
            try {
                const body = this.art91Tab === 'yaml'
                    ? { yaml_content: this.art91RawYaml }
                    : { authority_scopes: this.art91Authorities, legal_natures: this.art91Natures };
                const saveRes = await window.BergagAPI.request('/api/profiles/art91-mappings', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                });
                const saveData = await saveRes.json().catch(() => ({}));
                if (!saveRes.ok) {
                    console.error('Art. 91 YAML validation error:', saveData);
                    Alpine.store('app').showToast(saveData.detail || 'YAML invalide — sync annulée.', 'error');
                    return;
                }
                const syncRes = await window.BergagAPI.request('/api/profiles/art91-mappings/sync', { method: 'POST' });
                const syncData = await syncRes.json().catch(() => ({}));
                if (syncRes.ok) {
                    Alpine.store('app').showToast(syncData.message || 'YAML enregistré & base synchronisée.', 'success');
                    await this.openArt91Modal();
                } else {
                    Alpine.store('app').showToast(syncData.detail || 'YAML enregistré, mais erreur lors de la sync DB.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async syncArt91Db() {
            this.saving = true;
            try {
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/sync', { method: 'POST' });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Synchronisation DB terminée.', 'success');
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur synchronisation DB.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async copyArt91AiPrompt() {
            try {
                await navigator.clipboard.writeText(this.art91AiPrompt || '');
                Alpine.store('app').showToast('Prompt IA copié dans le presse-papiers.', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Copie manuelle requise.', 'error');
            }
        },

        art91Unclassified: [],
        art91UnclassifiedStats: null,
        art91UnclassifiedLoading: false,
        art91MissingPrompt: '',
        art91UnclassifiedSearch: '',
        art91MissingBatchSize: 150,
        art91MissingOffset: 0,
        art91MissingScanLimit: 5000,

        get art91MissingTotalLots() {
            const total = this.art91UnclassifiedStats?.distinct || 0;
            const size = Number(this.art91MissingBatchSize) || 150;
            return Math.max(1, Math.ceil(total / size));
        },

        get art91MissingCurrentLot() {
            const size = Number(this.art91MissingBatchSize) || 150;
            return Math.floor((this.art91MissingOffset || 0) / size) + 1;
        },

        get filteredArt91Unclassified() {
            const q = (this.art91UnclassifiedSearch || '').trim().toLowerCase();
            return (this.art91Unclassified || []).filter((it) => {
                if (!q) return true;
                const hay = `${it.sample_title || ''} ${it.detail_snippet || ''} ${it.sample_buyer || ''}`.toLowerCase();
                return hay.includes(q);
            });
        },

        async changeArt91BatchSize() {
            this.art91MissingOffset = 0;
            await this.loadArt91Unclassified(true);
        },

        async prevArt91MissingLot() {
            const size = Number(this.art91MissingBatchSize) || 150;
            if (this.art91MissingOffset <= 0) return;
            this.art91MissingOffset = Math.max(0, this.art91MissingOffset - size);
            await this.loadArt91Unclassified(true);
        },

        async nextArt91MissingLot() {
            const size = Number(this.art91MissingBatchSize) || 150;
            const total = this.art91UnclassifiedStats?.distinct || 0;
            if (this.art91MissingOffset + size >= total) return;
            this.art91MissingOffset += size;
            await this.loadArt91Unclassified(true);
        },

        async loadArt91Unclassified(force = false) {
            if (this.art91UnclassifiedLoading) return;
            if (!force && this.art91UnclassifiedStats) return;
            this.art91UnclassifiedLoading = true;
            try {
                const limit = Number(this.art91MissingBatchSize) || 150;
                const offset = Math.max(0, Number(this.art91MissingOffset) || 0);
                const scanLimit = Number(this.art91MissingScanLimit) || 20000;
                const res = await window.BergagAPI.get(`/api/profiles/art91-mappings/unclassified?limit=${limit}&offset=${offset}&scan_limit=${scanLimit}`);
                if (res.ok) {
                    const d = await res.json();
                    this.art91UnclassifiedStats = {
                        total: d.total_bdc_awards || 0,
                        classified: d.classified_count || 0,
                        unclassified: d.unclassified_count || 0,
                        distinct: d.distinct_patterns_count || 0,
                        returned: d.returned_count ?? (d.items || []).length,
                        coverage_pct: d.coverage_pct ?? 0,
                    };
                    this.art91Unclassified = d.items || [];
                    this.art91MissingPrompt = d.ai_missing_prompt || '';
                } else {
                    Alpine.store('app').showToast('Impossible de charger le rapport des avis non classés.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement rapport Art. 91.', 'error');
            } finally {
                this.art91UnclassifiedLoading = false;
            }
        },

        async generateAndCopyMissingArt91Prompt() {
            if (!this.art91MissingPrompt) {
                await this.loadArt91Unclassified(true);
            }
            if (!this.art91MissingPrompt) return;
            try {
                await navigator.clipboard.writeText(this.art91MissingPrompt);
                const lotInfo = `${this.art91MissingCurrentLot}/${this.art91MissingTotalLots}`;
                Alpine.store('app').showToast(`Prompt YAML (Lot ${lotInfo}) copié !`, 'success');
            } catch (e) {
                Alpine.store('app').showToast('Prompt généré ci-dessous (copie manuelle requise).', 'info');
            }
        },

        async deleteArt91Request(reqId) {
            try {
                const res = await window.BergagAPI.request(`/api/profiles/art91-mappings/requests/${encodeURIComponent(reqId)}`, { method: 'DELETE' });
                if (res.ok) {
                    await this.openArt91Modal();
                }
            } catch (e) {
                // ignore
            }
        },
    };
}
