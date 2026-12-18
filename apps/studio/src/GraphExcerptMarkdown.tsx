import { readingNote } from "../../../packages/markdown-runtime/src/readingNote";
import { Children, isValidElement, type ReactNode } from "react";
import { DiagramBlock } from "../../../packages/markdown-runtime/src/DiagramBlock";
import { diagramKind } from "../../../packages/markdown-runtime/src/diagram-policy";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";

import { graphMarkdownSource, isGraphTable, isTableRow } from "./graphExcerptSyntax";

export default function GraphExcerptMarkdown({ text }: { text: string }) {
  const row = isTableRow(text) && !isGraphTable(text);
  const cells = row ? text.trim().split(/(?<!\\)\|/).length - 2 : 0;
  const markdown = cells ? `|${" |".repeat(cells)}\n|${" --- |".repeat(cells)}\n${text.trim()}` : graphMarkdownSource(text);
  return (
    <div className="business-graph-excerpt">
      <ReactMarkdown skipHtml remarkPlugins={[remarkGfm, remarkCjkFriendly]} components={{
        blockquote: ({ node, ...props }) => (
          <blockquote {...props} data-reading-note={readingNote(node)} />
        ),
        pre: ({ children }) => {
          const code = Children.toArray(children).find(isValidElement);
          const props = code?.props as { className?: string; children?: ReactNode } | undefined;
          const kind = diagramKind(props?.className?.replace(/^language-/, ""));
          return kind ? <DiagramBlock kind={kind} source={String(props?.children ?? "").replace(/\n$/, "")} />
            : <pre>{children}</pre>;
        },
        a: ({ children }) => <span>{children}</span>,
        img: ({ alt }) => alt ? <span>{alt}</span> : null,
        thead: ({ children }) => row ? null : <thead>{children}</thead>,
        table: ({ children }) => (
          <div className="business-graph-excerpt-scroll" role="region" aria-label="资料表格" tabIndex={0}>
            <table>{children}</table>
          </div>
        ),
      }}>{markdown}</ReactMarkdown>
    </div>
  );
}
