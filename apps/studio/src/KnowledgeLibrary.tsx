import { useEffect, useMemo, useRef, useState } from "react";
import { ApiError, api, date, mutation } from "../../web/src/api";
import { BatchPropertyEdit } from "./BatchPropertyEdit";
import type { BatchPropertyRequest } from "./BatchPropertyEdit";
import { DocumentProperties } from "./DocumentProperties";
import { PropertyFilters, selectableFields, validFilter } from "./PropertyFilters";
import { PropertySettings } from "./PropertySettings";
import { definitionFor, knowledgePath, labelFor, labelValue, readSchema, scopeParams } from "./knowledgePropertiesModel";
import type { Filter } from "./PropertyFilters";
import type { KnowledgeScope, PropertySchema, PropertyValue, Target } from "./knowledgePropertiesModel";
import "./knowledge-library.css";

type ViewScope = { mode: "dynamic" } | { mode: "frozen"; release_id: string };
type Definition = {
  version: 1;
  scope: ViewScope;
  object_kind: "document" | "section";
  query: string;
  filter: Filter;
  columns: string[];
  sort: { field: string; direction: "asc" | "desc" }[];
  group_by: string | null;
  layout: "table" | "list";
};
type SavedView = {
  view_id: string; row_version: number; name: string; editable: boolean; compatible?: boolean;
  incompatibility?: string; visibility: "private" | "project"; definition: Definition;
};
type LibraryItem = Target & { title: string; path: string; document_title: string; values: Record<string, PropertyValue | null> };
type Page = {
  scope: KnowledgeScope & { selection_version?: number };
  total: number;
  items: LibraryItem[];
  next_cursor: string | null;
  schema: PropertySchema;
  definition: Definition;
};
type ViewPage = { items: SavedView[]; next_cursor: string | null };
type ReleaseItem = { id: string; release_no: string; storage_format?: "state_root" | "legacy_manifest" };
type Applied = { definition: Definition; view?: SavedView };
type DialogMode = "create" | "update" | "copy" | "rename" | "archive" | "settings" | "snapshot" | "batch";
const initial = (properties = true): Definition => ({
  version: 1, scope: { mode: "dynamic" }, object_kind: "document", query: "", filter: { and: [] },
  columns: ["title", ...properties ? ["property:prop_module", "property:prop_document_type"] : [], "references.content_status", "updated_at"],
  sort: [{ field: "title", direction: "asc" }], group_by: null, layout: "table",
});
const sameTarget = (a: Target, b: Target) => a.document_revision_id === b.document_revision_id
  && a.section_revision_id === b.section_revision_id;
const targetKey = (item: Target) => item.section_revision_id ?? item.document_revision_id;

