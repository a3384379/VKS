import { htmlTransportBytes } from "./handbookLimits";
import { sha256 } from "../../web/src/api";

export function directoryProgress(
  state: {
    scan?: boolean;
    next_check?: string;
    checked?: string;
    applied?: string;
    pending?: number;
    original_pending?: boolean;
  },
  online: boolean,
  now = Date.now(),
) {
  const next = Date.parse(state.next_check || "");
  const due = state.scan || (Number.isFinite(next) && next <= now);
  const schedule = due
    ? online ? "已到检查时间，等待设备检查" : "等待原设备重新连接后补查"
    : next > now ? "尚未到检查时间" : "";
  const result = state.pending
    ? "已比对，尚有变更未应用"
    : state.original_pending
      ? "正文已同步，原始文件待同步"
      : state.applied && (!state.checked || Date.parse(state.applied) >= Date.parse(state.checked))
        ? "资料已入库"
        : state.checked && state.pending === 0 ? "最近检查无待同步变更" : "";
  return [result, schedule].filter(Boolean).join(" · ");
}

export type Settings = {
  name: string;
  recursive: boolean;
  text: boolean;
  images: boolean;
  exclude: string;
  file_mb: number;
  batch_mb: number;
  html_mb: number;
  schedule: "manual" | "interval" | "daily" | "weekly" | "monthly" | "watch";
  minutes: number;
  daily: string;
  weekday: number;
  monthday: number;
  automatic: boolean;
};
export const defaults: Settings = {
  name: "",
  recursive: true,
  text: false,
  images: true,
  exclude: "归档,草稿",
  file_mb: 8,
  batch_mb: 32,
  html_mb: 80,
  schedule: "watch",
  minutes: 15,
  daily: "09:00",
  weekday: 1,
  monthday: 1,
  automatic: true,
};
export type Entry = { path: string; file: File };
export type ReadHandle = {
  queryPermission?(options: { mode: "read" }): Promise<PermissionState>;
  requestPermission?(options: { mode: "read" }): Promise<PermissionState>;
  name: string;
};
export type HtmlHandle = ReadHandle & { getFile(): Promise<File> };
export type Folder = ReadHandle & {
  values(): AsyncIterable<
    ({ kind: "directory" } & Folder) | { kind: "file"; name: string; getFile(): Promise<File> }
  >;
};
export type Batch = { items: Entry[]; ignored: Record<string, number>; size: number };
const mb = 1048576;
export function exclusion(path: string, settings: Settings, folder = false) {
  const parts = path.split("/");
  const excluded = new Set([
    "node_modules",
    "dist",
    "build",
    "__macosx",
    "credentials",
    "secrets",
    ...settings.exclude
      .toLowerCase()
      .split(",")
      .map((x) => x.trim()),
  ]);
  if (path.length > 512 || /[\\:\x00-\x1f]/.test(path) || parts.some((x) => !x || /^[.~]/.test(x)))
    return "隐藏或无效路径";
  if (!settings.recursive && (folder || parts.length > 1)) return "子目录";
  if (parts.some((x) => excluded.has(x.toLowerCase()))) return "排除规则";
  if (
    folder ||
    /\.(md|markdown)$/i.test(path) ||
    (settings.text && /\.txt$/i.test(path)) ||
    (settings.images && /\.(png|gif|jpe?g|webp)$/i.test(path))
  )
    return "";
  return "其他格式";
}

export async function collect(
  input: File[] | Folder,
  settings: Settings,
  signal?: AbortSignal,
): Promise<Batch> {
  const items: Entry[] = [],
    ignored: Record<string, number> = {};
  const paths = new Set<string>();
  let size = 0,
    count = 0;
  function skip(reason: string) {
    ignored[reason] = (ignored[reason] || 0) + 1;
  }
  function include(name: string, file: File) {
    const path = name.normalize();
    const reason = exclusion(path, settings);
    if (reason) return skip(reason);
    if (!file.size) return skip("空文件");
    if (file.size > settings.file_mb * mb) return skip("超过单文件上限");
    if (paths.has(path.toLowerCase())) throw new Error("存在重名文件，请分别选择或调整路径。");
    paths.add(path.toLowerCase());
    size += file.size;
    if (size > settings.batch_mb * mb || items.length >= 5000)
      throw new Error("文件超出单批上限，请缩小读取范围。");
    items.push({ path, file });
  }
  async function walk(dir: Folder, prefix = "") {
    for await (const handle of dir.values()) {
      signal?.throwIfAborted();
      if (++count > 20000) throw new Error("目录过大，请缩小读取范围。");
      const path = prefix + handle.name;
      const reason = exclusion(path, settings, handle.kind === "directory");
      if (reason) skip(reason);
      else if (handle.kind === "directory") await walk(handle, path + "/");
      else include(path, await handle.getFile());
    }
  }
  if (!Array.isArray(input)) await walk(input);
  else
    for (const file of input) {
      if (!file.webkitRelativePath && /\.zip$/i.test(file.name)) {
        if (file.size > 80 * mb) throw new Error("ZIP 超过 80 MiB。");
        const { Unzip, UnzipInflate } = await import("fflate");
        let total = 0,
          pending = 0;
        const archive = new Unzip((entry) => {
          if (++count > 5000) throw new Error("压缩包文件过多。");
          if (entry.name.endsWith("/")) return;
          const reason = exclusion(entry.name, settings);
          if (reason) return skip(reason);
          pending++;
          const buffers: ArrayBuffer[] = [];
          entry.ondata = (error, chunk, done) => {
            if (error) throw new Error("ZIP 解压失败，请检查文件。");
            total += chunk.length;
            if (total > 80 * mb) throw new Error("ZIP 展开后超过 80 MiB。");
            buffers.push(chunk.slice().buffer);
            if (done) {
              pending--;
              include(entry.name, new File(buffers, entry.name.split("/").pop()!));
            }
          };
          entry.start();
        });
        archive.register(UnzipInflate);
        const raw = new Uint8Array(await file.arrayBuffer());
        for (let i = 0; i < raw.length; i += 8192)
          archive.push(raw.subarray(i, i + 8192), i + 8192 >= raw.length);
        if (pending) throw new Error("ZIP 内容不完整。");
      } else include(file.webkitRelativePath.split("/").slice(1).join("/") || file.name, file);
    }
  return { items: items.sort((a, b) => a.path.localeCompare(b.path)), ignored, size };
}

