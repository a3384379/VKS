import { useEffect, useRef, useState } from "react";
import { api, mutation } from "../../web/src/api";
import { graphEndpoint, type GraphGapModule } from "./businessGraph";
import "./GraphEditions.css";

type Entry = { graph_key: string; scene_key: string; title: string };
type Result = {
  version: string;
  active?: string;
  changes: {
    label: string;
    before: string;
    facts: { kind: string; fact: string; quote: string; key: string }[];
  }[];
};
type Row = { entry: Entry; stage: string; result?: Result; error?: string };

export function GraphEditions({
  project,
  analysis,
  modules,
  close,
}: {
  project: string;
  analysis: string;
  modules: GraphGapModule[];
  close: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const stop = useRef(false);
  const [entries] = useState(() =>
    modules.flatMap((m) =>
      m.scenarios.map((s) => ({
        graph_key: m.graph_key,
        scene_key: s.key,
        title: m.module_label + " · " + s.label,
      })),
    ),
  );
  const [scope, setScope] = useState("all");
  const [busy, setBusy] = useState("");
  const [rows, setRows] = useState<Row[]>([]);
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => {
      stop.current = true;
      el.close();
    };
  }, []);
  const targets = scope === "all" ? entries : [entries[Number(scope)]];
  async function process(action: "preview" | "apply" | "rollback") {
    if (busy) return;
    stop.current = false;
    const next = action === "preview" ? ([] as Row[]) : rows.slice();
    if (action === "preview") setRows([]);
    for (const entry of targets) {
      if (stop.current) break;
      const index = next.findIndex((r) => r.entry === entry);
      const prior = next[index]?.result;
      if (action === "apply" && (!prior || next[index].stage !== "待采用"))
        continue;
      if (
        action === "rollback" &&
        (!prior?.active || next[index].stage === "已回退")
      )
        continue;
      setBusy(entry.title);
      const row: Row = { entry, stage: "失败", result: prior };
      try {
        const result = await api<Result>(
          graphEndpoint(project) + "/reading-editions",
          mutation("POST", {
            analysis_set_id: analysis,
            graph_key: entry.graph_key,
            scene_key: entry.scene_key,
            action,
            version:
              action === "apply"
                ? prior?.version
                : action === "rollback"
                  ? prior?.active
                  : undefined,
          }),
        );
        if (action === "preview") {
          row.result = result;
          row.stage =
            result.active === result.version ? "已是当前版" : "待采用";
        } else if (action === "apply") {
          row.result = { ...prior!, active: result.version };
          row.stage = "已采用";
        } else {
          row.result = undefined;
          row.stage = "已回退";
        }
      } catch (e) {
        row.error = e instanceof Error ? e.message : "读取失败";
      }
      if (index < 0) next.push(row);
      else next[index] = row;
      setRows(next.slice());
    }
    setBusy("");
  }
  return (
    <dialog
      ref={dialog}
      className="graph-editions"
      aria-label="AI 整理节点详情"
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) close();
      }}
    >
      <h2>AI 整理节点详情</h2>
      <p>
        根据可用原文整理业务说明。已整理的步骤可以复用，人工文字优先保留。采用或回退只影响详情显示。
      </p>
      <select
        aria-label="整理范围"
        value={scope}
        disabled={!!busy}
        onChange={(e) => {
          setScope(e.target.value);
          setRows([]);
        }}
      >
        <option value="all">所选模块的全部场景（{entries.length}）</option>
        {entries.map((entry, i) => (
          <option value={i} key={i}>
            {entry.title}
          </option>
        ))}
      </select>
      <div className="edition-actions">
        <button
          className="primary"
          disabled={!!busy || !entries.length}
          onClick={() => void process("preview")}
        >
          生成整理预览
        </button>
        {busy && (
          <button
            onClick={() => {
              stop.current = true;
            }}
          >
            完成当前场景后暂停
          </button>
        )}
        {!busy && rows.some((r) => r.stage === "待采用") && (
          <button onClick={() => void process("apply")}>采用待处理场景</button>
        )}
        {!busy && rows.some((r) => r.result?.active) && (
          <button
            onClick={() => {
              if (
                window.confirm(
                  "回退所选范围内已读取的当前整理版？原图谱和证据保持不变。",
                )
              )
                void process("rollback");
            }}
          >
            回退整理版
          </button>
        )}
        <button disabled={!!busy} onClick={close}>
          关闭
        </button>
      </div>
      <p role="status">
        {rows.length} / {targets.length}{" "}
        {busy || (rows.length ? "重新打开图谱查看已采用的内容" : "")}
      </p>
      {rows.map(({ entry, result, stage, error }) => (
        <details key={entry.graph_key + "/" + entry.scene_key}>
          <summary>
            {entry.title} · {stage}
          </summary>
          {error && <p role="alert">{error}</p>}
          {result?.changes.map(({ label, before, facts }, i) => (
            <section key={i}>
              <h3>{label}</h3>
              <small>原说明</small>
              <p>{before}</p>
              <small>AI 整理建议</small>
              {!facts.length && <p>未找到可核对的相关事实，保留原说明。</p>}
              {facts.map((f, j) => (
                <details key={j}>
                  <summary>
                    {f.kind} · {f.fact}
                  </summary>
                  <p>{f.quote}</p>
                  <small>{f.key}</small>
                </details>
              ))}
            </section>
          ))}
        </details>
      ))}
    </dialog>
  );
}
