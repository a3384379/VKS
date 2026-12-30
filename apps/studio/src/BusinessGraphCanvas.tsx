import { memo, useCallback, useId, useLayoutEffect, useMemo, useRef, useState, type FocusEvent } from "react";
import { createPortal } from "react-dom";
import {
  ArrowRight,
  ChartNoAxesColumnIncreasing,
  Database,
  Expand,
  Link2,
  LocateFixed,
  Maximize,
  PanelRightOpen,
  PanelsTopLeft,
  Server,
  X,
} from "lucide-react";
import {
  Background,
  BaseEdge,
  ControlButton,
  Controls,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  ViewportPortal,
  getSmoothStepPath,
  getViewportForBounds,
  useReactFlow,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
  type ReactFlowInstance,
  type Rect,
  type Viewport,
} from "@xyflow/react";
import {
  graphTransitionCondition,
  type GraphEffect,
  type GraphScenario,
  type GraphTransition,
} from "./businessGraph";
import {
  canvasColumnGap,
  canvasWrappedLines,
  feedbackTransition,
  layoutBusinessGraph,
  parallelTransitionLanes,
} from "./businessGraphCanvasLayout";
import { keepModalFocus } from "./dialogFocus";
import { GraphFullscreenDetails } from "./GraphFullscreenDetails";
import "@xyflow/react/dist/style.css";
import "./BusinessGraphCanvas.css";

type CanvasNodeKind = "main" | "branch" | "effect" | "report" | "handoff";
type CanvasCaption = { box: Rect; lines: string[]; quiet: boolean };
type CanvasEdgeKind =
  | "main"
  | "branch"
  | "feedback"
  | "data"
  | "impact"
  | "pending";
type CanvasNode = Node<
  {
    neighbor?: Direction | "both";
    kind: CanvasNodeKind;
    label: string;
    eyebrow: string;
    pending?: boolean;
    menu?: boolean;
    onActivate: () => void;
  },
  "businessNode"
>;
const directionColors = { upstream: "#006e70", downstream: "#5b35cf" };
type Direction = keyof typeof directionColors;

type CanvasEdge = Edge<
  {
    kind: CanvasEdgeKind;
    selectedBy: string;
    direction?: Direction;
    muted?: boolean;
    caption?: CanvasCaption;
    accessibleLabel?: string;
    railY?: number;
    parallelLane?: number;
    dataGutter?: number;
    impactGutter?: number;
    impactLane?: number;
    onActivate?: () => void;
  },
  "businessEdge"
>;

const handlePositions = {
  left: { x: 0, y: 50, position: Position.Left },
  right: { x: 100, y: 50, position: Position.Right },
  "right-in": { x: 100, y: 62, position: Position.Right },
  "top-in": { x: 40, y: 0, position: Position.Top },
  "top-out": { x: 60, y: 0, position: Position.Top },
  "bottom-in": { x: 42, y: 100, position: Position.Bottom },
  "bottom-out": { x: 58, y: 100, position: Position.Bottom },
} as const;
type CanvasHandle = keyof typeof handlePositions;
type EdgeCoordinates = Pick<EdgeProps<CanvasEdge>,
  "sourceX" | "sourceY" | "sourcePosition" | "targetX" | "targetY" | "targetPosition"
>;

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
const edgeColors: Record<CanvasEdgeKind, string> = {
  main: "#465ccc",
  branch: "#8e672e",
  feedback: "#8e672e",
  data: "#4b7488",
  impact: "#4c6b93",
  pending: "#8e672e",
};

function nodeBounds(node: CanvasNode): Rect {
  return { ...node.position, width: node.width ?? 0, height: node.height ?? 0 };
}

function centered(x: number, y: number, width: number, height: number): Rect {
  return { x: x - width / 2, y: y - height / 2, width, height };
}

function overlaps(box: Rect, other: Rect) {
  const margin = 4;
  return box.x < other.x + other.width + margin && box.x + box.width + margin > other.x &&
    box.y < other.y + other.height + margin && box.y + box.height + margin > other.y;
}

function transitionCaption(
  label: string, quiet: boolean, source: CanvasNode, target: CanvasNode,
  occupied: Rect[], railY?: number, parallelLane = 0,
): CanvasCaption {
  const from = nodeBounds(source);
  const to = nodeBounds(target);
  const fromX = from.x + from.width;
  const raisedArm = source.data.kind === "main" && target.data.kind === "main" &&
    from.y !== to.y && railY === undefined;
  const x = raisedArm
    ? (from.y > to.y ? (from.x + from.width * 0.6 + to.x) / 2 : (fromX + to.x + to.width * 0.4) / 2)
    : from.x < to.x ? (fromX + to.x) / 2 : (from.x + to.x + from.width) / 2;
  const fromY = from.y + from.height / 2;
  const toY = to.y + to.height / 2;
  const y = railY ?? ((fromY + toY) / 2 + parallelLane * 24);
  let lines = canvasWrappedLines(label, 158, 11);
  if (lines.length > 4) lines = ["查看条件"];
  const width = quiet ? 25 : Math.min(180, Math.max(36, 15 + 11 * Math.max(...lines.map((line) => [...line].length))));
  const height = quiet ? 23 : lines.length * 15 + 8;
  const rowTop = Math.min(from.y, to.y);
  const rowBottom = Math.max(from.y + from.height, to.y + to.height);
  const byBranch = from.y < to.y ? to.y - height / 2 - 9 : from.y - height / 2 - 9;
  const preferred = raisedArm ? Math.min(fromY, toY) : quiet || to.x - fromX > canvasColumnGap || width < canvasColumnGap - 10 || railY !== undefined
    ? y : from.y === to.y ? rowTop - height / 2 - 7 : byBranch;
  const anchors = [preferred, y, byBranch, rowTop - height / 2 - 8, rowBottom + height / 2 + 8];
  let box = anchors.map((candidate) => centered(x, candidate, width, height))
    .find((candidate) => !occupied.some((item) => overlaps(candidate, item)));
  // Unusually dense graphs can use another row along the same gutter.
  for (let index = 1; !box; index++) {
    const offset = index * (height + 8);
    box = [preferred - offset, preferred + offset].map((candidate) => centered(x, candidate, width, height))
      .find((candidate) => !occupied.some((item) => overlaps(candidate, item)));
  }
  occupied.push(box);
  return { box, lines, quiet };
}

