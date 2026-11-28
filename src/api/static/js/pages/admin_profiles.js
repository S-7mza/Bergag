/**
 * Page controller for /admin/profils (Declarative YAML Sector Profiles & AI Scoring).
 */
function adminProfilesPage() {
    return {
        availableProfiles: [],
        selectedProfile: localStorage.getItem('bergag_selected_profile') || 'it_hardware',
        loading: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await this.fetchProfiles();
            }
        },

        async fetchProfiles() {
            this.loading = true;
            try {
                const res = await window.BergagAPI.get('/api/profiles');
                if (res.ok) {
                    this.availableProfiles = await res.json();
                }
            } catch (e) {
                console.error('Error fetching profiles:', e);
                Alpine.store('app').showToast('Erreur lors du chargement des profils.', 'error');
            } finally {
                this.loading = false;
            }
        },

        activateProfile(profileId) {
            this.selectedProfile = profileId;
            localStorage.setItem('bergag_selected_profile', profileId);
            window.location.href = `/?profile=${encodeURIComponent(profileId)}`;
        },
    };
}
