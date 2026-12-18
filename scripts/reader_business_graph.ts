import { graphReading, type ReadingNote } from "../apps/studio/src/graphReading";
import "../apps/studio/src/graphReading.css";
/* The offline reader uses the Studio canvas without loading network assets. */
import { createElement } from "react";
import { createRoot } from "react-dom/client";
import type { Viewport } from "@xyflow/react";
import { GraphQuickLook } from "../apps/studio/src/GraphQuickLook";
import BusinessGraphCanvas from "../apps/studio/src/BusinessGraphCanvas";
import { DataOverview, documentedWrite, effectText, operationNames } from "../apps/studio/src/GraphDataChanges";
import { graphMarkdownSource, hasGraphMarkdown, isTableRow } from "../apps/studio/src/graphExcerptSyntax";
import "./reader_business_graph.css";
import type {
  GraphEffect,
  GraphEvidence,
  GraphImpact,
  GraphScenario,
  GraphStep,
  GraphTransition,
} from "../apps/studio/src/businessGraph";

type PrototypeSource = {
  label: string;
  package_id: string;
  route: string;
  frame_path: string[];
  selector?: string;
  target_label?: string;
  state?: string;
  open_steps?: string[];
};
type Scenario = Omit<GraphScenario, "modules"> & {
  modules: (Omit<GraphScenario["modules"][number], "prototype_refs"> & {
    prototype_refs: PrototypeSource[];
  })[];
};
type Graph = {
  graph_key: string;
  title: string;
  release_no?: string | number;
  default_scenario_key?: string;
  menu_group?: { key: string; label: string; order: number };
  menu_order?: number;
  menu: PrototypeSource;
  scenarios: Scenario[];
};
type Panel = "flow" | "impact" | "data";
type Selection = { kind: "step" | "edge" | "effect" | "impact"; key: string };
type Position = {
  graph: string;
  scenario: string;
  panel: Panel;
  item?: Selection;
};
type Reader = {
  graphs: Graph[];
  renderExcerpt: (text: string) => HTMLElement;
  onLocation: (params: URLSearchParams, replace?: boolean) => void;
  hasSection: (source: GraphEvidence) => boolean;
  previewSection: (source: GraphEvidence, opener: HTMLButtonElement) => void;
  previewPrototype: (target: PrototypeSource, opener: HTMLButtonElement) => void;
  openPrototype: (target: PrototypeSource) => void;
  hasPrototype: (target: PrototypeSource) => boolean;
};

const panels: Record<Panel, string> = {
  flow: "业务流程",
  impact: "影响范围",
  data: "数据变化",
};
const edgeKinds: Record<GraphTransition["kind"], string> = {
  next: "继续",
  conditional: "条件分支",
  async: "异步处理",
  check: "回查",
  retry: "重试",
};
function node<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className = "",
  content = "",
) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (content) element.textContent = content;
  return element;
}