function diagramBounds(boxes: Rect[]): Rect {
  const x = Math.min(0, ...boxes.map((box) => box.x));
  const y = Math.min(0, ...boxes.map((box) => box.y));
  return {
    x, y,
    width: Math.max(1, ...boxes.map((box) => box.x + box.width)) - x,
    height: Math.max(1, ...boxes.map((box) => box.y + box.height)) - y,
  };
}

function useRevealCanvasControl() {
  const { getViewport, setViewport } = useReactFlow<CanvasNode, CanvasEdge>();
  return ({ currentTarget }: FocusEvent<HTMLButtonElement>) => {
    if (!currentTarget.matches(":focus-visible")) return;
    const pane = currentTarget.closest(".business-graph-canvas-pane");
    if (!pane) return;
    const control = currentTarget.getBoundingClientRect();
    const bounds = pane.getBoundingClientRect();
    const margin = 14;
    const x =
      Math.max(0, bounds.left + margin - control.left) -
      Math.max(0, control.right - bounds.right + margin);
    const y =
      Math.max(0, bounds.top + margin - control.top) -
      Math.max(0, control.bottom - bounds.bottom + margin);
    if (!x && !y) return;
    const viewport = getViewport();
    void setViewport({ ...viewport, x: viewport.x + x, y: viewport.y + y });
  };
}

function GraphCanvasNode({ id, data, selected }: NodeProps<CanvasNode>) {
  const reveal = useRevealCanvasControl();
  const Icon =
    data.kind === "effect"
      ? Database
      : data.kind === "report"
        ? ChartNoAxesColumnIncreasing
        : data.kind === "handoff"
          ? Link2
          : data.menu
            ? PanelsTopLeft
            : Server;
  return (
    <>
      <Handle type="target" position={Position.Left} id="left" />
      <Handle
        type="target"
        position={Position.Right}
        id="right-in"
        style={{ top: `${handlePositions["right-in"].y}%` }}
      />
      <Handle
        type="target"
        position={Position.Top}
        id="top-in"
        style={{ left: `${handlePositions["top-in"].x}%` }}
      />
      <Handle
        type="target"
        position={Position.Bottom}
        id="bottom-in"
        style={{ left: `${handlePositions["bottom-in"].x}%` }}
      />
      <Handle type="source" position={Position.Right} id="right" />
      <Handle
        type="source"
        position={Position.Top}
        id="top-out"
        style={{ left: `${handlePositions["top-out"].x}%` }}
      />
      <Handle
        type="source"
        position={Position.Bottom}
        id="bottom-out"
        style={{ left: `${handlePositions["bottom-out"].x}%` }}
      />
      <button
        type="button"
        className="business-graph-canvas-node nodrag nopan"
        data-kind={data.kind}
        data-node-id={id}
        data-neighbor={data.neighbor}
        aria-description={data.neighbor === "both" ? "上游和下游" : data.neighbor === "upstream" ? "上游" : data.neighbor ? "下游" : undefined}
        aria-pressed={!!selected}
        aria-label={`${data.label}，${data.eyebrow}${data.pending ? "，待核实" : ""}`}
        title={data.label}
        onFocus={reveal}
        onClick={(event) => {
          event.stopPropagation();
          data.onActivate();
        }}
      >
        <span className="business-graph-canvas-node-meta">
          <Icon size={12} aria-hidden="true" />
          <span>{data.eyebrow}</span>
          {data.pending && (
            <span className="business-graph-canvas-pending">待核实</span>
          )}
        </span>
        <strong>{data.label}</strong>
      </button>
    </>
  );
}

