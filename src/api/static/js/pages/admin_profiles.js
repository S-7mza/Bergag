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
        art91Progress: { status: 'idle', pct: 0, message: '', detail: '' },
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
        art91ReviewItems: [],
        art91ReviewLoading: false,
        art91ReviewStats: null,
        art91ReviewSearch: '',
        art91ReviewProgress: {
            status: 'idle',
            pct: 0,
            message: '',
            detail: '',
            elapsed: '0.0s',
            scanned: 0,
            total: 0,
        },
        sectorSyncLoading: false,
        sectorSyncProgress: {
            status: 'idle',
            pct: 0,
            message: '',
            detail: '',
            elapsed: '0.0s',
            scanned: 0,
            total: 0,
        },
        _art91StreamTimers: {},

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
            const profSlug = String(profileId || '').trim().toLowerCase().replace(/_/g, '-');
            window.location.href = profSlug && profSlug !== 'all' ? `/offres/bdc/secteur/${encodeURIComponent(profSlug)}` : '/offres/bdc';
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


        async openArt91Modal(keepStatusBanner = false) {
            this.art91Open = true;
            this.art91Loading = true;
            if (!keepStatusBanner) {
                this.art91Progress = {
                    status: 'loading',
                    pct: 35,
                    message: 'Chargement de art91_mappings.yaml et des demandes en attente...',
                    detail: '',
                };
            }
            try {
                const [res, reqRes] = await Promise.all([
                    window.BergagAPI.get('/api/profiles/art91-mappings'),
                    window.BergagAPI.get('/api/profiles/art91-mappings/requests'),
                ]);
                if (!res.ok) {
                    const errBody = await res.json().catch(() => ({}));
                    const errMsg = errBody.detail || `Erreur HTTP ${res.status} lors du chargement de art91_mappings.yaml.`;
                    this.art91Progress = { status: 'error', pct: 100, message: 'Impossible de charger les mappings Art. 91', detail: errMsg };
                    Alpine.store('app').showToast(errMsg, 'error');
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
                if (!keepStatusBanner) {
                    this.art91Progress = {
                        status: 'success',
                        pct: 100,
                        message: 'Référentiel Art. 91 chargé',
                        detail: `${Object.keys(this.art91Authorities).length} ordonnateur(s) · ${Object.keys(this.art91Natures).length} nature(s) Annexe 4`,
                    };
                }
                if (this.art91Tab === 'unclassified') {
                    this.loadArt91Unclassified(false);
                } else if (this.art91Tab === 'review') {
                    this.loadArt91Review(false);
                }
            } catch (e) {
                this.art91Progress = {
                    status: 'error',
                    pct: 100,
                    message: 'Erreur réseau lors du chargement Art. 91',
                    detail: e?.message || 'Vérifiez la connexion serveur et réessayez.',
                };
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
            this.art91Progress = { status: 'loading', pct: 45, message: 'Validation et sauvegarde de art91_mappings.yaml...', detail: '' };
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
                    this.art91Progress = {
                        status: 'success',
                        pct: 100,
                        message: data.message || 'art91_mappings.yaml enregistré.',
                        detail: 'Fichier YAML validé et appliqué.',
                    };
                    Alpine.store('app').showToast(data.message || 'art91_mappings.yaml enregistré.', 'success');
                    await this.openArt91Modal(true);
                } else {
                    console.error('Art. 91 YAML validation error:', data);
                    const errTxt = data.detail || `Erreur HTTP ${res.status} lors de la sauvegarde YAML.`;
                    this.art91Progress = { status: 'error', pct: 100, message: 'Validation YAML refusée', detail: errTxt };
                    Alpine.store('app').showToast(errTxt, 'error');
                }
            } catch (e) {
                this.art91Progress = { status: 'error', pct: 100, message: 'Erreur réseau lors de la sauvegarde YAML', detail: e?.message || '' };
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        async saveAndSyncArt91Mappings() {
            this.saving = true;
            this.art91Progress = { status: 'loading', pct: 30, message: 'Étape 1/2 : Validation et sauvegarde du YAML...', detail: '' };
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
                    const errTxt = saveData.detail || 'YAML invalide — sync annulée.';
                    this.art91Progress = { status: 'error', pct: 100, message: 'YAML invalide — synchronisation annulée', detail: errTxt };
                    Alpine.store('app').showToast(errTxt, 'error');
                    return;
                }
                this.art91Progress = { status: 'loading', pct: 68, message: 'Étape 2/2 : Synchronisation des attributions en base...', detail: 'Mise à jour des codes légaux Annexe 4 & invalidation du cache Radar.' };
                const syncRes = await window.BergagAPI.request('/api/profiles/art91-mappings/sync', { method: 'POST' });
                const syncData = await syncRes.json().catch(() => ({}));
                if (syncRes.ok) {
                    this.art91Progress = {
                        status: 'success',
                        pct: 100,
                        message: syncData.message || 'YAML enregistré & base synchronisée.',
                        detail: 'Tous les caches Radar ont été actualisés.',
                    };
                    Alpine.store('app').showToast(syncData.message || 'YAML enregistré & base synchronisée.', 'success');
                    await this.openArt91Modal(true);
                } else {
                    const errTxt = syncData.detail || `Erreur HTTP ${syncRes.status} lors de la sync DB.`;
                    this.art91Progress = { status: 'error', pct: 100, message: 'YAML enregistré, mais erreur de synchronisation DB', detail: errTxt };
                    Alpine.store('app').showToast(errTxt, 'error');
                }
            } catch (e) {
                this.art91Progress = { status: 'error', pct: 100, message: 'Erreur réseau pendant Enregistrer & Sync DB', detail: e?.message || '' };
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },


        async syncArt91Db() {
            this.saving = true;
            this.art91Progress = { status: 'loading', pct: 55, message: 'Synchronisation des attributions en base en cours...', detail: 'Ré-application de art91_mappings.yaml sans ré-ingestion.' };
            try {
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/sync', { method: 'POST' });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    this.art91Progress = {
                        status: 'success',
                        pct: 100,
                        message: data.message || 'Synchronisation DB terminée.',
                        detail: 'Base et cache Radar synchronisés.',
                    };
                    Alpine.store('app').showToast(data.message || 'Synchronisation DB terminée.', 'success');
                } else {
                    const errTxt = data.detail || `Erreur HTTP ${res.status} lors de la synchronisation DB.`;
                    this.art91Progress = { status: 'error', pct: 100, message: 'Échec de la synchronisation DB', detail: errTxt };
                    Alpine.store('app').showToast(errTxt, 'error');
                }
            } catch (e) {
                this.art91Progress = { status: 'error', pct: 100, message: 'Erreur réseau lors de la synchronisation DB', detail: e?.message || '' };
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
        art91UnclassifiedProgress: {
            status: 'idle',
            pct: 0,
            message: '',
            detail: '',
            elapsed: '0.0s',
            scanned: 0,
            total: 0,
        },
        _art91ScanTimer: null,
        art91MissingPrompt: '',
        art91UnclassifiedSearch: '',
        art91MissingBatchSize: 150,
        art91MissingOffset: 0,
        art91MissingScanLimit: 5000,
        art91UnclassifiedScope: 'attributed',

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
                const hay = `${it.sample_title || ''} ${it.detail_snippet || ''} ${it.sample_buyer || ''} ${it.nearest_code || ''} ${it.miss_reason || ''}`.toLowerCase();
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

        _applyArt91UnclassifiedResult(d, durationSec = null) {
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
            const durTxt = durationSec !== null ? ` en ${durationSec}s` : '';
            this.art91UnclassifiedProgress = {
                status: 'success',
                pct: 100,
                message: `Analyse terminée${durTxt} — ${(d.total_bdc_awards || 0).toLocaleString('fr-FR')} BDC analysés`,
                detail: `${d.coverage_pct ?? 0}% couverts · ${(d.distinct_patterns_count || 0).toLocaleString('fr-FR')} motif(s) distinct(s) à mapper`,
                elapsed: durationSec !== null ? `${durationSec}s` : this.art91UnclassifiedProgress.elapsed,
                scanned: d.total_bdc_awards || 0,
                total: d.total_bdc_awards || 0,
            };
        },

        async _runArt91NdjsonStream({ loadingKey, progressKey, streamUrl, fallbackUrl, initialMessage, errorTitle, errorToast, onComplete }) {
            this[loadingKey] = true;
            const startedAt = Date.now();
            if (this._art91StreamTimers[progressKey]) {
                clearInterval(this._art91StreamTimers[progressKey]);
            }
            this[progressKey] = {
                status: 'loading',
                pct: 5,
                message: initialMessage,
                detail: '',
                elapsed: '0.0s',
                scanned: 0,
                total: 0,
            };
            this._art91StreamTimers[progressKey] = setInterval(() => {
                const sec = ((Date.now() - startedAt) / 1000).toFixed(1) + 's';
                this[progressKey] = { ...this[progressKey], elapsed: sec };
            }, 250);

            try {
                const res = await fetch(streamUrl, {
                    method: 'GET',
                    headers: window.BergagAPI?.authHeaders ? window.BergagAPI.authHeaders() : {},
                    credentials: 'same-origin',
                });

                if (!res.ok) {
                    const errBody = await res.json().catch(() => ({}));
                    const errMsg = errBody.detail || `Erreur HTTP ${res.status}.`;
                    this[progressKey] = { ...this[progressKey], status: 'error', message: errorTitle, detail: errMsg };
                    Alpine.store('app').showToast(errMsg, 'error');
                    return;
                }

                if (res.body && typeof res.body.getReader === 'function') {
                    const reader = res.body.getReader();
                    const decoder = new TextDecoder();
                    let buf = '';
                    let completed = false;
                    const handleEvt = (evt) => {
                        if (!evt || typeof evt !== 'object') return;
                        if (evt.type === 'progress') {
                            this[progressKey] = {
                                ...this[progressKey],
                                status: 'loading',
                                pct: Math.max(this[progressKey].pct, Number(evt.pct || 0)),
                                message: evt.stage || this[progressKey].message,
                                scanned: Number(evt.scanned || 0),
                                total: Number(evt.total || 0),
                            };
                        } else if (evt.type === 'complete' && evt.data) {
                            completed = true;
                            const dur = evt.duration_s ?? ((Date.now() - startedAt) / 1000).toFixed(1);
                            onComplete(evt.data, dur);
                        } else if (evt.type === 'error') {
                            completed = true;
                            const errMsg = evt.detail || errorTitle;
                            this[progressKey] = { ...this[progressKey], status: 'error', message: errorTitle, detail: errMsg };
                            Alpine.store('app').showToast(errMsg, 'error');
                        }
                    };
                    while (true) {
                        const { done, value } = await reader.read();
                        if (done) break;
                        buf += decoder.decode(value, { stream: true });
                        const lines = buf.split('\n');
                        buf = lines.pop() || '';
                        for (const rawLine of lines) {
                            const line = rawLine.trim();
                            if (!line) continue;
                            try { handleEvt(JSON.parse(line)); } catch (_) {}
                        }
                    }
                    if (!completed && buf.trim()) {
                        try { handleEvt(JSON.parse(buf.trim())); } catch (_) {}
                    }
                    if (!completed && this[progressKey].status === 'loading') {
                        this[progressKey] = {
                            ...this[progressKey],
                            status: 'error',
                            message: 'Flux interrompu avant la fin de l’analyse',
                            detail: 'La connexion s’est fermée prématurément. Cliquez sur Réessayer.',
                        };
                    }
                } else {
                    const fallback = await window.BergagAPI.get(fallbackUrl);
                    if (fallback.ok) {
                        const d = await fallback.json();
                        const dur = ((Date.now() - startedAt) / 1000).toFixed(1);
                        onComplete(d, dur);
                    } else {
                        const errBody = await fallback.json().catch(() => ({}));
                        this[progressKey] = { ...this[progressKey], status: 'error', message: errorTitle, detail: errBody.detail || `HTTP ${fallback.status}` };
                    }
                }
            } catch (e) {
                this[progressKey] = {
                    ...this[progressKey],
                    status: 'error',
                    message: 'Erreur réseau ou délai dépassé lors de l’analyse',
                    detail: e?.message || 'Vérifiez la connexion et réessayez.',
                };
                Alpine.store('app').showToast(errorToast, 'error');
            } finally {
                if (this._art91StreamTimers[progressKey]) {
                    clearInterval(this._art91StreamTimers[progressKey]);
                    delete this._art91StreamTimers[progressKey];
                }
                this[loadingKey] = false;
            }
        },

        async loadArt91Unclassified(force = false) {
            if (this.art91UnclassifiedLoading) return;
            if (!force && this.art91UnclassifiedStats) return;
            const limit = Number(this.art91MissingBatchSize) || 150;
            const offset = Math.max(0, Number(this.art91MissingOffset) || 0);
            const scanLimit = Number(this.art91MissingScanLimit) || 5000;
            const scope = this.art91UnclassifiedScope === 'closed_avis' ? 'closed_avis' : 'attributed';
            const qs = `limit=${limit}&offset=${offset}&scan_limit=${scanLimit}&scope=${scope}`;
            await this._runArt91NdjsonStream({
                loadingKey: 'art91UnclassifiedLoading',
                progressKey: 'art91UnclassifiedProgress',
                streamUrl: `/api/profiles/art91-mappings/unclassified/stream?${qs}`,
                fallbackUrl: `/api/profiles/art91-mappings/unclassified?${qs}`,
                initialMessage: scope === 'closed_avis'
                    ? 'Scan des Avis BDC clôturés (non-actifs) & lignes de bordereau...'
                    : 'Initialisation du scan des BDC attribués & lignes de bordereau...',
                errorTitle: 'Impossible de charger le rapport des BDC non classés',
                errorToast: 'Erreur chargement rapport Art. 91.',
                onComplete: (d, dur) => this._applyArt91UnclassifiedResult(d, dur),
            });
        },

        async toggleClosedAvisUnclassified() {
            this.art91UnclassifiedScope = this.art91UnclassifiedScope === 'closed_avis' ? 'attributed' : 'closed_avis';
            this.art91MissingOffset = 0;
            await this.loadArt91Unclassified(true);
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

        get filteredArt91Review() {
            const q = (this.art91ReviewSearch || '').trim().toLowerCase();
            if (!q) return this.art91ReviewItems;
            return (this.art91ReviewItems || []).filter((r) =>
                (r.title || '').toLowerCase().includes(q)
                || (r.detail_snippet || '').toLowerCase().includes(q)
                || (r.buyer_name || '').toLowerCase().includes(q)
                || (r.code || '').toLowerCase().includes(q)
                || (r.runner_up_code || '').toLowerCase().includes(q)
            );
        },

        _applyArt91ReviewResult(data, durationSec = null) {
            this.art91ReviewItems = data.items || [];
            this.art91ReviewStats = {
                scanned: data.scanned || 0,
                review_count: data.review_count || 0,
                multi_nature_count: data.multi_nature_count || 0,
                returned_count: data.returned_count || 0,
            };
            const durTxt = durationSec !== null ? ` en ${durationSec}s` : '';
            this.art91ReviewProgress = {
                status: 'success',
                pct: 100,
                message: `Analyse terminée${durTxt} — ${(data.scanned || 0).toLocaleString('fr-FR')} BDC contrôlés`,
                detail: `${data.review_count || 0} faible marge · ${data.multi_nature_count || 0} multi-natures`,
                elapsed: durationSec !== null ? `${durationSec}s` : this.art91ReviewProgress.elapsed,
                scanned: data.scanned || 0,
                total: data.scanned || 0,
            };
        },

        async loadArt91Review(force = false) {
            if (this.art91ReviewLoading) return;
            if (!force && this.art91ReviewStats) return;
            await this._runArt91NdjsonStream({
                loadingKey: 'art91ReviewLoading',
                progressKey: 'art91ReviewProgress',
                streamUrl: '/api/profiles/art91-mappings/review/stream?limit=100&scan_limit=3000',
                fallbackUrl: '/api/profiles/art91-mappings/review?limit=100&scan_limit=3000',
                initialMessage: 'Initialisation du contrôle des marges & multi-natures...',
                errorTitle: 'Impossible de charger les cas ambigus Art. 91',
                errorToast: 'Erreur lors du chargement des cas ambigus Art. 91.',
                onComplete: (d, dur) => this._applyArt91ReviewResult(d, dur),
            });
        },

        async confirmArt91ReviewItem(item, chosenCode) {
            const code = (chosenCode || '').trim();
            if (!code) return;
            try {
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/requests', {
                    method: 'POST',
                    body: JSON.stringify({
                        award_id: item.award_id,
                        reference: item.reference,
                        buyer_name: item.buyer_name,
                        title: item.title,
                        detail_snippet: item.detail_snippet || '',
                        current_category: item.code || 'unresolved',
                        requested_category: code,
                        note: `Confirmation manuelle depuis Cas Ambigus (score=${item.score}, margin=${item.margin})`,
                        apply_to_db: true,
                    }),
                });
                if (res.ok) {
                    this.art91ReviewItems = (this.art91ReviewItems || []).filter((x) => x.award_id !== item.award_id);
                    Alpine.store('app').showToast(`Catégorie '${code}' verrouillée manuellement.`, 'success');
                }
            } catch (e) {
                Alpine.store('app').showToast('Échec de la confirmation manuelle.', 'error');
            }
        },

        async confirmArt91UnclassifiedNearest(u) {
            if (!u || !u.nearest_code || !u.award_id || u.nearest_confirmable === false) return;
            try {
                const res = await window.BergagAPI.request('/api/profiles/art91-mappings/requests', {
                    method: 'POST',
                    body: JSON.stringify({
                        award_id: u.award_id,
                        reference: u.sample_reference,
                        buyer_name: u.sample_buyer,
                        title: u.sample_title,
                        detail_snippet: u.detail_snippet || '',
                        current_category: 'unresolved',
                        requested_category: u.nearest_code,
                        note: `Validation proche depuis Rapport Non Classés (${u.miss_reason || ''})`,
                        apply_to_db: true,
                    }),
                });
                if (res.ok) {
                    this.art91Unclassified = (this.art91Unclassified || []).filter((x) => x.key !== u.key);
                    Alpine.store('app').showToast(`Catégorie '${u.nearest_code}' appliquée pour cet avis.`, 'success');
                }
            } catch (e) {
                Alpine.store('app').showToast('Échec de la confirmation.', 'error');
            }
        },

        async syncSectorsDb(force = false) {
            if (this.sectorSyncLoading) return;
            await this._runArt91NdjsonStream({
                loadingKey: 'sectorSyncLoading',
                progressKey: 'sectorSyncProgress',
                streamUrl: `/api/profiles/sectors/sync/stream?force=${force ? 'true' : 'false'}`,
                fallbackUrl: `/api/profiles/sectors/sync?force=${force ? 'true' : 'false'}`,
                initialMessage: 'Comptage des attributions à synchroniser (secteurs YAML)...',
                errorTitle: 'Échec synchronisation sectorielle DB',
                errorToast: 'Erreur lors de la synchronisation sectorielle.',
                onComplete: (d, dur) => {
                    const st = d?.stats || {};
                    const processed = Number(st.processed || 0);
                    const accepted = Number(st.accepted || 0);
                    const durTxt = dur != null ? ` en ${dur}s` : '';
                    this.sectorSyncProgress = {
                        status: 'success',
                        pct: 100,
                        message: `Secteurs DB synchronisés${durTxt} — ${processed.toLocaleString('fr-FR')} attribution(s) traitée(s)`,
                        detail: `${accepted.toLocaleString('fr-FR')} classées · Catalogue ${st.sector_version || ''}`,
                        elapsed: dur != null ? `${dur}s` : this.sectorSyncProgress.elapsed,
                        scanned: processed,
                        total: Number(st.total_candidates || processed),
                    };
                    Alpine.store('app').showToast(`Synchronisation sectorielle terminée (${processed.toLocaleString('fr-FR')} lignes).`, 'success');
                },
            });
        },
    };
}
