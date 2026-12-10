/**
 * Page controller for /tuner (Active Learning Swipe & Tune Studio).
 */
function tunerPage() {
    return {
        availableProfiles: [],
        tunerProfileId: 'special_ai_hybrid',
        tunerScope: 'all',
        tunerCards: [],
        tunerStats: null,
        tunerLoading: false,
        tunerError: '',
        tunerSaving: false,
        tunerShowAllItems: false,
        tunerConfirmationOptions: [],
        tunerLastRejectedId: null,
        tunerDragX: 0,
        tunerStartX: 0,
        tunerIsDragging: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            if (!ok) return;

            const params = new URLSearchParams(window.location.search);
            const qp = params.get('profile');
            if (qp && qp !== 'all') {
                this.tunerProfileId = qp;
            }

            await this.fetchProfiles();
            await this.loadTunerCards();
        },

        async fetchProfiles() {
            try {
                const res = await window.BergagAPI.get('/api/profiles');
                if (res.ok) {
                    this.availableProfiles = await res.json();
                }
            } catch (e) {}
        },

        handleKeydown(e) {
            if (['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target?.tagName)) return;
            const k = e.key.toLowerCase();
            if (e.key === 'ArrowLeft' || k === 'a') this.swipeTunerCard('reject');
            else if (e.key === 'ArrowRight' || k === 'd') this.swipeTunerCard('accept');
            else if (e.key === 'ArrowDown' || k === 's') this.swipeTunerCard('skip');
            else if (e.key === 'ArrowUp' || k === 'w') this.tunerShowAllItems = !this.tunerShowAllItems;
            else if (k === 'z') this.undoTunerSwipe();
        },

        async loadTunerCards() {
            this.tunerLoading = true;
            this.tunerError = '';
            this.tunerShowAllItems = false;
            this.tunerDragX = 0;
            try {
                const res = await window.BergagAPI.get(
                    `/api/tuner/cards?profile_id=${encodeURIComponent(this.tunerProfileId)}&scope=${encodeURIComponent(this.tunerScope)}&limit=12`
                );
                if (res.ok) {
                    const data = await res.json();
                    this.tunerCards = data.cards || [];
                    this.tunerStats = data.stats || this.tunerStats;
                } else {
                    const err = await res.json().catch(() => ({}));
                    this.tunerError = err.detail || `Erreur lors du chargement des avis d'entraînement (HTTP ${res.status}).`;
                    Alpine.store('app').showToast(this.tunerError, 'error');
                }
            } catch (e) {
                this.tunerError = 'Erreur réseau lors du chargement des avis.';
                Alpine.store('app').showToast('Erreur réseau : ' + e, 'error');
            } finally {
                this.tunerLoading = false;
            }
        },

        async fetchTunerStats() {
            try {
                const res = await window.BergagAPI.get(`/api/tuner/stats?profile_id=${encodeURIComponent(this.tunerProfileId)}`);
                if (res.ok) {
                    this.tunerStats = await res.json();
                }
            } catch (e) {}
        },

        startTunerDrag(e) {
            if (this.tunerLoading || this.tunerCards.length === 0) return;
            this.tunerIsDragging = true;
            this.tunerStartX = e.clientX || (e.touches && e.touches[0]?.clientX) || 0;
            this.tunerDragX = 0;
            if (e.currentTarget && e.currentTarget.setPointerCapture) {
                try { e.currentTarget.setPointerCapture(e.pointerId); } catch (err) {}
            }
        },

        onTunerDrag(e) {
            if (!this.tunerIsDragging) return;
            const currentX = e.clientX || (e.touches && e.touches[0]?.clientX) || 0;
            this.tunerDragX = currentX - this.tunerStartX;
        },

        endTunerDrag() {
            if (!this.tunerIsDragging) return;
            this.tunerIsDragging = false;
            if (this.tunerDragX > 95) {
                this.swipeTunerCard('accept');
            } else if (this.tunerDragX < -95) {
                this.swipeTunerCard('reject');
            } else {
                this.tunerDragX = 0;
            }
        },

        async swipeTunerCard(decision) {
            if (!this.tunerCards || this.tunerCards.length === 0) return;
            const currentCard = this.tunerCards[0];

            if (decision === 'accept') this.tunerDragX = 420;
            else if (decision === 'reject') this.tunerDragX = -420;
            else this.tunerDragX = 0;

            setTimeout(() => {
                this.tunerCards = this.tunerCards.slice(1);
                this.tunerDragX = 0;
                this.tunerShowAllItems = false;
                if (this.tunerCards.length <= 2) {
                    this.loadTunerCards();
                }
            }, 180);

            try {
                const res = await window.BergagAPI.post('/api/tuner/swipe', {
                    portal_id: currentCard.portal_id,
                    profile_id: this.tunerProfileId,
                    decision,
                    score_before: currentCard.tuned_score || 50.0,
                    sampling_strategy: currentCard.sampling_strategy || 'uncertainty_boundary',
                });
                if (res.ok) {
                    const data = await res.json();
                    await this.fetchTunerStats();
                    if (data.needs_confirmation && data.confirmation_options?.length > 0) {
                        this.tunerLastRejectedId = currentCard.portal_id;
                        this.tunerConfirmationOptions = data.confirmation_options;
                    } else {
                        this.tunerConfirmationOptions = [];
                    }
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || `Erreur d'enregistrement du swipe (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast("Erreur réseau lors de l'enregistrement du swipe.", 'error');
            }
        },

        async confirmTunerRule(opt) {
            try {
                const res = await window.BergagAPI.post('/api/tuner/confirm-rule', {
                    profile_id: this.tunerProfileId,
                    rule_type: opt.type,
                    rule_value: opt.value,
                    portal_id: this.tunerLastRejectedId,
                });
                if (res.ok) {
                    const data = await res.json();
                    Alpine.store('app').showToast(data.message || 'Règle confirmée !', 'success');
                    this.tunerConfirmationOptions = [];
                    await this.fetchTunerStats();
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || `Erreur confirmation règle (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur confirmation : ' + e, 'error');
            }
        },

        async undoTunerSwipe() {
            try {
                const res = await window.BergagAPI.post('/api/tuner/undo', {
                    profile_id: this.tunerProfileId,
                });
                if (res.ok) {
                    const data = await res.json();
                    Alpine.store('app').showToast(data.message || 'Dernier swipe annulé', 'info');
                    this.tunerConfirmationOptions = [];
                    await this.loadTunerCards();
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || `Erreur annulation (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur annulation : ' + e, 'error');
            }
        },

        async saveTunerLogic() {
            this.tunerSaving = true;
            try {
                const res = await window.BergagAPI.post('/api/tuner/save-logic', {
                    profile_id: this.tunerProfileId,
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Logique enregistrée avec succès !', 'success');
                    await this.fetchTunerStats();
                } else {
                    Alpine.store('app').showToast(data.detail || `Erreur lors de la sauvegarde (HTTP ${res.status})`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau : ' + e, 'error');
            } finally {
                this.tunerSaving = false;
            }
        },

        async resetTunerSession() {
            if (!window.confirm("Réinitialiser la session d'entraînement IA pour ce profil ?")) return;
            try {
                const res = await window.BergagAPI.post('/api/tuner/reset', {
                    profile_id: this.tunerProfileId,
                });
                if (res.ok) {
                    Alpine.store('app').showToast('Session réinitialisée', 'info');
                    this.tunerConfirmationOptions = [];
                    await this.loadTunerCards();
                } else {
                    const err = await res.json().catch(() => ({}));
                    Alpine.store('app').showToast(err.detail || `Erreur réinitialisation (HTTP ${res.status}).`, 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau lors de la réinitialisation.', 'error');
            }
        },
    };
}
