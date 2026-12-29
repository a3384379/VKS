import assert from "node:assert/strict";
import { brotliCompressSync, brotliDecompressSync, gzipSync } from "node:zlib";
import { test } from "node:test";
import worker, { createStudioWorker, isStudioApi, singleRpcType, spacedRpcType } from "./worker.mjs";

const site = "https://studio.chatgpt.site";
const user = { "oai-authenticated-user-id": "site-owner" };

test("negotiates lossless MCP transport only with the Mac, and accepts older gateways", async context => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const plain = Buffer.from('{"jsonrpc":"2.0","id":9007199254740993,"result":{"data":"' + "甲乙🚗".repeat(2048) + '"}}');
  const body = JSON.stringify({ jsonrpc: "2.0", id: 12, method: "tools/list" });
  const request = path => new Request(site + path, {
    method: "POST", headers: { ...user, "X-VKS-MCP-Encoding": "forged" }, body,
  });
  let packed = true;
  context.mock.method(globalThis, "fetch", async (_, options) => {
    if (options.headers.has("x-vks-mcp-encoding") && packed) {
      assert.equal(options.headers.get("x-vks-mcp-encoding"), "gzip");
      return new Response(gzipSync(plain), { headers: {
        "content-type": "application/vnd.vks.mcp-gzip", "x-vks-mcp-size": String(plain.length),
      } });
    }
    return new Response(plain, { headers: { "content-type": "application/json" } });
  });
  for (const path of ["/mcp", "/vks-mcp", "/mcp"]) {
    const response = await worker.fetch(request(path), env);
    assert.equal(response.headers.get("content-type"), "application/json");
    assert.equal(response.headers.get("x-vks-mcp-size"), null);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), plain);
    if (path === "/vks-mcp") packed = false;
  }
  assert.deepEqual(globalThis.fetch.mock.calls.map(c => c.arguments[1].headers.get("x-vks-mcp-encoding")),
    ["gzip", null, "gzip"]);
});

test("truncated, wrongly sized and invalid compressed replies only fail over for safe calls", async context => {
  const env = { VKS_MAC_GATEWAY: "https://one.example", VKS_MAC_GATEWAY_FALLBACK: "https://two.example",
    VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const success = JSON.stringify({ jsonrpc: "2.0", id: 3, result: { value: true } });
  const complete = gzipSync(success);
  let broken;
  let calls;
  context.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push([url.hostname, Buffer.from(options.body).toString()]);
    if (url.hostname === "two.example") return new Response(success);
    return new Response(broken[0], { headers: {
      "content-type": "application/vnd.vks.mcp-gzip", "x-vks-mcp-size": String(broken[1]),
    } });
  });
  for (broken of [[complete.slice(0, -5), success.length], [complete, success.length + 1],
    [complete, success.length - 1], [complete, 2 ** 30], [gzipSync("{"), 1]]) {
    for (const name of ["list_business_graphs", "submit_business_graph_gap_evidence"]) {
      calls = [];
      const body = JSON.stringify({ jsonrpc: "2.0", id: 3, method: "tools/call", params: { name } });
      const response = await worker.fetch(new Request(site + "/mcp", { method: "POST", headers: user, body }), env);
      if (name === "list_business_graphs") {
        assert.equal(await response.text(), success);
        assert.deepEqual(calls, [["one.example", body], ["two.example", body]]);
      } else {
        assert.equal((await response.json()).result.isError, true);
        assert.deepEqual(calls, [["one.example", body]]);
      }
    }
  }
});

test("passes precompressed prototype entry bytes to the browser as Brotli", async (context) => {
  const plain = Buffer.from("prototype entry fixture");
  const packed = brotliCompressSync(plain);
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  context.mock.method(globalThis, "fetch", async () => new Response(packed, {
    headers: { "Content-Type": "application/vnd.vks.portal-br", "X-Content-SHA256": "fixture-digest" },
  }));
  const response = await worker.fetch(new Request(
    site + "/api/v3/projects/fixture/interactive/packages/portal/content?portal=entry&wire_br=true",
    { headers: user },
  ), env);
  assert.equal(response.headers.get("Content-Encoding"), "br");
  assert.equal(response.headers.get("X-Content-SHA256"), "fixture-digest");
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.deepEqual(brotliDecompressSync(Buffer.from(await response.arrayBuffer())), plain);
});

test("requires Site identity even when local preview is configured", async () => {
  const result = await worker.fetch(new Request(site + "/api/v1/projects"), {
    VKS_LOCAL_PREVIEW: "1",
  });
  assert.equal(result.status, 401);
});

test("blocks cross-origin writes and remote bootstrap", async () => {
  const crossOrigin = await worker.fetch(new Request(site + "/api/v1/projects", {
    method: "POST", headers: { ...user, Origin: "https://other.example" },
  }), {});
  assert.equal(crossOrigin.status, 403);
  const bootstrap = await worker.fetch(new Request(site + "/api/v1/auth/session/", {
    method: "POST", headers: { ...user, Origin: site },
  }), {});
  assert.equal(bootstrap.status, 404);
});

test("proxies graph automatic evolution with authenticated Site identity", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const endpoint = "/api/v5/projects/project-fixture/graphs/automatic";
  const forwarded = [];
  context.mock.method(globalThis, "fetch", async (url, { method, headers }) => {
    forwarded.push([url.pathname + url.search, method, headers.get("x-csrf-token"), headers.get("idempotency-key")]);
    return Response.json({ data: { state: "queued" } });
  });
  const browser = { ...user, Origin: site, "X-CSRF-Token": "csrf", "Idempotency-Key": "request-key" };
  const request = (method, route, headers = browser) => worker.fetch(new Request(site + route, {
    method, headers, ...(method === "POST" ? { body: "{}" } : {}),
  }), env);
  const routes = [["POST", endpoint], ["GET", endpoint + "?analysis_set_id=draft"],
    ["GET", endpoint + "/run"], ["POST", endpoint + "/run/resolve"],
    ["GET", endpoint + "/run/findings"], ["POST", endpoint + "/run/previews"],
    ["GET", endpoint + "/run/previews/proposal"], ["POST", endpoint + "/run/previews/save"]];
  for (const [method, route] of routes) {
    const response = await request(method, route);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(forwarded.at(-1), [route, method, "csrf", "request-key"]);
  }
  assert.equal((await request("GET", endpoint, {})).status, 401);
  assert.equal((await request("POST", endpoint, { ...browser, Origin: "https://outside.example" })).status, 403);
  assert.equal((await request("POST", endpoint + "/run")).status, 404);
  assert.equal((await request("GET", endpoint + "/run/resolve")).status, 404);
  assert.equal((await request("POST", endpoint + "/run/findings")).status, 404);
  assert.equal(forwarded.length, routes.length);
});

