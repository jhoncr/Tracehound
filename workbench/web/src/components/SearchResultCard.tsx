import { useState } from "react";
import { useWorkbench } from "../context/WorkbenchContext";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import type { SearchHit } from "../types/contracts";
import { copyTextToClipboard } from "../utils/exportCopy";
import { formatShortDate, formatSourceLabel, getSourceBadgeClass } from "../utils/format";
import { HighlightedText } from "./HighlightedText";
import {
  CheckIcon,
  CopyIcon,
  ExpandIcon,
  ExternalLinkIcon,
  PinIcon,
  ThumbsDownIcon,
  ThumbsUpIcon,
} from "./Icons";
import { LogSnippetViewer } from "./LogSnippetViewer";

interface SearchResultCardProps {
  hit: SearchHit;
  query: string;
  selectedForRoom?: boolean;
  onToggleSelectForRoom?: (hit: SearchHit) => void;
  onExpandContext: (hit: SearchHit, chunkIndex: number) => void;
  onPinToRoom: (hit: SearchHit) => void;
}

const DISPLAYED_METADATA_KEYS = ["component", "status", "author", "priority", "channel", "project"];

export function SearchResultCard({
  hit,
  query,
  selectedForRoom = false,
  onToggleSelectForRoom,
  onExpandContext,
  onPinToRoom,
}: SearchResultCardProps) {
  const { gateway, searchCapabilities } = useWorkbench();
  const [vote, setVote] = useState<"helpful" | "not_helpful" | null>(null);
  const [voteMessage, setVoteMessage] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const primaryChunkIndex = hit.snippets[0]?.chunk_index ?? 0;
  const safeHref = isSafeLinkUrl(hit.canonical_url) ? hit.canonical_url : undefined;

  const metadataTags = DISPLAYED_METADATA_KEYS.flatMap((key) => {
    const val = hit.metadata?.[key];
    if (val === undefined || val === null || val === "") return [];
    const formatted = Array.isArray(val) ? val.join(", ") : String(val);
    return [{ key, value: formatted }];
  });

  function handleVote(next: "helpful" | "not_helpful") {
    setVote(next);
    setVoteMessage("Feedback recorded");
    void gateway
      .submitSearchFeedback({
        query,
        signal: next,
        external_doc_id: hit.external_doc_id,
      })
      .catch(() => {});
    window.setTimeout(() => setVoteMessage(null), 2000);
  }

  async function handleCopy(key: string, text: string) {
    const ok = await copyTextToClipboard(text);
    if (ok) {
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1800);
    }
  }

  const citationMarkdown = safeHref ? `[${hit.title}](${safeHref})` : hit.title;

  return (
    <article
      className={`rounded-xl border bg-white p-5 shadow-sm transition hover:shadow-md ${
        selectedForRoom
          ? "border-indigo-400 ring-1 ring-indigo-200"
          : "border-slate-200 hover:border-indigo-200"
      }`}
    >
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 flex-1">
          <div className="mb-1.5 flex flex-wrap items-center gap-2 text-xs text-slate-500">
            {onToggleSelectForRoom && (
              <label className="inline-flex cursor-pointer items-center gap-1 text-[11px] font-medium text-slate-600">
                <input
                  type="checkbox"
                  checked={selectedForRoom}
                  onChange={() => onToggleSelectForRoom(hit)}
                  aria-label={`Select ${hit.title} to continue in room`}
                  className="rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                />
              </label>
            )}
            <span
              className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold ${getSourceBadgeClass(
                hit.source_type
              )}`}
            >
              {formatSourceLabel(hit.source_type)}
            </span>
            <span className="font-mono text-[11px] text-slate-500">
              {hit.external_id || hit.external_doc_id}
            </span>
            {hit.updated_at && (
              <>
                <span className="text-slate-300">&middot;</span>
                <span>Updated {formatShortDate(hit.updated_at)}</span>
              </>
            )}
          </div>

          {safeHref ? (
            <a
              href={safeHref}
              target="_blank"
              rel="noreferrer noopener"
              className="group inline-flex items-center gap-1.5 text-base font-semibold text-slate-900 hover:text-indigo-700"
            >
              <span>
                <HighlightedText text={hit.title} query={query} />
              </span>
              <ExternalLinkIcon className="h-3.5 w-3.5 shrink-0 text-slate-400 opacity-70 transition group-hover:text-indigo-600 group-hover:opacity-100" />
            </a>
          ) : (
            <h3 className="text-base font-semibold text-slate-900">
              <HighlightedText text={hit.title} query={query} />
            </h3>
          )}

          {metadataTags.length > 0 && (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {metadataTags.map((tag) => (
                <span
                  key={tag.key}
                  className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600"
                >
                  <span className="font-medium text-slate-400">{tag.key}:</span>
                  <span className="font-medium text-slate-700">{tag.value}</span>
                </span>
              ))}
            </div>
          )}
        </div>

        <span
          className="shrink-0 rounded-md bg-slate-50 px-2 py-1 font-mono text-[11px] text-slate-500 ring-1 ring-slate-200/80"
          title="Hybrid relevance score"
        >
          {hit.score.toFixed(3)}
        </span>
      </div>

      <div className="mt-3.5 space-y-2.5">
        {hit.snippets.map((snippet) =>
          snippet.chunk_type === "log" ? (
            <LogSnippetViewer
              key={snippet.chunk_index}
              text={snippet.text}
              chunkIndex={snippet.chunk_index}
              totalChunks={snippet.total_chunks}
            />
          ) : (
            <div
              key={snippet.chunk_index}
              className="group relative rounded-lg bg-slate-50/80 px-3.5 py-2.5 pr-16 text-sm leading-relaxed text-slate-700"
            >
              <button
                type="button"
                onClick={() => void handleCopy(`snip-${snippet.chunk_index}`, snippet.text)}
                aria-label="Copy snippet"
                className="absolute right-2 top-2 inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] font-medium text-slate-600 opacity-80 transition hover:border-indigo-300 hover:text-indigo-700 group-hover:opacity-100"
              >
                {copiedKey === `snip-${snippet.chunk_index}` ? (
                  <>
                    <CheckIcon className="h-3 w-3 text-emerald-600" />
                    <span className="text-emerald-700">Copied</span>
                  </>
                ) : (
                  <>
                    <CopyIcon className="h-3 w-3" />
                    <span>Copy</span>
                  </>
                )}
              </button>
              <p className="whitespace-pre-line">
                <HighlightedText text={snippet.text} query={query} />
              </p>
            </div>
          )
        )}
      </div>

      <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-3">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => onExpandContext(hit, primaryChunkIndex)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50/50 hover:text-indigo-700"
          >
            <ExpandIcon className="h-3.5 w-3.5" />
            <span>Expand context</span>
          </button>

          <button
            type="button"
            onClick={() => onPinToRoom(hit)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50/70 px-2.5 py-1.5 text-xs font-semibold text-indigo-700 transition hover:bg-indigo-100"
          >
            <PinIcon className="h-3.5 w-3.5" />
            <span>Pin to Room</span>
          </button>

          <button
            type="button"
            onClick={() => void handleCopy("citation", citationMarkdown)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:bg-slate-50 hover:text-slate-900"
          >
            {copiedKey === "citation" ? (
              <>
                <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
                <span className="text-emerald-700">Copied Citation</span>
              </>
            ) : (
              <>
                <CopyIcon className="h-3.5 w-3.5" />
                <span>Copy Citation</span>
              </>
            )}
          </button>
        </div>

        {searchCapabilities.supports_feedback && (
          <div className="flex items-center gap-1.5">
            {voteMessage && (
              <span className="mr-1 text-[11px] text-emerald-600">{voteMessage}</span>
            )}
            <span className="mr-1 text-[11px] text-slate-400">Helpful?</span>
            <button
              type="button"
              onClick={() => handleVote("helpful")}
              aria-label="Mark result helpful"
              aria-pressed={vote === "helpful"}
              className={`inline-flex items-center rounded-md border p-1.5 transition ${
                vote === "helpful"
                  ? "border-emerald-300 bg-emerald-50 text-emerald-700"
                  : "border-slate-200 text-slate-500 hover:border-slate-300 hover:bg-slate-50 hover:text-slate-700"
              }`}
            >
              <ThumbsUpIcon className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => handleVote("not_helpful")}
              aria-label="Mark result not helpful"
              aria-pressed={vote === "not_helpful"}
              className={`inline-flex items-center rounded-md border p-1.5 transition ${
                vote === "not_helpful"
                  ? "border-rose-300 bg-rose-50 text-rose-700"
                  : "border-slate-200 text-slate-500 hover:border-slate-300 hover:bg-slate-50 hover:text-slate-700"
              }`}
            >
              <ThumbsDownIcon className="h-3.5 w-3.5" />
            </button>
          </div>
        )}
      </div>
    </article>
  );
}
