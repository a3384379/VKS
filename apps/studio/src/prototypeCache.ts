export const hostedStudio =
  typeof document !== "undefined" &&
  document.querySelector('meta[name="vks-hosted-studio"]') !== null;

export const prototypeCacheName = "vks-private-prototype-v1";

export function prototypeCacheKey(accountId: string) {
  return location.origin + "/__vks_private_prototype?account=" + encodeURIComponent(accountId);
}

export async function clearPrototypeCache(accountId: string) {
  if (!hostedStudio || !("caches" in window)) return;
  const cache = await caches.open(prototypeCacheName).catch(() => undefined);
  await cache?.delete(prototypeCacheKey(accountId), { ignoreVary: true }).catch(() => {});
}
