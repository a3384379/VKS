import { useEffect, useState, type FormEvent } from "react";
import { EvidenceExcerpt } from "./SourceExcerpt";
import { knowledgePath, scopeParams } from "./knowledgePropertiesModel";
import { api, apiResponse, mutation } from "../../web/src/api";
import { ReferenceDialog } from "./ReferencePreview";
import type { Route } from "./studioNavigation";
import {
  graphDestination,
  graphOverviewPath,
  matchGraphModules,
  useGraphResource,
  type GraphGapOverview,
} from "./businessGraph";
import {
  errorMessage,
  indexStatus,
  type ReferenceContext,
  type ReferenceDocument,
  type ReferenceIndexState,
  type ReferenceLocation,
} from "./referenceModel";

type SearchHit = {
  target_scope?: { release_id?: string };
  locator?: { document_revision_id?: string; document_id?: string };
  outside_view?: boolean;
  traversal?: { steps: { direction: string; edge_kind: string; source_document_revision_id: string; target_document_revision_id: string }[] };
  entity: { entity_id: string; entity_revision_id: string; name: string; type: string };
  document_revision_id?: string | null;
  target_section_revision_id?: string | null;
  excerpt?: string;
  target_kind?: "document" | "section";
  match_kind: string;
  retrieval_origin?: string;
  content_status?: string;
  reference_path?: {
    seed_section_revision_id?: string;
    seed_document_title?: string;
    seed_section_title?: string;
  };
};
export type SearchResults = {
  data: SearchHit[];
  scope?: { selection_version?: number };
  retrieval?: {
    truncated?: boolean;
    used_mode?: string;
    reference_index_state?: ReferenceIndexState;
  };
};

type SearchMode = "documents" | "controls" | "graphs";
type SearchControl = { id: string; title: string; target: { label: string } };

function SearchGraphs({
  context,
  query,
  onOpen,
}: {
  context: ReferenceContext;
  query: string;
  onOpen: (destination: Partial<Route>) => void;
}) {
  const [retry, setRetry] = useState(0);
  const result = useGraphResource<GraphGapOverview>(
    graphOverviewPath(context.project, context.scope, true),
    retry,
  );
  if (result.phase === "loading") return <p role="status">正在读取图谱目录…</p>;
  if (result.phase !== "ready")
    return (
      <p role="status">
        暂时无法读取图谱目录。
        <button type="button" onClick={() => setRetry((n) => n + 1)}>
          重试
        </button>
      </p>
    );
  const matches = matchGraphModules(
    result.data.modules.filter((module) => module.has_graph),
    query,
  );
  return matches.length ? (
    <ul className="reference-choice-list">
      {matches.length > 20 && (
        <li>显示前 20 个模块，可输入更多关键词缩小范围。</li>
      )}
      {matches.slice(0, 20).map(({ module, scenes, scenario }) => (
        <li key={module.graph_key}>
          <button
            type="button"
            onClick={() =>
              onOpen(graphDestination(result.data, module, scenario))
            }
          >
            {module.module_label}
            <small>
              {[module.menu_group?.label, ...scenes.map((scene) => scene.label)]
                .filter(Boolean)
                .join(" · ")}
            </small>
          </button>
        </li>
      ))}
    </ul>
  ) : (
    <p role="status">当前范围没有匹配的可读图谱。</p>
  );
}

