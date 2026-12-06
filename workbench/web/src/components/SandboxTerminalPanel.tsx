import React, { useMemo, useState } from "react";
import { copyTextToClipboard } from "../utils/exportCopy";
import { CheckIcon, ChevronDownIcon, ChevronRightIcon, CopyIcon, TerminalIcon } from "./Icons";

export interface SandboxLogChunk {
  stream: "stdout" | "stderr" | "status";
  chunk: string;
}

interface SandboxTerminalPanelProps {
  title?: string;
  logs?: SandboxLogChunk[];
  stdout?: string;
  stderr?: string;
  running?: boolean;
  defaultOpen?: boolean;
}

export function SandboxTerminalPanel({
  title = "Pyodide Sandbox Output",
  logs,
  stdout,
  stderr,
  running = false,
  defaultOpen = true,
}: SandboxTerminalPanelProps) {
  const [open, setOpen] = useState(defaultOpen);
  const [copied, setCopied] = useState(false);

  const normalizedLogs = useMemo<SandboxLogChunk[]>(() => {
    if (logs && logs.length > 0) return logs;
    const out: SandboxLogChunk[] = [];
    if (stdout) out.push({ stream: "stdout", chunk: stdout });
    if (stderr) out.push({ stream: "stderr", chunk: stderr });
    return out;
  }, [logs, stdout, stderr]);

  if (normalizedLogs.length === 0 && !running) return null;

  const fullText = normalizedLogs.map((l) => l.chunk).join("");

  async function handleCopy(e: React.MouseEvent) {
    e.stopPropagation();
    const ok = await copyTextToClipboard(fullText);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  }

  return (
    <div className="my-2 overflow-hidden rounded-lg border border-slate-800 bg-slate-950">
      <div className="flex w-full items-center justify-between bg-slate-900 px-3 py-2 text-xs text-slate-200">
        <button
          type="button"
          onClick={() => setOpen((o) => !o)}
          className="flex flex-1 items-center gap-2 text-left font-mono font-semibold hover:text-white"
        >
          <TerminalIcon className="h-3.5 w-3.5 text-emerald-400" />
          <span>{title}</span>
          {running && (
            <span className="inline-flex items-center gap-1 rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] text-emerald-300">
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400" />
              Running
            </span>
          )}
        </button>

        <div className="flex items-center gap-2">
          {fullText && (
            <button
              type="button"
              onClick={(e) => void handleCopy(e)}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium text-slate-300 hover:bg-slate-800 hover:text-white"
            >
              {copied ? (
                <>
                  <CheckIcon className="h-3 w-3 text-emerald-400" />
                  <span className="text-emerald-400">Copied</span>
                </>
              ) : (
                <>
                  <CopyIcon className="h-3 w-3" />
                  <span>Copy</span>
                </>
              )}
            </button>
          )}
          <button
            type="button"
            onClick={() => setOpen((o) => !o)}
            aria-label={open ? "Collapse terminal output" : "Expand terminal output"}
            className="text-slate-400 hover:text-white"
          >
            {open ? (
              <ChevronDownIcon className="h-3.5 w-3.5" />
            ) : (
              <ChevronRightIcon className="h-3.5 w-3.5" />
            )}
          </button>
        </div>
      </div>

      {open && (
        <pre className="log-scroll max-h-64 overflow-auto p-3 font-mono text-xs leading-relaxed">
          {normalizedLogs.map((entry, idx) => (
            <span
              key={idx}
              className={
                entry.stream === "stderr"
                  ? "text-rose-300"
                  : entry.stream === "status"
                  ? "text-sky-300"
                  : "text-slate-100"
              }
            >
              {entry.chunk}
            </span>
          ))}
          {running && (
            <span className="ml-0.5 inline-block h-3.5 w-1.5 animate-pulse bg-emerald-400 align-middle" />
          )}
        </pre>
      )}
    </div>
  );
}
