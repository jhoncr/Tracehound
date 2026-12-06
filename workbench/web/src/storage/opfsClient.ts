/**
 * Binary storage client bridging the dedicated OPFS Web Worker
 * (`storage.worker.ts`) with a transparent IndexedDB `fallbackBlobs` store
 * when OPFS or Web Workers are unavailable (e.g. jsdom, Private Browsing).
 */

import type {
  StorageWorkerRequest,
  StorageWorkerResponse,
} from "../workers/storage.worker";
import { idbDelete, idbGet, idbGetAll, idbPut, openWorkbenchDb } from "./migrations";
import { DB_NAME, DOMAIN_STORES, type FallbackBlobRecord } from "./schema";

export type BinaryBackendKind = "opfs" | "idb-fallback";

interface PendingCall {
  resolve: (resp: StorageWorkerResponse) => void;
  reject: (err: Error) => void;
}

export interface OpfsClientOptions {
  dbName?: string;
  /** Allow forcing fallback backend (useful in tests). */
  forceIdbFallback?: boolean;
}

export class OpfsClient {
  private readonly dbName: string;
  private readonly forceIdbFallback: boolean;
  private worker: Worker | null = null;
  private nextRequestId = 1;
  private readonly pending = new Map<number, PendingCall>();
  private backendPromise: Promise<BinaryBackendKind> | null = null;
  private securityErrorDetected = false;

  constructor(options: OpfsClientOptions = {}) {
    this.dbName = options.dbName ?? DB_NAME;
    this.forceIdbFallback = options.forceIdbFallback ?? false;
  }

  hadSecurityError(): boolean {
    return this.securityErrorDetected;
  }

  async getBackend(): Promise<BinaryBackendKind> {
    if (this.backendPromise) {
      return this.backendPromise;
    }
    this.backendPromise = this.initBackend();
    return this.backendPromise;
  }

  private async initBackend(): Promise<BinaryBackendKind> {
    if (
      this.forceIdbFallback ||
      typeof Worker === "undefined" ||
      typeof navigator === "undefined" ||
      typeof navigator.storage?.getDirectory !== "function"
    ) {
      return "idb-fallback";
    }

    try {
      const worker = new Worker(new URL("../workers/storage.worker.ts", import.meta.url), {
        type: "module",
      });

      worker.onmessage = (event: MessageEvent<StorageWorkerResponse>) => {
        const resp = event.data;
        if (!resp || typeof resp.id !== "number") {
          return;
        }
        const entry = this.pending.get(resp.id);
        if (!entry) {
          return;
        }
        this.pending.delete(resp.id);
        if (resp.ok) {
          entry.resolve(resp);
        } else {
          const err = new Error(resp.error);
          if (resp.errorName) {
            err.name = resp.errorName;
          }
          entry.reject(err);
        }
      };

      worker.onerror = (errEvent) => {
        const err = new Error(errEvent.message || "OPFS storage worker error");
        for (const entry of Array.from(this.pending.values())) {
          entry.reject(err);
        }
        this.pending.clear();
        this.teardownWorker();
        this.backendPromise = Promise.resolve("idb-fallback");
      };

      this.worker = worker;

      const probeResp = await Promise.race([
        this.callWorker({ id: 0, op: "probe" }),
        new Promise<StorageWorkerResponse>((_, reject) =>
          setTimeout(() => reject(new Error("OPFS probe timeout")), 3000)
        ),
      ]);

      if (probeResp.ok && probeResp.op === "probe") {
        if (probeResp.securityError) {
          this.securityErrorDetected = true;
        }
        if (probeResp.available) {
          return "opfs";
        }
      }

      this.teardownWorker();
      return "idb-fallback";
    } catch (err) {
      if (err instanceof Error && err.name === "SecurityError") {
        this.securityErrorDetected = true;
      }
      this.teardownWorker();
      return "idb-fallback";
    }
  }

  private teardownWorker(): void {
    if (this.worker) {
      try {
        this.worker.terminate();
      } catch {
        // Ignore terminate failure.
      }
      this.worker = null;
    }
  }

