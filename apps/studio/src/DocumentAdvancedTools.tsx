import { ChevronDown } from "lucide-react";
import { useEffect, useRef, type ReactNode } from "react";

export function DocumentAdvancedTools({ children, label = "高级" }: { label?: string; children: (dismiss: () => void) => ReactNode }) {
  const details = useRef<HTMLDetailsElement>(null);
  const summary = useRef<HTMLElement>(null);

  function dismiss() {
    if (!details.current?.open) return;
    details.current.open = false;
    summary.current?.focus({ preventScroll: true });
  }

  useEffect(() => {
    const node = details.current!;
    function closeOutside(event: PointerEvent) {
      if (node.open && event.target instanceof Node && !node.contains(event.target)) node.open = false;
    }
    node.ownerDocument.addEventListener("pointerdown", closeOutside);
    return () => node.ownerDocument.removeEventListener("pointerdown", closeOutside);
  }, []);

  return <details ref={details} className="document-advanced-tools"
    onBlur={(event) => {
      if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
    }}
    onKeyDown={(event) => {
      if (event.key !== "Escape" || !event.currentTarget.open ||
          (event.target instanceof Element && event.target.closest("dialog[open]"))) return;
      event.preventDefault();
      event.stopPropagation();
      dismiss();
    }}>
    <summary ref={summary}>{label} <ChevronDown size={13} aria-hidden="true" /></summary>
    <div className="document-advanced-options" role="group" aria-label="文档高级操作">{children(dismiss)}</div>
  </details>;
}
