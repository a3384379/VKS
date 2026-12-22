import { useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  BookOpen,
  PanelsTopLeft,
  Clock3,
  FileUp,
  FolderOpen,
  FolderSync,
  Laptop,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Settings2,
  Square,
} from "lucide-react";
import { api, bytes, date, mutation } from "../../web/src/api";
import { uploadMaterialFiles } from "./materialUpload";
import {
  checkTextFiles,
  directoryProgress,
  collect,
  defaults,
  nextScan,
  type SyncTiming,
  htmlBatch,
  manifest,
  type HtmlHandle,
  type Settings,
  type Batch,
  type Folder,
} from "./syncFiles";
import { useDirectories } from "./DirectorySession";
import "./MaterialSync.css";

type Status = {
  resident?: boolean;
  checked?: string;
  applied?: string;
  seen?: string;
  label?: string;
  scan?: boolean;
  paused?: boolean;
  source_wins?: boolean;
  handbook?: boolean;
  original_pending?: boolean;
  request_original?: boolean;
  prototype?: boolean;
  pending?: number;
  conflicts?: number;
  paths?: string[];
  next_check?: string;
};
type Source = {
  id: string;
  package_id: string;
  settings: Settings;
  state: Status;
  paired: boolean;
  history: {
    time: string;
    mode?: "documents" | "original";
    count: number;
    added?: number;
    modified?: number;
    kept: number;
    resolved?: number;
    migration?: { reused: number; reassociate: number; unresolved: number };
    paths: string[];
    bytes: number;
    version: number;
  }[];
};
function changeSummary(record: Source["history"][number], prototype: boolean) {
  const { count, added, modified } = record;
  if (added == null || modified == null) return <>更新 <b>{count}</b> 项</>;
  const unit = prototype ? "项" : "篇";
  return (
    <>
      新增 <b>{added}</b> {unit} · 修改 <b>{modified}</b> {unit} · 上传 <b>{count}</b> 项
    </>
  );
}

type Kind = "documents" | "prototype";
type Target = { id: string; revision_id: string; name: string; count: number; kind: Kind; format: string };
type Overview = { installer?: boolean; draft: string; packages: Target[]; sources: Source[] };
const htmlOnly = (p: Target) => p.kind === "prototype" || p.format === "html-document";
type Change = {
  path: string;
  target: string;
  action: "add" | "update" | "conflict";
  ambiguous: boolean;
  excerpt: string;
};
type Plan = { version: string; changes: Change[]; retained: string[]; paths: string[] };
type Form = { package_id: string; source_id?: string; settings: Settings };
// Scheduled checks follow the browser's local calendar, including outside China.
const scanTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

const schedules = { watch: "文件稳定后", interval: "定时检查", daily: "每天指定时间", weekly: "每周", monthly: "每月" };
const days = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"];
function deviceSettings(settings: Settings) {
  // Older sources may have been saved with no recurring schedule.
  return { ...defaults, ...settings, automatic: true, ...timing(settings) };
}
const message = (e: unknown) => (e instanceof Error ? e.message : "操作未完成，请重试。");

