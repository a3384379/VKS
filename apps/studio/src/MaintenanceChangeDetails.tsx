import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiError, api, mutation } from "../../web/src/api";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import { EvidenceExcerpt } from "./SourceExcerpt";
import "./document-change-sets.css";

type DocumentChoice = { id: string; revision_id: string; name: string; path?: string };
type DocumentHead = { markdown: string };
type Mode = "dependency_groups" | "atomic";
type Status = "applied" | "conflict" | "failed" | "cancelled" | "no_op";
type Receipt = {
  group_id: string;
  status: Status;
  new_revision_ids: string[];
  selection_version: number | null;
  error_code: string | null;
  conflict_document_id?: string | null;
  current_revision_id?: string | null;
};
type Result = {
  change_set_id: string;
  state: "prepared" | "applying" | "applied" | "partially_applied" | "conflict" | "failed" | "cancelled";
  base_selection_version: number;
  current_selection_version: number;
  receipts: Receipt[];
  acknowledged_references: string[];
};
type Plan = Result & {
  plan_fingerprint: string;
  mode: Mode;
  reverts_change_set_id: string | null;
  reference_operations: {
    reference_id: string;
    source_document_id: string;
    expected_target_after: { document_id: string; content_sha256: string; composite_content_fingerprint: string };
  }[];
  reference_total: number;
  next_reference_offset: number | null;
  writes: { document_id: string; markdown: string | null }[];
  diffs: { cited_sources?: (Target & {quote: string; source_scope: KnowledgeScope})[]; document_id: string; title: string; before_markdown: string; content_paged?: boolean }[];
  dependency_groups: { group_id: string; document_ids: string[] }[];
  write_offset: number;
  write_total: number;
  next_write_offset: number | null;
};
type BodyPage = { content: string; next_offset: number | null };
type RestoreConflict = {
  document_id: string;
  current_revision_id: string | null;
  restore_revision_id: string;
};

type Props = {
  project: string;
  selectionVersion: number;
  documents: DocumentChoice[];
  initialChangeSetId: string;
  onBack: () => void;
  onOpenSource?: (target: Target, scope: KnowledgeScope) => void;
  onApplied?: () => void | Promise<void>;
};

const labels: Record<Status, string> = {
  applied: "已提交",
  conflict: "有冲突",
  failed: "失败",
  cancelled: "已取消",
  no_op: "无变化",
};
const planStates: Record<Result["state"], string> = {
  ...labels, prepared: "待提交", applying: "提交中", partially_applied: "部分已提交",
};

function request(method: string, body: unknown, key: string, signal: AbortSignal): RequestInit {
  return { ...mutation(method, body), headers: { "Idempotency-Key": key }, signal };
}

function retainedLines(before: string, after: string) {
  const left = before.split(/\r\n?|\n/);
  const right = after.split(/\r\n?|\n/);
  let start = 0;
  while (start < Math.min(left.length, right.length) && left[start] === right[start]) start++;
  let leftEnd = left.length;
  let rightEnd = right.length;
  while (leftEnd > start && rightEnd > start && left[leftEnd - 1] === right[rightEnd - 1]) {
    leftEnd--;
    rightEnd--;
  }
  const range = (lines: string[], end: number) => {
    const lineStart = Math.max(0, start - 2);
    const lineEnd = Math.min(end + 2, lineStart + 250, lines.length);
    return [...(lineStart ? ["…"] : []), ...lines.slice(lineStart, lineEnd), ...(lineEnd < lines.length ? ["…"] : [])].join("\n");
  };
  return [range(left, leftEnd), range(right, rightEnd)];
}

