import { VersionTabs } from "./VersionTabs";
import { useEffect, useState } from "react";
import { api, bytes, date, mutation } from "../../web/src/api";
import "./versionCenter.css";

type Area = {
  files: number;
  file_bytes: number;
  allocated_bytes: number | null;
};
type Summary = {
  categories: Record<string, Area>;
  physical_status: string;
  sampled_at?: number;
  catalog_state: Record<string, { objects: number; encoded_bytes: number }>;
};
type GCPlan = {
  plan_id: string;
  fingerprint: string;
  expires_at: string;
  objects: number;
  encoded_bytes: number;
  active_lease: boolean;
  quarantine_seconds: number;
  orphan_objects?: number;
  orphan_encoded_bytes?: number;
  staging_directories?: number;
  staging_bytes?: number;
};
type Backup = {
  id: string;
  snapshot_id: string;
  manifest_sha256: string;
  raw_bytes: number;
  added_bytes: number;
  object_count: number;
  created_at: string;
};
type Job = {
  id: string;
  state: string;
  stage: string;
  progress: number;
  error?: { message?: string };
};
type Restore = {
  snapshot_id: string;
  manifest_sha256: string;
  database_kind: string;
  minimum_logical_bytes: number;
};
type Schedule = {
  enabled: boolean;
  interval_hours: number;
  next_run_at?: string;
};
type ProjectStorage = {
  objects: number;
  raw_bytes: number;
  inline_encoded_bytes: number;
  file_encoded_bytes: number;
};

const labels: Record<string, string> = {
  object_files: "外部对象",
  database: "数据库与 WAL",
  graph_sidecars: "历史图谱文件",
  rag_database: "向量索引与配置",
  cache: "可重建缓存",
  runtime: "原型运行数据",
  staging: "暂存文件",
  backups: "独立备份",
  backup_cache: "备份缓存",
  development: "开发输出",
  unclassified: "其他文件",
};

export default function StorageSettings({ project, onTab, onReturnOrigin }: {
  project: string;
  onTab: (value: string) => void;
  onReturnOrigin?: () => void;
}) {
  return (
    <section className="version-center" aria-label="版本管理">
      <header className="version-heading version-page-heading">
        <div>
          <h1>版本管理</h1>
          <p className="version-page-context">当前项目用量与本机实例备份</p>
        </div>
        {onReturnOrigin && <button type="button" onClick={onReturnOrigin}>返回原页面</button>}
      </header>
      <VersionTabs tab="storage" chooseTab={value => { if (value !== "storage") onTab(value); }} />
      <div id="version-panel" role="tabpanel" aria-labelledby="version-tab-storage">
        <StoragePanel project={project} />
      </div>
    </section>
  );
}

