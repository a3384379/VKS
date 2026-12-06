import { createContext } from "react";
import type { ReadingContext } from "./RichMarkdown";

export function findMarkdownAnchor(root: HTMLElement | null, fragment: string) {
  if (!root) return undefined;
  return [fragment, "user-content-" + fragment, "vks-source-" + fragment]
    .map((id) => root.querySelector<HTMLElement>("#" + CSS.escape(id)))
    .find((node) => node !== null);
}

export const MarkdownReadingContext = createContext<ReadingContext>({ documents: [] });
