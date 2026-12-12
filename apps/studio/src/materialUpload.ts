import { ApiError, api, bytes, mutation, sha256 } from "../../web/src/api";
import { hostedStudio } from "./prototypeCache";

const uploadRetryDelays = [2000, 5000, 10000, 15000];
const uploadConnectionFailures = new Set([408, 502, 503, 504, 520, 521, 522, 523, 524]);
const block = 128 * 1024;
type Session = { artifact_id: string; upload_url: string; received_bytes?: number; part_limit?: number; part_window?: number };
type Ack = { received_bytes: number; complete: boolean };

function waitForRetry(delay: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    const done = () => {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = window.setTimeout(done, delay);
    signal.addEventListener("abort", done, { once: true });
    if (signal.aborted) done();
  });
}

async function send(
  url: string, body: Blob, name: string, signal: AbortSignal,
  report: (status: string) => void, partial = false,
) {
  for (let retry = 0; ; retry++) {
    signal.throwIfAborted();
    const deadline = partial ? AbortSignal.timeout(25000) : null;
    try {
      return await api<Ack>(url, {
        method: "PUT", body, priority: "low",
        signal: deadline ? AbortSignal.any([signal, deadline]) : signal,
      });
    } catch (error) {
      signal.throwIfAborted();
      const interrupted = deadline?.aborted || error instanceof TypeError ||
        (error instanceof ApiError && uploadConnectionFailures.has(error.status));
      if (!hostedStudio || !interrupted) throw error;
      const delay = uploadRetryDelays[retry];
      if (delay === undefined) throw new Error("上传连接中断，请稍后重试。");
      report(`上传连接中断，${delay / 1000} 秒后${partial ? "续传" : "重试"} ${name}…`);
      await waitForRetry(delay, signal);
    }
  }
}

async function uploadPart(
  session: Session, file: File, offset: number, size: number, previous: number | undefined,
  signal: AbortSignal, report: (status: string) => void,
) {
  signal.throwIfAborted();
  const piece = file.slice(offset, offset + size);
  const compressed = typeof CompressionStream === "undefined" ? null :
    await new Response(piece.stream().pipeThrough(new CompressionStream("gzip"))).blob();
  const body = compressed && compressed.size < piece.size * 0.95 ? compressed : piece;
  const path = session.upload_url + "?offset=" + offset + (body === piece ? "" : "&compressed=true") +
    (previous === undefined ? "" : "&previous_offset=" + previous);
  const ack = await send(path, body, file.name, signal, report, true);
  if (!Number.isSafeInteger(ack.received_bytes) || ack.received_bytes < offset + piece.size ||
      ack.received_bytes > file.size || ack.complete !== (ack.received_bytes === file.size))
    throw new Error("上传进度未确认，请重新检查。");
  return ack.received_bytes;
}

async function transfer(
  pending: Session, file: File, signal: AbortSignal, report: (status: string) => void,
) {
  let offset = pending.received_bytes ?? 0;
  const max = Math.min(pending.part_limit ?? 0, 4 * block);
  if (!Number.isSafeInteger(max) || max <= 0 || !Number.isSafeInteger(offset) || offset < 0 || offset >= file.size)
    throw new Error("当前服务不支持续传，请刷新后重试。");

  // Probe first. Only servers that can wait for the adjacent block opt in to two requests.
  const width = pending.part_window === 2 ? 2 : 1;
  let parallel = 1;
  let size = Math.min(max, 2 * block);
  const initial = offset;
  const start = performance.now();

  function startPart(at: number, length: number, previous?: number) {
    const controller = new AbortController();
    const partSignal = AbortSignal.any([signal, controller.signal]);
    const sent = performance.now();
    const result = uploadPart(pending, file, at, length, previous, partSignal, report).then(
      received => ({ received, elapsed: performance.now() - sent }),
      (error: unknown) => ({ error }),
    );
    return { at, length, result, controller, previous };
  }

  // Keep one successor in flight while waiting for the head. Only advance the
  // displayed progress from confirmed contiguous bytes, never the queued end.
  const queue: ReturnType<typeof startPart>[] = [];
  try {
    while (offset < file.size) {
      signal.throwIfAborted();
      const rate = (offset - initial) * 1000 / Math.max(1, performance.now() - start);
      const label = !rate && offset ? "正在续传 " : "正在上传 ";
      const speed = rate ? " · " + bytes(Math.round(rate)) + "/s" : "";
      report(label + Math.floor(offset * 100 / file.size) + "% · " + bytes(offset) + " / " +
        bytes(file.size) + speed + " · " + file.name);

      while (queue.length < parallel) {
        const previous = queue.at(-1);
        const at = previous ? previous.at + previous.length : offset;
        if (at >= file.size) break;
        queue.push(startPart(at, Math.min(size, file.size - at), previous?.at));
      }
      const head = queue[0];
      const ack = await head.result;
      if ("error" in ack) {
        // The prefix needed a retry. It is now confirmed, so retry only its successor.
        if (head.previous !== undefined && ack.error instanceof ApiError && ack.error.code === "VKS_UPLOAD_PREFIX_PENDING") {
          parallel = 1;
          queue[0] = startPart(head.at, head.length);
          continue;
        }
        throw ack.error;
      }
      offset = ack.received;
      // A replay after a lost response can acknowledge both requests.
      queue.shift();
      if (queue.length && queue[0].at + queue[0].length <= offset) {
        queue[0].controller.abort();
        await queue[0].result;
        queue.shift();
      }
      if (queue.length && queue[0].at !== offset) throw new Error("续传位置已变化，请重新检查。");

      // Aim for four seconds per request at the observed throughput, allowing
      // for slow round trips. Bound both memory and tunnel traffic.
      const target = Math.round(head.length * 4000 / Math.max(1, ack.elapsed) / block) * block;
      size = Math.min(max, Math.max(block, Math.min(head.length * 2, target)));
      parallel = ack.elapsed > 8000 ? 1 : width;
    }
  } finally {
    for (const part of queue) part.controller.abort();
    await Promise.all(queue.map(part => part.result));
  }
}

export async function uploadMaterialFiles(
  project: string,
  files: File[],
  signal: AbortSignal,
  report: (status: string) => void,
  digests?: Map<File, string>,
) {
  const uploaded: string[] = [];
  for (const [index, file] of files.entries()) {
    const partial = hostedStudio && file.size > block;
    const upload = async () => {
      signal.throwIfAborted();
      report(`正在上传 ${index + 1}/${files.length} · ${file.name}…`);
      const checksum = digests?.get(file) ?? await sha256(file);
      signal.throwIfAborted();
      const pending = await api<Session>(
        `/projects/${encodeURIComponent(project)}/upload-sessions` + (partial ? "?resumable=true" : ""),
        {
          ...mutation("POST", {
            filename: file.name, size_bytes: file.size, sha256: checksum,
            media_type: file.type || "application/octet-stream",
          }),
          signal,
        },
      );
      if (partial) await transfer(pending, file, signal, report);
      else await send(pending.upload_url, file, file.name, signal, report);
      uploaded.push(pending.artifact_id);
    };
    if (hostedStudio && navigator.locks) {
      report("等待上传 · " + file.name);
      await navigator.locks.request("vks-material-transfer", { signal }, upload);
    } else await upload();
  }
  return uploaded;
}
