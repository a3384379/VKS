import { useEffect, useRef } from "react";
import { ChevronDown } from "lucide-react";
import "./StudioProjectNav.css";

const primary = [
  ["prototype", "原型"],
  ["documents", "文档"],
  ["knowledge-workbench", "知识工作台"],
  ["versions", "版本管理"],
] as const;

const groups = [
  {
    id: "management",
    title: "项目管理",
    compact: "管理",
    items: [
      ["materials", "资料管理"],
      ["links", "关联管理"],
      ["business-graphs", "关联图谱"],
    ],
  },
  {
    id: "settings",
    title: "设置",
    compact: "设置",
    items: [
      ["ai", "AI 设置"],
      ["storage", "存储与备份"],
    ],
  },
] as const;

export type ProjectNavigationDestination =
  | (typeof primary)[number][0]
  | (typeof groups)[number]["items"][number][0];

export function StudioProjectNav({
  current,
  hasProject,
  onNavigate,
  onWarmPrototype,
}: {
  current: string;
  hasProject: boolean;
  onNavigate: (destination: ProjectNavigationDestination) => void;
  onWarmPrototype?: () => void;
}) {
  const nav = useRef<HTMLElement>(null);

  useEffect(() => {
    function dismiss(event: PointerEvent) {
      const target = event.target;
      if (!(target instanceof Node)) return;
      nav.current?.querySelectorAll<HTMLDetailsElement>("details[open]").forEach((menu) => {
        if (!menu.contains(target)) menu.open = false;
      });
    }
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, []);

  function item(id: ProjectNavigationDestination, label: string) {
    return (
      <button key={id} type="button" id={id === "versions" ? "studio-version-management" : undefined}
        disabled={!hasProject}
        aria-label={id === "business-graphs" ? "关联图谱目录" : undefined}
        aria-current={current === id ? "page" : undefined}
        onPointerEnter={id === "prototype" ? onWarmPrototype : undefined}
        onClick={(event) => {
          const menu = event.currentTarget.closest("details");
          if (menu) {
            menu.open = false;
            menu.querySelector("summary")?.focus();
          }
          onNavigate(id);
        }}>
        {label}
      </button>
    );
  }

  return (
    <nav className="studio-project-nav" aria-label="项目工作区" ref={nav}>
      <div className="studio-project-primary">
        {primary.map(([id, label]) => item(id, label))}
      </div>
      <div className="studio-project-tools">
        {groups.map(({ id, title, compact, items }) => (
          <details key={id} name="studio-project-tools" className="studio-project-menu"
            onBlur={(event) => {
              if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) {
                event.currentTarget.open = false;
              }
            }}
            onKeyDown={(event) => {
              if (event.key !== "Escape" || !event.currentTarget.open) return;
              event.preventDefault();
              event.currentTarget.open = false;
              event.currentTarget.querySelector("summary")?.focus();
            }}>
            <summary aria-label={title} data-current={items.some(([item]) => current === item) || undefined}>
              {title === compact ? title : <>
                <span className="studio-menu-title">{title}</span>
                <span className="studio-menu-compact">{compact}</span>
              </>}
              <ChevronDown size={13} aria-hidden="true" />
            </summary>
            <div className="studio-project-menu-panel">
              {items.map(([key, label]) => item(key, label))}
            </div>
          </details>
        ))}
      </div>
    </nav>
  );
}
