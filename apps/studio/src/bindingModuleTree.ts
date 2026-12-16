export type ModuleBinding = {
  id: string;
  package_id: string;
  scope?: string;
  target: {
    route: string;
    frame_path?: string[];
    selector: string;
    label: string;
  };
};
export type ModulePage = {
  package_id: string;
  route: string;
  label: string;
  menu_group?: string;
  frame_path?: string[];
};
export type BindingModuleNode = {
  kind?: "page" | "component";
  id: string;
  label: string;
  path: string[];
  bindingIds: Set<string>;
  children: BindingModuleNode[];
};
export const bindingPageKey = (
  binding: Pick<ModuleBinding, "package_id" | "target">,
) => JSON.stringify([binding.package_id, binding.target.route]);
const cleanTitle = (name: string) => name.split(" · ")[0].trim();
const decode = (value: string) => {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
};

// A charge export flattens src/pages/<page>/components/<component>
// (sometimes with a feature directory and without "pages") into one filename.
// Only a full segment in the same package and directory can identify an owner.
function componentOwners(bindings: ModuleBinding[], menuPackages: Set<string>) {
  const pages = new Map<string, string | null>();
  const components = new Map<string, { directory: string; segments: string[] }>();
  const seen = new Set<string>();
  for (const binding of bindings) {
    if (!menuPackages.has(binding.package_id)) continue;
    const key = bindingPageKey(binding);
    if (seen.has(key)) continue;
    seen.add(key);
    const parts = binding.target.route.split(/[?#]/)[0].split("/").map(decode);
    const filename = parts.pop();
    if (!filename || !/\.html?$/i.test(filename)) continue;
    const stem = filename.replace(/\.html?$/i, "");
    const component = parts.at(-1) === "components";
    if (component) parts.pop();
    const directory = JSON.stringify([binding.package_id, ...parts]);
    if (component) {
      const segments = stem.split("__");
      if (segments[0] === "pages") segments.shift();
      // The last segment names the component itself, never its parent page.
      segments.pop();
      const marker = segments.indexOf("components");
      components.set(key, { directory, segments: marker < 0 ? segments : segments.slice(0, marker) });
    } else {
      const id = JSON.stringify([directory, stem]);
      pages.set(id, pages.has(id) ? null : key);
    }
  }
  const owners = new Map<string, string>();
  for (const [key, { directory, segments }] of components) {
    const matches = new Set<string | null>();
    for (const segment of segments) {
      const candidate = pages.get(JSON.stringify([directory, segment]));
      if (candidate !== undefined) matches.add(candidate);
    }
    const [owner] = matches;
    if (matches.size === 1 && owner) owners.set(key, owner);
  }
  return owners;
}

/** Build only from readable bindings; metadata supplies names, never extra rows. */
export function bindingModuleTree(
  bindings: ModuleBinding[],
  packages: { id: string; name: string }[] = [],
  pages: ModulePage[] = [],
) {
  const pageNames = new Map<string, { name: string; depth: number }>();
  const remember = (key: string, label: string, depth: number) => {
    const name = cleanTitle(label),
      old = pageNames.get(key);
    if (name && (!old || depth < old.depth))
      pageNames.set(key, { name, depth });
  };
  const readable = new Set(bindings.map(bindingPageKey));
  const menu = new Map<string, { group: string; label: string; order: number }>();
  const menuPackages = new Set<string>();
  const order = new Map<string, number>();
  for (const page of pages) {
    const key = JSON.stringify([page.package_id, page.route]);
    if (!readable.has(key)) continue;
    const group = page.menu_group?.trim();
    if (group && !menu.has(key)) {
      menu.set(key, { group, label: page.label, order: menu.size });
      menuPackages.add(page.package_id);
    }
    remember(key, page.label, (page.frame_path || []).length);
  }
  for (const binding of bindings)
    if (binding.scope === "module" || binding.target.selector === "body")
      remember(
        bindingPageKey(binding),
        binding.target.label,
        (binding.target.frame_path || []).length,
      );
  const packageNames = new Map(packages.map((p) => [p.id, p.name]));
  const hasDirectories = new Set(
    bindings
      .filter((b) => {
        const parts = b.target.route
          .split(/[?#]/)[0]
          .split("/")
          .filter(Boolean);
        return parts.length > (parts[0] === "actual" ? 2 : 1);
      })
      .map((b) => b.package_id),
  );
  const roots: BindingModuleNode[] = [],
    nodes = new Map<string, BindingModuleNode>(),
    byPage = new Map<string, BindingModuleNode>();
  const owners = componentOwners(bindings, menuPackages);
  // Build owners first even when a saved component precedes its pending page.
  const nested: ModuleBinding[] = [];
  for (const binding of bindings) {
    const pageId = bindingPageKey(binding);
    if (owners.has(pageId) && !menu.has(pageId)) {
      nested.push(binding);
      continue;
    }
    const route = binding.target.route.split(/[?#]/)[0];
    const parts = route.split("/").filter(Boolean).map(decode);
    // The offline adapter's /actual prefix is transport, not a business module.
    if (parts[0] === "actual") parts.shift();
    const directories = parts.slice(0, -1);
    const entry = menu.get(pageId);
    let names = directories;
    if (entry) {
      names = [entry.group];
    } else if (menuPackages.has(binding.package_id)) {
      // Keep non-menu routes reachable without guessing their business parent.
      names = directories.includes("components")
        ? ["未归类组件", ...directories.filter((part) => part !== "components")]
        : ["其他页面", ...directories];
    } else if (!names.length) {
      names = [hasDirectories.has(binding.package_id)
        ? "其他页面"
        : packageNames.get(binding.package_id) || "其他页面"];
    }
    let children = roots;
    for (let i = 0; i < names.length; i++) {
      const id = JSON.stringify([
        "module",
        binding.package_id,
        names.slice(0, i + 1),
      ]);
      let node = nodes.get(id);
      if (!node) {
        node = {
          id,
          label: names[i],
          path: names.slice(0, i + 1),
          bindingIds: new Set(),
          children: [],
        };
        nodes.set(id, node);
        children.push(node);
      }
      if (entry) order.set(id, Math.min(order.get(id) ?? Infinity, entry.order));
      children = node.children;
    }
    let page = byPage.get(pageId);
    if (!page) {
      const fallback = parts.at(-1)?.replace(/\.[a-z0-9]+$/i, "") || "首页";
      const label = entry?.label || pageNames.get(pageId)?.name || fallback;
      page = {
        kind: "page",
        id: JSON.stringify(["page", binding.package_id, binding.target.route]),
        label,
        path: [...names, label],
        bindingIds: new Set(),
        children: [],
      };
      if (entry) order.set(page.id, entry.order);
      byPage.set(pageId, page);
      nodes.set(page.id, page);
      children.push(page);
    }
    page.bindingIds.add(binding.id);
  }
  const componentNames = new Map<BindingModuleNode, string>();
  for (const binding of nested) {
    const key = bindingPageKey(binding);
    const parent = byPage.get(owners.get(key)!)!;
    let page = byPage.get(key);
    if (!page) {
      const route = binding.target.route;
      const parts = decode(route.split(/[?#]/)[0].split("/").pop()!).replace(/\.html?$/i, "").split("__");
      const name = parts.slice(parts.lastIndexOf("components") + 1).join("/");
      const title = pageNames.get(key)?.name;
      // Some offline titles are source paths or incomplete template expressions.
      const label = !title || title.includes("/components/") || /==.*\?/.test(title)
        ? name
        : title;
      page = {
        kind: "component",
        id: JSON.stringify(["page", binding.package_id, route]),
        label,
        path: [...parent.path, label],
        bindingIds: new Set(),
        children: [],
      };
      componentNames.set(page, name);
      byPage.set(key, page);
      nodes.set(page.id, page);
      parent.children.push(page);
    }
    page.bindingIds.add(binding.id);
  }
  // Group totals include descendants once. Two component pages can have the
  // same caption, e.g. a detail drawer and a separate detail view.
  function finish(node: BindingModuleNode) {
    const counts = new Map<string, number>();
    for (const child of node.children) {
      finish(child);
      counts.set(child.label, (counts.get(child.label) || 0) + 1);
      for (const id of child.bindingIds) node.bindingIds.add(id);
    }
    for (const child of node.children) {
      if (child.kind === "component" && counts.get(child.label)! > 1) {
        child.label += " · " + componentNames.get(child);
        child.path[child.path.length - 1] = child.label;
      }
    }
  }
  roots.forEach(finish);
  // Keep equal labels in different packages distinct and identifiable.
  const rootCounts = new Map<string, number>();
  for (const node of roots)
    rootCounts.set(node.label, (rootCounts.get(node.label) || 0) + 1);
  for (const node of roots)
    if (rootCounts.get(node.label)! > 1) {
      const packageId = JSON.parse(node.id)[1];
      node.label += ` · ${packageNames.get(packageId) || packageId.slice(0, 8)}`;
      const qualify = (current: BindingModuleNode) => {
        current.path[0] = node.label;
        current.children.forEach(qualify);
      };
      qualify(node);
    }
  const sort = (rows: BindingModuleNode[]) => {
    rows.sort((a, b) =>
      (order.get(a.id) ?? menu.size) - (order.get(b.id) ?? menu.size) ||
      a.label.localeCompare(b.label, "zh-CN"),
    );
    for (const node of rows) sort(node.children);
  };
  sort(roots);
  return { roots, nodes, byPage, hasMenu: menu.size > 0 };
}

// Count only the active module. Independent component previews are destinations,
// never surrogate markers for similarly named controls in the parent page.
export function moduleKnowledge<T extends ModuleBinding & {excluded?: boolean; validity_status?: string; target: { state?: string }}>(
  rows: T[], packageId?: string, page?: {route: string; frame_path: string[]} | null,
) {
  if (!packageId || !page || !Array.isArray(page.frame_path)) return { current: undefined, components: [] as T[] };
  const modules = rows.filter(row => row.package_id === packageId && !row.excluded &&
    (!row.validity_status || row.validity_status === "valid") && row.target?.selector === "body" &&
    !row.target.state && JSON.stringify(row.target.frame_path || []) === JSON.stringify(page.frame_path));
  const exact = modules.filter(row => row.target.route === page.route);
  const current = exact.length === 1 ? exact[0] : undefined;
  if (!current || modules.length === 1) return { current, components: [] as T[] };
  const owners = componentOwners(modules, new Set([packageId]));
  const id = bindingPageKey(current);
  return { current, components: modules.filter(row => owners.get(bindingPageKey(row)) === id) };
}
