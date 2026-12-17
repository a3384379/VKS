import { lazy, Suspense, useState } from "react";
import { createPortal } from "react-dom";
import {
  graphTransitionCondition, primaryGraphDocuments,
  type GraphEvidence, type GraphScenario, type GraphStep,
} from "./businessGraph";
import { GraphExcerpt } from "./GraphExcerpt";
import { DataOverview, documentedWrite, effectText, operationNames } from "./GraphDataChanges";
import { useGraphDetailsSlot } from "./GraphFullscreenDetails";
import { exactLocationUrl, type GraphPanel, type Route } from "./studioNavigation";
import "./GraphScenarioPreview.css";

const panels = { flow: "业务流程", impact: "影响范围", data: "数据变化" } as const;
const BusinessGraphCanvas = lazy(() => import("./BusinessGraphCanvas"));

function evidenceHref(route: Route, source: GraphEvidence) {
  return exactLocationUrl(route, {
    view: "documents", doc: source.document_revision_id,
    section: source.section_revision_id, reader: "standard",
  });
}

function EvidenceLinks({ evidence, route, compact = false }: { evidence: GraphEvidence[]; route: Route; compact?: boolean }) {
  return (
    <ul>
      {evidence.map((source) => (
        <li key={source.key}>
          <a href={evidenceHref(route, source)} target="_blank" rel="noopener noreferrer">
            {source.document_label} · {source.label}
          </a>
          {!compact && source.claim && <small>{source.claim}</small>}
        </li>
      ))}
    </ul>
  );
}