test("proxies only the registered v4 routes with Site identity and same-origin writes", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const project = "/api/v4/projects/project-fixture";
  const references = project + "/document-references/";
  const forwarded = [];
  context.mock.method(globalThis, "fetch", async (url, { method, headers }) => {
    forwarded.push({ path: url.pathname + url.search, method, headers });
    return Response.json({ data: {} });
  });
  const browser = {
    ...user, Origin: site, Cookie: "unrelated=discard; vks_session=browser",
    "X-CSRF-Token": "fixture-csrf", "If-Match": '"4"', "Idempotency-Key": "fixture-rebuild",
    Authorization: "Bearer discard-browser-bearer",
  };
  const call = (path, method, headers = browser) => worker.fetch(new Request(site + path, {
    method, headers, ...(method === "POST" ? { body: "{}" } : {}),
  }), env);
  const routes = [
    ...["query", "check", "comparison", "rebuild", "section-identity/preview"]
      .map((endpoint) => [references + endpoint, "POST"]),
    [project + "/map-context?release_id=current", "GET"],
    [project + "/map-entities?q=chapter", "GET"],
    [project + "/knowledge/autopilot?analysis_set_id=abc", "GET"],
    [project + "/knowledge/autopilot?analysis_set_id=abc&compact=true&before=cursor", "GET"],
    [project + "/knowledge/autopilot?compact=true", "POST"],
    [project + "/knowledge/autopilot", "POST"],
    [project + "/knowledge/maintenance-rules?offset=30&limit=31", "GET"],
    [project + "/knowledge/change-sets", "POST"],
  ];
  for (const [path, method] of routes) {
    const response = await call(path, method);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("cache-control"), "no-store");
    const request = forwarded.at(-1);
    assert.equal(request.path, path);
    assert.equal(request.method, method);
    assert.equal(request.headers.get("cookie"), "vks_session=browser");
    assert.equal(request.headers.get("x-csrf-token"), "fixture-csrf");
    assert.equal(request.headers.get("if-match"), '"4"');
    assert.equal(request.headers.get("idempotency-key"), "fixture-rebuild");
    assert.equal(request.headers.get("authorization"), null);
  }
  assert.equal((await call(references + "query", "POST", { Origin: site })).status, 401);
  assert.equal((await call(references + "query", "POST", { ...browser, Origin: "https://other.example" })).status, 403);
  assert.equal((await call(references + "query", "GET")).status, 404);
  assert.equal((await call(project + "/map-context", "POST")).status, 404);
  assert.equal((await call(project + "/unknown", "GET")).status, 404);
  for (const method of ["GET", "HEAD", "POST"]) {
    assert.equal((await call("/api/v2/collector-agent", method)).status, 404);
  }
  assert.equal((await call("/api/v2/projects/project-fixture/source-syncs", "POST")).status, 404);
  assert.equal(forwarded.length, routes.length);
});

test("preserves Studio API failures and reports infrastructure outages separately", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const requestId = "be467084-d280-43ed-8f3d-d942a14fd40c";
  const modelError = {
    error: { code: "VKS_MODEL_NOT_CONFIGURED", message: "请在 AI 设置中保存并启用模型", retryable: false },
    meta: { request_id: requestId },
  };
  let upstream = () => Response.json(modelError, {
    status: 503, headers: { "X-Request-ID": requestId },
  });
  context.mock.method(globalThis, "fetch", async () => upstream());
  const explain = () => worker.fetch(new Request(site + "/api/v3/projects/vks/interactive/explain", {
    method: "POST", headers: { ...user, Origin: site }, body: "{}",
  }), env);
  const model = await explain();
  assert.equal(model.status, 503);
  assert.equal(model.headers.get("x-request-id"), requestId);
  assert.equal(model.headers.get("cache-control"), "no-store");
  assert.deepEqual(await model.json(), modelError);

  for (const status of [502, 503, 504, 530]) {
    upstream = () => new Response("tunnel failure", { status });
    const network = await explain();
    assert.equal(network.status, 503);
    assert.equal((await network.json()).error.code, "VKS_MAC_OFFLINE");
  }
  upstream = () => Response.json({ error: { message: "gateway failure" } }, { status: 502 });
  assert.equal((await (await explain()).json()).error.code, "VKS_MAC_OFFLINE");
});

test("keeps Site MCP identity, authorization and browser cookies on separate paths", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const headers = { Cookie: "vks_session=browser", "Content-Type": "application/json", "X-VKS-Site-Mcp-Email": "spoof@example.test" };
  const requests = [];
  context.mock.method(globalThis, "fetch", async (target, options) => {
    requests.push({ path: target.pathname, headers: options.headers });
    return Response.json({ jsonrpc: "2.0", id: 1, result: {} }, { headers: { "Set-Cookie": "vks_session=discard" } });
  });
  const call = (path, input) => worker.fetch(new Request(site + path, {
    method: "POST", headers: { ...headers, ...input }, body: "{}",
  }), env);
  const direct = await call("/vks-mcp", {
    ...user, "oai-authenticated-user-email": "owner@example.test", Authorization: "Bearer fixture-remote-credential",
  });
  assert.equal(direct.status, 200);
  assert.equal(direct.headers.get("set-cookie"), null);
  assert.equal(direct.headers.get("cache-control"), "no-store");
  assert.equal(requests[0].path, "/mcp");
  assert.equal(requests[0].headers.get("authorization"), "Bearer fixture-remote-credential");
  assert.equal(requests[0].headers.get("cookie"), null);
  assert.equal(requests[0].headers.get("x-vks-site-mcp-email"), null);
  await call("/mcp", {
    ...user, "oai-authenticated-user-email": "owner@example.test", Authorization: "Bearer site-platform-credential",
  });
  assert.equal(requests[1].headers.get("x-vks-site-mcp-email"), "owner@example.test");
  assert.equal(requests[1].headers.get("oai-authenticated-user-id"), null);
  assert.equal(requests[1].headers.get("authorization"), null);
  assert.equal((await call("/mcp", { Origin: "https://other.example" })).status, 403);
  assert.equal((await call("/vks-mcp", { Origin: "https://other.example" })).status, 403);
  assert.equal((await call("/api/v3/site-mcp", { ...user, Origin: site })).status, 404);
  assert.equal(requests.length, 2);
});

