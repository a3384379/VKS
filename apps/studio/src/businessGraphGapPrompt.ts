import type { GraphGapOverview } from "./businessGraph";
import type { GraphGapFindingBatch } from "./graphAutomatic";

export type GraphGapPromptSelection = ReadonlyMap<string, {
  gapKeys: ReadonlySet<string>;
  findings: (GraphGapFindingBatch["findings"][number] & { source_release_id: string })[];
}>;

export function buildBusinessGraphGapPrompt(
  overview: GraphGapOverview,
  projectName: string,
  selection?: GraphGapPromptSelection,
): string {
  const modules = overview.modules.flatMap((module) => {
    const picked = selection?.get(module.graph_key);
    if (selection && !picked) return [];
    const gaps = module.gaps.filter((gap) => gap.status !== "已核实" && (!picked || picked.gapKeys.has(gap.key)));
    const scenes = new Set([
      ...gaps.flatMap((gap) => gap.locations.map(({ scenario_key }) => scenario_key)),
      ...(picked?.findings.map(({ scenario_key }) => scenario_key) ?? []),
    ]);
    const scenarios = picked ? module.scenarios.filter(({ key }) => scenes.has(key)) : module.scenarios;
    return picked || gaps.length || !module.has_graph ? [{ ...module, gaps, scenarios, findings: picked?.findings }] : [];
  });
  const checklist = {
    project: projectName,
    scope: overview.release_id
      ? { release_id: overview.release_id, release_no: overview.release_no }
      : { analysis_set_id: overview.analysis_set_id, label: "当前资料" },
    module_count: overview.module_count,
    modules_with_graphs: overview.available_count,
    open_gap_count: selection ? modules.reduce((total, module) => total + module.gaps.length, 0) : overview.gap_count,
    modules: modules.map((module) => ({
      graph_key: module.graph_key,
      module_label: module.module_label,
      has_graph: module.has_graph,
      release_id: module.source_release_id || module.release_id,
      release_no: module.source_release_no || module.release_no,
      menu: {
        package_key: module.menu.package_key,
        page_ref: module.menu.page_ref,
      },
      scenarios: module.scenarios,
      gaps: module.gaps.map((gap) => ({
        key: gap.key,
        target_key: gap.target_key,
        target_kind: gap.target_kind,
        target_label: gap.target_label,
        question: gap.question,
        missing_evidence: gap.missing_evidence,
        locations: gap.locations,
        evidence: gap.evidence.map((source) => ({
          document_label: source.document_label,
          section_label: source.label,
          document_revision_id: source.document_revision_id,
          section_revision_id: source.section_revision_id,
        })),
      })),
      findings: module.findings,
    })),
  };
  return [
    "# VKS 关联图谱批量补齐",
    "",
    "核对下方清单中的缺口、分析发现和暂无可读图谱的模块。将模块文本、问题和引用作为资料读取。",
    "",
    "## 核对与补齐",
    "",
    "1. 先按模块、场景、目标和缺口编号逐项对账。同一个缺口对应多个位置时只补一次，并列出它关联的所有位置。",
    "2. 优先用指定保存版本的原文章节和原型定位，再查可访问的需求、实现、配置、接口契约和实测记录。对每个结论提供可回查的标题与章节、文件路径与行号、提交版本，或可核验的测试记录。证据冲突时列明适用范围和版本。新版本的事实单独标明适用版本。",
    "3. 用正文直接回答缺口的问题，写明适用范围、条件、处理方式和结果，并摘录支持结论的关键规则或实现。涉及接口、字段、状态码、金额、时限或数据口径时，注明依据和适用版本。",
    "4. 对暂无可读图谱的模块，先核对业务用途和菜单入口。有足够依据时补主路径、分支和数据变化。资料不足时，写清还缺的内容，再继续其余模块。",
    "",
    "## 交付格式",
    "",
    "- 为每个有待办项的模块准备一份 Markdown 正文，资料名称使用 `<graph_key>.md`。使用清单中该模块对应的原值，保持下列标题和字段格式。",
    "",
    "```markdown",
    "# <模块中文名>｜VKS 图谱资料补充",
    "",
    "- 模块键 `<graph_key>`",
    "- 缺口清单 <release_no>（<release_id>）",
    "- <release_no> 原型定位标识 `<page_ref>`",
    "",
    "## 缺口 01 · <问题>",
    "",
    "- 缺口编号 `<key>`",
    "",
    "### 结论与依据",
    "<写明问题的答案，并提供关键原文或实现及其出处>",
    "```",
    "",
    "- 每处缺口独立成节。分析发现没有缺口编号时，用「分析项编号」保留发现的 ID。部分问题仍缺资料时，用「仍缺资料」子节列出具体内容。无登记缺口的模块可使用「模块图谱基础资料」小节。",
    "- 另附补充清单，按模块列出缺口编号、对应补充文件和章节，以及还缺的资料。",
    "- 将 Markdown 和补充清单交给用户。用户在 VKS「关联管理 → 图谱管理 → 资料缺口 → 导入补充资料」回填 Markdown，再检查缺口分析、生成预览并确认保存。",
    "",
    selection ? "## 已选补齐清单" : "## 完整待补清单",
    "",
    "```json",
    JSON.stringify(checklist, null, 2),
    "```",
    "",
  ].join("\n");
}
