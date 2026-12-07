import { useEffect, useRef, useState } from "react";
import { ApiError, api, mutation } from "../../web/src/api";
import type { GraphScenario } from "./businessGraph";
import { ReferenceDialog } from "./ReferencePreview";
import "./BusinessGraphEvolution.css";

export const evolutionPath = (project: string) =>
  `/api/v5/projects/${encodeURIComponent(project)}/graph-evolution`;

const kinds = {
  rule: "补充业务规则",
  evidence: "增加原文依据",
  effect: "补充数据变化",
  branch: "补充条件分支",
};
const groupKinds = { ...kinds, scenario: "新增业务场景", impact: "跨模块关联", evidence_repair: "处理失效依据", revert: "恢复修订" };
const operations = { read: "读取", create: "创建", update: "更新", derive: "派生", delete: "删除" };
const sourceStates = { new: "新增章节", changed: "章节有变化", unchanged: "既有章节" };
const reviewStates = { moved: "可重新定位", changed: "原句或上下文已变", ambiguous: "原句多处重复", removed: "资料已移出" };
const restoreFields: Record<string, string> = {
  record: "对象", title: "标题", label: "名称", default_scenario_key: "默认场景", evidence_keys: "引用",
  citation: "原文依据", action: "动作", applicability: "适用范围", main_path: "主路径",
  step_keys: "场景步骤", transition_keys: "场景连线", start_step: "起点", terminal_steps: "终点",
  from_step: "起始步骤", to_step: "目标步骤", condition: "条件", outcome: "结果", operation: "操作",
  prototype_refs: "原型位置", timing: "时机", before: "变更前", after: "变更后", target_scenario_key: "目标场景",
  target_graph_key: "目标图谱", source_effect_keys: "关联数据变化", question: "待核对问题", missing_evidence: "待补资料",
};
type Kind = keyof typeof kinds;
type Operation = keyof typeof operations;
export type Passage = {
  document_revision_id: string;
  section_revision_id: string;
  start: number;
  end: number;
  quote: string;
};
type Source = Pick<Passage, "document_revision_id" | "section_revision_id"> & {
  document_label: string;
  section_label: string;
  state: keyof typeof sourceStates;
};
type SourceText = Source & { text: string; offset: number; next_offset: number | null };
type EvidenceField = { kind: string; key: string; label: string; remaining_evidence_keys: string[] };
type EvidenceReview = {
  key: string;
  origin_release_id: string;
  state: keyof typeof reviewStates;
  document_label: string;
  section_label: string;
  quote: string;
  previous_passage?: Passage;
  aligned_passage?: Passage;
  affected: EvidenceField[];
};
type EvidenceReviews = { items: EvidenceReview[]; available_evidence: Record<string, string> };
type RevertCitation = { release_id: string; document_label: string; section_label: string; section_revision_id: string; passage?: Passage };
type RepairChange = {
  kind: "evidence_repair";
  evidence_key: string;
  action: "replace" | "withdraw";
  reason: string;
  source: Passage | null;
  independent_evidence_keys: string[];
};
type NodeChange = {
  kind: Kind;
  scenario_key: string;
  step_key: string;
  source: Passage;
  condition: string | null;
  label: string | null;
  operation: Operation | null;
  requires_rule: boolean;
};
type DraftChange = NodeChange | {
  kind: "scenario";
  source: Passage;
  scene: { label: string; applicability: string; steps: { label: string; entry_condition?: string; source?: Passage }[] };
  menu?: { package_key: string; page_ref: string };
} | {
  kind: "impact";
  source: Passage;
  scenario_key: string;
  step_key: string;
  impact: { label: string; target_graph_key: string; target_scenario_key?: string; kind: "handoff" | "report_metric" };
} | RepairChange;
type Change = DraftChange | { kind: "revert"; reason: string; source?: undefined };
type Draft = DraftChange & { document_label: string; section_label: string };
type Group = {
  id: string;
  change: Change;
  step_label: string;
  document_label: string;
  section_label: string;
  before: string;
  before_fingerprint: string;
  after: string;
  blocked_reason?: string;
  conflict_with: string[];
  depends_on: string[];
  already_present: boolean;
  supplementary_sources?: { passage: Passage }[];
  published_scenario_key?: string;
  evidence_review?: EvidenceReview;
  withdrawn_fields?: EvidenceField[];
  revert_fields?: { kind: string; key: string; label: string; field: string; before: string; after: string;
    state: "change" | "already_present" | "conflict"; before_citation?: RevertCitation; after_citation?: RevertCitation }[];
};
export type Proposal = {
  id: string;
  graph_key: string;
  analysis_set_id: string;
  target_release_id: string;
  base_graph_version: string;
  scope_fingerprint: string;
  workspace_generation: number | null;
  can_apply: boolean;
  groups: Group[];
  applied_group_ids: string[];
};
type Rebase = {
  proposal: Proposal;
  selected_group_ids: string[];
  conflict_resolutions: { group_id: string; reason: string }[];
  mapping: { state: "unchanged" | "changed" | "already_present" | "blocked" | "previously_applied" }[];
};
const pendingPageSize = 30;
type PendingProposals = { items: Proposal[]; next?: string };
type SourcePage = { items: Source[]; next_cursor?: string };
type Workspace = { releases: { id: string; release_no: string }[]; can_apply: boolean };
type Receipt = {
  revision_id: string;
  applied_group_ids: string[];
  remaining_group_ids: string[];
  changed: boolean;
};

