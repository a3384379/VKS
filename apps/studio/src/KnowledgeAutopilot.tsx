import { EvidenceExcerpt } from "./SourceExcerpt";
import { useEffect, useRef, useState } from "react";
import type { ComponentProps } from "react";
import { ArrowUpRight, Check, ChevronDown, CircleAlert, Clock3, LoaderCircle, ScanSearch, Sparkles } from "lucide-react";
import { api, ApiError, date, mutation } from "../../web/src/api";
import { knowledgePath } from "./knowledgePropertiesModel";
import { KnowledgeMaintenance, reviewMessages } from "./KnowledgeMaintenance";
import type { Assessment, Issue, Run } from "./KnowledgeMaintenance";
import "./knowledge-autopilot.css";

type Props = ComponentProps<typeof KnowledgeMaintenance>;
type TaskRun = Run & { task?: {
  id: string; started: string; trigger: string; count: number; totals: Record<string, number>; attention: boolean;
} | null };
type Status = { enabled: boolean; version: number; selection_version: number; model_ready: boolean; recent: TaskRun[]; next_before?: string | null };
const issuePageSize = 20;
const labels: Record<string, string> = {
  queued: "等待检查", running: "正在核对依据", prepared: "已准备更新", completed: "检查完成",
  waiting_input: "本轮未写入", failed: "检查未完成", conflict: "发现冲突", skipped: "已跳过", cancelled: "已取消",
};
const causes: Record<string, string> = {
  ...reviewMessages,
  GRAPH_SOURCE_PENDING: "当前原文不足以核实图谱依据，已保留原判断并继续检查其他问题",
  EXPLANATION_REUSED: "其他任务已保存当前关联的讲解，已直接沿用",
  MODEL_BACKOFF: "模型暂时繁忙，已安排延迟重试。",
  VKS_TARGET_UNAVAILABLE: "当前版本无法核对部分图谱问题或依据，已跳过这些目标",
  VKS_FORBIDDEN: "当前权限或模型设置不允许处理该项，已保留原关联",
  NO_DOCUMENT_EVIDENCE: "空白章节暂未找到可用于补写的其他文档",
  SCOPE_MISMATCH: "必需来源不适用于当前入口，已保留原关联，资料更新后自动复查",
  MISSING_EVIDENCE: "当前业务依据不足，已保留原关联",
  CITATION_MISMATCH: "原引用顺序或数量不一致，已保留原关联",
  SUPPLEMENT_INVALID: "附加的原型证据无法核实，已保留原关联",
  SOURCE_UNSELECTED: "当前版本未选中原依据，已保留原关联",
  SOURCE_UNAVAILABLE: "当前可用资料无法覆盖全部原引用，已保留原关联",
  SOURCE_CHANGED: "原依据已变化，已保留原关联",
  SOURCE_REMOVED: "原依据已移除，已保留原关联",
  SOURCE_INVALID: "原依据缺少可核验的正文，已保留原关联",
  NAVIGATION_UNRESOLVED: "索引未指向唯一且可核实的正文，已保留原关联",
  BINDING_LOCKED: "关联已锁定，已保留原稿",
  UNVERIFIED_RULE: "原稿中的条件、例外或计算规则尚未逐项核实，已保留原稿",
  SOURCE_CONFLICT: "正文与所引原文不一致或来源相互冲突，已保留原关联，资料更新后自动复查",
  SOURCE_ORDER: "正文编号和来源顺序不一致，已保留原关联",
  MISSING_CITATIONS: "未能补齐必要引用，已保留原关联",
  LOW_CONFIDENCE: "已找到相关章节，但模型置信度不足，未保存",
  BINDING_NOT_CONFIRMED: "候选依据未通过关联校验，已保留原关联",
  EXPLANATION_NOT_SAVED: "讲解未通过保存条件，已保留原内容",
  VKS_DUPLICATE_MATERIAL: "已有相同核对资料，未重复导入或重新启用",
  NO_DIRECT_ANSWER: "未找到可直接采用的答案，已保留原内容",
  IDENTICAL_DOCUMENTS: "发现正文完全相同的文档，已保留各自的引用与版本",
  VKS_EVIDENCE_STALE: "当前资料无法完整核对原引用，已保留旧稿。开启自动维护后，资料更新时会重新检查。",
  VKS_LECTURE_EVIDENCE_GAP: "讲解缺少可核对的直接依据，已保留原稿",
  VKS_INVALID_EVIDENCE: "引文无法与当前资料逐字对应，已保留原文",
  MODEL_CALL_LIMIT_OR_INTERRUPTED: "本轮已达调用上限或上一次请求被中断",
  MODEL_REPLY_INVALID: "部分模型回复未通过核验，相关内容保持原样",
  NO_VISIBLE_GRAPH_ISSUE: "当前没有可核对的图谱问题",
  VKS_MODEL_NOT_CONFIGURED: "请在项目 AI 设置中启用模型",
  NO_EXPORTABLE_EVIDENCE: "资料不在模型可读取的范围内",
  EVIDENCE_CONFLICT: "资料之间存在冲突，已保留原文",
  NO_APPLICABLE_CURRENT_ASSESSMENT: "本批判断未匹配到可直接更新的正文",
  VKS_CHANGESET_STALE: "原文已变化，需要重新核对",
};
const cleanupReasons = {
  renamed: "AI 核对了新旧章节，功能已在原页面改名",
  moved: "AI 核对了新旧章节，功能已迁移到其他页面",
  merged: "AI 核对了新旧章节，多个旧功能已合并到同一入口",
  removed: "新版已移除入口和原章节",
  covered: "原入口和章节已移除，同名控件另有有效关联",
  shared: "仍有其他关联使用该业务点或入口",
  uncertain: "无法确认入口已移除，可能改名或迁移",
  retained: "仍有可用依据或引用需要核对",
};
function outcome(run: Run) {
  const retired = completed(run, "retire_binding");
  if (retired) return (run.restored_release_id ? "已撤回归档 · " : "已归档 ") + retired + " 个失效入口";
  if (run.steps.some(s => s.action === "review_binding")) return "旧入口已保留，待核对";
  const repaired = completed(run, "repair_graph_effect");
  if (repaired && run.state === "completed" && !run.changes?.length && !run.new_revision_ids.length) return "已修复 " + repaired + " 条图谱数据变化";
  if (run.changes?.length) return "已维护 " + run.changes.length + " 处业务依据";
  const refreshed = completed(run, "refresh_citation");
  if (refreshed) return "已复核并更新 " + refreshed + " 条过期引用";
  const inspected = completed(run, "inspect_prototype");
  if (inspected) return "已补充 " + inspected + " 处原型界面依据";
  const supplements = completed(run, "supplement_binding");
  if (supplements) return "已关联 " + supplements + " 条现有原型依据";
  const updates = [];
  if (run.new_revision_ids.length) updates.push("已更新 " + run.new_revision_ids.length + " 项内容");
  if (completed(run, "refresh_binding")) updates.push("已更新原型关联");
  if (completed(run, "save_explanation")) updates.push("已补充原型讲解");
  if (updates.length) return updates.join(" · ");
  if (rejected(run)) return rejected(run) + " 项未通过核验";
  if (run.state === "completed") return run.change_set_id ? "已准备更新" : "检查完成 · 无内容变更";
  return labels[run.state];
}
function completed(run: Run, action: string) {
  return run.steps.filter(s => s.action === action && s.state === "completed" &&
    (!["assessment", "reevaluate"].includes(action) || (s.assessment_id && run.assessment_ids.includes(s.assessment_id)))).length;
}
function summary(run: Run) {
  const parts = [];
  const added = completed(run, "supplement_binding");
  if (added) parts.push("新增 " + added + " 条依据，保留有效关联");
  const repaired = completed(run, "repair_graph_effect");
  if (repaired) parts.push("图谱已清理 " + repaired + " 项");
  const statements = completed(run, "review_statement");
  if (statements) parts.push("比对 " + statements + " 组业务规则");
  const questions = completed(run, "document_question");
  if (questions) parts.push(questions + " 个文档问题");
  const reused = completed(run, "assessment");
  const assessed = completed(run, "reevaluate");
  if (assessed) parts.push("新核对 " + assessed + " 项图谱问题");
  if (reused) parts.push("沿用 " + reused + " 项已有判断");
  if (!assessed && !reused && run.assessment_ids.length) parts.push(run.assessment_ids.length + " 项图谱判断");
  if (run.release_id) parts.push("已保存版本");
  return parts.length ? " · " + parts.join(" · ") : "";
}
const busy = (run: Run) => ["queued", "running"].includes(run.state);
const rejected = (run: Run) => run.steps.filter(s => ["MODEL_REPLY_INVALID", "VKS_INVALID_EVIDENCE", "SOURCE_CONFLICT", "SOURCE_ORDER", "MISSING_CITATIONS"].includes(s.code ?? "")).length;
const attention = (run: Run) => run.steps.some(s => s.code === "IDENTICAL_DOCUMENTS" || s.state === "conflict" || s.state === "waiting_input") || ["conflict", "failed", "waiting_input"].includes(run.state);

