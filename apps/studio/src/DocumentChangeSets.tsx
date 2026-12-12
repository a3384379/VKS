import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { CheckCheck, FileDiff, FilePenLine, FileText, Plus, Search } from "lucide-react";
import { ApiError, api, mutation } from "../../web/src/api";
import { referencePosition, referenceQuery, type DocumentReference } from "./referenceModel";
import "./document-change-sets.css";

type DocumentChoice = { id: string; revision_id: string; name: string; path?: string };
type DocumentHead = { entity_revision_id: string; body_sha256: string; markdown: string; row_version: number };
type Edit = { document: DocumentChoice; head: DocumentHead; markdown: string };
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
  diffs: { document_id: string; title: string; before_markdown: string; content_paged?: boolean }[];
  dependency_groups: { group_id: string; document_ids: string[] }[];
  write_offset: number;
  write_total: number;
  next_write_offset: number | null;
};
type Accepted = { job_id: string };
type JobResult = {
  state: string;
  result?: { change_set_ids: string[] };
  error?: { message: string };
};
type BodyPage = { content: string; next_offset: number | null };
type RestoreConflict = {
  document_id: string;
  current_revision_id: string | null;
  restore_revision_id: string;
};
type Acknowledgement = { source: string; reference: string; assessment: string; label: string };
const uuidPattern = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