export type EvolutionFacts = {
  receipt_id: string;
  groups: Group[];
  conflict_resolutions: { group_id: string; reason: string }[];
  alternative_groups: Group[];
};

export type PickedGraphEvidence = {
  release_id: string;
  passage: Passage;
  document_label: string;
  section_label: string;
};

function EvidenceRepairPanel({ project, analysis, release, reviews, onClose, onPassage, onDraft }: {
  project: string;
  analysis: string;
  release: string;
  reviews: EvidenceReviews;
  onClose: () => void;
  onPassage: (passage: Passage, release: string) => void;
  onDraft: (change: RepairChange, item: EvidenceReview) => void;
}) {
  const [key, setKey] = useState(reviews.items[0]?.key || "");
  const [action, setAction] = useState<RepairChange["action"]>("replace");
  const [reason, setReason] = useState("");
  const [source, setSource] = useState<Passage | undefined>(reviews.items[0]?.aligned_passage);
  const [independent, setIndependent] = useState<string[]>([]);
  const [picking, setPicking] = useState(false);
  const item = reviews.items.find((row) => row.key === key);
  const alternatives = [...new Set(item?.affected.flatMap((field) => field.remaining_evidence_keys) || [])]
    .filter((key) => reviews.available_evidence[key]);
  return <ReferenceDialog title="核对已采用的依据" className="graph-evolution" onClose={onClose}>
    {picking && <BusinessGraphEvolution project={project} analysis={analysis} fixedEvidenceRelease={release}
      onClose={() => setPicking(false)} onPickEvidence={({ passage }) => { setSource(passage); setPicking(false); }} />}
    {!item ? <p>所选资料保存版与当前图谱的依据一致。</p> : <>
      <div className="graph-evolution-grid">
        <section className="graph-evolution-catalog" aria-label="依据变化">
          {reviews.items.map((row) => <button key={row.key} type="button" aria-pressed={key === row.key} onClick={() => {
            setKey(row.key); setAction("replace"); setReason(""); setSource(row.aligned_passage); setIndependent([]);
          }}><strong>{row.section_label}</strong><span>{reviewStates[row.state]} · {row.quote.slice(0, 56)}</span></button>)}
        </section>
        <article className="graph-evolution-detail">
          <h3>{reviewStates[item.state]}</h3>
          <p>{item.document_label} · {item.section_label}</p>
          <blockquote>{item.quote}</blockquote>
          {item.previous_passage && <button type="button" onClick={() => onPassage(item.previous_passage!, item.origin_release_id)}>
            查看原保存版章节</button>}
          {!!item.affected.length && <><h4>引用此处的图谱内容</h4>
            <ul>{item.affected.map((field) => <li key={`${field.kind}/${field.key}`}>{field.label}</li>)}</ul></>}
          <div className="graph-evolution-form">
            <label>处理方式<select value={action} onChange={(event) => setAction(event.target.value as RepairChange["action"])}>
              <option value="replace">补充或更新依据</option><option value="withdraw">撤回失效依据</option>
            </select></label>
            {action === "replace" ? <>
              {source && <blockquote>{source.quote}</blockquote>}
              <button type="button" onClick={() => setPicking(true)}>从目标保存版选取原文</button>
            </> : alternatives.length > 0 && <fieldset>
              <legend>确认仍能独立支持原内容的依据</legend>
              {alternatives.map((key) => <label className="graph-evolution-checkbox" key={key}>
                <input type="checkbox" checked={independent.includes(key)} onChange={(event) =>
                  setIndependent((items) => event.target.checked ? [...items, key] : items.filter((item) => item !== key))} />
                {reviews.available_evidence[key]}
              </label>)}
            </fieldset>}
            <label>核对理由<textarea maxLength={300} value={reason} onChange={(event) => setReason(event.target.value)} /></label>
            <button type="button" className="primary" disabled={!reason.trim() || (action === "replace" && !source)}
              onClick={() => onDraft({
                kind: "evidence_repair", evidence_key: item.key, action, reason: reason.trim(),
                source: action === "replace" ? source! : null,
                independent_evidence_keys: action === "withdraw" ? independent : [],
              }, item)}>加入差异候选</button>
          </div>
        </article>
      </div>
    </>}
  </ReferenceDialog>;
}

