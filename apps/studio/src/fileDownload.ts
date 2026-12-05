import { useEffect, useRef, useState } from "react";
import { apiResponse } from "../../web/src/api";

export type DownloadProgress =
  | { phase: "idle" | "preparing" | "saved" | "cancelled" }
  | { phase: "receiving"; received: number; total?: number }
  | { phase: "error"; message: string };

type FileRequest = { href: string; filename?: string };
type DownloadSource = FileRequest | ((signal: AbortSignal) => Promise<FileRequest>);

export function downloading(progress: DownloadProgress) {
  return progress.phase === "preparing" || progress.phase === "receiving";
}

export function downloadMessage(progress: DownloadProgress) {
  switch (progress.phase) {
    case "preparing": return "正在准备文件…";
    case "receiving": return "正在下载…";
    case "saved": return "已交给浏览器保存。";
    case "cancelled": return "下载已取消。";
    case "error": return "下载失败。" + progress.message;
    default: return "";
  }
}

function downloadName(disposition: string, fallback?: string) {
  const extended = /(?:^|;)\s*filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
  let name = /(?:^|;)\s*filename="([^"]+)"/i.exec(disposition)?.[1] || fallback;
  if (extended) {
    try {
      name = decodeURIComponent(extended.trim());
    } catch {
      // Keep the regular filename when the encoded one is invalid.
    }
  }
  return name?.split(/[/\\]/).at(-1) || "项目文件";
}

async function receiveFile(
  { href, filename }: FileRequest,
  signal: AbortSignal,
  progress: (update: DownloadProgress) => void,
) {
  const target = new URL(href, location.href);
  if (target.origin !== location.origin || !/^\/api\/v\d+\//.test(target.pathname))
    throw new Error("下载地址不属于当前工作空间。");
  const response = await apiResponse(target.pathname + target.search, { signal, redirect: "error", cache: "no-store" });
  const disposition = response.headers.get("Content-Disposition");
  if (!disposition || !response.body) {
    await response.body?.cancel();
    throw new Error("服务未返回可下载的文件，请重试。");
  }
  const exactSize = response.headers.get("X-VKS-File-Size");
  const encoding = response.headers.get("Content-Encoding");
  const length = Number(exactSize ?? ((!encoding || encoding === "identity")
    ? response.headers.get("Content-Length") : null));
  let total = Number.isSafeInteger(length) && length > 0 ? length : undefined;
  let received = 0;
  let updated = performance.now();
  progress({ phase: "receiving", received, total });
  const stream = response.body.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      received += chunk.byteLength;
      if (total !== undefined && received > total) total = undefined;
      const now = performance.now();
      if (now - updated >= 100) {
        progress({ phase: "receiving", received, total });
        updated = now;
      }
      controller.enqueue(chunk);
    },
  }));
  const blob = await new Response(stream).blob();
  signal.throwIfAborted();
  if (exactSize !== null && Number(exactSize) !== blob.size)
    throw new Error("收到的文件大小与服务端记录不一致，请重新下载。");
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = downloadName(disposition, filename);
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    // Let browsers finish opening the download before releasing the blob.
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
  }
}

export function useFileDownload(identity?: string) {
  const controller = useRef<AbortController>(null);
  const [progress, setProgress] = useState<DownloadProgress>({ phase: "idle" });

  useEffect(() => {
    setProgress({ phase: "idle" });
    return () => {
      const active = controller.current;
      controller.current = null;
      active?.abort();
    };
  }, [identity]);

  async function start(source: DownloadSource) {
    if (controller.current) return;
    const request = new AbortController();
    controller.current = request;
    setProgress({ phase: "preparing" });
    try {
      const file = typeof source === "function" ? await source(request.signal) : source;
      request.signal.throwIfAborted();
      await receiveFile(file, request.signal, (update) => {
        if (controller.current === request && !request.signal.aborted) setProgress(update);
      });
      if (controller.current === request) setProgress({ phase: "saved" });
    } catch (error) {
      if (controller.current === request) {
        setProgress(request.signal.aborted ? { phase: "cancelled" } : {
          phase: "error",
          message: error instanceof Error && !(error instanceof TypeError)
            ? error.message : "连接中断，请重新下载。",
        });
      }
    } finally {
      if (controller.current === request) controller.current = null;
    }
  }

  return { progress, start, cancel: () => controller.current?.abort() };
}
