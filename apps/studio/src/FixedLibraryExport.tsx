import { Download } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError, api, date, mutation } from "../../web/src/api";
import { TaskTiming, type Timing } from "./TaskTiming";
import { FileDownloadLink } from "./FileDownloadLink";
import { keepModalFocus } from "./dialogFocus";
import "./fixedLibraryExport.css";

type Props = {
  account: string;
  project: string;
  commitId?: string;
  releaseId?: string;
  label?: string;
  disabled?: boolean;
};

type PinnedSource = {
  commit_id?: string;
  release_id?: string;
  storage_format: string;
  name: string;
  created_at: string;
  warnings: string[];
};
const readingLabels = { standard: "标准阅读", handbook: "手册模板", original: "原样 HTML" } as const;
type ReaderMode = keyof typeof readingLabels;
type DocumentMode = "project" | ReaderMode;
type Source = PinnedSource & { current: boolean; can_include_source: boolean; document_mode?: "auto" | ReaderMode };

type Job = {
  id: string;
  state: string;
  stage?: string;
  created_at?: string;
  progress?: number;
  timing?: Timing;
  error?: { message?: string };
  source?: PinnedSource;
  result?: {
    download_url?: string;
    download_until?: string;
    filename?: string;
    source?: PinnedSource;
    warnings?: string[];
    removed_at?: string;
    composition?: Partial<Record<ExportModule, number>>;
  };
};

const moduleLabels = {
  prototype: "原型",
  documents: "文档",
  graphs: "关联图谱",
} as const;
type ExportModule = keyof typeof moduleLabels;
const allModules = Object.keys(moduleLabels) as ExportModule[];

type Receipt = {
  id: string;
  created_at: string;
  modules: ExportModule[] | null;
  download_url: string | null;
  download_until: string | null;
};
type HistoryPage = { items: Receipt[]; next_before: string | null };
type ExportPreview = {
  graphs: number | null;
  historical_sections: number;
  warnings: string[];
  documents?: {
    mode: ReaderMode;
    original_documents: number;
    fallback_documents: number;
    fallback_titles: string[];
  } | null;
};

const active = new Set(["queued", "running", "retry_wait", "cancelling"]);
const stages: Record<string, string> = {
  EXPORT_PREPARE: "读取固定版本",
  EXPORT_CACHE: "检查已有成品库",
  EXPORT_VECTORS: "生成本地向量",
  EXPORT_PACK: "打包只读 HTML",
  EXPORT_VERIFY: "校验成品库",
};

type ExportRequest = { key: string; body: string; source: string };

export function FixedLibraryExport(props: Props) {
  const { account, project, commitId, releaseId } = props;
  return <ExportControl key={JSON.stringify([account, project, commitId, releaseId])} {...props} />;
}

