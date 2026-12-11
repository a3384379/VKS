import { spawn } from "node:child_process";
import { chmodSync, statSync } from "node:fs";
import { fileURLToPath } from "node:url";

const windows = process.platform === "win32";
const program = fileURLToPath(new URL(windows ? "./bin/vks-connect.exe" : "./bin/vks-connect", import.meta.url));
const mode = statSync(program).mode;
// Some desktop ZIP importers drop the executable bit.
if (!windows && !(mode & 0o100)) chmodSync(program, (mode & 0o777) | 0o100);

const server = spawn(program, ["mcp", "--library", "--host", "qoder"], {
  stdio: "inherit",
  windowsHide: true,
});
server.on("error", (error) => {
  process.stderr.write(`VKS connector: ${error.message}\n`);
  process.exitCode = 1;
});
server.on("exit", (code) => {
  process.exitCode = code ?? 1;
});
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => server.kill(signal));
