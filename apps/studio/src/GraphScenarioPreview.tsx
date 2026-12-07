import { lazy, Suspense, useState } from "react";
import {
  graphNodeIntroduction, graphTransitionCondition, primaryGraphDocuments,
  type GraphEvidence, type GraphScenario, type GraphStep,
} from "./businessGraph";
import { exactLocationUrl, type Route } from "./studioNavigation";
import "./GraphScenarioPreview.css";

const operations = { read: "读取", create: "新建", update: "更新", derive: "衍生", delete: "删除" };
const BusinessGraphCanvas = lazy(() => import("./BusinessGraphCanvas"));

function EvidenceLinks({ evidence, route, compact = false }: { evidence: GraphEvidence[]; route: Route; compact?: boolean }) {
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
          {!compact && source.claim && <small>{source.claim}</small>}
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
                <p>{graphTransitionCondition(link.condition)}</p>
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

export function GraphScenarioPreview({ scene, route, stepKey, edgeKey }: {
  scene: GraphScenario; route: Route; stepKey?: string; edgeKey?: string;
}) {
  const [selection, setSelection] = useState({
    step: edgeKey ? "" : scene.steps.find(({ key }) => key === (stepKey || scene.start_step))?.key || scene.steps[0]?.key || "",
    edge: edgeKey || "",
  });
  const step = scene.steps.find(({ key }) => key === selection.step);
  const edge = scene.transitions.find(({ key }) => key === selection.edge);
  const module = step && scene.modules.find(({ key }) => key === step.module_key);
  const idToLabel = (id: string) => scene.steps.find(({ key }) => key === id)?.label || id;
  const evidence = scene.evidence.filter(({ key }) => (edge || step)?.evidence_keys?.includes(key));
  const documents = primaryGraphDocuments(evidence);
  const prototypes = module?.prototype_refs.slice(0, 2) ?? [];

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
          <p>{graphTransitionCondition(edge?.condition || "") || graphNodeIntroduction(step?.action || "")}</p>
          {edge?.outcome && <p>{edge.outcome}</p>}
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
        </section>
      )}
      <ScenarioText scene={scene} route={route} />
    </div>
  );
}
