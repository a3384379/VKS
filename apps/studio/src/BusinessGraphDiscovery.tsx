import { useEffect, useRef, useState } from "react";
import { ApiError, api, mutation } from "../../web/src/api";
import BusinessGraphEvolution, { evolutionPath, type Passage, type Proposal } from "./BusinessGraphEvolution";
import type { GraphGapModule, GraphMenu, GraphScenario } from "./businessGraph";
import { ReferenceDialog } from "./ReferencePreview";

const modes = { changes: "本次变更", module: "当前模块", project: "全项目核对" };
const engines = { rules: "本地规则", model: "已选模型" };
const scheduleModes = { off: "关闭", shadow: "影子扫描", review: "扫描并允许审阅" };
const scheduleStates = { off: "已关闭", pending: "等待核对", queued: "任务已排队", caught_up: "已核对最新资料",
  access_changed: "执行权限已变化", needs_attention: "需要核对设置或任务" };
const stages = { queued: "排队中", extracting: "提取资料", matching: "整理事实", ready: "分析完成",
  partial: "部分完成", cancelled: "已取消", failed: "分析失败" };
const stopReasons = {
  cancelled: "分析已取消。已处理的章节仍可核对。",
  job_failed: "分析任务失败。可在项目任务查看故障详情。",
  no_readable_chapters: "当前范围没有可分析资料。",
  window_required: "还有章节待处理。请在原 Studio 窗口继续分析。",
  batch_remaining: "已达到本批章节上限。可继续处理下一批。",
  model_outcome_unknown: "有已发送的模型请求未收到结果。可续跑其他章节。",
  chapters_limited: "有章节因资料范围、模型授权或处理上限未完整分析。",
  chapters_failed: "有章节分析失败。可核对已处理部分的发现。",
};
const coverageLabels = { total: "可读章节", analyzed: "已分析", reused: "复用", queued: "待处理", limited: "受限",
  failed: "失败", outcome_unknown: "模型结果待核对", removed: "已移出范围" };
const classifications = { unassigned: "未归属", suggested: "有候选步骤", ambiguous: "需人工定位", mapped: "已定位",
  ignored: "已忽略", evidence_changed: "依据待复查", verification_needed: "现状待核实", conflict: "冲突待核对" };

type Mode = keyof typeof modes;
type Engine = keyof typeof engines;
type ScheduleMode = keyof typeof scheduleModes;
type Schedule = {
  mode: ScheduleMode;
  engine: Engine;
  status: keyof typeof scheduleStates;
  can_manage: boolean;
  scheduling_paused: boolean;
};
type State = keyof typeof stages;
type DiscoveryState = keyof typeof classifications;
type Release = { id: string; release_no: string };
type Run = {
  id: string;
  target_release_id: string | null;
  mode: Mode;
  engine: Engine;
  state: State;
  coverage: Record<keyof typeof coverageLabels, number>;
  cursor: string | null;
  created_at: string;
  completed_at?: string;
  stop_reason?: keyof typeof stopReasons;
  automatic?: boolean;
  shared?: boolean;
  execution_mode?: "background" | "window";
  visibility_fingerprint: string;
  review_allowed?: boolean;
};
export type DiscoveryTarget = {
  graph_key: string;
  graph_version: string;
  graph_title: string;
  scenario_key: string;
  scenario_label: string;
  step_key: string;
  step_label: string;
};
type DiscoveryEvidence = {
  section_id: string;
  fact_digest: string;
  document_label: string;
  section_label: string;
  release_id: string | null;
  passage: Passage;
};
type ApplicableScope = { condition?: string | null; applicable_time?: string | null };
type Discovery = DiscoveryEvidence & {
  id: string;
  assertion: ApplicableScope;
  state: DiscoveryState;
  targets: DiscoveryTarget[];
  reason?: string;
  conflicting_sources?: (DiscoveryEvidence & ApplicableScope)[];
};
type DiscoveryPage = { items: Discovery[]; next_cursor?: string };
type ScanPreview = {
  fingerprint: string;
  chapters: number;
  documents: { document_revision_id: string; document_label: string; chapters: number }[];
};
type SceneMenu = GraphMenu & { graph_key: string; package_label: string; has_graph: boolean };
type StructuralReview = { proposal: Proposal; menu?: SceneMenu; source?: DiscoveryTarget };

function isRunning(run: Run) {
  return ["queued", "extracting", "matching"].includes(run.state);
}

function targetKey(target: DiscoveryTarget) {
  return `${target.graph_key}/${target.scenario_key}/${target.step_key}`;
}

function ConflictDetail({ item, releases, busy, canReview, onOpenSource, onOpenTarget, onIgnore }: {
  item: Discovery;
  releases: Release[];
  busy: boolean;
  canReview: boolean;
  onOpenSource: (source: DiscoveryEvidence) => void;
  onOpenTarget: (target: DiscoveryTarget) => void;
  onIgnore: (reason: string) => void;
}) {
  const [reason, setReason] = useState("");
  const sources = [{ ...item, ...item.assertion }, ...(item.conflicting_sources || [])];
  return <article className="graph-evolution-detail">
    <h3>冲突依据</h3>
    <div className="graph-conflicting-evidence">
      {sources.map((source) => <section key={`${source.section_id}:${source.fact_digest}`}>
        <h4>{source.document_label} · {source.section_label}</h4>
        <p>{releases.find((release) => release.id === source.release_id)?.release_no || "分析时固定的资料"}
          {source.condition && ` · ${source.condition}`}
          {source.applicable_time && ` · ${source.applicable_time}`}</p>
        <blockquote>{source.passage.quote}</blockquote>
        <button type="button" onClick={() => onOpenSource(source)}>查看发现原文</button>
      </section>)}
    </div>
    {item.targets.map((target) => <button key={targetKey(target)} type="button" onClick={() => onOpenTarget(target)}>
      核对图谱步骤 · {target.step_label}
    </button>)}
    {canReview && <form className="graph-evolution-form" onSubmit={(event) => {
      event.preventDefault();
      onIgnore(reason.trim());
    }}>
      <label>忽略当前依据的理由<textarea maxLength={300} value={reason} onChange={(event) => setReason(event.target.value)} /></label>
      <button type="submit" disabled={busy || !reason.trim()}>忽略当前依据</button>
    </form>}
  </article>;
}

