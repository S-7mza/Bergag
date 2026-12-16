/**
 * Workspace Subscription, Usage Telemetry & Moroccan B2B Billing Controller (/abonnement).
 */
window.billingPage = function () {
    return {
        loading: true,
        submitting: false,
        onboarding: null,
        entitlements: null,
        requests: [],
        form: {
            requested_plan: 'pro_pme',
            billing_cycle: 'annual',
            company_name: '',
            ice: '',
            contact_phone: '',
            payment_method: 'rencontre',
            notes: '',
        },
        createdRef: '',
        error: '',

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (!ok) return;
            await this.loadAll();
        },

        async loadAll() {
            this.loading = true;
            try {
                const calls = [
                    window.BergagAPI.request('/api/tenant/onboarding-status'),
                    window.BergagAPI.request('/api/tenant/billing-requests'),
                ];
                if (Alpine.store('app').currentUser?.role === 'admin') {
                    calls.push(window.BergagAPI.request('/api/admin/company-profile'));
                }
                const [onbRes, reqRes, profRes] = await Promise.allSettled(calls);
                if (onbRes.status === 'fulfilled' && onbRes.value.ok) {
                    const data = await onbRes.value.json();
                    this.onboarding = data;
                    this.entitlements = data.entitlements;
                    this.form.company_name = data.company_name || '';
                }
                if (reqRes.status === 'fulfilled' && reqRes.value.ok) {
                    this.requests = await reqRes.value.json();
                }
                if (profRes && profRes.status === 'fulfilled' && profRes.value.ok) {
                    const prof = await profRes.value.json();
                    if (prof.raison_social) this.form.company_name = prof.raison_social;
                    if (prof.ice) this.form.ice = prof.ice;
                    if (prof.tel) this.form.contact_phone = prof.tel;
                }
            } catch (e) {
                this.error = 'Impossible de charger les informations de votre espace.';
            } finally {
                this.loading = false;
            }
        },

        pct(used, limit) {
            if (!limit || limit >= 9999) return 10;
            return Math.min(100, Math.round(((used || 0) / limit) * 100));
        },

        formatLimit(limit) {
            if (!limit || limit >= 9999) return 'Illimité';
            return String(limit);
        },

        async submitBillingRequest() {
            this.error = '';
            this.createdRef = '';
            if (!this.form.company_name || this.form.company_name.trim().length < 2) {
                this.error = 'Veuillez saisir la raison sociale de votre entreprise.';
                return;
            }
            this.submitting = true;
            try {
                const res = await window.BergagAPI.request('/api/tenant/billing-requests', {
                    method: 'POST',
                    body: JSON.stringify(this.form),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    this.error = data.detail || `Erreur HTTP ${res.status}`;
                    return;
                }
                this.createdRef = data.reference || 'DEMANDE-ENREGISTREE';
                this.form.notes = '';
                Alpine.store('app').showToast(`Demande enregistrée (${this.createdRef})`, 'success');
                await this.loadAll();
            } catch (e) {
                this.error = 'Erreur réseau lors de l’envoi de votre demande.';
            } finally {
                this.submitting = false;
            }
        },
    };
};
