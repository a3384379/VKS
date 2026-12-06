import { useEffect, useRef, useState } from "react";
import { api, mutation } from "../../web/src/api";
import BusinessGraphEvolution, { evolutionPath, type Proposal } from "./BusinessGraphEvolution";
import { ReferenceDialog } from "./ReferencePreview";

export default function BusinessGraphRestore({ project, graph, revision, commit, release, onClose, onApplied }: {
  project: string;
  graph: string;
  revision: string;
  commit?: string;
  release?: string;
  onClose: () => void;
  onApplied: () => void;
}) {
  const base = evolutionPath(project);
  const [mode, setMode] = useState<"restore" | "undo">("restore");
  const [reason, setReason] = useState("");
  const [target, setTarget] = useState("");
  const [releases, setReleases] = useState<{ id: string; release_no: string }[]>([]);
  const [preview, setPreview] = useState<Proposal>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | undefined>(undefined);
  const retry = useRef<{ body: string; key: string } | undefined>(undefined);

  useEffect(() => {
    const controller = new AbortController();
    request.current = controller;
    void api<{ releases: typeof releases }>(base + "/workspace", { signal: controller.signal })
      .then((data) => setReleases(data.releases)).catch((cause) => {
        if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取工作区资料版本。");
      });
    return () => controller.abort();
  }, [base]);

  async function prepare() {
    const identity = release ? { source_release_id: release } : { source_commit_id: commit };
    const value = { graph_key: graph, ...identity, mode, reason: reason.trim(), target_release_id: target || null };
    const body = JSON.stringify(value);
    const init = mutation("POST", value);
    const headers = new Headers(init.headers);
    const key = retry.current?.body === body ? retry.current.key : headers.get("Idempotency-Key")!;
    headers.set("Idempotency-Key", key);
    retry.current = { body, key };
    setBusy(true);
    setError("");
    try {
      const proposal = await api<Proposal>(`${base}/revisions/${encodeURIComponent(revision)}/revert-preview`,
        { ...init, headers, signal: request.current?.signal });
      retry.current = undefined;
      setPreview(proposal);
    } catch (cause) {
      if (!request.current?.signal.aborted) setError(cause instanceof Error ? cause.message : "无法生成图谱恢复差异。");
    } finally {
      if (!request.current?.signal.aborted) setBusy(false);
    }
  }

  if (preview) return <BusinessGraphEvolution project={project} analysis={preview.analysis_set_id}
    graph={graph} initialProposal={preview} onClose={() => setPreview(undefined)} onApplied={onApplied} />;
  return <ReferenceDialog title="从图谱历史生成差异" onClose={onClose}>
    {error && <p role="alert">{error}</p>}
    <form className="graph-evolution-form" onSubmit={(event) => { event.preventDefault(); void prepare(); }}>
      <label>恢复方式<select value={mode} onChange={(event) => setMode(event.target.value as typeof mode)}>
        <option value="restore">恢复此版本的内容</option>
        <option value="undo">反向应用此修订的变更</option>
      </select></label>
      <label>核对依据的资料版本<select value={target} onChange={(event) => setTarget(event.target.value)}>
        <option value="">沿用当前图谱的资料版本</option>
        {releases.map((item) => <option key={item.id} value={item.id}>{item.release_no}</option>)}
      </select></label>
      <label>恢复理由<textarea value={reason} maxLength={300} onChange={(event) => setReason(event.target.value)} /></label>
      <button type="submit" className="primary" disabled={busy || !reason.trim()}>预览恢复差异</button>
    </form>
  </ReferenceDialog>;
}
