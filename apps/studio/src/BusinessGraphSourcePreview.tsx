import { useEffect, useRef, useState } from "react";
import { api, apiResponse, mutation } from "../../web/src/api";
import { DocumentPagePreview } from "./DocumentPagePreview";
import { ReferenceDialog } from "./ReferencePreview";
import { OriginalRuntime, isTarget, samePage, type PrototypeMaterial, type RevealResult, type RuntimeHandle, type Target } from "./runtime";
import type { GraphEvidence, GraphPrototype, GraphScope } from "./businessGraph";
import type { MarkdownSection } from "./RichMarkdown";
import "./BusinessGraphSourcePreview.css";

type SourcePackage = {
  id: string;
  package_key?: string;
  revision_id?: string;
  sha256: string;
};

type SourceBinding = {
  id: string;
  binding_version: number;
  point_revision_id: string;
  target: Target;
};

type PreviewDocument = {
  id: string;
  revision_id: string;
  name: string;
  content: string;
  sections: MarkdownSection[];
  truncated?: boolean;
};

type PreviewProps = { onClose: () => void; onOpen: () => void };

export function GraphDocumentPreview({ source, load, onClose, onOpen }: PreviewProps & {
  source: GraphEvidence;
  load: (revision: string, signal: AbortSignal) => Promise<PreviewDocument>;
}) {
  const loader = useRef(load);
  loader.current = load;
  const [result, setResult] = useState<{ document?: PreviewDocument; error?: string }>();
  useEffect(() => {
    const controller = new AbortController();
    void loader.current(source.document_revision_id, controller.signal).then((document) => {
      if (controller.signal.aborted) return;
      if (document.revision_id !== source.document_revision_id ||
          !document.sections.some((section) => section.revision_id === source.section_revision_id)) {
        setResult({ error: "当前保存位置中无法读取该文档章节。" });
        return;
      }
      setResult({ document });
    }, (error: unknown) => {
      if (!controller.signal.aborted) setResult({ error: error instanceof Error ? error.message : "无法读取文档预览。" });
    });
    return () => controller.abort();
  }, [source.document_revision_id, source.section_revision_id]);

  const document = result?.document;
  return (
    <DocumentPagePreview
      title={document?.name || source.document_label}
      dialogLabel="关联文档预览"
      documentId={document?.id || ""}
      revision={source.document_revision_id}
      fragment=""
      section={source.section_revision_id}
      content={document?.content}
      sections={document?.sections}
      notice={document?.truncated ? "这里显示引用章节的开头，可打开文档阅读余下内容。" : undefined}
      error={result?.error}
      onClose={onClose}
      onOpen={document ? onOpen : undefined}
    />
  );
}

type SourcePage = Pick<Target, "route" | "frame_path"> & {
  package_artifact_id: string;
  page_ref: string;
};

type PrototypeVisual =
  | { kind: "image"; url: string }
  | { kind: "runtime"; page: SourcePage }
  | { kind: "unavailable"; message: string; canOpen: boolean };

const pngBase64 = /^iVBORw0KGgo[A-Za-z0-9+/]+={0,2}$/;

function prototypeLocator(project: string, release: string, pack: SourcePackage, source: GraphPrototype, binding?: SourceBinding) {
  const scope = {
    locator_version: 1,
    project_id: project,
    release_id: release,
    package_artifact_id: pack.id,
    package_key: pack.package_key || undefined,
    package_revision_id: pack.revision_id || undefined,
    package_sha256: pack.sha256,
  };
  if (binding) return {
    ...scope, kind: "prototype_binding", binding_id: binding.id,
    point_revision_id: binding.point_revision_id, binding_version: binding.binding_version,
  };
  return { ...scope, kind: "prototype_page", page_ref: source.page_ref, state: "default" };
}

function ReadOnlyPrototype({ contentUrl, digest, material, account, project, packageId, target, pageOnly, onStatus, onLocated, onUnavailable }: {
  contentUrl: string;
  digest: string;
  material: PrototypeMaterial;
  account: string;
  project: string;
  packageId: string;
  target: Target;
  pageOnly: boolean;
  onStatus: (message: string) => void;
  onLocated: () => void;
  onUnavailable: (message: string) => void;
}) {
  const runtime = useRef<RuntimeHandle | null>(null);
  const request = useRef("");
  const callbacks = useRef({ onLocated, onUnavailable });
  callbacks.current = { onLocated, onUnavailable };
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  return (
    <div className="business-graph-preview-runtime" inert aria-hidden="true">
      <OriginalRuntime
        url={contentUrl}
        digest={digest}
        kind="prototype"
        previewOnly
        prefetchedMaterial={material}
        initialRoute={target.route}
        storageScope={{ accountId: account, projectId: project, packageId }}
        handle={runtime}
        onStatus={onStatus}
        onFailure={onUnavailable}
        onEvent={(event) => {
          if (event.type === "context.changed" && runtime.current && !request.current) {
            request.current = runtime.current.send("target.reveal", { target, page_only: pageOnly });
            timer.current = window.setTimeout(() => callbacks.current.onUnavailable("原型画面定位超时。"), 15000);
          } else if (event.type === "command.result" && event.request_id === request.current) {
            window.clearTimeout(timer.current);
            const result = event.payload as RevealResult;
            const same = result?.ok && result.route === target.route &&
              JSON.stringify(result.frame_path) === JSON.stringify(target.frame_path);
            const control = isTarget(result?.target) && samePage(target, result.target) &&
              result.target.selector === target.selector && result.target.label === target.label;
            if (same && (pageOnly || control && (!target.state ||
                result.state_verified && result.observed_state === target.state))) {
              onLocated();
            } else {
              onUnavailable(result?.message || "无法在预览中定位准确的原型位置。");
            }
          }
        }}
      />
    </div>
  );
}

