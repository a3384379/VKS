import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Activity, ArrowLeft, Braces, ChevronRight, Code2, Copy, History, Laptop2, LayoutGrid, Search } from "lucide-react";
import { ApiError, api } from "../../web/src/api";
import { exactLocationUrl, type Route } from "./studioNavigation";
import { commonTools, toolSummary, toolTitle } from "./toolPresentation";
import IntegrationActivity, { IntegrationTrail, integrationTabs } from "./IntegrationActivity";
import "./IntegrationCenter.css";

type Tool = {
  name: string;
  description: string;
  read_only: boolean | null;
  required_scopes: string[];
  can_attempt: boolean | null;
};
type Entry = { profile: string; label: string; tool_count?: number };
type Catalog = {
  manifest: { profile: string; label: string; version: string; digest: string; source: string; note: string; checked_at: string; contract_version: string; tool_count: number;
    resource_count: number; prompt_count: number };
  profiles: Entry[];
  tools: Tool[];
  total: number;
  next_offset: number | null;
};
type ToolDetail = Tool & { manifest: Catalog["manifest"]; entries: Entry[]; input_schema: unknown; output_schema: unknown };
type Props = { projectName?: string; showTasks?: () => void; follow?: (target: Partial<Route>) => void; route: Route; navigate: (patch: Partial<Route>, replace?: boolean, state?: object) => void };

const navigationIcons = { overview: LayoutGrid, catalog: Code2, clients: Laptop2, requests: Activity, sync: History };
const sections: { label: string; matches: RegExp }[] = [
  { label: "文档与关联", matches: /document|binding|reference|(?:^|_)links?(?:_|$)|knowledge_(?:schema|view)|import_bundle/ },
  { label: "原型与图谱", matches: /prototype|graph|scenario|action_context|business_flow|journey|capture/ },
  { label: "版本与恢复", matches: /version|snapshot|restore|drift/ },
  { label: "同步与任务", matches: /sync|job|task|maintenance|analyze_snapshot|knowledge_changes/ },
  { label: "离线与侧栏", matches: /vks_library|open_vks_(?:workspace|studio)/ },
];
const defaultSection = "项目与检索";
const sectionNames = [defaultSection, ...sections.map((section) => section.label)];
const sectionFor = (name: string) => {
  if (/version(?:_document|_documents)$/.test(name)) return "版本与恢复";
  if (/vks_library|open_vks_(?:workspace|studio)/.test(name)) return "离线与侧栏";
  if (/business_graph.*supplements/.test(name)) return "原型与图谱";
  if (name === "import_documents") return "文档与关联";
  return sections.find((section) => section.matches.test(name))?.label ?? defaultSection;
};

function message(error: unknown) {
  if (error instanceof ApiError && error.status === 404) return "当前服务版本未提供此接入入口或详情。";
  return error instanceof Error ? error.message : "无法读取接入信息";
}

function effect(tool: Tool) {
  return tool.read_only === true ? "read" : tool.read_only === false ? "write" : "unknown";
}

function EffectLabel({ tool }: { tool: Tool }) {
  const value = effect(tool);
  return <span className="integration-effect" data-effect={value}>
    {value === "read" ? "读取" : value === "write" ? "写入" : "依入口而定"}
  </span>;
}

function jsonRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

function schemaType(schema: unknown): string {
  const value = jsonRecord(schema);
  if (typeof value.type === "string") return value.type === "array" && value.items
    ? `array · ${schemaType(value.items)}` : value.type;
  if (Array.isArray(value.type)) return value.type.join(" / ");
  if (typeof value.$ref === "string") return value.$ref.split("/").at(-1) || "object";
  const variants = Array.isArray(value.anyOf) ? value.anyOf : value.oneOf;
  if (Array.isArray(variants)) return [...new Set(variants.map(schemaType))].join(" / ");
  return "—";
}

