import { readingNote } from "./readingNote.ts";
import { showSelectionMenu } from "./selectionMenu.ts";
import { openImagePreview as imageDialog } from "./imagePreview.ts";
import { stripCitationRevisionIds } from "./citationRevisionIds.ts";
import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";
import { gfmFootnote } from "micromark-extension-gfm-footnote";
import { gfmFootnoteFromMarkdown } from "mdast-util-gfm-footnote";
import remarkMath from "remark-math";
import remarkRehype from "remark-rehype";
import rehypeRaw from "rehype-raw";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkCjkFriendlyGfm from "remark-cjk-friendly-gfm-strikethrough";
import katex from "katex";
import DOMPurify from "dompurify";
import { common, createLowlight } from "lowlight";
import { MAX_SVG_LENGTH, validateDiagramSource } from "./diagram-policy.ts";

const parser = unified()
  .use(remarkParse)
  .use(remarkGfm)
  .use(remarkMath)
  .use(remarkCjkFriendly)
  .use(remarkCjkFriendlyGfm);
const convert = unified()
  .use(remarkRehype, {
    allowDangerousHtml: true,
    handlers: {
      math(_state, node) {
        return {
          type: "element",
          tagName: "div",
          properties: { dataVksMath: node.value, dataVksDisplay: true },
          children: [],
          position: node.position,
        };
      },
      inlineMath(_state, node) {
        return {
          type: "element",
          tagName: "span",
          properties: { dataVksMath: node.value },
          children: [],
          position: node.position,
        };
      },
    },
  })
  .use(rehypeRaw);
const lowlight = createLowlight(common);
let sequence = 0;
const allowed = new Set(
  "a p div span h1 h2 h3 h4 h5 h6 strong b em i u del s sup sub blockquote ul ol li table caption colgroup col thead tbody tfoot tr th td pre code br hr details summary kbd samp var time input section dl dt dd figure figcaption".split(
    " ",
  ),
);
const active = new Set(
  "script style iframe object embed link meta base form button textarea select video audio source picture svg math canvas".split(
    " ",
  ),
);
const element = (tag, attributes = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes))
    if (value !== undefined && value !== null)
      node.setAttribute(name, String(value));
  for (const child of children.flat(Infinity))
    if (child !== undefined && child !== null)
      node.append(
        typeof child === "string" ? document.createTextNode(child) : child,
      );
  return node;
};

