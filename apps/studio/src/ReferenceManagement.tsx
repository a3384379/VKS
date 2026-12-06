import { useEffect, useRef, useState } from "react";
import { api, date, mutation } from "../../web/src/api";
import {
  DocumentReferences,
  ReferenceIndexNotice,
  ReferenceStatus,
  ReferenceTable,
  useReferencePage,
  type OpenReference,
} from "./DocumentReferences";
import { useReferenceDocument } from "./ReferencePreview";
import {
  canSuggestReference,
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
  return (
    <section
      className="reference-management"
      aria-label={check ? "引用检查" : "文档引用"}
    >
      <header className="reference-heading">
        <div>
          <h1>{check ? "引用检查" : "文档引用"}</h1>
          <p className="reference-scope">{context.label}</p>
        </div>
        {onReturn && (
          <button type="button" onClick={onReturn}>
            返回阅读位置
          </button>
        )}
      </header>
      <div className="reference-filters">
        {knownPackageIds.size > 1 && (
          <label>
            资料包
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
        <label>
          文档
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
      </div>
      {check ? (
        docIds && (!docIds.length || docIds.length > 100) ? (
          <p role="status">
            {docIds.length
              ? "请选择一篇文档检查，此资料包超过单次可检查的文档数量。"
              : "当前资料包没有可读文档。"}
          </p>
        ) : (
          <ReferenceProblems
            context={context}
            documentIds={docIds}
            highlighted={doc?.id === initialDocument ? highlighted : undefined}
            editable={editable}
            onPreview={onPreview}
            onRepair={onRepair}
            onRefresh={onRefresh}
          />
        )
      ) : (
        <>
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

const structural = Object.keys(referenceStatus).filter(
  (item) => item !== "resolved",
) as ResolutionStatus[];
function ReferenceProblems({
  context,
  documentIds,
  highlighted,
  editable,
  onPreview,
  onRepair,
  onRefresh,
}: {
  context: ReferenceContext;
  documentIds?: string[];
  highlighted?: string;
  editable: boolean;
  onPreview: OpenReference;
  onRepair: (item: DocumentReference, suggest?: boolean) => void;
  onRefresh: () => void;
}) {
  const [filter, setFilter] = useState<"all" | "unresolved" | "changed">("all");
  const [reason, setReason] = useState<ResolutionStatus | "">("");
  const [includeExcluded, setIncludeExcluded] = useState(false);
  const [showAllProblems, setShowAllProblems] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildError, setRebuildError] = useState("");
  const [rebuildNotice, setRebuildNotice] = useState("");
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
  async function rebuild() {
    if (rebuilding || !editable || !("analysis_set_id" in context.scope))
      return;
    setRebuilding(true);
    setRebuildError("");
    setRebuildNotice("");
    const request = new AbortController();
    rebuildRequest.current = request;
    try {
      const rebuild = await api<{ job_id?: string }>(
        `/api/v4/projects/${context.project}/document-references/rebuild`,
        { ...mutation("POST", context.scope), signal: request.signal },
      );
      if (rebuild.job_id) {
        query.refresh();
        const jobPath = `/jobs/${encodeURIComponent(rebuild.job_id)}?project_id=${encodeURIComponent(context.project)}`;
        while (!request.signal.aborted) {
          const job = await api<{
            state: string;
            error?: { message?: string };
          }>(jobPath, {
            signal: request.signal,
          });
          if (job.state === "succeeded") break;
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
      setRebuildNotice("引用索引已更新，已匹配可确定的引用。");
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
  return (
    <>
      <div className="reference-filters">
        <div className="reference-segment" role="group" aria-label="问题范围">
          <button
            type="button"
            aria-pressed={filter === "all"}
            onClick={() => setProblemFilter("all")}
          >
            全部
          </button>
          <button
            type="button"
            aria-pressed={filter === "unresolved"}
            onClick={() => setProblemFilter("unresolved")}
          >
            需处理
          </button>
          <button
            type="button"
            aria-pressed={filter === "changed"}
            onClick={() => setProblemFilter("changed")}
          >
            内容变化
          </button>
        </div>
        {filter !== "changed" && (
          <label>
            问题类型
            <select
              aria-label="问题类型"
              value={reason}
              onChange={(e) =>
                setReason(e.target.value as ResolutionStatus | "")
              }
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
          显示已排除
        </label>
        {exactReference && (
          <button type="button" onClick={() => setShowAllProblems(true)}>
            查看全部问题
          </button>
        )}
        <button type="button" onClick={query.refresh}>
          重新检查
        </button>
        {editable && (
          <button type="button" disabled={rebuilding || !page} onClick={() => void rebuild()}>
            {rebuilding
              ? "正在检查并修复…"
              : page?.index_state === "ready" || page?.index_state === "partial"
                ? "批量修复可确定引用"
                : "更新引用索引"}
          </button>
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
      {rebuildError && <p role="alert">{rebuildError}</p>}
      {rebuildNotice && <p role="status">{rebuildNotice}</p>}
      {summary && (
        <p className="reference-muted" role="status">
          {page?.index_state === "partial" ? "已检查部分" : "已检查"}{" "}
          {summary.checked_reference_count} 条引用 · 需处理{" "}
          {summary.unresolved_reference_count} · 内容变化{" "}
          {summary.changed_reference_count} · 已排除{" "}
          {summary.excluded_reference_count}
          {query.time && ` · 查询于 ${date(page?.checked_at || query.time)}`}
        </p>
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
            <tr key={item.reference_id} data-current={item.reference_id === highlighted || undefined}>
              <td>
                <button type="button" className="reference-item-title" onClick={() => onPreview(source)}>
                  <strong>{item.link_text || item.source_document_title || "查看来源"}</strong>
                  {source && <span>{[source.document_title, displayPath(source), referencePosition(item)].filter(Boolean).join(" · ")}</span>}
                </button>
                {item.excerpt && <p className="reference-row-excerpt">{item.excerpt}</p>}
              </td>
              <td><ReferenceStatus item={item} /></td>
              <td>
                {target ? (
                  <button type="button" className="reference-item-title" onClick={() => onPreview(target, item)}>
                    <strong>{target.document_title}</strong>
                    {displayPath(target) && <span>{displayPath(target)}</span>}
                  </button>
                ) : <small className="reference-muted reference-target-path">{item.raw_href === "(unavailable)" ? "—" : item.raw_href}</small>}
              </td>
              <td>
                <div className="reference-actions">
                  {editable && canSuggestReference(item) && (
                    <button type="button" className="primary" onClick={() => onRepair(item, true)}>AI 匹配</button>
                  )}
                  {editable ? (
                    <button type="button" onClick={() => onRepair(item)}>{item.excluded ? "恢复" : "手动修复"}</button>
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
