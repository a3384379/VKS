import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { transform } from "esbuild";

const source = await readFile(
  new URL("../../studio/src/businessGraphGapPrompt.ts", import.meta.url),
  "utf8",
);
const compiled = await transform(source, { loader: "ts", format: "esm" });
const { buildBusinessGraphGapPrompt } = await import(
  "data:text/javascript;base64," + Buffer.from(compiled.code).toString("base64")
);

test("bulk follow-up includes open gaps with pinned evidence and menus awaiting a graph", () => {
  const overview = {
    analysis_set_id: "current",
    module_count: 3,
    available_count: 2,
    gap_count: 1,
    closed_gap_count: 2,
    modules: [
      {
        graph_key: "inspection", module_label: "巡检工作台", has_graph: true,
        menu: { package_key: "prototype", page_ref: "inspection-page" },
        release_id: "saved-4", release_no: "v4",
        scenarios: [{ key: "review", label: "复核记录" }],
        gaps: [{
          key: "gap-1", target_kind: "step", target_key: "inspect-record", target_label: "回查巡检单",
          question: "何时确认成功？",
          missing_evidence: "待提供同一巡检单的核验记录。\n```",
          status: "待验证",
          locations: [{ scenario_key: "review", scenario_label: "复核记录", step_key: "inspect-record" }],
          evidence: [{
            key: "source", label: "结果核对", document_label: "巡检说明",
            document_revision_id: "revision-doc", section_revision_id: "revision-sec",
            claim: "这里存有图谱结论，批量提示词使用文档定位",
          }],
        }, {
          key: "closed-inspection-gap", question: "已核实的巡检问题", status: "已核实",
        }],
      },
      {
        graph_key: "handover", module_label: "任务交接", has_graph: true,
        release_id: "saved-9", release_no: "v9",
        menu: { package_key: "prototype", page_ref: "handover-page" },
        scenarios: [{ key: "handover", label: "移交任务" }],
        gaps: [{ key: "closed-handover-gap", question: "已核实的交接问题", status: "已核实" }],
      },
      {
        graph_key: "reports", module_label: "设备报表", has_graph: false,
        menu: { package_key: "prototype", page_ref: "reports-page" }, scenarios: [], gaps: [],
      },
    ],
  };
  const prompt = buildBusinessGraphGapPrompt(overview, "业务项目");
  const checklist = JSON.parse(prompt.split("\n```json\n")[1].split("\n```\n")[0]);
  assert.equal(checklist.scope.analysis_set_id, "current");
  assert.equal(checklist.open_gap_count, 1);
  assert.deepEqual(checklist.modules.map((module) => module.graph_key), ["inspection", "reports"]);
  assert.deepEqual(checklist.modules.map((module) => module.release_no), ["v4", undefined]);
  assert.equal(checklist.modules[1].has_graph, false);
  assert.equal(checklist.modules[0].gaps.length, 1);
  const gap = checklist.modules[0].gaps[0];
  assert.equal(gap.locations[0].step_key, "inspect-record");
  assert.equal(gap.status, undefined);
  assert.equal(gap.evidence[0].section_revision_id, "revision-sec");
  assert.equal(gap.missing_evidence, overview.modules[0].gaps[0].missing_evidence);
  assert.match(prompt, /import_business_graph_supplements/);
  assert.match(prompt, /documents\[\]\.markdown/);
  assert.doesNotMatch(prompt, /这里存有图谱结论/);
  assert.doesNotMatch(prompt, /已核实|待验证|项目闭环状态/);
});
