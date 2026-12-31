import { useMemo, useRef, useState } from "react";
import { RichMarkdown, type MarkdownReference } from "./RichMarkdown";
import { resolveCitations } from "./associationCitations";

export function AssociationMarkdown({ children, sections, groups, recovery, onReference }: {
  children: string;
  sections: MarkdownReference[];
  groups?: string[][];
  recovery?: boolean;
  onReference: (reference: MarkdownReference) => void;
}) {
  const sources = useMemo(() => resolveCitations(sections, groups), [sections, groups]);
  const references = useMemo(() => sources?.map(([first]) => first) ?? [], [sources]);
  const dialog = useRef<HTMLDialogElement>(null);
  const [selected, select] = useState<MarkdownReference>();
  const index = selected ? references.indexOf(selected) : -1;
  const choices = sources?.[index];
  return (
    <>
      {recovery && sources && <p role="status">已恢复原文引用，保留原稿，未重新生成或核实原稿结论。</p>}
      {!sources && <p role="status">引用与当前章节无法完整对应，请在原文列表中核对。</p>}
      <RichMarkdown
        associationDocument
        references={sections}
        citationReferences={references}
        onReference={reference => {
          const group = sources?.[references.indexOf(reference)];
          if (group?.length === 1) onReference(group[0]);
          else if (group?.length) select(reference);
        }}
      >
        {children}
      </RichMarkdown>
      {choices && (
        <dialog
          className="association-citation-dialog"
          aria-label={`引用 [${index + 1}] 的原文章节`}
          ref={node => {
            dialog.current = node;
            if (node && !node.open) node.showModal();
          }}
          onCancel={event => event.stopPropagation()}
          onClose={event => {
            event.stopPropagation();
            select(undefined);
          }}
          onKeyDown={event => { if (event.key === "Escape") event.stopPropagation(); }}
        >
          <header>
            <strong>引用 [{index + 1}] 对应 {choices.length} 个章节</strong>
            <button type="button" onClick={() => dialog.current?.close()}>关闭</button>
          </header>
          {choices.map(source => (
            <button key={source.revision_id} type="button" onClick={() => {
              dialog.current?.close();
              onReference(source);
            }}>
              {source.document_name} · {source.name}
            </button>
          ))}
        </dialog>
      )}
    </>
  );
}
