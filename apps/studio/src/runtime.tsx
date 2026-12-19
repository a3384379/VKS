import { useEffect, useRef, useState } from "react";
import { ApiError, apiResponse } from "../../web/src/api";
import runtimeShell from "../../runtime/index.html?raw";
import markerBridge from "../../runtime/knowledgeMarkers.js?raw";
import runtimeBridge from "../../runtime/bridge.js?raw";
import { hostedStudio, prototypeCacheKey, prototypeCacheName, storePrototype } from "./prototypeCache";
import type { Target } from "../../../packages/assistant-runtime/src/controlMarkers";
export { isTarget, type Target } from "../../../packages/assistant-runtime/src/controlMarkers";
export type RuntimeEvent = {
  type: string;
  payload: unknown;
  runtime_instance_id: string;
  sequence: number;
  request_id: string;
  protocol_version: number;
};
export type PrototypePosition = Pick<Target, "route" | "frame_path" | "state">;
export type RevealResult = {
  ok: boolean;
  message: string;
  navigation_level?: "page" | "control" | "state";
  route?: string;
  frame_path?: string[];
  target?: Target;
  observed_state?: string;
  state_verified: boolean;
};
export function samePage(
  a: Pick<Target, "route" | "frame_path">,
  b: Pick<Target, "route" | "frame_path">,
) {
  return a.route === b.route && JSON.stringify(a.frame_path) === JSON.stringify(b.frame_path);
}
export type RuntimeHandle = {
  instanceId: string;
  send: (type: string, payload?: unknown) => string;
};
export type RuntimeStorageScope = {
  accountId: string;
  projectId: string;
  packageId: string;
};
export type DocumentLocation = {
  path?: string;
  document_anchor?: string;
  articleId?: string;
  anchor?: string;
  selector?: string;
  heading?: string;
  heading_level?: number;
  heading_ordinal?: number;
};

function prototypeFrameUrl(instance: string) {
  const config = JSON.stringify({
    mode: "prototype",
    host: location.origin,
    instance,
  }).replaceAll("<", "\\u003c");
  const policy =
    "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob: data:; style-src 'unsafe-inline' blob: data:; img-src blob: data:; font-src blob: data:; media-src blob: data:; frame-src blob: data: about:; worker-src blob:; connect-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none'";
  const html = runtimeShell
    .replace("<head>", `<head><meta http-equiv="Content-Security-Policy" content="${policy}">`)
    .replace("<!--RUNTIME_CONFIG-->", `<script id="vks-runtime-config" type="application/json">${config}</script>`)
    .replace('<script src="/bridge.js"></script>', () =>
      "<script>" + (markerBridge + "\n" + runtimeBridge).replace(/<\/script/gi, "<\\/script") + "</script>",
    );
  return "data:text/html;charset=utf-8," + encodeURIComponent(html);
}

type MaterialStatus = (message: string) => void;
type PortalPart = "shell" | "resources" | "packet" | "entry";

