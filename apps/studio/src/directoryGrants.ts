import type { Folder, HtmlHandle, Settings } from "./syncFiles";

export type Grant = {
  account: string;
  project: string;
  analysis: string;
  source: string;
  device: string;
  folder: Folder | HtmlHandle;
  settings: Settings;
};

// Structured cloning keeps the browser's directory handle, never a copy of the files.
// Editing the file scope invalidates the pairing. Timing alone can change remotely.
async function transaction<T>(
  mode: IDBTransactionMode,
  run: (store: IDBObjectStore) => IDBRequest<T>,
): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open("vks-directory-grants", 1);
    open.onupgradeneeded = () => {
      const store = open.result.createObjectStore("grants", { keyPath: ["account", "source"] });
      store.createIndex("account", "account");
    };
    open.onerror = () => reject(open.error);
    open.onsuccess = () => resolve(open.result);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const tx = db.transaction("grants", mode);
      tx.onabort = () => reject(tx.error);
      const request = run(tx.objectStore("grants"));
      tx.oncomplete = () => resolve(request.result);
    });
  } finally {
    db.close();
  }
}

export function loadGrants(account: string): Promise<Grant[]> {
  return transaction("readonly", (store) => store.index("account").getAll(account));
}

export function rememberGrant(grant: Grant) {
  return transaction("readwrite", (store) => store.put(grant));
}

export function forgetGrant({ account, source, device }: Grant) {
  return transaction("readwrite", (store) => {
    const current = store.get([account, source]);
    current.onsuccess = () => {
      // Another tab may already have taken over this source.
      if (current.result?.device === device) store.delete([account, source]);
    };
    return current;
  });
}
