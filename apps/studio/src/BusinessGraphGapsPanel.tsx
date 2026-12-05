import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Clipboard, Download, Search, Upload, X } from "lucide-react";
import {
  graphEndpoint,
  useGraphResource,
  type GraphGapItem,
  type GraphGapLocation,
  type GraphGapModule,
  type GraphGapOverview,
  type GraphMenu,
  type GraphScope,
} from "./businessGraph";
import { buildBusinessGraphGapPrompt } from "./businessGraphGapPrompt";
import type { Route } from "./studioNavigation";
import "./BusinessGraphGapsPanel.css";

const targetKinds: Record<GraphGapItem["target_kind"], string> = {
  graph: "图谱", scenario: "场景", module: "模块", step: "步骤",
  transition: "流转", data_object: "数据对象", effect: "数据变化", impact: "下游影响",
};
const modes = {
  todo: "缺口与待生成图谱",
  all: "全部模块",
  gaps: "有资料缺口",
  unavailable: "暂无可读图谱",
  "no-gaps": "暂无资料缺口",
};
type Mode = keyof typeof modes;

function assessmentText(item: NonNullable<GraphGapItem["assessment_state"]>) {
  const outcome = {
    answerable: ["service_model", "external_agent"].includes(item.origin) ? "资料可回答（AI 判断）" : "资料可回答",
    insufficient: "资料不足", conflicting: "依据冲突", unknown: "待判断",
  }[item.answerability];
  const validity = { current: "依据有效", stale: "依据已变化", unavailable: "依据不可读取", unknown: "依据待核对" }[item.validity];
  return `${outcome} · ${validity}`;
}

function gapsInMode(module: GraphGapModule, mode: Mode): GraphGapItem[] | null {
  const gaps = module.gaps.filter(({ status }) => status !== "已核实");
  switch (mode) {
    case "all": return gaps;
    case "unavailable": return module.has_graph ? null : [];
    case "no-gaps": return module.has_graph && !gaps.length ? [] : null;
    case "todo": if (!module.has_graph) return [];
  }
  return gaps.length ? gaps : null;
}

function searchModules(modules: GraphGapModule[], mode: Mode, query: string) {
  const terms = query.normalize("NFKC").toLowerCase().trim().split(/\s+/).filter(Boolean);
  const matches = (words: string[]) => {
    const text = words.join(" ").normalize("NFKC").toLowerCase();
    return terms.every((term) => text.includes(term));
  };
  return modules.flatMap((module) => {
    const scopedGaps = gapsInMode(module, mode);
    if (!scopedGaps) return [];
    const moduleWords = [module.module_label];
    if (matches(moduleWords)) return [{ module, gaps: scopedGaps }];
    const gaps = scopedGaps.filter((gap) => matches([
      ...moduleWords, targetKinds[gap.target_kind], gap.target_label, gap.question, gap.missing_evidence,
      ...gap.locations.map((location) => location.scenario_label),
      ...gap.evidence.flatMap((source) => [source.label, source.document_label, source.claim]),
    ]));
    if (!scopedGaps.length && matches([...moduleWords, ...module.scenarios.map((scene) => scene.label)]))
      return [{ module, gaps: scopedGaps }];
    return gaps.length ? [{ module, gaps }] : [];
  });
}

function graphPosition(overview: GraphGapOverview, module: GraphGapModule, location?: GraphGapLocation): Partial<Route> {
  const release = (overview.versioned ? overview.release_id : module.release_id || overview.release_id) || "";
  return {
    view: "business-graph", release, analysis: release ? "" : overview.analysis_set_id || "",
    graph: module.graph_key, package: module.menu.package_key, scenario: location?.scenario_key || "",
    step: location?.effect_key ? "" : location?.step_key || "", edge: location?.edge_key || "",
    effect: location?.effect_key || "", impact: location?.impact_key || "", panel: location?.impact_key ? "impact" : "flow",
  };
}

