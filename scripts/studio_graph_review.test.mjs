import assert from "node:assert/strict";
import { test } from "node:test";
import { createStudioGraphReviewer, readStudioGraphReview } from "./studio_graph_review.mjs";

function fixture(change = () => {}) {
  const workspace = { analysis_set_id: "draft", selection_version: 42 };
  const gaps = Array.from({ length: 6 }, (_, i) => ({ gap_id: String(i), status: "待验证" }));
  const calls = [];
  let active = 0, peak = 0, reads = 0;
  const run = async (name, args) => {
    assert.equal(args.project_id, "project");
    calls.push(name);
    peak = Math.max(peak, ++active);
    await new Promise(resolve => setImmediate(resolve));
    active--;
    let data = { ...workspace };
    const meta = { graph_read_sequence: 12 };
    if (name === "list_business_graphs") {
      assert.equal(args.analysis_set_id, "draft");
      assert.equal(args.view, "review");
      const module = { graph_key: "key", source_release_id: "source", gaps: structuredClone(gaps) };
      data = { analysis_set_id: "draft", view: "review", modules: [module] };
      reads++;
    }
    if (name === "get_business_graph_gap") {
      assert.equal(args.analysis_set_id, "draft");
      data = { gap_id: args.gap_id };
    }
    if (name === "get_business_graph_authoring") {
      assert.equal(args.release_id, "source");
      data = { ...args };
    }
    change({ name, data, meta, reads });
    return { structuredContent: { data, meta } };
  };
  const options = { projectId: "project", reviewIndex: true, select: () => ({
    gaps: gaps.map(g => ({ graph_key: "key", gap_id: g.gap_id })), authoringGraphKey: "key",
  }) };
  return { run, options, calls, peak: () => peak };
}

test("bounds independent reads, preserves target order and rechecks after all details", async () => {
  const { run, options, calls, peak } = fixture();
  const result = await readStudioGraphReview(run, options);
  assert.equal(peak(), 4);
  assert.deepEqual(calls, [
    "open_workspace", "list_workspace_documents", "list_business_graphs",
    ...Array(6).fill("get_business_graph_gap"), "get_business_graph_authoring", "list_business_graphs",
  ]);
  assert.deepEqual(result.details.map(g => g.gap_id), ["0", "1", "2", "3", "4", "5"]);
  assert.equal(result.sequence, 12);
});

test("rejects mixed workspace, selection, assessment, hold, source release or sequence", async () => {
  for (const mutate of [
    ({ data }) => { data.analysis_set_id = "other"; },
    ({ data }) => { data.modules[0].gaps[0].assessment_state = { assessment_id: "new" }; },
    ({ data }) => { data.modules[0].gaps[0].review_hold = "uncertain_send"; },
    ({ data }) => { data.modules[0].source_release_id = "other"; },
    ({ meta }) => { meta.graph_read_sequence++; },
  ]) {
    const { run, options } = fixture(row => { if (row.reads === 2) mutate(row); });
    await assert.rejects(readStudioGraphReview(run, options), /发生变化/);
  }
  const { run, options, calls } = fixture(({ name, data }) => {
    if (name === "list_workspace_documents") data.selection_version++;
  });
  await assert.rejects(readStudioGraphReview(run, options), /发生变化/);
  assert.equal(calls.length, 3);
});

test("does not read unrelated targets or retry failed calls", async () => {
  const { run, options, calls } = fixture();
  options.select = () => ({ gaps: [{ graph_key: "other", gap_id: "0" }] });
  await assert.rejects(readStudioGraphReview(run, options), /不在当前/);
  assert.equal(calls.length, 3);
  let attempts = 0;
  const denied = async () => {
    attempts++;
    return { isError: true, structuredContent: { error: { code: "VKS_FORBIDDEN" } } };
  };
  await assert.rejects(readStudioGraphReview(denied, options), /读取失败/);
  assert.equal(attempts, 1);
});

test("a pinned review bypasses workspace opening and reads current permissions", async () => {
  const { run, options, calls } = fixture(({ name, data }) => {
    if (name === "list_workspace_documents") data.editable = false;
  });
  const checkpoint = { project_id: "project", analysis_set_id: "draft", selection_version: 42, editable: true };
  const result = await readStudioGraphReview(run, { ...options, checkpoint });
  assert.deepEqual(result.workspace, { analysis_set_id: "draft", selection_version: 42, editable: false });
  assert.deepEqual(calls, [
    "list_workspace_documents", "list_business_graphs", ...Array(6).fill("get_business_graph_gap"),
    "get_business_graph_authoring", "list_business_graphs",
  ]);
  assert.equal(result.sequence, 12);
});

