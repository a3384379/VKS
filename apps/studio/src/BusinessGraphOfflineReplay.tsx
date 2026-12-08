import { useEffect, useRef, useState } from "react";
import { api, mutation } from "../../web/src/api";
import { evolutionPath } from "./BusinessGraphEvolution";
import { ReferenceDialog } from "./ReferencePreview";

const dependency = {
  workspace: "版本化工作区",
  source_version: "来源资料版本",
  previous_revision: "前置图谱修订",
  history_revision: "引用的历史修订",
  history_commit: "引用的历史提交",
  linked_graph: "下游图谱",
  prototype_menu: "对应原型菜单",
};
const states = { waiting: "等待依赖", conflict: "当前图谱已有独立变更", applied: "已重放" };

type Packet = {
  format: "vks.graph-replay.v1";
  project_id: string;
  graph_key: string;
  operation_id: string;
};
type Receipt = {
  operation_id: string;
  graph_key: string;
  state: keyof typeof states;
  pending: (keyof typeof dependency)[];
  commit_id: string | null;
};

function message(error: unknown) {
  return error instanceof Error ? error.message : "无法读取离线图谱修订。";
}

export function GraphReplayExport({ project, graph, revision, commit }: {
  project: string; graph: string; revision: string; commit: string;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | undefined>(undefined);
  useEffect(() => {
    setBusy(false);
    setError("");
    return () => request.current?.abort();
  }, [project, graph, revision, commit]);

  async function save() {
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    const params = new URLSearchParams({ graph_key: graph, commit_id: commit });
    try {
      const result = await api<Packet>(
        `${evolutionPath(project)}/revisions/${encodeURIComponent(revision)}/offline-package?${params}`,
        { signal: controller.signal },
      );
      const url = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2)], { type: "application/json" }));
      const download = document.createElement("a");
      download.href = url;
      download.download = `vks-graph-${graph}-${revision}.json`;
      download.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) {
      if (!controller.signal.aborted) setError(message(cause));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <>
    <button type="button" disabled={busy} onClick={() => void save()}>导出图谱离线修订</button>
    {error && <p role="alert">{error}</p>}
  </>;
}

export default function BusinessGraphOfflineReplay({ project, onClose, onApplied }: {
  project: string; onClose: () => void; onApplied: () => void;
}) {
  const path = evolutionPath(project) + "/offline-replays";
  const [receipts, setReceipts] = useState<Receipt[]>([]);
  const [packet, setPacket] = useState<Packet>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | undefined>(undefined);
  const selection = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    request.current = controller;
    void api<Receipt[]>(path, { signal: controller.signal }).then(setReceipts).catch((cause) => {
      if (!controller.signal.aborted) setError(message(cause));
    });
    return () => { selection.current++; controller.abort(); };
  }, [path]);

  async function selectFile(file?: File) {
    const attempt = ++selection.current;
    setPacket(undefined);
    setError("");
    if (!file) return;
    // The packet wraps two 4 MiB archives in JSON strings with escaping and metadata.
    if (file.size > 17 * 1024 * 1024) {
      setError("离线修订文件超过 17 MiB。");
      return;
    }
    try {
      const parsed: unknown = JSON.parse(await file.text());
      if (!parsed || typeof parsed !== "object") throw new Error("请选择 VKS 图谱离线修订文件。");
      const candidate = parsed as Partial<Packet>;
      if (candidate.format !== "vks.graph-replay.v1" || !candidate.operation_id || !candidate.graph_key) {
        throw new Error("请选择 VKS 图谱离线修订文件。");
      }
      if (candidate.project_id !== project) throw new Error("这份离线修订属于另一个项目。");
      if (attempt === selection.current) setPacket(candidate as Packet);
    } catch (cause) {
      if (attempt === selection.current) setError(message(cause));
    }
  }

  async function replay(identity?: string) {
    if (!identity && !packet) return;
    setBusy(true);
    setError("");
    try {
      const result = await api<Receipt>(identity ? `${path}/${encodeURIComponent(identity)}/retry` : path, {
        ...mutation("POST", identity ? {} : packet), signal: request.current?.signal,
      });
      setReceipts((previous) => [result, ...previous.filter((item) => item.operation_id !== result.operation_id)]);
      setPacket(undefined);
      if (result.state === "applied") onApplied();
    } catch (cause) {
      if (!request.current?.signal.aborted) setError(message(cause));
    } finally {
      if (!request.current?.signal.aborted) setBusy(false);
    }
  }

  return <ReferenceDialog title="重放图谱离线修订" onClose={onClose} className="graph-evolution">
    <form className="graph-evolution-form" onSubmit={(event) => { event.preventDefault(); void replay(); }}>
      <label>图谱离线修订文件<input type="file" accept=".json,application/json" disabled={busy}
        onChange={(event) => { void selectFile(event.target.files?.[0]); event.target.value = ""; }} /></label>
      {packet && <p>图谱 {packet.graph_key} <code>{packet.operation_id}</code></p>}
      <button type="submit" className="primary" disabled={!packet || busy}>提交重放</button>
    </form>
    {error && <p role="alert">{error}</p>}
    {!!receipts.length && <ul aria-label="离线重放记录">
      {receipts.map((item) => <li key={item.operation_id}>
        <p>{item.graph_key} · {states[item.state]}</p>
        <code>{item.operation_id}</code>
        {!!item.pending.length && <p>缺少{item.pending.map((part) => dependency[part]).join("、")}</p>}
        {item.state !== "applied" && <button type="button" disabled={busy}
          onClick={() => void replay(item.operation_id)}>重试修订</button>}
      </li>)}
    </ul>}
  </ReferenceDialog>;
}
