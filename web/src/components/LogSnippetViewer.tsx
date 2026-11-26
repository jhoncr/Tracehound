import React, { useState } from "react";
import { CheckIcon, CopyIcon, WrapTextIcon } from "./Icons";

interface LogSnippetViewerProps {
  text: string;
  chunkIndex?: number;
  totalChunks?: number;
  defaultWrapped?: boolean;
}

export function LogSnippetViewer({
  text,
  chunkIndex,
  totalChunks,
  defaultWrapped = false,
}: LogSnippetViewerProps) {
  const [wrapped, setWrapped] = useState(defaultWrapped);
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        document.execCommand("copy");
        document.body.removeChild(textarea);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard access denied
    }
  }

  return (
    <div className="overflow-hidden rounded-lg border border-slate-800 bg-slate-950">
      <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900/90 px-3 py-1.5 text-[11px] text-slate-400">
        <div className="flex items-center gap-2">
          <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono font-semibold uppercase tracking-wide text-emerald-400">
            Log
          </span>
          {typeof chunkIndex === "number" && typeof totalChunks === "number" && (
            <span className="font-mono text-slate-400">
              chunk {chunkIndex + 1} / {totalChunks}
            </span>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setWrapped((prev) => !prev)}
            className={`inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium transition ${
              wrapped
                ? "bg-indigo-500/20 text-indigo-300 ring-1 ring-indigo-500/40"
                : "text-slate-300 hover:bg-slate-800 hover:text-white"
            }`}
            title={wrapped ? "Disable line wrapping" : "Wrap long log lines"}
          >
            <WrapTextIcon className="w-3 h-3" />
            <span>{wrapped ? "Wrapped" : "Wrap"}</span>
          </button>
          <button
            type="button"
            onClick={() => void handleCopy()}
            className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium text-slate-300 transition hover:bg-slate-800 hover:text-white"
            title="Copy log snippet"
          >
            {copied ? (
              <>
                <CheckIcon className="w-3 h-3 text-emerald-400" />
                <span className="text-emerald-400">Copied</span>
              </>
            ) : (
              <>
                <CopyIcon className="w-3 h-3" />
                <span>Copy</span>
              </>
            )}
          </button>
        </div>
      </div>
      <pre
        className={`log-scroll max-h-80 overflow-y-auto p-3 font-mono text-xs leading-relaxed text-slate-100 ${
          wrapped ? "whitespace-pre-wrap break-all" : "overflow-x-auto whitespace-pre"
        }`}
      >
        {text}
      </pre>
    </div>
  );
}
