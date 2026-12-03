import type { Element, RootContent, Root } from "hast";
import type { ReactNode } from "react";
import type { Point, Position } from "unist";

declare module "hast" {
  interface ElementData {
    embedCard?: string;
  }
}

export type EmbedCardPlacement = {
  start_offset: number;
  end_offset: number;
  id: string;
  content: ReactNode;
};

const wiki = /!?\[\[([^\[\]\r\n]{1,4096})\]\]/gu;
const wikiPrefix = (text: string) =>
  text.startsWith("!") ? "vks:embed/wiki/" : "vks:wiki/";
const literals = new Set(["a", "code", "pre", "script", "style", "math"]);
const blocks = new Set(["aside", "blockquote", "div", "li", "section", "td", "th"]);

function encodeWiki(value: string) {
  return encodeURIComponent(value).replace(/[!'()*]/g, (char) =>
    "%" + char.codePointAt(0)!.toString(16).toUpperCase(),
  );
}

function jsOffsets(source: string, requested: Iterable<number>) {
  const ordered = [...new Set(requested)].sort((a, b) => a - b);
  const result = new Map<number, number>();
  let index = 0, offset = 0;
  for (const point of ordered) {
    while (index < point && offset < source.length) {
      offset += source.codePointAt(offset)! > 0xffff ? 2 : 1;
      index++;
    }
    if (index === point) result.set(point, offset);
  }
  return result;
}

function card(id: string, position?: Position): Element {
  return { type: "element", tagName: "aside", properties: {}, children: [], data: { embedCard: id }, position };
}

function point(parent: Point, delta: number, source: string): Point {
  const lines = source.slice(parent.offset!, parent.offset! + delta).split(/\r\n?|\n/);
  return {
    line: parent.line + lines.length - 1,
    column: lines.length === 1 ? parent.column + delta : lines.at(-1)!.length + 1,
    offset: parent.offset! + delta,
  };
}

/** Decorate parser-owned positions after sanitization. Source HTML cannot forge card data. */
export function sourceOccurrencePlugin(source: string, cards: readonly EmbedCardPlacement[]) {
  return () => (root: Root) => {
    if (!cards.length && !source.includes("[[")) return;
    const offsets = jsOffsets(source, cards.flatMap((entry) => [entry.start_offset, entry.end_offset]));
    const byStart = new Map(
      cards.flatMap((entry) => {
        const start = offsets.get(entry.start_offset), end = offsets.get(entry.end_offset);
        return start !== undefined && end !== undefined ? [[start, { end, id: entry.id }] as const] : [];
      }),
    );
    const direct = (position?: Position) => {
      if (!position || position.start.offset === undefined) return undefined;
      const match = byStart.get(position.start.offset);
      return match?.end === position.end.offset ? match : undefined;
    };
    const visit = (parent: Element | Root): RootContent[] => {
      const canPlace = parent.type === "root" || parent.tagName === "p" || blocks.has(parent.tagName);
      const children = parent.children.flatMap((node): RootContent[] => {
        if (node.type === "element") {
          if (canPlace && node.tagName === "a" && direct(node.position))
            return [card(direct(node.position)!.id, node.position)];
          if (!literals.has(node.tagName)) return visit(node);
          return [node];
        }
        if (node.type !== "text" || !node.position || node.position.start.offset === undefined)
          return [node];
        const start = node.position.start;
        const raw = source.slice(start.offset, node.position.end.offset);
        if (raw !== node.value || !raw.includes("[[")) return [node];
        const pieces: RootContent[] = [];
        let last = 0;
        for (const match of raw.matchAll(wiki)) {
          if (!match[1].trim()) continue;
          const index = match.index;
          const end = index + match[0].length;
          const position = { start: point(start, index, source), end: point(start, end, source) };
          const placement = direct(position);
          if (index > last) pieces.push({ type: "text", value: raw.slice(last, index) });
          pieces.push(canPlace && placement ? card(placement.id, position) : {
            type: "element",
            tagName: "a",
            properties: { href: wikiPrefix(match[0]) + encodeWiki(match[1]) },
            position,
            children: [{ type: "text", value: match[1] }],
          });
          last = end;
        }
        if (last === 0) return [node];
        if (last < raw.length) pieces.push({ type: "text", value: raw.slice(last) });
        return pieces;
      });
      if (parent.type === "element" && parent.tagName === "p" &&
          children.some((node) => node.type === "element" && node.data?.embedCard)) {
        const siblings: RootContent[] = [];
        let paragraph: RootContent[] = [];
        const flush = () => {
          if (paragraph.some((node) => node.type !== "text" || node.value.trim()))
            siblings.push({ ...parent, children: paragraph } as Element);
          paragraph = [];
        };
        for (const node of children) {
          if (node.type === "element" && node.data?.embedCard) {
            flush();
            siblings.push(node);
          } else {
            paragraph.push(node);
          }
        }
        flush();
        return siblings;
      }
      parent.children = children as Element["children"];
      return [parent as Element];
    };
    visit(root);
  };
}
