import { useEffect, useMemo, useRef, useState } from "react";
import { api, date, mutation } from "../../web/src/api";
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
type Assessment = {
  assessment_id: string; origin: "service_model" | "external_agent" | "manual" | "legacy";
  answerability: "answerable" | "insufficient" | "conflicting" | "unknown";
  validity: "current" | "stale" | "unavailable" | "unknown";
  quotes: { quote: string; item_id: string }[];
  evidence_refs: (Target & { source_scope: KnowledgeScope })[];
  reason: string; evaluator_version: string; created_at: string;
};
type Issue = { graph_release_id: string; graph_key: string; gap_key: string; question: string; missing_evidence: string; assessment?: Assessment };
type Run = {
  run_id: string; job_id: string; rule_id: string; rule_version: number; event_kind: string; state: string;
  created_at: string; origin: { parent_run_id: string | null; root_event_id: string };
  steps: { action: string; state: string; code?: string | null; assessment_id?: string | null }[];
  assessment_ids: string[]; new_revision_ids: string[];
  change_set_id?: string | null; release_id?: string | null;
};
type RunPage = { items: Run[]; next_before?: string | null };
type ViewOption = { view_id: string; row_version: number; name: string; definition: { scope: { mode: string } } };
type DocOption = Target & { title: string; path: string };
const stateLabel: Record<string, string> = {
  queued: "排队中", running: "运行中", waiting_input: "等待依据", conflict: "冲突",
  completed: "完成", prepared: "变更已准备", failed: "失败", cancelled: "已取消", skipped: "已跳过",
};
const validity = { current: "依据有效", stale: "依据已变化", unavailable: "依据不可读取", unknown: "依据待核对" };
const origins = { service_model: "服务模型", external_agent: "外部代理", manual: "人工", legacy: "历史记录" };
const answers = { answerable: "资料可回答", insufficient: "资料不足", conflicting: "依据冲突", unknown: "待判断" };
const codes: Record<string, string> = {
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
  const [rules, setRules] = useState<Rule[]>([]);
  const [issues, setIssues] = useState<Issue[]>([]);
  const [runs, setRuns] = useState<RunPage>();
  const [assessmentId, setAssessmentId] = useState<string>();
  const [assessment, setAssessment] = useState<Assessment>();
  const [refresh, setRefresh] = useState(0);
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const [editor, setEditor] = useState<Rule | "new">();
  const [selectedRun, setSelectedRun] = useState<Run>();
  const [starting, setStarting] = useState(false);
  const startRequest = useRef<AbortController | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    setAssessmentId(undefined);
    setAssessment(undefined);
    setSelectedRun(undefined);
    setRules([]);
    setIssues([]);
    setRuns(undefined);
    setStarting(false);
    return () => {
      startRequest.current?.abort();
      startRequest.current = null;
    };
  }, [exact, prefix]);

  useEffect(() => {
    const controller = new AbortController();
    setFailure("");
    setBusy(true);
    Promise.all([
      api<Issue[]>(`${prefix}/maintenance-issues?${scopeParams(exact)}`, { signal: controller.signal }),
      writable ? api<Rule[]>(`${prefix}/maintenance-rules`, { signal: controller.signal }) : Promise.resolve([]),
      writable ? api<RunPage>(`${prefix}/maintenance-runs`, { signal: controller.signal }) : Promise.resolve({ items: [] }),
    ]).then(([found, saved, recent]) => {
      if (!controller.signal.aborted) { setIssues(found); setRules(saved); setRuns(recent); }
    })
      .catch((error: Error) => { if (!controller.signal.aborted) setFailure(error.message); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [prefix, exact, writable, refresh, selectionVersion]);

  const running = Boolean(runs?.items.some(({ state }) => state === "queued" || state === "running"));
  useEffect(() => {
    if (!running) return;
    const controller = new AbortController();
    let timer: number | undefined;
    async function poll() {
      try {
        const recent = await api<RunPage>(`${prefix}/maintenance-runs`, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setRuns(recent);
        if (recent.items.some(({ state }) => state === "queued" || state === "running"))
          timer = window.setTimeout(poll, 1400);
        else
          setRefresh((n) => n + 1);
      } catch (error) {
        if (!controller.signal.aborted) setFailure((error as Error).message);
      }
    }
    timer = window.setTimeout(poll, 1400);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [running, prefix, refresh]);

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
      setSelectedRun(run);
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
  const detail = runs?.items.find((run) => run.run_id === selectedRun?.run_id) ?? selectedRun;
  return <section className="knowledge-maintenance" aria-label="自动维护">
    <header><div><h2>自动维护</h2><p>{release_id ? "保存版" : "工作草稿"}</p></div>
      {writable && <button type="button" onClick={() => setEditor("new")}>新增规则</button>}
    </header>
    {failure && <p role="alert" className="knowledge-error">{failure} <button type="button" onClick={() => setRefresh((n) => n + 1)}>重试</button></p>}
    {busy && <p role="status">正在读取维护记录…</p>}
    <div className="maintenance-layout">
      {writable && <section aria-label="规则">
        <h3>规则</h3>
        {!rules.length && !busy && <p>还没有维护规则。</p>}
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
      </section>}
      <section aria-label="已记录问题">
        <h3>已记录问题</h3>
        {!issues.length && !busy && <p>当前范围没有可读的已记录问题。</p>}
        {issues.map((issue) => <article key={issueId(issue)}>
          <strong>{issue.question}</strong>
          <p>{issue.missing_evidence}</p>
          {issue.assessment && <button type="button" onClick={() => setAssessmentId(issue.assessment?.assessment_id)}>
            {answers[issue.assessment.answerability]}
            {issue.assessment.answerability === "answerable" && ["service_model", "external_agent"].includes(issue.assessment.origin) ? "（AI 判断）" : ""}
            {" · "}{validity[issue.assessment.validity]}
          </button>}
        </article>)}
        {assessmentId && assessment?.assessment_id !== assessmentId && !failure && <p role="status">正在读取判断依据…</p>}
        {assessment && assessment.assessment_id === assessmentId && <article aria-label="判断依据">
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
      </section>
      {writable && <section aria-label="执行记录">
        <h3>执行记录</h3>
        {!runs?.items.length && !busy && <p>还没有维护记录。</p>}
        {runs?.items.map((run) => <button type="button" key={run.run_id} className="maintenance-run"
          aria-pressed={detail?.run_id === run.run_id} onClick={() => setSelectedRun(run)}>
          {stateLabel[run.state] ?? run.state} · {rules.find((rule) => rule.rule_id === run.rule_id)?.name ?? "维护规则"} · {date(run.created_at)}
        </button>)}
        {runs?.next_before && <button type="button" onClick={() => {
          void api<RunPage>(`${prefix}/maintenance-runs?before=${runs.next_before}`).then((next) =>
            setRuns({ ...next, items: [...runs.items, ...next.items] })).catch((error: Error) => setFailure(error.message));
        }}>更早的记录</button>}
        {detail && <article aria-label="运行详情">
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
      </section>}
    </div>
    <dialog ref={dialog} className="maintenance-dialog" aria-label="维护规则" onClose={() => setEditor(undefined)}>
      {editor && <RuleEditor previous={editor === "new" ? undefined : editor} prefix={prefix} scope={exact} issues={issues}
        onCancel={() => setEditor(undefined)} onSaved={() => { setEditor(undefined); setRefresh((n) => n + 1); }} />}
    </dialog>
  </section>;
}

function issueId({ graph_release_id, graph_key, gap_key }: Issue) {
  return JSON.stringify([graph_release_id, graph_key, gap_key]);
}

function RuleEditor({ previous, prefix, scope, issues, onCancel, onSaved }: {
  previous?: Rule; prefix: string; scope: KnowledgeScope; issues: Issue[]; onCancel: () => void; onSaved: () => void;
}) {
  const [form, setForm] = useState<RuleFields>(() => previous ?? initial());
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const [views, setViews] = useState<ViewOption[]>([]);
  const [docs, setDocs] = useState<DocOption[]>([]);
  const [keyword, setKeyword] = useState("");
  const [appliedKeyword, setAppliedKeyword] = useState("");
  const selectedIssue = issues.find((issue) => issue.gap_key === form.scope.gap_key && issue.graph_key === form.scope.graph_key
    && (!form.scope.graph_release_id || issue.graph_release_id === form.scope.graph_release_id));
  useEffect(() => {
    const controller = new AbortController();
    api<{ items: ViewOption[] }>(`${prefix}/views?${scopeParams(scope)}`, { signal: controller.signal })
      .then((page) => setViews(page.items.filter((view) => view.definition.scope.mode === "dynamic")))
      .catch((error: Error) => { if (!controller.signal.aborted) setFailure(error.message); });
    return () => controller.abort();
  }, [prefix, scope]);
  useEffect(() => {
    const controller = new AbortController();
    api<{ items: DocOption[] }>(`${prefix}/query`, {
      method: "POST", signal: controller.signal,
      body: JSON.stringify({ ...scope, definition: { query: appliedKeyword, columns: ["title"] }, limit: 60 }),
    }).then((page) => setDocs(page.items)).catch((error: Error) => {
      if (!controller.signal.aborted) setFailure(error.message);
    });
    return () => controller.abort();
  }, [prefix, scope, appliedKeyword]);
  async function save() {
    setBusy(true);
    setFailure("");
    try {
      const values = { ...form } as Partial<Rule>;
      delete values.updated_at;
      await api(`${prefix}/maintenance-rules`, mutation("PUT", values));
      onSaved();
    } catch (error) { setFailure((error as Error).message); }
    finally { setBusy(false); }
  }
  const toggleAction = (key: keyof typeof actions, checked: boolean) =>
    setForm({ ...form, actions: checked ? [...form.actions, key] : form.actions.filter((action) => action !== key) });
  return <form onSubmit={(event) => { event.preventDefault(); void save(); }} className="maintenance-rule-editor">
    <header><h3>{previous ? "编辑规则" : "新增规则"}</h3><button type="button" onClick={onCancel}>关闭</button></header>
    <label>规则名称<input name="rule-name" required value={form.name} maxLength={160} onChange={(e) => setForm({ ...form, name: e.target.value })} /></label>
    <label><input type="checkbox" checked={form.enabled} onChange={(e) => setForm({ ...form, enabled: e.target.checked })} />启用规则</label>
    <label>触发事件<select value={form.trigger} onChange={(e) => setForm({ ...form, trigger: e.target.value as RuleFields["trigger"] })}>
      {Object.entries(triggers).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
    <label>维护视图<select value={form.scope.view_id ?? ""} onChange={(e) => {
      const view = views.find((item) => item.view_id === e.target.value);
      setForm({ ...form, scope: { ...form.scope, view_id: view?.view_id, view_row_version: view?.row_version } });
    }}><option value="">当前工作草稿</option>{views.map((view) => <option key={view.view_id} value={view.view_id}>{view.name}</option>)}</select></label>
    <label>图谱问题<select value={selectedIssue ? issueId(selectedIssue) : form.scope.gap_key ? "configured" : ""} onChange={(e) => {
      const issue = issues.find((row) => issueId(row) === e.target.value);
      setForm({ ...form, scope: { ...form.scope, graph_release_id: issue?.graph_release_id, graph_key: issue?.graph_key, gap_key: issue?.gap_key } });
    }}><option value="">当前范围内的问题</option>
      {!selectedIssue && form.scope.gap_key && <option value="configured" disabled>规则已绑定的问题</option>}
      {issues.map((issue) => <option key={issueId(issue)} value={issueId(issue)}>{issue.question}</option>)}
    </select></label>
    <details><summary>目标文档（已选 {form.scope.target_document_ids.length} 份）</summary>
      <div className="maintenance-actions">
        <input aria-label="查找目标文档" value={keyword} onChange={(e) => setKeyword(e.target.value)} />
        <button type="button" onClick={() => setAppliedKeyword(keyword)}>查找</button>
      </div>
      {docs.map((doc) => <label key={doc.document_id}>
        <input type="checkbox" checked={form.scope.target_document_ids.includes(doc.document_id)} onChange={(e) => {
          const target_document_ids = e.target.checked
            ? [...form.scope.target_document_ids, doc.document_id]
            : form.scope.target_document_ids.filter((id) => id !== doc.document_id);
          if (target_document_ids.length <= 20) setForm({ ...form, scope: { ...form.scope, target_document_ids } });
        }} />{doc.title}<small>{doc.path}</small>
      </label>)}
      <button type="button" onClick={() => setForm({ ...form, scope: { ...form.scope, target_document_ids: [] } })}>清除已选</button>
    </details>
    <label>运行方式<select value={form.mode} onChange={(e) => {
      const mode = e.target.value as RuleFields["mode"];
      setForm({ ...form, mode, actions: mode === "automatic" ? form.actions
        : form.actions.filter((item) => item !== "apply_changes" && item !== "save_snapshot") });
    }}><option value="plan_only">仅生成变更</option><option value="automatic">自动执行</option></select></label>
    <fieldset><legend>动作</legend>
      {Object.entries(actions).map(([key, label]) => <label key={key}><input type="checkbox"
        checked={form.actions.includes(key as keyof typeof actions)}
        disabled={form.mode === "plan_only" && (key === "apply_changes" || key === "save_snapshot")}
        onChange={(e) => toggleAction(key as keyof typeof actions, e.target.checked)} />{label}</label>)}
    </fieldset>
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
    <button type="submit" disabled={busy || !form.name.trim() || !form.actions.length}>保存规则</button>
  </form>;
}

export default KnowledgeMaintenance;