test("serves client assets with diagram CORS and without gateway credentials", async () => {
  const request = new Request(site + "/assets/frame.js", { headers: user });
  const result = await worker.fetch(request, {
    ASSETS: { fetch: async () => new Response("frame") },
  });
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("access-control-allow-origin"), "*");
  assert.equal(result.headers.get("cache-control"), "no-store");
  assert.equal(await result.text(), "frame");
});

test("caches only listed build assets and retains no-store on HTML and errors", async () => {
  const assistant = "/assets/vks-document-assistant-shell-0123456789abcdef.html.gz";
  const app = "/assets/workspace-abcde_f1.js";
  const staged = createStudioWorker([assistant, app, "/index.html"]);
  const env = { ASSETS: { fetch: async () => new Response("asset") } };
  for (const path of [assistant, app]) {
    const result = await staged.fetch(new Request(site + path, { headers: user }), env);
    assert.equal(result.headers.get("cache-control"), "private, max-age=31536000, immutable");
    assert.equal(result.headers.get("access-control-allow-origin"), "*");
  }
  for (const path of ["/assets/unknown-abcde_f1.js", "/", "/index.html", "/diagram-frame.html"]) {
    const result = await staged.fetch(new Request(site + path, { headers: user }), env);
    assert.equal(result.headers.get("cache-control"), "no-store");
  }
  const request = new Request(site + assistant, { headers: user });
  const missing = await staged.fetch(request, {
    ASSETS: { fetch: async () => new Response(null, { status: 404 }) },
  });
  assert.equal(missing.headers.get("cache-control"), "no-store");
  const unchanged = await staged.fetch(request, {
    ASSETS: { fetch: async () => new Response(null, { status: 304, headers: { ETag: '"test"' } }) },
  });
  assert.equal(unchanged.body, null);
  assert.equal(unchanged.headers.get("etag"), '"test"');
  assert.equal(unchanged.headers.get("cache-control"), "private, max-age=31536000, immutable");
});

test("requires Site identity for the bundled diagram engine", async () => {
  const path = "/assets/vks-diagram-mermaid-0123456789abcdef.js";
  const url = site + path;
  const staged = createStudioWorker([path]);
  const env = { ASSETS: { fetch: async () => new Response("engine") } };
  const blocked = await staged.fetch(new Request(url, { headers: { Origin: "null" } }), env);
  assert.equal(blocked.status, 401);
  assert.equal(blocked.headers.get("cache-control"), "no-store");
  const ok = await staged.fetch(new Request(url, { headers: user }), env);
  assert.equal(ok.status, 200);
  assert.equal(ok.headers.get("cache-control"), "private, max-age=31536000, immutable");
});

test("preserves an authenticated prototype revalidation without a response body", async (context) => {
  const tag = 'W/"' + "0".repeat(64) + '"';
  context.mock.method(globalThis, "fetch", async (_upstream, request) => {
    assert.equal(request.headers.get("if-none-match"), tag);
    assert.equal(request.headers.get("cookie"), "vks_session=test");
    return new Response(null, {
      status: 304, headers: { ETag: tag, "X-VKS-Prototype-Cache": "revalidate" },
    });
  });
  const result = await worker.fetch(new Request(site + "/api/v3/projects/a/interactive/packages/b/content", {
    headers: { ...user, Cookie: "vks_session=test", "If-None-Match": tag, "X-VKS-Prototype-Cache": "revalidate" },
  }), { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "test-token" });
  assert.equal(result.status, 304);
  assert.equal(result.body, null);
  assert.equal(result.headers.get("etag"), tag);
  assert.equal(result.headers.get("cache-control"), "no-store");
});

test("streams a same-origin write and forwards only the VKS session cookie", async (context) => {
  context.mock.method(globalThis, "fetch", async (target, request) => {
    assert.equal(target.href, "https://gateway.example/api/v1/projects?mode=active");
    assert.equal(request.headers.get("cookie"), "vks_session=test");
    assert.equal(request.headers.get("x-csrf-token"), "csrf");
    assert.equal(request.headers.get("x-vks-sites-origin"), site);
    assert.equal(request.headers.get("x-vks-sites-gateway"), "test-token");
    assert.equal(request.headers.get("oai-authenticated-user-id"), null);
    assert.equal(await new Response(request.body).text(), '{"name":"测试"}');
    return new Response("saved", {
      headers: { "Set-Cookie": "vks_session=next; Path=/; HttpOnly; SameSite=Strict; Domain=gateway.example" },
    });
  });
  const result = await worker.fetch(new Request(site + "/api/v1/projects?mode=active", {
    method: "POST",
    headers: {
      ...user, Origin: site, Cookie: "site_login=private; vks_session=test",
      "X-CSRF-Token": "csrf", "Content-Type": "application/json",
    },
    body: '{"name":"测试"}',
  }), { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "test-token" });
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("set-cookie"), "vks_session=next; Path=/; HttpOnly; SameSite=Strict; Secure");
  assert.equal(result.headers.get("cache-control"), "no-store");
  assert.equal(await result.text(), "saved");
});

