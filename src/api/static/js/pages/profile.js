/**
 * Social-inspired User Profile & Self-Service Alerts Hub (/profil)
 */
window.userProfilePage = function () {
    return {
        activeTab: 'access',
        pipelineCount: 0,
        availableProfiles: [],
        theme: localStorage.getItem('bergag_theme') || 'light',
        defaultView: localStorage.getItem('bergag_mobile_view') || 'cards',

        // Self-service Alert Rules, Preferences & Watches
        alertsLoaded: false,
        notificationEmailInput: '',
        savingNotifEmail: false,
        alertPrefs: {
            notification_email: '',
            timezone: 'Africa/Casablanca',
            quiet_hours_enabled: true,
            quiet_start: '20:00',
            quiet_end: '07:30',
            p0_bypass_quiet_hours: true,
            digest_enabled: true,
            digest_hour: 8,
            email_instant_enabled: true,
            pwa_push_enabled: true,
            webhook_url: '',
        },
        alertRules: [],
        allowedSectors: [],
        watches: [],
        savingPrefs: false,

        // Rule Editor Modal
        ruleModalOpen: false,
        editingRuleId: null,
        savingRule: false,
        previewLoading: false,
        rulePreview: null,
        ruleForm: {
            name: '',
            tier: 'core',
            profile_ids: [],
            source_types: ['bdc', 'ao'],
            min_score_bdc: 75,
            min_score_ao: 65,
            regions_text: '',
            min_estimation_mad: '',
            max_estimation_mad: '',
            min_hours_to_deadline: 24,
            include_keywords_text: '',
            exclude_keywords_text: '',
            channels: ['in_app', 'pwa_push', 'email_digest'],
            grouping_mode: 'rollup',
            is_active: true,
        },

        async init() {
            const pathSeg = (window.location.pathname.replace(/^\/profil\/?/, '').split('/')[0] || '').toLowerCase();
            const pathTabMap = { alertes: 'alerts', alerts: 'alerts', acces: 'access', access: 'access', preferences: 'prefs', prefs: 'prefs', session: 'session' };
            const urlTab = pathTabMap[pathSeg] || new URLSearchParams(window.location.search).get('tab');
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (!ok) return;
            const curUser = Alpine.store('app').currentUser || {};
            this.notificationEmailInput = curUser.notification_email || '';
            if (urlTab && ['access', 'alerts', 'prefs', 'session'].includes(urlTab)) {
                this.activeTab = urlTab;
            } else if (curUser.needs_notification_email) {
                this.activeTab = 'alerts';
            }
            await Promise.all([this.loadPipelineCount(), this.loadProfiles(), this.loadAlertsHub()]);
        },

        async loadPipelineCount() {
            try {
                const res = await window.BergagAPI.get('/api/pipeline');
                if (res.ok) {
                    const data = await res.json();
                    const list = Array.isArray(data) ? data : (Array.isArray(data?.items) ? data.items : []);
                    this.pipelineCount = list.length;
                }
            } catch (e) {}
        },

        async loadProfiles() {
            try {
                const res = await window.BergagAPI.get('/api/profiles');
                if (res.ok) {
                    const data = await res.json();
                    this.availableProfiles = Array.isArray(data) ? data : (Array.isArray(data?.profiles) ? data.profiles : []);
                }
            } catch (e) {}
        },

        async loadAlertsHub() {
            try {
                const [prefRes, rulesRes, watchRes] = await Promise.all([
                    window.BergagAPI.get('/api/notifications/preferences'),
                    window.BergagAPI.get('/api/notifications/rules'),
                    window.BergagAPI.get('/api/notifications/watches'),
                ]);
                if (prefRes.ok) {
                    const p = await prefRes.json();
                    this.alertPrefs = {
                        ...this.alertPrefs,
                        ...p,
                        notification_email: p.notification_email || Alpine.store('app').currentUser?.notification_email || '',
                        webhook_url: p.webhook_url || '',
                    };
                    if (!this.notificationEmailInput && this.alertPrefs.notification_email) {
                        this.notificationEmailInput = this.alertPrefs.notification_email;
                    }
                }
                if (rulesRes.ok) {
                    const r = await rulesRes.json();
                    this.alertRules = r.rules || [];
                    this.allowedSectors = r.allowed_sectors || [];
                }
                if (watchRes.ok) {
                    const w = await watchRes.json();
                    this.watches = w.watches || [];
                }
                this.alertsLoaded = true;
            } catch (e) {}
        },

        async saveNotificationEmail() {
            const cleanEmail = (this.notificationEmailInput || '').trim().toLowerCase();
            if (!cleanEmail || !cleanEmail.includes('@') || !cleanEmail.includes('.')) {
                Alpine.store('app').showToast('Veuillez saisir une adresse e-mail valide.', 'warning');
                return;
            }
            this.savingNotifEmail = true;
            try {
                const res = await window.BergagAPI.patch('/api/auth/me/notification-email', {
                    notification_email: cleanEmail,
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la sauvegarde de l\'e-mail.', 'error');
                    return;
                }
                if (data.user) {
                    window.BergagAPI?.syncUserSession?.(data.user);
                    Alpine.store('app').currentUser = Alpine.store('app')._normalizeUser(data.user);
                } else {
                    Alpine.store('app').currentUser.notification_email = data.notification_email || cleanEmail;
                    Alpine.store('app').currentUser.needs_notification_email = false;
                }
                this.alertPrefs.notification_email = data.notification_email || cleanEmail;
                this.notificationEmailInput = data.notification_email || cleanEmail;
                Alpine.store('app').showToast('E-mail de notification enregistré', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de l\'enregistrement.', 'error');
            } finally {
                this.savingNotifEmail = false;
            }
        },

        async savePreferences() {
            this.savingPrefs = true;
            try {
                const rawNotif = (this.alertPrefs.notification_email || '').trim().toLowerCase();
                const payload = {
                    ...this.alertPrefs,
                    notification_email: rawNotif || null,
                    digest_hour: Number(this.alertPrefs.digest_hour || 8),
                    webhook_url: (this.alertPrefs.webhook_url || '').trim() || null,
                };
                const res = await window.BergagAPI.put('/api/notifications/preferences', payload);
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    if (data?.preferences?.notification_email) {
                        const savedNotif = data.preferences.notification_email;
                        this.alertPrefs.notification_email = savedNotif;
                        this.notificationEmailInput = savedNotif;
                        Alpine.store('app').currentUser.notification_email = savedNotif;
                        Alpine.store('app').currentUser.needs_notification_email = Boolean(data.preferences.needs_notification_email);
                    }
                    Alpine.store('app').showToast('Préférences d\'alertes enregistrées', 'success');
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la sauvegarde', 'error');
                }
            } catch (e) {
            } finally {
                this.savingPrefs = false;
            }
        },

        openNewRuleModal() {
            this.editingRuleId = null;
            this.rulePreview = null;
            const defSec = Alpine.store('app').currentUser?.default_profile || (this.allowedSectors[0]?.id || 'special_ai_hybrid');
            this.ruleForm = {
                name: 'Nouvelle règle de veille',
                tier: 'core',
                profile_ids: [defSec],
                source_types: ['bdc', 'ao'],
                min_score_bdc: 75,
                min_score_ao: 65,
                regions_text: '',
                min_estimation_mad: '',
                max_estimation_mad: '',
                min_hours_to_deadline: 24,
                include_keywords_text: '',
                exclude_keywords_text: '',
                channels: ['in_app', 'pwa_push', 'email_digest'],
                grouping_mode: 'rollup',
                is_active: true,
            };
            this.ruleModalOpen = true;
        },

        openEditRuleModal(rule) {
            this.editingRuleId = rule.id;
            this.rulePreview = null;
            const normPids = (rule.profile_ids || []).map((p) => {
                const s = String(p || '').trim().toLowerCase();
                return (s === 'all' || s === 'tous' || s === 'all_sectors') ? '*' : s;
            }).filter(Boolean);
            this.ruleForm = {
                name: rule.name,
                tier: rule.tier || 'core',
                profile_ids: normPids,
                source_types: [...(rule.source_types || ['bdc', 'ao'])],
                min_score_bdc: Number(rule.min_score_bdc ?? 75),
                min_score_ao: Number(rule.min_score_ao ?? 65),
                regions_text: (rule.regions || []).join(', '),
                min_estimation_mad: rule.min_estimation_mad ?? '',
                max_estimation_mad: rule.max_estimation_mad ?? '',
                min_hours_to_deadline: Number(rule.min_hours_to_deadline ?? 24),
                include_keywords_text: (rule.include_keywords || []).join(', '),
                exclude_keywords_text: (rule.exclude_keywords || []).join(', '),
                channels: [...(rule.channels || ['in_app'])],
                grouping_mode: rule.grouping_mode || 'rollup',
                is_active: Boolean(rule.is_active),
            };
            this.ruleModalOpen = true;
        },

        _buildRulePayload() {
            const splitCsv = (txt) => String(txt || '').split(',').map((s) => s.trim()).filter(Boolean);
            return {
                name: this.ruleForm.name.trim(),
                tier: this.ruleForm.tier,
                profile_ids: this.ruleForm.profile_ids,
                source_types: this.ruleForm.source_types.length ? this.ruleForm.source_types : ['bdc', 'ao'],
                min_score_bdc: Number(this.ruleForm.min_score_bdc || 75),
                min_score_ao: Number(this.ruleForm.min_score_ao || 65),
                regions: splitCsv(this.ruleForm.regions_text),
                min_estimation_mad: this.ruleForm.min_estimation_mad !== '' && this.ruleForm.min_estimation_mad !== null ? Number(this.ruleForm.min_estimation_mad) : null,
                max_estimation_mad: this.ruleForm.max_estimation_mad !== '' && this.ruleForm.max_estimation_mad !== null ? Number(this.ruleForm.max_estimation_mad) : null,
                min_hours_to_deadline: Number(this.ruleForm.min_hours_to_deadline || 24),
                include_keywords: splitCsv(this.ruleForm.include_keywords_text),
                exclude_keywords: splitCsv(this.ruleForm.exclude_keywords_text),
                channels: this.ruleForm.channels.length ? this.ruleForm.channels : ['in_app'],
                grouping_mode: this.ruleForm.grouping_mode,
                is_active: this.ruleForm.is_active,
            };
        },

        toggleRuleArray(arrName, value) {
            const arr = this.ruleForm[arrName] || [];
            if (arrName === 'profile_ids') {
                if (value === '*') {
                    this.ruleForm.profile_ids = arr.includes('*') ? [] : ['*'];
                    return;
                }
                const withoutWildcard = arr.filter((x) => x !== '*');
                if (withoutWildcard.includes(value)) {
                    this.ruleForm.profile_ids = withoutWildcard.filter((x) => x !== value);
                } else {
                    this.ruleForm.profile_ids = [...withoutWildcard, value];
                }
                return;
            }
            if (arr.includes(value)) {
                this.ruleForm[arrName] = arr.filter((x) => x !== value);
            } else {
                this.ruleForm[arrName] = [...arr, value];
            }
        },

        canAccessAllSectors() {
            const u = Alpine.store('app').currentUser || {};
            return u.role === 'admin' || (u.allowed_profiles || []).includes('*');
        },

        clearRuleSectors() {
            this.ruleForm.profile_ids = [];
        },

        selectAllAllowedSectors() {
            this.ruleForm.profile_ids = (this.allowedSectors || []).map((s) => s.id);
        },

        async previewCurrentRule() {
            this.previewLoading = true;
            this.rulePreview = null;
            try {
                const res = await window.BergagAPI.post('/api/notifications/rules/preview?days=7', this._buildRulePayload());
                if (res.ok) {
                    this.rulePreview = await res.json();
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Impossible de simuler la règle', 'warning');
                }
            } catch (e) {
            } finally {
                this.previewLoading = false;
            }
        },

        async saveRule() {
            this.savingRule = true;
            try {
                const payload = this._buildRulePayload();
                const res = this.editingRuleId
                    ? await window.BergagAPI.put(`/api/notifications/rules/${this.editingRuleId}`, payload)
                    : await window.BergagAPI.post('/api/notifications/rules', payload);
                if (res.ok) {
                    this.ruleModalOpen = false;
                    await this.loadAlertsHub();
                    Alpine.store('app').showToast('Règle de notification enregistrée', 'success');
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || 'Erreur lors de la sauvegarde', 'error');
                }
            } catch (e) {
            } finally {
                this.savingRule = false;
            }
        },

        async deleteRule(ruleId) {
            try {
                const res = await window.BergagAPI.delete(`/api/notifications/rules/${ruleId}`);
                if (res.ok) {
                    this.alertRules = this.alertRules.filter((r) => r.id !== ruleId);
                    Alpine.store('app').showToast('Règle supprimée', 'info');
                }
            } catch (e) {}
        },

        async toggleWatchMute(w) {
            try {
                const res = await window.BergagAPI.patch(`/api/notifications/watches/${w.id}/mute`, { muted: !w.muted });
                if (res.ok) {
                    w.muted = !w.muted;
                    Alpine.store('notifications')?.loadWatches();
                }
            } catch (e) {}
        },

        async removeWatch(w) {
            try {
                const res = await window.BergagAPI.delete(`/api/notifications/watches/${w.id}`);
                if (res.ok) {
                    this.watches = this.watches.filter((x) => x.id !== w.id);
                    Alpine.store('notifications')?.loadWatches();
                }
            } catch (e) {}
        },

        toggleTheme(mode) {
            this.theme = mode;
            localStorage.setItem('bergag_theme', mode);
            const html = document.documentElement;
            if (mode === 'light') {
                html.classList.remove('dark', 'bg-[#0a0c10]');
                html.classList.add('light', 'bg-slate-100');
            } else {
                html.classList.remove('light', 'bg-slate-100');
                html.classList.add('dark', 'bg-[#0a0c10]');
            }
            Alpine.store('app').showToast(
                mode === 'light' ? 'Mode clair activé' : 'Mode sombre activé',
                'info'
            );
        },

        setDefaultView(mode) {
            this.defaultView = mode;
            localStorage.setItem('bergag_mobile_view', mode);
            Alpine.store('app').showToast('Préférence d\'affichage enregistrée', 'success');
        },

        getProfileMeta(profileId) {
            const found = this.availableProfiles.find((p) => p.id === profileId);
            return found || { id: profileId, profile_name: profileId, icon: '🏷️' };
        },

        groupedPermissions() {
            const perms = Alpine.store('app').currentUser.permissions || [];
            const labels = {
                'feed:view': 'Consulter le flux BDC & AO',
                'tender:view_details': 'Ouvrir les fiches 60s & DCE',
                'tender:pricing_calculator': 'Simulateur de prix & marge Art. 91',
                'pipeline:manage': 'Gérer Mes Dossiers',
                'radar:view_all': 'Accès complet Observatoire Acheteurs',
                'radar:view_competitors': 'Accès Observatoire Concurrence',
                'tuner:feedback': 'Régler les préférences secteur',
                'crawler:trigger': 'Déclencher la Collecte Portail TGR',
                'admin:users': 'Gérer l\'équipe & RBAC',
                'admin:profiles': 'Configurer les profils YAML',
                'admin:ingestion': 'Piloter l\'ingestion & lots TGR',
            };
            return perms.map((p) => ({
                key: p,
                label: labels[p] || p,
            }));
        },
    };
};
