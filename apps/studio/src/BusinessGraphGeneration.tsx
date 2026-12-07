import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { api, mutation } from "../../web/src/api";
import {
  type GraphEvidence,
  type GraphGenerationAvailability,
  type GraphGenerationPreview,
  type GraphScope,
  type GraphScenario,
  type GraphStep,
  type SavedGraph,
} from "./businessGraph";
import { TaskTiming } from "./TaskTiming";
import { exactLocationUrl, type Route } from "./studioNavigation";

const graphJobStages: Record<string, string> = {
  GRAPH_EVIDENCE: "正在检索证据", GRAPH_MODEL: "模型生成中", GRAPH_VALIDATE: "正在校验图谱及证据",
};
const operations = { read: "读取", create: "新建", update: "更新", derive: "衍生", delete: "删除" };
const BusinessGraphCanvas = lazy(() => import("./BusinessGraphCanvas"));

function EvidenceLinks({ evidence, route }: { evidence: GraphEvidence[]; route: Route }) {
  return (
    <ul>
      {evidence.map((source) => (
        <li key={source.key}>
          <a href={exactLocationUrl(route, {
            view: "documents", doc: source.document_revision_id,
            section: source.section_revision_id, reader: "standard",
          })} target="_blank" rel="noopener noreferrer">
            {source.document_label} · {source.label}
          </a>
          {source.claim && <small>{source.claim}</small>}
        </li>
      ))}
    </ul>
  );
}

function ScenarioText({ scene, route }: { scene: GraphScenario; route: Route }) {
  const steps = new Map(scene.steps.map((step) => [step.key, step]));
  const modules = new Map(scene.modules.map((module) => [module.key, module.label]));
  const objects = new Map(scene.data_objects.map((object) => [object.key, object.label]));
  const mainSteps = new Set(scene.main_path);
  const branchSteps = scene.steps.filter((step) => !mainSteps.has(step.key));

  function renderStep(step: GraphStep) {
    return (
      <li key={step.key}>
        <b>{step.label}</b>
        <small>{modules.get(step.module_key)}</small>
        <p>{step.action}</p>
      </li>
    );
  }

  return (
    <details className="business-graph-generation-scenario">
      <summary>流程文字明细</summary>
      <h5>主路径</h5>
      <ol>
        {scene.main_path.map((key) => steps.get(key)).filter((step) => step !== undefined).map(renderStep)}
      </ol>
      {branchSteps.length > 0 && (
        <>
          <h5>分支步骤</h5>
          <ul>{branchSteps.map(renderStep)}</ul>
        </>
      )}
      {scene.transitions.length > 0 && (
        <>
          <h5>流转条件</h5>
          <ul>
            {scene.transitions.map((link) => (
              <li key={link.key}>
                <b>{steps.get(link.from_step)?.label} → {steps.get(link.to_step)?.label}</b>
                <p>{link.condition}</p>
                {link.outcome && <small>{link.outcome}</small>}
              </li>
            ))}
          </ul>
        </>
      )}
      {scene.effects.length > 0 && (
        <>
          <h5>数据变化</h5>
          <ul>
            {scene.effects.map((effect) => (
              <li key={effect.key}>
                <b>{operations[effect.operation]} {objects.get(effect.object_key)}</b>
                <small>{steps.get(effect.step_key)?.label} · {effect.timing}</small>
                <p>{[effect.before, effect.after].filter(Boolean).join(" → ")}</p>
                {effect.condition && <small>{effect.condition}</small>}
              </li>
            ))}
          </ul>
        </>
      )}
      {scene.evidence.length > 0 && (
        <>
          <h5>依据章节</h5>
          <EvidenceLinks evidence={scene.evidence} route={route} />
        </>
      )}
    </details>
  );
}

