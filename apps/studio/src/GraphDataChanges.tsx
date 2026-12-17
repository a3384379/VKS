import { useRef, useState } from "react";
import type { GraphEffect, GraphEvidence, GraphScenario } from "./businessGraph";
import "./GraphDataChanges.css";

export const operationNames: Record<GraphEffect["operation"], string> = {
  read: "读取",
  create: "新建",
  update: "更新",
  derive: "衍生",
  delete: "删除",
};

export function effectText(value?: string) {
  return !value || value.startsWith("原文未") ? "" : value;
}

export function documentedWrite(effect: GraphEffect) {
  return effect.operation !== "read" && !!(effectText(effect.after) ||
    effect.operation === "delete" && effectText(effect.before));
}

type DataScene = Pick<GraphScenario, "data_objects" | "evidence" | "steps" | "main_path" | "effects">;

type DataActions = {
  onSource?: (source: GraphEvidence, opener: HTMLButtonElement) => void;
  sourceHref?: (source: GraphEvidence) => string;
  onSelect: (key: string) => void;
};

function DataTable({
  effects,
  scene,
  onSource,
  sourceHref,
  onSelect,
  label = "数据变化表",
}: {
  effects: GraphEffect[];
  scene: DataScene;
  label?: string;
} & DataActions) {
  const objects = new Map(
    scene.data_objects.map((object) => [object.key, object]),
  );
  const evidence = new Map(scene.evidence.map((row) => [row.key, row]));
  const steps = new Map(scene.steps.map((step, index) => [step.key, { label: step.label, index }]));
  const mainSteps = new Set(scene.main_path);
  return (
    <div
      className="business-graph-table-wrap"
      tabIndex={0}
      role="region"
      aria-label={label}
    >
      <table className="business-graph-table">
        <thead>
          <tr>
            <th scope="col">对象</th>
            <th scope="col">读写结果</th>
            <th scope="col">时点和条件</th>
            <th scope="col">核对依据</th>
          </tr>
        </thead>
        <tbody>
          {[...effects].sort((left, right) =>
            (steps.get(left.step_key)?.index ?? 0) - (steps.get(right.step_key)?.index ?? 0)).map((effect) => {
            const object = objects.get(effect.object_key);
            const before = effectText(effect.before);
            const after = effectText(effect.after);
            return (
              <tr key={effect.key}>
                <th scope="row">
                  <button type="button" className="business-graph-link" onClick={() => onSelect(effect.key)}>
                    {object?.label}
                  </button>
                  <small>
                    {steps.get(effect.step_key)?.label}
                    {!mainSteps.has(effect.step_key) && " · 分支"}
                  </small>
                  {!!object?.correlation_keys.length && (
                    <small>关联标识 {object.correlation_keys.join("、")}</small>
                  )}
                </th>
                <td>
                  <b>{operationNames[effect.operation]}{effect.field && ` · ${effect.field}`}</b>
                  {before && <small>{before.startsWith("构造算例") ? before.replace(/^构造算例\s*·\s*/, "算例 · ") : `变化前 · ${before}`}</small>}
                  {after && <small>{`变化后 · ${after}`}</small>}
                  {!before && !after && <small>具体结果待补</small>}
                </td>
                <td>
                  {effectText(effect.timing) || "—"}
                  {effectText(effect.condition) && <small>{effect.condition}</small>}
                </td>
                <td>
                  {effect.evidence_keys.map((key) => {
                    const source = evidence.get(key);
                    if (!source) return null;
                    if (sourceHref) return <a className="business-graph-link" key={key}
                      href={sourceHref(source)} target="_blank" rel="noopener noreferrer">{source.label}</a>;
                    return onSource && (
                      <button
                        type="button"
                        className="business-graph-link"
                        key={key}
                        aria-haspopup="dialog"
                        onClick={(event) => {
                          event.currentTarget.focus({ preventScroll: true });
                          onSource(source, event.currentTarget);
                        }}
                      >
                        {source.label}
                      </button>
                    );
                  })}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function DataTableDialog({ title, label, effects, scene, ...actions }: {
  title: string;
  label: string;
  effects: GraphEffect[];
  scene: DataScene;
} & DataActions) {
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  return <>
    <button type="button" className="business-graph-link" ref={trigger} aria-haspopup="dialog"
      onClick={() => { setOpen(true); dialog.current?.showModal(); }}>{title}（{effects.length}）</button>
    <dialog ref={dialog} className="graph-data-dialog" aria-label={title} onClose={() => setOpen(false)}>
      <header><strong>{title}</strong><button type="button" onClick={() => dialog.current?.close()}>关闭</button></header>
      {open && <DataTable scene={scene} effects={effects} {...actions} label={label}
        onSelect={(key) => { dialog.current?.close(); actions.onSelect(key); }}
        onSource={actions.onSource && ((source) => {
          dialog.current?.close();
          if (trigger.current) actions.onSource?.(source, trigger.current);
        })} />}
    </dialog>
  </>;
}

export function DataOverview({ scene, ...actions }: { scene: DataScene } & DataActions) {
  const writes = scene.effects.filter(documentedWrite);
  const reads = scene.effects.filter((effect) => effect.operation === "read");
  const pending = scene.effects.filter((effect) => effect.operation !== "read" && !documentedWrite(effect));
  return <>
    {(writes.length > 0 || reads.length > 0) && <DataTable
      scene={scene} effects={writes.length ? writes : reads} {...actions} />}
    {writes.length > 0 && reads.length > 0 && <DataTableDialog
      scene={scene} effects={reads} {...actions} title="读取资料" label="读取资料表" />}
    {pending.length > 0 && <DataTableDialog
      scene={scene} effects={pending} {...actions} title="待核对的数据变化" label="待核对的数据变化表" />}
    {!scene.effects.length && <p className="business-graph-muted">当前范围暂无可读取的数据变化。</p>}
  </>;
}
