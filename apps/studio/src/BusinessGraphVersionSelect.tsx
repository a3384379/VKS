import { useState } from "react";
import { graphEndpoint, useGraphResource } from "./businessGraph";
import "./BusinessGraphVersionSelect.css";

type GraphVersion = { release_id: string; release_no: string };

export default function BusinessGraphVersionSelect({
  project, release, releaseLabel, refreshKey = 0, onChange,
}: {
  project: string;
  release: string;
  releaseLabel?: string;
  refreshKey?: number;
  onChange: (release: string) => void;
}) {
  const [retry, setRetry] = useState(0);
  const response = useGraphResource<{ versions: GraphVersion[] }>(
    `${graphEndpoint(project)}/versions`, `${refreshKey}:${retry}`,
  );
  const versions = response.phase === "ready" ? response.data.versions : [];
  const unknownSelection = release && !versions.some((version) => version.release_id === release);

  return (
    <div className="graph-version-control">
      <label className="graph-version-select">
        <span>图谱版本</span>
        <select value={release} onChange={(event) => onChange(event.target.value)}>
          <option value="">当前资料</option>
          {unknownSelection && <option value={release}>{releaseLabel || "正在查看的保存版"}</option>}
          {versions.map((version) => (
            <option key={version.release_id} value={version.release_id}>{version.release_no}</option>
          ))}
        </select>
      </label>
      {response.phase === "failed" && (
        <button className="graph-version-retry" type="button" onClick={() => setRetry((attempt) => attempt + 1)}>
          重试读取图谱版本
        </button>
      )}
    </div>
  );
}