function ExportControl({
  account,
  project,
  commitId,
  releaseId,
  label = "导出当前成品库",
  disabled,
}: Props) {
  const titleId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const sourceRequest = useRef<AbortController>(null);
  const storage = "vks.fixed-library." + JSON.stringify([account, project, releaseId || commitId || "current"]);
  const requestStorage = storage + ".request";
  const [pending, setPending] = useState<ExportRequest | null>(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(requestStorage) || "null");
      return saved && typeof saved.key === "string" && typeof saved.body === "string"
        && typeof saved.source === "string" ? saved : null;
    } catch {
      return null;
    }
  });
  const lock = useRef(false);
  const [source, setSource] = useState<Source>();
  const [sourceLoading, setSourceLoading] = useState(false);
  const [error, setError] = useState("");
  const [pollError, setPollError] = useState("");
  const [busy, setBusy] = useState(false);
  const [documentMode, setDocumentMode] = useState<DocumentMode>("project");
  const [includeSource, setIncludeSource] = useState(false);
  const [localVectors, setLocalVectors] = useState(true);
  const [modules, setModules] = useState<ExportModule[]>(allModules);
  const [showHistory, setShowHistory] = useState(false);
  const [preview, setPreview] = useState<{ request: string; result?: ExportPreview }>();
  const [submitted, setSubmitted] = useState<string>();
  const withDocuments = modules.includes("documents");
  const withSource = withDocuments || modules.includes("prototype");
  const [job, setJob] = useState<Job | null>(() => {
    // Keep the progress link on reload without persisting names, permissions or files.
    try {
      const id = sessionStorage.getItem(storage);
      return id ? { id, state: "queued" } : null;
    } catch {
      return null;
    }
  });
  const inProgress = !!job && active.has(job.state);
  const base = `/api/v5/projects/${encodeURIComponent(project)}/exports`;
  const withGraphs = modules.includes("graphs");
  const previewRequest = source && (withGraphs || withDocuments) && !pending && !inProgress && !showHistory
    ? JSON.stringify({
        ...(source.release_id ? { release_id: source.release_id } : { commit_id: source.commit_id }),
        modules,
        document_mode: withDocuments ? documentMode : "project",
        include_source: withSource && source.can_include_source && includeSource,
      })
    : undefined;
  const currentPreview = preview?.request === previewRequest ? preview : undefined;
  const documentPreview = currentPreview?.result?.documents;
  const savedReadingLabel = source?.document_mode && source.document_mode !== "auto"
    ? readingLabels[source.document_mode]
    : "自动选择";

  useEffect(() => () => sourceRequest.current?.abort(), []);

  useEffect(() => {
    if (!previewRequest) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const result = await api<ExportPreview>(base + "/preview", {
          method: "POST", body: previewRequest, signal: controller.signal,
        });
        if (!controller.signal.aborted) setPreview({ request: previewRequest, result });
      } catch {
        if (!controller.signal.aborted) setPreview({ request: previewRequest });
      }
    }, 200);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [base, previewRequest]);

  useEffect(() => {
    if (!job?.id || !inProgress) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const next = await api<Job>(jobUrl(project, job!.id), { signal: controller.signal });
        setPollError("");
        setJob(next);
        if (active.has(next.state)) timer = setTimeout(poll, 900);
      } catch (cause) {
        if (controller.signal.aborted) return;
        if (cause instanceof Error && "status" in cause && [401, 403, 404].includes(Number(cause.status))) {
          remember(undefined);
          setJob(null);
          setPollError("当前会话无法查看该任务。");
          return;
        }
        setPollError("暂时无法读取进度，正在重试。");
        timer = setTimeout(poll, 2000);
      }
    }
    timer = setTimeout(poll, 500);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [job?.id, inProgress, project]);

  function remember(id?: string) {
    try {
      const key = storage;
      if (id) sessionStorage.setItem(key, id);
      else sessionStorage.removeItem(key);
    } catch {
      // Private browsing can disable session storage.
    }
  }

  async function loadSource() {
    sourceRequest.current?.abort();
    const controller = new AbortController();
    sourceRequest.current = controller;
    setSource(undefined);
    setPreview(undefined);
    setError("");
    setSourceLoading(true);
    const search = new URLSearchParams();
    if (releaseId) search.set("release_id", releaseId);
    else if (commitId) search.set("commit_id", commitId);
    try {
      const fixed = await api<Source>(base + "/context?" + search.toString(), { signal: controller.signal });
      if (controller.signal.aborted) return;
      setSource(fixed);
      setIncludeSource(fixed.can_include_source);
    } catch (cause) {
      if (controller.signal.aborted) return;
      setError(cause instanceof Error ? cause.message : "无法读取可导出的版本。");
    } finally {
      if (!controller.signal.aborted) setSourceLoading(false);
    }
  }

  function open() {
    dialog.current?.showModal();
    closeButton.current?.focus();
    if (!pending) void loadSource();
  }

  function rememberRequest(next: ExportRequest | null) {
    setPending(next);
    try {
      if (next) sessionStorage.setItem(requestStorage, JSON.stringify(next));
      else sessionStorage.removeItem(requestStorage);
    } catch {
      // Same-page retries remain available if storage is disabled.
    }
  }

  async function submit() {
    if (lock.current || inProgress) return;
    let request = pending;
    if (!request) {
      const identity = source?.release_id || source?.commit_id;
      if (!source || !identity || !modules.length) return;
      request = {
        key: crypto.randomUUID(),
        source: identity,
        body: JSON.stringify({
          ...(source.release_id ? { release_id: source.release_id } : { commit_id: source.commit_id }),
          document_mode: documentMode,
          modules,
          local_vectors: withDocuments && localVectors,
          include_source: withSource && source.can_include_source && includeSource,
        }),
      };
      rememberRequest(request);
    }
    lock.current = true;
    setBusy(true);
    setError("");
    setPollError("");
    try {
      const next = await api<Job>(base, {
        method: "POST", body: request.body, headers: { "Idempotency-Key": request.key },
      });
      setJob(next);
      setSubmitted(next.id);
      remember(next.id);
      rememberRequest(null);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500
          && ![408, 429].includes(cause.status)) {
        rememberRequest(null);
        if (!source) void loadSource();
        setError(cause.message);
      } else {
        setError("导出结果待确认。请重试原请求以取回任务。");
      }
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }

  async function cancelOrRetry(action: "cancel" | "retry") {
    if (!job || lock.current) return;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      setJob(await api<Job>(jobUrl(project, job.id, action), mutation("POST", {})));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "无法更新导出任务。");
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }

  const result = job?.result;
  const expired = !!result?.download_until && Date.parse(result.download_until) <= Date.now();
  const identity = inProgress ? job.source || source : source || result?.source;
  const compatibility = !commitId && !releaseId && source && !source.current;

  return <>
    <button type="button" ref={trigger} disabled={disabled} onClick={open}>
      <Download size={16} aria-hidden="true" /> {label}
    </button>
    <dialog
      ref={dialog}
      className="fixed-library-export"
      aria-labelledby={titleId}
      onKeyDown={keepModalFocus}
      onClose={(event) => {
        // A queued close event can arrive after the user opens the dialog again.
        if (event.currentTarget.open) return;
        sourceRequest.current?.abort();
        setSource(undefined);
        setSourceLoading(false);
        setShowHistory(false);
        // Native close restores focus before this queued event. Only supply
        // a fallback if focus has not already moved to another control.
        const owner = event.currentTarget.ownerDocument;
        if (owner.activeElement === owner.body || event.currentTarget.contains(owner.activeElement)) {
          trigger.current?.focus();
        }
      }}
    >
      <header>
        <h2 id={titleId}>导出成品库</h2>
        <button type="button" ref={closeButton} onClick={() => dialog.current?.close()}>关闭</button>
      </header>
      <button type="button" aria-expanded={showHistory} onClick={() => setShowHistory(!showHistory)}>
        {showHistory ? "返回导出设置" : "导出历史"}
      </button>
      {showHistory ? <ExportHistory base={base} refresh={job?.state === "succeeded" ? job.id : undefined}
        onRemove={(id) => {
          if (job?.id === id) {
            setJob(null);
            remember(undefined);
          }
        }} /> : <>
      {sourceLoading && <p role="status">正在读取可导出的版本…</p>}
      {error && <p role="alert" className="fixed-library-export-error">{error}</p>}
      {identity && <dl className="fixed-library-export-source">
        <dt>{identity.release_id ? "命名版本" : "固定提交"}</dt>
        <dd>{identity.name}</dd>
        <dt>记录时间</dt><dd>{date(identity.created_at)}</dd>
        <dt>版本标识</dt><dd><code>{identity.release_id || identity.commit_id}</code></dd>
      </dl>}
      {pending && <div className="fixed-library-export-task">
        <p role="status">上次导出结果待确认。</p>
        <p>版本标识 <code>{pending.source}</code></p>
        <button type="button" disabled={busy || inProgress} onClick={() => void submit()}>
          {busy ? "正在确认…" : "确认上次导出"}
        </button>
      </div>}
      {!pending && !inProgress && source && <form onSubmit={(event) => { event.preventDefault(); void submit(); }}>
        {job?.state === "succeeded" && <h3>新导出</h3>}
        {compatibility && <p>此次导出使用所示保存版中的内容。</p>}
        {source.current && <p>导出使用打开此窗口时显示的提交。开始前可以刷新到最新提交。</p>}
        <fieldset className="fixed-library-export-modules" disabled={busy}>
          <legend>导出模块</legend>
          {allModules.map((module) => <label className="fixed-library-export-check" key={module}>
            <input type="checkbox" checked={modules.includes(module)} onChange={(event) => {
              const checked = event.target.checked;
              setModules((selected) => allModules.filter((item) => item === module ? checked : selected.includes(item)));
            }} />
            <span>{moduleLabels[module]}</span>
          </label>)}
        </fieldset>
        {!modules.length && <p role="status">请至少选择一个模块。</p>}
        {withDocuments && <label>文档呈现
          <select value={documentMode} onChange={(event) => setDocumentMode(event.target.value as DocumentMode)} disabled={busy}>
            <option value="project">跟随保存版 · {savedReadingLabel}</option>
            <option value="standard">标准阅读</option>
            <option value="handbook">手册模板</option>
            <option value="original">原样 HTML</option>
          </select>
        </label>}
        {withSource && <label className="fixed-library-export-check">
          <input type="checkbox" checked={includeSource} disabled={busy || !source.can_include_source}
            onChange={(event) => setIncludeSource(event.target.checked)} />
          <span>包含获授权的原始资料</span>
        </label>}
        {withSource && !source.can_include_source && <p>当前账号没有原始资料读取权限。</p>}
        {withDocuments && <label className="fixed-library-export-check">
          <input type="checkbox" checked={localVectors} disabled={busy}
            onChange={(event) => setLocalVectors(event.target.checked)} />
          <span>生成离线语义检索向量</span>
        </label>}
        {previewRequest && <div role="status">
          {!currentPreview ? <p>正在核对导出内容…</p> : currentPreview.result ? <>
            {withGraphs && currentPreview.result.graphs !== null && <p>
              预计导出 {currentPreview.result.graphs} 张关联图谱
              {currentPreview.result.historical_sections > 0 &&
                ` · 随图谱保留 ${currentPreview.result.historical_sections} 个历史依据章节`}
            </p>}
            {documentPreview && (documentMode === "project" || documentMode === "original") && <p>
              成品文档使用{readingLabels[documentPreview.mode]}
              {documentPreview.original_documents > 0 && ` · ${documentPreview.original_documents} 篇使用原 HTML`}
            </p>}
            {!!documentPreview?.fallback_documents && <>
              <p>{documentPreview.fallback_documents} 篇将使用标准阅读</p>
              <ul>{documentPreview.fallback_titles.map((title, index) => <li key={index}>{title}</li>)}</ul>
              {documentPreview.fallback_documents > documentPreview.fallback_titles.length &&
                <p>其余 {documentPreview.fallback_documents - documentPreview.fallback_titles.length} 篇同样使用标准阅读。</p>}
            </>}
            {currentPreview.result.warnings.map((warning) => <p key={warning}>{warning}</p>)}
          </> : <p>暂时无法核对导出内容，可在导出结果中查看。</p>}
        </div>}
        <div className="fixed-library-export-actions">
          {!releaseId && !commitId && <button type="button" disabled={busy} onClick={() => void loadSource()}>刷新版本</button>}
          <button type="submit" className="primary" disabled={busy || !modules.length}>{busy ? "正在创建任务…" : "开始导出"}</button>
        </div>
      </form>}
      {!pending && !sourceLoading && !source && !inProgress && <button type="button" onClick={() => void loadSource()}>重新读取</button>}
      {pollError && <p role="status">{pollError}</p>}
      {inProgress && <div className="fixed-library-export-task">
        <p role="status">
          {job.state === "queued" ? "等待导出"
            : job.state === "retry_wait" ? "等待自动重试"
            : job.state === "cancelling" ? "正在取消"
            : stages[job.stage || ""] || "正在导出"}
          {job.progress ? ` · ${job.progress}%` : ""}
        </p>
        <TaskTiming timing={job.timing} state={job.state} />
        <button type="button" disabled={busy || job.state === "cancelling"} onClick={() => void cancelOrRetry("cancel")}>
          取消任务
        </button>
      </div>}
      {job?.state === "succeeded" && <section className="fixed-library-export-task">
        <h3>{job.id === submitted ? "本次导出" : "上次导出"}</h3>
        {result?.download_url && !expired ? <>
          {job.created_at && <p>导出时间 {date(job.created_at)}</p>}
          {result.source && <p>成品库版本 {result.source.name}</p>}
          {result.composition && <p>{allModules.flatMap((module) => {
            const count = result.composition?.[module];
            return count === undefined ? [] : [moduleLabels[module] + " " + count];
          }).join(" · ")}</p>}
          {!result.composition && job.id !== submitted && <p>此文件保留生成时的内容。</p>}
          <FileDownloadLink href={result.download_url} filename={result.filename}>下载只读 HTML</FileDownloadLink>
          {result.download_until && <p>可下载至 {date(result.download_until)}</p>}
        </> : <p>{result?.removed_at ? "此成品库已删除。" : expired ? "下载已过期，可重新导出。" : job.error?.message || "当前无法下载此任务的成品库。"}</p>}
        {result?.warnings?.filter((warning) => !source?.warnings.includes(warning)).map((warning) => <p key={warning}>{warning}</p>)}
      </section>}
      {(job?.state === "failed" || job?.state === "cancelled") && <div className="fixed-library-export-task">
        <p role="status">{job.error?.message || (job.state === "failed" ? "导出失败" : "导出已取消")}</p>
        <button type="button" disabled={busy} onClick={() => void cancelOrRetry("retry")}>重试此任务</button>
      </div>}
      </>}
    </dialog>
  </>;
}

