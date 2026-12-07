import { graphRunActive, type GraphAutoRun } from "./graphAutomatic";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { ArrowRight, ChevronRight, Clipboard, Download, Search, Upload, X } from "lucide-react";
import {
  graphOverviewPath,
  groupGraphModules,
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
import { BindingModulePicker } from "./BindingModulePicker";
import type { BindingModuleNode } from "./bindingModuleTree";
import { TaskTiming } from "./TaskTiming";
import { GraphModuleGroups } from "./GraphModuleGroups";
import "./BusinessGraphGapsPanel.css";

const targetKinds: Record<GraphGapItem["target_kind"], string> = {
  graph: "图谱", scenario: "场景", module: "模块", step: "步骤",
  transition: "流转", data_object: "数据对象", effect: "数据变化", impact: "下游影响",
};
const modes = {
  todo: "缺口与待生成图谱",
  all: "全部状态",
  gaps: "有资料缺口",
  unavailable: "暂无可读图谱",
  "no-gaps": "暂无资料缺口",
};
type Mode = keyof typeof modes;
const maxSelectedModules = 128;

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
    case "all": return module.gaps;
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
    const moduleWords = [module.module_label, module.menu_group?.label || ""];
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

function moduleTree(modules: GraphGapModule[]) {
  const nodes = new Map<string, BindingModuleNode>();
  const roots: BindingModuleNode[] = [];
  for (const { group, rows } of groupGraphModules(modules.map((module) => ({ module })))) {
    const children = rows.map(({ module }) => {
      const label = module.module_label;
      const node = {
        id: `graph:${module.graph_key}`, label, path: group ? [group.label, label] : [label],
        bindingIds: new Set([module.graph_key]), children: [],
      };
      nodes.set(node.id, node);
      return node;
    });
    if (!group) {
      roots.push(...children);
      continue;
    }
    const node = {
      id: `group:${group.key}`, label: group.label, path: [group.label],
      bindingIds: new Set(rows.map(({ module }) => module.graph_key)), children,
    };
    roots.push(node);
    nodes.set(node.id, node);
  }
  return { roots, nodes };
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
  selected,
  disabled,
  onToggle,
  onNavigate,
}: {
  module: GraphGapModule;
  gaps: GraphGapItem[];
  overview: GraphGapOverview;
  selected?: boolean;
  disabled?: boolean;
  onToggle?: () => void;
  onNavigate: (destination: Partial<Route>, menu?: GraphMenu) => void;
}) {
  const detailsId = useId();
  const [expanded, setExpanded] = useState(false);
  const release = module.source_release_id || module.release_id || overview.release_id || "";
  const open = module.gaps.filter(({ status }) => status !== "已核实").length;
  return (
    <li className="graph-gap-overview-module">
      <div className="graph-gap-module-row" data-selected={selected || undefined}>
        {onToggle && <input type="checkbox" aria-label={`选择模块：${module.module_label}`}
          checked={selected} disabled={disabled} onChange={onToggle} />}
        <h3>
          {gaps.length > 0 ? (
            <button type="button" aria-expanded={expanded} aria-controls={detailsId}
              onClick={() => setExpanded((value) => !value)}>
              <ChevronRight size={16} aria-hidden="true" />
              <span>{module.module_label}</span>
            </button>
          ) : <span>{module.module_label}</span>}
        </h3>
        <p className={open ? "has-gaps" : undefined}>
          {module.has_graph ? (open ? `${open} 处资料缺口` : "暂无资料缺口") : "暂无可读图谱"}
        </p>
        <button
          type="button"
          aria-label={module.has_graph ? `查看${module.module_label}图谱` : `打开${module.module_label}图谱入口`}
          onClick={() => onNavigate(graphPosition(overview, module), module.menu)}
        >
          {module.has_graph ? "查看图谱" : "打开图谱入口"}
          <ArrowRight size={14} aria-hidden="true" />
        </button>
      </div>
      {gaps.length > 0 && (
        <ul id={detailsId} className="graph-gap-overview-items" hidden={!expanded} role="list">
          {expanded && gaps.map((gap) => (
            <li key={gap.key}>
              <small>{targetKinds[gap.target_kind]} · {gap.target_label}</small>
              <h4>{gap.question}</h4>
              {gap.auto_updated ? <p>已由资料补齐</p> : gap.assessment_state && <p>{assessmentText(gap.assessment_state)}</p>}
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
    </li>
  );
}

export default function BusinessGraphGapsPanel({
  project,
  projectName,
  scope,
  refreshKey = 0,
  assessmentRevision,
  assessmentNotice,
  automatic,
  assessing = false,
  onResolve,
  onAssess,
  onClose,
  onImport,
  onManage,
  onNavigate,
}: {
  project: string;
  projectName: string;
  scope: GraphScope;
  refreshKey?: number;
  assessmentRevision?: number;
  assessmentNotice?: string;
  automatic?: GraphAutoRun;
  assessing?: boolean;
  onResolve?: (choice: string, option: string) => void;
  onAssess?: (keys: string[]) => void;
  onClose?: () => void;
  onImport?: () => void;
  onManage?: () => void;
  onNavigate: (destination: Partial<Route>, menu?: GraphMenu) => void;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const dialog = !!onClose;
  const promptDetails = useRef<HTMLDetailsElement>(null);
  const [query, setQuery] = useState("");
  const [moduleFilter, setModuleFilter] = useState("");
  const [selection, setSelection] = useState<Set<string>>(() => new Set());
  const [mode, setMode] = useState<Mode>(dialog ? "todo" : "all");
  const [retry, setRetry] = useState(0);
  const [status, setStatus] = useState("");
  const response = useGraphResource<GraphGapOverview>(
    graphOverviewPath(project, scope),
    `${refreshKey}:${retry}`,
    assessmentRevision,
  );
  const overview = response.phase === "ready" ? response.data : undefined;
  const busy = assessing || graphRunActive(automatic);
  const canUpdate = !!overview?.can_analyze && "analysis_set_id" in scope;
  const canSelect = canUpdate && !dialog && !!onAssess;
  const choices = overview?.modules.filter((module) => module.has_graph) ?? [];
  const selected = choices.filter((module) => selection.has(module.graph_key)).map((module) => module.graph_key);
  const allSelected = choices.length > 1 && selected.length === choices.length;
  const tooMany = selected.length > maxSelectedModules && !allSelected;
  const tree = useMemo(() => moduleTree(overview?.modules ?? []), [overview?.modules]);
  const filteredModule = tree.nodes.get(moduleFilter);
  const progress = automatic?.progress;
  const writing = automatic?.write_progress;
  const matching = automatic?.state === "updating" && !writing?.total;
  const runKeys = automatic?.graph_keys ?? [];
  const runLabels = choices.filter((module) => runKeys.includes(module.graph_key)).map((module) => module.module_label);
  const reviews = useMemo(() => {
    const grouped = new Map<string, { item: GraphAutoRun["review"][number]; count: number }>();
    for (const item of automatic?.review ?? []) {
      const key = JSON.stringify([item.kind, item.graph_key, item.message, item.choice_id, item.quotes, item.choices]);
      const previous = grouped.get(key);
      if (previous) previous.count += 1;
      else grouped.set(key, { item, count: 1 });
    }
    return Array.from(grouped.entries());
  }, [automatic?.review]);
  const modules = useMemo(() => overview ? searchModules(overview.modules, mode, query)
    .filter(({ module }) => !filteredModule || filteredModule.bindingIds.has(module.graph_key)) : [],
  [overview, mode, query, filteredModule]);
  const visibleKeys = modules.filter(({ module }) => module.has_graph).map(({ module }) => module.graph_key);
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
  }, [dialog]);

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

  function toggleModule(key: string) {
    setSelection((previous) => {
      const next = new Set(previous);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  const content = (
    <>
      <header className="graph-gap-overview-heading">
        <div>
          <h2 id={heading}>{dialog ? "图谱资料缺口" : "资料缺口"}</h2>
          <p>{projectName} · {"release_id" in scope
            ? ["历史版本（只读）", overview?.release_no].filter(Boolean).join(" · ")
            : "当前工作区"}</p>
        </div>
        {onClose && <button type="button" aria-label="关闭图谱资料缺口" onClick={onClose}><X size={17} /></button>}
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
                {canUpdate && onImport && (
                  <button type="button" className="primary" onClick={onImport}>
                    <Upload size={15} aria-hidden="true" /> 导入补充资料
                  </button>
                )}
                {canUpdate && dialog && onAssess && <button type="button" disabled={busy}
                  onClick={() => onAssess([])}>分析缺口</button>}
                {onManage && (canUpdate || !dialog) && <button type="button" onClick={onManage}>
                  {dialog ? "在关联管理分析缺口" : "查看当前分析"}
                </button>}
                {prompt && <details ref={promptDetails} className="graph-gap-overview-prompt">
                  <summary>导出</summary>
                  <button type="button" onClick={() => void copyPrompt()}>
                    <Clipboard size={15} aria-hidden="true" /> 复制全部补齐提示词
                  </button>
                  <button type="button" onClick={downloadPrompt}>
                    <Download size={15} aria-hidden="true" /> 下载 Markdown
                  </button>
                  <textarea aria-label="全部补齐提示词" value={prompt} rows={6} readOnly />
                </details>}
              </div>
            </div>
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
              {!dialog && tree.roots.length > 0 && <BindingModulePicker label="筛选图谱模块"
                roots={tree.roots} selected={filteredModule} onSelect={setModuleFilter} />}
              <select aria-label="筛选模块状态" value={mode} onChange={(event) => setMode(event.target.value as Mode)}>
                {Object.entries(modes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </div>
            {canSelect && choices.length > 0 && <div className="graph-gap-selection" role="group" aria-label="批量选择分析模块">
              <p role="status">{selected.length ? `已选 ${selected.length} 个模块${allSelected ? " · 将分析全工作区资料" : ""}` : "请勾选要分析的模块"}</p>
              <div>
                <button type="button" disabled={busy || visibleKeys.every((key) => selection.has(key))}
                  onClick={() => setSelection((previous) => new Set([...previous, ...visibleKeys]))}>选择全部筛选结果</button>
                <button type="button" disabled={busy || !selected.length}
                  onClick={() => setSelection(new Set())}>清空本次选择</button>
                {!allSelected && <button type="button" disabled={busy}
                  onClick={() => onAssess?.([])}>分析全工作区</button>}
                <button type="button" className="primary" disabled={busy || !selected.length || tooMany}
                  onClick={() => onAssess?.(allSelected ? [] : selected)}>
                  {automatic?.state === "failed" ? "重新分析" : "分析缺口"}
                </button>
              </div>
              {tooMany && <p role="alert">请选择全部模块，或将本次选择减至 {maxSelectedModules} 个模块以内。</p>}
            </div>}
            {status && <p role="status">{status}</p>}
            {assessmentNotice && <p className="graph-gap-overview-note" role="alert">{assessmentNotice}</p>}
            {(automatic || assessing) && <section className="graph-gap-overview-note" aria-label="图谱更新结果">
              <p role="status">{automatic && !assessing ? ({
                queued: "等待分析",
                analyzing: "正在分析资料",
                updating: matching ? "正在匹配资料与图谱" : "正在校验并写入图谱",
                applied: "图谱已更新",
                partial: "部分图谱已更新，部分资料分析失败",
                no_change: "资料已分析，图谱未更新",
                needs_attention: "图谱未更新，有资料需要补充或核对",
                failed: automatic.error || "图谱更新失败，请重新分析。",
                cancelled: "本次分析已停止",
              })[automatic.state] : "等待分析"}</p>
              {!assessing && runKeys.length > 0 && (
                <p>{runLabels.length <= 3 && runLabels.length === runKeys.length ? runLabels.join("、") : `${runKeys.length} 个模块`}</p>
              )}
              {!assessing && progress && progress.total > 0 && <div className="graph-gap-analysis-progress">
                <progress aria-label="资料章节处理进度" max={progress.total} value={progress.processed} />
                <p>{`已处理 ${progress.processed} / ${progress.total} 章`}{progress.failed > 0 && ` · ${progress.failed} 章未完成分析`}</p>
              </div>}
              {!assessing && writing && writing.total > 0 && <div className="graph-gap-analysis-progress">
                <progress aria-label="图谱校验与写入进度" max={writing.total} value={writing.processed} />
                <p>{`已校验 ${writing.processed} / ${writing.total} 张图谱`}{writing.failed > 0 && ` · ${writing.failed} 张未完成写入`}</p>
              </div>}
              {!assessing && automatic?.timing && <TaskTiming timing={automatic.timing}
                progressTiming={writing?.timing} remainingHint={matching ? "匹配完成后估算写入时间" : undefined}
                state={automatic.state === "queued" ? "queued" : graphRunActive(automatic) ? "running"
                  : ["applied", "partial", "needs_attention", "no_change"].includes(automatic.state) ? "completed" : automatic.state}
                processed={(writing ?? progress)?.processed} total={(writing ?? progress)?.total} />}
              {automatic?.updates.map((update) => {
                const module = overview.modules.find((row) => row.graph_key === update.graph_key);
                const summary = [
                  update.steps && `更新 ${update.steps} 个步骤`,
                  update.new_steps && `新增 ${update.new_steps} 个步骤`,
                  update.branches && `新增 ${update.branches} 条分支`,
                  update.rules && `补充 ${update.rules} 条规则`,
                  update.effects && `补充 ${update.effects} 项数据变化`,
                  update.relations && `补充 ${update.relations} 条关联`,
                  update.resolved_gaps.length && `解决 ${update.resolved_gaps.length} 处资料缺口`,
                ].filter(Boolean).join(" · ");
                return <article key={update.revision_id} className="graph-gap-auto-result">
                  <strong>{module?.module_label || update.graph_key}</strong>
                  <p>{summary}</p>
                  {module && <button type="button" onClick={() => onNavigate({
                    view: "business-graph", release: "", graph: module.graph_key,
                    analysis: overview.analysis_set_id || "", scenario: update.scene_key || "",
                    graph_revision: update.revision_id, graph_update: automatic.id,
                    step: update.step_key || "", panel: "flow",
                  }, module.menu)}>查看更新后的图谱</button>}
                </article>;
              })}
              {!!reviews.length && <details>
                <summary>{reviews.length} 类需要补充或核对</summary>
                {reviews.map(([key, { item, count }]) => <article key={key}>
                  <p>{item.message}{count > 1 && <small> · 同类提示 {count} 条</small>}</p>
                  {item.quotes.map((quote, position) => <div key={item.choices[position] || quote}>
                    <blockquote>{quote}</blockquote>
                    {item.choice_id && item.choices[position] && onResolve && <button type="button" disabled={busy}
                      onClick={() => onResolve(item.choice_id!, item.choices[position])}>
                      采用这份资料
                    </button>}
                  </div>)}
                </article>)}
              </details>}
            </section>}
          </section>
          <section className="graph-gap-overview-results" aria-label="模块缺口清单">
            {(query.trim() || filteredModule || mode !== (dialog ? "todo" : "all")) && (
              <p role="status">当前显示 {modules.length} 个模块 · {shownGaps} 处缺口</p>
            )}
            {!overview.modules.length ? (
              <p role="status">当前范围没有可查看的模块图谱。</p>
            ) : !modules.length && mode === "todo" && !query.trim() && !filteredModule ? (
              <p role="status">当前没有资料缺口或待生成的图谱。</p>
            ) : !modules.length ? (
              <p role="status">没有匹配的模块或缺口。</p>
            ) : (
              <GraphModuleGroups rows={modules} label="资料缺口业务分组"
                className={canSelect ? "graph-gap-module-list-selectable" : undefined}
                filter={query.trim() || filteredModule?.id || ""}
                positionKey={`gaps:${project}:${new URLSearchParams(scope)}`}
                renderSummary={(rows) => {
                  const count = rows.reduce((total, row) => total + row.gaps.filter(({ status }) => status !== "已核实").length, 0);
                  return `${rows.length} 个模块 · ${count} 处待补`;
                }}
                renderRow={({ module, gaps }) => <ModuleGaps key={module.graph_key} module={module} gaps={gaps}
                  overview={overview} onNavigate={onNavigate} selected={selection.has(module.graph_key)} disabled={busy}
                  onToggle={canSelect && module.has_graph ? () => toggleModule(module.graph_key) : undefined} />}
              />
            )}
          </section>
        </>
      )}
    </>
  );
  return onClose ? (
    <dialog ref={modal} className="graph-gap-overview" aria-labelledby={heading}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onKeyDown={(event) => { if (event.key === "Escape") event.stopPropagation(); }}>
      {content}
    </dialog>
  ) : (
    <section className="graph-gap-overview graph-gap-management" aria-labelledby={heading}>{content}</section>
  );
}
