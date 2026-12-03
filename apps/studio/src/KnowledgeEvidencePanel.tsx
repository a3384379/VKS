import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, FileDown, Search } from "lucide-react";
import { api, apiResponse } from "../../web/src/api";
import { knowledgePath, scopeParams } from "./knowledgePropertiesModel";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import { MarkdownReadingContext, RichMarkdown, type MarkdownDocument } from "./RichMarkdown";
import "./knowledge-evidence.css";

function EvidenceExcerpt({ text, title, source, scope }: {
  text: string;
  title?: string;
  source?: Target;
  scope: Scope;
}) {
  if (!text) return null;
  return <blockquote className="ke-excerpt">
    <MarkdownReadingContext.Provider value={{
      documents: [],
      analysisSetId: scope.analysis_set_id,
      releaseId: scope.release_id,
      selectionVersion: scope.selection_version,
    }}>
      <RichMarkdown
        preview
        documentId={source?.document_id}
        revisionId={source?.document_revision_id}
        omitInitialTitle={title}
      >{text}</RichMarkdown>
    </MarkdownReadingContext.Provider>
  </blockquote>;
}

type Scope = KnowledgeScope & { selection_version?: number; manifest_sha256?: string };
type DocumentIdentity = Pick<MarkdownDocument, "id" | "revision_id">;
type ReferenceDirection = "outgoing" | "incoming" | "both";
const directionLabels: Record<ReferenceDirection, string> = {
  outgoing: "顺着引用", incoming: "查找引用方", both: "双向",
};
type Step = {
  edge_kind: "embed" | "explicit_reference";
  direction?: Exclude<ReferenceDirection, "both">;
  reference_id: string;
  source_document_revision_id: string;
  source_section_revision_id?: string;
  target_document_revision_id: string;
  target_section_revision_id?: string;
  source_scope?: Scope;
};
type Path = { root_section_revision_id: string; depth: number; steps: Step[] };
type Hit = {
  entity: { entity_id: string; entity_revision_id: string; type: string; name: string };
  excerpt: string;
  match_kind?: string;
  document_revision_id?: string;
  locator?: Pick<Target, "document_id" | "document_revision_id">;
  target_scope?: Scope;
  retrieval_origin?: "direct" | "reference";
  outside_view?: boolean;
  traversal?: Path;
  traversal_paths?: Path[];
};
function hitSource(hit: Hit, documents: readonly DocumentIdentity[]): Target | undefined {
  if (hit.entity.type === "document") {
    return { document_id: hit.entity.entity_id, document_revision_id: hit.entity.entity_revision_id };
  }
  const revision = hit.document_revision_id ?? hit.locator?.document_revision_id;
  if (!revision) return undefined;
  const document = hit.locator?.document_revision_id === revision ? hit.locator.document_id
    : documents.find((item) => item.revision_id === revision)?.id;
  return {
    document_id: document ?? "",
    document_revision_id: revision,
    section_revision_id: hit.entity.entity_revision_id,
  };
}
type Retrieval = {
  reached_depth: number;
  requested_direction?: ReferenceDirection;
  reference_result_count?: number;
  truncated: boolean;
  stop_reasons: string[];
  used_mode?: string;
  degraded_reason?: string;
};
type SearchResult = { data: Hit[]; scope: Scope; retrieval: Retrieval };
type View = { view_id: string; row_version: number; name: string; compatible?: boolean };
type EvidenceItem = {
  item_id: string; source: Target & { source_scope: Scope }; quote: string;
  retrieval_origin?: Hit["retrieval_origin"];
  traversal?: Path; traversal_paths?: Path[]; outside_view?: boolean;
};
type EvidencePack = {
  pack_id: string;
  question: string;
  next_cursor: string | null;
  scope: Scope;
  items: EvidenceItem[];
  gaps: { kind: string; message: string }[];
};
type Form = {
  question: string;
  reference_depth: number;
  reference_direction: ReferenceDirection;
  dependency_scope: "within_view" | "within_release";
}
  & Partial<{ view_id: string; view_row_version: number }>;

