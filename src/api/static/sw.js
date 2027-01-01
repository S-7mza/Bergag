/**
 * Mostachar Progressive Web App Service Worker (root scope "/")
 * Handles installability, lightweight static asset caching, and >=70% BDC/AO OS notifications.
 */
const SW_CACHE_VERSION = 'bergag-pwa-v40';
const RADAR_DATA_CACHE = 'bergag-radar-data-v2';
const RADAR_SOFT_TTL_MS = 20 * 60 * 1000;
const RADAR_MAX_CACHE_ENTRIES = 12;
const inflightRadarJobs = new Map();

function _radarCacheReq(cacheKey) {
    return new Request(`${self.location.origin}/__bergag_radar_cache__/${encodeURIComponent(String(cacheKey || ''))}`);
}

async function _readRadarCache(cacheKey) {
    try {
        const cache = await caches.open(RADAR_DATA_CACHE);
        const res = await cache.match(_radarCacheReq(cacheKey));
        if (!res) return null;
        return await res.json();
    } catch (e) {
        return null;
    }
}

async function _writeRadarCache(cacheKey, record) {
    try {
        const cache = await caches.open(RADAR_DATA_CACHE);
        const req = _radarCacheReq(cacheKey);
        await cache.put(
            req,
            new Response(JSON.stringify(record), {
                headers: { 'Content-Type': 'application/json', 'X-Bergag-Cached-At': String(record.ts || Date.now()) },
            })
        );
        const keys = await cache.keys();
        if (keys.length > RADAR_MAX_CACHE_ENTRIES) {
            const stamped = await Promise.all(
                keys.map(async (k) => {
                    const m = await cache.match(k);
                    const ts = Number(m?.headers?.get('X-Bergag-Cached-At') || 0);
                    return { k, ts };
                })
            );
            stamped.sort((a, b) => a.ts - b.ts);
            const excess = stamped.slice(0, Math.max(0, stamped.length - RADAR_MAX_CACHE_ENTRIES));
            await Promise.all(excess.map((item) => cache.delete(item.k)));
        }
    } catch (e) {}
}

async function broadcastRadarEvent(payload, targetClient = null) {
    if (targetClient && typeof targetClient.postMessage === 'function') {
        try {
            targetClient.postMessage(payload);
        } catch (e) {}
        return;
    }
    try {
        if (typeof BroadcastChannel !== 'undefined') {
            const ch = new BroadcastChannel('bergag-radar-sync');
            ch.postMessage(payload);
            ch.close();
        }
    } catch (e) {}
    try {
        const windowClients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        windowClients.forEach((client) => {
            try {
                client.postMessage(payload);
            } catch (e) {}
        });
    } catch (e) {}
}

