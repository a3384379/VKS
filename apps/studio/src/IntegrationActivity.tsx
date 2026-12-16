import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Activity, ArrowLeft, ArrowRight, Check, GitCommitHorizontal, ChevronLeft, ChevronRight, Clock3, Filter, House, Search, History as HistoryIcon, Laptop2, RefreshCw } from "lucide-react";
import { ApiError, api, apiPage, date, mutation } from "../../web/src/api";
import { exactLocationUrl, type Route } from "./studioNavigation";
import { RichMarkdown } from "./RichMarkdown";
import { toolTitle } from "./toolPresentation";
import { TaskDetails } from "./ProjectTasks";

export function IntegrationTrail({ project, label }: { project?: string; label: string }) {
  return <nav className="integration-trail" aria-label="面包屑">
    <House size={15} aria-hidden="true" /><span>{project || "当前项目"}</span>
    <ChevronRight size={14} aria-hidden="true" /><span>项目管理</span>
    <ChevronRight size={14} aria-hidden="true" /><span aria-current="page">{label}</span>
  </nav>;
}

export const integrationTabs = [
  ["overview", "接入概览"], ["catalog", "工具目录"], ["clients", "外部客户端"], ["requests", "请求记录"], ["sync", "同步记录"],
] as const;
type Tab = (typeof integrationTabs)[number][0];
type Props = {
  prefix: string; route: Route; projectName?: string;
  navigate: (patch: Partial<Route>, replace?: boolean, state?: object) => void;
  follow?: (target: Partial<Route>) => void;
  showTasks?: () => void;
};

type Check = "health" | "deployment";
type Client = {
  check_kind?: Check | null;
  id: string; label: string; created_at: string; last_seen: string | null; disabled: boolean; row_version: number; token?: string; identity_kind?: "token" | "oauth";
};
type Observation = {
  check_kind?: Check | null; access?: "read" | "write" | "unknown"; can_classify?: boolean;
  id: string; operation: string; origin: string; created_at: string; state: string; client_id: string | null;
  sync_id: string | null; parent_id?: string | null; client_label?: string; http_status: number | null; duration_ms: number; error_code: string | null;
  later_graph_save_at?: string;
  children?: Observation[]; changes?: Change[];
  children_next_cursor?: string | null; changes_next_cursor?: string | null;
};
type Change = {
  job_state?: string | null;
  title?: string | null; created_at?: string; kind: string; target_id: string; role: string; stable_id?: string; scope_id?: string; request_id?: string; call_id?: string; original_sync_id?: string | null;
};
type Sync = {
  id: string; client_id: string; client_label: string; title: string; state: string; last_activity_at: string;
  created_at?: string; closed_at?: string | null;
  events?: { source?: string; id: string; phase: string; done: number | null; total: number | null; created_at: string }[];
  changes?: Change[]; events_more?: boolean; changes_more?: boolean;
  failures?: { id: string; action?: string | null; graph_key?: string | null; target_ids: string[]; error_code: string; updated_at: string }[];
  failures_more?: boolean;
};
type Overview = {
  check_count?: number;
  clients: number; bins: { hour: string; state: string; count: number }[]; syncs: Sync[];
  collection_enabled: boolean; process_dropped: number;
  active_tasks?: number; checked_at?: string; recent_clients?: { id: string; label: string; last_seen: string }[];
  request_window?: { since: string; until: string }; oldest_expired_request?: string;
};
const states: Record<string, string> = {
  succeeded: "成功", failed: "失败", accepted: "已受理", active: "进行中", interrupted: "失联待续",
  recognized: "已识别", disabled: "已停用", queued: "排队中", running: "运行中", paused: "已暂停",
  closing: "结束中", completed: "已完成", cancelled: "已取消", no_changes: "无变化", partial: "部分失败", closed: "已结束",
};
const sources: Record<string, string> = {
  gateway: "托管 MCP", gateway_child: "网关内部请求",
  site: "Site MCP", site_child: "Site 内部请求", rest: "直接 API",
};
const checkLabels = { health: "健康检查", deployment: "部署验证" };
const modeLabels = { read: "只读", write: "可写", unknown: "未知" };
const accessLabel = (row: Observation) => modeLabels[row.access || "unknown"];
const purposeLabel = (row: Observation) => row.check_kind ? checkLabels[row.check_kind]
  : row.sync_id ? "资料同步" : row.parent_id ? "内部请求" : "常规调用";
const routeTitles: Record<string, string> = {
  "GET /api/v3/projects/{pid}/business-graphs/gaps/overview": "查看图谱概览",
  "GET /api/v3/projects/{pid}/business-graphs/{graph_key}": "读取业务图谱",
  "GET /api/v3/projects/{pid}/business-graphs/{graph_key}/scenarios/{scenario_key}": "查看图谱场景",
  "GET /api/v3/projects/{pid}/interactive/tools/documents": "查询工作区文档",
  "GET /api/v3/projects/{pid}/interactive/documents/{rid}": "读取文档修订",
  "GET /api/v5/projects/{pid}/documents": "查看文档目录",
  "GET /api/v5/projects/{pid}/documents/{stable_id}/excerpt": "查看文档摘录",
};
const operationTitle = (name: string) => routeTitles[name] || toolTitle(name);

function CheckOptions() {
  return <><option value="">常规调用</option><option value="health">健康检查</option>
    <option value="deployment">部署验证</option></>;
}
const writeActions: Record<string, string> = {
  document: "保存文档", release: "保存版本", graph: "保存图谱", graph_supplement: "导入图谱资料",
  graph_preview: "生成图谱预览", graph_confirm: "采用图谱预览",
};
const roles: Record<string, string> = {
  scheduled: "已安排", coalesced: "已并入排队任务", reused: "复用已有任务",
  created: "新增", observed: "引用已有", replayed: "幂等重放", named: "命名版本", legacy_graph_saved: "旧版图谱保存",
};
const kinds: Record<string, string> = {
  graph_scan: "独立图谱扫描",
  commit: "自动提交", document: "文档修订", release: "保存版本", graph: "图谱修订", job: "后台任务",
};
const errorText = (error: unknown) => error instanceof Error ? error.message : "接入信息暂时无法读取";

function useActivity<T>(path: string, refresh = 0) {
  const [result, setResult] = useState<{ path: string; data?: T; next?: string; manage?: boolean; error?: string;
    collection?: boolean; dropped?: number }>();
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    apiPage<T>(path, { signal: controller.signal }).then(({ data, meta }) => {
      if (controller.signal.aborted) return;
      setResult({ path, data, next: meta.next_cursor || "", manage: meta.can_manage === true,
        collection: typeof meta.collection_enabled === "boolean" ? meta.collection_enabled : undefined,
        dropped: Number(meta.process_dropped || 0) });
    }).catch((error) => {
      if (controller.signal.aborted) return;
      const restricted = error instanceof ApiError && [401, 403, 404].includes(error.status);
      setResult((previous) => ({ ...(!restricted && previous?.path === path ? previous : { path }), error: errorText(error) }));
    });
    return () => controller.abort();
  }, [path, refresh]);
  return result?.path === path ? result : undefined;
}

function State({ value }: { value: string }) {
  return <span className="integration-state" data-state={value}>{states[value] || value}</span>;
}

function Empty({ icon: Icon, title, children }: {
  icon: typeof Activity; title: string; children?: React.ReactNode;
}) {
  return <div className="integration-empty">
    <Icon size={22} aria-hidden="true" />
    <strong>{title}</strong>
    {children}
  </div>;
}

