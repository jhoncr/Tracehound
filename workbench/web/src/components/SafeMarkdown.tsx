import React, { useMemo, useState } from "react";
import { sanitizeHref } from "../security/safeMarkdown";
import type { Citation } from "../types/contracts";
import { copyTextToClipboard } from "../utils/exportCopy";
import { CheckIcon, CopyIcon } from "./Icons";

interface SafeMarkdownProps {
  content: string;
  citations?: Citation[];
  onCitationClick?: (citation: Citation) => void;
  className?: string;
}

function FencedCodeBlock({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    const ok = await copyTextToClipboard(code);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  }

  return (
    <div className="my-2.5 overflow-hidden rounded-lg border border-slate-800 bg-slate-950">
      <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-3 py-1.5">
        <span className="font-mono text-[10px] font-semibold uppercase tracking-wide text-slate-400">
          {lang || "code"}
        </span>
        <button
          type="button"
          onClick={() => void handleCopy()}
          aria-label={`Copy ${lang || "code"} block`}
          className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-medium text-slate-300 transition hover:bg-slate-800 hover:text-white"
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
      <pre className="log-scroll overflow-x-auto p-3 font-mono text-xs leading-relaxed text-slate-100">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function formatCitationTooltip(citation: Citation): string {
  if (citation.kind === "artifact") {
    if (citation.pageNumber) return `${citation.title} (p. ${citation.pageNumber})`;
    if (citation.lineStart) {
      const range =
        citation.lineEnd && citation.lineEnd !== citation.lineStart
          ? `L${citation.lineStart}–L${citation.lineEnd}`
          : `L${citation.lineStart}`;
      return `${citation.title} ${range}`;
    }
  }
  return citation.title;
}

/**
 * Pure-React safe Markdown renderer with zero raw HTML passthrough and zero
 * `dangerouslySetInnerHTML`. Links are strictly allowlisted via `sanitizeHref`
 * (`https:`, `http:`, `mailto:` only). Every code block includes one-click Copy.
 */
export function SafeMarkdown({
  content,
  citations = [],
  onCitationClick,
  className = "",
}: SafeMarkdownProps) {
  const citationMap = useMemo(() => {
    const map = new Map<number, Citation>();
    citations.forEach((c, idx) => {
      map.set(idx + 1, c);
    });
    return map;
  }, [citations]);

  const renderInline = (text: string, keyPrefix: string): React.ReactNode[] => {
    const tokenRegex =
      /(\[[^\]]+\]\([^)]+\)|`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|\[\d+\])/g;
    const parts = text.split(tokenRegex);

    return parts.map((part, idx) => {
      const key = `${keyPrefix}-${idx}`;
      if (!part) return null;

      // Citation badge: [1]
      const citeMatch = /^\[(\d+)\]$/.exec(part);
      if (citeMatch) {
        const index = Number(citeMatch[1]);
        const citation = citationMap.get(index);
        if (citation && onCitationClick) {
          return (
            <button
              key={key}
              type="button"
              onClick={() => onCitationClick(citation)}
              title={formatCitationTooltip(citation)}
              className="mx-0.5 inline-flex items-center rounded-md bg-indigo-100 px-1.5 py-0.5 align-baseline font-mono text-[11px] font-semibold text-indigo-700 transition hover:bg-indigo-200 hover:text-indigo-900"
            >
              {index}
            </button>
          );
        }
        return (
          <span
            key={key}
            className="mx-0.5 inline-flex items-center rounded bg-slate-100 px-1 py-0.5 font-mono text-[11px] font-medium text-slate-600"
          >
            [{index}]
          </span>
        );
      }

      // Markdown link: [label](url) — strictly https:, http:, mailto: via sanitizeHref
      const linkMatch = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(part);
      if (linkMatch) {
        const [, label, rawHref] = linkMatch;
        const safeHref = sanitizeHref(rawHref);
        if (safeHref) {
          const isMailto = safeHref.toLowerCase().startsWith("mailto:");
          return (
            <a
              key={key}
              href={safeHref}
              target={isMailto ? undefined : "_blank"}
              rel={isMailto ? undefined : "noreferrer noopener"}
              className="font-medium text-indigo-600 underline decoration-indigo-300 underline-offset-2 hover:text-indigo-800"
            >
              {label}
            </a>
          );
        }
        return (
          <span key={key} className="text-slate-700" title="Blocked unsafe link protocol">
            {label}
          </span>
        );
      }

      // Inline code
      if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
        return (
          <code
            key={key}
            className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[0.85em] text-indigo-800"
          >
            {part.slice(1, -1)}
          </code>
        );
      }

      // Bold
      if (part.startsWith("**") && part.endsWith("**") && part.length >= 4) {
        return (
          <strong key={key} className="font-semibold text-slate-900">
            {part.slice(2, -2)}
          </strong>
        );
      }

      // Italic
      if (part.startsWith("*") && part.endsWith("*") && part.length >= 2) {
        return (
          <em key={key} className="italic">
            {part.slice(1, -1)}
          </em>
        );
      }

      return <React.Fragment key={key}>{part}</React.Fragment>;
    });
  };

  const blocks = useMemo(() => {
    const lines = content.replace(/\r\n/g, "\n").split("\n");
    const nodes: React.ReactNode[] = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Fenced code block
      if (line.trim().startsWith("```")) {
        const lang = line.trim().slice(3).trim() || "code";
        const codeLines: string[] = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith("```")) {
          codeLines.push(lines[i]);
          i++;
        }
        i++; // skip closing fence
        nodes.push(<FencedCodeBlock key={`code-${i}`} lang={lang} code={codeLines.join("\n")} />);
        continue;
      }

      // Blank line
      if (!line.trim()) {
        i++;
        continue;
      }

      // Headings
      const headingMatch = /^(#{1,4})\s+(.+)$/.exec(line);
      if (headingMatch) {
        const level = headingMatch[1].length;
        const text = headingMatch[2];
        const styles =
          level === 1
            ? "mt-4 mb-2 text-lg font-bold text-slate-900"
            : level === 2
            ? "mt-3.5 mb-1.5 text-base font-bold text-slate-900"
            : level === 3
            ? "mt-3 mb-1 text-sm font-semibold text-slate-900"
            : "mt-2.5 mb-1 text-xs font-semibold uppercase tracking-wide text-slate-700";
        nodes.push(
          <div key={`h-${i}`} className={styles}>
            {renderInline(text, `h-${i}`)}
          </div>
        );
        i++;
        continue;
      }

      // Horizontal rule
      if (/^---+$/.test(line.trim())) {
        nodes.push(<hr key={`hr-${i}`} className="my-3 border-slate-200" />);
        i++;
        continue;
      }

      // Blockquote
      if (line.trim().startsWith("> ")) {
        const quoteLines: string[] = [];
        while (i < lines.length && lines[i].trim().startsWith("> ")) {
          quoteLines.push(lines[i].trim().slice(2));
          i++;
        }
        nodes.push(
          <blockquote
            key={`bq-${i}`}
            className="my-2 border-l-2 border-indigo-400 bg-indigo-50/40 px-3 py-1.5 text-sm italic text-slate-700"
          >
            {quoteLines.map((q, qIdx) => (
              <p key={qIdx}>{renderInline(q, `bq-${i}-${qIdx}`)}</p>
            ))}
          </blockquote>
        );
        continue;
      }

      // Markdown table
      if (
        line.includes("|") &&
        i + 1 < lines.length &&
        /^\s*\|?[\s:-]+\|[\s|:-]+\s*$/.test(lines[i + 1])
      ) {
        const parseRow = (row: string) =>
          row
            .trim()
            .replace(/^\||\|$/g, "")
            .split("|")
            .map((cell) => cell.trim());

        const headers = parseRow(line);
        i += 2;
        const rows: string[][] = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          rows.push(parseRow(lines[i]));
          i++;
        }
        nodes.push(
          <div key={`tbl-${i}`} className="my-2.5 overflow-x-auto rounded-lg border border-slate-200">
            <table className="min-w-full divide-y divide-slate-200 text-xs">
              <thead className="bg-slate-50">
                <tr>
                  {headers.map((h, hIdx) => (
                    <th key={hIdx} className="px-3 py-2 text-left font-semibold text-slate-700">
                      {renderInline(h, `th-${i}-${hIdx}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 bg-white">
                {rows.map((r, rIdx) => (
                  <tr key={rIdx}>
                    {headers.map((_, cIdx) => (
                      <td key={cIdx} className="px-3 py-1.5 text-slate-700">
                        {renderInline(r[cIdx] ?? "", `td-${i}-${rIdx}-${cIdx}`)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
        continue;
      }

      // Unordered list
      if (/^\s*[-*]\s+/.test(line)) {
        const items: string[] = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*]\s+/, ""));
          i++;
        }
        nodes.push(
          <ul key={`ul-${i}`} className="my-2 list-disc space-y-1 pl-5 text-sm text-slate-700">
            {items.map((item, idx) => (
              <li key={idx}>{renderInline(item, `ul-${i}-${idx}`)}</li>
            ))}
          </ul>
        );
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items: string[] = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ""));
          i++;
        }
        nodes.push(
          <ol key={`ol-${i}`} className="my-2 list-decimal space-y-1 pl-5 text-sm text-slate-700">
            {items.map((item, idx) => (
              <li key={idx}>{renderInline(item, `ol-${i}-${idx}`)}</li>
            ))}
          </ol>
        );
        continue;
      }

      // Paragraph
      const paraLines: string[] = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !lines[i].trim().startsWith("```") &&
        !/^(#{1,4})\s+/.test(lines[i]) &&
        !/^\s*[-*]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !lines[i].trim().startsWith("> ")
      ) {
        paraLines.push(lines[i]);
        i++;
      }
      nodes.push(
        <p key={`p-${i}`} className="my-1.5 whitespace-pre-line text-sm leading-relaxed text-slate-800">
          {renderInline(paraLines.join("\n"), `p-${i}`)}
        </p>
      );
    }

    return nodes;
  }, [content, citationMap, onCitationClick]);

  return <div className={className}>{blocks}</div>;
}