type Timing = Omit<SyncTiming, "schedule"> & { schedule: keyof typeof schedules };
function timing({ schedule, minutes, daily, weekday = 1, monthday = 1 }: SyncTiming): Timing {
  return { schedule: schedule === "manual" ? "watch" : schedule, minutes, daily, weekday, monthday };
}
function TimingFields({ settings, set }: { settings: Timing; set: (v: Timing) => void }) {
  return (
    <div className="ms-grid">
      <label>
        检查方式
        <select
          value={settings.schedule}
          onChange={(e) =>
            set({
              ...settings,
              minutes: settings.minutes || 15,
              daily: settings.daily || "09:00",
              schedule: e.target.value as keyof typeof schedules,
            })
          }
        >
          {Object.entries(schedules).map(([id, name]) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
        </select>
      </label>
      {settings.schedule === "interval" && (
        <label>
          间隔（分钟）
          <input
            type="number"
            required
            min={1}
            max={1440}
            value={settings.minutes || ""}
            onChange={(e) => set({ ...settings, minutes: Number(e.target.value) })}
          />
        </label>
      )}
      {settings.schedule === "weekly" && (
        <label>
          每周执行日
          <select value={settings.weekday} onChange={e => set({...settings, weekday: Number(e.target.value)})}>
            {days.map((day, index) => <option key={day} value={index + 1}>{day}</option>)}
          </select>
        </label>
      )}
      {settings.schedule === "monthly" && (
        <label>
          每月执行日
          <select value={settings.monthday} onChange={e => set({...settings, monthday: Number(e.target.value)})}>
            {Array.from({length:31}, (_, i) => <option key={i} value={i + 1}>{i + 1} 日</option>)}
          </select>
        </label>
      )}
      {["daily", "weekly", "monthly"].includes(settings.schedule) && (
        <label>
          资料电脑当地时间
          <input
            type="time"
            required
            value={settings.daily}
            onChange={(e) => set({ ...settings, daily: e.target.value })}
          />
        </label>
      )}
      {settings.schedule === "monthly" && settings.monthday > 28 && (
        <p className="ms-calendar-note">当月没有 {settings.monthday} 日时，在当月最后一天执行。</p>
      )}
    </div>
  );
}

function SourceForm({
  overview,
  value,
  onSave,
  cancel,
  busy,
}: {
  overview: Overview;
  value: Form;
  onSave: (v: Form) => void;
  cancel: () => void;
  busy: boolean;
}) {
  const [settings, set] = useState(() => deviceSettings(value.settings));
  const [target, select] = useState(value.package_id);
  const prototype = overview.packages[0].kind === "prototype";
  const chosen = overview.packages.find((p) => p.id === target);
  const onlyHtml = chosen ? htmlOnly(chosen) : prototype;
  function number(label: string, key: "file_mb" | "batch_mb" | "html_mb", max: number) {
    return (
      <label>
        {label}
        <input
          type="number"
          min={1}
          max={max}
          required
          value={settings[key] || ""}
          onChange={(e) => set({ ...settings, [key]: Number(e.target.value) })}
        />
      </label>
    );
  }
  function toggle(label: string, key: "recursive" | "images" | "text") {
    return (
      <label className="ms-check">
        <input
          type="checkbox"
          checked={settings[key]}
          onChange={(e) => set({ ...settings, [key]: e.target.checked })}
        />
        {label}
      </label>
    );
  }
  return (
    <form
      className="ms-block"
      onSubmit={(e) => {
        e.preventDefault();
        onSave({ ...value, package_id: target, settings });
      }}
    >
      <h2>{value.source_id ? "编辑来源" : "添加资料来源"}</h2>
      <div className="ms-grid">
        <label>
          来源名称
          <input
            required
            maxLength={64}
            placeholder={prototype ? "如 公司电脑 · 交互原型" : "如 公司电脑 · 云收费手册"}
            value={settings.name}
            onChange={(e) => set({ ...settings, name: e.target.value })}
          />
        </label>
        <label>
          {prototype ? "目标原型包" : "目标文档包"}
          <select required disabled={!!value.source_id} value={target} onChange={(e) => select(e.target.value)}>
            <option value="">选择当前草稿中的资料包</option>
            {overview.packages.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
                {prototype ? "" : " · " + p.count + " 篇"}
              </option>
            ))}
          </select>
        </label>
      </div>
      {onlyHtml ? (
        <div className="ms-grid ms-html-budget">
          {number("HTML 单文件上限（MiB）", "html_mb", defaults.html_mb)}
          <p>仅跟踪所选的 HTML 文件。</p>
        </div>
      ) : settings.html_mb < defaults.html_mb ? (
        <div className="ms-grid ms-html-budget">
          {number("HTML 单文件上限（MiB）", "html_mb", defaults.html_mb)}
          <button type="button" onClick={() => set({ ...settings, html_mb: defaults.html_mb })}>
            取消手册大小限制
          </button>
        </div>
      ) : null}
      {!onlyHtml && (
        <>
          <h3>目录读取范围</h3>
          <div className="ms-row">
            <span>Markdown</span>
            {toggle("包含子目录", "recursive")}
            {toggle("图片附件", "images")}
            {toggle("纯文本", "text")}
          </div>
          <div className="ms-grid">
            <label>
              排除文件或目录名（逗号分隔）
              <input
                maxLength={500}
                value={settings.exclude}
                onChange={(e) => set({ ...settings, exclude: e.target.value.replaceAll("，", ",") })}
              />
            </label>
            <div className="ms-grid">
              {number("单文件上限 MB", "file_mb", 32)}
              {number("单批上限 MB", "batch_mb", 80)}
            </div>
          </div>
        </>
      )}
      <h3>定时任务</h3>
      <TimingFields settings={settings} set={(v) => set({ ...settings, ...v })} />
      <p>
        {onlyHtml
          ? "文件内容变化时只更新选定的资料包，其他来源独立运行。"
          : "自动同步按路径采用来源的新内容，缺失文件保留。手动同步可先预览并选择。"}
        只更新工作草稿。
      </p>
      {value.source_id && <p>调整手册容量可保留配对。更改读取范围后需重新配对。要更换目标，请新增来源。</p>}
      <div className="ms-row">
        <button className="ms-primary" disabled={busy || !settings.name.trim() || !target}>
          保存来源
        </button>
        <button type="button" disabled={busy} onClick={cancel}>
          取消
        </button>
      </div>
    </form>
  );
}

