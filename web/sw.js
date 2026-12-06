/* 极简 Service Worker：仅用于让网页具备“安装为应用”的条件，全部请求走网络。 */
self.addEventListener("install", (e) => {
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", () => {
  /* 不拦截，交给浏览器正常请求。 */
});
