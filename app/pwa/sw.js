/* Stockly service worker.
 *
 * Inventory and prices must always be live, so:
 *   - non-GET requests (sales, write-offs, prices, batch receipts) are never touched;
 *   - /api/ responses and HTML pages are never cached: pages go to the network;
 *   - only static files under /static/ are cached.
 *
 * Slow or missing network (a phone in a back room, Render waking up a sleeping server):
 *   - a page that does not answer within NAVIGATION_TIMEOUT_MS gets the "Подключаемся к серверу…" page
 *     (/static/offline.html) instead of a blank screen; that page checks /api/v1/health every few
 *     seconds and reloads itself as soon as the server answers;
 *   - the reload of that same address then waits for the server as long as it takes (no second timeout),
 *     so a page that is simply slow still opens instead of looping;
 *   - with no network at all the same page says so and reloads when the connection comes back.
 *
 * Updates: the server replaces __BUILD_VERSION__ below with a hash of every static file and of this
 * script (see app/assets.py). Pages link static files as /static/...?v=<that hash>, so a deploy changes
 * every address: the new files are fetched (never an old copy), the new worker is installed, it
 * precaches the new files and on activation deletes the previous version's cache.
 */
const VERSION = "__BUILD_VERSION__";
const CACHE_PREFIX = "stockly-static-";
const CACHE_NAME = CACHE_PREFIX + VERSION;
const OFFLINE_URL = "/static/offline.html";
const NAVIGATION_TIMEOUT_MS = 10000;
const PATIENT_FOR_MS = 2 * 60 * 1000;
// Files every page links, precached under the exact versioned address the pages use.
const VERSIONED_URLS = [
  "/static/css/app.css",
  "/static/js/pwa.js",
  "/static/js/scanner.js",
  "/static/vendor/bootstrap/bootstrap.min.css",
  "/static/vendor/bootstrap/bootstrap.bundle.min.js",
  "/static/icons/icon.svg",
  "/static/icons/icon-192.png",
].map((url) => url + "?v=" + VERSION);
const PRECACHE_URLS = [OFFLINE_URL, ...VERSIONED_URLS];

// Addresses whose page timed out recently: their next load waits for the server without a timeout.
const patientUntil = new Map();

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
    event.respondWith(staticFile(event, request, url));
  }
  // Anything else (manifest, sw.js, ...) uses the browser's normal behaviour.
});

async function offlinePage() {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(OFFLINE_URL);
  if (cached) return cached;
  return new Response(
    '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">' +
      "<title>Нет соединения — Stockly</title><p>Нет соединения с сервером. Обновите страницу.</p></html>",
    { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
  );
}

async function pageFromNetwork(request) {
  const network = fetch(request);
  const key = request.url;
  if ((patientUntil.get(key) || 0) > Date.now()) {
    // The server already kept us waiting once: this time wait as long as it takes.
    patientUntil.delete(key);
    try {
      return await network;
    } catch (error) {
      return offlinePage();
    }
  }
  let timer;
  const timedOut = new Promise((resolve) => {
    timer = setTimeout(() => resolve(null), NAVIGATION_TIMEOUT_MS);
  });
  try {
    const response = await Promise.race([network, timedOut]);
    if (response) return response;
    patientUntil.set(key, Date.now() + PATIENT_FOR_MS);
    network.catch(() => undefined); // the late answer (or failure) is simply dropped
    return offlinePage();
  } catch (error) {
    return offlinePage(); // no network at all
  } finally {
    clearTimeout(timer);
  }
}

async function staticFile(event, request, url) {
  const cache = await caches.open(CACHE_NAME);
  if (url.searchParams.get("v") === VERSION) {
    // A versioned address never changes: cache first.
    const cached = await cache.match(request);
    if (cached) return cached;
    const response = await fetch(request);
    if (response.ok && response.type === "basic") {
      event.waitUntil(cache.put(request, response.clone()));
    }
    return response;
  }
  // Anything else (another version, no version, the offline page): the network decides, the cache is
  // only a fallback when offline. cache: "no-cache" revalidates (a cheap 304 when nothing changed).
  try {
    return await fetch(request, { cache: "no-cache" });
  } catch (error) {
    const cached = await cache.match(request, { ignoreSearch: true });
    if (cached) return cached;
    throw error;
  }
}
