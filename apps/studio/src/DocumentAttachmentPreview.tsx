import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { apiResponse, ApiError } from "../../web/src/api";
import type { MarkdownAttachmentLink } from "./RichMarkdown";
import { FileDownloadLink } from "./FileDownloadLink";
import { scrollPreviewTo } from "./DocumentPagePreview";

const textFile =
  /\.(?:xml|sql|java|kt|js|jsx|ts|tsx|py|json|ya?ml|md|txt|log|properties|ini|sh)$/i;
const maxPreviewBytes = 1024 * 1024;

async function readTextPreview(response: Response) {
  const stream = response.body?.getReader();
  if (!stream) return "";
  const decoder = new TextDecoder();
  let size = 0;
  let text = "";
  try {
    while (true) {
      const { done, value } = await stream.read();
      if (done) return text + decoder.decode();
      size += value.byteLength;
      if (size > maxPreviewBytes) {
        await stream.cancel();
        return undefined;
      }
      text += decoder.decode(value, { stream: true });
    }
  } finally {
    stream.releaseLock();
  }
}

function lineOffsets(content: string, startLine: number, endLine: number) {
  if (!startLine) return undefined;
  let start = 0;
  for (let line = 1; line < startLine; line++) {
    const next = content.indexOf("\n", start);
    if (next < 0) return undefined;
    start = next + 1;
  }
  let end = content.indexOf("\n", start);
  for (let line = startLine; line < endLine && end >= 0; line++) {
    end = content.indexOf("\n", end + 1);
  }
  return { start, end: end < 0 ? content.length : end };
}

export function DocumentAttachmentPreview({
  link,
  onClose,
}: {
  link: MarkdownAttachmentLink;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const target = useRef<HTMLElement>(null);
  const [result, setResult] = useState<{
    available: boolean;
    message?: string;
    content?: string;
    lines?: { start: number; end: number };
  }>();
  const address = new URL(link.source, "https://document.invalid/");
  const name = decodeURIComponent(address.pathname.split("/").at(-1) || "附件");
  const path = decodeURIComponent(link.source.split(/[?#]/, 1)[0]);
  const match = /^#L([0-9]+)(?:-L?([0-9]+))?$/i.exec(address.hash);
  const line = Number(match?.[1] || 0);
  const endLine = Math.max(line, Number(match?.[2] || line));
  useEffect(() => {
    if (dialog.current && !dialog.current.open) dialog.current.showModal();
    const controller = new AbortController();
    void apiResponse(link.url, { signal: controller.signal, redirect: "error" })
      .then(async (response) => {
        if (!textFile.test(name)) {
          await response.body?.cancel();
          return { available: true, message: "此文件格式可下载查看。" };
        }
        if (Number(response.headers.get("Content-Length")) > maxPreviewBytes) {
          await response.body?.cancel();
          return {
            available: true,
            message: "文件大于 1 MB，可下载查看全文。",
          };
        }
        const file = await readTextPreview(response);
        if (file === undefined)
          return {
            available: true,
            message: "文件大于 1 MB，可下载查看全文。",
          };
        const content = file.replace(/\r\n?/g, "\n");
        const lines = lineOffsets(content, line, endLine);
        return {
          available: true,
          message: line && !lines ? "文件中没有链接指定的行。" : undefined,
          content,
          lines,
        };
      })
      .then((value) => {
        if (!controller.signal.aborted) setResult(value);
      })
      .catch((error) => {
        if (!controller.signal.aborted)
          setResult({
            available: false,
            message:
              error instanceof ApiError &&
              [400, 403, 404].includes(error.status)
                ? "当前资料中未找到可读取的文件。"
                : "暂时无法读取该附件，请稍后重试。",
          });
      });
    return () => controller.abort();
  }, [link.url, line, endLine, name]);
  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      if (body.current && target.current)
        scrollPreviewTo(body.current, target.current);
    });
    return () => cancelAnimationFrame(frame);
  }, [result]);
  return (
    <dialog
      ref={dialog}
      className={`chat-source-preview${result?.content !== undefined ? " document-full-preview" : ""}`}
      aria-label="附件预览"
      onClose={onClose}
    >
      <header>
        <small>
          {name}
          {line > 0 &&
            (endLine > line
              ? ` · 第 ${line}–${endLine} 行`
              : ` · 第 ${line} 行`)}
        </small>
        <button
          type="button"
          aria-label="关闭附件预览"
          onClick={() => dialog.current?.close()}
        >
          <X size={18} />
        </button>
      </header>
      <div
        ref={body}
        className="chat-source-preview-body"
        tabIndex={0}
        aria-label="附件预览正文"
      >
        {result?.message && <p role="status">{result.message}</p>}
        {result && result.content === undefined && (
          <p className="document-attachment-path">
            <code>{path}</code>
          </p>
        )}
        {!result && <p role="status">正在读取附件…</p>}
        {result?.content !== undefined && (
          <pre className="attachment-file-content">
            <code>
              {result.lines ? (
                <>
                  {result.content.slice(0, result.lines.start)}
                  <mark ref={target} className="attachment-target-lines">
                    {result.content.slice(
                      result.lines.start,
                      result.lines.end,
                    ) || " "}
                  </mark>
                  {result.content.slice(result.lines.end)}
                </>
              ) : (
                result.content
              )}
            </code>
          </pre>
        )}
      </div>
      <footer>
        <button type="button" onClick={() => dialog.current?.close()}>
          返回文档
        </button>
        {result?.available && (
          <FileDownloadLink href={link.url} filename={name}>下载附件</FileDownloadLink>
        )}
      </footer>
    </dialog>
  );
}
