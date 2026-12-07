/**
 * Explicit IndexedDB schemaVersion migration runner & connection manager.
 *
 * Handles `onversionchange` cleanly by closing the open IDB handle and
 * emitting a sync notification so concurrent tabs never deadlock `onblocked`.
 */

import {
  CURRENT_SCHEMA_VERSION,
  DB_NAME,
  DEVICE_LOCAL_STORES,
  DOMAIN_STORES,
  type MetaRecord,
} from "./schema";

export interface SchemaMigration {
  version: number;
  description: string;
  upgrade(db: IDBDatabase, tx: IDBTransaction): void;
}

function ensureStore(
  db: IDBDatabase,
  tx: IDBTransaction,
  name: string,
  options: IDBObjectStoreParameters
): IDBObjectStore {
  if (db.objectStoreNames.contains(name)) {
    return tx.objectStore(name);
  }
  return db.createObjectStore(name, options);
}

function ensureIndex(
  store: IDBObjectStore,
  indexName: string,
  keyPath: string | string[],
  options?: IDBIndexParameters
): void {
  if (!store.indexNames.contains(indexName)) {
    store.createIndex(indexName, keyPath, options);
  }
}

export const MIGRATIONS: readonly SchemaMigration[] = [
  {
    version: 1,
    description: "Initial local-first schema with separated domain and device-local stores",
    upgrade(db: IDBDatabase, tx: IDBTransaction): void {
      // --- Domain Stores (WorkspaceRepository) ---
      const rooms = ensureStore(db, tx, DOMAIN_STORES.ROOMS, { keyPath: "id" });
      ensureIndex(rooms, "by_updatedAt", "updatedAt");

      const chats = ensureStore(db, tx, DOMAIN_STORES.CHATS, { keyPath: "id" });
      ensureIndex(chats, "by_roomId", "roomId");
      ensureIndex(chats, "by_updatedAt", "updatedAt");

      const messages = ensureStore(db, tx, DOMAIN_STORES.MESSAGES, { keyPath: "id" });
      ensureIndex(messages, "by_chatId", "chatId");
      ensureIndex(messages, "by_chatId_seq", ["chatId", "seq"]);

      const artifacts = ensureStore(db, tx, DOMAIN_STORES.ARTIFACTS, { keyPath: "id" });
      ensureIndex(artifacts, "by_roomId", "roomId");
      ensureIndex(artifacts, "by_roomId_name", ["roomId", "name"]);

      const artifactVersions = ensureStore(db, tx, DOMAIN_STORES.ARTIFACT_VERSIONS, {
        keyPath: "id",
      });
      ensureIndex(artifactVersions, "by_artifactId", "artifactId");
      ensureIndex(artifactVersions, "by_roomId", "roomId");
      ensureIndex(artifactVersions, "by_artifactId_version", ["artifactId", "version"]);

      const pinnedDocs = ensureStore(db, tx, DOMAIN_STORES.PINNED_DOCS, { keyPath: "id" });
      ensureIndex(pinnedDocs, "by_roomId", "roomId");

      const personalSkills = ensureStore(db, tx, DOMAIN_STORES.PERSONAL_SKILLS, {
        keyPath: "id",
      });
      ensureIndex(personalSkills, "by_slug", "slug");

      ensureStore(db, tx, DOMAIN_STORES.PERSONAL_MCP_SERVERS, { keyPath: "id" });
      ensureStore(db, tx, DOMAIN_STORES.FALLBACK_BLOBS, { keyPath: "key" });

      // --- Device-Local Stores (DeviceLocalStore — never exported) ---
      ensureStore(db, tx, DEVICE_LOCAL_STORES.META, { keyPath: "key" });
      ensureStore(db, tx, DEVICE_LOCAL_STORES.CREDENTIALS, { keyPath: "key" });
      ensureStore(db, tx, DEVICE_LOCAL_STORES.ROOM_SEARCH_INDEX, { keyPath: "roomId" });
    },
  },
  {
    version: 2,
    description: "Add OPFS-backed personalSkillFiles domain store for open SKILL.md bundles",
    upgrade(db: IDBDatabase, tx: IDBTransaction): void {
      const personalSkillFiles = ensureStore(db, tx, DOMAIN_STORES.PERSONAL_SKILL_FILES, {
        keyPath: "id",
      });
      ensureIndex(personalSkillFiles, "by_skillId", "skillId");
      ensureIndex(personalSkillFiles, "by_skill_path", ["skillId", "relativePath"], {
        unique: true,
      });
    },
  },
];

export function runMigrations(
  db: IDBDatabase,
  tx: IDBTransaction,
  oldVersion: number,
  newVersion: number
): void {
  const pending = MIGRATIONS.filter((m) => m.version > oldVersion && m.version <= newVersion).sort(
    (a, b) => a.version - b.version
  );

  for (const migration of pending) {
    migration.upgrade(db, tx);
  }

  // Record explicit schemaVersion in device-local meta store atomically inside upgrade tx.
  if (db.objectStoreNames.contains(DEVICE_LOCAL_STORES.META)) {
    const metaStore = tx.objectStore(DEVICE_LOCAL_STORES.META);
    const record: MetaRecord = {
      key: "schemaVersion",
      value: newVersion,
      updatedAt: new Date().toISOString(),
    };
    metaStore.put(record);
  }
}

