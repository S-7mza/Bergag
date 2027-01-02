/**
 * Platform Super-Admin Console (/admin/platform)
 * Restricted strictly to users with is_platform_admin === true.
 */
window.adminPlatformPage = function () {
    return {
        loading: true,
        saving: false,
        activeTab: 'tenants', // 'tenants' | 'users' | 'requests'
        tenantSearch: '',
        tenantFilter: 'all', // 'all' | 'active' | 'suspended' | 'paid' | 'trial'
        userSearch: '',

        tenants: [],
        allUsers: [],
        billingRequests: [],
        contactRequests: [],
        availableProfiles: [],

        // Edit Profile / Sector modal
        profileModalOpen: false,
        profileForm: {
            tenant_id: '',
            company_name: '',
            billing_email: '',
            primary_sector: 'special_ai_hybrid',
            all_sectors: true,
            allowed_profiles: [],
            apply_sector_to_users: true,
            ice: '',
            rc: '',
            ville: '',
            telephone: '',
        },

        // Plan & Trial modal
        planModalOpen: false,
        planForm: {
            tenant_id: '',
            company_name: '',
            plan: 'pro_pme',
            plan_status: 'active',
            extend_trial_days: '',
            invoice_ref: '',
            billing_request_id: '',
        },

        // Suspend / Fraud modal
        statusModalOpen: false,
        statusForm: {
            tenant_id: '',
            company_name: '',
            is_active: false,
            reason: '',
        },

        // Delete fraudulent tenant modal
        deleteModalOpen: false,
        deleteTarget: null,
        deleteConfirmText: '',

        // Create Tenant modal
        createModalOpen: false,
        createForm: {
            company_name: '',
            slug: '',
            plan: 'pro_pme',
            admin_email: '',
            admin_password: '',
            admin_full_name: 'Administrateur Entreprise',
        },

        async init() {
            const ok = await Alpine.store('app').initAuth({ requirePlatformAdmin: true });
            if (!ok) return;
            await this.refreshAll();
        },

        async refreshAll() {
            this.loading = true;
            try {
                const [tRes, uRes, bRes, cRes, pRes] = await Promise.all([
                    window.BergagAPI.get('/api/admin/platform/tenants'),
                    window.BergagAPI.get('/api/auth/users?all_tenants=true'),
                    window.BergagAPI.get('/api/admin/platform/billing-requests'),
                    window.BergagAPI.get('/api/admin/platform/contact-requests'),
                    window.BergagAPI.get('/api/profiles'),
                ]);
                if (tRes.ok) this.tenants = await tRes.json();
                if (uRes.ok) this.allUsers = await uRes.json();
                if (bRes.ok) this.billingRequests = await bRes.json();
                if (cRes.ok) this.contactRequests = await cRes.json();
                if (pRes.ok) {
                    const pData = await pRes.json();
                    const rawList = Array.isArray(pData) ? pData : (pData.profiles || []);
                    this.availableProfiles = rawList.map((p) => ({
                        ...p,
                        name: p.profile_name || p.name || p.id,
                    }));
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur lors du chargement des données plateforme.', 'error');
            } finally {
                this.loading = false;
            }
        },

        get stats() {
            const totalTenants = this.tenants.length;
            const suspendedTenants = this.tenants.filter((t) => !t.is_active).length;
            const paidTenants = this.tenants.filter((t) => ['pro_pme', 'pro', 'enterprise'].includes(t.plan) && t.plan_status === 'active').length;
            const openContacts = this.contactRequests.filter((c) => c.status === 'new').length;
            const pendingBilling = this.billingRequests.filter((b) => b.status === 'pending').length;
            return { totalTenants, suspendedTenants, paidTenants, openContacts, pendingBilling };
        },

        get filteredTenants() {
            const q = (this.tenantSearch || '').trim().toLowerCase();
            return this.tenants.filter((t) => {
                if (this.tenantFilter === 'active' && !t.is_active) return false;
                if (this.tenantFilter === 'suspended' && t.is_active) return false;
                if (this.tenantFilter === 'paid' && !['pro_pme', 'pro', 'enterprise'].includes(t.plan)) return false;
                if (this.tenantFilter === 'trial' && !['launch_free', 'starter_free'].includes(t.plan)) return false;
                if (!q) return true;
                const hay = [
                    t.company_name,
                    t.slug,
                    t.primary_admin_email,
                    t.billing_email,
                    t.primary_sector,
                    t.company_details?.ice,
                    t.company_details?.ville,
                ].join(' ').toLowerCase();
                return hay.includes(q);
            });
        },

        get filteredUsers() {
            const q = (this.userSearch || '').trim().toLowerCase();
            if (!q) return this.allUsers;
            return this.allUsers.filter((u) => {
                const hay = [u.email, u.full_name, u.username, u.role, u.default_profile, u.tenant_id].join(' ').toLowerCase();
                return hay.includes(q);
            });
        },

        tenantNameById(tid) {
            const found = this.tenants.find((t) => t.id === tid);
            return found ? found.company_name : String(tid || '').slice(0, 8);
        },

        sectorLabel(slug, tenant = null) {
            const found = this.availableProfiles.find((p) => p.id === slug);
            if (found) return found.profile_name || found.name || slug;
            const fromTenant = Array.isArray(tenant?.active_profiles)
                ? tenant.active_profiles.find((ap) => ap.slug === slug)
                : null;
            if (fromTenant) return fromTenant.name || slug;
            return slug || '—';
        },

        planBadgeClass(t) {
            if (!t.is_active || t.plan_status === 'suspended') return 'bg-rose-500/15 text-rose-300 border-rose-500/30';
            if (t.plan === 'enterprise') return 'bg-amber-500/15 text-amber-300 border-amber-500/30';
            if (t.plan === 'pro_pme' || t.plan === 'pro') return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30';
            if (t.plan === 'launch_free') return 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30';
            return 'bg-slate-800 text-slate-300 border-slate-700';
        },

        formatDate(iso) {
            if (!iso) return '—';
            try {
                const d = new Date(iso);
                if (Number.isNaN(d.getTime())) return iso;
                const datePart = d.toLocaleDateString('fr-FR', {
                    day: '2-digit',
                    month: '2-digit',
                    year: 'numeric',
                    timeZone: 'Africa/Casablanca',
                });
                const timePart = d.toLocaleTimeString('fr-FR', {
                    hour: '2-digit',
                    minute: '2-digit',
                    hour12: false,
                    timeZone: 'Africa/Casablanca',
                });
                return `${datePart} à ${timePart}`;
            } catch (e) {
                return iso;
            }
        },

        openProfileModal(t) {
            const allowed = Array.isArray(t.allowed_profiles) ? t.allowed_profiles : ['*'];
            this.profileForm = {
                tenant_id: t.id,
                company_name: t.company_name || '',
                billing_email: t.billing_email || t.primary_admin_email || '',
                primary_sector: t.primary_sector || 'special_ai_hybrid',
                all_sectors: allowed.includes('*'),
                allowed_profiles: allowed.filter((x) => x !== '*'),
                apply_sector_to_users: true,
                ice: t.company_details?.ice || '',
                rc: t.company_details?.rc || '',
                ville: t.company_details?.ville || '',
                telephone: t.company_details?.telephone || '',
            };
            this.profileModalOpen = true;
        },

        toggleAllowedProfile(pid) {
            if (this.profileForm.allowed_profiles.includes(pid)) {
                this.profileForm.allowed_profiles = this.profileForm.allowed_profiles.filter((x) => x !== pid);
            } else {
                this.profileForm.allowed_profiles.push(pid);
            }
        },

        async saveTenantProfile() {
            this.saving = true;
            try {
                const allowed = this.profileForm.all_sectors
                    ? ['*']
                    : Array.from(new Set([this.profileForm.primary_sector, ...this.profileForm.allowed_profiles].filter(Boolean)));
                const res = await window.BergagAPI.patch(`/api/admin/platform/tenants/${this.profileForm.tenant_id}/profile`, {
                    company_name: this.profileForm.company_name,
                    billing_email: this.profileForm.billing_email,
                    primary_sector: this.profileForm.primary_sector,
                    allowed_profiles: allowed,
                    apply_sector_to_users: Boolean(this.profileForm.apply_sector_to_users),
                    ice: this.profileForm.ice,
                    rc: this.profileForm.rc,
                    ville: this.profileForm.ville,
                    telephone: this.profileForm.telephone,
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Mise à jour impossible.', 'error');
                    return;
                }
                this.profileModalOpen = false;
                Alpine.store('app').showToast(`Profil entreprise et secteur mis à jour pour ${data.company_name}.`, 'success');
                await this.refreshAll();
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        openPlanModal(t, billingReq = null) {
            const targetPlan = billingReq?.requested_plan || t.plan || 'pro_pme';
            this.planForm = {
                tenant_id: t.id,
                company_name: t.company_name || '',
                plan: ['starter_free', 'launch_free', 'pro_pme', 'enterprise'].includes(targetPlan) ? targetPlan : 'pro_pme',
                plan_status: billingReq ? 'active' : (t.plan_status || 'active'),
                extend_trial_days: '',
                invoice_ref: billingReq?.invoice_ref || '',
                billing_request_id: billingReq?.id || '',
            };
            this.planModalOpen = true;
        },

        async saveTenantPlan() {
            this.saving = true;
            try {
                const payload = {
                    plan: this.planForm.plan,
                    plan_status: this.planForm.plan_status || null,
                    invoice_ref: this.planForm.invoice_ref || null,
                    billing_request_id: this.planForm.billing_request_id || null,
                };
                if (this.planForm.extend_trial_days && Number(this.planForm.extend_trial_days) > 0) {
                    payload.extend_trial_days = Number(this.planForm.extend_trial_days);
                }
                const res = await window.BergagAPI.patch(`/api/admin/platform/tenants/${this.planForm.tenant_id}/plan`, payload);
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Impossible de modifier le plan.', 'error');
                    return;
                }
                this.planModalOpen = false;
                Alpine.store('app').showToast('Plan / Essai mis à jour.', 'success');
                await this.refreshAll();
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        openStatusModal(t, nextActive) {
            this.statusForm = {
                tenant_id: t.id,
                company_name: t.company_name,
                is_active: Boolean(nextActive),
                reason: t.suspension_reason || (nextActive ? '' : 'Compte frauduleux / non vérifié'),
            };
            this.statusModalOpen = true;
        },

        async saveTenantStatus() {
            this.saving = true;
            try {
                const res = await window.BergagAPI.patch(`/api/admin/platform/tenants/${this.statusForm.tenant_id}/status`, {
                    is_active: Boolean(this.statusForm.is_active),
                    reason: this.statusForm.reason || '',
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Action refusée.', 'error');
                    return;
                }
                this.statusModalOpen = false;
                Alpine.store('app').showToast(
                    this.statusForm.is_active ? 'Entreprise réactivée.' : 'Entreprise suspendue et sessions révoquées.',
                    'success'
                );
                await this.refreshAll();
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        openDeleteModal(t) {
            this.deleteTarget = t;
            this.deleteConfirmText = '';
            this.deleteModalOpen = true;
        },

        async confirmDeleteTenant() {
            if (!this.deleteTarget) return;
            this.saving = true;
            try {
                const res = await window.BergagAPI.del(`/api/admin/platform/tenants/${this.deleteTarget.id}`);
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Suppression impossible.', 'error');
                    return;
                }
                this.deleteModalOpen = false;
                Alpine.store('app').showToast(`Compte ${data.slug} supprimé définitivement.`, 'success');
                await this.refreshAll();
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        async submitCreateTenant() {
            this.saving = true;
            try {
                const res = await window.BergagAPI.post('/api/admin/platform/tenants', {
                    company_name: this.createForm.company_name,
                    slug: this.createForm.slug || this.createForm.company_name.toLowerCase().replace(/[^a-z0-9]+/g, '-').slice(0, 40),
                    plan: this.createForm.plan,
                    admin_email: this.createForm.admin_email || null,
                    admin_password: this.createForm.admin_password || null,
                    admin_full_name: this.createForm.admin_full_name || 'Administrateur Entreprise',
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Création impossible.', 'error');
                    return;
                }
                this.createModalOpen = false;
                this.createForm = { company_name: '', slug: '', plan: 'pro_pme', admin_email: '', admin_password: '', admin_full_name: 'Administrateur Entreprise' };
                Alpine.store('app').showToast(`Entreprise ${data.company_name} créée.`, 'success');
                await this.refreshAll();
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        async updateUserField(u, overrides = {}) {
            try {
                const res = await window.BergagAPI.put(`/api/auth/users/${encodeURIComponent(u.email)}/access`, {
                    role: overrides.role ?? u.role,
                    default_profile: overrides.default_profile ?? u.default_profile,
                    allowed_profiles: overrides.allowed_profiles ?? (Array.isArray(u.allowed_profiles) ? u.allowed_profiles : ['*']),
                    is_active: overrides.is_active !== undefined ? overrides.is_active : u.is_active,
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    Alpine.store('app').showToast(data.detail || 'Mise à jour utilisateur impossible.', 'error');
                    return;
                }
                Alpine.store('app').showToast(`Accès mis à jour pour ${u.email}.`, 'success');
                await this.refreshAll();
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async updateContactStatus(reqItem, nextStatus) {
            try {
                const res = await window.BergagAPI.patch(`/api/admin/platform/contact-requests/${reqItem.id}`, { status: nextStatus });
                if (res.ok) {
                    reqItem.status = nextStatus;
                    Alpine.store('app').showToast('Statut de la demande mis à jour.', 'success');
                }
            } catch (e) {}
        },

        async updateBillingStatus(reqItem, nextStatus) {
            try {
                const res = await window.BergagAPI.patch(`/api/admin/platform/billing-requests/${reqItem.id}`, { status: nextStatus });
                if (res.ok) {
                    reqItem.status = nextStatus;
                    Alpine.store('app').showToast('Statut facturation mis à jour.', 'success');
                }
            } catch (e) {}
        },

        activateFromBilling(reqItem) {
            const tenant = this.tenants.find((t) => t.id === reqItem.tenant_id) || {
                id: reqItem.tenant_id,
                company_name: reqItem.company_name,
                plan: reqItem.requested_plan,
                plan_status: 'active',
            };
            this.openPlanModal(tenant, reqItem);
        },
    };
};