function edgeRoute(
  coordinates: EdgeCoordinates,
  data: NonNullable<CanvasEdge["data"]>,
): { path: string; extremes: { x: number; y: number }[]; margin: number } {
  const { sourceX, sourceY, targetX, targetY } = coordinates;
  const extremes = [{ x: sourceX, y: sourceY }, { x: targetX, y: targetY }];
  // Include the stroke, arrowhead and the dimensions of the hidden handles.
  const margin = 8;
  if (data.railY !== undefined) {
    const x = sourceX + 19, end = targetX - 19, y = data.railY;
    if (coordinates.sourcePosition === Position.Top) {
      extremes.push({ x: sourceX, y }, { x: targetX, y });
      return { path: `M ${sourceX} ${sourceY} V ${y} H ${targetX} V ${targetY}`, extremes, margin };
    }
    extremes.push({ x, y }, { x: end, y });
    return { path: `M ${sourceX} ${sourceY} H ${x} V ${y} H ${end} V ${targetY} H ${targetX}`, extremes, margin };
  }
  if (data.impactGutter !== undefined) {
    const laneY = targetY - 12 - (data.impactLane ?? 0) * 4;
    extremes.push({ x: data.impactGutter, y: laneY });
    return { path: `M ${sourceX} ${sourceY} H ${data.impactGutter} V ${laneY} H ${targetX} V ${targetY}`, extremes, margin };
  }
  if (data.dataGutter !== undefined) {
    extremes.push({ x: data.dataGutter, y: targetY });
    return { path: `M ${sourceX} ${sourceY} H ${data.dataGutter} V ${targetY} H ${targetX}`, extremes, margin };
  }
  if (data.parallelLane !== undefined) {
    const dx = targetX - sourceX;
    const dy = targetY - sourceY;
    const distance = Math.hypot(dx, dy) || 1;
    const separation = data.parallelLane * 45;
    const shiftX = (-dy * separation) / distance;
    const shiftY = (dx * separation) / distance;
    const first = { x: sourceX + dx * 0.25 + shiftX, y: sourceY + dy * 0.25 + shiftY };
    const second = { x: targetX - dx * 0.25 + shiftX, y: targetY - dy * 0.25 + shiftY };
    extremes.push(first, second);
    return {
      path: `M ${sourceX} ${sourceY} C ${first.x} ${first.y} ${second.x} ${second.y} ${targetX} ${targetY}`,
      extremes,
      margin,
    };
  }
  const offset = 16;
  const [path] = getSmoothStepPath({ ...coordinates, borderRadius: 8, offset });
  return { path, extremes, margin: margin + offset };
}

function edgeBounds(
  source: CanvasNode, target: CanvasNode, sourceHandle: CanvasHandle, targetHandle: CanvasHandle,
  data: NonNullable<CanvasEdge["data"]>,
): Rect {
  const from = nodeBounds(source);
  const to = nodeBounds(target);
  const a = handlePositions[sourceHandle];
  const b = handlePositions[targetHandle];
  const { extremes, margin } = edgeRoute({
    sourceX: from.x + from.width * a.x / 100, sourceY: from.y + from.height * a.y / 100,
    targetX: to.x + to.width * b.x / 100, targetY: to.y + to.height * b.y / 100,
    sourcePosition: a.position, targetPosition: b.position,
  }, data);
  const left = Math.min(...extremes.map((point) => point.x)) - margin;
  const top = Math.min(...extremes.map((point) => point.y)) - margin;
  return {
    x: left,
    y: top,
    width: Math.max(...extremes.map((point) => point.x)) + margin - left,
    height: Math.max(...extremes.map((point) => point.y)) + margin - top,
  };
}

