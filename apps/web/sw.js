// Offline-readable shell (architecture §8). API responses are never cached:
// they carry founder data and must be fresh; actions need a connection.
const CACHE = "aicos-shell-v2";
const SHELL = ["/", "/index.html", "/styles.css", "/app.js", "/views.js", "/ui.js", "/api.js",
  "/webauthn.js", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/health/")) return;
  // Network first, so a new deployment is picked up; the cache serves offline.
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        if (response.ok && SHELL.includes(url.pathname)) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(event.request, copy));
        }
        return response;
      })
      .catch(() => caches.match(event.request).then((hit) => hit || caches.match("/index.html"))),
  );
});

// Web Push (architecture §8). The payload is a short message and an in-app
// link; nothing in it is acted on without the founder opening the app.
self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch { data = {}; }
  const title = data.title || "AI-COS";
  event.waitUntil(self.registration.showNotification(title, {
    body: data.body || "",
    tag: data.tag || data.category || "aicos",
    data: { url: data.url || "#/today" },
    icon: "/icon.svg",
    badge: "/icon.svg",
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const hash = String((event.notification.data && event.notification.data.url) || "#/today");
  const target = new URL("/" + (hash.startsWith("#") ? hash : "#/today"), self.location.origin).href;
  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
    for (const client of list) {
      if (new URL(client.url).origin === self.location.origin && "focus" in client) {
        client.navigate(target);
        return client.focus();
      }
    }
    return self.clients.openWindow(target);
  }));
});
