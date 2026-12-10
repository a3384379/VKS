type OutlineSection = {
  revision_id: string;
  name: string;
  content: string;
  heading_level?: number;
};

export function documentOutline(title: string, sections: readonly OutlineSection[]) {
  const entries = sections.flatMap((section, index) => {
    const atx = /^ {0,3}(#{1,6})\s/.exec(section.content)?.[1].length;
    const setext = /\r?\n {0,3}(=+|-+)[ \t]*(?:\r?\n|$)/.exec(section.content.split(/\r?\n\r?\n/, 1)[0])?.[1];
    const markdownLevel = atx ?? (setext ? (setext.startsWith("=") ? 1 : 2) : undefined);
    const level = section.heading_level ?? markdownLevel ?? 0;
    if (level === 0 || (index === 0 && level === 1 && section.name === title)) return [];
    return [{ id: section.revision_id, title: section.name, depth: Math.max(0, level - 2) }];
  });
  return { entries, expanded: entries.length <= 6 };
}

export function documentScrollBehavior(element: HTMLElement): ScrollBehavior {
  return element.ownerDocument.defaultView?.matchMedia("(prefers-reduced-motion: reduce)").matches
    ? "instant"
    : "smooth";
}

export function returnToDocumentTop(root: HTMLElement) {
  root.scrollTo({ top: 0, behavior: documentScrollBehavior(root) });
  root.focus({ preventScroll: true });
}

export function scrollToDocumentSection(root: HTMLElement, section: HTMLElement, behavior = documentScrollBehavior(root)) {
  const margin = Number.parseFloat(getComputedStyle(section).scrollMarginTop) || 0;
  const offset = root === root.ownerDocument.scrollingElement ? 0 : root.getBoundingClientRect().top + root.clientTop;
  const top = root.scrollTop + section.getBoundingClientRect().top - offset - margin;
  root.scrollTo({ top, behavior });
}

export function articleScrollRoot(article: HTMLElement | null): HTMLElement | null {
  if (!article) return null;
  for (let node = article.parentElement; node; node = node.parentElement) {
    if (node.scrollHeight > node.clientHeight && /^(auto|scroll)$/.test(getComputedStyle(node).overflowY)) return node;
  }
  return article.ownerDocument.scrollingElement as HTMLElement | null;
}
