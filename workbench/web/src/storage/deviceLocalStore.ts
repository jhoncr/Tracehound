/**
 * DeviceLocalStore implementation (`BrowserDeviceLocalStore`).
 *
 * Always local to this browser/device — structurally isolated from
 * WorkspaceRepository and NEVER included in `.zip` exports or backups.
 *
 * Responsibilities:
 *  - Persistent token-independent UUID v4 `client_id` + per-tab `tab_session_id`
 *  - Device UI/auth preferences
 *  - Isolated personal token store supporting:
 *      * "session" (default): memory + sessionStorage + BroadcastChannel("workbench_auth_sync")
 *      * "device": IndexedDB `credentials` store with configurable TTL auto-purge on read
 *  - One-click `clearAllCredentials()` across memory, sessionStorage, IDB, and all open tabs
 *  - Derived, rebuildable per-room BM25 index cache (`roomSearchIndex`)
 */

import type {
  DeviceLocalStore,
  DevicePreferences,
  StoredCredentialRecord,
  TokenPersistenceMode,
} from "../types/contracts";
import { generateUuidV4 } from "./cryptoUtils";
import {
  idbClear,
  idbDelete,
  idbGet,
  idbPut,
  openWorkbenchDb,
} from "./migrations";
import {
  DB_NAME,
  DEVICE_LOCAL_STORES,
  type MetaRecord,
  type RoomSearchIndexRecord,
} from "./schema";

const AUTH_SYNC_CHANNEL = "workbench_auth_sync";
const SESSION_STORAGE_PREFIX = "workbench_cred:";

const DEFAULT_PREFERENCES: DevicePreferences = {
  tokenPersistenceMode: "session",
  tokenTtlDays: 7,
  lastBackupAt: null,
  onboardingDismissed: false,
};

type AuthSyncMessage =
  | { type: "sync_request"; fromTabId: string }
  | { type: "sync_response"; fromTabId: string; tokens: Record<string, StoredCredentialRecord> }
  | { type: "token_set"; fromTabId: string; key: string; record: StoredCredentialRecord }
  | { type: "token_delete"; fromTabId: string; key: string }
  | { type: "device_changed"; fromTabId: string; key?: string }
  | { type: "clear_all"; fromTabId: string };

function isExpired(record: StoredCredentialRecord | null | undefined, nowMs = Date.now()): boolean {
  if (!record || !record.expiresAt) {
    return false;
  }
  const expMs = Date.parse(record.expiresAt);
  if (Number.isNaN(expMs)) {
    return false;
  }
  return expMs <= nowMs;
}

function getSafeSessionStorage(): Storage | null {
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      return window.sessionStorage;
    }
    if (typeof sessionStorage !== "undefined") {
      return sessionStorage;
    }
  } catch {
    // Restricted storage (sandboxed / private iframe).
  }
  return null;
}

export interface BrowserDeviceLocalStoreOptions {
  dbName?: string;
}

export class BrowserDeviceLocalStore implements DeviceLocalStore {
  private readonly dbName: string;
  private readonly tabSessionId: string;
  private readonly sessionTokens = new Map<string, StoredCredentialRecord>();
  private readonly credentialListeners = new Set<() => void>();
  private authChannel: BroadcastChannel | null = null;
  private clientIdPromise: Promise<string> | null = null;

  constructor(options: BrowserDeviceLocalStoreOptions = {}) {
    this.dbName = options.dbName ?? DB_NAME;
    this.tabSessionId = generateUuidV4();
    this.hydrateFromSessionStorage();
    this.initAuthSyncChannel();
  }

  private getDb(): Promise<IDBDatabase> {
    return openWorkbenchDb({
      dbName: this.dbName,
      sourceTabId: this.tabSessionId,
    });
  }

  private hydrateFromSessionStorage(): void {
    const storage = getSafeSessionStorage();
    if (!storage) {
      return;
    }
    try {
      const keysToRemove: string[] = [];
      for (let i = 0; i < storage.length; i += 1) {
        const storageKey = storage.key(i);
        if (!storageKey || !storageKey.startsWith(SESSION_STORAGE_PREFIX)) {
          continue;
        }
        const credKey = storageKey.slice(SESSION_STORAGE_PREFIX.length);
        const raw = storage.getItem(storageKey);
        if (!raw) {
          continue;
        }
        try {
          const parsed = JSON.parse(raw) as StoredCredentialRecord;
          if (parsed && typeof parsed.token === "string" && !isExpired(parsed)) {
            this.sessionTokens.set(credKey, parsed);
          } else {
            keysToRemove.push(storageKey);
          }
        } catch {
          keysToRemove.push(storageKey);
        }
      }
      for (const staleKey of keysToRemove) {
        storage.removeItem(staleKey);
      }
    } catch {
      // Ignore sessionStorage iteration errors.
    }
  }

