import { useEffect, useId, useRef, type ReactNode } from "react";
import { X } from "lucide-react";
import "./GraphGapPreviewDialog.css";

export function GraphGapDialog({ title, busy, batch, onClose, children, footer,
  closeLabel = "关闭图谱预览" }: {
  title: string;
  busy?: boolean;
  batch?: boolean;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  closeLabel?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const heading = useId();
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  function dismiss() {
    if (busy) return;
    ref.current?.close();
    onClose();
  }
  return <dialog className={`graph-gap-preview-dialog${batch ? " graph-gap-preview-dialog--batch" : ""}`} ref={ref} aria-labelledby={heading}
    onCancel={(event) => { event.preventDefault(); event.stopPropagation(); dismiss(); }}
    onKeyDown={(event) => { if (event.key === "Escape") event.stopPropagation(); }}>
    <div className="graph-gap-preview-shell">
      <header>
        <h2 id={heading}>{title}</h2>
        <button type="button" aria-label={closeLabel} disabled={busy} onClick={dismiss}><X size={18} /></button>
      </header>
      <div className="graph-gap-preview-body">{children}</div>
      {footer && <footer>{footer}</footer>}
    </div>
  </dialog>;
}