function Pages({ previous, next, onPrevious, onNext }: {
  previous: boolean; next: boolean; onPrevious: () => void; onNext: () => void;
}) {
  if (!previous && !next) return null;
  return <div className="integration-pages">
    <button type="button" disabled={!previous} onClick={onPrevious}><ChevronLeft size={16} />上一页</button>
    <button type="button" disabled={!next} onClick={onNext}>下一页<ChevronRight size={16} /></button>
  </div>;
}

const syncOutcome: Record<string, string> = {
  active: "同步进行中", closing: "等待核实任务", completed: "已核实变更", no_changes: "无实际变更",
  partial: "已有写入，仍需处理", interrupted: "等待客户端更新", failed: "查看失败步骤",
  cancelled: "同步已取消", closed: "查看可读结果",
};

function SyncTable({ rows, open, empty = "暂无同步记录" }: {
  rows: Sync[]; open: (id: string) => void; empty?: string;
}) {
  if (!rows.length) return <Empty icon={HistoryIcon} title={empty} />;
  return <div className="integration-table integration-record-table integration-sync-table"><table>
    <thead><tr><th scope="col">同步名称</th><th scope="col">客户端</th><th scope="col">最近活动</th>
      <th scope="col">同步结果</th><th scope="col">状态</th></tr></thead>
    <tbody>{rows.map((row) => <tr key={row.id}>
      <td><button type="button" className="integration-record-name" data-record-id={row.id} onClick={() => open(row.id)}>{row.title}
        <ChevronRight size={15} aria-hidden="true" /></button></td>
      <td data-label="客户端">{row.client_label || "来源未知"}</td>
      <td data-label="最近活动"><time dateTime={row.last_activity_at}>{date(row.last_activity_at)}</time></td>
      <td data-label="同步结果">{syncOutcome[row.state] || "查看同步详情"}</td>
      <td data-label="状态"><State value={row.state} /></td>
    </tr>)}</tbody>
  </table></div>;
}

function GraphSaveFailure({ row }: { row: Observation }) {
  if (row.operation !== "save_business_graph" || row.state !== "failed") return null;
  const reason = row.error_code === "VKS_INVALID_EVIDENCE"
    ? "引用校验失败，请检查待核对章节、原型和下游关联"
    : row.error_code === "VKS_VERSION_CONFLICT"
      ? "版本已变化，请重新读取图谱后合并修改"
      : row.error_code === "VKS_FORBIDDEN" ? "当前账号无权读取依据或编辑图谱" : row.error_code;
  return <div className="integration-graph-failure">
    {reason && <span>{reason}</span>}
    {row.later_graph_save_at && <span>同一客户端于 {date(row.later_graph_save_at)} 保存成功，未确认是否为同一图谱</span>}
  </div>;
}

function Observations({ rows, open, openSync, empty = "暂无请求记录", compact = false }: {
  rows: Observation[]; open: (id: string) => void; openSync?: (id: string, request: string) => void;
  empty?: string; compact?: boolean;
}) {
  if (!rows.length) return <Empty icon={Activity} title={empty} />;
  return <div className="integration-table integration-record-table integration-request-table" data-compact={compact}>
    <table><thead><tr>
      <th scope="col">时间</th><th scope="col">工具 / 操作</th>
      {!compact && <><th scope="col">来源 / 客户端</th><th scope="col">调用用途</th></>}
      <th scope="col">结果</th><th scope="col">耗时</th>
    </tr></thead>
    <tbody>{rows.map((row) => <tr key={row.id} onClick={(event) => {
      if ((event.target as Element).closest("button, a") || window.getSelection()?.toString()) return;
      open(row.id);
    }}>
      <td data-label="时间"><time dateTime={row.created_at}>{date(row.created_at)}</time></td>
      <td className="integration-record-primary">
        <div className="integration-action-label">
          <button type="button" className="integration-record-name" data-record-id={row.id}
            aria-label={row.operation} title={row.operation} onClick={() => open(row.id)}>
            <span>{operationTitle(row.operation)}</span><ChevronRight size={14} aria-hidden="true" /></button>
          <span className="integration-mode" data-access={row.access}>{accessLabel(row)}</span>
        </div>
        {operationTitle(row.operation) !== row.operation && <code title={row.operation}>{row.operation}</code>}
        <GraphSaveFailure row={row} />
        {compact && <small>{sources[row.origin] || row.origin}</small>}
      </td>
      {!compact && <>
        <td data-label="来源" className="integration-caller">{sources[row.origin] || row.origin}
          <small title={row.client_label}>{row.client_label || "未识别客户端"}</small></td>
        <td data-label="用途" className="integration-purpose">{row.sync_id && openSync
          ? <button className="integration-record-name" type="button" onClick={() => openSync(row.sync_id!, row.id)}>查看同步</button>
          : purposeLabel(row)}</td>
      </>}
      <td data-label="结果"><State value={row.state} /></td>
      <td data-label="耗时">{row.duration_ms == null ? "—" : `${row.duration_ms} ms`}</td>
    </tr>)}</tbody>
    </table>
  </div>;
}

function CollectionNotice({ enabled, dropped }: { enabled?: boolean; dropped?: number }) {
  if (enabled === false) return <p className="integration-status" role="status">请求采集已暂停，可继续查看历史记录。</p>;
  if (dropped) return <p className="integration-status" role="status">本次运行有 {dropped} 条请求日志未留存，包含内部请求。此数量不代表业务操作失败次数。</p>;
  return null;
}

const outcomes = ["succeeded", "accepted", "failed"] as const;
const hourLabel = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Shanghai" });

