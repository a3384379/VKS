import "./DocumentNavigation.css";

import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import {
  ChevronRight,
  FileText,
  Folder,
  FolderOpen,
  LoaderCircle,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
} from "lucide-react";
import { handbookNeighbors } from "../../../packages/handbook-template/src";

const compactDirectoryQuery = "(max-width: 700px)";

function subscribeToDirectoryWidth(update: () => void) {
  const media = window.matchMedia(compactDirectoryQuery);
  media.addEventListener("change", update);
  return () => media.removeEventListener("change", update);
}

function isCompactDirectory() {
  return window.matchMedia(compactDirectoryQuery).matches;
}

export type NavigationDocument = {
  kind: "document";
  id: string;
  entity_id?: string;
  name: string;
  path: string;
};
export type NavigationFolder = {
  kind: "folder";
  id: string;
  name: string;
  path: string;
  children: NavigationNode[];
};
export type NavigationNode = NavigationDocument | NavigationFolder;
export type NavigationCategory = {
  id: string;
  name: string;
  path: string;
  children: NavigationNode[];
};
export type NavigationPackage = {
  id: string;
  name: string;
  categories: NavigationCategory[];
};
export type DocumentNavigation = { packages: NavigationPackage[] };
export type NavigationSection = {
  id: string;
  revision_id: string;
  name: string;
  content: string;
  heading_level?: number;
};
export type NavigationArticle = {
  revision_id: string;
  name: string;
  sections: NavigationSection[];
};
type DocumentInfo = {
  id: string;
  revision_id: string;
  name: string;
  path: string;
  namespace?: string;
  package_id?: string | null;
};
type Entry = {
  document: NavigationDocument;
  package: NavigationPackage;
  category: NavigationCategory;
  folders: NavigationFolder[];
};

export function navigationEntries(navigation?: DocumentNavigation): Entry[] {
  const entries: Entry[] = [];
  for (const pack of navigation?.packages || [])
    for (const category of pack.categories) {
      const visit = (nodes: NavigationNode[], folders: NavigationFolder[]) => {
        for (const node of nodes)
          if (node.kind === "document")
            entries.push({ document: node, package: pack, category, folders });
          else visit(node.children, [...folders, node]);
      };
      visit(category.children, []);
    }
  return entries;
}

export function firstNavigationDocument(
  navigation: DocumentNavigation | undefined,
  documents: DocumentInfo[],
): string {
  const visible = new Set(documents.map((doc) => doc.revision_id));
  return (
    navigationEntries(navigation).find((entry) =>
      visible.has(entry.document.id),
    )?.document.id ||
    documents[0]?.revision_id ||
    ""
  );
}

function visibleNavigation(
  navigation: DocumentNavigation | undefined,
  documents: DocumentInfo[],
): DocumentNavigation {
  const known = new Map(documents.map((doc) => [doc.revision_id, doc]));
  const retained = new Set<string>();
  const nodes = (items: NavigationNode[]): NavigationNode[] =>
    items.flatMap<NavigationNode>((node) => {
      if (node.kind === "document") {
        const doc = known.get(node.id);
        if (!doc) return [];
        retained.add(doc.revision_id);
        return [{ ...node, name: doc.name, path: node.path || doc.path }];
      }
      const children = nodes(node.children);
      return children.length ? [{ ...node, children }] : [];
    });
  const packages = (navigation?.packages || [])
    .map((pack) => ({
      ...pack,
      categories: pack.categories
        .map((category) => ({
          ...category,
          children: nodes(category.children),
        }))
        .filter((category) => category.children.length),
    }))
    .filter((pack) => pack.categories.length);
  const extra = documents.filter((doc) => !retained.has(doc.revision_id));
  if (extra.length)
    packages.push({
      id: "vks-visible-documents",
      name: "项目文档",
      categories: [
        {
          id: "vks-visible-all",
          name: "全部文档",
          path: "",
          children: extra.map((doc) => ({
            kind: "document",
            id: doc.revision_id,
            entity_id: doc.id,
            name: doc.name,
            path: doc.path,
          })),
        },
      ],
    });
  return { packages };
}

export function documentNeighbors(
  navigation: DocumentNavigation | undefined,
  documents: DocumentInfo[],
  revision: string,
) {
  return handbookNeighbors(navigationEntries(visibleNavigation(navigation, documents)), revision);
}

