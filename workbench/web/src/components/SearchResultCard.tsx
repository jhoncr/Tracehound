import React, { useState } from "react";
import { submitSearchFeedback } from "../api/client";
import type { FeedbackSignal, SearchHitGroup } from "../api/types";
import {
  formatShortDate,
  formatSourceLabel,
  getSourceBadgeClass,
  isSafeHttpUrl,
} from "../utils/format";
import { HighlightedText } from "./HighlightedText";
import {
  ExpandIcon,
  ExternalLinkIcon,
  PinIcon,
  ThumbsDownIcon,
  ThumbsUpIcon,
} from "./Icons";
import { LogSnippetViewer } from "./LogSnippetViewer";

interface SearchResultCardProps {
  hit: SearchHitGroup;
  query: string;
  onExpandContext: (hit: SearchHitGroup, chunkIndex: number) => void;
  onPinToRoom: (hit: SearchHitGroup) => void;
}

const DISPLAYED_METADATA_KEYS = ["component", "status", "author", "priority", "channel", "project"];

export function SearchResultCard({
  hit,
  query,
  onExpandContext,
  onPinToRoom,
}: SearchResultCardProps) {
  const [vote, setVote] = useState<"thumbs_up" | "thumbs_down" | null>(null);
  const [voteMessage, setVoteMessage] = useState<string | null>(null);

  const primaryChunkIndex = hit.snippets[0]?.chunk_index ?? 0;
  const safeHref = isSafeHttpUrl(hit.url) ? hit.url : undefined;

  const metadataTags = DISPLAYED_METADATA_KEYS.flatMap((key) => {
    const val = hit.metadata?.[key];
    if (val === undefined || val === null || val === "") return [];
    const formatted = Array.isArray(val) ? val.join(", ") : String(val);
    return [{ key, value: formatted }];
  });

  function sendSignal(signal: FeedbackSignal) {
    void submitSearchFeedback({
      query,
      signal,
      parent_doc_id: hit.parent_doc_id,
    }).catch(() => {});
  }

  function handleVote(next: "thumbs_up" | "thumbs_down") {
    setVote(next);
    setVoteMessage("Feedback recorded");
    sendSignal(next);
    window.setTimeout(() => setVoteMessage(null), 2000);
  }

  return (
    <article className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm transition hover:border-indigo-200 hover:shadow-md">
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 flex-1">
          <div className="mb-1.5 flex flex-wrap items-center gap-2 text-xs text-slate-500">
            <span
              className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold ${getSourceBadgeClass(
                hit.source_type
              )}`}
            >
              {formatSourceLabel(hit.source_type)}
            </span>
            <span className="font-mono text-[11px] text-slate-500">{hit.external_id}</span>
            <span className="text-slate-300">&middot;</span>
            <span>Updated {formatShortDate(hit.updated_at)}</span>
          </div>

          {safeHref ? (
            <a
              href={safeHref}
              target="_blank"
              rel="noreferrer noopener"
              onClick={() => sendSignal("click")}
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
              className="rounded-lg bg-slate-50/70 px-3.5 py-2.5 text-sm leading-relaxed text-slate-700"
            >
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
        </div>

        <div className="flex items-center gap-1.5">
          {voteMessage && (
            <span className="mr-1 text-[11px] text-emerald-600">{voteMessage}</span>
          )}
          <span className="mr-1 text-[11px] text-slate-400">Helpful?</span>
          <button
            type="button"
            onClick={() => handleVote("thumbs_up")}
            aria-label="Mark result helpful"
            aria-pressed={vote === "thumbs_up"}
            className={`inline-flex items-center rounded-md border p-1.5 transition ${
              vote === "thumbs_up"
                ? "border-emerald-300 bg-emerald-50 text-emerald-700"
                : "border-slate-200 text-slate-500 hover:border-slate-300 hover:bg-slate-50 hover:text-slate-700"
            }`}
          >
            <ThumbsUpIcon className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => handleVote("thumbs_down")}
            aria-label="Mark result not helpful"
            aria-pressed={vote === "thumbs_down"}
            className={`inline-flex items-center rounded-md border p-1.5 transition ${
              vote === "thumbs_down"
                ? "border-rose-300 bg-rose-50 text-rose-700"
                : "border-slate-200 text-slate-500 hover:border-slate-300 hover:bg-slate-50 hover:text-slate-700"
            }`}
          >
            <ThumbsDownIcon className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </article>
  );
}