const triggerName = (kind: string) => kind === "manual" ? "主动检查" : kind === "ai_continue" ? "继续检查" : "资料变化";

type StatementItem = { quote: string; source: Assessment["evidence_refs"][number] };
function StatementConflict({ root, pack, open }: {
  root: string; pack: string; open?: Props["onOpenSource"];
}) {
  const [items, setItems] = useState<StatementItem[]>();
  useEffect(() => {
    const controller = new AbortController();
    api<{items: StatementItem[]}>(root + "/evidence-packs/" + encodeURIComponent(pack), {signal: controller.signal})
      .then(page => { if (!controller.signal.aborted) setItems(page.items); })
      .catch(() => { if (!controller.signal.aborted) setItems([]); });
    return () => controller.abort();
  }, [root, pack]);
  return <article>
    <strong>存在冲突的业务规则 · 本次比对原文</strong>
    {!items ? <p>正在核对来源…</p> : !items.length ? <p>资料版本或访问范围可能已变化，暂时无法读取原文。</p>
      : items.map(({quote, source}) => <div key={source.section_revision_id}>
        <EvidenceExcerpt text={quote} source={source} scope={source.source_scope}/>
        {open && <button onClick={() => open(source, source.source_scope)}>查看原文</button>}
      </div>)}
  </article>;
}