function OverviewPage({ prefix, route, navigate, showTasks }: Props) {
  const result = useActivity<Overview>(prefix + "/overview");
  if (!result?.data) return <p className="integration-status" role={result?.error ? "alert" : "status"}>
    {result?.error || "正在读取接入概览…"}
  </p>;
  const { bins, syncs, recent_clients, active_tasks, checked_at, collection_enabled, process_dropped, request_window } = result.data;
  const currentHour = Math.floor((checked_at ? Date.parse(checked_at) : Date.now()) / 3600000) * 3600000;
  const byHour = new Map(bins.map((row) => [`${row.hour}:${row.state}`, row.count]));
  const hours = Array.from({ length: 24 }, (_, index) => {
    const value = new Date(currentHour - (23 - index) * 3600000);
    const key = value.toISOString().replace(".000Z", "Z");
    const counts = outcomes.map((state) => byHour.get(`${key}:${state}`) || 0);
    return { key, label: hourLabel.format(value), counts, total: counts.reduce((a, b) => a + b, 0) };
  });
  const total = bins.reduce((sum, row) => sum + row.count, 0);
  const errors = bins.filter((row) => row.state === "failed").reduce((sum, row) => sum + row.count, 0);
  const successful = bins.filter((row) => row.state === "succeeded").reduce((sum, row) => sum + row.count, 0);
  const peak = Math.max(1, ...hours.map((hour) => hour.total));
  function requests(state = "", checks = false) {
    const criteria = { ...request_window, ...(state && { state }), ...(checks && { purpose: "checks" }) };
    const inputs = { ...criteria };
    if (request_window) {
      for (const key of ["since", "until"] as const) {
        const time = new Date(request_window[key]);
        inputs[key] = new Date(time.getTime() - time.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      }
    }
    const position: RecordPosition = {
      key: `${route.project}:requests:`, criteria, inputs, cursors: [""], scroll: 0,
    };
    navigate({ integration_tab: "requests", integration_record: "", integration_client: "" }, false,
      { vksIntegrationPosition: position, vksOverviewCheckedAt: checked_at });
  }
  return <>
    {result.error && <p role="alert">{result.error}，仍显示上次读取的数据。</p>}
    {checked_at && <div className="integration-overview-scope">最近 24 小时的常规调用（按整点统计） · 更新于 {date(checked_at)}
      {!!result.data.check_count && <button type="button" onClick={() => requests("", true)}>
        另有 {result.data.check_count} 条检查与验证 <ArrowRight size={14} /></button>}
    </div>}
    <div className="integration-metrics integration-dashboard-metrics">
      <button type="button" onClick={() => requests()}><span><Activity size={17} />常规调用</span><strong>{total.toLocaleString("zh-CN")}</strong></button>
      <button type="button" onClick={() => requests("failed")}><span><HistoryIcon size={17} />失败</span><strong>{errors.toLocaleString("zh-CN")}</strong></button>
      <div><span>调用成功率</span><strong>{successful + errors ? `${(100 * successful / (successful + errors)).toFixed(1)}%` : "—"}</strong>
        <small>按成功和失败的调用统计</small></div>
      <button type="button" onClick={showTasks} disabled={!showTasks}><span><Clock3 size={17} />执行中任务</span><strong>{active_tasks ?? "—"}</strong></button>
    </div>
    <CollectionNotice enabled={collection_enabled} dropped={process_dropped} />
    {result.data.oldest_expired_request && <p className="integration-status" role="status">
      最早待清理的请求为 {date(result.data.oldest_expired_request)}。
    </p>}
    <div className="integration-overview-grid">
    <section className="integration-panel">
      <div className="integration-section-head"><h2>请求趋势</h2>
        <button type="button" onClick={() => requests()}>查看请求记录<ArrowRight size={15} /></button>
      </div>
      {total === 0 ? <Empty icon={Activity} title="近 24 小时暂无已采集请求" /> : <>
        <div className="integration-legend">{outcomes.map((state) =>
          <span key={state}><i data-state={state} />{states[state]}</span>)}</div>
        <div className="integration-chart" role="img" aria-label={`近 24 小时共 ${total} 次请求，其中失败 ${errors} 次。柱状图按小时统计。`}>
          {hours.map((hour, index) => <div key={hour.key} className="integration-chart-hour" title={
            `${date(hour.key)} · ${outcomes.map((state, i) => `${states[state]} ${hour.counts[i]}`).join(" · ")}`
          }>
            <div>{outcomes.map((state, i) => <i key={state} data-state={state} style={{ height: `${100 * hour.counts[i] / peak}%` }} />)}</div>
            <span>{index % 6 === 0 || index === 23 ? hour.label : ""}</span>
          </div>)}
        </div>
      </>}
    </section>
    <section className="integration-panel">
      <div className="integration-section-head"><h2>活跃客户端</h2>
        <button type="button" onClick={() => navigate({ integration_tab: "clients" })}>查看客户端 <ArrowRight size={15} /></button>
      </div>
      {recent_clients?.length ? <ul className="integration-active-clients">{recent_clients.map((client) => <li key={client.id}>
        <button type="button" onClick={() => navigate({ integration_tab: "requests", integration_client: client.id })}>
          <Laptop2 size={17} /><span><b>{client.label}</b><small>最近调用 {date(client.last_seen)}</small></span>
          <ArrowRight size={15} />
        </button>
      </li>)}</ul> : <p className="integration-context">近 24 小时暂无可归属的客户端调用。</p>}
    </section>
    </div>
    <section className="integration-panel">
      <div className="integration-section-head"><h2>最近同步</h2>
        <button type="button" onClick={() => navigate({ integration_tab: "sync" })}>查看同步记录<ArrowRight size={15} /></button>
      </div>
      <SyncTable rows={syncs} open={(id) => navigate({ integration_tab: "sync", integration_record: id }, false, { vksIntegrationOpened: true, vksFromOverview: true })} />
    </section>
  </>;
}

function ClientsPage({ prefix, navigate }: Props) {
  const [cursors, setCursors] = useState([""]);
  const cursor = cursors[cursors.length - 1];
  const [refresh, setRefresh] = useState(0);
  const result = useActivity<Client[]>(`${prefix}/clients?${new URLSearchParams(cursor ? { cursor } : {})}`, refresh);
  const [notice, setNotice] = useState("");
  const [failure, setFailure] = useState("");
  const [secret, setSecret] = useState("");
  const [saving, setSaving] = useState(false);
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);

  async function save(path: string, method: string, data: unknown, version?: number) {
    if (controller.current) return;
    const work = new AbortController();
    controller.current = work;
    setSaving(true);
    setFailure(""); setNotice(""); setSecret("");
    try {
      const row = await api<Client>(path, { ...mutation(method, data, version), signal: work.signal });
      setSecret(row.token || "");
      setNotice("接入设置已保存。");
      setRefresh((n) => n + 1);
    } catch (error) {
      if (!work.signal.aborted) setFailure(errorText(error));
    } finally {
      controller.current = null;
      if (!work.signal.aborted) setSaving(false);
    }
  }

  function tokenOptions(name: string, form: FormData) {
    return { name, scopes: ["knowledge:read", ...form.getAll("scopes").map(String)] };
  }

  const scopeChoices = <div className="integration-filters">
    <label><input type="checkbox" name="scopes" value="knowledge:edit" />编辑知识</label>
    <label><input type="checkbox" name="scopes" value="source:read" />读取来源</label>
    <label><input type="checkbox" name="scopes" value="trace:read" />读取追踪</label>
    <label><input type="checkbox" name="scopes" value="source:import" />导入资料</label>
  </div>;

  return <>
    <div className="integration-section-head">
      <div><h2>外部客户端</h2><p>按项目凭据区分客户端。共用凭据的设备会显示在一起。</p></div>
      <button type="button" onClick={() => setRefresh((n) => n + 1)}><RefreshCw size={15} />刷新</button>
    </div>
    {secret && <div className="integration-card">
      <label>新令牌（仅显示一次） <input readOnly value={secret} onFocus={(event) => event.target.select()} /></label>
      <button type="button" onClick={() => setSecret("")}>隐藏令牌</button>
    </div>}
    {notice && <p role="status">{notice}</p>}
    {(failure || result?.error) && <p role="alert">{failure || result?.error}</p>}
    {!result && <p role="status">正在读取客户端…</p>}
    <div className="integration-client-list">{result?.data?.map((row) => <article key={row.id} className="integration-card">
      <header className="integration-client-head">
        <span className="integration-client-icon"><Laptop2 size={20} aria-hidden="true" /></span>
        <div><h3>{row.label}</h3><p>{row.identity_kind === "oauth" ? "OAuth 项目授权" : "项目令牌"}
          {row.check_kind && ` · 只读请求归入${checkLabels[row.check_kind]}`}</p></div>
        <State value={row.disabled ? "disabled" : "recognized"} />
      </header>
      <p className="integration-client-time"><Clock3 size={15} />{row.last_seen
        ? <>最近请求 <time dateTime={row.last_seen}>{date(row.last_seen)}</time></> : "暂无已采集请求"}</p>
      <div className="integration-client-actions">
        <button type="button" onClick={() => navigate({ integration_tab: "requests", integration_client: row.id })}>请求记录<ArrowRight size={14} /></button>
        <button type="button" onClick={() => navigate({ integration_tab: "sync", integration_client: row.id })}>同步记录<ArrowRight size={14} /></button>
      </div>
      {result.manage && !row.disabled && <details>
        <summary>管理接入</summary>
        <form onSubmit={(event) => {
          event.preventDefault();
          void save(`${prefix}/clients/${row.id}`, "PATCH", { label: new FormData(event.currentTarget).get("label") }, row.row_version);
        }}>
          <label>名称 <input name="label" required maxLength={100} defaultValue={row.label} /></label>
          <button type="submit" disabled={saving}>更名</button>
        </form>
        <form key={row.row_version} onSubmit={(event) => {
          event.preventDefault();
          const check_kind = new FormData(event.currentTarget).get("check_kind") || null;
          void save(`${prefix}/clients/${row.id}`, "PATCH", { check_kind }, row.row_version);
        }}>
          <label>后续只读请求的用途
            <select name="check_kind" defaultValue={row.check_kind || ""}><CheckOptions /></select>
          </label>
          <button type="submit" disabled={saving}>保存用途</button>
          <small>仅为专用检查客户端设置。共用凭据请保留常规调用，在请求详情中单独标记。</small>
        </form>
        {row.identity_kind === "token" && <form onSubmit={(event) => {
          event.preventDefault();
          if (window.confirm("签发新令牌并撤销现有项目令牌？")) void save(`${prefix}/clients/${row.id}`, "PATCH",
            { rotate_token: tokenOptions(row.label, new FormData(event.currentTarget)) }, row.row_version);
        }}>
          {scopeChoices}
          <button type="submit" disabled={saving}>轮换项目令牌</button>
        </form>}
        <button type="button" disabled={saving} onClick={() => {
          if (window.confirm("停用此接入并撤销其项目授权？"))
            void save(`${prefix}/clients/${row.id}`, "PATCH", { disable: true }, row.row_version);
        }}>停用接入</button>
      </details>}
    </article>)}</div>
    {result?.data?.length === 0 && <Empty icon={Laptop2} title="暂无客户端活动">
      <span>使用此项目的令牌或 OAuth 授权调用后，即可在这里查看记录。</span>
    </Empty>}
    <Pages previous={!!cursor} next={!!result?.next}
      onPrevious={() => setCursors((pages) => pages.slice(0, -1))}
      onNext={() => { if (result?.next) setCursors((pages) => [...pages, result.next!]); }} />
  </>;
}

