/**
 * Dedicated OPFS Storage Web Worker (`storage.worker.ts`).
 *
 * Performs all binary Origin Private File System reads, writes, deletes, and
 * directory listings off the main thread. Supports both `createWritable()`
 * (Chrome/Edge/Firefox) and Safari's `createSyncAccessHandle()` fallback so
 * all major corporate browsers get full OPFS parity.
 */

export type StorageWorkerRequest =
  | { id: number; op: "probe" }
  | { id: number; op: "write"; path: string; data: ArrayBuffer }
  | { id: number; op: "read"; path: string }
  | { id: number; op: "delete"; path: string }
  | { id: number; op: "exists"; path: string }
  | { id: number; op: "list"; prefix?: string };

export type StorageWorkerResponse =
  | {
      id: number;
      ok: true;
      op: "probe";
      available: boolean;
      mode: "writable" | "sync-access-handle" | "unavailable";
      securityError?: boolean;
    }
  | { id: number; ok: true; op: "write" }
  | { id: number; ok: true; op: "read"; data: ArrayBuffer | null }
  | { id: number; ok: true; op: "delete" }
  | { id: number; ok: true; op: "exists"; exists: boolean }
  | { id: number; ok: true; op: "list"; paths: string[] }
  | { id: number; ok: false; error: string; errorName?: string };

interface SyncAccessHandleLike {
  getSize(): number;
  truncate(newSize: number): void;
  write(buffer: ArrayBuffer | ArrayBufferView, options?: { at?: number }): number;
  read(buffer: ArrayBuffer | ArrayBufferView, options?: { at?: number }): number;
  flush(): void;
  close(): void;
}

interface ExtendedFileHandle extends FileSystemFileHandle {
  createSyncAccessHandle?: () => Promise<SyncAccessHandleLike>;
}

interface ExtendedDirectoryHandle extends FileSystemDirectoryHandle {
  entries?: () => AsyncIterableIterator<[string, FileSystemHandle]>;
}

interface WorkerGlobalLike {
  onmessage: ((ev: MessageEvent<StorageWorkerRequest>) => void) | null;
  postMessage(message: StorageWorkerResponse, transfer?: Transferable[]): void;
}

const workerScope = globalThis as unknown as WorkerGlobalLike;

function sanitizeSegments(rawPath: string): string[] {
  const normalized = rawPath.replace(/^\/+/, "");
  const segments = normalized.split("/").filter((s) => s.length > 0);
  if (segments.length === 0) {
    throw new Error("Invalid OPFS path: empty path.");
  }
  for (const seg of segments) {
    if (seg === "." || seg === ".." || seg.includes("\\") || seg.includes("\0")) {
      throw new Error(`Invalid OPFS path segment: '${seg}'.`);
    }
  }
  return segments;
}

async function getOpfsRoot(): Promise<ExtendedDirectoryHandle> {
  if (typeof navigator === "undefined" || typeof navigator.storage?.getDirectory !== "function") {
    throw new Error("OPFS navigator.storage.getDirectory is unavailable.");
  }
  return (await navigator.storage.getDirectory()) as ExtendedDirectoryHandle;
}

async function resolveFileHandle(
  root: ExtendedDirectoryHandle,
  rawPath: string,
  create: boolean
): Promise<{ parent: ExtendedDirectoryHandle; name: string; file: ExtendedFileHandle }> {
  const segments = sanitizeSegments(rawPath);
  let dir: ExtendedDirectoryHandle = root;
  for (let i = 0; i < segments.length - 1; i += 1) {
    dir = (await dir.getDirectoryHandle(segments[i], { create })) as ExtendedDirectoryHandle;
  }
  const name = segments[segments.length - 1];
  const file = (await dir.getFileHandle(name, { create })) as ExtendedFileHandle;
  return { parent: dir, name, file };
}

async function writeFileBytes(fileHandle: ExtendedFileHandle, data: ArrayBuffer): Promise<void> {
  const bytes = new Uint8Array(data);
  // Primary path: standard WritableStream API (`createWritable`).
  if (typeof fileHandle.createWritable === "function") {
    try {
      const writable = await fileHandle.createWritable();
      try {
        await writable.write(data);
        await writable.close();
        return;
      } catch (writeErr) {
        try {
          await writable.abort();
        } catch {
          // Ignore abort failure.
        }
        throw writeErr;
      }
    } catch (err) {
      // Safari does not support createWritable in all versions; fall through to sync access handle.
      if (typeof fileHandle.createSyncAccessHandle !== "function") {
        throw err;
      }
    }
  }

  // Safari fallback path: `createSyncAccessHandle()` inside dedicated Web Worker.
  if (typeof fileHandle.createSyncAccessHandle === "function") {
    const handle = await fileHandle.createSyncAccessHandle();
    try {
      handle.truncate(0);
      handle.write(bytes, { at: 0 });
      handle.flush();
    } finally {
      handle.close();
    }
    return;
  }

  throw new Error("OPFS file handle supports neither createWritable nor createSyncAccessHandle.");
}

async function readFileBytes(fileHandle: ExtendedFileHandle): Promise<ArrayBuffer> {
  try {
    const file = await fileHandle.getFile();
    return await file.arrayBuffer();
  } catch (err) {
    if (typeof fileHandle.createSyncAccessHandle !== "function") {
      throw err;
    }
    const handle = await fileHandle.createSyncAccessHandle();
    try {
      const size = handle.getSize();
      const buffer = new ArrayBuffer(size);
      if (size > 0) {
        handle.read(new Uint8Array(buffer), { at: 0 });
      }
      return buffer;
    } finally {
      handle.close();
    }
  }
}

