import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { GitFork, X } from "lucide-react";
import { ReferenceDialog } from "./ReferencePreview";
import {
  chapterPath,
  displayPath,
  errorMessage,
  indexStatus,
  referenceLocation,
  referencePosition,
  referenceQuery,
  referenceStatus,
  type DocumentReference,
  type ReferenceContext,
  type ReferenceDirection,
  type ReferenceDocumentDetail,
  type ReferenceLocation,
  type ReferencePage,
} from "./referenceModel";

export type OpenReference = (
  location: ReferenceLocation | undefined,
  item?: DocumentReference,
) => void;

export function useReferencePage(
  context: ReferenceContext,
  kind: "query" | "check",
  filters: object,
) {
  const filterKey = JSON.stringify(filters);
  const key = JSON.stringify([
    context.project,
    context.scope,
    context.version,
    kind,
    filterKey,
  ]);
  const [navigation, setNavigation] = useState({ key, page: 1 });
  const [pageSize, setPageSize] = useState(10);
  const [attempt, setAttempt] = useState(0);
  const page = navigation.key === key ? navigation.page : 1;
  const requestKey = JSON.stringify([key, page, pageSize, attempt]);
  const [result, setResult] = useState<{
    key: string;
    requestKey: string;
    time: string;
    data?: ReferencePage;
    error?: string;
  }>();
  const load = useRef(context);
  load.current = context;
  useEffect(() => {
    const controller = new AbortController();
    const time = new Date().toISOString();
    void referenceQuery(
      load.current,
      kind,
      { ...JSON.parse(filterKey), page, limit: pageSize },
      controller.signal,
    ).then(
      (data) => {
        if (controller.signal.aborted) return;
        if (
          data.scope?.selection_version != null &&
          data.scope.selection_version !== load.current.version
        ) {
          setResult({ key, requestKey, time, error: "草稿已更新，请刷新工作区后重新检查。" });
        } else {
          setResult({ key, requestKey, time, data });
        }
      },
      (error) => {
        if (!controller.signal.aborted)
          setResult({ key, requestKey, time, error: errorMessage(error) });
      },
    );
    return () => controller.abort();
  }, [key, requestKey, page, pageSize, kind, filterKey]);
  const goTo = (page: number) => setNavigation({ key, page });
  return {
    ...(result?.key === key ? result : undefined),
    busy: result?.requestKey !== requestKey,
    pageSize,
    goTo,
    changeSize: (size: number) => {
      setPageSize(size);
      goTo(1);
    },
    refresh: () => setAttempt((n) => n + 1),
  };
}