function ChangeLinks({ changes, route, navigate, follow, relatedSync }: Props & { changes: Change[]; relatedSync?: string | null }) {
  const [task, setTask] = useState("");
  const groups = new Map<string, Change[]>();
  for (const change of changes) {
    const key = change.kind + ":" + (change.stable_id || change.target_id);
    const group = groups.get(key);
    if (group) group.push(change);
    else groups.set(key, [change]);
  }

  function row(change: Change) {
    let destination: Partial<Route> | undefined;
    let label = "查看准确版本";
    if (change.kind === "commit") {
      destination = { view: "versions", selected_commit: change.target_id, version_tab: "changes" };
      label = change.role === "created" ? "查看本次差异" : "查看已有提交";
    } else if (change.kind === "release") {
      destination = { view: "versions", selected_release: change.target_id, version_tab: "history" };
    } else if (change.kind === "document" && (route.integration_tab === "sync" || relatedSync)) {
      destination = { view: "integrations", integration_tab: "sync", integration_record: relatedSync || route.integration_record,
        integration_revision: change.target_id, analysis: route.analysis };
      label = "打开原文修订";
    } else if (change.kind === "graph" && change.stable_id && change.scope_id) {
      destination = { view: "business-graph", graph: change.stable_id, release: change.scope_id, analysis: "",
        graph_revision: change.target_id };
      label = "打开图谱修订";
    }
    const target = destination;
    return <div className="integration-change-actions" key={`${change.target_id}:${change.role}`}>
      <span className="integration-pill">{roles[change.role] || change.role}</span>
      {target && <a href={exactLocationUrl(route, { analysis: route.analysis, ...target })} onClick={(event) => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (target.view === "integrations") navigate(target, false, {
          vksIntegrationFromDetail: true, vksFromRequest: route.integration_tab === "requests",
        });
        else if (follow) follow(target);
        else navigate(target);
      }}>{label}<ArrowRight size={14} /></a>}
      {change.original_sync_id && <button type="button" onClick={() => navigate({
        integration_tab: "sync", integration_record: change.original_sync_id!, integration_client: "", integration_revision: "",
      }, false, { vksIntegrationOpened: true, vksFromRequest: route.integration_tab === "requests", vksFromSync: route.integration_tab === "sync" })}>
        查看首次同步回执
      </button>}
      {change.kind === "graph_scan" && change.job_state && <State value={change.job_state} />}
      {(change.kind === "job" || change.kind === "graph_scan") && <button type="button" onClick={() => setTask(change.target_id)}>查看任务</button>}
      <details><summary>编号</summary><code>{change.target_id}</code></details>
    </div>;
  }

  return <>
    <ul className="integration-changes">{[...groups].map(([key, entries]) => {
      const last = entries[entries.length - 1];
      return <li key={key}>
        <b>{last.title || kinds[last.kind] || last.kind}</b>
        {last.title && <small>{kinds[last.kind]}</small>}
        {row(last)}
        {entries.length > 1 && <details><summary>本页其余 {entries.length - 1} 条记录</summary>
          {entries.slice(0, -1).map(row)}
        </details>}
      </li>;
    })}</ul>
    {task && <TaskDetails project={route.project} id={task} auditSummary navigate={follow || navigate} onClose={() => setTask("")} />}
  </>;
}

type ExactDocument = { title: string; document_id: string; entity_revision_id: string; markdown: string };

type SyncOffsets = { events: number; changes: number; failures: number };
type SyncPosition = { key: string; offsets: SyncOffsets; calls: string[]; focus?: string; scroll?: number };
const firstSyncPage: SyncOffsets = { events: 0, changes: 0, failures: 0 };

function syncPosition(project: string, id: string): SyncPosition | undefined {
  const saved = history.state?.vksIntegrationSyncPosition as SyncPosition | undefined;
  return saved && saved.key === `${project}:${id}` ? saved : undefined;
}

function storeSyncPosition(position: SyncPosition) {
  history.replaceState({ ...history.state, vksIntegrationSyncPosition: position }, "");
}

