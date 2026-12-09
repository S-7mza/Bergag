/**
 * Core HTTP client for Bergag MPA pages.
 * Uses HttpOnly SameSite=Lax cookies automatically (credentials: 'same-origin')
 * with defensive localStorage Bearer fallback (safe under Tracking Prevention).
 */
window.BergagAPI = {
    getToken() {
        try {
            return localStorage.getItem('bergag_token') || '';
        } catch (e) {
            return '';
        }
    },

    setToken(token) {
        try {
            if (token) {
                localStorage.setItem('bergag_token', token);
            } else {
                localStorage.removeItem('bergag_token');
            }
        } catch (e) {}
    },

    authHeaders(extra = {}) {
        const tok = this.getToken();
        const headers = { ...extra };
        if (tok) {
            headers['Authorization'] = `Bearer ${tok}`;
        }
        return headers;
    },

    async request(url, options = {}) {
        const headers = this.authHeaders(options.headers || {});
        if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
            headers['Content-Type'] = 'application/json';
        }
        const res = await fetch(url, {
            credentials: 'same-origin',
            ...options,
            headers,
        });
        if (res.status === 401 && !url.includes('/api/auth/')) {
            const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
            window.location.href = `/login?next=${nextUrl}`;
        }
        return res;
    },

    get(url, options = {}) {
        return this.request(url, { method: 'GET', ...options });
    },

    post(url, body = null) {
        return this.request(url, {
            method: 'POST',
            body: body !== null ? JSON.stringify(body) : undefined,
        });
    },

    put(url, body = null) {
        return this.request(url, {
            method: 'PUT',
            body: body !== null ? JSON.stringify(body) : undefined,
        });
    },

    del(url) {
        return this.request(url, { method: 'DELETE' });
    },

    _extractFilenameFromHeader(disposition, fallbackUrl) {
        if (disposition) {
            const utf8Match = disposition.match(/filename\*\s*=\s*UTF-8''([^;\n]+)/i);
            if (utf8Match && utf8Match[1]) {
                try { return decodeURIComponent(utf8Match[1].trim()); } catch (e) {}
            }
            const plainMatch = disposition.match(/filename\s*=\s*"?([^";\n]+)"?/i);
            if (plainMatch && plainMatch[1]) return plainMatch[1].trim();
        }
        try {
            const u = new URL(fallbackUrl, window.location.origin);
            const pathParam = u.searchParams.get('path');
            if (pathParam) return pathParam.split('/').pop() || 'document';
            return u.pathname.split('/').pop() || 'document';
        } catch (e) {
            return 'document';
        }
    },

    async _withFreshFileToken(url) {
        try {
            const m = String(url).match(/\/api\/tenders\/(\d+)\//);
            if (!m) return url;
            const res = await this.get(`/api/tenders/${m[1]}/attachment/file-token`);
            if (!res.ok) return url;
            const data = await res.json();
            if (!data || !data.ft) return url;
            const u = new URL(url, window.location.origin);
            u.searchParams.set('ft', data.ft);
            return u.pathname + u.search + u.hash;
        } catch (e) {
            return url;
        }
    },

    async openFile(url, { inline = true, filename = '' } = {}) {
        const win = inline ? window.open('about:blank', '_blank') : null;
        try {
            const res = await fetch(url, {
                method: 'GET',
                credentials: 'same-origin',
                headers: this.authHeaders(),
            });
            if (res.status === 401) {
                if (win && !win.closed) win.close();
                const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
                window.location.href = `/login?next=${nextUrl}`;
                return;
            }
            if (!res.ok) {
                if (win && !win.closed) win.close();
                let msg = `Erreur chargement document (${res.status})`;
                try {
                    const err = await res.json();
                    if (err && err.detail) msg = err.detail;
                } catch (e) {}
                if (window.Alpine && Alpine.store('app')?.showToast) {
                    Alpine.store('app').showToast(msg, 'error');
                }
                return;
            }
            const blob = await res.blob();
            const blobUrl = URL.createObjectURL(blob);
            if (inline) {
                if (win && !win.closed) {
                    win.location.replace(blobUrl);
                } else {
                    window.location.href = blobUrl;
                }
            } else {
                const a = document.createElement('a');
                a.href = blobUrl;
                a.download = filename || this._extractFilenameFromHeader(res.headers.get('content-disposition'), url);
                a.style.display = 'none';
                document.body.appendChild(a);
                a.click();
                a.remove();
            }
            setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
        } catch (e) {
            // CORS redirect fallback (e.g. external Atexo DCE redirect) using fresh short-lived ?ft=
            const signedUrl = await this._withFreshFileToken(url);
            if (win && !win.closed) {
                win.location.replace(signedUrl);
            } else if (inline) {
                window.open(signedUrl, '_blank');
            } else {
                window.location.href = signedUrl;
            }
        }
    },
};

document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
    }
    const anchor = event.target && event.target.closest ? event.target.closest('a[href]') : null;
    if (!anchor) return;
    const rawHref = anchor.getAttribute('href') || '';
    if (!/^\/api\/tenders\/\d+\/(?:attachment\/(?:file|download)|export-bordereau)(?:[?#]|$)/.test(rawHref)) {
        return;
    }
    event.preventDefault();
    let inline = anchor.getAttribute('target') === '_blank' && !anchor.hasAttribute('download');
    try {
        const parsed = new URL(rawHref, window.location.origin);
        if (parsed.searchParams.has('inline')) {
            inline = parsed.searchParams.get('inline') === 'true';
        }
    } catch (e) {}
    const dlName = anchor.getAttribute('download') || '';
    window.BergagAPI.openFile(rawHref, { inline, filename: dlName });
});