export default function BusinessGraphEvolution({
  project, analysis, graph, scene, initialStep, initialProposal, fixedEvidenceRelease, onClose, onApplied, onPickEvidence,
}: {
  project: string;
  analysis: string;
  graph?: string;
  scene?: GraphScenario;
  initialStep?: string;
  initialProposal?: Proposal;
  fixedEvidenceRelease?: string;
  onClose: () => void;
  onApplied?: (step: string, scenario?: string) => void;
  onPickEvidence?: (source: PickedGraphEvidence) => void;
}) {
  const base = evolutionPath(project);
  const selecting = !!onPickEvidence;
  const [workspace, setWorkspace] = useState<Workspace>();
  const [release, setRelease] = useState("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState<SourcePage>();
  const [cursor, setCursor] = useState("");
  const [source, setSource] = useState<SourceText>();
  const [passage, setPassage] = useState<Passage>();
  const [quoteNotice, setQuoteNotice] = useState("");
  const [evidence, setEvidence] = useState<{ source: SourceText; passage: Passage }>();
  const [reviews, setReviews] = useState<EvidenceReviews>();
  const sourceArea = useRef<HTMLTextAreaElement>(null);
  const [step, setStep] = useState(initialStep || scene?.start_step || "");
  const [kind, setKind] = useState<Kind>("rule");
  const [label, setLabel] = useState("");
  const [condition, setCondition] = useState("");
  const [operation, setOperation] = useState<Operation>("update");
  const [requiresRule, setRequiresRule] = useState(false);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [pending, setPending] = useState<PendingProposals>();
  const [proposal, setProposal] = useState<Proposal>();
  const [groupId, setGroupId] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [decisions, setDecisions] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [result, setResult] = useState<Receipt>();
  const [stale, setStale] = useState(false);
  const [rebaseNotice, setRebaseNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const lifetime = useRef(new AbortController());
  const sourceRequest = useRef<AbortController | undefined>(undefined);
  const retryRequest = useRef<{ path: string; body: string; key: string } | undefined>(undefined);
  const notifyApplied = useRef(false);
  const scope = new URLSearchParams({ analysis_set_id: analysis }).toString();
  const sourceQuery = new URLSearchParams(scope);
  if (release) sourceQuery.set("target_release_id", release);
  const sourceScope = sourceQuery.toString();
  if (graph && !initialProposal) sourceQuery.set("graph_key", graph);
  if (query) sourceQuery.set("query", query);
  if (cursor) sourceQuery.set("after", cursor);
  const sourcePath = `${base}/sources?${sourceQuery}`;
  const selectedGroup = proposal?.groups.find((item) => item.id === groupId);
  const pendingProofs = Object.fromEntries(drafts.flatMap((item) =>
    item.kind === "evidence_repair" && item.source ? [[item.evidence_key, item.source.quote]] : []));

  function report(error: unknown) {
    if (error instanceof DOMException && error.name === "AbortError") return;
    setError(error instanceof Error ? error.message : "暂时无法读取关联图谱资料。");
    if (error instanceof ApiError) {
      if (error.status === 412) setStale(true);
      if (error.status === 403 || error.status === 404) {
        setEvidence(undefined);
        setReviews(undefined);
        setPage(undefined);
        setPending(undefined);
        setProposal(undefined);
        setDrafts([]);
        setResult(undefined);
        setSource(undefined);
        setPassage(undefined);
        setSelected([]);
      }
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    void api<Workspace>(`${base}/workspace?${scope}`, { signal: controller.signal }).then((response) => {
      setWorkspace(response);
      if (!initialProposal && (graph || selecting)) setRelease(fixedEvidenceRelease || response.releases[0]?.id || "");
    }).catch(report);
    return () => {
      controller.abort();
      sourceRequest.current?.abort();
    };
  }, [base, graph, scope, selecting, initialProposal, fixedEvidenceRelease]);

  useEffect(() => {
    if (!initialProposal) return;
    setRelease(initialProposal.target_release_id);
    review(initialProposal);
  }, [initialProposal]);

  useEffect(() => {
    if (initialProposal || !workspace || (graph || selecting) && !release) return;
    const controller = new AbortController();
    setPage(undefined);
    void api<SourcePage>(sourcePath, { signal: controller.signal }).then(setPage).catch(report);
    return () => controller.abort();
  }, [workspace, graph, selecting, release, sourcePath, initialProposal]);

  async function readSource(item: Source, offset = 0) {
    sourceRequest.current?.abort();
    const controller = new AbortController();
    sourceRequest.current = controller;
    setError("");
    setPassage(undefined);
    setQuoteNotice("");
    setSource(undefined);
    try {
      const url = `${base}/sources/${item.document_revision_id}/${item.section_revision_id}?${sourceScope}&offset=${offset}`;
      setSource(await api<SourceText>(url, { signal: controller.signal }));
    } catch (error) {
      report(error);
    }
  }

  function choosePassage(text: HTMLTextAreaElement) {
    if (!source) return;
    const offsets = [0];
    let offset = 0;
    for (const character of source.text.match(/\r\n|[\s\S]/gu) || []) {
      const displayedLength = character === "\r\n" ? 1 : character.length;
      for (let index = 0; index < displayedLength; index++) offsets.push(offset + character.length);
      offset += character.length;
    }
    const before = offsets[text.selectionStart];
    const after = offsets[text.selectionEnd];
    const quote = source.text.slice(before, after);
    const start = source.offset + Array.from(source.text.slice(0, before)).length;
    const length = Array.from(quote).length;
    if (!quote.trim() || length > 2000) {
      setQuoteNotice("请选择 1 至 2,000 字的连续原文。");
      setPassage(undefined);
      return;
    }
    setQuoteNotice("");
    const selectedPassage = {
      document_revision_id: source.document_revision_id,
      section_revision_id: source.section_revision_id, start, end: start + length, quote,
    };
    if (onPickEvidence && release) {
      onPickEvidence({
        release_id: release, passage: selectedPassage,
        document_label: source.document_label, section_label: source.section_label,
      });
    } else setPassage(selectedPassage);
  }

  async function openEvidence(passage: Passage | null | undefined, evidenceRelease = proposal?.target_release_id) {
    if (!passage || !evidenceRelease) return;
    const params = new URLSearchParams(scope);
    params.set("target_release_id", evidenceRelease);
    params.set("offset", String(Math.max(0, passage.start - 300)));
    setError("");
    try {
      const source = await api<SourceText>(
        `${base}/sources/${passage.document_revision_id}/${passage.section_revision_id}?${params}`,
        { signal: lifetime.current.signal },
      );
      const characters = Array.from(source.text);
      if (characters.slice(passage.start - source.offset, passage.end - source.offset).join("") !== passage.quote)
        throw new Error("当前版本中无法核对这段引文。");
      setEvidence({ source, passage });
    } catch (error) {
      report(error);
    }
  }

  async function showEvidenceReviews() {
    if (!release || !graph) return;
    setBusy(true);
    setError("");
    try {
      setReviews(await api<EvidenceReviews>(`${base}/evidence-changes/${encodeURIComponent(graph)}?${sourceScope}`,
        { signal: lifetime.current.signal }));
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }

  function addDraft() {
    if (!scene || !source || !passage || !step || drafts.length >= 20) return;
    const effect = kind === "effect";
    const branch = kind === "branch";
    if (effect && !label.trim() || branch && (!condition.trim() || !label.trim())) return;
    const change = {
      kind, scenario_key: scene.key, step_key: step, source: passage,
      condition: kind === "evidence" ? null : condition.trim() || null,
      label: effect || branch ? label.trim() : null,
      operation: effect ? operation : null, requires_rule: (effect || branch) && requiresRule,
      document_label: source.document_label, section_label: source.section_label,
    };
    setDrafts([...drafts, change]);
    setLabel("");
    setCondition("");
    setRequiresRule(false);
  }

  async function post<T>(path: string, data: unknown) {
    const body = JSON.stringify(data);
    const previous = retryRequest.current;
    const init = mutation("POST", data);
    const headers = new Headers(init.headers);
    if (previous?.path === path && previous.body === body) headers.set("Idempotency-Key", previous.key);
    retryRequest.current = { path, body, key: headers.get("Idempotency-Key")! };
    const response = await api<T>(path, { ...init, headers, signal: lifetime.current.signal });
    retryRequest.current = undefined;
    return response;
  }

  function review(response: Proposal, rebased?: Rebase) {
    const applicable = response.groups.filter((group) =>
      !group.conflict_with.length && !group.blocked_reason && !group.already_present &&
      !response.applied_group_ids.includes(group.id));
    const ids = new Set(applicable.map(({ id }) => id));
    const eligible = applicable.filter((group) => group.depends_on.every((id) =>
      ids.has(id) || response.applied_group_ids.includes(id) || response.groups.some(
        (candidate) => candidate.id === id && candidate.already_present,
      )));
    setProposal(response);
    setDecisions(Object.fromEntries((rebased?.conflict_resolutions || []).map((item) => [item.group_id, item.reason])));
    setReason("");
    setGroupId(eligible[0]?.id || response.groups[0]?.id || "");
    setSelected(rebased?.selected_group_ids || eligible.map(({ id }) => id));
    const recheck = rebased?.mapping.filter((item) => ["changed", "blocked"].includes(item.state)).length;
    setRebaseNotice(rebased ? `保留 ${rebased.selected_group_ids.length} 组选择。需要复查 ${recheck} 组。` : "");
    setStale(false);
    setResult(undefined);
  }

  async function createPreview(changes: DraftChange[], selectedRelease = release) {
    setBusy(true);
    setError("");
    try {
      const response = await post<Proposal>(`${base}/proposals`, {
        graph_key: graph, analysis_set_id: analysis, target_release_id: selectedRelease, changes,
      });
      review(response);
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }

  async function rebase(groupIds = selected) {
    if (!proposal || busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await post<Rebase>(`${base}/proposals/${proposal.id}/rebase`, {
        group_ids: groupIds,
        conflict_resolutions: groupIds.filter((id) => decisions[id]).map((id) => ({ group_id: id, reason: decisions[id] })),
      });
      review(result.proposal, result);
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }

  async function showPending(after?: string) {
    if (!graph) return;
    setBusy(true);
    setError("");
    try {
      const query = new URLSearchParams(scope);
      query.set("graph_key", graph);
      query.set("limit", String(pendingPageSize));
      if (after) query.set("after", after);
      const items = await api<Proposal[]>(`${base}/proposals?${query}`, { signal: lifetime.current.signal });
      setPending((previous) => ({
        items: after ? [...(previous?.items || []), ...items] : items,
        next: items.length === pendingPageSize ? items.at(-1)?.id : undefined,
      }));
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }

  function decide(group: Group) {
    const explanation = reason.trim();
    if (!explanation) return;
    const next = { ...decisions, [group.id]: explanation };
    group.conflict_with.forEach((id) => { delete next[id]; });
    setDecisions(next);
    setSelected([...new Set([
      ...selected.filter((id) => !group.conflict_with.includes(id)),
      group.id,
      ...group.depends_on.filter((id) => !proposal?.groups.some((item) => item.id === id && item.already_present)),
    ])]);
  }

  function toggle(group: Group, checked: boolean) {
    const next = new Set(selected);
    if (checked) {
      next.add(group.id);
      group.depends_on.forEach((id) => {
        if (!proposal?.applied_group_ids.includes(id) && !proposal?.groups.some((item) => item.id === id && item.already_present))
          next.add(id);
      });
    } else {
      next.delete(group.id);
      proposal?.groups.forEach((item) => { if (item.depends_on.includes(group.id)) next.delete(item.id); });
    }
    setSelected(Array.from(next));
  }

  async function apply() {
    if (!proposal || busy || !selected.length) return;
    setBusy(true);
    setError("");
    try {
      const receipt = await post<Receipt>(`${base}/proposals/${proposal.id}/apply`, {
        base_graph_version: proposal.base_graph_version, scope_fingerprint: proposal.scope_fingerprint,
        workspace_generation: proposal.workspace_generation, group_ids: selected,
        conflict_resolutions: selected.filter((id) => decisions[id])
          .map((id) => ({ group_id: id, reason: decisions[id] })),
      });
      setResult(receipt);
      notifyApplied.current ||= receipt.changed;
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }

  function close() {
    if (busy) return;
    if (notifyApplied.current && onApplied) {
      const appliedScenario = proposal?.groups.find((group) =>
        result?.applied_group_ids.includes(group.id) && group.published_scenario_key)?.published_scenario_key;
      const change = selectedGroup?.change;
      onApplied(change && "step_key" in change ? change.step_key : step, appliedScenario);
    }
    else onClose();
  }

  return (
    <ReferenceDialog title={initialProposal ? "核对图谱差异" : graph ? "分析资料变化" : selecting ? "选择证据原文" : "项目证据"}
      className="graph-evolution" onClose={close}>
      {reviews && <EvidenceRepairPanel project={project} analysis={analysis} release={release}
        reviews={{ ...reviews, available_evidence: { ...reviews.available_evidence, ...pendingProofs } }}
        onClose={() => setReviews(undefined)} onPassage={(passage, version) => void openEvidence(passage, version)}
        onDraft={(change, item) => {
          setDrafts((current) => [...current.filter((row) => row.kind !== "evidence_repair" || row.evidence_key !== item.key),
            { ...change, document_label: item.document_label, section_label: item.section_label }]);
          setReviews(undefined);
        }} />}
      {evidence && <ReferenceDialog title="核对章节原文" onClose={() => setEvidence(undefined)}>
        <h3>{evidence.source.document_label} · {evidence.source.section_label}</h3>
        <code>{evidence.source.section_revision_id}</code>
        <blockquote>{Array.from(evidence.source.text).slice(0, evidence.passage.start - evidence.source.offset).join("")}
          <mark>{evidence.passage.quote}</mark>
          {Array.from(evidence.source.text).slice(evidence.passage.end - evidence.source.offset,
            evidence.passage.end - evidence.source.offset + 300).join("")}
        </blockquote>
      </ReferenceDialog>}
      {error && <p className="graph-evolution-message" role="alert">{error}</p>}
      {workspace && !workspace.can_apply && graph && <p className="graph-evolution-message">
        当前可创建差异预览。正式应用需要先在图谱目录启用版本化图谱，并开放应用功能。
      </p>}
      {!workspace && !error && <p role="status">正在读取资料范围…</p>}
      {result && proposal ? (
        <div className="graph-evolution-result" role="status">
          <h3>{result.changed ? "图谱已更新" : "图谱已有这些内容"}</h3>
          <p>已处理 {result.applied_group_ids.length} 组 · 剩余 {result.remaining_group_ids.length} 组</p>
          <p>图谱修订 <code>{result.revision_id}</code></p>
          <div className="reference-actions">
            {!!result.remaining_group_ids.length && <button type="button" disabled={busy}
              onClick={() => void rebase(result.remaining_group_ids)}>重新核对剩余差异</button>}
            <button type="button" className="primary" onClick={close}>{initialProposal ? "查看图谱" : "查看原节点"}</button>
          </div>
        </div>
      ) : proposal ? (
        <>
          {rebaseNotice && <p role="status">{rebaseNotice}</p>}
          <div className="graph-evolution-scope">
            <span>资料版本 {workspace?.releases.find((item) => item.id === proposal.target_release_id)?.release_no}</span>
            <span>选择 {selected.length} / {proposal.groups.length} 组</span>
          </div>
          <div className="graph-evolution-grid">
            <div className="graph-evolution-groups">
              {proposal.groups.map((group) => {
                const applied = proposal.applied_group_ids.includes(group.id);
                const disabled = applied || group.already_present || !!group.blocked_reason ||
                  (!!group.conflict_with.length && !decisions[group.id]);
                return <div className="graph-evolution-group" key={group.id} data-active={group.id === groupId}>
                  <input type="checkbox" checked={selected.includes(group.id)} disabled={disabled || busy}
                    aria-label={`选择${groupKinds[group.change.kind]} ${group.step_label}`}
                    onChange={(event) => toggle(group, event.target.checked)} />
                  <button type="button" onClick={() => {
                    setGroupId(group.id);
                    setReason(decisions[group.id] || "");
                  }} aria-pressed={group.id === groupId}>
                    <strong>{groupKinds[group.change.kind]} · {group.step_label}</strong>
                    <span>{applied ? "已应用" : group.already_present ? "已有依据" :
                      disabled ? "待核对" : group.depends_on.length ? "含前置变更" : "可选"}</span>
                  </button>
                </div>;
              })}
            </div>
            {selectedGroup && <article className="graph-evolution-detail">
              <h3>{selectedGroup.step_label}</h3>
              {"step_key" in selectedGroup.change && <code>{selectedGroup.change.step_key}</code>}
              <div className="graph-evolution-diff">
                <section><h4>当前图谱</h4><p>{selectedGroup.before}</p></section>
                <section><h4>拟应用内容</h4><p>{selectedGroup.after}</p></section>
              </div>
              {selectedGroup.change.kind === "revert" ? <>
                <p>{selectedGroup.change.reason}</p>
                {!!selectedGroup.revert_fields?.length && <div className="graph-evolution-form">
                  <h4>受影响字段</h4>
                  {selectedGroup.revert_fields.map((item) => <section key={`${item.kind}/${item.key}/${item.field}`}>
                    <h5>{item.label} · {restoreFields[item.field] || item.field}</h5>
                    {item.state === "conflict" && <p role="alert">此字段包含后续编辑。</p>}
                    {item.state === "already_present" && <p>当前图谱已包含该结果。</p>}
                    <div className="graph-evolution-diff">
                      {([
                        { label: "当前值", value: item.before, citation: item.before_citation },
                        { label: "恢复后的值", value: item.after, citation: item.after_citation },
                      ]).map(({ label, value, citation }) => <section key={label}>
                        <h6>{label}</h6><p>{value || "无"}</p>
                        {citation && <p>{citation.document_label} · {citation.section_label}<br />
                          <code>{citation.section_revision_id}</code></p>}
                        {citation?.passage && <button type="button"
                          onClick={() => void openEvidence(citation.passage, citation.release_id)}>查看{label === "当前值" ? "当前" : "历史"}原文</button>}
                      </section>)}
                    </div>
                  </section>)}
                </div>}
              </> : <h4>证据原文</h4>}
              {selectedGroup.evidence_review && <>
                <blockquote>{selectedGroup.evidence_review.quote}</blockquote>
                {selectedGroup.evidence_review.previous_passage && <button type="button" onClick={() => void openEvidence(
                  selectedGroup.evidence_review!.previous_passage!, selectedGroup.evidence_review!.origin_release_id,
                )}>查看原保存版章节</button>}
                {selectedGroup.change.kind === "evidence_repair" && <p>{selectedGroup.change.reason}</p>}
                {!!selectedGroup.withdrawn_fields?.length && <><h4>将随依据撤回的内容</h4>
                  <ul>{selectedGroup.withdrawn_fields.map((row) => <li key={`${row.kind}/${row.key}`}>{row.label}</li>)}</ul></>}
              </>}
              {selectedGroup.change.source && <>
                <blockquote>{selectedGroup.change.source.quote}</blockquote>
                <p>{selectedGroup.document_label} · {selectedGroup.section_label}</p>
                <button type="button" onClick={() => void openEvidence(selectedGroup.change.source)}>查看章节原文</button>
              </>}
              {selectedGroup.supplementary_sources?.map(({ passage }) => <section key={`${passage.section_revision_id}/${passage.start}/${passage.end}`}>
                <blockquote>{passage.quote}</blockquote>
                <button type="button" onClick={() => void openEvidence(passage)}>核对步骤依据</button>
              </section>)}
              {selectedGroup.blocked_reason && <p className="graph-evolution-message">{selectedGroup.blocked_reason}</p>}
              {selectedGroup.conflict_with.map((id) => proposal.groups.find((item) => item.id === id)).map((other) =>
                other && <section key={other.id} className="graph-evolution-message">
                  <h4>同一条件下的另一份依据</h4>
                  <p>{other.document_label} · {other.section_label}</p>
                  {other.change.source && <>
                    <blockquote>{other.change.source.quote}</blockquote>
                    <button type="button" onClick={() => void openEvidence(other.change.source)}>查看另一处原文</button>
                  </>}
                </section>)}
              {!!selectedGroup.conflict_with.length && !selectedGroup.blocked_reason &&
                !proposal.applied_group_ids.includes(selectedGroup.id) && (
                <div className="graph-evolution-form">
                  <label>适用依据及理由
                    <textarea rows={3} maxLength={300} value={reason} onChange={(event) => setReason(event.target.value)} />
                  </label>
                  <button type="button" disabled={!reason.trim() || busy}
                    onClick={() => decide(selectedGroup)}>采用此组依据</button>
                  {decisions[selectedGroup.id] && <p>采用理由已记录于本次选择。</p>}
                </div>
              )}
              {!!selectedGroup.depends_on.length && <p>{selectedGroup.change.kind === "evidence_repair" ?
                "选择此组时会同时选择核对独立来源所需的补证。" : "选择此组会同时选择同一步骤的前置规则。"}</p>}
            </article>}
          </div>
          <div className="reference-actions">
            {(initialProposal || !proposal.groups.some((group) => group.change.kind === "revert")) &&
              <button type="button" disabled={busy} onClick={() => {
              if (initialProposal) { close(); return; }
              setDrafts(proposal.groups.filter((item) => !proposal.applied_group_ids.includes(item.id))
                .flatMap((item) => item.change.kind === "revert" ? [] :
                  [{ ...item.change, document_label: item.document_label, section_label: item.section_label }]));
              setRelease(proposal.target_release_id);
              setProposal(undefined);
              setPending(undefined);
              setError("");
            }}>修改候选</button>}
            {stale && <button type="button" disabled={busy} onClick={() => void rebase()}>按当前图谱重新比较</button>}
            <button type="button" className="primary" disabled={busy || stale || !proposal.can_apply || !selected.length}
              onClick={() => void apply()}>应用所选（{selected.length} 组）</button>
          </div>
        </>
      ) : workspace && (
        <>
          <div className="graph-evolution-scope">
            <label>资料版本 <select value={release} disabled={drafts.length > 0 || !!fixedEvidenceRelease} onChange={(event) => {
              sourceRequest.current?.abort();
              setRelease(event.target.value);
              setSource(undefined);
              setPassage(undefined);
              setCursor("");
            }}>
              {!graph && !selecting && <option value="">当前工作区</option>}
              {(graph || selecting) && !workspace.releases.length && <option value="">暂无保存版</option>}
              {workspace.releases.map((item) => <option key={item.id} value={item.id}>{item.release_no}</option>)}
            </select></label>
            {graph && <button type="button" disabled={busy} onClick={() => void showPending()}>已保存候选</button>}
            {graph && release && <button type="button" disabled={busy || drafts.length >= 20}
              onClick={() => void showEvidenceReviews()}>核对已采用的依据</button>}
          </div>
          {pending && <section className="graph-evolution-pending">
            <h3>已保存候选</h3>
            {pending.items.length ? pending.items.map((item) => <button type="button" key={item.id} onClick={() => {
              setPending(undefined);
              review(item);
            }}>{item.groups[0]?.step_label} · {item.groups.length} 组 · 已应用 {item.applied_group_ids.length} 组</button>) :
              <p>当前没有可读取的候选。</p>}
            {pending.next && <button className="graph-evolution-pending-more" type="button" disabled={busy}
              onClick={() => void showPending(pending.next)}>加载更多候选</button>}
          </section>}
          {(graph || selecting) && !release ? <p>请先保存包含补充文档的项目版本。</p> : (
            <div className="graph-evolution-grid">
              <section className="graph-evolution-catalog" aria-label="资料清单">
                <form onSubmit={(event) => {
                  event.preventDefault();
                  setCursor("");
                  setQuery(search.trim());
                }}>
                  <label>查找文档或章节<input type="search" value={search} maxLength={200}
                    onChange={(event) => setSearch(event.target.value)} /></label>
                  <button type="submit">查找</button>
                </form>
                {!page && !error && <p role="status">正在读取章节…</p>}
                {page && !page.items.length && <p>当前范围没有匹配的章节。</p>}
                {page?.items.map((item) => <button type="button" key={item.section_revision_id}
                  aria-pressed={source?.section_revision_id === item.section_revision_id} onClick={() => void readSource(item)}>
                  <strong>{item.document_label}</strong>
                  <span>{item.section_label}{graph && ` · ${sourceStates[item.state]}`}</span>
                </button>)}
                {(cursor || page?.next_cursor) && <div className="graph-evolution-pagination">
                  {cursor && <button type="button" onClick={() => setCursor("")}>返回首页</button>}
                  {page?.next_cursor && <button type="button" onClick={() => setCursor(page.next_cursor!)}>下一页</button>}
                </div>}
              </section>
              <section className="graph-evolution-detail">
                {source ? <>
                  <h3>{source.document_label}</h3>
                  <p>{source.section_label}</p>
                  <label>{graph || selecting ? "在原文中选取依据（最多 2,000 字）" : "章节原文"}
                    <textarea ref={sourceArea} aria-label="章节原文" readOnly rows={8} value={source.text} />
                  </label>
                  <div className="graph-evolution-pagination">
                    {source.offset > 0 && <button type="button" onClick={() => void readSource(source, 0)}>原文开头</button>}
                    {source.next_offset !== null && <button type="button"
                      onClick={() => void readSource(source, source.next_offset!)}>下一段原文</button>}
                    {(graph || selecting) && <button type="button" onClick={() => {
                      if (sourceArea.current) choosePassage(sourceArea.current);
                    }}>使用选中的原文</button>}
                  </div>
                  {quoteNotice && <p role="status">{quoteNotice}</p>}
                  <details><summary>原文修订</summary><code>{source.section_revision_id}</code></details>
                </> : <p>选择一个章节查看原文。</p>}
                {scene && source && (
                  <div className="graph-evolution-form">
                    <label>目标步骤<select value={step} onChange={(event) => setStep(event.target.value)}>
                      {scene.steps.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
                    </select></label>
                    <label>变更类型<select value={kind} onChange={(event) => setKind(event.target.value as Kind)}>
                      {Object.entries(kinds).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
                    </select></label>
                    {kind !== "evidence" && <label>适用条件{kind === "branch" ? "（必填）" : ""}
                      <input value={condition} maxLength={300} onChange={(event) => setCondition(event.target.value)} />
                    </label>}
                    {(kind === "effect" || kind === "branch") && <>
                      <label>{kind === "effect" ? "数据对象" : "分支处理步骤"}
                        <input value={label} maxLength={200} onChange={(event) => setLabel(event.target.value)} />
                      </label>
                      {kind === "effect" && <label>数据操作<select value={operation}
                        onChange={(event) => setOperation(event.target.value as Operation)}>
                        {Object.entries(operations).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
                      </select></label>}
                      <label className="graph-evolution-checkbox"><input type="checkbox" checked={requiresRule}
                        onChange={(event) => setRequiresRule(event.target.checked)} /> 依赖同一步骤的待应用规则</label>
                    </>}
                    {passage && <blockquote>{passage.quote}</blockquote>}
                    <button type="button" disabled={!passage || !step || drafts.length >= 20
                      || kind === "effect" && !label.trim() || kind === "branch" && (!label.trim() || !condition.trim())}
                      onClick={addDraft}>加入候选</button>
                  </div>
                )}
              </section>
            </div>
          )}
          {drafts.length > 0 && (
            <section className="graph-evolution-pending">
              <h3>待预览变更（{drafts.length} 组）</h3>
              {drafts.map((draft, index) => <div key={index}>
                <span>{groupKinds[draft.kind]} · {draft.kind === "scenario" ? draft.scene.label : draft.kind === "evidence_repair" ?
                  (draft.action === "replace" ? "补证" : "撤回") : scene?.steps.find((item) => item.key === draft.step_key)?.label || draft.step_key}
                  {" · "}{draft.document_label}{"label" in draft && draft.label && ` · ${draft.label}`}</span>
                <button type="button" disabled={busy}
                  onClick={() => setDrafts(drafts.filter((_, item) => index !== item))}>移除</button>
              </div>)}
              <button type="button" className="primary" disabled={busy} onClick={() => {
                const changes = drafts.map(({ document_label: _document, section_label: _section, ...change }) => change);
                void createPreview(changes);
              }}>预览差异</button>
            </section>
          )}
        </>
      )}
    </ReferenceDialog>
  );
}
