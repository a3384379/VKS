export type Target = {
  route: string;
  frame_path: string[];
  selector: string;
  label: string;
  state: string;
  open_steps: string[];
};

export function isTarget(value: unknown): value is Target {
  if (!value || typeof value !== "object") return false;
  const t = value as Record<string, unknown>;
  const bounded = (v: unknown, n: number) =>
    typeof v === "string" && v.length > 0 && v.length <= n;
  return (
    bounded(t.route, 1000) &&
    (t.route as string).startsWith("/") &&
    bounded(t.selector, 2000) &&
    bounded(t.label, 160) &&
    typeof t.state === "string" &&
    t.state.length <= 500 &&
    Array.isArray(t.frame_path) &&
    t.frame_path.length <= 8 &&
    t.frame_path.every((v) => bounded(v, 160)) &&
    Array.isArray(t.open_steps) &&
    t.open_steps.length <= 8 &&
    t.open_steps.every((v) => bounded(v, 2000))
  );
}

type Binding = { package_id: string; target: Target; excluded?: boolean };
type Marker<T> = { x: number; y: number; binding: T };
const key = (t: Target) =>
  JSON.stringify([t.frame_path, t.route, t.selector, t.label, t.state]);

// Build the lookup in the parent only. Scrolling reuses the current authorized
// bindings and can never supply a binding, an action or a title from an iframe.
export function createMarkerMatcher<T extends Binding>(
  bindings: T[],
  packageId?: string,
) {
  const index = new Map<string, T>();
  for (const binding of bindings) {
    if (
      packageId &&
      binding.package_id === packageId &&
      binding.target &&
      !binding.excluded
    ) {
      index.set(key(binding.target), binding);
    }
  }
  return (positions: unknown): Marker<T>[] => {
    if (!Array.isArray(positions)) return [];
    const seen = new Set<T>();
    const result: Marker<T>[] = [];
    for (const point of positions.slice(0, 300)) {
      if (
        !Number.isFinite(point?.x) ||
        point.x < 0 ||
        point.x > 1 ||
        !Number.isFinite(point.y) ||
        point.y < 0 ||
        point.y > 1 ||
        !isTarget({ ...point, open_steps: [] })
      )
        continue;
      const binding = index.get(key(point));
      if (binding && !seen.has(binding)) {
        result.push({ x: point.x, y: point.y, binding });
        seen.add(binding);
      }
    }
    return result;
  };
}
