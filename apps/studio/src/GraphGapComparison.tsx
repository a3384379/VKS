import { GraphReviewDetails } from "./GraphReviewDetails";
import { useState } from "react";
import { graphEndpoint, useGraphResource, type GraphGapItem } from "./businessGraph";
import "./GraphGapComparison.css";

type Version = { id: string; name: string; version: string };
type Review = Omit<GraphGapItem, "locations" | "evidence" | "target_label" | "target_kind" | "assessment_state">;
type Comparison = {
  analysis_set_id: string;
  release_id: string;
  matched: number;
  unmatched: number;
  changed: { graph_key: string; label: string; gap: Review; before: Review }[];
};

function reason(before: Review, now: Review) {
  if (now.review_reason === "conflicting_proofs") return "核实依据存在相反规则或不同限额";
  if (now.review_reason === "undetermined") return "现有资料尚不足以作出判断";
  if (now.review_reason === "missing_answer") return "现有引文未提供明确答案";
  if (before.key !== now.key || now.review_reason === "scope_changed") return "待补范围已变化";
  if (now.review_reason === "proof_changed") return "原依据或关联步骤发生变化";
  if (before.verification_evidence?.length && !now.verification_evidence?.length) return "工作区未显示原核实依据";
  return "核实状态已变化";
}

function Evidence({ label, gap }: { label: string; gap: Review }) {
  return <div>
    <strong>{label} · {gap.status}</strong>
    <p>{gap.missing_evidence}</p>
    <GraphReviewDetails gap={gap} />
    {gap.verification_evidence?.map(e => <blockquote key={e.citation_id ?? JSON.stringify([e.key, e.claim])}>{e.claim}<footer>{e.document_label} · {e.label}</footer></blockquote>)}
  </div>;
}

function Changes({ matched, unmatched, changed }: Comparison) {
  return <>
    <p role="status">全部模块 · 已匹配 {matched} 条 · 状态变化 {changed.length} 条
      {unmatched > 0 && " · 两侧共 " + unmatched + " 项未能唯一匹配，不计入变化"}</p>
    {changed.map(({ graph_key, label, gap, before }) => <details key={graph_key + ":" + (gap.gap_id || gap.key)}>
      <summary>{label} · {gap.question} <span>{before.status} → {gap.status}</span></summary>
      <p>{reason(before, gap)}</p>
      <div className="gap-compare-columns"><Evidence label="保存版" gap={before} /><Evidence label="工作区" gap={gap} /></div>
    </details>)}
  </>;
}

export function GraphGapComparison({ project, analysis, onRead }: {
  project: string; analysis: string; onRead?: (sequence: number) => void;
}) {
  const [selected, select] = useState("");
  const [retry, refresh] = useState(0);
  const versions = useGraphResource<{ versions: Version[] }>(
    "/api/v3/projects/" + encodeURIComponent(project) + "/materials/versions?" +
    new URLSearchParams({ analysis_set_id: analysis }), retry);
  const options = versions.phase === "ready" ? versions.data.versions : [];
  const id = options.find(v => v.id === selected)?.id || options[0]?.id;
  const saved = useGraphResource<Comparison>(id
    ? graphEndpoint(project) + "/gaps/comparison?" + new URLSearchParams({ analysis_set_id: analysis, release_id: id })
    : "", retry, 0, onRead);
  const failed = [versions, saved].some(r => r.phase === "unavailable" || r.phase === "failed");
  return <section className="gap-compare" aria-label="核实状态对比">
    <label>对比保存版 <select disabled={!id} value={id || ""} onChange={e => select(e.target.value)}>
      {options.map(v => <option key={v.id} value={v.id}>{v.name || v.version}</option>)}
    </select></label>
    {failed ? <p role="alert">无法读取对比资料。<button type="button" onClick={() => refresh(retry + 1)}>重试</button></p>
      : versions.phase === "ready" && !id ? <p>暂无可对比的保存版。</p>
      : saved.phase === "ready" && saved.data.release_id === id && saved.data.analysis_set_id === analysis
        ? <Changes key={id} {...saved.data} />
      : <p role="status">正在核对版本…</p>}
  </section>;
}
