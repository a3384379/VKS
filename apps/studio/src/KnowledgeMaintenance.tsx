import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronRight, History, ListChecks, Network, Plus, Search, Workflow } from "lucide-react";
import type { ReactNode } from "react";
import { ApiError, api, date, mutation } from "../../web/src/api";
import { knowledgePath, scopeParams } from "./knowledgePropertiesModel";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import "./knowledge-maintenance.css";

const triggers = {
  referenced_content_changed: "引用目标正文变化",
  source_imported: "导入新资料",
  assessment_current: "生成当前判断",
  manual: "手动运行",
};
const actions = {
  collect_evidence: "收集证据",
  reevaluate: "重新评估",
  prepare_document_changes: "准备文档变更",
  apply_changes: "应用变更",
  acknowledge_handled_references: "确认本次处理的引用",
  save_snapshot: "保存知识版本",
};
type RuleFields = {
  name: string; enabled: boolean; trigger: keyof typeof triggers; actions: (keyof typeof actions)[];
  mode: "plan_only" | "automatic";
  scope: { view_id?: string | null; view_row_version?: number | null; graph_release_id?: string | null; graph_key?: string | null; gap_key?: string | null; target_document_ids: string[] };
  conditions: { assessment_origin: ("service_model" | "external_agent")[]; answerability: ["answerable"]; validity: "current" };
  limits: { max_documents: number; max_model_calls: number; max_rounds: number };
};
type Rule = RuleFields & { rule_id: string; row_version: number; updated_at: string };
export type Assessment = {
  subject: { graph_key: string; gap_key: string };
  assessment_id: string; origin: "service_model" | "external_agent" | "manual" | "legacy";
  answerability: "answerable" | "insufficient" | "conflicting" | "unknown";
  validity: "current" | "stale" | "unavailable" | "unknown";
  quotes: { quote: string; item_id: string }[];
  evidence_refs: (Target & { source_scope: KnowledgeScope })[];
  reason: string; evaluator_version: string; created_at: string;
};
export type Issue = { graph_release_id: string; graph_key: string; gap_key: string; question: string; missing_evidence: string; assessment?: Assessment };
export type Run = {
  cleanup?: {title: string; route: string; selector: string; reason: "removed" | "covered" | "renamed" | "moved" | "merged" | "shared" | "uncertain" | "retained";
    destination?: string | null; citations: number; supplements: number}[];
  cleanup_release_id?: string | null;
  restored_release_id?: string | null;
  prototype_title?: string | null;
  changed_title?: string | null;
  changes?: { document_id: string; assessment_id: string; title: string; section: string;
    kind: "supplement" | "refresh"; before: string; after: string }[];
  run_id: string; job_id: string; rule_id: string; rule_version: number; event_kind: string; state: string;
  created_at: string; origin: { parent_run_id: string | null; root_event_id: string };
  steps: { action: string; state: string; pack_id?: string | null; code?: string | null; assessment_id?: string | null }[];
  assessment_ids: string[]; new_revision_ids: string[];
  change_set_id?: string | null; release_id?: string | null;
};
type RunPage = { items: Run[]; next_before?: string | null };
const historyPageSize = 20;

