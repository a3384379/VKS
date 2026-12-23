import { useEffect, useRef, useState } from "react";
import { api } from "../../web/src/api";

type Page = { next_cursor?: string | null; selection_version?: number };

export function useMaterialPages<T extends Page>(url: string, revision: string, initialPages = 1, selection?: number) {
  const [snapshot, setSnapshot] = useState<{ url: string; pages: T[] }>({ url, pages: [] });
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const request = useRef<AbortController | null>(null);

  async function fetchPages(path: string, previous: T[], count: number) {
    if (!path) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError("");
    try {
      const pages = [...previous];
      for (let index = 0; index < count; index++) {
        const cursor = pages.at(-1)?.next_cursor;
        if (pages.length && !cursor) break;
        pages.push(await api<T>(
          cursor ? `${path}&cursor=${encodeURIComponent(cursor)}` : path,
          { signal: controller.signal },
        ));
      }
      if (!controller.signal.aborted) setSnapshot({ url: path, pages });
    } catch (error) {
      if (!controller.signal.aborted) setError((error as Error).message);
    } finally {
      if (request.current === controller) {
        request.current = null;
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    void fetchPages(url, [], initialPages);
    return () => {
      request.current?.abort();
      request.current = null;
    };
  }, [url, revision, initialPages]);

  const pages = snapshot.url === url ? snapshot.pages : [];
  const requested = useRef(selection);
  useEffect(() => {
    if (selection === undefined || selection === requested.current || loading || request.current) return;
    requested.current = selection;
    // A late catalog response often describes the exact page already on screen.
    if (pages.length && pages[0].selection_version !== selection) void fetchPages(url, [], initialPages);
  }, [selection, loading, snapshot, url, initialPages]);
  return {
    pages,
    last: snapshot.pages[0],
    error,
    loading: !!url && (loading || (snapshot.url !== url && !error)),
    more: !!pages.at(-1)?.next_cursor,
    next: () => {
      if (!request.current) void fetchPages(url, pages, 1);
    },
    retry: () => void fetchPages(url, [], Math.max(pages.length, initialPages)),
  };
}