function callExample(tool: ToolDetail, profile: string) {
  if (profile === "baseline" || tool.can_attempt === false) return "";
  const schema = jsonRecord(tool.input_schema);
  const properties = jsonRecord(schema.properties);
  const args = Object.fromEntries((Array.isArray(schema.required) ? schema.required : [])
    .filter((name): name is string => typeof name === "string" && Object.hasOwn(properties, name))
    .map((name) => {
      const property = jsonRecord(properties[name]);
      const value = property.example ?? (Array.isArray(property.examples) ? property.examples[0] : undefined) ??
        property.default ?? (Array.isArray(property.enum) ? property.enum[0] : undefined);
      return [name, value ?? `<${name}>`];
    }));
  return JSON.stringify({ name: tool.name, arguments: args }, null, 2);
}

function InputParameters({ schema }: { schema: unknown }) {
  const input = jsonRecord(schema);
  const required = new Set(Array.isArray(input.required) ? input.required : []);
  const parameters = Object.entries(jsonRecord(input.properties))
    .sort(([first], [second]) => Number(required.has(second)) - Number(required.has(first)));
  return <section className="integration-parameters">
    <h3>输入参数</h3>
    {parameters.length ? <ul>{parameters.map(([key, value]) => {
      const property = jsonRecord(value);
      return <li key={key}>
        <div><code>{key}</code>{required.has(key) && <strong>必填</strong>}<span>{schemaType(value)}</span></div>
        {typeof property.description === "string" && <p>{property.description}</p>}
      </li>;
    })}</ul> : <p className="integration-context">此契约没有列出独立输入字段。</p>}
    <details><summary>输入 JSON Schema</summary><pre>{JSON.stringify(schema, null, 2)}</pre></details>
  </section>;
}

export default function IntegrationCenter({ route, navigate, follow, showTasks, projectName }: Props) {
  const prefix = `/api/v5/projects/${route.project}/integrations`;
  const tab = integrationTabs.find(([key]) => key === route.integration_tab)?.[0] || "overview";
  const label = integrationTabs.find(([key]) => key === tab)![1];
  const activity = { prefix, route, navigate, follow, showTasks, projectName };
  if (tab === "catalog" && route.integration_tool) return <section className="integration-center">
    <ToolPage key={route.integration_tool} {...activity} />
  </section>;
  if ((tab === "sync" || tab === "requests") && route.integration_record) return <section className="integration-center">
    <IntegrationActivity {...activity} tab={tab} />
  </section>;
  return <section className="integration-center">
    <IntegrationTrail project={projectName} label={label} />
    <header className="integration-title"><h1>接入中心</h1><p>查看工具调用、资料同步和版本变更。</p></header>
    <nav className="integration-tabs" aria-label="接入中心">
      {integrationTabs.map(([id, title]) => {
        const Icon = navigationIcons[id];
        return <button type="button" key={id} aria-current={tab === id ? "page" : undefined}
          onClick={() => navigate({
            integration_tab: id, integration_tool: "", integration_record: "", integration_client: "",
          })}><Icon size={17} aria-hidden="true" />{title}</button>;
      })}
    </nav>
    {tab === "catalog" ? <CatalogPage key={route.integration_profile} {...activity} />
      : <IntegrationActivity {...activity} tab={tab} />}
  </section>;
}

async function loadCatalog(path: string, signal: AbortSignal) {
  const first = await api<Catalog>(path + "&limit=100", { signal });
  const tools = [...first.tools];
  let offset = first.next_offset;
  while (offset !== null) {
    const page = await api<Catalog>(`${path}&limit=100&offset=${offset}`, { signal });
    tools.push(...page.tools);
    offset = page.next_offset;
  }
  return { ...first, tools };
}

type CatalogPosition = {
  key: string; query: string; category: string; access: string; page: number; scroll: number; focus?: string;
};
const catalogPageSize = 8;
const commonOrder = new Map(commonTools.map((name, index) => [name, index]));

