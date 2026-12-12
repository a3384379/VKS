import { ArrowUpRight, X } from "lucide-react";
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { keepModalFocus } from "./dialogFocus";
import "./BusinessGraphCanvas.css";
import "./GraphQuickLook.css";

type Props = {
  title: string;
  scenes: { key: string; label: string }[];
  scene: string;
  impact: boolean;
  onScene: (key: string) => void;
  onImpact: (impact: boolean) => void;
  onEnter: () => void;
  onClose: () => void;
  children?: ReactNode;
};

// One modal for the entire preview, including loading and scene changes.
// The original prototype stays mounted and the host owns explicit navigation.
export function GraphQuickLook(props: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const modal = dialog.current!;
    const trigger = document.activeElement;
    modal.showModal();
    return () => {
      modal.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus({ preventScroll: true });
    };
  }, []);
  return <div className="business-graph-canvas graph-quick-look">
    <dialog className="business-graph-canvas-surface" aria-label="关联图谱预览" ref={dialog}
      onKeyDown={event => { keepModalFocus(event); event.stopPropagation(); }}
      onCancel={event => { event.preventDefault(); event.stopPropagation(); props.onClose(); }}>
      <header className="business-graph-fullscreen-header">
        <h2 title={props.title}>{props.title || "关联图谱预览"}</h2>
        {props.scenes.length > 1 && <select aria-label="预览场景" value={props.scene}
          onChange={event => props.onScene(event.target.value)}>
          {props.scenes.map(scene => <option key={scene.key} value={scene.key}>{scene.label}</option>)}
        </select>}
        {props.scenes.length > 0 && <div className="graph-quick-panels" role="group" aria-label="预览视图">
          <button type="button" aria-pressed={!props.impact} onClick={() => props.onImpact(false)}>业务流程</button>
          <button type="button" aria-pressed={props.impact} onClick={() => props.onImpact(true)}>影响范围</button>
        </div>}
        <button type="button" className="graph-quick-enter" onClick={props.onEnter}>进入图谱<ArrowUpRight size={15}/></button>
        <button type="button" autoFocus onClick={props.onClose} title="关闭预览 (Esc)"><X size={16}/>关闭预览</button>
      </header>
      <div className="business-graph-fullscreen-body">{props.children}</div>
    </dialog>
  </div>;
}
