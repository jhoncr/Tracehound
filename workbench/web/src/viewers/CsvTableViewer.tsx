import React, { useMemo, useState } from "react";
import { LogSnippetViewer } from "../components/LogSnippetViewer";

interface CsvTableViewerProps {
  text: string;
}

function parseCsvRows(raw: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = "";
  let inQuotes = false;

  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (inQuotes) {
      if (ch === '"' && raw[i + 1] === '"') {
        cell += '"';
        i++;
      } else if (ch === '"') {
        inQuotes = false;
      } else {
        cell += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(cell);
      cell = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && raw[i + 1] === "\n") i++;
      row.push(cell);
      if (row.some((c) => c.length > 0)) rows.push(row);
      row = [];
      cell = "";
    } else {
      cell += ch;
    }
  }
  row.push(cell);
  if (row.some((c) => c.length > 0)) rows.push(row);
  return rows;
}

export function CsvTableViewer({ text }: CsvTableViewerProps) {
  const [rawMode, setRawMode] = useState(false);

  const { headers, bodyRows, truncated } = useMemo(() => {
    const all = parseCsvRows(text);
    const maxRows = 500;
    return {
      headers: all[0] ?? [],
      bodyRows: all.slice(1, maxRows + 1),
      truncated: all.length > maxRows + 1,
    };
  }, [text]);

  return (
    <div className="space-y-2.5">
      <div className="flex items-center justify-between text-xs">
        <span className="text-slate-500">
          {bodyRows.length} rows{truncated ? " (showing first 500)" : ""} &middot; {headers.length}{" "}
          columns
        </span>
        <button
          type="button"
          onClick={() => setRawMode((v) => !v)}
          className="rounded-md border border-slate-200 bg-white px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-50"
        >
          {rawMode ? "Table View" : "Raw CSV"}
        </button>
      </div>

      {rawMode ? (
        <LogSnippetViewer text={text} label="CSV" maxHeightClass="max-h-[560px]" />
      ) : (
        <div className="max-h-[560px] overflow-auto rounded-lg border border-slate-200 bg-white">
          <table className="min-w-full divide-y divide-slate-200 text-xs">
            <thead className="sticky top-0 bg-slate-50">
              <tr>
                {headers.map((h, idx) => (
                  <th
                    key={idx}
                    className="whitespace-nowrap px-3 py-2 text-left font-semibold text-slate-700"
                  >
                    {h || `Col ${idx + 1}`}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {bodyRows.map((row, rIdx) => (
                <tr key={rIdx} className="hover:bg-slate-50/70">
                  {headers.map((_, cIdx) => (
                    <td key={cIdx} className="whitespace-nowrap px-3 py-1.5 font-mono text-slate-700">
                      {row[cIdx] ?? ""}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
