import { Download } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError, api, date, mutation } from "../../web/src/api";
import { TaskTiming, type Timing } from "./TaskTiming";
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
type Source = PinnedSource & { current: boolean; can_include_source: boolean };

type Job = {
  id: string;
  state: string;
  stage?: string;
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
  };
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
  const [documentMode, setDocumentMode] = useState("project");
  const [includeSource, setIncludeSource] = useState(false);
  const [localVectors, setLocalVectors] = useState(true);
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

  useEffect(() => () => sourceRequest.current?.abort(), []);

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
    if (!inProgress && !pending) void loadSource();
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
      if (!source || !identity) return;
      request = {
        key: crypto.randomUUID(),
        source: identity,
        body: JSON.stringify({
          ...(source.release_id ? { release_id: source.release_id } : { commit_id: source.commit_id }),
          document_mode: documentMode,
          local_vectors: localVectors,
          include_source: source.can_include_source && includeSource,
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
        setSourceLoading(false);
        trigger.current?.focus();
      }}
    >
      <header>
        <h2 id={titleId}>导出成品库</h2>
        <button type="button" ref={closeButton} onClick={() => dialog.current?.close()}>关闭</button>
      </header>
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
        {compatibility && <p>此次导出使用所示保存版中的内容。</p>}
        {source.current && <p>导出使用打开此窗口时显示的提交。开始前可以刷新到最新提交。</p>}
        <label>文档呈现
          <select value={documentMode} onChange={(event) => setDocumentMode(event.target.value)} disabled={busy}>
            <option value="project">跟随保存的阅读方式</option>
            <option value="original">保留可用原文样式和目录</option>
          </select>
        </label>
        <label className="fixed-library-export-check">
          <input type="checkbox" checked={includeSource} disabled={busy || !source.can_include_source}
            onChange={(event) => setIncludeSource(event.target.checked)} />
          <span>包含获授权的原始资料</span>
        </label>
        {!source.can_include_source && <p>当前账号没有原始资料读取权限。</p>}
        <label className="fixed-library-export-check">
          <input type="checkbox" checked={localVectors} disabled={busy}
            onChange={(event) => setLocalVectors(event.target.checked)} />
          <span>生成离线语义检索向量</span>
        </label>
        {source.warnings.map((warning) => <p key={warning}>{warning}</p>)}
        <div className="fixed-library-export-actions">
          {!releaseId && !commitId && <button type="button" disabled={busy} onClick={() => void loadSource()}>刷新版本</button>}
          <button type="submit" className="primary" disabled={busy}>{busy ? "正在创建任务…" : "开始导出"}</button>
        </div>
      </form>}
      {!pending && !sourceLoading && !source && !inProgress && !job && <button type="button" onClick={() => void loadSource()}>重新读取</button>}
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
      {job?.state === "succeeded" && <div className="fixed-library-export-task" role="status">
        {result?.download_url && !expired ? <>
          <a href={result.download_url} download={result.filename}>下载只读 HTML</a>
          {result.source && <p>成品库版本 {result.source.name}</p>}
          {result.download_until && <p>可下载至 {date(result.download_until)}</p>}
        </> : <p>{expired ? "下载已过期，可重新导出。" : job.error?.message || "当前无法下载此任务的成品库。"}</p>}
        {result?.warnings?.filter((warning) => !source?.warnings.includes(warning)).map((warning) => <p key={warning}>{warning}</p>)}
      </div>}
      {(job?.state === "failed" || job?.state === "cancelled") && <div className="fixed-library-export-task">
        <p role="status">{job.error?.message || (job.state === "failed" ? "导出失败" : "导出已取消")}</p>
        <button type="button" disabled={busy} onClick={() => void cancelOrRetry("retry")}>重试此任务</button>
      </div>}
    </dialog>
  </>;
}

function jobUrl(project: string, id: string, action?: string) {
  return `/jobs/${encodeURIComponent(id)}${action ? "/" + action : ""}?project_id=${encodeURIComponent(project)}`;
}
