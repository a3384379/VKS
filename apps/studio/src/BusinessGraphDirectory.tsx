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
  type GraphScope,
} from "./businessGraph";
import type { Route } from "./studioNavigation";
import BusinessGraphVersionSelect from "./BusinessGraphVersionSelect";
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

function initialPosition(key: string): DirectoryPosition {
  const saved = history.state?.vksGraphDirectoryPosition as Partial<DirectoryPosition> | undefined;
  if (saved?.key === key && typeof saved.query === "string" && saved.mode &&
      Object.hasOwn(modes, saved.mode) && typeof saved.scrollTop === "number" &&
      Number.isFinite(saved.scrollTop) && saved.scrollTop >= 0) {
    return { key, query: saved.query, mode: saved.mode, scrollTop: saved.scrollTop };
  }
  return { key, query: "", mode: "all", scrollTop: 0 };
}

function matchesMode(module: GraphGapModule, mode: Mode) {
  if (mode === "available") return module.has_graph;
  if (mode === "gaps") return module.gaps.some(({ status }) => status !== "已核实");
  if (mode === "unavailable") return !module.has_graph;
  return true;
}

export default function BusinessGraphDirectory({
  accountId,
  project,
  projectName,
  scope,
  refreshKey = 0,
  requestedGraph,
  onGaps,
  onImport,
  onOpenCurrent,
  onVersion,
  onOpen,
  onOpenDefault,
  onHistory,
}: {
  accountId: string;
  project: string;
  projectName: string;
  scope: GraphScope;
  refreshKey?: number;
  requestedGraph?: Pick<Route, "graph" | "scenario" | "panel">;
  onOpenDefault?: (destination: Partial<Route>) => void;
  onHistory?: (graph: string, label: string, fromState: DirectoryPositionState) => void;
  onGaps: (fromState: DirectoryPositionState) => void;
  onImport: () => void;
  onOpenCurrent: () => void;
  onVersion: (release: string) => void;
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
  const [retry, setRetry] = useState(0);
  const directory = useRef<HTMLElement>(null);
  const restoreScroll = useRef<number | null>(position.scrollTop);
  const path = graphOverviewPath(project, scope);
  const ready = !!path;
  const response = useGraphResource<GraphGapOverview>(path, `${refreshKey}:${retry}`);
  const overview = response.phase === "ready" ? response.data : undefined;
  const destinationModule = requestedGraph
    ? overview?.modules.find((module) => module.graph_key === requestedGraph.graph && module.has_graph)
    : overview?.modules[0];
  const savedWithoutGraphs = "release_id" in scope && overview?.available_count === 0;
  const autoOpen = savedWithoutGraphs ? undefined : onOpenDefault;
  const rows = useMemo(() =>
    matchGraphModules(overview?.modules.filter((module) => matchesMode(module, mode)) || [], query),
  [overview, mode, query]);
  const groups = useMemo(() => groupGraphModules(rows), [rows]);
  const scopeLabel = overview?.release_no
    ? `知识版本 ${overview.release_no}`
    : "release_id" in scope ? "保存版本" : "当前资料";

  useEffect(() => {
    if (!overview || !destinationModule || !autoOpen) return;
    const scenario = destinationModule.scenarios.some((item) => item.key === requestedGraph?.scenario)
      ? requestedGraph?.scenario : undefined;
    const destination = graphDestination(overview, destinationModule, scenario);
    if (requestedGraph?.panel) destination.panel = requestedGraph.panel;
    autoOpen(destination);
  }, [overview, destinationModule, requestedGraph, autoOpen]);

  useLayoutEffect(() => {
    if (overview && directory.current && restoreScroll.current !== null) {
      directory.current.scrollTop = restoreScroll.current;
      restoreScroll.current = null;
    }
  }, [overview]);

  function capturePosition(): DirectoryPositionState {
    return {
      vksGraphDirectoryPosition: { key, query, mode, scrollTop: directory.current?.scrollTop || 0 },
    };
  }

  return (
    <section className="graph-directory" ref={directory} aria-label="关联图谱目录">
      <div className="graph-directory-frame">
        <header className="graph-directory-heading">
          <div>
            <h1><Network size={25} aria-hidden="true" /> 关联图谱</h1>
            {ready && <p>{projectName} · {scopeLabel}</p>}
          </div>
          <div className="graph-directory-heading-actions">
            <BusinessGraphVersionSelect project={project} release={"release_id" in scope ? scope.release_id : ""}
              releaseLabel={overview?.release_no} refreshKey={refreshKey} onChange={onVersion} />
            <button type="button" disabled={!ready} onClick={() => onGaps(capturePosition())}>
              <ListChecks size={16} aria-hidden="true" /> 图谱资料缺口
            </button>
            <button type="button" className="primary" disabled={!ready} onClick={onImport}>
              <Upload size={16} aria-hidden="true" /> 导入图谱
            </button>
          </div>
        </header>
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
            <button type="button" onClick={() => setRetry((attempt) => attempt + 1)}>重试</button>
          </div>
        )}
        {overview && destinationModule && autoOpen && <p className="graph-directory-note" role="status">正在打开图谱…</p>}
        {overview && !(destinationModule && autoOpen) && (
          <>
            <div className="graph-directory-toolbar">
              <p>{overview.module_count} 个模块 · {overview.available_count} 张图谱 · {overview.gap_count} 处资料缺口</p>
              <div className="graph-directory-filters" role="group" aria-label="筛选关联图谱">
                <label>
                  <Search size={16} aria-hidden="true" />
                  <input
                    type="search"
                    aria-label="搜索关联图谱"
                    placeholder="搜索菜单、模块、场景或版本"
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
                  <span>模块</span><span>业务场景</span><span>版本</span><span>资料缺口</span><span>操作</span>
                </div>
                <ul role="list" aria-label="模块图谱">
                  {groups.map(({ group, rows: modules }) => {
                    const entries = modules.map(({ module, scenes, scenario }) => {
                      const openGaps = module.gaps.filter(({ status }) => status !== "已核实").length;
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
                          <p className="graph-directory-version">
                            {module.release_no ? <><span className="graph-directory-mobile-caption">版本 </span>{module.release_no}</> : "—"}
                          </p>
                          <p className={"graph-directory-gaps" + (openGaps ? " has-gaps" : "")}>
                            {module.has_graph ? <>{openGaps} <span className="graph-directory-mobile-caption">处待处理</span></> : "—"}
                          </p>
                          <div className="graph-directory-row-actions">
                            <button
                            type="button"
                            className="graph-directory-open"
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
