import { api, ApiError, mutation } from "../../web/src/api";
import type { GraphGapOverview, ReviewDiagnostic } from "./businessGraph";

export type ReviewRequest = {
  analysis_set_id: string;
  graph_key: string;
  operation_id: string;
  gap_ids: string[];
};
export type Checkpoint = { body: ReviewRequest; token?: string; remaining?: ReviewRequest[] };

function storageKey(project: string, analysis: string) {
  return JSON.stringify(["vks-gap-review-v1", project, analysis]);
}

export function saveCheckpoint(project: string, analysis: string, checkpoint?: Checkpoint) {
  try {
    const key = storageKey(project, analysis);
    if (!checkpoint) sessionStorage.removeItem(key);
    else {
      // Persist only operation references. Never persist tokens, text or responses.
      const refs = [checkpoint.body, ...(checkpoint.remaining ?? [])].map(row =>
        [row.graph_key, row.operation_id, row.gap_ids]);
      sessionStorage.setItem(key, JSON.stringify(refs));
    }
  } catch { /* Private browsing can disable storage. In-memory recovery still works. */ }
}

export function readCheckpoint(project: string, analysis: string): Checkpoint | undefined {
  try {
    const refs: unknown = JSON.parse(sessionStorage.getItem(storageKey(project, analysis)) ?? "null");
    if (!Array.isArray(refs) || !refs.length) return;
    const bodies = refs.map(([graph_key, operation_id, gap_ids]) => {
      if (typeof graph_key !== "string" || !graph_key || typeof operation_id !== "string" ||
          !Array.isArray(gap_ids) || !gap_ids.every(id => typeof id === "string")) throw new Error();
      return { analysis_set_id: analysis, graph_key, operation_id, gap_ids };
    });
    const [body, ...remaining] = bodies;
    return { body, remaining };
  } catch { return; }
}

