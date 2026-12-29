import "../../scripts/test-temp.mjs";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { gunzipSync, gzipSync } from "node:zlib";
import { fileURLToPath } from "node:url";
import { expandRpc, packedRpcType, singleRpcType, spacedRpcType } from "./worker.mjs";

test("Mac gateway maps only the configured Site owner to a project credential", { timeout: 15000 }, async () => {
  const tmp = await mkdtemp(join(tmpdir(), "vks-mcp-gateway-"));
  const tokenFile = join(tmp, "credential");
  const gatewayToken = "fixture-shared-gateway-key-at-least-32";
  const studioToken = "vks_fixture-project-editor-token";
  const origin = "https://studio.example.test";
  const received = [];
  let onRead;
  let rpc = JSON.stringify({ jsonrpc: "2.0", id: 1, result: { text: "回读".repeat(4096) } });
  const studio = createServer((request, response) => {
    received.push({ path: request.url, headers: request.headers });
    request.resume();
    request.on("end", () => {
      if (onRead) return onRead(response);
      if (request.url === "/api/v3/site-mcp" && request.headers.accept === "application/json") {
        response.writeHead(200, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(rpc) }).end(rpc);
      } else if (request.url.endsWith("/download")) {
        response.writeHead(200, { "X-VKS-File-Size": "4", "Content-Disposition": 'attachment; filename="test"' }).end("data");
      } else response.writeHead(200).end();
    });
  }).listen(0, "127.0.0.1");
  await once(studio, "listening");
  await writeFile(tokenFile, studioToken, { mode: 0o600 });
  const gateway = spawn(process.execPath, [fileURLToPath(new URL("./mac-gateway.mjs", import.meta.url))], {
    env: { ...process.env, VKS_SITES_GATEWAY_TOKEN: gatewayToken, VKS_SITES_ORIGINS: origin,
      VKS_SITES_GATEWAY_PORT: "0", VKS_STUDIO_PORT: String(studio.address().port),
      VKS_SITES_MCP_OWNER_EMAIL: "owner@example.test", VKS_SITES_MCP_TOKEN_FILE: tokenFile },
    stdio: ["ignore", "pipe", "inherit"],
  });
  const lines = createInterface({ input: gateway.stdout });
  try {
    const [line] = await once(lines, "line");
    const url = new URL(line.match(/http:\/\/127\.0\.0\.1:\d+$/)[0]);
    const headers = { "X-VKS-Sites-Gateway": gatewayToken, "X-VKS-Sites-Origin": origin, Cookie: "vks_session=browser" };
    const call = (path, patch) => fetch(new URL(path, url), {
      method: "POST", headers: { ...headers, ...patch }, body: "{}",
    });
    assert.equal((await call("/mcp", { "X-VKS-Site-Mcp-Email": "OWNER@example.test" })).status, 200);
    assert.equal(received[0].path, "/api/v3/site-mcp");
    assert.equal(received[0].headers.authorization, "Bearer " + studioToken);
    assert.equal(received[0].headers.cookie, undefined);
    assert.equal(received[0].headers["x-vks-site-mcp-email"], undefined);
    assert.equal((await call("/mcp", { "X-VKS-Site-Mcp-Email": "viewer@example.test" })).status, 200);
    assert.equal(received[1].headers.authorization, undefined);
    assert.equal((await call("/mcp", { Authorization: "Bearer vks_fixture-explicit-credential" })).status, 200);
    assert.equal(received[2].headers.authorization, "Bearer vks_fixture-explicit-credential");
    assert.equal((await call("/api/v3/site-mcp", {})).status, 404);
    assert.equal((await call("/mcp", { "X-VKS-Sites-Gateway": "invalid" })).status, 403);
    assert.equal((await call("/api/v3/projects/fixture/chatgpt-plan", { "X-VKS-Studio-Proxy": "forged" })).status, 200);
    assert.equal(received[3].headers["x-vks-studio-proxy"], "sites");
    assert.equal(received[3].headers.origin, "http://127.0.0.1:" + studio.address().port);
    await chmod(tokenFile, 0o644);
    assert.equal((await call("/mcp", { "X-VKS-Site-Mcp-Email": "owner@example.test" })).status, 503);
    assert.equal((await call("/api/v5/projects/fixture/versions/workspace", {})).status, 200);
    assert.equal(received[4].path, "/api/v5/projects/fixture/versions/workspace");
    assert.equal((await call("/api/v5/projects/fixture/versions/other", {})).status, 404);
    const file = await fetch(new URL("/api/v1/projects/fixture/exports/job/download", url), { headers });
    assert.equal(file.headers.get("x-vks-file-size"), "4");
    assert.equal(await file.text(), "data");
    const graphRun = "/api/v5/projects/fixture/graph-evolution/runs";
    const fingerprint = '"' + "a".repeat(64) + '"';
    assert.equal((await call(graphRun, { "If-Match": fingerprint, "X-VKS-Graph-Window": "window-id" })).status, 200);
    assert.equal(received[6].headers["if-match"], fingerprint);
    assert.equal(received[6].headers["x-vks-graph-window"], "window-id");
    assert.equal((await call(graphRun + "/internal", {})).status, 404);
    const preview = "/api/v5/projects/fixture/exports/preview";
    assert.equal((await call(preview, { "X-CSRF-Token": "csrf" })).status, 200);
    assert.equal(received[7].path, preview);
    assert.equal(received[7].headers["x-csrf-token"], "csrf");
    assert.equal(received.length, 8);
    const status = "/api/v4/projects/fixture/knowledge/autopilot?analysis_set_id=draft&compact=true&grouped=true";
    assert.equal((await fetch(new URL(status, url), { headers })).status, 200);
    assert.equal(received.at(-1).path, status);
    assert.equal((await call(status, { "X-CSRF-Token": "csrf" })).status, 200);
    assert.equal(received.at(-1).headers["x-csrf-token"], "csrf");
    assert.equal((await fetch(new URL(status, url))).status, 403);
    const json = { Accept: "application/json", Authorization: "Bearer vks_fixture-explicit-credential" };
    const plain = await call("/mcp", json);
    assert.equal(plain.headers.get("content-type"), "application/json");
    assert.equal(await plain.text(), rpc);
    const compressed = await call("/mcp", { ...json, "X-VKS-MCP-Encoding": "gzip" });
    assert.equal(compressed.headers.get("content-type"), "application/vnd.vks.mcp-gzip");
    assert.equal(compressed.headers.get("x-vks-mcp-size"), String(Buffer.byteLength(rpc)));
    assert.equal(compressed.headers.get("content-encoding"), null);
    assert.equal(compressed.headers.get("cache-control"), "no-store");
    assert.equal(received.at(-1).headers["x-vks-mcp-encoding"], undefined);
    const bytes = Buffer.from(await compressed.arrayBuffer());
    assert.ok(bytes.byteLength < Buffer.byteLength(rpc) / 2);
    assert.equal(gunzipSync(bytes).toString(), rpc);
    const structuredContent = { data: { quote: '原文\n"测\\试"🚗'.repeat(5000), active: false, missing: null } };
    const content = [{ type: "text", text: JSON.stringify(structuredContent) }];
    const message = { jsonrpc: "2.0", id: 1, result: { content, structuredContent, isError: false } };
    const canonical = JSON.stringify(message);
    const only = JSON.stringify({ ...message, result: { ...message.result, content: [] } });
    onRead = response => response.writeHead(200, {
      "Content-Type": "application/json", "Content-Length": Buffer.byteLength(only),
      "X-VKS-MCP-Layout": "structured-only",
    }).end(only);
    const direct = await call("/mcp", { ...json, "X-VKS-MCP-Encoding": "gzip", "X-VKS-MCP-Layout": "structured-v2" });
    assert.equal(direct.headers.get("content-type"), packedRpcType);
    assert.equal(direct.headers.get("x-vks-mcp-layout"), null);
    assert.equal(direct.headers.get("x-vks-mcp-full-size"), null);
    assert.equal(Number(direct.headers.get("x-vks-mcp-size")), Buffer.byteLength(only));
    assert.equal(gunzipSync(Buffer.from(await direct.arrayBuffer())).toString(), only);
    onRead = undefined;
    const large = canonical.replaceAll("🚗", "🚗" + "相同的图谱核验记录".repeat(2));
    const text = '{"data": {"quote": ' + JSON.stringify(structuredContent.data.quote) + ', "active": false, "missing": null}}';
    const spaced = JSON.stringify({ ...message, result: { ...message.result, content: [{ type: "text", text }] } });
    for (const [raw, optIn, single, layout = "structured-v1"] of [
      [canonical, true, true],
      [canonical, true, true, "structured-v2"],
      [large, true, true, "structured-v2"],
      [spaced, true, spacedRpcType, "structured-v2"],
      [spaced, true, false],
      [spaced, true, false, "unknown"],
      [spaced.replace("原文", "摘要"), true, false, "structured-v2"],
      [spaced.replace('"id":1', '"id":9007199254740993'), true, false, "structured-v2"],
      [canonical, false, false],
      [canonical.replace('"id":1', '"id":9007199254740993'), true, false],
      [canonical.replace('"id":1', '"id": 1'), true, false],
      [canonical.replace("原文", "摘要"), true, false],
      [canonical.replace('"isError":false', '"isError":true'), true, false],
    ]) {
      rpc = raw;
      const wire = await call("/mcp", {
        ...json, "X-VKS-MCP-Encoding": "gzip", ...(optIn ? { "X-VKS-MCP-Layout": layout } : {}),
      });
      assert.equal(received.at(-1).headers["x-vks-mcp-layout"], undefined);
      const type = single === true ? singleRpcType : single || packedRpcType;
      assert.equal(wire.headers.get("content-type"), type);
      const encoded = Buffer.from(await wire.arrayBuffer());
      const unpacked = gunzipSync(encoded);
      assert.equal(unpacked.length, Number(wire.headers.get("x-vks-mcp-size")));
      if (single) {
        if (raw === large) {
          assert.ok(unpacked.length >= 256 * 1024);
          assert.ok(encoded.length < gzipSync(unpacked, { level: 3 }).length);
        }
        assert.equal(Number(wire.headers.get("x-vks-mcp-full-size")), Buffer.byteLength(raw));
        assert.ok(unpacked.length < Buffer.byteLength(raw) * 0.55);
        assert.ok(Buffer.from(raw).equals(expandRpc(JSON.parse(unpacked), type)));
      } else {
        assert.equal(unpacked.toString(), raw);
      }
    }
    const nonce = crypto.randomUUID();
    const attempt = { "X-VKS-MCP-Attempt": nonce };
    const check = patch => fetch(new URL("/mcp", url), {
      method: "HEAD", headers: { ...headers, ...attempt, ...patch },
    });
    const started = new Promise(resolve => { onRead = resolve; });
    const pending = call("/mcp", { ...json, ...attempt });
    const local = await started;
    const count = received.length;
    try {
      assert.equal(received.at(-1).headers["x-vks-mcp-attempt"], undefined);
      assert.equal((await check({ "X-VKS-Sites-Gateway": "invalid" })).status, 403);
      assert.equal((await check({ "X-VKS-MCP-Attempt": crypto.randomUUID() })).status, 404);
      const active = await check({});
      assert.equal(active.status, 204);
      assert.equal(active.headers.get("x-vks-mcp-active"), nonce);
      assert.equal(active.headers.get("cache-control"), "no-store");
    } finally {
      onRead = null;
      local.writeHead(200).end("ok");
    }
    assert.equal(await (await pending).text(), "ok");
    assert.equal((await check({})).status, 404);
    assert.equal(received.length, count);
    for (const endpoint of ["page", "statistics"]) {
      const path = "/api/v5/projects/fixture/history/" + endpoint;
      assert.equal((await fetch(new URL(path + "?limit=10", url), { headers })).status, 200);
      assert.equal(received.at(-1).path, path + "?limit=10");
      assert.equal((await call(path, {})).status, 404);
    }
  } finally {
    lines.close();
    gateway.kill();
    studio.closeAllConnections();
    await Promise.all([once(gateway, "exit"), new Promise((resolve) => studio.close(resolve))]);
    await rm(tmp, { recursive: true, force: true });
  }
});
