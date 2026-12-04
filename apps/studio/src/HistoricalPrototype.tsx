import { useRef } from "react";
import { OriginalRuntime, type RuntimeHandle } from "./runtime";

export type HistoricalPackage = {
  id: string;
  package_key?: string;
  name: string;
  sha256: string;
};

export default function HistoricalPrototype({
  base,
  project,
  account,
  query,
  pack,
}: {
  base: string;
  project: string;
  account: string;
  query: string;
  pack: HistoricalPackage;
}) {
  const handle = useRef<RuntimeHandle | null>(null);
  return (
    <div className="version-prototype" aria-label={pack.name}>
      <OriginalRuntime
        url={
          base +
          "/prototypes/" +
          encodeURIComponent(pack.id) +
          "/content?" +
          query
        }
        digest={pack.sha256}
        kind="prototype"
        storageScope={{
          accountId: account,
          projectId: project,
          packageId: "history." + pack.id,
        }}
        previewOnly
        onEvent={() => {}}
        handle={handle}
      />
    </div>
  );
}
