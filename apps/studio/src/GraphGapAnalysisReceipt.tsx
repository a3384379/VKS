import { useMemo, useState, type ReactNode } from "react";
import { ArrowRight } from "lucide-react";
import { graphRunActive, type GraphAutoRun } from "./graphAutomatic";
import type { GraphGapOverview, GraphMenu } from "./businessGraph";
import type { Route } from "./studioNavigation";
import { GraphGapDialog } from "./GraphGapDialog";
import { TaskTiming } from "./TaskTiming";

const states = {
  queued: "等待分析",
  analyzing: "正在分析资料",
  updating: "正在校验并写入图谱",
  analysis_ready: "缺口分析已完成",
  preview_ready: "图谱预览已生成",
  applied: "图谱已更新",
  partial: "部分图谱已更新，部分资料分析失败",
  no_change: "资料已分析，图谱未更新",
  needs_attention: "图谱未更新，有资料需要补充或核对",
  failed: "图谱更新失败，请重新分析。",
  cancelled: "本次分析已停止",
};

function updateSummary(update: GraphAutoRun["updates"][number], showResolved: boolean) {
  return [
    update.new_scenarios && `新增 ${update.new_scenarios} 个场景`,
    update.steps && `更新 ${update.steps} 个步骤`,
    update.new_steps && `新增 ${update.new_steps} 个步骤`,
    update.branches && `新增 ${update.branches} 条分支`,
    update.rules && `补充 ${update.rules} 条规则`,
    update.effects && `补充 ${update.effects} 项数据变化`,
    update.relations && `补充 ${update.relations} 条关联`,
    showResolved && update.resolved_gaps.length && `解决 ${update.resolved_gaps.length} 处资料缺口`,
  ].filter(Boolean).join(" · ");
}

