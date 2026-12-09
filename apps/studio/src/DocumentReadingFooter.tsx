import { ArrowLeft, ArrowRight, ArrowUp } from "lucide-react";
import "../../../packages/markdown-runtime/src/document-navigation.css";

type Neighbor = { document: { id: string; name: string } };

export function DocumentReadingFooter({
  previous,
  next,
  onOpen,
}: {
  previous?: Neighbor;
  next?: Neighbor;
  onOpen: (revision: string) => void;
}) {
  if (!previous && !next) return null;
  return (
    <nav className="document-reading-footer" aria-label="文章翻页">
      {previous && (
        <button type="button" onClick={() => onOpen(previous.document.id)}>
          <small>
            <ArrowLeft size={13} /> 上一篇
          </small>
          <strong>{previous.document.name}</strong>
        </button>
      )}
      {next && (
        <button
          className="document-reading-next"
          type="button"
          onClick={() => onOpen(next.document.id)}
        >
          <small>
            下一篇 <ArrowRight size={13} />
          </small>
          <strong>{next.document.name}</strong>
        </button>
      )}
    </nav>
  );
}

export function DocumentBackToTop({
  scrollRoot,
}: {
  scrollRoot: () => HTMLElement | null;
}) {
  return (
    <button
      className="document-reading-top"
      type="button"
      aria-label="回到顶部"
      title="回到顶部"
      onClick={() => {
        const root = scrollRoot();
        const reduceMotion = window.matchMedia(
          "(prefers-reduced-motion: reduce)",
        ).matches;
        root?.scrollTo({
          top: 0,
          behavior: reduceMotion ? "instant" : "smooth",
        });
        root?.focus({ preventScroll: true });
      }}
    >
      <ArrowUp size={22} strokeWidth={1.7} aria-hidden="true" />
    </button>
  );
}
