import { useEffect, useState } from "react";
import { api, ApiError } from "../../web/src/api";
import type { ReviewTarget } from "./AssociationReview";
import type { BatchStatus, ScanStatus } from "./BatchAssociations";
import type { Binding, Catalog } from "./Workspace";

export type PendingRow = {
  item_id: string;
  label: string;
  module_label: string;
  request: ReviewTarget;
};

type Page<T> = {
  selection_version: number;
  version: string;
  bindings: (Omit<Binding, "sections"> & {
    sections: { document_name: string }[];
  })[];
  pending: PendingRow[];
  first_detail: T | null;
  next_offset: number | null;
  total: number;
  batch: BatchStatus;
  scan?: ScanStatus;
  reference_documents?: Catalog["documents"];
  without_definitions?: string[];
  reference_sources?: Record<string, string>;
  directories?: Record<string, import("./BindingsManager").DirectoryPage[]>;
};

export type AssociationIndex<T> = Page<T> & {
  path: string;
  detailPath: string;
};

async function readIndex(
  project: string,
  catalog: Catalog,
  signal: AbortSignal,
) {
  const base = `/api/v3/projects/${project}`;
  const scope =
    "analysis_set_id=" + encodeURIComponent(catalog.analysis_set_id);
  const path = `${base}/associations/management?${scope}`;
  const first = await api<Page<Binding>>(path, { signal, headers: { Prefer: "include-scan-lazy" } });
  if (first.selection_version !== catalog.selection_version) {
    throw new Error("资料版本已更新，请重新加载关联清单。");
  }
  // Keep lightweight metadata for the module tree and cross-page selection.
  // Never splice pages backed by different scans or visibility decisions.
  let offset = first.next_offset;
  while (offset != null) {
    const next = await api<Page<Binding>>(
      `${path}&offset=${offset}&version=${encodeURIComponent(first.version)}`,
      { signal },
    );
    if (
      first.version !== next.version ||
      (next.next_offset !== null && next.next_offset <= offset)
    )
      throw new Error("关联清单已变更，请重新加载。");
    first.bindings.push(...next.bindings);
    first.pending.push(...next.pending);
    offset = next.next_offset;
  }
  if (first.bindings.length + first.pending.length !== first.total)
    throw new Error("关联清单不完整，请重新加载。");
  return {
    ...first,
    path,
    detailPath: `${base}/interactive/bindings?${scope}`,
  };
}

export function useAssociationManagement(project: string, catalog?: Catalog) {
  const [result, setResult] = useState<{
    catalog: Catalog;
    project: string;
    index?: AssociationIndex<Binding>;
    error?: string;
    legacy?: boolean;
  }>();
  useEffect(() => {
    if (!catalog) {
      setResult(undefined);
      return;
    }
    const controller = new AbortController();
    void readIndex(project, catalog, controller.signal)
      .then((index) => {
        if (!controller.signal.aborted) setResult({ catalog, project, index });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        // Previous Studio servers do not expose the management endpoint.
        if (
          error instanceof ApiError &&
          error.status === 404 &&
          error.code === "VKS_REQUEST_FAILED"
        )
          setResult({ catalog, project, legacy: true });
        else setResult({ catalog, project, error: error.message });
      });
    return () => controller.abort();
  }, [project, catalog]);
  return result?.catalog === catalog && result?.project === project
    ? result
    : undefined;
}

export function useAssociationSearch<T>(
  index: AssociationIndex<T> | undefined,
  query: string,
) {
  const needle = query.trim();
  const [result, setResult] = useState<{
    index: AssociationIndex<T>;
    needle: string;
    ids?: Set<string>;
    error?: string;
  }>();
  useEffect(() => {
    if (!index || !needle) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      const params = new URLSearchParams({
        q: needle,
        limit: "1",
        version: index.version,
      });
      void api<{ matched_ids: string[] }>(index.path + "&" + params, {
        signal: controller.signal,
      })
        .then((response) => {
          if (!controller.signal.aborted)
            setResult({ index, needle, ids: new Set(response.matched_ids) });
        })
        .catch((error) => {
          if (!controller.signal.aborted)
            setResult({ index, needle, error: error.message });
        });
    }, 200);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [index, needle]);
  const current =
    result?.index === index && result?.needle === needle ? result : undefined;
  return {
    matches: current?.ids,
    error: current?.error,
    busy: !!index && !!needle && !current,
  };
}

export function useAssociationDetail<
  T extends {
    id: string;
    binding_version?: number;
    point_revision_id?: string;
  },
>(
  index: AssociationIndex<T> | undefined,
  row?: { id: string; binding_version?: number; point_revision_id?: string },
) {
  const [cache, setCache] = useState<{
    index: AssociationIndex<T>;
    items: Map<string, T>;
  }>();
  const [failure, setFailure] = useState<{
    index: AssociationIndex<T>;
    id: string;
    message: string;
  }>();
  const id = row?.id;
  const version = row?.binding_version;
  const point = row?.point_revision_id;
  const item =
    index && id
      ? index.first_detail?.id === id
        ? index.first_detail
        : cache?.index === index
          ? cache.items.get(id)
          : undefined
      : undefined;
  useEffect(() => {
    if (!index || !id || item) return;
    const controller = new AbortController();
    setFailure(undefined);
    void api<T[]>(index.detailPath + "&binding_id=" + encodeURIComponent(id), {
      signal: controller.signal,
    })
      .then((rows) => {
        if (controller.signal.aborted) return;
        const detail = rows.find((b) => b.id === id);
        if (
          !detail ||
          detail.binding_version !== version ||
          detail.point_revision_id !== point
        )
          throw new Error("关联已更新，请重新加载清单。");
        setCache((previous) => {
          const items = new Map(
            previous?.index === index ? previous.items : [],
          );
          items.set(id, detail);
          if (items.size > 12) items.delete(items.keys().next().value!);
          return { index, items };
        });
      })
      .catch((error) => {
        if (!controller.signal.aborted)
          setFailure({ index, id, message: error.message });
      });
    return () => controller.abort();
  }, [index, id, version, point, item]);
  return {
    item,
    error:
      failure && failure.index === index && failure.id === id
        ? failure.message
        : undefined,
  };
}
