import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { build } from "esbuild";

const compiled = await build({
  entryPoints: [
    fileURLToPath(
      new URL("../../studio/src/businessGraphExport.ts", import.meta.url),
    ),
  ],
  bundle: true,
  format: "esm",
  platform: "node",
  write: false,
});
const {
  buildBusinessGraphExport,
  businessGraphPngFilename,
  businessGraphPngSize,
  exportBusinessGraphPng,
} = await import(
  "data:text/javascript;base64," +
    Buffer.from(compiled.outputFiles[0].contents).toString("base64")
);

const scene = {
  key: "scan",
  label: "扫码收款",
  start_step: "start",
  main_path: ["start", "confirmed"],
  modules: [{ key: "counter", label: "收费台" }],
  steps: [
    { key: "start", module_key: "counter", label: "提交扫码收款" },
    { key: "confirmed", module_key: "counter", label: "确认收款成功" },
    { key: "review", module_key: "counter", label: "回查原订单" },
    { key: "inaccessible", module_key: "counter", label: "未连通的步骤" },
  ],
  transitions: [
    {
      key: "successful",
      from_step: "start",
      to_step: "confirmed",
      kind: "next",
    },
    {
      key: "pending",
      from_step: "start",
      to_step: "review",
      kind: "conditional",
      condition: "支付结果待确认",
    },
    {
      key: "recheck",
      from_step: "review",
      to_step: "start",
      kind: "retry",
      condition: "重试前先查单",
    },
  ],
  data_objects: [{ key: "payment", label: "缴费记录" }],
  effects: [
    {
      key: "payment-created",
      step_key: "confirmed",
      object_key: "payment",
      operation: "create",
    },
  ],
  impacts: [
    {
      key: "income",
      scenario_key: "scan",
      source_step_key: "confirmed",
      source_effect_keys: ["payment-created"],
      kind: "report_metric",
      target_label: "报表中心",
      label: "实收统计",
      status: "needs_confirmation",
    },
    {
      key: "inaccessible",
      scenario_key: "scan",
      source_step_key: "confirmed",
      source_effect_keys: ["missing"],
      kind: "handoff",
      target_label: "未显示的资料",
      label: "未显示的影响",
    },
  ],
  evidence: [{ claim: "原文内容不加入图谱图片" }],
};
const options = { scene, title: "收费台关联图谱", version: "v24" };

test("exports reachable steps, branch captions, and the entire feedback route", () => {
  const plan = buildBusinessGraphExport({ ...options, showImpacts: false });
  assert.deepEqual(
    plan.nodes.map(({ kind, label }) => [kind, label]),
    [
      ["main", "提交扫码收款"],
      ["main", "确认收款成功"],
      ["branch", "回查原订单"],
    ],
  );
  assert.equal(plan.edges.length, 3);
  assert.equal(plan.edges[1].caption, "条件分支 · 支付结果待确认");
  assert.equal(plan.edges[2].caption, "重试 · 重试前先查单");
  assert.equal(plan.edges[2].linePattern, "dotted");
  assert.ok(plan.top < 0 && plan.left < 0);
  for (const edge of plan.edges) {
    for (const point of edge.points) {
      assert.ok(point.x >= plan.left && point.x < plan.width + plan.left);
      assert.ok(point.y >= plan.top && point.y < plan.height + plan.top);
    }
  }
});

test("adds only the visible downstream data and marks pending metrics when expanded", () => {
  const plan = buildBusinessGraphExport({ ...options, showImpacts: true });
  assert.deepEqual(
    plan.nodes
      .slice(3)
      .map(({ category, label, pending }) => [category, label, !!pending]),
    [
      ["新增 · 数据变化", "缴费记录", false],
      ["报表中心", "实收统计", true],
    ],
  );
  assert.equal(plan.edges.length, 5);
  assert.equal(plan.edges.at(-1).linePattern, "dashed");
  assert.doesNotMatch(JSON.stringify(plan), /原文内容|未显示的/);
});

