/* Stockly service worker.
 *
 * Inventory and prices must always be live, so:
 *   - non-GET requests (sales, write-offs, prices, batch receipts) are never touched;
 *   - /api/ responses and HTML pages are never cached: pages go to the network, and only when the
 *     network is down an offline notice is shown instead (no stale stock or prices, ever);
 *   - only static files under /static/ are cached (stale-while-revalidate).
 *
 * Updates: the server replaces __BUILD_VERSION__ below with a hash of every static file and of this
 * script (see routers/web/pwa.py). A new deploy therefore changes this file, so browsers install the
 * new worker, which precaches fresh copies (bypassing the HTTP cache), and on activation deletes the
 * previous version's cache. Nothing has to be bumped by hand.
 */
const CACHE_PREFIX = "stockly-static-";
const CACHE_NAME = CACHE_PREFIX + "__BUILD_VERSION__";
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
      // cache: "reload" skips the browser's HTTP cache, so a new version never precaches old files.
      .then((cache) => cache.addAll(PRECACHE_URLS.map((url) => new Request(url, { cache: "reload" }))))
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
  // cache: "no-cache" revalidates with the server (a cheap 304 when nothing changed).
  const fromNetwork = fetch(request, { cache: "no-cache" }).then((response) => {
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
