import { Parser } from "htmlparser2";
import { htmlTransportBytes } from "./handbookLimits";

// Read inert data blocks in a worker. Never load the HTML into a browser document.
const expansionBudget = 2 * htmlTransportBytes;
const utf8 = new TextDecoder("utf-8", { fatal: true });

class Directory extends Map<string, { group: number; category: string }> {
  present = false;
}

function blocks(html: string, types: Record<string, string>, directory?: Directory) {
  let depth = 0, nav = 0, groupDepth = 0, group = 0, category = "";
  const result = new Map<string, string>();
  const names = new Set<string>();
  let id: string | undefined;
  let duplicate = false;
  new Parser({
    onopentagname() {
      names.clear();
      duplicate = false;
    },
    onattribute(name) {
      if (names.has(name)) duplicate = true;
      names.add(name);
    },
    onopentag(name, attrs) {
      depth++;
      if (directory) {
        const classes = (attrs.class || "").split(/\s+/);
        if (!nav && name === "nav" && classes.includes("toc")) {
          directory.present = true;
          nav = depth;
        } else if (nav && !groupDepth && classes.includes("toc-group") && attrs["data-name"]) {
          category = attrs["data-name"].trim().replace(/\s+/g, " ").slice(0, 160);
          groupDepth = depth;
          group++;
        } else if (groupDepth && category && classes.includes("toc-doc") && attrs["data-doc"]) {
          const key = attrs["data-doc"];
          if (!directory.has(key)) directory.set(key, { group, category });
          if (directory.size > 5000) throw new Error("手册目录过大。");
        }
      }
      if (name !== "script" || !Object.hasOwn(types, attrs.id)) return;
      id = attrs.id;
      if (duplicate || names.has("src") || result.has(id) || attrs.type !== types[id])
        throw new Error("手册数据节点重复或格式不正确。");
      result.set(id, "");
    },
    ontext(value) {
      if (id) result.set(id, result.get(id)! + value);
    },
    onclosetag(name, implied) {
      if (depth === groupDepth) groupDepth = 0;
      if (depth === nav) nav = 0;
      depth--;
      if (name !== "script" || !id) return;
      if (implied) throw new Error("手册数据不完整。");
      result.set(id, result.get(id)!.trim());
      id = undefined;
    },
  }, {decodeEntities:true}).end(html);
  return result;
}

function decode(value: string, max: number) {
  if (typeof value !== "string" || value.length > Math.ceil(max / 3) * 4) throw new Error("手册数据过大。");
  const data = atob(value);
  if (data.length > max) throw new Error("手册数据过大。");
  const raw = new Uint8Array(data.length);
  for (let i = 0; i < data.length; i++) raw[i] = data.charCodeAt(i);
  return raw;
}

async function digest(raw: Uint8Array<ArrayBuffer>) {
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", raw));
  return Array.from(hash, b => b.toString(16).padStart(2, "0")).join("");
}

async function extract(file: File) {
  if (!file.size || file.size > htmlTransportBytes) throw new Error("手册大小超出限制。");
  const html = utf8.decode(await file.arrayBuffer());
  const outer = blocks(html, {
    "fh-pack-meta": "application/json",
    "fh-pack-data": "application/octet-stream",
    "vks-template-data": "application/json",
    prototypePackPayload: "application/octet-stream",
  });
  const metadata = outer.get("fh-pack-meta");
  const encoded = outer.get("fh-pack-data");
  if (outer.has("prototypePackPayload")) throw new Error("请将原型连接到交互原型来源。");
  if (!metadata && !encoded && outer.has("vks-template-data")) return null;
  if (!metadata || !encoded) throw new Error("未找到云收费手册的内嵌文档。请核对所选文件，未上传原件。");
  const meta = JSON.parse(metadata);
  if (meta?.format !== "fh-gzip-html-1") throw new Error("手册压缩格式不受支持，请检查导出版本。");
  if (!Number.isSafeInteger(meta.bytes) || meta.bytes < 1) throw new Error("手册未声明有效的解压大小。");
  if (meta.bytes > expansionBudget)
    throw new Error(`手册声明解压后为 ${(meta.bytes / 1048576).toFixed(1)} MiB，超过安全解压容量 ${expansionBudget / 1048576} MiB。`);
  const stream = new Blob([decode(encoded, htmlTransportBytes)]).stream().pipeThrough(new DecompressionStream("gzip"));
  const reader = stream.getReader();
  const raw = new Uint8Array(meta.bytes);
  let offset = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (offset + value.length > raw.length) {
      await reader.cancel();
      throw new Error("手册展开长度与声明不符。");
    }
    raw.set(value, offset);
    offset += value.length;
  }
  if (offset !== meta.bytes || await digest(raw) !== meta.sha256) throw new Error("手册完整性校验失败。");
  const directory = new Directory();
  const source = blocks(utf8.decode(raw), {"source-data": "application/json"}, directory).get("source-data");
  if (!source) throw new Error("手册缺少 Markdown 原文。");
  const index = JSON.parse(source);
  const rows = Object.entries(index) as [string, {path: string; sha256: string; base64: string}][];
  if (Array.isArray(index) || !rows.length || rows.length > 4999) throw new Error("手册文档数量无效。");
  const seen = new Set<string>();
  const members = [];
  let total = 0;
  const order = new Map([...directory.keys()].map((key, i) => [key, i]));
  rows.sort(([a], [b]) => (order.get(a) ?? Infinity) - (order.get(b) ?? Infinity));
  for (const [key, row] of rows) {
    const path = row.path;
    if (typeof path !== "string" || !/\.(md|markdown)$/i.test(path) || path !== path.normalize() ||
        /[\\\x00-\x1f\x7f]|^[A-Za-z]:/.test(path) || path.split("/").some(s => !s || s === "." || s === "..") ||
        seen.has(path.toLowerCase())) throw new Error("手册路径重复或不合法。");
    seen.add(path.toLowerCase());
    const bytes = decode(row.base64, 32 * 1024 * 1024);
    total += bytes.length;
    if (total > 100 * 1024 * 1024) throw new Error("手册正文超过 100 MiB。");
    if (await digest(bytes) !== row.sha256 || utf8.decode(bytes).includes("\0")) throw new Error("手册正文校验失败。");
    const placement = directory.get(key) ?? (directory.present ? {group: 0} : {});
    members.push({...placement, path: "handbook/" + path, size: bytes.length, digest: row.sha256, body: new Blob([bytes])});
  }
  return members;
}

self.onmessage = async (event: MessageEvent<File>) => {
  try {
    self.postMessage({ members: await extract(event.data) });
  } catch (e) {
    self.postMessage({ error: e instanceof Error && e.constructor === Error ? e.message : "手册无法解码，请检查文件格式和完整性。" });
  }
};

export {};
