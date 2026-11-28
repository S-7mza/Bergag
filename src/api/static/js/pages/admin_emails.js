/**
 * Page controller for /admin/emails (Admin Email Digest & Alert History).
 */
function adminEmailsPage() {
    return {
        emailHistory: [],
        emailHistoryLoading: false,
        selectedEmail: null,
        emailViewMode: 'html',
        digestTriggering: false,

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true });
            if (ok) {
                await this.fetchEmailHistory();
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
                            `Digest envoyé (${data.count} nouvelle(s) offre(s) ≥ 70%)`,
                            'success'
                        );
                    } else {
                        Alpine.store('app').showToast(
                            'Aucune nouvelle offre ≥ 70% à envoyer pour le moment.',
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
