import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";

const tableStart = /^\s*\|[^\r\n]*\r?\n\s*\|[\s:|-]+\|/;

export const isGraphTable = (text: string) => tableStart.test(text);

export function hasGraphMarkdown(text: string) {
  return /[\r\n]|^\s*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+|>\s)|<\/?[a-z][^>]*>|\*\*|__|`|\]\(/i.test(text);
}

export function GraphExcerpt({ text }: { text: string }) {
  if (!hasGraphMarkdown(text)) return <>{text}</>;
  return (
    <div className="business-graph-excerpt">
      <ReactMarkdown skipHtml remarkPlugins={[remarkGfm, remarkCjkFriendly]} components={{
        a: ({ children }) => <span>{children}</span>,
        img: ({ alt }) => alt ? <span>{alt}</span> : null,
        table: ({ children }) => (
          <div className="business-graph-excerpt-scroll" role="region" aria-label="资料表格" tabIndex={0}>
            <table>{children}</table>
          </div>
        ),
      }}>{text}</ReactMarkdown>
    </div>
  );
}
