import { api, ApiError, mutation } from "../../web/src/api";
import {
  canSuggestReference, errorMessage, referenceQuery,
  type DocumentReference, type LoadReferenceDocument, type ReferenceContext,
  type ResolutionStatus,
} from "./referenceModel";

export type BatchProgress = {
  phase: string;
  total: number;
  processed: number;
  saved: number;
  unmatched: number;
  failed: number;
  details: string[];
  failedKeys: string[];
  error?: string;
};

export const initialProgress: BatchProgress = {
  phase: "正在读取所有分页", total: 0, processed: 0, saved: 0,
  unmatched: 0, failed: 0, details: [], failedKeys: [],
};

type SavedDocument = {
  entity_revision_id: string;
  selection_version: number;
  row_version: number;
};

export async function matchReferences(
  context: ReferenceContext,
  load: LoadReferenceDocument,
  filters: { document_ids?: string[]; resolution_status: ResolutionStatus[] },
  signal: AbortSignal,
  stopping: () => boolean,
  report: (progress: BatchProgress) => void,
  retry?: Set<string>,
) {
  const progress: BatchProgress = { ...initialProgress, details: [], failedKeys: [] };
  const update = () => report({ ...progress, details: [...progress.details], failedKeys: [...progress.failedKeys] });
  let version = context.version;
  try {
    // Freeze the full work list before saving anything can shift page boundaries.
    const groups = new Map<string, DocumentReference[]>();
    const seen = new Set<string>();
    let generation: string | null | undefined;
    let total: number | undefined;
    for (let page = 1; ; page++) {
      if (signal.aborted || stopping()) break;
      const data = await referenceQuery(context, "check", {
        ...filters, include_excluded: false, page, limit: 50,
      }, signal);
      const pagination = data.pagination;
      if (!pagination || pagination.page !== page ||
          !["ready", "partial"].includes(data.index_state) ||
          data.scope?.selection_version !== version ||
          (page > 1 && (data.generation !== generation || pagination.total_count !== total)))
        throw new Error("引用列表已变化，请刷新工作区后重新匹配。");
      generation = data.generation;
      total = pagination.total_count;
      for (const item of data.items) {
        const key = item.source_document_id + ":" + item.reference_id;
        if (seen.has(key)) throw new Error("引用分页重复，请重新检查。");
        seen.add(key);
        if ((retry && !retry.has(key)) || !canSuggestReference(item)) continue;
        const group = groups.get(item.source_document_revision_id) ?? [];
        group.push(item);
        groups.set(item.source_document_revision_id, group);
        progress.total++;
      }
      update();
      if (page >= pagination.total_pages) {
        if (seen.size !== total) throw new Error("引用列表读取不完整，请重新检查。");
        break;
      }
    }

    for (const [revision, items] of groups) {
      if (signal.aborted || stopping()) break;
      const source = await load(revision, signal);
      if (source.partial || source.row_version == null || source.revision_id !== revision ||
          source.id !== items[0].source_document_id)
        throw new Error("无法读取完整的源文档，请刷新工作区。");
      let base = revision;
      let rowVersion = source.row_version;
      // A reference-only save retains the original text, sections and unmodified declarations.
      for (let offset = 0; offset < items.length; offset += 100) {
        if (signal.aborted || stopping()) break;
        const patches = [];
        let fatal: unknown;
        for (const item of items.slice(offset, offset + 100)) {
          if (signal.aborted || stopping()) break;
          progress.phase = "AI 正在匹配";
          update();
          const label = [item.source_document_title, item.link_text || item.raw_href].join(" · ");
          try {
            const declaration = item.source_declaration_sha256 || item.declaration_sha256;
            if (!declaration) throw new Error("缺少引用声明摘要");
            const { suggestion } = await referenceQuery(context, "query", {
              document_id: source.id, revision_id: base, direction: "outgoing",
              reference_id: item.reference_id, suggest_for_selection_version: version,
            }, signal);
            if (!suggestion) throw new Error("没有收到 AI 匹配结果");
            const choice = suggestion.target;
            if (choice) {
              if (!choice.content_sha256) throw new Error("缺少目标正文摘要");
              const target = {
                document_revision_id: choice.document_revision_id,
                section_revision_id: choice.section_revision_id ?? null,
              };
              patches.push({
                op: "bind", reference_id: item.reference_id,
                expected_source_declaration_sha256: declaration, target,
                expect_target: { ...target, content_sha256: choice.content_sha256 },
              });
            } else {
              progress.unmatched++;
              progress.details.push(label + " · " + suggestion.reason);
            }
          } catch (error) {
            if (signal.aborted) return;
            progress.failed++;
            progress.failedKeys.push(item.source_document_id + ":" + item.reference_id);
            progress.details.push(label + " · " + errorMessage(error));
            if (error instanceof ApiError && [401, 409, 412].includes(error.status)) {
              progress.processed++;
              throw error;
            }
            if (!(error instanceof ApiError) || [429, 503].includes(error.status)) fatal = error;
          }
          progress.processed++;
          if (fatal) break;
        }
        if (signal.aborted) return;
        if (patches.length) {
          progress.phase = "正在保存匹配结果";
          update();
          const saved: SavedDocument = await api(
            `/api/v3/projects/${context.project}/interactive/tools/document/save`,
            { ...mutation("POST", {
              ...context.scope, document_id: source.id, base_revision_id: base,
              row_version: rowVersion, expected_selection_version: version,
              reference_patches: patches,
            }), signal },
          );
          if (!saved.entity_revision_id || !Number.isInteger(saved.row_version) ||
              saved.selection_version !== version + 1)
            throw new Error("未能确认保存后的草稿版本，已停止后续写入。");
          progress.saved += patches.length;
          version = saved.selection_version;
          base = saved.entity_revision_id;
          rowVersion = saved.row_version;
        }
        update();
        if (fatal) throw fatal;
      }
    }
    progress.phase = stopping() ? "已停止" : progress.total ? "AI 匹配完成" : "当前范围没有可匹配的引用";
  } catch (error) {
    progress.phase = "批量匹配已中断";
    progress.error = errorMessage(error);
  }
  if (!signal.aborted) update();
}