function Activity({run, select}: {run: Run; select: (row: Run) => void}) {
  return <button className="watch-row" onClick={() => select(run)}>
    {attention(run) ? <CircleAlert size={18} color="#b36923"/> : busy(run) ? <Clock3 size={18}/> : <Check size={18} color="#167563"/>}
    <span><strong>{outcome(run)}</strong>
      <p>{triggerName(run.event_kind)}{summary(run)}</p>
      {(run.prototype_title || run.changed_title) && <p>{run.prototype_title || run.changed_title}</p>}</span>
    <small>{date(run.created_at)}</small><ArrowUpRight size={16}/>
  </button>;
}

function MaintenancePace({totals}: {totals: Record<string, number>}) {
  const {open_bindings: links, open_lectures: lectures, seconds_per_item: seconds, wait_seconds: wait} = totals;
  const work = 2 * links + lectures;
  if (!work && !wait) return null;
  return <span className="watch-pace">
    {work > 0 && <span>待修复关联 {links} 条 · 已关联待讲解 {lectures} 条</span>}
    {work > 0 && seconds > 0 && <span title="按含排队时间的平均速度估算，每条待修复关联还需生成讲解，实际进度以复核为准">
      平均 {seconds} 秒/项 · 关联和讲解预计还需 {Math.ceil(work * seconds / 60)} 分钟
    </span>}
    {wait > 0 && <span>{totals.waiting_foreground ? "等待前台处理" : "模型暂时繁忙"}，约 {wait} 秒后重试</span>}
  </span>;
}

