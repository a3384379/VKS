import { useEffect, useRef, useState } from "react";
import { ArrowRight, LoaderCircle } from "lucide-react";
import { api } from "../../web/src/api";
import type { GraphAutoRun } from "./graphAutomatic";
import { graphEndpoint, useGraphResource, type GraphScenario, type GraphSummary } from "./businessGraph";
import { GraphScenarioPreview } from "./GraphScenarioPreview";
import { graphPanels, parseStudioRoute, type GraphPanel, type Route } from "./studioNavigation";
import { CoverageSummary, type Coverage } from "./GraphScenarioCoverage";
import { GraphGapDialog } from "./GraphGapDialog";

const changeLabels: Record<string, string> = {
  evidence_repair: "更新原文引用", scenario: "新增场景", evidence: "补充依据", rule: "补充规则", branch: "新增分支", effect: "数据变化", impact: "下游关联",
};

type PreviewChange = {
  step_label: string;
  before?: string;
  after?: string;
  document_label: string;
  section_label: string;
  change: { kind: string; scenario_key?: string; step_key?: string };
};

type PreviewDetail = {
  title: string;
  release_id: string;
  scenes: GraphScenario[];
  resolved_gaps: string[];
  groups: PreviewChange[];
  coverage?: Coverage[];
  citations?: {
    title: string;
    quote: string;
    before: string;
    after: string;
    action: "context" | "summary" | "withdraw" | "page";
    affected: string[];
  }[];
};

function GroupedChanges({ groups, scenes }: { groups: PreviewChange[]; scenes: GraphScenario[] }) {
  const nodes = new Map<string, PreviewChange[]>();
  for (const group of groups) {
    const key = JSON.stringify([group.change.scenario_key, group.change.step_key || group.step_label]);
    const existing = nodes.get(key);
    if (existing) existing.push(group);
    else nodes.set(key, [group]);
  }
  const labels = new Map(scenes.map(({ key, label }) => [key, label]));
  return Array.from(nodes, ([key, entries]) => {
    const structure = new Map<string, PreviewChange>();
    const chapters = new Set<string>();
    let knowledge = 0;
    for (const entry of entries) {
      const { kind } = entry.change;
      chapters.add(`${entry.document_label} · ${entry.section_label}`);
      if (kind === "rule" || kind === "evidence") {
        knowledge += 1;
      } else {
        structure.set(JSON.stringify([kind, entry.before, entry.after]), entry);
      }
    }
    const [first] = entries;
    return <details key={key}>
      <summary>{first.step_label}
        {scenes.length > 1 && first.change.scenario_key && <small>{labels.get(first.change.scenario_key)}</small>}
        {structure.size > 0 && <small>{structure.size} 项图谱变化</small>}
        {knowledge > 0 && <small>{knowledge} 项知识与依据</small>}
      </summary>
      {Array.from(structure, ([id, entry]) => <dl key={id}>
        <div><dt>当前内容</dt><dd>{entry.before}</dd></div>
        <div><dt>{changeLabels[entry.change.kind] ?? "预览内容"}</dt><dd>{entry.after}</dd></div>
      </dl>)}
      {chapters.size > 0 && <details className="graph-gap-preview-chapters">
        <summary>相关章节（{chapters.size}）</summary>
        <ul>{Array.from(chapters, (label) => <li key={label}>{label}</li>)}</ul>
      </details>}
    </details>;
  });
}

function PreviewScenes({ scenes, active, onSelect, added }: {
  added?: Set<string>;
  scenes: { key: string; label: string }[];
  active: string;
  onSelect: (key: string) => void;
}) {
  return scenes.length > 1 && <div className="graph-gap-preview-scenes" role="group" aria-label="预览业务场景">
    {scenes.map(({ key, label }) => <button key={key} type="button" aria-pressed={key === active}
      onClick={() => onSelect(key)}>{label}{added?.has(label) && <small> · 新增</small>}</button>)}
  </div>;
}

