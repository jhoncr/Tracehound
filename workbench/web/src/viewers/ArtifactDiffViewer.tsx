import React, { useMemo, useState } from "react";
import { computeLineDiff, toSideBySideRows } from "../utils/diff";

interface ArtifactDiffViewerProps {
  oldLabel: string;
  newLabel: string;
  oldText: string;
  newText: string;
}

export function ArtifactDiffViewer({
  oldLabel,
  newLabel,
  oldText,
  newText,
}: ArtifactDiffViewerProps) {
  const [layout, setLayout] = useState<"unified" | "split">("unified");

  const diffLines = useMemo(() => computeLineDiff(oldText, newText), [oldText, newText]);
  const splitRows = useMemo(() => toSideBySideRows(diffLines), [diffLines]);

  const stats = useMemo(() => {
    let added = 0;
    let removed = 0;
    for (const l of diffLines) {
      if (l.type === "added") added++;
      else if (l.type === "removed") removed++;
    }
    return { added, removed };
  }, [diffLines]);

  return (
    <div className="space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs">
        <div className="flex items-center gap-2">
          <span className="font-mono font-semibold text-slate-700">
            {oldLabel} &rarr; {newLabel}
          </span>
          <span className="rounded bg-emerald-100 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-emerald-700">
            +{stats.added}
          </span>
          <span className="rounded bg-rose-100 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-rose-700">
            -{stats.removed}
          </span>
        </div>

        <div className="inline-flex rounded-md border border-slate-200 bg-white p-0.5 text-[11px]">
          <button
            type="button"
            onClick={() => setLayout("unified")}
            className={`rounded px-2 py-0.5 font-medium ${
              layout === "unified" ? "bg-indigo-600 text-white" : "text-slate-600"
            }`}
          >
            Unified
          </button>
          <button
            type="button"
            onClick={() => setLayout("split")}
            className={`rounded px-2 py-0.5 font-medium ${
              layout === "split" ? "bg-indigo-600 text-white" : "text-slate-600"
            }`}
          >
            Side-by-Side
          </button>
        </div>
      </div>

      {layout === "unified" ? (
        <div className="log-scroll max-h-[540px] overflow-auto rounded-lg border border-slate-800 bg-slate-950 font-mono text-xs">
          {diffLines.map((line, idx) => {
            const rowClass =
              line.type === "added"
                ? "bg-emerald-950/70 text-emerald-200"
                : line.type === "removed"
                ? "bg-rose-950/70 text-rose-200"
                : "text-slate-300";
            const prefix = line.type === "added" ? "+" : line.type === "removed" ? "-" : " ";
            return (
              <div key={idx} className={`flex whitespace-pre px-2 py-0.5 ${rowClass}`}>
                <span className="w-9 shrink-0 select-none text-right text-slate-500">
                  {line.oldLine ?? ""}
                </span>
                <span className="w-9 shrink-0 select-none pr-2 text-right text-slate-500">
                  {line.newLine ?? ""}
                </span>
                <span className="w-4 shrink-0 select-none font-bold">{prefix}</span>
                <span className="flex-1">{line.text}</span>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="log-scroll max-h-[540px] overflow-auto rounded-lg border border-slate-800 bg-slate-950 font-mono text-xs">
          <table className="w-full border-collapse">
            <tbody>
              {splitRows.map((row, idx) => (
                <tr key={idx} className="border-b border-slate-900/80">
                  <td className="w-9 select-none bg-slate-900/60 px-1.5 py-0.5 text-right text-slate-500">
                    {row.left.lineNumber ?? ""}
                  </td>
                  <td
                    className={`w-1/2 whitespace-pre-wrap break-all px-2 py-0.5 ${
                      row.left.type === "removed"
                        ? "bg-rose-950/70 text-rose-200"
                        : row.left.type === "empty"
                        ? "bg-slate-900/40"
                        : "text-slate-300"
                    }`}
                  >
                    {row.left.text}
                  </td>
                  <td className="w-9 select-none border-l border-slate-800 bg-slate-900/60 px-1.5 py-0.5 text-right text-slate-500">
                    {row.right.lineNumber ?? ""}
                  </td>
                  <td
                    className={`w-1/2 whitespace-pre-wrap break-all px-2 py-0.5 ${
                      row.right.type === "added"
                        ? "bg-emerald-950/70 text-emerald-200"
                        : row.right.type === "empty"
                        ? "bg-slate-900/40"
                        : "text-slate-300"
                    }`}
                  >
                    {row.right.text}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
