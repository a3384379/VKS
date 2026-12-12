import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";
import { build, createServer, loadConfigFromFile } from "vite";

const root = fileURLToPath(new URL("../../../", import.meta.url));
const src = "/packages/markdown-runtime/src/";
let server,
  cacheDir,
  extractDefinitions,
  mergeDefinitions,
  loadReferenceDefinitions;

before(async () => {
  cacheDir = await mkdtemp(join(tmpdir(), "vks-reference-"));
  server = await createServer({
    root,
    configFile: false,
    cacheDir,
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, ws: false },
  });
  ({ extractDefinitions, mergeDefinitions } = await server.ssrLoadModule(
    src + "referenceDefinitions.ts",
  ));
  ({ loadReferenceDefinitions } = await server.ssrLoadModule(
    src + "referenceCache.ts",
  ));
});

after(async () => {
  await server?.close();
  if (cacheDir) await rm(cacheDir, { recursive: true, force: true });
});

const signal = new AbortController().signal;
const base =
  "[1]: https://example.invalid/ref\n\n[^n]: ![图][img]\n\n[img]: image.png";
const large = "段落内容。".repeat(7000) + "\n\n" + base;

test("merge keeps numeric targets, footnotes, image sources and conflict boundaries", () => {
  const a = extractDefinitions(base);
  const b = extractDefinitions("Other chapter.\n\n" + base);
  const different = extractDefinitions("[1]: https://example.invalid/conflict");
  assert.equal(mergeDefinitions([a, b]), base);
  assert.equal(
    mergeDefinitions([a, different, b]),
    base.slice(base.indexOf("[^n]")),
  );
  assert.equal(mergeDefinitions([a]), base);
  assert.equal(
    mergeDefinitions([extractDefinitions("```\n" + base + "\n```")]),
    "",
  );
});

test("cache deduplicates revisions, rechecks loading, isolates permission and selection scopes", async (t) => {
  let loads = 0;
  let denied = false;
  let parses = 0;
  const load = async () => {
    loads++;
    if (denied) throw new Error("not authorized");
    return large;
  };
  t.after(() => {
    delete globalThis.Worker;
  });
  globalThis.Worker = class {
    postMessage(sources) {
      parses += sources.length;
      this.onmessage({ data: sources.map(extractDefinitions) });
    }
    terminate() {}
  };
  const first = await loadReferenceDefinitions(
    load,
    "draft",
    ["doc", "doc"],
    signal,
  );
  assert.equal(mergeDefinitions(first.values()), base);
  assert.equal(loads, 1);
  assert.equal(parses, 1);
  await loadReferenceDefinitions(load, "draft", ["doc"], signal);
  assert.equal(loads, 2);
  assert.equal(parses, 1);
  await loadReferenceDefinitions(load, "draft-next", ["doc"], signal);
  await loadReferenceDefinitions(async () => large, "draft", ["doc"], signal);
  assert.equal(parses, 3);
  denied = true;
  assert.equal(
    (await loadReferenceDefinitions(load, "draft", ["doc"], signal)).size,
    0,
  );
  assert.equal(
    (
      await loadReferenceDefinitions(
        async () => "[1]".repeat(20000),
        "draft",
        ["doc"],
        signal,
      )
    ).size,
    0,
  );
  assert.equal(parses, 3);
});

test("switching detail cancels a pending worker and worker errors use the identical parser", async (t) => {
  const abort = new AbortController();
  let terminated = 0;
  t.after(() => {
    delete globalThis.Worker;
  });
  globalThis.Worker = class {
    postMessage() {
      if (!abort.signal.aborted) abort.abort();
      else this.onerror();
    }
    terminate() {
      terminated++;
    }
  };
  const load = async () => large;
  assert.equal(
    (await loadReferenceDefinitions(load, "draft", ["doc"], abort.signal)).size,
    0,
  );
  const fallback = await loadReferenceDefinitions(
    load,
    "draft",
    ["doc"],
    signal,
  );
  assert.equal(terminated, 2);
  assert.equal(mergeDefinitions(fallback.values()), base);
});

test("production definition worker executes without DOM and matches the renderer", async () => {
  const { config } = await loadConfigFromFile(
    { mode: "production", command: "build" },
    join(root, "apps/studio/vite.config.ts"),
  );
  const { output } = await build({
    root,
    cacheDir,
    configFile: false,
    worker: config.worker,
    logLevel: "silent",
    build: {
      write: false,
      rollupOptions: { input: join(root, src, "referenceCache.ts") },
    },
  });
  const worker = output.find(({ fileName }) =>
    fileName.includes("referenceDefinitions.worker"),
  );
  assert.ok(worker);
  let result;
  const self = {
    postMessage(value) {
      result = value;
    },
  };
  runInNewContext(worker.source, { self }, { timeout: 5000 });
  const input = base + "\n\n[字符]: ./example 'A&amp;B'";
  self.onmessage({ data: [input] });
  assert.deepEqual(structuredClone(result[0]), extractDefinitions(input));
});