const PRECACHE_ASSETS = [
    '/static/manifest.json',
    '/static/css/app.css',
    '/static/js/core/pwa.js',
    '/static/icons/icon-180.png',
    '/static/icons/icon-192.png',
    '/static/icons/icon-512.png',
    '/static/icons/badge-96.png',
    '/static/icons/favicon-64.png',
    '/static/img/mascot/mascot-bust-160.webp',
    '/static/img/mascot/mascot-med-384.webp',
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
                keys
                    .filter((k) => k !== SW_CACHE_VERSION && k !== RADAR_DATA_CACHE)
                    .map((k) => caches.delete(k))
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
        inflightRadarJobs.clear();
        event.waitUntil(
            caches.keys().then((keys) => Promise.all(keys.map((k) => caches.delete(k))))
        );
        return;
    }
    if (data.type === 'BERGAG_RADAR_STATUS' && data.cacheKey) {
        const key = String(data.cacheKey);
        const knownEpoch = String(data.radarEpoch || '');
        const existing = inflightRadarJobs.get(key);
        if (existing) {
            event.waitUntil(
                broadcastRadarEvent(
                    {
                        type: 'BERGAG_RADAR_JOB_STATE',
                        cacheKey: key,
                        status: 'running',
                        startedAt: existing.startedAt,
                        phase: existing.phase || 2,
                    },
                    event.source
                )
            );
            return;
        }
        event.waitUntil(
            _readRadarCache(key).then((cached) => {
                const epochOk = !knownEpoch || !cached?.radarEpoch || cached.radarEpoch === knownEpoch;
                if (cached && cached.data && epochOk) {
                    return broadcastRadarEvent(
                        {
                            type: 'BERGAG_RADAR_JOB_STATE',
                            cacheKey: key,
                            status: 'cached',
                            ts: Number(cached.ts || 0),
                            radarEpoch: cached.radarEpoch || '',
                            data: cached.data,
                        },
                        event.source
                    );
                }
                return broadcastRadarEvent(
                    { type: 'BERGAG_RADAR_JOB_STATE', cacheKey: key, status: 'idle' },
                    event.source
                );
            })
        );
        return;
    }
    if (data.type === 'BERGAG_RADAR_FETCH' && data.cacheKey && data.url) {
        const key = String(data.cacheKey);
        const force = Boolean(data.force);
        const knownEpoch = String(data.radarEpoch || '');
        const existing = inflightRadarJobs.get(key);
        if (!force && existing) {
            event.waitUntil(
                broadcastRadarEvent({
                    type: 'BERGAG_RADAR_JOB_STATE',
                    cacheKey: key,
                    status: 'running',
                    startedAt: existing.startedAt,
                    phase: existing.phase || 2,
                })
            );
            return;
        }
        const jobPromise = (async () => {
            if (!force) {
                const cached = await _readRadarCache(key);
                const epochOk = !knownEpoch || !cached?.radarEpoch || cached.radarEpoch === knownEpoch;
                const cachedFresh = Boolean(
                    cached &&
                    cached.data &&
                    Array.isArray(cached.data.niches) &&
                    !cached.data?.meta?.warming &&
                    !(cached.data?.meta?.stale && cached.data?.meta?.refreshing)
                );
                if (cachedFresh && epochOk && (Date.now() - Number(cached.ts || 0)) < RADAR_SOFT_TTL_MS) {
                    await broadcastRadarEvent({
                        type: 'BERGAG_RADAR_JOB_STATE',
                        cacheKey: key,
                        status: 'done',
                        fromCache: true,
                        ts: Number(cached.ts || Date.now()),
                        radarEpoch: cached.radarEpoch || '',
                        data: cached.data,
                    });
                    return;
                }
            }
            const startedAt = Date.now();
            const jobMeta = { startedAt, phase: 1, url: String(data.url) };
            inflightRadarJobs.set(key, jobMeta);
            await broadcastRadarEvent({
                type: 'BERGAG_RADAR_JOB_STATE',
                cacheKey: key,
                status: 'running',
                startedAt,
                phase: 1,
            });
            try {
                const headers = data.headers && typeof data.headers === 'object' ? data.headers : {};
                jobMeta.phase = 2;
                const res = await fetch(String(data.url), { credentials: 'same-origin', headers });
                if (!res || !res.ok) {
                    const statusCode = res ? res.status : 0;
                    inflightRadarJobs.delete(key);
                    await broadcastRadarEvent({
                        type: 'BERGAG_RADAR_JOB_STATE',
                        cacheKey: key,
                        status: 'error',
                        startedAt,
                        statusCode,
                        message: `HTTP ${statusCode || '—'}`,
                    });
                    return;
                }
                const json = await res.json();
                const radarEpoch = String(res.headers?.get('X-Bergag-Radar-Epoch') || json?.meta?.radar_epoch || knownEpoch || '');
                const feedEpoch = String(res.headers?.get('X-Bergag-Feed-Epoch') || '');
                const ts = Date.now();
                // NEVER cache empty/warming/stale server responses — otherwise polling & tab clicks get stuck forever.
                const isCacheable = Boolean(
                    json &&
                    Array.isArray(json.niches) &&
                    !json?.meta?.warming &&
                    !(json?.meta?.stale && json?.meta?.refreshing)
                );
                if (isCacheable) {
                    await _writeRadarCache(key, { ts, radarEpoch, data: json });
                }
                inflightRadarJobs.delete(key);
                await broadcastRadarEvent({
                    type: 'BERGAG_RADAR_JOB_STATE',
                    cacheKey: key,
                    status: 'done',
                    fromCache: false,
                    startedAt,
                    ts,
                    radarEpoch,
                    feedEpoch,
                    data: json,
                });
            } catch (err) {
                inflightRadarJobs.delete(key);
                await broadcastRadarEvent({
                    type: 'BERGAG_RADAR_JOB_STATE',
                    cacheKey: key,
                    status: 'error',
                    startedAt,
                    statusCode: 0,
                    message: String(err?.message || 'network_error'),
                });
            }
        })();
        event.waitUntil(jobPromise);
        return;
    }
    if (data.type === 'BERGAG_SHOW_NOTIFICATION' && data.title) {
        event.waitUntil(
            self.registration.showNotification(data.title, {
                body: data.body || '',
                icon: data.icon || '/static/icons/icon-192.png',
                badge: '/static/icons/badge-96.png',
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
    const title = payload.title || `🎯 ${sourceLabel} ${scoreTxt} • Mostachar`;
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
                badge: '/static/icons/badge-96.png',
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
