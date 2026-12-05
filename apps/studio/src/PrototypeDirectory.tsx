import { useState } from "react";
import { useGraphResource } from "./businessGraph";
import "./PrototypeDirectory.css";

type Package = { id: string; package_key?: string; name: string };
type Page = { page_ref: string; label: string; menu_group?: string };
type PageList = { items: Page[]; total: number; next_offset?: number };
const pageSize = 50;
const packageKey = (pack: Package) => pack.package_key || pack.id;

export default function PrototypeDirectory({
  packages, primaryPackage, pagesPath, selectionVersion, onOpen, onImport, onRetry,
}: {
  packages?: Package[];
  primaryPackage?: string;
  pagesPath: string;
  selectionVersion?: number;
  onOpen: (packageKey: string, pageRef?: string) => void;
  onImport?: () => void;
  onRetry?: () => void;
}) {
  const [selection, setSelection] = useState("");
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const pack = packages?.find((row) => packageKey(row) === selection) ||
    packages?.find((row) => packageKey(row) === primaryPackage) || packages?.[0];
  const key = pack ? packageKey(pack) : "";
  const params = new URLSearchParams({ directory: "true", package: key, query, offset: String(offset), limit: String(pageSize) });
  const response = useGraphResource<PageList>(pack ? pagesPath + "&" + params : "", `${selectionVersion}:${retry}`);
  const listing = response.phase === "ready" ? response.data : undefined;
  const groups = new Map<string, Page[]>();
  for (const page of listing?.items || []) {
    const label = page.menu_group || "";
    const group = groups.get(label);
    if (group) group.push(page);
    else groups.set(label, [page]);
  }

  return (
    <section className="prototype-directory" aria-labelledby="prototype-directory-title">
      <header className="prototype-directory-header">
        <div>
          <h1 id="prototype-directory-title">原型目录</h1>
          {pack && packages?.length === 1 && <p>{pack.name}</p>}
        </div>
        {pack && <button type="button" onClick={() => onOpen(key)}>打开原型包</button>}
      </header>
      {!packages ? (
        onRetry ? <button type="button" onClick={onRetry}>重新打开项目资料</button> : <p role="status">正在打开项目资料…</p>
      ) : !pack ? (
        <>
          <p>当前范围没有可查看的原型。</p>
          {onImport && <button type="button" onClick={onImport}>导入项目资料</button>}
        </>
      ) : (
        <>
          <div className="prototype-directory-controls">
            {packages.length > 1 && <select aria-label="选择原型包" value={key} onChange={(event) => {
              setSelection(event.currentTarget.value);
              setOffset(0);
            }}>
              {packages.map((row) => <option key={row.id} value={packageKey(row)}>{row.name}</option>)}
            </select>}
            <form role="search" onSubmit={(event) => {
              event.preventDefault();
              setQuery(input.trim());
              setOffset(0);
            }}>
              <input type="search" aria-label="搜索原型页面" placeholder="搜索原型页面" maxLength={160}
                value={input} onChange={(event) => {
                  setInput(event.currentTarget.value);
                  if (!event.currentTarget.value) {
                    setQuery("");
                    setOffset(0);
                  }
                }} />
              <button type="submit">搜索</button>
            </form>
          </div>
          {response.phase === "loading" && <p role="status">正在载入原型页面…</p>}
          {(response.phase === "failed" || response.phase === "unavailable") && <p role="alert">无法读取原型页面。 <button type="button" onClick={() => setRetry(retry + 1)}>重试</button></p>}
          {listing && groups.size === 0 && <p role="status">{query ? "没有匹配的原型页面。" : "此原型包暂无登记页面。"}</p>}
          {[...groups].map(([group, pages]) => (
            <section key={group} className="prototype-directory-group" aria-label={group || "原型页面"}>
              {group && <h2>{group}</h2>}
              <ul>
                {pages.map((page) => (
                  <li key={page.page_ref}>
                    <button type="button" onClick={() => onOpen(key, page.page_ref)}>{page.label}</button>
                  </li>
                ))}
              </ul>
            </section>
          ))}
          {listing && (offset > 0 || listing.next_offset != null) && (
            <nav className="prototype-directory-pagination" aria-label="原型页面分页">
              <button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - pageSize))}>上一页</button>
              <span>{offset + 1}–{offset + listing.items.length} / {listing.total}</span>
              <button type="button" disabled={listing.next_offset == null}
                onClick={() => setOffset(listing.next_offset ?? offset)}>下一页</button>
            </nav>
          )}
        </>
      )}
    </section>
  );
}