function safeCss(css) {
  const local = css.replace(/url\(\s*["']?#[a-z_][\w:.-]*["']?\s*\)/gi, "");
  return !/url\s*\(|@import|@font-face|expression\s*\(|behavior\s*:|\\/i.test(
    local.replace(/\/\*[\s\S]*?\*\//g, ""),
  );
}
function sanitizedSvg(source) {
  if (source.length > MAX_SVG_LENGTH || /<!DOCTYPE|<!ENTITY/i.test(source))
    throw new Error("图表输出无效或过大");
  const cleaned = DOMPurify.sanitize(source, {
    USE_PROFILES: { svg: true, svgFilters: true },
    FORBID_TAGS: [
      "script",
      "foreignObject",
      "image",
      "use",
      "a",
      "animate",
      "animateMotion",
      "set",
      "iframe",
      "object",
      "embed",
    ],
    FORBID_ATTR: ["href", "xlink:href", "src"],
  });
  const doc = new DOMParser().parseFromString(cleaned, "image/svg+xml");
  const root = doc.documentElement;
  if (
    doc.querySelector("parsererror") ||
    root.localName !== "svg" ||
    root.namespaceURI !== "http://www.w3.org/2000/svg"
  )
    throw new Error("图表格式无效");
  const box = root.getAttribute("viewBox")?.trim().split(/[ ,]+/).map(Number);
  if (
    box &&
    (box.length !== 4 ||
      box.some((n) => !Number.isFinite(n)) ||
      box[2] <= 0 ||
      box[3] <= 0 ||
      box[2] > 8192 ||
      box[3] > 8192)
  )
    throw new Error("图表尺寸超限");
  if (box) {
    root.setAttribute("width", box[2]);
    root.setAttribute("height", box[3]);
    root.setAttribute(
      "style",
      (root.getAttribute("style") || "").replace(/max-width\s*:[^;]+;?/gi, ""),
    );
  }
  for (const node of [root, ...root.querySelectorAll("*")]) {
    if (node.localName === "style" && !safeCss(node.textContent || ""))
      throw new Error("图表包含外部资源");
    for (const attribute of [...node.attributes]) {
      if (/^on/i.test(attribute.name)) node.removeAttribute(attribute.name);
      if (!safeCss(attribute.value)) throw new Error("图表包含外部资源");
    }
  }
  root.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  return new XMLSerializer().serializeToString(root);
}

let engine;
async function diagramEngine() {
  if (!engine)
    engine = (async () => {
      const compressed = Uint8Array.from(atob(__VKS_MERMAID_GZIP__), (c) =>
        c.charCodeAt(0),
      );
      return new TextDecoder().decode(
        await new Response(
          new Blob([compressed])
            .stream()
            .pipeThrough(new DecompressionStream("gzip")),
        ).arrayBuffer(),
      );
    })();
  return engine;
}
let activeDiagrams = 0;
const diagramQueue = [];
function nextDiagram() {
  while (activeDiagrams < 2 && diagramQueue.length) diagramQueue.shift()();
}
function renderDiagram(source, figure) {
  return new Promise((resolve, reject) => {
    diagramQueue.push(async () => {
      if (!figure.isConnected) {
        reject(new Error("已取消"));
        nextDiagram();
        return;
      }
      activeDiagrams++;
      const nonce = crypto.randomUUID(),
        frame = element("iframe", {
          title: "本地图表渲染器",
          sandbox: "allow-scripts",
          "aria-hidden": "true",
          tabindex: "-1",
        });
      frame.style.cssText =
        "display:block!important;position:fixed;left:0;top:0;width:1400px;height:1200px;border:0;opacity:0;pointer-events:none";
      let finished = false,
        timer,
        check;
      const finish = (error, svg) => {
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        clearInterval(check);
        window.removeEventListener("message", receive);
        frame.remove();
        activeDiagrams--;
        nextDiagram();
        error ? reject(error) : resolve(svg);
      };
      const receive = async (event) => {
        if (
          event.source !== frame.contentWindow ||
          event.origin !== "null" ||
          event.data?.nonce !== nonce
        )
          return;
        if (event.data.type === "ready") {
          try {
            const runtime = await diagramEngine();
            if (!finished)
              frame.contentWindow.postMessage({ nonce, runtime, source }, "*");
          } catch {
            finish(new Error("本地图表引擎未能打开"));
          }
        } else if (event.data.type === "result") {
          if (typeof event.data.svg === "string") {
            try {
              finish(null, sanitizedSvg(event.data.svg));
            } catch {
              finish(new Error("图表输出无法安全显示"));
            }
          } else finish(new Error("图表未能渲染，请检查语法或查看源码"));
        }
      };
      window.addEventListener("message", receive);
      const boot = `const nonce=${JSON.stringify(nonce)};let accepted=false;window.addEventListener('message',async event=>{if(accepted||event.source!==parent||event.data?.nonce!==nonce||typeof event.data.runtime!=='string')return;accepted=true;try{const script=document.createElement('script');script.textContent=event.data.runtime;document.head.append(script);const svg=await window.VksReaderDiagram(event.data.source);parent.postMessage({nonce,type:'result',svg},'*')}catch{parent.postMessage({nonce,type:'result',error:true},'*')}});parent.postMessage({nonce,type:'ready'},'*');`;
      frame.srcdoc =
        "<!doctype html><meta charset=\"utf-8\"><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none';script-src 'unsafe-inline';style-src 'unsafe-inline';img-src data: blob:;font-src data:;connect-src 'none';object-src 'none';base-uri 'none';frame-src 'none'\"><body><script>" +
        boot +
        "<" +
        "/script></body>";
      timer = setTimeout(
        () => finish(new Error("图表渲染超时，可展开源码查看")),
        15000,
      );
      check = setInterval(() => {
        if (!figure.isConnected) finish(new Error("已取消"));
      }, 150);
      document.body.append(frame);
    });
    nextDiagram();
  });
}
function diagram(source) {
  const figure = element("figure", {
    class: "md-diagram",
    "aria-label": "Mermaid 图表",
  });
  const status = element(
    "p",
    { class: "md-diagram-status", role: "status" },
    "正在本地生成图表…",
  );
  const details = element(
    "details",
    {},
    element("summary", {}, "查看图表源码"),
    element("pre", {}, element("code", {}, source)),
  );
  figure.append(
    element("figcaption", { class: "md-diagram-head" }, "流程与关系图"),
    status,
    details,
  );
  const problem = validateDiagramSource("mermaid", source);
  if (problem) {
    status.textContent = problem;
    details.open = true;
    return figure;
  }
  const begin = async () => {
    try {
      const svg = await renderDiagram(source, figure);
      if (!figure.isConnected) return;
      const raw = new TextEncoder().encode(svg);
      let encoded = "";
      for (let index = 0; index < raw.length; index += 32768)
        encoded += String.fromCharCode(...raw.subarray(index, index + 32768));
      const uri = "data:image/svg+xml;base64," + btoa(encoded);
      const image = element("img", {
        src: uri,
        alt: "Mermaid 图表",
        loading: "lazy",
      });
      const show = () =>
        imageDialog(uri, "Mermaid 图表", image.ownerDocument, image);
      image.tabIndex = 0;
      image.title = "点击查看大图";
      image.setAttribute("aria-haspopup", "dialog");
      image.addEventListener("click", show);
      image.addEventListener("keydown", (event) => {
        if (["Enter", " "].includes(event.key)) {
          event.preventDefault();
          show();
        }
      });
      const enlarge = element(
        "button",
        { type: "button", "aria-label": "查看图表大图" },
        "放大查看 ↗",
      );
      enlarge.addEventListener("click", show);
      figure.querySelector("figcaption").append(enlarge);
      status.replaceWith(
        element(
          "div",
          { class: "md-diagram-image" },
          image,
          element(
            "small",
            { class: "md-media-hint" },
            "点图放大 · 适应窗口或按宽度查看细节",
          ),
        ),
      );
    } catch (error) {
      if (figure.isConnected) {
        status.textContent = error.message;
        details.open = true;
      }
    }
  };
  const observer = new IntersectionObserver(
    (entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        observer.disconnect();
        begin();
      }
    },
    { rootMargin: "350px" },
  );
  // Observe after the host has attached the returned fragment.
  setTimeout(() => {
    if (figure.isConnected) observer.observe(figure);
    else observer.disconnect();
  }, 0);
  return figure;
}

function math(source, display) {
  const node = element(display ? "div" : "span", {
    class: display ? "math-display" : "math-inline",
  });
  try {
    if (source.length > 8000) throw new Error();
    katex.render(source, node, {
      displayMode: display,
      trust: false,
      strict: "ignore",
      throwOnError: true,
      maxExpand: 1000,
      maxSize: 20,
      output: "htmlAndMathml",
    });
  } catch {
    node.classList.add("math-error");
    node.textContent = source;
    node.setAttribute("title", "公式未能渲染，保留原始表达式");
  }
  return node;
}

const definitionCache = new Map();
function definitionsFrom(source) {
  if (definitionCache.has(source)) return definitionCache.get(source);
  const result = parser
    .parse(source)
    .children.filter((node) =>
      ["definition", "footnoteDefinition"].includes(node.type),
    )
    .map((node) => ({
      key: node.type + ":" + node.identifier,
      signature: JSON.stringify(node, (name, value) =>
        name === "position" ? undefined : value,
      ),
      raw: source.slice(node.position.start.offset, node.position.end.offset),
    }));
  definitionCache.set(source, result);
  if (definitionCache.size > 16)
    definitionCache.delete(definitionCache.keys().next().value);
  return result;
}
function parseWithReferences(source, sources = []) {
  const original = parser.parse(source);
  const isDefinition = (node) =>
    ["definition", "footnoteDefinition"].includes(node.type);
  const known = new Set(
    original.children
      .filter(isDefinition)
      .map((node) => node.type + ":" + node.identifier),
  );
  const extras = new Map();
  for (const reference of sources.filter(Boolean)) {
    if (reference === source) continue;
    for (const entry of definitionsFrom(reference)) {
      if (known.has(entry.key)) continue;
      const previous = extras.get(entry.key);
      if (!previous) extras.set(entry.key, entry);
      else if (previous.signature !== entry.signature)
        extras.set(entry.key, { ...previous, ambiguous: true });
    }
  }
  const candidates = [...extras.values()].filter((entry) => !entry.ambiguous);
  if (!candidates.length) return original;
  const parsed = parser.parse(
    source + "\n\n" + candidates.map((entry) => entry.raw).join("\n\n"),
  );
  const found = new Set(
    parsed.children
      .filter(isDefinition)
      .map((node) => node.type + ":" + node.identifier),
  );
  // An unfinished streamed code fence or HTML block must never swallow source
  // definitions and turn them into unrelated body text in the answer.
  return candidates.every((entry) => found.has(entry.key)) ? parsed : original;
}

const wikiPattern = /!?\[\[([^\[\]\r\n]{1,4096})\]\]/gu;

function wikiTokens(source, node) {
  const base = node.position?.start?.offset;
  if (base === undefined || node.value !== source.slice(base, node.position.end.offset)) return [];
  return [...node.value.matchAll(wikiPattern)].flatMap((match) => {
    if (!match[1].trim()) return [];
    const encoded = encodeURIComponent(match[1]).replace(/[!'()*]/g, (char) =>
      "%" + char.codePointAt(0).toString(16).toUpperCase());
    return [{
      start: base + match.index, end: base + match.index + match[0].length, rawHref: match[1],
      href: (match[0].startsWith("!") ? "vks:embed/wiki/" : "vks:wiki/") + encoded,
    }];
  });
}

function decorateOccurrences(source, root, options) {
  if (!options.embedCard && !source.includes("[[")) return;
  const inline = new Set(["p", "div", "li", "td", "th", "blockquote"]);
  function visit(parent) {
    const canPlace = parent.type === "root" || inline.has(parent.tagName);
    const children = parent.children.flatMap((node) => {
      if (node.type === "element") {
        const card = canPlace && node.tagName === "a" && options.embedCard?.(node.position);
        if (card) return [{ type: "embedCard", card, position: node.position }];
        return ["a", "pre", "code", "math"].includes(node.tagName) || literalHtml.has(node.tagName) ? [node] : visit(node);
      }
      if (node.type !== "text" || !node.value.includes("[[")) return [node];
      const parts = [];
      const base = node.position?.start?.offset;
      let last = 0;
      for (const match of wikiTokens(source, node)) {
        const start = match.start - base, end = match.end - base;
        if (start > last) parts.push({ type: "text", value: node.value.slice(last, start) });
        const position = { start: { offset: match.start, line: node.position.start.line }, end: { offset: match.end } };
        const card = canPlace && options.embedCard?.(position);
        parts.push(card ? { type: "embedCard", card, position } : {
          type: "element", tagName: "a", properties: { href: match.href }, position,
          children: [{ type: "text", value: match.rawHref }],
        });
        last = end;
      }
      if (!last) return [node];
      if (last < node.value.length) parts.push({ type: "text", value: node.value.slice(last) });
      return parts;
    });
    if (parent.tagName === "p" && children.some((node) => node.type === "embedCard")) {
      const ordered = [];
      let paragraph = [];
      const flush = () => {
        if (paragraph.some((node) => node.type !== "text" || node.value.trim()))
          ordered.push({ ...parent, children: paragraph });
        paragraph = [];
      };
      for (const node of children) {
        if (node.type === "embedCard") { flush(); ordered.push(node); }
        else paragraph.push(node);
      }
      flush();
      return ordered;
    }
    parent.children = children;
    return [parent];
  }
  visit(root);
}

function render(source, options = {}) {
  const prefix = "vks-md-" + ++sequence + "-";
  const referenceSources =
    options.referenceSources ||
    (options.referenceSource ? [options.referenceSource] : []);
  const ast = parseWithReferences(String(source || ""), referenceSources);
  const tree = convert.runSync(ast),
    root = element("div", { class: "rich-markdown" });
  decorateOccurrences(String(source || ""), tree, options);
  const ids = new Map();
  const collect = (node) => {
    if (node.properties?.id)
      ids.set(
        String(node.properties.id),
        prefix + String(node.properties.id).replace(/[^a-z0-9_-]/gi, "-"),
      );
    for (const child of node.children || []) collect(child);
  };
  collect(tree);
  const renderText = (value) => {
    if (
      !options.openSection ||
      (!options.citations?.length && !options.markMissingCitations)
    )
      return document.createTextNode(value);
    const result = document.createDocumentFragment();
    let index = 0;
    for (const match of value.matchAll(/\[(\d+)\]/g)) {
      result.append(document.createTextNode(value.slice(index, match.index)));
      const number = Number(match[1]);
      const reference = options.citations?.[number - 1];
      if (reference) {
        const link = element(
          "button",
          { type: "button", class: "citation-inline" },
          match[0],
        );
        link.addEventListener("click", () => options.openSection(reference.id));
        result.append(link);
      } else if (options.markMissingCitations && number > 0) {
        result.append(
          element(
            "span",
            { class: "citation-missing" },
            match[0] + "（原文缺失）",
          ),
        );
      } else result.append(document.createTextNode(match[0]));
      index = match.index + match[0].length;
    }
    result.append(document.createTextNode(value.slice(index)));
    return result;
  };
  const renderChildren = (node, plain = false) => {
    const children = node.children || [];
    const visible = options.hideCitationRevisionIds && !plain && node.tagName !== "pre"
      ? stripCitationRevisionIds(children)
      : children;
    return visible.map((child) => nodeToDom(child, plain));
  };
  const nodeToDom = (node, plain = false) => {
    if (node.type === "embedCard") return node.card();
    if (node.type === "text")
      return plain
        ? document.createTextNode(node.value)
        : renderText(node.value);
    if (node.type !== "element") return document.createDocumentFragment();
    const tag = node.tagName.toLowerCase(),
      props = node.properties || {};
    if (props.dataVksMath !== undefined)
      return math(
        String(props.dataVksMath),
        props.dataVksDisplay !== undefined,
      );
    if (tag === "img") {
      const alt = String(props.alt || "文档图片"),
        uri = options.resolveImage?.(String(props.src || ""));
      if (!uri)
        return element(
          "span",
          { class: "md-image-note", role: "status" },
          `${alt}（图片未包含在当前资料中）`,
        );
      const image = element("img", {
        src: uri,
        alt,
        loading: "lazy",
        class: "md-image",
        referrerpolicy: "no-referrer",
      });
      if (props.title) image.title = String(props.title);
      const show = () => imageDialog(uri, alt, image.ownerDocument, image);
      image.tabIndex = 0;
      image.setAttribute("aria-haspopup", "dialog");
      image.addEventListener("click", show);
      image.addEventListener("keydown", (event) => {
        if (["Enter", " "].includes(event.key)) {
          event.preventDefault();
          show();
        }
      });
      image.addEventListener(
        "error",
        () =>
          image.replaceWith(
            element(
              "span",
              { class: "md-image-note" },
              `${alt}（图片未能打开）`,
            ),
          ),
        { once: true },
      );
      return image;
    }
    if (tag === "pre" && node.children?.[0]?.tagName === "code") {
      const code = node.children[0],
        language = String(
          code.properties?.className?.find((c) => c.startsWith("language-")) ||
            "",
        )
          .slice(9)
          .toLowerCase();
      const value =
        code.children
          ?.map((n) => n.value || "")
          .join("")
          .replace(/\n$/, "") || "";
      if (language === "mermaid") {
        if (options.deferDiagrams)
          return element(
            "figure",
            { class: "md-diagram md-diagram-deferred" },
            element(
              "figcaption",
              { class: "md-diagram-head" },
              "Mermaid 图表 · 回答结束后绘制",
            ),
            element("pre", {}, element("code", {}, value)),
          );
        return diagram(value);
      }
      if (["math", "latex", "tex"].includes(language)) return math(value, true);
      const result = element("code", {
        class: language ? "language-" + language : undefined,
      });
      if (language && lowlight.registered(language) && value.length < 100000) {
        try {
          const highlighted = lowlight.highlight(language, value);
          for (const child of highlighted.children)
            result.append(nodeToDom(child, true));
        } catch {
          result.textContent = value;
        }
      } else result.textContent = value;
      return element(
        "pre",
        {},
        language
          ? element("span", { class: "md-code-language" }, language)
          : null,
        result,
      );
    }
    if (!allowed.has(tag) || active.has(tag)) {
      const raw =
        node.position?.start?.offset !== undefined
          ? String(source).slice(
              node.position.start.offset,
              node.position.end.offset,
            )
          : "";
      return element(
        "code",
        { class: "md-unsupported-html" },
        raw || (node.children || []).map((n) => n.value || "").join(""),
      );
    }
    if (tag === "input") {
      if (props.type !== "checkbox") return document.createDocumentFragment();
      const input = element("input", {
        type: "checkbox",
        disabled: "",
        "aria-label": props.checked ? "已完成" : "未完成",
      });
      input.checked = !!props.checked;
      return input;
    }
    if (/^h[1-6]$/.test(tag) && options.title && tag === "h1") {
      const label = (node.children || []).map((n) => n.value || "").join("");
      if (label.trim() === options.title.trim())
        return document.createDocumentFragment();
    }
    const attributes = {};
    if (tag === "blockquote") {
      const note = readingNote(node);
      if (note) attributes["data-reading-note"] = note;
    }
    if (props.id && ids.has(String(props.id)))
      attributes.id = ids.get(String(props.id));
    if (props.title) attributes.title = String(props.title);
    if (tag === "ol" && Number.isInteger(props.start) && props.start > 0)
      attributes.start = props.start;
    if (tag === "li" && props.className?.includes("task-list-item"))
      attributes.class = "task-list-item";
    if (tag === "section" && props.dataFootnotes !== undefined)
      attributes.class = "footnotes";
    if (
      tag === "span" &&
      props.className?.every((c) => /^hljs-[a-z-]+$/.test(c))
    )
      attributes.class = props.className.join(" ");
    if (["th", "td"].includes(tag)) {
      for (const field of ["colSpan", "rowSpan"])
        if (
          Number.isInteger(props[field]) &&
          props[field] > 0 &&
          props[field] < 100
        )
          attributes[field.toLowerCase()] = props[field];
    }
    const result = element(
      tag === "h1" && options.title ? "h2" : tag,
      attributes,
    );
    if (
      ["th", "td"].includes(tag) &&
      ["left", "center", "right"].includes(props.align)
    )
      result.style.textAlign = props.align;
    if (tag === "details") result.open = !!props.open;
    if (tag === "a") {
      const href = String(props.href || "");
      const frozen = options.referenceLink?.(href, node.position);
      if (frozen?.referenceId) result.dataset.vksReference = frozen.referenceId;
      if (!frozen && href.startsWith("#") && ids.has(href.slice(1))) {
        result.href = "#" + ids.get(href.slice(1));
        result.addEventListener("click", (event) => {
          event.preventDefault();
          document
            .getElementById(ids.get(href.slice(1)))
            ?.scrollIntoView({ block: "center" });
        });
      } else if (frozen || options.link) {
        const target = frozen || options.link(href);
        if (target?.choose) {
          if (target.status) result.dataset.readStatus = target.status;
          result.href = "#";
          result.setAttribute("aria-haspopup", "dialog");
          result.addEventListener("click", (event) => {
            event.preventDefault();
            target.choose(event.currentTarget);
          });
        } else if (target?.section || target?.document) {
          if (target.document && !target.section) result.dataset.readRevision = target.document;
          result.href = "#" + new URLSearchParams(
            target.section ? { section: target.section } : { doc: target.document },
          );
          result.addEventListener("click", (event) => {
            event.preventDefault();
            if (target.activate) target.activate(event.currentTarget);
            else if (target.section) options.openSection?.(target.section);
            else options.openDocument?.(target.document);
          });
        } else if (target?.href) {
          result.href = target.href;
          result.target = "_blank";
          result.rel = "noopener noreferrer";
        }
      }
    }
    for (const child of renderChildren(
      node,
      plain || ["code", "pre", "a"].includes(tag),
    ))
      result.append(child);
    return tag === "table"
      ? element("div", { class: "md-table-scroll" }, result)
      : result;
  };
  if (options.sections?.length) {
    let current, currentId;
    const choices = options.sections;
    const groups = new Map();
    for (const node of tree.children) {
      if (node.properties?.dataFootnotes !== undefined) {
        root.append(nodeToDom(node));
        continue;
      }
      const line = node.position?.start?.line || 0;
      const section =
        [...choices]
          .reverse()
          .find((section) => (section.start_line || 1) <= line) || choices[0];
      if (currentId !== section.id) {
        currentId = section.id;
        current =
          groups.get(currentId) ||
          element("section", {
            id: "section-" + section.id,
            "data-section-id": section.id,
          });
        if (!groups.has(currentId)) {
          groups.set(currentId, current);
          root.append(current);
        }
      }
      current.append(nodeToDom(node));
    }
    for (const section of choices) {
      const block = [...root.children].find(
        (node) => node.dataset.sectionId === section.id,
      );
      if (block) options.sectionLinks?.(section, block);
    }
  } else for (const child of tree.children) root.append(nodeToDom(child));
  return root;
}

// Validate frozen occurrences against authored Markdown, including literal math
// and rendered footnotes, before matching their exact DOM positions.
function captureDestination(token) {
  const href = this.resume();
  const node = this.stack[this.stack.length - 1];
  node.url = href;
  node.rawHref = this.sliceSerialize(token);
}
const destinations = {
  exit: { resourceDestinationString: captureDestination, definitionDestinationString: captureDestination },
};
const referenceParser = parser().data("fromMarkdownExtensions", [destinations]);
const previousReferenceParser = unified().use(remarkParse)
  .data("micromarkExtensions", [gfmFootnote()])
  .data("fromMarkdownExtensions", [gfmFootnoteFromMarkdown(), destinations]);
const literalHtml = new Set(["code", "pre", "script", "style", "template", "textarea", "iframe", "noscript", "object"]);
function documentLinkPositions(source, previousSyntax = false) {
  const links = new Map(), definitions = new Map(), references = [];
  const syntax = (previousSyntax ? previousReferenceParser : referenceParser).parse(source);
  const footnotes = new Map(), usedFootnotes = new Set();
  let hasHtml = false;
  function visit(node, insideLink = false) {
    if (!previousSyntax && !insideLink && node.type === "text" && node.value.includes("[[")) {
      for (const link of wikiTokens(source, node)) links.set(link.start, link);
    }
    if (node.type === "footnoteDefinition") {
      if (!footnotes.has(node.identifier)) footnotes.set(node.identifier, node);
      return;
    }
    if (node.type === "footnoteReference") usedFootnotes.add(node.identifier);
    if (node.type === "link") {
      const start = node.position.start.offset, end = node.position.end.offset;
      // CommonMark URI autolinks preserve the spelling between the brackets.
      const rawHref = source[start] === "<" ? source.slice(start + 1, end - 1) : node.rawHref;
      links.set(start, { end, href: node.url, rawHref });
    } else if (node.type === "linkReference") references.push(node);
    else if (node.type === "definition" && !definitions.has(node.identifier)) definitions.set(node.identifier, node);
    else if (node.type === "html" && /<(?:a|code|pre|script|style|template|textarea|iframe|noscript|object)\b/i.test(node.value)) hasHtml = true;
    for (const child of node.children || []) visit(child, insideLink || ["link", "linkReference"].includes(node.type));
  }
  visit(syntax);
  for (const id of usedFootnotes) {
    for (const child of footnotes.get(id)?.children || []) visit(child);
  }
  for (const node of references) {
    const definition = definitions.get(node.identifier);
    if (definition && !/^\[\d+\]$/.test(source.slice(node.position.start.offset, node.position.end.offset)))
      links.set(node.position.start.offset, { end: node.position.end.offset, href: definition.url, rawHref: definition.rawHref });
  }
  if (!hasHtml) return links;

  function visitHtml(node, literal = false) {
    literal ||= literalHtml.has(node.tagName);
    if (node.tagName === "a" && typeof node.properties?.href === "string" && node.position) {
      const start = node.position.start.offset;
      if (literal) links.delete(start);
      else if (/^<a\b/i.test(source.slice(start, start + 3))) {
        let end = node.position.end.offset;
        const open = /<a\b(?:[^>"']|"[^"]*"|'[^']*')*>/iy;
        open.lastIndex = start;
        const tag = open.exec(source);
        if (tag) {
          const close = /<\/a\s*>/iy;
          close.lastIndex = source.lastIndexOf("</", end - 1);
          // An implicitly closed HTML anchor has only an opening-tag locator.
          if (close.lastIndex < start || !close.test(source) || close.lastIndex !== end) end = open.lastIndex;
          const attrs = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
          for (const attr of tag[0].slice(2).matchAll(attrs)) {
            if (attr[1].toLowerCase() !== "href") continue;
            links.set(start, { end, href: node.properties.href, rawHref: attr[2] ?? attr[3] ?? attr[4] ?? "" });
            break;
          }
        }
      }
    }
    for (const child of node.children || []) visitHtml(child, literal);
  }
  visitHtml(convert.runSync(syntax));
  return links;
}

const referenceCache = new Map();
function imageReferences(source, referenceSources = []) {
  if (typeof referenceSources === "string")
    referenceSources = [referenceSources];
  const key = source + "\0" + referenceSources.join("\0");
  if (referenceCache.has(key)) return referenceCache.get(key);
  const tree = convert.runSync(
    parseWithReferences(String(source || ""), referenceSources),
  );
  const references = new Set();
  const visit = (node) => {
    if (node.tagName === "img" && typeof node.properties?.src === "string")
      references.add(node.properties.src);
    for (const child of node.children || []) visit(child);
  };
  visit(tree);
  referenceCache.set(key, references);
  if (referenceCache.size > 16)
    referenceCache.delete(referenceCache.keys().next().value);
  return references;
}
window.VksReaderMarkdown = {
  render,
  sanitizedSvg,
  imageReferences,
  documentLinkPositions,
  showSelectionMenu,
};
