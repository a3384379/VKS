import type {
  GraphEffect,
  GraphImpact,
  GraphScenario,
  GraphStep,
  GraphTransition,
} from "./businessGraph";

export const canvasNodeWidth = 168;
export const canvasNodeHeight = 64;
export const canvasColumnGap = 68;
const flowRowGap = 58;
const dataBandGap = 44;
const dataRowGap = 26;

type GridPosition = { column: number; row: number };
export type CanvasNodePosition = { x: number; y: number };
type GridGeometry = { grid: GridPosition; height: number };
type CanvasBand = { kind: "main" | "branch" | "data"; top: number; bottom: number; left?: number; right?: number; title?: string };

function characterWidth(character: string, fontSize: number) {
  if (/\s/u.test(character)) return fontSize * 0.35;
  if (/^[ilI.,'`!]$/u.test(character)) return fontSize * 0.4;
  if (/^[MW@%]$/u.test(character)) return fontSize * 0.98;
  if (/^[\x00-\x7f]$/u.test(character)) return fontSize * 0.72;
  return fontSize;
}

// The same conservative measurement works before the browser has loaded a
// font and when exporting the graph. Keep words together when they fit.
export function canvasWrappedLines(value: string, maxWidth: number, fontSize: number) {
  const words = value.trim().match(/[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*|\s+|./gu) ?? [];
  const lines = [];
  let line = "";
  let width = 0;
  for (const word of words) {
    const token = /^\s+$/u.test(word) ? " " : word;
    const tokenWidth = Array.from(token, (character) => characterWidth(character, fontSize))
      .reduce((total, character) => total + character, 0);
    if (line && token !== " " && width + tokenWidth > maxWidth) {
      lines.push(line.trimEnd());
      line = "";
      width = 0;
    }
    for (const character of token) {
      const measured = characterWidth(character, fontSize);
      if (line && width + measured > maxWidth) {
        lines.push(line.trimEnd());
        line = "";
        width = 0;
      }
      if (line || character !== " ") {
        line += character;
        width += measured;
      }
    }
  }
  if (line) lines.push(line.trimEnd());
  return lines;
}

function textHeight(label: string, eyebrow: string, pending = false) {
  const textWidth = canvasNodeWidth - 29;
  const titleLines = Math.max(1, canvasWrappedLines(label, textWidth, 15).length);
  const metaLines = Math.max(1, canvasWrappedLines(eyebrow, textWidth - 17 - (pending ? 36 : 0), 11).length);
  return Math.max(canvasNodeHeight, 26 + titleLines * 20 + metaLines * 15);
}

export const feedbackTransition = (transition: GraphTransition) =>
  transition.kind === "check" || transition.kind === "retry";

export function parallelTransitionLanes(transitions: GraphTransition[]) {
  const groups = new Map<string, string[]>();
  for (const edge of transitions) {
    const pair = `${edge.from_step}\0${edge.to_step}`;
    if (!groups.has(pair)) groups.set(pair, []);
    groups.get(pair)?.push(edge.key);
  }
  const lanes = new Map<string, number>();
  for (const group of groups.values()) {
    if (group.length < 2) continue;
    for (const [index, key] of group.entries())
      lanes.set(key, index - (group.length - 1) / 2);
  }
  return lanes;
}

function mainSteps(
  scene: GraphScenario,
  byKey: Map<string, GraphStep>,
  transitions: GraphTransition[],
) {
  const forwardPairs = new Set(transitions.filter((edge) => !feedbackTransition(edge))
    .map((edge) => `${edge.from_step}\0${edge.to_step}`));
  const path: string[] = [];
  for (const step of scene.main_path) {
    if (!byKey.has(step)) break;
    const previous = path.at(-1);
    if (
      previous
        ? !forwardPairs.has(`${previous}\0${step}`)
        : step !== scene.start_step
    )
      break;
    path.push(step);
  }
  return path;
}

function stepLayout(path: string[], transitions: GraphTransition[]) {
  const positions = new Map<string, GridPosition>(
    path.map((key, column) => [key, { column, row: 0 }]),
  );
  const rows = new Map<number, Set<number>>();
  const outgoing = new Map<string, GraphTransition[]>();
  for (const edge of transitions) {
    if (!outgoing.has(edge.from_step)) outgoing.set(edge.from_step, []);
    outgoing.get(edge.from_step)?.push(edge);
  }

  function addBranches(start: string[], includeFeedback: boolean) {
    const queue = [...start];
    for (let index = 0; index < queue.length; index++) {
      const from = queue[index];
      const origin = positions.get(from);
      if (!origin) continue;
      for (const edge of outgoing.get(from) ?? []) {
        if (
          (!includeFeedback && feedbackTransition(edge)) ||
          positions.has(edge.to_step)
        )
          continue;
        const column = origin.column + 1;
        const occupied = rows.get(column) ?? new Set<number>();
        let row = Math.max(1, origin.row);
        while (occupied.has(row)) row++;
        positions.set(edge.to_step, { column, row });
        occupied.add(row);
        rows.set(column, occupied);
        queue.push(edge.to_step);
      }
    }
  }
  addBranches(path, false);
  addBranches([...positions.keys()], true);
  return positions;
}

// Keep the persisted main path. A forward shortcut raises only the steps it
// skips, leaving its endpoints on the shared horizontal baseline.
function splitPath(path: string[], transitions: GraphTransition[], positions: Map<string, GridPosition>) {
  const index = new Map(path.map((key, i) => [key, i]));
  const spans = transitions.flatMap(edge => {
    const start = index.get(edge.from_step), end = index.get(edge.to_step);
    return start !== undefined && end !== undefined && end > start + 1 && !feedbackTransition(edge)
      ? [{ start, end }] : [];
  });
  const raised = new Set<number>();
  for (const { start, end } of spans) {
    for (let i = start + 1; i < end; i++) raised.add(i);
  }
  // Interleaved or nested shortcuts use the outer routing lanes instead.
  for (const { start, end } of spans) {
    raised.delete(start);
    raised.delete(end);
  }
  if (raised.size) {
    for (const grid of positions.values()) {
      if (grid.row || !raised.has(grid.column)) grid.row++;
    }
  }
  return { baseline: raised.size ? 1 : 0, spans };
}

function flowRoutes(transitions: GraphTransition[], positions: Map<string, GridPosition>, tops: number[]) {
  const rails = new Map<string, number>();
  const lanes: [number, number][][] = [];
  for (const edge of transitions) {
    const a = positions.get(edge.from_step), b = positions.get(edge.to_step);
    if (!a || !b) continue;
    const delta = b.column - a.column;
    if (delta === 1) continue;
    if (delta > 1 && a.row === b.row && ![...positions.values()].some(p =>
      p.row === a.row && p.column > a.column && p.column < b.column)) continue;
    if (!delta && Math.abs(a.row - b.row) === 1 && !feedbackTransition(edge)) continue;
    const left = Math.min(a.column, b.column), right = Math.max(a.column, b.column);
    let lane = 0;
    while (lanes[lane]?.some(([x,y]) => x <= right && y >= left)) lane++;
    (lanes[lane] ??= []).push([left, right]);
    rails.set(edge.key, tops[0] - 49 - lane * 32);
  }
  return rails;
}

function reserveRow(
  rows: Map<number, number>,
  column: number,
  firstRow: number,
): GridPosition {
  const row = (rows.get(column) ?? firstRow - 1) + 1;
  rows.set(column, row);
  return { column, row };
}

export function layoutBusinessGraph(
  scene: GraphScenario,
  showImpacts: boolean,
) {
  const stepByKey = new Map(scene.steps.map((step) => [step.key, step]));
  const transitions = scene.transitions.filter(
    (edge) => stepByKey.has(edge.from_step) && stepByKey.has(edge.to_step),
  );
  const path = mainSteps(scene, stepByKey, transitions);
  const stepPositions = stepLayout(path, transitions);
  const { baseline, spans } = splitPath(path, transitions, stepPositions);
  const main = new Set(path);
  const modules = new Map(scene.modules?.map((module) => [module.key, module.label]));
  const stepNodes = scene.steps.flatMap((step) => {
    const grid = stepPositions.get(step.key);
    if (!grid) return [];
    const primary = main.has(step.key);
    const eyebrow = modules.get(step.module_key) || (primary ? "主干" : "分支");
    return [{ step, grid, main: primary, height: textHeight(step.label ?? "", eyebrow) }];
  });
  const effectPositions = new Map<string, GridPosition>();
  const effectRows = new Map<number, number>();
  const effectNodes: (GridGeometry & {
    effect: GraphEffect;
    label: string;
  })[] = [];
  const objects = new Map(
    scene.data_objects.map((object) => [object.key, object.label]),
  );
  const lastFlowRow = Math.max(0, ...stepNodes.map(({ grid }) => grid.row));
  const dataRow = lastFlowRow + 1;
  if (showImpacts) {
    for (const effect of scene.effects) {
      const step = stepPositions.get(effect.step_key);
      const label = effect.display_label || objects.get(effect.object_key);
      if (!step || !label) continue;
      const grid = reserveRow(effectRows, step.column, dataRow);
      effectPositions.set(effect.key, grid);
      effectNodes.push({ effect, grid, label, height: textHeight(label, "新增 · 数据变化") });
    }
  }
  const impactColumn = Math.max(0, ...stepNodes.map(({ grid }) => grid.column)) + 1;
  const impactRows = new Set<number>();
  const impactNodes: (GridGeometry & {
    impact: GraphImpact;
    sourceEffectKeys: string[];
  })[] = [];
  if (showImpacts) {
    for (const impact of scene.impacts ?? []) {
      const step = stepPositions.get(impact.source_step_key);
      const sourceEffectKeys = impact.source_effect_keys;
      const impactSources = sourceEffectKeys.flatMap(
        (key) => effectPositions.get(key) ?? [],
      );
      if (
        !step ||
        impact.scenario_key !== scene.key ||
        impactSources.length !== sourceEffectKeys.length
      )
        continue;
      let row = Math.max(dataRow, ...impactSources.map((source) => source.row));
      while (impactRows.has(row)) row++;
      impactRows.add(row);
      impactNodes.push({
        impact,
        grid: { column: impactColumn, row },
        height: textHeight(impact.label ?? "", impact.target_label ?? "", impact.status === "needs_confirmation"),
        sourceEffectKeys,
      });
    }
  }
  const rowHeights: number[] = [];
  for (const { grid, height } of [...stepNodes, ...effectNodes, ...impactNodes]) {
    rowHeights[grid.row] = Math.max(rowHeights[grid.row] ?? 0, height);
  }
  const tops: number[] = [];
  let nextTop = 0;
  for (const [row, height] of rowHeights.entries()) {
    tops[row] = nextTop;
    const gap = row < lastFlowRow ? flowRowGap : row === lastFlowRow ? dataBandGap : dataRowGap;
    nextTop += height + gap;
  }
  const bands: CanvasBand[] = [];
  const addBand = (kind: CanvasBand["kind"], first: number, last: number) => {
    if (last >= first) bands.push({ kind, top: tops[first], bottom: tops[last] + rowHeights[last] });
  };
  // Segment long paths at module changes without splitting a decision from its merge.
  const cuts = path.length ? [0] : [];
  let start = 0;
  while (path.length - start > 6) {
    const candidates = path.map((_, i) => i).filter(i => i >= start + 3 && i <= path.length - 2 &&
      !spans.some(span => span.start < i && i <= span.end));
    if (!candidates.length) break;
    const change = candidates.find(i => i <= start + 5 &&
      stepByKey.get(path[i - 1])?.module_key !== stepByKey.get(path[i])?.module_key);
    start = change ?? candidates.find(i => i >= start + 4) ?? candidates[0];
    cuts.push(start);
  }
  if (cuts.length === 1) addBand("main", 0, baseline);
  else cuts.forEach((begin, i) => {
    const end = cuts[i + 1] ?? path.length;
    const first = Math.min(...path.slice(begin, end).map(key => stepPositions.get(key)!.row));
    bands.push({ kind: "main", top: tops[first], bottom: tops[baseline] + rowHeights[baseline],
      left: begin * (canvasNodeWidth + canvasColumnGap),
      right: end * (canvasNodeWidth + canvasColumnGap) - canvasColumnGap,
      title: `主流程 · ${begin + 1}–${end}` });
  });
  const branches = stepNodes.filter(node => !node.main);
  if (branches.length) {
    const columns = branches.map(node => node.grid.column);
    bands.push({ kind: "branch", top: tops[baseline + 1], bottom: tops[lastFlowRow] + rowHeights[lastFlowRow],
      left: Math.min(...columns) * (canvasNodeWidth + canvasColumnGap),
      right: Math.max(...columns) * (canvasNodeWidth + canvasColumnGap) + canvasNodeWidth });
  }
  addBand("data", dataRow, rowHeights.length - 1);

  function pixelGeometry({ grid }: GridGeometry) {
    return {
      position: { x: grid.column * (canvasNodeWidth + canvasColumnGap), y: tops[grid.row] },
      width: canvasNodeWidth,
      height: rowHeights[grid.row],
    };
  }

  return {
    path,
    rails: flowRoutes(transitions, stepPositions, tops),
    bands,
    stepNodes: stepNodes.map(({ step, main, ...geometry }) => ({ step, main, ...pixelGeometry(geometry) })),
    transitions: transitions.filter(
      (edge) =>
        stepPositions.has(edge.from_step) && stepPositions.has(edge.to_step),
    ),
    effectNodes: effectNodes.map(({ effect, label, ...geometry }) => ({ effect, label, ...pixelGeometry(geometry) })),
    impactNodes: impactNodes.map(({ impact, sourceEffectKeys, ...geometry }) => ({ impact, sourceEffectKeys, ...pixelGeometry(geometry) })),
  };
}
