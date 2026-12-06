import { useEffect, useState } from "react";
import { useWorkbench } from "../context/WorkbenchContext";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import type { DocumentChunk } from "../types/contracts";
import { copyTextToClipboard } from "../utils/exportCopy";
import { formatSourceLabel, getSourceBadgeClass } from "../utils/format";
import { HighlightedText } from "./HighlightedText";
import { CheckIcon, CloseIcon, CopyIcon, ExternalLinkIcon } from "./Icons";
import { LogSnippetViewer } from "./LogSnippetViewer";

export interface DocumentContextTarget {
  externalDocId: string;
  chunkIndex: number;
  title?: string;
  sourceType?: string;
  canonicalUrl?: string;
  excerptSnapshot?: string;
  provider?: string;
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
  const { gateway, searchCapabilities } = useWorkbench();
  const [chunks, setChunks] = useState<DocumentChunk[]>([]);
  const [docMeta, setDocMeta] = useState<{
    title?: string;
    canonicalUrl?: string;
    sourceType?: string;
  }>({});
  const [windowSize, setWindowSize] = useState(3);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  useEffect(() => {
    setWindowSize(3);
  }, [target?.externalDocId, target?.chunkIndex]);

  useEffect(() => {
    if (!target) {
      setChunks([]);
      setDocMeta({});
      setError(null);
      return;
    }

    if (!searchCapabilities.enabled) {
      setChunks([]);
      setLoading(false);
      setError(null);
      return;
    }

    const controller = new AbortController();
    setLoading(true);
    setError(null);

    gateway
      .getDocumentContext(target.externalDocId, {
        chunkIndex: target.chunkIndex,
        window: windowSize,
        signal: controller.signal,
      })
      .then((res) => {
        if (!controller.signal.aborted) {
          setChunks(res.chunks ?? []);
          setDocMeta({
            title: res.title,
            canonicalUrl: res.canonical_url,
            sourceType: res.source_type,
          });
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
  }, [gateway, searchCapabilities.enabled, target, windowSize]);

  if (!target) return null;

  const firstChunk = chunks[0];
  const docTitle = docMeta.title || firstChunk?.title || target.title || target.externalDocId;
  const docSource = docMeta.sourceType || firstChunk?.source_type || target.sourceType || "";
  const docUrl = docMeta.canonicalUrl || firstChunk?.url || target.canonicalUrl || "";
  const totalChunks = firstChunk?.total_chunks ?? chunks.length;
  const canLoadMore =
    searchCapabilities.enabled && chunks.length > 0 && chunks.length < totalChunks && windowSize < 20;

  async function handleCopy(key: string, text: string) {
    const ok = await copyTextToClipboard(text);
    if (ok) {
      setCopiedId(key);
      window.setTimeout(() => setCopiedId((prev) => (prev === key ? null : prev)), 1800);
    }
  }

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
              {target.provider && (
                <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                  {target.provider}
                </span>
              )}
              <span className="truncate font-mono text-[11px] text-slate-500">
                {target.externalDocId}
              </span>
            </div>
            <h2
              id="context-modal-title"
              className="text-base font-semibold leading-snug text-slate-900"
            >
              {docTitle}
            </h2>
            <div className="mt-1.5 flex flex-wrap items-center gap-3">
              {docUrl && isSafeLinkUrl(docUrl) && (
                <a
                  href={docUrl}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:text-indigo-800"
                >
                  <span>Open original source</span>
                  <ExternalLinkIcon className="h-3 w-3" />
                </a>
              )}
              <button
                type="button"
                onClick={() =>
                  void handleCopy(
                    "citation",
                    docUrl ? `[${docTitle}](${docUrl})` : docTitle
                  )
                }
                className="inline-flex items-center gap-1 text-xs font-medium text-slate-500 hover:text-indigo-700"
              >
                {copiedId === "citation" ? (
                  <>
                    <CheckIcon className="h-3 w-3 text-emerald-600" />
                    <span className="text-emerald-700">Citation Copied</span>
                  </>
                ) : (
                  <>
                    <CopyIcon className="h-3 w-3" />
                    <span>Copy Citation</span>
                  </>
                )}
              </button>
            </div>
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
            <div className="mb-4 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
              <p className="font-semibold">Live search context unavailable</p>
              <p className="mt-0.5">{error}</p>
            </div>
          )}

          {/* Cached Snapshot Fallback when search is disabled or backend unreachable */}
          {(!searchCapabilities.enabled || (!loading && chunks.length === 0)) &&
            target.excerptSnapshot && (
              <div className="rounded-xl border border-indigo-200 bg-indigo-50/40 p-4">
                <div className="mb-2 flex items-center justify-between text-[11px]">
                  <span className="font-semibold uppercase tracking-wide text-indigo-700">
                    Cached Excerpt Snapshot
                  </span>
                  <button
                    type="button"
                    onClick={() => void handleCopy("snapshot", target.excerptSnapshot || "")}
                    className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-0.5 font-medium text-slate-600 hover:text-indigo-700"
                  >
                    {copiedId === "snapshot" ? (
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
                </div>
                <p className="whitespace-pre-line text-sm leading-relaxed text-slate-700">
                  {target.excerptSnapshot}
                </p>
              </div>
            )}

          {!loading && !error && chunks.length === 0 && !target.excerptSnapshot && (
            <p className="text-sm text-slate-500">No document chunks available.</p>
          )}

          <div className="space-y-4">
            {chunks.map((chunk) => {
              const isMatched = chunk.chunk_index === target.chunkIndex;
              const copyKey = `chunk-${chunk.chunk_index}`;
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
                      {chunk.chunk_type !== "log" && (
                        <button
                          type="button"
                          onClick={() => void handleCopy(copyKey, chunk.text)}
                          className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-0.5 font-medium text-slate-600 hover:text-indigo-700"
                        >
                          {copiedId === copyKey ? (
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
                      )}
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
