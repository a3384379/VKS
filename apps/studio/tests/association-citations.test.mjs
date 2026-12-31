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
      export * from "./AssistantFailure";
      export { ApiError } from "../../web/src/api";
    `,
    resolveDir: fileURLToPath(new URL("../src/", import.meta.url)),
  },
  bundle: true, write: false, platform: "node", format: "esm", jsx: "automatic",
});
const { resolveCitations, editableCitations, citationLabel, AssistantFailure, assistantProblem, ApiError } =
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
