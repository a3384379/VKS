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
        graph_key: "charge", module_label: "收费台", has_graph: true,
        menu: { package_key: "prototype", page_ref: "charge-page" },
        release_id: "saved-24", release_no: "v24",
        scenarios: [{ key: "scan", label: "扫码收款" }],
        gaps: [{
          key: "gap-1", target_kind: "step", target_key: "pay-check", target_label: "回查原单",
          question: "何时确认成功？",
          missing_evidence: "待提供同一原单的核验记录。\n```",
          status: "待验证",
          locations: [{ scenario_key: "scan", scenario_label: "扫码收款", step_key: "pay-check" }],
          evidence: [{
            key: "source", label: "结果核对", document_label: "收费说明",
            document_revision_id: "revision-doc", section_revision_id: "revision-sec",
            claim: "这里存有图谱结论，批量提示词使用文档定位",
          }, {
            key: "source-2", label: "结果核对", document_label: "收费说明",
            document_revision_id: "revision-doc", section_revision_id: "revision-sec",
            claim: "同章另一条证据",
          }],
        }, {
          key: "closed-charge-gap", question: "已核实的收费问题", status: "已核实",
        }],
      },
      {
        graph_key: "share", module_label: "账单分享", has_graph: true,
        release_id: "saved-29", release_no: "v29",
        menu: { package_key: "prototype", page_ref: "share-page" },
        scenarios: [{ key: "share", label: "分享缴费" }],
        gaps: [{ key: "closed-share-gap", question: "已核实的分享问题", status: "已核实" }],
      },
      {
        graph_key: "reports", module_label: "财务报表", has_graph: false,
        menu: { package_key: "prototype", page_ref: "reports-page" }, scenarios: [], gaps: [],
      },
    ],
  };
  const prompt = buildBusinessGraphGapPrompt(overview, "业务项目", "project-id");
  const checklist = JSON.parse(prompt.split("\n```json\n")[1].split("\n```\n")[0]);
  assert.equal(checklist.project_id, "project-id");
  assert.equal(checklist.scope.analysis_set_id, "current");
  assert.equal(checklist.open_gap_count, 1);
  assert.deepEqual(checklist.modules.map((module) => module.graph_key), ["charge", "reports"]);
  assert.deepEqual(checklist.modules.map((module) => module.release_no), ["v24", undefined]);
  assert.equal(checklist.modules[1].has_graph, false);
  assert.equal(checklist.modules[0].gaps.length, 1);
  const gap = checklist.modules[0].gaps[0];
  assert.equal(gap.locations[0].step_key, "pay-check");
  assert.equal(gap.status, undefined);
  assert.deepEqual(gap.evidence.map((entry) => entry.evidence_key), ["source", "source-2"]);
  assert.equal(gap.evidence[0].section_revision_id, "revision-sec");
  assert.equal(gap.missing_evidence, overview.modules[0].gaps[0].missing_evidence);
  assert.match(prompt, /图谱管理 → 资料缺口 → 导入补充资料/);
  for (const tool of ["list_business_graphs", "get_business_graph_authoring", "list_workspace_documents", "get_workspace_document"]) {
    assert.match(prompt, new RegExp(tool));
  }
  assert.doesNotMatch(prompt, /import_business_graph_supplements/);
  assert.doesNotMatch(prompt, /这里存有图谱结论/);
  assert.doesNotMatch(prompt, /已核实|待验证|项目闭环状态/);
});

test("gap details group navigation by revision and list each evidence key and claim", async () => {
  const { createElement } = await import("react");
  const { renderToStaticMarkup } = await import("react-dom/server");
  const file = new URL("../../studio/src/GapEvidenceList.tsx", import.meta.url);
  const { code } = await transform(await readFile(file, "utf8"), {
    loader: "tsx", format: "esm", jsxFactory: "createElement",
  });
  const { GapEvidenceList } = await import("data:text/javascript;base64," +
    Buffer.from("import { createElement } from " + JSON.stringify(import.meta.resolve("react")) + ";\n" + code).toString("base64"));
  const chapter = { document_label: "说明", label: "核对", document_revision_id: "d", section_revision_id: "s" };
  const evidence = [
    { ...chapter, key: "first", claim: "第一条" },
    { ...chapter, key: "second", claim: "另一条" },
    { ...chapter, key: "third", claim: "其他修订", document_revision_id: "d2" },
  ];
  const html = renderToStaticMarkup(createElement(GapEvidenceList, { evidence, analysis: "current" }));
  assert.match(html, /2 个章节 · 3 条证据/);
  assert.equal(html.match(/<button/g).length, 2);
  for (const { key, claim } of evidence) assert.ok(html.includes(`<code>${key}</code> · ${claim}`));
});
