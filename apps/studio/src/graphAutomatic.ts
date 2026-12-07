import { useEffect, useRef, useState } from "react";
import { ApiError, api, mutation } from "../../web/src/api";
import type { Timing } from "./TaskTiming";

export type GraphAutoRun = {
  id: string;
  state: "queued" | "analyzing" | "updating" | "applied" | "partial" | "no_change" | "needs_attention" | "failed" | "cancelled";
  updates: {
    graph_key: string;
    scene_key?: string;
    step_key?: string;
    revision_id: string;
    steps: number;
    new_steps: number;
    branches: number;
    rules: number;
    effects: number;
    relations: number;
    resolved_gaps: string[];
  }[];
  review: { kind: string; graph_key?: string; message: string; quotes: string[]; choice_id?: string; choices: string[] }[];
  graph_keys?: string[];
  progress?: { total: number; processed: number; failed: number } | null;
  timing?: Timing | null;
  error?: string;
};

export function graphRunActive(run?: GraphAutoRun) {
  return !!run && ["queued", "analyzing", "updating"].includes(run.state);
}

export function useGraphAutomatic(project: string, analysis: string, enabled: boolean, changed: () => void, requestedRun = "") {
  const path = enabled && project && analysis ? `/api/v5/projects/${encodeURIComponent(project)}/graphs/automatic` : "";
  const scope = path && `${path}:${analysis}:${requestedRun}`;
  const [run, setRun] = useState<{ scope: string; value: GraphAutoRun }>();
  const [failure, setFailure] = useState<{ scope: string; message: string }>();
  const [sending, setSending] = useState("");
  const controller = useRef<AbortController | undefined>(undefined);
  const handled = useRef(new Set<string>());
  const onChanged = useRef(changed);
  useEffect(() => { onChanged.current = changed; }, [changed]);
  const current = run?.scope === scope ? run.value : undefined;
  const latestRunId = current?.id;

  function receive(value: GraphAutoRun) {
    if (!value?.id) return;
    setRun({ scope, value });
    if (value.updates.length > 0 && !graphRunActive(value) && !handled.current.has(value.id)) {
      handled.current.add(value.id);
      onChanged.current();
    }
  }

  useEffect(() => {
    if (!path) return;
    const request = new AbortController();
    const refresh = () => {
      const requestPath = requestedRun ? `${path}/${requestedRun}` : `${path}?analysis_set_id=${encodeURIComponent(analysis)}`;
      void api<GraphAutoRun | null>(requestPath, {
        signal: request.signal,
      }).then((value) => { if (value && !request.signal.aborted) receive(value); }).catch(() => {});
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      request.abort();
      controller.current?.abort();
      window.removeEventListener("focus", refresh);
    };
  // Scope includes the request identity. The current callback is read through a ref.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, analysis, requestedRun]);

  useEffect(() => {
    if (!path || !latestRunId || !graphRunActive(current)) return;
    const request = new AbortController();
    let timer: number;
    let consecutiveErrors = 0;
    const poll = async () => {
      let repeat = true;
      try {
        const value = await api<GraphAutoRun>(`${path}/${latestRunId}`, { signal: request.signal });
        if (!request.signal.aborted) {
          consecutiveErrors = 0;
          receive(value);
          setFailure(undefined);
          repeat = graphRunActive(value);
        }
      } catch (error) {
        if (!request.signal.aborted) {
          setFailure({ scope, message: error instanceof Error ? error.message : "读取进度失败。" });
          consecutiveErrors += 1;
          repeat = consecutiveErrors < 4 && !(error instanceof ApiError && error.status < 500);
        }
      }
      if (repeat && !request.signal.aborted) timer = window.setTimeout(poll, 1500 * 2 ** consecutiveErrors);
    };
    timer = window.setTimeout(poll, 1500);
    return () => { window.clearTimeout(timer); request.abort(); };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, latestRunId, current?.state]);

  async function submit(endpoint: string, body: unknown) {
    if (!path || sending === scope) return;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    setSending(scope);
    setFailure(undefined);
    try {
      const value = await api<GraphAutoRun>(endpoint, {
        ...mutation("POST", body), signal: request.signal,
      });
      if (!request.signal.aborted) receive(value);
    } catch (error) {
      if (!request.signal.aborted) setFailure({ scope, message: error instanceof Error ? error.message : "暂时无法开始分析。" });
    } finally {
      if (controller.current === request) setSending("");
    }
  }

  const start = (source: "reassess" | "supplement", graphKeys: string[] = [], release?: string) =>
    submit(path, { analysis_set_id: analysis, source, graph_keys: graphKeys, source_release_id: release });
  const resolve = (choice: string, option: string) => {
    if (current) void submit(`${path}/${current.id}/resolve`, { choice_id: choice, option });
  };

  return { run: current, error: failure?.scope === scope ? failure.message : undefined,
    pending: sending === scope && !!scope, start, resolve };
}
