import { FileDownloadLink } from "./FileDownloadLink";
import { Download, Folder, FolderSync, Pause, Play, RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";
import { api, date, mutation } from "../../web/src/api";
import { errorMessage } from "./referenceModel";
import { hostedStudio } from "./prototypeCache";
import "./LocalDirectorySync.css";

type ProfileState = {
  profile_id: string;
  source_key: string;
  state: string;
  checked_at: string;
  last_synced_at?: string | null;
  error_code?: string;
  job_id?: string;
  changes?: Partial<Record<"added" | "modified" | "removed" | "moved", number>>;
};
type Action = "pause" | "resume" | "scan" | "replay";
type Conflict = {
  document_id: string;
  document_revision_id: string;
  current_revision_id: string;
  title: string;
  source_action: "changed" | "removed";
  source_excerpt?: string;
  studio_excerpt: string;
  resolution?: { choice: string };
};
const states: Record<string, string> = {
  watching: "监听中",
  paused: "已暂停",
  pending: "等待文件稳定",
  unchanged: "没有文件变化",
  succeeded: "同步完成",
  conflict: "有待处理冲突",
  unavailable: "暂时无法同步",
  failed: "任务失败",
  cancelled: "任务已取消",
  queued: "同步排队中",
  running: "正在导入",
  retry_wait: "等待自动重试",
};
const errors: Record<string, string> = {
  VKS_SYNC_PATH_CONFLICT: "请在本机调整大小写或 Unicode 写法冲突的文件名。",
  VKS_SYNC_DOCUMENT_CONFLICT: "本机来源与 Studio 都修改了正文。两份内容已保留。",
  VKS_SYNC_SCOPE_ANOMALY: "目录中的文件大量缺失，请在本机核对授权范围。",
};

type SyncProps = { project: string; analysis: string; variant?: "compact" | "workspace" };

function SyncTime({ value }: { value: string }) {
  return <time dateTime={value} title={new Date(value).toLocaleString()}>{date(value)}</time>;
}

function LastSync({ profile, project }: { profile: ProfileState; project: string }) {
  const [receiptTime, setReceiptTime] = useState<string>();
  const { last_synced_at, job_id } = profile;
  const activeJob = ["queued", "running", "retry_wait"].includes(profile.state);
  useEffect(() => {
    // Earlier collector releases expose the last job without its successful timestamp.
    if (last_synced_at || !job_id || activeJob) return;
    const abort = new AbortController();
    void api<{ state: string; updated_at: string }>(
      `/jobs/${encodeURIComponent(job_id)}?project_id=${encodeURIComponent(project)}`, { signal: abort.signal },
    ).then(job => {
      if (!abort.signal.aborted && job.state === "succeeded") setReceiptTime(job.updated_at);
    }).catch(() => {});
    return () => abort.abort();
  }, [project, job_id, last_synced_at, activeJob]);
  const stamp = last_synced_at || receiptTime;
  if (stamp) return <SyncTime value={stamp} />;
  return job_id ? "暂无成功回执" : "尚未同步";
}

function DirectorySetup({ project, analysis, online, adding = false }: {
  project: string; analysis: string; online: boolean; adding?: boolean;
}) {
  return <div className="directory-setup">
    <section className="directory-setup-guide" aria-label="配置目录监听">
      <div className="directory-section-title"><span className="directory-folder-icon"><FolderSync size={20} /></span>
        <div><h2>连接本机目录</h2><p>{hostedStudio ? "请在运行 VKS 的 Mac 上设置和管理目录监听。" : !online ? "请在资料所在的电脑上启动 Studio 本机运行时。" : adding
          ? "在采集器中点击「新建授权配置」可以添加另一个目录。" : "当前草稿还没有正在监听的目录。"}</p></div>
      </div>
      <ol>
        <li><strong>打开本机采集器</strong><span>在存放资料的电脑上解压采集器，按包内 README 启动。</span></li>
        <li><strong>选择项目与目录</strong><span>{hostedStudio ? "使用 Mac 上打开的本机 Studio 地址和专用项目令牌。" : "输入 VKS 站点和专用项目令牌。"}选择当前项目，填入已有草稿 ID，再点「选择目录」。</span></li>
        <li><strong>授权并开启监听</strong><span>勾选只读采集授权和「监听本机目录」，保持采集器窗口打开。</span></li>
      </ol>
      <FileDownloadLink className="directory-download" href="/api/v2/collector-agent"><Download size={16} />下载本机采集器</FileDownloadLink>
    </section>
    <section className="directory-setup-context" aria-label="采集器连接信息"><h2>连接信息</h2>
      <dl><div><dt>VKS 站点</dt><dd>{hostedStudio ? "查看 Mac 上的本机 Studio 地址" : location.origin}</dd></div>
        <div><dt>项目 ID</dt><dd>{project}</dd></div><div><dt>已有草稿 ID</dt><dd>{analysis}</dd></div></dl>
    </section>
  </div>;
}

export function LocalDirectorySync(props: SyncProps) {
  return <DirectoryPanel key={`${props.project}:${props.analysis}`} {...props} />;
}

function DirectoryPanel({ project, analysis, variant = "compact" }: SyncProps) {
  const workspace = variant === "workspace";
  const [expanded, setExpanded] = useState(false);
  const open = workspace || expanded;
  const [profiles, setProfiles] = useState<ProfileState[]>();
  const [online, setOnline] = useState<boolean>();
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [conflicts, setConflicts] = useState<{ job: string; items: Conflict[] }>();
  const configured = document.querySelector<HTMLMetaElement>('meta[name="vks-runtime-port"]')?.content;
  const port = configured || import.meta.env.VITE_RUNTIME_PORT || 5195;
  const request = async <T,>(fields: object, signal: AbortSignal) => {
    const result = await fetch(`http://localhost:${port}/collector/directory`, {
      method: "POST",
      credentials: "omit",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project_id: project, analysis_set_id: analysis, ...fields }),
      signal,
    });
    if (!result.ok) throw new Error("本机目录监听服务不可用");
    return await result.json() as T;
  };
  useEffect(() => {
    if (!open || hostedStudio) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const response = await request<{ profiles: ProfileState[] }>({}, AbortSignal.any([abort.signal, AbortSignal.timeout(3000)]));
        if (!abort.signal.aborted) {
          setProfiles(response.profiles);
          setOnline(true);
        }
      } catch {
        if (!abort.signal.aborted) {
          setProfiles([]);
          setOnline(false);
        }
      } finally {
        if (!abort.signal.aborted) timer = setTimeout(poll, 3000);
      }
    };
    void poll();
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [open, project, analysis, port]);
  async function control(profile: ProfileState, action: Action) {
    setBusy(profile.profile_id);
    setNotice("");
    try {
      const result = await request<{ queued: boolean }>({
        action, profile_id: profile.profile_id,
      }, AbortSignal.timeout(5000));
      setNotice(result.queued ? "本机连接器已收到操作。" : "本机连接器已断开，请重新开启监听。");
    } catch {
      setNotice("本机连接器未响应，请检查本机应用。");
    } finally {
      setBusy("");
    }
  }
  async function readConflicts(job: string) {
    try {
      const result = await api<{ items: Conflict[] }>(`/api/v2/projects/${project}/source-syncs/${job}/conflicts`);
      setConflicts({ job, items: result.items });
    } catch (error) {
      setNotice(errorMessage(error));
    }
  }
  async function resolve(job: string, item: Conflict, choice: "keep_source" | "keep_vks" | "merged") {
    setBusy(job);
    try {
      await api(`/api/v2/projects/${project}/source-syncs/${job}/resolve`, mutation("POST", {
        document_id: item.document_id,
        expected_document_revision_id: item.current_revision_id,
        choice,
      }));
      await readConflicts(job);
      setNotice("已记录处理方式。处理全部冲突后，重试原同步。");
    } catch (error) {
      setNotice(errorMessage(error));
    } finally {
      setBusy("");
    }
  }
  return (
    <section className={`local-directory-sync directory-${variant}`} aria-label="本机目录同步">
      {workspace ? <header className="directory-page-heading"><div><h1>目录同步</h1>
        <p>{hostedStudio ? "同步后的资料会显示在同一个工作草稿中。" : "查看当前草稿的来源目录、同步记录和文件变化。"}</p></div>
        {!hostedStudio && <span className="directory-status" data-tone={online ? "green" : online === false ? "amber" : "neutral"} role="status">
          {online === undefined ? "正在连接本机运行时" : online ? "本机运行时已连接" : "本机运行时未连接"}
        </span>}</header> : <button type="button" aria-expanded={open} onClick={() => setExpanded(!expanded)}>
        <FolderSync size={16} /> 本机目录同步
      </button>}
      {open && (
        <>
          {(hostedStudio || (workspace && online !== undefined && !profiles?.length)) &&
            <DirectorySetup project={project} analysis={analysis} online={Boolean(online)} />}
          {!hostedStudio && !workspace && online === undefined && <p role="status">正在连接本机采集器…</p>}
          {!hostedStudio && !workspace && online === false && <p role="status">本机采集器未连接。请在本机采集器中选择目录并开启监听。</p>}
          {!hostedStudio && !workspace && online && !profiles?.length && <p role="status">此草稿暂无已授权的目录监听。</p>}
          {profiles?.map((profile) => (
            <article className="directory-profile" key={profile.profile_id} aria-label={profile.source_key}>
              <div className="directory-profile-heading">
                <div className="directory-section-title"><span className="directory-folder-icon"><Folder size={20} /></span>
                  <h2>{profile.source_key}</h2></div>
                <span className="directory-status" data-tone={
                  ["unavailable", "failed", "cancelled", "conflict"].includes(profile.state) ? "amber" : profile.state === "paused" ? "neutral" : "green"
                }>{states[profile.state] || "状态待确认"}</span>
              </div>
              <dl className="directory-timestamps"><div><dt>上次同步</dt><dd><LastSync project={project} profile={profile} /></dd></div>
                <div><dt>最近检查</dt><dd><SyncTime value={profile.checked_at} /></dd></div></dl>
              {profile.changes && Object.keys(profile.changes).length > 0 && <dl className="directory-changes" aria-label="最近文件变化">
                {([["added", "新增"], ["modified", "修改"], ["removed", "删除"], ["moved", "移动"]] as const).map(([key, label]) =>
                  <div key={key}><dt>{label}</dt><dd>{profile.changes?.[key] ?? 0}</dd></div>)}
              </dl>}
              {profile.error_code && errors[profile.error_code] && <p role="status">{errors[profile.error_code]}</p>}
              <div className="directory-profile-actions">
                <button type="button" disabled={!!busy} onClick={() => void control(profile, "scan")}><RefreshCw size={15} />立即扫描</button>
                <button type="button" disabled={!!busy} onClick={() => void control(profile, profile.state === "paused" ? "resume" : "pause")}>
                  {profile.state === "paused" ? <Play size={15} /> : <Pause size={15} />}
                  {profile.state === "paused" ? "继续监听" : "暂停监听"}
                </button>
                {profile.job_id && profile.error_code === "VKS_SYNC_DOCUMENT_CONFLICT" && (
                  <button type="button" disabled={!!busy} onClick={() => void readConflicts(profile.job_id!)}>查看正文冲突</button>
                )}
                {["failed", "cancelled", "conflict"].includes(profile.state) && (
                  <button type="button" disabled={!!busy} onClick={() => void control(profile, "replay")}>重试原同步</button>
                )}
              </div>
              {conflicts && conflicts.job === profile.job_id && conflicts.items.map((conflict) => (
                <section className="directory-conflict" key={conflict.document_id}>
                  <h4>{conflict.title}</h4>
                  <div className="directory-conflict-text">
                    <div><strong>本机来源</strong><pre>{conflict.source_action === "removed" ? "来源已删除" : conflict.source_excerpt || "此来源原文不可读取"}</pre></div>
                    <div><strong>Studio 草稿</strong><pre>{conflict.studio_excerpt}</pre></div>
                  </div>
                  <div className="directory-conflict-actions">
                    <button type="button" disabled={!!busy} onClick={() => void resolve(conflicts.job, conflict, "keep_source")}>采用本机来源</button>
                    <button type="button" disabled={!!busy} onClick={() => void resolve(conflicts.job, conflict, "keep_vks")}>保留 Studio</button>
                    <a href={`#project=${project}&analysis=${analysis}&view=documents&doc=${conflict.current_revision_id}&reader=standard`}>打开草稿合并</a>
                    {conflict.current_revision_id !== conflict.document_revision_id && <button type="button" disabled={!!busy}
                      onClick={() => void resolve(conflicts.job, conflict, "merged")}>使用已保存的合并稿</button>}
                    {conflict.resolution && <span>已记录处理方式</span>}
                  </div>
                </section>
              ))}
            </article>
          ))}
          {workspace && online && !!profiles?.length && <details className="directory-add"><summary>连接其他目录</summary>
            <DirectorySetup {...{ project, analysis, online }} adding />
          </details>}
          {notice && <p className="directory-feedback" role="status">{notice}</p>}
        </>
      )}
    </section>
  );
}