test("upload sessions return a Site-relative PUT path for the same project", async (context) => {
  const route = "/api/v1/projects/project-a";
  const upstreamOrigin = "https://gateway.example";
  const env = { VKS_MAC_GATEWAY: upstreamOrigin, VKS_SITES_GATEWAY_TOKEN: "test-token" };
  const headers = { ...user, Origin: site, Cookie: "vks_session=test", "X-CSRF-Token": "csrf" };
  const data = {
    upload_session_id: "session-1",
    artifact_id: "artifact-1",
    upload_url: "http://127.0.0.1:5193" + route + "/uploads/session-1",
    expires_at: "2026-11-29T09:00:00Z",
  };
  const meta = { request_id: "request-1" };
  context.mock.method(globalThis, "fetch", async (target, request) => {
    assert.equal(request.headers.get("cookie"), "vks_session=test");
    assert.equal(request.headers.get("x-csrf-token"), "csrf");
    if (request.method === "POST") {
      assert.equal(target.href, upstreamOrigin + route + "/upload-sessions");
      return Response.json({ data, meta }, { status: 201, headers: { "Content-Length": "999", ETag: '"upstream"' } });
    }
    assert.equal(request.method, "PUT");
    assert.equal(target.href, upstreamOrigin + route + "/uploads/session-1");
    assert.equal(await new Response(request.body).text(), "uploaded prototype bytes");
    return Response.json({ data: { artifact_id: data.artifact_id, complete: true } });
  });

  const session = await worker.fetch(new Request(site + route + "/upload-sessions", { method: "POST", headers }), env);
  assert.equal(session.status, 201);
  assert.equal(session.headers.get("cache-control"), "no-store");
  assert.equal(session.headers.get("content-length"), null);
  assert.equal(session.headers.get("etag"), null);
  const body = await session.json();
  assert.deepEqual(body, { data: { ...data, upload_url: route + "/uploads/session-1" }, meta });
  const uploaded = await worker.fetch(new Request(new URL(body.data.upload_url, site), {
    method: "PUT", body: "uploaded prototype bytes", headers,
  }), env);
  assert.equal(uploaded.status, 200);
  assert.deepEqual(await uploaded.json(), { data: { artifact_id: data.artifact_id, complete: true } });
});

test("rejects malformed success but preserves API authorization errors when creating upload sessions", async (context) => {
  const url = site + "/api/v1/projects/project-a/upload-sessions";
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "test-token" };
  const request = () => new Request(url, { method: "POST", headers: { ...user, Origin: site } });
  const upstream = context.mock.method(globalThis, "fetch", async () =>
    Response.json({ data: { upload_session_id: "invalid/session" } }, { status: 201 }),
  );
  const invalid = await worker.fetch(request(), env);
  assert.equal(invalid.status, 502);
  assert.equal((await invalid.json()).error.code, "VKS_MAC_UPLOAD_SESSION_INVALID");

  const forbidden = { error: { code: "VKS_FORBIDDEN", message: "未授权导入" } };
  upstream.mock.mockImplementationOnce(async () => Response.json(forbidden, { status: 403 }));
  const denied = await worker.fetch(request(), env);
  assert.equal(denied.status, 403);
  assert.deepEqual(await denied.json(), forbidden);
});

test("routes VKS 5 version operations through the authenticated Site", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const project = "/api/v5/projects/fixture";
  for (const [path, method] of [
    [project + "/history/page", "GET"], [project + "/history/statistics", "GET"],
    [project + "/history", "GET"], [project + "/versions", "POST"],
    [project + "/versions/workspace", "POST"],
    [project + "/comparisons/queue", "GET"], [project + "/restore-plans/plan/apply", "POST"],
    [project + "/prototypes/p/content", "GET"], [project + "/exports/readonly", "GET"],
    [project + "/exports/context", "GET"], [project + "/exports", "POST"],
    [project + "/exports", "GET"], [project + "/exports/completed-job", "DELETE"],
    [project + "/versions/trash", "GET"], [project + "/versions/release/trash", "POST"],
    ["/api/v3/projects/fixture/materials/current", "GET"],
    ["/api/v3/projects/fixture/materials/pending/item/recheck", "POST"],
    ["/api/v5/backups/schedule", "PUT"], ["/api/v5/storage/gc-plans", "POST"],
  ]) assert.equal(isStudioApi(path, method), true, path);
  assert.equal(isStudioApi(project + "/versions", "DELETE"), false);
  assert.equal(isStudioApi(project + "/versions/workspace", "GET"), false);
  assert.equal(isStudioApi(project + "/versions/other", "POST"), false);
  assert.equal(isStudioApi(project + "/unknown", "GET"), false);
  assert.equal(isStudioApi("/api/v5/auth/session", "POST"), false);
  context.mock.method(globalThis, "fetch", async (_url, request) => {
    assert.equal(request.headers.get("x-document-version"), "7");
    assert.equal(request.headers.get("if-match"), "12");
    return Response.json({ data: {} });
  });
  const request = new Request(site + project + "/documents/doc/draft", {
    method: "PUT", headers: { ...user, Origin: site, "X-Document-Version": "7", "If-Match": "12" }, body: "{}",
  });
  assert.equal((await worker.fetch(request, env)).status, 200);
});

test("proxies library coverage preview only as an authenticated same-origin POST", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const path = "/api/v5/projects/fixture/exports/preview";
  const headers = { ...user, Origin: site, "X-CSRF-Token": "csrf", Cookie: "vks_session=browser" };
  const call = (method, requestHeaders, route = path) => worker.fetch(new Request(site + route, {
    method, headers: requestHeaders, ...(method === "POST" ? { body: '{"document_mode":"standard"}' } : {}),
  }), env);
  const upstream = context.mock.method(globalThis, "fetch", async (url, request) => {
    assert.equal(url.pathname, path);
    assert.equal(request.method, "POST");
    assert.equal(request.headers.get("x-csrf-token"), "csrf");
    assert.equal(request.headers.get("cookie"), "vks_session=browser");
    assert.deepEqual(await new Response(request.body).json(), { document_mode: "standard" });
    return Response.json({ data: { graphs: 87, historical_sections: 46 } });
  });
  assert.equal((await call("POST", {})).status, 401);
  assert.equal((await call("POST", { ...headers, Origin: "https://outside.example" })).status, 403);
  assert.equal((await call("GET", headers)).status, 404);
  assert.equal((await call("POST", headers, path + "/other")).status, 404);
  assert.deepEqual(await (await call("POST", headers)).json(), { data: { graphs: 87, historical_sections: 46 } });
  assert.equal(upstream.mock.callCount(), 1);
});

