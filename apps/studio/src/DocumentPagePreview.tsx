import { useEffect, useRef } from "react";
import { X } from "lucide-react";
import {
  findMarkdownAnchor,
  RichMarkdown,
  type MarkdownSection,
} from "./RichMarkdown";
import "./DocumentPagePreview.css";

export function scrollPreviewTo(body: HTMLElement, target: HTMLElement) {
  body.scrollTo({
    top:
      body.scrollTop +
      target.getBoundingClientRect().top -
      body.getBoundingClientRect().top -
      12,
    behavior: "instant",
  });
}

export function DocumentPagePreview({
  title,
  dialogLabel = "文档预览",
  documentId,
  revision,
  content,
  sections,
  section,
  fragment,
  error,
  notice,
  onClose,
  onOpen,
}: {
  title: string;
  dialogLabel?: string;
  documentId: string;
  revision: string;
  content?: string;
  sections?: MarkdownSection[];
  section?: string;
  fragment: string;
  error?: string;
  notice?: string;
  onClose: () => void;
  onOpen?: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const body = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const opener = document.activeElement;
    if (dialog.current && !dialog.current.open) dialog.current.showModal();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected)
        opener.focus({ preventScroll: true });
    };
  }, []);
  useEffect(() => {
    const container = body.current;
    if (!container || content === undefined) return;
    container.scrollTo({ top: 0, behavior: "instant" });
    if (!section && !fragment) return;

    function locate() {
      if (!container) return;
      const target = section
        ? container.querySelector<HTMLElement>(
            "#" + CSS.escape("section-" + section),
          )
        : findMarkdownAnchor(container, fragment);
      if (!target) return;
      observer.disconnect();
      cancelAnimationFrame(frame);
      scrollPreviewTo(container, target);
    }
    // The lazy Markdown renderer can mount after the dialog and its first frame.
    const observer = new MutationObserver(locate);
    observer.observe(container, { childList: true, subtree: true });
    const frame = requestAnimationFrame(locate);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [revision, content, section, fragment]);
  return (
    <dialog
      ref={dialog}
      className="chat-source-preview document-full-preview"
      aria-label={dialogLabel}
      onClose={onClose}
    >
      <header>
        <strong>{title}</strong>
        <button
          type="button"
          aria-label="关闭文档预览"
          onClick={() => dialog.current?.close()}
        >
          <X size={18} />
        </button>
      </header>
      <div
        ref={body}
        className="chat-source-preview-body"
        tabIndex={0}
        aria-label="文档预览正文"
      >
        {error && <p role="alert">{error}</p>}
        {!error && content === undefined && (
          <p role="status">正在读取文档预览…</p>
        )}
        {content !== undefined && (
          <RichMarkdown
            documentId={documentId}
            revisionId={revision}
            sections={sections}
            selectedSection={section}
            omitInitialTitle={title}
          >
            {content}
          </RichMarkdown>
        )}
      </div>
      <footer>
        {notice && <small>{notice}</small>}
        <button type="button" onClick={() => dialog.current?.close()}>
          返回当前阅读
        </button>
        {onOpen && (
          <button type="button" onClick={onOpen}>
            打开文档原文
          </button>
        )}
      </footer>
    </dialog>
  );
}