export function MaterialSync({
  project,
  analysis,
  onSaved,
  initial,
  openPackage,
}: {
  initial?: { kind: Kind; id: string; sourceId?: string };
  openPackage?: (target: Target) => void;
  project: string;
  analysis: string;
  onSaved: () => void;
}) {
  const { manager } = useDirectories();
  const base = "/api/v3/projects/" + project + "/materials/sync";
  const [data, setData] = useState<Overview>();
  const [kind, setKind] = useState<Kind | undefined>(initial?.kind);
  const [selection, setSelection] = useState<Partial<Record<Kind, string>>>(
    initial ? { [initial.kind]: initial.sourceId } : {},
  );
  const firstTarget = useRef(initial);
  const [editing, edit] = useState<Form>();
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const latest = useRef(0);
  async function reload() {
    const revision = ++latest.current;
    const overview = await api<Overview>(base + "?analysis_set_id=" + analysis);
    if (revision === latest.current) {
      const target = firstTarget.current;
      firstTarget.current = undefined;
      if (target) {
        const linked = overview.sources.find((s) => s.package_id === target.id && s.id === target.sourceId)
          ?? overview.sources.find((s) => s.package_id === target.id);
        const pkg = overview.packages.find((p) => p.id === target.id && p.kind === target.kind);
        if (linked) setSelection({ [target.kind]: linked.id });
        else if (pkg) edit({ package_id: pkg.id, settings: { ...defaults, name: pkg.name.slice(0, 64) } });
      }
      setData(overview);
      fail("");
    }
  }
  useEffect(() => {
    void reload().catch((e) => fail(message(e)));
  }, [base, analysis]);
  const groups = (["documents", "prototype"] as const).map((id) => {
    const packages = data?.packages.filter((p) => p.kind === id) ?? [];
    const sources = data?.sources.filter((s) => packages.some((p) => p.id === s.package_id)) ?? [];
    return { id, packages, sources };
  });
  const current =
    groups.find((group) => group.id === kind) ??
    groups.find((group) => group.sources.length) ??
    groups.find((group) => group.packages.length) ??
    groups[0];
  const { packages, sources } = current;
  const prototype = current.id === "prototype";
  const source = sources.find((s) => s.id === selection[current.id]) || sources[0];
  const target = packages.find((p) => p.id === source?.package_id);
  function select(id: string) {
    setKind(current.id);
    setSelection((prev) => ({ ...prev, [current.id]: id }));
  }
  async function save(value: Form) {
    setBusy(true);
    try {
      const result = await api<Source>(
        base + "/settings",
        mutation("POST", { ...value, analysis_set_id: analysis }),
      );
      // Changing the read scope revokes the old server pairing.
      const previous = manager.snapshot()[result.id];
      if (previous && !result.paired) manager.forget(previous.grant);
      select(result.id);
      edit(undefined);
      await reload();
    } catch (e) {
      fail(message(e));
    } finally {
      setBusy(false);
    }
  }
  const blank = {
    package_id: packages.length === 1 ? packages[0].id : "",
    settings:
      prototype && packages.length === 1 ? { ...defaults, name: packages[0].name.slice(0, 64) } : defaults,
  };
  return (
    <section className="material-sync" aria-label="资料同步">
      <header className="ms-row">
        <div>
          <h1>资料同步</h1>
          <p>同步成功后直接更新「资料管理」中的当前资料。文档和原型可分别设置时间和暂停。</p>
        </div>
        <button onClick={() => void reload().catch((e) => fail(message(e)))}>
          <RefreshCw size={15} />
          刷新
        </button>
      </header>
      {error && <p role="alert">{error}</p>}
      {!data && !error && <p role="status">正在读取资料包…</p>}
      {data && (
        <nav className="ms-kinds" aria-label="同步资料类型">
          {groups.map(({ id, sources }) => {
            const Icon = id === "prototype" ? PanelsTopLeft : BookOpen;
            const paired = sources.filter((s) => s.paired).length;
            return (
              <button
                key={id}
                type="button"
                aria-pressed={current.id === id}
                disabled={busy || !!editing}
                onClick={() => {
                  setKind(id);
                  fail("");
                }}
              >
                <Icon size={18} />
                <strong>{id === "prototype" ? "交互原型" : "知识文档"}</strong>
                <span>{paired ? paired + " 个已配对" : sources.length ? "未连接" : "未设置"}</span>
              </button>
            );
          })}
        </nav>
      )}
      {data &&
        (!packages.length ? (
          <div className="ms-block">
            <h2>{prototype ? "先添加原型包" : "先添加文档包"}</h2>
            <p>
              {prototype
                ? "在「项目管理 → 资料管理」导入并启用单文件 HTML 原型。多文件静态站请继续用整包更新。"
                : "在「项目管理 → 资料管理」导入并启用 Markdown 文档包、HTML 文档或知识手册，再回到这里设置同步。"}
            </p>
          </div>
        ) : editing ? (
          <SourceForm
            overview={{ ...data, packages, sources }}
            value={editing}
            onSave={save}
            cancel={() => edit(undefined)}
            busy={busy}
          />
        ) : !source || !target ? (
          <div className="ms-block ms-welcome">
            <FolderSync size={30} />
            <h2>{prototype ? "连接 HTML 原型" : "连接文档来源"}</h2>
            <p>
              {prototype
                ? "选择要更新的原型包，保存来源后再选择 HTML 原型文件。文档继续按自己的计划同步。"
                : "先为资料来源命名并指定目标文档包，再选择 HTML 文件或目录。"}
            </p>
            <button className="ms-primary" onClick={() => edit(blank)}>
              <Plus size={16} />
              添加来源
            </button>
            <p>跨设备使用时，在资料电脑登录同一私有 Site。只需一台运行 Studio 的 Mac。</p>
          </div>
        ) : (
          <SourcePanel
            key={
              source.id +
              JSON.stringify({
                ...source.settings,
                schedule: undefined,
                daily: undefined,
                minutes: undefined,
                monthday: undefined,
                weekday: undefined,
              })
            }
            {...{ project, base, analysis, source, target, reload, onSaved }}
            installer={data.installer}
            draft={data.draft}
            controls={(locked) => (
              <div className="ms-row">
                <select
                  disabled={locked}
                  aria-label="当前资料来源"
                  value={source.id}
                  onChange={(e) => select(e.target.value)}
                >
                  {sources.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.settings.name}
                    </option>
                  ))}
                </select>
                <ArrowRight size={16} />
                {openPackage ? (
                  <button className="ms-package" onClick={() => openPackage(target)} title="在资料管理中查看当前资料">
                    {target.name} · 生效修订 {target.revision_id.slice(0, 8)} <ArrowRight size={14} />
                  </button>
                ) : <strong>{target.name}</strong>}
                <button
                  disabled={locked}
                  onClick={() =>
                    edit({ source_id: source.id, package_id: source.package_id, settings: source.settings })
                  }
                >
                  <Settings2 size={15} />
                  编辑来源
                </button>
                <button disabled={locked} onClick={() => edit(blank)}>
                  <Plus size={15} />
                  添加来源
                </button>
              </div>
            )}
          />
        ))}
    </section>
  );
}

