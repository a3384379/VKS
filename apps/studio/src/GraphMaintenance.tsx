import { useEffect, useRef, useState } from "react";
import { api, mutation } from "../../web/src/api";
import { useGraphResource } from "./businessGraph";

export type Focus = { scene_key: string; node_key?: string; effect_key?: string; impact_key?: string; suggest?: boolean; title: string };
type Text = { label?: string; action?: string };
type Context = {
  graph_version: string;
  graph: {
    default_scenario_key: string;
    scenarios: { key: string; label: string; step_keys: string[]; transition_keys: string[] }[];
    steps: { key: string; label: string; action: string }[];
    gaps: { target_key: string }[];
    effects: { key: string; step_key: string; object_key: string }[];
    data_objects: { key: string; label: string }[];
    impacts?: { key: string; scenario_key: string; label: string }[];
    lettering?: Record<string, Record<string, Text>>;
  };
};

export function GraphMaintenance({ endpoint, release, focus, close, ai, saved }: {
  endpoint: string; release: string; focus: Focus;
  close: () => void; ai: () => void; saved: (scene: string, structural?: boolean) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const path = endpoint + "/authoring";
  const read = useGraphResource<Context>(path + "?release_id=" + release, path);
  const [operation] = useState(() => crypto.randomUUID());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [suggest, setSuggest] = useState(!!focus.suggest);
  const [request, setRequest] = useState("用一句话简明说明业务含义，保留适用条件");
  const [facts, setFacts] = useState<{ fact: string; quote: string; key: string }[]>([]);
  const note = useRef<HTMLTextAreaElement>(null);
  const [remove, setRemove] = useState(false);
  const [next, setNext] = useState("");
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  const data = read.phase === "ready" ? read.data : undefined;
  const graph = data?.graph;
  const scene = graph?.scenarios.find(s => s.key === focus.scene_key);
  const node = focus.node_key;
  const effect = graph?.effects.find(e => e.key === focus.effect_key);
  const object = graph?.data_objects?.find(o => o.key === effect?.object_key);
  const impact = graph?.impacts?.find(i => i.key === focus.impact_key && i.scenario_key === focus.scene_key);
  const relation = focus.impact_key || focus.effect_key;
  const original = focus.impact_key ? impact && { label: impact.label, action: "" } : focus.effect_key ? object && { label: object.label, action: "" } : node ? graph?.steps.find(s => s.key === node) : scene;
  const override = graph?.lettering?.[focus.scene_key]?.[focus.impact_key ? "!" + focus.impact_key : focus.effect_key ? "#" + focus.effect_key : node || "@"];
  const others = graph?.scenarios.filter(s => s.key !== focus.scene_key) || [];
  const shared = node && others.some(s => s.step_keys.includes(node));
  const isDefault = graph?.default_scenario_key === focus.scene_key;
  const exclusive = scene?.step_keys.filter(k => !others.some(s => s.step_keys.includes(k))) || [];
  const removed = new Set([focus.scene_key, ...exclusive,
    ...scene?.transition_keys.filter(k => !others.some(s => s.transition_keys.includes(k))) || [],
    ...graph?.effects.filter(e => exclusive.includes(e.step_key)).map(e => e.key) || [],
    ...graph?.impacts?.filter(i => i.scenario_key === focus.scene_key).map(i => i.key) || []]);
  const affected = graph?.gaps.filter(g => removed.has(g.target_key)).length || 0;
  async function preview() {
    if (!data || !relation || busy || !request.trim()) return;
    setBusy(true);
    setError("");
    setFacts([]);
    try {
      const result = await api<{ facts: typeof facts }>(path + "/caption-preview", mutation("POST", {
        release_id: release, base_graph_version: data.graph_version, scene: focus.scene_key,
        kind: focus.impact_key ? "impact" : "effect", key: relation, instruction: request.trim(),
      }));
      setFacts(result.facts);
    } catch (e) {
      setError(e instanceof Error ? e.message : "生成失败，原说明已保留。");
    } finally {
      setBusy(false);
    }
  }
  async function save(kind: string, fields?: FormData) {
    if (!data || busy) return;
    setBusy(true);
    setError("");
    try {
      const maintenance = { operation_id: operation, kind, scene: focus.scene_key, step: node, effect: focus.effect_key, impact: focus.impact_key, successor: next || undefined,
        label: fields?.get("label"), action: fields?.get("action") || undefined };
      await api(path, mutation("PUT", { release_id: release, base_graph_version: data.graph_version,
        patch: { maintenance } }));
      saved(kind === "delete" ? next || graph!.default_scenario_key : focus.scene_key);
    } catch (e) {
      setError(e instanceof Error ? e.message : "保存失败，请重新打开后再试。");
      setBusy(false);
    }
  }
  const subject = focus.impact_key ? "下游影响" : focus.effect_key ? "数据节点" : node ? "节点" : "场景";
  return <dialog className="graph-maintenance" ref={dialog} aria-label={subject + "调整"}
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <h2>{remove ? "删除场景" : relation ? (suggest ? "AI 微调" : "微调") + subject : node ? "微调节点" : "场景设置"} · {focus.title}</h2>
    {!graph || !original || !scene ? <p role="status">{read.phase === "loading"
      ? "正在读取当前版本…" : "无法维护此版本，请重新打开工作区图谱或检查权限。"}</p> :
      remove ? <>
        <p>移除 {exclusive.length} 个独立步骤。共享步骤、原始资料和历史版本继续保留。</p>
        {affected > 0 && <p role="alert">关联的 {affected} 条问题将随场景移除，不计入已核实。</p>}
        {isDefault && <label>新的默认场景<select disabled={busy} value={next} onChange={e => setNext(e.target.value)}>
          <option value="">请选择</option>{others.map(s => <option key={s.key} value={s.key}>
            {graph.lettering?.[s.key]?.["@"]?.label || s.label}</option>)}</select></label>}
        <button disabled={busy || (isDefault && !next)} onClick={() => void save("delete")}>确认删除</button>
      </> : <>
        {relation && !suggest && <button type="button" onClick={() => setSuggest(true)}>AI 微调</button>}
        {relation && suggest && <section className="caption-preview">
          <label>希望如何调整说明？<input value={request} maxLength={500} disabled={busy}
            onChange={e => { setRequest(e.target.value); setFacts([]); }} /></label>
          <button type="button" disabled={busy || !request.trim()} onClick={preview}>{busy ? "处理中…" : "生成建议"}</button>
          {facts.map((item, i) => <div key={i}><p>{item.fact}</p>
            <details><summary>查看原文依据</summary><blockquote>{item.quote}</blockquote></details></div>)}
          {!!facts.length && <button type="button" disabled={busy} onClick={() => {
            if (note.current) {
              note.current.value = facts.map(item => item.fact).join("\n");
              note.current.focus();
            }
          }}>填入说明</button>}
        </section>}
        {!relation && <button className="primary" disabled={busy || !!shared} onClick={ai}>AI 调整{subject}</button>}
        {shared && <p>多个场景共用此节点。可单独修改显示文字，业务流程请在场景中调整。</p>}
        <form onSubmit={e => { e.preventDefault(); void save("text", new FormData(e.currentTarget)); }}>
          <p>微调只影响当前场景的显示，保留原有业务依据。</p>
          <label>{subject}名称<input name="label" required maxLength={200} defaultValue={override?.label ?? original.label}/></label>
          {"action" in original && <label>节点说明<textarea ref={note} name="action" required={!relation} rows={4} maxLength={2000}
            defaultValue={override?.action ?? original.action}/></label>}
          <button disabled={busy}>保存文字</button>
          {override && <button type="button" disabled={busy} onClick={() => void save("restore")}>恢复自动生成内容</button>}
        </form>
        {data && <NodeActions key={data.graph_version} path={path + "/nodes"} focus={focus}
          release={release} version={data.graph_version} busy={busy} setBusy={setBusy}
          done={() => saved(scene.key, true)} />}
        {!relation && !node && !isDefault && <button disabled={busy} onClick={() => void save("default")}>设为默认场景</button>}
        {!relation && !node && !others.length && <p>仅剩一个场景，无法删除。</p>}
        {!relation && !node && !!others.length && <button className="remove" disabled={busy} onClick={() => setRemove(true)}>删除场景</button>}
      </>}
    <button disabled={busy} onClick={close}>取消</button>
    {error && <p role="alert">{error}</p>}
  </dialog>;
}

type NodePlan = {
  version: string;
  choices: { key: string; label: string; refs: number }[];
  history: { id: string; key: string; label: string; keep?: string; active: boolean }[];
};
type Preview = { refs: number; steps: number; edges: number };

function NodeActions({ path, focus, release, version, busy, setBusy, done }: {
  path: string; focus: Focus; release: string; version: string; busy: boolean;
  setBusy: (value: boolean) => void; done: () => void;
}) {
  const [plan, setPlan] = useState<NodePlan>();
  const [preview, setPreview] = useState<Preview>();
  const [error, setError] = useState("");
  const [keep, setKeep] = useState("");
  const target = focus.effect_key || focus.impact_key || focus.node_key;
  async function run(action: string, rule_id?: string) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const body = { release_id: release, base_graph_version: version, scene: focus.scene_key, target,
        kind: focus.effect_key ? "effects" : focus.impact_key ? "impacts" : "steps",
        action, version: plan?.version, keep: keep || undefined, rule_id };
      if (action === "list") setPlan(await api<NodePlan>(path, mutation("POST", body)));
      else if (action === "preview") setPreview(await api<Preview>(path, mutation("POST", body)));
      else { await api(path, mutation("POST", body)); done(); }
    } catch (e) { setError(e instanceof Error ? e.message : "请刷新后再试"); }
    finally { setBusy(false); }
  }
  return <details className="caption-preview" onToggle={e => {
    if (e.currentTarget.open && !plan) void run("list");
  }}>
    <summary>{target ? "删除或合并节点" : "恢复节点"}</summary>
    {plan && (target ? <>
      <label>处理方式<select disabled={busy} value={keep} onChange={e => {
        setKeep(e.target.value); setPreview(undefined); setError("");
      }}>
        <option value="">从当前场景删除</option>
        {plan.choices.map(x => <option key={x.key} value={x.key}>合并至 {x.label}（{x.refs} 条依据 · {x.key.slice(-8)}）</option>)}
      </select></label>
      {preview ? <>
        <p>操作后剩余 {preview.steps} 个步骤、{preview.edges} 条连线。{keep ? "合并后保留" : "原图谱保留"} {preview.refs} 条依据，可在场景设置中恢复。</p>
        <button className="remove" disabled={busy} onClick={() => run("apply")}>{keep ? "确认合并" : "确认删除"}</button>
      </> : <button disabled={busy} onClick={() => run("preview")}>查看影响</button>}
    </> : plan.history.length ? plan.history.map(r => <p key={r.id}>
      {r.label} · {r.keep ? "合并" : "删除"}{!r.active && "（已失效）"}
      <button disabled={busy} onClick={() => run("restore", r.id)}>{r.active ? "恢复节点" : "移除失效规则"}</button>
    </p>) : <p>当前场景没有可恢复的节点。</p>)}
    {error && <p role="alert">{error}</p>}
  </details>;
}
