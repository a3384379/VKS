import { useMemo, useEffect, useRef, useState } from "react";
import { ApiError, api, apiPage } from "../../web/src/api";
import type { Route } from "./studioNavigation";

type EvidenceKeys = { evidence_keys: string[] };

export type GraphEvidence = {
  document_id?: string;
  excerpt?: (release: string) => Promise<GraphExcerptData>;
  key: string;
  label: string;
  document_label: string;
  claim: string;
  document_revision_id: string;
  section_revision_id: string;
};

export type GraphPagePosition = {
  release_id: string; package_id: string; sha256: string; format: string; route: string; frame_path: string[];
};

export type GraphPrototype = {
  position?: GraphPagePosition;
  label: string;
  package_key: string;
  page_ref?: string;
  binding_id?: string;
};

type GraphExcerptData = {
  document_id: string; document_revision_id: string; section_revision_id: string;
  markdown: string; next_offset: number | null;
};

// Short-lived and local to the mounted graph, never shared between accounts.
export function graphExcerpts(project: string) {
  const reads = new Map<string, { at: number; promise: Promise<GraphExcerptData> }>();
  return (source: GraphEvidence, release: string) => {
    const key = [release, source.document_id, source.document_revision_id, source.section_revision_id].join(":");
    const prior = reads.get(key);
    if (prior && performance.now() - prior.at < 30000) return prior.promise;
    const query = new URLSearchParams({
      release_id: release, section_revision_id: source.section_revision_id, max_chars: "30000",
    });
    const path = `/api/v5/projects/${encodeURIComponent(project)}/documents/${encodeURIComponent(source.document_id!)}/excerpt?${query}`;
    const promise = api<GraphExcerptData>(path).then(row => {
      if (row.document_id !== source.document_id || row.document_revision_id !== source.document_revision_id ||
          row.section_revision_id !== source.section_revision_id) throw new Error("保存版章节与引用不一致。");
      return row;
    });
    reads.delete(key);
    if (reads.size >= 12) reads.delete(reads.keys().next().value!);
    reads.set(key, { at: performance.now(), promise });
    void promise.catch(() => { if (reads.get(key)?.promise === promise) reads.delete(key); });
    return promise;
  };
}

export type GraphMenu = {
  label: string;
  package_key: string;
  page_ref: string;
};

export type GraphSummary = {
  initial_scene?: GraphScenario;
  graph_key: string;
  title: string;
  release_id?: string;
  release_no?: string;
  analysis_set_id?: string;
  menu: GraphMenu;
  default_scenario_key?: string;
  scenarios: { key: string; label: string }[];
  source_release_id?: string;
};

export type GraphStep = EvidenceKeys & {
  knowledge?: { kind: "purpose" | "precondition" | "rule" | "input" | "output" | "exception" | "permission" | "idempotency"; text: string; condition?: string; evidence_key: string }[];

  key: string;
  module_key: string;
  label: string;
  action: string;
};

export type GraphTransition = EvidenceKeys & {
  key: string;
  from_step: string;
  to_step: string;
  kind: "next" | "conditional" | "async" | "check" | "retry";
  condition: string;
  outcome: string;
};

export type GraphEffect = EvidenceKeys & {
  display_label?: string;
  display_note?: string;
  key: string;
  step_key: string;
  object_key: string;
  operation: "read" | "create" | "update" | "derive" | "delete";
  field?: string;
  timing: string;
  condition: string;
  before: string;
  after: string;
};

export type GraphImpact = EvidenceKeys & {
  display_note?: string;
  key: string;
  scenario_key: string;
  source_step_key: string;
  source_effect_keys: string[];
  target_graph_key: string;
  target_scenario_key: string;
  target_label: string;
  kind: "handoff" | "report_metric";
  label: string;
  condition: string;
  basis: string;
  timing: string;
  status: "documented" | "needs_confirmation";
};

