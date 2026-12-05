import type { ReactNode } from "react";
import { bytes } from "../../web/src/api";
import { downloadMessage, downloading, useFileDownload } from "./fileDownload";
import "./fileDownload.css";

export function FileDownloadLink({
  href, filename, className, title, children,
}: { href: string; filename?: string; className?: string; title?: string; children: ReactNode }) {
  const { progress, start, cancel } = useFileDownload(href);
  const active = downloading(progress);
  const received = progress.phase === "receiving" ? progress.received : 0;
  const total = progress.phase === "receiving" ? progress.total : undefined;
  const message = downloadMessage(progress);

  return <span className="studio-file-download">
    <a href={href} download={filename ?? ""} className={className} title={title}
      aria-disabled={active || undefined} rel="noreferrer" onClick={(event) => {
        event.preventDefault();
        void start({ href, filename });
      }}>
      {children}
    </a>
    {message && <span className="studio-file-download-status">
      <span role={progress.phase === "error" ? "alert" : "status"}>{message}</span>
      {active && <>
        <progress aria-label="文件下载进度" max={total} value={total ? received : undefined} />
        {progress.phase === "receiving" && <span className="studio-file-download-bytes">
          {total ? `${Math.floor(received / total * 100)}% · ${bytes(received)} / ${bytes(total)}` : `已收到 ${bytes(received)}`}
        </span>}
        <button type="button" onClick={cancel}>取消下载</button>
      </>}
    </span>}
  </span>;
}
