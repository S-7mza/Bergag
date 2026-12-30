/**
 * Lightweight Google Identity Services (GIS) loader & button renderer.
 * Fetches /api/auth/providers once; if google_enabled is false, does nothing (zero 3rd-party stall).
 */
(function () {
    let _providersPromise = null;
    let _gisScriptPromise = null;

    function fetchProviders() {
        if (!_providersPromise) {
            _providersPromise = fetch('/api/auth/providers', { credentials: 'same-origin' })
                .then((r) => (r.ok ? r.json() : { google_enabled: false, google_client_id: null, otp_enabled: true }))
                .catch(() => ({ google_enabled: false, google_client_id: null, otp_enabled: true }));
        }
        return _providersPromise;
    }

    function loadGisScript() {
        if (window.google && window.google.accounts && window.google.accounts.id) {
            return Promise.resolve(true);
        }
        if (!_gisScriptPromise) {
            _gisScriptPromise = new Promise((resolve) => {
                const s = document.createElement('script');
                s.src = 'https://accounts.google.com/gsi/client';
                s.async = true;
                s.defer = true;
                s.onload = () => resolve(Boolean(window.google?.accounts?.id));
                s.onerror = () => resolve(false);
                document.head.appendChild(s);
            });
        }
        return _gisScriptPromise;
    }

    async function mountButton(containerEl, { onCredential, text = 'continue_with', locale = 'fr' } = {}) {
        if (!containerEl) return { enabled: false };
        const cfg = await fetchProviders();
        if (!cfg || !cfg.google_enabled || !cfg.google_client_id) {
            return { enabled: false };
        }
        const loaded = await loadGisScript();
        if (!loaded || !window.google?.accounts?.id) {
            return { enabled: false };
        }
        try {
            window.google.accounts.id.initialize({
                client_id: cfg.google_client_id,
                callback: (resp) => {
                    if (resp && resp.credential && typeof onCredential === 'function') {
                        onCredential(resp.credential);
                    }
                },
                auto_select: false,
                cancel_on_tap_outside: true,
            });
            containerEl.innerHTML = '';
            const width = Math.min(380, Math.max(240, Math.floor(containerEl.clientWidth || 320)));
            window.google.accounts.id.renderButton(containerEl, {
                type: 'standard',
                theme: 'outline',
                size: 'large',
                text,
                shape: 'pill',
                width,
                locale,
            });
            return { enabled: true };
        } catch (e) {
            return { enabled: false };
        }
    }

    window.MostacharGoogleAuth = {
        fetchProviders,
        mountButton,
    };
})();
