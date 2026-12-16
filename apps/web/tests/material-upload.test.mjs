import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

// Exercise the hosted uploader without real files, timers or network traffic.
const bundle = await build({
  entryPoints: [fileURLToPath(new URL("../../studio/src/materialUpload.ts", import.meta.url))],
  bundle: true, write: false, format: "esm", platform: "node",
  banner: { js: "const document = { querySelector: () => ({}) };" },
});
const { uploadMaterialFiles } = await import("data:text/javascript;base64," +
  Buffer.from(bundle.outputFiles[0].text).toString("base64"));
const block = 128 * 1024;
const file = new File([new Uint8Array(8 * block)], "manual.html");

function setup(t, window, put) {
  const controller = new AbortController();
  const log = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    if (init.method === "POST") {
      assert.match(path, /upload-sessions\?resumable=true$/);
      return Response.json({ data: { upload_url: "/api/v1/part", artifact_id: "test",
        received_bytes: block, part_window: window, part_limit: 2 * block } });
    }
    const params = new URL(path, "https://studio.test").searchParams;
    return put(Number(params.get("offset")), params.get("previous_offset"), init.signal);
  });
  const running = uploadMaterialFiles("test", [file], controller.signal, text => log.push(text));
  return { controller, running, log };
}

function ack(received_bytes) {
  return Response.json({ data: { received_bytes, complete: received_bytes === file.size } });
}

test("resume uses exact contiguous prefix and old servers only receive serial blocks", async t => {
  const offsets = [];
  const { running, log } = setup(t, undefined, (offset, previous) => {
    assert.equal(previous, null);
    offsets.push(offset);
    return ack(Math.min(file.size, offset + 2 * block));
  });
  assert.deepEqual(await running, ["test"]);
  assert.deepEqual(offsets, [1, 3, 5, 7].map(n => n * block));
  assert.ok(log.some(line => line.startsWith("正在续传")));
});

test("pipeline refills only one slot, tolerates delayed acknowledgement and cancels both requests", async t => {
  const seen = new Map();
  let ready;
  const filled = new Promise(resolve => { ready = resolve; });
  const { controller, running } = setup(t, 2, (offset, previous, signal) => {
    if (offset === block) return ack(3 * block);
    if (offset === 3 * block) assert.equal(previous, null);
    else assert.equal(Number(previous), offset - 2 * block);
    return new Promise((resolve, reject) => {
      signal.addEventListener("abort", () => reject(signal.reason), {once:true});
      seen.set(offset, { resolve, signal });
      if (seen.has(3 * block) && seen.has(5 * block)) seen.get(3 * block).resolve(ack(5 * block));
      if (seen.has(7 * block)) ready();
    });
  });
  await filled;
  controller.abort();
  await assert.rejects(running, { name: "AbortError" });
  assert.equal(seen.size, 3);
  assert.ok(seen.get(5 * block).signal.aborted && seen.get(7 * block).signal.aborted);
});

test("a missing prefix retries the successor only", async t => {
  const attempts = [];
  const { running } = setup(t, 2, (offset, previous) => {
    attempts.push(offset / block);
    if (offset === 5 * block && previous !== null)
      return Response.json({error: {code: "VKS_UPLOAD_PREFIX_PENDING"}}, {status: 409});
    return ack(Math.min(file.size, offset + 2 * block));
  });
  assert.deepEqual(await running, ["test"]);
  assert.equal(attempts.filter(n => n === 5).length, 2);
  assert.deepEqual(attempts.filter(n => n !== 5).sort(), [1, 3, 7]);
});

test("a slow Site backs off to one request and later regains throughput", async t => {
  let now = 0;
  t.mock.method(performance, "now", () => now);
  const parts = [];
  const { running } = setup(t, 2, (offset, previous) => {
    parts.push({ offset, previous });
    const slow = offset === block;
    now += slow ? 9200 : 1600;
    const amount = offset === 3 * block ? block : 2 * block;
    return ack(Math.min(file.size, offset + amount));
  });
  await running;
  assert.deepEqual(parts.slice(0, 2).map(p => p.previous), [null, null]);
  assert.deepEqual(parts.slice(0, 2).map(p => p.offset), [block, 3 * block]);
  // Concurrent gzip can finish in either order. Verify the contiguous chain
  // and the restored pipeline through the predecessor sent to the server.
  assert.deepEqual(parts.slice(2).sort((a, b) => a.offset - b.offset), [
    { offset: 4 * block, previous: null },
    { offset: 6 * block, previous: String(4 * block) },
  ]);
});
