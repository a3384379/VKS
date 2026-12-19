import type { CSSProperties, ReactNode } from "react";
import { documentOutline } from "../../../packages/markdown-runtime/src/document-reading";
import type { MarkdownSection } from "./RichMarkdown";
import "../../../packages/markdown-runtime/src/document-navigation.css";

export function DocumentArticleTitle({ title, children, anchor, selected }: {
  title: string;
  children?: ReactNode;
  anchor?: string;
  selected?: boolean;
}) {
  return <div id={anchor ? "section-" + anchor : undefined} data-chapter={anchor}
    className={`document-title chapter-heading${selected ? " chapter-selected" : ""}`}>
    <h1>{title}</h1>
    {children}
  </div>;
}

export function DocumentArticleOutline({
  title, sections, onOpen,
}: {
  title: string;
  sections: MarkdownSection[];
  onOpen: (revision: string) => void;
}) {
  const { entries, expanded } = documentOutline(title, sections);
  if (!entries.length) return null;
  return <details className="article-toc" open={expanded}>
    <summary><b>本篇目录</b><span>{entries.length} 个章节</span></summary>
    <nav aria-label="本篇目录">
      {entries.map((entry) => <a
        key={entry.id}
        href={`#section-${entry.id}`}
        style={{ "--chapter-depth": entry.depth } as CSSProperties}
        onClick={(event) => { event.preventDefault(); onOpen(entry.id); }}
      >{entry.title}</a>)}
    </nav>
  </details>;
}
