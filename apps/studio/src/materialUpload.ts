import { ApiError, api, mutation, sha256 } from "../../web/src/api";
import { hostedStudio } from "./prototypeCache";

const uploadRetryDelays = [2000, 5000, 10000, 15000];
const uploadConnectionFailures = new Set([408, 502, 503, 504, 520, 521, 522, 523, 524]);

async function uploadMaterialFile(
  url: string,
  file: File,
  signal: AbortSignal,
  report: (status: string) => void,
) {
  for (let retry = 0; ; retry++) {
    signal.throwIfAborted();
    try {
      await api(url, { method: "PUT", body: file, signal });
      return;
    } catch (error) {
      signal.throwIfAborted();
      const interrupted =
        error instanceof TypeError ||
        (error instanceof ApiError && uploadConnectionFailures.has(error.status));
      if (!hostedStudio || !interrupted) throw error;
      const delay = uploadRetryDelays[retry];
      if (delay === undefined)
        throw new Error(
          `上传 ${file.name} 时连接持续中断。文件仍保留，可再次点击「解析并预览」。`,
        );
      report(`上传连接中断，${delay / 1000} 秒后重试 ${file.name}…`);
      await new Promise<void>((resolve) => {
        const resume = () => {
          window.clearTimeout(timer);
          signal.removeEventListener("abort", resume);
          resolve();
        };
        const timer = window.setTimeout(resume, delay);
        signal.addEventListener("abort", resume, { once: true });
      });
      signal.throwIfAborted();
      report(`正在重新上传 ${file.name}（第 ${retry + 2} 次）…`);
    }
  }
}

export async function uploadMaterialFiles(
  project: string,
  files: File[],
  signal: AbortSignal,
  report: (status: string) => void,
) {
  const uploaded: string[] = [];
  for (const [index, file] of files.entries()) {
    signal.throwIfAborted();
    report(`正在上传 ${index + 1}/${files.length} · ${file.name}…`);
    const checksum = await sha256(file);
    signal.throwIfAborted();
    const pending = await api<{ artifact_id: string; upload_url: string }>(
      `/projects/${encodeURIComponent(project)}/upload-sessions`,
      {
        ...mutation("POST", {
          filename: file.name,
          size_bytes: file.size,
          sha256: checksum,
          media_type: file.type || "application/octet-stream",
        }),
        signal,
      },
    );
    await uploadMaterialFile(pending.upload_url, file, signal, report);
    uploaded.push(pending.artifact_id);
  }
  return uploaded;
}