function SyncRecord({ sync, error, offsets, setOffsets, refresh, reload, close, ...props }: Props & {
  sync?: Sync; error?: string; offsets: SyncOffsets; setOffsets: (offsets: SyncOffsets) => void;
  refresh: () => void; reload: number; close: () => void;
}) {
  const { prefix, route, navigate, projectName } = props;
  const revision = route.integration_revision;
  const document = useActivity<ExactDocument>(revision
    ? `${prefix}/sync-sessions/${route.integration_record}/document-revisions/${revision}` : "", reload);
  const article = useRef<HTMLElement>(null);
  const [position] = useState(() => syncPosition(route.project, route.integration_record));
  const [callsCursor, setCallsCursor] = useState(() => position?.calls ?? [""]);
  const restored = useRef(false);
  const cursor = callsCursor[callsCursor.length - 1];
  const search = new URLSearchParams({ sync_id: route.integration_record, ...(cursor && { cursor }) });
  const calls = useActivity<Observation[]>(!revision ? `${prefix}/requests?${search}` : "", reload);
  const title = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    if (revision || !position?.focus) title.current?.focus({ preventScroll: true });
  }, [route.integration_record, revision, position]);

  useLayoutEffect(() => {
    if (revision || restored.current || !position?.focus || !calls?.data || !article.current) return;
    const button = article.current.querySelector<HTMLElement>(`[data-record-id="${CSS.escape(position.focus)}"]`);
    if (!button) return;
    restored.current = true;
    const main = article.current.closest("main");
    if (main && position.scroll != null) main.scrollTop = position.scroll;
    button.focus({ preventScroll: true });
  }, [calls?.data, sync?.id, position, revision]);

  function remember(cursors = callsCursor, focus?: string) {
    storeSyncPosition({ key: `${route.project}:${route.integration_record}`, offsets, calls: cursors, focus,
      scroll: article.current?.closest("main")?.scrollTop });
  }

  if (revision) return <article className="integration-sync-page">
    <IntegrationTrail project={projectName} label="文档修订" />
    <button type="button" className="integration-back" onClick={() => {
      if (history.state?.vksIntegrationFromDetail) history.back();
      else navigate({ integration_revision: "" }, true);
    }}><ArrowLeft size={16} /> {history.state?.vksFromRequest ? "返回请求详情" : "返回同步详情"}</button>
    <h1 tabIndex={-1} ref={title}>{document?.data?.title || "文档原文修订"}</h1>
    {document?.error && <p role="alert">原文修订无法读取。{document.error}</p>}
    {!document && <p role="status">正在读取文档修订…</p>}
    {document?.data && <section className="integration-panel integration-original">
      <p className="integration-context">固定修订 <code>{document.data.entity_revision_id}</code></p>
      <RichMarkdown documentId={document.data.document_id} revisionId={document.data.entity_revision_id}
        omitInitialTitle={document.data.title}>{document.data.markdown}</RichMarkdown>
    </section>}
  </article>;

  const changes = sync?.changes ?? [];
  const modified = (kind: string) => new Set(changes.filter((item) => item.kind === kind &&
    ["created", "legacy_graph_saved", "named"].includes(item.role)).map((item) => item.stable_id || item.target_id)).size;
  const timeline = [
    ...(offsets.events === 0 && sync?.created_at ? [{ id: "start", time: sync.created_at, title: "开始同步", source: "VKS 记录" }] : []),
    ...(sync?.events || []).map((event) => ({ id: event.id, time: event.created_at, title: event.phase,
      source: "客户端上报", done: event.done, total: event.total })),
    ...(sync?.closed_at && !sync.events_more
      ? [{ id: "close", time: sync.closed_at, title: states[sync.state] || sync.state, source: "VKS 记录" }] : []),
  ];

  return <article ref={article} className="integration-sync-page">
    <IntegrationTrail project={projectName} label="同步详情" />
    <button type="button" className="integration-back" onClick={close}><ArrowLeft size={16} />
      {history.state?.vksFromRequest ? "返回请求详情" : history.state?.vksFromRequestList ? "返回请求列表" :
        history.state?.vksFromOverview ? "返回接入概览" : history.state?.vksFromSync ? "返回同步详情" : "返回同步列表"}
    </button>
    <header className="integration-sync-head">
      <div><h1 tabIndex={-1} ref={title}>{sync?.title || "同步详情"}</h1>
        {sync && <p><Laptop2 size={16} /> {sync.client_label} <span>·</span> {date(sync.last_activity_at)}</p>}</div>
      <div>{sync && <State value={sync.state} />}
        <button type="button" onClick={refresh}><RefreshCw size={15} /> 刷新</button></div>
    </header>
    {error && <p role="alert">{error}{sync && "，仍显示上次读取的数据。"}</p>}
    {!sync && !error && <p role="status">正在读取同步详情…</p>}
    {sync && <div className="integration-sync-grid">
      <div className="integration-sync-primary">
        {!!sync.failures?.length && <section className="integration-panel" aria-label="待处理写入">
          <div className="integration-section-head"><h2>待处理写入</h2></div>
          <ul className="integration-timeline">{sync.failures.map((item) => <li key={item.id}>
            <div><strong>{writeActions[item.action || ""] || "必要写入"}{item.graph_key && ` · ${item.graph_key}`}</strong>
              <div><code>{item.error_code}</code> · <span title={item.id}>步骤 {item.id.slice(0, 12)}</span></div>
              {!!item.target_ids.length && <p className="integration-context">目标 {item.target_ids.join(" / ")}</p>}
            </div><time dateTime={item.updated_at}>{date(item.updated_at)}</time>
          </li>)}</ul>
          <Pages previous={offsets.failures > 0} next={!!sync.failures_more}
            onPrevious={() => setOffsets({ ...offsets, failures: Math.max(0, offsets.failures - 30) })}
            onNext={() => setOffsets({ ...offsets, failures: offsets.failures + 30 })} />
        </section>}
        <section className="integration-panel">
          <div className="integration-section-head"><h2>阶段记录</h2></div>
          {timeline.length ? <ol className="integration-timeline integration-sync-timeline">{timeline.map((item) => <li key={item.id}>
            <Check size={15} aria-hidden="true" />
            <div><strong>{item.title}</strong> <span className="integration-pill">{item.source}</span>
              {"total" in item && item.total != null && item.total > 0 && <div>
                <progress max={item.total} value={item.done ?? 0} aria-label={item.title} /><span>{item.done}/{item.total}</span>
              </div>}
            </div><time dateTime={item.time}>{date(item.time)}</time>
          </li>)}</ol> : <p className="integration-context">暂无可读阶段。</p>}
          <Pages previous={offsets.events > 0} next={!!sync.events_more}
            onPrevious={() => setOffsets({ ...offsets, events: Math.max(0, offsets.events - 30) })}
            onNext={() => setOffsets({ ...offsets, events: offsets.events + 30 })} />
        </section>
        <section className="integration-panel">
          <div className="integration-section-head"><h2>关联工具调用</h2></div>
          {calls?.error && <p role="alert">{calls.error}</p>}
          {!calls && <p role="status">正在读取关联调用…</p>}
          {calls?.data && <Observations rows={calls.data} compact open={(id) => {
            remember(callsCursor, id);
            navigate({ integration_tab: "requests", integration_record: id, integration_client: "" },
              false, { vksIntegrationOpened: true, vksFromSync: true });
          }} />}
          <Pages previous={!!cursor} next={!!calls?.next}
            onPrevious={() => {
              const previous = callsCursor.slice(0, -1);
              setCallsCursor(previous);
              remember(previous);
            }}
            onNext={() => {
              if (!calls?.next) return;
              const next = [...callsCursor, calls.next];
              setCallsCursor(next);
              remember(next);
            }} />
        </section>
      </div>
      <aside className="integration-sync-summary" aria-label="同步摘要">
        <section className="integration-panel">
          <div className="integration-section-head"><h2>{offsets.changes || sync.changes_more ? "本页同步摘要" : "同步摘要"}</h2></div>
          <dl className="integration-summary-counts">
            <div><dt>变更文档</dt><dd>{modified("document")}</dd></div>
            <div><dt>变更图谱</dt><dd>{modified("graph")}</dd></div>
            <div><dt>后台任务</dt><dd>{new Set(changes.filter((item) => item.kind === "job").map((item) => item.target_id)).size}</dd></div>
          </dl>
          <dl className="integration-request-facts">
            {sync.created_at && <div><dt>开始</dt><dd>{date(sync.created_at)}</dd></div>}
            {sync.closed_at && <div><dt>结束</dt><dd>{date(sync.closed_at)}</dd></div>}
          </dl>
          <details><summary>同步编号</summary><code>{sync.id}</code></details>
        </section>
        <section className="integration-panel">
          <div className="integration-section-head"><h2><GitCommitHorizontal size={19} /> 关联版本和结果</h2></div>
          {changes.length ? <ChangeLinks {...props} changes={changes} />
            : <p className="integration-context">{sync.state === "no_changes" ? "本次同步没有产生变更。" : "暂无可读结果。"}</p>}
          <Pages previous={offsets.changes > 0} next={!!sync.changes_more}
            onPrevious={() => setOffsets({ ...offsets, changes: Math.max(0, offsets.changes - 30) })}
            onNext={() => setOffsets({ ...offsets, changes: offsets.changes + 30 })} />
        </section>
      </aside>
    </div>}
  </article>;
}