function CatalogPage({ prefix, route, navigate }: Props & { prefix: string }) {
  const profile = route.integration_profile || "all";
  const key = route.project + ":" + profile;
  const [position] = useState<CatalogPosition | undefined>(() => {
    const saved = history.state?.vksCatalogPosition as CatalogPosition | undefined;
    return saved?.key === key ? saved : undefined;
  });
  const [query, setQuery] = useState(position?.query || "");
  const [category, setCategory] = useState(position?.category || "");
  const [access, setAccess] = useState(position?.access || "");
  const [page, setPage] = useState(position?.page || 0);
  const [catalog, setCatalog] = useState<Catalog>();
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const root = useRef<HTMLElement>(null);
  const resultsHeading = useRef<HTMLParagraphElement>(null);
  const restored = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    setError("");
    const params = new URLSearchParams({ profile });
    loadCatalog(`${prefix}/catalog?${params}`, controller.signal).then((result) => {
      if (!controller.signal.aborted) setCatalog(result);
    }).catch((reason) => {
      if (!controller.signal.aborted) setError(message(reason));
    });
    return () => controller.abort();
  }, [prefix, profile, reload]);

  useLayoutEffect(() => {
    if (!catalog || !position || restored.current) return;
    restored.current = true;
    const host = root.current?.closest("main");
    if (host) host.scrollTop = position.scroll;
    if (position.focus) root.current?.querySelector<HTMLElement>(
      `[data-tool-name="${CSS.escape(position.focus)}"]`,
    )?.focus({ preventScroll: true });
  }, [catalog, position]);

  function remember(patch: Partial<CatalogPosition> = {}) {
    const saved: CatalogPosition = {
      key, query, category, access, page, scroll: root.current?.closest("main")?.scrollTop || 0, ...patch,
    };
    history.replaceState({ ...history.state, vksCatalogPosition: saved }, "");
    return saved;
  }

  function changePage(next: number) {
    setPage(next);
    remember({ page: next });
    resultsHeading.current?.focus();
  }

  const terms = query.trim().toLowerCase().split(/\s+/u).filter(Boolean);
  const tools = catalog?.tools ?? [];
  const results = tools.filter((tool) => {
    const searchable = `${toolTitle(tool.name)} ${tool.name} ${tool.description}`.toLowerCase();
    return (!access || effect(tool) === access) && (!category || sectionFor(tool.name) === category)
      && terms.every((term) => searchable.includes(term));
  }).sort((a, b) => (commonOrder.get(a.name) ?? commonTools.length) -
    (commonOrder.get(b.name) ?? commonTools.length));
  const start = page * catalogPageSize;
  const visible = results.slice(start, start + catalogPageSize);
  const profiles = catalog?.profiles ?? [];
  const summary = profiles.filter(({ profile }) => ["full", "requirements-readonly", "site"].includes(profile));
  return <section ref={root} className="integration-sheet integration-catalog" aria-label="MCP 工具目录">
    <header className="integration-sheet-head">
      <h2>工具目录</h2>
      {summary.length > 0 && <p>{summary.map(({ label, tool_count }) => `${label} ${tool_count} 项`).join(" · ")}
        {profile === "all" ? "。同名工具按入口查看各自的参数。" : ""}</p>}
    </header>
    <div className="integration-sheet-body">
      <div className="integration-toolbar">
        <label className="integration-list-search studio-search-field">
          <Search size={17} aria-hidden="true" />
          <input type="search" aria-label="搜索工具名或中文用途" placeholder="搜索工具名或中文用途" maxLength={160}
            value={query} onChange={(event) => {
              setQuery(event.target.value); setPage(0); remember({ query: event.target.value, page: 0 });
            }} />
        </label>
        <select aria-label="接入入口" value={route.integration_profile} disabled={!catalog}
          onChange={(event) => {
            const selection = event.target.value;
            const saved = remember();
            navigate({ integration_profile: selection }, false, {
              vksCatalogPosition: { ...saved, key: route.project + ":" + (selection || "all"), page: 0, scroll: 0 },
            });
          }}>
          <option value="">全部入口</option>
          {profiles.map((entry) => <option key={entry.profile} value={entry.profile}>{entry.label}</option>)}
        </select>
        <select aria-label="业务分类" value={category} onChange={(event) => {
          setCategory(event.target.value); setPage(0); remember({ category: event.target.value, page: 0 });
        }}>
          <option value="">全部分类</option>
          {sectionNames.map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
        <select aria-label="操作类型" value={access} onChange={(event) => {
          setAccess(event.target.value); setPage(0); remember({ access: event.target.value, page: 0 });
        }}>
          <option value="">全部操作</option><option value="read">读取</option>
          <option value="write">写入</option><option value="unknown">依入口而定</option>
        </select>
      </div>
      {error && <div className="integration-status" role="alert">{error}
        <button type="button" onClick={() => setReload((value) => value + 1)}>重试</button></div>}
      {!catalog && !error && <p className="integration-status" role="status">正在读取工具目录…</p>}
      {catalog && <>
        <p className="integration-catalog-count" ref={resultsHeading} tabIndex={-1} role="status">
          {visible.length ? `当前显示 ${start + 1}–${start + visible.length} 项` : "当前显示 0 项"}
          {" / "}{catalog.manifest.label}共 {tools.length} 项工具
          {results.length !== tools.length && ` · 匹配 ${results.length} 项`}
        </p>
        {visible.length ? <ul className="integration-tool-grid">{visible.map((tool) => {
          const target = { analysis: route.analysis, integration_tab: "catalog", view: "integrations",
            integration_profile: route.integration_profile, integration_tool: tool.name };
          return <li key={tool.name}><a className="integration-tool-card" data-tool-name={tool.name}
            aria-label={toolTitle(tool.name) + " · " + tool.name} href={exactLocationUrl(route, target)}
            onClick={(event) => {
              if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              const saved = remember({ focus: tool.name });
              navigate(target, false, { vksCatalogPosition: saved, vksToolOrigin: true });
            }}>
            <div><Code2 size={19} aria-hidden="true" /><EffectLabel tool={tool} /></div>
            <h3>{toolTitle(tool.name)}</h3>
            <code>{tool.name}</code>
            <p>{toolSummary(tool.name, tool.description)}</p>
          </a></li>;
        })}</ul> : <div className="integration-empty">
          <Search size={22} aria-hidden="true" /><strong>没有匹配的工具</strong>
          <button type="button" onClick={() => {
            setQuery(""); setCategory(""); setAccess(""); setPage(0);
            remember({ query: "", category: "", access: "", page: 0 });
          }}>清除筛选</button>
        </div>}
        {results.length > catalogPageSize && <nav className="integration-catalog-pagination" aria-label="工具目录分页">
          <button type="button" disabled={!page} onClick={() => changePage(page - 1)}>上一页</button>
          <span>{page + 1} / {Math.ceil(results.length / catalogPageSize)}</span>
          <button type="button" disabled={start + catalogPageSize >= results.length}
            onClick={() => changePage(page + 1)}>下一页</button>
        </nav>}
      </>}
    </div>
  </section>;
}

