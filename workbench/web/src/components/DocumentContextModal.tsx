import React, { useEffect, useState } from "react";
import { fetchDocumentContext } from "../api/client";
import type { DocumentChunk } from "../api/types";
import { formatSourceLabel, getSourceBadgeClass, isSafeHttpUrl } from "../utils/format";
import { HighlightedText } from "./HighlightedText";
import { CloseIcon, ExternalLinkIcon } from "./Icons";
import { LogSnippetViewer } from "./LogSnippetViewer";

export interface DocumentContextTarget {
  parentDocId: string;
  chunkIndex: number;
  title?: string;
  sourceType?: string;
  url?: string;
}

interface DocumentContextModalProps {
  target: DocumentContextTarget | null;
  query?: string;
  onClose: () => void;
}

export function DocumentContextModal({
  target,
  query = "",
  onClose,
}: DocumentContextModalProps) {
  const [chunks, setChunks] = useState<DocumentChunk[]>([]);
  const [windowSize, setWindowSize] = useState(3);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setWindowSize(3);
  }, [target?.parentDocId, target?.chunkIndex]);

  useEffect(() => {
    if (!target) {
      setChunks([]);
      setError(null);
      return;
    }

    const controller = new AbortController();
    setLoading(true);
    setError(null);

    fetchDocumentContext(target.parentDocId, target.chunkIndex, windowSize, controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) {
          setChunks(res.chunks ?? []);
        }
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setError(err instanceof Error ? err.message : "Failed to load document context.");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      });

    return () => controller.abort();
  }, [target, windowSize]);

  if (!target) return null;

  const firstChunk = chunks[0];
  const docTitle = firstChunk?.title || target.title || target.parentDocId;
  const docSource = firstChunk?.source_type || target.sourceType || "";
  const docUrl = firstChunk?.url || target.url || "";
  const totalChunks = firstChunk?.total_chunks ?? chunks.length;
  const canLoadMore = chunks.length > 0 && chunks.length < totalChunks && windowSize < 20;

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/45 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-labelledby="context-modal-title"
      onClick={onClose}
    >
      <div
        className="flex h-full w-full max-w-2xl flex-col bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-4 border-b border-slate-200 px-6 py-4">
          <div className="min-w-0">
            <div className="mb-1 flex flex-wrap items-center gap-2 text-xs text-slate-500">
              {docSource && (
                <span
                  className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${getSourceBadgeClass(
                    docSource
                  )}`}
                >
                  {formatSourceLabel(docSource)}
                </span>
              )}
              <span className="truncate font-mono text-[11px] text-slate-500">
                {target.parentDocId}
              </span>
            </div>
            <h2
              id="context-modal-title"
              className="text-base font-semibold leading-snug text-slate-900"
            >
              {docTitle}
            </h2>
            {isSafeHttpUrl(docUrl) && (
              <a
                href={docUrl}
                target="_blank"
                rel="noreferrer noopener"
                className="mt-1 inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:text-indigo-800"
              >
                <span>Open original source</span>
                <ExternalLinkIcon className="h-3 w-3" />
              </a>
            )}
          </div>

          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close document context"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-6 py-5">
          {loading && chunks.length === 0 && (
            <div className="space-y-3">
              <div className="h-24 animate-pulse rounded-xl bg-slate-100" />
              <div className="h-32 animate-pulse rounded-xl bg-slate-100" />
              <div className="h-24 animate-pulse rounded-xl bg-slate-100" />
            </div>
          )}

          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
              {error}
            </div>
          )}

          {!loading && !error && chunks.length === 0 && (
            <p className="text-sm text-slate-500">No document chunks available.</p>
          )}

          <div className="space-y-4">
            {chunks.map((chunk) => {
              const isMatched = chunk.chunk_index === target.chunkIndex;
              return (
                <div
                  key={chunk.chunk_index}
                  className={`rounded-xl border p-4 transition ${
                    isMatched
                      ? "border-indigo-300 bg-indigo-50/40 ring-1 ring-indigo-200/70"
                      : "border-slate-200 bg-white"
                  }`}
                >
                  <div className="mb-2 flex items-center justify-between text-[11px]">
                    <span className="font-mono font-medium text-slate-500">
                      Chunk {chunk.chunk_index + 1} of {chunk.total_chunks}
                    </span>
                    <div className="flex items-center gap-1.5">
                      {isMatched && (
                        <span className="rounded-full bg-indigo-600 px-2 py-0.5 font-semibold text-white">
                          Matched Chunk
                        </span>
                      )}
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 uppercase text-slate-500">
                        {chunk.chunk_type}
                      </span>
                    </div>
                  </div>

                  {chunk.chunk_type === "log" ? (
                    <LogSnippetViewer
                      text={chunk.text}
                      chunkIndex={chunk.chunk_index}
                      totalChunks={chunk.total_chunks}
                    />
                  ) : (
                    <p className="whitespace-pre-line text-sm leading-relaxed text-slate-700">
                      <HighlightedText text={chunk.text} query={query} />
                    </p>
                  )}
                </div>
              );
            })}
          </div>

          {canLoadMore && (
            <div className="mt-5 text-center">
              <button
                type="button"
                disabled={loading}
                onClick={() => setWindowSize((prev) => Math.min(20, prev + 5))}
                className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-medium text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
              >
                {loading
                  ? "Loading surrounding chunks..."
                  : `Load wider context (${chunks.length} of ${totalChunks} chunks shown)`}
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
