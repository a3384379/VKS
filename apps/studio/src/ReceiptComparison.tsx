import { useEffect, useState } from "react";
import { api, mutation } from "../../web/src/api";

const labels = {
  current: "原引用有效", migrated: "已按等价章节定位", quote_missing: "原文中未找到",
  quote_ambiguous: "原文中有多处匹配", context_changed: "可以定位，但上下文变化", scope_changed: "适用范围或题块需核对",
  chapter_changed: "章节变化", unavailable: "当前版本不可核验", revalidation_required: "已定位候选，需重新核实",
};
type Comparison = {
  assessment_id: string; graph_release_id: string; original_question: string; original_missing_evidence: string;
  question_changed: boolean; missing_evidence_changed: boolean; original_fingerprint_matches: boolean;
  original_context_count?: number | null; parent_context_count?: number | null; current_context_count?: number | null;
  evidence: { input_role?: "selected" | "context" | "ambiguous"; selected_quote_checks?: (keyof typeof labels)[];
    chapter_equivalent?: boolean; index: number; status: keyof typeof labels; candidate_start?: number | null; candidate_end?: number | null;
    original_section_revision_id?: string; current_section_revision_id?: string }[];
};

export function ReceiptComparison({ project, analysis, graph, id, receipt }: {
  project: string; analysis: string; graph: string; id: string; receipt?: string;
}) {
  const [blocked, setBlocked] = useState<"later_receipt" | "order_unproven">();
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<Comparison | null>();
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const path = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/detail`;
    api<{ receipt_comparison?: Comparison; recovery_reason?: "later_receipt" | "order_unproven" }>(path, {
      ...mutation("POST", { analysis_set_id: analysis, graph_key: graph, gap_id: id }), signal: controller.signal,
    }).then(({ receipt_comparison: data, recovery_reason }) => {
      if (!controller.signal.aborted) {
        setBlocked(recovery_reason);
        setResult(receipt && data?.assessment_id === receipt ? data : null);
      }
    }).catch(() => { if (!controller.signal.aborted) setResult(null); });
    return () => controller.abort();
  }, [open, project, analysis, graph, id, receipt]);
  return <details onToggle={e => { setOpen(e.currentTarget.open); if (!e.currentTarget.open) { setResult(undefined); setBlocked(undefined); } }}>
    <summary>{receipt ? "对照历史核实回执" : "核对历史判断"}</summary>
    {open && blocked && <p>{blocked === "later_receipt"
      ? "原判断之后已有其他核实回执，已阻止自动恢复。请核对后续判断及其依据。"
      : "无法证明历史判断与其他回执的先后顺序，已阻止自动恢复。"}</p>}
    {open && (result === undefined ? <p role="status">正在核对原文…</p> : !result ?
      blocked ? null : <p>当前缺少可核对的历史依据，请检查原判断与现有材料。</p> : <>
        <p>核实编号 {result.assessment_id} · 原图谱版 {result.graph_release_id}</p>
        <p>原问题（{result.question_changed ? "有变化" : "未变"}）{result.original_question}</p>
        <p>原缺项（{result.missing_evidence_changed ? "有变化" : "未变"}）{result.original_missing_evidence}</p>
        <p>原输入指纹{result.original_fingerprint_matches ? "一致" : "不一致"} · 关联引用数量
          （原版 {result.original_context_count ?? "未知"}，父版 {result.parent_context_count ?? "未知"}，当前 {result.current_context_count ?? "未知"}）</p>
        <ol>{result.evidence.map(row => <li key={row.index}>
          {row.input_role === "selected" ? "最终引用" : row.input_role === "context" ? "其他模型输入" : "引用归属待核对"}
          {" · 证据包片段"}{labels[row.status]}
          {row.selected_quote_checks?.map((status, i) => <div key={i}>实际引文 {i + 1} · {labels[status]}</div>)}
          {row.chapter_equivalent === false && <small> · 整章等价性未通过，候选位置不能恢复结论</small>}
          {row.candidate_start != null && <> · 候选字符范围 [{row.candidate_start}, {row.candidate_end})</>}
          {row.original_section_revision_id && <small> · 原章节 {row.original_section_revision_id}</small>}
          {row.current_section_revision_id && row.current_section_revision_id !== row.original_section_revision_id &&
            <small> · 当前章节 {row.current_section_revision_id}</small>}
        </li>)}</ol>
      </>)}
  </details>;
}
