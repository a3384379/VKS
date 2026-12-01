import { useRef, useState } from "react";
import {
  ReferenceComparison,
  ReferenceMarkdownDiff,
} from "./ReferenceComparison";
import { ApiError, api } from "../../web/src/api";
import {
  ReferenceDialog,
  ReferenceExcerpt,
  useReferenceDocument,
} from "./ReferencePreview";
import {
  ReferenceTargetPicker,
  type ReferenceChoice,
} from "./ReferenceTargetPicker";
import {
  SectionIdentityEditor,
  type SectionIdentityPlan,
  type SectionIdentityMapping,
} from "./SectionIdentityEditor";
import {
  errorMessage,
  markdownReference,
  referenceQuery,
  referenceStatus,
  type DocumentReference,
  type LoadReferenceDocument,
  type ReferenceContext,
  type ReferenceDocument,
  type ReferenceDocumentDetail,
  type ReferenceLocation,
} from "./referenceModel";

export type ReferenceSaveResult = {
  entity_revision_id: string;
  document_id: string;
};
type RepairOperation =
  | "bind"
  | "unbind"
  | "exclude"
  | "restore"
  | "acknowledge_content";
type ReferencePatch = {
  op: RepairOperation;
  reference_id: string;
  expected_source_declaration_sha256: string;
  target?: ReferenceLocation;
  expect_target?: ReferenceLocation;
};
export type ReferenceUndo = Omit<
  ReferencePatch,
  "expected_source_declaration_sha256"
>;

