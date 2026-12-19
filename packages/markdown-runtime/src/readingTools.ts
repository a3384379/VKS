// Presentation only. Keep original anchors, offsets, selection and click handlers intact.
const options = {
  size: ["字号", "15", "16", "17", "18", "19", "20", "21"],
  height: ["行距", "1.6", "1.8", "2"],
  width: ["行宽", "自适应", "36", "42", "48", "56"],
  font: ["字体", "系统黑体", "宋体"],
  theme: ["纸张", "明亮", "暖纸", "深色"],
  rail: ["本篇目录", "自动", "收起", "展开"],
  structure: ["内容", "精读排版", "原文排版"],
};
const defaults = {
  size: "17",
  height: "1.8",
  width: "自适应",
  font: "系统黑体",
  theme: "明亮",
  rail: "自动",
  structure: "精读排版",
};
type Key = keyof typeof defaults;
const keys = Object.keys(defaults) as Key[];
const storage = "vks.reading.preferences.v2";
export function preferences(raw: string | null) {
  const result = { ...defaults };
  try {
    const saved = JSON.parse(raw || "{}");
    for (const key of keys)
      if (options[key].slice(1).includes(saved[key])) result[key] = saved[key];
  } catch {
    /* Invalid or unavailable local preferences. */
  }
  return result;
}
export function readingPurpose(title: string) {
  if (/面试|个人贡献|技术难点|复盘/.test(title))
    return ["复盘与面试", "回顾实践经验"];
  if (/日志|告警|异常|监控|审计/.test(title))
    return ["排查问题", "查找异常线索"];
  if (/线程池|异步/.test(title)) return ["排查问题", "追踪异步调用"];
  if (/完成判定|结果判定/.test(title)) return ["排查问题", "确认业务结果"];
  if (/入门|快速开始|使用指南/.test(title)) return ["开始使用", "了解操作步骤"];
  if (/架构|技术方案|系统设计/.test(title)) return ["技术设计", "了解设计思路"];
  return ["相关资料", ""];
}
export function comparison(text: string) {
  // Only split repeated, explicitly delimited pairs. Never infer missing fields.
  const sentences = text.match(/[^。！？]+[。！？]?/gu) || [];
  for (const sentence of sentences) {
    const rows = sentence.replace(/[。！？]$/u, "").split("；");
    if (rows.length < 3 || rows.length > 10) continue;
    const matches = rows.map((row) =>
      /^([^，；：]{1,10}问题给|[^，；：]{1,10}：)(.{1,36})$/u.exec(row.trim()),
    );
    if (matches.every(Boolean))
      return {
        sentence,
        rows: matches.map((m) => [m![1].replace(/给$|：$/u, ""), m![2]]),
      };
  }
  return null;
}
function node<K extends keyof HTMLElementTagNameMap>(tag: K, text = "") {
  const el = document.createElement(tag);
  el.textContent = text;
  return el;
}
type Related = {
  id: string;
  title: string;
  open: () => void;
  excerpt?: (signal: AbortSignal) => Promise<string>;
};
export function suggestReading(subject: string, candidates: Related[]) {
  // Prefer distinctive adjacent characters. Skip generic headings and duplicate titles.
  const tokens = (value: string) => {
    const parts =
      value
        .slice(0, 140)
        .toLowerCase()
        .match(/[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}/g) || [];
    return new Set(
      parts.flatMap((word) =>
        /^[a-z0-9]/.test(word)
          ? [word]
          : Array.from({ length: word.length - 1 }, (_, i) =>
              word.slice(i, i + 2),
            ),
      ),
    );
  };
  const base = tokens(subject);
  const seen = new Set<string>([subject]);
  return candidates
    .flatMap((item) => {
      if (seen.has(item.title)) return [];
      seen.add(item.title);
      const overlap = [...tokens(item.title)].filter((token) =>
        base.has(token),
      );
      return overlap.length >= 2 || overlap.some((t) => t.length >= 4)
        ? [{ item, score: overlap.length }]
        : [];
    })
    .sort((a, b) => b.score - a.score)
    .slice(0, 3)
    .map((r) => r.item);
}
function directoryResize(book: HTMLElement) {
  const side = book.querySelector<HTMLElement>(".hb-sidebar");
  if (!side) return;
  const handle = node("input");
  handle.type = "range";
  handle.className = "reading-resize";
  handle.min = "210";
  handle.max = "410";
  handle.step = "10";
  handle.setAttribute("aria-label", "文章目录宽度");
  const key = "vks.reading.sidebar";
  let start = 0,
    width = 264;
  const resize = (n: number) => {
    handle.value = String(n);
    book.style.setProperty("--rd-side", handle.value + "px");
  };
  try {
    resize(Number(localStorage.getItem(key)) || 264);
  } catch {
    resize(264);
  }
  const persist = () => {
    try {
      localStorage.setItem(key, handle.value);
    } catch {
      /* session only */
    }
  };
  handle.onpointerdown = (e) => {
    e.preventDefault();
    start = e.clientX;
    width = side.offsetWidth;
    handle.setPointerCapture(e.pointerId);
  };
  handle.onpointermove = (e) => {
    if (handle.hasPointerCapture(e.pointerId))
      resize(width + e.clientX - start);
  };
  handle.onlostpointercapture = persist;
  handle.oninput = () => {
    resize(Number(handle.value));
    persist();
  };
  side.append(handle);
  return handle;
}