export function KnowledgeLibrary({
  projectId, scope, editable, selectionVersion, onOpen, onSaved,
}: {
  projectId: string; scope: KnowledgeScope; editable: boolean; selectionVersion?: number;
  onOpen: (target: Target, scope: KnowledgeScope, versioned?: boolean) => void; onSaved: () => void;
}) {
  const { analysis_set_id, release_id } = scope;
  const exact = useMemo<KnowledgeScope>(() => analysis_set_id !== undefined
    ? { analysis_set_id } : { release_id: release_id! }, [analysis_set_id, release_id]);
  const [schema, setSchema] = useState<PropertySchema>();
  const [definition, setDefinition] = useState<Definition>(() => initial());
  const [applied, setApplied] = useState<Applied>();
  const [active, setActive] = useState<SavedView>();
  const [views, setViews] = useState<ViewPage>();
  const [rows, setRows] = useState<Page>();
  const [paging, setPaging] = useState<{ cursor: string; selectionVersion?: number }>();
  const [selected, setSelected] = useState<LibraryItem>();
  const [chosen, setChosen] = useState<LibraryItem[]>([]);
  const [batch, setBatch] = useState<BatchPropertyRequest>();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const [viewFailure, setViewFailure] = useState("");
  const [loadingMoreViews, setLoadingMoreViews] = useState(false);
  const [viewVersion, setViewVersion] = useState(0);
  const [schemaAttempt, setSchemaAttempt] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [mode, setMode] = useState<DialogMode>();
  const [snapshot, setSnapshot] = useState<{ release: ReleaseItem; view: SavedView }>();
  const dialog = useRef<HTMLDialogElement>(null);
  const moreViewsRequest = useRef<AbortController | null>(null);
  const prefix = knowledgePath(projectId);
  const cursor = paging?.selectionVersion === selectionVersion ? paging?.cursor : undefined;

  useEffect(() => {
    const controller = new AbortController();
    setActive(undefined);
    setApplied(undefined);
    setSelected(undefined);
    setChosen([]);
    setBatch(undefined);
    setMode(undefined);
    setSchema(undefined);
    setRows(undefined);
    setPaging(undefined);
    setFailure("");
    readSchema(projectId, exact, controller.signal).then((next) => {
      if (controller.signal.aborted) return;
      const fresh = initial(next.available);
      setSchema(next);
      setDefinition(fresh);
      setApplied({ definition: fresh });
    }).catch((error: Error) => {
      if (!controller.signal.aborted) setFailure(error.message);
    });
    return () => controller.abort();
  }, [exact, projectId, schemaAttempt]);

  useEffect(() => {
    const controller = new AbortController();
    setViews(undefined);
    setViewFailure("");
    setLoadingMoreViews(false);
    api<ViewPage>(`${prefix}/views?${scopeParams(exact)}`, { signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) setViews(result);
    }).catch((error: Error) => {
      if (!controller.signal.aborted) setViewFailure(error.message);
    });
    return () => {
      controller.abort();
      moreViewsRequest.current?.abort();
      moreViewsRequest.current = null;
    };
  }, [exact, prefix, viewVersion]);

  useEffect(() => {
    if (!applied) return;
    const controller = new AbortController();
    const url = applied.view ? `${prefix}/views/${encodeURIComponent(applied.view.view_id)}/query` : `${prefix}/query`;
    const viewScope = applied.view?.definition.scope;
    const requested = applied.view && applied.view === snapshot?.view
      ? { release_id: snapshot.release.id }
      : applied.view && !applied.view.editable && viewScope?.mode === "frozen"
        ? { release_id: viewScope.release_id } : exact;
    const body = applied.view ? { ...requested, view_row_version: applied.view.row_version, cursor }
      : { ...exact, definition: applied.definition, cursor };
    setBusy(true);
    setFailure("");
    api<Page>(url, { method: "POST", body: JSON.stringify(body), signal: controller.signal }).then((page) => {
      if (controller.signal.aborted) return;
      if (!page.scope || !page.schema || !Array.isArray(page.items)) throw new Error("服务未返回完整的资料列表。");
      setRows((prior) => cursor && prior ? { ...page, items: [...prior.items, ...page.items] } : page);
      if (!cursor) setSelected((prior) => prior ? page.items.find((row) => row.document_id === prior.document_id
        && row.section_revision_id === prior.section_revision_id) : undefined);
    }).catch((error: ApiError) => {
      if (controller.signal.aborted) return;
      if (!cursor || error.status < 500) {
        setRows(undefined);
        setSelected(undefined);
      }
      if (error.code === "VKS_CURSOR_STALE" && cursor) setPaging(undefined);
      else setFailure(error.message);
    }).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [applied, cursor, exact, prefix, refresh, selectionVersion, snapshot]);

  useEffect(() => setChosen([]), [rows?.scope.selection_version]);

  useEffect(() => {
    const element = dialog.current;
    if (mode && element && !element.open) element.showModal();
    if (!mode && element?.open) element.close();
  }, [mode]);

  function apply(next: Definition, view?: SavedView) {
    setPaging(undefined);
    setRows(undefined);
    setSelected(undefined);
    setChosen([]);
    setApplied({ definition: next, view });
    setDefinition(next);
  }
  function choose(view?: SavedView) {
    setActive(view);
    apply(view?.definition ?? initial(schema?.available), view);
  }
  async function moreViews() {
    if (!views?.next_cursor || moreViewsRequest.current) return;
    const controller = new AbortController();
    moreViewsRequest.current = controller;
    setLoadingMoreViews(true);
    setViewFailure("");
    const params = scopeParams(exact);
    params.set("cursor", views.next_cursor);
    try {
      const additional = await api<ViewPage>(`${prefix}/views?${params}`, { signal: controller.signal });
      if (!controller.signal.aborted) setViews((current) => current && { ...additional, items: [...current.items, ...additional.items] });
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.code === "VKS_CURSOR_STALE") setViewVersion((value) => value + 1);
      else setViewFailure((error as Error).message);
    } finally {
      if (moreViewsRequest.current === controller) {
        moreViewsRequest.current = null;
        setLoadingMoreViews(false);
      }
    }
  }
  function savedDocument() {
    setPaging(undefined);
    setRefresh((count) => count + 1);
    onSaved();
  }
  function toggleBatch(row: LibraryItem) {
    setChosen((items) => items.some((item) => sameTarget(item, row))
      ? items.filter((item) => !sameTarget(item, row))
      : [...items, row]);
  }
  function closeBatch() {
    setMode(undefined);
    setChosen([]);
    savedDocument();
  }
  const displaySchema = rows?.schema ?? schema;
  const editedView = !!active && JSON.stringify(active.definition) !== JSON.stringify(definition);
  const editableView = editable && !!active?.editable;
  const scopeLabel = rows?.scope.release_id ? "保存版" : "工作草稿";
  const batchWritable = editable && !!rows?.scope.analysis_set_id && !!rows.scope.selection_version;

  return <div className="knowledge-library">
    <nav aria-label="保存视图" className="knowledge-view-list">
      <h2>保存视图</h2>
      <button type="button" aria-pressed={!active} disabled={!schema} onClick={() => choose()}>全部资料</button>
      {views?.items.map((view) => <button type="button" key={`${view.view_id}:${view.row_version}`} aria-pressed={
        active?.view_id === view.view_id && active.row_version === view.row_version
      } title={view.incompatibility} disabled={!schema} onClick={() => choose(view)}>
        <span>{view.name}</span><small>{view.compatible === false ? "条件不可用" : view.definition.scope.mode === "frozen" ? "固定版" : "动态"}</small>
      </button>)}
      {views?.next_cursor && <button type="button" disabled={loadingMoreViews} onClick={() => void moreViews()}>更多视图</button>}
      {viewFailure && <p role="alert" className="knowledge-error">{viewFailure} <button type="button" onClick={() => setViewVersion((v) => v + 1)}>重试视图</button></p>}
      {editable && displaySchema && <button type="button" onClick={() => setMode("settings")}>属性设置</button>}
    </nav>
    <section className="knowledge-library-main" aria-label="资料库查询">
      <header className="knowledge-library-heading">
        <div><h2>{active?.name ?? "资料库"}</h2>
          <p>{rows ? `${scopeLabel} · ${rows.total} 项结果` : release_id ? "保存版" : "工作草稿"}{editedView && " · 未保存的筛选"}</p>
        </div>
        {editable && displaySchema && <div className="knowledge-actions">
          <button type="button" onClick={() => setMode("create")} disabled={!validFilter(definition.filter)}>保存为新视图</button>
          {editableView && editedView && <button type="button" onClick={() => setMode("update")}>更新当前视图</button>}
          {active && <details className="knowledge-view-menu"><summary>视图管理</summary><div>
            <button type="button" onClick={() => setMode("copy")}>复制</button>
            {exact.analysis_set_id && active.definition.scope.mode === "dynamic" && <button type="button"
              onClick={() => { setSnapshot(undefined); setMode("snapshot"); }}>将视图保存到新快照</button>}
            {editableView && <>
              <button type="button" onClick={() => setMode("rename")}>重命名</button>
              <button type="button" onClick={() => setMode("archive")}>归档</button>
            </>}
          </div></details>}
        </div>}
      </header>
      {displaySchema && <form className="knowledge-library-filters" onSubmit={(event) => {
        event.preventDefault();
        const view = editedView ? undefined : active;
        if (!busy || definition !== applied?.definition || view !== applied?.view || cursor) apply(definition, view);
      }}>
        <div className="knowledge-actions">
          <input aria-label="搜索资料" placeholder="搜索标题、文件或别名" value={definition.query} maxLength={160}
            onChange={(e) => setDefinition({ ...definition, query: e.target.value })} />
          <select aria-label="资料范围" value={definition.object_kind}
            onChange={(e) => setDefinition({ ...definition, object_kind: e.target.value as Definition["object_kind"] })}>
            <option value="document">文档</option><option value="section">章节</option>
          </select>
          <button type="submit" className="knowledge-primary" disabled={!validFilter(definition.filter)}>应用筛选</button>
          <button type="button" onClick={() => {
            const reset = initial(displaySchema.available);
            apply({ ...reset, scope: definition.scope, object_kind: definition.object_kind });
          }}>清除筛选</button>
        </div>
        <details>
          <summary>条件、排序与显示列</summary>
          <PropertyFilters schema={displaySchema} filter={definition.filter}
            onChange={(filter) => setDefinition({ ...definition, filter })} />
          <div className="knowledge-config">
            <label>排序<select value={definition.sort[0]?.field ?? "title"} onChange={(e) => setDefinition({
              ...definition, sort: [{ field: e.target.value, direction: definition.sort[0]?.direction ?? "asc" }],
            })}>
              {selectableFields(displaySchema).map((key) => <option key={key} value={key}>{labelFor(displaySchema, key)}</option>)}
            </select></label>
            <label>方向<select value={definition.sort[0]?.direction ?? "asc"} onChange={(e) => setDefinition({
              ...definition, sort: [{ field: definition.sort[0]?.field ?? "title", direction: e.target.value as "asc" | "desc" }],
            })}><option value="asc">升序</option><option value="desc">降序</option></select></label>
            <label>布局<select value={definition.layout} onChange={(e) => setDefinition({
              ...definition, layout: e.target.value as Definition["layout"],
            })}><option value="table">表格</option><option value="list">列表</option></select></label>
            <label>分组<select value={definition.group_by ?? ""} onChange={(e) => setDefinition({ ...definition, group_by: e.target.value || null })}>
              <option value="">不分组</option>
              {selectableFields(displaySchema).map((key) => <option key={key} value={key}>{labelFor(displaySchema, key)}</option>)}
            </select></label>
          </div>
          <fieldset className="knowledge-columns"><legend>显示列</legend>
            {[...new Set([...definition.columns, ...selectableFields(displaySchema)])].filter((key) => key !== "title")
              .map((key) => <label key={key}>
                <input type="checkbox" checked={definition.columns.includes(key)}
                  onChange={(e) => setDefinition({ ...definition,
                    columns: e.target.checked ? [...definition.columns, key] : definition.columns.filter((item) => item !== key),
                  })} disabled={definition.columns.length >= 16 && !definition.columns.includes(key)} />
                {labelFor(displaySchema, key)}
              </label>)}
          </fieldset>
        </details>
      </form>}
      {batchWritable && !!chosen.length && <div className="knowledge-actions" aria-label="批量选择">
        <span>已选 {chosen.length} 项</span>
        <button type="button" disabled={busy} className="knowledge-primary" onClick={() => {
          if (!displaySchema || !rows?.scope.analysis_set_id || !rows.scope.selection_version) return;
          setBatch({ analysisSetId: rows.scope.analysis_set_id, selectionVersion: rows.scope.selection_version,
            targets: chosen, schema: displaySchema });
          setMode("batch");
        }}>批量编辑属性</button>
        <button type="button" onClick={() => setChosen([])}>清除选择</button>
      </div>}
      {snapshot && <div className="knowledge-actions">
        <span role="status">已保存「{snapshot.view.name}」。</span>
        <button type="button" onClick={() => choose(snapshot.view)}>查看保存的视图</button>
      </div>}
      {failure && <p role="alert" className="knowledge-error">{failure} <button type="button" onClick={() => {
        if (schema) setRefresh((v) => v + 1);
        else setSchemaAttempt((v) => v + 1);
      }}>重试</button></p>}
      {(busy || (!schema && !failure)) && <p role="status" className="knowledge-status">正在读取资料…</p>}
      {rows && displaySchema && <Results page={rows} schema={displaySchema} selected={selected} onChoose={setSelected}
        chosen={chosen} onToggle={batchWritable ? toggleBatch : undefined} />}
      {rows?.next_cursor && <button type="button" disabled={busy} onClick={() => {
        if (cursor === rows.next_cursor) setRefresh((v) => v + 1);
        else if (rows.next_cursor) setPaging({ cursor: rows.next_cursor, selectionVersion });
      }}>加载更多资料</button>}
    </section>
    {selected && rows && <aside className="knowledge-library-context" aria-label="所选资料">
      <header>
        <h2>{selected.title}</h2><p>{selected.path}</p>
        <button type="button" className="knowledge-primary" onClick={() => onOpen(selected, rows.scope, snapshot?.release.storage_format === "state_root" && rows.scope.release_id === snapshot.release.id)}>打开原文</button>
      </header>
      <DocumentProperties projectId={projectId} scope={rows.scope} editable={editable && !rows.scope.release_id}
        selectionVersion={selectionVersion} documentId={selected.document_id} documentRevisionId={selected.document_revision_id}
        sectionRevisionId={selected.section_revision_id} onSaved={savedDocument} />
    </aside>}
    <dialog ref={dialog} className="knowledge-dialog" onClose={() => setMode(undefined)} aria-label={mode === "settings" ? "属性设置" : mode === "snapshot" ? "保存快照" : mode === "batch" ? "批量编辑属性" : "保存视图"}>
      {mode && <>
        <div className="knowledge-dialog-heading"><h2>{mode === "settings" ? "属性设置" : mode === "archive" ? "归档视图" : mode === "snapshot" ? "保存快照" : mode === "batch" ? "批量编辑属性" : "保存视图"}</h2>
          <button type="button" aria-label="关闭对话框" onClick={() => setMode(undefined)}>关闭</button>
        </div>
        {mode === "batch" ? batch && <BatchPropertyEdit projectId={projectId} request={batch}
          onApplied={() => { setChosen([]); savedDocument(); }} onRefresh={closeBatch} />
          : mode === "settings" ? displaySchema && <PropertySettings projectId={projectId} schema={schema ?? displaySchema} onSaved={(next) => {
          setSchema(next);
          setMode(undefined);
          setViewVersion((v) => v + 1);
          setPaging(undefined);
          setRefresh((v) => v + 1);
        }} /> : mode === "snapshot" ? active && exact.analysis_set_id && <SnapshotEditor
          projectId={projectId} analysisSetId={exact.analysis_set_id} selectionVersion={selectionVersion}
          view={active} onSaved={(release) => {
            setMode(undefined);
            const scope = active.definition.scope;
            setSnapshot({
              release,
              view: {
                ...active,
                editable: false,
                definition: {
                  ...active.definition,
                  scope: scope.mode === "dynamic" ? { mode: "frozen", release_id: release.id } : scope,
                },
              },
            });
            onSaved();
          }} />
          : <ViewEditor mode={mode} active={active} definition={definition} projectId={projectId} scope={exact}
          onSaved={(view) => {
            setMode(undefined);
            setViewVersion((v) => v + 1);
            choose(view);
          }} />}
      </>}
    </dialog>
  </div>;
}