function TaskRow({run, endpoint, select}: {run: TaskRun; endpoint: string; select: (row: Run) => void}) {
  const task = run.task;
  const [open, expand] = useState(false);
  const [pages, move] = useState<string[]>([]);
  const [result, load] = useState<Status>();
  const [error, fail] = useState("");
  const [tick, retry] = useState(0);
  const cursor = pages.at(-1);
  const revision = cursor ? "" : run.run_id + run.state;
  useEffect(() => {
    if (!open || !task) return;
    const c = new AbortController();
    fail("");
    api<Status>(endpoint + "&compact=true&task_id=" + encodeURIComponent(task.id)
      + (cursor ? "&before=" + encodeURIComponent(cursor) : ""), {signal: c.signal})
      .then(data => { if (!c.signal.aborted) load(data); })
      .catch(e => { if (!c.signal.aborted) fail(e.message); });
    return () => c.abort();
  }, [open, task?.id, endpoint, cursor, revision, tick]);
  if (!task || task.count === 1 && !busy(run) && !task.totals.checked_bindings
      && task.totals.references_checked == null && !task.totals.pending_graph_sources && !task.totals.pending_snapshot && !task.totals.prototype_checked) return <Activity run={run} select={select}/>;
  const warning = task.attention || attention(run);
  const counts = [["refresh_citation","更新引用"], ["refresh_pointer","更新章节指引"], ["inspect_prototype","核对界面"], ["supplement_binding","补充依据"],
    ["refresh_binding","修复关联"], ["save_explanation","生成讲解"], ["repair_graph_effect","修复图谱"], ["retire_binding","归档入口"],
    ["apply_changes","更新文档"], ["save_snapshot","保存版本"]]
    .filter(([key]) => task.totals[key]).map(([key, label]) => label + " " + task.totals[key]);
  const { checked_bindings, remaining_bindings, remaining_citations, remaining_lectures } = task.totals;
  const { missing_lectures, pending_lectures, evidence_gap_lectures } = task.totals;
  const pending = [
    remaining_bindings && `关联 ${remaining_bindings} 条`,
    remaining_citations && `章节依据 ${remaining_citations} 条`,
    missing_lectures == null && remaining_lectures && `讲解 ${remaining_lectures} 条`,
    missing_lectures && `讲解缺失 ${missing_lectures} 条`,
    pending_lectures && `讲解待校验 ${pending_lectures} 条`,
    evidence_gap_lectures && `讲解缺证 ${evidence_gap_lectures} 条`,
  ].filter(Boolean).join("、");
  const {pending_graph_sources, pending_snapshot, prototype_checked, binding_tokens = 0,
    lecture_tokens = 0, unsaved_tokens = 0} = task.totals;
  const phases = Object.entries({
    prototype_ms: "原型", checkpoint_ms: "保存版本", discovery_ms: "查找问题", graph_ms: "图谱评估",
    document_ms: "文档", reference_ms: "文档引用", dispatch_ms: "批间等待",
  }).filter(([key]) => task.totals[key] > 0)
    .map(([key, label]) => label + " " + (task.totals[key] / 1000).toFixed(1) + " 秒");
  const total = task.totals.lectures;
  const done = task.totals.save_explanation || 0;
  const title = busy(run) ? (prototype_checked ? "正在核对图谱与文档" : "正在维护")
    : pending_snapshot ? "维护未完成，草稿尚未保存为版本"
    : run.state === "completed" ? (warning ? "检查结束，有待关注项" : "维护完成")
    : run.state === "waiting_input" && counts.length ? "部分完成，仍有待关注项" : labels[run.state];
  return <div className="watch-task">
    <button className="watch-row" aria-expanded={open} onClick={() => expand(!open)}>
      {busy(run) ? <LoaderCircle className="spinning" size={18}/> : warning ? <CircleAlert size={18} color="#b36923"/> : <Check size={18} color="#167563"/>}
      <span><strong>{title}<em>{task.count} 条动态</em></strong>
        <p>{triggerName(task.trigger)} · {counts.join(" · ") || outcome(run)}</p>
        {!busy(run) && checked_bindings > 0 && <small>已复核 {checked_bindings} 条关联 · {pending ? "待处理 " + pending : "关联、章节依据和讲解均有效"}</small>}
        {busy(run) && !!pending_snapshot && <small>已有草稿更新，待保存版本</small>}
        {task.totals.references_checked != null && <small>
          文档引用 · 已检查 {task.totals.references_checked.toLocaleString()} 条 · 已修复 {task.totals.references_fixed || 0} 条 · 未解析 {task.totals.references_pending || 0} 条 · 内容变化 {task.totals.references_changed || 0} 条
          {!!task.totals.reference_tokens && <> · {task.totals.reference_tokens.toLocaleString()} Token</>}
        </small>}
        {!!pending_graph_sources && <small>图谱有 {pending_graph_sources} 个问题待补依据，已保留原判断</small>}
        {binding_tokens + lecture_tokens > 0 && <small title="仅统计本任务中模型已返回用量的关联与讲解请求，包含重试">
          模型已报告用量 · 关联 {binding_tokens.toLocaleString()} · 讲解 {lecture_tokens.toLocaleString()} Token
          {unsaved_tokens > 0 && <> · 其中未写入 {unsaved_tokens.toLocaleString()} Token</>}
        </small>}
        {!!(task.totals.graph_tokens || task.totals.document_tokens) && <small>
          模型已报告用量 · 图谱 {(task.totals.graph_tokens || 0).toLocaleString()} · 文档 {(task.totals.document_tokens || 0).toLocaleString()} Token
        </small>}
        {!!phases.length && <small title="已记录的阶段累计耗时，包含各阶段内的模型等待">{phases.join(" · ")}</small>}
        {busy(run) && <MaintenancePace totals={task.totals}/>}
        {busy(run) && !prototype_checked && total > 0 && <span className="watch-progress">
          <progress aria-label="讲解生成进度" value={done} max={total}/>讲解 {done} / {total}
        </span>}
      </span>
      <small>{date(task.started)}</small><ChevronDown size={16}/>
    </button>
    {open && <div className="watch-activities">
      {error ? <p role="alert">{error} <button onClick={() => retry(tick + 1)}>重试</button></p>
        : !result ? <p role="status">正在读取维护动态…</p> : <>
          {result.recent.map(row => <Activity key={row.run_id} run={row} select={select}/>)}
          {(cursor || result.next_before) && <nav className="watch-pages" aria-label="任务动态分页">
            <button disabled={!cursor} onClick={() => { load(undefined); move(pages.slice(0,-1)); }}>较新动态</button>
            <span>第 {pages.length + 1} 页</span>
            <button disabled={!result.next_before} onClick={() => { if (result.next_before) { load(undefined); move([...pages,result.next_before]); } }}>较早动态</button>
          </nav>}
        </>}
    </div>}
  </div>;
}

