import { useState } from "react";
import { Clipboard } from "lucide-react";
import { useGraphResource, type GraphGapItem, type GraphGapModule, type GraphGapOverview } from "./businessGraph";
import { buildBusinessGraphGapPrompt } from "./businessGraphGapPrompt";
import type { GraphAutoRun, GraphFindingSelection, GraphGapFindingBatch } from "./graphAutomatic";
import type { Route } from "./studioNavigation";

type Finding = GraphGapFindingBatch["findings"][number];
type GapRow = {
  key: string;
  title: string;
  detail: string;
  position: string;
  state: "已有依据" | "还缺资料" | "依据待核对";
  reason?: string;
  gap?: GraphGapItem;
  finding?: Finding;
};

const kindLabels: Record<string, string> = {
  rule: "规则", branch: "分支", effect: "数据变化", impact: "下游关系", evidence: "原文依据", scenario: "业务场景",
};

function gapRows(module: GraphGapModule, batch?: GraphGapFindingBatch): GapRow[] {
  const candidates = batch?.findings ?? [];
  const covered = new Set(candidates.flatMap((item) => item.gap_keys));
  const diagnosed: GapRow[] = candidates.map((item) => {
    const scenario = module.scenarios.find(({ key }) => key === item.scenario_key)?.label;
    const knownGap = module.gaps.find(({ key }) => item.gap_keys.includes(key));
    return {
      key: item.id,
      title: knownGap?.question || `补充${kindLabels[item.kind] || "图谱内容"}`,
      detail: item.summary,
      position: [scenario, item.step_label].filter(Boolean).join(" · "),
      state: item.review_reason ? "依据待核对" : "已有依据",
      reason: item.review_reason || undefined,
      finding: item,
    };
  });
  const unresolved: GapRow[] = module.gaps.filter((gap) => gap.status !== "已核实" && !covered.has(gap.key)).map((gap) => ({
    key: `gap-${gap.key}`,
    title: gap.question,
    detail: gap.missing_evidence,
    position: [...new Set(gap.locations.map(({ scenario_label }) => scenario_label)), gap.target_label].join(" · "),
    state: gap.assessment_state?.answerability === "conflicting" || gap.status === "待验证" ? "依据待核对" : "还缺资料",
    gap,
  }));
  if (!module.has_graph) unresolved.push({
    key: "missing-graph", title: "暂无可读图谱", detail: "补充菜单入口、主流程、关键分支和数据变化的依据。",
    position: "模块", state: "还缺资料",
  });
  return [...diagnosed, ...unresolved];
}

