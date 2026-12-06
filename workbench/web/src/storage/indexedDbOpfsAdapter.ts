/**
 * Local-first `WorkspaceRepository` implementation backed by IndexedDB metadata
 * and dedicated OPFS Web Worker binary storage (with transparent IndexedDB
 * fallback when OPFS is unavailable).
 *
 * Key architectural guarantees:
 *  - Binary blobs are ALWAYS written before IndexedDB metadata commits.
 *  - Unchanged saves are deduplicated by SHA-256 (`deduplicated: true`).
 *  - Binary payloads & thumbnails are exposed strictly as opaque `Blob`/`string`;
 *    internal blob keys / `opfsPath` are NEVER leaked across `WorkspaceRepository`.
 *  - Cross-tab writes are serialized via `navigator.locks` (`room-write:${roomId}`)
 *    and state invalidations are broadcast over `BroadcastChannel("workbench_sync")`.
 *  - `navigator.storage.persist()` is requested on first room creation.
 *  - `sweepOrphanBlobs()` reclaims unreferenced blobs from deleted rooms/artifacts
 *    or aborted saves without touching in-flight or referenced blobs.
 */

import type {
  Artifact,
  ArtifactVersion,
  Chat,
  CreateRoomInput,
  DeviceLocalStore,
  Message,
  PersonalMcpServer,
  PersonalSkill,
  PinnedDoc,
  Room,
  SaveArtifactInput,
  StorageHealthInfo,
  WorkspaceRepository,
  WorkspaceSyncEvent,
} from "../types/contracts";
import { detectArtifactKind } from "./artifactKind";
import { generateUuidV4, sha256Hex, toUint8Array } from "./cryptoUtils";
import { withStorageLock } from "./locks";
import {
  idbDelete,
  idbGet,
  idbGetAll,
  idbGetAllByIndex,
  idbPut,
  idbRequest,
  idbTransactionComplete,
  openWorkbenchDb,
} from "./migrations";
import { OpfsClient } from "./opfsClient";
import { DB_NAME, DOMAIN_STORES } from "./schema";

const WORKSPACE_SYNC_CHANNEL = "workbench_sync";
const BLOB_PREFIX = "blobs/";
const THUMB_PREFIX = "thumbs/";
const PRIVATE_MODE_QUOTA_THRESHOLD_BYTES = 150 * 1024 * 1024; // ~150 MiB heuristic

const textDecoder = new TextDecoder("utf-8");

function blobKeyForHash(sha256: string): string {
  return `${BLOB_PREFIX}${sha256}`;
}

function thumbKeyForArtifact(artifactId: string): string {
  return `${THUMB_PREFIX}${artifactId}.webp`;
}

export interface IndexedDBOPFSAdapterOptions {
  dbName?: string;
  opfsClient?: OpfsClient;
}

export class IndexedDBOPFSAdapter implements WorkspaceRepository {
  private readonly deviceStore: DeviceLocalStore;
  private readonly dbName: string;
  private readonly binaryStore: OpfsClient;
  private readonly changeListeners = new Set<(event: WorkspaceSyncEvent) => void>();
  private readonly inFlightBlobKeys = new Set<string>();
  private syncChannel: BroadcastChannel | null = null;
  private persistenceRequested = false;

  constructor(deviceStore: DeviceLocalStore, options: IndexedDBOPFSAdapterOptions = {}) {
    this.deviceStore = deviceStore;
    this.dbName = options.dbName ?? DB_NAME;
    this.binaryStore = options.opfsClient ?? new OpfsClient({ dbName: this.dbName });
    this.initSyncChannel();
  }

  private getDb(): Promise<IDBDatabase> {
    return openWorkbenchDb({
      dbName: this.dbName,
      sourceTabId: this.deviceStore.getTabSessionId(),
      onVersionChange: () => {
        this.emitLocalChange({
          type: "all",
          sourceTabId: this.deviceStore.getTabSessionId(),
        });
      },
    });
  }

  private initSyncChannel(): void {
    if (typeof BroadcastChannel === "undefined") {
      return;
    }
    try {
      const channel = new BroadcastChannel(WORKSPACE_SYNC_CHANNEL);
      channel.onmessage = (event: MessageEvent<WorkspaceSyncEvent>) => {
        const msg = event.data;
        if (!msg || typeof msg !== "object") {
          return;
        }
        if (msg.sourceTabId === this.deviceStore.getTabSessionId()) {
          return;
        }
        this.emitLocalChange(msg);
      };
      this.syncChannel = channel;
    } catch {
      this.syncChannel = null;
    }
  }

  private emitLocalChange(event: WorkspaceSyncEvent): void {
    for (const listener of Array.from(this.changeListeners)) {
      try {
        listener(event);
      } catch {
        // Isolate subscriber errors.
      }
    }
  }

