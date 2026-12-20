import { GraphReplayExport } from "./BusinessGraphOfflineReplay";
import {
  lazy,
  Suspense,
  type FormEvent,
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  ArrowLeft,
  ArrowLeftRight,
  ChevronDown,
  Clock3,
  FileText,
  GitCompare,
  LayoutTemplate,
  Network,
  Plus,
  Search,
} from "lucide-react";
import { ApiError, api, bytes, date, mutation } from "../../web/src/api";
import { FileDownloadLink } from "./FileDownloadLink";
import BusinessGraphRestore from "./BusinessGraphRestore";
import { exactLocationUrl, type Route } from "./studioNavigation";
import { MarkdownReadingContext, RichMarkdown } from "./RichMarkdown";
import { DocumentArticleOutline, DocumentArticleTitle } from "./DocumentArticle";
import { DocumentBackToTop, DocumentReadingFooter } from "./DocumentReadingFooter";
import { mountReading } from "../../../packages/markdown-runtime/src/readingTools";
import { articleScrollRoot, scrollToDocumentSection } from "../../../packages/markdown-runtime/src/document-reading";
import type { HistoricalPackage } from "./HistoricalPrototype";
import type { GraphScenario } from "./businessGraph";
const HistoricalPrototype = lazy(() => import("./HistoricalPrototype"));
const HistoricalGraph = lazy(() => import("./BusinessGraphCanvas"));
import { associationDiff, comparisonGroups } from "./associationDiff";
import { VERSION_DOMAINS, VERSION_DOMAIN_LABELS, versionDomainLabel, type VersionDomain } from "./versionDomains";
import "./versionCenter.css";

const versionTabs = [
  ["history", "历史版本"],
  ["changes", "最近变更"],
  ["compare", "版本对比"],
] as const;
import "./versionComparison.css";
import { keepModalFocus } from "./dialogFocus";
import { FixedLibraryExport } from "./FixedLibraryExport";

type Commit = {
  commit_id: string;
  parent_id?: string;
  workspace_generation: number;
  active_document_package?: boolean;
  kind: string;
  created_at: string;
};
type Version = Partial<Commit> & {
  item_kind: "commit" | "release";
  storage_format: "legacy_manifest" | "state_root";
  release_id?: string;
  release_no?: string;
  name?: string;
  retained?: boolean;
  actor_id?: string;
  actor_name?: string;
  after_ref?: string | null;
  domain_counts?: Partial<Record<VersionDomain, number>>;
  new_stored_bytes?: number;
};
type History = {
  items: Version[];
  next_cursor?: string | null;
  next_before?: number | null;
  total?: number;
  domain_counts?: Partial<Record<VersionDomain, number>>;
  workspace_counts?: Partial<Record<VersionDomain, number>>;
  package_name?: string | null;
  partial_coverage?: boolean;
};
type RestoreResult = {
  commit_id?: string;
  no_op?: boolean;
  job_id?: string;
};
type Entry = {
  stable_id: string;
  title: string;
  revision_id: string;
  path: string;
};
type Document = {
  markdown: string;
  entity_revision_id: string;
  sections?: {
    entity_id: string; entity_revision_id: string; name: string; content: string;
    locator?: { startLine?: number; line_start?: number; headingEndLine?: number };
  }[];
  presentation?: { mode: "auto" | "standard" | "handbook" | "original" };
};
type ChangeSide = {
  title: string;
  target?: string;
  description?: string;
  applicability?: string;
  outcome?: string;
  exceptions?: string;
  source?: string;
  status?: string;
  basis?: string;
  excluded?: boolean;
  count?: number;
};
type ChangeKind = "added" | "modified" | "removed";
type Breakdown = Partial<Record<VersionDomain, Record<ChangeKind, number>>>;
type ComparisonSection = { document_id: string; section_revision_id: string };
type Change = {
  collection: string;
  stable_id: string;
  title?: string;
  entity_type?: string;
  object_kind?: string;
  domain?: VersionDomain;
  before_ref?: string;
  after_ref?: string;
  change_kind: ChangeKind;
  before_section?: ComparisonSection;
  after_section?: ComparisonSection;
  details?: { label?: string; changed_fields?: string[]; before?: ChangeSide; after?: ChangeSide };
};
type Comparison = {
  from?: { retained?: boolean } | null;
  items: Change[];
  total: number;
  next_offset?: number;
  domain_counts?: Partial<Record<VersionDomain, number>>;
  domain_breakdown?: Breakdown;
  unavailable_domains?: VersionDomain[];
  algorithm?: "state-tree-v1" | "legacy-selection-v1";
};
type ComparisonTask = { job_id: string; state: string; error?: string | null };
type ComparisonResponse = Comparison | ComparisonTask;
type Plan = {
  plan_id: string;
  fingerprint: string;
  changes: Record<string, number>;
  affected_references?: { revalidate?: number };
  affected_members?: Partial<Record<ChangeKind, number>>;
  expires_at: string;
  scope_kind: "project" | NonNullable<RestoreTarget["kind"]>;
  dependency_objects: number;
  dependency_bytes: number;
  no_op: boolean;
  workspace_generation: number;
  estimated_new_content_bytes: number;
};
type RestoreTarget = {
  object?: string;
  kind?: "document" | "prototype" | "document_package" | "graph";
};
type RestoreJob = {
  id: string;
  project_id: string;
  state: string;
  stage: string;
  progress: number;
  result?: RestoreResult;
  target?: RestoreTarget;
  error?: { message: string };
};
type RouteChange = (patch: Partial<Route>) => void;

const messages: Record<string, string> = {
  "workspace.initialize": "工作区基线",
  "workspace.update": "更新工作区",
  "workspace.document.save": "修改文档",
  "document.save": "修改文档",
  "document.presentation.update": "修改阅读设置",
  "material.activate": "更新资料组合",
  "material.trash.purge": "移除资料",
  "knowledge.property_schema.save": "修改属性定义",
  "knowledge.saved_view.save": "保存共享视图",
  "interactive.binding.save": "保存原型业务点关联",
  "graph.archive_legacy": "归档历史图谱",
  "graph.adopt": "接入关联图谱",
  "graph.update": "更新关联图谱",
  "graph.offline_replay": "重放图谱离线修订",
  "graph.gap_status": "记录图谱资料缺口",
  "restore.graph": "恢复关联图谱",
  "restore.project": "恢复项目",
  "restore.document": "恢复文档",
  "restore.prototype": "恢复原型包",
  "restore.document_package": "恢复资料包",
};
const collectionNames: Record<string, string> = {
  entities: "资料与章节",
  artifacts: "资源",
  relations: "关系",
  evidence: "证据",
  references: "引用",
  shared_views: "共享视图",
  properties: "属性定义",
  workspace: "工作区设置",
  material_trash: "资料状态",
  graphs: "业务图谱",
};
const changes = { added: "新增", modified: "修改", removed: "移除" };
const errorText = (error: unknown) =>
  error instanceof Error ? error.message : "操作未完成，请重试";
const itemId = (item: Version) => item.release_id || item.commit_id || "";
const itemTitle = (item: Version) =>
  item.name || messages[item.kind || ""] || "工作区变更";
const scopeQuery = (item: Version) =>
  new URLSearchParams(
    item.release_id
      ? { release_id: item.release_id }
      : { commit_id: item.commit_id || "" },
  ).toString();

const locator = (item: Version | undefined) =>
  item?.release_id ? "r." + item.release_id : item?.commit_id || "";
const byRelease = (value: string) =>
  value.startsWith("r.") ? value.slice(2) : "";
const exactQuery = (value: string) =>
  byRelease(value)
    ? "release_id=" + encodeURIComponent(byRelease(value))
    : "commit_id=" + encodeURIComponent(value);

function useRequest<T>(key: string, body?: string) {
  const [state, setState] = useState<{
    key: string;
    body?: string;
    value?: T;
    error?: string;
    errorStatus?: number;
  }>();
  useEffect(() => {
    if (!key) return;
    const signal = new AbortController();
    api<T>(key, {
      signal: signal.signal,
      ...(body && { method: "POST", body }),
    }).then(
      (value) => {
        if (!signal.signal.aborted) setState({ key, body, value });
      },
      (error) => {
        if (!signal.signal.aborted)
          setState({
            key,
            body,
            error: errorText(error),
            errorStatus: error instanceof ApiError ? error.status : undefined,
          });
      },
    );
    return () => signal.abort();
  }, [key, body]);
  return state?.key === key && state?.body === body ? state : undefined;
}

type PrototypeFile = {
  path: string;
  sha256: string;
  size_bytes: number;
};
type PrototypeFiles = {
  availability: "available" | "unavailable";
  unresolved_assets?: number;
  items: PrototypeFile[];
};
type PrototypeSide = { packageId: string; query: string };

function PrototypeFileList({
  base,
  before,
  after,
  compare = false,
  initiallyOpen = false,
}: {
  base: string;
  before?: PrototypeSide;
  after?: PrototypeSide;
  compare?: boolean;
  initiallyOpen?: boolean;
}) {
  const [open, setOpen] = useState(initiallyOpen);
  const [limit, setLimit] = useState(60);
  const address = (side?: PrototypeSide) =>
    side ? base + "/prototypes/" + encodeURIComponent(side.packageId) : "";
  const left = useRequest<PrototypeFiles>(
    open && before ? address(before) + "/files?" + before.query : "",
  );
  const right = useRequest<PrototypeFiles>(
    open && after ? address(after) + "/files?" + after.query : "",
  );
  const loading = (before && !left) || (after && !right);
  const error = left?.error || right?.error;
  const unavailable =
    left?.value?.availability === "unavailable" ||
    right?.value?.availability === "unavailable";
  const previous = new Map(left?.value?.items.map((file) => [file.path, file]));
  const current = new Map(right?.value?.items.map((file) => [file.path, file]));
  const paths = [...new Set([...previous.keys(), ...current.keys()])]
    .filter(
      (path) =>
        !compare || previous.get(path)?.sha256 !== current.get(path)?.sha256,
    )
    .sort((a, b) => a.localeCompare(b, "zh-CN"));
  const link = (side: PrototypeSide | undefined, path: string) =>
    address(side) +
    "/file?" +
    side?.query +
    "&" +
    new URLSearchParams({ path });
  return (
    <details
      className="version-file-list"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>{compare ? "原型文件变化" : "原型文件"}</summary>
      {open && !!left?.value?.unresolved_assets && (
        <p>
          基准版本有 {left.value.unresolved_assets} 项资源仅保存在原型原件中。
        </p>
      )}
      {open && !!right?.value?.unresolved_assets && (
        <p>
          {compare ? "比较版本" : "此版本"}有 {right.value.unresolved_assets}{" "}
          项资源仅保存在原型原件中。
        </p>
      )}
      {open &&
        (loading ? (
          <p role="status">正在读取文件清单…</p>
        ) : error ? (
          <p role="alert">{error}</p>
        ) : unavailable ? (
          <p>这个版本没有逐文件清单。可通过上方原型预览查看保存内容。</p>
        ) : !paths.length ? (
          <p>{compare ? "两个版本的文件一致。" : "此版本没有文件。"}</p>
        ) : (
          <>
            <ul>
              {paths.slice(0, limit).map((path) => {
                const old = previous.get(path);
                const file = current.get(path);
                return (
                  <li key={path}>
                    <span>{path}</span>
                    {compare && (
                      <small>
                        {old && file ? "修改" : old ? "移除" : "新增"}
                      </small>
                    )}
                    {old && before && (
                      <FileDownloadLink href={link(before, path)}>下载基准文件</FileDownloadLink>
                    )}
                    {file && after && (
                      <FileDownloadLink href={link(after, path)}>
                        {compare ? "下载比较文件" : "下载文件"}
                      </FileDownloadLink>
                    )}
                    {!compare && file && (
                      <small>{bytes(file.size_bytes)}</small>
                    )}
                  </li>
                );
              })}
            </ul>
            {limit < paths.length && (
              <button
                type="button"
                onClick={() => setLimit((value) => value + 60)}
              >
                加载更多文件
              </button>
            )}
          </>
        ))}
    </details>
  );
}

function Modal({
  title,
  onClose,
  children,
  focusHeading = false,
  className,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  focusHeading?: boolean;
  className?: string;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const opener =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    const current = dialog.current;
    current?.showModal();
    if (focusHeading) heading.current?.focus();
    return () => {
      current?.close();
      opener?.focus();
    };
  }, [focusHeading]);
  return (
    <dialog
      className={className ? "version-dialog " + className : "version-dialog"}
      ref={dialog}
      onKeyDown={keepModalFocus}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      aria-label={title}
    >
      <h2 ref={heading} tabIndex={focusHeading ? -1 : undefined}>{title}</h2>
      {children}
    </dialog>
  );
}

type TrashPage = { items: (Version & { deleted_at: string })[]; next_cursor?: string; can_restore: boolean };

