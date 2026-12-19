const CACHE_NAME = 'alk-employee-portal-v4';
const STATIC_ASSETS = [
  '/static/html5-qrcode.min.js',
  '/static/admin-portal-icon-v2-192.png',
  '/static/admin-portal-icon-v2-512.png',
  '/static/alkaramat-logo-v2.png'
];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(STATIC_ASSETS)).catch(() => null));
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(key => key.startsWith('alk-employee-portal-') && key !== CACHE_NAME)
      .map(key => caches.delete(key))
  )).then(() => self.clients.claim()));
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || !STATIC_ASSETS.includes(url.pathname)) return;
  event.respondWith(fetch(event.request).catch(() => caches.open(CACHE_NAME).then(cache => cache.match(event.request))));
});
