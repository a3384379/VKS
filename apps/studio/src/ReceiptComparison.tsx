import { useEffect, useState } from "react";
import { api, mutation } from "../../web/src/api";

const labels = {
  current: "原引用有效", migrated: "已按等价章节定位", quote_missing: "原文中未找到",
  quote_ambiguous: "原文中有多处匹配", context_changed: "可以定位，但上下文变化", scope_changed: "适用范围或题块需核对",
  chapter_changed: "章节变化", unavailable: "当前版本不可核验", revalidation_required: "已定位候选，需重新核实",
};
const checks: Record<string, string> = {
  ordered_inputs_changed: "原文输入或顺序不一致", evidence_changed: "原文依据有变化",
  assessment_input_changed: "判断依据有变化", missing_server_validation: "缺少服务端校验依据",
  missing_requirement: "缺少业务要求的依据", missing_recovery: "缺少异常处理依据",
  missing_specification: "缺少明确的细节依据", missing_non_business: "引文包含无关内容",
  missing_unsupported_quote: "引文不足", quote_unresolved: "引文无法唯一定位",
  inputs_changed: "原判断输入有变化", supplement: "补充材料需单独核实", quote_binding: "引文归属有变化",
  before: "早于原判断", later_receipt: "晚于原判断", order_unproven: "先后待核对",
  model_changed: "模型策略已变化", model_unavailable: "模型设置不可用", context_unproven: "原回执缺少复核上下文",
  context_changed: "复核上下文不一致", partial_chapter: "部分必需章节只包含片段",
  retrieval_truncated: "当次检索有截断记录", result_limit: "达到结果条数上限", response_budget: "达到响应预算上限",
  scan_budget: "达到检索扫描上限", index_unavailable: "检索索引不可用",
  original_quotes_located: "原引文在当前章节均可定位，证据绑定一致",
  additional_inputs: "当次输入包含额外片段", inputs_reordered: "必需原文的排列顺序不同",
  verdict_differs: "结论、理由或引文绑定与原判断不同",
  quotes_missing: "未能核对全部原引文", inputs_incomplete: "未能核对全部输入", graph_inputs_changed: "图谱输入有变化",
  scope_changed: "问题范围变化", binding_unproven: "回执绑定待核对", sources_unproven: "来源待核对",
  different_evaluator: "核实方式不同", answerable: "可回答", insufficient: "依据不足",
  conflicting: "存在冲突", unknown: "未知", current: "当前有效", stale: "需重新核对",
  missing_scope_requirement: "原引文未逐项证明所问范围内的要求",
  invalidated: "原判断已明确失效", proof_mismatch: "历史判断与原证明不一致", proof_changed: "原证明已变化",
  scope_requirement: "引文未逐项覆盖指定范围", requirement: "业务要求未得到证明", recovery: "缺少异常回查依据",
  server_validation: "缺少服务端校验依据", specification: "对象或细节未覆盖", non_business: "包含非业务内容",
  unsupported_quote: "缺少有效且一致的引文", ambiguous_identity: "问题编号无法唯一确定", missing_input: "原输入不完整",
  history_limit: "已达历史回溯上限", identity_changed: "问题身份已变化", source_changed: "原文来源已变化",
  broken_chain: "历史版本链不连续", pinned_receipt: "已有绑定的独立回执", history: "历史判断不满足恢复条件",
  question_changed: "问题或关联依据已变化", history_only: "仅保留历史关联", review_inputs_expanded: "复核输入已增加",
  coverage: "原判断未通过覆盖校验", conflict: "发现冲突", unavailable: "不可用",
};
const quoteLabels = {
  located: "已在当次输入中定位",
  absent_chapter: "当次输入未包含该章节",
  missing_span: "当次输入有该章节，但没有连续片段覆盖整条引文",
  unproven: "无法核实当次输入是否包含该引文",
};
const chronology = {
  later_receipt: "原判断之后已有其他核实回执，请核对后续判断及其依据。",
  order_unproven: "无法证明历史判断与其他回执的先后顺序。",
};
type RecoveryDiagnosis = {
  primary_blocker: string | null; independent_blockers: string[];
  original_inputs: number; current_inputs: number; original_quotes: number; located_quotes: number | null;
  missing_scope_requirements: string[];
};
type Verdict = {
  assessment_id: string; graph_release_id: string; order: string; answerability: string; validity: string;
  comparable: boolean; reasons: string[]; receipt_inputs: number; required_inputs: number; covered_inputs: number;
  quote_count: number; missing_quotes: number[]; input_group: number;
  chapter_coverage?: { full: number; partial: number; absent: number; unproven: number };
  quote_checks?: (keyof typeof quoteLabels)[];
};
type Comparison = {
  assessment_id: string; graph_release_id: string; original_question: string; original_missing_evidence: string;
  question_changed: boolean; missing_evidence_changed: boolean; original_fingerprint_matches: boolean;
  original_context_count?: number | null; parent_context_count?: number | null; current_context_count?: number | null;
  evidence: { input_role?: "selected" | "context" | "ambiguous"; selected_quote_checks?: (keyof typeof labels)[];
    chapter_equivalent?: boolean; index: number; status: keyof typeof labels; candidate_start?: number | null; candidate_end?: number | null;
    original_section_revision_id?: string; current_section_revision_id?: string }[];
};

type ComparisonScope = {
  project: string; analysis: string; graph: string; id: string; gapKey: string; verified: boolean; receipt?: string;
};
type Detail = {
  gap_id: string; key: string; verdict_comparisons?: Verdict[]; recovery_checks?: string[];
  receipt_comparison?: Comparison; recovery_reason?: keyof typeof chronology;
  recovery_diagnosis?: RecoveryDiagnosis | null;
};

