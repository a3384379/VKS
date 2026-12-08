import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";

const entry = await readFile("client/index.html", "utf8");
if (!entry.includes('<meta name="vks-hosted-studio" content="1">')) {
  throw new Error("Studio Site 缺少托管入口标记，请用 deploy/sites/stage.mjs 重新准备站点构建。");
}

const { current, previous } = JSON.parse(await readFile("studio-assets.json", "utf8"));
await mkdir("dist/server", { recursive: true });
await rm("dist/client", { recursive: true, force: true });
await cp("client", "dist/client", { recursive: true });
await cp("worker.mjs", "dist/server/worker.mjs");
await writeFile(
  "dist/server/index.js",
  `import { createStudioWorker } from "./worker.mjs";\nexport default createStudioWorker(${JSON.stringify([...current, ...previous])});\n`,
);
await writeFile(
  "dist/server/wrangler.json",
  JSON.stringify({
    main: "index.js",
    compatibility_date: "2026-07-01",
    assets: { directory: "../client", binding: "ASSETS", run_worker_first: true },
  }) + "\n",
);
