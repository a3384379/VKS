const tableStart = /^\s*\|[^\r\n]*\r?\n\s*\|[\s:|-]+\|/;
const tableRow = /^ {0,3}\|[^\r\n]+\|[ \t]*$/;

export const isGraphTable = (text: string) => tableStart.test(text);

export function hasGraphMarkdown(text: string) {
  return mermaidStart.test(text.trim()) || tableRow.test(text) || /[\r\n]|^\s*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+|>\s)|<\/?[a-z][^>]*>|\*\*|__|`|\]\(/i.test(text);
}

export const isTableRow = (text: string) => tableRow.test(text);

// A step extracted from a Markdown code block can lose its outer fence.
const mermaidStart = /^(?:(?:graph|flowchart)\s+(?:TB|TD|BT|RL|LR)|sequenceDiagram|classDiagram|stateDiagram(?:-v2)?|erDiagram|journey|gantt|mindmap|gitGraph|timeline)(?:[ \t]*[;\r\n]|[ \t]+\S)/;

export function graphMarkdownSource(text: string) {
  const source = text.trim();
  if (!mermaidStart.test(source)) return text;
  const fence = "~".repeat(Math.max(3, ...Array.from(source.matchAll(/~+/g), m => m[0].length + 1)));
  return fence + "mermaid\n" + source + "\n" + fence;
}
