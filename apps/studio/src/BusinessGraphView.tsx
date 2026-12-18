import { graphReading, type ReadingNote } from "./graphReading";
import "./graphReading.css";
import { GraphMaintenance, type Focus } from "./GraphMaintenance";
import { graphExcerpts, type GraphPagePosition } from "./businessGraph";
import { ReferenceDialog } from "./ReferencePreview";
import type { EvolutionFacts } from "./BusinessGraphEvolution";
import { evolutionPath } from "./graphEvolutionPath";
import { type ReactNode, lazy, Suspense, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import {
  Eye,
  Maximize2,
  Minimize2,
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
  PanelRight,
  ChevronDown,
  List,
  Table2,
  Settings2,
  PanelsTopLeft,
  Server,
  Sparkles,
  Workflow,
} from "lucide-react";
import { useGraphDetailsSlot } from "./GraphFullscreenDetails";
import { DataOverview, documentedWrite, effectText, operationNames } from "./GraphDataChanges";
import { GraphExcerpt, hasGraphMarkdown } from "./GraphExcerpt";
import {
  graphEndpoint,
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
  type GraphPanel,
  type Route,
} from "./studioNavigation";
import { GraphCanvas } from "./graphChunks";
import "./BusinessGraphView.css";
import { GraphQuickLook } from "./GraphQuickLook";

const BusinessGraphEvolution = lazy(() => import("./BusinessGraphEvolution"));
const BusinessGraphGeneration = lazy(() => import("./BusinessGraphGeneration"));

export type GraphLocation = Pick<Route, "view"> & Partial<Pick<Route, "release" | "analysis">> &
  (
    | Pick<Route, "doc" | "section" | "reader">
    | Pick<Route, "package" | "page_ref" | "binding">
    | Pick<Route, "graph" | "scenario" | "panel" | "package">
  );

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
function ReadingEntry({ item }: { item: ReadingNote }) {
  return <div className="reading-note">
    {item.condition && !item.text.startsWith(item.condition) &&
      <div className="reading-condition"><GraphExcerpt text={item.condition} /></div>}
    <GraphExcerpt text={item.text} />
  </div>;
}

function ReadingSection({ label, items }: { label: string; items: ReadingNote[] }) {
  const [open, setOpen] = useState(false);
  return <details onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{label}（{items.length}）</summary>
    {open && items.map((item, i) => <ReadingEntry key={i} item={item} />)}
  </details>;
}

function StepReading({ step, sources, scene }: { scene: GraphScenario; step: GraphStep; sources: Map<string, GraphEvidence> }) {
  const plan = graphReading(step, sources, scene);
  return <div className="graph-reading">
    <GraphExcerpt text={step.action} />
    {plan.routes.length > 0 && <section className="reading-group reading-next">
      <h4>后续处理</h4>
      {plan.routes.map(route => <div key={route}>{route}</div>)}
    </section>}
    {plan.total > 0 && <div aria-label="业务知识">
      {plan.groups.map(group => <section key={group.label} className="reading-group">
        <h4>{group.label}</h4>
        {group.items.map((item, i) => <ReadingEntry key={i} item={item} />)}
      </section>)}
      {plan.archived > 0 && <details>
        <summary>{plan.summary}</summary>
        <div className="reading-audit">{plan.audit}</div>
        <div className="reading-archive">{plan.sections.map(group =>
          <ReadingSection key={group.label} {...group} />)}</div>
      </details>}
    </div>}
  </div>;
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
  const [showBranches, setShowBranches] = useState(false);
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
        <div className="business-graph-branches">
          <button type="button" aria-haspopup="dialog" data-selected={selectedBranch} onClick={() => setShowBranches(true)}>
            <GitBranch size={16} aria-hidden="true" />
            <span className="business-graph-branch-summary">
              分支路径
              {Array.from(branchStarts, (key) => (
                <span className="business-graph-branch-tag" key={key}>{steps.get(key)?.label}</span>
              ))}
            </span>
          </button>
          {showBranches && <ReferenceDialog title="分支路径" onClose={() => setShowBranches(false)}>
          <ul>
            {branches.map((edge) => (
              <li key={edge.key}>
                <button
                  type="button"
                  className="business-graph-branch-edge"
                  aria-pressed={edgeKey === edge.key}
                  onClick={() => { setShowBranches(false); selectEdge(edge.key); }}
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
                  onClick={() => { setShowBranches(false); selectStep(edge.to_step); }}
                >
                  查看目标步骤
                </button>
              </li>
            ))}
          </ul>
          </ReferenceDialog>}
        </div>
      )}
    </>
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
                            `${operationNames[effect.operation]} ${effect.display_label || objects.get(effect.object_key)?.label || ""}`,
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

