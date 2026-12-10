/**
 * Social-inspired User Profile Hub (/profil)
 */
window.userProfilePage = function () {
    return {
        activeTab: 'access',
        pipelineCount: 0,
        availableProfiles: [],
        theme: localStorage.getItem('bergag_theme') || 'dark',
        defaultView: localStorage.getItem('bergag_mobile_view') || 'cards',

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAuth: true });
            if (!ok) return;
            await Promise.all([this.loadPipelineCount(), this.loadProfiles()]);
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
                'pipeline:manage': 'Gérer Mes Dossiers (Pipeline)',
                'radar:view_all': 'Accès complet Radar Acheteurs',
                'radar:view_competitors': 'Accès Radar Concurrence',
                'tuner:feedback': 'Entraîner l\'IA (Swipe & Tune)',
                'crawler:trigger': 'Déclencher le Crawler WAF',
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
