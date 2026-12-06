import { lazy, Suspense, type ComponentProps } from "react";

export type * from "../../../packages/markdown-runtime/src/RichMarkdown";
export { findMarkdownAnchor, MarkdownReadingContext } from "../../../packages/markdown-runtime/src/readingContext";

const MarkdownRenderer = lazy(() =>
  import("../../../packages/markdown-runtime/src/RichMarkdown").then(({ RichMarkdown }) => ({ default: RichMarkdown })),
);

export function RichMarkdown(props: ComponentProps<typeof MarkdownRenderer>) {
  return (
    <Suspense fallback={<p role="status">正在加载文档渲染器…</p>}>
      <MarkdownRenderer {...props} />
    </Suspense>
  );
}
