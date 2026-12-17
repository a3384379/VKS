import "../../scripts/test-temp.mjs";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { cp, mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { promisify } from "node:util";

const run = promisify(execFile);
const root = fileURLToPath(new URL("../..", import.meta.url));

test("migrates the legacy staged build and keeps one previous generation", async () => {
  const temp = await mkdtemp(join(tmpdir(), "vks-sites-stage-"));
  try {
    const source = join(temp, "source");
    const scripts = join(source, "deploy/sites");
    const built = join(source, "apps/studio/dist");
    const site = join(temp, "site");
    const client = join(site, "client");
    await Promise.all([scripts, join(built, ".vite"), join(built, "assets"), join(site, ".openai"), join(client, "assets")]
      .map((path) => mkdir(path, { recursive: true })));
    for (const item of ["stage.mjs", "build.mjs", "worker.mjs", "studio-cache.js"]) {
      await cp(join(root, "deploy/sites", item), join(scripts, item));
    }
    for (const item of ["node_modules", "packages", "services"]) {
      await symlink(join(root, item), join(source, item), "junction");
    }
    await writeFile(join(site, ".openai/hosting.json"), '{"project_id":"synthetic-site"}');
    await writeFile(join(client, "index.html"), '<meta name="vks-hosted-studio" content="1">');
    for (const page of ["index.html", "diagram-frame.html"]) {
      await writeFile(join(built, page), "<html><head></head></html>");
    }
    const legacyChunk = "workspace-a1234567.js";
    const legacyEngine = "vks-diagram-mermaid-1234567812345678.js";
    const unversioned = "workspace.js";
    for (const file of [legacyChunk, legacyEngine, unversioned]) {
      await writeFile(join(client, "assets", file), "legacy");
    }
    const stage = async () => {
      await run(process.execPath, [join(scripts, "stage.mjs"), site]);
      await run(process.execPath, ["build.mjs"], { cwd: site });
      return JSON.parse(await readFile(join(site, "studio-assets.json"), "utf8"));
    };
    const compile = async (file) => {
      await writeFile(join(built, "assets", file), "current");
      await writeFile(join(built, ".vite/manifest.json"), JSON.stringify({ "index.html": { file: "assets/" + file } }));
    };

    const first = "workspace-b1234567.js";
    const worker = "handbookDelta.worker-d1234567.js";
    await writeFile(join(built, "assets", worker), "worker");
    await compile(first);
    const modern = await stage();
    assert.deepEqual(JSON.parse(await readFile(join(site, ".openai/hosting.json"), "utf8")).capabilities, ["mcp"]);
    assert.ok(modern.current.includes("/assets/" + worker));
    const cacheScript = await readFile(join(site, "dist/client/studio-cache.js"), "utf8");
    assert.ok(cacheScript.includes("/assets/" + first));
    for (const path of [legacyChunk, worker, legacyEngine, "index.html"]) assert.ok(!cacheScript.includes(path));
    assert.deepEqual(modern.previous, ["/assets/" + legacyEngine, "/assets/" + legacyChunk]);
    for (const file of [legacyChunk, legacyEngine, first]) {
      assert.ok((await stat(join(site, "dist/client/assets", file))).isFile());
    }
    assert.deepEqual(await stage(), modern);
    await assert.rejects(stat(join(site, "dist/client/assets", unversioned)), { code: "ENOENT" });
    const builtWorker = (await import(pathToFileURL(join(site, "dist/server/index.js")))).default;
    const legacyPath = "https://example.test/assets/" + legacyChunk;
    const assets = { ASSETS: { fetch: async () => new Response("legacy") } };
    assert.equal((await builtWorker.fetch(new Request(legacyPath), assets)).status, 401);
    const authorized = new Request(legacyPath, { headers: { "oai-authenticated-user-id": "owner" } });
    assert.equal((await builtWorker.fetch(authorized, assets)).headers.get("cache-control"), "private, max-age=31536000, immutable");

    await cp(join(built, "index.html"), join(client, "index.html"));
    await assert.rejects(run(process.execPath, ["build.mjs"], { cwd: site }), /Studio Site 缺少托管入口标记/);

    await rm(join(built, "assets", first));
    await rm(join(built, "assets", worker));
    await compile("workspace-c1234567.js");
    const next = await stage();
    assert.deepEqual(next.previous, ["/assets/" + worker, "/assets/" + first]);
    assert.ok((await stat(join(site, "dist/client/assets", worker))).isFile());
    for (const file of [legacyChunk, legacyEngine]) {
      await assert.rejects(stat(join(site, "dist/client/assets", file)), { code: "ENOENT" });
    }
  } finally {
    await rm(temp, { recursive: true, force: true });
  }
});
