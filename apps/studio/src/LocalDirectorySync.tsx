import { FolderSync } from "lucide-react";
import { useEffect, useState } from "react";
import { api, mutation } from "../../web/src/api";
import { errorMessage } from "./referenceModel";
import "./LocalDirectorySync.css";

type ProfileState = {
  profile_id: string;
  source_key: string;
  state: string;
  checked_at: string;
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

export function LocalDirectorySync({ project, analysis }: { project: string; analysis: string }) {
  const [open, setOpen] = useState(false);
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
    if (!open) return;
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
    <section className="local-directory-sync" aria-label="本机目录同步">
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <FolderSync size={16} /> 本机目录同步
      </button>
      {open && (
        <>
          {online === undefined && <p role="status">正在连接本机采集器…</p>}
          {online === false && <p role="status">本机采集器未连接。请在本机采集器中选择目录并开启监听。</p>}
          {online && !profiles?.length && <p role="status">此草稿暂无已授权的目录监听。</p>}
          {profiles?.map((profile) => (
            <article key={profile.profile_id}>
              <h3>{profile.source_key}</h3>
              <p>{states[profile.state] || "正在同步"} · 最近检查 {new Date(profile.checked_at).toLocaleString()}</p>
              <p>新增 {profile.changes?.added || 0} · 修改 {profile.changes?.modified || 0} · 删除 {profile.changes?.removed || 0} · 移动 {profile.changes?.moved || 0}</p>
              {profile.error_code && errors[profile.error_code] && <p role="status">{errors[profile.error_code]}</p>}
              <div>
                <button type="button" disabled={!!busy} onClick={() => void control(profile, profile.state === "paused" ? "resume" : "pause")}>
                  {profile.state === "paused" ? "继续监听" : "暂停监听"}
                </button>
                <button type="button" disabled={!!busy} onClick={() => void control(profile, "scan")}>立即扫描</button>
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
          {notice && <p role="status">{notice}</p>}
        </>
      )}
    </section>
  );
}
