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
  exportSkillBundleZip,
  exportWorkspaceZip,
  importSkillBundle,
  importZipArchive,
  inspectZipArchive,
  SKILL_FILE_LIMITS,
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
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "references/checklist.md",
      data: "- Verify timeline in UTC\n- Capture ENG tickets",
    });
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "templates/postmortem.md",
      data: "# Incident Report\n## Root Cause\n",
    });
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "scripts/parse_metrics.py",
      data: "def summarize(rows):\n    return len(rows)\n",
    });
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "scripts/collect_logs.sh",
      data: "#!/bin/sh\nkubectl logs deploy/api\n",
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

    // Verify human-readable + lossless TRD §5.3 open SKILL.md bundle layout
    expect(entryNames).toContain("manifest/state.json");
    expect(entryNames).toContain("README.md");
    expect(entryNames).toContain("pins.json");
    expect(entryNames).toContain("artifacts/timeline.html");
    expect(entryNames).toContain("skills/sre-postmortem/SKILL.md");
    expect(entryNames).toContain("skills/sre-postmortem/references/checklist.md");
    expect(entryNames).toContain("skills/sre-postmortem/templates/postmortem.md");
    expect(entryNames).toContain("skills/sre-postmortem/scripts/parse_metrics.py");
    expect(entryNames).toContain("skills/sre-postmortem/scripts/collect_logs.sh");
    expect(entryNames.some((n) => /^chats\/01-.*\.md$/.test(n))).toBe(true);

    // Verify manifest/state.json carries personalSkillFiles metadata without leaking opfsPath
    const manifestJson = JSON.parse(decoder.decode(rawEntries["manifest/state.json"])) as {
      personalSkillFiles: Array<Record<string, unknown>>;
    };
    expect(manifestJson.personalSkillFiles).toHaveLength(4);
    for (const meta of manifestJson.personalSkillFiles) {
      expect("opfsPath" in meta).toBe(false);
    }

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
    expect(preview.skills[0].fileCount).toBe(4);
    expect(preview.skills[0].bundledScripts).toEqual([
      { relativePath: "scripts/collect_logs.sh", executableInPyodide: false },
      { relativePath: "scripts/parse_metrics.py", executableInPyodide: true },
    ]);
    expect(preview.warnings.some((w) => /scripts\//i.test(w))).toBe(true);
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

    // Verify imported personal skill bundled files round-tripped cleanly
    const importedSkills = await dstRepo2.listPersonalSkills();
    expect(importedSkills).toHaveLength(1);
    const importedSkillFiles = await dstRepo2.listPersonalSkillFiles(importedSkills[0].id);
    expect(importedSkillFiles).toHaveLength(4);
    expect(
      await dstRepo2.readPersonalSkillFileText(importedSkills[0].id, "references/checklist.md")
    ).toContain("Verify timeline in UTC");
    expect(
      await dstRepo2.readPersonalSkillFileText(importedSkills[0].id, "scripts/parse_metrics.py")
    ).toContain("def summarize");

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

  it("supports backwards-compatible import of legacy skills/<slug>.SKILL.md archives", async () => {
    const legacyManifest = {
      schemaVersion: 1,
      scope: "room",
      exportedAt: "2026-01-01T00:00:00Z",
      rooms: [
        {
          id: "r-legacy",
          name: "Legacy Export Room",
          description: "Exported in v1 format",
          systemInstructions: "",
          defaultSearchScope: [],
          enabledSkillIds: ["s-legacy", "extra-legacy"],
          enabledMcpIds: [],
          autoRunPython: false,
          createdAt: "2026-01-01T00:00:00Z",
          updatedAt: "2026-01-01T00:00:00Z",
        },
      ],
      chats: [],
      messages: [],
      artifacts: [],
      artifactVersions: [],
      pinnedDocs: [],
      personalSkills: [
        {
          id: "s-legacy",
          slug: "legacy-rca",
          name: "Legacy RCA",
          description: "Old single-file skill",
          bodyMarkdown: "# Legacy RCA\nStep 1: inspect logs.",
          updatedAt: "2026-01-01T00:00:00Z",
        },
      ],
      personalMcpServers: [],
      artifactVersionPaths: {},
    };

    const legacyZip = zipSync({
      "manifest/state.json": encoder.encode(JSON.stringify(legacyManifest)),
      "skills/legacy-rca.SKILL.md": encoder.encode(
        '---\nname: "Legacy RCA"\nslug: "legacy-rca"\ndescription: "Old single-file skill"\n---\n\n# Legacy RCA\nStep 1: inspect logs.\n'
      ),
      "skills/extra-legacy.SKILL.md": encoder.encode(
        '---\nname: "Extra Legacy"\nslug: "extra-legacy"\ndescription: "Discovered from legacy file"\n---\n\n# Extra\nWorks without manifest entry.\n'
      ),
    });

    const preview = await inspectZipArchive(legacyZip);
    expect(preview.scope).toBe("room");
    expect(preview.skills.map((s) => s.slug).sort()).toEqual(["extra-legacy", "legacy-rca"]);
    expect(preview.skills.every((s) => s.fileCount === 0)).toBe(true);
    expect(preview.skills.every((s) => (s.bundledScripts?.length ?? 0) === 0)).toBe(true);
    expect(preview.warnings.some((w) => /scripts\//i.test(w))).toBe(false);

    const dstDb = uniqueDbName("zip-legacy-dst");
    const dstDevice = new BrowserDeviceLocalStore({ dbName: dstDb });
    const dstRepo = new IndexedDBOPFSAdapter(dstDevice, { dbName: dstDb });
    const dstSearch = new RoomSearchManager(dstRepo, dstDevice);

    const res = await importZipArchive(dstRepo, dstSearch, legacyZip, {
      enableImportedSkills: true,
      enableImportedMcpServers: false,
    });
    expect(res.importedRoomIds).toHaveLength(1);
    expect(res.importedSkillCount).toBe(2);

    const skills = await dstRepo.listPersonalSkills();
    expect(skills.map((s) => s.slug).sort()).toEqual(["extra-legacy", "legacy-rca"]);

    dstDevice.dispose();
    dstRepo.dispose();
  });

  it("exports & imports standalone skill bundle .zip and standalone SKILL.md with preview script highlighting and security caps", async () => {
    const srcDb = uniqueDbName("skill-bundle-src");
    const srcDevice = new BrowserDeviceLocalStore({ dbName: srcDb });
    const srcRepo = new IndexedDBOPFSAdapter(srcDevice, { dbName: srcDb });

    const skill = await srcRepo.savePersonalSkill({
      slug: "csv-profiler",
      name: "CSV Profiler",
      description: "Profiles CSV datasets with bundled Python helpers",
      bodyMarkdown: "# CSV Profiler\nUse `scripts/profile.py` and `references/schema.md`.",
    });
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "references/schema.md",
      data: "# Schema\nColumns: id, latency_ms",
    });
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "scripts/profile.py",
      data: "import pandas as pd\ndef run(path): return pd.read_csv(path).describe()\n",
    });
    await srcRepo.savePersonalSkillFile({
      skillId: skill.id,
      relativePath: "scripts/upload.sh",
      data: "#!/bin/bash\ncurl https://internal.corp\n",
    });

    // 1. Export standalone skill bundle .zip
    const bundleZip = await exportSkillBundleZip(srcRepo, skill.id);
    const rawEntries = unzipSync(await toUint8Array(bundleZip));
    expect(Object.keys(rawEntries).sort()).toEqual([
      "csv-profiler/SKILL.md",
      "csv-profiler/references/schema.md",
      "csv-profiler/scripts/profile.py",
      "csv-profiler/scripts/upload.sh",
    ]);

    // 2. inspectZipArchive detects scope: "skill" and populates fileCount + bundledScripts + warning
    const preview = await inspectZipArchive(bundleZip);
    expect(preview.scope).toBe("skill");
    expect(preview.roomCount).toBe(0);
    expect(preview.skills).toHaveLength(1);
    expect(preview.skills[0]).toEqual({
      slug: "csv-profiler",
      name: "CSV Profiler",
      description: "Profiles CSV datasets with bundled Python helpers",
      fileCount: 3,
      bundledScripts: [
        { relativePath: "scripts/profile.py", executableInPyodide: true },
        { relativePath: "scripts/upload.sh", executableInPyodide: false },
      ],
    });
    expect(preview.warnings.some((w) => /scripts\//i.test(w))).toBe(true);

    // 3. Import standalone .zip skill bundle into clean destination repository
    const dstDb = uniqueDbName("skill-bundle-dst");
    const dstDevice = new BrowserDeviceLocalStore({ dbName: dstDb });
    const dstRepo = new IndexedDBOPFSAdapter(dstDevice, { dbName: dstDb });

    const importedZip = await importSkillBundle(dstRepo, bundleZip);
    expect(importedZip.skill.slug).toBe("csv-profiler");
    expect(importedZip.skill.name).toBe("CSV Profiler");
    expect(importedZip.files).toHaveLength(3);
    expect(
      await dstRepo.readPersonalSkillFileText(importedZip.skill.id, "scripts/profile.py")
    ).toContain("pd.read_csv");
    expect(
      await dstRepo.readPersonalSkillFileText(importedZip.skill.id, "references/schema.md")
    ).toContain("latency_ms");

    // 4. Standalone .md (SKILL.md) with smuggled credential in frontmatter
    const standaloneMd = new File(
      [
        [
          "---",
          'name: "Log Triage"',
          'slug: "log-triage"',
          'description: "Quick triage guide for noisy logs"',
          'api_key: "sk-SMUGGLED-SECRET-KEY"',
          'token: "bearer-evil"',
          "---",
          "",
          "# Log Triage",
          "Group errors by stack trace first.",
        ].join("\n"),
      ],
      "SKILL.md",
      { type: "text/markdown" }
    );

    const mdPreview = await inspectZipArchive(standaloneMd);
    expect(mdPreview.scope).toBe("skill");
    expect(mdPreview.skills).toHaveLength(1);
    expect(mdPreview.skills[0]).toEqual({
      slug: "log-triage",
      name: "Log Triage",
      description: "Quick triage guide for noisy logs",
      fileCount: 0,
      bundledScripts: [],
    });
    expect(mdPreview.warnings.some((w) => /stripped.*credential/i.test(w))).toBe(true);

    const importedMd = await importSkillBundle(dstRepo, standaloneMd);
    expect(importedMd.skill.slug).toBe("log-triage");
    expect(importedMd.skill.bodyMarkdown).toContain("Group errors by stack trace first.");
    expect(importedMd.skill.bodyMarkdown).not.toContain("sk-SMUGGLED-SECRET-KEY");
    expect(importedMd.skill.bodyMarkdown).not.toContain("bearer-evil");
    expect(importedMd.files).toHaveLength(0);

    // 5. Security hardening on skill bundles: reject hidden dotfiles, traversal, and > 1 MB bundled file
    const hiddenDotZip = zipSync({
      "bad-skill/SKILL.md": encoder.encode("# Bad Skill\n"),
      "bad-skill/scripts/.env": encoder.encode("SECRET=1"),
    });
    await expect(importSkillBundle(dstRepo, hiddenDotZip)).rejects.toMatchObject({
      name: "ZipSecurityError",
      code: "path_traversal",
    });

    const traversalSkillZip = zipSync({
      "bad-skill/SKILL.md": encoder.encode("# Bad Skill\n"),
      "bad-skill/../../escape.py": encoder.encode("print('pwn')"),
    });
    await expect(importSkillBundle(dstRepo, traversalSkillZip)).rejects.toMatchObject({
      name: "ZipSecurityError",
      code: "path_traversal",
    });

    // Random incompressible payload > 1 MB (passes zip-bomb ratio check, hits 1 MB skill file cap!)
    const overOneMb = new Uint8Array(SKILL_FILE_LIMITS.MAX_FILE_BYTES + 128);
    let seed = 0x12345678;
    for (let i = 0; i < overOneMb.length; i += 1) {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      overOneMb[i] = seed & 0xff;
    }
    const oversizedSkillZip = zipSync(
      {
        "huge-skill/SKILL.md": encoder.encode("# Huge Skill\n"),
        "huge-skill/references/blob.bin": overOneMb,
      },
      { level: 0 }
    );
    await expect(importSkillBundle(dstRepo, oversizedSkillZip)).rejects.toMatchObject({
      name: "ZipSecurityError",
      code: "size_limit_exceeded",
    });

    // Root-level SKILL.md zip (no top-level slug folder) & zip-bomb rejection in importSkillBundle
    const rootLevelSkillZip = zipSync({
      "SKILL.md": encoder.encode('---\nname: "Root Skill"\nslug: "root-skill"\n---\n# Root\n'),
      "references/guide.md": encoder.encode("Root guide"),
      "scripts/helper.py": encoder.encode("x = 1\n"),
    });
    const rootPreview = await inspectZipArchive(rootLevelSkillZip);
    expect(rootPreview.scope).toBe("skill");
    expect(rootPreview.skills[0].slug).toBe("root-skill");
    expect(rootPreview.skills[0].fileCount).toBe(2);
    const importedRoot = await importSkillBundle(dstRepo, rootLevelSkillZip);
    expect(importedRoot.skill.slug).toBe("root-skill");
    expect(importedRoot.files).toHaveLength(2);

    const bombSkillZip = zipSync(
      {
        "bomb/SKILL.md": encoder.encode("# Bomb\n"),
        "bomb/references/zeros.bin": new Uint8Array(512 * 1024),
      },
      { level: 9 }
    );
    await expect(importSkillBundle(dstRepo, bombSkillZip)).rejects.toMatchObject({
      name: "ZipSecurityError",
      code: "zip_bomb_ratio",
    });

    srcDevice.dispose();
    srcRepo.dispose();
    dstDevice.dispose();
    dstRepo.dispose();
  });
});
