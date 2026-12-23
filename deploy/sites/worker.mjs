const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const ASSET = /^\/assets\/[A-Za-z0-9_.-]+$/;
const COLLECTOR_ARCHIVE = "/api/v2/collector-agent";
const API = /^\/api\/v(?:1|3)\/[A-Za-z0-9_./-]+$/;
const V4_DOCUMENT_REFERENCE = /^\/api\/v4\/projects\/[A-Za-z0-9_-]+\/document-references\/(?:query|check|comparison|rebuild|section-identity\/preview)$/;
const V4_KNOWLEDGE = new Map([
  ["GET", /^(?:autopilot|schema|views|evidence-packs\/[A-Za-z0-9_-]+|change-sets\/[A-Za-z0-9_-]+(?:\/contents\/[A-Za-z0-9_-]+)?|maintenance-rules|maintenance-issues|maintenance-runs(?:\/[A-Za-z0-9_-]+)?|assessments\/[A-Za-z0-9_-]+)$/],
  ["POST", /^(?:autopilot|properties|query|views|views\/[A-Za-z0-9_-]+\/(?:archive|query)|evidence-packs|change-sets|change-sets\/[A-Za-z0-9_-]+\/(?:apply|revert|cancel)|maintenance-runs|maintenance-rules\/[A-Za-z0-9_-]+\/disable|assessments)$/],
  ["PUT", /^(?:schema|maintenance-rules)$/],
]);
const KNOWLEDGE_PREFIX = /^\/api\/v4\/projects\/[A-Za-z0-9_-]+\/knowledge\/(.+)$/;
const V4_MAP = /^\/api\/v4\/projects\/[A-Za-z0-9_-]+\/map-(?:context|entities)$/;
const V5_PROJECT = /^\/api\/v5\/projects\/[A-Za-z0-9_-]+\/(.+)$/;
const V5_PROJECT_ROUTES = new Map([
  ["GET", /^(?:versioning\/context|history(?:\/(?:page|statistics))?|versions\/trash|commits\/[A-Za-z0-9_-]+(?:\/changes)?|comparisons\/[A-Za-z0-9_-]+|objects\/[A-Za-z0-9_.-]+\/history|documents(?:\/[A-Za-z0-9_-]+(?:\/(?:excerpt|attachments|links))?)?|prototypes(?:\/[A-Za-z0-9_-]+\/(?:content|files|file))?|search|vector-index|graphs(?:\/adoption|\/automatic(?:\/[A-Za-z0-9_-]+(?:\/findings|\/previews\/[A-Za-z0-9_-]+)?)?)?|exports(?:\/(?:context|readonly))?|storage\/summary|tasks)$/],
  ["POST", /^(?:versions(?:\/workspace|\/[A-Za-z0-9_-]+\/trash)?|exports(?:\/preview)?|graphs\/(?:adoption|automatic(?:\/[A-Za-z0-9_-]+\/(?:resolve|previews(?:\/save)?))?)|comparisons|restore-plans(?:\/[A-Za-z0-9_-]+\/apply)?|answer|vector-index|retention-plans(?:\/[A-Za-z0-9_-]+\/apply)?)$/],
  ["DELETE", /^exports\/[A-Za-z0-9_-]+$/],
  ["PUT", /^(?:versioning\/default|documents\/[A-Za-z0-9_-]+\/draft)$/],
]);
const V5_INTEGRATION_ROUTES = new Map([
  ["GET", /^(?:overview|catalog(?:\/tools\/[A-Za-z0-9_-]+)?|clients|requests(?:\/[A-Za-z0-9_-]+)?|sync-sessions(?:\/[A-Za-z0-9_-]+(?:\/document-revisions\/[A-Za-z0-9_-]+)?)?)$/],
  ["PATCH", /^(?:clients|requests)\/[A-Za-z0-9_-]+$/],
]);
const V5_GRAPH_EVOLUTION_ROUTES = new Map([
  ["GET", [
    /^(?:workspace|menus|schedule|runs|sources|proposals|issues|offline-replays)$/,
    /^(?:evidence-changes|facts|proposals|offline-replays)\/[A-Za-z0-9_-]+$/,
    /^(?:sources\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-]+|issues\/[A-Za-z0-9_-]+\/history|revisions\/[A-Za-z0-9_-]+\/(?:facts|offline-package))$/,
    /^runs\/[A-Za-z0-9_-]+(?:\/discoveries(?:\/targets\/[a-z0-9_-]+|\/[A-Za-z0-9_-]+\/[a-f0-9]{64}\/source)?)?$/,
  ]],
  ["POST", [
    /^(?:runs(?:\/preview)?|proposals|issues|offline-replays)$/,
    /^(?:proposals\/[A-Za-z0-9_-]+\/(?:apply|rebase)|revisions\/[A-Za-z0-9_-]+\/revert-preview|offline-replays\/[A-Za-z0-9_-]+\/retry)$/,
    /^runs\/[A-Za-z0-9_-]+\/(?:cancel|resume|discoveries\/(?:proposal|scenario|impact))$/,
  ]],
  ["PATCH", [/^(?:issues\/[A-Za-z0-9_-]+|runs\/[A-Za-z0-9_-]+\/discoveries\/decisions)$/]],
  ["PUT", [/^schedule$/]],
]);
const V5_INSTANCE_ROUTES = new Map([
  ["GET", /^\/api\/v5\/(?:storage\/summary|backups(?:\/schedule)?)$/],
  ["POST", /^\/api\/v5\/(?:storage\/(?:gc-plans(?:\/[A-Za-z0-9_-]+\/apply)?|gc\/sweep)|backups(?:\/[A-Za-z0-9_-]+\/restore-plans)?)$/],
  ["PUT", /^\/api\/v5\/backups\/schedule$/],
]);
const V5_PROTOTYPE_CONTENT = /^\/api\/v5\/projects\/[A-Za-z0-9_-]+\/prototypes\/[A-Za-z0-9_-]+\/content$/;
const PROTOTYPE_CONTENT = /^\/api\/v3\/projects\/[a-z0-9_-]+\/interactive\/packages\/[a-z0-9_-]+\/content$/i;
const UPLOAD_SESSION = /^\/api\/v1\/projects\/([a-z0-9_-]+)\/upload-sessions$/i;
export const siteMcpPath = "/mcp";
export const internalMcpPath = "/api/v3/site-mcp";
const directMcpPath = "/vks-mcp";
const STUDIO_REQUEST_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export const isPrototypeContent = (path) => PROTOTYPE_CONTENT.test(path) || V5_PROTOTYPE_CONTENT.test(path);

