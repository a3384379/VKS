import { useEffect, useId, useRef, useState } from "react";
import { CheckCircle2, FileJson, FileText, UploadCloud, X } from "lucide-react";
import { ApiError, api, mutation } from "../../web/src/api";
import { graphEndpoint, type GraphScope } from "./businessGraph";
import { uploadMaterialFiles } from "./materialUpload";
import "./BusinessGraphImport.css";

type Format = "graphs" | "materials";
type WorkspaceVersion = { id: string; name: string; version: string };
type WorkspaceState = { analysis_set_id: string; selection_version: number; editable: boolean };
type MaterialLibrary = WorkspaceState & { packages: { id: string; active_revision_id: string | null }[] };
type Snapshot = { id: string; release_no: string };
type GraphDocument = Record<string, unknown>;
type GraphFiles = { graphs: GraphDocument[]; release: string };
type GraphImportPreview = {
  release_id: string;
  release_no: string;
  batch_digest: string;
  graphs: {
    graph_key: string;
    title: string;
    existing: boolean;
    changed: boolean;
    scenario_count: number;
    gap_count: number;
  }[];
};
type GraphImportResult = {
  release_id: string;
  release_no: string;
  saved_count: number;
  graph_keys: string[];
};
type DocumentPreview = {
  package_id: string;
  revision_id: string;
  documents: number;
  sections: number;
  selection_version: number;
  unchanged?: boolean;
  warnings?: string[];
};
type DocumentImport = {
  workspace: WorkspaceState;
  preview: DocumentPreview;
  filenames: string[];
  activate: RequestInit;
  activation?: WorkspaceState;
  checkpoint?: RequestInit;
  snapshot?: Snapshot;
};
type SupplementResult = {
  source_release_id: string;
  source_release_no: string;
  linked_files: number;
  linked_gaps: number;
  unmatched: { filename: string; reason: string }[];
};

const maxGraphFiles = 128;
const graphBytesLimit = 16 * 1024 * 1024;
const maxDocumentFiles = 100;
const packageName = "关联图谱补充资料";

