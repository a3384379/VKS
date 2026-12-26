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

function verdict(overrides) {
  return {
    assessment_id: "a",
    graph_release_id: "g",
    order: "later_receipt",
    answerability: "insufficient",
    validity: "stale",
    comparable: false,
    reasons: [],
    receipt_inputs: 2,
    required_inputs: 4,
    covered_inputs: 1,
    quote_count: 3,
    missing_quotes: [1, 3],
    input_group: 1,
    ...overrides,
  };
}

function render(overrides) {
  return renderToStaticMarkup(
    createElement(module.exports.VerdictDetails, { verdicts: [verdict(overrides)] }),
  );
}

function findings(detail, verified = false) {
  return renderToStaticMarkup(
    createElement(module.exports.ReceiptFindings, { detail, verified }),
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

const diagnosis = {
  primary_blocker: "missing_scope_requirement",
  independent_blockers: ["missing_scope_requirement", "supplement"],
  original_inputs: 7,
  current_inputs: 9,
  original_quotes: 3,
  located_quotes: 3,
  missing_scope_requirements: ["查询条件", "等待时长"],
};

test("current quote locations do not imply receipt coverage or permission to restore", () => {
  const html = findings({
    recovery_reason: "later_receipt",
    recovery_checks: [
      "later_receipt", "original_quotes_located", "missing_scope_requirement", "coverage", "supplement",
    ],
    recovery_diagnosis: diagnosis,
    verdict_comparisons: [verdict({
      required_inputs: 9,
      covered_inputs: 0,
      chapter_coverage: { full: 0, partial: 1, absent: 5, unproven: 0 },
      missing_quotes: [1, 2, 3],
      quote_checks: ["absent_chapter", "missing_span", "absent_chapter"],
    })],
  });
  assert.match(html, /阻止自动恢复的主要原因.*原引文未逐项证明所问范围内的要求/);
  assert.match(html, /即使不考虑后续回执，原判断仍不满足自动恢复条件。补充材料需单独核实/);
  assert.match(html, /原判断之后已有其他核实回执/);
  assert.match(html, /输入绑定 · 原判断 7 项 · 当前 9 项/);
  assert.match(html, /当前原文 · 已定位原引文 3\/3 条/);
  assert.match(html, /原引文尚未证明的范围要求 · 查询条件、等待时长/);
  assert.match(html, /即使原引文能在当前原文中定位，历史回执的当次输入也可能未包含/);
  assert.match(html, /完整输入覆盖 0\/9 项绑定 · 当次输入可核对原引文 0\/3 条/);
  assert.match(html, /必需章节去重后共 6 章 · 当次输入完整覆盖 0 章 · 部分覆盖 1 章 · 未包含 5 章 · 无法核实 0 章/);
  assert.doesNotMatch(html, /原判断未通过覆盖校验|证据绑定一致|重试/);
});

test("each original quote has a separate one-based result within the receipt", () => {
  const html = render({
    covered_inputs: 3,
    required_inputs: 6,
    chapter_coverage: { full: 1, partial: 1, absent: 1, unproven: 1 },
    quote_count: 4,
    missing_quotes: [1, 3, 4],
    quote_checks: ["absent_chapter", "located", "missing_span", "unproven"],
  });
  assert.match(html, /完整输入覆盖 3\/6 项绑定 · 当次输入可核对原引文 1\/4 条/);
  assert.match(html, /必需章节去重后共 4 章 · 当次输入完整覆盖 1 章 · 部分覆盖 1 章 · 未包含 1 章 · 无法核实 1 章/);
  assert.match(html, /原引文 1 · 当次输入未包含该章节/);
  assert.match(html, /原引文 2 · 已在当次输入中定位/);
  assert.match(html, /原引文 3 · 当次输入有该章节，但没有连续片段覆盖整条引文/);
  assert.match(html, /原引文 4 · 无法核实当次输入是否包含该引文/);
  assert.doesNotMatch(html, /未能核对的原引文序号/);
});

test("chronology alone does not imply an independent blocker or a failed quote lookup", () => {
  const detail = {
    recovery_reason: "order_unproven",
    recovery_diagnosis: {
      ...diagnosis,
      primary_blocker: "order_unproven",
      independent_blockers: [],
      missing_scope_requirements: [],
      located_quotes: null,
    },
  };
  const html = findings(detail, true);
  assert.equal(html.match(/无法证明历史判断与其他回执的先后顺序/g)?.length, 1);
  assert.match(html, /原引文共 3 条，定位情况无法核实/);
  assert.match(html, /不改变当前已核实状态/);
  assert.doesNotMatch(html, /即使不考虑后续回执|已定位原引文|尚未证明的范围要求/);
  const zero = findings({
    recovery_diagnosis: { ...detail.recovery_diagnosis, primary_blocker: null, located_quotes: 0 },
  });
  assert.match(zero, /已定位原引文 0\/3 条/);
  assert.doesNotMatch(zero, /定位情况无法核实|阻止自动恢复|当前缺少可核对的历史依据/);
});

test("legacy detail keeps chronology and checks without inferring new diagnostics", () => {
  const html = findings({
    recovery_reason: "later_receipt",
    recovery_checks: ["later_receipt", "original_quotes_located", "missing_scope_requirement"],
    verdict_comparisons: [verdict({})],
  });
  assert.match(html, /原判断之后已有其他核实回执/);
  assert.match(html, /原引文在当前章节均可定位，证据绑定一致 · 原引文未逐项证明所问范围内的要求/);
  assert.match(html, /未能核对的原引文序号 1、3/);
  assert.doesNotMatch(html, /即使不考虑后续回执|必需章节去重后|阻止自动恢复的主要原因|重试/);
});
