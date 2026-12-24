import { useEffect, useId, useMemo, useRef, useState } from "react";
import { ArrowRight, ListChecks, RefreshCw } from "lucide-react";
import { ApiError, api, apiPage, date, mutation } from "../../web/src/api";
import { matchGraphModules, type GraphGapOverview, type GraphResult, type GraphScope } from "./businessGraph";
import { GraphModuleGroups } from "./GraphModuleGroups";
import type { Route } from "./studioNavigation";
import { TaskTiming } from "./TaskTiming";
import { OutcomeCounts, TaskExecution, type JobOutput } from "./TaskExecution";
import "./ProjectTasks.css";

export type Task = {
  id: string;
  kind: string;
  state: string;
  stage: string;
  created_at: string;
  started_at: string | null;
  updated_at: string;
  progress: number | null;
  can_cancel: boolean;
  can_retry: boolean;
  outcome_counts?: Record<string, number>;
  graph_key?: string;
  run_id?: string;
  automatic_graph?: boolean;
  graph_operation?: "analysis" | "preview" | "update";
  graph_preview_count?: number;
  graph_saved_count?: number;
  source_release_id?: string;
  analysis_set_id?: string;
  preview_id?: string;
  preview_stale?: boolean;
  preview_archived?: boolean;
  diagnostics_restricted?: boolean;
  adopted_revision_id?: string;
  adopted_commit_id?: string;
};

const stateLabels: Record<string, string> = {
  queued: "已排队", running: "执行中", cancelling: "正在取消", retry_wait: "等待重试",
  paused: "已暂停", succeeded: "已完成", cancelled: "已取消", failed: "失败",
};
const stageLabels: Record<string, string> = {
  WAITING_WINDOW: "等待原 Studio 窗口继续",
  GRAPH_EVIDENCE: "正在检索证据", GRAPH_MODEL: "模型生成中", GRAPH_VALIDATE: "正在校验图谱及证据",
  GRAPH_MODEL_UNKNOWN: "模型请求结果未知", AUTHORIZATION_FAILED: "任务授权已变化",
  EXTRACTING: "提取章节事实", MATCHING: "整理事实",
  GRAPH_UPDATING: "正在校验并更新图谱", GRAPH_ADOPTING: "准备保存图谱版本",
  VALIDATE: "校验任务范围", PREPARE: "准备处理", ASSOCIATE: "匹配关联", EXPLAIN: "生成讲解",
  COMPLETE: "已完成", FAILED: "执行中断", CANCELLED: "已停止",
};
const kindLabels: Record<string, string> = {
  graph_evolution_scan: "关联图谱资料分析", graph_generation_preview: "AI 图谱生成", import: "资料导入", import_preview: "导入预检",
  associate_all: "批量关联", reassociation_preview: "重新关联预览", explanation_batch: "批量讲解",
  material_migrate: "资料迁移", version_compare: "版本对比", version_restore: "版本恢复", export: "导出",
  index: "资料索引", knowledge_task: "知识任务", instance_backup: "实例备份",
  document_reference_rebuild: "文档引用检查与修复",
  knowledge_change_prepare: "知识变更准备", knowledge_change_batch_prepare: "批量变更准备",
  knowledge_maintenance_run: "知识维护", generate_documents: "生成文档", suggest_links: "推荐关联",
  detect_drift: "资料变化检查", capture: "运行证据采集", prototype_preview: "原型预览采集",
  historical_vector_index: "固定版本向量索引",
};
const active = new Set(["queued", "running", "cancelling", "retry_wait"]);
const graphOperationLabels = { analysis: "缺口分析", preview: "批量图谱预览", update: "图谱更新" };

