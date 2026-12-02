/**
 * Reusable Alpine mixin for Buyer Art. 91 Ligne Budgétaire Dossier & Competitor 360° (AO vs BDC) Dossier
 * plus shared Fiche 60s formatting helpers for dedicated /avis/{id} and /ao/{id} pages.
 */
window.BergagDossierMixin = function () {
    return {
        buyerArt91Hint: null,
        buyerDossierOpen: false,
        buyerDossierLoading: false,
        buyerDossier: null,
        buyerDossierYear: new Date().getFullYear(),
        buyerDossierExpandedLine: 0,

        competitorDossierOpen: false,
        competitorDossierLoading: false,
        competitorDossier: null,
        competitorDossierYear: new Date().getFullYear(),
        competitorDossierSourceFilter: 'all',
        competitorDossierTab: 'wins',

        // Zone 2 expand & 4-step Je postule checklist state
        showAllItems: false,
        applyStep1Done: false,
        applyStep2Done: false,
        applyStep3Note: '',
        alignmentFeedbackState: null,

        formatCountdown(deadlineIso) {
            if (!deadlineIso) return 'En cours';
            const diff = new Date(deadlineIso).getTime() - Date.now();
            if (isNaN(diff)) return String(deadlineIso);
            if (diff <= 0) return 'Clôturé';
            const hrs = Math.floor(diff / 3600000);
            const mins = Math.floor((diff % 3600000) / 60000);
            if (hrs >= 48) {
                const days = Math.floor(hrs / 24);
                return `${days}j ${hrs % 24}h`;
            }
            return `⏳ ${hrs}h ${String(mins).padStart(2, '0')}m`;
        },

        countdownClass(deadlineIso) {
            if (!deadlineIso) return 'text-slate-300';
            const diff = new Date(deadlineIso).getTime() - Date.now();
            if (diff <= 0) return 'text-slate-500';
            if (diff < 48 * 3600000) return 'text-amber-300';
            return 'text-emerald-300';
        },

        isUrgent48h(deadlineIso) {
            if (!deadlineIso) return false;
            const diff = new Date(deadlineIso).getTime() - Date.now();
            return diff > 0 && diff < 48 * 3600000;
        },

        copyDirectLink() {
            navigator.clipboard?.writeText(window.location.href).then(() => {
                Alpine.store('app').showToast('🔗 Lien direct copié !', 'success');
            }).catch(() => {});
        },

        async submitAlignmentVote(tenderId, isAligned) {
            if (!tenderId) return;
            const profile = localStorage.getItem('bergag_selected_profile') || 'special_ai_hybrid';
            try {
                const res = await window.BergagAPI.post(`/api/tenders/${tenderId}/alignment-feedback`, {
                    profile_name: profile,
                    is_aligned: !!isAligned,
                });
                if (res.ok) {
                    this.alignmentFeedbackState = isAligned ? 'aligned' : 'misaligned';
                    if (this.tender) this.tender.alignment_feedback = this.alignmentFeedbackState;
                    Alpine.store('app').showToast(
                        isAligned ? '✅ Confirmé pertinent (+15% IA)' : '👎 Signalé hors profil',
                        isAligned ? 'success' : 'info'
                    );
                } else {
                    Alpine.store('app').showToast('Connexion requise pour voter.', 'warning');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur réseau.', 'error');
            }
        },

        async fetchBuyerArt91Hint(buyerName) {
            if (!buyerName) return;
            try {
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(buyerName)}`);
                if (res.ok) {
                    const data = await res.json();
                    if (data && data.found) this.buyerArt91Hint = data;
                }
            } catch (e) {}
        },

        async openBuyerDossier(buyerName, yearOverride = undefined) {
            if (!buyerName) return;
            this.buyerDossierOpen = true;
            this.buyerDossierLoading = true;
            this.buyerDossierExpandedLine = 0;
            if (yearOverride !== undefined) this.buyerDossierYear = yearOverride;
            const yr = this.buyerDossierYear;
            const qs = (yr !== null && yr !== undefined) ? `?year=${encodeURIComponent(yr)}` : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/buyers/${encodeURIComponent(buyerName)}${qs}`);
                if (res.ok) {
                    this.buyerDossier = await res.json();
                } else {
                    this.buyerDossier = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [] };
                }
            } catch (e) {
                this.buyerDossier = { buyer_name: buyerName, found: false, lignes_budgetaires: [], ao_awards: [] };
            } finally {
                this.buyerDossierLoading = false;
            }
        },

        async openCompetitorDossier(winnerName, yearOverride = undefined) {
            if (!winnerName) return;
            this.competitorDossierOpen = true;
            this.competitorDossierLoading = true;
            this.competitorDossierSourceFilter = 'all';
            this.competitorDossierTab = 'wins';
            if (yearOverride !== undefined) this.competitorDossierYear = yearOverride;
            const yr = this.competitorDossierYear;
            const qs = yr ? `?year=${encodeURIComponent(yr)}` : '';
            try {
                const res = await window.BergagAPI.get(`/api/analytics/competitors/${encodeURIComponent(winnerName)}${qs}`);
                if (res.ok) {
                    this.competitorDossier = await res.json();
                } else {
                    this.competitorDossier = { winner_name: winnerName, found: false, recent_wins: [], years_available: [] };
                }
            } catch (e) {
                this.competitorDossier = { winner_name: winnerName, found: false, recent_wins: [], years_available: [] };
            } finally {
                this.competitorDossierLoading = false;
            }
        },
    };
};
