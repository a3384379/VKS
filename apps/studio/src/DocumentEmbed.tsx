import { ArrowLeft, ExternalLink, GitFork, PanelRight, RefreshCw } from "lucide-react";
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, mutation } from "../../web/src/api";
import { MarkdownReadingContext, RichMarkdown, type EmbedCardPlacement } from "./RichMarkdown";
import {
  errorMessage,
  referenceLocation,
  referenceQuery,
  referenceStatus,
  type ReferenceContext,
  type ReferenceDocument,
  type ReferenceLocation,
  type ReferencePage,
  type ResolutionStatus,
} from "./referenceModel";
import "./DocumentEmbed.css";

type EmbedSource = {
  document_id: string;
  document_revision_id: string;
  section_revision_id?: string | null;
  source_scope: {
    analysis_set_id?: string;
    release_id?: string;
    selection_version?: number;
  };
};

export type ResolvedEmbed = {
  embed_id: string;
  reference_id: string;
  mode: "follow_scope" | "pinned";
  resolution_status: ResolutionStatus;
  content_status: "unchanged" | "changed" | "unknown";
  render_state: "ready" | "cycle" | "depth_limit" | "budget_limit";
  render: { collapsed: boolean; show_source: boolean };
  markdown?: string;
  target?: EmbedSource;
  source: EmbedSource;
  target_document_title?: string;
  target_section_title?: string;
  target_release_no?: string;
  target_markdown_offset?: number | null;
  target_line_offset?: number;
  raw_href?: string;
  source_range?: { start_offset: number; end_offset: number };
  dependencies: ResolvedEmbed[];
};

type Projection = {
  scope: { release_id?: string; selection_version?: number };
  state: "ready" | "not_available";
  items: ResolvedEmbed[];
  truncated: boolean;
};
type OpenSource = (location: ReferenceLocation, release?: string) => void;

function targetLocation(item: ResolvedEmbed): ReferenceLocation | undefined {
  if (!item.target) return;
  return {
    document_revision_id: item.target.document_revision_id,
    section_revision_id: item.target.section_revision_id,
    document_title: item.target_document_title,
    section_title: item.target_section_title,
  };
}

export function useDocumentEmbeds(context?: ReferenceContext | null, document?: ReferenceDocument | null) {
  const [run, setRun] = useState(0);
  const [snapshot, setSnapshot] = useState<{ key: string; value?: Projection; error?: string }>();
  const project = context?.project || "";
  const release = context && "release_id" in context.scope ? context.scope.release_id : undefined;
  const analysis = context && "analysis_set_id" in context.scope ? context.scope.analysis_set_id : undefined;
  const revision = document?.revision_id;
  const version = context?.version;
  const key = JSON.stringify([project, release, analysis, revision, version]);
  useEffect(() => {
    if (!project || !revision || !(release || analysis)) return;
    const controller = new AbortController();
    void api<Projection>(`/api/v3/projects/${project}/interactive/embeds/resolve`, {
      ...mutation("POST", {
        ...(release ? { release_id: release } : { analysis_set_id: analysis }),
        document_revision_id: revision,
      }),
      signal: controller.signal,
    }).then(
      (value) => {
        if (!controller.signal.aborted) setSnapshot({ key, value });
      },
      (error) => {
        if (!controller.signal.aborted) setSnapshot({ key, error: errorMessage(error) });
      },
    );
    return () => controller.abort();
  }, [analysis, key, project, release, revision, run]);
  const current = snapshot?.key === key ? snapshot : undefined;
  const refresh = useCallback(() => setRun((value) => value + 1), []);
  return { projection: current?.value, embedError: current?.error, refresh };
}

const statusLabels = {
  cycle: "嵌入形成循环",
  depth_limit: "已达到嵌套层数上限",
  budget_limit: "已达到本篇内容的展开上限",
};
const noItems: readonly ResolvedEmbed[] = [];

