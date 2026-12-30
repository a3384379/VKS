import { ReceiptComparison } from "./ReceiptComparison";
import { GraphEditions } from "./GraphEditions";
import { GapEvidenceList } from "./GapEvidenceList";
import { GraphReviewDetails } from "./GraphReviewDetails";
import { checkReviewUsage, prepareReviewQueue, readCheckpoint, reviewDiagnostic, reviewWithRecovery, saveCheckpoint, type Checkpoint } from "./graphReviewRecovery";
import { GraphGapComparison } from "./GraphGapComparison";
import { countChecks, InspectionDetails, InspectionSummary, useInspection, type InspectionRow, type InspectionCache } from "./GraphInspection";
import { graphRunActive, type GraphAutoRun } from "./graphAutomatic";
import { lazy, Suspense, useEffect, useId, useMemo, useRef, useState, type FocusEvent, type KeyboardEvent } from "react";
import { ArrowRight, ChevronDown, ChevronRight, Clipboard, Download, Eye, Search, Upload, X } from "lucide-react";
import {
  graphOverviewPath, graphReads, type GraphResult,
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
import { CoverageAnalysis } from "./GraphScenarioCoverage";
import { GraphGapAnalysisReceipt } from "./GraphGapAnalysisReceipt";
import { GraphGapFindingsPanel } from "./GraphGapFindingsPanel";
import { GraphModuleGroups } from "./GraphModuleGroups";
import { ReferenceDialog } from "./ReferencePreview";
import "./BusinessGraphGapsPanel.css";

const ModuleGraphGeneration = lazy(() => import("./BusinessGraphGeneration").then((module) => ({ default: module.ModuleGraphGeneration })));
const SavedGraphPreview = lazy(() => import("./GraphGapPreviewDialog").then((module) => ({ default: module.SavedGraphPreview })));
const GraphBatchPreview = lazy(() => import("./GraphGapPreviewDialog").then((module) => ({ default: module.GraphBatchPreview })));

const targetKinds: Record<GraphGapItem["target_kind"], string> = {
  graph: "图谱", scenario: "场景", module: "模块", step: "步骤",
  transition: "流转", data_object: "数据对象", effect: "数据变化", impact: "下游影响",
};
const modes = {
  todo: "待完善与待生成图谱",
  all: "全部状态",
  held: "模型发送受限",
  gaps: "有资料缺口",
  unavailable: "暂无可读图谱",
  "no-gaps": "检查未发现缺口",
  missing: "图谱缺失", incomplete: "链路不完整", review: "依据待核对",
};
type Mode = keyof typeof modes;
const maxSelectedModules = 128;

function closeMenuOnEscape(event: KeyboardEvent<HTMLDetailsElement>) {
  if (event.key !== "Escape" || !event.currentTarget.open) return;
  event.preventDefault();
  event.stopPropagation();
  event.currentTarget.open = false;
  event.currentTarget.querySelector("summary")?.focus();
}

function closeMenuOnBlur(event: FocusEvent<HTMLDetailsElement>) {
  if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
}

function GapPromptExport({ overview, project, projectName, onStatus, prepare }: {
  prepare?: () => void;
  overview: GraphGapOverview;
  project: string;
  projectName: string;
  onStatus: (message: string) => void;
}) {
  const promptDetails = useRef<HTMLDetailsElement>(null);
  const [open, setOpen] = useState(false);
  const prompt = useMemo(() => open && !prepare ? buildBusinessGraphGapPrompt(overview, projectName, project) : "",
    [open, overview, projectName, project, prepare]);

  async function copyPrompt() {
    if (!prompt) return;
    try {
      await navigator.clipboard.writeText(prompt);
      onStatus("已复制全部补齐提示词");
    } catch {
      if (promptDetails.current) promptDetails.current.open = true;
      onStatus("剪贴板不可用，可以从下方手动复制。");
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

  return <details ref={promptDetails} className="graph-gap-action-menu graph-gap-overview-prompt"
    onToggle={(event) => { setOpen(event.currentTarget.open); if (event.currentTarget.open) prepare?.(); }} onKeyDown={closeMenuOnEscape} onBlur={closeMenuOnBlur}>
    <summary><Download size={15} aria-hidden="true" /> 导出 <ChevronDown size={14} aria-hidden="true" /></summary>
    {open && !prepare && <div className="graph-gap-menu-content">
      {overview.versioned && overview.analysis_set_id && overview.modules.some(m =>
        !m.checklist_release_id && m.gaps.some(g => g.status !== "已核实")) &&
        <p>部分问题尚无对应保存版，已从本次清单排除。请先保存当前版本再生成完整清单。</p>}
      <button type="button" onClick={() => void copyPrompt()}>
        <Clipboard size={15} aria-hidden="true" /> 复制全部补齐提示词
      </button>
      <button type="button" onClick={downloadPrompt}>
        <Download size={15} aria-hidden="true" /> 下载 Markdown
      </button>
      <textarea aria-label="全部补齐提示词" value={prompt} rows={5} readOnly />
    </div>}
  </details>;
}

function assessmentText(item: NonNullable<GraphGapItem["assessment_state"]>) {
  const outcome = {
    answerable: ["service_model", "external_agent"].includes(item.origin) ? "资料可回答（AI 判断）" : "资料可回答",
    insufficient: "资料不足", conflicting: "依据冲突", unknown: "待判断",
  }[item.answerability];
  const validity = { current: "依据有效", stale: "依据已变化", unavailable: "依据不可读取", unknown: "依据待核对" }[item.validity];
  const reasons = item.stale_reasons?.map(reason => ({
    question_changed: "旧版问题或关联依据变化", assessment_input_changed: "原评估输入指纹变化",
    review_inputs_expanded: "关联依据新增，原结论仅供追溯", history_only: "历史编号已保留，需复核当前依据", evidence_changed: "评估输入未通过原文或版本校验",
    model_changed: "模型配置或评估规则变化", model_unavailable: "模型配置不可用",
  })[reason]);
  return `${outcome} · ${reasons?.length ? "需重新评估（" + reasons.join("、") + "）" : validity}`;
}

function openCount(module: GraphGapModule, gaps = module.gaps) {
  return module.open_gap_count ?? gaps.filter(g => g.status !== "已核实").length;
}

function gapsInMode(module: GraphGapModule, mode: Mode, audit?: InspectionRow): GraphGapItem[] | null {
  const gaps = module.gaps.filter(({ status }) => status !== "已核实");
  switch (mode) {
    case "all": return module.gaps;
    case "held": {
      const held = module.gaps.filter(gap => gap.review_hold);
      return held.length ? held : null;
    }
    case "unavailable": return module.has_graph ? null : [];
    case "no-gaps": return module.has_graph && !openCount(module) && audit?.complete ? [] : null;
    case "missing": return audit?.counts.graph_missing ? gaps : null;
    case "incomplete": return audit?.counts.incomplete_flow ? gaps : null;
    case "review": return audit?.counts.review ? gaps : null;
    case "todo": if (!module.has_graph || (audit && !audit.complete)) return gaps;
  }
  return openCount(module) ? gaps : null;
}

function searchModules(modules: GraphGapModule[], mode: Mode, query: string, scope?: ReadonlySet<string>, audits?: Map<string, InspectionRow>) {
  const terms = query.normalize("NFKC").toLowerCase().trim().split(/\s+/).filter(Boolean);
  const matches = (words: string[]) => {
    const text = words.join(" ").normalize("NFKC").toLowerCase();
    return terms.every((term) => text.includes(term));
  };
  return modules.flatMap((module) => {
    if (scope && !scope.has(module.graph_key)) return [];
    const scopedGaps = gapsInMode(module, mode, audits?.get(module.graph_key));
    if (!scopedGaps) return [];
    const moduleWords = [module.module_label, module.menu_group?.label || ""];
    if (!terms.length || matches(moduleWords)) return [{ module, gaps: scopedGaps }];
    const gaps = scopedGaps.filter((gap) => matches([
      ...moduleWords, targetKinds[gap.target_kind], gap.target_label, gap.question, gap.review_detail || gap.missing_evidence, gap.progress_note || "",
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

type Details = {
  path: string;
  cache: ReturnType<typeof graphReads<GraphGapOverview>>;
  onRead?: (sequence: number) => void;
};

function useModuleDetails(details?: Details, key?: string) {
  const path = details && key ? `${details.path}&graph_key=${encodeURIComponent(key)}` : "";
  const [attempt, setAttempt] = useState(0);
  const result = useGraphResource<GraphGapOverview>(path, attempt, 0, details?.onRead, details?.cache);
  if (!path) return {};
  if (result.phase === "ready" && result.data.modules.some(m => m.graph_key === key)) return { data: result.data };
  return { notice: result.phase === "loading" ? <p role="status">正在读取模块缺口…</p> :
    <p role="alert">模块缺口暂时无法读取 <button type="button" onClick={() => {
      details?.cache.ready.delete(path);
      setAttempt(n => n + 1);
    }}>重试</button></p> };
}

function ModuleGaps({
  project,
  details,
  revision,
  module,
  gaps,
  overview,
  selected,
  disabled,
  onToggle,
  onOpenGaps, onReview,
  audit, onInspect, failed,
  onNavigate,
}: {
  project: string;
  details?: Details;
  revision: string;
  module: GraphGapModule;
  gaps: GraphGapItem[];
  overview: GraphGapOverview;
  selected?: boolean;
  disabled?: boolean;
  onToggle?: () => void;
  onOpenGaps: () => void;
  onReview?: (id: string) => void;
  audit?: InspectionRow; onInspect: () => void; failed?: boolean;
  onNavigate: (destination: Partial<Route>, menu?: GraphMenu) => void;
}) {
  const detailsId = useId();
  const [expanded, setExpanded] = useState(false);
  const release = module.source_release_id || module.release_id || overview.release_id || "";
  const open = openCount(module);
  const detail = useModuleDetails(details, expanded ? module.graph_key : undefined);
  const expandable = details ? open > 0 : gaps.length > 0;
  const items = detail.data?.modules.find(m => m.graph_key === module.graph_key)?.gaps.filter(g => g.status !== "已核实") ?? gaps;
  return (
    <li className="graph-gap-overview-module">
      <div className="graph-gap-module-row" data-selected={selected || undefined}>
        {onToggle && <input type="checkbox" aria-label={`选择模块：${module.module_label}`}
          checked={selected} disabled={disabled} onChange={onToggle} />}
        <h3>
          {expandable ? (
            <button type="button" aria-expanded={expanded} aria-controls={detailsId}
              onClick={() => setExpanded((value) => !value)}>
              <ChevronRight size={16} aria-hidden="true" />
              <span>{module.module_label}</span>
            </button>
          ) : <span>{module.module_label}</span>}
        </h3>
        <div className="graph-inspection-status">
        {module.has_graph && open > 0 && (
          <button type="button" className="graph-gap-count" aria-haspopup="dialog" onClick={onOpenGaps}>
            {open} 处资料缺口
          </button>
        )}
        {module.has_graph ? <button type="button" onClick={onInspect}
          aria-label={`${module.module_label}业务完整性`}>
          {audit ? audit.complete ? "检查未发现缺口" : `${countChecks(audit)} 项待完善`
            : failed ? "检查未完成" : "检查中…"}
        </button> : <span>暂无可读图谱</span>}
        </div>
        <button
          type="button"
          aria-label={module.has_graph ? `查看${module.module_label}图谱` : `打开${module.module_label}图谱入口`}
          onClick={() => onNavigate(graphPosition(overview, module), module.menu)}
        >
          {module.has_graph ? "查看图谱" : "打开图谱入口"}
          {module.has_graph ? <Eye size={14} aria-hidden="true" /> : <ArrowRight size={14} aria-hidden="true" />}
        </button>
      </div>
      {expandable && (
        <ul id={detailsId} className="graph-gap-overview-items" hidden={!expanded} role="list">
          {detail.notice && <li>{detail.notice}</li>}
          {expanded && items.map((gap) => (
            <li key={gap.gap_id || gap.key}>
              <small>{targetKinds[gap.target_kind]} · {gap.target_label}</small>
              <h4>{gap.question}</h4>
              {gap.review_hold && <p>{gap.review_hold === "inflight" ? "本题正在复核，请等待原操作完成。"
                : gap.review_hold === "unknown_scope" ? "未确认请求的范围不明，已暂停模型复核。"
                : "本题有历史请求未确认，已隔离模型调用。可查看资料和现有核实结果。"}</p>}
              {gap.gap_id && onReview && !gap.review_hold && <button type="button" disabled={disabled}
                title="重新调用当前模型，使用项目 AI 预算" onClick={() => onReview(gap.gap_id!)}>
                强制复核本题（使用 AI 预算）
              </button>}
              {gap.auto_updated && <p>已由资料补齐</p>}
              {gap.assessment_state && (!gap.auto_updated || gap.assessment_state.validity === "stale") &&
                <p>{assessmentText(gap.assessment_state)}</p>}
              {gap.progress_note && <p>补充进度 · {gap.progress_note}</p>}
              {overview.analysis_set_id && !overview.release_id && gap.gap_id &&
                (gap.status === "已核实" || gap.assessment_state?.assessment_id ||
                  (gap.review_reason === "proof_changed" && !!gap.review_history?.length)) &&
                <ReceiptComparison key={JSON.stringify([project, overview.analysis_set_id, module.graph_key, gap.gap_id,
                    gap.key, gap.status, gap.assessment_state?.assessment_id, revision])}
                  project={project} analysis={overview.analysis_set_id} graph={module.graph_key}
                  id={gap.gap_id} gapKey={gap.key} verified={gap.status === "已核实"}
                  receipt={gap.assessment_state?.assessment_id ?? undefined} />}
              <GraphReviewDetails gap={gap} />
              {gap.review_detail && <p>核实结论 · {gap.review_detail}</p>}
              {gap.status !== "已核实" && !gap.review_detail && gap.review_reason && (
                <p>{gap.review_reason === "conflicting_proofs"
                  ? "核实依据存在相反规则或不同限额，请对照下方原文核对适用条件。"
                  : gap.review_reason === "missing_answer"
                  ? "原依据只列出了问题或待办事项，请补充能回答问题的规则或实际结果。"
                  : gap.review_reason === "undetermined"
                  ? "现有资料尚不足以作出判断。"
                  : gap.review_reason === "scope_changed"
                  ? "待补范围已更新，可继续补充剩余资料。"
                  : "原核实依据或关联步骤已变化，需要重新核对。"}</p>
              )}
              {!gap.review_detail && gap.status !== "已核实" && <p>{gap.missing_evidence}</p>}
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
              {!!gap.verification_evidence?.length && (
                <details className="graph-gap-overview-evidence">
                  <summary>核实依据 <span>{gap.verification_evidence.length}</span></summary>
                  <ul>
                    {gap.verification_evidence.map((source) => (
                      <li key={source.citation_id ?? JSON.stringify([source.key, source.claim])}>
                        <button type="button" onClick={() => onNavigate({
                          view: "documents", analysis: overview.analysis_set_id || "",
                          release: overview.release_id || (overview.analysis_set_id ? "" : release), doc: source.document_revision_id,
                          section: source.section_revision_id, reader: "standard",
                        })}>{source.document_label} · {source.label}</button>
                        <p>{source.claim}</p>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              <GapEvidenceList evidence={gap.evidence} onSource={onNavigate}
                analysis={overview.analysis_set_id}
                release={overview.release_id || (overview.analysis_set_id ? "" : release)} />
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

function ScopeCheckbox({ label, showLabel, keys, selection, disabled, onToggle }: {
  label: string;
  showLabel?: boolean;
  keys: string[];
  selection: ReadonlySet<string>;
  disabled: boolean;
  onToggle: (keys: string[]) => void;
}) {
  const count = keys.filter((key) => selection.has(key)).length;
  return <label className="graph-gap-scope-checkbox">
    <input type="checkbox" aria-label={label} checked={count > 0 && count === keys.length}
      ref={(input) => { if (input) input.indeterminate = count > 0 && count < keys.length; }}
      disabled={disabled || !keys.length} onChange={() => onToggle(keys)} />
    {showLabel && <span>{label}</span>}
  </label>;
}

export default function BusinessGraphGapsPanel({
  project,
  projectName,
  scope,
  summary, refreshSummary, inspectionCache,
  refreshKey = 0,
  assessmentRevision,
  onRead,
  assessmentNotice,
  onLoadReceipt,
  automatic,
  taskRecord = false,
  workspaceBusy = false,
  startedAnalysisId,
  assessing = false,
  savingPreviews = false,
  onSavePreviews,
  onGeneratePreviews,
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
  summary?: GraphResult<GraphGapOverview>;
  refreshSummary?: () => void;
  inspectionCache?: InspectionCache;
  refreshKey?: number;
  assessmentRevision?: number;
  onRead?: (sequence: number) => void;
  assessmentNotice?: string;
  onLoadReceipt?: () => void;
  automatic?: GraphAutoRun;
  taskRecord?: boolean;
  workspaceBusy?: boolean;
  startedAnalysisId?: string;
  assessing?: boolean;
  savingPreviews?: boolean;
  onSavePreviews?: (ids: string[], reviewed: string[]) => Promise<GraphAutoRun | undefined>;
  onGeneratePreviews?: (keys: string[]) => Promise<string | undefined>;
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
  const batchMenu = useRef<HTMLDetailsElement>(null);
  const findingsButton = useRef<HTMLButtonElement>(null);
  const findingsId = useId();
  const [query, setQuery] = useState("");
  const [moduleFilter, setModuleFilter] = useState("");
  const [selection, setSelection] = useState<Set<string>>(() => new Set());
  const [mode, setMode] = useState<Mode>("todo");
  const [reviewing, setReviewing] = useState(false);
  const [reviewNotice, setReviewNotice] = useState("");
  const [retry, setRetry] = useState(0);
  const [status, setStatus] = useState("");
  const [graphPreview, setGraphPreview] = useState<{ target: Partial<Route>; menu?: GraphMenu; title: string }>();
  const [gapPreview, setGapPreview] = useState<string>();
  const [aiTarget, setAiTarget] = useState<string>();
  const [batchRunId, setBatchRunId] = useState<string>();
  const [findingsDisclosure, setFindingsDisclosure] = useState<{ runId: string; open: boolean }>();
  const findingsRun = automatic?.analyze_only && ["analysis_ready", "preview_ready", "applied", "partial"].includes(automatic.state)
    ? automatic : undefined;
  const currentDisclosure = findingsDisclosure?.runId === findingsRun?.id ? findingsDisclosure : undefined;
  const showFindings = !!findingsRun && (currentDisclosure?.open ?? findingsRun.id === startedAnalysisId);
  const [compare, setCompare] = useState(false);
  const [exportRequested, setExportRequested] = useState(false);
  const path = graphOverviewPath(project, scope);
  const needsFull = !summary || exportRequested || mode === "all" || mode === "held" || !!query.trim() ||
    showFindings || !!currentDisclosure;
  const version = `${refreshKey}:${assessmentRevision}:${retry}`;
  const full = useGraphResource<GraphGapOverview>(needsFull ? path : "", retry, version, onRead, path);
  const response = summary ?? full;
  const complete = needsFull && full.phase === "ready";
  const overview = response.phase === "ready" ? complete ? full.data : response.data : undefined;
  const cache = useMemo(() => graphReads<GraphGapOverview>(), [path, version, summary]);
  const details = summary && !complete ? { path, cache, onRead } : undefined;
  const preview = useModuleDetails(details, gapPreview);
  function reload() {
    setRetry(n => n + 1);
    refreshSummary?.();
  }
  const [editions, setEditions] = useState<GraphGapModule[]>();
  const [inspectKeys, setInspectKeys] = useState<string[]>();
  // The receipt can arrive after the first inspection. observeRead and
  // receive invalidate refreshKey when the receipt actually advances data.
  const inspection = useInspection(project, scope, version,
    Boolean(overview) && !graphRunActive(automatic), inspectionCache,
    summary?.phase === "ready" && !!summary.snapshot && !automatic?.analyze_only && automatic?.state !== "preview_ready",
    summary?.phase === "ready" ? summary.inspection : undefined);
  const labels = useMemo(() => new Map(overview?.modules.map((module) => [module.graph_key, module.module_label])), [overview]);
  const batchOpen = !!onSavePreviews && !!automatic?.previews?.length && batchRunId === automatic.id;
  const busy = reviewing || workspaceBusy || assessing || savingPreviews || graphRunActive(automatic);
  const canUpdate = !!overview?.can_analyze && "analysis_set_id" in scope;
  const canSelect = canUpdate && !dialog && !!onAssess && mode !== "held";
  const choices = overview?.modules ?? [];
  const gapPreviewModule = choices.find((module) => module.graph_key === gapPreview);
  const aiModule = choices.find((module) => module.graph_key === aiTarget);
  const selected = choices.filter((module) => selection.has(module.graph_key)).map((module) => module.graph_key);
  const selectedGraphs = choices.filter((module) => module.has_graph && selection.has(module.graph_key));
  const reviewScope = useRef(0);
  const [accounting, setAccounting] = useState<GraphGapOverview["operation_status"]>();
  const [checkpoint, setCheckpoint] = useState<Checkpoint>();
  const [retryGaps, setRetryGaps] = useState<Map<string, string[]>>(new Map());
  useEffect(() => {
    const saved = overview?.analysis_set_id && !overview.release_id
      ? readCheckpoint(project, overview.analysis_set_id) : undefined;
    setAccounting(undefined);
    setReviewing(false);
    setCheckpoint(saved);
    setRetryGaps(new Map());
    setReviewNotice(saved ? "发现未完成的复核，继续前将先查询原操作。" : "");
    return () => { reviewScope.current++; };
  }, [project, overview?.analysis_set_id, overview?.release_id]);
  async function inspectUsage(action?: Parameters<typeof checkReviewUsage>[3]) {
    if (!checkpoint || busy || checkpoint.body.analysis_set_id !== overview?.analysis_set_id) return;
    const generation = reviewScope.current;
    const active = () => generation === reviewScope.current;
    setReviewing(true);
    setAccounting(undefined);
    try {
      const state = await checkReviewUsage(project, checkpoint.body, active, action);
      if (!active()) return;
      setAccounting(state);
      setReviewNotice(state.next_action === "reconcile_usage" ? "仍有发送结果未确认，已隔离。估算只用于预算。"
        : state.status === "written" && state.effective_now ? "结果已写入。可核对断点并继续队列。"
        : "已核对原操作。请查看每次调用的状态。");
    } catch (error) {
      if (active()) setReviewNotice(error instanceof Error ? error.message : "核对失败，请重新查询原操作。");
    } finally {
      if (active()) {
        setReviewing(false);
        if (action) reload();
      }
    }
  }
  async function reviewSelected(retry = false, single?: { module: GraphGapModule; id: string }, resume?: Checkpoint) {
    if (!overview?.analysis_set_id || reviewing || (checkpoint && !resume)) return;
    const analysis = overview.analysis_set_id;
    const generation = reviewScope.current;
    const active = () => generation === reviewScope.current;
    const remember = (next?: Checkpoint) => {
      if (!active()) return;
      saveCheckpoint(project, analysis, next);
      setCheckpoint(next);
    };
    const selectedForReview = single ? [single.module] : retry ? choices.filter(m => retryGaps.has(m.graph_key))
      : selectedGraphs.filter(m => openCount(m) > 0);
    let targets = resume ? [resume.body, ...(resume.remaining ?? [])] : selectedForReview.map(module => ({
      analysis_set_id: analysis, graph_key: module.graph_key, operation_id: crypto.randomUUID(),
      gap_ids: single ? [single.id] : retry ? retryGaps.get(module.graph_key)! : [],
    }));
    const unfinished = new Map<string, string[]>();
    if (!targets.length) {
      setReviewNotice("所选图谱没有待核实的缺口。");
      return;
    }
    setAccounting(undefined);
    setReviewing(true);
    let done = 0;
    let operation = "";
    const skipped: string[] = [];
    try {
      const batch = targets.length > 1;
      if (batch && !resume) {
        setReviewNotice("正在核对各图谱的问题和用量，尚未调用模型。");
        targets = await prepareReviewQueue(project, targets, active, (body, message) => {
          const label = choices.find(row => row.graph_key === body.graph_key)?.module_label;
          skipped.push([label, message, "未发送"].filter(Boolean).join(" · "));
        });
        if (!active()) return;
      }
      for (const body of targets) {
        if (!active()) return;
        operation = body.operation_id;
        const module = choices.find(m => m.graph_key === body.graph_key && m.has_graph);
        if (!module || body.analysis_set_id !== analysis ||
            (!(resume && done === 0) && body.gap_ids.some(id => !module.gaps.some(g => g.gap_id === id))))
          throw new Error("授权范围或待核实问题已变化，请刷新检查。");
        const remaining = targets.slice(done + 1);
        const restoring = batch || !!resume;
        remember({ body, remaining });
        setReviewNotice(`正在核实 ${done + 1}/${targets.length} · ${module.module_label}`);
        const result = await reviewWithRecovery(project, body, done === 0 ? resume?.token : undefined, active, (pause, seconds) => {
          if (!active()) return;
          remember({ ...pause, remaining });
          setReviewNotice(`模型暂不可用，${seconds} 秒后核对断点。操作编号 ${operation}`);
        }, restoring);
        if (!active()) return;
        if (result.operation_status?.status === "rejected")
          skipped.push(module.module_label + " · 已拒绝，保留原回执，未重发");
        if (result.operation_status?.status === "no_work" && result.operation_status.next_action === "reconcile_usage") {
          skipped.push(module.module_label + " · 已隔离未确认请求，未发送");
          done++;
          continue;
        }
        if (result.operation_status?.next_action === "reconcile_usage" || result.operation_status?.status === "unconfirmed")
          throw new Error("发送结果未确认，禁止重复提交。");
        if (result.modules.some(row => row.gaps.some(g => g.review_receipt?.outcome === "unconfirmed")))
          throw new Error("发送结果未确认，禁止重复提交。");
        for (const row of result.modules) {
          for (const gap of row.gaps) {
            if (gap.review_notice) {
              const details = gap.gap_id ? result.operation_status?.citation_diagnostics?.[gap.gap_id] : undefined;
              skipped.push([row.module_label, gap.question, gap.review_notice, reviewDiagnostic(details)].filter(Boolean).join(" · "));
              if (gap.gap_id && gap.review_receipt?.outcome === "not_sent" &&
                  !result.operation_status?.gap_blockers?.[gap.gap_id]) {
                unfinished.set(row.graph_key, [...(unfinished.get(row.graph_key) ?? []), gap.gap_id]);
              }
            }
          }
        }
        done++;
      }
      remember();
      setReviewNotice(skipped.length
        ? `已检查 ${done} 张图谱。未完成 ${skipped.length} 项（${skipped.slice(0, 3).join("、")}${skipped.length > 3 ? "等" : ""}）。`
        : `已检查 ${done} 张图谱的引用资料，请查看剩余缺口及核实结论。`);
    } catch (error) {
      if (active()) setReviewNotice(`已处理 ${done} 张图谱。核实中断，${error instanceof Error ? error.message : "请查询原操作"} 操作编号 ${operation}`);
    } finally {
      if (active()) {
        setRetryGaps(unfinished);
        setReviewing(false);
        reload();
      }
    }
  }
  const allSelected = choices.length > 1 && selected.length === choices.length;
  const tooMany = selected.length > maxSelectedModules && !allSelected;
  const tree = useMemo(() => moduleTree(overview?.modules ?? []), [overview?.modules]);
  const filteredModule = tree.nodes.get(moduleFilter);
  const modules = useMemo(() => overview ? searchModules(overview.modules, mode, query, filteredModule?.bindingIds, inspection.rows) : [],
  [overview, mode, query, filteredModule, inspection.rows]);
  const visibleKeys = modules.map(({ module }) => module.graph_key);
  const hiddenSelected = selected.length - visibleKeys.filter((key) => selection.has(key)).length;
  const showSelectAll = canSelect && visibleKeys.length > 0;
  const showResultCount = mode === "held" || !!(query.trim() || filteredModule || mode !== "todo");
  const shownChecks = modules.reduce((total, row) => total + countChecks(inspection.rows?.get(row.module.graph_key)), 0);
  const pendingReview = modules.reduce((total, row) => total + row.gaps.filter(gap => gap.status === "待验证").length, 0);
  const shownGaps = modules.reduce((total, row) => total + openCount(row.module, row.gaps), 0);
  useEffect(() => {
    const node = modal.current;
    node?.showModal();
    return () => node?.close();
  }, [dialog]);

  function toggleSelection(keys: string[]) {
    setSelection((previous) => {
      const next = new Set(previous);
      if (keys.every((key) => previous.has(key))) {
        keys.forEach((key) => next.delete(key));
      } else {
        keys.forEach((key) => next.add(key));
      }
      return next;
    });
  }

  function closeBatchMenu() {
    const menu = batchMenu.current;
    if (!menu) return;
    menu.querySelector("summary")?.focus({ preventScroll: true });
    menu.open = false;
  }

  async function generate(keys = allSelected ? [] : selectedGraphs.map((module) => module.graph_key)) {
    const id = await onGeneratePreviews?.(keys);
    if (id) setBatchRunId(id);
  }

  async function saveSelection(ids: string[], reviewed: string[]) {
    const run = await onSavePreviews?.(ids, reviewed);
    if (!run) return false;
    const picked = new Set(ids);
    const saved = new Set(run.updates.map(({ graph_key }) => graph_key));
    const completed = new Set((automatic?.previews ?? [])
      .filter(({ id, graph_key }) => picked.has(id) && saved.has(graph_key))
      .map(({ graph_key }) => graph_key));
    if (completed.size) {
      setSelection((previous) => new Set([...previous].filter((key) => !completed.has(key))));
    }
    return true;
  }

  function previewGraph(target: Partial<Route>, menu?: GraphMenu) {
    const module = overview?.modules.find((item) => item.graph_key === target.graph);
    if (target.view === "business-graph" && module?.has_graph) {
      setGraphPreview({ target, menu, title: module.module_label });
    } else {
      onNavigate(target, menu);
    }
  }

  const content = (
    <>
      {onClose ? <header className="graph-gap-overview-heading">
        <div>
          <h2 id={heading}>图谱资料缺口</h2>
          <p>{projectName} · {"release_id" in scope
            ? ["历史版本（只读）", overview?.release_no].filter(Boolean).join(" · ")
            : "当前工作区"}</p>
        </div>
        <button type="button" aria-label="关闭图谱资料缺口" onClick={onClose}><X size={17} /></button>
      </header> : <h2 id={heading} className="graph-gap-visually-hidden">资料缺口</h2>}
      {response.phase === "loading" && <p className="graph-gap-overview-note" role="status">正在读取模块图谱…</p>}
      {response.phase === "unavailable" && <p className="graph-gap-overview-note" role="status">当前范围无法读取图谱资料缺口。</p>}
      {response.phase === "failed" && (
        <div className="graph-gap-overview-note" role="alert">
          图谱资料缺口暂时无法读取
          <button type="button" onClick={reload}>重试</button>
        </div>
      )}
      {overview && (
        <>
          <section className="graph-gap-overview-toolbar" aria-label="图谱资料缺口筛选和导出">
            <div className="graph-gap-overview-summary">
              <div className="graph-gap-overview-totals" aria-live="polite">
                <p><strong>{overview.gap_count}</strong> 处资料缺口</p>
                <p>{overview.module_count} 个模块 · {overview.available_count} 张图谱</p>
                {overview.versioned && overview.analysis_set_id && !overview.release_id && !!overview.closed_gap_count &&
                  (mode === "all" ? <p>已核实 {overview.closed_gap_count} 处</p> :
                    <button type="button" onClick={() => setMode("all")}>
                      已核实 {overview.closed_gap_count} 处 · 查看全部状态
                    </button>)}
                {inspection.rows ? <InspectionSummary rows={inspection.rows} /> :
                  <span role="status">{inspection.failed ? "业务检查未完成，请重试" : "正在核对业务完整性…"}</span>}
              </div>
              <div className="graph-gap-overview-actions">
                <button type="button" disabled={busy} onClick={() => selected.length ? setInspectKeys(selected) : inspection.refresh()}>检查业务完整性</button>
                {overview.analysis_set_id && <button type="button" aria-expanded={compare}
                  onClick={() => setCompare(!compare)}>{compare ? "收起对比" : "对比核实状态"}</button>}
                {canUpdate && onImport && (
                  <button type="button" onClick={onImport}>
                    <Upload size={15} aria-hidden="true" /> 导入补充资料
                  </button>
                )}
                {canUpdate && dialog && onAssess && <button type="button" disabled={busy}
                  onClick={() => onAssess([])}>分析缺口</button>}
                {onManage && (canUpdate || !dialog) && <button type="button" onClick={onManage}>
                  {dialog ? "在知识管理分析缺口" : "查看当前分析"}
                </button>}
                {(overview.gap_count > 0 || overview.available_count < overview.module_count) && (
                  <GapPromptExport prepare={complete ? undefined : () => setExportRequested(true)} overview={overview} project={project} projectName={projectName} onStatus={setStatus} />
                )}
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
                {Object.entries(modes).filter(([key]) => key !== "held" || canUpdate).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </div>
            {canSelect && choices.length > 0 && <div className="graph-gap-selection" role="group" aria-label="已选模块操作">
              <div className="graph-gap-selection-info">
                <p role="status">
                  {selected.length ? `已选 ${selected.length} 个模块${allSelected ? " · 全工作区" : ""}` : "请先勾选模块"}
                  {hiddenSelected > 0 && ` · ${hiddenSelected} 个在筛选范围外`}
                  {selected.length > selectedGraphs.length && ` · ${selected.length - selectedGraphs.length} 个模块暂无可读图谱`}
                </p>
                {hiddenSelected > 0 && <button type="button" className="graph-gap-clear-selection"
                  disabled={busy} onClick={() => setSelection(new Set())}>清空选择</button>}
              </div>
              <div className="graph-gap-selection-actions">
                <details ref={batchMenu} className="graph-gap-action-menu graph-gap-batch-menu"
                  onKeyDown={closeMenuOnEscape} onBlur={closeMenuOnBlur}>
                  <summary>批量操作 <ChevronDown size={14} aria-hidden="true" /></summary>
                  <div className="graph-gap-menu-content">
                    <button type="button" disabled={busy || !selected.length}
                      onClick={() => { closeBatchMenu(); setSelection(new Set()); }}>清空本次选择</button>
                    <button type="button" disabled={busy || !selected.length}
                      onClick={() => { closeBatchMenu(); setInspectKeys(selected); }}>导出 Codex 补充任务</button>
                    {canUpdate && <button type="button" disabled={busy || !selectedGraphs.length}
                      onClick={() => { closeBatchMenu(); setEditions(selectedGraphs); }}>AI 整理节点详情</button>}
                    {!allSelected && <button type="button" disabled={busy}
                      onClick={() => { closeBatchMenu(); onAssess?.([]); }}>分析全工作区</button>}
                  </div>
                </details>
                <button type="button" disabled={busy || !selected.length || tooMany}
                  title="同时检查当前图谱的业务场景覆盖"
                  onClick={() => onAssess?.(allSelected ? [] : selected)}>
                  分析缺口
                </button>
                {overview.versioned && <button type="button" disabled={busy || !!checkpoint || !selectedGraphs.length || tooMany}
                  title="使用项目配置的模型逐项核对图谱已引用的原文，更新工作区缺口"
                  onClick={() => void reviewSelected()}>AI 重新核实</button>}
                {canUpdate && retryGaps.size > 0 && !checkpoint && <button type="button" disabled={reviewing}
                  onClick={() => void reviewSelected(true)}>重试未发送项</button>}
                {onGeneratePreviews && <button type="button" className="primary"
                  disabled={busy || !selected.length || tooMany || (selected.length > 1 && !selectedGraphs.length)}
                  onClick={() => selected.length === 1 ? setAiTarget(selected[0]) : void generate()}>
                  AI 生成图谱
                </button>}
              </div>
              {selected.length > 1 && <p className="graph-gap-overview-note">
                批量智能完善 {selectedGraphs.length} 张已有图谱，确认后才保存。
                {selected.length > selectedGraphs.length && "未建图模块请单独生成。"}
              </p>}
              {tooMany && <p role="alert">请选择全部模块，或将本次选择减至 {maxSelectedModules} 个模块以内。</p>}
            </div>}
            {status && <p role="status">{status}</p>}
            {canUpdate && checkpoint && !reviewing && <div className="graph-gap-overview-note">
              <p>复核操作 {checkpoint.body.operation_id} · 另有 {checkpoint.remaining?.length ?? 0} 张图谱尚未开始</p>
              <button type="button" disabled={busy} onClick={() => void inspectUsage()}>核对用量和回执</button>
              {accounting && accounting.operation_id === checkpoint.body.operation_id && <>
                {accounting.disposition === "legacy_missing_receipt" && <p>旧版未保存可核对的最终回执，请保留隔离。</p>}
                {accounting.usage_attempts?.map(item => <p key={item.attempt_id}>
                  {item.phase === "original" ? "首次核实" : "补充核对"} · {item.attempt_id} ·
                  {item.usage_basis === "actual"
                    ? (item.input_tokens === undefined ? " 有用量回执" : ` 输入 ${item.input_tokens}、输出 ${item.output_tokens} Token`)
                    : item.provider_usage ? " 保留原预算记录" : item.usage_basis === "estimated" ? ` 预算估算 ${item.budget_tokens === undefined ? "" : item.budget_tokens + " Token"}，实际用量未知`
                    : item.usage_basis === "not_sent" ? " 未发送" : " 用量待确认"}
                  {item.attempt_state === "unconfirmed" && " · 结果未确认"}
                  {item.disposition === "legacy_missing_receipt" && " · 旧版缺少最终回执和上游追踪编号，不能本地恢复"}
                  {item.disposition === "awaiting_provider" && " · 等待供应商核账，请勿重发"}
                  {item.disposition === "receipt_requires_validation" && " · 暂未通过本地恢复检查"}
                  {item.disposition === "metered_without_result" && " · 已核对用量，仍缺少业务结果"}
                  {item.provider_usage && ` · 供应商输入 ${item.provider_usage.input_tokens}、输出 ${item.provider_usage.output_tokens} Token`}
                  {accounting.recoverable_attempt_ids?.includes(item.attempt_id) &&
                    <button type="button" disabled={busy} onClick={() => void inspectUsage({ restore: item.attempt_id })}>
                      校验并恢复本地回执（不调用模型）
                    </button>}
                </p>)}
                {accounting.isolated_resume_token && !!accounting.isolated_gap_ids?.length &&
                  <button type="button" disabled={busy || accounting.retry_after_seconds !== 0}
                    onClick={() => void inspectUsage({ continueIsolated: accounting.isolated_resume_token!, gapIds: accounting.isolated_gap_ids! })}>
                    仅继续 {accounting.isolated_gap_ids.length} 个未发送问题（将调用模型）
                  </button>}
                {accounting.next_action === "reconcile_usage" && !accounting.isolated_resume_token &&
                  !!checkpoint.remaining?.length && <button type="button" disabled={busy} onClick={() => {
                    const [body, ...remaining] = checkpoint.remaining!;
                    saveCheckpoint(project, body.analysis_set_id, { body, remaining });
                    setCheckpoint({ body, remaining });
                    setAccounting(undefined);
                    setReviewNotice(`已跳过操作 ${checkpoint.body.operation_id}，服务端保留原记录。请核对下一张图谱的断点。`);
                  }}>保留隔离，切换到下一张图谱</button>}
              </>}
              <button type="button" disabled={busy}
                onClick={() => void reviewSelected(false, undefined, checkpoint)}>{checkpoint.remaining?.length ? "核对断点，跳过已拒绝项并继续" : "从断点继续"}</button>
              <button type="button" disabled={busy} onClick={() => {
                if (overview.analysis_set_id) saveCheckpoint(project, overview.analysis_set_id);
                setCheckpoint(undefined);
                setReviewNotice("已清除本页队列，服务端原操作及计费保护仍保留。");
              }}>放弃本页队列</button>
            </div>}
            {reviewNotice && <p className="graph-gap-overview-note" role="status">{reviewNotice}</p>}
            {assessmentNotice && <p className="graph-gap-overview-note" role="alert">{assessmentNotice}</p>}
            {workspaceBusy && <p role="status">当前工作区有任务正在运行，返回图谱管理可查看进度。</p>}
            {onLoadReceipt && !assessing && <button type="button" onClick={onLoadReceipt}>查看最近一次图谱更新回执</button>}
            {(automatic || assessing) && <GraphGapAnalysisReceipt taskRecord={taskRecord} overview={overview} run={automatic} submitting={assessing}
              onResolve={onResolve} onNavigate={previewGraph}
              onPreview={onSavePreviews && automatic?.previews?.length
                ? () => setBatchRunId(automatic.id) : undefined}
              findingsAction={findingsRun && <button ref={findingsButton} type="button" aria-expanded={showFindings}
                aria-controls={showFindings || currentDisclosure ? findingsId : undefined}
                onClick={() => setFindingsDisclosure({ runId: findingsRun.id, open: !showFindings })}>
                {showFindings ? "收起补齐清单" : "查看补齐清单"}
              </button>} />}
          </section>
          {needsFull && !complete && (full.phase === "loading" ? <p role="status">正在读取全部缺口详情…</p> :
            <p role="alert">缺口详情暂时无法读取 <button type="button" onClick={reload}>重试</button></p>)}
          {compare && overview.analysis_set_id && <GraphGapComparison project={project} analysis={overview.analysis_set_id} onRead={onRead}
            key={JSON.stringify([project, overview.analysis_set_id, version])} />}
          {complete && findingsRun && (showFindings || currentDisclosure) && <div id={findingsId} hidden={!showFindings}>
            {showFindings && <CoverageAnalysis project={project} id={findingsRun.id} labels={labels} busy={busy}
              onGenerate={onGeneratePreviews ? (keys) => void generate(keys) : undefined} />}
            <GraphGapFindingsPanel key={findingsRun.id} project={project} projectName={projectName}
              overview={overview} run={findingsRun} onSource={onNavigate} onCollapse={() => {
                setFindingsDisclosure({ runId: findingsRun.id, open: false });
                findingsButton.current?.focus();
              }} />
          </div>}
          {(complete || (!query.trim() && mode !== "all")) && <section className="graph-gap-overview-results" aria-label="模块缺口清单">
            {(showSelectAll || showResultCount) &&
              <div className="graph-gap-results-header">
                {showSelectAll && <ScopeCheckbox label="全选当前结果" showLabel
                  keys={visibleKeys} selection={selection} disabled={busy} onToggle={toggleSelection} />}
                {mode === "held" && complete && <p role="status">模型发送受限 {modules.reduce((n, row) => n + row.gaps.length, 0)} 题，含已核实题。核实状态不受影响。</p>}
                {showResultCount && mode !== "held" &&
                  <p role="status">当前显示 {modules.length} 个模块 · {complete ? `${shownGaps - pendingReview} 处待补资料` : `${shownGaps} 处资料缺口`}{pendingReview > 0 && ` · ${pendingReview} 处待验证`}{!dialog && shownChecks > shownGaps && ` · ${shownChecks} 项待完善`}</p>}
              </div>}
            {!overview.modules.length ? (
              <p role="status">当前范围没有可查看的模块图谱。</p>
            ) : !modules.length && mode === "todo" && !query.trim() && !filteredModule ? (
              <div className="graph-gap-empty-results">
                <p role="status">{inspection.rows ? "当前检查范围内未发现待完善项。" : inspection.failed ? "检查未完成，请重试。" : "正在检查业务完整性…"}</p>
                {!dialog && <button type="button" onClick={() => setMode("all")}>查看全部模块</button>}
              </div>
            ) : !modules.length ? (
              <p role="status">没有匹配的模块或缺口。</p>
            ) : (
              <GraphModuleGroups rows={modules} label="资料缺口业务分组"
                className={canSelect ? "graph-gap-module-list-selectable" : undefined}
                filter={query.trim() || filteredModule?.id || ""}
                positionKey={`gaps:${project}:${new URLSearchParams(scope)}`}
                renderSummary={(rows) => {
                  const count = rows.reduce((total, row) => total + openCount(row.module, row.gaps), 0);
                  const pending = rows.reduce((sum, row) => sum + countChecks(inspection.rows?.get(row.module.graph_key)), 0);
                  return `${rows.length} 个模块 · ${count} 处待补资料${pending ? ` · ${pending} 项待完善` : ""}`;
                }}
                renderGroupControl={canSelect ? (group, rows) => <ScopeCheckbox label={`选择分组：${group.label}`}
                  keys={rows.map(({ module }) => module.graph_key)}
                  selection={selection} disabled={busy} onToggle={toggleSelection} /> : undefined}
                renderRow={({ module, gaps }) => <ModuleGaps project={project} details={details} revision={version} key={module.graph_key} module={module} gaps={gaps}
                  overview={overview} onNavigate={previewGraph} selected={selection.has(module.graph_key)} disabled={busy}
                  audit={inspection.rows?.get(module.graph_key)} failed={inspection.failed}
                  onInspect={() => setInspectKeys([module.graph_key])}
                  onReview={canUpdate && overview.versioned && !checkpoint ? id => void reviewSelected(false, { module, id }) : undefined}
                  onOpenGaps={() => setGapPreview(module.graph_key)}
                  onToggle={canSelect ? () => toggleSelection([module.graph_key]) : undefined} />}
              />
            )}
          </section>}
          {editions && overview.analysis_set_id && <GraphEditions project={project} analysis={overview.analysis_set_id}
            modules={editions} close={() => setEditions(undefined)} />}
          {inspectKeys && <InspectionDetails key={inspection.key} project={project} scope={scope} keys={inspectKeys}
            onClose={() => setInspectKeys(undefined)} onSource={(doc, section) => {
              setInspectKeys(undefined);
              onNavigate({ view: "documents", doc, section, analysis: overview.analysis_set_id || "", release: overview.release_id || "" });
            }} />}
          {gapPreviewModule && <ReferenceDialog title={`${gapPreviewModule.module_label} · 资料缺口预览`}
            className="graph-gap-saved-preview" onClose={() => setGapPreview(undefined)}>
            {preview.notice ?? <GraphGapFindingsPanel key={gapPreviewModule.graph_key} project={project} projectName={projectName}
              overview={preview.data ?? overview} moduleKey={gapPreviewModule.graph_key} onSource={(target) => {
                setGapPreview(undefined);
                onNavigate(target);
              }} onLocate={(location) => {
                setGapPreview(undefined);
                previewGraph(graphPosition(overview, gapPreviewModule, location), gapPreviewModule.menu);
              }} />}
          </ReferenceDialog>}
          {aiModule && canSelect && <Suspense fallback={<p role="status">正在读取图谱生成设置…</p>}>
            <ModuleGraphGeneration smart={aiModule.has_graph ? () => {
              setAiTarget(undefined);
              void generate([aiModule.graph_key]);
            } : undefined} project={project} scope={scope} module={aiModule} onClose={() => setAiTarget(undefined)}
              onSaved={(saved) => {
                setAiTarget(undefined);
                reload();
                setStatus(saved.scenario_key ? "已保存新增场景。" : "已保存图谱。");
              }} />
          </Suspense>}
          {(graphPreview || batchOpen) && <Suspense fallback={<p role="status">正在载入图谱预览…</p>}>
            {graphPreview ? <SavedGraphPreview project={project} target={graphPreview.target} title={graphPreview.title}
              onClose={() => setGraphPreview(undefined)} onOpen={(target) => {
                setGraphPreview(undefined);
                onNavigate(target, graphPreview.menu);
              }} /> : automatic && onSavePreviews && <GraphBatchPreview
                key={automatic.id} project={project}
                run={automatic} saving={savingPreviews} error={assessmentNotice} labels={labels} onSave={saveSelection}
                onClose={() => setBatchRunId(undefined)} />}
          </Suspense>}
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
