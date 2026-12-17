// The build appends a map of current fingerprinted JS/CSS paths to SHA-256.
// Only static subresources of an open Studio page can use this cache.
function installStudioCache(digests) {
  const name = "vks-studio-static-v1";
  const origin = self.location.origin;
  self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
  self.addEventListener("activate", event => event.waitUntil((async () => {
    await self.clients.claim();
    const cache = await caches.open(name);
    for (const request of await cache.keys()) {
      if (!digests[new URL(request.url).pathname]) await cache.delete(request);
    }
  })().catch(() => {})));

  async function save(cache, key, copy) {
    if (copy.status !== 200 || copy.redirected || copy.type !== "basic" ||
        /no-store/i.test(copy.headers.get("cache-control") || "") ||
        !/^(?:text\/css|(?:application|text)\/javascript)(?:;|$)/i.test(copy.headers.get("content-type") || "")) return;
    const bytes = await copy.arrayBuffer();
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    if (btoa(String.fromCharCode(...hash)) !== digests[new URL(key).pathname]) return;
    await cache.put(key, new Response(bytes, { headers: {
      "Content-Type": copy.headers.get("content-type"),
      "X-Content-Type-Options": "nosniff",
      "Cache-Control": "private, max-age=31536000, immutable",
    }}));
  }

  self.addEventListener("message", event => {
    if (event.origin !== origin || event.data?.type !== "warm-static" || !Array.isArray(event.data.paths)) return;
    event.waitUntil((async () => {
      const cache = await caches.open(name);
      for (const path of new Set(event.data.paths.slice(0, 64))) {
        if (typeof path !== "string" || !Object.hasOwn(digests, path)) continue;
        const key = origin + path;
        if (await cache.match(key)) continue;
        // No network fallback. A miss waits for a normal page request.
        const copy = await fetch(key, { mode: "same-origin", cache: "only-if-cached" }).catch(() => null);
        if (copy) await save(cache, key, copy);
      }
    })().catch(() => {}));
  });

  self.addEventListener("fetch", event => {
    const request = event.request;
    if (!event.clientId || request.method !== "GET" ||
        !["style", "script"].includes(request.destination) ||
        request.headers.has("range") || request.headers.has("authorization") ||
        request.cache === "no-store" || request.cache === "reload" || request.cache === "no-cache") return;
    const url = new URL(request.url);
    if (url.origin !== origin || url.search || !digests[url.pathname]) return;

    // Use a clean URL key so no incoming headers or credentials are persisted.
    const key = url.href;
    const lookup = caches.open(name).catch(() => null);
    const result = lookup.then(async cache => {
      const hit = cache && await cache.match(key).catch(() => null);
      if (hit) return { response: hit };
      const response = await fetch(request);
      return { response, copy: cache && response.clone(), cache };
    });
    event.respondWith(result.then(({ response }) => response));
    event.waitUntil(result.then(({ copy, cache }) => copy && save(cache, key, copy)).catch(() => {}));
  });
}
