import type {
  GraphEffect,
  GraphScenario,
  GraphTransition,
} from "./businessGraph";
import {
  canvasColumnGap,
  canvasWrappedLines,
  feedbackTransition,
  layoutBusinessGraph,
  parallelTransitionLanes,
  type CanvasNodePosition,
} from "./businessGraphCanvasLayout";

type ExportOptions = {
  scene: GraphScenario;
  title: string;
  version: string;
  showImpacts: boolean;
};

type NodeKind = "main" | "branch" | "effect" | "impact";
type ExportNode = {
  position: CanvasNodePosition;
  width: number;
  height: number;
  kind: NodeKind;
  category: string;
  label: string;
  pending?: boolean;
};
type ExportEdge = {
  points: CanvasNodePosition[];
  color: string;
  linePattern?: "dotted" | "dashed";
  caption?: string;
  sourceLabel?: string;
  targetLabel?: string;
  badge?: ExportBadge;
};
type ExportBox = { x: number; y: number; width: number; height: number };
type ExportBadge = ExportBox & { lines: string[] };

const inset = 32;
const fontFamily =
  '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif';
const green = "#386b57";
const ochre = "#8e672e";
const blue = "#4b7488";
const slateBlue = "#4c6b93";
const noteHeadingHeight = 29;
const noteLineHeight = 19;
const noteGap = 9;
const laneInset = 84;
const operationNames: Record<GraphEffect["operation"], string> = {
  read: "读取",
  create: "新增",
  update: "更新",
  derive: "派生",
  delete: "删除",
};
const transitionNames: Record<GraphTransition["kind"], string> = {
  next: "继续",
  conditional: "条件分支",
  async: "异步",
  check: "回查",
  retry: "重试",
};
const nodeColors: Record<
  NodeKind,
  { fill: string; border: string; text: string }
> = {
  main: { fill: "#fff", border: "#c6d9cd", text: green },
  branch: { fill: "#fffbf4", border: "#e2d1ac", text: ochre },
  effect: { fill: "#f4f9fb", border: "#c7dce4", text: blue },
  impact: { fill: "#f6f8fc", border: "#d2dbec", text: slateBlue },
};
const bandColors = {
  main: { fill: "#f1f7f4", label: "主流程", text: green },
  branch: { fill: "#fbf7ee", label: "分支与回查", text: ochre },
  data: { fill: "#eff6f8", label: "数据变化", text: blue },
};

function intersects(a: ExportBox, b: ExportBox) {
  const gap = 4;
  return (
    a.x < b.x + b.width + gap &&
    b.x < a.x + a.width + gap &&
    a.y < b.y + b.height + gap &&
    b.y < a.y + a.height + gap
  );
}

function placeBadges(nodes: ExportNode[], edges: ExportEdge[]) {
  const occupied = nodes.map(({ position, width, height }) => ({
    ...position,
    width,
    height,
  }));
  const notes: string[] = [];
  for (const edge of edges) {
    if (!edge.caption || edge.caption === "继续") continue;
    const anchors = edge.points
      .slice(1)
      .flatMap((point, index) => {
        const previous = edge.points[index];
        return point.x === previous.x && point.y === previous.y
          ? []
          : [
              {
                x: (point.x + previous.x) / 2,
                y: (point.y + previous.y) / 2,
                length: Math.hypot(point.x - previous.x, point.y - previous.y),
              },
            ];
      })
      .sort((left, right) => right.length - left.length);
    function position(lines: string[], width: number) {
      const height = lines.length * 15 + 6;
      const offsets = [0, -(height / 2 + 9), height / 2 + 9];
      for (const anchor of anchors) {
        for (const offset of offsets) {
          const box = {
            x: anchor.x - width / 2,
            y: anchor.y - height / 2 + offset,
            width,
            height,
            lines,
          };
          if (!occupied.some((item) => intersects(box, item))) {
            occupied.push(box);
            return box;
          }
        }
      }
    }
    const lines = canvasWrappedLines(edge.caption, 164, 11);
    const width =
      Math.max(...lines.map((line) => Array.from(line).length * 11)) + 12;
    edge.badge = lines.length <= 3 ? position(lines, width) : undefined;
    if (edge.badge) continue;
    const number = String(notes.length + 1);
    notes.push(
      `${number}. ${edge.sourceLabel} → ${edge.targetLabel} · ${edge.caption}`,
    );
    edge.badge = position([number], Math.max(24, number.length * 9 + 8));
  }
  return notes;
}

