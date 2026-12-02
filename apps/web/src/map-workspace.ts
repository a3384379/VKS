import { api } from "./api";
import type { MapContext, View, Workspace } from "./types";

export function entityContextView(type: string): View {
  if (type === "relation") return "relations";
  if (type === "journey") return "journeys";
  if (["document", "section", "document_section"].includes(type))
    return "documents";
  if (["page", "action", "scenario"].includes(type)) return "workbench";
  return "graph";
}

export function opensInMap(type: string) {
  return entityContextView(type) === "graph";
}

export async function readMapWorkspace(
  projectId: string,
  query: URLSearchParams,
  sequence = 0,
  signal?: AbortSignal,
): Promise<Workspace> {
  const {
    seed_id,
    navigation_entities,
    entity_types,
    has_prototype,
    ...header
  } = await api<
    MapContext &
      Pick<
        Workspace,
        | "project"
        | "analysis_sets"
        | "releases"
        | "selected_analysis_set"
        | "selected_release"
      >
  >(`/api/v4/projects/${projectId}/map-context?${query}`, { signal });
  return {
    ...header,
    map_context: {
      has_prototype,
      seed_id,
      navigation_entities,
      entity_types,
      entry: query.get("entity") || "",
      sequence,
    },
    entities: [],
    relations: [],
    evidence: [],
    documents: [],
    pages: [],
    actions: [],
    scenarios: [],
    sources: [],
    jobs: [],
    audit_events: [],
    unknowns: [],
    stats: {},
    capabilities: {},
  };
}

export function containsEntity(
  w: Workspace,
  entity: { entity_id: string; entity_revision_id: string },
) {
  return (w.map_context?.navigation_entities ?? w.entities).some(
    (row) =>
      row.id === entity.entity_id &&
      row.entity_revision_id === entity.entity_revision_id,
  );
}
