import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { posix } from "node:path";
import { createRequire } from "node:module";

// Micromark's browser decoder creates a DOM element at module load. Its
// standard Node/worker entry uses the same named entities without a DOM.
const decoder = "decode-named-character-reference";
const workerDecoder = createRequire(import.meta.url).resolve(decoder);

export default defineConfig(({ mode, command }) => ({
  // Dev shares optimized dependencies between the app and its workers.
  resolve: command === "serve" ? { alias: { [decoder]: workerDecoder } } : {},
  worker: {
    plugins: () => [
      {
        name: "studio-worker-markdown-decoder",
        enforce: "pre",
        resolveId(id) {
          if (id === decoder) return workerDecoder;
        },
      },
    ],
  },
  plugins: [
    react(),
    {
      name: "studio-local-diagram-frame",
      configureServer(server) {
        const frame = readFileSync(
          new URL("./diagram-frame.html", import.meta.url),
          "utf8",
        );
        const publicSources = new Set([
          "/src/diagram-frame.ts",
          ...["diagram-frame.ts", "diagram-policy.ts"].map(
            (name) =>
              "/@fs" +
              fileURLToPath(
                new URL(
                  "../../packages/markdown-runtime/src/" + name,
                  import.meta.url,
                ),
              ),
          ),
        ]);
        server.middlewares.use((request, response, next) => {
          let path: string;
          try {
            path = posix.normalize(
              decodeURIComponent(
                new URL(request.url || "/", "http://vks.invalid").pathname,
              ),
            );
          } catch {
            next();
            return;
          }
          const cachePath = server.config.cacheDir.replace(/\\/g, "/");
          if (
            publicSources.has(path) ||
            path.startsWith("/node_modules/.vite/") ||
            path.startsWith("/@fs" + cachePath + "/") ||
            path.startsWith("/@fs/" + cachePath + "/")
          )
            response.setHeader("Access-Control-Allow-Origin", "*");
          if (path === "/diagram-frame.html") {
            response.setHeader("Content-Type", "text/html; charset=utf-8");
            response.setHeader("X-Frame-Options", "SAMEORIGIN");
            response.end(frame);
            return;
          }
          next();
        });
      },
      configurePreviewServer(server) {
        // Opaque diagram frames load public build chunks with Origin: null.
        // Keep this header off proxied APIs and all private project resources.
        server.middlewares.use((request, response, next) => {
          try {
            const path = posix.normalize(
              decodeURIComponent(
                new URL(request.url || "/", "http://vks.invalid").pathname,
              ),
            );
            if (path.startsWith("/assets/"))
              response.setHeader("Access-Control-Allow-Origin", "*");
          } catch {
            // The normal router handles malformed paths.
          }
          next();
        });
      },
    },
  ],
  optimizeDeps: { include: ["lowlight", "mermaid", "@plantuml/core"] },
  build: {
    manifest: true,
    rollupOptions: {
      output: {
        // Keep the framework independent of changing application hashes and
        // avoid a separate network request for each shared icon.
        onlyExplicitManualChunks: true,
        manualChunks(id) {
          if (/\/node_modules\/(react|react-dom|scheduler|lucide-react)\//.test(id)
              || id.includes("commonjsHelpers.js") || id.includes("vite/preload-helper") || id.includes("vite/modulepreload-polyfill")) {
            return "studio-runtime";
          }
          if (/\/studio\/src\/(GraphFullscreenDetails|GraphDataChanges|graphEvolutionPath|businessGraphCanvasLayout)\.(css|tsx?)$/.test(id)
              || /\/studio\/src\/BusinessGraph(Canvas|View)\.css$/.test(id)) return "graph-shared";
          if (/\/studio\/src\/(TaskTiming|taskEstimate|dialogFocus)\.tsx?$/.test(id)
              || id.endsWith("/assistant-runtime/src/floating.ts")) return "studio-controls";
        },
      },
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        diagram: fileURLToPath(
          new URL("./diagram-frame.html", import.meta.url),
        ),
      },
    },
  },
  server: {
    fs: {
      deny: [".env", "**/.env*", "**/.git/**", "**/.vks/**", "*.{crt,pem,key}"],
    },
    proxy: {
      "/api": {
        target:
          loadEnv(mode, ".", "VKS_").VKS_DEV_API_TARGET ||
          "http://127.0.0.1:8014",
        changeOrigin: false,
      },
    },
  },
}));