export function SavedGraphPreview({ project, title, target, onClose, onOpen }: {
  project: string;
  title: string;
  target: Partial<Route>;
  onClose: () => void;
  onOpen: (target: Partial<Route>) => void;
}) {
  const [picked, setPicked] = useState(target.scenario || "");
  const [panel, setPanel] = useState<GraphPanel>(() => graphPanels.find((item) => item === target.panel) || "flow");
  const [retry, setRetry] = useState(0);
  const base = `${graphEndpoint(project)}/${encodeURIComponent(target.graph || "")}`;
  const query = new URLSearchParams(target.release ? { release_id: target.release } : { analysis_set_id: target.analysis || "" });
  if (target.graph_revision) {
    query.set("revision_id", target.graph_revision);
    if (target.graph_update) query.set("update_job_id", target.graph_update);
  }
  const summary = useGraphResource<GraphSummary>(`${base}?${query}`, retry);
  const graph = summary.phase === "ready" ? summary.data : undefined;
  const sceneKey = graph?.scenarios.some(({ key }) => key === picked) ? picked
    : graph?.default_scenario_key || graph?.scenarios[0]?.key || "";
  const detail = useGraphResource<GraphScenario>(
    sceneKey ? `${base}/scenarios/${encodeURIComponent(sceneKey)}?${query}` : "", retry,
  );
  const changedScene = !!target.scenario && sceneKey !== target.scenario;
  const route = { ...parseStudioRoute(location.hash).route, project,
    release: graph?.source_release_id || target.release || "", analysis: target.analysis || "" };
  return <GraphGapDialog title={`${graph?.title || title} · 图谱预览`} onClose={onClose}
    footer={<>
      <button type="button" onClick={onClose}>关闭</button>
      <button type="button" onClick={() => onOpen({ ...target, panel, scenario: sceneKey || target.scenario,
        ...(changedScene && { step: "", edge: "", effect: "", impact: "" }),
      })}>打开完整图谱 <ArrowRight size={15} aria-hidden="true" /></button>
    </>}>
    <article className="graph-gap-preview-detail">
      {summary.phase === "loading" && <p role="status">正在读取图谱…</p>}
      {graph && <PreviewScenes scenes={graph.scenarios} active={sceneKey} onSelect={setPicked} />}
      {graph && !sceneKey && <p role="status">当前图谱没有可查看的场景。</p>}
      {sceneKey && detail.phase === "loading" && <p role="status">正在读取业务场景…</p>}
      {detail.phase === "ready" && <GraphScenarioPreview scene={detail.data} route={route} panel={panel} onPanelChange={setPanel}
        stepKey={changedScene ? undefined : target.step} edgeKey={changedScene ? undefined : target.edge}
        effectKey={changedScene ? undefined : target.effect} impactKey={changedScene ? undefined : target.impact} />}
      {(summary.phase === "failed" || summary.phase === "unavailable" ||
        detail.phase === "failed" || detail.phase === "unavailable") &&
        <p role="alert">暂时无法读取预览。 <button type="button" onClick={() => setRetry((n) => n + 1)}>重试</button></p>}
    </article>
  </GraphGapDialog>;
}

function CitationChanges({ items }: { items: NonNullable<PreviewDetail["citations"]> }) {
  const groups = [
    ["withdraw", "移除失效的自动补充内容"],
    ["summary", "章节摘要改引新版原文"],
    ["page", "过期的页面关联改为直达原型页面"],
    ["context", "原句未变，周边内容有变化"],
  ] as const;
  return <>{groups.map(([action, title]) => {
    const rows = items.filter(item => item.action === action);
    if (!rows.length) return null;
    return <details key={action} className="graph-citation-group">
      <summary>{title} · {rows.length} 处</summary>
      {rows.map((ref, index) => <details key={index} open={rows.length === 1}>
        <summary>{ref.title}</summary>
        {!!ref.affected.length && <p>涉及 {ref.affected.join("、")}</p>}
        <p>{action === "page" ? "原页面" : action === "summary" ? "原章节摘要" : "引用原句"}</p><blockquote>{ref.quote}</blockquote>
        {action !== "summary" && <><p>原上下文</p><blockquote>{ref.before}</blockquote></>}
        <p>{action === "withdraw" || action === "page" ? "保存时的处理" : "新版原文及上下文"}</p><blockquote>{ref.after}</blockquote>
      </details>)}
    </details>;
  })}</>;
}

