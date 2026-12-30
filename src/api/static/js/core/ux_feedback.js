/**
 * Global instant UI responsiveness:
 * 1. Top navigation progress bar (#bergag-nav-bar) on any internal link or back navigation.
 * 2. Smart instant back ([data-smart-back]) using same-origin history.back() (bfcache) with fallback.
 * 3. Clean reset on pageshow (including bfcache restore).
 */
(function () {
    if (window.__BERGAG_UX_FEEDBACK__) return;
    window.__BERGAG_UX_FEEDBACK__ = true;

    let navBar = null;
    let navTimer = null;

    function ensureNavBar() {
        if (navBar && document.body && document.body.contains(navBar)) return navBar;
        if (!document.body) return null;
        navBar = document.getElementById('bergag-nav-bar');
        if (!navBar) {
            navBar = document.createElement('div');
            navBar.id = 'bergag-nav-bar';
            navBar.setAttribute('aria-hidden', 'true');
            document.body.appendChild(navBar);
        }
        return navBar;
    }

    function startNavBar() {
        const bar = ensureNavBar();
        if (!bar) return;
        clearTimeout(navTimer);
        bar.classList.remove('is-done');
        bar.style.width = '18%';
        bar.classList.add('is-active');
        requestAnimationFrame(() => {
            bar.style.width = '72%';
        });
        navTimer = setTimeout(() => {
            if (bar.classList.contains('is-active')) {
                bar.style.width = '90%';
            }
        }, 650);
    }

    function resetNavUI() {
        clearTimeout(navTimer);
        const bar = document.getElementById('bergag-nav-bar');
        if (bar) {
            bar.classList.remove('is-active');
            bar.style.width = '0%';
        }
        document.querySelectorAll('.is-navigating').forEach((el) => {
            el.classList.remove('is-navigating');
        });
    }

    window.bergagStartNavFeedback = startNavBar;
    window.bergagResetNavUI = resetNavUI;

    const LIST_PATHS = ['/', '/pipeline', '/radar'];
    function rememberListUrlIfApplicable() {
        try {
            const p = window.location.pathname || '/';
            if (LIST_PATHS.includes(p)) {
                sessionStorage.setItem('bergag_last_list_url', p + (window.location.search || ''));
                sessionStorage.setItem('bergag_last_list_scroll_' + p, String(Math.round(window.scrollY || 0)));
            }
        } catch (e) {}
    }
    rememberListUrlIfApplicable();

    // Restore scroll position gently when returning via "← Liste"
    (function restoreListScrollIfReturning() {
        try {
            if (sessionStorage.getItem('bergag_restore_list_scroll') !== '1') return;
            const p = window.location.pathname || '/';
            if (!LIST_PATHS.includes(p)) return;
            sessionStorage.removeItem('bergag_restore_list_scroll');
            const y = parseInt(sessionStorage.getItem('bergag_last_list_scroll_' + p) || '0', 10);
            if (y > 80) {
                setTimeout(() => { try { window.scrollTo({ top: y, behavior: 'instant' }); } catch (_) { window.scrollTo(0, y); } }, 450);
            }
        } catch (e) {}
    })();

    window.bergagGetLastListUrl = function (fallback) {
        try {
            const saved = sessionStorage.getItem('bergag_last_list_url');
            if (saved && saved.startsWith('/') && !saved.startsWith('//')) return saved;
        } catch (e) {}
        return fallback || '/';
    };

    window.bergagGoBack = function (fallbackUrl, triggerEl) {
        const target = window.bergagGetLastListUrl(fallbackUrl || '/');
        if (triggerEl) {
            triggerEl.classList.add('is-navigating');
        }
        startNavBar();

        let sameOriginRef = false;
        let refIsTenderStep = false;
        try {
            if (document.referrer) {
                const refUrl = new URL(document.referrer);
                sameOriginRef = refUrl.origin === window.location.origin;
                refIsTenderStep = /^\/(ao|avis|dossier)\/\d+/.test(refUrl.pathname || '');
            }
        } catch (e) {}

        // Avoid ping-ponging between Detail <-> Analysis <-> Prep of the same tender
        if (sameOriginRef && !refIsTenderStep && window.history.length > 1) {
            let leftPage = false;
            const onLeave = () => {
                leftPage = true;
                window.removeEventListener('pagehide', onLeave);
            };
            window.addEventListener('pagehide', onLeave, { once: true });
            window.history.back();
            setTimeout(() => {
                window.removeEventListener('pagehide', onLeave);
                if (!leftPage && !document.hidden) {
                    window.location.assign(target);
                }
            }, 450);
            return;
        }

        window.location.assign(target);
    };

    document.addEventListener('click', (e) => {
        if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
            return;
        }
        const anchor = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!anchor) return;

        const href = anchor.getAttribute('href') || '';
        if (!href || href.startsWith('#') || href.startsWith('javascript:') || href.startsWith('mailto:') || href.startsWith('tel:')) {
            return;
        }
        if (anchor.hasAttribute('download') || anchor.hasAttribute('data-spa-nav') || (anchor.target && anchor.target !== '_self')) {
            return;
        }

        rememberListUrlIfApplicable();

        if (anchor.hasAttribute('data-return-list')) {
            e.preventDefault();
            try { sessionStorage.setItem('bergag_restore_list_scroll', '1'); } catch (err) {}
            const listTarget = window.bergagGetLastListUrl(href || '/');
            anchor.classList.add('is-navigating');
            startNavBar();
            window.location.assign(listTarget);
            return;
        }

        if (anchor.hasAttribute('data-smart-back')) {
            e.preventDefault();
            window.bergagGoBack(href || '/', anchor);
            return;
        }

        try {
            const url = new URL(href, window.location.href);
            if (url.origin !== window.location.origin) return;
            if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
        } catch (err) {
            return;
        }

        // Wait until bubble-phase handlers (e.g., Alpine @click SPA pushState links) finish
        // so `e.defaultPrevented` is accurate and client-side tabs never get stuck in `.is-navigating`.
        queueMicrotask(() => {
            if (e.defaultPrevented) return;
            if (anchor.className && (anchor.className.includes('rounded-') || anchor.className.includes('px-'))) {
                anchor.classList.add('is-navigating');
            }
            startNavBar();
        });
    }, true);

    window.addEventListener('pageshow', resetNavUI);
    window.addEventListener('popstate', () => {
        setTimeout(resetNavUI, 120);
    });
})();
