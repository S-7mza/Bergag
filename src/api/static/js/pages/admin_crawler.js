/**
 * Page controller for /admin/crawler (Crawler Operations & WAF Telemetry).
 */
function adminCrawlerPage() {
    return {
        crawlPagesInput: '2',
        crawlerTelemetry: {
            status: 'idle',
            last_run_at: '—',
            last_duration_seconds: 0,
            waf_status: 'F5 BIG-IP ASM Ready',
        },

        async init() {
            const ok = await Alpine.store('app').initAuth({ requireAdmin: true, requirePlatformAdmin: true });
            if (ok) {
                await this.fetchCrawlerStatus();
            }
        },

        async fetchCrawlerStatus() {
            try {
                const res = await window.BergagAPI.get('/api/crawler/status');
                if (res.ok) {
                    this.crawlerTelemetry = await res.json();
                }
            } catch (e) {
                console.error('Error fetching crawler status:', e);
            }
        },

        async triggerCrawl() {
            if (!Alpine.store('app').hasPermission('crawler:trigger')) return;
            try {
                const res = await window.BergagAPI.post('/api/crawler/run', {
                    pages: parseInt(this.crawlPagesInput, 10),
                    send_emails: false,
                });
                const data = await res.json();
                if (res.ok) {
                    Alpine.store('app').showToast(data.message || 'Collecte live démarrée !', 'success');
                    this.crawlerTelemetry.status = 'crawling';
                    setTimeout(() => this.fetchCrawlerStatus(), 3000);
                } else {
                    Alpine.store('app').showToast(data.detail || 'Erreur lors du lancement', 'error');
                }
            } catch (e) {
                Alpine.store('app').showToast('Erreur: ' + e, 'error');
            }
        },
    };
}
