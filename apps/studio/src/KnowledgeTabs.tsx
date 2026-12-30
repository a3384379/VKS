import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api } from "../../web/src/api";

const tabs = [["prototype", "原型关联"], ["graph-gaps", "图谱管理"], ["maintenance", "自动维护"], ["directory", "资料同步"]] as const;
type Sync = { sources: {state: {pending?: number; conflicts?: number; paused?: boolean}}[] };

function directory({sources}: Sync) {
  const pending = sources.reduce((n, {state}) => n + (state.pending || 0), 0);
  const conflicts = sources.reduce((n, {state}) => n + (state.conflicts || 0), 0);
  return [pending && "待同步 " + pending, conflicts && "冲突 " + conflicts,
    sources.some(s => s.state.paused) && "已暂停"].filter(Boolean).join(" · ");
}

const SyncBadge = createContext<(text: string) => void>(() => {});
export function useSyncBadge(status?: Sync) {
  const update = useContext(SyncBadge);
  useEffect(() => { if (status) update(directory(status)); }, [update, status]);
}

// The active panel already refreshes its own data. Only read inactive tabs here.
function useDirectoryBadge(url: string) {
  const [label, update] = useState("");
  useEffect(() => {
    if (!url) return;
    const controller = new AbortController();
    const {signal} = controller;
    let timer: number;
    async function refresh() {
      if (!document.hidden) {
        try {
          const data = await api<Sync>(url, {signal});
          if (!signal.aborted) update(directory(data));
        } catch {
          if (!signal.aborted) update("状态未知");
        }
      }
      if (!signal.aborted) timer = window.setTimeout(refresh, 60000);
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [url]);
  return [label, update] as const;
}

export function KnowledgeTabs({project, analysis, selected, onSelect, children}: {
  project: string; analysis: string; selected: string; children?: ReactNode;
  onSelect: (tab: typeof tabs[number][0]) => void;
}) {
  const query = analysis && selected ? "?analysis_set_id=" + encodeURIComponent(analysis) : "";
  const [sync, setSync] = useDirectoryBadge(query && selected !== "directory"
    ? "/api/v3/projects/" + encodeURIComponent(project) + "/materials/sync" + query : "");
  return <>
    {selected && <nav className="reference-management-nav" aria-label="知识管理分类">
      {tabs.map(([key, label]) => {
        const badge = query && (key === "directory" ? sync : "");
        return <button key={key} type="button" aria-label={label} aria-description={badge || undefined}
          aria-current={selected === key ? "page" : undefined} onClick={() => onSelect(key)}>
          {label}{badge && <small aria-hidden="true" data-status={badge} />}
        </button>;
      })}
    </nav>}
    <SyncBadge.Provider value={setSync}>{children}</SyncBadge.Provider>
  </>;
}
