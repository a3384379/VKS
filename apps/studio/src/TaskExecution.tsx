import { useEffect, useState } from "react";
import { api, date } from "../../web/src/api";
import { BatchResultList } from "./BatchResultList";
import { referenceStatus, type ResolutionStatus } from "./referenceModel";

type Counts = Record<string, number>;
export type JobOutput = {
  release_id?: string;
  commit_id?: string;
  adopted_commit_id?: string;
  download_url?: string;
  download_until?: string;
  from?: { commit_id?: string; release_id?: string };
  to?: { commit_id?: string; release_id?: string };
  completed?: Record<string, {
    id?: string;
    label: string;
    message: string;
    status?: string;
    saved?: boolean;
    reattached?: boolean;
  }>;
  issues?: Array<{ label?: string; message?: string }>;
  processed?: number;
  details_truncated?: boolean;
  filename?: string;
  format?: string;
  repair?: {
    remaining: Partial<Record<ResolutionStatus, number>>;
    items?: Array<{ label: string; source_title: string; status: ResolutionStatus; target_title?: string }>;
  };
};

const metricLabels: Record<string, string> = {
  repaired: "本次修复", remaining: "仍需处理", checked: "已检查", resolved: "可定位",
  excluded: "已排除", saved: "已保存", reused: "已复用", failed: "失败",
  insufficient: "依据不足", unprocessed: "未执行", pending: "待处理", skipped: "已跳过",
  manual: "保留人工结果", preserved: "保留原关联", reattached: "重接引用",
  total: "任务范围", processed: "已处理", accepted_count: "已导入", prepared: "已生成计划",
  generated: "预览已生成", unavailable_domains: "无法比较的类型",
};
const statusLabels: Record<string, string> = {
  saved: "已保存", reused: "已复用", failed: "失败", pending: "未执行",
  generated: "预览已生成", insufficient: "依据不足",
};
const errorLabels: Record<string, string> = {
  VKS_INVALID_EVIDENCE: "生成内容缺少有效原文依据",
  VKS_MODEL_FAILED: "模型调用失败",
  VKS_MODEL_NOT_CONFIGURED: "当前项目未启用可用模型",
  VKS_VERSION_CONFLICT: "任务执行期间资料或关联已变化",
};
const executionDescriptions: Record<string, string> = {
  document_reference_rebuild: "扫描当前工作草稿的文档引用，解析文档路径和章节锚点，将目标明确的引用写入索引。",
  reassociation_preview: "为所选原型菜单或控件生成关联候选。预览生成后，需要确认才能写入关联。",
  explanation_batch: "为选中的有效原型关联生成讲解。已有讲解符合当前原文时会复用。",
  associate_all: "扫描原型菜单和控件，匹配文档证据，保存可确认的关联并记录未完成项。",
  material_migrate: "核对更新资料对已有原型关联的影响，保留可沿用的关联，重新接入可确定的原文章节。",
  import: "校验导入资料，保存原始制品和可读取的文档、原型等结果。",
  import_preview: "校验资料包和导入范围，生成导入预检结果。",
  version_compare: "比较指定的两个版本，记录文档、原型、图谱及其关系的变化。",
  version_restore: "按确认的恢复范围校验依赖，写入新的工作区记录。",
  export: "按提交时选择的版本和内容范围生成可下载的成品。",
  graph_generation_preview: "检索图谱依据，生成业务流程和资料缺口预览，再校验引用。",
  knowledge_change_prepare: "根据指定资料范围准备变更计划。",
  knowledge_change_batch_prepare: "为多项知识变更准备变更计划。",
  historical_vector_index: "读取固定版本的可检索文档，建立该版本的向量索引。",
  index: "解析所选资料，建立工作区的检索索引。",
  instance_backup: "读取实例备份范围，保存数据库和必要对象。",
};

const PAGE_SIZE = 10;
const number = new Intl.NumberFormat("zh-CN");