function StoragePanel({ project }: { project: string }) {
  const [summary, setSummary] = useState<Summary>();
  const [backups, setBackups] = useState<Backup[]>([]);
  const [plan, setPlan] = useState<GCPlan>();
  const [restore, setRestore] = useState<Restore>();
  const [job, setJob] = useState<Job>();
  const [schedule, setSchedule] = useState<Schedule>();
  const [projectStorage, setProjectStorage] = useState<ProjectStorage>();
  const [interval, setInterval] = useState(24);
  const [status, setStatus] = useState("");
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const [tick, refresh] = useState(0);
  const catalogPath = "/api/v5/backups";

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    setFailure("");
    setProjectStorage(undefined);
    setSummary(undefined);
    function load<T>(path: string, accept: (value: T) => void) {
      const headers = path === "/api/v5/storage/summary"
        ? { Prefer: tick ? "refresh-storage" : "observed-storage" }
        : path === catalogPath ? { Prefer: "include-schedule" } : undefined;
      void api<T>(path, { ...options, headers }).then(value => {
        if (!controller.signal.aborted) accept(value);
      }, (error: Error) => {
        if (!controller.signal.aborted) setFailure(error.message);
      });
    }
    load<Summary>("/api/v5/storage/summary", setSummary);
    function acceptSchedule(schedule: Schedule) {
      setSchedule(schedule);
      setInterval(schedule.interval_hours);
    }
    load<{ items: Backup[]; schedule?: Schedule }>(catalogPath, records => {
      setBackups(records.items);
      if (records.schedule) acceptSchedule(records.schedule);
      else load<Schedule>(catalogPath + "/schedule", acceptSchedule);
    });
    load<ProjectStorage>("/api/v5/projects/" + encodeURIComponent(project) + "/storage/summary", setProjectStorage);
    return () => controller.abort();
  }, [project, tick]);

  useEffect(() => {
    if (!job || ["succeeded", "failed", "cancelled"].includes(job.state))
      return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      const path =
        "/jobs/" +
        encodeURIComponent(job.id) +
        "?project_id=" +
        encodeURIComponent(project);
      void api<Job>(path, { signal: controller.signal }).then(
        (result) => {
          if (controller.signal.aborted) return;
          setJob(result);
          if (result.state === "succeeded") {
            setStatus("备份已完成，快照已登记。");
            refresh((value) => value + 1);
          } else if (result.error?.message) setFailure(result.error.message);
        },
        (error: Error) => {
          if (!controller.signal.aborted) setFailure(error.message);
        },
      );
    }, 1200);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [job, project]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setFailure("");
    try {
      await action();
    } catch (error) {
      setFailure(error instanceof Error ? error.message : "操作未完成");
    } finally {
      setBusy(false);
    }
  }
  const ongoing =
    job && !["succeeded", "failed", "cancelled"].includes(job.state);
  const planPath = "/api/v5/storage/gc-plans";

  return (
    <section className="version-storage storage-settings" aria-labelledby="storage-settings-title">
      <h2 id="storage-settings-title">存储与备份</h2>
      <p>恢复单个项目请到「历史版本」。这里的备份包含整个实例，恢复时写入新目录。</p>
      <div className="version-actions">
        <button
          type="button"
          onClick={() => {
            setFailure("");
            refresh((value) => value + 1);
          }}
        >
          刷新统计
        </button>
        <span role="status">{status}</span>
      </div>
      {failure && <p role="alert">{failure}</p>}
      {!projectStorage && !failure && <p role="status">正在分批统计项目保留版本…</p>}
          {projectStorage && (
            <p>
              本项目保留版本共引用 {projectStorage.objects} 个唯一对象，逻辑长度{" "}
              {bytes(projectStorage.raw_bytes)}，数据库内联编码{" "}
              {bytes(projectStorage.inline_encoded_bytes)}，外部文件编码{" "}
              {bytes(projectStorage.file_encoded_bytes)}。
            </p>
          )}
      {!summary && failure ? null : !summary ? (
        <p role="status">正在读取存储统计…</p>
      ) : (
        <>
          <h2>本地空间</h2>
          {summary.sampled_at && <p>实例统计采样于 {new Date(summary.sampled_at * 1000).toLocaleString()}，可刷新查看最新占用。</p>}
          {summary.physical_status === "partial" && (
            <p role="status">部分路径暂时无法统计。</p>
          )}
          <div className="version-storage-table">
            <table>
              <thead>
                <tr>
                  <th>类别</th>
                  <th>文件长度</th>
                  <th>文件系统分配量</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(summary.categories).map(([key, area]) => (
                  <tr key={key}>
                    <th scope="row">{labels[key] || key}</th>
                    <td>{bytes(area.file_bytes)}</td>
                    <td>
                      {area.allocated_bytes === null
                        ? "未取得"
                        : bytes(area.allocated_bytes)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="version-muted">小对象的内联内容已计入数据库文件。</p>
        </>
      )}
      <section>
        <h2>对象回收</h2>
        <p className="version-muted">
          已保留版本和进行中的备份会保护其引用对象。
        </p>
        <div className="version-actions">
          <button
            type="button"
            disabled={busy}
            onClick={() =>
              void run(async () => {
                setPlan(await api<GCPlan>(planPath, mutation("POST", {})));
              })
            }
          >
            扫描可回收对象
          </button>
          <button
            type="button"
            disabled={busy || plan?.active_lease ||
              !(summary?.catalog_state.quarantined || plan?.orphan_objects || plan?.staging_directories)}
            onClick={() =>
              void run(async () => {
                const result = await api<{
                  objects: number;
                  encoded_bytes_removed: number;
                  retries_pending: number;
                }>("/api/v5/storage/gc/sweep", mutation("POST", {}));
                setStatus(
                  `已回收 ${result.objects} 项对象或暂存目录，释放 ${bytes(result.encoded_bytes_removed)}。`,
                );
                setPlan(undefined);
                refresh((value) => value + 1);
              })
            }
          >
            回收到期对象
          </button>
        </div>
        {plan && (
          <div className="version-storage-plan">
            <p>
              {plan.active_lease
                ? "正在读取或备份，暂缓回收。"
                : `找到 ${plan.objects} 项可隔离对象，编码长度 ${bytes(plan.encoded_bytes)}。`}
            </p>
            {!!plan.orphan_objects && (
              <p>另有 {plan.orphan_objects} 个未登记对象已过保留期，可回收 {bytes(plan.orphan_encoded_bytes ?? 0)}。</p>
            )}
            {!!plan.staging_directories && (
              <p>另有 {plan.staging_directories} 个已结束的写入暂存目录，可回收 {bytes(plan.staging_bytes ?? 0)}。</p>
            )}
            {plan.objects > 0 && (
              <p>
                计划有效至 {date(plan.expires_at)}。隔离期{" "}
                {plan.quarantine_seconds / 3600} 小时。
              </p>
            )}
            <div className="version-actions">
              <button
                type="button"
                disabled={busy}
                onClick={() => setPlan(undefined)}
              >
                关闭计划
              </button>
              {plan.objects > 0 && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    void run(async () => {
                      const result = await api<{ objects: number }>(
                        planPath + "/" + plan.plan_id + "/apply",
                        mutation("POST", { fingerprint: plan.fingerprint }),
                      );
                      setStatus(`已隔离 ${result.objects} 项对象。`);
                      setPlan(undefined);
                      refresh((value) => value + 1);
                    })
                  }
                >
                  确认隔离
                </button>
              )}
            </div>
          </div>
        )}
      </section>
      <section>
        <div className="version-heading">
          <h2>增量备份</h2>
          <button
            type="button"
            disabled={busy || !!ongoing}
            onClick={() =>
              void run(async () => {
                setJob(
                  await api<Job>(
                    catalogPath,
                    mutation("POST", { project_id: project }),
                  ),
                );
                setStatus("备份已进入任务队列。");
              })
            }
          >
            创建备份
          </button>
        </div>
        {schedule && (
          <form
            className="version-actions"
            onSubmit={(event) => {
              event.preventDefault();
              void run(async () => {
                setSchedule(
                  await api<Schedule>(
                    catalogPath + "/schedule",
                    mutation("PUT", {
                      project_id: project,
                      enabled: true,
                      interval_hours: interval,
                    }),
                  ),
                );
                setStatus("定时备份已启用。");
              });
            }}
          >
            <label>
              备份间隔（小时）{" "}
              <input
                type="number"
                required
                min={1}
                max={720}
                value={interval}
                onChange={(event) =>
                  setInterval(event.currentTarget.valueAsNumber)
                }
              />
            </label>
            <button disabled={busy} type="submit">
              {schedule.enabled ? "更新计划" : "启用定时备份"}
            </button>
            {schedule.enabled && (
              <>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    void run(async () => {
                      setSchedule(
                        await api<Schedule>(
                          catalogPath + "/schedule",
                          mutation("PUT", {
                            project_id: project,
                            enabled: false,
                            interval_hours: schedule.interval_hours,
                          }),
                        ),
                      );
                      setStatus("定时备份已暂停。");
                    })
                  }
                >
                  暂停计划
                </button>
                {schedule.next_run_at && (
                  <span>下次运行 {date(schedule.next_run_at)}</span>
                )}
              </>
            )}
          </form>
        )}
        {ongoing && (
          <div className="version-actions">
            <progress max={100} value={job.progress} aria-label="备份进度" />
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  await api(
                    "/jobs/" +
                      encodeURIComponent(job.id) +
                      "/cancel?project_id=" +
                      encodeURIComponent(project),
                    mutation("POST", {}),
                  );
                })
              }
            >
              取消任务
            </button>
          </div>
        )}
        {backups.length ? (
          <div className="version-storage-table">
            <table>
              <thead>
                <tr>
                  <th>快照时间</th>
                  <th>逻辑大小</th>
                  <th>新增到仓库</th>
                  <th>恢复</th>
                </tr>
              </thead>
              <tbody>
                {backups.map((backup) => (
                  <tr key={backup.id}>
                    <th scope="row">{date(backup.created_at)}</th>
                    <td>{bytes(backup.raw_bytes)}</td>
                    <td>{bytes(backup.added_bytes)}</td>
                    <td>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() =>
                          void run(async () => {
                            setRestore(
                              await api<Restore>(
                                catalogPath +
                                  "/" +
                                  backup.id +
                                  "/restore-plans",
                                mutation("POST", {}),
                              ),
                            );
                          })
                        }
                      >
                        查看恢复计划
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="version-empty">还没有已完成的备份。</p>
        )}
        {restore && (
          <div className="version-storage-plan">
            <h3>恢复到新实例目录</h3>
            <dl>
              <dt>快照 ID</dt>
              <dd>{restore.snapshot_id}</dd>
              <dt>清单 SHA-256</dt>
              <dd>{restore.manifest_sha256}</dd>
              <dt>逻辑空间</dt>
              <dd>{bytes(restore.minimum_logical_bytes)}</dd>
            </dl>
            <button type="button" onClick={() => setRestore(undefined)}>
              关闭
            </button>
          </div>
        )}
      </section>
    </section>
  );
}
