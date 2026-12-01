export const hostedStudio =
  typeof document !== "undefined" &&
  document.querySelector('meta[name="vks-hosted-studio"]') !== null;

export const prototypeCacheName = "vks-private-prototype-v1";
const cacheLimit = 24 * 1024 * 1024;

export function prototypeCacheKey(accountId: string, digest?: string) {
  const key = new URL("/__vks_private_prototype", location.origin);
  key.searchParams.set("account", accountId);
  if (digest) key.searchParams.set("digest", digest);
  return key.href;
}

async function accountEntries(cache: Cache, accountId: string) {
  return (await cache.keys()).filter((request) => {
    const key = new URL(request.url);
    return key.pathname === "/__vks_private_prototype" && key.searchParams.get("account") === accountId;
  });
}

export async function storePrototype(
  cache: Cache,
  accountId: string,
  key: string,
  tag: string,
  bytes: ArrayBuffer,
  signal: AbortSignal,
) {
  if (signal.aborted || bytes.byteLength > cacheLimit) return;
  // Use the verified bytes so warm reads avoid the transport decompression
  // and storage is independent of the gateway's response headers and stream.
  await cache.put(key, new Response(bytes, {
    headers: { ETag: tag, "Content-Length": String(bytes.byteLength) },
  }));
  if (signal.aborted) {
    await cache.delete(key);
    return;
  }
  const old = (await accountEntries(cache, accountId)).filter((entry) => entry.url !== key);
  const previous = old.at(-1);
  const size = previous && Number((await cache.match(previous))?.headers.get("Content-Length"));
  const retainPrevious = size && size + bytes.byteLength <= cacheLimit;
  await Promise.all((retainPrevious ? old.slice(0, -1) : old).map((entry) => cache.delete(entry)));
}

export async function clearPrototypeCache(accountId: string) {
  if (!hostedStudio || !("caches" in window)) return;
  const cache = await caches.open(prototypeCacheName).catch(() => undefined);
  if (cache) await accountEntries(cache, accountId).then((entries) =>
    Promise.all(entries.map((entry) => cache.delete(entry, { ignoreVary: true }))),
  ).catch(() => {});
}
