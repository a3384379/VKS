// Shared by the Studio adapter and the offline reader. Only opaque revision IDs
// and reading positions are stored. Labels always come from the current catalog.
type Visit = { id: string; section: string; progress: number };
type Article = { id: string; name: string };
type Category = { name: string; documents: Article[] };
type Library = { name: string; categories: Category[] };

export function readingHistory(scope: string) {
  const key = "vks.reading.v1:" + scope;
  let visits: Visit[] = [];
  try {
    const rows = JSON.parse(localStorage.getItem(key) || "[]");
    if (Array.isArray(rows)) visits = rows.filter(row => row && typeof row.id === "string"
      && typeof row.section === "string" && Number.isInteger(row.progress)
      && row.progress >= 0 && row.progress <= 100).slice(0, 12);
  } catch { /* File readers may disable storage. */ }
  return {
    recent: () => visits,
    record(visit: Visit) {
      visits = [visit, ...visits.filter(row => row.id !== visit.id)].slice(0, 12);
      try { localStorage.setItem(key, JSON.stringify(visits)); } catch { /* session only */ }
    },
  };
}

const el = <T extends keyof HTMLElementTagNameMap>(tag: T, className: string, text?: string) => {
  const node = document.createElement(tag);
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};
const button = (cls: string, label: string, run: () => void) => {
  const node = el("button", cls);
  node.type = "button";
  node.setAttribute("aria-label", label);
  node.addEventListener("click", run);
  return node;
};
const icons = {
  file: "M14 2H5v20h14V7l-5-5ZM14 2v6h5M9 12h6m-6 4h5",
  folder: "M2 7V5q0-2 2-2h5l3 3h8q2 0 2 2v10q0 2-2 2H4q-2 0-2-2ZM2 10h20",
  arrow: "M5 12h14m-6-6 6 6-6 6",
  recent: "M3 12a9 9 0 1 0 2-6L2 9m0-5v5h5m5-2v5l3 2",
  book: "M12 6Q8 3 2 4v15q5-1 10 2 5-3 10-2V4q-6-1-10 2v15",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  graph: "M3 21v-9h4v9zM10 21V3h4v18zM17 21V8h4v13z",
  focus: "M8 3H3v5m13-5h5v5M3 16v5h5m8 0h5v-5",
  exit: "M3 8h5V3m8 0v5h5M3 16h5v5m8 0v-5h5",
};
export function readerIcon(key: keyof typeof icons) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  node.setAttribute("aria-hidden", "true");
  node.setAttribute("viewBox", "0 0 24 24");
  node.setAttribute("class", "hb-icon");
  const path = document.createElementNS(node.namespaceURI, "path");
  path.setAttribute("d", icons[key]);
  node.append(path);
  return node;
}

export function renderOverview(container: HTMLElement, options: {
  title: string; subtitle?: string; introduction?: string;
  libraries: Library[]; diagrams: number | string; history: ReturnType<typeof readingHistory>;
  open: (id: string, section?: string) => void;
}) {
  const { title, libraries, open } = options;
  const categories = libraries.flatMap(pack => pack.categories);
  const docs = new Map(categories.flatMap(group => group.documents.map(doc => [doc.id, doc] as const)));
  const recent = options.history.recent().filter(row => docs.has(row.id)).slice(0, 3);
  const banner = el("header", "hb-banner");
  const identity = el("div", "hb-identity");
  const heading = el("h1", "", title);
  heading.setAttribute("aria-label", title === "项目知识手册" ? title : title + " 项目知识手册");
  identity.append(el("div", "hb-eyebrow", options.subtitle || "项目知识手册"), heading);
  if (options.introduction) identity.append(el("p", "hb-cover-lead", options.introduction));
  const stats = el("div", "hb-stats");
  for (const [count, label, icon] of [
    [docs.size, "篇文档", "file"], [categories.length, "个分类", "folder"], [options.diagrams, "幅图表", "graph"],
  ] as const) {
    const stat = el("div", "");
    stat.append(readerIcon(icon), el("strong", "", String(count)), el("span", "", label));
    stats.append(stat);
  }
  identity.append(stats);
  const first = docs.values().next().value;
  if (first) {
    const start = button("hb-start-reading", "开始阅读", () => open(first.id));
    start.append("开始阅读", readerIcon("arrow"));
    identity.append(start);
  }
  // Layered pages with a folded bookmark, drawn entirely by the shared stylesheet.
  const art = el("div", "hb-book-art");
  art.setAttribute("aria-hidden", "true");
  for (const name of ["shadow", "cover", "paper", "sheet", "bookmark"]) art.append(el("i", "hb-art-" + name));
  banner.append(identity, art);
  container.replaceChildren(banner);
  const block = (title: string, icon: "recent" | "grid") => {
    const label = el("h2", "hb-block-label");
    label.append(readerIcon(icon), title);
    container.append(label);
  };
  if (recent.length) {
    block("继续阅读", "recent");
    const list = el("div", "hb-grid hb-recent");
    for (const row of recent) {
      const doc = docs.get(row.id)!;
      const item = button("hb-visit", "继续阅读 " + doc.name, () => open(doc.id, row.section));
      const track = el("span", "hb-visit-track");
      track.style.setProperty("--read", row.progress + "%");
      item.append(readerIcon("file"), el("b", "", doc.name), el("small", "", row.progress + "%"), track);
      list.append(item);
    }
    container.append(list);
  }
  for (const pack of libraries) {
    if (!pack.categories.length) continue;
    block(libraries.length > 1 ? pack.name : "按分类浏览", "grid");
    const grid = el("div", "hb-grid");
    for (const group of pack.categories) {
      const card = el("section", "hb-group");
      const titleRow = el("h3", "");
      const mark = el("span", "hb-folder-mark");
      mark.append(readerIcon("folder"));
      titleRow.append(mark, el("span", "", group.name), el("small", "", group.documents.length + " 篇"));
      const list = el("div", "hb-links");
      const append = (doc: Article) => {
        const node = button("hb-doc", "阅读 " + doc.name, () => open(doc.id));
        node.title = doc.name;
        node.append(readerIcon("file"), el("span", "", doc.name), readerIcon("arrow"));
        list.append(node);
      };
      group.documents.slice(0, 3).forEach(append);
      card.append(titleRow, list);
      if (group.documents.length > 3) {
        const more = button("hb-expand-group", "展开分类 " + group.name, () => {
          const expanded = more.getAttribute("aria-expanded") !== "true";
          if (expanded) group.documents.slice(3).forEach(append);
          else while (list.children.length > 3) list.lastElementChild!.remove();
          more.setAttribute("aria-expanded", String(expanded));
          more.setAttribute("aria-label", (expanded ? "收起分类 " : "展开分类 ") + group.name);
          more.textContent = expanded ? "收起" : "查看全部 " + group.documents.length + " 篇";
          if (expanded) (list.children[3] as HTMLElement).focus();
          else more.scrollIntoView({block:"nearest"});
        });
        more.setAttribute("aria-expanded", "false");
        more.textContent = "查看全部 " + group.documents.length + " 篇";
        card.append(more);
      }
      grid.append(card);
    }
    container.append(grid);
  }
}