async function verifiedMaterial(
  url: string, digest: string, signal: AbortSignal, compressed = false,
  accountId?: string, priority?: RequestPriority, readCache = true, status?: MaterialStatus,
  part?: PortalPart, onSplit?: () => void,
) {
  const idle = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const refreshTimeout = () => {
    clearTimeout(timer);
    timer = setTimeout(() => idle.abort(new Error("原型资料读取超时，请重试")), 60000);
  };
  const cache = accountId && "caches" in window
    ? await caches.open(prototypeCacheName).catch(() => undefined)
    : undefined;
  const variant = part === "shell" || !part ? part
    : part + ":" + new URL(url, location.origin).searchParams.get(part === "entry" ? "entry_route" : "resource_ids");
  const key = accountId ? prototypeCacheKey(accountId, digest, variant) : "";
  const tag = 'W/"' + digest + '"';
  let cachedKey = key;
  let candidate = readCache ? await cache?.match(key).catch(() => undefined) : undefined;
  if (readCache && cache && accountId && !candidate && !part) {
    cachedKey = prototypeCacheKey(accountId);
    candidate = await cache.match(cachedKey, { ignoreVary: true }).catch(() => undefined);
  }
  const cached = candidate?.headers.get("etag") === tag ? candidate : undefined;
  refreshTimeout();
  const network = await apiResponse(url, {
    signal: AbortSignal.any([signal, idle.signal]),
    redirect: "error",
    cache: "no-store",
    priority,
    ...(compressed ? { headers: {
      "X-VKS-Prototype-Cache": "revalidate",
      ...(part !== "packet" && part !== "entry" && typeof DecompressionStream === "function"
        ? { "X-VKS-Prototype-Encoding": "gzip" } : {}),
      ...(cached ? { "If-None-Match": tag } : {}),
    } } : {}),
  }, { acceptNotModified: !!cached }).catch((error) => {
    clearTimeout(timer);
    throw idle.signal.aborted && !signal.aborted ? idle.signal.reason : error;
  });
  const response = network.status === 304 && cached ? cached : network;
  const save = network.status === 200 &&
    network.headers.get("x-vks-prototype-cache") === "revalidate" &&
    network.headers.get("etag") === tag;
  const gzip = response.headers.get("X-VKS-Prototype-Encoding") === "gzip";
  // Fetch exposes decoded chunks, but Content-Length is the wire size.
  const total = response.headers.has("content-encoding") ? 0 : Number(response.headers.get("content-length")) || 0;
  let received = 0, lastUpdate = 0;
  const measured = response.body?.pipeThrough(new TransformStream<Uint8Array<ArrayBuffer>, Uint8Array<ArrayBuffer>>({
    transform(chunk, output) {
      refreshTimeout();
      received += chunk.byteLength;
      const now = performance.now();
      if (now - lastUpdate >= 120) {
        lastUpdate = now;
        const amount = `${(received / 1048576).toFixed(1)} MiB`;
        status?.(network.status === 304 ? "正在读取原型缓存…" :
          `正在下载原型 · ${amount}${total ? ` / ${(total / 1048576).toFixed(1)} MiB` : ""}`);
      }
      output.enqueue(chunk);
    },
  }));
  const stream = gzip && measured ? measured.pipeThrough(new DecompressionStream("gzip")) : measured;
  let bytes: ArrayBuffer;
  const partDigest = part && network.headers.get("X-Content-SHA256");
  try {
    if (part && network.status === 304 &&
      partDigest !== response.headers.get("X-Content-SHA256"))
      throw new Error("原型分段缓存与当前版本不一致");
    if ((partDigest || part && part !== "shell") &&
      (!partDigest || !/^[a-f0-9]{64}$/.test(partDigest) || response.headers.get("etag") !== tag))
      throw new Error("原型分段与当前版本不一致");
    bytes = await (stream ? new Response(stream) : response).arrayBuffer();
    clearTimeout(timer);
    status?.("正在校验原型资料…");
    const hash = Array.from(
      new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
      (byte) => byte.toString(16).padStart(2, "0"),
    ).join("");
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    if (hash !== (partDigest || digest)) throw new Error("资料摘要校验失败");
    if ((part === "shell" || part === "entry") && partDigest) onSplit?.();
  } catch (error) {
    if (!signal.aborted && network.status === 304 && cache) {
      await cache.delete(cachedKey, { ignoreVary: true }).catch(() => {});
      return verifiedMaterial(url, digest, signal, compressed, accountId, priority, false, status, part, onSplit);
    }
    throw idle.signal.aborted && !signal.aborted ? idle.signal.reason : error;
  } finally {
    clearTimeout(timer);
  }
  const upgradeCache = cachedKey !== key && network.status === 304;
  if (accountId && cache && (save || upgradeCache)) {
    void storePrototype(cache, accountId, key, tag, bytes, signal, partDigest || undefined)
      .then(() => {
        if (upgradeCache && !signal.aborted)
          return cache.delete(cachedKey, { ignoreVary: true });
      })
      .catch(() => {});
  }
  return bytes;
}