export type GraphScenario = {
  key: string;
  label: string;
  applicability: string;
  start_step: string;
  terminal_steps: string[];
  main_path: string[];
  modules: {
    key: string;
    label: string;
    kind: "menu" | "service" | "external";
    prototype_refs: GraphPrototype[];
  }[];
  steps: GraphStep[];
  transitions: GraphTransition[];
  data_objects: { key: string; label: string; correlation_keys: string[] }[];
  effects: GraphEffect[];
  impacts?: GraphImpact[];
  evidence: GraphEvidence[];
  gaps: { key?: string; target_key: string; question: string; missing_evidence: string; status?: GraphGapStatus }[];
};

export function graphTransitionCondition(condition: string) {
  return condition.trim().replace(/^[0-9]{1,9}[.)][ \t]+/u, "");
}

export function primaryGraphDocuments(evidence: GraphEvidence[]) {
  const documents = new Set<string>();
  return evidence.filter((source) => {
    if (documents.has(source.document_revision_id) || documents.size >= 3) return false;
    documents.add(source.document_revision_id);
    return true;
  });
}

export type GraphScope = { release_id: string } | { analysis_set_id: string };

export type GraphViewport = { x: number; y: number; zoom: number };

export type GraphReadPosition = {
  scrollTop: number;
  graphPath?: string;
  sceneKey?: string;
  viewport?: GraphViewport;
  viewportShowsImpacts?: boolean;
  readingMode?: "canvas" | "list";
  showImpacts?: boolean;
};

export type GraphGenerationAvailability = {
  execution_mode?: "foreground" | "background";
  can_generate: boolean;
  reason?: string;
  release_id?: string;
  release_no?: string;
  has_existing_graph: boolean;
};

export type GraphGenerationPreview = {
  adjusted?: boolean;
  stale?: boolean;
  preview_id: string;
  release_id: string;
  release_no: string;
  title: string;
  scenarios: { key: string; label: string; main_path: string[] }[];
  detail: GraphScenario[];
  step_count: number;
  gaps: { question: string; missing_evidence: string }[];
  has_existing_graph: boolean;
  added_scenario_keys?: string[];
};

export type SavedGraph = {
  graph_key: string;
  release_id: string;
  release_no: string;
  scenario_key?: string;
  analysis_set_id?: string;
};

export type GraphGapLocation = {
  scenario_key: string;
  scenario_label: string;
  step_key?: string;
  edge_key?: string;
  effect_key?: string;
  impact_key?: string;
};

export type GraphGapStatus = "未补资料" | "待验证" | "待补资料" | "已核实";

type ConflictSource = {
  text: string;
  condition: string;
  actor: string;
  operation: string;
  evidence_key?: string | null;
  target_path?: string | null;
  document_revision_id?: string | null;
  section_revision_id?: string | null;
};

export type GraphGapItem = {
  review_conflict?: { cited: ConflictSource; opposing: ConflictSource };
  review_history?: {
    change: "scope_changed" | "proof_changed" | "reassessed";
    recorded_at: string;
    answerability: "answerable" | "insufficient" | "conflicting" | "unknown";
    first_issue?: string | null;
  }[];
  review_receipt?: { first_issue?: string; outcome?: string };
  first_issue?: string;
  progress_note?: string;
  review_detail?: string;
  review_hold?: "uncertain_send" | "unknown_scope" | "inflight";
  review_notice?: string;
  verification_evidence?: (GraphEvidence & { citation_id?: string })[];
  gap_id?: string;
  review_reason?: "scope_changed" | "proof_changed" | "missing_answer" | "conflicting_proofs" | "undetermined";
  auto_updated?: boolean;
  key: string;
  target_key: string;
  target_kind: "graph" | "scenario" | "module" | "step" | "transition" | "data_object" | "effect" | "impact";
  target_label: string;
  question: string;
  missing_evidence: string;
  status?: GraphGapStatus;
  assessment_state?: {
    assessment_id: string | null;
    stale_reasons?: ("question_changed" | "review_inputs_expanded" | "history_only" | "assessment_input_changed" | "evidence_changed" | "model_changed" | "model_unavailable")[];
    origin: "service_model" | "external_agent" | "manual" | "legacy";
    answerability: "answerable" | "insufficient" | "conflicting" | "unknown";
    validity: "current" | "stale" | "unavailable" | "unknown";
  };
  locations: GraphGapLocation[];
  evidence: GraphEvidence[];
};