export function ReceiptComparison(props: ComparisonScope) {
  const [open, setOpen] = useState(false);
  // A closed disclosure retains no historical text or outstanding request.
  return <details open={open}>
    <summary onClick={event => { event.preventDefault(); setOpen(value => !value); }}>
      {props.verified ? "已核实 · 对照核实回执" : props.receipt ? "对照历史核实回执" : "核对历史判断"}
    </summary>
    {open && <ReceiptDetails {...props} />}
  </details>;
}

function ReceiptDetails({ project, analysis, graph, id, gapKey, verified, receipt }: ComparisonScope) {
  const [detail, setDetail] = useState<Detail | null>();
  useEffect(() => {
    const controller = new AbortController();
    const path = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/detail`;
    api<Detail>(path, {
      ...mutation("POST", { analysis_set_id: analysis, graph_key: graph, gap_id: id }), signal: controller.signal,
    }).then(data => {
      if (!controller.signal.aborted) setDetail(data.gap_id === id && data.key === gapKey ? data : null);
    }).catch(() => { if (!controller.signal.aborted) setDetail(null); });
    return () => controller.abort();
  }, [project, analysis, graph, id, gapKey]);
  if (detail === undefined) return <p role="status">正在核对原文…</p>;
  if (!detail) return <p role="status">当前无法读取回执对照，无法确认历史依据。</p>;
  return <ReceiptFindings detail={detail} verified={verified} receipt={receipt} />;
}

export function ReceiptFindings({ detail, verified, receipt }: { detail: Detail; verified: boolean; receipt?: string }) {
  const order = detail.recovery_reason;
  const diagnosis = detail.recovery_diagnosis;
  const primary = diagnosis?.primary_blocker;
  const independent = diagnosis?.independent_blockers ?? [];
  const recovery = diagnosis ? [] : (detail.recovery_checks ?? []).filter(check => check !== order);
  const verdicts = detail.verdict_comparisons ?? [];
  const result = receipt && detail.receipt_comparison?.assessment_id === receipt ? detail.receipt_comparison : null;
  return <>
    {primary && <p><strong>阻止自动恢复的主要原因</strong> · {primary === "later_receipt" || primary === "order_unproven"
      ? chronology[primary] : checks[primary] ?? primary}</p>}
    {independent.length > 0 && <p>即使不考虑后续回执，原判断仍不满足自动恢复条件。
      {independent.filter(key => key !== primary).map(key => checks[key] ?? key).join(" · ")}</p>}
    {order && order !== primary && <p>{chronology[order]}</p>}
    {diagnosis && <>
      <p>输入绑定 · 原判断 {diagnosis.original_inputs} 项 · 当前 {diagnosis.current_inputs} 项</p>
      <p>当前原文 · {diagnosis.located_quotes == null
        ? `原引文共 ${diagnosis.original_quotes} 条，定位情况无法核实`
        : `已定位原引文 ${diagnosis.located_quotes}/${diagnosis.original_quotes} 条`}</p>
      {diagnosis.missing_scope_requirements.length > 0 &&
        <p>原引文尚未证明的范围要求 · {diagnosis.missing_scope_requirements.join("、")}</p>}
    </>}
    {verified && (order || primary || independent.length > 0) && <p>以上检查不改变当前已核实状态。</p>}
    {recovery.length > 0 && <p>{recovery.map(key => checks[key] ?? key).join(" · ")}</p>}
    {verdicts.length > 0 && <VerdictDetails verdicts={verdicts} />}
    {!result && !order && !diagnosis && !verdicts.length && !recovery.length &&
      <p>当前缺少可核对的历史依据，请检查原判断与现有材料。</p>}
    {result && <>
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
      </>}
  </>;
}

export function VerdictDetails({ verdicts }: { verdicts: Verdict[] }) {
  return <>
    <p>共 {verdicts.length} 份独立回执。相同输入组表示问题指纹、模型配置与片段文本一致，不能据此认定重复扣费。</p>
    <p>即使原引文能在当前原文中定位，历史回执的当次输入也可能未包含这段原文。仅包含部分原文的回执无法证明两次判断相互矛盾。</p>
    <p>一个章节可以对应多个证据绑定。</p>
    <ol>{verdicts.map(v => <li key={v.assessment_id}>
      <strong>{checks[v.order]} · {checks[v.answerability]} · {checks[v.validity]} · {v.comparable ? "输入可比" : "输入未证实可比"}</strong>
      <div>核实编号 {v.assessment_id} · 输入组 {v.input_group}（{v.receipt_inputs} 段）</div>
      <div>原图谱版 {v.graph_release_id}</div>
      <div>完整输入覆盖 {v.covered_inputs}/{v.required_inputs} 项绑定 · 当次输入可核对原引文 {v.quote_count - v.missing_quotes.length}/{v.quote_count} 条</div>
      {v.chapter_coverage && <ChapterCoverage {...v.chapter_coverage} />}
      {v.quote_checks?.length === v.quote_count
        ? v.quote_checks.map((status, i) => <div key={i}>原引文 {i + 1} · {quoteLabels[status]}</div>)
        : v.missing_quotes.length > 0 && <div>未能核对的原引文序号 {v.missing_quotes.join("、")}</div>}
      <small>{v.reasons.map(key => checks[key] ?? key).join(" · ")}</small>
    </li>)}</ol>
  </>;
}

function ChapterCoverage({ full, partial, absent, unproven }: NonNullable<Verdict["chapter_coverage"]>) {
  return <div>必需章节去重后共 {full + partial + absent + unproven} 章 · 当次输入完整覆盖 {full} 章
    {" · 部分覆盖 "}{partial} 章 · 未包含 {absent} 章 · 无法核实 {unproven} 章</div>;
}
