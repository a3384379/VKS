import type { MarkdownReference } from "./RichMarkdown";

// The stored numbers belong to the original text. Never compact a missing
// group or use the flattened section order to recover a missing revision.
export function resolveCitations(sections: MarkdownReference[], groups?: string[][]) {
  if (groups === undefined) return sections.map(section => [section]);
  const byId = new Map(sections.map(section => [section.revision_id, section]));
  if (!Array.isArray(groups) || !groups.length || byId.size !== sections.length) return null;
  const result: MarkdownReference[][] = [];
  for (const ids of groups) {
    if (!Array.isArray(ids) || !ids.length) return null;
    const sources: MarkdownReference[] = [];
    for (const id of ids) {
      const source = byId.get(id);
      if (!source || !id) return null;
      byId.delete(id);
      sources.push(source);
    }
    result.push(sources);
  }
  return result;
}

// The save contract numbers the first member of every group first. Extra
// inspection evidence is managed independently and must not become body text.
export function editableCitations(sections: MarkdownReference[], groups?: string[][]) {
  if (groups === undefined) return sections;
  const resolved = resolveCitations(sections, groups);
  if (!resolved) return null;
  return [...resolved.map(group => group[0]), ...resolved.flatMap(group => group.slice(1))];
}

export function citationLabel(groups: string[][] | undefined, id?: string) {
  if (!Array.isArray(groups) || !id) return "";
  return groups.map((group, index) => Array.isArray(group) && group.includes(id) ? `[${index + 1}] ` : "").join("");
}
