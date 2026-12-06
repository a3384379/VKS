import { api } from "../../web/src/api";
import type { Route } from "./studioNavigation";
import type { Catalog } from "./Workspace";

export function prototypeStartupUrl(route: Route) {
  if (!route.project || !route.analysis || route.release ||
      route.view !== "prototype" && (route.view || !(route.package || route.binding || route.page_ref))) return;
  const params = new URLSearchParams({
    analysis_set_id: route.analysis, separate_graph_material: "true", prototype_entry: route.package || "",
  });
  if (route.page_ref) params.set("page_ref", route.page_ref);
  if (route.binding) params.set("entry_binding", route.binding);
  return `/api/v3/projects/${route.project}/interactive/catalog?${params}`;
}

export function preparePrototypeStartup(route: Route, signal: AbortSignal) {
  const url = prototypeStartupUrl(route);
  if (url) return { url, result: api<Catalog>(url, { signal }).catch(() => null) };
}