// The host handles actual section navigation, including back/forward and deep links.
export function trackReading(pane: HTMLElement, id: string, history: ReturnType<typeof readingHistory>) {
  const root = pane.closest<HTMLElement>(".vks-handbook")!;
  const outline = pane.querySelector<HTMLDetailsElement>(".hb-rail .article-toc");
  if (outline && pane.clientWidth >= 1010 && outline.closest<HTMLElement>(".document-reader")?.dataset.readRail !== "收起") outline.open = true;
  let headings: { link: HTMLAnchorElement; target: HTMLElement }[] | undefined;
  function findHeadings() {
    return Array.from(pane.querySelectorAll<HTMLAnchorElement>(".article-toc a[href^='#section-']")).flatMap(link => {
      const target = pane.querySelector<HTMLElement>("#" + CSS.escape(link.hash.slice(1)));
      return target ? [{ link, target }] : [];
    });
  }
  let selected: HTMLAnchorElement | undefined;
  let frame = 0, save = 0;
  let visit: Visit | undefined;
  const persist = () => {
    if (visit) history.record(visit);
    clearTimeout(save);
  };
  function measure() {
    frame = 0;
    if (!pane.clientHeight) return;
    const height = pane.scrollHeight - pane.clientHeight;
    const progress = height > 0 ? Math.min(100, Math.max(0, Math.round(100 * pane.scrollTop / height))) : 100;
    root.style.setProperty("--hb-progress", progress + "%");
    const top = pane.getBoundingClientRect().top + Math.min(110, pane.clientHeight / 3);
    let current: HTMLAnchorElement | undefined;
    headings ??= findHeadings();
    if (height > 0 && pane.scrollTop > 0) {
      let start = 0, end = headings.length;
      while (start < end) {
        const mid = (start + end) >>> 1;
        if (pane.scrollTop >= height - 1 || headings[mid].target.getBoundingClientRect().top <= top) start = mid + 1;
        else end = mid;
      }
      current = headings[start - 1]?.link;
    }
    if (selected !== current) {
      selected?.removeAttribute("aria-current");
      selected = current;
      selected?.setAttribute("aria-current", "location");
      if (selected && outline?.open && pane.clientWidth >= 1010) {
        const nav = selected.parentElement!;
        // Portable handbooks scroll the rail, Studio scrolls the inner nav.
        const rail = outline.closest<HTMLElement>(".hb-rail")!;
        const scroller = nav.scrollHeight > nav.clientHeight ? nav : rail;
        const viewport = scroller.getBoundingClientRect();
        const item = selected.getBoundingClientRect();
        if (item.bottom > viewport.bottom || item.top < viewport.top) {
          scroller.scrollTop += item.top - viewport.top - viewport.height / 3;
        }
      }
    }
    visit = { id, section: current?.hash.slice("#section-".length) || "", progress };
    clearTimeout(save);
    save = window.setTimeout(persist, 300);
  }
  const schedule = () => { if (!frame) frame = requestAnimationFrame(measure); };
  const observer = new ResizeObserver(schedule);
  observer.observe(pane);
  const article = pane.querySelector(".hb-article");
  const changes = new MutationObserver(() => { headings = undefined; schedule(); });
  if (article) {
    observer.observe(article);
    changes.observe(article, { subtree: true, childList: true });
  }
  pane.addEventListener("scroll", schedule, { passive: true });
  window.addEventListener("pagehide", persist);
  measure();
  return () => {
    observer.disconnect();
    changes.disconnect();
    pane.removeEventListener("scroll", schedule);
    window.removeEventListener("pagehide", persist);
    cancelAnimationFrame(frame);
    persist();
    root.style.removeProperty("--hb-progress");
  };
}
