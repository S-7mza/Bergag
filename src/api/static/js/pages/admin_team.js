/**
 * Page controller for /admin/equipe (Team, RBAC & Profile Onboarding Management).
 */
function adminTeamPage() {
    return {
        teamUsers: [],
        availableProfiles: [],
        loading: false,
        newUserModalOpen: false,
        creatingUser: false,
        teamSearch: '',
        roleFilter: 'all',
        expandedUserEmail: null,
        expandedAccessEmail: null,
        createdCredentials: null,
        copiedCredentials: false,

        functionalRoleOptions: [
            { id: '', label: 'Hériter du rôle de base' },
            { id: 'dg_admin', label: 'DG / Admin (Accès total + Validation)' },
            { id: 'cfo_finance', label: 'CFO / Finance (Fiscal, Cautions, Bilans + Valid. Finance)' },
            { id: 'bid_manager', label: 'Avant-Vente / Bid Manager (CV, Réfs, Finance)' },
            { id: 'hr_compliance', label: 'RH / Conformité (Paie CNSS, CV, Statuts + Valid. RH)' },
            { id: 'tech_lead', label: 'Technique / Delivery (CV, Réfs, ISO + Valid. Tech)' },
            { id: 'viewer', label: 'Observateur (Standard uniquement)' },
        ],
        granularDocPermOptions: [
            { id: 'documents:bid_technical_hr', label: 'CV & Diplômes (Offre Tech)' },
            { id: 'documents:financial_legal', label: 'Finance, Cautions & Fiscal' },
            { id: 'documents:strict_hr_payroll', label: 'Paie & BDS CNSS (RH Strict)' },
            { id: 'documents:verify_tech', label: 'Valider pièces Tech' },
            { id: 'documents:verify_finance', label: 'Valider pièces Finance' },
            { id: 'documents:verify_hr', label: 'Valider pièces RH' },
            { id: 'documents:verify', label: 'Valider toutes pièces' },
        ],

        newUserForm: {
            full_name: '',
            email: '',
            username: '',
            title: '',
            role: 'analyst',
            password: '',
            default_profile: 'special_ai_hybrid',
            allowed_profiles: ['special_ai_hybrid'],
            all_sectors_access: false,
            profile_mode: 'existing',
            new_profile: {
                profile_name: '',
                template_profile_id: 'special_ai_hybrid',
                scoring_mode: 'hybrid',
                categories: ['Fournitures', 'Services'],
                positive_keywords: '',
                negative_keywords: '',
            },
        },

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await Promise.all([this.fetchProfiles(), this.fetchTeamUsers()]);
            }
        },

        async fetchProfiles() {
            try {
                const res = await window.BergagAPI.get('/api/profiles');
                if (res.ok) {
                    this.availableProfiles = await res.json();
                }
            } catch (e) {
                console.error('Error fetching profiles:', e);
            }
        },

        async fetchTeamUsers() {
            this.loading = true;
            try {
                const res = await window.BergagAPI.get('/api/auth/users');
                if (res.ok) {
                    this.teamUsers = await res.json();
                }
            } catch (e) {
                console.error('Error fetching team:', e);
                Alpine.store('app').showToast('Impossible de charger les utilisateurs.', 'error');
            } finally {
                this.loading = false;
            }
        },

        filteredTeamUsers() {
            const q = (this.teamSearch || '').trim().toLowerCase();
            return (this.teamUsers || []).filter((u) => {
                if (this.roleFilter !== 'all' && u.role !== this.roleFilter) return false;
                if (!q) return true;
                return (
                    (u.full_name || '').toLowerCase().includes(q) ||
                    (u.email || '').toLowerCase().includes(q) ||
                    (u.title || '').toLowerCase().includes(q)
                );
            });
        },

        countByRole(role) {
            return (this.teamUsers || []).filter((u) => u.role === role).length;
        },

        suggestUsernameFromEmail() {
            if (!this.newUserForm.username && this.newUserForm.email && this.newUserForm.email.includes('@')) {
                this.newUserForm.username = this.newUserForm.email
                    .split('@')[0]
                    .toLowerCase()
                    .replace(/[^a-z0-9._-]/g, '');
            }
            if (
                this.newUserForm.profile_mode === 'new' &&
                !this.newUserForm.new_profile.profile_name &&
                this.newUserForm.full_name
            ) {
                this.newUserForm.new_profile.profile_name = `Secteur — ${this.newUserForm.full_name.trim()}`;
            }
        },

        generatePassword() {
            const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789!@#';
            let pwd = '';
            for (let i = 0; i < 12; i++) {
                pwd += chars.charAt(Math.floor(Math.random() * chars.length));
            }
            this.newUserForm.password = pwd;
        },

        onNewUserRoleChange() {
            if (this.newUserForm.role === 'admin') {
                this.newUserForm.all_sectors_access = true;
            } else if (this.newUserForm.all_sectors_access && this.newUserForm.role === 'viewer') {
                this.newUserForm.all_sectors_access = false;
            }
        },

        toggleNewUserAllowedProfile(pid) {
            const idx = this.newUserForm.allowed_profiles.indexOf(pid);
            if (idx >= 0) {
                this.newUserForm.allowed_profiles.splice(idx, 1);
            } else {
                this.newUserForm.allowed_profiles.push(pid);
            }
        },

        toggleNewProfileCategory(cat) {
            const cats = this.newUserForm.new_profile.categories;
            const idx = cats.indexOf(cat);
            if (idx >= 0) {
                if (cats.length > 1) cats.splice(idx, 1);
            } else {
                cats.push(cat);
            }
        },

        toggleUserAllowedProfile(u, pid) {
            if (!Array.isArray(u.allowed_profiles)) {
                u.allowed_profiles = [u.default_profile || 'special_ai_hybrid'];
            }
            // Remove wildcard if toggling a specific profile
            u.allowed_profiles = u.allowed_profiles.filter((x) => x !== '*');
            const idx = u.allowed_profiles.indexOf(pid);
            if (idx >= 0) {
                u.allowed_profiles.splice(idx, 1);
            } else {
                u.allowed_profiles.push(pid);
            }
            if (u.default_profile && !u.allowed_profiles.includes(u.default_profile)) {
                u.allowed_profiles.push(u.default_profile);
            }
        },

        toggleUserWildcardAccess(u) {
            if (Array.isArray(u.allowed_profiles) && u.allowed_profiles.includes('*')) {
                u.allowed_profiles = [u.default_profile || 'special_ai_hybrid'];
            } else {
                u.allowed_profiles = ['*'];
            }
        },

        onFunctionalRoleChange(u) {
            // Reset custom overrides so the new functional preset applies cleanly on save
            u.custom_permissions = null;
            this.updateUserAccess(u);
        },

        userHasDocPerm(u, perm) {
            if (u.role === 'admin') return true;
            if (Array.isArray(u.custom_permissions)) return u.custom_permissions.includes(perm);
            return Array.isArray(u.permissions) && u.permissions.includes(perm);
        },

        toggleUserDocPerm(u, perm) {
            if (u.role === 'admin') return;
            const current = Array.isArray(u.custom_permissions)
                ? [...u.custom_permissions]
                : (u.permissions || []).filter((p) => String(p).startsWith('documents:'));
            const idx = current.indexOf(perm);
            if (idx >= 0) {
                current.splice(idx, 1);
            } else {
                current.push(perm);
            }
            u.custom_permissions = current;
        },

        async updateUserAccess(u) {
            try {
                let allowed = Array.isArray(u.allowed_profiles) ? [...u.allowed_profiles] : [];
                if (!allowed.length) {
                    allowed = u.role === 'admin' ? ['*'] : [u.default_profile || 'special_ai_hybrid'];
                }
                if (!allowed.includes('*') && u.default_profile && !allowed.includes(u.default_profile)) {
                    allowed.push(u.default_profile);
                }
                const res = await window.BergagAPI.put(`/api/auth/users/${encodeURIComponent(u.email)}/access`, {
                    role: u.role,
                    is_active: u.is_active !== false,
                    default_profile: u.default_profile || 'special_ai_hybrid',
                    allowed_profiles: allowed,
                    functional_role: u.functional_role || null,
                    custom_permissions: Array.isArray(u.custom_permissions) ? u.custom_permissions : null,
                });
                if (res.ok) {
                    const updated = await res.json();
                    u.permissions = updated.permissions;
                    u.allowed_profiles = updated.allowed_profiles;
                    u.is_active = updated.is_active;
                    u.functional_role = updated.functional_role || '';
                    u.custom_permissions = updated.custom_permissions || null;
                    Alpine.store('app').showToast(
                        `Accès mis à jour pour ${u.full_name} (${u.role} • ${u.functional_role || u.default_profile})`,
                        'success'
                    );
                } else {
                    const err = await res.json();
                    Alpine.store('app').showToast(err.detail || 'Erreur mise à jour accès', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau : ' + e, 'error');
            }
        },

        resetNewUserForm() {
            this.newUserForm = {
                full_name: '',
                email: '',
                username: '',
                title: '',
                role: 'analyst',
                password: '',
                default_profile: 'special_ai_hybrid',
                allowed_profiles: ['special_ai_hybrid'],
                all_sectors_access: false,
                profile_mode: 'existing',
                new_profile: {
                    profile_name: '',
                    template_profile_id: 'special_ai_hybrid',
                    scoring_mode: 'hybrid',
                    categories: ['Fournitures', 'Services'],
                    positive_keywords: '',
                    negative_keywords: '',
                },
            };
        },

        async createNewUser() {
            this.creatingUser = true;
            try {
                let targetDefaultProfile = this.newUserForm.default_profile || 'special_ai_hybrid';
                let createdProfileName = targetDefaultProfile;

                // Step A: Optionally prepare a brand-new dedicated YAML profile for this user
                if (this.newUserForm.profile_mode === 'new') {
                    const profName = (this.newUserForm.new_profile.profile_name || '').trim();
                    if (!profName) {
                        Alpine.store('app').showToast('Veuillez saisir un nom pour le nouveau profil métier.', 'warning');
                        this.creatingUser = false;
                        return;
                    }
                    const profRes = await window.BergagAPI.post('/api/profiles', {
                        profile_name: profName,
                        template_profile_id: this.newUserForm.new_profile.template_profile_id,
                        scoring_mode: this.newUserForm.new_profile.scoring_mode,
                        categories: this.newUserForm.new_profile.categories,
                        positive_keywords: this.newUserForm.new_profile.positive_keywords,
                        negative_keywords: this.newUserForm.new_profile.negative_keywords,
                        contact_email: this.newUserForm.email,
                    });
                    const profData = await profRes.json();
                    if (!profRes.ok) {
                        Alpine.store('app').showToast(profData.detail || 'Erreur création du profil YAML', 'error');
                        this.creatingUser = false;
                        return;
                    }
                    targetDefaultProfile = profData.profile_id;
                    createdProfileName = `${profName} (${targetDefaultProfile}.yaml)`;
                    await this.fetchProfiles();
                }

                // Step B: Create the user with role & profile access scope
                let allowedProfiles = [];
                if (this.newUserForm.all_sectors_access) {
                    allowedProfiles = ['*'];
                } else {
                    allowedProfiles = Array.from(
                        new Set([...(this.newUserForm.allowed_profiles || []), targetDefaultProfile])
                    ).filter(Boolean);
                }

                const rawPassword = this.newUserForm.password;
                const payload = {
                    full_name: this.newUserForm.full_name,
                    email: this.newUserForm.email,
                    username: this.newUserForm.username || undefined,
                    title: this.newUserForm.title || 'Collaborateur',
                    role: this.newUserForm.role,
                    password: rawPassword,
                    default_profile: targetDefaultProfile,
                    allowed_profiles: allowedProfiles,
                };

                const res = await window.BergagAPI.post('/api/auth/users', payload);
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(`Collaborateur ${data.full_name || data.email} créé avec succès.`, 'success');
                    this.createdCredentials = {
                        full_name: data.full_name,
                        email: data.email,
                        username: data.username,
                        password: rawPassword,
                        role: data.role,
                        default_profile: data.default_profile,
                        profile_label: createdProfileName,
                        allowed_profiles: data.allowed_profiles || allowedProfiles,
                        login_url: window.location.origin,
                    };
                    this.copiedCredentials = false;
                    this.newUserModalOpen = false;
                    this.resetNewUserForm();
                    await this.fetchTeamUsers();
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la création', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la création', 'error');
            } finally {
                this.creatingUser = false;
            }
        },

        async copyCredentials() {
            if (!this.createdCredentials) return;
            const c = this.createdCredentials;
            const text = [
                `Accès Mostachar — ${c.full_name}`,
                `URL : ${c.login_url}`,
                `Email : ${c.email}`,
                `Identifiant : ${c.username}`,
                `Mot de passe provisoire : ${c.password}`,
                `Rôle : ${c.role}`,
                `Profil par défaut : ${c.profile_label}`,
                `Secteurs autorisés : ${(c.allowed_profiles || []).join(', ')}`,
            ].join('\n');
            try {
                await navigator.clipboard.writeText(text);
                this.copiedCredentials = true;
                Alpine.store('app').showToast('Identifiants copiés dans le presse-papier !', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Copie manuelle requise.', 'warning');
            }
        },
    };
}
