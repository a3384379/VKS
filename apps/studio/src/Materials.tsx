import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import {
  Package,
  FileText,
  UploadCloud,
  History,
  RefreshCw,
  CheckCircle2,
  ArrowUpRight,
  Layers,
  X,
  LoaderCircle,
  Download,
  Trash2,
  RotateCcw,
} from "lucide-react";
import { api, mutation, date } from "../../web/src/api";
import { uploadMaterialFiles } from "./materialUpload";
import { useTransientNotice } from "./useTransientNotice";
import { TaskTiming, type Timing } from "./TaskTiming";
import { LocalDirectorySync } from "./LocalDirectorySync";


type PackageVersion = {
  package_id: string;
  revision_id: string;
  name: string;
  kind: string;
  format: string;
  created_at: string;
  documents: number;
  sections: number;
  target_count: number;
  warnings: string[];
  changes?: Record<string, number>;
  unchanged?: boolean;
  storage_write?: { preparation_key: string; upload_bytes: number; prepare_bytes: number };
};
type Material = {
  id: string;
  name: string;
  kind: string;
  active_revision_id: string | null;
  versions: PackageVersion[];
};
type Library = {
  analysis_set_id: string;
  selection_version: number;
  editable: boolean;
  primary_package_id: string | null;
  packages: Material[];
  versions: {
    id: string;
    name: string;
    version: string;
    created_at: string;
    storage_format?: "state_root" | "legacy_manifest";
  }[];
  trash: {
    id: string;
    name: string;
    kind: "package" | "version";
    deleted_at: string;
  }[];
  jobs: {
    id: string;
    state: string;
    progress: number;
    stage: string;
    created_at?: string;
    timing?: Timing;
    current_scope?: boolean;
    error?: { message: string };
    result?: {
      total?: number;
      saved?: number;
      pending?: number;
      reattached?: number;
      preserved?: number;
      issues?: { label: string; message: string }[];
      completed?: Record<
        string,
        { label: string; saved: boolean; message: string }
      >;
    };
  }[];
};
type MaterialUpdate = {
  created_at: string;
  commit_id: string;
  upload_bytes?: number;
  prepare_bytes?: number;
  activation_bytes: number;
};
type HistoryData = Pick<Library, "versions" | "trash"> & { updates?: MaterialUpdate[] };
type Result = {
  analysis_set_id: string;
  selection_version: number;
  checkpoint_id?: string;
  migration?: Record<string, number>;
  job_id?: string;
};
const migrating = (j: Library["jobs"][number]) =>
  ["queued", "running", "retry_wait", "cancelling"].includes(j.state);
const encodedBytes = (value: number | undefined) =>
  value === undefined ? "未记录" : `${value.toLocaleString("zh-CN")} B`;
