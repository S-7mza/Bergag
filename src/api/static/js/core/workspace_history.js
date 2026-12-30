/**
 * Cross-device Workspace Activity & Resume Trail client helper.
 * - Auto-logs visits to /ao/:id, /avis/:id, /dossier/:id/analyse, /dossier/:id/preparer
 * - Caches the latest 10 recent items per tenant in localStorage for instant PWA/mobile paint
 * - Exposes window.BergagWorkspace for the Home "Reprendre" strip and /pipeline History tab
 */
(function () {
    if (window.BergagWorkspace) return;

    const CACHE_BASE_KEY = 'bergag_ws_recent_v1';

    function cacheKey() {
        return window.BergagAPI && typeof window.BergagAPI.tenantKey === 'function'
            ? window.BergagAPI.tenantKey(CACHE_BASE_KEY)
            : CACHE_BASE_KEY;
    }

    function hasAuth() {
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

    function cachedItems() {
        try {
            const raw = localStorage.getItem(cacheKey());
            if (!raw) return [];
            const parsed = JSON.parse(raw);
            return Array.isArray(parsed) ? parsed : [];
        } catch (e) {
            return [];
        }
    }

    function saveCache(items) {
        try {
            localStorage.setItem(cacheKey(), JSON.stringify((items || []).slice(0, 12)));
        } catch (e) {}
    }

    function authHeaders(jsonBody) {
        const h = window.BergagAPI && typeof window.BergagAPI.authHeaders === 'function'
            ? { ...window.BergagAPI.authHeaders() }
            : {};
        if (jsonBody) h['Content-Type'] = 'application/json';
        return h;
    }

    async function fetchRecent(opts) {
        const o = opts || {};
        const params = new URLSearchParams();
        if (o.limit) params.set('limit', String(o.limit));
        if (o.onlyWithActions) params.set('only_with_actions', 'true');
        if (o.sourceType && (o.sourceType === 'ao' || o.sourceType === 'bdc')) {
            params.set('source_type', o.sourceType);
        }
        if (o.q) params.set('q', String(o.q).trim());

        const url = `/api/workspace/recent${params.toString() ? '?' + params.toString() : ''}`;
        try {
            const res = window.BergagAPI && typeof window.BergagAPI.get === 'function'
                ? await window.BergagAPI.get(url)
                : await fetch(url, { credentials: 'same-origin', headers: authHeaders(false) });
            if (!res || !res.ok) return null;
            const data = await res.json();
            if (!o.q && !o.sourceType && !o.onlyWithActions && Array.isArray(data.items)) {
                saveCache(data.items);
            }
            return data;
        } catch (e) {
            return null;
        }
    }

    async function dismiss(portalId) {
        const pid = Number(portalId || 0);
        if (!pid) return false;
        const url = `/api/workspace/recent/${encodeURIComponent(pid)}`;
        try {
            const res = window.BergagAPI && typeof window.BergagAPI.delete === 'function'
                ? await window.BergagAPI.delete(url)
                : await fetch(url, { method: 'DELETE', credentials: 'same-origin', headers: authHeaders(false) });
            if (res && res.ok) {
                saveCache(cachedItems().filter((x) => Number(x.portal_id) !== pid));
                return true;
            }
        } catch (e) {}
        return false;
    }

    function recordCurrentVisitIfTenderPage() {
        if (!hasAuth()) return;
        const path = window.location.pathname || '';
        let match = path.match(/^\/(ao|avis)\/(\d+)$/);
        let portalId = 0;
        let step = 'detail';
        let sourceType = null;
        if (match) {
            sourceType = match[1] === 'ao' ? 'ao' : 'bdc';
            portalId = Number(match[2]);
            step = 'detail';
        } else if ((match = path.match(/^\/dossier\/(\d+)\/(analyse|preparer)$/))) {
            portalId = Number(match[1]);
            step = match[2];
        } else {
            return;
        }
        if (!portalId || Number.isNaN(portalId)) return;
        // Guard against firing multiple times during the same page load
        const guardKey = `bergag_ws_visit_${portalId}_${step}`;
        if (window[guardKey]) return;
        window[guardKey] = true;

        try {
            fetch('/api/workspace/visit', {
                method: 'POST',
                credentials: 'same-origin',
                keepalive: true,
                headers: authHeaders(true),
                body: JSON.stringify({
                    portal_id: portalId,
                    step,
                    step_url: path,
                    source_type: sourceType,
                }),
            }).catch(() => {});
        } catch (e) {}
    }

    function relativeTime(isoStr) {
        if (!isoStr) return '';
        const dt = new Date(isoStr);
        if (Number.isNaN(dt.getTime())) return '';
        const diffSec = Math.max(0, Math.round((Date.now() - dt.getTime()) / 1000));
        if (diffSec < 60) return "à l'instant";
        const diffMin = Math.round(diffSec / 60);
        if (diffMin < 60) return `il y a ${diffMin} min`;
        const diffH = Math.round(diffMin / 60);
        if (diffH < 24) return `il y a ${diffH} h`;
        const diffD = Math.round(diffH / 24);
        if (diffD === 1) return 'hier';
        if (diffD < 30) return `il y a ${diffD} j`;
        return dt.toLocaleDateString('fr-FR', { day: '2-digit', month: 'short' });
    }

    function formatClock(isoStr) {
        if (!isoStr) return '';
        const dt = new Date(isoStr);
        if (Number.isNaN(dt.getTime())) return '';
        const now = new Date();
        const sameDay = dt.toDateString() === now.toDateString();
        if (sameDay) {
            return dt.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
        }
        return dt.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit' }) + ' ' +
            dt.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
    }

    function eventIconKey(evType) {
        switch (evType) {
            case 'dce_download_started':
            case 'dce_downloaded':
                return 'download';
            case 'zip_uploaded':
                return 'package';
            case 'ocr_completed':
                return 'search';
            case 'ai_analysis_started':
            case 'ai_analysis_completed':
                return 'sparkles';
            case 'bpde_edited':
            case 'bpde_restored':
            case 'bpde_repriced':
                return 'clipboard';
            case 'price_simulated':
                return 'bar-chart';
            case 'quote_added':
            case 'quote_selected':
                return 'tag';
            case 'doc_uploaded':
            case 'doc_downloaded':
            case 'prep_updated':
                return 'file-text';
            case 'agent_chat':
                return 'send';
            case 'pipeline_stage':
                return 'star';
            default:
                return 'eye';
        }
    }

    function eventIconHref(evType) {
        return `#i-${eventIconKey(evType)}`;
    }

    function eventIcon(evType) {
        // Backwards-compatible alias returning the semantic SVG key (no OS emoji)
        return eventIconKey(evType);
    }

    function eventBadgeClass(evType) {
        if (['dce_downloaded', 'zip_uploaded', 'quote_selected', 'ai_analysis_completed'].includes(evType)) {
            return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35';
        }
        if (['dce_download_started', 'ai_analysis_started', 'ocr_completed'].includes(evType)) {
            return 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35';
        }
        if (['bpde_edited', 'bpde_repriced', 'price_simulated', 'quote_added', 'bpde_restored'].includes(evType)) {
            return 'bg-amber-500/15 text-amber-300 border-amber-500/35';
        }
        if (['prep_updated', 'doc_uploaded', 'doc_downloaded', 'pipeline_stage'].includes(evType)) {
            return 'bg-indigo-500/15 text-indigo-300 border-indigo-500/35';
        }
        return 'bg-slate-800/80 text-slate-400 border-slate-700/70';
    }

    window.BergagWorkspace = {
        fetchRecent,
        dismiss,
        cachedItems,
        relativeTime,
        formatClock,
        eventIcon,
        eventIconKey,
        eventIconHref,
        eventBadgeClass,
        recordCurrentVisitIfTenderPage,
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => setTimeout(recordCurrentVisitIfTenderPage, 350));
    } else {
        setTimeout(recordCurrentVisitIfTenderPage, 350);
    }
})();
