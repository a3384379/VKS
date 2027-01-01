import type { AssociationPreview, ReviewTarget } from "./AssociationReview";

export type ReviewRow = {
  item_id: string;
  label: string;
  module_label?: string;
  status: "pending" | "generated" | "insufficient" | "failed" | "unchanged";
  preview_id?: string | null;
  display_id?: string;
  can_confirm?: boolean;
  error?: string | { message?: string };
  request?: Record<string, unknown>;
};

export function reviewBody(item: ReviewTarget, analysis: string) {
  const { title: _title, enrich, ...target } = item;
  return {
    ...target,
    analysis_set_id: analysis,
    ...(enrich && target.binding_id && !target.additional_section_revision_ids?.length
      ? { mode: "documents", enrich: true }
      : { mode: "explain" }),
    refresh: true,
  };
}

export function previewState(result: AssociationPreview) {
  const unchanged = result.enrichment === "unchanged";
  const ready = !unchanged && !!result.can_confirm && !!result.preview_id;
  return {
    status: unchanged ? "unchanged" : ready ? "generated" : "insufficient",
    preview_id: ready ? result.preview_id : null,
    can_confirm: ready,
  } as const;
}

export function resultFilters(excluded: Set<string>, overrides: Record<string, ReviewRow>) {
  const rows = Object.values(overrides);
  return {
    excluded_item_ids: [...excluded],
    insufficient_item_ids: rows.filter(row => row.status === "insufficient").map(row => row.item_id),
    unchanged_item_ids: rows.filter(row => row.status === "unchanged").map(row => row.item_id),
  };
}

export function batchChanges(
  candidates: ReviewRow[], remaining: number, excluded: Set<string>,
  overrides: Record<string, ReviewRow>, edits: Map<string, string>,
) {
  const byItem = new Map(candidates.map(row => [row.item_id, row.preview_id]));
  const staleEdit = [...edits].some(([item, preview]) => !excluded.has(item) && byItem.get(item) !== preview);
  const staleRow = candidates.some(row => {
    const latest = overrides[row.item_id];
    return excluded.has(row.item_id) || (latest && (row.status !== latest.status ||
      (row.preview_id ?? null) !== (latest.preview_id ?? null)));
  });
  if (staleEdit || byItem.size !== remaining || candidates.length !== remaining || staleRow)
    throw new Error("批次内容已变化，请重新打开预览核对。");
  return candidates.filter(row => row.status !== "unchanged");
}