export function GraphGapFindingsPanel({ project, projectName, overview, run, busy, error, onGenerate, onSource }: {
  project: string;
  projectName: string;
  overview: GraphGapOverview;
  run: GraphAutoRun;
  busy: boolean;
  error?: string;
  onGenerate?: (items: GraphFindingSelection[]) => void;
  onSource: (route: Partial<Route>) => void;
}) {
  const [selection, setSelection] = useState<Set<string>>(() => new Set());
  const [retry, setRetry] = useState(0);
  const [copyStatus, setCopyStatus] = useState("");
  const [manualPrompt, setManualPrompt] = useState("");
  const path = `/api/v5/projects/${encodeURIComponent(project)}/graphs/automatic/${encodeURIComponent(run.id)}/findings`;
  const response = useGraphResource<GraphGapFindingBatch[]>(path, retry, run.updates.length);
  if (response.phase !== "ready") return <section className="graph-gap-findings" aria-label="缺口分析清单">
    {response.phase === "loading" ? <p role="status">正在读取缺口分析清单…</p> : <>
      <p role="alert">暂时无法读取缺口分析清单。</p>
      <button type="button" onClick={() => setRetry((value) => value + 1)}>重试</button>
    </>}
  </section>;

  const batches = new Map(response.data.map((batch) => [batch.graph_key, batch]));
  const scope = new Set(run.graph_keys);
  const modules = overview.modules.flatMap((module) => {
    if (scope.size && !scope.has(module.graph_key)) return [];
    const batch = batches.get(module.graph_key);
    const rows = gapRows(module, batch);
    return rows.length ? [{ module, batch, rows }] : [];
  });
  const checked = modules.flatMap(({ module, batch, rows }) => rows.flatMap((row) => (
    selection.has(`${module.graph_key}:${row.key}`) ? [{ module, batch, row }] : []
  )));
  const eligible = new Map<string, string[]>();
  for (const { module, batch, row } of checked) {
    if (batch?.can_generate && row.finding && row.state === "已有依据") {
      const ids = eligible.get(module.graph_key) ?? [];
      ids.push(row.finding.id);
      eligible.set(module.graph_key, ids);
    }
  }
  const missingDependency = checked.some(({ module, batch, row }) => batch?.can_generate && row.state === "已有依据"
    && row.finding?.depends_on.some((id) => !selection.has(`${module.graph_key}:${id}`)));
  const available = modules.flatMap(({ module, batch, rows }) => batch?.can_generate
    ? rows.filter((row) => row.state === "已有依据").map((row) => `${module.graph_key}:${row.key}`) : []);
  const counts = { "已有依据": 0, "还缺资料": 0, "依据待核对": 0 };
  modules.forEach(({ rows }) => rows.forEach(({ state }) => counts[state]++));

  function toggle(key: string, selected: boolean) {
    setSelection((previous) => {
      const next = new Set(previous);
      if (selected) next.add(key);
      else next.delete(key);
      return next;
    });
    setCopyStatus("");
    setManualPrompt("");
  }

  async function copyPrompt() {
    const picked = new Map<string, { gapKeys: Set<string>; findings: (Finding & { source_release_id: string })[] }>();
    for (const { module, batch, row } of checked) {
      const entry = picked.get(module.graph_key) ?? { gapKeys: new Set<string>(), findings: [] };
      if (row.gap) entry.gapKeys.add(row.gap.key);
      if (batch && row.finding) {
        entry.findings.push({ ...row.finding, source_release_id: batch.release_id });
        row.finding.gap_keys.forEach((key) => entry.gapKeys.add(key));
      }
      picked.set(module.graph_key, entry);
    }
    const prompt = buildBusinessGraphGapPrompt(overview, projectName, picked);
    try {
      await navigator.clipboard.writeText(prompt);
      setCopyStatus(`已复制 ${checked.length} 项补齐提示词`);
    } catch {
      setManualPrompt(prompt);
      setCopyStatus("可从下方手动复制补齐提示词。");
    }
  }

  return <section className="graph-gap-findings" aria-label="缺口分析清单">
    <header>
      <div>
        <h2>缺口分析清单</h2>
        <p>{Object.entries(counts).map(([state, count]) => `${count} 项${state}`).join(" · ")}</p>
      </div>
      <div className="graph-gap-findings-actions">
        {onGenerate && available.length > 1 && <button type="button" disabled={busy || available.every((key) => selection.has(key))}
          onClick={() => { setSelection((previous) => new Set([...previous, ...available])); setManualPrompt(""); setCopyStatus(""); }}>
          全选可生成项
        </button>}
        <button type="button" disabled={!checked.length} onClick={() => void copyPrompt()}>
          <Clipboard size={15} aria-hidden="true" /> 复制选中补齐提示词
        </button>
        {onGenerate && <button className="primary" type="button" disabled={busy || !eligible.size || missingDependency}
          onClick={() => onGenerate(Array.from(eligible, ([graph_key, finding_ids]) => ({ graph_key, finding_ids })))}>
          生成图谱预览
        </button>}
      </div>
    </header>
    {error && <p role="alert">{error}</p>}
    {checked.length > 0 && <p role="status">已选 {checked.length} 项 · {Array.from(eligible.values()).reduce((n, ids) => n + ids.length, 0)} 项可生成</p>}
    {missingDependency && <p role="status">请同时勾选所选缺口的前置规则。</p>}
    {copyStatus && <p role="status">{copyStatus}</p>}
    {manualPrompt && <textarea aria-label="选中缺口的补齐提示词" readOnly value={manualPrompt} rows={5} />}
    {modules.length === 0 && <p role="status">本次分析没有发现可以列入清单的缺口。</p>}
    {modules.map(({ module, batch, rows }) => <details key={module.graph_key} open={modules.length === 1 || undefined}>
      <summary><strong>{module.module_label}</strong><span>{rows.length} 项</span></summary>
      <ul>
        {rows.map((row) => {
          const key = `${module.graph_key}:${row.key}`;
          const finding = row.finding;
          return <li key={key}>
            <label>
              <input type="checkbox" checked={selection.has(key)} onChange={(event) => toggle(key, event.target.checked)} />
              <strong>{row.title}</strong>
            </label>
            <small>{[row.state, row.position].filter(Boolean).join(" · ")}</small>
            <p>{row.detail}</p>
            {row.reason && <p>{row.reason}</p>}
            {finding && batch && <details>
              <summary>查看依据</summary>
              <blockquote>{finding.evidence.quote}</blockquote>
              <button type="button" onClick={() => onSource({
                view: "documents", analysis: "", release: batch.release_id, doc: finding.evidence.document_revision_id,
                section: finding.evidence.section_revision_id, reader: "standard",
              })}>{finding.document_label} · {finding.section_label}</button>
            </details>}
            {!!row.gap?.evidence.length && <details>
              <summary>现有资料线索</summary>
              <ul>{row.gap.evidence.map((source) => <li key={source.key}>{source.document_label} · {source.label}</li>)}</ul>
            </details>}
          </li>;
        })}
      </ul>
    </details>)}
  </section>;
}