export function useTaskPage(
  project: string, query: string, enabled: boolean, poll: boolean, refresh: number, buildProgress = false,
) {
  const key = `${project}/${query}`;
  const [snapshot, setSnapshot] = useState<{
    key: string; rows: Task[]; next: string; error?: string; latest?: Task[];
    activeCount?: number; canAudit?: boolean; graphLabels?: ReadonlyMap<string, string>;
  }>();
  useEffect(() => {
    if (!project || !enabled) return;
    let abort: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout>;
    let stopped = false;
    let buildCheckedAt = -Infinity;
    let buildVisibility: string | undefined;
    let buildRevision: string | undefined;
    let refreshLatest = true;
    let idleDelay = 15000;
    let recentBuildState: string | undefined;

    async function load() {
      if (stopped || document.hidden || abort) return;
      abort = new AbortController();
      const signal = abort.signal;
      let delay = idleDelay;
      try {
        const light = buildProgress && buildVisibility && !refreshLatest &&
          (buildRevision !== undefined || performance.now() - buildCheckedAt < 15000);
        const result = await apiPage<Task[]>(
          `/api/v5/projects/${project}/tasks?${query}${light ? "&include_latest_builds=false" : ""}`, { signal },
        );
        if (!signal.aborted) {
          const latest = Array.isArray(result.meta.latest_builds) ? result.meta.latest_builds as Task[] : undefined;
          const activeCount = typeof result.meta.active_count === "number" ? result.meta.active_count : undefined;
          const graphLabels = result.meta.graph_labels as Record<string, string> | undefined;
          if (activeCount || result.data.some((row) => active.has(row.state))) {
            delay = 2500;
            idleDelay = 15000;
          } else {
            delay = Math.min(idleDelay, 30000);
            idleDelay = 30000;
          }
          const visibility = typeof result.meta.build_visibility === "string" ? result.meta.build_visibility : undefined;
          const revision = typeof result.meta.build_revision === "string" ? result.meta.build_revision : undefined;
          const retainBuilds = !!light && visibility === buildVisibility;
          if (buildProgress) {
            const state = JSON.stringify([activeCount, result.data.filter((row) => row.graph_key).map((row) => [
              row.id, row.state, row.preview_id, row.preview_stale, row.adopted_revision_id,
            ])]);
            const changed = revision === undefined && buildRevision === undefined
              ? state !== recentBuildState : revision !== buildRevision;
            refreshLatest = !retainBuilds && !latest;
            if (light && (!retainBuilds || changed)) {
              refreshLatest = true;
              delay = 0;
            } else if (latest) {
              buildCheckedAt = performance.now();
            }
            buildVisibility = visibility;
            buildRevision = revision;
            recentBuildState = state;
          }
          setSnapshot((previous) => ({
            key, rows: result.data, latest: retainBuilds && previous?.key === key ? previous.latest : latest,
            activeCount, next: result.meta.next_cursor || "", canAudit: result.meta.can_audit_tasks === true,
            graphLabels: graphLabels && new Map(Object.entries(graphLabels)),
          }));
        }
      } catch (error) {
        if (!signal.aborted) {
          idleDelay = delay = Math.min(60000, delay * 2);
          const accessChanged = error instanceof ApiError && [401, 403, 404].includes(error.status);
          if (accessChanged) {
            buildVisibility = undefined;
            buildRevision = undefined;
            refreshLatest = true;
          }
          setSnapshot((previous) => ({
            key, rows: !accessChanged && previous?.key === key ? previous.rows : [],
            next: !accessChanged && previous?.key === key ? previous.next : "",
            latest: !accessChanged && previous?.key === key ? previous.latest : undefined,
            activeCount: !accessChanged && previous?.key === key ? previous.activeCount : undefined,
            canAudit: !accessChanged && previous?.key === key ? previous.canAudit : undefined,
            graphLabels: !accessChanged && previous?.key === key ? previous.graphLabels : undefined,
            error: error instanceof ApiError && error.status === 404 ? "当前服务未提供项目任务入口。"
              : error instanceof Error ? error.message : "任务连接中断",
          }));
        }
      } finally {
        abort = undefined;
        if (!stopped && !document.hidden && poll && !signal.aborted) timer = setTimeout(load, delay);
      }
    }

    function visibility() {
      clearTimeout(timer);
      if (document.hidden) abort?.abort();
      else {
        refreshLatest = true;
        if (abort) timer = setTimeout(load, 100);
        else void load();
      }
    }
    void load();
    document.addEventListener("visibilitychange", visibility);
    return () => {
      stopped = true;
      abort?.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [project, key, query, enabled, poll, refresh, buildProgress]);
  return snapshot?.key === key ? snapshot : undefined;
}

export function RecentProjectTasks({ project }: { project: string }) {
  const result = useTaskPage(project, "active=false&limit=4", true, false, 0);
  if (!result) return <p role="status">正在读取任务…</p>;
  if (result.error) return <p role="status">{result.error}</p>;
  if (!result.rows.length) return <p>当前项目还没有任务记录。</p>;
  return <ol className="dashboard-tasks">
    {result.rows.map((task) => (
      <li key={task.id}>
        <b>{task.graph_operation ? graphOperationLabels[task.graph_operation] : kindLabels[task.kind] || task.kind}</b>
        <span>{stateLabels[task.state] || task.state}</span>
        <time dateTime={task.updated_at}>{date(task.updated_at)}</time>
      </li>
    ))}
  </ol>;
}

export function taskDestination(task: Task): Partial<Route> {
  if (task.automatic_graph && task.analysis_set_id) {
    return { view: "links", reference_tab: "graph-gaps", analysis: task.analysis_set_id, release: "", graph_tab: "", graph_update: task.id };
  }
  if (task.run_id && task.analysis_set_id) {
    return { view: "links", reference_tab: "graph-gaps", analysis: task.analysis_set_id, release: "", graph_tab: "records", graph_run: task.run_id };
  }
  const adopted = Boolean(task.adopted_revision_id && task.source_release_id);
  return {
    view: "business-graph", graph: task.graph_key || "",
    release: adopted || !task.analysis_set_id ? task.source_release_id || "" : "",
    analysis: adopted ? "" : task.analysis_set_id || "",
    graph_job: adopted ? "" : task.id,
    graph_revision: adopted ? task.adopted_revision_id : "",
    scenario: "", panel: "",
  };
}

type JobDetail = {
  kind: string; state: string; stage: string; created_at: string; updated_at: string; progress: number;
  timing?: { started_at?: string; updated_at?: string };
  attempt?: number;
  progress_mode?: string;
  diagnostics_restricted?: boolean;
  outcome_counts?: Record<string, number>;
  error?: { message?: string; code?: string };
  result?: JobOutput;
};

export function TaskDetails({ project, id, navigate, onClose, subject, auditSummary }: {
  project: string; id: string; navigate: (target: Partial<Route>) => void; onClose: () => void; subject?: string;
  auditSummary?: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [result, setResult] = useState<{ job?: JobDetail; error?: string }>();
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);
  useEffect(() => {
    let controller: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout>;
    let stopped = false;
    async function load() {
      if (stopped || document.hidden || controller) return;
      controller = new AbortController();
      const signal = controller.signal;
      let next = 0;
      try {
        const query = new URLSearchParams({ project_id: project, ...(auditSummary && { summary: "true" }) });
        const job = await api<JobDetail>(`/jobs/${id}?${query}`, { signal });
        if (signal.aborted) return;
        setResult({ job });
        if (active.has(job.state)) next = 2500;
      } catch (error) {
        if (signal.aborted) return;
        const restricted = error instanceof ApiError && [401, 403, 404].includes(error.status);
        setResult((previous) => ({
          job: restricted ? undefined : previous?.job,
          error: error instanceof Error ? error.message : "任务详情无法读取。",
        }));
        if (!restricted) next = 10000;
      } finally {
        controller = undefined;
        if (!stopped && next && !document.hidden) timer = setTimeout(load, next);
      }
    }
    function visibility() {
      clearTimeout(timer);
      if (document.hidden) controller?.abort();
      else if (controller) timer = setTimeout(load, 100);
      else void load();
    }
    void load();
    document.addEventListener("visibilitychange", visibility);
    return () => {
      stopped = true;
      controller?.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [id, project, auditSummary, refresh]);

  const job = result?.job;
  const output = !job?.diagnostics_restricted && job?.state === "succeeded" ? job.result : undefined;
  const download = `/api/v1/projects/${project}/exports/${id}/download`;
  const commit = output?.adopted_commit_id || output?.commit_id;
  const from = output?.from;
  const to = output?.to;
  const hasComparison = job?.kind === "version_compare" &&
    !!(from?.release_id || from?.commit_id) && !!(to?.release_id || to?.commit_id);
  const canDownload = job?.kind === "export" && output?.download_url === download &&
    (!output.download_until || Date.parse(output.download_until) >= Date.now());
  return <dialog ref={dialog} className="studio-task-dialog studio-task-detail" aria-labelledby="studio-task-detail-heading"
    onCancel={(event) => { event.preventDefault(); event.stopPropagation(); onClose(); }}>
    <header>
      <h2 id="studio-task-detail-heading">{subject || (job && (kindLabels[job.kind] || job.kind)) || "任务详情"}</h2>
      <button type="button" onClick={onClose}>关闭详情</button>
    </header>
    {!result && <p role="status">正在读取任务详情…</p>}
    {result?.error && <div role="alert"><p>{result.error}</p>
      <button type="button" onClick={() => setRefresh((n) => n + 1)}>重新读取</button></div>}
    {job && <>
      <dl className="studio-task-facts">
        <div><dt>状态</dt><dd>{stateLabels[job.state] || job.state}</dd></div>
        <div><dt>提交时间</dt><dd>{date(job.created_at)}</dd></div>
        {job.timing?.started_at && <div><dt>开始时间</dt><dd>{date(job.timing.started_at)}</dd></div>}
        <div><dt>最近更新</dt><dd>{date(job.updated_at)}</dd></div>
        {!!job.attempt && job.attempt > 1 && <div><dt>尝试次数</dt><dd>{job.attempt}</dd></div>}
        {(active.has(job.state) || job.stage === "WAITING_WINDOW") && stageLabels[job.stage] && <div><dt>当前阶段</dt><dd>{stageLabels[job.stage]}</dd></div>}
      </dl>
      {job.timing?.started_at && active.has(job.state) && <TaskTiming timing={job.timing} state={job.state} elapsedOnly />}
      {active.has(job.state) && job.progress_mode !== "stage_only" && job.progress > 0 &&
        <progress aria-label="任务进度" value={job.progress} max={100} />}
      {job.error && <p className="studio-task-failure" role="status">
        <strong>任务异常</strong> {job.error.message} {job.error.code && <code>{job.error.code}</code>}
      </p>}
      <TaskExecution key={id} project={project} id={id} kind={job.kind} state={job.state}
        updated={job.updated_at} result={job.result} counts={job.outcome_counts} restricted={job.diagnostics_restricted} />
      {canDownload && <a className="studio-task-result" href={download}>下载导出结果 <ArrowRight size={15} /></a>}
      {hasComparison && <button type="button" onClick={() => {
        navigate({ view: "versions", version_tab: "compare", selected_commit: "", selected_release: "",
          from_release: from?.release_id || "", to_release: to?.release_id || "",
          from_commit: from?.release_id ? "" : from?.commit_id || "",
          to_commit: to?.release_id ? "" : to?.commit_id || "" });
        onClose();
      }}>查看版本对比</button>}
      {commit && <button type="button" onClick={() => {
        navigate({ view: "versions", version_tab: "changes", selected_commit: commit });
        onClose();
      }}>查看准确提交</button>}
      {!commit && output?.release_id && <button type="button" onClick={() => {
        navigate({ view: "versions", version_tab: "history", selected_release: output.release_id });
        onClose();
      }}>查看保存版本</button>}
      <details><summary>任务编号</summary><code>{id}</code></details>
    </>}
  </dialog>;
}

export function TaskList({ project, rows, onOpen, onRefresh, onNavigate, graphLabels, table = false }: {
  project: string;
  rows: Task[];
  onOpen: (task: Task) => void;
  onRefresh: () => void;
  onNavigate: (target: Partial<Route>) => void;
  graphLabels?: ReadonlyMap<string, string>;
  table?: boolean;
}) {
  const [detail, setDetail] = useState<{ id: string; message: string }>();
  const [pending, setPending] = useState("");
  const [selected, setSelected] = useState<Task>();
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function interact(task: Task, action: "cancel" | "retry" | "archive") {
    const controller = new AbortController();
    request.current?.abort();
    request.current = controller;
    setPending(task.id);
    setDetail(undefined);
    try {
      if (action === "archive") {
        await api(`/api/v3/projects/${project}/business-graphs/${task.graph_key}/generation/previews/${task.preview_id}`,
          { ...mutation("PATCH", { archived: true }), signal: controller.signal });
      } else {
        await api(`/jobs/${task.id}/${action}?project_id=${project}`,
          { ...mutation("POST", {}), signal: controller.signal });
      }
      onRefresh();
    } catch (error) {
      if (!controller.signal.aborted) setDetail({
        id: task.id, message: error instanceof Error ? error.message : "任务操作失败",
      });
    } finally {
      if (!controller.signal.aborted) setPending("");
    }
  }

  const entries = rows.map((task) => {
    const title = task.graph_key ? graphLabels?.get(task.graph_key) || task.graph_key
      : task.graph_operation ? graphOperationLabels[task.graph_operation] : kindLabels[task.kind] || task.kind;
    const status = task.adopted_revision_id ? "已保存" : task.preview_archived ? "预览已归档"
      : task.preview_stale ? "预览已过期" : task.preview_id ? "预览就绪" : stateLabels[task.state] || task.state;
    const stage = (active.has(task.state) || task.state === "paused") && stageLabels[task.stage];
    const state = <>
      <span className="studio-task-state" data-state={task.state}>{status}</span>
      {stage && stage !== status && <small>{stage}</small>}
      {task.state === "running" && task.started_at && <TaskTiming timing={{ started_at: task.started_at }} state={task.state} elapsedOnly />}
    </>;
    const result = !!(task.graph_preview_count || task.graph_saved_count) && <div className="graph-build-record-result">
      {!!task.graph_preview_count && <small>{task.graph_preview_count} 张预览</small>}
      {!!task.graph_saved_count && <small>已保存 {task.graph_saved_count} 张</small>}
    </div>;
    const message = detail?.id === task.id && <p role="status">{detail.message}</p>;
    const actions = <div className="studio-task-actions">
        {task.graph_key && (task.preview_id || task.can_cancel) && <button type="button" onClick={() => onOpen(task)}>
          {task.adopted_revision_id ? "查看图谱" : task.preview_archived ? "查看归档预览" : task.preview_id ? "查看预览" : "查看进度"}
        </button>}
        {task.analysis_set_id && (task.automatic_graph || task.run_id) &&
          <button type="button" onClick={() => onOpen(task)}>{task.graph_operation === "preview" ? "查看批量结果" :
            task.automatic_graph ? "查看分析结果" : "打开分析记录"}</button>}
        {task.preview_id && !task.adopted_revision_id && !task.preview_archived &&
          <button type="button" disabled={pending === task.id} onClick={() => void interact(task, "archive")}>归档预览</button>}
        {task.can_cancel && <button type="button" disabled={pending === task.id} onClick={() => void interact(task, "cancel")}>取消</button>}
        {task.can_retry && <button type="button" disabled={pending === task.id} onClick={() => void interact(task, "retry")}>重试</button>}
        <button type="button" onClick={() => setSelected(task)}>{task.diagnostics_restricted ? "任务摘要" : task.state === "failed" ? "失败原因" : "任务详情"}</button>
    </div>;
    return table ? <tr key={task.id}>
      <th scope="row">{title}{task.graph_key && <small>单张图谱</small>}</th>
      <td>{state}</td>
      <td>{result || <span className="graph-build-record-empty" aria-label="暂无摘要">—</span>}</td>
      <td><time dateTime={task.created_at}>{date(task.created_at)}</time></td>
      <td>{actions}{message}</td>
    </tr> : <li key={task.id}>
      <div><strong>{title}</strong><small>{task.graph_key ? "图谱构建 · " : ""}{date(task.created_at)}</small></div>
      <div>{state}</div>
      {result}
      <OutcomeCounts counts={task.outcome_counts} kind={task.kind} compact />
      {actions}
      {message}
    </li>;
  });
  return <>
  {!rows.length ? <p className={table ? "graph-build-record-message" : undefined}>当前范围没有任务记录。</p>
    : table ? <div className="graph-build-record-scroll" tabIndex={0} role="region" aria-label="构建记录列表">
      <table className="graph-build-record-table" aria-label="构建记录列表">
        <thead><tr>
          <th scope="col">任务</th><th scope="col">状态</th><th scope="col">结果</th>
          <th scope="col">创建时间</th><th scope="col">操作</th>
        </tr></thead>
        <tbody>{entries}</tbody>
      </table>
    </div> : <ul className="studio-task-list">{entries}</ul>}
  {selected && <TaskDetails project={project} id={selected.id}
    auditSummary={selected.diagnostics_restricted}
    subject={selected.graph_key ? graphLabels?.get(selected.graph_key) || selected.graph_key : undefined}
    navigate={onNavigate} onClose={() => setSelected(undefined)} />}
  </>;
}

export function ProjectTasks({ project, onOpen, onNavigate, openRequest }: {
  project: string; onOpen: (task: Task) => void; onNavigate: (target: Partial<Route>) => void; openRequest: number;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState("active");
  const [refresh, setRefresh] = useState(0);
  const [cursor, setCursor] = useState("");
  const [visibility, setVisibility] = useState("mine");
  const query = new URLSearchParams({ active: String(mode === "active"), ...(cursor && { cursor }),
    ...((mode === "succeeded" || mode === "failed") && { state: mode }),
    ...(visibility === "project" && { visibility }),
  }).toString();
  const summary = useTaskPage(project, "active=true&limit=25", true, true, refresh);
  const usesSummary = mode === "active" && !cursor && visibility === "mine";
  const history = useTaskPage(project, query, open && !usesSummary, !cursor, refresh);
  const snapshot = usesSummary ? summary : history;
  const count = summary?.rows.length || 0;
  const lastOpen = useRef(openRequest);
  useEffect(() => {
    if (lastOpen.current === openRequest) return;
    lastOpen.current = openRequest;
    setMode("active");
    setVisibility("project");
    setCursor("");
    setOpen(true);
    dialog.current?.showModal();
  }, [openRequest]);
  function close() {
    dialog.current?.close();
    setOpen(false);
    trigger.current?.focus();
  }
  return <>
    <button type="button" ref={trigger} className="studio-task-trigger" aria-haspopup="dialog"
      title="项目任务" aria-label={`项目任务${count ? `，${count}${summary?.next ? "以上" : ""}个执行中` : ""}`}
      onClick={() => { setOpen(true); dialog.current?.showModal(); }}>
      <ListChecks size={19} aria-hidden="true" />{count > 0 && <span>{count}{summary?.next ? "+" : ""}</span>}
    </button>
    <dialog ref={dialog} className="studio-task-dialog" aria-labelledby="studio-task-title"
      onCancel={(event) => { event.preventDefault(); close(); }}>
      {open && <>
        <header><h2 id="studio-task-title">项目任务</h2><button type="button" onClick={close}>关闭</button></header>
        <div className="studio-task-actions">
          {summary?.canAudit && <select aria-label="任务范围" value={visibility} onChange={(event) => {
            setVisibility(event.target.value); setCursor("");
          }}><option value="mine">我发起的任务</option><option value="project">项目内任务</option></select>}
          <button type="button" aria-pressed={mode === "active"} onClick={() => { setMode("active"); setCursor(""); }}>执行中</button>
          <button type="button" aria-pressed={mode === "history"} onClick={() => { setMode("history"); setCursor(""); }}>全部任务</button>
          <button type="button" aria-pressed={mode === "succeeded"} onClick={() => { setMode("succeeded"); setCursor(""); }}>已完成</button>
          <button type="button" aria-pressed={mode === "failed"} onClick={() => { setMode("failed"); setCursor(""); }}>失败</button>
          <button type="button" onClick={() => setRefresh((n) => n + 1)}><RefreshCw size={14} /> 刷新</button>
        </div>
        {snapshot?.error && <p role="alert">{snapshot.error}</p>}
        {!snapshot && <p role="status">正在读取任务…</p>}
        {snapshot && <TaskList project={project} rows={snapshot.rows}
          onOpen={(task) => { close(); onOpen(task); }} onRefresh={() => setRefresh((n) => n + 1)}
          onNavigate={(target) => { close(); onNavigate(target); }} />}
        {cursor && <button type="button" onClick={() => setCursor("")}>返回首页</button>}
        {snapshot?.next && <button type="button" onClick={() => setCursor(snapshot.next)}>下一页</button>}
      </>}
    </dialog>
  </>;
}

export function GraphBuildRecords({ project, scope, onOpen, onNavigate }: {
  project: string; scope: GraphScope;
  onOpen: (task: Task) => void; onNavigate: (target: Partial<Route>) => void;
}) {
  const statusId = useId();
  const scopeId = "release_id" in scope ? scope.release_id : scope.analysis_set_id;
  const storageKey = `${project}:${scopeId}:records`;
  const [position, setPosition] = useState<{ cursors: string[]; state: string }>(() => {
    const saved = window.history.state?.vksGraphBuildPosition;
    if (saved?.key === storageKey && ["", "active", "succeeded", "failed"].includes(saved.state)) {
      const cursors = Array.isArray(saved.cursors) ? saved.cursors.filter((value: unknown) => typeof value === "string") : [];
      return { cursors: cursors[0] === "" ? cursors : [""], state: saved.state };
    }
    return { cursors: [""], state: "" };
  });
  const [refresh, setRefresh] = useState(0);
  const { cursors, state } = position;
  const cursor = cursors[cursors.length - 1];
  const query = new URLSearchParams({
    ...scope, graph_only: "true", limit: "25",
    ...(cursor && { cursor }), ...(state === "active" && { active: "true" }),
    ...((state === "failed" || state === "succeeded") && { state }),
  }).toString();
  const snapshot = useTaskPage(project, query, !!scopeId, false, refresh);
  const refreshTasks = () => setRefresh((n) => n + 1);

  function move(next: typeof position) {
    setPosition(next);
    window.history.replaceState({ ...window.history.state, vksGraphBuildPosition: { key: storageKey, ...next } }, "");
  }

  return <section className="graph-build-records" aria-label="构建记录" aria-busy={!snapshot && !!scopeId}>
    <div className="graph-build-record-toolbar">
      <div className="graph-build-record-filter">
        <label htmlFor={statusId}>任务状态</label>
        <select id={statusId} value={state} onChange={(event) => move({ state: event.target.value, cursors: [""] })}>
          <option value="">全部状态</option><option value="active">执行中</option>
          <option value="succeeded">已完成</option><option value="failed">失败</option>
        </select>
      </div>
      <button type="button" onClick={refreshTasks} disabled={!scopeId || !snapshot}>
        <RefreshCw size={15} aria-hidden="true" /> 刷新
      </button>
    </div>
    {snapshot?.error && <p className="graph-build-record-message" role="alert">{snapshot.error}</p>}
    {!snapshot && <p className="graph-build-record-message" role="status">
      {scopeId ? "正在读取构建记录…" : "当前范围没有任务记录。"}
    </p>}
    {snapshot && (snapshot.rows.length > 0 || !snapshot.error) && <TaskList table
      {...{ project, onOpen, onNavigate }} graphLabels={snapshot.graphLabels} rows={snapshot.rows} onRefresh={refreshTasks} />}
    {(snapshot?.rows.length || cursor) && <div className="graph-build-record-pagination">
      <p role="status">第 {cursors.length} 页{snapshot ? ` · 本页 ${snapshot.rows.length} 条` : ""}</p>
      <div>
        <button type="button" disabled={!cursor || !snapshot}
          onClick={() => move({ state, cursors: cursors.slice(0, -1) })}>上一页</button>
        <button type="button" disabled={!snapshot?.next}
          onClick={() => { if (snapshot?.next) move({ state, cursors: [...cursors, snapshot.next] }); }}>下一页</button>
      </div>
    </div>}
  </section>;
}

const emptyGraphModules: GraphGapOverview["modules"] = [];

export function GraphBuildProgress({ project, scope, response, onRetry, onOpen, onNavigate, onGraph }: {
  project: string; scope: GraphScope; response: GraphResult<GraphGapOverview>; onRetry: () => void;
  onOpen: (task: Task) => void; onNavigate: (target: Partial<Route>) => void;
  onGraph: (key: string) => void;
}) {
  const scopeId = "release_id" in scope ? scope.release_id : scope.analysis_set_id;
  const storageKey = `${project}:${scopeId}:progress`;
  const [search, setSearch] = useState(() => {
    const saved = window.history.state?.vksGraphBuildPosition;
    return saved?.key === storageKey ? String(saved.search || "") : "";
  });
  const [refresh, setRefresh] = useState(0);
  function updateSearch(next: string) {
    setSearch(next);
    window.history.replaceState({ ...window.history.state, vksGraphBuildPosition: { key: storageKey, search: next } }, "");
  }
  const query = new URLSearchParams({ ...scope, graph_only: "true", limit: "4", build_summary: "true" }).toString();
  const overview = response.phase === "ready" ? response.data : undefined;
  const snapshot = useTaskPage(project, query, true, true, refresh, true);
  const latest = new Map(snapshot?.latest?.map((row) => [row.graph_key, row]));
  const modules = overview?.modules ?? emptyGraphModules;
  const graphLabels = new Map(modules.map((row) => [row.graph_key, row.module_label]));
  const menuRows = useMemo(() => matchGraphModules(modules, search), [modules, search]);
  const targets = overview?.module_count ?? 0;
  const readable = overview?.available_count ?? 0;
  const refreshTasks = () => setRefresh((n) => n + 1);

  return <section className="graph-build" aria-label="构建进度">
    <div className="graph-build-metrics">
      <div>
        <span>图谱覆盖</span><strong>{overview ? `${readable} / ${targets}` : "—"}</strong>
        {overview && <small>{targets ? `${(readable / targets * 100).toFixed(1)}% 的菜单已有可读图谱` : "当前范围无目标菜单"}</small>}
      </div>
      <div><span>暂无可读图谱</span><strong>{overview ? targets - readable : "—"}</strong></div>
      <div><span>待补资料缺口</span><strong>{overview?.gap_count ?? "—"}</strong></div>
      <div><span>构建执行中</span><strong>{snapshot?.activeCount ?? "—"}</strong></div>
    </div>
    <div className="graph-build-grid">
      <section className="graph-build-panel">
        <div className="graph-build-section-head">
          <h2>菜单与图谱</h2>
          <input aria-label="查找构建菜单" type="search" placeholder="搜索菜单、模块或场景"
            value={search} onChange={(event) => updateSearch(event.target.value)} />
        </div>
        {response.phase === "loading" && <p role="status">正在读取图谱范围…</p>}
        {response.phase === "unavailable" && <p role="status">当前范围无法读取图谱。</p>}
        {response.phase === "failed" && (
          <div className="graph-management-note" role="alert">
            图谱范围暂时无法读取
            <button type="button" onClick={onRetry}>重试</button>
          </div>
        )}
        {overview && (menuRows.length ? <GraphModuleGroups rows={menuRows} label="构建业务分组" filter={search.trim()}
          positionKey={`build:${storageKey}`}
          renderSummary={(rows) => `${rows.filter(({ module }) => module.has_graph).length} / ${rows.length} 张可读`}
          renderRow={({ module }) => {
            const task = latest.get(module.graph_key);
            const dependency = module.dependency_status;
            const gapCount = module.open_gap_count ?? module.gaps.filter(({ status }) => status !== "已核实").length;
            const source = module.source_release_no;
            return <li className="graph-build-module-row" key={module.graph_key}>
              <div className="graph-build-module-label">
                <strong>{module.module_label}</strong>
                {"analysis_set_id" in scope && module.has_graph && source &&
                  <small>来源 · {source.startsWith("graph-source-") ? "图谱资料快照" : source}</small>}
              </div>
              <div className="graph-build-module-status">
                <span className="studio-task-state" data-state={module.has_graph ? "succeeded" : "idle"}>
                  {module.has_graph ? "已有图谱" : "暂无可读图谱"}
                </span>
                {task && <span className="studio-task-state" data-state={task.state}>
                  {task.adopted_revision_id ? "已采用" : task.preview_stale ? "预览已过期" : task.preview_id ? "预览就绪" :
                    stateLabels[task.state] || task.state}
                </span>}
                {dependency && <small>{dependency === "changed" ? "资料有变动" : dependency === "current" ? "引用资料一致" : "无法核对引用资料"}</small>}
                {gapCount > 0 && <small>{gapCount} 处资料缺口</small>}
              </div>
              <div className="graph-build-module-actions">
                <button type="button" onClick={() => onGraph(module.graph_key)}>
                  {module.has_graph ? "查看图谱" : "打开入口"} <ArrowRight size={14} aria-hidden="true" />
                </button>
                {task && (task.preview_id || task.can_cancel) &&
                  <button type="button" onClick={() => onOpen(task)}>{task.adopted_revision_id ? "查看已保存图谱" :
                    task.preview_id ? "查看预览" : "查看任务"}</button>}
              </div>
            </li>;
          }}
        /> : <p>{targets ? "没有匹配的菜单。" : "当前范围没有目标菜单。"}</p>)}
      </section>
      <section className="graph-build-panel">
        <h2>近期图谱任务</h2>
        {snapshot?.error && <p role="alert">{snapshot.error}</p>}
        {!snapshot && <p role="status">正在读取近期任务…</p>}
        {snapshot && <TaskList {...{ project, onOpen, onNavigate, graphLabels }} rows={snapshot.rows}
          onRefresh={refreshTasks} />}
      </section>
    </div>
  </section>;
}
