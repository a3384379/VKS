import { KnowledgeTabs } from "./KnowledgeTabs";
import { moduleKnowledge } from "./bindingModuleTree";
import { useAssociationManagement } from "./useAssociationManagement";
import { graphRunActive, useGraphAutomatic } from "./graphAutomatic";
import {
  Fragment,
  lazy,
  Suspense,
  useCallback,
  useDeferredValue,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { DetachedPortal, useDetachedAssistant } from "./DetachedAssistant";
import { ChapterActions } from "./ChapterActions";
import { DocumentAdvancedTools } from "./DocumentAdvancedTools";
import { ProjectTasks, taskDestination } from "./ProjectTasks";
import { StudioMark } from "./StudioMark";
import { useKnowledgeMarkers } from "./useKnowledgeMarkers";
import { StudioProjectNav, type ProjectNavigationDestination } from "./StudioProjectNav";
import {
  BookOpen,
  ChevronRight,
  FolderOpen,
  FileText,
  Link2,
  MousePointer2,
  ListTree,
  Maximize,
  Minimize,
  ScanSearch,
  PanelRight,
  Printer,
  Pin,
  Search,
  X,
  Check,
  ArrowUpRight,
  ArrowLeft,
  GripHorizontal,
  LogOut,
  Sparkles,
  MessageSquareText,
  LoaderCircle,
  LayoutGrid,
  Settings2,
  Folders,
  Copy,
  Network,
  ListChecks,
  Clock3,
} from "lucide-react";
import {
  RichMarkdown as Markdown,
  preloadMarkdown,
  MarkdownReadingContext,
  findMarkdownAnchor,
  type MarkdownAttachmentLink,
  type MarkdownSection,
  type MarkdownReferenceLink,
  type ReadingContext,
} from "./RichMarkdown";
import { ApiError, api, apiPage, mutation } from "../../web/src/api";
import { OriginalRuntime, PrototypeMaterial, isTarget, samePage } from "./runtime";
import type {
  Target,
  RuntimeEvent,
  RuntimeHandle,
  PrototypePosition,
  RevealResult,
} from "./runtime";
import "./document-references.css";
import { mountReading } from "../../../packages/markdown-runtime/src/readingTools";
import type { OpenReference } from "./DocumentReferences";
import type { ReferenceSaveResult, ReferenceUndo } from "./ReferenceEdit";
import { ReferenceDialog, ReferencePreview } from "./ReferencePreview";
import {
  markdownReference,
  type DocumentReference,
  type ReferenceContext,
  type ReferenceLocation,
} from "./referenceModel";
import { useDocumentReferencePreview } from "./useDocumentReferencePreview";
import { hostedStudio } from "./prototypeCache";
import { prototypeStartupUrl, type preparePrototypeStartup } from "./prototypeStartup";
import { RenderBoundary } from "../../../packages/markdown-runtime/src/RenderBoundary";
import "./style.css";
import "./StudioShell.css";
import { DocumentCache } from "./DocumentCache";
import { AttachmentAvailability } from "./AttachmentAvailability";
import {
  KnowledgeChat,
  SourcePreview,
  useKnowledgeChat,
} from "./KnowledgeChat";
import { DocumentAssistant } from "./DocumentAssistant";
import { citationLabel, editableCitations } from "./associationCitations";
import { AssociationMarkdown } from "./AssociationMarkdown";
import { AssistantFailure, assistantProblem, type AssistantProblem } from "./AssistantFailure";
import { chatSourceFingerprint } from "./chatSourceFingerprint";
import { PrototypePreviewAction } from "./PrototypePreviewAction";
import {
  graphDestination, graphOverviewPath, groupGraphModules, matchGraphModules, useBusinessGraphEntry, useGraphResource,
  type GraphEvidence, type GraphGapOverview,
  type GraphMenu, type GraphPrototype, type GraphReadPosition, type GraphScope, type SavedGraph,
} from "./businessGraph";
import { preloadable, GraphCanvas } from "./graphChunks";
import type { GraphLocation } from "./BusinessGraphView";
import type { ReviewTarget, BatchRange } from "./AssociationReview";
import type { AssociationChapter } from "./DocumentAssociation";
import {
  DocumentPrototypeEntries,
  documentPrototypeEntries,
} from "./DocumentPrototypeEntries";
import { InlineSourcePreview, ReferenceDisclosure } from "./ReferenceDisclosure";
import {
  HandbookTemplate,
  type HandbookSearchResult,
} from "./HandbookTemplate";
import type { Presentation } from "./DocumentAppearance";
import { useFloatingWindow, type ResizeDirection } from "./useFloatingWindow";
import { startFloatingGesture } from "../../../packages/assistant-runtime/src/floating";
import { useTransientNotice } from "./useTransientNotice";
import { NativeDocumentPane, NativeNetworkSettings } from "./NativeDocument";
import type { NativeDocument, NativeLocation } from "./NativeDocument";
import {
  DocumentLibrary,
  documentNeighbors,
  firstNavigationDocument,
  type DocumentNavigation,
} from "./DocumentNavigation";
import { DocumentBackToTop, DocumentReadingFooter } from "./DocumentReadingFooter";
import { DocumentArticleOutline, DocumentArticleTitle } from "./DocumentArticle";
import { scrollToDocumentSection } from "../../../packages/markdown-runtime/src/document-reading";
import {
  DocumentEmbedSplit,
  DocumentLocalReferenceGraph,
  useDocumentEmbeds,
  useEmbedCards,
  useSplitEmbed,
  type ResolvedEmbed,
} from "./DocumentEmbed";
import { DocumentAttachmentPreview } from "./DocumentAttachmentPreview";
import { DocumentPagePreview } from "./DocumentPagePreview";
import {
  graphDiagnostics,
  graphGapsView,
  graphManagementView,
  graphPanels,
  exactLocationUrl,
  getRoute,
  sameWorkspace,
  type useStudioNavigation,
  type HistoryDomain,
  type Route,
} from "./studioNavigation";

function AssistantBody({
  chat,
  children,
}: {
  chat: boolean;
  children: ReactNode;
}) {
  const ready = useDeferredValue(true, false);
  return (
    <div
      className={chat ? "knowledge-body chat-body" : "knowledge-body"}
      aria-busy={!ready}
    >
      {ready && children}
    </div>
  );
}

const IntegrationCenter = lazy(() => import("./IntegrationCenter"));
const VersionCenter = lazy(() => import("./VersionCenter"));
const StorageSettings = lazy(() => import("./StorageSettings"));

type DocRef = {
  id: string;
  revision_id: string;
  name: string;
  path: string;
  namespace?: string;
  package_id?: string | null;
  native_package_id?: string | null;
  native_index_modified?: boolean;
};
type Chapter = {
  id: string;
  revision_id: string;
  name: string;
  content: string;
  start_line?: number;
  end_line?: number;
  render_start_line?: number;
  heading_level?: number;
  reference_href?: string;
};
type Document = DocRef & {
  sections: Chapter[];
  content?: string;
  partial?: boolean;
  native?: NativeDocument | null;
  row_version?: number;
  reference_href?: string;
};
function documentMarkdownSections(document: Document): MarkdownSection[] {
  let line = 1;
  return document.sections.map((section) => {
    const render_start_line =
      section.render_start_line ?? (document.content ? section.start_line : undefined) ?? line;
    line += section.content.split(/\r\n?|\n/).length + 1;
    return { ...section, render_start_line };
  });
}
type Citation = {
  revision_id: string;
  name: string;
  content: string;
  document_revision_id: string;
  document_name: string;
};
export type Binding = {
  id: string;
  binding_version: number;
  point_revision_id: string;
  title: string;
  summary: string;
  package_id: string;
  target: Target;
  sections: Citation[];
  citation_groups?: string[][];
  recovery?: boolean;
  excluded: boolean;
  validity_status: string;
  scope?: "module" | "control";
  origin?: string;
  model_id?: string;
};
type Control = {
  target: Target;
  context: {
    scope?: "module" | "control";
    page_title: string;
    section_title: string;
    nearby_labels: string[];
  };
};
type Assistance = {
  title: string;
  explanation: string;
  unknowns: string[];
  confidence: number;
  model_id: string;
  cached: boolean;
  saved: boolean;
  retrieval?: string;
  binding_id: string | null;
  sections: Citation[];
  selection_version: number;
  preview_id?: string | null;
  can_confirm?: boolean;
};
type Related = {
  title: string;
  sections: Citation[];
  related_sections?: Citation[];
  binding_id: string | null;
  excluded: boolean;
  origin: "retrieval" | "binding";
  model_available: boolean;
  selection_version: number;
  elapsed_ms: number;
  retrieval?: "keyword" | "hybrid" | "binding";
  vector_available?: boolean;
};
export type Catalog = {
  prototype_only?: boolean;
  entry_page?: (RegisteredPage & { menu_group?: string }) | null;
  entry_binding_id?: string | null;
  entry_binding?: Binding | null;
  source_fingerprint?: string;
  diagram_count?: number | null;
  presentation?: Presentation;
  navigation?: DocumentNavigation;
  analysis_set_id: string;
  release_id: string | null;
  storage_format?: "legacy_manifest" | "state_root" | null;
  selection_version: number;
  editable: boolean;
  packages: {
    id: string;
    kind: string;
    name: string;
    sha256: string;
    package_key?: string;
    revision_id?: string;
    format?: string;
    native_index_modified?: boolean;
  }[];
  primary_package_id?: string;
  documents: DocRef[];
  graph_documents?: DocRef[];
};
type PreparedCatalog = {
  scope: string;
  selection: number;
  result: Promise<Catalog | null>;
};
type ActiveWorkspace = { analysis_set_id: string; selection_version: number; editable: boolean };
function readActiveWorkspace(project: string, signal: AbortSignal) {
  return api<ActiveWorkspace>(
    `/api/v3/projects/${encodeURIComponent(project)}/materials/open`,
    { ...mutation("POST", {}), signal },
  );
}
type RegisteredPage = Pick<Target, "route" | "frame_path"> & {
  package_artifact_id: string;
  page_ref: string;
};
type ReadingPosition = {
  route: Route;
  top: number;
  chapter: string;
  chapterOffset?: number;
};
const documentScrollRoot = (reader: HTMLElement | null) =>
  reader?.closest<HTMLElement>(".hb-main") ?? reader;
function readingPosition(reader: HTMLElement | null, chapterId = ""): ReadingPosition {
  const container = documentScrollRoot(reader);
  const chapter = chapterId && document.getElementById("section-" + chapterId);
  return {
    route: getRoute(),
    top: container?.scrollTop ?? 0,
    chapter: chapterId,
    chapterOffset: container && chapter
      ? chapter.getBoundingClientRect().top - container.getBoundingClientRect().top
      : undefined,
  };
}
const sameTarget = (a: Target, b: Target) =>
  samePage(a, b) &&
  a.selector === b.selector &&
  a.label === b.label &&
  a.state === b.state;
const bindingForTarget = <T extends Pick<Binding, "package_id" | "target">>(
  bindings: T[],
  packageId: string | undefined,
  target: Target,
) =>
  bindings.find(
    (binding) =>
      binding.package_id === packageId && sameTarget(binding.target, target),
  );
const text = (e: unknown) => (e instanceof Error ? e.message : String(e));
const missingLocation = "当前版本中无法读取该位置";
const defaultWorkspaceView = hostedStudio ? "documents" : "prototype";

function materialsWorkspaceRoute(analysis = ""): Partial<Route> {
  return {
    view: "materials", release: "", analysis,
    package: "", page_ref: "", binding: "", doc: "", doc_directory: "", section: "",
    book: "", reader: "", review: "",
  };
}

const ProjectDashboard = preloadable(() => import("./ProjectDashboard"));
const AISettings = lazy(() => import("./AISettings").then(({ AISettings }) => ({ default: AISettings })));
const Projects = lazy(() => import("./Projects").then(({ Projects }) => ({ default: Projects })));
const Materials = lazy(() => import("./Materials").then(({ Materials }) => ({ default: Materials })));
const BindingsManager = lazy(() => import("./BindingsManager").then(({ BindingsManager }) => ({ default: BindingsManager<Binding> })));
const BatchAssociations = lazy(() => import("./BatchAssociations").then(({ BatchAssociations }) => ({ default: BatchAssociations })));
const BatchExplanations = lazy(() => import("./BatchExplanations").then(({ BatchExplanations }) => ({ default: BatchExplanations })));
const KnowledgeWorkbench = preloadable<React.ComponentProps<typeof import("./KnowledgeWorkbench").KnowledgeWorkbench>>(
  () => import("./KnowledgeWorkbench").then(({ KnowledgeWorkbench }) => ({ default: KnowledgeWorkbench })),
);
const AssociationReview = lazy(() => import("./AssociationReview").then(({ AssociationReview }) => ({ default: AssociationReview })));
const DocumentAssociation = lazy(() => import("./DocumentAssociation").then(({ DocumentAssociation }) => ({ default: DocumentAssociation })));
const DocumentReferences = lazy(() => import("./DocumentReferences").then(({ DocumentReferences }) => ({ default: DocumentReferences })));
const DocumentSearch = preloadable<React.ComponentProps<typeof import("./DocumentSearch").DocumentSearch>>(() =>
  import("./DocumentSearch").then(({ DocumentSearch }) => ({ default: DocumentSearch })),
);
const ReferenceManagement = lazy(() => import("./ReferenceManagement").then(({ ReferenceManagement }) => ({ default: ReferenceManagement })));
const DraftDocumentEditor = lazy(() => import("./ReferenceEdit").then(({ DraftDocumentEditor }) => ({ default: DraftDocumentEditor })));
const RepairReference = lazy(() => import("./ReferenceEdit").then(({ RepairReference }) => ({ default: RepairReference })));
const UndoReference = lazy(() => import("./ReferenceEdit").then(({ UndoReference }) => ({ default: UndoReference })));
const GraphDocumentPreview = preloadable<React.ComponentProps<typeof import("./BusinessGraphSourcePreview").GraphDocumentPreview>>(() =>
  import("./BusinessGraphSourcePreview").then(({ GraphDocumentPreview }) => ({ default: GraphDocumentPreview })),
);
const GraphPrototypePreview = preloadable<React.ComponentProps<typeof import("./BusinessGraphSourcePreview").GraphPrototypePreview>>(() =>
  import("./BusinessGraphSourcePreview").then(({ GraphPrototypePreview }) => ({ default: GraphPrototypePreview })),
);
const PrototypeDirectory = lazy(() => import("./PrototypeDirectory"));
function warmGraphPreview(hasDocument: boolean) {
  GraphPrototypePreview.preload();
  if (hasDocument) {
    GraphDocumentPreview.preload();
    preloadMarkdown();
  }
}

const BusinessGraphView = preloadable(() => import("./BusinessGraphView"));
const GraphManagementPanel = lazy(() => import("./GraphManagementPanel"));
const BusinessGraphSwitcher = preloadable(() => import("./BusinessGraphSwitcher"));
const BusinessGraphGapsPanel = preloadable(() => import("./BusinessGraphGapsPanel"));
const BusinessGraphImport = lazy(() => import("./BusinessGraphImport"));

function Panel({ children }: { children: React.ReactNode }) {
  return (
    <RenderBoundary fallback={<p role="alert" className="error">无法加载此面板，请刷新后重试。</p>}>
      <Suspense fallback={<p role="status">正在载入面板…</p>}>{children}</Suspense>
    </RenderBoundary>
  );
}

export default function Workspace({
  accountId, navigation, checkingSession, onLogout, initialPrototype,
}: {
  accountId: string;
  navigation: ReturnType<typeof useStudioNavigation>;
  checkingSession: boolean;
  onLogout: () => Promise<void>;
  initialPrototype?: ReturnType<typeof preparePrototypeStartup>;
}) {
  const {
    route, invalid, generation, pageBinding, directory, external, navigate, isCurrent,
    jump, previousRoute, returnToPrevious, replaceDirectoryGraph, switchDirectoryGraph,
    openVersionHistory, versionHistoryOrigin, returnFromVersionHistory,
    report: reportNavigation, status: navigationStatus, retry: retryNavigation,
  } = navigation;
  const inPrototype = !route.view || route.view === "prototype";
  const batchRangeRef = useRef<((mode: "missing" | "all") => BatchRange) | null>(null);
  const [focusPrototype, setFocusPrototype] = useState(false);
  const [referenceSearch, setReferenceSearch] = useState<number | null>(null);
  const inPrototypeDirectory = route.view === "prototypes";
  const prefetchedPrototype = useRef(initialPrototype);
  const inDocuments = route.view === "documents";
  const inBusinessGraph = route.view === "business-graph";
  const inGraphLanding = route.view === "business-graphs";
  // Overlap only graph code with the authorized overview. Data always goes
  // through the scoped graph hooks after the destination is resolved.
  useEffect(() => {
    if (!inGraphLanding && !inBusinessGraph) return;
    BusinessGraphView.preload();
    if (!route.graph_revision) BusinessGraphSwitcher.preload();
    if (!window.matchMedia("(max-width: 759px)").matches) GraphCanvas.preload();
  }, [inGraphLanding, inBusinessGraph, route.graph_revision]);
  const [projectTasksOpen, setProjectTasksOpen] = useState(0);
  const inMaterials = route.view === "materials";
  const inStorage = route.view === "storage";
  // Load code, never project data. Resolve common destinations while the
  // current view is reading its own authorized data, before a panel mounts.
  useEffect(() => {
    if (!route.project || document.hidden) return;
    const connection = (navigator as Navigator & {
      connection?: { saveData?: boolean; effectiveType?: string };
    }).connection;
    if (connection?.saveData || connection?.effectiveType?.includes("2g")) return;
    if (route.view === "dashboard" || inDocuments || inPrototype) ProjectDashboard.preload();
    if (route.view === "knowledge-workbench" || route.view === "dashboard") KnowledgeWorkbench.preload();
    if (inDocuments || inMaterials) DocumentSearch.preload();
    if (inDocuments || inGraphLanding || inBusinessGraph) BusinessGraphGapsPanel.preload();
  }, [route.project, route.view, inPrototype, inDocuments, inMaterials, inGraphLanding, inBusinessGraph]);
  const savedMaterials = inMaterials && !!route.release;
  const requestedGraphVersion = inGraphLanding
    ? history.state?.vksRequestedGraphVersion as Pick<Route, "graph" | "scenario" | "panel"> | undefined
    : undefined;
  const [graphSourcePreview, setGraphSourcePreview] = useState<{
    generation: number;
    source: GraphEvidence | GraphPrototype;
    destination: GraphLocation;
    position: GraphReadPosition;
  }>();
  const [linkedGraph, setLinkedGraph] = useState<{ generation: number; route: Route }>();
  const graphPreview = inPrototype && linkedGraph?.generation === generation ? linkedGraph.route : undefined;
  const activeGraphPreview = (inBusinessGraph || graphPreview) && graphSourcePreview?.generation === generation
    ? graphSourcePreview : undefined;
  const [graphGapsAt, setGraphGapsAt] = useState<number>();
  const [graphImport, setGraphImport] = useState<{ at: number; mode: "graphs" | "materials"; returnToGaps: boolean }>();
  const [graphCatalogRevision, setGraphCatalogRevision] = useState(0);
  const [graphAdoptionRevision, setGraphAdoptionRevision] = useState(0);
  const [graphNavigationRetry, setGraphNavigationRetry] = useState(0);
  const [graphAssessmentRevision, setGraphAssessmentRevision] = useState(0);
  const [graphAssessmentRetry, setGraphAssessmentRetry] = useState(0);
  const [graphAssessmentError, setGraphAssessmentError] = useState<{ scope: string; message: string }>();
  const [importedGraphSource, setImportedGraphSource] = useState<{ project: string; release: string }>();
  const bindingId = inPrototype ? route.binding || pageBinding : "";
  const pageRef = inPrototype ? route.page_ref : "";
  const [runtimeProgress, setRuntimeProgress] = useState("");
  const hasDestination =
    (inPrototype && !!(bindingId || pageRef || route.package)) ||
    (inDocuments && !!route.doc);
  const [workspaceReady, setWorkspaceReady] = useState(""),
    openedOnCurrentNavigation = useRef(""),
    preparedCatalog = useRef<PreparedCatalog | null>(null),
    [loadedCatalog, setCatalog] = useState<Catalog | null>(null),
    loadedScope = useRef(""),
    authorizedGeneration = useRef(-1),
    authorizingGeneration = useRef(-1),
    [loadedBindings, setBindings] = useState<Binding[]>([]),
    [loadedBindingPath, setLoadedBindingPath] = useState(""),
    [projects, setProjects] = useState<{ id: string; name: string }[]>([]);
  const versionWorkspaceRequest = useRef<AbortController | null>(null);
  useEffect(() => () => versionWorkspaceRequest.current?.abort(), [route.project]);
  const prefix = `/api/v3/projects/${route.project}/interactive`,
    scope = route.release
      ? `release_id=${encodeURIComponent(route.release)}`
      : `analysis_set_id=${encodeURIComponent(route.analysis)}`;
  const currentScope = useRef(prefix + scope);
  currentScope.current = prefix + scope;
  const needsFreshCatalog = external && hasDestination && !!route.release && generation > 0;
  const catalog =
    (!needsFreshCatalog || authorizedGeneration.current === generation) &&
    !invalid && loadedScope.current === prefix + scope &&
    loadedCatalog &&
    (route.release
      ? loadedCatalog.release_id === route.release
      : !!route.analysis && loadedCatalog.analysis_set_id === route.analysis)
      ? loadedCatalog
      : null;
  const [previewPosition, setPreviewPosition] = useState<
    { instanceId: string; packageId: string; scope: string; position: PrototypePosition | null } | null
  >(null);
  const deferGraphCatalog = graphManagementView(route) && !graphDiagnostics(route);
  const [editableWorkspace, setEditableWorkspace] = useState<{ key: string; editable: boolean; selection: number }>();
  // These views can start with the authorized identity from materials/open.
  // Never expose a partial catalog to the reader, editor or global search.
  const compactView = route.view === "versions" || route.view === "integrations" || inGraphLanding || inBusinessGraph ||
    // Library queries authorize their own rows. Opening a source or global
    // search wakes the deferred catalog through the usual navigation path.
    (route.view === "knowledge-workbench" && route.knowledge_tab !== "directory");
  const draftShell = useMemo(() => !invalid && !route.release && !!route.analysis &&
      editableWorkspace?.key === route.project + ":" + route.analysis && workspaceReady === editableWorkspace.key
    ? { analysis_set_id: route.analysis, release_id: null, editable: editableWorkspace.editable,
        selection_version: editableWorkspace.selection, documents: [], packages: [] } satisfies Catalog
    : undefined, [editableWorkspace, route.project, route.analysis, route.release, workspaceReady, invalid]);
  const deferredScope = useRef("");
  // Storage has its own authorized summaries. Switching here from graph
  // management must not wake the deferred document catalog.
  const deferStorageCatalog = inStorage && referenceSearch !== generation;
  const deferDocuments = deferStorageCatalog || (compactView && !route.release && referenceSearch !== generation &&
    (!activeGraphPreview || !!activeGraphPreview.destination.release));
  const dashboardCatalog = catalog && !catalog.prototype_only ? catalog : draftShell;
  const associationTab = route.reference_tab || "prototype";
  const onManagement = route.view === "links" && associationTab === "prototype";
  const managedDraft = onManagement && !route.release && !!route.analysis && catalog?.editable !== false;
  // The prototype projection is sufficient for listing, filtering and opening
  // bindings. Only the first, matching catalog expansion can reuse its index.
  const [expandedIndex, setExpandedIndex] = useState<{ from: Catalog; to: Catalog }>();
  const indexCatalog = catalog && expandedIndex?.to === catalog ? expandedIndex.from : catalog;
  const management = useAssociationManagement(route.project, managedDraft && indexCatalog ? indexCatalog : undefined);
  const useIndex = managedDraft && !management?.legacy;
  const bindingNeedsAll = (onManagement && !useIndex) || (inDocuments && route.doc_directory === "all");
  const bindingTarget = bindingNeedsAll ? "" : inDocuments ? route.doc : "";
  const sourceRelease = activeGraphPreview?.destination.release;
  const separatePreview = !!sourceRelease && sourceRelease !== route.release;
  const graphPreviewBinding = !separatePreview && activeGraphPreview && "binding_id" in activeGraphPreview.source
    ? activeGraphPreview.source.binding_id : "";
  const exactBindingId = bindingId || graphPreviewBinding || "";
  const locatedPage = inPrototype && previewPosition?.scope === prefix + scope &&
    (!(pageRef || bindingId) || ["located", "degraded", "failed"].includes(navigationStatus?.phase || "")) ? previewPosition : null;
  // After the authorized package is verified, the page can boot in parallel
  // with its knowledge. Only a confirmed runtime position exposes the result.
  const [startingPage, setStartingPage] = useState<{
    generation: number; catalog: Catalog; page: RegisteredPage;
  }>();
  const warmPage = inPrototype && !bindingId && !locatedPage && navigationStatus?.phase !== "failed" &&
    startingPage?.generation === generation &&
    startingPage.catalog === catalog && startingPage.page.page_ref === pageRef ? startingPage.page : undefined;
  const bindingQuery = new URLSearchParams(scope);
  if (bindingTarget) bindingQuery.set("document_revision_id", bindingTarget);
  const bindingPosition = locatedPage?.position ?? warmPage;
  const bindingPackage = locatedPage?.packageId ?? warmPage?.package_artifact_id;
  if (!bindingNeedsAll && !bindingTarget && bindingPosition && bindingPackage) {
    bindingQuery.set("package_id", bindingPackage);
    bindingQuery.set("route", bindingPosition.route);
    bindingQuery.set("frame_path", JSON.stringify(bindingPosition.frame_path));
  } else if (!bindingNeedsAll && !bindingTarget && graphPreviewBinding) {
    bindingQuery.set("binding_id", graphPreviewBinding);
  }
  const requestPath = bindingNeedsAll || bindingTarget || bindingQuery.has("package_id") || graphPreviewBinding
    ? `${prefix}/bindings?${bindingQuery}`
    : "";
  const bindingPath = warmPage ? "" : requestPath;
  const desiredBindings = useRef(requestPath);
  desiredBindings.current = requestPath;
  const bindingRequest = useRef<{ path: string; controller: AbortController; result: Promise<Binding[]> } | undefined>(undefined);
  const bindingsReady = useIndex ? !!management?.index : !!bindingPath && loadedBindingPath === bindingPath;
  const bindingScopeLoaded = useRef("");
  if (loadedBindingPath) bindingScopeLoaded.current = loadedBindingPath;
  const bindings = catalog && bindingPath && bindingScopeLoaded.current === bindingPath ? loadedBindings : [];
  const preparedBinding = catalog?.entry_binding_id === exactBindingId;
  const inventoryBinding = bindingId ? bindings.find((binding) => binding.id === bindingId) : undefined;
  const exactBindingPath = inPrototype && bindingId && catalog && !preparedBinding && !inventoryBinding
    ? `${prefix}/bindings?${scope}&binding_id=${encodeURIComponent(bindingId)}` : "";
  const [exactLookup, setExactLookup] = useState<{ key: string; binding?: Binding }>();
  const exactKey = exactBindingPath ? `${exactBindingPath}:${catalog?.selection_version}:${generation}` : "";
  useEffect(() => {
    if (!exactKey) return;
    const controller = new AbortController();
    void api<Binding[]>(exactBindingPath, { signal: controller.signal }).then((rows) => {
      if (!controller.signal.aborted) setExactLookup({ key: exactKey, binding: rows.find((row) => row.id === exactBindingId) });
    }).catch(() => {
      if (!controller.signal.aborted) setExactLookup({ key: exactKey });
    });
    return () => controller.abort();
  }, [exactKey, exactBindingPath, exactBindingId]);
  const readBindings = useCallback((path: string) => {
    if (!path) return Promise.resolve([] as Binding[]);
    if (bindingRequest.current?.path === path) return bindingRequest.current.result;
    bindingRequest.current?.controller.abort();
    const controller = new AbortController();
    const result = api<Binding[]>(path, { signal: controller.signal }).then((items) => {
      if (!controller.signal.aborted && desiredBindings.current === path) {
        setBindings(items);
        setLoadedBindingPath(path);
      }
      return items;
    }).finally(() => {
      if (bindingRequest.current?.controller === controller) bindingRequest.current = undefined;
    });
    bindingRequest.current = { path, controller, result };
    return result;
  }, []);
  useEffect(() => () => bindingRequest.current?.controller.abort(), []);
  useEffect(() => {
    if (bindingRequest.current && bindingRequest.current.path !== requestPath)
      bindingRequest.current.controller.abort();
    if (!catalog || catalog.prototype_only && !inPrototype || !requestPath || loadedBindingPath === requestPath || bindingTarget &&
        !catalog.documents.some((doc) => doc.revision_id === bindingTarget) &&
        !catalog.graph_documents?.some((doc) => doc.revision_id === bindingTarget)) return;
    // A failed warm read gets a normal retry on position confirmation.
    void readBindings(requestPath).catch(() => {});
  }, [catalog, requestPath, bindingPath, bindingTarget, loadedBindingPath, readBindings, inPrototype]);
  const migrationScope = route.project && route.analysis && !route.release
    ? `${route.project}:${route.analysis}`
    : "";
  const monitorMigration = !deferGraphCatalog && !!(catalog || draftShell) &&
    (inPrototype || inDocuments || route.view === "links" || inMaterials || route.view === "knowledge-workbench");
  const [migratingScope, setMigratingScope] = useState("");
  const [newSelection, setNewSelection] = useState<{scope: string; version: number}>();
  const [applyingMaterials, setApplyingMaterials] = useState<Record<string, number>>({});
  const associationBlocked =
    migrationScope && (migratingScope === migrationScope || applyingMaterials[migrationScope])
      ? "正在迁移当前资料的引用，可在资料管理查看进度。"
      : "";
  useEffect(() => {
    if (!monitorMigration || !migrationScope) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let pending = false;
    let delay = 3000;
    function resume() {
      clearTimeout(timer);
      if (!document.hidden) void update();
    }
    async function update() {
      if (pending || document.hidden || controller.signal.aborted) return;
      pending = true;
      try {
        const status = await api<{ migrating: boolean; selection_version?: number }>(
          `/api/v3/projects/${route.project}/interactive/reassociate/status?analysis_set_id=${encodeURIComponent(route.analysis)}` +
            (inDocuments ? "&include_selection=true" : ""),
          { signal: controller.signal },
        );
        if (!controller.signal.aborted) {
          delay = status.migrating ? 3000 : inDocuments || onManagement ? 5000 : 30000;
          setMigratingScope(status.migrating ? migrationScope : "");
          const version = status.selection_version;
          if (inDocuments && version !== undefined && version > (catalog?.selection_version ?? draftShell?.selection_version ?? 0))
            setNewSelection({scope: migrationScope, version});
        }
      } catch {
        delay = Math.min(delay * 2, 60000);
      } finally {
        pending = false;
        if (!controller.signal.aborted && !document.hidden) timer = setTimeout(update, delay);
      }
    }
    document.addEventListener("visibilitychange", resume);
    void update();
    return () => {
      document.removeEventListener("visibilitychange", resume);
      controller.abort();
      clearTimeout(timer);
    };
  }, [monitorMigration, route.view, onManagement, inDocuments, catalog?.selection_version ?? draftShell?.selection_version, migrationScope, route.project, route.analysis]);
  const graphDocument = catalog?.graph_documents?.find((doc) => doc.revision_id === route.doc);
  const documentRef = catalog?.documents.find((doc) => doc.revision_id === route.doc) || graphDocument;
  const presentation =
    catalog?.presentation ||
    ({
      mode: "auto",
      template_id: "handbook",
      template_version: "1.0.0",
    } as Presentation);
  // Only an untargeted documents entry opens the overview. Explicit readers,
  // chapter links and version directories keep their own navigation semantics.
  const documentCatalogReady = !!catalog && !catalog.prototype_only;
  const overviewEntry = inDocuments && !directory && !route.doc_directory &&
    !route.doc && !route.book && !!catalog?.documents.length;
  const readerChoice = route.reader || (overviewEntry ? "handbook" : presentation.mode);
  const handbookReader = readerChoice === "handbook";
  const nativeRead =
    readerChoice !== "standard" &&
    !handbookReader &&
    !!documentRef?.native_package_id;
  const prototypePackages =
    catalog?.packages.filter((p) => p.kind === "prototype") || [];
  const [resolvedPage, setResolvedPage] = useState<
    { generation: number; catalog: Catalog; page: RegisteredPage } | null
  >(null);
  const preparedPage = useRef<typeof resolvedPage>(null);
  const prepared = preparedPage.current;
  const firstPage = prepared?.generation === generation && prepared.catalog === catalog &&
    prepared.page.page_ref === pageRef ? prepared.page : undefined;
  const page = firstPage || (resolvedPage && (
    resolvedPage.generation === generation ||
    history.state?.vksPrototypeInstance && resolvedPage.catalog === catalog &&
      resolvedPage.page.page_ref === pageRef
  ) ? resolvedPage.page : null);
  const currentExactBinding = preparedBinding ? catalog?.entry_binding :
    exactLookup?.key === exactKey ? exactLookup?.binding : undefined;
  const exactDestinationBinding = inventoryBinding || currentExactBinding;
  const linkedBinding = exactDestinationBinding?.excluded ? undefined : exactDestinationBinding;
  function currentBindingForTarget(packageId: string | undefined, target: Target) {
    return bindingForTarget(bindings, packageId, target) ??
      (currentExactBinding && currentExactBinding.package_id === packageId &&
        sameTarget(currentExactBinding.target, target) ? currentExactBinding : undefined);
  }
  const prototype = useRef<RuntimeHandle | null>(null), readyRuntime = useRef("");
  const [mountedPrototypeId, setMountedPrototypeId] = useState("");
  const mountedPrototype = prototypePackages.find((pack) => pack.id === mountedPrototypeId);
  // A specified package or binding may never fall back to a different visible package.
  const historyPrototypeKey = versionHistoryOrigin?.state.vksHistoryPrototypeKey;
  const versionOriginPackage =
    versionHistoryOrigin && (!versionHistoryOrigin.route.view || versionHistoryOrigin.route.view === "prototype") &&
    sameWorkspace(versionHistoryOrigin.route, route)
      ? (typeof historyPrototypeKey === "string" ? historyPrototypeKey : versionHistoryOrigin.route.package)
      : "";
  const storagePackage = inStorage ? history.state?.vksStoragePrototypeKey : undefined;
  const selectedPackage = route.package || versionOriginPackage || (typeof storagePackage === "string" ? storagePackage : "");
  const packageChoice = selectedPackage
    ? prototypePackages.find((pack) => (pack.package_key || pack.id) === selectedPackage)
    : prototypePackages.find((pack) => pack.id === linkedBinding?.package_id) ||
      (bindingId ? undefined : (prototypePackages.find(
        (pack) => (pack.package_key || pack.id) === catalog?.primary_package_id,
      ) || prototypePackages[0]));
  const instanceId = prototype.current?.instanceId;
  const resumablePrototype = mountedPrototype && instanceId && readyRuntime.current === instanceId
    ? { packageKey: mountedPrototype.package_key || mountedPrototype.id, instanceId }
    : undefined;
  const resumingPrototype = resumablePrototype && selectedPackage === resumablePrototype.packageKey &&
    history.state?.vksPrototypeInstance === resumablePrototype.instanceId;
  // Resolve the default menu once per navigation and prototype revision.
  // Writing an association can refresh the catalog while the prototype is in use.
  const prototypeEntryKey = packageChoice ? `${prefix}${scope}:${generation}:${packageChoice.id}` : "";
  const [prototypeWithoutMenu, setPrototypeWithoutMenu] = useState("");
  const openingFirstPrototype = inPrototype && !bindingId && !pageRef && !resumingPrototype &&
    packageChoice?.format === "charge-prototype" && prototypeWithoutMenu !== prototypeEntryKey;
  const [prototypeEntryRetry, setPrototypeEntryRetry] = useState(0);
  const [prototypeEntryError, setPrototypeEntryError] = useState<number>();
  const p = !openingFirstPrototype && packageChoice &&
    (!bindingId || packageChoice.id === linkedBinding?.package_id) &&
    (!pageRef || packageChoice.id === page?.package_artifact_id)
    ? packageChoice : undefined;
  const graphPageRuntime = history.state?.vksGraphPageRuntime;
  // Hide the already mounted package during the authorized page lookup. Keep
  // p unset until the exact locator resolves, so it cannot send a reveal yet.
  const retainedGraphPackage = !p && packageChoice && pageRef &&
    navigationStatus?.phase !== "failed" &&
    graphPageRuntime?.pageRef === pageRef &&
    graphPageRuntime.scope === prefix + scope &&
    graphPageRuntime.packageId === packageChoice.id &&
    graphPageRuntime.instanceId === prototype.current?.instanceId
    ? packageChoice : undefined;
  // Other views can carry their own package in the route. Keep the last
  // authorized prototype running in the background until its own view changes it.
  const awaitingBinding = inPrototype && bindingId && !p && mountedPrototype &&
    (!route.package || packageChoice?.id === mountedPrototype.id) && navigationStatus?.phase !== "failed";
  const runtimePackage = inPrototypeDirectory || openingFirstPrototype || awaitingBinding ? mountedPrototype :
    (!inPrototype && mountedPrototype) || p || retainedGraphPackage ||
      (resumingPrototype ? mountedPrototype : undefined);
  const prototypeContentUrl = (pack: Catalog["packages"][number]) =>
    `${prefix}/packages/${pack.id}/content?${scope}`;
  const prototypeUrl = runtimePackage ? prototypeContentUrl(runtimePackage) : "";
  const previewPrototype = activeGraphPreview && "package_key" in activeGraphPreview.source
    ? activeGraphPreview.source : undefined;
  const previewPackage = !separatePreview && previewPrototype ? prototypePackages.find((item) =>
    (item.package_key || item.id) === previewPrototype.package_key) : undefined;
  const previewBinding = previewPrototype?.binding_id && previewPackage
    ? bindings.find((binding) => !binding.excluded && binding.id === previewPrototype.binding_id &&
        binding.package_id === previewPackage.id)
    : undefined;
  const prototypeMaterials = useMemo(() => new Map<string, PrototypeMaterial>(),
    [accountId, prefix, scope]);
  const materialFor = (pack: Catalog["packages"][number] | undefined) => {
    if (!pack?.sha256) return undefined;
    let content = prototypeMaterials.get(pack.id);
    if (!content) {
      content = new PrototypeMaterial(
        prototypeContentUrl(pack), pack.sha256, hostedStudio ? accountId : undefined, pack.format === "charge-prototype",
      );
      prototypeMaterials.set(pack.id, content);
    }
    return content;
  };
  const prototypeMaterial = materialFor(runtimePackage);
  const previewMaterial = materialFor(previewPackage);
  const entryMaterial = materialFor(inPrototype && !runtimePackage &&
    !pageRef && !bindingId && !catalog?.entry_page ? packageChoice : undefined);
  useEffect(() => {
    if (entryMaterial) void entryMaterial.load().catch(() => {});
  }, [entryMaterial]);
  useEffect(() => () => prototypeMaterials.forEach((content) => content.dispose()), [prototypeMaterials]);
  useEffect(() => {
    // Keep the material for a preview-to-original handoff while the target
    // page is being verified. Discard any hidden or superseded preview.
    for (const [id, content] of prototypeMaterials) {
      if (id === runtimePackage?.id || id === packageChoice?.id || id === previewPackage?.id) continue;
      content.dispose();
      prototypeMaterials.delete(id);
    }
  }, [prototypeMaterials, runtimePackage?.id, packageChoice?.id, previewPackage?.id]);
  useEffect(() => {
    if (!hostedStudio || !prototypeMaterial || !inDocuments) return;
    void prototypeMaterial.load("low").catch(() => {});
  }, [prototypeMaterial, inDocuments]);
  const documentCache = useMemo(
    () =>
      new DocumentCache<Document>((id, native, signal) =>
        api<Document>(
          `${prefix}/documents/${encodeURIComponent(id)}?${scope}&native=${native}`,
          { signal },
        ),
      ),
    [accountId, catalog, prefix, scope],
  );
  const attachmentAvailability = useMemo(
    () => new AttachmentAvailability(),
    [accountId, route.project, scope, catalog?.selection_version],
  );
  useEffect(() => () => attachmentAvailability.dispose(), [attachmentAvailability]);
  useEffect(() => () => documentCache.dispose(), [documentCache]);
  const [notice, setNotice] = useTransientNotice(!!catalog);
  const [error, setError] = useState(""),
    [failedScope, setFailedScope] = useState(""),
    [scopeRetry, setScopeRetry] = useState(0),
    [loadedDocument, setViewDoc] = useState<{
      cacheId: string;
      native: boolean;
      document: Document;
    } | null>(null),
    [documentError, setDocumentError] = useState(""),
    [documentRetry, setDocumentRetry] = useState(0),
    [docQuery, setDocQuery] = useState("");
  const viewDoc =
    documentRef
      ? documentCache.peek(route.doc, nativeRead) ||
        (loadedDocument?.cacheId === documentCache.id &&
        loadedDocument.native === nativeRead &&
        loadedDocument.document.revision_id === route.doc
          ? loadedDocument.document
          : null)
      : null;
  const outdatedDraftDocument = inDocuments && !route.release && !!route.analysis && !!route.doc &&
    !!catalog && loadedScope.current === prefix + scope && (!documentRef ||
      !!route.section && !!viewDoc && !viewDoc.sections.some((section) => section.revision_id === route.section));
  const draftLinkKey = outdatedDraftDocument ? `${generation}:${route.doc}:${route.section}` : "";
  const [draftLink, setDraftLink] = useState<{ key: string; document?: string }>();
  const checkingDraftLink = !!draftLinkKey && draftLink?.key !== draftLinkKey;
  const currentLinkedDocument = draftLinkKey && draftLink?.key === draftLinkKey ? draftLink.document : undefined;
  const [bookMounted, setBookMounted] = useState(false);
  const [sourcePackage, setSourcePackage] = useState("");
  const [network, setNetwork] = useState<{
    key: string;
    origins: string[];
  } | null>(null);
  const pendingNativeLocation = useRef<NativeLocation | null>(null);
  const nativePackage = catalog?.packages.find((pack) =>
    documentRef
      ? pack.id === documentRef.native_package_id
      : pack.kind === "handbook" &&
        (!route.book ||
          pack.id === route.book ||
          pack.package_key === route.book) &&
        catalog.documents.some((doc) => doc.native_package_id === pack.id),
  );
  const nativeDetail =
    viewDoc?.native?.package_id === nativePackage?.id ? viewDoc?.native : null;
  const nativePackageModified = !!nativePackage?.native_index_modified;
  const originalBook =
    !!nativePackage &&
    !directory &&
    (!route.doc || !!documentRef) &&
    !handbookReader &&
    readerChoice !== "standard" &&
    ((!route.doc &&
      (!nativePackageModified ||
        ["source", "original"].includes(readerChoice))) ||
      (nativeDetail
        ? nativeDetail.matches_index ||
          ["source", "original"].includes(readerChoice)
        : !viewDoc && sourcePackage === nativePackage.id));
  const networkKey = `${accountId}:${route.project}:${nativePackage?.package_key || nativePackage?.id || ""}`;
  const networkOrigins =
    network?.key === networkKey
      ? network.origins
      : [
          "https://api.openai.com",
          "https://api.deepseek.com",
          "https://dashscope.aliyuncs.com",
        ];
  const [target, setTarget] = useState<Target | null>(null),
    [active, setActive] = useState<Binding | null>(null),
    [knowledge, setKnowledge] = useState(false),
    [editSession, setEditSession] = useState<{
      scope: string;
      packageId: string;
      target: Target;
      binding?: Binding;
      bodySections: Citation[] | null;
    } | null>(null),
    [picking, setPicking] = useState(false),
    [saving, setSaving] = useState(false),
    [pinned, setPinned] = useState(false),
    [docked, setDocked] = useState(false),
    [assistantOptions, setAssistantOptions] = useState(false);
  const editing = !!editSession;
  const fixedCitations = editSession?.binding?.citation_groups !== undefined;
  const editSections = editSession?.bodySections;
  const [title, setTitle] = useState(""),
    [summary, setSummary] = useState(""),
    [editDoc, setEditDoc] = useState<Document | null>(null),
    [editDocId, setEditDocId] = useState(""),
    [sectionId, setSectionId] = useState(""),
    [popupQuery, setPopupQuery] = useState("");
  const [launcherPosition, setLauncherPosition] = useState<{
    left: number;
    top: number;
  } | null>(() => {
    try {
      const saved = JSON.parse(
        localStorage.getItem("vks.studio.assistant-launcher-position.v1") ||
          "null",
      );
      return saved && Number.isFinite(saved.left) && Number.isFinite(saved.top)
        ? {
            left: Math.max(8, Math.min(innerWidth - 62, saved.left)),
            top: Math.max(8, Math.min(innerHeight - 62, saved.top)),
          }
        : null;
    } catch {
      return null;
    }
  });
  const launcherMoved = useRef(false),
    launcherCleanup = useRef<(() => void) | null>(null);
  const detached = useDetachedAssistant(
    `vks.assistant.detached:${accountId}:${route.project}:${scope}`,
    setNotice,
  );
  const floating = useFloatingWindow(docked);
  const { ref: windowRef, setPosition } = floating;
  const pendingReveal = useRef<{
      generation: number;
      packageId: string;
      target: Pick<Target, "route" | "frame_path">;
      binding?: Binding;
      pageOnly: boolean;
      instanceId?: string;
      requestId?: string;
      timeout?: ReturnType<typeof setTimeout>;
    } | null>(null),
    documentReveal = useRef(false),
    reader = useRef<HTMLElement>(null),
    docEpoch = useRef(0),
    editEpoch = useRef(0),
    loadEpoch = useRef(0),
    settledReveal = useRef(-1),
    initialBinding = useRef(route.binding),
    assistantTrigger = useRef<HTMLButtonElement>(null);
  const [bindingPageFallback, setBindingPageFallback] = useState(-1);
  const [runtimeRestart, setRuntimeRestart] = useState(0);
  const markers = useKnowledgeMarkers(prototype, prefix + scope + ":" + p?.id, p?.id,
    bindings, inPrototype && !picking && !editing && bindingsReady);
  const markerPage = markers.enabled && bindingsReady && locatedPage?.packageId === p?.id
    ? locatedPage?.position : undefined;
  const moduleMatch = moduleKnowledge(bindings, p?.id, markerPage).current;
  const componentIndex = useAssociationManagement(route.project,
    moduleMatch && !route.release && route.analysis && catalog?.editable !== false ? indexCatalog ?? undefined : undefined);
  const components = useMemo(() => moduleKnowledge(componentIndex?.index?.bindings || [], p?.id, markerPage).components,
    [componentIndex?.index, p?.id, markerPage]);
  const markerCount = markers.points.length + (moduleMatch ? 1 : 0);
  useEffect(() => {
    if (!inPrototype) setFocusPrototype(false);
  }, [inPrototype]);
  const bindingPageOnly = !!pageBinding || bindingPageFallback === generation;
  const [prototypeChapter, setPrototypeChapter] = useState<string | null>(null);
  const [related, setRelated] = useState<Related | null>(null),
    [retrieving, setRetrieving] = useState(false);
  const [assistant, setAssistant] = useState<Assistance | null>(null),
    [explanationStale, setExplanationStale] = useState(false),
    [assisting, setAssisting] = useState(false),
    [assistantMode, setAssistantMode] = useState<
      "documents" | "explain" | "chat"
    >("documents"),
    [assistantError, setAssistantError] = useState<AssistantProblem | null>(null),
    [associationReviewTarget, setAssociationReviewTarget] = useState<{
      items?: ReviewTarget[];
      mode?: "missing" | "all";
      range?: BatchRange;
      prototype: boolean;
      addedChapter?: { name: string; document: string };
    } | null>(null),
    [automatic, setAutomatic] = useState(
      () => localStorage.getItem("vks.studio.auto-associate") !== "off",
    ),
    [moduleTitle, setModuleTitle] = useState(""),
    [menu, setMenu] = useState<
      (Control & { packageId: string; x: number; y: number }) | null
    >(null);
  const moduleControl = useRef<Control | null>(null),
    control = useRef<Control | null>(null),
    controlIdentity = useRef(""),
    explanations = useRef(
      new Map<string, { answer: Assistance; point: string | null }>(),
    ),
    explanationRequest = useRef<{
      key: string;
      controller: AbortController;
    } | null>(null),
    lastAssist = useRef<{
      control: Control;
      mode: "documents" | "explain";
    } | null>(null),
    assistEpoch = useRef(0),
    confirmedEpoch = useRef(-1),
    assistAbort = useRef<AbortController | null>(null),
    automaticTimer = useRef<ReturnType<typeof setTimeout> | undefined>(
      undefined,
    ),
    menuRef = useRef<HTMLDivElement>(null);
  const [citationChat, setCitationChat] = useState<{
    scope: string;
    key: string;
    documentChat: boolean;
    context: Control | null;
    documentId?: string;
    packageId: string;
    sourceFingerprint: string;
  } | null>(null);
  const chatSources = useMemo(() => chatSourceFingerprint(catalog), [catalog]);
  const [sourcePreview, setSourcePreview] = useState<{
    reference: Citation;
    binding?: Pick<Binding, "id">;
  } | null>(null);
  useEffect(
    () => setSourcePreview(null),
    [
      accountId,
      route.project,
      scope,
      chatSources,
      target,
      assistantMode,
      knowledge,
      editing,
      detached.open,
    ],
  );
  function previewSource(reference: Citation, binding?: Pick<Binding, "id">) {
    setSourcePreview({ reference, binding });
  }
  useEffect(() => {
    const previous = explanations.current.get(controlIdentity.current);
    if (previous && assistant === previous.answer)
      setExplanationStale(
        previous.point !== (active?.point_revision_id || null),
      );
  }, [active?.point_revision_id, assistant]);
  const citationOrigin =
    route.view === "documents" &&
    citationChat?.scope === route.project + scope &&
    citationChat.sourceFingerprint === chatSources
      ? citationChat
      : null;
  const [associationChapter, setAssociationChapter] =
    useState<AssociationChapter | null>(null);
  const documentChat =
    citationOrigin?.documentChat ?? route.view === "documents";
  useEffect(() => {
    if (route.view === "documents" || route.view === "prototype")
      detached.controller.show(documentChat);
  }, [detached.open, documentChat, route.view, detached.controller]);
  async function detachAssistant() {
    if (await detached.controller.open()) {
      detached.controller.show(documentChat);
      setKnowledge(true);
    }
  }

  const prototypeAssistantMode = useRef(assistantMode),
    inDocumentChat = useRef(false);
  const documentChatLabel =
    citationOrigin?.context?.target.label ||
    documentRef?.name ||
    projects.find((project) => project.id === route.project)?.name ||
    "项目知识文档";
  const chatContext: Control | null = citationOrigin
    ? citationOrigin.context
    : documentChat
      ? {
          target: {
            route: "/documents",
            frame_path: [],
            selector: "body",
            label: documentChatLabel,
            state: "",
            open_steps: [],
          },
          context: {
            scope: "module",
            page_title: documentChatLabel,
            section_title: "",
            nearby_labels: [],
          },
        }
      : control.current;
  const chatKey =
    citationOrigin?.key ||
    JSON.stringify([
      accountId,
      route.project,
      scope,
      p?.id,
      documentChat ? documentRef?.id || "project-documents" : null,
      !documentChat &&
        chatContext && {
          target: chatContext.target,
          context: chatContext.context,
        },
    ]);
  const chatPackage = citationOrigin?.packageId ?? p?.id ?? "";
  const chatDocument = documentChat
    ? {
        revision_id: citationOrigin
          ? citationOrigin.documentId
          : documentRef?.revision_id,
      }
    : undefined;
  const chat = useKnowledgeChat(
    chatKey,
    prefix,
    route.release
      ? { release_id: route.release }
      : { analysis_set_id: route.analysis },
    chatPackage,
    chatContext,
    knowledge,
    chatDocument,
    chatSources,
    async (operations) => {
      const [c, b] = await Promise.all([
        api<Catalog>(`${prefix}/catalog?${scope}&separate_graph_material=true`),
        bindingPath ? api<Binding[]>(bindingPath) : Promise.resolve([] as Binding[]),
      ]);
      const changed = operations.find(
        (operation) => operation.kind === "document",
      );
      if (
        changed?.revision_id &&
        documentChat &&
        documentRef?.id === changed.document_id
      )
        navigate({ doc: changed.revision_id, section: "" }, true);
      setCitationChat((previous) =>
        previous
          ? {
              ...previous,
              sourceFingerprint: chatSourceFingerprint(c),
              documentId:
                changed?.revision_id &&
                previous.documentId === documentRef?.revision_id
                  ? changed.revision_id
                  : previous.documentId,
            }
          : null,
      );
      setCatalog(c);
      setBindings(b);
      setLoadedBindingPath(bindingPath);
      if (operations.some((operation) => operation.kind === "binding")) {
        if (assistant) setExplanationStale(true);
        setRelated(null);
      }
      if (active)
        setActive(b.find((binding) => binding.id === active.id) || null);
    },
  );
  useEffect(() => {
    setAssociationChapter(null);
    setPrototypeChapter(null);
  }, [route.project, scope, route.doc, route.view]);
  const inFixedVersion = route.view === "versions" && route.version_read === "yes";
  const openFixedVersion = useCallback((releaseId: string, documentId = "") => {
    setFailedScope("");
    setError("");
    navigate({
      view: "versions",
      analysis: "",
      release: "",
      version_tab: "history",
      version_read: "yes",
      selected_commit: "",
      selected_release: releaseId,
      history_object: documentId,
      history_domain: documentId ? "documents" : "",
    }, true);
  }, [navigate]);
  const reload = useCallback(async ({
    destinationGeneration, prepared, waitForDocumentBindings = false, verifyBinding, expandIndex,
  }: {
    destinationGeneration?: number;
    prepared?: PreparedCatalog;
    expandIndex?: Catalog;
    waitForDocumentBindings?: boolean;
    verifyBinding?: URLSearchParams;
  } = {}) => {
    if (currentScope.current !== prefix + scope) return;
    deferredScope.current = "";
    const epoch = ++loadEpoch.current;
    if (destinationGeneration !== undefined)
      authorizingGeneration.current = destinationGeneration;
    bindingRequest.current?.controller.abort();
    bindingRequest.current = undefined;
    setLoadedBindingPath("");
    const readCatalog = () => api<Catalog>(`${prefix}/catalog?${scope}&separate_graph_material=true`);
    const c = await (prepared?.scope === prefix + scope
      ? prepared.result.then((catalog) =>
          catalog?.selection_version === prepared.selection &&
            (!catalog.prototype_only || ["", "prototype", "links"].includes(getRoute().view)) ? catalog : readCatalog(),
        )
      : readCatalog());
    if (epoch !== loadEpoch.current) return;
    const current = getRoute();
    if (c.storage_format === "state_root" && c.release_id === current.release &&
        (current.view === "documents" || !current.view)) {
      loadEpoch.current++;
      openFixedVersion(current.release, current.doc);
      return;
    }
    if (destinationGeneration !== undefined)
      authorizedGeneration.current = destinationGeneration;
    loadedScope.current = prefix + scope;
    setExpandedIndex(expandIndex?.prototype_only && c.editable && !c.release_id &&
      expandIndex.analysis_set_id === c.analysis_set_id && expandIndex.selection_version === c.selection_version
      ? { from: expandIndex, to: c } : undefined);
    setCatalog(c);
    const path = desiredBindings.current;
    const readInBackground = !waitForDocumentBindings && path.includes("document_revision_id=");
    // The management list no longer loads every binding. Verify a saved
    // item by its ID or prototype page without replacing the active view.
    const readback = !path && verifyBinding
      ? api<Binding[]>(`${prefix}/bindings?${scope}&${verifyBinding}`)
      : undefined;
    const b = readInBackground ? [] : await (readback ?? readBindings(path)).catch((error) => {
      if (desiredBindings.current !== path || epoch !== loadEpoch.current) return [];
      throw error;
    });
    if (epoch === loadEpoch.current) return { c, b };
  }, [prefix, scope, openFixedVersion, readBindings]);
  const waitingForIndex = managedDraft && !management && !editing && !picking && !knowledge && referenceSearch !== generation;
  const expandCatalog = !deferStorageCatalog && !deferGraphCatalog && catalog?.prototype_only && !waitingForIndex &&
    (!inPrototype || knowledge || editing || picking || referenceSearch === generation) ? catalog : undefined;
  useEffect(() => {
    if (!expandCatalog) return;
    const requestedScope = prefix + scope;
    let cancelled = false;
    void reload({ expandIndex: expandCatalog }).catch((error) => {
      if (cancelled || currentScope.current !== requestedScope) return;
      if (getRoute().view === "documents") setFailedScope(requestedScope);
      setError(text(error));
    });
    return () => { cancelled = true; };
  }, [expandCatalog, prefix, scope, reload]);
  useEffect(() => {
    if (invalid) return;
    if (savedMaterials) {
      navigate(materialsWorkspaceRoute(), true, { vksReturnKey: undefined });
      return;
    }
    const opened = openedOnCurrentNavigation.current;
    openedOnCurrentNavigation.current = "";
    const workspaceAlreadyOpened = !route.release && opened === `${route.project}:${route.analysis}`;
    let cancelled = false;
    const requests = new AbortController();
    const projectList = api<{ id: string; name: string }[]>("/projects?limit=100", { signal: requests.signal })
      .then((p) => {
        if (cancelled) return;
        setProjects(p);
        if (!route.project && p[0]) navigate({ project: p[0].id }, true);
        else if (!route.project) navigate({ view: "projects" }, true);
      });
    async function openSelectedProject() {
      if (cancelled || !route.project || route.release || workspaceAlreadyOpened || inFixedVersion || inStorage) return;
      // An explicit draft can be read concurrently. Opening may adopt legacy
      // material, so only use the catalog if it matches the resulting selection.
      const entryUrl = onManagement && route.analysis
        ? `${prefix}/catalog?${scope}&separate_graph_material=true&prototype_entry=`
        : prototypeStartupUrl(route);
      const catalogUrl = entryUrl || (hostedStudio && route.analysis && !deferGraphCatalog && !deferDocuments
        ? `${prefix}/catalog?${scope}&separate_graph_material=true` : undefined);
      const prefetched = prefetchedPrototype.current;
      prefetchedPrototype.current = undefined;
      const candidate = catalogUrl && prefetched?.url === catalogUrl
        ? prefetched.result : catalogUrl ? api<Catalog>(catalogUrl, { signal: requests.signal }).catch(() => null) : null;
      const workspace = await api<{ analysis_set_id: string; selection_version: number; editable: boolean }>(
        `/api/v3/projects/${route.project}/materials/open`,
        { ...mutation("POST", { analysis_set_id: route.analysis || null }), signal: requests.signal },
      ).catch((cause) => {
        // Graph review can use a permission-filtered workspace even if the
        // account may not manage the complete selection of materials.
        if (route.view === "business-graphs" && route.analysis && cause instanceof ApiError && cause.status === 403) {
          return undefined;
        }
        throw cause;
      });
      const current = getRoute();
      if (cancelled || current.view === "storage" || !sameWorkspace(route, current)) return;
      if (!workspace) {
        setWorkspaceReady(`${current.project}:${current.analysis}`);
        return;
      }
      if (!workspace.editable && !current.analysis) {
        const version = await api<{ release_id?: string; storage_format: string }>(
          `/api/v5/projects/${current.project}/versioning/context?selector=default`,
          { signal: requests.signal },
        ).catch((reason) => {
          if (reason instanceof ApiError && [403, 404].includes(reason.status)) return undefined;
          throw reason;
        });
        const latest = getRoute();
        if (cancelled || latest.view === "storage" || !sameWorkspace(route, latest)) return;
        if (version?.release_id && version.storage_format === "state_root") {
          openFixedVersion(version.release_id);
          return;
        }
      }
      const key = `${current.project}:${workspace.analysis_set_id}`;
      setEditableWorkspace({ key, editable: workspace.editable, selection: workspace.selection_version });
      if (candidate && workspace.analysis_set_id === current.analysis) {
        preparedCatalog.current = {
          scope: prefix + scope,
          selection: workspace.selection_version,
          result: candidate,
        };
      }
      setWorkspaceReady(key);
      const view = current.view || (
        current.package || current.binding || current.page_ref || pageBinding ? "prototype" : defaultWorkspaceView
      );
      if (!current.analysis || !current.view) {
        openedOnCurrentNavigation.current = key;
        navigate(
          {
            analysis: workspace.analysis_set_id,
            view,
          },
          true,
          history.state || {},
        );
      }
    }
    const opening = route.project
      ? Promise.all([projectList, openSelectedProject()])
      : projectList.then(openSelectedProject);
    void opening.catch((e) => {
      if (!cancelled) {
        setFailedScope(prefix + scope);
        setError(text(e));
      }
    });
    return () => {
      cancelled = true;
      requests.abort();
    };
  }, [invalid, route.project, route.analysis, route.release, navigate, scopeRetry, savedMaterials,
    inFixedVersion, inStorage, openFixedVersion]);
  useEffect(() => {
    if (invalid || savedMaterials || !route.project || (!route.analysis && !route.release)) return;
    if (
      !route.release &&
      workspaceReady !== `${route.project}:${route.analysis}`
    )
      return;
    assistEpoch.current++;
    assistAbort.current?.abort();
    cancelAutomatic();
    control.current = null;
    controlIdentity.current = "";
    explanations.current.clear();
    explanationRequest.current = null;
    moduleControl.current = null;
    setModuleTitle("");
    setDocQuery("");
    setPinned(false);
    setDocked(false);
    setAutomatic(
      (localStorage.getItem(`vks.studio.${route.project}.auto-associate`) ||
        localStorage.getItem("vks.studio.auto-associate")) !== "off",
    );
    setAssistant(null);
    setRelated(null);
    setRetrieving(false);
    setAssisting(false);
    setAssistantError(null);
    setAssociationReviewTarget(null);
    setMenu(null);
    setKnowledge(false);
    setAssistantOptions(false);
    setCatalog(null);
    setStartingPage(undefined);
    setExpandedIndex(undefined);
    setBindings([]);
    setLoadedBindingPath("");
    setActive(null);
    setTarget(null);
    setEditSession(null);
    setPicking(false);
    cancelPendingReveal();
    settledReveal.current = -1;
    setPreviewPosition(null);
    setViewDoc(null);
    setBookMounted(false);
    setMountedPrototypeId("");
    setSourcePackage("");
    pendingNativeLocation.current = null;
    setError("");
    setFailedScope("");
    let cancelled = false;
    deferredScope.current = "";
    if (deferGraphCatalog) return;
    if (deferDocuments && (draftShell || deferStorageCatalog)) {
      deferredScope.current = prefix + scope;
      return;
    }
    const prepared = preparedCatalog.current;
    preparedCatalog.current = null;
    void reload({ destinationGeneration: generation, prepared: prepared || undefined }).catch((e) => {
      if (cancelled) return;
      if (
        e instanceof ApiError && e.code === "VKS_VERSION_FORMAT_UNSUPPORTED" &&
        route.release && getRoute().view !== "storage" && ["documents", ""].includes(route.view)
      ) {
        openFixedVersion(route.release, route.doc);
        return;
      }
      setFailedScope(prefix + scope);
      setError(text(e));
    });
    return () => {
      cancelled = true;
      loadEpoch.current++;
    };
  }, [
    route.project,
    route.analysis,
    route.release,
    invalid,
    savedMaterials,
    reload,
    workspaceReady,
    deferGraphCatalog,
    scopeRetry,
    openFixedVersion,
  ]);
  useEffect(() => {
    if (invalid || deferGraphCatalog || deferDocuments || deferredScope.current !== prefix + scope) return;
    deferredScope.current = "";
    if (catalog) return;
    void reload({ destinationGeneration: generation }).catch((error) => {
      if (currentScope.current !== prefix + scope) return;
      setFailedScope(prefix + scope);
      setError(text(error));
    });
  }, [invalid, deferGraphCatalog, deferDocuments, prefix, scope, generation, catalog, reload]);
  useEffect(() => {
    if (deferStorageCatalog || deferGraphCatalog || invalid || !needsFreshCatalog || loadedScope.current !== prefix + scope ||
        !loadedCatalog || authorizingGeneration.current === generation ||
        authorizedGeneration.current === generation) return;
    setFailedScope("");
    void reload({ destinationGeneration: generation }).catch(() => {
      if (isCurrent(generation)) setFailedScope(prefix + scope);
    });
  }, [deferStorageCatalog, deferGraphCatalog, invalid, generation, needsFreshCatalog, loadedCatalog, prefix, scope, reload]);
  useEffect(() => {
    if (route.view === "documents" && originalBook && nativePackage) {
      setBookMounted(true);
      setSourcePackage(nativePackage.id);
    }
  }, [route.view, originalBook, nativePackage?.id]);
  useEffect(() => {
    if ((route.view || "prototype") === "prototype" && p)
      setMountedPrototypeId(p.id);
  }, [route.view, p?.id]);
  useEffect(() => {
    const reported = pendingNativeLocation.current;
    if (!reported || !nativeDetail || reported.path !== nativeDetail.path)
      return;
    pendingNativeLocation.current = null;
    const chapter = nativeDetail.sections.find(
      (section) => section.anchor === reported.anchor,
    );
    if (chapter && route.section !== chapter.revision_id)
      navigate({ section: chapter.revision_id }, true);
  }, [nativeDetail, route.section, navigate]);
  useEffect(() => {
    if (
      route.view === "documents" &&
      !directory &&
      !handbookReader &&
      catalog?.documents.length &&
      (readerChoice === "standard" ||
        (nativePackageModified && route.reader !== "source") ||
        !catalog.documents.some((doc) => doc.native_package_id)) &&
      !route.doc &&
      (route.release
        ? catalog.release_id === route.release
        : catalog.analysis_set_id === route.analysis)
    )
      navigate(
        {
          doc:
            nativePackageModified && route.reader !== "source"
              ? catalog.documents.find(
                  (doc) =>
                    doc.native_package_id === nativePackage?.id &&
                    doc.native_index_modified,
                )?.revision_id ||
                firstNavigationDocument(catalog.navigation, catalog.documents)
              : firstNavigationDocument(catalog.navigation, catalog.documents),
          section: "",
        },
        true,
      );
  }, [
    route.view,
    route.doc,
    route.reader,
    directory,
    readerChoice,
    handbookReader,
    catalog,
    nativePackage?.id,
    nativePackageModified,
    navigate,
  ]);
  useEffect(() => {
    if (!openingFirstPrototype || !packageChoice || !catalog) return;
    const controller = new AbortController();
    const packageKey = packageChoice.package_key || packageChoice.id;
    const params = new URLSearchParams(scope);
    params.set("package", packageKey);
    params.set("directory", "true");
    params.set("limit", "1");
    setPrototypeEntryError(undefined);
    const initialPage = catalog.entry_page
      ? Promise.resolve({ items: [catalog.entry_page] })
      : api<{ items: (RegisteredPage & { menu_group?: string })[] }>(`${prefix}/previews/pages?${params}`, {
      signal: controller.signal,
    });
    void initialPage.then(({ items }) => {
      if (controller.signal.aborted || !isCurrent(generation)) return;
      const first = items[0];
      if (!first?.menu_group) {
        setPrototypeWithoutMenu(prototypeEntryKey);
        return;
      }
      if (first.package_artifact_id !== packageChoice.id) {
        setPrototypeEntryError(generation);
        return;
      }
      const instanceId = prototype.current?.instanceId;
      const retain = instanceId && mountedPrototypeId === packageChoice.id && readyRuntime.current === instanceId
        ? { vksGraphPageRuntime: { instanceId, packageId: packageChoice.id, scope: prefix + scope, pageRef: first.page_ref } }
        : {};
      preparedPage.current = { generation: generation + 1, catalog, page: first };
      navigate({ view: "prototype", package: packageKey, page_ref: first.page_ref }, true, retain);
    }).catch(() => {
      if (!controller.signal.aborted && isCurrent(generation)) setPrototypeEntryError(generation);
    });
    return () => controller.abort();
  }, [openingFirstPrototype, packageChoice?.id, prefix, scope, generation, prototypeEntryKey, prototypeEntryRetry,
    isCurrent, navigate]);
  useEffect(() => {
    if (!catalog || !pageRef || !packageChoice) return;
    if (catalog.entry_page?.page_ref === pageRef && catalog.entry_page.package_artifact_id === packageChoice.id) {
      setResolvedPage({ generation, catalog, page: catalog.entry_page });
      return;
    }
    if (firstPage) {
      setResolvedPage({ generation, catalog, page: firstPage });
      return;
    }
    const controller = new AbortController();
    const params = new URLSearchParams(scope);
    params.set("package", route.package);
    params.set("page_ref", pageRef);
    api<{ items: RegisteredPage[] }>(`${prefix}/previews/pages?${params}`, {
      signal: controller.signal,
    }).then(({ items }) => {
      if (!isCurrent(generation) || controller.signal.aborted) return;
      const match = items.length === 1 && items[0];
      if (match && match.page_ref === pageRef && match.package_artifact_id === packageChoice.id)
        setResolvedPage({ generation, catalog, page: match });
      else reportNavigation(generation, { phase: "failed", message: missingLocation });
    }).catch(() => {
      if (!controller.signal.aborted)
        reportNavigation(generation, { phase: "failed", message: missingLocation });
    });
    return () => controller.abort();
  }, [catalog, pageRef, packageChoice?.id, route.package, prefix, scope, generation, firstPage]);
  useEffect(() => {
    return () => {
      if (pendingReveal.current?.generation === generation) cancelPendingReveal();
    };
  }, [generation]);
  useEffect(() => {
    if (!inPrototype || !catalog) return;
    if ((route.package && !packageChoice) ||
        (bindingId && (preparedBinding || exactLookup?.key === exactKey) && (!linkedBinding || !p))) {
      cancelPendingReveal();
      reportNavigation(generation, { phase: "failed", message: missingLocation });
      return;
    }
    if (bindingId && !linkedBinding) return;
    if (pendingReveal.current || settledReveal.current === generation || !p) return;
    if (prototype.current && readyRuntime.current === prototype.current.instanceId &&
        history.state?.vksPrototypeInstance === prototype.current.instanceId) {
      settledReveal.current = generation;
      reportNavigation(generation, { phase: "located", message: "已返回原型位置" });
      return;
    }
    if (bindingId && linkedBinding) {
      startReveal(p.id, linkedBinding.target, bindingPageOnly, linkedBinding);
      if (!bindingPageOnly && !history.state?.vksFromDocument &&
          initialBinding.current !== route.binding) setKnowledge(true);
      initialBinding.current = "";
    } else if (page) {
      startReveal(p.id, page, true);
    }
  }, [
    inPrototype, generation,
    bindingId, bindingPageOnly, route.package,
    catalog,
    exactKey,
    exactLookup?.key,
    preparedBinding,
    linkedBinding,
    packageChoice?.id,
    p?.id,
    page,
  ]);
  useEffect(() => {
    if (!bindingsReady || editing || !p || !control.current) return;
    if (management?.index) {
      const row = bindingForTarget(management.index.bindings, p.id, control.current.target);
      setActive(previous => previous && row && !row.excluded && previous.id === row.id &&
        previous.binding_version === row.binding_version && previous.point_revision_id === row.point_revision_id
        ? previous : null);
      return;
    }
    const binding = bindingForTarget(bindings, p.id, control.current.target);
    setActive(binding && !binding.excluded ? binding : null);
  }, [bindingsReady, bindings, p?.id, editing, management?.index]);
  useEffect(() => {
    if (!catalog || !documentRef) return;
    const epoch = ++docEpoch.current;
    setDocumentError("");
    documentCache
      .load(route.doc, nativeRead)
      .then((d) => {
        if (epoch === docEpoch.current) {
          setViewDoc({
            cacheId: documentCache.id,
            native: nativeRead,
            document: d,
          });
        }
      })
      .catch((e) => {
        if (epoch === docEpoch.current) setDocumentError(text(e));
      });
    return () => {
      docEpoch.current++;
    };
  }, [documentCache, route.doc, !!documentRef, nativeRead, documentRetry]);
  useEffect(() => {
    if (!draftLinkKey || !catalog) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ analysis_set_id: route.analysis });
    if (route.section) query.set("section_revision_id", route.section);
    const finish = (document?: string) => {
      if (!controller.signal.aborted && isCurrent(generation)) setDraftLink({ key: draftLinkKey, document });
    };
    void api<{ document_revision_id: string; section_revision_id: string | null }>(
      `${prefix}/documents/${encodeURIComponent(route.doc)}/current-location?${query}`,
      { signal: controller.signal },
    ).then(({ document_revision_id: doc, section_revision_id: section }) => {
      if (controller.signal.aborted || !isCurrent(generation)) return;
      if (![...catalog.documents, ...(catalog.graph_documents ?? [])].some((candidate) => candidate.revision_id === doc))
        return finish();
      if (route.section && !section) return finish(doc);
      if (route.doc === doc && route.section === (section || "")) return finish();
      navigate({ doc, section: section || "" }, true, history.state || {});
    }).catch(() => finish());
    return () => controller.abort();
  }, [draftLinkKey, catalog, prefix, route.analysis, route.doc, route.section, generation, isCurrent, navigate]);
  useEffect(() => {
    if (!inDocuments || !catalog || !route.doc || checkingDraftLink) return;
    if (!documentRef || documentError || (viewDoc && route.section &&
        !viewDoc.sections.some((section) => section.revision_id === route.section)))
      reportNavigation(generation, { phase: "failed", message: missingLocation });
  }, [catalog, inDocuments, route.doc, route.section, documentRef, viewDoc, documentError, generation, checkingDraftLink]);
  useEffect(() => {
    if (!viewDoc || !inDocuments || originalBook || (route.section &&
        !viewDoc.sections.some((section) => section.revision_id === route.section))) return;
    const readingPane = reader.current;
    if (!readingPane) return;
    let visibility: IntersectionObserver | undefined;
    let timeout: ReturnType<typeof setTimeout> | undefined;
    const locate = () => {
      if (!isCurrent(generation)) return;
      const container = documentScrollRoot(readingPane);
      const hasRenderedBody = !!readingPane.querySelector(".markdown");
      const saved = history.state?.vksReadingPosition as
        | ReadingPosition
        | undefined;
      if (
        container &&
        saved &&
        sameWorkspace(saved.route, route) &&
        saved.route.doc === route.doc &&
        saved.route.section === route.section &&
        saved.route.reader === route.reader &&
        saved.route.book === route.book
      ) {
        const chapter = readingPane.querySelector("#" + CSS.escape("section-" + saved.chapter));
        if (saved.chapter && !chapter && !hasRenderedBody) return;
        contentObserver.disconnect();
        cancelAnimationFrame(frame);
        clearTimeout(timeout);
        const top =
          chapter && saved.chapterOffset !== undefined
            ? container.scrollTop +
              chapter.getBoundingClientRect().top -
              container.getBoundingClientRect().top -
              saved.chapterOffset
            : saved.top;
        container.scrollTo({ top, behavior: "instant" });
        reportNavigation(generation, { phase: "located", message: "已恢复文档阅读位置" });
        return;
      }
      const fragment = history.state?.vksDocumentFragment;
      const fragmentRequested = fragment?.revision === route.doc && typeof fragment.anchor === "string";
      const anchor = fragmentRequested ? findMarkdownAnchor(readingPane, fragment.anchor) : undefined;
      const position = route.section
        ? readingPane.querySelector("#" + CSS.escape("section-" + route.section))
        : anchor || readingPane.querySelector(".document-title");
      if (!position || fragmentRequested && !anchor && !hasRenderedBody) return;
      contentObserver.disconnect();
      cancelAnimationFrame(frame);
      if ((route.section || anchor) && position && container?.contains(position)) {
        scrollToDocumentSection(container, position as HTMLElement, "instant");
      } else if (!(route.section || anchor)) {
        container?.scrollTo({ top: 0, behavior: "instant" });
      }
      if (fragmentRequested && !anchor) setNotice("已打开文档，未找到链接指定的位置");
      if (window.IntersectionObserver) {
        visibility = new IntersectionObserver(([entry]) => {
          if (!entry.isIntersecting) return;
          visibility?.disconnect();
          clearTimeout(timeout);
          reportNavigation(generation, {
            phase: "located",
            message: route.section ? "已定位到指定章节" : anchor ? "已定位到文档链接" : "已打开指定文档修订",
          });
        }, { root: container });
        visibility.observe(position);
      }
    };
    const contentObserver = new MutationObserver(locate);
    contentObserver.observe(readingPane, { childList: true, subtree: true });
    const frame = requestAnimationFrame(locate);
    timeout = setTimeout(() => {
      contentObserver.disconnect();
      visibility?.disconnect();
      reportNavigation(generation, { phase: "failed", message: "未能在阅读区定位指定位置" });
    }, 5000);
    return () => {
      cancelAnimationFrame(frame);
      contentObserver.disconnect();
      visibility?.disconnect();
      clearTimeout(timeout);
    };
  }, [viewDoc?.revision_id, route.section, inDocuments, originalBook, handbookReader, generation]);
  useEffect(() => {
    if (route.view !== "prototype") {
      documentReveal.current = false;
    }
  }, [route.view, route.project, scope]);
  useEffect(() => {
    if (!editDocId) {
      setEditDoc(null);
      return;
    }
    const epoch = ++editEpoch.current;
    api<Document>(`${prefix}/documents/${editDocId}?${scope}`)
      .then((d) => {
        if (epoch === editEpoch.current) setEditDoc(d);
      })
      .catch((e) => setError(text(e)));
    return () => {
      editEpoch.current++;
    };
  }, [editDocId, prefix, scope]);
  useEffect(() => {
    const clamp = () =>
      setLauncherPosition((p) =>
        p
          ? {
              left: Math.max(8, Math.min(innerWidth - 62, p.left)),
              top: Math.max(8, Math.min(innerHeight - 62, p.top)),
            }
          : null,
      );
    window.addEventListener("resize", clamp);
    return () => {
      window.removeEventListener("resize", clamp);
      launcherCleanup.current?.();
    };
  }, []);
  useEffect(() => {
    if (!menu) return;
    menuRef.current
      ?.querySelector<HTMLButtonElement>("button")
      ?.focus({ preventScroll: true });
    const dismiss = (e: PointerEvent) => {
      if (!menuRef.current?.contains(e.target as Node)) setMenu(null);
    };
    window.addEventListener("pointerdown", dismiss);
    const resize = () => setMenu(null);
    window.addEventListener("resize", resize);
    return () => {
      window.removeEventListener("pointerdown", dismiss);
      window.removeEventListener("resize", resize);
    };
  }, [menu]);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented) {
        setMenu(null);
        if (!document.querySelector("dialog[open]")) setFocusPrototype(false);
      }
    };
    window.addEventListener("keydown", keys);
    return () => window.removeEventListener("keydown", keys);
  }, []);
  function cancelAutomatic() {
    clearTimeout(automaticTimer.current);
    automaticTimer.current = undefined;
  }
  function automaticPreference(enabled: boolean) {
    setAutomatic(enabled);
    localStorage.setItem(
      `vks.studio.${route.project}.auto-associate`,
      enabled ? "on" : "off",
    );
    if (automaticTimer.current !== undefined) {
      cancelAutomatic();
      setAssisting(false);
    }
  }
  function collapseAssistant() {
    if (saving) return;
    if (detached.open) detached.controller.attach();
    setEditSession(null);
    setKnowledge(false);
    setAssistantOptions(false);
    setAssociationReviewTarget(null);
    requestAnimationFrame(() =>
      assistantTrigger.current?.focus({ preventScroll: true }),
    );
  }
  function toggleAssistant() {
    if (detached.open) {
      detached.controller.open();
      setKnowledge(true);
      return;
    }
    if (knowledge) {
      collapseAssistant();
      return;
    }
    setKnowledge(true);
    setAssistantOptions(false);
    if (documentChat) {
      switchKnowledge("chat");
      return;
    }
    setAssistantMode("documents");
    // Opening the panel during a bookmark restore must keep the saved binding
    // until the runtime has reported the corresponding target.
    if (
      !control.current &&
      moduleControl.current &&
      (!route.binding || settledReveal.current === generation)
    )
      void assist(moduleControl.current, "documents", false, false);
  }
  function controlForTarget(t: Target, samePackage = true): Control {
    const current = samePackage ? control.current : null;
    if (current && sameTarget(current.target, t))
      return { ...current, target: t };
    const module = samePackage ? moduleControl.current : null;
    const samePage =
      module?.target.route === t.route &&
      JSON.stringify(module?.target.frame_path) ===
        JSON.stringify(t.frame_path);
    // Legacy action/picker events carry only a locator. Keep that exact target
    // and use only known page context; never reuse a previous control's popup
    // heading or nearby labels for a newly selected input.
    return {
      target: t,
      context: {
        scope: t.selector === "body" ? "module" : "control",
        page_title: samePage && module ? module.context.page_title : t.label,
        section_title: "",
        nearby_labels: [],
      },
    };
  }
  function explanationIdentity(c: Control) {
    return JSON.stringify([
      accountId,
      route.project,
      scope,
      p?.id,
      chatSources,
      c.target.route,
      c.target.frame_path,
      c.target.selector,
      c.target.label,
      c.target.state,
    ]);
  }
  function chooseControl(
    c: Control,
    preserveMode = false,
    keepExplanation = false,
    keepBindingRoute = false,
  ) {
    const identity = explanationIdentity(c);
    if (
      control.current &&
      controlIdentity.current === identity &&
      sameTarget(control.current.target, c.target)
    ) {
      // Nearby labels and repeated runtime notices are not a new target.
      control.current = c;
      return;
    }
    assistEpoch.current++;
    assistAbort.current?.abort();
    cancelAutomatic();
    control.current = c;
    controlIdentity.current = identity;
    if (!preserveMode) setAssistantMode("documents");
    lastAssist.current = null;
    setTarget(c.target);
    const matchingBinding = currentBindingForTarget(p?.id, c.target);
    const selectedBinding = matchingBinding?.excluded
      ? null
      : matchingBinding || null;
    setActive(selectedBinding);
    if (
      !keepBindingRoute &&
      route.binding &&
      selectedBinding?.id !== route.binding
    )
      navigate({ binding: "" }, true);
    const previousExplanation = explanations.current.get(identity);
    if (previousExplanation) {
      setAssistant(previousExplanation.answer);
      setExplanationStale(
        previousExplanation.point !==
          (selectedBinding?.point_revision_id || null),
      );
    } else if (!keepExplanation) {
      setAssistant(null);
      setExplanationStale(false);
    }
    setRelated(null);
    setRetrieving(false);
    setAssistantError(null);
    setAssociationReviewTarget(null);
    setAssisting(false);
  }
  function switchKnowledge(mode: "documents" | "explain" | "chat") {
    setAssistantMode(mode);
    if (mode === "chat") {
      if (
        explanationRequest.current &&
        !explanationRequest.current.controller.signal.aborted
      )
        return;
      assistEpoch.current++;
      assistAbort.current?.abort();
      cancelAutomatic();
      setAssisting(false);
      setRetrieving(false);
      return;
    }
    if (!control.current) return;
    if (mode === "documents" && related) return;
    if (mode === "explain" && assistant) return;
    void assist(
      control.current,
      mode,
      mode === "documents" && active?.validity_status !== "valid",
    );
  }
  useEffect(() => {
    if (!documentChat) {
      if (inDocumentChat.current) {
        inDocumentChat.current = false;
        setAssistantMode(prototypeAssistantMode.current);
      }
      return;
    }
    if (!inDocumentChat.current) prototypeAssistantMode.current = assistantMode;
    inDocumentChat.current = true;
    // Document questions use their own scope, even when the assistant remained
    // open while navigating away from a prototype control.
    assistEpoch.current++;
    assistAbort.current?.abort();
    cancelAutomatic();
    setAssistantMode("chat");
    setAssisting(false);
    setRetrieving(false);
  }, [documentChat]);
  async function assist(
    c: Control,
    mode: "documents" | "explain",
    refresh = false,
    revealPanel = true,
  ) {
    if (mode === "explain" && associationBlocked) {
      setNotice(associationBlocked);
      return;
    }
    if (editing || !p) {
      setNotice("请先保存或取消当前编辑");
      return;
    }
    const identity = explanationIdentity(c);
    const explainingThisTarget =
      explanationRequest.current?.key === identity &&
      !explanationRequest.current.controller.signal.aborted;
    if (mode === "documents" && !revealPanel && explainingThisTarget) return;
    if (mode === "explain" && !refresh && explainingThisTarget) {
      setAssistantMode("explain");
      if (revealPanel) setKnowledge(true);
      return;
    }
    const sameControl =
      !!control.current &&
      sameTarget(control.current.target, c.target) &&
      controlIdentity.current === identity;
    chooseControl(c, false, sameControl);
    lastAssist.current = { control: c, mode };
    setAssistantMode((previous) =>
      !revealPanel && previous === "chat" ? "chat" : mode,
    );
    setMenu(null);
    if (revealPanel) {
      setKnowledge(true);
      setAssistantOptions(false);
    }
    const existing = currentBindingForTarget(p.id, c.target);
    if (existing?.excluded) {
      setAssistantError({ message: "此关联已被移除，自动关联不会恢复它；可在知识管理中恢复。" });
      return;
    }
    const previousExplanation = explanations.current.get(identity);
    if (mode === "explain" && !refresh && previousExplanation) {
      setAssistant(previousExplanation.answer);
      setExplanationStale(
        previousExplanation.point !== (existing?.point_revision_id || null),
      );
      return;
    }
    setAssistantError(null);
    assistAbort.current?.abort();
    cancelAutomatic();
    const epoch = ++assistEpoch.current,
      controller = new AbortController();
    assistAbort.current = controller;
    if (mode === "explain") {
      explanationRequest.current = { key: identity, controller };
      setAssisting(true);
    }
    const lookupPayload = {
      ...(route.release
        ? { release_id: route.release }
        : { analysis_set_id: route.analysis }),
      package_id: p.id,
      target: c.target,
      context: c.context,
      mode,
      refresh,
    };
    const payload = lookupPayload;
    let matches: Related | null =
      existing &&
      existing.validity_status === "valid" &&
      existing.sections.length > 0
        ? {
            title: existing.title,
            sections: existing.sections,
            binding_id: existing.id,
            excluded: false,
            origin: "binding",
            model_available: true,
            selection_version: catalog?.selection_version || 0,
            elapsed_ms: 0,
          }
        : null;
    if (matches) setRelated(matches);
    else {
      setRetrieving(true);
      try {
        matches = await api<Related>(`${prefix}/related`, {
          ...mutation("POST", lookupPayload),
          signal: controller.signal,
        });
        if (epoch !== assistEpoch.current) return;
        setRelated(matches);
        if (matches.vector_available && matches.origin !== "binding" && !existing && !matches.binding_id) {
          void api<Related>(`${prefix}/semantic`, {
            ...mutation("POST", lookupPayload),
            signal: controller.signal,
          })
            .then((result) => {
              if (
                epoch === assistEpoch.current &&
                confirmedEpoch.current !== epoch
              )
                setRelated(result);
            })
            .catch(() => {});
        }
      } catch (e) {
        if (explanationRequest.current?.controller === controller)
          explanationRequest.current = null;
        if (epoch === assistEpoch.current && !controller.signal.aborted) {
          setAssistantError(assistantProblem(e));
          setAssisting(false);
        }
        return;
      } finally {
        if (epoch === assistEpoch.current) setRetrieving(false);
      }
    }
    if (matches.excluded) {
      if (explanationRequest.current?.controller === controller)
        explanationRequest.current = null;
      setAssistantError({ message: "此关联已被移除，自动关联不会恢复它。" });
      setAssisting(false);
      return;
    }
    if (
      mode === "documents" &&
      // The authorized related response can arrive before the much larger
      // binding list. Reuse that exact saved identity rather than generating
      // again because this render's local list is still empty.
      (existing || matches.binding_id)
    )
      return;
    if (
      mode === "documents" &&
      (associationBlocked || !automatic || !matches.model_available || !matches.sections.length)
    )
      return;
    const runModel = async () => {
      if (epoch !== assistEpoch.current || controller.signal.aborted) return;
      setAssisting(true);
      try {
        const modelRequest = mutation("POST", payload);
        const result = await api<Assistance>(
          `${prefix}/${mode === "explain" ? "explain" : "assist"}`,
          {
            ...modelRequest,
            signal: controller.signal,
          },
        );
        if (epoch !== assistEpoch.current) return;
        confirmedEpoch.current = epoch;
        if (mode === "explain") {
          explanations.current.set(identity, {
            answer: result,
            point: existing?.point_revision_id || null,
          });
          while (explanations.current.size > 32)
            explanations.current.delete(
              explanations.current.keys().next().value!,
            );
          setAssistant(result);
          setExplanationStale(false);
        }
        if (result.saved && assistant) setExplanationStale(true);
        if (mode === "explain") return;
        if (refresh && !result.saved && result.cached && result.binding_id && result.retrieval) {
          setNotice(result.retrieval);
        }
        if (result.sections.length && (!existing || result.saved))
          setRelated((previous) =>
            previous
              ? {
                  ...previous,
                  title: result.title,
                  sections: result.sections,
                  binding_id: result.binding_id,
                  origin: result.saved ? "binding" : "retrieval",
                }
              : previous,
          );
        // Read back the committed binding without clearing the current list
        // or temporarily replacing it with the pre-request binding.
        ++loadEpoch.current;
        const [c, b] = await Promise.all([
          api<Catalog>(`${prefix}/catalog?${scope}&separate_graph_material=true`),
          api<Binding[]>(`${prefix}/bindings?${scope}`),
        ]);
        if (epoch !== assistEpoch.current) return;
        const savedBinding = b.find(
          (binding) => binding.id === result.binding_id && !binding.excluded,
        );
        setCatalog(c);
        setBindings(b);
        setLoadedBindingPath(bindingPath);
        setActive(savedBinding || existing || null);
      } catch (e) {
        if (epoch === assistEpoch.current && !controller.signal.aborted)
          setAssistantError(assistantProblem(e));
      } finally {
        if (explanationRequest.current?.controller === controller)
          explanationRequest.current = null;
        if (epoch === assistEpoch.current) setAssisting(false);
      }
    };
    if (mode === "documents") {
      setAssisting(true);
      automaticTimer.current = setTimeout(() => {
        automaticTimer.current = undefined;
        void runModel();
      }, 350);
    } else await runModel();
  }
  function openReassociation() {
    const selected = control.current;
    if (!selected || !p || !catalog?.editable || !bindingsReady || associationBlocked) return;
    const current = bindingForTarget(management?.index?.bindings ?? bindings, p.id, selected.target);
    if (current?.excluded) return;
    setAssistantMode("documents");
    setAssistantOptions(false);
    setAssistantError(null);
    setAssociationReviewTarget({
      prototype: true,
      items: [
        {
          package_id: p.id,
          target: selected.target,
          context: selected.context,
          enrich: current?.validity_status === "valid" && current.origin === "model",
          binding_id: current?.id,
          binding_version: current?.binding_version,
          point_revision_id: current?.point_revision_id,
          title: current?.title || selected.target.label,
        },
      ],
    });
  }
  async function associationSaved(savedId?: string) {
    const selected = associationReviewTarget;
    const item = selected?.items?.length === 1 ? selected.items[0] : null;
    const id = savedId || item?.binding_id;
    const verifyBinding = item ? new URLSearchParams(id
      ? { binding_id: id }
      : { package_id: item.package_id, route: item.target.route, frame_path: JSON.stringify(item.target.frame_path) }
    ) : undefined;
    const loaded = await reload({ waitForDocumentBindings: true, verifyBinding });
    if (!loaded)
      throw new Error("关联已保存，但最新内容尚未读回，请重新读取。");
    const match = item
      ? bindingForTarget(loaded.b, item.package_id, {
          ...item.target,
          state: item.target.state || "",
          open_steps: item.target.open_steps || [],
        })
      : null;
    const saved = match?.excluded ? null : match;
    if (item && !saved)
      throw new Error("关联已保存，但最新内容尚未读回，请刷新关联列表。");
    if (
      saved &&
      saved.package_id === p?.id &&
      control.current &&
      sameTarget(saved.target, control.current.target)
    ) {
      setActive(saved);
      setRelated({
        title: saved.title,
        sections: saved.sections,
        binding_id: saved.id,
        excluded: false,
        origin: "binding",
        model_available: true,
        selection_version: loaded.c.selection_version,
        elapsed_ms: 0,
      });
      if (assistant) setExplanationStale(true);
    }
    setAssociationReviewTarget(null);
    setNotice("已确认保存关联并读取最新内容");
  }
  function sendPendingReveal() {
    const runtime = prototype.current;
    const pending = pendingReveal.current;
    if (
      runtime &&
      readyRuntime.current === runtime.instanceId &&
      pending &&
      isCurrent(pending.generation) &&
      pending.packageId === p?.id &&
      pending.instanceId !== runtime.instanceId
    ) {
      pending.instanceId = runtime.instanceId;
      pending.requestId = runtime.send("target.reveal", {
        target: pending.target,
        page_only: pending.pageOnly,
      });
      if (pending.timeout === undefined) {
        pending.timeout = setTimeout(() => {
          if (pendingReveal.current !== pending || !isCurrent(pending.generation)) return;
          settledReveal.current = pending.generation;
          cancelPendingReveal();
          reportNavigation(pending.generation, {
            phase: "failed", message: "原型定位超时，请重试或打开原型包目录",
          });
        }, 15000);
      }
      reportNavigation(pending.generation, { phase: "locating", message: "正在定位原型…" });
    }
  }
  function cancelPendingReveal() {
    const runtime = prototype.current;
    if (runtime && pendingReveal.current?.instanceId === runtime.instanceId)
      runtime.send("target.cancel");
    clearTimeout(pendingReveal.current?.timeout);
    pendingReveal.current = null;
    documentReveal.current = false;
  }
  function onRuntime(event: RuntimeEvent) {
    if (prototype.current?.instanceId !== event.runtime_instance_id) return;
    if (event.type === "prototype.position" && runtimePackage) {
      if (!isCurrent(generation)) return;
      setPreviewPosition({
        instanceId: event.runtime_instance_id,
        packageId: runtimePackage.id,
        scope: prefix + scope,
        position: event.payload as PrototypePosition | null,
      });
      return;
    }
    if (event.type === "context.changed") readyRuntime.current = event.runtime_instance_id;
    if (!isCurrent(generation)) return;
    markers.receive(event);
    if (event.type === "prototype.escape" && inPrototype) setFocusPrototype(false);
    if (event.type === "prototype.search" && inPrototype && !editing && !picking && catalog)
      setReferenceSearch(generation);
    const locatingDestination = inPrototype && !!(bindingId || pageRef) && settledReveal.current !== generation;
    if (event.type === "material.loaded" && inPrototype && catalog?.prototype_only && pageRef &&
        page?.page_ref === pageRef && page.package_artifact_id === p?.id && prototypeMaterial?.isEntry)
      setStartingPage({ generation, catalog, page });
    if (event.type === "material.loaded" && picking)
      prototype.current?.send("picker.start");
    if (event.type === "context.dismiss") {
      setMenu(null);
      return;
    }
    if (
      ["knowledge.request", "context.menu", "control.activated"].includes(
        event.type,
      )
    ) {
      const c = event.payload as Control & {
        mode?: string;
        x?: number;
        y?: number;
      };
      if (
        !c ||
        !isTarget(c.target) ||
        !c.context ||
        typeof c.context.page_title !== "string" ||
        typeof c.context.section_title !== "string" ||
        !Array.isArray(c.context.nearby_labels)
      )
        return;
      if (route.view && route.view !== "prototype") return;
      if (event.type === "control.activated" && (pendingReveal.current || locatingDestination)) return;
      if (editing) {
        if (event.type !== "control.activated")
          setNotice("请先保存或取消当前编辑");
        return;
      }
      if (event.type === "context.menu" && p) {
        chooseControl(c);
        setMenu({
          ...c,
          packageId: p.id,
          x: Math.max(8, Math.min(c.x || 8, innerWidth - 292)),
          y: Math.max(8, Math.min(c.y || 8, innerHeight - 230)),
        });
      } else if (event.type === "knowledge.request")
        void assist(c, c.mode === "documents" ? "documents" : "explain");
      else if (!pinned) {
        chooseControl(c);
        if (
          automatic &&
          !documentReveal.current &&
          (route.view || "prototype") === "prototype" &&
          !existingBindingStopsAutomatic(c.target)
        )
          void assist(c, "documents", false, false);
      }
      return;
    }
    if (event.type === "context.changed") {
      sendPendingReveal();
      const unchanged = event.payload as {
        module?: Control;
        route?: string;
        frame_path?: string[];
      };
      if (
        !picking &&
        !editing &&
        control.current &&
        controlIdentity.current === explanationIdentity(control.current) &&
        ((unchanged.module &&
          moduleControl.current &&
          isTarget(unchanged.module.target) &&
          sameTarget(unchanged.module.target, moduleControl.current.target)) ||
          (!unchanged.module &&
            unchanged.route === control.current.target.route &&
            JSON.stringify(unchanged.frame_path) ===
              JSON.stringify(control.current.target.frame_path)))
      ) {
        if (unchanged.module) {
          moduleControl.current = unchanged.module;
          setModuleTitle(unchanged.module.target.label);
        }
        return;
      }
      const c = event.payload as {
        route?: string;
        frame_path?: string[];
        module?: Control;
      };
      const moduleChanged = !!(
        c.module &&
        moduleControl.current &&
        !sameTarget(c.module.target, moduleControl.current.target)
      );
      if (c.module && isTarget(c.module.target)) {
        moduleControl.current = c.module;
        setModuleTitle(c.module.target.label);
      }
      if (
        pendingReveal.current ||
        locatingDestination
      )
        return;
      assistEpoch.current++;
      assistAbort.current?.abort();
      cancelAutomatic();
      setAssisting(false);
      if (moduleChanged && route.binding) navigate({ binding: "" }, true);
      if (
        !pinned &&
        target &&
        c.route !== target.route &&
        JSON.stringify(c.frame_path) === JSON.stringify(target.frame_path)
      ) {
        setAssistant(null);
        setRelated(null);
        setRetrieving(false);
        setAssistantError(null);
        setAssociationReviewTarget(null);
        control.current = null;
        setActive(null);
        setTarget(null);
      }
      setMenu((previous) =>
        previous &&
        JSON.stringify(previous.target.frame_path) ===
          JSON.stringify(c.frame_path) &&
        previous.target.route !== c.route
          ? null
          : previous,
      );
      if (
        c.module &&
        isTarget(c.module.target) &&
        !pinned &&
        !editing &&
        !picking &&
        (!route.binding || moduleChanged) &&
        !pendingReveal.current
      ) {
        chooseControl(c.module);
        if (
          automatic &&
          !documentReveal.current &&
          (route.view || "prototype") === "prototype" &&
          !existingBindingStopsAutomatic(c.module.target)
        )
          void assist(c.module, "documents", false, false);
      }
    }
    if (event.type === "picker.started" && picking)
      setNotice("请点击需要关联的原型控件；按 Esc 或点击取消结束");
    if (event.type === "picker.cancelled") setPicking(false);
    if (
      event.type === "command.result" &&
      pendingReveal.current?.requestId === event.request_id &&
      pendingReveal.current.instanceId === event.runtime_instance_id &&
      pendingReveal.current.packageId === p?.id &&
      isCurrent(pendingReveal.current.generation)
    ) {
      const pending = pendingReveal.current;
      settledReveal.current = pending.generation;
      cancelPendingReveal();
      const result = event.payload as RevealResult | null;
      const matchingPage = !!result?.route && Array.isArray(result.frame_path) &&
        samePage(pending.target, { route: result.route, frame_path: result.frame_path });
      if (!matchingPage || !result?.navigation_level) {
        reportNavigation(pending.generation, {
          phase: "failed", message: result?.message || "原型定位没有收到有效回执",
        });
      } else if (pending.pageOnly && result.ok && result.navigation_level === "page") {
        setPreviewPosition({
          instanceId: event.runtime_instance_id,
          packageId: pending.packageId,
          scope: prefix + scope,
          position: typeof result.observed_state === "string"
            ? { ...pending.target, state: result.observed_state }
            : null,
        });
        reportNavigation(pending.generation, {
          phase: pageRef || pageBinding ? "located" : "degraded",
          message: result.message,
        });
      } else {
        const binding = pending.binding;
        const controlLocated = !!(binding && result.ok && isTarget(result.target) &&
          samePage(binding.target, result.target) &&
          binding.target.selector === result.target.selector &&
          binding.target.label === result.target.label);
        const exactState = binding?.target.state
          ? result.state_verified && result.navigation_level === "state" &&
            result.observed_state === binding.target.state
          : !result.observed_state;
        if (controlLocated && binding) {
          // A saved binding still identifies the requested knowledge even
          // when the visible control's current state cannot be verified.
          chooseControl(controlForTarget(binding.target), false, false, true);
          setActive(binding);
        }
        reportNavigation(pending.generation, {
          phase: controlLocated && exactState ? "located" : "degraded",
          message: controlLocated && !exactState
            ? "控件可见，无法核验指定状态"
            : result.message,
        });
      }
    }
    if (event.type !== "target.selected" && event.type !== "action.activated")
      return;
    const t = event.payload;
    setMenu(null);
    if (!isTarget(t)) return;
    if (event.type === "target.selected") {
      if (!checkBindingsReady()) {
        setPicking(false);
        return;
      }
      setPicking(false);
      if (!p) return;
      beginBindingEdit(p.id, t, bindingForTarget(bindings, p.id, t));
      setNotice("已选中控件，请选择文档章节并保存说明");
    } else if (!pinned && !editing && !pendingReveal.current && !locatingDestination) {
      // Editable elements emit action.activated without control.activated.
      // Keep the displayed target and the assistant/chat context together.
      // Compare the synchronous ref so a richer preceding event is preserved.
      if (!control.current || !sameTarget(control.current.target, t))
        chooseControl(controlForTarget(t));
      else {
        control.current = controlForTarget(t);
        setTarget(t);
        const binding = bindingForTarget(bindings, p?.id, t);
        setActive(binding?.excluded ? null : binding || null);
      }
    }
  }
  function checkBindingsReady() {
    if (bindingsReady) return true;
    setNotice("正在加载关联，请稍后再编辑");
    return false;
  }
  function startPicker() {
    if (!checkBindingsReady()) return;
    if (editing) {
      setNotice("请先保存或取消当前编辑");
      return;
    }
    assistEpoch.current++;
    assistAbort.current?.abort();
    cancelAutomatic();
    setAssisting(false);
    setRetrieving(false);
    setPicking(true);
    cancelPendingReveal();
    setAssistantOptions(false);
    setKnowledge(false);
    prototype.current?.send("picker.start");
    if (!inPrototype) navigate({ view: "prototype" });
    setNotice("正在准备选择原型控件…");
  }
  const openDoc = useCallback(
    (c: Citation, b?: Pick<Binding, "id">) => {
      pendingNativeLocation.current = null;
      const relatedBinding = b && (management?.index?.bindings ?? bindings).find((item) =>
        item.id === b.id && !item.excluded && item.package_id === p?.id,
      );
      const fromPrototype = !route.view || route.view === "prototype";
      const location = {
        view: "documents",
        doc: c.document_revision_id,
        section: c.revision_id,
        reader: "",
        ...(relatedBinding && p && {
          binding: relatedBinding.id,
          package: p.package_key || p.id,
          page_ref: "",
        }),
      };
      if (fromPrototype) {
        jump(location, { vksPrototypeInstance: prototype.current?.instanceId });
      } else if (route.view === "documents" && route.doc &&
          route.doc !== c.document_revision_id && reader.current) {
        jump(location, { vksReadingPosition: readingPosition(reader.current) });
      } else {
        navigate(location);
      }
      setKnowledge(detached.open);
      if (detached.open) window.focus();
    },
    [navigate, jump, route.view, route.doc, detached.open, bindings, management?.index, p],
  );
  function existingBindingStopsAutomatic(target: Target) {
    return !!currentBindingForTarget(p?.id, target);
  }
  function startReveal(
    packageId: string, target: Pick<Target, "route" | "frame_path">,
    pageOnly: boolean, binding?: Binding,
  ) {
    reportNavigation(generation, { phase: "runtime", message: "正在等待原型运行环境…" });
    pendingReveal.current = {
      generation,
      packageId,
      target,
      binding,
      pageOnly,
    };
    sendPendingReveal();
  }
  function reveal(b: Pick<Binding, "package_id" | "excluded" | "id">, fromDocument?: { pageOnly: boolean; position: ReadingPosition }) {
    const destination = prototypePackages.find(
      (pack) => pack.id === b.package_id,
    );
    if (!destination || b.excluded) return;
    setEditSession(null);
    setKnowledge(!fromDocument);
    setAssistantOptions(false);
    const binding = fromDocument?.pageOnly ? "" : b.id;
    const location = {
      view: "prototype",
      binding,
      package: destination.package_key || destination.id,
      page_ref: "",
    };
    if (fromDocument) {
      jump(location, { vksReadingPosition: fromDocument.position }, {
        vksFromDocument: true,
        ...(fromDocument.pageOnly && { vksPageBinding: b.id }),
      });
    } else {
      navigate(location);
    }
    documentReveal.current = !!fromDocument;
  }
  function openPrototypeFromChapter(
    b: Binding,
    pageOnly: boolean,
    chapterId: string,
  ) {
    if (editing) {
      setNotice("请先保存或取消当前编辑");
      return;
    }
    const position = readingPosition(reader.current, chapterId);
    setPrototypeChapter(null);
    reveal(b, { pageOnly, position });
  }
  function editBinding(b: Binding) {
    beginBindingEdit(b.package_id, b.target, b);
  }
  function beginBindingEdit(
    packageId: string,
    target: Target,
    binding?: Binding,
  ) {
    if (!checkBindingsReady()) return;
    if (binding?.excluded) {
      setNotice("此关联已被移除，请先在知识管理中恢复");
      return;
    }
    const destination = prototypePackages.find((pack) => pack.id === packageId);
    if (!destination) return;
    if (packageId !== p?.id)
      navigate({
        package: destination.package_key || destination.id,
        binding: "",
      });
    assistEpoch.current++;
    assistAbort.current?.abort();
    cancelAutomatic();
    setAssistant(null);
    setRelated(null);
    setRetrieving(false);
    setAssistantError(null);
    setAssociationReviewTarget(null);
    setAssisting(false);
    control.current = controlForTarget(target, packageId === p?.id);
    setActive(binding || null);
    setTarget(target);
    setTitle(binding?.title || target.label);
    setSummary(binding?.summary || "");
    const bodySections = editableCitations(binding?.sections ?? [], binding?.citation_groups);
    setEditDocId(bodySections?.[0]?.document_revision_id || "");
    setSectionId(bodySections?.[0]?.revision_id || "");
    setEditSession({ scope, packageId, target, binding, bodySections });
    setKnowledge(true);
    setAssistantOptions(false);
    if (detached.open) {
      detached.controller.show(false);
      detached.controller.open();
    }
  }
  async function save() {
    if (
      !editSession?.bodySections ||
      editSession.scope !== scope ||
      !catalog?.editable ||
      !sectionId ||
      !summary.trim() ||
      !title.trim()
    )
      return;
    const { target, packageId, binding } = editSession;
    if (fixedCitations && sectionId !== editSession.bodySections[0]?.revision_id) {
      setError("原稿的引用编号已固定，请重新打开关联后编辑。");
      return;
    }
    const remainingSections = editSession.bodySections.slice(1);
    if (
      remainingSections.some((section) => section.revision_id === sectionId)
    ) {
      setError("该章节已被后续引用使用，请为第 1 条原文选择其他章节。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      if (!prototypePackages.some((pack) => pack.id === packageId))
        throw new Error("编辑使用的原型包已变化，请重新打开要编辑的关联");
      const result = await api<{ binding_id: string }>(
        `${prefix}/bindings`,
        mutation(
          "POST",
          {
            analysis_set_id: route.analysis,
            package_id: packageId,
            target,
            point: { title, summary },
            section_revision_ids: [
              sectionId,
              ...remainingSections.map((section) => section.revision_id),
            ],
            ...(binding
              ? {
                  binding_id: binding.id,
                  binding_version: binding.binding_version,
                  point_revision_id: binding.point_revision_id,
                }
              : {}),
          },
          catalog.selection_version,
        ),
      );
      if (!sameWorkspace(getRoute(), route)) return;
      const updated = await reload({
        waitForDocumentBindings: true, verifyBinding: new URLSearchParams({ binding_id: result.binding_id }),
      });
      const b = updated?.b.find((b) => b.id === result.binding_id);
      setActive(b || null);
      setEditSession(null);
      setNotice("关联已保存，刷新后仍可查看");
      navigate({ binding: result.binding_id }, true);
    } catch (e) {
      setError(text(e));
      void reload();
    } finally {
      setSaving(false);
    }
  }
  async function exclude(b: Binding) {
    if (!catalog) return;
    try {
      await api(
        `${prefix}/bindings/${b.id}/exclude`,
        mutation(
          "POST",
          {
            analysis_set_id: route.analysis,
            binding_version: b.binding_version,
            excluded: !b.excluded,
          },
          catalog.selection_version,
        ),
      );
      await reload();
      setNotice(b.excluded ? "关联已恢复" : "关联已移除");
    } catch (e) {
      setError(text(e));
    }
  }
  function drag(e: React.PointerEvent<HTMLElement>) {
    if ((e.target as HTMLElement).closest("button") || docked || detached.open)
      return;
    floating.begin(e, "move");
  }
  function dragLauncher(e: React.PointerEvent<HTMLButtonElement>) {
    if (e.button !== 0 || !e.isPrimary) return;
    launcherCleanup.current?.();
    launcherMoved.current = false;
    launcherCleanup.current = startFloatingGesture(e, {
      node: e.currentTarget,
      handle: e.currentTarget,
      direction: "move",
      minimum: { width: 0, height: 0 },
      threshold: 5,
      activeClass: "dragging",
      onCommit: ({ left, top }) => {
        const next = { left, top };
        setLauncherPosition(next);
        try {
          localStorage.setItem(
            "vks.studio.assistant-launcher-position.v1",
            JSON.stringify(next),
          );
        } catch {
          /* Optional UI preference. */
        }
      },
      onEnd: (moved) => {
        launcherMoved.current = moved;
        launcherCleanup.current = null;
      },
    });
  }
  const workspaceReferenceKey = `${route.project}:${scope}`;
  const searchCatalog = catalog ?? (inDocuments ? draftShell : undefined);
  const referenceContext = useMemo<ReferenceContext | null>(() => searchCatalog ? {
    project: route.project,
    scope: route.release ? { release_id: route.release } : { analysis_set_id: route.analysis },
    version: searchCatalog.selection_version,
    label: route.release ? "知识快照" : "当前草稿",
  } : null, [searchCatalog?.selection_version, route.project, route.release, route.analysis]);
  const [referencePanel, setReferencePanel] = useState("");
  const [referenceGraph, setReferenceGraph] = useState("");
  const referenceGraphKey = JSON.stringify([workspaceReferenceKey, generation, route.doc, route.section]);
  const referenceToggle = useRef<HTMLButtonElement>(null);
  const [documentEditor, setDocumentEditor] = useState<{
    workspace: string; document: Document; context: ReferenceContext; embed?: ResolvedEmbed;
  }>();
  const [referenceRepair, setReferenceRepair] = useState<{ workspace: string; item: DocumentReference; context: ReferenceContext; suggest?: boolean }>();
  const [referenceSaved, setReferenceSaved] = useState<{ workspace: string; result: ReferenceSaveResult; undo?: ReferenceUndo }>();
  const rememberReadingPosition = useCallback(() => {
    const position = getRoute();
    if (position.view !== "documents" || !position.doc) return;
    const container = documentScrollRoot(reader.current);
    if (!container) return;
    const chapter = document.getElementById("section-" + position.section);
    history.replaceState({ ...history.state, vksReadingPosition: {
      route: position,
      top: container.scrollTop,
      chapter: position.section,
      chapterOffset: chapter ? chapter.getBoundingClientRect().top - container.getBoundingClientRect().top : undefined,
    } satisfies ReadingPosition }, "");
  }, []);
  // Reuse the existing status check, including changes made on another computer.
  // Never replace a saved snapshot or the contents of an open editor.
  useEffect(() => {
    if (!inDocuments || !migrationScope || !catalog || !newSelection || newSelection.scope !== migrationScope ||
        newSelection.version <= catalog.selection_version || editing || documentEditor || referenceRepair) return;
    rememberReadingPosition();
    setNewSelection(undefined);
    void reload().catch(failure => setNotice(text(failure)));
  }, [inDocuments, migrationScope, newSelection, catalog, editing, documentEditor, referenceRepair,
      rememberReadingPosition, reload, setNotice]);
  const openObjectHistory = useCallback((domain: HistoryDomain, object: string, label: string, anchor: string, originState: object = {}) => {
    if (editing || documentEditor) {
      setNotice("请先保存或取消当前编辑");
      return;
    }
    if (domain === "documents") rememberReadingPosition();
    openVersionHistory({
      domain, object, label,
      originState: { ...originState, vksVersionHistoryFocus: anchor },
    });
  }, [documentEditor, editing, openVersionHistory, rememberReadingPosition, setNotice]);
  useEffect(() => {
    const anchor = history.state?.vksVersionHistoryFocus;
    if (route.view === "versions" || typeof anchor !== "string") return;
    function restoreFocus() {
      const target = document.getElementById(anchor);
      if (!target?.getClientRects().length) return false;
      history.replaceState({ ...history.state, vksVersionHistoryFocus: undefined }, "");
      target.focus({ preventScroll: true });
      return true;
    }
    if (restoreFocus()) return;
    const observer = new MutationObserver(() => {
      if (restoreFocus()) observer.disconnect();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    const timeout = window.setTimeout(() => observer.disconnect(), 5000);
    return () => {
      observer.disconnect();
      window.clearTimeout(timeout);
    };
  }, [route.view, generation]);
  const referencePreview = useDocumentReferencePreview(`${workspaceReferenceKey}:${generation}:${catalog?.selection_version}`, rememberReadingPosition);
  const showReference: OpenReference = (location, item) => referencePreview.show({ location, item });
  const openMarkdownReference = useCallback((link: MarkdownReferenceLink) => {
    if (viewDoc && referenceContext) void referencePreview.resolve(referenceContext, viewDoc, link);
  }, [viewDoc, referenceContext, referencePreview.resolve]);
  const openEmbedLocation = useCallback((location: ReferenceLocation, release?: string) => {
    const foreignRelease = release && release !== route.release;
    if (!foreignRelease && !catalog?.documents.some((doc) => doc.revision_id === location.document_revision_id)
      && !catalog?.graph_documents?.some((doc) => doc.revision_id === location.document_revision_id)) return;
    const replacePreview = !!history.state?.vksReferencePreview;
    referencePreview.depart();
    setReferenceSearch(null);
    if (!replacePreview) rememberReadingPosition();
    navigate({
      ...(foreignRelease ? { release, analysis: "" } : {}),
      view: "documents", doc: location.document_revision_id,
      section: location.section_revision_id || "",
      reader: handbookReader ? "handbook" : "standard", book: "",
    }, replacePreview, { vksReferenceOrigin: true });
  }, [catalog?.documents, catalog?.graph_documents, handbookReader, navigate, referencePreview.depart, rememberReadingPosition, route.release]);
  const openReferenceLocation = useCallback((location: ReferenceLocation) => openEmbedLocation(location), [openEmbedLocation]);
  const { projection: embedProjection, embedError, refresh: refreshEmbeds } = useDocumentEmbeds(
    route.view === "documents" && !originalBook ? referenceContext : null, viewDoc,
  );
  const splitEmbed = useSplitEmbed(
    `${workspaceReferenceKey}:${referenceContext?.version}:${viewDoc?.revision_id}`, embedProjection?.items,
  );
  const canEditEmbed = !!catalog?.editable && viewDoc?.row_version != null && !associationBlocked;
  const editEmbed = useCallback((embed: ResolvedEmbed) => {
    if (!referenceContext || !viewDoc || !canEditEmbed) return;
    setDocumentEditor({ workspace: workspaceReferenceKey, document: viewDoc, context: referenceContext, embed });
  }, [canEditEmbed, referenceContext, viewDoc, workspaceReferenceKey]);
  const embedCards = useEmbedCards(
    viewDoc?.partial ? undefined : embedProjection?.items, openEmbedLocation, splitEmbed.compare, refreshEmbeds,
    0, canEditEmbed ? editEmbed : undefined,
  );
  const canSearch = (!!referenceContext || (compactView && !!draftShell)) && !editing && !picking && !documentEditor && !inFixedVersion;
  useEffect(() => {
    if (!canSearch) return;
    const quickOpen = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented || event.repeat || event.altKey || event.shiftKey ||
        !(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k" ||
        document.querySelector("dialog[open]")
      ) return;
      event.preventDefault();
      setReferenceSearch(generation);
    };
    window.addEventListener("keydown", quickOpen);
    return () => window.removeEventListener("keydown", quickOpen);
  }, [generation, canSearch]);
  function inspectReference(item: DocumentReference) {
    const replacePreview = !!history.state?.vksReferencePreview;
    referencePreview.depart();
    if (!replacePreview) rememberReadingPosition();
    navigate({ view: "links", reference_tab: "check", reference_document: item.source_document_id, reference_problem: item.reference_id }, replacePreview, { vksReferenceOrigin: true });
  }
  function returnFromReference() {
    if (history.state?.vksReferenceOrigin) history.back();
  }
  function closeReferencePanel() {
    setReferencePanel("");
    referenceToggle.current?.focus({ preventScroll: true });
  }
  const copyChapterReference = useCallback((section: string) => {
    const detail = section ? viewDoc?.sections.find((item) => item.revision_id === section) : viewDoc;
    if (!detail?.reference_href) return;
    void navigator.clipboard.writeText(markdownReference(detail.name, detail.reference_href)).then(
      () => setNotice("已复制 Markdown 引用"),
      () => setNotice("无法写入剪贴板，请检查浏览器权限"),
    );
  }, [viewDoc, setNotice]);
  function refreshReferenceWorkspace() {
    void reload().catch((failure) => setNotice(text(failure)));
  }
  async function refreshDraftDocument(documentId: string, signal: AbortSignal) {
    const fresh = await reload();
    const entry = fresh?.c.documents.find((item) => item.id === documentId);
    if (!entry || !fresh?.c.editable || fresh.c.analysis_set_id !== route.analysis || !referenceContext)
      throw new Error("当前工作草稿中没有可编辑的源文档。");
    const document = await api<Document>(`${prefix}/documents/${encodeURIComponent(entry.revision_id)}?${scope}&native=false`, { signal });
    if (document.id !== documentId || document.revision_id !== entry.revision_id ||
        document.partial || document.content === undefined || document.row_version == null)
      throw new Error("无法读取最新源文档的完整正文和保存版本。");
    return { document, context: { ...referenceContext, version: fresh.c.selection_version } };
  }
  async function referenceChanged(result: ReferenceSaveResult, undo?: ReferenceUndo) {
    const live = getRoute();
    if (!sameWorkspace(route, live)) return;
    setDocumentEditor(undefined);
    setReferenceRepair(undefined);
    setReferenceSaved({ workspace: workspaceReferenceKey, result, undo });
    if (live.view === "documents" && (documentRef?.id === result.document_id ||
        (documentEditor?.document.id === result.document_id && live.doc === documentEditor.document.revision_id)))
      navigate({ doc: result.entity_revision_id, section: "" }, true);
    try {
      await reload();
      if (sameWorkspace(route, getRoute())) setNotice("已保存草稿");
    } catch (failure) {
      if (sameWorkspace(route, getRoute())) setNotice(`草稿已保存，工作区刷新失败。${text(failure)}`);
    }
  }
  const markdownLinkRequest = useRef(0);
  const [documentLinkPreview, setDocumentLinkPreview] = useState<{
    generation: number;
    document: DocRef;
    fragment: string;
    fromIndexedPreview: boolean;
    target?: { content: string; sections: MarkdownSection[]; section: string };
    error?: string;
  } | null>(null);
  const linkPreview = documentLinkPreview?.generation === generation ? documentLinkPreview : null;
  const linkPreviewOpen = !!linkPreview;
  useEffect(() => {
    if (!linkPreview?.fromIndexedPreview) return;
    const onPop = () => {
      if (!history.state?.vksReferencePreview) {
        markdownLinkRequest.current++;
        setDocumentLinkPreview(null);
      }
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [linkPreview?.fromIndexedPreview]);
  function closeDocumentLinkPreview(departing = false) {
    markdownLinkRequest.current++;
    setDocumentLinkPreview(null);
    if (!departing && linkPreview?.fromIndexedPreview && history.state?.vksReferencePreview)
      history.back();
  }
  const [attachmentPreview, setAttachmentPreview] = useState<{ generation: number; link: MarkdownAttachmentLink } | null>(null);
  const openMarkdownDocument = useCallback((
    document: DocRef, fragment: string, section: string, useFragment: boolean,
    fromIndexedPreview = false,
  ) => {
    const location = {
      view: "documents", doc: document.revision_id, section,
      reader: handbookReader ? "handbook" : "standard",
    };
    const state = useFragment
      ? { vksDocumentFragment: { revision: document.revision_id, anchor: fragment } }
      : {};
    if (fromIndexedPreview && history.state?.vksReferencePreview) {
      navigate({ ...location, book: "" }, true, { ...state, vksReferenceOrigin: true });
    } else if (route.doc !== document.revision_id) {
      const origin = inPrototype
        ? { vksPrototypeInstance: prototype.current?.instanceId }
        : { vksReadingPosition: readingPosition(reader.current) };
      jump(location, origin, state);
    } else {
      navigate(location, false, state);
    }
  }, [handbookReader, inPrototype, route.doc, jump, navigate]);
  const markdownReading = useMemo<ReadingContext>(
    () => ({
      projectId: route.project,
      analysisSetId: route.release ? undefined : route.analysis,
      releaseId: route.release || undefined,
      selectionVersion: catalog?.selection_version,
      documents: (catalog?.prototype_only && management?.index?.reference_documents) || catalog?.documents || [],
      previewDocumentLinks: true,
      checkAttachment: attachmentAvailability.check,
      onDocument: (document, fragment, signal) => {
        const request = ++markdownLinkRequest.current;
        const fromIndexedPreview = !!signal;
        const sameDocument = !fromIndexedPreview && !linkPreviewOpen &&
          document.revision_id === viewDoc?.revision_id;
        const destination = { generation, document, fragment, fromIndexedPreview };
        if (!sameDocument) setDocumentLinkPreview(destination);
        const target = document.revision_id === viewDoc?.revision_id
          ? Promise.resolve(viewDoc) : documentCache.load(document.revision_id);
        void target.then((content) => {
          if (signal?.aborted || request !== markdownLinkRequest.current || !isCurrent(generation)) return;
          const id = fragment.replace(/^section-/, "");
          const exact = fragment && content.sections.find((section) => section.revision_id === id);
          const headings = exact || !fragment ? [] : content.sections.filter((section) =>
            section.name.toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, "")
              .replace(/\s+/g, "-") === fragment.toLowerCase(),
          );
          const chapter = exact || (headings.length === 1 ? headings[0] : undefined);
          if (sameDocument) {
            openMarkdownDocument(document, fragment, chapter?.revision_id || "", !!fragment && !chapter);
            return;
          }
          setDocumentLinkPreview({
            ...destination,
            target: {
              content: content.content ?? content.sections.map((section) => section.content).join("\n\n"),
              sections: documentMarkdownSections(content),
              section: chapter?.revision_id || "",
            },
          });
        }).catch((error) => {
          if (!(error instanceof DOMException && error.name === "AbortError") &&
              !signal?.aborted && request === markdownLinkRequest.current && isCurrent(generation)) {
            if (sameDocument) setNotice(text(error));
            else setDocumentLinkPreview({ ...destination, error: text(error) });
          }
        });
      },
      onSection: (reference) => openDoc(reference),
      onAttachment: (link) => {
        if (isCurrent(generation)) setAttachmentPreview({ generation, link });
      },
      loadDocument: async (revision, signal) => {
        if (signal.aborted) throw new DOMException("Aborted", "AbortError");
        if (onManagement && management?.index?.without_definitions?.includes(revision)) return "";
        const source = management?.index?.reference_sources?.[revision];
        if (typeof source === "string") return source;
        const document = await documentCache.load(revision);
        return (
          document.content ??
          document.sections.map((section) => section.content).join("\n\n")
        );
      },
    }),
    [
      route.project,
      route.analysis,
      route.release,
      catalog?.selection_version,
      catalog?.documents,
      catalog?.prototype_only,
      onManagement,
      attachmentAvailability,
      linkPreviewOpen,
      viewDoc,
      management?.index?.reference_documents,
      management?.index?.reference_sources,
      management?.index?.without_definitions,
      documentCache,
      generation,
      isCurrent,
      openMarkdownDocument,
      openDoc,
      setNotice,
    ],
  );
  const chapterEntries = useMemo(
    () =>
      viewDoc &&
      documentPrototypeEntries(
        viewDoc.revision_id,
        viewDoc.sections,
        bindings,
        catalog?.packages || [],
      ),
    [viewDoc, bindings, catalog?.packages],
  );
  const copyableChapters = useMemo(() => new Set(
    viewDoc?.sections.filter((item) => item.reference_href).map((item) => item.revision_id),
  ), [viewDoc]);
  const chapterTools = useCallback(
    (section: MarkdownSection) => {
      const hasEntries =
        chapterEntries && chapterEntries.has(section.revision_id);
      return (
        <ChapterActions key={section.revision_id} name={section.name}>
          <button type="button" onClick={() => {
            if (route.section !== section.revision_id) navigate({ section: section.revision_id });
            setReferencePanel(workspaceReferenceKey);
          }}><Link2 size={13} /> 查看引用</button>
          {copyableChapters.has(section.revision_id) && (
            <button type="button" onClick={() => copyChapterReference(section.revision_id)}><Copy size={13} /> 复制章节引用</button>
          )}
          {hasEntries && (
            <button
              type="button"
              onClick={() => setPrototypeChapter(section.revision_id)}
            >
              <MousePointer2 size={13} /> 查看原型入口
            </button>
          )}
          {catalog?.editable && (
            <button
              type="button"
              disabled={!!associationBlocked}
              title={associationBlocked || undefined}
              onClick={() => {
                if (editing) {
                  setNotice("请先保存或取消当前编辑");
                  return;
                }
                navigate({ section: section.revision_id });
                setAssociationChapter({
                  revision: section.revision_id,
                  name: section.name,
                  document: viewDoc!.name,
                });
              }}
            >
              <Link2 size={13} /> 将本章关联到原型
            </button>
          )}
        </ChapterActions>
      );
    },
    [chapterEntries, catalog?.editable, editing, navigate, viewDoc, associationBlocked, workspaceReferenceKey, route.section, copyChapterReference, copyableChapters],
  );
  const titleChapter = viewDoc?.sections.find(
    (section) =>
      section.name === viewDoc.name &&
      (section.heading_level === 0 || /^ {0,3}#\s/.test(section.content)),
  );
  const standardNeighbors = useMemo(
    () => !handbookReader && catalog && route.doc
      ? documentNeighbors(catalog.navigation, catalog.documents, route.doc)
      : {},
    [handbookReader, catalog, route.doc],
  );
  const openStandardDocument = useCallback(
    (doc: string, section = "", fromCategory = false) => navigate({
      view: "documents", doc, section, reader: "standard",
      ...(fromCategory && { doc_directory: "" }),
    }),
    [navigate],
  );
  const ArticleRail = handbookReader ? "div" : Fragment;
  const articleSections = useMemo(() => viewDoc ? documentMarkdownSections(viewDoc) : [], [viewDoc]);
  // Markdown omits a duplicate H1. Anchor a title-only first chapter on the
  // visible title instead of leaving an empty scroll target in the body.
  const titleAnchor = titleChapter && titleChapter === viewDoc?.sections[0] &&
    articleSections[0]?.render_start_line === 1 &&
    /^ {0,3}#[ \t]+(.+)$/.exec(titleChapter.content.trimEnd())?.[1] === viewDoc.name
    ? titleChapter.revision_id : undefined;
  const bodySections = useMemo(() => titleAnchor ? articleSections.slice(1) : articleSections,
    [articleSections, titleAnchor]);
  const documentArticle = useMemo(
    () =>
      !originalBook && route.view === "documents" ? (
        <DocumentEmbedSplit item={splitEmbed.item} onOpen={openEmbedLocation} onCompare={splitEmbed.compare} onClose={splitEmbed.close}>
        <article className="document-reader" ref={reader} tabIndex={-1}>
          <div className="reader-label">
            工作区文档 <span>· 准确修订</span>
          </div>
          <DocumentArticleTitle anchor={titleAnchor} selected={!!titleAnchor && titleAnchor === route.section}
            title={viewDoc?.name || documentRef?.name || "选择一篇文档开始阅读"}>
            {titleChapter && chapterTools(titleChapter)}
            {viewDoc && <button type="button" id="studio-document-history" className="workspace-history-action"
              disabled={editing || !!documentEditor}
              onClick={() => openObjectHistory("documents", viewDoc.id, viewDoc.name, "studio-document-history")}>
              <Clock3 size={14} aria-hidden="true" /> 文档历史
            </button>}
          </DocumentArticleTitle>
          {embedError && <p role="status" className="reference-muted">{embedError} <button type="button" onClick={refreshEmbeds}>重试嵌入读取</button></p>}
          {embedProjection?.truncated && <p role="status" className="reference-muted">部分嵌入已达到本篇展开上限。</p>}
          {!viewDoc &&
            documentRef &&
            (documentError ? (
              <div role="alert">
                <p>{documentError}</p>
                <button onClick={() => setDocumentRetry((v) => v + 1)}>
                  重新加载文档
                </button>
              </div>
            ) : (
              <p role="status" className="document-loading">
                <LoaderCircle size={18} className="spinning" />
                正在读取正文…
              </p>
            ))}
          {viewDoc && <ArticleRail {...(handbookReader ? { className: "hb-rail" } : {})}>
          <DocumentArticleOutline
            key={viewDoc.revision_id}
            title={viewDoc.name}
            sections={articleSections}
            onOpen={(section) => {
              if (route.section !== section) {
                navigate({ section });
                return;
              }
              const root = documentScrollRoot(reader.current);
              const target = reader.current?.querySelector<HTMLElement>("#" + CSS.escape("section-" + section));
              if (root && target) scrollToDocumentSection(root, target);
            }}
          />
          {handbookReader && !!chapterEntries?.size && <details className="hb-related" open>
            <summary>关联原型 <span>{chapterEntries.size} 个章节</span></summary>
            {viewDoc.sections.filter(item => chapterEntries.has(item.revision_id)).map(item => (
              <button type="button" key={item.revision_id} onClick={() => setPrototypeChapter(item.revision_id)}>
                <MousePointer2 size={14} />{item.name}
              </button>
            ))}
          </details>}
          </ArticleRail>}
          {viewDoc && (
            <Markdown
              documentId={viewDoc.id}
              revisionId={viewDoc.revision_id}
              omitInitialTitle={viewDoc.name}
              sections={bodySections}
              selectedSection={route.section}
              onReferenceLink={openMarkdownReference}
              embedCards={embedCards}
              sectionHeadingActions={chapterTools}
              sectionActions={(s, position) =>
                position === "before" &&
                s.heading_level === 0 &&
                titleChapter?.revision_id !== s.revision_id
                  ? chapterTools(s)
                  : null
              }
            >
              {viewDoc.content ??
                viewDoc.sections.map((s) => s.content).join("\n\n")}
            </Markdown>
          )}
          {viewDoc && !handbookReader && (
            <>
              <DocumentReadingFooter {...standardNeighbors} onOpen={openStandardDocument} />
              <DocumentBackToTop scrollRoot={() => reader.current} />
            </>
          )}
        </article>
        </DocumentEmbedSplit>
      ) : null,
    [
      originalBook,
      splitEmbed.item,
      splitEmbed.compare,
      splitEmbed.close,
      openEmbedLocation,
      referenceContext,
      embedProjection,
      embedError,
      refreshEmbeds,
      embedCards,
      handbookReader,
      standardNeighbors,
      articleSections,
      bodySections,
      titleAnchor,
      chapterEntries,
      ArticleRail,
      openStandardDocument,
      route.view,
      viewDoc,
      documentRef?.name,
      documentError,
      route.section,
      bindings,
      catalog,
      p?.id,
      editing,
      documentEditor,
      openObjectHistory,
      navigate,
      titleChapter,
      chapterTools,
      openMarkdownReference,
    ],
  );
  useLayoutEffect(() => {
    const article = reader.current;
    if (!article || !viewDoc || !documentArticle) return;
    return mountReading(article, article.closest<HTMLElement>(".hb-main") || article, viewDoc.revision_id,
      () => (catalog?.documents || []).map(doc => ({
        id: doc.revision_id, title: doc.name,
        excerpt: signal => markdownReading.loadDocument?.(doc.revision_id, signal) ?? Promise.resolve(""),
        open: () => markdownReading.onDocument?.(doc, ""),
      })));
  }, [documentArticle, viewDoc, catalog?.documents, markdownReading]);
  const knownRuntimePosition = previewPosition?.instanceId === prototype.current?.instanceId &&
    previewPosition?.packageId === p?.id && previewPosition?.scope === prefix + scope
    ? previewPosition?.position : undefined;
  const canCheckGraphEntry = !checkingSession && inPrototype && !!catalog && !editing && !picking &&
    (!bindingId || linkedBinding?.target.selector === "body" && !linkedBinding.target.state) &&
    (!(bindingId || pageRef) || navigationStatus?.phase === "located");
  const graphEntry = useBusinessGraphEntry(
    route.project, route.release, route.analysis, p?.package_key || p?.id || "",
    canCheckGraphEntry ? knownRuntimePosition : undefined, previewPosition?.instanceId,
  );
  const handbookPackages =
    catalog?.packages.filter(
      (p) =>
        p.kind === "handbook" &&
        [
          "charge-handbook",
          "standalone-handbook",
          "html-document",
          "static-site",
        ].includes(p.format || ""),
    ) || [];
  function openProject(id: string) {
    navigate({
      project: id,
      analysis: "",
      release: "",
      doc: "",
      section: "",
      binding: "",
      page_ref: "",
      package: "",
      book: "",
      reference_tab: "",
      reference_document: "",
      reference_problem: "",
      reader: "",
      view: inStorage ? "storage" : inGraphLanding || inBusinessGraph ? "business-graphs" : defaultWorkspaceView,
    });
  }
  function openWorkingDraft(view: string = currentView) {
    const nextView = view === "business-graph" ? "business-graphs" : view;
    navigate({
      ...materialsWorkspaceRoute(),
      view: nextView,
      knowledge_tab: nextView === "knowledge-workbench" ? route.knowledge_tab || "maintenance" : "",
      reference_tab: "", reference_document: "", reference_problem: "",
    }, false, { vksReturnKey: undefined });
  }
  async function materialsChanged(result: { analysis_set_id: string }) {
    if (
      getRoute().project !== route.project ||
      getRoute().analysis !== route.analysis
    )
      return;
    assistEpoch.current++;
    assistAbort.current?.abort();
    cancelAutomatic();
    setKnowledge(false);
    setAssistantOptions(false);
    setActive(null);
    setTarget(null);
    setAssistant(null);
    setRelated(null);
    setRetrieving(false);
    setAssisting(false);
    control.current = null;
    navigate({
      analysis: result.analysis_set_id,
      release: "",
      binding: "",
      page_ref: "",
      doc: "",
      section: "",
      package: "",
      book: "",
      reader: "",
      reference_document: "",
      reference_problem: "",
    });
    if (result.analysis_set_id === route.analysis) await reload();
  }
  function refreshProjects() {
    void api<{ id: string; name: string }[]>("/projects?limit=100")
      .then(setProjects)
      .catch((e) => setError(text(e)));
  }
  const currentView = route.view || "prototype";
  const returningFromAssistantSettings = currentView === "ai" && !!previousRoute &&
    history.state?.vksAssistantSettings === true;
  function openAssistantSettings(setup?: AssistantProblem["setup"]) {
    setAssistantOptions(false);
    jump({ view: "ai" }, {}, {
      vksAssistantSettings: true,
      vksAssistantSettingsTab: setup === "codex" ? "codex" : "api-key",
    });
    window.focus();
  }

  const inKnowledgeWorkbench = currentView === "knowledge-workbench";
  const [retainedWorkbench, setRetainedWorkbench] = useState<{
    key: string;
    project: string;
    tab: string;
    release: string;
    scope: NonNullable<typeof referenceContext>["scope"];
    catalog: Catalog;
    focus: HTMLElement | null;
    scroll: number;
  }>();
  const workbenchHost = useRef<HTMLElement>(null);
  const workbenchCatalog = catalog || (compactView ? draftShell : undefined);
  const visibleWorkbench = inKnowledgeWorkbench && route.project && workbenchCatalog
    ? {
      key: workspaceReferenceKey, project: route.project, tab: route.knowledge_tab, release: route.release,
      scope: referenceContext?.scope ?? { analysis_set_id: route.analysis }, catalog: workbenchCatalog,
    } : undefined;
  const returningWorkbench = Boolean(retainedWorkbench?.project === route.project
    && (currentView === "documents" && history.state?.vksKnowledgeReturn
      || inKnowledgeWorkbench && retainedWorkbench?.key === workspaceReferenceKey));
  const workbench = visibleWorkbench || (returningWorkbench ? retainedWorkbench : undefined);
  const restoreWorkbench = Boolean(visibleWorkbench && retainedWorkbench?.key === visibleWorkbench.key);
  useLayoutEffect(() => {
    if (!retainedWorkbench || (returningWorkbench && !restoreWorkbench)) return;
    if (restoreWorkbench) {
      retainedWorkbench.focus?.focus({ preventScroll: true });
      if (workbenchHost.current) workbenchHost.current.scrollTop = retainedWorkbench.scroll;
    }
    setRetainedWorkbench(undefined);
  }, [retainedWorkbench, returningWorkbench, restoreWorkbench]);
  const referencePanelOpen = currentView === "documents" && referencePanel === workspaceReferenceKey && !!viewDoc && !!referenceContext;
  const inGraphManagement = graphManagementView(route);
  const inGraphGaps = graphGapsView(route);
  const graphManagementTab = route.graph_tab === "progress" || route.graph_tab === "records" ? route.graph_tab : "";
  const [hasOpenedLinks, setHasOpenedLinks] = useState(false);
  useEffect(() => {
    if (currentView === "links" && associationTab === "prototype") setHasOpenedLinks(true);
  }, [currentView, associationTab]);
  // A graph can point to an older saved version even when opened from current materials.
  const graphOrigin = inBusinessGraph && route.release &&
    previousRoute?.view === "prototype" && previousRoute.project === route.project &&
    !previousRoute.release && previousRoute.analysis && previousRoute.package && previousRoute.page_ref
      ? previousRoute
      : undefined;
  const graphLandingOrigin = inBusinessGraph && previousRoute?.view === "business-graphs"
    ? previousRoute : undefined;
  const graphManagementOrigin = inBusinessGraph && previousRoute && graphManagementView(previousRoute)
    ? previousRoute : undefined;
  const graphGapsAnalysis = graphLandingOrigin?.analysis || graphManagementOrigin?.analysis || graphOrigin?.analysis || route.analysis;
  const graphGapsScope: GraphScope = graphGapsAnalysis
    ? { analysis_set_id: graphGapsAnalysis }
    : { release_id: route.release };
  const graphLandingScope: GraphScope = route.release ? { release_id: route.release } : { analysis_set_id: route.analysis };
  const navigationPath = graphOverviewPath(route.project, inGraphLanding ? graphLandingScope : graphGapsScope, true);
  const navigationScope = `${accountId}:${navigationPath}`;
  const browsesGraphs = inGraphLanding || inBusinessGraph && !route.graph_revision;
  const graphDiagnostic = graphDiagnostics(route) && !route.graph_update;
  const diagnosticGraphImport = graphDiagnostic && (!inGraphGaps || graphImport?.mode === "graphs");
  // Keep a management read mounted across tabs. A direct records link
  // already gets permission-filtered labels with its task page.
  const managementRead = useRef("");
  const needsManagement = inGraphManagement && (graphManagementTab !== "records" || graphDiagnostic || !!route.graph_run);
  useEffect(() => {
    if (needsManagement) managementRead.current = navigationScope;
    else if (!inGraphManagement) managementRead.current = "";
  }, [needsManagement, inGraphManagement, navigationScope]);
  // Cold catalog and proof checks compete for CPU on a local Studio. Let
  // document counts paint first, but never block graphs on a stalled catalog.
  const waitingForCatalog = currentView === "dashboard" && !route.release && !!navigationPath &&
    (!catalog || catalog.prototype_only) && failedScope !== prefix + scope && !error;
  const [slowCatalogScope, setSlowCatalogScope] = useState("");
  useEffect(() => {
    if (!waitingForCatalog) {
      setSlowCatalogScope("");
      return;
    }
    const timer = window.setTimeout(() => setSlowCatalogScope(navigationScope), 500);
    return () => window.clearTimeout(timer);
  }, [waitingForCatalog, navigationScope]);
  const readsGraphSummary = currentView === "dashboard" && (!waitingForCatalog || slowCatalogScope === navigationScope) ||
    browsesGraphs || needsManagement || inGraphManagement && managementRead.current === navigationScope;
  // A direct link can paint its canvas before the project-wide directory query.
  // Landing through the directory keeps the same request across navigation.
  const [directoryReady, setDirectoryReady] = useState("");
  const directoryOnly = browsesGraphs && !graphDiagnostic;
  const waitForGraph = inBusinessGraph && directoryOnly && directoryReady !== navigationScope;
  const allowDirectory = useCallback(() => setDirectoryReady(navigationScope), [navigationScope]);
  useEffect(() => {
    if (inGraphLanding) setDirectoryReady(navigationScope);
  }, [inGraphLanding, navigationScope]);
  const graphSummaryPath = directoryOnly ? navigationPath + "&directory=true" : navigationPath && inGraphManagement
    ? `${navigationPath}&construction=true` : navigationPath;
  // Only revisions refresh in place. A new scope or account clears the previous response.
  const graphNavigation = useGraphResource<GraphGapOverview>(
    !checkingSession && !waitForGraph && readsGraphSummary ? graphSummaryPath : "",
    `${accountId}:${inGraphManagement ? `management-${graphAdoptionRevision}` : graphCatalogRevision}:${graphNavigationRetry}`,
    inGraphManagement ? `${graphCatalogRevision}:${graphAssessmentRevision}` : directoryOnly ? 0 : graphAssessmentRevision,
    (sequence) => graphAuto.observeRead(sequence),
    undefined, "", inGraphGaps && !!graphGapsAnalysis,
  );
  // Revalidate a retained construction summary on entry. A tab change alone
  // must not replace a matching authorized summary and its inspection rows.
  const inProgress = inGraphManagement && graphManagementTab === "progress";
  useEffect(() => {
    if (!inProgress || graphNavigation.phase !== "ready") return;
    const refresh = () => setGraphNavigationRetry(attempt => attempt + 1);
    const snapshot = graphNavigation.snapshot;
    if (!snapshot || !graphGapsAnalysis) {
      refresh();
      return;
    }
    const controller = new AbortController();
    const path = `/api/v5/projects/${encodeURIComponent(route.project)}/graphs/automatic?analysis_set_id=${encodeURIComponent(graphGapsAnalysis)}`;
    void apiPage(path, { signal: controller.signal, cache: "no-store", headers: { Prefer: "return=minimal" } })
      .then(({ meta }) => {
        if (!controller.signal.aborted && meta.graph_snapshot !== snapshot) refresh();
      })
      .catch(() => { if (!controller.signal.aborted) refresh(); });
    return () => controller.abort();
    // Only check on entry. Direct links and newly loaded summaries already perform a fresh read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inProgress, navigationScope]);
  // A new authorized response also expires the last inspection across tabs.
  const inspectionCache = useMemo(() => ({}), [graphNavigation, navigationScope]);
  const retryGraphNavigation = () => setGraphNavigationRetry((attempt) => attempt + 1);
  const canEditGraphs = graphNavigation.phase === "ready" && graphManagementTab === "progress"
    ? !!graphNavigation.data.can_analyze
    : catalog?.editable ?? (editableWorkspace?.key === migrationScope && editableWorkspace.editable);
  const graphLandingOverview = inGraphLanding && graphNavigation.phase === "ready" ? graphNavigation.data : undefined;
  const graphReadingKey = `vks.studio.graph-position:${navigationScope}`;
  const resumeGraph = inGraphLanding || currentView === "dashboard";
  const lastGraph = useMemo(() => {
    if (!resumeGraph) return;
    try {
      const saved = JSON.parse(sessionStorage.getItem(graphReadingKey) || "null") as Partial<Route> | null;
      if (typeof saved?.graph === "string" && typeof saved.scenario === "string") {
        return {
          graph: saved.graph,
          scenario: saved.scenario,
          panel: graphPanels.find((panel) => panel === saved.panel) || "",
        };
      }
    } catch {
      // Opening the first readable graph still works with storage disabled.
    }
  }, [graphReadingKey, resumeGraph]);

  // Keep only the last opened revision id. Resolve names in the active,
  // authorized catalog, never in a previous project's history.
  const lastRead = useRef<{ key: string; revision: string; reader: string } | null>(null);
  const readingScope = accountId + ":" + workspaceReferenceKey;
  const lastReader = useRef<{ key: string; location: Pick<Route, "doc" | "section" | "book" | "reader"> } | undefined>(undefined);
  useEffect(() => {
    if (!inDocuments || !catalog || directory || route.doc_directory) return;
    if (documentRef && !originalBook) {
      lastRead.current = { key: readingScope, revision: documentRef.revision_id, reader: route.reader };
    }
    const { doc, section, book, reader } = route;
    lastReader.current = documentRef || originalBook
      ? { key: readingScope, location: { doc, section, book, reader } }
      : undefined;
  }, [inDocuments, catalog, directory, originalBook, readingScope, documentRef, route]);
  useEffect(() => {
    if (checkingSession || invalid || !inBusinessGraph || route.graph_revision || route.graph_job ||
        graphNavigation.phase !== "ready" || !graphNavigation.data.modules.some((module) => module.has_graph && module.graph_key === route.graph)) return;
    try {
      sessionStorage.setItem(graphReadingKey, JSON.stringify({ graph: route.graph, scenario: route.scenario, panel: route.panel }));
    } catch {
      // The reading position is optional when browser storage is unavailable.
    }
  }, [checkingSession, graphNavigation, graphReadingKey, inBusinessGraph, invalid,
    route.graph, route.graph_job, route.graph_revision, route.panel, route.scenario]);
  const graphLandingTarget = useMemo(() => {
    if (!graphLandingOverview) return;
    const preferred = requestedGraphVersion || lastGraph;
    const selected = preferred ? graphLandingOverview.modules.find((module) => module.has_graph && module.graph_key === preferred.graph) : undefined;
    const module = selected || (!requestedGraphVersion
      ? groupGraphModules(matchGraphModules(graphLandingOverview.modules, ""))
        .flatMap((group) => group.rows).find((row) => row.module.has_graph)?.module
      : undefined);
    if (!module) return;
    const scenario = selected && module.scenarios.some((item) => item.key === preferred?.scenario) ? preferred?.scenario : undefined;
    const destination = graphDestination(graphLandingOverview, module, scenario);
    if (selected && preferred?.panel) destination.panel = preferred.panel;
    return destination;
  }, [graphLandingOverview, lastGraph, requestedGraphVersion]);
  useEffect(() => {
    if (checkingSession || invalid || !isCurrent(generation) || !graphLandingTarget) return;
    switchDirectoryGraph(graphLandingTarget, { analysis: route.analysis, release: route.release }, true);
  }, [checkingSession, generation, graphLandingTarget, invalid, isCurrent, route.analysis, route.release, switchDirectoryGraph]);
  const graphLandingEmpty = graphLandingOverview && !graphLandingTarget;
  const assessmentSource = importedGraphSource?.project === route.project ? importedGraphSource.release : "";
  const assessmentAnalysis = graphGapsAt === generation ? graphGapsAnalysis : route.analysis;
  const assessmentRelease = graphGapsAt === generation && assessmentAnalysis ? "" : route.release;
  const assessmentScopeKey = assessmentSource ? "source_release_id" : assessmentRelease ? "release_id" : "analysis_set_id";
  const assessmentScope = assessmentSource || (graphGapsAt === generation ? assessmentRelease || assessmentAnalysis : "");
  const assessmentIdentity = assessmentScope ? `${route.project}:${assessmentScopeKey}:${assessmentScope}` : "";
  useEffect(() => {
    if (!graphDiagnostic || checkingSession || !route.project || !assessmentIdentity) return;
    const controller = new AbortController();
    const { signal } = controller;
    // Keep the selected import assessment running while the overview changes scope.
    const scope = { [assessmentScopeKey]: assessmentScope };
    const path = `/api/v3/projects/${encodeURIComponent(route.project)}/business-graphs/gaps/assessment`;
    setGraphAssessmentError(undefined);
    async function assess() {
      try {
        let busyAttempts = 0;
        while (!signal.aborted) {
          const result = await api<{ assessed: number; more: boolean; busy: boolean }>(path, {
            ...mutation("POST", scope), signal,
          });
          if (signal.aborted) return;
          if (result.busy) {
            if (++busyAttempts > 25) throw new Error("资料分析正在进行，稍后可重新读取结果。");
            await new Promise((resolve) => setTimeout(resolve, 1500));
            continue;
          }
          // A different request may have saved coverage while this one waited.
          if (result.assessed || busyAttempts) setGraphAssessmentRevision((revision) => revision + 1);
          busyAttempts = 0;
          if (!result.more) {
            if (assessmentScopeKey === "source_release_id") setImportedGraphSource((active) =>
              active?.project === route.project && active.release === assessmentScope ? undefined : active);
            return;
          }
        }
      } catch (error) {
        if (signal.aborted || error instanceof ApiError && [403, 404].includes(error.status)) return;
        setGraphAssessmentError({ scope: assessmentIdentity, message: `补充资料暂未完成 AI 分析。${text(error)}` });
      }
    }
    void assess();
    return () => controller.abort();
  }, [graphDiagnostic, checkingSession, route.project, assessmentIdentity, assessmentScopeKey, assessmentScope, graphAssessmentRetry]);
  const graphAuto = useGraphAutomatic(route.project, graphGapsAnalysis,
    !checkingSession && !route.graph_revision && !!graphGapsAnalysis && (inGraphGaps || !graphDiagnostic &&
      (inGraphLanding || inBusinessGraph || graphGapsAt === generation)),
    // The catalog revision already invalidates the overview, scene and gaps.
    // Reserve the independent background revision for assessment-only updates.
    () => setGraphCatalogRevision(revision => revision + 1),
    inGraphGaps ? "" : route.graph_update, accountId,
    !route.graph_update && (inGraphGaps || browsesGraphs) ? graphNavigation : undefined, inGraphGaps);
  // A linked receipt belongs to that run. New work belongs to the current
  // workspace and must keep polling even after leaving the receipt URL.
  const taskId = inGraphGaps ? route.graph_update : "";
  const taskGraph = useGraphAutomatic(route.project, graphGapsAnalysis,
    !!taskId && !checkingSession, () => setGraphCatalogRevision(revision => revision + 1), taskId, accountId);
  const graphReceipt = taskId ? taskGraph : graphAuto;
  const returnToCurrent = () => { if (taskId) navigate({ graph_update: "" }, true); };
  if (checkingSession) return <div className="splash">正在确认登录状态…</div>;
  const scopeFailed = failedScope === prefix + scope;
  const trackingDestination = !!(bindingId || pageRef || inDocuments && route.doc);
  const destinationFeedback = hasDestination && scopeFailed
    ? { phase: "failed", message: missingLocation }
    : currentLinkedDocument ? { phase: "degraded", message: "此链接的章节已不在当前修订中。" }
    : checkingDraftLink ? { phase: "loading", message: "正在查找这篇文档的当前修订…" }
    : navigationStatus || (trackingDestination
      ? { phase: "loading", message: "正在读取指定版本与位置…" }
      : undefined);
  const showDestinationFeedback = !inPrototype || destinationFeedback?.phase !== "located" ||
    (!!bindingId && !bindingPageOnly);
  const observedBinding = p && active && !active.excluded && active.package_id === p.id &&
    !bindingPageOnly && !pageRef &&
    knownRuntimePosition && samePage(knownRuntimePosition, active.target) &&
    knownRuntimePosition.state === active.target.state &&
    (!route.binding || bindingId === active.id && destinationFeedback?.phase === "located")
    ? active : undefined;
  const canCopyDocument = inDocuments && route.section && documentRef &&
    destinationFeedback?.phase === "located";
  const canCopyBinding = inPrototype && observedBinding;
  const canCopyPage = inPrototype && page && knownRuntimePosition &&
    samePage(page, knownRuntimePosition) &&
    destinationFeedback?.phase === "located";
  function copyPosition() {
    let exact: Partial<Route>;
    if (canCopyDocument)
      exact = { view: "documents", doc: route.doc, section: route.section, reader: "standard" };
    else if (canCopyBinding && p && active)
      exact = { view: "prototype", package: p.package_key || p.id, binding: active.id };
    else if (canCopyPage && p)
      exact = { view: "prototype", package: p.package_key || p.id, page_ref: route.page_ref };
    else return;
    void navigator.clipboard.writeText(exactLocationUrl(route, exact))
      .then(() => setNotice("已复制准确位置"))
      .catch(() => setNotice("无法写入剪贴板，请检查浏览器权限"));
  }
  function openVersionDirectory() {
    navigate({
      binding: "", page_ref: "", package: "",
      doc: "", section: "", reader: "", book: "",
    }, false, { vksVersionDirectory: true });
  }
  function retryPosition() {
    retryNavigation();
    if (scopeFailed) setScopeRetry((attempt) => attempt + 1);
    if (inDocuments) setDocumentRetry((attempt) => attempt + 1);
    if (inPrototype && (!prototype.current || readyRuntime.current !== prototype.current.instanceId)) {
      setPreviewPosition(null);
      setRuntimeRestart((attempt) => attempt + 1);
    }
  }
  function previewBusinessGraph() {
    if (!graphEntry?.graph_key || !p || !isCurrent(generation)) return;
    const release = graphEntry.release_id || route.release || "";
    setLinkedGraph({ generation, route: {
      ...route, view: "business-graph", graph: graphEntry.graph_key, scenario: "", panel: "",
      step: "", edge: "", effect: "", impact: "", graph_revision: "", graph_job: "", graph_update: "",
      release, analysis: release ? "" : route.analysis,
      package: p.package_key || p.id, page_ref: "", binding: "",
      doc: "", section: "", book: "", reader: "", review: "",
    } });
  }
  function enterBusinessGraph() {
    if (!graphPreview || !isCurrent(generation)) return;
    const { graph, scenario, panel, step, edge, effect, impact, release, analysis } = graphPreview;
    const menu = !route.release && release && graphEntry?.menu ? {
      analysis: route.analysis,
      package: graphEntry.menu.package_key, page_ref: graphEntry.menu.page_ref,
    } : undefined;
    setLinkedGraph(undefined);
    jump({
      view: "business-graph", graph, scenario, panel, step, edge, effect, impact, release, analysis,
      package: graphPreview.package, page_ref: "", binding: "",
      doc: "", section: "", book: "", reader: "", review: "",
    }, { vksPrototypeInstance: undefined }, {}, menu);
  }
  function retainRuntimeForGraphPage(packageKey: string, targetPageRef: string) {
    const instanceId = prototype.current?.instanceId;
    return targetPageRef && p && instanceId && readyRuntime.current === instanceId &&
      (p.package_key || p.id) === packageKey
      ? { vksGraphPageRuntime: { instanceId, packageId: p.id, scope: prefix + scope, pageRef: targetPageRef } }
      : {};
  }
  function returnToGraphMenu(menu?: GraphMenu) {
    if (previousRoute && (route.graph_revision || graphManagementOrigin || previousRoute.view === "business-graph" ||
      previousRoute.view === "documents" || previousRoute.view === "integrations")) {
      returnToPrevious();
      return;
    }
    if (previousRoute?.view === "prototype" && (!menu || !!previousRoute.analysis && !!route.release)) {
      returnToPrevious();
      return;
    }
    navigate({
      view: "prototype", package: menu?.package_key || "",
      page_ref: menu?.page_ref || "", binding: "",
    }, false, {
      vksReturnKey: undefined,
      ...retainRuntimeForGraphPage(menu?.package_key || "", menu?.page_ref || ""),
    });
  }
  const openGraphGaps = () => setGraphGapsAt(generation);
  function openGraphGapManagement() {
    if (!isCurrent(generation) || !(graphGapsAnalysis || route.release)) return;
    setGraphGapsAt(undefined);
    jump({
      view: "links", reference_tab: "graph-gaps", reference_document: "", reference_problem: "",
      analysis: graphGapsAnalysis, release: graphGapsAnalysis ? "" : route.release,
      graph_tab: "", graph_run: "", package: "", page_ref: "", binding: "",
      doc: "", section: "", book: "", reader: "", review: "", graph_update: "",
    });
  }
  function openGraphImport(mode: "graphs" | "materials" = "graphs", returnToGaps = false) {
    if (!isCurrent(generation)) return;
    setGraphGapsAt(undefined);
    setGraphImport({ at: generation, mode, returnToGaps });
  }
  function rememberGraphPosition(position: GraphReadPosition) {
    if (isCurrent(generation)) history.replaceState({ ...history.state, vksBusinessGraphPosition: position }, "");
  }
  useEffect(() => {
    const closeOnBack = () => {
      if (!history.state?.vksGraphSourcePreview) setGraphSourcePreview(undefined);
    };
    window.addEventListener("popstate", closeOnBack);
    return () => window.removeEventListener("popstate", closeOnBack);
  }, []);
  function previewGraphLocation(source: GraphEvidence | GraphPrototype, destination: GraphLocation, position: GraphReadPosition) {
    if (!isCurrent(generation)) return;
    if (!history.state?.vksGraphSourcePreview) {
      rememberGraphPosition(position);
      history.pushState({ ...history.state, vksGraphSourcePreview: true }, "");
    }
    setGraphSourcePreview({ generation, source, destination, position });
  }
  function closeGraphSourcePreview() {
    setGraphSourcePreview(undefined);
    if (history.state?.vksGraphSourcePreview) history.back();
  }
  function openGraphLocation(destination: GraphLocation, position: GraphReadPosition) {
    if (!isCurrent(generation) || destination.view === "business-graph" && !route.release && !route.analysis) return;
    const replacePreview = !!history.state?.vksGraphSourcePreview;
    setGraphSourcePreview(undefined);
    setKnowledge(false);
    pendingNativeLocation.current = null;
    jump(destination, { vksBusinessGraphPosition: position, vksGraphSourcePreview: undefined }, "page_ref" in destination
      ? retainRuntimeForGraphPage(destination.package, destination.page_ref) : {}, undefined, replacePreview);
  }
  function openGraphWorkspace() {
    if (inGraphLanding || graphLandingOrigin) return;
    const sourceGraph = inDocuments && route.release && previousRoute?.release !== route.release &&
      (previousRoute?.view === "business-graph" || previousRoute?.view === "business-graphs")
      ? previousRoute : undefined;
    if (!graphOrigin && route.release && history.state?.vksDraftLinkedSnapshot === route.project) {
      openWorkingDraft("business-graphs");
      return;
    }
    if (inBusinessGraph && !graphOrigin) return;
    navigate({
      view: "business-graphs",
      ...(graphOrigin && { analysis: graphOrigin.analysis, release: "" }),
      ...(sourceGraph && { analysis: sourceGraph.analysis, release: sourceGraph.release }),
    }, false, { vksReturnKey: undefined });
  }
  function openGraphGapLocation(location: Partial<Route>) {
    if (!isCurrent(generation)) return;
    setGraphGapsAt(undefined);
    const target = {
      package: "", page_ref: "", binding: "", doc: "", section: "", book: "", reader: "", review: "",
      ...location,
    };
    if (inBusinessGraph && target.view === "business-graph" && target.graph === route.graph &&
        target.release === route.release && target.analysis === route.analysis) {
      navigate(target, false, { vksBusinessGraphPosition: history.state?.vksBusinessGraphPosition });
      return;
    }
    if ((graphLandingOrigin || graphManagementOrigin) && target.view === "business-graph" && replaceDirectoryGraph(target)) {
      return;
    }
    jump(target);
  }
  function openSavedBusinessGraph(saved: SavedGraph, menu: GraphMenu) {
    if (!isCurrent(generation)) return;
    const notice = saved.analysis_set_id ? "图谱已应用到当前工作区" :
      saved.scenario_key ? `已向 ${saved.release_no} 新增场景` : `图谱已保存到 ${saved.release_no}`;
    setGraphCatalogRevision((revision) => revision + 1);
    const destination = {
      view: "business-graph", graph: saved.graph_key, graph_job: "",
      release: saved.analysis_set_id ? "" : saved.release_id, analysis: saved.analysis_set_id || "",
      scenario: saved.scenario_key || "", panel: "", step: "", edge: "", page_ref: "", binding: "",
    };
    if ((graphLandingOrigin || graphManagementOrigin) && replaceDirectoryGraph(destination)) {
      setNotice(notice);
      return;
    }
    if (route.analysis || (graphOrigin && saved.release_id !== route.release)) {
      jump(destination, { vksReturnKey: undefined }, {}, {
        analysis: graphOrigin?.analysis || route.analysis,
        package: graphOrigin?.package || menu.package_key,
        page_ref: graphOrigin?.page_ref || menu.page_ref,
      });
    } else {
      navigate(destination, true);
    }
    setNotice(notice);
  }
  const assistantPage =
    currentView === "prototype" || currentView === "documents";
  const inlineKnowledgeVisible =
    assistantPage || (currentView === "links" && editing);
  function nativeLocation(location: NativeLocation) {
    if (!nativePackage || !originalBook || currentView !== "documents") return;
    const candidates =
      catalog?.documents.filter(
        (doc) => doc.native_package_id === nativePackage.id,
      ) || [];
    const document =
      candidates.find(
        (doc) =>
          doc.path.replace(/^\/+/, "") === location.path.replace(/^\/+/, ""),
      ) ||
      (nativePackage.format === "html-document" &&
      !location.path.replace(/^\/+/, "") &&
      candidates.length === 1
        ? candidates[0]
        : undefined);
    if (!document) return;
    // Native events are positions, never authority to load another package or
    // request model work. Resolve them only through the authorized catalog.
    pendingNativeLocation.current = { ...location, path: document.path };
    const chapter =
      document.revision_id === viewDoc?.revision_id
        ? nativeDetail?.sections.find(
            (section) => section.anchor === location.anchor,
          )
        : null;
    if (
      document.revision_id !== route.doc ||
      (chapter && chapter.revision_id !== route.section)
    )
      navigate(
        {
          doc: document.revision_id,
          section: chapter?.revision_id || "",
          reader: "source",
        },
        true,
      );
  }
  const selectedSection = editDoc?.sections.find(
    (s) => s.revision_id === sectionId,
  );
  const canReturnToReading =
    currentView === "prototype" &&
    previousRoute?.view === "documents" &&
    history.state?.vksFromDocument === true;
  const selectedEntries =
    prototypeChapter && chapterEntries && chapterEntries.get(prototypeChapter);
  const selectedChapterName = viewDoc?.sections.find(
    (section) => section.revision_id === prototypeChapter,
  )?.name;

  const toolbarDocument = referenceContext && catalog?.editable && viewDoc?.row_version != null && !associationBlocked
    ? { workspace: workspaceReferenceKey, document: viewDoc, context: referenceContext } : undefined;

  async function withActiveVersionWorkspace(
    followVersionSelection: boolean,
    action: (workspace: ActiveWorkspace, signal: AbortSignal, isStillViewing: () => boolean) => Promise<void>,
  ) {
    const source = getRoute();
    const sourceHash = location.hash;
    if (!source.project || source.view !== "versions" || source.project !== route.project) return;
    versionWorkspaceRequest.current?.abort();
    const request = new AbortController();
    versionWorkspaceRequest.current = request;
    const { signal } = request;
    const isStillViewing = () => {
      const live = getRoute();
      return !signal.aborted && live.project === source.project && live.view === "versions" &&
        (followVersionSelection || location.hash === sourceHash);
    };
    setError("");
    try {
      const workspace = await readActiveWorkspace(source.project, signal);
      if (!isStillViewing()) return;
      if (!workspace.editable) throw new Error("当前账号无权打开可编辑工作区。");
      await action(workspace, signal, isStillViewing);
    } catch (reason) {
      if (isStillViewing()) setError(
        (followVersionSelection ? "恢复已完成，刷新工作区失败。" : "无法打开当前工作区。") + text(reason),
      );
    } finally {
      if (versionWorkspaceRequest.current === request) versionWorkspaceRequest.current = null;
    }
  }

  function refreshRestoredWorkspace() {
    void withActiveVersionWorkspace(true, async (workspace) => {
      const live = getRoute();
      if (live.analysis === workspace.analysis_set_id && !live.release) {
        await reload();
        return;
      }
      const key = `${live.project}:${workspace.analysis_set_id}`;
      setWorkspaceReady(key);
      openedOnCurrentNavigation.current = key;
      navigate({ analysis: workspace.analysis_set_id, release: "" }, true);
    });
  }

  function openDomainWorkspace(domain: "documents" | "prototypes" | "graphs", object = route.history_object) {
    const view = { documents: "documents", prototypes: "prototype", graphs: "business-graphs" }[domain];
    void withActiveVersionWorkspace(false, async (workspace, signal, isStillViewing) => {
      const analysis = workspace.analysis_set_id;
      const sameDraft = !route.release && route.analysis === analysis;
      const requestedScope = prefix + "analysis_set_id=" + encodeURIComponent(analysis);
      const filteredCatalog = object && domain !== "graphs"
        ? await api<Catalog>(`${prefix}/catalog?analysis_set_id=${encodeURIComponent(analysis)}&separate_graph_material=true`, { signal })
        : undefined;
      if (!isStillViewing()) return;

      const prepared = filteredCatalog ? {
        scope: requestedScope, selection: workspace.selection_version, result: Promise.resolve(filteredCatalog),
      } : undefined;
      if (sameDraft) {
        if (prepared || catalog?.selection_version !== workspace.selection_version) await reload({ prepared });
      } else {
        preparedCatalog.current = prepared || null;
      }
      if (!isStillViewing()) return;
      const key = `${route.project}:${analysis}`;
      setWorkspaceReady(key);
      openedOnCurrentNavigation.current = key;

      const doc = domain === "documents" && filteredCatalog?.documents.find((item) => item.id === object);
      const pack = domain === "prototypes" && filteredCatalog?.packages.some((item) => (item.package_key || item.id) === object);
      const graph = domain === "graphs" && object && { graph: object, scenario: "", panel: "" };
      if (filteredCatalog && !doc && !pack) setNotice("这份资料已不在当前工作区。");
      if (domain === "documents" && !object) setDocQuery("");
      navigate({
        ...materialsWorkspaceRoute(analysis), view,
        ...(domain === "documents" && {
          doc: doc ? doc.revision_id : "", reader: "standard", doc_directory: object ? "" : "all",
        }),
        ...(domain === "prototypes" && pack && { package: object }),
        reference_tab: "", reference_document: "", reference_problem: "",
      }, false, { vksReturnKey: undefined, ...(graph && { vksRequestedGraphVersion: graph }) });
    });
  }

  function openProjectDestination(destination: ProjectNavigationDestination) {
    if (editing || documentEditor) {
      setNotice("请先保存或取消当前编辑");
      return;
    }
    if (inPrototype && destination !== "prototype" && resumablePrototype) {
      history.replaceState({ ...history.state, vksPrototypeInstance: resumablePrototype.instanceId }, "");
    }
    if (destination === "prototypes") {
      if (inDocuments) rememberReadingPosition();
      jump({ view: "prototypes" });
      return;
    }
    if (destination === "links" && inGraphManagement) {
      navigate({ view: "links", reference_tab: "prototype", reference_document: "", reference_problem: "" });
      return;
    }
    if (destination === "integrations") {
      if (inDocuments) rememberReadingPosition();
      navigate({ view: "integrations" });
      return;
    }
    if (destination === "versions") {
      if (currentView === "documents") rememberReadingPosition();
      openVersionHistory({
        originState: {
          vksVersionHistoryFocus: "studio-project-management",
          vksHistoryPrototypeKey: currentView === "prototype" ? p?.package_key || p?.id : undefined,
          ...(inBusinessGraph && { vksBusinessGraphPosition: history.state?.vksBusinessGraphPosition }),
        },
      });
      return;
    }
    if (inFixedVersion && (destination === "documents" || destination === "prototype" || destination === "business-graphs")) {
      const historyDomain = { documents: "documents", prototype: "prototypes", "business-graphs": "graphs" }[destination];
      if (route.history_domain !== historyDomain) navigate({ history_domain: historyDomain, history_object: "" });
      return;
    }
    if (destination === "business-graphs") {
      openGraphWorkspace();
      return;
    }
    if (route.release && (destination === "materials" || (
      currentView !== destination && history.state?.vksDraftLinkedSnapshot === route.project
    ))) {
      openWorkingDraft(destination);
      return;
    }
    if (destination === "prototype") {
      if (inPrototype) return;
      if (inDocuments) rememberReadingPosition();
      navigate({
        view: "prototype", package: resumablePrototype?.packageKey || "", page_ref: "", binding: "", doc: "", section: "",
        book: "", reader: "", review: "", reference_tab: "", reference_document: "", reference_problem: "",
      }, false, { vksReturnKey: undefined, vksPrototypeInstance: resumablePrototype?.instanceId });
      return;
    }
    if (destination === "documents") {
      setCitationChat(null);
      if (canReturnToReading) {
        returnToPrevious();
        return;
      }
    }
    const resume = lastReader.current?.key === readingScope ? lastReader.current.location : undefined;
    navigate({
      view: destination,
      ...(destination === "links" && { reference_tab: "prototype", reference_document: "", reference_problem: "" }),
      ...(destination === "documents" && !inDocuments && !route.doc && !route.book && resume &&
        (!resume.doc || catalog?.documents.some(doc => doc.revision_id === resume.doc)) && resume),
    }, false, inBusinessGraph || inGraphLanding ? { vksReturnKey: undefined } : {});
  }

  const documentTools = currentView === "documents" && (handbookReader || nativePackage || handbookPackages.length > 1 ||
            toolbarDocument || (route.release && canCopyDocument)) && (
            <DocumentAdvancedTools key={workspaceReferenceKey} label={handbookReader ? "更多" : "高级"}>
              {(dismiss) => <>
                {handbookReader && route.project && <button type="button" disabled={editing} onClick={() => {
                  dismiss();
                  pendingNativeLocation.current = null;
                  setCitationChat(null);
                  navigate({ doc: "", section: "", reader: "handbook" });
                }}><LayoutGrid size={16} aria-hidden="true" /><span>总览</span></button>}
                {handbookReader && assistantPage && <button type="button" onClick={() => { dismiss(); toggleAssistant(); }}>
                  <Sparkles size={16} aria-hidden="true" /><span>向手册 AI 提问</span>
                </button>}
                {handbookReader && referenceContext && viewDoc && (
                  <button type="button" aria-expanded={referencePanelOpen} aria-label="文档引用"
                    onClick={() => {
                      dismiss();
                      referencePanelOpen ? closeReferencePanel() : setReferencePanel(workspaceReferenceKey);
                    }}>
                    <Link2 size={16} aria-hidden="true" /><span>文档引用</span>
                  </button>
                )}
                {handbookReader && catalog?.editable && (
                  <button type="button" onClick={() => { dismiss(); navigate({ view: "materials" }); }}>
                    <FileText size={16} aria-hidden="true" /><span>更新文档</span>
                  </button>
                )}
                {toolbarDocument && <button type="button" aria-label="编辑草稿文档" onClick={() => {
                  dismiss();
                  setDocumentEditor(toolbarDocument);
                }}><FileText size={16} aria-hidden="true" /><span>编辑文档</span></button>}
                {handbookReader && <button type="button" onClick={() => { dismiss(); window.print(); }}>
                  <Printer size={15} aria-hidden="true" /><span>打印 / PDF</span>
                </button>}
                {route.release && canCopyDocument && <button type="button" onClick={() => { dismiss(); copyPosition(); }}>
                  <Copy size={14} aria-hidden="true" /><span>复制准确位置</span>
                </button>}
                {nativePackage && !originalBook && <button type="button" onClick={() => {
                  dismiss();
                  navigate({ reader: "source" });
                }}><FileText size={14} aria-hidden="true" />
                  <span>{nativeDetail && !nativeDetail.matches_index ? "查看导入原件" : "查看原文"}</span>
                </button>}
                {originalBook && <button type="button" onClick={() => { dismiss(); toggleAssistant(); }}>
                  <Link2 size={14} aria-hidden="true" /><span>关联知识</span>
                </button>}
                {nativePackage && accountId && (
                  <NativeNetworkSettings account={accountId} project={route.project}
                    packageId={nativePackage.package_key || nativePackage.id}
                    onOrigins={(origins) => setNetwork({ key: networkKey, origins })} />
                )}
                {handbookPackages.length > 1 && <label className="document-advanced-choice">
                  <FolderOpen size={16} aria-hidden="true" />
                  <span>原始文档包</span>
                  <span className="document-advanced-select">
                    <select aria-label="原始文档包" value={nativePackage?.id || ""} onChange={(event) => {
                      const book = event.target.value;
                      dismiss();
                      navigate({ book, doc: "", section: "", reader: "source" });
                    }}>
                      {!nativePackage && <option value="">选择原样资料包</option>}
                      {handbookPackages.map((pack) => <option key={pack.id} value={pack.id}>{pack.name}</option>)}
                    </select>
                  </span>
                </label>}
              </>}
            </DocumentAdvancedTools>
          );
  const contextBar = (
      <div className="contextbar" style={inStorage || currentView === "dashboard" || currentView === "versions" || currentView === "integrations" ? { display: "none" } : undefined}>
        <div>
          {currentView === "documents" && history.state?.vksReferenceOrigin && (
            <button type="button" className="reference-context-return" onClick={returnFromReference}>{history.state?.vksKnowledgeReturn || "返回引用"}</button>
          )}
          {!history.state?.vksReferenceOrigin && !canReturnToReading && previousRoute && (currentView === "documents" || currentView === "prototype") && (
            <button type="button" className="document-overview-action" disabled={editing} onClick={returnToPrevious}>
              <ArrowLeft size={14} /> {previousRoute.view === "prototype" ? "回到原型" + (target?.label ? " · " + target.label : "")
                : previousRoute.view === "dashboard" ? "返回工作台"
                : graphManagementView(previousRoute) ? "返回图谱管理"
                : previousRoute.view === "business-graph" ? "返回图谱"
                : previousRoute.view === "prototypes" ? "返回原型目录" : "返回上一步"}
            </button>
          )}
          {returningFromAssistantSettings && (
            <button type="button" className="document-overview-action" onClick={returnToPrevious}>
              <ArrowLeft size={14} /> 返回知识助手
            </button>
          )}
          {canReturnToReading && (
            <button type="button" onClick={returnToPrevious}>
              <BookOpen size={14} /> 返回文档
            </button>
          )}
          {inPrototype && <button type="button" className="icon prototype-directory-action"
            aria-label="原型目录" title="原型目录" disabled={editing || picking}
            onClick={() => jump({ view: "prototypes" }, { vksPrototypeInstance: resumablePrototype?.instanceId })}>
            <ListTree size={17} />
          </button>}
          <span className="context-badge">
            {currentView === "prototype"
              ? p?.name || "交互原型"
              : inPrototypeDirectory ? "原型" : inKnowledgeWorkbench ? "知识管理"
              : inBusinessGraph || inGraphLanding ? "图谱" : currentView === "documents"
                ? "知识文档"
                : currentView === "ai"
                  ? "AI 设置"
                  : currentView === "materials"
                    ? "资料管理"
                    : currentView === "projects"
                      ? "项目中心"
                      : "知识管理"}
          </span>
          <ChevronRight size={13} />
          <span>
            {currentView === "prototype"
              ? moduleTitle || target?.label || "右键控件查看知识"
              : inPrototypeDirectory ? "目录" : inKnowledgeWorkbench ? route.release ? "固定保存版" : "当前工作草稿"
              : inBusinessGraph || inGraphLanding ? "业务知识" : currentView === "documents"
                ? viewDoc?.name ||
                  (originalBook ? nativePackage?.name : handbookReader ? "阅读总览" : "独立阅读与章节关联")
                : currentView === "ai"
                  ? "配置本项目的模型连接"
                  : currentView === "materials"
                    ? "安装、更新与恢复项目资料"
                    : currentView === "projects"
                      ? "每个项目独立维护原型与知识"
                      : associationTab === "prototype"
                        ? "原型关联"
                        : inGraphManagement ? graphManagementTab === "progress" ? "图谱管理 / 构建进度"
                          : graphManagementTab === "records" ? "图谱管理 / 构建记录" : "图谱管理 / 业务完整性"
                          : associationTab === "check" ? "引用检查" : "文档引用"}
          </span>
        </div>
        <div>
          {route.release && currentView !== "projects" && (
            <button type="button" className="snapshot-draft-action" disabled={editing} onClick={() => openWorkingDraft()}>
              返回工作草稿
            </button>
          )}
          {currentView === "documents" && !handbookReader && route.project && (
            <button
              type="button"
              className="document-overview-action"
              disabled={editing}
              onClick={() => {
                pendingNativeLocation.current = null;
                setCitationChat(null);
                navigate({ doc: "", section: "", reader: "handbook" });
              }}
            >
              <LayoutGrid size={14} /> 总览
            </button>
          )}
          {currentView === "prototype" && prototypePackages.length > 1 && (
            <select
              aria-label="当前原型包"
              disabled={editing}
              value={p?.package_key || p?.id || ""}
              onChange={(e) => {
                cancelPendingReveal();
                setMenu(null);
                navigate({ package: e.target.value, binding: "", page_ref: "" });
              }}
            >
              {!p && <option value="">选择原型包</option>}
              {prototypePackages.map((p) => (
                <option key={p.id} value={p.package_key || p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          )}
          {inPrototype && p && !picking && (
            <div className="vks-modes" role="group" aria-label="原型模式">
              <button type="button" aria-pressed={!markers.enabled} disabled={editing}
                onClick={() => {
                  markers.setEnabled(false);
                  if (markers.enabled && knowledge && !detached.open) collapseAssistant();
                }}>
                <MousePointer2 size={15} />操作原型
              </button>
              <button type="button" aria-pressed={markers.enabled} disabled={editing}
                title="点击紫色编号查看控件知识，未标记的控件可右键查看"
                onClick={() => markers.setEnabled(true)}>
                <ScanSearch size={15} />查看知识
                {markers.enabled && markers.measured && <b>{markerCount}</b>}
              </button>
            </div>
          )}
          {currentView === "prototype" && picking && (
            <button
              className="picker-active"
              onClick={() => {
                prototype.current?.send("picker.cancel");
                setPicking(false);
              }}
            >
              <X size={14} />
              取消选择
            </button>
          )}
          {currentView === "documents" && referenceContext && !handbookReader && (
            <div className="reference-context-actions">
              {!handbookReader && <button type="button" aria-label="检索知识" title="检索知识（Ctrl+K / ⌘K）"
                onClick={() => setReferenceSearch(generation)}>
                <Search size={16} aria-hidden="true" /><span>检索</span>
              </button>}
              {viewDoc && <button type="button" ref={referenceToggle} aria-expanded={referencePanelOpen}
                aria-label="文档引用" title="文档引用"
                onClick={() => referencePanelOpen ? closeReferencePanel() : setReferencePanel(workspaceReferenceKey)}>
                <Link2 size={16} aria-hidden="true" /><span>引用</span>
              </button>}
            </div>
          )}
          {!handbookReader && documentTools}
          {currentView === "documents" && nativePackage && originalBook && <button type="button"
            className="document-overview-action" onClick={() => navigate({ reader: "standard" })}>
            <FileText size={14} aria-hidden="true" /> 返回文档
          </button>}
          {currentView === "documents" && originalBook && documentRef && (
            <button type="button" id="studio-document-history" className="workspace-history-action"
              disabled={editing || !!documentEditor}
              onClick={() => openObjectHistory("documents", documentRef.id, documentRef.name, "studio-document-history")}>
              <Clock3 size={14} aria-hidden="true" /> 文档历史
            </button>
          )}
          {currentView !== "documents" && route.release && canCopyDocument && (
            <button type="button" onClick={copyPosition}>
              <Copy size={14} aria-hidden="true" /> 复制准确位置
            </button>
          )}
          {graphEntry && (
            <button type="button" className="business-graph-entry" aria-haspopup="dialog" title="在当前原型上预览关联图谱" onClick={previewBusinessGraph}>
              <Network size={15} aria-hidden="true" /> 预览图谱
            </button>
          )}
          {!!catalog && currentView === "materials" && (
            <button type="button" onClick={openGraphGaps}>
              <ListChecks size={15} aria-hidden="true" /> 图谱资料缺口
            </button>
          )}
          {inPrototype && (p || (route.release && (canCopyBinding || canCopyPage))) && (
            <details
              className="prototype-more"
              onBlur={(event) => {
                if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) {
                  event.currentTarget.open = false;
                }
              }}
              onKeyDown={(event) => {
                if (event.key === "Escape" && event.currentTarget.open) {
                  event.preventDefault();
                  event.stopPropagation();
                  event.currentTarget.open = false;
                  event.currentTarget.querySelector("summary")?.focus();
                }
              }}
            >
              <summary id="studio-prototype-history">更多 <ChevronRight size={13} aria-hidden="true" /></summary>
              <div className="prototype-more-options">
                {p && (
                  <button
                    type="button"
                    disabled={editing || picking}
                    onClick={(event) => {
                      const more = event.currentTarget.closest("details");
                      if (more) more.open = false;
                      openObjectHistory("prototypes", p.package_key || p.id, p.name, "studio-prototype-history", {
                        vksHistoryPrototypeKey: p.package_key || p.id,
                      });
                    }}
                  >
                    <Clock3 size={14} aria-hidden="true" /> 原型历史
                  </button>
                )}
                {route.release && (canCopyBinding || canCopyPage) && (
                  <button type="button" onClick={copyPosition}>
                    <Copy size={14} aria-hidden="true" /> 复制准确位置
                  </button>
                )}
                {p && knownRuntimePosition && (
                  <PrototypePreviewAction
                    projectId={route.project}
                    scope={route.release ? { release_id: route.release } : { analysis_set_id: route.analysis }}
                    packageId={p.id}
                    route={knownRuntimePosition.route}
                    framePath={knownRuntimePosition.frame_path}
                    state={knownRuntimePosition.state}
                    bindingId={observedBinding?.id}
                  />
                )}
              </div>
            </details>
          )}
          {inPrototype && p && <button type="button" className="icon prototype-focus"
            aria-label={focusPrototype ? "退出原型全屏" : "原型全屏"} title={focusPrototype ? "退出原型全屏" : "原型全屏"}
            onClick={() => setFocusPrototype(!focusPrototype)}>
            {focusPrototype ? <Minimize size={17} /> : <Maximize size={17} />}
          </button>}
          <span className="subtle">
            {inPrototype || catalog?.prototype_only || compactView && !catalog || inBusinessGraph || deferGraphCatalog ? "" : catalog ? `${catalog.documents.length} 篇文档` : "正在加载…"}
          </span>
        </div>
      </div>
  );
  const body = (
    <div
      className="studio"
      data-view={currentView}
      data-prototype-focus={inPrototype && focusPrototype || undefined}
      data-document-view={currentView === "documents" ? "" : undefined}
    >
      <header className="topbar">
        <div className="studio-project-context">
          <div className="brand">
            <StudioMark />
            <b>知境 <span>Studio</span></b>
          </div>
          <button
            type="button"
            className="project-center-trigger"
            aria-label="项目中心"
            title="项目中心"
            onClick={() => navigate({ view: "projects" })}
            disabled={editing}
          >
            <Folders size={17} />
          </button>
          <select
            aria-label="当前项目"
            disabled={editing}
            value={route.project}
            onChange={(e) => openProject(e.target.value)}
          >
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </div>
        <StudioProjectNav current={inStorage ? "versions" : inBusinessGraph ? "business-graphs" : inPrototypeDirectory ? "prototype" : inKnowledgeWorkbench ? "links" : currentView}
          hasProject={!!route.project}
          onNavigate={openProjectDestination} />
        <div className="top-actions">
          {canSearch && <button type="button" className="studio-search" aria-label="搜索知识"
            title="搜索知识（Ctrl+K / ⌘K）" onClick={() => setReferenceSearch(generation)}>
            <Search size={16} /><span>搜索知识</span><kbd>⌘ K</kbd>
          </button>}
          {route.project && <ProjectTasks key={accountId + ":" + route.project} project={route.project} openRequest={projectTasksOpen}
            onOpen={(task) => {
              if (editing) { setNotice("请先保存或取消当前编辑"); return; }
              if (inDocuments) rememberReadingPosition();
              jump(taskDestination(task));
            }} onNavigate={(target) => jump(target)} />}
          {catalog && assistantPage && <button type="button" className="studio-ai" aria-label="AI 助手"
            aria-expanded={knowledge} onClick={toggleAssistant}>
            <Sparkles size={16} /><span>AI 助手</span>
          </button>}
          {!inStorage && !inBusinessGraph && !inGraphLanding && <span className="draft">
            <i />
            <span title={route.release || undefined}>
              {inFixedVersion ? "历史版本（只读）" : route.release ? `知识快照（只读） · ${route.release.slice(0, 8)}` : "当前资料"}
            </span>
          </span>}
          <button
            type="button"
            aria-label="退出登录" title="退出登录"
            className="icon"
            onClick={() => void onLogout()}
          >
            <LogOut size={16} />
          </button>
        </div>
      </header>
      {!(inDocuments && handbookReader) && contextBar}
      {destinationFeedback && showDestinationFeedback && (
        <div
          className="navigation-feedback"
          data-phase={destinationFeedback.phase}
          role={destinationFeedback.phase === "failed" ? "alert" : "status"}
        >
          <span>{destinationFeedback.phase === "runtime" && runtimeProgress ? runtimeProgress : destinationFeedback.message}</span>
          {(destinationFeedback.phase === "failed" || destinationFeedback.phase === "degraded") && (
            <>
              {currentLinkedDocument && (
                <button type="button" onClick={() => navigate({ doc: currentLinkedDocument, section: "" }, true, history.state || {})}>
                  打开当前文档
                </button>
              )}
              <button type="button" onClick={retryPosition}>重试定位</button>
              {inPrototype && linkedBinding && p && !bindingPageOnly && (
                <button type="button" onClick={() => setBindingPageFallback(retryNavigation())}>
                  仅打开页面
                </button>
              )}
              <button type="button" onClick={openVersionDirectory}>打开版本目录</button>
            </>
          )}
        </div>
      )}
      {error && !(hasDestination && scopeFailed) && (
        <div className="banner error" role="alert">
          {error}
          <button onClick={() => setError("")} aria-label="关闭错误">
            <X size={14} />
          </button>
        </div>
      )}
      {currentView === "documents" &&
        nativeDetail &&
        !nativeDetail.matches_index && (
          <div className="banner native-source-notice" role="status">
            {originalBook
              ? "正在查看导入原件；工作区正文已有修改，准确关联与最新内容请使用标准阅读。"
              : "工作区正文已有修改，当前显示准确修订。可选择“查看导入原件”阅读来源页面。"}
          </div>
        )}
      {currentView === "documents" &&
        originalBook &&
        !nativeDetail &&
        nativePackageModified && (
          <div className="banner native-source-notice" role="status">
            正在查看导入原件；此资料包的工作区正文已有修改，最新内容与准确关联请使用标准阅读。
          </div>
        )}
      {notice && catalog && (
        <div className="toast" role="status">
          <Check size={15} />
          {notice}
          <button onClick={() => setNotice("")} aria-label="关闭提示">
            <X size={13} />
          </button>
        </div>
      )}
      <main
        ref={workbenchHost}
        className={
          "workspace " +
          (inKnowledgeWorkbench ? "vks-workbench-active " : "") +
          (currentView === "links" ? "links-workspace " : "") +
          (referencePanelOpen ? "reference-sidebar-open " : "") +
          (knowledge &&
          docked &&
          !detached.open &&
          !documentChat &&
          inlineKnowledgeVisible
            ? "with-dock"
            : "")
        }
      >
        {openingFirstPrototype && (
          <div className="empty">
            {prototypeEntryError === generation ? (
              <button type="button" onClick={() => setPrototypeEntryRetry((retry) => retry + 1)}>重试打开原型</button>
            ) : <p role="status">正在打开原型菜单…</p>}
          </div>
        )}
        <section
          className="prototype-space"
          hidden={currentView !== "prototype" || !!retainedGraphPackage || openingFirstPrototype}
          style={pageRef && packageChoice?.format === "charge-prototype" && destinationFeedback?.phase !== "located" &&
            destinationFeedback?.phase !== "failed" ? { visibility: "hidden" } : undefined}
        >
          {runtimePackage ? (
            <>
              {(currentView === "prototype" || mountedPrototypeId === runtimePackage.id) && (
                <OriginalRuntime
                  key={runtimePackage.id + scope + `:${runtimeRestart}`}
                  url={prototypeUrl}
                  digest={runtimePackage.sha256}
                  kind="prototype"
                  prefetchedMaterial={prototypeMaterial}
                  initialRoute={bindingId ? linkedBinding?.target.route : page?.route}
                  storageScope={{
                    accountId,
                    projectId: route.project,
                    packageId: runtimePackage.package_key || runtimePackage.id,
                  }}
                  handle={prototype}
                  onStatus={setRuntimeProgress}
                  onEvent={onRuntime}
                  onFailure={(message) => {
                    setPreviewPosition(null);
                    if (!trackingDestination || !isCurrent(generation)) return;
                    settledReveal.current = generation;
                    cancelPendingReveal();
                    reportNavigation(generation, { phase: "failed", message });
                  }}
                />
              )}
            </>
          ) : !hasDestination && (
            <div className="empty">
              <BookOpen />
              <h2>
                {catalog ? "当前版本没有可运行的原型包" : "正在打开项目…"}
              </h2>
              <p>为这个项目导入 HTML 原型，保留菜单、表单和弹窗交互。</p>
              {catalog && (
                <button
                  className="primary"
                  onClick={() => navigate({ view: "materials" })}
                >
                  导入项目资料
                </button>
              )}
            </div>
          )}
          {inPrototype && markers.enabled && !picking && !editing && (
            <div className="vks-marker-layer">
              {markers.points.map(({ binding, x, y }, index) => (
                <button type="button" className="vks-marker" key={binding.id}
                  aria-pressed={knowledge && active?.id === binding.id}
                  aria-label={`查看控件知识 ${index + 1} · ${binding.target.label}`}
                  title={binding.title || binding.target.label}
                  style={{ left: `clamp(15px, ${100 * x}%, 100% - 15px)`, top: `clamp(15px, ${100 * y}%, 100% - 15px)` }}
                  onClick={(event) => {
                    const box = event.currentTarget.getBoundingClientRect();
                    if (!docked && !detached.open) {
                      const width = Number(floating.style?.width || 430);
                      const right = innerWidth - width - 24;
                      const left = box.right < right - 12 ? right : Math.max(8, box.left - width - 24);
                      floating.setPosition({ left, top: focusPrototype ? 64 : 132 });
                    }
                    void assist(controlForTarget(binding.target), "documents");
                  }}>{index + 1}</button>
              ))}
              {moduleMatch && <div className="vks-marker-help vks-module-links">
                <button type="button" title={moduleMatch.title}
                  onClick={() => void assist(controlForTarget(moduleMatch.target), "documents")}>
                  <BookOpen size={15} />{moduleMatch.target.label} · 模块知识
                </button>
                {!!components.length && <select aria-label="打开关联组件" value="" onChange={event => {
                  const match = components.find(row => row.id === event.target.value);
                  if (match) reveal(match);
                }}>
                  <option value="" disabled>关联组件（{components.length}）</option>
                  {components.map(row => <option key={row.id} value={row.id}>{row.title || row.target.label}</option>)}
                </select>}
              </div>}
              {!markerCount && <span role="status" className="vks-marker-help">
                {markers.measured ? "当前画面暂无可见的模块或控件关联，可右键查看知识" : "正在读取控件关联…"}
              </span>}
            </div>
          )}
        </section>
        {currentView === "dashboard" && (
          dashboardCatalog ? <Suspense fallback={<p role="status">正在打开工作台…</p>}>
            <ProjectDashboard key={readingScope} catalog={dashboardCatalog} loadingCatalog={dashboardCatalog === draftShell} project={route.project}
              lastDoc={lastRead.current?.key === readingScope ? lastRead.current.revision : undefined}
              lastGraph={lastGraph?.graph} lastPrototype={resumablePrototype?.packageKey}
              onTasks={() => setProjectTasksOpen((count) => count + 1)} name={projects.find((item) => item.id === route.project)?.name || "项目工作台"}
              graphs={graphNavigation} onRetry={retryGraphNavigation} onOpen={openProjectDestination}
              onDirectory={() => jump({ view: "prototypes" })}
              onDocument={(doc) => jump({ view: "documents", doc, reader: lastRead.current?.reader || "" })} />
          </Suspense> : !scopeFailed && <p role="status">正在读取项目资料…</p>
        )}
        {inDocuments && !documentCatalogReady && (
          <div className="empty">
            {scopeFailed ? (
              <button type="button" onClick={() => setScopeRetry((attempt) => attempt + 1)}>重新读取文档目录</button>
            ) : (
              <p className="document-loading" role="status">
                <LoaderCircle size={18} className="spinning" />
                正在读取文档目录…
              </p>
            )}
          </div>
        )}
        {inDocuments && documentCatalogReady && handbookReader && (
          <HandbookTemplate
            key={documentCache.id}
            projectName={
              projects.find((project) => project.id === route.project)?.name ||
              "项目知识库"
            }
            documents={catalog?.documents || []}
            navigation={catalog?.navigation}
            selectedDocument={route.doc}
            selectedSection={route.section}
            currentDocument={viewDoc}
            scopeKey={accountId + ":" + route.project + ":" + scope}
            toolbar={contextBar}
            moreTools={documentTools}
            selectionVersion={catalog?.selection_version}
            diagramCount={catalog?.diagram_count}
            loadDocument={(revision) => documentCache.load(revision)}
            searchDocuments={(query, signal) =>
              api<HandbookSearchResult[]>(
                `/api/v3/projects/${route.project}/document-presentation/search`,
                {
                  ...mutation("POST", {
                    ...(route.release
                      ? { release_id: route.release }
                      : { analysis_set_id: route.analysis }),
                    query,
                  }),
                  signal,
                },
              )
            }
            onOpen={(doc, section = "") =>
              navigate({ view: "documents", doc, section, reader: "handbook" })
            }
            showOverviewAction={false}
            onUpdate={() => navigate({ view: "materials" })}
            readOnly={!catalog?.editable}
            renderReader={documentArticle}
          />
        )}
        {inDocuments && documentCatalogReady && !handbookReader && (
          <DocumentLibrary
            key={documentCache.id}
            navigation={catalog?.navigation}
            documents={catalog?.documents || []}
            selectedDocument={route.doc}
            selectedSection={route.section}
            currentDocument={viewDoc}
            scopeKey={route.project + ":" + scope}
            selectionVersion={catalog?.selection_version}
            query={docQuery}
            onQuery={setDocQuery}
            allDocuments={route.doc_directory === "all"}
            onShowAll={() => navigate({ doc_directory: "all" })}
            onOpen={openStandardDocument}
            loadDocument={(revision) => documentCache.load(revision)}
            linkedDocuments={bindings
              .filter((binding) => !binding.excluded)
              .flatMap((binding) =>
                binding.sections.map((section) => section.document_revision_id),
              )}
            hidden={originalBook}
          >
            {documentArticle}
          </DocumentLibrary>
        )}
        {nativePackage &&
          accountId &&
          (bookMounted || (currentView === "documents" && originalBook)) && (
            <NativeDocumentPane
              key={nativePackage.id + scope}
              pack={nativePackage}
              native={nativeDetail || null}
              section={route.section}
              account={accountId}
              project={route.project}
              contentUrl={`${prefix}/packages/${nativePackage.id}/content?${scope}`}
              origins={networkOrigins}
              visible={currentView === "documents" && originalBook}
              requestKey={`${route.project}:${scope}:${generation}`}
              onLocation={nativeLocation}
              onLocated={() => reportNavigation(generation, {
                phase: "located",
                message: route.section ? "已定位到原文章节" : "已打开指定原文",
              })}
              onFailure={(message) => {
                if (!isCurrent(generation)) return;
                setNotice(message);
                navigate({ reader: "standard" }, true);
              }}
            />
          )}
        {referencePanelOpen && viewDoc && referenceContext && (
          <Panel>
            <DocumentReferences context={referenceContext} document={viewDoc} section={route.section} drawer onClose={closeReferencePanel} onPreview={showReference} onCheck={inspectReference} onCopy={copyChapterReference}
              onOpenGraph={!originalBook ? () => setReferenceGraph(referenceGraphKey) : undefined} />
          </Panel>
        )}
        {(currentView === "links" || inKnowledgeWorkbench || workbench) && (
          <KnowledgeTabs key={workspaceReferenceKey} project={route.project}
            analysis={!route.release && workbenchCatalog?.editable && !associationBlocked ? route.analysis : ""}
            selected={inKnowledgeWorkbench ? route.knowledge_tab || "maintenance" : currentView === "links" ? associationTab : ""}
            onSelect={key => {
              if (key === "maintenance" || key === "directory") {
                navigate({ view: "knowledge-workbench", knowledge_tab: key });
              } else {
                navigate({ view: "links", reference_tab: key, reference_document: "", reference_problem: "",
                  graph_tab: "", graph_run: "", graph_update: "" });
              }
            }}>
            {workbench && (
              <div hidden={!visibleWorkbench}>
                <Panel key={workbench.key}>
                  <KnowledgeWorkbench key={workbench.tab}
                    syncTarget={history.state?.vksSyncTarget}
                    openPackage={(pkg) => navigate({ view: "materials", release: "" }, false, {
                      vksMaterialsPosition: {
                        tab: "current", category: pkg.kind, status: "active", search: pkg.name, pages: 1, scroll: 0,
                      },
                    })}
                    projectId={workbench.project}
                    scope={workbench.scope}
                    tab={workbench.tab}
                    selectionVersion={workbench.catalog.selection_version}
                    editable={Boolean(workbench.catalog.editable && !workbench.release && !associationBlocked)}
                    documents={workbench.catalog.documents}
                    blockedReason={associationBlocked || undefined}
                    onOpenDraft={() => openWorkingDraft("knowledge-workbench")}
                    onOpen={(target, exact, versioned) => {
                      if (!visibleWorkbench) return;
                      if (versioned && exact.release_id) {
                        openFixedVersion(exact.release_id, target.document_id);
                        return;
                      }
                      setRetainedWorkbench({
                        ...visibleWorkbench,
                        focus: document.activeElement instanceof HTMLElement ? document.activeElement : null,
                        scroll: workbenchHost.current?.scrollTop || 0,
                      });
                      navigate({
                        view: "documents", doc: target.document_revision_id, section: target.section_revision_id || "",
                        release: exact.release_id || "", analysis: exact.analysis_set_id || "", reader: "standard",
                      }, false, { vksReferenceOrigin: true, vksKnowledgeReturn: "返回知识管理" });
                    }}
                    onSaved={refreshReferenceWorkspace}
                  />
                </Panel>
              </div>
            )}
          </KnowledgeTabs>
        )}
        <Panel key={currentView}>
          {inMaterials && !route.analysis && (
            <section className="materials-page" aria-label="资料管理">
              {scopeFailed ? (
                <button type="button" onClick={() => setScopeRetry((attempt) => attempt + 1)}>重新打开当前资料</button>
              ) : (
                <p role="status">正在打开当前资料…</p>
              )}
            </section>
          )}
          {inPrototypeDirectory && (
            <PrototypeDirectory
              key={prefix + scope}
              packages={catalog ? prototypePackages : undefined}
              onRetry={scopeFailed ? () => setScopeRetry((attempt) => attempt + 1) : undefined}
              primaryPackage={catalog?.primary_package_id}
              pagesPath={`${prefix}/previews/pages?${scope}`}
              selectionVersion={catalog?.selection_version}
              onOpen={(packageKey, pageRef = "") => jump({ view: "prototype", package: packageKey, page_ref: pageRef })}
              onImport={catalog?.editable ? () => navigate({ view: "materials" }) : undefined}
            />
          )}
          {inGraphLanding && (
            <section className="graph-workspace-empty" aria-label="图谱">
              {!navigationPath ? <p role="status">正在读取项目资料范围…</p> :
                graphNavigation.phase === "failed" ? <div role="alert">图谱暂时无法读取 <button type="button" onClick={retryGraphNavigation}>重试</button></div> :
                  graphNavigation.phase === "unavailable" ? <p role="status">当前范围无法读取图谱。</p> :
                    graphLandingEmpty ? <p role="status">{requestedGraphVersion ? "所选版本暂无该模块的可读图谱。" : "当前范围暂无可读图谱。"}</p>
                      : <p role="status">正在打开图谱…</p>}
              {(graphLandingEmpty || graphNavigation.phase === "unavailable") &&
                <button type="button" onClick={openGraphGapManagement}>打开图谱管理</button>}
              {route.release && graphLandingEmpty &&
                <button type="button" onClick={() => openWorkingDraft("business-graphs")}>查看当前工作区的图谱</button>}
            </section>
          )}
          {inBusinessGraph && (
            <div className="business-graph-workspace">
              {!route.graph_revision && <BusinessGraphSwitcher
                key={`${accountId}:${route.project}:${graphGapsAnalysis || route.release}`}
                currentGraphKey={route.graph}
                response={graphNavigation}
                onRetry={retryGraphNavigation}
                onSelect={(destination) => {
                  if (isCurrent(generation)) switchDirectoryGraph(destination, {
                    analysis: graphGapsAnalysis,
                    release: graphGapsAnalysis ? "" : route.release,
                  });
                }}
              />}
              <BusinessGraphView
                onWarmPreview={warmGraphPreview}
                key={`${accountId}:${route.project}`}
                route={route}
                generationAnalysis={graphGapsAnalysis}
                canEditGraph={canEditGraphs}
                onEvolutionApplied={() => {
                  setGraphCatalogRevision((revision) => revision + 1);
                  setNotice("图谱变更已应用到当前工作区");
                }}
                refreshKey={graphCatalogRevision}
                assessmentRevision={graphAssessmentRevision}
                onSummary={allowDirectory}
                onRead={route.analysis === graphGapsAnalysis ? graphAuto.observeRead : undefined}
                onNavigate={(patch, position) => {
                  if (!isCurrent(generation)) return;
                  rememberGraphPosition(position);
                  navigate(patch, false, { vksBusinessGraphPosition: position });
                }}
                onRememberPosition={rememberGraphPosition}
                onGaps={(position) => {
                  if (!isCurrent(generation)) return;
                  rememberGraphPosition(position);
                  if (graphDiagnostic || route.graph_revision) openGraphGaps();
                  else openGraphGapManagement();
                }}
                onBack={previousRoute && !graphLandingOrigin ? returnToGraphMenu : undefined}
                onHistory={(title, position) =>
                  openObjectHistory("graphs", route.graph, title, "studio-graph-history", { vksBusinessGraphPosition: position })}
                backLabel={graphManagementOrigin ? graphManagementOrigin.graph_tab === "progress" ? "返回构建进度"
                  : graphManagementOrigin.graph_tab === "records" ? "返回构建记录" : "返回业务完整性"
                  : previousRoute?.view === "documents" ? "返回文档" : previousRoute?.view === "business-graph" ? "返回来源图谱" : previousRoute?.view === "integrations"
                  ? previousRoute.integration_tab === "requests" ? "返回请求详情" : "返回同步详情" : undefined}
                onSaved={openSavedBusinessGraph}
                onOpen={openGraphLocation}
                onPreview={previewGraphLocation}
                restorePosition={history.state?.vksBusinessGraphPosition as GraphReadPosition | undefined}
              />
            </div>
          )}
          {currentView === "versions" && route.project && (
            <Panel>
              <VersionCenter key={accountId + ":" + route.project} route={route} navigate={navigate} account={accountId}
                onReturnOrigin={versionHistoryOrigin ? returnFromVersionHistory : undefined}
                historyObjectLabel={versionHistoryOrigin?.label}
                onOpenDomain={openDomainWorkspace}
                onRestored={refreshRestoredWorkspace}
                onBack={(stableId) => {
                  const domain = route.history_domain === "graphs" || route.history_domain === "prototypes"
                    ? route.history_domain : "documents";
                  openDomainWorkspace(domain, domain === "documents" ? stableId : route.history_object);
                }}
              />
            </Panel>
          )}
          {currentView === "integrations" && route.project && (
            <Suspense fallback={<div className="splash">正在打开接入中心…</div>}>
              <IntegrationCenter key={accountId + ":" + route.project} route={route} navigate={navigate}
                projectName={projects.find((project) => project.id === route.project)?.name}
                showTasks={() => setProjectTasksOpen((count) => count + 1)}
                follow={(target) => {
                  if (target.view === "versions") navigate(target, false, {
                    vksVersionHistoryOrigin: { hash: location.hash, label: route.integration_tab === "requests" ? "返回请求详情" : "返回同步详情", state: history.state },
                  });
                  else jump(target);
                }} />
            </Suspense>
          )}
          {inStorage && route.project && (
            <Suspense fallback={<div className="splash">正在打开存储与备份…</div>}>
              <StorageSettings key={route.project} project={route.project}
                onTab={version_tab => navigate({ view: "versions", version_tab })}
                onReturnOrigin={versionHistoryOrigin ? returnFromVersionHistory : undefined} />
            </Suspense>
          )}
          {currentView === "projects" && (
            <Projects onOpen={openProject} onUpdate={refreshProjects} />
          )}
          {currentView === "materials" && route.project && route.analysis && (
            <Materials
              key={accountId + route.project + route.analysis}
              project={route.project}
              analysis={route.analysis}
              accountId={accountId}
              graphDocuments={catalog?.graph_documents}
              onReadGraphDocument={(doc, position) => jump(
                { view: "documents", doc, reader: "standard", section: "", book: "" },
                { vksMaterialsPosition: position },
              )}
              onSync={(target) => navigate({ view: "knowledge-workbench", knowledge_tab: "directory" }, false, {
                vksSyncTarget: target,
              })}
              onChanged={materialsChanged}
              onAI={() => navigate({ view: "ai" })}
              onAssociations={() => navigate({ view: "links" })}
              onStorage={() => navigate({ view: "storage" })}
              onOpenCurrent={() => navigate({ ...materialsWorkspaceRoute(), analysis: "", view: "materials" })}
              position={history.state?.vksMaterialsPosition}
              selectionVersion={catalog?.selection_version ?? draftShell?.selection_version}
              onHistory={({ id, kind, name, focus, position }) => openObjectHistory(
                kind === "prototype" ? "prototypes" : "document_packages", id, name, focus,
                { vksMaterialsPosition: position },
              )}
              onCommit={(commitId, position) => openVersionHistory({
                commitId,
                originState: { vksMaterialsPosition: position },
              })}
              onVersions={(releaseId) => openVersionHistory({
                releaseId,
                originState: { vksVersionHistoryFocus: releaseId ? `material-version-${releaseId}` : "studio-materials-history" },
              })}
              onApplying={(active) =>
                setApplyingMaterials((scopes) => {
                  const { [migrationScope]: count = 0, ...others } = scopes;
                  if (active) return { ...others, [migrationScope]: count + 1 };
                  if (count > 1) return { ...others, [migrationScope]: count - 1 };
                  return others;
                })
              }
            />
          )}
          {currentView === "ai" && (
            <AISettings
              key={route.project}
              project={route.project}
              analysis={route.analysis}
              release={route.release}
              initialSource={returningFromAssistantSettings && history.state?.vksAssistantSettingsTab === "codex" ? "codex" : undefined}
            />
          )}
        </Panel>
        {inGraphManagement && (
          <Panel>
            <GraphManagementPanel
              key={navigationScope}
              project={route.project}
              projectName={projects.find((project) => project.id === route.project)?.name || "当前项目"}
              scope={graphGapsScope}
              response={graphNavigation}
              onRetry={retryGraphNavigation}
              diagnostic={graphDiagnostic}
              discoveryRun={route.graph_run}
              onCloseDiscovery={() => navigate({ graph_run: "" }, true)}
              taskRecord={taskId ? { id: taskId, started: taskGraph.run?.timing?.started_at, onReturn: returnToCurrent } : undefined}
              onImport={route.analysis && canEditGraphs ? () => openGraphImport() : undefined}
              canAdopt={!!canEditGraphs}
              onAdopted={() => {
                setGraphCatalogRevision((revision) => revision + 1);
                setGraphAdoptionRevision((revision) => revision + 1);
              }}
              tab={graphManagementTab}
              onTab={(tab) => navigate({ graph_tab: tab, graph_run: "", graph_update: "" })}
              onNavigate={(target) => jump(target)}
              onTask={(task) => jump(taskDestination(task))}
              onOpen={openGraphGapLocation}
            >
              {inGraphGaps && (
                <BusinessGraphGapsPanel
                  key={`${navigationScope}:${graphAdoptionRevision}`}
                  summary={graphNavigation} inspectionCache={inspectionCache}
                  refreshSummary={retryGraphNavigation}
                  project={route.project}
                  projectName={projects.find((project) => project.id === route.project)?.name || "当前项目"}
                  scope={graphGapsScope}
                  refreshKey={graphCatalogRevision}
                  assessmentRevision={graphAssessmentRevision}
                  onRead={graphAuto.observeRead}
                  automatic={graphReceipt.run}
                  onLoadReceipt={graphReceipt.loadReceipt}
                  taskRecord={!!taskId}
                  startedAnalysisId={graphReceipt.startedAnalysisId}
                  assessmentNotice={graphReceipt.error}
                  assessing={graphReceipt.pending}
                  workspaceBusy={!!taskId && (graphAuto.pending || graphAuto.saving || graphRunActive(graphAuto.run))}
                  savingPreviews={graphReceipt.saving}
                  onSavePreviews={graphReceipt.savePreviews}
                  onGeneratePreviews={graphGapsAnalysis ? (keys) => {
                    returnToCurrent();
                    return graphAuto.startPreviews(keys);
                  } : undefined}
                  onResolve={graphReceipt.resolve}
                  onAssess={graphGapsAnalysis ? (keys) => {
                    returnToCurrent();
                    void graphAuto.analyze(keys);
                  } : undefined}
                  onImport={graphGapsAnalysis ? () => openGraphImport("materials") : undefined}
                  onNavigate={openGraphGapLocation}
                />
              )}
            </GraphManagementPanel>
          </Panel>
        )}
        {currentView === "links" && ["documents", "check"].includes(associationTab) && referenceContext && catalog && (
          <Panel>
            <ReferenceManagement
              key={`${workspaceReferenceKey}:${associationTab}:${route.reference_document}:${route.reference_problem}`}
              context={referenceContext} documents={catalog.documents} packages={catalog.packages}
              load={(revision) => documentCache.load(revision)}
              initialDocument={route.reference_document} highlighted={route.reference_problem}
              check={associationTab === "check"} editable={!!catalog.editable && !route.release && !associationBlocked}
              onPreview={showReference} onRepair={(item, suggest) => setReferenceRepair({ workspace: workspaceReferenceKey, item, context: referenceContext, suggest })}
              onRefresh={refreshReferenceWorkspace} onReturn={history.state?.vksReferenceOrigin ? returnFromReference : undefined}
            />
          </Panel>
        )}
        {currentView === "links" && associationTab === "check" && referenceSaved?.workspace === workspaceReferenceKey && (
          <div className="reference-save-result">
            <span role="status">已保存修改</span>
            <button type="button" onClick={() => openReferenceLocation({ document_revision_id: referenceSaved.result.entity_revision_id })}>查看修改</button>
            {referenceSaved.undo && referenceContext && catalog?.editable && !associationBlocked && catalog.documents.some((item) => item.revision_id === referenceSaved.result.entity_revision_id) && (
              <Panel>
                <UndoReference key={referenceSaved.result.entity_revision_id} context={referenceContext} result={referenceSaved.result} undo={referenceSaved.undo} load={(revision) => documentCache.load(revision)} onSaved={(result) => void referenceChanged(result)} />
              </Panel>
            )}
          </div>
        )}
        <div
          hidden={currentView !== "links" || associationTab !== "prototype"}
          className="association-management-layout"
        >
          <Panel>
            {catalog && ((currentView === "links" && associationTab === "prototype") || hasOpenedLinks) && (
              <div className="association-management-overview">
                <BatchAssociations
                  key={"batch:" + route.project + scope}
                  project={route.project}
                  analysis={catalog.analysis_set_id}
                  accountId={accountId || ""}
                  visible={onManagement}
                  initialScan={useIndex ? management?.index?.scan : undefined}
                  initialStatus={useIndex ? management?.index?.batch ?? null : undefined}
                  editable={!!catalog.editable && !route.release}
                  associationBlocked={associationBlocked}
                  onChanged={reload}
                  refreshVersion={catalog.selection_version}
                  onReview={(mode) =>
                    setAssociationReviewTarget({
                      mode,
                      prototype: false,
                      range: batchRangeRef.current?.(mode) ?? { source: "blocked", items: [] },
                    })
                  }
                />
              </div>
            )}
            {currentView === "links" && associationTab === "prototype" && (
              <BindingsManager
                key={"bindings:" + route.project + scope}
                batchRangeRef={batchRangeRef}
                bindings={bindings}
                index={management?.index}
                indexError={management?.error}
                onReload={refreshReferenceWorkspace}
                packages={catalog?.packages}
                pagesPath={`${prefix}/previews/pages?${scope}`}
                inventoryUrl={
                  !route.release && route.analysis
                    ? `/api/v3/projects/${route.project}/associations/inventory?analysis_set_id=${encodeURIComponent(route.analysis)}`
                    : undefined
                }
                ready={bindingsReady}
                editable={!!catalog?.editable}
                associationBlocked={associationBlocked}
                canCreate={!!p}
                onCreate={startPicker}
                onReveal={reveal}
                onEdit={editBinding}
                onReview={(items) =>
                  setAssociationReviewTarget({ items, prototype: false })
                }
                renderBatchExplanation={catalog?.editable && !route.release ? (bindingIds) => (
                  <BatchExplanations
                    project={route.project}
                    analysis={catalog.analysis_set_id}
                    version={catalog.selection_version}
                    bindingIds={bindingIds}
                    blockedReason={associationBlocked}
                  />
                ) : undefined}
                onToggle={(b) => void exclude(b)}
                onSource={(b, i) => openDoc(b.sections[i], b)}
                renderSummary={(b) => (
                  <AssociationMarkdown
                    sections={b.sections}
                    groups={b.citation_groups}
                    recovery={b.recovery}
                    onReference={reference => openDoc(reference, b)}
                  >
                    {b.summary}
                  </AssociationMarkdown>
                )}
              />
            )}
          </Panel>
        </div>
      </main>
      {referenceSearch === generation && canSearch && referenceContext && searchCatalog && (
        <Panel>
          <DocumentSearch context={referenceContext} documents={searchCatalog.documents} onClose={() => setReferenceSearch(null)}
            controls={inPrototype && bindingsReady ? bindings.filter((b) =>
              !b.excluded && b.package_id === p?.id && b.target.selector !== "body") : undefined}
            onControl={inPrototype && p && bindingPath ? (id) => {
              const match = bindings.find((b) => b.id === id && b.package_id === p.id && !b.excluded);
              if (!match) return;
              setReferenceSearch(null);
              void assist(controlForTarget(match.target), "documents");
            } : undefined}
            onGraph={(destination) => {
              setReferenceSearch(null);
              if (inDocuments) rememberReadingPosition();
              if (inPrototype && resumablePrototype) {
                history.replaceState({ ...history.state, vksPrototypeInstance: resumablePrototype.instanceId }, "");
              }
              switchDirectoryGraph(destination, { analysis: route.analysis, release: route.release });
            }}
            onOpen={(location, release) => {
              if (inDocuments || release) return openEmbedLocation(location, release);
              setReferenceSearch(null);
              jump({ view: "documents", reader: "handbook", book: "", binding: "", page_ref: "",
                doc: location.document_revision_id, section: location.section_revision_id || "" },
                inPrototype ? { vksPrototypeInstance: resumablePrototype?.instanceId } : {});
            }} />
        </Panel>
      )}
      {catalog && documentEditor?.workspace === workspaceReferenceKey && currentView === "documents" && (
        <Panel>
          <DraftDocumentEditor document={documentEditor.document} embed={documentEditor.embed} context={documentEditor.context} documents={catalog.documents} packages={catalog.packages} load={(revision) => documentCache.load(revision)} onClose={() => setDocumentEditor(undefined)} onSaved={(result) => void referenceChanged(result)} onRefresh={refreshDraftDocument} />
        </Panel>
      )}
      {catalog && referenceRepair?.workspace === workspaceReferenceKey && currentView === "links" && (
        <Panel>
          <RepairReference autoSuggest={referenceRepair.suggest} item={referenceRepair.item} context={referenceRepair.context} documents={catalog.documents} packages={catalog.packages} load={(revision) => documentCache.load(revision)} onClose={() => setReferenceRepair(undefined)} onSaved={(result, undo) => void referenceChanged(result, undo)} onRefresh={refreshDraftDocument} />
        </Panel>
      )}
      {referencePanelOpen && !originalBook && referenceGraph === referenceGraphKey && viewDoc && referenceContext && (
        <ReferenceDialog title="局部引用图" onClose={() => setReferenceGraph("")}>
          <DocumentLocalReferenceGraph context={referenceContext} document={viewDoc} section={route.section}
            embeds={embedProjection?.items} onOpen={(location, release) => {
              setReferenceGraph("");
              setReferencePanel("");
              openEmbedLocation(location, release);
            }} />
        </ReferenceDialog>
      )}
      {referencePreview.preview && referenceContext && (
        <ReferencePreview {...referencePreview.preview} context={referenceContext} load={(revision) => documentCache.load(revision)} onClose={referencePreview.close} onOpen={openReferenceLocation} onCheck={inspectReference} />
      )}
      {currentView === "documents" &&
        !originalBook &&
        prototypeChapter &&
        selectedEntries &&
        selectedChapterName && (
          <DocumentPrototypeEntries
            chapter={selectedChapterName}
            entries={selectedEntries}
            onClose={() => setPrototypeChapter(null)}
            onOpen={(binding, pageOnly) =>
              openPrototypeFromChapter(binding, pageOnly, prototypeChapter)
            }
          />
        )}
      {menu && currentView === "prototype" && menu.packageId === p?.id && (
        <div
          ref={menuRef}
          className="control-menu"
          role="menu"
          aria-label="控件知识菜单"
          style={{ left: menu.x, top: menu.y }}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              setMenu(null);
              return;
            }
            const buttons = Array.from(
              e.currentTarget.querySelectorAll("button"),
            );
            const i = buttons.indexOf(
              document.activeElement as HTMLButtonElement,
            );
            if (["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) {
              e.preventDefault();
              buttons[
                e.key === "Home"
                  ? 0
                  : e.key === "End"
                    ? buttons.length - 1
                    : (i + (e.key === "ArrowDown" ? 1 : buttons.length - 1)) %
                      buttons.length
              ]?.focus();
            }
          }}
        >
          <div className="control-menu-title">
            <MousePointer2 size={14} />
            {menu.target.label}
          </div>
          <button
            role="menuitem"
            onClick={() => void assist(menu, "documents")}
          >
            <BookOpen size={16} />
            查看关联文档
          </button>
          <button role="menuitem" disabled={!!associationBlocked} title={associationBlocked || undefined}
            onClick={() => void assist(menu, "explain")}>
            <Sparkles size={16} />
            AI 讲解此功能
          </button>
          <button
            role="menuitem"
            onClick={() => {
              chooseControl(menu);
              setMenu(null);
              setAssistantMode("chat");
              setKnowledge(true);
              setAssistantOptions(false);
            }}
          >
            <Sparkles size={16} />向 AI 提问
          </button>
          <button
            role="menuitem"
            disabled={!!associationBlocked}
            title={associationBlocked || undefined}
            onClick={() => void assist(menu, "explain", true)}
          >
            <Link2 size={16} />
            重新检索与讲解
          </button>
          <hr />
          <button
            role="menuitem"
            disabled={!catalog?.editable || !bindingsReady}
            onClick={() => {
              if (!checkBindingsReady()) return;
              const b = bindingForTarget(bindings, menu.packageId, menu.target);
              setMenu(null);
              beginBindingEdit(menu.packageId, menu.target, b);
            }}
          >
            <Link2 size={16} />
            手动补充关联
          </button>
        </div>
      )}
      {catalog && assistantPage && !(knowledge && docked && !detached.open) && (
        <button
          ref={assistantTrigger}
          className={
            "assistant-launcher" +
            (currentView === "documents" && originalBook
              ? " native-reader-launcher"
              : "") +
            (knowledge ? " expanded" : "")
          }
          style={
            launcherPosition
              ? {
                  left: launcherPosition.left,
                  top: launcherPosition.top,
                  right: "auto",
                  bottom: "auto",
                }
              : undefined
          }
          aria-label={
            knowledge && !detached.open ? "收起知识助手" : "打开知识助手"
          }
          aria-expanded={knowledge}
          aria-controls="knowledge-assistant"
          onPointerDown={dragLauncher}
          onClick={(e) => {
            if (launcherMoved.current && e.detail !== 0) {
              launcherMoved.current = false;
              e.preventDefault();
              return;
            }
            launcherMoved.current = false;
            toggleAssistant();
          }}
          title={
            detached.open
              ? "打开独立窗口"
              : retrieving || assisting
                ? "正在整理相关知识"
                : "知识助手"
          }
        >
          {detached.open ? (
            <ArrowUpRight size={20} />
          ) : knowledge ? (
            <X size={20} />
          ) : (
            <MessageSquareText size={21} strokeWidth={1.75} />
          )}
          {!knowledge &&
            (related?.sections.length ||
              active?.sections.length ||
              assistant?.sections.length ||
              0) > 0 && (
              <span className="assistant-badge">
                {Math.min(
                  9,
                  related?.sections.length ||
                    active?.sections.length ||
                    assistant?.sections.length ||
                    0,
                )}
              </span>
            )}
          {!knowledge && (retrieving || assisting) && (
            <span className="assistant-activity" aria-label="正在整理知识" />
          )}
          <span className="assistant-launcher-label">
            {detached.open ? "独立窗口" : knowledge ? "收起助手" : "知识助手"}
          </span>
        </button>
      )}
      {catalog && (
        <DocumentAssistant
          key={accountId + route.project + scope}
          visible={knowledge && documentChat && assistantPage}
          reading={currentView === "documents"}
          detachedWindow={detached.controller}
          detachedOpen={detached.open}
          onDetach={detachAssistant}
          scopeKey={accountId + route.project + scope + chatSources}
          prefix={prefix}
          baseline={
            route.release
              ? { release_id: route.release }
              : { analysis_set_id: route.analysis }
          }
          document={documentRef || undefined}
          documents={catalog.documents.length}
          onClose={collapseAssistant}
          onAskSelection={() => {
            setCitationChat(null);
            setKnowledge(true);
            setAssistantOptions(false);
            switchKnowledge("chat");
            if (detached.open) detached.controller.open();
          }}
          onSettings={openAssistantSettings}
          onIndex={() => navigate({ view: "ai" })}
          onCitation={openDoc}
          onUpdated={async (operations) => {
            const c = await api<Catalog>(`${prefix}/catalog?${scope}&separate_graph_material=true`);
            const changed = operations.find(
              (operation) => operation.kind === "document",
            );
            if (changed?.revision_id)
              navigate({ doc: changed.revision_id, section: "" }, true);
            setCatalog(c);
          }}
        />
      )}
      {knowledge && !documentChat && catalog && (
        <DetachedPortal
          target={detached.open ? detached.controller.prototypeMount : null}
        >
          <aside
            ref={windowRef}
            id="knowledge-assistant"
            aria-label="知识助手"
            hidden={!inlineKnowledgeVisible && !detached.open}
            className={"knowledge-window " + (docked ? "docked" : "")}
            style={floating.style}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.stopPropagation();
                if (assistantOptions) setAssistantOptions(false);
                else collapseAssistant();
              }
            }}
          >
            <div className="knowledge-header" onPointerDown={drag}>
              <div>
                <GripHorizontal size={16} />
                <b>{editing ? "补充关联" : inPrototype && target && target.selector !== "body" ? "控件知识" : "知识助手"}</b>
              </div>
              <div>
                <button
                  className="icon assistant-detach-open"
                  aria-label="弹出独立窗口"
                  onClick={detachAssistant}
                >
                  <ArrowUpRight size={16} />
                </button>
                <button
                  className={"icon " + (assistantOptions ? "enabled" : "")}
                  aria-label="助手选项"
                  aria-pressed={assistantOptions}
                  disabled={editing}
                  onClick={() => setAssistantOptions(!assistantOptions)}
                >
                  <Settings2 size={16} />
                </button>
                <button
                  className="icon"
                  aria-label={editing ? "关闭关联编辑" : "收起助手面板"}
                  disabled={saving}
                  onClick={collapseAssistant}
                >
                  <X size={16} />
                </button>
              </div>
            </div>
            {assistantOptions && (
              <section className="assistant-options" aria-label="助手选项">
                <div className="assistant-options-heading">
                  <span className="eyebrow">偏好与工具</span>
                  <h3>让助手按你的方式工作</h3>
                </div>
                <button
                  className="assistant-option-link"
                  aria-label="模块知识"
                  disabled={!moduleTitle}
                  onClick={() =>
                    prototype.current?.send("knowledge.request", {
                      scope: "module",
                      mode: "documents",
                    })
                  }
                >
                  <BookOpen size={18} />
                  <span>
                    <b>模块知识</b>
                    <small>
                      {moduleTitle
                        ? moduleTitle.split(" · ")[0]
                        : "等待当前模块加载"}
                    </small>
                  </span>
                  <ChevronRight size={16} />
                </button>
                <label className="assistant-option-toggle">
                  <span>
                    <b>自动关联模块与控件</b>
                    <small>在后台整理，收起时以图标提示</small>
                  </span>
                  <input
                    type="checkbox"
                    aria-label="自动关联模块与控件"
                    checked={automatic}
                    onChange={(e) => automaticPreference(e.target.checked)}
                  />
                </label>
                <label className="assistant-option-toggle">
                  <span>
                    <b>
                      <Pin size={13} /> 固定当前知识
                    </b>
                    <small>保留当前内容，暂停跟随页面操作</small>
                  </span>
                  <input
                    type="checkbox"
                    aria-label="固定当前知识"
                    checked={pinned}
                    onChange={(e) => setPinned(e.target.checked)}
                  />
                </label>
                <div className="assistant-layout">
                  <span>展开方式</span>
                  <div>
                    <button
                      aria-pressed={!docked}
                      onClick={() => {
                        setDocked(false);
                        setPosition(null);
                      }}
                    >
                      浮动小窗
                    </button>
                    <button
                      aria-pressed={docked}
                      onClick={() => {
                        setDocked(true);
                        setPosition(null);
                      }}
                    >
                      <PanelRight size={14} />
                      侧边展开
                    </button>
                  </div>
                </div>
                <button
                  className="assistant-options-back"
                  onClick={() => {
                    floating.reset();
                    setDocked(false);
                  }}
                >
                  恢复默认位置与大小
                </button>
                <div className="assistant-option-tools">
                  <button
                    onClick={() => {
                      openAssistantSettings();
                    }}
                  >
                    <Settings2 size={16} />
                    模型与知识库设置
                    <ChevronRight size={15} />
                  </button>
                  <button
                    onClick={() => {
                      navigate({ view: "links" });
                      collapseAssistant();
                    }}
                  >
                    <Link2 size={16} />
                    知识管理
                    <ChevronRight size={15} />
                  </button>
                  <button
                    disabled={!catalog?.editable || !p || !bindingsReady}
                    onClick={startPicker}
                  >
                    <MousePointer2 size={16} />
                    手动补充关联
                    <ChevronRight size={15} />
                  </button>
                </div>
                <p className="assistant-option-help">
                  操作原型时，助手会跟随当前模块和按钮。右键页面或控件，可直接查看文档或呼出
                  AI 讲解。
                </p>
                <button
                  className="assistant-options-back"
                  onClick={() => setAssistantOptions(false)}
                >
                  返回知识内容
                  <ChevronRight size={14} />
                </button>
              </section>
            )}
            {!assistantOptions && (
              <>
                <div className="knowledge-context">
                  <MousePointer2 size={14} />
                  <span>
                    {documentChat
                      ? documentChatLabel
                      : target?.label || "请选择一个原型操作"}
                  </span>
                  {graphEntry && !editing && <button type="button" className="context-graph-link" aria-haspopup="dialog" title="在当前原型上预览关联图谱" onClick={previewBusinessGraph}>
                    <Network size={14} />预览图谱
                  </button>}
                  <span className="pill">
                    {documentChat
                      ? "文档问答"
                      : editing
                        ? "维护关联"
                        : target?.selector === "body"
                          ? "模块知识"
                          : "控件知识"}
                  </span>
                </div>
                {!editing && (target || documentChat) && (
                  <div
                    className="knowledge-tabs"
                    role="tablist"
                    aria-label="知识内容"
                  >
                    {!documentChat && (
                      <button
                        role="tab"
                        aria-selected={assistantMode === "documents"}
                        onClick={() => switchKnowledge("documents")}
                      >
                        文档
                      </button>
                    )}
                    {!documentChat && (
                      <button
                        role="tab"
                        aria-selected={assistantMode === "explain"}
                        disabled={!!associationBlocked}
                        title={associationBlocked || undefined}
                        onClick={() => switchKnowledge("explain")}
                      >
                        AI 讲解
                      </button>
                    )}
                    <button
                      role="tab"
                      aria-selected={assistantMode === "chat"}
                      onClick={() => switchKnowledge("chat")}
                    >
                      回答
                    </button>
                  </div>
                )}
                <AssistantBody chat={assistantMode === "chat" && !editing}>
                  {!editing &&
                    assistantMode === "chat" &&
                    (target || documentChat) && (
                      <KnowledgeChat
                        chat={chat}
                        prefix={prefix}
                        label={documentChat ? documentChatLabel : target!.label}
                        onCitation={(reference) => {
                          setCitationChat({
                            scope: route.project + scope,
                            key: chatKey,
                            documentChat,
                            context: chatContext,
                            documentId: chatDocument?.revision_id,
                            packageId: chatPackage,
                            sourceFingerprint: chatSources,
                          });
                          openDoc(reference);
                        }}
                        onSettings={openAssistantSettings}
                      />
                    )}
                  <div
                    hidden={
                      documentChat || (!editing && assistantMode === "chat")
                    }
                  >
                    {!editing &&
                      active &&
                      active.validity_status !== "valid" && (
                        <p className="assistant-background">
                          资料已更新，原有关联正在重新核对；可先查看检索结果。
                        </p>
                      )}
                    {!editing && retrieving && !related && (
                      <div className="assistant-loading" role="status">
                        <LoaderCircle size={18} className="spinning" />
                        <b>正在查找本地章节…</b>
                      </div>
                    )}
                    {!editing && assisting && (
                      <div className="assistant-background" role="status">
                        <LoaderCircle size={14} className="spinning" />
                        {assistantMode === "documents"
                          ? "相关章节已显示，AI 正在后台核对关联…"
                          : "AI 正在生成讲解，可先切换查看相关文档…"}
                      </div>
                    )}
                    {!editing && assistantError && !assisting &&
                      lastAssist.current?.mode === assistantMode && (
                        <AssistantFailure
                          problem={assistantError}
                          title={assistantMode === "explain" ? "暂未完成讲解" : "暂未完成关联"}
                          hasSources={!!related?.sections.length}
                          retryLabel="重试"
                          onRetry={() => {
                            const previous = lastAssist.current;
                            if (previous && !associationBlocked)
                              void assist(previous.control, previous.mode, true, true);
                          }}
                          onSettings={openAssistantSettings}
                        />
                      )}
                    {!editing &&
                      related &&
                      (assistantMode === "documents" || !assistant) && (
                        <section
                          className="related-results"
                          aria-label="相关文档检索结果"
                        >
                          <span className="eyebrow">
                            {related.origin === "binding"
                              ? "已保存的准确引用"
                              : related.retrieval === "hybrid"
                                ? "RAG 向量 + 关键词匹配 · 待 AI 核对"
                                : "本地章节匹配 · 待 AI 核对"}
                          </span>
                          <h2>{related.title}</h2>
                          {assistantMode === "documents" && active?.summary && (
                            <section aria-label="关联说明">
                              <span className="eyebrow">关联说明</span>
                              <AssociationMarkdown
                                sections={active.sections}
                                groups={active.citation_groups}
                                recovery={active.recovery}
                                onReference={(reference) =>
                                  previewSource(reference, active)
                                }
                              >
                                {active.summary}
                              </AssociationMarkdown>
                            </section>
                          )}
                          {!related.sections.length && (
                            <p>尚未找到相关章节，可在文档页搜索或补充资料。</p>
                          )}
                          {related.sections.length > 0 && (
                            <ReferenceDisclosure
                              key={`related:${JSON.stringify(target)}`}
                              count={related.sections.length}
                            >
                              <InlineSourcePreview
                                label={
                                  related.origin === "retrieval"
                                    ? "查看匹配片段"
                                    : undefined
                                }
                              >
                                {related.sections.map((c) => (
                                  <div key={c.revision_id}>
                                    <h4>{c.name}</h4>
                                    <Markdown
                                      documentId={
                                        catalog?.documents.find(
                                          (d) =>
                                            d.revision_id ===
                                            c.document_revision_id,
                                        )?.id
                                      }
                                      revisionId={c.document_revision_id}
                                    >
                                      {c.content}
                                    </Markdown>
                                  </div>
                                ))}
                              </InlineSourcePreview>
                              {related.sections.map((c) => (
                                <button
                                  key={c.revision_id}
                                  className="citation"
                                  onClick={() =>
                                    previewSource(
                                      c,
                                      related.binding_id
                                        ? { id: related.binding_id }
                                        : undefined,
                                    )
                                  }
                                >
                                  <FileText size={18} />
                                  <span>
                                    {related.binding_id === active?.id && citationLabel(active?.citation_groups, c.revision_id)}{c.document_name}
                                    <small>{c.name}</small>
                                  </span>
                                  <ArrowUpRight size={15} />
                                </button>
                              ))}
                            </ReferenceDisclosure>
                          )}
                          {!!related.related_sections?.length && (
                            <details className="more-related-sections">
                              <summary>
                                更多本地相关章节 ·{" "}
                                {related.related_sections.length}
                              </summary>
                              <p className="assistant-provenance">
                                以下是检索候选，可查看核对；尚未保存为当前关联。
                              </p>
                              {related.related_sections.map((c) => (
                                <button
                                  key={c.revision_id}
                                  className="citation"
                                  onClick={() => previewSource(c)}
                                >
                                  <FileText size={18} />
                                  <span>
                                    {c.document_name}
                                    <small>{c.name}</small>
                                  </span>
                                  <ArrowUpRight size={15} />
                                </button>
                              ))}
                            </details>
                          )}
                        </section>
                      )}
                    {!editing && assistant && assistantMode === "explain" && (
                      <section
                        className="assistant-answer"
                        aria-label="AI 功能讲解"
                      >
                        <span className="eyebrow">
                          <Sparkles size={13} /> AI 讲解 ·{" "}
                          {assistant.model_id || "章节检索"}
                          {assistant.cached ? " · 已缓存" : ""}
                        </span>
                        <div className="assistant-answer-title">
                          <h2>{assistant.title}</h2>
                        </div>
                        {explanationStale && (
                          <p className="assistant-background">
                            关联已更新，可点击“重新讲解”生成新的讲解。
                          </p>
                        )}
                        {assistantMode === "explain" && (
                          <Markdown
                            references={assistant.sections}
                            onReference={(reference) =>
                              previewSource(
                                reference,
                                assistant.binding_id
                                  ? { id: assistant.binding_id }
                                  : undefined,
                              )
                            }
                          >
                            {assistant.explanation}
                          </Markdown>
                        )}
                        {assistant.unknowns.length > 0 && (
                          <details open>
                            <summary>尚需确认</summary>
                            <ul>
                              {assistant.unknowns.map((u, i) => (
                                <li key={i}>{u}</li>
                              ))}
                            </ul>
                          </details>
                        )}
                        <p className="assistant-provenance">
                          {active
                            ? "根据已关联章节生成讲解"
                            : "根据当前检索章节生成讲解"}
                        </p>
                        {assistant.sections.length > 0 && (
                          <ReferenceDisclosure
                            key={`explain:${JSON.stringify(target)}`}
                            count={assistant.sections.length}
                          >
                            <InlineSourcePreview>
                              {assistant.sections.map((c) => (
                                <div key={c.revision_id}>
                                  <h4>{c.name}</h4>
                                  <Markdown
                                    documentId={
                                      catalog?.documents.find(
                                        (d) =>
                                          d.revision_id ===
                                          c.document_revision_id,
                                      )?.id
                                    }
                                    revisionId={c.document_revision_id}
                                  >
                                    {c.content}
                                  </Markdown>
                                </div>
                              ))}
                            </InlineSourcePreview>
                            {assistant.sections.map((c) => (
                              <button
                                key={c.revision_id}
                                className="citation"
                                onClick={() =>
                                  previewSource(
                                    c,
                                    assistant.binding_id
                                      ? { id: assistant.binding_id }
                                      : undefined,
                                  )
                                }
                              >
                                <FileText size={18} />
                                <span>
                                  {c.document_name}
                                  <small>{c.name}</small>
                                </span>
                                <ArrowUpRight size={15} />
                              </button>
                            ))}
                          </ReferenceDisclosure>
                        )}
                      </section>
                    )}
                    {editing ? (
                      <>
                        <label>
                          知识标题
                          <input
                            aria-label="知识标题"
                            value={title}
                            maxLength={160}
                            onChange={(e) => setTitle(e.target.value)}
                          />
                        </label>
                        <label>
                          业务说明
                          <textarea
                            aria-label="业务说明"
                            placeholder="描述业务规则、适用条件和操作结果…"
                            value={summary}
                            maxLength={512000}
                            onChange={(e) => setSummary(e.target.value)}
                            rows={4}
                          />
                        </label>
                        {fixedCitations && <p role="status">{editSections
                          ? "编辑时保留原稿引用编号和对应章节，独立补证不计入正文引用。如需更换章节，请重新关联。"
                          : "原稿引用和当前可读章节无法完整对应，暂不能保存，请先重新关联。"}</p>}
                        <label>
                          关联文档
                          <div className="search">
                            <Search size={14} />
                            <input
                              disabled={fixedCitations}
                              aria-label="搜索关联文档"
                              placeholder="搜索文档…"
                              value={popupQuery}
                              onChange={(e) => setPopupQuery(e.target.value)}
                            />
                          </div>
                          <select
                            disabled={fixedCitations}
                            aria-label="关联文档"
                            value={editDocId}
                            onChange={(e) => {
                              setEditDocId(e.target.value);
                              setSectionId("");
                            }}
                          >
                            <option value="">请选择文档</option>
                            {catalog?.documents
                              .filter(
                                (d) =>
                                  d.name.includes(popupQuery) ||
                                  d.revision_id === editDocId,
                              )
                              .map((d) => (
                                <option key={d.id} value={d.revision_id}>
                                  {d.name}
                                </option>
                              ))}
                          </select>
                        </label>
                        <label>
                          {editSections && editSections.length > 1
                            ? "第 1 条原文"
                            : "准确章节"}
                          <select
                            disabled={fixedCitations}
                            aria-label="关联章节"
                            value={sectionId}
                            onChange={(e) => setSectionId(e.target.value)}
                          >
                            <option value="">请选择章节</option>
                            {editDoc?.sections.map((s) => (
                              <option
                                key={s.id}
                                value={s.revision_id}
                                disabled={editSections
                                  ?.slice(1)
                                  .some(
                                    (section) =>
                                      section.revision_id === s.revision_id,
                                  )}
                              >
                                {s.name}
                              </option>
                            ))}
                          </select>
                        </label>
                        {editSections && editSections.length > 1 && (
                          <details className="inline-preview">
                            <summary>
                              保留其余 {editSections.length - 1} 条原文依据
                            </summary>
                            <ul>
                              {editSections.slice(1).map((section, index) => (
                                <li key={section.revision_id}>
                                  {fixedCitations ? citationLabel(editSession?.binding?.citation_groups, section.revision_id)
                                    : `[${index + 2}] `}{section.document_name} / {section.name}
                                </li>
                              ))}
                            </ul>
                          </details>
                        )}
                        {selectedSection && (
                          <div className="section-preview">
                            <span className="eyebrow">原文预览</span>
                            <Markdown
                              documentId={editDoc?.id}
                              revisionId={editDoc?.revision_id}
                            >
                              {selectedSection.content}
                            </Markdown>
                          </div>
                        )}
                      </>
                    ) : assistant ||
                      assisting ||
                      related ||
                      retrieving ? null : assistantMode === "documents" &&
                      active &&
                      !active.excluded &&
                      active.validity_status === "valid" ? (
                      <>
                        <div className="knowledge-title">
                          <span className="eyebrow">
                            {active.origin === "model"
                              ? "AI 自动关联 · " + active.model_id
                              : "业务知识"}
                          </span>
                          <h2>{active.title}</h2>
                        </div>
                        {assistantMode === "documents" && (
                          <AssociationMarkdown
                            sections={active.sections}
                            groups={active.citation_groups}
                            recovery={active.recovery}
                            onReference={(reference) =>
                              previewSource(reference, active)
                            }
                          >
                            {active.summary}
                          </AssociationMarkdown>
                        )}
                        <ReferenceDisclosure
                          key={`saved:${active.id}:${active.point_revision_id}`}
                          count={active.sections.length}
                        >
                          <InlineSourcePreview>
                            {active.sections.map((c) => (
                              <Markdown
                                key={c.revision_id}
                                documentId={
                                  catalog?.documents.find(
                                    (d) =>
                                      d.revision_id === c.document_revision_id,
                                  )?.id
                                }
                                revisionId={c.document_revision_id}
                              >
                                {c.content}
                              </Markdown>
                            ))}
                          </InlineSourcePreview>
                          {active.sections.map((c) => (
                            <button
                              key={c.revision_id}
                              className="citation"
                              onClick={() => previewSource(c, active)}
                            >
                              <FileText size={18} />
                              <span>
                                {citationLabel(active.citation_groups, c.revision_id)}{c.document_name}
                                <small>{c.name}</small>
                              </span>
                              <ArrowUpRight size={15} />
                            </button>
                          ))}
                        </ReferenceDisclosure>
                      </>
                    ) : (
                      <div className="knowledge-empty">
                        <div>
                          <Link2 size={27} />
                        </div>
                        <h3>
                          {target?.selector === "body"
                            ? "这个模块还没有关联知识"
                            : target
                              ? "这个操作还没有关联知识"
                              : "边操作，边查看知识"}
                        </h3>
                        <p>
                          {target
                            ? target.selector === "body"
                              ? "AI 会检索模块职责、主要业务流程及相关文档；也可以右键页面空白处呼出。"
                              : "右键这个控件，或点击 AI 讲解，查看相关文档与功能说明。"
                            : "在原型中打开模块或点击按钮，助手会自动整理相关知识。也可以右键选择查看文档或 AI 讲解。"}
                        </p>
                        {target && assistantMode === "explain" && (
                          <button
                            className="primary"
                            disabled={!!associationBlocked}
                            title={associationBlocked || undefined}
                            onClick={() =>
                              control.current &&
                              void assist(control.current, "explain")
                            }
                          >
                            <Sparkles size={15} />
                            生成 AI 讲解
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                </AssistantBody>
                <footer className="knowledge-footer">
                  {editing ? (
                    <>
                      <span>保存到当前资料</span>
                      <button disabled={saving} onClick={collapseAssistant}>
                        取消
                      </button>
                      <button
                        className="primary"
                        disabled={
                          saving ||
                          !summary.trim() ||
                          !title.trim() ||
                          !sectionId
                        }
                        onClick={() => void save()}
                      >
                        {saving ? "保存中…" : "保存关联"}
                      </button>
                    </>
                  ) : (
                    <>
                      <span>
                        <i className="status-dot" />
                        {documentChat
                          ? "根据项目文档回答"
                          : assistantMode === "explain"
                            ? assistant
                              ? "讲解已生成"
                              : "功能讲解"
                            : active
                              ? assistantError
                                ? "已有关联已保留"
                                : "关联已保存"
                              : "跟随原型操作"}
                      </span>
                      {!documentChat &&
                        target &&
                        assistantMode !== "chat" &&
                        (assistantMode === "explain" || catalog?.editable) && (
                          <button
                            disabled={
                              assisting || !bindingsReady || active?.excluded || !!associationBlocked
                            }
                            title={associationBlocked || undefined}
                            onClick={() =>
                              assistantMode === "explain"
                                ? control.current &&
                                  void assist(control.current, "explain", true)
                                : openReassociation()
                            }
                          >
                            <Sparkles size={14} />{" "}
                            {assistantMode === "explain"
                              ? "重新讲解"
                              : active
                                ? "AI 重新关联"
                                : "AI 关联"}
                          </button>
                        )}
                      {!documentChat &&
                        active &&
                        assistantMode === "documents" && (
                          <button
                            disabled={!catalog?.editable || !bindingsReady}
                            onClick={() => editBinding(active)}
                          >
                            编辑知识
                          </button>
                        )}
                    </>
                  )}
                </footer>
              </>
            )}
            {!docked &&
              (
                [
                  "n",
                  "s",
                  "e",
                  "w",
                  "nw",
                  "ne",
                  "sw",
                  "se",
                ] as ResizeDirection[]
              ).map((direction) => (
                <button
                  key={direction}
                  type="button"
                  className={"knowledge-resize knowledge-resize-" + direction}
                  tabIndex={direction === "se" ? 0 : -1}
                  aria-label={
                    direction === "se"
                      ? "调整助手大小"
                      : `调整助手大小 ${direction}`
                  }
                  title="按住拖动调整大小，或使用方向键"
                  onPointerDown={(event) => floating.begin(event, direction)}
                  onKeyDown={(event) => {
                    const delta: Record<string, [number, number]> = {
                      ArrowLeft: [-20, 0],
                      ArrowRight: [20, 0],
                      ArrowUp: [0, -20],
                      ArrowDown: [0, 20],
                    };
                    if (delta[event.key]) {
                      event.preventDefault();
                      floating.keyboardResize(...delta[event.key]);
                    }
                  }}
                />
              ))}
            {sourcePreview && (
              <SourcePreview
                reference={sourcePreview.reference}
                returnLabel="返回"
                onClose={() => setSourcePreview(null)}
                onOpen={() => {
                  openDoc(sourcePreview.reference, sourcePreview.binding);
                  setSourcePreview(null);
                }}
              />
            )}
          </aside>
        </DetachedPortal>
      )}
      {(associationReviewTarget ||
        (route.review && currentView === "links" && catalog?.editable && !route.release)) && (
        <DetachedPortal
          target={
            associationReviewTarget?.prototype && detached.open
              ? detached.controller.prototypeMount
              : null
          }
        >
          <Panel>
            <AssociationReview
              key={route.review || "new-review"}
              project={route.project}
              analysis={route.analysis}
              items={associationReviewTarget?.items}
              mode={associationReviewTarget?.mode}
              range={associationReviewTarget?.range}
              resumeJobId={route.review || undefined}
              blockedReason={associationBlocked}
              addedChapter={associationReviewTarget?.addedChapter}
              onClose={() => {
                setAssociationReviewTarget(null);
                if (route.review) navigate({ review: "" }, true);
              }}
              onSaved={associationSaved}
            />
          </Panel>
        </DetachedPortal>
      )}
      {associationChapter &&
        catalog?.editable &&
        route.view === "documents" && (
          <Panel>
            <DocumentAssociation
              key={route.project + scope + route.doc}
              project={route.project}
              analysis={route.analysis}
              chapter={associationChapter}
              onClose={() => setAssociationChapter(null)}
              onSelect={(target) => {
                setAssociationReviewTarget({
                  prototype: false,
                  items: [target],
                  addedChapter: {
                    name: associationChapter.name,
                    document: associationChapter.document,
                  },
                });
                setAssociationChapter(null);
              }}
            />
          </Panel>
        )}
    </div>
  );
  return (
    <MarkdownReadingContext.Provider value={markdownReading}>
      {body}
      {graphPreview && <Panel>
        <BusinessGraphView
          route={graphPreview}
          generationAnalysis=""
          quickLook={{ onClose: () => setLinkedGraph(undefined), onEnter: enterBusinessGraph }}
          onNavigate={patch => setLinkedGraph({ generation, route: {
            ...graphPreview, step: "", edge: "", effect: "", impact: "", ...patch,
          } })}
          onRememberPosition={() => {}}
          onGaps={enterBusinessGraph}
          onSaved={openSavedBusinessGraph}
          onOpen={openGraphLocation}
          onPreview={(source, destination, position) => {
            const release = destination.release || graphPreview.release;
            const scoped = { ...destination, release, analysis: release ? "" : graphPreview.analysis };
            setGraphSourcePreview({ generation, source, destination: scoped, position });
          }}
        />
      </Panel>}
      {activeGraphPreview && (
        <Panel>
          {previewPrototype && separatePreview ? (
            <SavedPrototypePreview
              key={JSON.stringify([accountId, route.project, sourceRelease, previewPrototype])}
              project={route.project} release={sourceRelease} account={accountId} source={previewPrototype}
              onClose={closeGraphSourcePreview}
              onOpen={() => openGraphLocation(activeGraphPreview.destination, activeGraphPreview.position)}
            />
          ) : previewPrototype ? (
            <GraphPrototypePreview
              key={`${generation}:${catalog?.selection_version}:${previewPrototype.package_key}:${previewPrototype.binding_id || previewPrototype.page_ref}`}
              source={previewPrototype}
              project={route.project}
              scope={route.release ? { release_id: route.release } : { analysis_set_id: route.analysis }}
              stateRoot={catalog?.storage_format === "state_root"}
              pack={previewPackage}
              binding={previewBinding}
              waiting={!scopeFailed && (!catalog || !!previewPrototype.binding_id && !bindingsReady)}
              material={previewMaterial}
              account={accountId}
              contentUrl={previewPackage ? prototypeContentUrl(previewPackage) : ""}
              onClose={closeGraphSourcePreview}
              onOpen={() => openGraphLocation(activeGraphPreview.destination, activeGraphPreview.position)}
            />
          ) : "document_revision_id" in activeGraphPreview.source && (
            <GraphDocumentPreview
              key={`${generation}:${catalog?.selection_version}:${activeGraphPreview.source.document_revision_id}:${activeGraphPreview.source.section_revision_id}`}
              source={activeGraphPreview.source}
              load={async (revision, signal) => {
                const sourceRelease = activeGraphPreview.destination.release || route.release;
                if (sourceRelease) {
                  const source = activeGraphPreview.source as GraphEvidence;
                  const base = `/api/v5/projects/${encodeURIComponent(route.project)}/documents`;
                  const query = new URLSearchParams({ release_id: sourceRelease });
                  const entry = source.document_id
                    ? { stable_id: source.document_id, title: source.document_label }
                    : (await api<{ stable_id: string; revision_id: string; title: string }[]>(
                      `${base}?${query}`, { signal },
                    )).find(item => item.revision_id === revision);
                  if (!entry) throw new Error("所引用的文档修订在该保存版中不可读。");
                  query.set("section_revision_id", source.section_revision_id);
                  query.set("max_chars", "30000");
                  const excerpt = source.excerpt ? await source.excerpt(sourceRelease) : await api<{
                    document_id: string; document_revision_id: string; section_revision_id: string;
                    markdown: string; next_offset: number | null;
                  }>(`${base}/${encodeURIComponent(entry.stable_id)}/excerpt?${query}`, { signal });
                  if (excerpt.document_id !== entry.stable_id || excerpt.document_revision_id !== revision ||
                      excerpt.section_revision_id !== source.section_revision_id) {
                    throw new Error("保存版返回的原文章节与图谱引用不一致。");
                  }
                  return {
                    id: entry.stable_id, revision_id: revision, name: entry.title, content: excerpt.markdown,
                    sections: [{
                      id: excerpt.section_revision_id, revision_id: excerpt.section_revision_id, name: source.label,
                      content: excerpt.markdown, start_line: 1, render_start_line: 1,
                    }],
                    truncated: excerpt.next_offset != null,
                  };
                }
                const document = await documentCache.refresh(revision);
                return {
                  ...document,
                  content: document.content ?? document.sections.map((section) => section.content).join("\n\n"),
                  sections: documentMarkdownSections(document),
                };
              }}
              onClose={closeGraphSourcePreview}
              onOpen={() => openGraphLocation(activeGraphPreview.destination, activeGraphPreview.position)}
            />
          )}
        </Panel>
      )}
      {graphGapsAt === generation && (
        <Panel>
          <BusinessGraphGapsPanel
            project={route.project}
            projectName={projects.find((project) => project.id === route.project)?.name || "当前项目"}
            scope={graphGapsScope}
            refreshKey={graphCatalogRevision}
            assessmentRevision={graphAssessmentRevision}
            onRead={graphAuto.observeRead}
            assessmentNotice={graphDiagnostic
              ? graphAssessmentError?.scope === assessmentIdentity ? graphAssessmentError.message : undefined
              : undefined}
            onAssess={graphDiagnostic ? () => setGraphAssessmentRetry((value) => value + 1) : undefined}
            onClose={() => setGraphGapsAt(undefined)}
            onImport={graphDiagnostic ? () => openGraphImport("materials", true) : undefined}
            onManage={!graphDiagnostic && graphGapsAnalysis ? openGraphGapManagement : undefined}
            onNavigate={openGraphGapLocation}
          />
        </Panel>
      )}
      {graphImport?.at === generation && (
        <Panel>
          <BusinessGraphImport
            project={route.project}
            scope={route.release ? { release_id: route.release } : { analysis_set_id: route.analysis }}
            analysis={graphGapsAnalysis}
            initialMode={graphImport.mode}
            diagnostic={diagnosticGraphImport}
            onClose={() => {
              setGraphImport(undefined);
              if (graphImport.returnToGaps && isCurrent(generation)) openGraphGaps();
            }}
            onImported={() => {
              if (isCurrent(generation)) setGraphCatalogRevision((revision) => revision + 1);
            }}
            onMaterialsImported={() => {
              if (isCurrent(generation)) setGraphCatalogRevision((revision) => revision + 1);
            }}
            onSupplementLinked={(release) => {
              if (!isCurrent(generation)) return;
              returnToCurrent();
              if (diagnosticGraphImport && release) setImportedGraphSource({ project: route.project, release });
              else if (graphImport.mode === "materials" && !release) void graphAuto.analyze([]);
              else void graphAuto.startSupplement(release);
            }}
            onOpenMaterials={() => {
              setGraphImport(undefined);
              navigate(materialsWorkspaceRoute(route.analysis), false, { vksReturnKey: undefined });
            }}
          />
        </Panel>
      )}
      {linkPreview && (
        <DocumentPagePreview
          title={linkPreview.document.name}
          documentId={linkPreview.document.id}
          revision={linkPreview.document.revision_id}
          fragment={linkPreview.fragment}
          section={linkPreview.target?.section}
          content={linkPreview.target?.content}
          sections={linkPreview.target?.sections}
          error={linkPreview.error}
          onClose={() => closeDocumentLinkPreview()}
          onOpen={linkPreview.target && (() => {
            const section = linkPreview.target?.section || "";
            closeDocumentLinkPreview(true);
            openMarkdownDocument(
              linkPreview.document, linkPreview.fragment, section,
              !!linkPreview.fragment && !section, linkPreview.fromIndexedPreview,
            );
          })}
        />
      )}
      {attachmentPreview?.generation === generation && (
        <DocumentAttachmentPreview link={attachmentPreview.link} onClose={() => setAttachmentPreview(null)} />
      )}
    </MarkdownReadingContext.Provider>
  );
}

// A graph can refer to a saved release different from the surrounding workspace.
// Keep its catalog, bindings and material isolated from the active prototype.
function SavedPrototypePreview({ project, release, account, source, onClose, onOpen }: {
  project: string; release: string; account: string; source: GraphPrototype;
  onClose: () => void; onOpen: () => void;
}) {
  const [result, setResult] = useState<{
    pack?: Pick<Catalog["packages"][number], "id" | "package_key" | "sha256">;
    binding?: Binding; material?: PrototypeMaterial; url?: string; stateRoot?: boolean;
  }>();
  const { package_key, binding_id } = source;
  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const prefix = `/api/v3/projects/${encodeURIComponent(project)}/interactive`;
    const scope = new URLSearchParams({ release_id: release });
    let material: PrototypeMaterial | undefined;
    const position = source.position;
    if (!binding_id && source.page_ref && position?.release_id === release) {
      const url = `${prefix}/packages/${position.package_id}/content?${scope}`;
      const pack = { id: position.package_id, package_key, sha256: position.sha256 };
      material = new PrototypeMaterial(url, pack.sha256, hostedStudio ? account : undefined,
        position.format === "charge-prototype", true);
      setResult({ pack, material, url, stateRoot: true });
      return () => material?.dispose();
    }
    void Promise.all([
      api<Catalog>(`${prefix}/catalog?${scope}&separate_graph_material=true`, options),
      binding_id ? api<Binding[]>(`${prefix}/bindings?${scope}&binding_id=${encodeURIComponent(binding_id)}`, options) : [],
    ]).then(([catalog, bindings]) => {
      if (controller.signal.aborted) return;
      const pack = catalog.release_id === release && catalog.packages.find(item =>
        item.kind === "prototype" && (item.package_key || item.id) === package_key);
      if (!pack) return setResult({});
      const binding = bindings.find(item => !item.excluded && item.package_id === pack.id && item.id === binding_id);
      const url = `${prefix}/packages/${pack.id}/content?${scope}`;
      if (pack.sha256) material = new PrototypeMaterial(url, pack.sha256, hostedStudio ? account : undefined,
        pack.format === "charge-prototype");
      setResult({ pack, binding, material, url, stateRoot: catalog.storage_format === "state_root" });
    }).catch(() => { if (!controller.signal.aborted) setResult({}); });
    return () => { controller.abort(); material?.dispose(); };
  }, [project, release, package_key, binding_id, account, source]);
  return <GraphPrototypePreview source={source} project={project} account={account} scope={{ release_id: release }}
    waiting={!result} stateRoot={result?.stateRoot} pack={result?.pack} binding={result?.binding} material={result?.material}
    contentUrl={result?.url || ""} onClose={onClose} onOpen={onOpen} />;
}
