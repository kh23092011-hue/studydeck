"use strict";

const APP_CACHE = "studydeck-app-v2"; // Tăng số (v2 -> v3 -> v4...) mỗi lần đẩy bản vá
const CDN_CACHE = "studydeck-cdn-v1"; // Chỉ tăng khi đổi phiên bản pdf.js trên CDN
const APP_SHELL = [
  "./",
  "./index.html",
  "./manifest.json",
  "./icon.svg"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(APP_CACHE)
      .then((cache) =>
        Promise.all(
          APP_SHELL.map(async (asset) => {
            // cache: "reload" ép bỏ qua HTTP cache của trình duyệt
            const res = await fetch(asset, { cache: "reload" });
            if (!res.ok) {
              throw new Error(`Không tải được ${asset}: HTTP ${res.status}`);
            }
            await cache.put(asset, res);
          })
        )
      )
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys
          .filter((k) => k !== APP_CACHE && k !== CDN_CACHE)
          .map((k) => caches.delete(k))
      ))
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
  if (url.protocol !== "http:" && url.protocol !== "https:") return;

  // TUYỆT ĐỐI KHÔNG cache API Worker, GitHub hoặc Google Drive
  if (
    url.hostname.endsWith(".workers.dev") ||
    url.hostname === "api.github.com" ||
    url.hostname === "drive.google.com" ||
    url.hostname === "drive.usercontent.google.com"
  ) {
    return;
  }

  // Cache pdf.js / cmaps / standard_fonts sau lần mở đầu có mạng
  if (url.hostname === "cdn.jsdelivr.net") {
    event.respondWith(
      caches.open(CDN_CACHE).then((cache) =>
        cache.match(req).then((cached) => {
          if (cached) return cached;
          return fetch(req).then((res) => {
            if (res && res.ok && (res.type === "cors" || res.type === "basic")) {
              cache.put(req, res.clone());
            }
            return res;
          });
        })
      )
    );
    return;
  }

  // Same-origin: Network-First kèm cache: "no-cache" để luôn kiểm tra bản mới
  if (url.origin === self.location.origin) {
    if (req.mode === "navigate") {
      event.respondWith(
        // Dùng req.url thay vì new Request(req, ...) để tránh TypeError khi mode là "navigate"
        fetch(req.url, { cache: "no-cache" })
          .then((res) => {
            if (res && res.ok && res.type === "basic" && !res.redirected) {
              const isIndex =
                url.pathname.endsWith("/") || url.pathname.endsWith("/index.html");
              const writeCache = caches.open(APP_CACHE).then((c) =>
                isIndex
                  ? Promise.all([
                      c.put("./index.html", res.clone()),
                      c.put("./", res.clone())
                    ])
                  : c.put(req, res.clone())
              );
              return writeCache.catch(() => {}).then(() => res);
            }
            return res;
          })
          .catch(() =>
            caches.match(req).then((cached) => cached || caches.match("./index.html"))
          )
      );
      return;
    }

    event.respondWith(
      fetch(req.url, { cache: "no-cache" })
        .then((res) => {
          if (res && res.ok && res.type === "basic" && !res.redirected) {
            const copy = res.clone();
            return caches.open(APP_CACHE)
              .then((c) => c.put(req, copy))
              .catch(() => {})
              .then(() => res);
          }
          return res;
        })
        .catch(() => caches.match(req))
    );
  }
});
