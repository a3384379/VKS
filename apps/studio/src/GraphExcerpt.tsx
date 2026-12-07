import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";

const tableStart = /^\s*\|[^\r\n]*\r?\n\s*\|[\s:|-]+\|/;
const tableRow = /^ {0,3}\|[^\r\n]+\|[ \t]*$/;

export const isGraphTable = (text: string) => tableStart.test(text);

export function hasGraphMarkdown(text: string) {
  return tableRow.test(text) || /[\r\n]|^\s*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+|>\s)|<\/?[a-z][^>]*>|\*\*|__|`|\]\(/i.test(text);
}

export function GraphExcerpt({ text }: { text: string }) {
  if (!hasGraphMarkdown(text)) return <>{text}</>;
  const row = tableRow.test(text) && !isGraphTable(text);
  const cells = row ? text.trim().split(/(?<!\\)\|/).length - 2 : 0;
  const markdown = cells ? `|${" |".repeat(cells)}\n|${" --- |".repeat(cells)}\n${text.trim()}` : text;
  return (
    <div className="business-graph-excerpt">
      <ReactMarkdown skipHtml remarkPlugins={[remarkGfm, remarkCjkFriendly]} components={{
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
