import type { GraphEvidence } from "./businessGraph";
import type { Route } from "./studioNavigation";

export function GapEvidenceList({ evidence, release, analysis, onSource, title = "依据章节" }: {
  evidence: GraphEvidence[];
  release?: string | null;
  analysis?: string | null;
  onSource: (route: Partial<Route>) => void;
  title?: string;
}) {
  if (!evidence.length) return null;
  const chapters = new Map<string, GraphEvidence[]>();
  for (const source of evidence) {
    const id = JSON.stringify([source.document_revision_id, source.section_revision_id]);
    const group = chapters.get(id);
    if (group) group.push(source);
    else chapters.set(id, [source]);
  }
  return <details className="graph-gap-overview-evidence">
    <summary>{title} <span>{chapters.size} 个章节 · {evidence.length} 条证据</span></summary>
    <ul>{Array.from(chapters, ([id, rows]) => {
      const source = rows[0];
      const label = source.document_label + " · " + source.label;
      return <li key={id}>
        {release || analysis ? <button type="button" onClick={() => onSource({
          view: "documents", analysis: analysis || "", release: release || "",
          doc: source.document_revision_id, section: source.section_revision_id, reader: "standard",
        })}>{label}</button> : label}
        {rows.map((row) => <p key={row.key}><code>{row.key}</code> · {row.claim}</p>)}
      </li>;
    })}</ul>
  </details>;
}
