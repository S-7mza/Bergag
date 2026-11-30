/**
 * Page controller for /admin/equipe (Team, RBAC & Access Management).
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
        newUserForm: {
            full_name: '',
            email: '',
            title: '',
            role: 'analyst',
            password: '',
            default_profile: 'special_ai_hybrid',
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

        async updateUserAccess(u) {
            try {
                const allowed = u.role === 'admin'
                    ? ['*']
                    : (u.allowed_profiles && u.allowed_profiles.length && !u.allowed_profiles.includes('*')
                        ? u.allowed_profiles
                        : [u.default_profile || 'special_ai_hybrid']);
                const res = await window.BergagAPI.put(`/api/auth/users/${encodeURIComponent(u.email)}/access`, {
                    role: u.role,
                    is_active: u.is_active !== false,
                    default_profile: u.default_profile || 'special_ai_hybrid',
                    allowed_profiles: allowed,
                });
                if (res.ok) {
                    const updated = await res.json();
                    u.permissions = updated.permissions;
                    u.allowed_profiles = updated.allowed_profiles;
                    Alpine.store('app').showToast(
                        `Accès mis à jour pour ${u.full_name} (${u.role} • ${u.default_profile})`,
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

        async createNewUser() {
            this.creatingUser = true;
            try {
                const payload = { ...this.newUserForm };
                const res = await window.BergagAPI.post('/api/auth/users', payload);
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(`Collaborateur ${data.full_name || data.email} créé.`, 'success');
                    this.newUserModalOpen = false;
                    this.newUserForm = {
                        full_name: '',
                        email: '',
                        title: '',
                        role: 'analyst',
                        password: '',
                        default_profile: 'special_ai_hybrid',
                    };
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
    };
}
