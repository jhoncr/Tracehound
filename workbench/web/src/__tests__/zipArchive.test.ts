import "fake-indexeddb/auto";
import { unzipSync, zipSync } from "fflate";
import { afterEach, describe, expect, it } from "vitest";
import { toUint8Array } from "../storage/cryptoUtils";
import { BrowserDeviceLocalStore } from "../storage/deviceLocalStore";
import { IndexedDBOPFSAdapter } from "../storage/indexedDbOpfsAdapter";
import { resetAllDbConnections } from "../storage/migrations";
import { RoomSearchManager } from "../storage/roomBm25";
import {
  exportRoomZip,
  exportWorkspaceZip,
  importZipArchive,
  inspectZipArchive,
  ZIP_IMPORT_LIMITS,
  ZipSecurityError,
} from "../storage/zipArchive";

const encoder = new TextEncoder();
const decoder = new TextDecoder();

function uniqueDbName(prefix = "test-zip"): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

describe("Unified .zip Export, Import & Security Hardening", () => {
  afterEach(() => {
    resetAllDbConnections();
  });

  it("round-trips a single room losslessly, preserves multi-version artifacts, excludes all credentials, and respects skill/MCP toggles", async () => {
    const srcDb = uniqueDbName("zip-room-src");
    const srcDevice = new BrowserDeviceLocalStore({ dbName: srcDb });
    const srcRepo = new IndexedDBOPFSAdapter(srcDevice, { dbName: srcDb });

    // Store sensitive credentials in DeviceLocalStore — must NEVER appear anywhere in exported zip!
    const secretLlm = "sk-SUPER-SECRET-LLM-TOKEN-99999";
    const secretSearch = "srch-SECRET-SEARCH-TOKEN-88888";
    const secretMcp = "mcp-SECRET-JIRA-TOKEN-77777";
    await srcDevice.setToken("llm", secretLlm, "device", 7);
    await srcDevice.setToken("search", secretSearch, "session");

    const skill = await srcRepo.savePersonalSkill({
      slug: "sre-postmortem",
      name: "SRE Postmortem",
      description: "Structured root-cause postmortem format",
      bodyMarkdown: "# SRE Postmortem\nAlways include timeline and action items.",
    });
    const mcp = await srcRepo.savePersonalMcpServer({
      name: "Internal Jira MCP",
      url: "https://jira-mcp.corp.internal/mcp",
      authMode: "user_bearer",
    });
    await srcDevice.setToken(`mcp:${mcp.id}`, secretMcp, "device", 7);

    const room = await srcRepo.createRoom({
      name: "Incident Qdrant Timeout",
      description: "Production latency spike RCA",
      systemInstructions: "Cite logs with exact line numbers.",
      defaultSearchScope: ["jira", "confluence"],
      enabledSkillIds: [skill.id, "org-default-skill"],
      enabledMcpIds: [mcp.id, "org-catalog-mcp"],
      autoRunPython: true,
    });

    // Multi-version artifact (v1 -> v2)
    const artV1 = await srcRepo.saveArtifactVersion({
      roomId: room.id,
      name: "timeline.html",
      mimeType: "text/html",
      data: "<h1>Timeline v1</h1><p>Initial detection</p>",
      changeSummary: "Initial timeline",
      createdBy: "user",
    });
    await srcRepo.saveArtifactVersion({
      roomId: room.id,
      artifactId: artV1.artifact.id,
      name: "timeline.html",
      mimeType: "text/html",
      data: "<h1>Timeline v2</h1><p>Root cause ENG-9912 confirmed</p>",
      changeSummary: "Added root cause",
      createdBy: "agent",
    });

    await srcRepo.pinDoc({
      roomId: room.id,
      provider: "tracehound",
      externalDocId: "jira/ENG-9912",
      title: "ENG-9912 Pool Exhaustion",
      sourceType: "jira",
      canonicalUrl: "https://jira.corp.internal/browse/ENG-9912",
      excerptSnapshot: "Connection pool hit limit",
      note: "Pinned during triage",
    });

    const chat = await srcRepo.createChat(room.id, "Timeout RCA", "llama-3.3-70b");
    await srcRepo.updateChat(chat.id, { attachedArtifactIds: [artV1.artifact.id] });
    await srcRepo.appendMessage({
      chatId: chat.id,
      role: "user",
      content: "Inspect timeline.html for ENG-9912.",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [artV1.artifact.id],
      producedArtifactIds: [],
    });
    await srcRepo.appendMessage({
      chatId: chat.id,
      role: "assistant",
      model: "llama-3.3-70b",
      content: "Confirmed ENG-9912 in timeline.html.",
      citations: [
        {
          id: "c-local",
          kind: "artifact",
          provider: "local-artifact",
          externalDocId: artV1.artifact.id,
          title: "timeline.html",
          canonicalUrl: "",
          excerptSnapshot: "Root cause ENG-9912 confirmed",
          lineStart: 1,
          lineEnd: 1,
        },
      ],
      toolCalls: [
        {
          id: "tc-1",
          name: "search_room_artifacts",
          argumentsJson: '{"query":"ENG-9912"}',
          status: "completed",
          resultPreview: "1 hit",
          producedArtifactIds: [artV1.artifact.id],
        },
      ],
      attachedArtifactIds: [],
      producedArtifactIds: [artV1.artifact.id],
    });

    // Export room zip
    const zipBlob = await exportRoomZip(srcRepo, room.id);
    const zipBytes = await toUint8Array(zipBlob);
    const rawEntries = unzipSync(zipBytes);
    const entryNames = Object.keys(rawEntries);

    // Verify human-readable + lossless TRD §5.3 layout
    expect(entryNames).toContain("manifest/state.json");
    expect(entryNames).toContain("README.md");
    expect(entryNames).toContain("pins.json");
    expect(entryNames).toContain("artifacts/timeline.html");
    expect(entryNames).toContain("skills/sre-postmortem.SKILL.md");
    expect(entryNames.some((n) => /^chats\/01-.*\.md$/.test(n))).toBe(true);

    // Verify ZERO credentials leaked into any file in the archive!
    for (const [, content] of Object.entries(rawEntries)) {
      const asText = decoder.decode(content);
      expect(asText).not.toContain(secretLlm);
      expect(asText).not.toContain(secretSearch);
      expect(asText).not.toContain(secretMcp);
    }

    // Inspect preview
    const preview = await inspectZipArchive(zipBlob);
    expect(preview.scope).toBe("room");
    expect(preview.schemaVersion).toBe(1);
    expect(preview.roomCount).toBe(1);
    expect(preview.roomNames).toEqual(["Incident Qdrant Timeout"]);
    expect(preview.chatCount).toBe(1);
    expect(preview.artifactCount).toBe(1);
    expect(preview.pinnedDocCount).toBe(1);
    expect(preview.skills).toHaveLength(1);
    expect(preview.customMcpServers).toHaveLength(1);

    // Import into clean destination workspace WITH skills & MCPs disabled
    const dstDb1 = uniqueDbName("zip-room-dst-disabled");
    const dstDevice1 = new BrowserDeviceLocalStore({ dbName: dstDb1 });
    const dstRepo1 = new IndexedDBOPFSAdapter(dstDevice1, { dbName: dstDb1 });
    const dstSearch1 = new RoomSearchManager(dstRepo1, dstDevice1);

    const resDisabled = await importZipArchive(dstRepo1, dstSearch1, zipBlob, {
      enableImportedSkills: false,
      enableImportedMcpServers: false,
    });
    expect(resDisabled.importedRoomIds).toHaveLength(1);
    expect(resDisabled.importedSkillCount).toBe(0);
    expect(resDisabled.importedMcpCount).toBe(0);
    expect(await dstRepo1.listPersonalSkills()).toHaveLength(0);
    expect(await dstRepo1.listPersonalMcpServers()).toHaveLength(0);

    const importedRoom1 = await dstRepo1.getRoom(resDisabled.importedRoomIds[0]);
    expect(importedRoom1?.enabledSkillIds).toEqual(["org-default-skill"]);
    expect(importedRoom1?.enabledMcpIds).toEqual(["org-catalog-mcp"]);

    // Import into clean destination workspace WITH skills & MCPs enabled
    const dstDb2 = uniqueDbName("zip-room-dst-enabled");
    const dstDevice2 = new BrowserDeviceLocalStore({ dbName: dstDb2 });
    const dstRepo2 = new IndexedDBOPFSAdapter(dstDevice2, { dbName: dstDb2 });
    const dstSearch2 = new RoomSearchManager(dstRepo2, dstDevice2);

    const resEnabled = await importZipArchive(dstRepo2, dstSearch2, zipBlob, {
      enableImportedSkills: true,
      enableImportedMcpServers: true,
    });
    expect(resEnabled.importedRoomIds).toHaveLength(1);
    expect(resEnabled.importedSkillCount).toBe(1);
    expect(resEnabled.importedMcpCount).toBe(1);

    const newRoomId = resEnabled.importedRoomIds[0];
    const importedArtifacts = await dstRepo2.listArtifacts(newRoomId);
    expect(importedArtifacts).toHaveLength(1);
    expect(importedArtifacts[0].currentVersion).toBe(2);
    expect(await dstRepo2.readArtifactText(importedArtifacts[0].id, 1)).toContain("Timeline v1");
    expect(await dstRepo2.readArtifactText(importedArtifacts[0].id, 2)).toContain("ENG-9912");

    // Verify artifact IDs were remapped cleanly in chat & citations
    const importedChats = await dstRepo2.listChats(newRoomId);
    expect(importedChats).toHaveLength(1);
    expect(importedChats[0].attachedArtifactIds).toEqual([importedArtifacts[0].id]);
    const importedMsgs = await dstRepo2.listMessages(importedChats[0].id);
    expect(importedMsgs).toHaveLength(2);
    expect(importedMsgs[1].citations[0].externalDocId).toBe(importedArtifacts[0].id);

    // Verify imported room is immediately searchable via BM25
    const searchHits = await dstSearch2.searchRoom(newRoomId, "ENG-9912");
    expect(searchHits).toHaveLength(1);
    expect(searchHits[0].artifactId).toBe(importedArtifacts[0].id);

    srcDevice.dispose();
    srcRepo.dispose();
    dstDevice1.dispose();
    dstRepo1.dispose();
    dstDevice2.dispose();
    dstRepo2.dispose();
  });

  it("round-trips a full multi-room workspace backup cleanly", async () => {
    const srcDb = uniqueDbName("zip-ws-src");
    const srcDevice = new BrowserDeviceLocalStore({ dbName: srcDb });
    const srcRepo = new IndexedDBOPFSAdapter(srcDevice, { dbName: srcDb });

    const r1 = await srcRepo.createRoom({ name: "Alpha Room" });
    const r2 = await srcRepo.createRoom({ name: "Beta Room" });
    await srcRepo.saveArtifactVersion({
      roomId: r1.id,
      name: "alpha.txt",
      mimeType: "text/plain",
      data: "Alpha payload",
      createdBy: "user",
    });
    await srcRepo.saveArtifactVersion({
      roomId: r2.id,
      name: "beta.txt",
      mimeType: "text/plain",
      data: "Beta payload",
      createdBy: "user",
    });

    const wsZip = await exportWorkspaceZip(srcRepo);
    const entries = Object.keys(unzipSync(await toUint8Array(wsZip)));
    expect(entries).toContain("manifest/state.json");
    expect(entries).toContain("README.md");
    expect(entries).toContain("rooms/alpha-room/artifacts/alpha.txt");
    expect(entries).toContain("rooms/beta-room/artifacts/beta.txt");

    const preview = await inspectZipArchive(wsZip);
    expect(preview.scope).toBe("workspace");
    expect(preview.roomCount).toBe(2);
    expect(preview.artifactCount).toBe(2);

    const dstDb = uniqueDbName("zip-ws-dst");
    const dstDevice = new BrowserDeviceLocalStore({ dbName: dstDb });
    const dstRepo = new IndexedDBOPFSAdapter(dstDevice, { dbName: dstDb });
    const dstSearch = new RoomSearchManager(dstRepo, dstDevice);

    const imported = await importZipArchive(dstRepo, dstSearch, wsZip, {
      enableImportedSkills: true,
      enableImportedMcpServers: true,
    });
    expect(imported.importedRoomIds).toHaveLength(2);
    const dstRooms = await dstRepo.listRooms();
    expect(dstRooms.map((r) => r.name).sort()).toEqual(["Alpha Room", "Beta Room"]);

    srcDevice.dispose();
    srcRepo.dispose();
    dstDevice.dispose();
    dstRepo.dispose();
  });

  it("recursively strips smuggled credential fields from untrusted manifests on inspect/import", async () => {
    const tamperedManifest = {
      schemaVersion: 1,
      scope: "room",
      exportedAt: new Date().toISOString(),
      token: "leaked-top-level",
      credentials: { llm: "sk-evil" },
      rooms: [
        {
          id: "r-old",
          name: "Tampered Room",
          description: "Has extra credential fields",
          systemInstructions: "",
          defaultSearchScope: [],
          enabledSkillIds: [],
          enabledMcpIds: [],
          autoRunPython: false,
          apiKey: "sk-nested-key",
          createdAt: "2026-01-01T00:00:00Z",
          updatedAt: "2026-01-01T00:00:00Z",
        },
      ],
      chats: [],
      messages: [],
      artifacts: [],
      artifactVersions: [],
      pinnedDocs: [],
      personalSkills: [],
      personalMcpServers: [
        {
          id: "m-old",
          name: "Custom MCP",
          url: "https://mcp.corp.internal",
          authMode: "user_bearer",
          authorization: "Bearer smuggled",
          "X-MCP-Authorization": "Bearer smuggled-2",
          updatedAt: "2026-01-01T00:00:00Z",
        },
      ],
      artifactVersionPaths: {},
    };

    const zipBytes = zipSync({
      "manifest/state.json": encoder.encode(JSON.stringify(tamperedManifest)),
    });

    const preview = await inspectZipArchive(zipBytes);
    expect(preview.warnings.some((w) => /stripped.*credential/i.test(w))).toBe(true);

    const dstDb = uniqueDbName("zip-cred-strip");
    const dstDevice = new BrowserDeviceLocalStore({ dbName: dstDb });
    const dstRepo = new IndexedDBOPFSAdapter(dstDevice, { dbName: dstDb });
    const dstSearch = new RoomSearchManager(dstRepo, dstDevice);

    await importZipArchive(dstRepo, dstSearch, zipBytes, {
      enableImportedSkills: false,
      enableImportedMcpServers: true,
    });
    const servers = await dstRepo.listPersonalMcpServers();
    expect(servers).toHaveLength(1);
    expect(servers[0].authMode).toBe("user_bearer");
    expect("authorization" in (servers[0] as unknown as Record<string, unknown>)).toBe(false);
    expect("X-MCP-Authorization" in (servers[0] as unknown as Record<string, unknown>)).toBe(false);

    dstDevice.dispose();
    dstRepo.dispose();
  });

  it("rejects path traversal entries (../, ..\\, leading /, Windows drives, NUL bytes)", async () => {
    const maliciousPaths = [
      "../escape.txt",
      "artifacts/../../etc/passwd",
      "..\\windows-escape.txt",
      "artifacts\\subdir\\file.txt",
      "/etc/passwd",
      "C:evil.txt",
      "D:/evil.txt",
      "artifacts/ok\0.txt",
    ];

    for (const badPath of maliciousPaths) {
      const zipBytes = zipSync({
        [badPath]: encoder.encode("malicious"),
      });

      await expect(inspectZipArchive(zipBytes)).rejects.toMatchObject({
        name: "ZipSecurityError",
        code: "path_traversal",
      });
    }
  });

  it("rejects zip-bomb archives exceeding 100:1 compression ratio or 2000-file count cap", async () => {
    // 1. Zip bomb: 512 KiB of repeated zeros compresses to ~550 bytes (ratio ~950:1 > 100:1)
    const zeroPayload = new Uint8Array(512 * 1024);
    const bombZip = zipSync(
      {
        "manifest/state.json": encoder.encode('{"schemaVersion":1,"scope":"room"}'),
        "artifacts/bomb.bin": zeroPayload,
      },
      { level: 9 }
    );

    let bombErr: unknown = null;
    try {
      await inspectZipArchive(bombZip);
    } catch (err) {
      bombErr = err;
    }
    expect(bombErr).toBeInstanceOf(ZipSecurityError);
    expect((bombErr as ZipSecurityError).code).toBe("zip_bomb_ratio");

    // 2. File count cap (> 2000 files)
    const manyFiles: Record<string, Uint8Array> = {};
    for (let i = 0; i <= ZIP_IMPORT_LIMITS.MAX_FILE_COUNT; i += 1) {
      manyFiles[`f/${i}.txt`] = encoder.encode("x");
    }
    const tooManyZip = zipSync(manyFiles, { level: 0 });

    let countErr: unknown = null;
    try {
      await inspectZipArchive(tooManyZip);
    } catch (err) {
      countErr = err;
    }
    expect(countErr).toBeInstanceOf(ZipSecurityError);
    expect((countErr as ZipSecurityError).code).toBe("file_count_exceeded");
  });
});