const reasons: Record<string, string> = {
  result_limit: "已达到补充结果数量上限",
  scan_budget: "已达到引用扫描上限",
  time_budget: "已达到检索时间上限",
  index_unavailable: "引用索引暂不可用",
  dependency_depth_limit: "已达到依赖展开深度",
  response_budget: "部分摘要已按输出预算截断",
};

function originLabel(origin: Hit["retrieval_origin"], path?: Path) {
  if (origin !== "reference") return "直接命中";
  if (path?.steps.length && path.steps.every((step) => step.direction === "incoming")) return "反向引用";
  if (path?.steps.some((step) => step.direction === "incoming")) return "双向引用路径";
  return "正向引用";
}

function PathDetails({ path }: { path: Path }) {
  return <details className="ke-path">
    <summary>{path.depth} 跳引用路径</summary>
    <ol>
      {path.steps.map((step, index) => {
        const source = step.source_section_revision_id || step.source_document_revision_id;
        const target = step.target_section_revision_id || step.target_document_revision_id;
        const reverse = step.direction === "incoming";
        const [start, end] = reverse ? [target, source] : [source, target];
        return <li key={step.reference_id}>
          <strong>{index + 1}. {reverse ? step.target_section_revision_id ? "反向" : "反查整篇" : "正向"} · {step.edge_kind === "embed" ? "嵌入" : "显式引用"}</strong>
          <span title={start}>{start.slice(0, 8)}</span>
          <span aria-hidden="true">→</span>
          <span title={end}>{end.slice(0, 8)}</span>
          {step.source_scope?.release_id && <small>固定保存版</small>}
        </li>;
      })}
    </ol>
  </details>;
}