function ScenarioPreview({ scene, route }: { scene: GraphScenario; route: Route }) {
  const [selection, setSelection] = useState({
    step: scene.steps.find(({ key }) => key === scene.start_step)?.key || scene.steps[0]?.key || "",
    edge: "",
  });
  const step = scene.steps.find(({ key }) => key === selection.step);
  const edge = scene.transitions.find(({ key }) => key === selection.edge);
  const module = step && scene.modules.find(({ key }) => key === step.module_key);
  const idToLabel = (id: string) => scene.steps.find(({ key }) => key === id)?.label || id;
  const evidence = scene.evidence.filter(({ key }) => (edge || step)?.evidence_keys?.includes(key));

  return (
    <div className="business-graph-generation-flow">
      <h4>{scene.label}</h4>
      <p>{scene.applicability}</p>
      <Suspense fallback={<p role="status">正在载入流程画布…</p>}>
        <BusinessGraphCanvas
          scene={scene}
          stepKey={selection.step}
          edgeKey={selection.edge}
          effectKey=""
          impactKey=""
          showImpacts={false}
          readableStart
          onSelectStep={(key) => setSelection({ step: key, edge: "" })}
          onSelectEdge={(key) => setSelection({ step: "", edge: key })}
        />
      </Suspense>
      {(step || edge) && (
        <section className="business-graph-generation-selection" aria-label="预览选中项">
          <h5>{edge ? `${idToLabel(edge.from_step)} → ${idToLabel(edge.to_step)}` : step?.label}</h5>
          {module && <small>{module.label}</small>}
          <p>{edge?.condition || step?.action}</p>
          {edge?.outcome && <p>{edge.outcome}</p>}
          {evidence.length > 0 && <EvidenceLinks evidence={evidence} route={route} />}
        </section>
      )}
      <ScenarioText scene={scene} route={route} />
    </div>
  );
}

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
              {scene.label}{preview.added_scenario_keys?.includes(scene.key) && <small> · 新增</small>}
            </button>
          ))}
        </div>
      )}
      {active && <ScenarioPreview key={active.key} scene={active} route={route} />}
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
  const [operation, setOperation] = useState<"append" | "replace">(appendRelease ? "append" : "replace");
  const [instruction, setInstruction] = useState("");
  const [preview, setPreview] = useState<GraphGenerationPreview>();
  const [replacement, setReplacement] = useState(false);
  const [busy, setBusy] = useState<"preview" | "save">();
  const [runningSince, setRunningSince] = useState("");
  const [error, setError] = useState<{ phase: "preview" | "save"; message: string }>();
  const isAppend = operation === "append";
  const currentStatus = isAppend ? appendStatus : status;
  const canGenerate = currentStatus?.can_generate && (!isAppend || currentStatus.has_existing_graph);
  const currentScope = jobScope || (isAppend && appendRelease ? { release_id: appendRelease } : scope);
  const background = currentStatus?.execution_mode === "background";
  const needsReplacement = !!preview && !isAppend && (!!appendRelease || preview.has_existing_graph);
  const addedCount = preview?.added_scenario_keys?.length ?? 0;
  const sourceReleaseNo = preview?.release_no || (isAppend ? readReleaseNo : status?.release_no);

  function changeOperation(next: typeof operation) {
    if (operation === next || pending.current || jobId) return;
    setOperation(next);
    setJobScope(undefined);
    setPreview(undefined);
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
          result?: { preview_id: string; source_release_id: string; analysis_set_id?: string; operation: "append" | "replace"; preview_stale?: boolean; preview_recoverable?: boolean };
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

  async function run(phase: "preview" | "save") {
    if (pending.current || jobId || (phase === "preview" && (!canGenerate || (isAppend && !instruction.trim())))) return;
    if (phase === "save" && (!preview || preview.stale || (needsReplacement && !replacement))) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(phase);
    setError(undefined);
    if (phase === "preview") {
      setRunningSince(new Date().toISOString());
      setReplacement(false);
      setPreview(undefined);
    }
    try {
      if (phase === "save" && preview) {
        const saved = await api<SavedGraph>(`${endpoint}/confirm`, {
          ...mutation("POST", { ...currentScope, preview_id: preview.preview_id, replace_existing: needsReplacement && replacement }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) onSaved({ ...saved, scenario_key: preview.added_scenario_keys?.[0] });
      } else if (background) {
        const input = JSON.stringify({ ...(isAppend && appendRelease ? { release_id: appendRelease } : scope),
          operation, instruction: instruction.trim() });
        if (!retry.current || retry.current.input !== input) retry.current = { input, key: crypto.randomUUID() };
        const queued = await api<{ job_id: string }>(`${endpoint}/jobs`, {
          method: "POST", body: input, headers: { "Idempotency-Key": retry.current.key }, signal: controller.signal,
        });
        retry.current = null;
        setJobStage("");
        setJobId(queued.job_id);
      } else {
        const generated = await api<GraphGenerationPreview>(endpoint, {
          ...mutation("POST", { ...currentScope, operation, instruction: instruction.trim() }),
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
        if (busy !== "save") onClose();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") event.stopPropagation();
      }}
    >
      <header>
        <div>
          <h2 id="business-graph-generation-title">AI 图谱生成</h2>
          {sourceReleaseNo && (
            <p>
              生成依据 <b>{sourceReleaseNo}</b>
              {!isAppend && readReleaseNo && sourceReleaseNo !== readReleaseNo && <> · 当前查看 <b>{readReleaseNo}</b></>}
            </p>
          )}
          {!initialJob && currentStatus?.can_generate &&
            <p>{background ? "后台生成" : "当前窗口生成"}</p>}
          <p>{isAppend ? "在当前知识版本中保留原有场景，添加新的业务流程。" : appendRelease
            ? "采用新图谱后，目标版本只会显示本次生成的场景。" : "查看预览后保存为模块图谱。"}</p>
        </div>
        <button type="button" aria-label="关闭图谱生成" onClick={onClose} disabled={busy === "save"}>×</button>
      </header>
      <form
        aria-busy={!!busy}
        onSubmit={(event) => {
          event.preventDefault();
          void run("preview");
        }}
      >
        {!initialJob && appendRelease && (
          <div className="business-graph-generation-scenarios business-graph-generation-modes" role="group" aria-label="图谱生成方式">
            <button type="button" disabled={!!busy || !!jobId} aria-pressed={isAppend} onClick={() => changeOperation("append")}>新增场景</button>
            <button type="button" disabled={!!busy || !!jobId} aria-pressed={!isAppend} onClick={() => changeOperation("replace")}>替换整张图谱</button>
          </div>
        )}
        {!initialJob && !canGenerate && <p role="status">{currentStatus?.reason ?? (isAppend
          ? appendFailed ? "无法读取当前版本的生成状态，请关闭后重试。" : currentStatus
            ? "此版本暂无可追加的图谱。" : "正在检查当前版本是否可新增场景。"
          : "无法获取生成版本的可用状态。")}</p>}
        {!initialJob && <label className="business-graph-generation-instruction">
          {isAppend ? "要新增的业务场景" : "生成方向（可选）"}
          <textarea
            autoFocus
            required={isAppend}
            disabled={!!busy || !!jobId}
            value={instruction}
            onChange={(event) => setInstruction(event.target.value)}
            rows={3}
            maxLength={2000}
            placeholder={isAppend ? "填写要补充的流程或业务场景。" : "可指定业务规则、流程或异常分支。"}
          />
        </label>}
        <div className="business-graph-generation-actions">
          {!initialJob && <button className={preview ? undefined : "primary"} disabled={!!busy || !!jobId || !canGenerate || (isAppend && !instruction.trim())}>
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
          {preview.stale && <p role="status">生成依据已变化。此预览可回读，请以当前版本重新生成后采用。</p>}
          <p>{preview.release_no} · {isAppend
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
        {error?.phase === "save" && <p className="business-graph-generation-error" role="alert">{error.message}</p>}
        {needsReplacement && (
          <label>
            <input type="checkbox" checked={replacement} disabled={!!busy}
              onChange={(event) => setReplacement(event.target.checked)} />
            {preview?.has_existing_graph ? "确认替换此版本的已有图谱" : `确认采用此预览作为 ${preview?.release_no} 的模块图谱`}
          </label>
        )}
        <div className="business-graph-generation-actions">
          <button type="button" onClick={onClose} disabled={busy === "save"}>关闭</button>
          {preview && (
            <button type="button" className="primary" disabled={!!busy || preview.stale || (needsReplacement && !replacement)}
              onClick={() => void run("save")}>
              {busy === "save" ? "正在保存…" : isAppend ? "保存新增场景" : preview.has_existing_graph ? "替换图谱" : "保存图谱"}
            </button>
          )}
        </div>
      </footer>
    </dialog>
  );
}
