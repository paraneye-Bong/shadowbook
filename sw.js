const CACHE_PREFIX = "shadowbook-";
const CACHE_NAME = "shadowbook-v1.6.1";
const APP_SHELL = [
  "./",
  "./index.html",
  "./manifest.json",
  "./icons/icon.svg"
];

function isAppShellPath(pathname) {
  const scopePath = new URL(self.registration.scope).pathname;
  const rel = pathname.startsWith(scopePath) ? pathname.slice(scopePath.length) : null;
  if (rel === null) return false;
  return rel === "" || rel === "index.html" || rel === "manifest.json" || rel === "icons/icon.svg";
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL))
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME)
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 1) HTML 탐색 요청: Network First + 오프라인 캐시 폴백
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          if (resp && resp.ok && resp.type === "basic") {
            const copy = resp.clone();
            event.waitUntil(
              caches.open(CACHE_NAME).then((cache) => cache.put("./index.html", copy)).catch(() => {})
            );
          }
          return resp;
        })
        .catch(() =>
          caches.open(CACHE_NAME).then((cache) => cache.match("./index.html"))
        )
    );
    return;
  }

  // 2) 명시된 앱 셸 정적 리소스만 Cache First (현재 ShadowBook 캐시 한정)
  if (!isAppShellPath(url.pathname)) return;

  event.respondWith(
    caches.open(CACHE_NAME).then((cache) =>
      cache.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.ok && resp.type === "basic") {
            const copy = resp.clone();
            event.waitUntil(cache.put(req, copy).catch(() => {}));
          }
          return resp;
        });
      })
    )
  );
});
