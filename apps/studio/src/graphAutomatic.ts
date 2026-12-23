import { useEffect, useRef, useState } from "react";
import { ApiError, api, apiPage, mutation } from "../../web/src/api";
import type { GraphGapOverview, GraphResult } from "./businessGraph";
import type { Timing } from "./TaskTiming";

export type GraphAutoPreview = {
  id: string;
  graph_key: string;
  change_count: number;
  can_save: boolean;
  review_citations?: boolean;
  blocked_reason?: string;
};

export type GraphGapFindingBatch = {
  graph_key: string;
  release_id: string;
  can_generate: boolean;
  findings: {
    id: string;
    kind: string;
    scenario_key: string;
    step_label: string;
    summary: string;
    evidence: { document_revision_id: string; section_revision_id: string; quote: string };
    document_label: string;
    section_label: string;
    gap_keys: string[];
    depends_on: string[];
    review_reason: string | null;
  }[];
};

export type GraphAutoRun = {
  id: string;
  state: "queued" | "analyzing" | "updating" | "analysis_ready" | "preview_ready" | "applied" | "partial" | "no_change" | "needs_attention" | "failed" | "cancelled";
  previews?: GraphAutoPreview[];
  preview?: boolean;
  analyze_only?: boolean;
  updates: {
    graph_key: string;
    scene_key?: string;
    step_key?: string;
    revision_id: string;
    steps: number;
    new_steps: number;
    new_scenarios?: number;
    branches: number;
    rules: number;
    effects: number;
    relations: number;
    resolved_gaps: string[];
  }[];
  review: { kind: string; graph_key?: string; message: string; quotes: string[]; choice_id?: string; choices: string[] }[];
  graph_keys?: string[];
  progress?: { total: number; processed: number; failed: number } | null;
  write_progress?: { total: number; processed: number; failed: number; timing: Timing } | null;
  timing?: Timing | null;
  error?: string;
};

export function graphRunActive(run?: GraphAutoRun) {
  return !!run && ["queued", "analyzing", "updating"].includes(run.state);
}

