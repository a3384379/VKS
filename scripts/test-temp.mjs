import { accessSync, constants, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";

let configured = process.env.VKS_TEST_TMPDIR;
if (configured === undefined && process.platform === "darwin") {
  const settings = join(homedir(), "Library/Application Support/VKS/test-tmpdir");
  try {
    configured = readFileSync(settings, "utf8").trim();
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
}

if (configured !== undefined) {
  try {
    if (!isAbsolute(configured) || !statSync(configured).isDirectory()) {
      throw new Error("An existing absolute directory is required.");
    }
    accessSync(configured, constants.W_OK | constants.X_OK);
  } catch (error) {
    throw new Error(`VKS test scratch directory is unavailable: ${JSON.stringify(configured)}`, {
      cause: error,
    });
  }

  for (const name of ["TMPDIR", "TMP", "TEMP"]) {
    process.env[name] = configured;
  }
}
