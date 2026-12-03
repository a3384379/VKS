import { Ellipsis } from "lucide-react";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";

export function ChapterActions({ name, children }: { name: string; children: ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const nameForAction = `章节操作 · ${name}`;

  function closeAndFocus() {
    setExpanded(false);
    trigger.current?.focus({ preventScroll: true });
  }

  useEffect(() => {
    if (!expanded) return;
    const document = root.current?.ownerDocument;
    if (!document) return;
    function closeOutside(event: PointerEvent) {
      if (event.target instanceof Node && !root.current?.contains(event.target)) setExpanded(false);
    }
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [expanded]);

  return <div ref={root} className="chapter-actions"
    onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) setExpanded(false);
    }}
    onKeyDown={(event) => {
      if (event.key !== "Escape" || !expanded) return;
      event.stopPropagation();
      closeAndFocus();
    }}>
    <button ref={trigger} type="button" className="chapter-actions-toggle" title="章节操作"
      aria-label={nameForAction} aria-expanded={expanded} aria-controls={expanded ? id : undefined}
      onClick={() => setExpanded((current) => !current)}>
      <Ellipsis size={17} aria-hidden="true" />
    </button>
    {expanded && <div id={id} role="group" aria-label={nameForAction} className="chapter-actions-panel"
      onClick={(event) => {
        if (event.target instanceof Element && event.target.closest("button")) closeAndFocus();
      }}>
      {children}
    </div>}
  </div>;
}
