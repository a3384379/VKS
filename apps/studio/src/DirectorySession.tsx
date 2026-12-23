import { createContext, useContext, useEffect, useState, useSyncExternalStore, type ReactNode } from "react";
import { forgetGrant, loadGrants, rememberGrant, type Grant } from "./directoryGrants";
import type { Progress } from "./directoryRunner";

type Job = Progress & {
  grant: Grant;
  persistent: boolean;
  controller: AbortController;
  wake: EventTarget;
  dismissed?: boolean;
};
type Jobs = Record<string, Job>;

class DirectoryManager {
  private jobs: Jobs = {};
  private listeners = new Set<() => void>();
  private channel?: BroadcastChannel;
  private revision = 0;
  private active = false;
  private restoreTimer?: number;
  private retryDelay = 2000;
  constructor(private account: string) {}
  snapshot = () => this.jobs;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };
  private publish(jobs: Jobs) {
    this.jobs = jobs;
    this.listeners.forEach((listener) => listener());
  }
  private update(grant: Grant, patch: Partial<Job>) {
    const job = this.jobs[grant.source];
    if (job?.grant === grant && Object.entries(patch).some(([key, value]) => job[key as keyof Job] !== value))
      this.publish({ ...this.jobs, [grant.source]: { ...job, ...patch } });
  }
  private stop(source: string) {
    const jobs = { ...this.jobs };
    jobs[source]?.controller.abort();
    delete jobs[source];
    this.publish(jobs);
  }
  private start(grant: Grant, persistent: boolean) {
    const { source } = grant;
    if (!this.active || grant.account !== this.account || this.jobs[source]?.grant.device === grant.device)
      return;
    const controller = new AbortController();
    const wake = new EventTarget();
    this.jobs[source]?.controller.abort();
    this.publish({
      ...this.jobs,
      [source]: { grant, persistent, controller, wake, phase: "waiting", next: 0, info: "" },
    });
    void import("./directoryRunner")
      .then(({ runDirectory }) =>
        runDirectory(
          grant,
          controller.signal,
          wake,
          (patch) => this.update(grant, patch),
          () => this.forget(grant),
        ),
      )
      .catch(() => {
        if (!controller.signal.aborted)
          this.update(grant, { phase: "error", info: "未能启动自动同步，请刷新页面。" });
      });
  }
  private restore = async () => {
    const rev = ++this.revision;
    const saved = await loadGrants(this.account).catch(() => undefined);
    if (rev !== this.revision || !this.active) return;
    clearTimeout(this.restoreTimer);
    if (!saved) {
      // A transient IndexedDB failure must not discard the current jobs.
      this.restoreTimer = window.setTimeout(this.restore, this.retryDelay);
      this.retryDelay = Math.min(60000, this.retryDelay * 2);
      return;
    }
    this.retryDelay = 2000;
    for (const job of Object.values(this.jobs)) {
      if (job.persistent && !saved.some((g) => g.device === job.grant.device)) this.stop(job.grant.source);
    }
    saved.forEach((grant) => this.start(grant, true));
  };
  mount() {
    this.active = true;
    void this.restore();
    if (typeof BroadcastChannel !== "undefined") {
      this.channel = new BroadcastChannel("vks-directories:" + this.account);
      this.channel.onmessage = ({ data }) => {
        if (data === "reload") void this.restore();
        else if (data?.stop) this.interrupt(data.stop, false);
        else this.wake(data, false);
      };
    }
    const suspend = () => {
      clearTimeout(this.restoreTimer);
      this.active = false;
      this.revision++;
      Object.values(this.jobs).forEach((job) => job.controller.abort());
      this.publish({});
    };
    const resume = (event: PageTransitionEvent) => {
      if (event.persisted) {
        this.active = true;
        void this.restore();
      }
    };
    let timer: number | undefined;
    const recheck = () => {
      if (!this.active) return;
      clearTimeout(timer);
      timer = window.setTimeout(() => {
        if (!this.active) return;
        void this.restore();
        for (const job of Object.values(this.jobs)) {
          // Wake the existing leader locally. Never queue a manual scan or start a second upload.
          if (job.phase !== "checking" && job.phase !== "waiting") this.wake(job.grant.source, false);
        }
      }, 250);
    };
    const visible = () => {
      if (!document.hidden) recheck();
    };
    window.addEventListener("online", recheck);
    window.addEventListener("offline", recheck);
    window.addEventListener("focus", visible);
    document.addEventListener("visibilitychange", visible);
    window.addEventListener("pagehide", suspend);
    window.addEventListener("pageshow", resume);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("online", recheck);
      window.removeEventListener("offline", recheck);
      window.removeEventListener("focus", visible);
      document.removeEventListener("visibilitychange", visible);
      window.removeEventListener("pagehide", suspend);
      window.removeEventListener("pageshow", resume);
      this.channel?.close();
      this.channel = undefined;
      suspend();
    };
  }
  async connect(value: Omit<Grant, "account">) {
    const grant = { ...value, account: this.account };
    if (!this.active) return;
    const persistent = await rememberGrant(grant).then(
      () => true,
      () => false,
    );
    this.start(grant, persistent);
    if (persistent) this.channel?.postMessage("reload");
  }
  forget(grant: Grant) {
    if (this.jobs[grant.source]?.grant !== grant) return;
    this.revision++;
    this.stop(grant.source);
    void forgetGrant(grant)
      .then(() => this.channel?.postMessage("reload"))
      .catch(() => {});
  }
  interrupt(source: string, broadcast = true) {
    this.jobs[source]?.wake.dispatchEvent(new Event("interrupt"));
    if (broadcast) this.channel?.postMessage({ stop: source });
  }
  wake(source: string, broadcast = true) {
    this.jobs[source]?.wake.dispatchEvent(new Event("wake"));
    if (broadcast) this.channel?.postMessage(source);
  }
  dismiss(grant: Grant) {
    this.update(grant, { dismissed: true });
  }
  async authorize(grant: Grant) {
    const permission = await grant.folder.requestPermission?.({ mode: "read" }).catch(() => "denied");
    if (permission === "granted") {
      this.update(grant, { dismissed: false });
      this.wake(grant.source);
    } else {
      this.update(grant, { info: "未获得读取权限，请在资料同步中重新选择来源。" });
    }
  }
}

const Context = createContext<DirectoryManager | null>(null);
export function useDirectories() {
  const manager = useContext(Context)!;
  return { manager, jobs: useSyncExternalStore(manager.subscribe, manager.snapshot) };
}
function DirectoryNotice() {
  const { manager, jobs } = useDirectories();
  const job = Object.values(jobs).find((j) => j.phase === "permission" && !j.dismissed);
  if (!job) return null;
  return (
    <aside className="directory-notice" aria-label="恢复资料同步">
      <strong>资料同步 · {job.grant.folder.name}</strong>
      <span>{job.info}</span>
      <div>
        <button className="primary" onClick={() => void manager.authorize(job.grant)}>
          授权并恢复同步
        </button>
        <button onClick={() => manager.dismiss(job.grant)}>稍后</button>
      </div>
    </aside>
  );
}

export function DirectorySession({ account, children }: { account: string; children: ReactNode }) {
  const [manager] = useState(() => new DirectoryManager(account));
  useEffect(() => manager.mount(), [manager]);
  return (
    <Context.Provider value={manager}>
      {children}
      <DirectoryNotice />
    </Context.Provider>
  );
}
