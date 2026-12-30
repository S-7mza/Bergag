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

    const FEED_PATHS = ['/', '/app'];
    const LIST_PATHS = ['/', '/app', '/pipeline', '/radar'];
    const TENDER_STEP_RE = /^\/(ao|avis|dossier)\/(\d+)/;

    function isFeedPath(pathname) {
        const p = String(pathname || '/');
        return FEED_PATHS.includes(p) || p.startsWith('/offres');
    }

    function isDocumentsPath(pathname) {
        const p = String(pathname || '/');
        return p === '/documents' || p.startsWith('/documents/');
    }

    function extractTenderId(pathname) {
        const m = String(pathname || '').match(TENDER_STEP_RE);
        return m ? m[2] : null;
    }

    function safeRelativeUrl(raw) {
        if (!raw || typeof raw !== 'string') return null;
        if (raw.startsWith('/') && !raw.startsWith('//')) return raw;
        return null;
    }

    function writeDocumentsOrigin(originUrl) {
        const safe = safeRelativeUrl(originUrl);
        if (!safe) return;
        try {
            const originPath = new URL(safe, window.location.origin).pathname;
            // Never record another /documents sub-page as the return origin
            if (isDocumentsPath(originPath)) return;
            sessionStorage.setItem('bergag_documents_origin_url', safe);
        } catch (e) {}
    }

    window.bergagGetDocumentsOriginUrl = function (fallback) {
        try {
            const params = new URLSearchParams(window.location.search || '');
            const rawRet = safeRelativeUrl((params.get('return_to') || '').trim());
            if (rawRet) {
                const rp = new URL(rawRet, window.location.origin).pathname;
                if (!isDocumentsPath(rp)) return rawRet;
            }
            const saved = safeRelativeUrl(sessionStorage.getItem('bergag_documents_origin_url'));
            if (saved) {
                const sp = new URL(saved, window.location.origin).pathname;
                if (!isDocumentsPath(sp)) return saved;
            }
        } catch (e) {}
        return window.bergagGetLastFeedUrl(fallback || '/');
    };

    window.bergagDocumentsBackLabel = function (url) {
        const safe = safeRelativeUrl(url);
        if (!safe) return 'Retour';
        try {
            const p = new URL(safe, window.location.origin).pathname || '/';
            const mDoss = p.match(/^\/(dossier|ao|avis)\/(\d+)(\/([a-z-]+))?/i);
            if (mDoss) {
                const pid = mDoss[2];
                const step = (mDoss[4] || '').toLowerCase();
                if (step === 'analyse') return `Retour à l'analyse #${pid}`;
                if (step === 'preparer') return `Retour à la préparation #${pid}`;
                return `Retour au dossier #${pid}`;
            }
            if (p.startsWith('/pipeline')) return 'Retour à Mes Dossiers';
            if (p.startsWith('/radar/acheteur/')) return 'Retour au Radar Acheteur';
            if (p.startsWith('/radar/concurrent/')) return 'Retour au Radar Concurrent';
            if (p.startsWith('/radar')) return 'Retour au Radar';
            if (p.startsWith('/tuner')) return 'Retour aux Paramètres';
            if (p.startsWith('/notifications')) return 'Retour aux Notifications';
            if (p.startsWith('/profile')) return 'Retour au profil';
            if (p.startsWith('/admin/')) return 'Retour à l\'administration';
            if (isFeedPath(p)) return 'Retour aux Offres';
        } catch (e) {}
        return 'Retour';
    };

    function readOriginMap() {
        try {
            const raw = sessionStorage.getItem('bergag_nav_origin_map');
            const parsed = raw ? JSON.parse(raw) : {};
            return (parsed && typeof parsed === 'object') ? parsed : {};
        } catch (e) {
            return {};
        }
    }

    function writeOriginForTender(portalId, originUrl) {
        const safe = safeRelativeUrl(originUrl);
        if (!portalId || !safe) return;
        try {
            const originPath = new URL(safe, window.location.origin).pathname;
            // Never record another step of the same tender as the return origin
            if (extractTenderId(originPath) === String(portalId)) return;
            const map = readOriginMap();
            delete map[String(portalId)];
            map[String(portalId)] = safe;
            const keys = Object.keys(map);
            while (keys.length > 30) {
                delete map[keys.shift()];
            }
            sessionStorage.setItem('bergag_nav_origin_map', JSON.stringify(map));
        } catch (e) {}
    }

    function readOriginForTender(portalId) {
        if (!portalId) return null;
        const map = readOriginMap();
        return safeRelativeUrl(map[String(portalId)]);
    }

    function rememberListUrlIfApplicable() {
        try {
            const p = window.location.pathname || '/';
            const full = p + (window.location.search || '');
            // Dedicated feed tracker for "← Liste" — NEVER overwritten by /radar or /pipeline!
            if (isFeedPath(p)) {
                sessionStorage.setItem('bergag_last_feed_url', full);
                sessionStorage.setItem('bergag_last_list_url', full);
                sessionStorage.setItem('bergag_last_list_scroll_/', String(Math.round(window.scrollY || 0)));
                sessionStorage.setItem('bergag_last_list_scroll_' + p, String(Math.round(window.scrollY || 0)));
            } else if (LIST_PATHS.includes(p)) {
                sessionStorage.setItem('bergag_last_list_scroll_' + p, String(Math.round(window.scrollY || 0)));
            }
        } catch (e) {}
    }
    rememberListUrlIfApplicable();

    // Record true non-tender / non-documents origin on first load (handles redirects & direct links)
    (function recordOriginFromReferrerIfNeeded() {
        try {
            const curPath = window.location.pathname || '/';
            const curTid = extractTenderId(curPath);
            if (isDocumentsPath(curPath)) {
                const params = new URLSearchParams(window.location.search || '');
                const rawRet = safeRelativeUrl((params.get('return_to') || '').trim());
                if (rawRet) {
                    writeDocumentsOrigin(rawRet);
                    return;
                }
                if (document.referrer) {
                    const refUrl = new URL(document.referrer);
                    if (refUrl.origin === window.location.origin && !isDocumentsPath(refUrl.pathname)) {
                        writeDocumentsOrigin(refUrl.pathname + (refUrl.search || ''));
                    }
                }
                return;
            }
            if (!curTid || !document.referrer) return;
            const refUrl = new URL(document.referrer);
            if (refUrl.origin !== window.location.origin) return;
            if (extractTenderId(refUrl.pathname) === curTid) return;
            writeOriginForTender(curTid, refUrl.pathname + (refUrl.search || ''));
        } catch (e) {}
    })();

    // Restore scroll position gently when returning via "← Liste"
    (function restoreListScrollIfReturning() {
        try {
            if (sessionStorage.getItem('bergag_restore_list_scroll') !== '1') return;
            const p = window.location.pathname || '/';
            if (!isFeedPath(p)) return;
            sessionStorage.removeItem('bergag_restore_list_scroll');
            const y = parseInt(
                sessionStorage.getItem('bergag_last_list_scroll_' + p) ||
                sessionStorage.getItem('bergag_last_list_scroll_/') || '0',
                10
            );
            if (y > 80) {
                setTimeout(() => { try { window.scrollTo({ top: y, behavior: 'instant' }); } catch (_) { window.scrollTo(0, y); } }, 450);
            }
        } catch (e) {}
    })();

    window.bergagGetLastFeedUrl = function (fallback) {
        try {
            const saved = sessionStorage.getItem('bergag_last_feed_url');
            const safe = safeRelativeUrl(saved);
            if (safe) {
                const sp = new URL(safe, window.location.origin).pathname;
                if (isFeedPath(sp)) return safe;
            }
        } catch (e) {}
        return safeRelativeUrl(fallback) || '/';
    };

    window.bergagGetLastListUrl = function (fallback) {
        return window.bergagGetLastFeedUrl(fallback || '/');
    };

    window.bergagGoBack = function (fallbackUrl, triggerEl) {
        const curPath = window.location.pathname || '/';
        if (isDocumentsPath(curPath)) {
            const docTarget = window.bergagGetDocumentsOriginUrl(fallbackUrl || '/');
            if (triggerEl) triggerEl.classList.add('is-navigating');
            startNavBar();
            window.location.assign(docTarget);
            return;
        }
        const curTid = extractTenderId(curPath);
        const savedOrigin = readOriginForTender(curTid);
        const fallbackSafe = safeRelativeUrl(fallbackUrl);
        const target = savedOrigin || window.bergagGetLastFeedUrl(fallbackSafe || '/');

        if (triggerEl) {
            triggerEl.classList.add('is-navigating');
        }
        startNavBar();

        let sameOriginRef = false;
        let refIsSameTenderStep = false;
        try {
            if (document.referrer) {
                const refUrl = new URL(document.referrer);
                sameOriginRef = refUrl.origin === window.location.origin;
                if (curTid) {
                    refIsSameTenderStep = extractTenderId(refUrl.pathname) === curTid;
                }
            }
        } catch (e) {}

        // If we came straight from a real non-tender page (and not another step of this same tender),
        // prefer bfcache history.back() — otherwise jump directly to the recorded non-tender origin / feed list
        // so Detail <-> Analysis <-> Prep can NEVER ping-pong loop!
        if (!curTid && sameOriginRef && window.history.length > 1) {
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

        if (curTid && sameOriginRef && !refIsSameTenderStep && window.history.length > 1) {
            // Confirm referrer matches saved non-tender origin before trusting history.back()
            let refMatchesOrigin = true;
            if (savedOrigin) {
                try {
                    const refU = new URL(document.referrer);
                    const origU = new URL(savedOrigin, window.location.origin);
                    refMatchesOrigin = refU.pathname === origU.pathname;
                } catch (e) {}
            }
            if (refMatchesOrigin) {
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
            const listTarget = window.bergagGetLastFeedUrl(href || '/');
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

            const curTid = extractTenderId(window.location.pathname);
            const destTid = extractTenderId(url.pathname);
            // Leaving a non-documents page into /documents: save exact origin URL
            if (!isDocumentsPath(window.location.pathname) && isDocumentsPath(url.pathname)) {
                writeDocumentsOrigin(window.location.pathname + (window.location.search || ''));
            }
            // Leaving a non-tender page into a tender page: save exact origin URL
            if (!curTid && destTid) {
                writeOriginForTender(destTid, window.location.pathname + (window.location.search || ''));
            }
            // Moving between steps of the SAME tender (Fiche <-> Analyse <-> Prépa): replace history entry
            // so browser native Back exits straight to the origin page instead of looping!
            if (anchor.hasAttribute('data-tender-step-link') && curTid && destTid && curTid === destTid) {
                e.preventDefault();
                anchor.classList.add('is-navigating');
                startNavBar();
                window.location.replace(url.pathname + url.search + url.hash);
                return;
            }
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
