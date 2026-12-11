import { GripHorizontal, Minus } from "lucide-react";
import { useCallback, useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent, type Ref } from "react";
import { clampWindowBox, startFloatingGesture, type FloatingBox } from "../../../packages/assistant-runtime/src/floating";

const minimum = { width: 244, height: 156 };
const arrowKeys: Record<string, [number, number]> = {
  ArrowLeft: [-1, 0],
  ArrowRight: [1, 0],
  ArrowUp: [0, -1],
  ArrowDown: [0, 1],
};

export function useGraphDetailsSlot() {
  const [content] = useState(() => document.createElement("div"));
  const attach = useCallback((slot: HTMLDivElement | null) => {
    if (slot) slot.append(content);
    else content.remove();
  }, [content]);
  return { content, attach };
}

export function GraphFullscreenDetails({ content, id, hidden, collapseRef, onCollapse }: {
  content: HTMLElement;
  id: string;
  hidden: boolean;
  collapseRef: Ref<HTMLButtonElement>;
  onCollapse: () => void;
}) {
  const panel = useRef<HTMLElement>(null);
  const slot = useRef<HTMLDivElement>(null);
  const gesture = useRef<() => void>(undefined);
  const [viewport, setViewport] = useState(() => ({ width: innerWidth, height: innerHeight, top: 0 }));
  const [box, setBox] = useState<FloatingBox>();

  useLayoutEffect(() => {
    const inlineSlot = content.parentElement;
    slot.current?.append(content);
    return () => inlineSlot?.append(content);
  }, [content]);
  useLayoutEffect(() => {
    const header = panel.current?.closest("dialog")?.querySelector("header");
    if (!header) return;
    const measure = () => {
      gesture.current?.();
      setViewport({ width: innerWidth, height: innerHeight, top: header.getBoundingClientRect().bottom });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(header);
    window.addEventListener("resize", measure);
    return () => {
      gesture.current?.();
      observer.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, []);

  const width = Math.min(360, viewport.width * 0.86);
  const layout = clampWindowBox(box ?? {
    left: viewport.width - width - 16,
    top: viewport.top + 12,
    width,
    height: Math.min(460, (viewport.height - viewport.top) * 0.55),
  }, minimum, viewport);

  function begin(event: PointerEvent<HTMLButtonElement>, direction: "move" | "sw" | "se") {
    const node = panel.current;
    const dialog = node?.closest("dialog");
    if (!node || !dialog || event.button !== 0 || !event.isPrimary) return;
    gesture.current?.();
    gesture.current = startFloatingGesture(event, {
      node, handle: event.currentTarget, direction, minimum,
      shieldParent: dialog, shieldClass: "business-graph-details-shield",
      activeClass: "business-graph-details-moving", topInset: viewport.top,
      onCommit: setBox,
      onEnd: () => { gesture.current = undefined; },
    });
  }

  function onArrow(event: KeyboardEvent<HTMLButtonElement>, direction: "move" | "sw" | "se") {
    const arrow = arrowKeys[event.key];
    if (!arrow) return;
    event.preventDefault();
    const step = event.shiftKey ? 32 : 8;
    const dx = arrow[0] * step;
    const dy = arrow[1] * step;
    const next = { ...layout };
    if (direction === "move") {
      next.left += dx;
      next.top += dy;
    } else {
      if (direction === "sw") {
        const delta = Math.max(8 - layout.left, Math.min(Math.max(0, layout.width - minimum.width), dx));
        next.left += delta;
        next.width -= delta;
      } else {
        next.width = Math.min(viewport.width - layout.left - 8, layout.width + dx);
      }
      next.height = Math.min(viewport.height - layout.top - 8, layout.height + dy);
    }
    setBox(clampWindowBox(next, minimum, viewport));
  }

  return <section ref={panel} id={id} hidden={hidden} aria-label="节点详情浮窗"
    className="business-graph-fullscreen-details" style={layout}>
    <div className="business-graph-details-header">
      <button type="button" className="business-graph-details-grip"
        aria-label="移动节点详情，使用方向键" title="拖动标题移动节点详情"
        onPointerDown={(event) => begin(event, "move")} onKeyDown={(event) => onArrow(event, "move")}>
        <GripHorizontal size={17} aria-hidden="true" />节点详情
      </button>
      <button type="button" ref={collapseRef} className="business-graph-details-collapse"
        aria-label="收起节点详情" title="收起节点详情" onClick={onCollapse}>
        <Minus size={18} aria-hidden="true" />
      </button>
    </div>
    <div className="business-graph-details-scroll" ref={slot} tabIndex={0} aria-label="节点详情内容" />
    <div className="business-graph-details-resizers">
      {(["sw", "se"] as const).map((direction) => <button key={direction} type="button" data-direction={direction}
        aria-label={`调整节点详情大小（${direction === "sw" ? "左下" : "右下"}），使用方向键`}
        title="拖动调整大小" onPointerDown={(event) => begin(event, direction)}
        onKeyDown={(event) => onArrow(event, direction)} />)}
    </div>
  </section>;
}
