import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";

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
