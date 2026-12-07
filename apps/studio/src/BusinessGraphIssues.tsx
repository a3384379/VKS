import { useEffect, useRef, useState } from "react";
import { api, mutation } from "../../web/src/api";
import BusinessGraphEvolution, { evolutionPath, type PickedGraphEvidence } from "./BusinessGraphEvolution";
import { ReferenceDialog } from "./ReferencePreview";

const states = { candidate: "待核实", confirmed: "已确认", remediating: "整改中", closed: "已复测关闭" };
const roles = { requirement: "适用要求", observation: "实际反证", verification: "复测证据" };
const scopeFields = { workflow: "业务流程", environment: "运行环境", configuration: "适用配置", applicable_version: "适用业务版本" };

type IssueState = keyof typeof states;
type Scope = Record<keyof typeof scopeFields, string>;
type EvidenceRole = keyof typeof roles;
type Evidence = PickedGraphEvidence & {
  scope: Scope;
  kind: EvidenceRole;
  outcome: "requirement_unmet" | "requirement_met" | null;
};
type Issue = {
  id: string;
  version: number;
  state: IssueState;
  title: string;
  scope: Scope;
  impact: string;
  assignee: string;
  verification_plan: string;
  evidence: Evidence[];
  reason: string;
};
type IssuePage = { items: Issue[]; next_cursor?: string };
type IssueHistory = { items: Issue[]; next_before?: number };

const nextState: Partial<Record<IssueState, IssueState>> = {
  candidate: "confirmed", confirmed: "remediating", remediating: "closed",
};

function IssueEvidenceList({ evidence }: { evidence: Evidence[] }) {
  return <ul className="graph-issue-evidence">
    {evidence.map((source) => <li key={`${source.passage.section_revision_id}:${source.passage.start}`}>
      <strong>{roles[source.kind]} · {source.document_label} · {source.section_label}</strong>
      <blockquote>{source.passage.quote}</blockquote>
    </li>)}
  </ul>;
}

function IssueEditor({ project, analysis, issue, onClose, onSaved }: {
  project: string;
  analysis: string;
  issue?: Issue;
  onClose: () => void;
  onSaved: (issue: Issue) => void;
}) {
  const [title, setTitle] = useState("");
  const [impact, setImpact] = useState("");
  const [assignee, setAssignee] = useState("");
  const [verification, setVerification] = useState("");
  const [scope, setScope] = useState<Scope>(issue?.scope || {
    workflow: "", environment: "", configuration: "", applicable_version: "",
  });
  const [source, setSource] = useState<PickedGraphEvidence>();
  const [chooseSource, setChooseSource] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const attempt = useRef<{ body: string; key: string } | undefined>(undefined);
  const request = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => request.current?.abort(), []);

  const target = issue && nextState[issue.state];
  const kind = !issue ? "requirement" : target === "confirmed" ? "observation" : target === "closed" ? "verification" : null;
  const valid = issue
    ? !!target && !!reason.trim() && (!kind || !!source)
    : [title, impact, assignee, verification, ...Object.values(scope)].every((item) => item.trim()) && !!source;

  async function submit() {
    if (!valid || busy) return;
    const evidence = source && kind ? [{
      release_id: source.release_id, passage: source.passage, kind, scope,
      outcome: kind === "observation" ? "requirement_unmet" : kind === "verification" ? "requirement_met" : null,
    }] : [];
    const payload = issue
      ? { expected_version: issue.version, state: target, reason: reason.trim(), evidence }
      : { title: title.trim(), scope, impact: impact.trim(), assignee: assignee.trim(), verification_plan: verification.trim(), evidence };
    const init = mutation(issue ? "PATCH" : "POST", payload);
    const headers = new Headers(init.headers);
    const body = JSON.stringify(payload);
    if (attempt.current?.body === body) headers.set("Idempotency-Key", attempt.current.key);
    attempt.current = { body, key: headers.get("Idempotency-Key")! };
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    try {
      const saved = await api<Issue>(evolutionPath(project) + "/issues" + (issue ? "/" + issue.id : ""), {
        ...init, headers, signal: controller.signal,
      });
      onSaved(saved);
    } catch (error) {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : "业务问题保存失败。");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <ReferenceDialog title={issue && target ? states[target] : "登记待核实业务问题"}
    className="graph-evolution" onClose={busy ? () => {} : onClose}>
    {chooseSource && <BusinessGraphEvolution project={project} analysis={analysis} onClose={() => setChooseSource(false)}
      onPickEvidence={(selected) => { setSource(selected); setChooseSource(false); }} />}
    <form className="graph-evolution-form" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
      {issue ? <>
        <h3>{issue.title}</h3>
        <label>{target === "confirmed" ? "确认依据" : target === "closed" ? "复测及关闭说明" : "整改说明"}
          <textarea maxLength={300} required value={reason} onChange={(event) => setReason(event.target.value)} />
        </label>
      </> : <>
        <label>问题名称<input required maxLength={200} value={title} onChange={(event) => setTitle(event.target.value)} /></label>
        <fieldset className="graph-issue-scope"><legend>业务范围</legend>
          {Object.entries(scopeFields).map(([id, name]) => {
            const field = id as keyof Scope;
            return <label key={field}>{name}<input required maxLength={300} value={scope[field]}
              onChange={(event) => setScope({ ...scope, [field]: event.target.value.trimStart() })}
              onBlur={() => setScope((current) => ({ ...current, [field]: current[field].trim() }))} /></label>;
          })}
        </fieldset>
        <label>影响<textarea required maxLength={2000} value={impact} onChange={(event) => setImpact(event.target.value)} /></label>
        <label>负责人<input required maxLength={300} value={assignee} onChange={(event) => setAssignee(event.target.value)} /></label>
        <label>复核方式<textarea required maxLength={2000} value={verification}
          onChange={(event) => setVerification(event.target.value)} /></label>
      </>}
      {kind && <section>
        <button type="button" disabled={busy} onClick={() => setChooseSource(true)}>选取{roles[kind]}</button>
        {source && <><p>{source.document_label} · {source.section_label}</p><blockquote>{source.passage.quote}</blockquote></>}
      </section>}
      {error && <p role="alert">{error}</p>}
      <div className="reference-actions"><button type="submit" className="primary" disabled={busy || !valid}>
        {busy ? "正在保存…" : issue && target ? `保存${states[target]}` : "登记候选"}
      </button></div>
    </form>
  </ReferenceDialog>;
}

