/**
 * Bergag Progressive Web App Service Worker (root scope "/")
 * Handles installability, lightweight static asset caching, and >=70% BDC/AO OS notifications.
 */
const SW_CACHE_VERSION = 'bergag-pwa-v11';
const PRECACHE_ASSETS = [
    '/static/manifest.json',
    '/static/css/app.css',
    '/static/js/core/pwa.js',
    '/static/icons/icon-180.png',
    '/static/icons/icon-192.png',
    '/static/icons/icon-512.png',
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(SW_CACHE_VERSION)
            .then((cache) => cache.addAll(PRECACHE_ASSETS).catch(() => null))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys()
            .then((keys) => Promise.all(
                keys.filter((k) => k !== SW_CACHE_VERSION).map((k) => caches.delete(k))
            ))
            .then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    const req = event.request;
    if (req.method !== 'GET') return;

    const url = new URL(req.url);
    if (url.origin !== self.location.origin) return;

    // Never intercept or cache API calls, HTML documents, or auth routes
    if (
        url.pathname.startsWith('/api/') ||
        url.pathname === '/login' ||
        req.mode === 'navigate' ||
        (req.headers.get('accept') || '').includes('text/html')
    ) {
        return;
    }

    // Network-first for JS/CSS/manifest so deployed updates always take effect when online
    if (url.pathname.startsWith('/static/')) {
        const isCodeAsset = /\.(js|css|json)$/i.test(url.pathname);
        if (isCodeAsset) {
            event.respondWith(
                fetch(req, { cache: 'no-cache' })
                    .then((res) => {
                        if (res && res.ok) {
                            const copy = res.clone();
                            caches.open(SW_CACHE_VERSION).then((cache) => cache.put(req, copy)).catch(() => null);
                        }
                        return res;
                    })
                    .catch(() => caches.match(req))
            );
            return;
        }

        // Cache-first for static icons/images
        event.respondWith(
            caches.match(req).then((cached) => {
                const networkFetch = fetch(req)
                    .then((res) => {
                        if (res && res.ok) {
                            const copy = res.clone();
                            caches.open(SW_CACHE_VERSION).then((cache) => cache.put(req, copy)).catch(() => null);
                        }
                        return res;
                    })
                    .catch(() => cached);
                return cached || networkFetch;
            })
        );
    }
});

self.addEventListener('message', (event) => {
    const data = event.data || {};
    if (data.type === 'BERGAG_CLEAR_CACHE') {
        event.waitUntil(
            caches.keys().then((keys) => Promise.all(keys.map((k) => caches.delete(k))))
        );
        return;
    }
    if (data.type === 'BERGAG_SHOW_NOTIFICATION' && data.title) {
        event.waitUntil(
            self.registration.showNotification(data.title, {
                body: data.body || '',
                icon: data.icon || '/static/icons/icon-192.png',
                badge: '/static/icons/icon-192.png',
                tag: data.tag || 'bergag-offer-alert',
                renotify: Boolean(data.renotify),
                silent: Boolean(data.silent),
                requireInteraction: false,
                data: { url: data.url || '/' },
            })
        );
    }
});

self.addEventListener('push', (event) => {
    let payload = {};
    try {
        payload = event.data ? event.data.json() : {};
    } catch (e) {
        payload = { body: event.data ? event.data.text() : '' };
    }
    const sourceLabel = String(payload.source_type || '').toLowerCase() === 'ao' ? 'AO' : 'BDC';
    const scoreTxt = payload.score ? `${Math.round(Number(payload.score))}%` : '≥ 70%';
    const title = payload.title || `🎯 ${sourceLabel} ${scoreTxt} • Bergag`;
    const targetUrl = payload.url || (
        payload.portal_id
            ? (sourceLabel === 'AO' ? `/ao/${payload.portal_id}` : `/avis/${payload.portal_id}`)
            : '/'
    );
    event.waitUntil(
        Promise.all([
            self.registration.showNotification(title, {
                body: payload.body || 'Nouvelle opportunité détectée sur marchespublics.gov.ma',
                icon: '/static/icons/icon-192.png',
                badge: '/static/icons/icon-192.png',
                tag: payload.tag || `bergag-push-${payload.portal_id || 'alert'}`,
                renotify: true,
                data: { url: targetUrl },
            }),
            self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
                windowClients.forEach((client) => {
                    try {
                        client.postMessage({ type: 'BERGAG_NOTIFICATION_SYNC', payload });
                    } catch (e) {}
                });
            }).catch(() => null),
        ])
    );
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const targetPath = (event.notification.data && event.notification.data.url) || '/';
    const targetUrl = new URL(targetPath, self.location.origin).href;

    event.waitUntil(
        self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
            for (const client of windowClients) {
                if (client.url.startsWith(self.location.origin) && 'focus' in client) {
                    if ('navigate' in client) {
                        client.navigate(targetUrl).catch(() => null);
                    }
                    return client.focus();
                }
            }
            if (self.clients.openWindow) {
                return self.clients.openWindow(targetUrl);
            }
            return null;
        })
    );
});
