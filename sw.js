// Service Worker – Offline-Caching für die Fakten-App
// Bei Änderungen an index.html/Icons die Versionsnummer erhöhen, damit Handys neu laden.
const CACHE = "weitblick-v8";
const APP_SHELL = ["./", "./index.html", "./manifest.json", "./icon-192.png", "./icon-512.png", "./icon-maskable-512.png", "./apple-touch-icon.png", "./favicon.png", "./weitblick-foto.jpg", "./hero-1.jpg", "./hero-2.jpg", "./hero-3.jpg", "./hero-4.jpg", "./hero-5.jpg", "./poppins-400.woff", "./poppins-500.woff", "./poppins-700.woff", "./foto-energie.jpg", "./foto-verkehr.jpg", "./foto-soziales.jpg", "./foto-natur.jpg", "./foto-demokratie.jpg"];

// Installation: App-Gerüst vorab speichern
self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE).then(c => c.addAll(APP_SHELL)).then(() => self.skipWaiting()));
});

// Aktivierung: alte Cache-Versionen löschen
self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", event => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;   // fremde Seiten (Quellen-Links) nicht anfassen

  // facts.json: zuerst Netz (aktuell), offline die letzte gespeicherte Kopie
  if (url.pathname.endsWith("facts.json")) {
    event.respondWith(
      fetch(req)
        .then(res => {
          const copy = res.clone();
          caches.open(CACHE).then(c => c.put("./facts.json", copy));
          return res;
        })
        .catch(() => caches.match("./facts.json"))
    );
    return;
  }

  // Alles andere: zuerst Cache (schnell), sonst Netz und nachspeichern
  event.respondWith(
    caches.match(req, { ignoreSearch: true }).then(hit => hit || fetch(req).then(res => {
      if (res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(req, copy));
      }
      return res;
    }).catch(() => caches.match("./index.html")))
  );
});