function asObject(value: unknown): value is GraphDocument {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function readGraphFiles(files: File[]): Promise<GraphFiles> {
  if (files.reduce((size, file) => size + file.size, 0) > graphBytesLimit) {
    throw new Error("图谱 JSON 总大小超过 16 MB，请拆分批次。");
  }
  const graphs: GraphDocument[] = [];
  for (const file of files) {
    let content: unknown;
    try {
      const decoded = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
      content = JSON.parse(decoded);
    } catch {
      throw new Error(`${file.name} 不是有效的 UTF-8 JSON 文件。`);
    }
    const rows = Array.isArray(content) ? content
      : asObject(content) && Array.isArray(content.graphs) ? content.graphs
      : asObject(content) && asObject(content.graph) ? [content.graph]
      : [content];
    if (!rows.length || !rows.every((row) => asObject(row) && typeof row.graph_key === "string" && typeof row.release_id === "string")) {
      throw new Error(`${file.name} 缺少图谱键或保存版本，请使用结构化图谱 JSON。`);
    }
    if (graphs.length + rows.length > maxGraphFiles) {
      throw new Error(`每批最多导入 ${maxGraphFiles} 张图谱，请拆分文件。`);
    }
    graphs.push(...rows);
  }
  const releaseIds = new Set(graphs.map((graph) => String(graph.release_id).toLowerCase()));
  if (releaseIds.size !== 1) throw new Error("这批文件涉及不同保存版本，请按版本分批导入。");
  const graphKeys = new Set(graphs.map((graph) => graph.graph_key));
  if (graphKeys.size !== graphs.length) throw new Error("这批文件中出现了重复图谱，请检查模块键。");
  return { graphs, release: [...releaseIds][0] };
}

function asError(cause: unknown) {
  return cause instanceof Error ? cause.message : "操作未完成，请重试。";
}

export default function BusinessGraphImport({
  project, scope, analysis, initialMode = "graphs", diagnostic = false, onClose, onImported, onMaterialsImported, onSupplementLinked, onOpenMaterials,
}: {
  project: string;
  scope: GraphScope;
  analysis?: string;
  initialMode?: Format;
  diagnostic?: boolean;
  onClose: () => void;
  onImported: (result?: GraphImportResult) => void;
  onMaterialsImported?: (result: { analysis_set_id: string; selection_version: number }) => void;
  onSupplementLinked?: (sourceReleaseId?: string) => void;
  onOpenMaterials?: () => void;
}) {
  const title = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const output = useRef<HTMLDivElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const pending = useRef<AbortController | null>(null);
  const currentAnalysis = "analysis_set_id" in scope ? scope.analysis_set_id : analysis;
  const scopedRelease = "release_id" in scope ? scope.release_id : "";
  const importEndpoint = graphEndpoint(project);
  const materialEndpoint = `/api/v3/projects/${encodeURIComponent(project)}/materials`;
  const [format, setFormat] = useState(initialMode);
  const [fileList, setFileList] = useState<File[]>([]);
  const [graphFiles, setGraphFiles] = useState<GraphFiles>();
  const [versions, setVersions] = useState<WorkspaceVersion[]>([]);
  const [targetRelease, setTargetRelease] = useState(scopedRelease);
  const [loading, setLoading] = useState(true);
  const [canEdit, setCanEdit] = useState(false);
  const [contextError, setContextError] = useState("");
  const [busy, setBusy] = useState("");
  const [committing, setCommitting] = useState(false);
  const [error, setError] = useState("");
  const [graphPreview, setGraphPreview] = useState<{ data: GraphImportPreview; graphs: GraphDocument[] }>();
  const [graphResult, setGraphResult] = useState<GraphImportResult>();
  const [documentImport, setDocumentImport] = useState<DocumentImport>();
  const [documentsResult, setDocumentsResult] = useState<SupplementResult>();

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => {
      pending.current?.abort();
      element?.close();
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setContextError("");
    void (async () => {
      try {
        const workspace = await api<WorkspaceState>(`${materialEndpoint}/open`, {
          ...mutation("POST", currentAnalysis ? { analysis_set_id: currentAnalysis } : {}),
          signal,
        });
        const query = new URLSearchParams({ analysis_set_id: workspace.analysis_set_id });
        const history = await api<{ versions: WorkspaceVersion[] }>(`${materialEndpoint}/versions?${query}`, { signal });
        if (signal.aborted) return;
        setCanEdit(workspace.editable);
        setVersions(history.versions);
        setTargetRelease((current) => history.versions.some(({ id }) => id === current)
          ? current : history.versions[0]?.id || "",
        );
      } catch (cause) {
        if (!signal.aborted) setContextError(asError(cause));
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    })();
    return () => controller.abort();
  }, [currentAnalysis, materialEndpoint]);

  const resultShown = graphResult || documentsResult;
  useEffect(() => {
    if (graphPreview || documentImport || resultShown) output.current?.focus();
  }, [graphPreview, documentImport, resultShown]);

  function clearSelection() {
    setFileList([]);
    setGraphFiles(undefined);
    setGraphPreview(undefined);
    setDocumentImport(undefined);
    setError("");
    if (fileInput.current) fileInput.current.value = "";
  }

  function chooseFormat(value: Format) {
    if (value === format) return;
    clearSelection();
    setFormat(value);
  }

  function selectFiles(files: File[]) {
    clearSelection();
    if (!files.length) return;
    const limit = format === "graphs" ? maxGraphFiles : maxDocumentFiles;
    if (files.length > limit) {
      setError(`每批最多选择 ${limit} 份文件，请拆分批次。`);
      return;
    }
    const extension = format === "graphs" ? /\.json$/i : /\.(md|markdown)$/i;
    const invalid = files.find((file) => !extension.test(file.name) || !file.size);
    if (invalid) {
      setError(`请检查 ${invalid.name} 的文件类型和内容。`);
      return;
    }
    if (format === "materials" && new Set(files.map((file) => file.name.normalize("NFC").toLowerCase())).size !== files.length) {
      setError("所选补充资料包含同名文件，请保留每个模块的一份文件。");
      return;
    }
    setFileList(files);
    if (format === "graphs") void run("正在读取图谱文件…", false, async (signal) => {
      const input = await readGraphFiles(files);
      signal.throwIfAborted();
      const actual = versions.find(({ id }) => id.toLowerCase() === input.release);
      if (!actual) throw new Error("文件使用的保存版本无法在当前项目读取，请核对项目和版本。");
      setTargetRelease(actual.id);
      setGraphFiles(input);
    });
  }

  async function run(label: string, write: boolean, operation: (signal: AbortSignal) => Promise<void>) {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setError("");
    setBusy(label);
    setCommitting(write);
    try {
      await operation(controller.signal);
    } catch (cause) {
      if (!controller.signal.aborted) setError(asError(cause));
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) {
        setBusy("");
        setCommitting(false);
      }
    }
  }

  function previewGraphImport() {
    if (!graphFiles) return;
    const { graphs, release } = graphFiles;
    void run("正在校验图谱文件…", false, async (signal) => {
      setGraphPreview(undefined);
      if (!targetRelease) throw new Error("请选择要导入的保存版本。");
      if (targetRelease.toLowerCase() !== release) {
        const fileVersion = versions.find(({ id }) => id.toLowerCase() === release)?.version;
        throw new Error(fileVersion ? `文件绑定到 ${fileVersion}，请选择该保存版本。` : "请选择文件所用的保存版本。");
      }
      const data = await api<GraphImportPreview>(`${importEndpoint}/import/preview`, {
        ...mutation("POST", { release_id: targetRelease, graphs }),
        signal,
      });
      if (!signal.aborted) setGraphPreview({ data, graphs });
    });
  }

  function applyGraphs() {
    if (!graphPreview) return;
    const { data, graphs } = graphPreview;
    void run("正在保存图谱…", true, async (signal) => {
      let saved: GraphImportResult;
      try {
        saved = await api<GraphImportResult>(`${importEndpoint}/import/confirm`, {
          ...mutation("POST", { release_id: data.release_id, graphs, batch_digest: data.batch_digest }),
          signal,
        });
      } catch (cause) {
        if (cause instanceof ApiError && cause.status === 412) setGraphPreview(undefined);
        throw cause;
      }
      if (!signal.aborted) {
        setGraphResult(saved);
        onImported(saved);
      }
    });
  }

  function previewDocuments() {
    void run("正在读取当前资料…", false, async (signal) => {
      setDocumentImport(undefined);
      const workspace = await api<WorkspaceState>(`${materialEndpoint}/open`, {
        ...mutation("POST", currentAnalysis ? { analysis_set_id: currentAnalysis } : {}),
        signal,
      });
      if (!workspace.editable) throw new Error("当前资料无法编辑。");
      const artifactIds = await uploadMaterialFiles(project, fileList, signal, setBusy);
      const dateName = `${packageName} ${new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" })}`;
      setBusy("正在解析补充资料…");
      const preview = await api<DocumentPreview>(`${materialEndpoint}/prepare`, {
        ...mutation("POST", {
          analysis_set_id: workspace.analysis_set_id,
          kind: "documents",
          name: dateName,
          artifact_ids: artifactIds,
        }, workspace.selection_version),
        signal,
      });
      if (!signal.aborted) setDocumentImport({
        workspace,
        preview,
        filenames: fileList.map((file) => file.name),
        activate: mutation("POST", {
          analysis_set_id: workspace.analysis_set_id,
          revision_ids: [preview.revision_id],
          auto_migrate: false,
          prepared: !preview.unchanged,
          ...(supplementOnly && { defer_graph_update: true }),
        }, preview.selection_version),
      });
    });
  }

  function applyDocuments() {
    if (!documentImport) return;
    let next = documentImport;
    void run("正在启用补充资料…", true, async (signal) => {
      const { workspace, preview, activate } = next;
      const activation = next.activation ?? (
        preview.unchanged ? { ...workspace, selection_version: preview.selection_version }
          : await api<WorkspaceState>(`${materialEndpoint}/activate`, { ...activate, signal })
      );
      signal.throwIfAborted();
      if (initialMode === "materials" && !diagnostic) {
        onMaterialsImported?.(activation);
        onImported();
        onSupplementLinked?.();
        onClose();
        return;
      }
      const checkpoint = next.checkpoint ?? mutation("POST", {
        analysis_set_id: activation.analysis_set_id,
        expected_selection_version: activation.selection_version,
        name: packageName,
      });
      next = { ...next, activation, checkpoint };
      setDocumentImport(next);
      setBusy("正在保存资料版本…");
      let snapshot: Snapshot;
      try {
        if (next.snapshot) {
          snapshot = next.snapshot;
        } else {
          const saved = await api<{ release_id: string; release_no: string }>(
            `/api/v5/projects/${encodeURIComponent(project)}/versions/workspace`, { ...checkpoint, signal },
          );
          snapshot = { id: saved.release_id, release_no: saved.release_no };
        }
      } catch (cause) {
        if (cause instanceof ApiError && cause.code === "VKS_VERSION_CONFLICT") {
          const query = new URLSearchParams({ analysis_set_id: activation.analysis_set_id, include_versions: "false" });
          const current = await api<MaterialLibrary>(`${materialEndpoint}?${query}`, { signal });
          if (current.packages.some(({ id, active_revision_id }) => id === preview.package_id && active_revision_id === preview.revision_id)) {
            setDocumentImport({ ...next, activation: current, checkpoint: undefined });
            throw new Error("当前资料组合已更新，补充资料仍然处于启用状态。可继续保存并关联。");
          }
          setDocumentImport(undefined);
          onMaterialsImported?.(current);
          throw new Error("补充资料的启用版本已改变，请在资料管理检查后重新导入。");
        }
        throw cause;
      }
      signal.throwIfAborted();
      next = { ...next, snapshot };
      setDocumentImport(next);
      setBusy("正在定位并关联图谱缺口…");
      const linked = await api<SupplementResult>(`${importEndpoint}/supplements`, {
        ...mutation("POST", { source_release_id: snapshot.id, filenames: next.filenames, material_package_id: preview.package_id }),
        signal,
      });
      if (!signal.aborted) {
        setDocumentsResult(linked);
        onMaterialsImported?.(activation);
        onImported();
        if (linked.linked_gaps > 0) onSupplementLinked?.(linked.source_release_id);
      }
    });
  }

  const supplementOnly = initialMode === "materials" && !diagnostic;
  const headersReady = !loading && !contextError && canEdit;
  const mayLeave = !committing || !!resultShown;
  const selectionLocked = !!busy || !!resultShown || !!documentImport?.activation;
  const changedCount = graphPreview?.data.graphs.filter((graph) => graph.changed).length || 0;
  function close() {
    if (documentImport?.activation && !documentsResult) onMaterialsImported?.(documentImport.activation);
    onClose();
  }
  return (
    <dialog className="business-graph-import" ref={dialog} aria-labelledby={title}
      onCancel={(event) => { event.preventDefault(); if (mayLeave) close(); }}
      onKeyDown={(event) => { if (event.key === "Escape") event.stopPropagation(); }}>
      <header className="business-graph-import-header">
        <h2 id={title}>{supplementOnly ? "导入补充资料" : "导入图谱"}</h2>
        <button type="button" className="icon" aria-label={supplementOnly ? "关闭导入补充资料" : "关闭导入图谱"} onClick={close} disabled={!mayLeave}>
          <X size={19} aria-hidden="true" />
        </button>
      </header>
      <div className="business-graph-import-body" aria-busy={!!busy}>
        {diagnostic && <div className="business-graph-import-modes" role="group" aria-label="导入类型">
          <button type="button" aria-pressed={format === "graphs"} disabled={selectionLocked} onClick={() => chooseFormat("graphs")}>
            <FileJson size={19} aria-hidden="true" />
            <span><b>图谱文件</b><small>JSON</small></span>
          </button>
          <button type="button" aria-pressed={format === "materials"} disabled={selectionLocked} onClick={() => chooseFormat("materials")}>
            <FileText size={19} aria-hidden="true" />
            <span><b>缺口补充资料</b><small>Markdown</small></span>
          </button>
        </div>}
        <p className="business-graph-import-note">{format === "graphs"
          ? "将已有图谱导入它对应的保存版本。预览会校验菜单、依据章节和图谱之间的关联。"
          : "选择 Markdown 补充资料。启用后会自动分析，可在「关联管理 → 图谱管理 → 资料缺口」查看结果。"
        }</p>
        {loading && <p role="status">正在读取可用的保存版本…</p>}
        {contextError && <p role="alert" className="error">{contextError}</p>}
        {!loading && !contextError && !canEdit && <p role="status">需要项目编辑权限才能导入。</p>}
        {format === "graphs" && headersReady && (
          <label className="business-graph-import-version">
            目标保存版本
            <select disabled={selectionLocked || !versions.length} value={targetRelease}
              onChange={(event) => {
                setTargetRelease(event.target.value);
                setGraphPreview(undefined);
                setError("");
              }}>
              {!versions.length && <option value="">暂无可用的保存版本</option>}
              {versions.map(({ id, name, version }) => (
                <option key={id} value={id}>{name && name !== version ? `${version} · ${name}` : version}</option>
              ))}
            </select>
          </label>
        )}
        {headersReady && !resultShown && !documentImport?.activation && (
          <label className="business-graph-import-picker">
            <UploadCloud size={23} aria-hidden="true" />
            <span>
              <b>{fileList.length ? `已选择 ${fileList.length} 份文件` : "选择导入文件"}</b>
              <small>{format === "graphs" ? ".json · 支持多选" : ".md、.markdown · 支持多选"}</small>
            </span>
            <input ref={fileInput} type="file" multiple disabled={selectionLocked}
              aria-label={format === "graphs" ? "选择图谱 JSON 文件" : "选择 Markdown 补充资料"}
              accept={format === "graphs" ? ".json,application/json" : ".md,.markdown,text/markdown"}
              onChange={(event) => selectFiles(Array.from(event.target.files || []))}
            />
          </label>
        )}
        {!!fileList.length && !resultShown && (
          <details className="business-graph-import-file-list">
            <summary>查看已选文件</summary>
            <ul>{fileList.map((file, index) => <li key={index}>{file.name}</li>)}</ul>
          </details>
        )}
        {error && <p className="error" role="alert">{error}</p>}
        {busy && <p role="status" className="business-graph-import-note">{busy}</p>}
        <div ref={output} tabIndex={-1} className="business-graph-import-results">
          {graphPreview && !graphResult && (
            <section aria-labelledby={`${title}-graph-preview`}>
              <h3 id={`${title}-graph-preview`}>导入预览</h3>
              <p>{graphPreview.data.release_no} · {graphPreview.data.graphs.length} 张图谱{changedCount ? ` · ${changedCount} 张有变更` : "均已存在且内容一致"}</p>
              <ul className="business-graph-import-preview-rows">
                {graphPreview.data.graphs.map((graph) => (
                  <li key={graph.graph_key}>
                    <div><b>{graph.title}</b><small>{graph.scenario_count} 个场景 · {graph.gap_count} 处待补</small></div>
                    <span data-action={graph.changed ? graph.existing ? "replace" : "add" : "same"}>
                      {graph.changed ? graph.existing ? "替换" : "新增" : "一致"}
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {documentImport && !documentsResult && (
            <section aria-labelledby={`${title}-documents-preview`}>
              <h3 id={`${title}-documents-preview`}>资料预览</h3>
              <p>{documentImport.preview.documents} 篇文档 · {documentImport.preview.sections} 个章节
                {documentImport.snapshot ? ` · 已保存 ${documentImport.snapshot.release_no}`
                  : documentImport.activation ? " · 已启用资料" : documentImport.preview.unchanged ? " · 内容已存在" : ""}
              </p>
              {documentImport.preview.warnings?.map((warning, index) => <p key={index} role="note">{warning}</p>)}
            </section>
          )}
          {graphResult && <section aria-label="图谱导入结果">
            <h3><CheckCircle2 size={18} aria-hidden="true" /> 导入完成</h3>
            <p>已在 {graphResult.release_no} 保存 {graphResult.saved_count} 张图谱。</p>
          </section>}
          {documentsResult && <section aria-label="补充资料导入结果">
            <h3><CheckCircle2 size={18} aria-hidden="true" /> 补充资料已保存</h3>
            <p>{documentsResult.source_release_no} · 已关联 {documentsResult.linked_files} 份文件、{documentsResult.linked_gaps} 处缺口。</p>
            {!!documentsResult.unmatched.length && <details className="business-graph-import-file-list">
              <summary>{documentsResult.unmatched.length} 份文件未关联</summary>
              <ul>{documentsResult.unmatched.map((row, index) => <li key={index}><b>{row.filename}</b> · {row.reason}</li>)}</ul>
            </details>}
          </section>}
        </div>
      </div>
      <footer className="business-graph-import-footer">
        {format === "materials" && onOpenMaterials && !resultShown && (
          <button type="button" disabled={selectionLocked} onClick={onOpenMaterials}>打开资料管理</button>
        )}
        {resultShown ? <button type="button" className="primary" onClick={onClose}>完成</button> : (
          <>
            {!documentImport?.activation && <button type="button"
              className={graphPreview || documentImport ? undefined : "primary"}
              disabled={!headersReady || !!busy || (format === "graphs" ? !graphFiles || !targetRelease : !fileList.length)}
              onClick={format === "graphs" ? previewGraphImport : previewDocuments}>
              {format === "materials" ? "解析并预览" : "校验并预览"}
            </button>}
            {format === "graphs" && !!changedCount && <button type="button" className="primary" disabled={!!busy} onClick={applyGraphs}>
              确认导入
            </button>}
            {format === "materials" && documentImport && <button type="button" className="primary" disabled={!!busy}
              onClick={applyDocuments}>{supplementOnly ? "导入并分析" : documentImport.activation ? "继续导入" : "导入并关联"}</button>}
          </>
        )}
      </footer>
    </dialog>
  );
}
