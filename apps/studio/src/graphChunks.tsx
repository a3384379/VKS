import { lazy, useState, type ComponentType } from "react";

// A resolved import can render synchronously without another Suspense
// fallback. Keep the component type stable for the lifetime of each mount.
export function preloadable<P extends object>(load: () => Promise<{ default: ComponentType<P> }>) {
  let loaded: ComponentType<P> | undefined;
  let pending: ReturnType<typeof load> | undefined;
  function request() {
    return pending ??= load().then(module => {
      loaded = module.default;
      return module;
    });
  }
  const Fallback = lazy(request);
  function Chunk(props: P) {
    const [View] = useState<ComponentType<P>>(() => loaded ?? Fallback);
    return <View {...props} />;
  }
  Chunk.preload = () => {
    // A speculative failure must not break the directory or list view.
    void request().catch(() => { pending = undefined; });
  };
  return Chunk;
}

export const GraphCanvas = preloadable(() => import("./BusinessGraphCanvas"));