function ModuleGaps({
  module,
  gaps,
  overview,
  onNavigate,
}: {
  module: GraphGapModule;
  gaps: GraphGapItem[];
  overview: GraphGapOverview;
  onNavigate: (destination: Partial<Route>, menu?: GraphMenu) => void;
}) {
  const release = module.source_release_id || module.release_id || overview.release_id || "";
  const open = module.gaps.filter(({ status }) => status !== "已核实").length;
  return (
    <article className="graph-gap-overview-module">
      <header>
        <div>
          <h3>{module.module_label}</h3>
          <p>
            {module.has_graph ? (open ? `${open} 处资料缺口` : "暂无资料缺口") : "暂无可读图谱"}
          </p>
        </div>
        <button
          type="button"
          aria-label={module.has_graph ? `查看${module.module_label}图谱` : `打开${module.module_label}图谱入口`}
          onClick={() => onNavigate(graphPosition(overview, module), module.menu)}
        >
          {module.has_graph ? "查看图谱" : "打开图谱入口"}
          <ArrowRight size={14} aria-hidden="true" />
        </button>
      </header>
      {gaps.length > 0 && (
        <ul className="graph-gap-overview-items">
          {gaps.map((gap) => (
            <li key={gap.key}>
              <small>{targetKinds[gap.target_kind]} · {gap.target_label}</small>
              <h4>{gap.question}</h4>
              {gap.assessment_state && <p>{assessmentText(gap.assessment_state)}</p>}
              <p>{gap.missing_evidence}</p>
              {gap.locations.length > 0 && (
                <div className="graph-gap-overview-locations">
                  {gap.locations.map((location) => (
                    <button
                      type="button"
                      key={`${location.scenario_key}:${location.effect_key || location.step_key || location.edge_key || location.impact_key || ""}`}
                      aria-label={`查看${location.scenario_label} · ${gap.target_label}`}
                      onClick={() => onNavigate(graphPosition(overview, module, location), module.menu)}
                    >
                      {location.scenario_label}
                      <ArrowRight size={12} aria-hidden="true" />
                    </button>
                  ))}
                </div>
              )}
              {release && gap.evidence.length > 0 && (
                <details className="graph-gap-overview-evidence">
                  <summary>依据章节 <span>{gap.evidence.length}</span></summary>
                  <ul>
                    {gap.evidence.map((source) => (
                      <li key={source.key}>
                        <button type="button" onClick={() => onNavigate({
                          view: "documents", analysis: "", release, doc: source.document_revision_id,
                          section: source.section_revision_id, reader: "standard",
                        })}>
                          {source.document_label} · {source.label}
                        </button>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </li>
          ))}
        </ul>
      )}
    </article>
  );
}

export default function BusinessGraphGapsPanel({
  project,
  projectName,
  scope,
  refreshKey = 0,
  assessmentRevision,
  assessmentNotice,
  onAssess,
  onClose,
  onImport,
  onNavigate,
}: {
  project: string;
  projectName: string;
  scope: GraphScope;
  refreshKey?: number;
  assessmentRevision?: number;
  assessmentNotice?: string;
  onAssess?: () => void;
  onClose: () => void;
  onImport: () => void;
  onNavigate: (destination: Partial<Route>, menu?: GraphMenu) => void;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const promptDetails = useRef<HTMLDetailsElement>(null);
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<Mode>("todo");
  const [retry, setRetry] = useState(0);
  const [status, setStatus] = useState("");
  const response = useGraphResource<GraphGapOverview>(
    `${graphEndpoint(project)}/gaps/overview?${new URLSearchParams(scope)}`,
    `${refreshKey}:${retry}`,
    assessmentRevision,
  );
  const overview = response.phase === "ready" ? response.data : undefined;
  const modules = overview ? searchModules(overview.modules, mode, query) : [];
  const shownGaps = modules.reduce((total, row) => total + row.gaps.length, 0);
  const prompt = useMemo(
    () => overview && (overview.gap_count || overview.available_count < overview.module_count)
      ? buildBusinessGraphGapPrompt(overview, projectName)
      : "",
    [overview, projectName],
  );

  useEffect(() => {
    const node = modal.current;
    node?.showModal();
    return () => node?.close();
  }, []);

  async function copyPrompt() {
    if (!prompt) return;
    try {
      await navigator.clipboard.writeText(prompt);
      setStatus("已复制全部补齐提示词");
    } catch {
      if (promptDetails.current) promptDetails.current.open = true;
      setStatus("剪贴板不可用，可以从下方手动复制。");
    }
  }

  function downloadPrompt() {
    if (!prompt) return;
    const url = URL.createObjectURL(new Blob([prompt], { type: "text/markdown;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "图谱资料缺口补齐提示词.md";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  return (
    <dialog
      ref={modal}
      className="graph-gap-overview"
      aria-labelledby="graph-gap-overview-title"
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") event.stopPropagation();
      }}
    >
      <header className="graph-gap-overview-heading">
        <div>
          <h2 id="graph-gap-overview-title">图谱资料缺口</h2>
          <p>{projectName} · {"release_id" in scope
            ? ["历史版本（只读）", overview?.release_no].filter(Boolean).join(" · ")
            : "当前工作区"}</p>
        </div>
        <button type="button" aria-label="关闭图谱资料缺口" onClick={onClose}><X size={17} /></button>
      </header>
      {response.phase === "loading" && <p className="graph-gap-overview-note" role="status">正在读取模块图谱…</p>}
      {response.phase === "unavailable" && <p className="graph-gap-overview-note" role="status">当前范围无法读取图谱资料缺口。</p>}
      {response.phase === "failed" && (
        <div className="graph-gap-overview-note" role="alert">
          图谱资料缺口暂时无法读取
          <button type="button" onClick={() => setRetry((value) => value + 1)}>重试</button>
        </div>
      )}
      {overview && (
        <>
          <section className="graph-gap-overview-toolbar" aria-label="图谱资料缺口筛选和导出">
            <div className="graph-gap-overview-summary">
              <div className="graph-gap-overview-totals" aria-live="polite">
                <p>{overview.module_count} 个模块 · {overview.available_count} 张图谱</p>
                <p>{overview.gap_count} 处资料缺口</p>
              </div>
              <div>
                <button type="button" className="primary" disabled={!prompt} onClick={() => void copyPrompt()}>
                  <Clipboard size={15} aria-hidden="true" /> 复制全部补齐提示词
                </button>
                <button type="button" disabled={!prompt} onClick={downloadPrompt}>
                  <Download size={15} aria-hidden="true" /> 下载 Markdown
                </button>
                <button type="button" onClick={onImport}>
                  <Upload size={15} aria-hidden="true" /> 导入补充资料
                </button>
              </div>
            </div>
            {status && <p role="status">{status}</p>}
            {assessmentNotice && (
              <div className="graph-gap-overview-note" role="status">
                {assessmentNotice}
                {onAssess && <button type="button" onClick={onAssess}>重新分析</button>}
              </div>
            )}
            {prompt && (
              <div className="graph-gap-overview-prompt">
                <p>提示词包含此范围内所有资料缺口和暂无可读图谱的模块。</p>
                <details ref={promptDetails}>
                  <summary>查看补齐提示词</summary>
                  <textarea aria-label="全部补齐提示词" value={prompt} rows={6} readOnly />
                </details>
              </div>
            )}
            <div className="graph-gap-overview-filters">
              <label>
                <Search size={16} aria-hidden="true" />
                <input
                  type="search"
                  aria-label="搜索图谱资料缺口"
                  placeholder="搜索模块、场景、缺口或依据"
                  value={query}
                  onChange={(event) => setQuery(event.target.value)}
                />
              </label>
              <select aria-label="筛选模块状态" value={mode} onChange={(event) => setMode(event.target.value as Mode)}>
                {Object.entries(modes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </div>
          </section>
          <section className="graph-gap-overview-results" aria-label="模块缺口清单">
            {(query.trim() || mode !== "todo") && (
              <p role="status">当前显示 {modules.length} 个模块 · {shownGaps} 处缺口</p>
            )}
            {!overview.modules.length ? (
              <p role="status">当前范围没有可查看的模块图谱。</p>
            ) : !modules.length && mode === "todo" && !query.trim() ? (
              <p role="status">当前没有资料缺口或待生成的图谱。</p>
            ) : !modules.length ? (
              <p role="status">没有匹配的模块或缺口。</p>
            ) : (
              modules.map(({ module, gaps }) => <ModuleGaps key={module.graph_key} module={module} gaps={gaps}
                overview={overview} onNavigate={onNavigate} />)
            )}
          </section>
        </>
      )}
    </dialog>
  );
}
