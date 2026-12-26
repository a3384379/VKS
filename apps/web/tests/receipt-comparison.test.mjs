import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import { transform } from "esbuild";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const source = await readFile(
  new URL("../../studio/src/ReceiptComparison.tsx", import.meta.url),
  "utf8",
);
const { code } = await transform(source, {
  loader: "tsx",
  format: "cjs",
  jsx: "automatic",
});
const module = {};
const require = createRequire(import.meta.url);
new Function("module", "require", code)(module, (path) =>
  path.endsWith("/api") ? {} : require(path),
);

function render(overrides) {
  const verdict = {
    assessment_id: "a",
    graph_release_id: "g",
    order: "later_receipt",
    answerability: "insufficient",
    validity: "stale",
    comparable: false,
    receipt_inputs: 2,
    required_inputs: 4,
    covered_inputs: 1,
    quote_count: 3,
    missing_quotes: [1, 3],
    input_group: 1,
    ...overrides,
  };
  return renderToStaticMarkup(
    createElement(module.exports.VerdictDetails, { verdicts: [verdict] }),
  );
}

test("a later incomplete assessment distinguishes quote matches from full chapter bindings", () => {
  const html = render({
    reasons: [
      "partial_chapter",
      "retrieval_truncated",
      "result_limit",
      "response_budget",
      "context_unproven",
      "model_changed",
    ],
  });
  assert.match(html, /晚于原判断 · 依据不足 · 需重新核对 · 输入未证实可比/);
  assert.match(html, /完整输入覆盖 1\/4 项绑定 · 当次输入可核对原引文 1\/3 条/);
  assert.match(html, /未能核对的原引文序号 1、3/);
  assert.match(html, /部分必需章节只包含片段 · 当次检索有截断记录/);
  assert.match(html, /达到结果条数上限 · 达到响应预算上限/);
  assert.match(html, /原回执缺少复核上下文 · 模型策略已变化/);
  assert.doesNotMatch(html, /与原判断不同/);
});

test("a different verdict is distinct from missing or reordered inputs", () => {
  const html = render({
    validity: "current",
    comparable: true,
    covered_inputs: 4,
    missing_quotes: [],
    reasons: ["verdict_differs"],
  });
  assert.match(html, /当前有效 · 输入可比/);
  assert.match(html, /结论、理由或引文绑定与原判断不同/);
  assert.doesNotMatch(html, /未能核对的原引文序号/);
  const changed = render({
    reasons: ["context_changed", "inputs_reordered", "additional_inputs"],
  });
  assert.match(
    changed,
    /复核上下文不一致 · 必需原文的排列顺序不同 · 当次输入包含额外片段/,
  );
});
