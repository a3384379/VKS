import { lazy, Suspense } from "react";
import { hasGraphMarkdown } from "./graphExcerptSyntax";
export { hasGraphMarkdown, isGraphTable } from "./graphExcerptSyntax";

const Markdown = lazy(() => import("./GraphExcerptMarkdown"));

export function GraphExcerpt({ text }: { text: string }) {
  if (!hasGraphMarkdown(text)) return <>{text}</>;
  return <Suspense fallback={null}><Markdown text={text} /></Suspense>;
}