export function buildBusinessGraphExport({
  scene,
  title,
  version,
  showImpacts,
}: ExportOptions) {
  const layout = layoutBusinessGraph(scene, showImpacts);
  const modules = new Map(
    scene.modules.map((module) => [module.key, module.label]),
  );
  const steps = new Map<string, ExportNode>();
  const effects = new Map<string, ExportNode>();
  const nodes: ExportNode[] = [];
  const edges: ExportEdge[] = [];

  for (const { step, position, width, height, main } of layout.stepNodes) {
    const node: ExportNode = {
      position,
      width,
      height,
      kind: main ? "main" : "branch",
      category: modules.get(step.module_key) || "业务步骤",
      label: step.label,
    };
    steps.set(step.key, node);
    nodes.push(node);
  }
  const main = new Set(
    layout.path.slice(1).map((step, i) => `${layout.path[i]}\0${step}`),
  );
  const lanes = parallelTransitionLanes(layout.transitions);

  for (const edge of layout.transitions) {
    const from = steps.get(edge.from_step);
    const to = steps.get(edge.to_step);
    if (!from || !to) continue;
    const lane = lanes.get(edge.key) ?? 0;
    const portOffset = Math.max(-20, Math.min(20, lane * 10));
    const start = {
      x: from.position.x + from.width,
      y: from.position.y + from.height / 2 + portOffset,
    };
    const isFeedback = feedbackTransition(edge);
    const pair = `${edge.from_step}\0${edge.to_step}`;
    const isMain = main.has(pair) && !isFeedback;
    const caption = [
      ...new Set(
        [transitionNames[edge.kind], edge.condition, edge.outcome].filter(
          Boolean,
        ),
      ),
    ].join(" · ");
    const style: Omit<ExportEdge, "points"> = {
      color: isMain ? green : ochre,
      linePattern: isFeedback ? "dotted" : undefined,
      caption,
      sourceLabel: from.label,
      targetLabel: to.label,
    };
    const end = {
      x: to.position.x,
      y: to.position.y + to.height / 2 + portOffset,
    };
    const railY = layout.rails.get(edge.key);
    if (railY !== undefined && from.position.y === 0 && to.position.y === 0) {
      const x = from.position.x + from.width * 0.6, endX = to.position.x + to.width * 0.4;
      edges.push({ ...style, points: [{ x, y: 0 }, { x, y: railY }, { x: endX, y: railY }, { x: endX, y: 0 }] });
      continue;
    }
    if (railY !== undefined) {
      const exitX = start.x + 19;
      const entryX = end.x - 19;
      edges.push({
        ...style,
        points: [
          start,
          { x: exitX, y: start.y },
          { x: exitX, y: railY },
          { x: entryX, y: railY },
          { x: entryX, y: end.y },
          end,
        ],
      });
      continue;
    }
    if (isMain && start.y !== end.y) {
      if (start.y > end.y) {
        const x = from.position.x + from.width * 0.6;
        edges.push({ ...style, points: [{ x, y: from.position.y }, { x, y: end.y }, end] });
      } else {
        const x = to.position.x + to.width * 0.4;
        edges.push({ ...style, points: [start, { x, y: start.y }, { x, y: to.position.y }] });
      }
      continue;
    }
    if (to.position.x === from.position.x) {
      const gutter = start.x + 18 + portOffset / 2;
      edges.push({
        ...style,
        points: [
          start,
          { x: gutter, y: start.y },
          { x: gutter, y: end.y },
          { x: start.x, y: end.y },
        ],
      });
      continue;
    }
    const middle = (start.x + end.x) / 2 + portOffset / 2;
    edges.push({
      ...style,
      points: [start, { x: middle, y: start.y }, { x: middle, y: end.y }, end],
    });
  }

  const dataLanes = new Map<number, number>();
  function linkData(from: ExportNode | undefined, to: ExportNode) {
    if (!from) return;
    const isData = to.kind === "effect";
    const start = {
      x: from.position.x + from.width,
      y: from.position.y + from.height * (isData ? 0.68 : 0.5),
    };
    const lane = dataLanes.get(start.x) ?? 0;
    dataLanes.set(start.x, lane + 1);
    const gutter = start.x + 13 + (lane % 5) * 6;
    const pending = !!to.pending;
    const style: Omit<ExportEdge, "points"> = {
      color: pending ? ochre : isData ? blue : slateBlue,
      linePattern: pending ? "dashed" : undefined,
    };
    const center = to.position.y + to.height / 2;
    if (to.position.x === from.position.x) {
      const end = { x: to.position.x + to.width, y: center };
      edges.push({
        ...style,
        points: [
          start,
          { x: gutter, y: start.y },
          { x: gutter, y: end.y },
          end,
        ],
      });
      return;
    }
    const end = { x: to.position.x, y: center };
    if (end.y === start.y && end.x - start.x <= canvasColumnGap) {
      edges.push({ ...style, points: [start, end] });
      return;
    }
    const approach = end.x - 13;
    const rowGapY = to.position.y - 12;
    edges.push({
      ...style,
      points: [
        start,
        { x: gutter, y: start.y },
        { x: gutter, y: rowGapY },
        { x: approach, y: rowGapY },
        { x: approach, y: end.y },
        end,
      ],
    });
  }
  for (const { effect, position, width, height, label } of layout.effectNodes) {
    const node: ExportNode = {
      position,
      width,
      height,
      kind: "effect",
      category: `${operationNames[effect.operation]} · 数据变化`,
      label,
    };
    effects.set(effect.key, node);
    nodes.push(node);
    linkData(steps.get(effect.step_key), node);
  }
  for (const {
    impact,
    position,
    width,
    height,
    sourceEffectKeys,
  } of layout.impactNodes) {
    const pending = impact.status === "needs_confirmation";
    const node: ExportNode = {
      position,
      width,
      height,
      kind: "impact",
      category: impact.target_label,
      label: impact.label,
      pending,
    };
    nodes.push(node);
    const sources = sourceEffectKeys.length
      ? sourceEffectKeys.map((key) => effects.get(key))
      : [steps.get(impact.source_step_key)];
    for (const source of sources) linkData(source, node);
  }

  const notes = placeBadges(nodes, edges);
  let left = -laneInset;
  let top = layout.bands.some(band => band.left !== undefined) ? -25 : 0;
  let right = 0;
  let bottom = 0;
  for (const { position, width, height } of nodes) {
    right = Math.max(right, position.x + width);
    bottom = Math.max(bottom, position.y + height);
  }
  for (const { points, badge } of edges) {
    if (badge) {
      left = Math.min(left, badge.x);
      top = Math.min(top, badge.y);
      right = Math.max(right, badge.x + badge.width);
      bottom = Math.max(bottom, badge.y + badge.height);
    }
    for (const point of points) {
      left = Math.min(left, point.x);
      top = Math.min(top, point.y);
      right = Math.max(right, point.x);
      bottom = Math.max(bottom, point.y);
    }
  }
  const width = Math.max(560, right - left + inset * 2 + 10);
  const textWidth = width - inset * 2;
  const titleLines = canvasWrappedLines(title, textWidth, 28);
  const knowledgeLabel =
    version && version !== "当前资料" ? `知识版本 ${version}` : "当前资料";
  const subtitleLines = canvasWrappedLines(
    `${scene.label} · ${knowledgeLabel}`,
    textWidth,
    15,
  );
  const subtitleY = 24 + titleLines.length * 35 + 6;
  const graphY = subtitleY + subtitleLines.length * 21 + 25;
  const noteLines = notes.map((note) =>
    canvasWrappedLines(note, textWidth, 13),
  );
  const notesY = graphY + bottom - top + inset;
  const notesHeight = noteLines.length
    ? noteHeadingHeight +
      noteLines.reduce(
        (total, lines) => total + lines.length * noteLineHeight + noteGap,
        0,
      )
    : 0;
  return {
    nodes,
    edges,
    bands: layout.bands,
    noteLines,
    titleLines,
    subtitleLines,
    subtitleY,
    graphY,
    notesY,
    left,
    top,
    right,
    width,
    height: notesY + notesHeight,
  };
}

