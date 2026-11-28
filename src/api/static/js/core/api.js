/**
 * Core HTTP client for Bergag MPA pages.
 * Automatically attaches JWT Bearer token from localStorage.
 */
window.BergagAPI = {
    getToken() {
        return localStorage.getItem('bergag_token') || '';
    },

    setToken(token) {
        if (token) {
            localStorage.setItem('bergag_token', token);
        } else {
            localStorage.removeItem('bergag_token');
        }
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
        const res = await fetch(url, { ...options, headers });
        if (res.status === 401 && !url.includes('/api/auth/')) {
            const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
            window.location.href = `/login?next=${nextUrl}`;
        }
        return res;
    },

    get(url) {
        return this.request(url, { method: 'GET' });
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