function Results({ page, schema, selected, onChoose, chosen, onToggle }: {
  page: Page; schema: PropertySchema; selected?: LibraryItem; onChoose: (item: LibraryItem) => void;
  chosen: LibraryItem[]; onToggle?: (item: LibraryItem) => void;
}) {
  const chosenKeys = new Set(chosen.map(targetKey));
  const chosenDocs = new Set(chosen.map((row) => row.document_id));
  const columns = page.definition.columns.filter((key) => key !== "title");
  const grouping = page.definition.group_by;
  if (!page.items.length) return <p className="knowledge-status">没有符合当前条件的资料。</p>;
  const groups = new Map<string, LibraryItem[]>();
  for (const row of page.items) {
    const name = grouping ? labelValue(row.values[grouping], definitionFor(schema, grouping)) : "";
    const group = groups.get(name);
    if (group) group.push(row);
    else groups.set(name, [row]);
  }
  const selectionInput = (row: LibraryItem) => onToggle && <input type="checkbox"
    aria-label={`选择 ${row.title} 用于批量编辑`}
    checked={chosenKeys.has(targetKey(row))}
    disabled={!chosenKeys.has(targetKey(row)) && (chosen.length >= 100 || chosenDocs.size >= 20 && !chosenDocs.has(row.document_id))}
    onChange={() => onToggle(row)} />;
  const resultButton = (row: LibraryItem) => <button type="button" aria-pressed={!!selected && sameTarget(selected, row)} onClick={() => onChoose(row)}>
    {row.title}<small>{row.section_revision_id ? `${row.document_title} · ` : ""}{row.path}</small>
  </button>;
  const display = (row: LibraryItem, key: string) => key.endsWith("updated_at") && typeof row.values[key] === "string"
    ? date(row.values[key]) : labelValue(row.values[key], definitionFor(schema, key));
  return <div className="knowledge-results">
    {Array.from(groups).map(([name, items]) => <section key={name}>
      {grouping && <h3>{name}</h3>}
      {page.definition.layout === "list" ? <ul className="knowledge-result-list" aria-label={grouping ? `${name}的资料` : "结果列表"}>
        {items.map((row) => <li key={targetKey(row)}>
          <div className="knowledge-actions">{selectionInput(row)}{resultButton(row)}</div>
          {columns.length > 0 && <dl>{columns.map((key) => <div key={key}>
            <dt>{labelFor(schema, key)}</dt><dd>{display(row, key)}</dd>
          </div>)}</dl>}
        </li>)}
      </ul> : <div className="knowledge-table-scroll" role="region" aria-label={grouping ? `${name}的资料` : "结果列表"} tabIndex={0}>
        <table>
          <thead><tr>{onToggle && <th scope="col" className="knowledge-select-column">选择</th>}<th scope="col">标题</th>{columns.map((key) => <th scope="col" key={key}>{labelFor(schema, key)}</th>)}</tr></thead>
          <tbody>{items.map((row) => <tr key={targetKey(row)}>
            {onToggle && <td className="knowledge-select-column">{selectionInput(row)}</td>}
            <th scope="row">{resultButton(row)}</th>
            {columns.map((key) => <td key={key}>{display(row, key)}</td>)}
          </tr>)}</tbody>
        </table>
      </div>}
    </section>)}
  </div>;
}

