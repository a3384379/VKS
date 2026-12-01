import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, ChevronRight, Network, Search } from "lucide-react";
import {
  graphDestination,
  graphOverviewPath,
  groupGraphModules,
  matchGraphModules,
  useGraphResource,
  type GraphGapOverview,
  type GraphScope,
} from "./businessGraph";
import type { Route } from "./studioNavigation";
import BusinessGraphVersionSelect from "./BusinessGraphVersionSelect";
import "./BusinessGraphSwitcher.css";

export default function BusinessGraphSwitcher({ currentGraphKey, project, scope, refreshKey = 0, onSelect, onVersion }: {
  currentGraphKey: string;
  project: string;
  scope: GraphScope;
  refreshKey?: number;
  onSelect: (destination: Partial<Route>) => void;
  onVersion: (release: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [retry, setRetry] = useState(0);
  const [groupOpen, setGroupOpen] = useState<ReadonlyMap<string, boolean>>(() => new Map());
  const [searchCollapsed, setSearchCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const contentId = useId();
  const disclosure = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const selected = useRef<HTMLButtonElement>(null);
  const response = useGraphResource<GraphGapOverview>(graphOverviewPath(project, scope), `${refreshKey}:${retry}`);
  const overview = response.phase === "ready" ? response.data : undefined;
  const groups = useMemo(() => groupGraphModules(matchGraphModules(overview?.modules || [], query)), [overview, query]);
  const selectedGroup = overview?.modules.find((module) => module.graph_key === currentGraphKey)?.menu_group?.key;
  const searching = !!query.trim();
  const selectedGroupOpen = selectedGroup ? groupOpen.get(selectedGroup) ?? true : false;

  useLayoutEffect(() => {
    if (selectedGroup) setGroupOpen((previous) => previous.get(selectedGroup) === true
      ? previous : new Map(previous).set(selectedGroup, true));
  }, [currentGraphKey, selectedGroup]);

  useEffect(() => {
    if (!searching) setSearchCollapsed((previous) => previous.size ? new Set() : previous);
  }, [searching]);

  useLayoutEffect(() => {
    if (!list.current?.clientHeight || !selected.current) return;
    const viewport = list.current.getBoundingClientRect();
    const row = selected.current.getBoundingClientRect();
    if (row.top < viewport.top) list.current.scrollTop += row.top - viewport.top;
    else if (row.bottom > viewport.bottom) list.current.scrollTop += row.bottom - viewport.bottom;
  }, [currentGraphKey, expanded, overview, selectedGroupOpen]);

  return (
    <aside className="business-graph-switcher" aria-label="图谱模块" data-expanded={expanded}>
      <div className="business-graph-switcher-heading">
        <Network size={16} aria-hidden="true" />
        <h2>图谱模块</h2>
      </div>
      <div className="business-graph-switcher-controls">
        <BusinessGraphVersionSelect project={project} release={"release_id" in scope ? scope.release_id : ""}
          releaseLabel={overview?.release_no} refreshKey={refreshKey} onChange={onVersion} />
        <button
          type="button"
          className="business-graph-switcher-disclosure"
          ref={disclosure}
          aria-expanded={expanded}
          aria-controls={contentId}
          onClick={() => setExpanded((value) => !value)}
        >
          <Network size={16} aria-hidden="true" />
          切换图谱模块
          <ChevronDown size={15} aria-hidden="true" />
        </button>
      </div>
      <div className="business-graph-switcher-content" id={contentId}>
        {response.phase === "loading" && <p role="status">正在读取模块…</p>}
        {response.phase === "unavailable" && <p role="status">此范围无法读取模块。</p>}
        {response.phase === "failed" && (
          <div className="business-graph-switcher-error" role="alert">
            <span>暂时无法读取模块</span>
            <button type="button" onClick={() => setRetry((attempt) => attempt + 1)}>重试</button>
          </div>
        )}
        {overview && (
          <>
            <div className="business-graph-switcher-search">
              <Search size={15} aria-hidden="true" />
              <input
                type="search"
                aria-label="搜索图谱模块"
                placeholder="搜索菜单、模块或场景"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </div>
            {groups.length === 0 ? (
              <p role="status">{overview.modules.length ? "没有匹配的模块。" : "此范围暂无图谱模块。"}</p>
            ) : (
              <ul ref={list} role="list" aria-label="可选图谱模块">
                {groups.map(({ group, rows }) => {
                  const modules = rows.map(({ module, scenario }) => (
                    <li key={module.graph_key}>
                      <button
                        type="button"
                        className="business-graph-switcher-module"
                        ref={module.graph_key === currentGraphKey ? selected : undefined}
                        aria-current={module.graph_key === currentGraphKey ? "page" : undefined}
                        onClick={() => {
                          if (disclosure.current?.getClientRects().length) disclosure.current.focus({ preventScroll: true });
                          setExpanded(false);
                          if (module.graph_key !== currentGraphKey || scenario)
                            onSelect(graphDestination(overview, module, scenario));
                        }}
                      >
                        <span>{module.module_label}</span>
                        <small>{module.has_graph ? module.release_no : "待生成"}</small>
                        {module.graph_key === currentGraphKey && <Check size={14} aria-hidden="true" />}
                      </button>
                    </li>
                  ));
                  if (!group) return modules;
                  const open = searching ? !searchCollapsed.has(group.key) :
                    groupOpen.get(group.key) ?? group.key === selectedGroup;
                  const branchId = `${contentId}-group-${encodeURIComponent(group.key)}`;
                  return (
                    <li className="business-graph-switcher-group" key={group.key}>
                      <button
                        type="button"
                        className="business-graph-switcher-group-toggle"
                        aria-expanded={open}
                        aria-controls={branchId}
                        onClick={() => {
                          if (searching) {
                            setSearchCollapsed((previous) => {
                              const next = new Set(previous);
                              if (open) next.add(group.key);
                              else next.delete(group.key);
                              return next;
                            });
                          } else setGroupOpen((previous) => new Map(previous).set(group.key, !open));
                        }}
                      >
                        <ChevronRight size={14} aria-hidden="true" />
                        <span>{group.label}</span>
                      </button>
                      <ul role="list" aria-label={group.label} id={branchId} hidden={!open}>
                        {open && modules}
                      </ul>
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
