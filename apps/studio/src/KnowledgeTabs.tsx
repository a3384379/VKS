import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api } from "../../web/src/api";
import { knowledgePath } from "./knowledgePropertiesModel";

const tabs = [["prototype", "原型关联"], ["graph-gaps", "图谱管理"], ["maintenance", "自动维护"], ["directory", "资料同步"]] as const;
type Watch = { enabled: boolean; recent: {state: string; task?: {totals: Record<string, number>} | null}[] };
type Sync = { sources: {state: {pending?: number; conflicts?: number; paused?: boolean}}[] };

function maintenance(status: Watch) {
  const active = status.recent.find(run => ["queued", "running"].includes(run.state));
  const totals = (active || status.recent[0])?.task?.totals || {};
  const bindings = active ? totals.open_bindings ?? totals.remaining_bindings : totals.remaining_bindings;
  const lectures = active ? totals.open_lectures ?? totals.remaining_lectures : totals.remaining_lectures;
  const count = (bindings || 0) + (lectures || 0) + (totals.remaining_citations || 0)
    + (totals.references_pending || 0) + (totals.pending_graph_sources || 0);
  const label = active ? "运行中" : status.recent[0]?.state === "failed" ? "异常" : status.enabled ? "已开启" : "已关闭";
  return count ? label + " · 待处理 " + count : label;
}

function directory({sources}: Sync) {
  const pending = sources.reduce((n, {state}) => n + (state.pending || 0), 0);
  const conflicts = sources.reduce((n, {state}) => n + (state.conflicts || 0), 0);
  return [pending && "待同步 " + pending, conflicts && "冲突 " + conflicts,
    sources.some(s => s.state.paused) && "已暂停"].filter(Boolean).join(" · ");
}

const WatchBadge = createContext<(text: string) => void>(() => {});
const SyncBadge = createContext<(text: string) => void>(() => {});
export function useWatchBadge(status?: Watch) {
  const update = useContext(WatchBadge);
  useEffect(() => { if (status) update(maintenance(status)); }, [update, status]);
}
export function useSyncBadge(status?: Sync) {
  const update = useContext(SyncBadge);
  useEffect(() => { if (status) update(directory(status)); }, [update, status]);
}

// The active panel already refreshes its own data. Only read inactive tabs here.
function useBadge<T,>(url: string, format: (data: T) => string) {
  const [label, update] = useState("");
  useEffect(() => {
    if (!url) return;
    const controller = new AbortController();
    const {signal} = controller;
    let timer: number;
    async function refresh() {
      if (!document.hidden) {
        try {
          const data = await api<T>(url, {signal});
          if (!signal.aborted) update(format(data));
        } catch {
          if (!signal.aborted) update("状态未知");
        }
      }
      if (!signal.aborted) timer = window.setTimeout(refresh, 60000);
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [url, format]);
  return [label, update] as const;
}

export function KnowledgeTabs({project, analysis, selected, onSelect, children}: {
  project: string; analysis: string; selected: string; children?: ReactNode;
  onSelect: (tab: typeof tabs[number][0]) => void;
}) {
  const query = analysis && selected ? "?analysis_set_id=" + encodeURIComponent(analysis) : "";
  const [watch, setWatch] = useBadge(query && selected !== "maintenance"
    ? knowledgePath(project) + "/autopilot" + query + "&compact=true&grouped=true" : "", maintenance);
  const [sync, setSync] = useBadge(query && selected !== "directory"
    ? "/api/v3/projects/" + encodeURIComponent(project) + "/materials/sync" + query : "", directory);
  return <>
    {selected && <nav className="reference-management-nav" aria-label="知识管理分类">
      {tabs.map(([key, label]) => {
        const badge = query && (key === "maintenance" ? watch : key === "directory" ? sync : "");
        return <button key={key} type="button" aria-label={label} aria-description={badge || undefined}
          aria-current={selected === key ? "page" : undefined} onClick={() => onSelect(key)}>
          {label}{badge && <small aria-hidden="true" data-status={badge} />}
        </button>;
      })}
    </nav>}
    <WatchBadge.Provider value={setWatch}><SyncBadge.Provider value={setSync}>{children}</SyncBadge.Provider></WatchBadge.Provider>
  </>;
}