  private notifyChange(event: Omit<WorkspaceSyncEvent, "sourceTabId">): void {
    const fullEvent: WorkspaceSyncEvent = {
      ...event,
      sourceTabId: this.deviceStore.getTabSessionId(),
    };
    this.emitLocalChange(fullEvent);
    if (this.syncChannel) {
      try {
        this.syncChannel.postMessage(fullEvent);
      } catch {
        // Ignore broadcast failures.
      }
    }
  }

  private requestPersistentStorageBestEffort(): void {
    if (this.persistenceRequested) {
      return;
    }
    this.persistenceRequested = true;
    try {
      if (typeof navigator !== "undefined" && typeof navigator.storage?.persist === "function") {
        void navigator.storage.persist().catch(() => {
          // Non-fatal if browser denies or does not support persist().
        });
      }
    } catch {
      // Ignore errors.
    }
  }

  // -------------------------------------------------------------------------
  // Rooms
  // -------------------------------------------------------------------------

  async listRooms(): Promise<Room[]> {
    const db = await this.getDb();
    const rooms = await idbGetAll<Room>(db, DOMAIN_STORES.ROOMS);
    return rooms.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
  }

  async getRoom(roomId: string): Promise<Room | null> {
    const db = await this.getDb();
    const room = await idbGet<Room>(db, DOMAIN_STORES.ROOMS, roomId);
    return room ?? null;
  }

  async createRoom(input: CreateRoomInput): Promise<Room> {
    const db = await this.getDb();
    const existing = await idbGetAll<Room>(db, DOMAIN_STORES.ROOMS);
    if (existing.length === 0) {
      this.requestPersistentStorageBestEffort();
    }

    const now = new Date().toISOString();
    const room: Room = {
      id: generateUuidV4(),
      name: input.name.trim() || "Untitled Room",
      description: input.description ?? "",
      systemInstructions: input.systemInstructions ?? "",
      defaultSearchScope: input.defaultSearchScope ? [...input.defaultSearchScope] : [],
      enabledSkillIds: input.enabledSkillIds ? [...input.enabledSkillIds] : [],
      enabledMcpIds: input.enabledMcpIds ? [...input.enabledMcpIds] : [],
      autoRunPython: input.autoRunPython ?? false,
      createdAt: now,
      updatedAt: now,
    };

    await idbPut(db, DOMAIN_STORES.ROOMS, room);
    this.notifyChange({ type: "rooms", roomId: room.id });
    return room;
  }

  async updateRoom(roomId: string, patch: Partial<Omit<Room, "id" | "createdAt">>): Promise<Room> {
    return withStorageLock(`room-write:${roomId}`, async () => {
      const db = await this.getDb();
      const existing = await idbGet<Room>(db, DOMAIN_STORES.ROOMS, roomId);
      if (!existing) {
        throw new Error(`Room '${roomId}' not found.`);
      }
      const updated: Room = {
        ...existing,
        ...patch,
        id: existing.id,
        createdAt: existing.createdAt,
        updatedAt: patch.updatedAt ?? new Date().toISOString(),
      };
      await idbPut(db, DOMAIN_STORES.ROOMS, updated);
      this.notifyChange({ type: "rooms", roomId });
      return updated;
    });
  }

  async deleteRoom(roomId: string): Promise<void> {
    await withStorageLock(`room-write:${roomId}`, async () => {
      const db = await this.getDb();

      const chats = await idbGetAllByIndex<Chat>(db, DOMAIN_STORES.CHATS, "by_roomId", roomId);
      const messagesByChat = await Promise.all(
        chats.map((chat) =>
          idbGetAllByIndex<Message>(db, DOMAIN_STORES.MESSAGES, "by_chatId", chat.id)
        )
      );
      const artifacts = await idbGetAllByIndex<Artifact>(
        db,
        DOMAIN_STORES.ARTIFACTS,
        "by_roomId",
        roomId
      );
      const versions = await idbGetAllByIndex<ArtifactVersion>(
        db,
        DOMAIN_STORES.ARTIFACT_VERSIONS,
        "by_roomId",
        roomId
      );
      const pins = await idbGetAllByIndex<PinnedDoc>(
        db,
        DOMAIN_STORES.PINNED_DOCS,
        "by_roomId",
        roomId
      );

      const tx = db.transaction(
        [
          DOMAIN_STORES.ROOMS,
          DOMAIN_STORES.CHATS,
          DOMAIN_STORES.MESSAGES,
          DOMAIN_STORES.ARTIFACTS,
          DOMAIN_STORES.ARTIFACT_VERSIONS,
          DOMAIN_STORES.PINNED_DOCS,
        ],
        "readwrite"
      );

      tx.objectStore(DOMAIN_STORES.ROOMS).delete(roomId);
      const chatStore = tx.objectStore(DOMAIN_STORES.CHATS);
      for (const chat of chats) {
        chatStore.delete(chat.id);
      }
      const messageStore = tx.objectStore(DOMAIN_STORES.MESSAGES);
      for (const msgs of messagesByChat) {
        for (const msg of msgs) {
          messageStore.delete(msg.id);
        }
      }
      const artifactStore = tx.objectStore(DOMAIN_STORES.ARTIFACTS);
      for (const artifact of artifacts) {
        artifactStore.delete(artifact.id);
      }
      const versionStore = tx.objectStore(DOMAIN_STORES.ARTIFACT_VERSIONS);
      for (const ver of versions) {
        versionStore.delete(ver.id);
      }
      const pinStore = tx.objectStore(DOMAIN_STORES.PINNED_DOCS);
      for (const pin of pins) {
        pinStore.delete(pin.id);
      }

      await idbTransactionComplete(tx);
      // Clear derived room BM25 cache. Unreferenced binary blobs are safely reclaimed by sweepOrphanBlobs().
      await this.deviceStore.deleteRoomSearchIndex(roomId);
    });

    this.notifyChange({ type: "rooms", roomId });
  }