export type GraphMenuGroup = { key: string; label: string; order: number };

export type GraphGapModule = {
  dependency_status?: "current" | "changed" | "unknown";
  graph_key: string;
  module_label: string;
  menu_group?: GraphMenuGroup | null;
  menu_order?: number | null;
  menu: GraphMenu;
  has_graph: boolean;
  release_id?: string;
  release_no?: string;
  source_release_id?: string;
  source_release_no?: string;
  checklist_release_id?: string;
  checklist_release_no?: string;
  scenarios: { key: string; label: string }[];
  gaps: GraphGapItem[];
  open_gap_count?: number;
};

export type ReviewDiagnostic = {
  coverage_issue?: string;
  missing_checks?: string[];
  selected_references?: { chapter: string; evidence?: string }[];
};

export type GraphGapOverview = {
  operation_status?: {
    status?: string; next_action?: string; effective_now?: boolean; scope_match?: boolean;
    safe_to_retry?: boolean; result_persisted?: boolean; model_request_sent?: boolean | null;
    resume_gap_ids?: string[];
    policy_match?: boolean;
    isolated_gap_ids?: string[];
    isolated_resume_token?: string;
    recoverable_attempt_ids?: string[];
    disposition?: string;
    isolation?: "question_only" | "check_scope";
    usage_attempts?: Array<{
      disposition?: string;
      provider_usage?: { input_tokens: number; output_tokens: number; request_id: string };
      attempt_id: string; gap_id: string; phase: "original" | "correction";
      attempt_state: string; usage_basis: "actual" | "estimated" | "not_sent" | "unknown";
      input_tokens?: number; output_tokens?: number; budget_tokens?: number;
    }>;
    gap_blockers?: Record<string, string>;
    citation_diagnostics?: Record<string, ReviewDiagnostic>;
    operation_id: string; recovery_state?: string; resume_token?: string; retry_after_seconds?: number;
  };
  analysis_set_id?: string;
  release_id?: string;
  release_no?: string;
  module_count: number;
  available_count: number;
  gap_count: number;
  closed_gap_count?: number;
  modules: GraphGapModule[];
  versioned?: boolean;
  can_analyze?: boolean;
  can_replay?: boolean;
};

type GraphEntry = {
  eligible: boolean;
  graph_key?: string;
  release_id?: string;
  analysis_set_id?: string;
  menu?: GraphMenu;
};

export type GraphResult<T> =
  | { phase: "loading" | "unavailable" | "failed" }
  | { phase: "ready"; data: T; inspection?: import("./GraphInspection").InspectionRow[]; snapshot?: string };

export const graphEndpoint = (project: string) =>
  `/api/v3/projects/${encodeURIComponent(project)}/business-graphs`;

export function graphOverviewPath(project: string, scope: GraphScope, summary = false) {
  if (!project || !("release_id" in scope ? scope.release_id : scope.analysis_set_id)) return "";
  const query = new URLSearchParams(scope);
  if (summary) query.set("summary", "true");
  return `${graphEndpoint(project)}/gaps/overview?${query}`;
}

type GraphModuleMatch = {
  module: GraphGapModule;
  scenes: GraphGapModule["scenarios"];
  scenario?: string;
};

export function matchGraphModules(modules: GraphGapModule[], query: string) {
  const normalize = (value: string) => value.normalize("NFKC").toLowerCase();
  const terms = normalize(query).trim().split(/\s+/).filter(Boolean);
  const matches = (value: string) => {
    const searchable = normalize(value);
    return terms.every((term) => searchable.includes(term));
  };
  return modules.flatMap<GraphModuleMatch>((module) => {
    const identity = [module.menu_group?.label, module.module_label].filter(Boolean).join(" ");
    if (matches(identity)) return [{ module, scenes: module.scenarios }];
    const scenes = module.scenarios.filter((scene) => matches(`${identity} ${scene.label}`));
    return scenes.length ? [{ module, scenes, scenario: scenes.length === 1 ? scenes[0].key : undefined }] : [];
  });
}