function GraphCanvasEdge(props: EdgeProps<CanvasEdge>) {
  const reveal = useRevealCanvasControl();
  const { data, selected } = props;
  if (!data) return null;
  const { caption } = data;
  return (
    <>
      <BaseEdge
        id={props.id}
        path={edgeRoute(props, data).path}
        markerEnd={props.markerEnd}
        interactionWidth={18}
        style={{
          stroke: data.direction ? directionColors[data.direction] : selected ? "#3045bc" : edgeColors[data.kind],
          strokeWidth: data.direction ? 3.2 : selected ? 2.6 : data.kind === "data" ? 1.25 : 1.65,
          opacity: data.muted ? 0.25 : !data.direction && !selected && data.kind === "data" ? 0.58 : 1,
          strokeDasharray:
            data.kind === "feedback"
              ? "2 4"
              : data.kind === "pending"
                ? "9 5"
                : undefined,
        }}
      />
      {caption && data.onActivate && (
        <EdgeLabelRenderer>
          <button
            type="button"
            className="business-graph-canvas-edge-label nodrag nopan"
            data-kind={data.kind}
            data-quiet={caption.quiet}
            data-direction={data.direction}
            data-muted={data.muted}
            aria-label={data.accessibleLabel}
            aria-pressed={!!selected}
            title={data.accessibleLabel}
            style={{
              color: data.direction && !caption.quiet ? directionColors[data.direction] : undefined,
              transform: `translate(${caption.box.x}px, ${caption.box.y}px)`,
              width: caption.box.width,
              minHeight: caption.box.height,
            }}
            onFocus={reveal}
            onClick={(event) => {
              event.stopPropagation();
              data.onActivate?.();
            }}
          >
            {caption.quiet ? <ArrowRight size={13} aria-hidden="true" />
              : caption.lines.map((line, index) => <span key={index}>{line}</span>)}
          </button>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

const nodeTypes = { businessNode: memo(GraphCanvasNode) };
const edgeTypes = { businessEdge: memo(GraphCanvasEdge) };
const maximumZoom = 1.8;
const wheelFloorRatio = 0.55;
const unfittedMinimumZoom = 0.01;
const zoomPrecision = 0.0001;
function usableViewport(viewport: Viewport | undefined, floor: number): viewport is Viewport {
  return !!viewport && Number.isFinite(viewport.x) && Number.isFinite(viewport.y) &&
    viewport.zoom >= floor && viewport.zoom <= maximumZoom;
}

const bandNames = { main: "主流程", branch: "分支与回查", data: "数据变化" };
const ariaLabelConfig = {
  "controls.ariaLabel": "画布缩放",
  "controls.zoomIn.ariaLabel": "放大画布",
  "controls.zoomOut.ariaLabel": "缩小画布",
  "controls.fitView.ariaLabel": "显示完整画布",
  "minimap.ariaLabel": "流程缩略图",
};

type Props = {
  scene: GraphScenario;
  stepKey: string;
  edgeKey: string;
  impactKey: string;
  effectKey: string;
  showImpacts: boolean;
  readableStart?: boolean;
  onSelectStep: (key: string) => void;
  onSelectEdge: (key: string) => void;
  onSelectImpact?: (key: string) => void;
  onSelectEffect?: (key: string) => void;
  restoreViewport?: Viewport;
  onViewportChange?: (viewport: Viewport) => void;
  onViewportChangeEnd?: () => void;
  detailsContent?: HTMLElement;
  inPreview?: boolean;
};

function transitionHandles(
  source: CanvasNode,
  target: CanvasNode,
  routed: boolean,
): { sourceHandle: CanvasHandle; targetHandle: CanvasHandle } {
  if (routed) return { sourceHandle: "right", targetHandle: "left" };
  if (source.position.x < target.position.x && source.data.kind === "main" && target.data.kind === "main") {
    if (source.position.y > target.position.y) return { sourceHandle: "top-out", targetHandle: "left" };
    if (source.position.y < target.position.y) return { sourceHandle: "right", targetHandle: "top-in" };
  }
  if (source.position.y > target.position.y && source.position.x === target.position.x)
    return { sourceHandle: "right", targetHandle: "bottom-in" };
  if (
    source.position.y < target.position.y &&
    source.position.x === target.position.x
  ) {
    return { sourceHandle: "bottom-out", targetHandle: "top-in" };
  }
  return { sourceHandle: "right", targetHandle: "left" };
}

type SelectionHandler = "onSelectStep" | "onSelectEdge" | "onSelectEffect" | "onSelectImpact";

function buildCanvas(scene: GraphScenario, showImpacts: boolean, activate: (handler: SelectionHandler, key: string) => void) {
  const topology = layoutBusinessGraph(scene, showImpacts);
  const modules = new Map(scene.modules.map((module) => [module.key, module]));
  const nodes: CanvasNode[] = [
    ...topology.stepNodes.map(({ step, position, width, height, main }): CanvasNode => {
      const module = modules.get(step.module_key);
      return {
        id: `step:${step.key}`,
        position,
        type: "businessNode",
        width,
        height,
        data: {
          kind: main ? "main" : "branch",
          label: step.label,
          eyebrow: module?.label || (main ? "主干" : "分支"),
          menu: module?.kind === "menu",
          onActivate: () => activate("onSelectStep", step.key),
        },
      };
    }),
    ...topology.effectNodes.map(
      ({ effect, position, width, height, label }): CanvasNode => ({
        id: `effect:${effect.key}`,
        position,
        type: "businessNode",
        width,
        height,
        data: {
          kind: "effect",
          label,
          eyebrow: `${operationNames[effect.operation]} · 数据变化`,
          onActivate: () => activate("onSelectEffect", effect.key),
        },
      }),
    ),
    ...topology.impactNodes.map(
      ({ impact, position, width, height }): CanvasNode => ({
        id: `impact:${impact.key}`,
        position,
        type: "businessNode",
        width,
        height,
        data: {
          kind: impact.kind === "report_metric" ? "report" : "handoff",
          label: impact.label,
          eyebrow: impact.target_label,
          pending: impact.status === "needs_confirmation",
          onActivate: () => activate("onSelectImpact", impact.key),
        },
      }),
    ),
  ];
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const occupied = nodes.map(nodeBounds);
  const baseBounds = diagramBounds(occupied);
  const flowRight = Math.max(0, ...topology.stepNodes.map(({ position, width }) => position.x + width));
  const impactX = topology.impactNodes[0]?.position.x;
  const bands = topology.bands.map(({ top, bottom, kind, left, right, title }) => ({
    kind: kind as typeof kind | "impact",
    name: title ?? bandNames[kind],
    box: {
      x: (left ?? 0) - 12, y: top - 25,
      width: kind === "data" ? (impactX ?? baseBounds.width + 24) - 4 : (right ?? flowRight) - (left ?? 0) + 24,
      height: bottom - top + 33,
    },
  }));
  const dataBand = bands.find(({ kind }) => kind === "data");
  if (dataBand && impactX !== undefined) {
    bands.push({
      kind: "impact", name: "下游影响",
      box: { ...dataBand.box, x: impactX - 12, width: baseBounds.width - impactX + 28 },
    });
  }
  for (const { box } of bands) occupied.push({ x: box.x + 12, y: box.y + 4, width: 65, height: 15 });
  const main = new Map(topology.path.map((key, index) => [key, index]));
  const parallelLanes = parallelTransitionLanes(topology.transitions.filter(edge => !topology.rails.has(edge.key)));
  const edges: CanvasEdge[] = [];
  const routedEdges: Rect[] = [];


  function addEdge(
    id: string,
    sourceId: string,
    targetId: string,
    data: NonNullable<CanvasEdge["data"]>,
  ) {
    const source = byId.get(sourceId);
    const target = byId.get(targetId);
    if (!source || !target) return;
    const handles = data.impactGutter !== undefined
      ? { sourceHandle: "right", targetHandle: "top-in" } as const
      : data.dataGutter !== undefined
        ? { sourceHandle: "right", targetHandle: "right-in" } as const
        : data.railY !== undefined && source.position.y === 0 && target.position.y === 0
          ? { sourceHandle: "top-out", targetHandle: "top-in" } as const
          : transitionHandles(source, target, data.railY !== undefined);
    routedEdges.push(edgeBounds(source, target, handles.sourceHandle, handles.targetHandle, data));
    edges.push({
      id,
      source: sourceId,
      target: targetId,
      type: "businessEdge",
      ...handles,
      markerEnd: {
        type: MarkerType.ArrowClosed,
        color: edgeColors[data.kind],
        width: data.kind === "data" ? 10 : 12,
        height: data.kind === "data" ? 10 : 12,
      },
      data,
    });
  }

  for (const edge of topology.transitions) {
    const source = byId.get(`step:${edge.from_step}`);
    const target = byId.get(`step:${edge.to_step}`);
    if (!source || !target) continue;
    const mainPosition = main.get(edge.from_step);
    const isMain =
      !feedbackTransition(edge) &&
      mainPosition !== undefined &&
      main.get(edge.to_step) === mainPosition + 1;
    const isFeedback = feedbackTransition(edge);
    const context = graphTransitionCondition(edge.condition);
    const arm = isMain && source.position.y !== target.position.y;
    const quiet = edge.kind === "next" && !(arm && context);
    const label = (edge.kind === "conditional" || arm) && context ? context : transitionNames[edge.kind];
    const railY = topology.rails.get(edge.key);
    const parallelLane = parallelLanes.get(edge.key);
    addEdge(
      `edge:${edge.key}`,
      source.id,
      target.id,
      {
        selectedBy: `edge:${edge.key}`,
        kind: isFeedback ? "feedback" : isMain ? "main" : "branch",
        caption: transitionCaption(label, quiet, source, target, occupied, railY, parallelLane),
        accessibleLabel: `查看连线 ${source.data.label}至${target.data.label}，${transitionNames[edge.kind]}${context ? `，${context}` : ""}`,
        railY,
        parallelLane,
        onActivate: () => activate("onSelectEdge", edge.key),
      },
    );
  }
  const gutters = new Map<number, number>();
  for (const { effect, position, width } of topology.effectNodes) {
    const target = `effect:${effect.key}`;
    const lane = gutters.get(position.x) ?? 0;
    gutters.set(position.x, lane + 1);
    addEdge(
      `data:${effect.key}`,
      `step:${effect.step_key}`,
      target,
      {
        selectedBy: target,
        kind: "data",
        dataGutter: position.x + width + 10 + (lane % 5) * 5,
      },
    );
  }
  for (const { impact, sourceEffectKeys } of topology.impactNodes) {
    const target = `impact:${impact.key}`;
    const source = sourceEffectKeys.length
      ? sourceEffectKeys.map((key) => `effect:${key}`)
      : [`step:${impact.source_step_key}`];
    for (const [index, sourceId] of source.entries()) {
      const origin = byId.get(sourceId);
      if (!origin) continue;
      addEdge(
        `influence:${impact.key}:${index}`,
        sourceId,
        target,
        {
          selectedBy: target,
          kind: impact.status === "needs_confirmation" ? "pending" : "impact",
          impactGutter: origin.position.x + (origin.width ?? 0) + 35 + (index % 4) * 4,
          impactLane: index % 4,
        },
      );
    }
  }
  const bounds = diagramBounds([...occupied, ...bands.map(({ box }) => box), ...routedEdges]);
  return { nodes, edges, bands, bounds, byId, path: topology.path };
}

const miniMapStyle = { width: 92, height: 42 };
function miniMapNodeColor(node: CanvasNode) {
  return node.data.kind === "main" ? "#95a3ed" : node.data.kind === "branch" ? "#dcbf8c" : "#abc5dc";
}

function focusedImpactEdges(edges: CanvasEdge[], selected: string) {
  const related = new Set([selected]);
  const transition = selected.startsWith("edge:") ? edges.find(({ id }) => id === selected) : undefined;
  if (transition) {
    related.add(transition.source);
    related.add(transition.target);
  }
  const viewingImpact = selected.startsWith("impact:");
  for (const { source, target, data } of edges) {
    if (viewingImpact && target === selected) related.add(source);
    if (!viewingImpact && data?.kind === "data" && related.has(source)) related.add(target);
  }
  return edges.filter(({ source, target, data }) => {
    switch (data?.kind) {
      case "data": return related.has(target);
      case "impact":
      case "pending": return viewingImpact ? target === selected : related.has(source);
      default: return true;
    }
  });
}

export default function BusinessGraphCanvas({
  scene,
  stepKey,
  edgeKey,
  impactKey,
  effectKey,
  showImpacts,
  readableStart = false,
  onSelectStep,
  onSelectEdge,
  onSelectImpact,
  onSelectEffect,
  restoreViewport,
  onViewportChange,
  onViewportChangeEnd,
  detailsContent,
  inPreview = false,
}: Props) {
  const flowId = useId().replace(/[^a-z0-9_-]/gi, "");
  const fullscreenTitle = useId();
  const fullscreenDetails = useId();
  const [toolbar, setToolbar] = useState<HTMLDivElement | null>(null);
  const [showAllConnections, setShowAllConnections] = useState(false);
  const [minimumZoom, setMinimumZoom] = useState(unfittedMinimumZoom);
  const [inlineHeight, setInlineHeight] = useState(0);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const fullscreen = inPreview || inlineHeight > 0;
  const [canvasContent] = useState(() => document.createElement("div"));
  const inlineHost = useRef<HTMLDivElement>(null);
  const fullscreenHost = useRef<HTMLDivElement>(null);
  const surface = useRef<HTMLDialogElement>(null);
  const closeFullscreenButton = useRef<HTMLButtonElement>(null);
  const detailsLauncher = useRef<HTMLButtonElement>(null);
  const detailsCollapse = useRef<HTMLButtonElement>(null);
  const focusAfterDetailsChange = useRef(false);
  const pane = useRef<HTMLDivElement>(null);
  const flow = useRef<ReactFlowInstance<CanvasNode, CanvasEdge> | null>(null);
  const priorFit = useRef<Viewport | null>(null);
  const fullscreenFit = useRef(inPreview);
  const inlineViewport = useRef<Viewport | null>(null);
  const savedViewport = useRef(usableViewport(restoreViewport, Number.MIN_VALUE) ? restoreViewport : undefined);
  const handlers = useRef({ onSelectStep, onSelectEdge, onSelectImpact, onSelectEffect, onViewportChange, onViewportChangeEnd });
  const attachInlineHost = useCallback((element: HTMLDivElement | null) => {
    inlineHost.current = element;
    if (element) element.append(canvasContent);
    else canvasContent.remove();
  }, [canvasContent]);
  useLayoutEffect(() => {
    handlers.current = { onSelectStep, onSelectEdge, onSelectImpact, onSelectEffect, onViewportChange, onViewportChangeEnd };
  });
  useLayoutEffect(() => {
    if (!fullscreen || !focusAfterDetailsChange.current) return;
    focusAfterDetailsChange.current = false;
    (detailsOpen ? detailsCollapse.current : detailsLauncher.current)?.focus({ preventScroll: true });
  }, [detailsOpen, fullscreen]);
  useLayoutEffect(() => {
    const dialog = surface.current;
    if (!fullscreen || !dialog) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") event.stopPropagation();
      keepModalFocus(event, dialog);
    };
    dialog.addEventListener("keydown", onKey);
    return () => dialog.removeEventListener("keydown", onKey);
  }, [fullscreen]);
  const activate = useCallback((handler: SelectionHandler, key: string) => {
    handlers.current[handler]?.(key);
    if (inPreview && window.innerWidth >= 760) setDetailsOpen(true);
  }, [inPreview]);
  const model = useMemo(() => buildCanvas(scene, showImpacts, activate), [scene, showImpacts, activate]);
  const { bands, bounds, path } = model;
  const initialViewport = useCallback((fit: Viewport, height: number) => {
    const saved = savedViewport.current;
    if (usableViewport(saved, fit.zoom * wheelFloorRatio)) return saved;
    const compactPreview = inPreview && (pane.current?.clientWidth ?? 0) < 760;
    const zoom = compactPreview ? 0.9 : 0.75;
    if (!(readableStart || compactPreview) || fit.zoom >= zoom) return fit;
    const start = model.byId.get(`step:${scene.start_step}`);
    if (!start) return fit;
    const box = nodeBounds(start);
    const center = (height - box.height * zoom) / 2;
    const top = readableStart && !inPreview ? Math.min(center, 80) : center;
    return { x: 20 - box.x * zoom, y: top - box.y * zoom, zoom };
  }, [model, readableStart, scene.start_step, inPreview]);
  const selectedId = edgeKey ? `edge:${edgeKey}` : effectKey ? `effect:${effectKey}`
    : impactKey ? `impact:${impactKey}` : `step:${stepKey}`;
  const { nodes, edges, upstream, downstream } = useMemo(() => {
    const visible = showImpacts && !showAllConnections ? focusedImpactEdges(model.edges, selectedId) : model.edges;
    const upstream = new Set<string>();
    const downstream = new Set<string>();
    for (const edge of visible) {
      if (edge.target === selectedId) upstream.add(edge.source);
      if (edge.source === selectedId) downstream.add(edge.target);
    }
    const focused = upstream.size + downstream.size > 0;
    const nodes = model.nodes.map((node): CanvasNode => {
      if (node.id === selectedId) return { ...node, selected: true };
      const neighbor = upstream.has(node.id) ? downstream.has(node.id) ? "both" : "upstream"
        : downstream.has(node.id) ? "downstream" : undefined;
      return neighbor ? { ...node, data: { ...node.data, neighbor } } : node;
    });
    const edges = visible.map((edge): CanvasEdge => {
      if (!edge.data) return edge;
      const direction = edge.target === selectedId ? "upstream" : edge.source === selectedId ? "downstream" : undefined;
      const selected = edge.data.selectedBy === selectedId;
      if (!focused && !selected) return edge;
      const color = direction ? directionColors[direction] : selected ? "#3045bc" : undefined;
      return {
        ...edge, selected,
        data: { ...edge.data, direction, muted: focused && !direction && !selected },
        zIndex: color ? 1 : 0,
        markerEnd: color && typeof edge.markerEnd === "object" ? { ...edge.markerEnd, color } : edge.markerEnd,
      };
    });
    return { nodes, edges, upstream, downstream };
  }, [model, selectedId, showImpacts, showAllConnections]);
  const rememberMove = useCallback((_: unknown, position: Viewport) => {
    if (!inlineViewport.current) handlers.current.onViewportChange?.(position);
  }, []);
  const endMove = useCallback((_: unknown, position: Viewport) => {
    if (inlineViewport.current) return;
    handlers.current.onViewportChange?.(position);
    handlers.current.onViewportChangeEnd?.();
  }, []);
  const activateEdge = useCallback((_: unknown, edge: CanvasEdge) => edge.data?.onActivate?.(), []);
  function openFullscreen() {
    const dialog = surface.current;
    const instance = flow.current;
    const height = inlineHost.current?.offsetHeight;
    if (!dialog || !instance || !height || !fullscreenHost.current || fullscreen) return;
    inlineViewport.current = instance.getViewport();
    setDetailsOpen(false);
    setInlineHeight(height);
    // Move the stable portal host so React Flow keeps one instance across both layouts.
    fullscreenHost.current.append(canvasContent);
    dialog.showModal();
  }
  function closeFullscreen() {
    const dialog = surface.current;
    if (!dialog || !fullscreen) return;
    dialog.close();
    inlineHost.current?.append(canvasContent);
    setInlineHeight(0);
  }
  function showDetails(open: boolean) {
    focusAfterDetailsChange.current = true;
    setDetailsOpen(open);
  }
  function locateSelection() {
    const instance = flow.current;
    const element = pane.current;
    if (!instance || !element) return;
    const edge = edgeKey && model.edges.find(row => row.id === `edge:${edgeKey}`);
    const target = model.byId.get(edge ? edge.target : selectedId)
      ?? model.byId.get(`step:${scene.start_step}`) ?? model.byId.get(`step:${path[0]}`);
    if (!target) return;
    const box = nodeBounds(target);
    const zoom = Math.max(1, instance.getZoom());
    const position = {
      x: element.clientWidth / 2 - (box.x + box.width / 2) * zoom,
      y: element.clientHeight / 2 - (box.y + box.height / 2) * zoom,
      zoom,
    };
    void instance.setViewport(position);
  }
  const { x: boundsX, y: boundsY, width: boundsWidth, height: boundsHeight } = bounds;
  function fitDiagram() {
    if (priorFit.current) void flow.current?.setViewport(priorFit.current);
  }
  useLayoutEffect(() => {
    const element = pane.current;
    if (!element) return;
    function updateFit() {
      if (!element || !element.clientWidth || !element.clientHeight) return;
      const fit = getViewportForBounds(
        { x: boundsX, y: boundsY, width: boundsWidth, height: boundsHeight },
        element.clientWidth, element.clientHeight, 0, fullscreen ? 1.35 : 0.96, 0.1,
      );
      const previous = priorFit.current;
      priorFit.current = fit;
      const floor = fit.zoom * wheelFloorRatio;
      setMinimumZoom(floor);
      const instance = flow.current;
      if (!instance) return;
      if (fullscreenFit.current !== fullscreen) {
        fullscreenFit.current = fullscreen;
        if (fullscreen) {
          void instance.setViewport(fit);
          closeFullscreenButton.current?.focus({ preventScroll: true });
        } else {
          const previousViewport = inlineViewport.current;
          inlineViewport.current = null;
          void instance.setViewport(previousViewport ?? fit);
          canvasContent.querySelector<HTMLButtonElement>(".business-graph-fullscreen-button")
            ?.focus({ preventScroll: true });
        }
        return;
      }
      if (!previous) {
        void instance.setViewport(initialViewport(fit, element.clientHeight));
        return;
      }
      const active = instance.getViewport();
      const wasFitted = Math.abs(active.zoom / previous.zoom - 1) < zoomPrecision &&
        Math.abs(active.x - previous.x) < 1 && Math.abs(active.y - previous.y) < 1;
      if (!usableViewport(active, floor) || wasFitted) void instance.setViewport(fit);
    }
    updateFit();
    const observer = new ResizeObserver(updateFit);
    observer.observe(element);
    return () => observer.disconnect();
  }, [boundsX, boundsY, boundsWidth, boundsHeight, fullscreen, initialViewport]);
  const floatingDetails = fullscreen && detailsContent && <GraphFullscreenDetails
    id={fullscreenDetails} content={detailsContent} hidden={!detailsOpen}
    collapseRef={detailsCollapse} onCollapse={() => showDetails(false)} />;
  if (!path.length) return <p>当前版本中没有可读取的流程步骤。</p>;

  return (
    <div
      className="business-graph-canvas"
      aria-label="业务流程节点画布"
      role="region"
      data-expanded={showImpacts}
    >
      <div ref={attachInlineHost} className={inPreview ? "business-graph-fullscreen-body" : undefined}
        style={inlineHeight ? { minHeight: inlineHeight } : undefined} />
      {inPreview ? floatingDetails : <dialog
        className="business-graph-canvas-surface"
        ref={surface}
        aria-labelledby={fullscreenTitle}
        onCancel={(event) => {
          event.preventDefault();
          event.stopPropagation();
          closeFullscreen();
        }}
      >
        <header className="business-graph-fullscreen-header">
          <h2 id={fullscreenTitle}>{scene.label} · 图谱全屏</h2>
          <button type="button" ref={closeFullscreenButton} onClick={closeFullscreen}>
            <X size={16} aria-hidden="true" />退出全屏
          </button>
        </header>
        <div className="business-graph-fullscreen-body" ref={fullscreenHost} />
        {floatingDetails}
      </dialog>}
      {createPortal(<>
        <div className="business-graph-canvas-key" aria-label="连线图例">
          {upstream.size > 0 && <span><i style={{ borderColor: directionColors.upstream }} />上游 {upstream.size}</span>}
          {downstream.size > 0 && <span><i style={{ borderColor: directionColors.downstream }} />下游 {downstream.size}</span>}
          <span>
            <i data-kind="main" />
            主干
          </span>
          <span>
            <i data-kind="branch" />
            条件分支
          </span>
          <span>
            <i data-kind="feedback" />
            回查或重试
          </span>
          {showImpacts && (
            <>
              <span>
                <i data-kind="impact" />
                数据与下游影响
              </span>
              <span>
                <i data-kind="pending" />
                待核实影响
              </span>
              <label className="business-graph-canvas-connections">
                <input type="checkbox" checked={showAllConnections}
                  onChange={(event) => setShowAllConnections(event.target.checked)} />显示全部影响连线
              </label>
            </>
          )}
        </div>
        <div className="business-graph-canvas-area">
          <div className="business-graph-canvas-pane" ref={pane}>
            <ReactFlow<CanvasNode, CanvasEdge>
              id={flowId}
              nodes={nodes}
              edges={edges}
              nodeTypes={nodeTypes}
              edgeTypes={edgeTypes}
              defaultViewport={savedViewport.current}
              onInit={(instance) => {
                flow.current = instance;
                const fit = priorFit.current;
                if (!fit) return;
                void instance.setViewport(initialViewport(fit, pane.current?.clientHeight ?? 0));
              }}
              minZoom={minimumZoom}
              maxZoom={maximumZoom}
              ariaLabelConfig={ariaLabelConfig}
              nodesDraggable={false}
              nodesConnectable={false}
              nodesFocusable={false}
              edgesReconnectable={false}
              edgesFocusable={false}
              disableKeyboardA11y
              deleteKeyCode={null}
              elementsSelectable={false}
              preventScrolling
              zoomOnScroll
              zoomOnDoubleClick={false}
              onEdgeClick={activateEdge}
              onMove={rememberMove}
              onMoveEnd={endMove}
            >
              <Background gap={18} size={1} color="#dce1ef" aria-hidden="true" />
              <ViewportPortal>
                <div className="business-graph-canvas-bands" aria-hidden="true">
                  {bands.map(({ name, kind, box }) => (
                    <div key={name} data-kind={kind} style={{ left: box.x, top: box.y, width: box.width, height: box.height }}>
                      <span>{name}</span>
                    </div>
                  ))}
                </div>
              </ViewportPortal>
              {toolbar &&
                createPortal(
                  <>
                    <Controls showInteractive={false} showFitView={false} orientation="horizontal">
                      <ControlButton className="business-graph-locate" onClick={locateSelection}
                        aria-label="定位选中项" title="居中并放大选中项，未选择时定位起点">
                        <LocateFixed size={15} aria-hidden="true" /><span>定位选中项</span>
                      </ControlButton>
                      <ControlButton className="react-flow__controls-fitview" onClick={() => fitDiagram()}
                        aria-label="显示完整画布" title="显示完整画布">
                        <Maximize size={15} aria-hidden="true" />
                      </ControlButton>
                      {!fullscreen && <ControlButton className="business-graph-fullscreen-button" onClick={openFullscreen}
                        aria-haspopup="dialog" aria-label="全屏查看" title="全屏查看">
                        <Expand size={15} aria-hidden="true" />
                      </ControlButton>}
                    </Controls>
                    {nodes.length > 6 && (
                      <MiniMap
                        style={miniMapStyle}
                        pannable
                        zoomable
                        bgColor="#fff"
                        maskColor="#e9edff"
                        maskStrokeColor="#8995c1"
                        maskStrokeWidth={1}
                        nodeColor={miniMapNodeColor}
                      />
                    )}
                  </>,
                  toolbar,
                )}
            </ReactFlow>
            {fullscreen && detailsContent && !detailsOpen && (
              <button type="button" ref={detailsLauncher} className="business-graph-details-launcher"
                aria-label="打开节点详情" title="打开节点详情"
                aria-controls={fullscreenDetails} aria-expanded={false} onClick={() => showDetails(true)}>
                <PanelRightOpen size={20} strokeWidth={1.75} aria-hidden="true" />
              </button>
            )}
          </div>
          <div className="business-graph-canvas-toolbar" ref={setToolbar} />
        </div>
      </>, canvasContent)}
      {!scene.terminal_steps.includes(path.at(-1) ?? "") && (
        <p className="business-graph-muted">
          当前可读取的主路径尚未到达结束点。
        </p>
      )}
    </div>
  );
}
