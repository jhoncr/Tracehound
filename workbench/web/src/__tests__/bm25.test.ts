import "fake-indexeddb/auto";
import { afterEach, describe, expect, it } from "vitest";
import { BrowserDeviceLocalStore } from "../storage/deviceLocalStore";
import { IndexedDBOPFSAdapter } from "../storage/indexedDbOpfsAdapter";
import { resetAllDbConnections } from "../storage/migrations";
import {
  chunkTextByLines,
  RoomSearchManager,
  tokenizeCodeAndLog,
} from "../storage/roomBm25";

function uniqueDbName(prefix = "test-bm25"): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

describe("Code/Log-Aware BM25 RoomSearchManager", () => {
  afterEach(() => {
    resetAllDbConnections();
  });

  it("tokenizes hyphenated IDs, camelCase, PascalCase, and snake_case while keeping full tokens", () => {
    const idTokens = tokenizeCodeAndLog("Fixed ENG-9912 and KB-4021");
    expect(idTokens).toContain("eng-9912");
    expect(idTokens).toContain("eng");
    expect(idTokens).toContain("9912");
    expect(idTokens).toContain("kb-4021");

    const camelTokens = tokenizeCodeAndLog("getUserAuthToken XMLHttpRequest");
    expect(camelTokens).toContain("getuserauthtoken");
    expect(camelTokens).toContain("get");
    expect(camelTokens).toContain("user");
    expect(camelTokens).toContain("auth");
    expect(camelTokens).toContain("token");
    expect(camelTokens).toContain("xmlhttprequest");
    expect(camelTokens).toContain("xml");
    expect(camelTokens).toContain("http");
    expect(camelTokens).toContain("request");

    const snakeTokens = tokenizeCodeAndLog("max_retry_count = 5");
    expect(snakeTokens).toContain("max_retry_count");
    expect(snakeTokens).toContain("max");
    expect(snakeTokens).toContain("retry");
    expect(snakeTokens).toContain("count");
  });

  it("produces line-aligned overlapping chunks with exact 1-based line numbers", () => {
    const lines: string[] = [];
    for (let i = 1; i <= 120; i += 1) {
      lines.push(`2026-06-01T10:00:${String(i % 60).padStart(2, "0")}Z INFO line=${i} payload=abcdef0123456789`);
    }
    const text = lines.join("\n");
    const chunks = chunkTextByLines(text, 1200, 200);

    expect(chunks.length).toBeGreaterThan(2);
    expect(chunks[0].lineStart).toBe(1);
    expect(chunks[chunks.length - 1].lineEnd).toBe(120);

    // Adjacent chunks overlap by at least 1 line and always make forward progress
    for (let i = 1; i < chunks.length; i += 1) {
      expect(chunks[i].lineStart).toBeGreaterThan(chunks[i - 1].lineStart);
      expect(chunks[i].lineStart).toBeLessThanOrEqual(chunks[i - 1].lineEnd);
    }
  });

  it("indexes logs, code, and PDF pages with exact citations, exact-substring fallback, and persistence", async () => {
    const dbName = uniqueDbName("bm25-room");
    const deviceStore = new BrowserDeviceLocalStore({ dbName });
    const repo = new IndexedDBOPFSAdapter(deviceStore, { dbName });
    const search = new RoomSearchManager(repo, deviceStore);

    const room = await repo.createRoom({ name: "Search Test Room" });

    // 1. Multi-line log artifact
    const logLines: string[] = [];
    for (let i = 1; i <= 60; i += 1) {
      if (i === 42) {
        logLines.push(
          "2026-06-01T12:00:42Z ERROR ticket=ENG-9912 target=[::ffff:127.0.0.1]:6333 code=ERRx8004FAIL pool exhausted"
        );
      } else if (i === 55) {
        logLines.push("2026-06-01T12:00:55Z WARN ticket=ENG-9913 unrelated warning");
      } else {
        logLines.push(`2026-06-01T12:00:00Z INFO heartbeat seq=${i} healthy ok ok ok ok ok`);
      }
    }
    const logSaved = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "app.log",
      mimeType: "text/x-log",
      data: logLines.join("\n"),
      createdBy: "user",
    });
    await search.indexArtifact(room.id, logSaved.artifact, logLines.join("\n"));

    // 2. Code artifact with camelCase & snake_case symbols
    const codeText = [
      "export async function refreshPersonalAuthToken(retry_backoff_ms: number) {",
      "  if (ctx.Done() != nil) { return null; }",
      "  return retry_backoff_ms * 2;",
      "}",
    ].join("\n");
    const codeSaved = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "authClient.ts",
      mimeType: "text/typescript",
      data: codeText,
      createdBy: "user",
    });
    await search.indexArtifact(room.id, codeSaved.artifact, codeText);

    // 3. Per-page PDF artifact
    const pdfSaved = await repo.saveArtifactVersion({
      roomId: room.id,
      name: "spec.pdf",
      mimeType: "application/pdf",
      data: new Uint8Array([0x25, 0x50, 0x44, 0x46]),
      pageCount: 14,
      createdBy: "user",
    });
    const pdfPages = Array.from({ length: 14 }, (_, idx) =>
      idx === 13
        ? "Page 14: Refer to KB-4021 for Nutanix cluster failover thresholds."
        : `Page ${idx + 1}: General introduction text.`
    );
    await search.indexArtifact(room.id, pdfSaved.artifact, pdfPages);

    // Query hyphenated ticket ID ENG-9912 -> ranks line 42 top with line citation
    const engHits = await search.searchRoom(room.id, "ENG-9912");
    expect(engHits.length).toBeGreaterThanOrEqual(1);
    expect(engHits[0].artifactName).toBe("app.log");
    expect(engHits[0].excerpt).toContain("ENG-9912");
    expect(engHits[0].citationLabel).toMatch(/^app\.log L\d+-L\d+$/);

    // Query camelCase sub-term & snake_case symbol
    const camelHits = await search.searchRoom(room.id, "AuthToken");
    expect(camelHits.length).toBeGreaterThanOrEqual(1);
    expect(camelHits[0].artifactName).toBe("authClient.ts");

    const snakeHits = await search.searchRoom(room.id, "backoff");
    expect(snakeHits.length).toBeGreaterThanOrEqual(1);
    expect(snakeHits[0].artifactName).toBe("authClient.ts");

    // Query PDF page citation
    const pdfHits = await search.searchRoom(room.id, "KB-4021");
    expect(pdfHits.length).toBeGreaterThanOrEqual(1);
    expect(pdfHits[0].artifactName).toBe("spec.pdf");
    expect(pdfHits[0].pageNumber).toBe(14);
    expect(pdfHits[0].citationLabel).toBe("spec.pdf (p. 14)");

    // Exact-substring fallback when BM25 tokenization doesn't isolate a mid-token hex error code
    const exactMidTokenHits = await search.searchRoom(room.id, "x8004");
    expect(exactMidTokenHits.length).toBeGreaterThanOrEqual(1);
    expect(exactMidTokenHits[0].matchType).toBe("exact");
    expect(exactMidTokenHits[0].artifactName).toBe("app.log");
    expect(exactMidTokenHits[0].excerpt).toContain("ERRx8004FAIL");

    // Exact-substring fallback for punctuation-only / operator syntax
    const exactOpHits = await search.searchRoom(room.id, "!= ");
    expect(exactOpHits.length).toBeGreaterThanOrEqual(1);
    expect(exactOpHits[0].matchType).toBe("exact");
    expect(exactOpHits[0].artifactName).toBe("authClient.ts");

    // Verify persistence in DeviceLocalStore: clear in-memory cache and re-query
    const serializedCache = await deviceStore.getRoomSearchIndex(room.id);
    expect(serializedCache).not.toBeNull();
    search.clearMemoryCache(room.id);

    const reloadedHits = await search.searchRoom(room.id, "KB-4021");
    expect(reloadedHits.length).toBeGreaterThanOrEqual(1);
    expect(reloadedHits[0].citationLabel).toBe("spec.pdf (p. 14)");

    // removeArtifact removes chunks cleanly
    await search.removeArtifact(room.id, codeSaved.artifact.id);
    expect(await search.searchRoom(room.id, "refreshPersonalAuthToken")).toHaveLength(0);

    // rebuildRoomIndex restores text/code artifacts from repository
    await search.rebuildRoomIndex(room.id);
    const rebuiltHits = await search.searchRoom(room.id, "refreshPersonalAuthToken");
    expect(rebuiltHits.length).toBeGreaterThanOrEqual(1);
    expect(rebuiltHits[0].artifactName).toBe("authClient.ts");

    deviceStore.dispose();
    repo.dispose();
  });
});
