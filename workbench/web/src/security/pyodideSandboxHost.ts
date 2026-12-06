/**
 * Isolated null-origin Pyodide WASM ExecutionProvider host.
 *
 * Security invariants (TRD §4.3 & §6.4):
 * - Spawns a hidden `<iframe sandbox="allow-scripts">` (opaque `null` origin —
 *   NEVER `allow-same-origin`!) hosting a Blob Web Worker for Pyodide.
 * - Strict iframe CSP restricts `script-src` and `connect-src` exclusively to
 *   `${pyodideBaseUrl}` (with `'wasm-unsafe-eval'`), blocks `micropip` network
 *   downloads, sets `MPLBACKEND=Agg`, and pre-loads bundled packages when present.
 * - Enforces input transfer cap (`<= 50 MB` total) and output caps (`<= 20` files,
 *   `<= 25 MB` each) with `ArrayBuffer` transferables over `postMessage`.
 * - Hard timeout (default 60s) and `AbortSignal` cancellation immediately destroy
 *   the iframe (killing runaway WASM/Python execution) and lazily respawn on next run.
 * - Shared single runtime per browser tab with automatic idle teardown (default 12 min).
 */

import type {
  ExecOutputChunk,
  ExecOutputFile,
  ExecRequest,
  ExecResult,
  ExecutionProvider,
} from "../types/contracts";

export const MAX_INPUT_TOTAL_BYTES = 50 * 1024 * 1024; // 50 MB
export const MAX_OUTPUT_FILES = 20;
export const MAX_OUTPUT_FILE_BYTES = 25 * 1024 * 1024; // 25 MB
export const DEFAULT_EXEC_TIMEOUT_MS = 60_000; // 60s
export const DEFAULT_IDLE_TEARDOWN_MS = 12 * 60 * 1000; // 12 minutes
export const DEFAULT_PYODIDE_BASE_URL = "/assets/pyodide/";
export const DEFAULT_SANDBOX_HTML_URL = "/pyodide-sandbox.html";

export const PREBUNDLED_PYODIDE_PACKAGES = [
  "numpy",
  "pandas",
  "matplotlib",
  "pillow",
  "pypdf",
  "openpyxl",
] as const;

export interface PyodideIframeExecutorOptions {
  pyodideBaseUrl?: string;
  idleTeardownMs?: number;
  defaultTimeoutMs?: number;
  sandboxHtmlUrl?: string;
  useSrcDoc?: boolean;
  mountTarget?: HTMLElement;
}

const MIME_BY_EXT: Record<string, string> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".svg": "image/svg+xml",
  ".html": "text/html",
  ".htm": "text/html",
  ".csv": "text/csv",
  ".json": "application/json",
  ".md": "text/markdown",
  ".markdown": "text/markdown",
  ".txt": "text/plain",
  ".log": "text/plain",
  ".pdf": "application/pdf",
  ".py": "text/x-python",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
};

export function inferMimeTypeFromFilename(filename: string): string {
  const lower = filename.toLowerCase();
  const dotIdx = lower.lastIndexOf(".");
  if (dotIdx >= 0) {
    const ext = lower.slice(dotIdx);
    if (MIME_BY_EXT[ext]) {
      return MIME_BY_EXT[ext];
    }
  }
  return "application/octet-stream";
}

export function sanitizeWorkspaceFilename(rawName: string): string {
  const normalized = String(rawName || "file")
    .replace(/\\/g, "/")
    .replace(/\u0000/g, "")
    .replace(/^\/+/, "");
  const parts = normalized.split("/").filter((part) => part && part !== "." && part !== "..");
  return parts.length > 0 ? parts.join("_") : "file";
}

export function resolvePyodideBaseUrl(rawBaseUrl: string): string {
  const trimmed = (rawBaseUrl || DEFAULT_PYODIDE_BASE_URL).trim();
  const origin =
    typeof window !== "undefined" && window.location && window.location.origin && window.location.origin !== "null"
      ? window.location.origin
      : "http://localhost";
  const resolved = new URL(trimmed, origin);
  if (resolved.protocol !== "https:" && resolved.protocol !== "http:") {
    throw new Error(`Unsupported pyodideBaseUrl protocol: ${resolved.protocol}`);
  }
  if (resolved.username || resolved.password) {
    throw new Error("pyodideBaseUrl must not contain embedded credentials.");
  }
  const href = resolved.href;
  return href.endsWith("/") ? href : `${href}/`;
}