test("renders full long Chinese node titles and retains detailed edge captions below the graph", async (t) => {
  const title = "长标题展示应完整保留收费台与账单中心的所有操作步骤".repeat(4);
  const condition =
    "扫码后断网、关闭支付窗口或者页面一直没有回响时，先定位原订单并核对原交易。".repeat(
      5,
    );
  const outcome = "还需查看支付渠道的原始对账结果再决定如何继续处理。";
  const graph = {
    ...scene,
    steps: scene.steps.map((step) =>
      step.key === "review" ? { ...step, label: title } : step,
    ),
    transitions: scene.transitions.map((edge) =>
      edge.key === "pending" ? { ...edge, condition, outcome } : edge,
    ),
  };
  const plan = buildBusinessGraphExport({
    ...options,
    scene: graph,
    showImpacts: true,
  });
  assert.ok(plan.nodes.find((node) => node.label === title).height > 180);
  const annotation = plan.noteLines.flat().join("").replace(/\s+/gu, "");
  assert.ok(annotation.includes(condition));
  assert.ok(annotation.includes(outcome));
  for (const { badge } of plan.edges) {
    if (!badge) continue;
    assert.ok(badge.x >= plan.left && badge.x + badge.width <= plan.right);
    for (const node of plan.nodes) {
      const { x, y } = node.position;
      assert.ok(
        badge.x + badge.width <= x ||
          x + node.width <= badge.x ||
          badge.y + badge.height <= y ||
          y + node.height <= badge.y,
      );
    }
  }

  const drawn = [];
  const context = new Proxy(
    {
      fillText(value) {
        drawn.push(value);
      },
    },
    {
      get: (target, property) => target[property] ?? (() => {}),
    },
  );
  const canvas = {
    getContext: () => context,
    toBlob: (callback) =>
      callback(new Blob(["mock pixels"], { type: "image/png" })),
  };
  const link = { click() {}, remove() {} };
  globalThis.document = {
    createElement: (tag) => (tag === "canvas" ? canvas : link),
    body: { append() {} },
  };
  globalThis.window = { setTimeout: (callback) => callback() };
  t.after(() => {
    delete globalThis.document;
    delete globalThis.window;
  });
  await exportBusinessGraphPng({ ...options, scene: graph, showImpacts: true });
  const written = drawn.join("").replace(/\s+/gu, "");
  assert.ok(written.includes(title));
  assert.ok(written.includes(condition));
  assert.ok(written.includes(outcome));
  assert.doesNotMatch(written, /…/u);
});

test("bounds PNG dimensions and preserves readable, portable filenames", () => {
  assert.deepEqual(businessGraphPngSize(560, 220), {
    scale: 2,
    width: 1120,
    height: 440,
  });
  for (const [width, height] of [
    [28000, 1000],
    [20000, 20000],
    [1000, 31000],
  ]) {
    const result = businessGraphPngSize(width, height);
    assert.ok(result.width <= 8192 && result.height <= 8192);
    assert.ok(result.width * result.height <= 16_000_000);
  }
  assert.equal(
    businessGraphPngFilename("收费台关联图谱", "扫码收款", "v24"),
    "收费台关联图谱-扫码收款-v24.png",
  );
  assert.equal(
    businessGraphPngFilename("收费/台", "扫码:收款", "v24."),
    "收费-台-扫码-收款-v24.png",
  );
  assert.equal(businessGraphPngFilename("", "", ""), "关联图谱.png");
});

test("PNG keeps the bypass horizontal below the lifted main step", () => {
  const flow = {...scene, start_step:"a", main_path:["a","b","c"],
    steps:["a","b","c"].map(key => ({key,label:key,module_key:"counter"})),
    transitions:[["a","b"],["b","c"],["a","c"]].map(([from_step,to_step],i) =>
      ({key:"e"+i,kind:"conditional",from_step,to_step,condition:"路径"+i}))};
  const plan = buildBusinessGraphExport({...options,scene:flow,showImpacts:false});
  const [,lifted] = plan.nodes;
  assert.ok(plan.edges[2].points.every(p => p.y > lifted.position.y + lifted.height));
  assert.equal(plan.edges[0].points[0].y,plan.nodes[0].position.y);
  assert.equal(plan.edges[1].points.at(-1).y,plan.nodes[2].position.y);
});
