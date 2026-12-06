import { useEffect, useRef, useState } from "react";
import type { ResolvedEmbed } from "./DocumentEmbed";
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
  canSuggestReference,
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
type EmbedChoiceMode = "link" | "follow_scope" | "pinned";
type EmbedTarget = {
  document_key: string;
  section_key?: string;
  release_id?: string;
  document_revision_id?: string;
  section_revision_id?: string;
};
type EmbedEditPatch = {
  op: "set" | "remove";
  embed_id: string;
  reference_id?: string;
  mode?: "follow_scope" | "pinned";
  target?: EmbedTarget;
  source_range?: { start_offset: number; end_offset: number };
};
type EmbedRelease = { id: string; release_no: string };

function embedTarget(choice: ReferenceChoice, release?: string): EmbedTarget {
  const [documentKey, sectionKey] = choice.href.replace(/^vks:document\//, "").split("#", 2);
  return {
    document_key: decodeURIComponent(documentKey),
    ...(sectionKey ? { section_key: decodeURIComponent(sectionKey) } : {}),
    ...(release ? {
      release_id: release,
      document_revision_id: choice.document_revision_id,
      ...(choice.section_revision_id ? { section_revision_id: choice.section_revision_id } : {}),
    } : {}),
  };
}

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
  const [conflict, setConflict] = useState<{ markdown: string }>();
  async function save(
    document: ReferenceDocumentDetail,
    markdown: string,
    changes?: {
      reference_patches?: ReferencePatch[];
      section_identity_map?: SectionIdentityMapping[];
      embed_patches?: EmbedEditPatch[];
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
    setConflict(undefined);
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
      setConflict(changed ? { markdown } : undefined);
      setError(
        changed
          ? "文档或草稿已被更新，请查看最新内容后重新选择。当前输入已保留。"
          : errorMessage(failure),
      );
    } finally {
      setSaving(false);
    }
  }
  return {
    save,
    saving,
    error,
    conflict,
    clearConflict: () => {
      setConflict(undefined);
      setError("");
    },
  };
}

type DraftBaseline = {
  context: ReferenceContext;
  document: ReferenceDocumentDetail;
};
type SharedProps = {
  context: ReferenceContext;
  documents: ReferenceDocument[];
  packages: readonly { id: string; name: string }[];
  load: LoadReferenceDocument;
  onSaved: (result: ReferenceSaveResult, undo?: ReferenceUndo) => void;
  onClose: () => void;
  onRefresh: (
    documentId: string,
    signal: AbortSignal,
  ) => Promise<DraftBaseline>;
};

