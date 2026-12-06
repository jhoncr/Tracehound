import { useEffect, useMemo, useRef, useState } from "react";
import { copyTextToClipboard } from "../utils/exportCopy";
import { CheckIcon, CopyIcon, WrapTextIcon } from "./Icons";

interface LogSnippetViewerProps {
  text: string;
  label?: string;
  chunkIndex?: number;
  totalChunks?: number;
  defaultWrapped?: boolean;
  maxHeightClass?: string;
  showLineNumbers?: boolean;
  highlightLineStart?: number;
  highlightLineEnd?: number;
}

export function LogSnippetViewer({
  text,
  label = "Log",
  chunkIndex,
  totalChunks,
  defaultWrapped = false,
  maxHeightClass = "max-h-80",
  showLineNumbers = false,
  highlightLineStart,
  highlightLineEnd,
}: LogSnippetViewerProps) {
  const [wrapped, setWrapped] = useState(defaultWrapped);
  const [copied, setCopied] = useState(false);
  const firstHighlightedRef = useRef<HTMLDivElement>(null);

  const hasHighlight = typeof highlightLineStart === "number" && highlightLineStart > 0;
  const renderLines = showLineNumbers || hasHighlight;
  const lines = useMemo(
    () => (renderLines ? text.replace(/\r\n/g, "\n").split("\n") : []),
    [renderLines, text]
  );

  const effectiveEnd =
    typeof highlightLineEnd === "number" && highlightLineEnd >= (highlightLineStart ?? 0)
      ? highlightLineEnd
      : highlightLineStart;

  useEffect(() => {
    if (hasHighlight && firstHighlightedRef.current?.scrollIntoView) {
      firstHighlightedRef.current.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }, [hasHighlight, highlightLineStart, highlightLineEnd]);

  async function handleCopy() {
    const ok = await copyTextToClipboard(text);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  }

  return (
    <div className="overflow-hidden rounded-lg border border-slate-800 bg-slate-950">
      <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900/90 px-3 py-1.5 text-[11px] text-slate-400">
        <div className="flex items-center gap-2">
          <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono font-semibold uppercase tracking-wide text-emerald-400">
            {label}
          </span>
          {typeof chunkIndex === "number" && typeof totalChunks === "number" && (
            <span className="font-mono text-slate-400">
              chunk {chunkIndex + 1} / {totalChunks}
            </span>
          )}
          {hasHighlight && (
            <span className="rounded bg-amber-500/20 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-amber-300">
              L{highlightLineStart}
              {effectiveEnd && effectiveEnd !== highlightLineStart ? `–L${effectiveEnd}` : ""}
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
          >
            <WrapTextIcon className="h-3 w-3" />
            <span>{wrapped ? "Wrapped" : "Wrap"}</span>
          </button>
          <button
            type="button"
            onClick={() => void handleCopy()}
            className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium text-slate-300 transition hover:bg-slate-800 hover:text-white"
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
        </div>
      </div>

      {renderLines ? (
        <div
          className={`log-scroll ${maxHeightClass} overflow-auto py-2 font-mono text-xs leading-relaxed text-slate-100`}
        >
          {lines.map((line, idx) => {
            const lineNum = idx + 1;
            const highlighted =
              hasHighlight &&
              lineNum >= (highlightLineStart ?? 0) &&
              lineNum <= (effectiveEnd ?? 0);
            const isFirstHighlighted = highlighted && lineNum === highlightLineStart;
            return (
              <div
                key={lineNum}
                ref={isFirstHighlighted ? firstHighlightedRef : undefined}
                data-line-number={lineNum}
                data-highlighted={highlighted ? "true" : undefined}
                className={`flex px-3 py-0.5 ${
                  highlighted
                    ? "border-l-2 border-amber-400 bg-amber-500/15 text-amber-100"
                    : "hover:bg-slate-900/60"
                }`}
              >
                <span className="mr-3 w-10 shrink-0 select-none text-right text-slate-500">
                  {lineNum}
                </span>
                <span
                  className={
                    wrapped
                      ? "flex-1 whitespace-pre-wrap break-all"
                      : "flex-1 whitespace-pre"
                  }
                >
                  {line}
                </span>
              </div>
            );
          })}
        </div>
      ) : (
        <pre
          className={`log-scroll ${maxHeightClass} overflow-y-auto p-3 font-mono text-xs leading-relaxed text-slate-100 ${
            wrapped ? "whitespace-pre-wrap break-all" : "overflow-x-auto whitespace-pre"
          }`}
        >
          {text}
        </pre>
      )}
    </div>
  );
}
