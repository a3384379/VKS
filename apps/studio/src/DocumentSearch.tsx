import { useEffect, useState, type FormEvent } from "react";
import { apiResponse, mutation } from "../../web/src/api";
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
  entity: { entity_revision_id: string; name: string; type: string };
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
type SearchResults = {
  data: SearchHit[];
  scope?: { selection_version?: number };
  retrieval?: {
    truncated?: boolean;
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
  onOpen: (location: ReferenceLocation) => void;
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
  const [include, setInclude] = useState(false);
  const [request, setRequest] = useState({ query: "", sequence: 0 });
  const [result, setResult] = useState<{
    request: typeof request;
    include: boolean;
    response?: SearchResults;
    error?: string;
  }>();
  const current =
    result?.request === request && result.include === include
      ? result
      : undefined;
  useEffect(() => {
    if (mode !== "documents" || !request.query) return;
    const controller = new AbortController();
    void apiResponse(`/api/v1/projects/${context.project}/search`, {
      ...mutation("POST", {
        ...context.scope,
        query: request.query,
        retrieval_mode: "keyword",
        kinds: ["section", "document"],
        limit: 8,
        include_references: include,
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
              include,
              error: "草稿已更新，请刷新工作区后重新检索。",
            });
          else setResult({ request, include, response });
        },
        (error) => {
          if (!controller.signal.aborted)
            setResult({ request, include, error: errorMessage(error) });
        },
      );
    return () => controller.abort();
  }, [request, include, context, mode]);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (mode === "documents" && query.trim())
      setRequest({ query: query.trim(), sequence: request.sequence + 1 });
  };
  const hits = current?.response?.data || [];
  const related = (hit: SearchHit) =>
    hit.match_kind === "reference" || hit.retrieval_origin === "reference";
  const visibleDocs = new Map(documents.map((doc) => [doc.revision_id, doc]));
  const show = (items: SearchHit[]) => (
    <ul className="reference-list">
      {items.map((hit) => {
        const { name, type, entity_revision_id: entityRevision } = hit.entity;
        const revision =
          hit.document_revision_id ||
          (type === "document" ? entityRevision : "");
        const document = visibleDocs.get(revision);
        const section =
          hit.target_kind === "document" || type === "document"
            ? null
            : hit.target_section_revision_id || entityRevision;
        const path = hit.reference_path;
        const seed = hits.find(
          (item) =>
            item.entity.entity_revision_id === path?.seed_section_revision_id,
        );
        const seedTitle = path?.seed_section_title || seed?.entity.name;
        return (
          <li key={`${revision}:${section || ""}`}>
            <button
              className="reference-item-title"
              type="button"
              disabled={!document}
              onClick={() =>
                onOpen({
                  document_revision_id: revision,
                  section_revision_id: section,
                  document_title: document?.name,
                  section_title: section ? name : null,
                })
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
            {hit.excerpt && <p>{hit.excerpt}</p>}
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
          <label className="reference-toggle">
            <input
              type="checkbox"
              checked={include}
              onChange={(e) => setInclude(e.target.checked)}
            />
            补充引用内容
          </label>
          {request.query && !current && <p role="status">正在检索…</p>}
          {current?.error && <p role="alert">{current.error}</p>}
          {current?.response && (
            <>
              <h3>直接命中</h3>
              {hits.length ? (
                show(hits.filter((hit) => !related(hit)))
              ) : (
                <p role="status">没有匹配的可读文档或章节。</p>
              )}
              {include && (
                <>
                  <h3>沿引用补充</h3>
                  {retrieval?.reference_index_state &&
                    retrieval.reference_index_state !== "ready" && (
                      <p className="reference-warning" role="status">
                        {indexStatus[retrieval.reference_index_state]}
                      </p>
                    )}
                  {hits.some(related)
                    ? show(hits.filter(related))
                    : retrieval?.reference_index_state === "ready" && (
                        <p>本次直接命中没有可补充的显式引用。</p>
                      )}
                </>
              )}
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
