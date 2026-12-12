import {
  extractDefinitions,
  type ReferenceDefinition,
} from "./referenceDefinitions";

type Loader = (revision: string, signal: AbortSignal) => Promise<string>;
type Cache = { entries: Map<string, string>; size: number };

// The host replaces its loader when the authenticated document cache changes.
// Always call the loader first. A cached projection cannot authorize a read.
const caches = new WeakMap<Loader, Cache>();
const maxEntries = 64;
const maxChars = 1024 * 1024;

function remember(
  cache: Cache,
  key: string,
  definitions: ReferenceDefinition[],
) {
  // A substring in a definition can otherwise retain the entire source.
  const value = JSON.stringify(definitions);
  if (value.length > maxChars || cache.entries.has(key)) return;
  cache.entries.set(key, value);
  cache.size += value.length;
  while (cache.entries.size > maxEntries || cache.size > maxChars) {
    const oldest = cache.entries.keys().next().value!;
    cache.size -= cache.entries.get(oldest)!.length;
    cache.entries.delete(oldest);
  }
}

async function parseSources(sources: string[], signal: AbortSignal) {
  // A single worker handles the whole batch, including all cited chapters.
  if (
    typeof Worker !== "undefined" &&
    sources.reduce((n, source) => n + source.length, 0) >= 32768
  ) {
    let worker: Worker | undefined;
    let cancel: (() => void) | undefined;
    try {
      worker = new Worker(
        new URL("./referenceDefinitions.worker.ts", import.meta.url),
        { type: "module" },
      );
      const task = worker;
      return await new Promise<ReferenceDefinition[][]>((resolve, reject) => {
        cancel = () => reject(signal.reason);
        signal.addEventListener("abort", cancel, { once: true });
        task.onmessage = ({ data }) => resolve(data);
        task.onerror = task.onmessageerror = () => reject();
        task.postMessage(sources);
      });
    } catch {
      // Keep the same parser available where a worker is blocked or fails.
      if (signal.aborted) return [];
    } finally {
      if (cancel) signal.removeEventListener("abort", cancel);
      worker?.terminate();
    }
  }
  return sources.map(extractDefinitions);
}

export async function loadReferenceDefinitions(
  load: Loader,
  scope: string,
  revisions: string[],
  signal: AbortSignal,
) {
  const cache = caches.get(load) ?? {
    entries: new Map<string, string>(),
    size: 0,
  };
  caches.set(load, cache);
  const sources = await Promise.all(
    [...new Set(revisions)].map(async (id) => {
      try {
        return { id, source: await load(id, signal) };
      } catch {
        return undefined;
      }
    }),
  );
  const result = new Map<string, ReferenceDefinition[]>();
  if (signal.aborted) return result;
  const pending = [];
  for (const item of sources) {
    // Both CommonMark definitions and GFM footnotes require a literal ]:.
    // Numeric citations alone cannot rule out a genuine [1]: link target.
    if (!item || !item.source.includes("]:")) continue;
    const key = JSON.stringify([scope, item.id]);
    const cached = cache.entries.get(key);
    if (cached !== undefined) {
      cache.entries.delete(key);
      cache.entries.set(key, cached);
      result.set(item.id, JSON.parse(cached));
    } else {
      result.set(item.id, []); // Preserve source order across hits and misses.
      pending.push({ ...item, key });
    }
  }
  if (pending.length) {
    const groups = await parseSources(
      pending.map((item) => item.source),
      signal,
    );
    if (signal.aborted) return new Map<string, ReferenceDefinition[]>();
    pending.forEach(({ id, key }, index) => {
      remember(cache, key, groups[index]);
      result.set(id, groups[index]);
    });
  }
  return result;
}