export function GraphPrototypePreview({
  source, project, scope, pack, binding, waiting, material, account, contentUrl, stateRoot, onClose, onOpen,
}: PreviewProps & {
  source: GraphPrototype;
  project: string;
  scope: GraphScope;
  stateRoot?: boolean;
  pack?: SourcePackage;
  binding?: SourceBinding;
  waiting: boolean;
  material?: PrototypeMaterial;
  account: string;
  contentUrl: string;
}) {
  const [visual, setVisual] = useState<PrototypeVisual>();
  const [located, setLocated] = useState(false);
  const [runtimeStatus, setRuntimeStatus] = useState("");
  const release = "release_id" in scope ? scope.release_id : "";
  const analysis = "analysis_set_id" in scope ? scope.analysis_set_id : "";
  const base = `/api/v3/projects/${encodeURIComponent(project)}/interactive/previews`;
  useEffect(() => {
    if (waiting || !pack || source.binding_id && !binding) return;
    const request = new AbortController();
    async function read() {
      if (!pack) return;
      const position = source.position;
      if (position && release && source.page_ref && !source.binding_id && position.release_id === release &&
          position.package_id === pack.id && position.sha256 === pack.sha256 && material) {
        setVisual({ kind: "runtime", page: {
          route: position.route, frame_path: position.frame_path,
          page_ref: source.page_ref, package_artifact_id: pack.id,
        } });
        return;
      }
      // The screenshot store only supports legacy manifests. Resolve the page
      // against the same saved version for state-root releases.
      if (release && !stateRoot) {
        const response = await apiResponse(base + "/read", {
          ...mutation("POST", { release_id: release, max_width: 960, locator: prototypeLocator(project, release, pack, source, binding) }),
          signal: request.signal,
        });
        const preview = await response.json();
        if (request.signal.aborted) return;
        if (preview.data?.status === "available" && typeof preview.image_base64 === "string" &&
            preview.image_base64.length <= 218456 && pngBase64.test(preview.image_base64)) {
          setVisual({ kind: "image", url: "data:image/png;base64," + preview.image_base64 });
          return;
        }
      }
      const query = new URLSearchParams(release ? { release_id: release } : { analysis_set_id: analysis });
      query.set("package", pack.id);
      if (binding) {
        query.set("route", binding.target.route);
        query.set("frame_path", JSON.stringify(binding.target.frame_path));
      } else if (source.page_ref) query.set("page_ref", source.page_ref);
      const index = await api<{ items: SourcePage[] }>(base + "/pages?" + query, { signal: request.signal });
      if (request.signal.aborted) return;
      const page = index.items.length === 1 && index.items[0];
      if (page && page.package_artifact_id === pack.id &&
          (binding ? samePage(page, binding.target) : page.page_ref === source.page_ref) && material) {
        setVisual({ kind: "runtime", page });
      } else {
        setVisual({ kind: "unavailable", message: "没有适用于此位置的只读原型画面。", canOpen: true });
      }
    }
    void read().catch((error: unknown) => {
      if (!request.signal.aborted)
        setVisual({ kind: "unavailable", message: error instanceof Error ? error.message : "无法读取原型预览。", canOpen: false });
    });
    return () => request.abort();
  }, [waiting, pack, source, binding, release, analysis, project, base, material, stateRoot]);

  const missing = !waiting && (!pack || !!source.binding_id && !binding);
  const canOpen = visual?.kind === "image" || visual?.kind === "runtime" && located ||
    visual?.kind === "unavailable" && visual.canOpen;
  const page = visual?.kind === "runtime" ? visual.page : undefined;
  const target = binding?.target || (page && {
    ...page, selector: "", label: "", state: "", open_steps: [],
  });
  return (
    <ReferenceDialog title="关联原型预览" onClose={onClose} className="business-graph-source-preview">
      <h3>{source.label}</h3>
      {missing && <p role="alert">当前版本中无法读取该原型位置。</p>}
      {!missing && !visual && <p role="status">正在读取原型预览…</p>}
      {visual?.kind === "image" && <img alt={source.label} src={visual.url} />}
      {visual?.kind === "unavailable" && <p role={visual.canOpen ? "status" : "alert"}>{visual.message}</p>}
      {page && pack && material && target && (
        <>
          {!located && <p role="status">{runtimeStatus || "正在定位原型画面…"}</p>}
          <div className="business-graph-preview-frame" data-located={located}>
            <ReadOnlyPrototype
              contentUrl={contentUrl} digest={pack.sha256} material={material}
              account={account} project={project} packageId={pack.package_key || pack.id}
              target={target} pageOnly={!binding}
              onStatus={setRuntimeStatus}
              onLocated={() => setLocated(true)}
              onUnavailable={(message) => setVisual({ kind: "unavailable", message, canOpen: true })}
            />
          </div>
        </>
      )}
      <div className="reference-actions">
        <button type="button" onClick={onClose}>返回图谱</button>
        {canOpen && <button type="button" className="primary" onClick={onOpen}>打开原型</button>}
      </div>
    </ReferenceDialog>
  );
}