export function OutcomeCounts({ counts, kind, compact = false }: { counts?: Counts; kind: string; compact?: boolean }) {
  const values = Object.entries(counts || {}).filter(([key, value]) => metricLabels[key] && Number.isFinite(value));
  if (!values.length) return null;
  return <dl aria-label="处理数量" className={`studio-task-counts${compact ? " is-compact" : ""}`}>
    {(compact ? values.slice(0, 4) : values).map(([key, value]) => <div key={key} data-outcome={key}>
      <dt>{key === "total" && kind === "version_compare" ? "差异条目" : metricLabels[key]}</dt>
      <dd>{number.format(value)}</dd>
    </div>)}
  </dl>;
}

type Line = { label: string; status: string; reason?: string; key: string };
type RemotePage = {
  total: number; processed: number; saved?: number; reused?: number; failed?: number;
  next_offset?: number | null;
  counts?: Counts;
  items: Array<{ item_id: string; label: string; status: string; module_label?: string; error?: { message?: string; code?: string }; error_code?: string }>;
};

function ResultLines({ rows, offset, next, onPage, total, caption = "逐项结果" }: {
  rows: Line[]; offset: number; next?: number | null; total: number; onPage?: (offset: number) => void; caption?: string;
}) {
  if (!rows.length && !offset) return null;
  return <section className="studio-task-lines" aria-label={caption}>
    <h4>{caption}</h4>
    <ul>{rows.map((row) => <li key={row.key}>
      <div><strong>{row.label}</strong> {row.status && <span>{row.status}</span>}</div>
      {row.reason && <p>{row.reason}</p>}
    </li>)}</ul>
    {onPage && total > PAGE_SIZE && <nav className="studio-task-actions" aria-label="任务明细分页">
      <span>{offset + 1}–{offset + rows.length} / {number.format(total)} 项</span>
      <button type="button" disabled={!offset} onClick={() => onPage(Math.max(0, offset - PAGE_SIZE))}>上一页</button>
      <button type="button" disabled={next == null} onClick={() => next != null && onPage(next)}>下一页</button>
    </nav>}
  </section>;
}

function BatchExecution({ project, id, kind, updated }: { project: string; id: string; kind: string; updated: string }) {
  const [offset, setOffset] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{ offset: number; data?: RemotePage; error?: string }>();
  const explanation = kind === "explanation_batch";
  useEffect(() => {
    const controller = new AbortController();
    const endpoint = explanation ? "interactive/explanation-batches" : "interactive/reassociate/batch-preview";
    void api<RemotePage>(`/api/v3/projects/${project}/${endpoint}/${id}?offset=${offset}&limit=${PAGE_SIZE}`,
      { signal: controller.signal }).then(
      (data) => { if (!controller.signal.aborted) setResult({ offset, data }); },
      (failure) => {
        if (!controller.signal.aborted) setResult({ offset, error: failure instanceof Error ? failure.message : "无法读取逐项结果。" });
      },
    );
    return () => controller.abort();
  }, [project, id, offset, explanation, updated, attempt]);
  const current = result?.offset === offset ? result : undefined;
  const data = current?.data;
  const counts: Counts | undefined = data && (explanation
    ? { saved: data.saved ?? 0, reused: data.reused ?? 0, failed: data.failed ?? 0,
        unprocessed: Math.max(0, data.total - data.processed), processed: data.processed, total: data.total }
    : { ...data.counts, processed: data.processed, total: data.total });
  return <>
    {!current && <p role="status">正在读取本次批量结果…</p>}
    {current?.error && <p role="alert">{current.error} <button type="button" onClick={() => setAttempt((n) => n + 1)}>重试读取</button></p>}
    <OutcomeCounts counts={counts} kind={kind} />
    {data && <ResultLines offset={offset} total={data.total} next={data.next_offset} onPage={setOffset}
      rows={data.items.map((item) => {
        const code = item.error?.code || item.error_code;
        return {
          key: item.item_id, label: item.label, status: statusLabels[item.status] || "状态待核对",
          reason: [item.module_label !== item.label ? item.module_label : "",
            item.error?.message || (code ? errorLabels[code] || code : ""),
            !code && !item.error?.message && item.status === "failed" ? "历史记录未保留失败原因" : ""]
            .filter(Boolean).join(" · "),
        };
      })} />}
  </>;
}