export function ReferenceTable({
  query,
  columns,
  children,
}: {
  query: ReturnType<typeof useReferencePage>;
  columns: string[];
  children: ReactNode;
}) {
  const pagination = query.data?.pagination;
  const [jump, setJump] = useState("");
  if (!pagination) return null;
  const { page, page_size, total_count, total_pages } = pagination;
  const navigate = (next: number) => {
    setJump("");
    query.goTo(next);
  };
  const first = (page - 1) * page_size + 1;
  const last = Math.min(page * page_size, total_count);
  const before = query.busy || page <= 1;
  const after = query.busy || page >= total_pages;
  return (
    <div className="binding-list-panel reference-table-panel" aria-busy={query.busy}>
      <div className="binding-list-caption" role="status">
        {total_count} 条引用{total_count > 0 && ` · 当前 ${first}–${last} 条`}
      </div>
      {total_count > 0 && (
        <table className="reference-table" role="table" aria-label="引用结果">
          <colgroup>
            {columns.map((column) => <col key={column} />)}
          </colgroup>
          <thead role="rowgroup">
            <tr role="row">{columns.map((column) => <th key={column} scope="col">{column}</th>)}</tr>
          </thead>
          <tbody role="rowgroup">{children}</tbody>
        </table>
      )}
      <nav className="binding-pagination reference-pagination" aria-label="引用分页">
        <span>第 {total_pages ? page : 0} / {total_pages} 页</span>
        <select
          aria-label="每页引用条数"
          value={query.pageSize}
          disabled={query.busy}
          onChange={(event) => {
            setJump("");
            query.changeSize(Number(event.target.value));
          }}
        >
          {[10, 20, 50].map((size) => <option key={size} value={size}>每页 {size} 条</option>)}
        </select>
        <div className="binding-pagination-controls">
          <button type="button" disabled={before} onClick={() => navigate(1)}>首页</button>
          <button type="button" disabled={before} onClick={() => navigate(page - 1)}>上一页</button>
          <button type="button" disabled={after} onClick={() => navigate(page + 1)}>下一页</button>
          <button type="button" disabled={after} onClick={() => navigate(total_pages)}>末页</button>
        </div>
        <form
          className="batch-result-jump"
          onSubmit={(event) => {
            event.preventDefault();
            const next = Number(jump);
            if (!query.busy && Number.isInteger(next) && next >= 1 && next <= total_pages)
              navigate(next);
          }}
        >
          <label>
            跳至
            <input
              aria-label="跳转引用页"
              type="number"
              min={1}
              max={Math.max(1, total_pages)}
              value={jump}
              placeholder={total_pages > 0 ? `1–${total_pages}` : undefined}
              disabled={query.busy || total_pages < 2}
              onChange={(event) => setJump(event.target.value)}
            />
            页
          </label>
          <button disabled={query.busy || !jump || total_pages < 2}>跳转</button>
        </form>
      </nav>
    </div>
  );
}

export function ReferenceStatus({ item }: { item: DocumentReference }) {
  const current = item.resolution_status === "resolved" && !item.excluded;
  return (
    <span className="reference-status" data-resolved={current}>
      {item.excluded ? "已排除" : current && item.content_status === "changed" ? "内容已变化" : referenceStatus[item.resolution_status]}
    </span>
  );
}

export function ReferenceIndexNotice({ page }: { page: ReferencePage }) {
  if (page.index_state === "ready") return null;
  return (
    <p className="reference-warning" role="status">
      {indexStatus[page.index_state]}
      {page.reason && ` · ${page.reason}`}
    </p>
  );
}


const compactQuery = "(max-width: 1279px)";
const compact = () => window.matchMedia(compactQuery).matches;
function observeCompact(change: () => void) {
  const media = window.matchMedia(compactQuery);
  media.addEventListener("change", change);
  return () => media.removeEventListener("change", change);
}

