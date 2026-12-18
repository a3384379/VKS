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
  const longTitle = "核销原账单、重新计算未收费用并记录本次实收明细和相关统计指标";
  const longModule = "应收实收未收统计报表以及物业收费日结查询";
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
  const text = "扫码后断网、关窗或页面无法判断结果时，沿同一笔原单回查";
  const lines = canvasWrappedLines(text, 118, 12);
  assert.ok(lines.length >= 3);
  assert.equal(lines.join(""), text);
  const token = "OneLongIntegrationIdentifierThatDoesNotFitOnOneLine";
  const wrappedToken = canvasWrappedLines(token, 80, 11);
  assert.ok(wrappedToken.length > 1);
  assert.equal(wrappedToken.join(""), token);
});

function chain(keys, extra) {
  return {
    key: "flow", start_step: keys[0], main_path: keys, steps: keys.map(step),
    transitions: [...keys.slice(1).map((to, i) => edge("go-" + i, keys[i], to)), ...extra],
    data_objects: [], effects: [],
  };
}

test("forward bypass lifts only the skipped steps, leaving a clear horizontal merge", () => {
  const scene = chain(["entry", "send", "audit", "review", "pay", "done"], [
    edge("skip", "send", "pay", "conditional"),
    edge("back", "pay", "send", "retry"),
  ]);
  const before = structuredClone(scene);
  for (const impact of [false, true]) {
    const { stepNodes, path, rails } = layoutBusinessGraph(scene, impact);
    const [entry, send, audit, review, pay, done] = stepNodes.map(n => n.position);
    assert.deepEqual(path, scene.main_path);
    assert.equal(send.y, pay.y);
    assert.equal(entry.y, done.y);
    assert.equal(audit.y, review.y);
    assert.ok(audit.y + canvasNodeHeight < send.y);
    assert.ok(rails.get("back") < audit.y);
    assert.ok(!rails.has("skip"));
  }
  assert.deepEqual(scene, before);
});

test("overlapping bypasses use distinct outer lanes and never change reachability", () => {
  const scene = chain(["a", "b", "c", "d", "e"], [
    edge("first", "a", "c", "conditional"), edge("second", "b", "d", "conditional"),
    edge("hidden", "a", "missing", "conditional"),
  ]);
  const { rails, transitions } = layoutBusinessGraph(scene, false);
  assert.notEqual(rails.get("first"), rails.get("second"));
  assert.ok(rails.get("first") < 0 && rails.get("second") < 0);
  assert.ok(!transitions.some(t => t.key === "hidden"));
});

test("long flow groups prefer module boundaries and keep the entire fork together", () => {
  const scene = chain(["a","b","c","d","e","f","g","h"], [edge("skip", "d", "f", "conditional")]);
  scene.steps.forEach((s,i) => s.module_key = i < 3 ? "menu" : "service");
  const { bands, stepNodes } = layoutBusinessGraph(scene, false);
  assert.deepEqual(bands.map(b => b.title), ["主流程 · 1–3","主流程 · 4–8"]);
  assert.ok(bands[1].left <= stepNodes[3].position.x && bands[1].right > stepNodes[5].position.x);
});

test("a filtered entry never leaves a group or route with invalid bounds", () => {
  const scene = chain(["hidden","visible"], []);
  scene.steps.shift();
  const result = layoutBusinessGraph(scene, true);
  assert.deepEqual(result.bands, []);
  assert.deepEqual(result.stepNodes, []);
  assert.equal(result.rails.size, 0);
});