export function GraphGapAnalysisReceipt({ taskRecord, overview, run, submitting, onResolve, onNavigate, onPreview, findingsAction }: {
  taskRecord?: boolean;
  overview: GraphGapOverview;
  run?: GraphAutoRun;
  submitting: boolean;
  onResolve?: (choice: string, option: string) => void;
  onPreview?: () => void;
  findingsAction?: ReactNode;
  onNavigate: (destination: Partial<Route>, menu?: GraphMenu) => void;
}) {
  const [detailRunId, setDetailRunId] = useState("");
  const reviews = useMemo(() => {
    const grouped = new Map<string, { item: GraphAutoRun["review"][number]; count: number }>();
    for (const item of run?.review ?? []) {
      const key = JSON.stringify([item.kind, item.graph_key, item.message, item.choice_id, item.quotes, item.choices]);
      const previous = grouped.get(key);
      if (previous) previous.count += 1;
      else grouped.set(key, { item, count: 1 });
    }
    return Array.from(grouped.entries());
  }, [run?.review]);
  const modules = useMemo(() => new Map(overview.modules.map((module) => [module.graph_key, module])), [overview.modules]);
  const active = submitting || graphRunActive(run);
  const progress = submitting ? undefined : run?.progress;
  const writing = submitting ? undefined : run?.write_progress;
  const matching = run?.state === "updating" && !writing?.total;
  const state = submitting ? "queued" : run?.state || "queued";
  const unchanged = submitting ? 0 : run?.previews?.filter(item => item.change_count === 0).length ?? 0;
  const status = submitting ? states.queued : matching ? "正在匹配资料与图谱"
    : state === "updating" && run?.analyze_only ? "正在核对图谱缺口"
    : state === "updating" && run?.preview ? "正在生成图谱预览"
    : state === "preview_ready" && run?.previews?.length === 1 && run.previews[0].blocked_reason
      ? `已保留原图预览 · ${run.previews[0].blocked_reason}`
    : state === "preview_ready" && unchanged && unchanged === run?.previews?.length ? "已生成只读预览，暂无可保存的新变更。请另查业务完整性"
    : state === "no_change" && run?.preview ? "现有资料没有产生可预览的变更"
    : state === "needs_attention" && run?.preview ? "本次没有可用预览，请查看任务详情"
    : state === "failed" && run?.error ? run.error : states[state];
  const keys = submitting ? [] : run?.graph_keys ?? [];
  const labels = overview.modules.filter((module) => module.has_graph && keys.includes(module.graph_key)).map((module) => module.module_label);
  const scope = keys.length > 0 && (labels.length <= 3 && labels.length === keys.length ? labels.join("、") : `${keys.length} 个模块`);
  const updates = submitting ? [] : run?.updates ?? [];
  const singleUpdate = !active && updates.length === 1 && modules.has(updates[0].graph_key) ? updates[0] : undefined;
  const previewCount = !submitting ? run?.previews?.length || 0 : 0;
  const resolved = updates.reduce((total, update) => total + update.resolved_gaps.length, 0);
  const hasTiming = !!(progress?.total || writing?.total || !submitting && run?.timing);
  const hasDetails = !!run && !active && (previewCount > 0 || updates.length > 0 || reviews.length > 0 || hasTiming);
  const expanded = hasDetails && detailRunId === run?.id;
  const saved = new Set(updates.map(({ graph_key }) => graph_key));
  const pending = run?.previews?.filter((item) => item.change_count > 0 && !saved.has(item.graph_key)).length ?? 0;
  const primaryPreview = !!onPreview && !active && (pending > 0 || unchanged > 0);
  const closeDetails = () => setDetailRunId("");

  function openGraph(update: GraphAutoRun["updates"][number]) {
    const module = modules.get(update.graph_key);
    if (!module || !run) return;
    closeDetails();
    onNavigate({
      view: "business-graph", release: "", graph: module.graph_key,
      analysis: overview.analysis_set_id || "", scenario: update.scene_key || "",
      graph_revision: update.revision_id, graph_update: run.id,
      step: update.step_key || "", panel: "flow",
    }, module.menu);
  }

  const taskProgress = hasTiming && <div className="graph-gap-analysis-timing">
    {progress && progress.total > 0 && <div className="graph-gap-analysis-progress">
      <p>{`已处理 ${progress.processed} / ${progress.total} 章`}{progress.failed > 0 && ` · ${progress.failed} 章未完成分析`}</p>
      <progress aria-label="资料章节处理进度" max={progress.total} value={progress.processed} />
    </div>}
    {writing && writing.total > 0 && <div className="graph-gap-analysis-progress">
      <p>{`已校验 ${writing.processed} / ${writing.total} 张图谱`}{writing.failed > 0 && ` · ${writing.failed} 张未完成处理`}</p>
      <progress aria-label={run?.analyze_only ? "图谱缺口核对进度" : run?.preview ? "图谱预览生成进度" : "图谱校验与写入进度"}
        max={writing.total} value={writing.processed} />
    </div>}
    {!submitting && run?.timing && <TaskTiming timing={run.timing} progressTiming={writing?.timing}
      remainingHint={matching ? "匹配完成后估算剩余时间" : undefined}
      state={state === "queued" ? "queued" : "running"}
      processed={(writing ?? progress)?.processed} total={(writing ?? progress)?.total} />}
  </div>;

  return <section className="graph-gap-analysis-receipt" data-state={state} aria-label="图谱更新结果">
    <div className="graph-gap-analysis-heading">
      <div className="graph-gap-analysis-summary">
        {!active && <span>{taskRecord ? "所选任务" : "上次任务"}</span>}
        <strong role="status">{status}</strong>
        {scope && <span>{scope}</span>}
        {unchanged > 0 && <span>{unchanged} 张只读预览</span>}
        {pending > 0 && <span>{pending} 张预览待处理</span>}
        {!active && updates.length > 1 && <span>已保存 {updates.length} 张图谱</span>}
        {!active && resolved > 0 && <span>{`解决 ${resolved} 处资料缺口`}</span>}
        {!submitting && reviews.length > 0 && <span>{reviews.length} 类需核对</span>}
      </div>
      <div className="graph-gap-analysis-actions">
        {findingsAction}
        {primaryPreview && <button type="button" onClick={onPreview}>查看图谱预览</button>}
        {singleUpdate && <button type="button" onClick={() => openGraph(singleUpdate)}>
          查看更新后的图谱 <ArrowRight size={14} aria-hidden="true" />
        </button>}
        {hasDetails && run && <button type="button" aria-haspopup="dialog" onClick={() => setDetailRunId(run.id)}>
          任务详情
        </button>}
      </div>
    </div>
    {active && taskProgress}
    {expanded && <GraphGapDialog title="图谱任务详情" closeLabel="关闭任务详情" onClose={closeDetails}>
      <div className="graph-gap-analysis-details">
        <div className="graph-gap-analysis-summary">
          <strong>{status}</strong>
          {scope && <span>{scope}</span>}
          {progress && progress.total > 0 && <span>
            已处理 {progress.processed} / {progress.total} 章
            {progress.failed > 0 && ` · ${progress.failed} 章需核对`}
          </span>}
          {writing && writing.total > 0 && <span>
            已校验 {writing.processed} / {writing.total} 张图谱
            {writing.failed > 0 && ` · ${writing.failed} 张未完成`}
          </span>}
          {run?.timing?.started_at && run.timing.updated_at && <span>
            耗时 {Math.max(0, Math.round((Date.parse(run.timing.updated_at) - Date.parse(run.timing.started_at)) / 1000))} 秒
          </span>}
          {previewCount > 0 && onPreview && <button type="button" onClick={() => {
            closeDetails();
            onPreview();
          }}>查看图谱预览</button>}
        </div>
        {updates.map((update) => {
          const summary = updateSummary(update, active || updates.length > 1);
          return <article key={update.revision_id} className="graph-gap-auto-result">
            <div>
              <strong>{modules.get(update.graph_key)?.module_label || update.graph_key}</strong>
              {summary && <p>{summary}</p>}
            </div>
            {modules.has(update.graph_key) &&
              <button type="button" onClick={() => openGraph(update)}>查看更新后的图谱</button>}
          </article>;
        })}
        {!submitting && reviews.map(([key, { item, count }]) => <article key={key} className="graph-gap-analysis-review">
          <p>{item.message}{count > 1 && <small> · 同类提示 {count} 条</small>}</p>
          {item.quotes.map((quote, position) => <div key={item.choices[position] || quote}>
            <blockquote>{quote}</blockquote>
            {item.choice_id && item.choices[position] && onResolve && <button type="button" onClick={() => {
                closeDetails();
                onResolve(item.choice_id!, item.choices[position]);
              }}>采用这份资料</button>}
          </div>)}
        </article>)}
      </div>
    </GraphGapDialog>}
  </section>;
}
