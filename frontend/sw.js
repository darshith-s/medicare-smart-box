/* MediCare Service Worker for offline shell caching & mobile push notifications */
const CACHE_NAME = "medicare-pwa-v2";
const ASSETS = ["/", "/index.html", "/css/styles.css", "/js/api.js", "/js/app.js", "/js/guardian.js"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(ASSETS)).catch(() => Promise.resolve())
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SHOW_PUSH_NOTIFICATION") {
    const payload = event.data.payload || {};
    event.waitUntil(
      self.registration.showNotification(payload.title || "MediCare Alert", {
        body: payload.message || "Medicine stock update",
        tag: `medicare-${payload.id || Date.now()}`,
        renotify: true,
        data: payload,
      })
    );
  }
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      if (clients.length > 0) {
        return clients[0].focus();
      }
      return self.clients.openWindow("/");
    })
  );
});