test("routes graph evolution through the authenticated Site and carries scan preconditions", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const root = "/api/v5/projects/fixture/graph-evolution";
  const fact = "a".repeat(64);
  for (const [method, paths] of [
    ["GET", ["workspace", "schedule", "sources/one/two", "runs/one/discoveries", `runs/one/discoveries/section/${fact}/source`,
      "runs/one/discoveries/targets/refund", "proposals/one", "facts/refund", "issues/one/history", "revisions/one/offline-package", "offline-replays/one"]],
    ["POST", ["runs/preview", "runs", "runs/one/resume", "runs/one/discoveries/proposal", "runs/one/discoveries/scenario",
      "runs/one/discoveries/impact", "proposals/one/apply", "revisions/one/revert-preview", "offline-replays/one/retry"]],
    ["PATCH", ["issues/one", "runs/one/discoveries/decisions"]], ["PUT", ["schedule"]],
  ]) {
    for (const path of paths) assert.equal(isStudioApi(`${root}/${path}`, method), true, `${method} ${path}`);
  }
  for (const [method, path] of [["POST", "runs/one/internal"], ["GET", "issues/one/other"], ["DELETE", "schedule"]]) {
    assert.equal(isStudioApi(`${root}/${path}`, method), false);
  }
  context.mock.method(globalThis, "fetch", async (url, request) => {
    assert.equal(new URL(url).pathname, root + "/runs");
    assert.equal(request.headers.get("if-match"), `"${fact}"`);
    assert.equal(request.headers.get("x-vks-graph-window"), "window-id");
    return Response.json({ data: {} });
  });
  const request = new Request(site + root + "/runs", { method: "POST", body: "{}",
    headers: { ...user, Origin: site, "If-Match": `"${fact}"`, "X-VKS-Graph-Window": "window-id" } });
  assert.equal((await worker.fetch(request, env)).status, 200);
});

test("proxies Studio 5.2 integration records and tasks with Site identity", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://gateway.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const project = "/api/v5/projects/fixture";
  const integrations = project + "/integrations";
  const forwarded = context.mock.method(globalThis, "fetch", async (url, request) => {
    assert.equal(request.headers.get("Cookie"), "vks_session=fixture-session");
    return Response.json({ data: new URL(url).pathname });
  });

  for (const path of [
    project + "/tasks", ...[
      "/overview", "/catalog", "/catalog/tools/get_job", "/clients", "/requests", "/requests/record",
      "/sync-sessions", "/sync-sessions/sync", "/sync-sessions/sync/document-revisions/rev",
    ].map((path) => integrations + path),
  ]) {
    const response = await worker.fetch(new Request(site + path, {
      headers: { ...user, Cookie: "vks_session=fixture-session" },
    }), env);
    assert.equal(response.status, 200, path);
    assert.deepEqual(await response.json(), { data: path });
  }

  assert.equal(isStudioApi(integrations + "/clients/client", "PATCH"), true);
  assert.equal(isStudioApi(integrations + "/requests/one", "PATCH"), true);
  assert.equal(isStudioApi(integrations + "/requests", "PATCH"), false);
  assert.equal(isStudioApi(integrations + "/requests/one", "DELETE"), false);
  assert.equal(isStudioApi(integrations + "/clients", "POST"), false);
  assert.equal(isStudioApi(integrations + "/internal-calls", "POST"), false);
  assert.equal(isStudioApi(integrations + "/sync-sessions/sync/events", "POST"), false);
  assert.equal(isStudioApi(integrations + "/sync-sessions/sync/events", "GET"), false);
  assert.equal((await worker.fetch(new Request(site + integrations + "/requests"), env)).status, 401);
  assert.equal(forwarded.mock.callCount(), 10);
});

test("Site replays a graph save on the standby after losing the reply, not other writes or business errors", async (context) => {
  const env = { VKS_MAC_GATEWAY: "https://primary.example", VKS_MAC_GATEWAY_FALLBACK: "https://standby.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token" };
  const calls = [];
  let failure = "stream";
  context.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push([url.host, new TextDecoder().decode(init.body)]);
    assert.equal(init.headers.get("x-vks-sites-gateway"), "fixture-token");
    assert.equal(init.headers.get("x-vks-site-mcp-email"), "owner@example.test");
    assert.equal(init.redirect, "manual");
    if (url.host === "primary.example") {
      if (failure === "stream") return new Response(new ReadableStream({start(c) { c.error(new Error("lost")); }}));
      if (failure === "connect") throw new Error("connect");
      return new Response(null, {status: failure});
    }
    return Response.json({jsonrpc:"2.0",id:1,result:{ok:true}});
  });
  const call = (name) => worker.fetch(new Request(site + "/mcp", {
    method:"POST", headers:{...user,"oai-authenticated-user-email":"owner@example.test","Content-Type":"application/json"},
    body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params:{name,arguments:{title:"测试"}}}),
  }),env);
  for (failure of ["stream","connect",530,502]) {
    calls.length = 0;
    assert.equal((await call("save_business_graph")).status, 200);
    assert.deepEqual(calls.map(c=>c[0]), ["primary.example","standby.example"]);
    assert.equal(calls[0][1], calls[1][1]);
  }
  for (const name of ["save_workspace_document","begin_sync_session","unlisted"]) {
    calls.length = 0;
    const reply = await (await call(name)).json();
    assert.equal(reply.id, 1);
    assert.equal(reply.result.isError, true);
    assert.equal(reply.result.structuredContent.error.retryable, false);
    assert.equal(calls.length,1);
  }
  failure = 422;
  calls.length = 0;
  assert.equal((await call("save_business_graph")).status,422);
  assert.equal(calls.length,1);
});


test("tunnel failure preserves RPC id and never blindly retries a review or snapshot", async context => {
  const env = {VKS_MAC_GATEWAY: "https://primary.example", VKS_MAC_GATEWAY_FALLBACK: "https://standby.example", VKS_SITES_GATEWAY_TOKEN: "fixture-token"};
  let count = 0;
  context.mock.method(globalThis, "fetch", async () => { count++; throw new Error("offline"); });
  for (const name of ["list_business_graphs", "get_business_graph_gap", "save_workspace_snapshot", "reassess_business_graph_gaps"]) {
    count = 0;
    const response = await worker.fetch(new Request(site + "/mcp", {
      method: "POST", headers: {...user,"oai-authenticated-user-email":"owner@example.test","Content-Type":"application/json"},
      body: JSON.stringify({jsonrpc:"2.0", id:"readback", method:"tools/call", params:{name, arguments:{project_id:"p"}}}),
    }), env);
    const result = await response.json();
    const read = name.startsWith("get") || name.startsWith("list");
    assert.equal(result.id, "readback");
    assert.equal(result.result.structuredContent.error.retryable, read);
    assert.ok(result.result.structuredContent.error.request_id);
    assert.equal(count, read ? 2 : 1);
  }
});

