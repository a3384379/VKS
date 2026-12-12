import {
  lazy,
  Suspense,
  useEffect,
  useId,
  useRef,
  useState,
  useContext,
  type ReactNode,
} from "react";
import { RenderBoundary } from "../../../packages/markdown-runtime/src/RenderBoundary";
import { X } from "lucide-react";
import { MarkdownReadingContext, RichMarkdown } from "./RichMarkdown";
import {
  chapterPath,
  errorMessage,
  referencePosition,
  referenceStatus,
  type DocumentReference,
  type LoadReferenceDocument,
  type ReferenceContext,
  type ReferenceDocumentDetail,
  type ReferenceLocation,
} from "./referenceModel";

const ReferenceComparison = lazy(() =>
  import("./ReferenceComparison").then(({ ReferenceComparison }) => ({ default: ReferenceComparison })),
);

export function ReferenceDialog({
  title,
  onClose,
  className = "",
  children,
}: {
  title: string;
  onClose: () => void;
  className?: string;
  children: ReactNode;
}) {
  const label = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const active = document.activeElement;
    const node = dialog.current!;
    node.showModal();
    (node.querySelector<HTMLElement>("[data-initial-focus]") ?? close.current)?.focus();
    return () => {
      node.close();
      if (active instanceof HTMLElement && active.isConnected)
        active.focus({ preventScroll: true });
    };
  }, []);
  return (
    <dialog
      ref={dialog}
      className={`reference-dialog ${className}`}
      aria-labelledby={label}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClick={(e) => {
        if (e.currentTarget === e.target) onClose();
      }}
    >
      <div className="reference-dialog-interior">
        <header className="reference-heading">
          <h2 id={label}>{title}</h2>
          <button
            ref={close}
            type="button"
            className="reference-close"
            aria-label="关闭"
            onClick={onClose}
          >
            <X size={18} />
          </button>
        </header>
        {children}
      </div>
    </dialog>
  );
}

export function useReferenceDocument(
  revision: string | undefined,
  load: LoadReferenceDocument,
  retry = 0,
) {
  const loader = useRef(load);
  loader.current = load;
  const [state, setState] = useState<{
    revision: string;
    retry: number;
    document?: ReferenceDocumentDetail;
    error?: string;
  }>();
  useEffect(() => {
    if (!revision) return;
    const scoped = new AbortController();
    void loader.current(revision, scoped.signal).then(
      (document) => {
        if (!scoped.signal.aborted) setState({ revision, retry, document });
      },
      (error) => {
        if (!scoped.signal.aborted)
          setState({ revision, retry, error: errorMessage(error) });
      },
    );
    return () => scoped.abort();
  }, [revision, retry]);
  return state?.revision === revision && state?.retry === retry
    ? state
    : undefined;
}

export function ReferenceExcerpt({ item }: { item: DocumentReference }) {
  return (
    <div className="reference-excerpt">
      <span>
        {item.source_document_title || "来源文档"}
        {item.source_section_title && ` / ${item.source_section_title}`}
        {referencePosition(item) && ` · ${referencePosition(item)}`}
      </span>
      {item.excerpt && <blockquote>{item.excerpt}</blockquote>}
      <code>{item.raw_href}</code>
    </div>
  );
}

export function ReferenceBody({
  document,
  location,
}: {
  document: ReferenceDocumentDetail;
  location: ReferenceLocation;
}) {
  const reading = useContext(MarkdownReadingContext);
  const section = document.sections.find(
    (item) => item.revision_id === location.section_revision_id,
  );
  if (location.section_revision_id && !section)
    return <p role="alert">当前版本中无法读取指定章节。</p>;
  return (
    <MarkdownReadingContext.Provider
      value={{ ...reading, onDocument: undefined, onSection: undefined }}
    >
      <div className="reference-preview-body">
        <strong>{document.name}</strong>
        {section && (
          <p className="reference-muted">
            {chapterPath(document.sections, section.revision_id)}
          </p>
        )}
        {section ? (
          <RichMarkdown
            documentId={document.id}
            revisionId={document.revision_id}
            omitInitialTitle={section.name}
          >
            {section.content}
          </RichMarkdown>
        ) : (
          <>
            {document.sections[0] && (
              <RichMarkdown
                documentId={document.id}
                revisionId={document.revision_id}
                omitInitialTitle={document.sections[0].name}
              >
                {document.sections[0].content.slice(0, 900)}
              </RichMarkdown>
            )}
            <ul aria-label="文档目录">
              {document.sections
                .filter((item) => item.heading_level)
                .slice(0, 12)
                .map((item) => (
                  <li key={item.revision_id}>{item.name}</li>
                ))}
            </ul>
          </>
        )}
      </div>
    </MarkdownReadingContext.Provider>
  );
}

export function ReferencePreview({
  location,
  item,
  pending,
  error,
  context,
  load,
  onOpen,
  onCheck,
  onClose,
}: {
  location?: ReferenceLocation;
  item?: DocumentReference;
  pending?: boolean;
  error?: string;
  context: ReferenceContext;
  load: LoadReferenceDocument;
  onOpen: (location: ReferenceLocation) => void;
  onCheck: (item: DocumentReference) => void;
  onClose: () => void;
}) {
  const [retry, setRetry] = useState(0);
  const read = useReferenceDocument(
    location?.document_revision_id,
    load,
    retry,
  );
  const readable =
    read?.document &&
    (!location?.section_revision_id ||
      read.document.sections.some(
        (item) => item.revision_id === location.section_revision_id,
      ));
  return (
    <ReferenceDialog title="引用预览" onClose={onClose}>
      <p className="reference-scope">{context.label}</p>
      {pending && <p role="status">正在查找准确引用…</p>}
      {error && <p role="alert">{error}</p>}
      {item?.excluded && (
        <p role="status">已排除 · 此引用已从当前版本的引用结果中排除。</p>
      )}
      {!item?.excluded && item?.content_status === "changed" && (
        <p className="reference-warning" role="status">
          目标内容已变化，引用含义待复核。
        </p>
      )}
      {location ? (
        <>
          {!read && <p role="status">正在读取原文…</p>}
          {read?.error && (
            <p role="alert">
              {read.error}{" "}
              <button type="button" onClick={() => setRetry((n) => n + 1)}>
                重试读取
              </button>
            </p>
          )}
          {read?.document && (
            <ReferenceBody document={read.document} location={location} />
          )}
        </>
      ) : (
        item && (
          <>
            <p role="status">
              {referenceStatus[item.resolution_status]}
              {item.resolution_status === "ambiguous" &&
              !!item.candidates?.length
                ? ` · ${item.candidates.length} 个可见候选`
                : ""}
            </p>
            <ReferenceExcerpt item={item} />
          </>
        )
      )}
      {item && !item.excluded && item.content_status === "changed" &&
        item.resolution_status === "resolved" && !!item.source_document_id && (
          <RenderBoundary fallback={<p role="alert">无法加载原文对比，请刷新后重试。</p>}>
            <Suspense fallback={<p role="status">正在载入原文对比…</p>}>
              <ReferenceComparison context={context} item={item} />
            </Suspense>
          </RenderBoundary>
        )}
      <div className="reference-actions">
        {location && readable && (
          <button
            className="primary"
            type="button"
            onClick={() => onOpen(location)}
          >
            {location.section_revision_id ? "打开原文章节" : "打开原文文档"}
          </button>
        )}
        {item && (!location || item.content_status === "changed") && (
          <button type="button" onClick={() => onCheck(item)}>
            查看引用检查
          </button>
        )}
      </div>
    </ReferenceDialog>
  );
}