function SnapshotEditor({ projectId, analysisSetId, selectionVersion, view, onSaved }: {
  projectId: string; analysisSetId: string; selectionVersion?: number; view: SavedView;
  onSaved: (release: ReleaseItem) => void;
}) {
  const [name, setName] = useState(`${view.name} · 保存版`);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save() {
    if (!name.trim() || busy) return;
    setBusy(true);
    setError("");
    try {
      const release = await api<{ release_id: string; release_no: string; storage_format: ReleaseItem["storage_format"] }>(
        `/api/v5/projects/${encodeURIComponent(projectId)}/versions/workspace`,
        mutation("POST", {
          name: name.trim(), analysis_set_id: analysisSetId, expected_selection_version: selectionVersion,
          saved_views: [{ view_id: view.view_id, row_version: view.row_version }],
        }),
      );
      onSaved({ id: release.release_id, release_no: release.release_no, storage_format: release.storage_format });
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return <form className="knowledge-view-editor" onSubmit={(event) => { event.preventDefault(); void save(); }}>
    <label>保存版名称<input autoFocus required maxLength={160} value={name}
      onChange={(event) => setName(event.target.value)} /></label>
    <p>冻结「{view.name}」的已保存条件及当前资料。</p>
    {error && <p role="alert" className="knowledge-error">{error}</p>}
    <button className="knowledge-primary" type="submit" disabled={!name.trim() || busy}>
      {busy ? "正在保存…" : "创建保存版"}
    </button>
  </form>;
}

function ViewEditor({ active, definition, mode, projectId, scope, onSaved }: {
  active?: SavedView; definition: Definition; mode: Exclude<DialogMode, "settings" | "snapshot">; projectId: string;
  scope: KnowledgeScope; onSaved: (view?: SavedView) => void;
}) {
  const current = mode === "rename" || mode === "copy" ? active?.definition ?? definition : definition;
  const [name, setName] = useState(mode === "copy" ? active ? `${active.name}（副本）` : "" : mode === "create" ? "" : active?.name ?? "");
  const [visibility, setVisibility] = useState(mode === "create" || mode === "copy" ? "private" : active?.visibility ?? "private");
  const [frozen, setFrozen] = useState(current.scope.mode === "frozen");
  const [release, setRelease] = useState(current.scope.mode === "frozen" ? current.scope.release_id : scope.release_id ?? "");
  const [releases, setReleases] = useState<ReleaseItem[]>([]);
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (mode === "archive" || mode === "rename") return;
    const controller = new AbortController();
    api<ReleaseItem[]>(`/api/v1/projects/${encodeURIComponent(projectId)}/releases`, { signal: controller.signal })
      .then(setReleases).catch(() => {});
    return () => controller.abort();
  }, [mode, projectId]);
  async function write() {
    const url = `${knowledgePath(projectId)}/views`;
    setFailure("");
    setBusy(true);
    try {
      if (mode === "archive" && active) {
        await api(`${url}/${encodeURIComponent(active.view_id)}/archive`, mutation("POST", { row_version: active.row_version }));
        onSaved();
      } else {
        const update = (mode === "update" || mode === "rename") && active;
        const result = await api<SavedView>(url, mutation("POST", {
          operation: "save", ...(update ? { view_id: update.view_id, row_version: update.row_version } : {}),
          workspace: scope, name, visibility, definition: { ...current, scope: frozen
            ? { mode: "frozen", release_id: release } : { mode: "dynamic" } },
        }));
        onSaved(result);
      }
    } catch (error) {
      setFailure((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return <form className="knowledge-view-editor" onSubmit={(event) => { event.preventDefault(); void write(); }}>
    {mode === "archive" ? <p>将从保存视图列表归档「{active?.name}」。</p> : <>
      <label>名称<input autoFocus required value={name} maxLength={160} onChange={(e) => setName(e.target.value)} /></label>
      {mode !== "rename" && <>
        <label>可见范围<select value={visibility} onChange={(e) => setVisibility(e.target.value as SavedView["visibility"])}>
          <option value="private">个人</option><option value="project">项目共享</option>
        </select></label>
        <label>读取范围<select value={frozen ? "frozen" : "dynamic"} onChange={(e) => setFrozen(e.target.value === "frozen")}>
          <option value="dynamic">跟随当前工作区</option><option value="frozen">固定保存版</option>
        </select></label>
        {frozen && <label>保存版<select required value={release} onChange={(e) => setRelease(e.target.value)}>
          <option value="">选择保存版</option>
          {release && !releases.some((item) => item.id === release) && <option value={release}>当前选择的保存版</option>}
          {releases.map((item) => <option key={item.id} value={item.id}>{item.release_no}</option>)}
        </select></label>}
      </>}
    </>}
    {failure && <p role="alert" className="knowledge-error">{failure}</p>}
    <button className="knowledge-primary" type="submit" disabled={busy || (mode !== "archive" && (frozen && !release || !name.trim()))}>
      {mode === "archive" ? "归档视图" : "保存视图"}
    </button>
  </form>;
}

export default KnowledgeLibrary;