// Keep the bootstrap token exchange on the Mac. The hosted Studio uses
// the normal VKS account login and keeps the user's project permissions.
export function isStudioApi(path, method) {
  // During a rolling update the Mac may still expose the retired device endpoints.
  if (/^\/api\/v3\/(?:collector(?:-installer)?(?:\/|$)|projects\/[^/]+\/materials\/sync\/(?:pair-code|resident)\/?$)/.test(path))
    return false;
  const knowledge = path.match(KNOWLEDGE_PREFIX)?.[1];
  const v5 = path.match(V5_PROJECT)?.[1];
  const integration = v5?.match(/^integrations\/(.+)$/)?.[1];
  const graphEvolution = v5?.match(/^graph-evolution\/(.+)$/)?.[1];
  return (
    (API.test(path) || (path === COLLECTOR_ARCHIVE && (method === "GET" || method === "HEAD")) ||
      (method === "POST" && V4_DOCUMENT_REFERENCE.test(path)) ||
      (method === "GET" && V4_MAP.test(path)) || !!(knowledge && V4_KNOWLEDGE.get(method)?.test(knowledge)) ||
      !!(v5 && V5_PROJECT_ROUTES.get(method)?.test(v5)) ||
      !!(integration && V5_INTEGRATION_ROUTES.get(method)?.test(integration)) ||
      !!(graphEvolution && V5_GRAPH_EVOLUTION_ROUTES.get(method)?.some((route) => route.test(graphEvolution))) ||
      !!V5_INSTANCE_ROUTES.get(method)?.test(path)) &&
    !path.includes("//") &&
    path.replace(/\/$/, "") !== internalMcpPath &&
    (method !== "POST" || path.replace(/\/$/, "") !== "/api/v1/auth/session")
  );
}

