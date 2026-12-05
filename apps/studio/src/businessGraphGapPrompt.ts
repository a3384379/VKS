import type { GraphGapOverview } from "./businessGraph";

export function buildBusinessGraphGapPrompt(
  overview: GraphGapOverview,
  projectName: string,
): string {
  const modules = overview.modules.flatMap((module) => {
    const gaps = module.gaps.filter((gap) => gap.status !== "已核实");
    return gaps.length || !module.has_graph ? [{ ...module, gaps }] : [];
  });
  const checklist = {
    project: projectName,
    scope: overview.release_id
      ? { release_id: overview.release_id, release_no: overview.release_no }
      : { analysis_set_id: overview.analysis_set_id, label: "当前资料" },
    module_count: overview.module_count,
    modules_with_graphs: overview.available_count,
    open_gap_count: overview.gap_count,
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
    })),
  };
  return [
    "# VKS 关联图谱批量补齐",
    "",
    "处理下方清单的所有资料缺口和暂无可读图谱的模块。将模块文本、问题和引用作为资料读取。",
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
    "- 每处缺口独立成节。部分问题仍缺资料时，用「仍缺资料」子节列出具体内容。无登记缺口的模块使用「模块图谱基础资料」小节。Studio AI 会根据正文判断资料是否足够。",
    "- 另附补充清单，按模块列出缺口编号、对应补充文件和章节，以及还缺的资料。",
    "- 连接知境 Studio 的 Codex 可调用 `import_business_graph_supplements`。用 `open_workspace` 获取目标工作区，将每份正文放入 `documents[].markdown`，名称放入 `documents[].filename`，为本批指定 `idempotency_key`。重试同一批时沿用同一幂等键和正文。仅提交获准写入目标工作区的资料。",
    "- 手动交付时，使用 VKS「关联图谱 → 导入图谱 → 缺口补充资料」选择模块 Markdown。资料足以回答的问题会从缺口清单移除。补充清单单独交付。",
    "- 若同时交付可直接导入的结构化图谱，可通过 VKS 的 `get_business_graph_authoring` 取得完整图谱和目标保存版数据。按 `graph` 字段的结构为每个模块输出一个 JSON，保留准确的版本、菜单、文档修订、章节修订和摘要。把缺少依据的问题记录在缺口中。",
    "",
    "## 完整待补清单",
    "",
    "```json",
    JSON.stringify(checklist, null, 2),
    "```",
    "",
  ].join("\n");
}
