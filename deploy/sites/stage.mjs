import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { cp, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import { build } from "esbuild";

const destination = process.argv[2];
if (!destination || process.argv.length !== 3) {
  throw new Error("用法: node deploy/sites/stage.mjs <独立 Sites 源码目录>");
}
const checkout = resolve(destination);
const marker = resolve(checkout, ".openai/hosting.json");
const hosting = JSON.parse(await readFile(marker, "utf8"));
if (!hosting.project_id || hosting.static) throw new Error("需要已登记的 Worker Sites 目录");
if (!(hosting.capabilities ?? []).includes("mcp")) {
  hosting.capabilities = [...(hosting.capabilities ?? []), "mcp"];
  await writeFile(marker, JSON.stringify(hosting, null, 2) + "\n");
}

const built = new URL("../../apps/studio/dist/", import.meta.url);
const html = await readFile(new URL("index.html", built), "utf8");
const manifest = JSON.parse(await readFile(new URL(".vite/manifest.json", built), "utf8"));
const fingerprinted = /^\/assets\/[A-Za-z0-9_.-]+-(?:[A-Za-z0-9_-]{8}|[a-f0-9]{16})\.[A-Za-z0-9.]+$/;
const legacyViteAsset = /^\/assets\/[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8}\.(?:js|css|woff2?|ttf)$/;
const legacyRuntimeAsset = /^\/assets\/vks-(?:document-assistant-(?:shell-[a-f0-9]{16}\.html\.gz|mermaid-[a-f0-9]{16}\.js)|diagram-(?:mermaid|plantuml)-[a-f0-9]{16}\.js)$/;
const hostedMarker = '<meta name="vks-hosted-studio" content="1">';
const versionsPath = resolve(checkout, "studio-assets.json");
const assets = resolve(checkout, "client/assets");
const prior = await readFile(versionsPath, "utf8").then(JSON.parse).catch(async (error) => {
  if (error.code !== "ENOENT") throw error;
  // Older hosted builds have the Studio marker and their own static client tree.
  const entry = await readFile(resolve(checkout, "client/index.html"), "utf8").catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return "";
  });
  if (!entry.includes(hostedMarker)) return { current: [], previous: [] };
  const files = await readdir(assets, { withFileTypes: true }).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return [];
  });
  const current = files.filter((file) => file.isFile()).map((file) => "/assets/" + file.name)
    .filter((path) => legacyViteAsset.test(path) || legacyRuntimeAsset.test(path)).sort();
  return { current, previous: [] };
});
const viteAssets = Object.values(manifest).flatMap(({ file, css = [], assets = [] }) => [file, ...css, ...assets])
  .map((file) => "/" + file).filter((path) => fingerprinted.test(path));
// Vite emits new Worker(new URL(...)) bundles outside its main manifest.
// Keep their hashed URLs for tabs still running the previous Studio build.
for (const file of await readdir(new URL("assets/", built), { withFileTypes: true })) {
  if (file.isFile() && /\.worker-[A-Za-z0-9_-]{8}\.js$/.test(file.name)) viteAssets.push("/assets/" + file.name);
}
const mermaid = await readFile(new URL("../../packages/handbook-template/standalone/mermaid.js", import.meta.url));
const assetName = (kind, bytes, suffix) =>
  `vks-document-assistant-${kind}-${createHash("sha256").update(bytes).digest("hex").slice(0, 16)}.${suffix}`;
const mermaidFile = assetName("mermaid", mermaid, "js");
const renderer = fileURLToPath(new URL("../../services/api/vks_api/document_assistant.py", import.meta.url));
const shell = gzipSync(execFileSync(process.env.VKS_BUILD_PYTHON || "python3", [
  "-c",
  "import runpy, sys; sys.stdout.buffer.write(runpy.run_path(sys.argv[1])['assistant_html'](sys.argv[2]).encode('utf-8'))",
  renderer,
  "/assets/" + mermaidFile,
]));
const shellFile = assetName("shell", shell, "html.gz");
await mkdir(assets, { recursive: true });
await writeFile(resolve(assets, mermaidFile), mermaid);
await writeFile(resolve(assets, shellFile), shell);
const diagramMeta = await Promise.all(["mermaid", "plantuml"].map(async (kind) => {
  const { outputFiles } = await build({
    entryPoints: [fileURLToPath(new URL("../../packages/markdown-runtime/src/diagram-frame.ts", import.meta.url))],
    bundle: true,
    minify: true,
    format: "iife",
    platform: "browser",
    target: "es2022",
    define: {
      __VKS_DIAGRAM_ENGINE__: JSON.stringify(kind),
      "import.meta.url": "location.href",
    },
    write: false,
  });
  const script = outputFiles[0].contents;
  const file = `vks-diagram-${kind}-${createHash("sha256").update(script).digest("hex").slice(0, 16)}.js`;
  await writeFile(resolve(assets, file), script);
  return { file, meta: `<meta name="vks-diagram-${kind}" content="/assets/${file}">` };
}));
const runtimeAssets = [mermaidFile, shellFile, ...diagramMeta.map(({ file }) => file)].map((file) => "/assets/" + file);
const current = [...new Set([...viteAssets, ...runtimeAssets])].sort();
const kept = JSON.stringify(current) === JSON.stringify(prior.current) ? prior.previous : prior.current;
const previous = kept.filter((path) => fingerprinted.test(path) && !current.includes(path));
const keep = new Set([...current, ...previous]);
// Keep one previous generation for tabs that still hold its entry HTML.
await Promise.all((await readdir(assets)).filter((file) => !keep.has("/assets/" + file))
  .map((file) => rm(resolve(assets, file), { recursive: true, force: true })));
await cp(fileURLToPath(new URL("assets/", built)), assets, { recursive: true });
await writeFile(versionsPath, JSON.stringify({ current, previous }, null, 2) + "\n");
await cp(new URL("diagram-frame.html", built), resolve(checkout, "client/diagram-frame.html"));
await writeFile(
  resolve(checkout, "client/index.html"),
  html.replace("</head>", `${hostedMarker}<meta name="vks-document-assistant" content="/assets/${shellFile}">${diagramMeta.map(({ meta }) => meta).join("")}</head>`),
);
for (const item of ["worker.mjs", "build.mjs", "studio-cache.js"]) {
  await cp(new URL(item, import.meta.url), resolve(checkout, item));
}
await writeFile(resolve(checkout, "package.json"), JSON.stringify({
  name: "vks-studio-sites", private: true, type: "module",
  scripts: { build: "node build.mjs" },
}, null, 2) + "\n");
await writeFile(resolve(checkout, ".gitignore"), "dist/\n.env*\n");