  private writeSessionStorageRecord(key: string, record: StoredCredentialRecord): void {
    const storage = getSafeSessionStorage();
    if (!storage) {
      return;
    }
    try {
      storage.setItem(`${SESSION_STORAGE_PREFIX}${key}`, JSON.stringify(record));
    } catch {
      // Ignore quota / security errors; in-memory map remains authoritative for this tab.
    }
  }

  private removeSessionStorageRecord(key: string): void {
    const storage = getSafeSessionStorage();
    if (!storage) {
      return;
    }
    try {
      storage.removeItem(`${SESSION_STORAGE_PREFIX}${key}`);
    } catch {
      // Ignore errors.
    }
  }

  private clearSessionStorageRecords(): void {
    const storage = getSafeSessionStorage();
    if (!storage) {
      return;
    }
    try {
      const keysToRemove: string[] = [];
      for (let i = 0; i < storage.length; i += 1) {
        const storageKey = storage.key(i);
        if (storageKey && storageKey.startsWith(SESSION_STORAGE_PREFIX)) {
          keysToRemove.push(storageKey);
        }
      }
      for (const k of keysToRemove) {
        storage.removeItem(k);
      }
    } catch {
      // Ignore errors.
    }
  }

  private initAuthSyncChannel(): void {
    if (typeof BroadcastChannel === "undefined") {
      return;
    }
    try {
      const channel = new BroadcastChannel(AUTH_SYNC_CHANNEL);
      channel.onmessage = (event: MessageEvent<AuthSyncMessage>) => {
        const msg = event.data;
        if (!msg || typeof msg !== "object" || msg.fromTabId === this.tabSessionId) {
          return;
        }
        this.handleAuthSyncMessage(msg);
      };
      this.authChannel = channel;
      // Request active session tokens from any already-open tab so opening a 2nd tab
      // automatically inherits session credentials without re-pasting.
      this.postAuthMessage({ type: "sync_request", fromTabId: this.tabSessionId });
    } catch {
      this.authChannel = null;
    }
  }

  private postAuthMessage(msg: AuthSyncMessage): void {
    if (!this.authChannel) {
      return;
    }
    try {
      this.authChannel.postMessage(msg);
    } catch {
      // Ignore if channel was closed.
    }
  }

  private handleAuthSyncMessage(msg: AuthSyncMessage): void {
    switch (msg.type) {
      case "sync_request": {
        if (this.sessionTokens.size === 0) {
          return;
        }
        const active: Record<string, StoredCredentialRecord> = {};
        for (const [k, rec] of this.sessionTokens.entries()) {
          if (!isExpired(rec)) {
            active[k] = rec;
          }
        }
        if (Object.keys(active).length > 0) {
          this.postAuthMessage({
            type: "sync_response",
            fromTabId: this.tabSessionId,
            tokens: active,
          });
        }
        break;
      }
      case "sync_response": {
        let changed = false;
        for (const [key, rec] of Object.entries(msg.tokens ?? {})) {
          if (!rec || typeof rec.token !== "string" || isExpired(rec)) {
            continue;
          }
          const existing = this.sessionTokens.get(key);
          if (!existing || rec.updatedAt > existing.updatedAt) {
            this.sessionTokens.set(key, rec);
            this.writeSessionStorageRecord(key, rec);
            changed = true;
          }
        }
        if (changed) {
          this.emitCredentialChange();
        }
        break;
      }
      case "token_set": {
        if (msg.record && typeof msg.record.token === "string" && !isExpired(msg.record)) {
          this.sessionTokens.set(msg.key, msg.record);
          this.writeSessionStorageRecord(msg.key, msg.record);
          this.emitCredentialChange();
        }
        break;
      }
      case "token_delete": {
        const had = this.sessionTokens.delete(msg.key);
        this.removeSessionStorageRecord(msg.key);
        if (had) {
          this.emitCredentialChange();
        }
        break;
      }
      case "device_changed": {
        if (msg.key) {
          this.sessionTokens.delete(msg.key);
          this.removeSessionStorageRecord(msg.key);
        }
        this.emitCredentialChange();
        break;
      }
      case "clear_all": {
        this.sessionTokens.clear();
        this.clearSessionStorageRecords();
        this.emitCredentialChange();
        break;
      }
    }
  }

