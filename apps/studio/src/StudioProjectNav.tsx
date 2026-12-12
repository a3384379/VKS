import { useEffect, useRef } from "react";
import { Bot, ChevronDown, Database, FolderClosed, Layers, Library, Link2, ListTree, Plug, Waypoints } from "lucide-react";
import "./StudioProjectNav.css";

const primary = [
  ["prototype", "交互原型"],
  ["documents", "知识文档"],
  ["business-graphs", "业务图谱"],
  ["dashboard", "工作台"],
] as const;

const groups = [
  {
    title: "内容管理",
    items: [
      ["prototypes", "原型导览", ListTree],
      ["materials", "资料管理", FolderClosed],
      ["links", "关联管理", Link2],
      ["graph-gaps", "图谱管理", Waypoints],
      ["knowledge-workbench", "知识工作台", Library],
    ],
  },
  {
    title: "版本与设置",
    items: [
      ["versions", "版本管理", Layers],
      ["integrations", "接入中心", Plug],
      ["ai", "AI 设置", Bot],
      ["storage", "存储与备份", Database],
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
}: {
  current: string;
  hasProject: boolean;
  onNavigate: (destination: ProjectNavigationDestination) => void;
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

  function item(id: ProjectNavigationDestination, label: string, Icon?: typeof Bot) {
    return (
      <button key={id} type="button"
        disabled={!hasProject}
        aria-current={current === id ? "page" : undefined}
        onClick={(event) => {
          const menu = event.currentTarget.closest("details");
          if (menu) {
            menu.open = false;
            menu.querySelector("summary")?.focus();
          }
          onNavigate(id);
        }}>
        {Icon && <Icon size={16} aria-hidden="true" />}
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
        <details className="studio-project-menu"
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
          <summary id="studio-project-management" aria-label="项目管理"
            data-current={groups.some(({ items }) => items.some(([id]) => current === id)) || undefined}>
            <span className="studio-menu-title">项目管理</span>
            <span className="studio-menu-compact">管理</span>
            <ChevronDown size={13} aria-hidden="true" />
          </summary>
          <div className="studio-project-menu-panel">
            {groups.map(({ title, items }) => (
              <div key={title} role="group" aria-label={title}>
                <strong>{title}</strong>
                {items.map(([key, label, icon]) => item(key, label, icon))}
              </div>
            ))}
          </div>
        </details>
      </div>
    </nav>
  );
}