const routes = {
  VKS_MAC_GATEWAY: "https://primary.example",
  VKS_MAC_GATEWAY_FALLBACK: "https://backup.example",
  VKS_SITES_GATEWAY_TOKEN: "fixture-token",
};
const requestTool = (name, args, signal, instance = worker, env = routes) => instance.fetch(new Request(site + "/mcp", {
  method: "POST", signal,
  headers: {...user, "oai-authenticated-user-email": "owner@example.test", "Content-Type": "application/json"},
  body: JSON.stringify({jsonrpc: "2.0", id: 9, method: "tools/call", params: {
    name, arguments: {project_id: "project", analysis_set_id: "scope", ...args},
  }}),
}), env);
const operation = "70863082-ea83-4f94-87e8-0a015848b708";

test("healthy standby is preferred briefly for reads on this pair only, without replaying writes", async context => {
  const instance = createStudioWorker();
  const calls = [];
  const read = (env = routes) => requestTool("list_business_graphs", {}, undefined, instance, env);
  context.mock.timers.enable({ apis: ["Date"], now: 1000 });
  context.mock.method(globalThis, "fetch", async url => {
    calls.push(url.hostname);
    if (url.hostname === "primary.example") return new Response(null, { status: 530 });
    return Response.json({jsonrpc: "2.0", id: 9, result: {isError: false, structuredContent: {count: calls.length}}});
  });
  await read();
  const reply = await (await read()).json();
  assert.equal(reply.result.structuredContent.count, 3);
  await requestTool("open_workspace", {}, undefined, instance);
  await requestTool("save_workspace_document", {}, undefined, instance);
  await read({ ...routes, VKS_MAC_GATEWAY: "https://new.example" });
  context.mock.timers.tick(29999);
  await read();
  context.mock.timers.tick(1);
  await read();
  assert.deepEqual(calls.map(x => x.split(".")[0]), [
    "primary", "backup", "backup", "primary", "primary", "new", "backup", "primary", "backup",
  ]);
});

test("a failed preferred route returns to primary once and invalid results never train routing", async context => {
  const instance = createStudioWorker();
  const calls = [];
  const read = () => requestTool("get_business_graph_gap", {}, undefined, instance);
  context.mock.method(globalThis, "fetch", async url => {
    calls.push(url.hostname);
    if ([1, 3, 5].includes(calls.length)) throw new Error("disconnected");
    if (calls.length === 7) return new Response(null, { status: 502 });
    return Response.json({jsonrpc: "2.0", id: calls.length === 2 ? 10 : 9,
      result: {isError: calls.length === 4, structuredContent: {}}});
  });
  for (let i = 0; i < 5; i++) await read();
  assert.deepEqual(calls.map(x => x.split(".")[0]), [
    "primary", "backup", "primary", "backup", "primary", "backup", "backup", "primary", "primary",
  ]);
});

test("the Worker restores the public MCP result and removes private transport headers", async context => {
  const data = { data: { body: "引文\n😀".repeat(4096) }, meta: { request_id: "test" } };
  const envelope = { jsonrpc: "2.0", id: 9, result: { structuredContent: data, isError: false } };
  const expected = JSON.stringify({ ...envelope, result: {
    content: [{ type: "text", text: JSON.stringify(data) }], ...envelope.result,
  } });
  const body = Buffer.from(JSON.stringify(envelope));
  let size = Buffer.byteLength(expected);
  context.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(init.headers.get("x-vks-mcp-layout"), "structured-v2");
    if (url.hostname === "backup.example") return Response.json({ ok: "backup" });
    return new Response(gzipSync(body), { headers: { "content-type": singleRpcType,
      "x-vks-mcp-size": String(body.length), "x-vks-mcp-full-size": String(size) } });
  });
  const reply = await requestTool("list_business_graphs", {});
  assert.equal(await reply.text(), expected);
  assert.equal(reply.headers.get("content-type"), "application/json");
  for (const name of ["x-vks-mcp-size", "x-vks-mcp-full-size", "content-encoding", "content-length"]) {
    assert.equal(reply.headers.get(name), null);
  }
  size++;
  assert.equal((await (await requestTool("list_business_graphs", {})).json()).ok, "backup");
});

test("spaced Python text keeps literal delimiters, escapes and Unicode in a restored read", async context => {
  const quote = '引文, : "a,b": 🚗\\\n'.repeat(3000);
  const key = 'a":b,c\\';
  const data = { [key]: [quote, true, 0, null, { child: [] }], end: {} };
  const text = '{' + JSON.stringify(key) + ': [' + JSON.stringify(quote) + ', true, 0, null, {"child": []}], "end": {}}';
  const envelope = { jsonrpc: "2.0", id: 9, result: { structuredContent: data, isError: false } };
  const full = JSON.stringify({ ...envelope, result: { content: [{ type: "text", text }], ...envelope.result } });
  const raw = Buffer.from(JSON.stringify(envelope));
  let original = Buffer.byteLength(full);
  context.mock.method(globalThis, "fetch", async (url, init) => {
    if (url.hostname === "backup.example") return Response.json({ recovered: true });
    assert.equal(init.headers.get("x-vks-mcp-layout"), "structured-v2");
    return new Response(gzipSync(raw), { headers: { "content-type": spacedRpcType,
      "x-vks-mcp-size": String(raw.length), "x-vks-mcp-full-size": String(original) } });
  });
  const reply = await requestTool("list_business_graphs", {});
  assert.equal(reply.headers.get("content-type"), "application/json");
  assert.equal(reply.headers.get("x-vks-mcp-full-size"), null);
  assert.equal(await reply.text(), full);
  original--;
  assert.equal((await (await requestTool("list_business_graphs", {})).json()).recovered, true);
});

