import type { GraphGapItem } from "./businessGraph";

const correctionLabels: Record<string, string> = {
  unknown_id: "引用编号不属于本题", not_found: "引文在指定原文中未找到", ambiguous: "引文无法唯一定位",
  not_contiguous: "引文未连续出现", length: "引文长度不符合要求", overlap: "引文重复或重叠",
  unsupported_fact: "事实说明中的数值、单位或业务限制与引文不符", coverage: "引用数量与判断不符", missing_fact: "缺少事实说明",
  metadata: "引用了定位或状态信息", too_many: "引用数量超过上限", invalid_support: "引文字段格式错误",
};
const outcomes = { answerable: "可回答", insufficient: "资料不足", conflicting: "依据冲突", unknown: "尚无法判断" };
const changes = { reassessed: "已重新核实", scope_changed: "问题范围变化", proof_changed: "依据或关联步骤变化" };

export function GraphReviewDetails({ gap }: { gap: Pick<GraphGapItem, "review_conflict" | "first_issue" | "review_receipt" | "review_history"> }) {
  const pair = gap.review_conflict;
  const first = gap.first_issue ?? gap.review_receipt?.first_issue;
  return <>
    {first && <p>首次引用校验未通过 · {correctionLabels[first] ?? first}</p>}
    {pair && <details>
      <summary>对照冲突原文</summary>
      {[pair.cited, pair.opposing].map((item, index) => <div key={index}>
        <strong>{index ? "相反规则" : "核实引文"}</strong>
        <p>{item.evidence_key ? "依据 " + item.evidence_key : "图谱位置 " + item.target_path}</p>
        {item.section_revision_id && <p>章节修订 {item.section_revision_id}</p>}
        <blockquote>{item.text}</blockquote>
        <p>条件 · {item.condition || "未明示"}{item.actor && "　主体 · " + item.actor}</p>
      </div>)}
    </details>}
    {!!gap.review_history?.length && <details>
      <summary>过往核实记录（{gap.review_history.length}）</summary>
      <ol>{[...gap.review_history].reverse().map((event, i) => <li key={i}>
        {new Date(event.recorded_at).toLocaleString()} · 原结论为{outcomes[event.answerability]} · {changes[event.change]}
        {event.first_issue && " · 首次引用问题为" + (correctionLabels[event.first_issue] ?? event.first_issue)}
      </li>)}</ol>
    </details>}
  </>;
}
