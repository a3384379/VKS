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

const operations = { read: "读取", create: "新建", update: "更新", derive: "衍生" };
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
  const [sceneKey, setSceneKey] = useState(preview.detail[0]?.key);
  const active = preview.detail.find(({ key }) => key === sceneKey);
  return (
    <>
      {preview.detail.length > 1 && (
        <div className="business-graph-generation-scenarios" role="group" aria-label="预览业务场景">
          {preview.detail.map((scene) => (
            <button key={scene.key} type="button" aria-pressed={scene.key === sceneKey}
              onClick={() => setSceneKey(scene.key)}>
              {scene.label}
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
  readReleaseNo,
  onClose,
  onSaved,
}: {
  route: Route;
  endpoint: string;
  scope: GraphScope;
  status: GraphGenerationAvailability;
  readReleaseNo?: string;
  onClose: () => void;
  onSaved: (saved: SavedGraph) => void;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const result = useRef<HTMLElement>(null);
  const pending = useRef<AbortController | null>(null);
  const [instruction, setInstruction] = useState("");
  const [preview, setPreview] = useState<GraphGenerationPreview>();
  const [replacement, setReplacement] = useState(false);
  const [busy, setBusy] = useState<"preview" | "save">();
  const [runningSince, setRunningSince] = useState("");
  const [error, setError] = useState<{ phase: "preview" | "save"; message: string }>();
  const hasExisting = preview?.has_existing_graph || false;
  const sourceReleaseId = preview?.release_id || status.release_id;
  const sourceReleaseNo = preview?.release_no || status.release_no;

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

  async function run(phase: "preview" | "save") {
    if (pending.current || !status.can_generate) return;
    if (phase === "save" && (!preview || (hasExisting && !replacement))) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(phase);
    setError(undefined);
    if (phase === "preview") setRunningSince(new Date().toISOString());
    try {
      if (phase === "save" && preview) {
        const saved = await api<SavedGraph>(`${endpoint}/confirm`, {
          ...mutation("POST", { ...scope, preview_id: preview.preview_id, replace_existing: replacement }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) onSaved(saved);
      } else {
        const generated = await api<GraphGenerationPreview>(endpoint, {
          ...mutation("POST", { ...scope, instruction: instruction.trim() }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) {
          setPreview(generated);
          setReplacement(false);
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
              {readReleaseNo && sourceReleaseId !== route.release && <> · 当前查看 <b>{readReleaseNo}</b></>}
            </p>
          )}
          <p>查看预览后保存为模块图谱。</p>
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
        <label className="business-graph-generation-instruction">
          生成方向（可选）
          <textarea
            autoFocus
            disabled={!!busy}
            value={instruction}
            onChange={(event) => setInstruction(event.target.value)}
            rows={3}
            maxLength={2000}
            placeholder="可指定业务规则、流程或异常分支。"
          />
        </label>
        <div className="business-graph-generation-actions">
          <button className={preview ? undefined : "primary"} disabled={!!busy}>
            <Sparkles size={15} aria-hidden="true" />
            {preview ? "重新生成预览" : "生成图谱预览"}
          </button>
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
          <p>{preview.release_no} · {preview.scenarios.length} 个业务场景 · {preview.step_count} 个步骤</p>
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
        {hasExisting && (
          <label>
            <input type="checkbox" checked={replacement} disabled={!!busy}
              onChange={(event) => setReplacement(event.target.checked)} />
            确认替换此版本的已有图谱
          </label>
        )}
        <div className="business-graph-generation-actions">
          <button type="button" onClick={onClose} disabled={busy === "save"}>关闭</button>
          {preview && (
            <button type="button" className="primary" disabled={!!busy || (hasExisting && !replacement)}
              onClick={() => void run("save")}>
              {busy === "save" ? "正在保存…" : hasExisting ? "替换图谱" : "保存图谱"}
            </button>
          )}
        </div>
      </footer>
    </dialog>
  );
}