async function readRunHistory(prefix: string, count: number, signal: AbortSignal): Promise<RunPage> {
  const items: Run[] = [];
  let before: string | null = null;
  do {
    const params = new URLSearchParams({ limit: String(Math.min(40, count - items.length)) });
    if (before) params.set("before", before);
    const page: RunPage = await api(`${prefix}/maintenance-runs?${params}`, { signal });
    items.push(...page.items);
    before = page.next_before ?? null;
  } while (before && items.length < count);
  return { items, next_before: before };
}
type ViewOption = { view_id: string; row_version: number; name: string; definition: { scope: { mode: string } } };
type DocOption = Target & { title: string; path: string };
const stateLabel: Record<string, string> = {
  queued: "排队中", running: "运行中", waiting_input: "等待依据", conflict: "冲突",
  completed: "完成", prepared: "变更已准备", failed: "失败", cancelled: "已取消", skipped: "已跳过",
};
const validity = { current: "依据有效", stale: "依据已变化", unavailable: "依据不可读取", unknown: "依据待核对" };
const origins = { service_model: "服务模型", external_agent: "外部代理", manual: "人工", legacy: "历史记录" };
const answers = { answerable: "资料可回答", insufficient: "资料不足", conflicting: "依据冲突", unknown: "待判断" };
export const reviewMessages = {
  INPUT_ALREADY_EVALUATED: "相同输入已有评估记录，未重复调用。请先核对原回执。",
  LEGACY_INPUT_ALREADY_EVALUATED: "旧回执已评估过相同检索材料，未重复调用。",
  GRAPH_ALREADY_VERIFIED: "图谱已核实，未再次调用模型。",
  GRAPH_RECOVERY_AVAILABLE: "有可恢复的历史核实依据，未再次调用模型。",
  ASSESSMENT_INPUT_CHANGED: "评估输入已变化，请核对当前依据。",
  ASSESSMENT_NOT_AUTHORITATIVE: "原判断无法证明当前结果，未采用。",
  ASSESSMENT_ACTOR_CHANGED: "原判断来自其他调用身份，未采用。",
};
const codes: Record<string, string> = {
  ...reviewMessages,
  NO_CHANGED_REFERENCES: "当前范围没有已变更的引用目标", NO_VISIBLE_GRAPH_ISSUE: "当前范围没有可读的已记录问题",
  NO_APPLICABLE_CURRENT_ASSESSMENT: "当前判断缺少可用于更新的准确依据", EVIDENCE_CONFLICT: "依据存在冲突，已暂停文档变更",
  NO_EXPORTABLE_EVIDENCE: "没有符合模型资料权限的原文", MODEL_CALL_LIMIT_OR_INTERRUPTED: "模型额度已用完或上次调用未返回",
  VKS_MODEL_NOT_CONFIGURED: "项目尚未启用可用模型", VKS_CHANGESET_STALE: "文档或依赖版本已有变化",
  VKS_VERSION_CONFLICT: "规则或当前版本已有变化", NO_CURRENT_ASSESSMENT: "没有依据有效的判断",
  VKS_LIMIT_EXCEEDED: "本次因果链达到额度上限",
};
const initial = (): RuleFields => ({
  name: "", enabled: false, trigger: "source_imported", scope: { target_document_ids: [] },
  actions: ["collect_evidence", "reevaluate"], mode: "plan_only",
  conditions: { assessment_origin: ["service_model"], answerability: ["answerable"], validity: "current" },
  limits: { max_documents: 20, max_model_calls: 8, max_rounds: 3 },
});

const listPageSize = 30;

function useMaintenancePage<T>(url: string | null, revision: string) {
  const [position, setPosition] = useState({ url, index: 0 });
  const index = position.url === url ? position.index : 0;
  const [reply, setReply] = useState<{ url: string; index: number; revision: string; rows: T[]; error: string }>();
  useEffect(() => {
    if (!url) return;
    const controller = new AbortController();
    const path = new URL(url, window.location.origin);
    path.searchParams.set("offset", String(index * listPageSize));
    path.searchParams.set("limit", String(listPageSize + 1));
    api<T[]>(path.pathname + path.search, { signal: controller.signal })
      .then((rows) => { if (!controller.signal.aborted) setReply({ url, index, revision, rows, error: "" }); })
      .catch((error: Error) => {
        if (!controller.signal.aborted) setReply({ url, index, revision, rows: [], error: error.message });
      });
    return () => controller.abort();
  }, [url, index, revision]);
  const current = reply && reply.url === url && reply.index === index ? reply : undefined;
  return {
    rows: current?.rows.slice(0, listPageSize) ?? [],
    index, busy: Boolean(url && current?.revision !== revision), error: current?.error ?? "",
    more: (current?.rows.length ?? 0) > listPageSize,
    move: (next: number) => setPosition({ url, index: next }),
  };
}

function MaintenancePager({ index, more, busy, move }: {
  index: number; more: boolean; busy: boolean; move: (next: number) => void;
}) {
  if (index === 0 && !more) return null;
  return <div className="maintenance-actions">
    <button type="button" disabled={busy || index === 0} onClick={() => move(index - 1)}>上一页</button>
    <span aria-live="polite">第 {index + 1} 页</span>
    <button type="button" disabled={busy || !more} onClick={() => move(index + 1)}>下一页</button>
  </div>;
}