type RecordPosition = {
  key: string; criteria: Record<string, string>; inputs: Record<string, string>; cursors: string[];
  focus?: string; scroll: number;
};

function useMoreRequestRows<K extends "children" | "changes">(path: string, request: Observation | undefined, kind: K) {
  type Row = NonNullable<Observation[K]>[number];
  const cursorKey = `${kind}_next_cursor` as const;
  const [page, setPage] = useState<{ base: Observation; rows: Row[]; next?: string | null }>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const active = useRef<AbortController>(null);
  const current = useRef(request);
  const base = page?.base === request ? page : undefined;
  const next = base ? base.next : request?.[cursorKey];

  useEffect(() => {
    current.current = request;
    setLoading(false);
    setError("");
    return () => active.current?.abort();
  }, [request]);

  async function load() {
    if (!request || !next || loading) return;
    const controller = new AbortController();
    active.current = controller;
    setLoading(true);
    setError("");
    try {
      const data = await api<Observation>(`${path}?${new URLSearchParams({ [kind + "_cursor"]: next })}`,
        { signal: controller.signal });
      if (current.current === request && !controller.signal.aborted) {
        setPage({ base: request, rows: [...(base?.rows ?? []), ...(data[kind] as Row[] ?? [])],
          next: data[cursorKey] });
      }
    } catch (failure) {
      if (!controller.signal.aborted) setError(errorText(failure));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  return { rows: [...(request?.[kind] as Row[] ?? []), ...(base?.rows ?? [])],
    next, loadedMore: !!base, error, loading, load };
}

function MoreRequestRows({ label, section, next, loadedMore, loading, load, error }: {
  label: string; section: string; next?: string | null; loadedMore: boolean; loading: boolean; load: () => void; error: string;
}) {
  if (!next && !loadedMore && !error) return null;
  return <div className="integration-sheet-body">
    {error && <p role="alert">{error}</p>}
    <button type="button" aria-controls={section} aria-disabled={loading || !next}
      onClick={load}>{loading ? "正在读取…" : next ? label : "已加载全部"}</button>
  </div>;
}

function UsageEditor({ path, current, refresh }: { path: string; current: Check | null; refresh: () => void }) {
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState("");
  return <form className="integration-classify" onSubmit={async (event) => {
    event.preventDefault();
    const next = new FormData(event.currentTarget).get("purpose") || null;
    if (saving || next === current) return;
    setSaving(true);
    setFailure("");
    try {
      await api(path, mutation("PATCH", { check_kind: next, previous: current }));
      refresh();
    } catch (error) {
      setFailure(errorText(error));
    } finally {
      setSaving(false);
    }
  }}>
    <label>标记本次用途<select name="purpose" defaultValue={current || ""}><CheckOptions /></select></label>
    <button type="submit" disabled={saving}>保存用途</button>
    <small>检查与验证单独展示，原始记录保留。</small>
    {failure && <p role="alert">{failure}</p>}
  </form>;
}

function RequestRecord({ route, prefix, navigate, follow, projectName, request, error, close, onChild, refresh }: Props & {
  request?: Observation; error?: string; close: () => void; onChild: (id: string) => void; refresh: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const rowsPath = `${prefix}/requests/${route.integration_record}`;
  const children = useMoreRequestRows(rowsPath, request, "children");
  const changes = useMoreRequestRows(rowsPath, request, "changes");
  useLayoutEffect(() => {
    heading.current?.closest("main")?.scrollTo(0, 0);
    heading.current?.focus({ preventScroll: true });
  }, [route.integration_record]);

  const state = history.state;
  const returnLabel = state?.vksFromSync ? "返回同步详情" : state?.vksFromRequestDetail ? "返回上一条请求" : "返回请求列表";
  const title = request ? operationTitle(request.operation) : "请求详情";
  const knownTool = !!request && toolTitle(request.operation) !== request.operation;
  const syncId = request?.sync_id;
  return <article className="integration-detail-page" aria-labelledby="integration-request-heading"
    onKeyDown={(event) => { if (event.key === "Escape") close(); }}>
    <IntegrationTrail project={projectName} label="请求详情" />
    <button type="button" className="integration-back" onClick={close}><ArrowLeft size={16} />{returnLabel}</button>
    <header className="integration-detail-title">
      <div><h1 id="integration-request-heading" ref={heading} tabIndex={-1}>{title}</h1>
        {request && <p><code>{request.operation}</code><span> · {date(request.created_at)}</span></p>}</div>
      <div>{request && <State value={request.state} />}
        <button type="button" onClick={refresh}><RefreshCw size={15} />刷新</button></div>
    </header>
    {error && <p className="integration-status" role="alert">{error}{request && "，仍显示上次读取的数据。"}</p>}
    {!request && !error && <p className="integration-status" role="status">正在读取请求详情…</p>}
    {request && <div className="integration-detail-grid">
      <div className="integration-detail-column">
        <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>执行结果</h2><p>查看连接响应、工具结果及处理耗时。</p></header>
          <div className="integration-sheet-body">
            <dl className="integration-detail-facts">
              <div><dt>调用来源</dt><dd>{sources[request.origin] || request.origin}</dd></div>
              <div><dt>调用用途</dt><dd>{purposeLabel(request)}</dd></div>
              <div><dt>读写类型</dt><dd>{accessLabel(request)}{request.access === "write" && "，实际写入请核对相关变更"}</dd></div>
              <div><dt>HTTP 状态</dt><dd>{request.http_status ?? "—"}</dd></div>
              <div><dt>工具结果</dt><dd><State value={request.state} /><GraphSaveFailure row={request} /></dd></div>
              <div><dt>处理耗时</dt><dd>{request.duration_ms == null ? "—" : `${request.duration_ms} ms`}</dd></div>
              {request.error_code && <div><dt>错误码</dt><dd><code>{request.error_code}</code></dd></div>}
            </dl>
          </div>
        </section>
        {!!children.rows.length && <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>内部请求</h2></header>
          <div id="integration-request-children"><Observations rows={children.rows} open={onChild} compact /></div>
          <MoreRequestRows {...children} label="加载更多内部请求" section="integration-request-children" />
        </section>}
      </div>
      <aside className="integration-detail-column" aria-label="关联上下文">
        <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>关联上下文</h2></header>
          <div className="integration-sheet-body">
            <dl className="integration-detail-facts">
              <div><dt>请求编号</dt><dd><code>{request.id}</code></dd></div>
              <div><dt>客户端名称</dt><dd>{request.client_label || "来源未知"}</dd></div>
            </dl>
            {request.can_classify && <UsageEditor key={request.check_kind || "regular"}
              path={rowsPath} current={request.check_kind || null} refresh={refresh} />}
            <div className="integration-tool-actions">
              {request.parent_id && <button type="button" onClick={() => onChild(request.parent_id!)}>查看主调用 <ChevronRight size={15} /></button>}
              {syncId && <button type="button" onClick={() => navigate({
                integration_tab: "sync", integration_record: syncId, integration_client: "",
              }, false, { vksIntegrationOpened: true, vksFromRequest: true })}>查看关联同步 <ChevronRight size={15} /></button>}
              {knownTool && <button type="button" onClick={() => navigate({
                integration_tab: "catalog", integration_profile: request.origin === "site" ? "site" : "", integration_tool: request.operation, integration_record: "",
              }, false, { vksToolOrigin: true, vksFromRequest: true })}>查看工具说明 <ChevronRight size={15} /></button>}
            </div>
          </div>
        </section>
        {!!changes.rows.length && <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>相关变更</h2></header>
          <div id="integration-request-changes" className="integration-sheet-body">
            <ChangeLinks {...{ prefix, route, navigate, follow }} changes={changes.rows} relatedSync={syncId} />
          </div>
          <MoreRequestRows {...changes} label="加载更多相关变更" section="integration-request-changes" />
        </section>}
      </aside>
    </div>}
  </article>;
}

function History({ prefix, route, navigate, follow, projectName, tab }: Props & { tab: "sync" | "requests" }) {
  const isSync = tab === "sync";
  const name = isSync ? "sync-sessions" : "requests";
  const client = route.integration_client;
  const id = route.integration_record;
  const positionKey = `${route.project}:${tab}:${client}`;
  const [position] = useState<RecordPosition | undefined>(() => {
    const saved = history.state?.vksIntegrationPosition as RecordPosition | undefined;
    return saved?.key === positionKey ? saved : undefined;
  });
  const [cursors, setCursors] = useState(position?.cursors || [""]);
  const cursor = cursors[cursors.length - 1];
  const [refresh, setRefresh] = useState(0);
  const [criteria, setCriteria] = useState<Record<string, string>>(position?.criteria || {});
  const [filterError, setFilterError] = useState("");
  const [operations, setOperations] = useState<string[]>([]);
  const syncKey = `${route.project}:${id}`;
  const [paging, setPaging] = useState<SyncPosition>();
  const offsets = (paging?.key === syncKey ? paging.offsets : syncPosition(route.project, id)?.offsets) ?? firstSyncPage;
  function setOffsets(next: SyncOffsets) {
    const position = syncPosition(route.project, id);
    const saved = { key: syncKey, offsets: next, calls: position?.calls ?? [""] };
    setPaging(saved);
    storeSyncPosition(saved);
  }
  const formRef = useRef<HTMLFormElement>(null);
  const frame = useRef<HTMLElement>(null);
  const restored = useRef(false);
  const searchTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const filters = new URLSearchParams({ ...criteria, ...(client && { client }), ...(cursor && { cursor }) });
  const list = useActivity<Sync[] | Observation[]>(id ? "" : `${prefix}/${name}?${filters}`, refresh);
  const syncPaging = `?events_offset=${offsets.events}&changes_offset=${offsets.changes}&failures_offset=${offsets.failures}`;
  const detail = useActivity<Sync | Observation>(id ? `${prefix}/${name}/${id}${isSync ? syncPaging : ""}` : "", refresh);
  const clients = useActivity<Client[]>(!id ? prefix + "/clients?limit=100" : "");
  const availableClients = clients?.data ?? [];
  const hasCriteria = !!client || Object.keys(criteria).length > 0;
  const scope = !criteria.purpose ? "" : criteria.purpose === "all" ? "all" : "checks";
  const advancedCount = [client, criteria.tool, criteria.since || criteria.until,
    criteria.purpose && criteria.purpose !== scope].filter(Boolean).length;
  const [expanded, setExpanded] = useState(advancedCount > 0);

  function resetFilters() {
    clearTimeout(searchTimer.current);
    if (formRef.current) for (const field of Array.from(formRef.current.elements)) {
      if ((field instanceof HTMLInputElement || field instanceof HTMLSelectElement) && field.name) field.value = "";
    }
    setFilterError("");
    setCursors([""]);
    setCriteria({});
    const saved = remember(undefined, {}, [""]);
    if (client) navigate({ integration_client: "" }, false, {
      vksIntegrationPosition: { ...saved, key: `${route.project}:${tab}:`, scroll: 0 },
    });
  }

  useEffect(() => () => clearTimeout(searchTimer.current), []);
  useEffect(() => {
    if (isSync || !list?.data?.length) return;
    const names = (list.data as Observation[]).map(({ operation }) => operation);
    setOperations((previous) => [...new Set([...previous, ...names])].sort());
  }, [isSync, list?.data]);

  function remember(focus?: string, nextCriteria = criteria, nextCursors = cursors) {
    const inputs = formRef.current ? Object.fromEntries([...new FormData(formRef.current)].map(([key, value]) =>
      [key, String(value)])) : {};
    const saved: RecordPosition = { key: positionKey, criteria: nextCriteria, cursors: nextCursors, inputs, focus,
      scroll: frame.current?.closest("main")?.scrollTop || 0 };
    history.replaceState({ ...history.state, vksIntegrationPosition: saved }, "");
    return saved;
  }

  useLayoutEffect(() => {
    if (id || restored.current || !position || !list?.data) return;
    restored.current = true;
    const main = frame.current?.closest("main");
    if (main) main.scrollTop = position.scroll;
    if (position.focus) frame.current?.querySelector<HTMLElement>(
      `[data-record-id="${CSS.escape(position.focus)}"]`,
    )?.focus({ preventScroll: true });
  }, [position, list?.data, id]);

  function open(record: string) {
    const saved = remember(record);
    navigate({ integration_record: record }, false, { vksIntegrationPosition: saved, vksIntegrationOpened: true });
  }

  function close() {
    if (history.state?.vksIntegrationOpened) history.back();
    else navigate({ integration_record: "" }, true, history.state);
  }

  const shared = { prefix, route, navigate, follow, projectName, close, refresh: () => setRefresh((value) => value + 1) };
  if (id) return isSync
    ? <SyncRecord key={id} {...shared} sync={detail?.data as Sync | undefined} error={detail?.error} reload={refresh} {...{ offsets, setOffsets }} />
    : <RequestRecord key={id} {...shared} request={detail?.data as Observation | undefined} error={detail?.error}
        onChild={(child) => navigate({ integration_record: child }, false, { vksIntegrationOpened: true, vksFromRequestDetail: true })} />;

  function changeClient(value: string) {
    const saved = remember();
    navigate({ integration_client: value }, false, {
      vksIntegrationPosition: { ...saved, key: `${route.project}:${tab}:${value}`, cursors: [""], scroll: 0 },
    });
  }

  const clientSelect = <select aria-label="筛选客户端" value={client} onChange={(event) => changeClient(event.target.value)}>
    <option value="">全部客户端</option>
    {!!client && !availableClients.some((item) => item.id === client) && <option value={client}>当前客户端</option>}
    {availableClients.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
  </select>;

  return <section ref={frame} className="integration-sheet integration-history" aria-label={isSync ? "同步记录" : "请求记录"}>
    <header className="integration-sheet-head">
      <div><h2>{isSync ? "同步记录" : "请求记录"}</h2>
        <p>{isSync ? "查看同步结果、待处理步骤和关联版本。" : "仅记录 MCP 与项目 API 调用。Studio 和 Site 的日常浏览不计入。"}</p></div>
      <div className="integration-tool-actions">
        {!isSync && <div className="integration-scopes" role="group" aria-label="请求范围">
          {[["", "常规调用"], ["checks", "检查与验证"], ["all", "全部"]].map(([value, label]) =>
            <button type="button" key={value} aria-pressed={scope === value} onClick={() => {
              const field = formRef.current?.elements.namedItem("purpose");
              if (field instanceof HTMLSelectElement) {
                field.value = value;
                field.form?.requestSubmit();
              }
            }}>{label}</button>)}
        </div>}
        {!isSync && history.state?.vksFromTool && <button type="button" onClick={() => history.back()}>
          <ArrowLeft size={15} /> 返回工具详情</button>}
        <button type="button" onClick={shared.refresh}><RefreshCw size={15} />刷新</button>
      </div>
    </header>
    {isSync ? availableClients.length > 0 || client ? <div className="integration-toolbar integration-sheet-toolbar">{clientSelect}</div> : null
    : <form ref={formRef} className="integration-sheet-toolbar"
      onSubmit={(event) => {
        event.preventDefault();
        clearTimeout(searchTimer.current);
        const data = new FormData(event.currentTarget);
        const next: Record<string, string> = {};
        const search = String(data.get("tool") || "").trim(), state = String(data.get("state") || "");
        const operation = String(data.get("operation") || "");
        const since = String(data.get("since") || ""), until = String(data.get("until") || "");
        if (since && until && new Date(since) > new Date(until)) {
          setExpanded(true);
          setFilterError("开始时间需早于或等于结束时间。");
          return;
        }
        if (/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(search)) next.request_id = search;
        else if (search) next.search = search;
        if (operation) next.tool = operation;
        if (state) next.state = state;
        for (const key of ["origin", "access", "purpose"]) {
          const value = data.get(key);
          if (value) next[key] = String(value);
        }
        if (since) next.since = new Date(since).toISOString();
        if (until) next.until = new Date(new Date(until).getTime() + 59999).toISOString();
        setFilterError("");
        setCursors([""]);
        setCriteria(next);
        remember(undefined, next, [""]);
      }}>
      <div className="integration-toolbar integration-request-filters">
        <label className="integration-list-search studio-search-field"><Search size={17} aria-hidden="true" />
          <input aria-label="搜索工具名或请求编号" name="tool" type="search" defaultValue={position?.inputs.tool}
            maxLength={180} placeholder="搜索工具名或请求编号" onChange={() => {
              clearTimeout(searchTimer.current);
              searchTimer.current = setTimeout(() => formRef.current?.requestSubmit(), 300);
            }} /></label>
        <select name="origin" aria-label="筛选来源" defaultValue={position?.inputs.origin}
          onChange={(event) => event.currentTarget.form?.requestSubmit()}>
          <option value="">全部来源</option><option value="mcp">全部 MCP</option>
          <option value="site">Site MCP</option><option value="gateway">托管 MCP</option>
          <option value="rest">直接 API</option>
        </select>
        <select name="access" aria-label="筛选读写类型" defaultValue={position?.inputs.access}
          onChange={(event) => event.currentTarget.form?.requestSubmit()}>
          <option value="">全部读写类型</option><option value="read">只读</option>
          <option value="write">可写</option><option value="unknown">未知类型</option>
        </select>
        <select aria-label="筛选调用状态" name="state" defaultValue={position?.inputs.state}
          onChange={(event) => event.currentTarget.form?.requestSubmit()}>
          <option value="">全部状态</option>
          {outcomes.map((value) => <option key={value} value={value}>{states[value]}</option>)}
        </select>
        <div className="integration-tool-actions">
          <button type="submit" hidden>应用筛选</button>
          <button type="button" aria-label="筛选" aria-expanded={expanded} aria-controls="request-more-filters"
            onClick={() => {
              setExpanded(!expanded);
              formRef.current?.requestSubmit();
            }}>
            <Filter size={15} />更多筛选{advancedCount > 0 && <span>{advancedCount}</span>}
          </button>
          {hasCriteria && <button type="button" className="integration-reset" onClick={resetFilters}>重置</button>}
        </div>
      </div>
      <div id="request-more-filters" className="integration-toolbar integration-more-filters" hidden={!expanded}>
        <label>客户端{clientSelect}</label>
        <label>工具 / 操作
          <select name="operation" aria-label="筛选工具" defaultValue={position?.inputs.operation}
            onChange={(event) => event.currentTarget.form?.requestSubmit()}>
            <option value="">全部工具</option>
            {position?.inputs.operation && !operations.includes(position.inputs.operation) &&
              <option value={position.inputs.operation}>{position.inputs.operation}</option>}
            {operations.map((item) => <option value={item} key={item}>
              {operationTitle(item) === item ? item : `${operationTitle(item)} · ${item}`}
            </option>)}
          </select>
        </label>
        <label>调用用途
          <select name="purpose" aria-label="筛选用途" defaultValue={position?.inputs.purpose}
            onChange={(event) => event.currentTarget.form?.requestSubmit()}>
            <CheckOptions /><option value="checks">检查与验证</option><option value="all">全部用途</option>
          </select>
        </label>
        <label>开始时间<input name="since" type="datetime-local" defaultValue={position?.inputs.since}
          onBlur={(event) => event.currentTarget.form?.requestSubmit()} /></label>
        <label>结束时间<input name="until" type="datetime-local" defaultValue={position?.inputs.until}
          onBlur={(event) => event.currentTarget.form?.requestSubmit()} /></label>
      </div>
      {filterError && <p role="alert">{filterError}</p>}
    </form>}
    {!isSync && history.state?.vksOverviewCheckedAt && <p className="integration-context">
      请求列表实时更新 · 概览读取于 {date(history.state.vksOverviewCheckedAt)}
    </p>}
    <CollectionNotice enabled={list?.collection} dropped={list?.dropped} />
    {list?.error && <p className="integration-status" role="alert">{list.error}</p>}
    {!list && <p className="integration-status" role="status">正在读取记录…</p>}
    {list?.data && (isSync ? <SyncTable rows={list.data as Sync[]} open={open} />
      : <Observations rows={list.data as Observation[]} open={open} empty={hasCriteria ? "没有匹配的请求记录" : undefined}
          openSync={(syncId, request) => {
            remember(request);
            navigate({ integration_tab: "sync", integration_record: syncId, integration_client: "" },
              false, { vksIntegrationOpened: true, vksFromRequestList: true });
          }} />)}
    {list?.data && <div className="integration-table-footer">
      <span>{list.data.length ? `第 ${cursors.length} 页 · 本页 ${list.data.length} 条` : "0 条记录"}</span>
      <Pages previous={!!cursor} next={!!list.next}
        onPrevious={() => {
          const pages = cursors.slice(0, -1);
          setCursors(pages);
          remember(undefined, criteria, pages);
        }}
        onNext={() => {
          if (!list.next) return;
          const pages = [...cursors, list.next];
          setCursors(pages);
          remember(undefined, criteria, pages);
        }} />
    </div>}
  </section>;
}

export default function IntegrationActivity(props: Props & { tab: Exclude<Tab, "catalog"> }) {
  if (props.tab === "overview") return <OverviewPage {...props} />;
  if (props.tab === "clients") return <ClientsPage {...props} />;
  return <History key={props.tab + ":" + props.route.integration_client} {...props} tab={props.tab} />;
}