test("invalid or stale checkpoints and read failures never fall back to opening a draft", async () => {
  const checkpoint = { project_id: "project", analysis_set_id: "draft", selection_version: 42 };
  const { run, options, calls } = fixture();
  for (const bad of [null, {}, { ...checkpoint, project_id: "other" }, { ...checkpoint, analysis_set_id: "" },
    { ...checkpoint, selection_version: "42" }, { ...checkpoint, selection_version: -1 }]) {
    await assert.rejects(readStudioGraphReview(run, { ...options, checkpoint: bad }), /断点/);
  }
  assert.deepEqual(calls, []);
  await assert.rejects(readStudioGraphReview(run, {
    ...options, checkpoint: { ...checkpoint, selection_version: 41 },
  }), /发生变化/);
  assert.deepEqual(calls, ["list_workspace_documents", "list_business_graphs"]);
  const failed = async name => {
    assert.notEqual(name, "open_workspace");
    return { isError: true, structuredContent: { error: { code: "VKS_DEPENDENCY_UNAVAILABLE" } } };
  };
  await assert.rejects(readStudioGraphReview(failed, { ...options, checkpoint }), /读取失败/);
});

const digest = "7".repeat(64);

function batched(change = () => {}) {
  const { run, options, calls } = fixture();
  const checkpoint = { project_id: "project", analysis_set_id: "draft", selection_version: 42 };
  const { select, ...scope } = options;
  const requests = [];
  async function read(name, args) {
    const response = await run(name, args);
    if (name !== "list_business_graphs") return response;
    requests.push(args);
    const reply = response.structuredContent;
    const module = reply.data.modules[0];
    reply.meta.graph_read_digest = digest;
    reply.meta.graph_review_batch = true;
    if (args.if_graph_digest) reply.data = { analysis_set_id: "draft", unchanged: true, graph_read_digest: digest };
    if (args.review_batch) {
      reply.review_batch = {
        documents: { analysis_set_id: "draft", selection_version: 42, editable: true, documents: [] },
        details: args.review_batch.gaps.map(({ graph_key, gap_id }) => ({
          graph_key, gap: { ...module.gaps.find(g => g.gap_id === gap_id), round: requests.length },
        })),
        ...(args.review_batch.authoring_graph_key ? { authoring: { graph_key: "key", release_id: "source" } } : {}),
      };
      change(reply);
    }
    return response;
  }
  return { read, requests, calls, options: { ...scope, checkpoint, targets: select() }, dynamic: { ...options, checkpoint } };
}

test("only opted-in batches require structured replies, without retrying text-only responses", async () => {
  const { read, requests, options, dynamic } = batched();
  const full = await readStudioGraphReview(read, options);
  assert.equal(requests[0].structured_only, undefined);
  const structured = await readStudioGraphReview(read, { ...dynamic, structuredOnly: true });
  assert.equal(requests[1].structured_only, undefined);
  assert.equal(requests[2].structured_only, true);
  assert.deepEqual(structured.overview, full.overview);
  await assert.rejects(readStudioGraphReview(async (name, args) => {
    const response = await read(name, args);
    return { content: [{ type: "text", text: JSON.stringify(response.structuredContent) }] };
  }, { ...options, structuredOnly: true }), /结构化/);
  assert.equal(requests.length, 4);
});

test("pinned targets use one fresh snapshot per call, including digest hits", async () => {
  const { read, calls, options, requests } = batched();
  const reviewer = createStudioGraphReviewer(read);
  const first = await reviewer.read(options);
  first.overview.modules[0].gaps[1].status = "mutated";
  const second = await reviewer.read({ ...options, targets: { gaps: options.targets.gaps.slice(1, 3).reverse() } });
  assert.deepEqual(calls, ["list_business_graphs", "list_business_graphs"]);
  assert.equal(requests[0].if_graph_digest, undefined);
  assert.equal(requests[0].review_batch.selection_version, 42);
  assert.equal(requests[1].if_graph_digest, digest);
  assert.equal(second.overview.modules[0].gaps[1].status, "待验证");
  assert.deepEqual(second.details.map(g => [g.gap_id, g.round]), [["2", 2], ["1", 2]]);
  assert.equal(second.authoring, undefined);
  assert.equal(first.authoring.release_id, "source");
  reviewer.clear();
  await reviewer.read(options);
  assert.equal(requests[2].if_graph_digest, undefined);
});