function EmbedBody({
  item,
  onOpen,
  onCompare,
  onRefresh,
}: {
  item: ResolvedEmbed;
  onOpen: OpenSource;
  onCompare: (item: ResolvedEmbed) => void;
  onRefresh?: () => void;
}) {
  const reading = useContext(MarkdownReadingContext);
  const target = item.target;
  const offset = item.target_markdown_offset;
  const cards = useEmbedCards(offset == null ? undefined : item.dependencies, onOpen, onCompare, onRefresh, offset || 0);
  if (!target || !item.markdown) return null;
  const origin = target.source_scope;
  return (
    <MarkdownReadingContext.Provider value={{
      ...reading,
      releaseId: origin.release_id,
      analysisSetId: origin.analysis_set_id,
      selectionVersion: origin.selection_version,
      onDocument: undefined,
    }}>
      <RichMarkdown
        documentId={target.document_id}
        revisionId={target.document_revision_id}
        embedCards={cards}
      >
        {item.markdown}
      </RichMarkdown>
    </MarkdownReadingContext.Provider>
  );
}

function DocumentEmbed({
  item,
  onOpen,
  onCompare,
  onRefresh,
  onEdit,
}: {
  item: ResolvedEmbed;
  onOpen: OpenSource;
  onCompare: (item: ResolvedEmbed) => void;
  onRefresh?: () => void;
  onEdit?: (item: ResolvedEmbed) => void;
}) {
  const [collapsed, setCollapsed] = useState(item.render.collapsed);
  const target = targetLocation(item);
  const label = [item.target_document_title, item.target_section_title].filter(Boolean).join(" / ");
  const fixed = item.mode === "pinned" || !!item.source.source_scope.release_id;
  const version = item.target_release_no
    ? `保存版 ${item.target_release_no}`
    : "当前草稿";
  return (
    <aside className="studio-embed" aria-label={label ? `内容嵌入 · ${label}` : "内容嵌入"}>
      <header>
        <div>
          <span>内容嵌入</span>
          {label && <strong>{label}</strong>}
        </div>
        <small>{item.mode === "pinned" ? `固定 · ${version}` : fixed ? version : "跟随当前范围"}</small>
      </header>
      {item.resolution_status !== "resolved" && <p role="status">{referenceStatus[item.resolution_status]}{item.raw_href ? ` · ${item.raw_href}` : ""}</p>}
      {item.render_state !== "ready" && <p role="status">{statusLabels[item.render_state]}</p>}
      {!collapsed && item.markdown && <EmbedBody {...{ item, onOpen, onCompare, onRefresh }} />}
      {(target || onEdit) && (
        <footer>
          {item.content_status === "changed" && !fixed && <span>来源内容已变化</span>}
          {item.markdown && <button type="button" aria-expanded={!collapsed} onClick={() => setCollapsed(!collapsed)}>{collapsed ? "展开内容" : "折叠内容"}</button>}
          {!!item.markdown && <button type="button" onClick={() => onCompare(item)}><PanelRight size={14} /> 分屏对照</button>}
          {target && item.render.show_source && <button type="button" onClick={() => onOpen(target, item.target?.source_scope.release_id)}><ExternalLink size={14} /> 查看来源</button>}
          {!fixed && onRefresh && <button type="button" onClick={onRefresh}><RefreshCw size={14} /> 刷新引用内容</button>}
          {onEdit && <button type="button" onClick={() => onEdit(item)}>编辑嵌入</button>}
        </footer>
      )}
    </aside>
  );
}

export function useEmbedCards(
  items: readonly ResolvedEmbed[] = noItems,
  onOpen: OpenSource,
  onCompare: (item: ResolvedEmbed) => void,
  onRefresh?: () => void,
  offset = 0,
  onEdit?: (item: ResolvedEmbed) => void,
): readonly EmbedCardPlacement[] {
  return useMemo(() => items.flatMap((item) => {
    if (!item.source_range || item.source_range.start_offset < offset) return [];
    return [{
      id: item.embed_id,
      start_offset: item.source_range.start_offset - offset,
      end_offset: item.source_range.end_offset - offset,
      content: <DocumentEmbed key={item.embed_id} {...{ item, onOpen, onCompare, onRefresh, onEdit }} />,
    }];
  }), [items, offset, onOpen, onCompare, onRefresh, onEdit]);
}

function findEmbedPath(items: readonly ResolvedEmbed[], chosen: ResolvedEmbed): string[] | undefined {
  for (const item of items) {
    if (item === chosen) return [item.embed_id];
    const nested = findEmbedPath(item.dependencies, chosen);
    if (nested) return [item.embed_id, ...nested];
  }
}

