import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { transform } from "esbuild";

const source = await readFile(
  new URL("../../studio/src/businessGraphCanvasLayout.ts", import.meta.url),
  "utf8",
);
const compiled = await transform(source, { loader: "ts", format: "esm" });
const { canvasColumnGap, canvasNodeHeight, canvasWrappedLines, layoutBusinessGraph, parallelTransitionLanes } = await import(
  "data:text/javascript;base64," + Buffer.from(compiled.code).toString("base64")
);

const step = (key) => ({ key });
const edge = (key, from_step, to_step, kind = "next") => ({
  key,
  from_step,
  to_step,
  kind,
});

test("assigns separate symmetric lanes to parallel conditions and forward feedback", () => {
  const transitions = [
    edge("unrelated", "start", "branch"),
    edge("enabled", "origin", "destination", "conditional"),
    edge("mixed", "origin", "destination", "conditional"),
    edge("disabled", "origin", "destination", "conditional"),
    edge("check", "origin", "destination", "check"),
  ];
  assert.deepEqual(
    [...parallelTransitionLanes(transitions)],
    [
      ["enabled", -1.5],
      ["mixed", -0.5],
      ["disabled", 0.5],
      ["check", 1.5],
    ],
  );
});

test("keeps a horizontal main path and places branches next to their origins", () => {
  const scene = {
    key: "scan",
    start_step: "start",
    main_path: ["start", "confirmed", "booked"],
    steps: [
      "start",
      "confirmed",
      "booked",
      "review",
      "check",
      "retry-only",
    ].map(step),
    transitions: [
      edge("success", "start", "confirmed"),
      edge("booking", "confirmed", "booked"),
      edge("pending", "start", "review", "conditional"),
      edge("look-up", "review", "check"),
      edge("rejoin", "check", "booked", "conditional"),
      edge("again", "check", "review", "retry"),
      edge("end-check", "booked", "retry-only", "check"),
    ],
    data_objects: [],
    effects: [],
  };
  const result = layoutBusinessGraph(scene, false);
  const positions = new Map(
    result.stepNodes.map((row) => [row.step.key, row.position]),
  );
  assert.deepEqual(result.path, scene.main_path);
  assert.equal(positions.get("start").y, 0);
  assert.equal(positions.get("confirmed").y, 0);
  assert.equal(positions.get("booked").y, 0);
  assert.equal(positions.get("review").x, positions.get("confirmed").x);
  assert.ok(positions.get("review").y > 0);
  assert.equal(positions.get("check").x, positions.get("booked").x);
  assert.equal(positions.get("check").y, positions.get("review").y);
  assert.ok(positions.has("retry-only"));
  assert.deepEqual(
    result.transitions.map((row) => row.key),
    scene.transitions.map((row) => row.key),
  );
  assert.deepEqual(result, layoutBusinessGraph(scene, false));
});

test("only draws reachable visible steps and evidence-filtered downstream nodes", () => {
  const scene = {
    key: "scan",
    start_step: "start",
    main_path: ["start", "restricted", "booked"],
    steps: ["start", "branch", "booked"].map(step),
    transitions: [
      edge("allowed", "start", "branch"),
      edge("broken", "restricted", "booked"),
    ],
    data_objects: [{ key: "bill", label: "账单明细" }],
    effects: [
      { key: "selected-bill", step_key: "start", object_key: "bill" },
      { key: "other-effect", step_key: "start", object_key: "bill" },
      { key: "private-update", step_key: "booked", object_key: "bill" },
    ],
    impacts: [
      {
        key: "report",
        scenario_key: "scan",
        source_step_key: "start",
        source_effect_keys: ["selected-bill", "other-effect"],
      },
      {
        key: "hidden",
        scenario_key: "scan",
        source_step_key: "start",
        source_effect_keys: ["selected-bill", "private-update"],
      },
      {
        key: "different-scene",
        scenario_key: "different",
        source_step_key: "start",
        source_effect_keys: [],
      },
    ],
  };
  const result = layoutBusinessGraph(scene, true);
  assert.deepEqual(result.path, ["start"]);
  assert.deepEqual(
    result.stepNodes.map((row) => row.step.key),
    ["start", "branch"],
  );
  assert.equal(result.transitions.length, 1);
  assert.equal(result.impactNodes.length, 1);
  assert.equal(result.impactNodes[0].impact.key, "report");
  assert.deepEqual(result.impactNodes[0].sourceEffectKeys, [
    "selected-bill",
    "other-effect",
  ]);
  assert.equal(
    new Set(result.effectNodes.map((row) => row.position.y)).size,
    2,
  );
  assert.deepEqual(
    layoutBusinessGraph(scene, false).stepNodes,
    result.stepNodes,
  );
  assert.equal(layoutBusinessGraph(scene, false).impactNodes.length, 0);
});

