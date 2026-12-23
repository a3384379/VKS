import { lazy, Suspense, useEffect, useId, useRef, useState, type ReactNode } from "react";
import {
  ArrowUpRight, Check, ChevronRight, FileText, FolderSync, History, Layers,
  Link2, LoaderCircle, Monitor, Plus, RefreshCw, RotateCcw, Search, Trash2, UploadCloud,
} from "lucide-react";
import { api, ApiError, date, mutation } from "../../web/src/api";
import { keepModalFocus } from "./dialogFocus";
import { FileDownloadLink } from "./FileDownloadLink";
import { FixedLibraryExport } from "./FixedLibraryExport";
import { GraphMaterialPanel } from "./GraphMaterialPanel";
import { MigrationRecord, migrating, type MaterialJob } from "./MaterialMigrationRecord";
import { uploadMaterialFiles } from "./materialUpload";
import { useDirectories } from "./DirectorySession";
import { useMaterialPages } from "./useMaterialPages";
import "./Materials.css";

const LegacyMaterials = lazy(() => import("./LegacyMaterials").then(module => ({ default: module.LegacyMaterials })));

type Kind = "prototype" | "documents";
type Category = Kind | "graph";
type Status = "all" | "active" | "inactive";
type Tab = "current" | "pending" | "trash";
type Revision = {
  package_id: string;
  revision_id: string;
  name: string;
  kind: Kind;
  documents: number;
  sections: number;
  target_count: number;
  created_at: string;
  warnings?: string[];
  changes?: Record<string, number>;
  unchanged?: boolean;
  preview?: { items: { name: string; action: "added" | "updated" | "removed"; kind: string }[]; truncated: boolean };
};
type Pending = Revision & {
  item_id: string;
  status: "ready" | "stale";
  base_generation: number;
  base_selection_version: number;
  expires_at: string;
};
type Material = {
  id: string;
  name: string;
  kind: Kind;
  active_revision_id: string | null;
  last_effective_revision_id: string | null;
  revision?: Revision | null;
  can_reactivate: boolean;
  source?: { label: string };
  sync?: {
    source_id?: string; paired: boolean; paused: boolean; pending: number;
    applied?: string; applied_revision?: string; original_pending?: boolean;
  } | null;
};
type Current = {
  analysis_set_id: string;
  selection_version: number;
  workspace_generation: number | null;
  commit_id: string | null;
  editable: boolean;
  can_import?: boolean;
  can_export?: boolean;
  can_view_history?: boolean;
  legacy_compatible?: boolean;
  primary_package_id: string | null;
  packages: Material[];
  next_cursor?: string | null;
  pending_count: number;
};
type PendingPage = { items: Pending[]; next_cursor?: string | null };
type TrashPage = {
  items: { id: string; name: string; deleted_at: string }[];
  next_cursor?: string | null;
};
type Result = {
  analysis_set_id: string;
  selection_version: number;
  commit_id?: string;
  no_change?: boolean;
  migration?: Record<string, number>;
  job_id?: string;
};
type Position = { search: string; status: Status; tab: Tab; pages: number; scroll: number; category?: Category };
type HistoryTarget = { id: string; kind: Kind; name: string; focus: string; position: Position };
type Props = {
  project: string;
  analysis: string;
  accountId: string;
  selectionVersion?: number;
  position?: Position;
  graphDocuments?: { id: string; revision_id: string; name: string; path: string; package_id?: string | null }[];
  onReadGraphDocument: (revision: string, position: Position) => void;
  onChanged: (result: Result) => Promise<void>;
  onSync: (target: { id: string; kind: Kind; sourceId?: string }) => void;
  onAI: () => void;
  onAssociations: () => void;
  onStorage: () => void;
  onOpenCurrent: () => void;
  onVersions: (releaseId?: string) => void;
  onHistory: (target: HistoryTarget) => void;
  onCommit: (commitId: string, position: Position) => void;
  onApplying: (active: boolean) => void;
};

function PackageIcon({ kind }: { kind: Kind }) {
  const Icon = kind === "prototype" ? Monitor : FileText;
  return <span className={`materials-icon ${kind}`}><Icon size={19} aria-hidden="true" /></span>;
}

function revisionLabel(revision?: Revision | null) {
  return revision?.revision_id.slice(0, 8) || "—";
}

function Modal({ title, children, busy, onClose }: {
  title: string; children: ReactNode; busy?: boolean; onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const heading = useId();
  useEffect(() => {
    const dialog = ref.current!;
    const previous = document.activeElement;
    dialog.showModal();
    dialog.querySelector<HTMLElement>("[data-initial-focus]")?.focus();
    return () => {
      dialog.close();
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true });
    };
  }, []);
  return <dialog ref={ref} className="materials-modal" aria-labelledby={heading} onKeyDown={keepModalFocus} onCancel={event => {
    event.preventDefault();
    if (!busy) onClose();
  }}>
    <h2 id={heading} tabIndex={-1} data-initial-focus>{title}</h2>
    {children}
  </dialog>;
}

function ReadState({ error, loading, empty, retry }: {
  error?: string; loading?: boolean; empty?: string; retry: () => void;
}) {
  if (error) return <div className="materials-message" role="alert">
    <p>{error}</p><button type="button" onClick={retry}>重试读取</button>
  </div>;
  if (loading) return <p className="materials-message" role="status">正在读取…</p>;
  return empty ? <p className="materials-message">{empty}</p> : null;
}