// One current prototype per authenticated catalog scope. A copy is transferred
// to the isolated frame so it cannot detach the prefetched bytes.
export class PrototypeMaterial {
  private controller = new AbortController();
  private pending?: Promise<ArrayBuffer>;
  private status = "正在下载原型…";
  private listeners = new Set<MaterialStatus>();
  private split = false;
  private entry = false;
  constructor(
    private url: string, private digest: string, private accountId?: string, private splitSupported = false, private shellFirst = false,
  ) {}
  get isSplit() { return this.split; }
  get isEntry() { return this.entry; }
  private partUrl(part: PortalPart, ids?: number[]) {
    return this.url + (this.url.includes("?") ? "&" : "?") + "portal=" + part +
      (ids ? "&resource_ids=" + ids.join(",") : "");
  }
  load(priority?: RequestPriority, initialRoute?: string) {
    const update = (status: string) => {
      this.status = status;
      for (const listener of this.listeners) listener(status);
    };
    const loadShell = () => verifiedMaterial(this.partUrl("shell"), this.digest, this.controller.signal,
      !!this.accountId, this.accountId, priority, true, update, "shell", () => { this.split = true; });
    const loadEntry = (route: string) => verifiedMaterial(
      this.partUrl("entry") + "&entry_route=" + encodeURIComponent(route) + (this.accountId ? "&wire_br=true" : ""),
      this.digest, this.controller.signal, !!this.accountId, this.accountId, priority, true, update,
      "entry", () => { this.split = this.entry = true; },
    ).catch((error) => {
      if (this.controller.signal.aborted || error instanceof ApiError && ![404, 422].includes(error.status)) throw error;
      return loadShell();
    });
    return (this.pending ??= (this.splitSupported
      // Preview targets can belong to older packages without entry packets.
      // The shell endpoint serves either a split shell or the verified original.
      ? initialRoute && !this.shellFirst ? loadEntry(initialRoute) : loadShell()
      : verifiedMaterial(this.url, this.digest, this.controller.signal, !!this.accountId,
        this.accountId, priority, true, update))
      .catch((error) => {
        this.pending = undefined;
        throw error;
      }));
  }
  async readParts(ids: number[], signal: AbortSignal, status: MaterialStatus) {
    const scope = AbortSignal.any([signal, this.controller.signal]);
    const sorted = [...ids].sort((a, b) => a - b);
    const read = (part: "packet" | "resources") => verifiedMaterial(
      this.partUrl(part, sorted) + (part === "packet" && this.accountId ? "&wire_br=true" : ""), this.digest,
      scope, !!this.accountId, this.accountId, undefined, true, status, part,
    );
    try {
      return { bytes: await read("packet"), packet: true };
    } catch (error) {
      if (scope.aborted || error instanceof ApiError && ![404, 422].includes(error.status)) throw error;
      return { bytes: await read("resources"), packet: false };
    }
  }
  watch(listener: MaterialStatus) {
    this.listeners.add(listener);
    listener(this.status);
    return () => { this.listeners.delete(listener); };
  }
  dispose() {
    this.controller.abort();
    this.pending = undefined;
  }
}