export function useGraphAutomatic(
  project: string,
  analysis: string,
  enabled: boolean,
  changed: () => void,
  requestedRun = "",
  account = "",
  navigation?: GraphResult<GraphGapOverview>,
  includeReceipt = false,
) {
  const path = enabled && project && analysis ? `/api/v5/projects/${encodeURIComponent(project)}/graphs/automatic` : "";
  const scope = path && `${account}:${path}:${analysis}:${requestedRun}`;
  const [opened, setOpened] = useState("");
  const [history, setHistory] = useState("");
  const summary = !!navigation && !requestedRun && includeReceipt && opened !== scope;
  const compact = !!navigation && !requestedRun && !includeReceipt;
  const [checkpoint, setCheckpoint] = useState<{ scope: string; snapshot: string }>();
  const [run, setRun] = useState<{ scope: string; value: GraphAutoRun }>();
  const [startedAnalysis, setStartedAnalysis] = useState<{ scope: string; id: string }>();
  const [failure, setFailure] = useState<{ scope: string; message: string }>();
  const [sending, setSending] = useState("");
  const [saving, setSaving] = useState("");
  const [pollRetry, setPollRetry] = useState(0);
  const controller = useRef<AbortController | undefined>(undefined);
  const refreshRequest = useRef<AbortController | undefined>(undefined);
  const latest = useRef<typeof run>(undefined);
  const submission = useRef(0);
  const pollingPaused = useRef(false);
  const handled = useRef(new Set<string>());
  const observation = useRef<{
    scope: string;
    firstStatus: boolean;
    initialDelivery?: string;
    initialSequence?: number;
    readSequence?: number;
  }>({ scope, firstStatus: true });
  const onChanged = useRef(changed);
  useEffect(() => { onChanged.current = changed; }, [changed]);
  const current = run?.scope === scope ? run.value : undefined;
  const latestRunId = current?.id;

  // Status and navigation start concurrently. Consume each status once, only
  // after the corresponding overview arrives. A newer workspace can have been
  // committed between the two reads, even before the first poll was started.
  useEffect(() => {
    if (!checkpoint || navigation?.phase === "loading") return;
    setCheckpoint(undefined);
    if (checkpoint.scope === scope && navigation?.phase === "ready" &&
        navigation.data.analysis_set_id === analysis && navigation.snapshot !== checkpoint.snapshot) onChanged.current();
  }, [checkpoint, scope, navigation, analysis]);

  useEffect(() => () => {
    controller.current?.abort();
    controller.current = undefined;
  }, [scope]);

  function observed() {
    if (observation.current.scope !== scope) observation.current = { scope, firstStatus: true };
    return observation.current;
  }

  function refreshGraphs(delivery: string) {
    if (!handled.current.has(delivery)) {
      handled.current.add(delivery);
      onChanged.current();
    }
  }

  function refreshIfInitialUpdateIsNew(snapshot: typeof observation.current) {
    if (snapshot.initialDelivery && snapshot.initialSequence !== undefined && snapshot.readSequence !== undefined
      && snapshot.initialSequence > snapshot.readSequence) {
      refreshGraphs(snapshot.initialDelivery);
    }
  }

  function observeRead(sequence: number) {
    if (!scope) return;
    const snapshot = observed();
    snapshot.readSequence = Math.min(sequence, snapshot.readSequence ?? sequence);
    refreshIfInitialUpdateIsNew(snapshot);
  }

  function receive(value: GraphAutoRun | null, passive = false, writtenSequence?: number) {
    const snapshot = observed();
    const firstStatus = snapshot.firstStatus;
    snapshot.firstStatus = false;
    if (!value?.id) return;
    setCheckpoint(undefined);
    latest.current = { scope, value };
    setRun(latest.current);
    const delivery = `${scope}:${value.id}:${value.updates.map(({ revision_id }) => revision_id).join(",")}`;
    if (!value.updates.length || graphRunActive(value)) return;
    if (passive && firstStatus) {
      // An existing task is history unless it wrote after a snapshot already read by this view.
      snapshot.initialDelivery = delivery;
      snapshot.initialSequence = writtenSequence;
      refreshIfInitialUpdateIsNew(snapshot);
    } else if (!passive || delivery !== snapshot.initialDelivery) refreshGraphs(delivery);
  }

  useEffect(() => {
    if (!path) return;
    let resumed = false;
    const refresh = (fromVisibility = false) => {
      if (controller.current) return;
      const tracked = latest.current?.scope === scope ? latest.current.value : undefined;
      const active = graphRunActive(tracked);
      if (active && !pollingPaused.current) return;
      refreshRequest.current?.abort();
      const request = new AbortController();
      refreshRequest.current = request;
      const watchRun = active || (!compact && (tracked?.state === "preview_ready" || tracked?.analyze_only));
      const id = requestedRun || (watchRun ? tracked?.id : "");
      const brief = summary && !tracked && !id;
      const requestPath = id ? `${path}/${id}` : `${path}?analysis_set_id=${encodeURIComponent(analysis)}`;
      void apiPage<GraphAutoRun | null>(requestPath, {
        signal: request.signal, cache: "no-store",
        headers: brief ? { Prefer: "return=receipt-summary" } : compact && !id ? { Prefer: "return=minimal" } : undefined,
      }).then(({ data: value, meta }) => {
        if (request.signal.aborted) return;
        if ((compact || brief) && !id && !value?.id && typeof meta.graph_snapshot === "string") {
          if (brief) setHistory(meta.graph_receipt_available ? scope : "");
          setCheckpoint({ scope, snapshot: meta.graph_snapshot });
          return;
        }
        receive(value, true, typeof meta.graph_updates_sequence === "number" ? meta.graph_updates_sequence : undefined);
        if (includeReceipt && !id && typeof meta.graph_snapshot === "string") {
          setCheckpoint({ scope, snapshot: meta.graph_snapshot });
        }
        setFailure(undefined);
        if (active && pollingPaused.current && graphRunActive(value ?? undefined)) setPollRetry((retry) => retry + 1);
      }).catch(() => {
        if (!request.signal.aborted && fromVisibility) onChanged.current();
        if (!request.signal.aborted && opened === scope && !tracked) {
          setFailure({ scope, message: "读取图谱更新回执失败，请重试。" });
          setOpened("");
        }
      });
    };
    refresh();
    const focus = () => { if (!resumed && !document.hidden) refresh(); };
    const visible = () => {
      if (document.hidden || !includeReceipt) return;
      resumed = true;
      refresh(true);
      window.clearTimeout(timer);
      timer = window.setTimeout(() => { resumed = false; }, 150);
    };
    let timer: number | undefined;
    window.addEventListener("focus", focus);
    document.addEventListener("visibilitychange", visible);
    return () => {
      window.clearTimeout(timer);
      refreshRequest.current?.abort();
      window.removeEventListener("focus", focus);
      document.removeEventListener("visibilitychange", visible);
    };
  // Scope includes the request identity. The current callback is read through a ref.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope, compact, includeReceipt, summary]);

  useEffect(() => {
    if (!path || !latestRunId || !graphRunActive(current)) return;
    const request = new AbortController();
    const generation = submission.current;
    pollingPaused.current = false;
    let timer: number;
    let consecutiveErrors = 0;
    let loading = false;
    let repeat = true;
    const poll = async () => {
      if (document.hidden || loading || !repeat || request.signal.aborted || generation !== submission.current) return;
      loading = true;
      try {
        const value = await api<GraphAutoRun>(`${path}/${latestRunId}`, { signal: request.signal });
        if (!request.signal.aborted && generation === submission.current) {
          consecutiveErrors = 0;
          receive(value);
          setFailure(undefined);
          repeat = graphRunActive(value);
        }
      } catch (error) {
        if (!request.signal.aborted && generation === submission.current) {
          setFailure({ scope, message: error instanceof Error ? error.message : "读取进度失败。" });
          consecutiveErrors += 1;
          repeat = consecutiveErrors < 4 && !(error instanceof ApiError && error.status < 500);
        }
      }
      loading = false;
      if (request.signal.aborted || generation !== submission.current) return;
      if (!repeat) pollingPaused.current = consecutiveErrors > 0;
      else if (!document.hidden) timer = window.setTimeout(poll, 1500 * 2 ** consecutiveErrors);
    };
    const visibility = () => {
      window.clearTimeout(timer);
      if (!document.hidden) void poll();
    };
    if (!document.hidden) timer = window.setTimeout(poll, 1500);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibility);
      request.abort();
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope, latestRunId, current?.state, pollRetry]);

  async function submit(endpoint: string, body: unknown, allowActive = false, save = false, failureMessage?: string) {
    if (!path || controller.current) return;
    const tracked = latest.current?.scope === scope ? latest.current.value : undefined;
    if (!allowActive && graphRunActive(tracked)) return;
    refreshRequest.current?.abort();
    submission.current += 1;
    const request = new AbortController();
    controller.current = request;
    if (save) setSaving(scope);
    else setSending(scope);
    setFailure(undefined);
    try {
      const value = await api<GraphAutoRun>(endpoint, {
        ...mutation("POST", body), signal: request.signal,
      });
      if (!request.signal.aborted) {
        receive(value);
        if (graphRunActive(value) && value.id === tracked?.id) setPollRetry((retry) => retry + 1);
        return value;
      }
    } catch (error) {
      if (!request.signal.aborted) setFailure({ scope, message: error instanceof Error ? error.message
        : failureMessage ?? (save ? "暂时无法保存所选图谱。" : "暂时无法开始分析。") });
    } finally {
      if (controller.current === request) {
        controller.current = undefined;
        setSending("");
        setSaving("");
      }
    }
  }

  const analyze = async (graphKeys: string[]) => {
    const value = await submit(path, {
      analysis_set_id: analysis, source: "reassess", graph_keys: graphKeys, analyze_only: true,
    });
    if (value) setStartedAnalysis({ scope, id: value.id });
  };
  const startPreviews = async (graphKeys: string[]) => (await submit(path, {
    analysis_set_id: analysis, source: "reassess", graph_keys: graphKeys, preview: true,
  }, false, false, "暂时无法开始生成图谱预览。"))?.id;
  const startSupplement = (release?: string) => submit(path, {
    analysis_set_id: analysis, source: "supplement", source_release_id: release,
  }, true);
  const resolve = (choice: string, option: string) => {
    if (current) void submit(`${path}/${current.id}/resolve`, { choice_id: choice, option });
  };

  const savePreviews = (ids: string[], reviewed: string[] = []) => current
    ? submit(`${path}/${current.id}/previews/save`, {
      preview_ids: ids, ...(reviewed.length ? { reviewed_preview_ids: reviewed } : {}),
    }, false, true)
    : Promise.resolve(undefined);

  const loadReceipt = summary && history === scope && !current ? () => setOpened(scope) : undefined;
  return { loadReceipt, run: current, error: failure?.scope === scope ? failure.message : undefined,
    startedAnalysisId: startedAnalysis?.scope === scope ? startedAnalysis.id : undefined,
    pending: sending === scope && !!controller.current, saving: saving === scope && !!controller.current,
    analyze, startSupplement, startPreviews, resolve, savePreviews, observeRead };
}
