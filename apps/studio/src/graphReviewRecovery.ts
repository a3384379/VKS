import { api, ApiError, mutation } from "../../web/src/api";
import type { GraphGapOverview, ReviewDiagnostic } from "./businessGraph";

export type ReviewRequest = {
  analysis_set_id: string;
  graph_key: string;
  operation_id: string;
  gap_ids: string[];
};
export type Checkpoint = { body: ReviewRequest; token: string };

export async function reviewWithRecovery(
  project: string, body: ReviewRequest, token: string | undefined,
  active: () => boolean, waiting: (pause: Checkpoint, seconds: number) => void,
): Promise<GraphGapOverview> {
  const url = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/reassess`;
  const request = (extra: object) => {
    if (!active()) throw new Error("已离开原工作区，续跑取消。");
    return api<GraphGapOverview>(url, mutation("POST", { ...body, ...extra }));
  };
  for (let attempt = 0; attempt < 2; attempt++) {
    if (token) {
      const state = (await request({ status_only: true })).operation_status;
      if (state?.operation_id !== body.operation_id || state.resume_token !== token ||
          state.recovery_state !== "waiting_connection" || state.retry_after_seconds !== 0)
        throw new Error("断点已变化或仍在冷却，未重发。");
    }
    let state;
    try {
      const result = await request(token ? { resume_token: token } : {});
      state = result.operation_status;
      if (!state?.resume_token) return result;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 422) {
        const detail = reviewDiagnostic(error.details as ReviewDiagnostic | undefined);
        if (detail) throw new Error(error.message + " " + detail);
      }
      if (error.status !== 503) throw error;
      state = (error.details as Partial<GraphGapOverview> | undefined)?.operation_status;
      if (!state?.resume_token) throw error;
    }
    if (!active() || state.operation_id !== body.operation_id || state.recovery_state !== "waiting_connection")
      throw new Error("无法确认原操作，已暂停。");
    const seconds = state.retry_after_seconds ?? 30;
    waiting({ body, token: state.resume_token }, seconds);
    if (token) break;
    token = state.resume_token;
    await new Promise(resolve => setTimeout(resolve, seconds * 1000));
  }
  throw new Error("连接仍未恢复，冷却结束后可从断点继续。");
}

export function reviewDiagnostic(details?: ReviewDiagnostic): string {
  const labels: Record<string, string> = {
    business_subject: "缺少明确的业务对象",
    server_action: "缺少对应服务端操作",
    failure_lookup: "缺少异常后的回查步骤",
    requirement: "未覆盖所问条件或操作",
    specification: "未覆盖所问规格",
    unsupported_quote: "引文依据不足",
    server_validation: "缺少服务端校验依据",
    non_business: "引文缺少业务依据",
    recovery: "异常恢复依据不足",
  };
  const issues = details?.missing_checks ?? (details?.coverage_issue ? [details.coverage_issue] : []);
  const refs = details?.selected_references?.map(ref => [ref.chapter, ref.evidence].filter(Boolean).join("/"));
  return [...issues.map(key => labels[key]), refs?.length ? "本次引文 " + refs.join("、") : ""].filter(Boolean).join(" · ");
}