test("an unresponsive primary switches at the header deadline and a late reply is discarded", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const calls = [];
  let finish, signal, released = false;
  context.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push([url.hostname, new TextDecoder().decode(init.body)]);
    if (url.hostname === "backup.example") return Response.json({ recovered: true });
    signal = init.signal;
    return new Promise(resolve => { finish = resolve; });
  });
  const first = requestTool("get_business_graph_gap", {});
  await new Promise(resolve => setImmediate(resolve));
  context.mock.timers.tick(7999);
  assert.equal(signal.aborted, false);
  context.mock.timers.tick(1);
  assert.equal((await (await first).json()).recovered, true);
  assert.equal(signal.aborted, true);
  finish(new Response(new ReadableStream({ cancel() { released = true; } })));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(released, true);
  assert.equal(calls.length, 2);
  assert.equal(calls[0][1], calls[1][1]);
});

for (const mode of ["working", "stalled", "mismatch", "offline", "cancel"]) {
  test("slow graph read confirms only its own active attempt: " + mode, async context => {
    context.mock.timers.enable({ apis: ["setTimeout"] });
    const caller = new AbortController();
    let finish, attempt, probe, backup = 0, primary = 0;
    context.mock.method(globalThis, "fetch", async (url, init) => {
      if (init.method === "HEAD") {
        probe = { url, init };
        if (mode === "offline") throw new Error("no gateway");
        return new Response(null, {status: 204, headers: {
          "X-VKS-MCP-Active": mode === "mismatch" ? "unrelated" : attempt,
        }});
      }
      if (url.hostname === "backup.example") {
        backup++;
        assert.equal(init.headers.has("x-vks-mcp-attempt"), false);
        return Response.json({ result: "recovered" });
      }
      primary++;
      attempt = init.headers.get("x-vks-mcp-attempt");
      return new Promise(resolve => { finish = resolve; });
    });
    const first = requestTool("list_business_graphs", {}, caller.signal, createStudioWorker());
    const next = () => new Promise(resolve => setImmediate(resolve));
    await next();
    context.mock.timers.tick(3999);
    assert.equal(probe, undefined);
    context.mock.timers.tick(1);
    await next();
    assert.match(attempt, /^[a-f0-9-]{36}$/);
    assert.equal(probe.url.href, "https://primary.example/mcp");
    assert.equal(probe.init.body, undefined);
    assert.equal(probe.init.redirect, "manual");
    assert.deepEqual([...probe.init.headers.keys()].sort(),
      ["x-vks-mcp-attempt", "x-vks-sites-gateway", "x-vks-sites-origin"]);
    assert.equal(probe.init.headers.get("x-vks-mcp-attempt"), attempt);
    if (mode === "cancel") caller.abort();
    context.mock.timers.tick(4000);
    await next();
    assert.equal(primary, 1);
    if (mode === "working" || mode === "stalled") {
      context.mock.timers.tick(7999);
      await next();
      assert.equal(backup, 0);
      if (mode === "working") finish(Response.json({result: "original"}));
      else context.mock.timers.tick(1);
    }
    const result = (await (await first).json()).result;
    if (mode === "cancel") assert.equal(result.isError, true);
    else assert.equal(result, mode === "working" ? "original" : "recovered");
    assert.equal(backup, ["cancel", "working"].includes(mode) ? 0 : 1);
    assert.equal(probe.init.signal.aborted, true);
  });
}

test("slow headers never trigger a second write, assessment or single-route request", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let finish, requests = 0;
  context.mock.method(globalThis, "fetch", async (_, init) => {
    requests++;
    if (JSON.parse(new TextDecoder().decode(init.body)).params.name !== "list_business_graphs") {
      assert.equal(init.headers.has("x-vks-mcp-layout"), false);
    }
    return new Promise(resolve => { finish = resolve; });
  });
  for (const name of ["save_business_graph", "reassess_business_graph_gaps", "list_business_graphs"]) {
    requests = 0;
    const pending = name === "list_business_graphs" ? worker.fetch(new Request(site + "/mcp", {
      method: "POST", headers: user, body: JSON.stringify({ jsonrpc: "2.0", id: 4, method: "tools/call", params: { name } }),
    }), { ...routes, VKS_MAC_GATEWAY_FALLBACK: undefined }) : requestTool(name, { operation_id: operation });
    await new Promise(resolve => setImmediate(resolve));
    context.mock.timers.tick(60000);
    finish(Response.json({ result: "original" }));
    assert.equal((await (await pending).json()).result, "original");
    assert.equal(requests, 1);
  }
});

test("a stalled packed read switches once after headers, never on caller cancellation", async context => {
  const attempts = [];
  let releases = 0;
  context.mock.timers.enable({ apis: ["setTimeout"] });
  context.mock.method(globalThis, "fetch", async (url, init) => {
    attempts.push([url.hostname, new TextDecoder().decode(init.body)]);
    if (url.hostname === "backup.example") return Response.json({ result: "recovered" });
    return new Response(new ReadableStream({ cancel() { releases++; } }), {
      headers: { "content-type": "application/vnd.vks.mcp-gzip", "x-vks-mcp-size": "2400000" },
    });
  });
  const first = requestTool("list_business_graphs", { view: "review" });
  await new Promise(resolve => setImmediate(resolve));
  context.mock.timers.tick(5999);
  assert.equal(attempts.length, 1);
  context.mock.timers.tick(1);
  assert.equal((await (await first).json()).result, "recovered");
  assert.deepEqual(attempts.map(x => x[0]), ["primary.example", "backup.example"]);
  assert.equal(attempts[0][1], attempts[1][1]);
  const caller = new AbortController();
  const second = requestTool("get_business_graph_gap", {}, caller.signal);
  await new Promise(resolve => setImmediate(resolve));
  caller.abort();
  context.mock.timers.tick(12000);
  assert.equal((await (await second).json()).result.isError, true);
  assert.equal(attempts.length, 3);
  // pipeThrough propagates cancellation upstream asynchronously.
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(releases, 2);
});

