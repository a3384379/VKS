import { useEffect, useState } from "react";
import { api } from "../../web/src/api";
import type { GraphScope } from "./businessGraph";
import { ReferenceDialog } from "./ReferencePreview";
import "./GraphInspection.css";

const categories = {
  incomplete_flow: "链路不完整", graph_missing: "图谱缺失", evidence_needed: "登记待补",
  review: "依据待核对", improvement: "可优化",
};
type Kind = keyof typeof categories;
type Finding = {
  id: string; type: Kind; question: string; suggested_action: string;
  scenario_key: string | null; step_key: string | null;
  evidence: Array<{ document: string; section: string; document_revision_id: string; section_revision_id: string; quote: string }>;
};
export type InspectionRow = {
  graph_key: string; label: string; complete: boolean; counts: Partial<Record<Kind, number>>;
  findings: Finding[]; code_hints: string[];
};
type Report = { modules: InspectionRow[]; instructions: string[]; next_offset: number | null };

export function countChecks(row?: InspectionRow) {
  return Object.values(row?.counts || {}).reduce((n, value) => n + value, 0);
}

async function readReport(project: string, scope: GraphScope, keys: string[], signal?: AbortSignal) {
  const modules: InspectionRow[] = [];
  let offset: number | null = 0;
  const plan = keys.length > 0;
  const url = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/${plan ? "improvement-plan" : "inspection"}`;
  do {
    const report: Report = await api<Report>(url, {
      method: "POST", signal,
      body: JSON.stringify({ ...scope, summary: !plan, graph_keys: keys, limit: plan ? 10 : 100, offset }),
    });
    modules.push(...report.modules);
    offset = report.next_offset;
    if (offset === null) return { ...report, modules };
  } while (offset !== null);
  throw new Error("检查结果不完整");
}

type InspectionResult = { key: string; rows?: Map<string, InspectionRow>; failed?: boolean };
export type InspectionCache = { last?: InspectionResult };

export function useInspection(project: string, scope: GraphScope, version: string, enabled: boolean, cache?: InspectionCache, tracked = false, initial?: InspectionRow[]) {
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    // Managed drafts already compare the authorized navigation snapshot
    // through useGraphAutomatic. Legacy scopes still need a direct read.
    if (tracked || !enabled || !("analysis_set_id" in scope)) return;
    const reload = () => { if (!document.hidden) setAttempt(n => n + 1); };
    document.addEventListener("visibilitychange", reload);
    return () => document.removeEventListener("visibilitychange", reload);
  }, [project, enabled, tracked, "analysis_set_id" in scope]);
  const key = JSON.stringify([project, scope, version]);
  const [result, setResult] = useState<InspectionResult | undefined>(() => cache?.last);
  useEffect(() => {
    if (!enabled) return;
    if (!attempt && cache?.last?.key === key) {
      setResult(cache.last);
      return;
    }
    if (!attempt && initial) {
      const next = { key, rows: new Map(initial.map(row => [row.graph_key, row])) };
      if (cache) cache.last = next;
      setResult(next);
      return;
    }
    if (cache) cache.last = undefined;
    const controller = new AbortController();
    readReport(project, scope, [], controller.signal).then((report) => {
      if (controller.signal.aborted) return;
      const next = { key, rows: new Map(report.modules.map(row => [row.graph_key, row])) };
      if (cache) cache.last = next;
      setResult(next);
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ key, failed: true });
    });
    return () => controller.abort();
  }, [key, enabled, attempt, cache, initial]);
  const active = enabled && result?.key === key ? result : undefined;
  return { rows: active?.rows, failed: active?.failed, refresh: () => setAttempt(n => n + 1), key };
}

export function InspectionSummary({ rows }: { rows: Map<string, InspectionRow> }) {
  return <span className="graph-inspection-totals">{Object.entries(categories).map(([kind, label]) => {
    if (kind === "evidence_needed") return null;
    const total = Array.from(rows.values()).reduce((n, row) => n + (row.counts[kind as Kind] || 0), 0);
    return total ? <span key={kind}>{label} {total}</span> : null;
  })}</span>;
}

export function InspectionDetails({ project, scope, keys, onClose, onSource }: {
  project: string; scope: GraphScope; keys: string[]; onClose: () => void; onSource: (doc: string, section: string) => void;
}) {
  const [report, setReport] = useState<Report>();
  const [error, setError] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    readReport(project, scope, keys, controller.signal).then(result => {
      if (!controller.signal.aborted) setReport(result);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [project, keys]);

  function download() {
    const payload = JSON.stringify({ project_id: project, ...scope, ...report }, null, 2);
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([payload], { type: "application/json" }));
    link.download = "VKS-业务完整性补充任务.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 500);
  }

  return <ReferenceDialog title="业务完整性与补充任务" className="graph-inspection-dialog" onClose={onClose}>
    {error ? <p role="alert">未能读取诊断，请关闭后重试。</p> : !report ? <p role="status">正在核对图谱和原文…</p> :
      <div className="graph-inspection-body">
        <header><span>已检查 {report.modules.length} 个模块。可优化项仅供核查，不计入资料缺口。</span>
          <button type="button" onClick={download}>导出 Codex 补充任务</button></header>
        {report.modules.map(row => <section key={row.graph_key}>
          <h3>{row.label} · {countChecks(row)} 项</h3>
          {row.complete && <p>在当前可读范围和适用规则内未发现缺口。</p>}
          {!!row.code_hints.length && <p>源码线索 · {row.code_hints.join("、")}</p>}
          {row.findings.map(item => <article key={item.id}>
            <strong>{categories[item.type]} · {item.question}</strong>
            <p>{item.suggested_action}</p>
            {item.evidence.length > 0 && <details><summary>查看原文依据（{item.evidence.length}）</summary>
              {item.evidence.map((ref, index) => <div key={index}>
                <button type="button" onClick={() => onSource(ref.document_revision_id, ref.section_revision_id)}>
                  {ref.document} / {ref.section}</button><blockquote>{ref.quote}</blockquote></div>)}
            </details>}
          </article>)}
        </section>)}
      </div>}
  </ReferenceDialog>;
}
