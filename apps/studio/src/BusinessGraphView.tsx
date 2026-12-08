import BusinessGraphEvolution, { evolutionPath, type EvolutionFacts } from "./BusinessGraphEvolution";
import { lazy, Suspense, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  ArrowLeft,
  ArrowRight,
  BookOpen,
  CircleHelp,
  Clock3,
  Ellipsis,
  Download,
  GitBranch,
  ListChecks,
  Network,
  PanelsTopLeft,
  Server,
  Sparkles,
  Workflow,
} from "lucide-react";
import BusinessGraphGeneration from "./BusinessGraphGeneration";
import { GraphExcerpt, hasGraphMarkdown, isGraphTable } from "./GraphExcerpt";
import {
  graphEndpoint,
  graphNodeIntroduction,
  graphTransitionCondition,
  primaryGraphDocuments,
  useGraphResource,
  type GraphEffect,
  type GraphEvidence,
  type GraphGenerationAvailability,
  type GraphImpact,
  type GraphScope,
  type GraphMenu,
  type GraphPrototype,
  type GraphReadPosition,
  type GraphScenario,
  type GraphStep,
  type GraphSummary,
  type GraphTransition,
  type GraphViewport,
  type SavedGraph,
} from "./businessGraph";
import {
  graphDiagnostics,
  graphPanels,
  type GraphPanel,
  type Route,
} from "./studioNavigation";
import "./BusinessGraphView.css";

export type GraphLocation = Pick<Route, "view"> & Partial<Pick<Route, "release" | "analysis">> &
  (
    | Pick<Route, "doc" | "section" | "reader">
    | Pick<Route, "package" | "page_ref" | "binding">
    | Pick<Route, "graph" | "scenario" | "panel" | "package">
  );

const BusinessGraphCanvas = lazy(() => import("./BusinessGraphCanvas"));
const compactGraphQuery = "(max-width: 759px)";

function subscribeToCompactGraph(update: () => void) {
  const media = window.matchMedia(compactGraphQuery);
  media.addEventListener("change", update);
  return () => media.removeEventListener("change", update);
}

function isCompactGraph() {
  return window.matchMedia(compactGraphQuery).matches;
}

const panelNames: Record<GraphPanel, string> = {
  flow: "业务流程",
  impact: "影响范围",
  data: "数据变化",
};

function graphPanel(route: Route): GraphPanel {
  if (route.panel === "data") return "data";
  return route.panel === "impact" || route.effect || route.impact ? "impact" : "flow";
}

const moduleNames = { menu: "菜单", service: "服务", external: "外部系统" };
const transitionNames: Record<GraphTransition["kind"], string> = {
  next: "继续",
  conditional: "条件分支",
  async: "异步",
  check: "回查",
  retry: "重试",
};
const forwardTransitions = new Set<GraphTransition["kind"]>([
  "next",
  "conditional",
  "async",
]);
const operationNames: Record<GraphEffect["operation"], string> = {
  read: "读取",
  create: "新建",
  update: "更新",
  derive: "衍生",
  delete: "删除",
};

const knowledgeLabels = {
  purpose: "业务说明", precondition: "前置条件", rule: "业务规则", input: "输入", output: "输出",
  exception: "异常处理", permission: "权限约束", idempotency: "防重复约束",
};

function visibleKnowledge(knowledge: NonNullable<GraphStep["knowledge"]>, sources: Map<string, GraphEvidence>) {
  return knowledge.filter((item) => {
    const source = sources.get(item.evidence_key);
    if (!source || !isGraphTable(item.text)) return true;
    // Older scans recorded the same table once for each additional row.
    const prefix = item.text.trimEnd() + "\n";
    return !knowledge.some((other) => {
      if (other.kind !== item.kind || other.condition !== item.condition ||
          !other.text.replaceAll("\r\n", "\n").startsWith(prefix.replaceAll("\r\n", "\n"))) return false;
      const otherSource = sources.get(other.evidence_key);
      return otherSource?.document_revision_id === source.document_revision_id &&
        otherSource.section_revision_id === source.section_revision_id;
    });
  });
}

type GraphSource = GraphEvidence | GraphPrototype;

function sourceLocation(source: GraphSource): GraphLocation {
  if ("document_revision_id" in source) {
    return {
      view: "documents",
      doc: source.document_revision_id,
      section: source.section_revision_id,
      reader: "standard",
    };
  }
  return {
    view: "prototype",
    package: source.package_key,
    binding: source.binding_id || "",
    page_ref: source.binding_id ? "" : source.page_ref || "",
  };
}

function SourceButton({
  source,
  onPreview,
  compact = false,
}: {
  source: GraphSource;
  onPreview: (source: GraphSource) => void;
  compact?: boolean;
}) {
  if ("document_revision_id" in source) {
    return (
      <button
        type="button"
        className="business-graph-source"
        aria-haspopup="dialog"
        onClick={(event) => {
          event.currentTarget.focus({ preventScroll: true });
          onPreview(source);
        }}
      >
        <BookOpen size={15} aria-hidden="true" />
        <span>
          <b>{source.label}</b>
          <small>{source.document_label}</small>
          {!compact && source.claim && !hasGraphMarkdown(source.claim) && <small>{source.claim}</small>}
        </span>
        <ArrowRight size={14} aria-hidden="true" />
      </button>
    );
  }
  return (
    <button
      type="button"
      className="business-graph-source"
      aria-haspopup="dialog"
      onClick={(event) => {
        event.currentTarget.focus({ preventScroll: true });
        onPreview(source);
      }}
    >
      <PanelsTopLeft size={15} aria-hidden="true" />
      <span>
        <b>{source.label}</b>
      </span>
      <ArrowRight size={14} aria-hidden="true" />
    </button>
  );
}