function ProposedGraph({ project, detail, blocked }: { project: string; detail: PreviewDetail; blocked?: string }) {
  const [picked, setPicked] = useState("");
  const changes = useRef<HTMLElement>(null);
  const { title, release_id, scenes, groups, resolved_gaps } = detail;
  const gaps = new Map(scenes.flatMap(row => (row.gaps ?? [])
    .filter(gap => gap.status !== "已核实" && (!gap.key || !resolved_gaps.includes(gap.key)))
    .map(gap => [gap.key || JSON.stringify([gap.target_key, gap.question]), gap] as const)));
  const additions = groups.filter(row => row.change.kind === "scenario");
  const added = new Set(additions.map(row => row.step_label));
  const sceneKey = picked || additions[0]?.change.scenario_key || groups[0]?.change.scenario_key;
  const scene = scenes.find((row) => row.key === sceneKey) ?? scenes[0];
  const stepKey = groups.find(({ change }) => change.scenario_key === scene?.key)?.change.step_key;
  const route = { ...parseStudioRoute(location.hash).route, project, release: release_id };
  return <>
    <div className="graph-gap-preview-topline">
      <div>
        <h3>{title}</h3>
        {blocked && <p role="alert">只读预览 · {blocked}</p>}
        {!blocked && !groups.length && <p>只读预览 · 展示本次任务开始时已有依据的流程，暂无可保存的新变更。</p>}
        {resolved_gaps.length > 0 && <p className="graph-gap-preview-count">预计解决 {resolved_gaps.length} 处资料缺口</p>}
      </div>
      {!!groups.length && <button type="button" onClick={() => {
        changes.current?.scrollIntoView({ block: "start" });
        changes.current?.focus({ preventScroll: true });
      }}>查看变更摘要</button>}
    </div>
    {!!detail.coverage?.length && <CoverageSummary items={detail.coverage} added={added} />}
    {gaps.size > 0 && <details className="graph-gap-preview-chapters">
      <summary>保留 {gaps.size} 处资料缺口，待核实</summary>
      <ul>{[...gaps].map(([key, gap]) => <li key={key}><strong>{gap.question}</strong> {gap.missing_evidence}</li>)}</ul>
    </details>}
    <PreviewScenes scenes={scenes} active={scene?.key || ""} added={added} onSelect={setPicked} />
    {scene && <GraphScenarioPreview scene={scene} route={route} stepKey={stepKey} />}
    {!!groups.length && <section ref={changes} tabIndex={-1} className="graph-gap-preview-changes" aria-label="本次图谱变更">
      <h4>本次变更</h4>
      <GroupedChanges groups={groups} scenes={scenes} />
    </section>}
  </>;
}