  // -------------------------------------------------------------------------
  // Chats & Messages
  // -------------------------------------------------------------------------

  async listChats(roomId: string): Promise<Chat[]> {
    const db = await this.getDb();
    const chats = await idbGetAllByIndex<Chat>(db, DOMAIN_STORES.CHATS, "by_roomId", roomId);
    return chats.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
  }

  async getChat(chatId: string): Promise<Chat | null> {
    const db = await this.getDb();
    const chat = await idbGet<Chat>(db, DOMAIN_STORES.CHATS, chatId);
    return chat ?? null;
  }

  async createChat(roomId: string, title = "New Chat", modelId?: string): Promise<Chat> {
    const db = await this.getDb();
    const now = new Date().toISOString();
    const chat: Chat = {
      id: generateUuidV4(),
      roomId,
      title: title.trim() || "New Chat",
      modelId,
      attachedArtifactIds: [],
      pendingApproval: null,
      createdAt: now,
      updatedAt: now,
    };

    const tx = db.transaction([DOMAIN_STORES.CHATS, DOMAIN_STORES.ROOMS], "readwrite");
    tx.objectStore(DOMAIN_STORES.CHATS).put(chat);
    const room = (await idbRequest(tx.objectStore(DOMAIN_STORES.ROOMS).get(roomId))) as
      | Room
      | undefined;
    if (room) {
      tx.objectStore(DOMAIN_STORES.ROOMS).put({ ...room, updatedAt: now });
    }
    await idbTransactionComplete(tx);

    this.notifyChange({ type: "chats", roomId, chatId: chat.id });
    return chat;
  }

  async updateChat(
    chatId: string,
    patch: Partial<Omit<Chat, "id" | "roomId" | "createdAt">>
  ): Promise<Chat> {
    const db = await this.getDb();
    const existing = await idbGet<Chat>(db, DOMAIN_STORES.CHATS, chatId);
    if (!existing) {
      throw new Error(`Chat '${chatId}' not found.`);
    }
    const updated: Chat = {
      ...existing,
      ...patch,
      id: existing.id,
      roomId: existing.roomId,
      createdAt: existing.createdAt,
      updatedAt: patch.updatedAt ?? new Date().toISOString(),
    };
    await idbPut(db, DOMAIN_STORES.CHATS, updated);
    this.notifyChange({ type: "chats", roomId: updated.roomId, chatId });
    return updated;
  }

  async deleteChat(chatId: string): Promise<void> {
    const db = await this.getDb();
    const existing = await idbGet<Chat>(db, DOMAIN_STORES.CHATS, chatId);
    if (!existing) {
      return;
    }
    const msgs = await idbGetAllByIndex<Message>(db, DOMAIN_STORES.MESSAGES, "by_chatId", chatId);
    const tx = db.transaction([DOMAIN_STORES.CHATS, DOMAIN_STORES.MESSAGES], "readwrite");
    tx.objectStore(DOMAIN_STORES.CHATS).delete(chatId);
    const msgStore = tx.objectStore(DOMAIN_STORES.MESSAGES);
    for (const msg of msgs) {
      msgStore.delete(msg.id);
    }
    await idbTransactionComplete(tx);
    this.notifyChange({ type: "chats", roomId: existing.roomId, chatId });
  }

  async listMessages(chatId: string): Promise<Message[]> {
    const db = await this.getDb();
    const msgs = await idbGetAllByIndex<Message>(db, DOMAIN_STORES.MESSAGES, "by_chatId", chatId);
    return msgs.sort((a, b) => a.seq - b.seq);
  }

