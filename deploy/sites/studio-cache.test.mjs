import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { runInNewContext } from "node:vm";

const origin = "https://studio.example";
const asset = "/assets/main-abcdef12.js";
const source = await readFile(new URL("./studio-cache.js", import.meta.url), "utf8");

function setup() {
  const events = {};
  const entries = new Map();
  const cache = {
    match: async key => entries.get(key)?.clone(),
    put: async (key, value) => entries.set(key, value),
    keys: async () => [...entries.keys()].map(key => new Request(key)),
    delete: async key => entries.delete(key.url),
  };
  let calls = 0;
  const digest = createHash("sha256").update("code").digest("base64");
  const install = runInNewContext(source + "\ninstallStudioCache", {
    self: { location: { origin }, clients: { claim: async () => {} }, addEventListener: (k, fn) => events[k] = fn },
    URL, Response, crypto, btoa, caches: { open: async () => cache },
    fetch: async (request, options) => {
      if (typeof request === "string") {
        assert.equal(options.cache, "only-if-cached");
        assert.equal(options.mode, "same-origin");
        assert.equal(request, origin + asset);
      }
      calls++;
      const response = new Response(request.body ?? "code", {
        status: request.status ?? 200, headers: { "Content-Type": "text/javascript", ...request.responseHeaders },
      });
      Object.defineProperty(response, "type", { value: "basic" });
      const clone = response.clone.bind(response);
      response.clone = () => Object.defineProperty(clone(), "type", { value: "basic" });
      return response;
    },
  });
  install({ [asset]: digest });
  const request = async (path, changes, clientId = "page") => {
    let response, saved;
    events.fetch({ clientId, request: {
      method: "GET", url: new URL(path, origin).href, destination: "script", headers: new Headers(), ...changes,
    }, respondWith(p) { response = p; }, waitUntil(p) { saved = p; } });
    await saved;
    return response;
  };
  const warm = (paths, from = origin) => {
    let saved;
    events.message({ data: { type: "warm-static", paths }, origin: from, waitUntil(p) { saved = p; } });
    return saved;
  };
  return { entries, request, warm, calls: () => calls, activate: () => events.activate({ waitUntil: p => p }) };
}

test("only verified Studio assets persist, and obsolete files are evicted", async () => {
  const s = setup();
  for (const opts of [{ status: 401 }, { body: "wrong code" }, { responseHeaders: { "Content-Type": "text/html" } },
    { responseHeaders: { "Cache-Control": "no-store" } }]) {
    const response = await s.request(asset, opts);
    assert.equal(response.status, opts.status ?? 200);
    assert.equal(s.entries.size, 0);
  }
  for (let i = 0; i < 2; i++) {
    assert.equal(await (await s.request(asset)).text(), "code");
  }
  assert.equal(s.calls(), 5);
  assert.deepEqual([...s.entries.keys()], [origin + asset]);
  s.entries.set(origin + "/assets/old-12345678.js", new Response("old"));
  await s.activate();
  assert.deepEqual([...s.entries.keys()], [origin + asset]);
});

test("documents, API, unknown assets, and non-standard requests always use the network", async () => {
  const s = setup();
  for (const path of ["/", "/api/v1/auth/session", "/assets/other.js", asset + "?v=1", "https://other.example" + asset]) {
    assert.equal(await s.request(path), undefined);
  }
  for (const options of [{ destination: "document" }, { method: "POST" }, { cache: "reload" },
    { headers: new Headers({ Range: "bytes=0-2" }) }, { headers: new Headers({ Authorization: "fixture" }) }]) {
    assert.equal(await s.request(asset, options), undefined);
  }
  assert.equal(await s.request(asset, {}, ""), undefined);
  assert.equal(s.calls(), 0);
});

test("warmup only reads the local HTTP cache for allowed same-origin paths", async () => {
  const s = setup();
  await s.warm([asset], "https://other.example");
  assert.equal(s.calls(), 0);
  await s.warm([asset, asset, "/api/v1/auth/session", "/assets/unknown.js"]);
  assert.equal(s.calls(), 1);
  assert.equal(await (await s.request(asset)).text(), "code");
  assert.equal(s.calls(), 1);
});