export function KnowledgeMaintenance({
  projectId, scope, editable, selectionVersion, onOpenSource, onOpenChangeSet,
}: {
  projectId: string; scope: KnowledgeScope; editable: boolean; selectionVersion?: number;
  onOpenSource?: (target: Target, scope: KnowledgeScope) => void;
  onOpenChangeSet?: (changeSetId: string) => void;
}) {
  const prefix = knowledgePath(projectId);
  const { analysis_set_id, release_id } = scope;
  const exact = useMemo<KnowledgeScope>(() => release_id !== undefined ? { release_id } : { analysis_set_id }, [release_id, analysis_set_id]);
  const writable = editable && !release_id;
  const [runs, setRuns] = useState<RunPage>();
  const [historyLimit, setHistoryLimit] = useState(historyPageSize);
  const [historyBusy, setHistoryBusy] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const [assessmentId, setAssessmentId] = useState<string>();
  const [assessment, setAssessment] = useState<Assessment>();
  const [refresh, setRefresh] = useState(0);
  const revision = JSON.stringify([refresh, selectionVersion, exact]);
  const rulePage = useMaintenancePage<Rule>(writable ? prefix + "/maintenance-rules" : null, revision);
  const issuePage = useMaintenancePage<Issue>(prefix + "/maintenance-issues?" + scopeParams(exact), revision);
  const rules = rulePage.rows, issues = issuePage.rows;
  const [failure, setFailure] = useState("");
  const [editor, setEditor] = useState<Rule | Issue | "new">();
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("");
  const needle = query.trim().toLowerCase();
  const visible = issues.filter((issue) =>
    (!status || (issue.assessment?.answerability ?? "unknown") === status) &&
    [issue.question, issue.graph_key, issue.gap_key, issue.missing_evidence]
      .some((text) => text.toLowerCase().includes(needle)));
  const judgment = useRef<HTMLElement>(null);
  const ruleList = useRef<HTMLElement>(null);
  const runList = useRef<HTMLElement>(null);
  const [selectedRun, setSelectedRun] = useState<Run>();
  const [starting, setStarting] = useState(false);
  const startRequest = useRef<AbortController | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    setAssessmentId(undefined);
    setAssessment(undefined);
    setSelectedRun(undefined);
    setFailure("");
    setRuns(undefined);
    setHistoryLimit(historyPageSize);
    setQuery("");
    setStatus("");
    setEditor(undefined);
    setStarting(false);
    return () => {
      startRequest.current?.abort();
      startRequest.current = null;
    };
  }, [exact, prefix]);

  useEffect(() => {
    if (!writable) return;
    const controller = new AbortController();
    let timer: number | undefined;
    let wasRunning = false;
    setHistoryError("");
    setHistoryBusy(true);
    async function poll() {
      try {
        const recent = await readRunHistory(prefix, historyLimit, controller.signal);
        if (controller.signal.aborted) return;
        setRuns(recent);
        const running = recent.items.some(({ state }) => state === "queued" || state === "running");
        if (running)
          timer = window.setTimeout(poll, 1400);
        else if (wasRunning)
          setRefresh((n) => n + 1);
        wasRunning = running;
      } catch (error) {
        if (controller.signal.aborted) return;
        setHistoryError((error as Error).message);
        if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
          setRuns(undefined);
          setSelectedRun(undefined);
        }
      } finally {
        if (!controller.signal.aborted) setHistoryBusy(false);
      }
    }
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [exact, historyLimit, prefix, refresh, selectionVersion, writable]);

  useEffect(() => {
    if (editor && dialog.current && !dialog.current.open) {
      dialog.current.showModal();
      dialog.current.querySelector<HTMLInputElement>("input[name=rule-name]")?.focus();
    }
    if (!editor && dialog.current?.open) dialog.current.close();
  }, [editor]);

  useEffect(() => {
    if (!assessmentId) return;
    const controller = new AbortController();
    setAssessment(undefined);
    api<Assessment>(`${prefix}/assessments/${assessmentId}`, { signal: controller.signal })
      .then((value) => { if (!controller.signal.aborted) setAssessment(value); })
      .catch((error: Error) => { if (!controller.signal.aborted) setFailure(error.message); });
    return () => controller.abort();
  }, [assessmentId, exact, prefix, refresh, selectionVersion]);

  useEffect(() => {
    if (assessment && assessment.assessment_id === assessmentId) judgment.current?.focus();
  }, [assessment, assessmentId]);

  async function runRule(rule: Rule) {
    if (!analysis_set_id || !selectionVersion || startRequest.current) return;
    const controller = new AbortController();
    startRequest.current = controller;
    setStarting(true);
    setFailure("");
    try {
      const run = await api<Run>(`${prefix}/maintenance-runs`, {
        ...mutation("POST", {
          rule_id: rule.rule_id, expected_rule_version: rule.row_version,
          analysis_set_id, expected_selection_version: selectionVersion,
        }), signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setSelectedRun((current) => current === selectedRun ? run : current);
      setRefresh((n) => n + 1);
    } catch (error) {
      if (!controller.signal.aborted) setFailure((error as Error).message);
    } finally {
      if (startRequest.current === controller) {
        startRequest.current = null;
        setStarting(false);
      }
    }
  }
  async function disable(rule: Rule) {
    try {
      await api(`${prefix}/maintenance-rules/${rule.rule_id}/disable`, mutation("POST", { row_version: rule.row_version }));
      setRefresh((n) => n + 1);
    } catch (error) { setFailure((error as Error).message); }
  }
  const listFailure = failure || rulePage.error || issuePage.error;
  const detail = runs?.items.find((run) => run.run_id === selectedRun?.run_id) ?? selectedRun;
  return <section className="knowledge-maintenance" aria-label="自动维护">
    <header className="maintenance-heading">
      <div><h2>自动维护</h2>
        <p>{writable ? "从图谱问题创建规则，跟踪证据变化和文档更新。" : "查看当前版本记录的图谱问题与判断依据。"}</p>
      </div>
      {writable && <div className="maintenance-actions">
        <button className="maintenance-jump" type="button" onClick={() => ruleList.current?.focus()}>规则</button>
        <button className="maintenance-jump" type="button" onClick={() => runList.current?.focus()}>执行记录</button>
        <button className="primary" type="button" onClick={() => setEditor("new")}><Plus size={16} aria-hidden="true" />新增规则</button>
      </div>}
    </header>
    {listFailure && <p role="alert" className="knowledge-error">{listFailure} <button type="button" onClick={() => { setFailure(""); setRefresh((n) => n + 1); }}>重试</button></p>}
    {(rulePage.busy || issuePage.busy) && <p role="status">正在读取维护记录…</p>}
    <div className="maintenance-layout">
      <section className="maintenance-issues" aria-label="已记录问题">
        <header>
          <h3><ListChecks size={18} aria-hidden="true" />已记录问题</h3>
          {!issuePage.busy && !issuePage.error && <span role="status">本页 {visible.length} / {issues.length} 条</span>}
        </header>
        {issues.length > 0 && <div className="maintenance-filters">
          <label className="studio-search-field"><Search size={16} aria-hidden="true" />
            <input type="search" aria-label="搜索本页问题" value={query} placeholder="搜索本页问题、图谱或证据"
              onChange={(event) => setQuery(event.target.value)} />
          </label>
          <select value={status} aria-label="筛选本页判断" onChange={(event) => setStatus(event.target.value)}>
            <option value="">全部判断</option>
            {Object.entries(answers).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
          {(query || status) && <button type="button" onClick={() => { setQuery(""); setStatus(""); }}>重置</button>}
        </div>}
        {assessmentId && assessment?.assessment_id !== assessmentId && !failure && <p role="status">正在读取判断依据…</p>}
        {assessment && assessment.assessment_id === assessmentId && <article aria-label="判断依据" ref={judgment} tabIndex={-1} className="maintenance-detail">
          <header><h4>{answers[assessment.answerability]} · {validity[assessment.validity]}</h4>
            <button type="button" onClick={() => { setAssessmentId(undefined); setAssessment(undefined); }}>收起</button></header>
          <p>{origins[assessment.origin]} · {assessment.evaluator_version} · {date(assessment.created_at)}</p>
          <p>判断回执编号 <code>{assessment.assessment_id}</code></p>
          <p>{assessment.reason}</p>
          {assessment.quotes.map((quote, i) => <div key={`${quote.item_id}:${i}`}>
            <blockquote>{quote.quote}</blockquote>
            {onOpenSource && assessment.evidence_refs[i] && <button type="button"
              onClick={() => onOpenSource(assessment.evidence_refs[i], assessment.evidence_refs[i].source_scope)}>打开依据</button>}
          </div>)}
        </article>}
        {!issues.length && !issuePage.busy && !issuePage.error && <p className="maintenance-empty">当前范围没有可读的已记录问题。</p>}
        {!!issues.length && !visible.length && <p className="maintenance-empty">本页没有匹配的问题。</p>}
        {visible.map((issue) => {
          const result = issue.assessment;
          return <details key={issueId(issue)} className="maintenance-issue">
            <summary>
              <ChevronRight size={16} aria-hidden="true" />
              <strong>{issue.question}</strong>
              <span className="maintenance-status" data-state={result?.answerability}>
                {answers[result?.answerability ?? "unknown"]}
                {result?.answerability === "answerable" && ["service_model", "external_agent"].includes(result.origin) && "（AI 判断）"}
              </span>
              <span className="maintenance-issue-context">
                <span title={issue.graph_key}><Network size={13} aria-hidden="true" />{issue.graph_key}</span>
                <span>{issue.missing_evidence}</span>
              </span>
            </summary>
            <div className="maintenance-evidence">
              <p>{issue.missing_evidence}</p>
              <small>图谱 {issue.graph_key} · 问题 {issue.gap_key} · 保存版 {issue.graph_release_id}</small>
              <div className="maintenance-actions">
                {result && <button type="button" onClick={() => {
                  if (result.assessment_id === assessment?.assessment_id) judgment.current?.focus();
                  else setAssessmentId(result.assessment_id);
                }}>查看判断依据 · {validity[result.validity]}</button>}
                {writable && <button type="button" className="maintenance-create" onClick={() => setEditor(issue)}>
                  <Plus size={15} aria-hidden="true" />以此问题建规则
                </button>}
              </div>
            </div>
          </details>;
        })}
        <MaintenancePager {...issuePage} />
      </section>
      {writable && <div className="maintenance-side">
        <section aria-label="规则" ref={ruleList} tabIndex={-1}>
          <h3><Workflow size={18} aria-hidden="true" />维护规则</h3>
          {!rules.length && !rulePage.busy && !rulePage.error && <div className="maintenance-empty">
            <strong>还没有维护规则</strong>
            <p>{issues.length ? "展开一个问题，选择「以此问题建规则」。" : "选择「新增规则」，设置触发条件和维护范围。"}新规则默认暂停。</p>
          </div>}
          {rules.map((rule) => <article key={rule.rule_id}>
            <strong>{rule.name}</strong>
            <p>{triggers[rule.trigger]} · {rule.enabled ? "已启用" : "已暂停"} · {rule.mode === "automatic" ? "自动执行" : "仅生成变更"}</p>
            <p>最多 {rule.limits.max_documents} 份文档 · {rule.limits.max_model_calls} 次模型调用 · {rule.limits.max_rounds} 轮</p>
            <div className="maintenance-actions">
              <button type="button" onClick={() => setEditor(rule)}>编辑规则</button>
              {rule.enabled && <button type="button" onClick={() => void disable(rule)}>暂停</button>}
              <button type="button" disabled={!selectionVersion || starting} onClick={() => void runRule(rule)}>运行一次</button>
            </div>
          </article>)}
          <MaintenancePager {...rulePage} />
        </section>
        <section aria-label="执行记录" ref={runList} tabIndex={-1}>
          <h3><History size={18} aria-hidden="true" />执行记录</h3>
          {historyError && <p role="alert" className="knowledge-error">{historyError} <button type="button"
            onClick={() => setRefresh((n) => n + 1)}>重试执行记录</button></p>}
          {historyBusy && <p role="status">正在读取执行记录…</p>}
          {runs && !runs.items.length && !historyBusy && !historyError && <p className="maintenance-empty">运行规则后，在这里查看进度和结果。</p>}
          <div className="maintenance-history">
            {runs?.items.map((run) => <button type="button" key={run.run_id} className="maintenance-run"
              aria-pressed={detail?.run_id === run.run_id} onClick={() => setSelectedRun(run)}>
              {stateLabel[run.state] ?? run.state} · {rules.find((rule) => rule.rule_id === run.rule_id)?.name ?? "维护规则"} · {date(run.created_at)}
            </button>)}
            {runs?.next_before && <button type="button" disabled={historyBusy}
              onClick={() => setHistoryLimit((limit) => limit + historyPageSize)}>更早的记录</button>}
          </div>
          {detail && <article aria-label="运行详情" className="maintenance-detail">
            <h4>{stateLabel[detail.state] ?? detail.state}</h4>
            <p>{triggers[detail.event_kind as keyof typeof triggers] ?? (detail.event_kind === "documents_changed" ? "文档变化" : detail.event_kind)}
              {detail.origin.parent_run_id ? " · 来自上一次维护" : ""} · 规则第 {detail.rule_version} 版</p>
            <ol>{detail.steps.map((step, i) => <li key={`${step.action}:${i}`}>
              {actions[step.action as keyof typeof actions] ?? (step.action === "assessment" ? "复用当前判断" : "维护结果")}
              {" · "}{step.code ? codes[step.code] ?? step.code : stateLabel[step.state] ?? step.state}
              {step.assessment_id && <button type="button" onClick={() => setAssessmentId(step.assessment_id!)}>查看判断</button>}
            </li>)}</ol>
            {detail.change_set_id && onOpenChangeSet && <button type="button" onClick={() => onOpenChangeSet(detail.change_set_id!)}>
              查看变更与恢复
            </button>}
            {(detail.state === "queued" || detail.state === "running") && <button type="button" onClick={() => {
              void api(`/api/v1/jobs/${detail.job_id}/cancel`, mutation("POST", {})).then(() => setRefresh((n) => n + 1))
                .catch((error: Error) => setFailure(error.message));
            }}>取消运行</button>}
          </article>}
        </section>
      </div>}
    </div>
    <dialog ref={dialog} className="maintenance-dialog" aria-label="维护规则"
      onCancel={(event) => { event.preventDefault(); setEditor(undefined); }}>
      {writable && editor && <RuleEditor key={editor === "new" ? "new" : "rule_id" in editor ? editor.rule_id : issueId(editor)}
        previous={editor !== "new" && "rule_id" in editor ? editor : undefined}
        seed={editor !== "new" && "gap_key" in editor ? editor : undefined} prefix={prefix} scope={exact} issues={issues}
        issueNavigation={<>
          {issuePage.busy && <p role="status">正在读取图谱问题…</p>}
          {issuePage.error && <p role="alert">{issuePage.error} <button type="button"
            onClick={() => setRefresh((n) => n + 1)}>重试读取问题</button></p>}
          <MaintenancePager {...issuePage} />
        </>}
        onCancel={() => setEditor(undefined)} onSaved={() => setRefresh((n) => n + 1)} />}
    </dialog>
  </section>;
}

function issueId({ graph_release_id, graph_key, gap_key }: Issue) {
  return JSON.stringify([graph_release_id, graph_key, gap_key]);
}

function actionRequirement(form: RuleFields) {
  const chosen = form.actions;
  if (chosen.includes("reevaluate") && !chosen.includes("collect_evidence")) return "重新评估需要收集证据。";
  if (chosen.includes("apply_changes") && !chosen.includes("prepare_document_changes")) return "应用变更需要先准备文档变更。";
  if (chosen.includes("acknowledge_handled_references") && !chosen.includes("prepare_document_changes")) return "确认本次处理的引用需要先准备文档变更。";
  if (chosen.includes("save_snapshot") && !chosen.includes("apply_changes")) return "保存知识版本需要先应用变更。";
  return "";
}

type OptionPage<T> = { items: T[]; next_cursor?: string | null };

function useRuleOptions<T>(load: (cursor: string | null, signal: AbortSignal) => Promise<OptionPage<T>>) {
  type Request = { load: typeof load; cursor: string | null; previous: T[] };
  const [request, setRequest] = useState<Request>();
  const [reply, setReply] = useState<OptionPage<T> & { load: typeof load; request?: Request; error?: string }>();
  const current = request?.load === load ? request : undefined;
  useEffect(() => {
    const controller = new AbortController();
    const previous = current?.previous ?? [];
    load(current?.cursor ?? null, controller.signal).then((page) => {
      if (!controller.signal.aborted) setReply({ ...page, items: previous.concat(page.items), load, request: current });
    }).catch((error: Error) => {
      if (controller.signal.aborted) return;
      const hidden = error instanceof ApiError && [401, 403, 404].includes(error.status);
      setReply({ load, request: current, items: hidden ? [] : previous, error: error.message });
    });
    return () => controller.abort();
  }, [load, current]);
  const active = reply?.load === load && reply.request === current ? reply : undefined;
  return {
    items: active?.items ?? current?.previous ?? [], error: active?.error, busy: !active, more: active?.next_cursor,
    next: () => { if (active?.next_cursor) setRequest({ load, cursor: active.next_cursor, previous: active.items }); },
    retry: () => setRequest({ load, cursor: null, previous: [] }),
  };
}

function RuleEditor({ previous, seed, prefix, scope, issues, issueNavigation, onCancel, onSaved }: {
  seed?: Issue; previous?: Rule; prefix: string; scope: KnowledgeScope; issues: Issue[]; issueNavigation: ReactNode; onCancel: () => void; onSaved: () => void;
}) {
  const [form, setForm] = useState<RuleFields>(() => {
    if (previous) return previous;
    const draft = initial();
    if (seed) {
      const { graph_key, gap_key, graph_release_id } = seed;
      draft.scope = { ...draft.scope, graph_key, gap_key, graph_release_id };
      draft.name = [seed.question, graph_key].join(" · ").slice(0, 160);
    }
    return draft;
  });
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const mounted = useRef(false);
  const saving = useRef(false);
  const [keyword, setKeyword] = useState("");
  const [search, setSearch] = useState({ query: "" });
  const viewPage = useRuleOptions(useCallback((cursor: string | null, signal: AbortSignal) => {
    const params = scopeParams(scope);
    if (cursor) params.set("cursor", cursor);
    return api<OptionPage<ViewOption>>(`${prefix}/views?${params}`, { signal });
  }, [prefix, scope]));
  const views = viewPage.items.filter((view) => view.definition.scope.mode === "dynamic");
  const docPage = useRuleOptions(useCallback((cursor: string | null, signal: AbortSignal) =>
    api<OptionPage<DocOption>>(`${prefix}/query`, {
      method: "POST", signal,
      body: JSON.stringify({ ...scope, definition: { query: search.query, columns: ["title"] }, limit: 60, cursor }),
    }), [prefix, scope, search]));
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const selectedIssue = issues.find((issue) => issue.gap_key === form.scope.gap_key && issue.graph_key === form.scope.graph_key
    && (!form.scope.graph_release_id || issue.graph_release_id === form.scope.graph_release_id));
  const boundView = views.find((view) => view.view_id === form.scope.view_id);
  const viewIsCurrent = boundView && boundView.row_version === form.scope.view_row_version;
  const viewConflict = boundView && !viewIsCurrent ? "维护视图已更新，请选择当前版本或工作草稿。" : "";
  const actionError = actionRequirement(form);
  async function save() {
    if (saving.current || actionError || viewConflict) return;
    saving.current = true;
    setBusy(true);
    setFailure("");
    try {
      const values = { ...form } as Partial<Rule>;
      delete values.updated_at;
      await api(`${prefix}/maintenance-rules`, mutation("PUT", values));
      onSaved();
      if (mounted.current) onCancel();
    } catch (error) { if (mounted.current) setFailure((error as Error).message); }
    finally { saving.current = false; if (mounted.current) setBusy(false); }
  }
  const toggleAction = (key: keyof typeof actions, checked: boolean) =>
    setForm({ ...form, actions: checked ? [...form.actions, key] : form.actions.filter((action) => action !== key) });
  return <form onSubmit={(event) => { event.preventDefault(); void save(); }} className="maintenance-rule-editor">
    <header><h3>{previous ? "编辑规则" : "新增规则"}</h3><button type="button" onClick={onCancel}>关闭</button></header>
    <fieldset className="maintenance-rule-fields" disabled={busy} aria-label="规则设置">
      <label>规则名称<input name="rule-name" required value={form.name} maxLength={160} onChange={(e) => setForm({ ...form, name: e.target.value })} /></label>
      <label><input type="checkbox" checked={form.enabled} onChange={(e) => setForm({ ...form, enabled: e.target.checked })} />启用规则</label>
      <label>触发事件<select value={form.trigger} onChange={(e) => setForm({ ...form, trigger: e.target.value as RuleFields["trigger"] })}>
        {Object.entries(triggers).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      <label>维护视图<select value={viewIsCurrent ? boundView.view_id : form.scope.view_id ? "configured" : ""} onChange={(e) => {
        const view = views.find((item) => item.view_id === e.target.value);
        setForm({ ...form, scope: { ...form.scope, view_id: view?.view_id, view_row_version: view?.row_version } });
      }}><option value="">当前工作草稿</option>
        {form.scope.view_id && !viewIsCurrent && <option value="configured" disabled>已绑定的视图 · 第 {form.scope.view_row_version} 版</option>}
        {views.map((view) => <option key={view.view_id} value={view.view_id}>{view.name} · 第 {view.row_version} 版</option>)}
      </select></label>
      {viewConflict && <p role="status">{viewConflict}</p>}
      {viewPage.busy && <p role="status">正在读取维护视图…</p>}
      {viewPage.error && <p role="alert" className="knowledge-error">{viewPage.error} <button type="button" onClick={viewPage.retry}>重试维护视图</button></p>}
      {viewPage.more && <button type="button" onClick={viewPage.next}>更多维护视图</button>}
      <label>图谱问题<select value={selectedIssue ? issueId(selectedIssue) : form.scope.gap_key ? "configured" : ""} onChange={(e) => {
        const issue = issues.find((row) => issueId(row) === e.target.value);
        setForm({ ...form, scope: { ...form.scope, graph_release_id: issue?.graph_release_id, graph_key: issue?.graph_key, gap_key: issue?.gap_key } });
      }}><option value="">当前范围内的问题</option>
        {!selectedIssue && form.scope.gap_key && <option value="configured" disabled>规则已绑定的问题</option>}
        {issues.map((issue) => <option key={issueId(issue)} value={issueId(issue)}>{issue.question} · {issue.graph_key} / {issue.gap_key}</option>)}
      </select></label>
      {selectedIssue && <div className="maintenance-selection">
        <strong>{selectedIssue.question}</strong>
        <p>{selectedIssue.missing_evidence}</p>
        <small>图谱 {selectedIssue.graph_key} · 问题 {selectedIssue.gap_key} · 保存版 {selectedIssue.graph_release_id}</small>
      </div>}
      {issueNavigation}
      <details><summary>目标文档（已选 {form.scope.target_document_ids.length} 份）</summary>
        <div className="maintenance-actions">
          <input aria-label="查找目标文档" value={keyword} onChange={(e) => setKeyword(e.target.value)}
            onKeyDown={(event) => {
              if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
              event.preventDefault();
              setSearch({ query: keyword.trim() });
            }} />
          <button type="button" onClick={() => setSearch({ query: keyword.trim() })}>查找</button>
        </div>
        {docPage.busy && <p role="status">正在查找目标文档…</p>}
        {docPage.error && <p role="alert" className="knowledge-error">{docPage.error} <button type="button" onClick={docPage.retry}>重试目标查询</button></p>}
        {!docPage.busy && !docPage.error && !docPage.items.length && <p>没有符合条件的目标文档。</p>}
        {form.scope.target_document_ids.length >= 20 && <p role="status">最多可选 20 份目标文档。</p>}
        {docPage.items.map((doc) => <label key={doc.document_id}>
          <input type="checkbox" checked={form.scope.target_document_ids.includes(doc.document_id)}
            disabled={form.scope.target_document_ids.length >= 20 && !form.scope.target_document_ids.includes(doc.document_id)} onChange={(e) => {
            const target_document_ids = e.target.checked
              ? [...form.scope.target_document_ids, doc.document_id]
              : form.scope.target_document_ids.filter((id) => id !== doc.document_id);
            if (target_document_ids.length <= 20) setForm({ ...form, scope: { ...form.scope, target_document_ids } });
          }} />{doc.title}<small>{doc.path}</small>
        </label>)}
        {docPage.more && <button type="button" onClick={docPage.next}>更多目标文档</button>}
        <button type="button" disabled={!form.scope.target_document_ids.length} onClick={() => setForm({ ...form, scope: { ...form.scope, target_document_ids: [] } })}>清除已选</button>
      </details>
      <label>运行方式<select value={form.mode} onChange={(e) => {
        const mode = e.target.value as RuleFields["mode"];
        setForm({ ...form, mode, actions: mode === "automatic" ? form.actions
          : form.actions.filter((item) => item !== "apply_changes" && item !== "save_snapshot") });
      }}><option value="plan_only">仅生成变更</option><option value="automatic">自动执行</option></select></label>
      <fieldset className="maintenance-steps"><legend>动作</legend>
        {Object.entries(actions).map(([key, label]) => <label key={key}><input type="checkbox"
          checked={form.actions.includes(key as keyof typeof actions)}
          disabled={form.mode === "plan_only" && (key === "apply_changes" || key === "save_snapshot")}
          onChange={(e) => toggleAction(key as keyof typeof actions, e.target.checked)} />{label}</label>)}
      </fieldset>
      {actionError && <p role="status">{actionError}</p>}
      <label><input type="checkbox" checked={form.conditions.assessment_origin.includes("external_agent")}
        onChange={(e) => setForm({ ...form, conditions: { ...form.conditions,
          assessment_origin: e.target.checked ? ["service_model", "external_agent"] : ["service_model"],
        } })} />可使用依据有效的外部代理判断</label>
      <div className="maintenance-limits">
        {([["max_documents", "文档上限", 1, 20], ["max_model_calls", "模型调用上限", 0, 8], ["max_rounds", "因果轮次", 1, 3]] as const)
          .map(([key, title, min, max]) => <label key={key}>{title}<input required type="number" min={min} max={max}
            value={form.limits[key]} onChange={(e) => setForm({ ...form, limits: { ...form.limits, [key]: Number(e.target.value) } })} /></label>)}
      </div>
      {failure && <p role="alert" className="knowledge-error">{failure}</p>}
      <button type="submit" disabled={busy || !form.name.trim() || !form.actions.length || Boolean(actionError || viewConflict)}>
        {busy ? "正在保存…" : "保存规则"}
      </button>
    </fieldset>
  </form>;
}

export default KnowledgeMaintenance;