  async appendMessage(
    message: Omit<Message, "id" | "seq" | "createdAt"> & { id?: string; createdAt?: string }
  ): Promise<Message> {
    return withStorageLock(`chat-write:${message.chatId}`, async () => {
      const db = await this.getDb();
      const existingMessages = await idbGetAllByIndex<Message>(
        db,
        DOMAIN_STORES.MESSAGES,
        "by_chatId",
        message.chatId
      );
      const maxSeq = existingMessages.reduce((acc, item) => (item.seq > acc ? item.seq : acc), 0);
      const now = message.createdAt ?? new Date().toISOString();

      const full: Message = {
        ...message,
        id: message.id ?? generateUuidV4(),
        seq: maxSeq + 1,
        citations: message.citations ? [...message.citations] : [],
        toolCalls: message.toolCalls ? [...message.toolCalls] : [],
        attachedArtifactIds: message.attachedArtifactIds ? [...message.attachedArtifactIds] : [],
        producedArtifactIds: message.producedArtifactIds ? [...message.producedArtifactIds] : [],
        createdAt: now,
      };

      const tx = db.transaction([DOMAIN_STORES.MESSAGES, DOMAIN_STORES.CHATS], "readwrite");
      tx.objectStore(DOMAIN_STORES.MESSAGES).put(full);
      const chat = (await idbRequest(tx.objectStore(DOMAIN_STORES.CHATS).get(message.chatId))) as
        | Chat
        | undefined;
      if (chat) {
        tx.objectStore(DOMAIN_STORES.CHATS).put({ ...chat, updatedAt: now });
      }
      await idbTransactionComplete(tx);

      this.notifyChange({ type: "messages", roomId: chat?.roomId, chatId: message.chatId });
      return full;
    });
  }

  async updateMessage(
    messageId: string,
    patch: Partial<Omit<Message, "id" | "chatId" | "seq">>
  ): Promise<Message> {
    const db = await this.getDb();
    const existing = await idbGet<Message>(db, DOMAIN_STORES.MESSAGES, messageId);
    if (!existing) {
      throw new Error(`Message '${messageId}' not found.`);
    }
    const updated: Message = {
      ...existing,
      ...patch,
      id: existing.id,
      chatId: existing.chatId,
      seq: existing.seq,
    };
    await idbPut(db, DOMAIN_STORES.MESSAGES, updated);
    this.notifyChange({ type: "messages", chatId: existing.chatId });
    return updated;
  }

  // -------------------------------------------------------------------------
  // Artifacts & Versions (opaque payloads; never leaks opfsPath)
  // -------------------------------------------------------------------------

  async listArtifacts(roomId: string): Promise<Artifact[]> {
    const db = await this.getDb();
    const artifacts = await idbGetAllByIndex<Artifact>(
      db,
      DOMAIN_STORES.ARTIFACTS,
      "by_roomId",
      roomId
    );
    return artifacts.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
  }

  async getArtifact(artifactId: string): Promise<Artifact | null> {
    const db = await this.getDb();
    const artifact = await idbGet<Artifact>(db, DOMAIN_STORES.ARTIFACTS, artifactId);
    return artifact ?? null;
  }

  async listArtifactVersions(artifactId: string): Promise<ArtifactVersion[]> {
    const db = await this.getDb();
    const versions = await idbGetAllByIndex<ArtifactVersion>(
      db,
      DOMAIN_STORES.ARTIFACT_VERSIONS,
      "by_artifactId",
      artifactId
    );
    return versions.sort((a, b) => a.version - b.version);
  }

