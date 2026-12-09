/* Stockly service worker.
 *
 * Inventory and prices must always be live, so:
 *   - non-GET requests (sales, write-offs, prices, batch receipts) are never touched;
 *   - /api/ responses and HTML pages are never cached: pages go to the network, and only when the
 *     network is down an offline notice is shown instead (no stale stock or prices, ever);
 *   - only static files under /static/ are cached (stale-while-revalidate).
 * Bump CACHE_NAME when static files change in a way that must reach phones immediately.
 */
const CACHE_PREFIX = "stockly-static-";
const CACHE_NAME = CACHE_PREFIX + "v1";
const OFFLINE_URL = "/static/offline.html";
const PRECACHE_URLS = [
  OFFLINE_URL,
  "/static/css/app.css",
  "/static/js/pwa.js",
  "/static/js/scanner.js",
  "/static/vendor/bootstrap/bootstrap.min.css",
  "/static/vendor/bootstrap/bootstrap.bundle.min.js",
  "/static/icons/icon.svg",
  "/static/icons/icon-192.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(PRECACHE_URLS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME).map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return; // mutations always go straight to the server
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return; // live data: network only, never cached

  if (request.mode === "navigate") {
    event.respondWith(pageFromNetwork(request));
    return;
  }
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(staleWhileRevalidate(event, request));
  }
  // Anything else (manifest, sw.js, ...) uses the browser's normal behaviour.
});

async function pageFromNetwork(request) {
  try {
    return await fetch(request);
  } catch (error) {
    const cache = await caches.open(CACHE_NAME);
    return (await cache.match(OFFLINE_URL)) || Response.error();
  }
}

async function staleWhileRevalidate(event, request) {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(request);
  const fromNetwork = fetch(request).then((response) => {
    if (response.ok && response.type === "basic") {
      cache.put(request, response.clone());
    }
    return response;
  });
  if (cached) {
    event.waitUntil(fromNetwork.catch(() => undefined));
    return cached;
  }
  return fromNetwork;
}
