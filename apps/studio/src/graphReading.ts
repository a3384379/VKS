import type { GraphStep, GraphEvidence, GraphScenario } from "./businessGraph";
import { isGraphTable, isTableRow } from "./graphExcerptSyntax";

export type ReadingNote = NonNullable<GraphStep["knowledge"]>[number];
export const readingLabels = {
  purpose: "用途", precondition: "前置条件", rule: "业务规则", input: "输入", output: "输出",
  exception: "异常处理", permission: "权限约束", idempotency: "防重复约束",
};

function plain(text: string) {
  // Keep numbers, operators, version identifiers and internal whitespace.
  return text.replaceAll("\r\n", "\n").trim().replace(/。$/, "");
}
function table(text: string) {
  return isGraphTable(text) || isTableRow(text) || /^\s*:?[-]+:?\s*\|\s*:?[-]+/m.test(text);
}
// Build a fresh reading view from the authorized, manually adjusted step.
// Neither the source rows nor their links participate in a write here.
export function graphReading(step: GraphStep, sources: ReadonlyMap<string, GraphEvidence>, scene?: GraphScenario) {
  const notes = step.knowledge ?? [];
  const unique = new Map<string, ReadingNote>();
  const lines = new Set(step.action.split("\n").map(plain));
  const tables = new Set<string>();
  const prefixes = new Set<string>();
  function tableKey(item: ReadingNote, body: string) {
    const src = sources.get(item.evidence_key);
    return JSON.stringify([src?.document_revision_id, src?.section_revision_id, item.kind, item.condition, body]);
  }
  for (const item of notes) {
    if (!sources.has(item.evidence_key) || !isGraphTable(item.text)) continue;
    const rows = plain(item.text).split("\n");
    // Previous scans saved a growing prefix of the same table after each row.
    for (let i = rows.length - 1; i >= 3 && isTableRow(rows[i]); i--) {
      prefixes.add(tableKey(item, rows.slice(0, i).join("\n").trimEnd()));
    }
  }
  let duplicates = 0;
  for (const item of notes) {
    const body = plain(item.text);
    const key = JSON.stringify([item.kind, plain(item.condition ?? ""), body]);
    if ((!item.condition && lines.has(body)) || unique.has(key) ||
        (isGraphTable(body) && sources.has(item.evidence_key) && prefixes.has(tableKey(item, body)))) {
      duplicates++;
      continue;
    }
    unique.set(key, item);
    if (table(body)) tables.add(key);
  }
  const ranked = [], archive: ReadingNote[] = [];
  for (const [key, item] of unique) {
    const source = sources.get(item.evidence_key);
    const automatic = item.evidence_key.startsWith("evolution-");
    const score = automatic ? 0 : 1;
    const raw = item.text.trim();
    if (tables.has(key) || raw.length > 220 || (item.condition?.length ?? 0) > 160 ||
        /^(?:[-*] )?(?:待.{0,5}确认|待核实|TODO|如何|为什么)|[？?]$|file:\/\//iu.test(raw) ||
        (automatic && (!source || step.label.length < 3 || !raw.includes(step.label) || plain(step.label) === plain(raw) || raw.includes("\n")))) {
      archive.push(item);
    } else {
      ranked.push({ item, score });
    }
  }
  // Bound the initial reading surface only. Every other fact remains expandable.
  const groups = new Map<ReadingNote["kind"], ReadingNote[]>();
  let shown = 0;
  for (const { item } of ranked.sort((a,b) => b.score - a.score)) {
    const group = groups.get(item.kind) ?? [];
    if (shown >= 6 || group.length >= 3) {
      archive.push(item);
      continue;
    }
    group.push(item);
    groups.set(item.kind, group);
    shown++;
  }
  const sections = new Map<string, ReadingNote[]>();
  for (const item of archive) {
    const source = sources.get(item.evidence_key);
    const name = source ? [source.document_label, source.label].filter(Boolean).join(" · ") : "";
    const label = name || readingLabels[item.kind];
    const group = sections.get(label) ?? [];
    group.push(item);
    sections.set(label, group);
  }
  const routes = new Set<string>();
  if (scene) {
    for (const edge of scene.transitions) {
      if (edge.from_step !== step.key) continue;
      const target = scene.steps.find(x => x.key === edge.to_step);
      if (!target) continue;
      const route = [edge.condition, target.label].filter(Boolean).join(" → ");
      if (route && !lines.has(plain(route))) routes.add(route);
    }
  }
  return {
    routes: [...routes],
    groups: [...groups].map(([kind, items]) => ({ label: readingLabels[kind], items })),
    sections: [...sections].map(([label, items]) => ({ label, items })),
    shown, duplicates, tables: tables.size, archived: archive.length, total: notes.length,
    audit: `原有 ${notes.length} 条 · 正文补充 ${shown} 条 · 合并重复 ${duplicates} 条 · 表格及摘行 ${tables.size} 条。以下按来源保留，适用范围请核对原文。`,
    summary: `查看详细规则与原文（${archive.length}）`,
  };
}
