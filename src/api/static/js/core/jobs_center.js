/**
 * Unified Action & Progress Center (Alpine.store('jobs')).
 * Persists active server jobs across page navigations and unifies progress
 * for Diagnostic IA BD, Score Recalculation, Active Sync/Reconciliation, and Ingestion.
 */
(function () {
    const STORAGE_KEY = 'bergag_jobs_center_v1';

    function loadStoredJobs() {
        try {
            const raw = localStorage.getItem(STORAGE_KEY);
            if (!raw) return [];
            const parsed = JSON.parse(raw);
            return Array.isArray(parsed) ? parsed.slice(0, 8) : [];
        } catch (e) {
            return [];
        }
    }

    function saveStoredJobs(jobs) {
        try {
            const serializable = (jobs || []).slice(0, 8).map((j) => ({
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
            localStorage.setItem(STORAGE_KEY, JSON.stringify(serializable));
        } catch (e) {}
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
            _timers: {},
            _callbacks: {},

            get activeCount() {
                return this.jobs.filter((j) => !['complete', 'failed'].includes(j.status)).length;
            },

            get hasJobs() {
                return this.jobs.length > 0;
            },

            init() {
                // Resume polling any unfinished server jobs after page navigation
                this.jobs.forEach((j) => {
                    if (j.kind === 'server' && j.jobId && !['complete', 'failed'].includes(j.status)) {
                        this._startPolling(j.id, j.jobId);
                    }
                });
                // Discover any active server/admin/cron jobs running in other tabs or on the backend
                setTimeout(() => this.syncActiveFromServer(), 600);
                this._discoveryTimer = setInterval(() => this.syncActiveFromServer(), 12000);
            },

            async syncActiveFromServer() {
                try {
                    const r = await fetch('/api/jobs/active', {
                        credentials: 'same-origin',
                        headers: authHeaders(),
                    });
                    if (!r.ok) return;
                    const data = await r.json();
                    const serverJobs = Array.isArray(data?.jobs) ? data.jobs : [];
                    const activeLiveIds = new Set();

                    serverJobs.forEach((sj) => {
                        if (sj.kind === 'server' && sj.job_id) {
                            const existing = this.jobs.find((j) => j.id === sj.id);
                            if (!existing) {
                                this._upsert({
                                    id: sj.id,
                                    kind: 'server',
                                    jobId: sj.job_id,
                                    title: sj.title || 'Tâche en cours',
                                    icon: sj.icon || '⚡',
                                    actionUrl: sj.action_url || '',
                                    status: sj.status || 'in_progress',
                                    progress: Number(sj.progress || 0),
                                    message: sj.message || 'Traitement en cours...',
                                    error: '',
                                    steps: Array.isArray(sj.steps) ? sj.steps : [],
                                    createdAt: Date.now(),
                                });
                                this._startPolling(sj.id, sj.job_id);
                            }
                        } else if (sj.kind === 'server_live') {
                            activeLiveIds.add(sj.id);
                            this._upsert({
                                id: sj.id,
                                kind: 'server_live',
                                jobId: '',
                                title: sj.title || 'Synchronisation',
                                icon: sj.icon || '📥',
                                actionUrl: sj.action_url || '/admin/ingestion',
                                status: 'in_progress',
                                progress: Number(sj.progress || 25),
                                message: sj.message || 'En cours...',
                                error: '',
                                steps: Array.isArray(sj.steps) ? sj.steps : [],
                                createdAt: Date.now(),
                            });
                        }
                    });

                    // Mark any previously active server_live job as complete if it finished
                    this.jobs.forEach((j) => {
                        if (j.kind === 'server_live' && j.status === 'in_progress' && !activeLiveIds.has(j.id)) {
                            this._upsert({
                                ...j,
                                status: 'complete',
                                progress: 100,
                                message: 'Terminé',
                            });
                            window.dispatchEvent(new CustomEvent('bergag:job-complete', { detail: j }));
                        }
                    });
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
                this._startPolling(id, jobId);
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
                if (this._timers[id]) {
                    clearInterval(this._timers[id]);
                    delete this._timers[id];
                }
                delete this._callbacks[id];
                this.jobs = this.jobs.filter((j) => j.id !== id);
                saveStoredJobs(this.jobs);
            },

            clearFinished() {
                this.jobs = this.jobs.filter((j) => !['complete', 'failed'].includes(j.status));
                saveStoredJobs(this.jobs);
            },

            _startPolling(id, jobId) {
                if (this._timers[id]) {
                    clearInterval(this._timers[id]);
                }
                const pollOnce = async () => {
                    try {
                        const r = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, {
                            credentials: 'same-origin',
                            headers: authHeaders(),
                        });
                        if (r.status === 404) {
                            this.dismiss(id);
                            return;
                        }
                        if (!r.ok) return;
                        const data = await r.json();
                        const existing = this.jobs.find((j) => j.id === id) || {};
                        const steps = data?.result?.steps || existing.steps || [];
                        const nextJob = {
                            ...existing,
                            status: data.status || 'in_progress',
                            progress: Number(data.progress ?? existing.progress ?? 0),
                            message: data.message || existing.message || 'Traitement en cours...',
                            error: data.error || '',
                            steps,
                        };
                        this._upsert(nextJob);

                        if (nextJob.status === 'complete' || nextJob.status === 'failed') {
                            clearInterval(this._timers[id]);
                            delete this._timers[id];
                            if (nextJob.status === 'complete') {
                                window.dispatchEvent(new CustomEvent('bergag:job-complete', { detail: nextJob }));
                                if (typeof this._callbacks[id] === 'function') {
                                    try { await this._callbacks[id](nextJob, data); } catch (e) {}
                                    delete this._callbacks[id];
                                }
                            }
                        }
                    } catch (e) {}
                };
                pollOnce();
                this._timers[id] = setInterval(pollOnce, 1100);
            },
        };

        Alpine.store('jobs', store);
        store.init();
    });
})();