  async saveArtifactVersion(
    input: SaveArtifactInput
  ): Promise<{ artifact: Artifact; version: ArtifactVersion; deduplicated: boolean }> {
    const bytes = await toUint8Array(input.data);
    const sha256 = await sha256Hex(bytes);
    const kind = input.kind ?? detectArtifactKind(input.name, input.mimeType);
    const thumbBytes = input.thumbnailBlob ? await toUint8Array(input.thumbnailBlob) : null;

    return withStorageLock(`room-write:${input.roomId}`, async () => {
      const db = await this.getDb();

      let existing: Artifact | undefined;
      if (input.artifactId) {
        existing = await idbGet<Artifact>(db, DOMAIN_STORES.ARTIFACTS, input.artifactId);
      } else {
        const matches = await idbGetAllByIndex<Artifact>(
          db,
          DOMAIN_STORES.ARTIFACTS,
          "by_roomId_name",
          [input.roomId, input.name]
        );
        existing = matches[0];
      }

      const blobKey = blobKeyForHash(sha256);

      // Deduplicate unchanged saves via SHA-256 when blob is already present.
      if (existing && existing.sha256 === sha256) {
        const versions = await idbGetAllByIndex<ArtifactVersion>(
          db,
          DOMAIN_STORES.ARTIFACT_VERSIONS,
          "by_artifactId",
          existing.id
        );
        const currentVer = versions.find((v) => v.version === existing!.currentVersion);
        if (currentVer) {
          const blobPresent = await this.binaryStore.exists(blobKey);
          if (!blobPresent) {
            // Self-heal missing blob if binary store was cleared externally.
            await this.binaryStore.write(blobKey, bytes);
          }
          if (thumbBytes && !existing.hasThumbnail) {
            const tKey = thumbKeyForArtifact(existing.id);
            await this.binaryStore.write(tKey, thumbBytes);
            const patched: Artifact = {
              ...existing,
              hasThumbnail: true,
              width: input.width ?? existing.width,
              height: input.height ?? existing.height,
            };
            await idbPut(db, DOMAIN_STORES.ARTIFACTS, patched);
            existing = patched;
          }
          return { artifact: existing, version: currentVer, deduplicated: true };
        }
      }

      const artifactId = existing?.id ?? input.artifactId ?? generateUuidV4();
      const thumbKey = thumbBytes ? thumbKeyForArtifact(artifactId) : null;

      // Protect in-flight blobs from concurrent orphan sweeps.
      this.inFlightBlobKeys.add(blobKey);
      if (thumbKey) {
        this.inFlightBlobKeys.add(thumbKey);
      }

      try {
        // CRITICAL: Always write binary blob BEFORE committing IndexedDB metadata.
        const alreadyStored = await this.binaryStore.exists(blobKey);
        if (!alreadyStored) {
          await this.binaryStore.write(blobKey, bytes);
        }
        if (thumbBytes && thumbKey) {
          await this.binaryStore.write(thumbKey, thumbBytes);
        }

        const now = new Date().toISOString();
        const nextVersion = existing ? existing.currentVersion + 1 : 1;

        const artifact: Artifact = {
          id: artifactId,
          roomId: input.roomId,
          name: input.name,
          mimeType: input.mimeType || "application/octet-stream",
          kind,
          currentVersion: nextVersion,
          sha256,
          sizeBytes: bytes.byteLength,
          pageCount: input.pageCount ?? existing?.pageCount,
          isScannedPdf: input.isScannedPdf ?? existing?.isScannedPdf,
          width: input.width ?? existing?.width,
          height: input.height ?? existing?.height,
          hasThumbnail: thumbBytes ? true : existing?.hasThumbnail,
          createdBy: existing?.createdBy ?? input.createdBy,
          createdAt: existing?.createdAt ?? now,
          updatedAt: now,
        };

        const version: ArtifactVersion = {
          id: generateUuidV4(),
          artifactId,
          roomId: input.roomId,
          version: nextVersion,
          sha256,
          sizeBytes: bytes.byteLength,
          mimeType: artifact.mimeType,
          pageCount: input.pageCount,
          isScannedPdf: input.isScannedPdf,
          changeSummary:
            input.changeSummary ?? (existing ? `Updated to v${nextVersion}` : "Initial version"),
          createdBy: input.createdBy,
          createdAt: now,
        };

        const tx = db.transaction(
          [DOMAIN_STORES.ARTIFACTS, DOMAIN_STORES.ARTIFACT_VERSIONS, DOMAIN_STORES.ROOMS],
          "readwrite"
        );
        tx.objectStore(DOMAIN_STORES.ARTIFACTS).put(artifact);
        tx.objectStore(DOMAIN_STORES.ARTIFACT_VERSIONS).put(version);

        const room = (await idbRequest(tx.objectStore(DOMAIN_STORES.ROOMS).get(input.roomId))) as
          | Room
          | undefined;
        if (room) {
          tx.objectStore(DOMAIN_STORES.ROOMS).put({ ...room, updatedAt: now });
        }
        await idbTransactionComplete(tx);

        this.notifyChange({ type: "artifacts", roomId: input.roomId });
        return { artifact, version, deduplicated: false };
      } finally {
        this.inFlightBlobKeys.delete(blobKey);
        if (thumbKey) {
          this.inFlightBlobKeys.delete(thumbKey);
        }
      }
    });
  }