export function isStudioAsset(path) {
  return path === "/" || path === "/studio-cache.js" || path === "/index.html" || path === "/diagram-frame.html" || ASSET.test(path);
}

function problem(status, code, message) {
  return Response.json(
    { error: { code, message } },
    { status, headers: { "Cache-Control": "no-store" } },
  );
}

function sessionCookie(header) {
  return header?.split(";").map((value) => value.trim()).find((value) =>
    value.startsWith("vks_session=")
  );
}

function localPreview(url, env) {
  return env.VKS_LOCAL_PREVIEW === "1" && url.origin === "http://127.0.0.1:5293";
}

function withSiteHeaders(response, path, api, knownAsset = false) {
  const headers = new Headers(response.headers);
  // Preserve only the VKS session, and bind it to the Site's HTTPS origin.
  const cookie = headers.get("Set-Cookie");
  headers.delete("Set-Cookie");
  if (api && cookie?.startsWith("vks_session=")) {
    const session = cookie.replace(/;\s*Domain=[^;]+/gi, "");
    headers.set("Set-Cookie", /;\s*Secure(?:;|$)/i.test(session) ? session : session + "; Secure");
  }
  headers.set("Cache-Control", (response.ok || response.status === 304) && knownAsset
    ? "private, max-age=31536000, immutable"
    : "no-store");
  if (ASSET.test(path)) headers.set("Access-Control-Allow-Origin", "*");
  if (api && response.status === 200 && isPrototypeContent(path) &&
      headers.get("Content-Type") === "application/vnd.vks.portal-br") {
    headers.set("Content-Type", "application/octet-stream");
    headers.set("Content-Encoding", "br");
    return new Response(response.body, { status: 200, headers, encodeBody: "manual" });
  }
  return new Response(response.status === 304 ? null : response.body, { status: response.status, headers });
}

async function withSiteUploadPath(response, project) {
  const envelope = await response.json().catch(() => null);
  const session = envelope?.data?.upload_session_id;
  if (typeof session !== "string" || !/^[a-z0-9_-]+$/i.test(session)) {
    return problem(502, "VKS_MAC_UPLOAD_SESSION_INVALID", "Mac 上的 Studio 未返回有效的上传会话，请重试");
  }
  // FastAPI builds an absolute URL using the Mac request origin. Rebuild the
  // PUT path from the authorized project and the issued session instead.
  envelope.data.upload_url = `/api/v1/projects/${project}/uploads/${session}`;
  const headers = new Headers(response.headers);
  for (const name of ["content-length", "content-encoding", "etag", "content-md5", "digest", "content-digest", "repr-digest"]) {
    headers.delete(name);
  }
  return Response.json(envelope, { status: response.status, headers });
}

const replayableCalls = new Set([
  "list_projects", "list_workspace_documents", "get_workspace_document", "list_business_graphs", "get_business_graph_gap",
  "inspect_business_graph", "get_business_graph_improvement_plan", "get_business_graph_authoring",
  "save_business_graph", // Studio checks the original request digest and resulting version.
]);

async function readRpc(stream) {
  const reader = stream.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > 8 * 1024 * 1024) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const body = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return body;
}

function canReplay(body) {
  try {
    const rpc = JSON.parse(new TextDecoder().decode(body));
    if (rpc.method !== "tools/call") {
      return ["initialize", "ping", "server/discover", "tools/list"].includes(rpc.method);
    }
    const {name, arguments: args} = rpc.params || {};
    if (replayableCalls.has(name)) return true;
    // Retry only operations with a durable server-side receipt, preserving the
    // original bytes (including sync metadata). Never manufacture a key here.
    if (!["string", "number"].includes(typeof rpc.id) || !args?.project_id || !args.analysis_set_id) return false;
    if (name === "save_workspace_document" || name === "save_workspace_snapshot") {
      const key = args.idempotency_key;
      return typeof key === "string" && /^[!-~](?:[ -~]*[!-~])?$/.test(key);
    }
    if (name === "reassess_business_graph_gaps") {
      return typeof args.operation_id === "string" &&
        /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(args.operation_id);
    }
    return false;
  } catch {
    return false;
  }
}