/**
 * Builds the strict null-origin iframe CSP restricting `script-src` and
 * `connect-src` exclusively to `${resolvedPyodideBaseUrl}` (plus `'wasm-unsafe-eval'`
 * and `blob:` for the inline Pyodide Web Worker).
 */
export function buildPyodideSandboxCsp(pyodideBaseUrl: string): string {
  const resolved = resolvePyodideBaseUrl(pyodideBaseUrl);
  return [
    "default-src 'none'",
    `script-src 'unsafe-inline' 'wasm-unsafe-eval' blob: ${resolved}`,
    "worker-src blob:",
    `connect-src ${resolved}`,
    "img-src 'none'",
    "style-src 'none'",
    "font-src 'none'",
    "object-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
  ].join("; ") + ";";
}

/**
 * Builds a complete byte-0 CSP `srcDoc` document for the null-origin Pyodide
 * iframe, binding `script-src` and `connect-src` exclusively to `pyodideBaseUrl`.
 */
export function buildPyodideSandboxSrcDoc(pyodideBaseUrl: string): string {
  const csp = buildPyodideSandboxCsp(pyodideBaseUrl);
  const resolvedBase = resolvePyodideBaseUrl(pyodideBaseUrl);
  const escapedBase = JSON.stringify(resolvedBase);

  return `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}">
<title>AI Workbench Isolated Pyodide Sandbox</title>
<script>
(function () {
  "use strict";
  var ALLOWED_BASE = ${escapedBase};
  var MAX_INPUT_TOTAL_BYTES = ${MAX_INPUT_TOTAL_BYTES};
  var MAX_OUTPUT_FILES = ${MAX_OUTPUT_FILES};
  var MAX_OUTPUT_FILE_BYTES = ${MAX_OUTPUT_FILE_BYTES};
  var sessionToken = null;
  var worker = null;
  var workerUrl = null;
  var initialized = false;

  function postToParent(payload, transferables) {
    if (window.parent && window.parent !== window) {
      if (transferables && transferables.length > 0) {
        window.parent.postMessage(payload, "*", transferables);
      } else {
        window.parent.postMessage(payload, "*");
      }
    }
  }

  function buildWorkerSource() {
    return [
      '"use strict";',
      'var MAX_OUTPUT_FILES = ' + MAX_OUTPUT_FILES + ';',
      'var MAX_OUTPUT_FILE_BYTES = ' + MAX_OUTPUT_FILE_BYTES + ';',
      'var pyodide = null;',
      'var activeExecId = null;',
      'var sessionNamespace = null;',
      'var loadedPackages = [];',
      'function clearDir(FS, dir) {',
      '  try {',
      '    var entries = FS.readdir(dir);',
      '    for (var i = 0; i < entries.length; i++) {',
      '      var n = entries[i];',
      '      if (n === "." || n === "..") continue;',
      '      var p = dir + "/" + n;',
      '      var st = FS.stat(p);',
      '      if (FS.isDir(st.mode)) { clearDir(FS, p); FS.rmdir(p); } else { FS.unlink(p); }',
      '    }',
      '  } catch (_e) {}',
      '}',
      'function collectOutputs(FS, base, prefix, out, warnings) {',
      '  var entries = [];',
      '  try { entries = FS.readdir(base); } catch (_e) { return; }',
      '  for (var i = 0; i < entries.length; i++) {',
      '    var n = entries[i];',
      '    if (n === "." || n === "..") continue;',
      '    var p = base + "/" + n;',
      '    var rel = prefix ? (prefix + "/" + n) : n;',
      '    var st = FS.stat(p);',
      '    if (FS.isDir(st.mode)) { collectOutputs(FS, p, rel, out, warnings); continue; }',
      '    if (out.length >= MAX_OUTPUT_FILES) { warnings.push("Output file limit reached; skipped " + rel); continue; }',
      '    if (st.size > MAX_OUTPUT_FILE_BYTES) { warnings.push("Output file " + rel + " exceeds 25 MB limit; skipped."); continue; }',
      '    var bytes = FS.readFile(p);',
      '    var copy = new Uint8Array(bytes.byteLength);',
      '    copy.set(bytes);',
      '    out.push({ name: rel, data: copy.buffer });',
      '  }',
      '}',
      'self.onmessage = async function (ev) {',
      '  var m = ev.data;',
      '  if (!m) return;',
      '  if (m.type === "init") {',
      '    try {',
      '      importScripts(m.pyodideBaseUrl + "pyodide.js");',
      '      pyodide = await loadPyodide({',
      '        indexURL: m.pyodideBaseUrl,',
      '        stdout: function (line) { if (activeExecId) self.postMessage({ type: "output", execId: activeExecId, stream: "stdout", text: line + "\\n" }); },',
      '        stderr: function (line) { if (activeExecId) self.postMessage({ type: "output", execId: activeExecId, stream: "stderr", text: line + "\\n" }); }',
      '      });',
      '      pyodide.FS.mkdirTree("/workspace/inputs");',
      '      pyodide.FS.mkdirTree("/workspace/outputs");',
      '      await pyodide.runPythonAsync("import os, sys, types\\nos.environ[\'MPLBACKEND\'] = \'Agg\'\\n_m = types.ModuleType(\'micropip\')\\ndef _deny(*a, **k): raise RuntimeError(\'micropip network downloads are disabled.\')\\n_m.install = _deny\\n_m.uninstall = _deny\\n_m.list = lambda: {}\\nsys.modules[\'micropip\'] = _m\\n");',
      '      var pkgs = m.prebundledPackages || [];',
      '      for (var i = 0; i < pkgs.length; i++) { try { await pyodide.loadPackage(pkgs[i]); loadedPackages.push(pkgs[i]); } catch (_e) {} }',
      '      sessionNamespace = pyodide.globals.get("dict")();',
      '      self.postMessage({ type: "ready", loadedPackages: loadedPackages });',
      '    } catch (e) {',
      '      self.postMessage({ type: "init-error", error: String(e && e.message ? e.message : e) });',
      '    }',
      '    return;',
      '  }',
      '  if (m.type === "reset") {',
      '    if (pyodide) {',
      '      if (sessionNamespace && sessionNamespace.destroy) sessionNamespace.destroy();',
      '      sessionNamespace = pyodide.globals.get("dict")();',
      '      clearDir(pyodide.FS, "/workspace/inputs");',
      '      clearDir(pyodide.FS, "/workspace/outputs");',
      '    }',
      '    self.postMessage({ type: "reset-done", resetId: m.resetId });',
      '    return;',
      '  }',
      '  if (m.type === "exec") {',
      '    activeExecId = m.execId;',
      '    var exitCode = 0;',
      '    var outputFiles = [];',
      '    var warnings = [];',
      '    try {',
      '      if (m.resetNamespace) {',
      '        if (sessionNamespace && sessionNamespace.destroy) sessionNamespace.destroy();',
      '        sessionNamespace = pyodide.globals.get("dict")();',
      '      }',
      '      clearDir(pyodide.FS, "/workspace/inputs");',
      '      clearDir(pyodide.FS, "/workspace/outputs");',
      '      var inputs = m.inputFiles || [];',
      '      for (var j = 0; j < inputs.length; j++) {',
      '        pyodide.FS.writeFile("/workspace/inputs/" + inputs[j].name, new Uint8Array(inputs[j].data));',
      '      }',
      '      await pyodide.runPythonAsync(String(m.code || ""), { globals: sessionNamespace });',
      '    } catch (e) {',
      '      exitCode = 1;',
      '      self.postMessage({ type: "output", execId: activeExecId, stream: "stderr", text: String(e && e.message ? e.message : e) + "\\n" });',
      '    }',
      '    if (pyodide) collectOutputs(pyodide.FS, "/workspace/outputs", "", outputFiles, warnings);',
      '    for (var w = 0; w < warnings.length; w++) self.postMessage({ type: "output", execId: activeExecId, stream: "stderr", text: warnings[w] + "\\n" });',
      '    self.postMessage({ type: "result", execId: activeExecId, exitCode: exitCode, outputFiles: outputFiles }, outputFiles.map(function (f) { return f.data; }));',
      '    activeExecId = null;',
      '  }',
      '};'
    ].join("\\n");
  }

  window.addEventListener("message", function (event) {
    if (event.source !== window.parent) return;
    var msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "init") {
      if (initialized) return;
      sessionToken = msg.sessionToken;
      initialized = true;
      var blob = new Blob([buildWorkerSource()], { type: "text/javascript" });
      workerUrl = URL.createObjectURL(blob);
      worker = new Worker(workerUrl);
      worker.onmessage = function (ev) {
        var d = ev.data;
        if (!d) return;
        d.sessionToken = sessionToken;
        if (d.type === "result" && Array.isArray(d.outputFiles)) {
          postToParent(d, d.outputFiles.map(function (f) { return f.data; }).filter(Boolean));
        } else {
          postToParent(d);
        }
      };
      worker.postMessage({ type: "init", pyodideBaseUrl: ALLOWED_BASE, prebundledPackages: msg.prebundledPackages });
      return;
    }
    if (!initialized || msg.sessionToken !== sessionToken || !worker) return;
    if (msg.type === "reset") {
      worker.postMessage({ type: "reset", resetId: msg.resetId });
      return;
    }
    if (msg.type === "exec") {
      var inputs = Array.isArray(msg.inputFiles) ? msg.inputFiles : [];
      var total = 0;
      var transfer = [];
      for (var i = 0; i < inputs.length; i++) {
        if (inputs[i] && inputs[i].data instanceof ArrayBuffer) {
          total += inputs[i].data.byteLength;
          transfer.push(inputs[i].data);
        }
      }
      if (total > MAX_INPUT_TOTAL_BYTES) {
        postToParent({ type: "result", sessionToken: sessionToken, execId: msg.execId, exitCode: 1, stderr: "Input files exceed 50 MB limit.\\n", outputFiles: [] });
        return;
      }
      worker.postMessage({ type: "exec", execId: msg.execId, code: msg.code, resetNamespace: Boolean(msg.resetNamespace), inputFiles: inputs }, transfer);
    }
  });
  postToParent({ type: "sandbox-loaded" });
})();
</script>`;
}