export function OriginalRuntime({
  url,
  digest,
  kind,
  storageScope,
  networkOrigins = [],
  prefetchedMaterial,
  initialRoute,
  inventoryOnly = false,
  previewOnly = false,
  onEvent,
  onFailure,
  onStatus,
  handle,
}: {
  url: string;
  digest: string;
  kind: string;
  storageScope: RuntimeStorageScope;
  networkOrigins?: string[];
  prefetchedMaterial?: PrototypeMaterial;
  initialRoute?: string;
  inventoryOnly?: boolean;
  previewOnly?: boolean;
  onEvent: (e: RuntimeEvent) => void;
  onFailure?: (message: string) => void;
  onStatus?: MaterialStatus;
  handle: { current: RuntimeHandle | null };
}) {
  const iframe = useRef<HTMLIFrameElement>(null),
    eventRef = useRef(onEvent),
    failureRef = useRef(onFailure),
    materialRef = useRef(prefetchedMaterial),
    routeRef = useRef(initialRoute);
  eventRef.current = onEvent;
  failureRef.current = onFailure;
  materialRef.current = prefetchedMaterial;
  routeRef.current = initialRoute;
  const [identity] = useState(() => crypto.randomUUID());
  const [status, setStatus] = useState("正在读取原始资料…");
  const statusRef = useRef(onStatus);
  statusRef.current = onStatus;
  useEffect(() => { statusRef.current?.(status); }, [status]);
  const configuredPort = document.querySelector<HTMLMetaElement>(
    'meta[name="vks-runtime-port"]',
  )?.content;
  const runtimePort = configuredPort || import.meta.env.VITE_RUNTIME_PORT || 5195;
  const networkKey = JSON.stringify(kind === "prototype" ? [] : networkOrigins);
  useEffect(() => {
    if (hostedStudio && kind !== "prototype") {
      const message = "远程站点可使用标准文档视图。原样文档请在 Mac 的 Studio 中打开。";
      setStatus(message);
      failureRef.current?.(message);
      return;
    }
    const controller = new AbortController();
    const opaquePrototype = (hostedStudio || previewOnly) && kind === "prototype";
    const instance = opaquePrototype ? crypto.randomUUID() : identity;
    let port: MessagePort | null = null,
      disposed = false,
      transferred = false,
      lastSequence = 0,
      navigationRequest = "",
      origin = opaquePrototype ? "null" : "";
    setStatus("正在读取原始资料…");
    if (iframe.current) {
      iframe.current.removeAttribute("allow");
      iframe.current.src = "about:blank";
    }
    let runtimeTimer: ReturnType<typeof setTimeout> | undefined;
    let opened = false;
    let readingParts = 0;
    let runtimeFailed = false;
    const closePortalResources = () => port?.postMessage({
      protocol_version: 1, runtime_instance_id: instance, type: "portal.resources.closed",
    });
    const failed = (error: unknown) => {
      if (disposed) return;
      clearTimeout(runtimeTimer);
      if (runtimeFailed) return;
      runtimeFailed = true;
      closePortalResources();
      const message = error instanceof Error ? error.message : String(error);
      setStatus(message);
      failureRef.current?.(message);
    };
    // Refreshing a document or binding may replace the prefetch cache.
    // The mounted frame follows the authorized material's URL and digest.
    const material = materialRef.current;
    const progress = (message: string) => { if (!disposed && !runtimeFailed && kind === "prototype") setStatus(message); };
    const unwatch = material?.watch(progress);
    const bytes = material?.load(undefined, routeRef.current)
      ?? verifiedMaterial(url, digest, controller.signal, opaquePrototype, undefined, undefined, true, kind === "prototype" ? progress : undefined);
    if (kind === "prototype")
      runtimeTimer = setTimeout(() => failed(new Error("原型运行环境启动超时，请重试")), 20000);
    void bytes.catch(failed);
    const send = (type: string, payload: unknown = {}) => {
      const request = crypto.randomUUID();
      if (type === "target.reveal" || type === "document.reveal")
        navigationRequest = request;
      if (type === "target.cancel" || type === "document.cancel") navigationRequest = "";
      port?.postMessage({
        protocol_version: 1,
        runtime_instance_id: instance,
        epoch: 1,
        request_id: request,
        type,
        payload,
      });
      return request;
    };
    const listener = (e: MessageEvent) => {
      if (
        e.source !== iframe.current?.contentWindow ||
        e.origin !== origin ||
        e.data?.type !== "vks.runtime.ready" ||
        e.data?.instance !== instance ||
        (opaquePrototype && e.ports.length !== 1) ||
        port
      )
        return;
      const channel = opaquePrototype ? null : new MessageChannel();
      const peer = channel ? channel.port1 : e.ports[0];
      port = peer;
      port.onmessage = async ({ data }) => {
        if (
          disposed ||
          runtimeFailed ||
          data?.protocol_version !== 1 ||
          data?.runtime_instance_id !== instance ||
          !Number.isSafeInteger(data.sequence) ||
          data.sequence <= lastSequence
        )
          return;
        lastSequence = data.sequence;
        if (data.type === "runtime.ready" && !transferred) {
          clearTimeout(runtimeTimer);
          transferred = true;
          try {
            const verified = await bytes;
            if (disposed || runtimeFailed) return;
            const raw = material ? verified.slice(0) : verified;
            if (kind === "prototype") setStatus("正在初始化原型画面…");
            if (kind === "prototype")
              runtimeTimer = setTimeout(() => failed(new Error("原型画面初始化超时，请重试")), 25000);
            port?.postMessage(
              {
                protocol_version: 1,
                runtime_instance_id: instance,
                type: "material.load",
                payload: {
                  bytes: raw, portalSplit: material?.isSplit, portalEntry: material?.isEntry, portalStart: routeRef.current,
                },
              },
              [raw],
            );
          } catch {
            // The verified material request reports failures itself.
          }
        }
        if (data.type === "portal.resources" && material?.isSplit) {
          const ids: unknown = data.payload?.ids;
          if (typeof data.request_id !== "string" || data.request_id.length > 80) return;
          const reply = (bytes?: ArrayBuffer, packet = false, error?: string) => {
            if (!disposed && !runtimeFailed) port?.postMessage({
              protocol_version: 1,
              runtime_instance_id: instance,
              type: "portal.resources.result",
              request_id: data.request_id,
              payload: bytes ? { bytes, packet } : { error },
            }, bytes ? [bytes] : []);
          };
          if (!Array.isArray(ids) || ids.length < 1 || ids.length > 64 ||
            ids.some((id) => !Number.isSafeInteger(id) || id < 0 || id > 99999) ||
            new Set(ids).size !== ids.length) {
            reply(undefined, false, "原型资源请求无效");
            return;
          }
          if (readingParts >= 8) {
            reply(undefined, false, "原型资源读取繁忙，请重试");
            return;
          }
          readingParts++;
          if (!opened) clearTimeout(runtimeTimer);
          try {
            const { bytes, packet } = await material.readParts(ids, controller.signal, (message) => { if (!opened) progress(message); });
            reply(hostedStudio ? bytes.slice(0) : bytes, packet);
          } catch (error) {
            reply();
            if (!opened) failed(error);
          } finally {
            readingParts--;
            if (!opened && !disposed && !runtimeFailed && readingParts === 0) {
              setStatus("正在初始化原型画面…");
              runtimeTimer = setTimeout(() => failed(new Error("原型画面初始化超时，请重试")), 25000);
            }
          }
          return;
        }
        if (data.type === "context.changed" && material?.isSplit && !data.payload?.module) return;
        if (kind === "prototype" ? data.type === "context.changed" : data.type === "material.loaded") {
          opened = true;
          clearTimeout(runtimeTimer);
          setStatus("");
        }
        if (
          data.type !== "command.result" ||
          data.request_id === navigationRequest
        ) {
          if (data.type === "context.menu" && iframe.current) {
            const rect = iframe.current.getBoundingClientRect();
            const p = data.payload;
            if (
              !Number.isFinite(p?.x) ||
              !Number.isFinite(p?.y) ||
              p.x < 0 ||
              p.x > 1 ||
              p.y < 0 ||
              p.y > 1
            )
              return;
            data = {
              ...data,
              payload: {
                ...p,
                x: rect.left + p.x * rect.width,
                y: rect.top + p.y * rect.height,
              },
            };
          }
          eventRef.current(data);
        }
      };
      port.start();
      handle.current = { instanceId: instance, send };
      if (channel) {
        iframe.current?.contentWindow?.postMessage(
          { type: "vks.connect", instance },
          origin,
          [channel.port2],
        );
      }
    };
    window.addEventListener("message", listener);
    // The server accepts registration only from the configured Studio origin.
    // Material bytes and platform credentials never enter this request.
    if (opaquePrototype) {
      if (iframe.current) iframe.current.src = prototypeFrameUrl(instance);
    } else void fetch(`http://localhost:${runtimePort}/register`, {
      method: "POST",
      mode: "cors",
      credentials: "omit",
      redirect: "error",
      signal: controller.signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mode: kind === "prototype" ? "prototype" : "document",
        digest,
        storageScope,
        networkOrigins: JSON.parse(networkKey),
      }),
    })
      .then(async (response) => {
        const registration = await response.json();
        if (!response.ok)
          throw new Error(registration.error || "无法登记原始资料运行环境");
        const expected = new URL(registration.origin);
        if (
          expected.protocol !== "http:" ||
          !/^vks-[a-f0-9]{48}\.localhost$/.test(expected.hostname) ||
          expected.port !== String(runtimePort) ||
          typeof registration.registration !== "string"
        )
          throw new Error("原始资料运行环境地址无效");
        if (disposed) return;
        origin = expected.origin;
        // A restored bookmark can request keyboard focus after login.
        // Restrict delegation to this registered interactive prototype origin.
        if (iframe.current && kind === "prototype" && !inventoryOnly && !previewOnly)
          iframe.current.allow = `focus-without-user-activation ${origin}`;
        iframe.current?.contentWindow?.location.replace(
          `${origin}/?registration=${encodeURIComponent(registration.registration)}&instance=${instance}`,
        );
      })
      .catch(failed);
    return () => {
      disposed = true;
      clearTimeout(runtimeTimer);
      unwatch?.();
      controller.abort();
      window.removeEventListener("message", listener);
      closePortalResources();
      port?.close();
      if (handle.current?.instanceId === instance) handle.current = null;
    };
  }, [
    url,
    digest,
    kind,
    previewOnly,
    storageScope.accountId,
    storageScope.projectId,
    storageScope.packageId,
    networkKey,
    runtimePort,
    identity,
    handle,
  ]);
  return (
    <div className="runtime-wrap">
      {status && (
        <div className="runtime-status" role="status">
          {status}
        </div>
      )}
      <iframe
        ref={iframe}
        title={
          inventoryOnly
            ? "预扫描原型"
            : previewOnly
              ? "只读原型预览"
              : kind === "prototype"
              ? "原 HTML 原型"
              : "原 HTML 手册"
        }
        tabIndex={inventoryOnly || previewOnly ? -1 : undefined}
        sandbox={
          "allow-scripts allow-same-origin" +
          (inventoryOnly || previewOnly ? "" : " allow-modals allow-downloads") +
          (kind === "prototype" ? "" : " allow-forms")
        }
      />
    </div>
  );
}