export function KnowledgeAutopilot(props: Props) {
  const aid = props.scope.analysis_set_id;
  if (!props.editable || props.scope.release_id || !aid) return <KnowledgeMaintenance {...props} editable={false} />;
  return <Overview key={props.projectId + aid} {...props} analysis={aid} />;
}

function Overview({ projectId, analysis, onOpenChangeSet, onOpenSource, selectionVersion }: Props & {
  analysis: string;
}) {
  const root = knowledgePath(projectId);
  const [info, setInfo] = useState<Status>();
  const [tab, setTab] = useState("维护动态");
  const [issuePage, setIssuePage] = useState(0);
  const [detailError, setDetailError] = useState("");
  const [detailTick, retryDetail] = useState(0);
  const [issues, setIssues] = useState<Issue[]>();
  const [error, setError] = useState("");
  const [confirmRestore, setConfirmRestore] = useState(false);
  const [restoreError, setRestoreError] = useState("");
  const [saving, setSaving] = useState(false);
  const [tick, reload] = useState(0);
  const pending = useRef(false);
  const request = useRef<AbortController | null>(null);
  const [selected, select] = useState<Run>();
  const dialog = useRef<HTMLDialogElement>(null);
  const [loaded, setLoaded] = useState<{ ids: string; items: (Assessment | null)[] }>();
  const [search, setSearch] = useState("");
  const [pages, setPages] = useState<string[]>([]);
  const cursor = pages.at(-1);
  const [detail, setDetail] = useState<Run>();
  useEffect(() => {
    setPages([]);
    setInfo(undefined);
    select(undefined);
  }, [root, analysis]);
  useEffect(() => {
    setConfirmRestore(false);
    setRestoreError("");
    setDetail(undefined);
    setDetailError("");
    if (!selected) return;
    const c = new AbortController();
    api<Run>(root + "/maintenance-runs/" + selected.run_id, { signal: c.signal })
      .then(row => { if (!c.signal.aborted) setDetail(row); })
      .catch(e => { if (!c.signal.aborted) setDetailError(e.message); });
    return () => c.abort();
  }, [root, selected, detailTick]);
  const active = info?.recent.some(busy);
  useEffect(() => {
    const c = new AbortController();
    request.current = c;
    let timer = 0;
    let failures = 0;
    async function refresh() {
      try {
        const next = await api<Status>(root + "/autopilot?analysis_set_id=" + analysis + "&compact=true&grouped=true" + (cursor ? "&before=" + encodeURIComponent(cursor) : ""), { signal: c.signal });
        if (c.signal.aborted) return;
        failures = 0;
        setInfo(next);
        setError("");
        if (!cursor && (next.enabled || next.recent.some(busy)))
          timer = window.setTimeout(refresh, next.recent.some(busy) ? 4000 : 45000);
      } catch (e) {
        if (c.signal.aborted) return;
        setError((e as Error).message);
        const transient = e instanceof TypeError || (e instanceof ApiError && [502, 503, 504].includes(e.status));
        if (transient && failures < 3)
          timer = window.setTimeout(refresh, 2000 * 2 ** failures++);
      }
    }
    void refresh();
    return () => { c.abort(); clearTimeout(timer); };
  }, [root, analysis, selectionVersion, tick, cursor]);
  useEffect(() => {
    if (tab !== "知识缺口") return;
    const c = new AbortController();
    setIssues(undefined);
    async function load() {
      const rows = await api<Issue[]>(root + "/maintenance-issues?analysis_set_id=" + analysis +
        "&limit=" + (issuePageSize + 1) + "&offset=" + issuePage * issuePageSize, { signal: c.signal });
      if (!c.signal.aborted) setIssues(rows);
    }
    void load().catch((e: Error) => { if (!c.signal.aborted) setError(e.message); });
    return () => c.abort();
  }, [root, analysis, tab, active, tick, issuePage, info?.selection_version]);
  useEffect(() => { if (selected) dialog.current?.showModal(); }, [selected]);
  async function command(operation: "enable" | "pause" | "check" | "restore_cleanup") {
    if (!info || pending.current) return;
    pending.current = true;
    request.current?.abort();
    setSaving(true);
    setError("");
    try {
      const next = await api<Status>(root + "/autopilot?compact=true&grouped=true", mutation("POST", {
        ...(operation === "restore_cleanup" ? {run_id: selected?.run_id, expected_selection_version: info.selection_version} : {}),
        operation, analysis_set_id: analysis, expected_version: info.version,
      }));
      if (operation === "restore_cleanup") retryDetail(n => n + 1);
      setInfo(next);
      setPages([]);
      setTab("维护动态");
      reload(n => n + 1);
    } catch (e) {
      if (operation === "restore_cleanup") setRestoreError((e as Error).message);
      else setError((e as Error).message);
      reload(n => n + 1);
    }
    finally { pending.current = false; setSaving(false); }
  }
  const runs = info?.recent ?? [];
  const groups = new Map<string, Issue[]>();
  for (const item of issues?.slice(0, issuePageSize) ?? []) {
    if (![item.question, item.graph_key, item.missing_evidence].join(" ").toLowerCase().includes(search.trim().toLowerCase())) continue;
    const group = groups.get(item.question) ?? [];
    group.push(item);
    groups.set(item.question, group);
  }
  const shown = runs.filter(r => tab !== "需要关注" || attention(r) || r.task?.attention);
  const current = detail?.run_id === selected?.run_id ? detail : selected;
  const ids = detail?.assessment_ids.join(",");
  const results = loaded && loaded.ids === ids ? loaded.items : undefined;
  const findings = results?.filter((a): a is Assessment => !!a && a.validity === "current") ?? [];
  const supported = findings.filter(a => a.answerability === "answerable");
  useEffect(() => {
    setLoaded(undefined);
    if (!ids) return;
    const c = new AbortController();
    void Promise.all(ids.split(",").map(id =>
      api<Assessment>(root + "/assessments/" + id, { signal: c.signal }).catch(() => null)
    )).then(items => { if (!c.signal.aborted) setLoaded({ ids, items }); });
    return () => c.abort();
  }, [root, ids]);
  return <section aria-label="AI 知识维护" className="watch">
    <header><div><h1>AI 知识维护</h1><p>自动检查文档引用、匹配失效目标，更新关联和讲解。</p></div>
      {active && !info?.enabled ? <button className="watch-primary" disabled={saving}
        onClick={() => command("pause")}>停止本轮检查</button> :
      <button className="watch-primary" disabled={!info || saving || active} onClick={() => command("check")}>
        {active ? <LoaderCircle className="spinning" size={17}/> : <ScanSearch size={17}/>}{active ? "检查中" : "立即检查"}
      </button>}
    </header>
    {error && <div role="alert">{error} <button onClick={() => reload(n => n + 1)}>重新读取</button></div>}
    <div className="watch-summary">
      <div className="watch-spark"><Sparkles size={23}/></div>
      <div role="status"><strong>{!info ? (error ? "维护状态未知" : "读取维护状态…") : active ? "正在检查知识库" : info.enabled ? "已开启自动维护" : "自动维护已关闭"}</strong>
        <p>{!info ? (error ? "暂时无法确认当前工作草稿的维护状态。" : "正在连接当前工作草稿") : !info.model_ready ? "后台模型未就绪，请检查项目授权和凭据。仍可核对章节依据和已移除的入口。" :
          info.enabled ? "自动核对文档、更新失效的 AI 关联并补充原型讲解，保留人工修改。" : "立即检查会完成本轮维护。开启后，资料更新时也会自动检查。"}</p></div>
      <button role="switch" aria-label="自动维护" aria-checked={!!info?.enabled} disabled={!info || saving || (active && !info.enabled)}
        onClick={() => command(info?.enabled ? "pause" : "enable")}><span/></button>
      <footer><span><Clock3 size={14}/>{runs.length ? (cursor ? "本页首条 · " : "最近任务 · ") + date(runs[0].task?.started ?? runs[0].created_at) : info ? "尚无维护记录" : "维护记录未读取"}</span>
        <span>检查可自动写入草稿并保存版本 · 可在变更中撤回</span></footer>
    </div>
    <div className="watch-tabs">{["维护动态", "需要关注", "知识缺口"].map(name =>
      <button key={name} aria-pressed={name === tab} onClick={() => setTab(name)}>{name}</button>)}
    </div>
    {tab === "知识缺口" ? <>
      <input type="search" value={search} aria-label="搜索知识缺口" placeholder="搜索本页问题、图谱或证据" onChange={e => setSearch(e.target.value)}/>
      <p>{issues ? "本页 " + groups.size + " 组问题 · 各业务独立核对依据" : "正在读取图谱问题…"}</p>
      {Array.from(groups).map(([name, items]) => <details key={name}><summary>{name} <small>{items.length} 项</small></summary>
        {items.map(item => <article key={item.graph_key + item.gap_key}>
          <strong>{item.graph_key}</strong><p>{item.missing_evidence}</p>
          {item.assessment && <><p>{item.assessment.validity === "current" ? "当前判断" : "历史判断"} · {item.assessment.reason}</p>
            {item.assessment.evidence_refs.map((ref, i) => <button key={i} onClick={() => onOpenSource?.(ref, ref.source_scope)}>查看依据 {i + 1}</button>)}</>}
        </article>)}</details>)}
      {(issuePage > 0 || (issues?.length ?? 0) > issuePageSize) && <nav className="watch-pages" aria-label="知识缺口分页">
        <button disabled={!issuePage} onClick={() => setIssuePage(issuePage - 1)}>上一页</button>
        <span aria-live="polite">第 {issuePage + 1} 页</span>
        <button disabled={(issues?.length ?? 0) <= issuePageSize} onClick={() => setIssuePage(issuePage + 1)}>下一页</button>
      </nav>}
    </> : <div className="watch-feed">
      {!info && !error && <p role="status">正在读取维护记录…</p>}
      {info && !shown.length && <div className="watch-empty"><ScanSearch size={28}/>
        <strong>{tab === "需要关注" ? "本页没有待处理事项" : "从第一次检查开始"}</strong>
        <p>{tab === "需要关注" ? "依据不足、冲突和失败的任务会显示在这里。" : "可以先单次检查，也可以开启持续维护。两种方式都会在这里留下记录。"}</p></div>}
      {shown.map(run => <TaskRow key={run.task?.id ?? run.run_id} run={run} endpoint={root + "/autopilot?analysis_set_id=" + analysis}
        select={select} />)}
      {(cursor || info?.next_before) && <nav className="watch-pages" aria-label="维护记录分页">
        <button disabled={!cursor} onClick={() => { setInfo(undefined); setPages(p => p.slice(0, -1)); }}>上一页</button>
        <span aria-live="polite">第 {pages.length + 1} 页</span>
        <button disabled={!info?.next_before} onClick={() => {
          if (info?.next_before) { setInfo(undefined); setPages([...pages, info.next_before]); }
        }}>下一页</button>
      </nav>}
    </div>}
    <dialog ref={dialog} onClose={() => select(undefined)} aria-label="维护详情">{current && <>
      <header><strong>{outcome(current)}</strong><button onClick={() => dialog.current?.close()}>关闭</button></header>
      <p>{date(current.created_at)}{summary(current)}</p>
      {detailError ? <p role="alert">{detailError} <button onClick={() => retryDetail(n => n + 1)}>重试</button></p>
        : !detail && <p role="status">正在读取维护详情…</p>}
      {(current.prototype_title || current.changed_title) && <p>{current.prototype_title || current.changed_title}</p>}

      {findings.length > 0 && <p className="watch-counts">有依据 {supported.length} 项 · 依据不足 {findings.filter(a => a.answerability === "insufficient").length} 项</p>}
      {Array.from(new Set(current.steps.map(step => step.code).filter(Boolean))).map(code =>
        <p key={code}>{causes[code!] ?? "请在项目任务中查看详情（" + code + "）"}</p>)}
      {!!current.cleanup?.length && <section className="watch-cleanup" aria-label="入口核对">
        <h3>入口核对</h3>
        {current.cleanup.map((item, index) => <article key={index}>
          <div><b>{item.title}</b><span data-kept={!item.citations}>{!item.citations ? "已保留" : current.restored_release_id ? "已撤回" : "已归档"}</span></div>
          <small>{item.route} · {item.selector}</small>
          <p>{cleanupReasons[item.reason]}</p>
          {item.destination && <small>当前入口 · {item.destination}</small>}
          {!!item.citations && <small>失效引用 {item.citations} 条{item.supplements ? " · 界面核对关联 " + item.supplements + " 条" : ""}</small>}
        </article>)}
        {current.cleanup_release_id && (current.restored_release_id ? <p role="status">已恢复归档前的关联状态，旧页面仍保留在历史版本。</p>
          : <div className="watch-restore">
            <p>{confirmRestore ? "撤回将恢复本批旧关联和引用，并保存新版本。已移除的页面不会恢复。" : "仅归档草稿中的关系，保留原文和历史讲解。"}</p>
            {restoreError && <p role="alert">{restoreError}</p>}
            {confirmRestore && <button disabled={saving} onClick={() => setConfirmRestore(false)}>取消</button>}
            <button disabled={saving || active || !info} onClick={() => confirmRestore ? command("restore_cleanup") : setConfirmRestore(true)}>
              {confirmRestore ? "确认撤回" : "撤回本批归档"}</button>
          </div>)}
      </section>}
      {detail?.steps.map(step => step.action === "review_statement" && step.state === "conflict" && step.pack_id
        ? <StatementConflict key={step.pack_id} root={root} pack={step.pack_id}
            open={onOpenSource && ((target, scope) => { dialog.current?.close(); onOpenSource(target, scope); })}/>
        : null)}
      {current.changes?.map(change => <article className="watch-change" key={change.assessment_id}>
        <strong>{change.title} › {change.section}</strong>
        <small>变更前</small><p>{change.before || "本节尚无这组自动核对的依据"}</p>
        <small>变更后</small><p>{change.after}</p>
      </article>)}
      {ids && !results && <p role="status">正在读取判断依据…</p>}
      {results?.map((a, i) => a ? <article key={a.assessment_id}>
        <strong>{{ answerable: "有依据", insufficient: "依据不足", conflicting: "依据冲突", unknown: "待核对" }[a.answerability]}
          {a.validity !== "current" && " · 历史判断"}</strong>
        <small>{a.subject.graph_key}</small>
        <p>{a.reason}</p>
        {a.quotes.map(({quote, item_id}, j) => <div key={item_id + j}>
          {a.evidence_refs[j] ? <EvidenceExcerpt text={quote} source={a.evidence_refs[j]}
            scope={a.evidence_refs[j].source_scope}/> : <blockquote>{quote}</blockquote>}
          {a.evidence_refs[j] && onOpenSource && <button onClick={() => {
            dialog.current?.close();
            onOpenSource(a.evidence_refs[j], a.evidence_refs[j].source_scope);
          }}>查看原文</button>}</div>)}
      </article> : <p key={i}>本项判断暂时无法读取</p>)}
      {current.assessment_ids.length > 0 && <button onClick={() => { dialog.current?.close(); setTab("知识缺口"); }}>查看问题与依据</button>}
      {current.change_set_id && onOpenChangeSet && <button className="watch-primary" onClick={() => { dialog.current?.close(); onOpenChangeSet?.(current.change_set_id!); }}>查看变更与撤回</button>}
      {attention(current) && !current.cleanup?.length && <p>可补充项目资料后再次检查。任务详情可在顶部「项目任务」中查看。</p>}
    </>}</dialog>
  </section>;
}
