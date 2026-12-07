import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  GatewayClient,
  GatewayHttpError,
  TokenExpiredError,
} from "../api/gatewayClient";
import { sha256HexSync } from "../storage/cryptoUtils";
import { BrowserDeviceLocalStore } from "../storage/deviceLocalStore";
import {
  IndexedDBOPFSAdapter,
  SKILL_FILE_LIMITS,
} from "../storage/indexedDbOpfsAdapter";
import { ingestUploadedFile, MEDIA_LIMITS } from "../storage/mediaPipeline";
import {
  idbGet,
  idbPut,
  openWorkbenchDb,
  resetAllDbConnections,
} from "../storage/migrations";
import { RoomSearchManager } from "../storage/roomBm25";
import {
  CURRENT_SCHEMA_VERSION,
  DEVICE_LOCAL_STORES,
  DOMAIN_STORES,
  type MetaRecord,
} from "../storage/schema";
import {
  copyTextToClipboard,
  formatChatAsShareableSummary,
} from "../utils/exportCopy";

// Lightweight in-process BroadcastChannel mock for cross-tab sync testing in jsdom.
class MockBroadcastChannel {
  static channels = new Map<string, Set<MockBroadcastChannel>>();
  readonly name: string;
  onmessage: ((event: MessageEvent) => void) | null = null;
  private closed = false;

  constructor(name: string) {
    this.name = name;
    let set = MockBroadcastChannel.channels.get(name);
    if (!set) {
      set = new Set();
      MockBroadcastChannel.channels.set(name, set);
    }
    set.add(this);
  }

  postMessage(data: unknown): void {
    if (this.closed) {
      return;
    }
    const peers = MockBroadcastChannel.channels.get(this.name);
    if (!peers) {
      return;
    }
    for (const peer of Array.from(peers)) {
      if (peer !== this && !peer.closed && peer.onmessage) {
        peer.onmessage({ data } as MessageEvent);
      }
    }
  }

  close(): void {
    this.closed = true;
    MockBroadcastChannel.channels.get(this.name)?.delete(this);
  }

  static reset(): void {
    MockBroadcastChannel.channels.clear();
  }
}

function uniqueDbName(prefix = "test-workbench"): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