  async revertArtifactVersion(
    artifactId: string,
    targetVersion: number,
    changeSummary?: string
  ): Promise<{ artifact: Artifact; version: ArtifactVersion }> {
    const initial = await this.getArtifact(artifactId);
    if (!initial) {
      throw new Error(`Artifact '${artifactId}' not found.`);
    }

    return withStorageLock(`room-write:${initial.roomId}`, async () => {
      const db = await this.getDb();
      const existing = await idbGet<Artifact>(db, DOMAIN_STORES.ARTIFACTS, artifactId);
      if (!existing) {
        throw new Error(`Artifact '${artifactId}' not found.`);
      }

      const versions = await idbGetAllByIndex<ArtifactVersion>(
        db,
        DOMAIN_STORES.ARTIFACT_VERSIONS,
        "by_artifactId",
        artifactId
      );
      const target = versions.find((v) => v.version === targetVersion);
      if (!target) {
        throw new Error(`Artifact '${artifactId}' version v${targetVersion} not found.`);
      }

      const blobKey = blobKeyForHash(target.sha256);
      const exists = await this.binaryStore.exists(blobKey);
      if (!exists) {
        throw new Error(
          `Binary payload for artifact '${artifactId}' v${targetVersion} is missing from local storage.`
        );
      }

      const now = new Date().toISOString();
      const nextVersion = existing.currentVersion + 1;

      const updatedArtifact: Artifact = {
        ...existing,
        currentVersion: nextVersion,
        sha256: target.sha256,
        sizeBytes: target.sizeBytes,
        mimeType: target.mimeType,
        pageCount: target.pageCount ?? existing.pageCount,
        isScannedPdf: target.isScannedPdf ?? existing.isScannedPdf,
        updatedAt: now,
      };

      const newVersion: ArtifactVersion = {
        id: generateUuidV4(),
        artifactId: existing.id,
        roomId: existing.roomId,
        version: nextVersion,
        sha256: target.sha256,
        sizeBytes: target.sizeBytes,
        mimeType: target.mimeType,
        pageCount: target.pageCount,
        isScannedPdf: target.isScannedPdf,
        changeSummary: changeSummary ?? `Reverted to v${targetVersion}`,
        createdBy: "user",
        createdAt: now,
      };

      const tx = db.transaction(
        [DOMAIN_STORES.ARTIFACTS, DOMAIN_STORES.ARTIFACT_VERSIONS],
        "readwrite"
      );
      tx.objectStore(DOMAIN_STORES.ARTIFACTS).put(updatedArtifact);
      tx.objectStore(DOMAIN_STORES.ARTIFACT_VERSIONS).put(newVersion);
      await idbTransactionComplete(tx);

      this.notifyChange({ type: "artifacts", roomId: existing.roomId });
      return { artifact: updatedArtifact, version: newVersion };
    });
  }

  async deleteArtifact(artifactId: string): Promise<void> {
    const existing = await this.getArtifact(artifactId);
    if (!existing) {
      return;
    }

    await withStorageLock(`room-write:${existing.roomId}`, async () => {
      const db = await this.getDb();
      const versions = await idbGetAllByIndex<ArtifactVersion>(
        db,
        DOMAIN_STORES.ARTIFACT_VERSIONS,
        "by_artifactId",
        artifactId
      );

      const tx = db.transaction(
        [DOMAIN_STORES.ARTIFACTS, DOMAIN_STORES.ARTIFACT_VERSIONS],
        "readwrite"
      );
      tx.objectStore(DOMAIN_STORES.ARTIFACTS).delete(artifactId);
      const versionStore = tx.objectStore(DOMAIN_STORES.ARTIFACT_VERSIONS);
      for (const ver of versions) {
        versionStore.delete(ver.id);
      }
      await idbTransactionComplete(tx);
    });

    this.notifyChange({ type: "artifacts", roomId: existing.roomId });
  }

  private async resolveVersionRecord(
    artifactId: string,
    version?: number
  ): Promise<{ artifact: Artifact; versionRecord: ArtifactVersion } | null> {
    const db = await this.getDb();
    const artifact = await idbGet<Artifact>(db, DOMAIN_STORES.ARTIFACTS, artifactId);
    if (!artifact) {
      return null;
    }
    const targetVersion = version ?? artifact.currentVersion;
    const matches = await idbGetAllByIndex<ArtifactVersion>(
      db,
      DOMAIN_STORES.ARTIFACT_VERSIONS,
      "by_artifactId_version",
      [artifactId, targetVersion]
    );
    const versionRecord = matches[0];
    if (!versionRecord) {
      return null;
    }
    return { artifact, versionRecord };
  }

  async readArtifactBlob(artifactId: string, version?: number): Promise<Blob | null> {
    const resolved = await this.resolveVersionRecord(artifactId, version);
    if (!resolved) {
      return null;
    }
    const bytes = await this.binaryStore.read(blobKeyForHash(resolved.versionRecord.sha256));
    if (!bytes) {
      return null;
    }
    const copy = new Uint8Array(bytes.byteLength);
    copy.set(bytes);
    return new Blob([copy.buffer], {
      type: resolved.versionRecord.mimeType || resolved.artifact.mimeType || "application/octet-stream",
    });
  }

