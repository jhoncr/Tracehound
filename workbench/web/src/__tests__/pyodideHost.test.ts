/// <reference types="vite/client" />
import { afterEach, describe, expect, it, vi } from "vitest";
import pyodideSandboxHtml from "../../public/pyodide-sandbox.html?raw";
import {
  MAX_INPUT_TOTAL_BYTES,
  MAX_OUTPUT_FILES,
  MAX_OUTPUT_FILE_BYTES,
  PREBUNDLED_PYODIDE_PACKAGES,
  PyodideIframeExecutor,
  buildPyodideSandboxCsp,
  buildPyodideSandboxSrcDoc,
  inferMimeTypeFromFilename,
  sanitizeWorkspaceFilename,
} from "../security/pyodideSandboxHost";
import type { ExecOutputChunk } from "../types/contracts";

function dispatchFromIframe(
  iframe: HTMLIFrameElement,
  data: Record<string, unknown>,
  origin = "null"
): void {
  const event = new MessageEvent("message", {
    origin,
    source: iframe.contentWindow,
    data,
  });
  window.dispatchEvent(event);
}

describe("pyodide-sandbox.html static isolation asset", () => {
  it("contains byte-0 strict CSP, null-origin worker bootstrap, MPLBACKEND=Agg, disabled micropip, and pre-bundled packages", () => {
    const html = pyodideSandboxHtml;

    expect(html.startsWith('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"')).toBe(
      true
    );
    expect(html).toContain("default-src 'none'");
    expect(html).toContain("'wasm-unsafe-eval'");
    expect(html).toContain("worker-src blob:");
    expect(html).toContain("/assets/pyodide/");
    expect(html).not.toContain("/gw/");
    expect(html).toContain("MPLBACKEND");
    expect(html).toContain("Agg");
    expect(html).toContain("micropip");
    for (const pkg of PREBUNDLED_PYODIDE_PACKAGES) {
      expect(html).toContain(pkg);
    }
  });
});

describe("buildPyodideSandboxCsp & SrcDoc helpers", () => {
  it("restricts script-src and connect-src exclusively to resolved pyodideBaseUrl with wasm-unsafe-eval", () => {
    const csp = buildPyodideSandboxCsp("https://workbench.corp.internal/assets/pyodide");
    expect(csp).toContain("default-src 'none'");
    expect(csp).toContain("script-src 'unsafe-inline' 'wasm-unsafe-eval' blob: https://workbench.corp.internal/assets/pyodide/");
    expect(csp).toContain("connect-src https://workbench.corp.internal/assets/pyodide/;");
    expect(csp).toContain("worker-src blob:");
    expect(csp).not.toContain("/gw/");

    const srcDoc = buildPyodideSandboxSrcDoc("https://workbench.corp.internal/assets/pyodide/");
    expect(srcDoc.startsWith(`<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}">`)).toBe(
      true
    );
  });

  it("sanitizes workspace filenames against path traversal and infers MIME types", () => {
    expect(sanitizeWorkspaceFilename("../../etc/passwd")).toBe("etc_passwd");
    expect(sanitizeWorkspaceFilename("/abs/path/data.csv")).toBe("abs_path_data.csv");
    expect(inferMimeTypeFromFilename("chart.png")).toBe("image/png");
    expect(inferMimeTypeFromFilename("summary.csv")).toBe("text/csv");
    expect(inferMimeTypeFromFilename("report.html")).toBe("text/html");
    expect(inferMimeTypeFromFilename("workbook.xlsx")).toBe(
      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    );
  });
});