describe("Local-First Storage, DeviceLocalStore & GatewayClient", () => {
  const originalBroadcastChannel = globalThis.BroadcastChannel;
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    MockBroadcastChannel.reset();
    (globalThis as unknown as { BroadcastChannel: unknown }).BroadcastChannel =
      MockBroadcastChannel;
    sessionStorage.clear();
  });

  afterEach(() => {
    resetAllDbConnections();
    MockBroadcastChannel.reset();
    (globalThis as unknown as { BroadcastChannel: unknown }).BroadcastChannel =
      originalBroadcastChannel;
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("computes exact FIPS 180-4 SHA-256 digests in pure-TS fallback", () => {
    const enc = new TextEncoder();
    expect(sha256HexSync(enc.encode(""))).toBe(
      "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    );
    expect(sha256HexSync(enc.encode("abc"))).toBe(
      "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
  });

  it("initializes separated domain/device stores and records schemaVersion", async () => {
    const dbName = uniqueDbName("schema");
    const db = await openWorkbenchDb({ dbName });

    for (const store of Object.values(DOMAIN_STORES)) {
      expect(db.objectStoreNames.contains(store)).toBe(true);
    }
    for (const store of Object.values(DEVICE_LOCAL_STORES)) {
      expect(db.objectStoreNames.contains(store)).toBe(true);
    }

    const versionRecord = await idbGet<MetaRecord>(db, DEVICE_LOCAL_STORES.META, "schemaVersion");
    expect(versionRecord?.value).toBe(CURRENT_SCHEMA_VERSION);
  });

  it("handles IndexedDB onversionchange cleanly without deadlocking onblocked", async () => {
    const dbName = uniqueDbName("versionchange");
    let versionChangeFired = false;
    let blockedFired = false;
    const syncEvents: unknown[] = [];

    const listenerChannel = new MockBroadcastChannel("workbench_sync");
    listenerChannel.onmessage = (e) => syncEvents.push(e.data);

    await openWorkbenchDb({
      dbName,
      targetVersion: 1,
      sourceTabId: "tab-v1",
      onVersionChange: () => {
        versionChangeFired = true;
      },
    });

    // Opening at a higher version triggers onversionchange on the v1 handle, which must close immediately
    const dbV2 = await openWorkbenchDb({
      dbName,
      targetVersion: 2,
      sourceTabId: "tab-v2",
      onBlocked: () => {
        blockedFired = true;
      },
    });

    expect(versionChangeFired).toBe(true);
    expect(blockedFired).toBe(false);
    expect(dbV2.version).toBe(2);
    expect(syncEvents.length).toBeGreaterThanOrEqual(1);
    listenerChannel.close();
  });

  it("migrates cleanly from schema v1 to v2 preserving all v1 data and creating personalSkillFiles store & indexes", async () => {
    const dbName = uniqueDbName("migrate-v1-v2");

    // 1. Open database at legacy schema v1 and seed representative v1 data across domain & device stores
    const dbV1 = await openWorkbenchDb({ dbName, targetVersion: 1 });
    expect(dbV1.version).toBe(1);
    expect(dbV1.objectStoreNames.contains(DOMAIN_STORES.PERSONAL_SKILL_FILES)).toBe(false);

    const now = "2026-01-15T12:00:00.000Z";
    await idbPut(dbV1, DOMAIN_STORES.ROOMS, {
      id: "room-v1",
      name: "Legacy v1 Room",
      description: "Created before v2 upgrade",
      systemInstructions: "Be concise.",
      defaultSearchScope: ["jira"],
      enabledSkillIds: ["skill-v1"],
      enabledMcpIds: [],
      autoRunPython: false,
      createdAt: now,
      updatedAt: now,
    });
    await idbPut(dbV1, DOMAIN_STORES.CHATS, {
      id: "chat-v1",
      roomId: "room-v1",
      title: "v1 Chat",
      attachedArtifactIds: [],
      pendingApproval: null,
      createdAt: now,
      updatedAt: now,
    });
    await idbPut(dbV1, DOMAIN_STORES.MESSAGES, {
      id: "msg-v1",
      chatId: "chat-v1",
      seq: 1,
      role: "user",
      content: "Persisted in schema v1",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
      createdAt: now,
    });
    await idbPut(dbV1, DOMAIN_STORES.PERSONAL_SKILLS, {
      id: "skill-v1",
      slug: "legacy-skill",
      name: "Legacy Skill",
      description: "Migrated from v1",
      bodyMarkdown: "# Legacy instructions",
      updatedAt: now,
    });
    await idbPut(dbV1, DEVICE_LOCAL_STORES.META, {
      key: "client_id",
      value: "11111111-2222-4333-8444-555555555555",
      updatedAt: now,
    });

    // 2. Upgrade to CURRENT_SCHEMA_VERSION (v2)
    expect(CURRENT_SCHEMA_VERSION).toBe(2);
    const dbV2 = await openWorkbenchDb({ dbName });
    expect(dbV2.version).toBe(2);
    expect(dbV2.objectStoreNames.contains(DOMAIN_STORES.PERSONAL_SKILL_FILES)).toBe(true);

    const tx = dbV2.transaction(DOMAIN_STORES.PERSONAL_SKILL_FILES, "readonly");
    const store = tx.objectStore(DOMAIN_STORES.PERSONAL_SKILL_FILES);
    expect(store.keyPath).toBe("id");
    expect(store.indexNames.contains("by_skillId")).toBe(true);
    expect(store.indexNames.contains("by_skill_path")).toBe(true);
    expect(store.index("by_skill_path").unique).toBe(true);

    const versionRecord = await idbGet<MetaRecord>(dbV2, DEVICE_LOCAL_STORES.META, "schemaVersion");
    expect(versionRecord?.value).toBe(2);

    // 3. Verify ALL v1 data survived untouched and new v2 operations work seamlessly
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });

    expect(await deviceStore.getClientId()).toBe("11111111-2222-4333-8444-555555555555");
    expect((await repo.getRoom("room-v1"))?.name).toBe("Legacy v1 Room");
    expect((await repo.listMessages("chat-v1"))[0]?.content).toBe("Persisted in schema v1");
    expect((await repo.listPersonalSkills()).map((s) => s.slug)).toEqual(["legacy-skill"]);

    const savedFile = await repo.savePersonalSkillFile({
      skillId: "skill-v1",
      relativePath: "references/checklist.md",
      data: "- Verify root cause",
    });
    expect(savedFile.skillId).toBe("skill-v1");
    expect(await repo.readPersonalSkillFileText("skill-v1", "references/checklist.md")).toBe(
      "- Verify root cause"
    );

    deviceStore.dispose();
    repo.dispose();
  });

  it("supports OPFS-backed personalSkillFiles CRUD, 1 MB / 5 MB caps, path validation, orphan GC protection, and delete cascade", async () => {
    const dbName = uniqueDbName("skill-files");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });

    const skillA = await repo.savePersonalSkill({
      slug: "incident-helper",
      name: "Incident Helper",
      description: "Bundled runbook + Python analyzer",
      bodyMarkdown: "# Incident Helper\nUse bundled scripts.",
    });
    const skillB = await repo.savePersonalSkill({
      slug: "other-skill",
      name: "Other Skill",
      description: "Surviving skill",
      bodyMarkdown: "# Other",
    });

    // Save references, templates, pure-Python script, and non-Pyodide shell script
    const refFile = await repo.savePersonalSkillFile({
      skillId: skillA.id,
      relativePath: "references/checklist.md",
      data: "# Checklist\n- Check latency",
    });
    const tmplFile = await repo.savePersonalSkillFile({
      skillId: skillA.id,
      relativePath: "templates/postmortem.md",
      data: "## Summary\n{{summary}}",
    });
    const pyScript = await repo.savePersonalSkillFile({
      skillId: skillA.id,
      relativePath: "scripts/summarize_csv.py",
      data: "import pandas as pd\nprint('ok')\n",
    });
    const shScript = await repo.savePersonalSkillFile({
      skillId: skillA.id,
      relativePath: "scripts/restart_pod.sh",
      data: "#!/bin/bash\nkubectl rollout restart deploy/api\n",
    });
    const keepFileB = await repo.savePersonalSkillFile({
      skillId: skillB.id,
      relativePath: "references/keep.md",
      data: "Must survive skillA deletion and GC",
    });

    // Verify metadata, SHA-256, executableInPyodide flag, and zero opfsPath leakage
    expect(refFile.executableInPyodide).toBe(false);
    expect(refFile.mimeType).toBe("text/markdown");
    expect(refFile.sha256).toMatch(/^[0-9a-f]{64}$/);
    expect("opfsPath" in (refFile as unknown as Record<string, unknown>)).toBe(false);
    expect(tmplFile.executableInPyodide).toBe(false);
    expect(pyScript.executableInPyodide).toBe(true);
    expect(pyScript.mimeType).toBe("text/x-python");
    expect(shScript.executableInPyodide).toBe(false);
    expect(keepFileB.sizeBytes).toBeGreaterThan(0);

    const listed = await repo.listPersonalSkillFiles(skillA.id);
    expect(listed.map((f) => f.relativePath)).toEqual([
      "references/checklist.md",
      "scripts/restart_pod.sh",
      "scripts/summarize_csv.py",
      "templates/postmortem.md",
    ]);

    expect(await repo.readPersonalSkillFileText(skillA.id, "scripts/summarize_csv.py")).toContain(
      "import pandas as pd"
    );
    const blob = await repo.readPersonalSkillFileBlob(skillA.id, "references/checklist.md");
    expect(blob).not.toBeNull();
    expect(blob?.type).toBe("text/markdown");
    expect(await repo.readPersonalSkillFileText(skillA.id, "references/missing.md")).toBeNull();

    // Update existing path in-place
    const updatedRef = await repo.savePersonalSkillFile({
      skillId: skillA.id,
      relativePath: "references/checklist.md",
      data: "# Checklist v2\n- Check Qdrant pool",
    });
    expect(updatedRef.id).toBe(refFile.id);
    expect(await repo.readPersonalSkillFileText(skillA.id, "references/checklist.md")).toContain(
      "Checklist v2"
    );

    // Canonical relative-path traversal & invalid prefix rejection
    const invalidPaths = [
      "../escape.py",
      "references/../secret.txt",
      "/etc/passwd",
      "scripts\\evil.py",
      "C:evil.py",
      "D:/evil.py",
      "references/bad\0.md",
      "references/.env",
      "scripts/.hidden.py",
      "SKILL.md",
      "other/file.txt",
      "references/",
      "",
    ];
    for (const badPath of invalidPaths) {
      await expect(
        repo.savePersonalSkillFile({
          skillId: skillA.id,
          relativePath: badPath,
          data: "nope",
        })
      ).rejects.toThrow();
      await expect(repo.readPersonalSkillFileText(skillA.id, badPath)).rejects.toThrow();
    }

    // 1 MB per-file cap enforcement
    await expect(
      repo.savePersonalSkillFile({
        skillId: skillA.id,
        relativePath: "references/too-big.txt",
        data: new Uint8Array(SKILL_FILE_LIMITS.MAX_FILE_BYTES + 1),
      })
    ).rejects.toThrow(/1 MB/i);

    // 5 MB per-skill bundle cap enforcement (5 x 1 MB allowed, 6th file rejected; replacing existing 1 MB allowed)
    const capSkill = await repo.savePersonalSkill({
      slug: "cap-test",
      name: "Cap Test",
      description: "Bundle limit test",
      bodyMarkdown: "# Cap",
    });
    const oneMb = new Uint8Array(SKILL_FILE_LIMITS.MAX_FILE_BYTES);
    oneMb.fill(65);
    for (let i = 1; i <= 5; i += 1) {
      await repo.savePersonalSkillFile({
        skillId: capSkill.id,
        relativePath: `references/part-${i}.bin`,
        data: oneMb,
      });
    }
    // Overwriting an existing 1 MB file still fits within 5 MB
    const replacedMb = new Uint8Array(SKILL_FILE_LIMITS.MAX_FILE_BYTES);
    replacedMb.fill(66);
    await expect(
      repo.savePersonalSkillFile({
        skillId: capSkill.id,
        relativePath: "references/part-5.bin",
        data: replacedMb,
      })
    ).resolves.toMatchObject({ sizeBytes: SKILL_FILE_LIMITS.MAX_FILE_BYTES });

    // Adding even 1 extra byte beyond 5 MB fails
    await expect(
      repo.savePersonalSkillFile({
        skillId: capSkill.id,
        relativePath: "references/overflow.txt",
        data: "x",
      })
    ).rejects.toThrow(/5 MB/i);

    // Orphan GC MUST NEVER sweep live personalSkillFiles blobs
    // First sweep cleans only the overwritten checklist v1 blob + overwritten part-5 (fill 65 still referenced by part-1..4!) -> 1 orphan
    const sweptBeforeDelete = await repo.sweepOrphanBlobs();
    expect(sweptBeforeDelete).toBe(1);
    expect(await repo.readPersonalSkillFileText(skillA.id, "scripts/summarize_csv.py")).toContain(
      "import pandas"
    );
    expect(await repo.readPersonalSkillFileText(skillB.id, "references/keep.md")).toContain(
      "Must survive"
    );

    // Deleting a single file removes its metadata and leaves its blob sweepable
    await repo.deletePersonalSkillFile(skillA.id, "scripts/restart_pod.sh");
    expect(await repo.readPersonalSkillFileText(skillA.id, "scripts/restart_pod.sh")).toBeNull();
    expect(await repo.sweepOrphanBlobs()).toBe(1);

    // Deleting skillA cascades to all its remaining personalSkillFiles and leaves their blobs sweepable
    await repo.deletePersonalSkill(skillA.id);
    expect(await repo.listPersonalSkillFiles(skillA.id)).toHaveLength(0);
    // Remaining 3 distinct blobs from skillA (checklist v2, postmortem template, summarize_csv.py) are swept!
    expect(await repo.sweepOrphanBlobs()).toBe(3);
    // skillB's bundled file survives completely intact!
    expect(await repo.readPersonalSkillFileText(skillB.id, "references/keep.md")).toBe(
      "Must survive skillA deletion and GC"
    );

    deviceStore.dispose();
    repo.dispose();
  });

  it("supports forkChat (cloning settings & turns <= upToSeq with new UUIDs) and truncateChatMessagesAfter (clearing pendingApproval)", async () => {
    const dbName = uniqueDbName("fork-truncate");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });

    const room = await repo.createRoom({ name: "Fork Room" });
    const art = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "metrics.csv",
      mimeType: "text/csv",
      data: "ts,p99\n1,120\n",
      createdBy: "user",
    });

    const chat = await repo.createChat(room.id, "Original Investigation", "qwen-2.5-72b");
    await repo.updateChat(chat.id, {
      attachedArtifactIds: [art.artifact.id],
      pendingApproval: {
        id: "appr-1",
        toolCallId: "tc-pending",
        toolName: "run_python",
        argumentsJson: '{"code":"print(1)"}',
        kind: "python",
        createdAt: new Date().toISOString(),
        tabSessionId: deviceStore.getTabSessionId(),
        status: "pending",
      },
    });

    const m1 = await repo.appendMessage({
      chatId: chat.id,
      role: "user",
      content: "Analyze metrics.csv",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [art.artifact.id],
      producedArtifactIds: [],
    });
    const m2 = await repo.appendMessage({
      chatId: chat.id,
      role: "assistant",
      model: "qwen-2.5-72b",
      content: "P99 latency is 120ms.",
      reasoningContent: "Checking column p99 in metrics.csv...",
      citations: [
        {
          id: "cit-1",
          kind: "artifact",
          provider: "local-artifact",
          externalDocId: art.artifact.id,
          title: "metrics.csv",
          canonicalUrl: "",
          excerptSnapshot: "1,120",
          lineStart: 2,
          lineEnd: 2,
        },
      ],
      toolCalls: [
        {
          id: "tc-1",
          name: "read_artifact",
          argumentsJson: '{"name":"metrics.csv"}',
          status: "completed",
          resultPreview: "ts,p99",
          producedArtifactIds: [art.artifact.id],
        },
      ],
      attachedArtifactIds: [],
      producedArtifactIds: [art.artifact.id],
    });
    const m3 = await repo.appendMessage({
      chatId: chat.id,
      role: "user",
      content: "Follow-up turn 3",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
    });
    await repo.appendMessage({
      chatId: chat.id,
      role: "assistant",
      content: "Follow-up reply 4",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
    });

    // 1. Fork chat up to seq 2
    const forked = await repo.forkChat(chat.id, m2.seq, "Alternative Branch");
    expect(forked.id).not.toBe(chat.id);
    expect(forked.roomId).toBe(room.id);
    expect(forked.title).toBe("Alternative Branch");
    expect(forked.modelId).toBe("qwen-2.5-72b");
    expect(forked.attachedArtifactIds).toEqual([art.artifact.id]);
    expect(forked.pendingApproval).toBeNull();

    const forkedMsgs = await repo.listMessages(forked.id);
    expect(forkedMsgs).toHaveLength(2);
    expect(forkedMsgs[0].id).not.toBe(m1.id);
    expect(forkedMsgs[1].id).not.toBe(m2.id);
    expect(forkedMsgs[0].chatId).toBe(forked.id);
    expect(forkedMsgs[0].seq).toBe(1);
    expect(forkedMsgs[0].attachedArtifactIds).toEqual([art.artifact.id]);
    expect(forkedMsgs[1].seq).toBe(2);
    expect(forkedMsgs[1].reasoningContent).toBe("Checking column p99 in metrics.csv...");
    expect(forkedMsgs[1].citations).toHaveLength(1);
    expect(forkedMsgs[1].citations[0].externalDocId).toBe(art.artifact.id);
    expect(forkedMsgs[1].toolCalls).toHaveLength(1);
    expect(forkedMsgs[1].toolCalls[0].producedArtifactIds).toEqual([art.artifact.id]);
    expect(forkedMsgs[1].producedArtifactIds).toEqual([art.artifact.id]);

    // Original chat remains untouched with all 4 messages
    expect(await repo.listMessages(chat.id)).toHaveLength(4);

    // 2. Truncate original chat after seq 3 (Edit & Regenerate flow)
    const removedCount = await repo.truncateChatMessagesAfter(chat.id, m3.seq);
    expect(removedCount).toBe(1);

    const updatedOriginalChat = await repo.getChat(chat.id);
    expect(updatedOriginalChat?.pendingApproval).toBeNull();

    const remainingMsgs = await repo.listMessages(chat.id);
    expect(remainingMsgs.map((m) => m.seq)).toEqual([1, 2, 3]);

    // Updating turn 3 and appending a regenerated reply assigns seq 4 cleanly
    await repo.updateMessage(m3.id, { content: "Edited follow-up prompt" });
    const regen = await repo.appendMessage({
      chatId: chat.id,
      role: "assistant",
      content: "Regenerated reply",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
    });
    expect(regen.seq).toBe(4);
    expect((await repo.listMessages(chat.id)).map((m) => m.content)).toEqual([
      "Analyze metrics.csv",
      "P99 latency is 120ms.",
      "Edited follow-up prompt",
      "Regenerated reply",
    ]);

    deviceStore.dispose();
    repo.dispose();
  });

  it("preserves client_id and all workspace data across token rotation, cross-tab sync, TTL expiry, and credential clear", async () => {
    const dbName = uniqueDbName("auth-rotation");
    const tab1Store = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(tab1Store, { dbName });

    const initialClientId = await tab1Store.getClientId();
    expect(initialClientId).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
    );

    // Populate domain workspace data
    const room = await repo.createRoom({
      name: "Incident RCA",
      description: "Qdrant timeout investigation",
    });
    const chat = await repo.createChat(room.id, "Initial triage", "llama-3.3-70b");
    await repo.appendMessage({
      chatId: chat.id,
      role: "user",
      content: "Why are search requests timing out?",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
    });
    const saved = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "notes.md",
      mimeType: "text/markdown",
      data: "# Incident Timeline\n10:01 UTC spike",
      createdBy: "user",
    });
    await repo.pinDoc({
      roomId: room.id,
      provider: "tracehound",
      externalDocId: "jira/ENG-9912",
      title: "ENG-9912 Qdrant pool exhaustion",
      sourceType: "jira",
      canonicalUrl: "https://jira.corp.internal/browse/ENG-9912",
      excerptSnapshot: "Pool max_connections hit 100%",
      note: "Primary root cause ticket",
    });

    // 1. Session mode: set token in Tab 1 -> Tab 2 inherits automatically via BroadcastChannel
    await tab1Store.setToken("llm", "sk-session-token-v1", "session");
    expect(await tab1Store.getToken("llm")).toBe("sk-session-token-v1");

    // Simulate opening a brand-new second tab (fresh sessionStorage cleared to prove BroadcastChannel sync)
    sessionStorage.clear();
    const tab2Store = new BrowserDeviceLocalStore({ dbName });
    expect(await tab2Store.getToken("llm")).toBe("sk-session-token-v1");
    expect(await tab2Store.getClientId()).toBe(initialClientId);
    expect(tab2Store.getTabSessionId()).not.toBe(tab1Store.getTabSessionId());

    // 2. Rotate token in Tab 1 -> propagates to Tab 2; client_id and workspace data untouched
    await tab1Store.setToken("llm", "sk-session-token-v2", "session");
    expect(await tab2Store.getToken("llm")).toBe("sk-session-token-v2");
    expect(await tab1Store.getClientId()).toBe(initialClientId);

    const roomsAfterRotation = await repo.listRooms();
    expect(roomsAfterRotation).toHaveLength(1);
    expect(roomsAfterRotation[0].id).toBe(room.id);
    expect(await repo.readArtifactText(saved.artifact.id)).toContain("10:01 UTC spike");
    expect(await repo.listMessages(chat.id)).toHaveLength(1);
    expect(await repo.listPinnedDocs(room.id)).toHaveLength(1);

    // 3. Device persistence mode with expiry TTL
    await tab1Store.setToken("llm", "sk-device-token-7d", "device", 7);
    sessionStorage.clear();
    const restartedStore = new BrowserDeviceLocalStore({ dbName });
    expect(await restartedStore.getToken("llm")).toBe("sk-device-token-7d");

    // Expired device token is auto-purged on read
    await tab1Store.setToken("mcp:jira", "mcp-expired-token", "device", -1);
    expect(await restartedStore.getToken("mcp:jira")).toBeNull();

    // 4. One-click clearAllCredentials wipes memory, sessionStorage, IDB, and broadcasts to other tabs
    await tab1Store.setToken("search", "search-temp", "session");
    await tab1Store.clearAllCredentials();
    expect(await tab1Store.getToken("llm")).toBeNull();
    expect(await tab2Store.getToken("llm")).toBeNull();
    expect(await tab2Store.getToken("search")).toBeNull();
    expect(await restartedStore.getToken("llm")).toBeNull();

    // client_id and workspace records remain intact after clearing all credentials!
    expect(await tab1Store.getClientId()).toBe(initialClientId);
    expect(await repo.listRooms()).toHaveLength(1);
    expect(await repo.readArtifactText(saved.artifact.id)).toContain("Incident Timeline");

    tab1Store.dispose();
    tab2Store.dispose();
    restartedStore.dispose();
    repo.dispose();
  });

  it("handles artifact deduplication, version history, non-destructive revert, and never leaks opfsPath", async () => {
    const dbName = uniqueDbName("artifacts");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });

    const room = await repo.createRoom({ name: "Design Review" });

    // v1
    const v1 = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "architecture.md",
      mimeType: "text/markdown",
      data: "# Architecture v1\nInitial draft.",
      changeSummary: "Initial draft",
      createdBy: "user",
    });
    expect(v1.deduplicated).toBe(false);
    expect(v1.artifact.currentVersion).toBe(1);
    expect(v1.version.version).toBe(1);
    // Ensure opfsPath is NEVER leaked
    expect("opfsPath" in (v1.artifact as unknown as Record<string, unknown>)).toBe(false);
    expect("opfsPath" in (v1.version as unknown as Record<string, unknown>)).toBe(false);

    // Identical save -> deduplicated
    const dup = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "architecture.md",
      mimeType: "text/markdown",
      data: "# Architecture v1\nInitial draft.",
      changeSummary: "No-op save",
      createdBy: "agent",
    });
    expect(dup.deduplicated).toBe(true);
    expect(dup.artifact.id).toBe(v1.artifact.id);
    expect(dup.artifact.currentVersion).toBe(1);
    expect(await repo.listArtifactVersions(v1.artifact.id)).toHaveLength(1);

    // Modified save -> v2
    const v2 = await repo.saveArtifactVersion({
      roomId: room.id,
      artifactId: v1.artifact.id,
      name: "architecture.md",
      mimeType: "text/markdown",
      data: "# Architecture v2\nAdded stateless gateway section.",
      changeSummary: "Added gateway section",
      createdBy: "agent",
    });
    expect(v2.deduplicated).toBe(false);
    expect(v2.artifact.currentVersion).toBe(2);
    expect(await repo.readArtifactText(v1.artifact.id, 1)).toBe("# Architecture v1\nInitial draft.");
    expect(await repo.readArtifactText(v1.artifact.id, 2)).toBe(
      "# Architecture v2\nAdded stateless gateway section."
    );

    // Non-destructive revert to v1 -> creates v3 pointing to v1 content
    const v3 = await repo.revertArtifactVersion(v1.artifact.id, 1, "Rollback to v1");
    expect(v3.artifact.currentVersion).toBe(3);
    expect(v3.version.version).toBe(3);
    expect(v3.version.sha256).toBe(v1.version.sha256);
    expect(await repo.readArtifactText(v1.artifact.id)).toBe("# Architecture v1\nInitial draft.");
    expect(await repo.listArtifactVersions(v1.artifact.id)).toHaveLength(3);

    // Concurrent writes serialize cleanly via Web Lock / FIFO mutex
    await Promise.all([
      repo.saveArtifactVersion({
        roomId: room.id,
        artifactId: v1.artifact.id,
        name: "architecture.md",
        mimeType: "text/markdown",
        data: "Concurrent edit A",
        createdBy: "user",
      }),
      repo.saveArtifactVersion({
        roomId: room.id,
        artifactId: v1.artifact.id,
        name: "architecture.md",
        mimeType: "text/markdown",
        data: "Concurrent edit B",
        createdBy: "agent",
      }),
    ]);
    const finalVersions = await repo.listArtifactVersions(v1.artifact.id);
    expect(finalVersions.map((v) => v.version)).toEqual([1, 2, 3, 4, 5]);

    deviceStore.dispose();
    repo.dispose();
  });

  it("sweeps orphan blobs left by deleted rooms and aborted saves without touching live blobs", async () => {
    const dbName = uniqueDbName("orphan-gc");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });

    const keepRoom = await repo.createRoom({ name: "Keep Room" });
    const dropRoom = await repo.createRoom({ name: "Delete Me Room" });

    const keepArt = await repo.saveArtifactVersion({
      roomId: keepRoom.id,
      name: "keep.txt",
      mimeType: "text/plain",
      data: "important surviving content",
      createdBy: "user",
    });

    const dropArt = await repo.saveArtifactVersion({
      roomId: dropRoom.id,
      name: "drop.txt",
      mimeType: "text/plain",
      data: "disposable room content",
      createdBy: "user",
      thumbnailBlob: new Blob([new Uint8Array([1, 2, 3, 4])], { type: "image/webp" }),
    });
    expect(await repo.readArtifactThumbnail(dropArt.artifact.id)).not.toBeNull();

    // Simulate an aborted save leaving an unreferenced blob behind in fallbackBlobs
    const db = await openWorkbenchDb({ dbName });
    await idbPut(db, DOMAIN_STORES.FALLBACK_BLOBS, {
      key: "blobs/deadbeef-aborted-upload",
      bytes: new Uint8Array([9, 8, 7, 6]),
      updatedAt: new Date().toISOString(),
    });

    // Delete dropRoom -> leaves its artifact blob + thumbnail unreferenced
    await repo.deleteRoom(dropRoom.id);
    expect(await repo.getRoom(dropRoom.id)).toBeNull();
    expect(await repo.readArtifactBlob(dropArt.artifact.id)).toBeNull();

    const sweptCount = await repo.sweepOrphanBlobs();
    // Should remove: aborted blob + dropArt binary blob + dropArt thumbnail = 3
    expect(sweptCount).toBe(3);

    // Second sweep finds 0 orphans
    expect(await repo.sweepOrphanBlobs()).toBe(0);

    // Surviving artifact is still readable!
    expect(await repo.readArtifactText(keepArt.artifact.id)).toBe("important surviving content");

    deviceStore.dispose();
    repo.dispose();
  });

  it("reports storage health, 70% quota warning, private mode heuristic, and persist() request", async () => {
    const dbName = uniqueDbName("health");
    const persistMock = vi.fn().mockResolvedValue(true);
    const persistedMock = vi.fn().mockResolvedValue(true);
    const estimateMock = vi.fn().mockResolvedValue({
      usage: 80 * 1024 * 1024,
      quota: 100 * 1024 * 1024,
    });

    Object.defineProperty(navigator, "storage", {
      configurable: true,
      value: {
        persist: persistMock,
        persisted: persistedMock,
        estimate: estimateMock,
      },
    });

    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });

    await repo.createRoom({ name: "First Room" });
    expect(persistMock).toHaveBeenCalledTimes(1);

    const health = await repo.getStorageHealth();
    expect(health.persisted).toBe(true);
    expect(health.percentUsed).toBe(80);
    expect(health.warningAt70Pct).toBe(true);
    // Quota < 150 MiB triggers likely private mode heuristic
    expect(health.isLikelyPrivateMode).toBe(true);
    expect(health.storageBackend).toBe("idb-fallback");

    deviceStore.dispose();
    repo.dispose();
  });

  it("enforces media ingestion limits, strips HTML tags for BM25, and extracts PNG dimensions", async () => {
    const dbName = uniqueDbName("media");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });
    const searchManager = new RoomSearchManager(repo, deviceStore);
    const room = await repo.createRoom({ name: "Media Room" });

    // Oversized text file (> 10 MB) rejected
    const oversizedText = new File(["x"], "huge.log", { type: "text/plain" });
    Object.defineProperty(oversizedText, "size", { value: MEDIA_LIMITS.TEXT_MAX_BYTES + 1 });
    await expect(
      ingestUploadedFile(repo, searchManager, { roomId: room.id, file: oversizedText })
    ).rejects.toThrow(/10 MB/i);

    // Oversized PDF (> 50 MB) rejected
    const oversizedPdf = new File(["%PDF"], "huge.pdf", { type: "application/pdf" });
    Object.defineProperty(oversizedPdf, "size", { value: MEDIA_LIMITS.PDF_MAX_BYTES + 1 });
    await expect(
      ingestUploadedFile(repo, searchManager, { roomId: room.id, file: oversizedPdf })
    ).rejects.toThrow(/50 MB/i);

    // HTML file saves raw markup while indexing stripped text (no <script> content)
    const htmlFile = new File(
      [
        "<html><head><script>var secretFn = 1;</script></head><body><h1>Latency Report</h1><p>Qdrant P99 improved.</p></body></html>",
      ],
      "report.html",
      { type: "text/html" }
    );
    const htmlArtifact = await ingestUploadedFile(repo, searchManager, {
      roomId: room.id,
      file: htmlFile,
    });
    expect(htmlArtifact.kind).toBe("html");
    expect(await repo.readArtifactText(htmlArtifact.id)).toContain("<script>");
    const hits = await searchManager.searchRoom(room.id, "Qdrant P99");
    expect(hits).toHaveLength(1);
    expect(hits[0].artifactId).toBe(htmlArtifact.id);
    expect(await searchManager.searchRoom(room.id, "secretFn")).toHaveLength(0);

    // Minimal valid PNG header (640x480)
    const pngHeader = new Uint8Array(24);
    pngHeader.set([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a], 0);
    const view = new DataView(pngHeader.buffer);
    view.setUint32(16, 640, false);
    view.setUint32(20, 480, false);
    const pngFile = new File([pngHeader], "chart.png", { type: "image/png" });
    const imgArtifact = await ingestUploadedFile(repo, searchManager, {
      roomId: room.id,
      file: pngFile,
    });
    expect(imgArtifact.kind).toBe("image");
    expect(imgArtifact.width).toBe(640);
    expect(imgArtifact.height).toBe(480);

    // AbortSignal cancels file ingestion cleanly
    const abortController = new AbortController();
    abortController.abort();
    await expect(
      ingestUploadedFile(repo, searchManager, {
        roomId: room.id,
        file: new File(["hello"], "cancelled.txt", { type: "text/plain" }),
        signal: abortController.signal,
      })
    ).rejects.toMatchObject({ name: "AbortError" });

    deviceStore.dispose();
    repo.dispose();
  });

  it("GatewayClient attaches headers, throws TokenExpiredError on LLM 401/403, and parses LLM & search SSE streams", async () => {
    const dbName = uniqueDbName("gateway-client");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const client = new GatewayClient(deviceStore);

    await deviceStore.setToken("llm", "sk-personal-llm", "session");
    await deviceStore.setToken("search", "srch-optional", "session");
    await deviceStore.setToken("mcp:jira-srv", "mcp-secret-jira", "session");
    const clientId = await deviceStore.getClientId();

    const capturedRequests: Array<{ url: string; headers: Record<string, string> }> = [];

    const sseEncoder = new TextEncoder();
    const makeStreamResponse = (chunks: string[], contentType = "text/event-stream") => {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          for (const chunk of chunks) {
            controller.enqueue(sseEncoder.encode(chunk));
          }
          controller.close();
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { "Content-Type": contentType },
      });
    };

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const headers = (init?.headers ?? {}) as Record<string, string>;
      capturedRequests.push({ url, headers });

      if (url === "/gw/llm/v1/models") {
        if (headers["Authorization"] === "Bearer expired-token") {
          return new Response(JSON.stringify({ detail: "Token revoked" }), {
            status: 401,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(JSON.stringify({ data: [{ id: "qwen-2.5-72b" }] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }

      if (url === "/gw/llm/v1/chat/completions") {
        // Split SSE frame mid-JSON across two stream chunks
        return makeStreamResponse([
          'data: {"choices":[{"delta":{"content":"Hel',
          'lo "}}]}\n\ndata: {"choices":[{"delta":{"content":"world"}}]}\n\ndata: [DONE]\n\n',
        ]);
      }

      if (url === "/gw/search/answer") {
        return makeStreamResponse([
          'event: citations\ndata: {"citations":[{"index":1,"provider":"tracehound","external_doc_id":"doc-1","title":"Runbook","canonical_url":"https://wiki.corp/runbook","source_type":"confluence","chunk_index":0}]}\n\n',
          'event: delta\ndata: {"delta":"Restart "}\n\n',
          'event: delta\ndata: {"delta":"the pool."}\n\n',
          'event: done\ndata: {"provider":"tracehound","took_ms":42}\n\n',
        ]);
      }

      if (url === "/gw/mcp/proxy") {
        return new Response(JSON.stringify({ jsonrpc: "2.0", result: {} }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }

      return new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
    }) as unknown as typeof fetch;

    // 1. Models + headers check
    const models = await client.listLlmModels();
    expect(models).toEqual([{ id: "qwen-2.5-72b" }]);
    expect(capturedRequests[0].headers["X-Workbench-Client-Id"]).toBe(clientId);
    expect(capturedRequests[0].headers["Authorization"]).toBe("Bearer sk-personal-llm");

    // 2. TokenExpiredError on 401 and 403 from /gw/llm/*
    await expect(client.listLlmModels("expired-token")).rejects.toBeInstanceOf(TokenExpiredError);

    // Also verify 403 on chat completions throws TokenExpiredError
    const origMock = globalThis.fetch;
    globalThis.fetch = vi.fn(async () => {
      return new Response(JSON.stringify({ detail: "Forbidden token" }), {
        status: 403,
        headers: { "Content-Type": "application/json" },
      });
    }) as unknown as typeof fetch;
    await expect(
      client.streamChatCompletion({ model: "qwen-2.5-72b", messages: [] }, () => {})
    ).rejects.toBeInstanceOf(TokenExpiredError);
    globalThis.fetch = origMock;

    // 3. Document path encoding & traversal guard
    await expect(client.getDocumentContext("../admin/secrets")).rejects.toBeInstanceOf(
      GatewayHttpError
    );

    // 4. LLM SSE streaming across split chunk boundary
    const llmChunks: Array<Record<string, unknown>> = [];
    await client.streamChatCompletion({ model: "qwen-2.5-72b", messages: [] }, (chunk) => {
      llmChunks.push(chunk);
    });
    expect(llmChunks).toHaveLength(2);

    // 4. Search Answer SSE streaming + X-Search-Authorization
    const deltas: string[] = [];
    let receivedCitations = 0;
    const answerResp = await client.streamSearchAnswer(
      { query: "how to restart pool" },
      {
        onDelta: (d) => deltas.push(d),
        onCitations: (c) => {
          receivedCitations = c.length;
        },
      }
    );
    expect(deltas.join("")).toBe("Restart the pool.");
    expect(answerResp.answer).toBe("Restart the pool.");
    expect(receivedCitations).toBe(1);
    expect(answerResp.took_ms).toBe(42);
    const searchReq = capturedRequests.find((r) => r.url === "/gw/search/answer");
    expect(searchReq?.headers["X-Search-Authorization"]).toBe("Bearer srch-optional");

    // 5. Custom MCP request attaches X-MCP-Target-Url & X-MCP-Authorization
    await client.mcpRequest(
      { kind: "custom", serverId: "jira-srv", url: "https://mcp.corp.internal/jira" },
      { method: "POST", body: "{}" }
    );
    const mcpReq = capturedRequests.find((r) => r.url === "/gw/mcp/proxy");
    expect(mcpReq?.headers["X-MCP-Target-Url"]).toBe("https://mcp.corp.internal/jira");
    expect(mcpReq?.headers["X-MCP-Authorization"]).toBe("Bearer mcp-secret-jira");

    // 6. GatewayHttpError on 404
    await expect(client.getCatalog()).rejects.toBeInstanceOf(GatewayHttpError);

    deviceStore.dispose();
  });

  it("GatewayClient fetches catalog skill files safely and parses 429 Retry-After & 400 context-length errors", async () => {
    const dbName = uniqueDbName("gateway-v2");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const client = new GatewayClient(deviceStore);
    await deviceStore.setToken("llm", "sk-test-token", "session");
    const clientId = await deviceStore.getClientId();

    const captured: Array<{ url: string; headers: Record<string, string> }> = [];
    const futureDate = new Date(Date.now() + 60_000).toUTCString();
    let llmCallCount = 0;

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const headers = (init?.headers ?? {}) as Record<string, string>;
      captured.push({ url, headers });

      if (url === "/gw/catalog/skills/sre-postmortem/SKILL.md") {
        return new Response("# SRE Postmortem\nRun checklist.", {
          status: 200,
          headers: { "Content-Type": "text/markdown; charset=utf-8" },
        });
      }

      if (url === "/gw/catalog/skills/sre-postmortem/references/sev1%20checklist.md") {
        return new Response("- Capture metrics\n", {
          status: 200,
          headers: { "Content-Type": "text/markdown" },
        });
      }

      if (url === "/gw/llm/v1/chat/completions") {
        llmCallCount += 1;
        if (llmCallCount === 1) {
          return new Response(
            JSON.stringify({ error: { message: "Rate limit exceeded", code: "rate_limit" } }),
            {
              status: 429,
              headers: {
                "Content-Type": "application/json",
                "Retry-After": "42",
              },
            }
          );
        }
        if (llmCallCount === 2) {
          return new Response(JSON.stringify({ detail: "Too many requests" }), {
            status: 429,
            headers: {
              "Content-Type": "application/json",
              "Retry-After": futureDate,
            },
          });
        }
        if (llmCallCount === 3) {
          return new Response(
            JSON.stringify({
              error: {
                message:
                  "This model's maximum context length is 32768 tokens. However, your messages resulted in 41000 tokens.",
                code: "context_length_exceeded",
              },
            }),
            {
              status: 400,
              headers: { "Content-Type": "application/json" },
            }
          );
        }
        if (llmCallCount === 4) {
          return new Response(
            JSON.stringify({ detail: "prompt is too long: 70000 > 65536" }),
            {
              status: 400,
              headers: { "Content-Type": "application/json" },
            }
          );
        }
        return new Response(
          JSON.stringify({ error: { message: "Invalid temperature parameter: must be <= 2.0" } }),
          {
            status: 400,
            headers: { "Content-Type": "application/json" },
          }
        );
      }

      return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
    }) as unknown as typeof fetch;

    // 1. Lazy catalog skill file fetch (SKILL.md + nested encoded relative path)
    const skillMd = await client.getCatalogSkillFile("sre-postmortem", "SKILL.md");
    expect(skillMd.text).toContain("# SRE Postmortem");
    expect(skillMd.contentType).toContain("text/markdown");
    expect(skillMd.bytes.byteLength).toBeGreaterThan(0);
    expect(captured[0].headers["X-Workbench-Client-Id"]).toBe(clientId);

    const refDoc = await client.getCatalogSkillFile(
      "sre-postmortem",
      "references/sev1 checklist.md"
    );
    expect(refDoc.text).toBe("- Capture metrics\n");

    // Traversal / invalid skill path rejected before calling fetch
    await expect(
      client.getCatalogSkillFile("sre-postmortem", "../secret.txt")
    ).rejects.toBeInstanceOf(GatewayHttpError);
    await expect(
      client.getCatalogSkillFile("sre-postmortem", "scripts/.env")
    ).rejects.toBeInstanceOf(GatewayHttpError);
    await expect(
      client.getCatalogSkillFile("../bad-slug", "SKILL.md")
    ).rejects.toBeInstanceOf(GatewayHttpError);

    // 2. HTTP 429 numeric Retry-After
    let err429Num: unknown;
    try {
      await client.streamChatCompletion({ model: "qwen", messages: [] }, () => {});
    } catch (e) {
      err429Num = e;
    }
    expect(err429Num).toBeInstanceOf(GatewayHttpError);
    expect((err429Num as GatewayHttpError).status).toBe(429);
    expect((err429Num as GatewayHttpError).retryAfterSeconds).toBe(42);
    expect((err429Num as GatewayHttpError).isContextLengthError).toBeUndefined();

    // 3. HTTP 429 HTTP-date Retry-After
    let err429Date: unknown;
    try {
      await client.streamChatCompletion({ model: "qwen", messages: [] }, () => {});
    } catch (e) {
      err429Date = e;
    }
    expect(err429Date).toBeInstanceOf(GatewayHttpError);
    expect((err429Date as GatewayHttpError).status).toBe(429);
    expect((err429Date as GatewayHttpError).retryAfterSeconds).toBeGreaterThanOrEqual(55);
    expect((err429Date as GatewayHttpError).retryAfterSeconds).toBeLessThanOrEqual(65);

    // 4. HTTP 400 OpenAI/vLLM context_length_exceeded
    let errCtx1: unknown;
    try {
      await client.streamChatCompletion({ model: "qwen", messages: [] }, () => {});
    } catch (e) {
      errCtx1 = e;
    }
    expect(errCtx1).toBeInstanceOf(GatewayHttpError);
    expect((errCtx1 as GatewayHttpError).status).toBe(400);
    expect((errCtx1 as GatewayHttpError).isContextLengthError).toBe(true);

    // 5. HTTP 400 "prompt is too long"
    let errCtx2: unknown;
    try {
      await client.streamChatCompletion({ model: "qwen", messages: [] }, () => {});
    } catch (e) {
      errCtx2 = e;
    }
    expect(errCtx2).toBeInstanceOf(GatewayHttpError);
    expect((errCtx2 as GatewayHttpError).status).toBe(400);
    expect((errCtx2 as GatewayHttpError).isContextLengthError).toBe(true);

    // 6. Regular HTTP 400 must NOT set isContextLengthError
    let err400Generic: unknown;
    try {
      await client.streamChatCompletion({ model: "qwen", messages: [] }, () => {});
    } catch (e) {
      err400Generic = e;
    }
    expect(err400Generic).toBeInstanceOf(GatewayHttpError);
    expect((err400Generic as GatewayHttpError).status).toBe(400);
    expect((err400Generic as GatewayHttpError).isContextLengthError).toBeUndefined();

    deviceStore.dispose();
  });

  it("formats shareable Markdown chat summaries cleanly and copies to clipboard", async () => {
    const summary = formatChatAsShareableSummary(
      {
        id: "r1",
        name: "Incident 402",
        description: "Timeout RCA",
        systemInstructions: "",
        defaultSearchScope: [],
        enabledSkillIds: [],
        enabledMcpIds: [],
        autoRunPython: false,
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-01-01T00:00:00Z",
      },
      {
        id: "c1",
        roomId: "r1",
        title: "Pool Tuning",
        modelId: "llama-3.3-70b",
        attachedArtifactIds: [],
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-01-01T00:00:00Z",
      },
      [
        {
          id: "m1",
          chatId: "c1",
          seq: 1,
          role: "user",
          content: "Summarize root cause.",
          citations: [],
          toolCalls: [],
          attachedArtifactIds: [],
          producedArtifactIds: [],
          createdAt: "2026-01-01T00:00:01Z",
        },
        {
          id: "m2",
          chatId: "c1",
          seq: 2,
          role: "assistant",
          model: "llama-3.3-70b",
          content: "Connection pool was exhausted.",
          citations: [
            {
              id: "cit1",
              kind: "enterprise",
              provider: "tracehound",
              externalDocId: "KB-4021",
              title: "Pool Runbook",
              canonicalUrl: "https://wiki.corp.internal/KB-4021",
              excerptSnapshot: "Increase pool size to 200",
              sourceType: "confluence",
            },
            {
              id: "cit2",
              kind: "enterprise",
              provider: "tracehound",
              externalDocId: "bad",
              title: "XSS Attempt",
              canonicalUrl: "javascript:alert(1)",
              excerptSnapshot: "should not link",
            },
            {
              id: "cit3",
              kind: "artifact",
              provider: "local-artifact",
              externalDocId: "a1",
              title: "app.log",
              canonicalUrl: "",
              excerptSnapshot: "timeout after 15s",
              lineStart: 120,
              lineEnd: 165,
            },
          ],
          toolCalls: [],
          attachedArtifactIds: [],
          producedArtifactIds: [],
          createdAt: "2026-01-01T00:00:02Z",
        },
      ],
      [
        {
          id: "p1",
          roomId: "r1",
          provider: "tracehound",
          externalDocId: "ENG-9912",
          title: "ENG-9912 Postmortem",
          sourceType: "jira",
          canonicalUrl: "https://jira.corp.internal/browse/ENG-9912",
          excerptSnapshot: "Resolved by raising limit",
          note: "Key ticket",
          pinnedAt: "2026-01-01T00:00:03Z",
        },
      ]
    );

    expect(summary).toContain("# Incident 402 — Pool Tuning");
    expect(summary).toContain("[Pool Runbook](https://wiki.corp.internal/KB-4021)");
    expect(summary).not.toContain("javascript:alert(1)");
    expect(summary).toContain("`app.log L120-L165`");
    expect(summary).toContain("## Pinned Documents");
    expect(summary).toContain("[ENG-9912 Postmortem](https://jira.corp.internal/browse/ENG-9912)");

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    expect(await copyTextToClipboard("copied text")).toBe(true);
    expect(writeText).toHaveBeenCalledWith("copied text");
  });
});
