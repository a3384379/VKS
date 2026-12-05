import { History, Network, Search } from "lucide-react";
import { useState } from "react";
import { date } from "../../web/src/api";

type Document = { id: string; revision_id: string; name: string; path: string; package_id?: string | null };
type Package = { id: string; name: string; revision?: { created_at?: string } | null };

export function GraphMaterialPanel<T extends Package>({ documents, packages, onOpen, onHistory, more, onMore }: {
  documents: Document[];
  packages: T[];
  onOpen: (revision: string) => void;
  onHistory?: (item: T) => void;
  more?: boolean;
  onMore?: () => void;
}) {
  const [showHistory, setShowHistory] = useState(false);
  const [query, setQuery] = useState("");
  const sources = new Map(packages.map((item) => [item.id, item]));
  const modules = new Map<string, Document[]>();
  for (const document of documents) {
    const label = document.name.replace(/\s*[·｜|—-]?\s*VKS 图谱资料补充\s*$/u, "").trim() || document.name;
    const group = modules.get(label) || [];
    group.push(document);
    modules.set(label, group);
  }

  if (!documents.length && !packages.length) {
    return <section className="materials-card" aria-label="图谱资料"><p className="materials-message">暂无图谱资料。</p></section>;
  }

  const term = query.trim().toLocaleLowerCase();
  const visibleModules = [...modules].filter(([label]) => label.toLocaleLowerCase().includes(term))
    .sort(([a], [b]) => a.localeCompare(b, "zh-CN"));
  return <article className="materials-card materials-graph-library" aria-labelledby="graph-material-title">
    <header className="materials-graph-heading">
      <div className="materials-name">
        <span className="materials-icon graph"><Network size={19} aria-hidden="true" /></span>
        <div><h2 id="graph-material-title">图谱补充资料</h2><small>{modules.size} 个模块 · {documents.length} 份原文</small></div>
      </div>
      {!!packages.length && <button className="materials-graph-history" type="button" aria-expanded={showHistory}
        onClick={() => setShowHistory((open) => !open)}>
        <History size={16} aria-hidden="true" /> 历史批次
      </button>}
    </header>
    {showHistory && packages.length > 0 ? <section className="materials-graph-body" aria-label="历史批次">
      <ul className="materials-graph-history-list">{packages.map((item) => <li key={item.id}>
        <span>{item.name}</span>
        {item.revision?.created_at && <time dateTime={item.revision.created_at}>{date(item.revision.created_at)}</time>}
        {onHistory && <button id={`material-history-${item.id}`} type="button" onClick={() => onHistory(item)}>查看历史</button>}
      </li>)}</ul>
      {more && <button type="button" onClick={onMore}>加载更多历史</button>}
    </section> : <div className="materials-graph-body">
      {documents.length > 0 && <label className="materials-search materials-graph-search">
        <Search size={16} aria-hidden="true" />
        <input type="search" aria-label="搜索图谱模块" placeholder="搜索图谱模块" value={query}
          onChange={(event) => setQuery(event.target.value)} />
      </label>}
      {visibleModules.length > 0 ? <div className="materials-graph-modules">
        {visibleModules.map(([label, group]) => <details key={label} className="materials-graph-module">
          <summary><span>{label}</span><small>{group.length} 份</small></summary>
          <ul>{group.map((document) => {
            const source = document.package_id ? sources.get(document.package_id) : undefined;
            return <li key={document.revision_id}>
              <button type="button" onClick={() => onOpen(document.revision_id)}>打开原文</button>
              <span>{source?.revision?.created_at
                ? <time dateTime={source.revision.created_at}>{date(source.revision.created_at)}</time>
                : document.path.split("/").at(-1)}</span>
              {source && onHistory && <button type="button" onClick={() => onHistory(source)}>资料历史</button>}
            </li>;
          })}</ul>
        </details>)}
      </div> : <p className="materials-muted" role="status">
        {documents.length ? "没有匹配的图谱模块。" : "当前范围没有可查看的原文。"}
      </p>}
    </div>}
  </article>;
}
