import { useEffect, useRef, useState, useSyncExternalStore } from "react";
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
  const [page, setPage] = useState(0);
  const [cursor, setCursor] = useState<{ key: string; value: string }>();
  const [result, setResult] = useState<{
    key: string;
    page: number;
    time: string;
    data?: ReferencePage;
    error?: string;
  }>();
  const load = useRef(context);
  load.current = context;
  const active = useRef<AbortController | undefined>(undefined);
  useEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    const criteria = JSON.parse(filterKey);
    const time = new Date().toISOString();
    void referenceQuery(
      load.current,
      kind,
      {
        ...criteria,
        ...(cursor?.key === key ? { cursor: cursor.value } : {}),
      },
      controller.signal,
    ).then(
      (data) => {
        if (controller.signal.aborted) return;
        if (
          data.scope?.selection_version != null &&
          data.scope.selection_version !== load.current.version
        )
          setResult({
            key,
            page,
            time,
            error: "草稿已更新，请刷新工作区后重新检查。",
          });
        else setResult({ key, page, time, data });
      },
      (error) => {
        if (!controller.signal.aborted)
          setResult({ key, page, time, error: errorMessage(error) });
      },
    );
    return () => controller.abort();
  }, [key, page, cursor, kind, filterKey]);
  const current =
    result?.key === key && result.page === page ? result : undefined;
  const refresh = () => {
    active.current?.abort();
    setCursor(undefined);
    setPage((n) => n + 1);
  };
  return {
    ...current,
    busy: !current,
    refresh,
    firstPage: cursor?.key === key ? refresh : undefined,
    nextPage: current?.data?.next_cursor
      ? () => {
          active.current?.abort();
          setCursor({ key, value: current.data!.next_cursor! });
          setPage((n) => n + 1);
        }
      : undefined,
  };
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

export function ReferenceList({
  items,
  direction,
  onPreview,
  onCheck,
}: {
  items: DocumentReference[];
  direction: ReferenceDirection;
  onPreview: OpenReference;
  onCheck?: (item: DocumentReference) => void;
}) {
  return (
    <ul className="reference-list">
      {items.map((item) => {
        const target = referenceLocation(item, direction);
        const problem =
          item.resolution_status !== "resolved" ||
          item.content_status === "changed" ||
          item.excluded;
        return (
          <li key={item.reference_id}>
            <button
              type="button"
              className="reference-item-title"
              onClick={() => onPreview(target, item)}
            >
              <strong>
                {target?.document_title ||
                  item.link_text ||
                  (item.raw_href ? "查看正文中的引用" : "查看引用")}
              </strong>
              {target && displayPath(target) && (
                <span>{displayPath(target)}</span>
              )}
            </button>
            {problem && (
              <small className="reference-warning">
                {item.excluded
                  ? "已排除"
                  : item.resolution_status === "resolved"
                    ? "可定位 · 内容已变化"
                    : referenceStatus[item.resolution_status]}
              </small>
            )}
            {item.excerpt && <p>{item.excerpt}</p>}
            {referencePosition(item) && (
              <small className="reference-muted">
                原文 · {referencePosition(item)}
              </small>
            )}
            {onCheck && problem && (
              <button
                type="button"
                className="reference-text-button"
                onClick={() => onCheck(item)}
              >
                查看问题
              </button>
            )}
          </li>
        );
      })}
    </ul>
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
        <p className="reference-scope">{context.label} · {document.name}</p>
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
          <ReferenceList
            items={query.data.items}
            direction={direction}
            onPreview={onPreview}
            onCheck={onCheck}
          />
          {query.data.index_state === "ready" && !query.data.items.length && (
            <p role="status">
              {selected ? "本章节" : "本文档"}
              {direction === "outgoing"
                ? "还没有显式引用。"
                : "还没有被显式引用。"}
            </p>
          )}
          {query.data.truncated && !query.data.next_cursor && (
            <p className="reference-muted">部分结果因本次读取上限未显示。</p>
          )}
          {query.data.index_state !== "ready" && (
            <button type="button" onClick={query.refresh}>
              刷新状态
            </button>
          )}
          <div className="reference-actions">
            {query.firstPage && (
              <button type="button" onClick={query.firstPage}>
                返回首页
              </button>
            )}
            {query.nextPage && (
              <button type="button" onClick={query.nextPage}>
                下一页
              </button>
            )}
          </div>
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
      <header className="reference-heading">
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
      </header>
      {content}
    </aside>
  );
}