function NodeHistory({ path, selectedStep }: { path: string; selectedStep: GraphStep }) {
  const factResult = useGraphResource<EvolutionFacts | null>(path);
  return <>
    {factResult.phase === "unavailable" && <p>当前版本没有可读取的变更记录。</p>}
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
            {records}
          </>;
        })()}
  </>;
}

type NodeTab = "业务说明" | "数据变化" | "关联资料" | "分支与影响" | "变更记录";
type NodeResult = {
  evidence_count?: number;
  document_ids?: Record<string, string>;
  pages?: Record<string, GraphPagePosition>;
  effects: GraphEffect[]; data_objects: GraphScenario["data_objects"]; has_details: boolean; step: GraphStep; module: GraphScenario["modules"][number]; evidence: GraphEvidence[] };

function NodeDialog({ title, tabs, active, onChange, onClose, children }: {
  title: string; tabs: NodeTab[]; active: NodeTab; onChange: (tab: NodeTab) => void;
  onClose: () => void; children: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  return <ReferenceDialog title={title} onClose={onClose}
    className={`graph-node-dialog${expanded ? " expanded" : ""}`}>
    <nav aria-label="节点详情分类">
      {tabs.map(tab => <button type="button" key={tab} aria-pressed={active === tab}
        onClick={() => onChange(tab)}>{tab}</button>)}
      <button type="button" aria-label={expanded ? "还原窗口" : "最大化窗口"} onClick={() => setExpanded(!expanded)}>
        {expanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
      </button>
    </nav>
    <div key={active} className="graph-node-body" tabIndex={0}>{children}</div>
  </ReferenceDialog>;
}

function Details({
  edit, node, nodePath, history, scene, gaps, onRelated, relatedPhase,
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
  edit?: (ai: boolean) => void;
  nodePath: string;
  gaps: GraphScenario["gaps"];
  onRelated: () => void;
  relatedPhase: string;
  node: ReturnType<typeof useGraphResource<NodeResult>>;
  history?: ReactNode;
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
  const [tab, setTab] = useState<NodeTab>();
  const detail = node.phase === "ready" && node.data.step.key === step?.key ? node.data : undefined;
  const needsSources = (detail?.evidence_count ?? 0) > (detail?.evidence.length ?? 0);
  const full = useGraphResource<NodeResult>(
    (tab === "业务说明" && detail?.has_details) || (tab === "关联资料" && needsSources) ? nodePath + "&details=true" : "", 0, 0, undefined, nodePath,
  );
  if (!step && !edge && !effect && !impact) return <p>选择步骤或连线查看详情。</p>;
  const description = detail?.has_details ? full.phase === "ready" ? full.data : undefined : detail;
  const module = detail?.module ?? scene.modules.find((row) => row.key === step?.module_key);
  const expanded = full.phase === "ready" ? full.data : detail;
  const sources = new Map(
    (expanded?.evidence ?? scene.evidence).map((item) => [item.key, {
      ...item, document_id: expanded?.document_ids?.[item.document_revision_id],
    }]),
  );
  const objects = new Map(
    (detail?.data_objects ?? scene.data_objects).map((object) => [object.key, object]),
  );
  const documents = (impact?.evidence_keys || effect?.evidence_keys || edge?.evidence_keys || expanded?.step.evidence_keys || [])
    .map((key) => sources.get(key))
    .filter((source) => source !== undefined);
  const hasStepSelection = !!step && !(edge || effect || impact);
  // The canvas carries only a short prefix. Render Markdown from the selected node's complete action.
  const action = detail?.step.action ?? (step && step.action.length < 121 ? step.action : undefined);
  const effects = hasStepSelection ? detail?.effects ?? [] : [];
  const writes = effects.filter(documentedWrite);
  const reads = effects.filter((row) => row.operation === "read");
  const impacts = (scene.impacts ?? []).filter((row) => effect
    ? row.source_effect_keys.includes(effect.key)
    : hasStepSelection && row.source_step_key === step?.key);
  const prototypes = hasStepSelection ? (module?.prototype_refs ?? []).map(ref => ({
    ...ref, position: ref.page_ref ? detail?.pages?.[ref.page_ref] : undefined,
  })) : [];
  const mainDocuments = hasStepSelection ? primaryGraphDocuments(documents) : documents;
  const documentCount = detail?.evidence_count ?? documents.length;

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
  const tabs: NodeTab[] = ["业务说明"];
  if (effects.length) tabs.push("数据变化");
  if (hasStepSelection) tabs.push("关联资料");
  if (hasStepSelection) tabs.push("分支与影响");
  if (history) tabs.push("变更记录");
  const status = hasStepSelection && !detail && (node.phase === "loading"
    ? <p role="status">正在读取节点资料…</p>
    : <p role="alert">无法读取此节点资料，请刷新图谱。</p>);
  const sourcesList = <>
    {prototypes.length > 0 && <section><h4>关联原型</h4>{prototypes.map(source =>
      <SourceButton key={source.package_key + (source.binding_id || source.page_ref)} source={source} onPreview={onPreview} />
    )}</section>}
    {documents.length > 0 && <section><h4>关联文档</h4>{documents.map(source =>
      <SourceButton key={source.key} source={source} onPreview={onPreview} />
    )}</section>}
  </>;
  return (
    <>
      <p className="business-graph-kicker">
        {impact ? impactType : effect ? "数据变化" : edge ? transitionNames[edge.kind] : module?.label}
      </p>
      <div className="graph-node-heading"><h3>{impact?.label || (effect ? effect.display_label || objects.get(effect.object_key)?.label : edge ? `${from || ""} → ${to || ""}` : step?.label)}</h3>
        {hasStepSelection && edit && <button type="button" onClick={() => edit(true)}>AI 调整</button>}
        {(effect || impact) && edit && <button type="button" onClick={() => edit(true)}>AI 微调</button>}
        {(hasStepSelection || effect || impact) && edit && <button type="button" onClick={() => edit(false)}>微调</button>}
        {hasStepSelection && <button type="button" aria-haspopup="dialog" onClick={() => setTab("业务说明")}>
          <Eye size={15} aria-hidden="true" />详情
        </button>}
      </div>
      {impact?.display_note && <div className="business-graph-node-text">{impact.display_note}</div>}
      {effect?.display_note && <div className="business-graph-node-text">{effect.display_note}</div>}
      {hasStepSelection ? action && <div className="business-graph-node-text"><GraphExcerpt text={action} /></div>
        : edge?.outcome && <div className="business-graph-node-text"><GraphExcerpt text={edge.outcome} /></div>}
      {writes.length > 0 && <section className="business-graph-detail-group" aria-label="本步写入">
        <h4>本步写入</h4>
        <ul>{writes.map((row) => <li key={row.key}>
          <button className="business-graph-link" type="button" onClick={() => onSelectEffect(row.key)}>
            {operationNames[row.operation]} {row.display_label || objects.get(row.object_key)?.label}
          </button>
          {effectText(row.timing) && <small>{row.timing}</small>}
        </li>)}</ul>
      </section>}
      {reads.length > 0 && <button className="graph-section-button" type="button" aria-haspopup="dialog"
        onClick={() => setTab("数据变化")}>读取资料（{reads.length}）</button>}
      {status}
      {prototypes.length > 0 && (
        <section className="business-graph-detail-group" aria-label="关联原型">
          <h4>关联原型</h4>
          {prototypes.slice(0, 2).map((source) => (
            <SourceButton key={`${source.package_key}:${source.binding_id || source.page_ref}`}
              source={source} onPreview={onPreview} />
          ))}
          {prototypes.length > 2 && <button type="button" className="graph-section-button" aria-haspopup="dialog"
            onClick={() => setTab("关联资料")}>全部原型（{prototypes.length}）</button>}
        </section>
      )}
      {mainDocuments.length > 0 && (
        <section className="business-graph-detail-group" aria-label="关联文档">
          <h4>关联文档</h4>
          {mainDocuments.map((source) => (
            <SourceButton key={source.key} source={source} compact={hasStepSelection} onPreview={onPreview} />
          ))}
          {documentCount > mainDocuments.length && <button type="button" className="graph-section-button" aria-haspopup="dialog"
            onClick={() => setTab("关联资料")}>全部文档依据（{documentCount}）</button>}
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
          {gaps.filter((gap) => gap.target_key === impact.key && gap.status !== "已核实").map((gap) => (
            <p key={gap.question} className="business-graph-metric-gap">
              <b>{gap.status === "待验证" && "待验证 · "}{gap.question}</b> {gap.missing_evidence}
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
          {effectText(effect.before) && <><dt>变化前</dt><dd>{effect.before}</dd></>}
          {effectText(effect.after) && <><dt>变化后</dt><dd>{effect.after}</dd></>}
          {effectText(effect.condition) && <><dt>触发条件</dt><dd>{effect.condition}</dd></>}
          {effectText(effect.timing) && <><dt>发生时点</dt><dd>{effect.timing}</dd></>}
          {!effectText(effect.before) && !effectText(effect.after) && <><dt>结果</dt><dd>具体结果待补</dd></>}
        </dl>
      )}
      {!hasStepSelection && related}
      {history && <button type="button" className="graph-section-button" aria-haspopup="dialog"
        onClick={() => setTab("变更记录")}>节点变更记录</button>}
      {tab && <NodeDialog title={step ? `节点详情 · ${step.label}` : "关联资料"}
        tabs={hasStepSelection ? tabs : ["关联资料"]} active={tab} onChange={next => {
          if (next === "分支与影响") onRelated();
          setTab(next);
        }} onClose={() => setTab(undefined)}>
        {tab === "业务说明" && <>
          {status}
          {detail && !description && (full.phase === "loading"
            ? <p role="status">正在读取业务说明…</p> : <p role="alert">无法读取完整业务说明。</p>)}
          {description && <StepReading scene={scene} key={description.step.key} step={description.step} sources={sources} />}
        </>}
        {tab === "数据变化" && effects.map(row => <section key={row.key}>
          <button type="button" className="business-graph-link" onClick={() => onSelectEffect(row.key)}>
            {operationNames[row.operation]} {row.display_label || objects.get(row.object_key)?.label}
          </button>
          {[row.field, row.timing, row.condition].map((value, index) => effectText(value) &&
            <p key={index}>{["字段", "发生时点", "触发条件"][index]} · {value}</p>)}
          {effectText(row.before) && <p>变化前 · {row.before}</p>}
          {effectText(row.after) && <p>变化后 · {row.after}</p>}
        </section>)}
        {tab === "关联资料" && <>{status}{sourcesList}
          {needsSources && full.phase !== "ready" && (full.phase === "loading"
            ? <p role="status">正在读取全部文档依据…</p> : <p role="alert">无法读取全部文档依据。</p>)}
          {!status && !documents.length && !prototypes.length && <p>暂无关联资料。</p>}
        </>}
        {tab === "分支与影响" && <>{related}
          {relatedPhase === "loading" && <p role="status">正在读取下游影响…</p>}
          {relatedPhase === "ready" && !branches.length && !impacts.length && <p>没有可显示的分支或下游影响。</p>}
          {["failed", "unavailable"].includes(relatedPhase) && <p role="alert">暂时无法读取下游影响。</p>}
        </>}
        {tab === "变更记录" && history}
      </NodeDialog>}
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

function GraphViewOptions({ children }: { children: ReactNode }) {
  const menu = useRef<HTMLDetailsElement>(null);
  function close() {
    if (!menu.current) return;
    menu.current.open = false;
    menu.current.querySelector("summary")?.focus();
  }
  useEffect(() => {
    function dismiss(event: PointerEvent) {
      const el = menu.current;
      if (el?.open && event.target instanceof Node && !el.contains(event.target)) el.open = false;
    }
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, []);
  return (
    <details ref={menu} className="business-graph-menu graph-view-options"
      onBlur={event => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
      }}
      onKeyDown={event => {
        if (event.key === "Escape" && event.currentTarget.open) {
          event.preventDefault();
          event.stopPropagation();
          close();
        }
      }}>
      <summary>视图<ChevronDown size={14} aria-hidden="true" /></summary>
      <div onClick={event => {
        if (event.target instanceof Element && event.target.closest("button")) close();
      }}>{children}</div>
    </details>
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
                <b>{gap.status === "待验证" && "待验证 · "}{gap.question}</b>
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
  onWarmPreview,
  refreshKey = 0,
  assessmentRevision,
  onSummary,
  onRead,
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
  quickLook,
}: {
  route: Route;
  generationAnalysis: string;
  canEditGraph?: boolean;
  onEvolutionApplied?: () => void;
  onWarmPreview?: (hasDocument: boolean) => void;
  refreshKey?: number;
  assessmentRevision?: number;
  onSummary?: () => void;
  onRead?: (sequence: number) => void;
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
  quickLook?: { onClose: () => void; onEnter: () => void };
}) {
  const [retry, setRetry] = useState(0);
  const [exportResult, setExportResult] = useState<{ target: string; status: "loading" | "complete" | "failed" }>();
  const [generationGraph, setGenerationGraph] = useState("");
  const [evolutionGraph, setEvolutionGraph] = useState("");

  const [readingMode, setReadingMode] = useState(restorePosition?.readingMode ?? "canvas");
  const [compactCanvas, setCompactCanvas] = useState(false);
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
  const [editing, setEditing] = useState<Focus>();
  function adjustWithAI(target: Focus) {
    setEditing(undefined);
    setFocus(target);
    setGenerationGraph(graphPath);
  }
  const [focus, setFocus] = useState<Focus>();
  useEffect(() => { setEditing(undefined); setFocus(undefined); }, [graphPath]);
  const canEvolve = diagnostic && canEditGraph && !!route.analysis && !route.release && !route.graph_revision;
  const initialGraphPath = useRef(graphPath);
  const settledPosition = useRef("");
  const requestKey = `${refreshKey}:${retry}`;
  // The first visit can read the default canvas in the summary transaction.
  // Keep this decision stable as node selection adds a scenario to the URL.
  const [entry, setEntry] = useState({ graphPath, combine: !route.scenario });
  if (entry.graphPath !== graphPath) setEntry({ graphPath, combine: !route.scenario });
  const readScope = `${route.project}?${query}`;
  const summaryRequest = useGraphResource<GraphSummary>(
    entry.combine ? graphPath + "&canvas=true" : graphPath, requestKey, 0, onRead, readScope,
  );
  const summary =
    summaryRequest.phase === "ready" &&
    summaryRequest.data.graph_key === route.graph &&
    (route.release ? summaryRequest.data.release_id === route.release : summaryRequest.data.analysis_set_id === route.analysis)
      ? summaryRequest.data
      : undefined;
  useEffect(() => {
    if (summaryRequest.phase === "loading" || !onSummary) return;
    // Allow first-node reads to finish before projecting all accessible modules.
    const timer = window.setTimeout(onSummary, 300);
    return () => window.clearTimeout(timer);
  }, [summaryRequest.phase, onSummary]);
  const maintain = canEditGraph && !quickLook && !!route.analysis && !route.release && !route.graph_revision &&
    !!summary?.source_release_id;
  const generationEndpoint = `${base}/generation`;
  const generationScope: GraphScope = generationAnalysis
    ? { analysis_set_id: generationAnalysis }
    : scope;
  const canCheckGeneration = !quickLook && !route.graph_revision && !!summary && (diagnostic || !summary.scenarios.length || generationGraph === graphPath)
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
  const initial = summary?.initial_scene;
  const combined = initial && initial.key === scenarioKey;
  const scenarioPath = `${base}/scenarios/${encodeURIComponent(scenarioKey)}`;
  const scenarioRequest = useGraphResource<GraphScenario>(
    !combined && (scenarioKnown || (!entry.combine && !summary && !!route.scenario))
      ? `${scenarioPath}?${query}&canvas=true`
      : "",
    requestKey,
    0, onRead, readScope,
  );
  const topology = combined ? initial :
    scenarioKnown && scenarioRequest.phase === "ready" &&
    scenarioRequest.data.key === scenarioKey
      ? scenarioRequest.data
      : undefined;
  const [relatedPath, setRelatedPath] = useState("");
  const resource = `${scenarioPath}?${query}`;
  const needsRelated = panel !== "flow" || !!route.edge || !!route.effect || !!route.impact;
  const related = useGraphResource<GraphScenario>(
    topology && (needsRelated || relatedPath === resource) ? resource + "&part=related" : "",
    requestKey, 0, onRead, readScope,
  );
  const extra = related.phase === "ready" ? related.data : undefined;
  const scene = useMemo(() => !topology || !extra ? topology : ({
    ...topology, effects: extra.effects, data_objects: extra.data_objects,
    evidence: extra.evidence, impacts: extra.impacts,
  }), [topology, extra]);
  // Gap reassessment changes neither the canvas object nor the selected node.
  const gapRead = useGraphResource<GraphScenario>(
    topology && !quickLook ? resource + "&part=gaps" : "", requestKey, assessmentRevision, onRead, readScope,
  );
  const openGaps = gapRead.phase === "ready" ? gapRead.data.gaps.filter(({ status }) => status !== "已核实") : [];
  const viewportKey = `${graphPath}:${encodeURIComponent(scenarioKey)}:${showImpacts}`;
  const detailSlot = useGraphDetailsSlot();
  const [hideDetails, setHideDetails] = useState(false);
  const panelPosition = `${viewportKey}:${panel}`;
  const exportStatus = exportResult?.target === panelPosition ? exportResult.status : undefined;
  const listMode = compact ? !compactCanvas : readingMode === "list";
  const loadingSummary = summaryRequest.phase === "loading";
  const loadingScene = !combined && scenarioKnown && scenarioRequest.phase === "loading";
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
    if (detailPanel && sceneLayout.current && !detailPanel.closest(".business-graph-canvas-surface[open]") &&
      !getComputedStyle(sceneLayout.current).gridTemplateColumns.trim().includes(" ")) {
      detailPanel.focus();
    }
  }
  const selectStep = (step: string) => select({ step });
  const selectEdge = (edge: string) => select({ edge });
  const selectEffect = (effect: string) => select({ effect, panel: panel === "data" ? "data" : "impact" });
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
  const excerpts = useMemo(() => graphExcerpts(route.project), [readScope, requestKey]);
  const preview = (source: GraphSource) => onPreview(
    "document_id" in source && source.document_id
      ? { ...source, excerpt: (release: string) => excerpts(source, release) } : source, {
    ...sourceLocation(source),
    ...(summary?.source_release_id && { release: summary.source_release_id, analysis: "" }),
  }, readingPosition());
  const defaultStep = !route.edge && !route.effect && !route.impact ? scene?.start_step : undefined;
  const selectedStep = scene?.steps.find(
    (row) => row.key === (route.step || defaultStep),
  );
  const nodePath = selectedStep && !route.edge && !route.impact && !route.effect
      ? `${scenarioPath}/nodes/${encodeURIComponent(selectedStep.key)}?${query}&compact=true` : "";
  const nextStep = selectedStep && scene?.main_path[scene.main_path.indexOf(selectedStep.key) + 1];
  const adjacent = nodePath && nextStep && scene?.transitions.some(edge =>
    edge.from_step === selectedStep?.key && edge.to_step === nextStep && forwardTransitions.has(edge.kind))
    ? `${scenarioPath}/nodes/${encodeURIComponent(nextStep)}?${query}&compact=true` : "";
  const node = useGraphResource<NodeResult>(
    nodePath, requestKey, 0, onRead, readScope, adjacent,
  );
  const firstDocument = node.phase === "ready" ? node.data.evidence[0] : undefined;
  const documentId = node.phase === "ready" && firstDocument
    ? node.data.document_ids?.[firstDocument.document_revision_id] : undefined;
  const savedRelease = summary?.source_release_id;
  useEffect(() => {
    const connection = (navigator as Navigator & { connection?: { saveData?: boolean; effectiveType?: string } }).connection;
    if (connection?.saveData || connection?.effectiveType?.includes("2g") || quickLook ||
        node.phase !== "ready") return;
    // Keep preview parsing and its fetches off the canvas critical path.
    const warm = window.setTimeout(() => {
      if (!document.hidden) onWarmPreview?.(!!firstDocument);
    }, 300);
    if (!savedRelease || !firstDocument || !documentId) return () => window.clearTimeout(warm);
    const timer = window.setTimeout(() => {
      if (!document.hidden) void excerpts({ ...firstDocument, document_id: documentId }, savedRelease).catch(() => {});
    }, 1250);
    return () => {
      window.clearTimeout(warm);
      window.clearTimeout(timer);
    };
  }, [node.phase, nodePath, firstDocument, documentId, savedRelease, excerpts, quickLook, onWarmPreview]);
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
    if (!scene || !summary || (showImpacts && !extra) || exportStatus === "loading") return;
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

  const canvas = scene && (
    <Suspense fallback={<p role="status">正在载入流程画布…</p>}>
      <GraphCanvas
        key={viewportKey}
        inPreview={!!quickLook}
        scene={showImpacts ? scene : topology!}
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
        detailsContent={detailSlot.content}
      />
    </Suspense>
  );
  const detailView = createPortal(<aside
    className="business-graph-details"
    aria-label="选中项详情"
    ref={details}
    tabIndex={-1}
    hidden={!scene && !loadingGraph}
  >
    {scene && needsRelated && !extra && (related.phase === "loading"
      ? <p role="status">正在读取关联资料…</p>
      : <p role="alert">关联资料暂时无法读取。<button type="button" onClick={() => setRetry(value => value + 1)}>重试</button></p>)}
    {scene && (!needsRelated || extra) && (missingTarget ? (
      <p role="status">
        当前版本中无法读取该位置。可选择其他步骤。
      </p>
    ) : (
      <Details
        edit={maintain && selectedImpact ? (ai) => setEditing({ scene_key: scene.key, impact_key: selectedImpact.key,
          title: selectedImpact.label, suggest: ai })
          : maintain && selectedEffect ? (ai) => setEditing({ scene_key: scene.key, effect_key: selectedEffect.key, suggest: ai,
          title: selectedEffect.display_label || scene.data_objects.find(o => o.key === selectedEffect.object_key)?.label || "数据变化" })
          : maintain && selectedStep ? (ai) => (ai ? adjustWithAI : setEditing)({ scene_key: scene.key,
          node_key: selectedStep.key, title: selectedStep.label }) : undefined}
        node={node} nodePath={nodePath} gaps={openGaps}
        onRelated={() => setRelatedPath(resource)} relatedPhase={related.phase}
        history={selectedStep && !route.graph_revision && <NodeHistory selectedStep={selectedStep}
          path={`${evolutionPath(route.project)}/facts/${encodeURIComponent(route.graph)}?${query}`} />}
        key={`${graphPath}:${requestKey}:${scene.key}:${(selectedImpact || selectedEffect || selectedEdge || selectedStep)?.key || ""}`}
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
  </aside>, detailSlot.content);
  if (quickLook) {
    return <section className="business-graph business-graph-preview-host">
      <GraphQuickLook {...quickLook}
        title={summary?.title || "关联图谱预览"}
        scenes={summary?.scenarios || []} scene={scenarioKey} impact={showImpacts}
        onScene={scenario => onNavigate({ scenario, panel }, readingPosition())}
        onImpact={impact => switchPanel(impact ? "impact" : "flow")}>
        {loadingGraph ? <p role="status">正在读取关联图谱…</p> : scene ? canvas :
          summary && !hasScenarioTabs ? <p role="status">当前图谱尚无可预览的业务场景。</p> :
          <p role="alert">暂时无法读取关联图谱。 <button type="button" onClick={() => setRetry(value => value + 1)}>重试</button></p>}
        {detailView}
      </GraphQuickLook>
    </section>;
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
                className="business-graph-menu business-graph-more"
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
                      disabled={!scene || (showImpacts && !extra) || missingTarget || exportStatus === "loading"}>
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
              {(["flow", "impact"] as const).map((key) => (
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
        <div className="business-graph-layout" data-hide-details={hideDetails} ref={sceneLayout}
          hidden={!hasScenarioTabs && !loadingSummary}
          style={loadingGraph && lastLayoutHeight.current ? { minHeight: lastLayoutHeight.current } : undefined}>
          <section className="business-graph-content" aria-label={panelNames[panel]}>
            <div className="business-graph-content-heading">
              <h2>
                <Workflow size={18} aria-hidden="true" />
                {panel === "flow" ? listMode ? "主路径" : "流程画布" : panelNames[panel]}
              </h2>
              <div className="business-graph-canvas-actions">
                {canEditGraph && generationAnalysis && (route.release || route.graph_revision) &&
                  <button type="button" onClick={() => onNavigate({ analysis: generationAnalysis, release: "",
                    graph_revision: "", scenario: "", step: "", edge: "", impact: "" }, readingPosition())}>前往工作区编辑</button>}
                {maintain && scene && (
                  <button type="button" onClick={() => setEditing({ scene_key: scene.key, title: scene.label })}
                    aria-haspopup="dialog"><Settings2 size={15} aria-hidden="true" />场景设置</button>
                )}
                {scene && (
                  <GraphViewOptions key={scene.key}>
                    {panel !== "data" && (
                      <button type="button" onClick={() => {
                        if (compact) {
                          setCompactCanvas(listMode);
                          return;
                        }
                        const next = listMode ? "canvas" : "list";
                        setReadingMode(next);
                        onRememberPosition({ ...readingPosition(), readingMode: next });
                      }}>
                        {listMode ? <Workflow size={15} /> : <List size={15} />}
                        {listMode ? "切换为画布" : "切换为列表"}
                      </button>
                    )}
                    <button type="button" aria-expanded={!hideDetails} onClick={() => setHideDetails(!hideDetails)}>
                      <PanelRight size={15} />{hideDetails ? "展开节点详情" : "收起节点详情"}
                    </button>
                    <button type="button" onClick={() => switchPanel(panel === "data" ? "flow" : "data")}>
                      {panel === "data" ? <ArrowLeft size={15} /> : <Table2 size={15} />}
                      {panel === "data" ? "返回业务流程" : "查看全部数据变化"}
                    </button>
                  </GraphViewOptions>
                )}
                {scene && gapRead.phase === "failed" && <span role="alert">缺口读取失败</span>}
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
                  canvas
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
                {panel === "data" && extra && (
                  <DataOverview scene={scene} onSource={preview} onSelect={selectEffect} />
                )}
              </>
            )}
          </section>
          <div className="business-graph-details-slot" ref={detailSlot.attach} />
          {detailView}
        </div>
        <Suspense fallback={<p role="status">正在加载图谱工具…</p>}>
          {canEvolve && evolutionGraph === graphPath && scene && (
            <BusinessGraphEvolution key={`${graphPath}:${scene.key}`} project={route.project} analysis={route.analysis}
              graph={route.graph} scene={scene} initialStep={selectedStep?.key}
              onClose={() => setEvolutionGraph("")} onApplied={(step) => {
                setEvolutionGraph("");
                onNavigate({ step, edge: "", effect: "", impact: "" }, readingPosition());
                onEvolutionApplied?.();
              }} />
          )}
          {editing && maintain && appendRelease && <GraphMaintenance endpoint={base} release={appendRelease}
            focus={editing} close={() => setEditing(undefined)}
            ai={() => adjustWithAI(editing)}
            saved={scenario => {
              setEditing(undefined);
              setRetry(n => n + 1);
              if (scenario !== scenarioKey) onNavigate({ scenario, step: "", edge: "", effect: "", impact: "" }, readingPosition());
              onEvolutionApplied?.();
            }} />}
          {generationOpen && summary && (
            <BusinessGraphGeneration
              key={route.graph_job || graphPath}
              focus={focus}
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
                setFocus(undefined);
                setGenerationGraph("");
                if (route.graph_job) onNavigate({ graph_job: "" }, readingPosition());
              }}
              onSaved={(saved) => {
                setFocus(undefined);
                setGenerationGraph("");
                setRetry((value) => value + 1);
                onSaved(summary.source_release_id && route.analysis
                  ? { ...saved, analysis_set_id: route.analysis } : saved, summary.menu);
              }}
            />
          )}
        </Suspense>
      </div>
    </section>
  );
}
