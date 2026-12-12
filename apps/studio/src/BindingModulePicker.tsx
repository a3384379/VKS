import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Folder,
  Puzzle,
  FileText,
  Search,
} from "lucide-react";
import type { BindingModuleNode } from "./bindingModuleTree";

export function BindingModulePicker({
  roots,
  prototypeMenu = false,
  loading = false,
  fallback = false,
  availableIds,
  selected,
  onSelect,
  onOpen,
  label: pickerLabel = "筛选关联模块",
}: {
  roots: BindingModuleNode[];
  prototypeMenu?: boolean;
  loading?: boolean;
  fallback?: boolean;
  availableIds?: Set<string>;
  selected?: BindingModuleNode;
  onSelect: (id: string) => void;
  onOpen?: () => void;
  label?: string;
}) {
  const [open, setOpen] = useState(false),
    [query, setQuery] = useState("");
  const [focused, setFocused] = useState("");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const wrapper = useRef<HTMLDivElement>(null),
    trigger = useRef<HTMLButtonElement>(null),
    input = useRef<HTMLInputElement>(null),
    tree = useRef<HTMLDivElement>(null);
  const treeId = useId();
  const label = selected?.path.join(" / ") || "全部模块";
  useLayoutEffect(() => {
    if (!open) return;
    const anchor = trigger.current!;
    const panel = wrapper.current!.querySelector<HTMLElement>(".binding-module-popover")!;
    function place() {
      const { top, bottom } = anchor.getBoundingClientRect();
      const below = window.innerHeight - bottom;
      const above = top > below && below < 490;
      panel.dataset.above = String(above);
      panel.style.maxHeight = Math.max(190, (above ? top : below) - 16) + "px";
    }
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, [open]);
  useEffect(() => {
    if (!open) return;
    input.current?.focus({ preventScroll: true });
    const active = tree.current?.querySelector<HTMLElement>('[aria-selected="true"] > .binding-module-node');
    active?.scrollIntoView({ block: "nearest" });
    const outside = (event: PointerEvent) => {
      if (!wrapper.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);
  function select(id: string) {
    onSelect(id);
    setOpen(false);
    setQuery("");
    trigger.current?.focus();
  }
  function toggleOpen() {
    if (!open) {
      onOpen?.();
      setQuery("");
      setFocused(selected?.id || "");
      if (selected)
        setExpanded((previous) => {
          const next = new Set(previous);
          function find(rows: BindingModuleNode[]): boolean {
            for (const row of rows)
              if (row.id === selected!.id || find(row.children)) {
                if (row.children.length) next.add(row.id);
                return true;
              }
            return false;
          }
          find(roots);
          return next;
        });
    }
    setOpen(!open);
  }
  const needle = query.trim().toLocaleLowerCase();
  const terms = needle.split(/[\s/]+/).filter(Boolean);
  function matching(rows: BindingModuleNode[]): BindingModuleNode[] {
    if (!terms.length && !availableIds) return rows;
    return rows.flatMap((node) => {
      const bindingIds = availableIds
        ? new Set([...node.bindingIds].filter((id) => availableIds.has(id)))
        : node.bindingIds;
      if (!bindingIds.size) return [];
      const path = node.path.join(" ").toLocaleLowerCase();
      const children = matching(node.children);
      if (!children.length && !terms.every((term) => path.includes(term))) return [];
      return [{ ...node, bindingIds, children }];
    });
  }
  function activate(id: string, folder: boolean) {
    if (prototypeMenu && folder && !needle) toggle(id);
    else select(id);
  }
  function toggle(id: string) {
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  function items() {
    return Array.from(
      tree.current?.querySelectorAll<HTMLElement>('[role="treeitem"]') || [],
    );
  }
  function keydown(event: React.KeyboardEvent<HTMLDivElement>) {
    if ((event.target as HTMLElement).closest("button")) return;
    const rows = items(),
      current = (event.target as HTMLElement).closest<HTMLElement>(
        '[role="treeitem"]',
      );
    if (!current) return;
    const index = rows.indexOf(current),
      key = current.dataset.nodeId!,
      hasChildren = current.hasAttribute("aria-expanded"),
      isExpanded = current.getAttribute("aria-expanded") === "true";
    if (
      [
        "ArrowDown",
        "ArrowUp",
        "ArrowRight",
        "ArrowLeft",
        "Home",
        "End",
        "Enter",
        " ",
      ].includes(event.key)
    )
      event.preventDefault();
    if (event.key === "ArrowDown")
      rows[Math.min(index + 1, rows.length - 1)]?.focus();
    if (event.key === "ArrowUp") rows[Math.max(0, index - 1)]?.focus();
    if (event.key === "Home") rows[0]?.focus();
    if (event.key === "End") rows.at(-1)?.focus();
    if (event.key === "Enter" || event.key === " ")
      activate(key, hasChildren && current.dataset.kind !== "page");
    if (event.key === "ArrowRight" && hasChildren) {
      if (!isExpanded && !needle) toggle(key);
      else rows[index + 1]?.focus();
    }
    if (event.key === "ArrowLeft") {
      if (hasChildren && isExpanded && !needle) toggle(key);
      else
        current.parentElement?.parentElement
          ?.closest<HTMLElement>('[role="treeitem"]')
          ?.focus();
    }
  }
  function branch(rows: BindingModuleNode[], depth = 1) {
    return (
      <ul role="group">
        {rows.map((node) => {
          const folder = !!node.children.length,
            pageWithComponents = node.kind === "page" && folder,
            isExpanded = !!needle || expanded.has(node.id);
          return (
            <li
              role="treeitem"
              key={node.id}
              aria-label={node.label}
              aria-level={depth}
              aria-selected={selected?.id === node.id}
              aria-expanded={folder ? isExpanded : undefined}
              tabIndex={node.id === tabStop ? 0 : -1}
              data-node-id={node.id}
              data-kind={node.kind}
              onFocus={(event) => {
                if (event.target === event.currentTarget) setFocused(node.id);
              }}
            >
              <div
                className="binding-module-node"
                title={node.path.join(" / ")}
                onClick={(event) => {
                  event.stopPropagation();
                  activate(node.id, folder && !pageWithComponents);
                }}
              >
                {folder && !needle ? (
                  <button
                    type="button"
                    tabIndex={-1}
                    className="binding-module-toggle"
                    title={pageWithComponents ? (isExpanded ? "收起组件" : "展开组件") : undefined}
                    aria-label={`${isExpanded ? "收起" : "展开"}${node.label}`}
                    onClick={(event) => {
                      event.stopPropagation();
                      toggle(node.id);
                    }}
                  >
                    {pageWithComponents && <span>{node.children.length} 个组件</span>}
                    {isExpanded ? (
                      <ChevronDown size={14} />
                    ) : (
                      <ChevronRight size={14} />
                    )}
                  </button>
                ) : !prototypeMenu && <span className="binding-module-spacer" />}
                {node.kind === "component" ? <Puzzle size={15} /> :
                  folder && !pageWithComponents ? <Folder size={15} /> : <FileText size={15} />}
                <span className="binding-module-name">{node.label}</span>
                {selected?.id === node.id && <Check size={14} aria-hidden="true" />}
                {prototypeMenu && folder && !pageWithComponents && isExpanded && !needle && (
                  <button
                    type="button"
                    className="binding-module-group"
                    aria-label={`选择整个分组：${node.label}`}
                    onClick={(event) => {
                      event.stopPropagation();
                      select(node.id);
                    }}
                  >
                    选整组
                  </button>
                )}
                <small aria-hidden="true">{node.bindingIds.size}</small>
              </div>
              {folder && isExpanded && branch(node.children, depth + 1)}
            </li>
          );
        })}
      </ul>
    );
  }
  const filtered = open && !loading ? matching(roots) : [];
  const visibleIds: string[] = [];
  function collect(rows: BindingModuleNode[]) {
    for (const node of rows) {
      visibleIds.push(node.id);
      if (needle || expanded.has(node.id)) collect(node.children);
    }
  }
  collect(filtered);
  const tabStop = visibleIds.includes(focused)
    ? focused
    : selected && visibleIds.includes(selected.id)
      ? selected.id
      : visibleIds[0];
  return (
    <div
      className="binding-module-picker"
      data-prototype-menu={prototypeMenu || undefined}
      ref={wrapper}
      onKeyDown={(event) => {
        if (event.key === "Escape" && open) {
          event.stopPropagation();
          setOpen(false);
          trigger.current?.focus();
        }
      }}
    >
      <button
        type="button"
        ref={trigger}
        className="binding-module-trigger"
        aria-label={pickerLabel}
        aria-haspopup="tree"
        aria-expanded={open}
        aria-controls={treeId}
        title={label}
        onClick={toggleOpen}
        onKeyDown={(event) => {
          if (event.key === "ArrowDown" && !open) {
            event.preventDefault();
            toggleOpen();
          }
        }}
      >
        <span>{label}</span>
        <ChevronDown size={15} />
      </button>
      {open && (
        <div className="binding-module-popover">
          {fallback && <p role="status" className="binding-module-empty">原型菜单暂不可用，按页面路径显示</p>}
          <label className="binding-module-search">
            <Search size={14} />
            <input
              ref={input}
              aria-label="搜索模块或功能"
              placeholder={prototypeMenu ? "搜索分组、页面或组件" : "搜索模块或功能…"}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(event) => {
                if (event.key === "ArrowDown") {
                  event.preventDefault();
                  items()[0]?.focus();
                }
              }}
            />
          </label>
          <button
            type="button"
            className="binding-module-all"
            onClick={() => select("")}
          >
            全部模块
            {availableIds && <small aria-hidden="true">{availableIds.size}</small>}
          </button>
          <div
            ref={tree}
            role="tree"
            aria-label="关联模块与功能"
            id={treeId}
            onKeyDown={keydown}
          >
            {branch(filtered)}
          </div>
          {!filtered.length && (
            <p role="status" className="binding-module-empty">
              {loading ? "正在读取原型菜单…" : availableIds?.size === 0
                ? "当前筛选条件下没有可选页面，请调整其他筛选条件。" : "没有匹配的模块或功能"}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