export function GraphBatchPreview({ project, run, labels, saving, error, onSave, onClose }: {
  project: string;
  run: GraphAutoRun;
  labels: ReadonlyMap<string, string>;
  saving: boolean;
  error?: string;
  onSave: (ids: string[], reviewed: string[]) => Promise<boolean>;
  onClose: () => void;
}) {
  const items = run.previews ?? [];
  const saved = new Set(run.updates.map(({ graph_key }) => graph_key));
  const [reviewed, setReviewed] = useState<Set<string>>(() => new Set());
  const selectable = (item: typeof items[number]) => item.can_save && !saved.has(item.graph_key)
    && (!item.review_citations || reviewed.has(item.id));
  const available = items.filter(selectable);
  const [active, setActive] = useState((available[0] || items[0])?.id);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const selectAll = useRef<HTMLInputElement>(null);
  const detailPane = useRef<HTMLElement>(null);
  const cache = useRef(new Map<string, PreviewDetail>());
  const [loaded, setLoaded] = useState<{ path: string; detail?: PreviewDetail }>();
  const [retry, setRetry] = useState(0);
  const ids = available.map(({ id }) => id).filter((id) => selected.has(id));
  const all = !!ids.length && ids.length === available.length;
  useEffect(() => { if (selectAll.current) selectAll.current.indeterminate = ids.length > 0 && !all; }, [ids.length, all]);
  const current = items.find(({ id }) => id === active) ?? items[0];
  const endpoint = `/api/v5/projects/${encodeURIComponent(project)}/graphs/automatic/${encodeURIComponent(run.id)}`;
  const path = current ? `${endpoint}/previews/${encodeURIComponent(current.id)}?summary=true` : "";
  const label = current && (labels.get(current.graph_key) || current.graph_key);
  const detail = loaded?.path === path ? loaded.detail : cache.current.get(path);
  const failed = loaded?.path === path && !loaded.detail;
  const withdrawals = detail?.citations?.filter(item => item.action === "withdraw").length ?? 0;
  useEffect(() => {
    if (!path || cache.current.has(path)) return;
    const controller = new AbortController();
    void api<PreviewDetail>(path, { signal: controller.signal }).then((data) => {
      if (controller.signal.aborted) return;
      const entries = cache.current;
      if (entries.size >= 8) entries.delete(entries.keys().next().value!);
      entries.set(path, data);
      setLoaded({ path, detail: data });
    }).catch(() => {
      if (!controller.signal.aborted) setLoaded({ path });
    });
    return () => controller.abort();
  }, [path, retry]);
  return <GraphGapDialog title="图谱预览" batch busy={saving} onClose={onClose} footer={<>
    {error && <p role="alert">{error}</p>}
    <p role="status">{saved.size ? `已保存 ${saved.size} 张 · ` : ""}已选 {ids.length} 张图谱</p>
    <button type="button" disabled={saving} onClick={onClose}>关闭</button>
    <button type="button" className="primary" disabled={saving || !ids.length}
      onClick={() => void onSave(ids, ids.filter(id => reviewed.has(id))).then((ok) => { if (ok) setSelected(new Set()); })}>
      {saving ? "正在保存…" : "保存选中图谱"}
    </button>
  </>}>
    <div className="graph-gap-batch-layout">
      <aside aria-label="本次图谱预览列表">
        <label className="graph-gap-preview-select-all">
          <input ref={selectAll} type="checkbox" checked={all} disabled={saving || !available.length}
            onChange={() => setSelected(new Set(all ? [] : available.map(({ id }) => id)))} />全选可保存图谱
        </label>
        <ul>
          {items.map((item) => {
            const label = labels.get(item.graph_key) || item.graph_key;
            const alreadySaved = saved.has(item.graph_key);
            return <li key={item.id}>
              <input type="checkbox" aria-label={`选择保存${label}`}
                checked={selected.has(item.id) && !alreadySaved} disabled={saving || !selectable(item)}
                onChange={(event) => {
                  const checked = event.target.checked;
                  setSelected((prior) => {
                    const next = new Set(prior);
                    if (checked) next.add(item.id);
                    else next.delete(item.id);
                    return next;
                  });
                }} />
              <button type="button" aria-label={`查看预览：${label}`} aria-pressed={current?.id === item.id}
                onClick={() => {
                  if (current?.id === item.id) return;
                  detailPane.current?.scrollTo(0, 0);
                  setActive(item.id);
                }}>
                <strong>{label}</strong>
                {item.review_citations && !alreadySaved && item.can_save && !reviewed.has(item.id) && <small>请核对引用</small>}
                {(alreadySaved || !item.can_save) && <small>{alreadySaved ? "已保存" : item.blocked_reason ? "只读 · 需核对" : item.change_count === 0 ? "只读 · 无新增变更" : "需接入版本管理后重新分析"}</small>}
              </button>
            </li>;
          })}
        </ul>
      </aside>
      <article ref={detailPane} className="graph-gap-preview-detail" aria-label="生成后的图谱"
        aria-busy={!!path && !detail && !failed}>
        {!!detail?.citations?.length && current && <section className="graph-coverage" aria-label="核对引用">
          <strong>引用变更 · {detail.citations.length} 处</strong>
          <CitationChanges items={detail.citations} />
          {current.can_save && !saved.has(current.graph_key) && <label>
            <input type="checkbox" checked={reviewed.has(current.id)} disabled={saving}
              onChange={event => {
                const checked = event.target.checked;
                setReviewed(prior => {
                  const next = new Set(prior);
                  if (checked) next.add(current.id);
                  else next.delete(current.id);
                  return next;
                });
                if (!checked) setSelected(prior => {
                  const next = new Set(prior);
                  next.delete(current.id);
                  return next;
                });
              }} />
            已核对以上 {detail.citations.length} 处引用，同意保存时更新引用
            {withdrawals > 0 && `并移除 ${withdrawals} 处失效引用及其关联的自动补充内容`}
          </label>}
        </section>}
        {detail ? <ProposedGraph key={path} project={project} detail={detail} blocked={current?.blocked_reason} />
          : <div className="graph-gap-preview-placeholder">
            {failed ? <>
              <p role="alert">暂时无法读取「{label}」的预览。</p>
              <button type="button" onClick={() => { setLoaded(undefined); setRetry((n) => n + 1); }}>重试</button>
            </> : <p role="status"><LoaderCircle size={18} aria-hidden="true" />正在读取「{label}」的图谱预览</p>}
          </div>}
      </article>
    </div>
  </GraphGapDialog>;
}
