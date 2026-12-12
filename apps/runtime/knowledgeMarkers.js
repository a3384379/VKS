// Shared by the Studio bridge and the embedded, offline prototype bridge.
// Only observe rendered controls. Binding ids, source text and knowledge stay
// in the parent. Neither the original DOM nor its event handlers are changed.
function observeKnowledgeMarkers(getFrames, selector, label, stateOf, publish) {
  let scheduled = 0;
  let previous = "";
  const documents = new Map();
  const controls = new WeakMap();
  const interactive = 'button,a,input,select,textarea,[role="button"],[role="menuitem"],[role="tab"],[onclick],[tabindex]:not([tabindex="-1"]),label,.el-switch,.el-checkbox,.el-radio,.el-menu-item,.el-submenu__title';
  const schedule = () => {
    if (!scheduled) scheduled = requestAnimationFrame(measure);
  };
  function watch(doc) {
    const observer = new MutationObserver((changes) => {
      if (changes.some((change) => change.type === "childList" ||
          ["class", "role", "onclick", "tabindex"].includes(change.attributeName))) controls.delete(doc);
      schedule();
    });
    observer.observe(doc.documentElement, {
      subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: ["id", "class", "style", "hidden", "aria-label", "aria-hidden", "open", "role", "tabindex", "onclick", "title", "placeholder", "disabled"],
    });
    const resize = new ResizeObserver(schedule);
    resize.observe(doc.documentElement);
    doc.addEventListener("scroll", schedule, true);
    doc.addEventListener("load", schedule, true);
    doc.addEventListener("transitionend", schedule, true);
    return () => {
      observer.disconnect();
      resize.disconnect();
      doc.removeEventListener("scroll", schedule, true);
      doc.removeEventListener("load", schedule, true);
      doc.removeEventListener("transitionend", schedule, true);
    };
  }
  // Project the visible part through nested and scaled prototype frames.
  function box(node, win) {
    let { left, top, right, bottom } = node.getBoundingClientRect();
    let element = node;
    for (let depth = 0; depth <= 10; depth++) {
      left = Math.max(0, left);
      top = Math.max(0, top);
      right = Math.min(win.innerWidth, right);
      bottom = Math.min(win.innerHeight, bottom);
      if (right <= left || bottom <= top) return;
      const hit = win.document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
      if (!element.contains(hit) || (element.checkVisibility && !element.checkVisibility({ checkOpacity: true }))) return;
      if (win === window) return { x: right / innerWidth, y: top / innerHeight };
      element = win.frameElement;
      if (!element || !element.offsetWidth || !element.offsetHeight) return;
      const rect = element.getBoundingClientRect();
      const sx = rect.width / element.offsetWidth;
      const sy = rect.height / element.offsetHeight;
      left = rect.left + (element.clientLeft + left) * sx;
      right = rect.left + (element.clientLeft + right) * sx;
      top = rect.top + (element.clientTop + top) * sy;
      bottom = rect.top + (element.clientTop + bottom) * sy;
      win = win.parent;
    }
  }
  function measure() {
    scheduled = 0;
    const live = new Set();
    const positions = [];
    for (const { win, path, route } of getFrames()) {
      try {
        const doc = win.document;
        if (!doc?.body || !win.innerWidth || !win.innerHeight) continue;
        live.add(doc);
        if (!documents.has(doc)) documents.set(doc, watch(doc));
        const state = stateOf(doc);
        if (!controls.has(doc)) controls.set(doc, doc.querySelectorAll(interactive));
        for (const node of controls.get(doc)) {
          if (positions.length >= 300) break;
          const point = box(node, win);
          if (!point) continue;
          positions.push({
            ...point, route, frame_path: path, state,
            selector: selector(node), label: label(node),
          });
        }
      } catch {
        // Frames may navigate or unload between layout and measurement.
      }
    }
    for (const [doc, stop] of documents) {
      if (!live.has(doc)) {
        stop();
        documents.delete(doc);
      }
    }
    const signature = JSON.stringify(positions);
    if (signature === previous) return;
    previous = signature;
    publish(positions);
  }
  let frameList = [];
  function refresh() {
    const frames = [];
    for (const { win, route, path } of getFrames()) {
      try {
        frames.push({ doc: win.document, route, key: JSON.stringify(path) });
      } catch {
        // Navigation can temporarily make a child document unavailable.
      }
    }
    if (frames.length === frameList.length && frames.every(({ doc, route, key }, i) =>
      doc === frameList[i].doc && route === frameList[i].route && key === frameList[i].key)) return;
    frameList = frames;
    schedule();
  }
  window.addEventListener("resize", schedule);
  schedule();
  return {
    refresh,
    stop() {
      cancelAnimationFrame(scheduled);
      window.removeEventListener("resize", schedule);
      for (const stop of documents.values()) stop();
      documents.clear();
    },
  };
}