  private callWorker(
    request: StorageWorkerRequest,
    transfer?: Transferable[]
  ): Promise<StorageWorkerResponse> {
    if (!this.worker) {
      return Promise.reject(new Error("OPFS storage worker is not running."));
    }
    const id = this.nextRequestId++;
    const payload = { ...request, id } as StorageWorkerRequest;
    return new Promise<StorageWorkerResponse>((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      try {
        if (transfer && transfer.length > 0) {
          this.worker!.postMessage(payload, transfer);
        } else {
          this.worker!.postMessage(payload);
        }
      } catch (err) {
        this.pending.delete(id);
        reject(err instanceof Error ? err : new Error(String(err)));
      }
    });
  }

  private getDb(): Promise<IDBDatabase> {
    return openWorkbenchDb({ dbName: this.dbName });
  }

  async write(path: string, data: Uint8Array): Promise<void> {
    const backend = await this.getBackend();
    if (backend === "opfs" && this.worker) {
      // Copy into an isolated ArrayBuffer before transferring so the caller's view is never detached.
      const copy = new Uint8Array(data.byteLength);
      copy.set(data);
      const buf = copy.buffer;
      await this.callWorker({ id: 0, op: "write", path, data: buf }, [buf]);
      return;
    }

    const db = await this.getDb();
    const copy = new Uint8Array(data.byteLength);
    copy.set(data);
    const record: FallbackBlobRecord = {
      key: path,
      bytes: copy,
      updatedAt: new Date().toISOString(),
    };
    await idbPut(db, DOMAIN_STORES.FALLBACK_BLOBS, record);
  }

  async read(path: string): Promise<Uint8Array | null> {
    const backend = await this.getBackend();
    if (backend === "opfs" && this.worker) {
      const resp = await this.callWorker({ id: 0, op: "read", path });
      if (resp.ok && resp.op === "read") {
        return resp.data ? new Uint8Array(resp.data) : null;
      }
      return null;
    }

    const db = await this.getDb();
    const record = await idbGet<FallbackBlobRecord>(db, DOMAIN_STORES.FALLBACK_BLOBS, path);
    if (!record || !record.bytes) {
      return null;
    }
    if (record.bytes instanceof Uint8Array) {
      return new Uint8Array(record.bytes);
    }
    return new Uint8Array(record.bytes as ArrayBuffer);
  }

  async delete(path: string): Promise<void> {
    const backend = await this.getBackend();
    if (backend === "opfs" && this.worker) {
      await this.callWorker({ id: 0, op: "delete", path });
      return;
    }

    const db = await this.getDb();
    await idbDelete(db, DOMAIN_STORES.FALLBACK_BLOBS, path);
  }

  async exists(path: string): Promise<boolean> {
    const backend = await this.getBackend();
    if (backend === "opfs" && this.worker) {
      const resp = await this.callWorker({ id: 0, op: "exists", path });
      return resp.ok && resp.op === "exists" ? resp.exists : false;
    }

    const db = await this.getDb();
    const record = await idbGet<FallbackBlobRecord>(db, DOMAIN_STORES.FALLBACK_BLOBS, path);
    return record !== undefined;
  }

  async list(prefix?: string): Promise<string[]> {
    const backend = await this.getBackend();
    if (backend === "opfs" && this.worker) {
      const resp = await this.callWorker({ id: 0, op: "list", prefix });
      return resp.ok && resp.op === "list" ? resp.paths : [];
    }

    const db = await this.getDb();
    const all = await idbGetAll<FallbackBlobRecord>(db, DOMAIN_STORES.FALLBACK_BLOBS);
    const cleanPrefix = prefix ? prefix.replace(/^\/+/, "") : "";
    return all
      .map((r) => r.key)
      .filter((k) => !cleanPrefix || k === cleanPrefix || k.startsWith(cleanPrefix));
  }

  dispose(): void {
    this.teardownWorker();
    this.pending.clear();
  }
}
