// Read-only. Pipe authorized [graph_key, scenario] JSON lines from an isolated
// Studio snapshot into stdin. Keep stdout private: it contains business text.
// No database connection, model calls, original document bodies or write mode.
import { build } from "esbuild";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";
import { once } from "node:events";

const { outputFiles } = await build({
  entryPoints: [
    fileURLToPath(
      new URL("../apps/studio/src/graphReading.ts", import.meta.url),
    ),
  ],
  bundle: true,
  write: false,
  platform: "node",
  format: "esm",
});
const { graphReading } = await import(
  "data:text/javascript;base64," +
    Buffer.from(outputFiles[0].contents).toString("base64")
);

const counts = {
  scenes: 0,
  steps: 0,
  total: 0,
  duplicates: 0,
  shown: 0,
  archived: 0,
  tables: 0,
};
for await (const line of createInterface({
  input: process.stdin,
  crlfDelay: Infinity,
})) {
  if (!line.trim()) continue;
  const [graph, scene] = JSON.parse(line);
  const sources = new Map(scene.evidence.map((source) => [source.key, source]));
  counts.scenes++;
  for (const step of scene.steps) {
    const plan = graphReading(step, sources, scene);
    counts.steps++;
    for (const field of [
      "total",
      "duplicates",
      "shown",
      "archived",
      "tables",
    ]) {
      counts[field] += plan[field];
    }
    const preview = {
      graph,
      scenario: scene.key,
      scenarioLabel: scene.label,
      step: step.key,
      label: step.label,
      action: step.action,
      audit: plan.audit,
      routes: plan.routes,
      groups: plan.groups,
      folded: plan.sections.map(({ label, items }) => ({
        label,
        count: items.length,
      })),
    };
    if (!process.stdout.write(JSON.stringify(preview) + "\n"))
      await once(process.stdout, "drain");
  }
}
console.error(JSON.stringify(counts));
