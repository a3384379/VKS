import { date } from "../../web/src/api";
import { TaskTiming, type Timing } from "./TaskTiming";

export type MaterialJob = {
    id: string;
    state: string;
    progress: number;
    stage: string;
    created_at?: string;
    timing?: Timing;
    current_scope?: boolean;
    error?: { message: string };
    result?: {
      total?: number;
      saved?: number;
      pending?: number;
      reattached?: number;
      preserved?: number;
      issues?: { label: string; message: string }[];
      completed?: Record<
        string,
        { label: string; saved: boolean; message: string }
      >;
    };
  };
export const migrating = (j: MaterialJob) =>
  ["queued", "running", "retry_wait", "cancelling"].includes(j.state);
function migrationLabel(j: MaterialJob) {
  if (j.state === "queued") return "排队等待迁移";
  if (j.state === "retry_wait") return "等待自动重试";
  if (j.state === "cancelling") return "正在停止迁移";
  if (j.state === "cancelled") return "迁移已停止";
  if (j.state === "succeeded") return "迁移分析完成";
  if (j.state === "failed") return "迁移暂未完成";
  if (j.stage === "DOCUMENT_INDEX") return "正在建立向量索引";
  if (j.stage === "ASSOCIATE") return "正在核对关联";
  return "正在准备迁移";
}
export function MigrationRecord({ j }: { j: MaterialJob }) {
  const processed = Math.min(
    j.result?.total ?? 0,
    Object.keys(j.result?.completed || {}).length + (j.result?.issues?.length || 0),
  );
  return (
    <article
      className="material-job"
      data-current-scope={j.current_scope !== false}
    >
      <div>
        <b>{migrationLabel(j)}</b>
        <span>{j.progress}%</span>
      </div>
      {j.created_at && (
        <small>
          {date(j.created_at)} ·{" "}
          {j.current_scope === false ? "旧资料版本" : "当前资料"}
        </small>
      )}
      <progress value={j.progress} max={100} />
      <TaskTiming
        timing={j.timing}
        state={j.state}
        processed={processed}
        total={j.result?.total}
      />
      {j.result && (
        <p>
          {!!j.result.total &&
            `已处理 ${processed} / ${j.result.total} · `}
          {j.result.pending === undefined && `已关联 ${j.result.saved || 0}`}
          {j.result.reattached ? `${j.result.reattached} 项已续接引用` : ""}
          {!j.result.reattached && j.result.pending === 0 && "引用检查已完成"}
          {j.result.pending
            ? `${j.result.reattached ? " · " : ""}${j.result.pending} 项待重新关联`
            : ""}
          {!!j.result.preserved && ` · 保留上次已完成的 ${j.result.preserved} 项关联`}
        </p>
      )}
      {j.error && <p className="error">{j.error.message}</p>}
      {!!j.result?.issues?.length && (
        <details>
          <summary>暂未定位的位置（{j.result.issues.length}）</summary>
          {j.result.issues.map((r, i) => (
            <p key={i}>
              <b>{r.label}</b> · {r.message}
            </p>
          ))}
        </details>
      )}
      {j.result?.completed && (
        <details>
          <summary>查看逐项结果</summary>
          {Object.entries(j.result.completed).map(([id, r]) => (
            <p key={id}>
              <b>{r.label}</b> · {r.message}
            </p>
          ))}
        </details>
      )}
    </article>
  );
}
