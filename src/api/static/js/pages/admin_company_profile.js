/**
 * Page controller for /admin/profil-entreprise (Real Company Profile & Tampermonkey Userscript).
 */
function adminCompanyProfilePage() {
    return {
        profile: {
            nom: '',
            prenom: '',
            email: '',
            raison_social: '',
            ice: '',
            adresse: '',
            cp: '',
            ville: '',
            tel: '',
            fax: '',
            dce_inbox_dir: '',
        },
        loading: false,
        saving: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await this.fetchProfile();
            }
        },

        async fetchProfile() {
            this.loading = true;
            try {
                const res = await window.BergagAPI.get('/api/admin/company-profile');
                if (res.ok) {
                    const data = await res.json();
                    if (data.profile) {
                        this.profile = { ...this.profile, ...data.profile };
                    }
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur chargement profil entreprise.', 'error');
            } finally {
                this.loading = false;
            }
        },

        async saveProfile() {
            this.saving = true;
            try {
                const res = await window.BergagAPI.put('/api/admin/company-profile', this.profile);
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Profil entreprise enregistré !', 'success');
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors de la sauvegarde.', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            } finally {
                this.saving = false;
            }
        },

        async downloadUserscript() {
            try {
                const res = await window.BergagAPI.get('/api/admin/company-profile/userscript.user.js');
                if (!res.ok) {
                    Alpine.store('app').showToast('Enregistrez d’abord votre profil.', 'warning');
                    return;
                }
                const text = await res.text();
                const blob = new Blob([text], { type: 'application/javascript;charset=utf-8' });
                const url = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = url;
                a.download = 'bergag_atexo_dce.user.js';
                document.body.appendChild(a);
                a.click();
                a.remove();
                URL.revokeObjectURL(url);
                Alpine.store('app').showToast('Script téléchargé — glissez-le dans Tampermonkey pour l’installer.', 'success');
            } catch (e) {
                Alpine.store('app').showToast('Erreur téléchargement userscript.', 'error');
            }
        },
    };
}
