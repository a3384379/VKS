import { readHandbook, type HandbookMember } from "./handbookDelta";
import { withUploadHeartbeat } from "./uploadHeartbeat";
import { ApiError, api, bytes, mutation } from "../../web/src/api";
import type { Grant } from "./directoryGrants";
import { checkTextFiles, collect, htmlBatch, manifest, nextScan, restoredScan, type Batch, type SyncTiming } from "./syncFiles";
import { uploadMaterialFiles } from "./materialUpload";

export type Progress = {
  phase: "waiting" | "checking" | "running" | "paused" | "permission" | "offline" | "error";
  info: string;
  next: number;
  saved?: number;
};

type Heartbeat = {
  state: { paused?: boolean; confirmed?: boolean; scan?: boolean; source_wins?: boolean; pending?: number; checked?: string; scheduled_at?: string };
  timing: SyncTiming;
  html_mb?: number;
};

function delay(ms: number, signal: AbortSignal, wake?: EventTarget) {
  return new Promise<void>((resolve) => {
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      wake?.removeEventListener("wake", done);
      resolve();
    }
    const timer = setTimeout(done, ms);
    signal.addEventListener("abort", done, { once: true });
    wake?.addEventListener("wake", done, { once: true });
    if (signal.aborted) done();
  });
}