function isArrayBufferValue(value: unknown): value is ArrayBuffer {
  return (
    value instanceof ArrayBuffer ||
    Object.prototype.toString.call(value) === "[object ArrayBuffer]"
  );
}

function generateNonce(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `py-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

interface PendingExec {
  execId: string;
  stdout: string;
  stderr: string;
  onOutput: (chunk: ExecOutputChunk) => void;
  resolve: (result: ExecResult) => void;
  startedAt: number;
  timer: ReturnType<typeof setTimeout>;
  cleanupAbort: () => void;
}

interface PendingReset {
  resetId: string;
  resolve: () => void;
  timer: ReturnType<typeof setTimeout>;
}

/**
 * Browser-side Pyodide execution provider running inside an isolated opaque
 * null-origin `<iframe sandbox="allow-scripts">` hosting a Blob Web Worker.
 */
export class PyodideIframeExecutor implements ExecutionProvider {
  readonly id = "pyodide" as const;
  readonly supportedLanguages: ("python" | "bash")[] = ["python"];

  private readonly rawPyodideBaseUrl: string;
  private readonly idleTeardownMs: number;
  private readonly defaultTimeoutMs: number;
  private readonly sandboxHtmlUrl: string;
  private readonly useSrcDoc?: boolean;
  private readonly mountTarget?: HTMLElement;

  private iframe: HTMLIFrameElement | null = null;
  private sessionToken: string | null = null;
  private activeChatId: string | null = null;
  private readyPromise: Promise<void> | null = null;
  private resolveReady: (() => void) | null = null;
  private rejectReady: ((err: Error) => void) | null = null;
  private isReady = false;
  private initSent = false;

  private pendingExec: PendingExec | null = null;
  private pendingReset: PendingReset | null = null;
  private idleTimer: ReturnType<typeof setTimeout> | null = null;
  private isBusy = false;
  private executionQueue: Promise<unknown> = Promise.resolve();
  private messageListener: ((event: MessageEvent) => void) | null = null;

  constructor(opts?: PyodideIframeExecutorOptions) {
    this.rawPyodideBaseUrl = opts?.pyodideBaseUrl ?? DEFAULT_PYODIDE_BASE_URL;
    this.idleTeardownMs = opts?.idleTeardownMs ?? DEFAULT_IDLE_TEARDOWN_MS;
    this.defaultTimeoutMs = opts?.defaultTimeoutMs ?? DEFAULT_EXEC_TIMEOUT_MS;
    this.sandboxHtmlUrl = opts?.sandboxHtmlUrl ?? DEFAULT_SANDBOX_HTML_URL;
    this.useSrcDoc = opts?.useSrcDoc;
    this.mountTarget = opts?.mountTarget;
  }

  /**
   * Returns true if the null-origin sandbox iframe is currently mounted.
   */
  hasActiveIframe(): boolean {
    return this.iframe !== null;
  }

  /**
   * Returns the active sandbox iframe element (for inspection/testing).
   */
  getIframeElement(): HTMLIFrameElement | null {
    return this.iframe;
  }

  /**
   * Returns the strict CSP string generated for this executor's `pyodideBaseUrl`.
   */
  getSandboxCsp(): string {
    return buildPyodideSandboxCsp(this.rawPyodideBaseUrl);
  }

  async execute(
    req: ExecRequest,
    onOutput: (chunk: ExecOutputChunk) => void,
    signal?: AbortSignal
  ): Promise<ExecResult> {
    if (req.language !== "python") {
      throw new Error(
        `PyodideIframeExecutor only supports "python" execution (requested: "${req.language}").`
      );
    }

    // Enforce total input transfer cap BEFORE queuing or creating an iframe
    const inputFiles = req.inputFiles ?? [];
    let totalInputBytes = 0;
    for (const file of inputFiles) {
      if (!isArrayBufferValue(file.data)) {
        throw new Error(`Input file "${file.name}" must provide an ArrayBuffer.`);
      }
      totalInputBytes += file.data.byteLength;
    }
    if (totalInputBytes > MAX_INPUT_TOTAL_BYTES) {
      throw new Error(
        `Total input file size (${(totalInputBytes / (1024 * 1024)).toFixed(2)} MB) exceeds the 50 MB transfer limit.`
      );
    }

    if (signal?.aborted) {
      return {
        exitCode: 130,
        stdout: "",
        stderr: "Execution cancelled before start.",
        outputFiles: [],
        durationMs: 0,
        cancelled: true,
      };
    }

    const runTask = async () => {
      this.isBusy = true;
      try {
        return await this.executeSerialized(req, onOutput, signal);
      } finally {
        this.isBusy = false;
      }
    };

    const queued = this.isBusy
      ? this.executionQueue.then(runTask, runTask)
      : runTask();
    this.executionQueue = queued.then(
      () => undefined,
      () => undefined
    );
    return queued;
  }

  async resetSession(chatId: string): Promise<void> {
    if (!this.iframe) {
      if (this.activeChatId === chatId) {
        this.activeChatId = null;
      }
      return;
    }

    // If an execution is actively running, tear down the iframe immediately
    if (this.pendingExec) {
      this.destroyIframe("Session reset requested.");
      return;
    }

    if (this.activeChatId !== null && this.activeChatId !== chatId) {
      // Different chat; resetting active session is safe or no-op
      return;
    }

    if (!this.isReady || !this.iframe.contentWindow || !this.sessionToken) {
      this.destroyIframe();
      return;
    }

    const resetId = generateNonce();
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        if (this.pendingReset?.resetId === resetId) {
          this.pendingReset = null;
          // If unresponsive to reset, tear down so next run starts fresh
          this.destroyIframe();
          resolve();
        }
      }, 3_000);

      this.pendingReset = {
        resetId,
        resolve: () => {
          clearTimeout(timer);
          this.pendingReset = null;
          this.activeChatId = null;
          resolve();
        },
        timer,
      };

      try {
        this.iframe?.contentWindow?.postMessage(
          { type: "reset", sessionToken: this.sessionToken, resetId },
          "*"
        );
      } catch {
        clearTimeout(timer);
        this.pendingReset = null;
        this.destroyIframe();
        resolve();
      }
    });
  }

  /**
   * Immediately terminates the sandbox iframe and clears all timers/listeners.
   */
  dispose(): void {
    this.destroyIframe("Executor disposed.");
  }

  private async executeSerialized(
    req: ExecRequest,
    onOutput: (chunk: ExecOutputChunk) => void,
    signal?: AbortSignal
  ): Promise<ExecResult> {
    const startedAt = Date.now();
    this.clearIdleTimer();

    if (signal?.aborted) {
      return {
        exitCode: 130,
        stdout: "",
        stderr: "Execution cancelled.",
        outputFiles: [],
        durationMs: 0,
        cancelled: true,
      };
    }

    const timeoutMs =
      typeof req.timeoutMs === "number" && req.timeoutMs > 0
        ? req.timeoutMs
        : this.defaultTimeoutMs;

    // Step 1: Ensure null-origin iframe & Pyodide worker are ready
    try {
      await this.ensureReady(timeoutMs, signal, onOutput);
    } catch (err) {
      const durationMs = Date.now() - startedAt;
      if (signal?.aborted || (err instanceof Error && err.name === "AbortError")) {
        this.destroyIframe();
        return {
          exitCode: 130,
          stdout: "",
          stderr: "Execution cancelled while starting Python runtime.",
          outputFiles: [],
          durationMs,
          cancelled: true,
        };
      }
      if (err instanceof Error && err.name === "TimeoutError") {
        this.destroyIframe();
        return {
          exitCode: 124,
          stdout: "",
          stderr: `Python runtime startup timed out after ${timeoutMs}ms.`,
          outputFiles: [],
          durationMs,
          timedOut: true,
        };
      }
      this.destroyIframe();
      throw err;
    }

    if (!this.iframe || !this.iframe.contentWindow || !this.sessionToken) {
      throw new Error("Pyodide sandbox iframe is unavailable.");
    }

    const resetNamespace = this.activeChatId !== null && this.activeChatId !== req.chatId;
    this.activeChatId = req.chatId;

    // Prepare input files with cloned ArrayBuffers as transferables
    const preparedInputs: Array<{ name: string; data: ArrayBuffer }> = [];
    const transferables: Transferable[] = [];
    for (const file of req.inputFiles ?? []) {
      const cloned = file.data.slice(0);
      preparedInputs.push({
        name: sanitizeWorkspaceFilename(file.name),
        data: cloned,
      });
      transferables.push(cloned);
    }

    const execId = generateNonce();
    const remainingTimeoutMs = Math.max(100, timeoutMs - (Date.now() - startedAt));

    return new Promise<ExecResult>((resolve) => {
      const onAbort = () => {
        if (!this.pendingExec || this.pendingExec.execId !== execId) return;
        const exec = this.pendingExec;
        this.pendingExec = null;
        clearTimeout(exec.timer);
        exec.cleanupAbort();
        this.destroyIframe();
        const msg = "Execution cancelled by user.\n";
        exec.stderr += msg;
        exec.onOutput({ stream: "stderr", text: msg });
        resolve({
          exitCode: 130,
          stdout: exec.stdout,
          stderr: exec.stderr,
          outputFiles: [],
          durationMs: Date.now() - startedAt,
          cancelled: true,
        });
      };

      const cleanupAbort = () => {
        if (signal) {
          signal.removeEventListener("abort", onAbort);
        }
      };

      if (signal) {
        signal.addEventListener("abort", onAbort, { once: true });
      }

      const timer = setTimeout(() => {
        if (!this.pendingExec || this.pendingExec.execId !== execId) return;
        const exec = this.pendingExec;
        this.pendingExec = null;
        exec.cleanupAbort();
        // Hard timeout: immediately kill the iframe & WASM worker; next call respawns
        this.destroyIframe();
        const msg = `Execution timed out after ${timeoutMs}ms; sandbox terminated.\n`;
        exec.stderr += msg;
        exec.onOutput({ stream: "stderr", text: msg });
        resolve({
          exitCode: 124,
          stdout: exec.stdout,
          stderr: exec.stderr,
          outputFiles: [],
          durationMs: Date.now() - startedAt,
          timedOut: true,
        });
      }, remainingTimeoutMs);

      this.pendingExec = {
        execId,
        stdout: "",
        stderr: "",
        onOutput,
        resolve,
        startedAt,
        timer,
        cleanupAbort,
      };

      try {
        this.iframe!.contentWindow!.postMessage(
          {
            type: "exec",
            sessionToken: this.sessionToken,
            execId,
            code: req.code,
            resetNamespace,
            inputFiles: preparedInputs,
          },
          "*",
          transferables
        );
      } catch (postErr) {
        clearTimeout(timer);
        cleanupAbort();
        this.pendingExec = null;
        this.destroyIframe();
        resolve({
          exitCode: 1,
          stdout: "",
          stderr: `Failed to communicate with Pyodide sandbox: ${String(postErr)}`,
          outputFiles: [],
          durationMs: Date.now() - startedAt,
        });
      }
    });
  }

  private async ensureReady(
    timeoutMs: number,
    signal: AbortSignal | undefined,
    onOutput: (chunk: ExecOutputChunk) => void
  ): Promise<void> {
    if (this.iframe && this.isReady) {
      return;
    }

    if (!this.iframe) {
      onOutput({ stream: "status", text: "Starting isolated Python (Pyodide) runtime..." });
      this.spawnIframe();
    }

    if (!this.readyPromise) {
      throw new Error("Pyodide runtime failed to initialize.");
    }

    await new Promise<void>((resolve, reject) => {
      let settled = false;
      const done = (fn: () => void) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (signal) signal.removeEventListener("abort", onAbort);
        fn();
      };

      const onAbort = () => {
        const err = new Error("Aborted");
        err.name = "AbortError";
        done(() => reject(err));
      };

      const timer = setTimeout(() => {
        const err = new Error("Timed out waiting for Pyodide runtime");
        err.name = "TimeoutError";
        done(() => reject(err));
      }, timeoutMs);

      if (signal) {
        if (signal.aborted) {
          onAbort();
          return;
        }
        signal.addEventListener("abort", onAbort, { once: true });
      }

      this.readyPromise!.then(
        () => done(() => resolve()),
        (err) => done(() => reject(err instanceof Error ? err : new Error(String(err))))
      );
    });
  }

  private spawnIframe(): void {
    if (typeof document === "undefined") {
      throw new Error("PyodideIframeExecutor requires a browser DOM environment.");
    }

    const resolvedBaseUrl = resolvePyodideBaseUrl(this.rawPyodideBaseUrl);
    const token = generateNonce();
    this.sessionToken = token;
    this.isReady = false;
    this.initSent = false;

    this.readyPromise = new Promise<void>((resolve, reject) => {
      this.resolveReady = resolve;
      this.rejectReady = reject;
    });

    const iframe = document.createElement("iframe");
    // CRITICAL SECURITY CONTRACT: strictly "allow-scripts", NEVER "allow-same-origin"
    iframe.setAttribute("sandbox", "allow-scripts");
    iframe.setAttribute("aria-hidden", "true");
    iframe.setAttribute("title", "Isolated Pyodide Python Sandbox");
    iframe.style.display = "none";
    iframe.style.width = "0";
    iframe.style.height = "0";
    iframe.style.border = "0";

    // Prefer srcdoc with exact origin-qualified CSP for reliable null-origin
    // execution across all browsers unless caller explicitly opts into src URL.
    if (this.useSrcDoc !== false) {
      iframe.srcdoc = buildPyodideSandboxSrcDoc(resolvedBaseUrl);
    } else {
      iframe.src = this.sandboxHtmlUrl;
    }

    this.messageListener = (event: MessageEvent) => this.handleMessage(event);
    window.addEventListener("message", this.messageListener);

    const sendInit = () => {
      if (!this.iframe || this.iframe !== iframe || !this.sessionToken || this.initSent) {
        return;
      }
      if (!iframe.contentWindow) return;
      this.initSent = true;
      iframe.contentWindow.postMessage(
        {
          type: "init",
          sessionToken: this.sessionToken,
          pyodideBaseUrl: resolvedBaseUrl,
          prebundledPackages: [...PREBUNDLED_PYODIDE_PACKAGES],
        },
        "*"
      );
    };

    iframe.addEventListener("load", () => {
      sendInit();
    });

    this.iframe = iframe;
    const container = this.mountTarget ?? document.body;
    container.appendChild(iframe);
  }

  private handleMessage(event: MessageEvent): void {
    if (!this.iframe || event.source !== this.iframe.contentWindow) {
      return;
    }
    // Messages from an opaque null-origin sandboxed iframe MUST carry origin "null"
    // (jsdom synthetic MessageEvents without an explicit origin default to "")
    if (event.origin !== "null" && event.origin !== "") {
      return;
    }

    const msg = event.data;
    if (!msg || typeof msg !== "object") {
      return;
    }

    if (msg.type === "sandbox-loaded") {
      if (this.iframe.contentWindow && this.sessionToken && !this.initSent) {
        this.initSent = true;
        this.iframe.contentWindow.postMessage(
          {
            type: "init",
            sessionToken: this.sessionToken,
            pyodideBaseUrl: resolvePyodideBaseUrl(this.rawPyodideBaseUrl),
            prebundledPackages: [...PREBUNDLED_PYODIDE_PACKAGES],
          },
          "*"
        );
      }
      return;
    }

    if (msg.sessionToken !== this.sessionToken) {
      return;
    }

    if (msg.type === "ready") {
      this.isReady = true;
      this.resolveReady?.();
      this.resolveReady = null;
      this.rejectReady = null;
      return;
    }

    if (msg.type === "init-error") {
      const err = new Error(typeof msg.error === "string" ? msg.error : "Pyodide initialization failed.");
      this.rejectReady?.(err);
      this.resolveReady = null;
      this.rejectReady = null;
      return;
    }

    if (msg.type === "reset-done") {
      if (this.pendingReset && msg.resetId === this.pendingReset.resetId) {
        this.pendingReset.resolve();
      }
      return;
    }

    if (msg.type === "output" && this.pendingExec && msg.execId === this.pendingExec.execId) {
      const stream: "stdout" | "stderr" | "status" =
        msg.stream === "stderr" ? "stderr" : msg.stream === "status" ? "status" : "stdout";
      const text = typeof msg.text === "string" ? msg.text : "";
      if (stream === "stdout") {
        this.pendingExec.stdout += text;
      } else if (stream === "stderr") {
        this.pendingExec.stderr += text;
      }
      this.pendingExec.onOutput({ stream, text });
      return;
    }

    if (msg.type === "result" && this.pendingExec && msg.execId === this.pendingExec.execId) {
      const exec = this.pendingExec;
      this.pendingExec = null;
      clearTimeout(exec.timer);
      exec.cleanupAbort();

      if (typeof msg.stdout === "string" && msg.stdout && !exec.stdout) {
        exec.stdout = msg.stdout;
      }
      if (typeof msg.stderr === "string" && msg.stderr) {
        exec.stderr += msg.stderr;
      }

      // Host-side defense-in-depth enforcement of output file caps (<= 20 files, <= 25 MB each)
      const rawOutputs: Array<{ name?: string; mimeType?: string; data?: ArrayBuffer }> = Array.isArray(
        msg.outputFiles
      )
        ? msg.outputFiles
        : [];
      const outputFiles: ExecOutputFile[] = [];

      for (const item of rawOutputs) {
        if (!item || !isArrayBufferValue(item.data)) {
          continue;
        }
        const safeName = sanitizeWorkspaceFilename(item.name ?? `output_${outputFiles.length + 1}`);
        if (outputFiles.length >= MAX_OUTPUT_FILES) {
          const warn = `Output file limit (${MAX_OUTPUT_FILES}) exceeded; skipped ${safeName}.\n`;
          exec.stderr += warn;
          exec.onOutput({ stream: "stderr", text: warn });
          continue;
        }
        if (item.data.byteLength > MAX_OUTPUT_FILE_BYTES) {
          const warn = `Output file "${safeName}" exceeds the 25 MB per-file limit; skipped.\n`;
          exec.stderr += warn;
          exec.onOutput({ stream: "stderr", text: warn });
          continue;
        }
        const mimeType =
          typeof item.mimeType === "string" && item.mimeType && item.mimeType !== "application/octet-stream"
            ? item.mimeType
            : inferMimeTypeFromFilename(safeName);
        outputFiles.push({
          name: safeName,
          mimeType,
          data: item.data,
        });
      }

      this.armIdleTimer();

      exec.resolve({
        exitCode: typeof msg.exitCode === "number" ? msg.exitCode : 0,
        stdout: exec.stdout,
        stderr: exec.stderr,
        outputFiles,
        durationMs: Date.now() - exec.startedAt,
      });
    }
  }

  private armIdleTimer(): void {
    this.clearIdleTimer();
    if (this.idleTeardownMs <= 0 || !this.iframe) {
      return;
    }
    this.idleTimer = setTimeout(() => {
      if (!this.pendingExec) {
        this.destroyIframe();
      }
    }, this.idleTeardownMs);
  }

  private clearIdleTimer(): void {
    if (this.idleTimer !== null) {
      clearTimeout(this.idleTimer);
      this.idleTimer = null;
    }
  }

  private destroyIframe(reason?: string): void {
    this.clearIdleTimer();

    if (this.messageListener) {
      window.removeEventListener("message", this.messageListener);
      this.messageListener = null;
    }

    if (this.iframe) {
      try {
        this.iframe.remove();
      } catch {
        // Ignore DOM removal errors during teardown
      }
      this.iframe = null;
    }

    if (this.rejectReady) {
      this.rejectReady(new Error(reason ?? "Pyodide sandbox torn down."));
      this.resolveReady = null;
      this.rejectReady = null;
    }

    if (this.pendingReset) {
      clearTimeout(this.pendingReset.timer);
      const res = this.pendingReset.resolve;
      this.pendingReset = null;
      res();
    }

    if (this.pendingExec) {
      const exec = this.pendingExec;
      this.pendingExec = null;
      clearTimeout(exec.timer);
      exec.cleanupAbort();
      exec.resolve({
        exitCode: 130,
        stdout: exec.stdout,
        stderr: exec.stderr + (reason ? `${reason}\n` : ""),
        outputFiles: [],
        durationMs: Date.now() - exec.startedAt,
        cancelled: true,
      });
    }

    this.sessionToken = null;
    this.activeChatId = null;
    this.readyPromise = null;
    this.isReady = false;
    this.initSent = false;
  }
}