const modelWindows = new Map<string, Promise<string>>();

function leaseModelWindow(key: string) {
  if (!navigator.locks) return Promise.resolve(true);
  return new Promise<boolean>((available) => {
    void navigator.locks.request(key, { ifAvailable: true }, (lock) => {
      available(Boolean(lock));
      // Keep ownership across modal closes, until this document unloads.
      if (lock) return new Promise<void>(() => {});
    }).catch(() => available(true));
  });
}

function modelWindow(project: string) {
  const existing = modelWindows.get(project);
  if (existing) return existing;
  const opened = (async () => {
    const key = `vks.graph-window.${project}`;
    let value: string = crypto.randomUUID();
    try {
      value = sessionStorage.getItem(key) || value;
      if (!await leaseModelWindow(`${key}.${value}`)) {
        value = crypto.randomUUID();
        await leaseModelWindow(`${key}.${value}`);
      }
      sessionStorage.setItem(key, value);
    } catch (error) {
      if (!(error instanceof DOMException)) throw error;
    }
    return value;
  })();
  modelWindows.set(project, opened);
  return opened;
}

function DiscoveryDetail({ item, releases, modules, path, project, analysis, work, onOpenTarget, onReview, onOpenSource, signal }: {
  item: Discovery;
  releases: Release[];
  modules: GraphGapModule[];
  path: string;
  project: string;
  analysis: string;
  work: <T>(path: string, method: "POST" | "PATCH", value: unknown) => Promise<T | undefined>;
  onOpenTarget: (target: DiscoveryTarget) => void;
  onReview: (value: StructuralReview) => void;
  onOpenSource: () => void;
  signal: AbortSignal;
}) {
  const [discovery, setDiscovery] = useState(item);
  const [graph, setGraph] = useState("");
  const [options, setOptions] = useState<DiscoveryTarget[]>();
  const [target, setTarget] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const [proofRelease, setProofRelease] = useState(item.release_id || "");
  const [change, setChange] = useState<"rule" | "evidence" | "effect" | "branch" | "impact">("rule");
  const [object, setObject] = useState("");
  const [condition, setCondition] = useState("");
  const [operation, setOperation] = useState("update");
  const [draftScene, setDraftScene] = useState(false);
  const [menus, setMenus] = useState<SceneMenu[]>();
  const [sceneMenu, setSceneMenu] = useState("");
  const [sceneLabel, setSceneLabel] = useState("");
  const [applicability, setApplicability] = useState("");
  const [steps, setSteps] = useState([{ label: "", entry_condition: "" }]);
  const [downstream, setDownstream] = useState("");
  const [destination, setDestination] = useState("");
  const [impactKind, setImpactKind] = useState<"handoff" | "report_metric">("handoff");
  const [sourceEffect, setSourceEffect] = useState("");
  const [sourceScene, setSourceScene] = useState<GraphScenario>();
  const [savedProposals, setSavedProposals] = useState<Proposal[]>([]);
  const decision = discovery.targets[0];
  const chosen = options?.find((option) => targetKey(option) === target) ||
    discovery.targets.find((option) => targetKey(option) === target);
  const menu = menus?.find((item) => item.graph_key === sceneMenu);
  const targetModule = modules.find((item) => item.graph_key === downstream);
  const isImpact = discovery.state === "mapped" && change === "impact";
  const needsMenus = draftScene || isImpact;
  const sourceGraph = discovery.state === "mapped" ? decision?.graph_key : "";
  const sourceScenario = discovery.state === "mapped" ? decision?.scenario_key : "";
  const proposalGraph = isImpact ? sourceGraph : draftScene ? sceneMenu : "";

  useEffect(() => {
    if (!graph) return;
    const request = new AbortController();
    setOptions(undefined);
    void api<DiscoveryTarget[]>(`${path}/targets/${encodeURIComponent(graph)}`, { signal: request.signal })
      .then(setOptions).catch((cause: unknown) => {
        if (!request.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取图谱步骤。");
      });
    return () => request.abort();
  }, [graph, path, signal]);

  useEffect(() => {
    if (!needsMenus || !proofRelease) return;
    const request = new AbortController();
    const params = new URLSearchParams({ analysis_set_id: analysis, target_release_id: proofRelease });
    setMenus(undefined);
    void api<{items: SceneMenu[]}>(`${evolutionPath(project)}/menus?${params}`, { signal: request.signal })
      .then((value) => setMenus(value.items)).catch((cause: unknown) => {
        if (!request.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取原型菜单。");
      });
    return () => request.abort();
  }, [analysis, needsMenus, project, proofRelease]);

  useEffect(() => {
    if (!isImpact || impactKind !== "report_metric" || !sourceGraph || !sourceScenario) return;
    const request = new AbortController();
    setSourceScene(undefined);
    const params = new URLSearchParams({ analysis_set_id: analysis });
    const endpoint = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/${encodeURIComponent(sourceGraph)}`
      + `/scenarios/${encodeURIComponent(sourceScenario)}?${params}`;
    void api<GraphScenario>(endpoint, { signal: request.signal }).then(setSourceScene).catch((cause: unknown) => {
      if (!request.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取已保存的数据变化。");
    });
    return () => request.abort();
  }, [analysis, isImpact, impactKind, project, sourceGraph, sourceScenario]);

  useEffect(() => {
    setSavedProposals([]);
    if (!proposalGraph) return;
    const request = new AbortController();
    const params = new URLSearchParams({
      analysis_set_id: analysis, graph_key: proposalGraph, fact_digest: discovery.fact_digest,
    });
    void api<Proposal[]>(`${evolutionPath(project)}/proposals?${params}`, { signal: request.signal })
      .then(setSavedProposals).catch((cause: unknown) => {
        if (!request.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取该发现的候选。");
      });
    return () => request.abort();
  }, [analysis, discovery.fact_digest, project, proposalGraph]);

  function openReview(value: StructuralReview) {
    setSavedProposals((items) => [value.proposal, ...items.filter((item) => item.id !== value.proposal.id)]);
    onReview(value);
  }

  const identity = { section_id: discovery.section_id, fact_digest: discovery.fact_digest };
  async function decide(action: "map" | "ignore" | "reset") {
    setSaved(false);
    const result = await work<Discovery>(path + "/decisions", "PATCH", { ...identity, action, reason,
      ...(action === "map" && chosen ? { target: chosen } : {}) });
    if (result) {
      setDiscovery(result);
      setReason("");
    }
  }

  async function propose() {
    if (change === "impact") {
      const proposal = await work<Proposal>(path + "/impact", "POST", {
        ...identity, target_release_id: proofRelease,
        impact: { kind: impactKind, label: object.trim(), target_graph_key: downstream,
          ...(destination ? { target_scenario_key: destination } : {}),
          ...(condition.trim() ? { condition: condition.trim() } : {}),
          ...(sourceEffect && impactKind === "report_metric" ? { source_effect_keys: [sourceEffect] } : {}) },
      });
      if (proposal) openReview({ proposal, source: decision });
      return;
    }
    const result = await work<{ id: string }>(path + "/proposal", "POST", {
      ...identity, target_release_id: proofRelease, kind: change,
      ...(change === "effect" || change === "branch" ? { label: object } : {}),
      ...(change === "effect" ? { operation } : {}),
      ...(condition ? { condition } : {}),
    });
    if (result) setSaved(true);
  }

  async function proposeScene() {
    if (!menu) return;
    const proposal = await work<Proposal>(path + "/scenario", "POST", {
      ...identity, target_release_id: proofRelease, graph_key: menu.graph_key,
      menu: { package_key: menu.package_key, page_ref: menu.page_ref },
      scene: { label: sceneLabel.trim(), applicability: applicability.trim(),
        steps: steps.map(({ label, entry_condition }, index) => ({
          label: label.trim(), ...(index > 0 && entry_condition.trim() ? { entry_condition: entry_condition.trim() } : {}),
        })) },
    });
    if (proposal) openReview({ proposal, menu });
  }

  function updateStep(index: number, value: Partial<(typeof steps)[number]>) {
    setSteps((items) => items.map((step, position) => position === index ? { ...step, ...value } : step));
  }

  const proofVersion = <label>采用依据的保存版<select value={proofRelease} onChange={(event) => {
    setProofRelease(event.target.value); setSceneMenu(""); setDownstream(""); setDestination(""); setSaved(false);
  }}>
    <option value="">选择包含这段原文的保存版</option>
    {releases.map((item) => <option key={item.id} value={item.id}>{item.release_no}</option>)}
  </select></label>;
  const previous = savedProposals.filter((item) =>
    item.graph_key === proposalGraph && item.groups[0]?.change.kind === (isImpact ? "impact" : "scenario"));

  return <article className="graph-evolution-detail">
    <h3>{discovery.document_label} · {discovery.section_label}</h3>
    <p>{classifications[discovery.state]}{discovery.reason && ` · ${discovery.reason}`}</p>
    <blockquote>{discovery.passage.quote}</blockquote>
    <button type="button" onClick={onOpenSource}>查看发现原文</button>
    {error && <p role="alert">{error}</p>}
    {discovery.state === "evidence_changed" ? <section className="graph-evolution-form">
      <p>原有依据已移出或发生变化。可从相关步骤打开「分析资料变化」核对已采用的依据。</p>
      {discovery.targets.map((item) => <button type="button" key={targetKey(item)} onClick={() => onOpenTarget(item)}>
        {item.graph_title} · {item.scenario_label} · {item.step_label}
      </button>)}
    </section> :
      discovery.state === "mapped" && decision ? (
        <section className="graph-evolution-form">
          <h4>{decision.graph_title} · {decision.scenario_label} · {decision.step_label}</h4>
          {proofVersion}
          <label>拟更新内容<select value={change} onChange={(event) => setChange(event.target.value as typeof change)}>
            <option value="rule">业务规则</option><option value="evidence">原文依据</option>
            <option value="effect">数据变化</option><option value="branch">条件分支</option>
            <option value="impact">跨模块关联</option>
          </select></label>
          {(change === "effect" || change === "branch") && <>
            <label>{change === "effect" ? "数据对象" : "分支去向"}
              <input value={object} maxLength={200} onChange={(event) => setObject(event.target.value)} /></label>
            {change === "effect" && <label>数据操作<select value={operation} onChange={(event) => setOperation(event.target.value)}>
              <option value="update">更新</option><option value="create">创建</option>
              <option value="read">读取</option><option value="derive">派生</option>
            </select></label>}
            <label>适用条件<input value={condition} maxLength={300} onChange={(event) => setCondition(event.target.value)} /></label>
          </>}
          {change === "impact" && <>
            <label>关联说明<input value={object} maxLength={200} onChange={(event) => setObject(event.target.value)} /></label>
            <label>关联类型<select value={impactKind} onChange={(event) => {
              setImpactKind(event.target.value as typeof impactKind); setSourceEffect("");
            }}>
              <option value="handoff">业务交接</option><option value="report_metric">报表指标</option>
            </select></label>
            <label>目标菜单<select value={downstream} onChange={(event) => {
              setDownstream(event.target.value); setDestination("");
            }}>
              <option value="">选择另一个原型菜单</option>
              {menus?.filter((item) => item.graph_key !== decision.graph_key).map((item) =>
                <option key={item.graph_key} value={item.graph_key}>{item.label}</option>)}
            </select></label>
            {targetModule?.scenarios.length ? <label>目标场景<select value={destination} onChange={(event) => setDestination(event.target.value)}>
              <option value="">保留为待定位候选</option>
              {targetModule.scenarios.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
            </select></label> : downstream && <p>目标场景就绪后可应用，当前可保存为待定位候选。</p>}
            {impactKind === "report_metric" && <label>来源步骤的数据变化<select value={sourceEffect}
              onChange={(event) => setSourceEffect(event.target.value)}>
              <option value="">选择已保存的数据变化</option>
              {sourceScene?.effects.filter((effect) => effect.step_key === decision.step_key && effect.operation !== "read").map((effect) =>
                <option key={effect.key} value={effect.key}>
                  {sourceScene.data_objects.find((item) => item.key === effect.object_key)?.label} · {effect.after}
                </option>)}
            </select></label>}
            <label>适用条件<input value={condition} maxLength={300} onChange={(event) => setCondition(event.target.value)} /></label>
          </>}
          <div className="graph-evolution-pagination">
            <button type="button" disabled={!proofRelease || (change === "effect" || change === "branch") && !object.trim()
              || change === "branch" && !condition.trim()
              || change === "impact" && (!object.trim() || !downstream || impactKind === "report_metric" && !sourceEffect)}
              onClick={() => void propose()}>保存差异候选</button>
            <button type="button" onClick={() => onOpenTarget(decision)}>打开图谱步骤</button>
          </div>
          {saved && <p role="status">候选已保存，可在步骤的「分析资料变化」中核对应用。</p>}
        </section>
      ) : <section className="graph-evolution-form">
        {discovery.targets.length > 0 && <label>推荐步骤<select value={target} onChange={(event) => setTarget(event.target.value)}>
          <option value="">请选择候选步骤</option>
          {discovery.targets.map((item) => <option key={targetKey(item)} value={targetKey(item)}>
            {item.graph_title} · {item.scenario_label} · {item.step_label}
          </option>)}
        </select></label>}
        {!!modules.length && <label>手动查找图谱<select value={graph} onChange={(event) => {
          setGraph(event.target.value); setTarget("");
        }}>
          <option value="">选择图谱</option>
          {modules.map((item) => <option key={item.graph_key} value={item.graph_key}>{item.module_label}</option>)}
        </select></label>}
        {options && <label>图谱步骤<select value={target} onChange={(event) => setTarget(event.target.value)}>
          <option value="">选择目标步骤</option>
          {options.map((item) => <option key={targetKey(item)} value={targetKey(item)}>
            {item.scenario_label} · {item.step_label}
          </option>)}
        </select></label>}
        <label>判断依据<textarea maxLength={300} value={reason} onChange={(event) => setReason(event.target.value)} /></label>
        <div className="graph-evolution-pagination">
          <button type="button" disabled={!chosen || !reason.trim()} onClick={() => void decide("map")}>确认定位</button>
          {discovery.state !== "ignored" && <button type="button" disabled={!reason.trim()}
            onClick={() => void decide("ignore")}>忽略当前事实</button>}
        </div>
      </section>}
    {["unassigned", "suggested", "ambiguous", "verification_needed"].includes(discovery.state) &&
      <section className="graph-evolution-form">
        {!draftScene ? <button type="button" onClick={() => setDraftScene(true)}>创建场景草案</button> : <>
          <h4>新业务场景</h4>
          {proofVersion}
          <label>原型菜单<select value={sceneMenu} onChange={(event) => setSceneMenu(event.target.value)}>
            <option value="">选择工作区中的原型菜单</option>
            {menus?.map((item) => <option key={item.graph_key} value={item.graph_key}>
              {item.package_label} · {item.label}{item.has_graph ? "" : " · 尚无图谱"}
            </option>)}
          </select></label>
          <label>场景名称<input value={sceneLabel} maxLength={200} onChange={(event) => setSceneLabel(event.target.value)} /></label>
          <label>适用范围<input value={applicability} maxLength={300} onChange={(event) => setApplicability(event.target.value)} /></label>
          {steps.map((step, index) => <div className="graph-evolution-form" key={index}>
            <label>步骤 {index + 1}<input value={step.label} maxLength={200}
              onChange={(event) => updateStep(index, { label: event.target.value })} /></label>
            {index > 0 && <label>进入步骤 {index + 1} 的条件<input value={step.entry_condition} maxLength={300}
              onChange={(event) => updateStep(index, { entry_condition: event.target.value })} /></label>}
          </div>)}
          <div className="graph-evolution-pagination">
            <button type="button" disabled={steps.length >= 40} onClick={() => setSteps([...steps, { label: "", entry_condition: "" }])}>添加步骤</button>
            {steps.length > 1 && <button type="button" onClick={() => setSteps(steps.slice(0, -1))}>移除末步</button>}
            <button type="button" className="primary" disabled={!menu || !sceneLabel.trim() || !applicability.trim() ||
              steps.some((step) => !step.label.trim())} onClick={() => void proposeScene()}>核对新场景差异</button>
          </div>
        </>}
      </section>}
    {previous.length > 0 && <section className="graph-evolution-pending">
      <h4>已保存的差异</h4>
      {previous.map((proposal) => <button type="button" key={proposal.id}
        onClick={() => onReview({ proposal, ...(isImpact ? { source: decision } : { menu }) })}>
        {proposal.groups[0].step_label} · {releases.find((item) => item.id === proposal.target_release_id)?.release_no || "保存版"}
        {proposal.applied_group_ids.length > 0 ? " · 已应用" : " · 待核对"}
      </button>)}
    </section>}
    {["mapped", "ignored"].includes(discovery.state) && <div className="graph-evolution-form">
      {discovery.state === "mapped" && <label>撤销定位理由
        <input maxLength={300} value={reason} onChange={(event) => setReason(event.target.value)} />
      </label>}
      <button type="button" disabled={!reason.trim()} onClick={() => void decide("reset")}>撤销上次判断</button>
    </div>}
  </article>;
}

export default function BusinessGraphDiscovery({ project, analysis, modules, initialRun, onClose, onOpenTarget, onOpenScene }: {
  project: string;
  analysis: string;
  modules: GraphGapModule[];
  initialRun?: string;
  onClose: () => void;
  onOpenTarget: (target: DiscoveryTarget) => void;
  onOpenScene: (menu: SceneMenu, scenario: string) => void;
}) {
  const base = evolutionPath(project);
  const options = `analysis_set_id=${encodeURIComponent(analysis)}`;
  const [releases, setReleases] = useState<Release[]>([]);
  const [history, setHistory] = useState<Run[]>([]);
  const [mode, setMode] = useState<Mode>("changes");
  const [engine, setEngine] = useState<Engine>("rules");
  const [release, setRelease] = useState("");
  const [module, setModule] = useState("");
  const [scopePreview, setScopePreview] = useState<{ request: string; data: ScanPreview }>();
  const [shownDocuments, setShownDocuments] = useState(30);
  const [run, setRun] = useState<Run>();
  const [page, setPage] = useState<DiscoveryPage>();
  const [discoveryRefresh, setDiscoveryRefresh] = useState(0);
  const [after, setAfter] = useState("");
  const [state, setState] = useState<DiscoveryState | "">("");
  const [selected, setSelected] = useState<Discovery>();
  const firstDiscovery = useRef("");
  const [source, setSource] = useState<{
    document_label: string; section_label: string; release_id: string | null; commit_id: string | null;
    passage: Passage; text: string; offset: number;
  }>();
  const sourceRequest = useRef<AbortController | undefined>(undefined);
  const [review, setReview] = useState<StructuralReview>();
  const [windowRunning, setWindowRunning] = useState(false);
  const windowRequest = useRef<AbortController | undefined>(undefined);
  const [schedule, setSchedule] = useState<Schedule>();
  const [scheduledMode, setScheduledMode] = useState<ScheduleMode>("off");
  const [scheduledEngine, setScheduledEngine] = useState<Engine>("rules");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const lifetime = useRef(new AbortController());
  const mutationRequest = useRef<{ path: string; body: string; key: string } | undefined>(undefined);

  const available = modules.filter((item) => item.has_graph);
  const runId = run?.id;
  const runState = run?.state;
  const runVisibility = run?.visibility_fingerprint;
  const resultCounts = run ? Object.values(run.coverage).join("/") : undefined;
  const canReview = Boolean(run && run.review_allowed !== false);
  const path = `${base}/runs/${runId}`;
  const discoveryPath = path + "/discoveries";
  const reviewScope = canReview ? `${path}:${runVisibility}` : "";
  const latestSuccess = [...history, ...(run ? [run] : [])].map((item) => item.completed_at || "").sort().at(-1);
  const activeReviewScope = useRef("");
  activeReviewScope.current = reviewScope;
  const schedulePath = `${base}/schedule?${options}`;
  const scanForm = {
    analysis_set_id: analysis, target_release_id: release || null, mode, engine,
    graph_keys: mode === "module" ? [module] : [],
  };
  const currentScopeRequest = JSON.stringify(scanForm);
  const preview = scopePreview?.request === currentScopeRequest ? scopePreview.data : undefined;

  function report(cause: unknown) {
    if (cause instanceof DOMException && cause.name === "AbortError") return;
    setError(cause instanceof Error ? cause.message : "无法读取项目发现。");
  }

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    void api<{ releases: Release[] }>(`${base}/workspace?${options}`, { signal: controller.signal })
      .then((result) => setReleases(result.releases)).catch(report);
    void api<Run[]>(`${base}/runs?${options}`, { signal: controller.signal }).then(setHistory).catch(report);
    void api<Schedule>(schedulePath, { signal: controller.signal }).then((result) => {
      setSchedule(result);
      setScheduledMode(result.mode);
      setScheduledEngine(result.engine);
    }).catch(report);
    if (initialRun) void api<Run>(`${base}/runs/${encodeURIComponent(initialRun)}`, { signal: controller.signal })
      .then(setRun).catch(report);
    return () => { controller.abort(); windowRequest.current?.abort(); };
  }, [base, options, initialRun, schedulePath]);

  useEffect(() => {
    const controller = new AbortController();
    function refresh() {
      void api<Schedule>(schedulePath, { signal: controller.signal }).then(setSchedule).catch(report);
      if (schedule?.mode !== "off") {
        void api<Run[]>(`${base}/runs?${options}`, { signal: controller.signal }).then(setHistory).catch(report);
      }
    }
    const timer = setInterval(refresh, 5000);
    return () => { controller.abort(); clearInterval(timer); };
  }, [base, options, schedule?.mode, schedulePath]);

  useEffect(() => {
    if (!runId || windowRunning) return;
    const controller = new AbortController();
    const active = runState === "queued" || runState === "extracting" || runState === "matching";
    const interval = active ? 1200 : 5000;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const result = await api<Run>(path, { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (result.visibility_fingerprint !== runVisibility) {
          setPage(undefined);
          setSelected(undefined);
          setReview(undefined);
          setAfter("");
        }
        if (result.review_allowed === false) setReview(undefined);
        setRun(result);
      } catch (cause) {
        if (controller.signal.aborted) return;
        if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
          setRun(undefined);
          setPage(undefined);
          setSelected(undefined);
          setReview(undefined);
          setHistory((items) => items.filter((item) => item.id !== runId));
          report(cause);
          return;
        }
        report(cause);
      }
      timer = setTimeout(() => void poll(), interval);
    };
    timer = setTimeout(() => void poll(), active ? 800 : interval);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [path, runId, runState, runVisibility, windowRunning]);

  useEffect(() => {
    if (!runId || runState === "queued" || runState === "extracting" || runState === "matching") return;
    const controller = new AbortController();
    const parameters = new URLSearchParams();
    if (after) parameters.set("after", after);
    if (state) parameters.set("state", state);
    void api<DiscoveryPage>(`${discoveryPath}?${parameters}`, { signal: controller.signal }).then((result) => {
      if (controller.signal.aborted) return;
      const first = !state && !after && result.items.length > 0 && firstDiscovery.current !== runId;
      if (first) firstDiscovery.current = runId;
      setPage(result);
      setSelected((current) => current ? result.items.find((item) => item.id === current.id) :
        first ? result.items[0] : undefined);
    }).catch(report);
    return () => controller.abort();
  }, [discoveryPath, runId, runState, runVisibility, resultCounts, after, state, discoveryRefresh]);

  useEffect(() => {
    setSource(undefined);
    return () => sourceRequest.current?.abort();
  }, [runId, runVisibility, selected?.id]);

  async function openSource(item: Pick<Discovery, "section_id" | "fact_digest">) {
    sourceRequest.current?.abort();
    const controller = new AbortController();
    sourceRequest.current = controller;
    try {
      const result = await api<NonNullable<typeof source>>(
        `${discoveryPath}/${item.section_id}/${item.fact_digest}/source`, { signal: controller.signal },
      );
      if (!controller.signal.aborted) setSource(result);
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
        setPage(undefined);
        setSelected(undefined);
        setReview(undefined);
      }
      report(cause);
    }
  }

  async function work<T>(endpoint: string, method: "POST" | "PATCH" | "PUT", value: unknown,
    fromWindow = false, sourceFingerprint?: string): Promise<T | undefined> {
    if (busy) return undefined;
    setBusy(true);
    setError("");
    const init = mutation(method, value);
    const headers = new Headers(init.headers);
    const body = JSON.stringify(value);
    if (mutationRequest.current?.path === endpoint && mutationRequest.current.body === body) {
      headers.set("Idempotency-Key", mutationRequest.current.key);
    }
    mutationRequest.current = { path: endpoint, body, key: headers.get("Idempotency-Key")! };
    try {
      if (fromWindow) headers.set("X-VKS-Graph-Window", await modelWindow(project));
      if (sourceFingerprint) headers.set("If-Match", `"${sourceFingerprint}"`);
      const result = await api<T>(endpoint, { ...init, headers, signal: lifetime.current.signal });
      mutationRequest.current = undefined;
      return result;
    } catch (cause) {
      if (sourceFingerprint && cause instanceof ApiError && cause.status === 412) setScopePreview(undefined);
      report(cause);
      return undefined;
    } finally {
      if (!lifetime.current.signal.aborted) setBusy(false);
    }
  }

  function stopWindow() {
    windowRequest.current?.abort();
    windowRequest.current = undefined;
    setWindowRunning(false);
  }

  async function continueWindow(selectedRun: Run) {
    if (windowRequest.current) return;
    const controller = new AbortController();
    windowRequest.current = controller;
    setWindowRunning(true);
    setError("");
    let current = selectedRun;
    try {
      const token = await modelWindow(project);
      while (current.cursor && !document.hidden && !controller.signal.aborted) {
        const init = mutation("POST", {});
        const headers = new Headers(init.headers);
        headers.set("X-VKS-Graph-Window", token);
        const result = await api<Run>(`${base}/runs/${current.id}/resume`, { ...init, headers, signal: controller.signal });
        if (controller.signal.aborted) break;
        setRun(result);
        if (isRunning(result) || (result.cursor === current.cursor &&
            Object.values(result.coverage).join("/") === Object.values(current.coverage).join("/"))) break;
        current = result;
      }
    } catch (cause) {
      if (!controller.signal.aborted) report(cause);
    } finally {
      if (windowRequest.current === controller) stopWindow();
    }
  }

  function openRun(item: Run) {
    stopWindow();
    if (item.id !== runId) firstDiscovery.current = "";
    setRun(item);
    setAfter("");
    setState("");
    setSelected(undefined);
    setPage(undefined);
    setHistory((previous) => [item, ...previous.filter((entry) => entry.id !== item.id)]);
  }

  async function previewScope() {
    setScopePreview(undefined);
    const result = await work<ScanPreview>(base + "/runs/preview", "POST", scanForm);
    if (result) {
      setShownDocuments(30);
      setScopePreview({ request: currentScopeRequest, data: result });
    }
  }

  async function start() {
    if (!preview) return;
    const result = await work<Run>(base + "/runs", "POST", scanForm, engine === "model", preview.fingerprint);
    if (result) {
      openRun(result);
      if (result.execution_mode === "window") void continueWindow(result);
    }
  }

  async function control(operation: "cancel" | "resume") {
    if (operation === "resume" && run?.execution_mode === "window") {
      await continueWindow(run);
      return;
    }
    if (operation === "cancel") stopWindow();
    const result = await work<Run>(path + "/" + operation, "POST", {});
    if (result) openRun(result);
  }

  async function saveSchedule() {
    const result = await work<Schedule>(schedulePath, "PUT", { mode: scheduledMode, engine: scheduledEngine });
    if (result) {
      setSchedule(result);
      setScheduledMode(result.mode);
      setScheduledEngine(result.engine);
      if (run?.automatic) {
        if (result.mode !== "review") setReview(undefined);
        void api<Run>(path, { signal: lifetime.current.signal }).then(setRun).catch(report);
      }
    }
  }

  return <ReferenceDialog title="项目发现" className="graph-evolution" onClose={onClose}>
    {review && canReview && <BusinessGraphEvolution project={project} analysis={analysis}
      graph={review.proposal.graph_key} initialProposal={review.proposal} onClose={() => setReview(undefined)}
      onApplied={(_step, scenario) => {
        if (scenario && review.menu) onOpenScene(review.menu, scenario);
        else if (review.source) onOpenTarget(review.source);
        setReview(undefined);
      }} />}
    {source && <ReferenceDialog title="核对发现原文" className="graph-evolution" onClose={() => setSource(undefined)}>
      <h3>{source.document_label} · {source.section_label}</h3>
      <p>{source.release_id ? `资料保存版 · ${source.release_id}` :
        source.commit_id ? `工作区提交 · ${source.commit_id}` : "当前工作区草稿"}</p>
      <blockquote>
        {Array.from(source.text).slice(0, source.passage.start - source.offset).join("")}
        <mark>{source.passage.quote}</mark>
        {Array.from(source.text).slice(source.passage.end - source.offset).join("")}
      </blockquote>
    </ReferenceDialog>}
    {schedule?.can_manage && <details>
      <summary>自动扫描设置</summary>
      <form className="graph-discovery-options" onSubmit={(event) => { event.preventDefault(); void saveSchedule(); }}>
        <label>自动扫描模式<select value={scheduledMode}
          onChange={(event) => setScheduledMode(event.target.value as ScheduleMode)}>
          {Object.entries(scheduleModes).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
        </select></label>
        <label>自动扫描方式<select value={scheduledEngine} disabled={scheduledMode === "off"}
          onChange={(event) => setScheduledEngine(event.target.value as Engine)}>
          {Object.entries(engines).map(([id, label]) => <option value={id} key={id}>{id === "model" ? "项目后台模型" : label}</option>)}
        </select></label>
        <button type="submit" disabled={busy || schedule.mode === scheduledMode && schedule.engine === scheduledEngine}>
          保存自动扫描设置
        </button>
        <p role="status">{schedule.scheduling_paused ? "实例已暂停自动扫描" : scheduleStates[schedule.status]}</p>
      </form>
    </details>}
    <form className="graph-discovery-options" onSubmit={(event) => { event.preventDefault(); void previewScope(); }}>
      <label>资料来源<select value={release} onChange={(event) => setRelease(event.target.value)}>
        <option value="">当前工作区草稿</option>
        {releases.map((item) => <option key={item.id} value={item.id}>{item.release_no}</option>)}
      </select></label>
      <label>分析范围<select value={mode} onChange={(event) => setMode(event.target.value as Mode)}>
        {Object.entries(modes).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
      </select></label>
      {mode === "module" && <label>业务模块<select value={module} onChange={(event) => setModule(event.target.value)}>
        <option value="">请选择模块</option>
        {available.map((item) => <option key={item.graph_key} value={item.graph_key}>{item.module_label}</option>)}
      </select></label>}
      <label>分析方式<select value={engine} onChange={(event) => setEngine(event.target.value as Engine)}>
        {Object.entries(engines).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
      </select></label>
      <button type="submit" disabled={busy || windowRunning || mode === "module" && !module}>核对分析范围</button>
    </form>
    {preview && <section className="graph-evolution-scope" aria-label="可分析资料">
      <p role="status">{preview.documents.length} 篇可读文档 · {preview.chapters} 章</p>
      <button className="primary" type="button" disabled={busy || windowRunning} onClick={() => void start()}>开始分析</button>
      {!!preview.documents.length && <details open>
        <summary>资料修订清单</summary>
        <ul>
          {preview.documents.slice(0, shownDocuments).map((doc) => <li key={doc.document_revision_id}>
            {doc.document_label} · {doc.chapters} 章 <code>{doc.document_revision_id}</code>
          </li>)}
        </ul>
        {shownDocuments < preview.documents.length && <button type="button"
          onClick={() => setShownDocuments((count) => count + 30)}>显示更多资料</button>}
      </details>}
    </section>}
    {!!history.length && <label>分析记录<select value={runId || ""} onChange={(event) => {
      const item = history.find((record) => record.id === event.target.value);
      if (item) openRun(item);
    }}>
      <option value="">选择一条记录</option>
      {history.map((item) => <option key={item.id} value={item.id}>
        {item.shared ? "项目共享扫描" : item.automatic ? "自动扫描" : modes[item.mode]} · {new Date(item.created_at).toLocaleString("zh-CN")}
      </option>)}
    </select></label>}
    {latestSuccess && <p>最近完成 <time dateTime={latestSuccess}>{new Date(latestSuccess).toLocaleString("zh-CN")}</time></p>}
    {error && <p role="alert">{error}</p>}
    {run && <>
      <div className="graph-evolution-scope">
        <p role="status">{windowRunning ? "当前窗口分析中" : stages[run.state]} · {run.target_release_id ?
          releases.find((item) => item.id === run.target_release_id)?.release_no || "保存版" :
          run.shared ? "工作区提交 · 项目共享扫描" : run.automatic ? "工作区提交 · 自动扫描" :
          run.execution_mode === "window" ? "固定工作区提交 · 当前窗口" : "当前工作区草稿"}</p>
        {!run.shared && (isRunning(run) || windowRunning ? <button type="button" disabled={busy} onClick={() => void control("cancel")}>取消分析</button> :
          run.cursor && <button type="button" disabled={busy} onClick={() => void control("resume")}>继续分析</button>)}
      </div>
      {!windowRunning && run.stop_reason && <p>{stopReasons[run.stop_reason]}</p>}
      {run.execution_mode === "window" && run.cursor && <p>
        模型分析需要保持当前 Studio 窗口打开。关闭面板后，可在同一窗口继续已保存的分析记录。
      </p>}
      {run.execution_mode === "window" && run.coverage.outcome_unknown > 0 && <p>
        {run.coverage.outcome_unknown} 章模型结果待核对。续跑会跳过这些章节。
      </p>}
      {run.automatic && run.review_allowed === false && <p>这批自动发现仅供核对。项目开启自动发现审阅后可创建差异。</p>}
      <dl className="graph-issue-scope">
        {Object.entries(coverageLabels).map(([key, label]) => <div key={key}>
          <dt>{label}</dt><dd>{run.coverage[key as keyof typeof coverageLabels]}</dd>
        </div>)}
      </dl>
      {!isRunning(run) && <label>发现状态<select value={state} onChange={(event) => {
        setAfter(""); setState(event.target.value as DiscoveryState | "");
      }}>
        <option value="">全部发现</option>
        {Object.entries(classifications).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>}
      <div className="graph-evolution-grid">
        <section className="graph-evolution-catalog" aria-label="项目发现列表">
          {page && !page.items.length && run.coverage.total > 0 && <p>{state ? "当前筛选条件没有发现。" :
            run.state === "ready" ? "这次分析没有发现新事实。" : "已处理的章节没有发现。"}</p>}
          {page?.items.map((item) => <button type="button" key={item.id} aria-pressed={selected?.id === item.id}
            onClick={() => setSelected(item)}>
            <strong>{item.section_label}</strong><span>{classifications[item.state]} · {item.passage.quote.slice(0, 72)}</span>
          </button>)}
          <div className="graph-evolution-pagination">
            {after && <button type="button" onClick={() => setAfter("")}>返回首页</button>}
            {page?.next_cursor && <button type="button" onClick={() => setAfter(page.next_cursor!)}>下一页</button>}
          </div>
        </section>
        {selected?.state === "conflict" && <ConflictDetail key={selected.id} item={selected} releases={releases}
          busy={busy} canReview={canReview} onOpenSource={(source) => void openSource(source)} onOpenTarget={onOpenTarget}
          onIgnore={(reason) => {
            void work<Discovery>(discoveryPath + "/decisions", "PATCH", {
              section_id: selected.section_id, fact_digest: selected.fact_digest, action: "ignore", reason,
            }).then((result) => { if (result) setDiscoveryRefresh((key) => key + 1); });
          }} />}
        {selected && selected.state !== "conflict" && run.review_allowed === false && <article className="graph-evolution-detail">
          <h3>{selected.document_label} · {selected.section_label}</h3>
          <p>{classifications[selected.state]}</p>
          <blockquote>{selected.passage.quote}</blockquote>
          <button type="button" onClick={() => void openSource(selected)}>查看发现原文</button>
          {selected.state === "evidence_changed" && selected.targets.map((target) =>
            <button key={targetKey(target)} type="button" onClick={() => onOpenTarget(target)}>
              {target.graph_title} · {target.scenario_label} · {target.step_label}
            </button>)}
        </article>}
        {selected && selected.state !== "conflict" && run.review_allowed !== false && <DiscoveryDetail key={selected.id} item={selected} path={discoveryPath}
          project={project} analysis={analysis} releases={releases} modules={available} onOpenTarget={onOpenTarget}
          onReview={(value) => {
            if (activeReviewScope.current && activeReviewScope.current === reviewScope) setReview(value);
          }} onOpenSource={() => void openSource(selected)} signal={lifetime.current.signal} work={work} />}
      </div>
    </>}
  </ReferenceDialog>;
}
