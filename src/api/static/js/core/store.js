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
            notification_email: '',
            needs_notification_email: false,
            role: 'viewer',
            functional_role: '',
            title: '',
            tenant_id: 'default',
            is_platform_admin: false,
            default_profile: '',
            allowed_profiles: ['*'],
            permissions: [],
        },
        get user() {
            return this.currentUser;
        },
        hasPermission(perm) {
            const u = this.currentUser || {};
            if (u.role === 'admin') return true;
            const perms = Array.isArray(u.permissions) ? u.permissions : [];
            return perms.includes('*') || perms.includes(perm);
        },
        notifEmailBannerDismissed: false,
        authModalOpen: false,
        showLoginForm: false,
        showLoginPassword: false,
        loginLoading: false,
        loginError: '',
        loginForm: { username_or_email: '', password: '' },
        marketPulse: null,
        toasts: [],
        scrollNavVisible: true,
        isScrolledDown: false,
        _lastScrollY: 0,
        _scrollTicking: false,
        _scrollNavBound: false,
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
            const themeMeta = document.querySelector('meta[name="theme-color"]');
            if (themeMeta) themeMeta.setAttribute('content', next === 'light' ? '#f1f5f9' : '#0f172a');
            this.showToast(next === 'light' ? 'Mode clair (White) activé' : 'Mode sombre (Black) activé', 'info', 2500);
        },

        async setDefaultProfile(profileId) {
            const cleanPid = String(profileId || '').trim();
            if (!cleanPid) return { ok: false };
            try {
                const res = await (window.BergagAPI.patch
                    ? window.BergagAPI.patch('/api/auth/me/default-profile', { default_profile: cleanPid })
                    : window.BergagAPI.request('/api/auth/me/default-profile', {
                        method: 'PATCH',
                        body: JSON.stringify({ default_profile: cleanPid }),
                    }));
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    this.showToast(data?.detail || 'Impossible de mettre à jour le secteur principal.', 'error');
                    return { ok: false, error: data?.detail };
                }
                const nextPid = data.default_profile || cleanPid;
                this.currentUser = {
                    ...this.currentUser,
                    default_profile: nextPid,
                    ...(data.user || {}),
                };
                if (window.__BERGAG_SSR_USER__) {
                    window.__BERGAG_SSR_USER__ = { ...window.__BERGAG_SSR_USER__, default_profile: nextPid };
                }
                window.BergagAPI?.syncUserSession?.(this.currentUser);
                window.BergagAPI?.setActiveProfile?.(nextPid);
                this.showToast(`Secteur principal défini : ${data.profile_name || nextPid}`, 'success');
                return { ok: true, default_profile: nextPid, profile_name: data.profile_name };
            } catch (e) {
                this.showToast('Erreur réseau lors de l’enregistrement du secteur principal.', 'error');
                return { ok: false };
            }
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

        _normalizeUser(raw) {
            const email = String(raw?.email || '').trim();
            const rawNotif = String(raw?.notification_email || '').trim();
            const notifEmail = rawNotif || (email.includes('@') ? email : '');
            const needsNotif = typeof raw?.needs_notification_email === 'boolean'
                ? raw.needs_notification_email
                : (!email.includes('@') && !notifEmail.includes('@'));
            return {
                full_name: raw?.full_name || raw?.email || 'Utilisateur',
                username: raw?.username || '',
                email,
                notification_email: notifEmail,
                needs_notification_email: needsNotif,
                role: raw?.role || 'viewer',
                title: raw?.title || '',
                tenant_id: raw?.tenant_id || 'default',
                is_platform_admin: Boolean(raw?.is_platform_admin),
                default_profile: raw?.default_profile || '',
                allowed_profiles: raw?.allowed_profiles || ['*'],
                permissions: raw?.permissions || [],
            };
        },

        async initAuth({ requireAdmin = false, requirePlatformAdmin = false, requireAuth = false, allowedRoles = null } = {}) {
            // Hydrate immediately from SSR HttpOnly cookie context if available (zero flicker)
            const ssrUser = window.__BERGAG_SSR_USER__;
            if (ssrUser && ssrUser.email) {
                window.BergagAPI?.syncUserSession?.(ssrUser);
                this.currentUser = this._normalizeUser(ssrUser);
                this.isAuthenticated = true;
                this.authLoading = false;
                if (requirePlatformAdmin && !this.currentUser.is_platform_admin) {
                    this.showToast('Réservé à l’administrateur plateforme.', 'error');
                    window.location.href = '/admin/profil-entreprise';
                    return false;
                }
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
            if (!requireAuth && !requireAdmin && !requirePlatformAdmin && !localStorage.getItem('bergag_token')) {
                this.isAuthenticated = false;
                this.authLoading = false;
                return false;
            }
            this.authLoading = true;
            try {
                const res = await window.BergagAPI.get('/api/auth/me');
                if (res.ok) {
                    const data = await res.json();
                    window.BergagAPI?.syncUserSession?.(data);
                    this.currentUser = this._normalizeUser(data);
                    this.isAuthenticated = true;

                    if (requirePlatformAdmin && !this.currentUser.is_platform_admin) {
                        this.showToast('Réservé à l’administrateur plateforme.', 'error');
                        window.location.href = '/admin/profil-entreprise';
                        return false;
                    }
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
                    const data = await res.json();
                    this.marketPulse = data;
                    const diff = window.BergagAPI?.syncServerEpochs?.({
                        radarEpoch: data?.radar_epoch || res.headers?.get('X-Bergag-Radar-Epoch') || null,
                        feedEpoch: data?.feed_epoch || res.headers?.get('X-Bergag-Feed-Epoch') || null,
                    });
                    if (diff?.radarEpochChanged) {
                        window.BergagPWA?.scheduleRadarPrewarm?.({ delayMs: 400, force: true });
                    }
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
                if (window.BergagAPI?.syncUserSession) {
                    window.BergagAPI.syncUserSession(data.user || null, data.token || null);
                } else if (data.token) {
                    window.BergagAPI.setToken(data.token);
                }
                if (data.user) {
                    this.currentUser = this._normalizeUser(data.user);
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

        revealNav() {
            this.scrollNavVisible = true;
        },

        initScrollNav() {
            if (this._scrollNavBound || typeof window === 'undefined') return;
            if (document.getElementById('smart-top-nav')) return;
            this._scrollNavBound = true;
            this._lastScrollY = Math.max(0, window.scrollY || window.pageYOffset || 0);
            window.addEventListener('scroll', () => {
                if (this._scrollTicking) return;
                this._scrollTicking = true;
                window.requestAnimationFrame(() => {
                    this._scrollTicking = false;
                    const y = Math.max(0, window.scrollY || window.pageYOffset || 0);
                    const delta = y - this._lastScrollY;
                    const notifOpen = Boolean(window.Alpine?.store?.('notifications')?.popoverOpen);
                    const dialogOpen = Boolean(
                        document.querySelector('[role="dialog"][aria-modal="true"]:not([style*="display: none"])')
                    );
                    const overlayOpen = Boolean(this.authModalOpen || notifOpen || dialogOpen);

                    if (y <= 56 || overlayOpen) {
                        this.scrollNavVisible = true;
                        this.isScrolledDown = y > 56;
                    } else {
                        this.isScrolledDown = true;
                        if (delta > 10 && y > 110) {
                            this.scrollNavVisible = false;
                        } else if (delta < -6) {
                            this.scrollNavVisible = true;
                        }
                    }
                    this._lastScrollY = y;
                });
            }, { passive: true });
        },

        async logout() {
            try {
                await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin', keepalive: true });
            } catch (e) {}
            window.__BERGAG_SSR_USER__ = null;
            if (window.BergagAPI?.clearClientCaches) {
                window.BergagAPI.clearClientCaches({ keepAuth: false });
            } else {
                window.BergagAPI.setToken(null);
            }
            this.isAuthenticated = false;
            this.authModalOpen = false;
            this.currentUser = {
                full_name: '',
                username: '',
                email: '',
                role: 'viewer',
                tenant_id: 'default',
                is_platform_admin: false,
                default_profile: '',
                allowed_profiles: ['*'],
                permissions: [],
            };
            window.location.href = '/login';
        },
    });
    const appStore = Alpine.store('app');
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => appStore.initScrollNav());
    } else {
        appStore.initScrollNav();
    }
});
