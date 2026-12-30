import { useCallback, useEffect, useRef, useState } from "react";
import { VERSION_DOMAINS, type VersionHistoryDomain } from "./versionDomains";

const fields = [
  "project",
  "analysis",
  "release",
  "view",
  "doc",
  "doc_directory",
  "section",
  "binding",
  "package",
  "book",
  "reader",
  "review",
  "page_ref",
  "reference_tab",
  "reference_document",
  "reference_problem",
  "graph",
  "graph_job",
  "graph_revision",
  "graph_tab",
  "graph_run",
  "graph_diagnostic",
  "graph_update",
  "scenario",
  "panel",
  "step",
  "edge",
  "effect",
  "impact",
  "knowledge_tab",
  "version_tab",
  "selected_commit",
  "selected_release",
  "from_commit",
  "to_commit",
  "from_release",
  "to_release",
  "compare_offset",
  "version_read",
  "history_object",
  "history_domain",
  "integration_tab",
  "integration_record",
  "integration_revision",
  "integration_client",
  "integration_profile",
  "integration_tool_profile",
  "integration_tool",
] as const;
const views = ["dashboard", "prototype", "prototypes", "documents", "projects", "materials", "links", "ai", "business-graph", "business-graphs", "knowledge-workbench", "versions", "storage", "integrations"];
export const knowledgeTabs = ["maintenance", "directory"] as const;
export type KnowledgeTab = (typeof knowledgeTabs)[number];
const versionFields = ["version_tab", "selected_commit", "selected_release", "from_commit", "to_commit", "from_release", "to_release", "compare_offset", "version_read", "history_object", "history_domain"] as const;
const versionTabs = ["history", "changes", "compare"];
export type HistoryDomain = VersionHistoryDomain;
const referenceTabs = ["prototype", "documents", "check", "graph-gaps"];
const readers = ["auto", "standard", "source", "original", "handbook"];
export const graphPanels = ["flow", "impact", "data"] as const;
export type GraphPanel = (typeof graphPanels)[number];
const graphSelection = ["step", "edge", "effect", "impact"] as const;
const integrationFields = ["integration_tab", "integration_record", "integration_revision", "integration_client", "integration_profile", "integration_tool", "integration_tool_profile"] as const;
const toolProfiles = ["full", "requirements-readonly", "site", "sidebar", "offline", "baseline"];
const integrationTabs = ["overview", "catalog", "clients", "requests", "sync"];
const graphFields = ["graph", "graph_job", "graph_revision", "scenario", "panel", ...graphSelection] as const;
const referenceFields = ["reference_tab", "reference_document", "reference_problem"] as const;
const graphDirectoryExcludedFields = ["doc", "section", "binding", "package", "book", "reader", "review", "page_ref", ...referenceFields] as const;
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const reference = /^[a-zA-Z0-9_-]{1,128}$/;
const graphKey = /^[a-z][a-z0-9_-]{0,95}$/;
const graphHistoryReference = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}_[a-z][a-z0-9_-]{0,95}$/;

export type Route = Record<(typeof fields)[number], string>;
export const graphManagementView = (route: Route) => route.view === "links" && route.reference_tab === "graph-gaps";
export const graphGapsView = (route: Route) => graphManagementView(route) && !route.graph_tab;
const taskGraphView = (route: Route) => route.view === "business-graph" && !!route.graph_revision && !!route.analysis;
export type NavigationStatus = {
  phase: "loading" | "runtime" | "locating" | "located" | "degraded" | "failed";
  message: string;
};

function storageRoute(route: Route) {
  for (const field of fields) {
    if (field !== "project" && field !== "analysis" && field !== "release") route[field] = "";
  }
  route.view = "storage";
}

