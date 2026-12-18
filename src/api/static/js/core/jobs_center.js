/**
 * Unified Action & Progress Center (Alpine.store('jobs')).
 * Uses a single-flight unified polling loop (never N separate timers) and
 * filters stale jobs so UI & DB pools never get saturated.
 */
(function () {
    const BASE_STORAGE_KEY = 'bergag_jobs_center_v2';
    const STALE_CLIENT_MS = 20 * 60 * 1000;

    function storageKey() {
        return window.BergagAPI?.tenantKey ? window.BergagAPI.tenantKey(BASE_STORAGE_KEY) : BASE_STORAGE_KEY;
    }

    try { localStorage.removeItem('bergag_jobs_center_v1'); } catch (e) {}

    function loadStoredJobs() {
        try {
            const raw = localStorage.getItem(storageKey());
            if (!raw) return [];
            const parsed = JSON.parse(raw);
            if (!Array.isArray(parsed)) return [];
            const now = Date.now();
            return parsed
                .filter((j) => {
                    if (!j || !j.id || !j.title || j.title === 'undefined') return false;
                    // Never surface background ingestion batches or platform-only jobs inside the floating popup dock
                    const actUrl = String(j.actionUrl || '');
                    if (actUrl.startsWith('/admin/ingestion') || actUrl.startsWith('/admin/crawler') || actUrl.startsWith('/admin/platform') || String(j.id || '').startsWith('live_')) {
                        return false;
                    }
                    const active = !['complete', 'failed'].includes(j.status);
                    if (active && j.createdAt && (now - j.createdAt) > STALE_CLIENT_MS) {
                        return false;
                    }
                    return true;
                })
                .slice(0, 6);
        } catch (e) {
            return [];
        }
    }

    function saveStoredJobs(jobs) {
        try {
            const serializable = (jobs || []).slice(0, 6).map((j) => ({
                id: j.id,
                kind: j.kind || 'server',
                jobId: j.jobId || '',
                title: j.title || 'Tâche en cours',
                icon: j.icon || '⚡',
                actionUrl: j.actionUrl || '',
                status: j.status || 'queued',
                progress: Number(j.progress || 0),
                message: j.message || '',
                error: j.error || '',
                steps: Array.isArray(j.steps) ? j.steps : [],
                createdAt: j.createdAt || Date.now(),
            }));
            localStorage.setItem(storageKey(), JSON.stringify(serializable));
        } catch (e) {}
    }

    function hasAuthContext() {
        try {
            if (window.Alpine && typeof Alpine.store === 'function' && Alpine.store('app')?.isAuthenticated) {
                return true;
            }
            if (window.__BERGAG_SSR_USER__ && window.__BERGAG_SSR_USER__.email) {
                return true;
            }
            return Boolean(localStorage.getItem('bergag_token'));
        } catch (e) {
            return false;
        }
    }

    function authHeaders() {
        if (window.BergagAPI && typeof window.BergagAPI.authHeaders === 'function') {
            return window.BergagAPI.authHeaders();
        }
        const tok = localStorage.getItem('bergag_token') || '';
        return tok ? { 'Authorization': `Bearer ${tok}` } : {};
    }

    document.addEventListener('alpine:init', () => {
        const initial = loadStoredJobs();
        const store = {
            jobs: initial,
            minimized: false,
            _callbacks: {},
            _pollTimer: null,
            _pollInFlight: false,
            _lastDiscoveryTs: 0,

            get activeCount() {
                return this.jobs.filter((j) => !['complete', 'failed'].includes(j.status)).length;
            },

            get activeServerCount() {
                return this.jobs.filter((j) => (j.kind === 'server' || j.kind === 'server_live') && !['complete', 'failed'].includes(j.status)).length;
            },

            get hasJobs() {
                return this.jobs.length > 0;
            },

            init() {
                setTimeout(() => this._tick(true), 600);
                this._scheduleNextPoll();
            },

            _scheduleNextPoll() {
                if (this._pollTimer) clearTimeout(this._pollTimer);
                const intervalMs = this.activeServerCount > 0 ? 1500 : 15000;
                this._pollTimer = setTimeout(async () => {
                    await this._tick(false);
                    this._scheduleNextPoll();
                }, intervalMs);
            },

            async _tick(forceDiscovery = false) {
                if (this._pollInFlight) return;
                const now = Date.now();
                const hasActiveServer = this.activeServerCount > 0;
                if (!hasActiveServer && !forceDiscovery && (now - this._lastDiscoveryTs) < 14000) {
                    return;
                }
                this._pollInFlight = true;
                this._lastDiscoveryTs = now;
                try {
                    await this.syncActiveFromServer();
                } finally {
                    this._pollInFlight = false;
                }
            },

            async syncActiveFromServer() {
                if (!hasAuthContext()) return;
                try {
                    const r = await fetch('/api/jobs/active', {
                        credentials: 'same-origin',
                        headers: authHeaders(),
                    });
                    if (!r.ok) return;
                    const data = await r.json();
                    const serverJobs = Array.isArray(data?.jobs) ? data.jobs : [];
                    const activeIds = new Set();

                    serverJobs.slice(0, 6).forEach((sj) => {
                        const sAct = String(sj?.action_url || '');
                        if (sAct.startsWith('/admin/ingestion') || sAct.startsWith('/admin/crawler') || sAct.startsWith('/admin/platform') || String(sj?.id || '').startsWith('live_')) {
                            return;
                        }
                        activeIds.add(sj.id);
                        const existing = this.jobs.find((j) => j.id === sj.id);
                        this._upsert({
                            id: sj.id,
                            kind: sj.kind || 'server',
                            jobId: sj.job_id || '',
                            title: existing?.title || sj.title || 'Tâche en cours',
                            icon: existing?.icon || sj.icon || '⚡',
                            actionUrl: existing?.actionUrl || sj.action_url || '',
                            status: sj.status || 'in_progress',
                            progress: Number(sj.progress ?? existing?.progress ?? 0),
                            message: sj.message || existing?.message || 'Traitement en cours...',
                            error: '',
                            steps: (Array.isArray(sj.steps) && sj.steps.length > 0) ? sj.steps : (existing?.steps || []),
                            createdAt: existing?.createdAt || Date.now(),
                        });
                    });

                    // Finalize any tracked server jobs that are no longer active on the server
                    const finishedCandidates = this.jobs.filter(
                        (j) => (j.kind === 'server' || j.kind === 'server_live')
                            && !['complete', 'failed'].includes(j.status)
                            && !activeIds.has(j.id)
                    );

                    for (const j of finishedCandidates) {
                        if (j.kind === 'server' && j.jobId) {
                            await this._finalizeServerJob(j);
                        } else {
                            this._upsert({ ...j, status: 'complete', progress: 100, message: 'Terminé' });
                            window.dispatchEvent(new CustomEvent('bergag:job-complete', { detail: j }));
                        }
                    }
                } catch (e) {}
            },

            async _finalizeServerJob(job) {
                try {
                    const r = await fetch(`/api/jobs/${encodeURIComponent(job.jobId)}`, {
                        credentials: 'same-origin',
                        headers: authHeaders(),
                    });
                    if (r.status === 404) {
                        this.dismiss(job.id);
                        return;
                    }
                    if (!r.ok) return;
                    const data = await r.json();
                    if (data.status !== 'complete' && data.status !== 'failed') {
                        // Filtered out by /api/jobs/active because it is stale/orphaned on server
                        this.dismiss(job.id);
                        return;
                    }
                    const finalStatus = data.status;
                    const nextJob = {
                        ...job,
                        status: finalStatus,
                        progress: finalStatus === 'complete' ? 100 : Number(data.progress ?? job.progress ?? 100),
                        message: data.message || (finalStatus === 'complete' ? 'Terminé' : 'Échec'),
                        error: data.error || '',
                        steps: data?.result?.steps || job.steps || [],
                    };
                    this._upsert(nextJob);
                    if (finalStatus === 'complete') {
                        window.dispatchEvent(new CustomEvent('bergag:job-complete', { detail: nextJob }));
                        if (typeof this._callbacks[job.id] === 'function') {
                            try { await this._callbacks[job.id](nextJob, data); } catch (e) {}
                            delete this._callbacks[job.id];
                        }
                    }
                } catch (e) {}
            },

            _upsert(jobObj) {
                const idx = this.jobs.findIndex((j) => j.id === jobObj.id);
                if (idx >= 0) {
                    this.jobs.splice(idx, 1, { ...this.jobs[idx], ...jobObj });
                } else {
                    this.jobs.unshift(jobObj);
                    if (this.jobs.length > 6) {
                        this.jobs = this.jobs.slice(0, 6);
                    }
                }
                saveStoredJobs(this.jobs);
            },

            trackServerJob({ jobId, title, icon = '⚡', actionUrl = '', initialMessage = 'Lancement...', steps = [], onComplete = null }) {
                if (!jobId) return;
                const id = `srv_${jobId}`;
                this.minimized = false;
                if (typeof onComplete === 'function') {
                    this._callbacks[id] = onComplete;
                }
                this._upsert({
                    id,
                    kind: 'server',
                    jobId,
                    title,
                    icon,
                    actionUrl,
                    status: 'queued',
                    progress: 5,
                    message: initialMessage,
                    error: '',
                    steps,
                    createdAt: Date.now(),
                });
                this._tick(true).then(() => this._scheduleNextPoll());
            },

            trackLocalAction({ id, title, icon = '🔄', actionUrl = '', message = 'En cours...', progress = 25, steps = [] }) {
                this.minimized = false;
                this._upsert({
                    id,
                    kind: 'local',
                    jobId: '',
                    title,
                    icon,
                    actionUrl,
                    status: 'in_progress',
                    progress,
                    message,
                    error: '',
                    steps,
                    createdAt: Date.now(),
                });
            },

            updateLocalAction(id, patch) {
                const existing = this.jobs.find((j) => j.id === id);
                if (!existing) return;
                this._upsert({ ...existing, ...patch });
            },

            dismiss(id) {
                delete this._callbacks[id];
                this.jobs = this.jobs.filter((j) => j.id !== id);
                saveStoredJobs(this.jobs);
            },

            clearFinished() {
                this.jobs = this.jobs.filter((j) => !['complete', 'failed'].includes(j.status));
                saveStoredJobs(this.jobs);
            },

            async triggerRecalculate(profileName = '') {
                const rawProf = profileName || (window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile('all') : (localStorage.getItem('bergag_selected_profile') || 'all'));
                const prof = encodeURIComponent(rawProf);
                try {
                    const res = await fetch(`/api/recalculate-scores?profile_name=${prof}&source_type=all`, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: authHeaders(),
                    });
                    const data = await res.json().catch(() => ({}));
                    if (res.ok && data.job_id) {
                        this.trackServerJob({
                            jobId: data.job_id,
                            title: 'Recalcul des scores (BDC & AO)',
                            icon: '🔄',
                            actionUrl: '/',
                            initialMessage: 'Recalcul BDC & AO en cours...',
                        });
                    } else if (window.Alpine && Alpine.store('app')?.showToast) {
                        Alpine.store('app').showToast(data.detail || 'Erreur recalcul des scores', 'error');
                    }
                } catch (e) {
                    if (window.Alpine && Alpine.store('app')?.showToast) {
                        Alpine.store('app').showToast('Erreur réseau recalcul', 'error');
                    }
                }
            },

            async triggerAiDbSync(profileName = '') {
                const rawProf = profileName || (window.BergagAPI?.getActiveProfile ? window.BergagAPI.getActiveProfile('all') : (localStorage.getItem('bergag_selected_profile') || 'all'));
                const prof = encodeURIComponent(rawProf);
                try {
                    const res = await fetch(`/api/agent/sync-db?profile_name=${prof}`, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: authHeaders(),
                    });
                    const data = await res.json().catch(() => ({}));
                    if (res.ok && data.job_id) {
                        this.trackServerJob({
                            jobId: data.job_id,
                            title: 'Diagnostic IA Base de Données',
                            icon: '🤖',
                            actionUrl: '/',
                            initialMessage: data.message || 'Analyse IA des avis en cours...',
                        });
                    } else if (window.Alpine && Alpine.store('app')?.showToast) {
                        Alpine.store('app').showToast(data.detail || 'Erreur Diagnostic IA BD', 'error');
                    }
                } catch (e) {
                    if (window.Alpine && Alpine.store('app')?.showToast) {
                        Alpine.store('app').showToast('Erreur réseau Diagnostic IA', 'error');
                    }
                }
            },
        };

        Alpine.store('jobs', store);
        store.init();
    });
})();