function ScenarioText({ scene, route }: { scene: GraphScenario; route: Route }) {
  const steps = new Map(scene.steps.map((step) => [step.key, step]));
  const modules = new Map(scene.modules.map((module) => [module.key, module.label]));
  const mainSteps = new Set(scene.main_path);
  const branchSteps = scene.steps.filter((step) => !mainSteps.has(step.key));

  function renderStep(step: GraphStep) {
    return (
      <li key={step.key}>
        <b>{step.label}</b>
        <small>{modules.get(step.module_key)}</small>
        <div><GraphExcerpt text={step.action} /></div>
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
                <p>{graphTransitionCondition(link.condition)}</p>
                {link.outcome && <small>{link.outcome}</small>}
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

type PreviewProps = {
  scene: GraphScenario;
  route: Route;
  stepKey?: string;
  edgeKey?: string;
  effectKey?: string;
  impactKey?: string;
};

export function GraphScenarioPreview({ panel: controlled, onPanelChange, ...props }: PreviewProps & {
  panel?: GraphPanel;
  onPanelChange?: (panel: GraphPanel) => void;
}) {
  const [localPanel, setLocalPanel] = useState<GraphPanel>("flow");
  const panel = controlled ?? localPanel;
  const setPanel = onPanelChange ?? setLocalPanel;
  return (
    <div className="business-graph-generation-flow">
      <div className="graph-scenario-preview-views" role="group" aria-label="图谱预览视图">
        <button type="button" aria-pressed={panel === "flow"} onClick={() => setPanel("flow")}>{panels.flow}</button>
        <button type="button" aria-pressed={panel === "impact"} onClick={() => setPanel("impact")}>{panels.impact}</button>
        <button type="button" aria-pressed={panel === "data"} onClick={() => setPanel("data")}>{panels.data}</button>
      </div>
      <h4>{props.scene.label}</h4>
      <p>{props.scene.applicability}</p>
      <ScenarioContent key={props.scene.key} {...props} panel={panel} />
    </div>
  );
}

type Selection = { kind: "step" | "edge" | "effect" | "impact"; key: string };

function ScenarioContent({ scene, route, stepKey, edgeKey, effectKey, impactKey, panel }: PreviewProps & { panel: GraphPanel }) {
  const detailSlot = useGraphDetailsSlot();
  const [flow, setFlow] = useState<Selection>(() => edgeKey ? { kind: "edge", key: edgeKey } :
    { kind: "step", key: stepKey || scene.start_step });
  const [influence, setInfluence] = useState<Selection>();
  const [data, setData] = useState(effectKey || "");
  const selection = panel === "flow" ? flow : panel === "data" ? { kind: "effect", key: data } :
    influence ?? (impactKey ? { kind: "impact", key: impactKey } :
      effectKey ? { kind: "effect", key: effectKey } : flow);
  const step = selection.kind === "step" ? scene.steps.find(({ key }) => key === selection.key) : undefined;
  const edge = selection.kind === "edge" ? scene.transitions.find(({ key }) => key === selection.key) : undefined;
  const effect = selection.kind === "effect" ? scene.effects.find(({ key }) => key === selection.key) : undefined;
  const impact = selection.kind === "impact" ? scene.impacts?.find(({ key }) => key === selection.key) : undefined;
  const module = step && scene.modules.find(({ key }) => key === step.module_key);
  const idToLabel = (id: string) => scene.steps.find(({ key }) => key === id)?.label || id;
  const objects = new Map(scene.data_objects.map(({ key, label }) => [key, label]));
  const evidence = scene.evidence.filter(({ key }) => (effect || impact || edge || step)?.evidence_keys.includes(key));
  const documents = step ? primaryGraphDocuments(evidence) : evidence;
  const prototypes = module?.prototype_refs.slice(0, 2) ?? [];
  const stepEffects = step ? scene.effects.filter(({ step_key }) => step_key === step.key) : [];
  const writes = stepEffects.filter(documentedWrite);
  const reads = stepEffects.filter(({ operation }) => operation === "read");

  function selectCanvas(next: Selection) {
    if (panel === "impact") setInfluence(next);
    else setFlow(next);
  }

  return <>
    {panel === "data" ? <DataOverview scene={scene} onSelect={setData}
      sourceHref={(source) => evidenceHref(route, source)} /> :
      <Suspense fallback={<p role="status">正在载入图谱画布…</p>}>
        <BusinessGraphCanvas
          key={panel}
          scene={scene}
          stepKey={step?.key || ""}
          edgeKey={edge?.key || ""}
          effectKey={effect?.key || ""}
          impactKey={impact?.key || ""}
          showImpacts={panel === "impact"}
          readableStart
          onSelectStep={(key) => selectCanvas({ kind: "step", key })}
          onSelectEdge={(key) => selectCanvas({ kind: "edge", key })}
          onSelectEffect={(key) => selectCanvas({ kind: "effect", key })}
          onSelectImpact={(key) => selectCanvas({ kind: "impact", key })}
          detailsContent={detailSlot.content}
        />
      </Suspense>}
    {panel === "impact" && !scene.impacts?.length && <p>当前场景暂无已记录的下游影响。</p>}
    <div ref={detailSlot.attach} />
    {(step || edge || effect || impact) && createPortal(
      <section className="business-graph-generation-selection" aria-label="预览选中项">
        <h5>{impact?.label || (effect ? objects.get(effect.object_key) :
          edge ? `${idToLabel(edge.from_step)} → ${idToLabel(edge.to_step)}` : step?.label)}</h5>
        {module && <small>{module.label}</small>}
        {edge?.condition ? <p>{graphTransitionCondition(edge.condition)}</p>
          : step && <div><GraphExcerpt text={step.action} /></div>}
        {edge?.outcome && <p>{edge.outcome}</p>}
        {writes.length > 0 && <><h6>本步写入</h6><ul>{writes.map((row) => <li key={row.key}>
          {operationNames[row.operation]} {objects.get(row.object_key)}
          {effectText(row.after) && <small>{row.after}</small>}
        </li>)}</ul></>}
        {reads.length > 0 && <details className="business-graph-data-group">
          <summary>读取资料（{reads.length}）</summary>
          <ul>{reads.map((row) => <li key={row.key}>{objects.get(row.object_key)}</li>)}</ul>
        </details>}
        {effect && <dl>
          <dt>操作</dt><dd>{operationNames[effect.operation]}{effect.field && ` · ${effect.field}`}</dd>
          {effectText(effect.before) && <><dt>变化前</dt><dd>{effect.before}</dd></>}
          {effectText(effect.after) && <><dt>变化后</dt><dd>{effect.after}</dd></>}
          {effectText(effect.timing) && <><dt>发生时点</dt><dd>{effect.timing}</dd></>}
          {effectText(effect.condition) && <><dt>成立条件</dt><dd>{effect.condition}</dd></>}
          {!effectText(effect.before) && !effectText(effect.after) && <><dt>结果</dt><dd>具体结果待补</dd></>}
        </dl>}
        {impact && <dl>
          <dt>下游模块</dt><dd>{impact.target_label}{impact.status === "needs_confirmation" && " · 待核对"}</dd>
          {impact.condition && <><dt>成立条件</dt><dd>{impact.condition}</dd></>}
          {impact.basis && <><dt>核对口径</dt><dd>{impact.basis}</dd></>}
          {impact.timing && <><dt>可见时点</dt><dd>{impact.timing}</dd></>}
        </dl>}
        {documents.length > 0 && <>
          <h6>关联文档</h6><EvidenceLinks evidence={documents} route={route} compact />
        </>}
        {prototypes.length > 0 && <>
          <h6>关联原型</h6>
          <ul>{prototypes.map((source) => <li key={`${source.package_key}:${source.binding_id || source.page_ref}`}>
            <a href={exactLocationUrl(route, { view: "prototype", package: source.package_key,
              binding: source.binding_id || "", page_ref: source.binding_id ? "" : source.page_ref || "" })}
              target="_blank" rel="noopener noreferrer">{source.label}</a>
          </li>)}</ul>
        </>}
      </section>, detailSlot.content,
    )}
    {panel === "flow" && <ScenarioText scene={scene} route={route} />}
  </>;
}