export function parseStudioRoute(hash: string): { route: Route; invalid: boolean } {
  const encoded = hash.replace(/^#/, "");
  const params = new URLSearchParams(encoded.length <= 4096 ? encoded : "");
  const route = Object.fromEntries(fields.map((key) => [key, params.get(key) || ""])) as Route;
  if (route.view === "knowledge-workbench" && ["", "changes", "library"].includes(route.knowledge_tab)) route.knowledge_tab = "maintenance";
  const storageTab = route.view === "versions" && route.version_tab === "storage";
  const hasTarget = !!(route.doc || route.binding || route.package || route.book || route.review || route.reference_document || route.reference_problem);
  const graphView = route.view === "business-graph";
  const directoryView = route.view === "business-graphs" || route.view === "prototypes";
  const selected = graphSelection.filter((field) => route[field]);
  const invalid =
    encoded.length > 4096 ||
    [...params].some(([key, value]) =>
      !fields.includes(key as keyof Route) ||
      params.getAll(key).length !== 1 ||
      (value !== "" && !reference.test(value) && !(key === "history_object" && graphHistoryReference.test(value))),
    ) ||
    (!!route.view && !views.includes(route.view)) ||
    (route.view !== "integrations" && integrationFields.some((field) => !!route[field])) ||
    (!!route.integration_revision && (route.integration_tab !== "sync" ||
      !uuid.test(route.integration_revision) || !uuid.test(route.integration_record))) ||
    (!!route.graph_tab && !(route.view === "business-graphs" && route.graph_tab === "directory") &&
      (!(route.view === "business-graphs" || graphManagementView(route)) || !["progress", "records"].includes(route.graph_tab))) ||
    (!!route.graph_run && (!(route.view === "business-graphs" || graphManagementView(route) && route.graph_tab === "records") ||
      !route.analysis || !uuid.test(route.graph_run))) ||
    (!!route.graph_update && (!(graphGapsView(route) || route.view === "business-graphs" || taskGraphView(route)) ||
      !route.analysis || !uuid.test(route.graph_update))) ||
    (!!route.graph_diagnostic && route.graph_diagnostic !== "1") ||
    (!!route.graph_revision && (!(route.release || taskGraphView(route) && route.graph_update) ||
      !!route.graph_job || !uuid.test(route.graph_revision))) ||
    (!!route.integration_tab && !integrationTabs.includes(route.integration_tab)) ||
    (!!route.integration_profile && !toolProfiles.includes(route.integration_profile)) ||
    (!!route.integration_tool_profile && (!route.integration_tool || !toolProfiles.includes(route.integration_tool_profile))) ||
    (route.view !== "versions" && versionFields.some((key) => !!route[key])) ||
    (!!route.version_tab && !storageTab && !versionTabs.includes(route.version_tab)) ||
    (!!route.history_domain && route.history_domain !== "document_packages" &&
      !VERSION_DOMAINS.some((domain) => domain === route.history_domain)) ||
    (!!route.selected_commit && !!route.selected_release) ||
    (!!route.from_commit && !!route.from_release) ||
    (!!route.to_commit && !!route.to_release) ||
    (!!(route.from_commit || route.from_release) !== !!(route.to_commit || route.to_release)) ||
    (!!(route.from_commit || route.from_release) && route.version_tab !== "compare") ||
    (!!route.compare_offset && (
      route.version_tab !== "compare" || !(route.from_commit || route.from_release) ||
      !/^(?:0|[1-9][0-9]{0,5})$/.test(route.compare_offset) || Number(route.compare_offset) > 500_000
    )) ||
    (!!route.version_read && (route.version_read !== "yes" || !(route.selected_commit || route.selected_release))) ||
    (!!route.reader && !readers.includes(route.reader)) ||
    (!!route.doc_directory && (route.view !== "documents" || route.doc_directory !== "all")) ||
    (!!route.knowledge_tab && (route.view !== "knowledge-workbench" ||
      !knowledgeTabs.some((tab) => tab === route.knowledge_tab))) ||
    ((route.view === "knowledge-workbench" || route.view === "dashboard") && graphDirectoryExcludedFields.some((field) => !!route[field])) ||
    (!!route.reference_tab && !referenceTabs.includes(route.reference_tab)) ||
    (graphView && referenceFields.some((field) => !!route[field])) ||
    (!!route.reference_problem && (!route.reference_document || route.reference_tab !== "check")) ||
    (graphView && (!route.project || !(route.release || route.analysis) || !route.graph ||
      !!(route.doc || route.binding || route.book || route.reader || route.review || route.page_ref) ||
      [route.graph, route.scenario, ...selected.map((field) => route[field])].some((key) => key && !graphKey.test(key)) ||
      (!!route.panel && !graphPanels.some((panel) => panel === route.panel)) ||
      selected.length > 1 || !!(selected.length && !route.scenario))) ||
    (!graphView && graphFields.some((field) => !!route[field])) ||
    (!!route.graph_job && !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(route.graph_job)) ||
    (directoryView && graphDirectoryExcludedFields.some((field) => !!route[field])) ||
    !!(route.analysis && route.release) ||
    !!(route.binding && route.page_ref) ||
    !!(route.section && !route.doc) ||
    !!(route.page_ref && (!route.package || !/^[a-f0-9]{64}$/.test(route.page_ref))) ||
    (!route.project && !!(route.analysis || route.release || hasTarget)) ||
    (hasTarget && !(route.analysis || route.release));
  if (!invalid && (storageTab || route.view === "storage")) storageRoute(route);
  if (!invalid && route.view === "business-graphs") {
    if (route.graph_tab === "directory") route.graph_tab = "";
    if (route.graph_update || route.graph_run || route.graph_diagnostic === "1" ||
        ["progress", "records"].includes(route.graph_tab)) {
      route.view = "links";
      route.reference_tab = "graph-gaps";
      route.graph_tab = route.graph_update ? "" : route.graph_run ? "records" : route.graph_tab;
      if (route.graph_update) route.graph_run = "";
    }
  }
  return { route, invalid };
}

export const getRoute = () => parseStudioRoute(location.hash).route;

export const graphDiagnostics = (route: Route) =>
  route.graph_diagnostic === "1" || new URLSearchParams(location.search).get("graph_diagnostic") === "1";

export const sameWorkspace = (a: Route, b: Route) =>
  a.project === b.project && a.analysis === b.analysis && a.release === b.release;

type ReturnLocation = {
  route: Route;
  state: Record<string, unknown>;
  linkedGraph?: Pick<Route, "graph" | "release" | "analysis">;
  linkedDocument?: { revision: string; release: string };
};

function canReturn(origin: ReturnLocation, destination: Route) {
  if (sameWorkspace(origin.route, destination)) return true;
  if (origin.route.project !== destination.project) return false;
  if (destination.view === "business-graph") {
    return (!!destination.graph_revision || graphManagementView(origin.route) || ["business-graphs", "business-graph", "documents", "integrations"].includes(origin.route.view) ||
      origin.route.view === "prototype" && !!origin.route.analysis) &&
      origin.linkedGraph?.graph === destination.graph && origin.linkedGraph.release === destination.release &&
      origin.linkedGraph.analysis === destination.analysis;
  }
  return !!destination.release && destination.view === "documents" &&
    (origin.route.view === "business-graphs" || origin.route.view === "business-graph") &&
    origin.linkedDocument?.revision === destination.doc && origin.linkedDocument.release === destination.release;
}

function linkedGraphPosition(target: Partial<Route>): ReturnLocation["linkedGraph"] {
  if (target.graph && (target.release || target.analysis)) {
    return { graph: target.graph, release: target.release || "", analysis: target.analysis || "" };
  }
}

function routeHash(route: Partial<Route>) {
  // Keep the storage data loader isolated even when entered from version history.
  if (route.view === "storage") route = { ...route, view: "versions", version_tab: "storage" };
  return "#" + new URLSearchParams(
    fields.flatMap((key) => route[key] ? [[key, route[key]]] : []),
  ).toString();
}

function versionArea(route: Route) {
  return route.view === "versions" || route.view === "storage";
}

function readVersionHistoryOrigin(target: Route) {
  const saved = history.state?.vksVersionHistoryOrigin;
  if (!versionArea(target) || typeof saved?.hash !== "string") return undefined;
  const { route, invalid } = parseStudioRoute(saved.hash);
  if (invalid || route.project !== target.project || versionArea(route)) return undefined;
  return {
    route,
    label: typeof saved.label === "string" ? saved.label : undefined,
    state: saved.state && typeof saved.state === "object" ? saved.state as Record<string, unknown> : {},
  };
}

export function exactLocationUrl(route: Route, target: Partial<Route>) {
  const { project, release } = route;
  const url = new URL(location.pathname, location.origin);
  url.hash = routeHash({ project, release, ...target });
  return url.href;
}

function readLocation(generation: number) {
  const hash = location.hash;
  const parsed = parseStudioRoute(hash);
  const storedBinding = history.state?.vksPageBinding;
  const directory = history.state?.vksVersionDirectory === true;
  const external = history.state?.vksInternal !== true;
  const returnKey = history.state?.vksReturnKey || "";
  const fragment = history.state?.vksDocumentFragment?.anchor || "";
  const pageBinding =
    !parsed.route.binding && !parsed.route.page_ref &&
    typeof storedBinding === "string" && reference.test(storedBinding)
      ? storedBinding
      : "";
  return { ...parsed, hash, pageBinding, directory, external, returnKey, fragment, generation };
}

export function useStudioNavigation() {
  const [attempt, setAttempt] = useState(() => readLocation(0));
  const current = useRef(attempt);
  const returnLocations = useRef(new Map<string, ReturnLocation>());
  const rememberReturn = useCallback((origin: ReturnLocation) => {
    const key = crypto.randomUUID();
    returnLocations.current.set(key, origin);
    if (returnLocations.current.size > 64)
      returnLocations.current.delete(returnLocations.current.keys().next().value!);
    return key;
  }, []);
  const [result, setResult] = useState<(NavigationStatus & { generation: number }) | null>(null);
  const select = useCallback((force = false) => {
    const next = readLocation(current.current.generation + 1);
    if (!force && next.hash === current.current.hash &&
        next.pageBinding === current.current.pageBinding &&
        next.directory === current.current.directory &&
        next.returnKey === current.current.returnKey &&
        next.fragment === current.current.fragment &&
        next.external === current.current.external) return current.current.generation;
    current.current = next;
    setAttempt(next);
    return next.generation;
  }, []);
  useEffect(() => {
    const update = () => select();
    window.addEventListener("popstate", update);
    window.addEventListener("hashchange", update);
    return () => {
      window.removeEventListener("popstate", update);
      window.removeEventListener("hashchange", update);
    };
  }, [select]);
  useEffect(() => {
    if (attempt.invalid || location.hash !== attempt.hash ||
        !(attempt.route.view === "storage" || new URLSearchParams(attempt.hash.slice(1)).get("view") === "business-graphs")) return;
    const canonical = routeHash(attempt.route);
    if (attempt.hash !== canonical) {
      history.replaceState(history.state, "", canonical);
      select();
    }
  }, [attempt, select]);
  const navigate = useCallback((patch: Partial<Route>, replace = false, state: object = {}) => {
    const previous = getRoute();
    const next = { ...previous, ...patch };
    if (next.view === "storage") storageRoute(next);
    if (next.view === "business-graph" &&
        (previous.graph !== next.graph || previous.scenario !== next.scenario ||
         graphSelection.some((field) => field in patch))) {
      for (const field of graphSelection) next[field] = patch[field] || "";
      if (previous.graph !== next.graph) next.graph_job = patch.graph_job || "";
    }
    if (next.view === "business-graph")
      for (const field of referenceFields) next[field] = "";
    if (!graphManagementView(next) || !graphManagementView(previous) || !sameWorkspace(previous, next))
      next.graph_tab = patch.graph_tab || "";
    if (!graphManagementView(next) || next.graph_tab !== "records" || !graphManagementView(previous) || !sameWorkspace(previous, next))
      next.graph_run = patch.graph_run || "";
    if (previous.graph !== next.graph || !sameWorkspace(previous, next))
      next.graph_revision = patch.graph_revision || "";
    if (!(graphGapsView(next) || taskGraphView(next)) ||
        !sameWorkspace(previous, next) || previous.view !== next.view ||
        previous.reference_tab !== next.reference_tab || previous.graph_revision !== next.graph_revision)
      next.graph_update = patch.graph_update || "";
    if (next.view !== "business-graph")
      for (const field of graphFields) next[field] = "";
    if (next.view === "dashboard" || next.view === "business-graphs" || next.view === "prototypes" || next.view === "knowledge-workbench" || next.view === "integrations")
      for (const field of graphDirectoryExcludedFields) next[field] = "";
    if (next.integration_tab !== "catalog" || previous.integration_tool !== next.integration_tool)
      next.integration_tool_profile = patch.integration_tool_profile || "";
    if (previous.integration_record !== next.integration_record || previous.integration_tab !== next.integration_tab)
      next.integration_revision = patch.integration_revision || "";
    if (next.view !== "integrations" || previous.project !== next.project) {
      for (const field of integrationFields) next[field] = patch[field] || "";
    }
    if (next.view !== "knowledge-workbench") next.knowledge_tab = "";
    if (next.view !== "documents") next.doc_directory = "";
    if (next.view === "versions")
      for (const field of graphDirectoryExcludedFields) next[field] = "";
    if (next.view !== "versions" || previous.project !== next.project)
      for (const field of versionFields) next[field] = patch[field] || "";
    if (next.view !== "versions" || next.version_tab !== "compare") next.compare_offset = "";
    const sameScope = sameWorkspace(previous, next);
    // A graph may borrow a saved version to display its original evidence.
    // Remember the draft entry across refreshes and related source links.
    const graphFromDraft = next.view === "business-graph" && !!previous.analysis;
    const continueGraphReading = history.state?.vksDraftLinkedSnapshot === next.project &&
      (sameScope || next.view === "business-graph");
    const linkedSnapshot = next.release && previous.project === next.project &&
      (graphFromDraft || continueGraphReading) ? next.project : undefined;
    history[replace ? "replaceState" : "pushState"](
      { ...(sameScope && { vksReturnKey: history.state?.vksReturnKey }),
        ...(previous.project === next.project && versionArea(next) && versionArea(previous) && {
          vksVersionTabFocus: document.activeElement?.getAttribute("role") === "tab"
            ? next.view === "storage" ? "storage" : next.version_tab : undefined,
          vksVersionHistoryOrigin: history.state?.vksVersionHistoryOrigin,
        }),
        vksDraftLinkedSnapshot: linkedSnapshot,
        ...state, vksInternal: true }, "", routeHash(next),
    );
    select();
  }, [select]);
  const openVersionHistory = useCallback((options: {
    domain?: HistoryDomain;
    object?: string;
    label?: string;
    releaseId?: string;
    commitId?: string;
    originState?: object;
  } = {}) => {
    const from = getRoute();
    const target = {
      view: "versions", version_tab: "history",
      history_domain: options.domain || "", history_object: options.object || "",
      selected_commit: options.commitId || "", selected_release: options.releaseId || "", version_read: "",
      from_commit: "", to_commit: "", from_release: "", to_release: "",
    };
    if (versionArea(from)) {
      navigate(target);
      return;
    }
    const state = { ...history.state, ...options.originState };
    history.replaceState(state, "");
    navigate(target, false, {
      vksVersionHistoryOrigin: { hash: routeHash(from), label: options.label, state },
      vksReturnKey: undefined,
    });
  }, [navigate]);
  const returnFromVersionHistory = useCallback(() => {
    const origin = readVersionHistoryOrigin(getRoute());
    if (origin) navigate(origin.route, true, origin.state);
  }, [navigate]);
  const jump = useCallback((target: Partial<Route>, fromState: object = {}, toState: object = {},
    graphMenu?: Pick<Route, "analysis" | "package" | "page_ref">, replace = false) => {
    const origin: ReturnLocation = { route: getRoute(), state: { ...history.state, ...fromState } };
    if (graphMenu && target.graph && target.release) {
      origin.route = { ...origin.route, ...graphMenu, view: "prototype", release: "", binding: "" };
      for (const field of graphFields) origin.route[field] = "";
      origin.linkedGraph = linkedGraphPosition(target);
    } else if (target.view === "business-graph" &&
        (target.graph_revision || graphManagementView(origin.route) ||
          ["business-graphs", "business-graph", "documents", "integrations"].includes(origin.route.view))) {
      origin.linkedGraph = linkedGraphPosition(target);
    } else if ((origin.route.view === "business-graphs" || origin.route.view === "business-graph") &&
        target.view === "documents" && target.doc && target.release) {
      origin.linkedDocument = { revision: target.doc, release: target.release };
    }
    const key = rememberReturn(origin);
    history.replaceState(origin.state, "", graphMenu ? routeHash(origin.route) : undefined);
    navigate(target, replace, { ...toState, vksReturnKey: key });
  }, [navigate, rememberReturn]);
  const replaceDirectoryGraph = useCallback((target: Partial<Route>) => {
    const key = history.state?.vksReturnKey;
    const origin = returnLocations.current.get(key);
    const displayed = getRoute();
    if (!origin || !(origin.route.view === "business-graphs" || graphManagementView(origin.route)) ||
        displayed.view !== "business-graph" || !canReturn(origin, displayed) ||
        target.view !== "business-graph" || !target.graph) return false;
    const nextKey = rememberReturn({
      ...origin,
      linkedGraph: linkedGraphPosition(target),
    });
    navigate(target, true, { vksReturnKey: nextKey });
    return true;
  }, [navigate, rememberReturn]);
  const switchDirectoryGraph = useCallback((target: Partial<Route>, directoryScope: Pick<Route, "analysis" | "release">, replace = false) => {
    if (target.view !== "business-graph" || !target.graph) return;
    const displayed = getRoute();
    if (target.graph === displayed.graph && target.release === displayed.release && target.analysis === displayed.analysis) {
      navigate(target);
      return;
    }
    if (replaceDirectoryGraph(target)) return;
    const directory: Route = { ...displayed, ...directoryScope, view: "business-graphs", graph_tab: "", graph_run: "", graph_update: "" };
    for (const field of [...graphFields, ...graphDirectoryExcludedFields]) directory[field] = "";
    const key = rememberReturn({
      route: directory,
      state: {},
      linkedGraph: linkedGraphPosition(target),
    });
    navigate(target, replace, { vksReturnKey: key });
  }, [navigate, rememberReturn, replaceDirectoryGraph]);
  const previous = returnLocations.current.get(attempt.returnKey);
  const previousRoute = previous && canReturn(previous, attempt.route) ? previous.route : undefined;
  const returnToPrevious = useCallback(() => {
    const origin = returnLocations.current.get(history.state?.vksReturnKey);
    if (!origin || !canReturn(origin, getRoute())) return;
    navigate(origin.route, true, { ...origin.state, vksReturnKey: origin.state.vksReturnKey });
  }, [navigate]);
  const isCurrent = useCallback((generation: number) =>
    current.current.generation === generation && current.current.hash === location.hash,
  []);
  const report = useCallback((generation: number, status: NavigationStatus) => {
    if (isCurrent(generation)) setResult((previous) =>
      previous?.generation === generation && previous.phase === status.phase &&
      previous.message === status.message ? previous : { ...status, generation },
    );
  }, [isCurrent]);
  const retry = useCallback(() => select(true), [select]);
  return {
    ...attempt,
    navigate,
    jump,
    replaceDirectoryGraph,
    switchDirectoryGraph,
    previousRoute,
    returnToPrevious,
    openVersionHistory,
    versionHistoryOrigin: readVersionHistoryOrigin(attempt.route),
    returnFromVersionHistory,
    isCurrent,
    report,
    status: result?.generation === attempt.generation ? result : undefined,
    retry,
  };
}
