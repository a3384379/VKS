import type { Focus } from "./GraphMaintenance";
import { useEffect, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { api, mutation } from "../../web/src/api";
import {
  type GraphGenerationAvailability,
  type GraphGenerationPreview,
  type GraphScope,
  type SavedGraph,
} from "./businessGraph";
import { TaskTiming } from "./TaskTiming";
import { parseStudioRoute, type Route } from "./studioNavigation";
import { graphEndpoint, useGraphResource, type GraphGapModule } from "./businessGraph";
import "./BusinessGraphView.css";
import { GraphScenarioPreview } from "./GraphScenarioPreview";

const graphJobStages: Record<string, string> = {
  GRAPH_EVIDENCE: "正在检索证据", GRAPH_MODEL: "模型生成中", GRAPH_VALIDATE: "正在校验图谱及证据",
};
function PreviewScenes({ preview, route }: { preview: GraphGenerationPreview; route: Route }) {
  const [sceneKey, setSceneKey] = useState(preview.added_scenario_keys?.[0] ?? preview.detail[0]?.key);
  const active = preview.detail.find(({ key }) => key === sceneKey);
  return (
    <>
      {preview.detail.length > 1 && (
        <div className="business-graph-generation-scenarios" role="group" aria-label="预览业务场景">
          {preview.detail.map((scene) => (
            <button key={scene.key} type="button" aria-pressed={scene.key === sceneKey}
              onClick={() => setSceneKey(scene.key)}>
              {scene.label}{preview.added_scenario_keys?.includes(scene.key) && <small>{preview.adjusted ? " · 调整" : " · 新增"}</small>}
            </button>
          ))}
        </div>
      )}
      {active && <GraphScenarioPreview scene={active} route={route} />}
    </>
  );
}

export default function BusinessGraphGeneration({
  route,
  endpoint,
  scope,
  status,
  appendRelease,
  appendStatus,
  appendFailed,
  initialJob,
  readReleaseNo,
  focus, smart,
  initialInstruction = "",
  onClose,
  onSaved,
}: {
  route: Route;
  endpoint: string;
  scope: GraphScope;
  status?: GraphGenerationAvailability;
  appendRelease?: string;
  appendStatus?: GraphGenerationAvailability;
  appendFailed: boolean;
  initialJob?: string;
  readReleaseNo?: string;
  initialInstruction?: string;
  focus?: Focus;
  smart?: () => void;
  onClose: () => void;
  onSaved: (saved: SavedGraph) => void;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const result = useRef<HTMLElement>(null);
  const pending = useRef<AbortController | null>(null);
  const retry = useRef<{ input: string; key: string } | null>(null);
  const [jobId, setJobId] = useState(initialJob || "");
  const [jobStage, setJobStage] = useState("");
  const [jobScope, setJobScope] = useState<GraphScope>();
  const [automatic, setAutomatic] = useState(!!smart);
  const [operation, setOperation] = useState<"append" | "replace">(appendRelease ? "append" : "replace");
  const [instruction, setInstruction] = useState(initialInstruction);
  const [preview, setPreview] = useState<GraphGenerationPreview>();
  const [jobPreview, setJobPreview] = useState<{ archived: boolean; adopted: boolean }>();
  const [replacement, setReplacement] = useState(false);
  const [busy, setBusy] = useState<"preview" | "save" | "archive" | "restore">();
  const [runningSince, setRunningSince] = useState("");
  const [error, setError] = useState<{ phase: NonNullable<typeof busy>; message: string }>();
  const isAppend = operation === "append";
  const currentStatus = isAppend ? appendStatus : status;
  const canGenerate = currentStatus?.can_generate && (!isAppend || currentStatus.has_existing_graph);
  const currentScope = jobScope || (isAppend && appendRelease ? { release_id: appendRelease } : scope);
  const background = currentStatus?.execution_mode === "background";
  const needsReplacement = !!preview && !isAppend && (!!appendRelease || preview.has_existing_graph);
  const addedCount = preview?.added_scenario_keys?.length ?? 0;
  const releaseLabel = (value?: string) => value?.startsWith("graph-source-") ? "图谱资料快照" : value;
  const sourceReleaseNo = preview?.release_no || (isAppend ? readReleaseNo : status?.release_no);
  const inPlaceMutation = !!busy && busy !== "preview";

  function changeOperation(next: typeof operation) {
    setAutomatic(false);
    if (operation === next || pending.current || jobId) return;
    setOperation(next);
    if (initialInstruction && instruction === initialInstruction) setInstruction("");
    setJobScope(undefined);
    setPreview(undefined);
    setJobPreview(undefined);
    setReplacement(false);
    setError(undefined);
  }

  useEffect(() => {
    const node = modal.current;
    node?.showModal();
    return () => {
      pending.current?.abort();
      node?.close();
    };
  }, []);

  useEffect(() => {
    if (preview) result.current?.focus();
  }, [preview]);

  useEffect(() => {
    if (!jobId) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let loading = false;

    async function check() {
      if (document.hidden || controller.signal.aborted || loading) return;
      loading = true;
      try {
        const job = await api<{
          state: string; stage: string; timing?: { started_at?: string };
          result?: { preview_id: string; source_release_id: string; analysis_set_id?: string; operation: "append" | "replace"; preview_stale?: boolean; preview_recoverable?: boolean; preview_archived?: boolean; adopted_revision_id?: string };
          error?: { message: string };
        }>(`/jobs/${jobId}?project_id=${route.project}`, { signal: controller.signal });
        setJobStage(job.stage);
        if (job.timing?.started_at) setRunningSince(job.timing.started_at);
        if (job.result && (job.state === "succeeded" || job.result.preview_stale || job.result.preview_recoverable)) {
          const info = job.result;
          const generated = await api<GraphGenerationPreview>(`${endpoint}/previews/${info.preview_id}`,
            { signal: controller.signal });
          setOperation(info.operation);
          setJobScope(info.analysis_set_id ? { analysis_set_id: info.analysis_set_id } : { release_id: info.source_release_id });
          setPreview(generated);
          setJobPreview({ archived: !!info.preview_archived, adopted: !!info.adopted_revision_id });
          setJobId("");
          setError(undefined);
        } else if (!["queued", "running", "retry_wait", "cancelling"].includes(job.state)) {
          setError({ phase: "preview", message: job.error?.message || "任务已取消或暂停。" });
          setJobId("");
        } else {
          setError(undefined);
          timer = setTimeout(check, 2200);
        }
      } catch (cause) {
        if (!controller.signal.aborted) {
          setError({ phase: "preview", message: cause instanceof Error ? cause.message : "暂时无法读取任务。" });
          timer = setTimeout(check, 10000);
        }
      } finally {
        loading = false;
      }
    }

    function visibility() {
      clearTimeout(timer);
      if (!document.hidden) void check();
    }
    void check();
    document.addEventListener("visibilitychange", visibility);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [endpoint, jobId, route.project]);

  async function run(phase: NonNullable<typeof busy>) {
    if (pending.current || jobId || (phase === "preview" && (!canGenerate || (isAppend && !instruction.trim())))) return;
    if (phase === "save" && (!preview || preview.stale || jobPreview?.archived || (needsReplacement && !replacement))) return;
    if ((phase === "archive" || phase === "restore") && (!preview || !jobPreview || jobPreview.adopted)) return;
    const target = focus ? { scene_key: focus.scene_key, node_key: focus.node_key } : {};
    const controller = new AbortController();
    pending.current = controller;
    setBusy(phase);
    setError(undefined);
    if (phase === "preview") {
      setRunningSince(new Date().toISOString());
      setReplacement(false);
      setPreview(undefined);
      setJobPreview(undefined);
    }
    try {
      if (phase === "save" && preview) {
        const saved = await api<SavedGraph>(`${endpoint}/confirm`, {
          ...mutation("POST", { ...currentScope, preview_id: preview.preview_id, replace_existing: needsReplacement && replacement }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) onSaved({ ...saved, scenario_key: preview.added_scenario_keys?.[0] });
      } else if ((phase === "archive" || phase === "restore") && preview) {
        const archived = phase === "archive";
        await api(`${endpoint}/previews/${preview.preview_id}`, {
          ...mutation("PATCH", { archived }), signal: controller.signal,
        });
        if (!controller.signal.aborted) {
          setJobPreview({ archived, adopted: false });
          if (archived) onClose();
        }
      } else if (background) {
        const input = JSON.stringify({ ...(isAppend && appendRelease ? { release_id: appendRelease } : scope),
          operation, ...target, instruction: instruction.trim() });
        if (!retry.current || retry.current.input !== input) retry.current = { input, key: crypto.randomUUID() };
        const queued = await api<{ job_id: string }>(`${endpoint}/jobs`, {
          method: "POST", body: input, headers: { "Idempotency-Key": retry.current.key }, signal: controller.signal,
        });
        retry.current = null;
        setJobStage("");
        setJobId(queued.job_id);
      } else {
        const generated = await api<GraphGenerationPreview>(endpoint, {
          ...mutation("POST", { ...currentScope, operation, ...target, instruction: instruction.trim() }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) {
          if (isAppend && generated.release_id !== appendRelease)
            throw new Error("新增预览的知识版本已变化，请重新打开图谱。");
          if (isAppend && !generated.added_scenario_keys?.length)
            throw new Error("这次没有生成可追加的场景，请重新生成预览。");
          setPreview(generated);
        }
      }
    } catch (cause) {
      if (!controller.signal.aborted)
        setError({ phase, message: cause instanceof Error ? cause.message : "操作未完成，请重试。" });
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(undefined);
    }
  }

  return (
    <dialog
      className="business-graph-generation"
      data-has-preview={!!preview}
      ref={modal}
      aria-labelledby="business-graph-generation-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!inPlaceMutation) onClose();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") event.stopPropagation();
      }}
    >
      <header>
        <div>
          <h2 id="business-graph-generation-title">{focus ? "AI 调整" + (focus.node_key ? "节点" : "场景") : "AI 图谱生成"}</h2>
          {sourceReleaseNo && (
            <p>
              生成依据 <b>{releaseLabel(sourceReleaseNo)}</b>
              {!isAppend && readReleaseNo && sourceReleaseNo !== readReleaseNo && <> · 当前查看 <b>{releaseLabel(readReleaseNo)}</b></>}
            </p>
          )}
          {!initialJob && currentStatus?.can_generate &&
            <p>{background ? "后台生成" : "当前窗口生成"}</p>}
          <p>{automatic ? "根据当前资料补充场景、规则和数据变化，预览后再保存。" : preview?.adjusted && !focus ? "仅调整所选范围。预览展示业务内容，采用后仍优先显示人工文字。" : focus
            ? "仅调整「" + focus.title + "」。预览展示业务内容，采用后仍优先显示人工文字。"
            : isAppend ? "在当前知识版本中保留原有场景，添加新的业务流程。" : appendRelease
            ? "采用新图谱后，目标版本只会显示本次生成的场景。" : "查看预览后保存为模块图谱。"}</p>
        </div>
        <button type="button" aria-label="关闭图谱生成" onClick={onClose} disabled={inPlaceMutation}>×</button>
      </header>
      <form
        aria-busy={!!busy}
        onSubmit={(event) => {
          event.preventDefault();
          if (automatic) smart?.(); else void run("preview");
        }}
      >
        {!initialJob && !focus && appendRelease && (
          <div className="business-graph-generation-scenarios business-graph-generation-modes" role="group" aria-label="图谱生成方式">
            {smart && <button type="button" disabled={!!busy || !!jobId} aria-pressed={automatic}
              onClick={() => { setAutomatic(true); setPreview(undefined); setError(undefined); }}>智能完善</button>}
            <button type="button" disabled={!!busy || !!jobId} aria-pressed={!automatic && isAppend} onClick={() => changeOperation("append")}>新增场景</button>
            <button type="button" disabled={!!busy || !!jobId} aria-pressed={!automatic && !isAppend} onClick={() => changeOperation("replace")}>替换整张图谱</button>
          </div>
        )}
        {!automatic && !initialJob && !canGenerate && <p role="status">{currentStatus?.reason ?? (isAppend
          ? appendFailed ? "无法读取当前版本的生成状态，请关闭后重试。" : currentStatus
            ? "此版本暂无可追加的图谱。" : "正在检查当前版本是否可新增场景。"
          : "无法获取生成版本的可用状态。")}</p>}
        {!automatic && !initialJob && <label className="business-graph-generation-instruction">
          {focus ? "希望如何调整？" : isAppend ? "要新增的业务场景" : "生成方向（可选）"}
          <textarea
            autoFocus
            required={isAppend}
            disabled={!!busy || !!jobId}
            value={instruction}
            onChange={(event) => { setInstruction(event.target.value); setPreview(undefined); }}
            rows={3}
            maxLength={2000}
            placeholder={focus ? "输入调整要求，业务事实仍需有原文支持。" : isAppend ? "填写要补充的流程或业务场景。" : "可指定业务规则、流程或异常分支。"}
          />
        </label>}
        <div className="business-graph-generation-actions">
          {focus && !initialJob && !busy && !jobId && (focus.node_key
            ? ["精简描述", "补充规则", "核对业务逻辑"] : ["精简流程", "补充遗漏", "梳理异常", "重新生成"])
            .map(text => <button type="button" key={text} onClick={() => {
              setInstruction(text); setPreview(undefined);
            }}>{text}</button>)}
          {automatic && <button className="primary">生成预览</button>}
          {!automatic && !initialJob && <button className={preview ? undefined : "primary"} disabled={!!busy || !!jobId || !canGenerate || (isAppend && !instruction.trim())}>
            <Sparkles size={15} aria-hidden="true" />
            {preview ? "重新生成预览" : "生成图谱预览"}
          </button>}
          {jobId && <span role="status">
            {graphJobStages[jobStage] || "任务排队中"} · 可收起后从项目任务找回
            <small><code>{jobId}</code></small>
            {runningSince && <TaskTiming timing={{ started_at: runningSince }} state="running" elapsedOnly />}
          </span>}
          {busy === "preview" && (
            <span role="status">
              正在等待图谱预览，完整结果生成后一次性显示。
              <TaskTiming timing={{ started_at: runningSince }} state="running" elapsedOnly />
            </span>
          )}
        </div>
        {error?.phase === "preview" && <p className="business-graph-generation-error" role="alert">{error.message}</p>}
      </form>
      {preview && (
        <section ref={result} tabIndex={-1} className="business-graph-generation-preview" aria-label="图谱预览">
          <h3>{preview.title}</h3>
          {jobPreview?.archived && <p role="status">此预览已归档</p>}
          {preview.stale && <p role="status">生成依据已变化。此预览可回读，请以当前版本重新生成后采用。</p>}
          <p>{releaseLabel(preview.release_no)} · {focus || preview.adjusted ? "仅调整选定内容" : isAppend
            ? `保留原有 ${preview.scenarios.length - addedCount} 个场景 · 新增 ${addedCount} 个场景`
            : `${preview.scenarios.length} 个业务场景`} · {preview.step_count} 个步骤</p>
          <PreviewScenes
            key={preview.preview_id}
            preview={preview}
            route={{ ...route, analysis: "", release: preview.release_id }}
          />
          {preview.gaps.length > 0 && (
            <section className="business-graph-gaps" aria-label="资料缺口">
              <h3>资料缺口</h3>
              <ul>{preview.gaps.map(({ question, missing_evidence }, index) => (
                <li key={index}><b>{question}</b><span>{missing_evidence}</span></li>
              ))}</ul>
            </section>
          )}
        </section>
      )}
      <footer>
        {error && error.phase !== "preview" && <p className="business-graph-generation-error" role="alert">{error.message}</p>}
        {needsReplacement && !jobPreview?.archived && (
          <label>
            <input type="checkbox" checked={replacement} disabled={!!busy}
              onChange={(event) => setReplacement(event.target.checked)} />
            {preview?.has_existing_graph ? "确认替换此版本的已有图谱" : `确认采用此预览作为 ${releaseLabel(preview?.release_no)} 的模块图谱`}
          </label>
        )}
        <div className="business-graph-generation-actions">
          <button type="button" onClick={onClose} disabled={inPlaceMutation}>关闭</button>
          {preview && jobPreview && !jobPreview.adopted && (
            <button type="button" disabled={!!busy} onClick={() => void run(jobPreview.archived ? "restore" : "archive")}>
              {jobPreview.archived ? "恢复待处理" : "归档预览"}
            </button>
          )}
          {preview && !jobPreview?.archived && (
            <button type="button" className="primary" disabled={!!busy || preview.stale || (needsReplacement && !replacement)}
              onClick={() => void run("save")}>
              {busy === "save" ? "正在保存…" : focus || preview.adjusted ? "采用修改" : isAppend ? "保存新增场景" : preview.has_existing_graph ? "替换图谱" : "保存图谱"}
            </button>
          )}
        </div>
      </footer>
    </dialog>
  );
}

export function ModuleGraphGeneration({ project, module, scope, onClose, onSaved, smart }: {
  smart?: () => void;
  project: string;
  module: GraphGapModule;
  scope: GraphScope;
  onClose: () => void;
  onSaved: (saved: SavedGraph) => void;
}) {
  const endpoint = `${graphEndpoint(project)}/${encodeURIComponent(module.graph_key)}/generation`;
  const release = module.has_graph ? module.source_release_id || module.release_id : undefined;
  const status = useGraphResource<GraphGenerationAvailability>(`${endpoint}?${new URLSearchParams(scope)}`, endpoint);
  const append = useGraphResource<GraphGenerationAvailability>(release
    ? `${endpoint}?${new URLSearchParams({ release_id: release })}` : "", endpoint);
  const route = { ...parseStudioRoute(location.hash).route, project, graph: module.graph_key };
  return <BusinessGraphGeneration smart={smart} route={route} scope={scope} endpoint={endpoint}
    status={status.phase === "ready" ? status.data : undefined} appendRelease={release}
    appendStatus={append.phase === "ready" ? append.data : undefined}
    appendFailed={append.phase === "failed" || append.phase === "unavailable"}
    initialInstruction={release ? "识别本模块尚未独立展开的业务动作，分别补充有原文依据的办理流程、条件分支、异常回查和数据变化。" : ""}
    readReleaseNo={module.source_release_no || module.release_no} onClose={onClose} onSaved={onSaved} />;
}
