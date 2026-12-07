import BusinessGraphOfflineReplay from "./BusinessGraphOfflineReplay";
import BusinessGraphDiscovery from "./BusinessGraphDiscovery";
import BusinessGraphIssues from "./BusinessGraphIssues";
import BusinessGraphEvolution from "./BusinessGraphEvolution";
import { GraphBuildProgress, type Task } from "./ProjectTasks";
import { api, mutation } from "../../web/src/api";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Clock3, ListChecks, Network, Search, Upload } from "lucide-react";
import {
  graphDestination,
  graphOverviewPath,
  groupGraphModules,
  matchGraphModules,
  useGraphResource,
  type GraphGapModule,
  type GraphGapOverview,
  type GraphMenu,
  type GraphResult,
  type GraphScope,
} from "./businessGraph";
import type { Route } from "./studioNavigation";
import "./BusinessGraphDirectory.css";

const modes = {
  all: "全部模块",
  available: "有图谱",
  gaps: "有资料缺口",
  unavailable: "暂无可读图谱",
};
type Mode = keyof typeof modes;
type DirectoryPosition = {
  key: string;
  query: string;
  mode: Mode;
  scrollTop: number;
};
type DirectoryPositionState = { vksGraphDirectoryPosition: DirectoryPosition };
type AdoptionPreview = {
  eligible: number;
  eligible_graph_keys?: string[];
  skipped: string[];
  fingerprint: string;
  empty_workspace: boolean;
  backup_verification?: { status: keyof typeof backupMessages; created_at?: string };
};
const backupMessages = {
  owner_only: "备份校验结果由实例所有者查看。",
  no_backup: "尚无已登记的实例备份。",
  failed: "最近一次实例备份的清单校验未通过，请检查备份设置和仓库。",
  verified: "最近一次实例备份的清单校验通过。",
};

function initialPosition(key: string): DirectoryPosition {
  const saved = history.state?.vksGraphDirectoryPosition as Partial<DirectoryPosition> | undefined;
  if (saved?.key === key && typeof saved.query === "string" && saved.mode &&
      Object.hasOwn(modes, saved.mode) && typeof saved.scrollTop === "number" &&
      Number.isFinite(saved.scrollTop) && saved.scrollTop >= 0) {
    return { key, query: saved.query, mode: saved.mode, scrollTop: saved.scrollTop };
  }
  return { key, query: "", mode: "all", scrollTop: 0 };
}

function openGapCount(module: GraphGapModule) {
  return module.open_gap_count ?? module.gaps.filter(({ status }) => status !== "已核实").length;
}

function matchesMode(module: GraphGapModule, mode: Mode) {
  if (mode === "available") return module.has_graph;
  if (mode === "gaps") return openGapCount(module) > 0;
  if (mode === "unavailable") return !module.has_graph;
  return true;
}

