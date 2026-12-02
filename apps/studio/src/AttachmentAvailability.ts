import { api, mutation } from "../../web/src/api";

const batchSize = 128;
type Check = {
  url: string;
  path: string;
  resolve: (available: boolean) => void;
};

export class AttachmentAvailability {
  private readonly checks = new Map<string, Promise<boolean>>();
  private readonly controller = new AbortController();
  private queue = new Map<string, Check[]>();

  check = (url: string): Promise<boolean> => {
    const cached = this.checks.get(url);
    if (cached) return cached;
    const address = new URL(url, location.origin);
    const path = address.searchParams.get("path");
    if (this.controller.signal.aborted || !path || path.length > 2048)
      return Promise.resolve(false);
    address.searchParams.delete("path");
    const endpoint = address.pathname + "/availability" + address.search;
    if (this.queue.size === 0) queueMicrotask(() => this.flush());
    const batch = this.queue.get(endpoint) || [];
    const result = new Promise<boolean>((resolve) =>
      batch.push({ url, path, resolve }),
    );
    this.queue.set(endpoint, batch);
    this.checks.set(url, result);
    if (this.checks.size > 4096)
      this.checks.delete(this.checks.keys().next().value!);
    return result;
  };

  private flush() {
    const queue = this.queue;
    this.queue = new Map();
    for (const [endpoint, checks] of queue) {
      for (let start = 0; start < checks.length; start += batchSize)
        void this.run(endpoint, checks.slice(start, start + batchSize));
    }
  }

  private async run(endpoint: string, checks: Check[]) {
    let available: Set<string> | undefined;
    try {
      if (this.controller.signal.aborted) return;
      const { paths } = await api<{ paths: string[] }>(endpoint, {
        ...mutation("POST", { paths: checks.map((check) => check.path) }),
        signal: this.controller.signal,
      });
      if (!this.controller.signal.aborted) available = new Set(paths);
    } catch {
      for (const check of checks) this.checks.delete(check.url);
    } finally {
      for (const check of checks)
        check.resolve(available?.has(check.path) ?? false);
    }
  }

  dispose() {
    this.controller.abort();
    this.checks.clear();
  }
}
