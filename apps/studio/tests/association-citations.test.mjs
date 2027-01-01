import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const compiled = await build({
  stdin: {
    contents: `
      export * from "./associationCitations";
      export * from "./associationReviewState";
      export * from "./AssistantFailure";
      export { ApiError } from "../../web/src/api";
    `,
    resolveDir: fileURLToPath(new URL("../src/", import.meta.url)),
  },
  bundle: true, write: false, platform: "node", format: "esm", jsx: "automatic",
});
const { reviewBody, previewState, resultFilters, batchChanges, resolveCitations, editableCitations, citationLabel, AssistantFailure, assistantProblem, ApiError } =
  await import("data:text/javascript;base64," + Buffer.from(compiled.outputFiles[0].text).toString("base64"));

const [first, second, split] = ["a", "b", "c"].map(revision_id => ({ revision_id, name: "同名章节" }));
const groups = [["a", "c"], ["b"]];

test("an original number resolves to all its exact revisions without shifting later numbers", () => {
  const sections = Object.freeze([second, split, first]);
  assert.deepEqual(resolveCitations(sections, groups), [[first, split], [second]]);
  assert.equal(citationLabel(groups, "c"), "[1] ");
  assert.equal(citationLabel(groups, "b"), "[2] ");
  assert.deepEqual(resolveCitations(sections), [[second], [split], [first]]);
});

test("missing or ambiguous revision mappings never fall back to array order", () => {
  assert.equal(resolveCitations([first, second], groups), null);
  assert.equal(resolveCitations([first, second, split, first], groups), null);
  for (const invalid of [null, [], [[], ["b"]], [["a", "a"]], ["a", "b"]])
    assert.equal(resolveCitations([first, second], invalid), null);
});

test("manual edits submit group heads before split members and never promote supplementary evidence", () => {
  const extra = { revision_id: "proof" };
  const sections = Object.freeze([extra, split, second, first]);
  assert.deepEqual(editableCitations(sections, groups), [first, second, split]);
  assert.equal(editableCitations(sections, []), null);
  assert.equal(editableCitations(sections, [["a", "c"], ["c"]]), null);
  assert.equal(editableCitations(sections, [["a", "missing"]]), null);
  assert.equal(editableCitations(sections), sections);
});

test("rule failures render original numbers and every candidate as inert text", () => {
  const gap = {
    rule: "满足 <条件> 时按甲规则计算",
    sources: [
      { position: 2, name: "片段一", excerpt: "<script>hidden()</script>" },
      { position: 2, name: "片段二", excerpt: "例外条件\n第二行" },
    ],
  };
  const problem = assistantProblem(new ApiError("保留原稿", 422, "UNVERIFIED_RULE", { rule_gap: gap }));
  const html = renderToStaticMarkup(createElement(AssistantFailure, { problem, title: "未保存" }));
  assert.match(html, /满足 &lt;条件&gt; 时按甲规则计算/);
  assert.match(html, /原引用 \[2\] · 片段一/);
  assert.match(html, /原引用 \[2\] · 片段二/);
  assert.ok(html.includes("例外条件\n第二行"));
  assert.ok(html.includes("&lt;script&gt;hidden()&lt;/script&gt;"));
  assert.ok(!html.includes("<script>"));
  assert.deepEqual(assistantProblem(new Error("普通错误")), { message: "普通错误" });
});

test("only eligible existing associations opt into append-only previews", () => {
  const valid = { binding_id: "binding", enrich: true, title: "existing" };
  assert.deepEqual(reviewBody(valid, "draft"), {
    binding_id: "binding", analysis_set_id: "draft", refresh: true, mode: "documents", enrich: true,
  });
  for (const target of [{}, { enrich: true }, { ...valid, enrich: false },
    { ...valid, additional_section_revision_ids: ["chapter"] }]) {
    const body = reviewBody(target, "draft");
    assert.equal(body.mode, "explain");
    assert.ok(!("enrich" in body));
  }
});

test("unchanged retries clear old candidates without becoming failed or confirmable", () => {
  const generated = { item_id: "a", ...previewState({ preview_id: "old", can_confirm: true }) };
  const retained = { ...generated, ...previewState({ enrichment: "unchanged" }) };
  const failed = { item_id: "b", ...previewState({ can_confirm: false }) };
  const added = { item_id: "c", ...previewState({ enrichment: "added", preview_id: "new", can_confirm: true }) };
  const overrides = { a: retained, b: failed, c: added };
  assert.equal(retained.can_confirm, false);
  assert.equal(retained.preview_id, null);
  assert.deepEqual(resultFilters(new Set(), overrides), {
    unchanged_item_ids: ["a"], insufficient_item_ids: ["b"], excluded_item_ids: [],
  });
  const changes = rows => batchChanges(rows, 2, new Set(["b"]), overrides, new Map());
  assert.deepEqual(changes([retained, added]), [added]);
  assert.throws(() => changes([generated, added]), /批次内容已变化/);
  assert.throws(() => changes([retained, failed]), /批次内容已变化/);
  assert.deepEqual(batchChanges([retained], 1, new Set(), overrides, new Map()), []);
  overrides.a = generated;
  assert.deepEqual(resultFilters(new Set(), overrides).unchanged_item_ids, []);
  assert.deepEqual(changes([generated, added]), [generated, added]);
});

test("evidence restrictions explain why the saved association is preserved", () => {
  for (const [reason_code, text] of [["lecture_pending", /原讲解仍需核验/], ["draft_restricted", /无权读取原稿/]]) {
    const problem = assistantProblem(new ApiError("保留原稿", 422, "VKS_EVIDENCE_STALE", { reason_code }));
    assert.match(problem.message, text);
  }
});
