import { useCallback, useEffect, useRef, useState } from "react";
import type { MarkdownReferenceLink } from "./RichMarkdown";
import {
  errorMessage,
  indexStatus,
  referenceLocation,
  referenceQuery,
  type DocumentReference,
  type ReferenceContext,
  type ReferenceDocumentDetail,
  type ReferenceLocation,
} from "./referenceModel";

type Preview = {
  key: string;
  location?: ReferenceLocation;
  item?: DocumentReference;
  pending?: boolean;
  error?: string;
};

function equalHref(first: string, second: string) {
  if (first === second) return true;
  try {
    return decodeURI(first) === decodeURI(second);
  } catch {
    return false;
  }
}

export function useDocumentReferencePreview(
  key: string,
  saveReadingPosition: () => void,
) {
  const [state, setState] = useState<Preview>();
  const pending = useRef<AbortController | null>(null);
  const current = useRef(key);
  current.current = key;
  useEffect(() => {
    const onPop = () => {
      pending.current?.abort();
      if (!history.state?.vksReferencePreview) setState(undefined);
    };
    window.addEventListener("popstate", onPop);
    return () => {
      pending.current?.abort();
      window.removeEventListener("popstate", onPop);
    };
  }, [key]);
  const show = useCallback(
    (next: Omit<Preview, "key">) => {
      if (!history.state?.vksReferencePreview) {
        saveReadingPosition();
        history.pushState(
          { ...history.state, vksReferencePreview: true },
          "",
          window.location.href,
        );
      }
      pending.current?.abort();
      setState({ ...next, key });
    },
    [key, saveReadingPosition],
  );
  const close = useCallback(() => {
    pending.current?.abort();
    setState(undefined);
    if (history.state?.vksReferencePreview) history.back();
  }, []);
  const depart = useCallback(() => {
    pending.current?.abort();
    setState(undefined);
  }, []);
  const resolve = useCallback(
    async (
      context: ReferenceContext,
      document: ReferenceDocumentDetail,
      link: MarkdownReferenceLink,
    ) => {
      show({ pending: true });
      const controller = new AbortController();
      pending.current = controller;
      const matches: DocumentReference[] = [];
      let cursor: string | null | undefined;
      let exact: DocumentReference | undefined;
      const offset =
        document.partial || link.offset === undefined || !document.content
          ? undefined
          : Array.from(document.content.slice(0, link.offset)).length;
      const chapter =
        link.line == null
          ? undefined
          : document.sections.find(
              (item) =>
                item.start_line != null &&
                item.end_line != null &&
                item.start_line <= link.line! &&
                item.end_line >= link.line!,
            );
      const commit = (next: Omit<Preview, "key">) => {
        if (!controller.signal.aborted && current.current === key)
          setState({ ...next, key });
      };
      try {
        do {
          const page = await referenceQuery(
            context,
            "query",
            {
              document_id: document.id,
              revision_id: document.revision_id,
              ...(chapter && { section_revision_ids: [chapter.revision_id] }),
              ...(cursor && { cursor }),
              direction: "outgoing",
              include_excluded: true,
              limit: 50,
            },
            controller.signal,
          );
          if (
            page.scope?.selection_version != null &&
            page.scope.selection_version !== context.version
          ) {
            commit({ error: "草稿已更新，请在最新草稿中重新打开引用。" });
            return;
          }
          if (
            page.index_state === "not_available" &&
            !controller.signal.aborted &&
            current.current === key &&
            link.legacyFallback?.(controller.signal)
          ) {
            // Keep the history entry so the full-document preview can use the
            // same Back action and turn this entry into the final destination.
            setState(undefined);
            return;
          }
          if (!["ready", "partial"].includes(page.index_state)) {
            commit({ error: indexStatus[page.index_state] });
            return;
          }
          for (const item of page.items) {
            if (!equalHref(item.href ?? item.raw_href, link.href)) continue;
            if (
              offset !== undefined &&
              item.source_range?.start_offset === offset
            ) {
              exact = item;
              break;
            }
            const line = item.occurrence?.start_line;
            if (
              document.partial ||
              link.line == null ||
              line == null ||
              line === link.line
            )
              matches.push(item);
          }
          cursor = page.next_cursor;
        } while (!controller.signal.aborted && !exact && cursor);
        const item = exact || (matches.length === 1 ? matches[0] : undefined);
        commit(
          item
            ? { item, location: referenceLocation(item, "outgoing") }
            : { error: "无法准确定位这一次引用。请在文档引用中查看来源位置。" },
        );
      } catch (error) {
        commit({ error: errorMessage(error) });
      }
    },
    [key, show],
  );
  return {
    preview: state?.key === key ? state : undefined,
    show,
    close,
    depart,
    resolve,
  };
}