export function useSplitEmbed(key: string, currentItems: readonly ResolvedEmbed[] = noItems) {
  const [selection, setSelection] = useState<{ key: string; path: string[] }>();
  const opener = useRef<{ button: HTMLElement; reader: HTMLElement | null; scrollTop: number }>(undefined);
  const returning = useRef(false);
  const compare = useCallback((chosen: ResolvedEmbed) => {
    const path = findEmbedPath(currentItems, chosen);
    if (!path) return;
    const trigger = document.activeElement;
    if (trigger instanceof HTMLElement && !trigger.closest(".studio-embed-source")) {
      const reader = trigger.closest<HTMLElement>(".hb-main") ?? trigger.closest<HTMLElement>(".document-reader");
      opener.current = { button: trigger, reader, scrollTop: reader?.scrollTop ?? 0 };
    }
    setSelection({ key, path });
  }, [currentItems, key]);
  const close = useCallback(() => {
    returning.current = true;
    setSelection(undefined);
  }, []);
  useLayoutEffect(() => {
    if (selection || !returning.current) return;
    returning.current = false;
    const origin = opener.current;
    if (!origin?.button.isConnected) return;
    origin.reader?.scrollTo({ top: origin.scrollTop, behavior: "instant" });
    origin.button.focus({ preventScroll: true });
    origin.button.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
  }, [selection]);
  let item: ResolvedEmbed | undefined;
  let items = currentItems;
  if (selection?.key === key) {
    for (const id of selection.path) {
      item = items.find((entry) => entry.embed_id === id);
      if (!item) break;
      items = item.dependencies;
    }
  }
  return { item, compare, close };
}

export function DocumentEmbedSplit({
  item,
  onOpen,
  onCompare,
  onClose,
  children,
}: {
  item?: ResolvedEmbed;
  onOpen: OpenSource;
  onCompare: (item: ResolvedEmbed) => void;
  onClose: () => void;
  children: ReactNode;
}) {
  const close = useRef<HTMLButtonElement>(null);
  const target = item && targetLocation(item);
  useLayoutEffect(() => {
    if (!item?.target || !close.current) return;
    close.current.closest("aside")?.scrollTo({ top: 0, behavior: "instant" });
    close.current.focus({ preventScroll: true });
    close.current.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
  }, [item]);
  return (
    <div className={item && target ? "studio-embed-split" : "studio-embed-gutter"}>
      <div className="studio-embed-host">{children}</div>
      {item && target && <aside className="studio-embed-source" aria-label="分屏原文" tabIndex={-1}>
        <header><button ref={close} type="button" onClick={onClose}><ArrowLeft size={16} /> 关闭对照</button></header>
        <h2>{item.target_document_title}</h2>
        {item.target_section_title && <p>{item.target_section_title}</p>}
        <p>{item.target_release_no ? `保存版 ${item.target_release_no}` : "当前草稿"}{item.target_line_offset != null && ` · 第 ${item.target_line_offset + 1} 行`}</p>
        <button type="button" onClick={() => onOpen(target, item.target?.source_scope.release_id)}><ExternalLink size={14} /> 打开原文</button>
        <EmbedBody item={item} onOpen={onOpen} onCompare={onCompare} />
      </aside>}
    </div>
  );
}