function VersionTrash({ base, onClose, onRestore }: { base: string; onClose: () => void; onRestore: () => void }) {
  const [revision, reload] = useState(0);
  const [more, setMore] = useState<TrashPage>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const listing = useRequest<TrashPage>(base + "/versions/trash?refresh=" + revision);
  const page = more || listing?.value;
  const rows = [...(listing?.value?.items || []), ...(more?.items || [])];
  async function act(action: () => Promise<void>) {
    setLoading(true);
    setError("");
    try {
      await action();
    } catch (error) {
      setError(errorText(error));
    } finally {
      setLoading(false);
    }
  }
  return <Modal title="版本回收站" onClose={onClose} focusHeading>
    {!listing && <p role="status">正在读取版本回收站…</p>}
    {listing?.value && !rows.length && <p>没有已移除的命名版本。</p>}
    {(error || listing?.error) && <p role="alert">{error || listing?.error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!!rows.length && <ul className="version-trash-list">
      {rows.map((row) => <li key={row.release_id} className="version-actions">
        <div><strong>{itemTitle({ ...row, item_kind: "release" })}</strong>
          <p className="version-muted">移除于 {date(row.deleted_at)}</p></div>
        {page?.can_restore && <button type="button" disabled={loading} onClick={() => void act(async () => {
          await api(base + "/versions/" + encodeURIComponent(row.release_id!) + "/trash", mutation("POST", { deleted: false }));
          setNotice("已将「" + itemTitle({ ...row, item_kind: "release" }) + "」还原到版本列表。");
          setMore(undefined);
          reload((value) => value + 1);
          onRestore();
        })}>还原版本</button>}
      </li>)}
    </ul>}
    <div className="version-actions">
      {page?.next_cursor && <button type="button" disabled={loading} onClick={() => void act(async () => {
        const next = await api<TrashPage>(base + "/versions/trash?after=" + encodeURIComponent(page.next_cursor!));
        setMore({ ...next, items: [...(more?.items || []), ...next.items] });
      })}>加载更多</button>}
      {listing?.error && <button type="button" onClick={() => reload((value) => value + 1)}>重新加载</button>}
      <button type="button" onClick={onClose}>关闭</button>
    </div>
  </Modal>;
}

type ComparisonSide = {
  id: string;
  label: string;
  document?: Document;
};

function TextComparison({
  before,
  after,
  stableId,
  project,
}: {
  before: ComparisonSide;
  after: ComparisonSide;
  stableId: string;
  project: string;
}) {
  const [layout, setLayout] = useState<"unified" | "split" | "preview">(() =>
    window.matchMedia("(max-width: 736px)").matches ? "unified" : "split",
  );
  const [sectionId, setSectionId] = useState("");
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const [limit, setLimit] = useState(150);
  const leftSections = before.document?.sections ?? [];
  const rightSections = after.document?.sections ?? [];
  const sections = new Map(leftSections.map((section) => [section.entity_id, section.name]));
  for (const section of rightSections) sections.set(section.entity_id, section.name);

  function text(side: ComparisonSide) {
    if (!sectionId) return side.document?.markdown || "";
    return side.document?.sections?.find((section) => section.entity_id === sectionId)?.content || "";
  }

  const beforeText = text(before);
  const afterText = text(after);
  const result = useMemo(() => associationDiff(beforeText, afterText), [beforeText, afterText]);
  const groups = useMemo(() => comparisonGroups(result.lines), [result]);
  function chooseSection(id: string) {
    setSectionId(id);
    setLimit(150);
    setExpanded(new Set());
  }
  return (
    <div className="version-text-compare">
      <div className="version-compare-tools">
        <div className="version-compare-switch" role="group" aria-label="正文对比方式">
          {([
            ["unified", "统一差异"],
            ["split", "并排差异"],
            ["preview", "原文预览"],
          ] as const).map(([mode, label]) => (
            <button type="button" key={mode} aria-pressed={layout === mode} onClick={() => setLayout(mode)}>
              {label}
            </button>
          ))}
        </div>
        {!!sections.size && (
          <label className="version-field">
            <span>章节</span>
            <select aria-label="比较章节" value={sectionId} onChange={(event) => chooseSection(event.currentTarget.value)}>
              <option value="">全文</option>
              {[...sections].map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            </select>
          </label>
        )}
      </div>
      {layout === "preview" ? (
        <div className="version-compare-preview">
          {[before, after].map((side, index) => (
            <article key={index}>
              <header>{side.label}</header>
              {side.document && text(side) ? (
                <MarkdownReadingContext.Provider value={{
                  documents: [],
                  historicalVersion: {
                    projectId: project,
                    commitId: byRelease(side.id) ? undefined : side.id,
                    releaseId: byRelease(side.id) || undefined,
                  },
                }}>
                  <RichMarkdown documentId={stableId} revisionId={side.document.entity_revision_id}>
                    {text(side)}
                  </RichMarkdown>
                </MarkdownReadingContext.Provider>
              ) : <p>此版本没有所选内容。</p>}
            </article>
          ))}
        </div>
      ) : (
        <>
          <p className="version-compare-line-count">
            {result.added || result.removed
              ? <>新增 {result.added} 行 · 删除 {result.removed} 行</>
              : "所选正文一致。"}
          </p>
          <div className="version-diff" data-layout={layout}>
            <div className="version-diff-heading">
              <span>{before.label}</span>
              <span>{after.label}</span>
            </div>
            {groups.slice(0, limit).map((group) =>
              group.collapsed && !expanded.has(group.start) ? (
                <button
                  type="button"
                  key={group.start}
                  className="version-diff-fold"
                  onClick={() => setExpanded((items) => new Set([...items, group.start]))}
                >
                  展开 {group.end - group.start} 行未变化内容
                </button>
              ) : (
                <div key={group.start}>
                  {result.lines.slice(group.start, Math.min(group.end, group.start + limit)).map((line, index) => (
                    <div className="version-diff-row" key={index}>
                      {(layout === "split" || line.changed || line.after === undefined) && (
                        <code
                          data-side="before"
                          data-change={line.changed && line.before !== undefined ? "removed" : undefined}
                          hidden={layout === "unified" && line.before === undefined}
                        >
                          {line.changed && line.before !== undefined ? "− " : ""}{line.before}
                        </code>
                      )}
                      <code
                        data-side="after"
                        data-change={line.changed && line.after !== undefined ? "added" : undefined}
                        hidden={layout === "unified" && line.after === undefined}
                      >
                        {line.changed && line.after !== undefined ? "+ " : ""}{line.after}
                      </code>
                    </div>
                  ))}
                  {group.end - group.start > limit && (
                    <button type="button" onClick={() => setLimit((value) => value + 150)}>
                      继续展开内容
                    </button>
                  )}
                </div>
              ),
            )}
            {groups.length > limit && (
              <button type="button" onClick={() => setLimit((value) => value + 150)}>
                继续显示差异
              </button>
            )}
          </div>
          {result.coarse && <p>变化较多，按完整替换段落显示。</p>}
        </>
      )}
    </div>
  );
}

function comparisonDomain(item: Change): VersionDomain {
  if (item.domain) return item.domain;
  if (item.entity_type === "document") return "documents";
  if (item.object_kind === "prototype") return "prototypes";
  if (item.collection === "graphs") return "graphs";
  if (["references", "embeds"].includes(item.collection)) return "references";
  if (item.collection === "properties") return "properties";
  if (item.collection === "relations") return "relations";
  if (item.collection === "evidence") return "evidence";
  return "other";
}

const comparisonItemKey = (item: Change) => item.collection + "/" + item.stable_id;
const relationLabels: Record<string, string> = {
  supported_by_section: "原文依据",
  has_business_point: "操作与业务点",
  documents: "文档说明",
  references: "文档引用",
  renders: "页面与操作",
  contains: "包含",
  observed_during: "观察记录",
  confirmed_trigger: "确认触发",
  implements: "实现关系",
  handler_of: "处理逻辑",
  may_call: "可能调用",
  maps_to_sql: "对应查询",
  reads_table: "读取数据表",
  writes_table: "写入数据表",
};

function comparisonItemType(item: Change) {
  if (item.collection === "relations") return relationLabels[item.details?.label || item.title || ""] || "关联关系";
  return item.details?.label || versionDomainLabel(comparisonDomain(item));
}

function comparisonItemTitle(item: Change) {
  const side = item.details?.after || item.details?.before;
  if (side?.target) return side.title + " → " + side.target;
  if (side?.title) return side.title;
  if (item.collection === "relations") return comparisonItemType(item);
  if (item.collection === "artifacts" && item.title?.startsWith("prototype-points/")) return "原型业务点内容";
  return item.title || collectionNames[item.collection] || versionDomainLabel(comparisonDomain(item));
}

const changeKinds: ChangeKind[] = ["added", "modified", "removed"];

function ComparisonDomains({
  domain,
  counts,
  breakdown,
  unavailable,
  items,
  choose,
}: {
  domain?: VersionDomain;
  counts?: Partial<Record<VersionDomain, number>>;
  breakdown?: Breakdown;
  unavailable: VersionDomain[];
  items?: number;
  choose: (domain?: VersionDomain) => void;
}) {
  return (
    <div className="version-compare-domains" role="group" aria-label="比较对象类型">
      <table className="version-analysis-table" aria-label="按类型统计变化">
        <thead><tr><th scope="col">对象类型</th>{changeKinds.map((kind) =>
          <th scope="col" key={kind}>{changes[kind]}</th>
        )}<th scope="col">合计</th></tr></thead>
        <tbody>
          {([undefined, ...VERSION_DOMAINS]).map((kind) => {
            const amount = kind ? counts?.[kind] : items;
            const missing = !!kind && unavailable.includes(kind);
            const total = missing ? "不可比" : amount;
            return (
              <tr key={kind || "all"} data-selected={domain === kind}>
                <th scope="row">
                  <button type="button" aria-pressed={domain === kind}
                    aria-label={[versionDomainLabel(kind), total].filter((value) => value !== undefined).join(" ")}
                    onClick={() => choose(kind)}>
                    {versionDomainLabel(kind)}
                  </button>
                </th>
                {changeKinds.map((operation) => (
                  <td key={operation}>{!breakdown || missing ? "—" : kind
                    ? breakdown[kind]?.[operation] ?? "—"
                    : VERSION_DOMAINS.reduce((sum, type) => sum + (breakdown[type]?.[operation] ?? 0), 0)}</td>
                ))}
                <td>{total ?? "—"}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const relationBasis: Record<string, string> = {
  not_established: "尚未建立因果关系",
  temporal_association: "时间关联",
  static_potential: "静态分析",
  correlated_runtime: "运行轨迹关联",
};

function ChangeSideDetails({ title, side, available = true, markdown = false }: {
  title: string; side?: ChangeSide; available?: boolean; markdown?: boolean;
}) {
  return (
    <article>
      <header>{title}</header>
      {side ? (
        <dl className="version-change-facts">
          <dt>{side.target ? "来源" : "名称"}</dt><dd>{side.title}</dd>
          {side.target && <><dt>目标</dt><dd>{side.target}</dd></>}
          {(side.status || side.excluded) && <><dt>状态</dt><dd>{side.excluded ? "已排除" : side.status === "valid" ? "有效" : "待核验"}</dd></>}
          {side.basis && relationBasis[side.basis] && <><dt>关系依据</dt><dd>{relationBasis[side.basis]}</dd></>}
          {side.source && <><dt>原始资料</dt><dd>{side.source}</dd></>}
          {side.description && <><dt>{side.target ? "备注" : "内容"}</dt><dd>{markdown ? <RichMarkdown>{side.description}</RichMarkdown> : side.description}</dd></>}
          {side.applicability && <><dt>适用条件</dt><dd>{side.applicability}</dd></>}
          {side.outcome && <><dt>结果</dt><dd>{side.outcome}</dd></>}
          {side.exceptions && <><dt>例外</dt><dd>{side.exceptions}</dd></>}
          {side.count !== undefined && side.count > 1 && <><dt>同类关联</dt><dd>共 {side.count} 条，显示其中一条</dd></>}
        </dl>
      ) : <p className="version-muted">{available ? "这一侧没有该对象。" : "该侧历史内容已退出保留范围。"}</p>}
    </article>
  );
}

type ComparisonGraph = {
  stable_id?: string;
  graph_key: string;
  title: string;
  source_release_no?: string;
  scenarios?: GraphScenario[];
};

type GraphStructure = { key: string; label: string; detail: string };
type GraphStructureChange = {
  key: string;
  left?: GraphStructure;
  right?: GraphStructure;
  change: Change["change_kind"];
};

function graphStructure(graph?: ComparisonGraph) {
  const scenarios = graph?.scenarios || [];
  const qualify = (scene: GraphScenario, key: string, label: string, detail: string) => ({
    key: scene.key + "/" + key,
    label: scene.label + " · " + label,
    detail,
  });
  const join = (...parts: (string | undefined)[]) => parts.filter(Boolean).join(" · ");
  return {
    场景: scenarios.map((scene) => {
      const labels = new Map(scene.steps.map((step) => [step.key, step.label]));
      return {
        key: scene.key,
        label: scene.label,
        detail: join(scene.applicability, scene.main_path?.length
          ? "主流程 " + scene.main_path.map((step) => labels.get(step) || step).join(" → ") : undefined),
      };
    }),
    节点: scenarios.flatMap((scene) => scene.steps.map((step) =>
      qualify(scene, step.key, step.label, join(step.action, scene.modules.find((item) => item.key === step.module_key)?.label)),
    )),
    连线: scenarios.flatMap((scene) => {
      const steps = new Map(scene.steps.map((step) => [step.key, step.label]));
      const kinds = { next: "顺序", conditional: "条件", async: "异步", check: "检查", retry: "重试" };
      return scene.transitions.map((edge) => qualify(scene, edge.key,
        (steps.get(edge.from_step) || "节点") + " → " + (steps.get(edge.to_step) || "节点"),
        join(kinds[edge.kind], edge.condition, edge.outcome)));
    }),
    资料缺口: scenarios.flatMap((scene) => scene.gaps.map((gap) =>
      qualify(scene, gap.key || gap.target_key + "/" + gap.question,
        gap.question, join(gap.status, gap.missing_evidence)),
    )),
    证据: scenarios.flatMap((scene) => scene.evidence.map((item) =>
      qualify(scene, item.key, item.document_label + " / " + item.label, item.claim),
    )),
    数据: scenarios.flatMap((scene) => scene.effects.map((effect) =>
      qualify(scene, effect.key, scene.data_objects.find((item) => item.key === effect.object_key)?.label || "数据",
        join(effect.timing, effect.condition, effect.before, effect.after)),
    )),
    影响范围: scenarios.flatMap((scene) => (scene.impacts || []).map((impact) =>
      qualify(scene, impact.key, impact.label, join(impact.target_label, impact.condition, impact.basis, impact.timing, impact.status)),
    )),
  };
}

function GraphChangeGroup({ label, rows }: { label: string; rows: GraphStructureChange[] }) {
  const [open, setOpen] = useState(false);
  const [limit, setLimit] = useState(40);
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>{label}变化 · {rows.length} 项</summary>
      {open && (rows.length ? (
        <>
          <ul>
            {rows.slice(0, limit).map(({ key, left, right, change }) => (
              <li key={key}>
                <span data-change-kind={change}>{changes[change]}</span>
                {left && <span>{left.label}{left.detail && <> · {left.detail}</>}</span>}
                {left && right && <span aria-label="变更为"> → </span>}
                {right && <span>{right.label}{right.detail && <> · {right.detail}</>}</span>}
              </li>
            ))}
          </ul>
          {rows.length > limit && (
            <button type="button" onClick={() => setLimit((value) => value + 40)}>显示更多{label}变化</button>
          )}
        </>
      ) : <p>{label}一致。</p>)}
    </details>
  );
}

function GraphStructureChanges({ before, after }: { before?: ComparisonGraph; after?: ComparisonGraph }) {
  const old = graphStructure(before);
  const next = graphStructure(after);
  const compareGroup = (previous: GraphStructure[], current: GraphStructure[]) => {
    const beforeByKey = new Map(previous.map((row) => [row.key, row]));
    const afterByKey = new Map(current.map((row) => [row.key, row]));
    return [...new Set([...beforeByKey.keys(), ...afterByKey.keys()])].flatMap((key) => {
      const left = beforeByKey.get(key);
      const right = afterByKey.get(key);
      if (left && right && left.label === right.label && left.detail === right.detail) return [];
      const change = left ? (right ? "modified" : "removed") : "added";
      return [{ key, left, right, change }] as const;
    });
  };
  return (
    <section className="version-graph-changes" aria-label="图谱结构变化">
      {(Object.keys(old) as (keyof typeof old)[]).map((group) => (
        <GraphChangeGroup key={group} label={group} rows={compareGroup(old[group], next[group])} />
      ))}
    </section>
  );
}

function GraphComparison({
  base, item, from, to, fromLabel, toLabel, previousAvailable, preview = false,
}: {
  base: string;
  item: Change;
  from: string;
  to: string;
  fromLabel: string;
  toLabel: string;
  previousAvailable: boolean;
  preview?: boolean;
}) {
  const canReadBefore = !!item.before_ref && previousAvailable;
  const [showPreview, setShowPreview] = useState(preview);
  const [scenario, setScenario] = useState("");
  const [selection, setSelection] = useState({ step: "", edge: "" });
  const path = (version: string) => base + "/graphs?" + exactQuery(version)
    + "&graph_id=" + encodeURIComponent(item.stable_id);
  const left = useRequest<{ items: ComparisonGraph[] }>(canReadBefore ? path(from) : "");
  const right = useRequest<{ items: ComparisonGraph[] }>(item.after_ref ? path(to) : "");
  const find = (list: ComparisonGraph[] | undefined, version: string) =>
    list?.find((entry) => entry.stable_id === item.stable_id ||
      (!entry.stable_id && byRelease(version) + "/" + entry.graph_key === item.stable_id));
  const before = find(left?.value?.items, from);
  const after = find(right?.value?.items, to);
  const scenes = new Map(
    [...(after?.scenarios || []), ...(before?.scenarios || [])].map((scene) => [scene.key, scene.label]),
  );
  const shared = after?.scenarios?.find((scene) => before?.scenarios?.some((entry) => entry.key === scene.key));
  const sceneKey = scenario || shared?.key || scenes.keys().next().value || "";
  const missing = (!!item.before_ref && (!previousAvailable || !before?.scenarios)) ||
    (!!item.after_ref && !after?.scenarios);
  if ((canReadBefore && !left) || (item.after_ref && !right)) return <p role="status">正在读取图谱版本…</p>;
  return (
    <>
      <div className="version-compare-switch" role="group" aria-label="图谱对比方式">
        <button type="button" aria-pressed={!showPreview} onClick={() => setShowPreview(false)}>结构差异</button>
        <button type="button" aria-pressed={showPreview} onClick={() => setShowPreview(true)}>图谱预览</button>
        {showPreview && scenes.size > 1 && <label className="version-field">
          <span>阅读场景</span>
          <select value={sceneKey} onChange={(event) => {
            setScenario(event.currentTarget.value);
            setSelection({ step: "", edge: "" });
          }}>
            {[...scenes].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </label>}
      </div>
      {!showPreview ? (
        left?.error || right?.error ? <p role="alert">{left?.error || right?.error}</p>
          : missing ? <p>有一侧缺少可读取的图谱快照。可切换到图谱预览查看可用内容。</p>
          : <GraphStructureChanges before={before} after={after} />
      ) : (
        <div className="version-compare-preview version-compare-graph-preview">
          {([
            { graph: before, label: fromLabel, includes: !!item.before_ref, available: previousAvailable, error: left?.error },
            { graph: after, label: toLabel, includes: !!item.after_ref, available: true, error: right?.error },
          ]).map(({ graph, label, includes, available, error }, index) => {
            const scene = graph?.scenarios?.find((entry) => entry.key === sceneKey);
            return <article key={index} aria-label={index === 0 ? "变更前图谱" : "变更后图谱"}>
              <header><h3>{label}</h3>{graph && <small>{graph.title}</small>}</header>
              {error ? <p role="alert">{error}</p> : !available ? <p>此版本内容已退出保留范围。</p>
                : !includes ? <p>此版本未包含该图谱。</p>
                : !graph?.scenarios?.length ? <p>此版本没有可读取的图谱快照。</p>
                : !scene ? <p>此版本没有「{scenes.get(sceneKey)}」场景。</p> : (
                  <Suspense fallback={<p role="status">正在绘制图谱…</p>}>
                    <HistoricalGraph key={scene.key} scene={scene} stepKey={selection.step} edgeKey={selection.edge}
                      impactKey="" effectKey="" showImpacts={false}
                      onSelectStep={(step) => setSelection({ step, edge: "" })}
                      onSelectEdge={(edge) => setSelection({ step: "", edge })} />
                  </Suspense>
                )}
            </article>;
          })}
        </div>
      )}
    </>
  );
}

function PrototypeComparison({
  base, item, from, to, fromLabel, toLabel, project, account, previousAvailable, preview = false,
}: {
  base: string;
  item: Change;
  from: string;
  to: string;
  fromLabel: string;
  toLabel: string;
  project: string;
  account: string;
  previousAvailable: boolean;
  preview?: boolean;
}) {
  const [showPreview, setShowPreview] = useState(preview);
  const left = useRequest<{ items: HistoricalPackage[] }>(
    item.before_ref && previousAvailable ? base + "/prototypes?" + exactQuery(from) : "",
  );
  const right = useRequest<{ items: HistoricalPackage[] }>(
    item.after_ref ? base + "/prototypes?" + exactQuery(to) : "",
  );
  const leftPack = left?.value?.items.find((entry) => entry.package_key === item.stable_id);
  const rightPack = right?.value?.items.find((entry) => entry.package_key === item.stable_id);
  const loading = (item.before_ref && previousAvailable && !left) || (item.after_ref && !right);
  if (left?.error || right?.error) return <p role="alert">{left?.error || right?.error}</p>;
  if (loading) return <p role="status">正在读取原型版本…</p>;
  return (
    <>
      <div className="version-compare-switch" role="group" aria-label="原型对比方式">
        <button type="button" aria-pressed={!showPreview} onClick={() => setShowPreview(false)}>文件变化</button>
        <button type="button" aria-pressed={showPreview} onClick={() => setShowPreview(true)}>原型预览</button>
      </div>
      {showPreview ? (
        <div className="version-side-by-side">
          {([
            [from, leftPack, fromLabel, item.before_ref, previousAvailable],
            [to, rightPack, toLabel, item.after_ref, true],
          ] as const).map(([id, pack, label, present, available]) => (
            <section key={label + id}>
              <h3>{label}</h3>
              {!available ? <p>此版本内容已退出保留范围。</p> : pack ? (
                <Suspense fallback={<p role="status">正在载入原型…</p>}>
                  <HistoricalPrototype
                    key={id + pack.id}
                    base={base}
                    project={project}
                    account={account}
                    query={exactQuery(id)}
                    pack={pack}
                  />
                </Suspense>
              ) : (
                <p>{present ? "此版本的原型包不可读。" : "此版本未包含该原型包。"}</p>
              )}
            </section>
          ))}
        </div>
      ) : previousAvailable && (!item.before_ref || leftPack) && (!item.after_ref || rightPack) ? (
        <PrototypeFileList
          base={base}
          before={leftPack && { packageId: leftPack.id, query: exactQuery(from) }}
          after={rightPack && { packageId: rightPack.id, query: exactQuery(to) }}
          compare
          initiallyOpen
        />
      ) : (
        <p>有一侧无法读取完整原型文件清单，可切换到原型预览查看仍可读取的一侧。</p>
      )}
    </>
  );
}

const COMPARISON_PAGE_SIZE = 50;
const comparisonPageOffset = (index: number) => Math.floor(index / COMPARISON_PAGE_SIZE) * COMPARISON_PAGE_SIZE;

function PackageSectionComparison({ base, active, from, to, fromLabel, toLabel, project }: {
  base: string;
  active: Change;
  from: string;
  to: string;
  fromLabel: string;
  toLabel: string;
  project: string;
}) {
  type Excerpt = { markdown: string; document_revision_id: string; next_offset?: number };
  const excerpt = (section: ComparisonSection | undefined, version: string) => section
    ? base + "/documents/" + encodeURIComponent(section.document_id) + "/excerpt?" + exactQuery(version)
      + "&section_revision_id=" + encodeURIComponent(section.section_revision_id)
    : "";
  const before = useRequest<Excerpt>(excerpt(active.before_section, from));
  const after = useRequest<Excerpt>(excerpt(active.after_section, to));
  const error = before?.error || after?.error;
  if (error) return <p role="alert">{error}</p>;
  if (active.before_section && !before?.value || active.after_section && !after?.value) {
    return <p role="status">正在读取两侧章节…</p>;
  }
  const document = (value?: Excerpt) => value
    ? { markdown: value.markdown, entity_revision_id: value.document_revision_id } : undefined;
  return <>
    {(before?.value?.next_offset || after?.value?.next_offset) && <p className="version-muted">这里显示章节开头。可在历史阅读中查看完整原文。</p>}
    <TextComparison stableId={active.after_section?.document_id || active.before_section!.document_id}
      project={project} before={{ id: from, label: fromLabel, document: document(before?.value) }}
      after={{ id: to, label: toLabel, document: document(after?.value) }} />
  </>;
}

function VersionDifference({
  base, item, from, to, fromLabel, toLabel, project, account, previousAvailable, preview = false,
}: {
  base: string;
  item: Change;
  from: string;
  to: string;
  fromLabel: string;
  toLabel: string;
  project: string;
  account: string;
  previousAvailable: boolean;
  preview?: boolean;
}) {
  const isDocument = item.collection === "entities" && item.entity_type === "document";
  const url = isDocument ? base + "/documents/" + encodeURIComponent(item.stable_id) : "";
  const left = useRequest<Document>(url && item.before_ref && previousAvailable ? url + "?" + exactQuery(from) : "");
  const right = useRequest<Document>(url && item.after_ref ? url + "?" + exactQuery(to) : "");
  if (isDocument) {
    if ((item.before_ref && previousAvailable && !left) || (item.after_ref && !right))
      return <p role="status">正在读取两侧原文…</p>;
    if (left?.error || right?.error || (item.before_ref && !previousAvailable)) return (
      <div className="version-compare-preview">
        {[
          { label: fromLabel, side: left, unavailable: !previousAvailable },
          { label: toLabel, side: right, unavailable: false },
        ].map(({ label, side, unavailable }, index) => (
          <article key={index}>
            <header>{label}</header>
            {side?.error ? <p role="alert">{side.error}</p>
              : unavailable ? <p>此版本内容已退出保留范围。</p>
              : side?.value ? <pre className="version-compare-source">{side.value.markdown}</pre>
              : <p>此版本未包含该文档。</p>}
          </article>
        ))}
      </div>
    );
    return <>
      {!!item.details?.changed_fields?.length && <p className="version-muted">变更字段 · {item.details.changed_fields.join("、")}</p>}
      <TextComparison stableId={item.stable_id} project={project}
        before={{ id: from, label: fromLabel, document: left?.value }}
        after={{ id: to, label: toLabel, document: right?.value }} />
    </>;
  }
  if (item.before_section || item.after_section)
    return <PackageSectionComparison {...{ base, active: item, from, to, fromLabel, toLabel, project }} />;
  if (item.object_kind === "prototype")
    return <PrototypeComparison {...{ base, item, from, to, fromLabel, toLabel, project, account, previousAvailable, preview }} />;
  if (item.collection === "graphs")
    return <GraphComparison {...{ base, item, from, to, fromLabel, toLabel, previousAvailable, preview }} />;
  if (item.details) return <>
    {!!item.details.changed_fields?.length && <p>变更字段 · {item.details.changed_fields.join("、")}</p>}
    <div className="version-compare-preview">
      <ChangeSideDetails title={fromLabel} side={item.details.before} available={previousAvailable}
        markdown={comparisonDomain(item) === "prototype_points"} />
      <ChangeSideDetails title={toLabel} side={item.details.after} markdown={comparisonDomain(item) === "prototype_points"} />
    </div>
  </>;
  return <p className="version-muted">该对象只有{changes[item.change_kind]}记录，未保存可预览的内容。</p>;
}

function VersionComparison({
  base,
  from,
  to,
  selectObject,
  project,
  account,
  parent = false,
  packageId,
  summary = false,
  onCompare,
  onPosition,
  fromLabel = "基准版本",
  toLabel = "比较版本",
  initialDomain,
  initialOffset = 0,
}: {
  base: string;
  from: string;
  to: string;
  selectObject?: string;
  project: string;
  account: string;
  parent?: boolean;
  packageId?: string;
  summary?: boolean;
  onCompare?: (stableId?: string, domain?: VersionDomain, offset?: number) => void;
  onPosition?: (stableId: string | undefined, domain: VersionDomain | undefined, offset: number) => void;
  fromLabel?: string;
  toLabel?: string;
  initialDomain?: VersionDomain;
  initialOffset?: number;
}) {
  const limit = summary ? 10 : COMPARISON_PAGE_SIZE;
  const [localOffset, setOffset] = useState(initialOffset);
  const [localDomain, setDomain] = useState(initialDomain);
  const offset = onPosition ? initialOffset : localOffset;
  const domain = onPosition ? initialDomain : localDomain;
  const [selected, setSelected] = useState("");
  const [preview, setPreview] = useState<{ item: Change; offset: number }>();
  const [showAll, setShowAll] = useState(false);
  const [retry, setRetry] = useState(0);
  const [cancellation, setCancellation] = useState<{ job: string; requested: boolean; error?: string }>();
  const detailRegion = useRef<HTMLElement>(null);
  const paging = new URLSearchParams({ offset: String(offset), limit: String(limit), ...(domain ? { domain } : {}) });
  const response = useRequest<ComparisonResponse>(
    from && to
      ? parent
        ? base + "/commits/" + encodeURIComponent(to) + "/changes?" + paging + (retry ? "&retry=" + retry : "")
        : base + "/comparisons" + (retry ? "?retry=" + retry : "")
      : "",
    parent
      ? undefined
      : JSON.stringify({
          ...(byRelease(from) ? { from_release: byRelease(from) } : { from_commit: from }),
          ...(byRelease(to) ? { to_release: byRelease(to) } : { to_commit: to }),
          offset, limit,
          ...(domain ? { domain } : {}),
          ...(packageId ? { package_id: packageId } : {}),
        }),
  );
  const initial = response?.value;
  const task = initial && "job_id" in initial ? initial : undefined;
  const job = task?.job_id || "";
  const cancelRequest = cancellation?.job === job ? cancellation : undefined;
  const pollPath = job ? base + "/comparisons/" + encodeURIComponent(job) + "?" + paging : "";
  const [comparison, setComparison] = useState<{ path: string; detail?: Comparison; error?: string }>();
  useEffect(() => {
    if (!pollPath) return;
    const request = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const value = await api<ComparisonResponse>(pollPath, { signal: request.signal });
        if (request.signal.aborted) return;
        if (!("job_id" in value)) {
          setComparison({ path: pollPath, detail: value });
        } else if (value.state === "failed" || value.state === "cancelled") {
          setComparison({ path: pollPath, error: value.error || "版本对比已结束，请重试。" });
        } else {
          timer = setTimeout(poll, 750);
        }
      } catch (error) {
        if (!request.signal.aborted) setComparison({ path: pollPath, error: errorText(error) });
      }
    }
    void poll();
    return () => {
      request.abort();
      clearTimeout(timer);
    };
  }, [pollPath, retry]);
  const polled = pollPath && comparison?.path === pollPath ? comparison : undefined;
  const detail = initial && "items" in initial ? initial : polled?.detail;
  const previousAvailable = detail?.from?.retained !== false;
  const items = detail?.items || [];
  const requested = items.find((item) =>
    item.stable_id === selectObject ||
    (comparisonDomain(item) === "graphs" && item.stable_id.replace("/", "_") === selectObject),
  );
  // An object-history entry can specify a graph family by key. Resolve it
  // only if the complete graph result is visible and has a unique variant.
  const graphFamily = !requested && selectObject && domain === "graphs" && offset === 0 && detail?.total === items.length
    ? items.filter((item) => item.stable_id.split("/").at(-1) === selectObject)
    : [];
  const active = summary ? undefined : selected
    ? items.find((item) => comparisonItemKey(item) === selected)
    : selectObject
      ? requested || (graphFamily.length === 1 ? graphFamily[0] : undefined)
      : packageId ? undefined : items.find((item) => ["documents", "prototypes", "graphs"].includes(comparisonDomain(item)))
        || items.find((item) => item.entity_type === "business_point") || items[0];
  const summaryRows = summary ? items.map((item, index) => ({
    item,
    index,
    primary: ["documents", "prototypes", "graphs"].includes(comparisonDomain(item)),
  })).sort((before, after) => Number(after.primary) - Number(before.primary)) : [];
  const error = response?.error || polled?.error;
  const pair = base + ":" + from + ":" + to + ":" + (packageId || "");
  const [known, setKnown] = useState<{
    pair: string;
    counts?: Partial<Record<VersionDomain, number>>;
    unavailable?: VersionDomain[];
    breakdown?: Breakdown;
  }>();
  useEffect(() => {
    if (detail) setKnown({ pair, counts: detail.domain_counts, unavailable: detail.unavailable_domains,
      breakdown: detail.domain_breakdown });
  }, [detail, pair]);
  const counts = detail?.domain_counts ?? (known?.pair === pair ? known.counts : undefined);
  const unavailable = detail?.unavailable_domains ?? (known?.pair === pair ? known.unavailable : undefined) ?? [];
  const total = counts ? VERSION_DOMAINS.reduce((sum, kind) => sum + (counts[kind] ?? 0), 0)
    : !domain ? detail?.total : undefined;
  const breakdown = detail?.domain_breakdown ?? (known?.pair === pair ? known.breakdown : undefined);
  const showOverview = !showAll && !domain && !selectObject && offset === 0 && !!counts
    && !!total && total > limit && !counts.documents && !counts.prototypes && !counts.graphs;
  function selectDomain(kind?: VersionDomain) {
    if (onPosition) {
      onPosition(undefined, kind, 0);
      return;
    }
    setOffset(0);
    setSelected("");
    setDomain(kind);
  }
  function page(next: number) {
    if (onPosition) {
      onPosition(undefined, domain, next);
      return;
    }
    setOffset(next);
    setSelected("");
  }
  function chooseObject(item: Change) {
    if (onPosition) {
      if (item !== active || !selectObject) onPosition(item.stable_id, domain, offset);
    } else {
      setSelected(comparisonItemKey(item));
    }
    if (window.matchMedia("(max-width: 820px)").matches) {
      detailRegion.current?.scrollIntoView({ block: "start" });
      detailRegion.current?.focus({ preventScroll: true });
    }
  }
  async function cancelComparison() {
    if (!job || cancelRequest?.requested) return;
    setCancellation({ job, requested: true });
    try {
      await api(
        "/jobs/" + encodeURIComponent(job) + "/cancel?project_id=" + encodeURIComponent(project),
        mutation("POST", {}),
      );
    } catch (failure) {
      setCancellation({ job, requested: false, error: errorText(failure) });
    }
  }
  if (!from || !to) return <p className="version-empty">选择基准版本和比较版本后查看差异。</p>;
  const pageControls = detail && (offset > 0 || detail.next_offset != null) ? (
    <div className="version-compare-pages version-actions">
      {offset > 0 && <button type="button" onClick={() => page(Math.max(0, offset - limit))}>上一批</button>}
      {offset > 0 && !items.length && <button type="button" onClick={() => page(0)}>返回第一页</button>}
      {!!items.length && <span>{offset + 1}–{offset + items.length} / {detail.total}</span>}
      {detail.next_offset != null && <button type="button" onClick={() => page(detail.next_offset!)}>下一批</button>}
    </div>
  ) : null;
  const statistics = <ComparisonDomains {...{ domain, counts, breakdown, unavailable }} items={total} choose={selectDomain} />;
  const categoryFilter = (
    <div className="version-result-tools">
      <label className="version-field">
        <span>对象类型</span>
        <select aria-label="筛选变化对象类型" value={domain || ""} onChange={(event) =>
          selectDomain(VERSION_DOMAINS.find((kind) => kind === event.currentTarget.value))}>
          <option value="">全部对象{total === undefined ? "" : " · " + total}</option>
          {VERSION_DOMAINS.map((kind) => <option key={kind} value={kind}>
            {versionDomainLabel(kind)}{unavailable.includes(kind) ? " · 不可比" : counts ? " · " + (counts[kind] ?? 0) : ""}
          </option>)}
        </select>
      </label>
      {!showOverview && (
        <details className="version-breakdown">
          <summary>分类统计</summary>
          {statistics}
        </details>
      )}
      {summary && onCompare && !!detail?.total && (
        <button type="button" onClick={() => onCompare(undefined, domain, comparisonPageOffset(offset))}>打开完整对比</button>
      )}
    </div>
  );
  const emptyMessage = domain && unavailable.includes(domain)
    ? "旧版本缺少可核验的" + versionDomainLabel(domain) + "，无法比较。"
    : selectObject && !summary ? "未在本页找到指定对象的变化。"
      : offset > 0 ? "此页没有变化。"
        : domain && total !== 0 ? "两个版本中的" + versionDomainLabel(domain) + "一致。"
          : unavailable.length ? "可比较的对象一致。未保留数据的类型不计入对比。"
            : summary && !parent ? "当前内容与基准版本一致。" : "两侧资料一致。";
  const resultStatus = error ? (
    <div className="version-actions">
      <p role="alert">{error}</p>
      <button type="button" onClick={() => { setComparison(undefined); setRetry((value) => value + 1); }}>重试对比</button>
    </div>
  ) : !detail ? (
    <div className="version-actions">
      <p role="status">
        {cancelRequest?.requested || task?.state === "cancelling"
          ? "正在取消比较…"
          : job ? "正在后台计算版本差异…" : "正在比较版本…"}
      </p>
      {task && ["queued", "running", "retry_wait"].includes(task.state) && (
        <button type="button" disabled={cancelRequest?.requested} onClick={() => void cancelComparison()}>
          取消比较
        </button>
      )}
      {cancelRequest?.error && <p role="alert">{cancelRequest.error}</p>}
    </div>
  ) : undefined;
  return (
    <section className={"version-compare-view" + (summary ? " version-compare-summary" : "")} aria-label={summary ? "变化概览" : "版本差异"}>
      {summary && categoryFilter}
      {summary ? resultStatus || (
        showOverview ? (
          <div className="version-overview-message">
            {statistics}
            <button type="button" onClick={() => setShowAll(true)}>查看全部明细</button>
          </div>
        ) : !items.length ? <><p className="version-empty">{emptyMessage}</p>{pageControls}</> : (
        <>
          <table className="version-analysis-table version-change-overview" aria-label="版本变化明细">
            <thead><tr><th scope="col">对象</th><th scope="col">变化</th>
              {onCompare && <th scope="col">详情</th>}</tr></thead>
            <tbody>{summaryRows.map(({ item, index }) => (
              <tr key={comparisonItemKey(item)}>
                <td><strong>{comparisonItemTitle(item)}</strong><small>{comparisonItemType(item)}</small></td>
                <td><small data-change-kind={item.change_kind}>{changes[item.change_kind]}</small></td>
                {onCompare && <td><button type="button"
                  aria-label={"查看差异 · " + comparisonItemTitle(item)}
                  aria-haspopup="dialog"
                  onClick={(event) => {
                    event.currentTarget.focus({ preventScroll: true });
                    setPreview({ item, offset: comparisonPageOffset(offset + index) });
                  }}
                >查看差异</button></td>}
              </tr>
            ))}</tbody>
          </table>
          {pageControls}
        </>
        )
      ) : (
        <div className="version-split-layout version-compare-workspace">
          <section className="version-pane version-object-pane" aria-labelledby="version-object-list-title">
            <header className="version-pane-heading">
              <h2 id="version-object-list-title">变化对象</h2>
              {detail && <span>{detail.total} 项</span>}
            </header>
            {categoryFilter}
            {!showOverview && !!items.length && <div className="version-change-list">
            <table className="version-analysis-table version-object-table" aria-label="变化对象">
              <thead><tr><th scope="col">对象</th><th scope="col">变化</th></tr></thead>
              <tbody>{items.map((item) => (
                <tr key={comparisonItemKey(item)} data-selected={item === active}
                  onClick={(event) => { if (!(event.target as Element).closest("button")) chooseObject(item); }}>
                  <td><button type="button" aria-pressed={item === active} onClick={() => chooseObject(item)}>
                    <strong title={comparisonItemTitle(item)}>{comparisonItemTitle(item)}</strong>
                    <small>{comparisonItemType(item)}</small>
                  </button></td>
                  <td><small data-change-kind={item.change_kind}>{changes[item.change_kind]}</small></td>
                </tr>
              ))}</tbody>
            </table>
            </div>}
            {!showOverview && pageControls}
          </section>
          <section className="version-pane version-detail" aria-label="差异详情" ref={detailRegion} tabIndex={-1}>
            {!previousAvailable && <p className="version-compare-previous">父记录内容已退出保留范围。仍可查看比较版本中可读取的内容。</p>}
            {resultStatus ? (
              <><h2>差异详情</h2>{resultStatus}</>
            ) : showOverview ? (
              <div className="version-overview-message">
                <h2>变更统计</h2>
                <p className="version-muted">选择有变化的类型，查看对应对象。</p>
                {statistics}
                <button type="button" onClick={() => setShowAll(true)}>查看全部明细</button>
              </div>
            ) : !items.length ? (
              <><h2>差异详情</h2><p className="version-empty">{emptyMessage}</p></>
            ) : !active ? (
              <p role="status">{selectObject ? "未在本页找到指定对象的变化。可以翻页，或从列表选择要查看的对象。"
                : "选择篇目或章节，查看两侧差异。"}</p>
            ) : (

              <>
                <div className="version-compare-detail-heading">
                  <h2>{comparisonItemTitle(active)}</h2>
                  <small data-change-kind={active.change_kind}>{changes[active.change_kind]}</small>
                </div>
                <VersionDifference key={comparisonItemKey(active)}
                  {...{ base, item: active, from, to, fromLabel, toLabel, project, account, previousAvailable }} />
              </>
            )}
          </section>
        </div>
      )}
      {preview && <Modal title={comparisonItemTitle(preview.item)} focusHeading
        className="version-difference-dialog" onClose={() => setPreview(undefined)}>
        <div className="version-difference-toolbar">
          <span className="version-muted">{comparisonItemType(preview.item)} · {changes[preview.item.change_kind]}</span>
          <div className="version-actions">
            <button type="button" onClick={() => {
              setPreview(undefined);
              onCompare?.(preview.item.stable_id, domain, preview.offset);
            }}>打开完整对比</button>
            <button type="button" onClick={() => setPreview(undefined)}>关闭预览</button>
          </div>
        </div>
        <VersionDifference key={comparisonItemKey(preview.item)} preview
          {...{ base, item: preview.item, from, to, fromLabel, toLabel, project, account, previousAvailable }} />
      </Modal>}
    </section>
  );
}

function HistoricalQuestion({
  base,
  item,
  retrievalMode,
  onDocument,
}: {
  base: string;
  item: Version;
  retrievalMode: "keyword" | "hybrid";
  onDocument: (stableId: string) => void;
}) {
  const [question, setQuestion] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<{
    answer: string;
    sources: { revision_id: string; document_id: string; title: string }[];
  }>();

  async function answer(event: FormEvent) {
    event.preventDefault();
    if (pending || !question.trim()) return;
    setPending(true);
    setError("");
    setResult(undefined);
    try {
      setResult(
        await api(
          base + "/answer",
          mutation("POST", {
            question: question.trim(),
            retrieval_mode: retrievalMode,
            ...(item.release_id
              ? { release_id: item.release_id }
              : { commit_id: item.commit_id }),
          }),
        ),
      );
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setPending(false);
    }
  }

  return (
    <details>
      <summary>按此版本提问</summary>
      <form
        className="version-actions"
        onSubmit={(event) => void answer(event)}
      >
        <textarea
          aria-label="向此版本提问"
          maxLength={2000}
          required
          value={question}
          onChange={(event) => setQuestion(event.currentTarget.value)}
        />
        <button type="submit" disabled={pending || !question.trim()}>
          发送
        </button>
      </form>
      {pending && <p role="status">正在核对原文并生成回答…</p>}
      {error && <p role="alert">{error}</p>}
      {result && (
        <div>
          <p style={{ whiteSpace: "pre-wrap" }}>{result.answer}</p>
          {result.sources.map((source) => (
            <button
              type="button"
              key={source.revision_id}
              onClick={() => onDocument(source.document_id)}
            >
              查看原文 · {source.title}
            </button>
          ))}
        </div>
      )}
    </details>
  );
}

function InitialVersionDocuments({
  base,
  item,
  onOpen,
}: {
  base: string;
  item: Version;
  onOpen: (stableId: string) => void;
}) {
  const catalog = useRequest<Entry[]>(base + "/documents?" + scopeQuery(item));
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState(0);
  const term = filter.trim().toLocaleLowerCase();
  const entries = catalog?.value?.filter((entry) =>
    !term || [entry.title, entry.path].some((value) => value?.toLocaleLowerCase().includes(term)));
  const pageSize = 10;
  const start = page * pageSize;
  return (
    <section className="version-record-summary version-initial-documents" aria-label="此版本的文档">
      <header className="version-pane-heading">
        <h3>此版本的文档</h3>
        {catalog?.value && <span>{catalog.value.length} 篇</span>}
      </header>
      {catalog?.error && <p role="alert">{catalog.error}</p>}
      {!catalog && <p role="status">正在读取此版本的文档目录…</p>}
      {catalog?.value && (
        <>
          <input type="search" aria-label="搜索此版本的文档" placeholder="按文档名或路径筛选"
            value={filter} onChange={(event) => {
              setFilter(event.currentTarget.value);
              setPage(0);
            }} />
          {entries?.length ? (
            <ul>
              {entries.slice(start, start + pageSize).map((entry) => (
                <li key={entry.stable_id}>
                  <button type="button" onClick={() => onOpen(entry.stable_id)}>
                    <strong>{entry.title}</strong>
                    {entry.path && <small>{entry.path}</small>}
                  </button>
                </li>
              ))}
            </ul>
          ) : <p className="version-empty">{term ? "没有匹配的文档。" : "此版本没有可阅读的文档。"}</p>}
          {entries && entries.length > pageSize && (
            <nav className="version-actions" aria-label="此版本文档分页">
              <button type="button" disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</button>
              <span role="status">{start + 1}–{Math.min(start + pageSize, entries.length)} / {entries.length}</span>
              <button type="button" disabled={start + pageSize >= entries.length} onClick={() => setPage(page + 1)}>下一页</button>
            </nav>
          )}
        </>
      )}
    </section>
  );
}

function VersionReading({
  base,
  item,
  object,
  domain,
  project,
  account,
  navigate,
  onBack,
  onReturnOrigin,
  onRestore,
  onGraphRestored,
}: {
  base: string;
  item: Version;
  object: string;
  domain: string;
  project: string;
  account: string;
  navigate: RouteChange;
  onBack?: (id: string) => void;
  onReturnOrigin?: () => void;
  onGraphRestored?: (graph: string) => void;
  onRestore?: (
    item: Version,
    object?: string,
    kind?: RestoreTarget["kind"],
  ) => void;
}) {
  const tab = domain === "prototypes" || domain === "graphs" ? domain : "documents";
  const packageId = domain === "document_packages" ? object : "";
  const articleReader = useRef<HTMLDivElement>(null);
  const [packageDocument, setPackageDocument] = useState("");
  const [sceneKey, setScene] = useState("");
  const [step, setStep] = useState("");
  const [edge, setEdge] = useState("");
  const [searchText, setSearchText] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [retrievalMode, setRetrievalMode] = useState<"keyword" | "hybrid">(
    "keyword",
  );
  const [vectorRefresh, setVectorRefresh] = useState(0);
  const [indexJob, setIndexJob] = useState<{
    id: string;
    state: string;
    progress: number;
    error?: { message?: string };
  }>();
  const [indexError, setIndexError] = useState("");
  const [indexStarting, setIndexStarting] = useState(false);
  const [showLinks, setShowLinks] = useState(false);
  const [restoreGraph, setRestoreGraph] = useState<{ key: string; revision: string }>();
  const query = scopeQuery(item);
  const vectors = useRequest<{
    state: "disabled" | "empty" | "pending" | "ready";
    indexed_chunks: number;
    total_chunks: number;
    can_build: boolean;
  }>(
    tab === "documents" && retrievalMode === "hybrid"
      ? base + "/vector-index?" + query + "&refresh=" + vectorRefresh
      : "",
  );
  const indexing =
    indexJob && !["succeeded", "failed", "cancelled"].includes(indexJob.state);
  useEffect(() => {
    if (!indexJob || !indexing) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void api<typeof indexJob>(
        "/jobs/" +
          encodeURIComponent(indexJob.id) +
          "?project_id=" +
          encodeURIComponent(project),
        { signal: controller.signal },
      ).then(
        (job) => {
          if (!controller.signal.aborted) {
            setIndexJob(job);
            if (job.state === "succeeded")
              setVectorRefresh((value) => value + 1);
          }
        },
        (error: Error) => {
          if (!controller.signal.aborted) {
            setIndexError(error.message);
            setIndexJob(undefined);
          }
        },
      );
    }, 1200);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [indexJob, indexing, project]);

  async function buildIndex() {
    setIndexError("");
    setIndexStarting(true);
    try {
      setIndexJob(
        await api(
          base + "/vector-index",
          mutation(
            "POST",
            item.release_id
              ? { release_id: item.release_id }
              : { commit_id: item.commit_id },
          ),
        ),
      );
    } catch (error) {
      setIndexError(errorText(error));
    } finally {
      setIndexStarting(false);
    }
  }
  async function cancelIndex() {
    if (!indexJob) return;
    setIndexError("");
    try {
      await api(
        "/jobs/" +
          encodeURIComponent(indexJob.id) +
          "/cancel?project_id=" +
          encodeURIComponent(project),
        mutation("POST", {}),
      );
    } catch (error) {
      setIndexError(errorText(error));
    }
  }
  const search = useRequest<{
    retrieval_mode: "keyword" | "hybrid";
    degraded_reason?: string;
    items: {
      stable_id: string;
      document_id: string;
      title: string;
      excerpt: string;
    }[];
  }>(
    tab === "documents" && searchQuery
      ? base +
          "/search?" +
          query +
          "&query=" +
          encodeURIComponent(searchQuery) +
          "&retrieval_mode=" +
          retrievalMode +
          "&refresh=" +
          vectorRefresh
      : "",
  );
  const catalog = useRequest<Entry[]>(
    tab === "documents" ? base + "/documents?" + query + (packageId ? "&package_id=" + encodeURIComponent(packageId) : "") : "",
  );
  const packages = useRequest<{ items: HistoricalPackage[] }>(
    tab === "prototypes" ? base + "/prototypes?" + query : "",
  );
  const graphs = useRequest<{
    items: {
      stable_id?: string;
      graph_key: string;
      title: string;
      source_release_no?: string;
      revision_id?: string;
      offline_replay?: boolean;
      scenarios?: GraphScenario[];
    }[];
  }>(tab === "graphs" ? base + "/graphs?" + query : "");
  const selectedDocument = packageId ? packageDocument : object;
  const active = catalog?.value?.find((entry) => entry.stable_id === selectedDocument || entry.revision_id === selectedDocument)
    ?? (!selectedDocument ? catalog?.value?.[0] : undefined);
  const chooseDocument = (id: string) => {
    if (packageId && catalog?.value?.some((entry) => entry.stable_id === id)) setPackageDocument(id);
    else navigate({ history_domain: "documents", history_object: id });
  };
  const pack =
    packages?.value?.items.find((entry) => entry.id === object || entry.package_key === object) ??
    (!object ? packages?.value?.items[0] : undefined);
  const graphLocation = (entry: { stable_id?: string; graph_key: string }) =>
    entry.stable_id?.replace("/", "_") ?? entry.graph_key;
  const graph =
    graphs?.value?.items.find((entry) => graphLocation(entry) === object || entry.graph_key === object) ??
    (!object ? graphs?.value?.items[0] : undefined);
  const scene =
    graph?.scenarios?.find((entry) => entry.key === sceneKey) ??
    graph?.scenarios?.[0];
  const document = useRequest<Document>(
    active
      ? base +
          "/documents/" +
          encodeURIComponent(active.stable_id) +
          "?" +
          query
      : "",
  );
  useLayoutEffect(() => {
    const article = articleReader.current;
    if (tab !== "documents" || !article || !active || !document?.value) return;
    // Keep paper colors and related links inside this historical document.
    return mountReading(article, article, active.revision_id, () =>
      (catalog?.value ?? []).map((entry) => ({
        id: entry.revision_id,
        title: entry.title,
        open: () => chooseDocument(entry.stable_id),
      })),
    );
  }, [tab, active?.revision_id, document?.value, catalog?.value, packageId]);
  const documentSections = (document?.value?.sections || []).map((section) => ({
    id: section.entity_id,
    revision_id: section.entity_revision_id,
    name: section.name,
    content: section.content,
    start_line: section.locator?.startLine ?? section.locator?.line_start,
    heading_level: section.locator?.headingEndLine === 0 ? 0 : undefined,
  }));
  const entries = catalog?.value || [];
  const activeIndex = active ? entries.indexOf(active) : -1;
  const previous = activeIndex > 0 ? entries[activeIndex - 1] : undefined;
  const next = activeIndex >= 0 ? entries[activeIndex + 1] : undefined;
  const linkScope = query + ":" + (active?.stable_id || "");
  const [linkPage, setLinkPage] = useState({ scope: "", offset: 0 });
  const linkOffset = linkPage.scope === linkScope ? linkPage.offset : 0;
  const linkLimit = 50;
  const links = useRequest<{
    items: {
      id: string;
      label: string;
      direction: string;
      target_document_id?: string;
      resolution_status: string;
      excluded: boolean;
    }[];
    total: number;
    embeds: {
      reference: { id: string };
      declaration: { mode: string };
      resolution_status: string;
    }[];
  }>(
    active && showLinks
      ? base +
          "/documents/" +
          encodeURIComponent(active.stable_id) +
          "/links?" +
          query + "&offset=" + linkOffset + "&limit=" + linkLimit
      : "",
  );
  const loading =
    tab === "documents" ? !catalog : tab === "prototypes" ? !packages : !graphs;
  const error =
    catalog?.error || packages?.error || graphs?.error || document?.error;

  return (
    <section className="version-reading">
      <div className="version-reading-bar">
        <strong>历史只读 · {itemTitle(item)}</strong>
        <div className="version-actions">
          {onReturnOrigin && (
            <button type="button" onClick={onReturnOrigin}>
              <ArrowLeft size={15} /> 返回原页面
            </button>
          )}
        {onBack && (
          <button
            type="button"
            onClick={() => onBack(active?.stable_id || object)}
          >
            返回当前工作区
          </button>
        )}
        </div>
      </div>
      <nav className="version-tabs" aria-label="历史资料类型">
        {(
          [
            ["documents", "文档"],
            ["prototypes", "原型"],
            ["graphs", "业务图谱"],
          ] as const
        ).map(([key, title]) => (
          <button
            type="button"
            key={key}
            aria-current={key === tab ? "page" : undefined}
            onClick={() => {
              setSearchText("");
              setSearchQuery("");
              setShowLinks(false);
              navigate({ history_domain: key, history_object: "" });
            }}
          >
            {title}
          </button>
        ))}
      </nav>
      {error && <p role="alert">{error}</p>}
      {loading && <p role="status">正在读取历史目录…</p>}
      {tab === "documents" && (
        <>
          <div className="version-actions">
            <label>
              检索方式{" "}
              <select
                value={retrievalMode}
                onChange={(event) =>
                  setRetrievalMode(
                    event.target.value === "hybrid" ? "hybrid" : "keyword",
                  )
                }
              >
                <option value="keyword">关键词</option>
                <option value="hybrid">混合检索</option>
              </select>
            </label>
            {vectors?.value?.state === "pending" && vectors.value.can_build && (
              <button
                type="button"
                disabled={indexStarting || indexing}
                onClick={() => void buildIndex()}
              >
                建立此版本向量索引
              </button>
            )}
            {indexing && (
              <>
                <progress
                  max={100}
                  value={indexJob.progress}
                  aria-label="版本向量索引进度"
                />
                {indexJob.state !== "cancelling" && (
                  <button type="button" onClick={() => void cancelIndex()}>
                    取消索引任务
                  </button>
                )}
              </>
            )}
            {vectors?.value?.state === "ready" && (
              <span role="status">向量索引已就绪。</span>
            )}
            {vectors?.value?.state === "pending" && !indexing && (
              <span role="status">
                已建立 {vectors.value.indexed_chunks}/
                {vectors.value.total_chunks} 个片段。
              </span>
            )}
            {vectors?.value?.state === "disabled" && (
              <span>项目的向量检索尚未启用。</span>
            )}
            {vectors?.value?.state === "empty" && (
              <span>此版本没有可建立索引的章节。</span>
            )}
            {(vectors?.error || indexError || indexJob?.error?.message) && (
              <span role="alert">
                {vectors?.error || indexError || indexJob?.error?.message}
              </span>
            )}
          </div>
          <HistoricalQuestion
            base={base}
            item={item}
            retrievalMode={retrievalMode}
            onDocument={chooseDocument}
          />
        </>
      )}
      <div className="version-comparison-grid">
        <div className="version-change-list">
          {tab === "documents" && (
            <form
              className="version-actions"
              onSubmit={(event) => {
                event.preventDefault();
                setSearchQuery(searchText.trim());
              }}
            >
              <input
                type="search"
                aria-label="搜索此版本"
                placeholder="搜索此版本"
                value={searchText}
                maxLength={2000}
                onChange={(event) => {
                  setSearchText(event.currentTarget.value);
                  if (!event.currentTarget.value) setSearchQuery("");
                }}
              />
              <button type="submit">搜索</button>
            </form>
          )}
          {tab === "documents" && searchQuery && (
            <>
              {search?.error && <p role="alert">{search.error}</p>}
              {!search && <p role="status">正在检索此版本…</p>}
              {search?.value?.degraded_reason && (
                <p role="status">
                  {search.value.retrieval_mode === "keyword"
                    ? "向量检索暂不可用，已使用此版本的关键词结果。"
                    : "已检索此版本可用的向量片段。"}
                </p>
              )}
              {search?.value?.items.length === 0 && (
                <p>此版本未找到匹配内容。</p>
              )}
              {search?.value?.items.map((hit) => (
                <button
                  type="button"
                  key={hit.stable_id}
                  onClick={() => chooseDocument(hit.document_id)}
                >
                  <strong>{hit.title}</strong>
                  <span>{hit.excerpt}</span>
                </button>
              ))}
            </>
          )}
          {tab === "documents" &&
            !searchQuery &&
            catalog?.value?.map((entry) => (
              <button
                type="button"
                key={entry.stable_id}
                aria-pressed={active === entry}
                onClick={() => chooseDocument(entry.stable_id)}
              >
                {entry.title}
              </button>
            ))}
          {tab === "prototypes" &&
            packages?.value?.items.map((entry) => (
              <button
                type="button"
                key={entry.id}
                aria-pressed={pack === entry}
                onClick={() => navigate({ history_object: entry.package_key || entry.id })}
              >
                {entry.name}
              </button>
            ))}
          {tab === "graphs" &&
            graphs?.value?.items.map((entry) => (
              <button
                type="button"
                key={entry.stable_id ?? entry.graph_key}
                aria-pressed={graph === entry}
                onClick={() => {
                  navigate({ history_object: graphLocation(entry) });
                  setScene("");
                  setStep("");
                  setEdge("");
                }}
              >
                {entry.title}
                {entry.source_release_no && <> · {entry.source_release_no}</>}
              </button>
            ))}
        </div>
        <article className="version-document">
          {tab === "documents" && active && (
            <>
              <div className="document-reader version-article" tabIndex={-1} ref={articleReader}
                data-reading-mode={document?.value?.presentation?.mode === "handbook" ? "handbook" : "standard"}>
                <DocumentArticleTitle title={active.title}>
                  {item.commit_id && onRestore && (
                    <button
                      type="button"
                      onClick={() => onRestore(item, packageId || active.stable_id, packageId ? "document_package" : "document")}
                    >
                      {packageId ? "恢复此资料包" : "恢复此文档"}
                    </button>
                  )}
                </DocumentArticleTitle>
                {document?.value && <DocumentArticleOutline
                  key={active.revision_id}
                  title={active.title}
                  sections={documentSections}
                  onOpen={(revision) => {
                    const node = articleReader.current?.ownerDocument.getElementById("section-" + revision);
                    const root = articleScrollRoot(articleReader.current);
                    if (root && node && articleReader.current?.contains(node)) {
                      scrollToDocumentSection(root, node);
                      node.tabIndex = -1;
                      node.focus({ preventScroll: true });
                    }
                  }}
                />}
                {document?.value && (
                  <MarkdownReadingContext.Provider
                    value={{
                      documents: (catalog?.value || []).map((entry) => ({
                        id: entry.stable_id,
                        revision_id: entry.revision_id,
                        name: entry.title,
                        path: entry.path,
                      })),
                      historicalVersion: {
                        projectId: project,
                        commitId: item.release_id ? undefined : item.commit_id,
                        releaseId: item.release_id,
                      },
                      onDocument: (entry) =>
                        chooseDocument(entry.id),
                    }}
                  >
                    <RichMarkdown
                      documentId={active.stable_id}
                      revisionId={active.revision_id}
                      omitInitialTitle={active.title}
                      sections={documentSections}
                    >
                      {document.value.markdown}
                    </RichMarkdown>
                  </MarkdownReadingContext.Provider>
                )}
                {!document && <p role="status">正在读取历史正文…</p>}
                {document?.value && <>
                  <DocumentReadingFooter
                    previous={previous && { document: { id: previous.stable_id, name: previous.title } }}
                    next={next && { document: { id: next.stable_id, name: next.title } }}
                    onOpen={(id) => {
                      chooseDocument(id);
                      articleScrollRoot(articleReader.current)?.scrollTo({ top: 0 });
                    }}
                  />
                  <DocumentBackToTop
                    scrollRoot={() => articleScrollRoot(articleReader.current)}
                    focusTarget={() => articleReader.current}
                  />
                </>}
              </div>
              <button
                type="button"
                onClick={() => setShowLinks((visible) => !visible)}
                aria-expanded={showLinks}
              >
                引用与嵌入
              </button>
              {showLinks && (
                <section aria-label="此版本的引用与嵌入">
                  {!links && <p role="status">正在读取引用与嵌入…</p>}
                  {links?.error && <p role="alert">{links.error}</p>}
                  {links?.value && (
                    <>
                      <p>
                        {links.value.total} 条引用，{links.value.embeds.length}{" "}
                        项嵌入。
                      </p>
                      <ul>
                        {links.value.items.map((link) => (
                          <li key={link.id}>
                            {link.direction === "outgoing" ? "引用" : "被引用"}
                            {" · "}
                            {link.target_document_id && !link.excluded ? (
                              <button
                                type="button"
                                onClick={() =>
                                  navigate({
                                    history_domain: "documents",
                                    history_object: link.target_document_id,
                                  })
                                }
                              >
                                {link.label}
                              </button>
                            ) : (
                              <span>{link.label}</span>
                            )}
                            {link.excluded && " · 已排除"}
                            {!link.excluded &&
                              link.resolution_status !== "resolved" &&
                              " · 待定位"}
                          </li>
                        ))}
                        {linkOffset === 0 && links.value.embeds.map((embed) => (
                          <li key={embed.reference.id + "-embed"}>
                            {embed.declaration.mode === "pinned"
                              ? "固定历史嵌入"
                              : "跟随版本的嵌入"}
                            {embed.resolution_status !== "resolved" &&
                              " · 来源不可用"}
                          </li>
                        ))}
                      </ul>
                      {links.value.total > linkLimit && (
                        <nav className="version-actions" aria-label="历史引用分页">
                          <button type="button" disabled={!linkOffset}
                            onClick={() => setLinkPage({ scope: linkScope, offset: linkOffset - linkLimit })}>上一页引用</button>
                          <span>{linkOffset + 1}–{linkOffset + links.value.items.length} / {links.value.total}</span>
                          <button type="button" disabled={linkOffset + linkLimit >= links.value.total}
                            onClick={() => setLinkPage({ scope: linkScope, offset: linkOffset + linkLimit })}>下一页引用</button>
                        </nav>
                      )}
                    </>
                  )}
                </section>
              )}
            </>
          )}
          {tab === "prototypes" && pack && (
            <>
              <div className="version-heading">
                <h2>{pack.name}</h2>
                {item.commit_id && pack.package_key && onRestore && (
                  <button
                    type="button"
                    onClick={() =>
                      onRestore(item, pack.package_key, "prototype")
                    }
                  >
                    恢复此原型包
                  </button>
                )}
              </div>
              <Suspense fallback={<p role="status">正在读取原型资源…</p>}>
                <HistoricalPrototype
                  key={pack.id}
                  base={base}
                  project={project}
                  account={account}
                  query={query}
                  pack={pack}
                />
              </Suspense>
              <PrototypeFileList
                key={pack.id + query}
                base={base}
                after={{ packageId: pack.id, query }}
              />
            </>
          )}
          {tab === "graphs" && graph && (
            <>
              <h2>{graph.title}</h2>
              {graph.offline_replay && graph.revision_id && item.commit_id && <GraphReplayExport
                key={graph.revision_id} project={project} graph={graph.graph_key} revision={graph.revision_id} commit={item.commit_id} />}
              {onGraphRestored && graph.revision_id && <button type="button" onClick={() =>
                setRestoreGraph({ key: graph.graph_key, revision: graph.revision_id! })}>以此版本生成恢复变更</button>}
              {restoreGraph && onGraphRestored && <BusinessGraphRestore project={project}
                graph={restoreGraph.key} revision={restoreGraph.revision} commit={item.commit_id}
                release={item.release_id} onClose={() => setRestoreGraph(undefined)} onApplied={() => {
                  setRestoreGraph(undefined);
                  onGraphRestored(restoreGraph.key);
                }} />}
              {scene ? (
                <>
                  <label>
                    场景{" "}
                    <select
                      value={scene.key}
                      onChange={(event) => {
                        setScene(event.target.value);
                        setStep("");
                        setEdge("");
                      }}
                    >
                      {graph.scenarios!.map((entry) => (
                        <option value={entry.key} key={entry.key}>
                          {entry.label}
                        </option>
                      ))}
                    </select>
                  </label>
                  <Suspense fallback={<p role="status">正在读取图谱…</p>}>
                    <HistoricalGraph
                      scene={scene}
                      stepKey={step}
                      edgeKey={edge}
                      impactKey=""
                      effectKey=""
                      showImpacts={false}
                      onSelectStep={(key) => {
                        setStep(key);
                        setEdge("");
                      }}
                      onSelectEdge={(key) => {
                        setEdge(key);
                        setStep("");
                      }}
                    />
                  </Suspense>
                </>
              ) : (
                <p>该旧保存版的图谱仅保留目录记录。</p>
              )}
            </>
          )}
          {!loading && !error && !(active || pack || graph) && (
            <p>{packageId ? "此版本没有此资料包的文档。" : object ? "这个对象在所选版本中不可用。可从左侧选择此版本的其他资料。" : "此版本没有所选类型的资料。"}</p>
          )}
        </article>
      </div>
    </section>
  );
}

export default function VersionCenter({
  route,
  navigate,
  onBack,
  onRestored,
  account,
  historyObjectLabel,
  onReturnOrigin,
  onOpenDomain,
}: {
  route: Route;
  navigate: RouteChange;
  onBack: (stableId: string) => void;
  onRestored: () => void;
  account: string;
  historyObjectLabel?: string;
  onReturnOrigin?: () => void;
  onOpenDomain?: (domain: "documents" | "prototypes" | "graphs", object?: string) => void;
}) {
  const base = "/api/v5/projects/" + encodeURIComponent(route.project);
  const [revision, refresh] = useState(0);
  const [extra, setExtra] = useState<{ key: string; page: History }>();
  const [name, setName] = useState<string | null>(null);
  const [versionTrashOpen, setVersionTrashOpen] = useState(false);
  const [trashTarget, setTrashTarget] = useState<Version>();
  const [selectedKind, setSelectedKind] = useState<
    "all" | "release" | "commit"
  >("all");
  const [queryText, setQueryText] = useState("");
  const [historyQuery, setHistoryQuery] = useState("");
  const detailHeading = useRef<HTMLHeadingElement>(null);
  const [intent, setIntent] = useState<RestoreTarget & { item: Version }>();
  const [plan, setPlan] = useState<Plan>();
  const [expired, setExpired] = useState(false);
  const [restored, setRestored] = useState<{ commit: string; target?: RestoreTarget }>();
  const restoreStorageKey = `vks.version_restore.${account}.${route.project}`;
  const [restoreJob, setRestoreJob] = useState<RestoreJob | undefined>(() => {
    try {
      const stored = sessionStorage.getItem(restoreStorageKey);
      if (stored) {
        const saved = stored.startsWith("{")
          ? JSON.parse(stored) as { id: string; target?: RestoreTarget }
          : { id: stored };
        return {
          ...saved,
          project_id: route.project,
          state: "queued",
          stage: "VALIDATE",
          progress: 0,
        };
      }
    } catch {
      // The current view can track the job when browser storage is unavailable.
    }
    return undefined;
  });
  const [retention, setRetention] = useState<{
    target: string;
    plan_id: string;
    fingerprint: string;
  }>();
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [errorStatus, setErrorStatus] = useState<number>();
  const [notice, setNotice] = useState("");
  const [applyKey, setApplyKey] = useState("");
  const [nameKey, setNameKey] = useState("");
  const [nameTarget, setNameTarget] = useState<Partial<Commit>>();
  const [pinNamedCommit, setPinNamedCommit] = useState(false);
  const [packageFeed, setPackageFeed] = useState<"auto" | "named">(() => route.selected_release ? "named" : "auto");
  const [compareDraft, setCompareDraft] = useState<{ from?: string; to?: string }>({});
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const tab = route.version_tab || "history";
  const domain = VERSION_DOMAINS.find((value) => value === route.history_domain);
  const packageId = route.history_domain === "document_packages" ? route.history_object : "";
  const reading = route.version_read === "yes";
  useEffect(() => {
    setExpired(false);
    if (!plan) return;
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, Date.parse(plan.expires_at) - Date.now()));
    return () => window.clearTimeout(timer);
  }, [plan]);
  const context = useRequest<Partial<Commit>>(
    base + "/versioning/context?refresh=" + revision + (packageId ? "&package_id=" + encodeURIComponent(packageId) : ""),
  );
  const URLfor = (path: string, params: URLSearchParams) =>
    base + path + (params.size ? "?" + params : "");
  const historyFilters = new URLSearchParams();
  if (tab === "history") {
    if (domain) historyFilters.set("domain", domain);
    if (selectedKind !== "all") historyFilters.set("kind", selectedKind);
    if (historyQuery) historyFilters.set("query", historyQuery);
  }
  const projectHistoryKey = URLfor("/history/page", historyFilters);
  const objectHistoryKey =
    route.history_object && !reading && (tab === "history" || packageId && tab === "compare")
      ? URLfor(
        "/objects/" +
        encodeURIComponent(route.history_object) +
        "/history",
        new URLSearchParams(packageId ? {
          domain: "document_packages", ...(packageFeed === "named" && { named: "true" }),
        } : domain === "graphs" ? { domain } : {}),
      )
      : "";
  const refreshed = (url: string) =>
    url + (url.includes("?") ? "&" : "?") + "refresh=" + revision;
  const showProjectHistory = !reading && !objectHistoryKey && (tab === "history" || tab === "compare");
  const history = useRequest<History>(showProjectHistory ? refreshed(projectHistoryKey) : "");
  const statisticsFilters = new URLSearchParams(historyFilters);
  statisticsFilters.delete("domain");
  const [statisticsRetry, retryStatistics] = useState(0);
  const statistics = useRequest<Pick<History, "domain_counts" | "workspace_counts" | "total">>(
    showProjectHistory && tab === "history"
      ? refreshed(URLfor("/history/statistics", statisticsFilters)) + "&retry=" + statisticsRetry : "",
  );
  const objectHistory = useRequest<History>(
    objectHistoryKey ? refreshed(objectHistoryKey) : "",
  );
  const historyKey = objectHistoryKey || projectHistoryKey;
  const olderRequest = useRef<AbortController | null>(null);
  useEffect(() => () => olderRequest.current?.abort(), [historyKey, revision]);
  const visibleHistory = objectHistoryKey ? objectHistory : history;
  const rows = [
    ...(history?.value?.items || []),
    ...(extra?.key === projectHistoryKey ? extra.page.items : []),
  ];
  const historyRows = objectHistoryKey
    ? [
        ...(objectHistory?.value?.items || []),
        ...(extra?.key === objectHistoryKey ? extra.page.items : []),
      ].map((row) => ({ ...row, item_kind: row.item_kind || "commit" as const }))
    : rows;
  const lastPage =
    extra?.key === historyKey ? extra.page : visibleHistory?.value;
  const beforePage = !!objectHistoryKey && !(packageId && packageFeed === "named");
  const nextPage = beforePage ? lastPage?.next_before : lastPage?.next_cursor;
  const selectable = (packageId ? historyRows : rows).filter(
    (row) => (row.release_id || row.commit_id) && row.retained !== false,
  );
  const selected =
    route.selected_commit || route.selected_release
      ? historyRows.find((item) =>
          route.selected_release
            ? item.release_id === route.selected_release
            : item.commit_id === route.selected_commit &&
              item.item_kind === "commit",
        )
      : historyRows[0];
  const exactId = !selected
    ? route.selected_release || route.selected_commit
    : "";
  const exact = useRequest<Version>(
    exactId
      ? base +
          "/versioning/context?" +
          new URLSearchParams(
            route.selected_release
              ? { release_id: exactId }
              : { commit_id: exactId },
          )
      : "",
  );
  const focused =
    selected ||
    (exact?.value
      ? ({
          ...exact.value,
          item_kind: route.selected_release ? "release" : "commit",
        } as Version)
      : undefined);
  const displayRows = historyRows;
  const focusCommit = useRequest<Version>(
    tab === "history" && !reading && focused?.release_id && focused.commit_id
      ? base + "/commits/" + encodeURIComponent(focused.commit_id)
      : "",
  );
  const defaultReading = useRequest<Version>(
    tab === "history" && !reading
      ? base + "/versioning/context?selector=default&refresh=" + revision
      : "",
  );
  const access = useRequest<{ project_permissions?: Record<string, string[]> }>(
    tab === "history" && !reading && focused?.release_id ? "/auth/session" : "",
  );
  const permissions = access?.value?.project_permissions?.[route.project];
  const canSetDefault = permissions?.includes("project:manage");
  const parent = focused?.parent_id || focusCommit?.value?.parent_id;
  const parentRecord = parent && historyRows.find((item) => item.item_kind === "commit" && item.commit_id === parent);
  const recentBaseline = useRequest<Version>(
    tab === "changes"
      ? base + "/versioning/context?selector=recent_baseline&refresh=" + revision
      : "",
  );
  const latestSaved = useRequest<Version>(
    tab === "compare" && !reading && !packageId
      ? base + "/versioning/context?selector=latest_saved&refresh=" + revision
      : "",
  );
  const since = recentBaseline?.value;
  const current = context?.value?.commit_id || "";
  const generation = context?.value?.workspace_generation;
  const packageActive = context?.value?.active_document_package;
  const contextError =
    context?.errorStatus === 403 ? undefined : context?.error;
  const baselineError =
    recentBaseline?.errorStatus === 404 ? undefined : recentBaseline?.error;
  const [liveCommit, setLiveCommit] = useState("");
  useEffect(() => {
    setLiveCommit("");
    if (reading || (tab !== "compare" && tab !== "changes") || !current) return;
    const controller = new AbortController();
    const timer = window.setInterval(() => {
      if (document.visibilityState !== "visible") return;
      void api<Partial<Commit>>(base + "/versioning/context", { signal: controller.signal })
        .then((next) => {
          if (!controller.signal.aborted) setLiveCommit(next.commit_id || "");
        }, () => {});
    }, 10_000);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [base, current, reading, tab]);
  const compareOffset = tab === "compare" ? Number(route.compare_offset || 0) : 0;
  const compare = (from: string, to: string, options?: { object?: string; domain?: VersionDomain; offset?: number }) =>
    navigate({
      version_tab: "compare",
      from_commit: byRelease(from) ? "" : from,
      to_commit: byRelease(to) ? "" : to,
      from_release: byRelease(from),
      to_release: byRelease(to),
      compare_offset: options?.offset ? String(options.offset) : "",
      version_read: "",
      history_object: packageId || options?.object?.replace("/", "_") || "",
      history_domain: packageId ? "document_packages" : options?.domain || "",
    });
  const chooseTab = (target: string) => {
    setCompareDraft({});
    navigate({
      version_tab: target,
      version_read: "",
      history_object: target === "changes" ? "" : packageId,
      history_domain: target === "changes" && packageId ? "" : route.history_domain,
      ...(target !== "compare" && {
        from_commit: "",
        to_commit: "",
        from_release: "",
        to_release: "",
      }),
    });
  };
  function resetSelection(nextDomain?: VersionDomain, keepDomain = true) {
    setExtra(undefined);
    navigate({
      selected_commit: "",
      selected_release: "",
      ...(keepDomain ? {} : { history_domain: nextDomain || "", history_object: "" }),
    });
  }
  const choose = (item: Version, read = false, document?: string) =>
    navigate({
      selected_release: item.release_id || "",
      selected_commit: item.release_id ? "" : item.commit_id || "",
      version_read: read ? "yes" : "",
      ...(document && { history_domain: "documents", history_object: document }),
    });
  function pick(item: Version) {
    choose(item);
    if (window.matchMedia("(max-width: 820px)").matches) {
      requestAnimationFrame(() => detailHeading.current?.focus());
    }
  }

  async function act(operation: () => Promise<void>) {
    setWorking(true);
    setError("");
    setErrorStatus(undefined);
    try {
      await operation();
    } catch (failure) {
      if (!mounted.current) return;
      setError(errorText(failure));
      setErrorStatus(failure instanceof ApiError ? failure.status : undefined);
    } finally {
      if (mounted.current) setWorking(false);
    }
  }
  function loadOlder() {
    if (nextPage == null || working) return;
    void act(async () => {
      const cursor = new URLSearchParams({
        [beforePage ? "before" : "after"]: String(nextPage),
      });
      const controller = new AbortController();
      olderRequest.current = controller;
      const page = await api<History>(historyKey + (historyKey.includes("?") ? "&" : "?") + cursor, {
        signal: controller.signal,
      }).catch(error => {
        if (!controller.signal.aborted) throw error;
      });
      if (!page || !mounted.current || controller.signal.aborted) return;
      setExtra((old) => ({
        key: historyKey,
        page: {
          ...page,
          items: [...(old?.key === historyKey ? old.page.items : []), ...page.items],
        },
      }));
    });
  }
  function reload() {
    setExtra(undefined);
    refresh((value) => value + 1);
  }
  function rememberRestore(job: RestoreJob | undefined) {
    if (mounted.current) setRestoreJob(job);
    try {
      if (job) sessionStorage.setItem(restoreStorageKey, JSON.stringify({ id: job.id, target: job.target }));
      else sessionStorage.removeItem(restoreStorageKey);
    } catch {
      // The active request and job continue to work in this view.
    }
  }

  function restoreFinished(result?: RestoreResult, target?: RestoreTarget) {
    setNotice(
      result?.no_op
        ? "所选资料已与工作区一致。"
        : "工作区已恢复，历史记录已保留。",
    );
    if (result?.commit_id && !result.no_op) {
      setRestored({ commit: result.commit_id, target });
      setQueryText("");
      setHistoryQuery("");
      setSelectedKind("all");
      navigate({
        version_tab: "history",
        selected_commit: result.commit_id,
        selected_release: "",
        version_read: "",
        history_object: target?.kind === "document_package" || target?.kind === "graph" ? target.object || "" : "",
        history_domain: target?.kind === "graph" ? "graphs" :
          target?.kind === "document_package" ? "document_packages" : "",
      });
    }
    reload();
    onRestored();
  }

  useEffect(() => {
    if (!restoreJob) return;
    if (restoreJob.project_id !== route.project) {
      setRestoreJob(undefined);
      return;
    }
    const controller = new AbortController();
    const path =
      "/jobs/" +
      encodeURIComponent(restoreJob.id) +
      "?project_id=" +
      encodeURIComponent(route.project);
    let timer: number;
    function poll() {
      void api<RestoreJob>(path, { signal: controller.signal }).then(
        (job) => {
          if (controller.signal.aborted) return;
          if (job.state === "succeeded") {
            rememberRestore(undefined);
            restoreFinished(job.result, restoreJob?.target);
          } else if (job.state === "failed" || job.state === "cancelled") {
            rememberRestore(undefined);
            setNotice(
              job.error?.message ||
                (job.state === "cancelled"
                  ? "恢复任务已取消。"
                  : "恢复任务未完成。"),
            );
          } else {
            setRestoreJob({ ...job, target: restoreJob?.target });
          }
        },
        (failure) => {
          if (controller.signal.aborted) return;
          setNotice(errorText(failure));
          if (
            failure instanceof ApiError &&
            [403, 404].includes(failure.status)
          ) {
            rememberRestore(undefined);
          } else {
            timer = window.setTimeout(poll, 1500);
          }
        },
      );
    }
    timer = window.setTimeout(poll, 700);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [restoreJob, route.project]);

  function saveName(event: FormEvent) {
    event.preventDefault();
    if (!name?.trim() || nameTarget?.workspace_generation === undefined || working) return;
    const sourceLocation = location.hash;
    void act(async () => {
      const request = mutation("POST", {
        name: name.trim(), ...(pinNamedCommit && nameTarget.commit_id ? { commit_id: nameTarget.commit_id } : {}),
      }, pinNamedCommit ? generation : nameTarget.workspace_generation);
      const headers = new Headers(request.headers);
      headers.set("Idempotency-Key", nameKey);
      const result = await api<Version>(
        base + "/versions",
        { ...request, headers },
      );
      if (!mounted.current || sourceLocation !== location.hash) return;
      setName(null);
      setNotice("版本已命名。");
      reload();
      if (tab !== "changes") {
        setQueryText("");
        setHistoryQuery("");
        setSelectedKind("all");
        navigate({
          version_tab: "history",
          selected_release: result.release_id || "",
          selected_commit: result.release_id ? "" : result.commit_id || "",
          history_domain: "",
          history_object: "",
          from_commit: "",
          from_release: "",
          to_commit: "",
          to_release: "",
        });
      }
    });
  }
  function prepare(
    item: Version,
    object?: string,
    kind: NonNullable<RestoreTarget["kind"]> = "document",
  ) {
    if (!item.commit_id || generation === undefined || working || restoreJob)
      return;
    calculateRestore({ item, object, kind }, false);
  }
  function calculateRestore(target: RestoreTarget & { item: Version }, refreshBaseline: boolean) {
    const sourceLocation = location.hash;
    setIntent(target);
    setPlan(undefined);
    setApplyKey(crypto.randomUUID());
    void act(async () => {
      const baseline = refreshBaseline
        ? await api<Partial<Commit>>(base + "/versioning/context")
        : context?.value;
      if (!mounted.current || sourceLocation !== location.hash) return;
      if (baseline?.workspace_generation === undefined) throw new Error("当前工作区暂不可读取。");
      if (refreshBaseline) reload();
      const result = await api<Plan>(
        base + "/restore-plans",
        mutation(
          "POST",
          {
            commit_id: target.item.commit_id,
            scope_kind: target.object ? target.kind : "project",
            ...(target.object && { target_id: target.object }),
          },
          baseline.workspace_generation,
        ),
      );
      if (mounted.current && sourceLocation === location.hash) setPlan(result);
    });
  }
  function apply() {
    if (!plan || working || expired) return;
    const target = intent ? { object: intent.object, kind: intent.kind } : undefined;
    const sourceLocation = location.hash;
    void act(async () => {
      const result = await api<RestoreResult>(
        base + "/restore-plans/" + plan.plan_id + "/apply",
        {
          ...mutation("POST", { fingerprint: plan.fingerprint }),
          headers: { "Idempotency-Key": applyKey },
        },
      );
      if (result.job_id) {
        rememberRestore({
          id: result.job_id,
          project_id: route.project,
          state: "queued",
          stage: "VALIDATE",
          progress: 0,
          target,
        });
      }
      if (!mounted.current || sourceLocation !== location.hash) return;
      setIntent(undefined);
      setPlan(undefined);
      if (result.job_id) {
        setNotice("恢复任务已排队。");
      } else {
        restoreFinished(result, target);
      }
    });
  }

  const before =
    tab === "changes"
      ? locator(since)
      : route.from_release
        ? "r." + route.from_release
        : route.from_commit;
  const after =
    tab === "changes"
      ? current
      : route.to_release
        ? "r." + route.to_release
        : route.to_commit;
  const selectedFrom = compareDraft.from ?? (before || locator(latestSaved?.value));
  const selectedTo = compareDraft.to ?? (after || current);
  const comparisonOptions = [...selectable];
  if (latestSaved?.value && !comparisonOptions.some((item) => locator(item) === locator(latestSaved.value))) {
    comparisonOptions.unshift(latestSaved.value);
  }
  const left = useRequest<Version>(
    tab === "compare" && before && !comparisonOptions.some((item) => locator(item) === before)
      ? base + "/versioning/context?" + exactQuery(before) : "",
  );
  const right = useRequest<Version>(
    tab === "compare" && after && after !== current && !comparisonOptions.some((item) => locator(item) === after)
      ? base + "/versioning/context?" + exactQuery(after) : "",
  );
  const nameFor = (id: string, exact?: Version) => {
    const match = exact || comparisonOptions.find((item) => locator(item) === id);
    if (match?.release_id && match.name) return match.name;
    const record = match?.workspace_generation || (id === current ? generation : undefined);
    return record ? "记录 #" + record : match ? itemTitle(match) : "指定历史版本";
  };
  const workbenchChanged = !!(liveCommit && current && liveCommit !== current);
  const packageName = historyObjectLabel || objectHistory?.value?.package_name;
  const historyStats = statistics?.value?.domain_counts;
  const historyTotal = objectHistoryKey ? objectHistory?.value?.total
    : domain ? historyStats?.[domain] : statistics?.value?.total;
  const workspaceStats = statistics?.value?.workspace_counts;
  const primaryDomains = [
    ["documents", FileText],
    ["prototypes", LayoutTemplate],
    ["graphs", Network],
  ] as const;
  const isPrimaryDomain = domain === "documents" || domain === "prototypes" || domain === "graphs";
  return (
    <section className="version-center" aria-label="版本管理">

      {restoreJob && (
        <div className="version-actions" aria-label="恢复任务">
          <progress
            max={100}
            value={restoreJob.progress}
            aria-label="恢复进度"
          />
          <span>
            {restoreJob.stage === "RESTORE_APPLY"
              ? "正在写入恢复记录"
              : restoreJob.stage === "RESTORE_VERIFY"
                ? "正在校验版本对象"
                : "等待恢复任务"}
          </span>
          {restoreJob.stage !== "RESTORE_APPLY" &&
            restoreJob.state !== "cancelling" && (
              <button
                type="button"
                disabled={working}
                onClick={() =>
                  void act(async () => {
                    const result = await api<RestoreJob>(
                      "/jobs/" +
                        encodeURIComponent(restoreJob.id) +
                        "/cancel?project_id=" +
                        encodeURIComponent(route.project),
                      mutation("POST", {}),
                    );
                    if (result.state === "cancelled") {
                      rememberRestore(undefined);
                      setNotice("恢复任务已取消。");
                    } else setRestoreJob(result);
                  })
                }
              >
                取消恢复
              </button>
            )}
        </div>
      )}
      <header className="version-heading version-page-heading">
        <div>
          <h1>{reading ? "历史阅读" : "版本管理"}</h1>
          <p className="version-page-context">{reading ? "历史只读" : generation && current
            ? "当前工作区 · 记录 #" + generation : "当前工作区"}</p>
        </div>
        <div className="version-actions">
        {!reading && onReturnOrigin && (
          <button type="button" onClick={onReturnOrigin}><ArrowLeft size={15} /> 返回原页面</button>
        )}
        {!reading && !packageId && <button type="button" onClick={() => setVersionTrashOpen(true)}>版本回收站</button>}
        {!route.version_read && generation !== undefined && (
            <button
              type="button"
              className="version-primary"
              onClick={() => {
                setError("");
                setErrorStatus(undefined);
                setNameTarget(context?.value);
                setPinNamedCommit(false);
                setNameKey(crypto.randomUUID());
                setName("");
              }}
            >
              <Plus size={16} /> 命名当前版本
            </button>
          )}
        </div>
      </header>
      {notice && <p className="version-notice" role="status">{notice}</p>}
      {!reading && <div role="tablist" className="version-tabs version-main-tabs" aria-label="版本管理分类"
        onKeyDown={(event) => {
          const direction = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
          if (!direction && event.key !== "Home" && event.key !== "End") return;
          const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
          const currentIndex = items.indexOf(document.activeElement as HTMLButtonElement);
          const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
            : (currentIndex + direction + items.length) % items.length;
          event.preventDefault();
          items[next]?.focus();
          items[next]?.click();
        }}>
        {versionTabs.map(([value, label]) => (
          <button
            type="button"
            key={value}
            role="tab"
            id={`version-tab-${value}`}
            aria-selected={tab === value}
            aria-controls="version-panel"
            tabIndex={tab === value ? 0 : -1}
            onClick={() => chooseTab(value)}
          >
            {label}
          </button>
        ))}
      </div>}
      {(visibleHistory?.error || contextError || exact?.error || baselineError) && (
          <p role="alert">
            {visibleHistory?.error || contextError || exact?.error || baselineError}
          </p>
        )}
      {error && name === null && !intent && !trashTarget && <p role="alert">{error}</p>}
      {packageId && packageActive === false && (
        <p className="version-callout">此资料包当前未启用。可读取和比较已保存内容，局部恢复仅适用于当前启用的资料包。</p>
      )}
      <div id={reading ? undefined : "version-panel"} role={reading ? undefined : "tabpanel"}
        aria-labelledby={reading ? undefined : "version-tab-" + tab}>
      {route.version_read && focused ? (
        <VersionReading
          key={itemId(focused)}
          base={base}
          item={focused}
          object={route.history_object}
          domain={route.history_domain}
          navigate={navigate}
          onBack={generation === undefined ? undefined : onBack}
          onReturnOrigin={onReturnOrigin}
          onRestore={generation === undefined || packageId && !packageActive ? undefined : prepare}
          onGraphRestored={generation === undefined ? undefined : (graph) => {
            refresh((value) => value + 1);
            onRestored();
            onOpenDomain?.("graphs", graph);
          }}
          project={route.project}
          account={account}
        />
      ) : reading ? (
        <section className="version-callout">
          {exact?.error ? <p>所选版本暂不可读。</p> : <p role="status">正在读取固定版本…</p>}
          {onReturnOrigin && <button type="button" onClick={onReturnOrigin}>返回原页面</button>}
        </section>
      ) : tab === "history" ? (
        <>
        <div className="version-split-layout version-history-grid">
          <section className="version-pane version-history-column" aria-label="版本记录列表">
            <header className="version-pane-heading version-history-title">
              <h2>{objectHistoryKey ? packageId ? packageName || "资料包历史" : historyObjectLabel || "对象历史" : domain ? VERSION_DOMAIN_LABELS[domain] + "历史" : "项目历史"}</h2>
              {historyTotal !== undefined && <span>{historyTotal} 条版本记录</span>}
            </header>
            {!objectHistoryKey && <section className="version-domain-panel" aria-label="按资料类型查看历史">
              <div className="version-domain-cards" role="group" aria-label="资料类型">
                <button type="button" aria-pressed={!domain}
                  onClick={() => resetSelection(undefined, false)}>全部</button>
                {primaryDomains.map(([value, Icon]) => (
                  <button key={value} type="button" aria-pressed={domain === value}
                    onClick={() => resetSelection(value, false)}>
                    <Icon size={18} />
                    <span>
                      <strong>{VERSION_DOMAIN_LABELS[value]}</strong>
                      <small>{workspaceStats?.[value] !== undefined ? "工作区 " + workspaceStats[value] + (value === "documents" ? " 篇" : value === "prototypes" ? " 个包" : " 张") : "工作区 —"}</small>
                    </span>
                  </button>
                ))}
              </div>
              <details className="version-domain-secondary" open={domain && !isPrimaryDomain ? true : undefined}>
                <summary>其他类型</summary>
                <div role="group" aria-label="其他变更类型">
                  {VERSION_DOMAINS.filter((value) => !primaryDomains.some(([type]) => type === value)).map((value) => (
                    <button key={value} type="button" aria-pressed={domain === value}
                      onClick={() => resetSelection(value, false)}>
                      {VERSION_DOMAIN_LABELS[value]}{historyStats?.[value] !== undefined && " " + historyStats[value]}
                    </button>
                  ))}
                </div>
              </details>
              {isPrimaryDomain && onOpenDomain && (
                <button className="version-text-action" type="button" onClick={() => onOpenDomain(domain)}>
                  打开工作区{domain === "documents" ? "文档目录" : VERSION_DOMAIN_LABELS[domain]}
                </button>
              )}
            </section>}
            {objectHistoryKey ? (
              <>
                <div className="version-actions">
                  <button type="button" onClick={() => resetSelection(packageId ? "documents" : domain, false)}>
                    查看{packageId ? "文档历史" : domain ? VERSION_DOMAIN_LABELS[domain] + "历史" : "整个项目"}
                  </button>
                </div>
                {packageId && <div className="version-actions" role="group" aria-label="资料包版本类型">
                  {([["auto", "自动记录"], ["named", "命名版本"]] as const).map(([value, label]) => (
                    <button type="button" key={value} aria-pressed={packageFeed === value} onClick={() => {
                      if (value !== packageFeed) { setPackageFeed(value); resetSelection(); }
                    }}>{label}</button>
                  ))}
                </div>}
                {objectHistory?.value?.partial_coverage && <p className="version-muted">部分较早记录缺少可核验的成员数据。</p>}
              </>
            ) : (
              <form className="version-history-filters" onSubmit={(event) => {
                event.preventDefault();
                setHistoryQuery(queryText.trim());
                resetSelection();
              }}>
                <label className="version-search-input studio-search-field">
                  <Search size={15} aria-hidden="true" />
                  <input type="search" aria-label="搜索版本名称" placeholder="搜索命名版本"
                    value={queryText} maxLength={100} onChange={(event) => {
                      setQueryText(event.target.value);
                      if (!event.target.value && historyQuery) {
                        setHistoryQuery("");
                        resetSelection();
                      }
                    }} />
                </label>
                <button type="submit">搜索</button>
                <label className="version-filter-kind">
                  <span>记录类型</span>
                  <select
                    value={selectedKind}
                    onChange={(event) => {
                      setSelectedKind(event.target.value as typeof selectedKind);
                      resetSelection();
                    }}
                  >
                    <option value="all">全部记录</option>
                    <option value="release">命名版本</option>
                    <option value="commit">自动记录</option>
                  </select>
                </label>
              </form>
            )}
            {statistics?.error && <p role="alert">统计暂不可用。
              <button type="button" onClick={() => retryStatistics(value => value + 1)}>重试统计</button>
            </p>}
            {visibleHistory?.error && <button type="button" onClick={reload}>重新读取历史</button>}
            {!visibleHistory && <div role="status" className="version-history-loading">
              正在读取版本历史…
              {[0, 1, 2].map(row => <div key={row} aria-hidden="true" />)}
            </div>}
            {visibleHistory?.value && !displayRows.length && (
              <div className="version-callout">
                <p>{historyQuery || domain || selectedKind !== "all" ? "没有符合条件的记录。" : "这里还没有版本记录。成功保存资料后会自动生成记录。"}</p>
                {!objectHistoryKey && (historyQuery || domain || selectedKind !== "all") && (
                  <button type="button" onClick={() => {
                    setQueryText("");
                    setHistoryQuery("");
                    setSelectedKind("all");
                    resetSelection(undefined, false);
                  }}>清除筛选</button>
                )}
              </div>
            )}
            {!!displayRows.length && (
              <div className="version-history-scroll">
                <table className="version-analysis-table version-timeline" aria-label="历史版本列表">
                  <thead><tr>
                    <th scope="col">版本</th><th scope="col">时间</th><th scope="col">变更概览</th>
                  </tr></thead>
                  <tbody>{displayRows.map((item) => {
                    const selected = !!focused && itemId(item) === itemId(focused);
                    const domains = VERSION_DOMAINS.filter((value) => !!item.domain_counts?.[value]);
                    return (
                      <tr key={itemId(item)} data-selected={selected}
                        onClick={(event) => { if (!(event.target as Element).closest("button")) pick(item); }}>
                        <td>
                          <button type="button" aria-current={selected ? "true" : undefined} onClick={() => pick(item)}>
                            <strong title={itemTitle(item)}>{itemTitle(item)}</strong>
                            <small>{item.workspace_generation ? "记录 #" + item.workspace_generation + " · " : ""}
                              {item.item_kind === "release"
                                ? item.release_id === defaultReading?.value?.release_id ? "默认阅读版" : "命名版本"
                                : item.commit_id === current ? "当前工作区" : item.actor_name || "自动记录"}</small>
                          </button>
                        </td>
                        <td><time dateTime={item.created_at}>{date(item.created_at)}</time></td>
                        <td>
                          {domains.length ? domains.map((value) => (
                            <span className="version-history-count" key={value}>{VERSION_DOMAIN_LABELS[value]} {item.domain_counts?.[value]}</span>
                          )) : item.item_kind === "release" ? "已保存" : "—"}
                          {item.retained === false && <small>内容已清理</small>}
                        </td>
                      </tr>
                    );
                  })}</tbody>
                </table>
              </div>
            )}
            {nextPage != null && (
              <button
                type="button"
                disabled={working}
                onClick={loadOlder}
              >
                加载更多
              </button>
            )}
          </section>
          {focused ? (
            <section className="version-pane version-detail" aria-label="版本详情">
              <h2 ref={detailHeading} tabIndex={-1}>{itemTitle(focused)}</h2>
              <p className="version-muted">
                {focused.workspace_generation
                  ? "记录 #" + focused.workspace_generation + " · "
                  : ""}
                {date(focused.created_at)}
                {focused.actor_name && " · " + focused.actor_name}
              </p>
              {restored && focused.commit_id === restored.commit && (
                <div className="version-callout version-actions">
                  <span>这是新生成的恢复记录。</span>
                  <button type="button" onClick={() => navigate({
                    selected_commit: focused.commit_id,
                    selected_release: "",
                    version_read: "yes",
                    history_object: restored?.target?.object || "",
                    history_domain: restored?.target?.kind === "prototype" ? "prototypes"
                      : restored?.target?.kind === "document_package" ? "document_packages" : "documents",
                  })}>打开恢复后的内容</button>
                </div>
              )}
              {focused.retained === false && <p className="version-callout">此记录的内容已清理，时间和操作记录仍可查看。</p>}
              {focused.new_stored_bytes !== undefined && (
                <p className="version-muted">仅本次提交阶段新增对象编码量 {bytes(focused.new_stored_bytes)}</p>
              )}
              <div className="version-actions">
                <button
                  type="button"
                  className="version-primary"
                  disabled={focused.retained === false}
                  onClick={() => choose(focused, true)}
                >
                  查看这一版本
                </button>
                {locator(focused) && focused.retained !== false && current && (
                  <button type="button" onClick={() => compare(locator(focused), current, {
                    domain, object: route.history_object,
                  })}>
                    <GitCompare size={15} /> 与当前比较
                  </button>
                )}
                {focused.retained !== false && focused.commit_id && generation !== undefined && (
                  !objectHistoryKey ? (
                    <button type="button" disabled={working || !!restoreJob} onClick={() => prepare(focused)}>恢复到工作区</button>
                  ) : packageId ? (
                    packageActive && focused.after_ref !== null && (
                      <button type="button" disabled={working || !!restoreJob}
                        onClick={() => prepare(focused, packageId, "document_package")}>恢复此资料包</button>
                    )
                  ) : domain === "graphs" && focused.after_ref !== null ? (
                    <button type="button" disabled={working || !!restoreJob} onClick={() => choose(focused, true)}>
                      查看图谱恢复差异
                    </button>
                  ) : (domain === "documents" || domain === "prototypes") ? (
                    <button type="button" disabled={working || !!restoreJob} onClick={() =>
                      prepare(focused, route.history_object, domain === "prototypes" ? "prototype" : "document")
                    }>
                      {domain === "prototypes" ? "恢复此原型包" : "恢复此文档"}
                    </button>
                  ) : null
                )}
                {focused.retained !== false && (
                  <details className="version-more">
                    <summary>更多操作 <ChevronDown size={14} /></summary>
                    <div>
                  <button
                    type="button"
                    disabled={working}
                    onClick={() =>
                      void act(async () => {
                        const link = exactLocationUrl(route, {
                          view: "versions",
                          version_tab: "history",
                          version_read: "yes",
                          release: "",
                          history_object: route.history_object,
                          history_domain: route.history_domain,
                          selected_release: focused.release_id,
                          selected_commit: focused.release_id
                            ? ""
                            : focused.commit_id,
                        });
                        await navigator.clipboard.writeText(link);
                        setNotice("版本链接已复制。");
                      })
                    }
                  >
                    复制版本链接
                  </button>
                  {focused.commit_id && !focused.release_id && focused.workspace_generation !== undefined && generation !== undefined && (
                    <button type="button" disabled={working} onClick={() => {
                      setError(""); setErrorStatus(undefined); setNameTarget(focused);
                      setPinNamedCommit(true); setNameKey(crypto.randomUUID()); setName("");
                    }}>命名此版本</button>
                  )}
                  <FixedLibraryExport account={account} project={route.project} label="导出此版" {...(focused.release_id
                    ? { releaseId: focused.release_id } : { commitId: focused.commit_id })} />
                  {focused.release_id && permissions?.includes("knowledge:edit") && (
                    <button type="button" onClick={() => { setError(""); setTrashTarget(focused); }}>移入版本回收站</button>
                  )}
                {focused.release_id && focused.release_id !== defaultReading?.value?.release_id && canSetDefault && (
                  <button
                    type="button"
                    disabled={working}
                    onClick={() =>
                      void act(async () => {
                        await api(
                          base + "/versioning/default",
                          mutation("PUT", { release_id: focused.release_id }),
                        );
                        setNotice("默认阅读版本已更新。");
                        reload();
                      })
                    }
                  >
                    设为默认阅读版本
                  </button>
                )}
                    </div>
                  </details>
                )}
              </div>
              {focused.item_kind === "commit" &&
                focused.retained !== false &&
                focused.commit_id &&
                focused.commit_id !== current &&
                generation !== undefined && (
                  <details className="version-retention">
                    <summary>记录保留设置</summary>
                    <div className="version-actions">
                    {retention && retention.target === focused.commit_id ? (
                      <>
                        <span>
                          此记录的内容将退出保留范围，历史条目仍可查看。
                        </span>
                        <button
                          type="button"
                          onClick={() => setRetention(undefined)}
                        >
                          取消
                        </button>
                        <button
                          type="button"
                          disabled={working}
                          onClick={() =>
                            void act(async () => {
                              await api(
                                base +
                                  "/retention-plans/" +
                                  retention.plan_id +
                                  "/apply",
                                mutation("POST", {
                                  fingerprint: retention.fingerprint,
                                }),
                              );
                              setRetention(undefined);
                              setNotice("已更新历史保留范围。");
                              reload();
                            })
                          }
                        >
                          确认退出保留
                        </button>
                      </>
                    ) : (
                      <button
                        type="button"
                        disabled={working}
                        onClick={() =>
                          void act(async () => {
                            const target = focused.commit_id!;
                            const result = await api<{
                              plan_id: string;
                              fingerprint: string;
                              commit_ids: string[];
                            }>(
                              base + "/retention-plans",
                              mutation("POST", { commit_ids: [target] }),
                            );
                            if (!result.commit_ids.includes(target)) {
                              setNotice(
                                "该记录属于工作区或命名版本的保留范围。",
                              );
                              return;
                            }
                            setRetention({
                              target,
                              plan_id: result.plan_id,
                              fingerprint: result.fingerprint,
                            });
                          })
                        }
                      >
                        查看保留调整计划
                      </button>
                    )}
                    </div>
                  </details>
                )}
              {focused.retained !== false &&
                parent &&
                focused.commit_id && (
                  <section className="version-record-summary" aria-label="本次记录的变化">
                    <h3>本次记录的变化</h3>
                    <VersionComparison
                      key={focused.commit_id + ":" + (domain || "")}
                      parent={!packageId}
                      packageId={packageId || undefined}
                      summary
                      base={base}
                      project={route.project}
                      account={account}
                      from={parent}
                      to={focused.commit_id}
                      fromLabel={parentRecord ? itemTitle(parentRecord) +
                        (parentRecord.workspace_generation ? " · 记录 #" + parentRecord.workspace_generation : "") : "上一条记录"}
                      toLabel={itemTitle(focused) + (focused.workspace_generation ? " · 记录 #" + focused.workspace_generation : "")}
                      initialDomain={domain}
                      selectObject={route.history_object}
                      onCompare={(object, selectedDomain, offset) =>
                        compare(parent, focused.commit_id!, { object, domain: selectedDomain, offset })}
                    />
                  </section>
                )}
              {domain === "documents" && !objectHistoryKey && focused.item_kind === "commit" &&
                focused.retained !== false && focused.commit_id && !parent && (
                  <InitialVersionDocuments key={focused.commit_id} base={base} item={focused}
                    onOpen={(stableId) => choose(focused, true, stableId)} />
                )}
              {focused.release_id && !focused.commit_id && (
                <p className="version-muted">{packageId
                  ? "此旧版可查阅和比较包内资料。整项目恢复请从兼容入口选择此版本。"
                  : "这个旧保存版可直接查看，也可以选作版本对比的一端。"}</p>
              )}
            </section>
          ) : (
            <section className="version-pane version-detail" aria-label="版本详情">
              <h2>版本详情</h2>
              <p className="version-empty">选择一条历史记录，查看该版本的资料和变化。</p>
            </section>
          )}
        </div>
        </>
      ) : (
        <>
          {tab === "changes" ? (
            <section className="version-pane version-comparison-baseline" aria-label="最近变更基准">
              <p>
              {since
                ? since.release_id
                  ? "自「" + itemTitle(since) + "」以来"
                  : "自首次保留记录「" + itemTitle(since) + "」以来"
                : !recentBaseline
                  ? "正在读取比较基线…"
                  : !baselineError && "当前工作区尚无比较基线"}
              </p>
              {since && current && <p className="version-muted">已自动保存的内容 · 比较到{generation ? "工作区记录 #" + generation : "当前记录"}</p>}
            </section>
          ) : (
            <section className="version-pane version-pair-controls" aria-label="选择对比版本">
              {packageId && <p className="version-muted">比较范围 · {packageName || "此资料包"}</p>}
              <div className="version-pair-fields">
              {[
                ["基准版本", selectedFrom, "from"],
                ["比较版本", selectedTo, "to"],
              ].map(([label, value, side]) => (
                <label key={label} className={"version-field version-pair-" + side}>
                  <span>{label}</span>
                  <select
                    value={value}
                    onChange={(event) => setCompareDraft((draft) => ({ ...draft, [side]: event.target.value }))}
                  >
                    <option value="" disabled>
                      选择版本
                    </option>
                    {current && <option value={current}>当前工作区{generation ? " · 记录 #" + generation : ""}</option>}
                    {value && value !== current &&
                      !comparisonOptions.some((item) => locator(item) === value) && (
                        <option value={value}>{nameFor(value, side === "from" ? left?.value : right?.value)}</option>
                      )}
                    {comparisonOptions.filter((item) => locator(item) !== current).map((item) => (
                      <option key={itemId(item)} value={locator(item)}>
                        {itemTitle(item)} · {date(item.created_at)}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
              <button
                type="button"
                disabled={!selectedFrom || !selectedTo}
                onClick={() => {
                  if (selectedFrom === before && selectedTo === after) {
                    compare(after, before, { domain, object: route.history_object, offset: compareOffset });
                  } else {
                    setCompareDraft({ from: selectedTo, to: selectedFrom });
                  }
                }}
                aria-label="交换比较两端"
                className="version-pair-swap"
              >
                <ArrowLeftRight size={16} />
              </button>
              <button type="button" className="version-primary version-pair-start"
                disabled={!selectedFrom || !selectedTo || selectedFrom === selectedTo}
                onClick={() => {
                  setCompareDraft({});
                  const samePair = selectedFrom === before && selectedTo === after;
                  compare(selectedFrom, selectedTo, {
                    domain, object: samePair ? route.history_object : undefined,
                    offset: samePair ? compareOffset : undefined,
                  });
                }}>
                开始比较
              </button>
              </div>
              <div className="version-actions version-picker-footer">
                {before && after && (selectedFrom !== before || selectedTo !== after) && (
                  <p className="version-muted" role="status">版本选择已更改，点击「开始比较」更新下方结果。</p>
                )}
                {nextPage != null && <button type="button" disabled={working} onClick={loadOlder}>加载更早的版本</button>}
              </div>
            </section>
          )}
          {workbenchChanged && (
            <div className="version-callout version-actions">
              <span>工作区已有更新，当前比较保留原来的两端。</span>
              <button type="button" onClick={() => tab === "changes" ? reload() :
                before && compare(before, liveCommit, { domain, object: route.history_object })}>
                用最新工作区重新比较
              </button>
            </div>
          )}
          {before && after ? (
            <div className={tab === "changes" ? "version-pane version-recent-result" : undefined}>
              <VersionComparison
                key={tab + ":" + before + ":" + after}
                base={base}
                project={route.project}
                account={account}
                from={before}
                to={after}
                fromLabel={tab === "changes" && since ? itemTitle(since) : nameFor(before, left?.value)}
                toLabel={nameFor(after, right?.value)}
                initialDomain={domain}
                initialOffset={compareOffset}
                packageId={packageId || undefined}
                selectObject={packageId ? undefined : route.history_object}
                summary={tab === "changes"}
                onPosition={tab === "compare" && !packageId ? (object, selectedDomain, offset) =>
                  compare(before, after, { object, domain: selectedDomain, offset }) : undefined}
                onCompare={(object, selectedDomain, offset) => compare(before, after, { object, domain: selectedDomain, offset })}
              />
            </div>
          ) : tab === "compare" && <p className="version-callout">选定两端后即可按文档、原型、图谱等类型查看差异。</p>}
        </>
      )}
      </div>
      {versionTrashOpen && <VersionTrash base={base} onClose={() => setVersionTrashOpen(false)} onRestore={reload} />}
      {trashTarget && <Modal title="移入版本回收站" focusHeading onClose={() => { if (!working) setTrashTarget(undefined); }}>
        <p>「{itemTitle(trashTarget)}」将从命名版本列表移除。之后可在版本回收站还原。</p>
        {error && <p role="alert">{error}</p>}
        <div className="version-actions">
          <button type="button" disabled={working} onClick={() => setTrashTarget(undefined)}>取消</button>
          <button type="button" disabled={working} onClick={() => void act(async () => {
            await api(base + "/versions/" + encodeURIComponent(trashTarget.release_id!) + "/trash", mutation("POST", { deleted: true }));
            setTrashTarget(undefined);
            setNotice("已移入版本回收站。");
            resetSelection();
            reload();
          })}>确认移除版本</button>
        </div>
      </Modal>}
      {name !== null && (
        <Modal
          title={pinNamedCommit ? "命名此版本" : "命名当前版本"}
          onClose={() => {
            if (!working) setName(null);
          }}
        >
          <form onSubmit={saveName}>
            <p>命名对象 · {nameTarget?.workspace_generation ? "记录 #" + nameTarget.workspace_generation : "当前工作区"}</p>
            <p className="version-muted">命名用于标识此时的资料状态，之后可以回看、比较或从这里恢复。</p>
            <label>
              版本名称
              <input
                autoFocus
                value={name}
                maxLength={160}
                required
                disabled={working}
                placeholder="例如：收费规则确认版"
                onChange={(event) => {
                  setName(event.target.value);
                  setNameKey(crypto.randomUUID());
                }}
              />
            </label>
            {error && <p role="alert">{error}</p>}
            {(errorStatus === 409 || errorStatus === 412) && (
              <button type="button" disabled={working} onClick={() => void act(async () => {
                const next = await api<Partial<Commit>>(base + "/versioning/context");
                if (!pinNamedCommit) setNameTarget(next);
                setNameKey(crypto.randomUUID());
                reload();
              })}>{pinNamedCommit ? "刷新工作区代次" : "改用最新工作区记录"}</button>
            )}
            <div className="version-actions">
              <button
                type="button"
                disabled={working}
                onClick={() => setName(null)}
              >
                取消
              </button>
              <button
                type="submit"
                className="version-primary"
                disabled={working || !name.trim()}
              >
                保存名称
              </button>
            </div>
          </form>
        </Modal>
      )}
      {intent && (
        <Modal
          focusHeading
          title={
            intent.kind === "document_package"
              ? "恢复此资料包"
              : intent.kind === "prototype"
              ? "恢复此原型包"
              : intent.object
                ? "恢复此文档"
                : "恢复到工作区"
          }
          onClose={() => {
            if (!working) setIntent(undefined);
          }}
        >
          <dl className="version-restore-scope">
            <dt>来源版本</dt><dd>{itemTitle(intent.item)}</dd>
            <dt>应用到</dt><dd>{plan?.workspace_generation
              ? "当前工作区 · 记录 #" + plan.workspace_generation : "当前工作区"}</dd>
            <dt>恢复范围</dt><dd>{intent.kind === "document_package" ? (packageName || "此资料包") + "及其文档和章节"
              : intent.kind === "prototype" ? "此原型包及其资源"
              : intent.kind === "graph" ? "仅此图谱"
              : intent.object ? "整篇文档及其相关资源" : "整个项目的资料状态"}</dd>
          </dl>
          {working && !plan && <p role="status">正在计算恢复影响…</p>}
          {plan && (
            <>
              <p>
                <Clock3 size={14} /> 计划有效至 {date(plan.expires_at)}
              </p>
              {plan.no_op ? (
                <p>所选资料已与工作区一致。</p>
              ) : (
                <ul>
                  {Object.entries(plan.changes).map(([key, count]) => (
                    <li key={key}>
                      {collectionNames[key] || key} {count} 项
                    </li>
                  ))}
                </ul>
              )}
              {!plan.no_op && plan.affected_members && (
                <p>包内成员 · 新增 {plan.affected_members.added || 0} · 更新 {plan.affected_members.modified || 0}
                  {" · 移出 " + (plan.affected_members.removed || 0)}。</p>
              )}
              {!plan.no_op && (
                <p>
                  恢复前将核对 {plan.dependency_objects} 个对象，共{" "}
                  {bytes(plan.dependency_bytes)}。
                </p>
              )}
              {!!plan.affected_references?.revalidate && (
                <p>
                  其他文档的正文会保留，其中{" "}
                  {plan.affected_references.revalidate} 条引用需重新核对。
                </p>
              )}
              {!plan.no_op && <p className="version-callout">恢复会写入一条新记录。此后的历史仍然保留。</p>}
            </>
          )}
          {error && <p role="alert">{error}</p>}
          {expired && <p role="alert">恢复计划已过期，需要按当前工作区重新核对。</p>}
          <div className="version-actions">
            <button
              type="button"
              disabled={working}
              onClick={() => setIntent(undefined)}
            >
              {plan?.no_op ? "完成" : "取消"}
            </button>
            {(expired || errorStatus === 409 || errorStatus === 412) && (
              <button type="button" disabled={working} onClick={() => calculateRestore(intent, true)}>重新核对恢复计划</button>
            )}
            {plan && !plan.no_op && !expired && errorStatus !== 409 && errorStatus !== 412 && (
              <button
                type="button"
                className="version-primary"
                disabled={working}
                onClick={apply}
              >
                {working ? "正在提交恢复" : "确认恢复"}
              </button>
            )}
          </div>
        </Modal>
      )}
    </section>
  );
}
