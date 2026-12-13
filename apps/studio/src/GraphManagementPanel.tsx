import BusinessGraphOfflineReplay from "./BusinessGraphOfflineReplay";
import BusinessGraphDiscovery from "./BusinessGraphDiscovery";
import BusinessGraphIssues from "./BusinessGraphIssues";
import BusinessGraphEvolution from "./BusinessGraphEvolution";
import { GraphBuildProgress, GraphBuildRecords, type Task } from "./ProjectTasks";
import { api, mutation } from "../../web/src/api";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Upload } from "lucide-react";
import {
  graphDestination,
  type GraphGapOverview,
  type GraphResult,
  type GraphScope,
} from "./businessGraph";
import type { Route } from "./studioNavigation";
import "./GraphManagementPanel.css";

type AdoptionPreview = {
  eligible: number;
  eligible_graph_keys?: string[];
  skipped: string[];
  fingerprint: string;
  empty_workspace: boolean;
  backup_verification?: { status: keyof typeof backupMessages; created_at?: string };
};
const backupMessages = {
  owner_only: "备份校验结果由实例所有者查看。",
  no_backup: "尚无已登记的实例备份。",
  failed: "最近一次实例备份的清单校验未通过，请检查备份设置和仓库。",
  verified: "最近一次实例备份的清单校验通过。",
};