function ConflictPreview({
  before,
  item,
  mergeEdited,
  onRefresh,
  onRebase,
}: {
  before: ReferenceDocumentDetail;
  item?: DocumentReference;
  mergeEdited?: boolean;
  onRefresh: SharedProps["onRefresh"];
  onRebase: (latest: DraftBaseline, current?: DocumentReference) => void;
}) {
  const [latest, setLatest] = useState<
    DraftBaseline & { reference?: DocumentReference }
  >();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  async function refresh() {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setLatest(undefined);
    setError("");
    try {
      const fresh = await onRefresh(before.id, controller.signal);
      let reference: DocumentReference | undefined;
      if (item) {
        const page = await referenceQuery(
          fresh.context,
          "check",
          {
            document_ids: [before.id],
            reference_id: item.reference_id,
            resolution_status: Object.keys(referenceStatus),
            include_excluded: true,
          },
          controller.signal,
        );
        if (page.scope?.selection_version !== fresh.context.version)
          throw new Error("读取期间草稿再次更新，请刷新工作区。");
        reference = page.items.find(
          (row) =>
            row.reference_id === item.reference_id &&
            row.source_document_revision_id === fresh.document.revision_id &&
            row.source_document_id === before.id,
        );
        if (
          !reference ||
          !(reference.source_declaration_sha256 || reference.declaration_sha256)
        )
          throw new Error(
            "最新草稿中找不到同一处引用。请在引用检查中重新选择。",
          );
      }
      if (!controller.signal.aborted) setLatest({ ...fresh, reference });
    } catch (failure) {
      if (!controller.signal.aborted) setError(errorMessage(failure));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }
  const bodyChanged = latest && latest.document.content !== before.content;
  return (
    <section aria-label="保存冲突" className="reference-excerpt">
      <button type="button" disabled={loading} onClick={() => void refresh()}>
        {loading ? "正在刷新…" : "刷新工作区"}
      </button>
      {error && <p role="alert">{error}</p>}
      {latest && (
        <>
          {bodyChanged ? (
            <details open>
              <summary>查看源文档差异</summary>
              <ReferenceMarkdownDiff
                before={before.content || ""}
                after={latest.document.content || ""}
                beforeLabel="编辑时的正文"
                afterLabel="最新正文"
              />
            </details>
          ) : (
            <p role="status">源文档正文与编辑时一致。</p>
          )}
          {latest.reference && (
            <>
              <p>
                最新引用 ·{" "}
                {latest.reference.excluded
                  ? "已排除"
                  : referenceStatus[latest.reference.resolution_status]}
                {latest.reference.target_document_title &&
                  ` · ${[latest.reference.target_document_title, latest.reference.target_section_title].filter(Boolean).join(" / ")}`}
              </p>
              <ReferenceExcerpt item={latest.reference} />
            </>
          )}
          {bodyChanged && !item && (
            <p>
              请在上方 Markdown 正文中合并两个窗口的修改，再确认使用最新版本。
            </p>
          )}
          <button
            type="button"
            disabled={!!bodyChanged && mergeEdited === false}
            onClick={() => onRebase(latest, latest.reference)}
          >
            {bodyChanged && !item
              ? "确认合并并使用最新版本"
              : "确认使用最新版本"}
          </button>
        </>
      )}
    </section>
  );
}

export function DraftDocumentEditor({
  document: initialDocument,
  context: initialContext,
  documents,
  packages,
  load,
  onSaved,
  onClose,
  onRefresh,
  embed,
}: SharedProps & { document: ReferenceDocumentDetail; embed?: ResolvedEmbed }) {
  const [{ document, context }, setBaseline] = useState({
    document: initialDocument,
    context: initialContext,
  });
  const [markdown, setMarkdown] = useState(document.content || "");
  const [choosing, setChoosing] = useState(!!embed);
  const [presentation, setPresentation] = useState<EmbedChoiceMode>(embed?.mode || "link");
  const [releaseId, setReleaseId] = useState(embed?.target?.source_scope.release_id || "");
  const [releases, setReleases] = useState<EmbedRelease[]>();
  const [pinCatalog, setPinCatalog] = useState<{
    id: string;
    documents: ReferenceDocument[];
    packages: { id: string; name: string }[];
  }>();
  const [pickerError, setPickerError] = useState("");
  const [embedEdits, setEmbedEdits] = useState<{ patch: EmbedEditPatch; link?: string }[]>([]);
  const [value, setValue] = useState<ReferenceChoice>();
  const [mapping, setMapping] = useState(false);
  const [identity, setIdentity] = useState<SectionIdentityPlan>();
  const invalidMapping =
    mapping &&
    (!identity || identity.incomplete || identity.markdown !== markdown);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const selection = useRef([0, 0]);
  const { save, saving, error, conflict, clearConflict } = useSaveDocument(
    context,
    onSaved,
  );
  useEffect(() => {
    if (!choosing || presentation !== "pinned") return;
    const controller = new AbortController();
    void api<EmbedRelease[]>(`/api/v1/projects/${context.project}/releases`, { signal: controller.signal })
      .then((versions) => { if (!controller.signal.aborted) setReleases(versions); })
      .catch((failure) => { if (!controller.signal.aborted) setPickerError(errorMessage(failure)); });
    return () => controller.abort();
  }, [choosing, presentation, context.project]);
  const loadPinned: LoadReferenceDocument = (revision, signal) =>
    api<ReferenceDocumentDetail>(
      `/api/v3/projects/${context.project}/interactive/documents/${revision}?release_id=${releaseId}&native=false`,
      { signal },
    );
  useEffect(() => {
    if (!choosing || presentation !== "pinned" || !releaseId) return;
    const controller = new AbortController();
    void api<Omit<NonNullable<typeof pinCatalog>, "id">>(
      `/api/v3/projects/${context.project}/interactive/catalog?release_id=${releaseId}&separate_graph_material=true`,
      { signal: controller.signal },
    ).then(
      (catalog) => { if (!controller.signal.aborted) setPinCatalog({ ...catalog, id: releaseId }); },
      (failure) => { if (!controller.signal.aborted) setPickerError(errorMessage(failure)); },
    );
    return () => controller.abort();
  }, [choosing, presentation, releaseId, context.project]);
  const pinned = presentation === "pinned";
  const pinSource = pinCatalog?.id === releaseId ? pinCatalog : undefined;
  const insert = () => {
    if (!value || (pinned && !releaseId)) return;
    let link = markdownReference(value.label, value.href);
    if (presentation !== "link") {
      const id = embed?.embed_id || `embed-${crypto.randomUUID()}`;
      const patch: EmbedEditPatch = {
        op: "set", embed_id: id, mode: presentation,
        target: embedTarget(value, pinned ? releaseId : undefined),
      };
      if (embed) {
        patch.reference_id = embed.reference_id;
        setEmbedEdits([{ patch }]);
        setChoosing(false);
        setValue(undefined);
        return;
      }
      link = markdownReference(value.label, value.href.replace("vks:document/", "vks:embed/document/"));
      link = link.slice(0, -1) + ` "vks:${id}")`;
      setEmbedEdits((edits) => [...edits, { patch, link }]);
    }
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
  const staged = embedEdits.flatMap(({ patch, link }) => {
    if (!link) return [patch];
    const start = markdown.indexOf(link);
    if (start < 0 || markdown.indexOf(link, start + link.length) >= 0) return [];
    const offset = Array.from(markdown.slice(0, start)).length;
    return [{ ...patch, source_range: { start_offset: offset, end_offset: offset + Array.from(link).length } }];
  });
  const unboundPin = embedEdits.some(({ patch, link }) => patch.mode === "pinned" && link &&
    !staged.some((entry) => entry.embed_id === patch.embed_id));
  return (
    <ReferenceDialog
      title={embed ? "编辑内容嵌入" : "编辑草稿文档"}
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
        {choosing ? "收起目标选择" : embed ? "选择嵌入目标" : "插入引用"}
      </button>
      {choosing && (
        <>
          <label className="reference-editor">
            呈现方式
            <select value={presentation} onChange={(event) => {
              setPresentation(event.target.value as EmbedChoiceMode);
              setValue(undefined);
              setPickerError("");
            }}>
              {!embed && <option value="link">普通引用</option>}
              <option value="follow_scope">嵌入 · 跟随当前范围</option>
              <option value="pinned">嵌入 · 固定保存版</option>
            </select>
          </label>
          {pinned && <label className="reference-editor">
            来源保存版
            <select value={releaseId} onChange={(event) => {
              setReleaseId(event.target.value);
              setValue(undefined);
              setPickerError("");
            }}>
              <option value="">选择保存版</option>
              {(releases || []).map((version) => <option key={version.id} value={version.id}>{version.release_no}</option>)}
            </select>
          </label>}
          {pinned && releaseId && !pinSource && !pickerError && <p role="status">正在读取来源保存版…</p>}
          {pickerError && <p role="alert">{pickerError}</p>}
          {(!pinned || pinSource) && <ReferenceTargetPicker
            key={pinned ? releaseId : "draft"}
            documents={pinned ? pinSource!.documents : documents}
            packages={pinned ? pinSource!.packages : packages}
            load={pinned ? loadPinned : load}
            value={value}
            onChange={setValue}
          />}
          <button type="button" disabled={!value || saving} onClick={insert}>
            {embed ? "使用选中的目标" : presentation === "link" ? "插入选中的引用" : "插入选中的嵌入"}
          </button>
        </>
      )}
      {embed && <button type="button" disabled={saving} onClick={() => {
        setEmbedEdits([{ patch: { op: "remove", embed_id: embed.embed_id, reference_id: embed.reference_id } }]);
        setChoosing(false);
      }}>移除嵌入</button>}
      {unboundPin && <p role="alert">固定嵌入的链接位置已修改或重复，请恢复该链接后再保存。</p>}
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
          key={document.revision_id + ":" + context.version}
          context={context}
          document={document}
          markdown={markdown}
          disabled={saving || !!conflict}
          onPlan={setIdentity}
        />
      )}
      {error && <p role="alert">{error}</p>}
      {conflict && (
        <ConflictPreview
          before={document}
          onRefresh={onRefresh}
          mergeEdited={markdown !== conflict.markdown}
          onRebase={(latest) => {
            setBaseline(latest);
            setIdentity(undefined);
            clearConflict();
          }}
        />
      )}
      <div className="reference-actions">
        <button
          className="primary"
          type="button"
          disabled={
            saving ||
            (markdown === document.content && !identity?.mappings.length && !staged.length) ||
            !!conflict ||
            invalidMapping ||
            unboundPin ||
            (!!embed && !staged.length)
          }
          onClick={() =>
            void save(
              document,
              markdown,
              {
                ...(identity?.mappings.length ? { section_identity_map: identity.mappings } : {}),
                ...(staged.length ? { embed_patches: staged } : {}),
              },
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
  context: initialContext,
  item: initialItem,
  autoSuggest = false,
  documents,
  packages,
  load,
  onSaved,
  onClose,
  onRefresh,
}: SharedProps & { item: DocumentReference; autoSuggest?: boolean }) {
  const [baseline, setBaseline] = useState<{
    context: ReferenceContext;
    item: DocumentReference;
    document?: ReferenceDocumentDetail;
  }>({ context: initialContext, item: initialItem });
  const { context, item } = baseline;
  const [pickerVersion, setPickerVersion] = useState(0);
  const [notice, setNotice] = useState("");
  const [value, setValue] = useState<ReferenceChoice>();
  const [retry, setRetry] = useState(0);
  const read = useReferenceDocument(
    baseline.document ? undefined : item.source_document_revision_id,
    load,
    retry,
  );
  const undo = useRef<ReferenceUndo | undefined>(undefined);
  const { save, saving, error, conflict, clearConflict } = useSaveDocument(
    context,
    (result) => onSaved(result, undo.current),
  );
  const declaration = item.source_declaration_sha256 ?? item.declaration_sha256;
  const source = baseline.document || read?.document;
  const [suggestionAttempt, setSuggestionAttempt] = useState(autoSuggest ? 1 : 0);
  const [suggestionResult, setSuggestionResult] = useState<{ attempt: number; reason: string; error?: boolean }>();
  const eligibleForAI = canSuggestReference(item) && context.version != null && "analysis_set_id" in context.scope;
  const suggesting = eligibleForAI && suggestionAttempt > 0 && suggestionResult?.attempt !== suggestionAttempt;
  useEffect(() => {
    if (!eligibleForAI || !suggestionAttempt) return;
    const controller = new AbortController();
    // A disposed dialog must cancel its pending request, including in Strict Mode.
    const timer = window.setTimeout(() => {
      void referenceQuery(context, "query", {
        document_id: item.source_document_id,
        revision_id: item.source_document_revision_id,
        direction: "outgoing",
        reference_id: item.reference_id,
        suggest_for_selection_version: context.version,
      }, controller.signal).then(
        (data) => {
          if (controller.signal.aborted) return;
          const suggestion = data.suggestion;
          setValue(suggestion?.target ?? undefined);
          setPickerVersion((version) => version + 1);
          setSuggestionResult({ attempt: suggestionAttempt, reason: suggestion?.reason || "没有找到可用的候选目标。" });
        },
        (failure) => {
          if (!controller.signal.aborted) {
            setSuggestionResult({ attempt: suggestionAttempt, reason: errorMessage(failure), error: true });
          }
        },
      );
    }, 0);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [eligibleForAI, suggestionAttempt, context, item]);

  const canSave = !!(
    source &&
    source.content !== undefined &&
    !source.partial &&
    source.row_version != null &&
    declaration &&
    !saving &&
    !suggesting &&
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
      {!source && !read && <p role="status">正在读取源文档…</p>}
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
      {eligibleForAI && (
        <div className="reference-suggestion">
          <button
            type="button"
            disabled={suggesting || saving || !!conflict}
            onClick={() => setSuggestionAttempt((attempt) => attempt + 1)}
          >
            {suggesting ? "AI 正在匹配…" : suggestionResult ? "重新 AI 匹配" : "AI 匹配目标"}
          </button>
          {suggesting && <span role="status">正在查找候选文档和章节…</span>}
          {!suggesting && suggestionResult?.reason && (
            <p role={suggestionResult.error ? "alert" : "status"}>{suggestionResult.reason}</p>
          )}
        </div>
      )}

      {!item.excluded && (
        <ReferenceTargetPicker
          documents={documents}
          packages={packages}
          key={pickerVersion}
          candidates={item.candidates || undefined}
          load={load}
          value={value}
          onChange={(choice) => {
            if (suggesting) setSuggestionAttempt(0);
            setValue(choice);
          }}
        />
      )}
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      {conflict && source && (
        <ConflictPreview
          before={source}
          item={item}
          onRefresh={onRefresh}
          onRebase={(latest, current) => {
            if (!current) return;
            const changed =
              (current.source_declaration_sha256 ||
                current.declaration_sha256) !== declaration ||
              current.target_document_revision_id !==
                item.target_document_revision_id ||
              current.target_section_revision_id !==
                item.target_section_revision_id;
            const targetStale =
              value &&
              !documents.some(
                (doc) => doc.revision_id === value.document_revision_id,
              );
            if (changed || targetStale) {
              setValue(undefined);
              setPickerVersion((version) => version + 1);
              setNotice(
                "引用声明或目标已有变化。请核对最新引用，重新选择要绑定的目标。",
              );
            }
            setSuggestionAttempt(0);
            setSuggestionResult(undefined);
            setBaseline({ ...latest, item: current });
            clearConflict();
          }}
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