export function groupGraphModules<Row extends { module: GraphGapModule }>(rows: Row[]) {
  const groups = new Map<string, { group: GraphMenuGroup | null; rows: Row[] }>();
  for (const row of rows) {
    const group = row.module.menu_group || null;
    const key = group?.key ?? "";
    const existing = groups.get(key);
    if (existing) existing.rows.push(row);
    else groups.set(key, { group, rows: [row] });
  }
  // Stable sort preserves the API order for older modules with no menu metadata.
  const unranked = Number.MAX_SAFE_INTEGER;
  const ordered = [...groups.values()].sort((a, b) => (a.group?.order ?? unranked) - (b.group?.order ?? unranked));
  for (const group of ordered) {
    group.rows.sort((a, b) => (a.module.menu_order ?? unranked) - (b.module.menu_order ?? unranked));
  }
  return ordered;
}

export function graphDestination(
  overview: GraphGapOverview,
  module: GraphGapModule,
  scenario?: string,
): Partial<Route> {
  const release = (overview.versioned ? overview.release_id : module.release_id || overview.release_id) || "";
  return {
    view: "business-graph",
    release,
    analysis: release ? "" : overview.analysis_set_id || "",
    graph: module.graph_key,
    package: module.menu.package_key,
    scenario: scenario || "",
    panel: "flow",
    step: "",
    edge: "",
    effect: "",
    impact: "",
  };
}

// Shared only by a mounted graph reader. A foreground click can take
// ownership of a pending idle read without issuing a second request.
export function graphReads<T>() {
  const ready = new Map<string, GraphResult<T>>();
  const pending = new Map<string, {
    controller: AbortController;
    promise: ReturnType<typeof apiPage<T>>;
    readers: number;
  }>();
  function subscribe(path: string, receive: (result: GraphResult<T>, sequence?: number) => void) {
    const cached = ready.get(path);
    if (cached) {
      receive(cached);
      return;
    }
    let entry = pending.get(path);
    if (!entry) {
      const controller = new AbortController();
      const promise = apiPage<T>(path, { cache: "no-store", signal: controller.signal });
      entry = { controller, promise, readers: 0 };
      pending.set(path, entry);
    }
    const active = entry;
    active.readers++;
    let released = false;
    const finish = () => {
      if (pending.get(path) === active) pending.delete(path);
    };
    void active.promise.then(({ data, meta }) => {
      finish();
      if (released) return;
      const result: GraphResult<T> = { phase: "ready", data,
        snapshot: typeof meta.graph_snapshot === "string" ? meta.graph_snapshot : undefined };
      if (ready.size >= 32 && !ready.has(path)) ready.delete(ready.keys().next().value!);
      ready.set(path, result);
      receive(result, typeof meta.graph_read_sequence === "number" ? meta.graph_read_sequence : undefined);
    }, (error: unknown) => {
      finish();
      if (!released) receive({ phase: error instanceof ApiError && [403, 404].includes(error.status)
        ? "unavailable" : "failed" });
    });
    return () => {
      released = true;
      active.readers--;
      queueMicrotask(() => {
        if (!active.readers && pending.get(path) === active) {
          finish();
          active.controller.abort();
        }
      });
    };
  }
  return { subscribe, ready };
}