  async readArtifactText(artifactId: string, version?: number): Promise<string | null> {
    const resolved = await this.resolveVersionRecord(artifactId, version);
    if (!resolved) {
      return null;
    }
    const bytes = await this.binaryStore.read(blobKeyForHash(resolved.versionRecord.sha256));
    if (!bytes) {
      return null;
    }
    return textDecoder.decode(bytes);
  }

  async readArtifactThumbnail(artifactId: string): Promise<Blob | null> {
    const artifact = await this.getArtifact(artifactId);
    if (!artifact || !artifact.hasThumbnail) {
      return null;
    }
    const bytes = await this.binaryStore.read(thumbKeyForArtifact(artifactId));
    if (!bytes) {
      return null;
    }
    const copy = new Uint8Array(bytes.byteLength);
    copy.set(bytes);
    return new Blob([copy.buffer], { type: "image/webp" });
  }

  // -------------------------------------------------------------------------
  // Pinned Docs (Provider-Neutral)
  // -------------------------------------------------------------------------

  async listPinnedDocs(roomId: string): Promise<PinnedDoc[]> {
    const db = await this.getDb();
    const pins = await idbGetAllByIndex<PinnedDoc>(
      db,
      DOMAIN_STORES.PINNED_DOCS,
      "by_roomId",
      roomId
    );
    return pins.sort((a, b) => b.pinnedAt.localeCompare(a.pinnedAt));
  }

  async pinDoc(doc: Omit<PinnedDoc, "id" | "pinnedAt">): Promise<PinnedDoc> {
    const db = await this.getDb();
    const existing = await idbGetAllByIndex<PinnedDoc>(
      db,
      DOMAIN_STORES.PINNED_DOCS,
      "by_roomId",
      doc.roomId
    );
    const duplicate = existing.find(
      (p) => p.provider === doc.provider && p.externalDocId === doc.externalDocId
    );

    const now = new Date().toISOString();
    const record: PinnedDoc = duplicate
      ? {
          ...duplicate,
          ...doc,
          id: duplicate.id,
          pinnedAt: now,
        }
      : {
          ...doc,
          id: generateUuidV4(),
          pinnedAt: now,
        };

    await idbPut(db, DOMAIN_STORES.PINNED_DOCS, record);
    this.notifyChange({ type: "pins", roomId: doc.roomId });
    return record;
  }

  async updatePinnedDocNote(pinId: string, note: string): Promise<PinnedDoc> {
    const db = await this.getDb();
    const existing = await idbGet<PinnedDoc>(db, DOMAIN_STORES.PINNED_DOCS, pinId);
    if (!existing) {
      throw new Error(`Pinned doc '${pinId}' not found.`);
    }
    const updated: PinnedDoc = { ...existing, note };
    await idbPut(db, DOMAIN_STORES.PINNED_DOCS, updated);
    this.notifyChange({ type: "pins", roomId: existing.roomId });
    return updated;
  }

  async unpinDoc(pinId: string): Promise<void> {
    const db = await this.getDb();
    const existing = await idbGet<PinnedDoc>(db, DOMAIN_STORES.PINNED_DOCS, pinId);
    if (!existing) {
      return;
    }
    await idbDelete(db, DOMAIN_STORES.PINNED_DOCS, pinId);
    this.notifyChange({ type: "pins", roomId: existing.roomId });
  }

  // -------------------------------------------------------------------------
  // Personal Skills
  // -------------------------------------------------------------------------

  async listPersonalSkills(): Promise<PersonalSkill[]> {
    const db = await this.getDb();
    const skills = await idbGetAll<PersonalSkill>(db, DOMAIN_STORES.PERSONAL_SKILLS);
    return skills.sort((a, b) => a.name.localeCompare(b.name));
  }

  async savePersonalSkill(
    skill: Omit<PersonalSkill, "id" | "updatedAt"> & { id?: string }
  ): Promise<PersonalSkill> {
    const db = await this.getDb();
    const record: PersonalSkill = {
      id: skill.id ?? generateUuidV4(),
      slug: skill.slug.trim(),
      name: skill.name.trim(),
      description: skill.description ?? "",
      bodyMarkdown: skill.bodyMarkdown ?? "",
      updatedAt: new Date().toISOString(),
    };
    await idbPut(db, DOMAIN_STORES.PERSONAL_SKILLS, record);
    this.notifyChange({ type: "skills" });
    return record;
  }

  async deletePersonalSkill(skillId: string): Promise<void> {
    const db = await this.getDb();
    await idbDelete(db, DOMAIN_STORES.PERSONAL_SKILLS, skillId);
    this.notifyChange({ type: "skills" });
  }

  // -------------------------------------------------------------------------
  // Personal MCP Servers
  // -------------------------------------------------------------------------