export default function BusinessGraphDirectory({
  accountId,
  project,
  projectName,
  scope,
  refreshKey = 0,
  response,
  onRetry,
  requestedGraph,
  diagnostic = false,
  discoveryRun,
  onCloseDiscovery,
  onGaps,
  onImport,
  onOpenCurrent,
  onOpen,
  onOpenDefault,
  onHistory,
  canAdopt,
  onAdopted,
  onTask,
  tab,
  onTab,
  onNavigate,
}: {
  accountId: string;
  project: string;
  projectName: string;
  scope: GraphScope;
  refreshKey?: number;
  response: GraphResult<GraphGapOverview>;
  onRetry: () => void;
  requestedGraph?: Pick<Route, "graph" | "scenario" | "panel">;
  diagnostic?: boolean;
  discoveryRun?: string;
  onCloseDiscovery?: () => void;
  onOpenDefault?: (destination: Partial<Route>) => void;
  onHistory?: (graph: string, label: string, fromState: DirectoryPositionState) => void;
  canAdopt?: boolean;
  onAdopted?: () => void;
  tab: "" | "progress" | "records";
  onTab: (tab: "" | "progress" | "records", position: DirectoryPositionState) => void;
  onNavigate: (target: Partial<Route>) => void;
  onTask: (task: Task, position: DirectoryPositionState) => void;
  onGaps: (fromState: DirectoryPositionState) => void;
  onImport: () => void;
  onOpenCurrent: () => void;
  onOpen: (
    destination: Partial<Route>,
    menu: GraphMenu,
    fromState: DirectoryPositionState,
  ) => void;
}) {
  const key = `${accountId}:${project}:${new URLSearchParams(scope)}`;
  const [position] = useState(() => initialPosition(key));
  const [query, setQuery] = useState(position.query);
  const [mode, setMode] = useState(position.mode);

  const [showEvidence, setShowEvidence] = useState(false);
  const [showIssues, setShowIssues] = useState(false);
  const [showDiscovery, setShowDiscovery] = useState(false);
  const [showReplay, setShowReplay] = useState(false);
  const [adoption, setAdoption] = useState<AdoptionPreview>();
  const [adoptionBusy, setAdoptionBusy] = useState(false);
  const [adoptionError, setAdoptionError] = useState("");
  const adoptionRequest = useRef<AbortController | undefined>(undefined);
  const adoptionPath = `/api/v5/projects/${encodeURIComponent(project)}/graphs/adoption`;
  const directory = useRef<HTMLElement>(null);
  const restoreScroll = useRef<number | null>(position.scrollTop);
  const path = graphOverviewPath(project, scope);
  const ready = !!path;
  const overview = response.phase === "ready" ? response.data : undefined;
  const canAnalyze = overview?.can_analyze ?? canAdopt;
  const construction = useGraphResource<GraphGapOverview>(
    tab === "progress" && path ? `${path}&construction=true` : "", String(refreshKey),
  );
  const destinationModule = requestedGraph
    ? overview?.modules.find((module) => module.graph_key === requestedGraph.graph && module.has_graph)
    : onOpenDefault && overview
      ? groupGraphModules(matchGraphModules(overview.modules, ""))
          .flatMap((group) => group.rows).find(({ module }) => module.has_graph)?.module
      : undefined;
  const savedWithoutGraphs = "release_id" in scope && overview?.available_count === 0;
  const rows = useMemo(() =>
    matchGraphModules(overview?.modules.filter((module) => matchesMode(module, mode)) || [], query),
  [overview, mode, query]);
  const groups = useMemo(() => groupGraphModules(rows), [rows]);
  const scopeLabel = "release_id" in scope
    ? ["历史版本（只读）", overview?.release_no].filter(Boolean).join(" · ")
    : "当前工作区";

  useEffect(() => {
    if (!overview || !destinationModule || !onOpenDefault) return;
    const scenario = destinationModule.scenarios.some((item) => item.key === requestedGraph?.scenario)
      ? requestedGraph?.scenario : undefined;
    const destination = graphDestination(overview, destinationModule, scenario);
    if (requestedGraph?.panel) destination.panel = requestedGraph.panel;
    onOpenDefault(destination);
  }, [overview, destinationModule, requestedGraph, onOpenDefault]);

  useLayoutEffect(() => {
    if (overview && directory.current && restoreScroll.current !== null) {
      directory.current.scrollTop = restoreScroll.current;
      restoreScroll.current = null;
    }
  }, [overview]);

  useEffect(() => () => adoptionRequest.current?.abort(), []);

  async function adopt() {
    const controller = new AbortController();
    adoptionRequest.current = controller;
    const { signal } = controller;
    setAdoptionBusy(true);
    setAdoptionError("");
    try {
      if (adoption) {
        await api(adoptionPath, { ...mutation("POST", { fingerprint: adoption.fingerprint }), signal });
        setAdoption(undefined);
        onAdopted?.();
      } else {
        setAdoption(await api<AdoptionPreview>(`${adoptionPath}?verify_backup=true`, { signal }));
      }
    } catch (error) {
      if (!signal.aborted && !(error instanceof DOMException && error.name === "AbortError")) {
        setAdoptionError(error instanceof Error ? error.message : "暂时无法接入图谱。");
      }
    } finally {
      if (adoptionRequest.current === controller) {
        adoptionRequest.current = undefined;
        setAdoptionBusy(false);
      }
    }
  }

  function capturePosition(): DirectoryPositionState {
    return {
      vksGraphDirectoryPosition: { key, query, mode, scrollTop: directory.current?.scrollTop || 0 },
    };
  }

  return (
    <section className="graph-directory" ref={directory} aria-label="关联图谱目录">
      {showReplay && (overview?.can_replay || response.phase === "loading") && <BusinessGraphOfflineReplay project={project}
        onClose={() => setShowReplay(false)} onApplied={() => onAdopted?.()} />}
      {showEvidence && canAnalyze && "analysis_set_id" in scope && <BusinessGraphEvolution
        project={project} analysis={scope.analysis_set_id} onClose={() => setShowEvidence(false)} />}
      {showIssues && <BusinessGraphIssues project={project} onClose={() => setShowIssues(false)}
        analysis={canAdopt && "analysis_set_id" in scope ? scope.analysis_set_id : undefined} />}
      {(showDiscovery || discoveryRun) && canAnalyze && "analysis_set_id" in scope && (
        <BusinessGraphDiscovery key={discoveryRun || "discover"} project={project} analysis={scope.analysis_set_id}
          initialRun={discoveryRun} modules={overview?.modules || []} onClose={() => {
            setShowDiscovery(false);
            if (discoveryRun) onCloseDiscovery?.();
          }}
          onOpenTarget={(target) => {
            const module = overview?.modules.find((item) => item.graph_key === target.graph_key);
            if (!overview || !module) return;
            setShowDiscovery(false);
            const destination = graphDestination(overview, module, target.scenario_key);
            onOpen({ ...destination, step: target.step_key }, module.menu, capturePosition());
          }}
          onOpenScene={(menu, scenario) => {
            setShowDiscovery(false);
            onOpen({
              view: "business-graph", release: "", analysis: scope.analysis_set_id,
              graph: menu.graph_key, package: menu.package_key, scenario, panel: "flow",
              step: "", edge: "", effect: "", impact: "",
            }, menu, capturePosition());
          }} />
      )}
      <div className="graph-directory-frame">
        <header className="graph-directory-heading">
          <div>
            <h1><Network size={25} aria-hidden="true" /> 关联图谱</h1>
            {ready && <p>{projectName} · {scopeLabel}</p>}
          </div>
          <div className="graph-directory-heading-actions">
            {diagnostic && canAnalyze && "analysis_set_id" in scope && (
              <>
                <button type="button" onClick={() => setShowEvidence(true)}>项目证据</button>
                <button type="button" onClick={() => setShowDiscovery(true)}>项目发现</button>
              </>
            )}
            {diagnostic && overview?.can_replay && <button type="button" onClick={() => setShowReplay(true)}>重放离线修订</button>}
            {diagnostic && <button type="button" onClick={() => setShowIssues(true)}>业务问题</button>}
            <button type="button" className="primary" disabled={!ready} onClick={() => onGaps(capturePosition())}>
              <ListChecks size={16} aria-hidden="true" /> 图谱资料缺口
            </button>
            <details className="graph-directory-more">
              <summary>更多</summary>
              <button type="button" disabled={!ready} onClick={onImport}>
                <Upload size={16} aria-hidden="true" /> 导入图谱
              </button>
            </details>
          </div>
        </header>
        <nav className="graph-directory-tabs" aria-label="关联图谱页面">
          {([["", "图谱目录"], ["progress", "构建进度"], ["records", "构建记录"]] as const).map(([value, label]) =>
            <button type="button" key={value} aria-current={tab === value ? "page" : undefined}
              onClick={() => { if (tab !== value) onTab(value, capturePosition()); }}>{label}</button>)}
        </nav>
        {tab && overview && <GraphBuildProgress key={`${key}:${tab}`} project={project} scope={scope} overview={overview}
          construction={construction.phase === "ready" ? construction.data : undefined}
          mode={tab} onOpen={(task) => onTask(task, capturePosition())}
          onNavigate={onNavigate} onRecords={() => onTab("records", capturePosition())}
          onGraph={(key) => {
            const module = overview.modules.find((item) => item.graph_key === key);
            if (module) onOpen(graphDestination(overview, module), module.menu, capturePosition());
          }} />}
        {diagnostic && !tab && canAdopt && overview && "analysis_set_id" in scope && !overview.versioned && (
          <section className="graph-directory-note" aria-label="接入版本管理">
            <p>启用版本化后可应用图谱建议。</p>
            {adoption ? <>
              <p>{adoption.empty_workspace ? "可以初始化版本化图谱并保存第一个场景。" : `可接入 ${adoption.eligible} 张，待核对 ${adoption.skipped.length} 张。`}</p>
              {!!adoption.eligible_graph_keys?.length && <details>
                <summary>查看接入范围</summary>
                <ul>{adoption.eligible_graph_keys.map((key) => <li key={key}>
                  {overview.modules.find((module) => module.graph_key === key)?.module_label || key}
                </li>)}</ul>
              </details>}
              {adoption.skipped.length > 0 && <details>
                <summary>查看待核对项</summary>
                <ul>{adoption.skipped.map((key) => <li key={key}>
                  {overview.modules.find((module) => module.graph_key === key)?.module_label || key}
                </li>)}</ul>
              </details>}
              {adoption.backup_verification && <p>
                {backupMessages[adoption.backup_verification.status]}
                {adoption.backup_verification.created_at && <>备份时间 <time dateTime={adoption.backup_verification.created_at}>
                  {new Date(adoption.backup_verification.created_at).toLocaleString("zh-CN")}
                </time></>}
              </p>}
              <button type="button" disabled={adoptionBusy || !(adoption.eligible || adoption.empty_workspace)} onClick={() => void adopt()}>
                {adoption.empty_workspace ? "初始化版本化图谱" : "接入并保存记录"}
              </button>
              <button type="button" disabled={adoptionBusy} onClick={() => setAdoption(undefined)}>返回预检</button>
            </> : <button type="button" disabled={adoptionBusy} onClick={() => void adopt()}>预检并接入版本管理</button>}
            {adoptionBusy && <p role="status">正在核对图谱与工作区…</p>}
            {adoptionError && <p role="alert">{adoptionError}</p>}
          </section>
        )}
        {!ready && <p className="graph-directory-note" role="status">请选择项目和资料范围。</p>}
        {ready && response.phase === "loading" && (
          <p className="graph-directory-note" role="status">正在读取关联图谱…</p>
        )}
        {response.phase === "unavailable" && (
          <p className="graph-directory-note" role="status">当前范围无法读取关联图谱。</p>
        )}
        {response.phase === "failed" && (
          <div className="graph-directory-note" role="alert">
            关联图谱目录暂时无法读取
            <button type="button" onClick={onRetry}>重试</button>
          </div>
        )}
        {overview && destinationModule && onOpenDefault && <p className="graph-directory-note" role="status">正在打开图谱…</p>}
        {!tab && overview && !(destinationModule && onOpenDefault) && (
          <>
            <div className="graph-directory-toolbar">
              <p>{overview.module_count} 个模块 · {overview.available_count} 张图谱 · {overview.gap_count} 处资料缺口</p>
              <div className="graph-directory-filters" role="group" aria-label="筛选关联图谱">
                <label>
                  <Search size={16} aria-hidden="true" />
                  <input
                    type="search"
                    aria-label="搜索关联图谱"
                    placeholder="搜索菜单、模块或场景"
                    value={query}
                    onChange={(event) => setQuery(event.target.value)}
                  />
                </label>
                <select aria-label="筛选图谱状态" value={mode} onChange={(event) => setMode(event.target.value as Mode)}>
                  {Object.entries(modes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select>
              </div>
            </div>
            {requestedGraph && !destinationModule && (
              <p className="graph-directory-note" role="status">所选版本暂无该模块的可读图谱。</p>
            )}
            {(query.trim() || mode !== "all") && (
              <p className="graph-directory-count" role="status">当前显示 {rows.length} 个模块</p>
            )}
            {savedWithoutGraphs && (
              <div className="graph-directory-note graph-directory-recovery">
                <p role="status">该保存版本暂无可读图谱。</p>
                <button type="button" onClick={onOpenCurrent}>查看当前资料的关联图谱</button>
              </div>
            )}
            {!overview.modules.length ? (
              !savedWithoutGraphs && <p className="graph-directory-note" role="status">当前范围没有可查看的图谱入口。</p>
            ) : !rows.length ? (
              <p className="graph-directory-note" role="status">没有匹配的模块或业务场景。</p>
            ) : (
              <div className="graph-directory-results">
                <div className="graph-directory-columns" aria-hidden="true">
                  <span>模块</span><span>业务场景</span><span>资料缺口</span><span>操作</span>
                </div>
                <ul role="list" aria-label="模块图谱">
                  {groups.map(({ group, rows: modules }) => {
                    const entries = modules.map(({ module, scenes, scenario }) => {
                      const openGaps = openGapCount(module);
                      return (
                        <li key={module.graph_key} className="graph-directory-row">
                          <div className="graph-directory-module">
                            {group ? <h3>{module.module_label}</h3> : <h2>{module.module_label}</h2>}
                            {!module.has_graph && <p>暂无可读图谱</p>}
                          </div>
                          <p className="graph-directory-scenes" title={scenes.map((scene) => scene.label).join("、")}>
                            {scenes.slice(0, 3).map((scene) => scene.label).join("、") || "—"}
                            {scenes.length > 3 && <small>另 {scenes.length - 3} 个</small>}
                          </p>
                          <p className={"graph-directory-gaps" + (openGaps ? " has-gaps" : "")}>
                            {module.has_graph ? <>{openGaps} <span className="graph-directory-mobile-caption">处待处理</span></> : "—"}
                          </p>
                          <div className="graph-directory-row-actions">
                            <button
                            type="button"
                            className="graph-directory-open"
                            disabled={adoptionBusy}
                            aria-label={module.has_graph ? `查看${module.module_label}图谱` : `打开${module.module_label}图谱入口`}
                            onClick={() => onOpen(graphDestination(overview, module, scenario), module.menu, capturePosition())}
                          >
                            {module.has_graph ? "查看图谱" : "打开入口"}
                            <ArrowRight size={14} aria-hidden="true" />
                            </button>
                            {module.has_graph && onHistory && (
                              <button type="button" id={"studio-directory-history-" + module.graph_key}
                                className="workspace-history-action" aria-label={`查看${module.module_label}图谱历史`}
                                onClick={() => onHistory(module.graph_key, module.module_label, capturePosition())}>
                                <Clock3 size={14} aria-hidden="true" /> 历史
                              </button>
                            )}
                          </div>
                        </li>
                      );
                    });
                    return group ? (
                      <li className="graph-directory-group" key={group.key}>
                        <h2 className="graph-directory-group-heading">{group.label}</h2>
                        <ul role="list" aria-label={group.label}>{entries}</ul>
                      </li>
                    ) : entries;
                  })}
                </ul>
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}
