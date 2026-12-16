import { GraphReviewDetails } from "./GraphReviewDetails";
import { useMemo, useState } from "react";
import { graphOverviewPath, useGraphResource, type GraphGapItem, type GraphGapOverview } from "./businessGraph";
import "./GraphGapComparison.css";

type Version = { id: string; name: string; version: string };
type Entry = { label: string; gap: GraphGapItem };

function index(overview: GraphGapOverview) {
  const entries = new Map<string, Entry | null>();
  for (const module of overview.modules) {
    for (const gap of module.gaps) {
      const key = JSON.stringify([module.graph_key, gap.gap_id || gap.key]);
      entries.set(key, entries.has(key) ? null : { label: module.module_label, gap });
    }
  }
  return entries;
}

function reason(before: GraphGapItem, now: GraphGapItem) {
  if (now.review_reason === "conflicting_proofs") return "核实依据存在相反规则或不同限额";
  if (now.review_reason === "undetermined") return "现有资料尚不足以作出判断";
  if (now.review_reason === "missing_answer") return "现有引文未提供明确答案";
  if (before.key !== now.key || now.review_reason === "scope_changed") return "待补范围已变化";
  if (now.review_reason === "proof_changed") return "原依据或关联步骤发生变化";
  if (before.verification_evidence?.length && !now.verification_evidence?.length) return "工作区未显示原核实依据";
  return "核实状态已变化";
}

function Evidence({ label, gap }: { label: string; gap: GraphGapItem }) {
  return <div>
    <strong>{label} · {gap.status}</strong>
    <p>{gap.missing_evidence}</p>
    <GraphReviewDetails gap={gap} />
    {gap.verification_evidence?.map(e => <blockquote key={e.citation_id ?? JSON.stringify([e.key, e.claim])}>{e.claim}<footer>{e.document_label} · {e.label}</footer></blockquote>)}
  </div>;
}

function Changes({ saved, current }: { saved: GraphGapOverview; current: GraphGapOverview }) {
  const { matched, changed, unmatched } = useMemo(() => {
    const old = index(saved), latest = index(current);
    const rows = [];
    let count = 0;
    for (const [id, entry] of latest) {
      const prior = old.get(id);
      if (!entry || !prior || !prior.gap.status || !entry.gap.status) continue;
      count++;
      if (prior.gap.status !== entry.gap.status) rows.push({ id, ...entry, before: prior.gap });
    }
    return { matched: count, changed: rows, unmatched: old.size + latest.size - 2 * count };
  }, [saved, current]);
  return <>
    <p role="status">全部模块 · 已匹配 {matched} 条 · 状态变化 {changed.length} 条
      {unmatched > 0 && " · 两侧共 " + unmatched + " 项未能唯一匹配，不计入变化"}</p>
    {changed.map(({ id, label, gap, before }) => <details key={id}>
      <summary>{label} · {gap.question} <span>{before.status} → {gap.status}</span></summary>
      <p>{reason(before, gap)}</p>
      <div className="gap-compare-columns"><Evidence label="保存版" gap={before} /><Evidence label="工作区" gap={gap} /></div>
    </details>)}
  </>;
}

export function GraphGapComparison({ project, current }: { project: string; current: GraphGapOverview }) {
  const [selected, select] = useState("");
  const [retry, refresh] = useState(0);
  const versions = useGraphResource<{ versions: Version[] }>(
    "/api/v3/projects/" + encodeURIComponent(project) + "/materials/versions?" +
    new URLSearchParams({ analysis_set_id: current.analysis_set_id! }), retry);
  const options = versions.phase === "ready" ? versions.data.versions : [];
  const id = options.find(v => v.id === selected)?.id || options[0]?.id;
  const saved = useGraphResource<GraphGapOverview>(id ? graphOverviewPath(project, { release_id: id }) : "", retry);
  const failed = [versions, saved].some(r => r.phase === "unavailable" || r.phase === "failed");
  return <section className="gap-compare" aria-label="核实状态对比">
    <label>对比保存版 <select disabled={!id} value={id || ""} onChange={e => select(e.target.value)}>
      {options.map(v => <option key={v.id} value={v.id}>{v.name || v.version}</option>)}
    </select></label>
    {failed ? <p role="alert">无法读取对比资料。<button type="button" onClick={() => refresh(retry + 1)}>重试</button></p>
      : versions.phase === "ready" && !id ? <p>暂无可对比的保存版。</p>
      : saved.phase === "ready" && saved.data.release_id === id ? <Changes key={id} saved={saved.data} current={current} />
      : <p role="status">正在核对版本…</p>}
  </section>;
}