function ToolPage({ prefix, route, navigate, projectName }: Props & { prefix: string }) {
  const selected = route.integration_tool;
  const profile = route.integration_tool_profile || route.integration_profile || "all";
  const [detail, setDetail] = useState<ToolDetail>();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    setDetail(undefined);
    setError("");
    setNotice("");
    api<ToolDetail>(`${prefix}/catalog/tools/${encodeURIComponent(selected)}?${new URLSearchParams({ profile })}`,
      { signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) setDetail(result);
    }).catch((reason) => {
      if (!controller.signal.aborted) setError(message(reason));
    });
    return () => controller.abort();
  }, [prefix, profile, selected]);

  useLayoutEffect(() => {
    heading.current?.closest("main")?.scrollTo(0, 0);
    heading.current?.focus({ preventScroll: true });
  }, [selected]);

  function goBack() {
    if (history.state?.vksToolOrigin) history.back();
    else navigate({ integration_tool: "" }, true);
  }

  async function copy(value: string, label: string) {
    try {
      await navigator.clipboard.writeText(value);
      setNotice(`已复制${label}。`);
    } catch {
      setNotice("无法访问剪贴板，可选中文本手动复制。");
    }
  }

  function openRequests() {
    navigate({ integration_tab: "requests", integration_tool: "", integration_record: "", integration_client: "" }, false, {
      vksFromTool: selected,
      vksIntegrationPosition: {
        key: `${route.project}:requests:`, criteria: { tool: selected }, inputs: { tool: selected },
        cursors: [""], scroll: 0,
      },
    });
  }

  const example = detail ? callExample(detail, detail.manifest.profile) : "";
  return <article className="integration-detail-page" aria-labelledby="integration-tool-heading"
    onKeyDown={(event) => { if (event.key === "Escape") goBack(); }}>
    <IntegrationTrail project={projectName} label="工具详情" />
    <button type="button" className="integration-back" onClick={goBack}><ArrowLeft size={16} />
      {history.state?.vksFromRequest ? "返回请求详情" : "返回工具目录"}</button>
    <header className="integration-detail-title">
      <div><h1 ref={heading} tabIndex={-1} id="integration-tool-heading">{toolTitle(selected)}</h1><code>{selected}</code></div>
      <div><span className="integration-pill">{sectionFor(selected)}</span>{detail && <EffectLabel tool={detail} />}</div>
    </header>
    {error && <p className="integration-status" role="alert">{error}</p>}
    {!detail && !error && <p className="integration-status" role="status">正在读取工具契约…</p>}
    {detail && <div className="integration-detail-grid">
      <div className="integration-detail-column">
        <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>工具说明</h2><p>{detail.description}</p></header>
          <div className="integration-sheet-body"><InputParameters schema={detail.input_schema} />
            {detail.output_schema != null && <details><summary>输出 JSON Schema</summary><pre>{JSON.stringify(detail.output_schema, null, 2)}</pre></details>}
          </div>
        </section>
        {example && <section className="integration-sheet">
          <header className="integration-sheet-head"><h2><Braces size={18} /> 调用示例</h2>
            <button type="button" onClick={() => void copy(example, "调用示例")}><Copy size={15} /> 复制示例</button>
          </header>
          <div className="integration-sheet-body">
            <p className="integration-context">将尖括号内的占位值替换成项目的实际参数。</p>
            <pre>{example}</pre>
          </div>
        </section>}
      </div>
      <aside className="integration-detail-column" aria-label="工具入口和操作">
        <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>接入入口</h2></header>
          <div className="integration-sheet-body">
            <select aria-label="工具适用入口" value={detail.manifest.profile}
              onChange={(event) => navigate({ integration_tool_profile: event.target.value }, true, history.state)}>
              {detail.entries.map((entry) => <option value={entry.profile} key={entry.profile}>{entry.label}</option>)}
            </select>
            <p className="integration-context">{detail.manifest.note}</p>
            {detail.can_attempt === false && <p role="status">当前项目权限不足。</p>}
            {detail.required_scopes.length > 0 && <div className="integration-scope-list">
              {detail.required_scopes.map((scope) => <code key={scope}>{scope}</code>)}
            </div>}
          </div>
        </section>
        <section className="integration-sheet">
          <header className="integration-sheet-head"><h2>操作</h2></header>
          <div className="integration-sheet-body integration-tool-actions">
            <button type="button" onClick={() => void copy(selected, "工具名")}><Copy size={15} /> 复制工具名</button>
            <button type="button" onClick={openRequests}>查看调用记录 <ChevronRight size={15} /></button>
            {notice && <p role="status">{notice}</p>}
          </div>
        </section>
      </aside>
    </div>}
  </article>;
}