export async function runDirectory(
  grant: Grant,
  signal: AbortSignal,
  wake: EventTarget,
  update: (value: Partial<Progress>) => void,
  expired: () => void,
) {
  const { project, analysis, source, device, folder } = grant;
  function post<T>(path: string, body: object, signal: AbortSignal) {
    signal.throwIfAborted();
    return api<T>("/api/v3/projects/" + project + "/materials/sync/" + path, {
      ...mutation("POST", { analysis_set_id: analysis, source_id: source, device, ...body }),
      signal,
    });
  }
  const tell = (info: string) => update({ info });
  function heartbeat(next: number, signal: AbortSignal) {
    return post<Heartbeat>(
      "command",
      { action: "heartbeat", next_check: next ? new Date(next).toISOString() : "" },
      signal,
    );
  }
  let rejected: { version: string; message: string } | undefined;
  async function scan(initial: boolean, signal: AbortSignal, settings: Grant["settings"]) {
    const read = () =>
      "getFile" in folder ? htmlBatch(folder, settings) : collect(folder, grant.settings, signal);
    update({ phase: "checking", info: "正在检查来源，等待文件写入完成…" });
    const first = await read();
    if (!first.items.length) throw new Error("来源为空，本次未更新草稿。");
    await delay(2000, signal);
    signal.throwIfAborted();
    const second = await read();
    const stamp = (b: Batch) => JSON.stringify(b.items.map((e) => [e.path, e.file.size, e.file.lastModified]));
    if (stamp(first) !== stamp(second)) throw new Error("文件正在写入，稍后重试。");
    tell("正在比对 " + second.items.length + " 个文件…");
    const files = await manifest(second, {}, signal);
    type Plan = {
      version: string;
      changes: { path: string }[];
      uploads?: Record<string, string>;
      format?: string;
      compare_members?: boolean;
    };
    const preview = await post<Plan>("preview", { files }, signal);
    if (!initial && !preview.changes.length) {
      rejected = undefined;
      return tell("来源没有新变化。");
    }
    if (rejected?.version === preview.version) throw new Error(rejected.message);
    rejected = undefined;
    const changed = new Set(preview.changes.map((c) => c.path));
    const entries = second.items.filter((e) => changed.has(e.path));
    const uploads = { ...preview.uploads };
    const pending = entries.filter(e => !uploads[e.path]);
    let members: HandbookMember[] | null = null;
    try {
      if (preview.format === "charge-handbook" && pending.length) {
        tell("正在本机校验手册和内嵌文档…");
        const verified = await readHandbook(pending[0].file, signal);
        if (preview.compare_members) members = verified;
      } else await checkTextFiles(entries, signal);
    } catch (e) {
      if (e instanceof Error && !(e instanceof DOMException))
        rejected = { version: preview.version, message: e.message };
      throw e;
    }
    const index = members?.map(({path, size, digest, group, category}) => ({path, size, digest, group, category}));
    if (index) tell("正在比对 " + index.length + " 篇文档的摘要…");
    const plan = index ? await post<Plan>("preview", { files, members: index }, signal) : preview;
    const paths = new Set(plan.changes.map(c => c.path));
    const selected = members?.filter(item => paths.has(item.path)) ?? [];
    const inputs = members ? (selected.length ? [
      new File(["VKS1", ...selected.map(item => item.body)], "handbook-changes.bin"),
    ] : []) : pending.map(entry => entry.file);

    const ids = await withUploadHeartbeat(signal, s => heartbeat(0, s), s => uploadMaterialFiles(
      project, inputs, s, tell, new Map(second.items.map((item, i) => [item.file, files[i].digest])),
    ));
    if (!members) pending.forEach((entry, i) => {
      uploads[entry.path] = ids[i];
    });
    signal.throwIfAborted();
    tell("正在校验并更新资料管理中的当前资料…");
    const receipt = await post<{ count: number; bytes: number; resolved: number; navigation_updated?: boolean }>(
      "apply",
      { files, version: plan.version, automatic: true, uploads, members: index, member_upload: members ? ids[0] : undefined },
      signal,
    ).catch((e: unknown) => {
      if (e instanceof ApiError && [400, 413, 422].includes(e.status)) {
        rejected = { version: preview.version, message: e.message + " 本批未写入，来源变化后再试。" };
        throw new Error(rejected.message);
      }
      throw e;
    });
    rejected = undefined;
    if (receipt.count || members) update({ saved: Date.now() });
    const resolved = receipt.resolved ? "其中 " + receipt.resolved + " 项冲突已采用来源版本。" : "";
    if (members) {
      tell(receipt.count
        ? "已更新 " + receipt.count + " / " + members.length + " 篇文档，上传正文 " + bytes(receipt.bytes) + "。" + resolved
        : receipt.navigation_updated ? "已更新手册目录，正文未变化。" : "文档内容一致，未上传文件。");
    } else {
      tell(receipt.count
        ? "已更新 " + receipt.count + " 项，本次上传 " + bytes(inputs.reduce((n, f) => n + f.size, 0)) + "。" +
          (entries.length > pending.length ? "复用已上传的 " + (entries.length - pending.length) + " 项。" : "") + resolved
        : "已同步，来源没有新变化。");
    }
  }

  async function lead() {
    let next = 0,
      timing = "";
    let catchUp = true;
    let failures = 0;
    let recovering = false;
    let settings = grant.settings;
    // A command can arrive while a heartbeat or scan is in flight.
    let changedDuringCheck = false;
    wake.addEventListener(
      "wake",
      () => {
        changedDuringCheck = true;
      },
      { signal },
    );
    while (!signal.aborted) {
      changedDuringCheck = false;
      if (!navigator.onLine) {
        recovering = true;
        update({ phase: "offline", next, info: "网络已断开，联网后将自动恢复检查。" });
        await delay(10000, signal, wake);
        continue;
      }
      let scanning = false;
      try {
        // Validate account, rights and pairing before touching the directory, even on startup.
        const reply = await heartbeat(next, signal);
        signal.throwIfAborted();
        if (!reply.state.source_wins) return expired();
        const html_mb = reply.html_mb ?? grant.settings.html_mb;
        if (settings.html_mb !== html_mb) rejected = undefined;
        settings = { ...grant.settings, ...reply.timing, html_mb };
        if (reply.state.paused) {
          recovering = false;
          next = 0;
          catchUp = true;
          rejected = undefined;
          update({ phase: "paused", next, info: "恢复后会先检查暂停期间的变化。" });
        } else if (folder.queryPermission && (await folder.queryPermission({ mode: "read" })) !== "granted") {
          next = 0;
          catchUp = true;
          update({ phase: "permission", next, info: "需要重新授权此浏览器读取来源。" });
        } else {
          signal.throwIfAborted();
          const changed = timing !== JSON.stringify(reply.timing);
          const calendar = settings.schedule === "weekly" || settings.schedule === "monthly";
          if ((!timing || (recovering && calendar && !catchUp)) &&
              reply.state.confirmed && !reply.state.pending && !reply.state.scan) {
            next = restoredScan(settings, reply.state.checked, reply.state.scheduled_at);
            catchUp = !next || next <= Date.now();
          }
          if (recovering && !calendar && !rejected) catchUp = true;
          timing = JSON.stringify(reply.timing);
          if (catchUp || reply.state.scan || (!changed && Date.now() >= next)) {
            scanning = true;
            if (reply.state.scan) rejected = undefined;
            const batch = new AbortController();
            const cancel = () => batch.abort();
            wake.addEventListener("interrupt", cancel);
            try {
              await scan(!reply.state.confirmed, AbortSignal.any([batch.signal, signal]), settings);
              failures = 0;
            } catch (e) {
              if (batch.signal.aborted) {
                // Let the pause/disconnect request finish before checking the server again.
                if (!changedDuringCheck) await delay(10000, signal, wake);
                continue;
              }
              if (e instanceof DOMException && e.name === "AbortError") continue;
              throw e;
            } finally {
              wake.removeEventListener("interrupt", cancel);
            }
            next = nextScan(settings);
            catchUp = false;
            update({ phase: "running", next });
          } else if (changed || recovering) {
            if (changed) next = nextScan(settings);
            update({ phase: "running", next, info: rejected?.message ?? "" });
          }
          recovering = false;
        }
      } catch (e) {
        if (signal.aborted) return;
        if (
          e instanceof ApiError &&
          (e.code === "VKS_NOT_FOUND" || (e.status === 409 && e.message.includes("设备已断开")))
        )
          return expired();
        failures = Math.min(4, failures + 1);
        recovering = true;
        if (scanning) catchUp = !rejected;
        next = rejected ? nextScan(settings) : 0;
        const denied = e instanceof DOMException && e.name === "NotAllowedError";
        update({
          phase: denied ? "permission" : "error",
          next,
          info:
            rejected?.message ??
            (denied
              ? "来源读取权限已失效。"
              : (e instanceof Error ? e.message : "检查失败。") + " 将自动重试。"),
        });
      }
      if (changedDuringCheck) continue;
      await delay(next ? Math.min(10000, Math.max(0, next - Date.now())) : 10000 * 2 ** Math.max(0, failures - 1), signal, wake);
    }
  }
  // A second tab waits here and takes over if the current page closes.
  if (navigator.locks) await navigator.locks.request("vks-directory:" + source, { signal }, lead);
  else await lead();
}
