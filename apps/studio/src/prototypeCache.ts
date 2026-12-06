export const hostedStudio =
  typeof document !== "undefined" &&
  document.querySelector('meta[name="vks-hosted-studio"]') !== null;

export const prototypeCacheName = "vks-private-prototype-v1";
const cacheLimit = 24 * 1024 * 1024;

export function prototypeCacheKey(accountId: string, digest?: string, part?: string) {
  const key = new URL("/__vks_private_prototype", location.origin);
  key.searchParams.set("account", accountId);
  if (digest) key.searchParams.set("digest", digest);
  if (part) key.searchParams.set("part", part);
  return key.href;
}

async function accountEntries(cache: Cache, accountId: string) {
  return (await cache.keys()).filter((request) => {
    const key = new URL(request.url);
    return key.pathname === "/__vks_private_prototype" && key.searchParams.get("account") === accountId;
  });
}

let cacheWrite = Promise.resolve();
export function storePrototype(
  cache: Cache,
  accountId: string,
  key: string,
  tag: string,
  bytes: ArrayBuffer,
  signal: AbortSignal,
  partDigest?: string,
) {
  const write = cacheWrite.then(() => savePrototype(cache, accountId, key, tag, bytes, signal, partDigest));
  cacheWrite = write.catch(() => {});
  return write;
}

async function savePrototype(
  cache: Cache, accountId: string, key: string, tag: string, bytes: ArrayBuffer, signal: AbortSignal,
  partDigest?: string,
) {
  if (signal.aborted || bytes.byteLength > cacheLimit) return;
  // Use the verified bytes so warm reads avoid the transport decompression
  // and storage is independent of the gateway's response headers and stream.
  await cache.put(key, new Response(bytes, {
    headers: {
      ETag: tag, "Content-Length": String(bytes.byteLength),
      ...(partDigest ? { "X-Content-SHA256": partDigest } : {}),
    },
  }));
  if (signal.aborted) {
    await cache.delete(key);
    return;
  }
  const old = (await accountEntries(cache, accountId)).filter((entry) => entry.url !== key);
  const part = (url: string) => new URL(url).searchParams.has("part");
  const originalLimit = part(key) ? 2 : 1;
  let originalsKept = 0;
  let remaining = cacheLimit - bytes.byteLength;
  let entriesKept = 1;
  for (const entry of old.reverse()) {
    const size = Number((await cache.match(entry))?.headers.get("Content-Length"));
    const isOriginal = !part(entry.url);
    if (!size || size > remaining || entriesKept >= 24 || isOriginal && originalsKept >= originalLimit) {
      await cache.delete(entry);
    } else {
      remaining -= size;
      entriesKept++;
      if (isOriginal) originalsKept++;
    }
  }
}

export async function clearPrototypeCache(accountId: string) {
  if (!hostedStudio || !("caches" in window)) return;
  const cache = await caches.open(prototypeCacheName).catch(() => undefined);
  if (cache) await accountEntries(cache, accountId).then((entries) =>
    Promise.all(entries.map((entry) => cache.delete(entry, { ignoreVary: true }))),
  ).catch(() => {});
}
