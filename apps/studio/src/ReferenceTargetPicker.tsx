import { useMemo, useState } from "react";
import { ReferenceBody, useReferenceDocument } from "./ReferencePreview";
import {
  chapterPaths,
  displayPath,
  type LoadReferenceDocument,
  type ReferenceDocument,
  type ReferenceLocation,
} from "./referenceModel";

export type ReferenceChoice = ReferenceLocation & {
  href: string;
  label: string;
};

export function ReferenceTargetPicker({
  documents,
  packages,
  candidates = [],
  value,
  onChange,
  load,
}: {
  documents: ReferenceDocument[];
  packages: readonly { id: string; name: string }[];
  candidates?: ReferenceLocation[];
  value?: ReferenceChoice;
  onChange: (location: ReferenceChoice | undefined) => void;
  load: LoadReferenceDocument;
}) {
  const [query, setQuery] = useState("");
  const [pack, setPack] = useState("");
  const [picked, setPicked] = useState<ReferenceLocation | undefined>(value);
  const [retry, setRetry] = useState(0);
  const read = useReferenceDocument(picked?.document_revision_id, load, retry);
  const selected = read?.document;
  const headings = useMemo(
    () => chapterPaths(selected?.sections || []),
    [selected],
  );
  const visible = documents.filter(
    (document) =>
      (!pack || document.package_id === pack) &&
      `${document.name} ${document.path || ""}`
        .toLocaleLowerCase()
        .includes(query.trim().toLocaleLowerCase()),
  );
  const packIds = new Set(documents.map((document) => document.package_id));
  const source = (revision: string) => {
    const document = documents.find((item) => item.revision_id === revision);
    return (
      packages.find((item) => item.id === document?.package_id)?.name ||
      document?.path
    );
  };
  const choose = (location: ReferenceLocation) => {
    setPicked(location);
    onChange(undefined);
  };
  const selectTarget = () => {
    if (!selected || !picked) return;
    const chapter = selected.sections.find(
      (item) => item.revision_id === picked.section_revision_id,
    );
    const href = picked.section_revision_id
      ? chapter?.reference_href
      : selected.reference_href;
    if (!href) return;
    onChange({ ...picked, href, label: chapter?.name || selected.name });
  };
  const exactAvailable =
    selected &&
    (picked?.section_revision_id
      ? selected.sections.some(
          (chapter) =>
            chapter.revision_id === picked.section_revision_id &&
            !!chapter.reference_href,
        )
      : !!selected.reference_href);
  return (
    <section className="reference-picker" aria-label="选择目标">
      <div className="reference-picker-options">
        {!!candidates.length && (
          <section aria-label="可见候选">
            <h3>可见候选</h3>
            <ul className="reference-choice-list">
              {candidates.map((item) => (
                <li
                  key={`${item.document_revision_id}:${item.section_revision_id || ""}`}
                >
                  <button type="button" onClick={() => choose(item)}>
                    <strong>{item.document_title || "查看候选"}</strong>
                    <small>
                      {[source(item.document_revision_id), displayPath(item)]
                        .filter(Boolean)
                        .join(" · ")}
                    </small>
                  </button>
                </li>
              ))}
            </ul>
          </section>
        )}
        <label>
          查找目标文档
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="输入文档标题或路径"
          />
        </label>
        {packIds.size > 1 && (
          <label>
            资料包
            <select
              aria-label="资料包"
              value={pack}
              onChange={(e) => setPack(e.target.value)}
            >
              <option value="">全部资料包</option>
              {packages
                .filter((item) => packIds.has(item.id))
                .map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
            </select>
          </label>
        )}
        <ul className="reference-choice-list" aria-label="目标文档">
          {visible.slice(0, 30).map((document) => (
            <li key={document.revision_id}>
              <button
                type="button"
                aria-pressed={
                  picked?.document_revision_id === document.revision_id
                }
                onClick={() =>
                  choose({
                    document_revision_id: document.revision_id,
                    document_title: document.name,
                  })
                }
              >
                <strong>{document.name}</strong>
                <small>
                  {[
                    ...new Set(
                      [source(document.revision_id), document.path].filter(
                        Boolean,
                      ),
                    ),
                  ].join(" · ")}
                </small>
              </button>
            </li>
          ))}
        </ul>
        {!visible.length && <p>没有匹配的可读文档。</p>}
        {visible.length > 30 && (
          <p className="reference-muted">继续输入标题或路径以缩小结果。</p>
        )}
      </div>
      <div className="reference-picker-preview">
        {picked && !read && <p role="status">正在读取候选原文…</p>}
        {read?.error && (
          <p role="alert">
            {read.error}{" "}
            <button type="button" onClick={() => setRetry((n) => n + 1)}>
              重试读取
            </button>
          </p>
        )}
        {selected && picked && (
          <>
            <label>
              目标章节
              <select
                aria-label="目标章节"
                value={picked.section_revision_id || ""}
                onChange={(e) =>
                  choose({
                    document_revision_id: selected.revision_id,
                    section_revision_id: e.target.value || null,
                    document_title: selected.name,
                  })
                }
              >
                <option value="">整篇文档</option>
                {selected.sections.map((chapter) => (
                  <option key={chapter.revision_id} value={chapter.revision_id}>
                    {headings.get(chapter.revision_id)}
                    {chapter.start_line ? ` · 第 ${chapter.start_line} 行` : ""}
                  </option>
                ))}
              </select>
            </label>
            <ReferenceBody document={selected} location={picked} />
            <button
              type="button"
              disabled={!exactAvailable || !!value}
              onClick={selectTarget}
            >
              {value ? `已选择 · ${value.label}` : "使用此目标"}
            </button>
          </>
        )}
      </div>
    </section>
  );
}
