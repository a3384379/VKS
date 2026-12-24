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
function client(responses, calls) {
  const module = {};
  const api = async (_, form) => {
    calls.push(form);
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  new Function("module", "require", code)(module, () => ({
    api,
    mutation: (_, form) => form,
    ApiError: Error,
  }));
  return module.exports.reviewWithRecovery;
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
  assert.deepEqual(calls, [body, { ...body, status_only: true }]);
});