export function DocumentSearch({
  context,
  documents,
  controls,
  onControl,
  onGraph,
  onClose,
  onOpen,
}: {
  context: ReferenceContext;
  documents: ReferenceDocument[];
  controls?: SearchControl[];
  onControl?: (id: string) => void;
  onGraph?: (destination: Partial<Route>) => void;
  onClose: () => void;
  onOpen: (location: ReferenceLocation, release?: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<SearchMode>("documents");
  const terms = query.normalize("NFKC").toLowerCase().trim().split(/\s+/);
  const matchedControls =
    mode === "controls"
      ? controls?.filter(({ title, target }) => {
          const name = (target.label + " " + title)
            .normalize("NFKC")
            .toLowerCase();
          return terms.every((term) => name.includes(term));
        })
      : [];
  const [views, setViews] = useState<{ view_id: string; name: string; row_version: number; compatible?: boolean }[]>([]);
  const [filter, setFilter] = useState("");
  const [semantic, setSemantic] = useState(false);
  const [include, setInclude] = useState(true);
  const params = scopeParams(context.scope).toString();
  const scopeKey = context.project + ":" + params + ":" + context.version;
  useEffect(() => {
    const c = new AbortController();
    setSemantic(false);
    setRequest(prev => ({ query: "", sequence: prev.sequence }));
    setFilter("");
    setViews([]);
    api<{ items: typeof views }>(knowledgePath(context.project) + "/views?" + params, { signal: c.signal })
      .then(data => { if (!c.signal.aborted) setViews(data.items.filter(v => v.compatible !== false)); })
      .catch(() => { /* Saved views are optional for project search. */ });
    return () => c.abort();
  }, [scopeKey]);
  const view = views.find(v => v.view_id === filter);
  const optionsKey = [scopeKey, semantic, filter, view?.row_version].join(":");
  const [request, setRequest] = useState({ query: "", sequence: 0 });
  const [result, setResult] = useState<{
    request: typeof request;
    include: boolean;
    optionsKey: string;
    response?: SearchResults;
    error?: string;
  }>();
  const current =
    result?.request === request && result.include === include && result.optionsKey === optionsKey
      ? result
      : undefined;
  useEffect(() => {
    if (mode !== "documents" || !request.query || (filter && !view)) return;
    const controller = new AbortController();
    void apiResponse(`/api/v1/projects/${context.project}/search`, {
      ...mutation("POST", {
        ...context.scope,
        query: request.query,
        retrieval_mode: semantic ? "hybrid" : "keyword",
        kinds: ["section", "document"],
        limit: 16,
        reference_depth: include ? 2 : 0,
        reference_direction: "both",
        ...(view ? { view_id: view.view_id, view_row_version: view.row_version, dependency_scope: "within_release" } : {}),
      }),
      signal: controller.signal,
    })
      .then(async (response) => (await response.json()) as SearchResults)
      .then(
        (response) => {
          if (controller.signal.aborted) return;
          if (
            response.scope?.selection_version != null &&
            response.scope.selection_version !== context.version
          )
            setResult({
              request,
              include, optionsKey,
              error: "草稿已更新，请刷新工作区后重新检索。",
            });
          else setResult({ request, include, optionsKey, response });
        },
        (error) => {
          if (!controller.signal.aborted)
            setResult({ request, include, optionsKey, error: errorMessage(error) });
        },
      );
    return () => controller.abort();
  }, [request, include, context, mode, optionsKey]);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (mode === "documents" && query.trim())
      setRequest({ query: query.trim(), sequence: request.sequence + 1 });
  };
  const hits = current?.response?.data || [];
  const related = (hit: SearchHit) =>
    hit.match_kind === "reference" || hit.retrieval_origin === "reference";
  const direct = hits.filter(hit => !related(hit) && hit.match_kind !== "semantic");
  const similar = hits.filter(hit => !related(hit) && hit.match_kind === "semantic");
  const references = hits.filter(related);
  const visibleDocs = new Map(documents.map((doc) => [doc.revision_id, doc]));
  const show = (items: SearchHit[]) => (
    <ul className="reference-list">
      {items.map((hit) => {
        const { name, type, entity_revision_id: entityRevision } = hit.entity;
        const revision =
          hit.document_revision_id || hit.locator?.document_revision_id ||
          (type === "document" ? entityRevision : "");
        const document = visibleDocs.get(revision);
        const section =
          hit.target_kind === "document" || type === "document"
            ? null
            : hit.target_section_revision_id || entityRevision;
        const release = hit.target_scope?.release_id;
        const source = {document_id: document?.id || hit.locator?.document_id || (section ? "" : hit.entity.entity_id),
          document_revision_id: revision, section_revision_id: section};
        const steps = hit.traversal?.steps;
        const path = steps?.some(step => step.direction === "incoming") ? undefined : hit.reference_path;
        const seed = hits.find(
          (item) =>
            item.entity.entity_revision_id === path?.seed_section_revision_id,
        );
        const seedTitle = path?.seed_section_title || seed?.entity.name;
        return (
          <li key={`${release || ""}:${revision}:${section || ""}`}>
            <button
              className="reference-item-title"
              type="button"
              disabled={!revision || (!document && !release)}
              onClick={() =>
                onOpen({
                  document_revision_id: revision,
                  section_revision_id: section,
                  document_title: document?.name,
                  section_title: section ? name : null,
                }, release)
              }
            >
              <strong>{name}</strong>
              {section && document && <span>{document.name}</span>}
            </button>
            {path && seedTitle && (
              <p className="reference-muted">
                {[
                  path.seed_document_title ||
                    visibleDocs.get(seed?.document_revision_id || "")?.name,
                  seedTitle,
                ]
                  .filter(Boolean)
                  .join(" / ")}{" "}
                → 引用 →{" "}
                {[document?.name, section ? name : undefined]
                  .filter(Boolean)
                  .join(" / ")}
              </p>
            )}
            {hit.content_status === "changed" && (
              <small className="reference-warning">
                目标内容已变化，引用含义待复核。
              </small>
            )}
            {hit.outside_view && <small className="reference-muted">视图外引用依据</small>}
            {release && <small className="reference-muted">来自引用固定的保存版</small>}
            {steps?.length && !seedTitle ? <p className="source-path">{steps.map((step, i) => {
              const back = step.direction === "incoming";
              const from = visibleDocs.get(back ? step.target_document_revision_id : step.source_document_revision_id);
              const to = visibleDocs.get(back ? step.source_document_revision_id : step.target_document_revision_id);
              const verb = step.edge_kind === "embed" ? "嵌入" : "引用";
              return <span key={i}>{i === 0 && (from?.name || "相关原文")} {back ? "← 反向" : "→ "}{verb} {to?.name || "关联原文"}</span>;
            })}</p> : null}
            {hit.excerpt && <EvidenceExcerpt text={hit.excerpt} title={name} source={source}
              scope={release ? {release_id: release} : {...context.scope, selection_version: context.version}}/>}
          </li>
        );
      })}
    </ul>
  );
  const retrieval = current?.response?.retrieval;
  return (
    <ReferenceDialog title="检索知识" onClose={onClose}>
      <p className="reference-scope">{context.label}</p>
      <div
        className="vks-modes search-modes"
        role="group"
        aria-label="检索范围"
      >
        <button
          type="button"
          aria-pressed={mode === "documents"}
          onClick={() => setMode("documents")}
        >
          文档与章节
        </button>
        {onControl && (
          <button
            type="button"
            aria-pressed={mode === "controls"}
            onClick={() => setMode("controls")}
          >
            本页控件
          </button>
        )}
        {onGraph && (
          <button
            type="button"
            aria-pressed={mode === "graphs"}
            onClick={() => setMode("graphs")}
          >
            业务图谱
          </button>
        )}
      </div>
      <form className="reference-search-form" onSubmit={submit}>
        <input
          type="search"
          data-initial-focus
          aria-label="检索词"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          maxLength={1000}
          required
          placeholder={
            mode === "controls"
              ? "筛选本页关联控件"
              : mode === "graphs"
                ? "筛选菜单、模块或场景"
                : "输入标题、术语或问题"
          }
        />
        {mode === "documents" && (
          <button type="submit" className="primary">
            检索
          </button>
        )}
      </form>
      {mode === "graphs" && onGraph && (
        <SearchGraphs query={query} context={context} onOpen={onGraph} />
      )}
      {mode === "controls" &&
        onControl &&
        (!matchedControls ? (
          <p role="status">正在读取控件关联…</p>
        ) : !matchedControls.length ? (
          <p role="status">当前页面没有匹配的关联控件。</p>
        ) : (
          <ul className="reference-choice-list">
            {matchedControls.length > 20 && (
              <li>显示前 20 个控件，可输入更多关键词缩小范围。</li>
            )}
            {matchedControls.slice(0, 20).map((item) => (
              <li key={item.id}>
                <button type="button" onClick={() => onControl(item.id)}>
                  {item.target.label}
                  <small>{item.title}</small>
                </button>
              </li>
            ))}
          </ul>
        ))}
      {mode === "documents" && (
        <>
          <div className="source-tools">
            <label><input type="checkbox" checked={include} onChange={e => setInclude(e.target.checked)}/>关联引用</label>
            <label title="按项目向量设置检索相近章节，可能调用嵌入模型">
              <input type="checkbox" checked={semantic} onChange={e => {
                // Never send a previous keyword query to an embedding service on toggle.
                if (e.target.checked) setRequest({ query: "", sequence: request.sequence });
                setSemantic(e.target.checked);
              }}/>语义扩展
            </label>
            {views.length > 0 && <select aria-label="检索视图" value={filter} onChange={e => setFilter(e.target.value)}>
              <option value="">全部文档</option>
              {views.map(v => <option key={v.view_id} value={v.view_id}>{v.name}</option>)}
            </select>}
          </div>
          {semantic && <small className="reference-muted">点击检索后，项目配置的嵌入模型可能收到检索词。</small>}
          {request.query && !current && <p role="status">正在检索…</p>}
          {current?.error && <p role="alert">{current.error}</p>}
          {current?.response && (
            <>
              {semantic && retrieval?.used_mode !== "hybrid" && <p role="status">语义检索暂不可用，已使用关键词检索。</p>}
              {!hits.length && <p role="status">没有匹配的可读文档或章节，试试更具体的业务词。</p>}
              {([["直接匹配", direct], ["相关知识", similar], ["引用依据", references]] as const).map(([title, items]) =>
                items.length > 0 && <section className="source-results" key={title} aria-label={title}>
                  <h3>{title}<small>{items.length}</small></h3>{show(items)}
                </section>)}
              {include && retrieval?.reference_index_state && retrieval.reference_index_state !== "ready" &&
                <p className="reference-warning" role="status">{indexStatus[retrieval.reference_index_state]}</p>}
              {retrieval?.truncated && (
                <p className="reference-muted">
                  已显示本次范围内的 {hits.length}{" "}
                  项，使用更准确的检索词可缩小范围。
                </p>
              )}
            </>
          )}
        </>
      )}
    </ReferenceDialog>
  );
}