export interface OpenDbOptions {
  dbName?: string;
  targetVersion?: number;
  sourceTabId?: string;
  onVersionChange?: (event: IDBVersionChangeEvent) => void;
  onBlocked?: (event: Event) => void;
}

const openDbPromises = new Map<string, Promise<IDBDatabase>>();
const openDbInstances = new Map<string, IDBDatabase>();

function notifyVersionChangeSync(sourceTabId?: string): void {
  if (typeof BroadcastChannel === "undefined") {
    return;
  }
  try {
    const channel = new BroadcastChannel("workbench_sync");
    channel.postMessage({
      type: "all",
      sourceTabId: sourceTabId ?? "schema-migration",
    });
    channel.close();
  } catch {
    // Ignore broadcast failures in restricted environments.
  }
}

export function openWorkbenchDb(options: OpenDbOptions = {}): Promise<IDBDatabase> {
  const dbName = options.dbName ?? DB_NAME;
  const targetVersion = options.targetVersion ?? CURRENT_SCHEMA_VERSION;
  const cacheKey = `${dbName}@${targetVersion}`;

  const existing = openDbPromises.get(cacheKey);
  if (existing) {
    return existing;
  }

  if (typeof indexedDB === "undefined") {
    return Promise.reject(new Error("IndexedDB is not available in this environment."));
  }

  const promise = new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(dbName, targetVersion);

    request.onupgradeneeded = (event: IDBVersionChangeEvent) => {
      const db = request.result;
      const tx = request.transaction;
      if (!tx) {
        return;
      }
      const oldVersion = event.oldVersion || 0;
      const newVersion = event.newVersion ?? targetVersion;
      runMigrations(db, tx, oldVersion, newVersion);
    };

    request.onblocked = (event: Event) => {
      options.onBlocked?.(event);
    };

    request.onerror = () => {
      openDbPromises.delete(cacheKey);
      reject(request.error ?? new Error(`Failed to open IndexedDB '${dbName}'.`));
    };

    request.onsuccess = () => {
      const db = request.result;
      openDbInstances.set(cacheKey, db);

      db.onversionchange = (event: IDBVersionChangeEvent) => {
        // Close immediately so the upgrading tab is never deadlocked in onblocked.
        openDbPromises.delete(cacheKey);
        openDbInstances.delete(cacheKey);
        try {
          db.close();
        } catch {
          // Already closing.
        }
        options.onVersionChange?.(event);
        notifyVersionChangeSync(options.sourceTabId);
      };

      db.onclose = () => {
        if (openDbInstances.get(cacheKey) === db) {
          openDbInstances.delete(cacheKey);
          openDbPromises.delete(cacheKey);
        }
      };

      resolve(db);
    };
  });

  openDbPromises.set(cacheKey, promise);
  return promise;
}

export function closeWorkbenchDb(dbName: string = DB_NAME): void {
  for (const [key, db] of Array.from(openDbInstances.entries())) {
    if (key.startsWith(`${dbName}@`)) {
      try {
        db.close();
      } catch {
        // Ignore close errors.
      }
      openDbInstances.delete(key);
      openDbPromises.delete(key);
    }
  }
}

export function resetAllDbConnections(): void {
  for (const [key, db] of Array.from(openDbInstances.entries())) {
    try {
      db.close();
    } catch {
      // Ignore close errors.
    }
    openDbInstances.delete(key);
    openDbPromises.delete(key);
  }
  openDbPromises.clear();
}

// ---------------------------------------------------------------------------
// Typed IndexedDB Promise Helpers
// ---------------------------------------------------------------------------

export function idbRequest<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("IndexedDB request failed."));
  });
}

export function idbTransactionComplete(tx: IDBTransaction): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error("IndexedDB transaction error."));
    tx.onabort = () => reject(tx.error ?? new Error("IndexedDB transaction aborted."));
  });
}

export async function idbGet<T>(
  db: IDBDatabase,
  storeName: string,
  key: IDBValidKey
): Promise<T | undefined> {
  const tx = db.transaction(storeName, "readonly");
  const result = await idbRequest(tx.objectStore(storeName).get(key));
  return result as T | undefined;
}

export async function idbPut<T>(db: IDBDatabase, storeName: string, value: T): Promise<void> {
  const tx = db.transaction(storeName, "readwrite");
  tx.objectStore(storeName).put(value);
  await idbTransactionComplete(tx);
}

export async function idbDelete(
  db: IDBDatabase,
  storeName: string,
  key: IDBValidKey
): Promise<void> {
  const tx = db.transaction(storeName, "readwrite");
  tx.objectStore(storeName).delete(key);
  await idbTransactionComplete(tx);
}

export async function idbClear(db: IDBDatabase, storeName: string): Promise<void> {
  const tx = db.transaction(storeName, "readwrite");
  tx.objectStore(storeName).clear();
  await idbTransactionComplete(tx);
}

export async function idbGetAll<T>(db: IDBDatabase, storeName: string): Promise<T[]> {
  const tx = db.transaction(storeName, "readonly");
  const result = await idbRequest(tx.objectStore(storeName).getAll());
  return (result as T[]) ?? [];
}

export async function idbGetAllByIndex<T>(
  db: IDBDatabase,
  storeName: string,
  indexName: string,
  query: IDBValidKey | IDBKeyRange
): Promise<T[]> {
  const tx = db.transaction(storeName, "readonly");
  const index = tx.objectStore(storeName).index(indexName);
  const result = await idbRequest(index.getAll(query));
  return (result as T[]) ?? [];
}