export default function BusinessGraphIssues({ project, analysis, onClose }: {
  project: string;
  analysis?: string;
  onClose: () => void;
}) {
  const path = evolutionPath(project) + "/issues";
  const [state, setState] = useState<IssueState | "">("");
  const [after, setAfter] = useState("");
  const [page, setPage] = useState<IssuePage>();
  const [selected, setSelected] = useState<Issue>();
  const [history, setHistory] = useState<IssueHistory>();
  const [before, setBefore] = useState<number>();
  const [openHistory, setOpenHistory] = useState(false);
  const [editor, setEditor] = useState<"create" | "update">();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams();
    if (state) params.set("state", state);
    if (after) params.set("after", after);
    setError("");
    setPage(undefined);
    void api<IssuePage>(`${path}?${params}`, { signal: controller.signal }).then(setPage).catch((cause: unknown) => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "暂时无法读取业务问题。");
    });
    return () => controller.abort();
  }, [path, state, after, refresh]);

  const selectedId = selected?.id;
  useEffect(() => {
    if (!openHistory || !selectedId) return;
    const controller = new AbortController();
    setHistory(undefined);
    void api<IssueHistory>(`${path}/${selectedId}/history${before ? `?before=${before}` : ""}`,
      { signal: controller.signal }).then(setHistory).catch((cause: unknown) => {
      if (!controller.signal.aborted) {
        setSelected(undefined);
        setError(cause instanceof Error ? cause.message : "暂时无法读取历史。");
      }
    });
    return () => controller.abort();
  }, [openHistory, selectedId, path, before]);

  return <ReferenceDialog title="项目业务问题" className="graph-evolution" onClose={onClose}>
    {editor && analysis && <IssueEditor project={project} analysis={analysis}
      issue={editor === "update" ? selected : undefined} onClose={() => setEditor(undefined)}
      onSaved={(result) => {
        setSelected(result); setEditor(undefined); setAfter(""); setOpenHistory(false); setRefresh(refresh + 1);
      }} />}
    <div className="graph-evolution-scope">
      <label>业务问题状态<select value={state} onChange={(event) => {
        setState(event.target.value as IssueState | ""); setAfter(""); setSelected(undefined); setOpenHistory(false);
      }}>
        <option value="">全部状态</option>
        {Object.entries(states).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select></label>
      {analysis && <button className="primary" type="button" onClick={() => setEditor("create")}>登记业务问题</button>}
    </div>
    {error && <p role="alert">{error}</p>}
    <div className="graph-evolution-grid">
      <section className="graph-evolution-catalog" aria-label="业务问题列表">
        {!page && !error && <p role="status">正在读取业务问题…</p>}
        {page && !page.items.length && <p>当前范围没有可读取的业务问题。</p>}
        {page?.items.map((item) => <button type="button" key={item.id} aria-pressed={item.id === selected?.id}
          onClick={() => { setSelected(item); setOpenHistory(false); setBefore(undefined); }}>
          <strong>{item.title}</strong><span>{states[item.state]} · {item.scope.workflow}</span>
        </button>)}
        <div className="graph-evolution-pagination">
          {after && <button type="button" onClick={() => setAfter("")}>返回首页</button>}
          {page?.next_cursor && <button type="button" onClick={() => setAfter(page.next_cursor!)}>下一页</button>}
        </div>
      </section>
      {selected && <article className="graph-evolution-detail">
        <h3>{selected.title}</h3>
        <p>{states[selected.state]} · {selected.reason}</p>
        <dl className="graph-issue-scope">
          {Object.entries(scopeFields).map(([field, name]) => <div key={field}>
            <dt>{name}</dt><dd>{selected.scope[field as keyof Scope]}</dd>
          </div>)}
          <div><dt>影响</dt><dd>{selected.impact}</dd></div>
          <div><dt>负责人</dt><dd>{selected.assignee}</dd></div>
          <div><dt>复核方式</dt><dd>{selected.verification_plan}</dd></div>
        </dl>
        <IssueEvidenceList evidence={selected.evidence} />
        <div className="reference-actions">
          <button type="button" onClick={() => { setBefore(undefined); setOpenHistory(!openHistory); }}>
            {openHistory ? "收起记录" : "查看处理记录"}
          </button>
          {analysis && nextState[selected.state] && <button type="button" className="primary"
            onClick={() => setEditor("update")}>{selected.state === "candidate" ? "核实并确认" :
              selected.state === "confirmed" ? "登记整改" : "核对复测并关闭"}</button>}
        </div>
        {openHistory && <section>
          <h4>处理记录</h4>
          {!history && <p role="status">正在读取历史…</p>}
          {history?.items.map((item) => <details key={item.version}>
            <summary>{states[item.state]} · {item.reason}</summary>
            <IssueEvidenceList evidence={item.evidence} />
          </details>)}
          {history?.next_before && <button type="button" onClick={() => setBefore(history.next_before)}>更早记录</button>}
        </section>}
      </article>}
    </div>
  </ReferenceDialog>;
}