function Flow({
  scene,
  stepKey,
  edgeKey,
  selectStep,
  selectEdge,
}: {
  scene: GraphScenario;
  stepKey: string;
  edgeKey: string;
  selectStep: (key: string) => void;
  selectEdge: (key: string) => void;
}) {
  const steps = new Map(scene.steps.map((step) => [step.key, step]));
  const modules = new Map(scene.modules.map((module) => [module.key, module]));
  const edges = new Set<string>();
  const path: { step: GraphStep; incoming?: GraphTransition }[] = [];
  let previous = "";
  for (const key of scene.main_path) {
    const step = steps.get(key);
    if (!step) break;
    const incoming = scene.transitions.find(
      (edge) =>
        forwardTransitions.has(edge.kind) &&
        edge.from_step === previous &&
        edge.to_step === key,
    );
    if (previous && !incoming) break;
    if (incoming) edges.add(incoming.key);
    path.push({ step, incoming });
    previous = key;
  }
  const branches = scene.transitions.filter(
    (edge) =>
      !edges.has(edge.key) &&
      steps.has(edge.from_step) &&
      steps.has(edge.to_step),
  );
  const mainSteps = new Set(path.map(({ step }) => step.key));
  const branchStarts = new Set(
    branches
      .filter((edge) => mainSteps.has(edge.from_step) && !mainSteps.has(edge.to_step))
      .map((edge) => edge.to_step),
  );
  const selectedBranch = branches.some(
    (edge) => edge.key === edgeKey || edge.to_step === stepKey,
  );
  if (!path.length) return <p>当前版本中没有可读取的流程步骤。</p>;
  const complete = scene.terminal_steps.includes(
    path[path.length - 1].step.key,
  );
  return (
    <>
      <ol className="business-graph-flow" aria-label="主路径">
        {path.map(({ step, incoming }) => {
          const module = modules.get(step.module_key);
          const Icon = module?.kind === "menu" ? PanelsTopLeft : Server;
          return (
            <li key={step.key}>
              {incoming && (
                <button
                  type="button"
                  className="business-graph-arrow"
                  data-kind={incoming.kind}
                  aria-pressed={edgeKey === incoming.key}
                  aria-label={`查看连线 ${steps.get(incoming.from_step)?.label || ""}至${step.label}`}
                  onClick={() => selectEdge(incoming.key)}
                >
                  <ArrowRight size={22} aria-hidden="true" />
                  <small>{transitionNames[incoming.kind]}</small>
                </button>
              )}
              <button
                type="button"
                className="business-graph-node"
                aria-pressed={stepKey === step.key && !edgeKey}
                onClick={() => selectStep(step.key)}
              >
                <span>
                  <Icon size={16} aria-hidden="true" />
                  <span>{module?.label}</span>
                </span>
                <b>{step.label}</b>
              </button>
            </li>
          );
        })}
      </ol>
      {!complete && (
        <p className="business-graph-muted">
          当前可读取的主路径尚未到达结束点。
        </p>
      )}
      {branches.length > 0 && (
        <details
          className="business-graph-branches"
          open={selectedBranch || undefined}
        >
          <summary>
            <GitBranch size={16} aria-hidden="true" />
            <span className="business-graph-branch-summary">
              分支路径
              {Array.from(branchStarts, (key) => (
                <span className="business-graph-branch-tag" key={key}>{steps.get(key)?.label}</span>
              ))}
            </span>
          </summary>
          <ul>
            {branches.map((edge) => (
              <li key={edge.key}>
                <button
                  type="button"
                  className="business-graph-branch-edge"
                  aria-pressed={edgeKey === edge.key}
                  onClick={() => selectEdge(edge.key)}
                >
                  <span>
                    <span>{steps.get(edge.from_step)?.label}</span>
                    <ArrowRight size={13} aria-hidden="true" />
                    <span>{steps.get(edge.to_step)?.label}</span>
                  </span>
                  <small>
                    {transitionNames[edge.kind]} · {graphTransitionCondition(edge.condition)}
                  </small>
                </button>
                <button
                  type="button"
                  aria-pressed={stepKey === edge.to_step && !edgeKey}
                  aria-label={`查看目标步骤 ${steps.get(edge.to_step)?.label}`}
                  onClick={() => selectStep(edge.to_step)}
                >
                  查看目标步骤
                </button>
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}

function DataTable({
  effects,
  scene,
  onSource,
}: {
  effects: GraphEffect[];
  scene: GraphScenario;
  onSource: (source: GraphEvidence) => void;
}) {
  if (!effects.length)
    return (
      <p className="business-graph-muted">当前范围暂无可读取的数据变化。</p>
    );
  const objects = new Map(
    scene.data_objects.map((object) => [object.key, object]),
  );
  const evidence = new Map(scene.evidence.map((row) => [row.key, row]));
  const steps = new Map(scene.steps.map((step) => [step.key, step.label]));
  const mainSteps = new Set(scene.main_path);
  return (
    <div
      className="business-graph-table-wrap"
      tabIndex={0}
      role="region"
      aria-label="数据变化表"
    >
      <table className="business-graph-table">
        <thead>
          <tr>
            <th scope="col">对象</th>
            <th scope="col">操作</th>
            <th scope="col">变化前</th>
            <th scope="col">变化后</th>
            <th scope="col">发生时点</th>
            <th scope="col">核对依据</th>
          </tr>
        </thead>
        <tbody>
          {effects.map((effect) => {
            const object = objects.get(effect.object_key);
            return (
              <tr key={effect.key}>
                <th scope="row">
                  {object?.label}
                  <small>
                    {steps.get(effect.step_key)}
                    {!mainSteps.has(effect.step_key) && " · 分支"}
                  </small>
                  {!!object?.correlation_keys.length && (
                    <small>关联标识 {object.correlation_keys.join("、")}</small>
                  )}
                </th>
                <td>{operationNames[effect.operation]}</td>
                <td>{effect.before || "—"}</td>
                <td>{effect.after || "—"}</td>
                <td>
                  {effect.timing}
                  {effect.condition && <small>{effect.condition}</small>}
                </td>
                <td>
                  {effect.evidence_keys.map((key) => {
                    const source = evidence.get(key);
                    return (
                      source && (
                        <button
                          type="button"
                          className="business-graph-link"
                          key={key}
                          aria-haspopup="dialog"
                          onClick={(event) => {
                            event.currentTarget.focus({ preventScroll: true });
                            onSource(source);
                          }}
                        >
                          {source.label}
                        </button>
                      )
                    );
                  })}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Impact({
  scene,
  stepKey,
  selectStep,
}: {
  scene: GraphScenario;
  stepKey: string;
  selectStep: (key: string) => void;
}) {
  const objects = new Map(
    scene.data_objects.map((object) => [object.key, object]),
  );
  const mainSteps = new Set(scene.main_path);
  return (
    <ul className="business-graph-impact">
      {scene.modules.map((module) => (
        <li key={module.key}>
          <h3>
            {module.label} <small>{moduleNames[module.kind]}</small>
          </h3>
          {scene.steps
            .filter((step) => step.module_key === module.key)
            .map((step) => {
              const effects = scene.effects.filter(
                (effect) => effect.step_key === step.key,
              );
              return (
                <button
                  type="button"
                  key={step.key}
                  aria-pressed={stepKey === step.key}
                  onClick={() => selectStep(step.key)}
                >
                  <span>
                    <b>{step.label}</b>
                    {!mainSteps.has(step.key) && (
                      <span className="business-graph-branch-tag">分支</span>
                    )}
                    {!hasGraphMarkdown(step.action) && <small>{step.action}</small>}
                  </span>
                  {!!effects.length && (
                    <span>
                      {effects
                        .map(
                          (effect) =>
                            `${operationNames[effect.operation]} ${objects.get(effect.object_key)?.label || ""}`,
                        )
                        .join(" · ")}
                    </span>
                  )}
                </button>
              );
            })}
        </li>
      ))}
    </ul>
  );
}

function Details({
  scene,
  step,
  edge,
  effect,
  impact,
  onSelectStep,
  onSelectEdge,
  onSelectEffect,
  onSelectImpact,
  onOpen,
  onPreview,
}: {
  scene: GraphScenario;
  step?: GraphStep;
  edge?: GraphTransition;
  effect?: GraphEffect;
  impact?: GraphImpact;
  onSelectStep: (key: string) => void;
  onSelectEdge: (key: string) => void;
  onSelectEffect: (key: string) => void;
  onSelectImpact: (key: string) => void;
  onOpen: (target: GraphLocation) => void;
  onPreview: (source: GraphSource) => void;
}) {
  if (!step && !edge && !effect && !impact) return <p>选择步骤或连线查看详情。</p>;
  const module = scene.modules.find((row) => row.key === step?.module_key);
  const sources = new Map(
    scene.evidence.map((evidence) => [evidence.key, evidence]),
  );
  const objects = new Map(
    scene.data_objects.map((object) => [object.key, object]),
  );
  const documents = (impact?.evidence_keys || effect?.evidence_keys || edge?.evidence_keys || step?.evidence_keys || [])
    .map((key) => sources.get(key))
    .filter((source) => source !== undefined);
  const hasStepSelection = !!step && !(edge || effect || impact);
  const knowledge = hasStepSelection && step.knowledge ? visibleKnowledge(step.knowledge, sources) : [];
  const effects = hasStepSelection ? scene.effects.filter((row) => row.step_key === step?.key) : [];
  const impacts = (scene.impacts ?? []).filter((row) => effect
    ? row.source_effect_keys.includes(effect.key)
    : hasStepSelection && row.source_step_key === step?.key);
  const prototypes = hasStepSelection ? module?.prototype_refs || [] : [];
  const mainDocuments = hasStepSelection ? primaryGraphDocuments(documents) : documents;
  const mainDocumentKeys = new Set(mainDocuments.map(({ key }) => key));
  const moreDocuments = documents.filter(({ key }) => !mainDocumentKeys.has(key));
  const introduction = hasStepSelection ? graphNodeIntroduction(step.action) : "";
  const hasMoreIntro = !!introduction && introduction !== step?.action.trim();
  const mainIndex = step ? scene.main_path.indexOf(step.key) : -1;
  const nextMainStep = mainIndex < 0 ? undefined : scene.main_path[mainIndex + 1];
  const branches = hasStepSelection ? scene.transitions.filter((transition) =>
    transition.from_step === step?.key &&
    (transition.to_step !== nextMainStep || !forwardTransitions.has(transition.kind))) : [];
  const from =
    edge && scene.steps.find((row) => row.key === edge.from_step)?.label;
  const to = edge && scene.steps.find((row) => row.key === edge.to_step)?.label;
  const impactType = impact?.kind === "handoff" ? "业务衔接" : "报表影响";
  const related = <>
      {branches.length > 0 && (
        <section className="business-graph-detail-group" aria-label="此步骤的分支">
          <h4>此步骤的分支</h4>
          {branches.map((transition) => (
            <div className="business-graph-detail-branch" key={transition.key}>
              <button type="button" className="business-graph-source" onClick={() => onSelectStep(transition.to_step)}>
                <GitBranch size={15} aria-hidden="true" />
                <span><b>{scene.steps.find((row) => row.key === transition.to_step)?.label}</b></span>
                <ArrowRight size={14} aria-hidden="true" />
              </button>
              <button type="button" className="business-graph-link" onClick={() => onSelectEdge(transition.key)}>
                {graphTransitionCondition(transition.condition) || transitionNames[transition.kind]}
              </button>
            </div>
          ))}
        </section>
      )}
      {effects.length > 0 && (
        <section className="business-graph-detail-group">
          <h4>数据变化</h4>
          <ul>
            {effects.map((effect) => (
              <li key={effect.key}>
                <button className="business-graph-link" type="button" onClick={() => onSelectEffect(effect.key)}>
                  {operationNames[effect.operation]} {objects.get(effect.object_key)?.label}
                </button>
                {effect.timing && <small>{effect.timing}</small>}
              </li>
            ))}
          </ul>
        </section>
      )}
      {impacts.length > 0 && (
        <section className="business-graph-detail-group" aria-label="下游影响">
          <h4>下游影响</h4>
          {impacts.map((row) => (
            <button type="button" className="business-graph-source" key={row.key} onClick={() => onSelectImpact(row.key)}>
              <Network size={15} aria-hidden="true" />
              <span><b>{row.label}</b><small>{row.target_label}</small></span>
              <ArrowRight size={14} aria-hidden="true" />
            </button>
          ))}
        </section>
      )}
  </>;
  return (
    <>
      <p className="business-graph-kicker">
        {impact ? impactType : effect ? "数据变化" : edge ? transitionNames[edge.kind] : module?.label}
      </p>
      <h3>{impact?.label || (effect ? objects.get(effect.object_key)?.label : edge ? `${from || ""} → ${to || ""}` : step?.label)}</h3>
      {hasStepSelection ? <p className="business-graph-node-text">{introduction}</p>
        : edge?.outcome && <div className="business-graph-node-text"><GraphExcerpt text={edge.outcome} /></div>}
      {prototypes.length > 0 && (
        <section className="business-graph-detail-group" aria-label="关联原型">
          <h4>关联原型</h4>
          {prototypes.slice(0, 2).map((source) => (
            <SourceButton key={`${source.package_key}:${source.binding_id || source.page_ref}`}
              source={source} onPreview={onPreview} />
          ))}
          {prototypes.length > 2 && <details>
            <summary>更多原型（{prototypes.length - 2}）</summary>
            {prototypes.slice(2).map((source) => <SourceButton key={`${source.package_key}:${source.binding_id || source.page_ref}`}
              source={source} onPreview={onPreview} />)}
          </details>}
        </section>
      )}
      {mainDocuments.length > 0 && (
        <section className="business-graph-detail-group" aria-label="关联文档">
          <h4>关联文档</h4>
          {mainDocuments.map((source) => (
            <SourceButton key={source.key} source={source} compact={hasStepSelection} onPreview={onPreview} />
          ))}
          {moreDocuments.length > 0 && <details>
            <summary>更多文档依据（{moreDocuments.length}）</summary>
            {moreDocuments.map((source) => <SourceButton key={source.key} source={source} compact onPreview={onPreview} />)}
          </details>}
        </section>
      )}
      {edge?.condition && (
        <dl>
          <dt>触发条件</dt>
          <dd><GraphExcerpt text={graphTransitionCondition(edge.condition)} /></dd>
        </dl>
      )}
      {impact && (
        <>
          <p className="business-graph-impact-status" data-pending={impact.status === "needs_confirmation"}>
            {impact.status === "needs_confirmation" ? "部分影响待核实" : "有资料依据"}
          </p>
          <dl>
            <dt>下游模块</dt><dd>{impact.target_label}</dd>
            {impact.condition && <><dt>成立条件</dt><dd>{impact.condition}</dd></>}
            {impact.basis && <><dt>{impact.kind === "handoff" ? "衔接规则" : "统计口径"}</dt><dd><GraphExcerpt text={impact.basis} /></dd></>}
            {impact.timing && <><dt>可见时点</dt><dd>{impact.timing}</dd></>}
          </dl>
          {scene.gaps.filter((gap) => gap.target_key === impact.key && gap.status !== "已核实").map((gap) => (
            <p key={gap.question} className="business-graph-metric-gap">
              <b>{gap.question}</b> {gap.missing_evidence}
            </p>
          ))}
          <button type="button" className="business-graph-open-impact" onClick={() => onOpen({
            view: "business-graph", graph: impact.target_graph_key, scenario: impact.target_scenario_key,
            panel: "flow", package: "",
          })}>
            打开{impact.target_label}图谱 <ArrowRight size={14} aria-hidden="true" />
          </button>
        </>
      )}
      {effect && (
        <dl>
          <dt>处理方式</dt><dd>{operationNames[effect.operation]}</dd>
          {effect.field && <><dt>字段</dt><dd>{effect.field}</dd></>}
          {effect.before && <><dt>变化前</dt><dd>{effect.before}</dd></>}
          {effect.after && <><dt>变化后</dt><dd>{effect.after}</dd></>}
          {effect.condition && <><dt>触发条件</dt><dd>{effect.condition}</dd></>}
          {effect.timing && <><dt>发生时点</dt><dd>{effect.timing}</dd></>}
        </dl>
      )}
      {hasStepSelection ? (hasMoreIntro || knowledge.length > 0 || branches.length > 0 || effects.length > 0 || impacts.length > 0) &&
        <details className="business-graph-detail-group">
          <summary>更多节点详情</summary>
          {hasMoreIntro && <div className="business-graph-node-text"><GraphExcerpt text={step.action} /></div>}
          {knowledge.length > 0 && <dl aria-label="业务知识">
            {knowledge.map((item) => <div key={`${item.kind}:${item.evidence_key}:${item.condition || ""}`}>
              <dt>{knowledgeLabels[item.kind]}</dt>
              <dd><GraphExcerpt text={item.text} /></dd>
            </div>)}
          </dl>}
          {related}
        </details> : related}
    </>
  );
}

function InfluenceList({ scene, onSelectEffect, onSelectImpact }: {
  scene: GraphScenario;
  onSelectEffect: (key: string) => void;
  onSelectImpact: (key: string) => void;
}) {
  const objects = new Map(scene.data_objects.map((object) => [object.key, object.label]));
  return (
    <div className="business-graph-influence-list">
      {scene.effects.length > 0 && <section aria-label="数据节点">
        <h3>数据节点</h3>
        <ul>{scene.effects.map((effect) => (
          <li key={effect.key}><button type="button" onClick={() => onSelectEffect(effect.key)}>
            {operationNames[effect.operation]} {objects.get(effect.object_key)}
          </button></li>
        ))}</ul>
      </section>}
      {!!scene.impacts?.length && <section aria-label="下游模块和报表">
        <h3>下游模块和报表</h3>
        <ul>{scene.impacts.map((impact) => (
          <li key={impact.key}><button type="button" onClick={() => onSelectImpact(impact.key)}>
            <span>{impact.label}</span>
            <small>{impact.target_label}{impact.status === "needs_confirmation" ? " · 待核实" : ""}</small>
          </button></li>
        ))}</ul>
      </section>}
    </div>
  );
}

function ScenarioGaps({ scene, gaps }: {
  scene: GraphScenario;
  gaps: GraphScenario["gaps"];
}) {
  const [mode, setMode] = useState<"closed" | "preview" | "pinned">("closed");
  const open = mode !== "closed";
  const container = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLElement>(null);
  const closeTimer = useRef<number | undefined>(undefined);
  const popup = useId();
  const title = useId();

  useEffect(() => {
    if (!open) return;
    function dismiss(event: PointerEvent) {
      if (event.target instanceof Node && container.current?.contains(event.target)) return;
      setMode("closed");
    }
    function escape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      event.preventDefault();
      if (container.current?.contains(document.activeElement)) button.current?.focus();
      setMode("closed");
    }
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("keydown", escape);
      window.clearTimeout(closeTimer.current);
    };
  }, [open]);

  const steps = new Map(scene.steps.map((step) => [step.key, step.label]));
  const objects = new Map(
    scene.data_objects.map((object) => [object.key, object.label]),
  );
  const locations = new Map([
    [scene.key, scene.label],
    ...scene.modules.map((module) => [module.key, module.label] as const),
    ...steps,
    ...objects,
  ]);
  for (const edge of scene.transitions) {
    locations.set(
      edge.key,
      `${steps.get(edge.from_step)} → ${steps.get(edge.to_step)}`,
    );
  }
  for (const effect of scene.effects) {
    locations.set(
      effect.key,
      `${steps.get(effect.step_key)} · ${objects.get(effect.object_key)}`,
    );
  }
  for (const impact of scene.impacts ?? []) locations.set(impact.key, impact.label);
  return (
    <div
      className="business-graph-gap-trigger"
      ref={container}
      onPointerEnter={(event) => {
        if (event.pointerType !== "mouse") return;
        window.clearTimeout(closeTimer.current);
        setMode((current) => current === "closed" ? "preview" : current);
      }}
      onPointerLeave={(event) => {
        if (event.pointerType !== "mouse") return;
        closeTimer.current = window.setTimeout(() => {
          if (panel.current?.contains(document.activeElement)) return;
          setMode((current) => current === "preview" ? "closed" : current);
        }, 120);
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setMode("closed");
      }}
    >
      <button
        type="button"
        className="icon"
        ref={button}
        aria-label={`资料缺口 · ${gaps.length}`}
        aria-expanded={open}
        aria-controls={popup}
        onFocus={(event) => {
          if (event.currentTarget.matches(":focus-visible")) setMode((current) => current === "pinned" ? current : "preview");
        }}
        onClick={() => setMode((current) => current === "pinned" ? "closed" : "pinned")}
      >
        <CircleHelp size={17} aria-hidden="true" />
      </button>
      <div className="business-graph-gap-popup" hidden={!open} id={popup}>
        <section className="business-graph-gaps" ref={panel} aria-labelledby={title} tabIndex={0}>
          <h3 id={title}>资料缺口</h3>
          <ul>
            {gaps.map((gap, index) => (
              <li key={gap.key ?? `${gap.target_key}:${index}`}>
                {locations.has(gap.target_key) && <small>{locations.get(gap.target_key)}</small>}
                <b>{gap.question}</b>
                <span>{gap.missing_evidence}</span>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}

export default function BusinessGraphView({
  route,
  generationAnalysis,
  canEditGraph = false,
  onEvolutionApplied,
  refreshKey = 0,
  assessmentRevision,
  onNavigate,
  onRememberPosition,
  onGaps,
  onBack,
  onHistory,
  backLabel,
  onOpen,
  onPreview,
  onSaved,
  restorePosition,
}: {
  route: Route;
  generationAnalysis: string;
  canEditGraph?: boolean;
  onEvolutionApplied?: () => void;
  refreshKey?: number;
  assessmentRevision?: number;
  onNavigate: (patch: Partial<Route>, position: GraphReadPosition) => void;
  onRememberPosition: (position: GraphReadPosition) => void;
  onGaps: (position: GraphReadPosition) => void;
  onBack?: (menu?: GraphMenu) => void;
  onHistory?: (title: string, position: GraphReadPosition) => void;
  backLabel?: string;
  onOpen: (target: GraphLocation, position: GraphReadPosition) => void;
  onPreview: (source: GraphSource, target: GraphLocation, position: GraphReadPosition) => void;
  onSaved: (saved: SavedGraph, menu: GraphMenu) => void;
  restorePosition?: GraphReadPosition;
}) {
  const [retry, setRetry] = useState(0);
  const [exportResult, setExportResult] = useState<{ target: string; status: "loading" | "complete" | "failed" }>();
  const [generationGraph, setGenerationGraph] = useState("");
  const [evolutionGraph, setEvolutionGraph] = useState("");
  const [factsGraph, setFactsGraph] = useState("");
  const [readingMode, setReadingMode] = useState(restorePosition?.readingMode ?? "canvas");
  const compact = useSyncExternalStore(subscribeToCompactGraph, isCompactGraph, () => false);
  const panel = graphPanel(route);
  const showImpacts = panel === "impact";
  const view = useRef<HTMLElement>(null);
  const details = useRef<HTMLElement>(null);
  const more = useRef<HTMLDetailsElement>(null);
  const sceneLayout = useRef<HTMLDivElement>(null);
  const lastLayoutHeight = useRef(0);
  const viewports = useRef(new Map<string, GraphViewport>());
  const base = `${graphEndpoint(route.project)}/${encodeURIComponent(route.graph)}`;
  const scope: GraphScope = route.release ? { release_id: route.release } : { analysis_set_id: route.analysis };
  const query = new URLSearchParams(scope);
  if (route.graph_revision) query.set("revision_id", route.graph_revision);
  if (route.graph_revision && route.graph_update) query.set("update_job_id", route.graph_update);
  const graphPath = `${base}?${query}`;
  const diagnostic = graphDiagnostics(route);
  const canEvolve = diagnostic && canEditGraph && !!route.analysis && !route.release && !route.graph_revision;
  const factResult = useGraphResource<EvolutionFacts | null>(
    factsGraph === graphPath && !route.graph_revision ? `${evolutionPath(route.project)}/facts/${encodeURIComponent(route.graph)}?${query}` : "",
    `${refreshKey}:${retry}`,
  );
  const initialGraphPath = useRef(graphPath);
  const settledPosition = useRef("");
  const requestKey = `${refreshKey}:${retry}`;
  const summaryRequest = useGraphResource<GraphSummary>(graphPath, requestKey);
  const summary =
    summaryRequest.phase === "ready" &&
    summaryRequest.data.graph_key === route.graph &&
    (route.release ? summaryRequest.data.release_id === route.release : summaryRequest.data.analysis_set_id === route.analysis)
      ? summaryRequest.data
      : undefined;
  const generationEndpoint = `${base}/generation`;
  const generationScope: GraphScope = generationAnalysis
    ? { analysis_set_id: generationAnalysis }
    : scope;
  const canCheckGeneration = !route.graph_revision && !!summary && (diagnostic || !summary.scenarios.length)
    && !(route.release && summary.source_release_id);
  const generationRequest = useGraphResource<GraphGenerationAvailability>(
    canCheckGeneration ? `${generationEndpoint}?${new URLSearchParams(generationScope)}` : "",
    requestKey,
  );
  const generation = generationRequest.phase === "ready" ? generationRequest.data : undefined;
  const appendRelease = summary?.scenarios.length ? summary.source_release_id || summary.release_id : undefined;
  const generationOpen = generationGraph === graphPath || !!route.graph_job;
  const sameGenerationRelease = !!appendRelease && "release_id" in generationScope && generationScope.release_id === appendRelease;
  const appendRequest = useGraphResource<GraphGenerationAvailability>(
    canCheckGeneration && appendRelease && (generationOpen || generation?.can_generate === false || generationRequest.phase === "failed")
      && !sameGenerationRelease
      ? `${generationEndpoint}?${new URLSearchParams({ release_id: appendRelease })}`
      : "",
    requestKey,
  );
  const appendStatus = !appendRelease ? undefined : sameGenerationRelease
    ? generation
    : appendRequest.phase === "ready" ? appendRequest.data : undefined;
  const canGenerate = canCheckGeneration
    && (generation?.can_generate || appendStatus?.can_generate);
  const scenarioKey = route.scenario || summary?.default_scenario_key || "";
  const scenarioKnown = summary?.scenarios.some(
    (row) => row.key === scenarioKey,
  );
  const scenarioRequest = useGraphResource<GraphScenario>(
    (scenarioKnown || (!summary && !!route.scenario))
      ? `${base}/scenarios/${encodeURIComponent(scenarioKey)}?${query}`
      : "",
    requestKey,
    assessmentRevision,
  );
  const scene =
    scenarioKnown && scenarioRequest.phase === "ready" &&
    scenarioRequest.data.key === scenarioKey
      ? scenarioRequest.data
      : undefined;
  const openGaps = scene?.gaps.filter(({ status }) => status !== "已核实") ?? [];
  const viewportKey = `${graphPath}:${encodeURIComponent(scenarioKey)}:${showImpacts}`;
  const panelPosition = `${viewportKey}:${panel}`;
  const exportStatus = exportResult?.target === panelPosition ? exportResult.status : undefined;
  const listMode = compact || readingMode === "list";
  const loadingSummary = summaryRequest.phase === "loading";
  const loadingScene = scenarioKnown && scenarioRequest.phase === "loading";
  const hasScenarioTabs = !!summary?.scenarios.length;
  const loadingGraph = loadingSummary || loadingScene;
  const savedPosition = restorePosition &&
    (restorePosition.graphPath || initialGraphPath.current) === graphPath ? restorePosition : undefined;

  useLayoutEffect(() => {
    if (more.current) more.current.open = false;
    setGenerationGraph("");
  }, [graphPath]);

  useLayoutEffect(() => {
    if (!scene || settledPosition.current === panelPosition) return;
    settledPosition.current = panelPosition;
    if (view.current && savedPosition && (!savedPosition.sceneKey || savedPosition.sceneKey === scene.key)) {
      view.current.scrollTop = savedPosition.scrollTop;
    }
  }, [panelPosition, savedPosition, scene]);

  useLayoutEffect(() => {
    const layout = sceneLayout.current;
    if (!layout || !scene) return;
    const rememberHeight = () => { lastLayoutHeight.current = layout.offsetHeight; };
    rememberHeight();
    const observer = new ResizeObserver(rememberHeight);
    observer.observe(layout);
    return () => observer.disconnect();
  }, [scene]);

  function select(target: Partial<Pick<Route, "panel" | "step" | "edge" | "effect" | "impact">>) {
    onNavigate({ scenario: scenarioKey, ...target }, readingPosition());
    const detailPanel = details.current;
    if (detailPanel?.parentElement &&
      !getComputedStyle(detailPanel.parentElement).gridTemplateColumns.trim().includes(" ")) {
      detailPanel.focus();
    }
  }
  const selectStep = (step: string) => select({ step });
  const selectEdge = (edge: string) => select({ edge });
  const selectEffect = (effect: string) => select({ effect, panel: "impact" });
  const selectImpact = (impact: string) => select({ impact, panel: "impact" });
  const selectedViewport = viewports.current.get(viewportKey) ?? (
    savedPosition && (!savedPosition.sceneKey || scenarioKey === savedPosition.sceneKey) &&
      (savedPosition.viewportShowsImpacts ?? showImpacts) === showImpacts ? savedPosition.viewport : undefined
  );
  const readingPosition = (): GraphReadPosition => ({
    scrollTop: view.current?.scrollTop || 0,
    graphPath,
    sceneKey: scenarioKey,
    viewport: viewports.current.get(viewportKey) ?? selectedViewport,
    viewportShowsImpacts: showImpacts,
    readingMode,
  });

  function rememberViewport(position: GraphViewport) {
    viewports.current.delete(viewportKey);
    viewports.current.set(viewportKey, position);
    if (viewports.current.size > 64) viewports.current.delete(viewports.current.keys().next().value!);
  }

  const open = (target: GraphLocation) => onOpen(target, readingPosition());
  const preview = (source: GraphSource) => onPreview(source, {
    ...sourceLocation(source),
    ...(summary?.source_release_id && { release: summary.source_release_id, analysis: "" }),
  }, readingPosition());
  const defaultStep = !route.edge && !route.effect && !route.impact ? scene?.start_step : undefined;
  const selectedStep = scene?.steps.find(
    (row) => row.key === (route.step || defaultStep),
  );
  const selectedEdge = scene?.transitions.find((row) => row.key === route.edge);
  const selectedEffect = scene?.effects.find((row) => row.key === route.effect);
  const selectedImpact = scene?.impacts?.find((row) => row.key === route.impact);

  function switchPanel(next: GraphPanel) {
    if (next === panel) return;
    const selection = next === "flow" && (route.effect || route.impact)
      ? { step: selectedEffect?.step_key || selectedImpact?.source_step_key || "" }
      : {};
    onNavigate({ panel: next, scenario: scenarioKey, ...selection }, readingPosition());
  }

  const missingTarget = !!(
    scene &&
    ((route.step && !selectedStep) || (route.edge && !selectedEdge) ||
      (route.effect && !selectedEffect) || (route.impact && !selectedImpact))
  );

  async function exportImage() {
    if (!scene || !summary || exportStatus === "loading") return;
    setExportResult({ target: panelPosition, status: "loading" });
    try {
      const { exportBusinessGraphPng } = await import("./businessGraphExport");
      await exportBusinessGraphPng({
        scene,
        title: summary.title,
        version: summary.release_no || "当前资料",
        showImpacts,
      });
      setExportResult((active) => active?.target === panelPosition ? { ...active, status: "complete" } : active);
    } catch {
      setExportResult((active) => active?.target === panelPosition ? { ...active, status: "failed" } : active);
    }
  }

  function closeMore() {
    if (!more.current) return;
    more.current.open = false;
    more.current.querySelector("summary")?.focus();
  }

  return (
    <section className="business-graph" ref={view} aria-label="图谱">
      <div className="business-graph-frame">
        <header className="business-graph-header">
          <div>
            {onBack && <button
              type="button"
              className="business-graph-back"
              onClick={() => onBack(summary?.menu)}
            >
              <ArrowLeft size={15} aria-hidden="true" />
              {backLabel || (summary ? `返回${summary.menu.label}` : "返回原型")}
            </button>}
            <div className="business-graph-title">
              <h1>
                <Network size={25} aria-hidden="true" />
                {summary?.title || "图谱"}
              </h1>
              {summary && <span>{route.graph_revision ? "固定图谱修订（只读）" : route.release && !generationAnalysis
                ? <>历史版本（只读）{summary.release_no && <> · <b>{summary.release_no}</b></>}</>
                : "当前工作区"}</span>}
            </div>
          </div>
          {summary && (
            <div className="business-graph-top-actions">
              {onHistory && (
                <button type="button" id="studio-graph-history" className="workspace-history-action"
                  onClick={() => onHistory(summary.title, readingPosition())}>
                  <Clock3 size={15} aria-hidden="true" /> 图谱历史
                </button>
              )}
              {canEvolve && !!summary.scenarios.length && (
                <button type="button" className="primary" disabled={!scene} onClick={() => setEvolutionGraph(graphPath)}>
                  分析资料变化
                </button>
              )}
              {canGenerate && (
                <button type="button" className={canEvolve && summary.scenarios.length ? undefined : "primary"} onClick={() => setGenerationGraph(graphPath)}>
                  <Sparkles size={15} aria-hidden="true" />
                  AI 生成图谱
                </button>
              )}
              <details
                className="business-graph-more"
                ref={more}
                onBlur={(event) => {
                  if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) {
                    event.currentTarget.open = false;
                  }
                }}
                onKeyDown={(event) => {
                  if (event.key === "Escape" && event.currentTarget.open) {
                    event.preventDefault();
                    event.stopPropagation();
                    closeMore();
                  }
                }}
              >
                <summary><Ellipsis size={16} aria-hidden="true" /> 更多</summary>
                <div>
                  {!!summary.scenarios.length && (
                    <button type="button" onClick={() => { closeMore(); void exportImage(); }}
                      disabled={!scene || missingTarget || exportStatus === "loading"}>
                      <Download size={15} aria-hidden="true" />
                      导出 PNG
                    </button>
                  )}
                  <button type="button" onClick={() => { closeMore(); onGaps(readingPosition()); }}>
                    <ListChecks size={15} aria-hidden="true" />
                    资料缺口
                  </button>
                </div>
              </details>
            </div>
          )}
          {exportStatus && <span className="business-graph-export-status" role="status">{{
            loading: "正在生成图片…",
            complete: "已生成 PNG",
            failed: "图片导出失败，请重试",
          }[exportStatus]}</span>}
        </header>
        {summaryRequest.phase === "failed" && (
          <p role="alert">
            图谱暂时无法读取{" "}
            <button
              type="button"
              onClick={() => setRetry((value) => value + 1)}
            >
              重试
            </button>
          </p>
        )}
        {!summary && !["loading", "failed"].includes(summaryRequest.phase) && (
          <p role="status">当前版本中没有可读取的关联图谱。</p>
        )}
        {summary && !summary.scenarios.length && (
          <p role="status">该模块暂无可查看的图谱资料。</p>
        )}
        {generation && !canGenerate && generation.reason && (diagnostic || !summary?.scenarios.length) && (
          <p className="business-graph-generation-unavailable" role="status">{generation.reason}</p>
        )}
        {!canGenerate && generationRequest.phase === "failed" && (diagnostic || !summary?.scenarios.length) && (
          <p className="business-graph-generation-unavailable" role="status">
            无法读取图谱生成状态
            <button type="button" onClick={() => setRetry((value) => value + 1)}>重试</button>
          </p>
        )}
        {(hasScenarioTabs || loadingSummary) && (
          <>
            <div
              className="business-graph-scenarios"
              role="group"
              aria-label="业务场景"
            >
              {loadingSummary && <span className="business-graph-scenario-placeholder" aria-hidden="true" />}
              {summary?.scenarios.map((row) => (
                <button
                  type="button"
                  key={row.key}
                  aria-pressed={row.key === scenarioKey}
                  onClick={() => {
                    if (row.key !== scenarioKey)
                      onNavigate({ scenario: row.key, step: "", edge: "" }, readingPosition());
                  }}
                >
                  {row.label}
                </button>
              ))}
            </div>
            <nav className="business-graph-tabs" aria-label="图谱视图">
              {graphPanels.map((key) => (
                <button
                  type="button"
                  key={key}
                  disabled={!hasScenarioTabs}
                  aria-current={panel === key ? "page" : undefined}
                  onClick={() => switchPanel(key)}
                >
                  {panelNames[key]}
                </button>
              ))}
            </nav>
          </>
        )}
        <div className="business-graph-layout" ref={sceneLayout}
          hidden={!hasScenarioTabs && !loadingSummary}
          style={loadingGraph && lastLayoutHeight.current ? { minHeight: lastLayoutHeight.current } : undefined}>
          <section className="business-graph-content" aria-label={panelNames[panel]}>
            <div className="business-graph-content-heading">
              <h2>
                <Workflow size={18} aria-hidden="true" />
                {panel === "flow" ? listMode ? "主路径" : "流程画布" : panelNames[panel]}
              </h2>
              <div className="business-graph-canvas-actions">
                {panel !== "data" && !compact && (
                  <button type="button" onClick={() => {
                    const next = listMode ? "canvas" : "list";
                    setReadingMode(next);
                    onRememberPosition({ ...readingPosition(), readingMode: next });
                  }}>
                    {listMode ? "切换为画布" : "切换为列表"}
                  </button>
                )}
                {scene && openGaps.length > 0 && <ScenarioGaps key={viewportKey} scene={scene} gaps={openGaps} />}
              </div>
            </div>
            {loadingGraph && (
              <div className="business-graph-loading" data-canvas={panel !== "data" && !listMode}
                data-impact={showImpacts} role="status">
                {loadingSummary ? "正在读取关联图谱…" : "正在读取业务场景…"}
              </div>
            )}
            {!loadingGraph && hasScenarioTabs && !scene && (
              scenarioKnown && scenarioRequest.phase === "failed"
                ? <p role="alert">场景暂时无法读取{" "}
                  <button type="button" onClick={() => setRetry((value) => value + 1)}>重试</button>
                </p>
                : <p role="status">当前版本中没有可读取的指定场景。</p>
            )}
            {scene && (
              <>
                <p className="business-graph-muted">{scene.applicability}</p>
                {panel !== "data" && !listMode && (
                  <Suspense fallback={<p role="status">正在载入流程画布…</p>}>
                    <BusinessGraphCanvas
                      key={viewportKey}
                      scene={scene}
                      stepKey={selectedStep?.key || ""}
                      edgeKey={route.edge}
                      effectKey={route.effect}
                      impactKey={route.impact}
                      showImpacts={showImpacts}
                      onSelectStep={selectStep}
                      onSelectEdge={selectEdge}
                      onSelectEffect={selectEffect}
                      onSelectImpact={selectImpact}
                      restoreViewport={selectedViewport}
                      onViewportChange={rememberViewport}
                      onViewportChangeEnd={() => onRememberPosition(readingPosition())}
                    />
                  </Suspense>
                )}
                {panel === "flow" && listMode && (
                  <Flow
                    scene={scene}
                    stepKey={selectedStep?.key || ""}
                    edgeKey={route.edge}
                    selectStep={selectStep}
                    selectEdge={selectEdge}
                  />
                )}
                {panel === "impact" && listMode && (
                  <>
                    <InfluenceList scene={scene} onSelectImpact={selectImpact} onSelectEffect={selectEffect} />
                    <Impact scene={scene} stepKey={route.edge ? "" : selectedStep?.key || ""} selectStep={selectStep} />
                  </>
                )}
                {panel === "data" && (
                  <DataTable
                    effects={scene.effects}
                    scene={scene}
                    onSource={preview}
                  />
                )}
              </>
            )}
          </section>
          <aside
            className="business-graph-details"
            aria-label="选中项详情"
            ref={details}
            tabIndex={-1}
            hidden={!scene && !loadingGraph}
          >
            {scene && (missingTarget ? (
              <p role="status">
                当前版本中无法读取该位置。可选择其他步骤。
              </p>
            ) : (
              <Details
                key={`${scene.key}:${(selectedImpact || selectedEffect || selectedEdge || selectedStep)?.key || ""}`}
                scene={scene}
                step={selectedStep}
                edge={selectedEdge}
                effect={selectedEffect}
                impact={selectedImpact}
                onSelectStep={selectStep}
                onSelectEdge={selectEdge}
                onSelectEffect={selectEffect}
                onSelectImpact={selectImpact}
                onOpen={open}
                onPreview={preview}
              />
            ))}
            {selectedStep && !route.graph_revision && (
              <details onToggle={(event) => setFactsGraph(event.currentTarget.open ? graphPath : "")}>
                <summary>节点变更记录</summary>
                {factResult.phase === "loading" && <p role="status">正在读取变更…</p>}
                {factResult.phase === "failed" && <p role="alert">当前无法读取变更记录。</p>}
                {factResult.phase === "ready" && (() => {
                  const groups = factResult.data?.groups?.filter(({ change, evidence_review: review }) =>
                    ("step_key" in change && change.step_key === selectedStep.key) ||
                    review?.affected.some((field) => field.kind === "step" && field.key === selectedStep.key));
                  if (!groups?.length) return <p>当前图谱修订没有此节点的增量变更记录。</p>;
                  const records = groups.map((group) => (
                    <section key={group.id}>
                      <h4>{group.document_label} · {group.section_label}</h4>
                      <p>{group.after}</p>
                      <blockquote>{group.change.source?.quote || group.evidence_review?.quote}</blockquote>
                      {factResult.data?.conflict_resolutions?.filter((decision) => decision.group_id === group.id)
                        .map((decision) => <div key={decision.group_id}>
                          <p>适用依据及理由：{decision.reason}</p>
                          {factResult.data?.alternative_groups?.filter((alternative) =>
                            group.conflict_with.includes(alternative.id)).map((alternative) => <blockquote key={alternative.id}>
                            <strong>{alternative.document_label} · {alternative.section_label}</strong>
                            <p>{alternative.change.source?.quote}</p>
                          </blockquote>)}
                        </div>)}
                    </section>
                  ));
                  if (groups.length <= 3) return records;
                  const chapterCount = new Set(groups.map((group) =>
                    JSON.stringify([group.document_label, group.section_label]))).size;
                  return <>
                    <p>本次变更涉及 {chapterCount} 个关联章节。</p>
                    <details>
                      <summary>查看完整变更依据</summary>
                      {records}
                    </details>
                  </>;
                })()}
              </details>
            )}
          </aside>
        </div>
        {canEvolve && evolutionGraph === graphPath && scene && (
          <BusinessGraphEvolution key={`${graphPath}:${scene.key}`} project={route.project} analysis={route.analysis}
            graph={route.graph} scene={scene} initialStep={selectedStep?.key}
            onClose={() => setEvolutionGraph("")} onApplied={(step) => {
              setEvolutionGraph("");
              onNavigate({ step, edge: "", effect: "", impact: "" }, readingPosition());
              onEvolutionApplied?.();
            }} />
        )}
        {generationOpen && summary && (
          <BusinessGraphGeneration
            key={route.graph_job || graphPath}
            initialJob={route.graph_job}
            route={route}
            endpoint={generationEndpoint}
            scope={generationScope}
            status={generation}
            appendRelease={appendRelease}
            appendStatus={appendStatus}
            appendFailed={appendRequest.phase === "failed" || (sameGenerationRelease && generationRequest.phase === "failed")}
            readReleaseNo={summary.release_no}
            onClose={() => {
              setGenerationGraph("");
              if (route.graph_job) onNavigate({ graph_job: "" }, readingPosition());
            }}
            onSaved={(saved) => {
              setGenerationGraph("");
              setRetry((value) => value + 1);
              onSaved(summary.source_release_id && route.analysis
                ? { ...saved, analysis_set_id: route.analysis } : saved, summary.menu);
            }}
          />
        )}
      </div>
    </section>
  );
}