function useSaveDocument(
  context: ReferenceContext,
  onSaved: (result: ReferenceSaveResult) => void,
) {
  const request = useRef<{ body: string; key: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  async function save(
    document: ReferenceDocumentDetail,
    markdown: string,
    changes?: {
      reference_patches?: ReferencePatch[];
      section_identity_map?: SectionIdentityMapping[];
    },
  ) {
    if (
      saving ||
      !("analysis_set_id" in context.scope) ||
      document.row_version == null ||
      document.partial
    )
      return;
    setSaving(true);
    setError("");
    setConflict(false);
    const body = JSON.stringify({
      ...context.scope,
      document_id: document.id,
      base_revision_id: document.revision_id,
      row_version: document.row_version,
      markdown,
      expected_selection_version: context.version,
      ...changes,
    });
    if (request.current?.body !== body)
      request.current = { body, key: crypto.randomUUID() };
    try {
      const saved = await api<ReferenceSaveResult>(
        `/api/v3/projects/${context.project}/interactive/tools/document/save`,
        {
          method: "POST",
          body,
          headers: { "Idempotency-Key": request.current.key },
        },
      );
      onSaved(saved);
    } catch (failure) {
      const changed =
        failure instanceof ApiError && [409, 412].includes(failure.status);
      setConflict(changed);
      setError(
        changed
          ? "文档或草稿已被更新，请查看最新内容后重新选择。当前输入已保留。"
          : errorMessage(failure),
      );
    } finally {
      setSaving(false);
    }
  }
  return { save, saving, error, conflict };
}

type SharedProps = {
  context: ReferenceContext;
  documents: ReferenceDocument[];
  packages: readonly { id: string; name: string }[];
  load: LoadReferenceDocument;
  onSaved: (result: ReferenceSaveResult, undo?: ReferenceUndo) => void;
  onClose: () => void;
  onRefresh: () => void;
};

function ConflictPreview({
  latest,
  before,
  load,
  onRefresh,
}: {
  latest?: string;
  before?: ReferenceDocumentDetail;
  load: LoadReferenceDocument;
  onRefresh: () => void;
}) {
  const changed = latest && latest !== before?.revision_id;
  const read = useReferenceDocument(changed ? latest : undefined, load);
  return (
    <section aria-label="保存冲突" className="reference-excerpt">
      <button type="button" onClick={onRefresh}>
        刷新工作区
      </button>
      {read?.error && <p role="alert">{read.error}</p>}
      {before?.content !== undefined &&
        read?.document?.content !== undefined && (
          <details open>
            <summary>查看源文档差异</summary>
            <ReferenceMarkdownDiff
              before={before.content}
              after={read.document.content}
              beforeLabel="编辑时的正文"
              afterLabel="最新正文"
            />
          </details>
        )}
    </section>
  );
}

export function DraftDocumentEditor({
  document,
  context,
  documents,
  packages,
  load,
  onSaved,
  onClose,
  onRefresh,
}: SharedProps & { document: ReferenceDocumentDetail }) {
  const [markdown, setMarkdown] = useState(document.content || "");
  const [choosing, setChoosing] = useState(false);
  const [value, setValue] = useState<ReferenceChoice>();
  const [mapping, setMapping] = useState(false);
  const [identity, setIdentity] = useState<SectionIdentityPlan>();
  const invalidMapping =
    mapping &&
    (!identity || identity.incomplete || identity.markdown !== markdown);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const selection = useRef([0, 0]);
  const { save, saving, error, conflict } = useSaveDocument(context, onSaved);
  const insert = () => {
    if (!value) return;
    const link = markdownReference(value.label, value.href);
    const [start, end] = selection.current;
    setMarkdown(`${markdown.slice(0, start)}${link}${markdown.slice(end)}`);
    setChoosing(false);
    setValue(undefined);
    requestAnimationFrame(() => {
      textarea.current?.focus();
      textarea.current?.setSelectionRange(
        start + link.length,
        start + link.length,
      );
    });
  };
  return (
    <ReferenceDialog
      title="编辑草稿文档"
      onClose={() => {
        if (!saving) onClose();
      }}
    >
      <p className="reference-scope">
        {context.label} · {document.name}
      </p>
      <button
        type="button"
        disabled={saving}
        onClick={() => {
          const field = textarea.current;
          selection.current = [
            field?.selectionStart ?? markdown.length,
            field?.selectionEnd ?? markdown.length,
          ];
          setChoosing((open) => !open);
        }}
      >
        {choosing ? "收起目标选择" : "插入引用"}
      </button>
      {choosing && (
        <>
          <ReferenceTargetPicker
            documents={documents}
            packages={packages}
            load={load}
            value={value}
            onChange={setValue}
          />
          <button type="button" disabled={!value || saving} onClick={insert}>
            插入选中的引用
          </button>
        </>
      )}
      <label className="reference-editor">
        Markdown 正文
        <textarea
          ref={textarea}
          rows={14}
          value={markdown}
          onChange={(e) => setMarkdown(e.target.value)}
          disabled={saving}
        />
      </label>
      <button
        type="button"
        aria-expanded={mapping}
        disabled={saving}
        onClick={() => {
          setMapping((open) => !open);
          if (mapping) setIdentity(undefined);
        }}
      >
        {mapping ? "清除章节映射" : "保留章节身份"}
      </button>
      {mapping && (
        <SectionIdentityEditor
          context={context}
          document={document}
          markdown={markdown}
          disabled={saving || conflict}
          onPlan={setIdentity}
        />
      )}
      {error && <p role="alert">{error}</p>}
      {conflict && (
        <ConflictPreview
          latest={
            documents.find((item) => item.id === document.id)?.revision_id
          }
          before={document}
          load={load}
          onRefresh={onRefresh}
        />
      )}
      <div className="reference-actions">
        <button
          className="primary"
          type="button"
          disabled={
            saving ||
            (markdown === document.content && !identity?.mappings.length) ||
            conflict ||
            invalidMapping
          }
          onClick={() =>
            void save(
              document,
              markdown,
              identity?.mappings.length
                ? { section_identity_map: identity.mappings }
                : undefined,
            )
          }
        >
          {saving ? "正在保存…" : error ? "重试保存" : "保存草稿"}
        </button>
      </div>
    </ReferenceDialog>
  );
}

export function RepairReference({
  context,
  item,
  documents,
  packages,
  load,
  onSaved,
  onClose,
  onRefresh,
}: SharedProps & { item: DocumentReference }) {
  const [value, setValue] = useState<ReferenceChoice>();
  const [retry, setRetry] = useState(0);
  const read = useReferenceDocument(
    item.source_document_revision_id,
    load,
    retry,
  );
  const undo = useRef<ReferenceUndo | undefined>(undefined);
  const { save, saving, error, conflict } = useSaveDocument(context, (result) =>
    onSaved(result, undo.current),
  );
  const declaration = item.source_declaration_sha256 ?? item.declaration_sha256;
  const source = read?.document;
  const canSave = !!(
    source &&
    source.content !== undefined &&
    !source.partial &&
    source.row_version != null &&
    declaration &&
    !saving &&
    !conflict
  );
  function apply(op: RepairOperation) {
    if (!canSave || !source || !declaration) return;
    const patch: ReferencePatch = {
      op,
      reference_id: item.reference_id,
      expected_source_declaration_sha256: declaration,
    };
    if (op === "bind" && value) {
      patch.target = {
        document_revision_id: value.document_revision_id,
        section_revision_id: value.section_revision_id ?? null,
      };
      if (value.content_sha256)
        patch.expect_target = {
          ...patch.target,
          content_sha256: value.content_sha256,
        };
    }
    undo.current =
      op === "exclude" || op === "restore"
        ? {
            op: op === "exclude" ? "restore" : "exclude",
            reference_id: item.reference_id,
          }
        : op === "bind" &&
            !item.binding_origin &&
            !item.basis_target_content_sha256 &&
            item.resolution_status !== "resolved"
          ? { op: "unbind", reference_id: item.reference_id }
          : op === "bind" &&
              item.binding_origin === "explicit" &&
              item.target_document_revision_id &&
              item.resolution_status === "resolved" &&
              item.content_status === "unchanged"
            ? {
                op: "bind",
                reference_id: item.reference_id,
                target: {
                  document_revision_id: item.target_document_revision_id,
                  section_revision_id: item.target_section_revision_id,
                },
              }
            : undefined;
    void save(source, source.content!, { reference_patches: [patch] });
  }
  return (
    <ReferenceDialog
      title="修复引用"
      onClose={() => {
        if (!saving) onClose();
      }}
    >
      <p className="reference-scope">{context.label}</p>
      <ReferenceExcerpt item={item} />
      {!read && <p role="status">正在读取源文档…</p>}
      {read?.error && (
        <p role="alert">
          {read.error}{" "}
          <button type="button" onClick={() => setRetry((n) => n + 1)}>
            重试读取
          </button>
        </p>
      )}
      {(source?.partial ||
        (source && source.row_version == null) ||
        !declaration) && (
        <p role="status">当前无法取得完整源文档和引用的保存基线。</p>
      )}
      {item.content_status === "changed" && (
        <p className="reference-warning">
          引用仍可定位，目标内容自上次记录后发生变化。
        </p>
      )}
      <ReferenceComparison context={context} item={item} />
      {!item.excluded && (
        <ReferenceTargetPicker
          documents={documents}
          packages={packages}
          candidates={item.candidates || undefined}
          load={load}
          value={value}
          onChange={setValue}
        />
      )}
      {error && <p role="alert">{error}</p>}
      {conflict && (
        <ConflictPreview
          latest={
            documents.find(
              (document) => document.id === item.source_document_id,
            )?.revision_id
          }
          before={source}
          load={load}
          onRefresh={onRefresh}
        />
      )}
      <div className="reference-actions">
        {item.content_status === "changed" && !item.excluded && (
          <button
            type="button"
            disabled={!canSave}
            onClick={() => apply("acknowledge_content")}
          >
            标记内容已查看
          </button>
        )}
        <button
          type="button"
          disabled={!canSave}
          onClick={() => apply(item.excluded ? "restore" : "exclude")}
        >
          {item.excluded ? "恢复此引用" : "排除此引用"}
        </button>
        {!item.excluded && (
          <button
            type="button"
            className="primary"
            disabled={!canSave || !value}
            onClick={() => apply("bind")}
          >
            {saving ? "正在保存…" : error ? "重试保存" : "保存修改"}
          </button>
        )}
      </div>
    </ReferenceDialog>
  );
}

export function UndoReference({
  context,
  result,
  undo,
  load,
  onSaved,
}: {
  context: ReferenceContext;
  result: ReferenceSaveResult;
  undo: ReferenceUndo;
  load: LoadReferenceDocument;
  onSaved: (result: ReferenceSaveResult) => void;
}) {
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState("");
  const { save, saving, error } = useSaveDocument(context, onSaved);
  async function revert() {
    setChecking(true);
    setCheckError("");
    try {
      const [source, page] = await Promise.all([
        load(result.entity_revision_id),
        referenceQuery(
          context,
          "check",
          {
            document_ids: [result.document_id],
            reference_id: undo.reference_id,
            resolution_status: Object.keys(referenceStatus),
            include_excluded: true,
          },
          new AbortController().signal,
        ),
      ]);
      const item = page.items.find(
        (item) =>
          item.reference_id === undo.reference_id &&
          item.source_document_revision_id === source.revision_id,
      );
      const declaration =
        item?.source_declaration_sha256 || item?.declaration_sha256;
      if (
        !declaration ||
        source.content === undefined ||
        source.partial ||
        source.row_version == null
      )
        throw new Error(
          "本次修改已不在当前草稿中，请在引用检查中选取最新修订。",
        );
      await save(source, source.content, {
        reference_patches: [
          { ...undo, expected_source_declaration_sha256: declaration },
        ],
      });
    } catch (failure) {
      setCheckError(errorMessage(failure));
    } finally {
      setChecking(false);
    }
  }
  return (
    <>
      <button
        type="button"
        disabled={checking || saving}
        onClick={() => void revert()}
      >
        {checking || saving ? "正在撤销…" : "撤销本次修改"}
      </button>
      {(checkError || error) && <span role="alert">{checkError || error}</span>}
    </>
  );
}
