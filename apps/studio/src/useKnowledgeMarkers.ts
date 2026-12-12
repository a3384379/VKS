import { useEffect, useMemo, useRef, useState, type RefObject } from "react";
import type { RuntimeEvent, RuntimeHandle, Target } from "./runtime";
import { createMarkerMatcher } from "../../../packages/assistant-runtime/src/controlMarkers";

type Binding = {
  id: string;
  target: Target;
  package_id: string;
  excluded: boolean;
};

export function useKnowledgeMarkers<T extends Binding>(
  runtime: RefObject<RuntimeHandle | null>,
  scope: string,
  packageId: string | undefined,
  bindings: T[],
  visible: boolean,
) {
  const [mode, setMode] = useState("");
  const enabled = !!packageId && mode === scope;
  const [positions, setPositions] = useState<unknown[]>();
  const request = useRef("");
  const active = enabled && visible;
  function connect() {
    request.current =
      runtime.current?.send("knowledge.markers", { enabled: true }) ?? "";
  }
  useEffect(() => {
    setPositions(undefined);
    if (active) connect();
    return () => {
      if (request.current)
        runtime.current?.send("knowledge.markers", { enabled: false });
      request.current = "";
    };
  }, [active, scope]);
  function receive(event: RuntimeEvent) {
    if (!active) return;
    if (event.type === "material.loaded") {
      setPositions(undefined);
      connect();
    }
    if (
      event.type !== "knowledge.positions" ||
      !request.current ||
      event.request_id !== request.current ||
      !Array.isArray(event.payload)
    )
      return;
    setPositions(event.payload.slice(0, 300));
  }
  const match = useMemo(
    () => (active ? createMarkerMatcher(bindings, packageId) : null),
    [active, bindings, packageId],
  );
  const points = useMemo(() => match?.(positions) ?? [], [match, positions]);
  return {
    enabled,
    measured: active && !!positions,
    points,
    receive,
    setEnabled: (value: boolean) => setMode(value ? scope : ""),
  };
}
