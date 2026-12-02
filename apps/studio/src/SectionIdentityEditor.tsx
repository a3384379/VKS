import { useEffect, useRef, useState } from "react";
import { api, mutation } from "../../web/src/api";
import {
  errorMessage,
  type ReferenceContext,
  type ReferenceDocumentDetail,
} from "./referenceModel";

export type SectionIdentityMapping = {
  new_heading_ordinal: number;
  section_key: string;
  expected_section_revision_id: string;
  new_section_content_sha256: string;
};
export type SectionIdentityPlan = {
  markdown: string;
  mappings: SectionIdentityMapping[];
  incomplete: boolean;
};
type SectionIdentityPreview = {
  old_sections: { section_key: string; revision_id: string; title: string }[];
  new_sections: { ordinal: number; title: string; content_sha256: string }[];
};
type Selection = { id: string; old: string; next: string };

export function SectionIdentityEditor({
  context,
  document,
  markdown,
  disabled,
  onPlan,
}: {
  context: ReferenceContext;
  document: ReferenceDocumentDetail;
  markdown: string;
  disabled: boolean;
  onPlan: (plan: SectionIdentityPlan | undefined) => void;
}) {
  const controller = useRef<AbortController | undefined>(undefined);
  const [preview, setPreview] = useState<{
    markdown: string;
    data: SectionIdentityPreview;
  }>();
  const [choices, setChoices] = useState<Selection[]>([]);
  const [reparsing, setReparsing] = useState(false);
  const [error, setError] = useState("");
  const stale = !!preview && preview.markdown !== markdown;
  const selectedOld = new Map(
    choices
      .filter((choice) => choice.old)
      .map((choice) => [choice.old, choice.id]),
  );
  const selectedNew = new Map(
    choices
      .filter((choice) => choice.next)
      .map((choice) => [choice.next, choice.id]),
  );
  useEffect(() => () => controller.current?.abort(), []);

  async function parse() {
    if (!("analysis_set_id" in context.scope)) return;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    setReparsing(true);
    setError("");
    try {
      const data = await api<SectionIdentityPreview>(
        `/api/v4/projects/${context.project}/document-references/section-identity/preview`,
        {
          ...mutation("POST", {
            ...context.scope,
            document_id: document.id,
            base_revision_id: document.revision_id,
            expected_selection_version: context.version,
            markdown,
          }),
          signal: request.signal,
        },
      );
      if (request.signal.aborted) return;
      setPreview({ markdown, data });
      setChoices([]);
      onPlan(undefined);
    } catch (failure) {
      if (!request.signal.aborted) setError(errorMessage(failure));
    } finally {
      if (!request.signal.aborted) setReparsing(false);
    }
  }

  function update(nextChoices: Selection[]) {
    setChoices(nextChoices);
    if (!preview) return;
    const mappings = nextChoices.flatMap((choice) => {
      const previous = preview.data.old_sections.find(
        (item) => item.section_key === choice.old,
      );
      const next = preview.data.new_sections.find(
        (item) => String(item.ordinal) === choice.next,
      );
      return previous && next
        ? [
            {
              new_heading_ordinal: next.ordinal,
              section_key: previous.section_key,
              expected_section_revision_id: previous.revision_id,
              new_section_content_sha256: next.content_sha256,
            },
          ]
        : [];
    });
    onPlan(
      nextChoices.length
        ? {
            markdown: preview.markdown,
            mappings,
            incomplete: mappings.length !== nextChoices.length,
          }
        : undefined,
    );
  }

  return (
    <section className="section-identity-editor" aria-label="章节身份映射">
      <p>同时改写章节标题和正文时，选择新版中延续原章节的准确位置。</p>
      <button
        type="button"
        disabled={disabled || reparsing}
        onClick={() => void parse()}
      >
        {reparsing
          ? "正在解析章节…"
          : preview
            ? "重新解析章节"
            : "解析本次编辑的章节"}
      </button>
      {error && <p role="alert">{error}</p>}
      {stale && (
        <p className="reference-warning" role="status">
          正文已编辑，请重新解析后核对映射。
        </p>
      )}
      {choices.some((choice) => !choice.old || !choice.next) && (
        <p role="status">为每条映射选择原章节和新版章节。</p>
      )}
      {preview && (
        <>
          {choices.map((choice, index) => (
            <div className="section-identity-row" key={choice.id}>
              <label>
                原章节
                <select
                  aria-label={`原章节 ${index + 1}`}
                  value={choice.old}
                  disabled={disabled || reparsing || stale}
                  onChange={(e) =>
                    update(
                      choices.map((item) =>
                        item.id === choice.id
                          ? { ...item, old: e.target.value }
                          : item,
                      ),
                    )
                  }
                >
                  <option value="">选择原章节</option>
                  {preview.data.old_sections.map((item, index) => (
                    <option
                      key={item.section_key}
                      value={item.section_key}
                      disabled={
                        selectedOld.has(item.section_key) &&
                        selectedOld.get(item.section_key) !== choice.id
                      }
                    >
                      {index + 1} · {item.title}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                新版章节
                <select
                  aria-label={`新版章节 ${index + 1}`}
                  value={choice.next}
                  disabled={disabled || reparsing || stale}
                  onChange={(e) =>
                    update(
                      choices.map((item) =>
                        item.id === choice.id
                          ? { ...item, next: e.target.value }
                          : item,
                      ),
                    )
                  }
                >
                  <option value="">选择新版章节</option>
                  {preview.data.new_sections.map((item) => (
                    <option
                      key={item.ordinal}
                      value={item.ordinal}
                      disabled={
                        selectedNew.has(String(item.ordinal)) &&
                        selectedNew.get(String(item.ordinal)) !== choice.id
                      }
                    >
                      {item.ordinal + 1} · {item.title}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                aria-label={`移除映射 ${index + 1}`}
                disabled={disabled || reparsing}
                onClick={() =>
                  update(choices.filter((item) => item.id !== choice.id))
                }
              >
                移除
              </button>
            </div>
          ))}
          <button
            type="button"
            disabled={
              disabled ||
              reparsing ||
              stale ||
              choices.length >=
                Math.min(
                  preview.data.old_sections.length,
                  preview.data.new_sections.length,
                )
            }
            onClick={() =>
              update([
                ...choices,
                { id: crypto.randomUUID(), old: "", next: "" },
              ])
            }
          >
            添加章节映射
          </button>
        </>
      )}
    </section>
  );
}
