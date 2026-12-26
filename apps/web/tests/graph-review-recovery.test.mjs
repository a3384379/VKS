import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { transform } from "esbuild";

const source = await readFile(
  new URL("../../studio/src/graphReviewRecovery.ts", import.meta.url),
  "utf8",
);
const { code } = await transform(source, { loader: "ts", format: "cjs" });
const body = { operation_id: "original", graph_key: "g", gap_ids: ["one"] };
const pause = {
  operation_status: {
    operation_id: body.operation_id,
    resume_token: "ticket",
    retry_after_seconds: 0,
    recovery_state: "waiting_connection",
  },
};
function client(responses, calls, storage) {
  const module = {};
  const api = async (_, form) => {
    calls.push(form);
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  new Function("module", "require", "sessionStorage", code)(module, () => ({
    api,
    mutation: (_, form) => form,
    ApiError: Error,
  }), storage);
  return storage ? module.exports : module.exports.reviewWithRecovery;
}

test("status precedes one bounded continuation with the same operation", async () => {
  const calls = [];
  const run = client([pause, pause, pause], calls);
  await assert.rejects(run("p", body, undefined, () => true, () => {}), /冷却/);
  assert.deepEqual(calls, [
    body,
    { ...body, status_only: true },
    { ...body, resume_token: "ticket" },
  ]);
});

test("never resend after a lost response or a consumed checkpoint", async () => {
  const calls = [];
  const run = client([new Error("lost"), {}], calls);
  await assert.rejects(run("p", body, undefined, () => true, () => {}), /lost/);
  await assert.rejects(run("p", body, "ticket", () => true, () => {}), /断点/);
  assert.deepEqual(calls, [body, { ...body, status_only: true }, { ...body, status_only: true }]);
});

test("refresh uses authorized status only and never persists a continuation token", async () => {
  const calls = [], memory = new Map();
  const storage = {
    getItem: key => memory.get(key),
    setItem: (key, value) => memory.set(key, value),
    removeItem: key => memory.delete(key),
  };
  const completed = { operation_status: {
    operation_id: body.operation_id, status: "written", effective_now: true, scope_match: true,
  } };
  const { saveCheckpoint, readCheckpoint, reviewWithRecovery } = client([completed], calls, storage);
  const waiting = { ...body, analysis_set_id: "a" };
  const remaining = [{ ...waiting, operation_id: "later", graph_key: "other" }];
  saveCheckpoint("p", "a", { body: waiting, token: "secret-ticket", remaining });
  assert.equal([...memory.values()][0].includes("secret-ticket"), false);
  assert.equal(readCheckpoint("other", "a"), undefined);
  assert.equal(readCheckpoint("p", "other"), undefined);
  assert.deepEqual(readCheckpoint("p", "a"), { body: waiting, remaining });
  assert.equal(await reviewWithRecovery("p", waiting, undefined, () => true, () => {}, true), completed);
  assert.deepEqual(calls, [{ ...waiting, status_only: true }]);
  saveCheckpoint("p", "a");
  assert.equal(memory.size, 0);
});

test("server error followed by unknown usage never sends a second review", async () => {
  const calls = [];
  const error = Object.assign(new Error("timeout"), { status: 504 });
  const run = client([error, { operation_status: { operation_id: body.operation_id, status: "unconfirmed" } }], calls);
  await assert.rejects(run("p", body, undefined, () => true, () => {}), /未重发/);
  assert.deepEqual(calls, [body, { ...body, status_only: true }]);
});

test("interrupted lease consumes only the server-authorized continuation, restore needs no dispatch", async () => {
  const calls = [];
  const interrupted = { operation_status: { ...pause.operation_status, recovery_state: "interrupted",
    next_action: "resume_unsent", scope_match: true, resume_gap_ids: ["one"] } };
  const restored = { operation_status: { operation_id: body.operation_id, status: "satisfied_by_restore",
    effective_now: true, scope_match: true } };
  const run = client([interrupted, restored, restored], calls);
  assert.equal(await run("p", body, undefined, () => true, () => {}, true), restored);
  assert.equal(await run("p", body, undefined, () => true, () => {}, true), restored);
  assert.deepEqual(calls, [{ ...body, status_only: true }, { ...body, resume_token: "ticket" },
    { ...body, status_only: true }]);
});

test("pending intent needs positive non-delivery, a scope match and an explicit continuation", async () => {
  const pending = { operation_id: body.operation_id, status: "pending", next_action: "resume_unsent",
    scope_match: true, model_request_sent: false, result_persisted: false };
  for (const sent of [true, null, false]) {
    const calls = [];
    const run = client([{ operation_status: { ...pending, model_request_sent: sent } }, {}], calls);
    const result = run("p", body, undefined, () => true, () => {}, true);
    if (sent === false) await result;
    else await assert.rejects(result);
    assert.deepEqual(calls, [{ ...body, status_only: true }, ...(sent === false ? [body] : [])]);
  }
});

test("an explicit continuation skips a confirmed rejection without replaying it", async () => {
  const calls = [];
  const result = { operation_status: { operation_id: body.operation_id, scope_match: true,
    status: "rejected", next_action: "inspect_history" } };
  const run = client([result], calls);
  assert.equal(await run("p", body, undefined, () => true, () => {}, true), result);
  assert.deepEqual(calls, [{ ...body, status_only: true }]);
});

test("multi-graph queue plans before dispatch and omits empty plans", async () => {
  const calls = [];
  const other = { ...body, operation_id: "other", graph_key: "g2" };
  const responses = [
    { operation_status: { scope_match: true, status: "no_work", operation_id: body.operation_id } },
    { operation_status: { scope_match: true, operation_id: "other", resume_token: "ticket", next_action: "resume_unsent" } },
  ];
  const { prepareReviewQueue } = client(responses, calls, {});
  assert.deepEqual(await prepareReviewQueue("p", [body, other], () => true), [other]);
  assert.deepEqual(calls, [body, other]);
});

test("a local evidence failure isolates one graph, loss of access stops planning", async () => {
  const calls = [], blocked = [];
  const other = { ...body, operation_id: "second", graph_key: "g2" };
  const responses = [
    Object.assign(new Error("stale"), { status: 412, code: "VKS_EVIDENCE_STALE" }),
    { operation_status: { scope_match: true, operation_id: "second", resume_token: "ticket", next_action: "resume_unsent" } },
    Object.assign(new Error("access"), { status: 403, code: "VKS_ACCESS_DENIED" }),
  ];
  const { prepareReviewQueue } = client(responses, calls, {});
  const plan = () => prepareReviewQueue("p", [body, other], () => true, b => blocked.push(b));
  assert.deepEqual(await plan(), [other]);
  assert.deepEqual(blocked, [body]);
  await assert.rejects(plan(), /access/);
  assert.deepEqual(calls, [body, other, body]);
});

test("a queue distinguishes previously evaluated questions from empty graphs", async () => {
  const calls = [], skipped = [];
  const implicit = { ...body, gap_ids: [] };
  const other = { ...implicit, operation_id: "empty", graph_key: "g2" };
  const responses = [
    { operation_status: { scope_match: true, status: "no_work", operation_id: body.operation_id,
      gap_blockers: { one: "already_evaluated", two: "already_evaluated" } } },
    { operation_status: { scope_match: true, status: "no_work", operation_id: "empty" } },
  ];
  const { prepareReviewQueue } = client(responses, calls, {});
  const queue = await prepareReviewQueue("p", [implicit, other], () => true, (request, message) => {
    skipped.push({ request, message });
  });
  assert.deepEqual(queue, []);
  assert.deepEqual(calls, [implicit, other]);
  assert.equal(skipped.length, 1);
  assert.equal(skipped[0].request, implicit);
  assert.match(skipped[0].message, /2 个问题.*已有评估记录.*单独选题/);
});

test("accounting is read-only until the exact recorded reply is selected", async () => {
  const state = { operation_id: body.operation_id, scope_match: true, recoverable_attempt_ids: ["receipt"] };
  const calls = [], ok = { operation_status: state };
  const ui = client([ok, ok, ok, ok], calls, {});
  assert.equal(await ui.checkReviewUsage("p", body, () => true), state);
  await assert.rejects(ui.checkReviewUsage("p", body, () => true, { restore: "old" }), /回执/);
  await ui.checkReviewUsage("p", body, () => true, { restore: "receipt" });
  assert.deepEqual(calls.slice(0, 3), Array(3).fill({ ...body, status_only: true }));
  assert.deepEqual(calls[3], { ...body, reconcile_attempt_id: "receipt" });
});

test("the isolated suffix requires a matching fresh ticket and never contains a pending send", async () => {
  const state = { operation_id: body.operation_id, scope_match: true, isolated_resume_token: "isolated",
    isolated_gap_ids: ["two"], retry_after_seconds: 0,
    usage_attempts: [{ attempt_state: "unconfirmed", gap_id: "one" }] };
  const ok = { operation_status: state }, calls = [];
  const ui = client([{ operation_status: { ...state, isolated_gap_ids: ["one"] } }, ok, ok, ok, ok], calls, {});
  const action = { continueIsolated: "isolated", gapIds: ["two"] };
  await assert.rejects(ui.checkReviewUsage("p", body, () => true, { ...action, gapIds: ["one"] }), /断点/);
  await assert.rejects(ui.checkReviewUsage("p", body, () => true, { ...action, continueIsolated: "stale" }), /断点/);
  await ui.checkReviewUsage("p", body, () => true, action);
  assert.deepEqual(calls.filter(c => !c.status_only), [{ ...body, resume_token: "isolated" }]);
  assert.equal(calls.at(-1).status_only, true);
});

test("an isolated single-question graph cannot stop planning the next graph", async () => {
  const calls = [], notices = [];
  const other = { ...body, graph_key: "next", operation_id: "new" };
  const ui = client([
    { operation_status: { operation_id: body.operation_id, status: "no_work", scope_match: true,
      next_action: "reconcile_usage", gap_blockers: { one: "uncertain_send" } } },
    { operation_status: { operation_id: other.operation_id, scope_match: true,
      next_action: "resume_unsent", resume_token: "ticket" } }
  ], calls, {});
  const targets = await ui.prepareReviewQueue("p", [body, other], () => true, (_, text) => notices.push(text));
  assert.deepEqual(targets, [other]);
  assert.match(notices[0], /隔离/);
});