test("keeps long node labels in aligned rows and stacks downstream reports alongside data", () => {
  const longTitle = "复核原始巡检记录、重新计算异常数量并记录本次处理明细和相关统计指标";
  const longModule = "设备巡检异常记录汇总报表以及任务处理进度查询";
  const scene = {
    key: "scan",
    start_step: "start",
    main_path: ["start", "post", "finish"],
    modules: [{ key: "billing", label: longModule }],
    steps: [
      { key: "start", label: "选择账单" },
      { key: "post", module_key: "billing", label: longTitle },
      { key: "finish", label: "完成" },
      { key: "retry", label: "沿原单回查" },
    ],
    transitions: [
      edge("post", "start", "post"),
      edge("finish", "post", "finish"),
      edge("retry", "start", "retry", "conditional"),
    ],
    data_objects: [{ key: "bill", label: "原账单明细" }],
    effects: [
      { key: "loaded", step_key: "start", object_key: "bill" },
      { key: "posted", step_key: "post", object_key: "bill" },
      { key: "history", step_key: "post", object_key: "bill" },
      { key: "audit", step_key: "post", object_key: "bill" },
    ],
    impacts: [
      { key: "report", scenario_key: "scan", source_step_key: "post", source_effect_keys: ["posted"], label: longTitle, target_label: longModule },
      { key: "second-report", scenario_key: "scan", source_step_key: "post", source_effect_keys: ["posted", "history"], label: "实收统计" },
    ],
  };
  const result = layoutBusinessGraph(scene, true);
  const [first, second, third, branch] = result.stepNodes;
  assert.deepEqual([first.position.y, second.position.y, third.position.y], [0, 0, 0]);
  assert.ok(second.height >= canvasWrappedLines(longTitle, 139, 15).length * 20 + 26);
  assert.equal(first.height, second.height);
  assert.ok(first.height > canvasNodeHeight);
  assert.equal(second.position.x - first.position.x - first.width, canvasColumnGap);
  assert.ok(branch.position.y - first.height >= 58);
  assert.deepEqual(result.bands.map(({ kind }) => kind), ["main", "branch", "data"]);
  const [, posted, history, audit] = result.effectNodes;
  const [report, secondReport] = result.impactNodes;
  assert.equal(report.position.y, posted.position.y);
  assert.equal(secondReport.position.y, history.position.y);
  assert.ok(secondReport.position.y < audit.position.y);
  assert.equal(report.position.x, secondReport.position.x);
  assert.ok(report.position.x > third.position.x + third.width);
});

test("wraps CJK descriptions and long ASCII tokens without discarding characters", () => {
  const text = "提交后断网、关窗或页面无法判断结果时，沿同一条记录回查";
  const lines = canvasWrappedLines(text, 118, 12);
  assert.ok(lines.length >= 3);
  assert.equal(lines.join(""), text);
  const token = "OneLongIntegrationIdentifierThatDoesNotFitOnOneLine";
  const wrappedToken = canvasWrappedLines(token, 80, 11);
  assert.ok(wrappedToken.length > 1);
  assert.equal(wrappedToken.join(""), token);
});