export function businessGraphPngSize(width: number, height: number) {
  const scale = Math.min(
    2,
    8192 / width,
    8192 / height,
    Math.sqrt(16_000_000 / width / height),
  );
  return {
    scale,
    width: Math.max(1, Math.floor(width * scale)),
    height: Math.max(1, Math.floor(height * scale)),
  };
}

function roundedRectangle(
  context: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  radius: number,
) {
  context.beginPath();
  context.roundRect(x, y, w, h, radius);
}

function drawEdge(context: CanvasRenderingContext2D, edge: ExportEdge) {
  const [start, ...rest] = edge.points;
  const end = rest[rest.length - 1];
  const previous = edge.points[edge.points.length - 2];
  const angle = Math.atan2(end.y - previous.y, end.x - previous.x);
  context.strokeStyle = edge.color;
  context.fillStyle = edge.color;
  context.lineWidth = 1.75;
  context.lineJoin = "round";
  context.setLineDash(
    edge.linePattern === "dotted"
      ? [2, 4]
      : edge.linePattern === "dashed"
        ? [9, 5]
        : [],
  );
  context.beginPath();
  context.moveTo(start.x, start.y);
  for (const point of rest) context.lineTo(point.x, point.y);
  context.stroke();
  context.setLineDash([]);
  context.beginPath();
  context.moveTo(end.x, end.y);
  for (const side of [-1, 1])
    context.lineTo(
      end.x - 9 * Math.cos(angle + side * 0.45),
      end.y - 9 * Math.sin(angle + side * 0.45),
    );
  context.closePath();
  context.fill();
}