function action(label: string, onClick: () => void, className = "") {
  const button = node("button", className, label);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

function graphQuery(position: Position) {
  const params = new URLSearchParams({
    graph: position.graph,
    scenario: position.scenario,
    panel: position.panel,
  });
  if (position.item) params.set(position.item.kind, position.item.key);
  return params;
}

// The inspector keeps the offline prototype references. Only pass topology to React Flow.
function topology(scene: Scenario): GraphScenario {
  return { ...scene, modules: scene.modules.map(module => ({ ...module, prototype_refs: [] })) };
}

function sceneCanvas(
  scene: GraphScenario, showImpacts: boolean, selected: Selection, select: (item: Selection) => void,
  detailsContent: HTMLElement, inPreview: boolean,
  viewport?: { restore?: Viewport; save: (value: Viewport) => void },
) {
  return createElement(BusinessGraphCanvas, {
    key: JSON.stringify([scene.key, showImpacts]),
    scene,
    inPreview, showImpacts, detailsContent, readableStart: !inPreview,
    stepKey: selected.kind === "step" ? selected.key : "",
    edgeKey: selected.kind === "edge" ? selected.key : "",
    effectKey: selected.kind === "effect" ? selected.key : "",
    impactKey: selected.kind === "impact" ? selected.key : "",
    restoreViewport: viewport?.restore, onViewportChange: viewport?.save,
    onSelectStep: key => select({ kind: "step", key }),
    onSelectEdge: key => select({ kind: "edge", key }),
    onSelectEffect: key => select({ kind: "effect", key }),
    onSelectImpact: key => select({ kind: "impact", key }),
  });
}

function diagram(
  scene: Scenario,
  showImpacts: boolean,
  select: (selection: Selection) => void,
  selected: () => Selection,
  detailsContent: HTMLElement,
  viewport?: { restore?: Viewport; save: (value: Viewport) => void },
) {
  const root = node("div", "offline-graph-diagram");
  const canvas = createRoot(root);
  const graphScene = topology(scene);
  function syncSelection() {
    canvas.render(sceneCanvas(graphScene, showImpacts, selected(), select, detailsContent, false, viewport));
  }
  return { root, syncSelection, dispose: () => canvas.unmount() };
}

function mount(reader: Reader, quick?: { host: ReturnType<typeof createRoot>; close: () => void }) {
  const iconPaths = {
    panel: "M3 3h18v18H3zM10 3v18",
    graph: "M10 2h4v4h-4zM2 18h4v4H2zM10 18h4v4h-4zM18 18h4v4h-4zM12 6v12M4 18v-6h16v6",
    flow: "M4 3h5v5H4zM15 16h5v5h-5zM7 8v7a3 3 0 0 0 3 3h5",
    data: "M20 6c0 2-3.6 3.5-8 3.5S4 8 4 6s3.6-3.5 8-3.5S20 4 20 6Zm0 0v12c0 2-3.6 3.5-8 3.5S4 20 4 18V6m16 6c0 2-3.6 3.5-8 3.5S4 14 4 12",
    help: "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0ZM9.1 9a3 3 0 1 1 5.6 1.5c-.7 1-2.7 1.7-2.7 3m0 3.6h.01",
    book: "M12 5c-2.5-2-6-2-9-1v15c3-1 6-1 9 1 3-2 6-2 9-1V4c-3-1-6-1-9 1Zm0 0v15",
    prototype: "M3 4h18v16H3zM3 9h18M9 9v11",
    arrow: "M4 12h15m-6-6 6 6-6 6",
    search: "M16 10a6 6 0 1 1-12 0 6 6 0 0 1 12 0Zm-2 5 6 6",
  };
  function icon(kind: keyof typeof iconPaths, size = 17) {
    const namespace = "http://www.w3.org/2000/svg";
    const element = document.createElementNS(namespace, "svg");
    element.setAttribute("aria-hidden", "true");
    element.setAttribute("viewBox", "0 0 24 24");
    element.setAttribute("width", String(size));
    element.setAttribute("height", String(size));
    const path = document.createElementNS(namespace, "path");
    path.setAttribute("d", iconPaths[kind]);
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.7");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
    element.append(path);
    return element;
  }

  function iconHeading(tag: "h1" | "h2", label: string, kind: keyof typeof iconPaths) {
    const title = node(tag);
    title.append(icon(kind, tag === "h1" ? 25 : 18), node("span", "", label));
    return title;
  }

  const graphs = new Map(reader.graphs.map((graph) => [graph.graph_key, graph]));
  const groups = new Map<string, { label: string; order: number; modules: Graph[] }>();
  const looseModules: Graph[] = [];
  for (const graph of reader.graphs) {
    const group = graph.menu_group;
    if (typeof group?.key !== "string" || !group.key.trim() ||
        typeof group.label !== "string" || !group.label.trim() || !Number.isFinite(group.order)) {
      looseModules.push(graph);
      continue;
    }
    if (!groups.has(group.key)) groups.set(group.key, { label: group.label, order: group.order, modules: [] });
    groups.get(group.key)!.modules.push(graph);
  }
  const groupedModules = [...groups.entries()].sort(([, a], [, b]) => a.order - b.order);
  const order = (graph: Graph) => Number.isFinite(graph.menu_order) ? graph.menu_order! : Number.MAX_SAFE_INTEGER;
  for (const [, group] of groupedModules) group.modules.sort((a, b) => order(a) - order(b));
  const first = groupedModules[0]?.[1].modules[0] ?? looseModules[0];
  const root = node("section", "offline-graph-view hidden");
  root.setAttribute("aria-label", "关联图谱");
  const sidebar = node("aside", "offline-graph-sidebar");
  sidebar.setAttribute("aria-label", "图谱模块");
  const filter = node("input");
  filter.type = "search";
  filter.placeholder = "搜索菜单、模块或场景";
  filter.setAttribute("aria-label", "搜索菜单、模块或场景");
  const search = node("div", "offline-graph-search");
  search.append(icon("search"), filter);
  const rows = node("ul", "offline-graph-modules");
  const body = node("div", "offline-graph-body");
  const frame = node("div", "offline-graph-frame");
  const heading = node("header", "offline-graph-heading");
  const scenes = node("div", "offline-graph-scenes");
  scenes.setAttribute("role", "group");
  scenes.setAttribute("aria-label", "业务场景");
  const tabs = node("div", "offline-graph-tabs");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "图谱视图");
  const columns = node("div", "offline-graph-columns");
  const main = node("section", "offline-graph-content");
  const inspector = node("aside", "offline-graph-inspector");
  inspector.setAttribute("aria-label", "选中项详情");
  function toggleRegion(region: HTMLElement, container: HTMLElement, name: string) {
    const toggle = action("", () => {
      region.hidden = !region.hidden;
      container.classList.toggle("offline-graph-single", region.hidden);
      if (region === sidebar) {
        if (region.hidden) heading.prepend(toggle);
        else sidebarHeading.append(toggle);
        toggle.focus({ preventScroll: true });
        if (!region.hidden) revealModule();
      }
      refresh();
    }, "offline-graph-toggle");
    function refresh() {
      toggle.title = (region.hidden ? "展开" : "收起") + name;
      toggle.setAttribute("aria-label", toggle.title);
      toggle.setAttribute("aria-expanded", String(!region.hidden));
    }
    region.id = region === sidebar ? "offline-graph-menu" : "offline-graph-details";
    toggle.setAttribute("aria-controls", region.id);
    toggle.append(icon("panel"));
    refresh();
    return toggle;
  }
  const sidebarHeading = node("div", "offline-graph-sidebar-heading");
  const modulesToggle = toggleRegion(sidebar, root, "图谱模块");
  const detailsToggle = toggleRegion(inspector, columns, "节点详情");
  sidebarHeading.append(iconHeading("h2", "图谱模块", "graph"), modulesToggle);
  sidebar.append(sidebarHeading, search, rows);
  columns.append(main, inspector);
  frame.append(heading, scenes, tabs, columns);
  body.append(frame);
  root.append(sidebar, body);

  let current: Position | undefined;
  let activeGraph: Graph;
  let activeScene: Scenario;
  let previewScene: GraphScenario | undefined;
  let selected: Selection;
  let drawing: ReturnType<typeof diagram> | null = null;
  let dataView: ReturnType<typeof createRoot> | undefined;
  let listMode = matchMedia("(max-width: 650px)").matches;
  const viewports = new Map<string, Viewport>();
  const expandedGroups = new Set<string>();
  const groupControls = new Map<string, { button: HTMLButtonElement; list: HTMLUListElement }>();
  let gapEvents: AbortController | undefined;
  const panelButtons = (["flow", "impact"] as const).map((panel) => {
    const button = action(panels[panel], () => switchPanel(panel));
    tabs.append(button);
    return { panel, button };
  });

  function switchPanel(panel: Panel) {
    if (!current || current.panel === panel) return;
    let item = current.item;
    if (panel === "flow") {
      const step = item?.kind === "effect"
        ? activeScene.effects.find((effect) => effect.key === item?.key)?.step_key
        : item?.kind === "impact"
          ? activeScene.impacts?.find((impact) => impact.key === item?.key)?.source_step_key
          : undefined;
      if (step) item = { kind: "step", key: step };
    }
    choose({ ...current, panel, item });
  }

  function choose(next: Position, replace = false) {
    if (!show(graphQuery(next))) return;
    if (current && !quick) reader.onLocation(graphQuery(current), replace);
  }

  function select(item: Selection) {
    if (current) {
      const panel = item.kind === "effect" && current.panel !== "data" ? "impact" : current.panel;
      choose({ ...current, panel, item }, panel === current.panel);
    }
  }

  function moduleRow(graph: Graph) {
    const row = node("li");
    const button = action("", () => choose({
      graph: graph.graph_key,
      scenario: graph.default_scenario_key ?? "",
      panel: "flow",
    }));
    button.dataset.graph = graph.graph_key;
    button.append(node("span", "", graph.menu.label));
    if (graph.release_no != null) button.title = graph.menu.label + " · " + graph.release_no;
    if (current?.graph === graph.graph_key) button.setAttribute("aria-current", "page");
    row.append(button);
    return row;
  }

  function setGroupOpen(key: string, open: boolean) {
    const control = groupControls.get(key);
    if (!control) return;
    control.list.hidden = !open;
    control.button.setAttribute("aria-expanded", String(open));
  }

  function revealModule() {
    requestAnimationFrame(() => {
      const active = rows.querySelector<HTMLButtonElement>('button[aria-current="page"]');
      if (!active?.offsetHeight || !rows.clientHeight) return;
      const viewport = rows.getBoundingClientRect(), row = active.getBoundingClientRect();
      if (row.top < viewport.top) rows.scrollTop += row.top - viewport.top;
      else if (row.bottom > viewport.bottom) rows.scrollTop += row.bottom - viewport.bottom;
    });
  }

  function moduleList() {
    const query = filter.value.normalize("NFKC").trim().toLowerCase();
    const terms = query ? query.split(/\s+/) : [];
    const matches = (graph: Graph, groupLabel = "") => {
      const searchable = [
        groupLabel, graph.menu.label, graph.title, graph.release_no, ...graph.scenarios.map((scene) => scene.label),
      ].join(" ").normalize("NFKC").toLowerCase();
      return terms.every((term) => searchable.includes(term));
    };
    const items = [];
    groupControls.clear();
    for (const [index, [key, group]] of groupedModules.entries()) {
      const modules = group.modules.filter((graph) => matches(graph, group.label));
      if (!modules.length) continue;
      const row = node("li", "offline-graph-menu-group");
      const list = node("ul", "offline-graph-menu-group-modules");
      list.id = `offline-graph-menu-group-${index}`;
      list.setAttribute("aria-label", group.label);
      list.append(...modules.map(moduleRow));
      const button = action("", () => {
        const open = list.hidden;
        if (!query) {
          if (open) expandedGroups.add(key);
          else expandedGroups.delete(key);
        }
        setGroupOpen(key, open);
      }, "offline-graph-menu-group-toggle");
      button.setAttribute("aria-controls", list.id);
      const count = node("small", "offline-graph-menu-group-count", String(modules.length));
      count.hidden = true;
      count.setAttribute("aria-hidden", "true");
      button.append(node("span", "", group.label), count);
      groupControls.set(key, { button, list });
      setGroupOpen(key, !!query || expandedGroups.has(key));
      row.append(button, list);
      items.push(row);
    }
    items.push(...looseModules.filter((graph) => matches(graph)).map(moduleRow));
    rows.replaceChildren(...(items.length ? items : [node("li", "offline-graph-muted", "没有匹配的图谱模块。")]));
  }
  filter.addEventListener("input", () => {
    moduleList();
    if (!filter.value.trim()) revealModule();
  });

  function sourceCard(
    symbol: "book" | "prototype" | "graph",
    label: string,
    onClick: (opener: HTMLButtonElement) => void,
    subtitle = "",
    claim = "",
  ) {
    const button = action("", () => onClick(button), "offline-graph-source");
    if (symbol !== "graph") button.setAttribute("aria-haspopup", "dialog");
    const content = node("span", "offline-graph-source-content");
    content.append(node("strong", "", label));
    if (subtitle) content.append(node("small", "", subtitle));
    if (claim) {
      const excerpt = claim.replace(/<a\b[^>]*>|<\/a>/gi, "")
        .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/[*`]/g, "")
        .split("\n").filter(line => !/^\s*\|?[\s:|-]+\|?\s*$/.test(line))
        .map(line => line.replace(/^\s*\||\|\s*$/g, "").replace(/\s*\|\s*/g, " · ").trim())
        .filter(Boolean).join("；");
      if (excerpt) content.append(node("span", "", excerpt.length > 110 ? excerpt.slice(0, 109) + "…" : excerpt));
    }
    button.append(icon(symbol), content, icon("arrow", 15));
    return button;
  }

  function popupButton(label: string, title: string, render: (body: HTMLElement) => void) {
    const button = action(label, () => {
      const dialog = node("dialog", "offline-node-dialog");
      dialog.setAttribute("aria-label", title);
      const header = node("div", "offline-graph-panel-title");
      const maximize = action("最大化", () => {
        maximize.textContent = dialog.classList.toggle("expanded") ? "还原窗口" : "最大化";
        dialog.style.removeProperty("width");
        dialog.style.removeProperty("height");
      });
      header.append(node("h2", "", title), maximize, action("关闭", () => dialog.close()));
      const body = node("div", "offline-node-body");
      render(body);
      dialog.append(header, body);
      dialog.addEventListener("close", () => dialog.remove(), { once: true });
      inspector.append(dialog);
      dialog.showModal();
    }, "offline-node-open");
    button.setAttribute("aria-haspopup", "dialog");
    return button;
  }

  function sources(keys: string[], prototypes: PrototypeSource[] = [], all = false) {
    const section = node("section", "offline-graph-sources");
    const local = prototypes.filter(reader.hasPrototype);
    if (local.length) {
      const entries = node("section", "offline-graph-inspector-section");
      entries.setAttribute("aria-label", "关联原型");
      entries.append(node("h3", "", "关联原型"));
      const card = (source: PrototypeSource) => sourceCard("prototype", source.label,
        (opener) => reader.previewPrototype(source, opener));
      entries.append(...(all ? local : local.slice(0, 2)).map(card));
      if (!all && local.length > 2) entries.append(popupButton(`全部原型（${local.length}）`, "关联原型",
        body => body.append(...local.map(card))));
      section.append(entries);
    }
    const wanted = new Set(keys);
    const permitted = activeScene.evidence.filter((source) => wanted.has(source.key) && reader.hasSection(source));
    if (permitted.length) {
      const entries = node("section", "offline-graph-inspector-section");
      entries.setAttribute("aria-label", "关联文档");
      entries.append(node("h3", "", "关联文档"));
      const card = (source: GraphEvidence) => sourceCard("book", source.label,
        (opener) => reader.previewSection(source, opener), source.document_label, source.claim);
      entries.append(...(all ? permitted : permitted.slice(0, 3)).map(card));
      if (!all && permitted.length > 3) entries.append(popupButton(`全部文档依据（${permitted.length}）`, "关联文档",
        body => body.append(...permitted.map(card))));
      section.append(entries);
    }
    return section.childElementCount ? section : null;
  }

  function effectObject(effect: GraphEffect) {
    return activeScene.data_objects.find((item) => item.key === effect.object_key);
  }

  function effectLabel(effect: GraphEffect) {
    return operationNames[effect.operation] + " · " + (effect.display_label ?? effectObject(effect)?.label ?? "数据对象");
  }

  function relatedImpacts(matches: (impact: GraphImpact) => boolean) {
    const impacts = activeScene.impacts?.filter(matches);
    if (!impacts?.length) return;
    const section = node("section", "offline-graph-inspector-section");
    section.append(node("h3", "", "下游影响"));
    for (const impact of impacts) {
      section.append(sourceCard("graph", impact.label, () => {
        select({ kind: "impact", key: impact.key });
      }, impact.target_label));
    }
    inspector.append(section);
  }

  function excerpt(text: string) {
    // A single evidence row may be extracted without the table header.
    const columns = isTableRow(text) ? text.trim().split(/(?<!\\)\|/).length - 2 : 0;
    const source = columns > 0 ? `|${" |".repeat(columns)}\n|${" --- |".repeat(columns)}\n${text.trim()}` : text;
    const body = reader.renderExcerpt(graphMarkdownSource(source));
    if (columns > 0) body.querySelector("thead")?.remove();
    body.classList.add("offline-graph-excerpt");
    return body;
  }

  function appendDetails(
    parent: HTMLElement,
    entries: readonly (readonly [label: string, value?: string])[],
  ) {
    const list = node("dl", "offline-graph-fields");
    for (const [label, value] of entries) {
      if (!value) continue;
      const field = node("div", "offline-graph-field");
      const detail = node("dd");
      detail.append(excerpt(value));
      field.append(node("dt", "", label), detail);
      list.append(field);
    }
    if (list.childElementCount) parent.append(list);
  }

  function inspectStep(step: GraphStep) {
    const module = activeScene.modules.find((item) => item.key === step.module_key);
    const heading = node("div", "offline-graph-panel-title");
    function details(label: string, first = "业务说明") {
      return popupButton(label, "节点详情 · " + step.label, body => {
        const nav = node("nav");
        nav.setAttribute("aria-label", "节点详情分类");
        const content = node("div", "offline-node-content");
        const views = new Map<string, () => void>();
        views.set("业务说明", () => {
          const plan = graphReading(step, new Map(activeScene.evidence.map(source => [source.key, source])), activeScene);
          const reading = node("div", "graph-reading");
          reading.append(excerpt(step.action));
          if (plan.routes.length) {
            const next = node("section", "reading-group reading-next");
            next.append(node("h4", "", "后续处理"), ...plan.routes.map(route => node("div", "", route)));
            reading.append(next);
          }
          function entry(item: ReadingNote) {
            const detail = node("div", "reading-note");
            if (item.condition && !item.text.startsWith(item.condition)) {
              const condition = node("div", "reading-condition");
              condition.append(excerpt(item.condition));
              detail.append(condition);
            }
            detail.append(excerpt(item.text));
            return detail;
          }
          for (const group of plan.groups) {
            const section = node("section", "reading-group");
            section.append(node("h4", "", group.label), ...group.items.map(entry));
            reading.append(section);
          }
          if (plan.archived) {
            const more = node("details"), archive = node("div", "reading-archive");
            more.append(node("summary", "", plan.summary), node("div", "reading-audit", plan.audit), archive);
            for (const group of plan.sections) {
              const section = node("details");
              section.append(node("summary", "", group.label + "（" + group.items.length + "）"));
              section.ontoggle = () => {
                if (section.open && section.childElementCount === 1) section.append(...group.items.map(entry));
              };
              archive.append(section);
            }
            reading.append(more);
          }
          content.append(reading);
        });
        if (changes.length) views.set("数据变化", () => {
          for (const effect of changes) {
            content.append(effectLinks([effect]));
            appendDetails(content, [["字段", effect.field], ["触发条件", effectText(effect.condition)],
              ["变化前", effectText(effect.before)], ["变化后", effectText(effect.after)]]);
          }
        });
        views.set("关联资料", () => content.append(sources(step.evidence_keys, module?.prototype_refs, true)
          ?? node("p", "", "此成品未包含相关资料。")));
        views.set("分支与影响", () => {
          for (const edge of links) {
            const target = activeScene.steps.find(row => row.key === edge.to_step);
            content.append(action(target?.label ?? "下一步", () => select({ kind: "step", key: edge.to_step })),
              excerpt(edge.condition));
          }
          for (const impact of activeScene.impacts ?? []) {
            if (impact.source_step_key === step.key)
              content.append(sourceCard("graph", impact.label, () => select({ kind: "impact", key: impact.key }), impact.target_label));
          }
          if (!content.childElementCount) content.append(node("p", "", "没有可显示的分支或下游影响。"));
        });
        function showTab(name: string) {
          content.replaceChildren();
          content.scrollTop = 0;
          for (const tab of nav.querySelectorAll("button")) tab.setAttribute("aria-pressed", String(tab.textContent === name));
          views.get(name)?.();
        }
        for (const name of views.keys()) nav.append(action(name, () => showTab(name)));
        body.append(nav, content);
        showTab(first);
      });
    }
    heading.append(node("h2", "", step.label), details("详情"));
    inspector.append(node("p", "offline-graph-eyebrow", module?.label ?? "业务步骤"), heading);
    inspector.append(excerpt(step.action));
    const changes = activeScene.effects.filter((effect) => effect.step_key === step.key);
    const writes = changes.filter(documentedWrite);
    const reads = changes.filter((effect) => effect.operation === "read");
    function effectLinks(items: GraphEffect[]) {
      const list = node("ul", "offline-graph-inspector-links");
      for (const effect of items) {
        const row = node("li");
        row.append(action(effectLabel(effect),
          () => select({ kind: "effect", key: effect.key }), "offline-graph-text-action"));
        if (effectText(effect.timing)) row.append(node("small", "", effect.timing));
        list.append(row);
      }
      return list;
    }
    if (writes.length) {
      const section = node("section", "offline-graph-inspector-section");
      section.setAttribute("aria-label", "本步写入");
      section.append(node("h3", "", "本步写入"), effectLinks(writes));
      inspector.append(section);
    }
    if (reads.length) {
      inspector.append(details(`读取资料（${reads.length}）`, "数据变化"));
    }
    const links = activeScene.transitions.filter((edge) => edge.from_step === step.key);
    if (links.length) {
      const section = node("section", "offline-graph-inspector-section");
      const list = node("ul", "offline-graph-inspector-links");
      section.append(node("h3", "", "流程连线"), list);
      for (const edge of links) {
        const target = activeScene.steps.find((item) => item.key === edge.to_step);
        const row = node("li");
        row.append(action(`${edgeKinds[edge.kind]} → ${target?.label ?? "下一步"}`,
          () => select({ kind: "edge", key: edge.key }), "offline-graph-text-action"));
        if (edge.condition) row.append(node("small", "", edge.condition));
        list.append(row);
      }
      inspector.append(section);
    }
    relatedImpacts((impact) => impact.source_step_key === step.key);
    const related = sources(step.evidence_keys, module?.prototype_refs);
    if (related) inspector.append(related);
  }

  function inspectTransition(edge: GraphTransition) {
    const from = activeScene.steps.find((step) => step.key === edge.from_step);
    const to = activeScene.steps.find((step) => step.key === edge.to_step);
    inspector.append(node("p", "offline-graph-eyebrow", edgeKinds[edge.kind]), node("h2", "", `${from?.label ?? ""} → ${to?.label ?? ""}`));
    appendDetails(inspector, [["条件", edge.condition], ["结果", edge.outcome]]);
    const related = sources(edge.evidence_keys);
    if (related) inspector.append(related);
  }

  function inspectEffect(effect: GraphEffect) {
    const object = effectObject(effect);
    inspector.append(node("p", "offline-graph-eyebrow", "数据变化"), node("h2", "", effectLabel(effect)));
    if (effect.display_note) inspector.append(node("p", "", effect.display_note));
    appendDetails(inspector, [
      ["字段", effect.field],
      ["发生时点", effectText(effect.timing)], ["触发条件", effectText(effect.condition)],
      ["变化前", effectText(effect.before)], ["变化后", effectText(effect.after)],
      ["数据定位", object?.correlation_keys.join(" · ")],
      ["结果", !effectText(effect.before) && !effectText(effect.after) ? "具体结果待补" : ""],
    ]);
    relatedImpacts((impact) => impact.source_effect_keys.includes(effect.key));
    const related = sources(effect.evidence_keys);
    if (related) inspector.append(related);
  }

  function inspectImpact(impact: GraphImpact) {
    inspector.append(node("p", "offline-graph-eyebrow", impact.target_label), node("h2", "", impact.label));
    if (impact.display_note) inspector.append(node("p", "", impact.display_note));
    appendDetails(inspector, [
      ["类型", impact.kind === "handoff" ? "下游流程" : "报表指标"],
      ["状态", impact.status === "needs_confirmation" ? "待核实" : "有资料依据"],
      ["条件", impact.condition], ["口径", impact.basis], ["时点", impact.timing],
    ]);
    const target = graphs.get(impact.target_graph_key);
    if (target?.scenarios.some((item) => item.key === impact.target_scenario_key)) {
      inspector.append(sourceCard("graph", "查看下游图谱", () => choose({
        graph: target.graph_key,
        scenario: impact.target_scenario_key,
        panel: "flow",
      })));
    }
    const gaps = activeScene.gaps.filter((gap) => gap.target_key === impact.key && gap.status !== "已核实");
    if (gaps.length) {
      const section = node("section", "offline-graph-inspector-section offline-graph-inspector-gaps");
      section.append(node("h3", "", "资料缺口"), gapList(gaps));
      inspector.append(section);
    }
    const related = sources(impact.evidence_keys);
    if (related) inspector.append(related);
  }

  function inspect() {
    inspector.replaceChildren();
    const item = selected;
    if (item.kind === "edge") {
      const edge = activeScene.transitions.find((value) => value.key === item.key);
      if (edge) return inspectTransition(edge);
    }
    if (item.kind === "effect") {
      const effect = activeScene.effects.find((value) => value.key === item.key);
      if (effect) return inspectEffect(effect);
    }
    if (item.kind === "impact") {
      const impact = activeScene.impacts?.find((value) => value.key === item.key);
      if (impact) return inspectImpact(impact);
    }
    const step = activeScene.steps.find((value) => value.key === item.key) ??
      activeScene.steps.find((value) => value.key === activeScene.start_step);
    if (step) inspectStep(step);
  }

  function selectedRow(label: string, detail: string, item: Selection) {
    const row = node("li");
    const button = action("", () => select(item), "offline-graph-list-row");
    button.append(node("strong", "", label));
    if (detail && !hasGraphMarkdown(detail)) button.append(node("small", "", detail));
    button.dataset.kind = item.kind;
    button.dataset.key = item.key;
    row.append(button);
    return row;
  }

  function gapList(gaps: Scenario["gaps"], locations?: Map<string, string>) {
    const list = node("ul", "offline-graph-gap-list");
    for (const gap of gaps) {
      const item = node("li");
      const location = locations?.get(gap.target_key);
      if (location) item.append(node("small", "", location));
      item.append(node("strong", "", (gap.status === "待验证" ? "待验证 · " : "") + gap.question));
      if (gap.missing_evidence) item.append(node("p", "", gap.missing_evidence));
      list.append(item);
    }
    return list;
  }

  function gapControl(gaps: Scenario["gaps"]) {
    const steps = new Map(activeScene.steps.map((step) => [step.key, step.label]));
    const objects = new Map(activeScene.data_objects.map((object) => [object.key, object.label]));
    const locations = new Map([
      [activeScene.key, activeScene.label],
      ...activeScene.modules.map((module) => [module.key, module.label] as const),
      ...steps,
      ...objects,
    ]);
    for (const edge of activeScene.transitions) {
      locations.set(edge.key, [steps.get(edge.from_step), steps.get(edge.to_step)].filter(Boolean).join(" → "));
    }
    for (const effect of activeScene.effects) {
      locations.set(effect.key, [steps.get(effect.step_key), objects.get(effect.object_key)].filter(Boolean).join(" · "));
    }
    for (const impact of activeScene.impacts ?? []) locations.set(impact.key, impact.label);
    const container = node("div", "offline-graph-gap-trigger");
    const panel = node("section", "offline-graph-gap-popup");
    panel.id = "offline-graph-gap-popup";
    panel.setAttribute("aria-labelledby", "offline-graph-gap-title");
    panel.tabIndex = 0;
    const title = node("h3", "", "资料缺口");
    title.id = "offline-graph-gap-title";
    const events = new AbortController();
    gapEvents = events;
    const { signal } = events;
    let mode: "closed" | "preview" | "pinned" = "closed";
    let closeTimer: number;
    const trigger = action("", () => show(mode === "pinned" ? "closed" : "pinned"), "offline-graph-gap-button");
    trigger.setAttribute("aria-label", `资料缺口 · ${gaps.length}`);
    trigger.setAttribute("aria-controls", panel.id);
    trigger.append(icon("help"));
    panel.append(title, gapList(gaps, locations));
    container.append(trigger, panel);

    function show(next: typeof mode) {
      mode = next;
      panel.hidden = next === "closed";
      trigger.setAttribute("aria-expanded", String(!panel.hidden));
    }

    container.addEventListener("pointerenter", (event) => {
      if (event.pointerType !== "mouse") return;
      window.clearTimeout(closeTimer);
      if (mode === "closed") show("preview");
    });
    container.addEventListener("pointerleave", (event) => {
      if (event.pointerType !== "mouse") return;
      closeTimer = window.setTimeout(() => {
        if (mode === "preview" && !container.contains(document.activeElement)) show("closed");
      }, 120);
    });
    trigger.addEventListener("focus", () => {
      if (mode === "closed" && trigger.matches(":focus-visible")) show("preview");
    });
    container.addEventListener("focusout", (event) => {
      if (!(event.relatedTarget instanceof Node) || !container.contains(event.relatedTarget)) show("closed");
    });
    document.addEventListener("pointerdown", (event) => {
      if (mode !== "closed" && event.target instanceof Node && !container.contains(event.target)) show("closed");
    }, { signal });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || mode === "closed") return;
      event.preventDefault();
      if (panel.contains(document.activeElement)) trigger.focus({ preventScroll: true });
      show("closed");
    }, { signal });
    signal.addEventListener("abort", () => window.clearTimeout(closeTimer));
    show("closed");
    return container;
  }

  function flowList() {
    const primary = new Set(activeScene.main_path);
    const steps = new Map(activeScene.steps.map((step) => [step.key, step]));
    const groups = [
      ["主流程", activeScene.main_path.flatMap((key) => steps.get(key) ?? [])] as const,
      ["分支与回查", activeScene.steps.filter((step) => !primary.has(step.key))] as const,
    ];
    for (const [label, items] of groups) {
      if (!items.length) continue;
      const list = node("ul", "offline-graph-rows");
      for (const step of items) list.append(selectedRow(step.label, step.action, { kind: "step", key: step.key }));
      main.append(node("h3", "", label), list);
    }
    if (current?.panel === "impact" && activeScene.impacts?.length) {
      const impacts = node("ul", "offline-graph-rows");
      for (const impact of activeScene.impacts) {
        impacts.append(selectedRow(impact.label, impact.target_label, { kind: "impact", key: impact.key }));
      }
      main.append(node("h3", "", "下游影响"), impacts);
    }
  }

  function syncSelection() {
    drawing?.syncSelection();
    for (const item of main.querySelectorAll<HTMLButtonElement>("button[data-kind][data-key]")) {
      item.setAttribute("aria-pressed", String(item.dataset.kind === selected.kind && item.dataset.key === selected.key));
    }
    inspect();
  }

  function renderPanel() {
    if (!current) return;
    drawing?.dispose();
    drawing = null;
    dataView?.unmount();
    dataView = undefined;
    gapEvents?.abort();
    gapEvents = undefined;
    main.replaceChildren();
    main.setAttribute("aria-label", panels[current.panel]);
    const intro = node("div", "offline-graph-panel-title");
    const title = current.panel === "flow" ? "流程画布" : panels[current.panel];
    intro.append(iconHeading("h2", title, current.panel === "data" ? "data" : "flow"));
    const actions = node("div", "offline-graph-panel-actions");
    actions.append(detailsToggle);
    if (activeScene.effects.length || current.panel === "data") {
      const inData = current.panel === "data";
      actions.append(action(inData ? "返回业务流程" : "查看全部数据变化", () => {
        switchPanel(inData ? "flow" : "data");
        main.querySelector<HTMLButtonElement>(".offline-graph-data-toggle")?.focus({ preventScroll: true });
      }, "offline-graph-data-toggle"));
    }
    if (current.panel !== "data") {
      const modeButton = action(listMode ? "切换为画布" : "切换为列表", () => {
        listMode = !listMode;
        renderPanel();
        syncSelection();
        main.querySelector<HTMLButtonElement>(".offline-graph-list-toggle")?.focus({ preventScroll: true });
      }, "offline-graph-list-toggle");
      actions.append(modeButton);
    }
    intro.append(actions);
    const gaps = activeScene.gaps.filter((gap) => gap.status !== "已核实");
    if (gaps.length) actions.append(gapControl(gaps));
    main.append(intro);
    if (activeScene.applicability) main.append(node("p", "offline-graph-applicability", activeScene.applicability));
    if (current.panel === "data") {
      const table = node("div", "offline-graph-data");
      main.append(table);
      dataView = createRoot(table);
      dataView.render(createElement(DataOverview, {
        scene: { ...activeScene, evidence: activeScene.evidence.filter(reader.hasSection) },
        onSelect: (key) => select({ kind: "effect", key }),
        onSource: reader.previewSection,
      }));
      return;
    }
    if (listMode) flowList();
    else {
      const viewportKey = JSON.stringify([current.graph, current.scenario, current.panel]);
      drawing = diagram(activeScene, current.panel === "impact", select, () => selected, inspector, {
        restore: viewports.get(viewportKey),
        save: (viewport) => viewports.set(viewportKey, viewport),
      });
      main.append(drawing.root);
    }
    if (current.panel === "impact" && !activeScene.impacts?.length) {
      main.append(node("p", "offline-graph-muted", "此场景没有记录下游影响。"));
    }
  }

  function show(params: URLSearchParams) {
    const graph = graphs.get(params.get("graph") || "");
    if (!graph) return false;
    const scene = graph.scenarios.find((item) => item.key === params.get("scenario")) ??
      graph.scenarios.find((item) => item.key === graph.default_scenario_key) ?? graph.scenarios[0];
    if (!scene) return false;
    const requested = params.get("panel");
    const panel = requested === "impact" || requested === "data" ? requested : "flow";
    const keys: readonly Selection["kind"][] = ["step", "edge", "effect", "impact"];
    const available = { step: scene.steps, edge: scene.transitions, effect: scene.effects, impact: scene.impacts ?? [] };
    const kind = keys.find((item) => available[item].some((value) => value.key === params.get(item)));
    const item = kind ? { kind, key: params.get(kind)! } : undefined;
    const previous = current;
    const graphChanged = previous?.graph !== graph.graph_key;
    const refresh = graphChanged || previous?.scenario !== scene.key || previous?.panel !== panel;
    const selectionChanged = previous?.item?.kind !== item?.kind || previous?.item?.key !== item?.key;
    current = { graph: graph.graph_key, scenario: scene.key, panel, item };
    activeGraph = graph;
    activeScene = scene;
    selected = item ?? { kind: "step", key: scene.start_step };
    if (quick) {
      if (refresh || !previewScene) previewScene = topology(scene);
      const location = current;
      inspect();
      quick.host.render(createElement(GraphQuickLook, {
        title: graph.title, scenes: graph.scenarios, scene: scene.key, impact: panel === "impact",
        onScene: scenario => choose({ graph: graph.graph_key, scenario, panel }),
        onImpact: impact => switchPanel(impact ? "impact" : "flow"),
        onClose: quick.close,
        onEnter: () => { quick.close(); reader.onLocation(graphQuery(location)); },
      }, sceneCanvas(previewScene, panel === "impact", selected, select, inspector, true)));
      return true;
    }
    if (graphChanged) {
      const group = graph.menu_group?.key;
      if (group && groups.has(group)) {
        expandedGroups.add(group);
        setGroupOpen(group, true);
      }
      if (!previous) moduleList();
      else for (const button of rows.querySelectorAll<HTMLButtonElement>("button[data-graph]")) {
        if (button.dataset.graph === graph.graph_key) button.setAttribute("aria-current", "page");
        else button.removeAttribute("aria-current");
      }
      revealModule();
      const label = node("div", "offline-graph-title");
      label.append(iconHeading("h1", graph.title, "graph"));
      if (graph.release_no != null) {
        const full = String(graph.release_no);
        const short = full.replace(/^(?:v5-|graph-source-)([0-9a-f]{8})-[0-9a-f-]{27}$/i, "$1");
        const tag = node("span", "offline-graph-version", "知识版本 " + short);
        tag.title = full;
        label.append(tag);
      }
      heading.replaceChildren(...(sidebar.hidden ? [modulesToggle] : []), label);
      if (reader.hasPrototype(graph.menu)) {
        const prototype = action("", () => reader.openPrototype(activeGraph.menu), "offline-graph-prototype-link");
        prototype.append(icon("prototype"), node("span", "", "打开模块原型"));
        heading.append(prototype);
      }
      scenes.replaceChildren(...graph.scenarios.map((value) => {
        const button = action(value.label, () => {
          if (current) choose({ ...current, scenario: value.key, item: undefined });
        });
        button.dataset.scenario = value.key;
        return button;
      }));
    }
    if (refresh) {
      for (const button of scenes.querySelectorAll<HTMLButtonElement>("button[data-scenario]")) {
        button.setAttribute("aria-pressed", String(button.dataset.scenario === scene.key));
      }
      for (const control of panelButtons) control.button.setAttribute("aria-pressed", String(panel === control.panel));
      renderPanel();
    }
    if (refresh || selectionChanged) syncSelection();
    return true;
  }

  function open(graphKey?: string) {
    if (graphKey) {
      const graph = graphs.get(graphKey);
      if (graph) choose({ graph: graph.graph_key, scenario: graph.default_scenario_key ?? "", panel: "flow" });
    } else if (current) choose(current);
    else if (first) choose({ graph: first.graph_key, scenario: first.default_scenario_key ?? "", panel: "flow" });
  }

  let closePreview: (() => void) | undefined;
  function preview(graphKey: string) {
    if (!graphs.has(graphKey)) return;
    closePreview?.();
    const container = node("div", "offline-graph-preview-host");
    document.body.append(container);
    const host = createRoot(container);
    const close = () => {
      closePreview = undefined;
      host.unmount();
      container.remove();
    };
    closePreview = close;
    mount({ ...reader, onLocation(params) {
      if (show(params)) reader.onLocation(params);
    } }, { host, close }).open(graphKey);
  }
  return {
    root,
    preview,
    closePreview: () => closePreview?.(),
    open,
    show,
  };
}

Object.assign(window, { VksReadonlyGraph: { mount } });
