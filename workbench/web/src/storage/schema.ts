/**
 * IndexedDB schema definitions for AI Workbench (Local-First Edition).
 *
 * Strictly separates:
 *  - Domain stores (WorkspaceRepository seam — exportable & future server-syncable)
 *  - Device-local stores (DeviceLocalStore — NEVER exported, always local to browser)
 */

export const DB_NAME = "ai-workbench-v1";
export const CURRENT_SCHEMA_VERSION = 2;

/** Domain stores belonging to WorkspaceRepository. */
export const DOMAIN_STORES = {
  ROOMS: "rooms",
  CHATS: "chats",
  MESSAGES: "messages",
  ARTIFACTS: "artifacts",
  ARTIFACT_VERSIONS: "artifactVersions",
  PINNED_DOCS: "pinnedDocs",
  PERSONAL_SKILLS: "personalSkills",
  PERSONAL_SKILL_FILES: "personalSkillFiles",
  PERSONAL_MCP_SERVERS: "personalMcpServers",
  /** Fallback binary store used transparently when OPFS is unavailable (private mode / jsdom). */
  FALLBACK_BLOBS: "fallbackBlobs",
} as const;

/** Device-local stores belonging strictly to DeviceLocalStore (never exported). */
export const DEVICE_LOCAL_STORES = {
  META: "meta",
  CREDENTIALS: "credentials",
  ROOM_SEARCH_INDEX: "roomSearchIndex",
} as const;

export const ALL_STORE_NAMES = [
  ...Object.values(DOMAIN_STORES),
  ...Object.values(DEVICE_LOCAL_STORES),
] as const;

export type DomainStoreName = (typeof DOMAIN_STORES)[keyof typeof DOMAIN_STORES];
export type DeviceLocalStoreName = (typeof DEVICE_LOCAL_STORES)[keyof typeof DEVICE_LOCAL_STORES];
export type WorkbenchStoreName = DomainStoreName | DeviceLocalStoreName;

export interface MetaRecord {
  key: string;
  value: unknown;
  updatedAt: string;
}

export interface RoomSearchIndexRecord {
  roomId: string;
  serializedJson: string;
  updatedAt: string;
}

export interface FallbackBlobRecord {
  key: string;
  bytes: Uint8Array;
  updatedAt: string;
}
