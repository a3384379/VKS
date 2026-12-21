export type HandbookMember = {group?: number; category?: string; path: string; size: number; digest: string; body: Blob};

export function readHandbook(file: File, signal: AbortSignal) {
  signal.throwIfAborted();
  return new Promise<HandbookMember[] | null>((resolve, reject) => {
    const worker = new Worker(new URL("./handbookDelta.worker.ts", import.meta.url), { type: "module" });
    function dispose() {
      signal.removeEventListener("abort", cancel);
      worker.terminate();
    }
    function cancel() {
      dispose();
      reject(signal.reason);
    }
    signal.addEventListener("abort", cancel, { once: true });
    worker.onmessage = ({data}) => {
      dispose();
      if (data.error) reject(new Error(data.error));
      else resolve(data.members);
    };
    worker.onerror = () => {
      dispose();
      reject(new Error("无法启动手册解析，请刷新后重试。"));
    };
    worker.postMessage(file);
  });
}