export function DocumentReferences({
  context,
  document,
  section,
  drawer,
  onClose,
  onPreview,
  onCheck,
  onCopy,
  onOpenGraph,
}: {
  context: ReferenceContext;
  document: ReferenceDocumentDetail;
  section: string;
  drawer: boolean;
  onClose?: () => void;
  onPreview: OpenReference;
  onCheck?: (item: DocumentReference) => void;
  onCopy?: (section: string) => void;
  onOpenGraph?: () => void;
}) {
  const [direction, setDirection] = useState<ReferenceDirection>("outgoing");
  const [wholeDocument, setWholeDocument] = useState(false);
  const narrow = useSyncExternalStore(observeCompact, compact);
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!drawer || narrow) return;
    const active = window.document.activeElement;
    panel.current?.focus({ preventScroll: true });
    return () => {
      if (active instanceof HTMLElement && active.isConnected)
        active.focus({ preventScroll: true });
    };
  }, [drawer, narrow]);
  const selected =
    !wholeDocument &&
    document.sections.find((item) => item.revision_id === section);
  const query = useReferencePage(context, "query", {
    document_id: document.id,
    revision_id: document.revision_id,
    ...(selected && { section_revision_ids: [selected.revision_id] }),
    direction,
  });
  const content = (
    <>
      <div className="reference-scope-row">
        <p className="reference-scope">{drawer ? `${context.label} · ${document.name}` : document.name}</p>
        {onOpenGraph && <button type="button" className="reference-graph-action" onClick={onOpenGraph}>
          <GitFork size={15} aria-hidden="true" /> 局部引用图
        </button>}
      </div>
      {selected && (
        <p className="reference-muted">
          {chapterPath(document.sections, selected.revision_id)}
        </p>
      )}
      <div className="reference-panel-controls">
        <div className="reference-segment" aria-label="引用方向" role="group">
          <button
            type="button"
            aria-pressed={direction === "outgoing"}
            onClick={() => setDirection("outgoing")}
          >
            引用
          </button>
          <button
            type="button"
            aria-pressed={direction === "incoming"}
            onClick={() => setDirection("incoming")}
          >
            被引用
          </button>
        </div>
        {section && (
          <select
            aria-label="引用范围"
            value={wholeDocument ? "document" : "section"}
            onChange={(e) => setWholeDocument(e.target.value === "document")}
          >
            <option value="section">当前章节</option>
            <option value="document">整篇文档</option>
          </select>
        )}
      </div>
      {query.busy && <p role="status">正在读取引用…</p>}
      {query.error && (
        <p role="alert">
          {query.error}{" "}
          <button type="button" onClick={query.refresh}>
            重试
          </button>
        </p>
      )}
      {query.data && (
        <>
          <ReferenceIndexNotice page={query.data} />
          <ReferenceTable query={query} columns={["引用 / 来源", "状态", "操作"]}>
            {query.data.items.map((item) => {
              const target = referenceLocation(item, direction);
              const problem = item.resolution_status !== "resolved" || item.content_status === "changed" || item.excluded;
              return (
                <tr key={item.reference_id} role="row">
                  <td role="cell">
                    <button type="button" className="reference-item-title" onClick={() => onPreview(target, item)}>
                      <strong>{target?.document_title || item.link_text || "查看引用"}</strong>
                      {target && displayPath(target) && <span>{displayPath(target)}</span>}
                    </button>
                    {item.excerpt && <p className="reference-row-excerpt">{item.excerpt}</p>}
                    {referencePosition(item) && <small className="reference-muted">{referencePosition(item)}</small>}
                  </td>
                  <td role="cell"><ReferenceStatus item={item} /></td>
                  <td role="cell">
                    {onCheck && problem ? (
                      <button type="button" onClick={() => onCheck(item)}>查看问题</button>
                    ) : (
                      <button type="button" onClick={() => onPreview(target, item)}>预览</button>
                    )}
                  </td>
                </tr>
              );
            })}
          </ReferenceTable>
          {query.data.index_state === "ready" && !query.data.items.length && (
            <p role="status">
              {selected ? "本章节" : "本文档"}
              {direction === "outgoing"
                ? "还没有显式引用。"
                : "还没有被显式引用。"}
            </p>
          )}
          {query.data.index_state !== "ready" && (
            <button type="button" onClick={query.refresh}>
              刷新状态
            </button>
          )}
        </>
      )}
      {onCopy &&
        (selected ? selected.reference_href : document.reference_href) && (
          <button
            type="button"
            onClick={() => onCopy(selected ? selected.revision_id : "")}
          >
            {selected ? "复制章节引用" : "复制文档引用"}
          </button>
        )}
    </>
  );
  if (drawer && narrow && onClose)
    return (
      <ReferenceDialog
        title="文档引用"
        className="reference-mobile-drawer"
        onClose={onClose}
      >
        {content}
      </ReferenceDialog>
    );
  return (
    <aside
      ref={panel}
      tabIndex={drawer ? -1 : undefined}
      className={drawer ? "reference-sidebar" : "reference-document-list"}
      aria-label="文档引用"
      onKeyDown={(event) => {
        if (event.key === "Escape" && onClose) {
          event.stopPropagation();
          onClose();
        }
      }}
    >
      {drawer && <header className="reference-heading">
        <h2>文档引用</h2>
        {onClose && (
          <button
            type="button"
            className="reference-close"
            aria-label="关闭文档引用"
            onClick={onClose}
          >
            <X size={18} />
          </button>
        )}
      </header>}
      {content}
    </aside>
  );
}