export function MaintenanceChangeDetails({ project, selectionVersion, documents, initialChangeSetId, onOpenSource, onApplied, onBack }: Props) {
  const [plan, setPlan] = useState<Plan | null>(null);
  const summary = useRef<HTMLParagraphElement>(null);
  const [page, setPage] = useState<Plan | null>(null);
  const [index, setIndex] = useState(0);
  const [fullText, setFullText] = useState(false);
  const [loadedContents, setLoadedContents] = useState<{ documentId: string; before: string; after: string } | null>(null);
  const [recovery, setRecovery] = useState<RestoreConflict[]>([]);
  const [recoveryComparison, setRecoveryComparison] = useState<{ title: string; before: string; after: string } | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);
  const cancellation = useRef<AbortController | null>(null);
  const base = `/api/v4/projects/${encodeURIComponent(project)}/knowledge/change-sets`;
  const titles = useMemo(() => new Map(documents.map((doc) => [doc.id, doc.name])), [documents]);
  const diff = page?.diffs.find((_, local) => local + page.write_offset === index);
  const write = page?.writes.find((_, local) => local + page.write_offset === index);
  const compare = useMemo(() => {
    if (!diff || !write) return null;
    const loaded = loadedContents?.documentId === diff.document_id ? loadedContents : null;
    if (diff.content_paged && !loaded) return null;
    const before = loaded?.before ?? diff.before_markdown;
    const after = loaded?.after ?? write.markdown ?? before;
    return fullText ? [before, after] : retainedLines(before, after);
  }, [diff, write, loadedContents, fullText]);

  useLayoutEffect(() => {
    summary.current?.focus();
  }, [plan?.change_set_id, plan?.state]);

  useEffect(() => () => {
    active.current?.abort();
    cancellation.current?.abort();
  }, []);

  async function perform(label: string, action: (signal: AbortSignal) => Promise<void>) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(label);
    setError("");
    try {
      await action(controller.signal);
    } catch (problem) {
      if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : "操作未完成，请重试。");
    } finally {
      if (!controller.signal.aborted) {
        setBusy("");
        active.current = null;
      }
    }
  }

  async function readHead(doc: DocumentChoice, signal: AbortSignal) {
    return api<DocumentHead>(`/api/v1/documents/${doc.id}/revisions/${doc.revision_id}`, { signal });
  }

  function showPlan(prepared: Plan) {
    setPlan(prepared);
    setPage(prepared);
    setIndex(0);
    setFullText(false);
    setLoadedContents(null);
    setRecovery([]);
    setRecoveryComparison(null);
  }

  useEffect(() => {
    const controller = new AbortController();
    setBusy("正在读取变更计划");
    api<Plan>(`${base}/${encodeURIComponent(initialChangeSetId)}`, { signal: controller.signal }).then(
      (value) => { if (!controller.signal.aborted) showPlan(value); },
      (failure: Error) => { if (!controller.signal.aborted) setError(failure.message); },
    ).finally(() => { if (!controller.signal.aborted) setBusy(""); });
    return () => controller.abort();
  }, [base, initialChangeSetId]);

  function inspect(next: number) {
    if (!plan) return;
    setFullText(false);
    if (page && next >= page.write_offset && next < page.write_offset + page.writes.length) {
      setIndex(next);
      return;
    }
    void perform("正在读取差异", async (signal) => {
      const updated = await api<Plan>(`${base}/${plan.change_set_id}?offset=${next}&limit=1`, { signal });
      setPage(updated);
      setIndex(next);
    });
  }

  function readMoreAcknowledgements() {
    if (!plan || plan.next_reference_offset == null) return;
    const params = new URLSearchParams({ offset: String(plan.write_total), reference_offset: String(plan.next_reference_offset) });
    void perform("正在读取更多引用确认", async (signal) => {
      const next = await api<Plan>(`${base}/${plan.change_set_id}?${params}`, { signal });
      setPlan((current) => current && {
        ...current,
        reference_operations: [...current.reference_operations, ...next.reference_operations],
        next_reference_offset: next.next_reference_offset,
      });
    });
  }

  function toggleContents() {
    if (!plan || !diff) return;
    if (fullText || !diff.content_paged || loadedContents?.documentId === diff.document_id) {
      setFullText(!fullText);
      return;
    }
    const path = `${base}/${plan.change_set_id}/contents/${diff.document_id}`;
    void perform("正在读取完整正文", async (signal) => {
      async function read(part: "before" | "after") {
        const fragments = [];
        let offset: number | null = 0;
        while (offset !== null) {
          const body: BodyPage = await api<BodyPage>(`${path}?part=${part}&offset=${offset}`, { signal });
          fragments.push(body.content);
          offset = body.next_offset;
        }
        return fragments.join("");
      }
      const [before, after] = await Promise.all([read("before"), read("after")]);
      setLoadedContents({ documentId: diff.document_id, before, after });
      setFullText(true);
    });
  }

  function result(next: Result) {
    setPlan((current) => current && { ...current, ...next });
  }

  function apply() {
    if (!plan) return;
    void perform("正在提交变更", async (signal) => {
      const path = `${base}/${plan.change_set_id}`;
      try {
        const updated = await api<Result>(`${path}/apply`, request("POST", {
          plan_fingerprint: plan.plan_fingerprint,
          expected_selection_version: plan.base_selection_version,
          mode: plan.mode,
        }, `apply:${plan.change_set_id}`, signal));
        result(updated);
        if (updated.receipts.some((row) => row.status === "applied")) await onApplied?.();
      } catch (problem) {
        if (problem instanceof ApiError && problem.status === 412) {
          result(await api<Plan>(path, { signal }));
          setError(problem.message);
          return;
        }
        if (signal.aborted || (problem instanceof ApiError && problem.status < 500)) throw problem;
        const receipt = await api<Plan>(path, { signal }).catch(() => null);
        if (receipt) {
          result(receipt);
          if (receipt.receipts.some((row) => row.status === "applied")) await onApplied?.();
          if (receipt.state !== "prepared" && receipt.state !== "applying") return;
        }
        setError("暂未取得完整提交回执。可以继续提交同一计划并读取已有结果。");
      }
    });
  }

  function revert() {
    if (!plan) return;
    setRecovery([]);
    setRecoveryComparison(null);
    void perform("正在生成恢复计划", async (signal) => {
      const expected = Math.max(selectionVersion, plan.current_selection_version);
      try {
        const restored = await api<Plan>(`${base}/${plan.change_set_id}/revert`, request("POST", {
          plan_fingerprint: plan.plan_fingerprint,
          expected_selection_version: expected,
        }, `restore:${plan.change_set_id}:${expected}`, signal));
        showPlan(restored);
      } catch (problem) {
        if (problem instanceof ApiError && problem.status === 412 && problem.details
          && typeof problem.details === "object" && "recovery" in problem.details
          && Array.isArray(problem.details.recovery)) {
          setRecovery(problem.details.recovery);
        }
        throw problem;
      }
    });
  }

  function compareRecovery(item: RestoreConflict) {
    if (!item.current_revision_id) return;
    const name = titles.get(item.document_id) ?? "相关文档";
    const doc = { id: item.document_id, name, revision_id: item.current_revision_id };
    void perform("正在读取恢复比较", async (signal) => {
      const [before, after] = await Promise.all([
        readHead(doc, signal),
        readHead({ ...doc, revision_id: item.restore_revision_id }, signal),
      ]);
      setRecoveryComparison({ title: name, before: before.markdown, after: after.markdown });
    });
  }

  async function cancel() {
    if (!plan || cancellation.current) return;
    const controller = new AbortController();
    cancellation.current = controller;
    setError("");
    try {
      const updated = await api<Result>(`${base}/${plan.change_set_id}/cancel`, request(
        "POST", {}, `cancel:${plan.change_set_id}`, controller.signal,
      ));
      if (!controller.signal.aborted) result(updated);
    } catch (problem) {
      if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : "取消计划未完成。");
    } finally {
      cancellation.current = null;
    }
  }

  const canApply = plan?.reverts_change_set_id === initialChangeSetId && (plan.state === "prepared" || plan.state === "applying");
  const canRevert = plan?.change_set_id === initialChangeSetId && plan.receipts.some((row) => row.status === "applied");

  return (
    <section aria-label="维护变更详情" className="document-change-workspace">
      <div className="document-change-sets">
        <header className="document-change-heading">
          <h1>维护变更详情</h1>
          <button type="button" disabled={busy === "正在提交变更"} onClick={onBack}>返回自动维护</button>
        </header>
        <p className="document-change-base" ref={summary} tabIndex={-1} role="status">
          {plan && <>{plan.reverts_change_set_id ? "恢复计划" : "维护变更"} · 版本 {plan.base_selection_version} · {planStates[plan.state]}</>}
        </p>
        {busy && <p role="status">{busy}…</p>}
        {error && <p role="alert">{error}</p>}
        {plan && (
          <div className="document-change-plan">
            {diff && <section aria-label="正文差异">
              <div className="document-change-pagination">
                <strong>{diff.title}</strong>
                <span>{index + 1} / {plan.write_total}</span>
                <button type="button" disabled={!!busy || index === 0} onClick={() => inspect(index - 1)}>上一份</button>
                <button type="button" disabled={!!busy || index + 1 >= plan.write_total} onClick={() => inspect(index + 1)}>下一份</button>
                <button type="button" disabled={!!busy} aria-pressed={fullText} onClick={toggleContents}>完整正文</button>
              </div>
              {!!diff.cited_sources?.length && <details className="source-citations" key={plan.change_set_id + diff.document_id}>
                <summary>本次修改引用的原文 · {diff.cited_sources.length}</summary>
                {diff.cited_sources.map((ref, i) => <article key={i}>
                  <strong>{i + 1}. {titles.get(ref.document_id) || "引用原文"}</strong>
                  <EvidenceExcerpt text={ref.quote} source={ref} scope={ref.source_scope}/>
                  {onOpenSource && <button type="button" onClick={() => onOpenSource(ref, ref.source_scope)}>打开原文</button>}
                </article>)}
              </details>}
              {compare ? <div className="document-change-compare">
                <section aria-label="修改前"><h3>修改前</h3><pre tabIndex={0}>{compare[0]}</pre></section>
                <section aria-label="计划正文"><h3>计划正文</h3><pre tabIndex={0}>{compare[1]}</pre></section>
              </div> : <p>此文档的完整比较按页读取。</p>}
            </section>}
            {!!recovery.length && <section aria-label="恢复冲突">
              <h3>恢复冲突</h3>
              <ul className="document-change-receipts">
                {recovery.map((item) => <li key={item.document_id}>
                  <strong>{titles.get(item.document_id) ?? "相关文档"}</strong>
                  {item.current_revision_id ? <>
                    <span>当前修订 <code title={item.current_revision_id}>{item.current_revision_id.slice(0, 8)}</code></span>
                    <button type="button" disabled={!!busy} onClick={() => compareRecovery(item)}>比较恢复目标</button>
                  </> : <span>当前修订不可读取</span>}
                </li>)}
              </ul>
              {recoveryComparison && <>
                <p>{recoveryComparison.title}</p>
                <div className="document-change-compare">
                  <section aria-label="当前正文"><h3>当前正文</h3><pre tabIndex={0}>{recoveryComparison.before}</pre></section>
                  <section aria-label="恢复目标"><h3>恢复目标</h3><pre tabIndex={0}>{recoveryComparison.after}</pre></section>
                </div>
              </>}
            </section>}
            <ul className="document-change-receipts" aria-label="提交组与回执">
              {plan.dependency_groups.map((group) => {
                const item = plan.receipts.find((row) => row.group_id === group.group_id);
                return <li key={group.group_id}>
                  <strong>{group.document_ids.map((id) => titles.get(id) ?? "批次文档").join("、")}</strong>
                  <span>{item ? labels[item.status] : "待提交"}
                    {item?.selection_version != null && ` · 版本 ${item.selection_version}`}
                    {!!item?.new_revision_ids.length && ` · ${item.new_revision_ids.length} 个新修订`}
                  </span>
                  {item?.status === "conflict" && <small>
                    {item.conflict_document_id ? titles.get(item.conflict_document_id) || "相关文档" : "相关文档或依据"}已变化
                    {item.current_revision_id && <> · 当前修订 <code title={item.current_revision_id}>{item.current_revision_id.slice(0, 8)}</code></>}
                    。请重新读取后再生成计划。
                  </small>}
                </li>;
              })}
            </ul>
            {!!plan.reference_total && <section aria-label="引用确认计划">
              <h3>引用确认计划（{plan.reference_total} 条）</h3>
              <ul className="document-change-receipts">
                {plan.reference_operations.map((operation) => <li key={operation.reference_id}>
                  <span>{titles.get(operation.source_document_id) ?? "来源文档"} → {titles.get(operation.expected_target_after.document_id) ?? "目标文档"}</span>
                  <span>最终指纹 <code title={operation.expected_target_after.composite_content_fingerprint}>
                    {operation.expected_target_after.composite_content_fingerprint.slice(0, 12)}
                  </code></span>
                </li>)}
              </ul>
              {plan.next_reference_offset !== null && <button type="button" disabled={!!busy} onClick={readMoreAcknowledgements}>
                加载更多确认
              </button>}
            </section>}
            {!!plan.acknowledged_references.length && <p>已确认 {plan.acknowledged_references.length} 条准确引用</p>}
            <div className="document-change-actions">
              {canApply && <>
                <button type="button" className="primary" disabled={!!busy} onClick={apply}>
                  {plan.state === "applying" ? "继续提交" : "提交变更"}
                </button>
                <button type="button" disabled={!!busy && busy !== "正在提交变更"} onClick={() => void cancel()}>取消计划</button>
              </>}
              {canRevert && <button type="button" disabled={!!busy} onClick={revert}>生成恢复计划</button>}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