describe("PyodideIframeExecutor", () => {
  const executors: PyodideIframeExecutor[] = [];

  afterEach(() => {
    vi.useRealTimers();
    for (const ex of executors.splice(0)) {
      ex.dispose();
    }
    document.body.innerHTML = "";
  });

  function createExecutor(opts?: ConstructorParameters<typeof PyodideIframeExecutor>[0]) {
    const executor = new PyodideIframeExecutor(opts);
    executors.push(executor);
    return executor;
  }

  it("lazily spawns hidden iframe with strictly sandbox='allow-scripts' (NO allow-same-origin)", async () => {
    const executor = createExecutor({ pyodideBaseUrl: "/assets/pyodide/", idleTeardownMs: 60_000 });
    expect(executor.id).toBe("pyodide");
    expect(executor.supportedLanguages).toEqual(["python"]);
    expect(executor.hasActiveIframe()).toBe(false);

    const chunks: ExecOutputChunk[] = [];
    const execPromise = executor.execute(
      { chatId: "chat-1", language: "python", code: "print('hi')" },
      (c) => chunks.push(c)
    );

    const iframe = executor.getIframeElement();
    expect(iframe).not.toBeNull();
    expect(iframe!.getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframe!.getAttribute("sandbox")).not.toContain("allow-same-origin");
    expect(iframe!.style.display).toBe("none");

    // Capture postMessage calls from host -> iframe
    const posted: Array<{ data: Record<string, unknown>; targetOrigin: string; transfer?: Transferable[] }> = [];
    const postSpy = vi
      .spyOn(iframe!.contentWindow!, "postMessage")
      .mockImplementation((data: unknown, targetOrigin?: unknown, transfer?: unknown) => {
        posted.push({
          data: data as Record<string, unknown>,
          targetOrigin: String(targetOrigin),
          transfer: transfer as Transferable[] | undefined,
        });
      });

    // Simulate iframe bootstrap handshake
    dispatchFromIframe(iframe!, { type: "sandbox-loaded" });
    expect(posted).toHaveLength(1);
    expect(posted[0].data.type).toBe("init");
    expect(posted[0].targetOrigin).toBe("*");
    const sessionToken = String(posted[0].data.sessionToken);

    // Spoofed message from non-null origin MUST be ignored
    dispatchFromIframe(iframe!, { type: "ready", sessionToken }, "https://evil.example");
    // Spoofed message with wrong session token MUST be ignored
    dispatchFromIframe(iframe!, { type: "ready", sessionToken: "wrong-token" }, "null");

    // Legitimate null-origin ready message
    dispatchFromIframe(iframe!, { type: "ready", sessionToken }, "null");

    // Wait for exec postMessage
    await vi.waitFor(() => {
      expect(posted.some((p) => p.data.type === "exec")).toBe(true);
    });
    const execMsg = posted.find((p) => p.data.type === "exec")!;
    const execId = String(execMsg.data.execId);

    // Stream stdout & stderr live chunks
    dispatchFromIframe(iframe!, { type: "output", sessionToken, execId, stream: "stdout", text: "hi\n" });
    dispatchFromIframe(iframe!, { type: "output", sessionToken, execId, stream: "stderr", text: "warn\n" });

    // Deliver output file from /workspace/outputs/
    const pngBytes = new Uint8Array([137, 80, 78, 71]).buffer;
    dispatchFromIframe(iframe!, {
      type: "result",
      sessionToken,
      execId,
      exitCode: 0,
      outputFiles: [{ name: "latency_chart.png", data: pngBytes }],
    });

    const result = await execPromise;
    expect(result.exitCode).toBe(0);
    expect(result.stdout).toBe("hi\n");
    expect(result.stderr).toBe("warn\n");
    expect(result.outputFiles).toHaveLength(1);
    expect(result.outputFiles[0].name).toBe("latency_chart.png");
    expect(result.outputFiles[0].mimeType).toBe("image/png");
    expect(result.outputFiles[0].data.byteLength).toBe(4);
    expect(chunks.some((c) => c.stream === "stdout" && c.text === "hi\n")).toBe(true);
    postSpy.mockRestore();
  });

  it("enforces language restriction and 50 MB total input transfer cap", async () => {
    const executor = createExecutor();

    await expect(
      executor.execute({ chatId: "c1", language: "bash", code: "ls" }, () => {})
    ).rejects.toThrow(/python/i);

    const oversized = new ArrayBuffer(MAX_INPUT_TOTAL_BYTES + 1);
    await expect(
      executor.execute(
        {
          chatId: "c1",
          language: "python",
          code: "pass",
          inputFiles: [{ name: "huge.bin", data: oversized }],
        },
        () => {}
      )
    ).rejects.toThrow(/50 MB/);
    expect(executor.hasActiveIframe()).toBe(false);
  });

  it("transfers input files as ArrayBuffer transferables and enforces output caps (<= 20 files, <= 25 MB each)", async () => {
    const executor = createExecutor();
    const inputBuf = new TextEncoder().encode("a,b\n1,2\n").buffer;

    const execPromise = executor.execute(
      {
        chatId: "chat-caps",
        language: "python",
        code: "pass",
        inputFiles: [{ name: "../data/metrics.csv", data: inputBuf }],
      },
      () => {}
    );

    const iframe = executor.getIframeElement()!;
    const posted: Array<{ data: Record<string, unknown>; transfer?: Transferable[] }> = [];
    vi.spyOn(iframe.contentWindow!, "postMessage").mockImplementation(
      (data: unknown, _origin?: unknown, transfer?: unknown) => {
        posted.push({
          data: data as Record<string, unknown>,
          transfer: transfer as Transferable[] | undefined,
        });
      }
    );

    dispatchFromIframe(iframe, { type: "sandbox-loaded" });
    const sessionToken = String(posted[0].data.sessionToken);
    dispatchFromIframe(iframe, { type: "ready", sessionToken });

    await vi.waitFor(() => {
      expect(posted.some((p) => p.data.type === "exec")).toBe(true);
    });

    const execCall = posted.find((p) => p.data.type === "exec")!;
    const sentInputs = execCall.data.inputFiles as Array<{ name: string; data: ArrayBuffer }>;
    expect(sentInputs).toHaveLength(1);
    expect(sentInputs[0].name).toBe("data_metrics.csv");
    expect(execCall.transfer).toHaveLength(1);
    expect(execCall.transfer![0]).toBe(sentInputs[0].data);

    // Emit 22 output files + 1 oversized (> 25 MB) file
    const manyOutputs: Array<{ name: string; data: ArrayBuffer }> = [
      { name: "too_big.bin", data: new ArrayBuffer(MAX_OUTPUT_FILE_BYTES + 1) },
    ];
    for (let i = 0; i < MAX_OUTPUT_FILES + 2; i++) {
      manyOutputs.push({
        name: `out_${i}.csv`,
        data: new Uint8Array([65, 66]).buffer,
      });
    }

    dispatchFromIframe(iframe, {
      type: "result",
      sessionToken,
      execId: String(execCall.data.execId),
      exitCode: 0,
      outputFiles: manyOutputs,
    });

    const result = await execPromise;
    expect(result.outputFiles).toHaveLength(MAX_OUTPUT_FILES);
    expect(result.outputFiles.every((f) => f.mimeType === "text/csv")).toBe(true);
    expect(result.stderr).toContain("25 MB");
    expect(result.stderr).toContain(`(${MAX_OUTPUT_FILES})`);
  });

  it("tears down iframe on hard timeout and respawns a fresh iframe on next execution", async () => {
    vi.useFakeTimers();
    const executor = createExecutor({ defaultTimeoutMs: 500 });

    const run1Promise = executor.execute(
      { chatId: "chat-t", language: "python", code: "while True: pass", timeoutMs: 500 },
      () => {}
    );

    const firstIframe = executor.getIframeElement()!;
    const posted1: Array<Record<string, unknown>> = [];
    vi.spyOn(firstIframe.contentWindow!, "postMessage").mockImplementation((d: unknown) => {
      posted1.push(d as Record<string, unknown>);
    });
    dispatchFromIframe(firstIframe, { type: "sandbox-loaded" });
    const token1 = String(posted1[0].sessionToken);
    dispatchFromIframe(firstIframe, { type: "ready", sessionToken: token1 });

    await vi.advanceTimersByTimeAsync(10);
    expect(posted1.some((m) => m.type === "exec")).toBe(true);

    // Advance past 500ms hard timeout
    await vi.advanceTimersByTimeAsync(600);
    const res1 = await run1Promise;
    expect(res1.timedOut).toBe(true);
    expect(res1.exitCode).toBe(124);
    expect(executor.hasActiveIframe()).toBe(false);
    expect(document.querySelectorAll("iframe")).toHaveLength(0);

    // Next execution lazily respawns a brand-new null-origin iframe
    const run2Promise = executor.execute(
      { chatId: "chat-t", language: "python", code: "print('recovered')" },
      () => {}
    );
    const secondIframe = executor.getIframeElement()!;
    expect(secondIframe).not.toBe(firstIframe);
    expect(secondIframe.getAttribute("sandbox")).toBe("allow-scripts");

    const posted2: Array<Record<string, unknown>> = [];
    vi.spyOn(secondIframe.contentWindow!, "postMessage").mockImplementation((d: unknown) => {
      posted2.push(d as Record<string, unknown>);
    });
    dispatchFromIframe(secondIframe, { type: "sandbox-loaded" });
    const token2 = String(posted2[0].sessionToken);
    expect(token2).not.toBe(token1);
    dispatchFromIframe(secondIframe, { type: "ready", sessionToken: token2 });
    await vi.advanceTimersByTimeAsync(10);
    const exec2 = posted2.find((m) => m.type === "exec")!;
    dispatchFromIframe(secondIframe, {
      type: "result",
      sessionToken: token2,
      execId: String(exec2.execId),
      exitCode: 0,
      stdout: "recovered\n",
      outputFiles: [],
    });

    const res2 = await run2Promise;
    expect(res2.exitCode).toBe(0);
    expect(res2.stdout).toBe("recovered\n");
  });

  it("terminates iframe immediately on AbortSignal cancellation and supports idle teardown + resetSession", async () => {
    vi.useFakeTimers();
    const executor = createExecutor({ idleTeardownMs: 1_000 });
    const controller = new AbortController();

    const abortedPromise = executor.execute(
      { chatId: "chat-abort", language: "python", code: "import time; time.sleep(99)" },
      () => {},
      controller.signal
    );

    const iframe1 = executor.getIframeElement()!;
    const posted1: Array<Record<string, unknown>> = [];
    vi.spyOn(iframe1.contentWindow!, "postMessage").mockImplementation((d: unknown) => {
      posted1.push(d as Record<string, unknown>);
    });
    dispatchFromIframe(iframe1, { type: "sandbox-loaded" });
    const token1 = String(posted1[0].sessionToken);
    dispatchFromIframe(iframe1, { type: "ready", sessionToken: token1 });
    await vi.advanceTimersByTimeAsync(10);

    controller.abort();
    const abortRes = await abortedPromise;
    expect(abortRes.cancelled).toBe(true);
    expect(abortRes.exitCode).toBe(130);
    expect(executor.hasActiveIframe()).toBe(false);

    // Run a successful execution, call resetSession, then verify idle timer tears down iframe
    const okPromise = executor.execute(
      { chatId: "chat-idle", language: "python", code: "x = 1" },
      () => {}
    );
    const iframe2 = executor.getIframeElement()!;
    const posted2: Array<Record<string, unknown>> = [];
    vi.spyOn(iframe2.contentWindow!, "postMessage").mockImplementation((d: unknown) => {
      posted2.push(d as Record<string, unknown>);
    });
    dispatchFromIframe(iframe2, { type: "sandbox-loaded" });
    const token2 = String(posted2[0].sessionToken);
    dispatchFromIframe(iframe2, { type: "ready", sessionToken: token2 });
    await vi.advanceTimersByTimeAsync(10);
    const execMsg = posted2.find((m) => m.type === "exec")!;
    dispatchFromIframe(iframe2, {
      type: "result",
      sessionToken: token2,
      execId: String(execMsg.execId),
      exitCode: 0,
      outputFiles: [],
    });

    const okRes = await okPromise;
    expect(okRes.exitCode).toBe(0);
    expect(executor.hasActiveIframe()).toBe(true);

    // Test resetSession sends reset message
    const resetPromise = executor.resetSession("chat-idle");
    const resetMsg = posted2.find((m) => m.type === "reset")!;
    expect(resetMsg).toBeDefined();
    dispatchFromIframe(iframe2, {
      type: "reset-done",
      sessionToken: token2,
      resetId: String(resetMsg.resetId),
    });
    await resetPromise;

    // Advance past idleTeardownMs (1000ms) -> iframe automatically torn down
    await vi.advanceTimersByTimeAsync(1_100);
    expect(executor.hasActiveIframe()).toBe(false);
    expect(document.querySelectorAll("iframe")).toHaveLength(0);
  });

  it("shares a single iframe per tab across runs and resets namespace when switching chats", async () => {
    const executor = createExecutor({ idleTeardownMs: 60_000 });

    const run1 = executor.execute({ chatId: "chat-A", language: "python", code: "x = 1" }, () => {});
    const iframe = executor.getIframeElement()!;
    const posted: Array<Record<string, unknown>> = [];
    vi.spyOn(iframe.contentWindow!, "postMessage").mockImplementation((d: unknown) => {
      posted.push(d as Record<string, unknown>);
    });
    dispatchFromIframe(iframe, { type: "sandbox-loaded" });
    const token = String(posted[0].sessionToken);
    dispatchFromIframe(iframe, { type: "ready", sessionToken: token });

    await vi.waitFor(() => expect(posted.filter((m) => m.type === "exec")).toHaveLength(1));
    const exec1 = posted.filter((m) => m.type === "exec")[0];
    expect(exec1.resetNamespace).toBe(false);
    dispatchFromIframe(iframe, {
      type: "result",
      sessionToken: token,
      execId: String(exec1.execId),
      exitCode: 0,
      outputFiles: [],
    });
    await run1;

    // Second run in same chat -> same iframe, resetNamespace: false
    const run2 = executor.execute({ chatId: "chat-A", language: "python", code: "print(x)" }, () => {});
    await vi.waitFor(() => expect(posted.filter((m) => m.type === "exec")).toHaveLength(2));
    expect(executor.getIframeElement()).toBe(iframe);
    const exec2 = posted.filter((m) => m.type === "exec")[1];
    expect(exec2.resetNamespace).toBe(false);
    dispatchFromIframe(iframe, {
      type: "result",
      sessionToken: token,
      execId: String(exec2.execId),
      exitCode: 0,
      outputFiles: [],
    });
    await run2;

    // Third run in a different chat -> same iframe, resetNamespace: true
    const run3 = executor.execute({ chatId: "chat-B", language: "python", code: "y = 2" }, () => {});
    await vi.waitFor(() => expect(posted.filter((m) => m.type === "exec")).toHaveLength(3));
    expect(executor.getIframeElement()).toBe(iframe);
    const exec3 = posted.filter((m) => m.type === "exec")[2];
    expect(exec3.resetNamespace).toBe(true);
    dispatchFromIframe(iframe, {
      type: "result",
      sessionToken: token,
      execId: String(exec3.execId),
      exitCode: 0,
      outputFiles: [],
    });
    await run3;
  });
});