const exportStages: Record<string, string> = {
  EXPORT_PREPARE: "正在读取保存版本",
  EXPORT_CACHE: "正在检查已有成品库",
  EXPORT_VECTORS: "正在生成本地向量",
  EXPORT_PACK: "正在打包只读 HTML",
  EXPORT_VERIFY: "正在校验成品库",
};
function migrationLabel(j: Library["jobs"][number]) {
  if (j.state === "queued") return "排队等待迁移";
  if (j.state === "retry_wait") return "等待自动重试";
  if (j.state === "cancelling") return "正在停止迁移";
  if (j.state === "cancelled") return "迁移已停止";
  if (j.state === "succeeded") return "迁移分析完成";
  if (j.state === "failed") return "迁移暂未完成";
  if (j.stage === "DOCUMENT_INDEX") return "正在建立向量索引";
  if (j.stage === "ASSOCIATE") return "正在核对关联";
  return "正在准备迁移";
}
function MigrationRecord({ j }: { j: Library["jobs"][number] }) {
  const processed = Math.min(
    j.result?.total ?? 0,
    Object.keys(j.result?.completed || {}).length + (j.result?.issues?.length || 0),
  );
  return (
    <article
      className="material-job"
      data-current-scope={j.current_scope !== false}
    >
      <div>
        <b>{migrationLabel(j)}</b>
        <span>{j.progress}%</span>
      </div>
      {j.created_at && (
        <small>
          {date(j.created_at)} ·{" "}
          {j.current_scope === false ? "旧资料版本" : "当前资料"}
        </small>
      )}
      <progress value={j.progress} max={100} />
      <TaskTiming
        timing={j.timing}
        state={j.state}
        processed={processed}
        total={j.result?.total}
      />
      {j.result && (
        <p>
          {!!j.result.total &&
            `已处理 ${processed} / ${j.result.total} · `}
          {j.result.pending === undefined && `已关联 ${j.result.saved || 0}`}
          {j.result.reattached ? `${j.result.reattached} 项已续接引用` : ""}
          {!j.result.reattached && j.result.pending === 0 && "引用检查已完成"}
          {j.result.pending
            ? `${j.result.reattached ? " · " : ""}${j.result.pending} 项待重新关联`
            : ""}
          {!!j.result.preserved && ` · 保留上次已完成的 ${j.result.preserved} 项关联`}
        </p>
      )}
      {j.error && <p className="error">{j.error.message}</p>}
      {!!j.result?.issues?.length && (
        <details>
          <summary>暂未定位的位置（{j.result.issues.length}）</summary>
          {j.result.issues.map((r, i) => (
            <p key={i}>
              <b>{r.label}</b> · {r.message}
            </p>
          ))}
        </details>
      )}
      {j.result?.completed && (
        <details>
          <summary>查看逐项结果</summary>
          {Object.entries(j.result.completed).map(([id, r]) => (
            <p key={id}>
              <b>{r.label}</b> · {r.message}
            </p>
          ))}
        </details>
      )}
    </article>
  );
}
export function Materials({
  project,
  analysis,
  onChanged,
  onAI,
  onAssociations,
  onVersions,
  onApplying,
  selectionVersion,
}: {
  project: string;
  analysis: string;
  onChanged: (r: Result) => Promise<void>;
  onAI: () => void;
  onAssociations: () => void;
  onVersions: (releaseId?: string) => void;
  onApplying: (active: boolean) => void;
  selectionVersion?: number;
}) {
  const prefix = `/api/v3/projects/${project}/materials`;
  const [notice, setNotice] = useTransientNotice();
  const [data, setData] = useState<Library | null>(null),
    [error, setError] = useState("");
  const [kind, setKind] = useState("prototype"),
    [name, setName] = useState(""),
    [target, setTarget] = useState("choose"),
    [entry, setEntry] = useState("");
  const [files, setFiles] = useState<File[]>([]),
    [staged, setStaged] = useState<PackageVersion[]>([]),
    [replaceAll, setReplaceAll] = useState(false);
  const [busy, setBusy] = useState(""),
    [workStarted, setWorkStarted] = useState(""),
    [snapshotName, setSnapshotName] = useState("");
  const [exportDocumentMode, setExportDocumentMode] = useState("project");
  const fileInput = useRef<HTMLInputElement>(null);
  const importForm = useRef<HTMLFormElement>(null);
  const pickedFromCard = useRef(false);
  const customName = useRef(false);
  const mounted = useRef(true),
    working = useRef(false);
  const uploadAbort = useRef<AbortController | null>(null);
  const pending = useRef<{
    controller: AbortController;
    promise: Promise<Library>;
  } | null>(null);
  const historyAbort = useRef<AbortController | null>(null);
  const [history, setHistory] = useState<HistoryData | null>(null);
  const [historyError, setHistoryError] = useState("");
  const [updateSuggestion, setUpdateSuggestion] = useState<{
    package_id: string;
    name: string;
  } | null>(null);
  const [exportJob, setExportJob] = useState<{
    id: string;
    state: string;
    stage?: string;
    progress?: number;
    timing?: Timing;
    error?: { message: string };
    result?: { download_url?: string; filename?: string };
  } | null>(null);
  useEffect(() => {
    if (
      !exportJob ||
      !["queued", "running", "retry_wait"].includes(exportJob.state)
    )
      return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = () => {
      void api<typeof exportJob>(`/jobs/${exportJob.id}?project_id=${project}`)
        .then((next) => {
          if (live) {
            setExportJob(next);
            if (next?.state === "succeeded")
              setNotice("成品库已生成，可下载只读 HTML。文件不携带 API Key。");
            else if (next && ["failed", "cancelled"].includes(next.state))
              setNotice("");
          }
        })
        .catch((e) => {
          if (live) setError(e.message);
        })
        .finally(() => {
          if (live) timer = setTimeout(poll, 1800);
        });
    };
    timer = setTimeout(poll, 1800);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [exportJob, project]);
  useEffect(() => {
    setExportJob(null);
  }, [project]);
  const load = useCallback(
    (fresh = false) => {
      if (pending.current && !fresh) return pending.current.promise;
      pending.current?.controller.abort();
      const controller = new AbortController();
      const promise = api<Library>(
        `${prefix}?analysis_set_id=${analysis}&include_versions=false`,
        { signal: controller.signal },
      )
        .then((next) => {
          if (mounted.current && !controller.signal.aborted) setData(next);
          return next;
        })
        .finally(() => {
          if (pending.current?.controller === controller)
            pending.current = null;
        });
      pending.current = { controller, promise };
      return promise;
    },
    [prefix, analysis],
  );
  const loadHistory = useCallback(async () => {
    historyAbort.current?.abort();
    const controller = new AbortController();
    historyAbort.current = controller;
    setHistoryError("");
    try {
      const next = await api<HistoryData>(
        `${prefix}/versions?analysis_set_id=${analysis}`,
        { signal: controller.signal },
      );
      if (mounted.current && !controller.signal.aborted) setHistory(next);
    } catch (e) {
      if (mounted.current && !controller.signal.aborted)
        setHistoryError((e as Error).message);
    }
  }, [prefix, analysis]);
  useEffect(() => {
    mounted.current = true;
    void load().catch((e) => {
      if (mounted.current && e.name !== "AbortError") setError(e.message);
    });
    void loadHistory();
    return () => {
      mounted.current = false;
      pending.current?.controller.abort();
      pending.current = null;
      historyAbort.current?.abort();
    };
  }, [load, loadHistory, selectionVersion]);
  useEffect(() => () => uploadAbort.current?.abort(), [project, analysis]);
  useEffect(() => {
    if (
      busy ||
      !data?.jobs.some((j) => j.current_scope !== false && migrating(j))
    )
      return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        await load();
      } catch (e) {
        if (live && (e as Error).name !== "AbortError")
          setError((e as Error).message);
      }
      if (live) timer = setTimeout(poll, 2500);
    };
    timer = setTimeout(poll, 2500);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [load, data, busy]);
  const jobStates = useRef<Record<string, string>>({});
  useEffect(() => {
    for (const j of (data?.jobs || []).filter(
      (j) => j.current_scope !== false,
    )) {
      if (
        ["queued", "running", "retry_wait"].includes(jobStates.current[j.id]) &&
        ["succeeded", "failed", "cancelled"].includes(j.state)
      )
        void onChanged({
          analysis_set_id: analysis,
          selection_version: data!.selection_version,
        });
      jobStates.current[j.id] = j.state;
    }
  }, [data, analysis, onChanged]);
  async function work(label: string, fn: () => Promise<void>, applying = false) {
    if (working.current) return;
    working.current = true;
    if (applying) onApplying(true);
    setBusy(label);
    setWorkStarted(new Date().toISOString());
    setError("");
    setUpdateSuggestion(null);
    setNotice("");
    try {
      await fn();
    } catch (e) {
      if ((e as Error).name !== "AbortError") setError((e as Error).message);
      const failure = e as {
        code?: string;
        details?: { package_id?: string; name?: string };
      };
      if (
        failure.code === "VKS_MATERIAL_UPDATE_REQUIRED" &&
        failure.details?.package_id &&
        failure.details?.name
      )
        setUpdateSuggestion({
          package_id: failure.details.package_id,
          name: failure.details.name,
        });
      if ((e as { code?: string }).code === "VKS_VERSION_CONFLICT")
        void load(true).catch(() => {});
    } finally {
      working.current = false;
      if (applying) onApplying(false);
      setBusy("");
    }
  }
  async function prepare() {
    if (!data || target === "choose" || working.current) return;
    const controller = new AbortController();
    const signal = controller.signal;
    uploadAbort.current = controller;
    await work("正在解析资料并准备版本…", async () => {
      const current = data;
      const ids = await uploadMaterialFiles(project, files, signal, setBusy);
      setBusy("正在解析资料并准备版本…");
      const row = await api<PackageVersion>(
        `${prefix}/prepare`,
        {
          ...mutation(
            "POST",
            {
              analysis_set_id: analysis,
              kind,
              name: name.trim(),
              artifact_ids: ids,
              package_id: target || null,
              entry,
            },
            current.selection_version,
          ),
          signal,
        },
      );
      if (!row.unchanged)
        setStaged((old) => [
          ...old.filter((p) => p.package_id !== row.package_id),
          row,
        ]);
      setFiles([]);
      setName("");
      customName.current = false;
      setTarget("choose");
      setEntry("");
      if (fileInput.current) fileInput.current.value = "";
      setNotice(
        row.unchanged
          ? "资料内容未变化，已保留当前版本，没有重复导入或重建知识库。"
          : "新版本已准备，可继续添加另一份资料后成套启用。当前页面仍使用原有资料。",
      );
      await load(true);
    }).finally(() => {
      uploadAbort.current = null;
    });
  }
  async function activate(
    revisions: string[],
    remove: string[] = [],
    primary?: string,
    entire = false,
  ) {
    await work("正在切换资料并迁移引用…", async () => {
      if (!data) return;
      const current = data;
      const result = await api<Result>(
        `${prefix}/activate`,
        mutation(
          "POST",
          {
            analysis_set_id: analysis,
            revision_ids: revisions,
            remove_package_ids: remove,
            replace_all: entire,
            primary_package_id: primary || null,
            auto_migrate: true,
            prepared:
              !!staged.length &&
              revisions.every((r) => staged.some((p) => p.revision_id === r)),
            preparation_keys: staged.flatMap((p) =>
              p.storage_write && revisions.includes(p.revision_id) ? [p.storage_write.preparation_key] : [],
            ),
          },
          current.selection_version,
        ),
      );
      await Promise.all([onChanged(result), load(true)]);
      void loadHistory();
      setStaged([]);
      setReplaceAll(false);
      setNotice(
        `资料已启用${result.checkpoint_id ? "，替换前版本已自动保存" : ""}。${result.migration?.reattached ? ` 已续接 ${result.migration.reattached} 项引用。` : ""}${result.migration?.reassociate ? ` ${result.migration.reassociate} 项待重新关联，可在关联管理选择生成。` : ""}${result.migration?.unresolved ? ` ${result.migration.unresolved} 项旧位置暂未定位。` : ""}`,
      );
    }, true);
  }
  async function saveVersion() {
    await work("正在保存完整版本…", async () => {
      await api(
        `${prefix}/versions`,
        mutation("POST", {
          analysis_set_id: analysis,
          name: snapshotName.trim(),
        }),
      );
      setSnapshotName("");
      await loadHistory();
      setNotice(
        "原型、文档及知识关联已保存为完整版本，当前工作区可以继续编辑。",
      );
    });
  }
  async function exportVersion(releaseId?: string) {
    await work("正在准备只读成品库…", async () => {
      const session = await api<{
        human: boolean;
        scopes: string[];
        project_permissions: Record<string, string[]>;
      }>("/auth/session");
      const canReadSource =
        session.scopes.includes("source:read") &&
        (!session.human ||
          (session.project_permissions[project] || []).includes("source:read"));
      const fixed =
        releaseId ||
        (
          await api<{ id: string }>(
            `${prefix}/versions`,
            mutation("POST", {
              analysis_set_id: analysis,
              name: `成品库导出 · ${new Date().toLocaleString("zh-CN")}`,
            }),
          )
        ).id;
      setExportJob(
        await api(
          `/projects/${project}/exports`,
          mutation("POST", {
            release_id: fixed,
            format: "readonly_html",
            include_source: canReadSource,
            document_mode: exportDocumentMode,
            local_vectors: true,
            ...(!releaseId && { include_linked_graphs: true }),
          }),
        ),
      );
      void loadHistory();
    });
  }
  async function restore(id: string) {
    await work("正在恢复版本…", async () => {
      if (!data) return;
      const current = data;
      const r = await api<Result>(
        `${prefix}/restore`,
        mutation(
          "POST",
          { analysis_set_id: analysis, release_id: id },
          current.selection_version,
        ),
      );
      await onChanged(r);
    }, true);
  }
  function uploadVersion(item: Material) {
    flushSync(() => {
      setKind(item.kind);
      setTarget(item.id);
      setName(item.name);
      setFiles([]);
      setEntry("");
      setUpdateSuggestion(null);
      setError("");
    });
    customName.current = false;
    if (!fileInput.current) return;
    fileInput.current.value = "";
    pickedFromCard.current = true;
    fileInput.current.click();
  }
  async function checkReferences(resume?: string) {
    if (!data) return;
    await work(resume ? "正在继续迁移…" : "正在准备检查引用…", async () => {
      const job = await api<Library["jobs"][number]>(
        `${prefix}/migrate`,
        mutation("POST", {
          analysis_set_id: analysis,
          ...(resume && { resume_job_id: resume }),
        }, data.selection_version),
      );
      jobStates.current[job.id] = job.state;
      await load(true);
    }, true);
  }
  async function trash(
    kind: "package" | "version",
    id: string,
    deleted = true,
  ) {
    await work(deleted ? "正在移入回收站…" : "正在恢复资料…", async () => {
      if (!data) return;
      await api(
        `${prefix}/trash`,
        mutation(
          "POST",
          { analysis_set_id: analysis, kind, target_id: id, deleted },
          data.selection_version,
        ),
      );
      await Promise.all([load(true), loadHistory()]);
      if (kind === "package" && deleted) {
        setStaged((old) => old.filter((p) => p.package_id !== id));
        if (target === id) {
          setTarget("choose");
          setName("");
        }
      }
      setNotice(
        deleted
          ? "已移入回收站，可随时恢复。已有完整版本和原始修订保持可追溯。"
          : "已从回收站恢复。资料包恢复后可选择版本启用。",
      );
    });
  }
  const recycleItems = [
    ...new Map(
      [...(data?.trash || []), ...(history?.trash || [])].map((item) => [
        item.kind + ":" + item.id,
        item,
      ]),
    ).values(),
  ];
  async function purge(items: Library["trash"]) {
    if (!data || !items.length) return;
    const label =
      items.length === 1
        ? `删除“${items[0].name}”`
        : `清空回收站中的 ${items.length} 项`;
    if (
      !window.confirm(
        `${label}？删除后无法从回收站恢复，原始修订与历史版本引用仍会保留。`,
      )
    )
      return;
    await work("正在删除回收站内容…", async () => {
      await api(
        `${prefix}/trash/purge`,
        mutation(
          "POST",
          {
            analysis_set_id: analysis,
            targets: items.map((item) => ({
              kind: item.kind,
              target_id: item.id,
            })),
          },
          data.selection_version,
        ),
      );
      await Promise.all([load(true), loadHistory()]);
      setNotice(
        `已删除 ${items.length} 项回收站记录。历史引用和原始修订保持不变。`,
      );
    });
  }
  const currentJobs = (data?.jobs || []).filter(
    (j) => j.current_scope !== false,
  );
  const activeJobs = currentJobs.filter(migrating);
  const currentJob =
    [...activeJobs].sort((a, b) => b.progress - a.progress)[0] ||
    currentJobs[0];
  const previousJobs = (data?.jobs || []).filter(
    (j) => j.id !== currentJob?.id,
  );
  const active = data?.packages.filter((p) => p.active_revision_id) || [];
  const updateTarget = data?.packages.find((item) => item.id === target);
  return (
    <section className="materials-page">
      <div className="management-heading">
        <div>
          <span className="eyebrow">项目专属资料空间</span>
          <h1>原型与文档</h1>
          <p>自由组合资料包。替换前自动保存版本，知识关联在后台迁移。</p>
        </div>
        <span className="management-count">
          <Layers size={16} />
          {data ? `${active.length} 个已启用资料包` : "正在读取项目资料…"}
        </span>
      </div>
      {data?.editable && <LocalDirectorySync project={project} analysis={analysis} />}
      <section className="management-panel" aria-label="只读成品库导出">
        <div className="management-panel-title">
          <Download size={19} />
          <h2>导出成品库</h2>
        </div>
        <p className="management-description">
          将当前原型、文档、关联图谱、已有知识关联和本地向量打包为一个只读 HTML。
          可直接在 Codex 的 VKS 插件里按意思搜，无需配置 API Key。
        </p>
        <label className="export-document-mode">
          导出文档呈现
          <select
            aria-label="导出文档呈现"
            value={exportDocumentMode}
            disabled={!!busy}
            onChange={(e) => setExportDocumentMode(e.target.value)}
          >
            <option value="project">跟随项目阅读方式</option>
            <option value="original">保留导入原文档</option>
          </select>
          <small>
            原样模式保留可兼容的样式与目录；正文与原件不同、权限不完整或无法保证只读时会明确回退。成品不含发布者密钥。
          </small>
        </label>
        <button
          disabled={
            !!busy ||
            !data?.editable ||
            (!!exportJob &&
              ["queued", "running", "retry_wait"].includes(exportJob.state))
          }
          onClick={() => void exportVersion()}
        >
          <Download size={16} /> 导出当前成品库
        </button>
        {exportJob && (
          <div role="status" className="management-description">
            {["queued", "running", "retry_wait"].includes(exportJob.state) ? (
              <>
                <span>
                  {exportStages[exportJob.stage || ""] || "等待导出"}
                  {exportJob.progress ? `… ${exportJob.progress}%` : "…"}
                </span>{" "}
                <TaskTiming timing={exportJob.timing} state={exportJob.state} />
              </>
            ) : exportJob.state === "succeeded" &&
              exportJob.result?.download_url ? (
              <a
                href={exportJob.result.download_url}
                download={exportJob.result.filename}
              >
                下载只读 HTML
              </a>
            ) : (
              exportJob.error?.message || "导出未完成，请重试"
            )}
          </div>
        )}
      </section>
      {error && (
        <p className="banner error" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <div className="banner success" role="status">
          <CheckCircle2 size={17} />
          <span>{notice}</span>
          <button
            type="button"
            onClick={() => setNotice("")}
            aria-label="关闭提示"
          >
            <X size={14} />
          </button>
        </div>
      )}
      {busy && (
        <p role="status" className="material-progress">
          <LoaderCircle className="spin" size={17} />
          <span>{busy}</span>
          <TaskTiming timing={{ started_at: workStarted }} state="running" />
        </p>
      )}
      <div className="materials-columns">
        <div>
          <section className="management-panel">
            <div className="management-panel-title">
              <UploadCloud size={19} />
              <h2>{updateTarget ? `上传「${updateTarget.name}」的新版本` : "导入资料包"}</h2>
              <a
                className="handbook-template-download"
                href="/api/v3/document-templates/handbook/download"
                download
                title="本地整理 Markdown 后保存 HTML，再作为知识文档导入"
              >
                <Download size={15} />
                下载手册模板（可选）
              </a>
            </div>
            <form
              ref={importForm}
              onSubmit={(e) => {
                e.preventDefault();
                void prepare();
              }}
              className="material-import-form"
            >
              <div className="material-form-row">
                <label>
                  资料类型
                  <select
                    aria-label="资料类型"
                    value={kind}
                    disabled={!!busy}
                    onChange={(e) => {
                      setKind(e.target.value);
                      setTarget("choose");
                      setName("");
                      customName.current = false;
                      setFiles([]);
                      setEntry("");
                      if (fileInput.current) fileInput.current.value = "";
                    }}
                  >
                    <option value="prototype">交互原型</option>
                    <option value="documents">知识文档</option>
                  </select>
                </label>
                <label>
                  导入方式
                  <select
                    aria-label="导入方式"
                    disabled={!!busy}
                    value={target}
                    onChange={(e) => {
                      setTarget(e.target.value);
                      const p = data?.packages.find(
                        (p) => p.id === e.target.value,
                      );
                      customName.current = false;
                      setName(
                        p?.name || files[0]?.name.replace(/\.[^.]+$/, "") || "",
                      );
                    }}
                  >
                    <option value="choose" disabled>
                      请选择新增或更新
                    </option>
                    <option value="">新增独立资料包</option>
                    {data?.packages
                      .filter((p) => p.kind === kind)
                      .map((p) => (
                        <option key={p.id} value={p.id}>
                          更新：{p.name}
                        </option>
                      ))}
                  </select>
                </label>
              </div>
              <p className="management-description">
                替换现有内容请选择“更新”。“新增”会创建独立资料包；相同资料会自动拦截，未变化的更新直接复用。
              </p>
              {updateSuggestion && (
                <button
                  type="button"
                  onClick={() => {
                    setTarget(updateSuggestion.package_id);
                    setName(updateSuggestion.name);
                    customName.current = false;
                    setUpdateSuggestion(null);
                    setError("");
                  }}
                >
                  改为更新：{updateSuggestion.name}
                </button>
              )}
              <label>
                资料包名称
                <input
                  required
                  value={name}
                  maxLength={160}
                  placeholder={
                    kind === "prototype"
                      ? "例如：物业收费原型"
                      : "例如：收费业务手册"
                  }
                  onChange={(e) => {
                    customName.current = true;
                    setName(e.target.value);
                  }}
                />
              </label>
              <label className="material-file-picker">
                <UploadCloud size={26} />
                <b>
                  {files.length
                    ? files.map((f) => f.name).join("、")
                    : "选择需要导入的文件"}
                </b>
                <small>
                  {kind === "prototype"
                    ? "HTML 原型或静态站 ZIP；保留原有页面交互"
                    : "Markdown、文本、HTML 手册或文档 ZIP，可同时选择多份文件"}
                </small>
                <input
                  ref={fileInput}
                  type="file"
                  aria-label="选择资料文件"
                  multiple={kind === "documents"}
                  accept={
                    kind === "prototype"
                      ? ".html,.htm,.zip"
                      : ".md,.markdown,.txt,.html,.htm,.zip"
                  }
                  onChange={(e) => {
                    const picked = Array.from(e.target.files || []);
                    setFiles(picked);
                    if (pickedFromCard.current && picked.length) {
                      pickedFromCard.current = false;
                      importForm.current?.scrollIntoView({ block: "start" });
                    }
                    if (
                      !customName.current &&
                      (!target || target === "choose") &&
                      picked[0]
                    )
                      setName(picked[0].name.replace(/\.[^.]+$/, ""));
                  }}
                />
              </label>
              {kind === "prototype" && (
                <details>
                  <summary>指定静态站入口</summary>
                  <label>
                    入口路径
                    <input
                      placeholder="自动识别 index.html"
                      value={entry}
                      onChange={(e) => setEntry(e.target.value)}
                    />
                  </label>
                </details>
              )}
              <button
                className="primary"
                disabled={
                  !!busy ||
                  target === "choose" ||
                  !files.length ||
                  !name.trim() ||
                  !data?.editable
                }
              >
                <UploadCloud size={16} />
                解析并预览
              </button>
            </form>
            {!!staged.length && (
              <div className="material-staging">
                <h3>待启用的资料</h3>
                {staged.map((row) => (
                  <article key={row.revision_id}>
                    <div>
                      <b>{row.name}</b>
                      <small>
                        {row.kind === "prototype"
                          ? `${row.target_count} 个可识别位置`
                          : `${row.documents} 篇文档 · ${row.sections} 个章节`}
                      </small>
                      {row.changes && (
                        <small>
                          新增 {row.changes.added} · 更新 {row.changes.updated}{" "}
                          · 复用 {row.changes.reused} · 移除{" "}
                          {row.changes.removed}
                        </small>
                      )}
                      {row.storage_write && (
                        <small>
                          上传原件 {encodedBytes(row.storage_write.upload_bytes)} · 准备 {encodedBytes(row.storage_write.prepare_bytes)}
                        </small>
                      )}
                      {row.warnings.map((w, i) => (
                        <small key={i}>{w}</small>
                      ))}
                    </div>
                    <button
                      className="icon"
                      aria-label={`取消待启用 ${row.name}`}
                      onClick={() =>
                        setStaged((old) =>
                          old.filter((p) => p.revision_id !== row.revision_id),
                        )
                      }
                    >
                      <X size={15} />
                    </button>
                  </article>
                ))}
                <label className="material-check">
                  <input
                    type="checkbox"
                    checked={replaceAll}
                    onChange={(e) => setReplaceAll(e.target.checked)}
                  />
                  整套替换当前资料，仅启用上面这些包
                </label>
                <button
                  className="primary"
                  disabled={!!busy}
                  onClick={() =>
                    void activate(
                      staged.map((r) => r.revision_id),
                      [],
                      replaceAll
                        ? staged.find((r) => r.kind === "prototype")?.package_id
                        : undefined,
                      replaceAll,
                    )
                  }
                >
                  启用这些资料
                  <ArrowUpRight size={16} />
                </button>
                <p>
                  可以先添加原型，再添加文档，最后一起启用。知识库和原型历史不会被删除。
                </p>
              </div>
            )}
          </section>
          <section className="management-panel">
            <div className="management-panel-title">
              <Package size={19} />
              <h2>资料包</h2>
            </div>
            {data && !data.packages.length && (
              <p className="management-empty">
                这个项目还没有资料，先导入一份原型或文档。
              </p>
            )}
            {data?.packages.map((p) => (
              <article className="material-card" key={p.id}>
                <div className="material-card-heading">
                  <span className="material-kind">
                    {p.kind === "prototype" ? (
                      <Package size={19} />
                    ) : (
                      <FileText size={19} />
                    )}
                  </span>
                  <div>
                    <h3>{p.name}</h3>
                    <small>
                      {p.kind === "prototype" ? "交互原型" : "知识文档"} ·{" "}
                      {p.versions.length} 个版本
                    </small>
                  </div>
                  <span
                    className={
                      "pill " + (p.active_revision_id ? "enabled" : "")
                    }
                  >
                    {p.active_revision_id ? "已启用" : "未启用"}
                  </span>
                </div>
                <div className="material-version-actions">
                  <select
                    aria-label={`选择资料包版本 ${p.name}`}
                    disabled={!!busy || !data.editable}
                    value={p.active_revision_id || ""}
                    onChange={(e) => {
                      if (e.target.value) void activate([e.target.value]);
                    }}
                  >
                    <option value="" disabled>
                      选择版本并启用
                    </option>
                    {p.versions.map((v, i) => (
                      <option value={v.revision_id} key={v.revision_id}>
                        {i === 0 ? "最新 · " : ""}
                        {date(v.created_at)} · {v.format}
                        {v.documents ? ` · ${v.documents} 篇文档` : ""}
                      </option>
                    ))}
                  </select>
                  {p.active_revision_id ? (
                    <button
                      disabled={!!busy || !data.editable}
                      onClick={() => void activate([], [p.id])}
                    >
                      停用
                    </button>
                  ) : (
                    <button
                      disabled={!!busy || !data.editable}
                      onClick={() => void activate([p.versions[0].revision_id])}
                    >
                      启用
                    </button>
                  )}
                  <button
                    disabled={!!busy || !data.editable}
                    onClick={() => uploadVersion(p)}
                  >
                    上传新版本
                  </button>
                  <button
                    disabled={
                      !!busy || !data.editable || !!p.active_revision_id
                    }
                    title={
                      p.active_revision_id
                        ? "请先停用资料包，再删除；停用前会保存完整版本"
                        : "移入回收站"
                    }
                    onClick={() => void trash("package", p.id)}
                  >
                    <Trash2 size={15} /> 删除
                  </button>
                </div>
                {p.active_revision_id && (
                  <small className="management-description">
                    删除前请先停用，停用前会自动保存完整版本。
                  </small>
                )}
                {p.kind === "prototype" && p.active_revision_id && (
                  <button
                    className="text-button"
                    disabled={!!busy || data.primary_package_id === p.id}
                    onClick={() => void activate([], [], p.id)}
                  >
                    {data.primary_package_id === p.id
                      ? "当前原型"
                      : "设为当前原型"}
                  </button>
                )}
              </article>
            ))}
          </section>
        </div>
        <div>
          {!!history?.updates?.length && (
            <section className="management-panel">
              <div className="management-panel-title">
                <History size={19} />
                <h2>资料更新记录</h2>
              </div>
              <div className="material-history" role="region" aria-label="各阶段新增对象编码量">
                {history.updates.map((update) => (
                  <article key={`${update.commit_id}/${update.created_at}`}>
                    <div>
                      <b>{date(update.created_at)}</b>
                      <small>
                        上传原件 {encodedBytes(update.upload_bytes)} · 准备 {encodedBytes(update.prepare_bytes)} · 启用提交 {encodedBytes(update.activation_bytes)}
                      </small>
                    </div>
                  </article>
                ))}
              </div>
            </section>
          )}
          <section className="management-panel">
            <div className="management-panel-title">
              <History size={19} />
              <h2>完整版本与回退</h2>
            </div>
            <p className="management-description">
              这里保存资料包组合。项目自动记录、命名版本与按对象查看的历史位于版本管理。
            </p>
            <button type="button" id="studio-materials-history" className="workspace-history-action" onClick={() => onVersions()}>
              <History size={15} aria-hidden="true" /> 查看项目版本
            </button>
            <form
              className="material-snapshot-form"
              onSubmit={(e) => {
                e.preventDefault();
                void saveVersion();
              }}
            >
              <input
                aria-label="版本名称"
                required
                maxLength={160}
                placeholder="例如：收费方案确认版"
                value={snapshotName}
                onChange={(e) => setSnapshotName(e.target.value)}
              />
              <button
                disabled={!!busy || !snapshotName.trim() || !data?.editable}
              >
                保存版本
              </button>
            </form>
            <div
              className="material-history"
              role="region"
              aria-label="完整版本列表"
            >
              {history?.versions.map((v) => (
                <article key={v.id}>
                  <div>
                    <b>{v.name}</b>
                    <small>
                      {v.version} · {date(v.created_at)}
                    </small>
                  </div>
                  {v.storage_format === "state_root" ? (
                    <button
                      id={`material-version-${v.id}`}
                      onClick={() => onVersions(v.id)}
                      aria-label={`在版本管理中查看 ${v.name}`}
                    >
                      查看版本
                    </button>
                  ) : (
                    <>
                      <button
                        disabled={
                          !!busy ||
                          (!!exportJob &&
                            ["queued", "running", "retry_wait"].includes(
                              exportJob.state,
                            ))
                        }
                        onClick={() => void exportVersion(v.id)}
                      >
                        导出 HTML
                      </button>
                      <button
                        disabled={!!busy || !data?.editable}
                        onClick={() => void restore(v.id)}
                      >
                        恢复
                      </button>
                      <button
                        disabled={!!busy || !data?.editable}
                        onClick={() => void trash("version", v.id)}
                        aria-label={`删除完整版本 ${v.name}`}
                      >
                        <Trash2 size={15} /> 删除
                      </button>
                    </>
                  )}
                </article>
              ))}
              {!history && !historyError && (
                <p className="management-description" role="status">
                  正在读取历史版本，可先管理资料包…
                </p>
              )}
              {historyError && (
                <p role="alert">
                  {historyError}{" "}
                  <button onClick={() => void loadHistory()}>
                    重新读取版本
                  </button>
                </p>
              )}
              {history && !history.versions.length && (
                <p className="management-empty">
                  保存第一个完整版本，或在替换资料时自动保存。
                </p>
              )}
            </div>
          </section>
          <section className="management-panel">
            <details>
              <summary>
                <Trash2 size={17} /> 回收站（
                {recycleItems.length}）
              </summary>
              <p className="management-description">
                可以恢复资料，或删除回收站记录。删除后无法在回收站恢复；历史引用与原始修订保留，不清理磁盘文件。
              </p>
              <div className="material-recycle-actions">
                <button
                  disabled={
                    !!busy ||
                    !data?.editable ||
                    !history ||
                    !recycleItems.length
                  }
                  onClick={() => void purge(recycleItems)}
                >
                  <Trash2 size={15} /> 清空回收站
                </button>
                {!recycleItems.length && history && <span>回收站为空</span>}
              </div>
              <div className="material-recycle-list">
                {recycleItems.map((item) => (
                  <article key={item.kind + item.id}>
                    <div>
                      <b>{item.name}</b>
                      <small>
                        {item.kind === "package" ? "资料包" : "完整版本"} ·{" "}
                        {date(item.deleted_at)}
                      </small>
                    </div>
                    <button
                      disabled={!!busy || !data?.editable}
                      onClick={() => void trash(item.kind, item.id, false)}
                      aria-label={`从回收站恢复 ${item.name}`}
                    >
                      <RotateCcw size={15} /> 恢复
                    </button>
                    <button
                      disabled={!!busy || !data?.editable}
                      onClick={() => void purge([item])}
                      aria-label={`删除回收站记录 ${item.name}`}
                    >
                      <Trash2 size={15} /> 删除
                    </button>
                  </article>
                ))}
              </div>
            </details>
          </section>
          <section className="management-panel">
            <div className="management-panel-title">
              <RefreshCw size={19} />
              <h2>资料迁移结果</h2>
            </div>
            <p className="management-description">
              迁移只更新可确认的引用位置。内容有变化的关联可在关联管理中选择生成，向量索引在 AI 设置中更新。
            </p>
            <div className="form-actions">
              {currentJob && ["failed", "cancelled"].includes(currentJob.state) && (
                <button
                  disabled={!!busy || !data?.editable}
                  onClick={() => void checkReferences(currentJob.id)}
                >
                  <RefreshCw size={15} /> 继续迁移
                </button>
              )}
              {data?.editable && !activeJobs.length && (
                <button disabled={!!busy} onClick={() => void checkReferences()}>
                  重新检查引用
                </button>
              )}
              <button onClick={onAssociations}>
                <ArrowUpRight size={15} />
                打开关联管理
              </button>
              {currentJob && migrating(currentJob) && (
                <button
                  disabled={!!busy || !data?.editable || currentJob.state === "cancelling"}
                  onClick={() =>
                    void work("正在停止自动迁移…", async () => {
                      await api(`/jobs/${currentJob.id}/cancel`, mutation("POST", {}));
                      await load(true);
                    })
                  }
                >
                  停止自动迁移
                </button>
              )}
              <button onClick={onAI}>
                模型与向量库
                <ArrowUpRight size={15} />
              </button>
            </div>
            {currentJob && <MigrationRecord j={currentJob} />}
            {!!previousJobs.length && (
              <details className="material-job-history">
                <summary>迁移历史（{previousJobs.length}）</summary>
                {previousJobs.map((j) => (
                  <MigrationRecord key={j.id} j={j} />
                ))}
              </details>
            )}
            {data && !currentJob && (
              <p className="management-empty">
                资料更新后，受影响的关联将在这里显示进度。
              </p>
            )}
          </section>
        </div>
      </div>
    </section>
  );
}