test("dynamic selection uses advertised batches only after the authorized first read", async () => {
  const { read, calls, dynamic, requests } = batched();
  const out = await readStudioGraphReview(read, dynamic);
  assert.deepEqual(calls, ["list_workspace_documents", "list_business_graphs", "list_business_graphs"]);
  assert.equal(requests[1].if_graph_digest, digest);
  assert.equal(out.details.length, 6);
  const mismatch = batched(reply => { reply.meta.graph_read_sequence++; });
  await assert.rejects(readStudioGraphReview(mismatch.read, mismatch.dynamic), /发生变化/);
});

test("reject stale, incomplete, out-of-order and unscoped batches without opening or retrying", async () => {
  const { read, calls, options } = batched();
  for (const overrides of [
    { checkpoint: undefined }, { select: () => {} }, { targets: { gaps: [] } },
    { targets: { gaps: [...options.targets.gaps, options.targets.gaps[0]] } },
    { targets: { gaps: [...options.targets.gaps, ...options.targets.gaps] } },
  ]) await assert.rejects(readStudioGraphReview(read, { ...options, ...overrides }));
  assert.deepEqual(calls, []);
  for (const mutate of [
    r => { delete r.review_batch; }, r => { delete r.meta.graph_read_digest; },
    r => { r.review_batch.documents.selection_version++; },
    r => { r.review_batch.documents.analysis_set_id = "wrong"; },
    r => { r.review_batch.details.pop(); }, r => { r.review_batch.details.reverse(); },
    r => { r.review_batch.details[0].graph_key = "other"; },
    r => { r.review_batch.details[0].gap.review_hold = "inflight"; },
    r => { r.review_batch.authoring.release_id = "other"; },
  ]) {
    const broken = batched(mutate);
    await assert.rejects(readStudioGraphReview(broken.read, options), /发生变化/);
    assert.deepEqual(broken.calls, ["list_business_graphs"]);
  }
});

function conditional(change = () => {}) {
  const { run, options } = fixture();
  const requests = [];
  async function read(name, args) {
    const response = await run(name, args);
    if (name !== "list_business_graphs") {
      assert.equal(Object.hasOwn(args, "if_graph_digest"), false);
      return response;
    }
    requests.push(args);
    const reply = response.structuredContent;
    reply.meta.graph_read_digest = digest;
    if (requests.length === 2) {
      reply.data = { analysis_set_id: "draft", unchanged: true, graph_read_digest: digest };
      change(reply);
    }
    return response;
  }
  return { read, options, requests };
}

test("only the recheck is conditional and the selector cannot change the verified result", async () => {
  const { read, options, requests } = conditional();
  const result = await readStudioGraphReview(read, {
    ...options, select: graph => {
      graph.modules[0].gaps[0].status = "edited";
      return options.select();
    },
  });
  assert.equal(requests.length, 2);
  assert.equal(Object.hasOwn(requests[0], "if_graph_digest"), false);
  assert.deepEqual(requests[1], { ...requests[0], if_graph_digest: digest });
  assert.equal(result.overview.modules[0].gaps[0].status, "待验证");
  assert.equal(result.details.length, 6);
  assert.equal(result.sequence, 12);
});

test("a partial, mixed or mismatched unchanged response never authorizes reuse", async () => {
  for (const change of [
    p => { delete p.meta; },
    p => { delete p.meta.graph_read_digest; },
    p => { p.meta.graph_read_sequence++; },
    p => { p.data.graph_read_digest = "a".repeat(64); },
    p => { p.data.analysis_set_id = "another"; },
    p => { p.data.modules = []; },
    p => { p.data.unchanged = false; },
  ]) {
    const { read, options } = conditional(change);
    await assert.rejects(readStudioGraphReview(read, options), /发生变化/);
  }
});

test("a digest change invalidates an otherwise identical full recheck", async () => {
  const { run, options } = fixture(({ name, reads, meta }) => {
    if (name === "list_business_graphs") meta.graph_read_digest = (reads === 1 ? "a" : "b").repeat(64);
  });
  await assert.rejects(readStudioGraphReview(run, options), /发生变化/);
});