type Props = {
  variant?: "dialog" | "workspace";
  project: string;
  analysis: string;
  selectionVersion: number;
  documents: DocumentChoice[];
  initialChangeSetId?: string;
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
const changeStages = [
  { icon: FilePenLine, label: "编辑文档" }, { icon: FileDiff, label: "预览计划" }, { icon: CheckCheck, label: "提交结果" },
];

function request(method: string, body: unknown, key: string, signal: AbortSignal): RequestInit {
  return { ...mutation(method, body), headers: { "Idempotency-Key": key }, signal };
}

function waitForNextCheck(signal: AbortSignal, elapsed: number): Promise<void> {
  return new Promise((resolve, reject) => {
    const abort = () => {
      window.clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = window.setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve();
    }, elapsed);
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
  });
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

function ChangesPanel({ project, analysis, selectionVersion, documents, initialChangeSetId, onApplied, variant }: Props) {
  const workspace = variant === "workspace";
  const [edits, setEdits] = useState<Edit[]>([]);
  const [documentId, setDocumentId] = useState("");
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<Mode>("dependency_groups");
  const [reason, setReason] = useState("");
  const [model, setModel] = useState(false);
  const [evidencePacks, setEvidencePacks] = useState("");
  const [acknowledgements, setAcknowledgements] = useState<Acknowledgement[]>([]);
  const [references, setReferences] = useState<{
    documentId: string; items: DocumentReference[]; cursor: string | null;
  } | null>(null);
  const [referenceId, setReferenceId] = useState("");
  const [assessmentId, setAssessmentId] = useState("");
  const [draftVersion, setDraftVersion] = useState(selectionVersion);
  const [jobId, setJobId] = useState("");
  const [preparedSets, setPreparedSets] = useState<string[]>([]);
  const [plan, setPlan] = useState<Plan | null>(null);
  const summary = useRef<HTMLParagraphElement>(null);
  const focusedPlan = useRef("");
  const [page, setPage] = useState<Plan | null>(null);
  const [index, setIndex] = useState(0);
  const [fullText, setFullText] = useState(false);
  const [loadedContents, setLoadedContents] = useState<{ documentId: string; before: string; after: string } | null>(null);
  const [recovery, setRecovery] = useState<RestoreConflict[]>([]);
  const [recoveryComparison, setRecoveryComparison] = useState<{ title: string; before: string; after: string } | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [pickId, setPickId] = useState("");
  const active = useRef<AbortController | null>(null);
  const cancellation = useRef<AbortController | null>(null);
  const prepareKey = useRef("");
  const base = `/api/v4/projects/${encodeURIComponent(project)}/knowledge/change-sets`;
  const titles = useMemo(() => new Map(documents.map((doc) => [doc.id, doc.name])), [documents]);
  const added = useMemo(() => new Set(edits.map((edit) => edit.document.id)), [edits]);
  const available = useMemo(() => {
    const filter = query.trim().toLocaleLowerCase();
    return documents.filter((doc) => !added.has(doc.id) && (!filter || (
      `${doc.name} ${doc.path || ""}`.toLocaleLowerCase().includes(filter)
    )));
  }, [added, documents, query]);
  const edit = edits.find((row) => row.document.id === documentId);
  const changed = edits.filter((row) => (
    row.markdown !== row.head.markdown || acknowledgements.some((item) => item.source === row.document.id)
  ));
  const outgoing = references?.documentId === edit?.document.id ? references : null;
  const selectedReference = outgoing?.items.find((item) => item.reference_id === referenceId);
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
    const dialog = summary.current?.closest("dialog");
    const state = plan ? `${plan.change_set_id}:${plan.state}` : "";
    if ((workspace && state && state !== focusedPlan.current)
      || (dialog?.open && (document.activeElement === document.body || document.activeElement === dialog))) {
      summary.current?.focus();
    }
    focusedPlan.current = state;
  }, [workspace, plan?.change_set_id, plan?.state]);

  useEffect(() => () => {
    active.current?.abort();
    cancellation.current?.abort();
  }, []);

  function invalidate() {
    setPlan(null);
    setPage(null);
    setPreparedSets([]);
    setRecovery([]);
    setRecoveryComparison(null);
    prepareKey.current = "";
  }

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

  function add(chosen?: DocumentChoice) {
    const doc = chosen ?? available.find((item) => item.id === pickId) ?? available[0];
    if (!doc || edits.length >= (model ? 20 : 200)) return;
    void perform("正在读取正文", async (signal) => {
      const head = await readHead(doc, signal);
      setEdits((rows) => [...rows, { document: doc, head, markdown: head.markdown }]);
      setDocumentId(doc.id);
      setPickId("");
      invalidate();
    });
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
    if (!initialChangeSetId) return;
    const controller = new AbortController();
    setBusy("正在读取变更计划");
    api<Plan>(`${base}/${encodeURIComponent(initialChangeSetId)}`, { signal: controller.signal }).then(
      (value) => { if (!controller.signal.aborted) showPlan(value); },
      (failure: Error) => { if (!controller.signal.aborted) setError(failure.message); },
    ).finally(() => { if (!controller.signal.aborted) setBusy(""); });
    return () => controller.abort();
  }, [base, initialChangeSetId]);

  async function waitForPlans(id: string, signal: AbortSignal) {
    setJobId(id);
    setBusy("后台正在准备计划");
    try {
      for (;;) {
        const job = await api<JobResult>(`/jobs/${id}?project_id=${encodeURIComponent(project)}`, { signal });
        if (job.state === "succeeded" && job.result?.change_set_ids.length) {
          const ids = job.result.change_set_ids;
          const first = await api<Plan>(`${base}/${ids[0]}`, { signal });
          showPlan(first);
          setPreparedSets(ids);
          return;
        }
        if (job.state === "cancelled" || job.state === "failed" || job.state === "succeeded") {
          throw new Error(job.error?.message ?? "后台任务未生成可读取的计划。");
        }
        await waitForNextCheck(signal, 900);
      }
    } finally {
      if (!signal.aborted) setJobId("");
    }
  }

  function selectPlan(id: string) {
    void perform("正在读取变更集", async (signal) => showPlan(await api<Plan>(`${base}/${id}`, { signal })));
  }

  function readReferences(more = false) {
    if (!edit) return;
    void perform("正在读取可确认的引用", async (signal) => {
      const result = await referenceQuery(
        { project, scope: { analysis_set_id: analysis }, version: draftVersion, label: "工作草稿" },
        "query",
        {
          document_id: edit.document.id, revision_id: edit.head.entity_revision_id,
          direction: "outgoing", resolution_status: ["resolved"],
          ...(more && outgoing?.cursor ? { cursor: outgoing.cursor } : {}),
        },
        signal,
      );
      const items = result.items.filter((item) => !item.excluded && item.target_document_revision_id);
      setReferences({
        documentId: edit.document.id, items: more ? [...(outgoing?.items ?? []), ...items] : items,
        cursor: result.next_cursor ?? null,
      });
      if (!more) setReferenceId(items[0]?.reference_id ?? "");
    });
  }

  function referenceLabel(item: DocumentReference) {
    return [item.target_document_title || item.link_text || item.raw_href, item.target_section_title, referencePosition(item)]
      .filter(Boolean).join(" · ");
  }

  function addAcknowledgement() {
    if (!edit || !selectedReference || !uuidPattern.test(assessmentId.trim())) return;
    const next = {
      source: edit.document.id, reference: selectedReference.reference_id, assessment: assessmentId.trim(),
      label: referenceLabel(selectedReference),
    };
    setAcknowledgements((rows) => [...rows.filter((row) => row.reference !== next.reference), next]);
    prepareKey.current = "";
  }

  function prepare() {
    const count = model ? edits.length : changed.length;
    if (!count || !reason.trim()) return;
    const packs = [...new Set(evidencePacks.trim().split(/[\s,，]+/).filter(Boolean))];
    if (model && (!packs.length || packs.length > 20 || packs.some((pack) => !uuidPattern.test(pack)))) {
      setError("请输入有效证据包编号，可在证据检索中复制。");
      return;
    }
    prepareKey.current ||= crypto.randomUUID();
    void perform("正在校验并生成计划", async (signal) => {
      const prepared = await api<Plan | Accepted>(base, request("POST", {
        analysis_set_id: analysis,
        expected_selection_version: draftVersion,
        mode: count > 20 ? "dependency_groups" : mode,
        ...(model ? {
          generation: "existing_ai_job",
          document_ids: edits.map((row) => row.document.id),
          evidence_pack_ids: packs,
          instruction: reason.trim(),
        } : {
          generation: count > 20 ? "batch_job" : "provided",
          ...(acknowledgements.length ? {
            acknowledgement_intents: acknowledgements.map((item) => ({
              source_document_id: item.source, reference_id: item.reference, assessment_id: item.assessment,
              reason: reason.trim(),
            })),
          } : {}),
          writes: changed.map((row) => ({
            document_id: row.document.id,
            base_revision_id: row.head.entity_revision_id,
            row_version: row.head.row_version,
            expected_body_sha256: row.head.body_sha256,
            markdown: row.markdown === row.head.markdown ? null : row.markdown,
            reason: reason.trim(),
          })),
        }),
      }, prepareKey.current, signal));
      if ("job_id" in prepared) await waitForPlans(prepared.job_id, signal);
      else showPlan(prepared);
    });
  }

  async function cancelPreparation() {
    if (!jobId || cancellation.current) return;
    const controller = new AbortController();
    cancellation.current = controller;
    try {
      await api(`/jobs/${jobId}/cancel?project_id=${encodeURIComponent(project)}`, {
        ...mutation("POST", {}), signal: controller.signal,
      });
    } catch (problem) {
      if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : "取消准备未完成。");
    } finally {
      cancellation.current = null;
    }
  }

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
        setPreparedSets([]);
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

  function reread() {
    void perform("正在重新读取当前修订", async (signal) => {
      const fresh = await api<{ documents: DocumentChoice[]; selection_version: number }>(
        `/api/v3/projects/${encodeURIComponent(project)}/interactive/catalog?analysis_set_id=${encodeURIComponent(analysis)}&separate_graph_material=true`,
        { signal },
      );
      const current = new Map(fresh.documents.map((row) => [row.id, row]));
      const needsRefresh = edits.filter((row) => current.has(row.document.id));
      const next = [];
      for (const row of needsRefresh) {
        const doc = current.get(row.document.id)!;
        const head = doc.revision_id === row.head.entity_revision_id ? row.head : await readHead(doc, signal);
        const markdown = row.markdown === row.head.markdown ? head.markdown : row.markdown;
        next.push({ document: doc, head, markdown });
      }
      setEdits(next);
      setDraftVersion(fresh.selection_version);
      setAcknowledgements([]);
      setReferences(null);
      invalidate();
      await onApplied?.();
    });
  }

  const documentLimit = model ? 20 : 200;
  const canApply = plan && (plan.state === "prepared" || plan.state === "applying");
  const hadChanges = plan?.receipts.some((row) => row.status === "applied");
  const step = !plan ? 0 : canApply ? 1 : 2;
  return (
    <div className="document-change-sets">
      {workspace && <header className="document-change-heading">
        <h1>批量编辑</h1>
        <ol aria-label="批量编辑进度">
          {changeStages.map(({ icon: Icon, label }, index) => <li key={label}
            aria-current={step === index ? "step" : undefined}><Icon size={15} aria-hidden="true" />{label}</li>)}
        </ol>
      </header>}
      <p className="document-change-base" ref={summary} tabIndex={-1} role="status">
        {plan?.reverts_change_set_id ? "恢复计划" : plan ? "变更计划" : "编辑草稿"}
        {" · "}选择版本 {plan?.base_selection_version ?? draftVersion}
        {plan ? ` · ${plan.dependency_groups.length} 个提交组 · ${planStates[plan.state]}` : ""}
      </p>
      {busy && <p role="status">{busy}…</p>}
      {jobId && <button type="button" className="document-change-cancel" onClick={() => void cancelPreparation()}>取消准备任务</button>}
      {error && <p role="alert">{error}</p>}
      {error && !plan && edits.length > 0 && <button type="button" disabled={!!busy} onClick={reread}>
        重新读取当前修订
      </button>}
      {!plan ? (
        <div className="document-change-layout">
          <aside aria-label="批次中的文档">
            {workspace && <h2>可选文档 <small>{available.length}</small></h2>}
            <label className={workspace ? "document-change-filter studio-search-field" : undefined}>
              {workspace ? <Search size={16} aria-hidden="true" /> : "筛选文档"}
              <input type="search" aria-label="筛选文档" placeholder={workspace ? "搜索标题或路径" : undefined}
                value={query} onChange={(event) => setQuery(event.target.value)} />
            </label>
            {workspace ? <>
              {available.length ? <ul className="document-change-picker" aria-label="可选文档">
                {available.slice(0, 100).map((doc) => <li key={doc.id}>
                  <button type="button" aria-label={`加入批次：${doc.name}`}
                    disabled={!!busy || edits.length >= documentLimit} onClick={() => add(doc)}>
                    <FileText size={18} aria-hidden="true" />
                    <span><strong>{doc.name}</strong>{doc.path && <small>{doc.path}</small>}</span>
                    <Plus size={16} aria-hidden="true" />
                  </button>
                </li>)}
              </ul> : <p className="document-change-hint">
                {query.trim() ? "没有匹配的文档。" : documents.length ? "可选文档已全部加入批次。" : "当前草稿还没有文档。"}
              </p>}
              {available.length > 100 && <p className="document-change-hint">当前显示前 100 份，可搜索其余文档。</p>}
              <h2 className="document-change-selection-title">本批次 <small>{edits.length} / {documentLimit}</small></h2>
            </> : <><label>选择文档<select value={available.some((item) => item.id === pickId) ? pickId : available[0]?.id || ""}
              onChange={(event) => setPickId(event.target.value)}>
              {available.length ? available.slice(0, 100).map((doc) => <option key={doc.id} value={doc.id}>{doc.name}</option>) :
                <option value="">没有匹配文档</option>}
            </select></label>
            <button type="button" disabled={!!busy || !available.length || edits.length >= documentLimit} onClick={() => add()}>加入批次</button>
            <p>{edits.length} / {documentLimit} 份文档</p></>}
            {workspace && !edits.length && <p className="document-change-hint">尚未选择文档。</p>}
            <ul className="document-change-selected">
              {edits.map((row) => <li key={row.document.id}>
                <button type="button" aria-pressed={documentId === row.document.id}
                  onClick={() => setDocumentId(row.document.id)}>{row.document.name}</button>
              </li>)}
            </ul>
          </aside>
          <section aria-label="编辑批次正文">
            {workspace && <h2>{edit ? edit.document.name : "编辑正文"}</h2>}
            <label>准备方式<select value={model ? "model" : "manual"} disabled={!!busy} onChange={(event) => {
              setModel(event.target.value === "model");
              prepareKey.current = "";
            }}>
              <option value="manual">手动编辑正文</option>
              <option value="model">依据证据包生成</option>
            </select></label>
            {workspace && !edit && <div className="document-change-empty">
              <FilePenLine size={25} aria-hidden="true" /><p>加入一份文档后即可编辑正文。</p>
            </div>}
            {edit && <>
              {!model && <label>正文 · {edit.document.name}
                <textarea value={edit.markdown} rows={12} disabled={!!busy} onChange={(event) => {
                  const markdown = event.target.value;
                  setEdits((rows) => rows.map((row) => row.document.id === edit.document.id ? { ...row, markdown } : row));
                  prepareKey.current = "";
                }} />
              </label>}
              <button type="button" disabled={!!busy} onClick={() => {
                setEdits(edits.filter((row) => row.document.id !== edit.document.id));
                setAcknowledgements((rows) => rows.filter((row) => row.source !== edit.document.id));
                setDocumentId(edits.find((row) => row.document.id !== edit.document.id)?.document.id || "");
                invalidate();
              }}>移出批次</button>
            </>}
            {!model && edit && <details>
              <summary>确认已处理的引用</summary>
              <button type="button" disabled={!!busy} onClick={() => readReferences()}>读取此文档的引用</button>
              {outgoing && <>
                {outgoing.items.length ? <>
                  <label>引用发生位置<select value={referenceId} disabled={!!busy}
                    onChange={(event) => setReferenceId(event.target.value)}>
                    {outgoing.items.map((item) => <option key={item.reference_id} value={item.reference_id}>{referenceLabel(item)}</option>)}
                  </select></label>
                  <label>判断回执编号<input value={assessmentId} maxLength={36} disabled={!!busy}
                    onChange={(event) => setAssessmentId(event.target.value)} /></label>
                  <button type="button" disabled={!!busy || !selectedReference || !uuidPattern.test(assessmentId.trim())
                    || acknowledgements.length >= 256} onClick={addAcknowledgement}>加入引用确认</button>
                </> : <p>当前页没有可确认的引用。</p>}
                {outgoing.cursor && <button type="button" disabled={!!busy} onClick={() => readReferences(true)}>加载更多引用</button>}
              </>}
            </details>}
            {!model && !!acknowledgements.length && <ul className="document-change-receipts" aria-label="待确认引用">
              {acknowledgements.map((item) => <li key={item.reference}>
                <span>{titles.get(item.source)} → {item.label}</span>
                <button type="button" disabled={!!busy} onClick={() => {
                  setAcknowledgements((rows) => rows.filter((row) => row.reference !== item.reference));
                  prepareKey.current = "";
                }}>移除确认</button>
              </li>)}
            </ul>}
            {model && <label>证据包编号<input value={evidencePacks} maxLength={740} disabled={!!busy} onChange={(event) => {
              setEvidencePacks(event.target.value);
              prepareKey.current = "";
            }} /></label>}
            <div className="document-change-preparation">
            <label>{model ? "修改目标" : "修改说明"}<input value={reason} maxLength={model ? 4000 : 600}
              placeholder={workspace ? (model ? "说明需要依据证据完成的修改" : "说明这批文档为什么需要修改") : undefined}
              disabled={!!busy} onChange={(event) => {
              setReason(event.target.value);
              prepareKey.current = "";
            }} /></label>
            <label>提交方式<select value={!model && changed.length > 20 ? "dependency_groups" : mode} disabled={!!busy || (!model && changed.length > 20)} onChange={(event) => {
              setMode(event.target.value as Mode);
              prepareKey.current = "";
            }}>
              <option value="dependency_groups">按依赖组提交</option>
              <option value="atomic">整批一次提交</option>
            </select></label>
            </div>
            {!model && changed.length > 20 && <p>超过 20 份文档时，后台会按完整依赖组准备多个变更集。</p>}
            <button type="button" className="primary" disabled={!!busy || !(model ? edits.length : changed.length)
              || (model && edits.length > 20) || !reason.trim()}
              onClick={prepare}>生成变更计划</button>
          </section>
        </div>
      ) : (
        <div className={workspace ? "document-change-plan" : undefined}>
          {preparedSets.length > 1 && <label>变更集<select value={plan.change_set_id} disabled={!!busy}
            onChange={(event) => selectPlan(event.target.value)}>
            {preparedSets.map((id, number) => <option key={id} value={id}>第 {number + 1} 个变更集</option>)}
          </select></label>}
          {diff && <section aria-label="正文差异">
            <div className="document-change-pagination">
              <strong>{diff.title}</strong>
              <span>{index + 1} / {plan.write_total}</span>
              <button type="button" disabled={!!busy || index === 0} onClick={() => inspect(index - 1)}>上一份</button>
              <button type="button" disabled={!!busy || index + 1 >= plan.write_total} onClick={() => inspect(index + 1)}>下一份</button>
              <button type="button" disabled={!!busy} aria-pressed={fullText} onClick={toggleContents}>完整正文</button>
            </div>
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
            {hadChanges && <button type="button" disabled={!!busy} onClick={revert}>生成恢复计划</button>}
            <button type="button" disabled={!!busy} onClick={reread}>重新读取并编辑</button>
          </div>
        </div>
      )}
    </div>
  );
}

export function DocumentChangeSets(props: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(!!props.initialChangeSetId);
  useEffect(() => {
    if (open && !dialog.current?.open) dialog.current?.showModal();
  }, [open]);
  if (props.variant === "workspace") return <section aria-label="批量编辑" className="document-change-workspace">
    <ChangesPanel key={`${props.project}:${props.analysis}`} {...props} />
  </section>;
  return <>
    <button type="button" onClick={() => setOpen(true)}>
      <FileDiff size={16} aria-hidden="true" /><span>批量编辑</span>
    </button>
    {open && <dialog ref={dialog} aria-labelledby="document-change-title" className="document-change-dialog"
      onClose={() => setOpen(false)}>
      <header><h2 id="document-change-title">批量编辑</h2>
        <form method="dialog"><button type="submit">关闭</button></form>
      </header>
      <ChangesPanel key={`${props.project}:${props.analysis}`} {...props} />
    </dialog>}
  </>;
}
