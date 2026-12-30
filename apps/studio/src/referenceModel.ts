import { api, mutation } from "../../web/src/api";

export type ReferenceScope =
  | { analysis_set_id: string }
  | { release_id: string };
export type ReferenceContext = {
  project: string;
  scope: ReferenceScope;
  version: number;
  label: string;
};

export type ReferenceDocument = {
  id: string;
  revision_id: string;
  name: string;
  path?: string;
  package_id?: string | null;
};
export type ReferenceChapter = {
  revision_id: string;
  name: string;
  content: string;
  start_line?: number;
  end_line?: number;
  heading_level?: number;
  reference_href?: string;
};
export type ReferenceDocumentDetail = ReferenceDocument & {
  content?: string;
  partial?: boolean;
  row_version?: number;
  reference_href?: string;
  sections: ReferenceChapter[];
};
export type LoadReferenceDocument = (
  revision: string,
  signal?: AbortSignal,
) => Promise<ReferenceDocumentDetail>;

export type ResolutionStatus =
  | "resolved"
  | "missing_document"
  | "missing_section"
  | "ambiguous"
  | "out_of_scope"
  | "unavailable"
  | "unsupported";
export type ContentStatus = "unchanged" | "changed" | "unknown";
export type ReferenceIndexState =
  | "ready"
  | "partial"
  | "building"
  | "error"
  | "not_available";
export type ReferenceDirection = "outgoing" | "incoming";
export type ReferenceLocation = {
  document_revision_id: string;
  section_revision_id?: string | null;
  document_title?: string;
  section_title?: string | null;
  section_path?: string[] | string | null;
  content_sha256?: string;
};
type SourceRange = {
  start_offset?: number;
  end_offset?: number;
  start_line?: number;
  end_line?: number;
  start_column?: number;
  end_column?: number;
  line?: number;
  column?: number;
};
export type DocumentReference = {
  reference_id: string;
  direction: ReferenceDirection | "both";
  presentation?: "embed" | "link";
  source_document_id: string;
  source_document_revision_id: string;
  source_section_revision_id?: string | null;
  source_document_title: string | null;
  source_section_title?: string | null;
  source_section_path?: string[] | string | null;
  source_declaration_sha256?: string;
  declaration_sha256?: string;
  target_document_revision_id?: string | null;
  target_document_id?: string | null;
  target_section_revision_id?: string | null;
  target_document_title?: string | null;
  target_section_title?: string | null;
  target_section_path?: string[] | string | null;
  target_content_sha256?: string | null;
  resolution_status: ResolutionStatus;
  content_status: ContentStatus;
  excluded: boolean;
  binding_origin?: "explicit" | "inferred" | null;
  basis_target_content_sha256?: string | null;
  raw_href: string;
  href?: string;
  link_text?: string;
  excerpt?: string;
  occurrence?: SourceRange | null;
  source_range?: SourceRange | null;
  candidates?: ReferenceLocation[] | null;
};
export type ReferenceSummary = {
  checked_reference_count: number;
  unresolved_reference_count: number;
  changed_reference_count: number;
  excluded_reference_count: number;
};
export type ReferencePage = {
  scope?: { selection_version?: number };
  generation: string | null;
  index_state: ReferenceIndexState;
  items: DocumentReference[];
  next_cursor?: string | null;
  truncated?: boolean;
  reason?: string | null;
  checked_at?: string | null;
  summary?: ReferenceSummary | null;
  suggestion?: {
    target: (ReferenceLocation & { href: string; label: string }) | null;
    reason: string;
  } | null;
  pagination?: {
    page: number;
    page_size: number;
    total_count: number;
    total_pages: number;
  } | null;
};

export const suggestibleStatuses: ResolutionStatus[] = ["missing_document", "missing_section", "ambiguous"];

export function canSuggestReference(item: DocumentReference) {
  return !item.excluded && suggestibleStatuses.includes(item.resolution_status);
}

export const referenceStatus: Record<ResolutionStatus, string> = {
  resolved: "可定位",
  missing_document: "找不到目标文档",
  missing_section: "找不到目标章节",
  ambiguous: "目标不唯一",
  out_of_scope: "目标未收录在当前版本",
  unavailable: "当前版本中无法读取目标",
  unsupported: "暂不支持此引用",
};
export const indexStatus: Record<ReferenceIndexState, string> = {
  ready: "引用索引已就绪",
  partial: "部分引用已检查",
  building: "引用索引正在更新",
  error: "本次引用检查未完成",
  not_available: "此资料未包含引用索引",
};

export function referenceQuery(
  context: ReferenceContext,
  kind: "query" | "check",
  filters: object,
  signal: AbortSignal,
) {
  return api<ReferencePage>(
    `/api/v4/projects/${context.project}/document-references/${kind}`,
    {
      ...mutation("POST", { ...context.scope, limit: 20, ...filters }),
      signal,
    },
  );
}

export function referenceLocation(
  item: DocumentReference,
  direction: ReferenceDirection,
): ReferenceLocation | undefined {
  if (direction === "incoming")
    return {
      document_revision_id: item.source_document_revision_id,
      section_revision_id: item.source_section_revision_id,
      document_title: item.source_document_title || undefined,
      section_title: item.source_section_title,
      section_path: item.source_section_path,
    };
  if (
    item.excluded ||
    item.resolution_status !== "resolved" ||
    !item.target_document_revision_id
  )
    return;
  return {
    document_revision_id: item.target_document_revision_id,
    section_revision_id: item.target_section_revision_id,
    document_title: item.target_document_title || undefined,
    section_title: item.target_section_title,
    section_path: item.target_section_path,
    content_sha256: item.target_content_sha256 || undefined,
  };
}

export function chapterPaths(chapters: ReferenceChapter[]) {
  const paths = new Map<string, string>();
  const path: { name: string; level: number }[] = [];
  for (const chapter of chapters) {
    const level = chapter.heading_level || 0;
    if (level) {
      while (path.length && path[path.length - 1].level >= level) path.pop();
      path.push({ name: chapter.name, level });
    }
    paths.set(
      chapter.revision_id,
      (level ? path.map((item) => item.name) : [chapter.name]).join(" / "),
    );
  }
  return paths;
}

export function chapterPath(chapters: ReferenceChapter[], revision: string) {
  return chapterPaths(chapters).get(revision) || "";
}

export function displayPath(location: ReferenceLocation) {
  const { section_path: path } = location;
  return Array.isArray(path) && path.length
    ? path.join(" / ")
    : typeof path === "string" && path
      ? path
      : location.section_title || "";
}

export function markdownReference(label: string, href: string) {
  return `[${label.replace(/[\\\[\]]/g, "\\$&").replace(/\s+/g, " ")}](${href})`;
}

export function referencePosition(item: DocumentReference) {
  const range = item.occurrence || item.source_range;
  const start = range?.start_line ?? range?.line;
  const end = range?.end_line;
  return start ? `第 ${start}${end && end !== start ? `–${end}` : ""} 行` : "";
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}
