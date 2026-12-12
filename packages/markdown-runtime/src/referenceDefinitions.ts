import type { Definition, FootnoteDefinition, RootContent } from "mdast";
import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";
import remarkCjkFriendlyGfmStrikethrough from "remark-cjk-friendly-gfm-strikethrough/parseOnly";

// The worker and the renderer must recognize the same Markdown grammar.
export const referenceSyntax = [
  remarkGfm,
  remarkCjkFriendly,
  remarkCjkFriendlyGfmStrikethrough,
  remarkMath,
];
const parser = unified().use(remarkParse).use(referenceSyntax);

export function isDefinition(
  node: RootContent,
): node is Definition | FootnoteDefinition {
  return node.type === "definition" || node.type === "footnoteDefinition";
}

export type ReferenceDefinition = {
  key: string;
  source: string;
  signature: string;
};

export function extractDefinitions(source: string): ReferenceDefinition[] {
  const definitions: ReferenceDefinition[] = [];
  for (const node of parser.parse(source).children.filter(isDefinition)) {
    const start = node.position?.start.offset;
    const end = node.position?.end.offset;
    if (start === undefined || end === undefined) continue;
    definitions.push({
      key: node.type + ":" + node.identifier,
      source: source.slice(start, end),
      signature: JSON.stringify(node, (key, value) =>
        key === "position" ? undefined : value,
      ),
    });
  }
  return definitions;
}

// Resolve ambiguity separately within each document (image provenance) and
// across documents (answer text). Never mutate a cached definition.
export function mergeDefinitions(groups: Iterable<ReferenceDefinition[]>) {
  const definitions = new Map<string, ReferenceDefinition | null>();
  for (const group of groups) {
    for (const definition of group) {
      const old = definitions.get(definition.key);
      if (old === undefined) definitions.set(definition.key, definition);
      else if (old && old.signature !== definition.signature)
        definitions.set(definition.key, null);
    }
  }
  return [...definitions.values()]
    .flatMap((item) => (item ? [item.source] : []))
    .join("\n\n");
}