test("a plain JSON read can progress past the idle limit but cannot stall indefinitely", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let stream;
  context.mock.method(globalThis, "fetch", async url => {
    if (url.hostname === "backup.example") return Response.json({ ok: "backup" });
    return new Response(new ReadableStream({ start(controller) { stream = controller; } }));
  });
  const next = () => new Promise(resolve => setImmediate(resolve));
  const pending = requestTool("get_workspace_document", {});
  await next();
  context.mock.timers.tick(5000);
  stream.enqueue(Buffer.from('{"ok":'));
  await next();
  context.mock.timers.tick(5000);
  stream.enqueue(Buffer.from('true}'));
  stream.close();
  assert.equal((await (await pending).json()).ok, true);
  const stuck = requestTool("get_workspace_document", {});
  await next();
  context.mock.timers.tick(6000);
  assert.equal((await (await stuck).json()).ok, "backup");
  const trickle = requestTool("get_workspace_document", {});
  await next();
  for (let i = 0; i < 2; i++) {
    context.mock.timers.tick(5000);
    stream.enqueue(Buffer.from(" "));
    await next();
  }
  context.mock.timers.tick(2000);
  assert.equal((await (await trickle).json()).ok, "backup");
});

test("read timing reports only route, layout and durations, without credentials or business fields", async context => {
  const entries = [];
  context.mock.method(console, "info", (...args) => entries.push(args));
  context.mock.method(globalThis, "fetch", async () => Response.json({ result: "private material" }));
  const request = () => new Request(site + "/mcp", {
    method: "POST", headers: { ...user, "oai-authenticated-user-email": "owner@example.test" },
    body: JSON.stringify({ jsonrpc: "2.0", id: "private-id", method: "tools/call", params: {
      name: "list_business_graphs", arguments: { project_id: "private-project" },
    } }),
  });
  await worker.fetch(request(), routes);
  assert.equal(entries.length, 0);
  await worker.fetch(request(), { ...routes, VKS_MCP_TIMINGS: "1" });
  assert.equal(entries.length, 1);
  const [label, row] = entries[0];
  assert.equal(label, "VKS MCP read");
  assert.deepEqual(Object.keys(row).sort(), ["body_end_ms", "elapsed_ms", "first_chunk_ms", "headers_ms", "layout", "route"]);
  assert.equal(row.layout, "plain");
  assert.equal(row.route, "primary");
  assert.ok(row.headers_ms <= row.first_chunk_ms && row.first_chunk_ms <= row.body_end_ms && row.body_end_ms <= row.elapsed_ms);
});

test("a slow packed write waits for the original receipt", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let stream;
  const reply = JSON.stringify({ jsonrpc: "2.0", id: 9, result: { saved: true } });
  context.mock.method(globalThis, "fetch", async () => new Response(
    new ReadableStream({ start(controller) { stream = controller; } }),
    { headers: { "content-type": "application/vnd.vks.mcp-gzip", "x-vks-mcp-size": String(reply.length) } },
  ));
  const first = requestTool("save_business_graph", {});
  await new Promise(resolve => setImmediate(resolve));
  context.mock.timers.tick(60000);
  stream.enqueue(gzipSync(reply));
  stream.close();
  assert.equal(await (await first).text(), reply);
  assert.equal(globalThis.fetch.mock.calls.length, 1);
});

for (const name of ["save_workspace_document", "save_workspace_snapshot", "reassess_business_graph_gaps"]) {
  for (const loss of ["before", "after", "truncated", "offline"]) {
    test(name + " preserves identity on disconnect " + loss, async context => {
      const attempts = [];
      const ledger = new Map();
      let effects = 0;
      context.mock.method(globalThis, "fetch", async (url, init) => {
        const raw = new TextDecoder().decode(init.body);
        attempts.push([url.hostname, raw]);
        if (loss === "offline" || (loss === "before" && attempts.length === 1)) throw new Error("offline");
        const args = JSON.parse(raw).params.arguments;
        const key = args.operation_id ?? args.idempotency_key;
        if (!ledger.has(key)) ledger.set(key, ++effects);
        if (attempts.length === 1 && loss === "after") throw new Error("reply lost");
        if (attempts.length === 1 && loss === "truncated") return new Response('{"jsonrpc":');
        return Response.json({jsonrpc: "2.0", id: 9, result: {receipt: ledger.get(key)}});
      });
      const args = name === "reassess_business_graph_gaps" ? {operation_id: operation} : {idempotency_key: operation};
      const response = await (await requestTool(name, args)).json();
      assert.deepEqual(attempts.map(x => x[0]), ["primary.example", "backup.example"]);
      assert.equal(attempts[0][1], attempts[1][1]);
      assert.equal(effects, loss === "offline" ? 0 : 1);
      if (loss === "offline") assert.equal(response.result.structuredContent.error.retryable, false);
      else assert.equal(response.result.receipt, 1);
    });
  }
}

test("no fallback for ambiguous identifiers, cancelled writes, or Studio business errors", async context => {
  let requests = 0;
  let cancel;
  let business = false;
  context.mock.method(globalThis, "fetch", async () => {
    requests++;
    cancel?.abort();
    if (business) return Response.json({error: "busy"}, {status: 503,
      headers: {"x-request-id": operation}});
    throw new Error("lost");
  });
  for (const [name, args] of [
    ["save_workspace_document", {idempotency_key: " "}],
    ["save_workspace_snapshot", {idempotency_key: 123}],
    ["reassess_business_graph_gaps", {operation_id: "not-a-uuid"}],
    ["submit_business_graph_gap_evidence", {operation_id: operation}],
  ]) {
    requests = 0;
    await requestTool(name, args);
    assert.equal(requests, 1);
  }
  requests = 0;
  cancel = new AbortController();
  await requestTool("save_workspace_document", {idempotency_key: operation}, cancel.signal);
  assert.equal(requests, 1);
  cancel = undefined;
  business = true;
  requests = 0;
  assert.equal((await requestTool("save_workspace_snapshot", {idempotency_key: operation})).status, 503);
  assert.equal(requests, 1);
});

test("only browser sync can reach a mixed-version Studio gateway", () => {
  const base = "/api/v3/projects/demo/materials/sync/";
  for (const action of ["pair-code", "resident"]) assert.equal(isStudioApi(base + action, "POST"), false);
  for (const action of ["command", "preview", "apply"]) assert.equal(isStudioApi(base + action, "POST"), true);
  assert.equal(isStudioApi("/api/v3/collector-installer", "GET"), false);
  for (const action of ["pair", "heartbeat", "preview", "upload", "apply"])
    assert.equal(isStudioApi("/api/v3/collector/device/" + action, "POST"), false);
});