  async listPersonalMcpServers(): Promise<PersonalMcpServer[]> {
    const db = await this.getDb();
    const servers = await idbGetAll<PersonalMcpServer>(db, DOMAIN_STORES.PERSONAL_MCP_SERVERS);
    return servers.sort((a, b) => a.name.localeCompare(b.name));
  }

  async savePersonalMcpServer(
    server: Omit<PersonalMcpServer, "id" | "updatedAt"> & { id?: string }
  ): Promise<PersonalMcpServer> {
    const db = await this.getDb();
    const record: PersonalMcpServer = {
      id: server.id ?? generateUuidV4(),
      name: server.name.trim(),
      url: server.url.trim(),
      authMode: server.authMode,
      updatedAt: new Date().toISOString(),
    };
    await idbPut(db, DOMAIN_STORES.PERSONAL_MCP_SERVERS, record);
    this.notifyChange({ type: "mcp" });
    return record;
  }

  async deletePersonalMcpServer(serverId: string): Promise<void> {
    const db = await this.getDb();
    await idbDelete(db, DOMAIN_STORES.PERSONAL_MCP_SERVERS, serverId);
    this.notifyChange({ type: "mcp" });
  }

  // -------------------------------------------------------------------------
  // Storage Health, Orphan GC & Sync Subscription
  // -------------------------------------------------------------------------

  async getStorageHealth(): Promise<StorageHealthInfo> {
    let persisted = false;
    let usageBytes = 0;
    let quotaBytes = 0;

    if (typeof navigator !== "undefined" && navigator.storage) {
      if (typeof navigator.storage.persisted === "function") {
        try {
          persisted = await navigator.storage.persisted();
        } catch {
          persisted = false;
        }
      }
      if (typeof navigator.storage.estimate === "function") {
        try {
          const estimate = await navigator.storage.estimate();
          usageBytes = estimate.usage ?? 0;
          quotaBytes = estimate.quota ?? 0;
        } catch {
          usageBytes = 0;
          quotaBytes = 0;
        }
      }
    }

    const storageBackend = await this.binaryStore.getBackend();
    const percentUsed =
      quotaBytes > 0 ? Math.min(100, Math.round((usageBytes / quotaBytes) * 10000) / 100) : 0;
    const warningAt70Pct = percentUsed >= 70;

    // Heuristic private/incognito detection:
    // 1. Firefox private mode rejects OPFS getDirectory() with SecurityError.
    // 2. Chromium/Safari private modes sharply restrict storage quota (< ~150 MiB).
    const isLikelyPrivateMode =
      this.binaryStore.hadSecurityError() ||
      (quotaBytes > 0 && quotaBytes < PRIVATE_MODE_QUOTA_THRESHOLD_BYTES);

    return {
      persisted,
      usageBytes,
      quotaBytes,
      percentUsed,
      warningAt70Pct,
      isLikelyPrivateMode,
      storageBackend,
    };
  }

  async sweepOrphanBlobs(): Promise<number> {
    return withStorageLock("orphan-gc", async () => {
      const db = await this.getDb();
      const [artifacts, versions, allKeys] = await Promise.all([
        idbGetAll<Artifact>(db, DOMAIN_STORES.ARTIFACTS),
        idbGetAll<ArtifactVersion>(db, DOMAIN_STORES.ARTIFACT_VERSIONS),
        this.binaryStore.list(),
      ]);

      const referencedKeys = new Set<string>();
      for (const ver of versions) {
        referencedKeys.add(blobKeyForHash(ver.sha256));
      }
      for (const art of artifacts) {
        referencedKeys.add(blobKeyForHash(art.sha256));
        if (art.hasThumbnail) {
          referencedKeys.add(thumbKeyForArtifact(art.id));
        }
      }

      let deletedCount = 0;
      for (const key of allKeys) {
        if (referencedKeys.has(key) || this.inFlightBlobKeys.has(key)) {
          continue;
        }
        await this.binaryStore.delete(key);
        deletedCount += 1;
      }

      return deletedCount;
    });
  }

  subscribeChanges(listener: (event: WorkspaceSyncEvent) => void): () => void {
    this.changeListeners.add(listener);
    return () => {
      this.changeListeners.delete(listener);
    };
  }

  dispose(): void {
    if (this.syncChannel) {
      try {
        this.syncChannel.close();
      } catch {
        // Ignore close errors.
      }
      this.syncChannel = null;
    }
    this.binaryStore.dispose();
    this.changeListeners.clear();
  }
}

export function createWorkspaceRepository(
  deviceStore: DeviceLocalStore,
  options?: IndexedDBOPFSAdapterOptions
): WorkspaceRepository {
  return new IndexedDBOPFSAdapter(deviceStore, options);
}
