import { useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type Ref } from "react";
import { ArrowUp, ArrowUpRight, FileText, Link2, RotateCcw, Search, Sparkles } from "lucide-react";
import { api } from "../../web/src/api";
import { useAssociationDetail, useAssociationSearch, type AssociationIndex, type PendingRow } from "./useAssociationManagement";
import type { ReviewTarget, BatchRange } from "./AssociationReview";
import "./association-review.css";
import { citationLabel } from "./associationCitations";
import { BindingModulePicker } from "./BindingModulePicker";
import {
  bindingModuleTree,
  bindingPageKey,
  type ModulePage,
} from "./bindingModuleTree";

type ManagedBinding = {
  id: string;
  title: string;
  summary: string;
  package_id: string;
  binding_version?: number;
  point_revision_id?: string;
  target: {
    label: string;
    route: string;
    selector: string;
    frame_path?: string[];
    state?: string;
    open_steps?: string[];
  };
  scope?: string;
  origin?: string;
  excluded: boolean;
  validity_status: string;
  citation_groups?: string[][];
  sections: { revision_id?: string; document_name: string; name?: string }[];
};
type Filter = "current" | "pending" | "linked" | "removed";
const categoryLabels = {
  menu: "菜单模块",
  component: "组件页面",
  control: "页面控件",
} as const;
type Category = keyof typeof categoryLabels;
const batchPreviewLimit = 10_000;
const menuSelector =
  /(?:^|[\s>])(?:#businessMenu(?=$|[\s>])|nav(?=$|[:\s>]))|\[role=["']?menuitem["']?\]|\[data-vks-page[=\]]/;
const isPage = (b: ManagedBinding) =>
  b.scope === "module" || b.target.selector === "body";

function controlCategory(b: ManagedBinding, format?: string): Category {
  if (isPage(b)) {
    const route = b.target.route.split(/[?#]/)[0];
    return format === "charge-prototype" &&
      route.split("/").includes("components")
      ? "component"
      : "menu";
  }
  return menuSelector.test(b.target.selector) ? "menu" : "control";
}

const status = (b: ManagedBinding) =>
  b.excluded ? "removed" : b.validity_status === "valid" ? "linked" : "pending";
const statusLabel = (b: ManagedBinding) =>
  b.origin === "pending"
    ? "待关联"
    : b.excluded
      ? "已移除"
      : b.validity_status === "valid"
        ? "已关联"
        : b.validity_status === "broken"
          ? "待定位"
          : "待重新关联";

export type DirectoryPage = Omit<ModulePage, "package_id"> & { package_artifact_id: string };

async function prototypeMenu(path: string, packageId: string, signal: AbortSignal, initial?: DirectoryPage[]) {
  if (initial) return initial.map(({ package_artifact_id, ...page }) => ({ ...page, package_id: package_artifact_id }));
  const pages: ModulePage[] = [];
  let offset = 0;
  while (!signal.aborted) {
    const params = new URLSearchParams({
      directory: "true", package: packageId, limit: "100", offset: String(offset),
    });
    const result = await api<{ items: DirectoryPage[]; next_offset?: number | null }>(
      path + "&" + params, { signal },
    );
    for (const { package_artifact_id, ...page } of result.items)
      pages.push({ ...page, package_id: package_artifact_id });
    if (result.next_offset == null || result.next_offset <= offset) break;
    offset = result.next_offset;
  }
  return pages;
}

export function BindingsManager<T extends ManagedBinding>({
  bindings: savedBindings,
  index,
  indexError,
  onReload,
  packages = [],
  inventoryUrl,
  pagesPath,
  ready,
  editable,
  canCreate,
  onCreate,
  onReveal,
  onEdit,
  onToggle,
  onSource,
  renderSummary,
  renderBatchExplanation,
  onReview,
  batchRangeRef,
  associationBlocked = "",
}: {
  bindings: T[];
  index?: AssociationIndex<T>;
  indexError?: string;
  onReload?: () => void;
  packages?: { id: string; name: string; format?: string }[];
  inventoryUrl?: string;
  pagesPath?: string;
  ready: boolean;
  editable: boolean;
  canCreate: boolean;
  onCreate: () => void;
  onReveal: (binding: T) => void;
  onEdit: (binding: T) => void;
  onToggle: (binding: T) => void;
  onSource: (binding: T, index: number) => void;
  renderSummary: (binding: T) => ReactNode;
  renderBatchExplanation?: (bindingIds: string[]) => ReactNode;
  onReview?: (items: ReviewTarget[]) => void;
  batchRangeRef?: Ref<(mode: "missing" | "all") => BatchRange>;
  associationBlocked?: string;
}) {
  const [query, setQuery] = useState(""),
    [filter, setFilter] = useState<Filter>("current"),
    [category, setCategory] = useState<Category | "">(""),
    [module, setModule] = useState(""),
    [selected, setSelected] = useState(""),
    [page, setPage] = useState(0),
    [jump, setJump] = useState(""),
    [pageSize, setPageSize] = useState(10);
  const [reviewSelection, setReviewSelection] = useState(
    new Map<string, ReviewTarget>(),
  );
  const [legacyTargets, setPendingTargets] = useState<PendingRow[]>([]);
  const pendingTargets = index?.pending ?? legacyTargets;
  const search = useAssociationSearch(index, query);
  const [pendingLoading, setPendingLoading] = useState(false);
  const [pendingError, setPendingError] = useState("");
  const bindingIdentity = savedBindings
    .map(
      (binding) =>
        `${binding.id}:${binding.binding_version}:${binding.point_revision_id}:${binding.excluded}`,
    )
    .join("|");
  useEffect(() => {
    if (index || !inventoryUrl || !onReview || !editable || !ready) {
      setPendingTargets([]);
      setPendingLoading(false);
      setPendingError("");
      return;
    }
    const controller = new AbortController();
    setPendingLoading(true);
    setPendingError("");
    const targetUrl = inventoryUrl.replace(
      "/associations/inventory?",
      "/interactive/reassociate/targets?",
    );
    async function load() {
      const rows: typeof pendingTargets = [];
      let offset: number | null = 0;
      while (offset !== null) {
        const result: {
          items: typeof pendingTargets;
          next_offset?: number | null;
        } = await api(
          `${targetUrl}&module_only=false&mode=missing&offset=${offset}&limit=200`,
          { signal: controller.signal },
        );
        rows.push(...result.items);
        offset = result.next_offset ?? null;
      }
      if (!controller.signal.aborted) setPendingTargets(rows);
    }
    void load()
      .catch((cause) => {
        if (!controller.signal.aborted) setPendingError(cause.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setPendingLoading(false);
      });
    return () => controller.abort();
  }, [index, inventoryUrl, editable, ready, bindingIdentity, !!onReview]);
  const pendingById = useMemo(
    () =>
      new Map(
        pendingTargets
          .filter((row) => !row.request.binding_id)
          .map((row) => [`inventory:${row.item_id}`, row]),
      ),
    [pendingTargets],
  );
  const rows = index?.bindings ?? savedBindings;
  const bindings: ManagedBinding[] = useMemo(
    () => [
      ...rows,
      ...[...pendingById].map(
        ([id, row]) =>
          ({
            id,
            title: row.label,
            summary: "尚未关联知识，可填写方向生成 AI 关联预览。",
            package_id: row.request.package_id,
            target: row.request.target,
            scope: row.request.context.scope,
            origin: "pending",
            excluded: false,
            validity_status: "pending",
            sections: [],
          }) satisfies ManagedBinding,
      ),
    ],
    [rows, pendingById],
  );
  function reviewTarget(binding: ManagedBinding): ReviewTarget {
    const pending = pendingById.get(binding.id);
    const page = tree.byPage.get(bindingPageKey(binding));
    const owner = page?.kind === "component" ? page.path.at(-2) : undefined;
    if (pending) return {
      ...pending.request,
      context: owner ? { ...pending.request.context, page_title: owner.slice(0, 200) } : pending.request.context,
      title: pending.label,
    };
    return {
      package_id: binding.package_id,
      target: {
        ...binding.target,
        frame_path: binding.target.frame_path || [],
        state: binding.target.state || "",
        open_steps: binding.target.open_steps || [],
      },
      context: {
        scope: isPage(binding) ? "module" : "control",
        page_title:
          owner?.slice(0, 200) || page?.label ||
          binding.target.label,
        section_title: "",
        nearby_labels: [],
      },
      enrich: binding.validity_status === "valid" && binding.origin === "model",
      binding_id: binding.id,
      binding_version: binding.binding_version,
      point_revision_id: binding.point_revision_id,
      title: binding.title,
    };
  }
  function setReviewChecked(rows: ManagedBinding[], checked: boolean) {
    setReviewSelection((previous) => {
      const next = new Map(previous);
      for (const binding of rows) {
        if (checked) {
          if (!next.has(binding.id))
            next.set(binding.id, reviewTarget(binding));
        } else next.delete(binding.id);
      }
      return next;
    });
  }
  // Retain only unchanged targets across a refresh, including off-page rows.
  useLayoutEffect(() => {
    if (!index) return;
    const byId = new Map(bindings.map(binding => [binding.id, binding]));
    setReviewSelection(previous => {
      if (!previous.size) return previous;
      const next = new Map(previous);
      for (const [id, target] of previous) {
        const row = byId.get(id);
        if (!row || row.excluded || (row.binding_version ?? null) !== (target.binding_version ?? null) ||
            (row.point_revision_id ?? null) !== (target.point_revision_id ?? null) || row.package_id !== target.package_id)
          next.delete(id);
      }
      return next.size === previous.size ? previous : next;
    });
  }, [index, bindings]);
  const [pages, setPages] = useState<ModulePage[]>([]);
  const [loadPages, setLoadPages] = useState(false);
  const packageIdentity = packages.map((pack) => pack.id).sort().join(":");
  const menuIds = packages.filter((pack) => pack.format === "charge-prototype")
    .map((pack) => pack.id).join(":");
  const [directory, setDirectory] = useState<{ ids: string; pages: ModulePage[]; failed: boolean }>();
  const menu = directory?.ids === menuIds ? directory : undefined;
  const hasDirectory = !!pagesPath && !!menuIds;
  // The first list and detail do not depend on the optional prototype directory.
  useEffect(() => {
    if (!ready || !pagesPath || !menuIds) return;
    const controller = new AbortController();
    const { signal } = controller;
    void Promise.all(menuIds.split(":").map((id) => prototypeMenu(pagesPath, id, signal, index?.directories?.[id])))
      .then((rows) => {
        if (!signal.aborted) setDirectory({ ids: menuIds, pages: rows.flat(), failed: false });
      })
      .catch(() => {
        if (!signal.aborted) setDirectory({ ids: menuIds, pages: [], failed: true });
      });
    return () => controller.abort();
  }, [ready, pagesPath, menuIds, index?.directories]);
  const needsInventory = !hasDirectory || menu?.failed ||
    packages.some((pack) => pack.format && pack.format !== "charge-prototype");
  useEffect(() => {
    if (!loadPages || !inventoryUrl || !needsInventory) return;
    const controller = new AbortController();
    void api<{
      packages: {
        package_id: string;
        pages: Omit<ModulePage, "package_id">[];
      }[];
    }>(inventoryUrl, { signal: controller.signal })
      .then((manifest) => {
        if (!controller.signal.aborted)
          setPages(
            manifest.packages.flatMap((pack) =>
              pack.pages.map((page) => ({
                ...page,
                package_id: pack.package_id,
              })),
            ),
          );
      })
      .catch(() => {}); // Saved page titles remain available if optional metadata cannot load.
    return () => controller.abort();
  }, [loadPages, inventoryUrl, packageIdentity, needsInventory]);
  const tree = useMemo(
    () => bindingModuleTree(bindings, packages, menu ? [...menu.pages, ...pages] : pages),
    [bindings, packages, menu, pages],
  );
  const categories = useMemo(() => {
    const formats = new Map(packages.map((pack) => [pack.id, pack.format]));
    return new Map(
      bindings.map((b) => [
        b.id,
        controlCategory(b, formats.get(b.package_id)),
      ]),
    );
  }, [bindings, packages]);
  const selectedModule = tree.nodes.get(module);
  useEffect(() => {
    if (ready && module && !tree.nodes.has(module)) {
      setModule("");
      setPage(0);
      setReviewSelection(new Map());
    }
  }, [ready, module, tree]);
  const candidates = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase();
    return bindings.filter(
      (b) =>
        (!category || category === categories.get(b.id)) &&
        (!needle || search.matches?.has(b.id) ||
          [
            b.title,
            b.target.label,
            categoryLabels[categories.get(b.id)!],
            tree.byPage.get(bindingPageKey(b))?.path.join(" "),
            b.summary,
            ...b.sections.map((c) => c.document_name),
          ]
            .join(" ")
            .toLocaleLowerCase()
            .includes(needle)),
    );
  }, [bindings, category, categories, query, tree, search.matches]);
  const matchingBindings = useMemo(
    () => selectedModule ? candidates.filter((b) => selectedModule.bindingIds.has(b.id)) : candidates,
    [candidates, selectedModule],
  );
  // Counts reflect all filters except the module being chosen.
  const availableIds = useMemo(() => new Set(
    candidates.filter((b) => filter === "current" ? !b.excluded : status(b) === filter)
      .map((b) => b.id),
  ), [candidates, filter]);
  const counts = useMemo(() => {
    const byStatus = { pending: 0, linked: 0, removed: 0, missing: 0 };
    for (const binding of matchingBindings) {
      byStatus[status(binding)]++;
      if (binding.origin === "pending") byStatus.missing++;
    }
    return { ...byStatus, current: byStatus.pending + byStatus.linked };
  }, [matchingBindings]);
  const visible = useMemo(
    () => matchingBindings.filter((binding) => availableIds.has(binding.id)),
    [matchingBindings, availableIds],
  );
  const pageCount = Math.max(1, Math.ceil(visible.length / pageSize));
  const currentPage = Math.min(page, pageCount - 1);
  const pageBindings = visible.slice(
    currentPage * pageSize,
    (currentPage + 1) * pageSize,
  );
  const selectableResults = visible.filter((b) => !b.excluded);
  const selectablePage = pageBindings.filter((b) => !b.excluded);
  const selectableIds = new Set(selectableResults.map((b) => b.id));
  const selectedResults = [...reviewSelection]
    .filter(([id]) => selectableIds.has(id))
    .map(([, target]) => target);
  const exceedsBatchLimit = selectedResults.length > batchPreviewLimit;
  const waitingForResults =
    search.busy || !!search.error || ((filter === "current" || filter === "pending") &&
    (pendingLoading || !!pendingError));
  // The toolbar lives outside this paged list. Freeze the exact targets when
  // clicked, including rows off the current page. Never widen an empty range.
  useImperativeHandle(batchRangeRef, () => (mode) => {
    if (!ready || waitingForResults || indexError || (module && !selectedModule) ||
        reviewSelection.size !== selectedResults.length) {
      return { source: "blocked", items: [] };
    }
    const checked = selectedResults.length > 0;
    if (!checked && !module && !category && !query.trim() && filter === "current") {
      return { source: "project" };
    }
    const rows = checked ? selectableResults.filter(b => reviewSelection.has(b.id)) : selectableResults;
    return {
      source: checked ? "selection" : "filter",
      count: rows.length,
      items: rows.filter(b => mode === "all" || status(b) === "pending").map(reviewTarget),
    };
  });
  const current =
    pageBindings.find((b) => b.id === selected) || pageBindings[0];
  useEffect(() => {
    if (ready) setPage((value) => Math.min(value, pageCount - 1));
  }, [pageCount, ready]);
  const detail = useAssociationDetail(index, current && !pendingById.has(current.id) ? current : undefined);
  const full = index ? detail.item : savedBindings.find(row => row.id === current?.id);
  const detailPanel = useRef<HTMLElement>(null);
  const selectedTitle = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (detailPanel.current) detailPanel.current.scrollTop = 0;
  }, [current?.id]);
  function openDetail(id: string) {
    setSelected(id);
    if (window.matchMedia("(max-width: 960px)").matches) {
      detailPanel.current?.focus({ preventScroll: true });
      detailPanel.current?.scrollIntoView({ block: "start" });
    }
  }
  function navigate(next: number) {
    setPage(next);
    setSelected("");
    setJump("");
  }
  function resetPage() {
    setPage(0);
    setSelected("");
    setJump("");
  }
  function resetForFilter() {
    resetPage();
    setReviewSelection(new Map());
  }
  return (
    <section className="binding-manager" aria-label="知识管理">
      <div className="binding-filters">
        <header className="binding-management-heading">
          <h1>知识管理</h1>
          {(filter !== "current" || query || module || category) && (
            <button
              type="button"
              onClick={() => {
                setFilter("current");
                setQuery("");
                setModule("");
                setCategory("");
                resetForFilter();
              }}
            >
              <RotateCcw size={13} aria-hidden="true" />
              重置筛选
            </button>
          )}
        </header>
        <div
          className="binding-status-filters"
          role="group"
          aria-label="关联状态筛选"
        >
          {(
            [
              ["current", "全部当前"],
              ["pending", "待处理"],
              ["linked", "已关联"],
              ["removed", "已移除"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              aria-pressed={filter === key}
              onClick={() => {
                if (filter === key) return;
                setFilter(key);
                resetForFilter();
              }}
            >
              {label}
              <span>{counts[key]}</span>
            </button>
          ))}
        </div>
        <div
          className="binding-filter-fields"
          role="group"
          aria-label="查找关联"
        >
          <div className="binding-search">
            <Search size={16} />
            <input
              aria-label="搜索关联"
              maxLength={2000}
              placeholder="搜索模块、控件或说明"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                resetForFilter();
              }}
            />
          </div>
          <BindingModulePicker
            roots={tree.roots}
            prototypeMenu={tree.hasMenu}
            loading={hasDirectory && !menu}
            fallback={menu?.failed}
            availableIds={availableIds}
            selected={selectedModule}
            onOpen={() => setLoadPages(true)}
            onSelect={(id) => {
              if (module === id) return;
              setModule(id);
              resetForFilter();
            }}
          />
          <select
            className="binding-category-filter"
            aria-label="控件类别"
            value={category}
            onChange={(event) => {
              setCategory(event.target.value as Category | "");
              resetForFilter();
            }}
          >
            <option value="">全部控件类别</option>
            {Object.entries(categoryLabels).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
      </div>
      {onReview && (
        <div className="binding-review-actions">
          <span className="binding-review-selection" role="status">
            已选 {selectedResults.length} 项，跨页保留
          </span>
          <button
            className="primary"
            disabled={
              !editable ||
              !ready ||
              search.busy || !!search.error ||
              !selectedResults.length ||
              exceedsBatchLimit ||
              !!associationBlocked
            }
            onClick={() => onReview(selectedResults)}
          >
            批量 AI 关联
          </button>
          {renderBatchExplanation?.(
            selectableResults
              .filter((binding) =>
                !search.busy && !search.error && reviewSelection.has(binding.id) && status(binding) === "linked" && binding.sections.length > 0,
              )
              .map((binding) => binding.id),
          )}
          {selectedResults.length > 0 && (
            <button onClick={() => setReviewSelection(new Map())}>
              清空本次选择
            </button>
          )}
          <small>
            {associationBlocked || (exceedsBatchLimit
              ? "一次最多预览 10,000 项，请缩小筛选范围。"
              : "批量关联先预览，确认后统一保存。")}
          </small>
        </div>
      )}
      <p
        className="binding-inventory-status"
        role={pendingError || indexError || search.error ? "alert" : "status"}
        title={pendingError || undefined}
      >
        {indexError || search.error
          ? <>{indexError || search.error} <button onClick={onReload}>重新加载</button></>
          : search.busy ? "正在搜索说明…"
          : !ready
          ? "正在加载关联…"
          : pendingLoading
            ? "正在读取未关联模块与控件…"
            : pendingError
              ? `未关联清单未能读取：${pendingError}`
              : ""}
      </p>
      <div className="binding-workspace">
        <div className="binding-list-panel">
          <div className="binding-list-caption">
            <span>
              共 {visible.length} 项
              {!!visible.length &&
                ` · 当前 ${currentPage * pageSize + 1}–${Math.min((currentPage + 1) * pageSize, visible.length)} 项`}
            </span>
            {(filter === "current" || filter === "pending") && !waitingForResults && counts.pending > 0 && (
              <span>待关联 {counts.missing} · 待修复 {counts.pending - counts.missing}</span>
            )}
          </div>
          {onReview && (
            <div
              className="binding-select-scope"
              role="group"
              aria-label="批量选择范围"
            >
              {(
                [
                  ["选择当前页", selectablePage, false],
                  ["选择全部筛选结果", selectableResults, waitingForResults],
                ] as const
              ).map(([label, rows, waiting]) => {
                const checkedCount = rows.filter((b) =>
                  reviewSelection.has(b.id),
                ).length;
                return (
                  <label key={label}>
                    <input
                      type="checkbox"
                      aria-label={label}
                      checked={checkedCount > 0 && checkedCount === rows.length}
                      disabled={!ready || !editable || !rows.length || waiting}
                      ref={(input) => {
                        if (input)
                          input.indeterminate =
                            checkedCount > 0 && checkedCount < rows.length;
                      }}
                      onChange={(event) =>
                        setReviewChecked(rows, event.target.checked)
                      }
                    />
                    {label}
                  </label>
                );
              })}
            </div>
          )}
          <div className="binding-table-wrap">
            <table className="binding-table">
              <colgroup>
                {onReview && <col className="binding-check-column" />}
                <col />
                <col className="binding-status-column" />
                <col className="binding-citation-column" />
                {onReview && <col className="binding-ai-column" />}
              </colgroup>
              <thead>
                <tr>
                  {onReview && <th scope="col" aria-label="选择关联" />}
                  <th>模块 / 操作</th>
                  <th>状态</th>
                  <th>引用</th>
                  {onReview && <th aria-label="AI 关联">AI</th>}
                </tr>
              </thead>
              <tbody>
                {pageBindings.map((b) => (
                  <tr
                    key={b.id}
                    className={current?.id === b.id ? "selected" : ""}
                    onClick={() => openDetail(b.id)}
                  >
                    {onReview && (
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`选择关联：${b.title}`}
                          checked={reviewSelection.has(b.id)}
                          disabled={!editable || !ready || b.excluded}
                          onClick={(event) => event.stopPropagation()}
                          onChange={(event) =>
                            setReviewChecked([b], event.target.checked)
                          }
                        />
                      </td>
                    )}
                    <td>
                      <button
                        className="binding-row-title"
                        aria-label={`查看关联详情：${b.title}`}
                        aria-pressed={current?.id === b.id}
                        ref={current?.id === b.id ? selectedTitle : undefined}
                      >
                        <span title={b.title}>{b.title}</span>
                        <small>
                          {tree.byPage.get(bindingPageKey(b))?.path.join(" / ")}{" "}
                          · {categoryLabels[categories.get(b.id)!]}
                        </small>
                      </button>
                    </td>
                    <td>
                      <span className={`binding-status ${status(b)}`}>
                        {statusLabel(b)}
                      </span>
                    </td>
                    <td className="binding-citation-count">
                      {b.sections.length} 章
                    </td>
                    {onReview && (
                      <td>
                        <button
                          className="binding-row-ai"
                          disabled={!editable || !ready || b.excluded || !!associationBlocked}
                          aria-label={`${pendingById.has(b.id) ? "AI关联" : "AI重新关联"}：${b.title}`}
                          title={associationBlocked || (pendingById.has(b.id) ? "AI 关联" : "AI 重新关联")}
                          onClick={(event) => {
                            event.stopPropagation();
                            onReview([reviewTarget(b)]);
                          }}
                        >
                          <Sparkles size={16} aria-hidden="true" />
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {ready && !visible.length && (
            <div className="management-empty">
              {!bindings.length ? (
                <>
                  <Link2 />
                  <h3>从原型开始第一条关联</h3>
                  <button
                    className="primary"
                    disabled={!editable || !canCreate}
                    onClick={onCreate}
                  >
                    选择控件并关联知识
                  </button>
                </>
              ) : (
                <p>没有符合条件的关联，可调整筛选或搜索内容。</p>
              )}
            </div>
          )}
          {ready && !!visible.length && (
            <nav className="binding-pagination" aria-label="关联列表分页">
              <span aria-live="polite">
                第 {currentPage + 1} / {pageCount} 页
              </span>
              <select
                aria-label="每页关联条数"
                value={pageSize}
                onChange={(event) => {
                  setPageSize(Number(event.target.value));
                  resetPage();
                }}
              >
                {[10, 20, 50].map((size) => (
                  <option key={size} value={size}>
                    每页 {size} 条
                  </option>
                ))}
              </select>
              <div className="binding-pagination-controls">
                <button
                  disabled={currentPage === 0}
                  onClick={() => navigate(0)}
                >
                  首页
                </button>
                <button
                  disabled={currentPage === 0}
                  onClick={() => navigate(currentPage - 1)}
                >
                  上一页
                </button>
                <button
                  disabled={currentPage + 1 >= pageCount}
                  onClick={() => navigate(currentPage + 1)}
                >
                  下一页
                </button>
                <button
                  disabled={currentPage + 1 >= pageCount}
                  onClick={() => navigate(pageCount - 1)}
                >
                  末页
                </button>
              </div>
              <form
                className="batch-result-jump"
                onSubmit={(event) => {
                  event.preventDefault();
                  const value = Number(jump);
                  if (
                    Number.isInteger(value) &&
                    value >= 1 &&
                    value <= pageCount
                  )
                    navigate(value - 1);
                }}
              >
                <label>
                  跳至
                  <input
                    aria-label="跳转关联页"
                    type="number"
                    min={1}
                    max={pageCount}
                    step={1}
                    value={jump}
                    placeholder={`1–${pageCount}`}
                    onChange={(event) => setJump(event.target.value)}
                  />
                  页
                </label>
                <button disabled={!jump}>跳转</button>
              </form>
            </nav>
          )}
        </div>
        <div className="binding-detail-frame">
          <article
            className="binding-detail-panel"
            aria-label="关联详情"
            ref={detailPanel}
            tabIndex={-1}
          >
            {current ? (
              <>
                <header>
                  <div>
                    <span className={`binding-status ${status(current)}`}>
                      {statusLabel(current)}
                    </span>
                    <small>
                      {pendingById.has(current.id)
                        ? "尚未关联"
                        : current.origin === "model"
                          ? "AI 自动关联"
                          : "人工维护"}
                    </small>
                    <button
                      type="button"
                      className="binding-return-to-list"
                      onClick={() => {
                        selectedTitle.current?.focus({ preventScroll: true });
                        selectedTitle.current?.scrollIntoView({ block: "center" });
                      }}
                    >
                      <ArrowUp size={14} aria-hidden="true" />
                      返回列表
                    </button>
                  </div>
                  <h2>{current.title}</h2>
                  <p>{current.target.label}</p>
                  <div className="binding-detail-actions">
                    {onReview && (
                      <button
                        disabled={!editable || !ready || current.excluded || !!associationBlocked}
                        title={associationBlocked || undefined}
                        onClick={() => onReview([reviewTarget(current)])}
                      >
                        {pendingById.has(current.id) ? "AI 关联" : "AI 重新关联"}
                      </button>
                    )}
                    {full && (
                      <>
                        <button
                          onClick={() =>
                            onReveal(full)
                          }
                        >
                          <ArrowUpRight size={15} /> 打开原型
                        </button>
                        <button
                          disabled={!editable || !ready}
                          onClick={() =>
                            onEdit(full)
                          }
                        >
                          编辑
                        </button>
                        <button
                          disabled={!editable || !ready}
                          onClick={() =>
                            onToggle(full)
                          }
                        >
                          {current.excluded ? "恢复关联" : "移除关联"}
                        </button>
                      </>
                    )}
                  </div>
                </header>
                <div className="binding-detail-scroll">
                  <div className="binding-detail-body">
                    {pendingById.has(current.id) ? (
                      <p>
                        尚未关联知识。点击 AI
                        关联并填写方向后，先查看生成预览，确认才保存。
                      </p>
                    ) : full ? renderSummary(full) : detail.error ? (
                      <p role="alert">{detail.error} <button onClick={onReload}>重新加载</button></p>
                    ) : <p role="status">正在读取关联详情…</p>}
                  </div>
                  {(full || pendingById.has(current.id)) && (
                  <section
                    className="binding-detail-sources"
                    aria-label="引用原文"
                  >
                    <h3>
                      引用原文 <span>{current.sections.length}</span>
                    </h3>
                    {full?.sections.length ? (
                      full.sections.map((c, i) => (
                        <button
                          className="citation"
                          key={c.revision_id}
                          onClick={() => onSource(full, i)}
                        >
                          <FileText size={16} />
                          <span>
                            {citationLabel(full.citation_groups, c.revision_id)}{c.document_name}
                            <small>{c.name}</small>
                          </span>
                          <ArrowUpRight size={15} />
                        </button>
                      ))
                    ) : (
                      <p>暂未关联准确章节，可回到原型重新分析或补充资料。</p>
                    )}
                  </section>
                  )}
                </div>
              </>
            ) : (
              <div className="management-empty">选择左侧关联查看详情。</div>
            )}
          </article>
        </div>
      </div>
    </section>
  );
}
