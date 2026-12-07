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
};