export async function manifest(batch: Batch, mapping: Record<string, string>, signal?: AbortSignal) {
  const files = [];
  for (const { path, file } of batch.items) {
    signal?.throwIfAborted();
    files.push({ path, target: mapping[path] || "", digest: await sha256(file), size: file.size });
  }
  return files;
}

export async function htmlBatch(handle: HtmlHandle, settings: Settings): Promise<Batch> {
  const file = await handle.getFile();
  if (!/\.html?$/i.test(file.name) || /^[.~]/.test(file.name) || !file.size)
    throw new Error("请选择一份非空的 HTML 文件。");
  // Old grants cache the original default. The server also checks the destination kind.
  const limit = settings.html_mb ?? defaults.html_mb;
  const custom = limit < defaults.html_mb;
  const maximum = custom ? limit * mb : htmlTransportBytes;
  if (file.size > maximum)
    throw new Error(
      `HTML 文件为 ${(file.size / mb).toFixed(1)} MiB，超过${custom ? "来源" : "上传"}上限 ${maximum / mb} MiB。` +
      (custom ? "请在「编辑来源」调整 HTML 上限。" : ""),
    );
  return { items: [{ path: file.name.normalize(), file }], size: file.size, ignored: {} };
}

// Match the server's strict UTF-8 decoder before sending any bytes in a batch.
export async function checkTextFiles(entries: Entry[], signal: AbortSignal) {
  const invalid: string[] = [];
  for (const { path, file } of entries) {
    signal.throwIfAborted();
    if (!/\.(md|markdown|txt|html?)$/i.test(path)) continue;
    // Validate large HTML without retaining the full decoded string alongside its bytes.
    const decoder = new TextDecoder("utf-8", { fatal: true });
    for (let offset = 0; offset < file.size; offset += mb) {
      signal.throwIfAborted();
      const buffer = await file.slice(offset, offset + mb).arrayBuffer();
      try {
        if (!decoder.decode(buffer, { stream: offset + mb < file.size }).includes("\0")) continue;
      } catch (error) {
        if (!(error instanceof TypeError)) throw error;
      }
      invalid.push(path);
      break;
    }
  }
  if (invalid.length)
    throw new Error(
      invalid.length +
        " 个文件无法按 UTF-8 读取（如 " +
        invalid[0] +
        "）。本批未上传，请检查文件或改用其他来源。",
    );
}

export type SyncTiming = Pick<Settings, "schedule" | "daily" | "weekday" | "monthday" | "minutes">;

export function nextScan(settings: SyncTiming, from = Date.now()) {
  if (settings.schedule === "manual") return 0;
  if (settings.schedule === "watch") return from + 15000;
  if (settings.schedule === "interval") return from + settings.minutes * 60000;
  const [hour, minute] = settings.daily.split(":").map(Number);
  const current = new Date(from);
  const year = current.getFullYear(), month = current.getMonth();
  // Build each occurrence from local calendar fields (including across DST).
  if (settings.schedule === "monthly") {
    const at = (m: number) => {
      const last = new Date(year, m + 1, 0).getDate();
      return new Date(year, m, Math.min(last, settings.monthday ?? 1), hour, minute).getTime();
    };
    const due = at(month);
    return due > from ? due : at(month + 1);
  }
  const weekly = settings.schedule === "weekly";
  const day = current.getDate() + (weekly ? ((settings.weekday ?? 1) - current.getDay() + 7) % 7 : 0);
  const due = new Date(year, month, day, hour, minute).getTime();
  return due > from ? due : new Date(year, month, day + (weekly ? 7 : 1), hour, minute).getTime();
}

export function restoredScan(settings: SyncTiming, checked?: string, scheduledAt?: string) {
  if (!checked || !["weekly", "monthly"].includes(settings.schedule)) return 0;
  const last = Math.max(Date.parse(checked), scheduledAt ? Date.parse(scheduledAt) : 0);
  return Number.isFinite(last) ? nextScan(settings, last) : 0;
}