function session() {
  const { run, options } = fixture();
  const state = { requests: [], token: digest, sequence: 12, status: "待验证" };
  const reviewer = createStudioGraphReviewer(async (name, args) => {
    const reply = await run(name, args);
    if (name !== "list_business_graphs") return reply;
    state.requests.push(args.if_graph_digest);
    if (state.denied) return { isError: true, structuredContent: { error: { code: "VKS_FORBIDDEN" } } };
    const payload = reply.structuredContent;
    payload.meta = { graph_read_digest: state.token, graph_read_sequence: state.sequence };
    if (args.if_graph_digest === state.token) {
      payload.data = { analysis_set_id: "draft", unchanged: true, graph_read_digest: state.token };
    } else {
      payload.data.modules[0].gaps[0].status = state.status;
    }
    return reply;
  });
  return { reviewer, options, state };
}

test("a session revalidates both reads and refreshes a change before selecting", async () => {
  const { reviewer, options, state } = session();
  const first = await reviewer.read(options);
  first.overview.modules.length = 0;
  const second = await reviewer.read(options);
  assert.equal(second.overview.modules.length, 1);
  state.token = "b".repeat(64);
  state.status = "已核实";
  // A policy change does not need to advance the commit sequence.
  const refreshed = await reviewer.read({
    ...options, select: data => {
      assert.equal(data.modules[0].gaps[0].status, "已核实");
      return options.select();
    },
  });
  assert.equal(refreshed.overview.modules[0].gaps[0].status, "已核实");
  reviewer.clear();
  await reviewer.read(options);
  assert.deepEqual(state.requests, [undefined, digest, digest, digest, digest, state.token, undefined, state.token]);
});

test("a denied read, an inconsistent sequence or a concurrent clear discards the retained graph", async () => {
  const { reviewer, options, state } = session();
  await reviewer.read(options);
  state.denied = true;
  await assert.rejects(reviewer.read(options), /读取失败/);
  state.denied = false;
  await reviewer.read(options);
  assert.equal(state.requests.at(-2), undefined);
  state.sequence++;
  await assert.rejects(reviewer.read(options), /发生变化/);
  const pending = reviewer.read(options);
  reviewer.clear();
  await pending;
  await reviewer.read(options);
  assert.deepEqual(state.requests.slice(-4), [undefined, digest, undefined, digest]);
});

test("a reviewer never retains an oversized graph or a legacy response across calls", async () => {
  const { reviewer, options, state } = session();
  state.status = "x".repeat(2 * 1024 * 1024);
  await reviewer.read(options);
  await reviewer.read(options);
  assert.equal(state.requests.at(-2), undefined);
  const { run } = fixture();
  const legacy = createStudioGraphReviewer((name, args) => {
    assert.equal(Object.hasOwn(args, "if_graph_digest"), false);
    return run(name, args);
  });
  await legacy.read(options);
  await legacy.read(options);
});

test("changing workspace, project, selection or view never sends a previous session digest", async () => {
  const initial = { project_id: "project", analysis_set_id: "draft", selection_version: 42 };
  for (const change of [
    { project_id: "another" }, { analysis_set_id: "other" }, { selection_version: 43 }, { full: true },
  ]) {
    const { run, options } = fixture();
    let primed = false;
    const requests = [];
    const client = createStudioGraphReviewer(async (name, args) => {
      if (primed) {
        if (name === "list_business_graphs") requests.push(args);
        return { isError: true, structuredContent: { error: { code: "VKS_FORBIDDEN" } } };
      }
      const response = await run(name, args);
      if (name === "list_business_graphs") {
        const p = response.structuredContent;
        p.meta.graph_read_digest = digest;
        if (args.if_graph_digest) p.data = { analysis_set_id: "draft", unchanged: true, graph_read_digest: digest };
      }
      return response;
    });
    await client.read({ ...options, checkpoint: initial });
    primed = true;
    const checkpoint = { ...initial, ...change };
    await assert.rejects(client.read({
      ...options, projectId: checkpoint.project_id, checkpoint, reviewIndex: !change.full,
    }), /读取失败/);
    assert.equal(requests.length, 1);
    assert.equal(Object.hasOwn(requests[0], "if_graph_digest"), false);
  }
});