const states = [
  ["current", "当前资料"], ["pending", "待应用"], ["trash", "回收站"],
] as const;
const materialCategories = [
  ["documents", "文档"], ["prototype", "模型"], ["graph", "图谱资料"],
] as const;

const changeLabels: Record<string, string> = {
  added: "新增", updated: "修改", modified: "修改", changed: "修改", removed: "移出", unchanged: "复用",
  updated_documents: "更新文档", added_documents: "新增文档", removed_documents: "移出文档",
  new_documents: "新增文档", retained_documents: "保留文档",
};
const changeKinds: Record<string, string> = { document: "文档", section: "章节", file: "文件" };

type Selection = {
  prepared_item_ids?: string[];
  reenable_package_ids?: string[];
  remove_package_ids?: string[];
  primary_package_id?: string;
  replace_all?: boolean;
};
type Activation = { key: string; selectionVersion: number; payload: Selection & {
  analysis_set_id: string; workspace_generation: number; auto_migrate: true; revision_ids: string[];
} };

function restoreActivation(storageKey: string, analysis: string): Activation | undefined {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || "null") as Activation | null;
    if (saved?.payload?.analysis_set_id === analysis && typeof saved.key === "string" && Number.isInteger(saved.selectionVersion))
      return saved;
  } catch {
    // The session may not allow temporary storage.
  }
}

