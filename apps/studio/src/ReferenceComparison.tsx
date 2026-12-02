import { useEffect, useMemo, useState } from "react";
import { createTwoFilesPatch } from "diff";
import { api, mutation } from "../../web/src/api";
import {
  errorMessage,
  type DocumentReference,
  type ReferenceContext,
} from "./referenceModel";

export function ReferenceMarkdownDiff({
  before,
  after,
  beforeLabel,
  afterLabel,
}: {
  before: string;
  after: string;
  beforeLabel: string;
  afterLabel: string;
}) {
  const patch = useMemo(
    () =>
      createTwoFilesPatch(
        beforeLabel,
        afterLabel,
        before,
        after,
        undefined,
        undefined,
        { timeout: 120 },
      ),
    [before, after, beforeLabel, afterLabel],
  );
  if (before === after) return <p role="status">本次可比较的正文一致。</p>;
  if (!patch)
    return <p role="status">正文变化较多，差异无法在本次预览中显示。</p>;
  return (
    <>
      <pre className="reference-source-diff">{patch.slice(0, 16000)}</pre>
      {patch.length > 16000 && (
        <p className="reference-muted">仅显示部分差异。</p>
      )}
    </>
  );
}

type ComparedRevision = {
  revision_id: string;
  content: string;
  content_sha256: string;
};
type ComparedReference = {
  scope?: { selection_version?: number };
  reference_id: string;
  before?: ComparedRevision | null;
  after?: ComparedRevision | null;
  truncated?: boolean;
};

export function ReferenceComparison({
  context,
  item,
}: {
  context: ReferenceContext;
  item: DocumentReference;
}) {
  const [open, setOpen] = useState(false);
  const [request, setRequest] = useState(0);
  const [result, setResult] = useState<{
    request: number;
    data?: ComparedReference;
    error?: string;
  }>();
  const enabled =
    item.content_status === "changed" && item.resolution_status === "resolved";
  useEffect(() => {
    if (!open || !enabled || !item.source_document_id || !request) return;
    const controller = new AbortController();
    void api<ComparedReference>(
      `/api/v4/projects/${context.project}/document-references/comparison`,
      {
        ...mutation("POST", {
          ...context.scope,
          document_id: item.source_document_id,
          revision_id: item.source_document_revision_id,
          reference_id: item.reference_id,
        }),
        signal: controller.signal,
      },
    ).then(
      (data) => {
        if (controller.signal.aborted) return;
        if (
          data.reference_id !== item.reference_id ||
          (data.scope?.selection_version != null &&
            data.scope.selection_version !== context.version)
        ) {
          setResult({
            request,
            error: "草稿已更新，请重新打开当前引用进行比较。",
          });
          return;
        }
        setResult({ request, data });
      },
      (error) => {
        if (!controller.signal.aborted)
          setResult({ request, error: errorMessage(error) });
      },
    );
    return () => controller.abort();
  }, [
    open,
    enabled,
    item.source_document_id,
    item.source_document_revision_id,
    item.reference_id,
    request,
    context,
  ]);
  if (!enabled || !item.source_document_id) return null;
  const current = result?.request === request ? result : undefined;
  const data = current?.data;
  return (
    <section className="reference-excerpt" aria-label="目标原文对比">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => {
          if (!open) setRequest((value) => value + 1);
          setOpen(!open);
        }}
      >
        {open ? "收起原文对比" : "对比目标原文"}
      </button>
      {open && (
        <>
          {!current && <p role="status">正在读取对应的目标修订…</p>}
          {current?.error && (
            <p role="alert">
              {current.error}{" "}
              <button
                type="button"
                onClick={() => setRequest((value) => value + 1)}
              >
                重试对比
              </button>
            </p>
          )}
          {data && !data.before && (
            <p role="status">上次记录的目标正文目前无法读取。</p>
          )}
          {data?.before && data.after && (
            <ReferenceMarkdownDiff
              before={data.before.content}
              after={data.after.content}
              beforeLabel="上次记录的目标正文"
              afterLabel="当前目标正文"
            />
          )}
          {data?.after && !data.before && (
            <>
              <h3>当前目标正文</h3>
              <pre className="reference-source-diff">{data.after.content}</pre>
            </>
          )}
          {data?.truncated && (
            <p className="reference-muted">本次比较仅显示部分正文。</p>
          )}
        </>
      )}
    </section>
  );
}