function outage(response) {
  if (![502, 503, 504, 520, 521, 522, 523, 524, 530].includes(response.status)) return false;
  return response.status === 530 || !STUDIO_REQUEST_ID.test(response.headers.get("x-request-id") || "") ||
    !/^application\/json(?:\s*;|$)/i.test(response.headers.get("content-type") || "");
}

async function forward(request, target, headers, body, backup, rpc) {
  const send = async (address) => {
    const response = await fetch(address, {
      method: request.method, headers, body, ...(body ? { duplex: "half" } : {}),
      redirect: "manual", signal: request.signal,
    });
    // Catch a broken response stream before committing the HTTP headers to the caller.
    if ((rpc === "site" || (rpc && backup)) && response.status === 200) {
      const bytes = await response.arrayBuffer();
      JSON.parse(new TextDecoder().decode(bytes));
      const clean = new Headers(response.headers);
      clean.delete("content-encoding");
      clean.delete("content-length");
      return new Response(bytes, { headers: clean });
    }
    return response;
  };
  try {
    const first = await send(target);
    if (!backup || !outage(first)) return first;
    await first.body?.cancel();
  } catch (error) {
    if (!backup || request.signal?.aborted) throw error;
  }
  if (request.signal?.aborted) throw request.signal.reason || new Error("Request aborted");
  return send(backup);
}

function tunnelFailure(rpc) {
  if (rpc?.method === "tools/call" && ["number", "string"].includes(typeof rpc.id)) {
    const read = replayableCalls.has(rpc.params?.name) && rpc.params.name !== "save_business_graph";
    const error = {
      code: "VKS_DEPENDENCY_UNAVAILABLE", request_id: crypto.randomUUID(), retryable: read,
      message: read ? "读取时隧道中断，请稍后重读。" : "隧道中断，写入结果未知。先回读工作区，核实操作可用原 operation_id 查询状态。",
      details: { failure_class: "tunnel_interrupted" },
    };
    console.warn("MCP tunnel interrupted", error.request_id,
      [...replayableCalls, "save_workspace_document", "save_workspace_snapshot", "reassess_business_graph_gaps"].includes(rpc.params?.name)
        ? rpc.params.name : "other");
    return Response.json({jsonrpc: "2.0", id: rpc.id, result: {
      isError: true, content: [{type: "text", text: JSON.stringify({error})}], structuredContent: {error},
    }}, {headers: {"cache-control": "no-store"}});
  }
  return problem(503, "VKS_MAC_OFFLINE", "Mac 上的 Studio 暂时不可用，请确认 Mac 和隧道正在运行");
}

