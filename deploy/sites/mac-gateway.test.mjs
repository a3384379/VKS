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
import { fileURLToPath } from "node:url";

test("Mac gateway maps only the configured Site owner to a project credential", { timeout: 15000 }, async () => {
  const tmp = await mkdtemp(join(tmpdir(), "vks-mcp-gateway-"));
  const tokenFile = join(tmp, "credential");
  const gatewayToken = "fixture-shared-gateway-key-at-least-32";
  const studioToken = "vks_fixture-project-editor-token";
  const origin = "https://studio.example.test";
  const received = [];
  const studio = createServer((request, response) => {
    received.push({ path: request.url, headers: request.headers });
    request.resume();
    request.on("end", () => {
      if (request.url.endsWith("/download")) {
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

test("device ingress is opt-in, isolated from Site credentials, and confined to sync", { timeout: 15000 }, async () => {
  const received = [];
  const studio = createServer((request, response) => {
    received.push(request.headers);
    request.resume();
    request.on("end", () => response.writeHead(200).end());
  }).listen(0, "127.0.0.1");
  await once(studio, "listening");
  const path = "/api/v3/collector/12345678-1234-1234-1234-123456789abc/";
  const token = "Bearer vks_device_" + "a".repeat(64);
  try {
    for (const enabled of ["0", "1"]) {
      const gateway = spawn(process.execPath, [fileURLToPath(new URL("./mac-gateway.mjs", import.meta.url))], {
        env: { ...process.env, VKS_SITES_GATEWAY_TOKEN: "b".repeat(48), VKS_SITES_ORIGINS: "https://site.test",
          VKS_SITES_GATEWAY_PORT: "0", VKS_STUDIO_PORT: String(studio.address().port), VKS_RESIDENT_SYNC: enabled },
        stdio: ["ignore", "pipe", "inherit"],
      });
      const lines = createInterface({ input: gateway.stdout });
      try {
        const [line] = await once(lines, "line");
        const url = line.match(/http:\/\/127\.0\.0\.1:\d+$/)[0];
        const post = (suffix, extra = {}) => fetch(url + suffix, {
          method: "POST", body: "{}", headers: { Authorization: token, ...extra },
        });
        assert.equal((await post("/api/v1/projects")).status, 403);
        assert.equal((await post(path + "heartbeat?x=1")).status, 403);
        assert.equal((await post(path + "command")).status, 403);
        if (enabled === "0") {
          assert.equal((await post(path + "heartbeat")).status, 403);
          continue;
        }
        assert.equal((await post(path + "heartbeat", { Cookie: "vks_session=browser" })).status, 401);
        assert.equal((await post(path + "heartbeat", { Authorization: "Bearer browser" })).status, 401);
        const code = "Bearer vks_pair_" + "a".repeat(48);
        assert.equal((await post(path + "pair")).status, 401);
        assert.equal((await post(path + "heartbeat", { Authorization: code })).status, 401);
        assert.equal((await post(path + "pair", { Authorization: code })).status, 200);
        assert.equal(received.at(-1).authorization, code);
        for (const action of ["heartbeat", "preview", "upload", "apply"]) {
          const response = await post(path + action, { "X-VKS-Lease": "lease", "X-CSRF-Token": "forged" });
          assert.equal(response.status, 200);
          assert.equal(received.at(-1).authorization, token);
          assert.equal(received.at(-1)["x-vks-lease"], "lease");
          assert.equal(received.at(-1)["x-csrf-token"], undefined);
        }
      } finally {
        lines.close();
        gateway.kill();
        await once(gateway, "exit");
      }
    }
    assert.equal(received.length, 5);
  } finally {
    studio.closeAllConnections();
    studio.close();
  }
});