export function mountReading(
  article: HTMLElement,
  pane: HTMLElement,
  scope: string,
  related: () => Related[],
) {
  const book = article.closest<HTMLElement>(".vks-handbook");
  const resize = book && directoryResize(book);
  const host = book?.querySelector<HTMLElement>(".hb-actions") || article;
  const settings = node("button", "Aa");
  settings.type = "button";
  settings.className = "reading-settings";
  settings.title = "阅读设置";
  settings.setAttribute("aria-label", "阅读设置");
  const panel = node("div");
  panel.className = "reading-options";
  panel.setAttribute("popover", "auto");
  panel.setAttribute("role", "group");
  panel.setAttribute("aria-label", "阅读设置");
  settings.popoverTargetElement = panel;
  const search=host.querySelector(":scope > .hb-search-launch");
  if (search) search.after(settings);
  else host.prepend(settings);
  panel.addEventListener("keydown",e=>{
    if(e.key==="Escape")e.stopPropagation();
  });
  article.append(panel);
  const heading = node("strong", "阅读设置");
  panel.append(heading);
  const controls = new Map<Key, HTMLSelectElement>();
  let prefs = preferences(null);
  try {
    prefs = preferences(localStorage.getItem(storage));
  } catch {
    /* session only */
  }
  const toc = article.querySelector<HTMLDetailsElement>(".article-toc");
  const initial = toc?.open || !!(book && pane.clientWidth >= 1010);
  const owner = book || pane;
  const links: HTMLAnchorElement[] = [];
  const generated: HTMLElement[] = [];
  function apply() {
    for (const key of keys) controls.get(key)!.value = prefs[key];
    article.style.setProperty("--rd-size", prefs.size + "px");
    article.style.setProperty("--rd-leading", prefs.height);
    article.style.setProperty(
      "--rd-width",
      prefs.width === "自适应"
        ? Math.min(1080, Number(prefs.size) * (book ? 62 : 52)) + "px"
        : Number(prefs.width) * Number(prefs.size) + "px",
    );
    article.style.setProperty(
      "--rd-font",
      prefs.font === "宋体"
        ? '"Songti SC",SimSun,serif'
        : '-apple-system,"PingFang SC","Microsoft YaHei",sans-serif',
    );
    owner.dataset.readPaper = prefs.theme;
    article.dataset.readLayout = prefs.structure;
    article.dataset.readRail = prefs.rail;
    if (toc)
      toc.open = prefs.rail === "自动" ? !!initial : prefs.rail === "展开";
  }
  function save() {
    const top = pane.getBoundingClientRect().top;
    const current = Array.from(
      article.querySelectorAll<HTMLElement>(".markdown > section"),
    ).find((s) => s.getBoundingClientRect().bottom > top);
    const before = current?.getBoundingClientRect().top;
    apply();
    if (current && before != null)
      pane.scrollTop += current.getBoundingClientRect().top - before;
    try {
      localStorage.setItem(storage, JSON.stringify(prefs));
    } catch {
      /* session only */
    }
  }
  for (const key of keys) {
    const [caption, ...choices] = options[key];
    const label = node("label", caption),
      select = node("select");
    controls.set(key, select);
    for (const value of choices)
      select.add(
        new Option(
          value + (key === "width" && value !== "自适应" ? " 字" : key === "size" ? " px" : ""),
          value,
        ),
      );
    select.onchange = () => {
      prefs[key] = select.value;
      save();
    };
    label.append(select);
    panel.append(label);
  }
  const reset = node("button", "恢复默认"),
    done = node("button", "完成");
  reset.type = done.type = "button";
  reset.onclick = () => {
    prefs = { ...defaults };
    save();
  };
  done.onclick = () => panel.hidePopover();
  panel.append(reset, done);
  apply();
  const body = article.querySelector<HTMLElement>(":scope > .markdown");
  // Request an excerpt only on deliberate hover/focus, using the host-resolved revision.
  const events = new AbortController();
  let pending: AbortController | undefined;
  let delay = 0;
  const candidates = related();
  const byId = new Map(candidates.map((c) => [c.id, c]));
  const tip = node("div");
  tip.className = "reading-excerpt";
  tip.hidden = true;
  tip.setAttribute("role", "status");
  article.append(tip);
  function clearPreview() {
    clearTimeout(delay);
    pending?.abort();
    pending = undefined;
    tip.hidden = true;
    tip.textContent = "";
  }
  function bindPreview(trigger: HTMLElement, target: Related | undefined) {
    if (!target?.excerpt) return;
    const show = () => {
      clearPreview();
      if (article.dataset.readLayout !== "精读排版") return;
      const controller = new AbortController();
      pending = controller;
      delay = window.setTimeout(async () => {
        try {
          const raw = await target.excerpt!(controller.signal);
          if (
            controller.signal.aborted ||
            !trigger.isConnected ||
            !trigger.matches(":hover, :focus")
          )
            return;
          const line = raw
            .slice(0, 3000)
            .split(/\r?\n/)
            .map((s) => s.trim())
            .find((s) => s.length > 5 && !/^[#<!`|~-]/.test(s));
          if (!line) return;
          tip.replaceChildren(
            node("strong", target.title),
            node("p", line.slice(0, 130) + (line.length > 130 ? "…" : "")),
          );
          tip.hidden = false;
          const rect = trigger.getBoundingClientRect();
          tip.style.left =
            Math.max(
              8,
              Math.min(rect.left, innerWidth - tip.offsetWidth - 12),
            ) + "px";
          tip.style.top =
            Math.max(
              8,
              rect.top > tip.offsetHeight + 12
                ? rect.top - tip.offsetHeight - 6
                : rect.bottom + 6,
            ) + "px";
        } catch {
          /* Preview is optional. Preserve the original navigation. */
        }
      }, 350);
    };
    for (const name of ["pointerenter", "focus"])
      trigger.addEventListener(name, show, { signal: events.signal });
    for (const name of ["pointerleave", "blur", "click"])
      trigger.addEventListener(name, clearPreview, { signal: events.signal });
  }
  article.addEventListener(
    "keydown",
    (e) => {
      if (e.key === "Escape") clearPreview();
    },
    { signal: events.signal },
  );
  const visited = new Set<string>();
  const historyKey = "vks.reading.links.v1:" + scope;
  try {
    const data = JSON.parse(sessionStorage.getItem(historyKey) || "[]");
    if (Array.isArray(data))
      for (const n of data.slice(-100))
        if (typeof n === "string") visited.add(n);
  } catch {
    /* unavailable */
  }
  function mark(event: Event) {
    const a = event.currentTarget as HTMLAnchorElement;
    visited.add(a.dataset.readIndex!);
    a.dataset.opened = "true";
    try {
      sessionStorage.setItem(
        historyKey,
        JSON.stringify([...visited].slice(-100)),
      );
    } catch {
      /* unavailable */
    }
  }
  for (const list of body?.querySelectorAll("ul,ol") || []) {
    const section = list.closest("section") || body!;
    const title = section.querySelector("h1,h2,h3,h4,h5,h6")?.textContent || "";
    if (!/进一步阅读|延伸阅读|相关阅读|参考资料|推荐阅读/.test(title)) continue;
    const anchors = Array.from(
      list.querySelectorAll<HTMLAnchorElement>("a[href]"),
    );
    if (
      !anchors.length ||
      list.querySelector("li li, img, code, input, button, a:not([href])") ||
      Array.from(list.children).some(
        (li) =>
          !li.querySelector("a[href]") ||
          Array.from(li.childNodes).some(
            (n) =>
              n.nodeName !== "A" &&
              (n.nodeType !== 3 ||
                /[^\s、，,。；;·]/u.test(n.textContent || "")),
          ),
      )
    )
      continue;
    list.setAttribute("data-reading-links", "");
    let last = "";
    for (const a of anchors) {
      const [group, hint] = readingPurpose(a.textContent || "");
      if (group !== last) a.dataset.readGroup = group;
      last = group;
      a.dataset.readHint = a.dataset.readStatus || hint;
      a.dataset.readIndex = String(links.length);
      if (!a.dataset.readStatus && a.getAttribute("href") !== "#") {
        if (visited.has(a.dataset.readIndex)) a.dataset.opened = "true";
        a.addEventListener("click", mark, true);
      }
      bindPreview(a, byId.get(a.dataset.readRevision || ""));
      links.push(a);
    }
  }
  for (const p of body?.querySelectorAll<HTMLElement>(
    ":scope > section > p,:scope > p",
  ) || []) {
    if (p.childElementCount || (p.textContent || "").length > 800) continue;
    const source = p.textContent || "";
    const pairs = comparison(source);
    if (!pairs) continue;
    const { sentence, rows } = pairs;
    const index = source.indexOf(sentence);
    const before = source.slice(0, index),
      after = source.slice(index + sentence.length);
    const box = node("details");
    box.className = "reading-pairs";
    box.open = true;
    box.append(node("summary", "要点对照"));
    const dl = node("dl");
    for (const [term, value] of rows) {
      const div = node("div");
      div.append(node("dt", term), node("dd", value));
      dl.append(div);
    }
    if (before) box.append(node("p", before));
    box.append(dl);
    if (after) box.append(node("p", after));
    p.after(box);
    generated.push(box);
  }
  for (const pre of body?.querySelectorAll<HTMLElement>("pre") || []) {
    if (pre.closest("figure, .diagram-source") || !pre.querySelector("code"))
      continue;
    const bar = node("div");
    bar.className = "reading-code";
    const code = pre.querySelector("code")!;
    bar.append(
      node("span", code.className.match(/language-([\w+-]+)/)?.[1] || "代码"),
    );
    const copy = node("button", "复制代码"),
      fold = node("button", "折叠");
    copy.type = fold.type = "button";
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(
          pre.querySelector("code")?.textContent || "",
        );
        copy.textContent = "已复制";
      } catch {
        copy.textContent = "请手动复制";
      }
    };
    fold.setAttribute("aria-expanded", "true");
    fold.onclick = () => {
      pre.hidden = !pre.hidden;
      fold.textContent = pre.hidden ? "展开" : "折叠";
      fold.setAttribute("aria-expanded", String(!pre.hidden));
    };
    bar.append(copy, fold);
    pre.before(bar);
    generated.push(bar);
  }
  if (body) {
    const title =
      article.querySelector(".document-title h1")?.textContent || "";
    const choices = suggestReading(
      title,
      candidates.filter((c) => c.id !== scope),
    );
    if (choices.length) {
      const box = node("details");
      box.className = "reading-suggestions";
      box.append(node("summary", "标题相关的文章 · " + choices.length));
      for (const item of choices) {
        const open = node("button", item.title);
        open.type = "button";
        open.onclick = item.open;
        bindPreview(open, item);
        box.append(open);
      }
      body.after(box);
      generated.push(box);
    }
  }
  let previous = pane.scrollTop;
  function scroll() {
    // Scrolling a partially visible link into focus can deliver a delayed scroll event.
    if (!tip.hidden) clearPreview();
    const y = pane.scrollTop;
    if (!book || Math.abs(y - previous) < 12) return;
    book.classList.toggle("reading-down", y > previous && y > 160);
    previous = y;
  }
  pane.addEventListener("scroll", scroll, { passive: true });
  return () => {
    pane.removeEventListener("scroll", scroll);
    book?.classList.remove("reading-down");
    clearPreview();
    events.abort();
    tip.remove();
    resize?.remove();
    for (const bar of generated)
      if (
        bar.classList.contains("reading-code") &&
        bar.nextElementSibling instanceof HTMLElement
      )
        bar.nextElementSibling.hidden = false;
    settings.remove();
    panel.remove();
    generated.forEach((n) => n.remove());
    delete owner.dataset.readPaper;
    delete article.dataset.readLayout;
    delete article.dataset.readRail;
    for (const a of links) {
      a.removeEventListener("click", mark, true);
      a.closest("[data-reading-links]")?.removeAttribute("data-reading-links");
      for (const key of ["readGroup", "readHint", "readIndex", "opened"])
        delete a.dataset[key];
    }
  };
}
