import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import { MarkdownReadingContext, RichMarkdown } from "./RichMarkdown";
import "./source-excerpt.css";

type Scope = KnowledgeScope & { selection_version?: number };
export function EvidenceExcerpt({ text, title, source, scope }: {
  text: string;
  title?: string;
  source?: Target;
  scope: Scope;
}) {
  if (!text) return null;
  return <blockquote className="ke-excerpt">
    <MarkdownReadingContext.Provider value={{
      documents: [],
      analysisSetId: scope.analysis_set_id,
      releaseId: scope.release_id,
      selectionVersion: scope.selection_version,
    }}>
      <RichMarkdown
        preview
        documentId={source?.document_id}
        revisionId={source?.document_revision_id}
        omitInitialTitle={title}
      >{text}</RichMarkdown>
    </MarkdownReadingContext.Provider>
  </blockquote>;
}