async function listRecursive(
  dir: ExtendedDirectoryHandle,
  basePrefix: string,
  out: string[]
): Promise<void> {
  if (typeof dir.entries !== "function") {
    return;
  }
  for await (const [name, entry] of dir.entries()) {
    const fullPath = basePrefix ? `${basePrefix}/${name}` : name;
    if (entry.kind === "file") {
      out.push(fullPath);
    } else if (entry.kind === "directory") {
      await listRecursive(entry as ExtendedDirectoryHandle, fullPath, out);
    }
  }
}

async function handleProbe(): Promise<{
  available: boolean;
  mode: "writable" | "sync-access-handle" | "unavailable";
  securityError?: boolean;
}> {
  try {
    const root = await getOpfsRoot();
    const probeName = ".workbench_opfs_probe";
    const file = (await root.getFileHandle(probeName, { create: true })) as ExtendedFileHandle;
    let mode: "writable" | "sync-access-handle" | "unavailable" = "unavailable";

    if (typeof file.createWritable === "function") {
      try {
        const w = await file.createWritable();
        await w.write(new Uint8Array([1]));
        await w.close();
        mode = "writable";
      } catch {
        // Fall through to sync access handle check.
      }
    }

    if (mode === "unavailable" && typeof file.createSyncAccessHandle === "function") {
      const access = await file.createSyncAccessHandle();
      try {
        access.truncate(0);
        access.write(new Uint8Array([1]), { at: 0 });
        access.flush();
        mode = "sync-access-handle";
      } finally {
        access.close();
      }
    }

    try {
      await root.removeEntry(probeName);
    } catch {
      // Ignore cleanup error.
    }

    return { available: mode !== "unavailable", mode };
  } catch (err) {
    const name = err instanceof Error ? err.name : "";
    return {
      available: false,
      mode: "unavailable",
      securityError: name === "SecurityError",
    };
  }
}

workerScope.onmessage = async (event: MessageEvent<StorageWorkerRequest>) => {
  const req = event.data;
  if (!req || typeof req.id !== "number") {
    return;
  }

  try {
    switch (req.op) {
      case "probe": {
        const probe = await handleProbe();
        workerScope.postMessage({ id: req.id, ok: true, op: "probe", ...probe });
        return;
      }

      case "write": {
        const root = await getOpfsRoot();
        const { file } = await resolveFileHandle(root, req.path, true);
        await writeFileBytes(file, req.data);
        workerScope.postMessage({ id: req.id, ok: true, op: "write" });
        return;
      }

      case "read": {
        const root = await getOpfsRoot();
        try {
          const { file } = await resolveFileHandle(root, req.path, false);
          const data = await readFileBytes(file);
          workerScope.postMessage({ id: req.id, ok: true, op: "read", data }, [data]);
        } catch (err) {
          if (err instanceof Error && err.name === "NotFoundError") {
            workerScope.postMessage({ id: req.id, ok: true, op: "read", data: null });
            return;
          }
          throw err;
        }
        return;
      }

      case "exists": {
        const root = await getOpfsRoot();
        try {
          await resolveFileHandle(root, req.path, false);
          workerScope.postMessage({ id: req.id, ok: true, op: "exists", exists: true });
        } catch (err) {
          if (err instanceof Error && err.name === "NotFoundError") {
            workerScope.postMessage({ id: req.id, ok: true, op: "exists", exists: false });
            return;
          }
          throw err;
        }
        return;
      }

      case "delete": {
        const root = await getOpfsRoot();
        const segments = sanitizeSegments(req.path);
        try {
          let dir: ExtendedDirectoryHandle = root;
          for (let i = 0; i < segments.length - 1; i += 1) {
            dir = (await dir.getDirectoryHandle(segments[i], {
              create: false,
            })) as ExtendedDirectoryHandle;
          }
          await dir.removeEntry(segments[segments.length - 1]);
        } catch (err) {
          if (!(err instanceof Error && err.name === "NotFoundError")) {
            throw err;
          }
        }
        workerScope.postMessage({ id: req.id, ok: true, op: "delete" });
        return;
      }

      case "list": {
        const root = await getOpfsRoot();
        const paths: string[] = [];
        if (req.prefix && req.prefix.replace(/^\/+|\/+$/g, "").length > 0) {
          const cleanPrefix = req.prefix.replace(/^\/+|\/+$/g, "");
          const segments = sanitizeSegments(cleanPrefix);
          try {
            let dir: ExtendedDirectoryHandle = root;
            for (const seg of segments) {
              dir = (await dir.getDirectoryHandle(seg, {
                create: false,
              })) as ExtendedDirectoryHandle;
            }
            await listRecursive(dir, cleanPrefix, paths);
          } catch (err) {
            if (!(err instanceof Error && err.name === "NotFoundError")) {
              throw err;
            }
          }
        } else {
          await listRecursive(root, "", paths);
        }
        workerScope.postMessage({ id: req.id, ok: true, op: "list", paths });
        return;
      }
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    const errorName = err instanceof Error ? err.name : undefined;
    workerScope.postMessage({ id: req.id, ok: false, error: message, errorName });
  }
};