type Heading = { section: NavigationSection; children: Heading[] };
function headingArticle(document: NavigationArticle): NavigationArticle {
  return {
    revision_id: document.revision_id,
    name: document.name,
    sections: document.sections.map((section) => ({
      id: section.id,
      revision_id: section.revision_id,
      name: section.name,
      heading_level:
        section.heading_level ??
        /^ {0,3}(#{1,6})\s/.exec(section.content)?.[1].length ??
        1,
      content: "",
    })),
  };
}
function chapterTree(document: NavigationArticle): Heading[] {
  const roots: Heading[] = [],
    stack: Array<{ heading: Heading; level: number }> = [];
  let firstHeading = true;
  for (let index = 0; index < document.sections.length; index++) {
    const section = document.sections[index];
    if (section.heading_level === 0) continue;
    const level =
      section.heading_level ||
      /^ {0,3}(#{1,6})\s/.exec(section.content)?.[1].length ||
      1;
    const title = firstHeading && level === 1 && section.name === document.name;
    firstHeading = false;
    if (title) continue;
    while (stack.length && stack[stack.length - 1].level >= level) stack.pop();
    const heading = { section, children: [] };
    (stack.length ? stack[stack.length - 1].heading.children : roots).push(
      heading,
    );
    stack.push({ heading, level });
  }
  return roots;
}

function headingAncestors(
  headings: Heading[],
  selected: string,
): string[] | undefined {
  for (const heading of headings) {
    if (heading.section.revision_id === selected) return [];
    const child = headingAncestors(heading.children, selected);
    if (child) return [heading.section.revision_id, ...child];
  }
}

// Count only visible rows. A page crossing a folder boundary repeats the
// ancestor folders so their names, controls and list hierarchy stay available.
const directoryPageSize = 40;
type DirectoryRow = { node: NavigationNode; parents: NavigationFolder[] };

function expandedDirectory(nodes: NavigationNode[], expanded: Set<string>) {
  const rows: DirectoryRow[] = [];
  function visit(items: NavigationNode[], parents: NavigationFolder[]) {
    for (const node of items) {
      rows.push({ node, parents });
      if (node.kind === "folder" && expanded.has(node.id))
        visit(node.children, [...parents, node]);
    }
  }
  visit(nodes, []);
  return rows;
}

function pageTree(rows: DirectoryRow[]) {
  const root: NavigationNode[] = [];
  const opened = new Map<string, NavigationFolder>();
  for (const { node, parents } of rows) {
    let children = root;
    for (const folder of parents) {
      let copy = opened.get(folder.id);
      if (!copy) {
        copy = { ...folder, children: [] };
        children.push(copy);
        opened.set(folder.id, copy);
      }
      children = copy.children;
    }
    if (node.kind === "document") children.push(node);
    else {
      const folder = { ...node, children: [] };
      children.push(folder);
      opened.set(node.id, folder);
    }
  }
  return root;
}

export function DocumentLibrary({
  navigation,
  documents,
  selectedDocument,
  selectedSection,
  currentDocument,
  scopeKey,
  selectionVersion,
  query,
  onQuery,
  allDocuments,
  onShowAll,
  onOpen,
  loadDocument,
  linkedDocuments = [],
  hidden,
  children,
}: {
  navigation?: DocumentNavigation;
  documents: DocumentInfo[];
  selectedDocument: string;
  selectedSection: string;
  currentDocument: NavigationArticle | null;
  scopeKey: string;
  selectionVersion?: number;
  query: string;
  onQuery: (value: string) => void;
  allDocuments: boolean;
  onShowAll: () => void;
  onOpen: (document: string, section?: string, fromCategory?: boolean) => void;
  loadDocument: (
    revision: string,
    signal: AbortSignal,
  ) => Promise<NavigationArticle>;
  linkedDocuments?: string[];
  hidden?: boolean;
  children: ReactNode;
}) {
  const compact = useSyncExternalStore(
    subscribeToDirectoryWidth,
    isCompactDirectory,
  );
  const [desktopDirectoryOpen, setDesktopDirectoryOpen] = useState(true);
  const [mobileDirectoryOpen, setMobileDirectoryOpen] = useState(allDocuments);
  const directoryOpen = compact ? mobileDirectoryOpen : desktopDirectoryOpen;
  const setDirectoryOpen = compact
    ? setMobileDirectoryOpen
    : setDesktopDirectoryOpen;
  const directoryId = useId();
  const directoryToggle = useRef<HTMLButtonElement>(null);
  const closeMobileDirectory = () => {
    setMobileDirectoryOpen(false);
    directoryToggle.current?.focus({ preventScroll: true });
  };
  const openFromDirectory = (document: string, section?: string) => {
    onOpen(document, section);
    if (compact) closeMobileDirectory();
  };
  const tree = useMemo(
    () => visibleNavigation(navigation, documents),
    [navigation, documents],
  );
  const entries = useMemo(() => navigationEntries(tree), [tree]);
  const location = entries.find(
    (entry) => entry.document.id === selectedDocument,
  );
  const [packageId, setPackage] = useState(
    location?.package.id || tree.packages[0]?.id || "",
  );
  const [categoryId, setCategory] = useState(
    location?.category.id || tree.packages[0]?.categories[0]?.id || "",
  );
  const [folders, setFolders] = useState<Set<string>>(new Set());
  const [articles, setArticles] = useState<Set<string>>(new Set());
  const [chapters, setChapters] = useState<Set<string>>(new Set());
  const [cache, setCache] = useState<Record<string, NavigationArticle>>({});
  const [pending, setPending] = useState<Set<string>>(new Set());
  const [errors, setErrors] = useState<Set<string>>(new Set());
  const loader = useRef(loadDocument),
    controllers = useRef(new Map<string, AbortController>());
  const sidebar = useRef<HTMLDivElement>(null);
  const categoryTabs = useRef<HTMLDivElement>(null);
  loader.current = loadDocument;
  const identity = scopeKey + ":" + selectionVersion;
  const generation = useRef(identity);
  const entryPath = location
    ? [
        location.package.id,
        location.category.id,
        ...location.folders.map((folder) => folder.id),
      ].join("|")
    : "";
  useEffect(() => {
    generation.current = identity;
    for (const controller of controllers.current.values()) controller.abort();
    controllers.current.clear();
    setCache({});
    setPending(new Set());
    setErrors(new Set());
    return () => {
      for (const controller of controllers.current.values()) controller.abort();
      controllers.current.clear();
    };
  }, [identity]);
  useEffect(() => {
    if (!location) return;
    setPackage(location.package.id);
    setCategory(location.category.id);
    setFolders(
      (previous) =>
        new Set([...previous, ...location.folders.map((folder) => folder.id)]),
    );
  }, [selectedDocument, entryPath]);
  useEffect(() => {
    if (
      !currentDocument ||
      !documents.some((doc) => doc.revision_id === currentDocument.revision_id)
    )
      return;
    setCache((previous) => ({
      ...previous,
      [currentDocument.revision_id]: headingArticle(currentDocument),
    }));
    setErrors(
      (previous) =>
        new Set(
          [...previous].filter((id) => id !== currentDocument.revision_id),
        ),
    );
    setPending(
      (previous) =>
        new Set(
          [...previous].filter((id) => id !== currentDocument.revision_id),
        ),
    );
  }, [currentDocument, documents]);
  useEffect(() => {
    if (!selectedSection || !cache[selectedDocument]) return;
    const ancestors = headingAncestors(
      chapterTree(cache[selectedDocument]),
      selectedSection,
    );
    if (ancestors)
      setChapters((previous) => new Set([...previous, ...ancestors]));
  }, [selectedDocument, selectedSection, cache]);
  const request = (revision: string) => {
    if (cache[revision] || controllers.current.has(revision)) return;
    const controller = new AbortController(),
      expected = identity;
    controllers.current.set(revision, controller);
    setPending((previous) => new Set([...previous, revision]));
    setErrors(
      (previous) => new Set([...previous].filter((id) => id !== revision)),
    );
    void loader
      .current(revision, controller.signal)
      .then((document) => {
        if (
          !controller.signal.aborted &&
          generation.current === expected &&
          document.revision_id === revision
        )
          setCache((previous) => ({
            ...previous,
            [revision]: headingArticle(document),
          }));
      })
      .catch(() => {
        if (!controller.signal.aborted && generation.current === expected)
          setErrors((previous) => new Set([...previous, revision]));
      })
      .finally(() => {
        if (controllers.current.get(revision) === controller)
          controllers.current.delete(revision);
        if (generation.current === expected)
          setPending(
            (previous) =>
              new Set([...previous].filter((id) => id !== revision)),
          );
      });
  };
  useEffect(() => {
    if (hidden || !directoryOpen) return;
    for (const revision of articles)
      if (
        documents.some((doc) => doc.revision_id === revision) &&
        !cache[revision] &&
        !errors.has(revision)
      )
        request(revision);
  }, [articles, cache, identity, documents, hidden, directoryOpen]);
  const pack =
    tree.packages.find((pack) => pack.id === packageId) ||
    location?.package ||
    tree.packages[0];
  const category =
    pack?.categories.find((category) => category.id === categoryId) ||
    (location?.package.id === pack?.id ? location?.category : undefined) ||
    pack?.categories[0];
  const categoryCounts = useMemo(() => {
    const byCategory = new Map<NavigationCategory, Set<string>>();
    for (const entry of entries) {
      let ids = byCategory.get(entry.category);
      if (!ids) byCategory.set(entry.category, (ids = new Set()));
      ids.add(entry.document.id);
    }
    return byCategory;
  }, [entries]);
  const showDirectory = directoryOpen && !hidden;
  const term = query.trim().toLowerCase();
  const flatDirectory = allDocuments || !!term;
  const rows = useMemo(
    () =>
      showDirectory && !flatDirectory && category
        ? expandedDirectory(category.children, folders)
        : [],
    [showDirectory, flatDirectory, category, folders],
  );
  const matches = useMemo(() => {
    const unique = new Map<string, Entry>();
    if (showDirectory && flatDirectory) {
      for (const entry of entries) {
        const fields = [
          entry.document.name,
          entry.document.path,
          entry.category.name,
          ...entry.folders.map((folder) => folder.name),
        ];
        if (fields.join(" ").toLowerCase().includes(term))
          unique.set(entry.document.id, entry);
      }
    }
    return [...unique.values()];
  }, [entries, term, flatDirectory, showDirectory]);
  const length = flatDirectory ? matches.length : rows.length;
  const pages = Math.ceil(length / directoryPageSize);
  const pageKey = JSON.stringify([
    scopeKey,
    pack?.id,
    category?.id,
    selectedDocument,
    selectedSection,
    term,
    allDocuments,
  ]);
  const [pageChoice, setPageChoice] = useState({ key: "", page: 0 });
  const pendingPageFocus = useRef(false);
  const selectedIndex = term ? 0 : Math.max(0, flatDirectory
    ? matches.findIndex((entry) => entry.document.id === selectedDocument)
    : rows.findIndex(({ node }) => node.id === selectedDocument));
  const page = Math.max(
    0,
    Math.min(
      pages - 1,
      pageChoice.key === pageKey
        ? pageChoice.page
        : Math.floor(selectedIndex / directoryPageSize),
    ),
  );
  const start = page * directoryPageSize;
  const treePage = useMemo(
    () => pageTree(rows.slice(start, start + directoryPageSize)),
    [rows, start],
  );
  useLayoutEffect(() => {
    if (!pendingPageFocus.current) return;
    pendingPageFocus.current = false;
    const list = sidebar.current;
    if (pageChoice.key !== pageKey || !list) return;
    list.scrollTop = 0;
    list.querySelector<HTMLButtonElement>(
      ".document-folder, .document-open, .document-search-results button",
    )?.focus();
  }, [pageChoice, pageKey]);
  const goToPage = (next: number) => {
    if (next < 0 || next >= pages || next === page) return;
    pendingPageFocus.current = true;
    setPageChoice({ key: pageKey, page: next });
  };
  const pageKeys = (event: KeyboardEvent) => {
    if (event.altKey || event.metaKey || event.ctrlKey) return;
    const step = event.key === "PageDown" ? 1 : event.key === "PageUp" ? -1 : 0;
    if (step && page + step >= 0 && page + step < pages) {
      event.preventDefault();
      goToPage(page + step);
    }
  };
  useEffect(() => {
    if (hidden || !directoryOpen) return;
    const frame = requestAnimationFrame(() =>
      (
        sidebar.current?.querySelector(".document-heading-row.selected") ||
        sidebar.current?.querySelector(".document-open[aria-current='page']")
      )?.scrollIntoView({ block: "nearest", inline: "nearest" }),
    );
    return () => cancelAnimationFrame(frame);
  }, [
    selectedDocument,
    selectedSection,
    entryPath,
    cache[selectedDocument],
    hidden,
    directoryOpen,
  ]);
  useEffect(() => {
    if (hidden || !directoryOpen) return;
    categoryTabs.current
      ?.querySelector("button.active")
      ?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [category?.id, allDocuments, hidden, directoryOpen]);
  const toggle = (
    update: (
      value: Set<string> | ((previous: Set<string>) => Set<string>),
    ) => void,
    id: string,
  ) =>
    update((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const openCategory = (
    pack: NavigationPackage,
    category: NavigationCategory,
  ) => {
    setPackage(pack.id);
    setCategory(category.id);
    onQuery("");
    const first = entries.find(
      (entry) =>
        entry.package.id === pack.id && entry.category.id === category.id,
    );
    if (first) onOpen(first.document.id, "", true);
  };
  const headingNodes = (nodes: Heading[], documentId: string): ReactNode => (
    <ul className="document-heading-tree">
      {nodes.map(({ section, children }) => (
        <li key={section.revision_id}>
          <div
            className={
              "document-heading-row " +
              (selectedSection === section.revision_id ? "selected" : "")
            }
          >
            {children.length ? (
              <button
                className="tree-toggle"
                aria-label={`${chapters.has(section.revision_id) ? "收起" : "展开"}下级章节 ${section.name}`}
                aria-expanded={chapters.has(section.revision_id)}
                onClick={() => toggle(setChapters, section.revision_id)}
              >
                <ChevronRight size={12} />
              </button>
            ) : (
              <span className="tree-spacer" />
            )}
            <button
              className="heading-link"
              onClick={() => openFromDirectory(documentId, section.revision_id)}
            >
              {section.name}
            </button>
          </div>
          {children.length > 0 &&
            chapters.has(section.revision_id) &&
            headingNodes(children, documentId)}
        </li>
      ))}
    </ul>
  );
  const nodes = (items: NavigationNode[]): ReactNode => (
    <ul className="document-tree">
      {items.map((node) =>
        node.kind === "folder" ? (
          <li key={node.id}>
            <button
              className="document-folder"
              aria-expanded={folders.has(node.id)}
              onClick={() => toggle(setFolders, node.id)}
            >
              <ChevronRight size={13} />
              {folders.has(node.id) ? (
                <FolderOpen size={15} />
              ) : (
                <Folder size={15} />
              )}
              <span>{node.name}</span>
            </button>
            {folders.has(node.id) && nodes(node.children)}
          </li>
        ) : (
          <li
            key={node.id}
            className={
              "document-node " + (selectedDocument === node.id ? "current" : "")
            }
          >
            <div className="document-node-row">
              <button
                className="tree-toggle"
                aria-label={`${articles.has(node.id) ? "收起" : "展开"}章节 ${node.name}`}
                aria-expanded={articles.has(node.id)}
                onClick={() => {
                  toggle(setArticles, node.id);
                  if (!articles.has(node.id)) request(node.id);
                }}
              >
                <ChevronRight size={13} />
              </button>
              <button
                className="document-open"
                aria-current={selectedDocument === node.id ? "page" : undefined}
                onClick={() => openFromDirectory(node.id)}
              >
                <FileText size={14} />
                <span>{node.name}</span>
                {linkedDocuments.includes(node.id) && (
                  <i className="link-dot" />
                )}
              </button>
            </div>
            {articles.has(node.id) &&
              (pending.has(node.id) ? (
                <div className="tree-loading">
                  <LoaderCircle size={12} />
                  正在读取章节…
                </div>
              ) : errors.has(node.id) ? (
                <button className="tree-retry" onClick={() => request(node.id)}>
                  章节未能读取，重试
                </button>
              ) : cache[node.id] ? (
                chapterTree(cache[node.id]).length ? (
                  headingNodes(chapterTree(cache[node.id]), node.id)
                ) : (
                  <div className="tree-loading">本篇为连续正文</div>
                )
              ) : null)}
          </li>
        ),
      )}
    </ul>
  );
  return (
    <section
      className="document-library"
      hidden={hidden}
      onKeyDown={(event) => {
        if (
          compact &&
          directoryOpen &&
          event.key === "Escape" &&
          !event.defaultPrevented
        ) {
          event.preventDefault();
          closeMobileDirectory();
        }
      }}
    >
      <div className="document-library-header">
        <button
          type="button"
          ref={directoryToggle}
          className="document-directory-toggle"
          aria-expanded={directoryOpen}
          aria-controls={`${directoryId}-categories ${directoryId}-tree`}
          onClick={() => setDirectoryOpen(!directoryOpen)}
        >
          {directoryOpen ? (
            <PanelLeftClose size={16} />
          ) : (
            <PanelLeftOpen size={16} />
          )}
          {directoryOpen ? "收起目录" : "展开目录"}
        </button>
        <nav
          className="document-categories"
          aria-label="文档分类"
          id={`${directoryId}-categories`}
          hidden={!directoryOpen}
        >
          {showDirectory && tree.packages.length > 1 && (
            <label className="document-package-picker">
              <span>资料包</span>
              <select
                aria-label="文档资料包"
                value={pack?.id || ""}
                onChange={(event) => {
                  const next = tree.packages.find(
                    (pack) => pack.id === event.target.value,
                  );
                  if (next?.categories[0])
                    openCategory(next, next.categories[0]);
                }}
              >
                {tree.packages.map((pack) => (
                  <option key={pack.id} value={pack.id}>
                    {pack.name}
                  </option>
                ))}
              </select>
            </label>
          )}
          <div className="document-category-tabs" ref={categoryTabs}>
            {showDirectory && (
              <button type="button" className={allDocuments ? "active" : ""}
                aria-current={allDocuments ? "page" : undefined}
                onClick={() => { onQuery(""); onShowAll(); }}>
                所有文档 <span>{documents.length}</span>
              </button>
            )}
            {showDirectory &&
              pack?.categories.map((item) => (
                <button
                  key={item.id}
                  className={!allDocuments && item.id === category?.id ? "active" : ""}
                  aria-current={!allDocuments && item.id === category?.id ? "page" : undefined}
                  onClick={() => openCategory(pack, item)}
                >
                  {item.name}
                  <span>{categoryCounts.get(item)?.size || 0}</span>
                </button>
              ))}
          </div>
        </nav>
      </div>
      <div
        className="documents-space"
        data-mobile-directory-open={
          compact && directoryOpen ? "true" : undefined
        }
      >
        <aside
          className="doc-sidebar"
          aria-label="文档目录"
          id={`${directoryId}-tree`}
          hidden={!directoryOpen}
        >
          {showDirectory && (
            <>
              <div className="sidebar-title">
                <FileText size={17} />
                <b>{term ? "全部搜索结果" : allDocuments ? "所有文档" : category?.name || "项目知识库"}</b>
                <span>
                  {flatDirectory
                    ? matches.length
                    : (category && categoryCounts.get(category)?.size) || 0}
                </span>
              </div>
              <div className="search">
                <Search size={15} />
                <input
                  aria-label="搜索文档"
                  placeholder="搜索全部分类的文档…"
                  value={query}
                  onChange={(event) => onQuery(event.target.value)}
                />
              </div>
              {pages > 1 && (
                <nav
                  aria-label={term ? "搜索结果分页" : "文档目录分页"}
                  className="document-pagination"
                >
                  <button
                    type="button"
                    onClick={() => goToPage(page - 1)}
                    disabled={page === 0}
                  >
                    上一页
                  </button>
                  <span role="status">
                    {start + 1}–{Math.min(start + directoryPageSize, length)} /{" "}
                    {length}
                  </span>
                  <button
                    type="button"
                    onClick={() => goToPage(page + 1)}
                    disabled={page === pages - 1}
                  >
                    下一页
                  </button>
                </nav>
              )}
              <div className="doc-list" ref={sidebar} onKeyDown={pageKeys}>
                {flatDirectory ? (
                  <div className="document-search-results">
                    {matches.length ? (
                      matches
                        .slice(start, start + directoryPageSize)
                        .map((entry) => (
                          <button
                            key={entry.document.id}
                            aria-current={entry.document.id === selectedDocument ? "page" : undefined}
                            onClick={() => {
                              onQuery("");
                              openFromDirectory(entry.document.id);
                            }}
                          >
                            <FileText size={14} />
                            <span>
                              {entry.document.name}
                              <small>
                                {[
                                  entry.package.name,
                                  entry.category.name,
                                  ...entry.folders.map((folder) => folder.name),
                                ].join(" / ")}
                              </small>
                            </span>
                          </button>
                        ))
                    ) : (
                      <p className="document-tree-empty">{term ? "没有匹配的文档" : "当前版本没有可阅读的文档"}</p>
                    )}
                  </div>
                ) : category ? (
                  nodes(treePage)
                ) : (
                  <p className="document-tree-empty">
                    当前版本没有可阅读的文档
                  </p>
                )}
              </div>
            </>
          )}
        </aside>
        {children}
      </div>
    </section>
  );
}