function drawCaption(context: CanvasRenderingContext2D, edge: ExportEdge) {
  if (!edge.badge) return;
  const { x, y, lines, width, height } = edge.badge;
  context.font = `600 11px ${fontFamily}`;
  roundedRectangle(context, x, y, width, height, 5);
  context.fillStyle = edge.color === ochre ? "#fffbf4" : "#f9fcfa";
  context.strokeStyle = edge.color === ochre ? "#e5d7b8" : "#d0e0d6";
  context.lineWidth = 1;
  context.fill();
  context.stroke();
  context.fillStyle = edge.color;
  context.textAlign = "center";
  lines.forEach((line, index) =>
    context.fillText(line, x + width / 2, y + 4 + index * 15),
  );
  context.textAlign = "left";
}

function drawNode(context: CanvasRenderingContext2D, node: ExportNode) {
  const { x, y } = node.position;
  const { width, height } = node;
  const palette = nodeColors[node.kind];
  roundedRectangle(context, x + 0.75, y + 0.75, width - 1.5, height - 1.5, 10);
  context.fillStyle = palette.fill;
  context.strokeStyle = palette.border;
  context.lineWidth = 1.5;
  context.fill();
  context.stroke();
  context.fillStyle = palette.text;
  roundedRectangle(context, x + 2, y + 11, 2, height - 22, 1);
  context.fill();
  context.font = `500 11px ${fontFamily}`;
  const meta = canvasWrappedLines(
    node.category,
    width - 29 - 17 - (node.pending ? 36 : 0),
    11,
  );
  meta.forEach((line, index) =>
    context.fillText(line, x + 13, y + 11 + index * 15),
  );
  if (node.pending) {
    roundedRectangle(context, x + width - 48, y + 9, 36, 17, 4);
    context.fillStyle = "#f8ebcb";
    context.fill();
    context.fillStyle = "#6f501c";
    context.fillText("待核实", x + width - 45, y + 11);
  }
  context.font = `650 15px ${fontFamily}`;
  context.fillStyle = "#172c24";
  canvasWrappedLines(node.label, width - 29, 15).forEach((line, index) =>
    context.fillText(
      line,
      x + 13,
      y + 16 + Math.max(1, meta.length) * 15 + index * 20,
    ),
  );
}