function ExportHistory({
  base, refresh, onRemove,
}: { base: string; refresh?: string; onRemove: (id: string) => void }) {
  const [page, setPage] = useState<HistoryPage>({ items: [], next_before: null });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [confirmation, setConfirmation] = useState<string>();
  const [removing, setRemoving] = useState(false);
  const request = useRef<AbortController>(null);

  async function load(before?: string) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError("");
    try {
      const search = new URLSearchParams({ limit: "10" });
      if (before) search.set("before", before);
      const next = await api<HistoryPage>(base + "?" + search, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setPage((current) => ({
        ...next,
        items: before ? [...current.items, ...next.items] : next.items,
      }));
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取导出历史。");
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    void load();
    return () => request.current?.abort();
  }, [base, refresh]);

  async function remove(id: string) {
    setRemoving(true);
    setError("");
    try {
      await api(base + "/" + encodeURIComponent(id), mutation("DELETE", {}));
      setConfirmation(undefined);
      setPage((current) => ({ ...current, items: current.items.filter((item) => item.id !== id) }));
      onRemove(id);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "无法删除成品库。");
    } finally {
      setRemoving(false);
    }
  }

  return <section className="fixed-library-export-history" aria-label="导出历史">
    <p>固定版本的成品库可下载 7 天。删除后，可在「存储与备份」清理未被引用的文件。</p>
    {loading && <p role="status">正在读取导出历史…</p>}
    {error && <p role="alert" className="fixed-library-export-error">{error}</p>}
    {!loading && !error && !page.items.length && !page.next_before && <p>暂无成品库导出记录。</p>}
    <ul>{page.items.map((item) => {
      const available = item.download_url && (!item.download_until || Date.parse(item.download_until) > Date.now());
      return <li key={item.id}>
        <div><strong>{item.modules?.map((module) => moduleLabels[module]).join("、") || "旧版导出"}</strong>
          <time dateTime={item.created_at}>{date(item.created_at)}</time></div>
        {!item.modules && <p>按原成品下载，内容保留生成时的范围。</p>}
        <p>{!available ? "下载已过期" : item.download_until ? "可下载至 " + date(item.download_until) : "可下载"}</p>
        {confirmation === item.id ? <div className="fixed-library-export-history-actions">
          <span>删除后无法重新下载此成品。</span>
          <button type="button" disabled={removing} onClick={() => setConfirmation(undefined)}>取消</button>
          <button type="button" disabled={removing || loading} onClick={() => void remove(item.id)}>确认删除</button>
        </div> : <div className="fixed-library-export-history-actions">
          {available && item.download_url && <FileDownloadLink href={item.download_url}>重新下载</FileDownloadLink>}
          <button type="button" disabled={removing || loading} onClick={() => setConfirmation(item.id)}>删除</button>
        </div>}
      </li>;
    })}</ul>
    {page.next_before && <button type="button" disabled={loading || removing}
      onClick={() => void load(page.next_before!)}>加载更早记录</button>}
    {error && <button type="button" disabled={loading || removing} onClick={() => void load()}>刷新导出历史</button>}
  </section>;
}

function jobUrl(project: string, id: string, action?: string) {
  return `/jobs/${encodeURIComponent(id)}${action ? "/" + action : ""}?project_id=${encodeURIComponent(project)}`;
}