export default function GraphManagementPanel({
  project,
  projectName,
  scope,
  response,
  onRetry,
  diagnostic,
  taskRecord,
  discoveryRun,
  onCloseDiscovery,
  onImport,
  canAdopt,
  onAdopted,
  onTask,
  tab,
  onTab,
  onNavigate,
  onOpen,
  children,
}: {
  project: string;
  projectName: string;
  scope: GraphScope;
  response: GraphResult<GraphGapOverview>;
  onRetry: () => void;
  diagnostic: boolean;
  taskRecord?: { id: string; started?: string | null; onReturn: () => void };
  discoveryRun: string;
  onCloseDiscovery: () => void;
  onImport?: () => void;
  canAdopt: boolean;
  onAdopted: () => void;
  tab: "" | "progress" | "records";
  onTab: (tab: "" | "progress" | "records") => void;
  onNavigate: (target: Partial<Route>) => void;
  onTask: (task: Task) => void;
  onOpen: (destination: Partial<Route>) => void;
  children?: ReactNode;
}) {
  const key = `${project}:${new URLSearchParams(scope)}`;
  const [showEvidence, setShowEvidence] = useState(false);
  const [showIssues, setShowIssues] = useState(false);
  const [showDiscovery, setShowDiscovery] = useState(false);
  const [showReplay, setShowReplay] = useState(false);
  const [adoption, setAdoption] = useState<AdoptionPreview>();
  const [adoptionBusy, setAdoptionBusy] = useState(false);
  const [adoptionError, setAdoptionError] = useState("");
  const adoptionRequest = useRef<AbortController | undefined>(undefined);
  const adoptionPath = `/api/v5/projects/${encodeURIComponent(project)}/graphs/adoption`;
  const overview = response.phase === "ready" ? response.data : undefined;
  const canAnalyze = overview?.can_analyze ?? canAdopt;
  const scopeLabel = "release_id" in scope
    ? ["历史版本（只读）", overview?.release_no].filter(Boolean).join(" · ")
    : taskRecord ? "任务记录" : "当前工作区";

  useEffect(() => () => adoptionRequest.current?.abort(), []);

  async function adopt() {
    const controller = new AbortController();
    adoptionRequest.current = controller;
    const { signal } = controller;
    setAdoptionBusy(true);
    setAdoptionError("");
    try {
      if (adoption) {
        await api(adoptionPath, { ...mutation("POST", { fingerprint: adoption.fingerprint }), signal });
        setAdoption(undefined);
        onAdopted?.();
      } else {
        setAdoption(await api<AdoptionPreview>(`${adoptionPath}?verify_backup=true`, { signal }));
      }
    } catch (error) {
      if (!signal.aborted && !(error instanceof DOMException && error.name === "AbortError")) {
        setAdoptionError(error instanceof Error ? error.message : "暂时无法接入图谱。");
      }
    } finally {
      if (adoptionRequest.current === controller) {
        adoptionRequest.current = undefined;
        setAdoptionBusy(false);
      }
    }
  }

  return (
    <section className="graph-management" aria-labelledby="graph-management-heading">
      {showReplay && (overview?.can_replay || response.phase === "loading") && <BusinessGraphOfflineReplay project={project}
        onClose={() => setShowReplay(false)} onApplied={() => onAdopted?.()} />}
      {showEvidence && canAnalyze && "analysis_set_id" in scope && <BusinessGraphEvolution
        project={project} analysis={scope.analysis_set_id} onClose={() => setShowEvidence(false)} />}
      {showIssues && <BusinessGraphIssues project={project} onClose={() => setShowIssues(false)}
        analysis={canAdopt && "analysis_set_id" in scope ? scope.analysis_set_id : undefined} />}
      {(showDiscovery || discoveryRun) && canAnalyze && "analysis_set_id" in scope && (
        <BusinessGraphDiscovery key={discoveryRun || "discover"} project={project} analysis={scope.analysis_set_id}
          initialRun={discoveryRun} modules={overview?.modules || []} onClose={() => {
            setShowDiscovery(false);
            if (discoveryRun) onCloseDiscovery?.();
          }}
          onOpenTarget={(target) => {
            const module = overview?.modules.find((item) => item.graph_key === target.graph_key);
            if (!overview || !module) return;
            setShowDiscovery(false);
            const destination = graphDestination(overview, module, target.scenario_key);
            onOpen({ ...destination, step: target.step_key });
          }}
          onOpenScene={(menu, scenario) => {
            setShowDiscovery(false);
            onOpen({
              view: "business-graph", release: "", analysis: scope.analysis_set_id,
              graph: menu.graph_key, package: menu.package_key, scenario, panel: "flow",
              step: "", edge: "", effect: "", impact: "",
            });
          }} />
      )}
      <header className="graph-management-heading">
        <div>
          <h1 id="graph-management-heading">图谱管理</h1>
          <p>{projectName} · {scopeLabel}</p>
        </div>
        <div className="graph-management-actions">
          {diagnostic && canAnalyze && "analysis_set_id" in scope && (
            <>
              <button type="button" onClick={() => setShowEvidence(true)}>项目证据</button>
              <button type="button" onClick={() => setShowDiscovery(true)}>项目发现</button>
            </>
          )}
          {diagnostic && overview?.can_replay && <button type="button" onClick={() => setShowReplay(true)}>重放离线修订</button>}
          {diagnostic && <button type="button" onClick={() => setShowIssues(true)}>业务问题</button>}
          {onImport && <button type="button" onClick={onImport}>
            <Upload size={16} aria-hidden="true" /> 导入图谱
          </button>}
        </div>
      </header>
      <nav className="graph-management-tabs" aria-label="图谱管理分类">
        {([["", "业务完整性"], ["progress", "构建进度"], ["records", "构建记录"]] as const).map(([value, label]) =>
          <button type="button" key={value} aria-current={tab === value ? "page" : undefined}
            onClick={() => { if (tab !== value) onTab(value); }}>{label}</button>)}
      </nav>
      {taskRecord && (
        <div className="graph-task-context" role="region" aria-label="正在查看任务记录">
          <div>
            <strong>正在查看任务记录 · {taskRecord.started
              ? <time dateTime={taskRecord.started}>{new Date(taskRecord.started).toLocaleString("zh-CN", { hour12: false })}</time>
              : taskRecord.id.slice(0, 8)}</strong>
            <p>任务结果保留当时的内容。下方模块来自当前工作区，可直接勾选后分析或生成新预览。</p>
          </div>
          <button type="button" onClick={taskRecord.onReturn}>返回图谱管理</button>
        </div>
      )}
      {tab === "records" && <GraphBuildRecords key={`${key}:records`} project={project} scope={scope}
        onOpen={onTask} onNavigate={onNavigate} />}
      {tab === "progress" && <GraphBuildProgress key={`${key}:progress`} project={project} scope={scope} response={response} onRetry={onRetry}
        onOpen={onTask}
        onNavigate={onNavigate}
        onGraph={(key) => {
          const module = overview?.modules.find((item) => item.graph_key === key);
          if (overview && module) onOpen(graphDestination(overview, module));
        }} />}
      {diagnostic && !tab && canAdopt && overview && "analysis_set_id" in scope && !overview.versioned && (
        <section className="graph-management-note" aria-label="接入版本管理">
          <p>启用版本化后可应用图谱建议。</p>
          {adoption ? <>
            <p>{adoption.empty_workspace ? "可以初始化版本化图谱并保存第一个场景。" : `可接入 ${adoption.eligible} 张，待核对 ${adoption.skipped.length} 张。`}</p>
            {!!adoption.eligible_graph_keys?.length && <details>
              <summary>查看接入范围</summary>
              <ul>{adoption.eligible_graph_keys.map((key) => <li key={key}>
                {overview.modules.find((module) => module.graph_key === key)?.module_label || key}
              </li>)}</ul>
            </details>}
            {adoption.skipped.length > 0 && <details>
              <summary>查看待核对项</summary>
              <ul>{adoption.skipped.map((key) => <li key={key}>
                {overview.modules.find((module) => module.graph_key === key)?.module_label || key}
              </li>)}</ul>
            </details>}
            {adoption.backup_verification && <p>
              {backupMessages[adoption.backup_verification.status]}
              {adoption.backup_verification.created_at && <>备份时间 <time dateTime={adoption.backup_verification.created_at}>
                {new Date(adoption.backup_verification.created_at).toLocaleString("zh-CN")}
              </time></>}
            </p>}
            <button type="button" disabled={adoptionBusy || !(adoption.eligible || adoption.empty_workspace)} onClick={() => void adopt()}>
              {adoption.empty_workspace ? "初始化版本化图谱" : "接入并保存记录"}
            </button>
            <button type="button" disabled={adoptionBusy} onClick={() => setAdoption(undefined)}>返回预检</button>
          </> : <button type="button" disabled={adoptionBusy} onClick={() => void adopt()}>预检并接入版本管理</button>}
          {adoptionBusy && <p role="status">正在核对图谱与工作区…</p>}
          {adoptionError && <p role="alert">{adoptionError}</p>}
        </section>
      )}
      {children}
    </section>
  );
}