  private emitCredentialChange(): void {
    for (const listener of Array.from(this.credentialListeners)) {
      try {
        listener();
      } catch {
        // Isolate subscriber errors.
      }
    }
  }

  // -------------------------------------------------------------------------
  // Identity & Preferences
  // -------------------------------------------------------------------------

  async getClientId(): Promise<string> {
    if (this.clientIdPromise) {
      return this.clientIdPromise;
    }
    this.clientIdPromise = (async () => {
      const db = await this.getDb();
      const existing = await idbGet<MetaRecord>(db, DEVICE_LOCAL_STORES.META, "client_id");
      if (existing && typeof existing.value === "string" && existing.value.length > 0) {
        return existing.value;
      }
      const generated = generateUuidV4();
      const record: MetaRecord = {
        key: "client_id",
        value: generated,
        updatedAt: new Date().toISOString(),
      };
      await idbPut(db, DEVICE_LOCAL_STORES.META, record);
      return generated;
    })();

    try {
      return await this.clientIdPromise;
    } catch (err) {
      this.clientIdPromise = null;
      throw err;
    }
  }

  getTabSessionId(): string {
    return this.tabSessionId;
  }

  async getPreferences(): Promise<DevicePreferences> {
    const db = await this.getDb();
    const record = await idbGet<MetaRecord>(db, DEVICE_LOCAL_STORES.META, "preferences");
    if (!record || typeof record.value !== "object" || record.value === null) {
      return { ...DEFAULT_PREFERENCES };
    }
    return {
      ...DEFAULT_PREFERENCES,
      ...(record.value as Partial<DevicePreferences>),
    };
  }

  async updatePreferences(patch: Partial<DevicePreferences>): Promise<DevicePreferences> {
    const current = await this.getPreferences();
    const next: DevicePreferences = {
      ...current,
      ...patch,
    };
    const db = await this.getDb();
    const record: MetaRecord = {
      key: "preferences",
      value: next,
      updatedAt: new Date().toISOString(),
    };
    await idbPut(db, DEVICE_LOCAL_STORES.META, record);
    return next;
  }

  // -------------------------------------------------------------------------
  // Isolated Credential Store
  // -------------------------------------------------------------------------

  async getToken(key: string): Promise<string | null> {
    // 1. Check in-memory session token map first
    const mem = this.sessionTokens.get(key);
    if (mem) {
      if (isExpired(mem)) {
        this.sessionTokens.delete(key);
        this.removeSessionStorageRecord(key);
      } else {
        return mem.token;
      }
    }

    // 2. Check sessionStorage (covers same-tab reloads or sibling instances)
    const storage = getSafeSessionStorage();
    if (storage) {
      try {
        const raw = storage.getItem(`${SESSION_STORAGE_PREFIX}${key}`);
        if (raw) {
          const parsed = JSON.parse(raw) as StoredCredentialRecord;
          if (parsed && typeof parsed.token === "string") {
            if (isExpired(parsed)) {
              storage.removeItem(`${SESSION_STORAGE_PREFIX}${key}`);
            } else {
              this.sessionTokens.set(key, parsed);
              return parsed.token;
            }
          }
        }
      } catch {
        // Ignore corrupt sessionStorage entry.
      }
    }

    // 3. Check isolated IndexedDB `credentials` store ("device" persistence mode)
    const db = await this.getDb();
    const persisted = await idbGet<StoredCredentialRecord>(
      db,
      DEVICE_LOCAL_STORES.CREDENTIALS,
      key
    );
    if (!persisted) {
      return null;
    }
    if (isExpired(persisted)) {
      // Auto-purge expired credential on read.
      await idbDelete(db, DEVICE_LOCAL_STORES.CREDENTIALS, key);
      return null;
    }
    return persisted.token;
  }

