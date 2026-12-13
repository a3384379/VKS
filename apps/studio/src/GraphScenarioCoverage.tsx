import { useGraphResource } from "./businessGraph";
import "./GraphScenarioCoverage.css";

export type Coverage = {
  label: string;
  state: "covered" | "partial" | "missing";
  reason: string;
  ready: boolean;
  steps: number;
};

const states = { covered: "已有流程", partial: "部分覆盖", missing: "未覆盖" };

export function CoverageSummary({ items, added, title, onGenerate, busy }: {
  items: Coverage[];
  added?: Set<string>;
  title?: string;
  onGenerate?: () => void;
  busy?: boolean;
}) {
  const covered = items.filter(item => item.state === "covered").length;
  const ready = items.filter(item => item.ready).length;
  return <details className="graph-coverage">
    <summary>
      <strong>{title || "业务覆盖"}</strong>
      <span>已有独立流程 {covered} / {items.length}</span>
      {added ? !!added.size && <b>本次新增 {added.size} 个场景</b>
        : ready > 0 && <b>可补齐 {ready} 个场景</b>}
    </summary>
    <p>按本次资料识别的业务动作统计。合并在同一步骤或仅有一个主步骤的动作计为部分覆盖。</p>
    <ul>{items.map(item => <li key={item.label}>
      <strong>{item.label}</strong>
      <span>{states[item.state]}</span>
      <span>{added?.has(item.label) ? `新增预览 · ${item.steps} 步` : item.reason ||
        (item.ready ? (added ? "未纳入本次预览" : `可生成 ${item.steps} 步`) : "")}</span>
    </li>)}</ul>
    {!!ready && onGenerate && <button type="button" disabled={busy} onClick={onGenerate}>补齐缺失场景</button>}
  </details>;
}

export function CoverageAnalysis({ project, id, labels, busy, onGenerate }: {
  project: string;
  id: string;
  labels: ReadonlyMap<string, string>;
  busy: boolean;
  onGenerate?: (keys: string[]) => void;
}) {
  const result = useGraphResource<Record<string, Coverage[]>>(
    `/api/v5/projects/${encodeURIComponent(project)}/graphs/automatic/${encodeURIComponent(id)}/coverage`, id);
  if (result.phase !== "ready") return <p role="status">{result.phase === "loading"
    ? "正在读取业务覆盖…" : "暂时无法读取业务覆盖，请重新分析。"}</p>;
  const entries = Object.entries(result.data).filter(([key]) => labels.has(key));
  if (!entries.length) return <p role="status">本次未识别出可比较的独立业务动作。</p>;
  return <section className="graph-coverage-analysis" aria-label="业务覆盖分析">
    <h3>业务覆盖分析</h3>
    {entries.map(([key, items]) => <CoverageSummary key={key} title={labels.get(key)} items={items}
      busy={busy} onGenerate={onGenerate && (() => onGenerate([key]))} />)}
  </section>;
}