function SourcePanel({
  installer,
  project,
  analysis,
  source,
  target,
  base,
  draft,
  reload,
  onSaved,
  controls,
}: {
  installer?: boolean;
  project: string;
  analysis: string;
  source: Source;
  target: Target;
  base: string;
  draft: string;
  reload: () => Promise<void>;
  onSaved: () => void;
  controls: (locked: boolean) => React.ReactNode;
}) {
  const [tab, setTab] = useState<"manual" | "device" | "history">("device");
  const [downloadFor, setDownloadFor] = useState<"windows" | "mac" | null>(null);
  const [collectorOrigin, setCollectorOrigin] = useState("");
  const [secret, setSecret] = useState("");
  useEffect(() => {
    if (!secret) return;
    const timer = window.setTimeout(() => setSecret(""), 300000);
    return () => window.clearTimeout(timer);
  }, [secret]);
  const [batch, setBatch] = useState<Batch>();
  const [plan, show] = useState<Plan>();
  const [mapping, map] = useState<Record<string, string>>({});
  const [checked, check] = useState(new Set<string>());
  const [keep, retain] = useState(new Set<string>());
  const timingForm = useRef<HTMLFormElement>(null);
  const [info, tell] = useState("");
  const [error, fail] = useState("");
  const [working, setBusy] = useState(false);
  const { manager, jobs } = useDirectories();
  const local = jobs[source.id];
  useEffect(() => {
    if (!source.state.resident) return;
    setSecret("");
    if (local?.grant.project === project && local.grant.analysis === analysis) manager.forget(local.grant);
  }, [source.state.resident, local, manager, project, analysis]);
  const job = !source.state.resident && local?.grant.project === project && local.grant.analysis === analysis ? local : undefined;
  const device = job?.grant.device || "";
  const next = job?.next || 0;
  const paused = job?.phase === "paused" || (source.paired && !!source.state.paused);
  const prototype = target.kind === "prototype";
  const single = htmlOnly(target);
  const html = single || (job ? "getFile" in job.grant.folder : !!(source.paired && source.state.handbook));
  const htmlLabel = prototype ? "HTML 原型" : single ? "HTML 文档" : "HTML 手册";
  const busy = working || job?.phase === "checking";
  const schedule = timing(source.settings);
  const [editTiming, setTiming] = useState<Timing>();
  const calendar = editTiming || schedule;
  const monthlyOrWeekly = calendar.schedule === "monthly" || calendar.schedule === "weekly";
  const [savingTime, setSavingTime] = useState(false);
  const [savedTime, markSaved] = useState(false);
  const lock = useRef(false);
  const abort = useRef(new AbortController());
  const scope = { analysis_set_id: analysis, source_id: source.id };
  const settings = source.settings;
  const state = source.state;
  const online = source.paired && state.seen && Date.now() - Date.parse(state.seen) < 90000;
  const progress = source.paired && !paused && !busy && directoryProgress(state, !!online);
  const filePicker = useRef<HTMLInputElement>(null),
    folderPicker = useRef<HTMLInputElement>(null);
  const retry = useRef<{ version: string; paths: string; request: RequestInit } | undefined>(undefined);
  const inputs = useRef<Awaited<ReturnType<typeof manifest>>>([]);
  function post<T>(path: string, body: object) {
    return api<T>(base + "/" + path, {
      ...mutation("POST", { ...scope, ...body }),
      signal: abort.current.signal,
    });
  }
  function command(action: string, fields: object = {}) {
    return post<{ code?: string; state: Status; timing?: SyncTiming }>(
      "command",
      { action, ...fields },
    );
  }
  function clear() {
    retain(new Set());
    setBatch(undefined);
    show(undefined);
    map({});
    check(new Set());
    retry.current = undefined;
  }
  async function run(task: () => Promise<void>) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    tell("");
    fail("");
    try {
      await task();
    } catch (e) {
      tell("");
      if (e instanceof DOMException && e.name === "AbortError") return;
      fail(message(e));
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }
  useEffect(() => {
    const controller = new AbortController();
    abort.current = controller;
    return () => controller.abort();
  }, []);
  async function choose(files: File[]) {
    clear();
    const result = await collect(files, settings);
    setBatch(result);
    if (!result.items.length) throw new Error("没有可同步的文件，请核对读取范围。原资料已保留。");
  }
  function picked(input: HTMLInputElement) {
    const files = Array.from(input.files || []);
    input.value = "";
    if (files.length) void run(() => choose(files));
  }
  async function compare(result: Batch, targets = mapping) {
    tell("正在核对相对路径和内容摘要…");
    const files = await manifest(result, targets);
    const preview = await post<Plan>("preview", { files });
    inputs.current = files;
    retain(new Set());
    setBatch(result);
    show(preview);
    map(targets);
    const safe = preview.changes.filter((c) => c.action !== "conflict" && !c.ambiguous);
    check(new Set(safe.map((c) => c.path)));
    tell(preview.changes.length ? "" : "内容一致，无需上传。");
    await reload();
  }
  async function apply(result: Batch, preview: Plan, selected: Set<string>) {
    const conflicts = preview.changes
      .filter((c) => c.action === "conflict" && selected.has(c.path))
      .map((c) => c.path);
    if (conflicts.length && !window.confirm("将用所选来源覆盖 " + conflicts.length + " 处冲突，确定继续？"))
      return;
    const entries = result.items.filter((e) => selected.has(e.path));
    const kept = [...keep];
    const paths = JSON.stringify([entries.map((e) => e.path), kept]);
    if (!retry.current || retry.current.version !== preview.version || retry.current.paths !== paths) {
      await checkTextFiles(entries, abort.current.signal);
      const ids = await uploadMaterialFiles(
        project,
        entries.map((e) => e.file),
        abort.current.signal,
        tell,
        new Map(result.items.map((item, i) => [item.file, inputs.current[i].digest])),
      );
      const uploads = Object.fromEntries(entries.map((entry, i) => [entry.path, ids[i]]));
      const request = mutation("POST", {
        ...scope,
        files: inputs.current,
        version: preview.version,
        uploads,
        conflicts,
        keep: kept,
      });
      retry.current = { version: preview.version, paths, request };
    }
    tell("正在更新草稿…");
    const receipt = await api<{ count: number; bytes: number; resolved: number }>(base + "/apply", {
      ...retry.current.request,
      signal: abort.current.signal,
    });
    clear();
    tell(
      receipt.count
        ? `已更新 ${receipt.count} 项，上传 ${bytes(receipt.bytes)}。` +
            (receipt.resolved ? `其中 ${receipt.resolved} 项冲突已采用来源版本。` : "")
        : kept.length
          ? "已保留草稿，再次检测到来源变化时会重新比对。"
          : "已同步，来源没有新变化。",
    );
    if (receipt.count) onSaved();
    await reload();
  }
  const refresh = useRef(reload);
  refresh.current = reload;
  const saved = useRef(job?.saved);
  useEffect(() => {
    if (job?.saved && job.saved !== saved.current) {
      saved.current = job.saved;
      onSaved();
      void refresh.current().catch((e) => fail(message(e)));
    }
  }, [job?.saved, onSaved]);
  useEffect(() => {
    if (tab === "manual" && !device) return;
    let refreshing = false;
    const timer = window.setInterval(async () => {
      if (refreshing || lock.current || document.hidden || job?.phase === "checking") return;
      refreshing = true;
      try {
        await refresh.current();
      } catch (e) {
        fail(message(e));
      } finally {
        refreshing = false;
      }
    }, 10000);
    return () => clearInterval(timer);
  }, [tab, device, job?.phase]);
  async function saveSchedule() {
    if (!editTiming || savingTime) return;
    setSavingTime(true);
    try {
      fail("");
      await command("schedule", { device, timing: editTiming });
      manager.wake(source.id);
      await reload();
      setTiming(undefined);
      markSaved(true);
    } catch (e) {
      fail(message(e));
    } finally {
      setSavingTime(false);
    }
  }
  async function delegate() {
    const prompt = source.paired
      ? "Windows 连接成功后才会替换此来源的浏览器配对，保留原计划和历史。生成一次性配对码？"
      : "仅授权所选文件。同步发生冲突时，来源文件将覆盖对应草稿内容。确认配对？";
    if (!window.confirm(prompt)) return;
    const result = await post<{ code: string; origin: string }>("pair-code", {
      source_wins: true, transfer: source.paired,
    });
    setDownloadFor(null);
    setCollectorOrigin(result.origin);
    setSecret(result.code);
  }
  async function bind(fileMode = single) {
    if (!timingForm.current?.reportValidity()) return;
    if (
      !device &&
      source.paired &&
      online &&
      !window.confirm("此来源已连接其他浏览器。继续将由当前浏览器接管同步，是否继续？")
    )
      return;
    const browser = window as Window & {
      showDirectoryPicker?: () => Promise<Folder>;
      showOpenFilePicker?: (options: object) => Promise<HtmlHandle[]>;
    };
    let folder: Folder | HtmlHandle;
    if (fileMode) {
      if (!browser.showOpenFilePicker)
        throw new Error("请使用电脑上的 Chrome 或 Edge 选择 " + htmlLabel + "。");
      [folder] = await browser.showOpenFilePicker({
        multiple: false,
        types: [{ description: htmlLabel, accept: { "text/html": [".html", ".htm"] } }],
      });
      const batch = await htmlBatch(folder, settings);
      await checkTextFiles(batch.items, abort.current.signal);
    } else {
      if (!browser.showDirectoryPicker)
        throw new Error("此浏览器不支持持续读取目录，请在电脑上使用 Chrome 或 Edge，或改用手动同步。");
      folder = await browser.showDirectoryPicker();
    }
    if (job && !paused) await action("pause");
    const key = crypto.randomUUID();
    tell("正在连接来源…");
    const { code } = await command("pair");
    if (!code) throw new Error("连接未完成，请重新选择来源。");
    await command("connect", {
      code,
      label: Array.from(folder.name.normalize()).slice(0, 64).join(""),
      handbook: fileMode && !prototype,
      prototype,
      device: key,
      source_wins: true,
      timing: editTiming || schedule,
    });
    setTiming(undefined);
    await manager.connect({ project, analysis, source: source.id, device: key, folder, settings });
    tell("");
    await reload();
  }
  async function action(name: string) {
    if (name === "pause" || name === "disconnect") manager.interrupt(source.id);
    try {
      await command(name, { device });
    } finally {
      manager.wake(source.id);
    }
    if (name === "disconnect") setSecret("");
    if (name === "disconnect" && job) {
      manager.forget(job.grant);
      clear();
    }
    await reload();
  }
  const pending = plan?.changes.length || 0;
  const last = source.history[0];
  const status = paused
    ? "已暂停"
    : error
      ? "操作失败"
      : job &&
        {
          waiting: "等待接管",
          checking: "正在同步",
          running: "自动同步中",
          paused: "已暂停",
          permission: "待授权",
          error: "检查失败",
        }[job.phase];
  return (
    <>
      <section className="ms-block">
        {controls(busy)}
        <p>
          {draft} · {html ? htmlLabel : "目录单批 " + settings.batch_mb + " MiB"}
          {(single || settings.html_mb < defaults.html_mb) && ` · HTML 上限 ${settings.html_mb ?? defaults.html_mb} MiB`}
        </p>
        <nav aria-label="同步方式" className="ms-row">
          {(
            [
              ["device", "自动同步"],
              ["manual", "手动同步"],
              ["history", "设备与记录"],
            ] as const
          )
            .filter(([id]) => !single || id !== "manual")
            .map(([id, text]) => (
              <button
                key={id}
                aria-current={tab === id ? "page" : undefined}
                title={device && id === "manual" ? "请先停止此来源的自动同步" : undefined}
                disabled={busy || (!!device && id === "manual")}
                onClick={() => {
                  if (id !== tab) {
                    if (!device) clear();
                    setTab(id);
                    setDownloadFor(null);
                    setSecret("");
                    tell("");
                    fail("");
                    void reload().catch((e) => fail(message(e)));
                  }
                }}
              >
                {text}
              </button>
            ))}
        </nav>
        {tab !== "manual" && !state.resident && !paused && !secret &&
          (!source.paired || (state.source_wins && (state.handbook || state.prototype))) && (
          <section className="ms-resident" aria-label="常驻采集">
            <div className="ms-row">
              <strong>常驻采集</strong>
              <button className="ms-primary" disabled={busy || savingTime || !!editTiming}
                onClick={() => void run(delegate)}>
                生成配对码
              </button>
              <button aria-expanded={!!downloadFor} onClick={() => setDownloadFor(downloadFor ? null : "windows")}>
                下载采集器
              </button>
            </div>
            <p>{source.paired
              ? "在 Windows 采集器中点「添加文件」并粘贴配对码。连接成功前，浏览器继续按原计划同步。"
              : "在 Windows 采集器中选择「添加文件」，粘贴配对码并选择本机 HTML 文件。"}</p>
            {downloadFor && (
              <div className="ms-download">
                <div className="ms-row" role="group" aria-label="采集电脑的操作系统">
                  <span>选择采集电脑的系统</span>
                  <button aria-pressed={downloadFor === "windows"} onClick={() => setDownloadFor("windows")}>Windows</button>
                  <button aria-pressed={downloadFor === "mac"} onClick={() => setDownloadFor("mac")}>macOS</button>
                </div>
                {downloadFor === "mac" ? (
                  <p>macOS 暂无常驻安装包。请在 Mac 的 Chrome 或 Edge 中打开「自动同步」，选择本机 HTML 文件并保持页面打开，无需配对码。</p>
                ) : installer ? (
                  <p><a href="/api/v3/collector-installer" download>下载 Windows 安装包（64 位）</a> · 无需安装 Python</p>
                ) : <p>当前 Studio 尚未提供 Windows 安装包。</p>}
              </div>
            )}
          </section>
        )}
        {tab !== "manual" && secret && !state.resident && (
          <div className="ms-resident">
            <strong>Windows 一次性配对码</strong>
            <p>{source.paired && <>请选择原文件 {state.label}。</>}请在 5 分钟内使用，核对客户端显示的地址为 {collectorOrigin}。不要把配对码发给他人。</p>
            <div className="ms-row">
              <input type="password" readOnly autoComplete="off" aria-label="Windows 一次性配对码"
                value={secret} onFocus={e => e.currentTarget.select()} />
              <button onClick={async () => {
                try {
                  await navigator.clipboard.writeText(secret);
                  tell("已复制配对码。");
                } catch {
                  fail("请选中配对码并手动复制。");
                }
              }}>复制配对码</button>
              <button onClick={() => setSecret("")}>完成</button>
            </div>
          </div>
        )}
        {tab === "manual" && (
          <div className="ms-welcome">
            <FileUp size={26} />
            <h2>从这台电脑选择资料</h2>
            <p>先在本地筛选，再比对文件名和摘要。仅上传确认更新的内容。</p>
            <div className="ms-row">
              <input
                hidden
                type="file"
                multiple
                ref={(el) => {
                  folderPicker.current = el;
                  el?.setAttribute("webkitdirectory", "");
                }}
                onChange={(e) => picked(e.target)}
              />
              <input
                hidden
                type="file"
                multiple
                ref={filePicker}
                accept=".zip,.md,.markdown,.txt,.jpg,.jpeg,.png,.webp,.gif"
                onChange={(e) => picked(e.target)}
              />
              <button className="ms-primary" disabled={busy} onClick={() => folderPicker.current?.click()}>
                <FolderOpen size={16} />
                选择文件夹
              </button>
              <button disabled={busy} onClick={() => filePicker.current?.click()}>
                选择文件或 ZIP
              </button>
            </div>
          </div>
        )}
        {tab === "device" && (
          <>
            <div className="ms-device">
              <div className="ms-row ms-device-head">
                <div className="ms-row">
                  <span className="ms-icon">
                    <Laptop size={21} />
                  </span>
                  <div>
                    <h2>{device ? job?.grant.folder.name : state.resident ? "Windows 常驻采集" : "选择同步来源"}</h2>
                    {device ? (
                      <p>
                        {!paused && !busy && next ? "下次检查 " + scanTime.format(next) : status}
                      </p>
                    ) : (
                      <p>
                        {source.paired
                          ? (state.label || "上次连接") + (paused ? " · 已暂停"
                            : state.resident && !state.seen ? " · 等待 Windows 客户端连接"
                            : online ? (state.resident ? " · 已连接" : " · 其他窗口在线") : " · 已离线")
                          : "在资料电脑用 Chrome 或 Edge 打开本站"}
                      </p>
                    )}
                  </div>
                </div>
                {device && (
                  <strong
                    className="ms-state"
                    data-inactive={paused || !!error || job?.phase === "permission" || job?.phase === "error"}
                  >
                    {status}
                  </strong>
                )}
              </div>
              {progress && <p>{progress}</p>}
              <p>
                {prototype
                  ? "只跟踪一份" +
                    (target.format === "charge-prototype" ? "云收费离线原型" : "独立 HTML 原型") +
                    "。更新所选原型包，并按页面与控件匹配已有文档关联。"
                  : html && target.format === "charge-handbook"
                    ? "首次连接核对 HTML 原件。后续只同步新增和修改的文档，未提供的文档继续保留。"
                  : single
                    ? "只跟踪一份 HTML 文档。内容变化后更新原文，保留原有文档路径。"
                    : device && !html
                      ? "按相对路径同步。文件冲突采用来源版本，目录中缺失的资料保留在草稿中。"
                      : "可选 Markdown 目录或一份内嵌文档的云收费手册、VKS 独立手册。同路径正文采用来源版本，保留草稿中的其他资料。"}
              </p>
              {html && target.format === "charge-handbook" && source.state.original_pending && (
                <div className="ms-row">
                  <span>正文已比对，离线 HTML 原件仍为旧版。</span>
                  {(job || state.resident) && !paused && (
                    <button disabled={busy || working || source.state.request_original}
                      title="上传整份手册以更新离线页面、样式和导航"
                      onClick={() => void run(() => action("original"))}>
                      {source.state.request_original ? "原件待更新" : "更新 HTML 原件"}
                    </button>
                  )}
                </div>
              )}
              {job && (
                <p>
                  {job.persistent
                    ? html
                      ? "此浏览器已记住 " + htmlLabel + "。"
                      : "此浏览器已记住目录。"
                    : "此浏览器无法记住来源，仅本次有效。"}
                  {job.phase === "waiting" && "若另一标签页正在采集，本页会在它关闭后接管。"}
                </p>
              )}
              {job ? (
                <div className="ms-row">
                  {job.phase === "permission" && !paused ? (
                    <button
                      className="ms-primary"
                      disabled={busy}
                      onClick={() => void manager.authorize(job.grant)}
                    >
                      重新授权
                    </button>
                  ) : (
                    <button
                      className="ms-primary"
                      disabled={busy}
                      onClick={() => void run(() => action(paused ? "resume" : "scan"))}
                    >
                      {paused ? <Play size={15} /> : <RefreshCw size={15} />}
                      {paused ? "恢复" : "立即同步"}
                    </button>
                  )}
                  {!single && (job.phase === "permission" || job.phase === "error") && (
                    <button disabled={busy || savingTime} onClick={() => void run(() => bind(html))}>
                      {html ? "重新选择手册" : "重新选择目录"}
                    </button>
                  )}
                  {!paused && (
                    <button
                      disabled={working}
                      title="中止本次上传，保留配对和定时设置"
                      onClick={() => void run(() => action("pause"))}
                    >
                      <Pause size={15} />
                      暂停
                    </button>
                  )}
                  <button
                    className="ms-stop"
                    title="中止本次上传，解除配对并忘记此来源"
                    disabled={working}
                    onClick={() => void run(() => action("disconnect"))}
                  >
                    <Square size={14} />
                    停止采集
                  </button>
                  <button
                    disabled={working || savingTime}
                    onClick={() => void run(() => bind(single || !html))}
                  >
                    {single ? "更换 " + htmlLabel : html ? "改用文件夹" : "改用 HTML 手册"}
                  </button>
                </div>
              ) : state.resident ? (
                <div className="ms-row">
                  <button disabled={busy || paused} onClick={() => void run(() => action("scan"))}>立即检查</button>
                  <button disabled={busy} onClick={() => void run(() => action(paused ? "resume" : "pause"))}>
                    {paused ? "恢复" : "暂停"}
                  </button>
                  <span>可在「设备与记录」中解绑。</span>
                </div>
              ) : (
                <div className="ms-row">
                  {!single && (
                    <button
                      disabled={busy || savingTime}
                      className="ms-primary"
                      onClick={() => void run(() => bind())}
                    >
                      <FolderOpen size={16} />
                      选择目录并开始同步
                    </button>
                  )}
                  <button
                    className={single ? "ms-primary" : undefined}
                    disabled={busy || savingTime}
                    onClick={() => void run(() => bind(true))}
                  >
                    <FileUp size={16} />
                    选择 {htmlLabel}
                  </button>
                  <a href={window.location.href} target="_blank" rel="noopener noreferrer">
                    在独立标签页打开
                  </a>
                </div>
              )}
              {(info || job?.info) && (
                <p role={job?.phase === "error" ? "alert" : "status"}>{info || job?.info}</p>
              )}
              {error && <p role="alert">{error}</p>}
            </div>
            <form
              ref={timingForm}
              className="ms-timing"
              onSubmit={(e) => {
                e.preventDefault();
                void saveSchedule();
              }}
            >
              <div className="ms-row">
                <Clock3 size={17} />
                <h2>定时任务</h2>
                {savedTime && <span role="status">定时设置已保存</span>}
              </div>
              {state.resident && settings.schedule === "manual" && !editTiming ? (
                <div className="ms-row">
                  <span>当前仅手动检查。</span>
                  <button type="button" onClick={() => setTiming(schedule)}>设置自动检查</button>
                </div>
              ) : <TimingFields
                settings={editTiming || schedule}
                set={(v) => {
                  setTiming(timing(v));
                  markSaved(false);
                }}
              />}
              <p>
                {state.resident && settings.schedule === "manual" && !editTiming ? "点击立即检查可同步一次。" : (editTiming || schedule).schedule === "watch"
                  ? "约每 15 秒检查一次，文件稳定后同步。"
                  : "按资料电脑的当地时间执行。"}
                {monthlyOrWeekly && device && calendar.daily && editTiming &&
                  "保存后首次检查 " + scanTime.format(nextScan(calendar)) + "。"}
                {state.resident ? "Windows 客户端独立运行，关闭浏览器后仍按计划检查。" :
                  "关闭所有本站页面后暂停采集。用同一浏览器和账号重新打开本站，授权有效时会自动补扫并按计划继续。"}
                {monthlyOrWeekly && "每周和每月仅补扫错过的计划，暂停后需手动恢复。"}
              </p>
              {editTiming && (
                <div className="ms-row">
                  <button className="ms-primary" disabled={savingTime}>
                    {savingTime ? "正在保存…" : "保存定时设置"}
                  </button>
                  <button type="button" disabled={savingTime} onClick={() => setTiming(undefined)}>
                    取消修改
                  </button>
                </div>
              )}
            </form>
            {last && (
              <div className="ms-row ms-receipt">
                <span>最近同步　{date(last.time)}</span>
                <span>
                  {changeSummary(last, prototype)} · 已解决冲突 <b>{last.resolved || 0}</b> 项 · {bytes(last.bytes)}
                </span>
                {last.migration && (
                  <span>
                    原型关联沿用 {last.migration.reused} 条 · 待复核 {last.migration.reassociate} 条 · 未匹配{" "}
                    {last.migration.unresolved} 条
                  </span>
                )}
                <button disabled={busy} onClick={() => setTab("history")}>
                  查看记录
                </button>
              </div>
            )}
          </>
        )}
        {tab === "history" && (
          <>
            <div className="ms-row">
              <h2>{state.label || "尚未配对设备"}</h2>
              <span>{!source.paired ? "未连接" : state.paused ? "已暂停" : online ? "在线" : "离线"}</span>
              {progress && <span>{progress}</span>}
            </div>
            <p>
              最近检查 {date(state.checked)}　最近应用 {date(state.applied)}　待确认 {state.pending || 0}{" "}
              项　冲突 {state.conflicts || 0} 项
            </p>
            {source.paired && (
              <>
                <p>
                  {state.resident && settings.schedule === "manual" ? "仅手动" : state.source_wins ? schedules[schedule.schedule] : "旧设备"}
                  {schedule.schedule === "weekly" && " · " + days[schedule.weekday - 1] + " " + schedule.daily}
                  {schedule.schedule === "monthly" && " · " + schedule.monthday + " 日 " + schedule.daily}
                  {state.next_check && <>　下次检查 {scanTime.format(new Date(state.next_check))}</>}
                  {"　"}
                  {state.source_wins ? "自动同步 · 来源优先" : "重新配对可启用来源优先"}
                </p>
                <div className="ms-row">
                  {(["scan", state.paused ? "resume" : "pause", "disconnect"] as const).map((id, i) => (
                    <button
                      key={id}
                      disabled={working || (i === 0 && (busy || state.paused))}
                      onClick={() => void run(() => action(id))}
                    >
                      {["立即检查", state.paused ? "恢复" : "暂停", "解绑"][i]}
                    </button>
                  ))}
                </div>
              </>
            )}
            {!!state.paths?.length && (
              <details>
                <summary>待处理路径（最多显示 50 项）</summary>
                {state.paths.map((path) => (
                  <p key={path}>{path}</p>
                ))}
              </details>
            )}
            <h3>最近 20 次同步</h3>
            {!source.history.length && <p>暂无同步记录</p>}
            {source.history.map((h) => (
              <details key={h.time}>
                <summary>
                  {date(h.time)}　{h.mode === "documents" ? "文档增量 · " : h.mode === "original" ? "HTML 原件 · " : ""}{changeSummary(h, prototype)} · 已解决冲突 {h.resolved || 0} 项 · 保留 {h.kept || 0} 项 ·{" "}
                  {bytes(h.bytes)} · 草稿修订 {h.version}
                </summary>
                {h.migration && (
                  <p>
                    原型关联沿用 {h.migration.reused} 条 · 待复核 {h.migration.reassociate} 条 · 未匹配{" "}
                    {h.migration.unresolved} 条
                  </p>
                )}
                {h.paths.map((path) => (
                  <p key={path}>{path}</p>
                ))}
                {h.count > 100 && <p>仅列出前 100 项</p>}
              </details>
            ))}
            <div>
              <button
                disabled={busy || !!device}
                onClick={() => {
                  if (window.confirm("移除此来源及同步记录？已导入的文档保留。"))
                    void run(() => action("remove"));
                }}
              >
                移除来源
              </button>
            </div>
          </>
        )}
      </section>
      {tab !== "device" && info && <p role="status">{info}</p>}
      {tab !== "device" && error && <p role="alert">{error}</p>}
      {batch && tab === "manual" && (
        <section className="ms-block">
          <div className="ms-row">
            <h2>
              已选 {batch.items.length} 个文件 · {bytes(batch.size)}
            </h2>
            <button disabled={busy || !batch.items.length} onClick={() => void run(() => compare(batch))}>
              {plan ? "重新比对" : "比对差异"}
            </button>
          </div>
          {!!Object.keys(batch.ignored).length && (
            <p>
              已跳过　
              {Object.entries(batch.ignored)
                .map(([k, v]) => k + " " + v + " 项")
                .join(" · ")}
            </p>
          )}
          <details open={!plan}>
            <summary>本地文件清单</summary>
            <div className="ms-list">
              {batch.items.map((item) => (
                <p key={item.path}>
                  {item.path}　{bytes(item.file.size)}
                </p>
              ))}
            </div>
          </details>
          {plan && (
            <>
              <h2>
                变化 {pending} 项 · 未变化 {batch.items.length - pending} 项
              </h2>
              {!!plan.retained.length && (
                <details>
                  <summary>本次未提供的 {plan.retained.length} 项将保留</summary>
                  <div className="ms-list">
                    {plan.retained.map((path) => (
                      <p key={path}>{path}</p>
                    ))}
                  </div>
                </details>
              )}
              {!!pending && <p>同名或改名时可指定要更新的已有路径。冲突默认跳过，勾选后需再次确认。</p>}
              <div className="ms-list">
                {plan.changes.map((change) => (
                  <div key={change.path} className="ms-change">
                    <label className="ms-check">
                      <input
                        type="checkbox"
                        disabled={busy}
                        checked={checked.has(change.path)}
                        onChange={(e) => {
                          const sel = new Set(checked);
                          retain((old) => {
                            const next = new Set(old);
                            next.delete(change.path);
                            return next;
                          });
                          if (e.target.checked) sel.add(change.path);
                          else sel.delete(change.path);
                          check(sel);
                        }}
                      />
                      <b>{{ add: "新增", update: "修改", conflict: "冲突" }[change.action]}</b>
                      {change.path}
                    </label>
                    {(change.action === "add" || mapping[change.path]) && (
                      <details>
                        <summary>{change.ambiguous ? "发现相同内容，核对目标" : "指定已有路径"}</summary>
                        <select
                          aria-label={"指定路径 " + change.path}
                          value={mapping[change.path] || ""}
                          disabled={busy}
                          onChange={(e) => {
                            const targets = { ...mapping, [change.path]: e.target.value };
                            void run(() => compare(batch, targets));
                          }}
                        >
                          <option value="">按来源路径</option>
                          {plan.paths
                            .filter(
                              (p) =>
                                p.split(".").pop()?.toLowerCase() ===
                                change.path.split(".").pop()?.toLowerCase(),
                            )
                            .map((p) => (
                              <option key={p}>{p}</option>
                            ))}
                        </select>
                      </details>
                    )}
                    {change.target !== change.path && <p>目标　{change.target}</p>}
                    {change.action === "conflict" && (
                      <label className="ms-check">
                        <input
                          type="checkbox"
                          disabled={busy || checked.has(change.path)}
                          checked={keep.has(change.path)}
                          onChange={(e) => {
                            const next = new Set(keep);
                            if (e.target.checked) next.add(change.path);
                            else next.delete(change.path);
                            retain(next);
                          }}
                        />
                        保留草稿并忽略此次来源变化
                      </label>
                    )}
                    {change.excerpt && (
                      <details>
                        <summary>查看草稿正文片段</summary>
                        <pre>{change.excerpt}</pre>
                      </details>
                    )}
                  </div>
                ))}
              </div>
              <div className="ms-row">
                {!!pending && (
                  <button
                    disabled={busy}
                    onClick={() =>
                      check(
                        checked.size
                          ? new Set()
                          : new Set(
                              plan.changes
                                .filter((c) => c.action !== "conflict" && !c.ambiguous)
                                .map((c) => c.path),
                            ),
                      )
                    }
                  >
                    {checked.size ? "取消全选" : "选择无冲突项"}
                  </button>
                )}
                {!!pending && (
                  <button
                    className="ms-primary"
                    disabled={busy || (!keep.size && !checked.size)}
                    onClick={() => void run(() => apply(batch, plan, checked))}
                  >
                    {checked.size ? "应用所选 " + checked.size + " 项" : "确认保留草稿"}
                  </button>
                )}
              </div>
            </>
          )}
        </section>
      )}
    </>
  );
}