export function TaskExecution({ project, id, kind, state, updated, result, counts, restricted }: {
  project: string; id: string; kind: string; state: string; updated: string;
  result?: JobOutput; counts?: Counts; restricted?: boolean;
}) {
  const [offset, setOffset] = useState(0);
  const [bulkCounts, setBulkCounts] = useState<Counts>();
  const bulkBase = `/api/v3/projects/${project}/associations/batch`;
  const needsBulkCounts = !restricted && kind === "associate_all" && !!result?.processed && counts?.failed == null;
  useEffect(() => {
    if (!needsBulkCounts) return;
    const controller = new AbortController();
    void api<{ counts?: Counts; diagnostics_restricted?: boolean }>(
      `${bulkBase}/items?job_id=${id}&limit=1&summary=true`, { signal: controller.signal },
    ).then(
      (response) => { if (!controller.signal.aborted) setBulkCounts(response.diagnostics_restricted ? undefined : response.counts); },
      () => { if (!controller.signal.aborted) setBulkCounts(undefined); },
    );
    return () => controller.abort();
  }, [bulkBase, id, needsBulkCounts, updated]);

  const batch = kind === "explanation_batch" || kind === "reassociation_preview";
  const legacyReference = kind === "document_reference_rebuild" && !result?.repair && state === "succeeded";
  const migration = Object.entries(kind === "material_migrate" ? result?.completed || {} : {}).map(([key, item]) => ({
    key, label: item.label, status: item.reattached ? "已重接" : item.saved ? "已保留" : "待处理", reason: item.message,
  }));
  const issues = (kind === "associate_all" ? undefined : result?.issues)?.filter((issue) => !!issue?.message) || [];
  const repairReasons = Object.entries(result?.repair?.remaining || {});
  const refItems = result?.repair?.items || [];
  const metrics = { ...counts, ...bulkCounts };
  if (kind === "associate_all" && metrics.failed != null && metrics.insufficient != null) {
    delete metrics.pending;
  }
  return <section className="studio-task-execution" aria-label="执行结果">
    <h3>执行结果</h3>
    {executionDescriptions[kind] && <p>{executionDescriptions[kind]}</p>}
    {restricted ? <p>当前权限仅能查看任务状态。</p> : <>
      {batch ? <BatchExecution {...{ project, id, kind, updated }} /> : <OutcomeCounts counts={metrics} kind={kind} />}
      {legacyReference && <p>此历史任务保留了索引状态，未记录本次修复或剩余数量。</p>}
      {kind === "document_reference_rebuild" && result?.repair && !refItems.length &&
        Object.keys(result.repair.remaining).length > 0 && <p>此任务未保存逐项记录。</p>}
      {repairReasons.length > 0 && <ul className="studio-task-reasons" aria-label="剩余引用的原因">
        {repairReasons.map(([reason, count]) => <li key={reason}>{referenceStatus[reason as ResolutionStatus]} {number.format(count)} 条</li>)}
      </ul>}
      <ResultLines caption="修复及待处理样例" total={refItems.length} offset={0}
        rows={refItems.map((item, index) => ({
          key: String(index), label: item.label, status: item.status === "resolved" ? "已修复" : referenceStatus[item.status],
          reason: [item.source_title, item.target_title].filter(Boolean).join(" → "),
        }))} />
      <ResultLines total={migration.length} offset={offset} onPage={setOffset}
        next={offset + PAGE_SIZE < migration.length ? offset + PAGE_SIZE : null}
        rows={migration.slice(offset, offset + PAGE_SIZE)} />
      {issues.length > 0 && <details><summary>诊断记录（{number.format(issues.length)} 条）</summary>
        <ul>{issues.map((issue, i) => <li key={i}>{issue.label && <strong>{issue.label} · </strong>}{issue.message}</li>)}</ul>
      </details>}
      {kind === "associate_all" && !!result?.processed &&
        <BatchResultList base={bulkBase} job={{ id, state, result }} />}
      {result?.filename && kind === "export" && <p>{result.filename} {result.format && `· ${result.format}`}</p>}
      {result?.download_until && kind === "export" && <p>下载有效期至 {date(result.download_until)}</p>}
    </>}
  </section>;
}