export function Materials(props: Props) {
  const { project, analysis, accountId, position, selectionVersion, onChanged, onApplying } = props;
  const activationKey = `vks.materials.activation.${accountId}:${project}:${analysis}`;
  const [unconfirmed, setUnconfirmed] = useState(() => restoreActivation(activationKey, analysis));
  const [tab, setTab] = useState<Tab>(position?.tab || "current");
  const [category, setCategory] = useState<Category>(position?.category || "documents");
  const [search, setSearch] = useState(position?.search || "");
  const [query, setQuery] = useState(search);
  const [status, setStatus] = useState<Status>(position?.status || "all");
  const [returnPages, setReturnPages] = useState(position?.pages || 1);
  const restoreScroll = useRef(position?.scroll);
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState("");
  const working = useRef(false);
  const upload = useRef<AbortController | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [foundPackage, setFoundPackage] = useState<string>();
  const receiptFocus = useRef<HTMLDivElement>(null);
  const [receipt, setReceipt] = useState<Result>();
  const [taskOpen, setTaskOpen] = useState(false);
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [replaceAll, setReplaceAll] = useState(false);
  const [choice, setChoice] = useState<{ title: string; detail: ReactNode; label: string; run: () => Promise<void> }>();
  const [replacement, setReplacement] = useState<{ generation: number; selection: number; packages: Material[] }>();
  const [importTarget, setImportTarget] = useState<Material | "new">();
  const [updateSuggestion, setUpdateSuggestion] = useState<{ id: string; name: string }>();

  const prefix = `/api/v3/projects/${project}/materials`;
  const params = new URLSearchParams({ analysis_set_id: analysis, limit: "50" });
  const currentPath = `${prefix}/current?${params}`;
  const filteredPath = `${currentPath}&category=${category}${
    category === "graph" ? "" : `&status=${status}&q=${encodeURIComponent(query)}`
  }`;
  const { jobs } = useDirectories();
  const local = Object.values(jobs).filter(j => j.grant.project === project && j.grant.analysis === analysis);
  const saved = Math.max(0, ...local.map(j => j.saved ?? 0));
  const version = `${refresh}:${selectionVersion ?? ""}:${saved}`;
  const current = useMaterialPages<Current>(filteredPath, `${refresh}:${saved}`, returnPages, selectionVersion);
  const data = current.pages[0] || current.last;
  const pending = useMaterialPages<PendingPage>(data?.can_import && tab === "pending" ? `${prefix}/pending?${params}` : "", version);
  const trash = useMaterialPages<TrashPage>(data && tab === "trash" ? `${prefix}/trash?${params}` : "", version);
  const packages = current.pages.flatMap(page => page.packages);
  const pendingItems = pending.pages.flatMap(page => page.items);
  const selectedIds = new Set(pendingItems.filter(item => selected[item.item_id] && item.status === "ready").map(item => item.item_id));
  const selectedItems = pendingItems.filter(item => selectedIds.has(item.item_id));
  const chosenPackages = new Set(selectedItems.map(item => item.package_id));
  const exactReplacement = replacement && replacement.generation === data?.workspace_generation
    && replacement.selection === data.selection_version ? replacement : undefined;
  const removed = exactReplacement?.packages.filter(item => !chosenPackages.has(item.id));
  const legacy = data?.legacy_compatible ?? data?.workspace_generation === null;
  const scopeWritable = data?.workspace_generation != null;
  const editable = scopeWritable && !!data?.editable;
  const canImport = editable && (data.can_import ?? true);
  const watching = tab === "current" && packages.some(p => p.sync?.paired && !p.sync.paused);
  const transferring = local.some(j => j.phase === "checking");
  useEffect(() => {
    if (!watching || transferring || busy || importTarget || choice) return;
    const check = () => {
      if (!document.hidden && !working.current) setRefresh(v => v + 1);
    };
    document.addEventListener("visibilitychange", check);
    const timer = window.setInterval(check, 30000);
    return () => {
      document.removeEventListener("visibilitychange", check);
      window.clearInterval(timer);
    };
  }, [watching, transferring, busy, importTarget, choice]);
  const canHistory = data?.can_view_history ?? !!data?.commit_id;
  const origin = () => ({
    tab, category, search, status, pages: current.pages.length || 1,
    scroll: document.querySelector<HTMLElement>(".materials-workspace")?.scrollTop ?? 0,
  });

  useEffect(() => {
    if (query === search) return;
    const timer = window.setTimeout(() => {
      setReturnPages(1);
      setQuery(search);
    }, 180);
    return () => window.clearTimeout(timer);
  }, [query, search]);
  useEffect(() => {
    if (!current.pages.length || restoreScroll.current === undefined) return;
    const scroll = restoreScroll.current;
    restoreScroll.current = undefined;
    const root = document.querySelector(".materials-workspace");
    if (root) root.scrollTop = scroll;
    else window.scrollTo({ top: scroll });
  }, [current.pages.length]);
  useEffect(() => () => upload.current?.abort(), []);
  useEffect(() => {
    if (!foundPackage || !notice) return;
    const focused = document.activeElement;
    if (focused !== document.body && focused !== receiptFocus.current) return;
    const row = document.getElementById("material-package-" + foundPackage);
    if (row) {
      row.focus();
      setFoundPackage(undefined);
    } else {
      receiptFocus.current?.focus();
    }
  }, [current.pages, foundPackage, notice]);


  function selectTab(next: Tab, nextCategory = category) {
    setTab(next);
    if (new URLSearchParams(location.hash.slice(1)).get("view") === "materials")
      history.replaceState({ ...history.state, vksMaterialsPosition: {
        ...origin(), tab: next, category: nextCategory, scroll: 0,
      } }, "");
    setError("");
  }

  function rememberActivation(operation?: Activation) {
    setUnconfirmed(operation);
    try {
      if (operation) sessionStorage.setItem(activationKey, JSON.stringify(operation));
      else sessionStorage.removeItem(activationKey);
    } catch {
      // A retry remains available while this page stays open.
    }
  }

  async function work(label: string, run: () => Promise<void>, applying = false) {
    if (working.current) return;
    working.current = true;
    setBusy(label);
    setError("");
    setNotice("");
    setReceipt(undefined);
    if (applying) onApplying(true);
    try {
      await run();
    } catch (failure) {
      if ((failure as Error).name !== "AbortError") setError((failure as Error).message);
      if (failure instanceof ApiError) {
        const details = failure.details as { package_id?: string; name?: string } | undefined;
        if (failure.code === "VKS_MATERIAL_UPDATE_REQUIRED" && details?.package_id && details.name)
          setUpdateSuggestion({ id: details.package_id, name: details.name });
        if ([409, 412].includes(failure.status)) {
          setRefresh(value => value + 1);
          setReplacement(undefined);
        }
      }
    } finally {
      working.current = false;
      setBusy("");
      if (applying) onApplying(false);
    }
  }

  async function prepare(fields: { kind: Kind; name: string; entry: string; files: File[]; target: string | null }) {
    if (!data || working.current) return;
    const controller = new AbortController();
    upload.current = controller;
    await work("正在上传并预检…", async () => {
      const { files, target, ...metadata } = fields;
      const ids = await uploadMaterialFiles(project, files, controller.signal, setBusy);
      setBusy("正在核对内容变化…");
      const item = await api<Pending>(`${prefix}/prepare`, {
        ...mutation("POST", {
          analysis_set_id: analysis, ...metadata, package_id: target,
          artifact_ids: ids, stage: true,
        }, data.selection_version),
        signal: controller.signal,
      });
      setImportTarget(undefined);
      setUpdateSuggestion(undefined);
      if (item.unchanged) {
        setNotice("资料内容未变化，已保留当前修订。");
      } else {
        setSelected(previous => {
          const next = { ...previous, [item.item_id]: true };
          for (const older of pendingItems)
            if (older.package_id === item.package_id) next[older.item_id] = false;
          return next;
        });
        selectTab("pending");
        setNotice("预检已完成，核对后可应用到当前工作区。");
      }
      setRefresh(value => value + 1);
    });
    upload.current = null;
  }

  async function activate(selection?: Selection) {
    if (working.current || !canImport || !data || data.workspace_generation === null) return;
    if (selection && unconfirmed) return;
    const operation: Activation | undefined = selection ? {
      key: crypto.randomUUID(), selectionVersion: data.selection_version,
      payload: {
        analysis_set_id: analysis, workspace_generation: data.workspace_generation,
        auto_migrate: true, revision_ids: [], ...selection,
      },
    } : unconfirmed;
    if (!operation) return;

    await work("正在应用资料变更…", async () => {
      rememberActivation(operation);
      try {
        const init = mutation("POST", operation.payload, operation.selectionVersion);
        const headers = new Headers(init.headers);
        headers.set("Idempotency-Key", operation.key);
        const result = await api<Result>(`${prefix}/activate`, { ...init, headers });
        rememberActivation(undefined);
        setChoice(undefined);
        setReceipt(result);
        setRefresh(value => value + 1);
        if (operation.payload.prepared_item_ids) {
          setSelected({});
          setReplaceAll(false);
          setReplacement(undefined);
          selectTab("current");
        }
        setNotice(result.no_change ? "当前资料组成没有变化。" : "资料变更已生效。");
        if (!result.no_change) {
          try {
            await onChanged(result);
          } catch {
            setError("资料已生效。工作台刷新失败，请重新打开项目后查看。");
          }
        }
      } catch (failure) {
        setChoice(undefined);
        if (failure instanceof ApiError && failure.status >= 400 && failure.status < 500 && ![408, 429].includes(failure.status))
          rememberActivation(undefined);
        throw failure;
      }
    }, true);
  }

  async function updatePending(item: Pending, action: "cancel" | "recheck") {
    if (!data) return;
    await work(action === "cancel" ? "正在取消预检…" : "正在重新核对…", async () => {
      await api(`${prefix}/pending/${item.item_id}/${action}`, mutation("POST", {
        analysis_set_id: analysis,
      }, data.selection_version));
      setRefresh(value => value + 1);
      setNotice(action === "cancel" ? "已放弃这项预检。" : "预检基线已更新，请核对差异。");
    });
  }

  async function setDeleted(id: string, deleted: boolean, name?: string) {
    if (!data) return;
    await work(deleted ? "正在移入回收站…" : "正在找回资料包…", async () => {
      await api(`${prefix}/trash`, mutation("POST", {
        analysis_set_id: analysis, kind: "package", target_id: id, deleted,
      }, data.selection_version));
      setChoice(undefined);
      setRefresh(value => value + 1);
      setNotice(deleted ? "资料包已移入回收站。" : "资料包已找回，当前为停用。");
      if (!deleted) {
        const searchName = (name || "").slice(0, 120);
        setSearch(searchName);
        setQuery(searchName);
        setStatus("inactive");
        setReturnPages(1);
        selectTab("current");
        setFoundPackage(id);
      }
    });
  }

  async function loadReplacement() {
    if (!data || data.workspace_generation === null) return;
    const { workspace_generation: generation, selection_version: selection } = data;
    await work("正在读取整组替换范围…", async () => {
      const active: Material[] = [];
      let cursor: string | null | undefined;
      do {
        const page = await api<Current>(
          `${currentPath}&status=active${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
        );
        if (page.selection_version !== data.selection_version || page.workspace_generation !== data.workspace_generation)
          throw new ApiError("工作区已更新，请重新核对待应用项。", 409, "VKS_VERSION_CONFLICT");
        active.push(...page.packages);
        cursor = page.next_cursor;
      } while (cursor);
      setReplacement({ generation, selection, packages: active });
      setReplaceAll(true);
    });
  }

  function openImport(target: Material | "new") {
    setError("");
    setUpdateSuggestion(undefined);
    setImportTarget(target);
  }

  function openHistory(item: Material) {
    props.onHistory({ id: item.id, kind: item.kind, name: item.name, focus: `material-history-${item.id}`, position: origin() });
  }

  if (legacy) return <Suspense fallback={<p role="status">正在打开兼容资料管理…</p>}>
    <LegacyMaterials {...props} />
  </Suspense>;

  return <section className="materials-page materials-workspace" aria-labelledby="materials-title">
    <header className="materials-heading">
      <div>
        <h1 id="materials-title">资料管理</h1>
      </div>
      <div className="materials-actions">
        <FixedLibraryExport account={accountId} project={project} disabled={!data || !(data.can_export ?? editable)} label="导出当前成品库" />
        <button type="button" className="primary" disabled={!!busy || !canImport} onClick={() => openImport("new")}>
          <Plus size={17} aria-hidden="true" />导入资料
        </button>
      </div>
    </header>

    <div className="materials-navigation">
      <nav className="materials-tabs" aria-label="资料分类">
        {materialCategories.map(([key, label]) => <button key={key} type="button"
          aria-pressed={tab === "current" && category === key}
          onClick={() => {
            if (key !== category) {
              setCategory(key);
              setReturnPages(1);
              setStatus("all");
              setSearch("");
              setQuery("");
            }
            selectTab("current", key);
          }}>{label}</button>)}
      </nav>
      <nav className="materials-tabs materials-utility-tabs" aria-label="资料范围">
        {states.filter(([key]) => key !== "current").map(([key, label]) => <button key={key} type="button"
          aria-current={tab === key ? "page" : undefined} onClick={() => selectTab(key)}>
          {label}{key === "pending" && !!data?.pending_count && <small>{data.pending_count}</small>}
        </button>)}
      </nav>
    </div>
    {data && !scopeWritable && <div className="banner" role="status">
      <span>此资料范围可供查看。应用变更需要可编辑的当前工作区。</span>
      <button type="button" onClick={props.onOpenCurrent}>打开当前工作区</button>
    </div>}
    {unconfirmed && !busy && <div className="banner" role="status">
      <span>上次应用的结果尚未确认。</span>
      <button type="button" disabled={!canImport} onClick={() => void activate()}>重试上次应用</button>
      <button type="button" onClick={() => { rememberActivation(undefined); setRefresh(value => value + 1); }}>清除提示</button>
    </div>}
    {error && !choice && !importTarget && <p className="banner error" role="alert">{error}</p>}
    {busy && !choice && !importTarget && <p className="materials-progress" role="status"><LoaderCircle size={17} className="spin" />{busy}</p>}
    {notice && <div className="banner success materials-receipt" role="status" ref={receiptFocus} tabIndex={-1}>
      <Check size={17} aria-hidden="true" /><span>{notice}</span>
      {canHistory && receipt?.commit_id && !receipt.no_change && <button id="material-change-receipt" type="button" onClick={() => props.onCommit(receipt.commit_id!, origin())}>
        查看本次变更 <ArrowUpRight size={14} aria-hidden="true" />
      </button>}
      {(receipt?.job_id || Boolean(receipt?.migration?.reassociate)) && <button type="button" onClick={() => setTaskOpen(true)}>查看引用检查</button>}
    </div>}

    {!data && <ReadState error={current.error} loading={!current.error} retry={current.retry} />}
    {data && <div className={`materials-dashboard${tab === "current" && category === "graph" ? " graph-material-dashboard" : ""}`}>
      {tab === "current" && category === "graph" && (
        current.loading && !current.pages.length || current.error
          ? <section className="materials-card"><ReadState error={current.error} loading={current.loading} retry={current.retry} /></section>
          : <GraphMaterialPanel packages={packages} documents={props.graphDocuments || []}
            onOpen={(revision) => props.onReadGraphDocument(revision, origin())}
            onHistory={canHistory ? openHistory : undefined} more={current.more} onMore={current.next} />
      )}
      {tab === "current" && category !== "graph" && <section className="materials-card" aria-labelledby="materials-list-title">
        <div className="materials-card-heading"><h2 id="materials-list-title">{category === "prototype" ? "模型资料" : "文档资料"}</h2></div>
        <div className="materials-filters">
          <label className="materials-search"><Search size={16} aria-hidden="true" />
            <input aria-label="搜索资料包" value={search} placeholder="搜索资料包" maxLength={120}
              onChange={event => setSearch(event.target.value)} />
          </label>
          <select aria-label="使用状态" value={status} onChange={event => {
            setReturnPages(1);
            setStatus(event.target.value as Status);
          }}>
            <option value="all">全部状态</option><option value="active">已启用</option><option value="inactive">已停用</option>
          </select>
        </div>
        <div aria-busy={current.loading}>
          {!!packages.length && <table className="materials-table" aria-label="当前资料包">
            <thead><tr><th scope="col">名称与内容</th><th scope="col">使用状态</th><th scope="col">生效修订</th><th scope="col">操作</th></tr></thead>
            <tbody>{packages.map(item => {
              const active = !!item.active_revision_id;
              const primary = data.primary_package_id === item.id;
              const link = item.sync;
              const job = link?.source_id && jobs[link.source_id];
              const progress = job && job.phase === "checking" ? job.info : "";
              const syncLabel = !link?.paired ? "设置同步" : link.paused ? "同步已暂停" :
                job && job.phase === "offline" ? "等待联网" :
                job && job.phase === "permission" ? "等待浏览器授权" :
                progress ? progress : job && job.phase === "error" ? "同步失败" :
                link.pending ? `${link.pending} 项待同步` :
                link.original_pending && link.applied_revision === item.active_revision_id ? "正文已同步 · 原件未更新" :
                link.applied_revision === item.active_revision_id ?
                "已同步 · " + date(link.applied) : link.applied_revision ? "已另行更新" : "已配对";
              return <tr key={item.id}>
                <th scope="row" id={"material-package-" + item.id} tabIndex={-1}><div className="materials-name"><PackageIcon kind={item.kind} />
                  <div><strong>{item.name}</strong><small>{item.kind === "prototype" ? "交互原型" : "知识文档"}
                    {item.kind === "documents" && item.revision ? ` · ${item.revision.documents} 篇文档` : ""}
                  </small></div>
                </div></th>
                <td><span className={`materials-badge ${active ? "active" : ""}`}>{active ? "已启用" : "已停用"}</span>
                  {primary && <small>主原型</small>}</td>
                <td><code title={item.revision?.revision_id}>{active || item.last_effective_revision_id ? revisionLabel(item.revision) : "未记录"}</code>
                  {link && canImport ? <button type="button" className="materials-sync-link" disabled={!!busy}
                    aria-label={`资料同步 ${item.name} · ${syncLabel}`} title={syncLabel}
                    onClick={() => props.onSync({ id: item.id, kind: item.kind, sourceId: link.source_id })}>
                    <FolderSync size={14} aria-hidden="true" /><span>{syncLabel}</span>
                  </button> : <small>{item.source?.label || "来源未记录"}</small>}</td>
                <td><div className="materials-row-actions">
                  <button type="button" disabled={!!busy || !canImport} aria-label={`更新资料 ${item.name}`} onClick={() => openImport(item)}>更新</button>
                  <button type="button" id={`material-history-${item.id}`} aria-label={`查看历史 ${item.name}`} disabled={!canHistory} onClick={() => openHistory(item)}>历史</button>
                  {canImport && <details className="materials-row-menu" onKeyDown={event => {
                    if (event.key !== "Escape") return;
                    event.currentTarget.open = false;
                    event.currentTarget.querySelector("summary")?.focus();
                  }}>
                    <summary aria-label={`更多操作 ${item.name}`}>更多</summary>
                    <div className="materials-row-popover" onClick={event => {
                      const menu = event.currentTarget.closest("details");
                      if (menu) {
                        menu.querySelector("summary")?.focus();
                        menu.open = false;
                      }
                    }}>
                      {active ? <button type="button" disabled={!!busy || !!unconfirmed} onClick={() => setChoice({
                        title: `停用「${item.name}」`,
                        detail: <>资料将移出当前工作区，已生效修订和历史会保留。{primary && " 当前主原型将重新选定，若没有可用原型则留空。"}</>,
                        label: "确认停用", run: () => activate({ remove_package_ids: [item.id] }),
                      })}>停用</button> : <>
                        <button type="button" disabled={!!busy || (item.can_reactivate ? !!unconfirmed : !canHistory)} onClick={() => {
                          if (!item.can_reactivate) { openHistory(item); return; }
                          setChoice({
                            title: `重新启用「${item.name}」`,
                            detail: <>将重新使用停用时的生效修订 <code>{revisionLabel(item.revision)}</code>。待应用的更新继续保留。</>,
                            label: "确认启用", run: () => activate({ reenable_package_ids: [item.id] }),
                          });
                        }}>{item.can_reactivate ? "重新启用" : "查看可用历史修订"}</button>
                        <button type="button" disabled={!!busy} onClick={() => setChoice({
                          title: `移入回收站「${item.name}」`,
                          detail: "资料包可从回收站找回，已有版本仍可读取。", label: "移入回收站",
                          run: () => setDeleted(item.id, true),
                        })}>移入回收站</button>
                      </>}
                      {active && item.kind === "prototype" && !primary && <button type="button" disabled={!!busy || !!unconfirmed}
                        onClick={() => void activate({ primary_package_id: item.id })}>设为主原型</button>}
                    </div>
                  </details>}
                </div></td>
              </tr>;
            })}</tbody>
          </table>}
          <ReadState error={current.error} loading={current.loading && !packages.length}
            empty={!packages.length ? search || status !== "all" ? "没有符合筛选条件的资料包。" : "项目还没有资料包。" : undefined}
            retry={current.retry} />
          {current.more && <div className="materials-page-actions"><button type="button" onClick={current.next} disabled={current.loading}>
            {current.loading ? "正在加载…" : "加载更多资料包"}
          </button></div>}
        </div>
      </section>}

      {tab === "pending" && <section className="materials-card" aria-labelledby="materials-pending-title">
        <div className="materials-card-heading"><h2 id="materials-pending-title">预检结果</h2></div>
        <ReadState error={pending.error} loading={pending.loading && !pendingItems.length} retry={pending.retry}
          empty={!canImport ? "当前权限无法查看待应用资料。" : !pendingItems.length ? "没有待应用的资料。导入或更新后，可在这里核对变化。" : undefined} />
        {pendingItems.map(item => <article key={item.item_id} className="materials-pending-item">
          <div className="materials-pending-title">
            <PackageIcon kind={item.kind} />
            <div><h3>{item.name}</h3><small>修订 <code>{revisionLabel(item)}</code> · 有效至 {date(item.expires_at)}</small></div>
            <span className={`materials-badge ${item.status === "ready" ? "active" : "stale"}`}>
              {item.status === "ready" ? "预检完成" : "待重新核对"}
            </span>
          </div>
          {Object.entries(item.changes || {}).some(([key]) => changeLabels[key]) && <dl className="materials-metrics">
            {Object.entries(item.changes || {}).filter(([key]) => changeLabels[key]).map(([key, value]) => <div key={key}>
              <dt>{changeLabels[key]}</dt><dd>{value}</dd>
            </div>)}
          </dl>}
          {!!item.preview?.items.length && <ul className="materials-preview">
            {item.preview.items.map((change, index) => <li key={`${change.kind}:${change.name}:${index}`}>
              <FileText size={15} aria-hidden="true" /><span>{change.name} <small>{changeKinds[change.kind]}</small></span><small>{changeLabels[change.action]}</small>
            </li>)}
          </ul>}
          {item.preview?.truncated && <p className="materials-muted">此处显示前 {item.preview.items.length} 项变化。</p>}
          {!!item.warnings?.length && <details><summary>查看预检提示（{item.warnings.length}）</summary><ul>
            {item.warnings.map((warning, index) => <li key={index}>{warning}</li>)}
          </ul></details>}
          <div className="materials-actions">
            {item.status === "ready" ? <label className="materials-checkbox"><input type="checkbox" disabled={!!busy || !editable}
              checked={selectedIds.has(item.item_id)} onChange={event => {
                const checked = event.target.checked;
                setSelected(previous => {
                  const next = { ...previous };
                  for (const other of pendingItems)
                    if (other.package_id === item.package_id) next[other.item_id] = false;
                  next[item.item_id] = checked;
                  return next;
                });
              }} />选中 {item.name}</label> : <button type="button" disabled={!!busy || !editable}
              onClick={() => void updatePending(item, "recheck")}>重新核对</button>}
            <button type="button" disabled={!!busy || !editable} onClick={() => void updatePending(item, "cancel")}>放弃预检</button>
          </div>
        </article>)}
        {pending.more && <div className="materials-page-actions"><button type="button" onClick={pending.next} disabled={pending.loading}>加载更多预检</button></div>}
      </section>}

      {tab === "trash" && <section className="materials-card" aria-labelledby="materials-trash-title">
        <div className="materials-card-heading"><h2 id="materials-trash-title">已移除的资料包</h2></div>
        <ReadState error={trash.error} loading={trash.loading && !trash.pages.length} retry={trash.retry}
          empty={!trash.pages.some(page => page.items.length) ? "资料回收站为空。" : undefined} />
        {trash.pages.flatMap(page => page.items).map(item => <article key={item.id} className="materials-trash-item">
          <div><strong>{item.name}</strong><small>移入时间 {date(item.deleted_at)}</small></div>
          <button type="button" disabled={!!busy || !canImport} aria-label={`找回资料包 ${item.name}`} onClick={() => void setDeleted(item.id, false, item.name)}>
            <RotateCcw size={15} aria-hidden="true" />找回资料包
          </button>
        </article>)}
        {trash.more && <div className="materials-page-actions"><button type="button" onClick={trash.next} disabled={trash.loading}>加载更多资料包</button></div>}
      </section>}

      {!(tab === "current" && category === "graph") && <aside className="materials-side" aria-label="资料操作">
        {tab === "current" && <>
          <section className="materials-card materials-side-card accented">
            <h2><Layers size={18} aria-hidden="true" />待应用</h2>
            <p>{data.pending_count ? `有 ${data.pending_count} 项预检可以核对。` : "当前没有待应用的预检。"}</p>
            {!!data.pending_count && <button type="button" onClick={() => selectTab("pending")}>查看预检 <ChevronRight size={15} aria-hidden="true" /></button>}
          </section>
          <section className="materials-card materials-side-card">
            <h2><Link2 size={18} aria-hidden="true" />引用与版本</h2>
            <button type="button" aria-expanded={taskOpen} onClick={() => setTaskOpen(value => !value)}>
              <RefreshCw size={16} aria-hidden="true" />引用检查与任务
            </button>
            <button type="button" id="studio-materials-history" onClick={() => props.onVersions()}>
              <History size={16} aria-hidden="true" />查看项目版本
            </button>
          </section>
        </>}
        {tab === "pending" && <section className="materials-card materials-side-card accented">
          <h2><Layers size={18} aria-hidden="true" />应用到当前项目</h2>
          <p>应用选中的预检项后，当前项目将使用对应修订。</p>
          <p>当前基线 <code>{data.commit_id?.slice(0, 8) || "初始工作区"}</code></p>
          <details className="materials-replacement">
            <summary>整组替换</summary>
            <label className="materials-checkbox"><input type="checkbox" checked={replaceAll} disabled={!!busy || !editable}
              onChange={event => {
                if (event.target.checked) void loadReplacement();
                else setReplaceAll(false);
              }} />停用本次未选中的现用资料</label>
            {replaceAll && !exactReplacement && <>
              <p role="status">工作区基线已变化，请重新核对停用范围。</p>
              <button type="button" disabled={!!busy || !canImport} onClick={() => void loadReplacement()}>重新核对停用范围</button>
            </>}
            {replaceAll && exactReplacement && <><p>{removed?.length ? `将停用 ${removed.length} 个资料包` : "没有需要停用的资料包"}</p>
              {!!removed?.length && <ul>{removed.map(item => <li key={item.id}>{item.name}{item.id === data.primary_package_id ? "（主原型）" : ""}</li>)}</ul>}
            </>}
          </details>
          <button type="button" className="primary" disabled={!!busy || !!unconfirmed || !canImport || !selectedIds.size || (replaceAll && !exactReplacement)} onClick={() => {
            const selection = {
              prepared_item_ids: [...selectedIds], replace_all: replaceAll,
              ...(replaceAll && { remove_package_ids: removed?.map(item => item.id) || [] }),
            };
            if (replaceAll && removed?.length) {
              setChoice({
                title: "确认整组替换",
                detail: <><p>将应用 {selectedIds.size} 项预检，并停用以下资料包。</p><ul>
                  {removed.map(item => <li key={item.id}>{item.name}{item.id === data.primary_package_id ? "（主原型）" : ""}</li>)}
                </ul></>,
                label: "确认整组替换", run: () => activate(selection),
              });
            } else void activate(selection);
          }}><Check size={17} aria-hidden="true" />确认应用{selectedIds.size ? `（${selectedIds.size}）` : ""}</button>
        </section>}
        {tab === "trash" && <section className="materials-card materials-side-card">
          <h2><Trash2 size={18} aria-hidden="true" />找回与存储</h2>
          <p>找回的资料包会以停用状态回到清单。历史版本引用的内容继续保留。</p>
          <button type="button" onClick={props.onStorage}>打开存储与备份 <ArrowUpRight size={15} aria-hidden="true" /></button>
          <button type="button" onClick={() => props.onVersions()}>打开版本管理 <ArrowUpRight size={15} aria-hidden="true" /></button>
        </section>}
      </aside>}
    </div>}

    {taskOpen && data && <MaterialTasks project={project} prefix={prefix} analysis={analysis} data={data}
      busy={busy} onAI={props.onAI} onAssociations={props.onAssociations} work={work} onChanged={onChanged} />}
    {importTarget && <ImportForm target={importTarget} initialKind={category === "documents" ? "documents" : "prototype"}
      busy={busy} error={error} suggestion={updateSuggestion} onClose={() => {
      setImportTarget(undefined); setError("");
    }} onSubmit={prepare} />}
    {choice && <Modal title={choice.title} busy={!!busy} onClose={() => { setChoice(undefined); setError(""); }}>
      <div className="materials-modal-description">{choice.detail}</div>
      {error && <p role="alert" className="banner error">{error}</p>}
      {busy && <p role="status">{busy}</p>}
      <div className="materials-actions">
        <button type="button" disabled={!!busy} onClick={() => { setChoice(undefined); setError(""); }}>取消</button>
        <button type="button" className="primary" disabled={!!busy} onClick={() => void choice.run()}>{choice.label}</button>
      </div>
    </Modal>}
  </section>;
}

function ImportForm({ target, initialKind, busy, error, suggestion, onClose, onSubmit }: {
  target: Material | "new";
  initialKind: Kind;
  busy: string;
  error: string;
  suggestion?: { id: string; name: string };
  onClose: () => void;
  onSubmit: (fields: { kind: Kind; name: string; entry: string; files: File[]; target: string | null }) => Promise<void>;
}) {
  const [kind, setKind] = useState<Kind>(target === "new" ? initialKind : target.kind);
  const [name, setName] = useState(target === "new" ? "" : target.name);
  const [targetId, setTargetId] = useState<string | null>(target === "new" ? null : target.id);
  const [entry, setEntry] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const picker = useRef<HTMLInputElement>(null);
  return <Modal title={targetId ? `更新资料 ${target === "new" ? suggestion?.name || name : target.name}` : "导入资料"}
    busy={!!busy} onClose={onClose}>
    <form className="materials-import" onSubmit={event => {
      event.preventDefault();
      if (files.length && name.trim()) void onSubmit({ kind, name: name.trim(), entry, files, target: targetId });
    }}>
      <label>资料类型<select value={kind} disabled={!!busy || !!targetId} onChange={event => {
        setKind(event.target.value as Kind);
        setEntry("");
        setFiles([]);
        if (picker.current) picker.current.value = "";
      }}><option value="prototype">交互原型</option><option value="documents">知识文档</option></select></label>
      <label>资料包名称<input value={name} required maxLength={160} disabled={!!busy} onChange={event => setName(event.target.value)} /></label>
      <label className="materials-file">
        <UploadCloud size={23} aria-hidden="true" /><strong>{files.length ? files.map(file => file.name).join("、") : "选择资料文件"}</strong>
        <span>{kind === "prototype" ? "HTML 原型或静态站 ZIP" : "Markdown、文本、HTML 手册或文档 ZIP，可多选"}</span>
        <input ref={picker} type="file" aria-label="选择资料文件" disabled={!!busy} multiple={kind === "documents"}
          accept={kind === "prototype" ? ".html,.htm,.zip" : ".md,.markdown,.txt,.html,.htm,.zip"} onChange={event => {
            const picked = Array.from(event.target.files || []);
            setFiles(picked);
            if (!name && picked[0]) setName(picked[0].name.replace(/\.[^.]+$/, ""));
          }} />
      </label>
      {kind === "prototype" && <details><summary>指定静态站入口</summary><label>入口路径
        <input value={entry} placeholder="自动识别 index.html" disabled={!!busy} onChange={event => setEntry(event.target.value)} />
      </label></details>}
      <FileDownloadLink href="/api/v3/document-templates/handbook/download">下载手册模板</FileDownloadLink>
      {error && <p className="banner error" role="alert">{error}</p>}
      {suggestion && !targetId && <button type="button" onClick={() => { setTargetId(suggestion.id); setName(suggestion.name); }}>
        改为更新 {suggestion.name}
      </button>}
      {busy && <p role="status">{busy}</p>}
      <div className="materials-actions">
        <button type="button" onClick={onClose} disabled={!!busy}>取消</button>
        <button type="submit" className="primary" disabled={!!busy || !files.length || !name.trim()}>解析并预览</button>
      </div>
    </form>
  </Modal>;
}

function MaterialTasks({ project, prefix, analysis, data, busy, onAI, onAssociations, work, onChanged }: {
  project: string; prefix: string; analysis: string; data: Current; busy: string;
  onAI: () => void; onAssociations: () => void; onChanged: Props["onChanged"];
  work: (label: string, run: () => Promise<void>, applying?: boolean) => Promise<void>;
}) {
  const [jobs, setJobs] = useState<MaterialJob[]>();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const onComplete = useRef(onChanged);
  onComplete.current = onChanged;
  const seen = useRef(new Map<string, string>());
  useEffect(() => {
    const stop = new AbortController();
    let timer: number;
    async function load() {
      try {
        const result = await api<{ jobs: MaterialJob[] }>(`${prefix}/tasks?analysis_set_id=${analysis}`, { signal: stop.signal });
        setJobs(result.jobs);
        setError("");
        let complete = false;
        for (const job of result.jobs) {
          const previous = seen.current.get(job.id);
          if (job.current_scope !== false && previous && previous !== job.state && !migrating(job)) complete = true;
          seen.current.set(job.id, job.state);
        }
        if (complete) void onComplete.current({ analysis_set_id: analysis, selection_version: data.selection_version }).catch(() => {});
        if (result.jobs.some(migrating)) timer = window.setTimeout(load, 2500);
      } catch (error) {
        if (!stop.signal.aborted) setError((error as Error).message);
      }
    }
    void load();
    return () => { stop.abort(); window.clearTimeout(timer); };
  }, [analysis, prefix, data.selection_version, refresh]);

  const current = jobs?.find(job => job.current_scope !== false);
  const running = jobs?.find(job => job.current_scope !== false && migrating(job));
  return <section className="materials-card materials-task-panel">
    <div className="materials-card-heading"><h2><FolderSync size={18} aria-hidden="true" />引用检查与任务</h2></div>
    <div className="materials-side-card">
      <div className="materials-actions">
        {data.editable && !running && <button type="button" disabled={!!busy} onClick={() => void work("正在准备检查引用…", async () => {
          await api(`${prefix}/migrate`, mutation("POST", {
            analysis_set_id: analysis,
            ...((current?.state === "failed" || current?.state === "cancelled") && { resume_job_id: current.id }),
          }, data.selection_version));
          setRefresh(value => value + 1);
        }, true)}>{current?.state === "failed" || current?.state === "cancelled" ? "继续迁移" : "重新检查引用"}</button>}
        {running && data.editable && <button type="button" disabled={!!busy || running.state === "cancelling"}
          onClick={() => void work("正在停止迁移…", async () => {
            await api(`/jobs/${running.id}/cancel?project_id=${project}`, mutation("POST", {}));
            setRefresh(value => value + 1);
          })}>停止迁移</button>}
        <button type="button" onClick={onAssociations}>打开关联管理</button>
        <button type="button" onClick={onAI}>模型与向量库</button>
      </div>
      <ReadState error={error} loading={!jobs && !error} empty={jobs?.length === 0 ? "暂无引用检查任务。" : undefined}
        retry={() => setRefresh(value => value + 1)} />
      {jobs?.map(job => <MigrationRecord key={job.id} j={job} />)}
    </div>
  </section>;
}
