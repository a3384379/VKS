import { useEffect, useState } from "react";
import { api, mutation } from "../../web/src/api";

const labels = {
  current: "原引用有效", migrated: "已按等价章节定位", quote_missing: "原引文已找不到",
  quote_ambiguous: "引文不唯一", context_changed: "引文上下文变化", scope_changed: "适用范围或题块需核对",
  chapter_changed: "章节变化", unavailable: "当前版本不可核验", revalidation_required: "已定位候选，需重新核实",
};
type Comparison = {
  assessment_id: string; graph_release_id: string; original_question: string; original_missing_evidence: string;
  question_changed: boolean; missing_evidence_changed: boolean; original_fingerprint_matches: boolean;
  original_context_count?: number | null; parent_context_count?: number | null; current_context_count?: number | null;
  evidence: { index: number; status: keyof typeof labels; candidate_start?: number | null; candidate_end?: number | null;
    original_section_revision_id?: string; current_section_revision_id?: string }[];
};

export function ReceiptComparison({ project, analysis, graph, id, receipt }: {
  project: string; analysis: string; graph: string; id: string; receipt: string;
}) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<Comparison | null>();
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const path = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/detail`;
    api<{ receipt_comparison?: Comparison }>(path, {
      ...mutation("POST", { analysis_set_id: analysis, graph_key: graph, gap_id: id }), signal: controller.signal,
    }).then(({ receipt_comparison: data }) => {
      if (!controller.signal.aborted) setResult(data?.assessment_id === receipt ? data : null);
    }).catch(() => { if (!controller.signal.aborted) setResult(null); });
    return () => controller.abort();
  }, [open, project, analysis, graph, id, receipt]);
  return <details onToggle={e => { setOpen(e.currentTarget.open); if (!e.currentTarget.open) setResult(undefined); }}>
    <summary>对照历史核实回执</summary>
    {open && (result === undefined ? <p role="status">正在核对原文…</p> : !result ?
      <p>无法核对这份回执，请刷新工作区后重试。</p> : <>
        <p>核实编号 {result.assessment_id} · 原图谱版 {result.graph_release_id}</p>
        <p>原问题（{result.question_changed ? "有变化" : "未变"}）{result.original_question}</p>
        <p>原缺项（{result.missing_evidence_changed ? "有变化" : "未变"}）{result.original_missing_evidence}</p>
        <p>原输入指纹{result.original_fingerprint_matches ? "一致" : "不一致"} · 关联引用数量
          （原版 {result.original_context_count ?? "未知"}，父版 {result.parent_context_count ?? "未知"}，当前 {result.current_context_count ?? "未知"}）</p>
        <ol>{result.evidence.map(row => <li key={row.index}>
          {labels[row.status]}
          {row.candidate_start != null && <> · 候选字符范围 [{row.candidate_start}, {row.candidate_end})</>}
          {row.original_section_revision_id && <small> · 原章节 {row.original_section_revision_id}</small>}
          {row.current_section_revision_id && row.current_section_revision_id !== row.original_section_revision_id &&
            <small> · 当前章节 {row.current_section_revision_id}</small>}
        </li>)}</ol>
      </>)}
  </details>;
}