  async setToken(
    key: string,
    token: string,
    mode?: TokenPersistenceMode,
    ttlDays?: number
  ): Promise<void> {
    const trimmed = token.trim();
    if (!trimmed) {
      await this.deleteToken(key);
      return;
    }

    const prefs = await this.getPreferences();
    const effectiveMode: TokenPersistenceMode = mode ?? prefs.tokenPersistenceMode ?? "session";
    const nowIso = new Date().toISOString();
    const db = await this.getDb();

    if (effectiveMode === "device") {
      const effectiveTtlDays = ttlDays ?? prefs.tokenTtlDays ?? DEFAULT_PREFERENCES.tokenTtlDays;
      const expiresAt =
        effectiveTtlDays !== 0
          ? new Date(Date.now() + effectiveTtlDays * 86_400_000).toISOString()
          : null;

      const record: StoredCredentialRecord = {
        key,
        token: trimmed,
        expiresAt,
        updatedAt: nowIso,
      };

      // Clear any session-only copy so device store is the single source of truth.
      this.sessionTokens.delete(key);
      this.removeSessionStorageRecord(key);
      await idbPut(db, DEVICE_LOCAL_STORES.CREDENTIALS, record);
      this.postAuthMessage({ type: "device_changed", fromTabId: this.tabSessionId, key });
      this.emitCredentialChange();
      return;
    }

    // "session" mode: memory + sessionStorage + BroadcastChannel cross-tab sync
    const record: StoredCredentialRecord = {
      key,
      token: trimmed,
      expiresAt: null,
      updatedAt: nowIso,
    };
    this.sessionTokens.set(key, record);
    this.writeSessionStorageRecord(key, record);

    // Ensure no stale persisted copy lingers in IndexedDB credentials store.
    await idbDelete(db, DEVICE_LOCAL_STORES.CREDENTIALS, key);

    this.postAuthMessage({
      type: "token_set",
      fromTabId: this.tabSessionId,
      key,
      record,
    });
    this.emitCredentialChange();
  }

  async deleteToken(key: string): Promise<void> {
    this.sessionTokens.delete(key);
    this.removeSessionStorageRecord(key);
    const db = await this.getDb();
    await idbDelete(db, DEVICE_LOCAL_STORES.CREDENTIALS, key);
    this.postAuthMessage({ type: "token_delete", fromTabId: this.tabSessionId, key });
    this.emitCredentialChange();
  }

  async clearAllCredentials(): Promise<void> {
    this.sessionTokens.clear();
    this.clearSessionStorageRecords();
    const db = await this.getDb();
    await idbClear(db, DEVICE_LOCAL_STORES.CREDENTIALS);
    this.postAuthMessage({ type: "clear_all", fromTabId: this.tabSessionId });
    this.emitCredentialChange();
  }

  subscribeCredentialChanges(listener: () => void): () => void {
    this.credentialListeners.add(listener);
    return () => {
      this.credentialListeners.delete(listener);
    };
  }

  // -------------------------------------------------------------------------
  // Derived Per-Room BM25 Search Index Cache
  // -------------------------------------------------------------------------

  async getRoomSearchIndex(roomId: string): Promise<string | null> {
    const db = await this.getDb();
    const record = await idbGet<RoomSearchIndexRecord>(
      db,
      DEVICE_LOCAL_STORES.ROOM_SEARCH_INDEX,
      roomId
    );
    return record?.serializedJson ?? null;
  }

  async setRoomSearchIndex(roomId: string, serializedJson: string): Promise<void> {
    const db = await this.getDb();
    const record: RoomSearchIndexRecord = {
      roomId,
      serializedJson,
      updatedAt: new Date().toISOString(),
    };
    await idbPut(db, DEVICE_LOCAL_STORES.ROOM_SEARCH_INDEX, record);
  }

  async deleteRoomSearchIndex(roomId: string): Promise<void> {
    const db = await this.getDb();
    await idbDelete(db, DEVICE_LOCAL_STORES.ROOM_SEARCH_INDEX, roomId);
  }

  dispose(): void {
    if (this.authChannel) {
      try {
        this.authChannel.close();
      } catch {
        // Ignore close errors.
      }
      this.authChannel = null;
    }
    this.credentialListeners.clear();
  }
}

export function createDeviceLocalStore(
  options?: BrowserDeviceLocalStoreOptions
): DeviceLocalStore {
  return new BrowserDeviceLocalStore(options);
}