export function businessGraphPngFilename(
  title: string,
  scenario: string,
  version: string,
) {
  const clean = (value: string) =>
    Array.from(value.replace(/[\u0000-\u001f\u007f<>:"/\\|?*]/gu, "-").trim())
      .slice(0, 20)
      .join("")
      .replace(/[ .]+$/u, "");
  return `${[clean(title) || "关联图谱", clean(scenario), clean(version)].filter(Boolean).join("-")}.png`;
}

export async function exportBusinessGraphPng(
  options: ExportOptions,
): Promise<void> {
  const { title, scene, version } = options;
  const plan = buildBusinessGraphExport(options);
  if (!plan.nodes.length) throw new Error("当前场景没有可导出的流程节点");
  const size = businessGraphPngSize(plan.width, plan.height);
  const canvas = document.createElement("canvas");
  canvas.width = size.width;
  canvas.height = size.height;
  const context = canvas.getContext("2d", { alpha: false });
  if (!context) throw new Error("当前浏览器无法绘制图谱");
  context.scale(size.scale, size.scale);
  context.textBaseline = "top";
  context.fillStyle = "#fff";
  context.fillRect(0, 0, plan.width, plan.height);
  context.fillStyle = "#172c24";
  context.font = `700 28px ${fontFamily}`;
  plan.titleLines.forEach((line, index) =>
    context.fillText(line, inset, 24 + index * 35),
  );
  context.font = `500 15px ${fontFamily}`;
  context.fillStyle = green;
  plan.subtitleLines.forEach((line, index) =>
    context.fillText(line, inset, plan.subtitleY + index * 21),
  );
  context.save();
  context.translate(inset - plan.left, plan.graphY - plan.top);
  for (const { kind, top, bottom, left, right, title } of plan.bands) {
    const band = bandColors[kind];
    roundedRectangle(
      context,
      left === undefined ? -laneInset : left - 12,
      top - (left !== undefined ? 25 : 6),
      right === undefined ? plan.right + laneInset + 10 : right - (left ?? 0) + 24,
      bottom - top + (left !== undefined ? 31 : 12),
      10,
    );
    context.fillStyle = band.fill;
    context.fill();
    context.fillStyle = band.text;
    context.font = `650 12px ${fontFamily}`;
    context.fillText(title ?? band.label, left ?? (-laneInset + 12), top + (left !== undefined ? -21 : 10));
  }
  for (const edge of plan.edges) drawEdge(context, edge);
  for (const node of plan.nodes) drawNode(context, node);
  for (const edge of plan.edges) drawCaption(context, edge);
  context.restore();
  if (plan.noteLines.length) {
    let y = plan.notesY;
    context.fillStyle = "#172c24";
    context.font = `650 15px ${fontFamily}`;
    context.fillText("连线说明", inset, y);
    y += noteHeadingHeight;
    context.font = `400 13px ${fontFamily}`;
    for (const lines of plan.noteLines) {
      for (const line of lines) {
        context.fillText(line, inset, y);
        y += noteLineHeight;
      }
      y += noteGap;
    }
  }

  const blob = await new Promise<Blob | null>((resolve) =>
    canvas.toBlob(resolve, "image/png"),
  );
  canvas.width = canvas.height = 0;
  if (!blob) throw new Error("图谱图片生成失败");
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = businessGraphPngFilename(title, scene.label, version);
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
  }
}
