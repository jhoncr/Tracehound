import React, { useState } from "react";
import { ChevronDownIcon, ChevronRightIcon, TerminalIcon } from "./Icons";

export interface SandboxLogChunk {
  stream: "stdout" | "stderr";
  chunk: string;
}

interface SandboxTerminalPanelProps {
  title?: string;
  logs: SandboxLogChunk[];
  running?: boolean;
  defaultOpen?: boolean;
}

export function SandboxTerminalPanel({
  title = "Sandbox Terminal",
  logs,
  running = false,
  defaultOpen = true,
}: SandboxTerminalPanelProps) {
  const [open, setOpen] = useState(defaultOpen);

  if (logs.length === 0 && !running) return null;

  return (
    <div className="my-2 overflow-hidden rounded-lg border border-slate-800 bg-slate-950">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="flex w-full items-center justify-between bg-slate-900 px-3 py-2 text-left text-xs text-slate-200 hover:bg-slate-800/80"
      >
        <span className="flex items-center gap-2 font-mono font-semibold">
          <TerminalIcon className="h-3.5 w-3.5 text-emerald-400" />
          <span>{title}</span>
          {running && (
            <span className="inline-flex items-center gap-1 rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] text-emerald-300">
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400" />
              Running
            </span>
          )}
        </span>
        {open ? (
          <ChevronDownIcon className="h-3.5 w-3.5 text-slate-400" />
        ) : (
          <ChevronRightIcon className="h-3.5 w-3.5 text-slate-400" />
        )}
      </button>

      {open && (
        <pre className="log-scroll max-h-64 overflow-auto p-3 font-mono text-xs leading-relaxed">
          {logs.map((entry, idx) => (
            <span
              key={idx}
              className={entry.stream === "stderr" ? "text-rose-300" : "text-slate-100"}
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