async function upstream(request, env, url, api, mcp) {
  if (!env.VKS_MAC_GATEWAY || !env.VKS_SITES_GATEWAY_TOKEN) {
    return problem(503, "VKS_MAC_NOT_CONFIGURED", "Mac 上的 Studio 连接尚未配置");
  }
  let base;
  try {
    base = new URL(env.VKS_MAC_GATEWAY);
  } catch {
    return problem(503, "VKS_MAC_NOT_CONFIGURED", "Mac 网关地址无效");
  }
  if (base.protocol !== "https:" && !(localPreview(url, env) && base.protocol === "http:" && base.hostname === "127.0.0.1")) {
    return problem(503, "VKS_MAC_NOT_CONFIGURED", "Mac 网关需要 HTTPS 地址");
  }
  const target = new URL(mcp ? siteMcpPath : url.pathname + url.search, base);
  const headers = new Headers({
    "X-VKS-Sites-Gateway": env.VKS_SITES_GATEWAY_TOKEN,
    "X-VKS-Sites-Origin": url.origin,
  });
  const passthrough = mcp
    ? ["accept", "content-type", "mcp-protocol-version"]
    : ["accept", "content-type", "if-match", "if-none-match", "idempotency-key", "range", "x-csrf-token", "x-document-version", "x-vks-graph-window", "x-vks-model-access", "x-vks-prototype-cache", "x-vks-prototype-encoding"];
  for (const name of passthrough) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const cookie = api && sessionCookie(request.headers.get("cookie"));
  if (cookie) headers.set("Cookie", cookie);
  if (mcp === "site") {
    const email = request.headers.get("oai-authenticated-user-id") &&
      request.headers.get("oai-authenticated-user-email");
    if (email) headers.set("X-VKS-Site-Mcp-Email", email);
  }
  if (mcp === "direct") {
    const authorization = request.headers.get("authorization");
    if (authorization) headers.set("Authorization", authorization);
  }
  if (env.CF_ACCESS_CLIENT_ID && env.CF_ACCESS_CLIENT_SECRET) {
    headers.set("CF-Access-Client-Id", env.CF_ACCESS_CLIENT_ID);
    headers.set("CF-Access-Client-Secret", env.CF_ACCESS_CLIENT_SECRET);
  }
  let rpc;
  try {
    let body = request.body;
    if (mcp && body) {
      body = await readRpc(body);
      if (!body) return problem(413, "VKS_LIMIT_EXCEEDED", "MCP 请求超过 8 MiB，请分批提交图谱增量");
      try {
        const parsed = JSON.parse(new TextDecoder().decode(body));
        if (mcp === "site" && parsed.jsonrpc === "2.0") rpc = parsed;
      } catch { /* Studio validates malformed RPCs. */ }
    }
    let backup;
    if (env.VKS_MAC_GATEWAY_FALLBACK) {
      const secondary = new URL(env.VKS_MAC_GATEWAY_FALLBACK);
      if (secondary.protocol !== "https:" || secondary.username || secondary.password) {
        return problem(503, "VKS_MAC_NOT_CONFIGURED", "备用网关需要 HTTPS 地址");
      }
      let replay = request.method === "GET" || request.method === "HEAD";
      if (mcp && body) {
        replay = canReplay(body);
      }
      if (replay && secondary.origin !== target.origin) {
        backup = new URL(secondary.origin);
        backup.pathname = target.pathname;
        backup.search = target.search;
      }
    }
    const response = await forward(request, target, headers, body, backup, mcp);
    if (outage(response)) {
      await response.body?.cancel();
      return tunnelFailure(rpc);
    }
    if (response.status >= 300 && response.status < 400 && response.status !== 304) {
      await response.body?.cancel();
      return problem(503, "VKS_MAC_UNREACHABLE", "Mac 网关返回了重定向，请检查连接配置");
    }
    const project = request.method === "POST" && response.status === 201
      ? UPLOAD_SESSION.exec(url.pathname)?.[1]
      : undefined;
    const siteResponse = project ? await withSiteUploadPath(response, project) : response;
    return withSiteHeaders(siteResponse, url.pathname, api);
  } catch {
    return tunnelFailure(rpc);
  }
}

async function serveStudio(request, env, versionedAssets) {
  const url = new URL(request.url);
  const method = request.method;
  const reading = method === "GET" || method === "HEAD";
  const api = isStudioApi(url.pathname, method);
  if (url.pathname === siteMcpPath || url.pathname === directMcpPath) {
    if (method !== "POST") return new Response(null, { status: 405, headers: { Allow: "POST", "Cache-Control": "no-store" } });
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) {
      return problem(403, "VKS_SITE_ORIGIN_DENIED", "跨来源写请求被拒绝");
    }
    return upstream(request, env, url, false, url.pathname === siteMcpPath ? "site" : "direct");
  }
  if (!request.headers.get("oai-authenticated-user-id") && !localPreview(url, env)) {
    return problem(401, "VKS_SITE_SIGN_IN_REQUIRED", "请用站点所有者的 ChatGPT 账号登录");
  }
  if (api && (reading || WRITE_METHODS.has(method))) {
    if (!reading && request.headers.get("Origin") !== url.origin) {
      return problem(403, "VKS_SITE_ORIGIN_DENIED", "跨来源写请求被拒绝");
    }
    return upstream(request, env, url, true);
  }
  if (reading && isStudioAsset(url.pathname)) {
    if (env.ASSETS) {
      const response = await env.ASSETS.fetch(request);
      return withSiteHeaders(response, url.pathname, false, versionedAssets.has(url.pathname));
    }
    return upstream(request, env, url, false);
  }
  return problem(404, "VKS_SITE_NOT_FOUND", "未找到此页面或接口");
}

export function createStudioWorker(versionedAssets = []) {
  const assets = new Set(versionedAssets.filter((path) => ASSET.test(path)));
  return { fetch: (request, env) => serveStudio(request, env, assets) };
}

export default createStudioWorker();