export function DocumentLocalReferenceGraph({
  context,
  document,
  section,
  embeds = noItems,
  onOpen,
}: {
  context: ReferenceContext;
  document: ReferenceDocument;
  section?: string;
  embeds?: readonly ResolvedEmbed[];
  onOpen: OpenSource;
}) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<{ key: string; page?: ReferencePage; error?: string }>();
  const key = JSON.stringify([context.project, context.scope, context.version, document.revision_id, section]);
  const current = result?.key === key ? result : undefined;
  const [branch, setBranch] = useState<{ key: string; id: string; location: ReferenceLocation }>();
  const [expanded, setExpanded] = useState<{ id: string; page?: ReferencePage; error?: string }>();
  const activeBranch = open && branch?.key === key ? branch : undefined;
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void referenceQuery(context, "query", {
      document_id: document.id,
      revision_id: document.revision_id,
      ...(section ? { section_revision_ids: [section] } : {}),
      limit: 12,
    }, controller.signal).then(
      (page) => { if (!controller.signal.aborted) setResult({ key, page }); },
      (error) => { if (!controller.signal.aborted) setResult({ key, error: errorMessage(error) }); },
    );
    return () => controller.abort();
  }, [key, open]);
  useEffect(() => {
    if (!activeBranch) return;
    const controller = new AbortController();
    const location = activeBranch.location;
    void referenceQuery(context, "query", {
      document_id: activeBranch.id,
      revision_id: location.document_revision_id,
      ...(location.section_revision_id ? { section_revision_ids: [location.section_revision_id] } : {}),
      limit: 8,
    }, controller.signal).then(
      (page) => { if (!controller.signal.aborted) setExpanded({ id: activeBranch.id, page }); },
      (error) => { if (!controller.signal.aborted) setExpanded({ id: activeBranch.id, error: errorMessage(error) }); },
    );
    return () => controller.abort();
  }, [activeBranch, context]);
  const page = current?.page;
  const index = new Map(embeds.map((embed) => [embed.reference_id, embed]));
  const nodes = (direction: "incoming" | "outgoing") => (
    <ul>
      {(page?.items || []).flatMap((item) => {
        if (item.direction !== direction && item.direction !== "both") return [];
        const embed = direction === "outgoing" ? index.get(item.reference_id) : undefined;
        const target = embed ? targetLocation(embed) : referenceLocation(item, direction);
        const targetId = direction === "incoming" ? item.source_document_id : item.target_document_id;
        const canExpand = targetId && targetId !== document.id && embed?.mode !== "pinned";
        return target ? [(
          <li key={item.reference_id}>
            <button type="button" onClick={() => onOpen(target, embed?.target?.source_scope.release_id)}>
              <strong>{target.document_title}</strong>
              <small>{[target.section_title, item.presentation === "embed" || embed ? "内容嵌入" : "引用"].filter(Boolean).join(" · ")}</small>
            </button>
            {item.excerpt && <details><summary>关系原文</summary><p>{item.excerpt}</p></details>}
            {canExpand && <button type="button" className="studio-reference-expand"
              onClick={() => { setExpanded(undefined); setBranch({ id: targetId, key, location: target }); }}>
              展开一跳
            </button>}
          </li>
        )] : [];
      })}
    </ul>
  );
  return (
    <div className="studio-local-references">
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}><GitFork size={16} /> 局部引用图</button>
      {open && (
        <section aria-label="局部引用图">
          {!current && <p role="status">正在读取局部引用…</p>}
          {current?.error && <p role="alert">{current.error}</p>}
          {page?.reason && <p role="status">{page.reason}</p>}
          {page && (
            <div className="studio-local-reference-columns">
              <div><h3>引用来源</h3>{nodes("incoming")}</div>
              <div className="studio-local-reference-current"><h3>当前文档</h3><strong>{document.name}</strong></div>
              <div><h3>引用目标</h3>{nodes("outgoing")}</div>
            </div>
          )}
          {page?.next_cursor && <small>仅显示部分关系，完整列表见文档引用。</small>}
          {activeBranch && <section className="studio-local-reference-branch" aria-label="两跳引用">
            <header>
              <h3>继续查看 · {activeBranch.location.document_title}</h3>
              <button type="button" onClick={() => setBranch(undefined)}>收起第二跳</button>
            </header>
            {!expanded && <p role="status">正在读取第二跳…</p>}
            {expanded?.error && <p role="alert">{expanded.error}</p>}
            {expanded?.page && <ul>
              {expanded.page.items.flatMap((item) => {
                const place = referenceLocation(item, item.direction === "incoming" ? "incoming" : "outgoing");
                if (!place || place.document_revision_id === document.revision_id) return [];
                return [<li key={item.reference_id}>
                  <button type="button" onClick={() => onOpen(place)}>
                    {[place.document_title, place.section_title].filter(Boolean).join(" / ")}
                  </button>
                </li>];
              })}
            </ul>}
          </section>}
        </section>
      )}
    </div>
  );
}
