/**
 * Shared Alpine.store('app') across all multi-page routes.
 * Manages authentication state, RBAC permissions, and global toast notifications.
 */
document.addEventListener('alpine:init', () => {
    Alpine.store('app', {
        isAuthenticated: false,
        authLoading: true,
        currentUser: {
            full_name: '',
            username: '',
            email: '',
            role: 'viewer',
            title: '',
            default_profile: 'it_hardware',
            allowed_profiles: ['*'],
            permissions: [],
        },
        authModalOpen: false,
        showLoginForm: false,
        showLoginPassword: false,
        loginLoading: false,
        loginError: '',
        loginForm: { username_or_email: '', password: '' },
        marketPulse: null,
        toasts: [],
        theme: (() => {
            try { return localStorage.getItem('bergag_theme') || 'light'; } catch (e) { return 'light'; }
        })(),

        setTheme(mode) {
            const next = mode === 'light' ? 'light' : 'dark';
            this.theme = next;
            try { localStorage.setItem('bergag_theme', next); } catch (e) {}
            const html = document.documentElement;
            html.classList.remove('dark', 'light', 'bg-[#0a0c10]', 'bg-slate-100');
            html.classList.add(next, next === 'light' ? 'bg-slate-100' : 'bg-[#0a0c10]');
            this.showToast(next === 'light' ? 'Mode clair (White) activé' : 'Mode sombre (Black) activé', 'info', 2500);
        },

        hasPermission(permission) {
            return Array.isArray(this.currentUser.permissions)
                && this.currentUser.permissions.includes(permission);
        },

        showToast(message, type = 'info', duration = 4500) {
            const id = Date.now() + Math.random();
            this.toasts.push({ id, message, type });
            if (duration > 0) {
                setTimeout(() => this.removeToast(id), duration);
            }
        },

        removeToast(id) {
            this.toasts = this.toasts.filter((t) => t.id !== id);
        },

        async initAuth({ requireAdmin = false, requireAuth = false, allowedRoles = null } = {}) {
            // Hydrate immediately from SSR HttpOnly cookie context if available (zero flicker)
            const ssrUser = window.__BERGAG_SSR_USER__;
            if (ssrUser && ssrUser.email) {
                this.currentUser = {
                    full_name: ssrUser.full_name || ssrUser.email || 'Utilisateur',
                    username: ssrUser.username || '',
                    email: ssrUser.email || '',
                    role: ssrUser.role || 'viewer',
                    title: ssrUser.title || '',
                    default_profile: ssrUser.default_profile || 'it_hardware',
                    allowed_profiles: ssrUser.allowed_profiles || ['*'],
                    permissions: ssrUser.permissions || [],
                };
                this.isAuthenticated = true;
                this.authLoading = false;
                if (requireAdmin && this.currentUser.role !== 'admin') {
                    this.showToast('Accès réservé aux administrateurs.', 'error');
                    window.location.href = '/';
                    return false;
                }
                if (Array.isArray(allowedRoles) && !allowedRoles.includes(this.currentUser.role)) {
                    this.showToast('Accès non autorisé pour votre rôle.', 'error');
                    window.location.href = '/';
                    return false;
                }
                this.fetchMarketPulse();
                return true;
            }
            this.authLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/auth/me');
                if (res.ok) {
                    const data = await res.json();
                    this.currentUser = {
                        full_name: data.full_name || data.email || 'Utilisateur',
                        username: data.username || '',
                        email: data.email || '',
                        role: data.role || 'viewer',
                        title: data.title || '',
                        default_profile: data.default_profile || 'it_hardware',
                        allowed_profiles: data.allowed_profiles || ['*'],
                        permissions: data.permissions || [],
                    };
                    this.isAuthenticated = true;

                    if (requireAdmin && this.currentUser.role !== 'admin') {
                        this.showToast('Accès réservé aux administrateurs.', 'error');
                        window.location.href = '/';
                        return false;
                    }
                    if (Array.isArray(allowedRoles) && !allowedRoles.includes(this.currentUser.role)) {
                        this.showToast('Accès non autorisé pour votre rôle.', 'error');
                        window.location.href = '/';
                        return false;
                    }
                    this.fetchMarketPulse();
                    return true;
                } else {
                    this.isAuthenticated = false;
                    if (requireAuth || requireAdmin) {
                        const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
                        window.location.href = `/login?next=${nextUrl}`;
                    }
                    return false;
                }
            } catch (e) {
                console.error('Auth init error:', e);
                this.isAuthenticated = false;
                return false;
            } finally {
                this.authLoading = false;
            }
        },

        async fetchMarketPulse() {
            try {
                const res = await window.BergagAPI.get('/api/analytics/market-pulse');
                if (res.ok) {
                    this.marketPulse = await res.json();
                }
            } catch (e) {}
        },

        openAuthModal() {
            this.loginError = '';
            this.showLoginPassword = false;
            this.showLoginForm = !this.isAuthenticated;
            this.authModalOpen = true;
        },

        async submitAuthLogin() {
            const identifier = (this.loginForm?.username_or_email || '').trim();
            const password = this.loginForm?.password || '';
            if (!identifier || !password) {
                this.loginError = 'Veuillez saisir votre identifiant et mot de passe.';
                return;
            }
            this.loginLoading = true;
            this.loginError = '';
            try {
                const res = await fetch('/api/auth/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    credentials: 'same-origin',
                    body: JSON.stringify({
                        username_or_email: identifier,
                        password,
                    }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    this.loginError = data.detail || 'Identifiants incorrects.';
                    return;
                }
                if (data.token) {
                    window.BergagAPI.setToken(data.token);
                }
                if (data.user) {
                    try {
                        localStorage.setItem('bergag_user', JSON.stringify(data.user));
                        if (data.user.default_profile) {
                            localStorage.setItem('bergag_active_profile', data.user.default_profile);
                            localStorage.setItem('bergag_selected_profile', data.user.default_profile);
                        }
                    } catch (e) {}
                    this.currentUser = {
                        full_name: data.user.full_name || data.user.email || 'Utilisateur',
                        username: data.user.username || '',
                        email: data.user.email || '',
                        role: data.user.role || 'viewer',
                        title: data.user.title || '',
                        default_profile: data.user.default_profile || 'it_hardware',
                        allowed_profiles: data.user.allowed_profiles || ['*'],
                        permissions: data.user.permissions || [],
                    };
                }
                this.isAuthenticated = true;
                this.showLoginForm = false;
                this.authModalOpen = false;
                this.loginForm = { username_or_email: '', password: '' };
                window.location.reload();
            } catch (e) {
                this.loginError = 'Erreur réseau lors de la connexion.';
            } finally {
                this.loginLoading = false;
            }
        },

        async logout() {
            try {
                await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
            } catch (e) {}
            window.BergagAPI.setToken(null);
            this.isAuthenticated = false;
            this.authModalOpen = false;
            this.currentUser = { full_name: '', username: '', email: '', role: 'viewer', permissions: [] };
            window.location.href = '/login';
        },
    });
});