export function KnowledgeEvidencePanel({ projectId, scope, documents, onOpen }: {
  projectId: string;
  scope: Scope;
  documents: readonly DocumentIdentity[];
  onOpen: (target: Target, scope: KnowledgeScope) => void;
}) {
  const [question, setQuestion] = useState("");
  const [depth, setDepth] = useState(2);
  const [direction, setDirection] = useState<ReferenceDirection>("outgoing");
  const [viewId, setViewId] = useState("");
  const [views, setViews] = useState<View[]>([]);
  const [restrict, setRestrict] = useState(false);
  const [includeSuggestions, setIncludeSuggestions] = useState(false);
  const [suggestions, setSuggestions] = useState<Hit[]>([]);
  const [suggestionStatus, setSuggestionStatus] = useState("");
  const [result, setResult] = useState<SearchResult>();
  const [form, setForm] = useState<Form>();
  const [pack, setPack] = useState<EvidencePack>();
  const [copiedPack, setCopiedPack] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [viewsError, setViewsError] = useState("");
  const active = useRef<AbortController | undefined>(undefined);
  const prefix = knowledgePath(projectId);
  const params = scopeParams(scope).toString();
  useEffect(() => {
    const request = new AbortController();
    api<{ items: View[] }>(`${prefix}/views?${params}`, { signal: request.signal }).then(({ items }) => {
      setViews(items.filter((view) => view.compatible !== false));
    }).catch((error: Error) => {
      if (!request.signal.aborted) setViewsError(error.message);
    });
    return () => {
      request.abort();
      active.current?.abort();
    };
  }, [prefix, params]);

  async function run<T>(action: string, execute: (signal: AbortSignal) => Promise<T>, done: (value: T) => void) {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    setError("");
    setBusy(action);
    try {
      const value = await execute(request.signal);
      if (!request.signal.aborted) done(value);
    } catch (reason) {
      if (!request.signal.aborted) setError(reason instanceof Error ? reason.message : "请求失败，请重试");
    } finally {
      if (active.current === request) {
        active.current = undefined;
        setBusy("");
      }
    }
  }

  function search() {
    const selected = views.find((view) => view.view_id === viewId);
    const query: Form = {
      question: question.trim(), reference_depth: depth, reference_direction: direction,
      dependency_scope: selected && restrict ? "within_view" : "within_release",
      ...(selected ? { view_id: selected.view_id, view_row_version: selected.row_version } : {}),
    };
    if (!query.question) return;
    setPack(undefined);
    setResult(undefined);
    setSuggestions([]);
    setSuggestionStatus("");
    void run("检索中", async (signal) => {
      const { question, ...options } = query;
      const path = `/projects/${encodeURIComponent(projectId)}/search`;
      const searchWith = async (extra: object) => {
        const response = await apiResponse(path, {
          method: "POST", signal, body: JSON.stringify({ ...scope, ...options, query: question,
            retrieval_mode: "keyword", kinds: ["document", "section"], limit: 20, ...extra }),
        });
        return response.json() as Promise<SearchResult>;
      };
      const exact = await searchWith({});
      if (signal.aborted) return;
      setForm(query);
      setResult(exact);
      if (includeSuggestions) {
        try {
          const suggested = await searchWith({ retrieval_mode: "hybrid", reference_depth: 0, kinds: ["section"], limit: 8 });
          if (signal.aborted) return;
          const returned = new Set(exact.data.map((item) => item.entity.entity_revision_id));
          setSuggestions(suggested.data.filter((item) => ["hybrid", "semantic"].includes(item.match_kind || "")
            && !returned.has(item.entity.entity_revision_id)));
          if (suggested.retrieval.used_mode !== "hybrid")
            setSuggestionStatus("当前没有可用的语义索引或连接。");
        } catch (reason) {
          if (!signal.aborted) setSuggestionStatus(reason instanceof Error ? reason.message : "暂时无法读取建议依据。");
        }
      }
    }, () => {});
  }

  function collect() {
    if (!form) return;
    setPack(undefined);
    void run("收集中", (signal) => api<EvidencePack>(`${prefix}/evidence-packs`, {
      method: "POST", signal, body: JSON.stringify({ ...scope, ...form }),
    }), setPack);
  }

  function more() {
    if (!pack?.next_cursor) return;
    const current = pack;
    void run("加载中", (signal) => api<EvidencePack>(
      `${prefix}/evidence-packs/${current.pack_id}?cursor=${encodeURIComponent(current.next_cursor!)}`, { signal },
    ), (page) => setPack({ ...page, items: [...current.items, ...page.items] }));
  }

  function download() {
    if (!pack || pack.next_cursor) return;
    const href = URL.createObjectURL(new Blob([JSON.stringify(pack, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = href;
    link.download = `vks-evidence-${pack.pack_id}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(href), 1000);
  }

  return <section className="ke-page" aria-labelledby="ke-title">
    <header><h1 id="ke-title">证据检索</h1></header>
    <form className="ke-form" onSubmit={(event) => { event.preventDefault(); search(); }}>
      <label className="ke-question">需要查找什么依据
        <input value={question} maxLength={1000} onChange={(event) => setQuestion(event.target.value)} required />
      </label>
      <label>引用深度
        <select value={depth} onChange={(event) => setDepth(Number(event.target.value))}>
          <option value={0}>仅原文（0 跳）</option>
          {[1, 2, 3].map((level) => <option key={level} value={level}>{level} 跳</option>)}
        </select>
      </label>
      <label>引用方向
        <select value={direction} disabled={!depth} onChange={(event) => setDirection(event.target.value as ReferenceDirection)}>
          {Object.entries(directionLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      <label className="ke-range">查询范围
        <select value={viewId} onChange={(event) => setViewId(event.target.value)}>
          <option value="">当前范围</option>
          {views.map((view) => <option key={view.view_id} value={view.view_id}>{view.name}</option>)}
        </select>
      </label>
      <button type="submit" disabled={!question.trim() || !!busy}><Search size={16} /> 检索</button>
      <label className="ke-restrict">
        <input type="checkbox" checked={includeSuggestions} onChange={(event) => setIncludeSuggestions(event.target.checked)} />
        另列 AI 建议证据
      </label>
      {viewId && <label className="ke-restrict">
        <input type="checkbox" checked={restrict} onChange={(event) => setRestrict(event.target.checked)} /> 仅沿视图内的引用
      </label>}
    </form>
    {viewsError && <p role="status">保存视图暂不可用。{viewsError}</p>}
    {error && <p className="ke-alert" role="alert">{error}</p>}
    <p className="ke-loading" role="status">{busy}</p>
    {result && <div className="ke-results">
      <div className="ke-hits" aria-label="检索结果">
        {!result.data.length && <p>当前范围没有匹配原文。</p>}
        {result.data.map((hit) => {
          const source = hitSource(hit, documents);
          const origin = hit.target_scope ?? result.scope;
          return <article key={hit.entity.entity_revision_id}>
            <p className="ke-origin">{originLabel(hit.retrieval_origin, hit.traversal)}{hit.outside_view ? " · 视图外依据" : ""}</p>
            <h2>{hit.entity.name}</h2>
            <EvidenceExcerpt text={hit.excerpt} title={hit.entity.name} source={source} scope={origin} />
            {hit.traversal && <PathDetails path={hit.traversal} />}
            {hit.traversal_paths?.map((path) => <PathDetails key={path.steps.map((step) => step.reference_id).join("/")} path={path} />)}
            {source && <button type="button" onClick={() => onOpen(source, origin)}>
              <ArrowUpRight size={15} /> 打开原文
            </button>}
          </article>;
        })}
        {(suggestionStatus || suggestions.length > 0) && <section className="ke-suggestions" aria-label="AI 建议证据">
          <h2>AI 建议证据</h2>
          {suggestionStatus && <p role="status">{suggestionStatus}</p>}
          {suggestions.map((item) => {
            const source = hitSource(item, documents);
            const origin = item.target_scope ?? result.scope;
            return <article key={item.entity.entity_revision_id}>
              <p className="ke-origin">非显式引用</p>
              <h3>{item.entity.name}</h3>
              <EvidenceExcerpt text={item.excerpt} title={item.entity.name} source={source} scope={origin} />
              {source && <button type="button" onClick={() => onOpen(source, origin)}>打开原文</button>}
            </article>;
          })}
        </section>}
      </div>
      <aside aria-label="检索范围和证据包">
        <h2>本次检索</h2>
        <dl>
          <dt>范围</dt><dd>{result.scope?.release_id ? "固定保存版" : "工作草稿"}</dd>
          <dt>展开深度</dt><dd>{result.retrieval.reached_depth} 跳</dd>
          {result.retrieval.requested_direction && !!form?.reference_depth &&
            <><dt>引用方向</dt><dd>{directionLabels[result.retrieval.requested_direction]}</dd></>}
          <dt>引用补充</dt><dd>{result.retrieval.reference_result_count ?? 0} 项</dd>
        </dl>
        {result.retrieval.stop_reasons.map((reason) => <p key={reason}>{reasons[reason] ?? "检索达到预算"}</p>)}
        <button type="button" disabled={!!busy} onClick={collect}>收集证据包</button>
        {pack && <div className="ke-pack">
          <h3>证据包 · {pack.items.length} 条原文</h3>
          <button type="button" onClick={() => {
            if (!navigator.clipboard) {
              setError("当前环境未开放剪贴板，可从下载的证据包中读取编号。");
              return;
            }
            void navigator.clipboard.writeText(pack.pack_id).then(
              () => setCopiedPack(pack.pack_id),
              () => setError("无法复制证据包编号，请检查浏览器设置。"),
            );
          }}>复制证据包编号</button>
          {copiedPack === pack.pack_id && <span role="status">已复制</span>}
          {pack.gaps.map((gap) => <p key={gap.kind}>{gap.message}</p>)}
          <ol>{pack.items.map((item) => <li key={item.item_id}>
            <p className="ke-origin">{originLabel(item.retrieval_origin, item.traversal)}{item.outside_view ? " · 视图外依据" : ""}</p>
            <EvidenceExcerpt text={item.quote} source={item.source} scope={item.source.source_scope} />
            {item.traversal && <PathDetails path={item.traversal} />}
            {item.traversal_paths?.map((path) => <PathDetails key={path.steps.map((step) => step.reference_id).join("/")} path={path} />)}
            <button type="button" onClick={() => onOpen(item.source, item.source.source_scope)}>打开证据原文</button>
          </li>)}</ol>
          {pack.next_cursor
            ? <button type="button" disabled={!!busy} onClick={more}>继续读取</button>
            : <button type="button" onClick={download}><FileDown size={15} /> 下载完整证据包</button>}
        </div>}
      </aside>
    </div>}
  </section>;
}
