/**
 * Page controller for /admin/emails:
 * 1) Entreprise: Company-wide automatic email policy (timing, recipients, filters)
 * 2) Mon Compte: Admin's own account email schedule, overrides & rules
 * 3) Historique: Full sent/mocked/failed email dispatch viewer
 */
function adminEmailsPage() {
    const WEEKDAYS = [
        { id: 0, label: 'Lun' },
        { id: 1, label: 'Mar' },
        { id: 2, label: 'Mer' },
        { id: 3, label: 'Jeu' },
        { id: 4, label: 'Ven' },
        { id: 5, label: 'Sam' },
        { id: 6, label: 'Dim' },
    ];

    const defaultPolicy = () => ({
        enabled: true,
        override_mode: 'allow_user_override',
        recipient_mode: 'admins_only',
        selected_member_emails: [],
        shared_inbox_email: '',
        cc_emails: [],
        timezone: 'Africa/Casablanca',
        digest_enabled: true,
        digest_frequency: 'daily',
        digest_hour: 8,
        digest_minute: 30,
        secondary_digest_hour: 16,
        digest_days: [0, 1, 2, 3, 4],
        instant_alerts_enabled: true,
        instant_min_score: 85,
        quiet_hours_enabled: true,
        quiet_start: '20:00',
        quiet_end: '07:30',
        p0_bypass_quiet_hours: true,
        profile_ids: [],
        source_types: ['bdc', 'ao'],
        min_score_bdc: 70,
        min_score_ao: 65,
        regions: [],
        min_estimation_mad: null,
        max_estimation_mad: null,
        min_hours_to_deadline: 24,
        include_keywords: [],
        exclude_keywords: [],
        include_new_offers: true,
        include_deadline_extensions: true,
        max_offers_per_email: 15,
        send_empty_digest: false,
    });

    const defaultPersonal = () => ({
        inherit_company_policy: true,
        target_email: '',
        digest_enabled: true,
        digest_frequency: 'daily',
        digest_hour: 8,
        digest_minute: 30,
        secondary_digest_hour: 16,
        digest_days: [0, 1, 2, 3, 4],
        email_instant_enabled: true,
        quiet_hours_enabled: true,
        quiet_start: '20:00',
        quiet_end: '07:30',
        p0_bypass_quiet_hours: true,
        profile_ids: [],
        source_types: ['bdc', 'ao'],
        min_score_bdc: 70,
        min_score_ao: 65,
        regions: [],
        min_estimation_mad: null,
        max_estimation_mad: null,
        min_hours_to_deadline: 24,
        include_keywords: [],
        exclude_keywords: [],
        max_offers_per_email: 15,
    });

    const toCsv = (arr) => Array.isArray(arr) ? arr.join(', ') : '';
    const parseCsv = (txt) => String(txt || '')
        .split(/[,;\n]+/)
        .map((s) => s.trim())
        .filter(Boolean);

    return {
        activeTab: 'company',
        weekdays: WEEKDAYS,
        companyName: 'Mon Entreprise',
        policy: defaultPolicy(),
        personal: defaultPersonal(),
        effectiveForMe: {},
        members: [],
        availableSectors: [],
        availableRegions: [],
        ccEmailsText: '',
        policyIncludeKwText: '',
        policyExcludeKwText: '',
        personalIncludeKwText: '',
        personalExcludeKwText: '',
        policyLoading: false,
        savingCompany: false,
        savingPersonal: false,
        previewLoading: false,
        testSending: false,
        previewResult: null,

        emailHistory: [],
        emailHistoryLoading: false,
        selectedEmail: null,
        emailViewMode: 'html',
        digestTriggering: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await Promise.all([
                    this.fetchEmailPolicy(),
                    this.fetchEmailHistory(),
                ]);
            }
        },

        async fetchEmailPolicy() {
            this.policyLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/tenant/email-policy');
                if (res.ok) {
                    const data = await res.json();
                    this._applyState(data);
                } else {
                    Alpine.store('app').showToast('Impossible de charger la configuration e-mails.', 'error');
                }
            } catch (e) {
                console.error('Error fetching email policy:', e);
            } finally {
                this.policyLoading = false;
            }
        },

        _applyState(data) {
            this.companyName = data.company_name || 'Mon Entreprise';
            this.policy = { ...defaultPolicy(), ...(data.policy || {}) };
            this.personal = { ...defaultPersonal(), ...(data.personal_override || {}) };
            if (!this.personal.target_email && data.personal_target_email) {
                this.personal.target_email = data.personal_target_email;
            }
            this.effectiveForMe = data.effective_for_me || {};
            this.members = Array.isArray(data.members) ? data.members : [];
            this.availableSectors = Array.isArray(data.available_sectors) ? data.available_sectors : [];
            this.availableRegions = Array.isArray(data.available_regions) ? data.available_regions : [];

            this.ccEmailsText = toCsv(this.policy.cc_emails);
            this.policyIncludeKwText = toCsv(this.policy.include_keywords);
            this.policyExcludeKwText = toCsv(this.policy.exclude_keywords);
            this.personalIncludeKwText = toCsv(this.personal.include_keywords);
            this.personalExcludeKwText = toCsv(this.personal.exclude_keywords);
        },

        toggleArrayItem(arr, val) {
            const list = Array.isArray(arr) ? arr : [];
            const idx = list.indexOf(val);
            if (idx >= 0) {
                list.splice(idx, 1);
            } else {
                list.push(val);
            }
        },

        _buildCompanyPayload() {
            return {
                ...this.policy,
                digest_hour: Number(this.policy.digest_hour ?? 8),
                digest_minute: Number(this.policy.digest_minute ?? 30),
                secondary_digest_hour: Number(this.policy.secondary_digest_hour ?? 16),
                instant_min_score: Number(this.policy.instant_min_score ?? 85),
                min_score_bdc: Number(this.policy.min_score_bdc ?? 70),
                min_score_ao: Number(this.policy.min_score_ao ?? 65),
                min_estimation_mad: this.policy.min_estimation_mad !== '' && this.policy.min_estimation_mad != null ? Number(this.policy.min_estimation_mad) : null,
                max_estimation_mad: this.policy.max_estimation_mad !== '' && this.policy.max_estimation_mad != null ? Number(this.policy.max_estimation_mad) : null,
                min_hours_to_deadline: Number(this.policy.min_hours_to_deadline ?? 24),
                max_offers_per_email: Number(this.policy.max_offers_per_email ?? 15),
                cc_emails: parseCsv(this.ccEmailsText),
                include_keywords: parseCsv(this.policyIncludeKwText),
                exclude_keywords: parseCsv(this.policyExcludeKwText),
            };
        },

        _buildPersonalPayload() {
            return {
                ...this.personal,
                digest_hour: Number(this.personal.digest_hour ?? 8),
                digest_minute: Number(this.personal.digest_minute ?? 30),
                secondary_digest_hour: Number(this.personal.secondary_digest_hour ?? 16),
                min_score_bdc: Number(this.personal.min_score_bdc ?? 70),
                min_score_ao: Number(this.personal.min_score_ao ?? 65),
                min_estimation_mad: this.personal.min_estimation_mad !== '' && this.personal.min_estimation_mad != null ? Number(this.personal.min_estimation_mad) : null,
                max_estimation_mad: this.personal.max_estimation_mad !== '' && this.personal.max_estimation_mad != null ? Number(this.personal.max_estimation_mad) : null,
                min_hours_to_deadline: Number(this.personal.min_hours_to_deadline ?? 24),
                max_offers_per_email: Number(this.personal.max_offers_per_email ?? 15),
                include_keywords: parseCsv(this.personalIncludeKwText),
                exclude_keywords: parseCsv(this.personalExcludeKwText),
            };
        },

        async saveCompanyPolicy() {
            this.savingCompany = true;
            try {
                const payload = this._buildCompanyPayload();
                const res = await window.BergagAPI.put('/api/tenant/email-policy', payload);
                const data = await res.json();
                if (res.ok) {
                    this._applyState(data);
                    Alpine.store('app').showToast('Politique e-mails entreprise enregistrée.', 'success');
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la sauvegarde.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la sauvegarde.', 'error');
            } finally {
                this.savingCompany = false;
            }
        },

        async savePersonalOverride() {
            this.savingPersonal = true;
            try {
                const payload = this._buildPersonalPayload();
                const res = await window.BergagAPI.put('/api/tenant/email-policy/personal', payload);
                const data = await res.json();
                if (res.ok) {
                    this._applyState(data);
                    Alpine.store('app').showToast('Préférences de votre compte enregistrées.', 'success');
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la sauvegarde.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la sauvegarde.', 'error');
            } finally {
                this.savingPersonal = false;
            }
        },

        async previewEmailMatches(scope = 'company') {
            this.previewLoading = true;
            this.previewResult = null;
            try {
                const body = {
                    scope,
                    policy: this._buildCompanyPayload(),
                    personal_override: scope === 'personal' ? this._buildPersonalPayload() : null,
                };
                const res = await window.BergagAPI.post('/api/tenant/email-policy/preview', body);
                const data = await res.json();
                if (res.ok) {
                    this.previewResult = data;
                } else {
                    Alpine.store('app').showToast(data.detail || 'Impossible de prévisualiser.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la prévisualisation.', 'error');
            } finally {
                this.previewLoading = false;
            }
        },

        async sendTestEmail(scope = 'company') {
            this.testSending = true;
            try {
                const body = {
                    scope,
                    policy: this._buildCompanyPayload(),
                    personal_override: scope === 'personal' ? this._buildPersonalPayload() : null,
                };
                const res = await window.BergagAPI.post('/api/tenant/email-policy/test-send', body);
                const data = await res.json();
                if (res.ok) {
                    if (data.sent) {
                        Alpine.store('app').showToast(
                            `E-mail test envoyé à ${data.recipient} (${data.count} offre(s)).`,
                            'success'
                        );
                        await this.fetchEmailHistory();
                    } else {
                        Alpine.store('app').showToast(
                            data.detail || 'Aucune offre active ne correspond à ces critères.',
                            'info'
                        );
                    }
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de l’envoi test.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de l’envoi test.', 'error');
            } finally {
                this.testSending = false;
            }
        },

        async fetchEmailHistory() {
            this.emailHistoryLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/admin/emails/history?limit=50');
                if (res.ok) {
                    const data = await res.json();
                    this.emailHistory = data.emails || [];
                    if (!this.selectedEmail && this.emailHistory.length > 0) {
                        await this.openEmailDetail(this.emailHistory[0].id);
                    }
                } else {
                    Alpine.store('app').showToast('Impossible de charger l’historique des e-mails.', 'error');
                }
            } catch (e) {
                console.error('Error fetching email history:', e);
                Alpine.store('app').showToast('Erreur réseau lors du chargement.', 'error');
            } finally {
                this.emailHistoryLoading = false;
            }
        },

        async openEmailDetail(emailId) {
            try {
                const res = await window.BergagAPI.get(`/api/admin/emails/history/${emailId}`);
                if (res.ok) {
                    const data = await res.json();
                    this.selectedEmail = data.email || null;
                }
            } catch (e) {
                console.error('Error fetching email detail:', e);
            }
        },

        async triggerDailyDigestNow() {
            this.digestTriggering = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/emails/trigger-digest');
                const data = await res.json();
                if (res.ok) {
                    if (data.sent) {
                        Alpine.store('app').showToast(
                            `Digest envoyé (${data.count} nouvelle(s) offre(s))`,
                            'success'
                        );
                    } else {
                        Alpine.store('app').showToast(
                            'Aucune nouvelle offre correspondante à envoyer pour le moment.',
                            'info'
                        );
                    }
                    await this.fetchEmailHistory();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de l’envoi du digest', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors du déclenchement du digest', 'error');
            } finally {
                this.digestTriggering = false;
            }
        },
    };
}