export function useGraphResource<T>(
  path: string,
  retry: string | number = 0,
  backgroundRevision: number | string = 0,
  onRead?: (sequence: number) => void,
  cacheScope?: string | ReturnType<typeof graphReads<T>>,
  adjacent = "",
  includeInspection = false,
): GraphResult<T> {
  // Paths include graph and revision. Scope and refresh changes evict the whole reader.
  const cache = useMemo(() => typeof cacheScope === "string" ? graphReads<T>() : cacheScope,
    [cacheScope, retry, backgroundRevision]);
  const read = useRef(onRead);
  useEffect(() => { read.current = onRead; }, [onRead]);
  const [request, setRequest] = useState<{
    path: string;
    retry: string | number;
    result: GraphResult<T>;
  }>({ path, retry, result: { phase: "loading" } });
  // A background revision revalidates the current resource without clearing it.
  const current = request.path === path && request.retry === retry;
  if (!current) setRequest({ path, retry, result: { phase: "loading" } });
  useEffect(() => {
    if (!path) return;
    if (cache) return cache.subscribe(path, (result, sequence) => {
      setRequest({ path, retry, result });
      if (sequence !== undefined) read.current?.(sequence);
    });
    const controller = new AbortController();
    const resolve = (result: GraphResult<T>) => {
      if (controller.signal.aborted) return;
      setRequest((previous) =>
        previous.path === path && previous.retry === retry
          ? { path, retry, result }
          : previous,
      );
    };
    void apiPage<T>(path, { cache: "no-store", signal: controller.signal,
      headers: includeInspection ? { Prefer: "include-inspection" } : undefined })
      .then(({ data, meta }) => {
        const report = meta.inspection as { modules?: import("./GraphInspection").InspectionRow[] } | undefined;
        resolve({ phase: "ready", data, inspection: includeInspection ? report?.modules : undefined, snapshot: typeof meta.graph_snapshot === "string" ? meta.graph_snapshot : undefined });
        if (!controller.signal.aborted && typeof meta.graph_read_sequence === "number") {
          read.current?.(meta.graph_read_sequence);
        }
      })
      .catch((error: unknown) => {
        const unavailable =
          error instanceof ApiError && [403, 404].includes(error.status);
        resolve({ phase: unavailable ? "unavailable" : "failed" });
      });
    return () => controller.abort();
  }, [path, retry, backgroundRevision, cache]);
  const settled = current && request.result.phase === "ready";
  useEffect(() => {
    if (!settled || !cache || !adjacent || cache.ready.has(adjacent) || document.hidden) return;
    const connection = (navigator as Navigator & { connection?: { saveData?: boolean; effectiveType?: string } }).connection;
    if (connection?.saveData || connection?.effectiveType?.includes("2g")) return;
    let release: (() => void) | undefined;
    let idle: number | undefined;
    const load = () => {
      if (!document.hidden) release = cache.subscribe(adjacent, () => {});
    };
    const timer = window.setTimeout(() => {
      if (window.requestIdleCallback) idle = window.requestIdleCallback(load);
      else load();
    }, 750);
    return () => {
      clearTimeout(timer);
      if (idle !== undefined) window.cancelIdleCallback(idle);
      release?.();
    };
  }, [cache, adjacent, settled]);
  return current ? request.result : { phase: "loading" };
}

export function useBusinessGraphEntry(
  project: string,
  release: string,
  analysis: string,
  packageKey: string,
  position?: { route: string; frame_path: string[]; state: string } | null,
  runtimeInstance = "",
) {
  const path =
    project &&
    (release || analysis) &&
    packageKey &&
    position &&
    position.state === "" &&
    typeof position.route === "string" &&
    position.route.startsWith("/") &&
    position.route.length <= 1000 &&
    Array.isArray(position.frame_path) &&
    position.frame_path.length <= 8 &&
    position.frame_path.every(
      (frame) =>
        typeof frame === "string" && frame.length > 0 && frame.length <= 160,
    )
      ? `${graphEndpoint(project)}/entry?${new URLSearchParams({
          ...(release ? { release_id: release } : { analysis_set_id: analysis }),
          package_key: packageKey,
          route: position.route,
          frame_path: JSON.stringify(position.frame_path),
        })}`
      : "";
  // Reusing a position string from a replaced runtime requires a fresh read.
  const result = useGraphResource<GraphEntry>(path, runtimeInstance);
  return result.phase === "ready" &&
    result.data.eligible &&
    (release ? result.data.release_id === release : result.data.analysis_set_id === analysis && !!result.data.menu) &&
    result.data.graph_key
    ? result.data
    : undefined;
}
