import { useEffect, useRef, useState, type ReactNode } from "react";
import { RefreshCw } from "lucide-react";
import { api, date, mutation } from "../../web/src/api";
import {
  DocumentReferences,
  ReferenceIndexNotice,
  ReferenceStatus,
  ReferenceTable,
  useReferencePage,
  type OpenReference,
} from "./DocumentReferences";
import { initialProgress, matchReferences, type BatchProgress } from "./referenceBatch";
import { useReferenceDocument } from "./ReferencePreview";
import {
  canSuggestReference,
  suggestibleStatuses,
  displayPath,
  referenceLocation,
  referencePosition,
  referenceStatus,
  type DocumentReference,
  type LoadReferenceDocument,
  type ReferenceContext,
  type ReferenceDocument,
  type ResolutionStatus,
} from "./referenceModel";

export function ReferenceManagement({
  context,
  documents,
  initialDocument,
  highlighted,
  packages,
  load,
  editable,
  check,
  onPreview,
  onRepair,
  onRefresh,
  onReturn,
}: {
  context: ReferenceContext;
  documents: ReferenceDocument[];
  initialDocument?: string;
  highlighted?: string;
  packages: readonly { id: string; name: string }[];
  load: LoadReferenceDocument;
  editable: boolean;
  check: boolean;
  onPreview: OpenReference;
  onRepair: (item: DocumentReference, suggest?: boolean) => void;
  onRefresh: () => void;
  onReturn?: () => void;
}) {
  const [pack, setPack] = useState("");
  const [documentId, setDocument] = useState(initialDocument || "");
  const [readRetry, setReadRetry] = useState(0);
  const list = documents.filter((item) => !pack || item.package_id === pack);
  const nameCounts = new Map<string, number>();
  for (const item of list)
    nameCounts.set(item.name, (nameCounts.get(item.name) || 0) + 1);
  const doc =
    list.find((item) => item.id === documentId) ||
    (check ? undefined : list[0]);
  const read = useReferenceDocument(check ? undefined : doc?.revision_id, load, readRetry);
  const docIds = doc
    ? [doc.id]
    : pack
      ? list.map((item) => item.id)
      : undefined;
  const knownPackageIds = new Set(documents.map((item) => item.package_id));
  const scopeFilters = (
    <>
      {knownPackageIds.size > 1 && (
        <label className="reference-field">
          <span>资料包</span>
          <select
            aria-label="资料包"
            value={pack}
            onChange={(e) => {
              setPack(e.target.value);
              setDocument("");
            }}
          >
            <option value="">全部资料包</option>
            {packages
              .filter((item) => knownPackageIds.has(item.id))
              .map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
          </select>
        </label>
      )}
      <label className="reference-field reference-field-document">
        <span>文档</span>
        <select
          aria-label="文档"
          value={doc?.id ?? ""}
          onChange={(e) => setDocument(e.target.value)}
        >
          {check && (
            <option value="">
              {pack ? "资料包内全部文档" : "项目内全部文档"}
            </option>
          )}
          {!check && !doc && <option value="">当前范围没有文档</option>}
          {list.map((item) => (
            <option key={item.id} value={item.id}>
              {item.name}
              {(nameCounts.get(item.name) || 0) > 1
                ? ` · ${item.path || packages.find((p) => p.id === item.package_id)?.name || ""}`
                : ""}
            </option>
          ))}
        </select>
      </label>
    </>
  );
  const title = check ? "引用检查" : "文档引用";
  const heading = (actions?: ReactNode) => (
    <header className="reference-heading reference-management-heading">
      <div className="reference-heading-title">
        <h1>{title}</h1>
        <span className="reference-scope-chip">{context.label}</span>
      </div>
      {(onReturn || actions) && (
        <div className="reference-actions">
          {onReturn && <button type="button" onClick={onReturn}>返回阅读位置</button>}
          {actions}
        </div>
      )}
    </header>
  );
  return (
    <section className="reference-management" aria-label={title}>
      {check ? (
        docIds && (!docIds.length || docIds.length > 100) ? (
          <>
            {heading()}
            <div className="reference-filters">{scopeFilters}</div>
            <p role="status">
              {docIds.length
                ? "请选择一篇文档检查，此资料包超过单次可检查的文档数量。"
                : "当前资料包没有可读文档。"}
            </p>
          </>
        ) : (
          <ReferenceProblems
            context={context}
            load={load}
            documentIds={docIds}
            highlighted={doc?.id === initialDocument ? highlighted : undefined}
            editable={editable}
            onPreview={onPreview}
            onRepair={onRepair}
            onRefresh={onRefresh}
            heading={heading}
            scopeFilters={scopeFilters}
          />
        )
      ) : (
        <>
          {heading()}
          <div className="reference-filters">{scopeFilters}</div>
          {doc && !read && <p role="status">正在读取文档…</p>}
          {read?.error && (
            <p role="alert">
              {read.error}{" "}
              <button type="button" onClick={() => setReadRetry((attempt) => attempt + 1)}>
                重试读取
              </button>
            </p>
          )}
          {read?.document && (
            <DocumentReferences
              context={context}
              document={read.document}
              section=""
              drawer={false}
              onPreview={onPreview}
            />
          )}
        </>
      )}
    </section>
  );
}

type RepairSummary = {
  repaired_count: number | null;
  remaining: Partial<Record<ResolutionStatus, number>>;
};

const structural = Object.keys(referenceStatus).filter(
  (item) => item !== "resolved",
) as ResolutionStatus[];
function ReferenceProblems({
  context,
  load,
  documentIds,
  highlighted,
  editable,
  onPreview,
  onRepair,
  onRefresh,
  heading,
  scopeFilters,
}: {
  context: ReferenceContext;
  load: LoadReferenceDocument;
  documentIds?: string[];
  highlighted?: string;
  editable: boolean;
  onPreview: OpenReference;
  onRepair: (item: DocumentReference, suggest?: boolean) => void;
  onRefresh: () => void;
  heading: (actions?: ReactNode) => ReactNode;
  scopeFilters: ReactNode;
}) {
  const [filter, setFilter] = useState<"all" | "unresolved" | "changed">("all");
  const [reason, setReason] = useState<ResolutionStatus | "">("");
  const [includeExcluded, setIncludeExcluded] = useState(false);
  const [showAllProblems, setShowAllProblems] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildError, setRebuildError] = useState("");
  const [rebuildResult, setRebuildResult] = useState<RepairSummary | null>();
  const rebuildRequest = useRef<AbortController | null>(null);
  const scopeId =
    "release_id" in context.scope
      ? context.scope.release_id
      : context.scope.analysis_set_id;
  useEffect(
    () => () => rebuildRequest.current?.abort(),
    [context.project, scopeId],
  );
  const exactReference = !showAllProblems && highlighted;
  const query = useReferencePage(context, "check", {
    ...(documentIds && { document_ids: documentIds }),
    include_excluded: includeExcluded || !!exactReference,
    ...(exactReference && { reference_id: exactReference }),
    ...(filter === "changed"
      ? { resolution_status: ["resolved"], content_status: ["changed"] }
      : reason
        ? { resolution_status: [reason] }
        : filter === "unresolved"
          ? { resolution_status: structural }
          : {}),
  });
  const page = query.data;
  const [batch, setBatch] = useState<BatchProgress>();
  const [running, setRunning] = useState(false);
  const [stopping, setStopping] = useState(false);
  const active = useRef<{ controller: AbortController; stop: boolean } | null>(null);
  useEffect(() => () => active.current?.controller.abort(), [context.project, scopeId, editable]);
  const batchScope = JSON.stringify([context.project, scopeId, documentIds, reason, filter, editable]);
  useEffect(() => setBatch(undefined), [batchScope]);
  async function startBatch(retry?: Set<string>) {
    if (active.current || rebuilding || !editable || !("analysis_set_id" in context.scope)) return;
    const task = { controller: new AbortController(), stop: false };
    active.current = task;
    setBatch(initialProgress);
    setRunning(true);
    setStopping(false);
    setRebuildResult(undefined);
    setRebuildError("");
    await matchReferences(context, load, {
      document_ids: documentIds,
      resolution_status: reason ? [reason] : suggestibleStatuses,
    }, task.controller.signal, () => task.stop, setBatch, retry);
    active.current = null;
    setRunning(false);
    if (task.controller.signal.aborted) return;
    onRefresh();
  }
  async function rebuild() {
    setBatch(undefined);
    if (rebuilding || !editable || !("analysis_set_id" in context.scope))
      return;
    setRebuilding(true);
    setRebuildError("");
    setRebuildResult(undefined);
    const request = new AbortController();
    rebuildRequest.current = request;
    try {
      const rebuild = await api<{ job_id?: string; repair?: RepairSummary }>(
        `/api/v4/projects/${context.project}/document-references/rebuild`,
        { ...mutation("POST", context.scope), signal: request.signal },
      );
      let repair = rebuild.repair;
      if (rebuild.job_id) {
        query.refresh();
        const jobPath = `/jobs/${encodeURIComponent(rebuild.job_id)}?project_id=${encodeURIComponent(context.project)}`;
        while (!request.signal.aborted) {
          const job = await api<{
            state: string;
            error?: { message?: string };
            result?: { repair?: RepairSummary };
          }>(jobPath, {
            signal: request.signal,
          });
          if (job.state === "succeeded") {
            repair = job.result?.repair;
            break;
          }
          if (["failed", "cancelled", "paused"].includes(job.state)) {
            throw new Error(job.error?.message || "引用索引重建尚未完成。");
          }
          await new Promise<void>((resolve) =>
            window.setTimeout(resolve, 1500),
          );
        }
      }
      if (request.signal.aborted) return;
      query.refresh();
      onRefresh();
      setRebuildResult(repair ?? null);
    } catch (failure) {
      if (request.signal.aborted) return;
      setRebuildError(
        failure instanceof Error ? failure.message : String(failure),
      );
    } finally {
      if (rebuildRequest.current === request) {
        rebuildRequest.current = null;
        setRebuilding(false);
      }
    }
  }
  const summary = page?.summary;
  const items = page?.items ?? [];
  const nonExcludedCount = summary
    ? summary.checked_reference_count - summary.excluded_reference_count
    : 0;
  const setProblemFilter = (value: typeof filter) => {
    setFilter(value);
    setReason("");
  };
  const filters = [
    { value: "all", label: "全部问题", count: undefined },
    { value: "unresolved", label: "需处理", count: summary?.unresolved_reference_count },
    { value: "changed", label: "内容变化", count: summary?.changed_reference_count },
  ] as const;
  const number = new Intl.NumberFormat("zh-CN");
  const remainingCount = Object.values(rebuildResult?.remaining || {}).reduce((total, count) => total + count, 0);
  return (
    <>
      {heading(
        <>
          <button className="reference-recheck" type="button" disabled={query.busy || rebuilding || running} onClick={query.refresh}>
            <RefreshCw size={14} aria-hidden="true" /> 重新检查
          </button>
          {editable && "analysis_set_id" in context.scope && (
            running ? (
              <button type="button" disabled={stopping} onClick={() => {
                if (active.current) active.current.stop = true;
                setStopping(true);
              }}>{stopping ? "正在收尾…" : "停止匹配"}</button>
            ) : !exactReference && filter !== "changed" && (!reason || suggestibleStatuses.includes(reason)) && (
              <button type="button" className="primary"
                title="匹配当前筛选下所有分页的待处理引用，自动保存明确目标。每条最多调用一次模型。"
                disabled={query.busy || rebuilding || !items.length || !page || !["ready", "partial"].includes(page.index_state)}
                onClick={() => void startBatch()}>AI 批量匹配</button>
            )
          )}
          {editable && (
            <button className="reference-repair-action" type="button" disabled={running || rebuilding || !page} onClick={() => void rebuild()}>
              {rebuilding
                ? "正在检查并修复…"
                : page?.index_state === "ready" || page?.index_state === "partial"
                  ? "批量修复可确定引用"
                  : "更新引用索引"}
            </button>
          )}
        </>,
      )}
      <div className="reference-filters" inert={running}>
        {scopeFilters}
        {filter !== "changed" && (
          <label className="reference-field">
            <span>问题类型</span>
            <select
              aria-label="问题类型"
              value={reason}
              onChange={(e) => setReason(e.target.value as ResolutionStatus | "")}
            >
              <option value="">全部类型</option>
              {structural.map((value) => (
                <option key={value} value={value}>
                  {referenceStatus[value]}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="reference-toggle">
          <input
            type="checkbox"
            checked={includeExcluded}
            onChange={(e) => setIncludeExcluded(e.target.checked)}
          />
          <span>显示已排除</span>
        </label>
      </div>
      <div className="reference-results-toolbar">
        <div className="reference-problem-filters" inert={running} role="group" aria-label="问题范围">
          {filters.map(({ value, label, count }) => (
            <button key={value} type="button" aria-pressed={filter === value} onClick={() => setProblemFilter(value)}>
              {label}
              {count != null && <span>{number.format(count)}</span>}
            </button>
          ))}
        </div>
        {exactReference && (
          <button type="button" onClick={() => setShowAllProblems(true)}>查看全部问题</button>
        )}
        {summary && (
          <p className="reference-check-summary" role="status" title={query.time ? `查询于 ${date(page?.checked_at || query.time)}` : undefined}>
            {page?.index_state === "partial" ? "已检查部分" : "已检查"} {number.format(summary.checked_reference_count)} 条
            {summary.excluded_reference_count > 0 && ` · 已排除 ${number.format(summary.excluded_reference_count)} 条`}
          </p>
        )}
      </div>
      {query.busy && <p role="status">正在检查引用…</p>}
      {query.error && (
        <p role="alert">
          {query.error}{" "}
          <button type="button" onClick={onRefresh}>
            刷新工作区
          </button>
        </p>
      )}
      {page && <ReferenceIndexNotice page={page} />}
      {batch && (
        <aside className="reference-repair-result" aria-label="AI 批量匹配结果">
          <p role="status">
            <strong>{batch.phase}</strong>
            <span>已处理 {batch.processed} / {batch.total} 条 · 已保存 {batch.saved} 条 · 未匹配 {batch.unmatched} 条 · 失败 {batch.failed} 条</span>
          </p>
          {running && <p>正在跨页处理当前筛选范围，请保持页面打开。停止后会保存已匹配的结果。</p>}
          {batch.error && <p role="alert">{batch.error} 请刷新后核对已保存的引用。</p>}
          {!running && !batch.error && batch.failed > 0 && (
            <button type="button" disabled={query.busy || rebuilding || !page}
              onClick={() => void startBatch(new Set(batch.failedKeys))}>仅重试失败项</button>
          )}
          {!!batch.details.length && (
            <details>
              <summary>查看未匹配和失败原因</summary>
              {batch.details.map((detail, index) => <p key={index}>{detail}</p>)}
            </details>
          )}
        </aside>
      )}
      {rebuildError && <p role="alert">{rebuildError}</p>}
      {rebuildResult !== undefined && (
        <aside className="reference-repair-result" aria-label="本次批量修复结果">
          <p role="status">
            <strong>{rebuildResult?.repaired_count != null
              ? `本次修复 ${number.format(rebuildResult.repaired_count)} 条`
              : "引用索引检查已完成"}</strong>
            {rebuildResult && <span>项目草稿 · 剩余 {number.format(remainingCount)} 条需处理</span>}
          </p>
          {rebuildResult?.repaired_count === 0 && remainingCount > 0 && (
            <p>剩余引用缺少可直接确认的目标。可按原因筛选，使用 AI 匹配或手动修复。</p>
          )}
          {remainingCount > 0 && (
            <div className="reference-actions">
              {structural.map((status) => {
                const count = rebuildResult?.remaining[status];
                return count ? (
                  <button
                    key={status}
                    type="button"
                    onClick={() => {
                      setShowAllProblems(true);
                      setFilter("unresolved");
                      setReason(status);
                    }}
                  >
                    {referenceStatus[status]} {number.format(count)}
                  </button>
                ) : null;
              })}
            </div>
          )}
        </aside>
      )}
      {page?.index_state === "ready" && !items.length && (
        <p role="status">
          {exactReference
            ? "此引用当前没有需要检查的问题。"
            : filter === "all" &&
                !reason &&
                summary?.unresolved_reference_count === 0 &&
                summary.changed_reference_count === 0
              ? nonExcludedCount
                ? `本次检查的 ${nonExcludedCount} 条未排除引用均可定位。`
                : summary.excluded_reference_count
                  ? "此范围内的显式引用均已排除。"
                  : "此范围内没有显式引用。"
              : "没有符合筛选条件的引用问题。"}
        </p>
      )}
      <ReferenceTable query={query} columns={["引用 / 来源", "状态", "目标", "操作"]}>
        {items.map((item) => {
          const target = referenceLocation(item, "outgoing");
          const source = referenceLocation(item, "incoming");
          return (
            <tr key={item.reference_id} role="row" data-current={item.reference_id === highlighted || undefined}>
              <td role="cell">
                <button type="button" className="reference-item-title" onClick={() => onPreview(source)}>
                  <strong>{item.link_text || item.source_document_title || "查看来源"}</strong>
                  {source && <span>{[source.document_title, displayPath(source), referencePosition(item)].filter(Boolean).join(" · ")}</span>}
                </button>
                {item.excerpt && <p className="reference-row-excerpt">{item.excerpt}</p>}
              </td>
              <td role="cell"><ReferenceStatus item={item} /></td>
              <td role="cell">
                {target ? (
                  <button type="button" className="reference-item-title" onClick={() => onPreview(target, item)}>
                    <strong>{target.document_title}</strong>
                    {displayPath(target) && <span>{displayPath(target)}</span>}
                  </button>
                ) : <small className="reference-muted reference-target-path">{item.raw_href === "(unavailable)" ? "—" : item.raw_href}</small>}
              </td>
              <td role="cell">
                <div className="reference-actions">
                  {editable && canSuggestReference(item) && (
                    <button type="button" className="primary" disabled={running} onClick={() => onRepair(item, true)}>AI 匹配</button>
                  )}
                  {editable ? (
                    <button type="button" disabled={running} onClick={() => onRepair(item)}>{item.excluded ? "恢复" : "手动修复"}</button>
                  ) : (
                    <button type="button" onClick={() => onPreview(target, item)}>预览</button>
                  )}
                </div>
              </td>
            </tr>
          );
        })}
      </ReferenceTable>
    </>
  );
}
