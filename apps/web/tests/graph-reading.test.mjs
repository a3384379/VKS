import test from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const { outputFiles } = await build({
  entryPoints: [
    fileURLToPath(new URL("../../studio/src/graphReading.ts", import.meta.url)),
  ],
  bundle: true,
  write: false,
  platform: "node",
  format: "esm",
});
const { graphReading } = await import(
  "data:text/javascript;base64," +
    Buffer.from(outputFiles[0].contents).toString("base64")
);
const rule = (text, condition, evidence_key = "a") => ({
  text,
  condition,
  kind: "rule",
  evidence_key,
});
const step = { key: "s", label: "确认金额", action: "按人工说明确认金额。" };
const source = {
  document_revision_id: "doc",
  section_revision_id: "section",
  label: "手册",
};
const sources = new Map([
  ["a", source],
  ["evolution-b", source],
  ["other", { ...source, section_revision_id: "other" }],
]);
test("organizes each scene without mutating protected text or collapsing distinct terms", () => {
  const input = {
    ...step,
    knowledge: [
      rule(step.action),
      rule("收取10元", "已启用"),
      rule("收取10元。", "已启用", "other"),
      rule("收取10元", "未启用"),
      rule("收取10分", "已启用"),
      rule("金额确认菜单设置", undefined, "evolution-b"),
      rule("为什么不能退款？"),
    ],
  };
  const old = structuredClone(input);
  const scene = {
    steps: [{ key: "t", label: "提交" }],
    transitions: [
      { from_step: "s", to_step: "t", condition: "已确认" },
      { from_step: "other", to_step: "t", condition: "无关" },
    ],
  };
  const p = graphReading(input, sources, scene);
  assert.deepEqual(p.routes, ["已确认 → 提交"]);
  assert.deepEqual(graphReading(input, sources).routes, []);
  assert.deepEqual(input, old);
  assert.equal(p.duplicates, 2);
  assert.equal(p.groups.length, 1);
  assert.equal(p.shown, 3);
  assert.equal(p.archived, 2);
});
test("only suppresses table prefixes within identical section and conditions", () => {
  const table = "| 标题 | 值 |\n|---|---|\n| 金额 | 1 |";
  const entries = [
    rule(table),
    rule(table + "\n| 单位 | 元 |", undefined, "evolution-b"),
    rule(table, "现金"),
    rule(table + "\n| 状态 | 通过 |", undefined, "other"),
  ];
  const p = graphReading({ ...step, knowledge: entries }, sources);
  assert.equal(p.duplicates, 1);
  assert.equal(p.tables, 3);
  assert.equal(p.shown, 0);
  assert.equal(p.sections.flatMap((s) => s.items).length, 3);
});
test("a large history remains available in full", () => {
  const knowledge = Array.from({ length: 180 }, (_, i) =>
    rule("费用" + i + "元"),
  );
  const p = graphReading({ ...step, knowledge }, sources);
  assert.equal(p.shown, 3);
  assert.deepEqual(
    [...p.groups, ...p.sections].flatMap((s) => s.items),
    knowledge,
  );
});