export async function prepareReviewQueue(
  project: string, requests: ReviewRequest[], active: () => boolean,
  onBlocked?: (body: ReviewRequest, message: string) => void,
): Promise<ReviewRequest[]> {
  const url = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/plan`;
  const queued: ReviewRequest[] = [];
  for (const body of requests) {
    if (!active()) throw new Error("已离开原工作区，取消准备。");
    let result;
    try {
      result = await api<GraphGapOverview>(url, mutation("POST", body));
    } catch (error) {
      if (onBlocked && error instanceof ApiError && [412, 422].includes(error.status) &&
          ["VKS_EVIDENCE_STALE", "VKS_INVALID_EVIDENCE"].includes(error.code)) {
        onBlocked(body, error.message);
        continue;
      }
      throw error;
    }
    const state = result.operation_status;
    if (!state || state.operation_id !== body.operation_id || !state.scope_match)
      throw new Error("无法确认所选图谱的计划，未发送。");
    if (state.status === "no_work") {
      const paid = Object.values(state.gap_blockers ?? {}).filter(reason => reason === "already_evaluated").length;
      const pending = Object.values(state.gap_blockers ?? {}).filter(reason => reason === "uncertain_send").length;
      if (pending) onBlocked?.(body, `${pending} 个问题发送结果未确认，已隔离。请核对原操作用量。`);
      if (paid) onBlocked?.(body, `${paid} 个问题的相同输入已有评估记录，请先核对历史。如需重评可单独选题。`);
      continue;
    }
    if (!state.resume_token || state.next_action !== "resume_unsent")
      throw new Error("未能冻结所选问题，请重新读取。");
    queued.push(body);
  }
  return queued;
}

export async function reviewWithRecovery(
  project: string, body: ReviewRequest, token: string | undefined,
  active: () => boolean, waiting: (pause: Checkpoint, seconds: number) => void,
  restoring = false,
): Promise<GraphGapOverview> {
  const url = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/reassess`;
  const request = (extra: object) => {
    if (!active()) throw new Error("已离开原工作区，续跑取消。");
    return api<GraphGapOverview>(url, mutation("POST", { ...body, ...extra }));
  };
  for (let attempt = 0; attempt < 2; attempt++) {
    if (token || restoring) {
      const current = await request({ status_only: true });
      const state = current?.operation_status;
      if (!state || state.operation_id !== body.operation_id || state.scope_match === false)
        throw new Error("无法确认原断点，未重发。");
      if (restoring && state.scope_match && !state.resume_token && !token) {
        if (state.status === "no_work") return current;
        if (state.next_action === "inspect_history" && state.status === "rejected") return current;
        if (state.next_action === "inspect_history")
          throw new Error("原操作未全部完成，请核对历史与用量，未重发。");
        if (state.next_action === "reload_scope") throw new Error("原问题、依据或用量已变化，请刷新核对，未重发。");
      }
      if (!state.resume_token && (state.status === "written" || state.status === "satisfied_by_restore") && state.effective_now) return current;
      if (restoring && !token && !state.resume_token && state.scope_match === true &&
          state.status === "pending" && state.next_action === "resume_unsent" &&
          state.model_request_sent === false && !state.result_persisted) {
        // Only an explicit continuation of the same, confirmed unsent intent.
        restoring = false;
      } else if (!state.resume_token || (token && state.resume_token !== token) ||
          !(state.recovery_state === "waiting_connection" || state.recovery_state === "interrupted") || state.retry_after_seconds !== 0 ||
          (state.next_action && state.next_action !== "resume_unsent"))
        throw new Error(state.next_action === "reconcile_usage" ? "发送结果未知，请核对用量，禁止重发。" :
          "断点已变化或仍在冷却，未重发。");
      token = state.resume_token;
    }
    let state;
    try {
      const result = await request(token ? { resume_token: token } : {});
      state = result.operation_status;
      if (!state?.resume_token) return result;
    } catch (error) {
      if (!active()) throw error;
      if (error instanceof ApiError && error.status === 422) {
        const detail = reviewDiagnostic(error.details as ReviewDiagnostic | undefined);
        if (detail) throw new Error(error.message + " " + detail);
      }
      if (error instanceof ApiError && error.status && error.status < 500 && error.status !== 408) throw error;
      state = error instanceof ApiError && error.status === 503
        ? (error.details as Partial<GraphGapOverview> | undefined)?.operation_status : undefined;
      if (!state?.resume_token) {
        // A transport failure is not evidence of a failed dispatch.
        const current = await request({ status_only: true }).catch(() => undefined);
        state = current?.operation_status;
        if (!current || state?.operation_id !== body.operation_id || state.scope_match === false) throw error;
        if ((state.status === "written" || state.status === "satisfied_by_restore") && state.effective_now && !state.resume_token) return current;
        if (!state.resume_token) throw new Error("无法确认原操作完成，请核对原编号和用量，未重发。");
      }
    }
    if (!active() || state.operation_id !== body.operation_id || !(state.recovery_state === "waiting_connection" || state.recovery_state === "interrupted"))
      throw new Error("无法确认原操作，已暂停。");
    const seconds = state.retry_after_seconds ?? 30;
    waiting({ body, token: state.resume_token }, seconds);
    if (token || state.recovery_state === "interrupted") break;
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

type UsageAction = { restore: string } | { continueIsolated: string; gapIds: string[] };

// Always re-read the caller's original scope. A token from a previous render
// cannot authorize a new send. Only a separate click may advance a suffix.
export async function checkReviewUsage(
  project: string, body: ReviewRequest, active: () => boolean, action?: UsageAction,
) {
  const url = `/api/v3/projects/${encodeURIComponent(project)}/business-graphs/gaps/reassess`;
  const request = async (extra: object) => {
    if (!active()) throw new Error("工作区已切换。");
    const state = (await api<GraphGapOverview>(url, mutation("POST", { ...body, ...extra }))).operation_status;
    if (!active() || !state?.scope_match || state.operation_id !== body.operation_id)
      throw new Error("原操作范围无法确认，请刷新后核对。");
    return state;
  };
  const state = await request({ status_only: true });
  if (!action) return state;
  if ("restore" in action) {
    if (!state.recoverable_attempt_ids?.includes(action.restore)) throw new Error("本地回执已变化，未恢复。");
    return request({ reconcile_attempt_id: action.restore });
  }
  if (!state.isolated_resume_token || !state.isolated_gap_ids?.length || state.retry_after_seconds !== 0 ||
      action.continueIsolated !== state.isolated_resume_token ||
      JSON.stringify(action.gapIds) !== JSON.stringify(state.isolated_gap_ids) ||
      state.policy_match === false || state.usage_attempts?.some(item =>
        item.attempt_state === "unconfirmed" && state.isolated_gap_ids?.includes(item.gap_id)))
    throw new Error("隔离断点已变化或仍在冷却，未重发。");
  if (!active()) throw new Error("工作区已切换。");
  // A successful final batch may omit operation_status. Re-read the original operation.
  await api<GraphGapOverview>(url, mutation("POST", { ...body, resume_token: state.isolated_resume_token }));
  return request({ status_only: true });
}
