import { memo, useMemo, useState } from "react";
import { label } from "./components";
import type { Entity, Relation } from "./types";

type Point = { x: number; y: number };
const denseThreshold = 120;
const labelLimit = 16;

function point(x: number, y: number) {
  return `${x.toFixed(1)} ${y.toFixed(1)}`;
}

export const MapEdges = memo(function MapEdges({
  edges,
  points,
  center,
  matched,
  width,
  height,
}: {
  edges: Relation[];
  points: Map<string, Point>;
  center: string;
  matched: boolean;
  width: number;
  height: number;
}) {
  const geometry = useMemo(() => {
    const groups = new Map<
      string,
      { color: string; dash: string; lines: string[]; arrows: string[] }
    >();
    const labels: { edge: Relation; x: number; y: number }[] = [];
    for (const edge of edges) {
      const from = points.get(edge.from_revision_id),
        to = points.get(edge.to_revision_id);
      if (!from || !to) continue;
      const dx = to.x - from.x,
        dy = to.y - from.y;
      const distance = Math.hypot(dx, dy) || 1;
      const ux = dx / distance,
        uy = dy / distance;
      const x1 = from.x + ux * 65,
        y1 = from.y + uy * 40;
      const x2 = to.x - ux * 80,
        y2 = to.y - uy * 45;
      const runtime =
        matched &&
        edge.causal_basis === "correlated_runtime" &&
        !edge.excluded &&
        edge.validity_status === "valid";
      const inferred = edge.causal_basis === "static_potential";
      const color =
        edge.excluded || edge.validity_status !== "valid"
          ? "#c65d67"
          : runtime
            ? "#138a72"
            : inferred
              ? "#6293d5"
              : "#8c6cbb";
      const dash = runtime ? "" : inferred ? "6 4" : "2 5";
      const key = color + dash;
      let group = groups.get(key);
      if (!group) {
        group = { color, dash, lines: [], arrows: [] };
        groups.set(key, group);
      }
      group.lines.push("M" + point(x1, y1) + "L" + point(x2, y2));
      // Each subpath needs its own arrow. SVG marker-end describes only the
      // final vertex of a compound path, so draw the triangles explicitly.
      group.arrows.push(
        "M" +
          point(x2, y2) +
          "L" +
          point(x2 - 6 * ux - 3 * uy, y2 - 6 * uy + 3 * ux) +
          "L" +
          point(x2 - 6 * ux + 3 * uy, y2 - 6 * uy - 3 * ux) +
          "Z",
      );
      labels.push({ edge, x: (x1 + x2) / 2, y: (y1 + y2) / 2 });
    }
    return {
      groups: [...groups.values()].map((g) => ({
        ...g,
        lines: g.lines.join(""),
        arrows: g.arrows.join(""),
      })),
      labels,
    };
  }, [edges, points, matched]);
  const labels =
    edges.length > denseThreshold
      ? geometry.labels
          .filter(
            ({ edge }) =>
              edge.from_revision_id === center ||
              edge.to_revision_id === center,
          )
          .slice(0, labelLimit)
      : geometry.labels;
  return (
    <svg
      aria-hidden="true"
      className="graph-edges"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
    >
      {geometry.groups.map((group) => (
        <g key={group.color + group.dash}>
          <path
            d={group.lines}
            stroke={group.color}
            strokeDasharray={group.dash || undefined}
            strokeWidth={1.2}
            fill="none"
          />
          <path d={group.arrows} fill={group.color} />
        </g>
      ))}
      {labels.map(({ edge, x, y }) => (
        <g className={edge.excluded ? "" : "pending"} key={edge.id}>
          <rect x={x - 33} y={y - 11} width="66" height="22" rx="11" />
          <text x={x} y={y + 4} textAnchor="middle">
            {label(edge.relation_type || edge.type || "")}
          </text>
        </g>
      ))}
    </svg>
  );
});

export function MapRelations({
  edges,
  nodes,
  center,
  onSelect,
}: {
  edges: Relation[];
  nodes: Entity[];
  center: Entity;
  onSelect: (id: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState(0);
  const byRevision = useMemo(
    () => new Map(nodes.map((node) => [node.entity_revision_id, node])),
    [nodes],
  );
  const size = 40;
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>查看直接关系（{edges.length}）</summary>
      {open && (
        <>
          {edges.length > size && (
            <nav className="row" aria-label="直接关系分页">
              <button disabled={!page} onClick={() => setPage(page - 1)}>
                上一页
              </button>
              <span role="status">
                {page + 1} / {Math.ceil(edges.length / size)}
              </span>
              <button
                disabled={(page + 1) * size >= edges.length}
                onClick={() => setPage(page + 1)}
              >
                下一页
              </button>
            </nav>
          )}
          <ul>
            {edges.slice(page * size, (page + 1) * size).map((edge) => {
              const outgoing =
                edge.from_revision_id === center.entity_revision_id;
              const other = byRevision.get(
                outgoing ? edge.to_revision_id : edge.from_revision_id,
              );
              return (
                <li key={edge.id}>
                  {outgoing ? "指向" : "来自"} ·{" "}
                  {label(edge.relation_type || edge.type || "")} ·{" "}
                  {other && (
                    <button type="button" onClick={() => onSelect(other.id)}>
                      {other.name}
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        </>
      )}
    </details>
  );
}
