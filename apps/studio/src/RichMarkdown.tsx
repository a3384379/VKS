import { preloadable } from "./graphChunks";
import { Suspense, type ComponentProps } from "react";

export type * from "../../../packages/markdown-runtime/src/RichMarkdown";
export { findMarkdownAnchor, MarkdownReadingContext } from "../../../packages/markdown-runtime/src/readingContext";

const MarkdownRenderer = preloadable<React.ComponentProps<typeof import("../../../packages/markdown-runtime/src/RichMarkdown").RichMarkdown>>(() =>
  import("../../../packages/markdown-runtime/src/RichMarkdown").then(({ RichMarkdown }) => ({ default: RichMarkdown })),
);

export const preloadMarkdown = MarkdownRenderer.preload;

export function RichMarkdown(props: ComponentProps<typeof MarkdownRenderer>) {
  return (
    <Suspense fallback={<p role="status">正在加载文档渲染器…</p>}>
      <MarkdownRenderer {...props} />
    </Suspense>
  );
}
